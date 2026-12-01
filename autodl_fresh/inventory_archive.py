"""Local catalog of immutable file inventories, keyed by the platform instance ID."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re
import threading
from uuid import uuid4

from .models import INSTANCE_ID, now
from .storage import Store


REPORT_ID = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{8}")
_index_lock = threading.Lock()


def _category(entry):
    path = PurePosixPath(entry["path"])
    name = path.name.lower()
    if entry["type"] == "directory" and name in {"data", "datasets", "dataset", "images", "labels", "masks"}:
        return "数据目录"
    if entry["type"] != "file":
        return None
    if path.suffix.lower() in {".ckpt", ".pt", ".pth", ".onnx", ".safetensors"}:
        return "模型与权重"
    if name.startswith("events.out.tfevents") or name in {"metrics.json", "metrics.csv", "results.csv", "trainer_state.json"}:
        return "训练日志与指标"
    if path.suffix.lower() in {".ipynb", ".yaml", ".yml"} or name in {"train.py", "eval.py", "config.json"}:
        return "脚本与配置"
    return None


def _line(value):
    # Keep labels and remote filenames on one literal line in the Markdown report.
    return json.dumps(str(value), ensure_ascii=False)[1:-1].replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _folder_summary(entries, roots):
    prefixes = sorted((root.rstrip("/") + "/" for root in roots), key=len, reverse=True)
    groups = {}
    for item in entries:
        path = item["path"]
        prefix = next((p for p in prefixes if path.startswith(p)), None)
        if prefix is None or path in roots:
            continue
        first, slash, _ = path[len(prefix):].partition("/")
        folder = prefix + first if slash or item["type"] == "directory" else prefix.rstrip("/") or "/"
        group = groups.setdefault(folder, {"path": folder, "file_count": 0, "file_bytes": 0})
        if item["type"] == "file":
            group["file_count"] += 1
            group["file_bytes"] += item["size_bytes"] or 0
    return sorted(groups.values(), key=lambda g: (-g["file_bytes"], g["path"]))


def _markdown(report):
    def literal(value):
        return "    " + _line(value)

    lines = ["# 实例内容核查", "", literal(report["instance_id"]), literal(report["name"]),
             literal(report["region"]), "", f"核查时间 {report['scanned_at']}",
             f"　·　{'部分清单' if report['partial'] else '所选目录已核查'}　·　{report['entry_count']} 个条目",
             "", "## 核查目录", "", *(literal(path) for path in report["roots"])]
    if report.get("ssh_at_scan"):
        ssh = report["ssh_at_scan"]
        lines += ["", "## 核查时的 SSH 入口", "", "实例再次开机后可在 AutoDL 控制台核对当前地址。",
                  "", literal(f"ssh -p {ssh['port']} {ssh['username']}@{ssh['host']}")]
    if report["warnings"]:
        lines += ["", "## 未完整读取的原因", "", *(literal(w) for w in report["warnings"])]
    if report["folders"]:
        lines += ["", "## 一级目录概览", "", "按本次已读取文件的合计大小排序。", ""]
        for group in report["folders"]:
            lines.append(f"    {group['file_count']} 个文件  {group['file_bytes'] / 1048576:,.1f} MiB  {_line(group['path'])}")
    lines += ["", "## 数据与实验线索", "", "以下线索来自文件名和目录名，列出每类最多 12 个路径。"]
    for title, group in report["clues"].items():
        lines += ["", f"### {title}（{group['count']}）", "", *(literal(p) for p in group["examples"])]
    if not report["clues"]:
        lines += ["", "在已读取的路径中未发现常见的数据目录、权重、训练日志或实验配置。"]
    lines += ["", "## 文件与目录", "", "每行依次为类型、字节数、修改时间和完整路径。", ""]
    types = {"file": "文件", "directory": "目录", "symlink": "链接", "other": "其他"}
    for e in sorted(report["entries"], key=lambda e: e["path"]):
        size = e["size_bytes"] if e["type"] == "file" and e["size_bytes"] is not None else "—"
        lines.append(f"    {types.get(e['type'], '其他')}  {size}  {e['mtime'] or '—'}  {_line(e['path'])}")
    return "\n".join(lines) + "\n"


class InventoryArchive:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "inventory"

    def list_reports(self):
        if not self.root.exists():
            return []
        index = Store(self.root).read("index.json", {"instances": []})
        return index["instances"]

    def paths(self, summary):
        uuid, version = summary["instance_id"], summary["report_id"]
        if not INSTANCE_ID.fullmatch(uuid) or not REPORT_ID.fullmatch(version):
            raise ValueError("清单中的实例或核查编号无效。")
        folder = self.root / uuid / version
        return folder / "report.json", folder / "report.md"

    def read(self, summary):
        path, _ = self.paths(summary)
        report = json.loads(path.read_text(encoding="utf-8"))
        if (report["instance_id"], report["report_id"]) != (summary["instance_id"], summary["report_id"]):
            raise ValueError("清单与索引的实例或核查编号不一致。")
        return report

    def save(self, instance, result):
        report_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
        entries = [{k: item[k] for k in ("path", "type", "size_bytes", "mtime")} for item in result["entries"]]
        summary = dict(instance_id=instance.uuid, report_id=report_id, name=instance.name, region=instance.region,
                       scanned_at=now().isoformat(timespec="seconds"), roots=result["roots"],
                       partial=result["partial"], entry_count=len(entries))
        json_path, md_path = self.paths(summary)
        summary.update(report_json=json_path.relative_to(self.root).as_posix(),
                       report_markdown=md_path.relative_to(self.root).as_posix())
        clues = {}
        for item in entries:
            if category := _category(item):
                group = clues.setdefault(category, {"count": 0, "examples": []})
                group["count"] += 1
                if len(group["examples"]) < 12:
                    group["examples"].append(item["path"])
        zone, _, host = instance.region.partition("/")
        folders = _folder_summary(entries, result["roots"])
        summary["largest_folders"] = folders[:5]
        summary["clue_counts"] = {name: group["count"] for name, group in clues.items()}
        report = dict(schema_version=1, **summary, region_name=zone.strip(), platform_host=host.strip(),
                      gpu_model=instance.gpu_name, gpu_count=instance.gpu_count,
                      remote_hostname=result.get("remote_hostname"),
                      hostname_matches_instance=result.get("hostname_matches_instance"),
                      warnings=result["warnings"], counts=dict(Counter(e["type"] for e in entries)),
                      folders=folders, clues=clues, entries=entries)
        if ssh := result.get("ssh_at_scan"):
            report["ssh_at_scan"] = {key: ssh[key] for key in ("host", "port", "username")}
        # Publish the index last. A previous report stays readable during a rescan or write failure.
        json_path.parent.mkdir(parents=True, exist_ok=False)
        try:
            json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            md_path.write_text(_markdown(report), encoding="utf-8")
            with _index_lock:
                existing = [s for s in self.list_reports() if s["instance_id"] != instance.uuid]
                Store(self.root).write("index.json", {"schema_version": 1, "instances": [summary, *existing]})
        except Exception:
            json_path.unlink(missing_ok=True)
            md_path.unlink(missing_ok=True)
            json_path.parent.rmdir()
            raise
        return summary

    def search(self, query, summaries=None, limit=300):
        matches = []
        needle = query.casefold().strip()
        for summary in self.list_reports() if summaries is None else summaries:
            for entry in self.read(summary)["entries"]:
                if needle in entry["path"].casefold():
                    if len(matches) >= limit:
                        return matches, True
                    matches.append({**{k: summary[k] for k in ("instance_id", "name", "region", "report_id")}, **entry})
        return matches, False
