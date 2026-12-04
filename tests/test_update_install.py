import hashlib
from pathlib import Path
import stat
from zipfile import ZipFile, ZipInfo

import pytest

from autodl_fresh import __version__, update_install as install

NEXT_VERSION = f"{int(__version__.split('.')[0]) + 1}.0.0"
FILES = (install.PROGRAM, install.INSTALLER, "_internal/runtime.dll")


def create_package(folder, version):
    for name in FILES:
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(version, encoding="utf-8")
    install.write_json(folder / install.MANIFEST, {"version": version, "files": FILES})


def create_update(root, invalid_member=None):
    source = root / "source"
    create_package(source, NEXT_VERSION)
    archive = root / "download.zip"
    with ZipFile(archive, "w") as bundle:
        for name in (*FILES, install.MANIFEST):
            bundle.write(source / name, f"AutoDLFresh/{name}")
        if invalid_member is not None:
            bundle.writestr(invalid_member, b"invalid")
    return install.VerifiedUpdate(archive, NEXT_VERSION, hashlib.sha256(archive.read_bytes()).hexdigest())


@pytest.mark.parametrize("name", ["../escape", "AutoDLFresh/../escape", "AutoDLFresh/AUX.txt",
                                  "AutoDLFresh/_internal\\outside", "AutoDLFresh/autodlfresh.exe"])
def test_extraction_rejects_ambiguous_or_external_paths(tmp_path, name):
    update = create_update(tmp_path, name)
    with pytest.raises(install.InstallError):
        install.extract_update(update, tmp_path / "staged")
    assert not (tmp_path / "escape").exists()


def test_extraction_rejects_symbolic_link_and_changed_zip(tmp_path):
    member = ZipInfo("AutoDLFresh/outside")
    member.create_system = 3
    member.external_attr = stat.S_IFLNK << 16
    update = create_update(tmp_path, member)
    with pytest.raises(install.InstallError, match="不安全"):
        install.extract_update(update, tmp_path / "staged")
    update.path.write_bytes(b"Changed after download")
    with pytest.raises(install.InstallError, match="已变更"):
        install.extract_update(update, tmp_path / "second")


@pytest.mark.parametrize("outcome", ["confirmed", "launch_failed", "startup_failed", "extra_file", "nested_data"])
def test_replace_and_recover_preserve_application_data(tmp_path, monkeypatch, outcome):
    app = tmp_path / "Windows app"
    create_package(app, __version__)
    data = app / "data" if outcome == "nested_data" else tmp_path / "data"
    data.mkdir()
    install.write_json(data / "auth.json", {"regression": "login"})
    install.write_json(data / "settings.json", {"regression": "settings"})
    before = {path.name: path.read_bytes() for path in data.iterdir()}
    monkeypatch.setenv("AUTODL_FRESH_DATA_DIR", str(data))
    if outcome == "extra_file":
        (app / "my notes.txt").write_text("personal data", encoding="utf-8")
    update = create_update(tmp_path)
    work = tmp_path / (install.PREFIX + "test")
    work.mkdir()
    install.write_json(work / "request.json", {
        "target": app.name, "archive": str(update.path), "version": update.version, "sha256": update.sha256,
        "parent": 1234,
    })
    events = []
    monkeypatch.setattr(install, "wait_for_exit", lambda pid: events.append(("wait", pid)))

    class Process:
        def poll(self):
            return None

        def terminate(self):
            events.append(("stop",))

        def wait(self, *, timeout):
            events.append(("terminated", timeout))

    def start(target, session, *, probe):
        assert target == app and session == work
        if probe:
            assert (work / "previous" / install.PROGRAM).read_text(encoding="utf-8") == __version__
            assert (app / install.PENDING).read_text(encoding="utf-8") == work.name
        version = (target / install.PROGRAM).read_text(encoding="utf-8")
        events.append(("probe" if probe else "restart", version))
        if probe and outcome == "launch_failed":
            raise OSError("OS refused process")
        return Process()

    def confirm(process, session, version):
        assert (session / "previous").is_dir()
        return outcome == "confirmed"

    monkeypatch.setattr(install, "start_app", start)
    monkeypatch.setattr(install, "startup_confirmed", confirm)
    install.install_from(work)
    result = install.read_json(work / "result.json")
    assert result["ok"] == (outcome == "confirmed")
    assert not (work / "previous").exists()
    assert not (app / install.PENDING).exists()
    assert {path.name: path.read_bytes() for path in data.iterdir()} == before
    assert update.path.is_file()
    assert events[0] == ("wait", 1234)
    assert events[-1] == (("probe", NEXT_VERSION) if result["ok"] else ("restart", __version__))
    if outcome == "extra_file":
        assert (app / "my notes.txt").read_text(encoding="utf-8") == "personal data"


def test_confirmation_requires_expected_child_pid_and_version(tmp_path):
    class Process:
        pid = 32

        def poll(self):
            return None

    marker = tmp_path / "ready.json"
    install.write_json(marker, {"pid": 33, "version": NEXT_VERSION})
    assert not install.startup_confirmed(Process(), tmp_path, NEXT_VERSION)
    install.write_json(marker, {"pid": 32, "version": __version__})
    assert not install.startup_confirmed(Process(), tmp_path, NEXT_VERSION)
    install.write_json(marker, {"pid": 32, "version": NEXT_VERSION})
    assert install.startup_confirmed(Process(), Path(tmp_path), NEXT_VERSION)
