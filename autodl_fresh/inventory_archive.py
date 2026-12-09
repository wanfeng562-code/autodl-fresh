"""Local catalog of immutable file inventories, keyed by the platform instance ID."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import islice
import json
from pathlib import Path, PurePosixPath
import re
import threading
from uuid import uuid4

from .models import INSTANCE_ID, now
from .storage import Store


REPORT_ID = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{8}")
_TYPES = {"file": "文件", "directory": "目录", "symlink": "链接", "other": "其他"}
_HEADER_KEYS = ("schema_version", "instance_id", "report_id", "line_index")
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


def _json_line(value):
    # A remote filename can legally contain a line separator.
    return (json.dumps(value, ensure_ascii=False)
            .replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _line(value):
    return _json_line(str(value))[1:-1]


def _folder_summary(entries, roots):
    prefixes = sorted((root.rstrip("/") + "/" for root in roots), key=len, reverse=True)
    root_paths = set(roots)
    groups = {}
    for item in entries:
        path = item["path"]
        prefix = next((p for p in prefixes if path.startswith(p)), None)
        if prefix is None or path in root_paths:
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

    yield from ["# 实例内容核查", "", literal(report["instance_id"]), literal(report["name"]),
                literal(report["region"]), "", f"核查时间 {report['scanned_at']}",
                f"　·　{'部分清单' if report['partial'] else '所选目录已核查'}　·　{report['entry_count']} 个条目"]
    yield from ["", "## JSON 行号索引", "", "以下为同目录 report.json 的行号，从 1 开始，包含首尾。", ""]
    index = report["line_index"]
    for name, span in index["sections"].items():
        if span["count"]:
            yield f"- `{name}` 第 {span['start_line']}–{span['end_line']} 行，共 {span['count']} 项"
    for name, span in (*index["entry_types"].items(), *index["clue_paths"].items()):
        yield f"- {_TYPES.get(name, name)} 第 {span['start_line']}–{span['end_line']} 行，共 {span['count']} 项"
    yield from ["", "## 核查目录", ""]
    yield from (literal(path) for path in report["roots"])
    if report.get("ssh_at_scan"):
        ssh = report["ssh_at_scan"]
        yield from ["", "## 核查时的 SSH 入口", "", "实例再次开机后可在 AutoDL 控制台核对当前地址。",
                    "", literal(f"ssh -p {ssh['port']} {ssh['username']}@{ssh['host']}")]
    if report["warnings"]:
        yield from ["", "## 未完整读取的原因", ""]
        yield from (literal(warning) for warning in report["warnings"])
    if report["folders"]:
        yield from ["", "## 一级目录概览", "", "按本次已读取文件的合计大小排序。", ""]
        for group in report["folders"]:
            yield f"    {group['file_count']} 个文件  {group['file_bytes'] / 1048576:,.1f} MiB  {_line(group['path'])}"
    yield from ["", "## 数据与实验线索", "", "这里列出典型路径，可按上方 JSON 行号查阅该类的全部条目。"]
    for title, group in report["clues"].items():
        yield from ["", f"### {title}（{group['count']}）", ""]
        yield from (literal(path) for path in group["examples"])
    if not report["clues"]:
        yield from ["", "在已读取的路径中未发现常见的数据目录、权重、训练日志或实验配置。"]
    yield from ["", "## 文件与目录", "", "每行依次为类型、字节数、修改时间和完整路径。", ""]
    for e in report["entries"]:
        size = e["size_bytes"] if e["type"] == "file" and e["size_bytes"] is not None else "—"
        yield f"    {_TYPES.get(e['type'], '其他')}  {size}  {e['mtime'] or '—'}  {_line(e['path'])}"


def _line_range(start, count):
    return {"start_line": start if count else None, "end_line": start + count - 1 if count else None, "count": count}


def _report_layout(report, grouped):
    arrays = {key: report[key] for key in ("warnings", "folders", "entries")}
    metadata = {key: value for key, value in report.items() if key not in arrays and key not in _HEADER_KEYS}
    # One line for '{', one per header/metadata key and one for each array opener.
    start = 3 + len(_HEADER_KEYS) + len(metadata)
    sections = {}
    for key, items in arrays.items():
        sections[key] = _line_range(start, len(items))
        start += len(items) + 2
    types, clues = {}, {}
    offset = sections["entries"]["start_line"]
    for (kind, clue), items in grouped:
        count = len(items)
        previous = types.get(kind)
        types[kind] = _line_range(previous["start_line"], previous["count"] + count) if previous else _line_range(offset, count)
        if clue:
            clues[clue] = _line_range(offset, count)
        offset += count
    report["line_index"] = {"numbering": "one_based_inclusive", "sections": sections,
                            "entry_types": types, "clue_paths": clues}
    return metadata, arrays


def _write_json_report(output, report, metadata, arrays):
    output.write("{\n")
    for key in _HEADER_KEYS:
        output.write(f"  {_json_line(key)}: {_json_line(report[key])},\n")
    for key, value in metadata.items():
        output.write(f"  {_json_line(key)}: {_json_line(value)},\n")
    for key, items in arrays.items():
        output.write(f"  {_json_line(key)}: [\n")
        for index, item in enumerate(items, 1):
            suffix = "," if index < len(items) else ""
            output.write(f"    {_json_line(item)}{suffix}\n")
        output.write("  ],\n" if key != "entries" else "  ]\n")
    output.write("}\n")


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

    def iter_entries(self, summary, *, offset=0):
        if "line_index" not in summary:  # Historical pretty-printed JSON.
            yield from islice(self.read(summary)["entries"], offset, None)
            return
        path, _ = self.paths(summary)
        with path.open(encoding="utf-8") as stream:
            header = json.loads("".join(islice(stream, len(_HEADER_KEYS) + 1)).rstrip(",\n") + "\n}")
            if ((header["instance_id"], header["report_id"]) != (summary["instance_id"], summary["report_id"])
                    or header["line_index"] != summary["line_index"]):
                raise ValueError("清单与索引的身份或行号不一致。")
            span = header["line_index"]["sections"]["entries"]
            if offset < span["count"]:
                skip = span["start_line"] - len(_HEADER_KEYS) - 2
                for line in islice(stream, skip + offset, skip + span["count"]):
                    yield json.loads(line.rstrip(",\n"))

    def save(self, instance, result):
        report_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
        groups = defaultdict(list)
        for item in result["entries"]:
            entry = {key: item[key] for key in ("path", "type", "size_bytes", "mtime")}
            groups[entry["type"], _category(entry) or ""].append(entry)
        grouped = sorted(groups.items())
        entries = []
        for _, items in grouped:
            items.sort(key=lambda item: item["path"])
            entries.extend(items)
        summary = dict(instance_id=instance.uuid, report_id=report_id, name=instance.name, region=instance.region,
                       scanned_at=now().isoformat(timespec="seconds"), roots=result["roots"],
                       partial=result["partial"], entry_count=len(entries))
        json_path, md_path = self.paths(summary)
        summary.update(report_json=json_path.relative_to(self.root).as_posix(),
                       report_markdown=md_path.relative_to(self.root).as_posix())
        clues = {category: {"count": len(items), "examples": [entry["path"] for entry in items[:12]]}
                 for (_, category), items in grouped if category}
        zone, _, host = instance.region.partition("/")
        folders = _folder_summary(entries, result["roots"])
        summary["largest_folders"] = folders[:5]
        summary["clue_counts"] = {name: group["count"] for name, group in clues.items()}
        if result["warnings"]:
            summary["warning_preview"] = str(result["warnings"][0])[:140]
        report = dict(schema_version=2, **summary, region_name=zone.strip(), platform_host=host.strip(),
                      gpu_model=instance.gpu_name, gpu_count=instance.gpu_count,
                      remote_hostname=result.get("remote_hostname"),
                      hostname_matches_instance=result.get("hostname_matches_instance"),
                      warnings=result["warnings"], counts=dict(Counter(e["type"] for e in entries)),
                      folders=folders, clues=clues, entries=entries)
        if ssh := result.get("ssh_at_scan"):
            report["ssh_at_scan"] = {key: ssh[key] for key in ("host", "port", "username")}
        metadata, arrays = _report_layout(report, grouped)
        summary["line_index"] = report["line_index"]
        # Publish the index last. A previous report stays readable during a rescan or write failure.
        json_path.parent.mkdir(parents=True, exist_ok=False)
        try:
            with json_path.open("w", encoding="utf-8", newline="\n") as output:
                _write_json_report(output, report, metadata, arrays)
            with md_path.open("w", encoding="utf-8", newline="\n") as output:
                output.writelines(line + "\n" for line in _markdown(report))
            with _index_lock:
                existing = [s for s in self.list_reports() if s["instance_id"] != instance.uuid]
                Store(self.root).write("index.json", {"schema_version": 2, "instances": [summary, *existing]})
        except Exception:
            json_path.unlink(missing_ok=True)
            md_path.unlink(missing_ok=True)
            json_path.parent.rmdir()
            raise
        return summary

    def search(self, query, summaries=None, limit=300, *, offset=0):
        matches = []
        needle = query.casefold().strip()
        for summary in self.list_reports() if summaries is None else summaries:
            for entry in self.iter_entries(summary):
                if needle in entry["path"].casefold():
                    if offset:
                        offset -= 1
                        continue
                    if len(matches) >= limit:
                        return matches, True
                    matches.append({**{k: summary[k] for k in ("instance_id", "name", "region", "report_id")}, **entry})
        return matches, False
