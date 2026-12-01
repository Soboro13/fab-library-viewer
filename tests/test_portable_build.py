"""Offline checks for the portable builder's input boundaries."""

import importlib.util
import io
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo


spec = importlib.util.spec_from_file_location(
    "build_portable", Path(__file__).resolve().parents[1] / "tools/build_portable.py"
)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class PortableBuildTests(unittest.TestCase):
    def test_mismatched_python_digest_never_creates_an_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            with patch.object(builder, "urlopen", return_value=io.BytesIO(b"wrong bytes")) as download:
                with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                    builder.build("v0.1.2", output)
            download.assert_called_once_with(builder.PYTHON_URL, timeout=30)
            self.assertFalse(output.exists())

    def test_zip_rejects_unsafe_names_and_links_before_writing_any_file(self):
        link = ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        members = ("../outside", "folder/../../outside", "/absolute", "C:/absolute",
                   r"..\outside", "folder/file:alternate", "folder/NUL.txt", link)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve(strict=True)
            output = base / "output"
            for member in members:
                with self.subTest(member=member):
                    data = io.BytesIO()
                    with ZipFile(data, "w") as archive:
                        archive.writestr("good.txt", b"would otherwise be written first")
                        archive.writestr(member, b"fixture")
                    with ZipFile(data) as archive:
                        with self.assertRaisesRegex(ValueError, "Unsafe ZIP member"):
                            builder.extract_zip(archive, output)
                    self.assertFalse(output.exists())
                    self.assertFalse((base / "outside").exists())

    def test_zip_rejects_case_aliases_and_file_directory_collisions(self):
        for names in (("A.txt", "a.txt"), ("DIR/one", "dir/two"), ("item", "item/child")):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as temporary:
                data = io.BytesIO()
                with ZipFile(data, "w") as archive:
                    for name in names:
                        archive.writestr(name, b"fixture")
                output = Path(temporary).resolve(strict=True) / "output"
                with ZipFile(data) as archive:
                    with self.assertRaisesRegex(ValueError, "Duplicate|Conflicting"):
                        builder.extract_zip(archive, output)
                self.assertFalse(output.exists())

    def test_zip_copies_regular_nested_files_into_the_fresh_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = io.BytesIO()
            with ZipFile(data, "w") as archive:
                archive.writestr("python/", b"")
                archive.writestr("python/LICENSE.txt", b"fixture")
            output = Path(temporary).resolve(strict=True) / "output"
            with ZipFile(data) as archive:
                builder.extract_zip(archive, output)
            self.assertEqual((output / "python" / "LICENSE.txt").read_bytes(), b"fixture")
