from pathlib import Path
import tempfile
import unittest
from unittest import mock

from livefs_edit.actions import _find_file_in_initrd


class InitrdLookupTests(unittest.TestCase):
    def test_explicit_unpack_directory_avoids_cached_initrd(self):
        with tempfile.TemporaryDirectory() as tmp:
            uuid_conf = Path(tmp) / "main/conf/uuid.conf"
            uuid_conf.parent.mkdir(parents=True)
            uuid_conf.write_text("test")

            with mock.patch(
                "livefs_edit.actions.unpack_initrd",
                side_effect=AssertionError("used cached initrd"),
            ):
                result = _find_file_in_initrd(
                    None, "conf/uuid.conf", unpacked_dir=tmp)

        self.assertEqual(result, str(uuid_conf))


if __name__ == "__main__":
    unittest.main()
