"""Build a deterministic unpacked-extension ZIP using only the standard library.

``--check`` verifies that the committed ZIP holds exactly the current source
files. It compares the stored files, not the ZIP bytes: compressed bytes differ
between zlib builds (e.g. zlib-ng), so a byte comparison failed in CI even when
the ZIP was up to date.
"""
from pathlib import Path
import json
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "extensions/mute-screen-capture"
PREFIX = "x-tracker-mute-capture/"


def output_path():
    manifest = json.loads((SOURCE / "manifest.json").read_text(encoding="utf-8"))
    return ROOT / "downloads" / f"x-tracker-mute-capture-v{manifest['version']}.zip"


def source_files():
    return {PREFIX + path.name: path.read_bytes()
            for path in sorted(SOURCE.iterdir(), key=lambda item: item.name) if path.is_file()}


def package():
    output = output_path()
    output.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in source_files().items():
            entry = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    return output


def check():
    """Return a list of problems; empty when the ZIP matches the source."""
    output = output_path()
    if not output.exists():
        return [f"{output.relative_to(ROOT)} がありません。python scripts/package_mute_extension.py で作成してください"]
    expected = source_files()
    with zipfile.ZipFile(output) as archive:
        actual = {name: archive.read(name) for name in archive.namelist()}
    problems = [f"ZIPにありません: {name}" for name in expected if name not in actual]
    problems += [f"ソースにありません: {name}" for name in actual if name not in expected]
    problems += [f"内容が古いです: {name}" for name in expected if name in actual and actual[name] != expected[name]]
    return problems


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        problems = check()
        for problem in problems:
            print(problem)
        if problems:
            raise SystemExit("拡張機能ZIPがソースと一致しません。python scripts/package_mute_extension.py で作り直してください")
        print(f"{output_path().relative_to(ROOT)} はソースと一致しています")
    else:
        print(package())
