import os

from autodl_fresh import update_install, windows_install


def test_path_install_and_uninstall_preserve_other_entries(tmp_path):
    payload = tmp_path / "program" / "app"
    original = r"%SystemRoot%\System32;C:\Other"
    installed, owned = windows_install._update_path_entry(original, payload, add=True, owned=False)
    assert owned and installed == original + ";" + str(payload)
    changed_by_user = installed + r";C:\Later"
    removed, owned = windows_install._update_path_entry(changed_by_user, payload, add=False, owned=owned)
    assert not owned and removed == original + r";C:\Later"


def test_path_entry_already_supplied_by_user_is_retained(tmp_path, monkeypatch):
    payload = tmp_path / "program" / "app"
    monkeypatch.setenv("FRESH_TEST_DIR", str(payload))
    path = '"%FRESH_TEST_DIR%"' if os.name == "nt" else f'"{payload}"'
    assert windows_install._update_path_entry(path, payload, add=True, owned=False) == (path, False)
    assert windows_install._update_path_entry(path, payload, add=False, owned=False) == (path, False)


def test_installer_file_cleanup_keeps_personal_and_data_files(tmp_path, monkeypatch):
    payload = tmp_path / "program" / "app"
    data = payload / "user-data"
    data.mkdir(parents=True)
    monkeypatch.setenv("AUTODL_FRESH_DATA_DIR", str(data))
    old = payload / "docs" / "old.txt"
    old.parent.mkdir()
    old.write_text("obsolete app file")
    settings = data / "settings.json"
    settings.write_text("user settings")
    personal = old.with_name("my notes.txt")
    personal.write_text("outside manifest")
    update_install._remove_installed_files(payload, ["docs/old.txt", "user-data/settings.json", "../outside"])
    assert not old.exists()
    assert settings.read_text() == "user settings"
    assert personal.read_text() == "outside manifest"
