"""Local unit tests for fv_suppress with a fake FileVantage (no tenant call).

Run: python tests/test_fv_suppress.py
"""
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

FN = Path(__file__).resolve().parents[1] / "app" / "functions" / "fv_suppress"
sys.path.insert(0, str(FN))
import main  # noqa: E402

LOG = logging.getLogger("test")


class FakeFV:
    """Keeps change states; start_actions answers 409 for the first `busy` calls."""

    def __init__(self, changes, busy=0, end_status="DONE"):
        self.changes = dict(changes)  # id -> is_suppressed
        self.busy = busy
        self.end_status = end_status
        self.started = []

    def get_changes(self, ids):
        found = [{"id": i, "is_suppressed": self.changes[i]} for i in ids if i in self.changes]
        return {"status_code": 200 if found else 404, "body": {"resources": found}}

    def start_actions(self, change_ids, operation, comment):
        assert operation == "suppress" and len(change_ids) <= 100
        if self.busy:
            self.busy -= 1
            return {"status_code": 409, "body": {"errors": [{"message": "Action already in progress"}]}}
        self.started.append(list(change_ids))
        if self.end_status == "DONE":
            for i in change_ids:
                self.changes[i] = True
        return {"status_code": 202, "body": {"action_id": f"act{len(self.started)}", "meta": {}}}

    def get_actions(self, ids):
        return {"status_code": 200, "body": {"resources": [{"id": ids[0], "status": self.end_status}]}}


def ids(n, start=0):
    return [f"{i:032x}" for i in range(start, start + n)]


def call(fake, change_ids, comment="test"):
    req = mock.Mock()
    req.body = {"change_ids": change_ids, "comment": comment}
    with mock.patch.object(main, "FileVantage", return_value=fake), mock.patch.object(main.time, "sleep"):
        return main.suppress(req, None, LOG)


class Tests(unittest.TestCase):
    def test_mixed_batch_skips_already_suppressed(self):
        new, old = ids(150), ids(60, 1000)
        fake = FakeFV({**{i: False for i in new}, **{i: True for i in old}})
        resp = call(fake, '","'.join(new + old))  # ids_inner format
        self.assertEqual(resp.code, 200)
        b = resp.body
        self.assertEqual((b["status"], b["requested"], b["already_suppressed"], b["suppressed"], b["failed"]),
                         ("ok", 210, 60, 150, 0))
        self.assertEqual([len(s) for s in fake.started], [100, 50])
        self.assertEqual(b["action_ids"], "act1,act2")

    def test_409_retry_then_success(self):
        fake = FakeFV({i: False for i in ids(5)}, busy=2)
        b = call(fake, ",".join(ids(5))).body
        self.assertEqual((b["status"], b["suppressed"]), ("ok", 5))

    def test_already_processed_counts_as_ok(self):
        fake = FakeFV({i: False for i in ids(4)})
        fake.start_actions = lambda **kw: {"status_code": 400, "body": {"errors": [{"message": "Changes already processed"}]}}
        b = call(fake, ",".join(ids(4))).body
        self.assertEqual((b["status"], b["suppressed"], b["failed"]), ("ok", 4, 0))

    def test_busy_forever_fails(self):
        fake = FakeFV({i: False for i in ids(5)}, busy=99)
        b = call(fake, ",".join(ids(5))).body
        self.assertEqual((b["status"], b["failed"]), ("failed", 5))
        self.assertIn("Action already in progress", b["message"])

    def test_action_error_reported(self):
        fake = FakeFV({i: False for i in ids(3)}, end_status="ERROR")
        b = call(fake, ",".join(ids(3))).body
        self.assertEqual((b["status"], b["failed"]), ("failed", 3))

    def test_not_found_and_duplicates(self):
        fake = FakeFV({i: False for i in ids(2)})
        b = call(fake, ",".join(ids(2) + ids(2) + ids(1, 500))).body
        self.assertEqual((b["requested"], b["suppressed"], b["not_found"]), (3, 2, 1))

    def test_empty_and_bad_input(self):
        self.assertEqual(call(FakeFV({}), "").body["requested"], 0)
        self.assertEqual(call(FakeFV({}), "x", comment="").code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
