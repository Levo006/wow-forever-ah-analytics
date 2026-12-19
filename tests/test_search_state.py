"""Regression: globaler Katalog, lokaler Markt, historische Angebote und sicherer Restore."""
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from ahanalytics import api, db, export

ROOT = Path(__file__).resolve().parents[1]


class SearchStateTest(unittest.TestCase):
    def setUp(self):
        self.con = db.connect(":memory:")
        self.a = db.upsert_house(self.con, "battlenet", "eu-110", "Allianz", faction="Allianz")
        self.h = db.upsert_house(self.con, "battlenet", "eu-113", "Horde", faction="Horde")
        self.ts = int(time.time()) // 60 * 60
        for iid, name, en in ((7753, "[Bloodspiller]", "Bloodspiller"), (8226, "[The Butcher]", "The Butcher"),
                               (85, "Schmutzige Lederweste", "Dirty Leather Vest"), (1, "Historisch", "Historical"), (2, "Aktuell", "Current")):
            db.upsert_item(self.con, iid, name=name, name_en=en, quality=3, class_id=2)
        for k, price in enumerate((1000, 1000, 100)):
            db.write_snapshot(self.con, self.a, self.ts - (3 - k) * 3600, "test", {
                1: {"min": price, "quantity": 5}, 7753: {"min": 100, "quantity": 2}})
        db.write_snapshot(self.con, self.a, self.ts, "test", {2: {"min": 500, "quantity": 7}, 7753: {"min": 100, "quantity": 2}})
        db.write_snapshot(self.con, self.h, self.ts, "test", {85: {"min": 300, "quantity": 1}})
        self.con.execute("UPDATE snapshots SET complete=1 WHERE house_id=?", (self.a,))
        db.refresh_summary(self.con)

    def tearDown(self):
        self.con.close()

    def test_watchlist_exact_ids_preserves_market_and_absence(self):
        rows = api.search(self.con, {"house": str(self.a), "item_ids": "2,85", "page_size": "30"})["items"]
        self.assertEqual({r["item_id"] for r in rows}, {2, 85})
        self.assertEqual(next(r for r in rows if r["item_id"] == 2)["last_min"], 500)
        self.assertIsNone(next(r for r in rows if r["item_id"] == 85)["last_min"])
        other = api.search(self.con, {"house": str(self.h), "item_ids": "85"})["items"]
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0]["last_min"], 300)

    def test_focus_excludes_noise_without_changing_raw_values(self):
        self.con.execute("UPDATE items SET class_id=7 WHERE id=2")
        self.con.execute("UPDATE item_summary SET points=24,prev24_min=250,avg7_min=1000,last_qty=5 WHERE item_id=2 AND house_id=?",(self.a,))
        self.con.execute("INSERT OR REPLACE INTO item_liquidity(house_id,item_id,computed_at,score,events,presence) VALUES(?,?,?,30,5,0.5)",(self.a,2,self.ts))
        params={"house":str(self.a),"focus":"1"}
        self.assertEqual([r["item_id"] for r in api.movers(self.con,params)["gainers"]],[2])
        self.assertEqual([r["item_id"] for r in api.deals(self.con,params)["deals"]],[2])
        self.con.execute("UPDATE item_summary SET prev24_min=1,avg7_min=100000 WHERE item_id=2 AND house_id=?",(self.a,))
        self.assertEqual(api.movers(self.con,params)["gainers"],[])
        self.assertEqual(api.deals(self.con,params)["deals"],[])
        self.assertEqual(api.movers(self.con,{"house":str(self.a)})["gainers"][0]["chg24_min"],49900)

    def test_aliases_and_cross_market_catalog(self):
        for q, iid in (("Blutvergießer", 7753), ("Bloodspiller", 7753), ("Der Schlächter", 8226), ("85", 85)):
            r = api.search(self.con, {"q": q, "house": str(self.a)})
            self.assertEqual([x["item_id"] for x in r["items"]], [iid])
        self.assertTrue(api.search(self.con, {"q": "Blutvergießer", "house": str(self.a)})["items"][0]["translation_missing"])
        self.assertEqual(api.search(self.con, {"house": str(self.a), "class": "2"})["total"], 5)
        r = api.search(self.con, {"q": "85", "house": str(self.a)})["items"][0]
        self.assertTrue(r["has_history"])
        self.assertIsNone(r["last_min"])
        self.assertEqual(api.search(self.con, {"q": "85", "house": str(self.a), "min_qty": "1"})["total"], 0)

    def test_absent_offer_has_history_but_no_current_quantity_or_deal(self):
        r = api.search(self.con, {"q": "1", "house": str(self.a)})["items"][0]
        self.assertFalse(r["is_current"])
        self.assertEqual(r["availability"], "not_observed")
        self.assertEqual(r["current_quantity"], 0)
        self.assertEqual(r["last_min"], 100)
        self.assertEqual(r["market_value"], 0)
        self.assertNotIn(1, [r["item_id"] for r in api.deals(self.con, {"house": str(self.a)})["deals"]])
        self.assertEqual(api.overview(self.con, {"house": str(self.a)})["kpis"]["quantity"], 9)
        self.assertEqual(len(api.history(self.con, 1, {"house": str(self.a), "range": "all"})["points"]), 3)
        self.con.execute("UPDATE snapshots SET complete=0 WHERE house_id=? AND ts=?", (self.a,self.ts))
        r = api.search(self.con, {"q": "1", "house": str(self.a)})["items"][0]
        self.assertEqual(r["availability"], "unknown")
        self.assertIsNone(r["current_quantity"])

    def test_replace_snapshot_removes_disappeared_rows(self):
        db.write_snapshot(self.con, self.a, self.ts, "test", {2: {"min": 500, "quantity": 7}})
        db.refresh_summary(self.con)
        r = api.search(self.con, {"q": "7753", "house": str(self.a)})["items"][0]
        self.assertFalse(r["is_current"])

    @unittest.skipUnless(shutil.which("node"), "Node.js nicht installiert")
    def test_static_export_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            export.export_site(self.con, tmp, log=lambda *a: None)
            result = subprocess.run(["node", str(ROOT / "tests/search_state.test.js"), tmp, str(self.a)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class IncidentResumeGapTest(unittest.TestCase):
    def test_records_only_actual_first_complete_after_saved_journal(self):
        con = db.connect(":memory:")
        h = db.upsert_house(con, "battlenet", "eu-111", "Allianz", faction="Allianz")
        h2 = db.upsert_house(con, "battlenet", "eu-110", "Horde", faction="Horde")
        con.executemany("INSERT INTO published_snapshots VALUES (?,10000,'{}',x'')",[(h,), (h2,)])
        con.executemany("INSERT INTO recovery_gaps VALUES (?,10000,28000,NULL)",[(h,), (h2,)])
        def snapshot(hid, ts, complete):
            db.write_snapshot(con,hid,ts,"battlenet",{})
            con.execute("UPDATE snapshots SET complete=? WHERE house_id=? AND ts=?",(complete,hid,ts))
        self.assertEqual(db.record_incident_resume_gap(con),0)
        snapshot(h, 40000, 0)
        self.assertEqual(db.record_incident_resume_gap(con),0)
        snapshot(h, 70000, 1)
        snapshot(h2, 33400, 1)
        self.assertEqual(db.record_incident_resume_gap(con),1)
        self.assertEqual(tuple(con.execute("SELECT house_id,after_ts,before_ts FROM recovery_gaps WHERE after_ts=28000").fetchone()),(h,28000,70000))
        snapshot(h, 73600, 1)
        self.assertEqual(db.record_incident_resume_gap(con),0)
        con.close()


class RestoreSafetyTest(unittest.TestCase):
    def test_restore_is_fail_closed(self):
        text = (ROOT / ".github/workflows/update.yml").read_text()
        self.assertIn("checkpoint_db.py restore --db data/ah.sqlite",text)
        self.assertNotIn("release upload datenbank",text)
        self.assertNotIn("--clobber",text)


if __name__ == "__main__":
    unittest.main()
