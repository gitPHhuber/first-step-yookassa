import unittest

from service import HERE


class DeliveryTests(unittest.TestCase):
    def test_application_copy_has_no_em_dash(self):
        suffixes = {".py", ".html", ".css", ".js", ".json", ".svg"}
        files = list(HERE.iterdir()) + list((HERE / "static").rglob("*")) + list((HERE / "shops").rglob("*"))
        violations = [
            str(path.relative_to(HERE))
            for path in files if path.is_file() and path.suffix in suffixes
            and chr(0x2014) in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(violations, [])
