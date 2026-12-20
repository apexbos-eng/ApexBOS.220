#!/usr/bin/env python3
# Copyright by AB
# Licensed under the MIT License.
"""
ApexBOSCreator.py - Railroad Dispatcher Layout Editor & Verification Studio (v26.117.2)
Copyright by AB. Licensed under the MIT License.

Features:
  - Supports label_pos ('top', 'bottom', 'left', 'right') editing for all elements.
  - Adds global HUD toggles: Lbls(On/Off) and InfTrns(On/Off).
  - Train badges automatically avoid overlapping labels by anchoring to the opposite side.
  - Interactive track editing, 1-cell gapless welding, 45-degree routing, and Undo/Redo.
"""
import os
import sys

# --- LINUX NVIDIA / NOUVEAU & XORG GLAMOR CRASH FIX ---
# MUST BE SET BEFORE PYGAME IS IMPORTED!
# 1. Forces SDL2/Mesa in the Python processes to use CPU software rendering.
# 2. Disables X11 MIT-SHM shared-memory DMA transfers (SDL_VIDEO_X11_XSHM=0) so Xorg's
#    Glamor/Nouveau Copy Engine (CE2) doesn't hit a Page Table Entry (PTE) fault when
#    two processes push frames simultaneously.
# 3. Disables X11 compositor bypass so Cinnamon/Muffin doesn't thrash VRAM page tables.
if sys.platform.startswith('linux'):
    os.environ['SDL_RENDER_DRIVER'] = 'software'
    os.environ['SDL_FRAMEBUFFER_ACCELERATION'] = '0'
    os.environ['LIBGL_ALWAYS_SOFTWARE'] = '1'
    os.environ['GALLIUM_DRIVER'] = 'llvmpipe'
    os.environ['SDL_VIDEO_X11_XSHM'] = '0'
    os.environ['SDL_VIDEO_X11_NET_WM_BYPASS_COMPOSITOR'] = '0'

import argparse
import copy
try:
    import dataclasses
except ImportError:
    raise ImportError("Python 3.6 requires the 'dataclasses' package. Install it via: pip install dataclasses")
import glob
import gzip
import json
import math
import re
import sqlite3
import subprocess
import tempfile
import time

try:
    from install_utils import invoke_file_dialog_with_pump, normalize_dropped_file_path, open_native_file_dialog
except Exception:
    invoke_file_dialog_with_pump = None
    normalize_dropped_file_path = None
    open_native_file_dialog = None
try:
    from window_state_utils import WindowStateManager, safe_sysfont
except Exception:
    WindowStateManager = None
    safe_sysfont = None
try:
    import id_name_db as _id_name_db
except Exception:
    _id_name_db = None
import threading
import queue
import weakref
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from typing import Dict, List, Optional, Tuple, Any, Set, Callable


def _safe_sysfont(pygame_mod, name: Optional[str], size: int, bold: bool = False):
    if safe_sysfont is not None:
        return safe_sysfont(pygame_mod, name, size, bold=bold)
    for cand in (name, "monospace", None):
        try:
            return pygame_mod.font.SysFont(cand, max(5, int(size)), bold=bool(bold))
        except Exception:
            continue
    return pygame_mod.font.Font(None, max(8, int(size)))

import pygame
import mosfet_client

from dispatcher_engine import (
    OPPOSITE_DIR,
    DispatcherEngine,
    format_wiu_display_name,
    get_layout_discovery_filename,
    parse_label_font_tag,
    validate_rr_id_csv,
    BaseElement,
    TrackSegment,
    Turnout,
    Signal,
    Crossing,
    BaseRadio,
    TrackJump,
    DisplayElement,
    PTCDateTime,
)

from train_logic import (
    TrainTracker,
    TrainScroller,
    TrainInferenceManager,
    is_train_visible_on_board,
    is_train_tagged_on_layout,
    get_signal_gps,
    get_element_gps_any,
    fade_rgb_by_age,
    RF_TRAIN_TIMEOUT_SEC,
    sort_train_board_rows,
    cycle_train_board_sort,
)

from version import VERSION, __version__
from ui_text_editor import TextEditController, enable_key_repeat
from special_locos import (
    SPECIAL_LOCO_COLOR_PRESETS,
    SpecialLocoEditorModal,
    load_special_locos_file,
    normalize_loco_entry,
    parse_hex_color_rgb,
    resolve_global_special_locos_filepath,
    resolve_special_locos_filepath,
    save_special_locos_file,
    split_id_list_field,
    validate_special_loco_entries,
)
CREATOR_VERSION = VERSION

LOGICAL_GRID_SCALE = 16.0
WIU_CACHE_FILE = ".wiu_address_cache.json"
CREATOR_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CREATOR_STATE_FILE = os.path.join(CREATOR_SCRIPT_DIR, ".apexbos_creator_state.json")
DEFAULT_LAYOUT_FILE = "complex_layout.json"
MAP_CACHE_DIR = ".map_tile_cache"
FRAGS_DIR = os.path.join(os.getcwd(), "frags")
MAX_UNDO_STEPS = 50


def load_creator_last_layout(state_filepath: str = CREATOR_STATE_FILE) -> Optional[str]:
    """Return the last edited layout path if remembered and still present on disk."""
    if not state_filepath or not os.path.isfile(state_filepath):
        return None
    try:
        with open(state_filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    base_dir = os.path.dirname(os.path.abspath(state_filepath))
    candidates: List[str] = []
    raw_path = str(data.get("last_layout", "") or "").strip()
    abs_fallback = str(data.get("last_layout_abs", "") or "").strip()
    if raw_path:
        if os.path.isabs(raw_path):
            candidates.append(raw_path)
        else:
            if os.path.abspath(base_dir) == os.path.abspath(os.getcwd()):
                candidates.append(raw_path)
            candidates.append(os.path.join(base_dir, raw_path))
            candidates.append(raw_path)
    if abs_fallback:
        candidates.append(abs_fallback)
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def save_creator_last_layout(layout_path: str, state_filepath: str = CREATOR_STATE_FILE) -> bool:
    """Persist the last edited layout path so Creator reopens it on next launch."""
    if not layout_path or not str(layout_path).strip():
        return False
    raw_lp = str(layout_path).strip()
    abs_state = os.path.abspath(state_filepath)
    base_dir = os.path.dirname(abs_state)
    abs_layout = os.path.abspath(raw_lp)
    if not os.path.isfile(abs_layout) and not os.path.isabs(raw_lp):
        alt_layout = os.path.join(base_dir, raw_lp)
        if os.path.isfile(alt_layout):
            abs_layout = os.path.abspath(alt_layout)
    if not os.path.isfile(abs_layout):
        return False
    # Never let ephemeral temp-directory test layouts overwrite the user's real state file.
    if abs_state == os.path.abspath(CREATOR_STATE_FILE):
        try:
            temp_root = os.path.abspath(tempfile.gettempdir())
            if os.path.commonpath([abs_layout, temp_root]) == temp_root:
                return False
        except Exception:
            pass
    stored_path = abs_layout
    try:
        if os.path.commonpath([abs_layout, base_dir]) == base_dir:
            stored_path = os.path.relpath(abs_layout, base_dir)
    except Exception:
        stored_path = abs_layout
    data: Dict[str, Any] = {}
    if os.path.isfile(abs_state):
        try:
            with open(abs_state, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data["last_layout"] = stored_path
    data["last_layout_abs"] = abs_layout
    try:
        parent = os.path.dirname(abs_state)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(abs_state, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return True
    except Exception:
        return False


def resolve_creator_startup_layout(
    cli_layout: Optional[str] = None,
    state_filepath: str = CREATOR_STATE_FILE,
    default_layout: str = DEFAULT_LAYOUT_FILE,
) -> str:
    """Resolve startup layout: explicit CLI arg -> last edited layout -> default layout."""
    if cli_layout is not None and str(cli_layout).strip():
        return str(cli_layout).strip()
    last_layout = load_creator_last_layout(state_filepath=state_filepath)
    if last_layout:
        return last_layout
    return default_layout


def load_creator_editor_panel_pos(state_filepath: str = CREATOR_STATE_FILE) -> Optional[Tuple[int, int]]:
    """Return the last user-moved (px, py) for the element settings panel, if remembered."""
    if not state_filepath or not os.path.isfile(state_filepath):
        return None
    try:
        with open(state_filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("editor_panel_pos")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            return (int(raw[0]), int(raw[1]))
        except Exception:
            return None
    return None


def save_creator_editor_panel_pos(
    pos: Tuple[int, int],
    state_filepath: str = CREATOR_STATE_FILE,
    layout_filepath: Optional[str] = None,
) -> bool:
    """Persist the user-moved (px, py) for the element settings panel."""
    if not pos or len(pos) != 2:
        return False
    try:
        px, py = int(pos[0]), int(pos[1])
    except Exception:
        return False
    abs_state = os.path.abspath(state_filepath)
    # Never let ephemeral temp-directory test runs overwrite the user's real state file.
    if abs_state == os.path.abspath(CREATOR_STATE_FILE) and layout_filepath:
        try:
            abs_layout = os.path.abspath(str(layout_filepath).strip())
            temp_root = os.path.abspath(tempfile.gettempdir())
            if os.path.commonpath([abs_layout, temp_root]) == temp_root:
                return False
        except Exception:
            pass
    data: Dict[str, Any] = {}
    if os.path.isfile(abs_state):
        try:
            with open(abs_state, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data["editor_panel_pos"] = [px, py]
    try:
        parent = os.path.dirname(abs_state)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(abs_state, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return True
    except Exception:
        return False


def load_creator_last_gps_view(
    state_filepath: str = CREATOR_STATE_FILE,
) -> Tuple[Optional[Tuple[float, float]], Optional[int]]:
    """Return the last picked (lat, lon) and map zoom level remembered by Creator."""
    if not state_filepath or not os.path.isfile(state_filepath):
        return (None, None)
    try:
        with open(state_filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return (None, None)
    if not isinstance(data, dict):
        return (None, None)
    gps_out: Optional[Tuple[float, float]] = None
    zoom_out: Optional[int] = None
    raw_gps = data.get("last_picked_gps")
    if isinstance(raw_gps, (list, tuple)) and len(raw_gps) == 2:
        try:
            lat_v, lon_v = float(raw_gps[0]), float(raw_gps[1])
            if -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0:
                gps_out = (lat_v, lon_v)
        except Exception:
            gps_out = None
    raw_zoom = data.get("last_map_zoom")
    if raw_zoom is not None:
        try:
            zoom_out = max(3, min(19, int(raw_zoom)))
        except Exception:
            zoom_out = None
    return (gps_out, zoom_out)


def save_creator_last_gps_view(
    gps: Optional[Tuple[float, float]] = None,
    zoom: Optional[int] = None,
    state_filepath: str = CREATOR_STATE_FILE,
    layout_filepath: Optional[str] = None,
) -> bool:
    """Persist the last picked GPS location and map zoom level in Creator's state file."""
    if gps is None and zoom is None:
        return False
    abs_state = os.path.abspath(state_filepath)
    if abs_state == os.path.abspath(CREATOR_STATE_FILE) and layout_filepath:
        try:
            abs_layout = os.path.abspath(str(layout_filepath).strip())
            temp_root = os.path.abspath(tempfile.gettempdir())
            if os.path.commonpath([abs_layout, temp_root]) == temp_root:
                return False
        except Exception:
            pass
    data: Dict[str, Any] = {}
    if os.path.isfile(abs_state):
        try:
            with open(abs_state, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    if gps is not None and len(gps) == 2:
        try:
            lat_v, lon_v = float(gps[0]), float(gps[1])
            if -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0:
                data["last_picked_gps"] = [round(lat_v, 6), round(lon_v, 6)]
        except Exception:
            pass
    if zoom is not None:
        try:
            data["last_map_zoom"] = max(3, min(19, int(zoom)))
        except Exception:
            pass
    try:
        parent = os.path.dirname(abs_state)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(abs_state, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return True
    except Exception:
        return False

# =====================================================================
# COLOR PALETTE
# =====================================================================

COLOR_BG = (14, 18, 24)
COLOR_GRID_MINOR = (24, 30, 40)
COLOR_GRID_MAJOR = (36, 45, 58)
COLOR_TRACK_WHITE = (185, 195, 210)
COLOR_TRACK_GREEN = (40, 230, 95)
DIR_SCREEN_VECTORS: Dict[str, Tuple[float, float]] = {
    "E": (1.0, 0.0),
    "W": (-1.0, 0.0),
    "N": (0.0, -1.0),
    "S": (0.0, 1.0),
    "NE": (0.70710678, -0.70710678),
    "NW": (-0.70710678, -0.70710678),
    "SE": (0.70710678, 0.70710678),
    "SW": (-0.70710678, 0.70710678),
}
COLOR_TRACK_RED = (245, 50, 50)
COLOR_TRACK_HW_OCC_RED = (225, 82, 48)
COLOR_TRACK_LIGHT_RED = (255, 130, 130)
COLOR_TRACK_INFERRED = (255, 140, 45)
COLOR_TRACK_FLASH_DARK_RED = (110, 15, 20)
COLOR_TURNOUT_TIE = (100, 112, 130)
COLOR_SIGNAL_MAST = (165, 175, 190)
COLOR_HANDLE = (0, 215, 255)
COLOR_HANDLE_ACTIVE = (255, 210, 50)

SIGNAL_DIR_OFFSETS: Dict[str, Tuple[float, float]] = {
    "E": (1.0, 0.0),
    "W": (-1.0, 0.0),
    "N": (0.0, -1.0),
    "S": (0.0, 1.0),
    "NE": (0.7071, -0.7071),
    "SE": (0.7071, 0.7071),
    "NW": (-0.7071, -0.7071),
    "SW": (-0.7071, 0.7071),
}

LAMP_COLORS: Dict[str, Tuple[int, int, int]] = {
    "GREEN": (35, 235, 90),
    "YELLOW": (255, 215, 35),
    "RED": (250, 50, 50),
    "MAGENTA": (235, 55, 235),
    "BLACK": (20, 22, 28),
    "GRAY": (95, 102, 115),
    "DARK": (55, 60, 70),
}

DARK_LAMP_COLORS: Dict[str, Tuple[int, int, int]] = {
    "GREEN": (14, 95, 38),
    "YELLOW": (118, 95, 16),
    "RED": (108, 22, 22),
    "MAGENTA": (98, 24, 98),
    "BLACK": (15, 16, 20),
    "GRAY": (52, 56, 64),
    "DARK": (35, 38, 44),
}

COLOR_CROSSING_OPEN = (70, 210, 255)
COLOR_CROSSING_DOWN = (255, 50, 80)
COLOR_BASE_RADIO = (155, 110, 255)
COLOR_LANDMARK = (225, 195, 90)
COLOR_TEXT = (225, 235, 248)
COLOR_TEXT_DIM = (130, 142, 160)
COLOR_HUD_BG = (20, 26, 36, 238)
COLOR_HUD_BORDER = (65, 85, 115)
COLOR_EDIT_ACCENT = (255, 185, 40)
COLOR_SELECT_RING = (0, 240, 255)
COLOR_ERROR_RED = (255, 75, 75)
COLOR_OK_GREEN = (50, 225, 110)
COLOR_TEXT_SEL_BG = (45, 105, 195)

ELEMENT_TYPES = [
    "track",
    "turnout",
    "signal",
    "crossing",
    "base",
    "station",
    "bridge",
    "diamond",
    "label",
    "track_jump",
    "packet_scroller",
    "address_table",
    "train_scroller",
    "chat",
    "emp_panel",
    "special_locos_panel",
    "ptc_datetime",
]

SHORT_ID_PREFIX = {
    "track": "T",
    "turnout": "W",
    "signal": "S",
    "crossing": "X",
    "base": "B",
    "station": "ST",
    "bridge": "BR",
    "diamond": "D",
    "label": "L",
    "track_jump": "J",
    "packet_scroller": "PL",
    "address_table": "WL",
    "train_scroller": "TL",
    "chat": "CH",
    "emp_panel": "EM",
    "special_locos_panel": "SL",
    "ptc_datetime": "DT",
}

SYSTEM_LIST_TYPES = ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel", "special_locos_panel")
SYSTEM_LIST_DEFAULT_SIZE = {
    "packet_scroller": (580, 195),
    "address_table": (450, 150),
    "train_scroller": (430, 150),
    "chat": (460, 220),
    "emp_panel": (640, 210),
    "special_locos_panel": (640, 200),
}
COMPASS_DIRS = ["E", "W", "N", "S", "NE", "NW", "SE", "SW"]
COMPATIBLE_DIRS: Dict[str, Tuple[str, ...]] = {
    "E": ("NE", "SE"),
    "W": ("NW", "SW"),
    "N": ("NE", "NW"),
    "S": ("SE", "SW"),
    "NE": ("E", "N"),
    "SW": ("W", "S"),
    "NW": ("W", "N"),
    "SE": ("E", "S"),
}
TRACK_ORIENTATIONS = ["E-W", "N-S", "NE-SW", "NW-SE"]
SIGNAL_POSITIONS = ["top", "middle", "bottom"]
LABEL_POSITIONS = ["top", "bottom", "left", "right"]
SIM_ASPECT_CYCLE = [
    (24, "green"),
    (2, "yellow"),
    (12, "flashing_yellow"),
    (30, "red"),
    (0, "magenta"),
    (15, "black"),
]


# =====================================================================
# 1. SQLITE WIUS LOADER & WIU CACHE
# =====================================================================

def _parse_wiu_gps(gps_val: Any = None, lat_val: Any = None, lon_val: Any = None) -> Optional[Tuple[float, float]]:
    lat = None
    lon = None
    if isinstance(gps_val, (list, tuple)) and len(gps_val) >= 2:
        lat, lon = gps_val[0], gps_val[1]
    elif isinstance(gps_val, dict):
        lat = gps_val.get("lat") if gps_val.get("lat") is not None else gps_val.get("latitude")
        lon = gps_val.get("lon") if gps_val.get("lon") is not None else gps_val.get("longitude")
    elif isinstance(gps_val, str) and gps_val.strip():
        s = gps_val.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list) and len(parsed) >= 2:
                    lat, lon = parsed[0], parsed[1]
            except Exception:
                pass
        if lat is None or lon is None:
            parts = [p.strip() for p in re.split(r"[,;\s]+", s.strip("()[] ")) if p.strip()]
            if len(parts) >= 2:
                lat, lon = parts[0], parts[1]

    if lat is None or lon is None:
        if lat_val is not None and lon_val is not None:
            lat, lon = lat_val, lon_val

    if lat is None or lon is None:
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (ValueError, TypeError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    if lat_f == 0.0 and lon_f == 0.0:
        return None
    return (lat_f, lon_f)


def _parse_ctc_csv(raw_val: Any) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()

    def _add(item: str):
        tok = str(item).strip()
        if not tok:
            return
        k = tok.lower()
        if k not in seen:
            seen.add(k)
            out.append(tok)

    if raw_val is None or isinstance(raw_val, bool):
        return out
    if isinstance(raw_val, (list, tuple, set)):
        for elem in raw_val:
            if elem is not None and not isinstance(elem, bool):
                for part in re.split(r"[,;]+", str(elem)):
                    _add(part)
    else:
        for part in re.split(r"[,;]+", str(raw_val)):
            _add(part)
    return out


def _normalize_wiu_key(wiu_id: Any) -> str:
    if wiu_id is None or isinstance(wiu_id, bool):
        return ""
    s = str(wiu_id).strip()
    if not s:
        return ""
    if re.fullmatch(r"-?\d+", s):
        try:
            return str(int(s))
        except Exception:
            pass
    return s


def _wiu_sort_scalar(wiu_str: str) -> Tuple[int, int, str]:
    s = str(wiu_str).strip()
    if re.fullmatch(r"-?\d+", s):
        return (0, int(s), s)
    return (1, 0, s)


def _haversine_miles_coords(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_mi = 3958.7613
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2.0) ** 2) + math.cos(p1) * math.cos(p2) * (math.sin(dl / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r_mi * c


class WIUAddressCache:
    def __init__(self, cache_filepath: str = WIU_CACHE_FILE, load_existing_cache: bool = True):
        self.cache_filepath = cache_filepath
        self.wiu_records: Dict[str, dict] = {}
        self.last_banc_loaded_ok: bool = False
        self.last_banc_error: str = ""
        self._save_lock = threading.Lock()
        self._save_pending: bool = False
        self._save_thread: Optional[threading.Thread] = None
        if load_existing_cache:
            self.load_cache()

    def load_cache(self):
        if os.path.exists(self.cache_filepath):
            try:
                with open(self.cache_filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.wiu_records = data.get("wius", {})
            except Exception as exc:
                print(f"[WARN] Could not load WIU cache '{self.cache_filepath}': {exc}")
        # Phase 3: Automatically merge any WIU discovery JSON exported by Engine/Viewer
        for cand_disc in (
            os.path.join(os.getcwd(), "config", "wiu_discovery.json"),
            os.path.join(os.getcwd(), "wiu_discovery.json"),
        ):
            if os.path.exists(cand_disc):
                try:
                    self.load_from_discovery_json(cand_disc)
                except Exception:
                    pass

    def load_from_discovery_json(self, filepath: str) -> int:
        """Imports discovered WIUs, correlated CTC CP addresses, and auto-classified bit offsets from wiu_discovery.json."""
        if not filepath or not os.path.exists(filepath):
            return 0
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        wius_map = data.get("wius") if isinstance(data, dict) else None
        if not isinstance(wius_map, dict):
            return 0
        loaded = 0
        for raw_k, entry in wius_map.items():
            if not isinstance(entry, dict):
                continue
            key = _normalize_wiu_key(entry.get("wiu_id", raw_k))
            if not key:
                continue
            self._ingest_wiu_row_dict(entry)
            rec = self.wiu_records.get(key)
            if not isinstance(rec, dict):
                continue
            mb = int(entry.get("max_base_bits") or 0)
            if mb > 0:
                rec["max_base_bits"] = max(int(rec.get("max_base_bits", 0)), mb)
            chs = entry.get("channels")
            if isinstance(chs, list):
                ex_chs = list(rec.get("channels") or [])
                for c in chs:
                    try:
                        ci = int(c)
                        if ci not in ex_chs:
                            ex_chs.append(ci)
                    except (ValueError, TypeError):
                        pass
                rec["channels"] = ex_chs
            for fld in ("suggested_signals", "suggested_switches", "suggested_occs", "ctc_correlations"):
                if isinstance(entry.get(fld), list) and entry.get(fld):
                    rec[fld] = list(entry[fld])
            if entry.get("change_count") is not None:
                rec["change_count"] = max(int(rec.get("change_count", 0)), int(entry.get("change_count") or 0))
            loaded += 1
        return loaded

    def get_bit_offset_suggestions(
        self,
        wiu_id: Any,
        field_kind: str,
    ) -> Tuple[List[str], str]:
        """
        Returns (prioritized_offset_choices, hint_tooltip) for `field_kind` in ('sig', 'sw', 'occ')
        using discovered bit-field classifications stored in `wiu_records`.
        """
        key = _normalize_wiu_key(wiu_id)
        rec = self.wiu_records.get(key) if key else None
        max_bits = max(32, int(rec.get("max_base_bits", 32)) if isinstance(rec, dict) else 32)
        all_offs = [str(i) for i in range(max_bits)]
        if not isinstance(rec, dict):
            return all_offs, ""

        fld_map = {
            "sig": ("suggested_signals", "5b signal"),
            "sw": ("suggested_switches", "2b switch"),
            "occ": ("suggested_occs", "1b occupancy"),
        }
        rec_key, kind_lbl = fld_map.get(field_kind, ("", ""))
        sugs = rec.get(rec_key) if rec_key else None
        if not isinstance(sugs, list) or not sugs:
            return all_offs, ""

        conf_rank = {"high": 0, "med": 1, "low": 2}
        ranked = sorted(
            [s for s in sugs if isinstance(s, dict) and s.get("offset") is not None],
            key=lambda s: (conf_rank.get(str(s.get("confidence", "low")), 3), int(s["offset"])),
        )
        prioritized: List[str] = []
        hint_parts: List[str] = []
        for s in ranked:
            off_s = str(int(s["offset"]))
            if off_s not in prioritized:
                prioritized.append(off_s)
            hint_parts.append(f"{off_s}({s.get('confidence', '?')})")
        remaining = [o for o in all_offs if o not in prioritized]
        base_b = int(rec.get("max_base_bits") or 0)
        b_tag = f" [{base_b}b]" if base_b > 0 else ""
        hint = f"Discovered {kind_lbl} offsets for WIU {key}{b_tag}: {', '.join(hint_parts[:6])}"
        return prioritized + remaining, hint

    def save_cache(self):
        with self._save_lock:
            records_snap = dict(self.wiu_records)
        data = {
            "version": CREATOR_VERSION,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "wius": records_snap,
        }
        tmp_path = f"{self.cache_filepath}.{os.getpid()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, self.cache_filepath)
            self._sync_id_name_db_async(records_snap)
        except Exception as exc:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            print(f"[WARN] Could not save WIU cache '{self.cache_filepath}': {exc}")

    def _sync_id_name_db_async(self, records_snap: dict):
        """Mirrors WIU ID->Name entries into local SQLite ID-name DB in a background thread."""
        if _id_name_db is None or not records_snap:
            return
        cache_dir = os.path.dirname(os.path.abspath(self.cache_filepath or WIU_CACHE_FILE))
        db_path = os.path.join(cache_dir, "config", "id_names.db")

        def _worker():
            try:
                pairs = _id_name_db.extract_pairs_from_wiu_cache_dict({"wius": records_snap}, source="wiu_cache")
                if pairs:
                    _id_name_db.IdNameDatabase(db_path).upsert_many(pairs)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="CreatorIdNameSync").start()

    def _bg_save_worker(self):
        while True:
            with self._save_lock:
                self._save_pending = False
            self.save_cache()
            with self._save_lock:
                if not self._save_pending:
                    self._save_thread = None
                    break

    def save_cache_async(self):
        """Queues non-blocking background persistence of the WIU cache so UI edits never freeze."""
        save_fn = getattr(self, "save_cache", None)
        if getattr(save_fn, "__func__", None) is not WIUAddressCache.save_cache:
            # Respect test mocks overriding save_cache synchronously
            self.save_cache()
            return
        with self._save_lock:
            self._save_pending = True
            t = self._save_thread
            if t is None or not t.is_alive():
                t = threading.Thread(target=self._bg_save_worker, daemon=True, name="CreatorWiuCacheWriter")
                self._save_thread = t
                t.start()

    def register_wiu(
        self,
        wiu_id: Any,
        base_bits: int = 16,
        channel: int = 1,
        name: Optional[str] = None,
        gps: Any = None,
        has_ctc: Optional[bool] = None,
        ctc_addresses: Any = None,
    ):
        key = _normalize_wiu_key(wiu_id)
        if not key:
            return
        try:
            wid_stored: Any = int(key) if re.fullmatch(r"-?\d+", key) else key
        except Exception:
            wid_stored = key

        parsed_gps = _parse_wiu_gps(gps)
        parsed_ctcs = _parse_ctc_csv(ctc_addresses)
        norm_name = str(name).strip() if name is not None else ""

        if key not in self.wiu_records:
            self.wiu_records[key] = {
                "wiu_id": wid_stored,
                "max_base_bits": int(base_bits),
                "channels": [int(channel)],
                "seen_count": 1,
                "name": norm_name,
                "gps": [parsed_gps[0], parsed_gps[1]] if parsed_gps else None,
                "ctc_addresses": parsed_ctcs,
                "has_ctc": bool(parsed_ctcs) or bool(has_ctc),
            }
        else:
            rec = self.wiu_records[key]
            rec["max_base_bits"] = max(int(rec.get("max_base_bits", 0)), int(base_bits))
            if int(channel) not in rec.get("channels", []):
                rec.setdefault("channels", []).append(int(channel))
            rec["seen_count"] = int(rec.get("seen_count", 0)) + 1
            if norm_name and not str(rec.get("name", "")).strip():
                rec["name"] = norm_name
            if parsed_gps and _parse_wiu_gps(rec.get("gps")) is None:
                rec["gps"] = [parsed_gps[0], parsed_gps[1]]
            if parsed_ctcs:
                existing_ctcs = _parse_ctc_csv(rec.get("ctc_addresses"))
                rec["ctc_addresses"] = _parse_ctc_csv(existing_ctcs + parsed_ctcs)
            if parsed_ctcs or has_ctc:
                rec["has_ctc"] = bool(rec.get("has_ctc")) or bool(parsed_ctcs) or bool(has_ctc)

    def _ingest_wiu_row_dict(self, row_dict: dict) -> bool:
        """Ingests or merges a single WIU metadata dict (from SQLite or Banc GET_WIUS) into wiu_records."""
        if not isinstance(row_dict, dict):
            return False
        lower_map = {str(k).lower(): v for k, v in row_dict.items()}

        def _get(col_key: str, *alts: str) -> Any:
            for ck in (col_key,) + alts:
                kl = ck.lower()
                if kl in lower_map:
                    return lower_map[kl]
            return None

        raw_wid = _get("wiu_id", "id")
        key = _normalize_wiu_key(raw_wid)
        if not key:
            return False

        w_name = str(_get("name", "wiu_name", "label") or "").strip()
        gps_tup = _parse_wiu_gps(
            _get("gps"),
            _get("lat", "latitude"),
            _get("lon", "longitude"),
        )
        raw_ctcs = _get("ctc_addresses", "ctc_id", "ctc")
        ctc_list = _parse_ctc_csv(raw_ctcs)
        raw_has_ctc = _get("has_ctc")
        has_ctc = bool(ctc_list) or (
            bool(int(raw_has_ctc)) if isinstance(raw_has_ctc, (int, float)) else (
                str(raw_has_ctc).strip().lower() in ("1", "true", "yes", "on") if raw_has_ctc is not None else False
            )
        )

        try:
            wid_stored: Any = int(key) if re.fullmatch(r"-?\d+", key) else key
        except Exception:
            wid_stored = key

        submitter = str(_get("submitter") or "")
        first_submitted = str(_get("first_submitted") or "")
        last_updated = str(_get("last_updated") or "")

        existing = self.wiu_records.get(key)
        if existing is None:
            self.wiu_records[key] = {
                "wiu_id": wid_stored,
                "max_base_bits": 16,
                "channels": [1],
                "seen_count": 1,
                "name": w_name,
                "gps": [gps_tup[0], gps_tup[1]] if gps_tup else None,
                "ctc_addresses": ctc_list,
                "has_ctc": has_ctc,
                "submitter": submitter,
                "first_submitted": first_submitted,
                "last_updated": last_updated,
            }
        else:
            if w_name:
                existing["name"] = w_name
            if gps_tup:
                existing["gps"] = [gps_tup[0], gps_tup[1]]
            ex_ctcs = _parse_ctc_csv(existing.get("ctc_addresses"))
            merged_ctcs = _parse_ctc_csv(ex_ctcs + ctc_list)
            existing["ctc_addresses"] = merged_ctcs
            existing["has_ctc"] = bool(existing.get("has_ctc")) or has_ctc or bool(merged_ctcs)
            if submitter:
                existing["submitter"] = submitter
            if first_submitted and not existing.get("first_submitted"):
                existing["first_submitted"] = first_submitted
            if last_updated:
                existing["last_updated"] = last_updated
        return True

    def load_from_wius_table(
        self,
        db_filepath: str,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> int:
        """Reads suggested WIUs and metadata directly from the SQLite 'wius' table instead of scanning 'packets'."""
        if not os.path.exists(db_filepath):
            if progress_cb:
                progress_cb(f"SQLite file '{db_filepath}' not found.")
            return 0

        loaded_count = 0
        conn = None
        try:
            if progress_cb:
                progress_cb(f"Reading WIUs from 'wius' table in '{os.path.basename(db_filepath)}'. Please wait...")
            conn = sqlite3.connect(db_filepath)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND LOWER(name)='wius'")
            tbl_row = cur.fetchone()
            if not tbl_row:
                if progress_cb:
                    progress_cb(f"No 'wius' table found in '{os.path.basename(db_filepath)}'.")
                return 0

            tbl_name = tbl_row[0]
            cur.execute(f"PRAGMA table_info({tbl_name})")
            col_names = [c[1] for c in cur.fetchall()]

            if progress_cb:
                progress_cb(f"Loading entries from '{tbl_name}' table...")

            cur.execute(f"SELECT {', '.join(col_names)} FROM {tbl_name}")
            rows = cur.fetchall()
            conn.close()
            conn = None

            for row in rows:
                row_dict = {col_names[i]: row[i] for i in range(min(len(col_names), len(row)))}
                if self._ingest_wiu_row_dict(row_dict):
                    loaded_count += 1
        except Exception as exc:
            print(f"[WARN] Error reading 'wius' table from '{db_filepath}': {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if loaded_count > 0:
            self.save_cache()
        if progress_cb:
            progress_cb(f"Completed! Loaded {loaded_count} WIU record(s) from 'wius' table.")
        return loaded_count

    def load_from_banc(
        self,
        banc_client: Any,
        progress_cb: Optional[Callable[[str], None]] = None,
        timeout: float = 3.0,
        replace_existing: bool = True,
    ) -> int:
        """
        Loads suggested WIUs and metadata directly from a configured & valid Banc Cloud service.
        Returns loaded record count (>= 0) on success, or -1 if Banc is unreachable/invalid.
        """
        self.last_banc_loaded_ok = False
        self.last_banc_error = ""
        if not mosfet_client.is_valid_banc_client(banc_client):
            self.last_banc_error = "Banc client is not configured or invalid"
            return -1

        loaded_count = 0
        try:
            if progress_cb:
                progress_cb("Querying 'wius' table from Banc Cloud. Please wait...")
            rows = banc_client.get_wius_sync(timeout=timeout)
            if not isinstance(rows, list):
                raise ValueError("Invalid response from Banc GET_WIUS: expected list")
            if replace_existing:
                self.wiu_records.clear()
            for row in rows:
                if self._ingest_wiu_row_dict(row):
                    loaded_count += 1
            # Optionally enrich unlocated WIUs with anonymized multi-SDR RF estimates from Banc
            # (stored strictly as 'est_gps', NEVER overwriting verified ground-truth 'gps')
            if callable(getattr(banc_client, "get_estimates_sync", None)):
                try:
                    est_rows = banc_client.get_estimates_sync(category="wiu", timeout=timeout)
                    if isinstance(est_rows, list):
                        for er in est_rows:
                            if not isinstance(er, dict):
                                continue
                            ekey = _normalize_wiu_key(er.get("unit_id"))
                            elat = er.get("est_lat")
                            elon = er.get("est_lon")
                            if not ekey or elat is None or elon is None:
                                continue
                            try:
                                elat_f, elon_f = float(elat), float(elon)
                                erad_km = float(er.get("est_radius_km", 5.0))
                            except (ValueError, TypeError):
                                continue
                            rec = self.wiu_records.get(ekey)
                            if rec is None:
                                try:
                                    wid_stored: Any = int(ekey) if re.fullmatch(r"-?\d+", ekey) else ekey
                                except Exception:
                                    wid_stored = ekey
                                rec = {
                                    "wiu_id": wid_stored,
                                    "max_base_bits": 16,
                                    "channels": [1],
                                    "seen_count": int(er.get("sample_count", 1) or 1),
                                    "name": "",
                                    "gps": None,
                                    "ctc_addresses": [],
                                    "has_ctc": False,
                                    "submitter": "",
                                    "first_submitted": "",
                                    "last_updated": "",
                                }
                                self.wiu_records[ekey] = rec
                            if not rec.get("gps"):
                                rec["est_gps"] = [elat_f, elon_f]
                                rec["est_radius_km"] = round(erad_km, 2)
                                rec["est_confidence"] = str(er.get("confidence") or "low")
                except Exception:
                    pass
            self.last_banc_loaded_ok = True
            if loaded_count > 0 or replace_existing:
                self.save_cache()
            if progress_cb:
                progress_cb(f"Completed! Loaded {loaded_count} WIU record(s) from Banc Cloud 'wius' table.")
            return loaded_count
        except Exception as exc:
            self.last_banc_loaded_ok = False
            self.last_banc_error = str(exc)
            print(f"[WARN] Could not load WIUs from Banc Cloud: {exc}")
            return -1

    def harvest_from_sqlite(
        self,
        db_filepath: str,
        engine: DispatcherEngine,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> int:
        if not os.path.exists(db_filepath):
            if progress_cb:
                progress_cb(f"SQLite file '{db_filepath}' not found.")
            return 0

        cutoff_epoch = time.time() - 86400.0
        cutoff_iso = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(cutoff_epoch))
        parsed_count = 0

        try:
            if progress_cb:
                progress_cb(f"Opening SQLite database '{os.path.basename(db_filepath)}'. Please wait...")
            conn = sqlite3.connect(db_filepath)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]

            all_table_rows: List[Tuple[str, List[Any]]] = []
            for tbl in tables:
                cur.execute(f"PRAGMA table_info({tbl})")
                cols = cur.fetchall()
                col_names = [c[1] for c in cols]

                payload_cols = [
                    c for c in col_names
                    if any(k in c.lower() for k in ("packet", "payload", "raw", "data", "bytes", "hex", "frame", "msg"))
                ]
                if not payload_cols:
                    payload_cols = col_names

                ts_cols = [
                    c for c in col_names
                    if any(k in c.lower() for k in ("time", "ts", "date", "created", "received", "epoch"))
                ]

                rows = []
                if ts_cols:
                    tcol = ts_cols[0]
                    try:
                        cur.execute(
                            f"SELECT {', '.join(payload_cols)} FROM {tbl} "
                            f"WHERE ({tcol} >= ? OR {tcol} >= ?)",
                            (cutoff_epoch, cutoff_iso),
                        )
                        rows = cur.fetchall()
                    except sqlite3.Error:
                        rows = []
                if not rows:
                    try:
                        cur.execute(f"SELECT {', '.join(payload_cols)} FROM {tbl} LIMIT 50000")
                        rows = cur.fetchall()
                    except sqlite3.Error:
                        continue
                if rows:
                    all_table_rows.append((tbl, rows))

            for tbl, rows in all_table_rows:
                if progress_cb:
                    progress_cb(f"Parsing {len(rows)} packets from table '{tbl}'. Please wait...")
                for row in rows:
                    for cell in row:
                        raw_input = self._coerce_packet_cell(cell)
                        if raw_input is None:
                            continue
                        for parser_obj in engine.parsers:
                            try:
                                res = parser_obj.parse(raw_input)
                            except Exception:
                                continue
                            if isinstance(res, dict) and res.get("is_valid"):
                                pdata = res.get("data", res)
                                wiu_id = pdata.get("_node_id_")
                                if wiu_id is not None:
                                    base_b = int(pdata.get("_base_", 16) or 16)
                                    ch = int(pdata.get("Channel", 1) or 1)
                                    self.register_wiu(int(wiu_id), base_b, ch)
                                    parsed_count += 1
                                break
            conn.close()
        except Exception as exc:
            print(f"[WARN] Error harvesting SQLite DB '{db_filepath}': {exc}")

        if parsed_count > 0:
            self.save_cache()
        if progress_cb:
            progress_cb(f"Completed! Parsed {parsed_count} valid packets ({len(self.wiu_records)} unique WIUs cached).")
        return parsed_count

    @staticmethod
    def _coerce_packet_cell(cell: Any) -> Optional[bytes]:
        if cell is None:
            return None
        if isinstance(cell, bytes):
            return cell
        if isinstance(cell, str):
            s = cell.strip()
            if not s:
                return None
            clean_hex = s[2:] if s.lower().startswith("0x") else s.replace(" ", "")
            if len(clean_hex) >= 8 and len(clean_hex) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in clean_hex):
                try:
                    return bytes.fromhex(clean_hex)
                except ValueError:
                    pass
        return None

    def get_ctc_addresses(
        self,
        wiu_id: Any,
        layout_elements: Optional[Dict[str, BaseElement]] = None,
    ) -> List[str]:
        key = _normalize_wiu_key(wiu_id)
        if not key:
            return []
        collected: List[str] = []
        rec = self.wiu_records.get(key)
        if isinstance(rec, dict):
            collected.extend(_parse_ctc_csv(rec.get("ctc_addresses")))
        if layout_elements:
            for el in layout_elements.values():
                el_wid = getattr(el, "wiu_id", None)
                if el_wid is None and getattr(el, "elem_type", "") == "base":
                    el_wid = getattr(el, "radio_id", None)
                if el_wid is not None and _normalize_wiu_key(el_wid) == key:
                    collected.extend(_parse_ctc_csv(getattr(el, "ctc_id", "")))
        return _parse_ctc_csv(collected)

    def get_wiu_gps(
        self,
        wiu_id: Any,
        layout_elements: Optional[Dict[str, BaseElement]] = None,
    ) -> Optional[Tuple[float, float]]:
        key = _normalize_wiu_key(wiu_id)
        if not key:
            return None
        rec = self.wiu_records.get(key)
        if isinstance(rec, dict):
            g = _parse_wiu_gps(rec.get("gps"))
            if g is not None:
                return g
        if layout_elements:
            for el in layout_elements.values():
                el_wid = getattr(el, "wiu_id", None)
                if el_wid is None and getattr(el, "elem_type", "") == "base":
                    el_wid = getattr(el, "radio_id", None)
                if el_wid is not None and _normalize_wiu_key(el_wid) == key:
                    g = _parse_wiu_gps(getattr(el, "gps", None))
                    if g is not None:
                        return g
        return None

    def get_wiu_estimated_gps(self, wiu_id: Any) -> Optional[Tuple[float, float, float, str]]:
        """Returns (est_lat, est_lon, est_radius_km, confidence) for an unverified RF-estimated WIU, or None."""
        key = _normalize_wiu_key(wiu_id)
        if not key:
            return None
        rec = self.wiu_records.get(key)
        if not isinstance(rec, dict):
            return None
        g = _parse_wiu_gps(rec.get("est_gps"))
        if g is None:
            return None
        rad_km = float(rec.get("est_radius_km", 5.0) or 5.0)
        conf = str(rec.get("est_confidence") or "low")
        return g[0], g[1], rad_km, conf

    def get_suggestion_list(
        self,
        layout_elements: Dict[str, BaseElement],
        ref_gps: Optional[Tuple[float, float]] = None,
    ) -> List[str]:
        ids: Set[str] = set()
        layout_gps_by_wiu: Dict[str, Tuple[float, float]] = {}
        for el in (layout_elements or {}).values():
            el_wid = getattr(el, "wiu_id", None)
            if el_wid is None and getattr(el, "elem_type", "") == "base":
                el_wid = getattr(el, "radio_id", None)
            if el_wid is not None:
                nk = _normalize_wiu_key(el_wid)
                if nk:
                    ids.add(nk)
                    if nk not in layout_gps_by_wiu:
                        g = _parse_wiu_gps(getattr(el, "gps", None))
                        if g is not None:
                            layout_gps_by_wiu[nk] = g

        for k, v in self.wiu_records.items():
            raw = v.get("wiu_id", k) if isinstance(v, dict) else k
            nk = _normalize_wiu_key(raw)
            if nk:
                ids.add(nk)

        parsed_ref = _parse_wiu_gps(ref_gps)
        if parsed_ref is not None:
            ref_lat, ref_lon = parsed_ref
            wiu_gps_map: Dict[str, Tuple[float, float]] = {}
            for wid_str in ids:
                rec = self.wiu_records.get(wid_str)
                g = None
                if isinstance(rec, dict):
                    g = _parse_wiu_gps(rec.get("gps"))
                    if g is None:
                        g = _parse_wiu_gps(rec.get("est_gps"))
                if g is None:
                    g = layout_gps_by_wiu.get(wid_str)
                if g is not None:
                    wiu_gps_map[wid_str] = g

            def _prox_key(wid_str: str) -> Tuple[int, float, Tuple[int, int, str]]:
                g = wiu_gps_map.get(wid_str)
                if g is not None:
                    dist = _haversine_miles_coords(ref_lat, ref_lon, g[0], g[1])
                    return (0, round(dist, 6), _wiu_sort_scalar(wid_str))
                return (1, float("inf"), _wiu_sort_scalar(wid_str))

            return sorted(ids, key=_prox_key)

        return sorted(ids, key=_wiu_sort_scalar)


# =====================================================================
# 2. 45-DEGREE GEOMETRY & TOPOLOGY ASSISTANT
# =====================================================================

def format_hex_lines(hex_str: str, bytes_per_line: int = 16) -> List[str]:
    """Break a raw hex string into formatted lines of spaced bytes (e.g. '02 01 04 1B ...')."""
    clean = re.sub(r"[^0-9a-fA-F]", "", hex_str or "").upper()
    if not clean:
        return []
    tokens = [clean[i:i+2] for i in range(0, len(clean), 2)]
    lines = []
    for i in range(0, len(tokens), bytes_per_line):
        chunk = tokens[i:i + bytes_per_line]
        lines.append(" ".join(chunk))
    return lines


def copy_to_clipboard(text: str) -> bool:
    """Cross-platform clipboard copy helper."""
    if not text:
        return False
    copied = False
    try:
        import tkinter as tk
        r = tk.Tk(); r.withdraw()
        r.clipboard_clear(); r.clipboard_append(text); r.update(); r.destroy()
        copied = True
    except Exception:
        pass
    if not copied and os.name == "nt":
        try:
            import subprocess
            subprocess.run(["clip"], input=text.encode("utf-8"), check=False)
            copied = True
        except Exception:
            pass
    if not copied:
        try:
            pygame.scrap.init()
            pygame.scrap.put(pygame.SCRAP_TEXT, text.encode("utf-8"))
            copied = True
        except Exception:
            pass
    return copied


class LayoutTopologyAssistant:
    LOGICAL_UNITS_PER_MILE = 4.0

    @classmethod
    def get_track_endpoints_logical(cls, el_dict_or_obj: Any) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        if isinstance(el_dict_or_obj, dict):
            cx, cy = float(el_dict_or_obj.get("x", 0)), float(el_dict_or_obj.get("y", 0))
            length_mi = float(el_dict_or_obj.get("length_miles", 0.5) or 0.5)
            orient = el_dict_or_obj.get("orientation", "E-W")
        else:
            cx, cy = float(el_dict_or_obj.x), float(el_dict_or_obj.y)
            length_mi = float(getattr(el_dict_or_obj, "length_miles", 0.5) or 0.5)
            orient = getattr(el_dict_or_obj, "orientation", "E-W")

        half_span = max(0.4, (length_mi * cls.LOGICAL_UNITS_PER_MILE) / 2.0)
        if orient == "N-S":
            dx, dy = 0.0, half_span
        elif orient == "NE-SW":
            d = half_span * 0.70710678
            dx, dy = d, -d
        elif orient == "NW-SE":
            d = half_span * 0.70710678
            dx, dy = d, d
        else:
            dx, dy = half_span, 0.0
        return (cx - dx, cy - dy), (cx + dx, cy + dy)

    @staticmethod
    def compute_45deg_polyline(p1: Tuple[float, float], p2: Tuple[float, float]) -> List[Tuple[float, float]]:
        x1, y1 = p1
        x2, y2 = p2
        dx = x2 - x1
        dy = y2 - y1
        adx, ady = abs(dx), abs(dy)

        if adx < 1e-3 or ady < 1e-3 or abs(adx - ady) < 1e-3:
            return [p1, p2]

        diag = min(adx, ady)
        sx = 1.0 if dx > 0 else -1.0
        sy = 1.0 if dy > 0 else -1.0

        if adx > ady:
            knee = (x2 - sx * diag, y1)
        else:
            knee = (x1, y2 - sy * diag)
        return [p1, knee, p2]

    @staticmethod
    def vector_to_compass(dx: float, dy: float) -> str:
        angle_deg = math.degrees(math.atan2(-dy, dx))
        if -22.5 <= angle_deg < 22.5:
            return "E"
        if 22.5 <= angle_deg < 67.5:
            return "NE"
        if 67.5 <= angle_deg < 112.5:
            return "N"
        if 112.5 <= angle_deg < 157.5:
            return "NW"
        if angle_deg >= 157.5 or angle_deg < -157.5:
            return "W"
        if -157.5 <= angle_deg < -112.5:
            return "SW"
        if -112.5 <= angle_deg < -67.5:
            return "S"
        return "SE"

    @staticmethod
    def vector_to_track_orientation(dx: float, dy: float) -> str:
        c = LayoutTopologyAssistant.vector_to_compass(dx, dy)
        if c in ("E", "W"):
            return "E-W"
        if c in ("N", "S"):
            return "N-S"
        if c in ("NE", "SW"):
            return "NE-SW"
        return "NW-SE"

    @classmethod
    def determine_relative_direction(cls, source_el: BaseElement, target_el: BaseElement) -> str:
        """Determines the compass direction of target_el relative to source_el.
        If source_el has an orientation in TRACK_ORIENTATIONS, only directions parallel
        to source_el's orientation are returned.
        """
        dx = float(target_el.x - source_el.x)
        dy = float(target_el.y - source_el.y)

        orient = getattr(source_el, "orientation", None)
        if orient and orient in TRACK_ORIENTATIONS:
            if orient == "E-W":
                return "E" if dx >= 0 else "W"
            elif orient == "N-S":
                return "N" if dy <= 0 else "S"
            elif orient == "NE-SW":
                # Along NE (dx>0, dy<0), dot product with (1, -1) is dx - dy
                return "NE" if (dx - dy) >= 0 else "SW"
            elif orient == "NW-SE":
                # Along SE (dx>0, dy>0), dot product with (1, 1) is dx + dy
                return "SE" if (dx + dy) >= 0 else "NW"

        return cls.vector_to_compass(dx, dy)

    @staticmethod
    def endpoints_in_same_tile(p1: Tuple[float, float], p2: Tuple[float, float]) -> bool:
        """Returns True if two logical points lie within the same grid tile square or radius."""
        return math.hypot(p1[0] - p2[0], p1[1] - p2[1]) <= 0.85

    @classmethod
    def connect_track_ends_in_same_tile(cls, target: TrackSegment, elements: Dict[str, BaseElement]) -> int:
        """
        Connects a TrackSegment to any other TrackSegment or Turnout whose endpoint
        is dragged into the exact same tile square.
        """
        if not isinstance(target, TrackSegment):
            return 0
        t_ends = cls.get_track_endpoints_logical(target)
        orient = target.orientation
        if orient == "E-W":
            end_dirs = [("W", t_ends[0]), ("E", t_ends[1])]
        elif orient == "N-S":
            end_dirs = [("N", t_ends[0]), ("S", t_ends[1])]
        elif orient == "NE-SW":
            end_dirs = [("SW", t_ends[0]), ("NE", t_ends[1])]
        else:
            end_dirs = [("NW", t_ends[0]), ("SE", t_ends[1])]

        connected_count = 0
        for eid, other in elements.items():
            if eid == target.id or not isinstance(other, (TrackSegment, Turnout)):
                continue
            if isinstance(other, TrackSegment):
                o_ends = cls.get_track_endpoints_logical(other)
                o_orient = other.orientation
                if o_orient == "E-W":
                    o_end_dirs = [("W", o_ends[0]), ("E", o_ends[1])]
                elif o_orient == "N-S":
                    o_end_dirs = [("N", o_ends[0]), ("S", o_ends[1])]
                elif o_orient == "NE-SW":
                    o_end_dirs = [("SW", o_ends[0]), ("NE", o_ends[1])]
                else:
                    o_end_dirs = [("NW", o_ends[0]), ("SE", o_ends[1])]

                for t_dir, t_pt in end_dirs:
                    for o_dir, o_pt in o_end_dirs:
                        if cls.endpoints_in_same_tile(t_pt, o_pt):
                            target.neighbors.setdefault(t_dir, [])
                            if other.id not in target.neighbors[t_dir]:
                                target.neighbors[t_dir].append(other.id)
                            other.neighbors.setdefault(o_dir, [])
                            if target.id not in other.neighbors[o_dir]:
                                other.neighbors[o_dir].append(target.id)
                            connected_count += 1
            elif isinstance(other, Turnout):
                o_pt = (float(other.x), float(other.y))
                for t_dir, t_pt in end_dirs:
                    if cls.endpoints_in_same_tile(t_pt, o_pt):
                        target.neighbors.setdefault(t_dir, [])
                        if other.id not in target.neighbors[t_dir]:
                            target.neighbors[t_dir].append(other.id)
                        opp_orient = OPPOSITE_DIR.get(other.orientation, "W")
                        cdir_from_to = OPPOSITE_DIR.get(t_dir, "E")
                        if not other.common_neighbor and cdir_from_to == opp_orient:
                            other.common_neighbor = target.id
                        elif not other.normal_neighbor and target.id != other.common_neighbor:
                            other.normal_neighbor = target.id
                        elif not other.reverse_neighbor and target.id not in (other.common_neighbor, other.normal_neighbor):
                            other.reverse_neighbor = target.id
                        connected_count += 1
        return connected_count

    @classmethod
    def auto_suggest_connections(cls, target: BaseElement, elements: Dict[str, BaseElement]):
        if isinstance(target, TrackSegment):
            # In Creator, tracks only auto-connect if their ends are dragged within the same tile square
            cls.connect_track_ends_in_same_tile(target, elements)
            return

        candidates: List[Tuple[float, str, BaseElement]] = []
        t_ends = cls.get_track_endpoints_logical(target) if isinstance(target, TrackSegment) else ((float(target.x), float(target.y)),)

        if isinstance(target, (TrackSegment, Turnout)):
            search_radius = 1.5
        elif isinstance(target, Crossing):
            search_radius = 4.0
        else:
            search_radius = 3.5

        for eid, other in elements.items():
            if eid == target.id or other.elem_type in SYSTEM_LIST_TYPES:
                continue
            dx = other.x - target.x
            dy = other.y - target.y
            center_dist = math.hypot(dx, dy)

            o_ends = cls.get_track_endpoints_logical(other) if isinstance(other, TrackSegment) else ((float(other.x), float(other.y)),)
            min_end_dist = min(
                math.hypot(tx - ox, ty - oy)
                for (tx, ty) in t_ends
                for (ox, oy) in o_ends
            )
            eff_dist = min(center_dist, min_end_dist)
            
            if eff_dist <= search_radius and (abs(dx) > 0.01 or abs(dy) > 0.01):
                cdir = cls.vector_to_compass(dx, dy)
                candidates.append((eff_dist, cdir, other))

        candidates.sort(key=lambda item: item[0])

        if isinstance(target, TrackSegment):
            track_cands = [(d, cdir, o) for d, cdir, o in candidates if isinstance(o, (TrackSegment, Turnout))]
            orient = target.orientation
            if orient == "E-W":
                fwd_dirs, back_dirs = ("E", "NE", "SE"), ("W", "NW", "SW")
            elif orient == "N-S":
                fwd_dirs, back_dirs = ("N", "NE", "NW"), ("S", "SE", "SW")
            elif orient == "NE-SW":
                fwd_dirs, back_dirs = ("NE", "N", "E"), ("SW", "S", "W")
            else:
                fwd_dirs, back_dirs = ("SE", "S", "E"), ("NW", "N", "W")

            if not any(target.neighbors.get(d) for d in fwd_dirs):
                for _, cdir, other in track_cands:
                    if cdir in fwd_dirs:
                        target.neighbors.setdefault(cdir, [])
                        if other.id not in target.neighbors[cdir]:
                            target.neighbors[cdir].append(other.id)
                        cls._add_reciprocal_link(other, target, OPPOSITE_DIR[cdir])
                        break

            if not any(target.neighbors.get(d) for d in back_dirs):
                for _, cdir, other in track_cands:
                    if cdir in back_dirs:
                        target.neighbors.setdefault(cdir, [])
                        if other.id not in target.neighbors[cdir]:
                            target.neighbors[cdir].append(other.id)
                        cls._add_reciprocal_link(other, target, OPPOSITE_DIR[cdir])
                        break

            if not target.parallel_track_id:
                for dist, cdir, other in track_cands:
                    if isinstance(other, TrackSegment) and other.orientation == target.orientation and dist <= 4.0:
                        if (target.orientation == "E-W" and cdir in ("N", "S")) or (
                            target.orientation == "N-S" and cdir in ("E", "W")
                        ):
                            target.parallel_track_id = other.id
                            break

        elif isinstance(target, Turnout):
            track_cands = [(d, cdir, o) for d, cdir, o in candidates if isinstance(o, (TrackSegment, Turnout))]
            opp_orient = OPPOSITE_DIR.get(target.orientation, "W")

            if not target.common_neighbor:
                for _, cdir, other in track_cands:
                    if cdir == opp_orient:
                        target.common_neighbor = other.id
                        cls._add_reciprocal_link(other, target, target.orientation)
                        break

            if not target.normal_neighbor:
                for _, cdir, other in track_cands:
                    if other.id != target.common_neighbor and cdir == target.orientation:
                        target.normal_neighbor = other.id
                        target.normal_dir = cdir
                        cls._add_reciprocal_link(other, target, OPPOSITE_DIR[cdir])
                        break

            if not target.reverse_neighbor:
                for _, cdir, other in track_cands:
                    if other.id not in (target.common_neighbor, target.normal_neighbor):
                        target.reverse_neighbor = other.id
                        target.reverse_dir = cdir
                        cls._add_reciprocal_link(other, target, OPPOSITE_DIR[cdir])
                        break

        elif isinstance(target, Signal):
            track_cands = [(d, cdir, o) for d, cdir, o in candidates if isinstance(o, (TrackSegment, Turnout))]
            if track_cands:
                if not target.protects_element:
                    target.protects_element = track_cands[0][2].id
                    prot = track_cands[0][2]
                    if isinstance(prot, Turnout) and target.id not in prot.guarded_by_signals:
                        prot.guarded_by_signals.append(target.id)

                if not target.rear_element and target.protects_element in elements:
                    prot = elements[target.protects_element]
                    opp = OPPOSITE_DIR.get(target.direction, "W")
                    if isinstance(prot, TrackSegment):
                        rear_list = prot.neighbors.get(opp, [])
                        if rear_list:
                            target.rear_element = rear_list[0]
                    elif isinstance(prot, Turnout):
                        target.rear_element = LayoutTopologyAssistant.resolve_turnout_rear_track_for_signal(
                            prot, target, elements
                        ) or prot.common_neighbor

                if not target.rear_element and len(track_cands) >= 2:
                    for _, _, other in track_cands:
                        if other.id != target.protects_element:
                            target.rear_element = other.id
                            break

        elif isinstance(target, Crossing):
            if not target.monitored_tracks:
                for dist, _, other in candidates:
                    if isinstance(other, (TrackSegment, Turnout)) and dist <= 6.0:
                        target.monitored_tracks.append(other.id)
                        if len(target.monitored_tracks) >= 2:
                            break

        elif isinstance(target, TrackJump):
            track_cands = [(d, cdir, o) for d, cdir, o in candidates if isinstance(o, (TrackSegment, Turnout))]
            if track_cands and not target.connected_element:
                _, cdir, nearest = track_cands[0]
                target.connected_element = nearest.id
                target.direction = cdir
                cls._add_reciprocal_link(nearest, target, OPPOSITE_DIR.get(cdir, "W"))
            elif target.connected_element and target.connected_element in elements:
                conn_el = elements[target.connected_element]
                cdir = cls.vector_to_compass(conn_el.x - target.x, conn_el.y - target.y)
                cls._add_reciprocal_link(conn_el, target, OPPOSITE_DIR.get(cdir, "W"))

            # Auto-pair with another TrackJump sharing the same connector letter
            my_letter = (target.letter or "A").strip().upper()
            for other in elements.values():
                if isinstance(other, TrackJump) and other.id != target.id and (other.letter or "").strip().upper() == my_letter:
                    target.paired_jump_id = other.id
                    if not other.paired_jump_id or other.paired_jump_id not in elements:
                        other.paired_jump_id = target.id
                    break

    @staticmethod
    def _add_reciprocal_link(neighbor: BaseElement, source: BaseElement, compass_from_neighbor: str):
        if isinstance(neighbor, TrackSegment):
            lst = neighbor.neighbors.setdefault(compass_from_neighbor, [])
            if source.id not in lst:
                lst.append(source.id)

    @staticmethod
    def _point_to_segment_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
        vx, vy = bx - ax, by - ay
        wx, wy = px - ax, py - ay
        len_sq = (vx * vx) + (vy * vy)
        if len_sq <= 1e-9:
            return math.hypot(px - ax, py - ay)
        t = max(0.0, min(1.0, ((wx * vx) + (wy * vy)) / len_sq))
        cx = ax + t * vx
        cy = ay + t * vy
        return math.hypot(px - cx, py - cy)

    @classmethod
    def resolve_turnout_rear_track_for_signal(
        cls,
        turnout: Any,
        sig: Any,
        elements: Dict[str, Any],
    ) -> str:
        """Selects the track behind a guarded turnout relative to the guarding signal's approach side."""
        if turnout is None or sig is None:
            return ""
        dir_vecs = {
            "N": (0.0, -1.0),
            "NE": (0.7071, -0.7071),
            "E": (1.0, 0.0),
            "SE": (0.7071, 0.7071),
            "S": (0.0, 1.0),
            "SW": (-0.7071, 0.7071),
            "W": (-1.0, 0.0),
            "NW": (-0.7071, -0.7071),
        }
        sig_dir = str(getattr(sig, "direction", "E") or "E").strip().upper()
        opp_dir = OPPOSITE_DIR.get(sig_dir, "W")
        ox, oy = dir_vecs.get(opp_dir, (-1.0, 0.0))

        pt_dir = str(getattr(turnout, "orientation", "E") or "E").strip().upper()
        norm_dir = str(getattr(turnout, "normal_dir", "E") or "E").strip().upper()
        rev_dir = str(getattr(turnout, "reverse_dir", "NE") or "NE").strip().upper()
        leg_specs = [
            ("common_neighbor", str(getattr(turnout, "common_neighbor", "") or "").strip(), OPPOSITE_DIR.get(pt_dir, "W")),
            ("normal_neighbor", str(getattr(turnout, "normal_neighbor", "") or "").strip(), norm_dir),
            ("reverse_neighbor", str(getattr(turnout, "reverse_neighbor", "") or "").strip(), rev_dir),
        ]
        turnout_id = str(getattr(turnout, "id", "") or "")
        sig_x = float(getattr(sig, "x", 0.0) or 0.0)
        sig_y = float(getattr(sig, "y", 0.0) or 0.0)

        scored: List[Tuple[float, str]] = []
        for _attr, nid, ldir in leg_specs:
            if not nid or nid == turnout_id:
                continue
            nel = elements.get(nid)
            lx, ly = dir_vecs.get(ldir, (0.0, 0.0))
            dot = (lx * ox) + (ly * oy)
            exact_bonus = 0.25 if ldir == opp_dir else 0.0
            on_approach = 1000.0 if dot > 0.25 else 0.0
            if nel is not None:
                if isinstance(nel, TrackSegment):
                    (ax, ay), (bx, by) = cls.get_track_endpoints_logical(nel)
                    dist_sig = cls._point_to_segment_dist(sig_x, sig_y, ax, ay, bx, by)
                else:
                    dist_sig = math.hypot(float(getattr(nel, "x", sig_x)) - sig_x, float(getattr(nel, "y", sig_y)) - sig_y)
                score = on_approach - (dist_sig * 2.0) + (dot * 0.5) + exact_bonus
            else:
                score = on_approach + (dot * 20.0) + (exact_bonus * 10.0)
            scored.append((score, nid))

        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            return scored[0][1]
        return str(getattr(turnout, "common_neighbor", "") or "").strip()

    @staticmethod
    def verify_layout(elements: Dict[str, BaseElement]) -> List[Tuple[str, str]]:
        issues: List[Tuple[str, str]] = []
        tracks_and_turnouts = {
            eid: el for eid, el in elements.items() if isinstance(el, (TrackSegment, Turnout))
        }
        signals = [el for el in elements.values() if isinstance(el, Signal)]

        if not tracks_and_turnouts:
            issues.append(("ERROR", "Layout contains no Track or Turnout elements."))
            return issues

        wiu_bit_owners: Dict[Tuple[int, int], List[str]] = {}

        for el in elements.values():
            if isinstance(el, Signal):
                if el.wiu_id is None:
                    issues.append(("WARN", f"Signal '{el.id}' has no wiu_id assigned yet (optional)."))
                if el.sig_bit_offset is None:
                    issues.append(("WARN", f"Signal '{el.id}' has no sig_bit_offset assigned yet (optional)."))
                elif el.sig_bit_offset < 0:
                    issues.append(("ERROR", f"Signal '{el.id}' has invalid negative sig_bit_offset ({el.sig_bit_offset})."))
                if not el.protects_element or el.protects_element not in elements:
                    issues.append(("ERROR", f"Signal '{el.id}' has unset/invalid protects_element '{el.protects_element}'."))
                if not el.rear_element or el.rear_element not in elements:
                    issues.append(("ERROR", f"Signal '{el.id}' has unset/invalid rear_element '{el.rear_element}'."))

                if el.wiu_id is not None and el.sig_bit_offset is not None and el.sig_bit_offset >= 0:
                    for b in range(el.sig_bit_offset, el.sig_bit_offset + 5):
                        key = (int(el.wiu_id), b)
                        owner_tag = f"SIG:{el.id}({el.position})"
                        wiu_bit_owners.setdefault(key, []).append(owner_tag)

            elif isinstance(el, Turnout):
                if el.wiu_id is None:
                    issues.append(("WARN", f"Turnout '{el.id}' has no wiu_id assigned yet (optional)."))
                if el.cmd_bit_offset is None:
                    issues.append(("WARN", f"Turnout '{el.id}' has no cmd_bit_offset assigned yet (optional)."))
                elif el.cmd_bit_offset < 0:
                    issues.append(("ERROR", f"Turnout '{el.id}' has invalid negative cmd_bit_offset ({el.cmd_bit_offset})."))
                for leg_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                    leg_val = getattr(el, leg_attr, "")
                    if not leg_val or leg_val not in elements:
                        issues.append(("ERROR", f"Turnout '{el.id}' has unset/invalid {leg_attr}='{leg_val}'."))

                if el.wiu_id is not None and el.cmd_bit_offset is not None and el.cmd_bit_offset >= 0:
                    for b in range(el.cmd_bit_offset, el.cmd_bit_offset + 2):
                        wiu_bit_owners.setdefault((int(el.wiu_id), b), []).append(f"TO_CMD:{el.id}")

                if el.has_occ_bit:
                    if el.occ_bit_offset is None:
                        issues.append(("WARN", f"Turnout '{el.id}' has_occ_bit=True but occ_bit_offset is unset (optional)."))
                    elif el.wiu_id is not None:
                        wiu_bit_owners.setdefault((int(el.wiu_id), int(el.occ_bit_offset)), []).append(f"TO_OCC:{el.id}")

            elif isinstance(el, TrackSegment):
                if el.has_occ_bit:
                    if el.wiu_id is None or el.occ_bit_offset is None:
                        issues.append(("WARN", f"Track '{el.id}' has_occ_bit=True but wiu_id or occ_bit_offset is unset (optional)."))
                    else:
                        wiu_bit_owners.setdefault((int(el.wiu_id), int(el.occ_bit_offset)), []).append(f"TK_OCC:{el.id}")

        for (wiu_id, bit_idx), owners in sorted(wiu_bit_owners.items()):
            if len(owners) > 1:
                all_sigs = all(o.startswith("SIG:") for o in owners)
                positions = [o.split("(")[-1].rstrip(")") for o in owners] if all_sigs else []
                if not all_sigs or len(set(positions)) != len(positions):
                    issues.append((
                        "ERROR",
                        f"Duplicate WIU Bit Controller: WIU {wiu_id} bit {bit_idx} is claimed by multiple entities: {', '.join(owners)}",
                    ))

        transition_controllers: Dict[Tuple[str, str, str], List[str]] = {}
        directly_guarded: Set[str] = set()

        for sig in signals:
            if sig.protects_element:
                directly_guarded.add(sig.protects_element)
            if sig.rear_element:
                directly_guarded.add(sig.rear_element)
            t_key = (sig.rear_element, sig.protects_element, sig.position.lower())
            transition_controllers.setdefault(t_key, []).append(sig.id)

        for (rear_id, prot_id, pos), sig_ids in transition_controllers.items():
            if rear_id and prot_id and len(sig_ids) > 1:
                issues.append((
                    "ERROR",
                    f"Duplicate Controlling Signals: {sig_ids} both control transition {rear_id} -> {prot_id} (position='{pos}').",
                ))

        for eid, el in tracks_and_turnouts.items():
            if isinstance(el, Turnout):
                if not el.guarded_by_signals and eid not in directly_guarded:
                    issues.append(("ERROR", f"Turnout '{eid}' has no controlling/guarding signal."))
            elif isinstance(el, TrackSegment):
                if eid not in directly_guarded:
                    adj_ids = [n for nbrs in el.neighbors.values() for n in nbrs]
                    if not any(aid in directly_guarded for aid in adj_ids):
                        issues.append(("ERROR", f"Track '{eid}' has no controlling signal on itself or its immediate neighbors."))

        adj_graph: Dict[str, Set[str]] = {eid: set() for eid in tracks_and_turnouts}
        for eid, el in tracks_and_turnouts.items():
            if isinstance(el, TrackSegment):
                for nbr_list in el.neighbors.values():
                    for nid in nbr_list:
                        if nid in adj_graph:
                            adj_graph[eid].add(nid)
                            adj_graph[nid].add(eid)
            elif isinstance(el, Turnout):
                for nid in (el.common_neighbor, el.normal_neighbor, el.reverse_neighbor):
                    if nid in adj_graph:
                        adj_graph[eid].add(nid)
                        adj_graph[nid].add(eid)

        # Include TrackJump line-break connectors in reachability graph
        jumps = [el for el in elements.values() if isinstance(el, TrackJump)]
        for j_a in jumps:
            if not j_a.connected_element or j_a.connected_element not in adj_graph:
                continue
            partner = elements.get(j_a.paired_jump_id) if j_a.paired_jump_id else None
            if not isinstance(partner, TrackJump):
                for j_b in jumps:
                    if j_b.id != j_a.id and (j_b.letter or "").strip().upper() == (j_a.letter or "").strip().upper():
                        partner = j_b
                        break
            if isinstance(partner, TrackJump) and partner.connected_element in adj_graph:
                adj_graph[j_a.connected_element].add(partner.connected_element)
                adj_graph[partner.connected_element].add(j_a.connected_element)

        start_node = next(iter(tracks_and_turnouts.keys()))
        visited: Set[str] = set()
        queue = [start_node]
        while queue:
            curr = queue.pop(0)
            if curr in visited:
                continue
            visited.add(curr)
            for nbr in adj_graph.get(curr, set()):
                if nbr not in visited:
                    queue.append(nbr)

        unreachable = sorted(set(tracks_and_turnouts.keys()) - visited)
        if unreachable:
            issues.append((
                "ERROR",
                f"Unreachable Tracks/Turnouts (disconnected from main network): {', '.join(unreachable)}",
            ))

        for eid in tracks_and_turnouts:
            if not adj_graph[eid]:
                issues.append(("ERROR", f"Element '{eid}' has zero connected track/turnout neighbors."))

        return issues


# =====================================================================
# 3. IN-PLACE PROPERTY EDITOR PANEL & BUILT-IN INTERACTIVE GPS PICKER

class OSMTileMapManager:
    def __init__(self, cache_dir: str = MAP_CACHE_DIR):
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.surface_cache: Dict[Tuple[int, int, int], pygame.Surface] = {}
        self.pending: set = set()
        self.lock = threading.Lock()
        self.osm_overlay_mgr: "OSMOverpassOverlayManager" = OSMOverpassOverlayManager(
            cache_dir=os.path.join(self.cache_dir, "osm_vectors")
        )

    @staticmethod
    def latlon_to_world_px(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
        lat_rad = math.radians(max(-85.0511, min(85.0511, lat)))
        n = 2.0 ** zoom
        x = (lon + 180.0) / 360.0 * n * 256.0
        y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * 256.0
        return x, y

    @staticmethod
    def world_px_to_latlon(px: float, py: float, zoom: int) -> Tuple[float, float]:
        n = 2.0 ** zoom
        lon = (px / (n * 256.0)) * 360.0 - 180.0
        val = max(-50.0, min(50.0, math.pi * (1.0 - 2.0 * py / (n * 256.0))))
        lat_rad = math.atan(math.sinh(val))
        lat = math.degrees(lat_rad)
        return max(-85.0511, min(85.0511, lat)), max(-180.0, min(180.0, lon))

    def _tile_filepath(self, z: int, x: int, y: int, layer: str = "sat") -> str:
        ext = "jpg" if layer == "sat" else "png"
        return os.path.join(self.cache_dir, f"{layer}_{z}_{x}_{y}.{ext}")

    def _fetch_worker(self, z: int, x: int, y: int, layer: str = "sat"):
        path = self._tile_filepath(z, x, y, layer)
        if not os.path.exists(path):
            if layer == "sat":
                url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
            else:
                url = f"https://tile.openstreetmap.org/{z}/{x}/{y}.png"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": f"ApexBOSCreator/{CREATOR_VERSION} (MIT License)"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    data = resp.read()
                with open(path, "wb") as f:
                    f.write(data)
            except Exception:
                pass
        with self.lock:
            self.pending.discard((layer, z, x, y))

    def get_tile_surface(self, z: int, x: int, y: int, layer: str = "sat") -> Optional[pygame.Surface]:
        key = (layer, z, x, y)
        if key in self.surface_cache:
            return self.surface_cache[key]
        path = self._tile_filepath(z, x, y, layer)
        if os.path.exists(path):
            try:
                surf = pygame.image.load(path).convert()
                self.surface_cache[key] = surf
                return surf
            except Exception:
                pass
        with self.lock:
            if key not in self.pending:
                self.pending.add(key)
                threading.Thread(target=self._fetch_worker, args=(z, x, y, layer), daemon=True).start()
        return None


OSM_CATEGORY_SPECS: Dict[str, Dict[str, Any]] = {
    "signals": {
        "button_label": "Load Signals",
        "title": "Signals",
        "min_zoom": 13,
        "query_body": 'node["railway"="signal"]({s},{w},{n},{e});out qt;',
        "color": (255, 225, 65),
    },
    "turnouts": {
        "button_label": "Load Turnouts",
        "title": "Turnouts",
        "min_zoom": 13,
        "query_body": 'node["railway"="switch"]({s},{w},{n},{e});out qt;',
        "color": (255, 170, 55),
    },
    "crossings": {
        "button_label": "Load Crossings",
        "title": "Crossings",
        "min_zoom": 12,
        "query_body": '(node["railway"="level_crossing"]({s},{w},{n},{e});node["railway"="crossing"]({s},{w},{n},{e});node["railway"="railway_crossing"]({s},{w},{n},{e}););out qt;',
        "color": (255, 95, 95),
    },
    "tracks": {
        "button_label": "Load Tracks",
        "title": "Tracks",
        "min_zoom": 12,
        "query_body": '(way["railway"="rail"]({s},{w},{n},{e});way["railway"="light_rail"]({s},{w},{n},{e});way["railway"="subway"]({s},{w},{n},{e});way["railway"="tram"]({s},{w},{n},{e});way["railway"="narrow_gauge"]({s},{w},{n},{e}););out geom;',
        "color": (65, 225, 235),
    },
}

OSM_USEFUL_TAG_KEYS = (
    "railway",
    "ref",
    "name",
    "operator",
    "owner",
    "usage",
    "service",
    "tracks",
    "railway:track_ref",
    "railway:signal:direction",
    "railway:signal:main",
    "railway:signal:position",
    "railway:switch",
    "railway:turnout_side",
    "railway:local_operated",
    "crossing:barrier",
    "crossing:bell",
    "crossing:light",
)


class OSMOverpassOverlayManager:
    """
    On-demand OpenStreetMap Overpass API fetcher & spatial-tile cache for
    railway signals, turnouts (switches), crossings, and tracks.
    """

    CELL_DEG: float = 0.02
    CACHE_TTL_SEC: float = 30.0 * 86400.0
    MAX_CELLS_PER_FETCH: int = 49
    ENDPOINTS: Tuple[str, ...] = (
        "https://overpass.openstreetmap.fr/api/interpreter",
        "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
        "https://overpass-api.de/api/interpreter",
    )

    def __init__(self, cache_dir: str):
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.lock = threading.Lock()
        self._http_lock = threading.Lock()
        self._endpoint_order: List[str] = list(self.ENDPOINTS)
        self.objects: Dict[str, Dict[int, dict]] = {k: {} for k in OSM_CATEGORY_SPECS}
        self.loaded_cells: Dict[str, Set[Tuple[int, int]]] = {k: set() for k in OSM_CATEGORY_SPECS}
        self.pending: Set[str] = set()
        self.status_message: str = "OSM overlays ready (on-demand per current zoom view; Shift+Click refreshes)"
        self.last_error: str = ""

    def _cell_filepath(self, category: str, gx: int, gy: int) -> str:
        return os.path.join(self.cache_dir, f"v2_{category}_{gx}_{gy}.json")

    def _set_status(self, msg: str, err: Optional[str] = None):
        with self.lock:
            self.status_message = msg
            if err is not None:
                self.last_error = err

    @classmethod
    def bbox_to_cells(cls, bounds: Tuple[float, float, float, float]) -> List[Tuple[int, int]]:
        south, west, north, east = bounds
        if south > north:
            south, north = north, south
        if west > east:
            # Split/fallback cleanly if crossing antimeridian
            east = 180.0
        gx0 = int(math.floor(west / cls.CELL_DEG))
        gx1 = int(math.floor(east / cls.CELL_DEG))
        gy0 = int(math.floor(south / cls.CELL_DEG))
        gy1 = int(math.floor(north / cls.CELL_DEG))
        cells: List[Tuple[int, int]] = []
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                cells.append((gx, gy))
        return cells

    @classmethod
    def _cell_bounds(cls, gx: int, gy: int) -> Tuple[float, float, float, float]:
        w = gx * cls.CELL_DEG
        s = gy * cls.CELL_DEG
        return (s, w, s + cls.CELL_DEG, w + cls.CELL_DEG)

    @staticmethod
    def _compact_tags(raw_tags: Any) -> Dict[str, str]:
        if not isinstance(raw_tags, dict):
            return {}
        out: Dict[str, str] = {}
        for k in OSM_USEFUL_TAG_KEYS:
            v = raw_tags.get(k)
            if v is not None and str(v).strip():
                out[k] = str(v).strip()
        return out

    @staticmethod
    def _extract_element(category: str, raw_el: dict) -> Optional[dict]:
        if not isinstance(raw_el, dict):
            return None
        eid = raw_el.get("id")
        if eid is None:
            return None
        try:
            eid_int = int(eid)
        except (ValueError, TypeError):
            return None
        tags = OSMOverpassOverlayManager._compact_tags(raw_el.get("tags"))
        if category == "tracks":
            geom = raw_el.get("geometry")
            if not isinstance(geom, list) or len(geom) < 2:
                return None
            pts: List[List[float]] = []
            min_lat, max_lat = 90.0, -90.0
            min_lon, max_lon = 180.0, -180.0
            for pt in geom:
                if isinstance(pt, dict) and "lat" in pt and "lon" in pt:
                    lat_f = float(pt["lat"])
                    lon_f = float(pt["lon"])
                    pts.append([round(lat_f, 7), round(lon_f, 7)])
                    if lat_f < min_lat: min_lat = lat_f
                    if lat_f > max_lat: max_lat = lat_f
                    if lon_f < min_lon: min_lon = lon_f
                    if lon_f > max_lon: max_lon = lon_f
            if len(pts) < 2:
                return None
            return {
                "id": eid_int,
                "kind": "way",
                "pts": pts,
                "bbox": [round(min_lat, 7), round(min_lon, 7), round(max_lat, 7), round(max_lon, 7)],
                "tags": tags,
            }
        else:
            lat = raw_el.get("lat")
            lon = raw_el.get("lon")
            if lat is None or lon is None:
                c = raw_el.get("center") or {}
                lat, lon = c.get("lat"), c.get("lon")
            if lat is None or lon is None:
                return None
            return {
                "id": eid_int,
                "kind": "node",
                "lat": round(float(lat), 7),
                "lon": round(float(lon), 7),
                "tags": tags,
            }

    def _load_cell_from_disk(self, category: str, gx: int, gy: int) -> bool:
        """Loads a cached spatial cell JSON from disk if present and unexpired. Returns True if loaded."""
        path = self._cell_filepath(category, gx, gy)
        if not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            ts = float(payload.get("ts", 0.0) or 0.0)
            if ts > 0.0 and (time.time() - ts) > self.CACHE_TTL_SEC:
                return False
            items = payload.get("items") or []
            with self.lock:
                cat_map = self.objects[category]
                for item in items:
                    if isinstance(item, dict) and "id" in item:
                        cat_map[int(item["id"])] = item
                self.loaded_cells[category].add((gx, gy))
            return True
        except Exception:
            return False

    def _save_cell_to_disk(self, category: str, gx: int, gy: int, items: List[dict], fetched_ts: float):
        path = self._cell_filepath(category, gx, gy)
        tmp_path = f"{path}.tmp_{threading.get_ident()}"
        payload = {"ts": fetched_ts, "gx": gx, "gy": gy, "items": items}
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def ensure_cached_cells_loaded_in_memory(
        self, bounds: Tuple[float, float, float, float], categories: Optional[List[str]] = None
    ):
        """Lazily loads any already-cached spatial cells intersecting bounds without network I/O."""
        cells = self.bbox_to_cells(bounds)
        if len(cells) > 120:
            return
        cats = categories or list(OSM_CATEGORY_SPECS.keys())
        for cat in cats:
            if cat not in OSM_CATEGORY_SPECS:
                continue
            for gx, gy in cells:
                if (gx, gy) not in self.loaded_cells[cat]:
                    if os.path.isfile(self._cell_filepath(cat, gx, gy)):
                        self._load_cell_from_disk(cat, gx, gy)

    @staticmethod
    def _decode_http_response(resp: Any) -> str:
        raw_bytes = resp.read()
        try:
            hdrs = getattr(resp, "headers", None)
            if hdrs is None and hasattr(resp, "info"):
                hdrs = resp.info()
            ce = str(hdrs.get("Content-Encoding", "") if hdrs else "").lower()
            if "gzip" in ce or raw_bytes[:2] == b"\x1f\x8b":
                raw_bytes = gzip.decompress(raw_bytes)
        except Exception:
            pass
        return raw_bytes.decode("utf-8", errors="replace")

    def _fallback_osm_map_api(
        self, req_category: str, missing_cells: List[Tuple[int, int]], s: float, w: float, n: float, e: float
    ) -> Optional[int]:
        """Fallback to OpenStreetMap official /api/0.6/map.json for small bboxes when Overpass is unavailable."""
        if (e - w) * (n - s) > 0.20 or len(missing_cells) > 12:
            return None
        url = f"https://api.openstreetmap.org/api/0.6/map.json?bbox={w:.5f},{s:.5f},{e:.5f},{n:.5f}"
        self._set_status("Overpass busy — falling back to api.openstreetmap.org map API...", err="")
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"ApexBOSCreator/{CREATOR_VERSION} (MIT License)",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=22.0) as resp:
                self._set_status("Connected to api.openstreetmap.org — reading map data...")
                resp_txt = self._decode_http_response(resp)
            if not resp_txt.lstrip().startswith("{"):
                return None
            self._set_status(f"Parsing api.openstreetmap.org response ({len(resp_txt) // 1024 or 1} KB)...")
            payload = json.loads(resp_txt)
        except Exception:
            return None

        node_coords: Dict[int, Tuple[float, float]] = {}
        cat_items: Dict[str, List[dict]] = {k: [] for k in OSM_CATEGORY_SPECS}
        track_types = {"rail", "light_rail", "subway", "tram", "narrow_gauge"}
        crossing_types = {"level_crossing", "crossing", "railway_crossing"}

        for raw_el in payload.get("elements") or []:
            etype = raw_el.get("type")
            if etype == "node" and "id" in raw_el and "lat" in raw_el and "lon" in raw_el:
                nid = int(raw_el["id"])
                lat_f = float(raw_el["lat"])
                lon_f = float(raw_el["lon"])
                node_coords[nid] = (lat_f, lon_f)
                tags = raw_el.get("tags") or {}
                rw = tags.get("railway")
                if rw == "signal":
                    item = self._extract_element("signals", raw_el)
                    if item:
                        cat_items["signals"].append(item)
                elif rw == "switch":
                    item = self._extract_element("turnouts", raw_el)
                    if item:
                        cat_items["turnouts"].append(item)
                elif rw in crossing_types:
                    item = self._extract_element("crossings", raw_el)
                    if item:
                        cat_items["crossings"].append(item)

        for raw_el in payload.get("elements") or []:
            if raw_el.get("type") != "way":
                continue
            tags = raw_el.get("tags") or {}
            if tags.get("railway") not in track_types:
                continue
            geom = []
            for nid in raw_el.get("nodes") or []:
                pt = node_coords.get(int(nid))
                if pt is not None:
                    geom.append({"lat": pt[0], "lon": pt[1]})
            if len(geom) >= 2:
                way_copy = dict(raw_el)
                way_copy["geometry"] = geom
                item = self._extract_element("tracks", way_copy)
                if item:
                    cat_items["tracks"].append(item)

        now_ts = time.time()
        for cat, items in cat_items.items():
            per_cell: Dict[Tuple[int, int], List[dict]] = {c: [] for c in missing_cells}
            for item in items:
                if cat == "tracks":
                    sb, wb, nb, eb = item["bbox"]
                    for c in self.bbox_to_cells((sb, wb, nb, eb)):
                        if c in per_cell:
                            per_cell[c].append(item)
                else:
                    gx = int(math.floor(item["lon"] / self.CELL_DEG))
                    gy = int(math.floor(item["lat"] / self.CELL_DEG))
                    if (gx, gy) in per_cell:
                        per_cell[(gx, gy)].append(item)
            with self.lock:
                cmap = self.objects[cat]
                for item in items:
                    cmap[item["id"]] = item
                for c in missing_cells:
                    self.loaded_cells[cat].add(c)
            for (gx, gy), cell_list in per_cell.items():
                self._save_cell_to_disk(cat, gx, gy, cell_list, now_ts)

        return len(cat_items.get(req_category, []))

    def _fetch_overpass_worker(self, category: str, missing_cells: List[Tuple[int, int]]):
        spec = OSM_CATEGORY_SPECS[category]
        title_low = spec["title"].lower()
        min_gx = min(c[0] for c in missing_cells)
        max_gx = max(c[0] for c in missing_cells)
        min_gy = min(c[1] for c in missing_cells)
        max_gy = max(c[1] for c in missing_cells)
        s = min_gy * self.CELL_DEG
        w = min_gx * self.CELL_DEG
        n = (max_gy + 1) * self.CELL_DEG
        e = (max_gx + 1) * self.CELL_DEG

        body = spec["query_body"].format(s=f"{s:.5f}", w=f"{w:.5f}", n=f"{n:.5f}", e=f"{e:.5f}")
        ql = f"[out:json][timeout:12];{body}"
        encoded = urllib.parse.urlencode({"data": ql}).encode("utf-8")

        raw_json = None
        used_host = ""
        attempt_errs: List[str] = []
        if self._http_lock.locked():
            self._set_status(f"Waiting for active OSM request to finish before fetching {title_low}...")
        with self._http_lock:
            ep_list = list(self._endpoint_order)
            total_ep = len(ep_list)
            for idx_ep, ep in enumerate(ep_list, 1):
                host = ep.split("/")[2]
                self._set_status(
                    f"[{idx_ep}/{total_ep}] Sending {title_low} request to {host} — waiting for reply...",
                    err="",
                )
                req = urllib.request.Request(
                    ep,
                    data=encoded,
                    headers={
                        "User-Agent": f"ApexBOSCreator/{CREATOR_VERSION} (MIT License)",
                        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        "Accept": "application/json",
                        "Accept-Encoding": "gzip",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=14.0) as resp:
                        self._set_status(f"Connected to {host} — receiving {title_low} response...")
                        resp_txt = self._decode_http_response(resp)
                    if not resp_txt.lstrip().startswith("{"):
                        m_err = re.search(r"Error\s*</strong>\s*:\s*([^<\n]+)", resp_txt, re.IGNORECASE)
                        err_detail = m_err.group(1).strip() if m_err else "non-JSON XML/HTML response"
                        if "Unix_Socket" in err_detail or "no such file" in err_detail.lower():
                            err_detail = "backend offline"
                        attempt_errs.append(f"{host}: {err_detail}")
                        if idx_ep < total_ep:
                            self._set_status(f"{host} ({err_detail}) — trying next mirror...")
                        continue
                    self._set_status(f"Parsing JSON response from {host} ({len(resp_txt) // 1024 or 1} KB)...")
                    raw_json = json.loads(resp_txt)
                    used_host = host
                    if ep in self._endpoint_order and self._endpoint_order[0] != ep:
                        self._endpoint_order.remove(ep)
                        self._endpoint_order.insert(0, ep)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        reason = "HTTP 429 rate limit"
                    elif exc.code in (502, 503, 504):
                        reason = f"HTTP {exc.code} busy/timeout"
                    else:
                        reason = f"HTTP {exc.code}"
                    attempt_errs.append(f"{host}: {reason}")
                    if idx_ep < total_ep:
                        self._set_status(f"{host} returned {reason} — trying next mirror...")
                except Exception as exc:
                    reason = "timeout" if "timed out" in str(exc).lower() else str(exc)
                    attempt_errs.append(f"{host}: {reason}")
                    if idx_ep < total_ep:
                        self._set_status(f"{host} ({reason}) — trying next mirror...")

        if attempt_errs:
            last_err = "Overpass unavailable (" + "; ".join(attempt_errs[:3]) + ") — retry in a few seconds"
        else:
            last_err = ""

        if raw_json is not None:
            now_ts = time.time()
            raw_els = raw_json.get("elements") or []
            self._set_status(
                f"Processing {len(raw_els)} OSM {title_low} element(s) across {len(missing_cells)} tile(s)..."
            )
            per_cell: Dict[Tuple[int, int], List[dict]] = {c: [] for c in missing_cells}
            parsed_items: List[dict] = []
            for raw_el in raw_els:
                item = self._extract_element(category, raw_el)
                if item is None:
                    continue
                parsed_items.append(item)
                if category == "tracks":
                    sb, wb, nb, eb = item["bbox"]
                    for c in self.bbox_to_cells((sb, wb, nb, eb)):
                        if c in per_cell:
                            per_cell[c].append(item)
                else:
                    gx = int(math.floor(item["lon"] / self.CELL_DEG))
                    gy = int(math.floor(item["lat"] / self.CELL_DEG))
                    if (gx, gy) in per_cell:
                        per_cell[(gx, gy)].append(item)

            with self.lock:
                cat_map = self.objects[category]
                for item in parsed_items:
                    cat_map[item["id"]] = item
                for c in missing_cells:
                    self.loaded_cells[category].add(c)
                self.status_message = (
                    f"Saving {len(missing_cells)} OSM {title_low} tile(s) to cache..."
                )
                self.last_error = ""

            for (gx, gy), cell_items in per_cell.items():
                self._save_cell_to_disk(category, gx, gy, cell_items, now_ts)

            self._set_status(
                f"Loaded {len(parsed_items)} OSM {title_low} from {used_host or 'Overpass'} "
                f"across {len(missing_cells)} tile(s) (cached).",
                err="",
            )
        else:
            fb_count = self._fallback_osm_map_api(category, missing_cells, s, w, n, e)
            if fb_count is not None:
                self._set_status(
                    f"Loaded {fb_count} OSM {title_low} (+ all rail layers) via api.openstreetmap.org ({len(missing_cells)} tile(s) cached).",
                    err="",
                )
            else:
                self._set_status(last_err or "Overpass fetch failed", err=last_err or "Overpass fetch failed")

        with self.lock:
            self.pending.discard(category)

    def request_load(
        self,
        category: str,
        bounds: Tuple[float, float, float, float],
        zoom: int,
        force_refresh: bool = False,
    ) -> str:
        """
        Loads cached cells for `bounds` immediately and dispatches an Overpass query
        for any missing cells. Returns a concise status message.
        """
        if category not in OSM_CATEGORY_SPECS:
            return "Unknown OSM layer"
        spec = OSM_CATEGORY_SPECS[category]
        min_z = int(spec["min_zoom"])
        if int(zoom) < min_z:
            msg = f"Zoom in to level >= {min_z} to load OSM {spec['title'].lower()} (currently {zoom})."
            self._set_status(msg, err="")
            return msg

        cells = self.bbox_to_cells(bounds)
        if len(cells) > self.MAX_CELLS_PER_FETCH:
            msg = f"View area too large ({len(cells)} tiles) — zoom in closer to load OSM {spec['title'].lower()}."
            self._set_status(msg, err="")
            return msg

        with self.lock:
            if category in self.pending:
                return f"Already fetching OSM {spec['title'].lower()}..."
            self.status_message = f"Checking cached OSM {spec['title'].lower()} across {len(cells)} tile(s)..."
            self.last_error = ""

        missing: List[Tuple[int, int]] = []
        for gx, gy in cells:
            if force_refresh:
                missing.append((gx, gy))
                continue
            if (gx, gy) in self.loaded_cells[category]:
                continue
            if not self._load_cell_from_disk(category, gx, gy):
                missing.append((gx, gy))

        if not missing:
            cnt = self.count_in_bounds(category, bounds)
            msg = f"OSM {spec['title']}: {cnt} cached in view (Shift+Click refreshes)."
            self._set_status(msg, err="")
            return msg

        with self.lock:
            self.pending.add(category)
            msg = f"Queuing OSM {spec['title'].lower()} request ({len(missing)} uncached tile(s))..."
            self.status_message = msg
            self.last_error = ""

        t = threading.Thread(
            target=self._fetch_overpass_worker,
            args=(category, missing),
            daemon=True,
        )
        t.start()
        return msg

    def count_in_bounds(self, category: str, bounds: Tuple[float, float, float, float]) -> int:
        south, west, north, east = bounds
        with self.lock:
            items = list(self.objects.get(category, {}).values())
        count = 0
        for item in items:
            if category == "tracks":
                sb, wb, nb, eb = item["bbox"]
                if not (eb < west or wb > east or nb < south or sb > north):
                    count += 1
            else:
                if south <= item["lat"] <= north and west <= item["lon"] <= east:
                    count += 1
        return count

    def clear_cache(self):
        with self.lock:
            for cat in OSM_CATEGORY_SPECS:
                self.objects[cat].clear()
                self.loaded_cells[cat].clear()
            self.status_message = "Cleared OSM overlay cache."
            self.last_error = ""
        try:
            for fn in os.listdir(self.cache_dir):
                if fn.endswith(".json"):
                    try:
                        os.remove(os.path.join(self.cache_dir, fn))
                    except Exception:
                        pass
        except Exception:
            pass


class InteractiveGPSMapModal:
    RADIUS_PRESETS: List[float] = [0.1, 0.25, 0.5, 0.75, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 50.0, 75.0, 100.0]

    def __init__(
        self,
        tile_mgr: OSMTileMapManager,
        start_lat: float,
        start_lon: float,
        all_elements: Dict[str, BaseElement],
        on_pick_cb: Optional[Callable[[float, float], None]] = None,
        on_create_element_cb: Optional[Callable[[str, float, float], None]] = None,
        estimate_layout_pos_cb: Optional[Callable[[float, float], Tuple[int, int]]] = None,
        mode: str = "pick",
        zoom: int = 16,
        view_radius_miles: float = 0.5,
        on_radius_change_cb: Optional[Callable[[float], None]] = None,
        osm_overlay_mgr: Optional[OSMOverpassOverlayManager] = None,
    ):
        self.tile_mgr = tile_mgr
        self.osm_overlay_mgr = osm_overlay_mgr or getattr(tile_mgr, "osm_overlay_mgr", None)
        self.center_lat = float(start_lat)
        self.center_lon = float(start_lon)
        self.picked_lat = float(start_lat)
        self.picked_lon = float(start_lon)
        self.all_elements = all_elements
        self.on_pick_cb = on_pick_cb
        self.on_create_element_cb = on_create_element_cb
        self.estimate_layout_pos_cb = estimate_layout_pos_cb
        self.mode = mode
        self.zoom = max(3, min(19, int(zoom)))
        self.view_radius_miles = float(view_radius_miles)
        self.on_radius_change_cb = on_radius_change_cb
        self.layer = "sat"
        self.is_panning = False
        self.pan_has_moved = False
        self.pan_start_mouse = (0, 0)
        self.pan_start_world_px = (0.0, 0.0)
        self.modal_rect = pygame.Rect(0, 0, 0, 0)
        self.map_rect = pygame.Rect(0, 0, 0, 0)
        self.osm_status_rect = pygame.Rect(0, 0, 0, 0)
        self.btn_rects: Dict[str, pygame.Rect] = {}
        self.show_element_selector: bool = False
        self.selector_btn_rects: Dict[str, pygame.Rect] = {}
        self.selector_box_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.osm_show_overlays: bool = True
        self.osm_visible_cats: Dict[str, bool] = {k: True for k in OSM_CATEGORY_SPECS}
        self.hover_pos: Tuple[int, int] = (-1, -1)
        self.hovered_osm_feature: Optional[Tuple[str, dict, float, float, int, int]] = None

    def step_view_radius(self, step: int):
        cur = self.view_radius_miles
        idx = min(range(len(self.RADIUS_PRESETS)), key=lambda i: abs(self.RADIUS_PRESETS[i] - cur))
        new_idx = max(0, min(len(self.RADIUS_PRESETS) - 1, idx + step))
        self.view_radius_miles = self.RADIUS_PRESETS[new_idx]
        if self.on_radius_change_cb:
            self.on_radius_change_cb(self.view_radius_miles)

    def cycle_view_radius(self, step: int = 1):
        cur = self.view_radius_miles
        idx = min(range(len(self.RADIUS_PRESETS)), key=lambda i: abs(self.RADIUS_PRESETS[i] - cur))
        new_idx = (idx + step) % len(self.RADIUS_PRESETS)
        self.view_radius_miles = self.RADIUS_PRESETS[new_idx]
        if self.on_radius_change_cb:
            self.on_radius_change_cb(self.view_radius_miles)

    def zoom_at_point(self, mx: int, my: int, delta_z: int):
        new_z = max(3, min(19, self.zoom + delta_z))
        if new_z == self.zoom:
            return
        if self.map_rect.width > 0 and self.map_rect.collidepoint(mx, my):
            cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            dx = mx - self.map_rect.centerx
            dy = my - self.map_rect.centery
            hover_lat, hover_lon = self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)
            self.zoom = new_z
            new_hx, new_hy = self.tile_mgr.latlon_to_world_px(hover_lat, hover_lon, self.zoom)
            self.center_lat, self.center_lon = self.tile_mgr.world_px_to_latlon(new_hx - dx, new_hy - dy, self.zoom)
        else:
            self.zoom = new_z

    def screen_to_latlon(self, mx: int, my: int) -> Tuple[float, float]:
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        dx = mx - self.map_rect.centerx
        dy = my - self.map_rect.centery
        return self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)

    def get_visible_latlon_bounds(self) -> Tuple[float, float, float, float]:
        """Returns (south, west, north, east) bounding box for the current zoom view."""
        mw_map = self.map_rect.width if self.map_rect.width > 0 else 800
        mh_map = self.map_rect.height if self.map_rect.height > 0 else 500
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        north, west = self.tile_mgr.world_px_to_latlon(cx_px - mw_map / 2.0, cy_px - mh_map / 2.0, self.zoom)
        south, east = self.tile_mgr.world_px_to_latlon(cx_px + mw_map / 2.0, cy_px + mh_map / 2.0, self.zoom)
        if south > north:
            south, north = north, south
        return (south, west, north, east)

    def trigger_osm_load(self, category: str, force_refresh: bool = False) -> str:
        """Triggers on-demand Overpass loading (or cached load) for `category` in the current view."""
        if not self.osm_overlay_mgr:
            return "OSM overlay manager unavailable"
        self.osm_show_overlays = True
        self.osm_visible_cats[category] = True
        bounds = self.get_visible_latlon_bounds()
        return self.osm_overlay_mgr.request_load(category, bounds, self.zoom, force_refresh=force_refresh)

    def _format_osm_feature_summary(self, category: str, item: dict) -> str:
        tags = item.get("tags") or {}
        rw = tags.get("railway") or category.rstrip("s")
        parts = [f"OSM {rw}"]
        if tags.get("ref"):
            parts.append(f"#{tags['ref']}")
        if tags.get("name"):
            parts.append(tags["name"])
        if tags.get("service"):
            parts.append(f"[{tags['service']}]")
        elif tags.get("usage"):
            parts.append(f"[{tags['usage']}]")
        if tags.get("railway:signal:direction"):
            parts.append(f"dir:{tags['railway:signal:direction']}")
        if tags.get("railway:turnout_side"):
            parts.append(f"side:{tags['railway:turnout_side']}")
        if tags.get("operator"):
            parts.append(f"({tags['operator']})")
        return " ".join(parts)

    def _find_nearest_osm_feature(
        self, mx: int, my: int, max_dist_px: float = 12.0
    ) -> Optional[Tuple[str, dict, float, float, int, int]]:
        """Finds the nearest visible OSM feature near screen coordinate (mx, my)."""
        if not self.osm_overlay_mgr or not self.osm_show_overlays:
            return None
        if self.map_rect.width <= 0 or not self.map_rect.collidepoint(mx, my):
            return None
        bounds = self.get_visible_latlon_bounds()
        south, west, north, east = bounds
        mw_map, mh_map = self.map_rect.width, self.map_rect.height
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        rel_mx = mx - self.map_rect.left
        rel_my = my - self.map_rect.top

        best_node: Optional[Tuple[float, str, dict, float, float, int, int]] = None
        for cat in ("turnouts", "signals", "crossings"):
            if not self.osm_visible_cats.get(cat, True):
                continue
            with self.osm_overlay_mgr.lock:
                items = list(self.osm_overlay_mgr.objects.get(cat, {}).values())
            for item in items:
                ilat, ilon = item["lat"], item["lon"]
                if not (south <= ilat <= north and west <= ilon <= east):
                    continue
                wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                px = int(mw_map / 2.0 + (wx - cx_px))
                py = int(mh_map / 2.0 + (wy - cy_px))
                d = math.hypot(px - rel_mx, py - rel_my)
                if d <= max_dist_px and (best_node is None or d < best_node[0]):
                    best_node = (d, cat, item, ilat, ilon, px, py)

        if best_node is not None:
            return best_node[1:]

        if self.osm_visible_cats.get("tracks", True):
            with self.osm_overlay_mgr.lock:
                ways = list(self.osm_overlay_mgr.objects.get("tracks", {}).values())
            best_trk: Optional[Tuple[float, str, dict, float, float, int, int]] = None
            trk_lim = min(10.0, max_dist_px)
            for way in ways:
                sb, wb, nb, eb = way["bbox"]
                if eb < west or wb > east or nb < south or sb > north:
                    continue
                for pt in way["pts"]:
                    ilat, ilon = pt[0], pt[1]
                    wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                    px = int(mw_map / 2.0 + (wx - cx_px))
                    py = int(mh_map / 2.0 + (wy - cy_px))
                    d = math.hypot(px - rel_mx, py - rel_my)
                    if d <= trk_lim and (best_trk is None or d < best_trk[0]):
                        best_trk = (d, "tracks", way, ilat, ilon, px, py)
            if best_trk is not None:
                return best_trk[1:]
        return None

    def get_pick_coords_at_screen(self, mx: int, my: int) -> Tuple[float, float, str]:
        """Returns (lat, lon, snap_description); snaps to hovered OSM node/vertex when within 12px."""
        hit = self._find_nearest_osm_feature(mx, my, max_dist_px=12.0)
        if hit is not None:
            cat, item, hlat, hlon, _, _ = hit
            desc = self._format_osm_feature_summary(cat, item)
            return float(hlat), float(hlon), desc
        lat_v, lon_v = self.screen_to_latlon(mx, my)
        return float(lat_v), float(lon_v), ""

    def _draw_osm_overlays(
        self,
        map_surf: pygame.Surface,
        font_sm: pygame.font.Font,
        cx_px: float,
        cy_px: float,
        bounds: Tuple[float, float, float, float],
    ) -> int:
        if not self.osm_overlay_mgr or not self.osm_show_overlays:
            return 0
        mw_map, mh_map = map_surf.get_size()
        south, west, north, east = bounds
        active_cats = [k for k in OSM_CATEGORY_SPECS if self.osm_visible_cats.get(k, True)]
        self.osm_overlay_mgr.ensure_cached_cells_loaded_in_memory(bounds, categories=active_cats)

        drawn_count = 0
        # 1. Tracks (ways) drawn first under point symbols
        if self.osm_visible_cats.get("tracks", True):
            with self.osm_overlay_mgr.lock:
                ways = list(self.osm_overlay_mgr.objects.get("tracks", {}).values())
            for way in ways:
                sb, wb, nb, eb = way["bbox"]
                if eb < west or wb > east or nb < south or sb > north:
                    continue
                screen_pts: List[Tuple[int, int]] = []
                for pt in way["pts"]:
                    wx, wy = self.tile_mgr.latlon_to_world_px(pt[0], pt[1], self.zoom)
                    px = int(mw_map / 2.0 + (wx - cx_px))
                    py = int(mh_map / 2.0 + (wy - cy_px))
                    screen_pts.append((px, py))
                if len(screen_pts) >= 2:
                    tags = way.get("tags") or {}
                    is_minor = bool(tags.get("service")) or tags.get("usage") in ("industrial", "military", "tourism")
                    col = (85, 165, 190) if is_minor else (60, 225, 240)
                    lw = 1 if is_minor else 2
                    pygame.draw.lines(map_surf, col, False, screen_pts, lw)
                    drawn_count += 1

        # 2. Point features (Signals, Turnouts, Crossings)
        for cat in ("turnouts", "signals", "crossings"):
            if not self.osm_visible_cats.get(cat, True):
                continue
            with self.osm_overlay_mgr.lock:
                items = list(self.osm_overlay_mgr.objects.get(cat, {}).values())
            for item in items:
                ilat, ilon = item["lat"], item["lon"]
                if not (south <= ilat <= north and west <= ilon <= east):
                    continue
                wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                px = int(mw_map / 2.0 + (wx - cx_px))
                py = int(mh_map / 2.0 + (wy - cy_px))
                if not (-12 <= px < mw_map + 12 and -12 <= py < mh_map + 12):
                    continue
                tags = item.get("tags") or {}
                if cat == "turnouts":
                    r = 6
                    pts = [(px, py - r), (px + r, py), (px, py + r), (px - r, py)]
                    pygame.draw.polygon(map_surf, (15, 18, 24), pts, 3)
                    pygame.draw.polygon(map_surf, (255, 175, 55), pts, 2)
                elif cat == "signals":
                    pygame.draw.circle(map_surf, (15, 18, 24), (px, py), 6, 3)
                    pygame.draw.circle(map_surf, (255, 225, 65), (px, py), 5, 2)
                elif cat == "crossings":
                    rw = tags.get("railway", "")
                    if rw == "railway_crossing":
                        r = 5
                        pts = [(px, py - r), (px + r, py), (px, py + r), (px - r, py)]
                        pygame.draw.polygon(map_surf, (15, 18, 24), pts, 3)
                        pygame.draw.polygon(map_surf, (175, 220, 255), pts, 2)
                    else:
                        r = 5
                        pygame.draw.line(map_surf, (15, 18, 24), (px - r, py - r), (px + r, py + r), 4)
                        pygame.draw.line(map_surf, (15, 18, 24), (px - r, py + r), (px + r, py - r), 4)
                        pygame.draw.line(map_surf, (255, 95, 95), (px - r, py - r), (px + r, py + r), 2)
                        pygame.draw.line(map_surf, (255, 95, 95), (px - r, py + r), (px + r, py - r), 2)
                drawn_count += 1

        # Highlight hovered feature + render ODbL attribution if anything is visible
        if self.hovered_osm_feature is not None:
            _, _, _, _, hpx, hpy = self.hovered_osm_feature
            pygame.draw.circle(map_surf, (255, 255, 255), (hpx, hpy), 9, 2)

        if drawn_count > 0:
            attr_s = font_sm.render("OSM Overlay (c) OpenStreetMap contributors (ODbL)", True, (210, 225, 240))
            aw, ah = attr_s.get_width() + 8, attr_s.get_height() + 4
            abox = pygame.Surface((aw, ah), pygame.SRCALPHA)
            abox.fill((12, 16, 24, 185))
            abox.blit(attr_s, (4, 2))
            map_surf.blit(abox, (mw_map - aw - 6, mh_map - ah - 6))

        return drawn_count

    def draw(self, screen: pygame.Surface, font_sm: pygame.font.Font, font_md: pygame.font.Font, font_sm_bold: Optional[pygame.font.Font] = None):
        if font_sm_bold is None:
            font_sm_bold = font_md

        sw, sh = screen.get_size()
        if self.mode == "create":
            mw = max(720, min(sw - 40, 1600))
            mh = max(520, min(sh - 50, 1000))
        else:
            mw = min(sw - 80, 860)
            mh = min(sh - 90, 620)
        mx = (sw - mw) // 2
        my = (sh - mh) // 2
        self.modal_rect = pygame.Rect(mx, my, mw, mh)
        self.map_rect = pygame.Rect(mx + 14, my + 42, mw - 28, mh - 148)

        panel = pygame.Surface((mw, mh), pygame.SRCALPHA)
        panel.fill((16, 22, 32, 248))
        pygame.draw.rect(panel, COLOR_SELECT_RING, (0, 0, mw, mh), 2, border_radius=8)
        screen.blit(panel, (mx, my))

        mode_lbl = "SATELLITE" if self.layer == "sat" else "STREET MAP"
        rad_val = getattr(self, "view_radius_miles", 0.5)
        rad_disp = f"{int(rad_val)}mi" if float(rad_val).is_integer() else f"{rad_val:g}mi"
        if self.mode == "create":
            title = f"BIG MAP — DEFINE ELEMENT FROM GPS [{mode_lbl} | Zoom:{self.zoom} | 1xRad:{rad_disp}] — Pick Spot | Drag: Pan | Wheel: Zoom | Rad-/+: Adjust 1x Radius"
        else:
            title = f"GPS SELECTOR [{mode_lbl} | Zoom:{self.zoom}] — Left-Drag: Pan | Wheel: Zoom | Right-Click: Set GPS"
        screen.blit(font_md.render(title, True, COLOR_EDIT_ACCENT), (mx + 16, my + 12))

        map_surf = pygame.Surface((self.map_rect.width, self.map_rect.height))
        map_surf.fill((26, 34, 46))
        z = self.zoom
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, z)
        mw_map, mh_map = self.map_rect.width, self.map_rect.height

        min_tx = int(math.floor((cx_px - mw_map / 2.0) / 256.0))
        max_tx = int(math.floor((cx_px + mw_map / 2.0) / 256.0))
        min_ty = int(math.floor((cy_px - mh_map / 2.0) / 256.0))
        max_ty = int(math.floor((cy_px + mh_map / 2.0) / 256.0))
        n_tiles = 2 ** z

        for tx in range(min_tx, max_tx + 1):
            for ty in range(min_ty, max_ty + 1):
                wrapped_tx = tx % n_tiles
                if ty < 0 or ty >= n_tiles:
                    continue
                tile_s = self.tile_mgr.get_tile_surface(z, wrapped_tx, ty, layer=self.layer)
                dx = int(mw_map / 2.0 + (tx * 256.0 - cx_px))
                dy = int(mh_map / 2.0 + (ty * 256.0 - cy_px))
                if tile_s:
                    map_surf.blit(tile_s, (dx, dy))
                else:
                    pygame.draw.rect(map_surf, (38, 48, 64), (dx, dy, 256, 256), 1)

        cur_mpos = pygame.mouse.get_pos()
        if self.hover_pos[0] >= 0 and self.hover_pos[1] >= 0:
            cur_mpos = self.hover_pos
        vis_bounds = self.get_visible_latlon_bounds()
        if not self.show_element_selector:
            self.hovered_osm_feature = self._find_nearest_osm_feature(cur_mpos[0], cur_mpos[1], max_dist_px=12.0)
        else:
            self.hovered_osm_feature = None
        osm_drawn_cnt = self._draw_osm_overlays(map_surf, font_sm, cx_px, cy_px, vis_bounds)

        type_colors = {
            "track": (50, 230, 110),
            "turnout": (255, 175, 45),
            "signal": (255, 220, 50),
            "crossing": (255, 80, 80),
            "base": (195, 130, 255),
            "station": (60, 205, 255),
            "bridge": (140, 200, 255),
            "diamond": (255, 190, 140),
            "label": (230, 240, 255),
            "track_jump": (255, 130, 190),
            "ptc_datetime": (100, 245, 200),
        }

        for el in self.all_elements.values():
            if getattr(el, "gps", None) and len(el.gps) == 2:
                ex_px, ey_px = self.tile_mgr.latlon_to_world_px(el.gps[0], el.gps[1], z)
                px = int(mw_map / 2.0 + (ex_px - cx_px))
                py = int(mh_map / 2.0 + (ey_px - cy_px))
                if 0 <= px < mw_map and 0 <= py < mh_map:
                    dot_c = type_colors.get(getattr(el, "elem_type", "track"), (160, 180, 205))
                    pygame.draw.circle(map_surf, (20, 24, 30), (px, py), 6)
                    pygame.draw.circle(map_surf, dot_c, (px, py), 4)

                    tag_str = str(getattr(el, "label", None) or el.id)
                    lbl_s = font_sm.render(tag_str, True, (240, 248, 255))
                    lw, lh = lbl_s.get_width() + 6, lbl_s.get_height() + 2
                    tag_bg = pygame.Surface((lw, lh), pygame.SRCALPHA)
                    tag_bg.fill((15, 20, 28, 200))
                    pygame.draw.rect(tag_bg, (80, 100, 125, 210), (0, 0, lw, lh), 1, border_radius=2)
                    tag_bg.blit(lbl_s, (3, 1))
                    map_surf.blit(tag_bg, (px + 7, py - lh // 2))

        pk_x, pk_y = self.tile_mgr.latlon_to_world_px(self.picked_lat, self.picked_lon, z)
        ppx = int(mw_map / 2.0 + (pk_x - cx_px))
        ppy = int(mh_map / 2.0 + (pk_y - cy_px))
        if 0 <= ppx < mw_map and 0 <= ppy < mh_map:
            pygame.draw.circle(map_surf, (10, 10, 15, 160), (ppx + 2, ppy + 2), 5)
            pygame.draw.line(map_surf, (20, 20, 25), (ppx, ppy), (ppx, ppy - 16), 3)
            pygame.draw.circle(map_surf, (255, 255, 255), (ppx, ppy - 16), 10)
            pygame.draw.circle(map_surf, (0, 235, 255), (ppx, ppy - 16), 7)
            pygame.draw.circle(map_surf, (255, 45, 45), (ppx, ppy - 16), 4)
            pygame.draw.circle(map_surf, (255, 220, 0), (ppx, ppy), 3)

            pin_lbl = "NEW ELEMENT LOCATION" if self.mode == "create" else "SELECTED GPS"
            pin_s = font_sm.render(pin_lbl, True, (0, 240, 255))
            pw, ph = pin_s.get_width() + 8, pin_s.get_height() + 4
            pbox = pygame.Surface((pw, ph), pygame.SRCALPHA)
            pbox.fill((16, 24, 36, 225))
            pygame.draw.rect(pbox, (0, 220, 255), (0, 0, pw, ph), 1, border_radius=3)
            pbox.blit(pin_s, (4, 2))
            map_surf.blit(pbox, (ppx - pw // 2, ppy - 22 - ph))

        if self.hovered_osm_feature is not None and not self.show_element_selector:
            hcat, hitem, hlat, hlon, hpx, hpy = self.hovered_osm_feature
            htxt = f"{self._format_osm_feature_summary(hcat, hitem)}  ({hlat:.6f}, {hlon:.6f}) [Click to snap]"
            hs = font_sm.render(htxt, True, (240, 250, 255))
            hw, hh = hs.get_width() + 10, hs.get_height() + 6
            hx = max(6, min(mw_map - hw - 6, hpx + 12))
            hy = max(6, min(mh_map - hh - 6, hpy - hh - 8))
            hbox = pygame.Surface((hw, hh), pygame.SRCALPHA)
            hbox.fill((14, 20, 30, 235))
            pygame.draw.rect(hbox, OSM_CATEGORY_SPECS[hcat]["color"], (0, 0, hw, hh), 1, border_radius=3)
            hbox.blit(hs, (5, 3))
            map_surf.blit(hbox, (hx, hy))

        pygame.draw.rect(map_surf, COLOR_HUD_BORDER, (0, 0, mw_map, mh_map), 2)
        screen.blit(map_surf, self.map_rect.topleft)

        self.btn_rects.clear()

        # Full-width OSM Status / Error Strip directly at the bottom of the map frame
        status_y = self.map_rect.bottom + 4
        self.osm_status_rect = pygame.Rect(self.map_rect.x, status_y, self.map_rect.width, 22)
        osm_status_txt = "OSM Overpass overlays ready (on-demand per current zoom view; Shift+Click refreshes)"
        osm_status_col = (155, 195, 225)
        has_err = False
        if self.osm_overlay_mgr:
            with self.osm_overlay_mgr.lock:
                osm_status_txt = self.osm_overlay_mgr.status_message
                has_err = bool(self.osm_overlay_mgr.last_error)
                has_pend = bool(self.osm_overlay_mgr.pending)
            if has_err:
                osm_status_col = (255, 145, 115)
            elif has_pend:
                osm_status_col = (120, 225, 255)
        status_bg_col = (42, 22, 24) if has_err else (18, 26, 38)
        status_border_col = (185, 85, 75) if has_err else COLOR_HUD_BORDER
        pygame.draw.rect(screen, status_bg_col, self.osm_status_rect, border_radius=3)
        pygame.draw.rect(screen, status_border_col, self.osm_status_rect, 1, border_radius=3)
        osm_max_w = max(80, self.osm_status_rect.width - 14)
        if font_sm.size(osm_status_txt)[0] > osm_max_w:
            while len(osm_status_txt) > 16 and font_sm.size(osm_status_txt + "...")[0] > osm_max_w:
                osm_status_txt = osm_status_txt[:-1]
            osm_status_txt = osm_status_txt.rstrip() + "..."
        st_surf = font_sm.render(osm_status_txt, True, osm_status_col)
        screen.blit(st_surf, (self.osm_status_rect.x + 7, status_y + (22 - st_surf.get_height()) // 2))

        # OSM Overpass On-Demand Overlay Buttons Row (unobstructed beneath status bar)
        oy = status_y + 26
        osm_btns = []
        for cat_key in ("signals", "turnouts", "crossings", "tracks"):
            spec = OSM_CATEGORY_SPECS[cat_key]
            base_lbl = spec["button_label"]
            if self.osm_overlay_mgr:
                with self.osm_overlay_mgr.lock:
                    is_pend = cat_key in self.osm_overlay_mgr.pending
                cnt = self.osm_overlay_mgr.count_in_bounds(cat_key, vis_bounds)
                lbl = f"{base_lbl} ..." if is_pend else (f"{base_lbl} ({cnt})" if cnt > 0 else base_lbl)
                bcol = (40, 95, 125) if is_pend else ((45, 90, 75) if cnt > 0 else (50, 68, 95))
            else:
                lbl = base_lbl
                bcol = (50, 68, 95)
            tw, _ = font_sm.size(lbl)
            osm_btns.append((f"osm_load_{cat_key}", lbl, max(82, tw + 16), bcol))
        vis_lbl = f"OSM: ON ({osm_drawn_cnt})" if self.osm_show_overlays else "OSM: OFF"
        vis_tw, _ = font_sm.size(vis_lbl)
        vis_col = (45, 105, 85) if self.osm_show_overlays else (75, 55, 65)
        osm_btns.append(("osm_toggle_vis", vis_lbl, max(78, vis_tw + 16), vis_col))

        bx_cur = self.map_rect.x
        for bkey, btxt, bw, bcol in osm_btns:
            r = pygame.Rect(bx_cur, oy, bw, 26)
            self.btn_rects[bkey] = r
            pygame.draw.rect(screen, bcol, r, border_radius=4)
            pygame.draw.rect(screen, COLOR_HUD_BORDER, r, 1, border_radius=4)
            ts = font_sm.render(btxt, True, (255, 255, 255))
            screen.blit(ts, (bx_cur + (bw - ts.get_width()) // 2, oy + (26 - ts.get_height()) // 2))
            bx_cur += bw + 8

        fy = oy + 32
        if self.mode == "create":
            rad_val = getattr(self, "view_radius_miles", 0.5)
            rad_disp = f"{int(rad_val)}mi" if float(rad_val).is_integer() else f"{rad_val:g}mi"
            est_info = ""
            if self.estimate_layout_pos_cb:
                elx, ely = self.estimate_layout_pos_cb(self.picked_lat, self.picked_lon)
                est_info = f"   ➔   Estimated Grid: ({elx}, {ely}) [@1x: {rad_disp}]"
            coord_txt = f"Picked GPS: {self.picked_lat:.6f}, {self.picked_lon:.6f}{est_info}"
            btn_specs = [
                ("toggle_layer", "Map: Street" if self.layer == "sat" else "Map: Satellite", (85, 65, 135)),
                ("center_layout", "Center Layout", (65, 80, 110)),
                ("zoom_in", "Zoom +", (45, 85, 135)),
                ("zoom_out", "Zoom -", (45, 85, 135)),
                ("radius_dec", "Rad -", (55, 75, 110)),
                ("radius_val", f"1x Rad: {rad_disp}", (40, 60, 90)),
                ("radius_inc", "Rad +", (55, 75, 110)),
                ("define_element", "+ Define Element Here (Enter)", (30, 145, 75)),
                ("cancel", "Close (Esc)", (135, 45, 45)),
            ]
        else:
            coord_txt = f"Selected GPS: {self.picked_lat:.6f}, {self.picked_lon:.6f}   (Right-click on map to pick & set)"
            btn_specs = [
                ("toggle_layer", "Map: Street" if self.layer == "sat" else "Map: Satellite", (85, 65, 135)),
                ("zoom_in", "Zoom +", (45, 85, 135)),
                ("zoom_out", "Zoom -", (45, 85, 135)),
                ("apply", "Use GPS (Enter)", (35, 130, 65)),
                ("cancel", "Close (Esc)", (135, 45, 45)),
            ]

        # Calculate dynamic button widths with generous padding so text fits cleanly inside frames
        btn_layout = []
        for bkey, btxt, bcol in btn_specs:
            tw, th = font_sm.size(btxt)
            pad = 16 if bkey in ("radius_dec", "radius_inc") else 24
            min_w = 56 if bkey in ("radius_dec", "radius_inc") else 74
            bw = max(min_w, tw + pad)
            btn_layout.append((bkey, btxt, bw, bcol))

        btn_gap = 8
        cur_rx = mx + mw - 16
        btns = []
        for bkey, btxt, bw, bcol in reversed(btn_layout):
            bx = cur_rx - bw
            btns.append((bkey, btxt, bx, bw, bcol))
            cur_rx = bx - btn_gap
        btns.reverse()

        # Render left-side coordinates text without colliding into buttons
        left_avail_w = max(100, (btns[0][2] - (mx + 16) - 10)) if btns else (mw - 32)
        coord_surf = font_sm.render(coord_txt, True, COLOR_OK_GREEN)
        if coord_surf.get_width() > left_avail_w:
            coord_surf = font_sm.render(f"GPS: {self.picked_lat:.6f}, {self.picked_lon:.6f}", True, COLOR_OK_GREEN)
        screen.blit(coord_surf, (mx + 16, fy + 6))

        for bkey, btxt, bx, bw, bcol in btns:
            r = pygame.Rect(bx, fy, bw, 28)
            self.btn_rects[bkey] = r
            pygame.draw.rect(screen, bcol, r, border_radius=4)
            pygame.draw.rect(screen, COLOR_HUD_BORDER, r, 1, border_radius=4)
            ts = font_sm.render(btxt, True, (255, 255, 255))
            screen.blit(ts, (bx + (bw - ts.get_width()) // 2, fy + (28 - ts.get_height()) // 2))

        if self.show_element_selector and self.mode == "create":
            dim = pygame.Surface((mw, mh), pygame.SRCALPHA)
            dim.fill((5, 10, 18, 185))
            screen.blit(dim, (mx, my))

            box_w, box_h = 630, 456
            box_x = mx + (mw - box_w) // 2
            box_y = my + (mh - box_h) // 2
            self.selector_box_rect = pygame.Rect(box_x, box_y, box_w, box_h)

            sbox = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
            sbox.fill((18, 26, 38, 250))
            pygame.draw.rect(sbox, COLOR_SELECT_RING, (0, 0, box_w, box_h), 2, border_radius=8)
            screen.blit(sbox, (box_x, box_y))

            t1 = font_md.render("SELECT ELEMENT TYPE TO DEFINE ON LAYOUT", True, COLOR_EDIT_ACCENT)
            screen.blit(t1, (box_x + (box_w - t1.get_width()) // 2, box_y + 16))

            elx, ely = (0, 0)
            if self.estimate_layout_pos_cb:
                elx, ely = self.estimate_layout_pos_cb(self.picked_lat, self.picked_lon)
            sub = f"Location GPS: ({self.picked_lat:.6f}, {self.picked_lon:.6f})   |   Estimated Grid: ({elx}, {ely})"
            t2 = font_sm.render(sub, True, COLOR_OK_GREEN)
            screen.blit(t2, (box_x + (box_w - t2.get_width()) // 2, box_y + 42))

            elem_choices = [
                ("track", "1. Track Segment", "T", (40, 100, 60)),
                ("turnout", "2. Turnout / Switch", "W", (110, 75, 30)),
                ("signal", "3. Signal Head", "S", (110, 95, 25)),
                ("crossing", "4. Grade Crossing", "X", (110, 45, 45)),
                ("base", "5. Base Station / WIU", "B", (75, 45, 110)),
                ("station", "6. Station / Platform", "ST", (35, 85, 110)),
                ("bridge", "7. Railroad Bridge", "BR", (45, 80, 110)),
                ("diamond", "8. Track Diamond", "D", (100, 70, 50)),
                ("label", "9. Landmark / Label", "L", (70, 80, 95)),
                ("track_jump", "0. Track Jump Break", "J", (95, 45, 80)),
                ("ptc_datetime", "D. PTC Clock Display", "DT", (35, 95, 85)),
                ("chat", "C. Chat Broadcast", "CH", (40, 95, 115)),
                ("cancel_selector", "Esc. Back to Map", "◄", (85, 35, 35)),
            ]

            self.selector_btn_rects.clear()
            btn_w = 188
            btn_h = 56
            start_x = box_x + 18
            start_y = box_y + 70
            col_gap = 14
            row_gap = 10

            m_pos = pygame.mouse.get_pos()
            for i, (ekey, elbl, eicon, ecol) in enumerate(elem_choices):
                col = i % 3
                row = i // 3
                bx = start_x + col * (btn_w + col_gap)
                by = start_y + row * (btn_h + row_gap)
                brect = pygame.Rect(bx, by, btn_w, btn_h)
                self.selector_btn_rects[ekey] = brect

                is_hov = brect.collidepoint(m_pos)
                draw_col = tuple(min(255, c + 35) for c in ecol) if is_hov else ecol
                border_c = COLOR_SELECT_RING if is_hov else COLOR_HUD_BORDER

                pygame.draw.rect(screen, draw_col, brect, border_radius=6)
                pygame.draw.rect(screen, border_c, brect, 2 if is_hov else 1, border_radius=6)

                ic_surf = font_md.render(eicon, True, (255, 255, 255))
                screen.blit(ic_surf, (bx + 10, by + 8))

                lbl_surf = font_sm_bold.render(elbl, True, (255, 255, 255))
                screen.blit(lbl_surf, (bx + 10, by + 30))
# =====================================================================

class InPlaceElementEditor:
    def __init__(
        self,
        element: BaseElement,
        screen_pos: Tuple[int, int],
        all_elements: Dict[str, BaseElement],
        wiu_cache: WIUAddressCache,
        get_last_gps_cb: Callable[[], Tuple[float, float]],
        set_last_gps_cb: Callable[[Tuple[float, float]], None],
        default_radius: float = 20.0,
        is_newly_created: bool = False,
        get_ref_gps_cb: Optional[Callable[[], Optional[Tuple[float, float]]]] = None,
        on_applied_cb: Optional[Callable[[BaseElement], None]] = None,
        ctc_prepopulated: bool = False,
        initial_panel_pos: Optional[Tuple[int, int]] = None,
        smart_pos_cb: Optional[Callable[[int, int, int, int], Tuple[int, int]]] = None,
        get_reusable_last_gps_cb: Optional[Callable[[], Optional[Tuple[float, float]]]] = None,
    ):
        self.element = element
        self.orig_id = element.id
        self.orig_x = element.x
        self.orig_y = element.y
        self._orig_x_str = str(element.x).strip()
        self._orig_y_str = str(element.y).strip()
        self.screen_pos = screen_pos
        self.all_elements = all_elements
        self.wiu_cache = wiu_cache
        self.get_last_gps_cb = get_last_gps_cb
        self.set_last_gps_cb = set_last_gps_cb
        self.default_radius = default_radius
        self.is_newly_created = is_newly_created
        self.get_ref_gps_cb = get_ref_gps_cb
        self.on_applied_cb = on_applied_cb
        self.smart_pos_cb = smart_pos_cb
        self.get_reusable_last_gps_cb = get_reusable_last_gps_cb

        self.fields: List[Dict[str, Any]] = []
        self.active_field_idx: int = 0
        self._explicit_pick_field_idx: Optional[int] = None
        self.select_all_active: bool = True
        self.text_editor = TextEditController()
        self.validation_error: str = ""
        self.field_rects: List[pygame.Rect] = []
        self.btn_rects: Dict[str, pygame.Rect] = {}
        self.suggestion_rects: List[Tuple[pygame.Rect, str]] = []
        self._ctc_user_modified: bool = False
        self._ctc_auto_populated: bool = bool(ctc_prepopulated)

        self.is_dragging = False
        self.drag_moved = False
        self.drag_start_pos = (0, 0)
        self.drag_offset = (0, 0)
        if initial_panel_pos is not None:
            self.px: Optional[int] = int(initial_panel_pos[0])
            self.py: Optional[int] = int(initial_panel_pos[1])
        else:
            self.px = None
            self.py = None
        self.panel_w = 0
        self.panel_h = 0
        self.panel_rect = pygame.Rect(0, 0, 0, 0)

        self._build_fields_from_element()

    def _get_editor_ref_gps(self) -> Optional[Tuple[float, float]]:
        for fd in self.fields:
            if fd.get("key") == "gps" and fd.get("val", "").strip():
                g = _parse_wiu_gps(fd["val"])
                if g is not None:
                    return g
                break
        el_g = _parse_wiu_gps(getattr(self.element, "gps", None))
        if el_g is not None:
            return el_g
        if self.get_ref_gps_cb:
            try:
                cb_g = _parse_wiu_gps(self.get_ref_gps_cb())
                if cb_g is not None:
                    return cb_g
            except Exception:
                pass
        return None

    def _refresh_wiu_choices(self):
        ref_gps = self._get_editor_ref_gps()
        wiu_choices = self.wiu_cache.get_suggestion_list(self.all_elements, ref_gps=ref_gps)
        is_dt = isinstance(self.element, PTCDateTime) or self.element.elem_type in ("ptc_datetime", "date_time", "datetime")
        for fd in self.fields:
            if fd.get("key") == "wiu_id":
                fd["choices"] = ([""] + wiu_choices) if is_dt else list(wiu_choices)
            elif fd.get("key") == "radio_id":
                fd["choices"] = list(wiu_choices)

    def _sync_ctc_for_wiu(self, force_auto_fill: bool = False):
        wiu_fd = next((f for f in self.fields if f.get("key") == "wiu_id"), None)
        ctc_fd = next((f for f in self.fields if f.get("key") == "ctc_id"), None)
        if not wiu_fd or not ctc_fd:
            return
        wiu_val = wiu_fd.get("val", "").strip()
        ctc_list = self.wiu_cache.get_ctc_addresses(wiu_val, self.all_elements) if wiu_val else []
        ctc_fd["choices"] = list(ctc_list)
        if ctc_list:
            ctc_fd["tooltip"] = f"Suggested CTC address(es) for WIU {wiu_val}: {', '.join(ctc_list)}"
        else:
            ctc_fd["tooltip"] = 'CTC ID(s): substring, comma-separated list, or r"regex" matched against packet _ctc_id_.'

        if self.is_newly_created and not self._ctc_user_modified:
            if ctc_list and (force_auto_fill or not ctc_fd.get("val", "").strip() or self._ctc_auto_populated):
                ctc_fd["val"] = ctc_list[0]
                self._ctc_auto_populated = True
            elif not ctc_list and self._ctc_auto_populated:
                ctc_fd["val"] = ""
                self._ctc_auto_populated = False

    def _sync_bit_offsets_for_wiu(self):
        """Phase 3: Prioritizes discovered sig/switch/occ bit offsets in Creator dropdowns for the selected WIU."""
        wiu_fd = next((f for f in self.fields if f.get("key") == "wiu_id"), None)
        wiu_val = wiu_fd.get("val", "").strip() if wiu_fd else ""
        default_tips = {
            "sig_bit_offset": "Starting bit index (0-31) for the 5-bit aspect payload.",
            "cmd_bit_offset": "Bit index (0-31) in payload for the 2-bit switch alignment (ATCS: 01=Normal, 10=Reverse, 00=Out of corr., 11=Invalid).",
            "occ_bit_offset": "Bit index (0-31) in the WIU payload for occupancy.",
        }
        kind_map = {
            "sig_bit_offset": "sig",
            "cmd_bit_offset": "sw",
            "occ_bit_offset": "occ",
        }
        for fd in self.fields:
            fkey = fd.get("key")
            if fkey not in kind_map:
                continue
            if wiu_val and hasattr(self.wiu_cache, "get_bit_offset_suggestions"):
                choices, hint = self.wiu_cache.get_bit_offset_suggestions(wiu_val, kind_map[fkey])
                fd["choices"] = choices
                fd["tooltip"] = hint if hint else default_tips[fkey]
            else:
                fd["choices"] = [str(i) for i in range(32)]
                fd["tooltip"] = default_tips[fkey]

    def on_field_changed(self, field_key: str):
        if field_key == "wiu_id":
            self._sync_ctc_for_wiu()
            self._sync_bit_offsets_for_wiu()
        elif field_key == "ctc_id":
            self._ctc_user_modified = True
            self._ctc_auto_populated = False
        elif field_key == "gps":
            self._refresh_wiu_choices()

    def _track_turnout_ids(self) -> List[str]:
        return sorted(
            eid for eid, el in self.all_elements.items()
            if eid != self.element.id and isinstance(el, (TrackSegment, Turnout))
        )

    def _signal_ids(self) -> List[str]:
        return sorted(
            eid for eid, el in self.all_elements.items()
            if isinstance(el, Signal)
        )

    def _build_fields_from_element(self):
        el = self.element
        ref_gps = self.get_ref_gps_cb() if self.get_ref_gps_cb else None
        if getattr(el, "gps", None):
            ref_gps = _parse_wiu_gps(el.gps) or ref_gps
        wiu_choices = self.wiu_cache.get_suggestion_list(self.all_elements, ref_gps=ref_gps)
        trk_choices = self._track_turnout_ids()
        sig_choices = self._signal_ids()

        gps_str = f"{el.gps[0]:.6f}, {el.gps[1]:.6f}" if el.gps else ""
        mp_str = str(el.mile_marker) if el.mile_marker is not None else ""

        self.fields = [
            {"key": "id", "label": "Element ID *", "val": el.id, "req": True, "choices": [], "tooltip": "Unique identifier for this element (e.g., T1, W1)."},
            {"key": "label", "label": "Display Name", "val": el.label, "req": False, "choices": [], "tooltip": "Optional display name. Use <fn+N> or <fn-N> to adjust font size (e.g. <fn+3>Main Yard)."},
            {"key": "label_pos", "label": "Label Pos (Wheel)", "val": el.label_pos, "req": True, "choices": LABEL_POSITIONS, "tooltip": "Render location for this element's text tag."},
            {"key": "x", "label": "Logical X *", "val": str(el.x), "req": True, "choices": [], "tooltip": "Logical X coordinate on the grid."},
            {"key": "y", "label": "Logical Y *", "val": str(el.y), "req": True, "choices": [], "tooltip": "Logical Y coordinate on the grid."},
        ]

        if isinstance(el, TrackSegment):
            nbr_parts = []
            for d, nlist in el.neighbors.items():
                for nid in nlist:
                    nbr_parts.append(f"{d}:{nid}")
            rr_choices = []
            try:
                rr_path = os.path.join("config", "rrdata.json")
                if os.path.exists(rr_path):
                    with open(rr_path, "r", encoding="utf-8") as rf:
                        rr_map = json.load(rf)
                    if isinstance(rr_map, dict):
                        rr_choices = sorted(
                            f"{str(v).strip()}:{str(k).strip()}"
                            for k, v in rr_map.items()
                            if str(k).strip().isdigit() and str(v).strip() and str(v).strip().upper() != "DEFAULT"
                        )
            except Exception:
                rr_choices = []
            self.fields.extend([
                {"key": "orientation", "label": "Orientation (45° Wheel)", "val": el.orientation, "req": True, "choices": TRACK_ORIENTATIONS, "tooltip": "Visual alignment of the track (E-W, N-S, NE-SW, NW-SE)."},
                {"key": "length_miles", "label": "Track Length (Miles)*", "val": str(el.length_miles), "req": True, "choices": ["0.25", "0.5", "0.75", "1.0", "1.5", "2.0", "3.0"], "tooltip": "Length of this segment in miles (scales the drawing)."},
                {"key": "neighbors", "label": "Neighbors [LClk]", "val": ", ".join(nbr_parts), "req": False, "choices": trk_choices, "pick_mod": (False, False), "tooltip": "Connected adjacent elements in format DIR:ID (e.g., E:T2, W:W1). Left-click element on layout to pick."},
                {"key": "parallel_track_id", "label": "Parallel [Ctrl+LClk]", "val": el.parallel_track_id or "", "req": False, "choices": [""] + trk_choices, "pick_mod": (True, False), "tooltip": "ID of the adjacent parallel track segment (if any). Ctrl+Left-click track on layout to pick."},
                {"key": "railroads", "label": "Railroads (RRName:ID csv)", "val": getattr(el, "railroads", "") or "", "req": False, "choices": rr_choices, "tooltip": "CSV of RailroadName:ID (e.g., UP:802, BNSF:076). Used for observed-train WIU & CTC discovery."},
                {"key": "subdivisions", "label": "Subdivisions (Name:ID csv)", "val": getattr(el, "subdivisions", "") or "", "req": False, "choices": [], "tooltip": "CSV of SubdivName:ID or RRName:ID (e.g., YUMA:359, UP:359, BNSF:447). Matches 12-digit WIU & EMP CTC (e.g. w.up.359003.01) packets."},
                {"key": "has_occ_bit", "label": "Has HW Occ Bit (Wheel)", "val": str(el.has_occ_bit), "req": True, "choices": ["False", "True"], "tooltip": "True if this track has a dedicated hardware occupancy bit."},
                {"key": "wiu_id", "label": "WIU ID (if HW Occ)", "val": str(el.wiu_id or ""), "req": False, "choices": wiu_choices, "tooltip": "WIU address transmitting this track's hardware occupancy bit."},
                {"key": "occ_bit_offset", "label": "Occ Bit Offset", "val": str(el.occ_bit_offset if el.occ_bit_offset is not None else ""), "req": False, "choices": [str(i) for i in range(32)], "tooltip": "Bit index (0-31) in the WIU payload for occupancy."},
                {"key": "ctc_id", "label": "CTC ID (Optional)", "val": getattr(el, "ctc_id", "") or "", "req": False, "choices": [], "tooltip": 'CTC ID(s): substring, comma-separated list (e.g., up.oak, bnsf.oak), or r"regex" matched against _ctc_id_.'},
                {"key": "ctc_rules", "label": "CTC Rules (Optional)", "val": getattr(el, "ctc_rules", "") or "", "req": False, "choices": [], "tooltip": "CTC bit rules: K=indication, C=command, bare integer (e.g. 11)=both K & C, ; Z21 OR Z22=Out-of-Service (K only). LSB-LT default; supports !, AND, OR, XOR, LSB-RT:."},
            ])

        elif isinstance(el, Turnout):
            self.fields.extend([
                {"key": "wiu_id", "label": "WIU ID (Optional)", "val": str(el.wiu_id or ""), "req": False, "choices": wiu_choices, "tooltip": "Optional WIU address transmitting switch state and occupancy (leave blank if unknown)."},
                {"key": "cmd_bit_offset", "label": "Switch Bits Offset (2b)", "val": str(el.cmd_bit_offset if el.cmd_bit_offset is not None else ""), "req": False, "choices": [str(i) for i in range(32)], "tooltip": "Optional bit index (0-31) in payload for the 2-bit switch alignment (ATCS: 01=Normal, 10=Reverse, 00=Out of corr., 11=Invalid)."},
                {"key": "orientation", "label": "Point Orientation (Wheel)", "val": el.orientation, "req": True, "choices": COMPASS_DIRS, "tooltip": "Direction the points face (where trains approach to diverge)."},
                {"key": "common_neighbor", "label": "Common Leg [LClk]", "val": el.common_neighbor, "req": False, "choices": trk_choices, "pick_mod": (False, False), "tooltip": "Track ID connected to the base/points end of the switch. Left-click element to pick."},
                {"key": "normal_neighbor", "label": "Normal Leg [Ctrl+LClk]", "val": el.normal_neighbor, "req": False, "choices": trk_choices, "pick_mod": (True, False), "tooltip": "Track ID for the straight/default path (State 0). Ctrl+Left-click element to pick."},
                {"key": "normal_dir", "label": "Normal Out Dir (Wheel)", "val": el.normal_dir, "req": True, "choices": COMPASS_DIRS, "tooltip": "Outgoing compass direction when traveling on the Normal leg."},
                {"key": "reverse_neighbor", "label": "Reverse Leg [Shft+LClk]", "val": el.reverse_neighbor, "req": False, "choices": trk_choices, "pick_mod": (False, True), "tooltip": "Track ID for the diverging path (State 1). Shift+Left-click element to pick."},
                {"key": "reverse_dir", "label": "Reverse Out Dir (Wheel)", "val": el.reverse_dir, "req": True, "choices": COMPASS_DIRS, "tooltip": "Outgoing compass direction when traveling on the Reverse leg."},
                {"key": "guarded_by_signals", "label": "Signals [Shft+Ctrl+LClk]", "val": ", ".join(el.guarded_by_signals), "req": False, "choices": sig_choices, "pick_mod": (True, True), "tooltip": "IDs of signals directly protecting this switch. Shift+Ctrl+Left-click signal to pick."},
                {"key": "has_occ_bit", "label": "Has HW Occ Bit (Wheel)", "val": str(el.has_occ_bit), "req": True, "choices": ["False", "True"], "tooltip": "True if this switch has a dedicated hardware occupancy bit."},
                {"key": "occ_bit_offset", "label": "Occ Bit Offset (1b)", "val": str(el.occ_bit_offset if el.occ_bit_offset is not None else ""), "req": False, "choices": [str(i) for i in range(32)], "tooltip": "Bit index (0-31) in the payload for hardware occupancy."},
                {"key": "ctc_id", "label": "CTC ID (Optional)", "val": getattr(el, "ctc_id", "") or "", "req": False, "choices": [], "tooltip": 'CTC ID(s): substring, comma-separated list (e.g., up.oak, bnsf.oak), or r"regex" matched against _ctc_id_.'},
                {"key": "ctc_rules", "label": "CTC Rules (Optional)", "val": getattr(el, "ctc_rules", "") or "", "req": False, "choices": [], "tooltip": "CTC bit rules: K=indication, C=command, bare integer (e.g. 11)=both K & C, ; Z21 OR Z22=Out-of-Service (K only). LSB-LT default; supports !, AND, OR, XOR, LSB-RT:."},
            ])

        elif isinstance(el, Signal):
            self.fields.extend([
                {"key": "wiu_id", "label": "WIU ID (Optional)", "val": str(el.wiu_id or ""), "req": False, "choices": wiu_choices, "tooltip": "Optional WIU address transmitting this signal's 5-bit aspect (leave blank if unknown)."},
                {"key": "sig_bit_offset", "label": "Signal Bits Offset (5b)", "val": str(el.sig_bit_offset if el.sig_bit_offset is not None else ""), "req": False, "choices": [str(i) for i in range(32)], "tooltip": "Optional starting bit index (0-31) for the 5-bit aspect payload (leave blank if unknown)."},
                {"key": "position", "label": "Head Position (Wheel)*", "val": el.position, "req": True, "choices": SIGNAL_POSITIONS, "tooltip": "Physical placement on the mast (top, middle, bottom) for multi-head routing."},
                {"key": "direction", "label": "Gov Direction (Wheel)*", "val": el.direction, "req": True, "choices": COMPASS_DIRS, "tooltip": "Direction of traffic governed by this signal head."},
                {"key": "protects_element", "label": "Protects [LClk]", "val": el.protects_element, "req": False, "choices": trk_choices, "pick_mod": (False, False), "tooltip": "Track or turnout immediately ahead, protected by this signal. Left-click element to pick."},
                {"key": "rear_element", "label": "Rear Track [Ctrl+LClk]", "val": el.rear_element, "req": False, "choices": trk_choices, "pick_mod": (True, False), "tooltip": "Track or turnout immediately behind this signal. Ctrl+Left-click element to pick."},
                {"key": "has_occ_bit", "label": "Has HW Occ Bit (Wheel)", "val": str(el.has_occ_bit), "req": True, "choices": ["False", "True"], "tooltip": "True if the signal mast tracks its own OS occupancy."},
                {"key": "occ_bit_offset", "label": "Occ Bit Offset (1b)", "val": str(el.occ_bit_offset if el.occ_bit_offset is not None else ""), "req": False, "choices": [str(i) for i in range(32)], "tooltip": "Bit index for OS hardware occupancy."},
                {"key": "signal_rules", "label": "Signal Rules / RR Override", "val": getattr(el, "signal_rules", "") or "", "req": False, "choices": ["<DEF>", "<BNSF>", "<UP>", "<NS>", "<CSX>"], "tooltip": "Signal table override e.g. <RRR> or 32:\"t:flashing_green,m:magenta,b:black\"."},
                {"key": "ctc_id", "label": "CTC ID (Optional)", "val": getattr(el, "ctc_id", "") or "", "req": False, "choices": [], "tooltip": 'CTC ID(s): substring, comma-separated list (e.g., up.oak, bnsf.oak), or r"regex" matched against _ctc_id_.'},
                {"key": "ctc_rules", "label": "CTC Rules (Optional)", "val": getattr(el, "ctc_rules", "") or "", "req": False, "choices": [], "tooltip": "CTC bit rules: K=indication, C=command, bare integer (e.g. 11)=both K & C, ; Z21 OR Z22=Out-of-Service (K only). LSB-LT default; supports !, AND, OR, XOR, LSB-RT:."},
            ])

        elif isinstance(el, Crossing):
            ch_val = "" if getattr(el, "dtmf_channel", None) is None else str(el.dtmf_channel)
            hold_val = str(int(round(float(getattr(el, "dtmf_hold_timeout_sec", 90.0) or 90.0))))
            self.fields.extend([
                {"key": "monitored_tracks", "label": "Monitored [LClk]", "val": ", ".join(el.monitored_tracks), "req": False, "choices": trk_choices, "pick_mod": (False, False), "tooltip": "Track IDs that trigger the crossing gates to drop when occupied. Left-click track to pick."},
                {"key": "dtmf_activate_code", "label": "DTMF Activate (Bell)", "val": str(getattr(el, "dtmf_activate_code", "") or ""), "req": False, "choices": [], "tooltip": "160 MHz AAR VHF DTMF code(s) that activate this crossing (e.g. *123 or 1231, 1233)."},
                {"key": "dtmf_deactivate_code", "label": "DTMF Deactivate", "val": str(getattr(el, "dtmf_deactivate_code", "") or ""), "req": False, "choices": [], "tooltip": "Optional DTMF code(s) that clear this crossing early (e.g. #123 or 1232)."},
                {"key": "dtmf_channel", "label": "DTMF AAR Ch (Opt)", "val": ch_val, "req": False, "choices": [], "tooltip": "Optional AAR VHF channel (7-97) to match. Leave blank to accept tones on any Bell channel."},
                {"key": "dtmf_hold_timeout_sec", "label": "DTMF Hold Sec", "val": hold_val, "req": False, "choices": ["60", "90", "120", "180"], "tooltip": "Auto-clear timeout in seconds after a DTMF activate tone if no deactivate code is heard."},
            ])

        elif isinstance(el, BaseRadio):
            rad_val = str(getattr(el, "radio_id", "") if getattr(el, "radio_id", None) is not None else "")
            self.fields.extend([
                {"key": "channel", "label": "Radio Channel (Wheel)*", "val": str(el.channel), "req": True, "choices": [str(i) for i in range(1, 10)], "tooltip": "RF Channel (1-9) this base station operates on."},
                {"key": "radio_id", "label": "Radio ID (Node ID)", "val": rad_val, "req": False, "choices": wiu_choices, "tooltip": "Radio / Node ID (numeric or alphanumeric) for this base station."},
            ])

        elif isinstance(el, TrackJump):
            jump_choices = sorted(
                eid for eid, o in self.all_elements.items()
                if eid != el.id and isinstance(o, TrackJump)
            )
            letter_choices = [chr(ord("A") + i) for i in range(26)]
            self.fields.extend([
                {"key": "letter", "label": "Connector Letter (Wheel)*", "val": str(el.letter or "A").upper(), "req": True, "choices": letter_choices, "tooltip": "Connector letter (e.g. A, B, C) shared between previous line and next line."},
                {"key": "connected_element", "label": "Connected [LClk] *", "val": str(el.connected_element or ""), "req": True, "choices": trk_choices, "pick_mod": (False, False), "tooltip": "Track or Turnout ID attached to this line-break connector. Left-click element to pick."},
                {"key": "direction", "label": "Continue Dir (Wheel)*", "val": str(el.direction or "E").upper(), "req": True, "choices": COMPASS_DIRS, "tooltip": "Compass direction traffic continues when emerging from this connector."},
                {"key": "paired_jump_id", "label": "Paired Jump [Ctrl+LClk]", "val": str(el.paired_jump_id or ""), "req": False, "choices": jump_choices, "pick_mod": (True, False), "tooltip": "Partner TrackJump element ID with the same connector letter. Ctrl+Left-click jump to pick."},
            ])

        elif el.elem_type in SYSTEM_LIST_TYPES:
            max_l = getattr(el, "extra_info", "") or ("12" if el.elem_type in ("chat", "emp_panel") else "10")
            dw, dh = SYSTEM_LIST_DEFAULT_SIZE.get(el.elem_type, (430, 150))
            def_w = getattr(el, "width", 0) or dw
            def_h = getattr(el, "height", 0) or dh
            self.fields.extend([
                {"key": "extra_info", "label": "Max List Rows (Wheel)", "val": str(max_l), "req": True, "choices": ["5", "8", "10", "12", "15", "20"], "tooltip": "Maximum number of rows/entries to display in this list."},
                {"key": "width", "label": "Default Width px (Wheel)*", "val": str(def_w), "req": True, "choices": ["360", "430", "450", "520", "580", "650", "750", "850"], "tooltip": "Default width in pixels for this informational panel in the Viewer."},
                {"key": "height", "label": "Default Height px (Wheel)*", "val": str(def_h), "req": True, "choices": ["120", "150", "180", "195", "240", "300", "360", "420"], "tooltip": "Default height in pixels for this informational panel in the Viewer."},
            ])

        elif isinstance(el, PTCDateTime) or el.elem_type in ("ptc_datetime", "date_time", "datetime"):
            def_w = getattr(el, "width", 0) or 240
            def_h = getattr(el, "height", 0) or 50
            wiu_val = str(el.wiu_id or "")
            self.fields.extend([
                {"key": "wiu_id", "label": "Filter WIU ID (Optional)", "val": wiu_val, "req": False, "choices": [""] + wiu_choices, "tooltip": "Optional WIU/Node ID to filter Date/Time packets from (leave empty for any node)."},
                {"key": "width", "label": "Width px (Wheel)*", "val": str(def_w), "req": True, "choices": ["180", "220", "240", "280", "320"], "tooltip": "Width in pixels for this clock element."},
                {"key": "height", "label": "Height px (Wheel)*", "val": str(def_h), "req": True, "choices": ["36", "46", "50", "60", "72"], "tooltip": "Height in pixels for this clock element."},
            ])

        if el.elem_type not in SYSTEM_LIST_TYPES:
            self.fields.extend([
                {"key": "mile_marker", "label": "Mile Marker (MP)", "val": mp_str, "req": False, "choices": [], "tooltip": "Railroad milepost location (e.g., 12.5)."},
                {"key": "gps", "label": "GPS (lat, lon)", "val": gps_str, "req": False, "choices": [], "tooltip": "Physical geographic coordinates (Latitude, Longitude)."},
            ])

        self._sync_ctc_for_wiu(force_auto_fill=bool(self.is_newly_created and not self._ctc_auto_populated and not (getattr(el, "ctc_id", "") or "").strip()))
        self._sync_bit_offsets_for_wiu()

    def select_field(self, idx: int, mouse_x: Optional[int] = None):
        te = getattr(self, "text_editor", None)
        if te is None:
            te = TextEditController()
            self.text_editor = te
        if idx == self.active_field_idx:
            self.select_all_active = False
            if 0 <= idx < len(self.fields):
                fd = self.fields[idx]
                if mouse_x is not None:
                    box_r = self.field_rects[idx] if idx < len(self.field_rects) else None
                    te.click_in_box(fd["key"], fd["val"], mouse_x, box_rect=box_r)
                else:
                    te.set_select_all(fd["key"], False, fd["val"])
        else:
            self.active_field_idx = idx
            self.select_all_active = True
            if 0 <= idx < len(self.fields):
                fd = self.fields[idx]
                te.activate(fd["key"], fd["val"], select_all=True)
        if 0 <= idx < len(self.fields) and self.fields[idx].get("pick_mod") is not None:
            self._explicit_pick_field_idx = idx
        else:
            self._explicit_pick_field_idx = None

    def current_field(self) -> Dict[str, Any]:
        return self.fields[self.active_field_idx]

    def get_filtered_suggestions(self, fdict: Dict[str, Any]) -> List[str]:
        choices = fdict.get("choices", [])
        if not choices:
            return []
        raw_val = fdict["val"].strip()
        last_tok = raw_val.split(",")[-1].strip()
        if ":" in last_tok:
            last_tok = last_tok.split(":")[-1].strip()
        if not last_tok:
            return choices[:8]
        matches = [c for c in choices if c.lower().startswith(last_tok.lower()) and c != last_tok]
        if not matches:
            matches = [c for c in choices if last_tok.lower() in c.lower() and c != last_tok]
        return matches[:8]

    def cycle_field_by_wheel(self, field_idx: int, direction: int):
        fdict = self.fields[field_idx]
        choices = fdict.get("choices", [])
        if not choices or len(choices) > 24:
            return
        cur_val = fdict["val"].strip()
        try:
            idx = choices.index(cur_val)
            new_idx = (idx + direction) % len(choices)
        except ValueError:
            new_idx = 0 if direction > 0 else len(choices) - 1
        fdict["val"] = choices[new_idx]
        self.select_all_active = False
        self.on_field_changed(fdict["key"])

    def accept_suggestion(self, suggestion: str):
        fdict = self.current_field()
        raw_val = fdict["val"]
        if "," in raw_val:
            parts = [p.strip() for p in raw_val.split(",")[:-1]]
            last_part = raw_val.split(",")[-1].strip()
            if ":" in last_part:
                dir_prefix = last_part.split(":")[0].strip()
                parts.append(f"{dir_prefix}:{suggestion}")
            else:
                parts.append(suggestion)
            fdict["val"] = ", ".join(parts)
        elif ":" in raw_val and fdict["key"] == "neighbors":
            dir_prefix = raw_val.split(":")[0].strip()
            fdict["val"] = f"{dir_prefix}:{suggestion}"
        else:
            fdict["val"] = suggestion
        self.select_all_active = False
        self.on_field_changed(fdict["key"])

    def get_initial_gps(self) -> Tuple[float, float]:
        start_lat, start_lon = self.get_last_gps_cb()
        for fd in self.fields:
            if fd["key"] == "gps" and fd["val"].strip():
                parts = [p.strip() for p in fd["val"].strip("()[] ").split(",")]
                if len(parts) == 2:
                    try:
                        return float(parts[0]), float(parts[1])
                    except ValueError:
                        pass
                break
        if self.element.gps:
            return float(self.element.gps[0]), float(self.element.gps[1])
        return float(start_lat), float(start_lon)

    def apply_picked_gps(self, lat_v: float, lon_v: float):
        if -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0:
            for fd in self.fields:
                if fd["key"] == "gps":
                    fd["val"] = f"{lat_v:.6f}, {lon_v:.6f}"
            self.element.gps = (lat_v, lon_v)
            self.set_last_gps_cb((lat_v, lon_v))
            self._refresh_wiu_choices()
            self.validation_error = f"GPS set & remembered: ({lat_v:.6f}, {lon_v:.6f})"

    def invoke_gps_selector(self):
        base_dirs = [os.getcwd(), os.path.dirname(os.path.abspath(__file__))]
        script_candidates = []
        for d in base_dirs:
            script_candidates.append(os.path.join(d, "gps_selector.py"))
            script_candidates.append(os.path.join(d, "gps_select.py"))
        script_path = next((p for p in script_candidates if os.path.exists(p)), None)
        if not script_path:
            self.validation_error = "Neither gps_selector.py nor gps_select.py found in working directory."
            return

        start_lat, start_lon = self.get_last_gps_cb()
        for fd in self.fields:
            if fd["key"] == "gps" and fd["val"].strip():
                parts = [p.strip() for p in fd["val"].strip("()[] ").split(",")]
                if len(parts) == 2:
                    try:
                        start_lat, start_lon = float(parts[0]), float(parts[1])
                    except ValueError:
                        pass
                break
        else:
            if self.element.gps:
                start_lat, start_lon = self.element.gps[0], self.element.gps[1]

        cmd = [
            sys.executable,
            "-u",
            script_path,
            "--lat", str(start_lat),
            "--lon", str(start_lon),
            "--radius", str(self.default_radius),
        ]

        child_env = os.environ.copy()
        child_env["PYTHONUNBUFFERED"] = "1"
        child_env.pop("SDL_WINDOWID", None)
        child_env.pop("SDL_VIDEO_WINDOW_POS", None)

        pygame.event.pump()
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                env=child_env,
                cwd=os.path.dirname(script_path) or os.getcwd(),
                timeout=300,
            )
            pygame.event.clear()

            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            matches = re.findall(r"([-+]?\d{1,2}\.\d+)\s*[,;\s]\s*([-+]?\d{1,3}\.\d+)", out)
            if matches:
                lat_s, lon_s = matches[-1]
                lat_v, lon_v = float(lat_s), float(lon_s)
                if -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0:
                    for fd in self.fields:
                        if fd["key"] == "gps":
                            fd["val"] = f"{lat_v:.6f}, {lon_v:.6f}"
                    self.element.gps = (lat_v, lon_v)
                    self.set_last_gps_cb((lat_v, lon_v))
                    self._refresh_wiu_choices()
                    self.validation_error = f"GPS set & remembered for next pick: ({lat_v:.5f}, {lon_v:.5f})"
                    return
            rc_info = f" (rc={proc.returncode})" if proc.returncode != 0 else ""
            self.validation_error = f"GPS selector exited without valid coordinates{rc_info}."
        except Exception as exc:
            pygame.event.clear()
            self.validation_error = f"GPS selector error: {exc}"

    def validate_and_apply(self, force_apply: bool = False) -> bool:
        vals = {fd["key"]: fd["val"].strip() for fd in self.fields}

        if not force_apply:
            for fd in self.fields:
                if fd["req"] and not fd["val"].strip():
                    self.validation_error = f"Mandatory field '{fd['label']}' cannot be empty!"
                    return False

        new_id = vals.get("id", "").strip()
        if not new_id:
            self.validation_error = "Element ID cannot be empty."
            return False
        if new_id != self.orig_id and new_id in self.all_elements:
            self.validation_error = f"Element ID '{new_id}' already exists in layout!"
            return False

        el = self.element
        old_parallel_id = getattr(el, "parallel_track_id", None) if isinstance(el, TrackSegment) else None
        old_protects_id = (getattr(el, "protects_element", "") or "").strip() if isinstance(el, Signal) else ""
        old_guarded_signals = list(getattr(el, "guarded_by_signals", []) or ()) if isinstance(el, Turnout) else []
        try:
            x_raw = vals.get("x", str(el.x)).strip()
            y_raw = vals.get("y", str(el.y)).strip()
            if x_raw == getattr(self, "_orig_x_str", None):
                el.x = self.orig_x
            else:
                fx = float(x_raw)
                el.x = int(fx) if fx.is_integer() else round(fx, 4)
            if y_raw == getattr(self, "_orig_y_str", None):
                el.y = self.orig_y
            else:
                fy = float(y_raw)
                el.y = int(fy) if fy.is_integer() else round(fy, 4)
        except ValueError:
            if not force_apply:
                self.validation_error = "Logical X and Y must be numeric."
                return False

        el.label = vals.get("label", "")
        el.label_pos = vals.get("label_pos", "top").lower()

        mp_raw = vals.get("mile_marker", "")
        if mp_raw:
            try:
                el.mile_marker = round(float(mp_raw), 2)
            except ValueError:
                if not force_apply:
                    self.validation_error = "Mile Marker must be a valid decimal number."
                    return False
        else:
            el.mile_marker = None

        gps_raw = vals.get("gps", "").strip("()[] ")
        if gps_raw:
            parts = [p.strip() for p in gps_raw.split(",")]
            if len(parts) == 2:
                try:
                    lat_v, lon_v = float(parts[0]), float(parts[1])
                    el.gps = (lat_v, lon_v)
                    self.set_last_gps_cb((lat_v, lon_v))
                except ValueError:
                    if not force_apply:
                        self.validation_error = "GPS must be formatted as: lat, lon"
                        return False
            elif not force_apply:
                self.validation_error = "GPS must be two comma-separated decimals: lat, lon"
                return False
        else:
            el.gps = None

        if isinstance(el, TrackSegment):
            el.orientation = vals.get("orientation", "E-W")
            if el.orientation not in TRACK_ORIENTATIONS:
                el.orientation = "E-W"
            try:
                el.length_miles = max(0.05, round(float(vals.get("length_miles", "0.5")), 2))
            except ValueError:
                if not force_apply:
                    self.validation_error = "Track Length (Miles) must be a positive number."
                    return False
                el.length_miles = 0.5

            el.parallel_track_id = vals.get("parallel_track_id") or None
            el.has_occ_bit = vals.get("has_occ_bit", "False").lower() == "true"

            wiu_raw = vals.get("wiu_id", "")
            occ_raw = vals.get("occ_bit_offset", "")
            if not force_apply and wiu_raw and not wiu_raw.isdigit():
                self.validation_error = "WIU ID must be numeric (or leave blank if unknown)."
                return False
            if not force_apply and occ_raw and not occ_raw.isdigit():
                self.validation_error = "Occ Bit Offset must be a non-negative integer (or leave blank if unknown)."
                return False

            el.wiu_id = int(wiu_raw) if wiu_raw.isdigit() else None
            el.occ_bit_offset = int(occ_raw) if occ_raw.isdigit() else None

            parsed_nbrs: Dict[str, List[str]] = {}
            for tok in [t.strip() for t in vals.get("neighbors", "").split(",") if t.strip()]:
                if ":" in tok:
                    d_part, id_part = [x.strip() for x in tok.split(":", 1)]
                    d_up = d_part.upper()
                    if d_up in COMPASS_DIRS and id_part:
                        parsed_nbrs.setdefault(d_up, []).append(next((k for k in self.all_elements if k.lower() == id_part.lower()), id_part))
                else:
                    other = self.all_elements.get(tok)
                    if other:
                        cdir = LayoutTopologyAssistant.vector_to_compass(other.x - el.x, other.y - el.y)
                    else:
                        cdir = "E"
                    parsed_nbrs.setdefault(cdir, []).append(next((k for k in self.all_elements if k.lower() == tok.lower()), tok))
            el.neighbors = parsed_nbrs
            rr_raw = vals.get("railroads", "").strip()
            sub_raw = vals.get("subdivisions", "").strip()
            ok_rr, err_rr = validate_rr_id_csv(rr_raw)
            if not ok_rr and not force_apply:
                self.validation_error = f"Railroads: {err_rr}"
                return False
            ok_sub, err_sub = validate_rr_id_csv(sub_raw)
            if not ok_sub and not force_apply:
                self.validation_error = f"Subdivisions: {err_sub}"
                return False
            el.railroads = rr_raw
            el.subdivisions = sub_raw
            el.ctc_id = vals.get("ctc_id", "").strip()
            el.ctc_rules = vals.get("ctc_rules", "").strip()

        elif isinstance(el, Turnout):
            wiu_raw = vals.get("wiu_id", "")
            cmd_raw = vals.get("cmd_bit_offset", "")
            if not force_apply and wiu_raw and not wiu_raw.isdigit():
                self.validation_error = "WIU ID must be numeric (or leave blank if unknown)."
                return False
            if not force_apply and cmd_raw and not cmd_raw.isdigit():
                self.validation_error = "Switch Bits Offset (cmd_bit_offset) must be numeric (or leave blank if unknown)."
                return False

            el.wiu_id = int(wiu_raw) if wiu_raw.isdigit() else None
            el.cmd_bit_offset = int(cmd_raw) if cmd_raw.isdigit() else None
            el.orientation = vals.get("orientation", "E").upper()
            el.common_neighbor = vals.get("common_neighbor", "")
            el.normal_neighbor = vals.get("normal_neighbor", "")
            el.normal_dir = vals.get("normal_dir", "E").upper()
            el.reverse_neighbor = vals.get("reverse_neighbor", "")
            el.reverse_dir = vals.get("reverse_dir", "NE").upper()
            el.guarded_by_signals = [s.strip() for s in vals.get("guarded_by_signals", "").split(",") if s.strip()]
            el.has_occ_bit = vals.get("has_occ_bit", "False").lower() == "true"
            occ_raw = vals.get("occ_bit_offset", "")
            if not force_apply and occ_raw and not occ_raw.isdigit():
                self.validation_error = "Occ Bit Offset must be numeric (or leave blank if unknown)."
                return False
            el.occ_bit_offset = int(occ_raw) if occ_raw.isdigit() else None
            el.ctc_id = vals.get("ctc_id", "").strip()
            el.ctc_rules = vals.get("ctc_rules", "").strip()

        elif isinstance(el, Signal):
            wiu_raw = vals.get("wiu_id", "")
            sig_raw = vals.get("sig_bit_offset", "")
            if not force_apply and wiu_raw and not wiu_raw.isdigit():
                self.validation_error = "WIU ID must be numeric (or leave blank if unknown)."
                return False
            if not force_apply and sig_raw and not sig_raw.isdigit():
                self.validation_error = "Signal Bits Offset (sig_bit_offset) must be numeric (or leave blank if unknown)."
                return False

            el.wiu_id = int(wiu_raw) if wiu_raw.isdigit() else None
            el.sig_bit_offset = int(sig_raw) if sig_raw.isdigit() else None
            el.position = vals.get("position", "top").lower()
            el.direction = vals.get("direction", "E").upper()
            el.protects_element = vals.get("protects_element", "")
            el.rear_element = vals.get("rear_element", "")
            el.has_occ_bit = vals.get("has_occ_bit", "False").lower() == "true"
            occ_raw = vals.get("occ_bit_offset", "")
            if not force_apply and occ_raw and not occ_raw.isdigit():
                self.validation_error = "Occ Bit Offset must be numeric (or leave blank if unknown)."
                return False
            el.occ_bit_offset = int(occ_raw) if occ_raw.isdigit() else None
            el.signal_rules = vals.get("signal_rules", "").strip()
            el.ctc_id = vals.get("ctc_id", "").strip()
            el.ctc_rules = vals.get("ctc_rules", "").strip()

        elif isinstance(el, Crossing):
            tracks = [t.strip() for t in vals.get("monitored_tracks", "").split(",") if t.strip()]
            el.monitored_tracks = tracks
            el.dtmf_activate_code = vals.get("dtmf_activate_code", "").strip()
            el.dtmf_deactivate_code = vals.get("dtmf_deactivate_code", "").strip()
            ch_raw = str(vals.get("dtmf_channel", "") or "").strip()
            if ch_raw:
                if not ch_raw.isdigit() or not (7 <= int(ch_raw) <= 197):
                    self.error_msg = "DTMF AAR Channel must be blank or 7-197."
                    return False
                el.dtmf_channel = int(ch_raw)
            else:
                el.dtmf_channel = None
            hold_raw = str(vals.get("dtmf_hold_timeout_sec", "90") or "90").strip()
            try:
                hold_f = float(hold_raw)
                if hold_f <= 0:
                    raise ValueError("must be > 0")
                el.dtmf_hold_timeout_sec = hold_f
            except ValueError:
                self.error_msg = "DTMF Hold Sec must be a positive number."
                return False

        elif isinstance(el, BaseRadio):
            ch_raw = vals.get("channel", "1")
            el.channel = int(ch_raw) if ch_raw.isdigit() else 1
            rad_raw = str(vals.get("radio_id", "")).strip()
            if not rad_raw:
                el.radio_id = None
            elif rad_raw.isdigit() or (rad_raw.startswith("-") and rad_raw[1:].isdigit()):
                el.radio_id = int(rad_raw)
            else:
                el.radio_id = rad_raw

        elif isinstance(el, TrackJump):
            el.letter = (vals.get("letter", "A").strip().upper() or "A")
            el.connected_element = vals.get("connected_element", "").strip()
            el.direction = (vals.get("direction", "E").strip().upper() or "E")
            if el.direction not in COMPASS_DIRS:
                el.direction = "E"
            el.paired_jump_id = vals.get("paired_jump_id", "").strip()
            if not el.paired_jump_id:
                for other in self.all_elements.values():
                    if isinstance(other, TrackJump) and other.id != el.id and (other.letter or "").strip().upper() == el.letter:
                        el.paired_jump_id = other.id
                        other.paired_jump_id = el.id
                        break

        elif isinstance(el, DisplayElement) and el.elem_type in SYSTEM_LIST_TYPES:
            el.extra_info = vals.get("extra_info", "12" if el.elem_type in ("chat", "emp_panel") else "10")
            w_raw = vals.get("width", "")
            h_raw = vals.get("height", "")
            def_w, def_h = SYSTEM_LIST_DEFAULT_SIZE.get(el.elem_type, (430, 150))
            el.width = max(240, int(w_raw)) if w_raw.isdigit() else def_w
            el.height = max(80, int(h_raw)) if h_raw.isdigit() else def_h

        elif isinstance(el, PTCDateTime) or el.elem_type in ("ptc_datetime", "date_time", "datetime"):
            w_raw = vals.get("width", "")
            h_raw = vals.get("height", "")
            el.width = max(120, int(w_raw)) if w_raw.isdigit() else 240
            el.height = max(30, int(h_raw)) if h_raw.isdigit() else 50
            wiu_raw = vals.get("wiu_id", "")
            el.wiu_id = int(wiu_raw) if (wiu_raw and wiu_raw.isdigit()) else None

        if new_id != self.orig_id:
            self._rename_element_references(self.orig_id, new_id)
            el.id = new_id
            self.orig_id = new_id

        self._sync_reciprocal_links(
            el,
            old_parallel_id=old_parallel_id,
            old_protects_id=old_protects_id,
            old_guarded_signals=old_guarded_signals,
        )

        if el.wiu_id is not None:
            self.wiu_cache.register_wiu(
                el.wiu_id,
                name=getattr(el, "label", ""),
                gps=getattr(el, "gps", None),
                ctc_addresses=getattr(el, "ctc_id", ""),
            )
            if hasattr(self.wiu_cache, "save_cache_async"):
                self.wiu_cache.save_cache_async()
            else:
                self.wiu_cache.save_cache()

        if self.on_applied_cb and self.is_newly_created:
            try:
                self.on_applied_cb(el)
            except Exception:
                pass
        self.validation_error = ""
        return True

    def get_pickable_fields(self) -> List[Tuple[int, Dict[str, Any]]]:
        """Returns all (index, field_dict) pairs that support clicking an element on the layout."""
        return [(idx, fd) for idx, fd in enumerate(self.fields) if fd.get("pick_mod") is not None]

    def find_field_by_pick_mod(self, ctrl: bool, shift: bool) -> Optional[Tuple[int, Dict[str, Any]]]:
        """Finds a pickable field matching a (ctrl, shift) Left-Click modifier combination."""
        target = (bool(ctrl), bool(shift))
        for idx, fd in enumerate(self.fields):
            if fd.get("pick_mod") == target:
                return (idx, fd)
        return None

    def swap_signal_protects_and_rear(self) -> Optional[Tuple[str, str]]:
        """Quickly swaps Protects and Rear Track fields in a Signal settings panel."""
        if not isinstance(self.element, Signal):
            return None
        p_fd = next((f for f in self.fields if f.get("key") == "protects_element"), None)
        r_fd = next((f for f in self.fields if f.get("key") == "rear_element"), None)
        if not p_fd or not r_fd:
            return None
        p_fd["val"], r_fd["val"] = r_fd["val"], p_fd["val"]
        self.select_all_active = False
        return (p_fd["val"], r_fd["val"])

    def _sync_reciprocal_links(
        self,
        el: BaseElement,
        old_parallel_id: Optional[str] = None,
        old_protects_id: str = "",
        old_guarded_signals: Optional[List[str]] = None,
    ):
        """
        Ensures reciprocal topology links on counterpart elements whenever neighbors,
        parallel tracks, turnout legs, or jump connections are specified.
        """
        cur_id = el.id
        if isinstance(el, TrackSegment):
            # 1. Parallel track counterpart symmetry
            new_par = (el.parallel_track_id or "").strip() or None
            if old_parallel_id and old_parallel_id != new_par:
                prev_other = self.all_elements.get(old_parallel_id)
                if isinstance(prev_other, TrackSegment) and prev_other.parallel_track_id == cur_id:
                    prev_other.parallel_track_id = None
            if new_par and new_par != cur_id:
                par_other = self.all_elements.get(new_par)
                if isinstance(par_other, TrackSegment):
                    par_other.parallel_track_id = cur_id

            # 2. Neighbor counterpart symmetry
            for d_key, nlist in list((el.neighbors or {}).items()):
                opp_dir = OPPOSITE_DIR.get(str(d_key).upper(), "")
                for nid in list(nlist or []):
                    if not nid or nid == cur_id:
                        continue
                    nbr = self.all_elements.get(nid)
                    if isinstance(nbr, TrackSegment):
                        rec_dir = opp_dir or LayoutTopologyAssistant.determine_relative_direction(nbr, el)
                        if not isinstance(nbr.neighbors, dict):
                            nbr.neighbors = {}
                        if cur_id not in (nbr.neighbors.get(rec_dir) or []):
                            # Clean stale direction entry for cur_id on nbr if it moved
                            for nd in list(nbr.neighbors.keys()):
                                if nd != rec_dir and cur_id in (nbr.neighbors.get(nd) or []):
                                    nbr.neighbors[nd] = [x for x in nbr.neighbors[nd] if x != cur_id]
                                    if not nbr.neighbors[nd]:
                                        del nbr.neighbors[nd]
                            nbr.neighbors.setdefault(rec_dir, []).append(cur_id)
                    elif isinstance(nbr, Turnout):
                        if cur_id not in (nbr.common_neighbor, nbr.normal_neighbor, nbr.reverse_neighbor):
                            rec_dir = opp_dir or LayoutTopologyAssistant.determine_relative_direction(nbr, el)
                            pt_opp = OPPOSITE_DIR.get((nbr.orientation or "E").upper(), "")
                            if rec_dir == pt_opp:
                                nbr.common_neighbor = cur_id
                            elif rec_dir == (nbr.normal_dir or "").upper():
                                nbr.normal_neighbor = cur_id
                            elif rec_dir == (nbr.reverse_dir or "").upper():
                                nbr.reverse_neighbor = cur_id
                            else:
                                for leg_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                                    if not getattr(nbr, leg_attr, ""):
                                        setattr(nbr, leg_attr, cur_id)
                                        break
                    elif isinstance(nbr, TrackJump):
                        if not nbr.connected_element:
                            nbr.connected_element = cur_id

        elif isinstance(el, Turnout):
            legs = [
                ("common_neighbor", OPPOSITE_DIR.get((el.orientation or "E").upper(), "W")),
                ("normal_neighbor", (el.normal_dir or "E").upper()),
                ("reverse_neighbor", (el.reverse_dir or "NE").upper()),
            ]
            for leg_attr, leg_dir in legs:
                nid = (getattr(el, leg_attr, "") or "").strip()
                if not nid or nid == cur_id:
                    continue
                nbr = self.all_elements.get(nid)
                if isinstance(nbr, TrackSegment):
                    rec_dir = OPPOSITE_DIR.get(leg_dir, "") or LayoutTopologyAssistant.determine_relative_direction(nbr, el)
                    if not isinstance(nbr.neighbors, dict):
                        nbr.neighbors = {}
                    if cur_id not in (nbr.neighbors.get(rec_dir) or []):
                        nbr.neighbors.setdefault(rec_dir, []).append(cur_id)
                elif isinstance(nbr, Turnout):
                    if cur_id not in (nbr.common_neighbor, nbr.normal_neighbor, nbr.reverse_neighbor):
                        rec_dir = OPPOSITE_DIR.get(leg_dir, "") or LayoutTopologyAssistant.determine_relative_direction(nbr, el)
                        pt_opp = OPPOSITE_DIR.get((nbr.orientation or "E").upper(), "")
                        if rec_dir == pt_opp and not nbr.common_neighbor:
                            nbr.common_neighbor = cur_id
                        elif rec_dir == (nbr.normal_dir or "").upper() and not nbr.normal_neighbor:
                            nbr.normal_neighbor = cur_id
                        elif rec_dir == (nbr.reverse_dir or "").upper() and not nbr.reverse_neighbor:
                            nbr.reverse_neighbor = cur_id

            # Reciprocal Signal updates for Turnout guarded_by_signals
            new_guarded = [str(s).strip() for s in (getattr(el, "guarded_by_signals", []) or ()) if str(s).strip()]
            new_guarded_set = set(new_guarded)
            for old_sid in (old_guarded_signals or ()):
                osid = str(old_sid).strip()
                if osid and osid not in new_guarded_set:
                    prev_sig = self.all_elements.get(osid)
                    if isinstance(prev_sig, Signal) and (prev_sig.protects_element or "").strip() == cur_id:
                        prev_sig.protects_element = ""
            for gsid in new_guarded:
                gsig = self.all_elements.get(gsid)
                if isinstance(gsig, Signal):
                    gsig.protects_element = cur_id
                    rear_id = LayoutTopologyAssistant.resolve_turnout_rear_track_for_signal(
                        el, gsig, self.all_elements
                    )
                    if rear_id:
                        gsig.rear_element = rear_id

        elif isinstance(el, Signal):
            new_prot = (getattr(el, "protects_element", "") or "").strip()
            if old_protects_id and old_protects_id != new_prot:
                prev_prot = self.all_elements.get(old_protects_id)
                if isinstance(prev_prot, Turnout) and cur_id in (prev_prot.guarded_by_signals or []):
                    prev_prot.guarded_by_signals = [s for s in prev_prot.guarded_by_signals if s != cur_id]
            if new_prot:
                prot_el = self.all_elements.get(new_prot)
                if isinstance(prot_el, Turnout):
                    if not isinstance(prot_el.guarded_by_signals, list):
                        prot_el.guarded_by_signals = []
                    if cur_id not in prot_el.guarded_by_signals:
                        prot_el.guarded_by_signals.append(cur_id)
                    if not (getattr(el, "rear_element", "") or "").strip():
                        rear_id = LayoutTopologyAssistant.resolve_turnout_rear_track_for_signal(
                            prot_el, el, self.all_elements
                        )
                        if rear_id:
                            el.rear_element = rear_id

        elif isinstance(el, TrackJump):
            if el.connected_element:
                nbr = self.all_elements.get(el.connected_element)
                if isinstance(nbr, TrackSegment):
                    rec_dir = LayoutTopologyAssistant.determine_relative_direction(nbr, el)
                    if not isinstance(nbr.neighbors, dict):
                        nbr.neighbors = {}
                    if cur_id not in (nbr.neighbors.get(rec_dir) or []):
                        nbr.neighbors.setdefault(rec_dir, []).append(cur_id)
            if el.paired_jump_id:
                pj = self.all_elements.get(el.paired_jump_id)
                if isinstance(pj, TrackJump) and pj.id != cur_id and not pj.paired_jump_id:
                    pj.paired_jump_id = cur_id

    def _rename_element_references(self, old_id: str, new_id: str):
        if old_id in self.all_elements:
            obj = self.all_elements.pop(old_id)
            self.all_elements[new_id] = obj
        for other in self.all_elements.values():
            if isinstance(other, TrackSegment):
                for d, nlist in other.neighbors.items():
                    other.neighbors[d] = [new_id if x == old_id else x for x in nlist]
                if other.parallel_track_id == old_id:
                    other.parallel_track_id = new_id
            elif isinstance(other, Turnout):
                if other.common_neighbor == old_id:
                    other.common_neighbor = new_id
                if other.normal_neighbor == old_id:
                    other.normal_neighbor = new_id
                if other.reverse_neighbor == old_id:
                    other.reverse_neighbor = new_id
                other.guarded_by_signals = [new_id if x == old_id else x for x in other.guarded_by_signals]
            elif isinstance(other, Signal):
                if other.protects_element == old_id:
                    other.protects_element = new_id
                if other.rear_element == old_id:
                    other.rear_element = new_id
            elif isinstance(other, Crossing):
                other.monitored_tracks = [new_id if x == old_id else x for x in other.monitored_tracks]
            elif isinstance(other, TrackJump):
                if other.connected_element == old_id:
                    other.connected_element = new_id
                if other.paired_jump_id == old_id:
                    other.paired_jump_id = new_id

    def draw(
        self,
        screen: pygame.Surface,
        font_sm: pygame.font.Font,
        font_md: pygame.font.Font,
        held_pick_field_idx: Optional[int] = None,
    ):
        sw, sh = screen.get_size()
        row_h = 26
        title = f"EDIT {self.element.elem_type.upper()}: {self.element.id}  (Tab/Wheel=Choices, Enter=Apply)"

        max_lbl_w = max((font_sm.size(fd["label"])[0] for fd in self.fields), default=160)
        self.lbl_col_w = max(195, max_lbl_w + 20)

        max_val_w = max((font_sm.size(fd["val"] + "   ")[0] for fd in self.fields), default=240)
        self.box_w = max(250, max_val_w + 24)

        title_w = font_md.size(title)[0] + 28
        err_w = (font_sm.size(self.validation_error)[0] + 28) if self.validation_error else 0

        # Raw Packet Hex String formatting (small and broken up into 16-byte lines)
        raw_hex = getattr(self.element, "_last_raw_hex", "") or getattr(self.element, "last_raw_hex", "") or ""
        hex_lines = format_hex_lines(raw_hex, bytes_per_line=16) if raw_hex else []
        hex_display_lines = hex_lines if hex_lines else ["(No raw packet received for this element yet)"]
        hex_line_h = 16
        hex_inner_h = max(24, len(hex_display_lines) * hex_line_h + 6)
        hex_section_h = 24 + hex_inner_h + 8

        has_gps_field = any(fd.get("key") == "gps" for fd in self.fields)
        if isinstance(self.element, Signal):
            min_panel_w = 576
        elif isinstance(self.element, TrackSegment) or has_gps_field:
            min_panel_w = 540
        else:
            min_panel_w = 510
        self.panel_w = min(sw - 24, max(min_panel_w, self.lbl_col_w + self.box_w + 28, title_w, err_w))
        self.box_w = self.panel_w - self.lbl_col_w - 24
        self.panel_h = 84 + len(self.fields) * row_h + hex_section_h + (28 if self.validation_error else 0)

        if self.px is None or self.py is None:
            if self.smart_pos_cb:
                try:
                    self.px, self.py = self.smart_pos_cb(self.panel_w, self.panel_h, sw, sh)
                except Exception:
                    self.px = min(max(12, self.screen_pos[0] + 30), max(12, sw - self.panel_w - 12))
                    self.py = min(max(56, self.screen_pos[1] + 15), max(56, sh - self.panel_h - 42))
            else:
                self.px = min(max(12, self.screen_pos[0] + 30), max(12, sw - self.panel_w - 12))
                self.py = min(max(56, self.screen_pos[1] + 15), max(56, sh - self.panel_h - 42))

        self.px = min(max(12, self.px), max(12, sw - self.panel_w - 12))
        self.py = min(max(56, self.py), max(56, sh - self.panel_h - 42))

        self.panel_rect = pygame.Rect(self.px, self.py, self.panel_w, self.panel_h)

        surf = pygame.Surface((self.panel_w, self.panel_h), pygame.SRCALPHA)
        surf.fill((18, 24, 34, 190))
        pygame.draw.rect(surf, COLOR_SELECT_RING, (0, 0, self.panel_w, self.panel_h), 2, border_radius=7)
        screen.blit(surf, (self.px, self.py))

        screen.blit(font_md.render(title, True, COLOR_EDIT_ACCENT), (self.px + 12, self.py + 8))

        self.field_rects.clear()
        for idx, fd in enumerate(self.fields):
            fy = self.py + 34 + idx * row_h
            is_pick_held = (held_pick_field_idx is not None and idx == held_pick_field_idx)
            if is_pick_held:
                lbl_col = (255, 225, 85)
            elif fd["req"]:
                lbl_col = COLOR_EDIT_ACCENT
            elif fd.get("pick_mod") is not None:
                lbl_col = (155, 215, 245)
            else:
                lbl_col = COLOR_TEXT_DIM
            screen.blit(font_sm.render(fd["label"], True, lbl_col), (self.px + 12, fy + 4))

            box_rect = pygame.Rect(self.px + self.lbl_col_w, fy, self.box_w, row_h - 3)
            self.field_rects.append(box_rect)
            is_act = (idx == self.active_field_idx)
            bg_c = (52, 48, 28) if is_pick_held else ((36, 48, 68) if is_act else (25, 32, 44))
            bd_c = (255, 215, 65) if is_pick_held else (COLOR_SELECT_RING if is_act else COLOR_HUD_BORDER)
            pygame.draw.rect(screen, bg_c, box_rect, border_radius=4)
            pygame.draw.rect(screen, bd_c, box_rect, 2 if is_pick_held else 1, border_radius=4)

            te_ip = getattr(self, "text_editor", None)
            if te_ip is None:
                te_ip = TextEditController()
                self.text_editor = te_ip
            val_str = fd["val"]
            te_ip.draw_text_in_box(
                screen, box_rect, font_sm, val_str, fd["key"],
                is_active=is_act, text_color=(255, 255, 255),
                sel_bg=COLOR_TEXT_SEL_BG, pad_x=6, text_y=box_rect.y + 4,
                select_all_override=(bool(self.select_all_active) if is_act else False),
            )

        # Draw Last Raw Packet Hex section with [Copy Hex]
        hex_y = self.py + 36 + len(self.fields) * row_h
        screen.blit(font_sm.render("Last Raw Packet Hex:", True, COLOR_EDIT_ACCENT), (self.px + 12, hex_y + 2))
        copy_w = 80
        copy_rect = pygame.Rect(self.px + self.panel_w - copy_w - 12, hex_y - 2, copy_w, 22)
        self.btn_rects["copy_hex"] = copy_rect
        copy_bg = (35, 95, 140) if raw_hex else (42, 48, 60)
        pygame.draw.rect(screen, copy_bg, copy_rect, border_radius=4)
        pygame.draw.rect(screen, COLOR_HUD_BORDER, copy_rect, 1, border_radius=4)
        cp_txt = font_sm.render("Copy Hex", True, (255, 255, 255) if raw_hex else (130, 140, 155))
        screen.blit(cp_txt, (copy_rect.x + (copy_w - cp_txt.get_width()) // 2, copy_rect.y + 3))

        # Inset container for small broken-up hex lines
        box_y = hex_y + 24
        box_w_hex = self.panel_w - 24
        box_rect = pygame.Rect(self.px + 12, box_y, box_w_hex, hex_inner_h)
        pygame.draw.rect(screen, (12, 16, 24), box_rect, border_radius=4)
        pygame.draw.rect(screen, COLOR_HUD_BORDER, box_rect, 1, border_radius=4)

        for l_idx, h_line in enumerate(hex_display_lines):
            line_y = box_y + 3 + l_idx * hex_line_h
            line_col = (110, 245, 175) if raw_hex else COLOR_TEXT_DIM
            screen.blit(font_sm.render(h_line, True, line_col), (box_rect.x + 8, line_y))

        btn_y = box_y + hex_inner_h + 10
        self.btn_rects.clear()
        self.btn_rects["copy_hex"] = copy_rect
        has_gps_field = any(fd.get("key") == "gps" for fd in self.fields)
        has_last_gps = False
        if has_gps_field and self.get_reusable_last_gps_cb:
            try:
                has_last_gps = self.get_reusable_last_gps_cb() is not None
            except Exception:
                has_last_gps = False
        last_gps_col = (46, 118, 138) if has_last_gps else (42, 48, 60)
        last_gps_txt_col = (255, 255, 255) if has_last_gps else (130, 140, 155)
        if isinstance(self.element, TrackSegment):
            btn_specs = [
                ("apply", "Apply(Enter)", 94, (35, 130, 65), (255, 255, 255)),
                ("auto_adj", "Suggest(A)", 82, (45, 90, 150), (255, 255, 255)),
                ("split", "Split(X)", 64, (175, 95, 30), (255, 255, 255)),
                ("gps", "GPS(G)", 60, (120, 75, 165), (255, 255, 255)),
                ("use_last_gps", "Last GPS(L)", 92, last_gps_col, last_gps_txt_col),
                ("cancel", "Cancel(Esc)", 88, (135, 45, 45), (255, 255, 255)),
            ]
            gap_b = 6
        elif isinstance(self.element, Signal):
            btn_specs = [
                ("apply", "Apply(Enter)", 90, (35, 130, 65), (255, 255, 255)),
                ("auto_adj", "Suggest(A)", 78, (45, 90, 150), (255, 255, 255)),
                ("swap_pr", "Swap P<->R", 86, (155, 95, 35), (255, 255, 255)),
                ("gps", "Pick GPS(G)", 86, (120, 75, 165), (255, 255, 255)),
                ("use_last_gps", "Last GPS(L)", 86, last_gps_col, last_gps_txt_col),
                ("cancel", "Cancel(Esc)", 84, (135, 45, 45), (255, 255, 255)),
            ]
            gap_b = 6
        else:
            btn_specs = [
                ("apply", "Apply(Enter)", 96, (35, 130, 65), (255, 255, 255)),
                ("auto_adj", "Suggest(A)", 88, (45, 90, 150), (255, 255, 255)),
            ]
            if has_gps_field:
                btn_specs.append(("gps", "Pick GPS(G)", 92, (120, 75, 165), (255, 255, 255)))
                btn_specs.append(("use_last_gps", "Last GPS(L)", 92, last_gps_col, last_gps_txt_col))
            else:
                btn_specs.append(("gps", "Pick GPS(G)", 105, (120, 75, 165), (255, 255, 255)))
            if getattr(self.element, "elem_type", "") == "special_locos_panel":
                btn_specs.append(("edit_special_locos", "Edit Locos...", 104, (145, 95, 28), (255, 255, 255)))
            btn_specs.append(("cancel", "Cancel(Esc)", 92, (135, 45, 45), (255, 255, 255)))
            gap_b = 8
        cur_bx = self.px + 12
        for bkey, btxt, bw, bcol, tcol in btn_specs:
            r = pygame.Rect(cur_bx, btn_y, bw, 26)
            self.btn_rects[bkey] = r
            pygame.draw.rect(screen, bcol, r, border_radius=4)
            pygame.draw.rect(screen, COLOR_HUD_BORDER, r, 1, border_radius=4)
            ts = font_sm.render(btxt, True, tcol)
            screen.blit(ts, (cur_bx + (bw - ts.get_width()) // 2, btn_y + 6))
            cur_bx += bw + gap_b

        if self.validation_error:
            err_surf = font_sm.render(self.validation_error, True, COLOR_ERROR_RED)
            screen.blit(err_surf, (self.px + 12, btn_y + 30))

        self.suggestion_rects.clear()
        act_fd = self.current_field()
        suggs = self.get_filtered_suggestions(act_fd)
        if suggs and self.active_field_idx < len(self.field_rects):
            anchor_r = self.field_rects[self.active_field_idx]
            max_sug_w = max((font_sm.size(f"[Tab] {s}")[0] + 16 for s in suggs), default=self.box_w)
            drop_w = max(self.box_w, max_sug_w)
            drop_h = len(suggs) * 20 + 4
            drop_x = min(sw - drop_w - 10, anchor_r.x)
            drop_y = min(sh - drop_h - 10, anchor_r.bottom + 2)
            pygame.draw.rect(screen, (28, 38, 54), (drop_x, drop_y, drop_w, drop_h), border_radius=4)
            pygame.draw.rect(screen, COLOR_EDIT_ACCENT, (drop_x, drop_y, drop_w, drop_h), 1, border_radius=4)
            for s_idx, s_val in enumerate(suggs):
                sr = pygame.Rect(drop_x + 2, drop_y + 2 + s_idx * 20, drop_w - 4, 19)
                self.suggestion_rects.append((sr, s_val))
                prefix = "[Tab] " if s_idx == 0 else "      "
                col = COLOR_EDIT_ACCENT if s_idx == 0 else COLOR_TEXT
                screen.blit(font_sm.render(f"{prefix}{s_val}", True, col), (sr.x + 4, sr.y + 2))
        elif (
            act_fd.get("key") == "ctc_id"
            and act_fd.get("choices")
            and self.active_field_idx < len(self.field_rects)
        ):
            alt_choices = act_fd["choices"][:8]
            anchor_r = self.field_rects[self.active_field_idx]
            max_sug_w = max((font_sm.size(f"[Opt] {s}")[0] + 16 for s in alt_choices), default=self.box_w)
            drop_w = max(self.box_w, max_sug_w)
            drop_h = len(alt_choices) * 20 + 4
            drop_x = min(sw - drop_w - 10, anchor_r.x)
            drop_y = min(sh - drop_h - 10, anchor_r.bottom + 2)
            pygame.draw.rect(screen, (28, 38, 54), (drop_x, drop_y, drop_w, drop_h), border_radius=4)
            pygame.draw.rect(screen, COLOR_EDIT_ACCENT, (drop_x, drop_y, drop_w, drop_h), 1, border_radius=4)
            cur_ctc = act_fd.get("val", "").strip().lower()
            for s_idx, s_val in enumerate(alt_choices):
                sr = pygame.Rect(drop_x + 2, drop_y + 2 + s_idx * 20, drop_w - 4, 19)
                self.suggestion_rects.append((sr, s_val))
                is_cur = (s_val.strip().lower() == cur_ctc)
                prefix = "[Sel] " if is_cur else "[Opt] "
                col = COLOR_EDIT_ACCENT if is_cur else COLOR_TEXT
                screen.blit(font_sm.render(f"{prefix}{s_val}", True, col), (sr.x + 4, sr.y + 2))

        # Tooltips overlay
        mx, my = pygame.mouse.get_pos()
        in_sugg = any(sr.collidepoint(mx, my) for sr, _ in self.suggestion_rects)
        if not in_sugg and getattr(self, 'panel_rect', None) and self.panel_rect.collidepoint(mx, my):
            for idx, fd in enumerate(self.fields):
                tt = fd.get("tooltip")
                if tt:
                    row_rect = pygame.Rect(self.px + 12, self.py + 34 + idx * row_h, self.panel_w - 24, row_h)
                    if row_rect.collidepoint(mx, my):
                        tt_surf = font_sm.render(tt, True, (255, 255, 255))
                        tt_bg = pygame.Surface((tt_surf.get_width() + 10, tt_surf.get_height() + 6))
                        tt_bg.fill((30, 40, 55))
                        pygame.draw.rect(tt_bg, COLOR_EDIT_ACCENT, tt_bg.get_rect(), 1)
                        tt_bg.blit(tt_surf, (5, 3))
                        screen.blit(tt_bg, (mx + 12, my + 15))
                        break


def render_fragment_thumbnail(elements: List[Any], size: Tuple[int, int] = (220, 140)) -> pygame.Surface:
    tw, th = size
    surf = pygame.Surface((tw, th))
    surf.fill((14, 18, 26))

    pts: List[Tuple[float, float]] = []
    track_endpoints: Dict[str, Tuple[Tuple[float, float], Tuple[float, float]]] = {}
    elem_dict_map: Dict[str, dict] = {}

    for el in elements:
        d = el if isinstance(el, dict) else el.to_config_dict()
        eid = str(d.get("id", ""))
        elem_dict_map[eid] = d
        etype = d.get("elem_type", "track")
        lx = float(d.get("x", 0))
        ly = float(d.get("y", 0))
        pts.append((lx, ly))
        if etype == "track":
            ep0, ep1 = LayoutTopologyAssistant.get_track_endpoints_logical(d)
            track_endpoints[eid] = (ep0, ep1)
            pts.extend([ep0, ep1])

    if not pts:
        return surf

    min_x = min(p[0] for p in pts)
    max_x = max(p[0] for p in pts)
    min_y = min(p[1] for p in pts)
    max_y = max(p[1] for p in pts)

    if max_x == min_x: max_x += 2; min_x -= 2
    if max_y == min_y: max_y += 2; min_y -= 2

    span_x = max(1.0, max_x - min_x)
    span_y = max(1.0, max_y - min_y)
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0

    scale_x = (tw - 36) / span_x
    scale_y = (th - 36) / span_y
    scale = min(scale_x, scale_y)

    def to_s(lx: float, ly: float) -> Tuple[int, int]:
        return int(tw / 2.0 + (lx - cx) * scale), int(th / 2.0 + (ly - cy) * scale)

    line_w = max(2, min(5, int(scale * 0.35)))

    # Subtle inner border
    pygame.draw.rect(surf, (35, 46, 64), (0, 0, tw, th), 1)

    # 1. Turnout ties/links to neighbors
    for eid, d in elem_dict_map.items():
        if d.get("elem_type") == "turnout":
            t_log = (float(d.get("x", 0)), float(d.get("y", 0)))
            ts = to_s(*t_log)
            for leg_key in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                nid = str(d.get(leg_key, ""))
                if nid and nid in elem_dict_map:
                    nbr = elem_dict_map[nid]
                    target_pt = (float(nbr.get("x", 0)), float(nbr.get("y", 0)))
                    if nid in track_endpoints:
                        p0, p1 = track_endpoints[nid]
                        target_pt = min((p0, p1), key=lambda p: (p[0] - t_log[0])**2 + (p[1] - t_log[1])**2)
                    ns = to_s(*target_pt)
                    pygame.draw.line(surf, COLOR_TURNOUT_TIE, ts, ns, max(1, line_w - 1))

    # 2. Track bars & inter-track links
    drawn_pairs: Set[Tuple[str, str]] = set()
    for eid, (ep0, ep1) in track_endpoints.items():
        s0 = to_s(*ep0)
        s1 = to_s(*ep1)
        pygame.draw.line(surf, COLOR_TRACK_WHITE, s0, s1, line_w)
        d = elem_dict_map[eid]
        nbrs = [str(nid) for nlist in d.get("neighbors", {}).values() for nid in (nlist if isinstance(nlist, list) else [nlist])]
        for nid in nbrs:
            pair = tuple(sorted((eid, nid)))
            if pair in drawn_pairs or nid not in track_endpoints:
                continue
            drawn_pairs.add(pair)
            np0, np1 = track_endpoints[nid]
            best_pair = min(
                ((a, b) for a in (ep0, ep1) for b in (np0, np1)),
                key=lambda ab: (ab[0][0] - ab[1][0])**2 + (ab[0][1] - ab[1][1])**2
            )
            pygame.draw.line(surf, COLOR_TRACK_WHITE, to_s(*best_pair[0]), to_s(*best_pair[1]), line_w)

    # 3. Non-track elements
    for eid, d in elem_dict_map.items():
        etype = d.get("elem_type", "track")
        lx, ly = float(d.get("x", 0)), float(d.get("y", 0))
        sx, sy = to_s(lx, ly)
        if etype == "turnout":
            sz = max(4, min(8, int(scale * 0.35)))
            pts_dia = [(sx, sy - sz), (sx + sz, sy), (sx, sy + sz), (sx - sz, sy)]
            pygame.draw.polygon(surf, (255, 185, 45), pts_dia)
        elif etype == "signal":
            rad = max(3, min(6, int(scale * 0.28)))
            pygame.draw.circle(surf, (40, 230, 95), (sx, sy), rad)
            pygame.draw.circle(surf, (180, 195, 215), (sx, sy), rad + 1, 1)
        elif etype == "crossing":
            csz = max(4, min(8, int(scale * 0.35)))
            pygame.draw.line(surf, COLOR_CROSSING_OPEN, (sx - csz, sy - csz), (sx + csz, sy + csz), 2)
            pygame.draw.line(surf, COLOR_CROSSING_OPEN, (sx - csz, sy + csz), (sx + csz, sy - csz), 2)
        elif etype == "base":
            bsz = max(4, min(8, int(scale * 0.35)))
            bpts = [(sx, sy - bsz), (sx - bsz, sy + bsz), (sx + bsz, sy + bsz)]
            pygame.draw.polygon(surf, (195, 155, 255), bpts, 2)
        elif etype == "track_jump":
            rad = max(4, min(8, int(scale * 0.32)))
            pygame.draw.circle(surf, (255, 215, 50), (sx, sy), rad, 1)

    return surf


def remap_fragment_elements(existing_ids: Set[str], frag_elements: List[dict]) -> Tuple[List[dict], Dict[str, str]]:
    used_ids = set(existing_ids)
    id_remap: Dict[str, str] = {}

    # 1. Allocate unique IDs for fragment elements
    for el in frag_elements:
        orig_id = str(el.get("id", ""))
        if orig_id in used_ids:
            etype = el.get("elem_type", "track")
            m = re.match(r"^([A-Za-z]+)(\d+)$", orig_id)
            if m:
                pref, num_str = m.group(1), m.group(2)
                num = int(num_str) + 1
                cand = f"{pref}{num}"
                while cand in used_ids:
                    num += 1
                    cand = f"{pref}{num}"
                new_id = cand
            else:
                idx = 1
                cand = f"{orig_id}_{idx}"
                while cand in used_ids:
                    idx += 1
                    cand = f"{orig_id}_{idx}"
                new_id = cand
        else:
            new_id = orig_id
        used_ids.add(new_id)
        id_remap[orig_id] = new_id

    # 2. Update relative internal connections within the fragment
    remapped_elements: List[dict] = []
    for el in frag_elements:
        it = copy.deepcopy(el)
        orig_id = str(it.get("id", ""))
        it["id"] = id_remap.get(orig_id, orig_id)
        if it.get("label") == orig_id:
            it["label"] = it["id"]

        # TrackSegment: neighbors & parallel_track_id
        if "neighbors" in it and isinstance(it["neighbors"], dict):
            new_nbrs = {}
            for d, nlist in it["neighbors"].items():
                if isinstance(nlist, list):
                    new_nbrs[d] = [id_remap.get(str(nid), str(nid)) for nid in nlist]
                elif isinstance(nlist, str):
                    new_nbrs[d] = [id_remap.get(str(nlist), str(nlist))]
                else:
                    new_nbrs[d] = nlist
            it["neighbors"] = new_nbrs
        if it.get("parallel_track_id"):
            it["parallel_track_id"] = id_remap.get(str(it["parallel_track_id"]), str(it["parallel_track_id"]))

        # Turnout: legs & guarded signals
        for leg in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
            if it.get(leg):
                it[leg] = id_remap.get(str(it[leg]), str(it[leg]))
        if "guarded_by_signals" in it and isinstance(it["guarded_by_signals"], list):
            it["guarded_by_signals"] = [id_remap.get(str(s), str(s)) for s in it["guarded_by_signals"]]

        # Signal: protected element & rear element
        for sref in ("protects_element", "rear_element"):
            if it.get(sref):
                it[sref] = id_remap.get(str(it[sref]), str(it[sref]))

        # Crossing: monitored tracks
        if "monitored_tracks" in it and isinstance(it["monitored_tracks"], list):
            it["monitored_tracks"] = [id_remap.get(str(t), str(t)) for t in it["monitored_tracks"]]

        # TrackJump: paired jump & connected element
        for jref in ("paired_jump_id", "connected_element"):
            if it.get(jref):
                it[jref] = id_remap.get(str(it[jref]), str(it[jref]))

        remapped_elements.append(it)

    return remapped_elements, id_remap


class FragmentPickerModal:
    """
    Grid modal overlay for visual inspection and loading of layout fragments from 'frags/'.
    Displays a scrollable grid of thumbnails ('sub-nails'), names, and element stats.
    """
    def __init__(
        self,
        frags_dir: str,
        on_load_fragment_cb: Callable[[str], None],
        on_close_cb: Optional[Callable[[], None]] = None,
    ):
        self.frags_dir = frags_dir
        self.on_load_cb = on_load_fragment_cb
        self.on_close_cb = on_close_cb
        self.items: List[Dict[str, Any]] = []
        self.selected_idx: Optional[int] = 0
        self.hover_idx: Optional[int] = None
        self.scroll_y: float = 0.0
        self.max_scroll: float = 0.0
        self.cols: int = 3
        self.modal_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.grid_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.btn_rects: Dict[str, pygame.Rect] = {}
        self.card_rects: List[pygame.Rect] = []
        self._last_click_ts: float = 0.0
        self.refresh()

    def refresh(self):
        os.makedirs(self.frags_dir, exist_ok=True)
        self.items = []

        frag_files: List[Tuple[str, str, str]] = []
        try:
            for root, dirs, files in os.walk(self.frags_dir):
                dirs[:] = sorted([d for d in dirs if not d.startswith(".")], key=lambda s: s.lower())
                rel_dir = os.path.relpath(root, self.frags_dir)
                for f in sorted(files, key=lambda s: s.lower()):
                    if f.lower().endswith(".json"):
                        stem = os.path.splitext(f)[0]
                        full_p = os.path.join(root, f)
                        ppath = os.path.join(root, f"{stem}.png")
                        if rel_dir in (".", ""):
                            disp_name = stem
                        else:
                            rel_posix = rel_dir.replace("\\", "/")
                            disp_name = f"{rel_posix}/{stem}"
                        frag_files.append((disp_name, full_p, ppath))
        except Exception:
            pass
        frag_files.sort(key=lambda item: item[0].lower())

        for name, jpath, ppath in frag_files:

            elements = []
            try:
                with open(jpath, "r", encoding="utf-8") as jf:
                    data = json.load(jf)
                elements = data.get("elements", [])
                elem_count = len(elements)
                type_counts: Dict[str, int] = {}
                for it in elements:
                    t = it.get("elem_type", "track")
                    type_counts[t] = type_counts.get(t, 0) + 1
                summary_parts = [f"{c} {t}" for t, c in type_counts.items()]
                summary = ", ".join(summary_parts[:3])
                if len(summary_parts) > 3:
                    summary += "..."
            except Exception:
                elem_count = 0
                summary = "Error reading fragment"

            thumb_surf = None
            if os.path.exists(ppath):
                try:
                    thumb_surf = pygame.image.load(ppath)
                except Exception:
                    thumb_surf = None

            if thumb_surf is None and elements:
                try:
                    thumb_surf = render_fragment_thumbnail(elements, size=(220, 140))
                    pygame.image.save(thumb_surf, ppath)
                except Exception:
                    pass

            self.items.append({
                "name": name,
                "json_path": jpath,
                "png_path": ppath,
                "thumb_surface": thumb_surf,
                "element_count": elem_count,
                "summary": summary,
            })

        if self.items:
            if self.selected_idx is None or self.selected_idx >= len(self.items):
                self.selected_idx = 0
        else:
            self.selected_idx = None

    def draw(self, screen: pygame.Surface, font_sm, font_md, font_sm_bold):
        sw, sh = screen.get_size()
        mw = min(sw - 40, 880)
        mh = min(sh - 40, 620)
        mx = (sw - mw) // 2
        my = (sh - mh) // 2
        self.modal_rect = pygame.Rect(mx, my, mw, mh)

        overlay = pygame.Surface((sw, sh), pygame.SRCALPHA)
        overlay.fill((4, 8, 14, 195))
        screen.blit(overlay, (0, 0))

        pygame.draw.rect(screen, (16, 22, 32), self.modal_rect, border_radius=8)
        pygame.draw.rect(screen, (52, 75, 110), self.modal_rect, 2, border_radius=8)

        # Header
        hdr_rect = pygame.Rect(mx, my, mw, 48)
        pygame.draw.rect(screen, (24, 32, 46), hdr_rect, border_top_left_radius=8, border_top_right_radius=8)
        pygame.draw.line(screen, (45, 65, 95), (mx, my + 48), (mx + mw, my + 48), 1)

        title_surf = font_md.render("LOAD LAYOUT FRAGMENT", True, (255, 255, 255))
        screen.blit(title_surf, (mx + 16, my + 8))
        sub_surf = font_sm.render(f"Folder: '{self.frags_dir}'  |  Click thumbnail to select, double-click or Enter to load", True, (130, 160, 195))
        screen.blit(sub_surf, (mx + 16, my + 28))

        close_btn_rect = pygame.Rect(mx + mw - 36, my + 10, 26, 26)
        self.btn_rects["close"] = close_btn_rect
        pygame.draw.rect(screen, (70, 30, 35), close_btn_rect, border_radius=4)
        pygame.draw.rect(screen, (140, 60, 65), close_btn_rect, 1, border_radius=4)
        x_surf = font_sm_bold.render("X", True, (255, 210, 210))
        screen.blit(x_surf, (close_btn_rect.centerx - x_surf.get_width() // 2, close_btn_rect.centery - x_surf.get_height() // 2))

        # Footer
        fy = my + mh - 52
        foot_rect = pygame.Rect(mx, fy, mw, 52)
        pygame.draw.rect(screen, (22, 30, 42), foot_rect, border_bottom_left_radius=8, border_bottom_right_radius=8)
        pygame.draw.line(screen, (45, 65, 95), (mx, fy), (mx + mw, fy), 1)

        btn_w_load = 128
        btn_w_ref = 78
        btn_w_canc = 78
        btn_w_browse = 96
        btn_h = 32
        btn_gap = 8
        btn_y = fy + 10

        bx_load = mx + mw - 16 - btn_w_load
        bx_ref = bx_load - btn_gap - btn_w_ref
        bx_canc = bx_ref - btn_gap - btn_w_canc
        bx_browse = bx_canc - btn_gap - btn_w_browse

        self.btn_rects["browse"] = pygame.Rect(bx_browse, btn_y, btn_w_browse, btn_h)
        self.btn_rects["cancel"] = pygame.Rect(bx_canc, btn_y, btn_w_canc, btn_h)
        self.btn_rects["refresh"] = pygame.Rect(bx_ref, btn_y, btn_w_ref, btn_h)
        self.btn_rects["load"] = pygame.Rect(bx_load, btn_y, btn_w_load, btn_h)

        pygame.draw.rect(screen, (36, 82, 128), self.btn_rects["browse"], border_radius=4)
        pygame.draw.rect(screen, COLOR_EDIT_ACCENT, self.btn_rects["browse"], 1, border_radius=4)
        br_ts = font_sm_bold.render("Browse...", True, (240, 248, 255))
        screen.blit(br_ts, (self.btn_rects["browse"].centerx - br_ts.get_width() // 2, self.btn_rects["browse"].centery - br_ts.get_height() // 2))

        pygame.draw.rect(screen, (105, 38, 42), self.btn_rects["cancel"], border_radius=4)
        pygame.draw.rect(screen, COLOR_HUD_BORDER, self.btn_rects["cancel"], 1, border_radius=4)
        canc_ts = font_sm.render("Cancel", True, (255, 230, 230))
        screen.blit(canc_ts, (self.btn_rects["cancel"].centerx - canc_ts.get_width() // 2, self.btn_rects["cancel"].centery - canc_ts.get_height() // 2))

        pygame.draw.rect(screen, (50, 65, 88), self.btn_rects["refresh"], border_radius=4)
        pygame.draw.rect(screen, COLOR_HUD_BORDER, self.btn_rects["refresh"], 1, border_radius=4)
        ref_ts = font_sm.render("Refresh", True, (230, 240, 255))
        screen.blit(ref_ts, (self.btn_rects["refresh"].centerx - ref_ts.get_width() // 2, self.btn_rects["refresh"].centery - ref_ts.get_height() // 2))

        can_load = (self.selected_idx is not None and 0 <= self.selected_idx < len(self.items))
        load_bg = (35, 140, 70) if can_load else (45, 55, 68)
        pygame.draw.rect(screen, load_bg, self.btn_rects["load"], border_radius=4)
        pygame.draw.rect(screen, COLOR_HUD_BORDER, self.btn_rects["load"], 1, border_radius=4)
        load_ts = font_sm_bold.render("Load Fragment", True, (255, 255, 255) if can_load else (120, 130, 145))
        screen.blit(load_ts, (self.btn_rects["load"].centerx - load_ts.get_width() // 2, self.btn_rects["load"].centery - load_ts.get_height() // 2))

        if self.items:
            sel_name = self.items[self.selected_idx]["name"] if can_load else "None"
            f_info = f"{len(self.items)} fragment(s) available  |  Selected: {sel_name}"
        else:
            f_info = "0 fragments found in 'frags/' folder."
        f_surf = font_sm.render(f_info, True, (160, 185, 215))
        screen.blit(f_surf, (mx + 16, fy + 16))

        # Center Grid Area
        grid_top = my + 54
        grid_h = fy - grid_top - 6
        self.grid_rect = pygame.Rect(mx + 16, grid_top, mw - 32, grid_h)

        card_w = 230
        card_h = 168
        gap_x = 16
        gap_y = 16

        cols = max(1, (self.grid_rect.width + gap_x) // (card_w + gap_x))
        self.cols = cols
        total_grid_w = cols * card_w + (cols - 1) * gap_x
        start_x = self.grid_rect.x + (self.grid_rect.width - total_grid_w) // 2

        rows = (len(self.items) + cols - 1) // cols if self.items else 0
        total_content_h = rows * card_h + max(0, rows - 1) * gap_y
        self.max_scroll = max(0.0, float(total_content_h - self.grid_rect.height + 10))
        self.scroll_y = max(0.0, min(self.max_scroll, self.scroll_y))

        screen.set_clip(self.grid_rect)
        self.card_rects = []

        if not self.items:
            empty_title = font_md.render("No Layout Fragments Found in 'frags/'", True, (210, 220, 235))
            empty_sub = font_sm.render("Create small layout fragments by selecting elements and clicking 'SaveFrag' in the toolbar.", True, (130, 145, 165))
            screen.blit(empty_title, (self.grid_rect.centerx - empty_title.get_width() // 2, self.grid_rect.centery - 20))
            screen.blit(empty_sub, (self.grid_rect.centerx - empty_sub.get_width() // 2, self.grid_rect.centery + 8))
        else:
            for idx, it in enumerate(self.items):
                r = idx // cols
                c = idx % cols
                cx = start_x + c * (card_w + gap_x)
                cy = int(self.grid_rect.y + r * (card_h + gap_y) - self.scroll_y)
                crect = pygame.Rect(cx, cy, card_w, card_h)
                self.card_rects.append(crect)

                if crect.bottom >= self.grid_rect.top and crect.top <= self.grid_rect.bottom:
                    is_selected = (idx == self.selected_idx)
                    is_hovered = (idx == self.hover_idx)

                    bg_col = (36, 48, 68) if is_selected else ((30, 40, 56) if is_hovered else (24, 32, 45))
                    pygame.draw.rect(screen, bg_col, crect, border_radius=6)

                    bd_col = (50, 185, 255) if is_selected else ((95, 135, 185) if is_hovered else (45, 58, 80))
                    bd_w = 2 if is_selected else 1
                    pygame.draw.rect(screen, bd_col, crect, bd_w, border_radius=6)

                    pad = 6
                    tw = card_w - pad * 2
                    th = 108
                    t_area = pygame.Rect(cx + pad, cy + pad, tw, th)
                    pygame.draw.rect(screen, (12, 16, 24), t_area, border_radius=4)

                    tsurf = it.get("thumb_surface")
                    if tsurf:
                        if tsurf.get_size() != (tw, th):
                            scaled = pygame.transform.smoothscale(tsurf, (tw, th))
                            screen.blit(scaled, t_area)
                        else:
                            screen.blit(tsurf, t_area)
                    else:
                        ph_txt = font_sm.render("[No Preview]", True, (100, 115, 130))
                        screen.blit(ph_txt, (t_area.centerx - ph_txt.get_width() // 2, t_area.centery - ph_txt.get_height() // 2))
                    pygame.draw.rect(screen, (40, 52, 70), t_area, 1, border_radius=4)

                    name_txt = it["name"]
                    name_col = (255, 255, 255) if is_selected else (225, 235, 250)
                    n_surf = font_sm_bold.render(name_txt, True, name_col)
                    if n_surf.get_width() > card_w - 16:
                        if "/" in name_txt:
                            trimmed = name_txt
                            while len(trimmed) > 8 and font_sm_bold.size("..." + trimmed)[0] > card_w - 16:
                                trimmed = trimmed[1:]
                            name_txt = "..." + trimmed
                        else:
                            while len(name_txt) > 8 and font_sm_bold.size(name_txt + "...")[0] > card_w - 16:
                                name_txt = name_txt[:-1]
                            name_txt = name_txt + "..."
                        n_surf = font_sm_bold.render(name_txt, True, name_col)
                    screen.blit(n_surf, (cx + 8, cy + th + pad + 6))

                    cnt_txt = f"{it['element_count']} element{'s' if it['element_count'] != 1 else ''}"
                    if it.get("summary"):
                        cnt_txt += f" - {it['summary']}"
                    c_surf = font_sm.render(cnt_txt, True, (135, 185, 240) if is_selected else (135, 150, 170))
                    if c_surf.get_width() > card_w - 16:
                        short_cnt = f"{it['element_count']} elements"
                        c_surf = font_sm.render(short_cnt, True, (135, 185, 240) if is_selected else (135, 150, 170))
                    screen.blit(c_surf, (cx + 8, cy + th + pad + 24))

        if self.max_scroll > 0:
            sb_w = 6
            sb_x = self.grid_rect.right - sb_w - 2
            sb_y = self.grid_rect.y + 2
            sb_h = self.grid_rect.height - 4
            pygame.draw.rect(screen, (22, 30, 42), (sb_x, sb_y, sb_w, sb_h), border_radius=3)

            thumb_h = max(24, int(sb_h * (self.grid_rect.height / total_content_h)))
            thumb_y = sb_y + int((self.scroll_y / self.max_scroll) * (sb_h - thumb_h))
            pygame.draw.rect(screen, (85, 115, 160), (sb_x, thumb_y, sb_w, thumb_h), border_radius=3)

        screen.set_clip(None)

    def handle_scroll(self, dy: float):
        self.scroll_y = max(0.0, min(self.max_scroll, self.scroll_y - dy * 45.0))

    def handle_mouse_move(self, pos: Tuple[int, int]):
        mx, my = pos
        self.hover_idx = None
        if self.grid_rect.collidepoint(mx, my):
            for idx, crect in enumerate(self.card_rects):
                if crect.collidepoint(mx, my):
                    self.hover_idx = idx
                    break

    def handle_mouse_down(self, pos: Tuple[int, int], button: int) -> Optional[str]:
        if button != 1:
            return None
        mx, my = pos

        if self.btn_rects.get("close", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
            if self.on_close_cb: self.on_close_cb()
            return None

        if self.btn_rects.get("cancel", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
            if self.on_close_cb: self.on_close_cb()
            return None
        if self.btn_rects.get("browse", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
            if callable(open_native_file_dialog):
                dlg_runner = invoke_file_dialog_with_pump if callable(invoke_file_dialog_with_pump) else (lambda fn, pygame_mod=None, **kw: fn(**kw))
                selected = dlg_runner(
                    open_native_file_dialog,
                    pygame_mod=pygame,
                    mode="open",
                    title="Browse Layout Fragment",
                    initial_dir=self.frags_dir,
                    filetypes=[("Fragment / Layout JSON", "*.json"), ("All Files", "*.*")],
                )
                if selected:
                    return selected
            return None
        if self.btn_rects.get("refresh", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
            self.refresh()
            return None
        if self.btn_rects.get("load", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
            if self.selected_idx is not None and 0 <= self.selected_idx < len(self.items):
                return self.items[self.selected_idx]["json_path"]
            return None

        if self.grid_rect.collidepoint(mx, my):
            for idx, crect in enumerate(self.card_rects):
                if crect.collidepoint(mx, my):
                    now = time.time()
                    if self.selected_idx == idx and (now - self._last_click_ts) < 0.35:
                        return self.items[idx]["json_path"]
                    self._last_click_ts = now
                    self.selected_idx = idx
                    return None

        if not self.modal_rect.collidepoint(mx, my):
            if self.on_close_cb: self.on_close_cb()

        return None

    def handle_key_down(self, event: pygame.event.Event) -> Optional[str]:
        if event.key == pygame.K_ESCAPE:
            if self.on_close_cb: self.on_close_cb()
            return None
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.selected_idx is not None and 0 <= self.selected_idx < len(self.items):
                return self.items[self.selected_idx]["json_path"]
        elif event.key in (pygame.K_UP, pygame.K_DOWN, pygame.K_LEFT, pygame.K_RIGHT):
            if not self.items:
                return None
            cur = self.selected_idx if self.selected_idx is not None else 0
            if event.key == pygame.K_LEFT:
                cur = max(0, cur - 1)
            elif event.key == pygame.K_RIGHT:
                cur = min(len(self.items) - 1, cur + 1)
            elif event.key == pygame.K_UP:
                cur = max(0, cur - max(1, self.cols))
            elif event.key == pygame.K_DOWN:
                cur = min(len(self.items) - 1, cur + max(1, self.cols))
            self.selected_idx = cur
            if self.card_rects and self.selected_idx < len(self.card_rects):
                crect = self.card_rects[self.selected_idx]
                if crect.top < self.grid_rect.top:
                    self.scroll_y = max(0.0, self.scroll_y - (self.grid_rect.top - crect.top + 8))
                elif crect.bottom > self.grid_rect.bottom:
                    self.scroll_y = min(self.max_scroll, self.scroll_y + (crect.bottom - self.grid_rect.bottom + 8))
        return None


class BancCoverageMapModal:
    """
    Modal overlay for Banc Cloud remote layout management and coverage map display.
    - Displays a live coverage map of all Banc Cloud layouts (center GPS + radius circles).
    - Lists remote layouts with their availability status, center GPS, and radius.
    - Allows the user to select and download an available layout (loading it into the Creator).
    - Prohibits downloading layouts marked unavailable.
    - Allows uploading the current layout to Banc Cloud.
    """
    def __init__(
        self,
        tile_mgr: OSMTileMapManager,
        client: Any,
        on_download_and_open_cb: Callable[[dict, str], None],
        on_upload_current_cb: Callable[[], None],
        on_close_cb: Optional[Callable[[], None]] = None,
        zoom: int = 7,
    ):
        self.tile_mgr = tile_mgr
        self.client = client
        self.on_download_and_open_cb = on_download_and_open_cb
        self.on_upload_current_cb = on_upload_current_cb
        self.on_close_cb = on_close_cb
        self.zoom = zoom
        self.center_lat = 39.8283
        self.center_lon = -98.5795
        self.layer = "sat"
        self.layouts: List[Dict[str, Any]] = []
        self.selected_idx: Optional[int] = 0
        self.hover_idx: Optional[int] = None
        self.status_toast: str = ""
        self.status_toast_ts: float = 0.0
        self.scroll_y: float = 0.0
        self.max_scroll: float = 0.0
        self.modal_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.list_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.map_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.btn_rects: Dict[str, pygame.Rect] = {}
        self.card_rects: List[pygame.Rect] = []
        self.is_panning: bool = False
        self.pan_has_moved: bool = False
        self.pan_start_mouse = (0, 0)
        self.pan_start_world_px = (0.0, 0.0)
        self._last_click_ts: float = 0.0
        self.refresh()

    def set_toast(self, msg: str):
        self.status_toast = msg
        self.status_toast_ts = time.time()

    def refresh(self):
        if not self.client:
            self.layouts = []
            self.set_toast("Banc Cloud error: Banc client not configured.")
            return
        try:
            self.layouts = self.client.list_layouts_sync()
            self.set_toast(f"Retrieved {len(self.layouts)} layout(s) from Banc Cloud.")
        except Exception as exc:
            self.layouts = []
            self.set_toast(f"Banc Cloud error: {exc}")

        if self.layouts:
            if self.selected_idx is None or self.selected_idx >= len(self.layouts):
                self.selected_idx = 0
            gps_pts = [(it["center_lat"], it["center_lon"]) for it in self.layouts if it.get("center_lat") is not None and it.get("center_lon") is not None]
            if gps_pts:
                self.center_lat = sum(p[0] for p in gps_pts) / len(gps_pts)
                self.center_lon = sum(p[1] for p in gps_pts) / len(gps_pts)
        else:
            self.selected_idx = None

    def center_on_layout(self, idx: int):
        if 0 <= idx < len(self.layouts):
            it = self.layouts[idx]
            if it.get("center_lat") is not None and it.get("center_lon") is not None:
                self.center_lat = float(it["center_lat"])
                self.center_lon = float(it["center_lon"])

    def zoom_at_point(self, mx: int, my: int, delta_z: int):
        new_z = max(3, min(19, self.zoom + delta_z))
        if new_z == self.zoom:
            return
        if self.map_rect.width > 0 and self.map_rect.collidepoint(mx, my):
            cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            dx = mx - self.map_rect.centerx
            dy = my - self.map_rect.centery
            hover_lat, hover_lon = self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)
            self.zoom = new_z
            new_hx, new_hy = self.tile_mgr.latlon_to_world_px(hover_lat, hover_lon, self.zoom)
            self.center_lat, self.center_lon = self.tile_mgr.world_px_to_latlon(new_hx - dx, new_hy - dy, self.zoom)
        else:
            self.zoom = new_z

    def screen_to_latlon(self, mx: int, my: int) -> Tuple[float, float]:
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        dx = mx - self.map_rect.centerx
        dy = my - self.map_rect.centery
        return self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)

    def get_visible_latlon_bounds(self) -> Tuple[float, float, float, float]:
        """Returns (south, west, north, east) bounding box for the current zoom view."""
        mw_map = self.map_rect.width if self.map_rect.width > 0 else 800
        mh_map = self.map_rect.height if self.map_rect.height > 0 else 500
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        north, west = self.tile_mgr.world_px_to_latlon(cx_px - mw_map / 2.0, cy_px - mh_map / 2.0, self.zoom)
        south, east = self.tile_mgr.world_px_to_latlon(cx_px + mw_map / 2.0, cy_px + mh_map / 2.0, self.zoom)
        if south > north:
            south, north = north, south
        return (south, west, north, east)

    def trigger_osm_load(self, category: str, force_refresh: bool = False) -> str:
        """Triggers on-demand Overpass loading (or cached load) for `category` in the current view."""
        if not self.osm_overlay_mgr:
            return "OSM overlay manager unavailable"
        self.osm_show_overlays = True
        self.osm_visible_cats[category] = True
        bounds = self.get_visible_latlon_bounds()
        return self.osm_overlay_mgr.request_load(category, bounds, self.zoom, force_refresh=force_refresh)

    def _format_osm_feature_summary(self, category: str, item: dict) -> str:
        tags = item.get("tags") or {}
        rw = tags.get("railway") or category.rstrip("s")
        parts = [f"OSM {rw}"]
        if tags.get("ref"):
            parts.append(f"#{tags['ref']}")
        if tags.get("name"):
            parts.append(tags["name"])
        if tags.get("service"):
            parts.append(f"[{tags['service']}]")
        elif tags.get("usage"):
            parts.append(f"[{tags['usage']}]")
        if tags.get("railway:signal:direction"):
            parts.append(f"dir:{tags['railway:signal:direction']}")
        if tags.get("railway:turnout_side"):
            parts.append(f"side:{tags['railway:turnout_side']}")
        if tags.get("operator"):
            parts.append(f"({tags['operator']})")
        return " ".join(parts)

    def _find_nearest_osm_feature(
        self, mx: int, my: int, max_dist_px: float = 12.0
    ) -> Optional[Tuple[str, dict, float, float, int, int]]:
        """Finds the nearest visible OSM feature near screen coordinate (mx, my)."""
        if not self.osm_overlay_mgr or not self.osm_show_overlays:
            return None
        if self.map_rect.width <= 0 or not self.map_rect.collidepoint(mx, my):
            return None
        bounds = self.get_visible_latlon_bounds()
        south, west, north, east = bounds
        mw_map, mh_map = self.map_rect.width, self.map_rect.height
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        rel_mx = mx - self.map_rect.left
        rel_my = my - self.map_rect.top

        best_node: Optional[Tuple[float, str, dict, float, float, int, int]] = None
        for cat in ("turnouts", "signals", "crossings"):
            if not self.osm_visible_cats.get(cat, True):
                continue
            with self.osm_overlay_mgr.lock:
                items = list(self.osm_overlay_mgr.objects.get(cat, {}).values())
            for item in items:
                ilat, ilon = item["lat"], item["lon"]
                if not (south <= ilat <= north and west <= ilon <= east):
                    continue
                wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                px = int(mw_map / 2.0 + (wx - cx_px))
                py = int(mh_map / 2.0 + (wy - cy_px))
                d = math.hypot(px - rel_mx, py - rel_my)
                if d <= max_dist_px and (best_node is None or d < best_node[0]):
                    best_node = (d, cat, item, ilat, ilon, px, py)

        if best_node is not None:
            return best_node[1:]

        if self.osm_visible_cats.get("tracks", True):
            with self.osm_overlay_mgr.lock:
                ways = list(self.osm_overlay_mgr.objects.get("tracks", {}).values())
            best_trk: Optional[Tuple[float, str, dict, float, float, int, int]] = None
            trk_lim = min(10.0, max_dist_px)
            for way in ways:
                sb, wb, nb, eb = way["bbox"]
                if eb < west or wb > east or nb < south or sb > north:
                    continue
                for pt in way["pts"]:
                    ilat, ilon = pt[0], pt[1]
                    wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                    px = int(mw_map / 2.0 + (wx - cx_px))
                    py = int(mh_map / 2.0 + (wy - cy_px))
                    d = math.hypot(px - rel_mx, py - rel_my)
                    if d <= trk_lim and (best_trk is None or d < best_trk[0]):
                        best_trk = (d, "tracks", way, ilat, ilon, px, py)
            if best_trk is not None:
                return best_trk[1:]
        return None

    def get_pick_coords_at_screen(self, mx: int, my: int) -> Tuple[float, float, str]:
        """Returns (lat, lon, snap_description); snaps to hovered OSM node/vertex when within 12px."""
        hit = self._find_nearest_osm_feature(mx, my, max_dist_px=12.0)
        if hit is not None:
            cat, item, hlat, hlon, _, _ = hit
            desc = self._format_osm_feature_summary(cat, item)
            return float(hlat), float(hlon), desc
        lat_v, lon_v = self.screen_to_latlon(mx, my)
        return float(lat_v), float(lon_v), ""

    def _draw_osm_overlays(
        self,
        map_surf: pygame.Surface,
        font_sm: pygame.font.Font,
        cx_px: float,
        cy_px: float,
        bounds: Tuple[float, float, float, float],
    ) -> int:
        if not self.osm_overlay_mgr or not self.osm_show_overlays:
            return 0
        mw_map, mh_map = map_surf.get_size()
        south, west, north, east = bounds
        active_cats = [k for k in OSM_CATEGORY_SPECS if self.osm_visible_cats.get(k, True)]
        self.osm_overlay_mgr.ensure_cached_cells_loaded_in_memory(bounds, categories=active_cats)

        drawn_count = 0
        # 1. Tracks (ways) drawn first under point symbols
        if self.osm_visible_cats.get("tracks", True):
            with self.osm_overlay_mgr.lock:
                ways = list(self.osm_overlay_mgr.objects.get("tracks", {}).values())
            for way in ways:
                sb, wb, nb, eb = way["bbox"]
                if eb < west or wb > east or nb < south or sb > north:
                    continue
                screen_pts: List[Tuple[int, int]] = []
                for pt in way["pts"]:
                    wx, wy = self.tile_mgr.latlon_to_world_px(pt[0], pt[1], self.zoom)
                    px = int(mw_map / 2.0 + (wx - cx_px))
                    py = int(mh_map / 2.0 + (wy - cy_px))
                    screen_pts.append((px, py))
                if len(screen_pts) >= 2:
                    tags = way.get("tags") or {}
                    is_minor = bool(tags.get("service")) or tags.get("usage") in ("industrial", "military", "tourism")
                    col = (85, 165, 190) if is_minor else (60, 225, 240)
                    lw = 1 if is_minor else 2
                    pygame.draw.lines(map_surf, col, False, screen_pts, lw)
                    drawn_count += 1

        # 2. Point features (Signals, Turnouts, Crossings)
        for cat in ("turnouts", "signals", "crossings"):
            if not self.osm_visible_cats.get(cat, True):
                continue
            with self.osm_overlay_mgr.lock:
                items = list(self.osm_overlay_mgr.objects.get(cat, {}).values())
            for item in items:
                ilat, ilon = item["lat"], item["lon"]
                if not (south <= ilat <= north and west <= ilon <= east):
                    continue
                wx, wy = self.tile_mgr.latlon_to_world_px(ilat, ilon, self.zoom)
                px = int(mw_map / 2.0 + (wx - cx_px))
                py = int(mh_map / 2.0 + (wy - cy_px))
                if not (-12 <= px < mw_map + 12 and -12 <= py < mh_map + 12):
                    continue
                tags = item.get("tags") or {}
                if cat == "turnouts":
                    r = 6
                    pts = [(px, py - r), (px + r, py), (px, py + r), (px - r, py)]
                    pygame.draw.polygon(map_surf, (15, 18, 24), pts, 3)
                    pygame.draw.polygon(map_surf, (255, 175, 55), pts, 2)
                elif cat == "signals":
                    pygame.draw.circle(map_surf, (15, 18, 24), (px, py), 6, 3)
                    pygame.draw.circle(map_surf, (255, 225, 65), (px, py), 5, 2)
                elif cat == "crossings":
                    rw = tags.get("railway", "")
                    if rw == "railway_crossing":
                        r = 5
                        pts = [(px, py - r), (px + r, py), (px, py + r), (px - r, py)]
                        pygame.draw.polygon(map_surf, (15, 18, 24), pts, 3)
                        pygame.draw.polygon(map_surf, (175, 220, 255), pts, 2)
                    else:
                        r = 5
                        pygame.draw.line(map_surf, (15, 18, 24), (px - r, py - r), (px + r, py + r), 4)
                        pygame.draw.line(map_surf, (15, 18, 24), (px - r, py + r), (px + r, py - r), 4)
                        pygame.draw.line(map_surf, (255, 95, 95), (px - r, py - r), (px + r, py + r), 2)
                        pygame.draw.line(map_surf, (255, 95, 95), (px - r, py + r), (px + r, py - r), 2)
                drawn_count += 1

        # Highlight hovered feature + render ODbL attribution if anything is visible
        if self.hovered_osm_feature is not None:
            _, _, _, _, hpx, hpy = self.hovered_osm_feature
            pygame.draw.circle(map_surf, (255, 255, 255), (hpx, hpy), 9, 2)

        if drawn_count > 0:
            attr_s = font_sm.render("OSM Overlay (c) OpenStreetMap contributors (ODbL)", True, (210, 225, 240))
            aw, ah = attr_s.get_width() + 8, attr_s.get_height() + 4
            abox = pygame.Surface((aw, ah), pygame.SRCALPHA)
            abox.fill((12, 16, 24, 185))
            abox.blit(attr_s, (4, 2))
            map_surf.blit(abox, (mw_map - aw - 6, mh_map - ah - 6))

        return drawn_count

    def download_selected(self):
        if not self.client:
            self.set_toast("Banc Cloud error: Banc client not configured.")
            return
        if self.selected_idx is None or self.selected_idx < 0 or self.selected_idx >= len(self.layouts):
            self.set_toast("No layout selected.")
            return
        item = self.layouts[self.selected_idx]
        name = item.get("layout_name")
        if not item.get("is_available"):
            self.set_toast(f"Layout '{name}' is marked UNAVAILABLE and cannot be downloaded.")
            return

        self.set_toast(f"Downloading '{name}' from Banc Cloud...")
        try:
            data = self.client.download_layout_sync(name)
            if not data:
                self.set_toast(f"Failed to download '{name}' (empty response).")
                return
            if self.on_download_and_open_cb:
                self.on_download_and_open_cb(data, name)
        except Exception as exc:
            self.set_toast(f"Download failed: {exc}")

    def draw(self, screen: pygame.Surface, font_sm, font_md, font_sm_bold):
        sw, sh = screen.get_size()
        mw = min(sw - 40, 1180)
        mh = min(sh - 40, 720)
        mx = (sw - mw) // 2
        my = (sh - mh) // 2
        self.modal_rect = pygame.Rect(mx, my, mw, mh)

        overlay = pygame.Surface((sw, sh), pygame.SRCALPHA)
        overlay.fill((4, 8, 14, 210))
        screen.blit(overlay, (0, 0))

        pygame.draw.rect(screen, (16, 22, 32), self.modal_rect, border_radius=8)
        pygame.draw.rect(screen, (52, 75, 110), self.modal_rect, 2, border_radius=8)

        # Header
        hdr_rect = pygame.Rect(mx, my, mw, 48)
        pygame.draw.rect(screen, (24, 32, 46), hdr_rect, border_top_left_radius=8, border_top_right_radius=8)
        pygame.draw.line(screen, (45, 65, 95), (mx, my + 48), (mx + mw, my + 48), 1)

        title_surf = font_md.render("BANC CLOUD LAYOUT COVERAGE & REMOTE REPOSITORY", True, (255, 255, 255))
        screen.blit(title_surf, (mx + 16, my + 8))
        h_host = getattr(self.client, 'host', '127.0.0.1')
        h_port = getattr(self.client, 'port', 23009)
        sub_surf = font_sm.render(f"Cloud Server: {h_host}:{h_port}  |  Pick layout to download & open as local  |  Coverage map displays layout GPS radius", True, (130, 160, 195))
        screen.blit(sub_surf, (mx + 16, my + 28))

        close_btn_rect = pygame.Rect(mx + mw - 36, my + 10, 26, 26)
        self.btn_rects["close"] = close_btn_rect
        pygame.draw.rect(screen, (70, 30, 35), close_btn_rect, border_radius=4)
        pygame.draw.rect(screen, (140, 60, 65), close_btn_rect, 1, border_radius=4)
        x_surf = font_sm_bold.render("X", True, (255, 210, 210))
        screen.blit(x_surf, (close_btn_rect.centerx - x_surf.get_width() // 2, close_btn_rect.centery - x_surf.get_height() // 2))

        # Main Layout Split: Left List (370px) + Right Map
        list_w = 370
        map_w = mw - list_w - 28
        body_h = mh - 48 - 14
        self.list_rect = pygame.Rect(mx + 12, my + 54, list_w, body_h - 100)
        self.map_rect = pygame.Rect(mx + 12 + list_w + 10, my + 54, map_w, body_h - 40)

        # Draw Left Panel (Layout List & Actions)
        screen.blit(font_sm_bold.render(f"Remote Layouts ({len(self.layouts)}):", True, COLOR_EDIT_ACCENT), (self.list_rect.x, self.list_rect.y - 18))

        list_box = pygame.Rect(self.list_rect.x, self.list_rect.y, self.list_rect.width, self.list_rect.height)
        pygame.draw.rect(screen, (20, 26, 38), list_box, border_radius=4)
        pygame.draw.rect(screen, (45, 60, 85), list_box, 1, border_radius=4)

        card_h = 68
        card_gap = 6
        total_content_h = max(1, len(self.layouts) * (card_h + card_gap))
        self.max_scroll = max(0.0, float(total_content_h - self.list_rect.height + 10))

        screen.set_clip(self.list_rect)
        self.card_rects = []
        for idx, it in enumerate(self.layouts):
            cx = self.list_rect.x + 6
            cy = int(self.list_rect.y + 6 + idx * (card_h + card_gap) - self.scroll_y)
            card_w = self.list_rect.width - 16
            crect = pygame.Rect(cx, cy, card_w, card_h)
            self.card_rects.append(crect)

            if cy + card_h < self.list_rect.y or cy > self.list_rect.bottom:
                continue

            is_sel = (self.selected_idx == idx)
            is_hov = (self.hover_idx == idx)
            bg = (38, 52, 74) if is_sel else ((28, 38, 54) if is_hov else (22, 30, 42))
            border_c = COLOR_EDIT_ACCENT if is_sel else ((70, 95, 135) if is_hov else (38, 50, 70))
            pygame.draw.rect(screen, bg, crect, border_radius=4)
            pygame.draw.rect(screen, border_c, crect, 2 if is_sel else 1, border_radius=4)

            # Name
            name_txt = str(it.get("layout_name", "unknown"))
            n_surf = font_sm_bold.render(name_txt[:26], True, (255, 255, 255) if is_sel else (225, 235, 250))
            screen.blit(n_surf, (cx + 8, cy + 6))

            # Availability Badge
            is_avail = bool(it.get("is_available"))
            badge_txt = "AVAILABLE" if is_avail else "UNAVAILABLE"
            badge_color = (40, 210, 90) if is_avail else (235, 60, 60)
            badge_surf = font_sm_bold.render(badge_txt, True, badge_color)
            bw, bh = badge_surf.get_width() + 6, badge_surf.get_height() + 2
            bx = cx + card_w - bw - 6
            by = cy + 6
            pygame.draw.rect(screen, (15, 20, 28, 200), (bx, by, bw, bh), border_radius=3)
            pygame.draw.rect(screen, badge_color, (bx, by, bw, bh), 1, border_radius=3)
            screen.blit(badge_surf, (bx + 3, by + 1))

            # GPS & Radius
            lat = it.get("center_lat")
            lon = it.get("center_lon")
            rad = it.get("radius_km")
            if lat is not None and lon is not None:
                gps_str = f"GPS: {lat:.4f}, {lon:.4f}  |  Rad: {rad:.1f}km ({rad*0.621371:.1f}mi)" if rad is not None else f"GPS: {lat:.4f}, {lon:.4f}"
            else:
                gps_str = "No GPS Information"
            g_surf = font_sm.render(gps_str, True, (135, 175, 220) if is_sel else (125, 140, 165))
            screen.blit(g_surf, (cx + 8, cy + 28))

            # Creator/Updated info
            up_by = it.get("uploaded_by") or "user"
            raw_stamp = it.get("stamp_updated") or it.get("stamp_created")
            up_time_str = ""
            if isinstance(raw_stamp, (int, float)) and raw_stamp > 0:
                try:
                    up_time_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(raw_stamp))
                except Exception:
                    up_time_str = str(raw_stamp)[:16]
            elif raw_stamp:
                up_time_str = str(raw_stamp)[:16]

            t_str = f"By: {up_by}" + (f"  |  {up_time_str}" if up_time_str else "")
            t_surf = font_sm.render(t_str, True, (100, 120, 145))
            screen.blit(t_surf, (cx + 8, cy + 46))

        screen.set_clip(None)

        # Left Action Buttons Under List
        act_y = self.list_rect.bottom + 12
        btn_w_half = (list_w - 8) // 2

        btn_dl = pygame.Rect(self.list_rect.x, act_y, btn_w_half, 32)
        self.btn_rects["download_open"] = btn_dl
        sel_is_avail = (self.selected_idx is not None and 0 <= self.selected_idx < len(self.layouts) and self.layouts[self.selected_idx].get("is_available"))
        dl_bg = (35, 120, 75) if sel_is_avail else (45, 55, 65)
        pygame.draw.rect(screen, dl_bg, btn_dl, border_radius=4)
        pygame.draw.rect(screen, (55, 165, 105) if sel_is_avail else (70, 80, 90), btn_dl, 1, border_radius=4)
        dl_txt = font_sm_bold.render("Download & Open", True, (255, 255, 255) if sel_is_avail else (140, 150, 160))
        screen.blit(dl_txt, (btn_dl.centerx - dl_txt.get_width() // 2, btn_dl.centery - dl_txt.get_height() // 2))

        btn_up = pygame.Rect(self.list_rect.x + btn_w_half + 8, act_y, btn_w_half, 32)
        self.btn_rects["upload_current"] = btn_up
        pygame.draw.rect(screen, (45, 85, 140), btn_up, border_radius=4)
        pygame.draw.rect(screen, (70, 125, 200), btn_up, 1, border_radius=4)
        up_txt = font_sm_bold.render("Upload Current", True, (255, 255, 255))
        screen.blit(up_txt, (btn_up.centerx - up_txt.get_width() // 2, btn_up.centery - up_txt.get_height() // 2))

        btn_ref = pygame.Rect(self.list_rect.x, act_y + 38, btn_w_half, 28)
        self.btn_rects["refresh"] = btn_ref
        pygame.draw.rect(screen, (42, 60, 85), btn_ref, border_radius=4)
        pygame.draw.rect(screen, (65, 90, 125), btn_ref, 1, border_radius=4)
        ref_txt = font_sm_bold.render("Refresh List", True, (210, 225, 245))
        screen.blit(ref_txt, (btn_ref.centerx - ref_txt.get_width() // 2, btn_ref.centery - ref_txt.get_height() // 2))

        btn_canc = pygame.Rect(self.list_rect.x + btn_w_half + 8, act_y + 38, btn_w_half, 28)
        self.btn_rects["cancel"] = btn_canc
        pygame.draw.rect(screen, (65, 35, 42), btn_canc, border_radius=4)
        pygame.draw.rect(screen, (115, 60, 70), btn_canc, 1, border_radius=4)
        canc_txt = font_sm_bold.render("Close", True, (245, 215, 220))
        screen.blit(canc_txt, (btn_canc.centerx - canc_txt.get_width() // 2, btn_canc.centery - canc_txt.get_height() // 2))

        # Status Toast Bar
        if self.status_toast:
            st_color = COLOR_ERROR_RED if "error" in self.status_toast.lower() or "unavail" in self.status_toast.lower() else COLOR_EDIT_ACCENT
            screen.blit(font_sm.render(self.status_toast[:55], True, st_color), (self.list_rect.x, act_y + 72))

        # Draw Right Panel (Coverage Map)
        mode_lbl = "SATELLITE" if self.layer == "sat" else "STREET MAP"
        map_title = f"CLOUD LAYOUT COVERAGE MAP [{mode_lbl} | Zoom:{self.zoom}] — Drag to Pan | Scroll to Zoom | Click Pin/Circle to Select"
        screen.blit(font_sm_bold.render(map_title, True, (0, 225, 245)), (self.map_rect.x, self.map_rect.y - 18))

        map_surf = pygame.Surface((self.map_rect.width, self.map_rect.height))
        map_surf.fill((22, 28, 38))

        z = self.zoom
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, z)
        mw_map, mh_map = self.map_rect.width, self.map_rect.height

        min_tx = int(math.floor((cx_px - mw_map / 2.0) / 256.0))
        max_tx = int(math.floor((cx_px + mw_map / 2.0) / 256.0))
        min_ty = int(math.floor((cy_px - mh_map / 2.0) / 256.0))
        max_ty = int(math.floor((cy_px + mh_map / 2.0) / 256.0))
        n_tiles = 2 ** z

        for tx in range(min_tx, max_tx + 1):
            for ty in range(min_ty, max_ty + 1):
                wrapped_tx = tx % n_tiles
                if ty < 0 or ty >= n_tiles:
                    continue
                tile_s = self.tile_mgr.get_tile_surface(z, wrapped_tx, ty, layer=self.layer)
                dx = int(mw_map / 2.0 + (tx * 256.0 - cx_px))
                dy = int(mh_map / 2.0 + (ty * 256.0 - cy_px))
                if tile_s:
                    map_surf.blit(tile_s, (dx, dy))
                else:
                    pygame.draw.rect(map_surf, (34, 44, 58), (dx, dy, 256, 256), 1)

        # Draw Coverage Circles and Center Pins for all layouts
        for idx, it in enumerate(self.layouts):
            lat = it.get("center_lat")
            lon = it.get("center_lon")
            if lat is None or lon is None:
                continue

            ex_px, ey_px = self.tile_mgr.latlon_to_world_px(lat, lon, z)
            px = int(mw_map / 2.0 + (ex_px - cx_px))
            py = int(mh_map / 2.0 + (ey_px - cy_px))

            rad_km = float(it.get("radius_km") or 1.0)
            lat_rad = math.radians(lat)
            meters_per_px = 156543.03392 * math.cos(lat_rad) / (2.0 ** z)
            rad_px = max(8, min(1500, int((rad_km * 1000.0) / max(0.001, meters_per_px))))

            is_sel = (self.selected_idx == idx)
            is_avail = bool(it.get("is_available"))

            # Coverage circle
            if is_sel:
                circ_color = (255, 215, 30)
                fill_color = (255, 215, 30, 40)
                circ_w = 3
            elif is_avail:
                circ_color = (0, 230, 180)
                fill_color = (0, 230, 180, 25)
                circ_w = 2
            else:
                circ_color = (235, 75, 75)
                fill_color = (235, 75, 75, 25)
                circ_w = 2

            if -rad_px < px < mw_map + rad_px and -rad_px < py < mh_map + rad_px:
                c_surf = pygame.Surface((rad_px * 2 + 4, rad_px * 2 + 4), pygame.SRCALPHA)
                pygame.draw.circle(c_surf, fill_color, (rad_px + 2, rad_px + 2), rad_px)
                pygame.draw.circle(c_surf, circ_color, (rad_px + 2, rad_px + 2), rad_px, circ_w)
                map_surf.blit(c_surf, (px - rad_px - 2, py - rad_px - 2))

            # Center pin & Label
            if 0 <= px < mw_map and 0 <= py < mh_map:
                pin_c = (255, 215, 30) if is_sel else (circ_color)
                pygame.draw.circle(map_surf, (15, 20, 28), (px, py), 9)
                pygame.draw.circle(map_surf, pin_c, (px, py), 6)
                pygame.draw.circle(map_surf, (255, 255, 255), (px, py), 2)

                lname = str(it.get("layout_name", "layout"))
                avail_tag = "AVAIL" if is_avail else "UNAVAIL"
                tag_txt = f"{lname} [{avail_tag} | {rad_km:.1f}km]"
                tag_surf = font_sm.render(tag_txt, True, (255, 255, 255) if is_sel else (220, 230, 245))
                tw, th = tag_surf.get_width() + 8, tag_surf.get_height() + 4
                tbox = pygame.Surface((tw, th), pygame.SRCALPHA)
                tbox.fill((16, 24, 34, 230))
                pygame.draw.rect(tbox, pin_c if is_sel else (60, 80, 110), (0, 0, tw, th), 1, border_radius=3)
                tbox.blit(tag_surf, (4, 2))
                map_surf.blit(tbox, (px - tw // 2, py - 14 - th))

        pygame.draw.rect(map_surf, (55, 75, 105), (0, 0, mw_map, mh_map), 2)
        screen.blit(map_surf, self.map_rect.topleft)

        # Map Bottom Control Bar
        mctrl_y = self.map_rect.bottom + 8
        btn_layer = pygame.Rect(self.map_rect.x, mctrl_y, 110, 26)
        self.btn_rects["toggle_layer"] = btn_layer
        pygame.draw.rect(screen, (55, 45, 95), btn_layer, border_radius=3)
        pygame.draw.rect(screen, (85, 70, 145), btn_layer, 1, border_radius=3)
        lyr_txt = font_sm_bold.render("Sat / Street", True, (230, 220, 255))
        screen.blit(lyr_txt, (btn_layer.centerx - lyr_txt.get_width() // 2, btn_layer.centery - lyr_txt.get_height() // 2))

        btn_zin = pygame.Rect(self.map_rect.x + 118, mctrl_y, 65, 26)
        self.btn_rects["zoom_in"] = btn_zin
        pygame.draw.rect(screen, (40, 75, 115), btn_zin, border_radius=3)
        pygame.draw.rect(screen, (60, 110, 165), btn_zin, 1, border_radius=3)
        zin_txt = font_sm_bold.render("Zoom +", True, (215, 235, 255))
        screen.blit(zin_txt, (btn_zin.centerx - zin_txt.get_width() // 2, btn_zin.centery - zin_txt.get_height() // 2))

        btn_zout = pygame.Rect(self.map_rect.x + 188, mctrl_y, 65, 26)
        self.btn_rects["zoom_out"] = btn_zout
        pygame.draw.rect(screen, (40, 75, 115), btn_zout, border_radius=3)
        pygame.draw.rect(screen, (60, 110, 165), btn_zout, 1, border_radius=3)
        zout_txt = font_sm_bold.render("Zoom -", True, (215, 235, 255))
        screen.blit(zout_txt, (btn_zout.centerx - zout_txt.get_width() // 2, btn_zout.centery - zout_txt.get_height() // 2))

        btn_call = pygame.Rect(self.map_rect.x + 258, mctrl_y, 90, 26)
        self.btn_rects["center_all"] = btn_call
        pygame.draw.rect(screen, (45, 80, 85), btn_call, border_radius=3)
        pygame.draw.rect(screen, (65, 115, 125), btn_call, 1, border_radius=3)
        call_txt = font_sm_bold.render("Center All", True, (215, 250, 245))
        screen.blit(call_txt, (btn_call.centerx - call_txt.get_width() // 2, btn_call.centery - call_txt.get_height() // 2))

        # Center coord readout
        ctr_str = f"Center: ({self.center_lat:.4f}, {self.center_lon:.4f})"
        screen.blit(font_sm.render(ctr_str, True, (135, 160, 190)), (self.map_rect.x + 360, mctrl_y + 5))

    def handle_scroll(self, dy: float, mx: int, my: int):
        if self.map_rect.collidepoint(mx, my):
            self.zoom_at_point(mx, my, 1 if dy > 0 else -1)
        elif self.list_rect.collidepoint(mx, my):
            self.scroll_y = max(0.0, min(self.max_scroll, self.scroll_y - dy * 40.0))

    def handle_mouse_move(self, pos: Tuple[int, int]):
        mx, my = pos
        self.hover_idx = None
        if self.list_rect.collidepoint(mx, my):
            for idx, crect in enumerate(self.card_rects):
                if crect.collidepoint(mx, my):
                    self.hover_idx = idx
                    break

        if self.is_panning:
            dx = mx - self.pan_start_mouse[0]
            dy = my - self.pan_start_mouse[1]
            if abs(dx) > 3 or abs(dy) > 3:
                self.pan_has_moved = True
            sx, sy = self.pan_start_world_px
            self.center_lat, self.center_lon = self.tile_mgr.world_px_to_latlon(sx - dx, sy - dy, self.zoom)

    def handle_mouse_down(self, pos: Tuple[int, int], button: int):
        if button != 1:
            return
        mx, my = pos

        # Buttons
        for bkey, r in self.btn_rects.items():
            if r.collidepoint(mx, my):
                if bkey == "close" or bkey == "cancel":
                    if self.on_close_cb: self.on_close_cb()
                elif bkey == "refresh":
                    self.refresh()
                elif bkey == "download_open":
                    self.download_selected()
                elif bkey == "upload_current":
                    if self.on_upload_current_cb: self.on_upload_current_cb()
                    self.refresh()
                elif bkey == "toggle_layer":
                    self.layer = "osm" if self.layer == "sat" else "sat"
                elif bkey == "zoom_in":
                    self.zoom_at_point(self.map_rect.centerx, self.map_rect.centery, 1)
                elif bkey == "zoom_out":
                    self.zoom_at_point(self.map_rect.centerx, self.map_rect.centery, -1)
                elif bkey == "center_all":
                    gps_pts = [(it["center_lat"], it["center_lon"]) for it in self.layouts if it.get("center_lat") is not None and it.get("center_lon") is not None]
                    if gps_pts:
                        self.center_lat = sum(p[0] for p in gps_pts) / len(gps_pts)
                        self.center_lon = sum(p[1] for p in gps_pts) / len(gps_pts)
                return

        # List Cards
        if self.list_rect.collidepoint(mx, my):
            for idx, crect in enumerate(self.card_rects):
                if crect.collidepoint(mx, my):
                    now = time.time()
                    if self.selected_idx == idx and (now - self._last_click_ts) < 0.35:
                        self.download_selected()
                    else:
                        self.selected_idx = idx
                        self.center_on_layout(idx)
                    self._last_click_ts = now
                    return

        # Map Clicks
        if self.map_rect.collidepoint(mx, my):
            # Check if clicked on a pin/circle
            z = self.zoom
            cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, z)
            mw_map, mh_map = self.map_rect.width, self.map_rect.height
            clicked_pin_idx = None
            for idx, it in enumerate(self.layouts):
                lat = it.get("center_lat")
                lon = it.get("center_lon")
                if lat is None or lon is None:
                    continue
                ex_px, ey_px = self.tile_mgr.latlon_to_world_px(lat, lon, z)
                px = int(self.map_rect.x + mw_map / 2.0 + (ex_px - cx_px))
                py = int(self.map_rect.y + mh_map / 2.0 + (ey_px - cy_px))
                dist = math.hypot(mx - px, my - py)
                if dist <= 14.0:
                    clicked_pin_idx = idx
                    break

            if clicked_pin_idx is not None:
                self.selected_idx = clicked_pin_idx
                self.center_on_layout(clicked_pin_idx)
                return

            self.is_panning = True
            self.pan_has_moved = False
            self.pan_start_mouse = (mx, my)
            self.pan_start_world_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            return

        if not self.modal_rect.collidepoint(mx, my):
            if self.on_close_cb: self.on_close_cb()

    def handle_mouse_up(self, pos: Tuple[int, int], button: int):
        if button == 1:
            self.is_panning = False

    def handle_key_down(self, event: pygame.event.Event):
        if event.key == pygame.K_ESCAPE:
            if self.on_close_cb: self.on_close_cb()
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self.download_selected()
        elif event.key == pygame.K_UP:
            if self.layouts:
                cur = self.selected_idx if self.selected_idx is not None else 0
                self.selected_idx = max(0, cur - 1)
                self.center_on_layout(self.selected_idx)
        elif event.key == pygame.K_DOWN:
            if self.layouts:
                cur = self.selected_idx if self.selected_idx is not None else 0
                self.selected_idx = min(len(self.layouts) - 1, cur + 1)
                self.center_on_layout(self.selected_idx)
        elif event.key in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS):
            self.zoom = min(19, self.zoom + 1)
        elif event.key in (pygame.K_MINUS, pygame.K_KP_MINUS):
            self.zoom = max(3, self.zoom - 1)
        elif event.key == pygame.K_r:
            self.refresh()
        elif event.key == pygame.K_u:
            if self.on_upload_current_cb: self.on_upload_current_cb()
            self.refresh()


# =====================================================================
# 4. MAIN APEXBOS CREATOR STUDIO APPLICATION (v26.117.2)
# =====================================================================

class _CachedFont:
    """Lightweight caching proxy around pygame.font.Font that memoizes render() surfaces and size()."""
    __slots__ = ("_font", "_cache", "_size_cache", "_max_entries")

    def __init__(self, font: pygame.font.Font, max_entries: int = 2048):
        self._font = font
        self._cache: Dict[tuple, pygame.Surface] = {}
        self._size_cache: Dict[str, Tuple[int, int]] = {}
        self._max_entries = max_entries

    def render(self, text: str, antialias: bool, color, background=None) -> pygame.Surface:
        col_key = color if isinstance(color, tuple) else tuple(color)
        bg_key = (background if isinstance(background, tuple) else tuple(background)) if background is not None else None
        key = (text, bool(antialias), col_key, bg_key)
        surf = self._cache.get(key)
        if surf is None:
            if len(self._cache) >= self._max_entries:
                del_n = self._max_entries // 2
                for k in list(self._cache.keys())[:del_n]:
                    del self._cache[k]
            surf = self._font.render(text, antialias, color, background) if background is not None else self._font.render(text, antialias, color)
            self._cache[key] = surf
        return surf

    def size(self, text: str) -> Tuple[int, int]:
        sz = self._size_cache.get(text)
        if sz is None:
            if len(self._size_cache) >= self._max_entries:
                self._size_cache.clear()
            sz = self._font.size(text)
            self._size_cache[text] = sz
        return sz

    def __getattr__(self, name: str):
        return getattr(self._font, name)


class ApexBOSCreatorApp:
    def __init__(
        self,
        layout_filepath: Optional[str] = None,
        db_filepath: Optional[str] = None,
        parser_files: Optional[List[str]] = None,
        default_lat: float = 33.0522,
        default_lon: float = -110.2400,
        default_radius: float = 20.0,
        map_view_radius_miles: float = 0.5,
        banc_config: Optional[str] = None,
        gps_specified: Optional[bool] = None,
        creator_state_filepath: str = CREATOR_STATE_FILE,
        default_layout: str = DEFAULT_LAYOUT_FILE,
        start_splash: bool = True,
        load_packet_cache: bool = True,
        window_mode: Optional[str] = None,
        window_geometry_path: Optional[str] = None,
    ):
        self._start_splash = bool(start_splash)
        self.creator_state_filepath: str = creator_state_filepath
        self._explicit_startup_layout: bool = bool(layout_filepath is not None and str(layout_filepath).strip())
        layout_filepath = resolve_creator_startup_layout(
            cli_layout=layout_filepath,
            state_filepath=self.creator_state_filepath,
            default_layout=default_layout or DEFAULT_LAYOUT_FILE,
        )
        pygame.init()
        pygame.display.set_caption(f"ApexBOSCreator {CREATOR_VERSION} - Railroad Layout Studio (Copyright by AB - MIT License)")
        self.window_state = (
            WindowStateManager(
                "creator",
                default_width=1600,
                default_height=950,
                min_width=640,
                min_height=420,
                config_path=banc_config,
                geometry_path=window_geometry_path,
                window_mode=window_mode,
            )
            if WindowStateManager is not None
            else None
        )
        if self.window_state is not None:
            self.width, self.height = self.window_state.prepare_before_set_mode(pygame)
        else:
            self.width = 1600
            self.height = 950
        self.screen = pygame.display.set_mode((self.width, self.height), pygame.RESIZABLE)
        if self.window_state is not None:
            self.width, self.height = self.window_state.apply_after_set_mode(pygame, self.screen)
            self.screen = pygame.display.get_surface() or self.screen
        enable_key_repeat(pygame_mod=pygame)
        self.text_editor = TextEditController(clipboard_get_fn=self._clip_get, clipboard_set_fn=self._clip_set)
        self.clock = pygame.time.Clock()

        self.font_xs = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 10, bold=False))
        self.font_sm_thin = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 11))
        self.font_sm = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 12))
        self.font_sm_bold = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 12, bold=True))
        self.font_md = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 14, bold=True))
        self.font_lg = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 18, bold=True))
        self.font_xl = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 24, bold=True))
        self.font_splash_thanks = _CachedFont(_safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", 15, bold=False))
        self._elem_label_font_cache: Dict[Tuple[int, bool], Any] = {}
        self._grid_cache_key: Optional[tuple] = None
        self._grid_cache_surf: Optional[pygame.Surface] = None
        self._hud_bar_cache: Dict[tuple, pygame.Surface] = {}

        self.last_selected_gps: Tuple[float, float] = (default_lat, default_lon)
        self.gps_specified: bool = (
            bool(gps_specified)
            if gps_specified is not None
            else (
                _parse_wiu_gps((default_lat, default_lon)) is not None
                and (float(default_lat), float(default_lon)) != (33.0522, -110.2400)
            )
        )
        self.specified_gps: Optional[Tuple[float, float]] = (
            _parse_wiu_gps((default_lat, default_lon)) if self.gps_specified else None
        )
        self.default_radius: float = default_radius
        self.map_view_radius_miles: float = float(map_view_radius_miles)
        saved_gps_pos, saved_map_zoom = load_creator_last_gps_view(self.creator_state_filepath)
        self.last_map_picked_gps: Optional[Tuple[float, float]] = saved_gps_pos
        self.last_map_zoom: int = saved_map_zoom if saved_map_zoom is not None else 15

        # Raw Packet Log playback state
        self.playback_packets: List[dict] = []
        self.playback_idx: int = 0
        self.playback_active: bool = False
        self.playback_filepath: str = ""
        self.playback_last_tick: float = 0.0
        self.playback_delay_sec: float = 0.12
        self.playback_bar_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.playback_btn_rects: Dict[str, pygame.Rect] = {}

        self.show_labels: bool = True
        self.show_element_attributes: bool = False
        self.show_inferred_trains: bool = True
        self.enable_inference_logic: bool = True

        self._monotonic_counters: Dict[str, int] = {etype: 1 for etype in ELEMENT_TYPES}
        self.thanks_text: str = self._load_thanks_text(layout_filepath)
        self.tile_map_mgr = OSMTileMapManager(cache_dir=MAP_CACHE_DIR)
        self.gps_picker_modal: Optional[InteractiveGPSMapModal] = None
        self.frag_picker_modal: Optional[FragmentPickerModal] = None
        self.banc_coverage_modal: Optional[BancCoverageMapModal] = None
        self.special_loco_modal: Optional[SpecialLocoEditorModal] = None
        if banc_config is None:
            if os.path.exists("config.json"):
                banc_config = "config.json"
            elif os.path.exists(os.path.join("config", "config.json")):
                banc_config = os.path.join("config", "config.json")
        self.banc_config_path: Optional[str] = banc_config or None
        self.banc_client: Optional[mosfet_client.BancClient] = (
            None
            if banc_config == ""
            else mosfet_client.create_banc_client_from_config(banc_config, prefer_section="creator")
        )
        self.last_saved_frag_name: Optional[str] = None
        if self._start_splash:
            self._draw_startup_splash("Initializing DispatcherEngine & loading layout configuration. Please wait...", progress=0.05)

        cfg = {
            "parsers": parser_files or (["ptc_status_parser.json"] if os.path.exists("ptc_status_parser.json") else []),
            "start_layout_server": False,
            "load_packet_cache": bool(load_packet_cache),
            "save_packet_cache": bool(load_packet_cache),
        }
        self.engine = DispatcherEngine(config=cfg, layout_filepath=layout_filepath, mcast_port=0)
        self.layout_filepath = layout_filepath
        if os.path.exists(layout_filepath):
            abs_target = os.path.abspath(layout_filepath)
            abs_loaded = os.path.abspath(self.engine.layout_filepath) if getattr(self.engine, "layout_filepath", None) else ""
            if not self.engine.elements or abs_loaded != abs_target:
                self.engine.load_layout(layout_filepath)
            self._sync_monotonic_counters()
            for el in self.engine.elements.values():
                if el.gps:
                    self.last_selected_gps = (float(el.gps[0]), float(el.gps[1]))
            self._record_last_edited_layout(layout_filepath)

        self.wiu_cache = WIUAddressCache(load_existing_cache=not bool(db_filepath))
        self.banc_wius_loaded: bool = False
        self.banc_wius_count: int = 0

        if db_filepath:
            if self._start_splash:
                self._draw_startup_splash(f"Reading WIUs from 'wius' table in '{db_filepath}'. Please wait...", progress=0.25)
            loaded_wius = self.wiu_cache.load_from_wius_table(
                db_filepath,
                progress_cb=(lambda msg: self._draw_startup_splash(msg, progress=0.75)) if self._start_splash else None,
            )
            if self._start_splash:
                time.sleep(0.15)
            self.status_toast = f"Loaded {loaded_wius} WIUs from 'wius' table in '{db_filepath}' ({len(self.wiu_cache.wiu_records)} WIUs cached)"
        else:
            t_prep_start = time.time()
            banc_attempted = False
            banc_loaded_from_cloud = -1

            if self._is_banc_connection_configured():
                banc_attempted = True
                if self._start_splash:
                    self._draw_startup_splash(
                        "Loading WIUs from Banc Cloud 'wius' table. Please wait...",
                        progress=0.25,
                    )
                banc_loaded_from_cloud = self.wiu_cache.load_from_banc(
                    self.banc_client,
                    progress_cb=(lambda msg: self._draw_startup_splash(msg, progress=0.75)) if self._start_splash else None,
                    timeout=3.0,
                    replace_existing=True,
                )

            if banc_loaded_from_cloud > 0:
                self.banc_wius_loaded = True
                self.banc_wius_count = banc_loaded_from_cloud
                if self._start_splash:
                    time.sleep(0.15)
                self.status_toast = (
                    f"Loaded {banc_loaded_from_cloud} WIUs from Banc Cloud 'wius' table "
                    f"({len(self.wiu_cache.wiu_records)} WIUs cached)"
                )
            else:
                if banc_loaded_from_cloud == 0:
                    self.banc_wius_loaded = True
                for el in self.engine.elements.values():
                    if el.wiu_id is not None:
                        self.wiu_cache.register_wiu(
                            el.wiu_id,
                            name=getattr(el, "label", ""),
                            gps=getattr(el, "gps", None),
                            ctc_addresses=getattr(el, "ctc_id", ""),
                        )
                if self._start_splash:
                    elapsed_prep = time.time() - t_prep_start
                    remaining_splash = max(0.0, 5.0 - elapsed_prep)
                    steps = 50
                    for step_i in range(1, steps + 1):
                        frac = step_i / float(steps)
                        self._draw_startup_splash(
                            f"Loaded '{layout_filepath}' ({len(self.engine.elements)} elements). Preparing studio... ({int(frac * 100)}%)",
                            progress=frac,
                        )
                        if remaining_splash > 0.0:
                            time.sleep(remaining_splash / steps)
                    time.sleep(0.25 if remaining_splash > 0.0 else 0.05)
                if banc_attempted and banc_loaded_from_cloud == 0:
                    self.status_toast = (
                        f"Loaded '{layout_filepath}' ({len(self.engine.elements)} elements, "
                        f"0 WIUs in Banc Cloud, {len(self.wiu_cache.wiu_records)} cached WIUs)"
                    )
                elif banc_attempted and banc_loaded_from_cloud < 0:
                    self.status_toast = (
                        f"Loaded '{layout_filepath}' ({len(self.engine.elements)} elements, "
                        f"{len(self.wiu_cache.wiu_records)} cached WIUs; Banc unavailable)"
                    )
                else:
                    self.status_toast = (
                        f"Loaded '{layout_filepath}' ({len(self.engine.elements)} elements, "
                        f"{len(self.wiu_cache.wiu_records)} cached WIUs)"
                    )

        self.zoom: float = 1.0
        self.min_zoom: float = 0.35 / 20.0  # 20x more zoom out capability (0.0175)
        self.last_placed_element_id: Optional[str] = None
        self.last_added_defaults: Dict[str, Any] = {
            "has_added": False,
            "wiu_id": None,
            "railroads": "",
            "subdivisions": "",
            "ctc_id": "",
        }
        self.last_estimate_beyond_zoom: bool = False
        self.last_estimate_dist_miles: float = 0.0
        self.max_zoom: float = 4.0
        self.cam_x: float = 55.0
        self.cam_y: float = 80.0
        self.center_view_on_layout()
        self.is_panning: bool = False
        self.pan_start_mouse: Tuple[int, int] = (0, 0)
        self.pan_start_cam: Tuple[float, float] = (0.0, 0.0)

        self.undo_stack: deque = deque(maxlen=MAX_UNDO_STEPS)
        self.redo_stack: deque = deque(maxlen=MAX_UNDO_STEPS)
        self.dirty: bool = False
        self._broadcast_queue: queue.Queue = queue.Queue(maxsize=2)
        self._broadcast_worker_started: bool = False
        self._broadcast_thread: Optional[threading.Thread] = None
        self._broadcast_running_box: List[bool] = [True]
        self._creator_finalizer = weakref.finalize(
            self,
            self._finalize_creator_resources,
            self.engine.sock,
            getattr(self.engine, "_server_state_box", None),
            self._broadcast_queue,
            self._broadcast_running_box,
        )
        self.confirm_exit_modal: bool = False
        self.exit_modal_buttons: Dict[str, pygame.Rect] = {}
        self.confirm_new_modal: bool = False
        self.new_modal_buttons: Dict[str, pygame.Rect] = {}
        self.pending_post_save_action: Optional[Any] = None
        self.confirm_load_modal: bool = False
        self.load_modal_buttons: Dict[str, pygame.Rect] = {}
        self.pending_load_target: Optional[Any] = None
        self.confirm_discovery_modal: bool = False
        self.discovery_modal_buttons: Dict[str, pygame.Rect] = {}
        self.pending_discovery_offer: Optional[Dict[str, Any]] = None

        self.active_tool: str = "select"
        self.selected_ids: Set[str] = set()
        self.clipboard: List[dict] = []

        self.dragging_selection: bool = False
        self.drag_moved: bool = False
        self.drag_anchor_logical: Tuple[float, float] = (0.0, 0.0)
        self.drag_anchor_screen: Tuple[int, int] = (0, 0)
        self.drag_initial_positions: Dict[str, Tuple[Any, Any]] = {}
        self._group_rot_session: Optional[Dict[str, Any]] = None
        self._shift_arrow_repeat_ts: float = 0.0
        self._shift_arrow_moved_during_hold: bool = False

        self.dragging_track_end: Optional[Tuple[str, int, Tuple[float, float]]] = None
        self.track_end_drag_curr_logical: Tuple[float, float] = (0.0, 0.0)
        self.track_end_drag_start_screen: Tuple[int, int] = (0, 0)
        self.track_end_drag_moved: bool = False
        self._editor_open_snapshot: Optional[dict] = None

        self.box_selecting: bool = False
        self.box_start_screen: Tuple[int, int] = (0, 0)
        self.box_curr_screen: Tuple[int, int] = (0, 0)

        self.last_click_time: float = 0.0
        self.last_click_id: Optional[str] = None

        self.inplace_editor: Optional[InPlaceElementEditor] = None
        self.last_editor_panel_pos: Optional[Tuple[int, int]] = load_creator_editor_panel_pos(self.creator_state_filepath)
        self.file_prompt_mode: Optional[str] = None
        self.file_prompt_buffer: str = ""
        self.file_prompt_suggestions: List[str] = []
        self.file_prompt_selected_idx: int = -1
        self.file_prompt_suggestion_rects: List[Tuple[pygame.Rect, str]] = []
        self.file_prompt_browse_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self._last_suggest_mode: Optional[Any] = None
        self._file_prompt_last_click_cand: Optional[str] = None
        self._file_prompt_last_click_ts: float = 0.0

        self.verification_issues: List[Tuple[str, str]] = []
        self.show_verification_panel: bool = False
        self.verification_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.verification_issue_rects: List[Tuple[pygame.Rect, str, str, List[str]]] = []
        self.hovered_verification_issue: Optional[Tuple[pygame.Rect, str, str, List[str]]] = None
        self.verification_highlight_elems: List[str] = []
        self.verification_highlight_until: float = 0.0
        self.verification_highlight_sev: str = "ERROR"

        self.hud_buttons: Dict[str, pygame.Rect] = {}
        self.hud_bar_height: int = 50

        # Train Assignment Dialog & Scroller Interaction State
        self.train_assign_active: bool = False
        self.train_assign_trn_key: Optional[str] = None
        self.train_assign_active_field: str = "assigned_id"
        self.train_assign_buffers: Dict[str, str] = {"assigned_id": "", "assigned_name": ""}
        self._train_scroller_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self._train_scroller_del_rects: List[Tuple[pygame.Rect, str]] = []
        self._train_board_scroll_offset: int = 0
        self._train_board_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self._train_board_sort_rects: List[Tuple[pygame.Rect, str]] = []
        self._train_board_btn_rects: Dict[str, pygame.Rect] = {}
        self._train_board_sort_col: Optional[str] = None
        self._train_board_sort_desc: bool = False
        self._train_board_avail_rows: int = 8
        self._train_board_total_items: int = 0
        self._last_engine_eval_ts: float = 0.0

        self.crank_engine()
        if layout_filepath and os.path.exists(layout_filepath):
            self._check_and_offer_layout_discovery(layout_filepath)

    def _is_banc_connection_configured(self) -> bool:
        """Returns True if Banc client configuration and client parameters are configured and valid."""
        client = getattr(self, "banc_client", None)
        if not mosfet_client.is_valid_banc_client(client):
            return False
        factory_fn = getattr(mosfet_client, "create_banc_client_from_config", None)
        if getattr(factory_fn, "_is_default_impl", False):
            return mosfet_client.has_valid_banc_config(getattr(self, "banc_config_path", None), prefer_section="creator")
        return True

    @staticmethod
    def _load_thanks_text(layout_filepath: str) -> str:
        dirs = [
            os.path.dirname(os.path.abspath(layout_filepath)) if layout_filepath else os.getcwd(),
            os.getcwd(),
            os.path.join(os.getcwd(), "config"),
        ]
        for d in dirs:
            p = os.path.join(d, "thanks.txt")
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        return f.read().strip()
                except Exception:
                    pass
        return ""

    @staticmethod
    def _wrap_splash_thanks_text(raw_text: str, font: pygame.font.Font, max_width_px: int) -> List[str]:
        if not raw_text:
            return []
        lines: List[str] = []
        for raw_para in str(raw_text).splitlines():
            para = raw_para.strip()
            if not para:
                continue
            words = para.split()
            if not words:
                continue
            cur = []
            for word in words:
                test_str = (" ".join(cur + [word])) if cur else word
                if font.size(test_str)[0] <= max_width_px:
                    cur.append(word)
                else:
                    if cur:
                        lines.append(" ".join(cur))
                        cur = [word]
                    else:
                        lines.append(word)
                        cur = []
            if cur:
                lines.append(" ".join(cur))
        return lines

    def _draw_startup_splash(self, message: str, progress: float = 0.5):
        pygame.event.pump()
        self.screen.fill(COLOR_BG)
        self.draw_grid_static()

        font_thanks = getattr(self, "font_splash_thanks", self.font_md)
        card_w = 820
        box_inner_max_w = card_w - 72 - 32
        raw_thanks = getattr(self, "thanks_text", "")
        thanks_lines = self._wrap_splash_thanks_text(raw_thanks, font_thanks, box_inner_max_w)
        line_height = 24
        extra_h = max(54, len(thanks_lines) * line_height + 22) if thanks_lines else 0
        card_h = 240 + extra_h
        cx = (self.width - card_w) // 2
        cy = (self.height - card_h) // 2

        card = pygame.Surface((card_w, card_h), pygame.SRCALPHA)
        card.fill((20, 28, 40, 248))
        pygame.draw.rect(card, COLOR_SELECT_RING, (0, 0, card_w, card_h), 2, border_radius=10)
        self.screen.blit(card, (cx, cy))

        title = self.font_xl.render(f"Welcome to ApexBOSCreator {CREATOR_VERSION}", True, COLOR_EDIT_ACCENT)
        sub = self.font_md.render("Railroad Dispatcher Layout Authoring & Verification Studio", True, COLOR_TEXT)
        copy_txt = self.font_sm_bold.render("Copyright by AB  |  Licensed under the MIT License", True, COLOR_OK_GREEN)

        self.screen.blit(title, (cx + (card_w - title.get_width()) // 2, cy + 24))
        self.screen.blit(sub, (cx + (card_w - sub.get_width()) // 2, cy + 62))
        self.screen.blit(copy_txt, (cx + (card_w - copy_txt.get_width()) // 2, cy + 92))

        msg_surf = self.font_md.render(message, True, COLOR_TEXT)
        if thanks_lines:
            box_rect = pygame.Rect(cx + 36, cy + 120, card_w - 72, extra_h - 10)
            pygame.draw.rect(self.screen, (14, 20, 30), box_rect, border_radius=6)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, box_rect, 1, border_radius=6)
            for idx, tline in enumerate(thanks_lines):
                ts = font_thanks.render(tline, True, COLOR_LANDMARK)
                self.screen.blit(ts, (box_rect.x + (box_rect.width - ts.get_width()) // 2, box_rect.y + 10 + idx * line_height))
        msg_y = cy + 130 + extra_h
        self.screen.blit(msg_surf, (cx + (card_w - msg_surf.get_width()) // 2, msg_y))
        bar_w, bar_h = card_w - 100, 18
        bar_x, bar_y = cx + 50, msg_y + 32
        pygame.draw.rect(self.screen, (12, 16, 24), (bar_x, bar_y, bar_w, bar_h), border_radius=5)
        fill_w = max(4, int(bar_w * max(0.0, min(1.0, progress))))
        pygame.draw.rect(self.screen, COLOR_SELECT_RING, (bar_x, bar_y, fill_w, bar_h), border_radius=5)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, (bar_x, bar_y, bar_w, bar_h), 1, border_radius=5)

        pygame.display.flip()

    def draw_grid_static(self):
        step = int(LOGICAL_GRID_SCALE)
        for x in range(0, self.width, step):
            pygame.draw.line(self.screen, COLOR_GRID_MINOR, (x, 0), (x, self.height), 1)
        for y in range(0, self.height, step):
            pygame.draw.line(self.screen, COLOR_GRID_MINOR, (0, y), (self.width, y), 1)

    def draw_grid(self):
        step_world = LOGICAL_GRID_SCALE * self.zoom
        if step_world < 8:
            return
        gkey = (self.width, self.height, int(self.cam_x), int(self.cam_y), round(self.zoom, 4))
        if getattr(self, "_grid_cache_key", None) != gkey or getattr(self, "_grid_cache_surf", None) is None:
            gsurf = pygame.Surface((self.width, self.height))
            gsurf.fill(COLOR_BG)
            start_x = int(self.cam_x % step_world)
            start_y = int(self.cam_y % step_world)
            step_i = max(1, int(step_world))
            for x in range(start_x, self.width, step_i):
                lx = round((x - self.cam_x) / step_world)
                col = COLOR_GRID_MAJOR if (lx % 5 == 0) else COLOR_GRID_MINOR
                pygame.draw.line(gsurf, col, (x, 0), (x, self.height), 1)
            for y in range(start_y, self.height, step_i):
                ly = round((y - self.cam_y) / step_world)
                col = COLOR_GRID_MAJOR if (ly % 5 == 0) else COLOR_GRID_MINOR
                pygame.draw.line(gsurf, col, (0, y), (self.width, y), 1)
            self._grid_cache_key = gkey
            self._grid_cache_surf = gsurf
        self.screen.blit(self._grid_cache_surf, (0, 0))

    def _capture_snapshot(self) -> dict:
        return {
            "layout_filepath": self.layout_filepath,
            "elements": [copy.deepcopy(el.to_config_dict()) for el in self.engine.elements.values()],
        }

    def _restore_snapshot(self, snapshot: Any):
        self.engine.elements.clear()
        if isinstance(snapshot, dict):
            elements_list = snapshot.get("elements", [])
            self.layout_filepath = snapshot.get("layout_filepath", self.layout_filepath)
            if hasattr(self.engine, "layout_filepath"):
                self.engine.layout_filepath = self.layout_filepath
            if hasattr(self.engine, "layout_filename"):
                self.engine.layout_filename = os.path.basename(self.layout_filepath) if self.layout_filepath else ""
        else:
            elements_list = snapshot

        type_map = {
            "track": TrackSegment, "turnout": Turnout, "signal": Signal, "crossing": Crossing,
            "base": BaseRadio, "track_jump": TrackJump, "ptc_datetime": PTCDateTime,
            "date_time": PTCDateTime, "datetime": PTCDateTime, "packet_scroller": DisplayElement,
            "address_table": DisplayElement, "train_scroller": DisplayElement, "chat": DisplayElement, "emp_panel": DisplayElement, "special_locos_panel": DisplayElement,
            "station": DisplayElement, "bridge": DisplayElement, "diamond": DisplayElement, "label": DisplayElement,
        }
        for item in copy.deepcopy(elements_list):
            cls = type_map.get(item["elem_type"], DisplayElement)
            if item.get("gps"): item["gps"] = tuple(item["gps"])
            valid_keys = {f.name for f in dataclasses.fields(cls) if f.init}
            filtered = {k: v for k, v in item.items() if k in valid_keys}
            self.engine.elements[item["id"]] = cls(**filtered)
        self._sync_monotonic_counters()
        self.selected_ids = {sid for sid in self.selected_ids if sid in self.engine.elements}
        self.crank_engine()

    def push_undo_state(self, action_desc: str = ""):
        self.undo_stack.append(self._capture_snapshot())
        self.redo_stack.clear()
        self.dirty = True
        if action_desc: self.status_toast = action_desc

    def undo(self):
        if not self.undo_stack: return
        self._group_rot_session = None
        self.redo_stack.append(self._capture_snapshot())
        prev_snap = self.undo_stack.pop()
        self._restore_snapshot(prev_snap)
        self.dirty = True
        self.status_toast = f"Undo performed ({len(self.undo_stack)} undo steps remaining)."

    def redo(self):
        if not self.redo_stack: return
        self._group_rot_session = None
        self.undo_stack.append(self._capture_snapshot())
        next_snap = self.redo_stack.pop()
        self._restore_snapshot(next_snap)
        self.dirty = True
        self.status_toast = f"Redo performed ({len(self.redo_stack)} redo steps remaining)."

    def _sync_monotonic_counters(self):
        for eid, el in self.engine.elements.items():
            pref = SHORT_ID_PREFIX.get(el.elem_type, "E")
            m = re.match(rf"^{re.escape(pref)}_?(\d+)$", eid, re.IGNORECASE)
            if m:
                num = int(m.group(1))
                if num >= self._monotonic_counters.get(el.elem_type, 1):
                    self._monotonic_counters[el.elem_type] = num + 1

    def _generate_unique_id(self, elem_type: str) -> str:
        pref = SHORT_ID_PREFIX.get(elem_type, "E")
        idx = self._monotonic_counters.get(elem_type, 1)
        while f"{pref}{idx}" in self.engine.elements:
            idx += 1
        self._monotonic_counters[elem_type] = idx + 1
        return f"{pref}{idx}"

    def logical_to_screen(self, lx: float, ly: float) -> Tuple[int, int]:
        s = LOGICAL_GRID_SCALE * self.zoom
        return int(lx * s + self.cam_x), int(ly * s + self.cam_y)

    def screen_to_logical(self, sx: int, sy: int) -> Tuple[float, float]:
        wx = (sx - self.cam_x) / self.zoom
        wy = (sy - self.cam_y) / self.zoom
        return wx / LOGICAL_GRID_SCALE, wy / LOGICAL_GRID_SCALE

    def _get_adjusted_font(self, base_size: int, font_delta: int = 0, bold: bool = False):
        """Returns a cached font whose pixel size is adjusted by `font_delta` relative to `base_size`."""
        sz = max(5, min(72, int(base_size) + int(font_delta)))
        key = (sz, bool(bold))
        if not hasattr(self, "_elem_label_font_cache"):
            self._elem_label_font_cache = {}
        if key not in self._elem_label_font_cache:
            self._elem_label_font_cache[key] = _CachedFont(
                _safe_sysfont(pygame, "Consolas,DejaVu Sans Mono,monospace", sz, bold=bold)
            )
        return self._elem_label_font_cache[key]

    def _get_element_label_font(self, bold: bool = False, font_delta: int = 0) -> pygame.font.Font:
        """Returns a reduced, zoom-scaled font (clamped to [7, 14] before <fn+-N> delta) for track, signal, and turnout names."""
        base_sz = max(7, min(14, int(round(9.0 * self.zoom))))
        return self._get_adjusted_font(base_sz, font_delta=font_delta, bold=bold)

    def _get_label_rect(self, sx: int, sy: int, w: int, h: int, pos: str, offset: int) -> Tuple[int, int]:
        p = str(pos).lower()
        if p == "bottom": return (sx - w // 2, sy + offset)
        if p == "left": return (sx - offset - w, sy - h // 2)
        if p == "right": return (sx + offset, sy - h // 2)
        return (sx - w // 2, sy - offset - h)

    def zoom_at_cursor(self, mouse_pos: Tuple[int, int], factor: float):
        mx, my = mouse_pos
        wx = (mx - self.cam_x) / self.zoom
        wy = (my - self.cam_y) / self.zoom
        new_zoom = max(self.min_zoom, min(self.max_zoom, self.zoom * factor))
        if abs(new_zoom - self.zoom) > 1e-4:
            self.zoom = new_zoom
            self.cam_x = mx - wx * self.zoom
            self.cam_y = my - wy * self.zoom

    def center_view_on_layout(self):
        """Centers the camera view to the center-of-mass (centroid) of all layout elements."""
        candidates = [
            el for el in self.engine.elements.values()
            if getattr(el, "elem_type", "") not in SYSTEM_LIST_TYPES
        ]
        if not candidates and self.engine.elements:
            candidates = list(self.engine.elements.values())
        if not candidates:
            self.cam_x = 55.0
            self.cam_y = 80.0
            return

        pts = []
        for el in candidates:
            if getattr(el, "elem_type", "") == "track":
                p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                pts.append(p0)
                pts.append(p1)
            else:
                pts.append((float(el.x), float(el.y)))

        if not pts:
            pts = [(float(el.x), float(el.y)) for el in candidates]

        cx = sum(p[0] for p in pts) / float(len(pts))
        cy = sum(p[1] for p in pts) / float(len(pts))

        target_sx = self.width / 2.0
        target_sy = self.height / 2.0
        wx = cx * LOGICAL_GRID_SCALE
        wy = cy * LOGICAL_GRID_SCALE
        self.cam_x = target_sx - wx * self.zoom
        self.cam_y = target_sy - wy * self.zoom

    def reset_camera(self):
        self.zoom = 1.0
        self.center_view_on_layout()
        self.status_toast = "Camera reset to layout center-mass"

    def get_active_ref_gps(self, element: Optional[BaseElement] = None) -> Optional[Tuple[float, float]]:
        if element is not None:
            eg = _parse_wiu_gps(getattr(element, "gps", None))
            if eg is not None:
                return eg
        if getattr(self, "gps_specified", False):
            sg = _parse_wiu_gps(getattr(self, "specified_gps", None))
            if sg is not None:
                return sg
        mg = _parse_wiu_gps(getattr(self, "last_map_picked_gps", None))
        if mg is not None:
            return mg
        return None

    def _reset_last_added_defaults(self):
        self.last_added_defaults = {
            "has_added": False,
            "wiu_id": None,
            "railroads": "",
            "subdivisions": "",
            "ctc_id": "",
        }

    def _remember_last_added_defaults(self, el: BaseElement):
        """Remembers WIU ID, Railroads, Subdivisions, and CTC ID from the last added layout element."""
        if not el or getattr(el, "elem_type", "") in SYSTEM_LIST_TYPES:
            return
        d = self.last_added_defaults
        d["has_added"] = True
        wid = getattr(el, "wiu_id", None)
        if wid is not None:
            try:
                d["wiu_id"] = int(wid)
            except (ValueError, TypeError):
                pass
        if isinstance(el, TrackSegment):
            rr_s = str(getattr(el, "railroads", "") or "").strip()
            sub_s = str(getattr(el, "subdivisions", "") or "").strip()
            if rr_s:
                d["railroads"] = rr_s
            if sub_s:
                d["subdivisions"] = sub_s
        ctc_s = str(getattr(el, "ctc_id", "") or "").strip()
        if ctc_s:
            d["ctc_id"] = ctc_s

    def create_element_at(self, elem_type: str, lx: int, ly: int, screen_pos: Tuple[int, int], initial_gps: Optional[Tuple[float, float]] = None, auto_connect: bool = True):
        self.push_undo_state()
        new_id = self._generate_unique_id(elem_type)

        # Auto-fill WIU ID, RR, Subdivision, and CTC ID ONLY from the last added layout element
        # (if applicable and known). If no element has been added yet, leave these fields blank.
        has_added = bool(self.last_added_defaults.get("has_added"))
        def_wiu = self.last_added_defaults.get("wiu_id") if has_added else None
        def_rr = (self.last_added_defaults.get("railroads") or "") if has_added else ""
        def_sub = (self.last_added_defaults.get("subdivisions") or "") if has_added else ""
        def_ctc = (self.last_added_defaults.get("ctc_id") or "") if has_added else ""

        if elem_type == "track":
            el = TrackSegment(
                id=new_id, elem_type="track", x=lx, y=ly, label="",
                orientation="E-W", length_miles=0.5,
                wiu_id=def_wiu, railroads=def_rr, subdivisions=def_sub, ctc_id=def_ctc,
            )
        elif elem_type == "turnout":
            el = Turnout(
                id=new_id, elem_type="turnout", x=lx, y=ly, label="",
                wiu_id=def_wiu, cmd_bit_offset=None, ctc_id=def_ctc,
            )
        elif elem_type == "signal":
            el = Signal(
                id=new_id, elem_type="signal", x=lx, y=ly, label="",
                wiu_id=def_wiu, sig_bit_offset=None, position="top", direction="E", ctc_id=def_ctc,
            )
            el._signal_val = 24; el._raw_aspect_str = "green"; el._lamp_aspect = "green"
        elif elem_type == "crossing":
            el = Crossing(id=new_id, elem_type="crossing", x=lx, y=ly, label="")
        elif elem_type == "base":
            el = BaseRadio(id=new_id, elem_type="base", x=lx, y=ly, label="", channel=1)
        elif elem_type == "track_jump":
            letter_counts: Dict[str, List[TrackJump]] = {}
            for existing in self.engine.elements.values():
                if isinstance(existing, TrackJump):
                    ltr = (existing.letter or "A").strip().upper()
                    letter_counts.setdefault(ltr, []).append(existing)
            chosen_letter = None
            partner_jump: Optional[TrackJump] = None
            for ltr in sorted(letter_counts.keys()):
                if len(letter_counts[ltr]) == 1:
                    chosen_letter = ltr
                    partner_jump = letter_counts[ltr][0]
                    break
            if not chosen_letter:
                for i in range(26):
                    cand_ltr = chr(ord("A") + i)
                    if cand_ltr not in letter_counts:
                        chosen_letter = cand_ltr
                        break
                if not chosen_letter:
                    chosen_letter = "A"
            paired_id = partner_jump.id if partner_jump else ""
            el = TrackJump(id=new_id, elem_type="track_jump", x=lx, y=ly, label="", letter=chosen_letter, paired_jump_id=paired_id, direction="E")
            if partner_jump:
                partner_jump.paired_jump_id = new_id
        elif elem_type in SYSTEM_LIST_TYPES:
            def_w, def_h = SYSTEM_LIST_DEFAULT_SIZE.get(elem_type, (430, 150))
            def_rows = "12" if elem_type in ("chat", "emp_panel") else "10"
            el = DisplayElement(id=new_id, elem_type=elem_type, x=lx, y=ly, label="", extra_info=def_rows, width=def_w, height=def_h)
        elif elem_type == "ptc_datetime":
            el = PTCDateTime(id=new_id, elem_type="ptc_datetime", x=lx, y=ly, label="PTC Clock", width=240, height=50, wiu_id=def_wiu)
        else:
            el = DisplayElement(id=new_id, elem_type=elem_type, x=lx, y=ly, label="")

        if initial_gps:
            el.gps = (float(initial_gps[0]), float(initial_gps[1]))
            self.last_selected_gps = el.gps

        self.engine.elements[new_id] = el
        if elem_type not in SYSTEM_LIST_TYPES and auto_connect:
            LayoutTopologyAssistant.auto_suggest_connections(el, self.engine.elements)
        self.crank_engine()
        self.last_placed_element_id = new_id

        self._clear_canvas_interaction_state()
        self._editor_open_snapshot = None
        self.selected_ids = {new_id}
        self._open_inplace_editor(
            element=el,
            screen_pos=screen_pos,
            is_newly_created=True,
            on_applied_cb=self._remember_last_added_defaults,
            ctc_prepopulated=bool(def_ctc),
        )
        self.status_toast = f"Placed {elem_type} '{new_id}' at ({lx}, {ly})."

    def _record_editor_panel_pos(self, px: int, py: int):
        """Remembers and persists where the user last dragged the element settings panel."""
        sw, sh = self.screen.get_size() if getattr(self, "screen", None) else (self.width, self.height)
        ed = getattr(self, "inplace_editor", None)
        pw = getattr(ed, "panel_w", 0) or 520
        ph = getattr(ed, "panel_h", 0) or 360
        min_y = max(56, getattr(self, "hud_bar_height", 50) + 6)
        cx = min(max(12, int(px)), max(12, sw - pw - 12))
        cy = min(max(min_y, int(py)), max(min_y, sh - ph - 42))
        self.last_editor_panel_pos = (cx, cy)
        save_creator_editor_panel_pos(
            self.last_editor_panel_pos,
            state_filepath=getattr(self, "creator_state_filepath", CREATOR_STATE_FILE),
            layout_filepath=getattr(self, "layout_filepath", None),
        )

    @staticmethod
    def _pointable_elem_types_for(edited_el: BaseElement) -> set:
        if isinstance(edited_el, TrackSegment):
            return {"track", "turnout", "track_jump"}
        if isinstance(edited_el, Turnout):
            return {"track", "turnout", "signal", "track_jump"}
        if isinstance(edited_el, Signal):
            return {"track", "turnout"}
        if isinstance(edited_el, Crossing):
            return {"track"}
        if isinstance(edited_el, TrackJump):
            return {"track", "turnout", "track_jump"}
        return {"track", "turnout", "signal", "crossing", "track_jump"}

    @staticmethod
    def _referenced_elem_ids_for(edited_el: BaseElement) -> set:
        refs = set()
        if isinstance(edited_el, TrackSegment):
            for nlist in (getattr(edited_el, "neighbors", None) or {}).values():
                refs.update(nlist or [])
            if getattr(edited_el, "parallel_track_id", ""):
                refs.add(edited_el.parallel_track_id)
        elif isinstance(edited_el, Turnout):
            for attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                v = getattr(edited_el, attr, "")
                if v:
                    refs.add(v)
            refs.update(getattr(edited_el, "guarded_by_signals", None) or [])
        elif isinstance(edited_el, Signal):
            for attr in ("protects_element", "rear_element"):
                v = getattr(edited_el, attr, "")
                if v:
                    refs.add(v)
        elif isinstance(edited_el, Crossing):
            refs.update(getattr(edited_el, "monitored_tracks", None) or [])
        elif isinstance(edited_el, TrackJump):
            for attr in ("connected_element", "paired_jump_id"):
                v = getattr(edited_el, attr, "")
                if v:
                    refs.add(v)
        return refs

    def _element_screen_sample_rects(self, el: BaseElement) -> List[pygame.Rect]:
        """Returns screen-space sample rects representing an element's clickable footprint."""
        if isinstance(el, TrackSegment) or getattr(el, "elem_type", "") == "track":
            p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
            s0 = self.logical_to_screen(p0[0], p0[1])
            s1 = self.logical_to_screen(p1[0], p1[1])
            rad = 16
            rects: List[pygame.Rect] = []
            for t in (0.0, 0.25, 0.5, 0.75, 1.0):
                rx = int(round(s0[0] + (s1[0] - s0[0]) * t))
                ry = int(round(s0[1] + (s1[1] - s0[1]) * t))
                rects.append(pygame.Rect(rx - rad, ry - rad, rad * 2, rad * 2))
            return rects
        ex, ey = self.logical_to_screen(float(el.x), float(el.y))
        rad = 20
        return [pygame.Rect(int(ex) - rad, int(ey) - rad, rad * 2, rad * 2)]

    def _compute_smart_editor_panel_pos(
        self,
        el: BaseElement,
        screen_pos: Tuple[int, int],
        panel_w: int,
        panel_h: int,
        sw: int,
        sh: int,
    ) -> Tuple[int, int]:
        """
        Positions the element settings panel close to `el` while avoiding covering `el`
        and potential layout elements that may be clicked/pointed during setup.
        """
        min_x = 12
        max_x = max(12, sw - panel_w - 12)
        min_y = max(56, getattr(self, "hud_bar_height", 50) + 6)
        max_y = max(min_y, sh - panel_h - 42)
        viewport = pygame.Rect(0, min_y - 20, sw, max(1, sh - (min_y - 20)))

        # Anchor bounding box around the edited element
        edited_rects = self._element_screen_sample_rects(el)
        el_rect = edited_rects[0].copy()
        for r in edited_rects[1:]:
            el_rect.union_ip(r)
        if not viewport.colliderect(el_rect):
            el_rect = pygame.Rect(int(screen_pos[0]) - 20, int(screen_pos[1]) - 20, 40, 40)
        ecx, ecy = el_rect.centerx, el_rect.centery

        pointable_types = self._pointable_elem_types_for(el)
        referenced_ids = self._referenced_elem_ids_for(el)

        # Build weighted screen obstacles
        obstacles: List[Tuple[List[pygame.Rect], float]] = []
        obstacles.append((edited_rects, 15.0))
        for oid, other in self.engine.elements.items():
            if oid == el.id:
                continue
            et = getattr(other, "elem_type", "")
            if et in SYSTEM_LIST_TYPES or et in ("ptc_datetime", "date_time", "datetime"):
                continue
            o_rects = self._element_screen_sample_rects(other)
            if not any(viewport.colliderect(r) for r in o_rects):
                continue
            # Shortest distance from other element to edited element center
            odist = min(math.hypot(r.centerx - ecx, r.centery - ecy) for r in o_rects)
            if oid in referenced_ids:
                weight = 9.0
            elif et in pointable_types:
                if odist <= 360.0:
                    weight = 8.0
                elif odist <= 650.0:
                    weight = 5.5
                else:
                    weight = 3.5
            else:
                weight = 1.5
            obstacles.append((o_rects, weight))

        # Generate candidate top-left positions: near edited element first, plus coarse screen grid
        raw_candidates: List[Tuple[int, int]] = []
        for gap in (24, 56, 110):
            # Cardinal centered
            raw_candidates.append((ecx - panel_w // 2, el_rect.bottom + gap))
            raw_candidates.append((ecx - panel_w // 2, el_rect.top - gap - panel_h))
            raw_candidates.append((el_rect.right + gap, ecy - panel_h // 2))
            raw_candidates.append((el_rect.left - gap - panel_w, ecy - panel_h // 2))
            # Aligned edges above / below
            raw_candidates.append((el_rect.left, el_rect.bottom + gap))
            raw_candidates.append((el_rect.right - panel_w, el_rect.bottom + gap))
            raw_candidates.append((el_rect.left, el_rect.top - gap - panel_h))
            raw_candidates.append((el_rect.right - panel_w, el_rect.top - gap - panel_h))
            # Diagonal corners
            raw_candidates.append((el_rect.right + gap, el_rect.bottom + gap))
            raw_candidates.append((el_rect.left - gap - panel_w, el_rect.bottom + gap))
            raw_candidates.append((el_rect.right + gap, el_rect.top - gap - panel_h))
            raw_candidates.append((el_rect.left - gap - panel_w, el_rect.top - gap - panel_h))

        # Tight-hug candidates just outside the nearby pointable cluster (within 360px)
        cluster_rect = el_rect.copy()
        for o_rects, weight in obstacles[1:]:
            if weight >= 5.0:
                for r in o_rects:
                    if math.hypot(r.centerx - ecx, r.centery - ecy) <= 360.0:
                        cluster_rect.union_ip(r)
        for gap in (20, 44):
            raw_candidates.append((ecx - panel_w // 2, cluster_rect.bottom + gap))
            raw_candidates.append((ecx - panel_w // 2, cluster_rect.top - gap - panel_h))
            raw_candidates.append((cluster_rect.right + gap, ecy - panel_h // 2))
            raw_candidates.append((cluster_rect.left - gap - panel_w, ecy - panel_h // 2))

        # Coarse fallback grid across the viewport in case immediate neighborhood is dense
        gx_steps = 5
        gy_steps = 4
        for ix in range(gx_steps):
            cx = min_x + int((max_x - min_x) * (ix / max(1, gx_steps - 1)))
            for iy in range(gy_steps):
                cy = min_y + int((max_y - min_y) * (iy / max(1, gy_steps - 1)))
                raw_candidates.append((cx, cy))

        # Clamp and deduplicate candidates
        seen = set()
        candidates: List[Tuple[int, int]] = []
        for cx, cy in raw_candidates:
            ccx = min(max(min_x, int(cx)), max_x)
            ccy = min(max(min_y, int(cy)), max_y)
            key = (ccx // 4, ccy // 4)
            if key not in seen:
                seen.add(key)
                candidates.append((ccx, ccy))

        best_pos = (
            min(max(min_x, int(screen_pos[0]) + 30), max_x),
            min(max(min_y, int(screen_pos[1]) + 15), max_y),
        )
        best_score = float("inf")
        for cx, cy in candidates:
            cand_rect = pygame.Rect(cx, cy, panel_w, panel_h)
            overlap_score = 0.0
            for o_rects, weight in obstacles:
                hits = 0
                for r in o_rects:
                    if cand_rect.colliderect(r):
                        hits += 1
                if hits > 0:
                    frac = hits / float(len(o_rects))
                    overlap_score += weight * (1.0 + 2.0 * frac)
                    if hits == len(o_rects):
                        overlap_score += weight * 3.0
            dx = max(0, cand_rect.left - ecx, ecx - cand_rect.right)
            dy = max(0, cand_rect.top - ecy, ecy - cand_rect.bottom)
            edge_dist = math.hypot(dx, dy)
            center_dist = math.hypot(cand_rect.centerx - ecx, cand_rect.centery - ecy)
            score = overlap_score + (edge_dist / 80.0) + (center_dist / 800.0)
            if score < best_score:
                best_score = score
                best_pos = (cx, cy)
        return best_pos

    def _open_inplace_editor(
        self,
        element: BaseElement,
        screen_pos: Tuple[int, int],
        is_newly_created: bool = False,
        on_applied_cb: Optional[Callable[[BaseElement], None]] = None,
        ctc_prepopulated: bool = False,
    ):
        self.inplace_editor = InPlaceElementEditor(
            element=element,
            screen_pos=screen_pos,
            all_elements=self.engine.elements,
            wiu_cache=self.wiu_cache,
            get_last_gps_cb=lambda: self.last_selected_gps,
            set_last_gps_cb=self._update_last_selected_gps,
            default_radius=self.default_radius,
            is_newly_created=is_newly_created,
            get_ref_gps_cb=lambda el_ref=element: self.get_active_ref_gps(el_ref),
            on_applied_cb=on_applied_cb,
            ctc_prepopulated=ctc_prepopulated,
            initial_panel_pos=getattr(self, "last_editor_panel_pos", None),
            smart_pos_cb=lambda pw, ph, sw, sh, el_ref=element, sp=screen_pos: self._compute_smart_editor_panel_pos(
                el_ref, sp, pw, ph, sw, sh
            ),
            get_reusable_last_gps_cb=self._get_reusable_last_gps,
        )

    def _get_reusable_last_gps(self) -> Optional[Tuple[float, float]]:
        """Returns the last picked/entered GPS suitable for 1-click 'Use Last GPS', or None if unknown."""
        for cand in (
            getattr(self, "last_map_picked_gps", None),
            getattr(self, "specified_gps", None) if getattr(self, "gps_specified", False) else None,
        ):
            parsed = _parse_wiu_gps(cand)
            if parsed is not None:
                return parsed
        last_sel = _parse_wiu_gps(getattr(self, "last_selected_gps", None))
        if last_sel is not None and last_sel != (33.0522, -110.2400):
            return last_sel
        return None

    def _record_last_gps_pick(
        self,
        lat: float,
        lon: float,
        zoom: Optional[int] = None,
    ):
        """Remembers and persists the last picked GPS coordinate and map zoom level."""
        parsed_g = _parse_wiu_gps((lat, lon))
        if parsed_g is not None:
            self.last_map_picked_gps = parsed_g
            self.last_selected_gps = parsed_g
            self.specified_gps = parsed_g
            self.gps_specified = True
        if zoom is not None:
            try:
                self.last_map_zoom = max(3, min(19, int(zoom)))
            except Exception:
                pass
        save_creator_last_gps_view(
            gps=self.last_map_picked_gps,
            zoom=self.last_map_zoom,
            state_filepath=getattr(self, "creator_state_filepath", CREATOR_STATE_FILE),
            layout_filepath=getattr(self, "layout_filepath", None),
        )

    def _apply_last_gps_to_editor(self) -> bool:
        """Applies the last picked GPS coordinate directly to the active element settings panel."""
        if not self.inplace_editor:
            return False
        last_gps = self._get_reusable_last_gps()
        if last_gps is None:
            msg = "No previous GPS recorded yet. Pick a GPS on the map first."
            self.inplace_editor.validation_error = msg
            self.status_toast = msg
            return False
        lat_v, lon_v = last_gps
        self.inplace_editor.apply_picked_gps(lat_v, lon_v)
        self.status_toast = f"Applied last GPS ({lat_v:.6f}, {lon_v:.6f}) to '{self.inplace_editor.element.id}'."
        return True

    def _update_last_selected_gps(self, gps_pair: Tuple[float, float]):
        parsed_g = _parse_wiu_gps(gps_pair)
        if parsed_g is not None:
            self.last_selected_gps = parsed_g
            self.last_map_picked_gps = parsed_g
            self.specified_gps = parsed_g
            self.gps_specified = True
            save_creator_last_gps_view(
                gps=self.last_map_picked_gps,
                zoom=getattr(self, "last_map_zoom", None),
                state_filepath=getattr(self, "creator_state_filepath", CREATOR_STATE_FILE),
                layout_filepath=getattr(self, "layout_filepath", None),
            )

    def _clear_canvas_interaction_state(self):
        """Resets all transient canvas drag/selection/pan state so modal open/close never moves elements."""
        self.dragging_selection = False
        self.drag_moved = False
        self.drag_initial_positions = {}
        self.dragging_track_end = None
        self.track_end_drag_moved = False
        self.box_selecting = False
        self.is_panning = False

    def _cancel_inplace_editor(self):
        """Closes the Details/Configuration panel without modifying the element's position or attributes."""
        ed = self.inplace_editor
        if not ed:
            return
        if ed.is_newly_created:
            self.engine.elements.pop(ed.element.id, None)
            self.selected_ids.discard(ed.element.id)
            if self.undo_stack:
                self.undo_stack.pop()
            self.status_toast = f"Cancelled creation of '{ed.element.id}'."
        else:
            snap = getattr(self, "_editor_open_snapshot", None)
            if snap is not None:
                self._restore_snapshot(snap)
                if self.undo_stack:
                    self.undo_stack.pop()
                self.crank_engine()
        self.inplace_editor = None
        self._editor_open_snapshot = None
        self._clear_canvas_interaction_state()

    def _apply_track_endpoint_drag(self, trk: TrackSegment, fixed_pt: Tuple[float, float], drag_pt: Tuple[float, float], finalize_subdivision: bool = False):
        pts = LayoutTopologyAssistant.compute_45deg_polyline(fixed_pt, drag_pt)
        p_start, p_mid = pts[0], pts[1]
        dx1, dy1 = p_mid[0] - p_start[0], p_mid[1] - p_start[1]
        dist1 = max(0.8, math.hypot(dx1, dy1))

        mid_x = round(((p_start[0] + p_mid[0]) / 2.0) * 2.0) / 2.0
        mid_y = round(((p_start[1] + p_mid[1]) / 2.0) * 2.0) / 2.0
        trk.x = int(mid_x) if mid_x.is_integer() else mid_x
        trk.y = int(mid_y) if mid_y.is_integer() else mid_y
        trk.orientation = LayoutTopologyAssistant.vector_to_track_orientation(dx1, dy1)
        trk.length_miles = max(0.1, round(dist1 / LayoutTopologyAssistant.LOGICAL_UNITS_PER_MILE, 2))

        if finalize_subdivision and len(pts) == 3:
            p_end = pts[2]
            dx2, dy2 = p_end[0] - p_mid[0], p_end[1] - p_mid[1]
            dist2 = math.hypot(dx2, dy2)
            if dist2 >= 1.5:
                new_id = self._generate_unique_id("track")
                mx2 = round(((p_mid[0] + p_end[0]) / 2.0) * 2.0) / 2.0
                my2 = round(((p_mid[1] + p_end[1]) / 2.0) * 2.0) / 2.0
                cx2 = int(mx2) if mx2.is_integer() else mx2
                cy2 = int(my2) if my2.is_integer() else my2
                orient2 = LayoutTopologyAssistant.vector_to_track_orientation(dx2, dy2)
                len_mi2 = max(0.1, round(dist2 / LayoutTopologyAssistant.LOGICAL_UNITS_PER_MILE, 2))
                cdir = LayoutTopologyAssistant.vector_to_compass(dx2, dy2)
                opp_dir = OPPOSITE_DIR[cdir]

                sec2 = TrackSegment(id=new_id, elem_type="track", x=cx2, y=cy2, label="", orientation=orient2, length_miles=len_mi2, neighbors={opp_dir: [trk.id]})
                trk.neighbors.setdefault(cdir, [])
                if new_id not in trk.neighbors[cdir]: trk.neighbors[cdir].append(new_id)

                self.engine.elements[new_id] = sec2
                LayoutTopologyAssistant.auto_suggest_connections(sec2, self.engine.elements)
                self.status_toast = f"Adjusted '{trk.id}' ({trk.length_miles}mi {trk.orientation}) & added 45° section '{new_id}'."
                return

        if finalize_subdivision:
            LayoutTopologyAssistant.auto_suggest_connections(trk, self.engine.elements)
            self.status_toast = f"Updated '{trk.id}' length to {trk.length_miles} mi ({trk.orientation})."

    def copy_selected(self):
        if not self.selected_ids:
            self.status_toast = "Nothing selected to copy."
            return
        self.clipboard = [copy.deepcopy(self.engine.elements[eid].to_config_dict()) for eid in self.selected_ids if eid in self.engine.elements]
        self.status_toast = f"Copied {len(self.clipboard)} element(s)."

    def paste_clipboard(self):
        if not self.clipboard: return
        self.push_undo_state()
        id_remap: Dict[str, str] = {}
        new_configs: List[dict] = []
        for item in self.clipboard:
            old_id = item["id"]
            new_id = self._generate_unique_id(item["elem_type"])
            self.engine.elements[new_id] = DisplayElement(id=new_id, elem_type="label", x=0, y=0)
            id_remap[old_id] = new_id
            c_item = copy.deepcopy(item)
            c_item["id"] = new_id
            px_val = float(c_item.get("x", 0)) + 3.0
            py_val = float(c_item.get("y", 0)) + 2.0
            c_item["x"] = int(px_val) if px_val.is_integer() else round(px_val, 4)
            c_item["y"] = int(py_val) if py_val.is_integer() else round(py_val, 4)
            new_configs.append(c_item)

        type_map = {"track": TrackSegment, "turnout": Turnout, "signal": Signal, "crossing": Crossing, "base": BaseRadio, "track_jump": TrackJump, "ptc_datetime": PTCDateTime, "date_time": PTCDateTime, "datetime": PTCDateTime}
        pasted_ids: Set[str] = set()
        for cfg in new_configs:
            if cfg["elem_type"] == "track" and "neighbors" in cfg:
                cfg["neighbors"] = {d: [id_remap.get(nid, nid) for nid in nlist] for d, nlist in cfg["neighbors"].items()}
            elif cfg["elem_type"] == "turnout":
                for k in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                    if cfg.get(k) in id_remap: cfg[k] = id_remap[cfg[k]]
            elif cfg["elem_type"] == "signal":
                for k in ("protects_element", "rear_element"):
                    if cfg.get(k) in id_remap: cfg[k] = id_remap[cfg[k]]
            elif cfg["elem_type"] == "track_jump":
                for k in ("connected_element", "paired_jump_id"):
                    if cfg.get(k) in id_remap: cfg[k] = id_remap[cfg[k]]

            cls = type_map.get(cfg["elem_type"], DisplayElement)
            if cfg.get("gps"): cfg["gps"] = tuple(cfg["gps"])
            valid_keys = {f.name for f in dataclasses.fields(cls) if f.init}
            filtered = {k: v for k, v in cfg.items() if k in valid_keys}
            self.engine.elements[cfg["id"]] = cls(**filtered)
            pasted_ids.add(cfg["id"])

        self.selected_ids = pasted_ids
        self.crank_engine()
        self.status_toast = f"Pasted {len(pasted_ids)} element(s)."

    def delete_selected(self):
        if not self.selected_ids: return
        self.push_undo_state()
        removed = list(self.selected_ids)
        for eid in removed: self.engine.elements.pop(eid, None)
        for el in self.engine.elements.values():
            if isinstance(el, TrackSegment):
                for d in list(el.neighbors.keys()): el.neighbors[d] = [x for x in el.neighbors[d] if x not in self.selected_ids]
                if el.parallel_track_id in self.selected_ids: el.parallel_track_id = None
            elif isinstance(el, Turnout):
                if el.common_neighbor in self.selected_ids: el.common_neighbor = ""
                if el.normal_neighbor in self.selected_ids: el.normal_neighbor = ""
                if el.reverse_neighbor in self.selected_ids: el.reverse_neighbor = ""
                el.guarded_by_signals = [x for x in el.guarded_by_signals if x not in self.selected_ids]
            elif isinstance(el, Signal):
                if el.protects_element in self.selected_ids: el.protects_element = ""
                if el.rear_element in self.selected_ids: el.rear_element = ""
            elif isinstance(el, Crossing):
                el.monitored_tracks = [x for x in el.monitored_tracks if x not in self.selected_ids]
            elif isinstance(el, TrackJump):
                if el.connected_element in self.selected_ids: el.connected_element = ""
                if el.paired_jump_id in self.selected_ids: el.paired_jump_id = ""
        self.selected_ids.clear()
        self.crank_engine()
        self.status_toast = f"Deleted {len(removed)} element(s)."

    def merge_layout_from_file(self, incoming_filepath: str):
        if not os.path.exists(incoming_filepath): return
        try:
            self.push_undo_state()
            with open(incoming_filepath, "r", encoding="utf-8") as f: data = json.load(f)
            type_map = {"track": TrackSegment, "turnout": Turnout, "signal": Signal, "crossing": Crossing, "base": BaseRadio, "track_jump": TrackJump, "ptc_datetime": PTCDateTime, "date_time": PTCDateTime, "datetime": PTCDateTime}
            added, discarded = 0, 0
            for item in data.get("elements", []):
                eid = item["id"]
                if eid in self.engine.elements:
                    discarded += 1
                    continue
                item_copy = dict(item)
                cls = type_map.get(item_copy["elem_type"], DisplayElement)
                if item_copy.get("gps"): item_copy["gps"] = tuple(item_copy["gps"])
                valid_keys = {f.name for f in dataclasses.fields(cls) if f.init}
                filtered = {k: v for k, v in item_copy.items() if k in valid_keys}
                new_el = cls(**filtered)
                self.engine.elements[eid] = new_el
                if new_el.wiu_id is not None:
                    self.wiu_cache.register_wiu(
                        new_el.wiu_id,
                        name=getattr(new_el, "label", ""),
                        gps=getattr(new_el, "gps", None),
                        ctc_addresses=getattr(new_el, "ctc_id", ""),
                    )
                added += 1
            self._sync_monotonic_counters()
            self.crank_engine()
            self.center_view_on_layout()
            self.status_toast = f"Merged '{incoming_filepath}': Added {added} new, discarded {discarded} duplicates."
        except Exception as exc:
            self.status_toast = f"[ERROR] Merge failed: {exc}"

    def prompt_save_fragment(self):
        os.makedirs(FRAGS_DIR, exist_ok=True)
        if not self.engine.elements:
            self.status_toast = "[ERROR] Layout has no elements to save as fragment."
            return
        if self.last_saved_frag_name:
            default_name = self.last_saved_frag_name
        else:
            existing_frags = [f for f in os.listdir(FRAGS_DIR) if f.lower().endswith(".json")]
            default_name = f"frag_{len(existing_frags) + 1}"
        self.file_prompt_mode = "save_frag"
        self.file_prompt_buffer = default_name
        sel_count = len(self.selected_ids) if self.selected_ids else len(self.engine.elements)
        scope = f"{sel_count} selected element(s)" if self.selected_ids else f"all {sel_count} element(s)"
        self.status_toast = f"Enter fragment name to save {scope} to '{FRAGS_DIR}'."

    def save_fragment(self, frag_name: str) -> Optional[Tuple[str, str]]:
        raw_input = (frag_name or "").strip()
        has_explicit_dir = bool(raw_input and (os.path.isabs(raw_input) or "/" in raw_input or "\\" in raw_input))
        if has_explicit_dir:
            expanded = os.path.abspath(os.path.expanduser(raw_input))
            target_dir = os.path.dirname(expanded) or FRAGS_DIR
            clean_name = os.path.basename(expanded)
        else:
            target_dir = FRAGS_DIR
            clean_name = os.path.basename(raw_input)

        os.makedirs(target_dir, exist_ok=True)
        if clean_name.lower().endswith(".json"):
            clean_name = clean_name[:-5]
        if not clean_name:
            clean_name = "frag_1"

        if self.selected_ids:
            target_elements = [self.engine.elements[eid] for eid in self.selected_ids if eid in self.engine.elements]
        else:
            target_elements = list(self.engine.elements.values())

        if not target_elements:
            self.status_toast = "[ERROR] No elements to save as fragment."
            return None

        json_path = os.path.join(target_dir, f"{clean_name}.json")
        png_path = os.path.join(target_dir, f"{clean_name}.png")

        frag_data = {
            "version": getattr(self.engine, "version", CREATOR_VERSION),
            "layout_filename": f"{clean_name}.json",
            "is_fragment": True,
            "elements": [el.to_config_dict() for el in target_elements],
        }

        try:
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(frag_data, f, indent=2)

            thumb_surf = render_fragment_thumbnail(target_elements, size=(220, 140))
            pygame.image.save(thumb_surf, png_path)

            self.last_saved_frag_name = clean_name
            loc_label = f"'{target_dir}'" if has_explicit_dir else "'frags/'"
            self.status_toast = f"Saved fragment '{clean_name}' ({len(target_elements)} elements) & thumbnail to {loc_label}."
            return (json_path, png_path)
        except Exception as exc:
            self.status_toast = f"[ERROR] Failed to save fragment '{clean_name}': {exc}"
            return None

    def open_frag_picker_modal(self):
        os.makedirs(FRAGS_DIR, exist_ok=True)
        self.frag_picker_modal = FragmentPickerModal(
            frags_dir=FRAGS_DIR,
            on_load_fragment_cb=self.load_and_merge_fragment,
            on_close_cb=self.close_frag_picker_modal,
        )

    def close_frag_picker_modal(self):
        self.frag_picker_modal = None

    def open_banc_coverage_modal(self):
        if not getattr(self, "banc_client", None):
            self.banc_client = mosfet_client.create_banc_client_from_config(getattr(self, "banc_config_path", None), prefer_section="creator")
        self.banc_coverage_modal = BancCoverageMapModal(
            tile_mgr=self.tile_map_mgr,
            client=self.banc_client,
            on_download_and_open_cb=self.request_open_layout_from_banc,
            on_upload_current_cb=self.upload_current_to_banc,
            on_close_cb=self.close_banc_coverage_modal,
        )

    def close_banc_coverage_modal(self):
        self.banc_coverage_modal = None

    def open_special_loco_modal(self, panel_el: Optional[BaseElement] = None):
        target_fp = resolve_global_special_locos_filepath()

        def _on_saved(saved_path: str, entries: List[dict]):
            if hasattr(self.engine, "special_loco_tracker"):
                self.engine.special_loco_tracker.reload(saved_path)
                self.engine.special_loco_tracker.index_layout_elements(self.engine.elements)
            self._notify_running_engine_special_locos_reload(saved_path)
            self.status_toast = f"Saved {len(entries)} special loco(s) -> '{os.path.basename(saved_path)}' (Global)."

        def _on_bound(bound_path: str):
            if hasattr(self.engine, "special_loco_tracker"):
                self.engine.special_loco_tracker.reload(bound_path)
                self.engine.special_loco_tracker.index_layout_elements(self.engine.elements)
            self._notify_running_engine_special_locos_reload(bound_path)

        self.special_loco_modal = SpecialLocoEditorModal(
            filepath=target_fp,
            on_saved_cb=_on_saved,
            on_file_bound_cb=_on_bound,
            on_close_cb=self.close_special_loco_modal,
        )

    def close_special_loco_modal(self):
        self.special_loco_modal = None

    def _notify_running_engine_special_locos_reload(self, filepath: str):
        """Best-effort async notification to a live DispatcherEngine on TCP 5008 to reload Special Locos."""
        host = "127.0.0.1"
        port = 5008
        for cfg_cand in ("config.json", os.path.join("config", "config.json")):
            if os.path.isfile(cfg_cand):
                try:
                    with open(cfg_cand, "r", encoding="utf-8") as cf:
                        cd = json.load(cf)
                    eng_s = cd.get("engine", {}) if isinstance(cd.get("engine"), dict) else {}
                    port = int(eng_s.get("layout_server_port", eng_s.get("layout_port", 5008)) or 5008)
                except Exception:
                    pass
                break

        def _ping():
            try:
                import socket as _sock
                with _sock.create_connection((host, port), timeout=0.6) as s:
                    s.sendall(f"RELOAD_SPECIAL_LOCOS {filepath}\n".encode("utf-8"))
                    s.recv(4096)
            except Exception:
                pass

        threading.Thread(target=_ping, daemon=True).start()

    def request_open_layout_from_banc(self, layout_dict: dict, layout_name: str):
        if getattr(self, "dirty", False):
            self.confirm_load_modal = True
            self.pending_load_target = ("banc", layout_dict, layout_name)
            return
        self.open_layout_from_banc(layout_dict, layout_name)

    def open_layout_from_banc(self, layout_dict: dict, layout_name: str):
        clean_name = os.path.basename(layout_name)
        if not clean_name.lower().endswith(".json"):
            clean_name += ".json"
        local_filepath = clean_name
        try:
            with open(local_filepath, "w", encoding="utf-8") as f:
                json.dump(layout_dict, f, indent=2)
        except Exception:
            pass
        self.push_undo_state()
        self.layout_filepath = local_filepath
        self.engine.load_layout_data(layout_dict, layout_filename=os.path.basename(local_filepath), filepath=os.path.abspath(local_filepath))
        self._sync_monotonic_counters()
        self.selected_ids.clear()
        self.dirty = False
        self.crank_engine()
        self.center_view_on_layout()
        self._record_last_edited_layout(local_filepath)
        self.status_toast = f"Loaded Banc layout '{layout_name}' as local file '{local_filepath}'."
        self.banc_coverage_modal = None
        self._check_and_offer_layout_discovery(local_filepath)

    def upload_current_to_banc(self, layout_name: Optional[str] = None):
        if not getattr(self, "banc_client", None):
            self.banc_client = mosfet_client.create_banc_client_from_config(getattr(self, "banc_config_path", None), prefer_section="creator")
        if not self.banc_client:
            self.status_toast = "Banc upload error: Banc client not configured."
            return
        name = layout_name
        if not name:
            if self.layout_filepath:
                name = os.path.splitext(os.path.basename(self.layout_filepath))[0]
            elif getattr(self.engine, "layout_filename", None):
                name = os.path.splitext(os.path.basename(self.engine.layout_filename))[0]
            else:
                name = "layout"
        try:
            layout_data = self.engine.get_layout_dict()
            self.banc_client.upload_layout_sync(name, layout_data)
            self.status_toast = f"Uploaded layout '{name}' to Banc Cloud!"
            if self.banc_coverage_modal:
                self.banc_coverage_modal.refresh()
        except Exception as exc:
            self.status_toast = f"Banc upload error: {exc}"

    def load_and_merge_fragment(self, json_path: str):
        self.frag_picker_modal = None
        if not os.path.exists(json_path):
            self.status_toast = f"[ERROR] Fragment file '{json_path}' not found."
            return
        self.merge_fragment_from_file(json_path)

    def merge_fragment_from_file(self, incoming_filepath: str):
        if not os.path.exists(incoming_filepath):
            self.status_toast = f"[ERROR] Fragment file '{incoming_filepath}' does not exist."
            return
        try:
            self.push_undo_state()
            with open(incoming_filepath, "r", encoding="utf-8") as f:
                data = json.load(f)

            frag_elements = data.get("elements", [])
            if not frag_elements:
                self.status_toast = f"[WARNING] Fragment '{os.path.basename(incoming_filepath)}' contains no elements."
                return

            existing_ids = set(self.engine.elements.keys())
            remapped_elements, id_remap = remap_fragment_elements(existing_ids, frag_elements)

            type_map = {
                "track": TrackSegment, "turnout": Turnout, "signal": Signal, "crossing": Crossing,
                "base": BaseRadio, "track_jump": TrackJump, "ptc_datetime": PTCDateTime,
                "date_time": PTCDateTime, "datetime": PTCDateTime,
                "station": DisplayElement, "label": DisplayElement, "bridge": DisplayElement,
                "diamond": DisplayElement, "packet_scroller": DisplayElement,
                "address_table": DisplayElement, "train_scroller": DisplayElement, "chat": DisplayElement, "emp_panel": DisplayElement, "special_locos_panel": DisplayElement,
            }

            new_ids = []
            for item in remapped_elements:
                eid = item["id"]
                item_copy = dict(item)
                cls = type_map.get(item_copy.get("elem_type", ""), DisplayElement)
                if item_copy.get("gps"):
                    item_copy["gps"] = tuple(item_copy["gps"])
                valid_keys = {f.name for f in dataclasses.fields(cls) if f.init}
                filtered = {k: v for k, v in item_copy.items() if k in valid_keys}
                new_el = cls(**filtered)
                self.engine.elements[eid] = new_el
                if getattr(new_el, "wiu_id", None) is not None:
                    self.wiu_cache.register_wiu(
                        new_el.wiu_id,
                        name=getattr(new_el, "label", ""),
                        gps=getattr(new_el, "gps", None),
                        ctc_addresses=getattr(new_el, "ctc_id", ""),
                    )
                new_ids.append(eid)

            self._sync_monotonic_counters()
            self.dirty = True
            self.selected_ids = set(new_ids)
            self.crank_engine()

            if len(existing_ids) == 0:
                self.center_view_on_layout()

            if not self.last_saved_frag_name:
                bname = os.path.basename(incoming_filepath)
                if bname.lower().endswith(".json"):
                    bname = bname[:-5]
                self.last_saved_frag_name = bname

            remap_count = sum(1 for old_id, new_id in id_remap.items() if old_id != new_id)
            remap_msg = f" ({remap_count} IDs remapped)" if remap_count > 0 else ""
            self.status_toast = f"Merged fragment '{os.path.basename(incoming_filepath)}': {len(new_ids)} elements added{remap_msg}."
        except Exception as exc:
            self.status_toast = f"[ERROR] Failed to merge fragment: {exc}"

    def new_layout(self, force: bool = False):
        """Creates a new empty layout by clearing all elements and resetting the layout name.
        If changes are pending (self.dirty is True) and not force, asks the user to save changes.
        """
        if not force and getattr(self, "dirty", False):
            self.confirm_new_modal = True
            return

        self.confirm_new_modal = False
        self.pending_post_save_action = None
        self.push_undo_state()
        self.engine.elements.clear()
        self.layout_filepath = ""
        if hasattr(self.engine, "layout_filepath"):
            self.engine.layout_filepath = ""
        if hasattr(self.engine, "layout_filename"):
            self.engine.layout_filename = ""
        self.selected_ids.clear()
        self.dragging_track_end = None
        self.dragging_selection = False
        self.inplace_editor = None
        self.last_saved_frag_name = None
        self._reset_last_added_defaults()
        self._monotonic_counters = {etype: 1 for etype in ELEMENT_TYPES}
        self.cam_x = self.width / 2.0
        self.cam_y = self.height / 2.0
        self.zoom = 1.0
        self.dirty = False
        self.crank_engine()
        self.status_toast = "Created new layout: all elements and layout name cleared."

    def _handle_save_and_new(self):
        """Save pending changes and then proceed with creating a new layout."""
        self.confirm_new_modal = False
        if not self.layout_filepath:
            self.pending_post_save_action = "new_layout"
            self.open_file_prompt("save_as", "")
            self.status_toast = "Save changes to file before creating new layout (Enter=Save, Esc=Cancel)."
        else:
            self.save_current_layout()
            self.new_layout(force=True)
            self.status_toast = "Saved changes. Created new layout."

    def request_load_layout(self, target_path: Optional[str] = None):
        """
        When a load layout is selected, check if changes are pending.
        If changes are pending (self.dirty is True), prompts the user to save, discard, or cancel.
        """
        if getattr(self, "dirty", False):
            self.confirm_load_modal = True
            self.pending_load_target = target_path
            return
        self._proceed_with_load_layout(target_path)

    def _proceed_with_load_layout(self, target_path: Optional[str] = None):
        self.confirm_load_modal = False
        target = target_path if target_path is not None else self.pending_load_target
        self.pending_load_target = None
        if target is None:
            self.open_file_prompt("load", "")
        elif isinstance(target, tuple) and len(target) == 3 and target[0] == "banc":
            _, layout_dict, layout_name = target
            self.open_layout_from_banc(layout_dict, layout_name)
        elif isinstance(target, tuple) and len(target) == 2 and target[0] == "import_itcvl":
            _, itcvl_path = target
            if itcvl_path:
                self.import_itcvl_layout(itcvl_path)
            else:
                self.open_file_prompt("import_itcvl", "")
        elif isinstance(target, tuple) and len(target) == 2 and target[0] == "import_atcs":
            _, atcs_path = target
            if atcs_path:
                self.import_atcs_layout(atcs_path)
            else:
                self.open_file_prompt("import_atcs", "")
        elif isinstance(target, str):
            self._execute_load_layout(target)

    def _execute_load_layout(self, target_path: str):
        if os.path.exists(target_path):
            self.push_undo_state()
            self.layout_filepath = target_path
            self.engine.load_layout(target_path)
            self._sync_monotonic_counters()
            self.selected_ids.clear()
            self.dirty = False
            self.crank_engine()
            self.center_view_on_layout()
            self._record_last_edited_layout(target_path)
            self.status_toast = f"Loaded layout '{target_path}'."
            self._check_and_offer_layout_discovery(target_path)
        else:
            self.status_toast = f"[ERROR] File '{target_path}' does not exist."

    def find_discovery_file_for_layout(self, layout_filepath: Optional[str]) -> Optional[str]:
        """
        Locates a layout-tied `<layout_stem>_wiu_discovery.json` file for `layout_filepath`
        (checking the layout's folder, layouts/, config/, and CWD), or a legacy `wiu_discovery.json`
        in the layout's folder only when its `layout_filename` matches this layout.
        """
        if not layout_filepath:
            return None
        layout_abs = os.path.abspath(layout_filepath)
        layout_dir = os.path.dirname(layout_abs)
        layout_base = os.path.basename(layout_abs)
        disc_fname = get_layout_discovery_filename(layout_base)

        candidates: List[str] = []
        if disc_fname != "wiu_discovery.json":
            for d in (
                layout_dir,
                os.path.join(os.getcwd(), "layouts"),
                os.path.join(os.getcwd(), "config"),
                os.getcwd(),
            ):
                if d:
                    p = os.path.join(d, disc_fname)
                    if p not in candidates:
                        candidates.append(p)
        for cand in candidates:
            if os.path.isfile(cand):
                return cand

        # Legacy fallback: generic wiu_discovery.json in the layout's folder ONLY if layout_filename matches
        legacy = os.path.join(layout_dir, "wiu_discovery.json") if layout_dir else ""
        if legacy and os.path.isfile(legacy):
            try:
                with open(legacy, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and str(d.get("layout_filename") or "").strip().lower() == layout_base.lower():
                    return legacy
            except Exception:
                pass
        return None

    def plan_discovery_incorporation(self, discovery_data: dict) -> List[dict]:
        """
        Inspects `discovery_data` (exported by Engine/Viewer) against the currently loaded
        layout elements and builds a non-destructive list of proposed updates (filling empty
        WIU IDs, bit offsets, CTC IDs, and inferred Railroads/Subdivisions).
        """
        if not isinstance(discovery_data, dict):
            return []
        wius_map = discovery_data.get("wius") if isinstance(discovery_data.get("wius"), dict) else {}
        elements = self.engine.elements or {}
        proposed: Dict[Tuple[str, str], dict] = {}  # (elem_id, field) -> change dict
        planned_wiu_by_elem: Dict[str, int] = {}
        locked_gt_keys: set = set()

        def _propose(el: BaseElement, field: str, new_val: Any, reason: str, force_ground_truth: bool = False):
            key = (el.id, field)
            if key in proposed or not hasattr(el, field):
                return
            if not force_ground_truth and key in locked_gt_keys:
                return
            cur_val = getattr(el, field, None)
            if force_ground_truth:
                if field in ("wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset"):
                    if new_val is None or cur_val == new_val:
                        return
                elif field in ("ctc_id", "ctc_rules", "railroads", "subdivisions"):
                    if not str(new_val or "").strip() or str(cur_val or "").strip() == str(new_val).strip():
                        return
            else:
                if field in ("wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset"):
                    if cur_val is not None:
                        return
                elif field in ("ctc_id", "railroads", "subdivisions"):
                    if str(cur_val or "").strip():
                        return
            proposed[key] = {
                "elem_id": el.id,
                "elem_type": el.elem_type,
                "field": field,
                "old_val": cur_val,
                "new_val": new_val,
                "reason": reason,
                "ground_truth": bool(force_ground_truth),
            }
            if field == "wiu_id" and new_val is not None:
                planned_wiu_by_elem[el.id] = int(new_val)

        def _best_offset(wiu_entry: dict, list_key: str) -> Optional[int]:
            sugs = wiu_entry.get(list_key)
            if not isinstance(sugs, list) or not sugs:
                return None
            conf_rank = {"high": 0, "med": 1, "low": 2}
            valid = [s for s in sugs if isinstance(s, dict) and s.get("offset") is not None and str(s.get("confidence", "low")) in ("high", "med")]
            if not valid:
                return None
            valid.sort(key=lambda s: (conf_rank.get(str(s.get("confidence", "low")), 3), int(s["offset"])))
            return int(valid[0]["offset"])

        def _best_ctc(wiu_entry: dict) -> str:
            corrs = wiu_entry.get("ctc_correlations")
            if isinstance(corrs, list) and corrs:
                top = corrs[0]
                if isinstance(top, dict) and top.get("ctc_id") and str(top.get("confidence", "low")) in ("high", "med"):
                    return str(top["ctc_id"]).strip()
            return ""

        # 0. Confirmed Ground Truth (user-applied bindings in Viewer — highest priority, survives signal deletion!)
        for ce in (discovery_data.get("confirmed_elements") or ()):
            if not isinstance(ce, dict):
                continue
            ceid = str(ce.get("elem_id") or "").strip()
            el = elements.get(ceid)
            if el is None:
                continue
            applied_flds = ce.get("applied_fields")
            if isinstance(applied_flds, list) and applied_flds:
                flds_to_check = [str(f) for f in applied_flds]
            else:
                flds_to_check = ["wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions"]
            for fld in flds_to_check:
                if fld not in ("wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions"):
                    continue
                if not hasattr(el, fld):
                    continue
                val = ce.get(fld)
                if fld in ("wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset"):
                    if val is None or val == "":
                        continue
                    try:
                        val = int(val)
                    except (ValueError, TypeError):
                        continue
                else:
                    val = str(val or "").strip()
                    if not val:
                        continue
                locked_gt_keys.add((el.id, fld))
                if fld == "wiu_id":
                    planned_wiu_by_elem[el.id] = int(val)
                _propose(el, fld, val, "confirmed ground truth", force_ground_truth=True)

        # 1. Observed signals (standalone + train-attached) -> Signal wiu_id + sig_bit_offset
        all_obs_sigs: List[dict] = []
        for srec in (discovery_data.get("observed_signals") or ()):
            if isinstance(srec, dict):
                all_obs_sigs.append(srec)
        for ot in (discovery_data.get("observed_trains") or ()):
            if isinstance(ot, dict):
                for srec in (ot.get("observed_signals") or ()):
                    if isinstance(srec, dict):
                        all_obs_sigs.append(srec)
        for srec in all_obs_sigs:
            sid = str(srec.get("signal_id") or "").strip()
            el = elements.get(sid)
            if not isinstance(el, Signal):
                continue
            cands = srec.get("wiu_candidates") or []
            if not cands or not isinstance(cands[0], dict):
                continue
            top_c = cands[0]
            conf = str(top_c.get("confidence") or "low")
            if conf not in ("high", "med") and not (int(top_c.get("matched") or 0) == int(top_c.get("total") or -1) and float(top_c.get("score") or 0.0) >= 75.0):
                continue
            if top_c.get("wiu_id") is not None:
                wid_i = int(top_c["wiu_id"])
                _propose(el, "wiu_id", wid_i, f"observed signal ({conf})")
                if top_c.get("sig_bit_offset") is not None:
                    _propose(el, "sig_bit_offset", int(top_c["sig_bit_offset"]), f"observed signal ({conf})")
                w_ent = wius_map.get(str(wid_i))
                if isinstance(w_ent, dict):
                    ctc_top = _best_ctc(w_ent)
                    if ctc_top:
                        _propose(el, "ctc_id", ctc_top, "WIU-CTC correlation")

        # 2. Observed train discovered WIUs, CTCs, and inferred Railroads/Subdivisions
        for ot in (discovery_data.get("observed_trains") or ()):
            if not isinstance(ot, dict):
                continue
            for dw in (ot.get("discovered_wius") or ()):
                if not isinstance(dw, dict):
                    continue
                if dw.get("line_likelihood") == "background" or dw.get("attribution") == "ambiguous":
                    continue
                ceid = str(dw.get("candidate_elem") or dw.get("mapped_elem") or "").strip()
                el = elements.get(ceid)
                if not isinstance(el, (TrackSegment, Turnout)) or dw.get("wiu_id") is None:
                    continue
                wid_i = int(dw["wiu_id"])
                _propose(el, "wiu_id", wid_i, f"observed train {ot.get('name', '')}".strip())
                w_ent = wius_map.get(str(wid_i))
                if isinstance(w_ent, dict):
                    if isinstance(el, TrackSegment):
                        occ_o = _best_offset(w_ent, "suggested_occs")
                        if occ_o is not None:
                            _propose(el, "occ_bit_offset", occ_o, "auto 1b occupancy")
                    elif isinstance(el, Turnout):
                        sw_o = _best_offset(w_ent, "suggested_switches")
                        if sw_o is not None:
                            _propose(el, "cmd_bit_offset", sw_o, "auto 2b switch")
                    ctc_top = _best_ctc(w_ent)
                    if ctc_top:
                        _propose(el, "ctc_id", ctc_top, "WIU-CTC correlation")

            for dc in (ot.get("discovered_ctcs") or ()):
                if not isinstance(dc, dict):
                    continue
                if dc.get("line_likelihood") == "background" or dc.get("attribution") == "ambiguous":
                    continue
                ceid = str(dc.get("candidate_elem") or dc.get("mapped_elem") or "").strip()
                el = elements.get(ceid)
                cid_s = str(dc.get("ctc_id") or "").strip()
                if isinstance(el, (TrackSegment, Turnout, Signal)) and cid_s:
                    _propose(el, "ctc_id", cid_s, f"observed train {ot.get('name', '')}".strip())

            inf_rr = str(ot.get("inferred_railroads") or "").strip()
            inf_sub = str(ot.get("inferred_subdivisions") or "").strip()
            if inf_rr or inf_sub:
                for ceid in (ot.get("corridor_elements") or ()):
                    el = elements.get(str(ceid))
                    if isinstance(el, (TrackSegment, Turnout)):
                        if inf_rr:
                            _propose(el, "railroads", inf_rr, "inferred railroad")
                        if inf_sub:
                            _propose(el, "subdivisions", inf_sub, "inferred subdivision")

        # 3. Elements already mapped to a WIU (or newly proposed above) missing bit offsets or CTC ID
        for eid, el in elements.items():
            eff_wid = el.wiu_id if getattr(el, "wiu_id", None) is not None else planned_wiu_by_elem.get(eid)
            if eff_wid is None:
                continue
            w_ent = wius_map.get(str(int(eff_wid)))
            if not isinstance(w_ent, dict):
                continue
            if isinstance(el, Signal) and el.sig_bit_offset is None:
                sig_o = _best_offset(w_ent, "suggested_signals")
                if sig_o is not None:
                    _propose(el, "sig_bit_offset", sig_o, "auto 5b signal")
            elif isinstance(el, Turnout) and el.cmd_bit_offset is None:
                sw_o = _best_offset(w_ent, "suggested_switches")
                if sw_o is not None:
                    _propose(el, "cmd_bit_offset", sw_o, "auto 2b switch")
            elif isinstance(el, TrackSegment) and el.occ_bit_offset is None:
                occ_o = _best_offset(w_ent, "suggested_occs")
                if occ_o is not None:
                    _propose(el, "occ_bit_offset", occ_o, "auto 1b occupancy")
            if isinstance(el, (TrackSegment, Turnout, Signal)) and not str(getattr(el, "ctc_id", "") or "").strip():
                ctc_top = _best_ctc(w_ent)
                if ctc_top:
                    _propose(el, "ctc_id", ctc_top, "WIU-CTC correlation")

        return list(proposed.values())

    def _check_and_offer_layout_discovery(self, layout_filepath: Optional[str]) -> bool:
        """
        Checks for a layout-tied WIU discovery JSON when a layout is opened and prompts the user
        to confirm incorporating discovered WIUs, bit offsets, and CTC IDs into the layout.
        """
        disc_path = self.find_discovery_file_for_layout(layout_filepath)
        if not disc_path:
            return False
        try:
            with open(disc_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return False
        if not isinstance(data, dict):
            return False

        changes = self.plan_discovery_incorporation(data)
        wiu_cnt = len(data.get("wius") or {}) if isinstance(data.get("wius"), dict) else 0
        ctc_cnt = len(data.get("ctc_stations") or {}) if isinstance(data.get("ctc_stations"), dict) else 0
        conf_cnt = len(data.get("confirmed_elements") or ()) if isinstance(data.get("confirmed_elements"), list) else 0
        if not changes and wiu_cnt == 0 and ctc_cnt == 0 and conf_cnt == 0:
            return False

        self.pending_discovery_offer = {
            "filepath": disc_path,
            "filename": os.path.basename(disc_path),
            "exported_at": str(data.get("exported_at") or ""),
            "wiu_count": wiu_cnt,
            "ctc_count": ctc_cnt,
            "confirmed_count": conf_cnt,
            "changes": changes,
        }
        self.confirm_discovery_modal = True
        return True

    def confirm_incorporate_discovery(self) -> int:
        """Incorporates the pending layout discovery file into the current layout & WIU cache (undoable via Ctrl+Z)."""
        offer = getattr(self, "pending_discovery_offer", None)
        self.confirm_discovery_modal = False
        self.pending_discovery_offer = None
        if not isinstance(offer, dict):
            return 0

        disc_path = offer.get("filepath") or ""
        changes = list(offer.get("changes") or [])
        applied_cnt = 0
        if changes:
            self.push_undo_state(f"Incorporate discovery ({os.path.basename(disc_path)})")
            for ch in changes:
                el = self.engine.elements.get(ch["elem_id"])
                if el is None:
                    continue
                fld = ch["field"]
                val = ch["new_val"]
                if hasattr(el, fld):
                    setattr(el, fld, val)
                    if fld == "occ_bit_offset" and hasattr(el, "has_occ_bit"):
                        el.has_occ_bit = (val is not None)
                    applied_cnt += 1
            if applied_cnt > 0:
                self.dirty = True
                self.crank_engine()

        loaded_wius = 0
        if disc_path and os.path.isfile(disc_path) and hasattr(self, "wiu_cache"):
            try:
                loaded_wius = self.wiu_cache.load_from_discovery_json(disc_path)
            except Exception:
                pass

        fname = offer.get("filename") or os.path.basename(disc_path)
        if applied_cnt > 0:
            self.status_toast = (
                f"Incorporated {applied_cnt} layout update(s) & {loaded_wius} WIU(s) from '{fname}' (Ctrl+Z to undo)."
            )
        else:
            self.status_toast = f"Merged {loaded_wius} discovered WIU(s) from '{fname}' into suggestion cache."
        return applied_cnt

    def dismiss_discovery_offer(self):
        """Declines incorporating the discovered layout file without modifying the layout."""
        offer = getattr(self, "pending_discovery_offer", None)
        self.confirm_discovery_modal = False
        self.pending_discovery_offer = None
        if isinstance(offer, dict):
            self.status_toast = f"Skipped incorporating '{offer.get('filename', 'wiu_discovery.json')}'."

    def _handle_save_and_load(self):
        """Save pending changes and then proceed with loading layout."""
        self.confirm_load_modal = False
        if not self.layout_filepath:
            self.pending_post_save_action = ("load", self.pending_load_target)
            self.open_file_prompt("save_as", "")
            self.status_toast = "Save changes to file before loading layout (Enter=Save, Esc=Cancel)."
        else:
            self.save_current_layout()
            self._proceed_with_load_layout()
            self.status_toast = "Saved changes. Loading layout..."

    def _handle_discard_and_load(self):
        """Discard pending changes and proceed with loading layout."""
        self.dirty = False
        self._proceed_with_load_layout()

    def request_import_itcvl(self, target_path: Optional[str] = None):
        """
        Prompts to import an .itcvl layout file. If unsaved changes are pending,
        asks to save, discard, or cancel first.
        """
        if getattr(self, "dirty", False):
            self.confirm_load_modal = True
            self.pending_load_target = ("import_itcvl", target_path)
            return
        if target_path:
            self.import_itcvl_layout(target_path)
        else:
            self.open_file_prompt("import_itcvl", "")

    @staticmethod
    def _snap_layout_dict_to_grid(layout_dict: dict, snap_step: float = 0.5):
        """Snaps all layout elements to the grid (multiples of snap_step, e.g. 0.5 logical units),
        discarding original floating-point drift and re-aligning elements nicely on the new grid.
        """
        for el in layout_dict.get("elements", []):
            if "x" in el and el["x"] is not None:
                nx = round(float(el["x"]) / snap_step) * snap_step
                el["x"] = int(nx) if nx.is_integer() else nx
            if "y" in el and el["y"] is not None:
                ny = round(float(el["y"]) / snap_step) * snap_step
                el["y"] = int(ny) if ny.is_integer() else ny
            if el.get("elem_type") == "track" and "length_miles" in el:
                orient = el.get("orientation", "E-W")
                if orient in ("E-W", "N-S"):
                    lm = float(el.get("length_miles") or 0.5)
                    el["length_miles"] = max(0.25, round(lm * 4.0) / 4.0)

    def import_itcvl_layout(self, filepath: str):
        """
        Imports an .itcvl layout file using itcvl_converter, saving templates as fragments
        in frags/itcvl, loading the converted layout into the Creator, and marking it ready
        to be saved as one's own layout.
        """
        if not os.path.exists(filepath):
            self.status_toast = f"[ERROR] ITCVL file '{filepath}' does not exist."
            return
        try:
            import itcvl_converter
            frags_base = getattr(self, "FRAGS_DIR", getattr(sys.modules.get("ApexBOSCreator", None), "FRAGS_DIR", FRAGS_DIR))
            itcvl_frags_base = os.path.join(frags_base, "itcvl")
            itcvl_frags_dir = itcvl_converter.resolve_itcvl_frags_subdir(filepath, itcvl_frags_base)
            stem = os.path.splitext(os.path.basename(filepath))[0]
            sub_folder_name = os.path.basename(itcvl_frags_dir)
            own_filename = f"{stem}.json"
            own_filepath = os.path.join(os.path.dirname(os.path.abspath(filepath)) or os.getcwd(), own_filename)

            layout_dict = itcvl_converter.convert_itcvl_file(
                filepath,
                output_layout_path=None,
                frags_dir=itcvl_frags_dir,
            )
            self._snap_layout_dict_to_grid(layout_dict, snap_step=0.5)
            self.push_undo_state()
            self.layout_filepath = own_filepath
            self.engine.load_layout_data(
                layout_dict,
                layout_filename=own_filename,
                config_dir=os.path.dirname(own_filepath) or os.getcwd(),
                filepath=own_filepath,
            )
            self._sync_monotonic_counters()
            self.selected_ids.clear()
            self.dirty = True
            self.crank_engine()
            self.center_view_on_layout()
            self.status_toast = (
                f"Imported '{os.path.basename(filepath)}' ({len(self.engine.elements)} elements, "
                f"templates -> frags/itcvl/{sub_folder_name}). Save / SaveAs to save as '{own_filename}'."
            )
        except Exception as exc:
            self.status_toast = f"[ERROR] Failed to import ITCVL '{filepath}': {exc}"

    def request_import_atcs(self, target_path: Optional[str] = None):
        """
        Prompts to import an ATCSMonitor .lay layout file. If unsaved changes are pending,
        asks to save, discard, or cancel first.
        """
        if getattr(self, "dirty", False):
            self.confirm_load_modal = True
            self.pending_load_target = ("import_atcs", target_path)
            return
        if target_path:
            self.import_atcs_layout(target_path)
        else:
            self.open_file_prompt("import_atcs", "")

    def import_atcs_layout(self, filepath: str):
        """
        Imports a legacy ATCSMonitor (.lay) binary layout file using atcs_converter,
        saving per-Control-Point fragments in frags/atcs, loading the converted layout
        into the Creator, and marking it ready to update WIU IDs and save as an ApexBOS layout.
        """
        if not os.path.exists(filepath):
            self.status_toast = f"[ERROR] ATCS file '{filepath}' does not exist."
            return
        try:
            import atcs_converter
            frags_base = getattr(self, "FRAGS_DIR", getattr(sys.modules.get("ApexBOSCreator", None), "FRAGS_DIR", FRAGS_DIR))
            atcs_frags_base = os.path.join(frags_base, "atcs")
            atcs_frags_dir = atcs_converter.resolve_atcs_frags_subdir(filepath, atcs_frags_base)
            stem = os.path.splitext(os.path.basename(filepath))[0]
            sub_folder_name = os.path.basename(atcs_frags_dir)
            own_filename = f"{stem}.json"
            own_filepath = os.path.join(os.path.dirname(os.path.abspath(filepath)) or os.getcwd(), own_filename)

            layout_dict = atcs_converter.convert_atcs_file(
                filepath,
                output_layout_path=None,
                frags_dir=atcs_frags_dir,
            )
            self._snap_layout_dict_to_grid(layout_dict, snap_step=0.5)
            self.push_undo_state()
            self.layout_filepath = own_filepath
            self.engine.load_layout_data(
                layout_dict,
                layout_filename=own_filename,
                config_dir=os.path.dirname(own_filepath) or os.getcwd(),
                filepath=own_filepath,
            )
            self._sync_monotonic_counters()
            self.selected_ids.clear()
            self.dirty = True
            self.crank_engine()
            self.center_view_on_layout()
            self.status_toast = (
                f"Imported ATCS '{os.path.basename(filepath)}' ({len(self.engine.elements)} elements, "
                f"CP fragments -> frags/atcs/{sub_folder_name}). Update WIU IDs and Save / SaveAs as '{own_filename}'."
            )
        except Exception as exc:
            self.status_toast = f"[ERROR] Failed to import ATCS '{filepath}': {exc}"

    def _record_last_edited_layout(self, filepath: Optional[str] = None):
        path = filepath if filepath is not None else getattr(self, "layout_filepath", "")
        if path:
            save_creator_last_layout(
                path,
                state_filepath=getattr(self, "creator_state_filepath", CREATOR_STATE_FILE),
            )

    def save_current_layout(self, filepath: Optional[str] = None):
        target = filepath or self.layout_filepath
        if not target:
            self.open_file_prompt("save_as", "")
            self.status_toast = "Enter filepath to save layout."
            return
        self.layout_filepath = target
        self.engine.save_layout(target)
        self.dirty = False
        self._record_last_edited_layout(target)
        if _id_name_db is not None:
            try:
                layout_data = self.engine.export_layout_dict() if hasattr(self.engine, "export_layout_dict") else None
                base_dir = getattr(self.engine, "_base_config_dir", None) or os.getcwd()
                db_path = getattr(self.engine, "_id_name_db_path", None) or os.path.join(base_dir, "config", "id_names.db")
                if isinstance(layout_data, dict):
                    def _sync_layout_names():
                        try:
                            pairs = _id_name_db.extract_pairs_from_layout_dict(layout_data)
                            if pairs:
                                _id_name_db.IdNameDatabase(db_path).upsert_many(pairs)
                        except Exception:
                            pass
                    threading.Thread(target=_sync_layout_names, daemon=True, name="LayoutIdNameSync").start()
            except Exception:
                pass
        self.status_toast = f"Saved layout to '{target}'."

    def toggle_physical_state_on_element(self, el: BaseElement):
        now = time.time()
        el._last_packet_ts = now
        if isinstance(el, TrackSegment):
            is_occ = bool(el._hw_occupied or el._inferred_occupied)
            is_oos = bool(getattr(el, "_out_of_service", False))
            # Cycle: Empty -> Occupied -> OOS Empty -> OOS Occupied -> Empty
            if not is_oos and not is_occ:
                el._hw_occupied = True
                el._inferred_occupied = False
                el._out_of_service = False
                el._train_direction = "E"
                self.engine.record_train_sighting(el.id, now, "E")
                self.status_toast = f"SIM: Track '{el.id}' -> OCCUPIED"
            elif not is_oos and is_occ:
                el._hw_occupied = False
                el._inferred_occupied = False
                el._out_of_service = True
                el._train_direction = None
                el._estimated_speed_mph = None
                el._train_name = None
                self.status_toast = f"SIM: Track '{el.id}' -> OOS EMPTY"
            elif is_oos and not is_occ:
                el._hw_occupied = True
                el._inferred_occupied = False
                el._out_of_service = True
                el._train_direction = "E"
                self.engine.record_train_sighting(el.id, now, "E")
                self.status_toast = f"SIM: Track '{el.id}' -> OOS OCCUPIED"
            else:
                el._hw_occupied = False
                el._inferred_occupied = False
                el._out_of_service = False
                el._train_direction = None
                el._estimated_speed_mph = None
                el._train_name = None
                self.status_toast = f"SIM: Track '{el.id}' -> EMPTY"
        elif isinstance(el, Turnout):
            if el._state == 0 and not el._hw_occupied: el._state = 1
            elif el._state == 1 and not el._hw_occupied:
                el._state = 0; el._hw_occupied = True
                self.engine.record_train_sighting(el.id, now, el.orientation)
            else:
                el._state = 0; el._hw_occupied = False; el._inferred_occupied = False
        elif isinstance(el, Signal):
            cur_aspect = el._lamp_aspect
            aspect_names = [a[1] for a in SIM_ASPECT_CYCLE]
            try: idx = (aspect_names.index(cur_aspect) + 1) % len(SIM_ASPECT_CYCLE)
            except ValueError: idx = 0
            was_perm = el.is_permissive
            code, new_aspect = SIM_ASPECT_CYCLE[idx]
            el._signal_val = code; el._raw_aspect_str = new_aspect; el._lamp_aspect = new_aspect
            c = el.base_color
            if c not in ("GRAY", "DARK", "BLACK"):
                el._last_reported_color = c
            if was_perm and el.is_restricted:
                el._dropped_to_red_ts = now
                if self.enable_inference_logic:
                    self.engine.notify_signal_dropped(el, now)
        self.crank_engine()
        self.status_toast = f"Cranked engine after toggling state on '{el.id}'"

    def turn_all_signals_to_stop(self):
        """Sets all signals on the layout to Stop (red aspect) in simulation mode."""
        now = time.time()
        count = 0
        for el in list(self.engine.elements.values()):
            if isinstance(el, Signal) or getattr(el, "elem_type", "") == "signal":
                was_perm = getattr(el, "is_permissive", False)
                el._signal_val = 30
                el._raw_aspect_str = "red"
                el._lamp_aspect = "red"
                c = getattr(el, "base_color", "RED")
                if c not in ("GRAY", "DARK", "BLACK"):
                    el._last_reported_color = c
                if was_perm and getattr(el, "is_restricted", True):
                    el._dropped_to_red_ts = now
                    if getattr(self, "enable_inference_logic", True):
                        self.engine.notify_signal_dropped(el, now)
                count += 1
        self.crank_engine()
        self.status_toast = f"Turned {count} signal(s) to STOP (Red)."

    @staticmethod
    def _finalize_creator_resources(udp_sock, srv_box, bq, running_box):
        if isinstance(running_box, list) and running_box:
            running_box[0] = False
        if bq is not None:
            try:
                while True:
                    try:
                        bq.get_nowait()
                        bq.task_done()
                    except queue.Empty:
                        break
                bq.put_nowait(None)
            except Exception:
                pass
        DispatcherEngine._finalize_engine_resources(udp_sock, srv_box)

    @staticmethod
    def _broadcast_worker(bq, engine_ref, running_box):
        while running_box[0]:
            got = False
            try:
                st = bq.get()
                got = True
                if st is None or not running_box[0]:
                    break
                eng = engine_ref()
                if eng is None:
                    break
                eng.broadcast_state(st)
                del eng
            except Exception:
                pass
            finally:
                if got:
                    try:
                        bq.task_done()
                    except Exception:
                        pass

    def _dispatch_broadcast(self, state: dict):
        """Asynchronously dispatches state broadcast when multicast/TCP streaming is enabled on the engine."""
        eng = getattr(self, "engine", None)
        if eng is None:
            return
        if int(getattr(eng, "mcast_port", 0) or 0) <= 0 and not getattr(eng, "_tcp_stream_clients", None):
            return
        if not hasattr(self, "_broadcast_queue"):
            self._broadcast_queue = queue.Queue(maxsize=2)
        if not hasattr(self, "_broadcast_running_box"):
            self._broadcast_running_box = [True]
        if not getattr(self, "_broadcast_worker_started", False):
            self._broadcast_worker_started = True
            self._broadcast_running_box[0] = True
            t = threading.Thread(
                target=self._broadcast_worker,
                args=(self._broadcast_queue, weakref.ref(self.engine), self._broadcast_running_box),
                daemon=True,
                name="CreatorBroadcastWorker",
            )
            self._broadcast_thread = t
            t.start()

        try:
            self._broadcast_queue.put_nowait(state)
        except queue.Full:
            try:
                self._broadcast_queue.get_nowait()
                self._broadcast_queue.task_done()
            except Exception:
                pass
            try:
                self._broadcast_queue.put_nowait(state)
            except Exception:
                pass

    def crank_engine(self):
        from train_logic import TrainInferenceManager
        TrainInferenceManager.invalidate_caches()
        self.engine._evaluate_system_logic(time.time(), force=True)
        state = self.engine.get_render_state()
        self._cached_render_state = state
        self._cached_render_state_ts = time.time()
        self._dispatch_broadcast(state)

    def _open_train_assignment(self, trn: dict):
        self.train_assign_active = True
        self.train_assign_trn_key = trn.get("train_key") or trn.get("train_name")
        self.train_assign_buffers["assigned_id"] = str(trn.get("assigned_id") or "")
        self.train_assign_buffers["assigned_name"] = str(trn.get("assigned_name") or "")
        self.train_assign_active_field = "assigned_id"
        self.status_toast = f"Editing info for {self.train_assign_trn_key}: Tab to switch field, Enter to Save"

    def delete_train(self, train_key: str):
        if not train_key:
            return
        self.engine.delete_train(train_key)
        self.crank_engine()
        self.status_toast = f"Deleted train '{train_key}' from list"

    def _submit_train_assignment(self):
        if not self.train_assign_trn_key:
            self.train_assign_active = False
            return
        aid = self.train_assign_buffers.get("assigned_id", "").strip()
        aname = self.train_assign_buffers.get("assigned_name", "").strip()
        self.engine.assign_train_info(
            self.train_assign_trn_key,
            assigned_id=aid if aid else None,
            assigned_name=aname if aname else None,
        )
        self.crank_engine()
        self.train_assign_active = False
        self.status_toast = f"Saved assignment for train '{self.train_assign_trn_key}'"

    def _handle_train_assign_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_train_assignment()
        elif event.key == pygame.K_ESCAPE:
            self.train_assign_active = False
            self.status_toast = "Train assignment cancelled"
        elif event.key == pygame.K_TAB:
            self.train_assign_active_field = "assigned_name" if self.train_assign_active_field == "assigned_id" else "assigned_id"
            fld = self.train_assign_active_field
            self._get_text_editor().activate(f"train_assign:{fld}", self.train_assign_buffers.get(fld, ""), select_all=True)
        else:
            fld = self.train_assign_active_field
            new_v, handled, changed = self._get_text_editor().handle_key(
                event, self.train_assign_buffers.get(fld, ""), f"train_assign:{fld}"
            )
            if handled and changed:
                self.train_assign_buffers[fld] = new_v

    def _handle_train_assign_mouse_down(self, event: pygame.event.Event):
        mx, my = event.pos
        if hasattr(self, "_train_assign_del_rect") and self._train_assign_del_rect.collidepoint(mx, my):
            self.delete_train(self.train_assign_trn_key)
            self.train_assign_active = False
            return
        if hasattr(self, "_train_assign_save_rect") and self._train_assign_save_rect.collidepoint(mx, my):
            self._submit_train_assignment()
            return
        if hasattr(self, "_train_assign_cancel_rect") and self._train_assign_cancel_rect.collidepoint(mx, my):
            self.train_assign_active = False
            self.status_toast = "Train assignment cancelled"
            return
        if hasattr(self, "_train_assign_id_rect") and self._train_assign_id_rect.collidepoint(mx, my):
            self.train_assign_active_field = "assigned_id"
            self._get_text_editor().click_in_box("train_assign:assigned_id", self.train_assign_buffers.get("assigned_id", ""), mx, font=self.font_sm, box_rect=self._train_assign_id_rect)
            return
        if hasattr(self, "_train_assign_name_rect") and self._train_assign_name_rect.collidepoint(mx, my):
            self.train_assign_active_field = "assigned_name"
            self._get_text_editor().click_in_box("train_assign:assigned_name", self.train_assign_buffers.get("assigned_name", ""), mx, font=self.font_sm, box_rect=self._train_assign_name_rect)
            return
        if hasattr(self, "_train_assign_modal_rect") and not self._train_assign_modal_rect.collidepoint(mx, my):
            self.train_assign_active = False

    def draw_train_assign_dialog(self):
        overlay = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 150))
        self.screen.blit(overlay, (0, 0))

        box_w, box_h = 460, 246
        box_x = (self.width - box_w) // 2
        box_y = (self.height - box_h) // 2
        self._train_assign_modal_rect = pygame.Rect(box_x, box_y, box_w, box_h)

        pygame.draw.rect(self.screen, (22, 28, 38), self._train_assign_modal_rect, border_radius=8)
        pygame.draw.rect(self.screen, (70, 160, 255), self._train_assign_modal_rect, 2, border_radius=8)

        title_txt = f"ASSIGN TRAIN INFO - {self.train_assign_trn_key}"
        self.screen.blit(self.font_md.render(title_txt, True, (255, 255, 255)), (box_x + 18, box_y + 14))

        lbl_id = "Train / WIU Node ID (e.g. 7842):"
        self.screen.blit(self.font_sm_bold.render(lbl_id, True, (170, 195, 225)), (box_x + 18, box_y + 46))
        self._train_assign_id_rect = pygame.Rect(box_x + 18, box_y + 66, box_w - 36, 26)
        id_border = (80, 220, 255) if self.train_assign_active_field == "assigned_id" else (65, 80, 105)
        pygame.draw.rect(self.screen, (12, 16, 24), self._train_assign_id_rect, border_radius=4)
        pygame.draw.rect(self.screen, id_border, self._train_assign_id_rect, 1 if self.train_assign_active_field != "assigned_id" else 2, border_radius=4)
        te_ta = self._get_text_editor()
        id_text = self.train_assign_buffers.get("assigned_id", "")
        te_ta.draw_text_in_box(
            self.screen, self._train_assign_id_rect, self.font_sm, id_text,
            "train_assign:assigned_id", is_active=(self.train_assign_active_field == "assigned_id"),
            text_color=(240, 245, 255), text_y=box_y + 70,
        )

        lbl_name = "Train Name / Symbol (e.g. BNSF 7842):"
        self.screen.blit(self.font_sm_bold.render(lbl_name, True, (170, 195, 225)), (box_x + 18, box_y + 100))
        self._train_assign_name_rect = pygame.Rect(box_x + 18, box_y + 120, box_w - 36, 26)
        name_border = (80, 220, 255) if self.train_assign_active_field == "assigned_name" else (65, 80, 105)
        pygame.draw.rect(self.screen, (12, 16, 24), self._train_assign_name_rect, border_radius=4)
        pygame.draw.rect(self.screen, name_border, self._train_assign_name_rect, 1 if self.train_assign_active_field != "assigned_name" else 2, border_radius=4)
        name_text = self.train_assign_buffers.get("assigned_name", "")
        te_ta.draw_text_in_box(
            self.screen, self._train_assign_name_rect, self.font_sm, name_text,
            "train_assign:assigned_name", is_active=(self.train_assign_active_field == "assigned_name"),
            text_color=(240, 245, 255), text_y=box_y + 124,
        )

        hint_txt = "Tab: Switch Field   |   Enter: Save   |   Esc: Cancel"
        font_thin = getattr(self, "font_sm_thin", self.font_sm)
        self.screen.blit(font_thin.render(hint_txt, True, (135, 155, 180)), (box_x + 18, box_y + 158))

        btn_y = box_y + 192
        btn_h = 28

        # Delete Train Button (left)
        self._train_assign_del_rect = pygame.Rect(box_x + 18, btn_y, 115, btn_h)
        pygame.draw.rect(self.screen, (90, 25, 25), self._train_assign_del_rect, border_radius=4)
        pygame.draw.rect(self.screen, (220, 60, 60), self._train_assign_del_rect, 1, border_radius=4)
        del_lbl = self.font_sm_bold.render("Delete Train", True, (255, 200, 200))
        self.screen.blit(del_lbl, (self._train_assign_del_rect.x + (115 - del_lbl.get_width()) // 2, btn_y + 6))

        # Save Button
        self._train_assign_save_rect = pygame.Rect(box_x + box_w - 195, btn_y, 90, btn_h)
        pygame.draw.rect(self.screen, (35, 115, 65), self._train_assign_save_rect, border_radius=4)
        pygame.draw.rect(self.screen, (75, 220, 130), self._train_assign_save_rect, 1, border_radius=4)
        save_lbl = self.font_sm_bold.render("Save (↵)", True, (255, 255, 255))
        self.screen.blit(save_lbl, (self._train_assign_save_rect.x + (90 - save_lbl.get_width()) // 2, btn_y + 6))

        # Cancel Button
        self._train_assign_cancel_rect = pygame.Rect(box_x + box_w - 95, btn_y, 75, btn_h)
        pygame.draw.rect(self.screen, (45, 52, 68), self._train_assign_cancel_rect, border_radius=4)
        pygame.draw.rect(self.screen, (95, 110, 135), self._train_assign_cancel_rect, 1, border_radius=4)
        cnl_lbl = self.font_sm_bold.render("Cancel", True, (200, 210, 225))
        self.screen.blit(cnl_lbl, (self._train_assign_cancel_rect.x + (75 - cnl_lbl.get_width()) // 2, btn_y + 6))

    def _extract_verification_issue_elements(self, msg: str) -> List[str]:
        """Extracts referenced layout element ID(s) from a verification report issue message."""
        elements = self.engine.elements
        if not msg or not elements:
            return []
        found: List[str] = []
        seen: Set[str] = set()

        def _add(eid_cand: str):
            c = str(eid_cand or "").strip().strip("'\"")
            if c and c in elements and c not in seen:
                seen.add(c)
                found.append(c)

        # 1. Leading element type reference: Signal 'S1' / Turnout 'W1' / Track 'T1' / Element 'E1'
        m_lead = re.match(r"^(?:Signal|Turnout|Track|Element)\s+'([^']+)'", msg)
        if m_lead:
            _add(m_lead.group(1))

        # 2. Duplicate WIU Bit Controller: ... claimed by multiple entities: SIG:S1(top), TO_CMD:W2, TK_OCC:T3
        m_dup_wiu = re.search(r"claimed by multiple entities:\s*(.+)$", msg)
        if m_dup_wiu:
            for raw_tok in m_dup_wiu.group(1).split(","):
                tok = raw_tok.strip()
                if ":" in tok:
                    tok = tok.split(":", 1)[1].strip()
                tok = re.sub(r"\([^)]*\)$", "", tok).strip()
                _add(tok)

        # 3. Duplicate Controlling Signals: ['S1', 'S2'] both control transition ...
        m_dup_sig = re.search(r"Duplicate Controlling Signals:\s*\[([^\]]+)\]", msg)
        if m_dup_sig:
            for raw_tok in m_dup_sig.group(1).split(","):
                _add(raw_tok)

        # 4. Unreachable Tracks/Turnouts (...): T1, T2
        if msg.startswith("Unreachable Tracks/Turnouts") and ":" in msg:
            for raw_tok in msg.split(":", 1)[1].split(","):
                _add(raw_tok)

        # 5. Generic fallback for any quoted element IDs in the message
        if not found:
            for q_tok in re.findall(r"'([^']+)'", msg):
                _add(q_tok)
        return found

    def _get_element_center_logical(self, el: BaseElement) -> Tuple[float, float]:
        """Returns the logical center (x, y) for any element (midpoint for tracks)."""
        if getattr(el, "elem_type", "") == "track":
            try:
                p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                return ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
            except Exception:
                pass
        return (float(el.x), float(el.y))

    def center_and_highlight_verification_elements(self, elem_ids: List[str], sev: str = "ERROR", msg: str = "", duration_sec: float = 3.0):
        """Centers the camera on the primary referenced element and triggers 3-second concentric highlight circles."""
        valid_ids = [eid for eid in (elem_ids or []) if eid in self.engine.elements]
        if not valid_ids:
            return False
        primary_el = self.engine.elements[valid_ids[0]]
        cx, cy = self._get_element_center_logical(primary_el)
        wx = cx * LOGICAL_GRID_SCALE
        wy = cy * LOGICAL_GRID_SCALE
        self.cam_x = (self.width / 2.0) - wx * self.zoom
        self.cam_y = (self.height / 2.0) - wy * self.zoom
        self.selected_ids = set(valid_ids)
        self.verification_highlight_elems = list(valid_ids)
        self.verification_highlight_until = time.time() + max(0.1, float(duration_sec))
        self.verification_highlight_sev = str(sev or "ERROR")
        self._cached_render_state = None
        if len(valid_ids) == 1:
            self.status_toast = f"Centered on {valid_ids[0]}: {msg[:80]}" if msg else f"Centered on {valid_ids[0]}"
        else:
            self.status_toast = f"Centered on {valid_ids[0]} (+{len(valid_ids) - 1}): {msg[:70]}"
        return True

    def run_verification(self):
        self.verification_issues = LayoutTopologyAssistant.verify_layout(self.engine.elements)
        self.show_verification_panel = True
        err_cnt = sum(1 for s, _ in self.verification_issues if s == "ERROR")
        if err_cnt == 0: self.status_toast = "Verification PASSED: All tracks/turnouts signaled, no conflicts, 100% reachable!"
        else: self.status_toast = f"Verification found {err_cnt} error(s) — see report panel."

    _TRACK_DIR_VECTORS = {
        "E": (1.0, 0.0),
        "W": (-1.0, 0.0),
        "N": (0.0, -1.0),
        "S": (0.0, 1.0),
        "NE": (0.70710678, -0.70710678),
        "NW": (-0.70710678, -0.70710678),
        "SE": (0.70710678, 0.70710678),
        "SW": (-0.70710678, 0.70710678),
    }
    _TRACK_ORIENT_END_DIRS = {
        "E-W": ("W", "E"),
        "N-S": ("N", "S"),
        "NE-SW": ("SW", "NE"),
        "NW-SE": ("NW", "SE"),
    }

    @classmethod
    def _track_endpoint_has_neighbor(cls, el_dict_or_obj: Any, end_idx: int) -> bool:
        """Returns True if track endpoint `end_idx` (0 or 1) has any specified/snapped neighbor."""
        if isinstance(el_dict_or_obj, dict):
            orient = el_dict_or_obj.get("orientation", "E-W") or "E-W"
            nbrs = el_dict_or_obj.get("neighbors")
        else:
            orient = getattr(el_dict_or_obj, "orientation", "E-W") or "E-W"
            nbrs = getattr(el_dict_or_obj, "neighbors", None)
        if not isinstance(nbrs, dict) or not nbrs:
            return False
        end_dirs = cls._TRACK_ORIENT_END_DIRS.get(orient, ("W", "E"))
        end_dir = end_dirs[0 if end_idx == 0 else 1]
        ex, ey = cls._TRACK_DIR_VECTORS[end_dir]
        for raw_dir, raw_val in nbrs.items():
            if isinstance(raw_val, (list, tuple, set)):
                has_val = any(str(x).strip() for x in raw_val if x is not None)
            else:
                has_val = bool(raw_val is not None and str(raw_val).strip())
            if not has_val:
                continue
            kd = str(raw_dir or "").strip().upper()
            if kd == end_dir:
                return True
            vec = cls._TRACK_DIR_VECTORS.get(kd)
            if vec is not None and (ex * vec[0] + ey * vec[1]) > 0.1:
                return True
        return False

    def pick_track_endpoint_handle_at_screen(self, sx: int, sy: int) -> Optional[Tuple[str, int, Tuple[float, float]]]:
        hit_radius = max(9.0, 11.0 * self.zoom)
        mlx, mly = self.screen_to_logical(sx, sy)
        max_log_r = hit_radius / max(1e-3, LOGICAL_GRID_SCALE * self.zoom) + 0.5
        for eid, el in self.engine.elements.items():
            if not isinstance(el, TrackSegment): continue
            half_span = max(0.5, float(getattr(el, "length_miles", 0.5) or 0.5) * 2.0) + max_log_r
            if abs(el.x - mlx) > half_span or abs(el.y - mly) > half_span:
                continue
            p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
            if not self._track_endpoint_has_neighbor(el, 0):
                s0 = self.logical_to_screen(p0[0], p0[1])
                if math.hypot(sx - s0[0], sy - s0[1]) <= hit_radius: return (eid, 0, p1)
            if not self._track_endpoint_has_neighbor(el, 1):
                s1 = self.logical_to_screen(p1[0], p1[1])
                if math.hypot(sx - s1[0], sy - s1[1]) <= hit_radius: return (eid, 1, p0)
        return None

    @staticmethod
    def _dist_to_segment_px(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        if l2 < 1e-6:
            return math.hypot(px - x1, py - y1)
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
        proj_x = x1 + t * dx
        proj_y = y1 + t * dy
        return math.hypot(px - proj_x, py - proj_y)

    def pick_element_at_screen(self, sx: int, sy: int) -> Optional[str]:
        best_id = None
        best_dist = max(14.0, 18.0 * self.zoom)
        mlx, mly = self.screen_to_logical(sx, sy)
        max_log_r = best_dist / max(1e-3, LOGICAL_GRID_SCALE * self.zoom) + 0.5

        for eid, el in self.engine.elements.items():
            et = el.elem_type
            if et in SYSTEM_LIST_TYPES:
                px, py = self.logical_to_screen(el.x, el.y)
                dw, dh = SYSTEM_LIST_DEFAULT_SIZE.get(et, (430, 150))
                pw = getattr(el, "width", 0) or dw
                ph = getattr(el, "height", 0) or dh
                rect = pygame.Rect(px, py, int(pw * self.zoom), int(ph * self.zoom))
                if rect.collidepoint(sx, sy): return eid
                continue
            if et in ("ptc_datetime", "date_time", "datetime"):
                px, py = self.logical_to_screen(el.x, el.y)
                pw = getattr(el, "width", 0) or 240
                ph = getattr(el, "height", 0) or 50
                rect = pygame.Rect(px, py, int(pw * self.zoom), int(ph * self.zoom))
                if rect.collidepoint(sx, sy): return eid
                continue
            if et == "track":
                half_span = max(0.5, float(getattr(el, "length_miles", 0.5) or 0.5) * 2.0) + max_log_r
                if abs(el.x - mlx) > half_span or abs(el.y - mly) > half_span:
                    continue
                p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                dist = self._dist_to_segment_px(sx, sy, s0[0], s0[1], s1[0], s1[1])
            else:
                if abs(el.x - mlx) > max_log_r or abs(el.y - mly) > max_log_r:
                    continue
                ex, ey = self.logical_to_screen(el.x, el.y)
                dist = math.hypot(sx - ex, sy - ey)
            if dist <= best_dist:
                best_dist, best_id = dist, eid
        return best_id

    def request_exit(self) -> bool:
        if not self.dirty: return False
        self.confirm_exit_modal = True
        return True

    MAP_VIEW_RADIUS_MILES: float = 0.1
    MAP_RADIUS_PRESETS: List[float] = [0.1, 0.25, 0.5, 0.75, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 50.0, 75.0, 100.0]

    def set_map_view_radius(self, radius_miles: float):
        radius_miles = max(0.01, min(1000.0, float(radius_miles)))
        self.map_view_radius_miles = radius_miles
        if self.gps_picker_modal:
            self.gps_picker_modal.view_radius_miles = radius_miles
        scale = self.get_map_scale_logical_per_mile()
        self.status_toast = f"1x View radius set to {radius_miles:g} mi ({scale:.2f} logical units/mi)."

    def step_map_view_radius(self, step: int = 1):
        cur = getattr(self, "map_view_radius_miles", self.MAP_VIEW_RADIUS_MILES)
        idx = min(range(len(self.MAP_RADIUS_PRESETS)), key=lambda i: abs(self.MAP_RADIUS_PRESETS[i] - cur))
        new_idx = max(0, min(len(self.MAP_RADIUS_PRESETS) - 1, idx + step))
        self.set_map_view_radius(self.MAP_RADIUS_PRESETS[new_idx])

    def cycle_map_view_radius(self, step: int = 1):
        cur = getattr(self, "map_view_radius_miles", self.MAP_VIEW_RADIUS_MILES)
        idx = min(range(len(self.MAP_RADIUS_PRESETS)), key=lambda i: abs(self.MAP_RADIUS_PRESETS[i] - cur))
        new_idx = (idx + step) % len(self.MAP_RADIUS_PRESETS)
        self.set_map_view_radius(self.MAP_RADIUS_PRESETS[new_idx])

    def get_map_scale_logical_per_mile(self) -> float:
        """Returns the layout scale (logical grid units per mile) such that at layout
        zoom level 1.0, the user can see a map_view_radius_miles radius on the screen."""
        view_radius_px = min(self.width, self.height) / 2.0
        radius_miles = max(0.1, getattr(self, "map_view_radius_miles", self.MAP_VIEW_RADIUS_MILES))
        pixels_per_mile = view_radius_px / radius_miles
        return pixels_per_mile / LOGICAL_GRID_SCALE

    def estimate_position_from_gps(self, target_lat: float, target_lon: float) -> Tuple[int, int, Tuple[int, int]]:
        """Estimates logical grid coordinates (lx, ly) and screen coordinates (sx, sy) for a target GPS coordinate
        based on the user-configurable view radius scale at layout zoom level 1.0. If the estimated position goes beyond zoom
        capability, places the new element in the vicinity of the last placed element unconnected."""
        ref_el = None
        if getattr(self, "last_placed_element_id", None) and self.last_placed_element_id in self.engine.elements:
            cand = self.engine.elements[self.last_placed_element_id]
            if getattr(cand, "gps", None) and len(cand.gps) == 2:
                ref_el = cand
        if ref_el is None and self.engine.elements:
            gps_elems = [el for el in self.engine.elements.values() if getattr(el, "gps", None) and len(el.gps) == 2]
            if gps_elems:
                ref_el = gps_elems[-1]

        if ref_el is None:
            center_sx = self.width // 2
            center_sy = self.height // 2
            clx, cly = self.screen_to_logical(center_sx, center_sy)
            est_lx = int(round(clx))
            est_ly = int(round(cly))
            self.last_estimate_beyond_zoom = False
            self.last_estimate_dist_miles = 0.0
            return est_lx, est_ly, (center_sx, center_sy)

        ref_lx = float(ref_el.x)
        ref_ly = float(ref_el.y)
        if getattr(ref_el, "gps", None) and len(ref_el.gps) == 2:
            ref_lat, ref_lon = float(ref_el.gps[0]), float(ref_el.gps[1])
        else:
            ref_lat, ref_lon = self.last_selected_gps

        d_lat = target_lat - ref_lat
        d_lon = target_lon - ref_lon
        lat_mid_rad = math.radians((target_lat + ref_lat) / 2.0)
        d_lat_miles = d_lat * 69.0
        d_lon_miles = d_lon * 69.0 * math.cos(lat_mid_rad)
        dist_miles = math.hypot(d_lon_miles, d_lat_miles)

        scale_lpm = self.get_map_scale_logical_per_mile()
        raw_lx = ref_lx + d_lon_miles * scale_lpm
        raw_ly = ref_ly - d_lat_miles * scale_lpm

        # Maximum viewable radius in miles at min_zoom
        min_z = max(1e-4, getattr(self, "min_zoom", 0.0175))
        radius_miles = max(0.1, getattr(self, "map_view_radius_miles", self.MAP_VIEW_RADIUS_MILES))
        max_visible_radius_miles = radius_miles / min_z
        view_radius_px = min(self.width, self.height) / 2.0
        max_logical_span = view_radius_px / (LOGICAL_GRID_SCALE * min_z)

        if dist_miles > max_visible_radius_miles or math.hypot(raw_lx - ref_lx, raw_ly - ref_ly) > max_logical_span:
            # Beyond zoom capability: place in vicinity of last placed element, unconnected
            self.last_estimate_beyond_zoom = True
            if dist_miles > 1e-6:
                ux = d_lon_miles / dist_miles
                uy = -d_lat_miles / dist_miles
            else:
                ux, uy = 1.0, 0.0
            vicinity_dist = 6.0
            est_lx = int(round(ref_lx + ux * vicinity_dist))
            est_ly = int(round(ref_ly + uy * vicinity_dist))
        else:
            self.last_estimate_beyond_zoom = False
            est_lx = int(round(raw_lx))
            est_ly = int(round(raw_ly))

        self.last_estimate_dist_miles = dist_miles
        sx, sy = self.logical_to_screen(est_lx, est_ly)
        return est_lx, est_ly, (sx, sy)

        first_lon, first_lat = points[0][0], points[0][1]
        if all(abs(p[0] - first_lon) < 1e-7 and abs(p[1] - first_lat) < 1e-7 for p in points):
            lon0, lat0, x0, y0 = points[0]
            d_lat = target_lat - lat0
            d_lon = target_lon - lon0
            lat_mid_rad = math.radians((target_lat + lat0) / 2.0)
            d_lat_miles = d_lat * 69.0
            d_lon_miles = d_lon * 69.0 * math.cos(lat_mid_rad)
            scale = getattr(LayoutTopologyAssistant, "LOGICAL_UNITS_PER_MILE", 4.0)
            est_lx = int(round(x0 + d_lon_miles * scale))
            est_ly = int(round(y0 - d_lat_miles * scale))
            sx, sy = self.logical_to_screen(est_lx, est_ly)
            return est_lx, est_ly, (sx, sy)

        mean_lon = sum(p[0] for p in points) / len(points)
        mean_lat = sum(p[1] for p in points) / len(points)
        mean_x = sum(p[2] for p in points) / len(points)
        mean_y = sum(p[3] for p in points) / len(points)

        u = [p[0] - mean_lon for p in points]
        v = [p[1] - mean_lat for p in points]
        dx = [p[2] - mean_x for p in points]
        dy = [p[3] - mean_y for p in points]

        s_uu = sum(ui * ui for ui in u)
        s_vv = sum(vi * vi for vi in v)
        s_uv = sum(ui * vi for ui, vi in zip(u, v))
        det = s_uu * s_vv - s_uv * s_uv

        if abs(det) > 1e-12:
            s_ux = sum(ui * dxi for ui, dxi in zip(u, dx))
            s_vx = sum(vi * dxi for vi, dxi in zip(v, dx))
            s_uy = sum(ui * dyi for ui, dyi in zip(u, dy))
            s_vy = sum(vi * dyi for vi, dyi in zip(v, dy))

            a = (s_vv * s_ux - s_uv * s_vx) / det
            b = (s_uu * s_vx - s_uv * s_ux) / det
            c = (s_vv * s_uy - s_uv * s_vy) / det
            d = (s_uu * s_vy - s_uv * s_uy) / det

            tu = target_lon - mean_lon
            tv = target_lat - mean_lat
            est_lx = int(round(mean_x + a * tu + b * tv))
            est_ly = int(round(mean_y + c * tu + d * tv))
        else:
            var_u = s_uu
            var_v = s_vv
            if var_u >= var_v and var_u > 1e-12:
                slope_x = sum(ui * dxi for ui, dxi in zip(u, dx)) / var_u
                slope_y = sum(ui * dyi for ui, dyi in zip(u, dy)) / var_u
                tu = target_lon - mean_lon
                est_lx = int(round(mean_x + slope_x * tu))
                est_ly = int(round(mean_y + slope_y * tu))
            elif var_v > 1e-12:
                slope_x = sum(vi * dxi for vi, dxi in zip(v, dx)) / var_v
                slope_y = sum(vi * dyi for vi, dyi in zip(v, dy)) / var_v
                tv = target_lat - mean_lat
                est_lx = int(round(mean_x + slope_x * tv))
                est_ly = int(round(mean_y + slope_y * tv))
            else:
                nearest = min(points, key=lambda p: math.hypot(p[0] - target_lon, p[1] - target_lat))
                d_lat_miles = (target_lat - nearest[1]) * 69.0
                d_lon_miles = (target_lon - nearest[0]) * 69.0 * math.cos(math.radians(nearest[1]))
                scale = getattr(LayoutTopologyAssistant, "LOGICAL_UNITS_PER_MILE", 4.0)
                est_lx = int(round(nearest[2] + d_lon_miles * scale))
                est_ly = int(round(nearest[3] - d_lat_miles * scale))

        sx, sy = self.logical_to_screen(est_lx, est_ly)
        return est_lx, est_ly, (sx, sy)

    def _estimate_layout_pos_for_map(self, lat: float, lon: float) -> Tuple[int, int]:
        lx, ly, _ = self.estimate_position_from_gps(lat, lon)
        return lx, ly

    def _apply_gps_modal_pick(self, gm: InteractiveGPSMapModal, mx: int, my: int):
        """Picks (or snaps to nearest OSM node) at screen position (mx, my) inside the GPS modal."""
        lat_v, lon_v, snap_desc = gm.get_pick_coords_at_screen(mx, my)
        gm.picked_lat, gm.picked_lon = lat_v, lon_v
        self._record_last_gps_pick(lat_v, lon_v, zoom=gm.zoom)
        if gm.mode == "pick" and gm.on_pick_cb:
            gm.on_pick_cb(lat_v, lon_v)
        if snap_desc:
            self.status_toast = f"Snapped GPS to {snap_desc} ({lat_v:.6f}, {lon_v:.6f})."
        else:
            self.status_toast = f"Picked GPS ({lat_v:.6f}, {lon_v:.6f})."

    def _close_gps_modal(self):
        if self.gps_picker_modal:
            gm = self.gps_picker_modal
            self.last_map_zoom = max(3, min(19, int(gm.zoom)))
            if getattr(self, "last_map_picked_gps", None) is None:
                self.last_map_picked_gps = (gm.picked_lat, gm.picked_lon)
            save_creator_last_gps_view(
                gps=self.last_map_picked_gps,
                zoom=self.last_map_zoom,
                state_filepath=getattr(self, "creator_state_filepath", CREATOR_STATE_FILE),
                layout_filepath=getattr(self, "layout_filepath", None),
            )
            self.gps_picker_modal = None

    def open_big_map(self):
        """Opens the full-screen Big Map for picking geographic locations and defining layout elements."""
        if getattr(self, "last_map_picked_gps", None) is not None:
            start_lat, start_lon = self.last_map_picked_gps
            start_zoom = getattr(self, "last_map_zoom", 15)
        else:
            gps_pts = [el.gps for el in self.engine.elements.values() if getattr(el, "gps", None) and len(el.gps) == 2]
            if gps_pts:
                avg_lat = sum(p[0] for p in gps_pts) / len(gps_pts)
                avg_lon = sum(p[1] for p in gps_pts) / len(gps_pts)
                start_lat, start_lon = avg_lat, avg_lon
            else:
                start_lat, start_lon = self.last_selected_gps
            start_zoom = 15

        self.gps_picker_modal = InteractiveGPSMapModal(
            tile_mgr=self.tile_map_mgr,
            start_lat=start_lat,
            start_lon=start_lon,
            all_elements=self.engine.elements,
            on_create_element_cb=self._create_element_from_big_map,
            estimate_layout_pos_cb=self._estimate_layout_pos_for_map,
            mode="create",
            zoom=start_zoom,
            view_radius_miles=getattr(self, "map_view_radius_miles", 0.5),
            on_radius_change_cb=self.set_map_view_radius,
        )
        self.status_toast = "Big Map: Pick a location on the map, then choose an element type to define."

    def _create_element_from_big_map(self, elem_type: str, lat: float, lon: float):
        """Creates a new layout element from Big Map coordinates, estimates its grid position, and opens its editor with GPS filled."""
        picked_zoom = self.gps_picker_modal.zoom if self.gps_picker_modal else None
        self._record_last_gps_pick(lat, lon, zoom=picked_zoom)
        self.gps_picker_modal = None
        est_lx, est_ly, (sx, sy) = self.estimate_position_from_gps(lat, lon)
        is_beyond = getattr(self, "last_estimate_beyond_zoom", False)
        dist_mi = getattr(self, "last_estimate_dist_miles", 0.0)

        target_sx = self.width // 2
        target_sy = self.height // 2
        wx = est_lx * LOGICAL_GRID_SCALE
        wy = est_ly * LOGICAL_GRID_SCALE
        self.cam_x = target_sx - wx * self.zoom
        self.cam_y = target_sy - wy * self.zoom
        screen_pos = (target_sx, target_sy)

        self.create_element_at(elem_type, est_lx, est_ly, screen_pos, initial_gps=(lat, lon), auto_connect=(not is_beyond))
        new_id = next(iter(self.selected_ids)) if self.selected_ids else elem_type

        if is_beyond:
            self.status_toast = f"Target GPS is {dist_mi:.0f}mi away (beyond zoom limits). Placed {elem_type} '{new_id}' in vicinity at ({est_lx}, {est_ly}) unconnected."
        else:
            self.status_toast = f"Defined {elem_type} '{new_id}' from Big Map at GPS ({lat:.6f}, {lon:.6f}) -> Grid ({est_lx}, {est_ly}) [{dist_mi:.1f}mi]."

    def _open_gps_picker_for_editor(self):
        if not self.inplace_editor:
            return
        if getattr(self, "last_map_picked_gps", None) is not None:
            lat, lon = self.last_map_picked_gps
        else:
            lat, lon = self.inplace_editor.get_initial_gps()
        start_zoom = max(3, min(19, int(getattr(self, "last_map_zoom", 15) or 15)))
        self.gps_picker_modal = InteractiveGPSMapModal(
            tile_mgr=self.tile_map_mgr,
            start_lat=lat,
            start_lon=lon,
            all_elements=self.engine.elements,
            on_pick_cb=self.inplace_editor.apply_picked_gps,
            mode="pick",
            zoom=start_zoom,
        )

    def _get_topmost_ui_layer_at(self, mx: int, my: int, ignore_hud: bool = False) -> Optional[str]:
        """Return topmost interactive Creator UI layer at (mx, my), or None if cursor is over empty/layout canvas."""
        if (
            getattr(self, "confirm_exit_modal", False)
            or getattr(self, "confirm_new_modal", False)
            or getattr(self, "confirm_load_modal", False)
            or getattr(self, "confirm_discovery_modal", False)
            or getattr(self, "special_loco_modal", None)
            or getattr(self, "banc_coverage_modal", None)
            or getattr(self, "frag_picker_modal", None)
            or getattr(self, "gps_picker_modal", None)
        ):
            return "modal"
        if getattr(self, "file_prompt_mode", False):
            return "file_prompt"
        if not ignore_hud and my < getattr(self, "hud_bar_height", 50):
            return "hud"
        vp_r = getattr(self, "verification_panel_rect", None)
        if (
            getattr(self, "show_verification_panel", False)
            and vp_r is not None
            and vp_r.width > 0
            and vp_r.collidepoint(mx, my)
        ):
            return "verification_panel"
        ied = getattr(self, "inplace_editor", None)
        if (
            ied
            and getattr(ied, "panel_rect", None)
            and ied.panel_rect.width > 0
            and ied.panel_rect.collidepoint(mx, my)
        ):
            return "inplace_editor"
        pb_r = getattr(self, "playback_bar_rect", None)
        if (
            getattr(self, "playback_packets", None)
            and pb_r is not None
            and pb_r.width > 0
            and pb_r.collidepoint(mx, my)
        ):
            return "playback_bar"
        tb_r = getattr(self, "_train_board_panel_rect", None)
        if tb_r is not None and tb_r.width > 0 and tb_r.collidepoint(mx, my):
            return "train_board"
        return None

    def handle_events(self) -> bool:
        win_mgr = getattr(self, "window_state", None)
        for event in pygame.event.get():
            if win_mgr is not None:
                win_res = win_mgr.handle_event(pygame, event)
                if win_res is not None:
                    self.width, self.height = win_res
                    self.screen = pygame.display.get_surface() or self.screen
                    self._cached_render_state = None
                    continue
            if event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.KEYDOWN):
                self._cached_render_state = None
            if event.type == pygame.QUIT:
                if not self.request_exit(): return False
            elif event.type == pygame.VIDEORESIZE:
                self.width, self.height = max(640, int(event.w)), max(420, int(event.h))
                self.screen = pygame.display.get_surface() or self.screen
            elif event.type == getattr(pygame, "DROPFILE", -1):
                self.handle_dropped_file(getattr(event, "file", None))
            elif event.type == pygame.MOUSEWHEEL:
                mx, my = pygame.mouse.get_pos()
                if self.confirm_exit_modal or self.confirm_new_modal or self.confirm_load_modal or getattr(self, "confirm_discovery_modal", False): continue
                if getattr(self, "special_loco_modal", None):
                    self.special_loco_modal.handle_scroll(event.y)
                    continue
                if self.banc_coverage_modal:
                    if hasattr(self.banc_coverage_modal, "handle_scroll"):
                        self.banc_coverage_modal.handle_scroll(event.y, mx, my)
                    elif hasattr(self.banc_coverage_modal, "handle_mouse_wheel"):
                        self.banc_coverage_modal.handle_mouse_wheel(event)
                    continue
                if self.frag_picker_modal:
                    self.frag_picker_modal.handle_scroll(event.y)
                    continue
                if self.gps_picker_modal:
                    self.gps_picker_modal.zoom_at_point(mx, my, 1 if event.y > 0 else -1)
                    continue

                mods = pygame.key.get_mods()
                is_shift_wheel = bool((mods & pygame.KMOD_SHIFT) or (mods & pygame.KMOD_LSHIFT) or (mods & pygame.KMOD_RSHIFT))
                top_layer = self._get_topmost_ui_layer_at(mx, my)
                if top_layer in ("verification_panel", "playback_bar") or (top_layer == "hud" and not is_shift_wheel):
                    continue

                if self.inplace_editor:
                    for idx, r in enumerate(self.inplace_editor.field_rects):
                        if r.collidepoint(mx, my):
                            self.inplace_editor.cycle_field_by_wheel(idx, 1 if event.y > 0 else -1)
                            break
                    continue

                if top_layer == "train_board":
                    page_step = max(1, self._train_board_avail_rows)
                    delta = -2 if event.y > 0 else 2
                    max_scroll = max(0, self._train_board_total_items - page_step)
                    self._train_board_scroll_offset = max(0, min(max_scroll, self._train_board_scroll_offset + delta))
                    continue

                if is_shift_wheel:
                    direction = 1 if event.y > 0 else -1
                    if not self.rotate_selected_track(direction, mx, my):
                        self.status_toast = "Select a track or multiple elements to rotate in 45° increments (Shift + Scroll)."
                    continue

                factor = 1.14 if event.y > 0 else (1.0 / 1.14)
                self.zoom_at_cursor((mx, my), factor)
            elif event.type == pygame.KEYDOWN:
                if self.confirm_exit_modal:
                    if event.key == pygame.K_s:
                        self.save_current_layout()
                        return False
                    elif event.key in (pygame.K_d, pygame.K_y, pygame.K_RETURN): return False
                    elif event.key in (pygame.K_ESCAPE, pygame.K_n): self.confirm_exit_modal = False
                elif self.confirm_new_modal:
                    if event.key == pygame.K_s:
                        self._handle_save_and_new()
                    elif event.key in (pygame.K_d, pygame.K_y):
                        self.confirm_new_modal = False
                        self.new_layout(force=True)
                    elif event.key in (pygame.K_ESCAPE, pygame.K_n):
                        self.confirm_new_modal = False
                elif self.confirm_load_modal:
                    if event.key == pygame.K_s:
                        self._handle_save_and_load()
                    elif event.key in (pygame.K_d, pygame.K_y):
                        self._handle_discard_and_load()
                    elif event.key in (pygame.K_ESCAPE, pygame.K_n):
                        self.confirm_load_modal = False
                        self.pending_load_target = None
                elif getattr(self, "confirm_discovery_modal", False):
                    if event.key in (pygame.K_y, pygame.K_RETURN, pygame.K_KP_ENTER):
                        self.confirm_incorporate_discovery()
                    elif event.key in (pygame.K_ESCAPE, pygame.K_n):
                        self.dismiss_discovery_offer()
                elif getattr(self, "special_loco_modal", None):
                    self.special_loco_modal.handle_key_down(event)
                elif self.banc_coverage_modal:
                    self.banc_coverage_modal.handle_key_down(event)
                elif self.frag_picker_modal:
                    frag_to_load = self.frag_picker_modal.handle_key_down(event)
                    if frag_to_load:
                        self.load_and_merge_fragment(frag_to_load)
                elif self.gps_picker_modal:
                    if event.key == pygame.K_ESCAPE:
                        if self.gps_picker_modal.show_element_selector:
                            self.gps_picker_modal.show_element_selector = False
                        else:
                            self._close_gps_modal()
                    elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                        if self.gps_picker_modal.mode == "create":
                            if not self.gps_picker_modal.show_element_selector:
                                self.gps_picker_modal.show_element_selector = True
                        else:
                            gm = self.gps_picker_modal
                            self._record_last_gps_pick(gm.picked_lat, gm.picked_lon, zoom=gm.zoom)
                            if gm.on_pick_cb:
                                gm.on_pick_cb(gm.picked_lat, gm.picked_lon)
                            self.gps_picker_modal = None
                    elif not self.gps_picker_modal.show_element_selector:
                        if event.key in (pygame.K_MINUS, pygame.K_KP_MINUS, pygame.K_LEFTBRACKET):
                            self.gps_picker_modal.step_view_radius(-1)
                        elif event.key in (pygame.K_EQUALS, pygame.K_PLUS, pygame.K_KP_PLUS, pygame.K_RIGHTBRACKET):
                            self.gps_picker_modal.step_view_radius(+1)
                        elif event.key == pygame.K_r:
                            self.gps_picker_modal.cycle_view_radius(+1)
                        elif event.key == pygame.K_z and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_ALT)):
                            mr = self.gps_picker_modal.map_rect
                            self.gps_picker_modal.zoom_at_point(mr.centerx, mr.centery, 1)
                        elif event.key == pygame.K_x and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_ALT)):
                            mr = self.gps_picker_modal.map_rect
                            self.gps_picker_modal.zoom_at_point(mr.centerx, mr.centery, -1)
                    elif self.gps_picker_modal.show_element_selector:
                        sel_keys = {
                            pygame.K_1: "track",
                            pygame.K_2: "turnout",
                            pygame.K_3: "signal",
                            pygame.K_4: "crossing",
                            pygame.K_5: "base",
                            pygame.K_6: "station",
                            pygame.K_7: "bridge",
                            pygame.K_8: "diamond",
                            pygame.K_9: "label",
                            pygame.K_0: "track_jump",
                            pygame.K_d: "ptc_datetime",
                            pygame.K_c: "chat",
                        }
                        if event.key in sel_keys:
                            chosen = sel_keys[event.key]
                            if self.gps_picker_modal.on_create_element_cb:
                                self.gps_picker_modal.on_create_element_cb(
                                    chosen,
                                    self.gps_picker_modal.picked_lat,
                                    self.gps_picker_modal.picked_lon
                                )
                elif self.train_assign_active:
                    self._handle_train_assign_keydown(event)
                elif self.file_prompt_mode:
                    self._handle_file_prompt_keydown(event)
                elif self.inplace_editor:
                    self._handle_editor_keydown(event)
                else:
                    if not self._handle_canvas_keydown(event): return False
            elif event.type == pygame.MOUSEBUTTONDOWN:
                if self.train_assign_active and event.button == 1:
                    self._handle_train_assign_mouse_down(event)
                    continue
                if self.confirm_exit_modal and event.button == 1:
                    mx, my = event.pos
                    for bkey, r in self.exit_modal_buttons.items():
                        if r.collidepoint(mx, my):
                            if bkey == "save_exit":
                                self.save_current_layout()
                                return False
                            elif bkey == "discard_exit": return False
                            elif bkey == "cancel_exit": self.confirm_exit_modal = False
                    continue
                if self.confirm_new_modal and event.button == 1:
                    mx, my = event.pos
                    for bkey, r in self.new_modal_buttons.items():
                        if r.collidepoint(mx, my):
                            if bkey == "save_new":
                                self._handle_save_and_new()
                            elif bkey == "discard_new":
                                self.confirm_new_modal = False
                                self.new_layout(force=True)
                            elif bkey == "cancel_new":
                                self.confirm_new_modal = False
                    continue
                if self.confirm_load_modal and event.button == 1:
                    mx, my = event.pos
                    for bkey, r in self.load_modal_buttons.items():
                        if r.collidepoint(mx, my):
                            if bkey == "save_load":
                                self._handle_save_and_load()
                            elif bkey == "discard_load":
                                self._handle_discard_and_load()
                            elif bkey == "cancel_load":
                                self.confirm_load_modal = False
                                self.pending_load_target = None
                    continue
                if getattr(self, "confirm_discovery_modal", False) and event.button == 1:
                    mx, my = event.pos
                    for bkey, r in getattr(self, "discovery_modal_buttons", {}).items():
                        if r.collidepoint(mx, my):
                            if bkey == "incorporate":
                                self.confirm_incorporate_discovery()
                            elif bkey == "skip":
                                self.dismiss_discovery_offer()
                    continue
                self._handle_mouse_down(event)
            elif event.type == pygame.KEYUP:
                if event.key in (pygame.K_LEFT, pygame.K_RIGHT, pygame.K_UP, pygame.K_DOWN, pygame.K_LSHIFT, pygame.K_RSHIFT):
                    self._shift_arrow_repeat_ts = 0.0
                    if self._shift_arrow_moved_during_hold:
                        self._shift_arrow_moved_during_hold = False
                        for sid in self.selected_ids:
                            el = self.engine.elements.get(sid)
                            if el and el.elem_type not in SYSTEM_LIST_TYPES:
                                LayoutTopologyAssistant.auto_suggest_connections(el, self.engine.elements)
                        self.crank_engine()
            elif event.type == pygame.MOUSEBUTTONUP:
                self._handle_mouse_up(event)
            elif event.type == pygame.MOUSEMOTION:
                self._handle_mouse_motion(event)

        if (not self.inplace_editor and not self.file_prompt_mode and not self.confirm_exit_modal
                and not self.confirm_new_modal and not self.confirm_load_modal
                and not getattr(self, "confirm_discovery_modal", False)
                and not self.frag_picker_modal and not self.banc_coverage_modal
                and not getattr(self, "special_loco_modal", None)
                and not self.gps_picker_modal and not self.train_assign_active):
            keys = pygame.key.get_pressed()
            shift_held = bool(keys[pygame.K_LSHIFT] or keys[pygame.K_RSHIFT])
            if shift_held:
                if self.selected_ids and self._shift_arrow_repeat_ts > 0.0 and time.time() >= self._shift_arrow_repeat_ts:
                    dx = (-0.5 if keys[pygame.K_LEFT] else 0.0) + (0.5 if keys[pygame.K_RIGHT] else 0.0)
                    dy = (-0.5 if keys[pygame.K_UP] else 0.0) + (0.5 if keys[pygame.K_DOWN] else 0.0)
                    if dx != 0 or dy != 0:
                        self.move_selected_elements(dx, dy, push_undo=False, auto_connect=False)
                        self._shift_arrow_repeat_ts = time.time() + 0.07
                        self._shift_arrow_moved_during_hold = True
            else:
                pan_speed = 10.0
                if keys[pygame.K_LEFT]: self.cam_x += pan_speed
                if keys[pygame.K_RIGHT]: self.cam_x -= pan_speed
                if keys[pygame.K_UP]: self.cam_y += pan_speed
                if keys[pygame.K_DOWN]: self.cam_y -= pan_speed
        return True

    def open_file_prompt(self, mode: str, default_buffer: str = ""):
        """Opens a file prompt with autocompletion suggestions initialized."""
        self.file_prompt_mode = mode
        self.file_prompt_buffer = default_buffer
        self.file_prompt_selected_idx = -1
        self._file_prompt_last_click_cand = None
        self._file_prompt_last_click_ts = 0.0
        self._update_file_prompt_suggestions()

    def _update_file_prompt_suggestions(self):
        """Scans for matching files and directories to provide a suggested completion list."""
        if not self.file_prompt_mode or self.file_prompt_mode == "set_map_radius":
            self.file_prompt_suggestions = []
            self.file_prompt_selected_idx = -1
            self.file_prompt_suggestion_rects = []
            return

        mode = self.file_prompt_mode
        raw_buf = getattr(self, "file_prompt_buffer", "")
        clean_buf = raw_buf.strip()
        p_lower = clean_buf.lower()
        has_dir = ("/" in clean_buf or "\\" in clean_buf)

        matches = []
        try:
            if mode == "import_itcvl":
                if has_dir:
                    last_sep = max(clean_buf.rfind("/"), clean_buf.rfind("\\"))
                    dir_part = clean_buf[:last_sep + 1]
                    prefix = clean_buf[last_sep + 1:].lower()
                    search_dir = dir_part if os.path.isdir(dir_part) else (os.path.dirname(dir_part) or ".")
                    if os.path.isdir(search_dir):
                        for entry in sorted(os.listdir(search_dir), key=lambda s: s.lower()):
                            full_p = os.path.join(search_dir, entry)
                            if os.path.isdir(full_p):
                                if not entry.startswith((".", "__")):
                                    cand = f"{dir_part}{entry}/"
                                    if not prefix or prefix in entry.lower():
                                        matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                            elif entry.lower().endswith(".itcvl"):
                                cand = f"{dir_part}{entry}".replace("\\", "/")
                                if not prefix or prefix in entry.lower():
                                    matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                else:
                    found = sorted(glob.glob("*.itcvl") + glob.glob("itcvl/*.itcvl"))
                    for f in found:
                        cand = f.replace("\\", "/")
                        b_lower = os.path.basename(cand).lower()
                        if not p_lower:
                            matches.append((0, b_lower, cand))
                        elif b_lower.startswith(p_lower):
                            matches.append((0, b_lower, cand))
                        elif p_lower in b_lower:
                            matches.append((1, b_lower, cand))

            elif mode == "import_atcs":
                if has_dir:
                    last_sep = max(clean_buf.rfind("/"), clean_buf.rfind("\\"))
                    dir_part = clean_buf[:last_sep + 1]
                    prefix = clean_buf[last_sep + 1:].lower()
                    search_dir = dir_part if os.path.isdir(dir_part) else (os.path.dirname(dir_part) or ".")
                    if os.path.isdir(search_dir):
                        for entry in sorted(os.listdir(search_dir), key=lambda s: s.lower()):
                            full_p = os.path.join(search_dir, entry)
                            if os.path.isdir(full_p):
                                if not entry.startswith((".", "__")):
                                    cand = f"{dir_part}{entry}/"
                                    if not prefix or prefix in entry.lower():
                                        matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                            elif entry.lower().endswith(".lay"):
                                cand = f"{dir_part}{entry}".replace("\\", "/")
                                if not prefix or prefix in entry.lower():
                                    matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                else:
                    found = sorted(glob.glob("*.lay") + glob.glob("atcs/*.lay"))
                    for f in found:
                        cand = f.replace("\\", "/")
                        b_lower = os.path.basename(cand).lower()
                        if not p_lower:
                            matches.append((0, b_lower, cand))
                        elif b_lower.startswith(p_lower):
                            matches.append((0, b_lower, cand))
                        elif p_lower in b_lower:
                            matches.append((1, b_lower, cand))

            elif mode in ("load", "merge", "save_as"):
                if has_dir:
                    last_sep = max(clean_buf.rfind("/"), clean_buf.rfind("\\"))
                    dir_part = clean_buf[:last_sep + 1]
                    prefix = clean_buf[last_sep + 1:].lower()
                    search_dir = dir_part if os.path.isdir(dir_part) else (os.path.dirname(dir_part) or ".")
                    if os.path.isdir(search_dir):
                        for entry in sorted(os.listdir(search_dir), key=lambda s: s.lower()):
                            full_p = os.path.join(search_dir, entry)
                            if os.path.isdir(full_p):
                                if not entry.startswith((".", "__")):
                                    cand = f"{dir_part}{entry}/"
                                    if not prefix or prefix in entry.lower():
                                        matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                            elif entry.lower().endswith(".json"):
                                cand = f"{dir_part}{entry}".replace("\\", "/")
                                if not prefix or prefix in entry.lower():
                                    matches.append((0 if entry.lower().startswith(prefix) else 1, entry.lower(), cand))
                else:
                    cands = []
                    for p in sorted(glob.glob("layouts/*_layout.json")):
                        norm = p.replace("\\", "/")
                        if norm not in cands:
                            cands.append((0, norm))
                    for p in sorted(glob.glob("layouts/*.json")):
                        norm = p.replace("\\", "/")
                        if not any(norm == c[1] for c in cands):
                            cands.append((1, norm))
                    for p in sorted(glob.glob("*_layout.json")):
                        if os.path.basename(p).startswith("prefs_"):
                            continue
                        norm = p.replace("\\", "/")
                        if not any(norm == c[1] for c in cands):
                            cands.append((2, norm))
                    for root_f in ("complex_layout.json", "SoCalAll.json", "UPMOFAT.json", "up_yuma_0201_20.json"):
                        if os.path.exists(root_f) and not any(root_f == c[1] for c in cands):
                            cands.append((3, root_f))

                    for prio, cand in cands:
                        cand_lower = cand.lower()
                        b_lower = os.path.basename(cand_lower)
                        if not p_lower:
                            matches.append((prio, cand_lower, cand))
                        elif b_lower.startswith(p_lower):
                            matches.append((prio * 2, cand_lower, cand))
                        elif p_lower in cand_lower:
                            matches.append((prio * 2 + 1, cand_lower, cand))

            elif mode == "save_frag":
                frags_dir = getattr(self, "FRAGS_DIR", getattr(sys.modules.get("ApexBOSCreator", None), "FRAGS_DIR", FRAGS_DIR))
                search_dir = frags_dir if (os.path.exists(frags_dir) and not has_dir) else "."
                dir_prefix = ""
                prefix = clean_buf
                if has_dir:
                    last_sep = max(clean_buf.rfind("/"), clean_buf.rfind("\\"))
                    dir_part = clean_buf[:last_sep + 1]
                    prefix = clean_buf[last_sep + 1:]
                    search_dir = dir_part if os.path.isdir(dir_part) else (os.path.dirname(dir_part) or ".")
                    dir_prefix = dir_part
                if os.path.isdir(search_dir):
                    for entry in sorted(os.listdir(search_dir), key=lambda s: s.lower()):
                        if entry.startswith((".", "__")):
                            continue
                        full_path = os.path.join(search_dir, entry)
                        is_dir = os.path.isdir(full_path)
                        ext = os.path.splitext(entry)[1].lower()
                        if is_dir:
                            cand = f"{dir_prefix}{entry}/"
                        elif ext == ".json":
                            cand = f"{dir_prefix}{entry}".replace("\\", "/")
                        else:
                            continue
                        p_sub = prefix.lower()
                        e_sub = entry.lower()
                        if not p_sub:
                            matches.append((1 if is_dir else 2, e_sub, cand))
                        elif e_sub.startswith(p_sub):
                            matches.append((0 if is_dir else 1, e_sub, cand))
                        elif p_sub in e_sub:
                            matches.append((2 if is_dir else 3, e_sub, cand))

            elif mode == "load_log":
                search_dir = "."
                dir_prefix = ""
                prefix = clean_buf
                if has_dir:
                    last_sep = max(clean_buf.rfind("/"), clean_buf.rfind("\\"))
                    dir_part = clean_buf[:last_sep + 1]
                    prefix = clean_buf[last_sep + 1:]
                    search_dir = dir_part if os.path.isdir(dir_part) else (os.path.dirname(dir_part) or ".")
                    dir_prefix = dir_part
                if os.path.isdir(search_dir):
                    for entry in sorted(os.listdir(search_dir), key=lambda s: s.lower()):
                        if entry.startswith((".", "__")):
                            continue
                        full_path = os.path.join(search_dir, entry)
                        is_dir = os.path.isdir(full_path)
                        ext = os.path.splitext(entry)[1].lower()
                        if is_dir:
                            cand = f"{dir_prefix}{entry}/"
                        elif ext in {".log", ".jsonl", ".txt", ".json"}:
                            cand = f"{dir_prefix}{entry}".replace("\\", "/")
                        else:
                            continue
                        p_sub = prefix.lower()
                        e_sub = entry.lower()
                        if not p_sub:
                            matches.append((1 if is_dir else 2, e_sub, cand))
                        elif e_sub.startswith(p_sub):
                            matches.append((0 if is_dir else 1, e_sub, cand))
                        elif p_sub in e_sub:
                            matches.append((2 if is_dir else 3, e_sub, cand))
                if not dir_prefix:
                    try:
                        temp_dir = tempfile.gettempdir()
                        default_log = getattr(self.engine, "raw_log_filepath", os.path.join(temp_dir, "apexbos_raw_packets.log"))
                        if os.path.exists(default_log):
                            b_name = os.path.basename(default_log)
                            if not prefix or prefix.lower() in b_name.lower():
                                if default_log not in [m[2] for m in matches]:
                                    matches.append((1, b_name.lower(), default_log.replace("\\", "/")))
                    except Exception:
                        pass
        except Exception:
            pass

        matches.sort(key=lambda t: (t[0], t[1]))
        self.file_prompt_suggestions = [cand for _, _, cand in matches[:16]]

        if self.file_prompt_selected_idx >= len(self.file_prompt_suggestions):
            self.file_prompt_selected_idx = -1

    def _submit_file_prompt(self):
        """Executes the active file prompt action for the current buffer."""
        target_path = self.file_prompt_buffer.strip()
        if target_path and (target_path.endswith("/") or target_path.endswith("\\")):
            self.file_prompt_selected_idx = -1
            self._update_file_prompt_suggestions()
            return
        mode = self.file_prompt_mode
        if mode == "save_as" and not target_path:
            # Force the user to specify a filename rather than silently dismissing or saving empty
            self.status_toast = "Please enter a filename to save (Esc to cancel)."
            return
        self.file_prompt_mode = None
        self.file_prompt_suggestions = []
        self.file_prompt_selected_idx = -1
        self.file_prompt_browse_rect = pygame.Rect(0, 0, 0, 0)
        self._file_prompt_last_click_cand = None
        self._file_prompt_last_click_ts = 0.0
        if target_path:
            if mode == "save_as":
                self.save_current_layout(target_path)
                post_act = getattr(self, "pending_post_save_action", None)
                if post_act == "new_layout":
                    self.pending_post_save_action = None
                    self.new_layout(force=True)
                elif isinstance(post_act, tuple) and post_act[0] == "load":
                    self.pending_post_save_action = None
                    self._proceed_with_load_layout(post_act[1])
            elif mode == "save_frag":
                self.save_fragment(target_path)
            elif mode == "load":
                low_p = target_path.lower()
                if low_p.endswith(".itcvl"):
                    self.request_import_itcvl(target_path)
                elif low_p.endswith(".lay"):
                    self.request_import_atcs(target_path)
                else:
                    self.request_load_layout(target_path)
            elif mode == "import_itcvl":
                self.import_itcvl_layout(target_path)
            elif mode == "import_atcs":
                self.import_atcs_layout(target_path)
            elif mode == "merge":
                self.merge_layout_from_file(target_path)
            elif mode == "load_log":
                self.load_raw_packet_log(target_path)
            elif mode == "set_map_radius":
                try:
                    val = float(target_path)
                    if val > 0:
                        self.set_map_view_radius(val)
                    else:
                        self.status_toast = "[ERROR] Map radius must be positive."
                except ValueError:
                    self.status_toast = f"[ERROR] Invalid number for map radius: '{target_path}'"

    def handle_dropped_file(self, raw_path: Any) -> bool:
        """Handles a layout file dragged and dropped onto the Creator window (Windows/Linux/macOS)."""
        norm_fn = normalize_dropped_file_path
        if callable(norm_fn):
            path = norm_fn(raw_path)
        else:
            path = os.path.normpath(str(raw_path or "").strip()) if raw_path else None
        if not path or not os.path.isfile(path):
            self.status_toast = f"[ERROR] Dropped file not found: '{path or raw_path}'"
            return False

        # Dismiss transient prompts/pickers before opening the dropped layout
        self.file_prompt_mode = None
        self.file_prompt_suggestions = []
        self.file_prompt_selected_idx = -1
        self.file_prompt_browse_rect = pygame.Rect(0, 0, 0, 0)
        self.frag_picker_modal = None
        self.gps_picker_modal = None
        self.inplace_editor = None

        low = path.lower()
        if low.endswith(".itcvl"):
            self.request_import_itcvl(path)
            return True
        if low.endswith(".lay"):
            self.request_import_atcs(path)
            return True
        if low.endswith(".json"):
            self.request_load_layout(path)
            return True

        # Fallback: verify if extensionless/other file is valid JSON layout data
        try:
            with open(path, "r", encoding="utf-8") as f:
                probe = json.load(f)
            if isinstance(probe, dict) and any(k in probe for k in ("elements", "layout_filename", "tracks", "switches")):
                self.request_load_layout(path)
                return True
        except Exception:
            pass

        self.status_toast = f"[ERROR] Unsupported dropped file '{os.path.basename(path)}' (drop .json, .itcvl, or .lay)."
        return False

    def _browse_active_file_prompt(self) -> bool:
        """Opens the native OS file dialog for the active Creator file prompt and applies selection."""
        mode = self.file_prompt_mode
        if not mode or mode == "set_map_radius":
            return False
        if not callable(open_native_file_dialog):
            self.status_toast = "[ERROR] Native file dialog helper unavailable."
            return False

        buf = (self.file_prompt_buffer or "").strip()
        init_dir = None
        init_file = None
        if buf:
            exp_buf = os.path.expanduser(buf)
            if os.path.isdir(exp_buf):
                init_dir = exp_buf
            else:
                cand_dir = os.path.dirname(exp_buf)
                if cand_dir and os.path.isdir(cand_dir):
                    init_dir = cand_dir
                init_file = os.path.basename(exp_buf) or None

        if not init_dir:
            if mode == "save_frag":
                os.makedirs(FRAGS_DIR, exist_ok=True)
                init_dir = FRAGS_DIR
            elif mode == "load_log":
                init_dir = tempfile.gettempdir()
            elif getattr(self, "layout_filepath", None) and os.path.isdir(os.path.dirname(os.path.abspath(self.layout_filepath))):
                init_dir = os.path.dirname(os.path.abspath(self.layout_filepath))
            else:
                cand_layouts = os.path.join(os.getcwd(), "layouts")
                init_dir = cand_layouts if os.path.isdir(cand_layouts) else os.getcwd()

        dlg_mode = "save" if mode in ("save_as", "save_frag") else "open"
        default_ext = ".json" if mode in ("save_as", "save_frag") else None
        specs = {
            "save_as": ("Save Layout As", [("ApexBOS Layout JSON", "*.json"), ("All Files", "*.*")]),
            "save_frag": ("Save Layout Fragment", [("Fragment JSON", "*.json"), ("All Files", "*.*")]),
            "load": ("Open Layout File", [("Layout Files", "*.json *.itcvl *.lay"), ("ApexBOS Layout JSON", "*.json"), ("ITCVL Layout", "*.itcvl"), ("ATCS Layout", "*.lay"), ("All Files", "*.*")]),
            "import_itcvl": ("Import ITCVL Layout", [("ITCVL Layout", "*.itcvl"), ("All Files", "*.*")]),
            "import_atcs": ("Import ATCS (.lay) Layout", [("ATCS Layout", "*.lay"), ("All Files", "*.*")]),
            "merge": ("Merge Layout File", [("ApexBOS Layout JSON", "*.json"), ("All Files", "*.*")]),
            "load_log": ("Open Raw Packet Log", [("Packet Log Files", "*.log *.jsonl *.txt"), ("All Files", "*.*")]),
        }
        title, filetypes = specs.get(mode, ("Select File", [("All Files", "*.*")]))
        if mode == "save_as" and not init_file and getattr(self, "layout_filepath", None):
            init_file = os.path.basename(self.layout_filepath)

        dlg_runner = invoke_file_dialog_with_pump if callable(invoke_file_dialog_with_pump) else (lambda fn, pygame_mod=None, **kw: fn(**kw))
        selected = dlg_runner(
            open_native_file_dialog,
            pygame_mod=pygame,
            mode=dlg_mode,
            title=title,
            initial_dir=init_dir,
            initial_file=init_file,
            default_ext=default_ext,
            filetypes=filetypes,
        )

        if not selected:
            return False

        self.file_prompt_buffer = selected
        self._submit_file_prompt()
        return True

    def _handle_file_prompt_mouse_down(self, pos: Tuple[int, int]) -> bool:
        """Handles mouse clicks on the Browse button and file prompt suggestions."""
        mx, my = pos
        if self.file_prompt_mode and self.file_prompt_mode != "set_map_radius":
            br = getattr(self, "file_prompt_browse_rect", pygame.Rect(0, 0, 0, 0))
            if br.width > 0 and br.collidepoint(mx, my):
                self._browse_active_file_prompt()
                return True
        ir = getattr(self, "file_prompt_input_rect", pygame.Rect(0, 0, 0, 0))
        if ir.width > 0 and ir.collidepoint(mx, my):
            self._get_text_editor().click_in_box("file_prompt", self.file_prompt_buffer, mx)
            return True
        for r, cand in getattr(self, "file_prompt_suggestion_rects", []):
            if r.collidepoint(mx, my):
                now = time.time()
                is_dir = cand.endswith("/") or cand.endswith("\\")
                is_dbl = (
                    not is_dir
                    and cand == getattr(self, "_file_prompt_last_click_cand", None)
                    and (now - float(getattr(self, "_file_prompt_last_click_ts", 0.0))) <= 0.4
                )
                self.file_prompt_buffer = cand
                if is_dbl:
                    self._file_prompt_last_click_cand = None
                    self._file_prompt_last_click_ts = 0.0
                    self._submit_file_prompt()
                    return True
                if is_dir:
                    self._file_prompt_last_click_cand = None
                    self._file_prompt_last_click_ts = 0.0
                    self.file_prompt_selected_idx = -1
                else:
                    self._file_prompt_last_click_cand = cand
                    self._file_prompt_last_click_ts = now
                    try:
                        self.file_prompt_selected_idx = self.file_prompt_suggestions.index(cand)
                    except ValueError:
                        self.file_prompt_selected_idx = -1
                self._update_file_prompt_suggestions()
                return True
        return False

    def _handle_file_prompt_keydown(self, event: pygame.event.Event):
        if event.key == pygame.K_TAB:
            if getattr(self, "file_prompt_suggestions", None):
                if 0 <= self.file_prompt_selected_idx < len(self.file_prompt_suggestions):
                    self.file_prompt_selected_idx = (self.file_prompt_selected_idx + 1) % len(self.file_prompt_suggestions)
                else:
                    self.file_prompt_selected_idx = 0
                self.file_prompt_buffer = self.file_prompt_suggestions[self.file_prompt_selected_idx]
            return
        elif event.key == pygame.K_UP:
            if getattr(self, "file_prompt_suggestions", None):
                if self.file_prompt_selected_idx <= 0:
                    self.file_prompt_selected_idx = len(self.file_prompt_suggestions) - 1
                else:
                    self.file_prompt_selected_idx -= 1
                self.file_prompt_buffer = self.file_prompt_suggestions[self.file_prompt_selected_idx]
            return
        elif event.key == pygame.K_DOWN:
            if getattr(self, "file_prompt_suggestions", None):
                if self.file_prompt_selected_idx >= len(self.file_prompt_suggestions) - 1:
                    self.file_prompt_selected_idx = 0
                else:
                    self.file_prompt_selected_idx += 1
                self.file_prompt_buffer = self.file_prompt_suggestions[self.file_prompt_selected_idx]
            return
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_file_prompt()
        elif event.key == pygame.K_ESCAPE:
            self.file_prompt_mode = None
            self.file_prompt_suggestions = []
            self.file_prompt_selected_idx = -1
            self.file_prompt_browse_rect = pygame.Rect(0, 0, 0, 0)
            self._file_prompt_last_click_cand = None
            self._file_prompt_last_click_ts = 0.0
            self.pending_post_save_action = None
            self.status_toast = "File operation cancelled."
        else:
            new_fb, handled, changed = self._get_text_editor().handle_key(event, self.file_prompt_buffer, "file_prompt")
            if handled:
                if changed:
                    self.file_prompt_buffer = new_fb
                    self.file_prompt_selected_idx = -1
                    self._update_file_prompt_suggestions()
                return

    # -----------------------------------------------------------------
    # Clipboard helpers (WIU address copy / paste)
    # -----------------------------------------------------------------
    # -----------------------------------------------------------------
    # Raw Packet Log Playback & Testing
    # -----------------------------------------------------------------
    def load_raw_packet_log(self, filepath: Optional[str] = None):
        """Loads a raw packet log file (.log or .jsonl) for layout testing playback."""
        path = filepath
        if not path:
            default_path = getattr(self.engine, "raw_log_filepath", os.path.join(tempfile.gettempdir(), "apexbos_raw_packets.log"))
            if os.path.exists(default_path):
                path = default_path
            else:
                self.file_prompt_mode = "load_log"
                self.file_prompt_buffer = default_path
                return

        if not os.path.exists(path):
            self.status_toast = f"[ERROR] Log file not found: '{path}'"
            return

        loaded_packets = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    hex_str = ""
                    ch = 0
                    rssi = -75.0
                    ts = 0.0
                    if line.startswith("{"):
                        try:
                            d = json.loads(line)
                            hex_str = d.get("hex") or d.get("raw_hex") or ""
                            ch = int(d.get("channel", 0) or 0)
                            rssi = float(d.get("rssi", -75.0) or -75.0)
                            ts = float(d.get("timestamp", 0.0) or 0.0)
                        except Exception:
                            continue
                    else:
                        m_hex = re.search(r'(?:HEX:\s*|RAW:\s*|^)([0-9a-fA-F]{4,})', line)
                        if m_hex:
                            hex_str = m_hex.group(1)
                        m_ch = re.search(r'(?:CH|Ch|Channel)[:\s]*(\d+)', line)
                        if m_ch:
                            ch = int(m_ch.group(1))
                        m_rssi = re.search(r'(?:RSSI)[:\s]*(-?\d+(?:\.\d+)?)', line)
                        if m_rssi:
                            rssi = float(m_rssi.group(1))

                    clean_hex = re.sub(r"[^0-9a-fA-F]", "", hex_str)
                    if clean_hex and len(clean_hex) % 2 == 0:
                        try:
                            b_data = bytes.fromhex(clean_hex)
                            loaded_packets.append({
                                "hex": clean_hex.upper(),
                                "bytes": b_data,
                                "channel": ch,
                                "rssi": rssi,
                                "timestamp": ts,
                            })
                        except Exception:
                            pass

            if loaded_packets:
                self.playback_packets = loaded_packets
                self.playback_idx = 0
                self.playback_active = False
                self.playback_filepath = path
                self.status_toast = f"Loaded {len(loaded_packets)} packet(s) from '{os.path.basename(path)}'. Press Space=Play/Pause, ]=Step."
            else:
                self.status_toast = f"No valid raw hex packets found in '{path}'."
        except Exception as exc:
            self.status_toast = f"Error loading log: {exc}"

    def step_playback(self, forward: bool = True):
        """Step playback through loaded raw packets."""
        if not self.playback_packets:
            return
        if forward:
            if self.playback_idx < len(self.playback_packets):
                pkt = self.playback_packets[self.playback_idx]
                self.playback_idx += 1
                self.engine.ingest_raw_packet(pkt["bytes"], meta={"channel": pkt["channel"], "rssi": pkt["rssi"]})
                self.crank_engine()
                self.status_toast = f"Playback [{self.playback_idx}/{len(self.playback_packets)}] Ch:{pkt['channel']} Hex:{pkt['hex'][:16]}..."
            else:
                self.playback_active = False
                self.status_toast = f"Log playback completed ({len(self.playback_packets)} packets)."
        else:
            if self.playback_idx > 0:
                self.playback_idx = max(0, self.playback_idx - 1)
                self.status_toast = f"Rewound to packet {self.playback_idx}/{len(self.playback_packets)}"

    def draw_playback_bar(self):
        """Draws a floating playback controller bar at bottom of window."""
        if not self.playback_packets:
            self.playback_bar_rect = pygame.Rect(0, 0, 0, 0)
            self.playback_btn_rects.clear()
            return
        bar_w = 640
        bar_h = 32
        bx = (self.width - bar_w) // 2
        by = self.height - bar_h - 28
        self.playback_bar_rect = pygame.Rect(bx, by, bar_w, bar_h)
        p_surf = pygame.Surface((bar_w, bar_h), pygame.SRCALPHA)
        p_surf.fill((16, 22, 32, 235))
        pygame.draw.rect(p_surf, COLOR_SELECT_RING, (0, 0, bar_w, bar_h), 1, border_radius=5)
        self.screen.blit(p_surf, (bx, by))

        self.playback_btn_rects.clear()
        btns = [
            ("reset", "|<<", bx + 8, 38, (45, 60, 80)),
            ("prev", "<", bx + 50, 28, (45, 60, 80)),
            ("play_pause", "Pause" if self.playback_active else "Play", bx + 82, 54, (35, 125, 65) if self.playback_active else (45, 95, 140)),
            ("next", ">", bx + 140, 28, (45, 60, 80)),
            ("close", "X Close", bx + bar_w - 68, 60, (115, 35, 35)),
        ]
        for bkey, btxt, rx, rw, bg in btns:
            r = pygame.Rect(rx, by + 4, rw, bar_h - 8)
            self.playback_btn_rects[bkey] = r
            pygame.draw.rect(self.screen, bg, r, border_radius=3)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, r, 1, border_radius=3)
            ts = self.font_sm_bold.render(btxt, True, (255, 255, 255))
            self.screen.blit(ts, (rx + (rw - ts.get_width()) // 2, by + 8))

        fn = os.path.basename(self.playback_filepath) if self.playback_filepath else "log"
        prog_txt = f"Packet {self.playback_idx}/{len(self.playback_packets)}  |  {fn}"
        col = (110, 245, 175) if self.playback_active else (220, 230, 245)
        self.screen.blit(self.font_sm_bold.render(prog_txt, True, col), (bx + 176, by + 8))

    # -----------------------------------------------------------------
    # Track Splitting & Interactive Mouse Element Selection for Forms
    # -----------------------------------------------------------------
    def _generate_split_id(self, orig_id: str) -> str:
        """Generate a clean unique ID for the second half of a split track."""
        m = re.match(r"^(.*?)(\d+)$", orig_id)
        if m:
            prefix, num_str = m.group(1), m.group(2)
            num = int(num_str)
            candidate = f"{prefix}{num + 1}"
            if candidate not in self.engine.elements:
                return candidate
        for suffix in ("_2", "_B", "_b", "_part2"):
            candidate = f"{orig_id}{suffix}"
            if candidate not in self.engine.elements:
                return candidate
        i = 2
        while f"{orig_id}_{i}" in self.engine.elements:
            i += 1
        return f"{orig_id}_{i}"

    def split_selected_track(self, target_id: Optional[str] = None):
        """Splits a track segment into two separate disconnected segments with a gap
        between them so a turnout can be inserted.
        """
        trk_id = target_id
        if not trk_id and self.selected_ids:
            for sid in self.selected_ids:
                if isinstance(self.engine.elements.get(sid), TrackSegment):
                    trk_id = sid
                    break

        if not trk_id:
            self.status_toast = "Select a track segment to split."
            return

        el = self.engine.elements.get(trk_id)
        if not isinstance(el, TrackSegment):
            self.status_toast = f"Element '{trk_id}' is a {getattr(el, 'elem_type', 'unknown')}, not a track."
            return

        self.push_undo_state()

        new_id = self._generate_split_id(el.id)
        orient = el.orientation or "E-W"
        if orient == "N-S":
            neg_dir, pos_dir = "N", "S"
            ux, uy = 0, 1
        elif orient == "NE-SW":
            neg_dir, pos_dir = "SW", "NE"
            ux, uy = 1, -1
        elif orient == "NW-SE":
            neg_dir, pos_dir = "NW", "SE"
            ux, uy = 1, 1
        else:
            neg_dir, pos_dir = "W", "E"
            ux, uy = 1, 0

        orig_x, orig_y = el.x, el.y
        orig_len = float(el.length_miles or 0.5)
        half_len = max(0.1, round(orig_len / 2.0, 2))

        # Check collision with other elements to pick best offset (leaves gap at orig_x, orig_y)
        offset = 2
        for test_off in (2, 1, 3):
            cand_x1 = orig_x - test_off * ux
            cand_y1 = orig_y - test_off * uy
            cand_x2 = orig_x + test_off * ux
            cand_y2 = orig_y + test_off * uy
            pos1_occ = any(o.id != el.id and o.x == cand_x1 and o.y == cand_y1 for o in self.engine.elements.values())
            pos2_occ = any(o.id != el.id and o.x == cand_x2 and o.y == cand_y2 for o in self.engine.elements.values())
            if not pos1_occ and not pos2_occ:
                offset = test_off
                break

        el.x = orig_x - offset * ux
        el.y = orig_y - offset * uy
        el.length_miles = half_len

        # Partition neighbors: negative side stays with el, positive side moves to new_el
        old_neighbors = dict(el.neighbors or {})
        el_neighbors = {}
        new_neighbors = {}

        for d, nlist in old_neighbors.items():
            d_up = d.upper()
            if d_up == pos_dir or d_up in COMPATIBLE_DIRS.get(pos_dir, ()):
                new_neighbors[d] = list(nlist)
            else:
                el_neighbors[d] = list(nlist)

        # Do NOT connect them so a turnout could be inserted!
        el.neighbors = el_neighbors

        # Create new track element
        new_el = TrackSegment(
            id=new_id,
            elem_type="track",
            x=orig_x + offset * ux,
            y=orig_y + offset * uy,
            label=f"{el.label} B" if el.label else "",
            label_pos=el.label_pos,
            orientation=el.orientation,
            length_miles=half_len,
            neighbors=new_neighbors,
            parallel_track_id=el.parallel_track_id,
            has_occ_bit=False,
            wiu_id=el.wiu_id,
            occ_bit_offset=None,
        )

        self.engine.elements[new_id] = new_el

        # Update positive-side neighbors so they point to new_id instead of el.id
        for d, nlist in new_neighbors.items():
            for nid in nlist:
                nbr_obj = self.engine.elements.get(nid)
                if isinstance(nbr_obj, TrackSegment):
                    for nd, nd_list in nbr_obj.neighbors.items():
                        nbr_obj.neighbors[nd] = [new_id if x == el.id else x for x in nd_list]
                elif isinstance(nbr_obj, Turnout):
                    if nbr_obj.common_neighbor == el.id: nbr_obj.common_neighbor = new_id
                    if nbr_obj.normal_neighbor == el.id: nbr_obj.normal_neighbor = new_id
                    if nbr_obj.reverse_neighbor == el.id: nbr_obj.reverse_neighbor = new_id

        if self.inplace_editor:
            self.inplace_editor = None

        self.dirty = True
        self.selected_ids = {el.id, new_id}
        self.crank_engine()
        self.status_toast = f"Split '{el.id}' into '{el.id}' & '{new_id}' (gap at ({orig_x},{orig_y}) for turnout)."

    @staticmethod
    def _rotate_compass_dir(direction_str: str, step: int) -> str:
        """Rotates an 8-point compass direction clockwise by `step` * 45 degrees."""
        compass_cw = ("E", "SE", "S", "SW", "W", "NW", "N", "NE")
        d = str(direction_str or "").strip().upper()
        if d not in compass_cw:
            return direction_str
        return compass_cw[(compass_cw.index(d) + step) % 8]

    @staticmethod
    def _rotate_track_orientation(orient_str: str, step: int) -> str:
        """Rotates a TrackSegment orientation clockwise by `step` * 45 degrees."""
        rot_cycle = ("E-W", "NW-SE", "N-S", "NE-SW")
        cur = str(orient_str or "E-W").strip().upper()
        if cur not in rot_cycle:
            cur = "E-W"
        return rot_cycle[(rot_cycle.index(cur) + step) % 4]

    def move_selected_elements(self, dx: float, dy: float, push_undo: bool = True, auto_connect: bool = True) -> bool:
        """Moves all currently selected layout elements by (dx, dy) logical grid units."""
        targets = [
            self.engine.elements[sid]
            for sid in sorted(self.selected_ids)
            if sid in self.engine.elements
        ]
        if not targets or (dx == 0 and dy == 0):
            return False

        self._group_rot_session = None
        if push_undo:
            self.push_undo_state()

        for el in targets:
            nx = round((float(el.x) + float(dx)) * 2.0) / 2.0
            ny = round((float(el.y) + float(dy)) * 2.0) / 2.0
            el.x = int(nx) if nx.is_integer() else nx
            el.y = int(ny) if ny.is_integer() else ny

        if auto_connect:
            for el in targets:
                if el.elem_type not in SYSTEM_LIST_TYPES:
                    LayoutTopologyAssistant.auto_suggest_connections(el, self.engine.elements)

        self.dirty = True
        self._cached_render_state = None
        self.crank_engine()
        if len(targets) == 1:
            t0 = targets[0]
            self.status_toast = f"Moved '{t0.id}' to ({t0.x}, {t0.y})."
        else:
            self.status_toast = f"Moved {len(targets)} selected elements by ({dx:+g}, {dy:+g})."
        return True

    def rotate_selected_track(self, direction: int = 1, mx: Optional[int] = None, my: Optional[int] = None) -> bool:
        """Rotates either:
          - Multiple selected layout elements together around their common center of mass in 45° increments, OR
          - A single selected (or hovered) TrackSegment in place in 45° increments.
        direction: +1 for clockwise / wheel up, -1 for counter-clockwise / wheel down.
        """
        step_dir = 1 if direction >= 0 else -1
        selected_layout = [
            self.engine.elements[sid]
            for sid in sorted(self.selected_ids)
            if sid in self.engine.elements and self.engine.elements[sid].elem_type not in SYSTEM_LIST_TYPES
        ]

        # Multi-element rotation around common center of mass (when >1 layout elements are selected)
        if len(selected_layout) > 1:
            target_ids = frozenset(el.id for el in selected_layout)
            sess = self._group_rot_session
            reuse_session = (
                isinstance(sess, dict)
                and sess.get("ids") == target_ids
                and all(
                    (int(el.x), int(el.y)) == sess.get("last_pos", {}).get(el.id)
                    for el in selected_layout
                )
            )
            if not reuse_session:
                cx = sum(float(el.x) for el in selected_layout) / float(len(selected_layout))
                cy = sum(float(el.y) for el in selected_layout) / float(len(selected_layout))
                orig_map: Dict[str, Dict[str, Any]] = {}
                for el in selected_layout:
                    rec: Dict[str, Any] = {"x": float(el.x), "y": float(el.y)}
                    if isinstance(el, TrackSegment):
                        rec["orientation"] = el.orientation or "E-W"
                        rec["neighbors"] = copy.deepcopy(el.neighbors) if isinstance(el.neighbors, dict) else {}
                    elif isinstance(el, Turnout):
                        rec["orientation"] = el.orientation or "E"
                        rec["normal_dir"] = el.normal_dir or "E"
                        rec["reverse_dir"] = el.reverse_dir or "NE"
                    elif isinstance(el, (Signal, TrackJump)):
                        rec["direction"] = el.direction or "E"
                    orig_map[el.id] = rec
                sess = {
                    "ids": target_ids,
                    "cx": cx,
                    "cy": cy,
                    "step": 0,
                    "orig": orig_map,
                    "last_pos": {},
                }
                self._group_rot_session = sess

            self.push_undo_state()
            sess["step"] += step_dir
            step_total = sess["step"]
            cx = sess["cx"]
            cy = sess["cy"]

            # Exact 8-step clockwise trig table for screen coordinates (+x East, +y South)
            s45 = math.sqrt(0.5)
            trig_table = (
                (1.0, 0.0),    # 0°
                (s45, s45),    # 45° CW
                (0.0, 1.0),    # 90° CW
                (-s45, s45),   # 135° CW
                (-1.0, 0.0),   # 180°
                (-s45, -s45),  # 225° CW
                (0.0, -1.0),   # 270° CW
                (s45, -s45),   # 315° CW
            )
            cos_t, sin_t = trig_table[step_total % 8]
            last_pos: Dict[str, Tuple[int, int]] = {}

            for el in selected_layout:
                orig = sess["orig"][el.id]
                dx = orig["x"] - cx
                dy = orig["y"] - cy
                el.x = int(round(cx + dx * cos_t - dy * sin_t))
                el.y = int(round(cy + dx * sin_t + dy * cos_t))
                last_pos[el.id] = (el.x, el.y)

                if isinstance(el, TrackSegment):
                    el.orientation = self._rotate_track_orientation(orig["orientation"], step_total)
                    new_nbrs: Dict[str, List[str]] = {}
                    for d_key, id_list in orig["neighbors"].items():
                        rot_key = self._rotate_compass_dir(d_key, step_total)
                        bucket = new_nbrs.setdefault(rot_key, [])
                        for nid in id_list:
                            if nid not in bucket:
                                bucket.append(nid)
                    el.neighbors = new_nbrs
                elif isinstance(el, Turnout):
                    el.orientation = self._rotate_compass_dir(orig["orientation"], step_total)
                    el.normal_dir = self._rotate_compass_dir(orig["normal_dir"], step_total)
                    el.reverse_dir = self._rotate_compass_dir(orig["reverse_dir"], step_total)
                elif isinstance(el, (Signal, TrackJump)):
                    el.direction = self._rotate_compass_dir(orig["direction"], step_total)

                if self.inplace_editor and self.inplace_editor.element.id == el.id:
                    for f in self.inplace_editor.fields:
                        if f["key"] == "orientation" and hasattr(el, "orientation"):
                            f["val"] = el.orientation
                        elif f["key"] == "direction" and hasattr(el, "direction"):
                            f["val"] = el.direction
                        elif f["key"] == "normal_dir" and hasattr(el, "normal_dir"):
                            f["val"] = el.normal_dir
                        elif f["key"] == "reverse_dir" and hasattr(el, "reverse_dir"):
                            f["val"] = el.reverse_dir

            sess["last_pos"] = last_pos
            self.dirty = True
            self._cached_render_state = None
            self.crank_engine()
            delta_deg = step_dir * 45
            total_deg = (step_total * 45) % 360
            self.status_toast = (
                f"Rotated {len(selected_layout)} elements by {delta_deg:+d}° around center "
                f"({cx:.1f}, {cy:.1f}) [total {total_deg}°]."
            )
            return True

        # Single-track rotation in place
        self._group_rot_session = None
        target_tracks: List[TrackSegment] = []
        if self.selected_ids:
            for sid in self.selected_ids:
                el = self.engine.elements.get(sid)
                if isinstance(el, TrackSegment):
                    target_tracks.append(el)
        if not target_tracks and self.inplace_editor and isinstance(self.inplace_editor.element, TrackSegment):
            target_tracks.append(self.inplace_editor.element)
        if not target_tracks and mx is not None and my is not None:
            hit_id = self.pick_element_at_screen(mx, my)
            if hit_id:
                el = self.engine.elements.get(hit_id)
                if isinstance(el, TrackSegment):
                    target_tracks.append(el)
                    self.selected_ids = {hit_id}

        if not target_tracks:
            return False

        self.push_undo_state()
        for trk in target_tracks:
            new_orient = self._rotate_track_orientation(trk.orientation or "E-W", step_dir)
            trk.orientation = new_orient

            # Sync editor if open for this track
            if self.inplace_editor and self.inplace_editor.element.id == trk.id:
                for f in self.inplace_editor.fields:
                    if f["key"] == "orientation":
                        f["val"] = new_orient

        self.dirty = True
        self._cached_render_state = None
        self.crank_engine()
        names = ", ".join(t.id for t in target_tracks)
        last_orient = target_tracks[0].orientation
        self.status_toast = f"Rotated track '{names}' to {last_orient} (45° increment)."
        return True

    @staticmethod
    def _get_current_pick_modifiers(
        ctrl: Optional[bool] = None,
        shift: Optional[bool] = None,
    ) -> Tuple[bool, bool]:
        """Returns (ctrl_held, shift_held) from explicit overrides or live pygame modifier state."""
        if ctrl is not None and shift is not None:
            return (bool(ctrl), bool(shift))
        live_ctrl = False
        live_shift = False
        try:
            mods = pygame.key.get_mods()
            live_ctrl = bool(mods & pygame.KMOD_CTRL)
            live_shift = bool(mods & pygame.KMOD_SHIFT)
        except Exception:
            pass
        if not live_ctrl or not live_shift:
            try:
                pressed = pygame.key.get_pressed()
                live_ctrl = live_ctrl or bool(pressed[pygame.K_LCTRL] or pressed[pygame.K_RCTRL])
                live_shift = live_shift or bool(pressed[pygame.K_LSHIFT] or pressed[pygame.K_RSHIFT])
            except Exception:
                pass
        return (
            bool(ctrl) if ctrl is not None else live_ctrl,
            bool(shift) if shift is not None else live_shift,
        )

    def _get_held_pick_field(
        self,
        ed: InPlaceElementEditor,
        ctrl: Optional[bool] = None,
        shift: Optional[bool] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """Returns (field_idx, field_dict) when Ctrl and/or Shift modifier is held for a pickable field."""
        if not ed:
            return None
        c_held, s_held = self._get_current_pick_modifiers(ctrl=ctrl, shift=shift)
        if not c_held and not s_held:
            return None
        return ed.find_field_by_pick_mod(c_held, s_held)

    def _resolve_editor_pick_target_field(
        self,
        ed: InPlaceElementEditor,
        ctrl: Optional[bool] = None,
        shift: Optional[bool] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """
        Determines which field receives a left-clicked layout element:
          1. If Ctrl and/or Shift is held, use the field mapped to (ctrl, shift).
          2. If no modifier is held and the user explicitly selected a pickable field in the panel, use it.
          3. Otherwise use the plain Left-Click field (ctrl=False, shift=False) / first pickable field.
        """
        if not ed:
            return None
        c_held, s_held = self._get_current_pick_modifiers(ctrl=ctrl, shift=shift)
        if c_held or s_held:
            mod_hit = ed.find_field_by_pick_mod(c_held, s_held)
            if mod_hit is not None:
                return mod_hit
        else:
            exp_idx = getattr(ed, "_explicit_pick_field_idx", None)
            if exp_idx is not None and exp_idx == ed.active_field_idx and 0 <= exp_idx < len(ed.fields):
                fd = ed.fields[exp_idx]
                if fd.get("pick_mod") is not None:
                    return (exp_idx, fd)
        plain_hit = ed.find_field_by_pick_mod(False, False)
        if plain_hit is not None:
            return plain_hit
        pickables = ed.get_pickable_fields()
        if pickables:
            return pickables[0]
        return None

    def _handle_element_picked_for_editor(
        self,
        hit_id: str,
        ctrl: Optional[bool] = None,
        shift: Optional[bool] = None,
    ):
        """Handles selecting a layout element with the mouse while filling out an element form."""
        if not self.inplace_editor:
            return
        ed = self.inplace_editor
        edited_el = ed.element
        if hit_id == edited_el.id:
            return
        pointed_el = self.engine.elements.get(hit_id)
        if not pointed_el:
            return

        c_held, s_held = self._get_current_pick_modifiers(ctrl=ctrl, shift=shift)
        if c_held or s_held:
            # Using a modifier click resets any prior explicit field focus so subsequent plain LClick
            # returns cleanly to the default LClick field (Neighbors / Protects / Common Leg).
            ed._explicit_pick_field_idx = None

        rel_dir = LayoutTopologyAssistant.determine_relative_direction(edited_el, pointed_el)
        target = self._resolve_editor_pick_target_field(ed, ctrl=c_held, shift=s_held)
        if target is None:
            cur_field = ed.current_field()
            if hit_id in cur_field.get("choices", []):
                cur_field["val"] = hit_id
                ed.select_all_active = False
                self.status_toast = f"Set {cur_field['label']} = '{hit_id}'."
            return

        target_idx, cur_field = target
        ed.active_field_idx = target_idx
        fld_key = cur_field.get("key")

        # 1. TrackSegment neighbors (DIR:ID CSV)
        if fld_key == "neighbors":
            existing_str = cur_field["val"]
            tokens = [t.strip() for t in existing_str.split(",") if t.strip()]
            new_token = f"{rel_dir}:{hit_id}"

            new_tokens = []
            replaced = False
            for tok in tokens:
                if ":" in tok:
                    d, nid = [x.strip() for x in tok.split(":", 1)]
                    if d.upper() == rel_dir.upper():
                        new_tokens.append(new_token)
                        replaced = True
                    else:
                        new_tokens.append(tok)
                else:
                    new_tokens.append(tok)
            if not replaced:
                new_tokens.append(new_token)

            cur_field["val"] = ", ".join(new_tokens)
            ed.select_all_active = False
            self.status_toast = f"Set {cur_field['label']} -> '{new_token}' for '{edited_el.id}'."
            return

        # 2. Multi-element list fields (guarded_by_signals, monitored_tracks)
        if fld_key in ("guarded_by_signals", "monitored_tracks"):
            items = [x.strip() for x in cur_field["val"].split(",") if x.strip()]
            if hit_id not in items:
                items.append(hit_id)
            cur_field["val"] = ", ".join(items)
            ed.select_all_active = False
            self.status_toast = f"Added '{hit_id}' to {cur_field['label']}."
            return

        # 3. Single-element reference fields (parallel_track_id, Turnout legs, Signal protects/rear, TrackJump links)
        cur_field["val"] = hit_id
        ed.select_all_active = False
        if isinstance(edited_el, Signal) and fld_key == "protects_element" and isinstance(pointed_el, Turnout):
            rear_fd = next((f for f in ed.fields if f.get("key") == "rear_element"), None)
            if rear_fd is not None and not (rear_fd.get("val") or "").strip():
                rear_id = LayoutTopologyAssistant.resolve_turnout_rear_track_for_signal(
                    pointed_el, edited_el, self.engine.elements
                )
                if rear_id:
                    rear_fd["val"] = rear_id
                    self.status_toast = f"Set {cur_field['label']} = '{hit_id}', Rear Track = '{rear_id}'."
                    return
        self.status_toast = f"Set {cur_field['label']} = '{hit_id}'."
    def _get_text_editor(self) -> TextEditController:
        te = getattr(self, "text_editor", None)
        if te is None:
            te = TextEditController(clipboard_get_fn=self._clip_get, clipboard_set_fn=self._clip_set)
            self.text_editor = te
        return te

    def _clip_set(self, text: str):
        self.wiu_clipboard = text
        try:
            import tkinter as tk
            r = tk.Tk(); r.withdraw()
            r.clipboard_clear(); r.clipboard_append(text); r.update(); r.destroy()
        except Exception:
            pass

    def _clip_get(self) -> str:
        try:
            import tkinter as tk
            r = tk.Tk(); r.withdraw()
            txt = r.clipboard_get()
            r.destroy()
            if txt:
                return str(txt).strip()
        except Exception:
            pass
        return getattr(self, "wiu_clipboard", "") or ""

    def copy_wiu_of_selected(self):
        for eid in sorted(self.selected_ids):
            el = self.engine.elements.get(eid)
            if el is not None and getattr(el, "wiu_id", None) is not None:
                self._clip_set(str(el.wiu_id))
                self.status_toast = f"Copied WIU {el.wiu_id} from '{eid}'."
                return
        self.status_toast = "No selected element has a WIU address to copy."

    def paste_wiu_to_selected(self):
        raw = self._clip_get().strip()
        if not raw.isdigit():
            self.status_toast = f"Clipboard does not contain a WIU address ('{raw[:20]}')."
            return
        targets = [self.engine.elements[e] for e in self.selected_ids if e in self.engine.elements and hasattr(self.engine.elements[e], "wiu_id") and self.engine.elements[e].elem_type not in SYSTEM_LIST_TYPES]
        if not targets:
            self.status_toast = "Select element(s) to paste the WIU address into."
            return
        self.push_undo_state()
        for el in targets:
            el.wiu_id = int(raw)
        try:
            self.wiu_cache.register_wiu(int(raw))
        except Exception:
            pass
        self.dirty = True
        self.crank_engine()
        self.status_toast = f"Pasted WIU {raw} into {len(targets)} element(s)."

    def cycle_selection(self, delta: int):
        ids = sorted(self.engine.elements.keys())
        if not ids:
            return
        cur = next(iter(self.selected_ids)) if len(self.selected_ids) == 1 else None
        if cur in ids:
            nxt = ids[(ids.index(cur) + delta) % len(ids)]
        else:
            nxt = ids[0] if delta > 0 else ids[-1]
        self.selected_ids = {nxt}
        el = self.engine.elements[nxt]
        sw, sh = self.screen.get_size()
        sx, sy = self.logical_to_screen(float(el.x), float(el.y))
        if not (60 <= sx <= sw - 60 and 80 <= sy <= sh - 60):
            self.cam_x += sw / 2 - sx
            self.cam_y += sh / 2 - sy
        self.status_toast = f"Selected '{nxt}' ({el.elem_type}) [{ids.index(nxt) + 1}/{len(ids)}]"

    def _handle_editor_keydown(self, event: pygame.event.Event):
        ed = self.inplace_editor
        if not ed: return

        if event.key == pygame.K_ESCAPE:
            self._cancel_inplace_editor()
            return

        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            force = bool(event.mod & pygame.KMOD_SHIFT)
            if ed.validate_and_apply(force_apply=force):
                if ed.element.elem_type not in SYSTEM_LIST_TYPES:
                    LayoutTopologyAssistant.auto_suggest_connections(ed.element, self.engine.elements)
                self.dirty = True
                self.crank_engine()
                self.inplace_editor = None
                self._editor_open_snapshot = None
                self._clear_canvas_interaction_state()
                self.status_toast = f"Updated '{ed.element.id}' and cranked engine."
            return

        if event.key == pygame.K_TAB:
            suggs = ed.get_filtered_suggestions(ed.current_field())
            if suggs and not (event.mod & pygame.KMOD_SHIFT):
                ed.accept_suggestion(suggs[0])
                fd_s = ed.current_field()
                if getattr(ed, "text_editor", None):
                    ed.text_editor.activate(fd_s["key"], fd_s["val"], select_all=False)
            else:
                delta = -1 if (event.mod & pygame.KMOD_SHIFT) else 1
                ed.active_field_idx = (ed.active_field_idx + delta) % len(ed.fields)
                ed.select_all_active = True
                fd_n = ed.current_field()
                if getattr(ed, "text_editor", None):
                    ed.text_editor.activate(fd_n["key"], fd_n["val"], select_all=True)
                ed._explicit_pick_field_idx = ed.active_field_idx if fd_n.get("pick_mod") is not None else None
            return
        if event.key == pygame.K_DOWN:
            ed.active_field_idx = (ed.active_field_idx + 1) % len(ed.fields)
            ed.select_all_active = True
            fd_n = ed.current_field()
            if getattr(ed, "text_editor", None):
                ed.text_editor.activate(fd_n["key"], fd_n["val"], select_all=True)
            ed._explicit_pick_field_idx = ed.active_field_idx if fd_n.get("pick_mod") is not None else None
            return
        if event.key == pygame.K_UP:
            ed.active_field_idx = (ed.active_field_idx - 1) % len(ed.fields)
            ed.select_all_active = True
            fd_n = ed.current_field()
            if getattr(ed, "text_editor", None):
                ed.text_editor.activate(fd_n["key"], fd_n["val"], select_all=True)
            ed._explicit_pick_field_idx = ed.active_field_idx if fd_n.get("pick_mod") is not None else None
            return

        if (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_g:
            self._open_gps_picker_for_editor()
            return

        if (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_l:
            self._apply_last_gps_to_editor()
            return

        if (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_c:
            fd = ed.current_field()
            val = fd["val"].strip()
            if not val:
                wfd = next((f for f in ed.fields if f["key"] == "wiu_id"), None)
                val = wfd["val"].strip() if wfd else ""
            if val:
                self._clip_set(val)
                self.status_toast = f"Copied '{val}' to clipboard."
            return

        fd = ed.current_field()
        te_ed = getattr(ed, "text_editor", None)
        if te_ed is None:
            te_ed = TextEditController(clipboard_get_fn=self._clip_get, clipboard_set_fn=self._clip_set)
            ed.text_editor = te_ed
        else:
            te_ed._clipboard_get_fn = self._clip_get
            te_ed._clipboard_set_fn = self._clip_set
        is_paste = bool((event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_v)
        new_val, handled, changed = te_ed.handle_key(
            event, fd["val"], fd["key"], select_all=ed.select_all_active
        )
        if handled:
            ed.select_all_active = te_ed.get_select_all(fd["key"])
            if changed:
                fd["val"] = new_val
                ed.on_field_changed(fd["key"])
                if is_paste:
                    self.status_toast = f"Pasted '{new_val}' into {fd['label']}."
            return

    def _handle_canvas_keydown(self, event: pygame.event.Event) -> bool:
        ctrl = bool(event.mod & pygame.KMOD_CTRL)
        shift = bool(event.mod & pygame.KMOD_SHIFT)
        alt = bool(event.mod & pygame.KMOD_ALT)

        if event.key == pygame.K_q and ctrl: return self.request_exit()
        elif ctrl and event.key == pygame.K_z and not shift: self.undo()
        elif (ctrl and event.key == pygame.K_y) or (ctrl and shift and event.key == pygame.K_z): self.redo()
        elif event.key == pygame.K_ESCAPE:
            self.selected_ids.clear()
            self.active_tool = "select"
            self.show_verification_panel = False
            self.status_toast = "Deselected all elements."
        elif event.key in (pygame.K_DELETE, pygame.K_BACKSPACE): self.delete_selected()
        elif shift and not ctrl and event.key in (pygame.K_LEFT, pygame.K_RIGHT, pygame.K_UP, pygame.K_DOWN):
            dx = -0.5 if event.key == pygame.K_LEFT else (0.5 if event.key == pygame.K_RIGHT else 0.0)
            dy = -0.5 if event.key == pygame.K_UP else (0.5 if event.key == pygame.K_DOWN else 0.0)
            if self.move_selected_elements(dx, dy, push_undo=True, auto_connect=True):
                self._shift_arrow_repeat_ts = time.time() + 0.35
                self._shift_arrow_moved_during_hold = False
            else:
                self.status_toast = "Select element(s) to move with Shift + Arrow keys."
        elif event.key == pygame.K_r and not ctrl:
            direction = -1 if shift else 1
            if not self.rotate_selected_track(direction):
                self.status_toast = "Select a track or multiple elements to rotate in 45° increments (R or Shift-Scroll)."
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.selected_ids:
            sel_id = next(iter(sorted(self.selected_ids)))
            if sel_id in self.engine.elements:
                el = self.engine.elements[sel_id]
                self.status_toast = f"Opening edit panel for '{sel_id}'..."
                self._clear_canvas_interaction_state()
                self._editor_open_snapshot = self._capture_snapshot()
                self.push_undo_state()
                self.selected_ids = {sel_id}
                sx, sy = self.logical_to_screen(float(el.x), float(el.y))
                self._open_inplace_editor(
                    element=el,
                    screen_pos=(int(sx), int(sy)),
                    is_newly_created=False,
                )
                self.status_toast = f"Opened editor for '{sel_id}'."
        elif event.key == pygame.K_TAB:
            self.cycle_selection(-1 if (event.mod & (pygame.KMOD_ALT | pygame.KMOD_SHIFT)) else 1)
        elif ctrl and shift and event.key == pygame.K_c: self.copy_wiu_of_selected()
        elif ctrl and shift and event.key == pygame.K_v: self.paste_wiu_to_selected()
        elif ctrl and event.key == pygame.K_c: self.copy_selected()
        elif ctrl and event.key == pygame.K_v: self.paste_clipboard()
        elif ctrl and event.key == pygame.K_n: self.new_layout()
        elif ctrl and event.key == pygame.K_s and not shift: self.save_current_layout()
        elif ctrl and event.key == pygame.K_s and shift:
            self.open_file_prompt("save_as", "")
        elif ctrl and event.key == pygame.K_o:
            self.request_load_layout()
        elif ctrl and shift and event.key == pygame.K_f: self.prompt_save_fragment()
        elif ctrl and event.key == pygame.K_f: self.open_frag_picker_modal()
        elif ctrl and shift and event.key == pygame.K_b: self.upload_current_to_banc()
        elif ctrl and event.key == pygame.K_b: self.open_banc_coverage_modal()
        elif event.key == pygame.K_m and not ctrl:
            self.open_file_prompt("merge", "")
        elif event.key == pygame.K_v and not ctrl: self.run_verification()
        elif event.key == pygame.K_k:
            self.crank_engine()
            self.status_toast = "Cranked DispatcherEngine across current layout states."
        elif event.key == pygame.K_s and not ctrl and self.active_tool == "sim_crank":
            self.turn_all_signals_to_stop()
        elif event.key == pygame.K_SPACE and self.playback_packets and not self.inplace_editor:
            self.playback_active = not self.playback_active
            st = "PLAYING" if self.playback_active else "PAUSED"
            self.status_toast = f"Playback: {st} ({self.playback_idx}/{len(self.playback_packets)})"
        elif event.key == pygame.K_RIGHTBRACKET and self.playback_packets and not self.inplace_editor:
            self.step_playback(forward=True)
        elif event.key == pygame.K_LEFTBRACKET and self.playback_packets and not self.inplace_editor:
            self.step_playback(forward=False)
        elif event.key == pygame.K_l and not ctrl and not self.inplace_editor:
            is_on = self.engine.toggle_raw_packet_logging()
            st = "ENABLED" if is_on else "DISABLED"
            self.status_toast = f"Engine Raw Packet Logging: {st} -> '{self.engine.raw_log_filepath}'"
        elif event.key == pygame.K_t and not ctrl and not shift and not self.inplace_editor and not self.file_prompt_mode:
            self.show_element_attributes = not self.show_element_attributes
            self.status_toast = f"Element Attributes: {'ON (●WIU ●CTC_ID ●Rules ●GPS ●Occ)' if self.show_element_attributes else 'OFF'}"
        elif event.key == pygame.K_b and not ctrl and not self.inplace_editor:
            self.open_big_map()
        elif event.key == pygame.K_a and self.selected_ids:
            self.push_undo_state()
            for eid in self.selected_ids:
                el = self.engine.elements.get(eid)
                if el and el.elem_type not in SYSTEM_LIST_TYPES:
                    LayoutTopologyAssistant.auto_suggest_connections(el, self.engine.elements)
            self.crank_engine()
            self.status_toast = f"Updated connection suggestions for {len(self.selected_ids)} element(s)."
        elif pygame.K_1 <= event.key <= pygame.K_9:
            idx = event.key - pygame.K_1
            if idx < len(ELEMENT_TYPES):
                self.active_tool = ELEMENT_TYPES[idx]
                self.status_toast = f"Placement Tool: {self.active_tool.upper()} (Click anywhere on field to place)"
        elif event.key == pygame.K_0:
            self.active_tool = "track_jump"
            self.status_toast = "Placement Tool: TRACK_JUMP Line-Break Connector (Click anywhere on field to place)"
        elif event.key == pygame.K_z and not ctrl and not alt:
            mx, my = pygame.mouse.get_pos()
            anchor = (mx, my) if (0 < mx < self.width and 0 < my < self.height) else (self.width // 2, self.height // 2)
            self.zoom_at_cursor(anchor, 1.14)
        elif event.key == pygame.K_x and not ctrl and not alt:
            mx, my = pygame.mouse.get_pos()
            anchor = (mx, my) if (0 < mx < self.width and 0 < my < self.height) else (self.width // 2, self.height // 2)
            self.zoom_at_cursor(anchor, 1.0 / 1.14)
        elif event.key == pygame.K_p and not ctrl and not alt:
            self.split_selected_track()
        elif event.key == pygame.K_HOME:
            self.center_view_on_layout()
            self.status_toast = "Centered view on layout elements."
        return True

    def _handle_mouse_down(self, event: pygame.event.Event):
        mx, my = event.pos

        if self.file_prompt_mode:
            if event.button == 1 and self._handle_file_prompt_mouse_down(event.pos):
                return
            return

        if getattr(self, "special_loco_modal", None):
            self.special_loco_modal.handle_mouse_down(event.pos, event.button)
            return
        if self.banc_coverage_modal:
            self.banc_coverage_modal.handle_mouse_down(event.pos, event.button)
            return

        if self.frag_picker_modal:
            frag_to_load = self.frag_picker_modal.handle_mouse_down(event.pos, event.button)
            if frag_to_load:
                self.load_and_merge_fragment(frag_to_load)
            return

        if self.gps_picker_modal:
            gm = self.gps_picker_modal
            if gm.show_element_selector:
                if event.button == 1:
                    for ekey, r in gm.selector_btn_rects.items():
                        if r.collidepoint(mx, my):
                            if ekey == "cancel_selector":
                                gm.show_element_selector = False
                            elif gm.on_create_element_cb:
                                gm.on_create_element_cb(ekey, gm.picked_lat, gm.picked_lon)
                            return
                    if not getattr(gm, "selector_box_rect", pygame.Rect(0, 0, 0, 0)).collidepoint(mx, my):
                        gm.show_element_selector = False
                return

            if event.button == 1:
                for bkey, r in gm.btn_rects.items():
                    if r.collidepoint(mx, my):
                        if bkey == "toggle_layer":
                            gm.layer = "osm" if gm.layer == "sat" else "sat"
                        elif bkey == "center_layout":
                            gps_pts = [el.gps for el in gm.all_elements.values() if getattr(el, "gps", None) and len(el.gps) == 2]
                            if gps_pts:
                                gm.center_lat = sum(p[0] for p in gps_pts) / len(gps_pts)
                                gm.center_lon = sum(p[1] for p in gps_pts) / len(gps_pts)
                                self.status_toast = "Big Map: Centered on layout elements."
                        elif bkey == "zoom_in":
                            gm.zoom_at_point(gm.map_rect.centerx, gm.map_rect.centery, 1)
                        elif bkey == "zoom_out":
                            gm.zoom_at_point(gm.map_rect.centerx, gm.map_rect.centery, -1)
                        elif bkey == "radius_dec":
                            gm.step_view_radius(-1)
                        elif bkey == "radius_inc":
                            gm.step_view_radius(+1)
                        elif bkey == "radius_val":
                            gm.cycle_view_radius(+1)
                        elif bkey == "define_element":
                            gm.show_element_selector = True
                        elif bkey == "apply":
                            self._record_last_gps_pick(gm.picked_lat, gm.picked_lon, zoom=gm.zoom)
                            if gm.on_pick_cb:
                                gm.on_pick_cb(gm.picked_lat, gm.picked_lon)
                            self.gps_picker_modal = None
                        elif bkey == "cancel":
                            self._close_gps_modal()
                        elif bkey.startswith("osm_load_"):
                            cat_key = bkey[len("osm_load_"):]
                            mods = pygame.key.get_mods()
                            force_ref = bool(mods & (pygame.KMOD_SHIFT | pygame.KMOD_LSHIFT | pygame.KMOD_RSHIFT))
                            self.status_toast = gm.trigger_osm_load(cat_key, force_refresh=force_ref)
                        elif bkey == "osm_toggle_vis":
                            gm.osm_show_overlays = not gm.osm_show_overlays
                            state_lbl = "visible" if gm.osm_show_overlays else "hidden"
                            self.status_toast = f"OSM overlays {state_lbl}."
                        return

                if gm.map_rect.collidepoint(mx, my):
                    gm.is_panning = True
                    gm.pan_has_moved = False
                    gm.pan_start_mouse = (mx, my)
                    gm.pan_start_world_px = gm.tile_mgr.latlon_to_world_px(gm.center_lat, gm.center_lon, gm.zoom)
                    return

                if not gm.modal_rect.collidepoint(mx, my):
                    self._close_gps_modal()
                return

            elif event.button == 3 and gm.map_rect.collidepoint(mx, my):
                self._apply_gps_modal_pick(gm, mx, my)
                return
            return

        vp_rect = getattr(self, "verification_panel_rect", None)
        if (
            getattr(self, "show_verification_panel", False)
            and vp_rect is not None
            and vp_rect.width > 0
            and vp_rect.collidepoint(mx, my)
        ):
            if event.button == 1:
                for row_r, sev, msg, rel_eids in self.verification_issue_rects:
                    if row_r.collidepoint(mx, my):
                        if rel_eids:
                            self.center_and_highlight_verification_elements(rel_eids, sev=sev, msg=msg, duration_sec=3.0)
                        else:
                            self.status_toast = f"[{sev}] {msg[:90]} (no single element referenced)"
                        return
            return

        if self.inplace_editor:
            for s_rect, s_val in self.inplace_editor.suggestion_rects:
                if s_rect.collidepoint(mx, my):
                    self.inplace_editor.accept_suggestion(s_val)
                    return
            for idx, r in enumerate(self.inplace_editor.field_rects):
                if r.collidepoint(mx, my):
                    self.inplace_editor.select_field(idx, mouse_x=mx)
                    return
            for bkey, r in self.inplace_editor.btn_rects.items():
                if r.collidepoint(mx, my):
                    if bkey == "apply":
                        if self.inplace_editor.validate_and_apply():
                            if self.inplace_editor.element.elem_type not in SYSTEM_LIST_TYPES:
                                LayoutTopologyAssistant.auto_suggest_connections(self.inplace_editor.element, self.engine.elements)
                            self.dirty = True
                            self.crank_engine()
                            self.inplace_editor = None
                            self._editor_open_snapshot = None
                            self._clear_canvas_interaction_state()
                    elif bkey == "auto_adj":
                        if self.inplace_editor.element.elem_type not in SYSTEM_LIST_TYPES:
                            LayoutTopologyAssistant.auto_suggest_connections(self.inplace_editor.element, self.engine.elements)
                        self.inplace_editor._build_fields_from_element()
                    elif bkey == "gps":
                        self._open_gps_picker_for_editor()
                    elif bkey == "use_last_gps":
                        self._apply_last_gps_to_editor()
                    elif bkey == "swap_pr":
                        swapped = self.inplace_editor.swap_signal_protects_and_rear()
                        if swapped is not None:
                            new_p, new_r = swapped
                            self.status_toast = f"Swapped Signal '{self.inplace_editor.element.id}': Protects='{new_p or '-'}', Rear='{new_r or '-'}'."
                    elif bkey == "edit_special_locos":
                        el_ref = self.inplace_editor.element
                        if self.inplace_editor.validate_and_apply():
                            self.dirty = True
                            self.crank_engine()
                        self.open_special_loco_modal(el_ref)
                        return
                    elif bkey == "cancel":
                        self._cancel_inplace_editor()
                    elif bkey == "split":
                        split_id = self.inplace_editor.element.id
                        self.inplace_editor = None
                        self._editor_open_snapshot = None
                        self._clear_canvas_interaction_state()
                        self.split_selected_track(split_id)
                        return
                    elif bkey == "copy_hex":
                        raw_hex = getattr(self.inplace_editor.element, "_last_raw_hex", "") or getattr(self.inplace_editor.element, "last_raw_hex", "") or ""
                        if raw_hex:
                            copy_to_clipboard(raw_hex)
                            self.status_toast = f"Copied raw hex ({len(raw_hex)} chars) to clipboard!"
                        else:
                            self.status_toast = "No raw packet hex available to copy."
                    return
            
            if getattr(self.inplace_editor, 'panel_rect', None) and self.inplace_editor.panel_rect.collidepoint(mx, my):
                self.inplace_editor.is_dragging = True
                self.inplace_editor.drag_moved = False
                self.inplace_editor.drag_start_pos = (self.inplace_editor.px, self.inplace_editor.py)
                self.inplace_editor.drag_offset = (self.inplace_editor.px - mx, self.inplace_editor.py - my)
                return

            # Click was outside editor panel: check HUD buttons or select element for form
            if event.button == 1:
                if my < getattr(self, "hud_bar_height", 50):
                    for bkey, rect in self.hud_buttons.items():
                        if rect.collidepoint(mx, my):
                            self._activate_hud_button(bkey)
                            return
                hit_id = self.pick_element_at_screen(mx, my)
                if hit_id and hit_id != self.inplace_editor.element.id:
                    self._handle_element_picked_for_editor(hit_id)
                    return
            return

        pb_rect = getattr(self, "playback_bar_rect", None)
        if getattr(self, "playback_packets", None) and pb_rect is not None and pb_rect.width > 0 and pb_rect.collidepoint(mx, my):
            if event.button == 1:
                for pb_key, pb_rect in self.playback_btn_rects.items():
                    if pb_rect.collidepoint(mx, my):
                        if pb_key == "reset":
                            self.playback_idx = 0
                            self.playback_active = False
                            self.status_toast = "Playback reset to beginning."
                        elif pb_key == "prev":
                            self.step_playback(forward=False)
                        elif pb_key == "play_pause":
                            self.playback_active = not self.playback_active
                            st = "PLAYING" if self.playback_active else "PAUSED"
                            self.status_toast = f"Playback: {st}"
                        elif pb_key == "next":
                            self.step_playback(forward=True)
                        elif pb_key == "close":
                            self.playback_packets.clear()
                            self.playback_active = False
                            self.playback_bar_rect = pygame.Rect(0, 0, 0, 0)
                            self.status_toast = "Closed raw log playback."
                        return
            return

        if event.button == 1:

            for bkey, rect in self.hud_buttons.items():
                if rect.collidepoint(mx, my):
                    self._activate_hud_button(bkey)
                    return
            if my < getattr(self, "hud_bar_height", 50):
                return

        if event.button == 2:
            if my < getattr(self, "hud_bar_height", 50):
                return
            self.is_panning = True
            self.pan_start_mouse = (mx, my)
            self.pan_start_cam = (self.cam_x, self.cam_y)
            return

        if event.button == 3:
            if my < getattr(self, "hud_bar_height", 50):
                for bkey, rect in self.hud_buttons.items():
                    if rect.collidepoint(mx, my):
                        if bkey == "set_map_radius":
                            self.file_prompt_mode = "set_map_radius"
                            self.file_prompt_buffer = f"{self.map_view_radius_miles:g}"
                            return
                return
            hit_id = self.pick_element_at_screen(mx, my)
            if hit_id and hit_id in self.engine.elements:
                self.toggle_physical_state_on_element(self.engine.elements[hit_id])
            else:
                self.is_panning = True
                self.pan_start_mouse = (mx, my)
                self.pan_start_cam = (self.cam_x, self.cam_y)
            return

        if event.button == 1:
            # Check Train Board sort & header buttons, delete, and assignment row interactions
            for b_key, b_rect in self._train_board_btn_rects.items():
                if b_rect.collidepoint(mx, my):
                    if b_key == "recent":
                        self._train_board_sort_col, self._train_board_sort_desc = cycle_train_board_sort(
                            self._train_board_sort_col, self._train_board_sort_desc, "recent"
                        )
                        self._train_board_scroll_offset = 0
                    return
            for col_rect, col_key in self._train_board_sort_rects:
                if col_rect.collidepoint(mx, my):
                    self._train_board_sort_col, self._train_board_sort_desc = cycle_train_board_sort(
                        self._train_board_sort_col, self._train_board_sort_desc, col_key
                    )
                    self._train_board_scroll_offset = 0
                    return
            for del_rect, tkey in self._train_scroller_del_rects:
                if del_rect.collidepoint(mx, my):
                    self.delete_train(tkey)
                    return
            for row_rect, trn in self._train_scroller_row_rects:
                if row_rect.collidepoint(mx, my):
                    self._open_train_assignment(trn)
                    return

            if self.active_tool in ELEMENT_TYPES:
                lx, ly = self.screen_to_logical(mx, my)
                rx = round(lx * 2.0) / 2.0
                ry = round(ly * 2.0) / 2.0
                rx = int(rx) if rx.is_integer() else rx
                ry = int(ry) if ry.is_integer() else ry
                self.create_element_at(self.active_tool, rx, ry, (mx, my))
                self.active_tool = "select"
                return

            handle_hit = self.pick_track_endpoint_handle_at_screen(mx, my)
            now = time.time()
            if handle_hit and self.active_tool == "select":
                trk_id, end_idx, fixed_pt = handle_hit
                if trk_id == self.last_click_id and (now - self.last_click_time) < 0.35 and trk_id in self.engine.elements:
                    el = self.engine.elements[trk_id]
                    self._clear_canvas_interaction_state()
                    self._editor_open_snapshot = self._capture_snapshot()
                    self.push_undo_state()
                    self.selected_ids = {trk_id}
                    self._open_inplace_editor(
                        element=el,
                        screen_pos=(mx, my),
                        is_newly_created=False,
                    )
                    self.status_toast = f"Opened editor for '{trk_id}'."
                    self.last_click_time = 0.0
                    return
                self.last_click_id = trk_id
                self.last_click_time = now
                self.selected_ids = {trk_id}
                self.dragging_track_end = (trk_id, end_idx, fixed_pt)
                self.track_end_drag_curr_logical = self.screen_to_logical(mx, my)
                self.track_end_drag_start_screen = (mx, my)
                self.track_end_drag_moved = False
                return

            hit_id = self.pick_element_at_screen(mx, my)

            if hit_id and hit_id in self.engine.elements:
                el = self.engine.elements[hit_id]
                if self.active_tool == "sim_crank":
                    self.toggle_physical_state_on_element(el)
                    return

                if hit_id == self.last_click_id and (now - self.last_click_time) < 0.35:
                    self.status_toast = f"Opening edit panel for '{hit_id}'..."
                    self._clear_canvas_interaction_state()
                    self._editor_open_snapshot = self._capture_snapshot()
                    self.push_undo_state()
                    self.selected_ids = {hit_id}
                    self._open_inplace_editor(
                        element=el,
                        screen_pos=(mx, my),
                        is_newly_created=False,
                    )
                    self.status_toast = f"Opened editor for '{hit_id}'."
                    self.last_click_time = 0.0
                    return

                self.last_click_id = hit_id
                self.last_click_time = now

                shift = bool(pygame.key.get_mods() & pygame.KMOD_SHIFT)
                if shift:
                    if hit_id in self.selected_ids: self.selected_ids.remove(hit_id)
                    else: self.selected_ids.add(hit_id)
                else:
                    if hit_id not in self.selected_ids: self.selected_ids = {hit_id}

                self.dragging_selection = True
                self.drag_moved = False
                self.drag_anchor_logical = self.screen_to_logical(mx, my)
                self.drag_anchor_screen = (mx, my)
                self.drag_initial_positions = {
                    sid: (self.engine.elements[sid].x, self.engine.elements[sid].y)
                    for sid in self.selected_ids if sid in self.engine.elements
                }
            else:
                if not (pygame.key.get_mods() & pygame.KMOD_SHIFT):
                    self.selected_ids.clear()
                self.box_selecting = True
                self.box_start_screen = (mx, my)
                self.box_curr_screen = (mx, my)

    def _handle_mouse_up(self, event: pygame.event.Event):
        if getattr(self, "special_loco_modal", None):
            return
        if self.banc_coverage_modal:
            self.banc_coverage_modal.handle_mouse_up(event.pos, event.button)
            return
        if self.frag_picker_modal:
            return
        if event.button == 1 and self.gps_picker_modal:
            gm = self.gps_picker_modal
            was_panning = gm.is_panning
            gm.is_panning = False
            if was_panning and not getattr(gm, "pan_has_moved", False) and not gm.show_element_selector:
                if gm.map_rect.collidepoint(event.pos):
                    self._apply_gps_modal_pick(gm, event.pos[0], event.pos[1])
            return
        if event.button == 1:
            if self.inplace_editor:
                if getattr(self.inplace_editor, 'is_dragging', False):
                    self.inplace_editor.is_dragging = False
                    if getattr(self.inplace_editor, 'drag_moved', False):
                        self._record_editor_panel_pos(self.inplace_editor.px, self.inplace_editor.py)
                        self.inplace_editor.drag_moved = False
                self._clear_canvas_interaction_state()
                return

            if self.dragging_track_end:
                trk_id, _, fixed_pt = self.dragging_track_end
                if getattr(self, "track_end_drag_moved", False):
                    trk = self.engine.elements.get(trk_id)
                    if isinstance(trk, TrackSegment):
                        self._apply_track_endpoint_drag(trk, fixed_pt, self.track_end_drag_curr_logical, finalize_subdivision=True)
                    self.crank_engine()
                self.dragging_track_end = None
                self.track_end_drag_moved = False

            if self.dragging_selection:
                if self.drag_moved:
                    for sid in self.selected_ids:
                        el = self.engine.elements.get(sid)
                        if el and el.elem_type not in SYSTEM_LIST_TYPES:
                            LayoutTopologyAssistant.auto_suggest_connections(el, self.engine.elements)
                    self.crank_engine()
                self.dragging_selection = False
                self.drag_moved = False

            if self.box_selecting:
                x1, y1 = self.box_start_screen
                x2, y2 = self.box_curr_screen
                rect = pygame.Rect(min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1))
                if rect.width > 6 or rect.height > 6:
                    for eid, el in self.engine.elements.items():
                        sx, sy = self.logical_to_screen(el.x, el.y)
                        if rect.collidepoint(sx, sy): self.selected_ids.add(eid)
                self.box_selecting = False

        if event.button in (2, 3):
            self.is_panning = False

    def _handle_mouse_motion(self, event: pygame.event.Event):
        if getattr(self, "special_loco_modal", None):
            return
        if self.banc_coverage_modal:
            self.banc_coverage_modal.handle_mouse_move(event.pos)
            return
        if self.frag_picker_modal:
            self.frag_picker_modal.handle_mouse_move(event.pos)
            return
        if self.gps_picker_modal:
            gm = self.gps_picker_modal
            gm.hover_pos = event.pos
            if gm.is_panning:
                mx, my = event.pos
                dx = mx - gm.pan_start_mouse[0]
                dy = my - gm.pan_start_mouse[1]
                if abs(dx) > 3 or abs(dy) > 3:
                    gm.pan_has_moved = True
                sx, sy = gm.pan_start_world_px
                gm.center_lat, gm.center_lon = gm.tile_mgr.world_px_to_latlon(sx - dx, sy - dy, gm.zoom)
            return
        mx, my = event.pos
        if self.inplace_editor:
            if getattr(self.inplace_editor, 'is_dragging', False):
                new_px = mx + self.inplace_editor.drag_offset[0]
                new_py = my + self.inplace_editor.drag_offset[1]
                self.inplace_editor.px = new_px
                self.inplace_editor.py = new_py
                sx0, sy0 = getattr(self.inplace_editor, 'drag_start_pos', (new_px, new_py))
                if abs(new_px - sx0) > 2 or abs(new_py - sy0) > 2:
                    self.inplace_editor.drag_moved = True
            return

        if self.dragging_track_end:
            sx0, sy0 = getattr(self, "track_end_drag_start_screen", (mx, my))
            if not getattr(self, "track_end_drag_moved", False):
                if math.hypot(mx - sx0, my - sy0) < 5.0:
                    return
                self.push_undo_state()
                self.track_end_drag_moved = True
                trk_id_dbg = self.dragging_track_end[0]
                self.status_toast = f"Dragging endpoint of '{trk_id_dbg}' (45° snap + auto-sectioning enabled)..."
            trk_id, _, fixed_pt = self.dragging_track_end
            mlx, mly = self.screen_to_logical(mx, my)
            self.track_end_drag_curr_logical = (round(mlx * 2.0) / 2.0, round(mly * 2.0) / 2.0)
            trk = self.engine.elements.get(trk_id)
            if isinstance(trk, TrackSegment):
                self._apply_track_endpoint_drag(trk, fixed_pt, self.track_end_drag_curr_logical, finalize_subdivision=False)
        elif self.dragging_selection and self.selected_ids:
            if not self.drag_moved:
                sx0, sy0 = getattr(self, "drag_anchor_screen", (mx, my))
                if math.hypot(mx - sx0, my - sy0) < 5.0:
                    return
            mlx, mly = self.screen_to_logical(mx, my)
            dx = round((mlx - self.drag_anchor_logical[0]) * 2.0) / 2.0
            dy = round((mly - self.drag_anchor_logical[1]) * 2.0) / 2.0
            if (dx != 0 or dy != 0) and not self.drag_moved:
                self.push_undo_state()
                self.drag_moved = True
            if self.drag_moved:
                for sid, (ox, oy) in self.drag_initial_positions.items():
                    if sid in self.engine.elements:
                        nx = round((float(ox) + float(dx)) * 2.0) / 2.0
                        ny = round((float(oy) + float(dy)) * 2.0) / 2.0
                        self.engine.elements[sid].x = int(nx) if nx.is_integer() else nx
                        self.engine.elements[sid].y = int(ny) if ny.is_integer() else ny
        elif self.box_selecting:
            self.box_curr_screen = (mx, my)
        elif self.is_panning:
            self.cam_x = self.pan_start_cam[0] + (mx - self.pan_start_mouse[0])
            self.cam_y = self.pan_start_cam[1] + (my - self.pan_start_mouse[1])

    def _activate_hud_button(self, bkey: str):
        if bkey == "toggle_sim_select":
            if self.active_tool == "select":
                self.active_tool = "sim_crank"
                self.status_toast = "Mode: SIM/CRANK (Click elements to toggle physical state)"
            elif self.active_tool == "sim_crank":
                self.active_tool = "select"
                self.status_toast = "Mode: SELECT (Click elements to select/drag)"
            else:
                self.active_tool = "select"
                self.status_toast = "Mode: SELECT (Click elements to select/drag)"
        elif bkey == "all_signals_stop":
            self.turn_all_signals_to_stop()
        elif bkey == "open_big_map":
            self.open_big_map()
        elif bkey == "set_map_radius":
            self.cycle_map_view_radius(+1)
        elif bkey.startswith("tool_"):
            self.active_tool = bkey.replace("tool_", "")
            self.status_toast = f"Active Tool: {self.active_tool.upper()} (Click on field to place)"
        elif bkey == "undo": self.undo()
        elif bkey == "redo": self.redo()
        elif bkey == "verify": self.run_verification()
        elif bkey == "crank":
            self.crank_engine()
            self.status_toast = "Cranked DispatcherEngine logic!"
        elif bkey == "copy": self.copy_selected()
        elif bkey == "paste": self.paste_clipboard()
        elif bkey == "split": self.split_selected_track()
        elif bkey == "rotate": self.rotate_selected_track(1)
        elif bkey == "delete": self.delete_selected()
        elif bkey == "new":
            self.new_layout()
        elif bkey == "load":
            self.request_load_layout()
        elif bkey == "import_itcvl":
            self.request_import_itcvl()
        elif bkey == "import_atcs":
            self.request_import_atcs()
        elif bkey == "save": self.save_current_layout()
        elif bkey == "save_as":
            self.open_file_prompt("save_as", "")
        elif bkey == "merge":
            self.open_file_prompt("merge", "")
        elif bkey == "save_frag":
            self.prompt_save_fragment()
        elif bkey == "load_frag":
            self.open_frag_picker_modal()
        elif bkey == "banc_layouts":
            self.open_banc_coverage_modal()
        elif bkey == "banc_upload":
            self.upload_current_to_banc()
        elif bkey == "toggle_labels":
            self.show_labels = not self.show_labels
            self.status_toast = f"Labels {'Shown' if self.show_labels else 'Hidden'}"
        elif bkey == "toggle_elem_attrs":
            self.show_element_attributes = not self.show_element_attributes
            self.status_toast = f"Element Attributes: {'ON (●WIU ●CTC_ID ●Rules ●GPS ●Occ)' if self.show_element_attributes else 'OFF'}"
        elif bkey == "toggle_inferred":
            self.show_inferred_trains = not self.show_inferred_trains
            self.status_toast = f"Inferred Train Badges {'Shown' if self.show_inferred_trains else 'Hidden'}"
        elif bkey == "toggle_infer_logic":
            self.enable_inference_logic = not self.enable_inference_logic
            self.engine.enable_train_inference = self.enable_inference_logic
            if not self.enable_inference_logic:
                for el in self.engine.elements.values():
                    if hasattr(el, "_inferred_occupied"):
                        el._inferred_occupied = False
                        el._train_direction = None
                        el._train_name = None
                        el._estimated_speed_mph = None
            self.crank_engine()
            self.status_toast = f"Train Inference Logic {'Enabled' if self.enable_inference_logic else 'Disabled (Signals Only)'}"
        elif bkey == "load_log":
            if not self.playback_packets:
                default_log = getattr(self.engine, "raw_log_filepath", os.path.join(tempfile.gettempdir(), "apexbos_raw_packets.log"))
                if os.path.exists(default_log):
                    self.load_raw_packet_log(default_log)
                else:
                    self.file_prompt_mode = "load_log"
                    self.file_prompt_buffer = default_log
            else:
                self.playback_active = not self.playback_active
                st = "PLAYING" if self.playback_active else "PAUSED"
                self.status_toast = f"Playback: {st} ({self.playback_idx}/{len(self.playback_packets)})"
        elif bkey == "toggle_raw_log":
            is_on = self.engine.toggle_raw_packet_logging()
            st = "ENABLED" if is_on else "DISABLED"
            self.status_toast = f"Engine Raw Packet Logging: {st} -> '{self.engine.raw_log_filepath}'"

    # -----------------------------------------------------------------
    # Rendering 
    # -----------------------------------------------------------------
    def _draw_dotted_line(
        self,
        color: Tuple[int, int, int],
        s0: Tuple[int, int],
        s1: Tuple[int, int],
        line_w: int,
    ):
        """Draws a crisp dotted/dashed line segment between s0 and s1 (used for Out-of-Service tracks)."""
        x0, y0 = s0
        x1, y1 = s1
        dx = x1 - x0
        dy = y1 - y0
        length = math.hypot(dx, dy)
        if length < 2.0:
            pygame.draw.line(self.screen, color, s0, s1, line_w)
            return
        ux = dx / length
        uy = dy / length
        dot_len = max(3.0, 4.0 * self.zoom)
        step_len = max(7.0, 9.5 * self.zoom)
        draw_line = pygame.draw.line
        screen = self.screen
        t = 0.0
        while t < length:
            t_end = min(length, t + dot_len)
            draw_line(
                screen,
                color,
                (int(x0 + ux * t), int(y0 + uy * t)),
                (int(x0 + ux * t_end), int(y0 + uy * t_end)),
                line_w,
            )
            t += step_len

    def _draw_oos_center_badge(self, sx: int, sy: int, is_occupied: bool):
        """Draws centered 'OOS' letters at the midpoint of an Out-of-Service track segment."""
        oos_font = self._get_element_label_font(bold=True)
        txt_col = COLOR_TRACK_RED if is_occupied else COLOR_TRACK_WHITE
        oos_surf = self._render_cached_text(oos_font, "OOS", txt_col)
        ow, oh = oos_surf.get_width(), oos_surf.get_height()
        bg_rect = pygame.Rect(sx - ow // 2 - 3, sy - oh // 2 - 1, ow + 6, oh + 2)
        pygame.draw.rect(self.screen, COLOR_BG, bg_rect, border_radius=2)
        self.screen.blit(oos_surf, (sx - ow // 2, sy - oh // 2))

    def _track_color(self, el_dict: dict, flash_on: bool) -> Tuple[int, int, int]:
        if el_dict.get("collision_warning"): return COLOR_TRACK_RED if flash_on else COLOR_TRACK_FLASH_DARK_RED
        if el_dict.get("out_of_service"):
            return COLOR_TRACK_RED if (el_dict.get("occupied") or el_dict.get("hw_occupied") or el_dict.get("inferred_occupied")) else COLOR_TRACK_WHITE
        if el_dict.get("inferred_occupied") and el_dict.get("inferred_confirmed", False):
            return (140, 32, 32) if el_dict.get("is_dimmed") else COLOR_TRACK_RED
        if el_dict.get("hw_occupied") or (el_dict.get("occupied") and not el_dict.get("inferred_occupied")):
            return (130, 46, 26) if el_dict.get("is_dimmed") else COLOR_TRACK_HW_OCC_RED
        if el_dict.get("inferred_occupied"):
            return (185, 75, 75) if el_dict.get("is_dimmed") else COLOR_TRACK_LIGHT_RED
        if el_dict.get("is_dimmed"): return (110, 115, 125)
        if el_dict.get("green_path"): return COLOR_TRACK_GREEN
        return COLOR_TRACK_WHITE

    def _render_cached_text(self, font: pygame.font.Font, text: str, color: Tuple[int, int, int]) -> pygame.Surface:
        cache = getattr(self, "_text_surf_cache", None)
        if cache is None:
            cache = {}
            self._text_surf_cache = cache
        key = (id(font), text, color)
        surf = cache.get(key)
        if surf is None:
            if len(cache) >= 4096:
                cache.clear()
            surf = font.render(text, True, color)
            cache[key] = surf
        return surf

    def _is_point_visible(self, sx: int, sy: int, margin_x: int = 80, margin_y: int = 80) -> bool:
        return (-margin_x <= sx <= self.width + margin_x) and (-margin_y <= sy <= self.height + margin_y)

    def _is_seg_visible(self, s0: Tuple[int, int], s1: Tuple[int, int], margin: int = 80) -> bool:
        x0, y0 = s0
        x1, y1 = s1
        if (x0 < -margin and x1 < -margin) or (x0 > self.width + margin and x1 > self.width + margin):
            return False
        if (y0 < -margin and y1 < -margin) or (y0 > self.height + margin and y1 > self.height + margin):
            return False
        return True

    # -----------------------------------------------------------------
    # Directional Arrowheads for Lined Green Track Paths
    # -----------------------------------------------------------------
    def _draw_green_path_arrowhead(self, cx: float, cy: float, vx: float, vy: float, sz: float = 5.0):
        nx, ny = -vy, vx
        L_arr = sz * 1.5
        W_arr = sz * 0.95
        tip = (int(round(cx + vx * L_arr * 0.6)), int(round(cy + vy * L_arr * 0.6)))
        barb_l = (int(round(cx - vx * L_arr * 0.4 + nx * W_arr)), int(round(cy - vy * L_arr * 0.4 + ny * W_arr)))
        barb_r = (int(round(cx - vx * L_arr * 0.4 - nx * W_arr)), int(round(cy - vy * L_arr * 0.4 - ny * W_arr)))
        notch = (int(round(cx - vx * L_arr * 0.15)), int(round(cy - vy * L_arr * 0.15)))
        pts = [tip, barb_r, notch, barb_l]
        pygame.draw.polygon(self.screen, (235, 255, 240), pts)
        if self.zoom >= 0.7:
            pygame.draw.polygon(self.screen, (10, 40, 20), pts, 1)

    def _draw_track_bar_arrows(self, p1: Tuple[int, int], p2: Tuple[int, int], direction: str):
        if self.zoom < 0.45 or not direction:
            return
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 22.0 * self.zoom:
            return
        ux, uy = dx / length, dy / length
        dir_vec = DIR_SCREEN_VECTORS.get(direction.upper(), (1.0, 0.0))
        dot = ux * dir_vec[0] + uy * dir_vec[1]
        if dot > 0.05:
            vx, vy = ux, uy
        elif dot < -0.05:
            vx, vy = -ux, -uy
        else:
            vx, vy = dir_vec[0], dir_vec[1]

        sz = max(3.6, 4.8 * self.zoom)
        if length >= 150.0 * self.zoom:
            t_vals = (0.30, 0.70)
        else:
            t_vals = (0.50,)

        for t in t_vals:
            cx = p1[0] + ux * length * t
            cy = p1[1] + uy * length * t
            if self._is_point_visible(int(cx), int(cy), 20, 20):
                self._draw_green_path_arrowhead(cx, cy, vx, vy, sz)

    def _draw_link_green_arrows(self, p1: Tuple[int, int], p2: Tuple[int, int], direction: str):
        if self.zoom < 0.55 or not direction:
            return
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 38.0 * self.zoom:
            return
        ux, uy = dx / length, dy / length
        dir_vec = DIR_SCREEN_VECTORS.get(direction.upper(), (1.0, 0.0))
        dot = ux * dir_vec[0] + uy * dir_vec[1]
        if dot > 0.05:
            vx, vy = ux, uy
        elif dot < -0.05:
            vx, vy = -ux, -uy
        else:
            vx, vy = dir_vec[0], dir_vec[1]

        sz = max(3.6, 4.8 * self.zoom)
        cx = p1[0] + ux * length * 0.5
        cy = p1[1] + uy * length * 0.5
        if self._is_point_visible(int(cx), int(cy), 20, 20):
            self._draw_green_path_arrowhead(cx, cy, vx, vy, sz)

    def _draw_turnout_diamond_arrow(self, sx: int, sy: int, sz: float, direction: str):
        if not direction or self.zoom < 0.5:
            return
        dir_vec = DIR_SCREEN_VECTORS.get(direction.upper(), (1.0, 0.0))
        self._draw_green_path_arrowhead(sx, sy, dir_vec[0], dir_vec[1], sz=sz * 0.65)

    def _draw_octilinear_link(self, p1_log: Tuple[float, float], p2_log: Tuple[float, float], col1: Tuple[int, int, int], col2: Tuple[int, int, int], line_w: int, green_dir: Optional[str] = None):
        s_start = self.logical_to_screen(p1_log[0], p1_log[1])
        s_end = self.logical_to_screen(p2_log[0], p2_log[1])
        if not self._is_seg_visible(s_start, s_end, margin=100):
            return
        poly_log = LayoutTopologyAssistant.compute_45deg_polyline(p1_log, p2_log)
        if len(poly_log) == 2:
            scr_pts = [s_start, s_end]
            if col1 == col2:
                pygame.draw.line(self.screen, col1, s_start, s_end, line_w)
            else:
                mx, my = (s_start[0] + s_end[0]) // 2, (s_start[1] + s_end[1]) // 2
                pygame.draw.line(self.screen, col1, s_start, (mx, my), line_w)
                pygame.draw.line(self.screen, col2, (mx, my), s_end, line_w)
                if self.zoom >= 0.6:
                    pygame.draw.circle(self.screen, col1, (mx, my), max(2, line_w // 2))
        else:
            scr_pts = [s_start, self.logical_to_screen(poly_log[1][0], poly_log[1][1]), s_end]
            pygame.draw.line(self.screen, col1, scr_pts[0], scr_pts[1], line_w)
            if self.zoom >= 0.6:
                pygame.draw.circle(self.screen, col1, scr_pts[1], max(2, line_w // 2))
            pygame.draw.line(self.screen, col2, scr_pts[1], scr_pts[2], line_w)

        if col1 == COLOR_TRACK_GREEN and col2 == COLOR_TRACK_GREEN and green_dir:
            for i in range(len(scr_pts) - 1):
                self._draw_link_green_arrows(scr_pts[i], scr_pts[i + 1], green_dir)

    def _draw_section_separators(self, visible_track_screen_pts: List[Tuple[Tuple[int, int], Tuple[int, int]]]):
        """Draws dim perpendicular markers at visible track ends to show track section boundaries."""
        if self.zoom < 0.55:
            return
        col = (92, 104, 124)
        half = max(5, int(9 * self.zoom))
        use_dots = (self.zoom >= 1.15)
        dot_r = max(1, int(round(1.3 * self.zoom)))
        n_dots = 5
        for s0, s1 in visible_track_screen_pts:
            dx, dy = s1[0] - s0[0], s1[1] - s0[1]
            ln = math.hypot(dx, dy)
            if ln < 2.0:
                continue
            nx, ny = -dy / ln, dx / ln
            for sx, sy in (s0, s1):
                if not self._is_point_visible(sx, sy, 25, 25):
                    continue
                if use_dots:
                    for i in range(n_dots):
                        t = -half + (2.0 * half) * i / (n_dots - 1)
                        pygame.draw.circle(self.screen, col, (int(sx + nx * t), int(sy + ny * t)), dot_r)
                else:
                    pygame.draw.line(
                        self.screen,
                        col,
                        (int(sx - nx * half), int(sy - ny * half)),
                        (int(sx + nx * half), int(sy + ny * half)),
                        1,
                    )

    def draw_layout_state(self, state: dict, flash_on: bool):
        self._train_scroller_row_rects.clear()
        self._train_scroller_del_rects.clear()
        self._train_board_sort_rects.clear()
        self._train_board_btn_rects.clear()
        elements = state.get("elements", {})
        drawn_pairs = set()
        line_w = max(2 if self.zoom < 0.45 else 3, int(5 * self.zoom))

        track_endpoints: Dict[str, Tuple[Tuple[float, float], Tuple[float, float]]] = {}
        track_screen_pts: Dict[str, Tuple[Tuple[int, int], Tuple[int, int]]] = {}
        visible_track_screen_pts: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
        track_colors: Dict[str, Tuple[int, int, int]] = {}
        tile_buckets: Dict[Tuple[int, int], List[Tuple[str, Tuple[float, float]]]] = {}

        for eid, el in elements.items():
            et = el["elem_type"]
            if et == "track":
                p0, p1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                track_endpoints[eid] = (p0, p1)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                track_screen_pts[eid] = (s0, s1)
                track_colors[eid] = self._track_color(el, flash_on)
                t0 = (int(round(p0[0])), int(round(p0[1])))
                t1 = (int(round(p1[0])), int(round(p1[1])))
                if self._is_point_visible(s0[0], s0[1], 80, 80):
                    tile_buckets.setdefault(t0, []).append((eid, p0))
                if t1 != t0 and self._is_point_visible(s1[0], s1[1], 80, 80):
                    tile_buckets.setdefault(t1, []).append((eid, p1))
            elif et == "turnout":
                track_colors[eid] = self._track_color(el, flash_on)

        # 1. Draw Track Bars & Topological Links
        for eid, el in elements.items():
            etype = el["elem_type"]
            if etype not in ("track", "turnout"): continue
            col1 = track_colors[eid]

            if etype == "track":
                p0, p1 = track_endpoints[eid]
                s0, s1 = track_screen_pts[eid]
                is_vis = self._is_seg_visible(s0, s1, margin=120)
                if is_vis and self._is_seg_visible(s0, s1, margin=60):
                    visible_track_screen_pts.append((s0, s1))
                    if el.get("out_of_service"):
                        self._draw_dotted_line(col1, s0, s1, line_w)
                    else:
                        pygame.draw.line(self.screen, col1, s0, s1, line_w)
                        if (
                            line_w >= 4
                            and el.get("hw_occupied")
                            and not (el.get("inferred_occupied") and el.get("inferred_confirmed", False))
                        ):
                            pygame.draw.line(self.screen, COLOR_BG, s0, s1, max(1, line_w - 4))
                        if col1 == COLOR_TRACK_GREEN and el.get("green_path_dir"):
                            self._draw_track_bar_arrows(s0, s1, el["green_path_dir"])

                if not is_vis:
                    continue

                nbr_ids = [nid for d_list in el.get("neighbors", {}).values() for nid in d_list]
                for nid in nbr_ids:
                    pair_key = (eid, nid) if eid < nid else (nid, eid)
                    if pair_key in drawn_pairs or nid not in elements: continue
                    nbr = elements[nid]
                    if nbr["elem_type"] == "turnout": continue
                    drawn_pairs.add(pair_key)
                    col2 = track_colors.get(nid) or self._track_color(nbr, flash_on)
                    if nid in track_endpoints:
                        np0, np1 = track_endpoints[nid]
                        best_pair = min(
                            ((a, b) for a in (p0, p1) for b in (np0, np1)),
                            key=lambda ab: math.hypot(ab[0][0] - ab[1][0], ab[0][1] - ab[1][1]),
                        )
                        g_dir = (el.get("green_path_dir") or nbr.get("green_path_dir")) if (col1 == COLOR_TRACK_GREEN and col2 == COLOR_TRACK_GREEN) else None
                        self._draw_octilinear_link(best_pair[0], best_pair[1], col1, col2, line_w, green_dir=g_dir)

            elif etype == "turnout":
                t_log = (float(el["x"]), float(el["y"]))
                tsx, tsy = self.logical_to_screen(t_log[0], t_log[1])
                if not self._is_point_visible(tsx, tsy, margin_x=180, margin_y=180):
                    continue
                common_id = el.get("common_neighbor", "")
                norm_id = el.get("normal_neighbor", "")
                rev_id = el.get("reverse_neighbor", "")
                active_id = norm_id if el.get("state", 0) == 0 else rev_id
                inactive_id = rev_id if el.get("state", 0) == 0 else norm_id

                if inactive_id and inactive_id in elements:
                    inbr = elements[inactive_id]
                    target_pt = (float(inbr["x"]), float(inbr["y"]))
                    if inactive_id in track_endpoints:
                        ip0, ip1 = track_endpoints[inactive_id]
                        target_pt = min((ip0, ip1), key=lambda p: math.hypot(p[0] - t_log[0], p[1] - t_log[1]))
                    self._draw_octilinear_link(t_log, target_pt, COLOR_TURNOUT_TIE, COLOR_TURNOUT_TIE, max(1, line_w - 2))

                for leg_id in (common_id, active_id):
                    if leg_id and leg_id in elements:
                        lnbr = elements[leg_id]
                        leg_col = track_colors.get(leg_id) or self._track_color(lnbr, flash_on)
                        target_pt = (float(lnbr["x"]), float(lnbr["y"]))
                        if leg_id in track_endpoints:
                            lp0, lp1 = track_endpoints[leg_id]
                            target_pt = min((lp0, lp1), key=lambda p: math.hypot(p[0] - t_log[0], p[1] - t_log[1]))
                        g_dir = (el.get("green_path_dir") or lnbr.get("green_path_dir")) if (col1 == COLOR_TRACK_GREEN and leg_col == COLOR_TRACK_GREEN) else None
                        self._draw_octilinear_link(t_log, target_pt, col1, leg_col, line_w, green_dir=g_dir)

        # 1a. Dim track section separators (visible tracks only)
        self._draw_section_separators(visible_track_screen_pts)

        # 1b. Draw TrackJump Line-Break Links to Connected Track/Turnout
        for eid, el in elements.items():
            if el["elem_type"] == "track_jump":
                conn_id = el.get("connected_element", "")
                if conn_id and conn_id in elements:
                    j_log = (float(el["x"]), float(el["y"]))
                    cnbr = elements[conn_id]
                    c_col = track_colors.get(conn_id) or self._track_color(cnbr, flash_on)
                    target_pt = (float(cnbr["x"]), float(cnbr["y"]))
                    if conn_id in track_endpoints:
                        cp0, cp1 = track_endpoints[conn_id]
                        target_pt = min((cp0, cp1), key=lambda p: math.hypot(p[0] - j_log[0], p[1] - j_log[1]))
                    g_dir = cnbr.get("green_path_dir") if c_col == COLOR_TRACK_GREEN else None
                    self._draw_octilinear_link(j_log, target_pt, c_col, c_col, line_w, green_dir=g_dir)

        # 2. Gapless 1-Cell Welding (O(N) via spatial tile buckets)
        for bucket in tile_buckets.values():
            n_b = len(bucket)
            if n_b < 2:
                continue
            for i in range(n_b):
                tid_a, pa = bucket[i]
                col_a = track_colors[tid_a]
                for j in range(i + 1, n_b):
                    tid_b, pb = bucket[j]
                    if tid_a == tid_b:
                        continue
                    pair_key = (tid_a, tid_b) if tid_a < tid_b else (tid_b, tid_a)
                    if pair_key in drawn_pairs:
                        continue
                    drawn_pairs.add(pair_key)
                    col_b = track_colors[tid_b]
                    g_dir = (elements[tid_a].get("green_path_dir") or elements[tid_b].get("green_path_dir")) if (col_a == COLOR_TRACK_GREEN and col_b == COLOR_TRACK_GREEN) else None
                    self._draw_octilinear_link(pa, pb, col_a, col_b, line_w, green_dir=g_dir)

        if self.dragging_track_end:
            _, _, fixed_pt = self.dragging_track_end
            preview_pts = LayoutTopologyAssistant.compute_45deg_polyline(fixed_pt, self.track_end_drag_curr_logical)
            scr_prev = [self.logical_to_screen(px, py) for px, py in preview_pts]
            if len(scr_prev) >= 2:
                pygame.draw.lines(self.screen, COLOR_HANDLE_ACTIVE, False, scr_prev, max(2, line_w - 1))

        # 3. Draw Track Endpoint Handles, Signals & Placed System Lists
        r_sig = max(4 if self.zoom < 0.55 else 6, int(7.5 * self.zoom))
        handle_r = max(3, int(5.5 * self.zoom))
        show_elem_labels = self.show_labels and (self.zoom >= 0.42)
        draw_handles_all = (self.zoom >= 0.55)
        lbl_font_reg = self._get_element_label_font(bold=False) if self.show_labels else self.font_sm
        lbl_font_bold = self._get_element_label_font(bold=True) if self.show_labels else self.font_sm_bold

        for eid, el in elements.items():
            top_y = None
            etype = el["elem_type"]
            sx, sy = self.logical_to_screen(el["x"], el["y"])
            is_sel = (eid in self.selected_ids)

            if etype not in SYSTEM_LIST_TYPES and etype not in ("ptc_datetime", "date_time", "datetime"):
                if etype == "track":
                    s0, s1 = track_screen_pts[eid]
                    if not is_sel and not self._is_seg_visible(s0, s1, margin=80):
                        continue
                elif etype == "label":
                    if not is_sel and not self._is_point_visible(sx, sy, margin_x=240, margin_y=60):
                        continue
                else:
                    if not is_sel and not self._is_point_visible(sx, sy, margin_x=80, margin_y=80):
                        continue

            raw_label = el.get("label", "")
            label, fn_delta = parse_label_font_tag(raw_label)
            disp_tag = f"{eid} ({label})" if label else eid
            lpos = el.get("label_pos", "top")
            el_font_reg = self._get_element_label_font(bold=False, font_delta=fn_delta) if (fn_delta and self.show_labels) else (self._get_adjusted_font(12, font_delta=fn_delta, bold=False) if fn_delta else lbl_font_reg)
            el_font_bold = self._get_element_label_font(bold=True, font_delta=fn_delta) if (fn_delta and self.show_labels) else (self._get_adjusted_font(12, font_delta=fn_delta, bold=True) if fn_delta else lbl_font_bold)
            el_font_sm = self._get_adjusted_font(12, font_delta=fn_delta, bold=False) if fn_delta else self.font_sm

            if is_sel and etype not in SYSTEM_LIST_TYPES:
                pygame.draw.circle(self.screen, COLOR_SELECT_RING, (sx, sy), int(15 * self.zoom) + 5, 2)

            if el.get("collision_warning") and flash_on:
                pygame.draw.circle(self.screen, COLOR_TRACK_RED, (sx, sy), int(18 * self.zoom) + 4, 3)
                pygame.draw.circle(self.screen, (255, 190, 40), (sx, sy), int(24 * self.zoom) + 6, 2)

            if etype == "signal":
                base_col_name = el.get("base_color", "GRAY")
                lamp_rgb = LAMP_COLORS.get(base_col_name, LAMP_COLORS["GRAY"])
                if el.get("flashing", False) and not flash_on:
                    lamp_rgb = LAMP_COLORS["BLACK"]
                if self.zoom < 0.55:
                    pygame.draw.circle(self.screen, lamp_rgb, (sx, sy), r_sig)
                    self._draw_signal_circle_direction(sx, sy, r_sig, el.get("direction", "E"), lamp_rgb)
                else:
                    pygame.draw.circle(self.screen, (18, 22, 28), (sx, sy), r_sig + 2)
                    pygame.draw.circle(self.screen, lamp_rgb, (sx, sy), r_sig)
                    pygame.draw.circle(self.screen, COLOR_SIGNAL_MAST, (sx, sy), r_sig + 2, 1)
                    self._draw_signal_chevron(sx, sy, max(3, r_sig - 2), el.get("direction", "E"))

                if show_elem_labels or el.get("ctc_active") or (is_sel and self.show_labels):
                    pos_tag = el.get("position", "top")[0].upper()
                    disp_str = f"{eid}[{pos_tag}:{el.get('direction','E')}]" if self.show_labels else eid
                    s_surf = self._render_cached_text(el_font_reg, disp_str, COLOR_TEXT)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, s_surf.get_width(), s_surf.get_height(), lpos, r_sig + 5)
                    self.screen.blit(s_surf, (lbl_x, lbl_y))
                    if el.get("ctc_active"):
                        pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, s_surf.get_width() + 6, s_surf.get_height() + 4), 1, border_radius=2)
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - (r_sig + 2)

            elif etype == "track":
                if el.get("out_of_service"):
                    oos_occ = bool(el.get("occupied") or el.get("hw_occupied") or el.get("inferred_occupied") or el.get("collision_warning"))
                    self._draw_oos_center_badge(sx, sy, oos_occ)
                if draw_handles_all or is_sel or (self.dragging_track_end is not None and self.dragging_track_end[0] == eid):
                    s0, s1 = track_screen_pts[eid]
                    for end_idx, (esx, esy) in enumerate((s0, s1)):
                        is_dragging_this = (
                            self.dragging_track_end is not None
                            and self.dragging_track_end[0] == eid
                            and self.dragging_track_end[1] == end_idx
                        )
                        if not is_dragging_this and self._track_endpoint_has_neighbor(el, end_idx):
                            continue
                        if not is_sel and not self._is_point_visible(esx, esy, 20, 20):
                            continue
                        h_col = COLOR_HANDLE_ACTIVE if (is_dragging_this or is_sel) else COLOR_HANDLE
                        pygame.draw.rect(
                            self.screen, h_col,
                            (esx - handle_r, esy - handle_r, handle_r * 2, handle_r * 2),
                            0 if is_dragging_this else 2, border_radius=2,
                        )

                if (show_elem_labels or el.get("ctc_active") or (is_sel and self.show_labels)) and self._is_point_visible(sx, sy, 140, 50):
                    len_mi = el.get("length_miles", 0.5)
                    tk_title = f"{disp_tag} [{len_mi}mi]" if self.show_labels else disp_tag
                    id_surf = self._render_cached_text(el_font_bold, tk_title, COLOR_TEXT)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, id_surf.get_width(), id_surf.get_height(), lpos, int(15 * self.zoom))
                    self.screen.blit(id_surf, (lbl_x, lbl_y))
                    if el.get("ctc_active"):
                        pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, id_surf.get_width() + 6, id_surf.get_height() + 4), 1, border_radius=2)
                    if lpos == "top":
                        top_y = lbl_y

                if el.get("occupied"):
                    is_inferred = el.get("inferred_occupied") and not el.get("hw_occupied")
                    if not (is_inferred and not self.show_inferred_trains):
                        tname = el.get("train_name") or "TRN"
                        spd = el.get("estimated_speed_mph")
                        tdir = el.get("train_direction") or ""
                        is_dimmed = el.get("is_dimmed", False)

                        matched_trn = None
                        eng_obj = getattr(self, "engine", None)
                        ts_tracker = getattr(eng_obj, "train_scroller", None) if eng_obj is not None else None
                        if ts_tracker is not None and hasattr(ts_tracker, "trains"):
                            for trn in ts_tracker.trains.values():
                                occ_els = trn.get("occupied_elements") or []
                                if (
                                    trn.get("current_element_id") == eid
                                    or trn.get("last_element_id") == eid
                                    or eid in occ_els
                                    or trn.get("train_name") == tname
                                    or trn.get("assigned_name") == tname
                                ):
                                    matched_trn = trn
                                    if trn.get("assigned_name"):
                                        tname = trn["assigned_name"]
                                    if spd is None and trn.get("speed_mph") is not None:
                                        spd = trn.get("speed_mph")
                                    break
                        if matched_trn is not None:
                            if not is_train_tagged_on_layout(matched_trn):
                                continue
                        elif is_inferred or not (el.get("inferred_occupied") and el.get("inferred_confirmed", False)):
                            continue

                        occ_span = list(matched_trn.get("occupied_elements") or matched_trn.get("_inferred_span_elements") or []) if matched_trn else []
                        lead_id = matched_trn.get("current_element_id") if matched_trn else None
                        if len(occ_span) > 1 and lead_id and lead_id != eid and lead_id in elements:
                            continue

                        dim_tag = " (DIM)" if is_dimmed else ""
                        spd_txt = f"{spd:.1f}MPH" if spd is not None else "-.-MPH"
                        tag_parts = [p for p in (tname, tdir, spd_txt) if p]
                        badge_txt = f"{' '.join(tag_parts)}{dim_tag}".strip()
                        tag_font = getattr(self, "font_xs", self.font_sm_thin)
                        b_col = (175, 185, 195) if is_dimmed else (225, 240, 255)
                        b_surf = self._render_cached_text(tag_font, badge_txt, b_col)
                        pad_w, pad_h = b_surf.get_width() + 6, b_surf.get_height() + 2
                        badge_pos = "bottom" if lpos == "top" else ("top" if lpos == "bottom" else ("right" if lpos == "left" else "left"))
                        bx, by = self._get_label_rect(sx, sy, pad_w, pad_h, badge_pos, max(6, int(8 * self.zoom)))
                        m_pos_c = pygame.mouse.get_pos()
                        c_hov_ok = (
                            self._get_topmost_ui_layer_at(m_pos_c[0], m_pos_c[1]) is None
                            and 46 <= m_pos_c[1] <= (self.height - 26)
                            and pygame.Rect(bx, by, pad_w, pad_h).collidepoint(m_pos_c)
                        )
                        if c_hov_ok:
                            big_f = getattr(self, "font_lg", getattr(self, "font_md", self.font_sm_bold))
                            big_s = self._render_cached_text(big_f, badge_txt, (230, 236, 245) if is_dimmed else (255, 255, 255))
                            bw_b, bh_b = big_s.get_width() + 14, big_s.get_height() + 8
                            bx_b = max(6, min(self.width - bw_b - 6, (bx + pad_w // 2) - bw_b // 2))
                            by_b = max(48, min(self.height - bh_b - 28, (by + pad_h // 2) - bh_b // 2))
                            badge_box = pygame.Surface((bw_b, bh_b), pygame.SRCALPHA)
                            pygame.draw.rect(badge_box, (42, 50, 65, 255) if is_dimmed else (16, 68, 165, 255), (0, 0, bw_b, bh_b), border_radius=5)
                            pygame.draw.rect(badge_box, (155, 168, 185, 255) if is_dimmed else (140, 215, 255, 255), (0, 0, bw_b, bh_b), 2, border_radius=5)
                            badge_box.blit(big_s, (7, 4))
                            self.screen.blit(badge_box, (bx_b, by_b))
                            if badge_pos == "top":
                                top_y = min(top_y, by_b) if top_y is not None else by_b
                        else:
                            badge_box = pygame.Surface((pad_w, pad_h), pygame.SRCALPHA)
                            bg_rgba = (30, 40, 55, 70) if is_dimmed else (24, 88, 195, 85)
                            border_rgba = (95, 105, 120, 95) if is_dimmed else (95, 170, 245, 125)
                            pygame.draw.rect(badge_box, bg_rgba, (0, 0, pad_w, pad_h), border_radius=3)
                            pygame.draw.rect(badge_box, border_rgba, (0, 0, pad_w, pad_h), 1, border_radius=3)
                            badge_box.blit(b_surf, (3, 1))
                            self.screen.blit(badge_box, (bx, by))
                            if badge_pos == "top":
                                top_y = min(top_y, by) if top_y is not None else by

                if top_y is None:
                    top_y = sy - max(4, int(6 * self.zoom))

            elif etype == "turnout":
                sz = max(4 if self.zoom < 0.55 else 6, int(7 * self.zoom))
                pts = [(sx, sy - sz), (sx + sz, sy), (sx, sy + sz), (sx - sz, sy)]
                t_col = track_colors[eid]
                pygame.draw.polygon(self.screen, t_col, pts)
                if t_col == COLOR_TRACK_GREEN and el.get("green_path_dir"):
                    self._draw_turnout_diamond_arrow(sx, sy, sz, el["green_path_dir"])

                if show_elem_labels or el.get("ctc_active") or (is_sel and self.show_labels):
                    align_char = "N" if el.get("state", 0) == 0 else "R"
                    t_title = f"{disp_tag}[{align_char}]" if self.show_labels else disp_tag
                    t_surf = self._render_cached_text(el_font_bold, t_title, COLOR_EDIT_ACCENT)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, t_surf.get_width(), t_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(t_surf, (lbl_x, lbl_y))
                    if el.get("ctc_active"):
                        pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, t_surf.get_width() + 6, t_surf.get_height() + 4), 1, border_radius=2)
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - sz

            elif etype == "crossing":
                gate = el.get("gate_status", "OPEN")
                col = COLOR_CROSSING_DOWN if gate == "DOWN" else COLOR_CROSSING_OPEN
                sz = max(7, int(9 * self.zoom))
                pygame.draw.line(self.screen, col, (sx - sz, sy - sz), (sx + sz, sy + sz), 3)
                pygame.draw.line(self.screen, col, (sx - sz, sy + sz), (sx + sz, sy - sz), 3)

                if show_elem_labels or (is_sel and self.show_labels):
                    c_surf = self._render_cached_text(el_font_sm, f"{disp_tag}[{gate}]", col)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, c_surf.get_width(), c_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(c_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - sz

            elif etype == "base":
                sz = max(7, int(9 * self.zoom))
                pts = [(sx, sy - sz), (sx - sz, sy + sz), (sx + sz, sy + sz)]
                rad_id = el.get("radio_id")
                rad_tag = f" [ID:{rad_id}]" if rad_id is not None else ""

                last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)
                active_col = (195, 155, 255)
                dark_col = (65, 72, 85)
                if last_ts <= 0.0:
                    col = dark_col
                    is_active = False
                    age = 999.0
                else:
                    age = max(0.0, time.time() - last_ts)
                    if age < 3.5:
                        col = active_col
                        is_active = True
                    elif age >= 15.0:
                        col = dark_col
                        is_active = False
                    else:
                        fade = min(1.0, max(0.0, (age - 3.5) / (15.0 - 3.5)))
                        col = (
                            int(round(active_col[0] * (1.0 - fade) + dark_col[0] * fade)),
                            int(round(active_col[1] * (1.0 - fade) + dark_col[1] * fade)),
                            int(round(active_col[2] * (1.0 - fade) + dark_col[2] * fade)),
                        )
                        is_active = (fade < 0.45)

                line_th = 3 if (is_active and age < 2.0) else 2
                pygame.draw.polygon(self.screen, col, pts, line_th)
                pygame.draw.circle(self.screen, col, (sx, sy - sz - 3), 3, 0 if is_active else 1)
                if is_active and age < 2.0:
                    pygame.draw.circle(self.screen, col, (sx, sy - sz - 3), max(5, int(6.5 * self.zoom)), 1)

                if show_elem_labels or (is_sel and self.show_labels):
                    b_surf = self._render_cached_text(el_font_sm, f"{disp_tag}{rad_tag}(Ch{el.get('channel')})", col)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, b_surf.get_width(), b_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(b_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - sz - 3

            elif etype == "station":
                w, h = max(14, int(18 * self.zoom)), max(10, int(12 * self.zoom))
                pygame.draw.rect(self.screen, COLOR_LANDMARK, (sx - w // 2, sy - h // 2, w, h), border_radius=3)

                if show_elem_labels or (is_sel and self.show_labels):
                    s_surf = self._render_cached_text(el_font_sm, disp_tag, COLOR_LANDMARK)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, s_surf.get_width(), s_surf.get_height(), lpos, h // 2 + 5)
                    self.screen.blit(s_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - h // 2

            elif etype == "bridge":
                w, h = max(18, int(24 * self.zoom)), max(10, int(14 * self.zoom))
                pygame.draw.line(self.screen, COLOR_LANDMARK, (sx - w // 2, sy - h // 2), (sx + w // 2, sy - h // 2), 2)
                pygame.draw.line(self.screen, COLOR_LANDMARK, (sx - w // 2, sy + h // 2), (sx + w // 2, sy + h // 2), 2)

                if show_elem_labels or (is_sel and self.show_labels):
                    b_surf = self._render_cached_text(el_font_sm, disp_tag, COLOR_TEXT_DIM)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, b_surf.get_width(), b_surf.get_height(), lpos, h // 2 + 5)
                    self.screen.blit(b_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - h // 2

            elif etype == "diamond":
                sz = max(8, int(11 * self.zoom))
                pts = [(sx, sy - sz), (sx + sz, sy), (sx, sy + sz), (sx - sz, sy)]
                pygame.draw.polygon(self.screen, COLOR_LANDMARK, pts, 2)

                if show_elem_labels or (is_sel and self.show_labels):
                    d_surf = self._render_cached_text(el_font_sm, disp_tag, COLOR_TEXT_DIM)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, d_surf.get_width(), d_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(d_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - sz

            elif etype == "label":
                if self.show_labels:
                    if fn_delta:
                        l_base = 12 if self.zoom < 0.65 else 17
                        l_font = self._get_adjusted_font(l_base, font_delta=fn_delta, bold=(self.zoom >= 0.65))
                    else:
                        l_font = self.font_sm if self.zoom < 0.65 else self.font_lg
                    l_surf = self._render_cached_text(l_font, label or eid, COLOR_LANDMARK)
                    self.screen.blit(l_surf, (sx - l_surf.get_width() // 2, sy))

            elif etype == "track_jump":
                letter = (el.get("letter") or "A").upper()
                paired_id = el.get("paired_jump_id") or ""
                rad = max(11, int(13 * self.zoom))
                pygame.draw.circle(self.screen, (26, 38, 58), (sx, sy), rad)
                pygame.draw.circle(self.screen, COLOR_EDIT_ACCENT, (sx, sy), rad, 2)
                ltr_surf = self._render_cached_text(self.font_md, letter, (255, 230, 90))
                self.screen.blit(ltr_surf, (sx - ltr_surf.get_width() // 2, sy - ltr_surf.get_height() // 2))
                if show_elem_labels or (is_sel and self.show_labels):
                    pair_tag = f"->{paired_id}" if paired_id else ""
                    j_surf = self._render_cached_text(el_font_sm, f"{eid}[{letter}{pair_tag}]", COLOR_EDIT_ACCENT)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, j_surf.get_width(), j_surf.get_height(), lpos, rad + 4)
                    self.screen.blit(j_surf, (lbl_x, lbl_y))
                    if lpos == "top":
                        top_y = lbl_y
                if top_y is None:
                    top_y = sy - rad

            elif etype in ("ptc_datetime", "date_time", "datetime"):
                def_w = el.get("width") or 240
                def_h = el.get("height") or 50
                w, h = max(120, int(def_w * self.zoom)), max(36, int(def_h * self.zoom))
                clk_surf = pygame.Surface((w, h), pygame.SRCALPHA)
                pygame.draw.rect(clk_surf, (22, 28, 38, 220), (0, 0, w, h), border_radius=6)
                pygame.draw.rect(clk_surf, (45, 145, 235), (0, 0, w, h), 2, border_radius=6)
                title_txt = f"PTC CLOCK - {disp_tag}" if label else f"PTC DATE/TIME [{eid}]"
                hdr_surf = el_font_sm.render(title_txt, True, (190, 215, 245))
                clk_surf.blit(hdr_surf, (8, 4))
                dt_str = el.get("datetime_str") or el.get("last_datetime_str") or "--- --:--:-- UTC"
                val_surf = self.font_md.render(dt_str, True, (100, 240, 255))
                clk_surf.blit(val_surf, (8, max(4, h - val_surf.get_height() - 5)))
                self.screen.blit(clk_surf, (sx, sy))
                if eid in self.selected_ids:
                    pygame.draw.rect(self.screen, COLOR_SELECT_RING, (sx - 2, sy - 2, w + 4, h + 4), 2, border_radius=8)

            elif etype in SYSTEM_LIST_TYPES:
                if etype == "train_scroller":
                    def_w = max(660, int(el.get("width") or 680))
                    def_h = int(el.get("height") or 165)
                    w, h = max(460, int(def_w * self.zoom)), max(130, int(def_h * self.zoom))
                    self._train_board_panel_rect = pygame.Rect(sx, sy, w, h)
                    panel = pygame.Surface((w, h), pygame.SRCALPHA)
                    panel.fill(COLOR_HUD_BG)
                    bd_col = COLOR_SELECT_RING if eid in self.selected_ids else COLOR_HUD_BORDER
                    pygame.draw.rect(panel, bd_col, (0, 0, w, h), 2, border_radius=6)

                    self.engine.train_scroller.prune_rf_trains()
                    trains = sort_train_board_rows(
                        [t for t in self.engine.train_scroller.trains.values() if is_train_visible_on_board(t)],
                        sort_col=self._train_board_sort_col,
                        sort_desc=self._train_board_sort_desc,
                    )
                    avail_rows = max(1, (h - 52) // 19)
                    self._train_board_avail_rows = avail_rows
                    self._train_board_total_items = len(trains)
                    max_scroll = max(0, len(trains) - avail_rows)
                    self._train_board_scroll_offset = max(0, min(max_scroll, self._train_board_scroll_offset))

                    hdr = f"[TRAIN BOARD] {disp_tag} ({len(trains)} active)"
                    panel.blit(self.font_md.render(hdr, True, COLOR_CROSSING_OPEN), (10, 8))

                    # Recent Activity sort toggle button in header
                    m_pos_hdr = pygame.mouse.get_pos()
                    tb_can_hover = (self._get_topmost_ui_layer_at(m_pos_hdr[0], m_pos_hdr[1]) == "train_board")
                    rec_active = (self._train_board_sort_col == "recent")
                    rec_lbl = ("Recent v" if self._train_board_sort_desc else "Recent ^") if rec_active else "Recent"
                    ts_rec = self.font_sm_bold.render(rec_lbl, True, (255, 235, 130) if rec_active else (235, 245, 255))
                    bw_rec = ts_rec.get_width() + 10
                    bx_rec = w - 8 - bw_rec
                    if bx_rec > 185:
                        rec_local = pygame.Rect(bx_rec, 5, bw_rec, 19)
                        rec_scr = pygame.Rect(sx + bx_rec, sy + 5, bw_rec, 19)
                        rec_hov = tb_can_hover and rec_scr.collidepoint(m_pos_hdr)
                        pygame.draw.rect(panel, (42, 92, 132) if rec_active else ((20, 85, 125) if rec_hov else (32, 42, 58)), rec_local, border_radius=4)
                        pygame.draw.rect(panel, (255, 210, 75) if rec_active else ((0, 210, 255) if rec_hov else COLOR_HUD_BORDER), rec_local, 1, border_radius=4)
                        panel.blit(ts_rec, (bx_rec + 5, 7))
                        self._train_board_btn_rects["recent"] = rec_scr

                    ts_cols = [
                        (10,  90,  "SOURCE",       "source"),
                        (102, 130, "TRAIN / NAME", "name"),
                        (234, 66,  "SPD/PWR",      "spd_pwr"),
                        (302, 40,  "DIR",          "dir"),
                        (344, 52,  "SIG",          "sig"),
                        (398, 46,  "TRD",          "trd"),
                        (446, 36,  "PSI",          None),
                        (484, 40,  "MOT",          None),
                        (526, 34,  "LGT",          None),
                        (562, 100, "LOC / INFO",   None),
                    ]
                    for cx, cw, clbl, sort_k in ts_cols:
                        if cx + 22 < w - 26:
                            is_sorted = (sort_k is not None and self._train_board_sort_col == sort_k)
                            arrow = (" v" if self._train_board_sort_desc else " ^") if is_sorted else ""
                            disp_hdr = f"{clbl}{arrow}"
                            hit_w = min(cw, max(24, (w - 26) - cx))
                            hdr_scr = pygame.Rect(sx + cx - 2, sy + 26, hit_w, 16)
                            is_hdr_hov = (tb_can_hover and sort_k is not None and hdr_scr.collidepoint(m_pos_hdr))
                            if sort_k is not None:
                                self._train_board_sort_rects.append((hdr_scr, sort_k))
                            if is_sorted:
                                pygame.draw.rect(panel, (28, 66, 98), (cx - 2, 26, hit_w, 16), border_radius=3)
                                h_col = (255, 225, 95)
                            elif is_hdr_hov:
                                pygame.draw.rect(panel, (24, 46, 70), (cx - 2, 26, hit_w, 16), border_radius=3)
                                h_col = (120, 230, 255)
                            else:
                                h_col = (140, 180, 220)
                            panel.blit(self.font_sm_bold.render(disp_hdr, True, h_col), (cx, 28))
                    pygame.draw.line(panel, (55, 75, 105), (10, 43), (w - 10, 43), 1)

                    if not trains:
                        panel.blit(self.font_sm.render("No trains on board (PTC Inferred / HOT/EOT/DPU / EMP).", True, COLOR_TEXT_DIM), (10, 52))
                    else:
                        now_wall = time.time()
                        right_lim = w - 28
                        vis_trains = trains[self._train_board_scroll_offset : self._train_board_scroll_offset + avail_rows]
                        for drawn_idx, trn in enumerate(vis_trains):
                            row_y = 46 + drawn_idx * 19
                            if row_y + 18 > h - 4:
                                break
                            st = trn.get("status", "Confirmed")
                            src = str(trn.get("train_source") or "PTC Inferred")
                            is_rf = bool(trn.get("is_rf_train", False))
                            is_dimmed = bool(trn.get("is_dimmed", False))
                            last_rx_ts = float(trn.get("last_packet_ts") or trn.get("updated_ts") or now_wall)
                            age_sec = max(0.0, now_wall - last_rx_ts)
                            fade_max = float(trn.get("rf_timeout_sec") or RF_TRAIN_TIMEOUT_SEC) if is_rf else 180.0

                            disp_name = trn.get("assigned_name") or trn.get("train_name", "TRN")
                            if trn.get("assigned_id"):
                                disp_name = f"{disp_name} (#{trn['assigned_id']})"
                            spd_txt = trn.get("speed_str") or (f"{trn.get('speed_mph', 0.0):.1f}MPH" if trn.get("speed_mph") is not None else "-.-MPH")
                            if str(spd_txt).strip().upper() in ("", "UNK.", "UNK", "---"):
                                spd_txt = "-.-MPH"
                            spd_txt = spd_txt.replace(" MPH", "MPH")
                            dir_txt = str(trn.get("direction") or "---")
                            rssi_avg = trn.get("rssi_avg")
                            sig_txt = f"{rssi_avg:.0f}dB" if rssi_avg is not None else "---"
                            trend_code = str(trn.get("rssi_trend") or "NONE").upper()
                            trd_txt = str(trn.get("rssi_trend_label") or "---")
                            psi_val = trn.get("psi")
                            psi_txt = str(int(psi_val)) if psi_val is not None else "---"
                            mot_txt = str(trn.get("motion") or "---")
                            lgt_txt = str(trn.get("light_str") or "---")
                            loc_txt = str(trn.get("last_location", "") or trn.get("current_element_id", "") or "")

                            # Row interaction
                            row_screen_rect = pygame.Rect(sx + 10, sy + row_y, w - 38, 18)
                            self._train_scroller_row_rects.append((row_screen_rect, trn))

                            # Delete train [x] button
                            del_rect = pygame.Rect(sx + w - 24, sy + row_y + 1, 16, 16)
                            tkey = trn.get("train_key") or trn.get("train_name")
                            self._train_scroller_del_rects.append((del_rect, tkey))
                            m_pos = pygame.mouse.get_pos()
                            is_del_h = tb_can_hover and del_rect.collidepoint(m_pos)
                            del_c = (255, 75, 75) if is_del_h else (160, 80, 80)
                            del_surf = self.font_sm_bold.render("x", True, del_c)
                            panel.blit(del_surf, (w - 22, row_y + 1))

                            # Highlight if row hovered
                            if tb_can_hover and row_screen_rect.collidepoint(m_pos) and not is_del_h:
                                row_hl = pygame.Surface((w - 38, 18), pygame.SRCALPHA)
                                row_hl.fill((35, 75, 125, 160))
                                panel.blit(row_hl, (10, row_y))
                                pygame.draw.rect(panel, (80, 200, 255, 230), (10, row_y, w - 38, 18), 1, border_radius=3)

                            if src == "HOT/EOT/DPU":
                                src_badge, base_src_col, base_col = "HOT/EOT/DPU", (75, 245, 195), (195, 255, 235)
                            elif src == "HOT/EOT":
                                src_badge, base_src_col, base_col = "HOT/EOT", (255, 105, 180), (255, 195, 225)
                            elif src == "DPU":
                                src_badge, base_src_col, base_col = "DPU", (255, 165, 65), (255, 215, 155)
                            elif src == "PTC Loco":
                                src_badge, base_src_col, base_col = "PTC Loco", (155, 175, 255), (210, 225, 255)
                            elif src == "EMP":
                                src_badge, base_src_col, base_col = "EMP", (185, 135, 255), (220, 195, 255)
                            else:
                                src_badge = "PTC Inf" if st != "Confirmed" else "PTC Cnf"
                                if st == "Potential":
                                    base_src_col, base_col = (255, 185, 40), (255, 215, 130)
                                elif st == "Inferred":
                                    base_src_col, base_col = (75, 205, 255), (160, 220, 255)
                                else:
                                    base_src_col, base_col = (90, 255, 130), (180, 255, 190)

                            if is_dimmed:
                                st_col, col = (120, 125, 135), (130, 135, 145)
                            else:
                                st_col = fade_rgb_by_age(base_src_col, age_sec, fade_max)
                                col = fade_rgb_by_age(base_col, age_sec, fade_max)

                            trd_col = fade_rgb_by_age(
                                (70, 245, 135) if trend_code == "TOWARDS" else ((255, 125, 85) if trend_code == "AWAY" else (145, 155, 170)),
                                age_sec, fade_max,
                            )
                            mot_col = fade_rgb_by_age(
                                (80, 245, 140) if mot_txt == "MOV" else ((255, 195, 70) if mot_txt == "STOP" else (125, 130, 140)),
                                age_sec, fade_max,
                            )
                            lgt_col = fade_rgb_by_age((255, 235, 95) if lgt_txt == "ON" else (125, 130, 140), age_sec, fade_max)

                            panel.blit(self.font_sm_bold.render(src_badge[:11], True, st_col), (10, row_y))
                            if 102 + 20 < right_lim:
                                panel.blit(self.font_sm.render(disp_name[:18], True, col), (102, row_y))
                            if 234 + 20 < right_lim:
                                panel.blit(self.font_sm.render(spd_txt[:9], True, col), (234, row_y))
                            if 302 + 16 < right_lim:
                                panel.blit(self.font_sm.render(dir_txt[:4], True, col), (302, row_y))
                            if 344 + 20 < right_lim:
                                panel.blit(self.font_sm.render(sig_txt[:7], True, col), (344, row_y))
                            if 398 + 20 < right_lim:
                                panel.blit(self.font_sm_bold.render(trd_txt[:5], True, trd_col), (398, row_y))
                            if 446 + 18 < right_lim:
                                panel.blit(self.font_sm.render(psi_txt[:4], True, col), (446, row_y))
                            if 484 + 18 < right_lim:
                                panel.blit(self.font_sm_bold.render(mot_txt[:4], True, mot_col), (484, row_y))
                            if 526 + 16 < right_lim:
                                panel.blit(self.font_sm_bold.render(lgt_txt[:3], True, lgt_col), (526, row_y))
                            if 562 + 24 < right_lim and loc_txt:
                                rem_chars = max(6, int((right_lim - 562) / 6.5))
                                panel.blit(self.font_sm.render(loc_txt[:rem_chars], True, col), (562, row_y))

                    self.screen.blit(panel, (sx, sy))
                elif etype == "chat":
                    def_w = el.get("width") or 460
                    def_h = el.get("height") or 220
                    w, h = max(320, int(def_w * self.zoom)), max(130, int(def_h * self.zoom))
                    panel = pygame.Surface((w, h), pygame.SRCALPHA)
                    panel.fill(COLOR_HUD_BG)
                    bd_col = COLOR_SELECT_RING if eid in self.selected_ids else COLOR_HUD_BORDER
                    pygame.draw.rect(panel, bd_col, (0, 0, w, h), 2, border_radius=6)
                    hdr = f"[CHAT] {disp_tag} (Rows: {el.get('extra_info') or 12} | {def_w}x{def_h}px)"
                    panel.blit(self.font_md.render(hdr, True, (90, 225, 255)), (10, 6))
                    ctrl_preview = "[Mute] [Filter:RegEx] [Excl:RegEx] [ID/Names] [PgUp] [PgDn] [Clear]"
                    panel.blit(self.font_sm.render(ctrl_preview, True, (150, 185, 225)), (10, 26))
                    pygame.draw.line(panel, (55, 75, 105), (10, 42), (w - 10, 42), 1)
                    panel.blit(self.font_sm.render("[12:00:00] Dispatcher: Encrypted Banc cloud chat ready (@<identity> supported)", True, COLOR_TEXT_DIM), (10, 48))
                    inp_h = 24
                    inp_y = max(68, h - inp_h - 6)
                    pygame.draw.rect(panel, (12, 16, 24), (10, inp_y, max(80, w - 72), inp_h), border_radius=4)
                    pygame.draw.rect(panel, (60, 90, 130), (10, inp_y, max(80, w - 72), inp_h), 1, border_radius=4)
                    panel.blit(self.font_sm.render("Type message or @<identity>... (B/I/U/Color)", True, (110, 130, 155)), (16, inp_y + 4))
                    pygame.draw.rect(panel, (35, 110, 85), (w - 56, inp_y, 46, inp_h), border_radius=4)
                    panel.blit(self.font_sm_bold.render("Send", True, (255, 255, 255)), (w - 48, inp_y + 4))
                    self.screen.blit(panel, (sx, sy))
                elif etype == "special_locos_panel":
                    def_w = el.get("width") or 640
                    def_h = el.get("height") or 200
                    w, h = max(360, int(def_w * self.zoom)), max(120, int(def_h * self.zoom))
                    panel = pygame.Surface((w, h), pygame.SRCALPHA)
                    panel.fill(COLOR_HUD_BG)
                    bd_col = COLOR_SELECT_RING if eid in self.selected_ids else (255, 209, 102)
                    pygame.draw.rect(panel, bd_col, (0, 0, w, h), 2, border_radius=6)
                    wf_lbl = os.path.basename(resolve_global_special_locos_filepath() or "") or "special_locos.json"
                    hdr = f"[SPECIAL LOCOS] {disp_tag} (Global: {wf_lbl} | Rows: {el.get('extra_info') or 10} | {def_w}x{def_h}px)"
                    panel.blit(self.font_md.render(hdr, True, (255, 215, 110)), (10, 8))
                    panel.blit(self.font_sm.render("UNIT        VIA        DIR/SPD     BEST EST. LOCATION             RSSI   AGE", True, (150, 175, 210)), (10, 30))
                    pygame.draw.line(panel, (55, 75, 105), (10, 46), (w - 10, 46), 1)
                    panel.blit(self.font_sm.render("★ UP 9324    PTC Loco   E  42MPH    34.0512,-117.1820 (GPS ±0.05mi)  -67dB  2s", True, (255, 215, 110)), (10, 52))
                    panel.blit(self.font_sm.render("Click [Edit Locos...] in properties to configure watchlist IDs", True, (130, 160, 195)), (10, 72))
                    self.screen.blit(panel, (sx, sy))
                elif etype == "emp_panel":
                    def_w = el.get("width") or 640
                    def_h = el.get("height") or 210
                    w, h = max(360, int(def_w * self.zoom)), max(120, int(def_h * self.zoom))
                    panel = pygame.Surface((w, h), pygame.SRCALPHA)
                    panel.fill(COLOR_HUD_BG)
                    bd_col = COLOR_SELECT_RING if eid in self.selected_ids else COLOR_HUD_BORDER
                    pygame.draw.rect(panel, bd_col, (0, 0, w, h), 2, border_radius=6)
                    hdr = f"[EMP TRACKER] {disp_tag} (Rows: {el.get('extra_info') or 12} | {def_w}x{def_h}px)"
                    panel.blit(self.font_md.render(hdr, True, (90, 225, 255)), (10, 8))
                    panel.blit(self.font_sm.render("MSG   FROM -> TO                   INFO                        RSSI   CNT", True, (150, 175, 210)), (10, 30))
                    pygame.draw.line(panel, (55, 75, 105), (10, 46), (w - 10, 46), 1)
                    sample_rows = [
                        ("E1071 b.up.bo -> l.up.3321          ENFORCE / BRAKE             -68dB  2", (255, 72, 72)),
                        ("E1030 l.up.3321 -> b.up.bo          CONSIST 6800T 85c            -71dB  4", (55, 225, 240)),
                        ("E1041 b.up.bo -> l.up.3321          BULLETIN Form B              -74dB  1", (95, 170, 255)),
                    ]
                    ry_off = 52
                    for txt, col in sample_rows:
                        if ry_off + 18 < h:
                            panel.blit(self.font_sm.render(txt, True, col), (10, ry_off))
                            ry_off += 18
                    self.screen.blit(panel, (sx, sy))
                else:
                    def_w = el.get("width") or (580 if etype == "packet_scroller" else 450)
                    def_h = el.get("height") or (195 if etype == "packet_scroller" else 150)
                    w, h = int(def_w * self.zoom), int(def_h * self.zoom)
                    panel = pygame.Surface((max(180, w), max(60, h)), pygame.SRCALPHA)
                    panel.fill(COLOR_HUD_BG)
                    bd_col = COLOR_SELECT_RING if eid in self.selected_ids else COLOR_HUD_BORDER
                    pygame.draw.rect(panel, bd_col, (0, 0, panel.get_width(), panel.get_height()), 2, border_radius=6)
                    hdr = f"[{etype.upper()}] {disp_tag} (Rows: {el.get('extra_info') or 10} | Default: {def_w}x{def_h}px)"
                    panel.blit(self.font_md.render(hdr, True, COLOR_CROSSING_OPEN), (10, 8))
                    if etype == "packet_scroller":
                        panel.blit(self.font_sm.render("Stats: Elapsed | Total Pkts & Pkts/min | Per-Channel Pkts & Pkts/min", True, COLOR_LANDMARK), (10, 32))
                        panel.blit(self.font_sm.render("Optional Telemetry List Panel (Double-click to configure size & rows)", True, COLOR_TEXT_DIM), (10, 52))
                    else:
                        panel.blit(self.font_sm.render("Optional Telemetry List Panel (Double-click to configure size & rows)", True, COLOR_TEXT_DIM), (10, 34))
                    self.screen.blit(panel, (sx, sy))

            if self.show_element_attributes and top_y is not None:
                self._draw_element_attribute_dots(el, sx, sy, top_y)

        if self.box_selecting:
            x1, y1 = self.box_start_screen
            x2, y2 = self.box_curr_screen
            rect = pygame.Rect(min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1))
            pygame.draw.rect(self.screen, COLOR_SELECT_RING, rect, 1)

    def _draw_signal_chevron(self, cx: int, cy: int, sz: int, direction: str):
        d = direction.upper()
        if d in ("E", "NE", "SE"):
            pts = [(cx - sz // 2, cy - sz), (cx + sz, cy), (cx - sz // 2, cy + sz)]
        elif d in ("W", "NW", "SW"):
            pts = [(cx + sz // 2, cy - sz), (cx - sz, cy), (cx + sz // 2, cy + sz)]
        elif d == "N":
            pts = [(cx - sz, cy + sz // 2), (cx, cy - sz), (cx + sz, cy + sz // 2)]
        else:
            pts = [(cx - sz, cy - sz // 2), (cx, cy + sz), (cx + sz, cy - sz // 2)]
        pygame.draw.lines(self.screen, (15, 18, 22), False, pts, 2)

    def _draw_signal_circle_direction(self, cx: int, cy: int, r: int, direction: str, lamp_color: Tuple[int, int, int]):
        ux, uy = SIGNAL_DIR_OFFSETS.get((direction or "E").upper(), (1.0, 0.0))
        ext = r + 3
        ex = int(cx + ux * ext)
        ey = int(cy + uy * ext)
        ptr_col = COLOR_SIGNAL_MAST if lamp_color == LAMP_COLORS["BLACK"] else lamp_color
        pygame.draw.line(self.screen, ptr_col, (cx, cy), (ex, ey), 2)

    def _draw_element_attribute_dots(self, el: dict, sx: int, sy: int, top_y: Optional[int] = None):
        """
        Draws visual attribute indicators above layout elements when show_element_attributes is True:
        - Slot 0: Green dot if element has WIU ID defined
        - Slot 1: Orange dot if element has CTC ID
        - Slot 2: Purple dot if element has CTC Rules
        - Slot 3: Cyan dot if element has GPS
        - Slot 4: Red dot if element has occupancy information
        Missing items leave their dot position blank.
        """
        if not getattr(self, "show_element_attributes", False):
            return

        etype = el.get("elem_type")
        if etype in SYSTEM_LIST_TYPES or etype == "label" or etype in ("ptc_datetime", "date_time", "datetime"):
            return

        # 1. Green Dot if element has WIU ID defined
        wiu = el.get("wiu_id")
        if wiu is None and etype == "base":
            wiu = el.get("radio_id")
        has_wiu = wiu is not None and str(wiu).strip() not in ("", "None")

        # 2. Orange Dot if element has CTC ID
        ctc_id = el.get("ctc_id")
        has_ctc_id = bool(ctc_id and str(ctc_id).strip() and str(ctc_id).strip() != "None")

        # 3. Purple Dot if element has CTC Rules
        ctc_rules = el.get("ctc_rules")
        has_ctc_rules = bool(ctc_rules and str(ctc_rules).strip() and str(ctc_rules).strip() != "None")

        # 4. Cyan Dot if element has GPS
        gps = el.get("gps")
        has_gps = bool(
            gps and isinstance(gps, (list, tuple)) and len(gps) >= 2
            and gps[0] is not None and gps[1] is not None
            and str(gps[0]).strip() not in ("", "None") and str(gps[1]).strip() not in ("", "None")
        )

        # 5. Red Dot if element has occupancy information
        occ_off = el.get("occ_bit_offset")
        has_occ = bool(
            str(el.get("has_occ_bit", "")).lower() in ("true", "1")
            or (occ_off is not None and str(occ_off).strip() not in ("", "None"))
            or el.get("occ_bit") is not None
            or el.get("occupancy_bit") is not None
        )

        if not (has_wiu or has_ctc_id or has_ctc_rules or has_gps or has_occ):
            return

        dot_r = max(2, min(4, int(2.5 * self.zoom + 0.5)))
        dot_step = max(5, int(dot_r * 2.5))

        if top_y is not None:
            dot_y = top_y - max(4, int(5 * self.zoom))
        else:
            dot_y = sy - max(9, int(12 * self.zoom))

        if hasattr(self, "_last_drawn_attr_dots") and isinstance(self._last_drawn_attr_dots, dict):
            self._last_drawn_attr_dots[el.get("id", "")] = {
                "wiu": has_wiu,
                "ctc_id": has_ctc_id,
                "ctc_rules": has_ctc_rules,
                "gps": has_gps,
                "occ": has_occ,
                "dots": [has_wiu, has_ctc_id, has_ctc_rules, has_gps, has_occ],
                "y": dot_y,
            }

        slots = (
            (has_wiu, (40, 220, 80)),        # 0: Green - WIU ID
            (has_ctc_id, (255, 145, 0)),      # 1: Orange - CTC ID
            (has_ctc_rules, (185, 80, 245)),  # 2: Purple - CTC Rules
            (has_gps, (0, 230, 255)),         # 3: Cyan - GPS
            (has_occ, (245, 50, 50)),         # 4: Red - Occupancy
        )

        for i, (present, col) in enumerate(slots):
            if present:
                xi = sx + (i - 2) * dot_step
                pygame.draw.circle(self.screen, (15, 18, 24), (xi, dot_y), dot_r + 1)
                pygame.draw.circle(self.screen, col, (xi, dot_y), dot_r)

    def draw_hud(self):
        self.hud_buttons.clear()

        group1 = [
            ("toggle_sim_select", "Sim/Crank" if self.active_tool == "sim_crank" else "Select"),
            ("crank", "Crank(K)"),
            ("verify", "Verify(V)"),
        ]
        if self.active_tool == "sim_crank":
            group1.append(("all_signals_stop", "All Stop(S)"))

        button_groups = [
            # Group 1: Mode & Verification
            group1,
            # Group 2: Layout Infrastructure
            [
                ("open_big_map", "+Map(B)"),
                ("set_map_radius", f"MapRad:{int(self.map_view_radius_miles) if self.map_view_radius_miles.is_integer() else self.map_view_radius_miles:g}mi"),
                ("tool_track", "+Track(1)"),
                ("tool_turnout", "+Turnout(2)"),
                ("tool_signal", "+Signal(3)"),
                ("tool_crossing", "+Xing(4)"),
                ("tool_base", "+Base(5)"),
                ("tool_station", "+Stn(6)"),
                ("tool_bridge", "+Brg(7)"),
                ("tool_diamond", "+Dmd(8)"),
                ("tool_label", "+Lbl(9)"),
                ("tool_track_jump", "+Break(0)"),
            ],
            # Group 3: Telemetry Panels
            [
                ("tool_packet_scroller", "+PktList"),
                ("tool_address_table", "+WIUList"),
                ("tool_train_scroller", "+TrnBoard"),
                ("tool_chat", "+Chat"),
                ("tool_emp_panel", "+EMP"),
                ("tool_special_locos_panel", "+SpecLocos"),
                ("tool_ptc_datetime", "+PTC-Clock"),
            ],
            # Group 4: Edit & Clipboard
            [
                ("undo", "Undo"),
                ("redo", "Redo"),
                ("copy", "Copy"),
                ("paste", "Paste"),
                ("split", "Split(P)"),
                ("rotate", "Rot(R)"),
                ("delete", "Del"),
            ],
            # Group 5: File Operations & Playback
            [
                ("new", "New"),
                ("load", "Load"),
                ("import_itcvl", "Import ITCVL"),
                ("import_atcs", "Import from ATCS"),
                ("merge", "Merge(M)"),
                ("save", "Save*" if self.dirty else "Save"),
                ("save_as", "SaveAs"),
                ("save_frag", "SaveFrag"),
                ("load_frag", "LoadFrag"),
                ("banc_layouts", "CloudLayouts"),
                ("banc_upload", "CloudUpload"),
                ("load_log", f"PlayLog({self.playback_idx}/{len(self.playback_packets)})" if self.playback_packets else "LoadLog"),
            ],
            # Group 6: View & Logic Toggles
            [
                ("toggle_labels", "Lbls(On)" if self.show_labels else "Lbls(Off)"),
                ("toggle_elem_attrs", "Attrs(On)" if self.show_element_attributes else "Attrs(Off)"),
                ("toggle_inferred", "InfTrns(On)" if self.show_inferred_trains else "InfTrns(Off)"),
                ("toggle_infer_logic", "InferLogic(On)" if self.enable_inference_logic else "InferLogic(Off)"),
                ("toggle_raw_log", "● REC LOG" if (getattr(self.engine, "raw_packet_logging", False) and (int(time.time() * 2) % 2 == 0)) else ("REC LOG" if getattr(self.engine, "raw_packet_logging", False) else "LogOff")),
            ],
        ]

        margin_x = 6
        pad_top = 5
        pad_bottom = 5
        btn_h = 24
        btn_gap = 3
        group_gap = 12
        row_gap = 4
        max_w = self.width - margin_x

        positioned_buttons = []
        separators = []
        row_idx = 0
        x_cursor = margin_x

        for group in button_groups:
            g_items = []
            for bkey, label in group:
                tw, th = self.font_sm_bold.size(label)
                bw = tw + 4

                if bkey == "toggle_sim_select":
                    if self.active_tool == "sim_crank":
                        bg = (215, 125, 25)
                    elif self.active_tool == "select":
                        bg = (45, 95, 140)
                    else:
                        bg = (36, 46, 62)
                elif bkey == f"tool_{self.active_tool}":
                    bg = (215, 125, 25)
                elif bkey == "verify":
                    bg = (215, 125, 25) if self.show_verification_panel else (35, 110, 85)
                elif bkey == "crank":
                    bg = (35, 110, 85)
                elif bkey == "all_signals_stop":
                    bg = (195, 45, 45)
                elif bkey == "save" and self.dirty:
                    bg = (195, 85, 35)
                elif bkey == "split":
                    bg = (175, 95, 30)
                elif bkey == "open_big_map":
                    bg = (38, 90, 68)
                elif bkey == "set_map_radius":
                    bg = (42, 70, 105)
                elif bkey in ("save", "save_as", "load", "merge"):
                    bg = (48, 72, 120)
                elif bkey in ("import_itcvl", "import_atcs"):
                    bg = (52, 95, 130)
                elif bkey == "new":
                    bg = (38, 95, 110)
                elif bkey == "save_frag":
                    bg = (45, 95, 125)
                elif bkey == "load_frag":
                    bg = (35, 110, 115)
                elif bkey == "banc_layouts":
                    bg = (32, 115, 125)
                elif bkey == "banc_upload":
                    bg = (48, 85, 145)
                elif bkey == "load_log":
                    bg = (35, 125, 75) if self.playback_active else ((45, 95, 140) if self.playback_packets else (55, 65, 85))
                elif bkey == "toggle_raw_log":
                    is_log_on = getattr(self.engine, "raw_packet_logging", False)
                    flash_log = (int(time.time() * 2) % 2) == 0
                    bg = (195, 35, 35) if (is_log_on and flash_log) else ((120, 25, 25) if is_log_on else (45, 52, 68))
                elif bkey in ("tool_packet_scroller", "tool_address_table", "tool_train_scroller", "tool_chat", "tool_emp_panel", "tool_special_locos_panel"):
                    bg = (70, 52, 115)
                elif bkey in ("toggle_labels", "toggle_elem_attrs", "toggle_inferred", "toggle_infer_logic"):
                    bg = (45, 105, 155) if (
                        (self.show_labels and bkey == "toggle_labels") or
                        (self.show_element_attributes and bkey == "toggle_elem_attrs") or
                        (self.show_inferred_trains and bkey == "toggle_inferred") or
                        (self.enable_inference_logic and bkey == "toggle_infer_logic")
                    ) else (45, 60, 85)
                else:
                    bg = (36, 46, 62)

                g_items.append((bkey, label, bw, tw, th, bg))

            group_w = sum(it[2] for it in g_items) + (len(g_items) - 1) * btn_gap

            if x_cursor > margin_x:
                if x_cursor + group_gap + group_w <= max_w:
                    y_pos = pad_top + row_idx * (btn_h + row_gap)
                    separators.append((x_cursor + group_gap // 2, y_pos))
                    x_cursor += group_gap
                else:
                    row_idx += 1
                    x_cursor = margin_x

            for bkey, label, bw, tw, th, bg in g_items:
                if x_cursor > margin_x and x_cursor + bw > max_w:
                    row_idx += 1
                    x_cursor = margin_x

                y_pos = pad_top + row_idx * (btn_h + row_gap)
                rect = pygame.Rect(x_cursor, y_pos, bw, btn_h)
                positioned_buttons.append((bkey, label, rect, tw, th, bg))
                x_cursor += bw + btn_gap

        num_rows = row_idx + 1
        bar_h = pad_top + num_rows * btn_h + (num_rows - 1) * row_gap + pad_bottom
        self.hud_bar_height = bar_h

        hud_k = ("hud", self.width, bar_h)
        hud = self._hud_bar_cache.get(hud_k)
        if hud is None:
            if len(self._hud_bar_cache) > 16:
                self._hud_bar_cache.clear()
            hud = pygame.Surface((self.width, bar_h), pygame.SRCALPHA)
            hud.fill((18, 22, 32, 244))
            pygame.draw.line(hud, COLOR_HUD_BORDER, (0, bar_h - 1), (self.width, bar_h - 1), 2)
            self._hud_bar_cache[hud_k] = hud
        self.screen.blit(hud, (0, 0))

        for sep_x, sep_y in separators:
            pygame.draw.line(self.screen, (55, 68, 90), (sep_x, sep_y + 3), (sep_x, sep_y + btn_h - 3), 1)

        for bkey, label, rect, tw, th, bg in positioned_buttons:
            self.hud_buttons[bkey] = rect
            pygame.draw.rect(self.screen, bg, rect, border_radius=2)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, rect, 1, border_radius=2)
            ts = self.font_sm_bold.render(label, True, (255, 255, 255))
            self.screen.blit(ts, (rect.x + 2, rect.y + (btn_h - th) // 2))

        self.verification_panel_rect = pygame.Rect(0, 0, 0, 0)
        self.verification_issue_rects = []
        self.hovered_verification_issue = None
        if self.show_verification_panel:
            hdr_txt = (
                f"AUTOMATIC LAYOUT VERIFICATION REPORT ({CREATOR_VERSION}) — "
                f"{'0 ERRORS (ALL REACHABLE & SIGNALED)' if not self.verification_issues else f'{len(self.verification_issues)} ISSUE(S) FOUND'} "
                f"[Hover=Point, Click=Center & Highlight, Esc=Close]"
            )
            ok_msg = "Every Track & Turnout has a controlling Signal, no duplicate controllers exist, and 100% of tracks are reachable."
            max_msg_w = self.font_md.size(hdr_txt)[0] + 32
            if not self.verification_issues:
                max_msg_w = max(max_msg_w, self.font_sm.size(ok_msg)[0] + 32)
            else:
                for sev, msg in self.verification_issues[:18]:
                    max_msg_w = max(max_msg_w, self.font_sm.size(f"[{sev}] {msg}")[0] + 32)

            vw = min(self.width - 24, max(620, max_msg_w))
            vy = self.hud_bar_height + 10
            vh = min(self.height - vy - 20, 75 + max(1, min(18, len(self.verification_issues))) * 22)
            vx = max(12, (self.width - vw) // 2)
            self.verification_panel_rect = pygame.Rect(vx, vy, vw, vh)

            vsurf = pygame.Surface((vw, vh), pygame.SRCALPHA)
            vsurf.fill((16, 22, 32, 248))
            border_c = COLOR_OK_GREEN if not self.verification_issues else COLOR_ERROR_RED
            pygame.draw.rect(vsurf, border_c, (0, 0, vw, vh), 2, border_radius=6)
            self.screen.blit(vsurf, (vx, vy))

            self.screen.blit(self.font_md.render(hdr_txt, True, border_c), (vx + 14, vy + 10))
            if not self.verification_issues:
                self.screen.blit(self.font_sm.render(ok_msg, True, COLOR_OK_GREEN), (vx + 14, vy + 40))
            else:
                mx_hov, my_hov = pygame.mouse.get_pos()
                vp_can_hover = (self._get_topmost_ui_layer_at(mx_hov, my_hov) == "verification_panel")
                for idx, (sev, msg) in enumerate(self.verification_issues[:18]):
                    ry = vy + 36 + idx * 22
                    if ry + 18 > vy + vh - 6:
                        break
                    row_r = pygame.Rect(vx + 8, ry, vw - 16, 20)
                    rel_eids = self._extract_verification_issue_elements(msg)
                    self.verification_issue_rects.append((row_r, sev, msg, rel_eids))
                    is_hov = vp_can_hover and row_r.collidepoint(mx_hov, my_hov)
                    c = COLOR_ERROR_RED if sev == "ERROR" else COLOR_EDIT_ACCENT
                    if is_hov:
                        hov_bg = (58, 26, 32) if sev == "ERROR" else (52, 42, 20)
                        pygame.draw.rect(self.screen, hov_bg, row_r, border_radius=4)
                        pygame.draw.rect(self.screen, c, row_r, 1, border_radius=4)
                        self.hovered_verification_issue = (row_r, sev, msg, rel_eids)
                    self.screen.blit(self.font_sm.render(f"[{sev}] {msg}", True, (255, 235, 235) if (is_hov and sev == "ERROR") else c), (vx + 14, ry + 2))

        if self.confirm_exit_modal:
            mw, mh = 540, 150
            mx_pos = (self.width - mw) // 2
            my_pos = (self.height - mh) // 2
            msurf = pygame.Surface((mw, mh), pygame.SRCALPHA)
            msurf.fill((22, 28, 42, 250))
            pygame.draw.rect(msurf, COLOR_EDIT_ACCENT, (0, 0, mw, mh), 2, border_radius=8)
            self.screen.blit(msurf, (mx_pos, my_pos))

            t1 = self.font_lg.render("UNSAVED CHANGES DETECTED", True, COLOR_EDIT_ACCENT)
            disp_layout = os.path.basename(self.layout_filepath) if self.layout_filepath else "[Untitled]"
            t2 = self.font_sm.render(f"Layout '{disp_layout}' has unsaved changes.", True, COLOR_TEXT)
            self.screen.blit(t1, (mx_pos + (mw - t1.get_width()) // 2, my_pos + 18))
            self.screen.blit(t2, (mx_pos + (mw - t2.get_width()) // 2, my_pos + 52))

            self.exit_modal_buttons.clear()
            ebtns = [
                ("save_exit", "Save & Exit (S)", mx_pos + 30, 150, (35, 130, 65)),
                ("discard_exit", "Discard & Exit (D)", mx_pos + 195, 165, (165, 50, 50)),
                ("cancel_exit", "Cancel (Esc)", mx_pos + 375, 135, (60, 75, 95)),
            ]
            for bkey, btxt, bx, bw, bcol in ebtns:
                r = pygame.Rect(bx, my_pos + 94, bw, 34)
                self.exit_modal_buttons[bkey] = r
                pygame.draw.rect(self.screen, bcol, r, border_radius=5)
                pygame.draw.rect(self.screen, COLOR_HUD_BORDER, r, 1, border_radius=5)
                ts = self.font_sm_bold.render(btxt, True, (255, 255, 255))
                self.screen.blit(ts, (bx + (bw - ts.get_width()) // 2, my_pos + 104))

        if self.confirm_new_modal:
            mw, mh = 560, 150
            mx_pos = (self.width - mw) // 2
            my_pos = (self.height - mh) // 2
            msurf = pygame.Surface((mw, mh), pygame.SRCALPHA)
            msurf.fill((22, 28, 42, 250))
            pygame.draw.rect(msurf, COLOR_EDIT_ACCENT, (0, 0, mw, mh), 2, border_radius=8)
            self.screen.blit(msurf, (mx_pos, my_pos))

            t1 = self.font_lg.render("UNSAVED CHANGES DETECTED", True, COLOR_EDIT_ACCENT)
            disp_layout = os.path.basename(self.layout_filepath) if self.layout_filepath else "[Untitled]"
            t2 = self.font_sm.render(f"Save pending changes in '{disp_layout}' before creating a new layout?", True, COLOR_TEXT)
            self.screen.blit(t1, (mx_pos + (mw - t1.get_width()) // 2, my_pos + 18))
            self.screen.blit(t2, (mx_pos + (mw - t2.get_width()) // 2, my_pos + 52))

            self.new_modal_buttons.clear()
            nbtns = [
                ("save_new", "Save Changes (S)", mx_pos + 30, 160, (35, 130, 65)),
                ("discard_new", "Discard & New (D)", mx_pos + 205, 175, (165, 50, 50)),
                ("cancel_new", "Cancel (Esc)", mx_pos + 395, 135, (60, 75, 95)),
            ]
            for bkey, btxt, bx, bw, bcol in nbtns:
                r = pygame.Rect(bx, my_pos + 94, bw, 34)
                self.new_modal_buttons[bkey] = r
                pygame.draw.rect(self.screen, bcol, r, border_radius=5)
                pygame.draw.rect(self.screen, COLOR_HUD_BORDER, r, 1, border_radius=5)
                ts = self.font_sm_bold.render(btxt, True, (255, 255, 255))
                self.screen.blit(ts, (bx + (bw - ts.get_width()) // 2, my_pos + 104))

        if self.confirm_load_modal:
            mw, mh = 560, 150
            mx_pos = (self.width - mw) // 2
            my_pos = (self.height - mh) // 2
            msurf = pygame.Surface((mw, mh), pygame.SRCALPHA)
            msurf.fill((22, 28, 42, 250))
            pygame.draw.rect(msurf, COLOR_EDIT_ACCENT, (0, 0, mw, mh), 2, border_radius=8)
            self.screen.blit(msurf, (mx_pos, my_pos))

            t1 = self.font_lg.render("UNSAVED CHANGES DETECTED", True, COLOR_EDIT_ACCENT)
            disp_layout = os.path.basename(self.layout_filepath) if self.layout_filepath else "[Untitled]"
            t2 = self.font_sm.render(f"Save pending changes in '{disp_layout}' before loading layout?", True, COLOR_TEXT)
            self.screen.blit(t1, (mx_pos + (mw - t1.get_width()) // 2, my_pos + 18))
            self.screen.blit(t2, (mx_pos + (mw - t2.get_width()) // 2, my_pos + 52))

            self.load_modal_buttons.clear()
            lbtns = [
                ("save_load", "Save Changes (S)", mx_pos + 30, 160, (35, 130, 65)),
                ("discard_load", "Discard (D)", mx_pos + 205, 150, (165, 50, 50)),
                ("cancel_load", "Cancel (Esc)", mx_pos + 370, 135, (60, 75, 95)),
            ]
            for bkey, btxt, bx, bw, bcol in lbtns:
                r = pygame.Rect(bx, my_pos + 94, bw, 34)
                self.load_modal_buttons[bkey] = r
                pygame.draw.rect(self.screen, bcol, r, border_radius=5)
                pygame.draw.rect(self.screen, COLOR_HUD_BORDER, r, 1, border_radius=5)
                ts = self.font_sm_bold.render(btxt, True, (255, 255, 255))
                self.screen.blit(ts, (bx + (bw - ts.get_width()) // 2, my_pos + 104))

        if getattr(self, "confirm_discovery_modal", False) and isinstance(getattr(self, "pending_discovery_offer", None), dict):
            offer = self.pending_discovery_offer
            changes = list(offer.get("changes") or [])
            # Group preview lines by element so multi-field updates read compactly (ground-truth items first!)
            grouped_lines: List[Tuple[str, bool]] = []
            by_elem: Dict[str, List[str]] = {}
            gt_elems: set = set()
            for ch in changes:
                by_elem.setdefault(ch["elem_id"], []).append(f"{ch['field']}={ch['new_val']}")
                if ch.get("ground_truth"):
                    gt_elems.add(ch["elem_id"])
            for eid_g in sorted(by_elem.keys(), key=lambda k: (0 if k in gt_elems else 1, k)):
                tag = "[CONFIRMED] " if eid_g in gt_elems else ""
                grouped_lines.append((f"  {tag}{eid_g}: " + ", ".join(by_elem[eid_g]), eid_g in gt_elems))
            max_preview = 6
            shown_lines = grouped_lines[:max_preview]
            extra_cnt = max(0, len(grouped_lines) - max_preview)

            mw = 640
            mh = 165 + len(shown_lines) * 18 + (18 if extra_cnt > 0 else 0)
            mx_pos = (self.width - mw) // 2
            my_pos = (self.height - mh) // 2
            msurf = pygame.Surface((mw, mh), pygame.SRCALPHA)
            msurf.fill((18, 25, 38, 252))
            pygame.draw.rect(msurf, (70, 220, 255), (0, 0, mw, mh), 2, border_radius=8)
            self.screen.blit(msurf, (mx_pos, my_pos))

            t1 = self.font_lg.render("WIU / CTC DISCOVERY FILE FOUND", True, (90, 235, 255))
            disc_fn = str(offer.get("filename") or "wiu_discovery.json")
            exp_at = str(offer.get("exported_at") or "")
            sub1 = f"Found '{disc_fn}'" + (f" (exported {exp_at})" if exp_at else "")
            w_cnt = int(offer.get("wiu_count") or 0)
            c_cnt = int(offer.get("ctc_count") or 0)
            gt_cnt = len(gt_elems)
            gt_tag = f" ({gt_cnt} confirmed ground-truth)" if gt_cnt > 0 else ""
            sub2 = (
                f"Contains {w_cnt} WIU(s), {c_cnt} CTC(s) | {len(changes)} update(s){gt_tag} ready:"
                if changes
                else f"Contains {w_cnt} WIU(s), {c_cnt} CTC(s) — merge into suggestion cache for this layout?"
            )
            self.screen.blit(t1, (mx_pos + (mw - t1.get_width()) // 2, my_pos + 14))
            self.screen.blit(self.font_sm_bold.render(sub1[:82], True, COLOR_TEXT), (mx_pos + 20, my_pos + 46))
            self.screen.blit(self.font_sm.render(sub2[:86], True, (175, 215, 240)), (mx_pos + 20, my_pos + 66))

            cur_y = my_pos + 88
            for ln, is_gt in shown_lines:
                l_col = (255, 225, 95) if is_gt else (165, 245, 200)
                self.screen.blit((self.font_sm_bold if is_gt else self.font_sm).render(ln[:84], True, l_col), (mx_pos + 20, cur_y))
                cur_y += 18
            if extra_cnt > 0:
                self.screen.blit(self.font_sm.render(f"  ... and {extra_cnt} more element(s)", True, COLOR_TEXT_DIM), (mx_pos + 20, cur_y))

            btn_y = my_pos + mh - 50
            self.discovery_modal_buttons.clear()
            dbtns = [
                ("incorporate", "Incorporate into Layout (Y / Enter)", mx_pos + 70, 290, (35, 135, 72)),
                ("skip", "Skip (N / Esc)", mx_pos + 385, 165, (65, 78, 98)),
            ]
            for bkey, btxt, bx, bw, bcol in dbtns:
                r = pygame.Rect(bx, btn_y, bw, 34)
                self.discovery_modal_buttons[bkey] = r
                pygame.draw.rect(self.screen, bcol, r, border_radius=5)
                pygame.draw.rect(self.screen, COLOR_HUD_BORDER, r, 1, border_radius=5)
                ts = self.font_sm_bold.render(btxt, True, (255, 255, 255))
                self.screen.blit(ts, (bx + (bw - ts.get_width()) // 2, btn_y + 10))

        footer_h = 34

        # Sync autocompletion suggestions if mode changed
        if self.file_prompt_mode and getattr(self, "_last_suggest_mode", None) != self.file_prompt_mode:
            self._last_suggest_mode = self.file_prompt_mode
            self._update_file_prompt_suggestions()
        elif not self.file_prompt_mode:
            self._last_suggest_mode = None

        # Draw suggested completion list popup if file prompt has suggestions
        if self.file_prompt_mode and getattr(self, "file_prompt_suggestions", None):
            suggestions = self.file_prompt_suggestions
            row_h = 24
            hdr_h = 22
            pop_h = hdr_h + len(suggestions) * row_h + 8

            max_txt_w = max(self.font_sm.size(c)[0] for c in suggestions) if suggestions else 200
            pop_w = max(440, min(self.width - 28, max_txt_w + 90))
            pop_x = 14
            pop_y = (self.height - footer_h) - pop_h - 4

            pop_surf = pygame.Surface((pop_w, pop_h), pygame.SRCALPHA)
            pop_surf.fill((18, 24, 38, 248))
            pygame.draw.rect(pop_surf, COLOR_EDIT_ACCENT, (0, 0, pop_w, pop_h), 1, border_radius=6)
            self.screen.blit(pop_surf, (pop_x, pop_y))

            hdr_lbl = self.font_sm.render("SUGGESTIONS  (Tab = Complete,  \u2191\u2193 = Select,  Click = Choose,  Dbl-Click / Enter = Apply)", True, (130, 175, 220))
            self.screen.blit(hdr_lbl, (pop_x + 10, pop_y + 4))
            pygame.draw.line(self.screen, (40, 65, 95), (pop_x + 6, pop_y + hdr_h), (pop_x + pop_w - 6, pop_y + hdr_h), 1)

            mx_pos, my_pos = pygame.mouse.get_pos()
            self.file_prompt_suggestion_rects.clear()

            for idx, cand in enumerate(suggestions):
                ry = pop_y + hdr_h + 4 + idx * row_h
                r = pygame.Rect(pop_x + 4, ry, pop_w - 8, row_h - 2)
                self.file_prompt_suggestion_rects.append((r, cand))

                is_sel = (idx == self.file_prompt_selected_idx)
                is_hov = r.collidepoint(mx_pos, my_pos)

                if is_sel:
                    pygame.draw.rect(self.screen, (35, 80, 135), r, border_radius=4)
                    pygame.draw.rect(self.screen, COLOR_EDIT_ACCENT, r, 1, border_radius=4)
                elif is_hov:
                    pygame.draw.rect(self.screen, (28, 48, 75), r, border_radius=4)

                is_dir = cand.endswith("/") or cand.endswith("\\")
                prefix_tag = "DIR " if is_dir else "FILE"
                tag_color = (230, 180, 60) if is_dir else (100, 180, 240)
                tag_surf = self.font_sm_bold.render(f"[{prefix_tag}]", True, tag_color)
                self.screen.blit(tag_surf, (r.x + 8, r.y + 3))

                txt_color = (255, 255, 255) if is_sel else ((220, 235, 255) if is_hov else COLOR_TEXT)
                item_surf = self.font_sm.render(cand, True, txt_color)
                self.screen.blit(item_surf, (r.x + 60, r.y + 3))

        foot_k = ("foot", self.width, footer_h)
        foot = self._hud_bar_cache.get(foot_k)
        if foot is None:
            if len(self._hud_bar_cache) > 16:
                self._hud_bar_cache.clear()
            foot = pygame.Surface((self.width, footer_h), pygame.SRCALPHA)
            foot.fill((18, 22, 32, 240))
            pygame.draw.line(foot, COLOR_HUD_BORDER, (0, 0), (self.width, 0), 1)
            self._hud_bar_cache[foot_k] = foot
        self.screen.blit(foot, (0, self.height - footer_h))

        if self.file_prompt_mode:
            if self.file_prompt_mode == "set_map_radius":
                self.file_prompt_browse_rect = pygame.Rect(0, 0, 0, 0)
                fp_r = pygame.Rect(14, self.height - footer_h + 2, max(80, self.width - 28), footer_h - 4)
                self.file_prompt_input_rect = fp_r
                self._get_text_editor().draw_text_in_box(
                    self.screen, fp_r, self.font_md, self.file_prompt_buffer, "file_prompt",
                    is_active=True, text_color=COLOR_EDIT_ACCENT, pad_x=2, text_y=self.height - 25,
                    prefix="ENTER 1X LAYOUT VIEW RADIUS (MILES) > ", prefix_color=COLOR_EDIT_ACCENT,
                )
            else:
                btn_w = 104
                btn_h = 24
                btn_x = max(14, self.width - btn_w - 14)
                btn_y = self.height - footer_h + (footer_h - btn_h) // 2
                browse_rect = pygame.Rect(btn_x, btn_y, btn_w, btn_h)
                self.file_prompt_browse_rect = browse_rect
                mx_p, my_p = pygame.mouse.get_pos()
                hov = browse_rect.collidepoint(mx_p, my_p)
                pygame.draw.rect(self.screen, (48, 108, 168) if hov else (34, 76, 122), browse_rect, border_radius=4)
                pygame.draw.rect(self.screen, COLOR_EDIT_ACCENT if hov else (95, 155, 215), browse_rect, 1, border_radius=4)
                br_lbl = self.font_sm_bold.render("Browse...", True, (245, 250, 255))
                self.screen.blit(br_lbl, (browse_rect.centerx - br_lbl.get_width() // 2, browse_rect.centery - br_lbl.get_height() // 2))

                if self.file_prompt_mode == "save_frag":
                    fp_prefix = "SAVE FRAGMENT NAME > "
                elif self.file_prompt_mode == "import_atcs":
                    fp_prefix = "IMPORT ATCS (.lay) FILEPATH > "
                else:
                    fp_prefix = f"{self.file_prompt_mode.upper()} FILEPATH > "

                clip_w = max(40, btn_x - 24)
                fp_r = pygame.Rect(14, self.height - footer_h + 2, clip_w, footer_h - 4)
                self.file_prompt_input_rect = fp_r
                self._get_text_editor().draw_text_in_box(
                    self.screen, fp_r, self.font_md, self.file_prompt_buffer, "file_prompt",
                    is_active=True, text_color=COLOR_EDIT_ACCENT, pad_x=2, text_y=self.height - 25,
                    prefix=fp_prefix, prefix_color=COLOR_EDIT_ACCENT,
                    clip_rect=pygame.Rect(14, self.height - footer_h, clip_w, footer_h),
                )
        else:
            self.file_prompt_browse_rect = pygame.Rect(0, 0, 0, 0)
            self.file_prompt_input_rect = pygame.Rect(0, 0, 0, 0)
            mx, my = pygame.mouse.get_pos()
            mlx, mly = self.screen_to_logical(mx, my)
            dirty_tag = " [UNSAVED]" if self.dirty else ""
            disp_layout = os.path.basename(self.layout_filepath) if self.layout_filepath else "[Untitled]"
            info = (
                f"[{CREATOR_VERSION}] {disp_layout}{dirty_tag} | Pos:({int(round(mlx))},{int(round(mly))}) | "
                f"Undo:{len(self.undo_stack)} Redo:{len(self.redo_stack)} | 1xRad:{self.map_view_radius_miles:g}mi | "
                f"LastGPS:({self.last_selected_gps[0]:.4f},{self.last_selected_gps[1]:.4f} R={self.default_radius:.0f}mi) | {self.status_toast}"
            )
            self.screen.blit(self.font_sm.render(info, True, COLOR_TEXT), (14, self.height - 23))

    def _format_element_tooltip(self, el) -> str:
        if el is None:
            return ""
        eid = getattr(el, "id", "")
        etype = getattr(el, "elem_type", "")
        lbl = getattr(el, "label", "")
        wiu_id = getattr(el, "wiu_id", None)
        radio_id = getattr(el, "radio_id", None)
        node_id = getattr(el, "node_id", None)
        channel = getattr(el, "channel", None)

        parts = []
        if eid:
            parts.append(f"ID: {eid}")
        elif etype:
            parts.append(f"Type: {etype}")

        if lbl and str(lbl).strip() and str(lbl).strip() != str(eid).strip():
            parts.append(f"'{lbl.strip()}'")

        if wiu_id is not None and str(wiu_id).strip() != "" and str(wiu_id) != "None":
            parts.append(f"WIU: {wiu_id}")

        if radio_id is not None and str(radio_id).strip() != "" and str(radio_id) != "None":
            parts.append(f"Radio: {radio_id}")
        elif etype == "base" and channel is not None:
            parts.append(f"Radio Ch: {channel}")

        if node_id is not None and str(node_id).strip() != "" and str(node_id) != "None":
            parts.append(f"NodeID: {node_id}")

        ctc_id = getattr(el, "ctc_id", None) or (el.get("ctc_id") if isinstance(el, dict) else None)
        if ctc_id and str(ctc_id).strip() and str(ctc_id).strip() != "None":
            parts.append(f"CTC: {str(ctc_id).strip()}")

        ctc_rules = getattr(el, "ctc_rules", None) or (el.get("ctc_rules") if isinstance(el, dict) else None)
        if ctc_rules and str(ctc_rules).strip() and str(ctc_rules).strip() != "None":
            parts.append(f"Rules: {str(ctc_rules).strip()}")

        gps_val = getattr(el, "gps", None) or (el.get("gps") if isinstance(el, dict) else None)
        if gps_val and isinstance(gps_val, (list, tuple)) and len(gps_val) >= 2 and gps_val[0] is not None and gps_val[1] is not None:
            try:
                parts.append(f"GPS: ({float(gps_val[0]):.4f}, {float(gps_val[1]):.4f})")
            except (ValueError, TypeError):
                pass

        has_occ = getattr(el, "has_occ_bit", False) or (el.get("has_occ_bit") if isinstance(el, dict) else False)
        occ_off = getattr(el, "occ_bit_offset", None) or (el.get("occ_bit_offset") if isinstance(el, dict) else None)
        if has_occ or (occ_off is not None and str(occ_off).strip() not in ("", "None")):
            parts.append(f"OccBit: {occ_off if occ_off is not None else 'Yes'}")

        avg_rssi = getattr(el, "avg_rssi", getattr(el, "rssi_avg", None))
        if avg_rssi is None and isinstance(el, dict):
            avg_rssi = el.get("avg_rssi", el.get("rssi_avg"))
        last_rssi = getattr(el, "_last_rssi", getattr(el, "last_rssi", None))
        if last_rssi is None and isinstance(el, dict):
            last_rssi = el.get("last_rssi")
        if avg_rssi is not None:
            try:
                parts.append(f"RSSI Avg: {float(avg_rssi):.1f} dBm")
            except (ValueError, TypeError):
                parts.append(f"RSSI Avg: {avg_rssi} dBm")
        elif last_rssi is not None:
            try:
                parts.append(f"RSSI: {float(last_rssi):.1f} dBm")
            except (ValueError, TypeError):
                parts.append(f"RSSI: {last_rssi} dBm")

        return " | ".join(parts)

    def _draw_related_elements_hover(self):
        if not (pygame.key.get_mods() & pygame.KMOD_SHIFT):
            return
        if (self.frag_picker_modal or self.gps_picker_modal or self.inplace_editor or 
            self.confirm_exit_modal or self.confirm_new_modal or self.confirm_load_modal or
            getattr(self, "confirm_discovery_modal", False) or
            self.file_prompt_mode or getattr(self, "banc_coverage_modal", None)
            or getattr(self, "special_loco_modal", None)):
            return
        if (getattr(self, 'box_selecting', False) or 
            getattr(self, 'dragging_selection', False) or 
            (getattr(self, 'dragging_track_end', None) is not None) or
            getattr(self, 'is_panning', False)):
            return

        mx, my = pygame.mouse.get_pos()
        if self._get_topmost_ui_layer_at(mx, my) is not None:
            return
        hud_h = getattr(self, "hud_bar_height", 50)
        footer_h = 34
        if my < hud_h or my > self.height - footer_h:
            return

        hov_id = self.pick_element_at_screen(mx, my)
        if not hov_id or hov_id not in self.engine.elements:
            return

        el = self.engine.elements[hov_id]
        etype = getattr(el, "elem_type", "")
        if etype not in ("track", "signal", "turnout"):
            return

        # Collect related elements: (target_id, relation_label, rgb_color)
        raw_related: List[Tuple[str, str, Tuple[int, int, int]]] = []

        if etype == "track":
            # 1. Neighbors (Green)
            nbrs = getattr(el, "neighbors", {}) or {}
            if isinstance(nbrs, dict):
                for d, nlist in nbrs.items():
                    lbl = f"Neighbor ({d})" if d else "Neighbor"
                    if isinstance(nlist, list):
                        for nid in nlist:
                            if nid and nid in self.engine.elements and nid != hov_id:
                                raw_related.append((nid, lbl, (50, 220, 120)))
                    elif isinstance(nlist, str) and nlist:
                        if nlist in self.engine.elements and nlist != hov_id:
                            raw_related.append((nlist, lbl, (50, 220, 120)))
            elif isinstance(nbrs, (list, tuple, set)):
                for nid in nbrs:
                    if nid and nid in self.engine.elements and nid != hov_id:
                        raw_related.append((nid, "Neighbor", (50, 220, 120)))

            # 2. Parallel Track (Gray)
            par_id = getattr(el, "parallel_track_id", None)
            if par_id and par_id in self.engine.elements and par_id != hov_id:
                raw_related.append((par_id, "Parallel Track", (170, 180, 195)))

        elif etype == "signal":
            # 1. Protected element (Green)
            prot_id = getattr(el, "protects_element", "")
            if prot_id and prot_id in self.engine.elements and prot_id != hov_id:
                raw_related.append((prot_id, "Protects", (50, 220, 120)))

            # 2. Rear element (Yellow)
            rear_id = getattr(el, "rear_element", "")
            if rear_id and rear_id in self.engine.elements and rear_id != hov_id:
                raw_related.append((rear_id, "Rear Track", (255, 215, 50)))

        elif etype == "turnout":
            # 1. Common leg (Cyan)
            com_id = getattr(el, "common_neighbor", "")
            if com_id and com_id in self.engine.elements and com_id != hov_id:
                raw_related.append((com_id, "Common Leg", (0, 225, 255)))

            # 2. Normal leg (Green)
            norm_id = getattr(el, "normal_neighbor", "")
            if norm_id and norm_id in self.engine.elements and norm_id != hov_id:
                raw_related.append((norm_id, "Normal Leg", (50, 220, 120)))

            # 3. Reverse leg (Orange)
            rev_id = getattr(el, "reverse_neighbor", "")
            if rev_id and rev_id in self.engine.elements and rev_id != hov_id:
                raw_related.append((rev_id, "Reverse Leg", (255, 140, 40)))

            # 4. Guarded by signals (Magenta)
            sigs = getattr(el, "guarded_by_signals", []) or []
            if isinstance(sigs, str):
                sigs = [s.strip() for s in sigs.split(",") if s.strip()]
            if isinstance(sigs, (list, tuple, set)):
                for sid in sigs:
                    if sid and sid in self.engine.elements and sid != hov_id:
                        raw_related.append((sid, "Guarding Signal", (220, 100, 255)))

        if not raw_related:
            return

        # Deduplicate and group by target_id
        targets_dict: Dict[str, Dict[str, Any]] = {}
        for tid, lbl, col in raw_related:
            if tid not in targets_dict:
                targets_dict[tid] = {"labels": [lbl], "color": col}
            else:
                if lbl not in targets_dict[tid]["labels"]:
                    targets_dict[tid]["labels"].append(lbl)

        # Source screen position
        src_sx, src_sy = self.logical_to_screen(float(el.x), float(el.y))

        overlay_surf = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
        now = time.time()
        pulse = (now * 2.5) % 1.0

        # Draw subtle anchor highlight on source hovered element
        if etype == "track":
            try:
                sp0, sp1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                ss0 = self.logical_to_screen(sp0[0], sp0[1])
                ss1 = self.logical_to_screen(sp1[0], sp1[1])
                bw_src = max(3, int(4 * self.zoom))
                pygame.draw.line(overlay_surf, (120, 190, 255, 60), ss0, ss1, bw_src + 6)
                pygame.draw.line(overlay_surf, (255, 255, 255, 180), ss0, ss1, bw_src)
            except Exception:
                pass
        pygame.draw.circle(overlay_surf, (255, 255, 255, 220), (src_sx, src_sy), 4)
        pygame.draw.circle(overlay_surf, (100, 180, 255, 150), (src_sx, src_sy), 8, 2)

        occupied_badge_rects: List[pygame.Rect] = []

        for tid, tdata in targets_dict.items():
            rel_el = self.engine.elements.get(tid)
            if not rel_el:
                continue

            theme_rgb = tdata["color"]
            combined_lbl = " / ".join(tdata["labels"])
            badge_text = f"{combined_lbl}: {tid}"

            tgt_sx, tgt_sy = self.logical_to_screen(float(rel_el.x), float(rel_el.y))
            rel_etype = getattr(rel_el, "elem_type", "")

            # Check if target is off-screen
            is_offscreen = (tgt_sx < 25 or tgt_sx > self.width - 25 or 
                            tgt_sy < hud_h + 20 or tgt_sy > self.height - footer_h - 20)

            if is_offscreen:
                csx = max(35, min(self.width - 35, tgt_sx))
                csy = max(hud_h + 25, min(self.height - footer_h - 25, tgt_sy))

                # Guide line to edge beacon
                pygame.draw.line(overlay_surf, (*theme_rgb, 60), (src_sx, src_sy), (csx, csy), 3)
                pygame.draw.line(overlay_surf, (255, 255, 255, 175), (src_sx, src_sy), (csx, csy), 1)

                # Edge pointing beacon
                angle = math.atan2(tgt_sy - csy, tgt_sx - csx)
                arr_len = 14
                tip_x = csx + math.cos(angle) * arr_len
                tip_y = csy + math.sin(angle) * arr_len
                p1_x = csx + math.cos(angle + 2.5) * (arr_len * 0.7)
                p1_y = csy + math.sin(angle + 2.5) * (arr_len * 0.7)
                p2_x = csx + math.cos(angle - 2.5) * (arr_len * 0.7)
                p2_y = csy + math.sin(angle - 2.5) * (arr_len * 0.7)
                pygame.draw.polygon(overlay_surf, (*theme_rgb, 240), [(tip_x, tip_y), (p1_x, p1_y), (p2_x, p2_y)])

                # Edge badge
                tag_surf = self.font_sm_bold.render(f"{badge_text} (OFF-SCREEN)", True, (240, 245, 255))
                tw, th = tag_surf.get_width() + 12, tag_surf.get_height() + 6
                tx = max(10, min(self.width - tw - 10, csx - tw // 2))
                ty = max(hud_h + 4, min(self.height - footer_h - th - 4, csy - th - 12))
                b_rect = pygame.Rect(tx, ty, tw, th)
                pygame.draw.rect(overlay_surf, (18, 24, 34, 230), b_rect, border_radius=4)
                pygame.draw.rect(overlay_surf, (*theme_rgb, 220), b_rect, 1, border_radius=4)
                overlay_surf.blit(tag_surf, (tx + 6, ty + 3))
                continue

            # Target is on-screen:
            # 1. Guide line from hovered element to target element
            pygame.draw.line(overlay_surf, (*theme_rgb, 60), (src_sx, src_sy), (tgt_sx, tgt_sy), 3)
            pygame.draw.line(overlay_surf, (255, 255, 255, 175), (src_sx, src_sy), (tgt_sx, tgt_sy), 1)

            # 2. If target is a track segment, highlight track bar
            if rel_etype == "track":
                try:
                    tp0, tp1 = LayoutTopologyAssistant.get_track_endpoints_logical(rel_el)
                    ts0 = self.logical_to_screen(tp0[0], tp0[1])
                    ts1 = self.logical_to_screen(tp1[0], tp1[1])
                    bar_w = max(4, int(5 * self.zoom))
                    pygame.draw.line(overlay_surf, (*theme_rgb, 70), ts0, ts1, bar_w + 10)
                    pygame.draw.line(overlay_surf, (*theme_rgb, 140), ts0, ts1, bar_w + 4)
                    pygame.draw.line(overlay_surf, (255, 255, 255, 210), ts0, ts1, bar_w)
                except Exception:
                    pass

            # 3. Pulsating radar reticle at (tgt_sx, tgt_sy)
            base_r = max(9, int(13 * self.zoom))
            ping_r = base_r + int(20 * pulse * self.zoom)
            ping_alpha = max(0, int(220 * (1.0 - pulse)))

            # Expanding ping ring
            pygame.draw.circle(overlay_surf, (*theme_rgb, ping_alpha), (tgt_sx, tgt_sy), ping_r, 2)
            # Inner glow
            pygame.draw.circle(overlay_surf, (*theme_rgb, 75), (tgt_sx, tgt_sy), base_r + 4)
            # Solid border ring
            pygame.draw.circle(overlay_surf, (*theme_rgb, 240), (tgt_sx, tgt_sy), base_r + 1, 2)
            # Center bright dot
            pygame.draw.circle(overlay_surf, (255, 255, 255, 230), (tgt_sx, tgt_sy), max(2, int(3 * self.zoom)))

            # Reticle crosshair ticks
            tick_len = max(4, int(6 * self.zoom))
            gap = base_r + 3
            pygame.draw.line(overlay_surf, (*theme_rgb, 220), (tgt_sx, tgt_sy - gap - tick_len), (tgt_sx, tgt_sy - gap), 2)
            pygame.draw.line(overlay_surf, (*theme_rgb, 220), (tgt_sx, tgt_sy + gap), (tgt_sx, tgt_sy + gap + tick_len), 2)
            pygame.draw.line(overlay_surf, (*theme_rgb, 220), (tgt_sx - gap - tick_len, tgt_sy), (tgt_sx - gap, tgt_sy), 2)
            pygame.draw.line(overlay_surf, (*theme_rgb, 220), (tgt_sx + gap, tgt_sy), (tgt_sx + gap + tick_len, tgt_sy), 2)

            # 4. Relationship badge near target element
            b_surf = self.font_sm_bold.render(badge_text, True, (245, 250, 255))
            bw, bh = b_surf.get_width() + 12, b_surf.get_height() + 6
            bx = tgt_sx + base_r + 8
            by = tgt_sy - bh // 2
            if bx + bw > self.width - 10:
                bx = tgt_sx - base_r - bw - 8
            if by < hud_h + 4:
                by = hud_h + 4
            if by + bh > self.height - footer_h - 4:
                by = self.height - footer_h - bh - 4

            badge_rect = pygame.Rect(bx, by, bw, bh)
            for prev_rect in occupied_badge_rects:
                if badge_rect.colliderect(prev_rect):
                    badge_rect.y = prev_rect.bottom + 3
                    if badge_rect.bottom > self.height - footer_h - 4:
                        badge_rect.y = prev_rect.top - bh - 3
            occupied_badge_rects.append(badge_rect)

            pygame.draw.rect(overlay_surf, (18, 24, 34, 230), badge_rect, border_radius=4)
            pygame.draw.rect(overlay_surf, (*theme_rgb, 220), badge_rect, 1, border_radius=4)
            overlay_surf.blit(b_surf, (badge_rect.x + 6, badge_rect.y + 3))

        self.screen.blit(overlay_surf, (0, 0))

    def _draw_verification_issue_overlays(self):
        """
        Draws two overlays for Creator's Verification Errors box:
          1) Hover pointer line/reticle/badge from hovered error row to referenced layout element(s).
          2) 3-second expanding concentric circles highlighting clicked error element(s).
        """
        now = time.time()
        hud_h = getattr(self, "hud_bar_height", 50)
        footer_h = 34

        # 1) 3-second concentric circle highlight after clicking an error
        hl_until = float(getattr(self, "verification_highlight_until", 0.0) or 0.0)
        hl_eids = list(getattr(self, "verification_highlight_elems", None) or [])
        if hl_eids and now < hl_until:
            rem = hl_until - now
            fade = min(1.0, rem / 0.45)
            sev = str(getattr(self, "verification_highlight_sev", "ERROR") or "ERROR")
            ring_rgb = COLOR_ERROR_RED if sev == "ERROR" else (255, 200, 55)
            ov = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
            phase = (now * 1.6) % 1.0
            base_r = max(12, int(15 * self.zoom))
            for eid in hl_eids:
                el = self.engine.elements.get(eid)
                if el is None:
                    continue
                cx_l, cy_l = self._get_element_center_logical(el)
                sx, sy = self.logical_to_screen(cx_l, cy_l)
                if getattr(el, "elem_type", "") == "track":
                    try:
                        tp0, tp1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                        ts0 = self.logical_to_screen(tp0[0], tp0[1])
                        ts1 = self.logical_to_screen(tp1[0], tp1[1])
                        bw = max(4, int(5 * self.zoom))
                        pygame.draw.line(ov, (*ring_rgb, int(90 * fade)), ts0, ts1, bw + 10)
                        pygame.draw.line(ov, (255, 255, 255, int(200 * fade)), ts0, ts1, bw + 1)
                    except Exception:
                        pass
                # Draw 3 distinct concentric expanding rings + steady inner lock ring
                for k_idx in range(3):
                    p_k = (phase + k_idx / 3.0) % 1.0
                    rk = base_r + int(round(36 * p_k * max(0.8, self.zoom)))
                    ak = int(max(30, min(245, 235 * (1.0 - p_k * 0.72) * fade)))
                    pygame.draw.circle(ov, (*ring_rgb, ak), (sx, sy), rk, 2)
                pygame.draw.circle(ov, (*ring_rgb, int(240 * fade)), (sx, sy), base_r, 2)
                pygame.draw.circle(ov, (255, 255, 255, int(230 * fade)), (sx, sy), max(3, int(4 * self.zoom)), 1)
            self.screen.blit(ov, (0, 0))
        elif hl_eids and now >= hl_until:
            self.verification_highlight_elems = []
            self.verification_highlight_until = 0.0

        # 2) Hover pointer from hovered Verification error row to its layout element(s)
        hov = getattr(self, "hovered_verification_issue", None) if self.show_verification_panel else None
        if not hov:
            return
        row_r, sev, _msg, rel_eids = hov
        if not rel_eids:
            return
        theme_rgb = COLOR_ERROR_RED if sev == "ERROR" else (255, 200, 55)
        ov_ptr = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
        pulse = (now * 2.5) % 1.0
        for idx, eid in enumerate(rel_eids):
            el = self.engine.elements.get(eid)
            if el is None:
                continue
            cx_l, cy_l = self._get_element_center_logical(el)
            tgt_sx, tgt_sy = self.logical_to_screen(cx_l, cy_l)
            is_offscreen = (tgt_sx < 25 or tgt_sx > self.width - 25 or tgt_sy < hud_h + 20 or tgt_sy > self.height - footer_h - 20)
            if tgt_sx < row_r.left:
                ax, ay = row_r.left, row_r.centery
            elif tgt_sx > row_r.right:
                ax, ay = row_r.right, row_r.centery
            else:
                ax, ay = row_r.centerx, (row_r.top if tgt_sy < row_r.top else row_r.bottom)

            if is_offscreen:
                csx = max(35, min(self.width - 35, tgt_sx))
                csy = max(hud_h + 25, min(self.height - footer_h - 25, tgt_sy))
                pygame.draw.line(ov_ptr, (*theme_rgb, 75), (ax, ay), (csx, csy), 3)
                pygame.draw.line(ov_ptr, (255, 255, 255, 185), (ax, ay), (csx, csy), 1)
                pygame.draw.circle(ov_ptr, (*theme_rgb, 235), (ax, ay), 4)
                angle = math.atan2(tgt_sy - csy, tgt_sx - csx)
                arr_len = 14
                tip_x = csx + math.cos(angle) * arr_len
                tip_y = csy + math.sin(angle) * arr_len
                p1_x = csx + math.cos(angle + 2.5) * (arr_len * 0.7)
                p1_y = csy + math.sin(angle + 2.5) * (arr_len * 0.7)
                p2_x = csx + math.cos(angle - 2.5) * (arr_len * 0.7)
                p2_y = csy + math.sin(angle - 2.5) * (arr_len * 0.7)
                pygame.draw.polygon(ov_ptr, (*theme_rgb, 240), [(tip_x, tip_y), (p1_x, p1_y), (p2_x, p2_y)])
                tag_surf = self.font_sm_bold.render(f"{eid} (OFF-SCREEN)", True, (245, 250, 255))
                tw, th = tag_surf.get_width() + 12, tag_surf.get_height() + 6
                tx = max(10, min(self.width - tw - 10, csx - tw // 2))
                ty = max(hud_h + 4, min(self.height - footer_h - th - 4, csy - th - 12))
                pygame.draw.rect(ov_ptr, (18, 24, 34, 235), (tx, ty, tw, th), border_radius=4)
                pygame.draw.rect(ov_ptr, (*theme_rgb, 225), (tx, ty, tw, th), 1, border_radius=4)
                ov_ptr.blit(tag_surf, (tx + 6, ty + 3))
            else:
                if getattr(el, "elem_type", "") == "track":
                    try:
                        tp0, tp1 = LayoutTopologyAssistant.get_track_endpoints_logical(el)
                        ts0 = self.logical_to_screen(tp0[0], tp0[1])
                        ts1 = self.logical_to_screen(tp1[0], tp1[1])
                        bw = max(4, int(5 * self.zoom))
                        pygame.draw.line(ov_ptr, (*theme_rgb, 80), ts0, ts1, bw + 8)
                        pygame.draw.line(ov_ptr, (255, 255, 255, 200), ts0, ts1, bw)
                    except Exception:
                        pass
                pygame.draw.line(ov_ptr, (*theme_rgb, 80), (ax, ay), (tgt_sx, tgt_sy), 3)
                pygame.draw.line(ov_ptr, (255, 255, 255, 190), (ax, ay), (tgt_sx, tgt_sy), 1)
                pygame.draw.circle(ov_ptr, (*theme_rgb, 235), (ax, ay), 4)
                base_r = max(10, int(13 * self.zoom))
                ping_r = base_r + int(18 * pulse * self.zoom)
                pygame.draw.circle(ov_ptr, (*theme_rgb, max(20, int(215 * (1.0 - pulse)))), (tgt_sx, tgt_sy), ping_r, 2)
                pygame.draw.circle(ov_ptr, (*theme_rgb, 240), (tgt_sx, tgt_sy), base_r, 2)
                if idx == 0:
                    b_surf = self.font_sm_bold.render(f"{sev}: {eid}", True, (245, 250, 255))
                    bw, bh = b_surf.get_width() + 12, b_surf.get_height() + 6
                    bx = max(10, min(self.width - bw - 10, tgt_sx + base_r + 8))
                    by = max(hud_h + 4, min(self.height - footer_h - bh - 4, tgt_sy - bh // 2))
                    pygame.draw.rect(ov_ptr, (18, 24, 34, 235), (bx, by, bw, bh), border_radius=4)
                    pygame.draw.rect(ov_ptr, (*theme_rgb, 225), (bx, by, bw, bh), 1, border_radius=4)
                    ov_ptr.blit(b_surf, (bx + 6, by + 3))
        self.screen.blit(ov_ptr, (0, 0))

    def _draw_element_hover_tooltip(self):
        if self.frag_picker_modal or self.gps_picker_modal or self.inplace_editor or self.confirm_exit_modal or self.confirm_new_modal or self.confirm_load_modal or getattr(self, "confirm_discovery_modal", False) or self.file_prompt_mode:
            return
        if getattr(self, 'box_selecting', False) or getattr(self, 'dragging_selection', False) or (getattr(self, 'dragging_track_end', None) is not None):
            return

        mx, my = pygame.mouse.get_pos()
        if self._get_topmost_ui_layer_at(mx, my) is not None:
            return
        hud_h = getattr(self, "hud_bar_height", 50)
        footer_h = 34
        if my < hud_h or my > self.height - footer_h:
            return

        hov_id = self.pick_element_at_screen(mx, my)
        if not hov_id or hov_id not in self.engine.elements:
            return

        el = self.engine.elements[hov_id]
        if getattr(el, "elem_type", "") in SYSTEM_LIST_TYPES:
            return

        tip_txt = self._format_element_tooltip(el)
        if not tip_txt:
            return

        txt_surf = self.font_sm.render(tip_txt, True, (240, 245, 255))
        tw, th = txt_surf.get_size()
        pad_x, pad_y = 6, 3
        bw, bh = tw + pad_x * 2, th + pad_y * 2

        bx = mx + 14
        by = my + 14
        if bx + bw > self.width - 8:
            bx = mx - bw - 8
        if by + bh > self.height - footer_h - 2:
            by = my - bh - 8
        bx = max(8, bx)
        by = max(hud_h + 2, by)

        tip_surf = pygame.Surface((bw, bh), pygame.SRCALPHA)
        tip_surf.fill((16, 22, 32, 225))
        pygame.draw.rect(tip_surf, (70, 115, 165, 220), (0, 0, bw, bh), 1, border_radius=4)
        tip_surf.blit(txt_surf, (pad_x, pad_y))
        self.screen.blit(tip_surf, (bx, by))

    def shutdown(self):
        """Stops Creator's internal DispatcherEngine and cleans up resources."""
        rbox = getattr(self, "_broadcast_running_box", None)
        bq = getattr(self, "_broadcast_queue", None)
        if isinstance(rbox, list) and rbox:
            rbox[0] = False
        if bq is not None:
            try:
                while True:
                    try:
                        bq.get_nowait()
                        bq.task_done()
                    except queue.Empty:
                        break
                bq.put_nowait(None)
            except Exception:
                pass
        bth = getattr(self, "_broadcast_thread", None)
        if bth is not None and bth.is_alive() and bth is not threading.current_thread():
            bth.join(timeout=0.3)
        if getattr(self, "engine", None) is not None:
            try:
                self.engine.shutdown()
            except Exception:
                pass

    close = shutdown

    def run(self):
        running = True
        try:
            while running:
                running = self.handle_events()
                flash_on = (int(time.time() * 4.0) % 2) == 0

                # Periodic evaluation of train inference logic & timeouts (fast only when simulating / playing back)
                now_tick = time.time()
                sim_or_play = bool(getattr(self, "playback_active", False) or getattr(self, "active_tool", "") == "sim_crank")
                eval_interval = 0.25 if sim_or_play else 1.5
                if now_tick - getattr(self, "_last_engine_eval_ts", 0) >= eval_interval:
                    self._last_engine_eval_ts = now_tick
                    if getattr(self, "enable_inference_logic", True):
                        self.engine._evaluate_system_logic(now_tick, force=False)
                    if sim_or_play:
                        self._cached_render_state = None

                # Advance raw packet log playback if active
                if self.playback_active and self.playback_packets:
                    if now_tick - self.playback_last_tick >= self.playback_delay_sec:
                        self.playback_last_tick = now_tick
                        self.step_playback(forward=True)
                        self._cached_render_state = None

                self.screen.fill(COLOR_BG)
                self.draw_grid()

                state = getattr(self, "_cached_render_state", None)
                if (
                    state is None
                    or getattr(self, "dragging_selection", False)
                    or getattr(self, "dragging_track_end", None) is not None
                    or len(state.get("elements", {})) != len(self.engine.elements)
                ):
                    state = self.engine.get_render_state()
                    self._cached_render_state = state
                    self._cached_render_state_ts = now_tick
                self.draw_layout_state(state, flash_on)

                if self.inplace_editor:
                    held_pk = self._get_held_pick_field(self.inplace_editor)
                    self.inplace_editor.draw(
                        self.screen,
                        self.font_sm,
                        self.font_md,
                        held_pick_field_idx=(held_pk[0] if held_pk is not None else None),
                    )
                    # Visual pointer & badge when hovering over layout elements while editing
                    mx_h, my_h = pygame.mouse.get_pos()
                    p_rect = getattr(self.inplace_editor, 'panel_rect', None)
                    if p_rect and not p_rect.collidepoint(mx_h, my_h) and my_h >= getattr(self, "hud_bar_height", 50):
                        hov_id = self.pick_element_at_screen(mx_h, my_h)
                        if hov_id and hov_id != self.inplace_editor.element.id:
                            hov_el = self.engine.elements.get(hov_id)
                            if hov_el:
                                esx, esy = self.logical_to_screen(float(self.inplace_editor.element.x), float(self.inplace_editor.element.y))
                                hsx, hsy = self.logical_to_screen(float(hov_el.x), float(hov_el.y))
                                r_dir = LayoutTopologyAssistant.determine_relative_direction(self.inplace_editor.element, hov_el)
                                pygame.draw.line(self.screen, COLOR_SELECT_RING, (esx, esy), (hsx, hsy), 2)
                                pygame.draw.circle(self.screen, COLOR_EDIT_ACCENT, (hsx, hsy), 7, 2)
                                target_pk = self._resolve_editor_pick_target_field(self.inplace_editor)
                                if target_pk is not None:
                                    t_fd = target_pk[1]
                                    if t_fd.get("key") == "neighbors":
                                        tip_txt = f"Click -> {t_fd['label']}: {r_dir}:{hov_id}"
                                    else:
                                        tip_txt = f"Click -> {t_fd['label']}: {hov_id}"
                                else:
                                    tip_txt = f"Click to pick: {hov_id} ({r_dir})"
                                t_surf = self.font_sm_bold.render(tip_txt, True, (255, 255, 255))
                                t_bg = pygame.Rect(mx_h + 14, my_h + 14, t_surf.get_width() + 8, t_surf.get_height() + 4)
                                pygame.draw.rect(self.screen, (24, 34, 48), t_bg, border_radius=3)
                                pygame.draw.rect(self.screen, COLOR_EDIT_ACCENT, t_bg, 1, border_radius=3)
                                self.screen.blit(t_surf, (t_bg.x + 4, t_bg.y + 2))
                if self.playback_packets:
                    self.draw_playback_bar()

                self._draw_related_elements_hover()
                self.draw_hud()
                self._draw_verification_issue_overlays()
                self._draw_element_hover_tooltip()
                if self.train_assign_active:
                    self.draw_train_assign_dialog()
                if self.gps_picker_modal:
                    self.gps_picker_modal.draw(self.screen, self.font_sm, self.font_md, self.font_sm_bold)
                if self.frag_picker_modal:
                    self.frag_picker_modal.draw(self.screen, self.font_sm, self.font_md, self.font_sm_bold)
                if self.banc_coverage_modal:
                    self.banc_coverage_modal.draw(self.screen, self.font_sm, self.font_md, self.font_sm_bold)
                if getattr(self, "special_loco_modal", None):
                    self.special_loco_modal.draw(self.screen, self.font_sm, self.font_md, self.font_sm_bold)
                pygame.display.flip()
                self.clock.tick(60)
        finally:
            try:
                if getattr(self, "window_state", None) is not None:
                    self.window_state.save_state(pygame)
            except Exception:
                pass
            self._record_last_edited_layout()
            self.wiu_cache.save_cache()
            pygame.quit()


def main():
    ap = argparse.ArgumentParser(description=f"ApexBOSCreator ({CREATOR_VERSION}) - Railroad Layout Studio")
    ap.add_argument(
        "--layout",
        default=None,
        help="Explicit layout JSON file to edit or create (overrides last edited layout)",
    )
    ap.add_argument(
        "--default-layout",
        default=DEFAULT_LAYOUT_FILE,
        help=f"Fallback layout JSON file when no last edited layout is remembered (default: {DEFAULT_LAYOUT_FILE})",
    )
    ap.add_argument("--db", default=None, help="Optional SQLite3 DB file whose 'wius' table provides suggested WIUs")
    ap.add_argument("--parsers", nargs="*", default=None, help="Optional list of PacketParser JSON rule filenames")
    ap.add_argument("--lat", type=float, default=None, help="Initial latitude for GPS proximity sorting and gps_selector.py")
    ap.add_argument("--lon", type=float, default=None, help="Initial longitude for GPS proximity sorting and gps_selector.py")
    ap.add_argument("--radius", type=float, default=20.0, help="Default radius (miles) for gps_selector.py (default: 20)")
    ap.add_argument("--map-radius", type=float, default=0.1, help="Layout view radius (miles) visible at zoom 1.0 (default: 0.1)")
    ap.add_argument("--banc-config", default=None, help="Optional path to Banc configuration file (JSON)")
    args = ap.parse_args()

    gps_specified = (args.lat is not None and args.lon is not None)
    default_lat = 33.0522 if args.lat is None else args.lat
    default_lon = -110.2400 if args.lon is None else args.lon
    banc_config_path = args.banc_config
    if not banc_config_path:
        if os.path.exists("config.json"):
            banc_config_path = "config.json"
        elif os.path.exists(os.path.join("config", "config.json")):
            banc_config_path = os.path.join("config", "config.json")

    app = ApexBOSCreatorApp(
        layout_filepath=args.layout,
        db_filepath=args.db,
        parser_files=args.parsers,
        default_lat=default_lat,
        default_lon=default_lon,
        default_radius=args.radius,
        map_view_radius_miles=args.map_radius,
        banc_config=banc_config_path,
        gps_specified=gps_specified,
        default_layout=args.default_layout,
    )
    app.run()


if __name__ == "__main__":
    main()