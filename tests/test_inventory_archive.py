import json
from pathlib import Path

import pytest

from autodl_fresh.inventory_archive import InventoryArchive
from autodl_fresh.locations import migrate_data
from autodl_fresh.models import Instance
from autodl_fresh.storage import Store


def sample(project="实验甲"):
    def entry(path, kind="file", size=100):
        return dict(path="/root/autodl-tmp/" + path, type=kind, size_bytes=size, mtime=None)
    return dict(roots=["/root/autodl-tmp"], partial=False, warnings=[],
                entries=[entry(project, "directory", None), entry(project + "/datasets", "directory", None),
                         entry(project + "/weights/best.pth"), entry(project + "/runs/metrics.csv")],
                ssh_at_scan={"host": "demo.autodl.com", "port": 27653, "username": "root",
                             "password": "SHOULD-NOT-BE-IN-ANY-REPORT"}, password="SHOULD-NOT-BE-IN-ANY-REPORT")


def test_search_by_path_preserves_machine_identity_and_versions(tmp_path):
    archive = InventoryArchive(tmp_path)
    first = Instance("abcdef01-12345678", "同名实验", "西北B区 / 824机")
    second = Instance("abcdef02-12345678", "同名实验", "西北B区 / 825机")
    previous = archive.save(first, sample("旧实验"))
    second_report = archive.save(second, sample())
    latest = archive.save(first, dict(sample(), partial=True, warnings=["部分目录不可读取"]))
    assert archive.list_reports() == [latest, second_report]
    report = archive.read(latest)
    assert (report["instance_id"], report["region_name"], report["platform_host"]) == (first.uuid, "西北B区", "824机")
    assert report["folders"] == [{"path": "/root/autodl-tmp/实验甲", "file_count": 2, "file_bytes": 200}]
    assert latest["clue_counts"] == {"数据目录": 1, "模型与权重": 1, "训练日志与指标": 1}
    assert report["ssh_at_scan"] == {"host": "demo.autodl.com", "port": 27653, "username": "root"}
    assert archive.read(previous)["entries"][0]["path"].endswith("旧实验")
    matches, truncated = archive.search("BEST.PTH")
    assert {e["instance_id"] for e in matches} == {first.uuid, second.uuid} and not truncated
    assert archive.search("best.pth", limit=1)[1]
    assert archive.search("旧实验") == ([], False)
    for path in archive.paths(latest):
        content = path.read_text(encoding="utf-8")
        assert first.uuid in content and "824机" in content and "best.pth" in content
        assert "SHOULD-NOT" not in content
    catalog = json.loads((archive.root / "index.json").read_text(encoding="utf-8"))
    assert (archive.root / catalog["instances"][0]["report_json"]).is_file()
    with pytest.raises(ValueError):
        archive.paths({**latest, "instance_id": "../other"})


def test_failed_index_commit_preserves_previous_report(tmp_path, monkeypatch):
    archive = InventoryArchive(tmp_path)
    instance = Instance("abcdef01-12345678")
    previous = archive.save(instance, sample("旧实验"))
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(Store, "write", fail)
    with pytest.raises(OSError):
        archive.save(instance, sample())
    assert archive.list_reports() == [previous]
    assert len(list((archive.root / instance.uuid).iterdir())) == 1


def test_directory_switch_keeps_history_index_and_ssh_fingerprints(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    archive = InventoryArchive(old)
    instance = Instance("abcde123-4567-4abc-8abc-123456789abc")
    first = archive.save(instance, sample("旧实验"))
    latest = archive.save(instance, sample())
    (old / "inventory_known_hosts").write_text("known-host-fixture")
    (archive.root / "unrelated.txt").write_text("unrelated")
    migrate_data(old, new, anchor=tmp_path / "anchor")
    restored = InventoryArchive(new)
    assert restored.list_reports() == [latest]
    assert restored.read(first) == archive.read(first)
    assert (new / "inventory_known_hosts").read_text() == "known-host-fixture"
    assert not (restored.root / "unrelated.txt").exists()
    assert Path(archive.paths(first)[0]).is_file()
