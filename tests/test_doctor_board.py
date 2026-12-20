"""The doctor's board check: from Kandu's board copy by default, one costed GitHub read per board with --live."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from kandu import doctor
from kandu.config import BOARD_COLUMNS, BOARD_FIELDS, DEADLINE_FIELD, Board
from kandu.ghlimit import Gate
from kandu.github import GitHub, run_gh
from kandu.mirror import Mirror

ALL_FIELDS = ("Title", "Status", *BOARD_FIELDS, DEADLINE_FIELD)


def meta(columns, fields=ALL_FIELDS):
    """A board copy's `meta`, as `GitHub.read_board` writes it."""
    return {"project_id": "P", "fields": {
        name: {"id": f"F-{name}", "options": {c: f"o-{c}" for c in columns} if name == "Status" else {}}
        for name in fields}}


class FakeGh:
    """The `gh` command line, as `run_gh` calls it: each board's fields, and every call it was given."""

    def __init__(self, boards, cost=7):
        self.boards = boards  # number -> (columns, fields)
        self.cost = cost
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[1:3] != ["api", "graphql"]:
            return subprocess.CompletedProcess(argv, 1, "", "not served by the fake")
        values = dict(a.split("=", 1) for a in argv[3:] if "=" in a)
        columns, fields = self.boards[int(values["number"])]
        nodes = [{"id": f"F-{n}", "name": n, **({"options": [{"id": f"o-{c}", "name": c} for c in columns]}
                                                 if n == "Status" else {})} for n in fields]
        project = {"id": "P", "fields": {"nodes": nodes},
                   "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}
        answer = {"data": {"repositoryOwner": {"projectV2": project}}}
        if "rateLimit" in values["query"]:
            answer["data"]["rateLimit"] = {"cost": self.cost}
        return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")


class DoctorBoardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.meter = self.tmp / "gh"
        self.gh = FakeGh({1: (BOARD_COLUMNS, ALL_FIELDS), 2: (BOARD_COLUMNS, ALL_FIELDS)})
        gate = Gate(self.tmp / "backoff.json", lookup=lambda: None)
        remote = GitHub(run=lambda args: run_gh(args, gate=gate, run=self.gh, meter_log=self.meter))
        self.mirror = Mirror(remote, self.tmp / "mirror")

    def copy(self, board, columns=BOARD_COLUMNS, fields=ALL_FIELDS, age=0):
        path = self.tmp / "mirror" / "boards" / f"{board.owner}-{board.number}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"read_at": time.time() - age, "board": {}, "meta": meta(columns, fields),
                                    "items": []}))

    def check(self, *boards, live=False):
        return [doctor.check_board(SimpleNamespace(name=f"p{b.number}", board=b), self.mirror, live) for b in boards]

    def board_calls(self):
        return [c for c in self.gh.calls if "field-list" in c or c[1:3] == ["api", "graphql"]]

    def test_a_default_run_reads_the_copy_and_asks_github_nothing(self):
        boards = [Board("o", 1), Board("o", 2)]
        for board in boards:
            self.copy(board, age=300)
        results = self.check(*boards)
        self.assertEqual([level for level, _ in results], [doctor.OK, doctor.OK])
        self.assertIn("5 min old", results[0][1])
        self.assertEqual(self.gh.calls, [])

    def test_a_board_with_no_copy_is_read_once_the_way_the_copy_is_filled(self):
        level, _ = self.check(Board("o", 1))[0]
        self.assertEqual(level, doctor.OK)
        self.assertEqual(len(self.board_calls()), 1)
        self.assertNotIn("field-list", self.gh.calls[0])
        self.assertTrue((self.tmp / "mirror" / "boards" / "o-1.json").exists())
        self.check(Board("o", 1))
        self.assertEqual(len(self.board_calls()), 1)

    def test_live_reads_each_board_once_and_the_meter_records_its_cost(self):
        boards = [Board("o", 1), Board("o", 2)]
        for board in boards:
            self.copy(board)
        results = self.check(*boards, live=True)
        self.assertEqual([level for level, _ in results], [doctor.OK, doctor.OK])
        self.assertIn("read from GitHub now", results[0][1])
        calls = self.board_calls()
        self.assertEqual(len(calls), 2)
        self.assertFalse(any("field-list" in c for c in calls))
        lines = [json.loads(line) for f in self.meter.glob("*.jsonl") for line in f.read_text().splitlines()]
        self.assertEqual([line["points"] for line in lines if line["type"] == "cost"], [7, 7])

    def test_a_missing_column_in_the_copy_fails(self):
        self.copy(Board("o", 1), columns=[c for c in BOARD_COLUMNS if c != "Blocked"])
        level, text = self.check(Board("o", 1))[0]
        self.assertEqual(level, doctor.FAIL)
        self.assertIn("missing: Blocked", text)

    def test_a_missing_field_in_the_copy_fails(self):
        self.copy(Board("o", 1), fields=[f for f in ALL_FIELDS if f != "Size"])
        level, text = self.check(Board("o", 1))[0]
        self.assertEqual((level, text.endswith("missing: Size")), (doctor.FAIL, True))

    def test_columns_with_their_own_names_are_found_through_the_mapping(self):
        board = Board("o", 1, columns={"Ready": "Todo"})
        self.copy(board, columns=["Todo" if c == "Ready" else c for c in BOARD_COLUMNS])
        self.assertEqual(self.check(board)[0][0], doctor.OK)
        self.copy(board, columns=BOARD_COLUMNS)  # a column named "Ready" is not the board's "Todo"
        level, text = self.check(board)[0]
        self.assertEqual(level, doctor.FAIL)
        self.assertIn("missing: Ready", text)

    def test_live_finds_the_same_missing_columns_as_the_copy(self):
        board = Board("o", 1, columns={"Ready": "Todo"})
        self.gh.boards[1] = (BOARD_COLUMNS, [f for f in ALL_FIELDS if f != "Kind"])
        self.copy(board, columns=BOARD_COLUMNS, fields=[f for f in ALL_FIELDS if f != "Kind"])
        copy_level, copy_text = self.check(board)[0]
        live_level, live_text = self.check(board, live=True)[0]
        self.assertEqual((copy_level, copy_text.split("missing: ")[1]), (doctor.FAIL, "Ready, Kind"))
        self.assertEqual((live_level, live_text.split("missing: ")[1]), (doctor.FAIL, "Ready, Kind"))

    def test_a_copy_older_than_an_hour_is_a_warning_not_a_failure(self):
        self.copy(Board("o", 1), age=3 * 3600)
        level, text = self.check(Board("o", 1))[0]
        self.assertEqual(level, doctor.WARN)
        self.assertIn("3 h old", text)
        self.assertEqual(self.gh.calls, [])

    def test_an_unreadable_board_with_no_copy_fails(self):
        gate = Gate(self.tmp / "backoff2.json", lookup=lambda: None)
        self.mirror = Mirror(GitHub(run=lambda args: run_gh(
            args, gate=gate, run=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "could not resolve"),
            meter_log=self.meter)), self.tmp / "mirror")
        self.assertEqual(self.check(Board("o", 1))[0], (doctor.FAIL, "p1: board cannot be read"))



class WakesTest(unittest.TestCase):
    def test_wakes_further_apart_than_the_timer_are_a_warning(self):
        from kandu.doctor import OK, WARN, check_wakes
        every = ["2026-01-01T10:00:00+00:00", "2026-01-01T10:30:00+00:00", "2026-01-01T11:00:00+00:00"]
        self.assertEqual(check_wakes(every, 30)[0], OK)
        skipped = ["2026-01-01T10:00:00+00:00", "2026-01-01T11:00:00+00:00", "2026-01-01T12:30:00+00:00"]
        level, line = check_wakes(skipped, 30)
        self.assertEqual(level, WARN)
        self.assertIn("every 90 minutes", line)
        self.assertEqual(check_wakes([], 30)[0], OK)


if __name__ == "__main__":
    unittest.main()
