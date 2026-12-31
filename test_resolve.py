"""resolve.newest_version: which version of a Terraform provider counts are read from.
python3 -m unittest test_resolve"""
import sys
import unittest
from unittest import mock

with mock.patch.object(sys, "argv", ["resolve.py", "src", "lock.json"]):  # it reads its arguments on import
    import resolve


def version(v, at):
    return {"attributes": {"version": v, "published-at": at}}


class NewestVersion(unittest.TestCase):
    def test_an_older_line_patched_later_is_not_newest(self):
        vs = [version("5.30.0", "2026-12-05"), version("4.52.12", "2026-12-20"), version("5.9.0", "2026-01-02")]
        self.assertEqual(resolve.newest_version(vs)["attributes"]["version"], "5.30.0")

    def test_a_prerelease_counts_only_when_nothing_is_released(self):
        vs = [version("1.0.0", "2026-01-01"), version("2.0.0-beta1", "2026-12-01")]
        self.assertEqual(resolve.newest_version(vs)["attributes"]["version"], "1.0.0")
        self.assertEqual(resolve.newest_version(vs[1:])["attributes"]["version"], "2.0.0-beta1")


if __name__ == "__main__":
    unittest.main()
