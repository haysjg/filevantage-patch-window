"""Local unit tests for due_windows with a fake CustomStorage (no tenant call).

Run: python tests/test_due_windows.py
"""
import json
import logging
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

FN = Path(__file__).resolve().parents[1] / "app" / "functions" / "due_windows"
sys.path.insert(0, str(FN))
import main  # noqa: E402

LOG = logging.getLogger("test")
NOW = int(time.time())


class FakeCS:
    """`index` = what the search returns (can be stale), `objects` = current objects."""

    def __init__(self, index, objects, search_error=False):
        self.index, self.objects, self.search_error = index, objects, search_error

    def SearchObjects(self, collection_name, filter, limit, offset):
        assert collection_name == "patch_windows"
        if self.search_error:
            return {"status_code": 500, "body": {"errors": [{"message": "boom"}]}}
        page = self.index[offset:offset + limit]
        return {"status_code": 200, "body": {"resources": [{"object_key": k} for k in page]}}

    def GetObject(self, collection_name, object_key):
        if object_key not in self.objects:
            return {"status_code": 404, "body": {"errors": [{"message": "not found"}]}}
        return json.dumps(self.objects[object_key]).encode("utf-8")


def window(status, timeout_delta, opened=0, **extra):
    return {"aid": "a" * 32, "session_process_id": "1", "status": status,
            "timeout_ts": NOW + timeout_delta, "opened_ts": NOW - 1000 + opened, **extra}


def call(fake, body=None):
    req = mock.Mock()
    req.body = body or {}
    with mock.patch.object(main, "CustomStorage", return_value=fake):
        return main.list_due(req, None, LOG)


class Tests(unittest.TestCase):
    def test_stale_index_and_duplicates(self):
        # the 17:00 case: sg3 listed twice (now closed), rsync listed but closed
        objects = {"sg3": window("closed", -100), "rsync": window("closed", -100),
                   "failed": window("suppress_failed", 9999, opened=5),
                   "late": window("open", -10, opened=1), "running": window("open", 600)}
        fake = FakeCS(["sg3", "sg3", "rsync", "failed", "late", "running", "gone"], objects)
        b = call(fake).body
        self.assertEqual([w["window_key"] for w in b["windows"]], ["late", "failed"])  # oldest first
        self.assertEqual([w["due_reason"] for w in b["windows"]], ["timeout", "suppress_failed"])
        self.assertEqual((b["count"], b["candidates"], b["skipped"], b["more"]), (2, 6, 4, False))
        self.assertEqual(b["windows"][0]["session_process_id"], "1")  # all stored fields returned

    def test_pagination_and_max(self):
        objects = {f"k{i}": window("open", -1, opened=i) for i in range(230)}
        b = call(FakeCS(list(objects), objects), {"max_windows": 50}).body
        self.assertEqual((b["candidates"], b["count"], b["more"]), (230, 50, True))
        self.assertEqual(b["windows"][0]["window_key"], "k0")

    def test_search_error(self):
        b = call(FakeCS([], {}, search_error=True)).body
        self.assertEqual(b["count"], 0)
        self.assertIn("SearchObjects failed", b["message"])

    def test_bad_max(self):
        self.assertEqual(call(FakeCS([], {}), {"max_windows": 99}).code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
