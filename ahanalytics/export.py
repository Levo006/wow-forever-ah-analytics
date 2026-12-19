"""Statischer Export für GitHub Pages (oder jeden anderen statischen Webspace).

Schreibt das Frontend plus vorberechnete JSON-Dateien in einen Ordner
(Standard ``docs/``). Das Frontend erkennt den Statikmodus an
``data/meta.json`` und rechnet Suche, Filter, Top-Movers, Deals und
Kategorien im Browser auf Basis der Zusammenfassungen.

Layout::

    docs/
      index.html, app.css, app.js, static-api.js, vendor/…
      data/meta.json                      Häuser, Stand, Export-Infos
      data/house/<id>/summary.json        alle Items des Hauses (spaltenweise)
      data/house/<id>/snapshots.json      Snapshot-Liste (Marktwert-Verlauf)
      data/house/<id>/snap/<ts>.json      Items eines Snapshots (+ Preisstaffeln)
      data/item/<id>.json                 Metadaten, Historie und Analysen je Haus
      data/recipes.json                   Berufe, Rezepte, Rezept-Items + aktuelle Fraktionspreise
      data/quests.json                    Quests mit Item-Belohnung, Item-Sets (+ Preise)
      data/sources/<id % 64>.json         Herkunft je Item aus der QuestieDB (Beute, Händler, Behälter, Questziele)
      data/catalog.json                   Items ohne AH-Daten (für Suche und Item-Seite)

Lokale Pfade (z. B. der WoW-Account-Ordner) werden NICHT exportiert.
"""
from __future__ import annotations

import hashlib
import gzip
import json
import os
import re
import shutil
import time

from . import api, catalog, db, gamedata, itempages, origins, recipes, rulesets

ASSETS = ("app.css", "design-exchange.css", "i18n.js", "static-api.js", "recipes-core.js", "app.js", "item-tooltip.js")


def frontend_version(src_dir=None) -> str:
    """Kurzer Hash über die Frontend-Dateien – ändert sich mit jedem Update des Codes."""
    h = hashlib.sha1()
    for name in ASSETS:
        p = os.path.join(src_dir or STATIC_SRC, name)
        if os.path.exists(p):
            with open(p, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()[:10]


def _stamp_index(out_dir, version):
    """index.html: Skripte/Styles mit ?v=<Version> laden (Browser-Cache greift nach Updates nicht mehr)
    und die Version als <meta name="app-version"> hinterlegen (Hinweis „neue Version“ in offenen Tabs)."""
    p = os.path.join(out_dir, "index.html")
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as fh:
        s = fh.read()
    for name in ASSETS:
        s = re.sub(r'((?:src|href)=")' + re.escape(name) + r'(?:\?v=[^"]*)?"', r"\g<1>" + name + "?v=" + version + '"', s)
    s = re.sub(r'\s*<meta name="app-version"[^>]*>', "", s)
    s = s.replace("<head>", f'<head>\n  <meta name="app-version" content="{version}">', 1)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(s)


STATIC_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")

SUMMARY_FIELDS = [
    "last_lowest", "prev24_ts", "prev7d_ts", "price_basis",
    "item_id", "first_ts", "last_ts", "points", "last_min", "last_median", "last_qty", "last_auctions",
    "prev24_min", "prev24_median", "prev7d_min", "prev7d_median", "avg7_min", "avg30_min",
    "avg7_median", "avg30_median", "avg7_qty", "cv7_min", "low30_min", "high30_min",
    "name", "name_en", "quality", "class_id", "class_name", "subclass_id", "subclass_name", "icon",
    "item_level", "required_level", "is_commodity", "chg24_min", "chg7d_min", "chg24_median", "chg7d_median",
    "market_value", "spark", "market_ts", "market_complete", "is_current", "current_quantity", "availability", "aliases", "translation_missing", "catalog_build", "catalog_state", "catalog_test", "binding",
    "liq_presence", "liq_events", "liq_vanish", "liq_units", "liq_rate", "liq_score", "liq_ts",
]
ITEM_HOUSE_FIELDS = [
    "last_lowest", "prev24_ts", "prev7d_ts", "price_basis",
    "house_id", "first_ts", "last_ts", "points", "last_min", "last_median", "last_qty", "last_auctions",
    "prev24_min", "prev7d_min", "avg7_min", "avg30_min", "avg7_qty", "cv7_min", "low30_min", "high30_min",
    "chg24_min", "chg7d_min", "chg24_median", "chg7d_median", "market_value",
    "market_ts", "market_complete", "is_current", "current_quantity", "availability",
    "liq_presence", "liq_events", "liq_vanish", "liq_units", "liq_rate", "liq_score",
]
CATALOG_FIELDS = ["item_id", "name", "name_en", "quality", "class_id", "class_name", "subclass_id", "subclass_name",
                  "icon", "item_level", "is_commodity", "aliases", "translation_missing", "catalog_build", "catalog_state", "catalog_test", "binding", "has_history", "required_level", "slot"]
PRICE_FIELDS = ["lowest", "aggregated", "ts", "min", "p10", "median", "mean", "max", "quantity", "auctions", "n"]
SNAP_FIELDS = ["lowest", "item_id", "min", "p10", "median", "mean", "max", "quantity", "auctions", "prev_min"]


def _round(v):
    if isinstance(v, float):
        return round(v, 4) if abs(v) < 1000 else round(v, 1)
    return v


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"), default=_round)


def _columnar(fields, rows):
    return {"cols": fields, "rows": [[_round(r.get(f)) for f in fields] for r in rows]}


def _ranges_for(granularity):
    return ["7d", "30d", "90d", "all"] if granularity == "day" else ["7d", "30d", "all"]


H = 3600
# Auflösung der Historie in den statischen Dateien: (bis zu diesem Alter, Bucket-Größe; 0 = Original)
TIERS_MARKET = [(2 * 86400, 0), (7 * 86400, 4 * H), (None, 86400)]   # Alle AHs / Neutral
TIERS_HOUSE = [(2 * 86400, 0), (7 * 86400, 6 * H)]                 # Einzelhäuser: 48 h stündlich, bis 7 Tage 6-h-Mittel
HOUSE_FIELDS = ["ts", "min", "median", "quantity", "n"]


def _bucket_key(ts, size):
    if size >= 86400:  # Kalendertag in Ortszeit, Zeitpunkt 12 Uhr
        return int(time.mktime(time.localtime(ts)[:3] + (12, 0, 0, 0, 0, -1)))
    return ts // size * size + size // 2


def _merge(ts, rs):
    def avg(k):
        v = [r.get(k) for r in rs if r.get(k) is not None]
        return int(round(sum(v) / len(v))) if v else None
    maxs = [r["max"] for r in rs if r.get("max") is not None]
    return {"ts": ts, "min": avg("min"), "p10": avg("p10"), "median": avg("median"),
            "mean": avg("mean"), "max": max(maxs) if maxs else None,
            "quantity": avg("quantity"), "auctions": avg("auctions"),
            "n": sum(r.get("n", 1) for r in rs) if all(r.get("n", 1) is not None for r in rs) else None,
            "lowest": min((r["lowest"] for r in rs if r.get("lowest") is not None), default=None),
            "aggregated": True}


def compact_history(rows, latest, hourly_days=7, tiers=None):
    """Verdichtet die Historie nach Alter: jüngste Punkte unverändert, ältere gemittelt.

    ``tiers``: [(max. Alter in s oder None, Bucket-Größe in s; 0 = Original), …] –
    Punkte älter als die letzte Stufe fallen weg. Ohne ``tiers``: die letzten
    ``hourly_days`` Tage unverändert, davor Tagesmittel. Spalte ``n`` = bekannte Anzahl der Beobachtungen. Alte Tagesmittel ohne
    Zählungsprovenienz bleiben unbekannt (null), statt 24 Messungen zu erfinden.
    """
    if tiers is None:
        tiers = [(hourly_days * 86400, 0), (None, 86400)]
    rows = [{**r, "n": r.get("sample_n") if db.is_daily_ts(r["ts"]) else r.get("sample_n") or 1, "aggregated": db.is_daily_ts(r["ts"])} for r in rows]
    out, groups = [], {}
    for r in rows:
        age = latest - r["ts"]
        for limit, size in tiers:
            if limit is None or age <= limit:
                break
        else:
            continue  # zu alt
        if size == 0 or (r.get("aggregated") and size == 86400):
            out.append(r)  # Original bzw. bereits Tageswert
            continue
        groups.setdefault((size, _bucket_key(r["ts"], size)), []).append(r)
    for (size, key), rs in groups.items():
        out.append(rs[0] if len(rs) == 1 else _merge(key, rs))
    return sorted(out, key=lambda r: r["ts"])


def export_site(con, out_dir: str, history_days: int = 180, snapshot_files: int = 6,
                repo_url: str = "", ladder_files: int = 3, house_snapshot_files: int = 1,
                log=print) -> dict:
    t0 = time.time()
    out_dir = os.path.abspath(out_dir)
    data_dir = os.path.join(out_dir, "data")
    # Frontend kopieren, alte Daten entfernen
    if os.path.isdir(data_dir):
        shutil.rmtree(data_dir)
    os.makedirs(out_dir, exist_ok=True)
    for name in os.listdir(STATIC_SRC):
        src = os.path.join(STATIC_SRC, name)
        dst = os.path.join(out_dir, name)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    app_version = frontend_version()
    _stamp_index(out_dir, app_version)
    open(os.path.join(out_dir, ".nojekyll"), "w").close()

    houses = [h for h in api.houses(con, {})["houses"] if h["snapshots"]]
    stats = {"houses": len(houses), "items": 0, "snap_files": 0}
    item_ids: set[int] = set()
    archived = {r[0] for r in con.execute("SELECT item_id FROM published_history")}
    incident_houses = {}
    for hid, after, before, missing in con.execute("SELECT house_id,after_ts,before_ts,missing_full FROM recovery_gaps ORDER BY house_id,after_ts"):
        incident_houses.setdefault(hid, []).append({"after":after,"before":before,"missing_full":missing})

    for h in houses:
        hid = h["id"]
        hdir = os.path.join(data_dir, "house", str(hid))
        latest = h["last_ts"]
        incident_gaps = incident_houses.get(hid, [])
        if incident_gaps:
            h["history_gaps"] = incident_gaps
        # Zusammenfassung inkl. 14-Tage-Sparkline
        rows = [api._item_row(r) for r in con.execute(
            f"SELECT {api.SUMMARY_COLS} {api.SUMMARY_FROM} WHERE s.house_id=?", (hid,))]
        for i in range(0, len(rows), 500):
            api._attach_sparklines(con, rows[i:i + 500])
        item_ids.update(r["item_id"] for r in rows)
        _write(os.path.join(hdir, "summary.json"), _columnar(SUMMARY_FIELDS, rows))

        # Snapshots
        snaps = [dict(r) for r in con.execute(
            """SELECT s.complete, s.run_id, s.source_min_ts, s.source_max_ts, s.id, s.ts, s.source, s.item_count, s.auction_count, s.total_value, s.imported_at,
                      EXISTS(SELECT 1 FROM ladders l WHERE l.snapshot_id = s.id) has_ladder
               FROM snapshots s WHERE s.house_id=? ORDER BY s.ts""", (hid,))]
        n_files = max(2, house_snapshot_files) if incident_gaps else (house_snapshot_files if h.get("kind") == "haus" else snapshot_files)
        with_file = {s["ts"] for s in snaps[-n_files:]} if n_files else set()
        with_ladder = {s["ts"] for s in snaps[-min(ladder_files, n_files):]} if n_files else set()
        for s in snaps:
            s["file"] = 1 if s["ts"] in with_file else 0
            s["has_ladder"] = 1 if s["has_ladder"] and s["ts"] in with_ladder else 0
        prev = None
        for s in snaps:
            if s["file"] and incident_gaps:
                valid = (prev is not None and s["complete"] == prev["complete"] == 1
                         and 0 < s["ts"]-prev["ts"] <= 5400
                         and not any(prev["ts"] < g["before"] and s["ts"] > g["after"] for g in incident_gaps))
                if not valid:
                    s["comparison_gap"] = True
            prev = s
        _write(os.path.join(hdir, "snapshots.json"), snaps)
        prev_ts = None
        for s in snaps:
            if s["file"]:
                prices = [dict(r) for r in con.execute(
                    """SELECT p.*, pp.min prev_min FROM prices p
                       LEFT JOIN prices pp ON pp.house_id=p.house_id AND pp.item_id=p.item_id AND pp.ts=?
                       WHERE p.house_id=? AND p.ts=?""", (None if s.get("comparison_gap") else prev_ts, hid, s["ts"]))]
                ladders = {str(r[0]): json.loads(r[1]) for r in con.execute(
                    "SELECT item_id, data FROM ladders WHERE snapshot_id=?", (s["id"],))}                     if s["has_ladder"] else {}
                _write(os.path.join(hdir, "snap", f"{s['ts']}.json"),
                       {**_columnar(SNAP_FIELDS, prices), "ladders": ladders})
                stats["snap_files"] += 1
            prev_ts = s["ts"]
        frozen_count = 0
        for stamp, manifest, content in con.execute("SELECT ts,manifest,payload FROM published_snapshots WHERE house_id=?", (hid,)):
            snaps = [s for s in snaps if s["ts"] != stamp]
            snaps.append({**json.loads(manifest), "published_archive": True})
            target = os.path.join(hdir, "snap", f"{stamp}.json")
            existed = os.path.isfile(target)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as out:
                out.write(gzip.decompress(content))
            stats["snap_files"] += not existed
            frozen_count += 1
        if frozen_count:
            _write(os.path.join(hdir,"snapshots.json"), sorted(snaps,key=lambda x:x["ts"]))
        h["quality"] = api.market_quality(con, hid)
        h["latest"] = latest

    # Items: Metadaten + verdichtete Historie je Haus (Analysen rechnet der Browser)
    house_by_id = {h["id"]: h for h in houses}
    for n, iid in enumerate(sorted(item_ids)):
        info = api.item(con, iid, {})
        hist = {}
        for hs in info["houses"]:
            hid = hs["house_id"]
            house = house_by_id.get(hid)
            if not house:
                continue
            latest = house["latest"] or 0
            if house.get("kind") == "haus":
                rows = compact_history(api._history_rows(con, hid, iid, latest - 7 * 86400), latest,
                                       tiers=TIERS_HOUSE)
                hist[str(hid)] = _columnar(HOUSE_FIELDS, rows)
            elif house.get("granularity") == "day":
                hist[str(hid)] = _columnar(PRICE_FIELDS, compact_history(
                    api._history_rows(con, hid, iid, latest - history_days * 86400), latest,
                    tiers=[(None, 0)]))
            else:
                rows = compact_history(api._history_rows(con, hid, iid, latest - history_days * 86400),
                                       latest, tiers=TIERS_MARKET)
                hist[str(hid)] = _columnar(PRICE_FIELDS, rows)
        info["item"].pop("meta_checked", None)
        for k in ("en_checked", "bn_checked", "meta_status"):
            info["item"].pop(k, None)
        hs_rows = info["houses"]
        _write(os.path.join(data_dir, "item", f"{iid}.json"),
               {"item": info["item"], "houses": _columnar(ITEM_HOUSE_FIELDS, hs_rows),
                "history": hist, "liquidity": info.get("liquidity") or {}, "published_history_archive": iid in archived})
        if n and n % 1000 == 0:
            log(f"  {n} Items exportiert …")
    stats["items"] = len(item_ids)
    for iid, payload in con.execute("SELECT item_id,payload FROM published_history"):
        _write(os.path.join(data_dir, "published-history", f"{iid}.json"), json.loads(payload))

    # Rezepte (eine Datei; Bäume und Materialkosten rechnet der Browser)
    rdata = recipes.export_data(con, recipes.group_houses(con))
    stats["recipes"] = len(rdata["recipes"]["rows"])
    if stats["recipes"]:
        _write(os.path.join(data_dir, "recipes.json"), rdata)
    qdata = gamedata.export_data(con, recipes.group_houses(con))
    stats["quests"] = len(qdata["quests"]["rows"])
    stats["sets"] = len(qdata["sets"]["rows"])
    if stats["quests"] or stats["sets"]:
        _write(os.path.join(data_dir, "quests.json"), qdata)
    stats["sources"] = origins.export_shards(con, data_dir, log=log)
    # Items, die (noch) nie im AH waren – aus Rezepten, Quests, Sets, QuestieDB: suchbar mit eigener Seite
    cat = [api._item_row(r) for r in con.execute(
        """SELECT i.id AS item_id, i.name, i.name_en, i.quality, i.class_id, i.class_name,
                  i.subclass_id, i.subclass_name, i.icon, i.item_level, i.is_commodity,
                  i.catalog_build, i.catalog_state, i.catalog_test, i.binding, i.required_level, i.slot,
                  i.catalog_aliases, va.alias AS verified_alias
           FROM items i LEFT JOIN verified_aliases va ON va.item_id = i.id AND va.status = 'ok'
           ORDER BY i.id""")]
    for r in cat:
        r["has_history"] = r["item_id"] in item_ids
    stats["catalog"] = sum(not r["has_history"] for r in cat)
    if cat:
        _write(os.path.join(data_dir, "catalog.json"), _columnar(CATALOG_FIELDS, cat))

    # Echte, indexierbare Item-URLs (EN: /item/<id>/, DE: /de/item/<id>/) + Sitemaps.
    # Braucht die oben bereits versionierte index.html als Shell.
    try:
        stats["item_pages"] = itempages.export_item_pages(con, out_dir, STATIC_SRC, log=log)
    except Exception as exc:  # noqa: BLE001 - Item-Seiten sind ein Zusatz, der Datenexport zählt
        log(f"Item-Seiten-Export übersprungen: {exc}")

    meta = {
        "generated_at": int(time.time()),
        "published_history_archive": bool(archived),
        "catalog_version": 4,
        "market_runs": api.market_runs(con),
        "catalog_coverage": catalog.coverage(con),
        "search_items": len(cat),
        "app_version": app_version,
        "tz_offset_min": int(time.localtime().tm_gmtoff // 60),
        "history_days": history_days,
        "repo_url": repo_url,
        "houses": [{k: v for k, v in h.items() if k != "latest"} for h in houses],
        "default": api._default_house(con),
        "legacy_aliases": {str(r["id"]): rulesets.normal_house(con, r["faction"])
                           for r in con.execute("SELECT id,source,ext_id,faction FROM houses")
                           if db.house_kind(r["source"],r["ext_id"]) in db.GROUPS},
        "counts": {"houses": len(houses), "items": len(item_ids),
                   "snapshots": sum(h["snapshots"] for h in houses), "recipes": stats["recipes"],
                   "quests": stats["quests"], "sets": stats["sets"], "sources": stats["sources"],
                   "source_shards": origins.SHARDS if stats["sources"] else 0, "catalog": stats["catalog"]},
        "import_log": [dict(r) for r in con.execute(
            "SELECT ts, source, status, message FROM import_log ORDER BY id DESC LIMIT 20")],
    }
    _write(os.path.join(data_dir, "meta.json"), meta)
    try:  # News sind ein Zusatz: ein Fehler darf den Export nicht stoppen
        from . import news
        _write(os.path.join(data_dir, "news.json"), news.payload(con))
    except Exception as exc:  # noqa: BLE001
        log(f"News-Export übersprungen: {exc}")
    stats["seconds"] = round(time.time() - t0, 1)
    size = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(data_dir) for f in fs)
    stats["data_mb"] = round(size / 1048576, 1)
    log(f"Export fertig: {stats['houses']} Häuser, {stats['items']} Items, "
        f"{stats['snap_files']} Snapshot-Dateien, {stats['recipes']} Rezepte, {stats['quests']} Quests, {stats['sets']} Sets, {stats['data_mb']} MB in {stats['seconds']} s → {out_dir}")
    return stats
