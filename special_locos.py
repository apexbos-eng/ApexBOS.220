# -*- coding: utf-8 -*-
"""
special_locos.py - Watched / Special Locomotive Tracker, Multi-ID Resolver & Position Fusion.

Copyright (c) 2026 AB. Licensed under the MIT License.

Python 3.6+ compatible, zero third-party dependencies.
Maintains a user-configurable watchlist (`config/special_locos.json`) of special
locomotives (heritage units, inspection trains, specific road numbers) identified
by any combination of human name, aliases, CTC IDs, 24-bit radio IDs, DPU/TRID,
and HOT/EOT IDs.

Design principles:
  - Dual Gating: Tracking runs ONLY when (len(watchlist) > 0) AND either
    `special_locos_panel` is present in the layout OR `special_locos_track_in_boards`
    is enabled alongside a Train Board / EMP Panel. Otherwise ingest returns in O(1).
  - O(1) Normalized Hash-Map Lookup: All aliases, hex/dec radio IDs, 5-digit EOTs,
    DPU/TRIDs, and CTC IDs are normalized and pre-indexed on load/reload.
  - Multi-Source Position & Direction Fusion: Combines on-board GPS, georeferenced
    layout elements (CTC/WIU/PTC track), Banc multi-SDR RF triangulation, and
    consecutive-fix bearing inference.
"""

import json
import math
import os
import re
import threading
import time
from collections import deque
from functools import lru_cache
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

try:
    from install_utils import invoke_file_dialog_with_pump, open_native_file_dialog
except Exception:
    invoke_file_dialog_with_pump = None
    open_native_file_dialog = None


DEFAULT_SPECIAL_LOCOS_REL_PATH = os.path.join("config", "special_locos.json")

DEFAULT_MAX_PKT_HISTORY = 0
DEFAULT_MAX_LOC_HISTORY = 25
DEFAULT_HISTORY_RETENTION_SEC = 10800.0

SPECIAL_LOCO_COLOR_PRESETS: List[Tuple[str, str]] = [
    ("#FFD166", "Gold"),
    ("#00E5FF", "Cyan"),
    ("#FF7A59", "Orange"),
    ("#FF66D9", "Magenta"),
    ("#7CFF6B", "Lime"),
    ("#C792EA", "Violet"),
]

# Tier rank & staleness windows (seconds) before a coarser fresher fix overrides
TIER_GPS = 4
TIER_ELEMENT = 3
TIER_RF_EST = 2
TIER_BASE_COARSE = 1

TIER_STALE_SEC = {
    TIER_GPS: 180.0,
    TIER_ELEMENT: 120.0,
    TIER_RF_EST: 90.0,
    TIER_BASE_COARSE: 45.0,
}

TIER_DEFAULT_RADIUS_MI = {
    TIER_GPS: 0.05,
    TIER_ELEMENT: 0.25,
    TIER_RF_EST: 3.0,
    TIER_BASE_COARSE: 12.0,
}

TIER_SOURCE_LABEL = {
    TIER_GPS: "GPS",
    TIER_ELEMENT: "Layout",
    TIER_RF_EST: "RF Est",
    TIER_BASE_COARSE: "Base",
}

_LOCO_DOT_PLUS_RE = re.compile(
    r"^[lL]\.([A-Za-z]{1,6})(?:\.([A-Za-z0-9_-]{1,16}))?(?:\+([A-Za-z0-9]{1,8}))?(?:@.*)?$"
)


def haversine_miles_coords(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points in statute miles."""
    r_mi = 3958.7613
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dl / 2.0) ** 2)
    return 2.0 * r_mi * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def bearing_degrees_and_cardinal(lat1: float, lon1: float, lat2: float, lon2: float) -> Tuple[float, str]:
    """Computes compass bearing (0..360 deg, 0=N) and 8-point cardinal direction."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    idx = int((deg + 22.5) // 45.0) % 8
    return round(deg, 1), dirs[idx]


@lru_cache(maxsize=512)
def _parse_hex_color_rgb_cached(raw: str, default: Tuple[int, int, int]) -> Tuple[int, int, int]:
    if raw.startswith("#"):
        h = raw[1:]
        if len(h) == 6:
            try:
                return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
            except ValueError:
                pass
        elif len(h) == 3:
            try:
                return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16))
            except ValueError:
                pass
    return default


def parse_hex_color_rgb(color_str: Any, default: Tuple[int, int, int] = (255, 209, 102)) -> Tuple[int, int, int]:
    """Converts '#RRGGBB' (or '#RGB') color strings into an RGB 3-tuple."""
    raw = str(color_str or "").strip()
    if not raw:
        return default
    return _parse_hex_color_rgb_cached(raw, default)


def split_id_list_field(raw: Any) -> List[str]:
    """Splits comma/semicolon/newline separated ID strings into clean unique tokens."""
    if isinstance(raw, (list, tuple)):
        items = [str(x or "").strip() for x in raw]
    else:
        items = [p.strip() for p in re.split(r"[,;\n]+", str(raw or ""))]
    out: List[str] = []
    seen = set()
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


@lru_cache(maxsize=2048)
def _norm_road_name_tokens_cached(s: str) -> Tuple[str, ...]:
    s_clean = re.sub(r"[^\x20-\x7e]", "", s).strip()
    if "@" in s_clean:
        s_clean = s_clean.split("@", 1)[0].strip()
    if not s_clean:
        return ()
    tokens = set()
    m = _LOCO_DOT_PLUS_RE.match(s_clean)
    if m and (m.group(2) is not None or m.group(3) is not None):
        rr = m.group(1).upper()
        mid = m.group(2)
        plus = m.group(3)
        if plus is not None:
            pref = mid.upper() if (mid and mid.isalpha() and mid.lower() not in ("loc", "loco", "unit", "eng", "l")) else rr
            tokens.add(f"{pref}{plus.upper()}")
            tokens.add(f"{pref} {plus.upper()}")
        elif mid is not None:
            mid_u = mid.upper()
            if mid_u.isdigit():
                tokens.add(f"{rr}{mid_u}")
                tokens.add(f"{rr} {mid_u}")
            else:
                tokens.add(mid_u)
                compact_m = re.sub(r"[\s\-_]+", "", mid_u)
                if compact_m:
                    tokens.add(compact_m)
                spaced_m = re.sub(r"[\-_]+", " ", mid_u).strip()
                if spaced_m:
                    tokens.add(spaced_m)
        tokens.add(s_clean.upper())
        return tuple(sorted(tokens))

    up = re.sub(r"\s+", " ", s_clean.upper()).strip()
    if up:
        tokens.add(up)
        compact = re.sub(r"[\s\-_]+", "", up)
        if compact:
            tokens.add(compact)
    return tuple(sorted(tokens))


def _norm_road_name_tokens(raw: Any) -> List[str]:
    """Returns canonical matching tokens for road names/aliases like 'UP 9324', 'l.UP+9324@emp.ic', or 'l.up.up_2690'."""
    s = str(raw or "").replace("\ufffd", "").strip()
    if not s:
        return []
    return list(_norm_road_name_tokens_cached(s))


@lru_cache(maxsize=2048)
def _expand_radio_tokens_cached(s: str) -> Tuple[str, ...]:
    tokens = set()
    up = s.upper()
    tokens.add(up)
    num_val: Optional[int] = None
    if up.startswith("0X"):
        try:
            num_val = int(up, 16)
        except ValueError:
            num_val = None
    elif up.isdigit():
        try:
            num_val = int(up, 10)
        except ValueError:
            num_val = None
    elif all(c in "0123456789ABCDEF" for c in up) and any(c in "ABCDEF" for c in up):
        try:
            num_val = int(up, 16)
        except ValueError:
            num_val = None
    if num_val is not None and num_val >= 0:
        tokens.add(str(num_val))
        hx = format(num_val, "X")
        tokens.add(hx)
        tokens.add(f"0X{hx}")
        if num_val <= 0xFFFFFF:
            hx6 = format(num_val, "06X")
            tokens.add(hx6)
            tokens.add(f"0X{hx6}")
    return tuple(sorted(tokens))


def _expand_radio_tokens(raw: Any) -> List[str]:
    """Expands decimal or hex radio IDs into canonical decimal and uppercase hex tokens."""
    s = str(raw or "").strip()
    if not s:
        return []
    return list(_expand_radio_tokens_cached(s))


@lru_cache(maxsize=2048)
def _expand_eot_tokens_cached(s: str) -> Tuple[str, ...]:
    tokens = {s}
    for prefix in ("EOT:", "HOT:", "EOT#", "HOT#"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
            tokens.add(s)
    if s.isdigit():
        tokens.add(str(int(s)))
        tokens.add(s.zfill(5))
    return tuple(sorted(tokens))


def _expand_eot_tokens(raw: Any) -> List[str]:
    s = str(raw or "").strip().upper()
    if not s:
        return []
    return list(_expand_eot_tokens_cached(s))


@lru_cache(maxsize=2048)
def _expand_dpu_tokens_cached(s: str) -> Tuple[str, ...]:
    tokens = {s}
    body = s
    if s.startswith("TRID:") or s.startswith("DPU:"):
        body = s.split(":", 1)[1].strip()
    if body:
        tokens.add(body)
        for t in _expand_radio_tokens_cached(body):
            tokens.add(t)
        if body.isdigit():
            tokens.add(f"TRID:{int(body)}")
        elif all(c in "0123456789ABCDEF" for c in body):
            try:
                nv = int(body, 16)
                tokens.add(str(nv))
                hx = format(nv, "X")
                tokens.add(hx)
                tokens.add(f"0X{hx}")
                if nv <= 0xFFFFFF:
                    tokens.add(format(nv, "06X"))
                    tokens.add(f"0X{format(nv, '06X')}")
            except ValueError:
                pass
    return tuple(sorted(tokens))


def _expand_dpu_tokens(raw: Any) -> List[str]:
    s = str(raw or "").strip().upper()
    if not s:
        return []
    return list(_expand_dpu_tokens_cached(s))


def normalize_loco_entry(raw: dict, idx: int = 0) -> Optional[dict]:
    """Normalizes one raw watchlist dict into canonical schema."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or raw.get("human_name") or raw.get("key") or raw.get("id") or "").strip()
    if not name:
        return None
    raw_key = str(raw.get("key") or raw.get("id") or "").strip()
    if not raw_key:
        raw_key = re.sub(r"[^A-Za-z0-9_]+", "_", name.upper()).strip("_") or f"LOCO_{idx + 1}"

    color_str = str(raw.get("color") or SPECIAL_LOCO_COLOR_PRESETS[idx % len(SPECIAL_LOCO_COLOR_PRESETS)][0]).strip()
    if not color_str.startswith("#"):
        color_str = SPECIAL_LOCO_COLOR_PRESETS[idx % len(SPECIAL_LOCO_COLOR_PRESETS)][0]

    return {
        "key": raw_key,
        "name": name,
        "aliases": split_id_list_field(raw.get("aliases")),
        "ctc_ids": split_id_list_field(raw.get("ctc_ids")),
        "radio_ids": split_id_list_field(raw.get("radio_ids")),
        "dpu_ids": split_id_list_field(raw.get("dpu_ids")),
        "hot_eot_ids": split_id_list_field(raw.get("hot_eot_ids")),
        "color": color_str,
        "notes": str(raw.get("notes") or "").strip(),
    }


def resolve_special_locos_filepath(
    filepath: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> str:
    """Resolves the special_locos.json path cleanly across project root, config_dir, CWD, and script dir."""
    mod_dir = os.path.dirname(os.path.abspath(__file__))

    def _project_root_candidates(cfg_d: Optional[str]) -> List[str]:
        dirs: List[str] = []
        if cfg_d:
            abs_c = os.path.abspath(cfg_d)
            base_c = os.path.basename(abs_c).lower()
            # Never treat 'layouts' or 'config' subdir as the root that owns 'config/special_locos.json'
            if base_c in ("layouts", "config"):
                parent_c = os.path.dirname(abs_c)
                if parent_c:
                    dirs.append(parent_c)
            dirs.append(abs_c)
        for fb in (os.getcwd(), mod_dir):
            abs_fb = os.path.abspath(fb)
            if abs_fb not in dirs:
                dirs.append(abs_fb)
        return dirs

    cand = str(filepath or "").strip()
    if cand:
        exp = os.path.expanduser(cand)
        if os.path.isabs(exp):
            return os.path.normpath(exp)
        base_dirs = _project_root_candidates(config_dir)
        for d in base_dirs:
            p = os.path.join(d, exp)
            if os.path.isfile(p):
                return os.path.normpath(p)
        # Also allow bare filename placed directly inside <root>/config/<exp>
        for d in base_dirs:
            p_sub = os.path.join(d, "config", os.path.basename(exp))
            if os.path.isfile(p_sub):
                return os.path.normpath(p_sub)
        return os.path.normpath(os.path.join(base_dirs[0], exp))

    base_dirs = _project_root_candidates(config_dir)
    for d in base_dirs:
        p_cfg = os.path.join(d, DEFAULT_SPECIAL_LOCOS_REL_PATH)
        if os.path.isfile(p_cfg):
            return os.path.normpath(p_cfg)
        # If caller explicitly passed a 'config' dir directly, also check '<config_dir>/special_locos.json'
        if os.path.basename(d).lower() == "config":
            p_direct = os.path.join(d, "special_locos.json")
            if os.path.isfile(p_direct):
                return os.path.normpath(p_direct)
    return os.path.normpath(os.path.join(base_dirs[0], DEFAULT_SPECIAL_LOCOS_REL_PATH))


def resolve_global_special_locos_filepath(config_dir: Optional[str] = None) -> str:
    """Resolves the single global special_locos.json path independently of any layout file."""
    mod_dir = os.path.dirname(os.path.abspath(__file__))

    def _root_pair(raw_d: Optional[str]) -> List[str]:
        out: List[str] = []
        if not raw_d:
            return out
        abs_d = os.path.abspath(raw_d)
        if os.path.basename(abs_d).lower() in ("layouts", "config"):
            parent_d = os.path.dirname(abs_d)
            if parent_d:
                out.append(parent_d)
        if abs_d not in out:
            out.append(abs_d)
        return out

    def _cfg_special_in_root(root: str) -> Optional[str]:
        for cfg_cand in (os.path.join(root, "config.json"), os.path.join(root, "config", "config.json")):
            if os.path.isfile(cfg_cand):
                try:
                    with open(cfg_cand, "r", encoding="utf-8") as cf:
                        cd = json.load(cf)
                    if isinstance(cd, dict):
                        eng_s = cd.get("engine") if isinstance(cd.get("engine"), dict) else {}
                        raw_sf = str(eng_s.get("special_locos_file") or cd.get("special_locos_file") or "").strip()
                        if raw_sf:
                            return resolve_special_locos_filepath(raw_sf, config_dir=root)
                except Exception:
                    pass
        return None

    # 1. If an explicit base config_dir was given (e.g. Engine._base_config_dir), check its config/watchlist first
    explicit_roots = _root_pair(config_dir)
    for er in explicit_roots:
        res_explicit = _cfg_special_in_root(er)
        if res_explicit:
            return res_explicit
        default_in_er = os.path.join(er, DEFAULT_SPECIAL_LOCOS_REL_PATH)
        if os.path.isfile(default_in_er):
            return os.path.normpath(default_in_er)

    # 2. Fall back to workspace/application global config.json (CWD, then module dir)
    global_roots: List[str] = []
    for raw_d in (os.getcwd(), mod_dir):
        for r in _root_pair(raw_d):
            if r not in global_roots:
                global_roots.append(r)
    for gr in global_roots:
        res_g = _cfg_special_in_root(gr)
        if res_g:
            return res_g

    return resolve_special_locos_filepath(None, config_dir=config_dir or (global_roots[0] if global_roots else None))


def load_special_locos_file(filepath: str) -> List[dict]:
    """Loads and normalizes special locomotives list from JSON. Returns [] if file is absent."""
    if not filepath or not os.path.isfile(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        raw_list = data.get("locomotives") or data.get("special_locos") or data.get("entries") or []
    else:
        raw_list = []
    out: List[dict] = []
    seen_keys = set()
    for idx, item in enumerate(raw_list):
        norm = normalize_loco_entry(item, idx=idx)
        if norm:
            k = norm["key"]
            if k in seen_keys:
                k = f"{k}_{idx + 1}"
                norm["key"] = k
            seen_keys.add(k)
            out.append(norm)
    return out


def save_special_locos_file(filepath: str, entries: List[dict], create_backup: bool = True) -> str:
    """Atomically writes special_locos.json (and optional `.bak` backup of existing file)."""
    abs_path = os.path.abspath(os.path.expanduser(filepath))
    parent_dir = os.path.dirname(abs_path) or os.getcwd()
    os.makedirs(parent_dir, exist_ok=True)

    norm_entries: List[dict] = []
    seen_keys = set()
    for idx, raw in enumerate(entries or []):
        norm = normalize_loco_entry(raw, idx=idx)
        if norm:
            if norm["key"] in seen_keys:
                norm["key"] = f"{norm['key']}_{idx + 1}"
            seen_keys.add(norm["key"])
            norm_entries.append(norm)

    if create_backup and os.path.isfile(abs_path):
        bak_path = abs_path + ".bak"
        try:
            with open(abs_path, "rb") as rf:
                old_bytes = rf.read()
            tmp_bak = bak_path + ".tmp"
            with open(tmp_bak, "wb") as bf:
                bf.write(old_bytes)
            os.replace(tmp_bak, bak_path)
        except Exception:
            pass

    payload = {
        "version": 1,
        "locomotives": norm_entries,
    }
    tmp_path = abs_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp_path, abs_path)
    return abs_path


def validate_special_loco_entries(entries: List[dict]) -> List[str]:
    """Validates watchlist entries for missing names, invalid colors, or duplicate IDs across units."""
    warnings: List[str] = []
    seen_names: Dict[str, str] = {}
    seen_ids: Dict[str, Tuple[str, str]] = {}

    for idx, raw in enumerate(entries or []):
        norm = normalize_loco_entry(raw, idx=idx)
        if not norm:
            warnings.append(f"Row {idx + 1}: Missing locomotive name.")
            continue
        disp = norm["name"]
        row_sig = f"ROW_{idx}"
        for tok in _norm_road_name_tokens(disp):
            if tok in seen_names and seen_names[tok][0] != row_sig:
                warnings.append(f"Duplicate locomotive name '{disp}' (conflicts with '{seen_names[tok][1]}').")
                break
            seen_names[tok] = (row_sig, disp)

        col_raw = str(norm.get("color") or "").strip()
        if col_raw and not re.match(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", col_raw):
            warnings.append(f"{disp}: Invalid hex color '{col_raw}' (expected #RRGGBB).")

        for rad in norm["radio_ids"]:
            toks_r = _expand_radio_tokens(rad)
            rad_u = rad.strip().upper()
            if (rad_u.startswith("0X") and not any(t.isdigit() for t in toks_r)) or (
                not rad_u.isdigit() and not rad_u.startswith("0X") and not any(t.isdigit() for t in toks_r)
            ):
                warnings.append(f"{disp}: Invalid Radio ID '{rad}' (expected decimal or 0xHEX).")
            for tok in toks_r:
                k_tag = f"RADIO:{tok}"
                if k_tag in seen_ids and seen_ids[k_tag][0] != row_sig:
                    warnings.append(f"{disp}: Radio ID '{rad}' also assigned to {seen_ids[k_tag][1]}.")
                    break
                seen_ids[k_tag] = (row_sig, disp)
        for eot in norm["hot_eot_ids"]:
            for tok in _expand_eot_tokens(eot):
                k_tag = f"EOT:{tok}"
                if k_tag in seen_ids and seen_ids[k_tag][0] != row_sig:
                    warnings.append(f"{disp}: EOT/HOT ID '{eot}' also assigned to {seen_ids[k_tag][1]}.")
                    break
                seen_ids[k_tag] = (row_sig, disp)
        for dpu in norm["dpu_ids"]:
            toks_d = _expand_dpu_tokens(dpu)
            dpu_u = dpu.strip().upper()
            if dpu_u.startswith("0X") and not any(t.isdigit() for t in toks_d):
                warnings.append(f"{disp}: Invalid DPU ID '{dpu}' (expected hex/decimal).")
            for tok in toks_d:
                k_tag = f"DPU:{tok}"
                if k_tag in seen_ids and seen_ids[k_tag][0] != row_sig:
                    warnings.append(f"{disp}: DPU ID '{dpu}' also assigned to {seen_ids[k_tag][1]}.")
                    break
                seen_ids[k_tag] = (row_sig, disp)
        for ctc in norm["ctc_ids"]:
            c_up = ctc.strip().upper()
            k_tag = f"CTC:{c_up}"
            if k_tag in seen_ids and seen_ids[k_tag][0] != row_sig:
                warnings.append(f"{disp}: CTC ID '{ctc}' also assigned to {seen_ids[k_tag][1]}.")
            else:
                seen_ids[k_tag] = (row_sig, disp)
    return warnings


class SpecialLocoTracker:
    """
    O(1)-indexed runtime tracker for special/watched locomotives with multi-source
    location + heading fusion and bounded per-unit packet/location history.
    """

    def __init__(
        self,
        x: float = 0.0,
        y: float = 0.0,
        max_len: int = 10,
        width: int = 640,
        height: int = 200,
        watchlist_path: Optional[str] = None,
        config_dir: Optional[str] = None,
        track_in_boards_cfg: bool = False,
        max_packet_history: int = DEFAULT_MAX_PKT_HISTORY,
        max_location_history: int = DEFAULT_MAX_LOC_HISTORY,
        history_retention_sec: float = DEFAULT_HISTORY_RETENTION_SEC,
    ):
        self.x: float = float(x)
        self.y: float = float(y)
        self.max_len: int = max(1, int(max_len or 10))
        self.width: int = int(width or 640)
        self.height: int = int(height or 200)
        self.config_dir: Optional[str] = config_dir
        self.watchlist_path: str = resolve_special_locos_filepath(watchlist_path, config_dir=config_dir)
        if max_packet_history is None or int(max_packet_history) <= 0:
            self.max_packet_history: int = 0
        else:
            self.max_packet_history = max(5, int(max_packet_history))
        self.max_location_history: int = max(5, int(max_location_history or DEFAULT_MAX_LOC_HISTORY))
        self.history_retention_sec: float = max(0.0, float(history_retention_sec if history_retention_sec is not None else DEFAULT_HISTORY_RETENTION_SEC))

        # Dual gate state
        self.panel_in_layout: bool = False
        self.boards_in_layout: bool = False
        self.track_in_boards_cfg: bool = bool(track_in_boards_cfg)

        self._lock = threading.RLock()
        self._version: int = 0
        self.packets_matched: int = 0
        self._entries: Dict[str, dict] = {}
        self._entry_order: List[str] = []
        self._runtime: Dict[str, dict] = {}
        self._pkt_history: Dict[str, deque] = {}
        self._loc_history: Dict[str, deque] = {}

        # O(1) inverted hash maps
        self._name_index: Dict[str, str] = {}
        self._radio_index: Dict[str, str] = {}
        self._dpu_index: Dict[str, str] = {}
        self._eot_index: Dict[str, str] = {}
        self._ctc_exact_index: Dict[str, str] = {}
        self._ctc_prefix_list: List[Tuple[str, str]] = []
        self._elem_by_ctc: Dict[str, List[dict]] = {}
        self._base_elements: List[Tuple[str, str, Tuple[float, float, str]]] = []
        self._indexed_elem_sig: Optional[Tuple[int, int]] = None
        self._last_prune_ts: Dict[str, float] = {}
        self._train_sync_cache: Dict[int, Tuple[tuple, Optional[Tuple[str, str, str, str]]]] = {}
        self._train_sync_cache_ver: int = -1
        self._train_sync_cache_elem_sig: Optional[Tuple[int, int]] = None
        self._state_cache: Optional[dict] = None
        self._state_cache_sig: Optional[tuple] = None
        self._state_cache_prune_ts: float = 0.0

        self.reload(self.watchlist_path)

    @property
    def enabled(self) -> bool:
        """Dual Gate: non-empty watchlist AND (special_locos_panel in layout OR opted-in board tracking)."""
        if not self._entries:
            return False
        return bool(self.panel_in_layout or (self.track_in_boards_cfg and self.boards_in_layout))

    def set_gates(
        self,
        panel_in_layout: Optional[bool] = None,
        boards_in_layout: Optional[bool] = None,
        track_in_boards_cfg: Optional[bool] = None,
    ):
        if panel_in_layout is not None:
            self.panel_in_layout = bool(panel_in_layout)
        if boards_in_layout is not None:
            self.boards_in_layout = bool(boards_in_layout)
        if track_in_boards_cfg is not None:
            self.track_in_boards_cfg = bool(track_in_boards_cfg)

    def reload(self, filepath: Optional[str] = None, config_dir: Optional[str] = None) -> int:
        """Reloads watchlist JSON and rebuilds O(1) lookup indexes, preserving runtime detections where keys match."""
        if config_dir is not None:
            self.config_dir = config_dir
        resolved = resolve_special_locos_filepath(filepath or self.watchlist_path, config_dir=self.config_dir)
        self.watchlist_path = resolved
        try:
            loaded = load_special_locos_file(resolved)
        except Exception:
            loaded = []
        return self.load_entries(loaded)

    def load_entries(self, entries: List[dict]) -> int:
        """Loads normalized entries into memory and rebuilds inverted indexes."""
        with self._lock:
            new_entries: Dict[str, dict] = {}
            new_order: List[str] = []
            for idx, item in enumerate(entries or []):
                norm = normalize_loco_entry(item, idx=idx)
                if not norm:
                    continue
                k = norm["key"]
                if k in new_entries:
                    k = f"{k}_{idx + 1}"
                    norm["key"] = k
                new_entries[k] = norm
                new_order.append(k)

            self._entries = new_entries
            self._entry_order = new_order

            # Preserve live state for surviving keys; prune deleted keys
            for old_k in list(self._runtime.keys()):
                if old_k not in new_entries:
                    self._runtime.pop(old_k, None)
                    self._pkt_history.pop(old_k, None)
                    self._loc_history.pop(old_k, None)

            for k in new_order:
                if k not in self._runtime:
                    self._runtime[k] = self._new_runtime_record(new_entries[k])
                else:
                    self._runtime[k]["name"] = new_entries[k]["name"]
                    self._runtime[k]["color"] = new_entries[k]["color"]
                    self._runtime[k]["notes"] = new_entries[k]["notes"]
                pkt_maxlen = self.max_packet_history if self.max_packet_history > 0 else None
                if k not in self._pkt_history:
                    self._pkt_history[k] = deque(maxlen=pkt_maxlen)
                else:
                    self._pkt_history[k] = deque(self._pkt_history[k], maxlen=pkt_maxlen)
                if k not in self._loc_history:
                    self._loc_history[k] = deque(maxlen=self.max_location_history)
                else:
                    self._loc_history[k] = deque(self._loc_history[k], maxlen=self.max_location_history)

            self._rebuild_index()
            self._last_prune_ts.clear()
            self._train_sync_cache.clear()
            self._state_cache = None
            self._version += 1
            return len(self._entry_order)

    def _prune_history_locked(self, wk: str, now_ts: float, force: bool = False) -> bool:
        """Drops expired packet & location breadcrumbs older than `history_retention_sec`. Returns True if any pruned."""
        ret = self.history_retention_sec
        if ret <= 0.0:
            return False
        if (not force) and ret >= 30.0:
            last_p = self._last_prune_ts.get(wk, -1e18)
            if abs(now_ts - last_p) < 5.0:
                return False
        self._last_prune_ts[wk] = now_ts
        cutoff = now_ts - ret
        pruned = False
        pkt_q = self._pkt_history.get(wk)
        if pkt_q:
            while pkt_q and float(pkt_q[0].get("ts") or 0.0) < cutoff:
                pkt_q.popleft()
                pruned = True
        loc_q = self._loc_history.get(wk)
        if loc_q:
            while loc_q and float(loc_q[0].get("ts") or 0.0) < cutoff:
                loc_q.popleft()
                pruned = True
        return pruned

    def _new_runtime_record(self, cfg: dict) -> dict:
        return {
            "key": cfg["key"],
            "name": cfg["name"],
            "color": cfg["color"],
            "notes": cfg.get("notes", ""),
            "spotted": False,
            "last_seen": 0.0,
            "cleared_at": 0.0,
            "packet_count": 0,
            "matched_via": "",
            "matched_id": "",
            "last_proto": "",
            "last_channel": None,
            "last_rssi": None,
            "speed_mph": None,
            "direction": "---",
            "heading_deg": None,
            "heading_cardinal": "",
            "best_lat": None,
            "best_lon": None,
            "best_radius_mi": None,
            "best_source": "",
            "best_tier": 0,
            "best_ts": 0.0,
            "best_location_label": "",
            "last_summary": "",
        }

    def _rebuild_index(self):
        self._name_index = {}
        self._radio_index = {}
        self._dpu_index = {}
        self._eot_index = {}
        self._ctc_exact_index = {}
        self._ctc_prefix_list = []

        for k in self._entry_order:
            cfg = self._entries[k]
            for nm in [cfg["name"]] + list(cfg.get("aliases") or []):
                for tok in _norm_road_name_tokens(nm):
                    self._name_index.setdefault(tok, k)
            for rad in (cfg.get("radio_ids") or []):
                for tok in _expand_radio_tokens(rad):
                    self._radio_index.setdefault(tok, k)
            for dpu in (cfg.get("dpu_ids") or []):
                for tok in _expand_dpu_tokens(dpu):
                    self._dpu_index.setdefault(tok, k)
            for eot in (cfg.get("hot_eot_ids") or []):
                for tok in _expand_eot_tokens(eot):
                    self._eot_index.setdefault(tok, k)
            for ctc in (cfg.get("ctc_ids") or []):
                c_up = str(ctc or "").strip().upper()
                if not c_up:
                    continue
                if c_up.endswith("*"):
                    pref = c_up.rstrip("*").strip()
                    if pref:
                        self._ctc_prefix_list.append((pref, k))
                else:
                    self._ctc_exact_index.setdefault(c_up, k)
                    # Also allow short prefix match if dotted CP station (e.g. 'UP.YUMA.CP12')
                    self._ctc_prefix_list.append((c_up + ".", k))

    def index_layout_elements(self, elements: Optional[Dict[str, Any]]):
        """Caches layout element references keyed by CTC / WIU and Base stations for fast O(1) GPS lookup."""
        by_ctc: Dict[str, List[Any]] = {}
        bases: List[Tuple[str, str, Tuple[float, float, str]]] = []
        if isinstance(elements, dict):
            for el in elements.values():
                is_d = isinstance(el, dict)
                cid = str((el.get("ctc_id") or "") if is_d else (getattr(el, "ctc_id", None) or "")).strip().upper()
                if cid:
                    by_ctc.setdefault(cid, []).append(el)
                et = el.get("elem_type") if is_d else getattr(el, "elem_type", None)
                if et == "base":
                    g = self._extract_el_gps(el)
                    if g:
                        el_wiu = str((el.get("wiu_id") or "") if is_d else (getattr(el, "wiu_id", "") or "")).strip()
                        el_ch = str((el.get("channel") or "") if is_d else (getattr(el, "channel", "") or "")).strip()
                        bases.append((el_wiu, el_ch, g))
            self._indexed_elem_sig = (id(elements), len(elements))
        else:
            self._indexed_elem_sig = None
        self._elem_by_ctc = by_ctc
        self._base_elements = bases

    def match_identifiers(
        self,
        names: Iterable[Any] = (),
        radio_ids: Iterable[Any] = (),
        dpu_ids: Iterable[Any] = (),
        eot_ids: Iterable[Any] = (),
        ctc_ids: Iterable[Any] = (),
    ) -> Optional[Tuple[str, str, str]]:
        """
        O(1) multi-field identifier lookup.
        Returns `(watch_key, matched_via, matched_token)` or None.
        """
        if not self._entries:
            return None
        name_idx = self._name_index
        if names and name_idx:
            for nm in names:
                if nm is None:
                    continue
                s = str(nm).replace("\ufffd", "").strip()
                if not s:
                    continue
                for tok in _norm_road_name_tokens_cached(s):
                    wk = name_idx.get(tok)
                    if wk:
                        return (wk, "Loco Name", s)
        eot_idx = self._eot_index
        if eot_ids and eot_idx:
            for eot in eot_ids:
                if eot is None:
                    continue
                s = str(eot).strip()
                if not s:
                    continue
                for tok in _expand_eot_tokens_cached(s.upper()):
                    wk = eot_idx.get(tok)
                    if wk:
                        return (wk, "HOT/EOT", s)
        dpu_idx = self._dpu_index
        if dpu_ids and dpu_idx:
            for dpu in dpu_ids:
                if dpu is None:
                    continue
                s = str(dpu).strip()
                if s in ("", "0", "00"):
                    continue
                for tok in _expand_dpu_tokens_cached(s.upper()):
                    wk = dpu_idx.get(tok)
                    if wk:
                        return (wk, "DPU", s)
        rad_idx = self._radio_index
        if radio_ids and rad_idx:
            for rad in radio_ids:
                if rad is None:
                    continue
                s = str(rad).strip()
                if not s:
                    continue
                for tok in _expand_radio_tokens_cached(s):
                    wk = rad_idx.get(tok)
                    if wk:
                        return (wk, "Radio ID", s)
        ctc_exact = self._ctc_exact_index
        ctc_prefs = self._ctc_prefix_list
        if ctc_ids and (ctc_exact or ctc_prefs):
            for ctc in ctc_ids:
                if not ctc:
                    continue
                s = str(ctc).strip()
                c_up = s.upper()
                wk = ctc_exact.get(c_up)
                if wk:
                    return (wk, "CTC ID", s)
                if ctc_prefs:
                    for pref, wk_p in ctc_prefs:
                        if c_up.startswith(pref):
                            return (wk_p, "CTC ID", s)
        return None

    def _match_parsed_packet(self, parsed_pkt: dict, emp_res: Optional[dict] = None) -> Optional[Tuple[str, str, str]]:
        extra_emp = parsed_pkt.get("_emp_extra_") if isinstance(parsed_pkt.get("_emp_extra_"), dict) else None
        if extra_emp is None and isinstance(emp_res, dict) and isinstance(emp_res.get("extra"), dict):
            extra_emp = emp_res.get("extra")
        emp_entry = emp_res.get("entry") if isinstance(emp_res, dict) and isinstance(emp_res.get("entry"), dict) else None

        names = [
            parsed_pkt.get("_loco_"),
            parsed_pkt.get("_loco_raw_"),
            parsed_pkt.get("loco_id"),
            parsed_pkt.get("train_id"),
            parsed_pkt.get("train_name"),
            parsed_pkt.get("_emp_from_"),
            parsed_pkt.get("_emp_to_"),
            extra_emp.get("loco_id") if extra_emp else None,
            emp_entry.get("loco_id") if emp_entry else None,
            emp_entry.get("src") if emp_entry else None,
            emp_entry.get("dst") if emp_entry else None,
        ]
        proto = str(parsed_pkt.get("protocol") or "").strip().lower()
        eot_ids: List[Any] = []
        dpu_ids: List[Any] = []
        radio_ids: List[Any] = [
            parsed_pkt.get("_src_"),
            parsed_pkt.get("_dst_"),
            parsed_pkt.get("_src_n_"),
            parsed_pkt.get("_dst_n_"),
            parsed_pkt.get("radio_id"),
            emp_entry.get("src") if emp_entry else None,
            emp_entry.get("dst") if emp_entry else None,
        ]

        if proto in ("eot", "hot"):
            eot_ids.extend([parsed_pkt.get("eot_id"), parsed_pkt.get("unit_id"), parsed_pkt.get("_node_id_"), parsed_pkt.get("ADDR")])
        elif proto in ("dpu", "dsu", "rlc"):
            dpu_ids.extend([parsed_pkt.get("dpu_id"), parsed_pkt.get("dpu_addr"), parsed_pkt.get("_node_id_"), parsed_pkt.get("ADDR"), parsed_pkt.get("TRID")])
        else:
            if parsed_pkt.get("eot_id") is not None:
                eot_ids.append(parsed_pkt.get("eot_id"))
            if parsed_pkt.get("TRID") not in (None, "", 0, "0"):
                dpu_ids.append(parsed_pkt.get("TRID"))
            if parsed_pkt.get("unit_id") is not None:
                eot_ids.append(parsed_pkt.get("unit_id"))
                radio_ids.append(parsed_pkt.get("unit_id"))
            if parsed_pkt.get("_node_id_") is not None:
                radio_ids.append(parsed_pkt.get("_node_id_"))

        ctc_ids = [
            parsed_pkt.get("_ctc_id_"),
            parsed_pkt.get("ctc_id"),
            parsed_pkt.get("mcp_addr"),
            emp_entry.get("ctc_id") if emp_entry else None,
            emp_entry.get("correlated_ctc") if emp_entry else None,
        ]

        hit = self.match_identifiers(
            names=names,
            radio_ids=radio_ids,
            dpu_ids=dpu_ids,
            eot_ids=eot_ids,
            ctc_ids=ctc_ids,
        )
        if hit:
            wk, via, tok = hit
            if emp_entry and via == "Radio ID":
                via = "EMP"
            elif parsed_pkt.get("is_locomotive") and via in ("Loco Name", "Radio ID"):
                via = "PTC Loco"
            return (wk, via, tok)
        return None

    @staticmethod
    def _extract_el_gps(el: Any) -> Optional[Tuple[float, float, str]]:
        if el is None:
            return None
        if isinstance(el, dict):
            gps = el.get("gps")
            eid = str(el.get("id") or el.get("label") or "")
        else:
            gps = getattr(el, "gps", None)
            eid = str(getattr(el, "id", "") or getattr(el, "label", "") or "")
        if isinstance(gps, (list, tuple)) and len(gps) >= 2:
            try:
                la = float(gps[0])
                lo = float(gps[1])
                if -85.0 <= la <= 85.0 and -180.0 <= lo <= 180.0 and not (la == 0.0 and lo == 0.0):
                    return (la, lo, eid)
            except (ValueError, TypeError):
                pass
        return None

    def _update_best_location(
        self,
        wk: str,
        lat: float,
        lon: float,
        tier: int,
        source_label: str,
        ts: float,
        radius_mi: Optional[float] = None,
        explicit_dir: Optional[str] = None,
        heading_deg: Optional[float] = None,
        heading_cardinal: Optional[str] = None,
    ):
        rec = self._runtime.get(wk)
        if rec is None:
            return
        try:
            la = float(lat)
            lo = float(lon)
        except (ValueError, TypeError):
            return
        if not (-85.0 <= la <= 85.0 and -180.0 <= lo <= 180.0) or (la == 0.0 and lo == 0.0):
            return

        rad = float(radius_mi) if radius_mi is not None else TIER_DEFAULT_RADIUS_MI.get(tier, 1.0)
        cur_tier = int(rec.get("best_tier") or 0)
        cur_ts = float(rec.get("best_ts") or 0.0)
        stale_win = TIER_STALE_SEC.get(cur_tier, 90.0)

        should_accept = (
            rec.get("best_lat") is None
            or tier >= cur_tier
            or (ts - cur_ts) >= stale_win
        )

        if heading_deg is not None and not heading_cardinal:
            dirs8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
            heading_cardinal = dirs8[int((float(heading_deg) + 22.5) // 45.0) % 8]

        # Record location breadcrumb & infer heading from movement (>= 0.05 mi baseline)
        loc_q = self._loc_history.setdefault(wk, deque(maxlen=self.max_location_history))
        if loc_q.maxlen != self.max_location_history:
            loc_q = deque(loc_q, maxlen=self.max_location_history)
            self._loc_history[wk] = loc_q
        self._prune_history_locked(wk, ts)
        if should_accept:
            for prev_pt in reversed(loc_q):
                d_mi = haversine_miles_coords(prev_pt["lat"], prev_pt["lon"], la, lo)
                if d_mi >= 0.05:
                    deg, card = bearing_degrees_and_cardinal(prev_pt["lat"], prev_pt["lon"], la, lo)
                    if heading_deg is None:
                        heading_deg = deg
                    if not heading_cardinal:
                        heading_cardinal = card
                    break
            should_append_pt = True
            if loc_q:
                last_pt = loc_q[-1]
                near_same = haversine_miles_coords(last_pt["lat"], last_pt["lon"], la, lo) < 0.02
                same_src = (str(last_pt.get("source") or "") == str(source_label or ""))
                if near_same and (same_src or (ts - last_pt.get("ts", 0.0)) < 15.0):
                    # Update lingering stationary fix in place so movement trail is not overwritten
                    last_pt["ts"] = ts
                    last_pt["time_str"] = time.strftime("%H:%M:%S", time.localtime(ts))
                    last_pt["radius_mi"] = round(rad, 2)
                    if heading_deg is not None:
                        last_pt["heading_deg"] = heading_deg
                    if heading_cardinal:
                        last_pt["heading_cardinal"] = heading_cardinal
                    should_append_pt = False
            if should_append_pt:
                loc_q.append({
                    "ts": ts,
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                    "lat": round(la, 6),
                    "lon": round(lo, 6),
                    "radius_mi": round(rad, 2),
                    "source": source_label,
                    "tier": tier,
                    "heading_deg": heading_deg,
                    "heading_cardinal": heading_cardinal or "",
                })

            rec["best_lat"] = round(la, 6)
            rec["best_lon"] = round(lo, 6)
            rec["best_radius_mi"] = round(rad, 2)
            rec["best_source"] = source_label
            rec["best_tier"] = tier
            rec["best_ts"] = ts
            rec["best_location_label"] = f"{la:.4f},{lo:.4f} ({source_label} ±{rad:.2f}mi)"

        if heading_deg is not None:
            rec["heading_deg"] = heading_deg
        if heading_cardinal:
            rec["heading_cardinal"] = heading_cardinal

        clean_dir = str(explicit_dir or "").strip()
        if clean_dir and clean_dir not in ("---", "?", "Unk."):
            rec["direction"] = clean_dir
        elif heading_cardinal and str(rec.get("direction") or "---") in ("---", "?", "Unk."):
            rec["direction"] = f"~{heading_cardinal}"

    def clear_spotted(self, watch_key: str, now: Optional[float] = None) -> dict:
        """Clears sighted runtime status and history for `watch_key` while keeping it on the watchlist."""
        target = str(watch_key or "").strip()
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            wk = target if target in self._entries else None
            if wk is None and target:
                t_low = target.lower()
                for k_cand, cfg in self._entries.items():
                    if k_cand.lower() == t_low or str(cfg.get("name") or "").strip().lower() == t_low:
                        wk = k_cand
                        break
            if wk is None:
                return {"ok": False, "key": target, "error": f"Unknown special loco '{target}'"}
            cfg = self._entries[wk]
            rec = self._new_runtime_record(cfg)
            rec["cleared_at"] = now_ts
            self._runtime[wk] = rec
            if wk in self._pkt_history:
                self._pkt_history[wk].clear()
            if wk in self._loc_history:
                self._loc_history[wk].clear()
            self._last_prune_ts.pop(wk, None)
            self._train_sync_cache.clear()
            self._state_cache = None
            self._version += 1
            return {"ok": True, "key": wk, "name": cfg["name"], "cleared_at": now_ts}

    def ingest_packet(
        self,
        parsed_pkt: dict,
        emp_res: Optional[dict] = None,
        elements: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        """
        Inspects one parsed packet against the O(1) special-loco index.
        Returns `{key, name, color, via, matched_id}` on hit, else None.
        Immediately returns None if gated off.
        """
        if not self.enabled or not isinstance(parsed_pkt, dict):
            return None

        with self._lock:
            hit = self._match_parsed_packet(parsed_pkt, emp_res=emp_res)
            if not hit:
                return None

            wk, via, matched_tok = hit
            rec = self._runtime.get(wk)
            if rec is None:
                return None

            ts = float(now if now is not None else (parsed_pkt.get("timestamp") or time.time()))
            proto = str(parsed_pkt.get("protocol") or parsed_pkt.get("_proto_") or "").strip().upper()
            if not proto:
                if parsed_pkt.get("_emsg_") is not None:
                    proto = "EMP"
                elif parsed_pkt.get("is_locomotive"):
                    proto = "PTC"
                elif parsed_pkt.get("_ctc_id_") or parsed_pkt.get("ctc_id"):
                    proto = "CTC"
                else:
                    proto = "RF"

            rssi_raw = parsed_pkt.get("rssi") if parsed_pkt.get("rssi") is not None else parsed_pkt.get("rssi_dbfs")
            ch_raw = parsed_pkt.get("Channel") if parsed_pkt.get("Channel") not in (None, "", 0) else parsed_pkt.get("channel_meta")
            spd_raw = parsed_pkt.get("_speed_") if parsed_pkt.get("_speed_") is not None else parsed_pkt.get("speed_mph")
            dir_raw = parsed_pkt.get("direction") or parsed_pkt.get("_direction_")

            rec["spotted"] = True
            rec["last_seen"] = ts
            rec["packet_count"] = int(rec.get("packet_count", 0)) + 1
            self.packets_matched += 1
            rec["matched_via"] = via
            rec["matched_id"] = matched_tok
            rec["last_proto"] = proto
            if ch_raw not in (None, "", 0):
                try:
                    rec["last_channel"] = int(ch_raw)
                except (ValueError, TypeError):
                    pass
            if rssi_raw is not None:
                try:
                    rec["last_rssi"] = round(float(rssi_raw), 1)
                except (ValueError, TypeError):
                    pass
            if spd_raw is not None:
                try:
                    rec["speed_mph"] = round(float(spd_raw), 1)
                except (ValueError, TypeError):
                    pass
            if dir_raw and str(dir_raw).strip() not in ("", "---", "?", "Unk."):
                rec["direction"] = str(dir_raw).strip()

            summary = (
                parsed_pkt.get("_emp_summary_")
                or parsed_pkt.get("_scroll_ptc_")
                or parsed_pkt.get("summary")
                or f"{proto} via {via} ({matched_tok})"
            )
            rec["last_summary"] = str(summary)[:120]

            # Location resolution cascade: Direct GPS -> Correlated/CTC Element GPS -> Receiver Base coarse GPS
            fix_lat = parsed_pkt.get("lat") if parsed_pkt.get("lat") is not None else parsed_pkt.get("latitude")
            fix_lon = parsed_pkt.get("lon") if parsed_pkt.get("lon") is not None else parsed_pkt.get("longitude")
            fix_tier = 0
            fix_src = ""
            fix_rad = None

            if fix_lat is not None and fix_lon is not None:
                try:
                    fla, flo = float(fix_lat), float(fix_lon)
                    if -85.0 <= fla <= 85.0 and -180.0 <= flo <= 180.0 and not (fla == 0.0 and flo == 0.0):
                        fix_tier = int(parsed_pkt.get("loc_tier") or TIER_GPS)
                        fix_src = str(parsed_pkt.get("loc_source") or ("EMP GPS" if parsed_pkt.get("_emsg_") is not None else "Onboard GPS"))
                        fix_rad = float(parsed_pkt.get("radius_mi")) if parsed_pkt.get("radius_mi") is not None else TIER_DEFAULT_RADIUS_MI.get(fix_tier, 0.05)
                except (ValueError, TypeError):
                    fix_lat = fix_lon = None

            if fix_tier == 0 and isinstance(elements, dict):
                elem_sig = (id(elements), len(elements))
                if self._indexed_elem_sig != elem_sig:
                    self.index_layout_elements(elements)
                # 1. Explicit target/correlated element
                el_candidates = []
                for ek_fld in ("element_id", "correlated_elem_id"):
                    eid = parsed_pkt.get(ek_fld)
                    if eid and eid in elements:
                        el_candidates.append(elements[eid])
                # 2. CTC ID lookup in cached element index
                if self._elem_by_ctc:
                    for cid_fld in ("_ctc_id_", "ctc_id", "mcp_addr"):
                        cid_val = str(parsed_pkt.get(cid_fld) or "").strip().upper()
                        if cid_val and cid_val in self._elem_by_ctc:
                            el_candidates.extend(self._elem_by_ctc[cid_val])
                for cand_el in el_candidates:
                    g = self._extract_el_gps(cand_el)
                    if g:
                        fix_lat, fix_lon, eid_lbl = g
                        fix_tier = TIER_ELEMENT
                        fix_src = f"El:{eid_lbl}"
                        fix_rad = TIER_DEFAULT_RADIUS_MI[TIER_ELEMENT]
                        break

            # Receiver Base station coarse GPS fallback (cached index)
            if fix_tier == 0 and self._base_elements:
                base_node = str(parsed_pkt.get("_node_id_") or parsed_pkt.get("_base_id_") or "").strip()
                ch_str = str(ch_raw) if ch_raw not in (None, "", 0) else ""
                for el_wiu, el_ch, g in self._base_elements:
                    if (base_node and el_wiu == base_node) or (ch_str and el_ch == ch_str):
                        fix_lat, fix_lon, eid_lbl = g
                        fix_tier = TIER_BASE_COARSE
                        fix_src = f"Near {eid_lbl}"
                        fix_rad = TIER_DEFAULT_RADIUS_MI[TIER_BASE_COARSE]
                        break

            if fix_tier > 0 and fix_lat is not None and fix_lon is not None:
                h_deg_in = parsed_pkt.get("heading_deg")
                self._update_best_location(
                    wk,
                    float(fix_lat),
                    float(fix_lon),
                    tier=fix_tier,
                    source_label=fix_src,
                    ts=ts,
                    radius_mi=fix_rad,
                    explicit_dir=str(dir_raw or ""),
                    heading_deg=float(h_deg_in) if h_deg_in is not None else None,
                    heading_cardinal=parsed_pkt.get("heading_cardinal"),
                )

            pkt_maxlen = self.max_packet_history if self.max_packet_history > 0 else None
            pkt_q = self._pkt_history.setdefault(wk, deque(maxlen=pkt_maxlen))
            if pkt_q.maxlen != pkt_maxlen:
                pkt_q = deque(pkt_q, maxlen=pkt_maxlen)
                self._pkt_history[wk] = pkt_q
            pkt_q.append({
                "ts": ts,
                "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                "proto": proto,
                "matched_via": via,
                "matched_id": matched_tok,
                "summary": rec["last_summary"],
                "channel": rec.get("last_channel"),
                "rssi": rec.get("last_rssi"),
                "speed_mph": rec.get("speed_mph"),
                "direction": rec.get("direction"),
                "lat": float(fix_lat) if fix_tier > 0 and fix_lat is not None else rec.get("best_lat"),
                "lon": float(fix_lon) if fix_tier > 0 and fix_lon is not None else rec.get("best_lon"),
                "gps_source": fix_src or rec.get("best_source") or "",
            })
            self._prune_history_locked(wk, ts)

            self._version += 1
            return {
                "key": wk,
                "name": rec["name"],
                "color": rec["color"],
                "via": via,
                "matched_id": matched_tok,
            }

    def enrich_from_train_records(self, trains: Dict[str, dict], elements: Optional[Dict[str, Any]] = None) -> int:
        """
        Synchronizes TrainTracker rows (inferred PTC track position, merged EOT+DPU,
        Banc RF estimates, manual assigned_id) with SpecialLocoTracker and stamps
        `special_loco_key` / `special_loco_name` / `special_loco_color` onto matching train rows.
        """
        if not self.enabled or not isinstance(trains, dict) or not trains:
            return 0
        tagged = 0
        now_ts = time.time()
        with self._lock:
            elem_sig = (id(elements), len(elements)) if isinstance(elements, dict) else None
            if (
                self._train_sync_cache_ver != self._version
                or self._train_sync_cache_elem_sig != elem_sig
                or len(self._train_sync_cache) > 512
            ):
                self._train_sync_cache.clear()
                self._train_sync_cache_ver = self._version
                self._train_sync_cache_elem_sig = elem_sig
            elif len(self._train_sync_cache) > len(trains) + 64:
                live_obj_ids = {id(t) for t in trains.values()}
                for stale_tid in [tid for tid in self._train_sync_cache if tid not in live_obj_ids]:
                    self._train_sync_cache.pop(stale_tid, None)
            cache = self._train_sync_cache
            ver_before = self._version

            for trn in trains.values():
                if not isinstance(trn, dict):
                    continue
                t_obj_id = id(trn)
                lg = trn.get("loco_gps")
                eg = trn.get("est_gps")
                sig = (
                    trn.get("assigned_name"),
                    trn.get("assigned_id"),
                    trn.get("train_name"),
                    trn.get("loco_road_num"),
                    trn.get("loco_id"),
                    trn.get("loco_ptc_id"),
                    trn.get("loco_ptc_src"),
                    trn.get("loco_ptc_dst"),
                    trn.get("loco_ptc_src_hex"),
                    trn.get("loco_ptc_dst_hex"),
                    trn.get("dpu_addr"),
                    trn.get("dpu_id"),
                    trn.get("trid"),
                    trn.get("eot_id"),
                    trn.get("ctc_id"),
                    trn.get("last_packet_ts"),
                    trn.get("updated_ts"),
                    trn.get("direction"),
                    trn.get("speed_mph"),
                    tuple(lg) if isinstance(lg, (list, tuple)) else lg,
                    trn.get("current_element_id"),
                    trn.get("last_element_id"),
                    tuple(eg) if isinstance(eg, (list, tuple)) else eg,
                    trn.get("est_radius_km"),
                    trn.get("est_updated_ts"),
                    trn.get("est_heading_deg"),
                    trn.get("est_heading_cardinal"),
                    trn.get("eot_unit_id"),
                    len(trn.get("dpu_addrs") or ()),
                    trn.get("dpu_trid"),
                    trn.get("loco_from_count"),
                    trn.get("loco_to_count"),
                    trn.get("train_source"),
                )
                cached = cache.get(t_obj_id)
                if cached is not None and cached[0] == sig and self._version == ver_before:
                    c_tags = cached[1]
                    if c_tags is None:
                        if "special_loco_key" in trn:
                            trn.pop("special_loco_key", None)
                            trn.pop("special_loco_name", None)
                            trn.pop("special_loco_color", None)
                            trn.pop("special_loco_via", None)
                    else:
                        if trn.get("special_loco_key") != c_tags[0] or trn.get("special_loco_color") != c_tags[2]:
                            trn["special_loco_key"] = c_tags[0]
                            trn["special_loco_name"] = c_tags[1]
                            trn["special_loco_color"] = c_tags[2]
                            trn["special_loco_via"] = c_tags[3]
                        tagged += 1
                    continue

                hit = self.match_identifiers(
                    names=(
                        trn.get("assigned_name"),
                        trn.get("assigned_id"),
                        trn.get("train_name"),
                        trn.get("loco_road_num"),
                        trn.get("loco_id"),
                    ),
                    radio_ids=(
                        trn.get("loco_ptc_id"),
                        trn.get("loco_ptc_src"),
                        trn.get("loco_ptc_dst"),
                        trn.get("loco_ptc_src_hex"),
                        trn.get("loco_ptc_dst_hex"),
                    ),
                    dpu_ids=(trn.get("dpu_addr"), trn.get("dpu_id"), trn.get("trid")),
                    eot_ids=(trn.get("eot_id"),),
                    ctc_ids=(trn.get("ctc_id"), trn.get("assigned_id")),
                )
                if not hit:
                    trn.pop("special_loco_key", None)
                    trn.pop("special_loco_name", None)
                    trn.pop("special_loco_color", None)
                    trn.pop("special_loco_via", None)
                    cache[t_obj_id] = (sig, None)
                    continue

                wk, via, tok = hit
                rec = self._runtime.get(wk)
                if rec is None:
                    continue
                t_ts = float(trn.get("last_packet_ts") or trn.get("updated_ts") or now_ts)
                cleared_at = float(rec.get("cleared_at") or 0.0)
                if not rec.get("spotted") and cleared_at > 0.0 and t_ts <= cleared_at:
                    trn.pop("special_loco_key", None)
                    trn.pop("special_loco_name", None)
                    trn.pop("special_loco_color", None)
                    trn.pop("special_loco_via", None)
                    cache[t_obj_id] = (sig, None)
                    continue

                trn["special_loco_key"] = wk
                trn["special_loco_name"] = rec["name"]
                trn["special_loco_color"] = rec["color"]
                trn["special_loco_via"] = via
                cache[t_obj_id] = (sig, (wk, rec["name"], rec["color"], via))
                tagged += 1

                # Propagate higher-precision track/RF/loco GPS from TrainTracker into SpecialLocoTracker
                t_dir = str(trn.get("direction") or "").strip()
                t_spd = trn.get("speed_mph")
                if t_spd is not None:
                    try:
                        rec["speed_mph"] = round(float(t_spd), 1)
                    except (ValueError, TypeError):
                        pass

                if trn.get("loco_gps") and len(trn["loco_gps"]) >= 2:
                    self._update_best_location(
                        wk, trn["loco_gps"][0], trn["loco_gps"][1],
                        tier=TIER_GPS, source_label="Loco GPS", ts=t_ts, explicit_dir=t_dir,
                    )
                cur_eid = trn.get("current_element_id") or trn.get("last_element_id")
                if cur_eid and isinstance(elements, dict) and cur_eid in elements:
                    g = self._extract_el_gps(elements[cur_eid])
                    if g:
                        self._update_best_location(
                            wk, g[0], g[1], tier=TIER_ELEMENT,
                            source_label=f"Track:{cur_eid}", ts=t_ts, explicit_dir=t_dir,
                        )
                if trn.get("est_gps") and len(trn["est_gps"]) >= 2:
                    est_rad_km = float(trn.get("est_radius_km") or 5.0)
                    self._update_best_location(
                        wk,
                        trn["est_gps"][0],
                        trn["est_gps"][1],
                        tier=TIER_RF_EST,
                        source_label="Banc RF",
                        ts=float(trn.get("est_updated_ts") or t_ts),
                        radius_mi=est_rad_km * 0.621371192,
                        explicit_dir=t_dir,
                        heading_deg=trn.get("est_heading_deg"),
                        heading_cardinal=trn.get("est_heading_cardinal"),
                    )
        return tagged

    def enrich_from_rf_estimates(self, estimates: List[dict]) -> int:
        """Applies Banc multi-SDR RF estimates (`GET_ESTIMATES category='train'`) to matched watched locos."""
        if not self.enabled or not estimates:
            return 0
        updated = 0
        with self._lock:
            for est in estimates:
                if not isinstance(est, dict):
                    continue
                est_lat = est.get("est_lat")
                est_lon = est.get("est_lon")
                if (est_lat is None or est_lon is None) and isinstance(est.get("est_gps"), (list, tuple)) and len(est["est_gps"]) >= 2:
                    est_lat, est_lon = est["est_gps"][0], est["est_gps"][1]
                if est_lat is None or est_lon is None:
                    continue
                uid = str(est.get("unit_id") or est.get("train_id") or "").strip()
                proto = str(est.get("proto") or "").strip().lower()
                tx_key = str(est.get("tx_key") or "").strip()
                hit = self.match_identifiers(
                    names=[uid] if uid else (),
                    radio_ids=[uid, tx_key.split(":", 1)[-1]] if proto not in ("eot", "hot", "dpu") else (),
                    eot_ids=[uid] if proto in ("eot", "hot") else (),
                    dpu_ids=[uid] if proto == "dpu" else (),
                )
                if not hit:
                    continue
                wk, _, _ = hit
                est_ts = float(est.get("updated_ts") or time.time())
                rec = self._runtime.get(wk)
                if rec is not None and est_ts <= float(rec.get("cleared_at") or 0.0):
                    continue
                est_rad_km = float(est.get("est_radius_km", 5.0) or 5.0)
                h_deg = est.get("heading_deg") if est.get("heading_deg") is not None else est.get("est_heading")
                self._update_best_location(
                    wk,
                    float(est_lat),
                    float(est_lon),
                    tier=TIER_RF_EST,
                    source_label="Banc RF",
                    ts=est_ts,
                    radius_mi=est_rad_km * 0.621371192,
                    heading_deg=float(h_deg) if h_deg is not None else None,
                    heading_cardinal=est.get("heading_cardinal"),
                )
                rec = self._runtime.get(wk)
                if rec is not None:
                    rec["spotted"] = True
                    if est.get("speed_mph") is not None and rec.get("speed_mph") is None:
                        try:
                            rec["speed_mph"] = round(float(est["speed_mph"]), 1)
                        except (ValueError, TypeError):
                            pass
                updated += 1
            if updated:
                self._version += 1
        return updated

    def to_state_dict(self, now: Optional[float] = None) -> dict:
        """Returns compact state dict for Engine broadcast (without bulky full packet history)."""
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            cache_sig = (
                self._version,
                self.enabled,
                self.x,
                self.y,
                self.max_len,
                self.width,
                self.height,
                self.history_retention_sec,
                self.watchlist_path,
                self.packets_matched,
            )
            cached = self._state_cache
            if cached is not None and self._state_cache_sig == cache_sig:
                pruned_any = False
                if self.history_retention_sec > 0.0 and (
                    self.history_retention_sec < 30.0 or abs(now_ts - self._state_cache_prune_ts) >= 5.0
                ):
                    self._state_cache_prune_ts = now_ts
                    for k in self._entry_order:
                        if self._prune_history_locked(k, now_ts, force=True):
                            pruned_any = True
                if not pruned_any:
                    entries_refreshed: List[dict] = []
                    for ent, stale_limit, best_ts, has_best in cached["entry_meta"]:
                        d = dict(ent)
                        ls = float(d["last_seen"] or 0.0)
                        d["age_sec"] = round(max(0.0, now_ts - ls), 1) if ls > 0.0 else None
                        d["best_stale"] = bool(has_best and best_ts > 0.0 and (now_ts - best_ts) > stale_limit)
                        entries_refreshed.append(d)
                    res = dict(cached["base"])
                    res["entries"] = entries_refreshed
                    return res

            entries_out: List[dict] = []
            entry_meta: List[Tuple[dict, float, float, bool]] = []
            spotted_cnt = 0
            self._state_cache_prune_ts = now_ts
            for k in self._entry_order:
                self._prune_history_locked(k, now_ts)
                rec = self._runtime[k]
                cfg = self._entries[k]
                is_spotted = bool(rec.get("spotted"))
                if is_spotted:
                    spotted_cnt += 1
                last_seen = float(rec.get("last_seen") or 0.0)
                age_sec = max(0.0, now_ts - last_seen) if last_seen > 0.0 else None
                loc_deq = self._loc_history.get(k)
                loc_hist_list = [
                    dict(pt, heading_compass=pt.get("heading_cardinal") or "")
                    for pt in reversed(list(loc_deq))
                ][:10] if loc_deq else []
                loc_trail = [
                    [pt["lat"], pt["lon"]]
                    for pt in list(loc_deq)[-16:]
                ] if loc_deq else []
                best_ts = float(rec.get("best_ts") or 0.0)
                has_best = rec.get("best_lat") is not None
                stale_limit = TIER_STALE_SEC.get(int(rec.get("best_tier") or 0), 120.0)
                best_stale = bool(has_best and best_ts > 0.0 and (now_ts - best_ts) > stale_limit)
                h_card = rec.get("heading_cardinal") or ""
                if not h_card and rec.get("heading_deg") is not None:
                    dirs16 = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")
                    h_card = dirs16[int(round(float(rec["heading_deg"]) / 22.5)) % 16]
                ent_dict = {
                    "key": k,
                    "name": rec["name"],
                    "color": rec["color"],
                    "rgb": list(parse_hex_color_rgb(rec["color"])),
                    "notes": rec.get("notes", ""),
                    "ctc_ids": list(cfg.get("ctc_ids") or []),
                    "radio_ids": list(cfg.get("radio_ids") or []),
                    "dpu_ids": list(cfg.get("dpu_ids") or []),
                    "hot_eot_ids": list(cfg.get("hot_eot_ids") or []),
                    "spotted": is_spotted,
                    "last_seen": last_seen,
                    "age_sec": round(age_sec, 1) if age_sec is not None else None,
                    "packet_count": int(rec.get("packet_count", 0)),
                    "matched_via": rec.get("matched_via", ""),
                    "matched_id": rec.get("matched_id", ""),
                    "last_proto": rec.get("last_proto", ""),
                    "last_channel": rec.get("last_channel"),
                    "last_rssi": rec.get("last_rssi"),
                    "speed_mph": rec.get("speed_mph"),
                    "direction": rec.get("direction", "---"),
                    "heading_deg": rec.get("heading_deg"),
                    "heading_cardinal": h_card,
                    "heading_compass": h_card,
                    "best_lat": rec.get("best_lat"),
                    "best_lon": rec.get("best_lon"),
                    "best_radius_mi": rec.get("best_radius_mi"),
                    "best_source": rec.get("best_source", ""),
                    "best_stale": best_stale,
                    "best_location_label": rec.get("best_location_label", ""),
                    "last_summary": rec.get("last_summary", ""),
                    "trail": loc_trail,
                    "location_history": loc_hist_list,
                    "id_summary": (
                        f"CTC:{len(cfg.get('ctc_ids') or [])} "
                        f"Rad:{len(cfg.get('radio_ids') or [])} "
                        f"DPU:{len(cfg.get('dpu_ids') or [])} "
                        f"EOT:{len(cfg.get('hot_eot_ids') or [])}"
                    ),
                    "_stale_limit": stale_limit,
                    "_best_ts": best_ts,
                    "_has_best": has_best,
                }
                entries_out.append(ent_dict)

            # Sort spotted entries most-recent-first, keeping unscanned entries below
            entries_out.sort(key=lambda e: (0 if e["spotted"] else 1, -(e["last_seen"] or 0.0), e["name"].lower()))
            for e in entries_out:
                st_lim = e.pop("_stale_limit")
                b_ts = e.pop("_best_ts")
                h_b = e.pop("_has_best")
                entry_meta.append((dict(e), st_lim, b_ts, h_b))

            base_state = {
                "id": "SYS_SPECIAL_LOCOS",
                "x": self.x,
                "y": self.y,
                "max_len": self.max_len,
                "width": self.width,
                "height": self.height,
                "enabled": self.enabled,
                "watchlist_count": len(self._entry_order),
                "total_watched": len(self._entry_order),
                "spotted_count": spotted_cnt,
                "total_spotted": spotted_cnt,
                "packets_matched": self.packets_matched,
                "watchlist_path": self.watchlist_path,
            }
            self._state_cache_sig = cache_sig
            self._state_cache = {"base": dict(base_state), "entry_meta": entry_meta}
            res_out = dict(base_state)
            res_out["entries"] = entries_out
            return res_out

    def get_history(self, watch_key: str, now: Optional[float] = None) -> dict:
        """Returns bounded packet and location history for TCP GET_SPECIAL_LOCO_HISTORY."""
        wk = str(watch_key or "").strip()
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            if wk not in self._entries:
                return {"ok": False, "error": f"Unknown special loco key '{wk}'"}
            self._prune_history_locked(wk, now_ts, force=True)
            cfg = dict(self._entries[wk])
            rec = dict(self._runtime.get(wk) or {})
            h_card = rec.get("heading_cardinal") or ""
            if not h_card and rec.get("heading_deg") is not None:
                dirs16 = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")
                h_card = dirs16[int(round(float(rec["heading_deg"]) / 22.5)) % 16]
            loco_merged = dict(cfg)
            loco_merged.update(rec)
            loco_merged["heading_compass"] = h_card
            locs_rev = [
                dict(pt, heading_compass=pt.get("heading_cardinal") or "")
                for pt in reversed(list(self._loc_history.get(wk) or ()))
            ]
            pkts_rev = []
            for pk in reversed(list(self._pkt_history.get(wk) or ())):
                p_item = dict(pk)
                p_item.setdefault("source", pk.get("proto") or "")
                p_item.setdefault("matched_via", pk.get("via") or "")
                pkts_rev.append(p_item)
            return {
                "ok": True,
                "key": wk,
                "loco": loco_merged,
                "config": cfg,
                "summary": rec,
                "packets": pkts_rev,
                "packet_history": pkts_rev,
                "locations": list(self._loc_history.get(wk) or ()),
                "location_history": locs_rev,
            }


SPECIAL_LOCO_SORTABLE_COLS = ("recent", "name", "via", "dir_spd", "location", "rssi", "age")
SPECIAL_LOCO_SORT_DEFAULT_DESC = {
    "recent": True,
    "name": False,
    "via": False,
    "dir_spd": True,
    "location": False,
    "rssi": True,
    "age": False,
}


def cycle_special_loco_sort(cur_col: Optional[str], cur_desc: bool, clicked_col: str) -> Tuple[str, bool]:
    """Cycles Special Locos Panel sort column cleanly (active col flips direction; new col picks natural default)."""
    col = str(clicked_col or "").strip().lower()
    if col not in SPECIAL_LOCO_SORTABLE_COLS:
        col = "recent"
    if cur_col == col:
        return col, (not bool(cur_desc))
    return col, SPECIAL_LOCO_SORT_DEFAULT_DESC.get(col, False)


def sort_special_loco_rows(
    entries: List[dict],
    sort_col: Optional[str] = "recent",
    sort_desc: bool = True,
    now_ts: Optional[float] = None,
) -> List[dict]:
    """Sorts Special Locos Panel rows by recent activity or clicked column header."""
    rows = list(entries or [])
    if not rows:
        return rows
    col = str(sort_col or "recent").strip().lower()
    if col not in SPECIAL_LOCO_SORTABLE_COLS:
        col = "recent"
    ref_now = float(now_ts if now_ts is not None else time.time())

    if col == "recent":
        if sort_desc:
            return sorted(
                rows,
                key=lambda e: (0 if e.get("spotted") else 1, -float(e.get("last_seen") or 0.0), str(e.get("name") or "").lower()),
            )
        return sorted(
            rows,
            key=lambda e: (0 if e.get("spotted") else 1, float(e.get("last_seen") or 0.0), str(e.get("name") or "").lower()),
        )

    if col == "name":
        return sorted(
            rows,
            key=lambda e: (str(e.get("name") or e.get("key") or "").strip().lower(), -float(e.get("last_seen") or 0.0)),
            reverse=bool(sort_desc),
        )

    if col == "via":
        spotted_rows = [e for e in rows if e.get("spotted")]
        idle_rows = [e for e in rows if not e.get("spotted")]
        spotted_rows.sort(
            key=lambda e: (
                str(e.get("matched_via") or "").strip().lower(),
                str(e.get("matched_id") or "").strip().lower(),
                str(e.get("name") or "").strip().lower(),
            ),
            reverse=bool(sort_desc),
        )
        idle_rows.sort(key=lambda e: str(e.get("name") or "").strip().lower())
        return spotted_rows + idle_rows

    if col == "dir_spd":
        with_ds = [
            e for e in rows
            if e.get("speed_mph") is not None or str(e.get("heading_compass") or "").strip() not in ("", "--", "---")
        ]
        no_ds = [e for e in rows if e not in with_ds]
        with_ds.sort(
            key=lambda e: (
                float(e["speed_mph"]) if e.get("speed_mph") is not None else -1.0,
                str(e.get("heading_compass") or "").strip().lower(),
                str(e.get("name") or "").strip().lower(),
            ),
            reverse=bool(sort_desc),
        )
        no_ds.sort(key=lambda e: str(e.get("name") or "").strip().lower())
        return with_ds + no_ds

    if col == "location":
        with_loc = [e for e in rows if e.get("best_lat") is not None and e.get("best_lon") is not None]
        no_loc = [e for e in rows if e not in with_loc]
        with_loc.sort(
            key=lambda e: (
                str(e.get("best_source") or "").strip().lower(),
                float(e.get("best_lat") or 0.0),
                float(e.get("best_lon") or 0.0),
            ),
            reverse=bool(sort_desc),
        )
        no_loc.sort(key=lambda e: (0 if e.get("spotted") else 1, str(e.get("name") or "").strip().lower()))
        return with_loc + no_loc

    if col == "rssi":
        with_r = [e for e in rows if e.get("last_rssi") is not None]
        no_r = [e for e in rows if e.get("last_rssi") is None]
        with_r.sort(
            key=lambda e: (float(e.get("last_rssi")), -float(e.get("last_seen") or 0.0)),
            reverse=bool(sort_desc),
        )
        no_r.sort(key=lambda e: str(e.get("name") or "").strip().lower())
        return with_r + no_r

    if col == "age":
        spotted_rows = [e for e in rows if e.get("spotted") and float(e.get("last_seen") or 0.0) > 0.0]
        idle_rows = [e for e in rows if e not in spotted_rows]
        spotted_rows.sort(
            key=lambda e: max(0.0, ref_now - float(e.get("last_seen") or 0.0)),
            reverse=bool(sort_desc),
        )
        idle_rows.sort(key=lambda e: str(e.get("name") or "").strip().lower())
        return spotted_rows + idle_rows

    return rows


class SpecialLocoEditorModal:
    """
    Shared fullscreen modal (used by both ApexBOSCreator and View_ApexBOS) for
    viewing, adding, editing, duplicating, deleting, validating, saving, importing,
    and reloading Special / Watched Locomotives (`config/special_locos.json`).
    """

    FORM_FIELDS = [
        ("name", "Human Name*", "e.g., UP 9324 or BNSF 7695"),
        ("aliases", "Aliases (CSV)", "Comma-separated aliases (e.g., UP9324, l.UP+9324)"),
        ("ctc_ids", "CTC IDs (CSV)", "Comma-separated CTC IDs or prefixes (e.g., UP.YUMA.CP12)"),
        ("radio_ids", "Radio IDs (CSV)", "Comma-separated 24-bit decimal or 0x... hex PTC radio IDs"),
        ("dpu_ids", "DPU / TRID IDs (CSV)", "Comma-separated DPU addresses or TRID:<num>"),
        ("hot_eot_ids", "HOT / EOT IDs (CSV)", "Comma-separated 5-digit EOT / HOT unit IDs"),
        ("color", "Highlight Color", "#RRGGBB hex highlight color or click a preset swatch"),
        ("notes", "Notes", "Optional heritage/model/route notes"),
    ]

    def __init__(
        self,
        filepath: str,
        on_saved_cb: Optional[Callable[[str, List[dict]], None]] = None,
        on_file_bound_cb: Optional[Callable[[str], None]] = None,
        on_close_cb: Optional[Callable[[], None]] = None,
    ):
        import pygame

        self.filepath: str = os.path.abspath(os.path.expanduser(filepath))
        self.on_saved_cb = on_saved_cb
        self.on_file_bound_cb = on_file_bound_cb
        self.on_close_cb = on_close_cb

        self.entries: List[dict] = []
        self.selected_idx: Optional[int] = None
        self.active_field_idx: int = 0
        self.select_all_active: bool = False
        self.field_buffers: Dict[str, str] = {}
        self.text_editor: Any = None
        self._field_font: Any = None
        self.scroll_y: int = 0
        self.dirty: bool = False
        self.confirm_discard_action: Optional[str] = None
        self.status_msg: str = ""
        self.validation_warnings: List[str] = []

        self.modal_rect: Any = pygame.Rect(0, 0, 0, 0)
        self.list_rect: Any = pygame.Rect(0, 0, 0, 0)
        self.row_rects: List[Tuple[Any, int]] = []
        self.field_rects: List[Tuple[Any, int]] = []
        self.swatch_rects: List[Tuple[Any, str]] = []
        self.btn_rects: Dict[str, Any] = {}

        self.reload_from_disk(force=True)

    def reload_from_disk(self, force: bool = False):
        if self.dirty and not force:
            if self.confirm_discard_action == "reload":
                self.confirm_discard_action = None
            else:
                self.confirm_discard_action = "reload"
                self.status_msg = "Unsaved edits! Click [Reload] again to discard changes and reload."
                return
        self.confirm_discard_action = None
        try:
            self.entries = load_special_locos_file(self.filepath)
        except Exception as exc:
            self.entries = []
            self.status_msg = f"[ERROR] Failed to read '{os.path.basename(self.filepath)}': {exc}"
        self.selected_idx = 0 if self.entries else None
        self._load_buffers_for_selection()
        self.dirty = False
        self.validation_warnings = validate_special_loco_entries(self.entries)
        self.status_msg = f"Loaded {len(self.entries)} special locomotive(s) from '{os.path.basename(self.filepath)}'."

    def _load_buffers_for_selection(self):
        self.field_buffers = {k: "" for k, _, _ in self.FORM_FIELDS}
        if self.selected_idx is None or not (0 <= self.selected_idx < len(self.entries)):
            return
        cur = self.entries[self.selected_idx]
        self.field_buffers["name"] = str(cur.get("name") or "")
        self.field_buffers["aliases"] = ", ".join(cur.get("aliases") or [])
        self.field_buffers["ctc_ids"] = ", ".join(cur.get("ctc_ids") or [])
        self.field_buffers["radio_ids"] = ", ".join(cur.get("radio_ids") or [])
        self.field_buffers["dpu_ids"] = ", ".join(cur.get("dpu_ids") or [])
        self.field_buffers["hot_eot_ids"] = ", ".join(cur.get("hot_eot_ids") or [])
        self.field_buffers["color"] = str(cur.get("color") or SPECIAL_LOCO_COLOR_PRESETS[0][0])
        self.field_buffers["notes"] = str(cur.get("notes") or "")

    def _commit_buffers_to_selected(self):
        if self.selected_idx is None or not (0 <= self.selected_idx < len(self.entries)):
            return
        cur = self.entries[self.selected_idx]
        new_name = (self.field_buffers.get("name") or "").strip() or cur.get("name") or f"Loco {self.selected_idx + 1}"
        new_raw = {
            "key": cur.get("key") or "",
            "name": new_name,
            "aliases": split_id_list_field(self.field_buffers.get("aliases", "")),
            "ctc_ids": split_id_list_field(self.field_buffers.get("ctc_ids", "")),
            "radio_ids": split_id_list_field(self.field_buffers.get("radio_ids", "")),
            "dpu_ids": split_id_list_field(self.field_buffers.get("dpu_ids", "")),
            "hot_eot_ids": split_id_list_field(self.field_buffers.get("hot_eot_ids", "")),
            "color": (self.field_buffers.get("color") or "").strip() or cur.get("color") or "#FFD166",
            "notes": (self.field_buffers.get("notes") or "").strip(),
        }
        norm = normalize_loco_entry(new_raw, idx=self.selected_idx)
        if norm:
            self.entries[self.selected_idx] = norm
        self.validation_warnings = validate_special_loco_entries(self.entries)

    def add_entry(self):
        self._commit_buffers_to_selected()
        idx = len(self.entries)
        preset_hex = SPECIAL_LOCO_COLOR_PRESETS[idx % len(SPECIAL_LOCO_COLOR_PRESETS)][0]
        new_entry = normalize_loco_entry({
            "key": f"SPECIAL_{idx + 1}",
            "name": f"Loco {idx + 1}",
            "aliases": [],
            "ctc_ids": [],
            "radio_ids": [],
            "dpu_ids": [],
            "hot_eot_ids": [],
            "color": preset_hex,
            "notes": "",
        }, idx=idx)
        self.entries.append(new_entry)
        self.selected_idx = len(self.entries) - 1
        self.active_field_idx = 0
        self.select_all_active = True
        self._load_buffers_for_selection()
        ed = self._get_text_editor()
        fkey0 = self.FORM_FIELDS[0][0]
        ed.activate(fkey0, self.field_buffers.get(fkey0, ""), select_all=True)
        self.dirty = True
        self.confirm_discard_action = None
        self.validation_warnings = validate_special_loco_entries(self.entries)
        self.status_msg = f"Added new special locomotive '{new_entry['name']}'."

    def duplicate_selected(self):
        self._commit_buffers_to_selected()
        if self.selected_idx is None or not (0 <= self.selected_idx < len(self.entries)):
            return
        src = dict(self.entries[self.selected_idx])
        idx = len(self.entries)
        src["key"] = f"{src.get('key', 'LOCO')}_COPY_{idx + 1}"
        src["name"] = f"{src.get('name', 'Loco')} Copy"
        dup = normalize_loco_entry(src, idx=idx)
        self.entries.append(dup)
        self.selected_idx = len(self.entries) - 1
        self._load_buffers_for_selection()
        self.dirty = True
        self.confirm_discard_action = None
        self.validation_warnings = validate_special_loco_entries(self.entries)
        self.status_msg = f"Duplicated entry as '{dup['name']}'."

    def delete_selected(self):
        if self.selected_idx is None or not (0 <= self.selected_idx < len(self.entries)):
            return
        removed = self.entries.pop(self.selected_idx)
        if not self.entries:
            self.selected_idx = None
        else:
            self.selected_idx = min(self.selected_idx, len(self.entries) - 1)
        self._load_buffers_for_selection()
        self.dirty = True
        self.confirm_discard_action = None
        self.validation_warnings = validate_special_loco_entries(self.entries)
        self.status_msg = f"Deleted '{removed.get('name', '?')}'."

    def save_to_disk(self, target_path: Optional[str] = None) -> bool:
        self._commit_buffers_to_selected()
        dest = os.path.abspath(os.path.expanduser(target_path or self.filepath))
        try:
            saved = save_special_locos_file(dest, self.entries, create_backup=True)
        except Exception as exc:
            self.status_msg = f"[ERROR] Save failed: {exc}"
            return False
        self.filepath = saved
        self.entries = load_special_locos_file(saved)
        if self.entries:
            self.selected_idx = min(self.selected_idx if self.selected_idx is not None else 0, len(self.entries) - 1)
        else:
            self.selected_idx = None
        self._load_buffers_for_selection()
        self.dirty = False
        self.confirm_discard_action = None
        self.validation_warnings = validate_special_loco_entries(self.entries)
        if self.on_file_bound_cb:
            try:
                self.on_file_bound_cb(saved)
            except Exception:
                pass
        if self.on_saved_cb:
            try:
                self.on_saved_cb(saved, self.entries)
            except Exception:
                pass
        self.status_msg = f"Saved {len(self.entries)} special loco(s) -> '{os.path.basename(saved)}' (.bak created if existed)."
        return True

    def browse_save_as(self):
        import pygame

        if not callable(open_native_file_dialog):
            self.status_msg = "[ERROR] Native file dialog helper unavailable."
            return
        dlg_runner = invoke_file_dialog_with_pump if callable(invoke_file_dialog_with_pump) else (lambda fn, pygame_mod=None, **kw: fn(**kw))
        sel = dlg_runner(
            open_native_file_dialog,
            pygame_mod=pygame,
            mode="save",
            title="Save Special Locos Watchlist As",
            initial_dir=os.path.dirname(self.filepath) or os.getcwd(),
            initial_file=os.path.basename(self.filepath) or "special_locos.json",
            default_ext=".json",
            filetypes=[("Special Locos JSON", "*.json"), ("All Files", "*.*")],
        )
        if sel:
            self.save_to_disk(sel)

    def browse_load(self):
        import pygame

        if not callable(open_native_file_dialog):
            self.status_msg = "[ERROR] Native file dialog helper unavailable."
            return
        dlg_runner = invoke_file_dialog_with_pump if callable(invoke_file_dialog_with_pump) else (lambda fn, pygame_mod=None, **kw: fn(**kw))
        sel = dlg_runner(
            open_native_file_dialog,
            pygame_mod=pygame,
            mode="open",
            title="Load Special Locos Watchlist",
            initial_dir=os.path.dirname(self.filepath) or os.getcwd(),
            filetypes=[("Special Locos JSON", "*.json"), ("All Files", "*.*")],
        )
        if sel:
            self.filepath = os.path.abspath(sel)
            self.dirty = False
            self.reload_from_disk(force=True)
            if self.on_file_bound_cb:
                try:
                    self.on_file_bound_cb(self.filepath)
                except Exception:
                    pass

    def request_close(self):
        if self.dirty:
            if self.confirm_discard_action == "close":
                self.confirm_discard_action = None
                if self.on_close_cb:
                    self.on_close_cb()
            else:
                self.confirm_discard_action = "close"
                self.status_msg = "Unsaved edits! Click [Save] or click [Close] / press Esc again to discard."
            return
        if self.on_close_cb:
            self.on_close_cb()

    def handle_scroll(self, dy: int):
        step = -26 if dy > 0 else 26
        max_sc = max(0, len(self.entries) * 34 - max(60, self.list_rect.height - 8))
        self.scroll_y = max(0, min(max_sc, self.scroll_y + step))

    def handle_mouse_down(self, pos: Tuple[int, int], button: int):
        if button != 1:
            return
        mx, my = pos

        for bkey, brect in self.btn_rects.items():
            if brect.collidepoint(mx, my):
                if bkey == "add":
                    self.add_entry()
                elif bkey == "dup":
                    self.duplicate_selected()
                elif bkey == "del":
                    self.delete_selected()
                elif bkey == "save":
                    self.save_to_disk()
                elif bkey == "save_as":
                    self.browse_save_as()
                elif bkey == "load":
                    self.browse_load()
                elif bkey == "reload":
                    self.reload_from_disk(force=False)
                elif bkey in ("close", "x_close"):
                    self.request_close()
                return

        for srect, hex_val in self.swatch_rects:
            if srect.collidepoint(mx, my):
                if self.selected_idx is not None:
                    self.field_buffers["color"] = hex_val
                    self._commit_buffers_to_selected()
                    self.dirty = True
                    self.confirm_discard_action = None
                return

        for frect, fidx in self.field_rects:
            if frect.collidepoint(mx, my):
                self.active_field_idx = fidx
                self.select_all_active = False
                fkey = self.FORM_FIELDS[fidx][0]
                self._get_text_editor().click_in_box(
                    fkey, self.field_buffers.get(fkey, ""), mx,
                    font=self._field_font, box_rect=frect, pad_x=7,
                )
                return

        for rrect, ridx in self.row_rects:
            if rrect.collidepoint(mx, my):
                self._commit_buffers_to_selected()
                self.selected_idx = ridx
                self._load_buffers_for_selection()
                self.select_all_active = False
                ed = self._get_text_editor()
                for fk, _fl, _fh in self.FORM_FIELDS:
                    ed.activate(fk, self.field_buffers.get(fk, ""), select_all=False)
                self.confirm_discard_action = None
                return

        if not self.modal_rect.collidepoint(mx, my):
            self.request_close()

    def _get_text_editor(self):
        if self.text_editor is None:
            from ui_text_editor import TextEditController
            self.text_editor = TextEditController()
        return self.text_editor

    def handle_key_down(self, event: Any):
        import pygame

        if event.key == pygame.K_ESCAPE:
            self.request_close()
            return
        if (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_s:
            self.save_to_disk()
            return
        if event.key == pygame.K_TAB:
            if event.mod & pygame.KMOD_SHIFT:
                self.active_field_idx = (self.active_field_idx - 1) % len(self.FORM_FIELDS)
            else:
                self.active_field_idx = (self.active_field_idx + 1) % len(self.FORM_FIELDS)
            self.select_all_active = True
            fkey = self.FORM_FIELDS[self.active_field_idx][0]
            self._get_text_editor().activate(fkey, self.field_buffers.get(fkey, ""), select_all=True)
            return
        if self.selected_idx is None:
            return
        fkey = self.FORM_FIELDS[self.active_field_idx][0]
        cur_val = self.field_buffers.get(fkey, "")
        ed = self._get_text_editor()
        new_val, handled, changed = ed.handle_key(
            event, cur_val, key_id=fkey, select_all=self.select_all_active
        )
        if handled:
            self.select_all_active = ed.get_select_all(fkey)
        if changed:
            self.field_buffers[fkey] = new_val
            self.dirty = True
            self.confirm_discard_action = None
            self._commit_buffers_to_selected()

    def draw(self, screen: Any, font_sm, font_md, font_sm_bold):
        import pygame
        self._field_font = font_sm

        sw, sh = screen.get_size()
        mw = min(sw - 40, 980)
        mh = min(sh - 40, 640)
        mx = (sw - mw) // 2
        my = (sh - mh) // 2
        self.modal_rect = pygame.Rect(mx, my, mw, mh)

        overlay = pygame.Surface((sw, sh), pygame.SRCALPHA)
        overlay.fill((4, 8, 14, 200))
        screen.blit(overlay, (0, 0))

        pygame.draw.rect(screen, (16, 22, 32), self.modal_rect, border_radius=8)
        pygame.draw.rect(screen, (60, 95, 140), self.modal_rect, 2, border_radius=8)

        hdr_r = pygame.Rect(mx, my, mw, 48)
        pygame.draw.rect(screen, (24, 32, 48), hdr_r, border_top_left_radius=8, border_top_right_radius=8)
        pygame.draw.line(screen, (48, 72, 105), (mx, my + 48), (mx + mw, my + 48), 1)
        dirty_tag = " [UNSAVED]" if self.dirty else ""
        screen.blit(font_md.render(f"SPECIAL LOCOMOTIVES WATCHLIST EDITOR{dirty_tag}", True, (255, 220, 110)), (mx + 14, my + 7))
        screen.blit(font_sm.render(f"File: {self.filepath}", True, (150, 185, 220)), (mx + 14, my + 28))

        x_btn = pygame.Rect(mx + mw - 36, my + 10, 26, 26)
        self.btn_rects = {"x_close": x_btn}
        pygame.draw.rect(screen, (95, 32, 38), x_btn, border_radius=4)
        pygame.draw.rect(screen, (165, 65, 72), x_btn, 1, border_radius=4)
        xs = font_sm_bold.render("X", True, (255, 230, 230))
        screen.blit(xs, (x_btn.centerx - xs.get_width() // 2, x_btn.centery - xs.get_height() // 2))

        left_w = max(250, min(320, mw // 3))
        body_top = my + 56
        foot_h = 56
        body_h = mh - 56 - foot_h - 32
        self.list_rect = pygame.Rect(mx + 12, body_top, left_w, body_h - 38)
        pygame.draw.rect(screen, (12, 16, 25), self.list_rect, border_radius=5)
        pygame.draw.rect(screen, (42, 62, 92), self.list_rect, 1, border_radius=5)

        prev_clip = screen.get_clip()
        screen.set_clip(self.list_rect)
        self.row_rects = []
        m_pos = pygame.mouse.get_pos()
        if not self.entries:
            empty_s = font_sm.render("No special locos yet. Click [+ Add].", True, (130, 145, 165))
            screen.blit(empty_s, (self.list_rect.x + 10, self.list_rect.y + 14))
        for idx, ent in enumerate(self.entries):
            ry = self.list_rect.y + 4 + idx * 34 - self.scroll_y
            rr = pygame.Rect(self.list_rect.x + 4, ry, self.list_rect.width - 8, 30)
            self.row_rects.append((rr, idx))
            if rr.bottom >= self.list_rect.top and rr.top <= self.list_rect.bottom:
                is_sel = (idx == self.selected_idx)
                is_hov = rr.collidepoint(m_pos)
                bg = (36, 62, 98) if is_sel else ((26, 40, 62) if is_hov else (20, 28, 42))
                bd = (90, 215, 255) if is_sel else (45, 65, 92)
                pygame.draw.rect(screen, bg, rr, border_radius=4)
                pygame.draw.rect(screen, bd, rr, 1, border_radius=4)
                rgb = parse_hex_color_rgb(ent.get("color"))
                pygame.draw.circle(screen, rgb, (rr.x + 12, rr.centery), 5)
                nm_s = font_sm_bold.render(str(ent.get("name") or "Loco")[:24], True, (250, 252, 255))
                screen.blit(nm_s, (rr.x + 24, rr.y + 3))
                id_cnt = (
                    f"CTC:{len(ent.get('ctc_ids') or [])} "
                    f"Rad:{len(ent.get('radio_ids') or [])} "
                    f"DPU:{len(ent.get('dpu_ids') or [])} "
                    f"EOT:{len(ent.get('hot_eot_ids') or [])}"
                )
                screen.blit(font_sm.render(id_cnt, True, (150, 175, 205)), (rr.x + 24, rr.y + 16))
        screen.set_clip(prev_clip)

        lb_y = self.list_rect.bottom + 6
        lb_w = (left_w - 12) // 3
        for bi, (bk, blbl, bcol) in enumerate([("add", "+ Add", (34, 118, 72)), ("dup", "Dup", (46, 82, 128)), ("del", "Del", (128, 42, 48))]):
            r = pygame.Rect(mx + 12 + bi * (lb_w + 6), lb_y, lb_w, 28)
            self.btn_rects[bk] = r
            pygame.draw.rect(screen, bcol, r, border_radius=4)
            pygame.draw.rect(screen, (95, 130, 170), r, 1, border_radius=4)
            ts = font_sm_bold.render(blbl, True, (255, 255, 255))
            screen.blit(ts, (r.centerx - ts.get_width() // 2, r.centery - ts.get_height() // 2))

        rx = mx + 12 + left_w + 16
        rw = mw - (rx - mx) - 14
        right_box = pygame.Rect(rx, body_top, rw, body_h)
        pygame.draw.rect(screen, (14, 19, 29), right_box, border_radius=5)
        pygame.draw.rect(screen, (42, 62, 92), right_box, 1, border_radius=5)

        self.field_rects = []
        self.swatch_rects = []
        if self.selected_idx is None or not (0 <= self.selected_idx < len(self.entries)):
            screen.blit(font_md.render("Select or [+ Add] a Special Locomotive to edit its IDs.", True, (165, 185, 210)), (rx + 18, body_top + 24))
        else:
            fy = body_top + 12
            lbl_w = 158
            for fidx, (fkey, flabel, fhint) in enumerate(self.FORM_FIELDS):
                is_act = (fidx == self.active_field_idx)
                screen.blit(font_sm_bold.render(flabel, True, (255, 225, 120) if is_act else (185, 205, 230)), (rx + 12, fy + 6))
                box_w = rw - lbl_w - 24
                if fkey == "color":
                    box_w = max(110, box_w - len(SPECIAL_LOCO_COLOR_PRESETS) * 26 - 8)
                frect = pygame.Rect(rx + lbl_w, fy, box_w, 26)
                self.field_rects.append((frect, fidx))
                pygame.draw.rect(screen, (26, 36, 54) if is_act else (20, 26, 38), frect, border_radius=4)
                pygame.draw.rect(screen, (0, 220, 255) if is_act else (60, 82, 112), frect, 1, border_radius=4)
                val_txt = self.field_buffers.get(fkey, "")
                self._get_text_editor().draw_text_in_box(
                    screen, frect, font_sm, val_txt, fkey,
                    is_active=is_act, text_color=(245, 250, 255),
                    placeholder=fhint, placeholder_color=(105, 120, 140),
                    sel_bg=(45, 95, 150), pad_x=7, text_y=frect.y + 6,
                    select_all_override=(self.select_all_active if is_act else False),
                )

                if fkey == "color":
                    sx = frect.right + 8
                    for hex_v, _ in SPECIAL_LOCO_COLOR_PRESETS:
                        sw_r = pygame.Rect(sx, fy + 2, 22, 22)
                        self.swatch_rects.append((sw_r, hex_v))
                        pygame.draw.rect(screen, parse_hex_color_rgb(hex_v), sw_r, border_radius=4)
                        bd_sw = (255, 255, 255) if val_txt.upper() == hex_v.upper() else (30, 40, 55)
                        pygame.draw.rect(screen, bd_sw, sw_r, 2 if val_txt.upper() == hex_v.upper() else 1, border_radius=4)
                        sx += 26
                fy += 36

            if self.validation_warnings:
                warn_txt = "Warning: " + self.validation_warnings[0]
                screen.blit(font_sm_bold.render(warn_txt[:88], True, (255, 165, 70)), (rx + 12, min(right_box.bottom - 22, fy + 8)))

        st_y = my + mh - foot_h - 24
        if self.status_msg:
            st_col = (255, 120, 120) if "[ERROR]" in self.status_msg or "Unsaved" in self.status_msg else (140, 225, 180)
            screen.blit(font_sm_bold.render(self.status_msg[:110], True, st_col), (mx + 14, st_y))

        fy_bar = my + mh - foot_h
        pygame.draw.rect(screen, (22, 30, 44), (mx, fy_bar, mw, foot_h), border_bottom_left_radius=8, border_bottom_right_radius=8)
        pygame.draw.line(screen, (48, 72, 105), (mx, fy_bar), (mx + mw, fy_bar), 1)

        actions = [
            ("save", "Save (Ctrl+S)", 118, (35, 130, 68)),
            ("save_as", "Save As...", 96, (44, 92, 145)),
            ("load", "Load...", 84, (44, 92, 145)),
            ("reload", "Reload", 80, (70, 82, 108)),
            ("close", "Close (Esc)", 98, (118, 44, 48)),
        ]
        bx = mx + mw - 14 - sum(a[2] for a in actions) - (len(actions) - 1) * 8
        by = fy_bar + 12
        for bkey, blbl, bw, bcol in actions:
            br = pygame.Rect(bx, by, bw, 32)
            self.btn_rects[bkey] = br
            pygame.draw.rect(screen, bcol, br, border_radius=4)
            pygame.draw.rect(screen, (95, 135, 180), br, 1, border_radius=4)
            ts = font_sm_bold.render(blbl, True, (255, 255, 255))
            screen.blit(ts, (br.centerx - ts.get_width() // 2, br.centery - ts.get_height() // 2))
            bx += bw + 8
