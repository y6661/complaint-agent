import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from research.plan_b.engine import investigate


def fixture(interaction=True, replicate=True):
    """Blinded categorical mechanism: individual marginal shares never change."""
    out = {"platform_id": "demo", "allowed_fields": ["x", "y", "bait"]}
    for name in ("before", "after", "holdout_before", "holdout_after"):
        recent = name.endswith("after")
        holdout = name.startswith("holdout")
        out[name] = []
        for i in range(40):
            shifted = recent and interaction and (not holdout or replicate)
            pairs = [(0, 0)] * (18 if shifted else 10) + [(0, 1)] * (2 if shifted else 10)
            pairs += [(1, 0)] * (2 if shifted else 10) + [(1, 1)] * (18 if shifted else 10)
            x, y = pairs[i]
            bait = "hot" if (holdout and i % 2 == 0) or (recent and not holdout) else "cold"
            out[name].append({"id": f"{name}-{i}", "platform_id": "demo",
                              "fields": {"x": str(x), "y": str(y), "bait": bait}})
    return out


class EngineTests(unittest.TestCase):
    def test_failed_hint_reframes_and_discovers_interaction(self):
        r = investigate(fixture(), hints=[{"fields": ["bait"], "values": ["hot"]}])
        self.assertEqual(r["hypotheses"][0]["state"], "not_replicated")
        self.assertTrue(any(t["op"] == "reframe" for t in r["trace"]))
        self.assertTrue(any(h["fields"] == ["x", "y"] and h["state"] == "replicated_association"
                            for h in r["hypotheses"]))
        self.assertEqual(r["status"], "ASSOCIATIONS_FOUND")
        self.assertTrue(r["coverage_is_not_causal_attribution"])
        self.assertEqual(r["root_cause_status"], "UNKNOWN")

    def test_all_fail_unknown(self):
        r = investigate(fixture(replicate=False))
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertFalse(any(h["state"] == "replicated_association" for h in r["hypotheses"]))
        self.assertTrue(r["human_review_required"])
        self.assertFalse(r["auto_punish"] or r["external_write"])

    def test_budget(self):
        for limit in (4, 5, 12, 40):
            r = investigate(fixture(), max_ops=limit)
            self.assertLessEqual(r["budget_used"], limit)
            self.assertEqual(r["budget_used"] + r["budget_remaining"], limit)
            self.assertGreaterEqual(r["uncovered_after_rows"], 0)
            self.assertLessEqual(r["uncovered_after_rows"], 40)

    def test_cross_platform(self):
        s = fixture(); s["after"][0]["platform_id"] = "other"
        with self.assertRaisesRegex(ValueError, "cross-platform"):
            investigate(s)

    def test_overlap(self):
        s = fixture(); s["holdout_after"][0]["id"] = s["after"][0]["id"]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            investigate(s)

    def test_unknown_with_no_observations(self):
        s = fixture(interaction=False)
        for cohort in ("before", "after", "holdout_before", "holdout_after"):
            for row in s[cohort]: row["fields"]["bait"] = "cold"
        r = investigate(s)
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertEqual(r["hypotheses"], [])

    def test_unauthorized_hint(self):
        with self.assertRaisesRegex(ValueError, "outside authorized"):
            investigate(fixture(), hints=[{"fields": ["secret"], "values": ["x"]}])

    def test_read_only_and_unapproved_fields(self):
        s = fixture()
        s["after"][0]["fields"]["secret"] = "DO NOT OUTPUT"
        original = copy.deepcopy(s)
        r = investigate(s)
        self.assertEqual(s, original)
        self.assertNotIn("DO NOT OUTPUT", repr(r))

    def test_small_holdout_abstains(self):
        s = fixture(); s["holdout_after"] = s["holdout_after"][:2]
        self.assertEqual(investigate(s)["status"], "UNKNOWN")

    def test_duplicate_hints_not_repeated(self):
        h = {"fields": ["bait"], "values": ["hot"]}
        r = investigate(fixture(), hints=[h, h, h])
        keys = [(tuple(x["fields"]), tuple(x["values"])) for x in r["hypotheses"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_high_cardinality_is_not_exhaustive(self):
        s = fixture()
        for i, row in enumerate(s["after"]): row["fields"]["bait"] = f"v{i}"
        r = investigate(s)
        self.assertTrue(any(x["fields"] == ["bait"] for x in r["skipped"]))


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", "-S", "-m", "research.plan_b", *map(str, args)],
                              cwd=Path(__file__).resolve().parents[2], capture_output=True, encoding="utf-8",
                              timeout=20)

    def test_bad_input_exits_without_traceback(self):
        with tempfile.TemporaryDirectory() as data:
            root = Path(data)
            broken = root / "broken.json"
            broken.write_text("{\n", encoding="utf-8")
            binary = root / "binary.json"
            binary.write_bytes(b"\xff")
            snapshot = root / "snapshot.json"
            snapshot.write_text("{}", encoding="utf-8")
            event = root / "event.json"
            event.write_text('{"event": {}}', encoding="utf-8")
            scope = root / "scope.json"
            scope.write_text('{"platform_id":"demo","event_id":"test","source_id":"test","fields":["x"]}',
                             encoding="utf-8")
            proposals = root / "proposals.json"
            proposals.write_text("{}", encoding="utf-8")
            fixtures = [
                (("--demo", "--max-ops", "0"), "max_ops must be 4..200"),
                (("--snapshot", root / "missing.json"), "missing.json"),
                (("--snapshot", broken), "invalid JSON at line 2"),
                (("--snapshot", binary), "expected UTF-8 text"),
                (("--snapshot", snapshot), "missing required field: 'platform_id'"),
                (("--event", event, "--scope", scope), "missing required field: 'platform_id'"),
                (("--event", event, "--scope", scope, "--proposals", proposals), "must contain an array"),
            ]
            for args, message in fixtures:
                with self.subTest(args=args):
                    result = self.run_cli(*args)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_valid_snapshot_keeps_json_output(self):
        with tempfile.TemporaryDirectory() as data:
            snapshot = Path(data) / "snapshot.json"
            snapshot.write_text(json.dumps(fixture()), encoding="utf-8")
            result = self.run_cli("--snapshot", snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["root_cause_status"], "UNKNOWN")

    def test_event_cli_reports_journal_write_error(self):
        from research.plan_b.evaluate import synthetic_case

        fixture_case = synthetic_case("mixture", 17, count=30)
        with tempfile.TemporaryDirectory() as data:
            root = Path(data)
            event, scope, journal = root / "event.json", root / "scope.json", root / "journal.sqlite"
            event.write_text(json.dumps(fixture_case.payload), encoding="utf-8")
            scope.write_text(json.dumps({**vars(fixture_case.scope), "fields": sorted(fixture_case.scope.fields)}),
                             encoding="utf-8")
            args = ("--event", event, "--scope", scope, "--journal")
            success = self.run_cli(*args, journal)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(json.loads(success.stdout)["journal"]["revision"], 1)
            result = self.run_cli(*args, root / "missing" / "journal.sqlite")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("cannot save review journal", result.stderr)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
