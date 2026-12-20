#!/usr/bin/env python3
"""
id_name_db.py - Lightweight SQLite (WAL) ID-to-Name Registry for ApexBOS.

Provides a fast, concurrency-safe local store mapping Wayside (WIU), Base Radio,
ATCS/CTC, EMP, and unit IDs to human-readable station/equipment names without
impacting Engine packet ingestion or Viewer rendering throughput.

Sources are prioritized so explicit layout assignments never get overwritten by
generic or historical caches:
    wiu_cache (10) < discovery (20) < engine_live (30) < layout (50) < manual (60)
"""

import glob
import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple


SOURCE_PRIORITY: Dict[str, int] = {
    "wiu_cache": 10,
    "discovery": 20,
    "engine_live": 30,
    "layout": 50,
    "manual": 60,
}

_INT_RE = re.compile(r"^-?\d+$")
_HEX_EXPLICIT_RE = re.compile(r"^0[xX][0-9a-fA-F]+$")
_HEX_ALPHA_RE = re.compile(r"^[0-9a-fA-F]+$")
_HEX_LETTERS_RE = re.compile(r"[a-fA-F]")


def normalize_id_keys(raw_id: Any) -> Tuple[str, str]:
    """
    Normalizes an equipment/node ID into `(lookup_key, canonical_display_id)`.

    - Pure integers (e.g. '001594431', 1594431, '0x02658B') -> ('1594431', '1594431')
    - Alphanumeric / dot-delimited IDs (e.g. 'CA-R99X', 'bnsf.431015.20.wdc')
      -> (lowercased_str, trimmed_str)
    """
    if raw_id is None:
        return "", ""
    if isinstance(raw_id, bool):
        return "", ""
    if isinstance(raw_id, int):
        s = str(raw_id)
        return s, s
    s = str(raw_id).strip()
    if not s:
        return "", ""
    if _HEX_EXPLICIT_RE.match(s):
        try:
            d = str(int(s, 16))
            return d, d
        except (ValueError, TypeError):
            pass
    if _INT_RE.match(s):
        try:
            d = str(int(s, 10))
            return d, d
        except (ValueError, TypeError):
            pass
    return s.lower(), s


def hex_or_raw_to_decimal_str(raw_val: Any, assume_hex_digits: bool = False) -> str:
    """
    Converts hex-encoded Grabber telemetry IDs into decimal ID strings while
    preserving truly alphanumeric IDs (such as 'CA-R99X') and avoiding
    re-interpreting already-decimal IDs unless `assume_hex_digits=True`.
    """
    if raw_val is None or isinstance(raw_val, bool):
        return ""
    if isinstance(raw_val, int):
        return str(raw_val)
    s = str(raw_val).strip()
    if not s:
        return ""
    if _HEX_EXPLICIT_RE.match(s):
        try:
            return str(int(s, 16))
        except (ValueError, TypeError):
            return s
    if _HEX_ALPHA_RE.match(s):
        if _HEX_LETTERS_RE.search(s) or assume_hex_digits:
            try:
                return str(int(s, 16))
            except (ValueError, TypeError):
                return s
        if _INT_RE.match(s):
            try:
                return str(int(s, 10))
            except (ValueError, TypeError):
                return s
    return s


def extract_pairs_from_layout_dict(layout_data: dict) -> List[Tuple[str, str, str, str]]:
    """
    Extracts `(raw_id, name, kind, source)` tuples from a parsed layout dict
    (without mutating inputs). Safe for both compiled/raw layout formats.
    """
    if not isinstance(layout_data, dict):
        return []
    pairs: List[Tuple[str, str, str, str]] = []

    raw_wius = layout_data.get("wius")
    if isinstance(raw_wius, dict):
        for k, v in raw_wius.items():
            nm = v if isinstance(v, str) else ((v.get("name") or v.get("label") or "") if isinstance(v, dict) else "")
            nm_s = str(nm or "").strip()
            ks = str(k or "").strip()
            if nm_s and ks and nm_s.lower() != ks.lower():
                pairs.append((ks, nm_s, "wiu", "layout"))
    elif isinstance(raw_wius, list):
        for item in raw_wius:
            if not isinstance(item, dict) or "wiu_id" not in item:
                continue
            ks = str(item.get("wiu_id") if item.get("wiu_id") is not None else "").strip()
            nm_s = str(item.get("name") or item.get("label") or "").strip()
            if nm_s and ks and nm_s.lower() != ks.lower():
                pairs.append((ks, nm_s, "wiu", "layout"))

    elements = layout_data.get("elements")
    el_iter = elements.values() if isinstance(elements, dict) else (elements if isinstance(elements, list) else ())
    for el in el_iter:
        if not isinstance(el, dict):
            continue
        et = str(el.get("elem_type") or "").strip().lower()
        lbl = str(el.get("label") or el.get("name") or "").strip()
        if not lbl:
            continue
        wid = el.get("wiu_id")
        if wid is not None and str(wid).strip():
            ws = str(wid).strip()
            if lbl.lower() != ws.lower():
                pairs.append((ws, lbl, et or "wiu", "layout"))
        if et == "base":
            rid = el.get("radio_id")
            if rid is not None and str(rid).strip():
                rs = str(rid).strip()
                if lbl.lower() != rs.lower():
                    pairs.append((rs, lbl, "base", "layout"))
        ctc = el.get("ctc_id")
        if ctc is not None and str(ctc).strip():
            cs = str(ctc).strip()
            if lbl.lower() != cs.lower():
                pairs.append((cs, lbl, "ctc", "layout"))

    return pairs


def extract_pairs_from_wiu_cache_dict(cache_data: dict, source: str = "wiu_cache") -> List[Tuple[str, str, str, str]]:
    """Extracts `(raw_id, name, kind, source)` tuples from `.wiu_address_cache.json` or `wiu_discovery.json`."""
    if not isinstance(cache_data, dict):
        return []
    pairs: List[Tuple[str, str, str, str]] = []
    wius = cache_data.get("wius")
    if isinstance(wius, dict):
        for k, entry in wius.items():
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("wiu_id", k)
            nm = str(entry.get("name") or entry.get("wiu_name") or entry.get("label") or "").strip()
            ks = str(raw_id if raw_id is not None else "").strip()
            if nm and ks and nm.lower() != ks.lower():
                pairs.append((ks, nm, "wiu", source))
    ctc_st = cache_data.get("ctc_stations")
    if isinstance(ctc_st, dict):
        for cid, entry in ctc_st.items():
            if not isinstance(entry, dict):
                continue
            nm = str(entry.get("name") or entry.get("station_name") or entry.get("label") or "").strip()
            ks = str(entry.get("ctc_id") or cid or "").strip()
            if nm and ks and nm.lower() != ks.lower():
                pairs.append((ks, nm, "ctc", source))
    return pairs


class IdNameDatabase:
    """Thread-safe SQLite WAL store for local ID -> Name mappings."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def ensure_schema(self, conn: Optional[sqlite3.Connection] = None):
        if self._initialized and conn is None:
            return
        own = conn is None
        c = self._connect() if own else conn
        try:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS id_names (
                    id_key TEXT PRIMARY KEY,
                    display_id TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    priority INTEGER NOT NULL DEFAULT 10,
                    updated_at REAL NOT NULL DEFAULT 0.0
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_meta (
                    source_path TEXT PRIMARY KEY,
                    mtime REAL NOT NULL DEFAULT 0.0,
                    size INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._initialized = True
        finally:
            if own:
                c.close()

    def upsert_many(self, entries: Iterable[Tuple[Any, Any, str, str]]) -> int:
        """
        Batch-upserts `(raw_id, name, kind, source)` tuples.
        Higher/equal-priority sources update existing names; lower-priority sources
        never overwrite higher-priority entries.
        """
        rows: List[Tuple[str, str, str, str, str, int, float]] = []
        now_t = time.time()
        for item in entries:
            if not isinstance(item, (tuple, list)) or len(item) < 2:
                continue
            raw_id = item[0]
            raw_name = item[1]
            kind = str(item[2] or "").strip() if len(item) > 2 else ""
            source = str(item[3] or "").strip() if len(item) > 3 else ""
            key, disp_id = normalize_id_keys(raw_id)
            nm = str(raw_name or "").strip()
            if not key or not nm or nm.lower() == key or nm.lower() == disp_id.lower():
                continue
            prio = int(SOURCE_PRIORITY.get(source, 10))
            rows.append((key, disp_id, nm, kind, source, prio, now_t))

        if not rows:
            return 0

        # Deduplicate within the batch by highest priority (then latest entry)
        best_by_key: Dict[str, Tuple[str, str, str, str, str, int, float]] = {}
        for r in rows:
            prev = best_by_key.get(r[0])
            if prev is None or r[5] >= prev[5]:
                best_by_key[r[0]] = r
        final_rows = list(best_by_key.values())

        with self._lock:
            conn = self._connect()
            try:
                self.ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    """
                    INSERT INTO id_names (id_key, display_id, name, kind, source, priority, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id_key) DO UPDATE SET
                        display_id = CASE
                            WHEN excluded.display_id != '' THEN excluded.display_id
                            ELSE id_names.display_id
                        END,
                        name = CASE
                            WHEN excluded.priority >= id_names.priority AND excluded.name != '' THEN excluded.name
                            ELSE id_names.name
                        END,
                        kind = CASE
                            WHEN excluded.priority >= id_names.priority AND excluded.kind != '' THEN excluded.kind
                            ELSE id_names.kind
                        END,
                        source = CASE
                            WHEN excluded.priority >= id_names.priority AND excluded.source != '' THEN excluded.source
                            ELSE id_names.source
                        END,
                        priority = MAX(id_names.priority, excluded.priority),
                        updated_at = CASE
                            WHEN excluded.priority >= id_names.priority THEN excluded.updated_at
                            ELSE id_names.updated_at
                        END
                    """,
                    final_rows,
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()
        return len(final_rows)

    def get_data_version(self) -> int:
        if not os.path.exists(self.db_path):
            return 0
        try:
            conn = sqlite3.connect(self.db_path, timeout=2.0)
            try:
                row = conn.execute("PRAGMA data_version").fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception:
            return 0

    def load_all_names(self) -> Tuple[Dict[str, str], int]:
        """Returns `(normalized_id_key -> name, data_version)` from SQLite."""
        if not os.path.exists(self.db_path):
            return {}, 0
        try:
            conn = sqlite3.connect(self.db_path, timeout=2.5)
            try:
                self.ensure_schema(conn)
                ver_row = conn.execute("PRAGMA data_version").fetchone()
                d_ver = int(ver_row[0]) if ver_row else 0
                cur = conn.execute("SELECT id_key, name FROM id_names WHERE name != ''")
                out = {str(k): str(v) for k, v in cur.fetchall() if k and v}
                return out, d_ver
            finally:
                conn.close()
        except Exception:
            return {}, 0

    def seed_from_workspace(self, base_dir: str) -> int:
        """
        Incrementally ingests workspace sources whose `(mtime, size)` changed since
        the last sync:
          1. `.wiu_address_cache.json` (`wiu_cache`, priority 10)
          2. `*wiu_discovery.json` in root / `config/` / `layouts/` (`discovery`, priority 20)
          3. `layouts/*.json` (`layout`, priority 50)
        Returns total number of records upserted.
        """
        base_abs = os.path.abspath(base_dir or ".")
        candidates: List[Tuple[str, str]] = []

        cache_fp = os.path.join(base_abs, ".wiu_address_cache.json")
        if os.path.isfile(cache_fp):
            candidates.append((cache_fp, "wiu_cache"))

        seen_disc = set()
        for pat in (
            os.path.join(base_abs, "*wiu_discovery.json"),
            os.path.join(base_abs, "config", "*wiu_discovery.json"),
            os.path.join(base_abs, "layouts", "*wiu_discovery.json"),
        ):
            for fp in sorted(glob.glob(pat)):
                ap = os.path.abspath(fp)
                if ap not in seen_disc and os.path.isfile(ap):
                    seen_disc.add(ap)
                    candidates.append((ap, "discovery"))

        layouts_dir = os.path.join(base_abs, "layouts")
        if os.path.isdir(layouts_dir):
            for fp in sorted(glob.glob(os.path.join(layouts_dir, "*.json"))):
                if fp.endswith("_wiu_discovery.json"):
                    continue
                if os.path.isfile(fp):
                    candidates.append((os.path.abspath(fp), "layout"))

        if not candidates:
            return 0

        prev_meta: Dict[str, Tuple[float, int]] = {}
        try:
            with self._lock:
                conn = self._connect()
                try:
                    self.ensure_schema(conn)
                    cnt_row = conn.execute("SELECT COUNT(*) FROM id_names").fetchone()
                    has_rows = bool(cnt_row and int(cnt_row[0]) > 0)
                    if has_rows:
                        for sp, mt, sz in conn.execute("SELECT source_path, mtime, size FROM sync_meta").fetchall():
                            prev_meta[str(sp)] = (float(mt), int(sz))
                finally:
                    conn.close()
        except Exception:
            prev_meta = {}

        to_parse: List[Tuple[str, str, float, int]] = []
        for fp, src in candidates:
            try:
                st = os.stat(fp)
                mt = float(st.st_mtime)
                sz = int(st.st_size)
            except OSError:
                continue
            prev = prev_meta.get(fp)
            if prev is not None and abs(prev[0] - mt) < 1e-3 and prev[1] == sz:
                continue
            to_parse.append((fp, src, mt, sz))

        if not to_parse:
            return 0

        batch: List[Tuple[str, str, str, str]] = []
        parsed_meta: List[Tuple[str, float, int]] = []
        for fp, src, mt, sz in to_parse:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if src == "layout":
                batch.extend(extract_pairs_from_layout_dict(data))
            else:
                batch.extend(extract_pairs_from_wiu_cache_dict(data, source=src))
            parsed_meta.append((fp, mt, sz))

        written = 0
        if batch:
            written = self.upsert_many(batch)

        if parsed_meta:
            try:
                with self._lock:
                    conn = self._connect()
                    try:
                        self.ensure_schema(conn)
                        conn.execute("BEGIN IMMEDIATE")
                        conn.executemany(
                            """
                            INSERT INTO sync_meta (source_path, mtime, size)
                            VALUES (?, ?, ?)
                            ON CONFLICT(source_path) DO UPDATE SET
                                mtime = excluded.mtime,
                                size = excluded.size
                            """,
                            parsed_meta,
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                    finally:
                        conn.close()
            except Exception:
                pass
        return written
