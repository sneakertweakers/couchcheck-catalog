import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError

from catalog import BudgetReached, backfill, blank, build, ingest_changes, ingest_index, load, put, save

NOW = 1780000000


def raw(sid, title=None, genre="Comedy"):
    return {"id": sid, "name": title or f"Archive Show {sid}", "premiered": "2010-01-01",
            "genres": [genre], "updated": 100, "status": "Ended", "type": "Scripted",
            "webChannel": {"id": 4, "name": "Couch Network"}, "rating": {"average": 8},
            "summary": "<p>A public example.</p>"}


def fixture():
    state = blank()
    state.update(complete=True, next=12)
    for part in range(1, 8):
        for number in range(1, 41):
            sid = part * 256 + number
            show = raw(sid, f"Café Stories {sid}" if number <= 17 else f"Tokyo Archive {sid}",
                       "Comedy" if number <= 24 else "Drama")
            if number == 40:
                show.update(name=f"東京の物語 {sid}", premiered="2026-02-01")
            if number == 1:
                show.update(premiered="2028-01-01")
            put(state, show)
            if number in (2, 3):
                continue
            state["pilots"][str(sid)] = {"due": 0, "record": [
                sid + 100_000, "First episode", show["premiered"], None,
                None if number == 4 else 55 if number == 5 else 22, None]}
    return state


def fixture_files():
    with tempfile.TemporaryDirectory(prefix="couchcheck-catalog-fixture-") as folder:
        path = Path(folder)
        build(fixture(), path)
        return {f.relative_to(path).as_posix(): f.read_text(encoding="ascii") for f in path.rglob("*.json")}


class CatalogPipelineTest(unittest.TestCase):
    def test_sparse_index_resumes_through_the_provider_end_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "checkpoint.json.gz"
            state = blank()
            def first(url):
                if url == "/shows?page=0":
                    return [raw(1)]
                if url == "/shows?page=1":
                    return []
                raise BudgetReached()
            with self.assertRaises(BudgetReached):
                ingest_index(state, first, lambda: save(path, state))
            save(path, state)
            resumed = load(path)
            pages = {
                "/shows?page=2": [raw(500), raw(500)],
                "/shows?page=3": [raw(750)],
                "/shows?page=4": [raw(1000)],
                "/shows?page=5": None,
            }
            ingest_index(resumed, pages.__getitem__, lambda: save(path, resumed))
            self.assertEqual(list(resumed["shows"]), ["1", "500", "750", "1000"])
            self.assertTrue(load(path)["complete"])

    def test_numbered_regular_premieres_preserve_missing_and_unknown_runtime(self):
        state = blank()
        state.update(complete=True, next=1)
        for sid in [1, 2, 3]:
            put(state, raw(sid))
        def get(url):
            sid = int(url.split("/")[2])
            if sid == 3:
                return None
            return {"id": 1000 + sid, "type": "regular" if sid == 1 else "significant_special",
                    "season": 1, "number": 1, "airdate": "2010-01-01", "runtime": None}
        backfill(state, get, lambda: None, NOW, 3)
        self.assertIsNone(state["pilots"]["1"]["record"][4])
        self.assertIsNone(state["pilots"]["2"]["record"])
        self.assertIsNone(state["pilots"]["3"]["record"])

    def test_isolated_premiere_failure_keeps_prior_record_and_retries_later(self):
        state = blank()
        state.update(complete=True, next=1)
        for sid in (1, 2, 3):
            put(state, raw(sid))
        prior = {"due": 0, "record": [10, "First", "2010-01-01", None, 22, None]}
        state["pilots"]["1"] = prior
        attempts = []

        def get(url):
            sid = int(url.split("/")[2])
            attempts.append(sid)
            if sid in (1, 3):
                with HTTPError(url, 500, "Provider error", {}, None) as error:
                    raise error
            return None

        backfill(state, get, lambda: None, NOW, 3)
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(state["pilots"]["1"], prior)
        self.assertIn("2", state["pilots"])
        self.assertNotIn("3", state["pilots"])
        backfill(state, lambda _: None, lambda: None, NOW, 3)
        self.assertIn("3", state["pilots"])

    def test_backfill_stops_for_rate_limit_or_repeated_provider_errors(self):
        for status, expected_attempts in ((429, 1), (500, 3)):
            with self.subTest(status=status):
                state = blank()
                state.update(complete=True, next=1)
                for sid in range(1, 6):
                    put(state, raw(sid))
                attempts = []

                def unavailable(url):
                    attempts.append(url)
                    with HTTPError(url, status, "Provider unavailable", {}, None) as error:
                        raise error

                with self.assertRaises(HTTPError):
                    backfill(state, unavailable, lambda: None, NOW, 5)
                self.assertEqual(len(attempts), expected_attempts)
                self.assertEqual(state["pilots"], {})

    def test_daily_updates_keep_newer_metadata_and_confirm_deletions(self):
        state = blank()
        state.update(complete=True, next=1, watermark=NOW - 86400)
        for sid in [1, 2]:
            put(state, raw(sid))
        state["pilots"]["1"] = {"record": [9, "One", "2010-01-01", None, 22, None], "due": NOW + 999}
        new = {**raw(1, "Updated"), "updated": 200}
        answers = {"/shows?page=0": [raw(1)], "/shows?page=1": None,
                   "/updates/shows?since=week": {"1": 200}, "/shows/1": new, "/shows/2": None}
        ingest_changes(state, answers.__getitem__, lambda: None, NOW, sweep=1)
        self.assertEqual(state["shows"]["1"]["core"][1], "Updated")
        self.assertEqual(state["pilots"]["1"]["due"], 0)
        self.assertNotIn("2", state["shows"])

    def test_published_assets_are_stable_and_prior_refs_survive_advance(self):
        state = fixture()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            before = build(state, path)
            same = build(state, path)
            self.assertEqual(before["version"], same["version"])
            for file in (path / "catalog").glob("*.json"):
                self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), file.stem)
            put(state, {**raw(257, "A changed title"), "updated": 999})
            after = build(state, path, keep_previous=True)
            self.assertNotEqual(before["version"], after["version"])
            self.assertTrue((path / "catalog" / (before["directory"]["sha256"] + ".json")).exists())
            self.assertEqual(json.loads((path / "manifest.previous.json").read_text())["version"], before["version"])
            self.assertLess(before["starter"]["bytes"], 10_000)
