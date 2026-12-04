"""Build the Windows Setup executable from an already packaged portable application."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-dir", type=Path, default=ROOT / "dist" / "AutoDLFresh")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "releases")
    parser.add_argument("--compiler", default=shutil.which("ISCC"), help="Path to Inno Setup ISCC.exe")
    parser.add_argument("--chinese-messages", type=Path, help="Optional ChineseSimplified.isl translation")
    args = parser.parse_args()
    if not args.compiler:
        parser.error("Provide --compiler with the path to Inno Setup ISCC.exe.")

    app = args.app_dir.resolve(strict=True)
    output = args.output_dir.resolve()
    if output.is_relative_to(app):
        parser.error("Choose an output directory outside the program folder.")
    manifest_path = app / "AutoDLFresh.install.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = manifest["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        parser.error("The program manifest version is invalid.")
    expected = {manifest_path.name, *manifest["files"]}
    actual = {file.relative_to(app).as_posix() for file in app.rglob("*") if file.is_file()}
    if expected != actual or not {"AutoDLFresh.exe", "AutoDLFreshUpdater.exe"}.issubset(actual):
        parser.error("Rebuild and package a clean Windows app folder first.")

    output.mkdir(parents=True, exist_ok=True)
    command = [
        args.compiler, "/Qp", f"/O{output}", f"/DPackageDir={app}", f"/DPackageVersion={version}",
    ]
    if args.chinese_messages:
        command.append(f"/DChineseMessages={args.chinese_messages.resolve(strict=True)}")
    subprocess.run([*command, str(ROOT / "installer" / "AutoDLFresh.iss")], check=True)

    setup = output / f"AutoDLFresh-{version}-windows-x64-setup.exe"
    with setup.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    sums = output / "SHA256SUMS.txt"
    previous = sums.read_text(encoding="ascii").splitlines() if sums.exists() else []
    others = [line for line in previous if not line.endswith(f"  {setup.name}")]
    sums.write_text("\n".join([*others, f"{digest}  {setup.name}"]) + "\n", encoding="ascii")
    print(f"{setup.name}: {setup.stat().st_size} bytes")


if __name__ == "__main__":
    main()
