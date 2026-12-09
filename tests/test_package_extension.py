import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import package_mute_extension as package


class PackageCheckTests(unittest.TestCase):
    def test_committed_zip_holds_the_current_source(self):
        self.assertEqual(package.check(), [])

    def test_check_compares_files_not_compressed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "extensions/mute-screen-capture"
            shutil.copytree(package.SOURCE, source)
            with patch.object(package, "ROOT", root), patch.object(package, "SOURCE", source):
                output = package.package()
                # Same files stored without compression: still up to date.
                with zipfile.ZipFile(output) as original:
                    files = {name: original.read(name) for name in original.namelist()}
                with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as stored:
                    for name, data in files.items():
                        stored.writestr(name, data)
                self.assertEqual(package.check(), [])
                (source / "popup.js").write_text("changed", encoding="utf-8")
                (source / "new.js").write_text("added", encoding="utf-8")
                problems = package.check()
                self.assertTrue(any("popup.js" in p for p in problems))
                self.assertTrue(any("new.js" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
