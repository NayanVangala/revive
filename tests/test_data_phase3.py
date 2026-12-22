import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from revive.store import Store
from revive.export_import import (
    FORMAT, export_revival, import_revival, validate_import)


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


backup_data = _load_script("backup_data")
load_smoke = _load_script("load_smoke")


def _sample(i=0, **over):
    data = {
        "title": f"Game {i}", "template": "collect", "genre": "platformer",
        "description": "desc", "params": {"speed": 3},
        "spec": {"template": "collect"},
        "rules": [{"id": "r1", "text": "Collect orb", "timestamp": "00:01",
                   "status": "pass", "source": "transcript"}],
        "fidelity": 100.0, "source": "youtube",
    }
    data.update(over)
    return data


class Phase3Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "revive.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class PaginationTests(Phase3Base):
    def test_limit_offset_and_count(self):
        ids = [self.store.create_revival(_sample(i))["id"] for i in range(5)]
        self.assertEqual(self.store.count_revivals(), 5)
        page1 = self.store.list_revivals(limit=2)
        page2 = self.store.list_revivals(limit=2, offset=2)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page2), 2)
        self.assertEqual([r["id"] for r in page1 + page2], list(reversed(ids))[:4])
        self.assertEqual(len(self.store.list_revivals()), 5)  # legacy call intact
        self.assertEqual(self.store.list_revivals(limit=0)[0]["id"], ids[-1])  # clamped to >=1
        self.assertEqual(len(self.store.list_revivals(limit=99999)), 5)  # clamped, no error

    def test_owned_pagination_and_count(self):
        for i in range(3):
            self.store.create_revival(_sample(i, owner_id="alice"))
        self.store.create_revival(_sample(9, owner_id="bob"))
        self.assertEqual(self.store.count_owned_revivals("alice"), 3)
        self.assertEqual(len(self.store.list_owned_revivals("alice", limit=2)), 2)
        self.assertEqual(self.store.count_revivals("alice"), 3)  # bob's hidden

    def test_runs_pagination_and_count(self):
        rid = self.store.create_revival(_sample())["id"]
        for seed in (1, 2, 3):
            self.store.add_run(rid, {"seed": seed, "fidelity": 50, "passed": 1, "total": 1, "log": []})
        self.assertEqual(self.store.count_runs(rid), 3)
        self.assertEqual([r["seed"] for r in self.store.list_runs(rid, limit=2)], [3, 2])
        self.assertEqual([r["seed"] for r in self.store.list_runs(rid, limit=2, offset=2)], [1])

    def test_perf_shape_no_sensitive_data(self):
        self.store.create_revival(_sample())
        self.store.list_revivals()
        self.store.get_revival("x")
        perf = self.store.store_perf()
        self.assertGreaterEqual(perf["queries"], 2)
        self.assertIn("slow_queries", perf)
        self.assertGreaterEqual(perf["max_ms"], 0)
        self.assertEqual(self.store.last_query_ms, perf["last_query_ms"])
        for entry in perf["slow_queries"]:
            self.assertEqual(set(entry), {"op", "ms"})


class IndexTests(Phase3Base):
    def test_indexes_exist(self):
        names = {r[0] for r in self.store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_revivals_owner_updated", names)
        self.assertIn("idx_runs_revival_created", names)
        self.assertIn("idx_players_room", names)


class ExportImportTests(Phase3Base):
    def test_export_round_trip_new_id_owner_isolation(self):
        created = self.store.create_revival(_sample(owner_id="alice"))
        self.store.add_run(created["id"], {"seed": 1, "fidelity": 90, "passed": 1, "total": 1, "log": []})
        payload = export_revival(self.store, created["id"], owner_id="alice")
        self.assertEqual(payload["format"], FORMAT)
        self.assertTrue(payload["exported_at"])
        self.assertNotIn("owner_id", payload["revival"])
        self.assertEqual(payload["runs_summary"]["count"], 1)
        import json
        json.dumps(payload)  # JSON-serializable
        # another owner cannot export alice's revival
        self.assertIsNone(export_revival(self.store, created["id"], owner_id="bob"))
        imported = import_revival(self.store, payload, owner_id="bob")
        self.assertNotEqual(imported["id"], created["id"])
        self.assertEqual(imported["owner_id"], "bob")
        self.assertEqual(imported["source"], "imported")
        self.assertEqual(imported["fidelity_label"], "imported")
        self.assertEqual(imported["title"], created["title"])
        self.assertEqual([r["text"] for r in imported["rules"]], ["Collect orb"])
        # bob's import does not leak back to alice's owned list
        self.assertEqual(self.store.count_owned_revivals("alice"), 1)
        self.assertEqual(self.store.count_owned_revivals("bob"), 1)

    def test_validate_rejects_bad_format_and_types(self):
        ok, errors = validate_import({"format": "nope", "revival": {"title": "x"}})
        self.assertFalse(ok)
        self.assertTrue(any("format" in e for e in errors))
        ok, errors = validate_import("not-a-dict")
        self.assertFalse(ok)
        ok, errors = validate_import({"format": FORMAT, "revival": {"title": 5}})
        self.assertFalse(ok)
        with self.assertRaises(ValueError):
            import_revival(self.store, {"format": "nope"}, owner_id="bob")

    def test_validate_rejects_oversized(self):
        payload = {"format": FORMAT,
                   "revival": {"title": "x"},
                   "rules": [{"text": "r"}] * 201}
        ok, errors = validate_import(payload)
        self.assertFalse(ok)
        self.assertTrue(any("rules" in e for e in errors))
        big = {"format": FORMAT, "revival": {"title": "x" * 6000}}
        ok, _ = validate_import(big)
        self.assertFalse(ok)


class BackupTests(unittest.TestCase):
    def test_backup_and_verify_and_tamper_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            store = Store(str(data / "revive.db"))
            store.create_revival(_sample())
            store.close()
            (data / "note.txt").write_text("hello")
            dest = backup_data.backup(str(data), str(data / "backups"))
            self.assertTrue((dest / "manifest.json").is_file())
            self.assertTrue(backup_data.verify_backup(str(dest)))
            (dest / "note.txt").write_text("tampered")
            self.assertFalse(backup_data.verify_backup(str(dest)))
            self.assertFalse(backup_data.verify_backup(str(Path(tmp) / "missing")))


class LoadSmokeTests(unittest.TestCase):
    def test_percentile(self):
        values = list(range(1, 101))
        self.assertEqual(load_smoke.percentile(values, 50), 50)
        self.assertEqual(load_smoke.percentile(values, 95), 95)
        self.assertEqual(load_smoke.percentile(values, 100), 100)
        self.assertEqual(load_smoke.percentile([], 50), 0.0)
        self.assertEqual(load_smoke.percentile([7], 95), 7)


if __name__ == "__main__":
    unittest.main()
