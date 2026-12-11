#!/usr/bin/env python3
# Copyright by AB
# Licensed under the MIT License.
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

"""
Pygame Railroad Dispatcher Display Renderer (v26.117.2)
Features:
  - Honors label_pos ('top', 'bottom', 'left', 'right') for all element labels.
  - HUD Toggles: "Lbls(On/Off)" (Hides/Shows all captions) and "InfTrns(On/Off)" (Hides/Shows inferred blue train badges).
  - Train badge automatically anchors to the opposite vertical side of the track's label_pos.
  - Multi-Head Signal Stacking, Inactivity Aging, Cache Map Insets, DVR Replay.
"""

import argparse
import copy
import json
import math
import os
import re
import select
import socket
import struct
import subprocess
import threading
import time
import urllib.request
import weakref
import zlib
try:
    import lz4.frame as lz4_frame
except ImportError:
    lz4_frame = None

try:
    from install_utils import invoke_file_dialog_with_pump, normalize_dropped_file_path, open_native_file_dialog
except Exception:
    invoke_file_dialog_with_pump = None
    normalize_dropped_file_path = None
    open_native_file_dialog = None

from collections import deque
from typing import Dict, Optional, Tuple, Any, List

CHUNK_MAGIC_ZLIB = b"ABZ1"
CHUNK_MAGIC_LZ4 = b"ABL1"
CHUNK_MAGIC_DELTA_RAW = b"ABBD"
CHUNK_MAGIC_DELTA_ZLIB = b"ABD1"
CHUNK_MAGIC_DELTA_LZ4 = b"ABD2"
DELTA_HDR_STRUCT = struct.Struct("!IdIIfIIIIB")
CHUNK_HEADER_FMT = "!4sIIHH"
CHUNK_HEADER_SIZE = struct.calcsize(CHUNK_HEADER_FMT)  # 16 bytes
MAX_UDP_CHUNK_SIZE = 1400  # MTU-safe chunk size: prevents IP packet fragmentation across physical LAN/Wi-Fi

# Precomputed compass unit vectors (both upper & lower keys to avoid per-signal .upper() in hot draw loops)
SIGNAL_DIR_OFFSETS: Dict[str, Tuple[float, float]] = {
    "E": (1.0, 0.0), "e": (1.0, 0.0),
    "W": (-1.0, 0.0), "w": (-1.0, 0.0),
    "N": (0.0, -1.0), "n": (0.0, -1.0),
    "S": (0.0, 1.0), "s": (0.0, 1.0),
    "NE": (0.7071, -0.7071), "ne": (0.7071, -0.7071),
    "SE": (0.7071, 0.7071), "se": (0.7071, 0.7071),
    "NW": (-0.7071, -0.7071), "nw": (-0.7071, -0.7071),
    "SW": (-0.7071, 0.7071), "sw": (-0.7071, 0.7071),
}
_SIGNAL_DIR_PX_CACHE: Dict[int, Dict[str, Tuple[int, int]]] = {}
_SIGNAL_CHEVRON_CACHE: Dict[int, Dict[str, Tuple[int, int, int, int, int, int]]] = {}


def _get_signal_dir_pixel_offsets(ext: int) -> Dict[str, Tuple[int, int]]:
    """Returns cached integer (dx, dy) directional line endpoint offsets for zoomed-out signals."""
    table = _SIGNAL_DIR_PX_CACHE.get(ext)
    if table is None:
        table = {d: (int(round(ux * ext)), int(round(uy * ext))) for d, (ux, uy) in SIGNAL_DIR_OFFSETS.items()}
        _SIGNAL_DIR_PX_CACHE[ext] = table
    return table


def _get_signal_chevron_offsets(sz: int) -> Dict[str, Tuple[int, int, int, int, int, int]]:
    """Returns cached integer 3-vertex chevron offsets for detailed zoomed-in signals."""
    table = _SIGNAL_CHEVRON_CACHE.get(sz)
    if table is None:
        h = sz // 2
        e_pts = (-h, -sz, sz, 0, -h, sz)
        w_pts = (h, -sz, -sz, 0, h, sz)
        n_pts = (-sz, h, 0, -sz, sz, h)
        s_pts = (-sz, -h, 0, sz, sz, -h)
        table = {
            "E": e_pts, "e": e_pts, "NE": e_pts, "ne": e_pts, "SE": e_pts, "se": e_pts,
            "W": w_pts, "w": w_pts, "NW": w_pts, "nw": w_pts, "SW": w_pts, "sw": w_pts,
            "N": n_pts, "n": n_pts,
            "S": s_pts, "s": s_pts,
        }
        _SIGNAL_CHEVRON_CACHE[sz] = table
    return table

import pygame
import mosfet_client
from banc_coverage_modal import BancCoverageMapModal
try:
    from dispatcher_engine import (
        DEFAULT_SIGNAL_TABLE,
        TURNOUT_VALUE_DESC,
        analyze_wiu_bit_fields,
        ctc_id_matches,
        ctc_n_to_bit_num,
        evaluate_ctc_oos_rules,
        evaluate_ctc_rules_optional,
        extract_ctc_packet_bit_map,
        extract_ctc_rr_and_subdiv,
        extract_wiu_rr_and_subdiv,
        match_packet_to_rr_subdiv,
        parse_ctc_rule_bit_specs,
        parse_label_font_tag,
        parse_rr_id_csv,
        resolve_signal_lamp_aspect,
        validate_rr_id_csv,
    )
except Exception:
    DEFAULT_SIGNAL_TABLE = {2: "top:yl", 14: "top:rdi", 15: "top:bk", 22: "top:frd", 24: "top:gr", 30: "top:rd,mid:rd,bot:rd"}
    TURNOUT_VALUE_DESC = {0: "OUT OF CORR.", 1: "NORMAL", 2: "REVERSE", 3: "INVALID"}

    def validate_rr_id_csv(spec: Any):
        return True, ""

    def parse_rr_id_csv(spec: Any):
        return []

    def extract_wiu_rr_and_subdiv(wiu_id: Any, rrdata=None):
        return {}

    def extract_ctc_rr_and_subdiv(ctc_id: Any, parsed_pkt=None, rrdata=None):
        return {}

    def match_packet_to_rr_subdiv(track_rrs, track_subs, pkt_info, kind="WIU", rrdata=None):
        return True, "unfiltered", ""

    def analyze_wiu_bit_fields(transitions, signal_table=None, locked_fields=None):
        return {"base_bits": 0, "ever_changed": [], "suggested_signals": [], "suggested_switches": [], "suggested_occs": []}

    def resolve_signal_lamp_aspect(aspect_str: str, position: str) -> Optional[str]:
        return None

    def ctc_id_matches(element_ctc_spec: Any, packet_ctc_id: Any) -> bool:
        es = str(element_ctc_spec or "").strip().lower()
        ps = str(packet_ctc_id or "").strip().lower()
        return bool(es and ps and any(p.strip() in ps for p in es.split(",") if p.strip()))

    def ctc_n_to_bit_num(n_val: Any) -> Optional[int]:
        try:
            n = int(n_val)
            t, o = divmod(n, 10)
            return ((t << 3) - o) if (t >= 1 and 1 <= o <= 8) else None
        except Exception:
            return None

    def evaluate_ctc_rules_optional(*args, **kwargs):
        return None

    def evaluate_ctc_oos_rules(*args, **kwargs):
        return None

    def extract_ctc_packet_bit_map(bits_hex: str, bit_width: int = 128, lsb_left: bool = True) -> Dict[int, int]:
        return {}

    def parse_ctc_rule_bit_specs(rules_str: str) -> Dict[str, Any]:
        return {"lsb_left": True, "primary_str": "", "oos_str": "", "bits": {}, "ordered_bits": []}

    def parse_label_font_tag(raw_label: Any) -> Tuple[str, int]:
        text = str(raw_label or "")
        rx = re.compile(r"<fn\s*([+-]\s*\d+)\s*>", re.IGNORECASE)
        delta = sum(int(m.group(1).replace(" ", "")) for m in rx.finditer(text))
        clean = re.sub(r"\s{2,}", " ", rx.sub("", text)).strip()
        return clean, delta
from train_logic import (
    fade_rgb_by_age,
    RF_TRAIN_TIMEOUT_SEC,
    sort_train_board_rows,
    cycle_train_board_sort,
)
try:
    from emp_panel import (
        load_emp_message_names,
        sort_emp_rows,
        cycle_emp_sort,
        find_correlated_elements_for_emp,
        resolve_emp_row_gps,
    )
except ImportError:
    def load_emp_message_names(*args, **kwargs):
        return {}

    def sort_emp_rows(entries, *args, **kwargs):
        return list(entries or [])

    def cycle_emp_sort(cur_col, cur_desc, clicked_col):
        return (clicked_col or "recent"), True

    def find_correlated_elements_for_emp(entry, elements):
        return []

    def resolve_emp_row_gps(entry, correlated_elems=None):
        return None, None, None, None
from version import VERSION, __version__
DEFAULT_MCAST_GROUP = "224.1.1.1"
DEFAULT_MCAST_PORT = 5007
DEFAULT_ENGINE_HOST = "127.0.0.1"
DEFAULT_ENGINE_PORT = 5008
HISTORY_MAX_LEN = 35

def format_wiu_display_name(raw_name: Optional[str], fallback_id: Any) -> str:
    """If name is not empty, display the first word for it replacing '_' with spaces.
    E.g. if a name is 'Nevada_CP S1E', returns 'Nevada CP'.
    Otherwise returns fallback_id as string.
    """
    if raw_name:
        s = str(raw_name).strip()
        if s:
            first_word = s.split()[0]
            replaced = first_word.replace("_", " ")
            if replaced:
                return replaced
    return str(fallback_id)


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


def _format_channel_val(v: Any) -> str:
    if v is None:
        return "---"
    if isinstance(v, dict):
        parts = [f"{k}: {val}" for k, val in v.items() if not str(k).startswith("_")]
        return ", ".join(parts) if parts else "{}"
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v)
    return str(v)
LOGICAL_GRID_SCALE = 24.0
MAP_CACHE_DIR = ".map_tile_cache"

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
COLOR_TRACK_FLASH_DARK_RED = (110, 15, 20)
COLOR_TRACK_STALE_GRAY = (82, 88, 98)
COLOR_TURNOUT_TIE = (100, 112, 130)
COLOR_SIGNAL_MAST = (165, 175, 190)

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
COLOR_HUD_BG = (20, 26, 36, 228)
COLOR_HUD_BORDER = (65, 85, 115)
COLOR_EDIT_ACCENT = (255, 185, 40)
COLOR_SELECT_RING = (0, 240, 255)


# =====================================================================
# USER PREFERENCES (SCOPED TO SERVED LAYOUT FILENAME)
# =====================================================================

class UserPreferences:
    def __init__(self, layout_filename: str = "default_layout.json"):
        self.view_state: Dict[str, float] = {}
        self.set_layout_filename(layout_filename)

    def set_layout_filename(self, layout_filename: str):
        safe_base = os.path.basename(layout_filename or "default_layout.json")
        self.layout_filename = safe_base
        self.filepath = f"prefs_{safe_base}"
        self.overrides: Dict[str, Dict[str, Any]] = {}
        self.view_state: Dict[str, float] = {}
        self.load()

    def load(self):
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.overrides = data.get("element_overrides", {})
                    self.view_state = data.get("view_state", {})
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[WARN] Could not load preferences '{self.filepath}': {exc}")

    def save(self, view_state: Optional[Dict[str, float]] = None):
        if view_state is not None:
            self.set_view(
                view_state.get("cam_x", 0.0),
                view_state.get("cam_y", 0.0),
                view_state.get("zoom", 1.0),
            )
        data = {
            "version": VERSION,
            "layout_filename": self.layout_filename,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "element_overrides": self.overrides,
            "view_state": self.view_state,
        }
        try:
            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError as exc:
            print(f"[ERROR] Failed saving preferences '{self.filepath}': {exc}")

    def set_view(self, cam_x: float, cam_y: float, zoom: float):
        self.view_state = {
            "cam_x": round(float(cam_x), 2),
            "cam_y": round(float(cam_y), 2),
            "zoom": round(float(zoom), 4),
        }

    def get_view(self) -> Optional[Dict[str, float]]:
        if (
            isinstance(self.view_state, dict)
            and "cam_x" in self.view_state
            and "cam_y" in self.view_state
            and "zoom" in self.view_state
        ):
            return self.view_state
        return None

    def set_position(self, elem_id: str, x: float, y: float):
        rec = self.overrides.setdefault(elem_id, {})
        rec["x"] = round(x, 2)
        rec["y"] = round(y, 2)

    def set_label(self, elem_id: str, label: str):
        rec = self.overrides.setdefault(elem_id, {})
        rec["label"] = label

    def set_size(self, elem_id: str, width: int, height: int):
        rec = self.overrides.setdefault(elem_id, {})
        rec["width"] = max(240, int(width))
        rec["height"] = max(80, int(height))

    def set_emp_col_widths(self, elem_id: str, col_widths: Dict[str, int]):
        rec = self.overrides.setdefault(elem_id, {})
        cleaned: Dict[str, int] = {}
        for k, v in (col_widths or {}).items():
            try:
                iv = int(v)
                if iv > 0:
                    cleaned[str(k)] = iv
            except (ValueError, TypeError):
                pass
        if cleaned:
            rec["emp_col_widths"] = cleaned

    def get_emp_col_widths(self, elem_id: str) -> Dict[str, int]:
        ovr = self.overrides.get(elem_id)
        raw = ovr.get("emp_col_widths") if isinstance(ovr, dict) else None
        out: Dict[str, int] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                try:
                    iv = int(v)
                    if iv > 0:
                        out[str(k)] = iv
                except (ValueError, TypeError):
                    pass
        return out

    def clear_all(self):
        self.overrides.clear()
        self.view_state.clear()
        if os.path.exists(self.filepath):
            try:
                os.remove(self.filepath)
            except OSError:
                pass

    def get_pos(self, elem_id: str, default_x: float, default_y: float) -> Tuple[float, float]:
        ovr = self.overrides.get(elem_id)
        if ovr and "x" in ovr and "y" in ovr:
            return float(ovr["x"]), float(ovr["y"])
        return float(default_x), float(default_y)

    def get_label(self, elem_id: str, default_label: str) -> str:
        ovr = self.overrides.get(elem_id)
        if ovr and "label" in ovr:
            return str(ovr["label"])
        return default_label

    def get_size(self, elem_id: str, default_w: int, default_h: int) -> Tuple[int, int]:
        ovr = self.overrides.get(elem_id)
        w = int(ovr["width"]) if (ovr and "width" in ovr and ovr["width"]) else int(default_w)
        h = int(ovr["height"]) if (ovr and "height" in ovr and ovr["height"]) else int(default_h)
        return max(240, w), max(80, h)


# =====================================================================
# OPENSTREETMAP TILE CACHE & GPS MAP INSET RENDERER
# =====================================================================

class OSMTileMapManager:
    def __init__(self, cache_dir: str = MAP_CACHE_DIR, zoom: int = 12):
        self.cache_dir = cache_dir
        self.zoom = zoom
        os.makedirs(self.cache_dir, exist_ok=True)
        self.surface_cache: Dict[Tuple[str, int, int, int], pygame.Surface] = {}
        self.pending: set = set()
        self.lock = threading.Lock()

    @staticmethod
    def latlon_to_tile_xy(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
        lat_rad = math.radians(max(-85.0511, min(85.0511, lat)))
        n = 2.0 ** zoom
        xtile = (lon + 180.0) / 360.0 * n
        ytile = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
        return xtile, ytile

    @staticmethod
    def tile_xy_to_latlon(x: float, y: float, zoom: int) -> Tuple[float, float]:
        n = 2.0 ** zoom
        lon_deg = (x / n) * 360.0 - 180.0
        val = max(-50.0, min(50.0, math.pi * (1.0 - 2.0 * y / n)))
        lat_rad = math.atan(math.sinh(val))
        lat_deg = math.degrees(lat_rad)
        return max(-85.0511, min(85.0511, lat_deg)), max(-180.0, min(180.0, lon_deg))

    @staticmethod
    def latlon_to_world_px(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
        tx, ty = OSMTileMapManager.latlon_to_tile_xy(lat, lon, zoom)
        return tx * 256.0, ty * 256.0

    @staticmethod
    def world_px_to_latlon(wx: float, wy: float, zoom: int) -> Tuple[float, float]:
        return OSMTileMapManager.tile_xy_to_latlon(wx / 256.0, wy / 256.0, zoom)

    def _tile_filepath(self, z: int, x: int, y: int, layer: str = "osm") -> str:
        ext = "jpg" if layer == "sat" else "png"
        return os.path.join(self.cache_dir, f"{layer}_{z}_{x}_{y}.{ext}")

    def _fetch_worker(self, z: int, x: int, y: int, layer: str = "osm"):
        path = self._tile_filepath(z, x, y, layer=layer)
        if not os.path.exists(path):
            if layer == "sat":
                url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
            else:
                url = f"https://tile.openstreetmap.org/{z}/{x}/{y}.png"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": f"RailroadDispatcherRenderer/{VERSION} (MIT License)"},
            )
            try:
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    data = resp.read()
                with open(path, "wb") as f:
                    f.write(data)
            except Exception:
                pass
        with self.lock:
            self.pending.discard((layer, z, x, y))

    def get_tile_surface(self, z: int, x: int, y: int, layer: str = "osm") -> Optional[pygame.Surface]:
        key = (layer, z, x, y)
        if key in self.surface_cache:
            return self.surface_cache[key]

        path = self._tile_filepath(z, x, y, layer=layer)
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

    def render_gps_inset(
        self,
        target_gps: Tuple[float, float],
        all_gps_points: List[Tuple[float, float, bool]],
        width: int = 280,
        height: int = 210,
    ) -> pygame.Surface:
        inset = pygame.Surface((width, height))
        inset.fill((26, 34, 46))

        z = self.zoom
        cx_tile, cy_tile = self.latlon_to_tile_xy(target_gps[0], target_gps[1], z)
        center_px_x = cx_tile * 256.0
        center_px_y = cy_tile * 256.0

        min_tx = int(math.floor((center_px_x - width / 2) / 256.0))
        max_tx = int(math.floor((center_px_x + width / 2) / 256.0))
        min_ty = int(math.floor((center_px_y - height / 2) / 256.0))
        max_ty = int(math.floor((center_px_y + height / 2) / 256.0))

        n_tiles = 2 ** z
        for tx in range(min_tx, max_tx + 1):
            for ty in range(min_ty, max_ty + 1):
                wrapped_tx = tx % n_tiles
                if ty < 0 or ty >= n_tiles:
                    continue
                tile_surf = self.get_tile_surface(z, wrapped_tx, ty)
                dest_x = int(width / 2 + (tx * 256.0 - center_px_x))
                dest_y = int(height / 2 + (ty * 256.0 - center_px_y))
                if tile_surf:
                    inset.blit(tile_surf, (dest_x, dest_y))
                else:
                    pygame.draw.rect(inset, (32, 42, 56), (dest_x, dest_y, 256, 256), 1)

        for lat, lon, is_sel in all_gps_points:
            if is_sel:
                continue
            ptx, pty = self.latlon_to_tile_xy(lat, lon, z)
            px = int(width / 2 + (ptx * 256.0 - center_px_x))
            py = int(height / 2 + (pty * 256.0 - center_px_y))
            if 0 <= px < width and 0 <= py < height:
                pygame.draw.circle(inset, (40, 45, 52), (px, py), 6)
                pygame.draw.circle(inset, (145, 152, 162), (px, py), 4)

        for lat, lon, is_sel in all_gps_points:
            if not is_sel:
                continue
            ptx, pty = self.latlon_to_tile_xy(lat, lon, z)
            px = int(width / 2 + (ptx * 256.0 - center_px_x))
            py = int(height / 2 + (pty * 256.0 - center_px_y))
            pygame.draw.line(inset, (20, 20, 25), (px, py), (px, py - 10), 3)
            pygame.draw.circle(inset, (255, 255, 255), (px, py - 10), 8)
            pygame.draw.circle(inset, (0, 235, 255), (px, py - 10), 6)
            pygame.draw.circle(inset, (255, 230, 40), (px, py - 10), 3)

        pygame.draw.rect(inset, COLOR_SELECT_RING, (0, 0, width, height), 2)
        return inset


# =====================================================================
# COVERAGE MAP GEOMETRY HELPERS & FULLSCREEN INTERACTIVE VIEW
# =====================================================================

def convex_hull_2d(points: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    pts = sorted(set(points))
    if len(pts) <= 1:
        return pts
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def buffered_hull_2d(points: List[Tuple[float, float]], buffer_px: float = 30.0, num_angles: int = 16) -> List[Tuple[float, float]]:
    if not points:
        return []
    base_hull = convex_hull_2d(points)
    offset_pts = []
    angles = [2.0 * math.pi * i / num_angles for i in range(num_angles)]
    for vx, vy in base_hull:
        for a in angles:
            offset_pts.append((vx + buffer_px * math.cos(a), vy + buffer_px * math.sin(a)))
    return convex_hull_2d(offset_pts)


def draw_transparent_polygon(surface: pygame.Surface, color_rgba: Tuple[int, int, int, int], points: List[Tuple[float, float]], border_color: Optional[Tuple[int, int, int, int]] = None, border_width: int = 2):
    if len(points) < 3:
        return
    min_x = int(math.floor(min(p[0] for p in points)))
    max_x = int(math.ceil(max(p[0] for p in points)))
    min_y = int(math.floor(min(p[1] for p in points)))
    max_y = int(math.ceil(max(p[1] for p in points)))
    sw, sh = surface.get_size()
    if min_x >= sw or max_x < 0 or min_y >= sh or max_y < 0:
        return
    w = max(1, max_x - min_x + 1)
    h = max(1, max_y - min_y + 1)
    poly_surf = pygame.Surface((w, h), pygame.SRCALPHA)
    rel_pts = [(p[0] - min_x, p[1] - min_y) for p in points]
    pygame.draw.polygon(poly_surf, color_rgba, rel_pts)
    if border_color:
        pygame.draw.polygon(poly_surf, border_color, rel_pts, border_width)
    surface.blit(poly_surf, (min_x, min_y))


def haversine_distance_miles(p1: Tuple[float, float], p2: Tuple[float, float]) -> float:
    lat1, lon1 = p1
    lat2, lon2 = p2
    R = 3958.8  # Earth radius in miles
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2.0) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return R * c

def calculate_bearing_degrees(p1: Tuple[float, float], p2: Tuple[float, float]) -> float:
    lat1, lon1 = math.radians(p1[0]), math.radians(p1[1])
    lat2, lon2 = math.radians(p2[0]), math.radians(p2[1])
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return bearing

def bearing_to_compass(deg: float) -> str:
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[round(deg / 22.5) % 16]

def rssi_to_coverage_color(rssi: Optional[float], min_rssi: Optional[float] = None, max_rssi: Optional[float] = None, is_active: bool = True) -> Tuple[int, int, int]:
    """Maps average RSSI in dBm to a color scale:
    - Lowest average RSSI received so far -> Light Blue (100, 205, 255)
    - Highest average RSSI received so far -> Hot Magenta (255, 20, 180)
    - Smoothly transitions through cyan-blue, periwinkle, lavender, violet, fuchsia, hot magenta.
    - Dim slate gray (125, 140, 155) for standby/inactive elements.
    """
    if not is_active:
        return (125, 140, 155)
    if rssi is None:
        return (100, 205, 255)  # Default light blue for active with unknown RSSI
    try:
        val = float(rssi)
    except (ValueError, TypeError):
        return (100, 205, 255)

    low_bound = min_rssi if min_rssi is not None else -105.0
    high_bound = max_rssi if max_rssi is not None else -50.0

    if high_bound <= low_bound:
        t = 0.0  # Base light blue if bounds are identical
    else:
        t = (val - low_bound) / (high_bound - low_bound)
        t = max(0.0, min(1.0, t))

    # Low strength: Light Blue (100, 205, 255) -> High strength: Hot Magenta (255, 20, 180)
    r = int(100 + t * (255 - 100))
    g = int(205 + t * (20 - 205))
    b = int(255 + t * (180 - 255))
    return (r, g, b)

def packets_to_pulse_frequency(packets: int) -> float:
    """Calculates subtle, scaled-down pulsing frequency (rad/sec) based on the number of packets received.
    Low packet count -> slow, calm pulsation (~0.7 rad/s, ~0.11 Hz, ~9 sec period).
    High packet count -> gentle, moderate pulse (~2.0 rad/s, ~0.32 Hz, ~3 sec period).
    """
    pkts = max(0, int(packets))
    if pkts <= 0:
        return 0.0
    factor = min(1.0, (pkts / 250.0) ** 0.5)
    return 0.7 + 1.3 * factor

class CoverageMapView:
    """Large zoomable and pan-able Coverage Map for the Railroad Dispatcher Viewer.
    Plots all WIUs with GPS, a green transparent overlay encompassing all GPS objects
    that have received packets, and a light gray overlay encompassing all layout GPS elements.
    """
    def __init__(self, map_manager: OSMTileMapManager):
        self.map_manager = map_manager
        self.zoom: int = 12
        self.center_lat: float = 34.07
        self.center_lon: float = -117.20
        self.layer: str = "osm"  # "osm" or "sat"
        self.is_panning: bool = False
        self.pan_start_mouse: Tuple[int, int] = (0, 0)
        self.pan_start_world: Tuple[float, float] = (0.0, 0.0)
        self.hovered_wiu: Optional[dict] = None
        self.buttons: Dict[str, pygame.Rect] = {}
        self.last_all_points: List[Tuple[float, float]] = []
        self.last_vp_rect: pygame.Rect = pygame.Rect(0, 46, 1200, 700)
        self.fitted_layout_hash: Optional[int] = None
        self.request_close: bool = False
        self.measure_mode: bool = False
        self.measure_points: List[dict] = []
        self.measure_hover: Optional[dict] = None
        self.measure_mouse_pos: Tuple[int, int] = (0, 0)
        self.min_avg_rssi_seen: Optional[float] = None
        self.max_avg_rssi_seen: Optional[float] = None

    def auto_fit(self, points: List[Tuple[float, float]], vp_rect: pygame.Rect):
        if not points or vp_rect.width <= 0 or vp_rect.height <= 0:
            return
        lats = [p[0] for p in points]
        lons = [p[1] for p in points]
        min_lat, max_lat = min(lats), max(lats)
        min_lon, max_lon = min(lons), max(lons)
        self.center_lat = (min_lat + max_lat) / 2.0
        self.center_lon = (min_lon + max_lon) / 2.0

        if len(points) == 1:
            self.zoom = 14
            return

        pad_w = max(100, vp_rect.width - 160)
        pad_h = max(100, vp_rect.height - 160)

        best_z = 8
        for z in range(18, 4, -1):
            w_pts = [OSMTileMapManager.latlon_to_world_px(lat, lon, z) for lat, lon in points]
            min_wx = min(p[0] for p in w_pts)
            max_wx = max(p[0] for p in w_pts)
            min_wy = min(p[1] for p in w_pts)
            max_wy = max(p[1] for p in w_pts)
            if (max_wx - min_wx) <= pad_w and (max_wy - min_wy) <= pad_h:
                best_z = z
                break
        self.zoom = max(6, min(17, best_z))

    def zoom_at_mouse(self, mouse_pos: Tuple[int, int], delta_zoom: int, vp_rect: pygame.Rect):
        new_z = max(5, min(18, self.zoom + delta_zoom))
        if new_z == self.zoom:
            return
        mx, my = mouse_pos
        cur_cwx, cur_cwy = OSMTileMapManager.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        cur_wx = cur_cwx + (mx - vp_rect.centerx)
        cur_wy = cur_cwy + (my - vp_rect.centery)
        cursor_lat, cursor_lon = OSMTileMapManager.world_px_to_latlon(cur_wx, cur_wy, self.zoom)

        self.zoom = new_z

        new_twx, new_twy = OSMTileMapManager.latlon_to_world_px(cursor_lat, cursor_lon, self.zoom)
        new_cwx = new_twx - (mx - vp_rect.centerx)
        new_cwy = new_twy - (my - vp_rect.centery)
        nlat, nlon = OSMTileMapManager.world_px_to_latlon(new_cwx, new_cwy, self.zoom)
        self.center_lat = max(-85.0, min(85.0, nlat))
        self.center_lon = ((nlon + 180.0) % 360.0) - 180.0

    @staticmethod
    def _get_scale_bar_info(m_per_px: float, min_px: int = 70, max_px: int = 180) -> Tuple[int, str]:
        candidates = [
            (100 * 0.3048, "100 ft (30 m)"),
            (250 * 0.3048, "250 ft (76 m)"),
            (500 * 0.3048, "500 ft (152 m)"),
            (1000 * 0.3048, "1,000 ft (305 m)"),
            (0.5 * 1609.344, "0.5 mi (805 m)"),
            (1.0 * 1609.344, "1 mi (1.61 km)"),
            (2.0 * 1609.344, "2 mi (3.22 km)"),
            (5.0 * 1609.344, "5 mi (8.05 km)"),
            (10.0 * 1609.344, "10 mi (16.1 km)"),
            (20.0 * 1609.344, "20 mi (32.2 km)"),
            (50.0 * 1609.344, "50 mi (80.5 km)"),
            (100.0 * 1609.344, "100 mi (161 km)"),
        ]
        for dist_m, label in candidates:
            px = dist_m / m_per_px
            if min_px <= px <= max_px:
                return round(px), label
        px = max(50, round(candidates[0][0] / m_per_px))
        return px, candidates[0][1]

    def trigger_action(self, action_name: str):
        if action_name == "zoom_in":
            self.zoom = min(18, self.zoom + 1)
        elif action_name == "zoom_out":
            self.zoom = max(5, self.zoom - 1)
        elif action_name == "toggle_layer":
            self.layer = "sat" if self.layer == "osm" else "osm"
        elif action_name == "toggle_measure":
            self.measure_mode = not self.measure_mode
            if not self.measure_mode:
                self.measure_hover = None
        elif action_name == "clear_measure":
            self.measure_points.clear()
            self.measure_hover = None
        elif action_name == "fit_all":
            self.auto_fit(self.last_all_points, self.last_vp_rect)
        elif action_name == "close":
            self.request_close = True

    def handle_mouse_down(self, event: pygame.event.Event, top_offset: int) -> bool:
        mx, my = event.pos
        if my < top_offset:
            return False
        if event.button == 1:
            for b_name, rect in self.buttons.items():
                if rect.collidepoint(mx, my):
                    self.trigger_action(b_name)
                    return True
            if self.measure_mode and self.measure_hover:
                self.measure_points.append(dict(self.measure_hover))
                return True
            self.is_panning = True
            self.pan_start_mouse = (mx, my)
            c_wx, c_wy = OSMTileMapManager.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            self.pan_start_world = (c_wx, c_wy)
            return True
        elif event.button in (2, 3):
            if self.measure_mode and event.button == 3 and self.measure_points:
                self.measure_points.pop()
                return True
            self.is_panning = True
            self.pan_start_mouse = (mx, my)
            c_wx, c_wy = OSMTileMapManager.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            self.pan_start_world = (c_wx, c_wy)
            return True
        return False

    def handle_mouse_up(self, event: pygame.event.Event):
        if event.button in (1, 2, 3):
            self.is_panning = False

    def handle_mouse_motion(self, event: pygame.event.Event, vp_rect: pygame.Rect):
        mx, my = event.pos
        self.measure_mouse_pos = (mx, my)
        if self.is_panning:
            dx = mx - self.pan_start_mouse[0]
            dy = my - self.pan_start_mouse[1]
            new_wx = self.pan_start_world[0] - dx
            new_wy = self.pan_start_world[1] - dy
            nlat, nlon = OSMTileMapManager.world_px_to_latlon(new_wx, new_wy, self.zoom)
            self.center_lat = max(-85.0, min(85.0, nlat))
            self.center_lon = ((nlon + 180.0) % 360.0) - 180.0

    def handle_mouse_wheel(self, event: pygame.event.Event, vp_rect: pygame.Rect):
        mx, my = pygame.mouse.get_pos()
        if not vp_rect.collidepoint(mx, my):
            return
        delta = 1 if event.y > 0 else -1
        self.zoom_at_mouse((mx, my), delta, vp_rect)

    def draw(self, screen: pygame.Surface, state: Optional[dict], width: int, height: int,
             font_sm_bold: pygame.font.Font, font_sm: pygame.font.Font, font_md: pygame.font.Font, font_lg: pygame.font.Font):
        vp_y = 46
        vp_h = max(200, height - vp_y)
        vp_w = width
        vp_rect = pygame.Rect(0, vp_y, vp_w, vp_h)
        self.last_vp_rect = vp_rect

        elements = state.get("elements", {}) if state else {}
        all_layout_gps: List[Tuple[float, float]] = []
        active_gps_points: List[Tuple[float, float]] = []
        wiu_markers: Dict[str, dict] = {}

        now = time.time()
        at_wius = state.get("address_table", {}).get("wius", {}) if (state and isinstance(state.get("address_table"), dict)) else {}

        for eid, el in elements.items():
            gps = el.get("gps") or el.get("transmitted_gps")
            if gps and len(gps) == 2:
                try:
                    lat_v, lon_v = float(gps[0]), float(gps[1])
                    all_layout_gps.append((lat_v, lon_v))
                    pkts = int(el.get("packets_received", 0))
                    relayed = int(el.get("packets_relayed", 0))
                    last_ts = float(el.get("last_packet_ts", 0.0))
                    if pkts > 0 or relayed > 0 or last_ts > 0:
                        active_gps_points.append((lat_v, lon_v))

                    wid = el.get("wiu_id") or (el.get("radio_id") if el.get("elem_type") == "base" else None)
                    avg_rssi = el.get("avg_rssi", el.get("rssi_avg"))
                    last_rssi = el.get("last_rssi")

                    # If element doesn't have its own RSSI or packet count, check address table
                    if wid is not None and isinstance(at_wius, dict):
                        wrec = at_wius.get(wid) or at_wius.get(str(wid))
                        if not wrec:
                            try:
                                wrec = at_wius.get(int(wid))
                            except (ValueError, TypeError):
                                pass
                        if isinstance(wrec, dict):
                            if avg_rssi is None:
                                avg_rssi = wrec.get("avg_rssi", wrec.get("rssi_avg"))
                            if last_rssi is None:
                                last_rssi = wrec.get("last_rssi")
                            at_pkts = int(wrec.get("packets", wrec.get("packets_received", 0)))
                            if at_pkts > pkts:
                                pkts = at_pkts
                            at_ts = float(wrec.get("last_time", 0.0))
                            if at_ts > last_ts:
                                last_ts = at_ts

                    if wid is not None or el.get("elem_type") == "base":
                        key = eid
                        disp_name = format_wiu_display_name(el.get("label") or eid, wid or eid)
                        wiu_markers[key] = {
                            "id": eid,
                            "wiu_id": wid,
                            "elem_type": el.get("elem_type", "element"),
                            "name": disp_name,
                            "raw_label": el.get("label", ""),
                            "gps": (lat_v, lon_v),
                            "packets": pkts,
                            "last_packet_ts": last_ts,
                            "last_raw_hex": el.get("last_raw_hex", ""),
                            "is_base": (el.get("elem_type") == "base"),
                            "channel": el.get("channel", 1),
                            "avg_rssi": avg_rssi,
                            "last_rssi": last_rssi,
                        }
                except (ValueError, TypeError):
                    pass

        # Check state address table for active WIUs
        if isinstance(at_wius, dict):
            for wid_k, wdata in at_wius.items():
                if isinstance(wdata, dict):
                    dyn_gps = wdata.get("transmitted_gps") or wdata.get("gps")
                    if dyn_gps and len(dyn_gps) == 2:
                        try:
                            lat_v, lon_v = float(dyn_gps[0]), float(dyn_gps[1])
                            if (lat_v, lon_v) not in all_layout_gps:
                                all_layout_gps.append((lat_v, lon_v))
                            pkts = int(wdata.get("packets", wdata.get("packets_received", 0)))
                            if pkts > 0:
                                if (lat_v, lon_v) not in active_gps_points:
                                    active_gps_points.append((lat_v, lon_v))

                            matched = False
                            for m in wiu_markers.values():
                                try:
                                    if m["wiu_id"] is not None and (int(m["wiu_id"]) == int(wid_k)):
                                        matched = True
                                        m["packets"] = max(m["packets"], pkts)
                                        if m.get("avg_rssi") is None:
                                            m["avg_rssi"] = wdata.get("avg_rssi", wdata.get("rssi_avg"))
                                        if m.get("last_rssi") is None:
                                            m["last_rssi"] = wdata.get("last_rssi")
                                        break
                                except (ValueError, TypeError):
                                    if str(m["wiu_id"]) == str(wid_k):
                                        matched = True
                                        m["packets"] = max(m["packets"], pkts)
                                        if m.get("avg_rssi") is None:
                                            m["avg_rssi"] = wdata.get("avg_rssi", wdata.get("rssi_avg"))
                                        if m.get("last_rssi") is None:
                                            m["last_rssi"] = wdata.get("last_rssi")
                                        break

                            if not matched:
                                raw_nm = wdata.get("name", "")
                                wiu_markers[f"wiu_{wid_k}"] = {
                                    "id": f"WIU_{wid_k}",
                                    "wiu_id": wid_k,
                                    "elem_type": "wiu",
                                    "name": format_wiu_display_name(raw_nm, wid_k),
                                    "raw_label": raw_nm,
                                    "gps": (lat_v, lon_v),
                                    "packets": pkts,
                                    "last_packet_ts": float(wdata.get("last_time", 0.0)),
                                    "last_raw_hex": wdata.get("raw_hex", ""),
                                    "is_base": False,
                                    "channel": 1,
                                    "avg_rssi": wdata.get("avg_rssi", wdata.get("rssi_avg")),
                                    "last_rssi": wdata.get("last_rssi"),
                                }
                        except (ValueError, TypeError):
                            pass

        # Dynamically track lowest and highest average RSSI received so far
        for winfo in wiu_markers.values():
            r = winfo.get("avg_rssi")
            if r is None:
                r = winfo.get("last_rssi")
            if r is not None and winfo.get("packets", 0) > 0:
                try:
                    rf = float(r)
                    if self.min_avg_rssi_seen is None or rf < self.min_avg_rssi_seen:
                        self.min_avg_rssi_seen = rf
                    if self.max_avg_rssi_seen is None or rf > self.max_avg_rssi_seen:
                        self.max_avg_rssi_seen = rf
                except (ValueError, TypeError):
                    pass

        if isinstance(at_wius, dict):
            for wdata in at_wius.values():
                if isinstance(wdata, dict):
                    r = wdata.get("avg_rssi", wdata.get("rssi_avg", wdata.get("last_rssi")))
                    pkts = int(wdata.get("packets", wdata.get("packets_received", 0)))
                    if r is not None and pkts > 0:
                        try:
                            rf = float(r)
                            if self.min_avg_rssi_seen is None or rf < self.min_avg_rssi_seen:
                                self.min_avg_rssi_seen = rf
                            if self.max_avg_rssi_seen is None or rf > self.max_avg_rssi_seen:
                                self.max_avg_rssi_seen = rf
                        except (ValueError, TypeError):
                            pass

        self.last_all_points = all_layout_gps
        layout_hash = len(all_layout_gps) + len(wiu_markers)
        if self.fitted_layout_hash != layout_hash and all_layout_gps:
            self.auto_fit(all_layout_gps, vp_rect)
            self.fitted_layout_hash = layout_hash

        # Screen transform helper
        c_wx, c_wy = OSMTileMapManager.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        def latlon_to_screen(lat: float, lon: float) -> Tuple[float, float]:
            wx, wy = OSMTileMapManager.latlon_to_world_px(lat, lon, self.zoom)
            sx = (vp_w / 2.0) + (wx - c_wx)
            sy = vp_y + (vp_h / 2.0) + (wy - c_wy)
            return sx, sy

        # 1. Render Map Tiles clipped to viewport
        screen.set_clip(vp_rect)
        screen.fill((20, 26, 36))

        min_tx = int(math.floor((c_wx - vp_w / 2.0) / 256.0))
        max_tx = int(math.floor((c_wx + vp_w / 2.0) / 256.0))
        min_ty = int(math.floor((c_wy - vp_h / 2.0) / 256.0))
        max_ty = int(math.floor((c_wy + vp_h / 2.0) / 256.0))
        n_tiles = 2 ** self.zoom

        for tx in range(min_tx, max_tx + 1):
            for ty in range(min_ty, max_ty + 1):
                wrapped_tx = tx % n_tiles
                if ty < 0 or ty >= n_tiles:
                    continue
                dest_x = int((vp_w / 2.0) + (tx * 256.0 - c_wx))
                dest_y = int(vp_y + (vp_h / 2.0) + (ty * 256.0 - c_wy))
                tile_surf = self.map_manager.get_tile_surface(self.zoom, wrapped_tx, ty, layer=self.layer)
                if tile_surf:
                    screen.blit(tile_surf, (dest_x, dest_y))
                else:
                    pygame.draw.rect(screen, (28, 36, 48), (dest_x, dest_y, 256, 256), 1)

        # 2. Draw Light Gray Overlay area encompassing all layout elements with GPS
        if all_layout_gps:
            layout_screen_pts = [latlon_to_screen(lat, lon) for lat, lon in all_layout_gps]
            hull_pts = buffered_hull_2d(layout_screen_pts, buffer_px=38.0)
            draw_transparent_polygon(
                screen,
                color_rgba=(200, 212, 228, 48),
                points=hull_pts,
                border_color=(185, 200, 220, 140),
                border_width=2,
            )

        # 3. Draw Green Transparent Overlay area encompassing all objects with GPS that have ever received packets
        if active_gps_points:
            active_screen_pts = [latlon_to_screen(lat, lon) for lat, lon in active_gps_points]
            active_hull_pts = buffered_hull_2d(active_screen_pts, buffer_px=32.0)
            draw_transparent_polygon(
                screen,
                color_rgba=(45, 215, 95, 68),
                points=active_hull_pts,
                border_color=(35, 235, 95, 215),
                border_width=2,
            )

        # 4. Draw Layout Landmarks / Element Dots
        for lat, lon in all_layout_gps:
            sx, sy = latlon_to_screen(lat, lon)
            if -20 <= sx <= width + 20 and vp_y - 20 <= sy <= height + 20:
                pygame.draw.circle(screen, (26, 32, 42), (int(sx), int(sy)), 5)
                pygame.draw.circle(screen, (170, 190, 215), (int(sx), int(sy)), 3)

        # 5. Draw Plotted WIUs (Beacons, Pins, and Name Badges)
        mx, my = pygame.mouse.get_pos()
        hovered_item = None

        # Sort WIUs so active ones draw on top
        sorted_wius = sorted(wiu_markers.values(), key=lambda w: (w["packets"] > 0, w["packets"]))
        for winfo in sorted_wius:
            lat, lon = winfo["gps"]
            sx, sy = latlon_to_screen(lat, lon)
            is_active = (winfo["packets"] > 0)
            age = max(0.0, now - winfo["last_packet_ts"]) if winfo["last_packet_ts"] > 0 else 9999.0
            is_recent = is_active and (age < 20.0)

            # RSSI color scale: lowest avg RSSI received so far is light blue, highest is magenta
            rssi_val = winfo.get("avg_rssi")
            if rssi_val is None:
                rssi_val = winfo.get("last_rssi")
            rssi_col = rssi_to_coverage_color(rssi_val, self.min_avg_rssi_seen, self.max_avg_rssi_seen, is_active=is_active)

            # Hit test for hover tooltip
            if math.hypot(mx - sx, my - sy) <= 16:
                hovered_item = winfo

            if -60 <= sx <= width + 60 and vp_y - 60 <= sy <= height + 60:
                isx, isy = int(sx), int(sy)

                # Concentric circles effect with scaled-down pulsing frequency & compact size
                freq = packets_to_pulse_frequency(winfo["packets"])
                phase = (now * freq) % (2.0 * math.pi) if freq > 0 else 0.0

                if is_recent:
                    # Active & recent: compact concentric rings with calm, slow pulse
                    r1 = 7.0 + 1.0 * math.sin(phase)
                    r2 = 10.5 + 1.5 * math.sin(phase - 1.1)
                    prog = ((now * freq / (2.0 * math.pi)) + 0.35) % 1.0
                    r3 = 10.0 + prog * 4.5
                    fade = max(0.0, 1.0 - prog)
                    fade_col = (int(rssi_col[0] * fade), int(rssi_col[1] * fade), int(rssi_col[2] * fade))

                    # Concentric Ring 3 (outer delicate ripple)
                    if fade > 0.15:
                        pygame.draw.circle(screen, fade_col, (isx, isy), max(1, int(r3)), 1)
                    # Concentric Ring 2 (outer subtle pulse)
                    pygame.draw.circle(screen, rssi_col, (isx, isy), max(1, int(r2)), 1)
                    # Concentric Ring 1 (inner subtle pulse)
                    pygame.draw.circle(screen, rssi_col, (isx, isy), max(1, int(r1)), 1)
                    pin_col = (255, 255, 255)
                    border_col = rssi_col

                elif is_active:
                    # Active but idle (>20s since last packet): compact, calm concentric rings
                    r1 = 7.0 + 0.6 * math.sin(phase)
                    r2 = 10.5
                    dim_ring_col = (int(rssi_col[0] * 0.75), int(rssi_col[1] * 0.75), int(rssi_col[2] * 0.75))
                    # Concentric Ring 2
                    pygame.draw.circle(screen, dim_ring_col, (isx, isy), int(r2), 1)
                    # Concentric Ring 1
                    pygame.draw.circle(screen, rssi_col, (isx, isy), max(1, int(r1)), 1)
                    pin_col = (235, 245, 255)
                    border_col = rssi_col

                else:
                    # Standby / Inactive: single static compact ring
                    pygame.draw.circle(screen, (120, 135, 150), (isx, isy), 8, 1)
                    pin_col = (210, 220, 230)
                    border_col = (110, 125, 140)

                # Base / WIU Pin Circle (compact, unobtrusive)
                pygame.draw.circle(screen, (22, 28, 40), (isx, isy), 6)
                pygame.draw.circle(screen, rssi_col, (isx, isy), 4)
                pygame.draw.circle(screen, pin_col, (isx, isy), 1)

                # Station Caption: Display ONLY WIU ID
                wid = winfo.get("wiu_id")
                if wid is not None and str(wid).strip() and str(wid).strip() != "None":
                    caption_txt = str(wid).strip()
                elif winfo.get("is_base") and winfo.get("radio_id"):
                    caption_txt = str(winfo["radio_id"])
                else:
                    caption_txt = str(winfo["id"])

                t_surf = font_sm.render(caption_txt, True, (245, 250, 255))
                bw = t_surf.get_width() + 6
                bh = t_surf.get_height() + 2
                bx = isx - bw // 2
                by = isy + 8

                b_surf = pygame.Surface((bw, bh), pygame.SRCALPHA)
                b_surf.fill((16, 22, 32, 215))
                pygame.draw.rect(b_surf, border_col, (0, 0, bw, bh), 1, border_radius=3)
                b_surf.blit(t_surf, (3, 1))
                screen.blit(b_surf, (bx, by))

        self.hovered_wiu = hovered_item

        # 6. Map UI Chrome & Control Buttons
        self.buttons.clear()

        # Top-left Info Banner
        title_surf = font_md.render("WIU RF COVERAGE MAP", True, (0, 235, 255))
        stats_txt = f"Layout GPS: {len(all_layout_gps)}  |  Active RF Footprint: {len(active_gps_points)}  |  WIUs: {len(wiu_markers)}  |  Zoom: {self.zoom}x"
        stats_surf = font_sm.render(stats_txt, True, (215, 228, 245))
        info_w = max(title_surf.get_width(), stats_surf.get_width()) + 20
        info_h = 44
        info_surf = pygame.Surface((info_w, info_h), pygame.SRCALPHA)
        info_surf.fill((18, 24, 34, 230))
        pygame.draw.rect(info_surf, (45, 140, 235), (0, 0, info_w, info_h), 1, border_radius=6)
        info_surf.blit(title_surf, (10, 3))
        info_surf.blit(stats_surf, (10, 23))
        screen.blit(info_surf, (16, vp_y + 12))

        # Top-right Action Buttons
        meas_label = "Measure (D) [ON]" if self.measure_mode else "Measure (D)"
        ctrl_specs = [
            ("zoom_out", " - ", 36),
            ("zoom_in", " + ", 36),
            ("fit_all", "Fit All (F)", 84),
            ("toggle_layer", "Satellite (S)" if self.layer == "osm" else "Streets (S)", 98),
            ("toggle_measure", meas_label, 115 if self.measure_mode else 95),
        ]
        if self.measure_points:
            ctrl_specs.append(("clear_measure", "Clear (C)", 75))
        ctrl_specs.append(("close", "✕ Close (Esc)", 100))
        cur_rx = width - 16
        for b_name, b_text, bw in reversed(ctrl_specs):
            cur_rx -= bw
            rect = pygame.Rect(cur_rx, vp_y + 12, bw, 32)
            self.buttons[b_name] = rect
            is_hover = rect.collidepoint(mx, my)
            if b_name == "close":
                btn_bg = (180, 40, 40) if is_hover else (125, 30, 30)
            elif is_hover:
                btn_bg = (55, 90, 140)
            else:
                btn_bg = (28, 38, 54)
            pygame.draw.rect(screen, btn_bg, rect, border_radius=5)
            pygame.draw.rect(screen, (85, 125, 175), rect, 1, border_radius=5)
            b_lbl = font_sm_bold.render(b_text, True, (255, 255, 255))
            screen.blit(b_lbl, (rect.x + (bw - b_lbl.get_width()) // 2, rect.y + 7))
            cur_rx -= 8

        # Bottom-left Legend
        leg_w, leg_h = 360, 116
        leg_x, leg_y = 16, height - leg_h - 14
        leg_surf = pygame.Surface((leg_w, leg_h), pygame.SRCALPHA)
        leg_surf.fill((18, 24, 34, 235))
        pygame.draw.rect(leg_surf, (60, 80, 110), (0, 0, leg_w, leg_h), 1, border_radius=6)

        # Legend item 1: Light Gray
        pygame.draw.rect(leg_surf, (200, 212, 228), (10, 8, 16, 10), border_radius=2)
        pygame.draw.rect(leg_surf, (185, 200, 220), (10, 8, 16, 10), 1, border_radius=2)
        leg_surf.blit(font_sm.render("Layout Footprint (All GPS Elements)", True, (220, 230, 242)), (32, 6))

        # Legend item 2: Green
        pygame.draw.rect(leg_surf, (45, 215, 95), (10, 24, 16, 10), border_radius=2)
        pygame.draw.rect(leg_surf, (35, 235, 95), (10, 24, 16, 10), 1, border_radius=2)
        leg_surf.blit(font_sm.render("Active RF Coverage (Packets Received)", True, (135, 255, 170)), (32, 22))

        # Legend item 3: Concentric Circles / Station
        pygame.draw.circle(leg_surf, (100, 205, 255), (18, 44), 6, 1)
        pygame.draw.circle(leg_surf, (255, 20, 180), (18, 44), 4)
        pygame.draw.circle(leg_surf, (255, 255, 255), (18, 44), 1)
        leg_surf.blit(font_sm.render("WIU Station Pins (Captions: WIU IDs)", True, (215, 235, 255)), (32, 38))

        # Legend item 4: RSSI Color Scale gradient bar
        leg_surf.blit(font_sm_bold.render("Average RSSI Signal Strength Scale:", True, (235, 245, 255)), (10, 58))
        # Draw gradient bar (width 220 px, height 8 px)
        grad_x, grad_y, grad_w, grad_h = 10, 76, 220, 8
        for gx in range(grad_w):
            gt = gx / float(grad_w - 1)
            gr = int(100 + gt * (255 - 100))
            gg = int(205 + gt * (20 - 205))
            gb = int(255 + gt * (180 - 255))
            pygame.draw.line(leg_surf, (gr, gg, gb), (grad_x + gx, grad_y), (grad_x + gx, grad_y + grad_h))
        pygame.draw.rect(leg_surf, (100, 130, 160), (grad_x, grad_y, grad_w, grad_h), 1)

        # Labels for gradient bar showing lowest to highest received so far
        low_txt = f"Lowest: {self.min_avg_rssi_seen:.1f} dBm" if self.min_avg_rssi_seen is not None else "Lowest (Light Blue)"
        high_txt = f"Highest: {self.max_avg_rssi_seen:.1f} dBm" if self.max_avg_rssi_seen is not None else "Highest (Magenta)"
        lbl_low = font_sm.render(low_txt, True, (100, 205, 255))
        lbl_hi = font_sm.render(high_txt, True, (255, 50, 190))
        leg_surf.blit(lbl_low, (10, 88))
        leg_surf.blit(lbl_hi, (grad_x + grad_w - lbl_hi.get_width(), 88))
        screen.blit(leg_surf, (leg_x, leg_y))

        # 7. Hover Tooltip Details Card
        if self.hovered_wiu:
            w = self.hovered_wiu
            age_s = f"{max(0.0, now - w['last_packet_ts']):.1f}s ago" if w['last_packet_ts'] > 0 else "Never"
            rows = [
                f"[STATION] {w['name']}",
                f"WIU ID: {w['wiu_id'] or 'None'}  |  Type: {w['elem_type'].upper()}",
                f"Element ID: {w['id']}  |  Channel: {w['channel']}",
                f"GPS: {w['gps'][0]:.6f}, {w['gps'][1]:.6f}",
                f"Packets Rx: {w['packets']}  |  Last Seen: {age_s}",
            ]
            avg_r = w.get("avg_rssi")
            last_r = w.get("last_rssi")
            if avg_r is not None:
                try:
                    rssi_line = f"Average RSSI: {float(avg_r):.1f} dBm"
                except (ValueError, TypeError):
                    rssi_line = f"Average RSSI: {avg_r} dBm"
                if last_r is not None:
                    try:
                        rssi_line += f"  (Last: {float(last_r):.1f} dBm)"
                    except (ValueError, TypeError):
                        pass
                rows.append(rssi_line)
            elif last_r is not None:
                try:
                    rows.append(f"RSSI: {float(last_r):.1f} dBm")
                except (ValueError, TypeError):
                    rows.append(f"RSSI: {last_r} dBm")
            else:
                rows.append("RSSI: No RF data")

            if w.get("last_raw_hex"):
                rows.append(f"Last Hex: {w['last_raw_hex'][:32]}...")

            tw = max(font_sm.size(r)[0] for r in rows) + 24
            th = len(rows) * 18 + 12
            tx = min(width - tw - 16, mx + 16)
            ty = max(vp_y + 12, min(height - th - 16, my - th // 2))

            hov_rssi_col = rssi_to_coverage_color(w.get("avg_rssi", w.get("last_rssi")), self.min_avg_rssi_seen, self.max_avg_rssi_seen, is_active=(w["packets"] > 0))
            t_box = pygame.Surface((tw, th), pygame.SRCALPHA)
            t_box.fill((16, 22, 32, 245))
            pygame.draw.rect(t_box, hov_rssi_col, (0, 0, tw, th), 1, border_radius=6)
            for i, r in enumerate(rows):
                if i == 0:
                    col = (0, 235, 255)
                elif "Average RSSI:" in r or "RSSI:" in r:
                    col = hov_rssi_col
                elif "Packets Rx" in r:
                    col = (120, 255, 160)
                else:
                    col = (225, 235, 248)
                t_box.blit(font_sm_bold.render(r, True, col) if (i == 0 or "Average RSSI:" in r) else font_sm.render(r, True, col), (12, 6 + i * 18))
            screen.blit(t_box, (tx, ty))

        # Compute snapping for distance measurement tool
        cur_wx = c_wx + (mx - vp_w / 2.0)
        cur_wy = c_wy + (my - (vp_y + vp_h / 2.0))
        cur_lat, cur_lon = OSMTileMapManager.world_px_to_latlon(cur_wx, cur_wy, self.zoom)

        snap_pt, snap_name = None, None
        for winfo in wiu_markers.values():
            wlat, wlon = winfo["gps"]
            wsx, wsy = latlon_to_screen(wlat, wlon)
            if math.hypot(mx - wsx, my - wsy) <= 20:
                snap_pt = (wlat, wlon)
                snap_name = winfo["name"]
                break
        if not snap_pt:
            for elat, elon in all_layout_gps:
                esx, esy = latlon_to_screen(elat, elon)
                if math.hypot(mx - esx, my - esy) <= 16:
                    snap_pt = (elat, elon)
                    snap_name = "Track Landmark"
                    break

        if snap_pt:
            self.measure_hover = {"gps": snap_pt, "name": snap_name, "is_snapped": True}
        else:
            self.measure_hover = {"gps": (cur_lat, cur_lon), "name": f"{cur_lat:.5f}, {cur_lon:.5f}", "is_snapped": False}

        # 8. Draw Distance Measurement Polylines, Pins, and Live Readout
        total_measured_miles = 0.0
        if len(self.measure_points) >= 1:
            m_screen_pts = [latlon_to_screen(p["gps"][0], p["gps"][1]) for p in self.measure_points]
            for i in range(len(m_screen_pts) - 1):
                p1_s = m_screen_pts[i]
                p2_s = m_screen_pts[i + 1]
                seg_mi = haversine_distance_miles(self.measure_points[i]["gps"], self.measure_points[i + 1]["gps"])
                total_measured_miles += seg_mi
                seg_ft = seg_mi * 5280.0

                pygame.draw.line(screen, (10, 15, 25), p1_s, p2_s, 6)
                pygame.draw.line(screen, (255, 215, 30), p1_s, p2_s, 3)

                seg_lbl = f"{seg_mi:.2f} mi ({int(seg_ft):,} ft)" if seg_mi >= 0.2 else f"{int(seg_ft):,} ft ({seg_mi:.2f} mi)"
                lbl_surf = font_sm_bold.render(seg_lbl, True, (255, 245, 175))
                mid_x = (p1_s[0] + p2_s[0]) / 2.0
                mid_y = (p1_s[1] + p2_s[1]) / 2.0
                tag_w, tag_h = lbl_surf.get_width() + 10, lbl_surf.get_height() + 4
                tag_surf = pygame.Surface((tag_w, tag_h), pygame.SRCALPHA)
                tag_surf.fill((16, 22, 32, 230))
                pygame.draw.rect(tag_surf, (255, 210, 40), (0, 0, tag_w, tag_h), 1, border_radius=4)
                tag_surf.blit(lbl_surf, (5, 2))
                screen.blit(tag_surf, (int(mid_x - tag_w / 2), int(mid_y - tag_h / 2)))

            for i, p in enumerate(self.measure_points):
                sx, sy = m_screen_pts[i]
                isx, isy = int(sx), int(sy)
                pygame.draw.circle(screen, (20, 26, 36), (isx, isy), 11)
                pygame.draw.circle(screen, (255, 215, 30), (isx, isy), 9)
                pygame.draw.circle(screen, (255, 255, 255), (isx, isy), 4)
                num_s = font_sm_bold.render(str(i + 1), True, (255, 245, 180))
                screen.blit(num_s, (isx + 12, isy - 9))

            if self.measure_mode and self.measure_hover and vp_rect.collidepoint(mx, my):
                last_pt = self.measure_points[-1]["gps"]
                hov_pt = self.measure_hover["gps"]
                p_last_s = m_screen_pts[-1]
                p_hov_s = latlon_to_screen(hov_pt[0], hov_pt[1])

                hov_mi = haversine_distance_miles(last_pt, hov_pt)
                hov_ft = hov_mi * 5280.0
                cumul_mi = total_measured_miles + hov_mi

                pygame.draw.line(screen, (255, 175, 40), p_last_s, p_hov_s, 2)
                pygame.draw.circle(screen, (255, 220, 60), (int(p_hov_s[0]), int(p_hov_s[1])), 7, 2)

                deg = calculate_bearing_degrees(last_pt, hov_pt)
                comp = bearing_to_compass(deg)
                preview_txt = f"{hov_mi:.2f} mi ({int(hov_ft):,} ft) | Total: {cumul_mi:.2f} mi | {comp} ({deg:.0f}°)"
                ht_s = font_sm_bold.render(preview_txt, True, (255, 250, 220))
                hw, hh = ht_s.get_width() + 14, ht_s.get_height() + 6
                h_box = pygame.Surface((hw, hh), pygame.SRCALPHA)
                h_box.fill((20, 26, 38, 235))
                pygame.draw.rect(h_box, (255, 205, 50), (0, 0, hw, hh), 1, border_radius=4)
                h_box.blit(ht_s, (7, 3))
                hbx = min(width - hw - 10, int(p_hov_s[0] + 14))
                hby = max(vp_y + 10, min(height - hh - 10, int(p_hov_s[1] - hh // 2)))
                screen.blit(h_box, (hbx, hby))

            # Floating Measurement Summary Card
            tot_ft = total_measured_miles * 5280.0
            tot_km = total_measured_miles * 1.609344
            p_start_name = self.measure_points[0].get("name", "Point 1")
            p_end_name = self.measure_points[-1].get("name", f"Point {len(self.measure_points)}")

            card_lines = [
                f"MEASURED DISTANCE: {total_measured_miles:.2f} miles",
                f"  Feet: {int(tot_ft):,} ft  |  Metric: {tot_km:.2f} km",
                f"  From: {p_start_name}",
                f"  To:   {p_end_name}",
            ]
            if len(self.measure_points) >= 2:
                init_deg = calculate_bearing_degrees(self.measure_points[0]["gps"], self.measure_points[-1]["gps"])
                card_lines.append(f"  Heading: {bearing_to_compass(init_deg)} ({init_deg:.0f}°)  |  Segments: {len(self.measure_points) - 1}")
            card_lines.append("  [Click map/WIU to add points | 'C' Clear | 'D' Toggle]")

            card_w = max(font_sm.size(cl)[0] for cl in card_lines) + 24
            card_h = len(card_lines) * 17 + 10
            card_x = 16
            card_y = vp_y + 64

            card_box = pygame.Surface((card_w, card_h), pygame.SRCALPHA)
            card_box.fill((18, 24, 36, 235))
            pygame.draw.rect(card_box, (255, 215, 40), (0, 0, card_w, card_h), 1, border_radius=6)
            for li, ltext in enumerate(card_lines):
                lcol = (255, 215, 40) if li == 0 else ((255, 180, 50) if li == len(card_lines) - 1 else (230, 240, 255))
                font_to_use = font_sm_bold if (li == 0 or li == len(card_lines) - 1) else font_sm
                card_box.blit(font_to_use.render(ltext, True, lcol), (12, 5 + li * 17))
            screen.blit(card_box, (card_x, card_y))

        elif self.measure_mode and self.measure_hover and vp_rect.collidepoint(mx, my):
            hov_pt = self.measure_hover["gps"]
            p_hov_s = latlon_to_screen(hov_pt[0], hov_pt[1])
            pygame.draw.circle(screen, (255, 215, 30), (int(p_hov_s[0]), int(p_hov_s[1])), 8, 2)
            first_txt = f"Click to set measure start point ({self.measure_hover['name']})"
            ft_s = font_sm_bold.render(first_txt, True, (255, 245, 180))
            fw, fh = ft_s.get_width() + 12, ft_s.get_height() + 6
            f_box = pygame.Surface((fw, fh), pygame.SRCALPHA)
            f_box.fill((18, 24, 34, 230))
            pygame.draw.rect(f_box, (255, 215, 30), (0, 0, fw, fh), 1, border_radius=4)
            f_box.blit(ft_s, (6, 3))
            screen.blit(f_box, (min(width - fw - 10, int(p_hov_s[0] + 12)), max(vp_y + 10, int(p_hov_s[1] - fh // 2))))

        # 9. Visual Map Scale Bar (Bottom-Right)
        m_per_px = 156543.03392 * math.cos(math.radians(self.center_lat)) / (2 ** self.zoom)
        bar_px, bar_label = self._get_scale_bar_info(m_per_px)
        scale_w = bar_px + 32
        scale_h = 32
        scale_x = width - scale_w - 16
        scale_y = height - scale_h - 14

        scale_surf = pygame.Surface((scale_w, scale_h), pygame.SRCALPHA)
        scale_surf.fill((18, 24, 34, 225))
        pygame.draw.rect(scale_surf, (60, 80, 110), (0, 0, scale_w, scale_h), 1, border_radius=5)

        lx0 = 16
        lx1 = 16 + bar_px
        ly = 20
        pygame.draw.line(scale_surf, (220, 235, 255), (lx0, ly), (lx1, ly), 2)
        pygame.draw.line(scale_surf, (220, 235, 255), (lx0, ly - 5), (lx0, ly + 5), 2)
        pygame.draw.line(scale_surf, (220, 235, 255), (lx1, ly - 5), (lx1, ly + 5), 2)

        lbl_s = font_sm_bold.render(bar_label, True, (220, 235, 255))
        scale_surf.blit(lbl_s, (lx0 + (bar_px - lbl_s.get_width()) // 2, 4))
        screen.blit(scale_surf, (scale_x, scale_y))

        screen.set_clip(None)



# =====================================================================
# NON-BLOCKING MULTICAST RECEIVER
# =====================================================================

class ChunkAssembler:
    """Reassembles binary compressed datagram chunks into complete frames."""
    def __init__(self, ttl_sec: float = 5.0, dedupe_len: int = 256):
        self.ttl_sec = ttl_sec
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._recent_completed = deque(maxlen=dedupe_len)
        self._recent_completed_set: set = set()

    def process_datagram(self, datagram: bytes) -> Optional[Tuple[bytes, bytes]]:
        now = time.time()
        # Clean up stale incomplete frames older than ttl_sec
        stale = [tid for tid, entry in self._pending.items() if now - entry["created_at"] > self.ttl_sec]
        for tid in stale:
            del self._pending[tid]

        if len(datagram) < CHUNK_HEADER_SIZE:
            return None

        magic = datagram[:4]
        if magic not in (CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_LZ4):
            return None

        magic, transfer_id, total_size, chunk_idx, total_chunks = struct.unpack(
            CHUNK_HEADER_FMT, datagram[:CHUNK_HEADER_SIZE]
        )
        payload_chunk = datagram[CHUNK_HEADER_SIZE:]

        # Deduplicate already completed transfers
        if transfer_id in self._recent_completed_set:
            return None

        if total_chunks <= 1:
            self._mark_completed(transfer_id)
            return magic, payload_chunk

        if transfer_id not in self._pending:
            self._pending[transfer_id] = {
                "magic": magic,
                "total_size": total_size,
                "total_chunks": total_chunks,
                "chunks": {},
                "created_at": now,
            }

        entry = self._pending[transfer_id]
        entry["chunks"][chunk_idx] = payload_chunk

        if len(entry["chunks"]) == entry["total_chunks"]:
            full_payload = b"".join(entry["chunks"][i] for i in range(entry["total_chunks"]))
            del self._pending[transfer_id]
            self._mark_completed(transfer_id)
            return entry["magic"], full_payload

        return None

    def _mark_completed(self, transfer_id: int):
        if len(self._recent_completed) == self._recent_completed.maxlen:
            old = self._recent_completed.popleft()
            self._recent_completed_set.discard(old)
        self._recent_completed.append(transfer_id)
        self._recent_completed_set.add(transfer_id)


class MulticastReceiver:
    def __init__(self, mcast_group: str, mcast_port: int, bind_ip: Optional[str] = None, skip_nic_probe: bool = False):
        self.mcast_group = mcast_group
        self.mcast_port = mcast_port
        self.bind_ip = bind_ip
        self.assembler = ChunkAssembler()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except AttributeError:
            pass
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
        except (AttributeError, OSError):
            pass
        self.sock.bind(("", self.mcast_port))

        local_only = bool(
            skip_nic_probe
            or int(self.mcast_port or 0) <= 0
            or self.mcast_group in ("127.0.0.1", "localhost")
            or self.bind_ip in ("127.0.0.1", "localhost")
        )
        if not local_only:
            # Join INADDR_ANY (0.0.0.0) safely with standard 8-byte struct ip_mreq (two 4-byte IPv4 in_addr)
            try:
                mreq_any = socket.inet_aton(self.mcast_group) + socket.inet_aton("0.0.0.0")
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq_any)
            except OSError:
                pass

            # Join loopback
            try:
                mreq_loop = socket.inet_aton(self.mcast_group) + socket.inet_aton("127.0.0.1")
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq_loop)
            except OSError:
                pass

            # Join discovered active interfaces
            for ip in self._discover_interfaces():
                self.join_interface(ip)

        if self.bind_ip:
            self.join_interface(self.bind_ip)

        self.sock.setblocking(False)
        self._sock_finalizer = weakref.finalize(self, lambda s: s.close() if s else None, self.sock)

    def _discover_interfaces(self) -> List[str]:
        ips = []
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        for probe_dest in [("8.8.8.8", 80), ("1.1.1.1", 80), ("192.168.1.1", 80)]:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.connect(probe_dest)
                    pip = probe.getsockname()[0]
                    if pip and not pip.startswith("127.") and pip not in ips:
                        ips.append(pip)
            except Exception:
                pass
        return ips

    def join_interface(self, ip_str: str):
        if not ip_str:
            return
        try:
            mreq = socket.inet_aton(self.mcast_group) + socket.inet_aton(ip_str)
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            pass

    def poll_packets(self) -> List[dict]:
        states: List[dict] = []
        while True:
            ready, _, _ = select.select([self.sock], [], [], 0.0)
            if not ready:
                break
            try:
                data, _ = self.sock.recvfrom(65535)
            except OSError:
                break

            result = self.assembler.process_datagram(data)
            if result is not None:
                magic, full_payload = result
                try:
                    if magic == CHUNK_MAGIC_LZ4 and lz4_frame is not None:
                        decomp = lz4_frame.decompress(full_payload)
                    else:
                        decomp = zlib.decompress(full_payload)
                    state = json.loads(decomp.decode("utf-8"))
                    states.append(state)
                except Exception:
                    pass
            else:
                # Fallback for uncompressed direct JSON datagrams
                try:
                    state = json.loads(data.decode("utf-8"))
                    states.append(state)
                except Exception:
                    pass
        return states

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# =====================================================================
# SECURE CHAT FORMATTING, SAFE REGEX & PERSISTENT IDENTITY STORE
# =====================================================================

CHAT_COLOR_MAP: Dict[str, Tuple[int, int, int]] = {
    "red": (255, 95, 95),
    "green": (90, 245, 135),
    "blue": (100, 185, 255),
    "yellow": (255, 230, 95),
    "cyan": (80, 240, 255),
    "magenta": (255, 120, 240),
    "orange": (255, 165, 70),
    "white": (245, 248, 255),
    "pink": (255, 155, 205),
    "gray": (165, 175, 190),
    "grey": (165, 175, 190),
}

CHAT_COLOR_CYCLE: List[str] = ["cyan", "yellow", "green", "orange", "red", "magenta", "blue", "white"]
MAX_CHAT_REGEX_LEN = 128
CHAT_PERMANENT_NOTICE = "Foamer Chat: Messages are not private, are logged by the Banc and moderated by Banc's owner"


def compile_safe_chat_regex(pattern: str):
    """Compiles a user regex safely with length cap to prevent ReDoS or crashes."""
    if not pattern or not isinstance(pattern, str):
        return None
    pat = pattern.strip()
    if not pat or len(pat) > MAX_CHAT_REGEX_LEN:
        return None
    try:
        return re.compile(pat, re.IGNORECASE)
    except re.error:
        return None


def strip_chat_formatting(text: str) -> str:
    """Strips basic bold, italic, underline, and color markup tags from chat text."""
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\[/?(?:b|i|u|color(?:=[a-zA-Z]+)?|red|green|blue|yellow|cyan|magenta|orange|white|pink|gray|grey)\]", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"__(.+?)__", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^\*]+?)\*(?!\*)", r"\1", s)
    return s


def parse_chat_formatted_spans(
    text: str,
    default_color: Tuple[int, int, int] = (225, 235, 248),
) -> List[Dict[str, Any]]:
    """
    Parses basic chat formatting into styled spans:
      - Bold: **text** or [b]text[/b]
      - Italic: *text* or [i]text[/i]
      - Underscore/Underline: __text__ or [u]text[/u]
      - Simple colors: [red]text[/red], [color=green]text[/color], or [cyan]text
    Returns list of dicts: {"text": str, "bold": bool, "italic": bool, "underline": bool, "color": (R, G, B)}
    """
    if not text:
        return []
    src = str(text)
    token_re = re.compile(
        r"(\[/?(?:b|i|u|color(?:=[a-zA-Z]+)?|red|green|blue|yellow|cyan|magenta|orange|white|pink|gray|grey)\]"
        r"|\*\*[^\*]+?\*\*"
        r"|__[^_]+?__"
        r"|(?<!\*)\*[^\*]+?\*(?!\*))",
        re.IGNORECASE,
    )
    spans: List[Dict[str, Any]] = []
    bold = False
    italic = False
    underline = False
    color_stack: List[Tuple[int, int, int]] = [default_color]

    def _emit(chunk: str, b: bool, it: bool, un: bool, col: Tuple[int, int, int]):
        if not chunk:
            return
        if spans and spans[-1]["bold"] == b and spans[-1]["italic"] == it and spans[-1]["underline"] == un and spans[-1]["color"] == col:
            spans[-1]["text"] += chunk
        else:
            spans.append({
                "text": chunk,
                "bold": b,
                "italic": it,
                "underline": un,
                "color": col,
            })

    pos = 0
    for m in token_re.finditer(src):
        if m.start() > pos:
            _emit(src[pos:m.start()], bold, italic, underline, color_stack[-1])
        tok = m.group(0)
        tl = tok.lower()
        if tl == "[b]":
            bold = True
        elif tl == "[/b]":
            bold = False
        elif tl == "[i]":
            italic = True
        elif tl == "[/i]":
            italic = False
        elif tl == "[u]":
            underline = True
        elif tl == "[/u]":
            underline = False
        elif tl.startswith("[color=") and tl.endswith("]"):
            cname = tl[7:-1].strip()
            if cname in CHAT_COLOR_MAP:
                color_stack.append(CHAT_COLOR_MAP[cname])
        elif tl in ("[/color]",) or (tl.startswith("[/") and tl[2:-1] in CHAT_COLOR_MAP):
            if len(color_stack) > 1:
                color_stack.pop()
            else:
                color_stack[-1] = default_color
        elif tl.startswith("[") and tl.endswith("]") and tl[1:-1] in CHAT_COLOR_MAP:
            color_stack.append(CHAT_COLOR_MAP[tl[1:-1]])
        elif tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            _emit(tok[2:-2], True, italic, underline, color_stack[-1])
        elif tok.startswith("__") and tok.endswith("__") and len(tok) > 4:
            _emit(tok[2:-2], bold, italic, True, color_stack[-1])
        elif tok.startswith("*") and tok.endswith("*") and len(tok) > 2:
            _emit(tok[1:-1], bold, True, underline, color_stack[-1])
        else:
            _emit(tok, bold, italic, underline, color_stack[-1])
        pos = m.end()

    if pos < len(src):
        _emit(src[pos:], bold, italic, underline, color_stack[-1])
    return spans


class ChatIdentityStore:
    """
    Persistent local store for associating:
      1. The user's own identity with their friendly name (self_identity <-> self_name)
      2. Incoming identities with user-assigned friendly names (contacts: identity -> name)
    Survives restarts of both the Engine and Viewer. Never leaks into layout files or network packets.
    """
    def __init__(self, filepath: str = ".apexbos_chat_identities.json"):
        self.filepath = filepath
        self.self_identity: str = ""
        self.self_name: str = ""
        self.contacts: Dict[str, str] = {}
        self.load()

    def load(self):
        if not os.path.exists(self.filepath):
            return
        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw_id = data.get("self_identity") or ""
                self.self_identity = mosfet_client.sanitize_chat_identity(raw_id) if raw_id else ""
                self.self_name = mosfet_client.sanitize_chat_text(data.get("self_name") or "", max_len=64)
                raw_contacts = data.get("contacts")
                if isinstance(raw_contacts, dict):
                    clean_c: Dict[str, str] = {}
                    for k, v in raw_contacts.items():
                        ck = mosfet_client.sanitize_chat_identity(k)
                        cv = mosfet_client.sanitize_chat_text(v, max_len=64)
                        if ck and cv:
                            clean_c[ck] = cv
                    self.contacts = clean_c
        except Exception:
            pass

    def save(self):
        try:
            payload = {
                "self_identity": self.self_identity,
                "self_name": self.self_name,
                "contacts": dict(self.contacts),
            }
            tmp_path = self.filepath + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.filepath)
        except Exception:
            pass

    def set_self_identity_name(self, identity: str, name: str, persist: bool = True):
        self.self_identity = mosfet_client.sanitize_chat_identity(identity) if identity and str(identity).strip() else ""
        self.self_name = mosfet_client.sanitize_chat_text(name, max_len=64) if name and str(name).strip() else ""
        if self.self_identity and self.self_name:
            self.contacts[self.self_identity] = self.self_name
        if persist:
            self.save()

    def assign_contact_name(self, identity: str, name: str, persist: bool = True):
        cid = mosfet_client.sanitize_chat_identity(identity)
        if not cid:
            return
        cname = mosfet_client.sanitize_chat_text(name, max_len=64) if name else ""
        if cname:
            self.contacts[cid] = cname
        else:
            self.contacts.pop(cid, None)
        if persist:
            self.save()

    def resolve_display_name(self, identity: str) -> str:
        """Returns the local friendly name for an identity if assigned, otherwise the identity itself."""
        if not identity:
            return "Unknown"
        cid = str(identity).strip()
        for k, v in self.contacts.items():
            if k.lower() == cid.lower() and v:
                return v
        if self.self_identity and cid.lower() == self.self_identity.lower() and self.self_name:
            return self.self_name
        return cid

    def replace_identities_with_names_in_text(self, text: str) -> str:
        """Replaces @<identity> and @identity in incoming message text with @<assigned_name> for Viewer display."""
        if not text:
            return ""
        out = str(text)

        def _repl_angle(m):
            token = m.group(1).strip()
            disp = self.resolve_display_name(token)
            return f"@{disp}"

        out = re.sub(r"@<([^>]{1,64})>", _repl_angle, out)

        def _repl_word(m):
            prefix = m.group(1)
            token = m.group(2).strip()
            disp = self.resolve_display_name(token)
            return f"{prefix}@{disp}"

        out = re.sub(r"(^|\s)@([A-Za-z0-9_\.\-]{1,64})", _repl_word, out)
        return out

    def convert_names_to_identities_in_text(self, text: str) -> Tuple[str, List[str]]:
        """Converts any @<name> or @name in outgoing text into @identity so names are never sent in the open."""
        clean = mosfet_client.sanitize_chat_text(text)
        if not clean:
            return "", []
        name_to_id: Dict[str, str] = {}
        for ident, nm in self.contacts.items():
            if ident and nm:
                name_to_id[nm.lower()] = ident
                name_to_id[ident.lower()] = ident
        if self.self_name and self.self_identity:
            name_to_id[self.self_name.lower()] = self.self_identity
            name_to_id[self.self_identity.lower()] = self.self_identity

        targets: List[str] = []

        def _add_t(ident_val: str):
            iv = mosfet_client.sanitize_chat_identity(ident_val)
            if iv and iv not in targets:
                targets.append(iv)

        def _repl_angle(m):
            tok = m.group(1).strip()
            resolved = name_to_id.get(tok.lower(), mosfet_client.sanitize_chat_identity(tok))
            if resolved:
                _add_t(resolved)
                return f"@{resolved}"
            return m.group(0)

        converted = re.sub(r"@<([^>]{1,64})>", _repl_angle, clean)

        for nm_lower in sorted(name_to_id.keys(), key=len, reverse=True):
            if " " in nm_lower:
                ident_val = name_to_id[nm_lower]
                pat = re.compile(r"(^|\s)@" + re.escape(nm_lower) + r"(?=\s|$|[.,!?;:])", re.IGNORECASE)
                def _make_sub(iv):
                    def _sub(m):
                        _add_t(iv)
                        return f"{m.group(1)}@{iv}"
                    return _sub
                converted = pat.sub(_make_sub(ident_val), converted)

        def _repl_word(m):
            prefix = m.group(1)
            tok = m.group(2).strip()
            resolved = name_to_id.get(tok.lower(), mosfet_client.sanitize_chat_identity(tok))
            if resolved:
                _add_t(resolved)
                return f"{prefix}@{resolved}"
            return m.group(0)

        converted = re.sub(r"(^|\s)@([A-Za-z0-9_\.\-]{1,64})", _repl_word, converted)
        for m_id in mosfet_client.extract_chat_mentions(converted):
            _add_t(m_id)
        return converted, targets


# =====================================================================
# PYGAME DISPATCHER RENDER ENGINE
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


class DispatcherPygameRenderer:
    def __init__(
        self,
        mcast_group: str = DEFAULT_MCAST_GROUP,
        mcast_port: int = DEFAULT_MCAST_PORT,
        engine_host: str = DEFAULT_ENGINE_HOST,
        engine_port: int = DEFAULT_ENGINE_PORT,
        stale_timeout_sec: float = 15.0,
        bind_ip: Optional[str] = None,
        banc_config: Optional[str] = None,
        start_splash: bool = True,
        start_network: bool = True,
    ):
        self._start_splash = bool(start_splash)
        self._start_network = bool(start_network)
        pygame.init()
        pygame.display.set_caption(f"Railroad Dispatcher Display Engine {VERSION} (Copyright by AB - MIT License)")
        self.width = 1520
        self.height = 940
        self.screen = pygame.display.set_mode((self.width, self.height), pygame.RESIZABLE)
        self.clock = pygame.time.Clock()

        self.font_sm_thin = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 12, bold=False))
        self.font_sm = self.font_sm_thin
        self.font_sm_bold = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 12, bold=True))
        self.font_md = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 13, bold=True))
        self.font_lg = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 17, bold=True))
        self.font_xl = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 24, bold=True))
        self.font_splash_thanks = _CachedFont(pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", 15, bold=False))
        self._elem_label_font_cache: Dict[Tuple[int, bool], Any] = {}
        self._panel_bg_cache: Dict[tuple, pygame.Surface] = {}
        self._telem_scratch_surfs: Dict[str, Tuple[Tuple[int, int], pygame.Surface]] = {}
        self._grid_cache_key: Optional[tuple] = None
        self._grid_cache_surf: Optional[pygame.Surface] = None
        self._wiu_panel_last_wdata_src: Dict[str, Tuple[int, int]] = {}
        self._wiu_panel_last_winfo_src: Dict[str, int] = {}
        self._ctc_panel_last_src: Dict[str, tuple] = {}
        self._tl_filter_cache: Optional[Tuple[tuple, Tuple[List[dict], str, bool]]] = None

        self.zoom: float = 1.0
        self.min_zoom: float = 0.35 / 20.0  # 20x more zoom out capability (0.0175)
        self.max_zoom: float = 4.0
        self.cam_x: float = 55.0
        self.cam_y: float = 75.0
        self.has_centered_on_layout: bool = False
        self.last_centered_layout_fname: Optional[str] = None
        self.is_panning: bool = False
        self.pan_start_mouse: Tuple[int, int] = (0, 0)
        self.pan_start_cam: Tuple[float, float] = (0.0, 0.0)

        # Global Display Toggles & Operating Mode
        self.show_labels: bool = True
        self.show_inferred_trains: bool = True
        # Operating mode: False = Simple Monitoring (default, fast display & train detection);
        #                 True  = WIU/CTC Detection & Research (panels, bit analysis, observed trains/signals).
        self.research_mode: bool = False

        # Train Assignment Dialog state
        self.train_assign_active: bool = False
        self.train_assign_trn_key: Optional[str] = None
        self.train_assign_active_field: str = "assigned_id"
        self.train_assign_buffers: Dict[str, str] = {"assigned_id": "", "assigned_name": ""}
        # Observed Train Monitor Modal + Creator-style Track Element Picker state
        self.obs_train_modal_active: bool = False
        self.obs_train_edit_obs_id: Optional[str] = None
        self.obs_train_picking_track: bool = True
        self.obs_train_active_field: str = "name"  # "name" or "track_id"
        self.obs_train_buffers: Dict[str, str] = {"name": "", "track_id": "", "direction": "E"}
        self.obs_train_modal_pos: Optional[Tuple[int, int]] = None
        self.obs_train_modal_dragging: bool = False
        self.obs_train_modal_drag_offset: Tuple[int, int] = (0, 0)
        self.obs_train_modal_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.obs_train_btn_rects: Dict[str, pygame.Rect] = {}
        self.obs_train_dir_rects: Dict[str, pygame.Rect] = {}
        self.obs_train_selected_id: Optional[str] = None
        # Observed Signal Aspect Modal (single head using Signal.position: top/middle/bottom) + Canvas Picker
        self.obs_sig_modal_active: bool = False
        self.obs_sig_obs_id: Optional[str] = None
        self.obs_sig_train_name: str = ""
        self.obs_sig_is_update: bool = False
        self.obs_sig_picking_signal: bool = True
        self.obs_sig_signal_id: str = ""
        self.obs_sig_position: str = "top"
        self.obs_sig_aspect: str = "gr"
        self.obs_sig_history_preview: List[str] = []
        self.obs_sig_modal_pos: Optional[Tuple[int, int]] = None
        self.obs_sig_modal_dragging: bool = False
        self.obs_sig_modal_drag_offset: Tuple[int, int] = (0, 0)
        self.obs_sig_modal_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.obs_sig_btn_rects: Dict[str, pygame.Rect] = {}
        self.obs_sig_lamp_rects: Dict[str, pygame.Rect] = {}
        self.hovered_discovery_target: Optional[dict] = None
        self._train_scroller_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self._train_scroller_del_rects: List[Tuple[pygame.Rect, str]] = []
        self.train_board_scroll_offset: int = 0
        self.train_board_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.train_board_btn_rects: Dict[str, pygame.Rect] = {}
        self.train_board_sort_rects: List[Tuple[pygame.Rect, str]] = []
        self.train_board_sort_col: Optional[str] = None
        self.train_board_sort_desc: bool = False
        self.train_board_avail_rows: int = 8
        self.train_board_total_items: int = 0
        self.hovered_train: Optional[dict] = None
        self.hovered_train_rect: Optional[pygame.Rect] = None
        self.hovered_wiu_row: Optional[dict] = None
        self.hovered_wiu_row_rect: Optional[pygame.Rect] = None
        self.wiu_table_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self.wiu_scroll_offset: int = 0
        self.addr_table_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.addr_table_btn_rects: Dict[str, pygame.Rect] = {}
        self.addr_table_avail_rows: int = 10
        self.addr_table_total_items: int = 0
        self.last_scrolled_panel: str = "packet_scroller" 
        self.wiu_sort_by: str = "wiu"  # "wiu", "rssi", "pkts" (default to WIU ids)
        self.wiu_sort_desc: bool = False

        # Chat Element & Persistent Identity/Name State
        self.chat_permanent_notice: str = CHAT_PERMANENT_NOTICE
        self._chat_font_cache: Dict[Tuple[int, bool, bool, bool], pygame.font.Font] = {}
        self.chat_identity_store = ChatIdentityStore()
        self.chat_history: deque = deque(maxlen=500)
        self.chat_seen_keys: set = set()
        self.chat_cleared_before_ts: float = 0.0
        self.chat_cleared_before_id: int = 0
        self.chat_scroll_offset: int = 0
        self.chat_avail_rows: int = 8
        self.chat_mute_all: bool = False
        self.chat_include_regex: str = ""
        self.chat_exclude_regex: str = ""
        self.chat_input_buffer: str = ""
        self.chat_active_field: Optional[str] = None  # "message", "include_regex", "exclude_regex", or None
        self.chat_color_idx: int = 0
        self.chat_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.emp_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.emp_scroll_offset: int = 0
        self.emp_avail_rows: int = 8
        self.emp_total_items: int = 0
        self.emp_panel_btn_rects: Dict[str, pygame.Rect] = {}
        self.emp_panel_sort_rects: List[Tuple[pygame.Rect, str]] = []
        self.emp_panel_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self.emp_panel_del_rects: List[Tuple[pygame.Rect, str]] = []
        self.emp_panel_col_dividers: List[Tuple[pygame.Rect, str, int]] = []
        self.emp_panel_cell_rects: List[Tuple[pygame.Rect, str, str, int]] = []
        self.emp_cell_hscroll: Dict[Tuple[str, str], int] = {}
        self.emp_col_widths: Dict[str, int] = {}
        self.emp_col_resizing_key: Optional[str] = None
        self.emp_col_resize_elem_id: str = "SYS_EMP_PANEL"
        self.emp_col_resize_start_x: int = 0
        self.emp_col_resize_start_w: int = 0
        self.emp_col_resize_min_w: int = 70
        self.emp_col_resize_max_w: int = 600
        self.emp_sort_col: str = "recent"
        self.emp_sort_desc: bool = True
        self.emp_msg_names: Dict[str, str] = load_emp_message_names()
        self.hovered_emp_row: Optional[dict] = None
        self.hovered_emp_row_rect: Optional[pygame.Rect] = None
        self.hovered_emp_matches: List[Tuple[str, dict]] = []
        self.hovered_emp_any_row: Optional[dict] = None
        self.hovered_emp_any_rect: Optional[pygame.Rect] = None
        self.emp_history_conv_key: Optional[str] = None
        self.emp_history_pos: Optional[Tuple[int, int]] = None
        self.emp_history_size: Optional[Tuple[int, int]] = None
        self.emp_history_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_close_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_resize_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self.emp_history_dragging: bool = False
        self.emp_history_drag_offset: Tuple[int, int] = (0, 0)
        self.emp_history_resizing: bool = False
        self.emp_history_resize_start_mouse: Tuple[int, int] = (0, 0)
        self.emp_history_resize_start_size: Tuple[int, int] = (720, 280)
        self.emp_history_scroll: int = 0
        self.emp_history_max_scroll: int = 0
        self.emp_history_cache: Dict[str, dict] = {}
        self.emp_history_inflight = set()
        self.emp_history_lock = threading.Lock()
        self.chat_btn_rects: Dict[str, pygame.Rect] = {}
        self.chat_sender_rects: List[Tuple[pygame.Rect, str]] = []
        self.chat_id_modal_active: bool = False
        self.chat_id_modal_active_field: str = "self_identity"
        self.chat_id_modal_buffers: Dict[str, str] = {
            "self_identity": self.chat_identity_store.self_identity,
            "self_name": self.chat_identity_store.self_name,
            "contact_identity": "",
            "contact_name": "",
        }
        self._chat_id_modal_contact_rects: List[Tuple[pygame.Rect, str, str]] = []

        self.engine_host = engine_host
        self.engine_port = engine_port
        self.stale_timeout_sec = stale_timeout_sec
        self.bind_ip = bind_ip

        self.prefs = UserPreferences("default_layout.json")
        self._apply_saved_view()
        self.receiver = MulticastReceiver(
            mcast_group, mcast_port, bind_ip=bind_ip, skip_nic_probe=(not self._start_network)
        )
        self.last_packet_time: float = time.time()
        self._last_heartbeat_time: float = 0.0
        self._pending_heartbeat_states: deque = deque(maxlen=20)
        self._heartbeat_running: bool = False
        self._heartbeat_thread: Optional[threading.Thread] = None

        self._pending_stream_states: deque = deque(maxlen=200)
        self._stream_running: bool = False
        self._stream_thread: Optional[threading.Thread] = None
        self._stream_sock: Optional[socket.socket] = None
        self._last_state_engine_time: float = 0.0
        self._last_state_local_time: float = 0.0
        self.map_manager = OSMTileMapManager()
        self.show_coverage_map: bool = False
        self.coverage_map_view = CoverageMapView(self.map_manager)

        self.live_history: deque = deque(maxlen=HISTORY_MAX_LEN)
        self.paused_history: Optional[List[dict]] = None
        self.paused_idx: int = 0
        self.paused: bool = False
        self.last_signature: str = ""
        self.total_packets_received: int = 0

        self.edit_mode: bool = False
        self.selected_id: Optional[str] = None
        self.map_selected_id: Optional[str] = None
        self.map_selected_gps: Optional[Tuple[float, float]] = None
        self.map_selected_label: str = ""
        self.map_selected_conv_key: Optional[str] = None
        self.map_inset_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.map_inset_zoom_in_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.map_inset_zoom_out_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.ctc_panel_elem_id: Optional[str] = None
        self.ctc_panel_pos: Optional[Tuple[int, int]] = None
        self.ctc_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.ctc_panel_close_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.ctc_panel_lsb_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.ctc_panel_lsb_override: Optional[bool] = None  # Display-only LSB override (None=element cfg, True=LSB-LT, False=LSB-RT)
        self.ctc_panel_effective_lsb_left: bool = True
        self.ctc_panel_dragging: bool = False
        self.ctc_panel_drag_offset: Tuple[int, int] = (0, 0)
        self.ctc_panel_cell_hits: List[Tuple[pygame.Rect, str]] = []
        # Sticky last-received packet caches (ONLY for CTC & WIU Research Panels; everything else times out normally)
        self._ctc_panel_last_pkts: Dict[str, List[dict]] = {}
        self._ctc_panel_last_status: Dict[str, Tuple[str, str]] = {}
        # PTC WIU Bit Research Panel state ('p' key or click any WIU Table row)
        self.wiu_panel_wiu_id: Optional[str] = None
        self.wiu_panel_elem_id: Optional[str] = None
        self.wiu_panel_pos: Optional[Tuple[int, int]] = None
        self.wiu_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_close_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_timeline_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_export_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_try_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_probe_bit: Optional[int] = None
        self.wiu_panel_bit_rects: List[Tuple[int, pygame.Rect]] = []
        self.wiu_panel_locked_fields: Dict[str, List[dict]] = {}
        self.wiu_panel_lock_btn_rects: Dict[str, pygame.Rect] = {}
        self.wiu_panel_dragging: bool = False
        self.wiu_panel_drag_offset: Tuple[int, int] = (0, 0)
        self._wiu_panel_last_wdata: Dict[str, dict] = {}
        self._wiu_panel_last_winfo: Dict[str, dict] = {}
        # WIU/CTC Activity Change Timeline & Corridor Panel state ('t' key or [Tl] button)
        self.wiu_timeline_open: bool = False
        self.wiu_timeline_mode: str = "timeline"  # "timeline", "corridor", or "observed"
        self.wiu_timeline_rr_filter: bool = False  # Optional combined observed-trains RR/SubDiv filter in Events tab
        self.wiu_timeline_pos: Optional[Tuple[int, int]] = None
        self.wiu_timeline_world_pos: Optional[Tuple[float, float]] = None
        self.wiu_timeline_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_close_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_export_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_reset_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.confirm_start_over_active: bool = False
        self.confirm_start_over_yes_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.confirm_start_over_no_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_mode_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_obs_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_filter_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_apply_rr_rects: List[Tuple[pygame.Rect, dict]] = []
        self.wiu_timeline_action_rects: List[Tuple[pygame.Rect, dict]] = []
        self.wiu_timeline_row_rects: List[Tuple[pygame.Rect, dict]] = []
        self.wiu_timeline_dragging: bool = False
        self.wiu_timeline_drag_offset: Tuple[int, int] = (0, 0)
        self.wiu_timeline_size: Optional[Tuple[int, int]] = None
        self.wiu_timeline_resizing: bool = False
        self.wiu_timeline_resize_start_mouse: Tuple[int, int] = (0, 0)
        self.wiu_timeline_resize_start_size: Tuple[int, int] = (680, 340)
        self.wiu_timeline_resize_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_scroll_y: int = 0
        self.wiu_timeline_max_scroll_y: int = 0
        self.wiu_timeline_scrollbar_track_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_scrollbar_thumb_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_scrollbar_dragging: bool = False
        self.wiu_timeline_scrollbar_drag_offset: int = 0
        self.dragging_id: Optional[str] = None
        self.drag_offset_logical: Tuple[float, float] = (0.0, 0.0)
        self.resizing_panel_id: Optional[str] = None
        self.resize_start_mouse: Tuple[int, int] = (0, 0)
        self.resize_start_size: Tuple[int, int] = (0, 0)
        self.panel_resize_rects: Dict[str, pygame.Rect] = {}

        self.readonly_inspector_id: Optional[str] = None
        self.inspector_pos: Optional[Tuple[int, int]] = None
        self.inspector_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_close_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_apply_ovr_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_revert_ovr_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_copy_hex_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_obs_sig_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_last_raw_hex: str = ""
        self.inspector_edit_rects: Dict[str, pygame.Rect] = {}
        self.inspector_active_field: Optional[str] = None
        self.inspector_edit_buffers: Dict[str, str] = {}
        self.temp_wiu_overrides: Dict[str, Dict[str, Any]] = {}
        self.orig_element_bindings: Dict[str, Dict[str, Any]] = {}
        self.scroller_history: deque = deque(maxlen=1500)
        self.scroller_scroll_offset: int = 0
        self.scroller_last_top_entry: Optional[str] = None
        self.scroller_panel_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self.scroller_line_rects: List[Tuple[pygame.Rect, int, str]] = []
        self.scroller_btn_rects: Dict[str, pygame.Rect] = {}
        self.scroller_selecting: bool = False
        self.scroller_sel_start: Optional[int] = None
        self.scroller_sel_end: Optional[int] = None
        self.thanks_text: str = self._load_local_thanks_text()
        self.rrdata: Dict[str, str] = self._load_local_rrdata()
        self.inspector_dragging: bool = False
        self.inspector_drag_offset: Tuple[int, int] = (0, 0)

        self.last_click_time: float = 0.0
        self.last_click_id: Optional[str] = None
        self.renaming_active: bool = False
        self.rename_buffer: str = ""
        self.status_toast: str = f"Connecting to engine layout server {engine_host}:{engine_port}..."

        self.last_seen_signal_colors: Dict[str, str] = {}
        self.hud_buttons: Dict[str, pygame.Rect] = {}
        self.banc_coverage_modal: Optional[BancCoverageMapModal] = None
        self.banc_config_path: Optional[str] = banc_config
        self.banc_client = (
            None if banc_config == "" else mosfet_client.create_banc_client_from_config(banc_config)
        )

        # Local layout loader prompt & completion
        self.local_layout_prompt_active: bool = False
        self.local_layout_buffer: str = ""
        self.local_layout_all_files: List[str] = []
        self.local_layout_suggestions: List[str] = []
        self.local_layout_selected_idx: int = -1
        self.local_layout_suggestion_rects: List[Tuple[pygame.Rect, str]] = []
        self.local_layout_browse_rect: pygame.Rect = pygame.Rect(0, 0, 0, 0)
        self._local_layout_last_click_cand: Optional[str] = None
        self._local_layout_last_click_ts: float = 0.0

        if self._start_network:
            self._fetch_remote_layout_from_engine()
            self.sync_chat_identities_to_engine()
        if self._start_splash:
            self._run_startup_splash_5s()
        if self._start_network:
            self._start_stream_worker()
            self._start_heartbeat_worker()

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

    @staticmethod
    def _load_local_thanks_text() -> str:
        for d in [os.getcwd(), os.path.join(os.getcwd(), "config")]:
            p = os.path.join(d, "thanks.txt")
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        return f.read().strip()
                except Exception:
                    pass
        return ""

    @staticmethod
    def _load_local_rrdata() -> Dict[str, str]:
        for d in [os.getcwd(), os.path.join(os.getcwd(), "config")]:
            p = os.path.join(d, "rrdata.json")
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                        if isinstance(raw, dict):
                            return {str(k): str(v) for k, v in raw.items()}
                except Exception:
                    pass
        return {}

    def _draw_startup_splash(self, message: str, progress: float = 0.5):
        pygame.event.pump()
        self.screen.fill(COLOR_BG)
        step = int(LOGICAL_GRID_SCALE)
        for x in range(0, self.width, step):
            pygame.draw.line(self.screen, COLOR_GRID_MINOR, (x, 0), (x, self.height), 1)
        for y in range(0, self.height, step):
            pygame.draw.line(self.screen, COLOR_GRID_MINOR, (0, y), (self.width, y), 1)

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

        title = self.font_xl.render(f"Welcome to ApexBOS Viewer {VERSION}", True, COLOR_EDIT_ACCENT)
        sub = self.font_md.render("Railroad Dispatcher Remote Display & Telemetry Renderer", True, COLOR_TEXT)
        copy_txt = self.font_sm_bold.render("Copyright by AB  |  Licensed under the MIT License", True, COLOR_TRACK_GREEN)

        self.screen.blit(title, (cx + (card_w - title.get_width()) // 2, cy + 20))
        self.screen.blit(sub, (cx + (card_w - sub.get_width()) // 2, cy + 56))
        self.screen.blit(copy_txt, (cx + (card_w - copy_txt.get_width()) // 2, cy + 84))

        if thanks_lines:
            box_rect = pygame.Rect(cx + 36, cy + 114, card_w - 72, extra_h - 10)
            pygame.draw.rect(self.screen, (14, 20, 30), box_rect, border_radius=6)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, box_rect, 1, border_radius=6)
            for idx, tline in enumerate(thanks_lines):
                ts = font_thanks.render(tline, True, COLOR_LANDMARK)
                self.screen.blit(ts, (box_rect.x + (box_rect.width - ts.get_width()) // 2, box_rect.y + 10 + idx * line_height))

        msg_y = cy + 124 + extra_h
        msg_surf = self.font_md.render(message, True, COLOR_TEXT)
        self.screen.blit(msg_surf, (cx + (card_w - msg_surf.get_width()) // 2, msg_y))

        bar_w, bar_h = card_w - 100, 18
        bar_x, bar_y = cx + 50, msg_y + 32
        pygame.draw.rect(self.screen, (12, 16, 24), (bar_x, bar_y, bar_w, bar_h), border_radius=5)
        fill_w = max(4, int(bar_w * max(0.0, min(1.0, progress))))
        pygame.draw.rect(self.screen, COLOR_SELECT_RING, (bar_x, bar_y, fill_w, bar_h), border_radius=5)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, (bar_x, bar_y, bar_w, bar_h), 1, border_radius=5)

        pygame.display.flip()

    def _run_startup_splash_5s(self):
        steps = 50
        for step_i in range(1, steps + 1):
            frac = step_i / float(steps)
            self._draw_startup_splash(
                f"Initializing Viewer ({self.prefs.layout_filename})... ({int(frac * 100)}%)",
                progress=frac,
            )
            time.sleep(5.0 / steps)

    _run_startup_splash_3s = _run_startup_splash_5s

    def _fetch_remote_layout_from_engine(self):
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=3.5) as sock:
                local_ip = sock.getsockname()[0]
                if local_ip:
                    self.receiver.join_interface(local_ip)
                sock.sendall(b"GET_LAYOUT\n")
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            payload = json.loads(b"".join(chunks).decode("utf-8"))
            layout_fname = payload.get("layout_filename", "remote_layout.json")
            if layout_fname != self.prefs.layout_filename and self.prefs.layout_filename != "default_layout.json":
                self.save_preferences()
            self.prefs.set_layout_filename(layout_fname)
            self._apply_saved_view()
            if payload.get("thanks_text"):
                self.thanks_text = str(payload["thanks_text"]).strip()
            if isinstance(payload.get("rrdata"), dict) and payload["rrdata"]:
                self.rrdata.update({str(k): str(v) for k, v in payload["rrdata"].items()})

            if payload.get("layout"):
                self.raw_layout = payload.get("layout", {})
            cur_state = payload.get("current_state")
            if cur_state:
                self._record_live_state(cur_state)
            else:
                self._seed_from_layout_dict(payload.get("layout", {}), layout_fname)

            self.status_toast = f"Synced layout '{layout_fname}' from {self.engine_host}:{self.engine_port} (Prefs: {self.prefs.filepath})"
        except Exception as exc:
            self.status_toast = f"Awaiting multicast (TCP layout server {self.engine_host}:{self.engine_port} unreachable: {exc})"

    def _start_stream_worker(self):
        if self._stream_running:
            return
        self._stream_running = True
        self._stream_thread = threading.Thread(
            target=self._stream_loop_weak, args=(weakref.ref(self),), daemon=True
        )
        self._stream_thread.start()

    @staticmethod
    def _stream_loop_weak(self_ref: "weakref.ref[DispatcherPygameRenderer]"):
        inst = self_ref()
        if inst is not None:
            del inst
            while True:
                inst = self_ref()
                if inst is None or not inst._stream_running:
                    break
                inst._stream_loop_once()
                running = inst._stream_running
                del inst
                if running:
                    time.sleep(0.2)

    def _decode_stream_frame(self, magic: bytes, payload: bytes) -> Optional[dict]:
        """Decode either a full state snapshot (ABZ1/ABL1) or a binary delta frame (ABBD/ABD1/ABD2)."""
        if magic in (CHUNK_MAGIC_LZ4, CHUNK_MAGIC_ZLIB):
            if magic == CHUNK_MAGIC_LZ4 and lz4_frame is not None:
                decomp = lz4_frame.decompress(payload)
            else:
                decomp = zlib.decompress(payload)
            st = json.loads(decomp.decode("utf-8"))
            if isinstance(st, dict):
                self._stream_base_state = st
                self._stream_base_epoch = max(0, int(st.get("_layout_epoch", 0) or 0)) & 0xFFFFFFFF
                return dict(st)
            return None

        if magic in (CHUNK_MAGIC_DELTA_RAW, CHUNK_MAGIC_DELTA_ZLIB, CHUNK_MAGIC_DELTA_LZ4):
            base_state = getattr(self, "_stream_base_state", None)
            if base_state is None:
                return None
            if magic == CHUNK_MAGIC_DELTA_LZ4 and lz4_frame is not None:
                raw = lz4_frame.decompress(payload)
            elif magic == CHUNK_MAGIC_DELTA_ZLIB:
                raw = zlib.decompress(payload)
            else:
                raw = payload
            if len(raw) < DELTA_HDR_STRUCT.size:
                return None

            (
                epoch,
                ts,
                tx_frames,
                sup_frames,
                dedup_ttl,
                pcc,
                pcs,
                rlc,
                spc,
                flags,
            ) = DELTA_HDR_STRUCT.unpack_from(raw, 0)

            base_epoch = max(0, int(getattr(self, "_stream_base_epoch", 0) or 0)) & 0xFFFFFFFF
            if epoch != base_epoch:
                raise ValueError("Layout epoch mismatch on delta stream; reconnecting for full snapshot")

            st = dict(base_state)
            st["_layout_epoch"] = epoch
            st["timestamp"] = ts
            st["tx_frames"] = tx_frames
            st["suppressed_frames"] = sup_frames
            st["dedup_ttl"] = dedup_ttl
            st["packet_cache_count"] = pcc
            st["packet_cache_size"] = pcs
            st["raw_log_count"] = rlc
            st["saved_packets_count"] = spc
            st["raw_packet_logging"] = bool(flags & 1)
            st["research_mode"] = bool(flags & 2)

            if len(raw) > DELTA_HDR_STRUCT.size:
                tail = json.loads(raw[DELTA_HDR_STRUCT.size:].decode("utf-8"))
                if isinstance(tail, dict):
                    del_eids = tail.pop("elements_del", None)
                    set_elems = tail.pop("elements_set", None)
                    del_keys = tail.pop("_del_keys", None)
                    if del_eids or set_elems:
                        elems = dict(st.get("elements") or {})
                        if del_eids:
                            for eid in del_eids:
                                elems.pop(eid, None)
                        if set_elems:
                            for eid, ev in set_elems.items():
                                elems[eid] = ev
                        st["elements"] = elems
                    if del_keys:
                        for k in del_keys:
                            st.pop(k, None)
                    if tail:
                        st.update(tail)

            self._stream_base_state = st
            return dict(st)

        return None

    def _stream_loop_once(self):
        sock = None
        try:
            sock = socket.create_connection((self.engine_host, self.engine_port), timeout=3.5)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except (AttributeError, OSError):
                pass
            local_ip = sock.getsockname()[0]
            if local_ip and int(getattr(self.receiver, "mcast_port", 0) or 0) > 0:
                self.receiver.join_interface(local_ip)
            self._stream_sock = sock
            self._stream_base_state = None
            self._stream_base_epoch = 0
            sock.sendall(b"STREAM_STATE BIN\n")
            self.status_toast = f"Connected to real-time engine stream {self.engine_host}:{self.engine_port}"
            while self._stream_running:
                hdr_raw = self._recv_exact(sock, 8)
                if not hdr_raw:
                    break
                payload_len, magic = struct.unpack("!I4s", hdr_raw)
                if payload_len <= 0 or payload_len > 10 * 1024 * 1024:
                    break
                payload = self._recv_exact(sock, payload_len)
                if not payload:
                    break
                try:
                    st = self._decode_stream_frame(magic, payload)
                    if isinstance(st, dict):
                        self._pending_stream_states.append(st)
                except ValueError:
                    self._stream_base_state = None
                    break
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
            self._stream_sock = None

    def _stream_loop(self):
        while self._stream_running:
            self._stream_loop_once()
            if self._stream_running:
                time.sleep(1.0)

    def _recv_exact(self, sock: socket.socket, num_bytes: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < num_bytes and self._stream_running:
            try:
                r, _, _ = select.select([sock], [], [], 1.0)
                if not r:
                    continue
                chunk = sock.recv(min(num_bytes - len(buf), 65536))
                if not chunk:
                    return None
                buf.extend(chunk)
            except OSError:
                return None
        return bytes(buf) if len(buf) == num_bytes else None

    def _start_heartbeat_worker(self):
        if self._heartbeat_running:
            return
        self._heartbeat_running = True
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop_weak, args=(weakref.ref(self),), daemon=True
        )
        self._heartbeat_thread.start()

    @staticmethod
    def _heartbeat_loop_weak(self_ref: "weakref.ref[DispatcherPygameRenderer]"):
        while True:
            time.sleep(1.5)
            inst = self_ref()
            if inst is None or not inst._heartbeat_running:
                break
            now = time.time()
            if (now - inst.last_packet_time > 2.0) or (now - inst._last_heartbeat_time >= 10.0):
                inst._send_engine_heartbeat()
            del inst

    def _heartbeat_loop(self):
        while self._heartbeat_running:
            time.sleep(1.5)
            now = time.time()
            if (now - self.last_packet_time > 2.0) or (now - self._last_heartbeat_time >= 10.0):
                self._send_engine_heartbeat()

    def _send_engine_heartbeat(self):
        self._last_heartbeat_time = time.time()
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=2.5) as sock:
                local_ip = sock.getsockname()[0]
                if local_ip:
                    self.receiver.join_interface(local_ip)
                sock.sendall(b"HEARTBEAT\n")
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
                resp = json.loads(b"".join(chunks).decode("utf-8"))
                if (time.time() - self.last_packet_time) > 1.8:
                    st = resp.get("current_state")
                    if st:
                        self._pending_heartbeat_states.append(st)
        except Exception:
            pass

    def fetch_banc_layouts_fallback(self) -> List[dict]:
        """Queries Engine layout server via TCP for Banc layouts if direct Banc connection is unavailable."""
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=3.5) as sock:
                sock.sendall(b"GET_BANC_LAYOUTS\n")
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            resp = json.loads(b"".join(chunks).decode("utf-8"))
            if resp.get("ok"):
                return resp.get("layouts", [])
        except Exception:
            pass
        return []

    def load_layout_from_banc(self, layout_name: str) -> bool:
        """Sends command to DispatcherEngine to download and switch to a Banc Cloud layout."""
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=6.0) as sock:
                sock.sendall(f"LOAD_BANC_LAYOUT {layout_name}\n".encode("utf-8"))
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            resp = json.loads(b"".join(chunks).decode("utf-8"))
            if resp.get("ok"):
                self._fetch_remote_layout_from_engine()
                self.status_toast = f"Loaded Banc layout '{layout_name}' into Engine!"
                self.banc_coverage_modal = None
                return True
            else:
                err = resp.get("error", "Unknown error")
                self.status_toast = f"Engine error: {err}"
                if self.banc_coverage_modal:
                    self.banc_coverage_modal.set_toast(f"Engine error: {err}")
                return False
        except Exception as exc:
            # Fallback: if Engine unreachable, try loading directly into viewer
            if self.banc_client:
                try:
                    data = self.banc_client.download_layout_sync(layout_name)
                    if data:
                        self._seed_from_layout_dict(data, f"banc_{layout_name}.json")
                        self.status_toast = f"Loaded Banc layout '{layout_name}' locally (Engine not connected)"
                        self.banc_coverage_modal = None
                        return True
                except Exception as b_exc:
                    exc = b_exc
            self.status_toast = f"Failed to load Banc layout '{layout_name}': {exc}"
            if self.banc_coverage_modal:
                self.banc_coverage_modal.set_toast(f"Error: {exc}")
            return False

    def open_banc_coverage_modal(self):
        if not getattr(self, "banc_client", None):
            self.banc_client = mosfet_client.create_banc_client_from_config(getattr(self, "banc_config_path", None))
        self.banc_coverage_modal = BancCoverageMapModal(
            tile_mgr=self.map_manager,
            client=self.banc_client,
            on_download_and_open_cb=self.load_layout_from_banc,
            on_upload_current_cb=None,
            on_close_cb=self.close_banc_coverage_modal,
            is_viewer_mode=True,
            fetch_layouts_fallback_cb=self.fetch_banc_layouts_fallback,
        )

    def close_banc_coverage_modal(self):
        self.banc_coverage_modal = None

    def fetch_local_layouts_from_engine(self) -> List[str]:
        """Queries Engine layout server via TCP for the list of files in the layouts subfolder."""
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=3.5) as sock:
                sock.sendall(b"GET_LOCAL_LAYOUTS\n")
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            resp = json.loads(b"".join(chunks).decode("utf-8"))
            if resp.get("ok"):
                return resp.get("layouts", [])
        except Exception:
            pass

        # Fallback: list files in local layouts/ subfolder if engine is unreachable
        candidates = [
            os.path.join(os.getcwd(), "layouts"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "layouts"),
        ]
        local_files = set()
        for cdir in candidates:
            if os.path.isdir(cdir):
                try:
                    for f in os.listdir(cdir):
                        if not f.startswith(".") and f.lower().endswith((".json", ".itcvl")):
                            local_files.add(f)
                except Exception:
                    pass
        return sorted(list(local_files), key=lambda s: s.lower())

    def _parse_layout_file(self, filepath: str) -> Tuple[dict, str]:
        """Reads and normalizes a .json, .itcvl, or .lay layout file into (layout_dict, layout_filename)."""
        low = filepath.lower()
        stem = os.path.splitext(os.path.basename(filepath))[0]
        if low.endswith(".itcvl"):
            import itcvl_converter
            data = itcvl_converter.convert_itcvl_file(filepath, output_layout_path=None, frags_dir=None)
            return data, f"{stem}.json"
        if low.endswith(".lay"):
            import atcs_converter
            data = atcs_converter.convert_atcs_file(filepath, output_layout_path=None, frags_dir=None)
            return data, f"{stem}.json"
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("Layout JSON root must be an object")
        return data, os.path.basename(filepath)

    def load_layout_file(self, filepath: str) -> bool:
        """Loads an explicit layout file path into Engine (and/or locally into Viewer)."""
        expanded = os.path.abspath(os.path.expanduser(str(filepath or "").strip()))
        if not expanded or not os.path.isfile(expanded):
            self.status_toast = f"[ERROR] Layout file not found: '{filepath}'"
            return False

        low = expanded.lower()
        try:
            data, fname = self._parse_layout_file(expanded)
        except Exception as exc:
            self.status_toast = f"[ERROR] Failed to read layout '{os.path.basename(expanded)}': {exc}"
            return False

        if not (low.endswith(".json") or low.endswith(".itcvl") or low.endswith(".lay")):
            if not any(k in data for k in ("elements", "layout_filename", "tracks", "switches")):
                self.status_toast = f"[ERROR] Unsupported dropped file '{os.path.basename(expanded)}' (expected layout .json/.itcvl/.lay)"
                return False

        payload_line = json.dumps({
            "layout_filename": fname,
            "filepath": expanded,
            "layout": data,
        })
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=6.0) as sock:
                sock.sendall(f"LOAD_LAYOUT_DATA {payload_line}\n".encode("utf-8"))
                chunks = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            resp = json.loads(b"".join(chunks).decode("utf-8"))
            if resp.get("ok"):
                self._fetch_remote_layout_from_engine()
                self.status_toast = f"Loaded layout '{fname}' into Engine!"
                self.close_local_layout_prompt()
                return True
            err = str(resp.get("error", "Unknown error"))
            self.status_toast = f"Engine error: {err}"
            return False
        except Exception:
            try:
                self.raw_layout = data
                self._seed_from_layout_dict(data, fname)
                self.status_toast = f"Loaded layout '{fname}' locally (Engine not connected)"
                self.close_local_layout_prompt()
                return True
            except Exception as fexc:
                self.status_toast = f"Failed to load layout '{fname}': {fexc}"
                return False

    def handle_dropped_file(self, raw_path: Any) -> bool:
        """Handles a layout file dragged and dropped onto the Viewer window (Windows/Linux/macOS)."""
        norm_fn = normalize_dropped_file_path
        if callable(norm_fn):
            path = norm_fn(raw_path)
        else:
            path = os.path.normpath(str(raw_path or "").strip()) if raw_path else None
        if not path or not os.path.isfile(path):
            self.status_toast = f"[ERROR] Dropped file not found: '{path or raw_path}'"
            return False

        self.close_local_layout_prompt()
        self.close_banc_coverage_modal()
        self.show_coverage_map = False
        self.renaming_active = False
        return self.load_layout_file(path)

    def load_local_layout_via_engine(self, layout_name: str) -> bool:
        """Sends command to DispatcherEngine to switch to a local layout from the layouts subfolder or explicit path."""
        raw_input = (layout_name or "").strip()
        if not raw_input:
            self.status_toast = "No layout name specified"
            return False

        if os.path.isabs(raw_input) or "/" in raw_input or "\\" in raw_input:
            exp_path = os.path.abspath(os.path.expanduser(raw_input))
            if os.path.isfile(exp_path):
                return self.load_layout_file(exp_path)

        clean_name = os.path.basename(raw_input)
        if not clean_name:
            self.status_toast = "No layout name specified"
            return False

        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=6.0) as sock:
                sock.sendall(f"LOAD_LOCAL_LAYOUT {clean_name}\n".encode("utf-8"))
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            resp = json.loads(b"".join(chunks).decode("utf-8"))
            if resp.get("ok"):
                self._fetch_remote_layout_from_engine()
                self.status_toast = f"Loaded local layout '{clean_name}' into Engine!"
                self.close_local_layout_prompt()
                return True
            else:
                err = resp.get("error", "Unknown error")
                self.status_toast = f"Engine error: {err}"
                return False
        except Exception as exc:
            # Fallback: if Engine unreachable, try loading directly into viewer
            name_with_ext = clean_name if clean_name.lower().endswith((".json", ".itcvl")) else f"{clean_name}.json"
            cand_files = [
                os.path.join(os.getcwd(), "layouts", name_with_ext),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "layouts", name_with_ext),
                os.path.join(os.getcwd(), "layouts", clean_name),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "layouts", clean_name),
            ]
            for cand in cand_files:
                if os.path.isfile(cand):
                    try:
                        with open(cand, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        self._seed_from_layout_dict(data, os.path.basename(cand))
                        self.status_toast = f"Loaded layout '{clean_name}' locally (Engine not connected)"
                        self.close_local_layout_prompt()
                        return True
                    except Exception as fexc:
                        self.status_toast = f"Failed to load layout '{clean_name}': {fexc}"
                        return False
            self.status_toast = f"Failed to load layout '{clean_name}': {exc}"
            return False

    def open_local_layout_prompt(self, default_buffer: str = ""):
        """Opens the local layout selection prompt with tab-completion."""
        self.close_banc_coverage_modal()
        self.show_coverage_map = False
        self.renaming_active = False
        self.local_layout_prompt_active = True
        self.local_layout_buffer = default_buffer
        self.local_layout_selected_idx = -1
        self.local_layout_suggestion_rects = []
        self.local_layout_browse_rect = pygame.Rect(0, 0, 0, 0)
        self._local_layout_last_click_cand = None
        self._local_layout_last_click_ts = 0.0
        self.local_layout_all_files = self.fetch_local_layouts_from_engine()
        self._update_local_layout_suggestions()
        self.status_toast = "Local Layout: Type name, click Browse..., Tab to complete, Enter to load, Esc to cancel"

    def close_local_layout_prompt(self):
        """Closes the local layout selection prompt."""
        self.local_layout_prompt_active = False
        self.local_layout_suggestions = []
        self.local_layout_selected_idx = -1
        self.local_layout_suggestion_rects = []
        self.local_layout_browse_rect = pygame.Rect(0, 0, 0, 0)
        self._local_layout_last_click_cand = None
        self._local_layout_last_click_ts = 0.0

    def toggle_local_layout_prompt(self):
        """Toggles the local layout selection prompt."""
        if self.local_layout_prompt_active:
            self.close_local_layout_prompt()
        else:
            self.open_local_layout_prompt()

    def _update_local_layout_suggestions(self):
        """Filters available layouts based on current user buffer input."""
        clean_buf = (self.local_layout_buffer or "").strip().lower()
        files = getattr(self, "local_layout_all_files", []) or []

        matches = []
        for fname in files:
            f_lower = fname.lower()
            stem_lower = f_lower[:-5] if f_lower.endswith(".json") else f_lower
            if not clean_buf:
                matches.append((1, f_lower, fname))
            elif f_lower.startswith(clean_buf) or stem_lower.startswith(clean_buf):
                matches.append((0, f_lower, fname))
            elif clean_buf in f_lower:
                matches.append((2, f_lower, fname))

        matches.sort(key=lambda t: (t[0], t[1]))
        self.local_layout_suggestions = [cand for _, _, cand in matches[:10]]
        if self.local_layout_selected_idx >= len(self.local_layout_suggestions):
            self.local_layout_selected_idx = -1

    def _handle_local_layout_prompt_keydown(self, event: pygame.event.Event):
        """Handles keyboard navigation and autocompletion for the local layout prompt."""
        if event.key == pygame.K_TAB:
            if getattr(self, "local_layout_suggestions", None):
                if 0 <= self.local_layout_selected_idx < len(self.local_layout_suggestions):
                    self.local_layout_selected_idx = (self.local_layout_selected_idx + 1) % len(self.local_layout_suggestions)
                else:
                    self.local_layout_selected_idx = 0
                self.local_layout_buffer = self.local_layout_suggestions[self.local_layout_selected_idx]
            return
        elif event.key == pygame.K_UP:
            if getattr(self, "local_layout_suggestions", None):
                if self.local_layout_selected_idx <= 0:
                    self.local_layout_selected_idx = len(self.local_layout_suggestions) - 1
                else:
                    self.local_layout_selected_idx -= 1
                self.local_layout_buffer = self.local_layout_suggestions[self.local_layout_selected_idx]
            return
        elif event.key == pygame.K_DOWN:
            if getattr(self, "local_layout_suggestions", None):
                if self.local_layout_selected_idx >= len(self.local_layout_suggestions) - 1:
                    self.local_layout_selected_idx = 0
                else:
                    self.local_layout_selected_idx += 1
                self.local_layout_buffer = self.local_layout_suggestions[self.local_layout_selected_idx]
            return
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._commit_local_layout_prompt()
            return
        elif event.key == pygame.K_ESCAPE:
            self.close_local_layout_prompt()
            self.status_toast = "Local layout selection cancelled."
            return
        elif event.key == pygame.K_BACKSPACE:
            if event.mod & pygame.KMOD_CTRL:
                self.local_layout_buffer = ""
            else:
                self.local_layout_buffer = self.local_layout_buffer[:-1]
            self.local_layout_selected_idx = -1
            self._update_local_layout_suggestions()
            return
        elif event.unicode and event.unicode.isprintable():
            self.local_layout_buffer += event.unicode
            self.local_layout_selected_idx = -1
            self._update_local_layout_suggestions()
            return

    def _commit_local_layout_prompt(self):
        target_name = (self.local_layout_buffer or "").strip()
        if target_name:
            self.load_local_layout_via_engine(target_name)

    def _browse_local_layout(self) -> bool:
        """Opens the native OS file dialog to browse and load a layout file in Viewer."""
        if not callable(open_native_file_dialog):
            self.status_toast = "[ERROR] Native file dialog helper unavailable."
            return False

        buf = (self.local_layout_buffer or "").strip()
        init_dir = None
        init_file = None
        if buf:
            exp = os.path.expanduser(buf)
            if os.path.isdir(exp):
                init_dir = exp
            else:
                cand_d = os.path.dirname(exp)
                if cand_d and os.path.isdir(cand_d):
                    init_dir = cand_d
                init_file = os.path.basename(exp) or None
        if not init_dir:
            for cand in (
                os.path.join(os.getcwd(), "layouts"),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "layouts"),
            ):
                if os.path.isdir(cand):
                    init_dir = cand
                    break
        if not init_dir:
            init_dir = os.getcwd()

        dlg_runner = invoke_file_dialog_with_pump if callable(invoke_file_dialog_with_pump) else (lambda fn, pygame_mod=None, **kw: fn(**kw))
        selected = dlg_runner(
            open_native_file_dialog,
            pygame_mod=pygame,
            mode="open",
            title="Open Layout File",
            initial_dir=init_dir,
            initial_file=init_file,
            filetypes=[
                ("Layout Files", "*.json *.itcvl *.lay"),
                ("ApexBOS Layout JSON", "*.json"),
                ("ITCVL Layout", "*.itcvl"),
                ("ATCS Layout", "*.lay"),
                ("All Files", "*.*"),
            ],
        )

        if not selected:
            return False

        self.local_layout_buffer = selected
        return self.load_layout_file(selected)

    def _handle_local_layout_prompt_mouse_down(self, pos: Tuple[int, int]) -> bool:
        """Handles mouse selection on the Browse button and local layout suggestions popup."""
        mx, my = pos
        br = getattr(self, "local_layout_browse_rect", pygame.Rect(0, 0, 0, 0))
        if br.width > 0 and br.collidepoint(mx, my):
            self._browse_local_layout()
            return True
        for r, cand in getattr(self, "local_layout_suggestion_rects", []):
            if r.collidepoint(mx, my):
                now = time.time()
                is_dbl = (
                    cand == getattr(self, "_local_layout_last_click_cand", None)
                    and (now - float(getattr(self, "_local_layout_last_click_ts", 0.0))) <= 0.4
                )
                self.local_layout_buffer = cand
                if is_dbl:
                    self._local_layout_last_click_cand = None
                    self._local_layout_last_click_ts = 0.0
                    self._commit_local_layout_prompt()
                    return True
                self._local_layout_last_click_cand = cand
                self._local_layout_last_click_ts = now
                try:
                    self.local_layout_selected_idx = self.local_layout_suggestions.index(cand)
                except ValueError:
                    self.local_layout_selected_idx = -1
                self._update_local_layout_suggestions()
                return True
        return False

    def lookup_wiu_name(self, wid: Any) -> str:
        """Looks up the WIU name from the loaded layout or live state based on WIU ID."""
        if wid is None:
            return ""
        try:
            wid_int = int(wid)
        except (ValueError, TypeError):
            return ""

        raw_layout = getattr(self, "raw_layout", None)
        if isinstance(raw_layout, dict):
            raw_wius = raw_layout.get("wius")
            if isinstance(raw_wius, dict):
                entry = raw_wius.get(str(wid_int)) or raw_wius.get(wid_int)
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
                elif isinstance(entry, dict):
                    name = entry.get("name") or entry.get("label") or ""
                    if str(name).strip():
                        return str(name).strip()
            elif isinstance(raw_wius, list):
                for item in raw_wius:
                    if isinstance(item, dict) and "wiu_id" in item:
                        try:
                            if int(item["wiu_id"]) == wid_int:
                                name = item.get("name") or item.get("label") or ""
                                if str(name).strip():
                                    return str(name).strip()
                        except (ValueError, TypeError):
                            pass

            for el in raw_layout.get("elements", []):
                el_wid = el.get("wiu_id") or (el.get("radio_id") if el.get("elem_type") == "base" else None)
                if el_wid is not None:
                    try:
                        if int(el_wid) == wid_int:
                            lbl = el.get("label") or el.get("name") or ""
                            if str(lbl).strip():
                                return str(lbl).strip()
                    except (ValueError, TypeError):
                        pass

        state = self.current_state()
        if state and isinstance(state.get("elements"), dict):
            for el in state["elements"].values():
                el_wid = el.get("wiu_id") or (el.get("radio_id") if el.get("elem_type") == "base" else None)
                if el_wid is not None:
                    try:
                        if int(el_wid) == wid_int:
                            lbl = el.get("label") or el.get("name") or ""
                            if str(lbl).strip():
                                return str(lbl).strip()
                    except (ValueError, TypeError):
                        pass
        return ""

    def _seed_from_layout_dict(self, raw_layout: dict, layout_fname: str):
        self.raw_layout = raw_layout
        elements_dict = {}
        for el in raw_layout.get("elements", []):
            eid = el["id"]
            el_copy = copy.deepcopy(el)
            el_copy.setdefault("label_pos", "top")
            el_copy.setdefault("hw_occupied", False)
            el_copy.setdefault("inferred_occupied", False)
            el_copy.setdefault("occupied", False)
            el_copy.setdefault("green_path", False)
            el_copy.setdefault("green_path_dir", None)
            el_copy.setdefault("radio_id", None)
            el_copy.setdefault("display_color", "WHITE")
            el_copy.setdefault("alignment", "STRAIGHT")
            el_copy.setdefault("state", 0)
            el_copy.setdefault("signal_val", 32)
            el_copy.setdefault("lamp_aspect", "gray")
            el_copy.setdefault("base_color", "GRAY")
            el_copy.setdefault("flashing", False)
            el_copy.setdefault("status", "DARK")
            el_copy.setdefault("gate_status", "OPEN")
            el_copy.setdefault("packets_relayed", 0)
            el_copy.setdefault("packets_received", 0)
            el_copy.setdefault("last_status", "IDLE")
            el_copy.setdefault("collision_warning", False)
            el_copy.setdefault("last_packet_ts", 0.0)
            elements_dict[eid] = el_copy

        sc = raw_layout.get("scroller")
        at = raw_layout.get("address_table")
        ts = raw_layout.get("train_scroller")
        ch = raw_layout.get("chat")
        ep = raw_layout.get("emp_panel")
        if not ch:
            for el in raw_layout.get("elements", []):
                if isinstance(el, dict) and el.get("elem_type") == "chat":
                    ch = el
                    break
        if not ep:
            for el in raw_layout.get("elements", []):
                if isinstance(el, dict) and el.get("elem_type") == "emp_panel":
                    ep = el
                    break
        seeded_state = {
            "version": raw_layout.get("version", VERSION),
            "layout_filename": layout_fname,
            "timestamp": time.time(),
            "tx_frames": 0,
            "suppressed_frames": 0,
            "collisions": [],
            "elements": elements_dict,
            "packet_scroller": None,
            "address_table": None,
            "train_scroller": None,
            "chat": None,
            "emp_panel": None,
        }
        if sc:
            seeded_state["packet_scroller"] = {
                "id": "SYS_PACKET_SCROLLER", "elem_type": "packet_scroller",
                "x": sc.get("x", 0), "y": sc.get("y", 22), "max_len": sc.get("max_len", 10),
                "width": sc.get("width", 580), "height": sc.get("height", 195),
                "start_time": time.time(), "elapsed_sec": 0.0, "elapsed_str": "00:00:00",
                "total_packets": 0, "packets_received": 0, "last_packet_ts": 0.0, "last_status": "ACTIVE (0 pkts)",
                "total_ppm": 0, "channel_stats": {},
                "entries": [f"[SYNCED] Loaded remote layout '{layout_fname}' from engine..."],
            }
        if at:
            seeded_state["address_table"] = {
                "id": "SYS_ADDRESS_TABLE", "elem_type": "address_table",
                "x": at.get("x", 26), "y": at.get("y", 22),
                "width": at.get("width", 450), "height": at.get("height", 150),
                "packets_received": 0, "last_packet_ts": 0.0, "last_status": "0 WIUs active",
                "wius": {},
            }
        if ts:
            seeded_state["train_scroller"] = {
                "id": "SYS_TRAIN_SCROLLER", "elem_type": "train_scroller",
                "x": ts.get("x", 50), "y": ts.get("y", 22), "max_len": ts.get("max_len", 10),
                "width": ts.get("width", 430), "height": ts.get("height", 150),
                "packets_received": 0, "last_packet_ts": 0.0, "last_status": "0 trains tracked",
                "trains": [],
            }
        if ch:
            seeded_state["chat"] = {
                "id": ch.get("id", "SYS_CHAT"), "elem_type": "chat",
                "label": ch.get("label", "CHAT"),
                "x": ch.get("x", 74), "y": ch.get("y", 22),
                "max_len": ch.get("max_len", ch.get("extra_info", 50)),
                "width": ch.get("width", 460), "height": ch.get("height", 220),
                "packets_received": 0, "last_packet_ts": 0.0, "last_status": "0 messages",
                "total_messages": 0,
                "messages": [],
            }
        if ep:
            seeded_state["emp_panel"] = {
                "id": ep.get("id", "SYS_EMP_PANEL"), "elem_type": "emp_panel",
                "label": ep.get("label", "EMP TRACKER"),
                "x": ep.get("x", 0), "y": ep.get("y", 34),
                "max_len": ep.get("max_len", ep.get("extra_info", 12)),
                "width": ep.get("width", 640), "height": ep.get("height", 210),
                "tracking_enabled": True,
                "fade_timeout_sec": 300.0,
                "packets_received": 0,
                "total_conversations": 0,
                "last_packet_ts": 0.0,
                "last_status": "EMP IDLE (0 links)",
                "entries": [],
            }
        self._record_live_state(seeded_state)
        if not self._apply_saved_view():
            self.center_view_on_layout(seeded_state)
            self.has_centered_on_layout = True
        self.last_centered_layout_fname = layout_fname

    @staticmethod
    def _compute_state_signature(state: dict) -> str:
        elems = state.get("elements", {})
        parts = []
        for eid in sorted(elems.keys()):
            el = elems[eid]
            parts.append(
                f"{eid}:{el.get('display_color')}:{el.get('state')}:"
                f"{el.get('lamp_aspect')}:{el.get('gate_status')}:{el.get('dtmf_active')}:"
                f"{el.get('collision_warning')}:{el.get('estimated_speed_mph')}:"
                f"{el.get('packets_received')}:{round(float(el.get('last_packet_ts', 0.0) or 0.0), 2)}"
            )
        chat_st = state.get("chat")
        if isinstance(chat_st, dict):
            msgs = chat_st.get("messages") or []
            last_mid = msgs[-1].get("id", len(msgs)) if msgs and isinstance(msgs[-1], dict) else len(msgs)
            parts.append(f"CHAT:{chat_st.get('total_messages', len(msgs))}:{last_mid}")
        emp_st = state.get("emp_panel")
        if isinstance(emp_st, dict):
            emp_entries = emp_st.get("entries") or []
            top_e = emp_entries[0] if emp_entries and isinstance(emp_entries[0], dict) else {}
            parts.append(
                f"EMP:{emp_st.get('packets_received', 0)}:{emp_st.get('total_conversations', len(emp_entries))}:"
                f"{emp_st.get('tracking_enabled', True)}:{top_e.get('conv_key', '')}:"
                f"{top_e.get('emsg_id', '')}:{top_e.get('packet_count', 0)}"
            )
        return "|".join(parts)

    def _ingest_scroller_entries(self, entries: List[str]):
        if not entries:
            return
        if not self.scroller_history or self.scroller_last_top_entry is None:
            for e in reversed(entries):
                self.scroller_history.appendleft(e)
            self.scroller_last_top_entry = entries[0]
            return
        if entries[0] == self.scroller_last_top_entry:
            return
        try:
            idx = entries.index(self.scroller_last_top_entry)
            new_items = entries[:idx]
        except ValueError:
            new_items = [e for e in entries if e not in self.scroller_history]
        if new_items:
            n_new = len(new_items)
            for e in reversed(new_items):
                self.scroller_history.appendleft(e)
            self.scroller_last_top_entry = entries[0]
            if self.scroller_scroll_offset > 0:
                self.scroller_scroll_offset = min(
                    max(0, len(self.scroller_history) - 1),
                    self.scroller_scroll_offset + n_new,
                )
            if self.scroller_sel_start is not None and self.scroller_sel_end is not None:
                self.scroller_sel_start += n_new
                self.scroller_sel_end += n_new

    def _apply_local_temp_overrides_to_state(self, state: dict):
        if not hasattr(self, "orig_element_bindings"):
            self.orig_element_bindings = {}
        if not hasattr(self, "temp_wiu_overrides"):
            self.temp_wiu_overrides = {}
        elems = state.get("elements", {})
        copied_elems = False
        for eid, el in list(elems.items()):
            if eid not in self.orig_element_bindings:
                self.orig_element_bindings[eid] = {
                    "wiu_id": el.get("wiu_id"),
                    "has_occ_bit": el.get("has_occ_bit", False),
                    "occ_bit_offset": el.get("occ_bit_offset"),
                    "cmd_bit_offset": el.get("cmd_bit_offset"),
                    "sig_bit_offset": el.get("sig_bit_offset"),
                    "ctc_id": el.get("ctc_id", ""),
                    "ctc_rules": el.get("ctc_rules", ""),
                }
            if eid in self.temp_wiu_overrides:
                if not copied_elems:
                    elems = dict(elems)
                    state["elements"] = elems
                    copied_elems = True
                el_copy = dict(el)
                ovr = self.temp_wiu_overrides[eid]
                for k, v in ovr.items():
                    el_copy[k] = v
                elems[eid] = el_copy

    def _send_engine_command(self, cmd: str) -> Optional[dict]:
        try:
            with socket.create_connection((self.engine_host, self.engine_port), timeout=3.5) as sock:
                sock.sendall(cmd.strip().encode("utf-8") + b"\n")
                chunks = []
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
                resp_raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
                if resp_raw:
                    resp = json.loads(resp_raw)
                    if isinstance(resp, dict) and resp.get("current_state"):
                        self._record_live_state(resp["current_state"])
                    return resp
        except Exception:
            pass
        return None

    def _pin_research_target_async(self, cmd: str):
        """Pins an inspected WIU or CTC ID on the Engine without blocking the UI thread."""
        cmd_s = str(cmd or "").strip()
        if not cmd_s or not getattr(self, "engine_port", 0):
            return

        def _worker():
            try:
                with socket.create_connection((self.engine_host, self.engine_port), timeout=1.0) as sock:
                    sock.sendall(cmd_s.encode("utf-8") + b"\n")
                    chunks = []
                    while True:
                        data = sock.recv(65536)
                        if not data:
                            break
                        chunks.append(data)
                resp_raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
                if resp_raw:
                    resp = json.loads(resp_raw)
                    if isinstance(resp, dict) and isinstance(resp.get("current_state"), dict):
                        self._pending_heartbeat_states.append(resp["current_state"])
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _send_temp_override_to_engine(self, cmd_prefix: str, payload_obj: dict):
        self._send_engine_command(f"{cmd_prefix} {json.dumps(payload_obj)}")

    def _copy_text_to_clipboard(self, text: str):
        if not text:
            return
        copied = False
        try:
            import tkinter as tk
            r = tk.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
            r.destroy()
            copied = True
        except Exception:
            pass
        if not copied and os.name == "nt":
            try:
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

    def _get_chat_font(self, bold: bool = False, italic: bool = False, underline: bool = False) -> pygame.font.Font:
        sz = 12
        key = (sz, bool(bold), bool(italic), bool(underline))
        if not hasattr(self, "_chat_font_cache"):
            self._chat_font_cache = {}
        if key not in self._chat_font_cache:
            fnt = pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", sz, bold=bool(bold), italic=bool(italic))
            fnt.set_underline(bool(underline))
            self._chat_font_cache[key] = fnt
        return self._chat_font_cache[key]

    def get_viewer_chat_identity(self, state: Optional[dict] = None) -> str:
        """Returns the active chat identity for this Viewer (local override or Engine identity)."""
        if self.chat_identity_store.self_identity:
            return self.chat_identity_store.self_identity
        if state is None:
            state = self.current_state()
        if isinstance(state, dict):
            cid = state.get("chat_identity")
            if not cid and isinstance(state.get("chat"), dict):
                cid = state["chat"].get("active_identity")
            if cid:
                return mosfet_client.sanitize_chat_identity(cid)
        return "Dispatcher"

    def sync_chat_identities_to_engine(self) -> Optional[dict]:
        """Sends the user's identity/name mapping to the local Engine so Engine converts names to identities before sending."""
        payload = {
            "self_identity": self.chat_identity_store.self_identity,
            "self_name": self.chat_identity_store.self_name,
            "contacts": dict(self.chat_identity_store.contacts),
        }
        return self._send_engine_command(f"SET_CHAT_IDENTITY_MAP {json.dumps(payload)}")

    def associate_own_identity_and_name(self, identity: str, name: str):
        """Associates the user's own identity with their friendly name and syncs to Engine."""
        self.chat_identity_store.set_self_identity_name(identity, name, persist=True)
        self.chat_id_modal_buffers["self_identity"] = self.chat_identity_store.self_identity
        self.chat_id_modal_buffers["self_name"] = self.chat_identity_store.self_name
        self.sync_chat_identities_to_engine()
        self.status_toast = f"Chat: Associated your identity '{self.chat_identity_store.self_identity}' with name '{self.chat_identity_store.self_name}'"

    def associate_incoming_identity_with_name(self, identity: str, name: str):
        """Associates an incoming sender identity with a persistent friendly name in the Viewer."""
        self.chat_identity_store.assign_contact_name(identity, name, persist=True)
        self.sync_chat_identities_to_engine()
        cid = mosfet_client.sanitize_chat_identity(identity)
        cname = self.chat_identity_store.contacts.get(cid, "")
        if cname:
            self.status_toast = f"Chat: Associated identity '{cid}' with name '{cname}' (saved)"
        else:
            self.status_toast = f"Chat: Removed name association for '{cid}'"

    def _ingest_chat_messages_from_state(self, chat_state: dict):
        if not isinstance(chat_state, dict):
            return
        msgs = chat_state.get("messages")
        if not isinstance(msgs, list):
            return
        for m in msgs:
            if not isinstance(m, dict):
                continue
            mid = int(m.get("id") or 0)
            ts = float(m.get("timestamp") or 0.0)
            if mid > 0 and mid <= self.chat_cleared_before_id:
                continue
            if self.chat_cleared_before_ts > 0.0 and ts > 0.0 and ts <= self.chat_cleared_before_ts and mid <= self.chat_cleared_before_id:
                continue
            sender = mosfet_client.sanitize_chat_identity(
                m.get("sender_identity") or m.get("sender") or "Unknown"
            )
            text = mosfet_client.sanitize_chat_text(m.get("text") or "")
            if not text:
                continue
            dedup_key = (mid, round(ts, 2), sender, text)
            if dedup_key in self.chat_seen_keys:
                continue
            self.chat_seen_keys.add(dedup_key)
            targets = m.get("target_identities")
            if not isinstance(targets, list):
                targets = mosfet_client.extract_chat_mentions(text)
            else:
                targets = [mosfet_client.sanitize_chat_identity(t) for t in targets if mosfet_client.sanitize_chat_identity(t)]
            entry = {
                "id": mid,
                "timestamp": ts if ts > 0.0 else time.time(),
                "time_str": m.get("time_str") or time.strftime("%H:%M:%S", time.localtime(ts if ts > 0.0 else time.time())),
                "sender_identity": sender,
                "text": text,
                "target_identities": targets,
            }
            self.chat_history.append(entry)

    def should_display_chat_message(self, msg: dict, state: Optional[dict] = None) -> bool:
        """
        Applies Viewer-side filtering:
          1. Mute All toggle
          2. Identity filtering (@<identity> directed messages are only shown if addressed to or sent by this Viewer's identity)
          3. RegEx Include filter
          4. RegEx Exclude filter
        """
        if self.chat_mute_all:
            return False
        if not isinstance(msg, dict):
            return False
        raw_text = str(msg.get("text") or "")
        sender_id = str(msg.get("sender_identity") or msg.get("sender") or "Unknown")
        targets = msg.get("target_identities")
        if not isinstance(targets, list):
            targets = mosfet_client.extract_chat_mentions(raw_text)

        # Viewer-side filtering by identity
        if targets:
            my_id = self.get_viewer_chat_identity(state).lower()
            self_id_override = self.chat_identity_store.self_identity.lower()
            target_lowers = {str(t).strip().lower() for t in targets if str(t).strip()}
            is_recipient = (my_id in target_lowers) or (bool(self_id_override) and self_id_override in target_lowers)
            is_sender = (sender_id.lower() == my_id) or (bool(self_id_override) and sender_id.lower() == self_id_override)
            if not (is_recipient or is_sender):
                return False

        disp_sender = self.chat_identity_store.resolve_display_name(sender_id)
        disp_text = self.chat_identity_store.replace_identities_with_names_in_text(raw_text)
        plain_text = strip_chat_formatting(disp_text)
        plain_raw = strip_chat_formatting(raw_text)
        searchable = f"{disp_sender} {sender_id} {plain_text} {plain_raw} {raw_text}"

        if self.chat_include_regex.strip():
            inc_re = compile_safe_chat_regex(self.chat_include_regex)
            if inc_re is None:
                return False
            if not inc_re.search(searchable):
                return False

        if self.chat_exclude_regex.strip():
            exc_re = compile_safe_chat_regex(self.chat_exclude_regex)
            if exc_re is not None and exc_re.search(searchable):
                return False

        return True

    def get_filtered_chat_messages(self, state: Optional[dict] = None) -> List[dict]:
        if state is None:
            state = self.current_state()
        if state and isinstance(state.get("chat"), dict):
            self._ingest_chat_messages_from_state(state["chat"])
        return [m for m in self.chat_history if self.should_display_chat_message(m, state)]

    def send_viewer_chat_message(self, text: Optional[str] = None) -> Optional[dict]:
        """Accepts typed message from user in Viewer and sends it to the Engine."""
        raw_msg = text if text is not None else self.chat_input_buffer
        clean_msg = mosfet_client.sanitize_chat_text(raw_msg)
        if not clean_msg:
            self.status_toast = "Chat: Cannot send empty message"
            return None
        sender_val = self.chat_identity_store.self_name or self.chat_identity_store.self_identity or self.get_viewer_chat_identity()
        payload = {
            "text": clean_msg,
            "sender": sender_val,
            "self_identity": self.chat_identity_store.self_identity,
            "self_name": self.chat_identity_store.self_name,
            "contacts": dict(self.chat_identity_store.contacts),
        }
        resp = self._send_engine_command(f"SEND_CHAT {json.dumps(payload)}")
        self.chat_input_buffer = ""
        self.chat_scroll_offset = 0
        if resp and isinstance(resp, dict) and (resp.get("ok") or resp.get("status") == "ok"):
            sent_msg = resp.get("message")
            if isinstance(sent_msg, dict):
                self._ingest_chat_messages_from_state({"messages": [sent_msg]})
            self.status_toast = "Chat: Message sent via Engine"
            return sent_msg

        # Offline / standalone fallback: convert names to identities locally so names are never exposed
        converted_text, targets = self.chat_identity_store.convert_names_to_identities_in_text(clean_msg)
        sender_id = self.chat_identity_store.self_identity or self.get_viewer_chat_identity()
        now_ts = time.time()
        next_id = (max((int(m.get("id") or 0) for m in self.chat_history), default=0) + 1)
        fallback_msg = {
            "id": next_id,
            "timestamp": now_ts,
            "time_str": time.strftime("%H:%M:%S", time.localtime(now_ts)),
            "sender_identity": mosfet_client.sanitize_chat_identity(sender_id) or "Dispatcher",
            "text": converted_text,
            "target_identities": targets,
        }
        self._ingest_chat_messages_from_state({"messages": [fallback_msg]})
        self.status_toast = "Chat: Message queued locally (Engine offline)"
        return fallback_msg

    def clear_viewer_chat_messages(self):
        """Clears all messages in the Chat element and notifies Engine."""
        self.chat_cleared_before_ts = time.time()
        max_id = max((int(m.get("id") or 0) for m in self.chat_history), default=0)
        state = self.current_state()
        if state and isinstance(state.get("chat"), dict):
            for m in state["chat"].get("messages", []):
                if isinstance(m, dict):
                    max_id = max(max_id, int(m.get("id") or 0))
            state["chat"]["messages"] = []
        self.chat_cleared_before_id = max(self.chat_cleared_before_id, max_id)
        self.chat_history.clear()
        self.chat_seen_keys.clear()
        self.chat_scroll_offset = 0
        self._send_engine_command("CLEAR_CHAT")
        self.status_toast = "Chat: Cleared all messages"

    def page_chat_up(self, step: Optional[int] = None):
        filtered = self.get_filtered_chat_messages()
        avail = max(1, getattr(self, "chat_avail_rows", 8))
        s = step if step is not None else max(1, avail - 1)
        max_off = max(0, len(filtered) - avail)
        self.chat_scroll_offset = min(max_off, self.chat_scroll_offset + s)
        self.last_scrolled_panel = "chat"
        self.status_toast = f"Chat: Paged up (+{self.chat_scroll_offset})"

    def page_chat_down(self, step: Optional[int] = None):
        avail = max(1, getattr(self, "chat_avail_rows", 8))
        s = step if step is not None else max(1, avail - 1)
        self.chat_scroll_offset = max(0, self.chat_scroll_offset - s)
        self.last_scrolled_panel = "chat"
        self.status_toast = f"Chat: Paged down (+{self.chat_scroll_offset})"

    def insert_chat_markup(self, tag_type: str):
        if tag_type == "b":
            self.chat_input_buffer += "[b][/b]"
        elif tag_type == "i":
            self.chat_input_buffer += "[i][/i]"
        elif tag_type == "u":
            self.chat_input_buffer += "[u][/u]"
        elif tag_type == "color":
            cname = CHAT_COLOR_CYCLE[self.chat_color_idx % len(CHAT_COLOR_CYCLE)]
            self.chat_color_idx += 1
            self.chat_input_buffer += f"[{cname}][/{cname}]"
        self.chat_active_field = "message"

    def open_chat_identity_modal(self, prefill_contact_id: str = ""):
        self.chat_id_modal_active = True
        self.chat_id_modal_buffers["self_identity"] = self.chat_identity_store.self_identity or self.get_viewer_chat_identity()
        self.chat_id_modal_buffers["self_name"] = self.chat_identity_store.self_name
        if prefill_contact_id:
            cid = mosfet_client.sanitize_chat_identity(prefill_contact_id)
            self.chat_id_modal_buffers["contact_identity"] = cid
            self.chat_id_modal_buffers["contact_name"] = self.chat_identity_store.contacts.get(cid, "")
            self.chat_id_modal_active_field = "contact_name"
        else:
            self.chat_id_modal_active_field = "self_name" if self.chat_id_modal_buffers["self_identity"] else "self_identity"
        self.status_toast = "Chat Identity & Name Manager: Tab to switch fields, Enter to Save, Esc to Close"

    def copy_selected_scroller_packets(self):
        hist_list = list(self.scroller_history)
        if not hist_list:
            self.status_toast = "No packets in scroller to copy."
            return
        if self.scroller_sel_start is not None and self.scroller_sel_end is not None:
            lo = max(0, min(self.scroller_sel_start, self.scroller_sel_end))
            hi = min(len(hist_list) - 1, max(self.scroller_sel_start, self.scroller_sel_end))
            selected_lines = hist_list[lo : hi + 1]
        else:
            selected_lines = [hist_list[idx] for idx, _ in self.scroller_line_rects if 0 <= idx < len(hist_list)]
        if selected_lines:
            self._copy_text_to_clipboard("\n".join(selected_lines))
            self.status_toast = f"Copied {len(selected_lines)} packet line(s) to clipboard!"

    def _close_research_ui(self):
        """Closes all WIU/CTC research panels, modals, and pickers when switching to Simple Monitoring mode."""
        self.wiu_timeline_open = False
        self.wiu_panel_wiu_id = None
        self.wiu_panel_elem_id = None
        self.ctc_panel_elem_id = None
        self.obs_train_modal_active = False
        self.obs_train_picking_track = False
        self.obs_sig_modal_active = False
        self.obs_sig_picking_signal = False
        self.confirm_start_over_active = False
        self.hovered_discovery_target = None

    def set_research_mode(self, enabled: bool, send_to_engine: bool = True) -> bool:
        """Switches between Simple Monitoring mode (`False`) and WIU/CTC Research mode (`True`)."""
        target = bool(enabled)
        self.research_mode = target
        if not target:
            self._close_research_ui()
        if send_to_engine:
            cmd = "SET_RESEARCH_MODE 1" if target else "SET_RESEARCH_MODE 0"
            resp = self._send_engine_command(cmd)
            if isinstance(resp, dict) and resp.get("ok"):
                self.research_mode = bool(resp.get("research_mode", target))
                if not self.research_mode:
                    self._close_research_ui()
                if isinstance(resp.get("current_state"), dict):
                    self._record_live_state(resp["current_state"])
        if self.research_mode:
            self.status_toast = "Mode: WIU/CTC Research ON (P=WIU Bits | C=CTC Bits | T=Timeline/Discoveries)"
        else:
            self.status_toast = "Mode: Simple Monitoring (fast packet display & train detection)"
        return self.research_mode

    def toggle_research_mode(self) -> bool:
        return self.set_research_mode(not bool(getattr(self, "research_mode", False)), send_to_engine=True)

    def _record_live_state(self, state: dict):
        incoming_fname = state.get("layout_filename")
        if "research_mode" in state:
            srv_rm = bool(state.get("research_mode"))
            if getattr(self, "research_mode", False) and not srv_rm:
                self._close_research_ui()
            self.research_mode = srv_rm
        if state.get("thanks_text") and not self.thanks_text:
            self.thanks_text = str(state["thanks_text"]).strip()
        if isinstance(state.get("rrdata"), dict) and state["rrdata"]:
            self.rrdata.update({str(k): str(v) for k, v in state["rrdata"].items()})
        sc = state.get("packet_scroller")
        if isinstance(sc, dict) and sc.get("entries"):
            self._ingest_scroller_entries(list(sc["entries"]))
        chat_st = state.get("chat")
        if isinstance(chat_st, dict):
            self._ingest_chat_messages_from_state(chat_st)
        self._apply_local_temp_overrides_to_state(state)
        if incoming_fname and incoming_fname != self.prefs.layout_filename:
            if self.prefs.layout_filename != "default_layout.json":
                self.save_preferences()
            self.prefs.set_layout_filename(incoming_fname)
            self._apply_saved_view()

        if incoming_fname and incoming_fname != getattr(self, "last_centered_layout_fname", None):
            self.last_centered_layout_fname = incoming_fname
            if not self._apply_saved_view():
                if state.get("elements"):
                    self.center_view_on_layout(state)
                    self.has_centered_on_layout = True
        elif not getattr(self, "has_centered_on_layout", False) and state.get("elements"):
            if not self._apply_saved_view():
                self.center_view_on_layout(state)
                self.has_centered_on_layout = True

        sig = self._compute_state_signature(state)
        st_ts = float(state.get("timestamp") or 0.0)
        if st_ts > 0.0:
            self._last_state_engine_time = st_ts
            self._last_state_local_time = time.time()
        if sig == self.last_signature and self.live_history:
            self.live_history[-1] = state
            return

        self.last_signature = sig
        self.live_history.append(state)

    def current_state(self) -> Optional[dict]:
        if self.paused and self.paused_history:
            idx = max(0, min(self.paused_idx, len(self.paused_history) - 1))
            return self.paused_history[idx]
        if self.live_history:
            return self.live_history[-1]
        return None

    def get_reference_now(self, state: Optional[dict] = None) -> float:
        if self.paused:
            if state:
                return float(state.get("timestamp") or time.time())
            return time.time()
        if getattr(self, "_last_state_engine_time", 0.0) > 0.0:
            elapsed = time.time() - getattr(self, "_last_state_local_time", time.time())
            return self._last_state_engine_time + elapsed
        if state and state.get("timestamp"):
            return float(state["timestamp"])
        return time.time()

    def _toggle_pause(self):
        if not self.paused:
            if not self.live_history:
                return
            self.paused_history = copy.deepcopy(list(self.live_history))
            self.paused_idx = len(self.paused_history) - 1
            self.paused = True
            self.status_toast = f"PAUSED (Frozen copy: {self.paused_idx + 1}/{len(self.paused_history)})"
        else:
            self._resume_live()

    def _resume_live(self):
        self.paused = False
        self.paused_history = None
        self.paused_idx = 0
        self.status_toast = "Resumed LIVE frame (discarded paused history copy)"

    def _step_history(self, delta: int):
        if not self.paused:
            if not self.live_history:
                return
            self.paused_history = copy.deepcopy(list(self.live_history))
            self.paused_idx = len(self.paused_history) - 1
            self.paused = True

        if self.paused_history:
            self.paused_idx = max(0, min(len(self.paused_history) - 1, self.paused_idx + delta))
            self.status_toast = f"PAUSED History Frame: {self.paused_idx + 1} / {len(self.paused_history)}"

    # -----------------------------------------------------------------
    # Coordinate Transforms & Inactivity Fade Helper
    # -----------------------------------------------------------------
    def logical_to_world(self, lx: float, ly: float) -> Tuple[float, float]:
        return lx * LOGICAL_GRID_SCALE, ly * LOGICAL_GRID_SCALE

    def world_to_screen(self, wx: float, wy: float) -> Tuple[int, int]:
        return int(wx * self.zoom + self.cam_x), int(wy * self.zoom + self.cam_y)

    def logical_to_screen(self, lx: float, ly: float) -> Tuple[int, int]:
        s = LOGICAL_GRID_SCALE * self.zoom
        return int(lx * s + self.cam_x), int(ly * s + self.cam_y)

    def screen_to_logical(self, sx: int, sy: int) -> Tuple[float, float]:
        wx = (sx - self.cam_x) / self.zoom
        wy = (sy - self.cam_y) / self.zoom
        return wx / LOGICAL_GRID_SCALE, wy / LOGICAL_GRID_SCALE

    def get_elem_logical_pos(self, el: dict) -> Tuple[float, float]:
        ovr = self.prefs.overrides.get(el["id"]) if self.prefs.overrides else None
        if ovr and "x" in ovr and "y" in ovr:
            return float(ovr["x"]), float(ovr["y"])
        return float(el.get("x", 0)), float(el.get("y", 0))

    def get_elem_label(self, el: dict) -> str:
        return self.prefs.get_label(el["id"], el.get("label", el["id"]))

    def get_minimal_elem_display_label(self, el: dict) -> Tuple[str, int]:
        """
        Returns minimal (display_text, font_delta) for Viewer canvas captions:
          - Strips any <fn+-N> relative font-size adjustment tag and returns its delta.
          - If a display name is specified, returns ONLY that name.
          - If no name is specified (empty), returns ONLY the Element ID.
        """
        raw_lbl = str(self.get_elem_label(el) or "").strip()
        clean_name, font_delta = parse_label_font_tag(raw_lbl)
        eid = str(el.get("id", ""))
        return (clean_name if clean_name else eid), font_delta

    @staticmethod
    def is_element_ctc_driven(el: dict) -> bool:
        """True when this element's current status came from CTC (never times out, 5x fade window)."""
        if not isinstance(el, dict):
            return False
        return bool(el.get("status_source") == "ctc" or el.get("ctc_status_driven"))

    def get_element_fade_timeout(self, el: dict) -> float:
        """CTC status fades over 5x the configured PTC timeout; PTC uses stale_timeout_sec."""
        base = max(1.0, float(self.stale_timeout_sec))
        return base * 5.0 if self.is_element_ctc_driven(el) else base

    def get_element_fade_metrics(self, el: dict, ref_now: float) -> Tuple[bool, float, float, float]:
        """
        Returns (is_stale, age_sec, eff_age_sec, fade_ratio) for an element:
          - PTC elements fade from 3.5s to `stale_timeout_sec` and become stale at `stale_timeout_sec`.
          - CTC elements NEVER time out (`is_stale=False`) and stretch the entire fade curve 5x
            (`eff_age = age / 5.0`, holding full color up to 17.5s and fading cleanly over `5 * stale_timeout_sec`).
        """
        last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)
        if last_ts <= 0.0:
            return True, 999.0, 999.0, 1.0
        age = max(0.0, ref_now - last_ts)
        is_ctc = self.is_element_ctc_driven(el)
        scale = 5.0 if is_ctc else 1.0
        eff_age = age / scale
        is_stale = False if is_ctc else (age >= self.stale_timeout_sec)
        if eff_age < 3.5:
            fade_ratio = 0.0
        else:
            fade_ratio = min(1.0, max(0.0, (eff_age - 3.5) / max(1.0, self.stale_timeout_sec - 3.5)))
        return is_stale, age, eff_age, fade_ratio

    def get_element_inactivity(self, el: dict, ref_now: float) -> Tuple[bool, float]:
        last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)
        if last_ts <= 0.0:
            return True, 999.0
        age = max(0.0, ref_now - last_ts)
        # CTC status NEVER times out to stale — it persists until changed by PTC or another CTC packet.
        if self.is_element_ctc_driven(el):
            return False, age
        return (age >= self.stale_timeout_sec), age

    def _get_adjusted_font(self, base_size: int, font_delta: int = 0, bold: bool = False):
        sz = max(5, min(72, int(base_size) + int(font_delta)))
        key = (sz, bool(bold))
        if not hasattr(self, "_elem_label_font_cache"):
            self._elem_label_font_cache = {}
        if key not in self._elem_label_font_cache:
            self._elem_label_font_cache[key] = _CachedFont(
                pygame.font.SysFont("Consolas,DejaVu Sans Mono,monospace", sz, bold=bold)
            )
        return self._elem_label_font_cache[key]

    def _get_panel_bg_surface(
        self,
        w: int,
        h: int,
        fill_rgba: tuple,
        border_rgb: Optional[tuple] = None,
        hdr_h: int = 0,
        hdr_rgba: Optional[tuple] = None,
        border_radius: int = 6,
        line_edge: Optional[Tuple[str, tuple, int]] = None,
    ) -> pygame.Surface:
        cache = getattr(self, "_panel_bg_cache", None)
        if cache is None:
            cache = {}
            self._panel_bg_cache = cache
        key = (w, h, fill_rgba, border_rgb, hdr_h, hdr_rgba, border_radius, line_edge)
        surf = cache.get(key)
        if surf is None:
            if len(cache) >= 32:
                cache.clear()
            surf = pygame.Surface((w, h), pygame.SRCALPHA)
            surf.fill(fill_rgba)
            if border_rgb is not None:
                pygame.draw.rect(surf, border_rgb, (0, 0, w, h), 1, border_radius=border_radius)
            if hdr_h > 0 and hdr_rgba is not None:
                pygame.draw.rect(
                    surf, hdr_rgba, (1, 1, max(1, w - 2), hdr_h),
                    border_top_left_radius=max(0, border_radius - 1),
                    border_top_right_radius=max(0, border_radius - 1),
                )
            if line_edge is not None:
                edge_pos, l_col, l_w = line_edge
                if edge_pos == "bottom":
                    pygame.draw.line(surf, l_col, (0, h - 1), (w, h - 1), l_w)
                elif edge_pos == "top":
                    pygame.draw.line(surf, l_col, (0, 0), (w, 0), l_w)
            cache[key] = surf
        return surf

    def _get_telem_scratch_surface(self, name: str, w: int, h: int) -> pygame.Surface:
        cache = getattr(self, "_telem_scratch_surfs", None)
        if cache is None:
            cache = {}
            self._telem_scratch_surfs = cache
        entry = cache.get(name)
        if entry is not None and entry[0] == (w, h):
            return entry[1]
        surf = pygame.Surface((w, h), pygame.SRCALPHA)
        cache[name] = ((w, h), surf)
        return surf

    def _get_element_label_font(self, bold: bool = False, font_delta: int = 0) -> pygame.font.Font:
        """Returns a reduced, zoom-scaled font (clamped to [7, 14] before <fn+-N> delta) for track, signal, and turnout names."""
        base_sz = max(7, min(14, int(round(9.0 * self.zoom))))
        return self._get_adjusted_font(base_sz, font_delta=font_delta, bold=bold)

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

    def render_aged_label(self, text: str, el: dict, ref_now: float, active_rgb: Tuple[int, int, int] = (245, 250, 255), font_delta: int = 0) -> pygame.Surface:
        is_stale, age, eff_age, ratio = self.get_element_fade_metrics(el, ref_now)
        use_zoom_font = el.get("elem_type") in ("track", "signal", "turnout")
        if eff_age < 3.5:
            if use_zoom_font:
                font = self._get_element_label_font(bold=True, font_delta=font_delta)
            else:
                font = self._get_adjusted_font(12, font_delta=font_delta, bold=True) if font_delta else self.font_sm_bold
            return self._render_cached_text(font, text, active_rgb)

        barely_visible_gray = (52, 58, 68)
        r = int(active_rgb[0] * (1.0 - ratio) + barely_visible_gray[0] * ratio) & ~3
        g = int(active_rgb[1] * (1.0 - ratio) + barely_visible_gray[1] * ratio) & ~3
        b = int(active_rgb[2] * (1.0 - ratio) + barely_visible_gray[2] * ratio) & ~3
        is_bold = ratio < 0.35
        if use_zoom_font:
            font = self._get_element_label_font(bold=is_bold, font_delta=font_delta)
        elif font_delta:
            font = self._get_adjusted_font(12, font_delta=font_delta, bold=is_bold)
        else:
            font = self.font_sm_bold if is_bold else self.font_sm_thin
        return self._render_cached_text(font, text, (r, g, b))

    def _get_label_rect(self, sx: int, sy: int, w: int, h: int, pos: str, offset: int) -> Tuple[int, int]:
        """Returns (x, y) top-left coordinates for blitting a label relative to element center (sx, sy)."""
        p = str(pos).lower()
        if p == "bottom":
            return (sx - w // 2, sy + offset)
        if p == "left":
            return (sx - offset - w, sy - h // 2)
        if p == "right":
            return (sx + offset, sy - h // 2)
        # default top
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

    def center_view_on_layout(self, state: Optional[dict] = None):
        """Centers the camera view to the center-of-mass (centroid) of all layout elements."""
        if state is None:
            state = self.current_state()
        elements = state.get("elements", {}) if isinstance(state, dict) else {}
        if not elements and hasattr(self, "raw_layout") and isinstance(self.raw_layout, dict):
            raw_elems = self.raw_layout.get("elements", [])
            elements = {el["id"]: el for el in raw_elems if isinstance(el, dict) and "id" in el}

        if not elements:
            self.cam_x = 55.0
            self.cam_y = 75.0
            return

        candidates = [
            el for el in elements.values()
            if el.get("elem_type") not in ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel")
        ]
        if not candidates:
            candidates = list(elements.values())

        pts = []
        for el in candidates:
            if el.get("elem_type") == "track":
                p0, p1 = self._get_track_endpoints_logical(el)
                pts.append(p0)
                pts.append(p1)
            else:
                pts.append(self.get_elem_logical_pos(el))

        if not pts:
            pts = [self.get_elem_logical_pos(el) for el in candidates]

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

    def _apply_saved_view(self) -> bool:
        """Applies saved pan and zoom from user preferences if available."""
        if hasattr(self, "emp_col_widths"):
            self.emp_col_widths = self.prefs.get_emp_col_widths(
                getattr(self, "emp_col_resize_elem_id", "SYS_EMP_PANEL") or "SYS_EMP_PANEL"
            )
        if hasattr(self, "emp_history_size"):
            self.emp_history_size = None
        v = self.prefs.get_view()
        if v:
            try:
                self.cam_x = float(v["cam_x"])
                self.cam_y = float(v["cam_y"])
                self.zoom = max(self.min_zoom, min(self.max_zoom, float(v["zoom"])))
                self.has_centered_on_layout = True
                return True
            except (ValueError, TypeError):
                pass
        return False

    def save_preferences(self):
        """Persists current user preferences including canvas pan and zoom."""
        self.prefs.set_view(self.cam_x, self.cam_y, self.zoom)
        if getattr(self, "emp_col_widths", None):
            self.prefs.set_emp_col_widths(
                getattr(self, "emp_col_resize_elem_id", "SYS_EMP_PANEL") or "SYS_EMP_PANEL",
                self.emp_col_widths,
            )
        if getattr(self, "emp_history_size", None):
            self.prefs.set_size("SYS_EMP_HISTORY", self.emp_history_size[0], self.emp_history_size[1])
        self.prefs.save()

    def get_panel_base_size(self, sys_key: str, panel: dict) -> Tuple[int, int]:
        def_w = int(panel.get("width") or (580 if sys_key == "packet_scroller" else (460 if sys_key == "chat" else (450 if sys_key == "address_table" else (640 if sys_key == "emp_panel" else 680)))))
        def_h = int(panel.get("height") or (195 if sys_key == "packet_scroller" else (220 if sys_key == "chat" else (210 if sys_key == "emp_panel" else 165))))
        if sys_key == "train_scroller" and def_w < 640:
            def_w = 680
        return self.prefs.get_size(panel["id"], def_w, def_h)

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
        state = self.current_state()
        if not state: return None

        for sys_key in ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel"):
            panel = state.get(sys_key)
            if panel:
                lx, ly = self.get_elem_logical_pos(panel)
                px, py = self.logical_to_screen(lx, ly)
                pw, ph = self.get_panel_base_size(sys_key, panel)
                rect = pygame.Rect(px, py, int(pw * self.zoom), int(ph * self.zoom))
                if rect.collidepoint(sx, sy):
                    return panel["id"]

        elements = state.get("elements", {})
        best_id = None
        best_dist = max(15.0, 18.0 * self.zoom)
        mlx, mly = self.screen_to_logical(sx, sy)
        max_log_r = best_dist / max(1e-3, LOGICAL_GRID_SCALE * self.zoom) + 0.5
        for eid, el in elements.items():
            etype = el.get("elem_type")
            lx, ly = self.get_elem_logical_pos(el)
            if etype in ("ptc_datetime", "date_time", "datetime"):
                ex, ey = self.logical_to_screen(lx, ly)
                ew = int((el.get("width") or 220) * self.zoom)
                eh = int((el.get("height") or 46) * self.zoom)
                if pygame.Rect(ex, ey, ew, eh).collidepoint(sx, sy):
                    return eid
                continue
            if etype == "track":
                half_span = max(0.5, float(el.get("length_miles", 0.5) or 0.5) * 2.0) + max_log_r
                if abs(lx - mlx) > half_span or abs(ly - mly) > half_span:
                    continue
                p0, p1 = self._get_track_endpoints_logical(el)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                dist = self._dist_to_segment_px(sx, sy, s0[0], s0[1], s1[0], s1[1])
            else:
                if abs(lx - mlx) > max_log_r or abs(ly - mly) > max_log_r:
                    continue
                ex, ey = self.logical_to_screen(lx, ly)
                dist = math.hypot(sx - ex, sy - ey)
            if dist <= best_dist:
                best_dist = dist
                best_id = eid
        return best_id

    def pick_layout_element_at_screen(self, sx: int, sy: int) -> Optional[str]:
        state = self.current_state()
        if not state: return None
        elements = state.get("elements", {})
        best_id = None
        best_dist = max(15.0, 18.0 * self.zoom)
        mlx, mly = self.screen_to_logical(sx, sy)
        max_log_r = best_dist / max(1e-3, LOGICAL_GRID_SCALE * self.zoom) + 0.5
        for eid, el in elements.items():
            etype = el.get("elem_type")
            lx, ly = self.get_elem_logical_pos(el)
            if etype in ("ptc_datetime", "date_time", "datetime"):
                ex, ey = self.logical_to_screen(lx, ly)
                ew = int((el.get("width") or 220) * self.zoom)
                eh = int((el.get("height") or 46) * self.zoom)
                if pygame.Rect(ex, ey, ew, eh).collidepoint(sx, sy):
                    return eid
                continue
            if etype == "track":
                half_span = max(0.5, float(el.get("length_miles", 0.5) or 0.5) * 2.0) + max_log_r
                if abs(lx - mlx) > half_span or abs(ly - mly) > half_span:
                    continue
                p0, p1 = self._get_track_endpoints_logical(el)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                dist = self._dist_to_segment_px(sx, sy, s0[0], s0[1], s1[0], s1[1])
            else:
                if abs(lx - mlx) > max_log_r or abs(ly - mly) > max_log_r:
                    continue
                ex, ey = self.logical_to_screen(lx, ly)
                dist = math.hypot(sx - ex, sy - ey)
            if dist <= best_dist:
                best_dist = dist
                best_id = eid
        return best_id

    def _format_element_tooltip(self, el: dict) -> str:
        if not el or not isinstance(el, dict):
            return ""
        eid = el.get("id", "")
        etype = el.get("elem_type", "")
        lbl = el.get("label", "")
        wiu_id = el.get("wiu_id", None)
        radio_id = el.get("radio_id", None)
        node_id = el.get("node_id", None)
        if node_id is None:
            node_id = el.get("_node_id_", None)
        channel = el.get("channel", None)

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

        avg_rssi = el.get("avg_rssi", el.get("rssi_avg"))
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

    def _draw_element_hover_tooltip(self, state: Optional[dict]):
        if not state or self.show_coverage_map or self.train_assign_active:
            return
        if getattr(self, 'is_panning', False) or getattr(self, 'dragging_id', None) or getattr(self, 'resizing_panel_id', None):
            return

        mx, my = pygame.mouse.get_pos()
        hud_h = 32
        footer_h = 24
        if my < hud_h or my > self.height - footer_h:
            return

        # Don't show if mouse is inside telemetry panels
        for sys_key in ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel"):
            panel = state.get(sys_key)
            if panel:
                lx, ly = self.get_elem_logical_pos(panel)
                px, py = self.logical_to_screen(lx, ly)
                pw, ph = self.get_panel_base_size(sys_key, panel)
                if pygame.Rect(px, py, int(pw * self.zoom), int(ph * self.zoom)).collidepoint(mx, my):
                    return

        # Don't show if mouse is over readonly inspector or CTC bits panel
        if getattr(self, "inspector_rect", None) and self.readonly_inspector_id and self.inspector_rect.collidepoint(mx, my):
            return
        if getattr(self, "ctc_panel_rect", None) and self.ctc_panel_elem_id and self.ctc_panel_rect.collidepoint(mx, my):
            return

        hov_id = self.pick_layout_element_at_screen(mx, my)
        elements = state.get("elements", {})
        if not hov_id or hov_id not in elements:
            return

        el = elements[hov_id]
        tip_txt = self._format_element_tooltip(el)
        if not tip_txt:
            return

        font = getattr(self, "font_sm_thin", self.font_sm)
        txt_surf = font.render(tip_txt, True, (240, 245, 255))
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

    # -----------------------------------------------------------------
    # Event Handling
    # -----------------------------------------------------------------
    def handle_events(self) -> bool:
        events = pygame.event.get()
        for event in events:
            if event.type == pygame.QUIT:
                return False
            elif event.type == pygame.VIDEORESIZE:
                self.width, self.height = event.w, event.h
                self.screen = pygame.display.set_mode((self.width, self.height), pygame.RESIZABLE)
            elif event.type == getattr(pygame, "DROPFILE", -1):
                self.handle_dropped_file(getattr(event, "file", None))
            elif event.type == pygame.KEYDOWN:
                if self.local_layout_prompt_active:
                    self._handle_local_layout_prompt_keydown(event)
                    continue
                elif self.banc_coverage_modal:
                    if event.key in (pygame.K_ESCAPE, pygame.K_b):
                        self.close_banc_coverage_modal()
                    else:
                        if hasattr(self.banc_coverage_modal, "handle_key_down"):
                            self.banc_coverage_modal.handle_key_down(event)
                        else:
                            self.banc_coverage_modal.handle_key(event.key, event.unicode)
                    continue
                elif self.show_coverage_map:
                    if event.key in (pygame.K_ESCAPE, pygame.K_m):
                        self.show_coverage_map = False
                        self.status_toast = "Coverage Map closed"
                    elif event.key == pygame.K_f:
                        self.coverage_map_view.trigger_action("fit_all")
                    elif event.key == pygame.K_s:
                        self.coverage_map_view.trigger_action("toggle_layer")
                    elif event.key == pygame.K_d:
                        self.coverage_map_view.trigger_action("toggle_measure")
                    elif event.key == pygame.K_c:
                        self.coverage_map_view.trigger_action("clear_measure")
                    elif event.key in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS):
                        self.coverage_map_view.trigger_action("zoom_in")
                    elif event.key in (pygame.K_MINUS, pygame.K_UNDERSCORE, pygame.K_KP_MINUS):
                        self.coverage_map_view.trigger_action("zoom_out")
                elif self.confirm_start_over_active:
                    self._handle_start_over_keydown(event)
                elif self.chat_id_modal_active:
                    self._handle_chat_id_modal_keydown(event)
                elif self.obs_sig_modal_active:
                    self._handle_obs_sig_keydown(event)
                elif self.obs_train_modal_active:
                    self._handle_obs_train_keydown(event)
                elif self.train_assign_active:
                    self._handle_train_assign_keydown(event)
                elif self.renaming_active:
                    self._handle_rename_keydown(event)
                elif self.readonly_inspector_id and self.inspector_active_field:
                    self._handle_inspector_edit_keydown(event)
                elif self.chat_active_field:
                    self._handle_chat_field_keydown(event)
                else:
                    if not self._handle_global_keydown(event):
                        return False
            elif event.type == pygame.MOUSEWHEEL:
                if self.banc_coverage_modal:
                    mx, my = pygame.mouse.get_pos()
                    if hasattr(self.banc_coverage_modal, "handle_scroll"):
                        self.banc_coverage_modal.handle_scroll(event.y, mx, my)
                    elif hasattr(self.banc_coverage_modal, "handle_mouse_wheel"):
                        self.banc_coverage_modal.handle_mouse_wheel(event)
                    continue
                if self.show_coverage_map:
                    vp = pygame.Rect(0, 46, self.width, self.height - 46)
                    self.coverage_map_view.handle_mouse_wheel(event, vp)
                    continue
                mx, my = pygame.mouse.get_pos()
                factor = 1.14 if event.y > 0 else (1.0 / 1.14)
                if self.wiu_timeline_open and self.wiu_timeline_rect.width > 0 and self.wiu_timeline_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "wiu_timeline"
                    step_px = 36 if not (pygame.key.get_mods() & pygame.KMOD_SHIFT) else 120
                    delta_px = -step_px if event.y > 0 else step_px
                    self.wiu_timeline_scroll_y = max(0, min(self.wiu_timeline_max_scroll_y, self.wiu_timeline_scroll_y + delta_px))
                elif self.scroller_panel_rect.width > 0 and self.scroller_panel_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "packet_scroller"
                    step = 3 if not (pygame.key.get_mods() & pygame.KMOD_SHIFT) else 10
                    delta = -step if event.y > 0 else step
                    self.scroller_scroll_offset = max(0, min(max(0, len(self.scroller_history) - 1), self.scroller_scroll_offset + delta))
                elif self.addr_table_panel_rect.width > 0 and self.addr_table_panel_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "address_table"
                    page_step = max(1, getattr(self, "addr_table_avail_rows", 10))
                    step = 3 if not (pygame.key.get_mods() & pygame.KMOD_SHIFT) else page_step
                    delta = -step if event.y > 0 else step
                    max_scroll = max(0, getattr(self, "addr_table_total_items", 0) - page_step)
                    self.wiu_scroll_offset = max(0, min(max_scroll, self.wiu_scroll_offset + delta))
                elif self.train_board_panel_rect.width > 0 and self.train_board_panel_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "train_board"
                    page_step = max(1, getattr(self, "train_board_avail_rows", 8))
                    step = 2 if not (pygame.key.get_mods() & pygame.KMOD_SHIFT) else page_step
                    delta = -step if event.y > 0 else step
                    max_scroll = max(0, getattr(self, "train_board_total_items", 0) - page_step)
                    self.train_board_scroll_offset = max(0, min(max_scroll, self.train_board_scroll_offset + delta))
                elif self.chat_panel_rect.width > 0 and self.chat_panel_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "chat"
                    step = 2 if not (pygame.key.get_mods() & pygame.KMOD_SHIFT) else max(1, self.chat_avail_rows - 1)
                    if event.y > 0:
                        self.page_chat_up(step)
                    else:
                        self.page_chat_down(step)
                elif self.emp_history_conv_key and self.emp_history_rect.width > 0 and self.emp_history_rect.collidepoint(mx, my):
                    if event.y != 0:
                        step_px = 48 if (pygame.key.get_mods() & pygame.KMOD_SHIFT) else 24
                        max_sc = max(0, int(getattr(self, "emp_history_max_scroll", 0) or 0))
                        self.emp_history_scroll = max(0, min(max_sc, self.emp_history_scroll + (-step_px if event.y > 0 else step_px)))
                elif self.emp_panel_rect.width > 0 and self.emp_panel_rect.collidepoint(mx, my):
                    self._handle_emp_panel_wheel(
                        mx,
                        my,
                        event_y=int(getattr(event, "y", 0) or 0),
                        event_x=int(getattr(event, "x", 0) or 0),
                        shift_down=bool(pygame.key.get_mods() & pygame.KMOD_SHIFT),
                    )
                elif (
                    (self.map_selected_id or self.map_selected_gps)
                    and self.map_inset_rect.width > 0
                    and self.map_inset_rect.collidepoint(mx, my)
                ):
                    if event.y != 0:
                        self._adjust_map_inset_zoom(1 if event.y > 0 else -1)
                else:
                    self.zoom_at_cursor((mx, my), factor)
            elif event.type == pygame.MOUSEBUTTONDOWN:
                if event.button == 1 and self._handle_hud_button_click(*event.pos):
                    continue
                if self.local_layout_prompt_active:
                    if event.button == 1 and self._handle_local_layout_prompt_mouse_down(event.pos):
                        continue
                if self.banc_coverage_modal:
                    self.banc_coverage_modal.handle_mouse_down(event.pos, event.button)
                    continue
                if self.confirm_start_over_active:
                    self._handle_start_over_mouse_down(event)
                    continue
                if self.chat_id_modal_active:
                    self._handle_chat_id_modal_mouse_down(event)
                    continue
                if self.obs_sig_modal_active:
                    self._handle_obs_sig_mouse_down(event)
                    continue
                if self.obs_train_modal_active:
                    self._handle_obs_train_mouse_down(event)
                    continue
                if self.train_assign_active:
                    self._handle_train_assign_mouse_down(event)
                    continue
                self._handle_mouse_down(event)
            elif event.type == pygame.MOUSEBUTTONUP:
                if self.banc_coverage_modal:
                    self.banc_coverage_modal.handle_mouse_up(event.pos, event.button)
                    continue
                self._handle_mouse_up(event)
            elif event.type == pygame.MOUSEMOTION:
                if self.banc_coverage_modal:
                    self.banc_coverage_modal.handle_mouse_move(event.pos)
                    continue
                if self.show_coverage_map:
                    vp = pygame.Rect(0, 46, self.width, self.height - 46)
                    self.coverage_map_view.handle_mouse_motion(event, vp)
                self._handle_mouse_motion(event)

        pan_moved = False
        if not self.renaming_active and not self.train_assign_active and not self.obs_train_modal_active and not self.obs_sig_modal_active and not self.chat_id_modal_active and not self.chat_active_field and not self.banc_coverage_modal and not self.local_layout_prompt_active and not self.confirm_start_over_active:
            keys = pygame.key.get_pressed()
            pan_speed = 10.0
            if keys[pygame.K_LEFT]: self.cam_x += pan_speed; pan_moved = True
            if keys[pygame.K_RIGHT]: self.cam_x -= pan_speed; pan_moved = True
            if keys[pygame.K_UP]: self.cam_y += pan_speed; pan_moved = True
            if keys[pygame.K_DOWN]: self.cam_y -= pan_speed; pan_moved = True

        self._last_events_had_activity = bool(events) or pan_moved
        return True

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
        self._send_engine_command(f"DELETE_TRAIN {train_key}")
        self.status_toast = f"Deleted train '{train_key}' from list"

    def delete_emp_conversation(self, conv_key: str):
        """Deletes an EMP conversation row from the panel (optimistically locally and on Engine)."""
        ck = str(conv_key or "").strip()
        if not ck:
            return
        with self.emp_history_lock:
            self.emp_history_cache.pop(ck, None)
        if self.emp_history_conv_key == ck:
            self.emp_history_conv_key = None
            self.emp_history_dragging = False
        if self.map_selected_conv_key == ck:
            self.map_selected_conv_key = None
            self.map_selected_gps = None
            self.map_selected_label = ""
        self._send_engine_command(f"DELETE_EMP_CONVERSATION {ck}")
        cur_st = self.current_state()
        if isinstance(cur_st, dict) and isinstance(cur_st.get("emp_panel"), dict):
            ep_d = cur_st["emp_panel"]
            old_entries = list(ep_d.get("entries") or [])
            new_entries = [e for e in old_entries if str(e.get("conv_key") or "") != ck]
            if len(new_entries) != len(old_entries):
                ep_d["entries"] = new_entries
                ep_d["total_conversations"] = len(new_entries)
        self.status_toast = f"Removed EMP message '{ck.replace('->', ' -> ')}' from panel"

    def _submit_train_assignment(self):
        if not self.train_assign_trn_key:
            self.train_assign_active = False
            return
        aid = self.train_assign_buffers.get("assigned_id", "").strip()
        aname = self.train_assign_buffers.get("assigned_name", "").strip()
        payload = {
            "train_key": self.train_assign_trn_key,
            "assigned_id": aid if aid else None,
            "assigned_name": aname if aname else None,
        }
        self._send_engine_command(f"ASSIGN_TRAIN_INFO {json.dumps(payload)}")
        self.train_assign_active = False
        self.status_toast = f"Assigned {self.train_assign_trn_key}: ID='{aid}', Name='{aname}'"

    def _handle_train_assign_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_train_assignment()
        elif event.key == pygame.K_ESCAPE:
            self.train_assign_active = False
            self.status_toast = "Train assignment cancelled"
        elif event.key == pygame.K_TAB:
            self.train_assign_active_field = "assigned_name" if self.train_assign_active_field == "assigned_id" else "assigned_id"
        elif event.key == pygame.K_BACKSPACE:
            fld = self.train_assign_active_field
            if event.mod & pygame.KMOD_CTRL:
                self.train_assign_buffers[fld] = ""
            else:
                self.train_assign_buffers[fld] = self.train_assign_buffers.get(fld, "")[:-1]
        else:
            if event.unicode and event.unicode.isprintable():
                fld = self.train_assign_active_field
                self.train_assign_buffers[fld] = self.train_assign_buffers.get(fld, "") + event.unicode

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
            return
        if hasattr(self, "_train_assign_name_rect") and self._train_assign_name_rect.collidepoint(mx, my):
            self.train_assign_active_field = "assigned_name"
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
        id_text = self.train_assign_buffers.get("assigned_id", "")
        cursor_id = "|" if (self.train_assign_active_field == "assigned_id" and (int(time.time() * 2) % 2 == 0)) else ""
        self.screen.blit(self.font_sm.render(id_text + cursor_id, True, (240, 245, 255)), (box_x + 24, box_y + 70))

        lbl_name = "Train Name / Symbol (e.g. BNSF 7842):"
        self.screen.blit(self.font_sm_bold.render(lbl_name, True, (170, 195, 225)), (box_x + 18, box_y + 100))
        self._train_assign_name_rect = pygame.Rect(box_x + 18, box_y + 120, box_w - 36, 26)
        name_border = (80, 220, 255) if self.train_assign_active_field == "assigned_name" else (65, 80, 105)
        pygame.draw.rect(self.screen, (12, 16, 24), self._train_assign_name_rect, border_radius=4)
        pygame.draw.rect(self.screen, name_border, self._train_assign_name_rect, 1 if self.train_assign_active_field != "assigned_name" else 2, border_radius=4)
        name_text = self.train_assign_buffers.get("assigned_name", "")
        cursor_name = "|" if (self.train_assign_active_field == "assigned_name" and (int(time.time() * 2) % 2 == 0)) else ""
        self.screen.blit(self.font_sm.render(name_text + cursor_name, True, (240, 245, 255)), (box_x + 24, box_y + 124))

        # Help string cleanly positioned on its own line above buttons
        hint_txt = "Tab: Switch Field   |   Enter: Save   |   Esc: Cancel"
        self.screen.blit(self.font_sm_thin.render(hint_txt, True, (135, 155, 180)), (box_x + 18, box_y + 158))

        # Bottom Action Buttons row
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
        self._train_assign_cancel_rect = pygame.Rect(box_x + box_w - 95, btn_y, 77, btn_h)
        pygame.draw.rect(self.screen, (65, 45, 45), self._train_assign_cancel_rect, border_radius=4)
        pygame.draw.rect(self.screen, (180, 100, 100), self._train_assign_cancel_rect, 1, border_radius=4)
        cancel_lbl = self.font_sm_bold.render("Cancel", True, (220, 220, 220))
        self.screen.blit(cancel_lbl, (self._train_assign_cancel_rect.x + (77 - cancel_lbl.get_width()) // 2, btn_y + 6))

    # -----------------------------------------------------------------
    # Observed Train Modal + Creator-Style Track Picker (WIU/CTC Monitor)
    # -----------------------------------------------------------------
    @staticmethod
    def _default_dirs_for_track_orientation(orientation: str) -> List[str]:
        ori = str(orientation or "E-W").upper()
        if ori == "N-S":
            return ["N", "S", "E", "W", "NE", "NW", "SE", "SW"]
        if ori == "NE-SW":
            return ["NE", "SW", "E", "W", "N", "S", "NW", "SE"]
        if ori == "NW-SE":
            return ["NW", "SE", "E", "W", "N", "S", "NE", "SW"]
        return ["E", "W", "N", "S", "NE", "NW", "SE", "SW"]

    def _open_observed_train_modal(self):
        state = self.current_state() or {}
        existing_obs = ((state.get("wiu_research") or {}).get("observed_trains") or [])
        next_num = len(existing_obs) + 1
        self.obs_train_edit_obs_id = None
        self.obs_train_modal_active = True
        self.obs_train_modal_dragging = False
        self.obs_train_picking_track = True
        self.obs_train_active_field = "name"
        self.obs_train_buffers = {
            "name": f"OBS-{next_num}",
            "track_id": "",
            "direction": "E",
        }
        # Pre-select currently selected track if one is selected on layout
        if self.selected_id and self.selected_id in (state.get("elements") or {}):
            sel_el = state["elements"][self.selected_id]
            if sel_el.get("elem_type") in ("track", "turnout"):
                self._pick_observed_track_element(self.selected_id, sel_el)
        self.status_toast = "Add Observed Train: click any Track on layout to pick (drag title bar to move window)"

    def _open_update_observed_train_modal(self, ot: dict):
        """Opens the movable Observed Train modal pre-filled to update an existing observed train's track/direction."""
        oid = str(ot.get("obs_id") or "").strip()
        if not oid:
            return
        self.obs_train_edit_obs_id = oid
        self.obs_train_modal_active = True
        self.obs_train_modal_dragging = False
        self.obs_train_picking_track = True
        self.obs_train_active_field = "track_id"
        self.obs_train_buffers = {
            "name": str(ot.get("name") or oid),
            "track_id": str(ot.get("current_element_id") or ot.get("start_track_id") or ""),
            "direction": str(ot.get("direction") or "E").upper(),
        }
        self.status_toast = f"Update {ot.get('name', oid)} location: click new Track on layout (drag title bar to move)"

    def _pick_observed_track_element(self, elem_id: str, el: dict):
        self.obs_train_buffers["track_id"] = str(elem_id)
        dirs = self._default_dirs_for_track_orientation(el.get("orientation", "E-W"))
        if self.obs_train_buffers.get("direction") not in dirs[:2]:
            self.obs_train_buffers["direction"] = dirs[0]
        rr_s = str(el.get("railroads") or "").strip()
        sub_s = str(el.get("subdivisions") or "").strip()
        extra = f" [{rr_s} | {sub_s}]" if (rr_s or sub_s) else ""
        act_lbl = "Update Loc" if self.obs_train_edit_obs_id else "Start Monitor"
        self.status_toast = f"Selected track {elem_id}{extra} — pick direction & click {act_lbl}"

    def _submit_observed_train(self):
        tname = self.obs_train_buffers.get("name", "").strip()
        tid = self.obs_train_buffers.get("track_id", "").strip()
        tdir = self.obs_train_buffers.get("direction", "E").strip().upper() or "E"
        if not tid:
            self.status_toast = "Select a Track element first (click any track on the layout)"
            return
        if self.obs_train_edit_obs_id:
            payload = {
                "obs_id": self.obs_train_edit_obs_id,
                "track_id": tid,
                "direction": tdir,
                "name": tname,
            }
            resp = self._send_engine_command(f"UPDATE_OBSERVED_TRAIN {json.dumps(payload)}")
            if resp and resp.get("ok"):
                if isinstance(resp.get("current_state"), dict):
                    self._record_live_state(resp["current_state"])
                res = resp.get("result") or {}
                self.obs_train_selected_id = self.obs_train_edit_obs_id
                self.wiu_timeline_open = True
                self.wiu_timeline_mode = "observed"
                self.obs_train_modal_active = False
                self.obs_train_modal_dragging = False
                self.obs_train_picking_track = False
                self.obs_train_edit_obs_id = None
                self.status_toast = f"Updated observed train '{tname}' -> {tid} ({tdir}, {res.get('corridor_len', 1)} corridor elements)"
            else:
                err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
                self.status_toast = f"Could not update observed train: {err}"
            return

        payload = {"name": tname, "track_id": tid, "direction": tdir}
        resp = self._send_engine_command(f"ADD_OBSERVED_TRAIN {json.dumps(payload)}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            res = resp.get("result") or {}
            oid = res.get("obs_id") or tname
            self.obs_train_selected_id = oid
            self.wiu_timeline_open = True
            self.wiu_timeline_mode = "observed"
            self.obs_train_modal_active = False
            self.obs_train_modal_dragging = False
            self.obs_train_picking_track = False
            self.status_toast = f"Monitoring observed train '{tname or oid}' ({tdir}) from {tid} ({res.get('corridor_len', 1)} downstream elements)"
        else:
            err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
            self.status_toast = f"Could not add observed train: {err}"

    def _discard_observed_corridor_cmd(self, info: dict):
        """Sends DISCARD_OBSERVED_CORRIDOR to Engine to drop an incorrect (RR, Subdiv) corridor or layout branch."""
        oid = str(info.get("obs_id") or "").strip()
        if not oid:
            return
        payload = {
            "obs_id": oid,
            "rr_name": info.get("rr_name") or "",
            "rr_id": info.get("rr_id"),
            "subdiv_id": info.get("subdiv_id"),
            "branch_elem_id": info.get("branch_elem_id"),
        }
        resp = self._send_engine_command(f"DISCARD_OBSERVED_CORRIDOR {json.dumps(payload)}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            res = resp.get("result") or {}
            lbl = info.get("label") or info.get("branch_elem_id") or f"{info.get('rr_name') or ''}:{info.get('subdiv_id') or ''}"
            self.status_toast = f"Discarded corridor '{lbl}' for {oid} (purged {res.get('purged_wius', 0)} WIU / {res.get('purged_ctcs', 0)} CTC)"
        else:
            err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
            self.status_toast = f"Discard corridor failed: {err}"

    def _handle_obs_train_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_observed_train()
        elif event.key == pygame.K_ESCAPE:
            self.obs_train_modal_active = False
            self.obs_train_modal_dragging = False
            self.obs_train_picking_track = False
            self.obs_train_edit_obs_id = None
            self.status_toast = "Observed Train dialog cancelled"
        elif event.key == pygame.K_TAB:
            self.obs_train_active_field = "track_id" if self.obs_train_active_field == "name" else "name"
        elif event.key == pygame.K_BACKSPACE:
            fld = self.obs_train_active_field
            if event.mod & pygame.KMOD_CTRL:
                self.obs_train_buffers[fld] = ""
            else:
                self.obs_train_buffers[fld] = self.obs_train_buffers.get(fld, "")[:-1]
        elif event.unicode and event.unicode.isprintable():
            fld = self.obs_train_active_field
            self.obs_train_buffers[fld] = self.obs_train_buffers.get(fld, "") + event.unicode

    def _handle_obs_train_mouse_down(self, event: pygame.event.Event):
        if event.button != 1:
            return
        mx, my = event.pos
        # 1. Check clicks inside modal controls first; clicking non-button area drags the modal!
        if self.obs_train_modal_rect.width > 0 and self.obs_train_modal_rect.collidepoint(mx, my):
            for bk, br in self.obs_train_btn_rects.items():
                if br.collidepoint(mx, my):
                    if bk == "submit":
                        self._submit_observed_train()
                    elif bk == "cancel":
                        self.obs_train_modal_active = False
                        self.obs_train_modal_dragging = False
                        self.obs_train_picking_track = False
                        self.obs_train_edit_obs_id = None
                        self.status_toast = "Observed Train dialog cancelled"
                    elif bk == "pick":
                        self.obs_train_picking_track = not self.obs_train_picking_track
                        self.status_toast = (
                            "Track Picker ACTIVE: click any Track/Turnout on the layout"
                            if self.obs_train_picking_track else "Track Picker paused"
                        )
                    elif bk == "field_name":
                        self.obs_train_active_field = "name"
                    elif bk == "field_track":
                        self.obs_train_active_field = "track_id"
                        self.obs_train_picking_track = True
                    return
            for dk, dr in self.obs_train_dir_rects.items():
                if dr.collidepoint(mx, my):
                    self.obs_train_buffers["direction"] = dk
                    self.status_toast = f"Observed train direction set to {dk}"
                    return
            # Grabbing title bar or background of modal starts dragging so user can move it out of the way!
            self.obs_train_modal_dragging = True
            self.obs_train_modal_drag_offset = (self.obs_train_modal_rect.x - mx, self.obs_train_modal_rect.y - my)
            return

        # 1b. Also allow dragging the Observed Train Discoveries window out of the way while modal is open!
        if self.wiu_timeline_open and self.wiu_timeline_rect.width > 0 and self.wiu_timeline_rect.collidepoint(mx, my):
            self.wiu_timeline_dragging = True
            self.wiu_timeline_drag_offset = (self.wiu_timeline_rect.x - mx, self.wiu_timeline_rect.y - my)
            return

        # 2. Click OUTSIDE modal on canvas -> Creator-style Track/Turnout Element Picker!
        state = self.current_state()
        if state and self.obs_train_picking_track and my >= 46:
            picked_id = self.pick_element_at_screen(mx, my)
            elements = state.get("elements") or {}
            if picked_id and picked_id in elements:
                el = elements[picked_id]
                if el.get("elem_type") in ("track", "turnout"):
                    self._pick_observed_track_element(picked_id, el)
                    return
                else:
                    self.status_toast = f"'{picked_id}' is a {el.get('elem_type')} — click a Track or Turnout element"
                    return

    def draw_observed_train_modal(self, state: Optional[dict]):
        """
        Movable, non-blocking floating dialog for adding an observed train or manually updating an
        existing observed train's track location/direction with Creator-style live canvas track picking.
        """
        self.obs_train_btn_rects = {}
        self.obs_train_dir_rects = {}
        elements = (state.get("elements") or {}) if state else {}
        mx, my = pygame.mouse.get_pos()

        # Creator-style visual highlight + floating badge when hovering tracks on canvas outside modal
        if state and self.obs_train_picking_track and my >= 46:
            over_modal = (self.obs_train_modal_rect.width > 0 and self.obs_train_modal_rect.collidepoint(mx, my))
            over_tl = (self.wiu_timeline_open and self.wiu_timeline_rect.width > 0 and self.wiu_timeline_rect.collidepoint(mx, my))
            if not over_modal and not over_tl:
                hov_id = self.pick_element_at_screen(mx, my)
                if hov_id and hov_id in elements:
                    hov_el = elements[hov_id]
                    if hov_el.get("elem_type") in ("track", "turnout"):
                        hlx, hly = self.get_elem_logical_pos(hov_el)
                        hsx, hsy = self.logical_to_screen(hlx, hly)
                        pygame.draw.circle(self.screen, (75, 245, 215), (hsx, hsy), 10, 2)
                        pygame.draw.circle(self.screen, (255, 225, 95), (hsx, hsy), 14, 1)
                        rr_s = str(hov_el.get("railroads") or "").strip()
                        sub_s = str(hov_el.get("subdivisions") or "").strip()
                        lbl_s = f" ({hov_el['label']})" if hov_el.get("label") else ""
                        meta_s = f" [{rr_s or 'Any RR'} | {sub_s or 'Any Sub'}]"
                        tip_txt = f"Click to pick track: {hov_id}{lbl_s}{meta_s}"
                        t_surf = self.font_sm_bold.render(tip_txt, True, (255, 255, 255))
                        t_bg = pygame.Rect(min(self.width - t_surf.get_width() - 16, mx + 14), min(self.height - 32, my + 14), t_surf.get_width() + 10, t_surf.get_height() + 6)
                        pygame.draw.rect(self.screen, (18, 32, 46), t_bg, border_radius=4)
                        pygame.draw.rect(self.screen, (75, 245, 215), t_bg, 1, border_radius=4)
                        self.screen.blit(t_surf, (t_bg.x + 5, t_bg.y + 3))

        # Highlight currently selected track on canvas too
        sel_tid = self.obs_train_buffers.get("track_id", "").strip()
        if sel_tid and sel_tid in elements:
            sel_el = elements[sel_tid]
            slx, sly = self.get_elem_logical_pos(sel_el)
            ssx, ssy = self.logical_to_screen(slx, sly)
            pygame.draw.circle(self.screen, (255, 220, 75), (ssx, ssy), 12, 2)

        box_w, box_h = 430, 256
        if self.obs_train_modal_pos is None:
            box_x, box_y = 18, 58
        else:
            box_x, box_y = self.obs_train_modal_pos
        box_x = min(max(8, int(box_x)), max(8, self.width - box_w - 8))
        box_y = min(max(50, int(box_y)), max(50, self.height - box_h - 36))
        self.obs_train_modal_pos = (box_x, box_y)
        self.obs_train_modal_rect = pygame.Rect(box_x, box_y, box_w, box_h)

        is_edit = bool(self.obs_train_edit_obs_id)
        surf = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
        surf.fill((16, 23, 35, 242))
        pygame.draw.rect(surf, (255, 205, 85) if is_edit else (75, 245, 215), (0, 0, box_w, box_h), 2, border_radius=7)
        pygame.draw.rect(surf, (22, 38, 56, 255), (1, 1, box_w - 2, 26), border_top_left_radius=6, border_top_right_radius=6)
        self.screen.blit(surf, (box_x, box_y))

        hdr_title = (
            f"UPDATE TRAIN LOCATION: {self.obs_train_edit_obs_id}  (drag)"
            if is_edit else "ADD OBSERVED TRAIN (WIU/CTC MONITOR)  (drag)"
        )
        self.screen.blit(self.font_md.render(hdr_title[:48], True, (255, 220, 105) if is_edit else (95, 245, 220)), (box_x + 12, box_y + 5))

        cursor_on = (int(time.time() * 2) % 2 == 0)
        # Field 1: Train Name
        self.screen.blit(self.font_sm_bold.render("Train Name / Symbol:", True, (180, 205, 230)), (box_x + 12, box_y + 34))
        r_name = pygame.Rect(box_x + 12, box_y + 51, box_w - 24, 24)
        self.obs_train_btn_rects["field_name"] = r_name
        act_n = (self.obs_train_active_field == "name")
        pygame.draw.rect(self.screen, (11, 16, 24), r_name, border_radius=4)
        pygame.draw.rect(self.screen, (85, 230, 255) if act_n else (65, 82, 106), r_name, 2 if act_n else 1, border_radius=4)
        ntxt = self.obs_train_buffers.get("name", "") + ("|" if (act_n and cursor_on) else "")
        self.screen.blit(self.font_sm.render(ntxt[-34:], True, (240, 248, 255)), (r_name.x + 6, r_name.y + 4))

        # Field 2: Track Element + [Pick Track] button
        self.screen.blit(self.font_sm_bold.render("Observed Track (click track on canvas to pick):", True, (180, 205, 230)), (box_x + 12, box_y + 82))
        r_trk = pygame.Rect(box_x + 12, box_y + 99, box_w - 118, 24)
        r_pick = pygame.Rect(r_trk.right + 6, box_y + 99, 88, 24)
        self.obs_train_btn_rects["field_track"] = r_trk
        self.obs_train_btn_rects["pick"] = r_pick
        act_t = (self.obs_train_active_field == "track_id")
        pygame.draw.rect(self.screen, (11, 16, 24), r_trk, border_radius=4)
        pygame.draw.rect(self.screen, (85, 230, 255) if act_t else (65, 82, 106), r_trk, 2 if act_t else 1, border_radius=4)
        ttxt = self.obs_train_buffers.get("track_id", "") + ("|" if (act_t and cursor_on) else "")
        self.screen.blit(self.font_sm.render(ttxt or "(click track on layout...)", True, (240, 248, 255) if ttxt else (130, 148, 170)), (r_trk.x + 6, r_trk.y + 4))

        p_bg = (26, 98, 76) if self.obs_train_picking_track else (34, 46, 66)
        p_bd = (85, 245, 195) if self.obs_train_picking_track else (85, 110, 140)
        pygame.draw.rect(self.screen, p_bg, r_pick, border_radius=4)
        pygame.draw.rect(self.screen, p_bd, r_pick, 1, border_radius=4)
        plbl = self.font_sm_bold.render("Picking..." if self.obs_train_picking_track else "Pick Track", True, (235, 255, 245))
        self.screen.blit(plbl, (r_pick.x + (r_pick.width - plbl.get_width()) // 2, r_pick.y + 4))

        # Field 3: Direction pills (ordered by track orientation axis first)
        sel_el = elements.get(sel_tid) if sel_tid else None
        dirs = self._default_dirs_for_track_orientation(sel_el.get("orientation", "E-W") if sel_el else "E-W")
        cur_dir = self.obs_train_buffers.get("direction", "E").upper()
        self.screen.blit(self.font_sm_bold.render("Travel Direction:", True, (180, 205, 230)), (box_x + 12, box_y + 130))
        dx_cur = box_x + 12
        for d_idx, d_tok in enumerate(dirs):
            dw = 44 if d_idx < 2 else 36
            r_d = pygame.Rect(dx_cur, box_y + 148, dw, 22)
            self.obs_train_dir_rects[d_tok] = r_d
            is_sel = (cur_dir == d_tok)
            d_bg = (30, 112, 92) if is_sel else ((26, 44, 66) if d_idx < 2 else (22, 30, 44))
            d_bd = (95, 255, 215) if is_sel else ((85, 175, 220) if d_idx < 2 else (60, 74, 96))
            pygame.draw.rect(self.screen, d_bg, r_d, border_radius=3)
            pygame.draw.rect(self.screen, d_bd, r_d, 2 if is_sel else 1, border_radius=3)
            ds = self.font_sm_bold.render(d_tok, True, (255, 255, 255) if is_sel else (190, 212, 235))
            self.screen.blit(ds, (r_d.x + (dw - ds.get_width()) // 2, r_d.y + 3))
            dx_cur += dw + 5

        # Track RR / Subdiv preview line
        if sel_el:
            rr_s = str(sel_el.get("railroads") or "").strip()
            sub_s = str(sel_el.get("subdivisions") or "").strip()
            if rr_s or sub_s:
                info_l = f"Filter: RR=[{rr_s or 'Infer'}]  Subdiv=[{sub_s or 'Infer'}]"
                info_c = (115, 245, 175)
            else:
                info_l = "No RR/Subdiv on track -> tracks ALL changes & auto-infers line RR/Subdiv"
                info_c = (115, 225, 255)
        else:
            info_l = "Multiple trains allowed (even opposite directions on the same line)"
            info_c = (150, 185, 215)
        self.screen.blit(self.font_sm_thin.render(info_l[:64], True, info_c), (box_x + 12, box_y + 180))

        # Bottom buttons: [Start Monitor] [Cancel]
        btn_y = box_y + 210
        r_sub = pygame.Rect(box_x + box_w - 208, btn_y, 118, 28)
        r_can = pygame.Rect(box_x + box_w - 84, btn_y, 72, 28)
        self.obs_train_btn_rects["submit"] = r_sub
        self.obs_train_btn_rects["cancel"] = r_can

        pygame.draw.rect(self.screen, (28, 108, 68), r_sub, border_radius=4)
        pygame.draw.rect(self.screen, (80, 245, 155), r_sub, 1, border_radius=4)
        sl = self.font_sm_bold.render("Update Loc" if is_edit else "Start Monitor", True, (240, 255, 245))
        self.screen.blit(sl, (r_sub.x + (r_sub.width - sl.get_width()) // 2, btn_y + 6))

        pygame.draw.rect(self.screen, (72, 42, 44), r_can, border_radius=4)
        pygame.draw.rect(self.screen, (190, 100, 100), r_can, 1, border_radius=4)
        cl = self.font_sm_bold.render("Cancel", True, (235, 225, 225))
        self.screen.blit(cl, (r_can.x + (r_can.width - cl.get_width()) // 2, btn_y + 6))

    @staticmethod
    def _resolve_signal_rr_subdiv_preview(
        state: Optional[dict], signal_id: str
    ) -> Tuple[List[str], List[str], List[str]]:
        """Resolves RR & SubDiv labels for a layout Signal from its protecting/rear tracks (and 1-hop turnouts)."""
        if not state or not signal_id:
            return [], [], []
        elements = state.get("elements") or {}
        el = elements.get(signal_id)
        if not isinstance(el, dict):
            return [], [], []
        rrs: List[str] = []
        subs: List[str] = []
        sources: List[str] = []

        def _grab(eid: str) -> bool:
            nd = elements.get(eid)
            if not isinstance(nd, dict):
                return False
            got = False
            for r in parse_rr_id_csv(nd.get("railroads", "")):
                lbl = f"{r[0]}:{r[2]}"
                if lbl not in rrs:
                    rrs.append(lbl)
                got = True
            for s in parse_rr_id_csv(nd.get("subdivisions", "")):
                lbl = f"{s[0]}:{s[2]}"
                if lbl not in subs:
                    subs.append(lbl)
                got = True
            if got and eid not in sources:
                sources.append(eid)
            return got

        _grab(signal_id)
        adj_ids: List[str] = []
        for k in ("protects_element", "rear_element"):
            v = str(el.get(k) or "").strip()
            if v and v not in adj_ids:
                adj_ids.append(v)
        for aid in adj_ids:
            got = _grab(aid)
            nd = elements.get(aid)
            if isinstance(nd, dict) and (nd.get("elem_type") == "turnout" or not got or not rrs or not subs):
                hops: List[str] = []
                for tk in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                    tv = str(nd.get(tk) or "").strip()
                    if tv and tv not in hops:
                        hops.append(tv)
                nbrs = nd.get("neighbors")
                if isinstance(nbrs, dict):
                    for nv in nbrs.values():
                        nvs = str(nv or "").strip()
                        if nvs and nvs not in hops:
                            hops.append(nvs)
                for hid in hops:
                    _grab(hid)
        return rrs, subs, sources

    def _open_observed_signal_modal(
        self,
        ot: Optional[dict] = None,
        existing_sig: Optional[dict] = None,
        prefill_signal_id: Optional[str] = None,
    ):
        """
        Opens the movable Observed Signal Aspect modal to add or update a 1-/2-/3-head signal,
        either attached to an observed train `ot` OR as a standalone observed signal (`ot=None`).
        """
        oid = str((ot or {}).get("obs_id") or "").strip()
        self.obs_train_modal_active = False
        self.obs_train_modal_dragging = False
        self.obs_sig_modal_active = True
        self.obs_sig_modal_dragging = False
        self.obs_sig_obs_id = oid
        if oid and ot:
            self.obs_sig_train_name = f"{ot.get('name') or oid} [{ot.get('direction') or 'E'}]"
        else:
            self.obs_sig_train_name = "Standalone Signal"

        # If prefill_signal_id is already tracked standalone and existing_sig wasn't supplied, open in Update mode!
        if existing_sig is None and not oid and prefill_signal_id:
            st = self.current_state() or {}
            for ss in ((st.get("wiu_research") or {}).get("observed_signals") or []):
                if str(ss.get("signal_id") or "").strip() == str(prefill_signal_id).strip():
                    existing_sig = ss
                    break

        if existing_sig:
            self.obs_sig_is_update = True
            self.obs_sig_picking_signal = False
            self.obs_sig_signal_id = str(existing_sig.get("signal_id") or "")
            raw_pos = str(existing_sig.get("position") or "").strip().lower()
            if not raw_pos:
                st = self.current_state() or {}
                el_e = (st.get("elements") or {}).get(self.obs_sig_signal_id)
                raw_pos = str((el_e or {}).get("position") or "top").strip().lower()
            self.obs_sig_position = "middle" if raw_pos in ("middle", "mid", "m") else ("bottom" if raw_pos in ("bottom", "bot", "b") else "top")
            cur_asp = str(existing_sig.get("current_aspect") or "").strip().lower()
            if not cur_asp:
                ch = existing_sig.get("current_heads") or {}
                pk = {"top": "top", "middle": "mid", "bottom": "bot"}[self.obs_sig_position]
                cur_asp = str(ch.get(pk) or ch.get("top") or "gr").strip().lower()
            self.obs_sig_aspect = cur_asp or "gr"
            self.obs_sig_history_preview = [
                str(o.get("short") or "") for o in (existing_sig.get("observations") or [])[-5:] if o.get("short")
            ]
            self.status_toast = f"Updating signal {self.obs_sig_signal_id} ({self.obs_sig_position}) — click new aspect & Update Aspect"
        else:
            self.obs_sig_is_update = False
            self.obs_sig_picking_signal = True
            self.obs_sig_signal_id = ""
            self.obs_sig_position = "top"
            self.obs_sig_aspect = "gr"
            self.obs_sig_history_preview = []
            if prefill_signal_id:
                st = self.current_state() or {}
                el = (st.get("elements") or {}).get(prefill_signal_id)
                if isinstance(el, dict) and el.get("elem_type") == "signal":
                    self._pick_observed_signal_element(prefill_signal_id, el)
                else:
                    self.obs_sig_signal_id = str(prefill_signal_id).strip()
            else:
                self.status_toast = f"Add Observed Signal ({self.obs_sig_train_name}): click any Signal on the layout, pick aspect & Record"

    def _pick_observed_signal_element(self, elem_id: str, el: dict):
        """Populates Signal ID and reads its configured head `position` (top / middle / bottom) from the layout element."""
        self.obs_sig_signal_id = str(elem_id or "").strip()
        raw_pos = str((el or {}).get("position") or "top").strip().lower()
        self.obs_sig_position = "middle" if raw_pos in ("middle", "mid", "m") else ("bottom" if raw_pos in ("bottom", "bot", "b") else "top")
        self.status_toast = f"Picked Signal '{self.obs_sig_signal_id}' ({self.obs_sig_position} lamp) — select aspect & Record"

    def _submit_observed_signal(self):
        """Sends UPDATE_OBSERVED_SIGNAL (single head with Signal.position) to Engine and refreshes WIU matches."""
        oid = str(self.obs_sig_obs_id or "").strip()
        sid = self.obs_sig_signal_id.strip()
        # Refresh position from layout element if user typed the ID directly
        st = self.current_state() or {}
        el = (st.get("elements") or {}).get(sid)
        if isinstance(el, dict) and el.get("elem_type") == "signal" and el.get("position"):
            rp = str(el.get("position") or "top").strip().lower()
            self.obs_sig_position = "middle" if rp in ("middle", "mid", "m") else ("bottom" if rp in ("bottom", "bot", "b") else "top")
        payload = {
            "obs_id": oid,
            "signal_id": sid,
            "aspect": self.obs_sig_aspect or "gr",
            "position": self.obs_sig_position or "top",
        }
        resp = self._send_engine_command(f"UPDATE_OBSERVED_SIGNAL {json.dumps(payload)}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            res = resp.get("result") or {}
            sid = res.get("signal_id") or payload["signal_id"] or "SIG"
            cur_s = res.get("current_short") or ""
            cands = res.get("wiu_candidates") or []
            self.obs_sig_modal_active = False
            self.obs_sig_modal_dragging = False
            self.obs_sig_picking_signal = False
            self.wiu_timeline_open = True
            self.wiu_timeline_mode = "observed"
            if oid:
                self.obs_train_selected_id = oid
            if cands:
                top_c = cands[0]
                self.status_toast = (
                    f"Signal {sid} [{cur_s}] -> top WIU {top_c.get('wiu_id')} @b{top_c.get('sig_bit_offset')} "
                    f"({top_c.get('confidence')}, {top_c.get('matched')}/{top_c.get('total')})"
                )
            else:
                self.status_toast = f"Recorded Signal {sid} [{cur_s}] ({self.obs_sig_train_name}) — matching incoming WIUs..."
        else:
            err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
            self.status_toast = f"Observed signal update failed: {err}"

    def _apply_observed_signal_wiu_override(self, info: dict):
        """Applies the top approximated (wiu_id, sig_bit_offset) as a live temp override on the layout Signal."""
        sig_id = str(info.get("signal_id") or "").strip()
        wiu_id = info.get("wiu_id")
        bit_off = info.get("sig_bit_offset")
        if not sig_id or wiu_id is None or bit_off is None:
            return
        state = self.current_state()
        elements = (state.get("elements") or {}) if state else {}
        if sig_id not in elements:
            self.status_toast = f"'{sig_id}' is not a layout element — pick a layout Signal to apply WIU override"
            return
        ovr = {"id": sig_id, "wiu_id": int(wiu_id), "sig_bit_offset": int(bit_off)}
        resp = self._send_engine_command(f"SET_TEMP_OVERRIDE {json.dumps(ovr)}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            self.status_toast = f"Applied live override: Signal {sig_id} -> WIU {wiu_id} @bit {bit_off}"
        else:
            err = (resp or {}).get("error") or "Engine unreachable"
            self.status_toast = f"Apply signal WIU failed: {err}"

    def _send_apply_override(self, ovr: dict, label: str) -> bool:
        """Sends a session SET_TEMP_OVERRIDE (same path as the WIU [Apply]); the Engine records it as confirmed ground truth."""
        eid = str(ovr.get("id") or "").strip()
        state = self.current_state()
        elements = (state.get("elements") or {}) if state else {}
        if not eid or eid not in elements:
            self.status_toast = f"'{eid}' is not a layout element — cannot apply {label}"
            return False
        resp = self._send_engine_command(f"SET_TEMP_OVERRIDE {json.dumps(ovr)}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            self.status_toast = f"Applied live override: {label}"
            return True
        err = (resp or {}).get("error") or "Engine unreachable"
        self.status_toast = f"Apply {label} failed: {err}"
        return False

    def _apply_ctc_override(self, info: dict):
        """[Apply] on a discovered CTC packet / plant CTC match: binds `ctc_id` (+ inferred `ctc_rules`) on the target element."""
        eid = str(info.get("elem_id") or "").strip()
        cid = str(info.get("ctc_id") or "").strip()
        if not eid or not cid:
            return
        ovr: Dict[str, Any] = {"id": eid, "ctc_id": cid}
        rules = str(info.get("ctc_rules") or "").strip()
        if rules:
            ovr["ctc_rules"] = rules
        self._send_apply_override(ovr, f"{eid} -> CTC {cid}" + (f" rules {rules}" if rules else ""))

    def _apply_plant_switch_override(self, info: dict):
        tid = str(info.get("turnout_id") or "").strip()
        if not tid or info.get("wiu_id") is None:
            return
        ovr = {"id": tid, "wiu_id": int(info["wiu_id"])}
        if info.get("cmd_bit_offset") is not None:
            ovr["cmd_bit_offset"] = int(info["cmd_bit_offset"])
            desc = f"Turnout {tid} -> WIU {ovr['wiu_id']} switch @bit {ovr['cmd_bit_offset']}"
        else:
            desc = f"Turnout {tid} -> WIU {ovr['wiu_id']}"
        self._send_apply_override(ovr, desc)

    def _clear_applied_binding_cmd(self, elem_id: Optional[str], scope: str = "all") -> bool:
        """Clears a wrong applied WIU (`scope='wiu'`), CTC (`scope='ctc'`), or all bindings on `elem_id`."""
        eid = str(elem_id or "").strip()
        if not eid:
            return False
        sc = str(scope or "all").strip().lower()
        resp = self._send_engine_command(f"CLEAR_APPLIED_BINDING {json.dumps({'id': eid, 'scope': sc})}")
        if resp and resp.get("ok"):
            if eid in self.temp_wiu_overrides:
                if sc == "wiu":
                    for k in ("wiu_id", "sig_bit_offset", "cmd_bit_offset", "occ_bit_offset", "has_occ_bit"):
                        self.temp_wiu_overrides[eid].pop(k, None)
                    if not self.temp_wiu_overrides[eid]:
                        self.temp_wiu_overrides.pop(eid, None)
                elif sc == "ctc":
                    for k in ("ctc_id", "ctc_rules"):
                        self.temp_wiu_overrides[eid].pop(k, None)
                    if not self.temp_wiu_overrides[eid]:
                        self.temp_wiu_overrides.pop(eid, None)
                else:
                    self.temp_wiu_overrides.pop(eid, None)
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            if self.readonly_inspector_id == eid and isinstance(resp.get("current_state"), dict):
                el_live = (resp["current_state"].get("elements") or {}).get(eid)
                if isinstance(el_live, dict):
                    for k in list(self.inspector_edit_buffers.keys()):
                        if k in el_live:
                            v = el_live.get(k)
                            self.inspector_edit_buffers[k] = str(v) if v is not None else ""
            self.status_toast = f"Cleared applied {sc.upper()} on '{eid}'"
            return True
        err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
        self.status_toast = f"Clear {sc.upper()} failed: {err}"
        return False

    def start_over_discovery_and_layout(self) -> bool:
        """Reverts all temporary overrides to the original layout and discards all WIU/CTC discovery data."""
        resp = self._send_engine_command("RESET_DISCOVERY")
        if resp and resp.get("ok"):
            self.temp_wiu_overrides.clear()
            self.inspector_edit_buffers.clear()
            if hasattr(self, "_wiu_panel_last_wdata"):
                self._wiu_panel_last_wdata.clear()
            if hasattr(self, "_wiu_panel_last_wdata_src"):
                self._wiu_panel_last_wdata_src.clear()
            if hasattr(self, "_ctc_panel_last_pkts"):
                self._ctc_panel_last_pkts.clear()
            self.obs_train_selected_id = None
            self.wiu_panel_wiu_id = None
            self.wiu_panel_elem_id = None
            self.ctc_panel_elem_id = None
            self.confirm_start_over_active = False
            self.wiu_timeline_scroll_y = 0
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            self.status_toast = "Started over: reverted to original layout and discarded all discovery data"
            return True
        err = (resp or {}).get("error") or "Engine unreachable"
        self.confirm_start_over_active = False
        self.status_toast = f"Start Over failed: {err}"
        return False

    def _handle_start_over_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self.start_over_discovery_and_layout()
        elif event.key == pygame.K_ESCAPE:
            self.confirm_start_over_active = False
            self.status_toast = "Start Over cancelled"

    def _handle_start_over_mouse_down(self, event: pygame.event.Event):
        if event.button != 1:
            return
        mx, my = event.pos
        if self.confirm_start_over_yes_rect.collidepoint(mx, my):
            self.start_over_discovery_and_layout()
        elif self.confirm_start_over_no_rect.collidepoint(mx, my):
            self.confirm_start_over_active = False
            self.status_toast = "Start Over cancelled"

    def draw_confirm_start_over_modal(self):
        if not self.confirm_start_over_active:
            return
        mw, mh = 430, 142
        px = max(12, (self.width - mw) // 2)
        py = max(56, (self.height - mh) // 2)
        bg = self._get_panel_bg_surface(mw, mh, (18, 22, 34, 250), (245, 110, 110), hdr_h=28, hdr_rgba=(52, 24, 28, 255), border_radius=8)
        self.screen.blit(bg, (px, py))
        self.screen.blit(self.font_md.render("Start Over?", True, (255, 180, 180)), (px + 12, py + 6))
        self.screen.blit(self.font_sm_bold.render("Revert all applied WIU/CTC/layout overrides back", True, (230, 238, 250)), (px + 14, py + 40))
        self.screen.blit(self.font_sm_bold.render("to original AND discard all discovery data?", True, (230, 238, 250)), (px + 14, py + 60))
        yes_r = pygame.Rect(px + 24, py + mh - 42, 182, 28)
        no_r = pygame.Rect(px + mw - 184 - 24, py + mh - 42, 184, 28)
        self.confirm_start_over_yes_rect = yes_r
        self.confirm_start_over_no_rect = no_r
        mx, my = pygame.mouse.get_pos()
        yh = yes_r.collidepoint(mx, my)
        nh = no_r.collidepoint(mx, my)
        pygame.draw.rect(self.screen, (168, 46, 52) if yh else (126, 36, 40), yes_r, border_radius=5)
        pygame.draw.rect(self.screen, (255, 130, 130), yes_r, 1, border_radius=5)
        ys = self.font_sm_bold.render("Yes, Start Over (Enter)", True, (255, 235, 235))
        self.screen.blit(ys, (yes_r.x + (yes_r.width - ys.get_width()) // 2, yes_r.y + 7))
        pygame.draw.rect(self.screen, (52, 66, 88) if nh else (36, 46, 62), no_r, border_radius=5)
        pygame.draw.rect(self.screen, (145, 170, 200), no_r, 1, border_radius=5)
        ns = self.font_sm_bold.render("Cancel (Esc)", True, (230, 238, 250))
        self.screen.blit(ns, (no_r.x + (no_r.width - ns.get_width()) // 2, no_r.y + 7))

    def _remove_observed_signal_cmd(self, info: dict):
        """Sends REMOVE_OBSERVED_SIGNAL to Engine to remove a tracked signal (train-attached or standalone)."""
        oid = str(info.get("obs_id") or "").strip()
        sid = str(info.get("signal_id") or "").strip()
        if not sid:
            return
        resp = self._send_engine_command(f"REMOVE_OBSERVED_SIGNAL {json.dumps({'obs_id': oid, 'signal_id': sid})}")
        if resp and resp.get("ok"):
            if isinstance(resp.get("current_state"), dict):
                self._record_live_state(resp["current_state"])
            self.status_toast = f"Removed observed signal {sid}" + (f" from {oid}" if oid else "")
        else:
            err = (resp or {}).get("error") or ((resp or {}).get("result") or {}).get("error") or "Engine unreachable"
            self.status_toast = f"Remove observed signal failed: {err}"

    def _handle_wiu_timeline_action(self, act_info: dict):
        """Dispatches clickable action buttons inside the WIU/CTC Timeline & Observed Train Discoveries panel."""
        ak = act_info.get("action")
        if ak == "set_loc":
            self._open_update_observed_train_modal(act_info.get("ot") or {})
        elif ak == "add_sig":
            self._open_observed_signal_modal(act_info.get("ot"), existing_sig=None)
        elif ak == "upd_sig":
            self._open_observed_signal_modal(act_info.get("ot"), existing_sig=act_info.get("sig") or {})
        elif ak == "apply_sig_wiu":
            self._apply_observed_signal_wiu_override(act_info)
        elif ak == "apply_ctc":
            self._apply_ctc_override(act_info)
        elif ak == "apply_plant_sw":
            self._apply_plant_switch_override(act_info)
        elif ak == "clear_wiu":
            self._clear_applied_binding_cmd(act_info.get("elem_id") or act_info.get("signal_id"), scope="wiu")
        elif ak == "clear_ctc":
            self._clear_applied_binding_cmd(act_info.get("elem_id"), scope="ctc")
        elif ak == "remove_sig":
            self._remove_observed_signal_cmd(act_info)
        elif ak in ("discard_rr_sub", "discard_branch"):
            self._discard_observed_corridor_cmd(act_info)

    def _handle_obs_sig_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_observed_signal()
        elif event.key == pygame.K_ESCAPE:
            self.obs_sig_modal_active = False
            self.obs_sig_modal_dragging = False
            self.obs_sig_picking_signal = False
            self.status_toast = "Observed Signal dialog cancelled"
        elif event.key == pygame.K_BACKSPACE:
            if event.mod & pygame.KMOD_CTRL:
                self.obs_sig_signal_id = ""
            else:
                self.obs_sig_signal_id = self.obs_sig_signal_id[:-1]
        elif event.unicode and event.unicode.isprintable():
            self.obs_sig_signal_id += event.unicode

    def _handle_obs_sig_mouse_down(self, event: pygame.event.Event):
        if event.button != 1:
            return
        mx, my = event.pos
        # 1. Clicks inside the Observed Signal modal
        if self.obs_sig_modal_rect.width > 0 and self.obs_sig_modal_rect.collidepoint(mx, my):
            for bk, br in self.obs_sig_btn_rects.items():
                if br.collidepoint(mx, my):
                    if bk == "submit":
                        self._submit_observed_signal()
                    elif bk == "cancel":
                        self.obs_sig_modal_active = False
                        self.obs_sig_modal_dragging = False
                        self.obs_sig_picking_signal = False
                        self.status_toast = "Observed Signal dialog cancelled"
                    elif bk == "pick":
                        self.obs_sig_picking_signal = not self.obs_sig_picking_signal
                        self.status_toast = (
                            "Signal Picker ACTIVE: click any Signal on the layout"
                            if self.obs_sig_picking_signal else "Signal Picker paused"
                        )
                    elif bk == "field_sig":
                        self.obs_sig_picking_signal = True
                    return
            for tok, lr in self.obs_sig_lamp_rects.items():
                if lr.collidepoint(mx, my):
                    self.obs_sig_aspect = tok
                    return
            # Grab background/title bar to drag modal out of the way
            self.obs_sig_modal_dragging = True
            self.obs_sig_modal_drag_offset = (self.obs_sig_modal_rect.x - mx, self.obs_sig_modal_rect.y - my)
            return

        # 1b. Allow dragging WIU Timeline window out of the way while modal is open
        if self.wiu_timeline_open and self.wiu_timeline_rect.width > 0 and self.wiu_timeline_rect.collidepoint(mx, my):
            self.wiu_timeline_dragging = True
            self.wiu_timeline_drag_offset = (self.wiu_timeline_rect.x - mx, self.wiu_timeline_rect.y - my)
            return

        # 2. Click OUTSIDE modal on canvas -> Creator-style Signal Picker!
        state = self.current_state()
        if state and self.obs_sig_picking_signal and my >= 46:
            picked_id = self.pick_element_at_screen(mx, my)
            elements = state.get("elements") or {}
            if picked_id and picked_id in elements:
                el = elements[picked_id]
                if el.get("elem_type") == "signal":
                    self._pick_observed_signal_element(picked_id, el)
                    return
                else:
                    self.status_toast = f"'{picked_id}' is a {el.get('elem_type')} — click a Signal element on the layout"
                    return

    def draw_observed_signal_modal(self, state: Optional[dict]):
        """
        Movable, non-blocking floating dialog for recording or updating a 1-, 2-, or 3-head
        observed signal aspect on an observed train to approximate its WIU ID & 5-bit offset.
        """
        elements = (state.get("elements") or {}) if state else {}
        mx, my = pygame.mouse.get_pos()

        sel_sid = self.obs_sig_signal_id.strip()
        has_hist = bool(self.obs_sig_history_preview)
        sig_rrs, sig_subs, sig_srcs = self._resolve_signal_rr_subdiv_preview(state, sel_sid)
        has_rr_line = bool(sel_sid in elements)
        box_w = 436
        box_h = 184 + (20 if has_hist else 0) + (18 if has_rr_line else 0)
        if self.obs_sig_modal_pos is None:
            box_x, box_y = max(24, (self.width - box_w) // 2), 86
        else:
            box_x, box_y = self.obs_sig_modal_pos
        box_x = min(max(8, box_x), max(8, self.width - box_w - 8))
        box_y = min(max(50, box_y), max(50, self.height - box_h - 36))
        self.obs_sig_modal_pos = (box_x, box_y)
        self.obs_sig_modal_rect = pygame.Rect(box_x, box_y, box_w, box_h)

        def _draw_sig_pointer(target_sx: int, target_sy: int, ring_col: Tuple[int, int, int], ring_r: int, badge_txt: Optional[str] = None):
            mr = self.obs_sig_modal_rect
            if target_sx < mr.left:
                ax, ay = mr.left, max(mr.top + 16, min(mr.bottom - 16, target_sy))
            elif target_sx > mr.right:
                ax, ay = mr.right, max(mr.top + 16, min(mr.bottom - 16, target_sy))
            elif target_sy < mr.top:
                ax, ay = max(mr.left + 16, min(mr.right - 16, target_sx)), mr.top
            else:
                ax, ay = max(mr.left + 16, min(mr.right - 16, target_sx)), mr.bottom
            pygame.draw.line(self.screen, ring_col, (ax, ay), (target_sx, target_sy), 2)
            pygame.draw.circle(self.screen, ring_col, (ax, ay), 4)
            pygame.draw.circle(self.screen, ring_col, (target_sx, target_sy), ring_r, 3)
            pygame.draw.circle(self.screen, (255, 255, 255), (target_sx, target_sy), max(3, ring_r - 12), 1)
            if badge_txt:
                tip_s = self.font_sm_bold.render(badge_txt, True, (230, 255, 240))
                tw = tip_s.get_width() + 10
                tx = max(8, min(self.width - tw - 8, target_sx + 14))
                ty = max(48, min(self.height - 28, target_sy - 24))
                tip_r = pygame.Rect(tx, ty, tw, 20)
                pygame.draw.rect(self.screen, (14, 34, 42), tip_r, border_radius=4)
                pygame.draw.rect(self.screen, ring_col, tip_r, 1, border_radius=4)
                self.screen.blit(tip_s, (tip_r.x + 5, tip_r.y + 3))

        # Highlight hovered Signal on canvas using logical_to_screen (matches _draw_all_signals & pick_element_at_screen!)
        hov_sig_drawn = False
        self._obs_sig_last_highlight_screen_pos = None
        if state and self.obs_sig_picking_signal and my >= 46:
            over_modal = (self.obs_sig_modal_rect.width > 0 and self.obs_sig_modal_rect.collidepoint(mx, my))
            over_tl = (self.wiu_timeline_open and self.wiu_timeline_rect.width > 0 and self.wiu_timeline_rect.collidepoint(mx, my))
            if not over_modal and not over_tl:
                hov_id = self.pick_element_at_screen(mx, my)
                if hov_id and hov_id in elements and elements[hov_id].get("elem_type") == "signal":
                    el = elements[hov_id]
                    lx, ly = self.get_elem_logical_pos(el)
                    sx, sy = self.logical_to_screen(lx, ly)
                    self._obs_sig_last_highlight_screen_pos = (sx, sy)
                    _draw_sig_pointer(sx, sy, (80, 255, 195), max(12, int(16 * self.zoom)), f"Pick Signal: {hov_id}")
                    hov_sig_drawn = True

        # Highlight currently selected Signal on canvas using logical_to_screen
        if state and sel_sid in elements and elements[sel_sid].get("elem_type") == "signal":
            el = elements[sel_sid]
            lx, ly = self.get_elem_logical_pos(el)
            sx, sy = self.logical_to_screen(lx, ly)
            if not hov_sig_drawn:
                self._obs_sig_last_highlight_screen_pos = (sx, sy)
                _draw_sig_pointer(sx, sy, (255, 225, 85), max(13, int(18 * self.zoom)), None)
            else:
                pygame.draw.circle(self.screen, (255, 225, 85), (sx, sy), max(13, int(18 * self.zoom)), 2)

        bg = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
        bg.fill((14, 22, 34, 246))
        self.screen.blit(bg, (box_x, box_y))
        pygame.draw.rect(self.screen, (80, 235, 185), self.obs_sig_modal_rect, 2, border_radius=8)

        # Title bar
        title_r = pygame.Rect(box_x + 2, box_y + 2, box_w - 4, 26)
        pygame.draw.rect(self.screen, (22, 42, 60), title_r, border_top_left_radius=6, border_top_right_radius=6)
        ttl_txt = (
            f"Update Observed Signal - {self.obs_sig_train_name} (drag)"
            if self.obs_sig_is_update
            else f"Add Observed Signal - {self.obs_sig_train_name} (drag)"
        )
        self.screen.blit(self.font_sm_bold.render(ttl_txt[:56], True, (115, 255, 210)), (box_x + 12, box_y + 7))

        self.obs_sig_btn_rects = {}
        self.obs_sig_lamp_rects = {}

        # Row 1: Signal ID input + [Pick Sig] button
        y_sig = box_y + 38
        self.screen.blit(self.font_sm_bold.render("Signal ID:", True, (195, 218, 240)), (box_x + 12, y_sig + 4))
        r_sig = pygame.Rect(box_x + 88, y_sig, box_w - 186, 24)
        r_pick = pygame.Rect(box_x + box_w - 92, y_sig, 80, 24)
        self.obs_sig_btn_rects["field_sig"] = r_sig
        self.obs_sig_btn_rects["pick"] = r_pick
        pygame.draw.rect(self.screen, (20, 32, 48), r_sig, border_radius=4)
        pygame.draw.rect(self.screen, (100, 235, 200), r_sig, 2, border_radius=4)
        pos_disp = str(self.obs_sig_position or "top").capitalize()
        sig_disp = f"{self.obs_sig_signal_id} [{pos_disp}]" if self.obs_sig_signal_id else "(click Signal on layout or type)"
        sig_col = (245, 252, 255) if self.obs_sig_signal_id else (120, 145, 170)
        self.screen.blit(self.font_sm_thin.render(sig_disp[:36], True, sig_col), (r_sig.x + 6, r_sig.y + 4))

        pk_bg = (26, 112, 88) if self.obs_sig_picking_signal else (36, 48, 66)
        pk_bd = (95, 255, 210) if self.obs_sig_picking_signal else (95, 125, 155)
        pygame.draw.rect(self.screen, pk_bg, r_pick, border_radius=4)
        pygame.draw.rect(self.screen, pk_bd, r_pick, 1, border_radius=4)
        pk_s = self.font_sm_bold.render("Pick Sig" if not self.obs_sig_picking_signal else "Picking...", True, (235, 255, 245))
        self.screen.blit(pk_s, (r_pick.x + (r_pick.width - pk_s.get_width()) // 2, r_pick.y + 4))

        # Row 2: Single-head lamp aspect pills (for this Signal element's configured position: Top/Middle/Bottom)
        lamp_specs = [
            ("gr", "GR", (22, 130, 56), (95, 255, 145)),
            ("fgr", "fGR", (18, 102, 72), (120, 255, 210)),
            ("yl", "YL", (158, 128, 18), (255, 232, 85)),
            ("fyl", "fYL", (132, 94, 16), (255, 200, 95)),
            ("rd", "RD", (158, 30, 34), (255, 105, 105)),
            ("frd", "fRD", (132, 44, 24), (255, 145, 95)),
            ("bk", "BK", (44, 48, 56), (165, 175, 190)),
        ]
        pos_short_lbl = {"top": "Top:", "middle": "Mid:", "bottom": "Bot:"}.get(str(self.obs_sig_position or "top").lower(), "Lamp:")
        y_lamp = y_sig + 36
        self.screen.blit(self.font_sm_bold.render(pos_short_lbl, True, (205, 225, 245)), (box_x + 12, y_lamp + 4))
        lx = box_x + 62
        cur_tok = str(self.obs_sig_aspect or "gr").lower()
        for tok, lbl, fill_c, rim_c in lamp_specs:
            lr = pygame.Rect(lx, y_lamp, 48, 24)
            self.obs_sig_lamp_rects[tok] = lr
            is_sel = (cur_tok == tok)
            bg_c = fill_c if is_sel else (max(16, fill_c[0] // 3), max(18, fill_c[1] // 3), max(22, fill_c[2] // 3))
            bd_c = (255, 255, 255) if is_sel else rim_c
            pygame.draw.rect(self.screen, bg_c, lr, border_radius=4)
            pygame.draw.rect(self.screen, bd_c, lr, 2 if is_sel else 1, border_radius=4)
            tx_c = (255, 255, 255) if is_sel else (195, 210, 225)
            ls = self.font_sm_bold.render(lbl, True, tx_c)
            self.screen.blit(ls, (lr.x + (lr.width - ls.get_width()) // 2, lr.y + 4))
            lx += 52
        y_lamp += 32

        # Preview / History line
        cur_preview = {"gr": "GR", "fgr": "fGR", "yl": "YL", "fyl": "fYL", "rd": "RD", "frd": "fRD", "bk": "BK"}.get(cur_tok, cur_tok.upper())
        if has_hist:
            hist_line = "History: " + " -> ".join(self.obs_sig_history_preview[-4:]) + f"  =>  Next: {cur_preview}"
            self.screen.blit(self.font_sm_thin.render(hist_line[:66], True, (255, 225, 115)), (box_x + 12, y_lamp + 2))
            y_lamp += 20
        else:
            tip_l = f"Lamp ({pos_disp}): [{cur_preview}] — update as it changes (e.g. BK->GR->RD) to pinpoint WIU!"
            self.screen.blit(self.font_sm_thin.render(tip_l[:68], True, (145, 215, 235)), (box_x + 12, y_lamp + 2))
            y_lamp += 18

        if has_rr_line:
            if sig_rrs or sig_subs:
                src_s = ",".join(sig_srcs[:3])
                rr_l = f"Filter ({src_s}): RR=[{','.join(sig_rrs) or 'Any'}] Sub=[{','.join(sig_subs) or 'Any'}]"
                rr_c = (115, 245, 175)
            else:
                rr_l = "Protecting/rear tracks have no RR/Subdiv -> matches ALL WIUs"
                rr_c = (155, 195, 225)
            self.screen.blit(self.font_sm_thin.render(rr_l[:68], True, rr_c), (box_x + 12, y_lamp + 1))

        # Bottom buttons: [Record Aspect / Update Aspect] [Cancel]
        btn_y = box_y + box_h - 38
        r_sub = pygame.Rect(box_x + box_w - 214, btn_y, 124, 28)
        r_can = pygame.Rect(box_x + box_w - 84, btn_y, 72, 28)
        self.obs_sig_btn_rects["submit"] = r_sub
        self.obs_sig_btn_rects["cancel"] = r_can

        pygame.draw.rect(self.screen, (26, 112, 72), r_sub, border_radius=4)
        pygame.draw.rect(self.screen, (85, 250, 165), r_sub, 1, border_radius=4)
        sl = self.font_sm_bold.render("Update Aspect" if self.obs_sig_is_update else "Record Aspect", True, (240, 255, 245))
        self.screen.blit(sl, (r_sub.x + (r_sub.width - sl.get_width()) // 2, btn_y + 6))

        pygame.draw.rect(self.screen, (72, 42, 44), r_can, border_radius=4)
        pygame.draw.rect(self.screen, (190, 100, 100), r_can, 1, border_radius=4)
        cl = self.font_sm_bold.render("Cancel", True, (235, 225, 225))
        self.screen.blit(cl, (r_can.x + (r_can.width - cl.get_width()) // 2, btn_y + 6))

    def draw_observed_trains_overlay(self, state: Optional[dict]):
        """Draws subtle downstream corridor glow and directional badges on canvas for all active observed trains."""
        if not state:
            return
        obs_list = list((state.get("wiu_research") or {}).get("observed_trains") or [])
        if not obs_list:
            return
        elements = state.get("elements") or {}
        palette = [
            (75, 245, 225),   # Cyan/Mint
            (255, 195, 70),   # Amber (great contrast for opposite-direction train!)
            (130, 255, 115),  # Lime
            (255, 125, 220),  # Magenta
            (110, 195, 255),  # Sky
            (255, 130, 110),  # Coral
        ]
        f_xs_b = self._get_adjusted_font(10, bold=True)
        for idx, ot in enumerate(obs_list):
            col = palette[int(ot.get("color_idx", idx)) % len(palette)]
            corr_ids = ot.get("corridor_elements") or []
            prog_i = int(ot.get("progress_idx") or 0)
            # Highlight monitored downstream elements from progress_idx onward
            for eid in corr_ids[prog_i:]:
                el = elements.get(eid)
                if not el:
                    continue
                lx, ly = self.get_elem_logical_pos(el)
                sx, sy = self.logical_to_screen(lx, ly)
                pygame.draw.circle(self.screen, col, (sx, sy), max(4, int(5 * self.zoom)), 1)

            cur_eid = ot.get("current_element_id") or ot.get("start_track_id")
            cur_el = elements.get(cur_eid)
            if not cur_el:
                continue
            lx, ly = self.get_elem_logical_pos(cur_el)
            sx, sy = self.logical_to_screen(lx, ly)
            # Offset opposite-direction or multiple badges vertically so two trains on same track never overlap!
            dir_s = str(ot.get("direction") or "E").upper()
            y_off = -24 - (idx % 3) * 16 if dir_s in ("E", "NE", "SE", "N") else 14 + (idx % 3) * 16
            arrow = "->" if dir_s in ("E", "NE", "SE") else ("<-" if dir_s in ("W", "NW", "SW") else ("^" if dir_s == "N" else "v"))
            nw = len(ot.get("discovered_wius") or [])
            nc = len(ot.get("discovered_ctcs") or [])
            badge_txt = f"{ot.get('name', ot.get('obs_id', 'OBS'))} {arrow}{dir_s} ({nw}W/{nc}C)"
            bs = f_xs_b.render(badge_txt, True, (12, 18, 26))
            br = pygame.Rect(sx - bs.get_width() // 2 - 5, sy + y_off, bs.get_width() + 10, bs.get_height() + 4)
            pygame.draw.rect(self.screen, col, br, border_radius=4)
            pygame.draw.rect(self.screen, (255, 255, 255), br, 1, border_radius=4)
            self.screen.blit(bs, (br.x + 5, br.y + 2))

    def _handle_chat_field_keydown(self, event: pygame.event.Event):
        fld = self.chat_active_field
        if not fld:
            return
        if event.key == pygame.K_ESCAPE:
            self.chat_active_field = None
            self.status_toast = "Chat input unfocused"
            return
        if event.key == pygame.K_PAGEUP:
            self.page_chat_up()
            return
        if event.key == pygame.K_PAGEDOWN:
            self.page_chat_down()
            return
        if event.key == pygame.K_TAB:
            order = ["message", "include_regex", "exclude_regex"]
            idx = (order.index(fld) + 1) % len(order) if fld in order else 0
            self.chat_active_field = order[idx]
            return
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if fld == "message":
                if self.chat_input_buffer.strip():
                    self.send_viewer_chat_message()
            else:
                self.chat_active_field = None
                self.status_toast = f"Chat regex filter updated"
            return
        if event.key == pygame.K_BACKSPACE:
            ctrl = bool(event.mod & pygame.KMOD_CTRL)
            if fld == "message":
                self.chat_input_buffer = "" if ctrl else self.chat_input_buffer[:-1]
            elif fld == "include_regex":
                self.chat_include_regex = "" if ctrl else self.chat_include_regex[:-1]
            elif fld == "exclude_regex":
                self.chat_exclude_regex = "" if ctrl else self.chat_exclude_regex[:-1]
            return
        if (event.mod & pygame.KMOD_CTRL) and event.key in (pygame.K_b, pygame.K_i, pygame.K_u):
            if fld == "message":
                if event.key == pygame.K_b:
                    self.insert_chat_markup("b")
                elif event.key == pygame.K_i:
                    self.insert_chat_markup("i")
                elif event.key == pygame.K_u:
                    self.insert_chat_markup("u")
            return
        if event.unicode and event.unicode.isprintable() and event.unicode not in ("\r", "\n", "\t"):
            if fld == "message":
                if len(self.chat_input_buffer) < mosfet_client.MAX_CHAT_MESSAGE_LEN:
                    self.chat_input_buffer += event.unicode
            elif fld == "include_regex":
                if len(self.chat_include_regex) < MAX_CHAT_REGEX_LEN:
                    self.chat_include_regex += event.unicode
                    self.chat_scroll_offset = 0
            elif fld == "exclude_regex":
                if len(self.chat_exclude_regex) < MAX_CHAT_REGEX_LEN:
                    self.chat_exclude_regex += event.unicode
                    self.chat_scroll_offset = 0

    def _submit_chat_id_modal(self):
        self_id = self.chat_id_modal_buffers.get("self_identity", "").strip()
        self_nm = self.chat_id_modal_buffers.get("self_name", "").strip()
        if self_id or self_nm:
            self.associate_own_identity_and_name(self_id or self.get_viewer_chat_identity(), self_nm)
        cid = self.chat_id_modal_buffers.get("contact_identity", "").strip()
        cnm = self.chat_id_modal_buffers.get("contact_name", "").strip()
        if cid:
            self.associate_incoming_identity_with_name(cid, cnm)
        self.chat_id_modal_active = False

    def _handle_chat_id_modal_keydown(self, event: pygame.event.Event):
        fields = ["self_identity", "self_name", "contact_identity", "contact_name"]
        fld = self.chat_id_modal_active_field
        if event.key == pygame.K_ESCAPE:
            self.chat_id_modal_active = False
            self.status_toast = "Closed Chat Identity & Name Manager"
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._submit_chat_id_modal()
        elif event.key == pygame.K_TAB:
            idx = (fields.index(fld) + 1) % len(fields) if fld in fields else 0
            self.chat_id_modal_active_field = fields[idx]
        elif event.key == pygame.K_BACKSPACE:
            if event.mod & pygame.KMOD_CTRL:
                self.chat_id_modal_buffers[fld] = ""
            else:
                self.chat_id_modal_buffers[fld] = self.chat_id_modal_buffers.get(fld, "")[:-1]
        elif event.unicode and event.unicode.isprintable() and event.unicode not in ("\r", "\n", "\t"):
            if len(self.chat_id_modal_buffers.get(fld, "")) < 64:
                self.chat_id_modal_buffers[fld] = self.chat_id_modal_buffers.get(fld, "") + event.unicode

    def _handle_chat_id_modal_mouse_down(self, event: pygame.event.Event):
        mx, my = event.pos
        for fld, f_rect in getattr(self, "_chat_id_modal_field_rects", {}).items():
            if f_rect.collidepoint(mx, my):
                self.chat_id_modal_active_field = fld
                return
        for c_rect, cid, cname in getattr(self, "_chat_id_modal_contact_rects", []):
            if c_rect.collidepoint(mx, my):
                self.chat_id_modal_buffers["contact_identity"] = cid
                self.chat_id_modal_buffers["contact_name"] = cname
                self.chat_id_modal_active_field = "contact_name"
                return
        if hasattr(self, "_chat_id_modal_save_self_rect") and self._chat_id_modal_save_self_rect.collidepoint(mx, my):
            self.associate_own_identity_and_name(
                self.chat_id_modal_buffers.get("self_identity", ""),
                self.chat_id_modal_buffers.get("self_name", ""),
            )
            return
        if hasattr(self, "_chat_id_modal_save_contact_rect") and self._chat_id_modal_save_contact_rect.collidepoint(mx, my):
            cid = self.chat_id_modal_buffers.get("contact_identity", "").strip()
            cnm = self.chat_id_modal_buffers.get("contact_name", "").strip()
            if cid:
                self.associate_incoming_identity_with_name(cid, cnm)
                self.chat_id_modal_buffers["contact_identity"] = ""
                self.chat_id_modal_buffers["contact_name"] = ""
            return
        if hasattr(self, "_chat_id_modal_save_all_rect") and self._chat_id_modal_save_all_rect.collidepoint(mx, my):
            self._submit_chat_id_modal()
            return
        if hasattr(self, "_chat_id_modal_close_rect") and self._chat_id_modal_close_rect.collidepoint(mx, my):
            self.chat_id_modal_active = False
            return
        if hasattr(self, "_chat_id_modal_rect") and not self._chat_id_modal_rect.collidepoint(mx, my):
            self.chat_id_modal_active = False

    def draw_chat_identity_dialog(self):
        overlay = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 165))
        self.screen.blit(overlay, (0, 0))

        box_w, box_h = 540, 410
        box_x = (self.width - box_w) // 2
        box_y = (self.height - box_h) // 2
        self._chat_id_modal_rect = pygame.Rect(box_x, box_y, box_w, box_h)
        self._chat_id_modal_field_rects = {}
        self._chat_id_modal_contact_rects = []

        pygame.draw.rect(self.screen, (20, 26, 38), self._chat_id_modal_rect, border_radius=8)
        pygame.draw.rect(self.screen, (75, 195, 255), self._chat_id_modal_rect, 2, border_radius=8)

        title = "CHAT IDENTITY & NAME ASSOCIATIONS (LOCAL & PRIVATE)"
        self.screen.blit(self.font_md.render(title, True, (110, 235, 255)), (box_x + 16, box_y + 12))
        sub = "Names are converted to identities before sending and never transmitted in the open."
        self.screen.blit(self.font_sm_thin.render(sub, True, (155, 175, 200)), (box_x + 16, box_y + 32))

        cursor_on = (int(time.time() * 2) % 2) == 0

        # Section 1: Your Identity & Name
        self.screen.blit(self.font_sm_bold.render("1. Your Identity (Banc ID):", True, (200, 220, 245)), (box_x + 16, box_y + 58))
        self.screen.blit(self.font_sm_bold.render("Your Display Name (Local Alias):", True, (200, 220, 245)), (box_x + 230, box_y + 58))

        r_self_id = pygame.Rect(box_x + 16, box_y + 76, 200, 26)
        r_self_nm = pygame.Rect(box_x + 230, box_y + 76, 200, 26)
        self._chat_id_modal_field_rects["self_identity"] = r_self_id
        self._chat_id_modal_field_rects["self_name"] = r_self_nm

        for fk, rct in (("self_identity", r_self_id), ("self_name", r_self_nm)):
            act = (self.chat_id_modal_active_field == fk)
            pygame.draw.rect(self.screen, (12, 16, 24), rct, border_radius=4)
            pygame.draw.rect(self.screen, (80, 230, 255) if act else (65, 85, 110), rct, 2 if act else 1, border_radius=4)
            val = self.chat_id_modal_buffers.get(fk, "") + ("|" if (act and cursor_on) else "")
            self.screen.blit(self.font_sm.render(val[-26:], True, (245, 250, 255)), (rct.x + 6, rct.y + 6))

        self._chat_id_modal_save_self_rect = pygame.Rect(box_x + 440, box_y + 76, 84, 26)
        pygame.draw.rect(self.screen, (30, 105, 135), self._chat_id_modal_save_self_rect, border_radius=4)
        pygame.draw.rect(self.screen, (90, 210, 255), self._chat_id_modal_save_self_rect, 1, border_radius=4)
        self.screen.blit(self.font_sm_bold.render("Set Self", True, (255, 255, 255)), (box_x + 455, box_y + 82))

        # Section 2: Incoming Identity -> Assigned Name
        self.screen.blit(self.font_sm_bold.render("2. Incoming Identity:", True, (200, 220, 245)), (box_x + 16, box_y + 116))
        self.screen.blit(self.font_sm_bold.render("Assigned Friendly Name:", True, (200, 220, 245)), (box_x + 230, box_y + 116))

        r_cid = pygame.Rect(box_x + 16, box_y + 134, 200, 26)
        r_cnm = pygame.Rect(box_x + 230, box_y + 134, 200, 26)
        self._chat_id_modal_field_rects["contact_identity"] = r_cid
        self._chat_id_modal_field_rects["contact_name"] = r_cnm

        for fk, rct in (("contact_identity", r_cid), ("contact_name", r_cnm)):
            act = (self.chat_id_modal_active_field == fk)
            pygame.draw.rect(self.screen, (12, 16, 24), rct, border_radius=4)
            pygame.draw.rect(self.screen, (80, 230, 255) if act else (65, 85, 110), rct, 2 if act else 1, border_radius=4)
            val = self.chat_id_modal_buffers.get(fk, "") + ("|" if (act and cursor_on) else "")
            self.screen.blit(self.font_sm.render(val[-26:], True, (245, 250, 255)), (rct.x + 6, rct.y + 6))

        self._chat_id_modal_save_contact_rect = pygame.Rect(box_x + 440, box_y + 134, 84, 26)
        pygame.draw.rect(self.screen, (35, 120, 70), self._chat_id_modal_save_contact_rect, border_radius=4)
        pygame.draw.rect(self.screen, (85, 230, 140), self._chat_id_modal_save_contact_rect, 1, border_radius=4)
        self.screen.blit(self.font_sm_bold.render("Assign", True, (255, 255, 255)), (box_x + 460, box_y + 140))

        # Section 3: Saved & Recent Identities List (click to edit)
        self.screen.blit(self.font_sm_bold.render("Saved Associations & Recent Senders (Click row to edit):", True, (255, 215, 110)), (box_x + 16, box_y + 174))
        list_rect = pygame.Rect(box_x + 16, box_y + 194, box_w - 32, 156)
        pygame.draw.rect(self.screen, (12, 16, 24), list_rect, border_radius=4)
        pygame.draw.rect(self.screen, (55, 72, 96), list_rect, 1, border_radius=4)

        combined: List[Tuple[str, str]] = []
        seen_ids = set()
        for k, v in sorted(self.chat_identity_store.contacts.items()):
            combined.append((k, v))
            seen_ids.add(k.lower())
        for m in reversed(self.chat_history):
            sid = str(m.get("sender_identity") or "")
            if sid and sid.lower() not in seen_ids:
                seen_ids.add(sid.lower())
                combined.append((sid, self.chat_identity_store.contacts.get(sid, "")))

        for idx, (cid, cname) in enumerate(combined[:7]):
            ry = list_rect.y + 6 + idx * 21
            r_row = pygame.Rect(list_rect.x + 6, ry, list_rect.width - 12, 19)
            self._chat_id_modal_contact_rects.append((r_row, cid, cname))
            pygame.draw.rect(self.screen, (24, 34, 50), r_row, border_radius=3)
            lbl = f"Identity: {cid:<20}  ->  Name: {cname if cname else '(unassigned - click to name)'}"
            col = (115, 245, 175) if cname else (175, 190, 210)
            self.screen.blit(self.font_sm.render(lbl[:68], True, col), (r_row.x + 8, r_row.y + 2))

        btn_y = box_y + box_h - 42
        self._chat_id_modal_save_all_rect = pygame.Rect(box_x + box_w - 210, btn_y, 105, 28)
        pygame.draw.rect(self.screen, (35, 120, 70), self._chat_id_modal_save_all_rect, border_radius=4)
        pygame.draw.rect(self.screen, (90, 230, 140), self._chat_id_modal_save_all_rect, 1, border_radius=4)
        self.screen.blit(self.font_sm_bold.render("Save & Close", True, (255, 255, 255)), (box_x + box_w - 198, btn_y + 7))

        self._chat_id_modal_close_rect = pygame.Rect(box_x + box_w - 96, btn_y, 80, 28)
        pygame.draw.rect(self.screen, (90, 40, 40), self._chat_id_modal_close_rect, border_radius=4)
        pygame.draw.rect(self.screen, (200, 95, 95), self._chat_id_modal_close_rect, 1, border_radius=4)
        self.screen.blit(self.font_sm_bold.render("Close", True, (240, 240, 240)), (box_x + box_w - 74, btn_y + 7))

    def set_wiu_sort(self, sort_by: str, toggle_if_same: bool = True):
        sort_by = sort_by.lower()
        if sort_by not in ("wiu", "rssi", "pkts"):
            sort_by = "wiu"
        if sort_by == self.wiu_sort_by:
            if toggle_if_same:
                self.wiu_sort_desc = not self.wiu_sort_desc
        else:
            self.wiu_sort_by = sort_by
            # For RSSI and Packet count, default to descending (strongest/highest first); for WIU IDs, default to ascending
            self.wiu_sort_desc = (sort_by in ("rssi", "pkts"))
        self.wiu_scroll_offset = 0
        lbl = {"wiu": "WIU ID", "rssi": "Average RSSI", "pkts": "Packet Count"}.get(self.wiu_sort_by, self.wiu_sort_by.upper())
        dir_lbl = "descending" if self.wiu_sort_desc else "ascending"
        self.status_toast = f"WIU Table: Sorted by {lbl} ({dir_lbl})"

    def cycle_wiu_sort(self):
        order = ["wiu", "rssi", "pkts"]
        cur_idx = order.index(self.wiu_sort_by) if self.wiu_sort_by in order else 0
        next_mode = order[(cur_idx + 1) % len(order)]
        self.set_wiu_sort(next_mode, toggle_if_same=False)

    def _handle_rename_keydown(self, event: pygame.event.Event):
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.selected_id:
                self.prefs.set_label(self.selected_id, self.rename_buffer.strip())
                self.save_preferences()
                self.status_toast = f"Saved custom name for {self.selected_id}: '{self.rename_buffer.strip()}'"
            self.renaming_active = False
        elif event.key == pygame.K_ESCAPE:
            self.renaming_active = False
            self.status_toast = "Rename cancelled"
        elif event.key == pygame.K_BACKSPACE:
            if event.mod & pygame.KMOD_CTRL:
                self.rename_buffer = ""
            else:
                self.rename_buffer = self.rename_buffer[:-1]
        else:
            if event.unicode and event.unicode.isprintable():
                self.rename_buffer += event.unicode

    def _open_inspector_for(self, elem_id: str, pos: Tuple[int, int]):
        self.readonly_inspector_id = elem_id
        self.inspector_pos = pos
        self.inspector_active_field = None
        self.inspector_edit_buffers.clear()
        state = self.current_state()
        target = self._lookup_any_element(state, elem_id) if state else None
        if target:
            for k in ("wiu_id", "occ_bit_offset", "cmd_bit_offset", "sig_bit_offset", "ctc_id", "ctc_rules"):
                if k in target:
                    v = target.get(k)
                    self.inspector_edit_buffers[k] = str(v) if v is not None else ""

    def _apply_inspector_temp_overrides(self):
        eid = self.readonly_inspector_id
        if not eid:
            return
        ovr: Dict[str, Any] = {}
        for k, raw in self.inspector_edit_buffers.items():
            s = raw.strip()
            if k in ("ctc_id", "ctc_rules", "railroads", "subdivisions"):
                val_clean = "" if (s == "" or s.lower() == "none") else s
                if k in ("railroads", "subdivisions") and val_clean:
                    ok_v, err_v = validate_rr_id_csv(val_clean)
                    if not ok_v:
                        self.status_toast = f"Invalid {k}: {err_v}"
                        return
                ovr[k] = val_clean
            elif s == "" or s.lower() == "none":
                ovr[k] = None
            elif s.lstrip("-").isdigit():
                ovr[k] = int(s)
        if "occ_bit_offset" in ovr:
            ovr["has_occ_bit"] = ovr["occ_bit_offset"] is not None
        self.temp_wiu_overrides[eid] = ovr
        state = self.current_state()
        if state:
            self._apply_local_temp_overrides_to_state(state)
        self._send_temp_override_to_engine("SET_TEMP_OVERRIDE", {"id": eid, **ovr})
        self.inspector_active_field = None
        self.status_toast = f"Applied temporary WIU/Bit/CTC overrides for '{eid}' (session-only, lost on exit)."

    def _revert_inspector_temp_overrides(self):
        eid = self.readonly_inspector_id
        if not eid:
            return
        self.temp_wiu_overrides.pop(eid, None)
        orig = self.orig_element_bindings.get(eid)
        state = self.current_state()
        if state and orig and eid in state.get("elements", {}):
            for k, v in orig.items():
                state["elements"][eid][k] = v
                if k in self.inspector_edit_buffers:
                    self.inspector_edit_buffers[k] = str(v) if v is not None else ""
        self._send_temp_override_to_engine("REVERT_TEMP_OVERRIDE", {"id": eid})
        self.inspector_active_field = None
        self.status_toast = f"Reverted '{eid}' WIU/Bit/CTC overrides to original values."

    def _handle_inspector_edit_keydown(self, event: pygame.event.Event):
        fld = self.inspector_active_field
        if not fld:
            return
        is_text_fld = fld in ("ctc_id", "ctc_rules", "railroads", "subdivisions")
        if event.key == pygame.K_ESCAPE:
            self.inspector_active_field = None
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._apply_inspector_temp_overrides()
        elif event.key == pygame.K_TAB:
            keys = list(self.inspector_edit_rects.keys())
            if keys and fld in keys:
                idx = (keys.index(fld) + 1) % len(keys)
                self.inspector_active_field = keys[idx]
        elif event.key == pygame.K_BACKSPACE:
            if event.mod & pygame.KMOD_CTRL:
                self.inspector_edit_buffers[fld] = ""
            else:
                self.inspector_edit_buffers[fld] = self.inspector_edit_buffers.get(fld, "")[:-1]
        elif is_text_fld and (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_v:
            try:
                import tkinter as tk
                r = tk.Tk()
                r.withdraw()
                clip = r.clipboard_get()
                r.destroy()
                if clip:
                    clean = "".join(ch for ch in str(clip) if ch.isprintable())
                    self.inspector_edit_buffers[fld] = self.inspector_edit_buffers.get(fld, "") + clean
            except Exception:
                pass
        elif is_text_fld:
            if event.unicode and event.unicode.isprintable():
                self.inspector_edit_buffers[fld] = self.inspector_edit_buffers.get(fld, "") + event.unicode
        elif event.unicode and (event.unicode.isdigit() or event.unicode in "-"):
            self.inspector_edit_buffers[fld] = self.inspector_edit_buffers.get(fld, "") + event.unicode

    def _handle_global_keydown(self, event: pygame.event.Event) -> bool:
        if event.key == pygame.K_b:
            if self.banc_coverage_modal:
                self.close_banc_coverage_modal()
            else:
                self.open_banc_coverage_modal()
            return True
        if event.key == pygame.K_o:
            self.toggle_local_layout_prompt()
            return True
        if event.key == pygame.K_m:
            self.show_coverage_map = not self.show_coverage_map
            if self.show_coverage_map:
                self.status_toast = "Coverage Map opened: Pan/Drag, Scroll to Zoom, 'F' Fit, 'S' Satellite/Streets, Esc to close"
            else:
                self.status_toast = "Coverage Map closed"
            return True
        if event.key == pygame.K_ESCAPE:
            if self.show_coverage_map:
                self.show_coverage_map = False
                self.status_toast = "Coverage Map closed"
                return True
            closed_any = False
            if self.readonly_inspector_id:
                self.readonly_inspector_id = None
                self.inspector_active_field = None
                self.inspector_dragging = False
                closed_any = True
            if self.ctc_panel_elem_id:
                self.ctc_panel_elem_id = None
                self.ctc_panel_dragging = False
                closed_any = True
            if self.wiu_panel_wiu_id:
                self.wiu_panel_wiu_id = None
                self.wiu_panel_elem_id = None
                self.wiu_panel_dragging = False
                closed_any = True
            if self.wiu_timeline_open:
                self.wiu_timeline_open = False
                self.wiu_timeline_dragging = False
                closed_any = True
            if self.emp_history_conv_key:
                self.emp_history_conv_key = None
                self.emp_history_dragging = False
                closed_any = True
            if self.map_selected_id or self.map_selected_gps:
                self.map_selected_id = None
                self.map_selected_gps = None
                self.map_selected_label = ""
                self.map_selected_conv_key = None
                closed_any = True
            if self.scroller_sel_start is not None or self.scroller_sel_end is not None:
                self.scroller_sel_start = None
                self.scroller_sel_end = None
                closed_any = True
            if closed_any:
                self.status_toast = "Closed details / map / selection"
                return True
        if (event.mod & pygame.KMOD_CTRL) and event.key == pygame.K_c:
            self.copy_selected_scroller_packets()
            return True
        if event.key == pygame.K_F2:
            self.toggle_research_mode()
            return True
        if event.key == pygame.K_c and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_ALT)):
            if not getattr(self, "research_mode", False):
                self.status_toast = "Simple Monitoring Mode: click [Mode: Monitor] (or F2) to enable WIU/CTC Research Mode"
                return True
            self._toggle_ctc_bits_panel()
            return True
        if event.key == pygame.K_p and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_ALT)):
            if not getattr(self, "research_mode", False):
                self.status_toast = "Simple Monitoring Mode: click [Mode: Monitor] (or F2) to enable WIU/CTC Research Mode"
                return True
            self._toggle_wiu_research_panel()
            return True
        if event.key == pygame.K_t and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_ALT)):
            if not getattr(self, "research_mode", False):
                self.status_toast = "Simple Monitoring Mode: click [Mode: Monitor] (or F2) to enable WIU/CTC Research Mode"
                return True
            self.wiu_timeline_open = not self.wiu_timeline_open
            self.status_toast = (
                "WIU/CTC Activity Timeline opened (click any WIU row to inspect bits, T/Esc to close)"
                if self.wiu_timeline_open else "WIU/CTC Activity Timeline closed"
            )
            return True
        if event.key == pygame.K_HOME:
            mx, my = pygame.mouse.get_pos()
            is_emp = (self.emp_panel_rect.width > 0 and (
                self.emp_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_EMP_PANEL" or
                (self.last_scrolled_panel == "emp_panel" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            is_wiu = (not is_emp and self.addr_table_panel_rect.width > 0 and (
                self.addr_table_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_ADDRESS_TABLE" or
                (self.last_scrolled_panel == "address_table" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            if is_emp:
                self.emp_scroll_offset = 0
                self.status_toast = "EMP Panel: Jumped to top"
            elif is_wiu:
                self.wiu_scroll_offset = 0
                self.status_toast = "WIU Table: Jumped to top"
            else:
                self.scroller_scroll_offset = 0
                self.status_toast = "Packet Scroller: Jumped to top (live)"
            return True
        if event.key == pygame.K_PAGEUP:
            mx, my = pygame.mouse.get_pos()
            is_chat = (self.chat_panel_rect.width > 0 and (
                self.chat_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_CHAT" or
                self.last_scrolled_panel == "chat"
            ))
            is_emp = (not is_chat and self.emp_panel_rect.width > 0 and (
                self.emp_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_EMP_PANEL" or
                (self.last_scrolled_panel == "emp_panel" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            is_wiu = (not is_chat and not is_emp and self.addr_table_panel_rect.width > 0 and (
                self.addr_table_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_ADDRESS_TABLE" or
                (self.last_scrolled_panel == "address_table" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            if is_chat:
                self.page_chat_up()
            elif is_emp:
                page_step = max(1, getattr(self, "emp_avail_rows", 8))
                self.emp_scroll_offset = max(0, self.emp_scroll_offset - page_step)
                self.status_toast = f"EMP Panel: Paged up (offset {self.emp_scroll_offset})"
            elif is_wiu:
                page_step = max(1, getattr(self, "addr_table_avail_rows", 10))
                self.wiu_scroll_offset = max(0, self.wiu_scroll_offset - page_step)
                self.status_toast = f"WIU Table: Paged up (offset {self.wiu_scroll_offset})"
            else:
                self.scroller_scroll_offset = min(max(0, len(self.scroller_history) - 1), self.scroller_scroll_offset + 10)
                self.status_toast = f"Packet Scroller: Scrolled back (+{self.scroller_scroll_offset})"
            return True
        if event.key == pygame.K_PAGEDOWN:
            mx, my = pygame.mouse.get_pos()
            is_chat = (self.chat_panel_rect.width > 0 and (
                self.chat_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_CHAT" or
                self.last_scrolled_panel == "chat"
            ))
            is_emp = (not is_chat and self.emp_panel_rect.width > 0 and (
                self.emp_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_EMP_PANEL" or
                (self.last_scrolled_panel == "emp_panel" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            is_wiu = (not is_chat and not is_emp and self.addr_table_panel_rect.width > 0 and (
                self.addr_table_panel_rect.collidepoint(mx, my) or
                self.selected_id == "SYS_ADDRESS_TABLE" or
                (self.last_scrolled_panel == "address_table" and not self.scroller_panel_rect.collidepoint(mx, my))
            ))
            if is_chat:
                self.page_chat_down()
            elif is_emp:
                page_step = max(1, getattr(self, "emp_avail_rows", 8))
                max_scroll = max(0, getattr(self, "emp_total_items", 0) - page_step)
                self.emp_scroll_offset = min(max_scroll, self.emp_scroll_offset + page_step)
                self.status_toast = f"EMP Panel: Paged down (offset {self.emp_scroll_offset})"
            elif is_wiu:
                page_step = max(1, getattr(self, "addr_table_avail_rows", 10))
                max_scroll = max(0, getattr(self, "addr_table_total_items", 0) - page_step)
                self.wiu_scroll_offset = min(max_scroll, self.wiu_scroll_offset + page_step)
                self.status_toast = f"WIU Table: Paged down (offset {self.wiu_scroll_offset})"
            else:
                self.scroller_scroll_offset = max(0, self.scroller_scroll_offset - 10)
                self.status_toast = f"Packet Scroller: Scrolled forward (+{self.scroller_scroll_offset})"
            return True
        if event.key == pygame.K_ESCAPE and self.readonly_inspector_id:
            self.readonly_inspector_id = None
            self.inspector_dragging = False
            self.status_toast = "Closed read-only element inspector"
            return True
        if event.key == pygame.K_q: return False
        elif event.key == pygame.K_e:
            self.edit_mode = not self.edit_mode
            if self.edit_mode:
                self.readonly_inspector_id = None
            self.status_toast = f"Edit Mode {'ENABLED' if self.edit_mode else 'DISABLED'}"
        elif event.key == pygame.K_SPACE:
            self._toggle_pause()
        elif event.key in (pygame.K_LEFTBRACKET, pygame.K_COMMA):
            self._step_history(-1)
        elif event.key in (pygame.K_RIGHTBRACKET, pygame.K_PERIOD):
            self._step_history(1)
        elif event.key == pygame.K_l:
            if event.mod & pygame.KMOD_SHIFT:
                resp = self._send_engine_command("TOGGLE_RAW_LOGGING")
                if resp:
                    is_on = resp.get("raw_packet_logging", False)
                    st = "ENABLED" if is_on else "DISABLED"
                    self.status_toast = f"Engine Raw Packet Logging: {st}"
                else:
                    self.status_toast = "Could not communicate with Engine layout server"
            else:
                self._resume_live()
        elif event.key == pygame.K_r:
            self.reset_camera()
        elif event.key == pygame.K_s:
            self.save_preferences()
            self.status_toast = f"Saved user preferences to '{self.prefs.filepath}'"
        elif event.key == pygame.K_x:
            self.prefs.clear_all()
            self.status_toast = "Cleared local position/label overrides"
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.selected_id:
            state = self.current_state()
            target = self._lookup_any_element(state, self.selected_id) if state else None
            if target:
                lx, ly = self.get_elem_logical_pos(target)
                sx, sy = self.logical_to_screen(lx, ly)
                self._open_inspector_for(self.selected_id, (int(sx) + 24, int(sy) + 12))
                self.status_toast = f"Opened Details Inspector for '{self.selected_id}' (Esc or click outside to close)"
        elif event.key == pygame.K_w and not self.train_assign_active and not self.renaming_active:
            self.cycle_wiu_sort()
            return True
        elif event.key == pygame.K_n and self.edit_mode and self.selected_id:
            self._begin_rename(self.selected_id)
        return True

    def _begin_rename(self, elem_id: str):
        state = self.current_state()
        if not state: return
        el = state.get("elements", {}).get(elem_id)
        if not el: return
        self.renaming_active = True
        self.rename_buffer = self.get_elem_label(el)
        self.status_toast = f"Renaming {elem_id}: Type new name, Enter to save, Ctrl+BS to clear"

    def _handle_hud_button_click(self, mx: int, my: int) -> bool:
        """Handles top HUD bar button clicks with priority over any overlapping panels or overlays."""
        for btn_name, rect in getattr(self, "hud_buttons", {}).items():
            if not rect.collidepoint(mx, my):
                continue
            if btn_name == "prev": self._step_history(-1)
            elif btn_name == "pause": self._toggle_pause()
            elif btn_name == "next": self._step_history(1)
            elif btn_name == "live": self._resume_live()
            elif btn_name == "edit":
                self.edit_mode = not self.edit_mode
                if self.edit_mode:
                    self.readonly_inspector_id = None
                self.status_toast = f"Edit Mode {'ON' if self.edit_mode else 'OFF'}"
            elif btn_name == "save":
                self.save_preferences()
                self.status_toast = f"Saved overrides to '{self.prefs.filepath}'"
            elif btn_name == "toggle_labels":
                self.show_labels = not self.show_labels
                self.status_toast = f"Labels {'Shown' if self.show_labels else 'Hidden'}"
            elif btn_name == "toggle_inferred":
                self.show_inferred_trains = not self.show_inferred_trains
                self.status_toast = f"Inferred Train Badges {'Shown' if self.show_inferred_trains else 'Hidden'}"
            elif btn_name == "toggle_raw_log":
                resp = self._send_engine_command("TOGGLE_RAW_LOGGING")
                if resp:
                    is_on = resp.get("raw_packet_logging", False)
                    st = "ENABLED" if is_on else "DISABLED"
                    self.status_toast = f"Engine Raw Packet Logging: {st}"
                else:
                    self.status_toast = "Could not communicate with Engine layout server"
            elif btn_name == "coverage_map":
                self.show_coverage_map = not self.show_coverage_map
                if self.show_coverage_map:
                    self.status_toast = "Coverage Map opened: Pan/Drag, Scroll to Zoom, 'F' Fit, 'S' Satellite/Streets, Esc to close"
                else:
                    self.status_toast = "Coverage Map closed"
            elif btn_name == "banc_layouts":
                if self.banc_coverage_modal:
                    self.close_banc_coverage_modal()
                else:
                    self.open_banc_coverage_modal()
            elif btn_name == "local_layout":
                self.toggle_local_layout_prompt()
            elif btn_name == "toggle_research_mode":
                self.toggle_research_mode()
            return True
        return False

    def _handle_mouse_down(self, event: pygame.event.Event):
        mx, my = event.pos
        if event.button == 1 and self._handle_hud_button_click(mx, my):
            return
        if self.show_coverage_map and my >= 46:
            consumed = self.coverage_map_view.handle_mouse_down(event, 46)
            if getattr(self.coverage_map_view, "request_close", False):
                self.show_coverage_map = False
                self.coverage_map_view.request_close = False
                self.status_toast = "Coverage Map closed"
            if consumed:
                return
        if event.button == 1:
            if self.wiu_timeline_open and self.wiu_timeline_rect.width > 0:
                if self.wiu_timeline_close_rect.collidepoint(mx, my):
                    self.wiu_timeline_open = False
                    self.wiu_timeline_dragging = False
                    self.wiu_timeline_resizing = False
                    self.wiu_timeline_scrollbar_dragging = False
                    return
                if self.wiu_timeline_resize_rect.width > 0 and self.wiu_timeline_resize_rect.collidepoint(mx, my):
                    self.wiu_timeline_resizing = True
                    self.wiu_timeline_resize_start_mouse = (mx, my)
                    self.wiu_timeline_resize_start_size = (self.wiu_timeline_rect.width, self.wiu_timeline_rect.height)
                    return
                if self.wiu_timeline_scrollbar_track_rect.width > 0 and self.wiu_timeline_scrollbar_track_rect.collidepoint(mx, my):
                    if self.wiu_timeline_scrollbar_thumb_rect.collidepoint(mx, my):
                        self.wiu_timeline_scrollbar_dragging = True
                        self.wiu_timeline_scrollbar_drag_offset = my - self.wiu_timeline_scrollbar_thumb_rect.y
                    else:
                        tr = self.wiu_timeline_scrollbar_track_rect
                        th = max(1, self.wiu_timeline_scrollbar_thumb_rect.height)
                        usable = max(1, tr.height - th)
                        frac = max(0.0, min(1.0, (my - tr.y - th // 2) / float(usable)))
                        self.wiu_timeline_scroll_y = int(round(frac * self.wiu_timeline_max_scroll_y))
                        self.wiu_timeline_scrollbar_dragging = True
                        self.wiu_timeline_scrollbar_drag_offset = th // 2
                    return
                if self.wiu_timeline_filter_rect.width > 0 and self.wiu_timeline_filter_rect.collidepoint(mx, my):
                    self.wiu_timeline_rr_filter = not self.wiu_timeline_rr_filter
                    self.wiu_timeline_scroll_y = 0
                    self.status_toast = (
                        "Timeline Events Filter ON: showing WIU/CTC packets matching observed trains' RR & SubDiv"
                        if self.wiu_timeline_rr_filter else "Timeline Events Filter OFF: showing all WIU/CTC packets"
                    )
                    return
                if self.wiu_timeline_obs_rect.width > 0 and self.wiu_timeline_obs_rect.collidepoint(mx, my):
                    self.wiu_timeline_mode = "observed" if self.wiu_timeline_mode != "observed" else "timeline"
                    self.wiu_timeline_scroll_y = 0
                    self.status_toast = (
                        "Observed Trains Discovery View (filtered by Track RR & Subdivision)"
                        if self.wiu_timeline_mode == "observed" else "WIU / CTC Activity Change Timeline"
                    )
                    return
                if self.wiu_timeline_mode_rect.width > 0 and self.wiu_timeline_mode_rect.collidepoint(mx, my):
                    self.wiu_timeline_mode = "corridor" if self.wiu_timeline_mode != "corridor" else "timeline"
                    self.wiu_timeline_scroll_y = 0
                    self.status_toast = (
                        "WIU Corridor Sequence View (inferred physical track order from single-SDR train waves)"
                        if self.wiu_timeline_mode == "corridor" else "WIU / CTC Activity Change Timeline"
                    )
                    return
                if self.wiu_timeline_export_rect.width > 0 and self.wiu_timeline_export_rect.collidepoint(mx, my):
                    self._export_wiu_discovery_from_engine()
                    return
                if self.wiu_timeline_reset_rect.width > 0 and self.wiu_timeline_reset_rect.collidepoint(mx, my):
                    self.confirm_start_over_active = True
                    self.status_toast = "Confirm Start Over: revert to original layout and discard all discovery data?"
                    return
                for ap_rect, ap_info in getattr(self, "wiu_timeline_apply_rr_rects", []):
                    if ap_rect.collidepoint(mx, my):
                        self._apply_inferred_rr_subdiv_to_track(ap_info)
                        return
                for act_rect, act_info in getattr(self, "wiu_timeline_action_rects", []):
                    if act_rect.collidepoint(mx, my):
                        self._handle_wiu_timeline_action(act_info)
                        return
                for r_rect, ev_info in self.wiu_timeline_row_rects:
                    if r_rect.collidepoint(mx, my):
                        if ev_info.get("kind") == "WIU" and ev_info.get("id"):
                            self._open_wiu_research_for(str(ev_info["id"]), elem_id=None)
                        return
                if self.wiu_timeline_rect.collidepoint(mx, my):
                    self.wiu_timeline_dragging = True
                    self.wiu_timeline_drag_offset = (self.wiu_timeline_rect.x - mx, self.wiu_timeline_rect.y - my)
                    return

            if self.wiu_panel_wiu_id and self.wiu_panel_rect.width > 0:
                if self.wiu_panel_close_rect.collidepoint(mx, my):
                    self.wiu_panel_wiu_id = None
                    self.wiu_panel_elem_id = None
                    self.wiu_panel_dragging = False
                    return
                if self.wiu_panel_timeline_rect.width > 0 and self.wiu_panel_timeline_rect.collidepoint(mx, my):
                    self.wiu_timeline_open = not self.wiu_timeline_open
                    return
                if self.wiu_panel_export_rect.width > 0 and self.wiu_panel_export_rect.collidepoint(mx, my):
                    self._export_wiu_discovery_from_engine()
                    return
                if self.wiu_panel_try_rect.width > 0 and self.wiu_panel_try_rect.collidepoint(mx, my):
                    self._apply_wiu_panel_probe_override()
                    return
                for lk_key, lk_rect in self.wiu_panel_lock_btn_rects.items():
                    if lk_rect.width > 0 and lk_rect.collidepoint(mx, my):
                        self._toggle_wiu_lock_field(lk_key)
                        return
                for b_idx, b_rect in self.wiu_panel_bit_rects:
                    if b_rect.collidepoint(mx, my):
                        self.wiu_panel_probe_bit = b_idx
                        self.status_toast = f"WIU {self.wiu_panel_wiu_id}: pinned probe at bit offset {b_idx}"
                        return
                if self.wiu_panel_rect.collidepoint(mx, my):
                    self.wiu_panel_dragging = True
                    self.wiu_panel_drag_offset = (self.wiu_panel_rect.x - mx, self.wiu_panel_rect.y - my)
                    return

            if self.emp_history_conv_key and self.emp_history_rect.width > 0 and event.button in (1, 3):
                if self.emp_history_close_rect.width > 0 and self.emp_history_close_rect.collidepoint(mx, my):
                    self.emp_history_conv_key = None
                    self.emp_history_dragging = False
                    self.emp_history_resizing = False
                    return
                if event.button == 1 and self.emp_history_resize_rect.width > 0 and self.emp_history_resize_rect.collidepoint(mx, my):
                    self.emp_history_resizing = True
                    self.emp_history_resize_start_mouse = (mx, my)
                    self.emp_history_resize_start_size = (self.emp_history_rect.width, self.emp_history_rect.height)
                    self.status_toast = "Resizing EMP Link History popup (drag corner)..."
                    return
                for h_rect, h_entry in getattr(self, "emp_history_row_rects", []):
                    if h_rect.collidepoint(mx, my):
                        if h_entry.get("lat") is not None and h_entry.get("lon") is not None:
                            try:
                                la = float(h_entry["lat"])
                                lo = float(h_entry["lon"])
                                self.map_selected_id = None
                                self.map_selected_conv_key = None
                                self.map_selected_gps = (la, lo)
                                self.map_selected_label = f"E{h_entry.get('emsg_id', '')} hist ({la:.5f}, {lo:.5f})"
                                self.status_toast = f"Showing historical GPS for E{h_entry.get('emsg_id', '')} ({la:.5f}, {lo:.5f})"
                            except (ValueError, TypeError):
                                pass
                        return
                if self.emp_history_rect.collidepoint(mx, my):
                    self.emp_history_dragging = True
                    self.emp_history_drag_offset = (self.emp_history_rect.x - mx, self.emp_history_rect.y - my)
                    return

            if self.ctc_panel_elem_id and self.ctc_panel_rect.width > 0:
                if self.ctc_panel_close_rect.collidepoint(mx, my):
                    self.ctc_panel_elem_id = None
                    self.ctc_panel_dragging = False
                    return
                if self.ctc_panel_lsb_rect.collidepoint(mx, my):
                    self.ctc_panel_lsb_override = not bool(self.ctc_panel_effective_lsb_left)
                    lbl_lsb = "LSB-LT" if self.ctc_panel_lsb_override else "LSB-RT"
                    self.status_toast = f"CTC Panel view flipped to {lbl_lsb} (display only)"
                    return
                if self.ctc_panel_rect.collidepoint(mx, my):
                    self.ctc_panel_dragging = True
                    self.ctc_panel_drag_offset = (self.ctc_panel_rect.x - mx, self.ctc_panel_rect.y - my)
                    return

            if self.readonly_inspector_id and self.inspector_rect.width > 0:
                if self.inspector_close_rect.collidepoint(mx, my):
                    self.readonly_inspector_id = None
                    self.inspector_active_field = None
                    self.inspector_dragging = False
                    return
                if self.inspector_apply_ovr_rect.width > 0 and self.inspector_apply_ovr_rect.collidepoint(mx, my):
                    self._apply_inspector_temp_overrides()
                    return
                if self.inspector_revert_ovr_rect.width > 0 and self.inspector_revert_ovr_rect.collidepoint(mx, my):
                    self._revert_inspector_temp_overrides()
                    return
                if self.inspector_copy_hex_rect.width > 0 and self.inspector_copy_hex_rect.collidepoint(mx, my):
                    raw_hex = getattr(self, "inspector_last_raw_hex", "")
                    if raw_hex:
                        self._copy_text_to_clipboard(raw_hex)
                        self.status_toast = f"Copied raw hex ({len(raw_hex)} chars) to clipboard!"
                    else:
                        self.status_toast = "No raw packet hex available to copy."
                    return
                if self.inspector_obs_sig_rect.width > 0 and self.inspector_obs_sig_rect.collidepoint(mx, my):
                    sig_eid = str(self.readonly_inspector_id or "").strip()
                    if sig_eid:
                        self._open_observed_signal_modal(ot=None, prefill_signal_id=sig_eid)
                    return
                for fld, f_rect in self.inspector_edit_rects.items():
                    if f_rect.collidepoint(mx, my):
                        self.inspector_active_field = fld
                        return
                if self.inspector_rect.collidepoint(mx, my):
                    self.inspector_active_field = None
                    self.inspector_dragging = True
                    self.inspector_drag_offset = (self.inspector_rect.x - mx, self.inspector_rect.y - my)
                    return
                else:
                    self.readonly_inspector_id = None
                    self.inspector_active_field = None
                    self.inspector_dragging = False

            if (self.map_selected_id or self.map_selected_gps) and self.map_inset_rect.width > 0 and not self.map_inset_rect.collidepoint(mx, my):
                self.map_selected_id = None
                self.map_selected_gps = None
                self.map_selected_label = ""
                self.map_selected_conv_key = None
            elif (self.map_selected_id or self.map_selected_gps) and self.map_inset_rect.width > 0 and self.map_inset_rect.collidepoint(mx, my):
                if self.map_inset_zoom_in_rect.width > 0 and self.map_inset_zoom_in_rect.collidepoint(mx, my):
                    self._adjust_map_inset_zoom(1)
                    return
                if self.map_inset_zoom_out_rect.width > 0 and self.map_inset_zoom_out_rect.collidepoint(mx, my):
                    self._adjust_map_inset_zoom(-1)
                    return
                return

            for b_key, b_rect in self.addr_table_btn_rects.items():
                if b_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "address_table"
                    page_step = max(1, getattr(self, "addr_table_avail_rows", 10))
                    max_scroll = max(0, getattr(self, "addr_table_total_items", 0) - page_step)
                    if b_key == "top":
                        self.wiu_scroll_offset = 0
                        self.status_toast = "WIU Table: Jumped to top"
                    elif b_key == "pgup":
                        self.wiu_scroll_offset = max(0, self.wiu_scroll_offset - page_step)
                        self.status_toast = f"WIU Table: Paged up (offset {self.wiu_scroll_offset})"
                    elif b_key == "pgdn":
                        self.wiu_scroll_offset = min(max_scroll, self.wiu_scroll_offset + page_step)
                        self.status_toast = f"WIU Table: Paged down (offset {self.wiu_scroll_offset})"
                    elif b_key == "timeline":
                        self.wiu_timeline_open = not self.wiu_timeline_open
                        self.status_toast = (
                            "WIU/CTC Activity Timeline opened (click any WIU row to inspect bits)"
                            if self.wiu_timeline_open else "WIU/CTC Activity Timeline closed"
                        )
                    elif b_key.startswith("sort_"):
                        target_mode = b_key[5:]
                        if target_mode == "cycle":
                            self.cycle_wiu_sort()
                        else:
                            self.set_wiu_sort(target_mode, toggle_if_same=True)
                    return

            # Click any non-CTC row in WIU Address Table (outside edit mode) -> open WIU Bit Research Panel (Research Mode only)
            if not self.edit_mode and self.wiu_table_row_rects:
                for r_rect, row_meta in self.wiu_table_row_rects:
                    if r_rect.collidepoint(mx, my):
                        self.last_scrolled_panel = "address_table"
                        if not row_meta.get("is_ctc"):
                            if getattr(self, "research_mode", False):
                                self._open_wiu_research_for(str(row_meta.get("wid")), elem_id=None)
                            else:
                                self.status_toast = "Simple Monitoring Mode: click [Mode: Monitor] (or F2) for WIU Bit Research"
                        return

            if self.addr_table_panel_rect.width > 0 and self.addr_table_panel_rect.collidepoint(mx, my):
                self.last_scrolled_panel = "address_table"
            elif self.scroller_panel_rect.width > 0 and self.scroller_panel_rect.collidepoint(mx, my):
                self.last_scrolled_panel = "packet_scroller"

            for b_key, b_rect in self.scroller_btn_rects.items():
                if b_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "packet_scroller"
                    if b_key == "top":
                        self.scroller_scroll_offset = 0
                        self.status_toast = "Packet Scroller: Jumped to top (live)"
                    elif b_key == "pgup":
                        self.scroller_scroll_offset = min(max(0, len(self.scroller_history) - 1), self.scroller_scroll_offset + 10)
                        self.status_toast = f"Packet Scroller: Scrolled back (+{self.scroller_scroll_offset})"
                    elif b_key == "pgdn":
                        self.scroller_scroll_offset = max(0, self.scroller_scroll_offset - 10)
                        self.status_toast = f"Packet Scroller: Scrolled forward (+{self.scroller_scroll_offset})"
                    elif b_key == "copy":
                        self.copy_selected_scroller_packets()
                    return

            # Chat panel buttons & interactive fields
            if not self.edit_mode and self.chat_panel_rect.width > 0:
                for b_key, b_rect in self.chat_btn_rects.items():
                    if b_rect.collidepoint(mx, my):
                        self.last_scrolled_panel = "chat"
                        if b_key == "mute":
                            self.chat_mute_all = not self.chat_mute_all
                            self.status_toast = f"Chat: Mute All {'ENABLED' if self.chat_mute_all else 'DISABLED'}"
                        elif b_key == "pgup":
                            self.page_chat_up()
                        elif b_key == "pgdn":
                            self.page_chat_down()
                        elif b_key == "bottom":
                            self.chat_scroll_offset = 0
                            self.status_toast = "Chat: Jumped to latest messages"
                        elif b_key == "clear":
                            self.clear_viewer_chat_messages()
                        elif b_key == "id_names":
                            self.open_chat_identity_modal()
                        elif b_key == "send":
                            self.send_viewer_chat_message()
                        elif b_key == "input_message":
                            self.chat_active_field = "message"
                        elif b_key == "input_include_regex":
                            self.chat_active_field = "include_regex"
                            self.status_toast = "Chat: Editing Include RegEx filter (Enter/Esc when done)"
                        elif b_key == "input_exclude_regex":
                            self.chat_active_field = "exclude_regex"
                            self.status_toast = "Chat: Editing Exclude RegEx filter (Enter/Esc when done)"
                        elif b_key == "clear_include_regex":
                            self.chat_include_regex = ""
                        elif b_key == "clear_exclude_regex":
                            self.chat_exclude_regex = ""
                        elif b_key in ("fmt_b", "fmt_i", "fmt_u", "fmt_color"):
                            self.insert_chat_markup(b_key[4:])
                        return
                for s_rect, sender_ident in self.chat_sender_rects:
                    if s_rect.collidepoint(mx, my):
                        self.open_chat_identity_modal(prefill_contact_id=sender_ident)
                        return
                if self.chat_panel_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "chat"
                else:
                    if self.chat_active_field is not None:
                        self.chat_active_field = None
                    if self.emp_panel_rect.width > 0 and self.emp_panel_rect.collidepoint(mx, my):
                        self.last_scrolled_panel = "emp_panel"
            elif self.chat_active_field is not None:
                self.chat_active_field = None
            elif self.emp_panel_rect.width > 0 and self.emp_panel_rect.collidepoint(mx, my):
                self.last_scrolled_panel = "emp_panel"

            for b_key, b_rect in getattr(self, "train_board_btn_rects", {}).items():
                if b_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "train_board"
                    page_step = max(1, getattr(self, "train_board_avail_rows", 8))
                    max_scroll = max(0, getattr(self, "train_board_total_items", 0) - page_step)
                    if b_key == "add_train":
                        self._open_observed_train_modal()
                    elif b_key == "recent":
                        self.train_board_sort_col, self.train_board_sort_desc = cycle_train_board_sort(
                            self.train_board_sort_col, self.train_board_sort_desc, "recent"
                        )
                        self.train_board_scroll_offset = 0
                    elif b_key == "top":
                        self.train_board_scroll_offset = 0
                    elif b_key == "pgup":
                        self.train_board_scroll_offset = max(0, self.train_board_scroll_offset - page_step)
                    elif b_key == "pgdn":
                        self.train_board_scroll_offset = min(max_scroll, self.train_board_scroll_offset + page_step)
                    return

            for col_rect, col_key in getattr(self, "train_board_sort_rects", []):
                if col_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "train_board"
                    self.train_board_sort_col, self.train_board_sort_desc = cycle_train_board_sort(
                        self.train_board_sort_col, self.train_board_sort_desc, col_key
                    )
                    self.train_board_scroll_offset = 0
                    return

            for b_key, b_rect in getattr(self, "emp_panel_btn_rects", {}).items():
                if b_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "emp_panel"
                    page_step = max(1, getattr(self, "emp_avail_rows", 8))
                    max_scroll = max(0, getattr(self, "emp_total_items", 0) - page_step)
                    if b_key == "recent":
                        self.emp_sort_col, self.emp_sort_desc = cycle_emp_sort(
                            self.emp_sort_col, self.emp_sort_desc, "recent"
                        )
                        self.emp_scroll_offset = 0
                    elif b_key == "top":
                        self.emp_scroll_offset = 0
                    elif b_key == "pgup":
                        self.emp_scroll_offset = max(0, self.emp_scroll_offset - page_step)
                    elif b_key == "pgdn":
                        self.emp_scroll_offset = min(max_scroll, self.emp_scroll_offset + page_step)
                    return

            for div_rect, div_key, cur_col_w in getattr(self, "emp_panel_col_dividers", []):
                if div_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "emp_panel"
                    self.emp_col_resizing_key = div_key
                    self.emp_col_resize_start_x = mx
                    self.emp_col_resize_start_w = int(cur_col_w)
                    self.status_toast = f"Resizing EMP column '{div_key}' (drag left/right)..."
                    return

            for col_rect, col_key in getattr(self, "emp_panel_sort_rects", []):
                if col_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "emp_panel"
                    self.emp_sort_col, self.emp_sort_desc = cycle_emp_sort(
                        self.emp_sort_col, self.emp_sort_desc, col_key
                    )
                    self.emp_scroll_offset = 0
                    return

            for del_rect, del_ck in getattr(self, "emp_panel_del_rects", []):
                if del_rect.collidepoint(mx, my):
                    self.last_scrolled_panel = "emp_panel"
                    self.delete_emp_conversation(del_ck)
                    return

            if not self.edit_mode and self._select_emp_row_map_at(mx, my):
                return

            for del_rect, tkey in getattr(self, "_train_scroller_del_rects", []):
                if del_rect.collidepoint(mx, my):
                    self.delete_train(tkey)
                    return

            for row_rect, trn in getattr(self, "_train_scroller_row_rects", []):
                if row_rect.collidepoint(mx, my):
                    if trn.get("is_observed"):
                        self.obs_train_selected_id = trn.get("obs_id") or trn.get("train_key")
                        self.wiu_timeline_open = True
                        self.wiu_timeline_mode = "observed"
                        self.status_toast = f"Showing WIU/CTC discoveries for observed train {trn.get('train_name', self.obs_train_selected_id)}"
                    else:
                        self._open_train_assignment(trn)
                    return

            if not self.edit_mode:
                for abs_idx, l_rect in self.scroller_line_rects:
                    if l_rect.collidepoint(mx, my):
                        if (pygame.key.get_mods() & pygame.KMOD_SHIFT) and self.scroller_sel_start is not None:
                            self.scroller_sel_end = abs_idx
                        else:
                            self.scroller_sel_start = abs_idx
                            self.scroller_sel_end = abs_idx
                        self.scroller_selecting = True
                        self.status_toast = "Selected packet line(s) — drag to select range, Ctrl+C or [Copy] to copy"
                        return

            # Check informational panel bottom-right resize handles
            state = self.current_state()
            if state:
                for pid, r_rect in self.panel_resize_rects.items():
                    if r_rect.collidepoint(mx, my):
                        target_panel = self._lookup_any_element(state, pid)
                        if target_panel:
                            sys_key = target_panel.get("elem_type", "packet_scroller")
                            bw, bh = self.get_panel_base_size(sys_key, target_panel)
                            self.resizing_panel_id = pid
                            self.resize_start_mouse = (mx, my)
                            self.resize_start_size = (bw, bh)
                            self.selected_id = pid
                            self.status_toast = f"Resizing panel {pid} (drag bottom-right corner)..."
                            return

        if event.button == 3:
            if not self.edit_mode and self._select_emp_row_map_at(mx, my):
                return
            hit_id = self.pick_element_at_screen(mx, my)
            if hit_id:
                self.selected_id = hit_id
                self.map_selected_id = hit_id
                self.map_selected_gps = None
                self.map_selected_label = ""
                self.map_selected_conv_key = None
                state = self.current_state()
                sel_el = self._lookup_any_element(state, hit_id) if state else None
                if sel_el and sel_el.get("gps"):
                    self.status_toast = f"Showing GPS Map for '{hit_id}' (Esc or click elsewhere to close)"
                else:
                    self.status_toast = f"Element '{hit_id}' has no GPS coordinates yet"
                return
            self.map_selected_id = None
            self.map_selected_gps = None
            self.map_selected_label = ""
            self.map_selected_conv_key = None
            self.emp_history_conv_key = None
            self.emp_history_dragging = False
            self.readonly_inspector_id = None
            self.inspector_active_field = None
            self.is_panning = True
            self.pan_start_mouse = (mx, my)
            self.pan_start_cam = (self.cam_x, self.cam_y)
            return
        if event.button == 2:
            self.is_panning = True
            self.pan_start_mouse = (mx, my)
            self.pan_start_cam = (self.cam_x, self.cam_y)
            return

        if event.button == 1:
            hit_id = self.pick_element_at_screen(mx, my)
            now = time.time()
            if hit_id:
                if hit_id == self.last_click_id and (now - self.last_click_time) < 0.35:
                    self.selected_id = hit_id
                    self.last_click_time = 0.0
                    if self.edit_mode:
                        self._begin_rename(hit_id)
                    else:
                        self._open_inspector_for(hit_id, (mx + 24, my + 12))
                        state = self.current_state()
                        el = self._lookup_any_element(state, hit_id) if state else None
                        if el and el.get("elem_type") == "base":
                            self.status_toast = f"Base Station '{hit_id}': Displaying 6 Transmitted Channels (Esc to close)"
                        else:
                            self.status_toast = f"Opened Details Inspector for '{hit_id}' (Esc or click outside to close)"
                        return
                        self.inspector_pos = (mx + 24, my + 12)
                        self.status_toast = f"Opened Read-Only Inspector for '{hit_id}' (Esc to close)"
                    return
                self.selected_id = hit_id
                self.last_click_id = hit_id
                self.last_click_time = now
                if self.edit_mode:
                    state = self.current_state()
                    target = self._lookup_any_element(state, hit_id)
                    if target:
                        lx, ly = self.get_elem_logical_pos(target)
                        mlx, mly = self.screen_to_logical(mx, my)
                        self.dragging_id = hit_id
                        self.drag_offset_logical = (lx - mlx, ly - mly)
            else:
                self.selected_id = None
                self.map_selected_id = None
                self.map_selected_gps = None
                self.map_selected_label = ""
                self.map_selected_conv_key = None
                self.emp_history_conv_key = None
                self.emp_history_dragging = False
                self.readonly_inspector_id = None
                self.inspector_active_field = None
                self.renaming_active = False
                self.is_panning = True
                self.pan_start_mouse = (mx, my)
                self.pan_start_cam = (self.cam_x, self.cam_y)

    def _handle_mouse_up(self, event: pygame.event.Event):
        if self.show_coverage_map:
            self.coverage_map_view.handle_mouse_up(event)
        if event.button in (1, 2, 3):
            if self.scroller_selecting:
                self.scroller_selecting = False
            if self.inspector_dragging:
                self.inspector_dragging = False
            if self.ctc_panel_dragging:
                self.ctc_panel_dragging = False
            if self.emp_history_dragging:
                self.emp_history_dragging = False
            if self.emp_history_resizing:
                if self.emp_history_size:
                    self.prefs.set_size("SYS_EMP_HISTORY", self.emp_history_size[0], self.emp_history_size[1])
                    self.save_preferences()
                    self.status_toast = f"Saved EMP Link History size to '{self.prefs.filepath}'"
                self.emp_history_resizing = False
            if self.wiu_panel_dragging:
                self.wiu_panel_dragging = False
            if self.wiu_timeline_dragging:
                self.wiu_timeline_dragging = False
            if self.wiu_timeline_resizing:
                self.wiu_timeline_resizing = False
            if self.wiu_timeline_scrollbar_dragging:
                self.wiu_timeline_scrollbar_dragging = False
            if self.obs_train_modal_dragging:
                self.obs_train_modal_dragging = False
            if self.obs_sig_modal_dragging:
                self.obs_sig_modal_dragging = False
            if self.resizing_panel_id:
                self.save_preferences()
                self.status_toast = f"Saved panel size for {self.resizing_panel_id} in '{self.prefs.filepath}'"
                self.resizing_panel_id = None
            if getattr(self, "emp_col_resizing_key", None):
                self.prefs.set_emp_col_widths(self.emp_col_resize_elem_id, self.emp_col_widths)
                self.save_preferences()
                self.status_toast = f"Saved EMP column widths to '{self.prefs.filepath}'"
                self.emp_col_resizing_key = None
            if self.dragging_id:
                self.save_preferences()
                self.status_toast = f"Updated position for {self.dragging_id} in '{self.prefs.filepath}'"
            self.dragging_id = None
            self.is_panning = False

    def _handle_mouse_motion(self, event: pygame.event.Event):
        mx, my = event.pos
        if self.scroller_selecting:
            for abs_idx, l_rect in self.scroller_line_rects:
                if l_rect.collidepoint(mx, my):
                    self.scroller_sel_end = abs_idx
                    break
            return
        if self.ctc_panel_dragging and self.ctc_panel_elem_id:
            self.ctc_panel_pos = (mx + self.ctc_panel_drag_offset[0], my + self.ctc_panel_drag_offset[1])
            return
        if self.emp_history_resizing and self.emp_history_conv_key:
            dx = mx - self.emp_history_resize_start_mouse[0]
            dy = my - self.emp_history_resize_start_mouse[1]
            new_w = max(420, min(max(420, self.width - 16), int(round(self.emp_history_resize_start_size[0] + dx))))
            new_h = max(160, min(max(160, self.height - 80), int(round(self.emp_history_resize_start_size[1] + dy))))
            self.emp_history_size = (new_w, new_h)
            return
        if self.emp_history_dragging and self.emp_history_conv_key:
            self.emp_history_pos = (mx + self.emp_history_drag_offset[0], my + self.emp_history_drag_offset[1])
            return
        if self.wiu_panel_dragging and self.wiu_panel_wiu_id:
            self.wiu_panel_pos = (mx + self.wiu_panel_drag_offset[0], my + self.wiu_panel_drag_offset[1])
            return
        if self.obs_train_modal_dragging and self.obs_train_modal_active:
            self.obs_train_modal_pos = (mx + self.obs_train_modal_drag_offset[0], my + self.obs_train_modal_drag_offset[1])
            return
        if self.obs_sig_modal_dragging and self.obs_sig_modal_active:
            self.obs_sig_modal_pos = (mx + self.obs_sig_modal_drag_offset[0], my + self.obs_sig_modal_drag_offset[1])
            return
        if self.wiu_timeline_resizing and self.wiu_timeline_open:
            dx = mx - self.wiu_timeline_resize_start_mouse[0]
            dy = my - self.wiu_timeline_resize_start_mouse[1]
            new_w = max(460, int(round(self.wiu_timeline_resize_start_size[0] + dx)))
            new_h = max(160, int(round(self.wiu_timeline_resize_start_size[1] + dy)))
            self.wiu_timeline_size = (new_w, new_h)
            return
        if self.wiu_timeline_scrollbar_dragging and self.wiu_timeline_open:
            tr = self.wiu_timeline_scrollbar_track_rect
            th = max(1, self.wiu_timeline_scrollbar_thumb_rect.height)
            usable = max(1, tr.height - th)
            frac = max(0.0, min(1.0, (my - self.wiu_timeline_scrollbar_drag_offset - tr.y) / float(usable)))
            self.wiu_timeline_scroll_y = int(round(frac * self.wiu_timeline_max_scroll_y))
            return
        if self.wiu_timeline_dragging and self.wiu_timeline_open:
            new_px = mx + self.wiu_timeline_drag_offset[0]
            new_py = my + self.wiu_timeline_drag_offset[1]
            self.wiu_timeline_pos = (int(round(new_px)), int(round(new_py)))
            z = max(1e-4, float(self.zoom))
            self.wiu_timeline_world_pos = ((new_px - self.cam_x) / z, (new_py - self.cam_y) / z)
            return
        if self.inspector_dragging and self.readonly_inspector_id:
            self.inspector_pos = (mx + self.inspector_drag_offset[0], my + self.inspector_drag_offset[1])
            return
        if getattr(self, "emp_col_resizing_key", None):
            k = self.emp_col_resizing_key
            dx = mx - self.emp_col_resize_start_x
            min_w = 70 if k == "msg" else 85
            max_w = max(min_w, getattr(self, "emp_col_resize_max_w", 600))
            new_cw = max(min_w, min(max_w, int(self.emp_col_resize_start_w + dx)))
            self.emp_col_widths[k] = new_cw
            self.prefs.set_emp_col_widths(self.emp_col_resize_elem_id, self.emp_col_widths)
            return
        if self.resizing_panel_id:
            dx = (mx - self.resize_start_mouse[0]) / max(0.25, self.zoom)
            dy = (my - self.resize_start_mouse[1]) / max(0.25, self.zoom)
            new_w = max(260, int(round(self.resize_start_size[0] + dx)))
            new_h = max(90, int(round(self.resize_start_size[1] + dy)))
            self.prefs.set_size(self.resizing_panel_id, new_w, new_h)
            return
        if self.dragging_id and self.edit_mode:
            mlx, mly = self.screen_to_logical(mx, my)
            new_x = round((mlx + self.drag_offset_logical[0]) * 2.0) / 2.0
            new_y = round((mly + self.drag_offset_logical[1]) * 2.0) / 2.0
            self.prefs.set_position(self.dragging_id, new_x, new_y)
        elif self.is_panning:
            dx = mx - self.pan_start_mouse[0]
            dy = my - self.pan_start_mouse[1]
            self.cam_x = self.pan_start_cam[0] + dx
            self.cam_y = self.pan_start_cam[1] + dy

    @staticmethod
    def _lookup_any_element(state: Optional[dict], elem_id: str) -> Optional[dict]:
        if not state: return None
        if elem_id in state.get("elements", {}): return state["elements"][elem_id]
        for sys_key in ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel"):
            panel = state.get(sys_key)
            if panel and panel.get("id") == elem_id:
                return panel
        return None

    def _track_color(self, el: dict, flash_on: bool, ref_now: float) -> Tuple[int, int, int]:
        if el.get("collision_warning"):
            return COLOR_TRACK_RED if flash_on else COLOR_TRACK_FLASH_DARK_RED

        is_stale, age, eff_age, fade_ratio = self.get_element_fade_metrics(el, ref_now)
        last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)

        if el.get("occupied") or el.get("hw_occupied") or el.get("inferred_occupied"):
            active_col = COLOR_TRACK_RED
            dark_col = (120, 28, 28)
            if el.get("is_dimmed"):
                return dark_col
            if last_ts <= 0.0 or eff_age < 3.5:
                return active_col
            if is_stale or fade_ratio >= 1.0:
                return dark_col
            return (
                int(round(active_col[0] * (1.0 - fade_ratio) + dark_col[0] * fade_ratio)),
                int(round(active_col[1] * (1.0 - fade_ratio) + dark_col[1] * fade_ratio)),
                int(round(active_col[2] * (1.0 - fade_ratio) + dark_col[2] * fade_ratio)),
            )

        if el.get("green_path") and not el.get("out_of_service"):
            active_col = COLOR_TRACK_GREEN
            dark_col = (18, 110, 48)
            if last_ts <= 0.0 or eff_age < 3.5:
                return active_col
            if is_stale or fade_ratio >= 1.0:
                return dark_col
            return (
                int(round(active_col[0] * (1.0 - fade_ratio) + dark_col[0] * fade_ratio)),
                int(round(active_col[1] * (1.0 - fade_ratio) + dark_col[1] * fade_ratio)),
                int(round(active_col[2] * (1.0 - fade_ratio) + dark_col[2] * fade_ratio)),
            )

        if last_ts <= 0.0 or is_stale or fade_ratio >= 1.0:
            return COLOR_TRACK_STALE_GRAY
        if eff_age < 3.5:
            return COLOR_TRACK_WHITE
        active_col = COLOR_TRACK_WHITE
        dark_col = COLOR_TRACK_STALE_GRAY
        return (
            int(round(active_col[0] * (1.0 - fade_ratio) + dark_col[0] * fade_ratio)),
            int(round(active_col[1] * (1.0 - fade_ratio) + dark_col[1] * fade_ratio)),
            int(round(active_col[2] * (1.0 - fade_ratio) + dark_col[2] * fade_ratio)),
        )

    # -----------------------------------------------------------------
    # Multi-Head Signal Grouping, Orientation & Directional Chevrons
    # -----------------------------------------------------------------
    def _get_track_endpoints_logical(self, el: dict) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        cx, cy = self.get_elem_logical_pos(el)
        length_mi = float(el.get("length_miles", 0.5) or 0.5)
        orient = el.get("orientation", "E-W")
        half_span = max(0.4, (length_mi * 4.0) / 2.0)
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
    def _compute_45deg_polyline(p1: Tuple[float, float], p2: Tuple[float, float]) -> List[Tuple[float, float]]:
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

    def _draw_octilinear_link(
        self,
        p1_log: Tuple[float, float],
        p2_log: Tuple[float, float],
        col1: Tuple[int, int, int],
        col2: Tuple[int, int, int],
        line_w: int,
        green_dir: Optional[str] = None,
    ):
        s_start = self.logical_to_screen(p1_log[0], p1_log[1])
        s_end = self.logical_to_screen(p2_log[0], p2_log[1])
        if not self._is_seg_visible(s_start, s_end, margin=100):
            return
        poly_log = self._compute_45deg_polyline(p1_log, p2_log)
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

        if green_dir:
            for i in range(len(scr_pts) - 1):
                self._draw_link_green_arrows(scr_pts[i], scr_pts[i + 1], green_dir)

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

    def _draw_oos_center_badge(self, sx: int, sy: int, is_occupied: bool, color: Optional[Tuple[int, int, int]] = None):
        """Draws centered 'OOS' letters at the midpoint of an Out-of-Service track segment."""
        oos_font = self._get_element_label_font(bold=True)
        txt_col = color if color is not None else (COLOR_TRACK_RED if is_occupied else COLOR_TRACK_WHITE)
        oos_surf = self._render_cached_text(oos_font, "OOS", txt_col)
        ow, oh = oos_surf.get_width(), oos_surf.get_height()
        bg_rect = pygame.Rect(sx - ow // 2 - 3, sy - oh // 2 - 1, ow + 6, oh + 2)
        pygame.draw.rect(self.screen, COLOR_BG, bg_rect, border_radius=2)
        self.screen.blit(oos_surf, (sx - ow // 2, sy - oh // 2))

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

    def draw_layout_state(self, state: dict, flash_on: bool, ref_now: Optional[float] = None):
        if ref_now is None:
            ref_now = self.get_reference_now(state)
        elements = state.get("elements", {})
        drawn_pairs = set()
        line_w = max(2 if self.zoom < 0.45 else 3, int(5 * self.zoom))

        track_endpoints: Dict[str, Tuple[Tuple[float, float], Tuple[float, float]]] = {}
        track_screen_pts: Dict[str, Tuple[Tuple[int, int], Tuple[int, int]]] = {}
        visible_track_screen_pts: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
        track_colors: Dict[str, Tuple[int, int, int]] = {}
        spatial_grid: Dict[Tuple[int, int], List[Tuple[str, Tuple[float, float]]]] = {}

        for eid, el in elements.items():
            et = el.get("elem_type")
            if et == "track":
                p0, p1 = self._get_track_endpoints_logical(el)
                track_endpoints[eid] = (p0, p1)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                track_screen_pts[eid] = (s0, s1)
                track_colors[eid] = self._track_color(el, flash_on, ref_now)
                if self._is_point_visible(s0[0], s0[1], 80, 80):
                    c0 = (int(math.floor(p0[0] / 2.0)), int(math.floor(p0[1] / 2.0)))
                    spatial_grid.setdefault(c0, []).append((eid, p0))
                if self._is_point_visible(s1[0], s1[1], 80, 80):
                    c1 = (int(math.floor(p1[0] / 2.0)), int(math.floor(p1[1] / 2.0)))
                    spatial_grid.setdefault(c1, []).append((eid, p1))
            elif et == "turnout":
                track_colors[eid] = self._track_color(el, flash_on, ref_now)

        self._frame_track_colors = track_colors
        self._frame_track_screen_pts = track_screen_pts

        # 1. Draw Track Bars & Topological Links
        for eid, el in elements.items():
            etype = el.get("elem_type")
            if etype not in ("track", "turnout"):
                continue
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
                        if el.get("green_path") and el.get("green_path_dir"):
                            self._draw_track_bar_arrows(s0, s1, el["green_path_dir"])

                if not is_vis:
                    continue

                nbr_ids = []
                if isinstance(el.get("neighbors"), dict):
                    nbr_ids = [nid for d_list in el.get("neighbors", {}).values() for nid in d_list]
                for nid in nbr_ids:
                    pair_key = (eid, nid) if eid < nid else (nid, eid)
                    if pair_key in drawn_pairs or nid not in elements:
                        continue
                    nbr = elements[nid]
                    if nbr.get("elem_type") == "turnout":
                        continue
                    drawn_pairs.add(pair_key)
                    col2 = track_colors.get(nid) or self._track_color(nbr, flash_on, ref_now)
                    if nid in track_endpoints:
                        np0, np1 = track_endpoints[nid]
                        best_pair = min(
                            ((a, b) for a in (p0, p1) for b in (np0, np1)),
                            key=lambda ab: math.hypot(ab[0][0] - ab[1][0], ab[0][1] - ab[1][1]),
                        )
                        g_dir = (el.get("green_path_dir") or nbr.get("green_path_dir")) if (el.get("green_path") and nbr.get("green_path")) else None
                        self._draw_octilinear_link(best_pair[0], best_pair[1], col1, col2, line_w, green_dir=g_dir)

            elif etype == "turnout":
                t_log = self.get_elem_logical_pos(el)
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
                    target_pt = self.get_elem_logical_pos(inbr)
                    if inactive_id in track_endpoints:
                        ip0, ip1 = track_endpoints[inactive_id]
                        target_pt = min((ip0, ip1), key=lambda p: math.hypot(p[0] - t_log[0], p[1] - t_log[1]))
                    self._draw_octilinear_link(t_log, target_pt, COLOR_TURNOUT_TIE, COLOR_TURNOUT_TIE, max(1, line_w - 2))

                for leg_id in (common_id, active_id):
                    if leg_id and leg_id in elements:
                        lnbr = elements[leg_id]
                        leg_col = track_colors.get(leg_id) or self._track_color(lnbr, flash_on, ref_now)
                        target_pt = self.get_elem_logical_pos(lnbr)
                        if leg_id in track_endpoints:
                            lp0, lp1 = track_endpoints[leg_id]
                            target_pt = min((lp0, lp1), key=lambda p: math.hypot(p[0] - t_log[0], p[1] - t_log[1]))
                        g_dir = (el.get("green_path_dir") or lnbr.get("green_path_dir")) if (el.get("green_path") and lnbr.get("green_path")) else None
                        self._draw_octilinear_link(t_log, target_pt, col1, leg_col, line_w, green_dir=g_dir)

        # 1a. Dim track section separators (visible tracks only)
        self._draw_section_separators(visible_track_screen_pts)

        # 1b. Draw TrackJump Line-Break Links to Connected Track/Turnout
        for eid, el in elements.items():
            if el.get("elem_type") == "track_jump":
                conn_id = el.get("connected_element", "")
                if conn_id and conn_id in elements:
                    j_log = self.get_elem_logical_pos(el)
                    cnbr = elements[conn_id]
                    c_col = track_colors.get(conn_id) or self._track_color(cnbr, flash_on, ref_now)
                    target_pt = self.get_elem_logical_pos(cnbr)
                    if conn_id in track_endpoints:
                        cp0, cp1 = track_endpoints[conn_id]
                        target_pt = min((cp0, cp1), key=lambda p: math.hypot(p[0] - j_log[0], p[1] - j_log[1]))
                    g_dir = cnbr.get("green_path_dir") if cnbr.get("green_path") else None
                    self._draw_octilinear_link(j_log, target_pt, c_col, c_col, line_w, green_dir=g_dir)

        # 2. Gapless 1-Cell Welding (O(N) via 2.0-unit spatial grid buckets)
        NEIGHBOR_OFFSETS = ((0, 0), (1, 0), (0, 1), (1, 1), (-1, 1))
        for (gx, gy), bucket_a in spatial_grid.items():
            for ox, oy in NEIGHBOR_OFFSETS:
                bucket_b = spatial_grid.get((gx + ox, gy + oy))
                if not bucket_b:
                    continue
                same_cell = (ox == 0 and oy == 0)
                n_a = len(bucket_a)
                for i in range(n_a):
                    tid_a, pa = bucket_a[i]
                    col_a = track_colors[tid_a]
                    start_j = (i + 1) if same_cell else 0
                    for j in range(start_j, len(bucket_b)):
                        tid_b, pb = bucket_b[j]
                        if tid_a == tid_b:
                            continue
                        pair_key = (tid_a, tid_b) if tid_a < tid_b else (tid_b, tid_a)
                        if pair_key in drawn_pairs:
                            continue
                        dx = pa[0] - pb[0]
                        dy = pa[1] - pb[1]
                        if dx * dx + dy * dy <= 2.25:  # <= 1.5 units
                            drawn_pairs.add(pair_key)
                            col_b = track_colors[tid_b]
                            g_dir = (elements[tid_a].get("green_path_dir") or elements[tid_b].get("green_path_dir")) if (elements[tid_a].get("green_path") and elements[tid_b].get("green_path")) else None
                            self._draw_octilinear_link(pa, pb, col_a, col_b, line_w, green_dir=g_dir)

    def _get_obs_signal_halo_surface(self, r: int, rgb: Tuple[int, int, int], dim: bool = False) -> pygame.Surface:
        cache = getattr(self, "_obs_sig_halo_cache", None)
        if cache is None:
            cache = {}
            self._obs_sig_halo_cache = cache
        key = (r, rgb, bool(dim))
        surf = cache.get(key)
        if surf is None:
            if len(cache) >= 128:
                cache.clear()
            outer_r = r + 11
            sz = outer_r * 2 + 2
            c = outer_r + 1
            surf = pygame.Surface((sz, sz), pygame.SRCALPHA)
            if dim:
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 32), (c, c), r + 9)
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 95), (c, c), r + 6, 1)
            else:
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 52), (c, c), r + 10)
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 105), (c, c), r + 7)
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 245), (c, c), r + 6, 2)
                pygame.draw.circle(surf, (rgb[0], rgb[1], rgb[2], 170), (c, c), r + 9, 1)
            cache[key] = surf
        return surf

    def _collect_observed_signal_halos(self, state: Optional[dict]) -> Dict[str, Tuple[str, str]]:
        """Maps signal_id -> (canonical_aspect_tok, short_lbl) for all user-observed signals (standalone + train)."""
        out: Dict[str, Tuple[float, str, str]] = {}
        if not isinstance(state, dict):
            return {}
        wres = state.get("wiu_research")
        if not isinstance(wres, dict):
            return {}

        def _ingest_sig_rec(rec: dict):
            if not isinstance(rec, dict):
                return
            sid = str(rec.get("signal_id") or "").strip()
            if not sid:
                return
            tok = str(rec.get("current_aspect") or "").strip().lower()
            if not tok:
                heads_d = rec.get("current_heads") or {}
                pos = str(rec.get("position") or "top").strip().lower()
                pk = "mid" if pos in ("middle", "mid") else ("bot" if pos in ("bottom", "bot") else "top")
                tok = str(heads_d.get(pk) or heads_d.get("top") or "").strip().lower()
            if not tok:
                return
            lts = float(rec.get("last_ts") or rec.get("first_ts") or 0.0)
            short_lbl = str(rec.get("current_short") or tok.upper())
            prev = out.get(sid)
            if prev is None or lts >= prev[0]:
                out[sid] = (lts, tok, short_lbl)

        for rec in (wres.get("observed_signals") or ()):
            _ingest_sig_rec(rec)
        for ot in (wres.get("observed_trains") or ()):
            if isinstance(ot, dict):
                for rec in (ot.get("observed_signals") or ()):
                    _ingest_sig_rec(rec)
        return {sid: (tok, sh) for sid, (_, tok, sh) in out.items()}

    def _draw_all_signals(self, elements: Dict[str, dict], flash_on: bool, ref_now: float, state: Optional[dict] = None):
        self._drawn_obs_signal_halos = {}
        obs_sig_map = (
            self._collect_observed_signal_halos(state if state is not None else self.current_state())
            if getattr(self, "research_mode", False) else {}
        )
        obs_halo_palette = {
            "gr": (40, 245, 95), "fgr": (40, 245, 95),
            "yl": (255, 215, 30), "fyl": (255, 215, 30),
            "rd": (255, 55, 55), "frd": (255, 55, 55),
            "ln": (205, 235, 255), "fln": (205, 235, 255),
            "bk": (135, 148, 170),
        }
        groups: Dict[Tuple[Any, Any, str, str], List[dict]] = {}
        for el in elements.values():
            if el.get("elem_type") != "signal":
                continue
            key = (el.get("wiu_id"), el.get("sig_bit_offset"), el.get("direction", "E"), el.get("protects_element", el["id"]))
            groups.setdefault(key, []).append(el)

        pos_rank = {"top": 0, "middle": 1, "bottom": 2}
        zoomed_out = self.zoom < 0.55
        r = max(4 if zoomed_out else 6, int(7.5 * self.zoom))
        spacing = r * 2 + 4
        show_sig_labels = self.show_labels and (self.zoom >= 0.42)
        screen = self.screen
        draw_circle = pygame.draw.circle
        draw_line = pygame.draw.line
        draw_lines = pygame.draw.lines
        black_rgb = LAMP_COLORS["BLACK"]
        ext = r + 3
        dir_px_map = _get_signal_dir_pixel_offsets(ext) if zoomed_out else None
        chev_map = None if zoomed_out else _get_signal_chevron_offsets(max(3, r - 2))
        default_dir_px = (ext, 0)
        default_chev = None if zoomed_out else chev_map["E"]

        for (_, _, direction, protects_id), heads in groups.items():
            heads.sort(key=lambda h: pos_rank.get(str(h.get("position", "top")).lower(), 0))
            anchor_head = heads[0]
            alx, aly = self.get_elem_logical_pos(anchor_head)
            asx, asy = self.logical_to_screen(alx, aly)
            if not self._is_point_visible(asx, asy, margin_x=120, margin_y=120):
                continue

            prot_el = elements.get(protects_id)
            if prot_el:
                plx, ply = self.get_elem_logical_pos(prot_el)
                psx, psy = self.logical_to_screen(plx, ply)
            else:
                psx, psy = asx, asy + 20

            is_ns = direction in ("N", "S", "n", "s")
            if is_ns:
                step_dx = -spacing if psx >= asx else spacing
                step_dy = 0
            else:
                step_dx = 0
                step_dy = -spacing if psy >= asy else spacing

            is_stale, _ = self.get_element_inactivity(anchor_head, ref_now)
            mast_col = COLOR_TRACK_STALE_GRAY if is_stale else COLOR_SIGNAL_MAST
            if len(heads) > 1 and not zoomed_out:
                end_x = asx + step_dx * (len(heads) - 1)
                end_y = asy + step_dy * (len(heads) - 1)
                draw_line(screen, mast_col, (asx, asy), (end_x, end_y), 3)

            if zoomed_out:
                dir_dx, dir_dy = dir_px_map.get(direction, default_dir_px)
            else:
                c0x, c0y, c1x, c1y, c2x, c2y = chev_map.get(direction, default_chev)

            head_screen_pts: List[Tuple[int, int]] = []
            for idx, h_el in enumerate(heads):
                if h_el["id"] in self.prefs.overrides and "x" in self.prefs.overrides[h_el["id"]]:
                    hlx, hly = self.get_elem_logical_pos(h_el)
                    hx, hy = self.logical_to_screen(hlx, hly)
                else:
                    hx = asx + idx * step_dx
                    hy = asy + idx * step_dy
                head_screen_pts.append((hx, hy))

                obs_info = obs_sig_map.get(h_el["id"]) if obs_sig_map else None
                if obs_info is not None:
                    obs_tok, obs_short = obs_info
                    halo_rgb = obs_halo_palette.get(obs_tok)
                    if halo_rgb is not None:
                        is_obs_flashing = obs_tok.startswith("f") and len(obs_tok) >= 3
                        halo_dim = bool(is_obs_flashing and not flash_on)
                        halo_surf = self._get_obs_signal_halo_surface(r, halo_rgb, dim=halo_dim)
                        hr = halo_surf.get_width() // 2
                        screen.blit(halo_surf, (hx - hr, hy - hr))
                        self._drawn_obs_signal_halos[h_el["id"]] = {
                            "pos": (hx, hy),
                            "aspect": obs_tok,
                            "short": obs_short,
                            "rgb": halo_rgb,
                            "flashing": is_obs_flashing,
                            "dim": halo_dim,
                        }

                if h_el["id"] == self.selected_id:
                    pygame.draw.circle(self.screen, COLOR_SELECT_RING, (hx, hy), r + 6, 2)

                h_stale, age = self.get_element_inactivity(h_el, ref_now)

                curr_color = h_el.get("base_color")
                if curr_color and curr_color not in ("GRAY", "DARK", "BLACK"):
                    self.last_seen_signal_colors[h_el["id"]] = curr_color

                last_col_name = (
                    h_el.get("last_reported_color")
                    or self.last_seen_signal_colors.get(h_el["id"])
                    or curr_color
                    or "GRAY"
                )
                if last_col_name in ("GRAY", "DARK", "BLACK") and h_el["id"] in self.last_seen_signal_colors:
                    last_col_name = self.last_seen_signal_colors[h_el["id"]]

                active_rgb = LAMP_COLORS.get(last_col_name, LAMP_COLORS["GRAY"])
                dark_rgb = DARK_LAMP_COLORS.get(
                    last_col_name,
                    (max(10, int(active_rgb[0] * 0.42)), max(10, int(active_rgb[1] * 0.42)), max(10, int(active_rgb[2] * 0.42)))
                )

                h_stale, age, h_eff_age, fade_ratio = self.get_element_fade_metrics(h_el, ref_now)
                if float(h_el.get("last_packet_ts", 0.0) or 0.0) <= 0.0:
                    lamp_rgb = DARK_LAMP_COLORS.get(last_col_name, DARK_LAMP_COLORS["GRAY"])
                elif h_eff_age < 3.5:
                    lamp_rgb = active_rgb
                    if h_el.get("flashing", False) and not flash_on:
                        lamp_rgb = LAMP_COLORS["BLACK"]
                elif h_stale or fade_ratio >= 1.0:
                    lamp_rgb = dark_rgb
                else:
                    r_c = int(round(active_rgb[0] * (1.0 - fade_ratio) + dark_rgb[0] * fade_ratio))
                    g_c = int(round(active_rgb[1] * (1.0 - fade_ratio) + dark_rgb[1] * fade_ratio))
                    b_c = int(round(active_rgb[2] * (1.0 - fade_ratio) + dark_rgb[2] * fade_ratio))
                    lamp_rgb = (r_c, g_c, b_c)
                    if h_el.get("flashing", False) and not flash_on and fade_ratio < 0.65:
                        lamp_rgb = LAMP_COLORS["BLACK"]

                if zoomed_out:
                    draw_circle(screen, lamp_rgb, (hx, hy), r)
                    draw_line(
                        screen,
                        mast_col if lamp_rgb == black_rgb else lamp_rgb,
                        (hx, hy),
                        (hx + dir_dx, hy + dir_dy),
                        2,
                    )
                else:
                    draw_circle(screen, (18, 22, 28), (hx, hy), r + 2)
                    draw_circle(screen, lamp_rgb, (hx, hy), r)
                    draw_circle(screen, mast_col, (hx, hy), r + 2, 1)
                    draw_lines(
                        screen,
                        (15, 18, 22),
                        False,
                        ((hx + c0x, hy + c0y), (hx + c1x, hy + c1y), (hx + c2x, hy + c2y)),
                        2,
                    )

            if (show_sig_labels or anchor_head.get("ctc_active") or (anchor_head["id"] == self.selected_id and self.show_labels)) and head_screen_pts:
                disp_tag, sig_fn_delta = self.get_minimal_elem_display_label(anchor_head)
                lbl_surf = self.render_aged_label(disp_tag, anchor_head, ref_now, active_rgb=(215, 230, 250), font_delta=sig_fn_delta)
                lpos = str(anchor_head.get("label_pos", "top")).lower()

                min_hx = min(pt[0] for pt in head_screen_pts)
                max_hx = max(pt[0] for pt in head_screen_pts)
                min_hy = min(pt[1] for pt in head_screen_pts)
                max_hy = max(pt[1] for pt in head_screen_pts)
                mid_hx = (min_hx + max_hx) // 2
                mid_hy = (min_hy + max_hy) // 2
                lw, lh = lbl_surf.get_width(), lbl_surf.get_height()
                pad = r + 8

                if lpos == "bottom":
                    lbl_x, lbl_y = mid_hx - lw // 2, max_hy + pad
                elif lpos == "left":
                    lbl_x, lbl_y = min_hx - pad - lw, mid_hy - lh // 2
                elif lpos == "right":
                    lbl_x, lbl_y = max_hx + pad, mid_hy - lh // 2
                else:
                    lbl_x, lbl_y = mid_hx - lw // 2, min_hy - pad - lh
                self.screen.blit(lbl_surf, (lbl_x, lbl_y))
                if anchor_head.get("ctc_active"):
                    pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, lw + 6, lh + 4), 1, border_radius=2)

    def _draw_signal_direction_arrow(self, cx: int, cy: int, sz: int, direction: str):
        arrow_col = (15, 18, 22)
        d = direction.upper()
        if d in ("E", "NE", "SE"):
            pts = [(cx - sz // 2, cy - sz), (cx + sz, cy), (cx - sz // 2, cy + sz)]
        elif d in ("W", "NW", "SW"):
            pts = [(cx + sz // 2, cy - sz), (cx - sz, cy), (cx + sz // 2, cy + sz)]
        elif d == "N":
            pts = [(cx - sz, cy + sz // 2), (cx, cy - sz), (cx + sz, cy + sz // 2)]
        else:
            pts = [(cx - sz, cy - sz // 2), (cx, cy + sz), (cx + sz, cy - sz // 2)]
        pygame.draw.lines(self.screen, arrow_col, False, pts, 2)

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

    def draw_nodes_and_overlays(self, elements: Dict[str, dict], flash_on: bool, ref_now: float):
        curr_state = self.current_state()
        ts_data = curr_state.get("train_scroller", {}) if isinstance(curr_state, dict) else {}
        self._draw_all_signals(elements, flash_on, ref_now, state=curr_state)
        frame_colors = getattr(self, "_frame_track_colors", {})
        show_elem_labels = self.show_labels and (self.zoom >= 0.42)

        for eid, el in elements.items():
            etype = el["elem_type"]
            if etype == "signal":
                continue

            lx, ly = self.get_elem_logical_pos(el)
            sx, sy = self.logical_to_screen(lx, ly)
            is_sel = (eid == self.selected_id)

            if etype not in ("ptc_datetime", "date_time", "datetime", "packet_scroller", "address_table", "train_scroller", "chat", "emp_panel"):
                if etype == "label":
                    if not is_sel and not self._is_point_visible(sx, sy, margin_x=240, margin_y=60):
                        continue
                else:
                    if not is_sel and not self._is_point_visible(sx, sy, margin_x=120, margin_y=80):
                        continue

            disp_tag, lbl_fn_delta = self.get_minimal_elem_display_label(el)
            is_stale, age = self.get_element_inactivity(el, ref_now)
            lpos = el.get("label_pos", "top")

            if is_sel:
                pygame.draw.circle(self.screen, COLOR_SELECT_RING, (sx, sy), int(15 * self.zoom) + 4, 2)
            elif self.edit_mode:
                pygame.draw.circle(self.screen, COLOR_GRID_MAJOR, (sx, sy), int(10 * self.zoom) + 2, 1)

            if el.get("collision_warning") and flash_on:
                rad1 = int(16 * self.zoom) + 4
                rad2 = int(23 * self.zoom) + 6
                pygame.draw.circle(self.screen, COLOR_TRACK_RED, (sx, sy), rad1, 3)
                pygame.draw.circle(self.screen, (255, 190, 40), (sx, sy), rad2, 2)

            if etype == "track":
                col = frame_colors.get(eid) or self._track_color(el, flash_on, ref_now)
                if el.get("out_of_service"):
                    oos_occ = bool(el.get("occupied") or el.get("hw_occupied") or el.get("inferred_occupied") or el.get("collision_warning"))
                    self._draw_oos_center_badge(sx, sy, oos_occ, color=col)
                elif self.zoom >= 0.55 or is_sel:
                    r = max(4, int(5 * self.zoom))
                    pygame.draw.circle(self.screen, col, (sx, sy), r)
                    pygame.draw.circle(self.screen, COLOR_BG, (sx, sy), max(2, r - 2))

                if show_elem_labels or el.get("ctc_active") or (is_sel and self.show_labels):
                    id_surf = self.render_aged_label(disp_tag, el, ref_now, active_rgb=(235, 245, 255), font_delta=lbl_fn_delta)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, id_surf.get_width(), id_surf.get_height(), lpos, int(15 * self.zoom))
                    self.screen.blit(id_surf, (lbl_x, lbl_y))
                    if el.get("ctc_active"):
                        pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, id_surf.get_width() + 6, id_surf.get_height() + 4), 1, border_radius=2)

                if el.get("occupied"):
                    is_inferred = el.get("inferred_occupied") and not el.get("hw_occupied")
                    if not (is_inferred and not self.show_inferred_trains):
                        tname = el.get("train_name") or "TRN"
                        spd = el.get("estimated_speed_mph")
                        tdir = el.get("train_direction") or ""
                        is_dimmed = el.get("is_dimmed", False)

                        is_rx = False
                        trn_st = "INFERRED" if is_inferred else "CONFIRMED"
                        matched_trn = None
                        if ts_data and "trains" in ts_data:
                            for trn in ts_data["trains"]:
                                occ_els = trn.get("occupied_elements") or []
                                if (
                                    trn.get("current_element_id") == eid
                                    or trn.get("last_element_id") == eid
                                    or eid in occ_els
                                    or trn.get("train_name") == tname
                                    or trn.get("assigned_name") == tname
                                ):
                                    matched_trn = trn
                                    is_dimmed = is_dimmed or trn.get("is_dimmed", False)
                                    is_rx = trn.get("is_receiving_packets", False)
                                    trn_st = trn.get("status", trn_st).upper()
                                    if trn.get("assigned_name"):
                                        tname = trn["assigned_name"]
                                    if spd is None and trn.get("speed_mph") is not None:
                                        spd = trn.get("speed_mph")
                                    break

                        # For a multi-track continuous train, draw ONE clean badge on its lead element
                        # instead of repeating identical badges on every trailing occupied block.
                        occ_span = list(matched_trn.get("occupied_elements") or []) if matched_trn else []
                        lead_id = matched_trn.get("current_element_id") if matched_trn else None
                        if len(occ_span) > 1 and lead_id and lead_id != eid and lead_id in elements:
                            continue

                        rx_dot = "● " if is_rx else ""
                        dim_tag = " (DIMMED)" if is_dimmed else ""
                        span_tag = f" ({len(occ_span)}blk)" if len(occ_span) > 1 else ""
                        spd_txt = f"{spd:.1f}MPH" if spd is not None else ("Unk." if is_inferred else "")
                        badge_txt = f"{rx_dot}{tname} [{trn_st[:4]}] {tdir} {spd_txt}{span_tag}{dim_tag}".strip()

                        b_col = (175, 185, 195) if is_dimmed else (240, 248, 255)
                        b_surf = self._render_cached_text(self.font_sm_bold, badge_txt, b_col)
                        pad_w, pad_h = b_surf.get_width() + 12, b_surf.get_height() + 6
                        badge_box = pygame.Surface((pad_w, pad_h), pygame.SRCALPHA)

                        bg_rgba = (35, 45, 60, 130) if is_dimmed else (25, 95, 215, 175)
                        border_rgba = (95, 105, 120, 160) if is_dimmed else (90, 175, 255, 215)
                        pygame.draw.rect(badge_box, bg_rgba, (0, 0, pad_w, pad_h), border_radius=5)
                        pygame.draw.rect(badge_box, border_rgba, (0, 0, pad_w, pad_h), 1, border_radius=5)
                        badge_box.blit(b_surf, (6, 3))

                        badge_pos = "bottom" if lpos == "top" else ("top" if lpos == "bottom" else ("right" if lpos == "left" else "left"))
                        bx, by = self._get_label_rect(sx, sy, pad_w, pad_h, badge_pos, int(12 * self.zoom))
                        self.screen.blit(badge_box, (bx, by))

            elif etype == "turnout":
                col = frame_colors.get(eid) or self._track_color(el, flash_on, ref_now)
                sz = max(4 if self.zoom < 0.55 else 6, int(7 * self.zoom))
                pts = [(sx, sy - sz), (sx + sz, sy), (sx, sy + sz), (sx - sz, sy)]
                pygame.draw.polygon(self.screen, col, pts)
                if self.zoom >= 0.55:
                    pygame.draw.polygon(self.screen, COLOR_BG, pts, 1)
                if el.get("green_path") and el.get("green_path_dir"):
                    self._draw_turnout_diamond_arrow(sx, sy, sz, el["green_path_dir"])

                if show_elem_labels or el.get("ctc_active") or (is_sel and self.show_labels):
                    t_surf = self.render_aged_label(disp_tag, el, ref_now, active_rgb=COLOR_EDIT_ACCENT, font_delta=lbl_fn_delta)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, t_surf.get_width(), t_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(t_surf, (lbl_x, lbl_y))
                    if el.get("ctc_active"):
                        pygame.draw.rect(self.screen, (0, 240, 255), (lbl_x - 3, lbl_y - 2, t_surf.get_width() + 6, t_surf.get_height() + 4), 1, border_radius=2)

            elif etype == "crossing":
                gate = el.get("gate_status", "OPEN")
                dtmf_active = bool(el.get("dtmf_active", False))
                col = COLOR_TRACK_STALE_GRAY if (is_stale and not dtmf_active) else (COLOR_CROSSING_DOWN if gate == "DOWN" else COLOR_CROSSING_OPEN)
                sz = max(7, int(9 * self.zoom))
                if dtmf_active:
                    # Pulsing amber/gold ring indicating 160 MHz AAR VHF Bell DTMF activation
                    ring_r = sz + 4 + (2 if (int(ref_now * 3.0) % 2 == 0) else 0)
                    pygame.draw.circle(self.screen, (255, 225, 65), (sx, sy), ring_r, 2)
                pygame.draw.line(self.screen, col, (sx - sz, sy - sz), (sx + sz, sy + sz), 3)
                pygame.draw.line(self.screen, col, (sx - sz, sy + sz), (sx + sz, sy - sz), 3)

                if show_elem_labels or (is_sel and self.show_labels) or dtmf_active:
                    xing_tag = f"{disp_tag} [DTMF]" if dtmf_active else disp_tag
                    c_surf = self.render_aged_label(xing_tag, el, ref_now, active_rgb=((255, 225, 65) if dtmf_active else col), font_delta=lbl_fn_delta)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, c_surf.get_width(), c_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(c_surf, (lbl_x, lbl_y))

            elif etype == "base":
                active_col = (195, 155, 255)
                dark_col = (65, 72, 85)
                last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)

                b_stale, b_age, b_eff_age, fade_ratio = self.get_element_fade_metrics(el, ref_now)
                if last_ts <= 0.0 or b_stale or fade_ratio >= 1.0:
                    col = dark_col
                    is_active = False
                elif b_eff_age < 3.5:
                    col = active_col
                    is_active = True
                else:
                    r_c = int(round(active_col[0] * (1.0 - fade_ratio) + dark_col[0] * fade_ratio))
                    g_c = int(round(active_col[1] * (1.0 - fade_ratio) + dark_col[1] * fade_ratio))
                    b_c = int(round(active_col[2] * (1.0 - fade_ratio) + dark_col[2] * fade_ratio))
                    col = (r_c, g_c, b_c)
                    is_active = (fade_ratio < 0.45)

                sz = max(7, int(9 * self.zoom))
                pts = [(sx, sy - sz), (sx - sz, sy + sz), (sx + sz, sy + sz)]
                line_th = 3 if (is_active and age < 2.0) else 2
                pygame.draw.polygon(self.screen, col, pts, line_th)
                pygame.draw.circle(self.screen, col, (sx, sy - sz - 3), 3, 0 if is_active else 1)
                if is_active and age < 2.0:
                    pygame.draw.circle(self.screen, col, (sx, sy - sz - 3), max(5, int(6.5 * self.zoom)), 1)
                    pygame.draw.circle(self.screen, (245, 235, 255), (sx, sy - sz - 3), 2)

                if show_elem_labels or (is_sel and self.show_labels):
                    b_surf = self.render_aged_label(disp_tag, el, ref_now, active_rgb=active_col, font_delta=lbl_fn_delta)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, b_surf.get_width(), b_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(b_surf, (lbl_x, lbl_y))

            elif etype == "station":
                w, h = max(14, int(18 * self.zoom)), max(10, int(12 * self.zoom))
                rect = pygame.Rect(sx - w // 2, sy - h // 2, w, h)
                pygame.draw.rect(self.screen, COLOR_LANDMARK, rect, border_radius=3)

                if show_elem_labels or (is_sel and self.show_labels):
                    st_font = self._get_adjusted_font(12, font_delta=lbl_fn_delta, bold=False) if lbl_fn_delta else self.font_sm_thin
                    s_surf = self._render_cached_text(st_font, disp_tag, COLOR_LANDMARK)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, s_surf.get_width(), s_surf.get_height(), lpos, h // 2 + 5)
                    self.screen.blit(s_surf, (lbl_x, lbl_y))

            elif etype == "bridge":
                w, h = max(18, int(24 * self.zoom)), max(10, int(14 * self.zoom))
                pygame.draw.line(self.screen, COLOR_LANDMARK, (sx - w // 2, sy - h // 2), (sx + w // 2, sy - h // 2), 2)
                pygame.draw.line(self.screen, COLOR_LANDMARK, (sx - w // 2, sy + h // 2), (sx + w // 2, sy + h // 2), 2)

                if show_elem_labels or (is_sel and self.show_labels):
                    br_font = self._get_adjusted_font(12, font_delta=lbl_fn_delta, bold=False) if lbl_fn_delta else self.font_sm_thin
                    b_surf = self._render_cached_text(br_font, disp_tag, COLOR_TEXT_DIM)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, b_surf.get_width(), b_surf.get_height(), lpos, h // 2 + 5)
                    self.screen.blit(b_surf, (lbl_x, lbl_y))

            elif etype == "diamond":
                sz = max(8, int(11 * self.zoom))
                pts = [(sx, sy - sz), (sx + sz, sy), (sx, sy + sz), (sx - sz, sy)]
                pygame.draw.polygon(self.screen, COLOR_LANDMARK, pts, 2)

                if show_elem_labels or (is_sel and self.show_labels):
                    dm_font = self._get_adjusted_font(12, font_delta=lbl_fn_delta, bold=False) if lbl_fn_delta else self.font_sm_thin
                    d_surf = self._render_cached_text(dm_font, disp_tag, COLOR_TEXT_DIM)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, d_surf.get_width(), d_surf.get_height(), lpos, sz + 5)
                    self.screen.blit(d_surf, (lbl_x, lbl_y))

            elif etype == "label":
                if self.show_labels:
                    if lbl_fn_delta:
                        l_base = 12 if self.zoom < 0.65 else 17
                        l_font = self._get_adjusted_font(l_base, font_delta=lbl_fn_delta, bold=(self.zoom >= 0.65))
                    else:
                        l_font = self.font_sm if self.zoom < 0.65 else self.font_lg
                    l_surf = self._render_cached_text(l_font, disp_tag, COLOR_LANDMARK)
                    self.screen.blit(l_surf, (sx - l_surf.get_width() // 2, sy))

            elif etype == "track_jump":
                letter = str(el.get("letter") or "A").upper()
                rad = max(11, int(13 * self.zoom))
                pygame.draw.circle(self.screen, (26, 38, 58), (sx, sy), rad)
                pygame.draw.circle(self.screen, COLOR_EDIT_ACCENT, (sx, sy), rad, 2)
                ltr_surf = self._render_cached_text(self.font_md, letter, (255, 230, 90))
                self.screen.blit(ltr_surf, (sx - ltr_surf.get_width() // 2, sy - ltr_surf.get_height() // 2))
                if show_elem_labels or (is_sel and self.show_labels):
                    j_font = self._get_adjusted_font(12, font_delta=lbl_fn_delta, bold=True) if lbl_fn_delta else self.font_sm_bold
                    j_surf = self._render_cached_text(j_font, disp_tag, COLOR_EDIT_ACCENT)
                    lbl_x, lbl_y = self._get_label_rect(sx, sy, j_surf.get_width(), j_surf.get_height(), lpos, rad + 4)
                    self.screen.blit(j_surf, (lbl_x, lbl_y))

            elif etype in ("ptc_datetime", "date_time", "datetime"):
                w = int((el.get("width") or 220) * self.zoom)
                h = int((el.get("height") or 46) * self.zoom)
                dt_str = el.get("datetime_str") or el.get("last_datetime_str") or "--- --:--:-- UTC"
                is_stale, age = self.get_element_inactivity(el, ref_now)
                bg_col = (18, 24, 34, 210) if not is_stale else (24, 26, 30, 180)
                border_col = (45, 145, 235) if not is_stale else (80, 95, 110)
                txt_col = (100, 240, 255) if not is_stale else (140, 155, 170)
                if el.get("packets_received", 0) > 0 and not is_stale:
                    border_col = (45, 200, 120)
                    txt_col = (120, 255, 170)

                clk_surf = pygame.Surface((w, h), pygame.SRCALPHA)
                pygame.draw.rect(clk_surf, bg_col, (0, 0, w, h), border_radius=6)
                pygame.draw.rect(clk_surf, border_col, (0, 0, w, h), 2, border_radius=6)

                hdr_font = self._get_adjusted_font(12, font_delta=lbl_fn_delta, bold=True) if lbl_fn_delta else self.font_sm_bold
                hdr_surf = hdr_font.render(disp_tag, True, (190, 215, 245))
                clk_surf.blit(hdr_surf, (8, 4))

                val_surf = self.font_md.render(dt_str, True, txt_col)
                clk_surf.blit(val_surf, (8, max(4, h - val_surf.get_height() - 5)))

                self.screen.blit(clk_surf, (sx, sy))
                if eid == self.selected_id:
                    pygame.draw.rect(self.screen, COLOR_SELECT_RING, (sx - 2, sy - 2, w + 4, h + 4), 2, border_radius=8)

    # -----------------------------------------------------------------
    # Telemetry Panels, Resize Grips, & Read-Only Inspector
    # -----------------------------------------------------------------
    def _draw_panel_resize_grip(self, panel_surf: pygame.Surface, pid: str, px: int, py: int):
        pw, ph = panel_surf.get_size()
        grip_sz = max(14, int(16 * self.zoom))
        col = COLOR_EDIT_ACCENT if self.resizing_panel_id == pid else COLOR_SELECT_RING
        for step in (4, 8, 12):
            pygame.draw.line(panel_surf, col, (pw - step, ph - 2), (pw - 2, ph - step), 2)
        self.panel_resize_rects[pid] = pygame.Rect(px + pw - grip_sz, py + ph - grip_sz, grip_sz, grip_sz)

    def draw_telemetry_panels(self, state: dict):
        self.panel_resize_rects.clear()
        self.scroller_btn_rects.clear()
        self.scroller_line_rects.clear()
        self.scroller_panel_rect = pygame.Rect(0, 0, 0, 0)
        scroller = state.get("packet_scroller")
        if scroller:
            lx, ly = self.get_elem_logical_pos(scroller)
            px, py = self.logical_to_screen(lx, ly)
            base_w, base_h = self.get_panel_base_size("packet_scroller", scroller)
            w, h = max(220, int(base_w * self.zoom)), max(85, int(base_h * self.zoom))
            max_chars = max(28, int((base_w - 24) / 7.2))

            ch_stats = scroller.get("channel_stats") or {}
            ch_parts = [
                f"Ch{ch}: {cinfo.get('total', 0)} ({cinfo.get('ppm', 0)}/m)"
                for ch, cinfo in sorted(ch_stats.items(), key=lambda kv: int(kv[0]) if str(kv[0]).lstrip('-').isdigit() else 0)
            ]
            if not ch_parts:
                ch_lines = ["Channels: None"]
            else:
                ch_lines = []
                cur_line = "Channels: "
                for idx_c, part in enumerate(ch_parts):
                    sep = "  |  " if idx_c > 0 and cur_line != "Channels: " else ""
                    if len(cur_line) + len(sep) + len(part) > max_chars and cur_line != "Channels: ":
                        ch_lines.append(cur_line)
                        cur_line = "          " + part
                    else:
                        cur_line += sep + part
                if cur_line:
                    ch_lines.append(cur_line)

            panel_surf = self._get_telem_scratch_surface("scroller", w, h)
            panel_surf.fill(COLOR_HUD_BG)
            border_col = COLOR_SELECT_RING if self.selected_id == scroller["id"] else COLOR_HUD_BORDER
            pygame.draw.rect(panel_surf, border_col, (0, 0, w, h), 2, border_radius=6)

            title = self.get_elem_label(scroller) if scroller.get("label") else "PACKET SCROLLER"
            self.scroller_panel_rect = pygame.Rect(px, py, w, h)
            if self.scroller_scroll_offset > 0:
                title = f"{title} [SCROLLED +{self.scroller_scroll_offset} | Home=Top]"
            btn_defs = [("copy", "Copy"), ("pgdn", "PgDn>"), ("pgup", "<PgUp"), ("top", "Top(Home)")]
            bx_cur = w - 8
            for b_key, b_lbl in btn_defs:
                ts = self.font_sm_bold.render(b_lbl, True, (235, 245, 255))
                bw_btn = ts.get_width() + 10
                bx_cur -= bw_btn
                if bx_cur < 170:
                    break
                local_r = pygame.Rect(bx_cur, 5, bw_btn, 19)
                bg_b = (210, 120, 25) if (b_key == "top" and self.scroller_scroll_offset > 0) else (38, 52, 74)
                pygame.draw.rect(panel_surf, bg_b, local_r, border_radius=4)
                pygame.draw.rect(panel_surf, COLOR_HUD_BORDER, local_r, 1, border_radius=4)
                panel_surf.blit(ts, (bx_cur + 5, 7))
                self.scroller_btn_rects[b_key] = pygame.Rect(px + bx_cur, py + 5, bw_btn, 19)
                bx_cur -= 4
            panel_surf.blit(self.font_md.render(title, True, COLOR_CROSSING_OPEN), (10, 7))

            start_ts = scroller.get("start_time")
            if not self.paused and start_ts:
                el_int = max(0, int(time.time() - float(start_ts)))
                elapsed_str = f"{el_int // 3600:02d}:{(el_int % 3600) // 60:02d}:{el_int % 60:02d}"
            else:
                elapsed_str = scroller.get("elapsed_str", "00:00:00")
            total_pkts = scroller.get("total_packets", 0)
            total_ppm = scroller.get("total_ppm", 0)
            stats_hdr = f"Elapsed: {elapsed_str}   |   Total: {total_pkts} pkts ({total_ppm}/min)"
            panel_surf.blit(self.font_sm_bold.render(stats_hdr[:max_chars], True, COLOR_LANDMARK), (10, 28))

            y_cursor = 46
            for ch_ln in ch_lines:
                if y_cursor + 18 > h - 24:
                    break
                panel_surf.blit(self.font_sm_bold.render(ch_ln[:max_chars], True, (135, 195, 255)), (10, y_cursor))
                y_cursor += 18

            pygame.draw.line(panel_surf, COLOR_HUD_BORDER, (10, y_cursor + 1), (w - 10, y_cursor + 1), 1)
            y_cursor += 5

            avail_rows = max(1, (h - y_cursor - 8) // 20)
            max_r = min(avail_rows, int(scroller.get("extra_info") or scroller.get("max_len") or 20))
            hist_list = list(self.scroller_history) if self.scroller_history else list(scroller.get("entries", []))
            self.scroller_scroll_offset = max(0, min(max(0, len(hist_list) - 1), self.scroller_scroll_offset))
            entries = hist_list[self.scroller_scroll_offset : self.scroller_scroll_offset + max_r]
            sel_lo = min(self.scroller_sel_start, self.scroller_sel_end) if (self.scroller_sel_start is not None and self.scroller_sel_end is not None) else -1
            sel_hi = max(self.scroller_sel_start, self.scroller_sel_end) if (self.scroller_sel_start is not None and self.scroller_sel_end is not None) else -1
            for i, line in enumerate(entries):
                row_y = y_cursor + i * 20
                if row_y + 20 > h - 4:
                    break
                abs_idx = self.scroller_scroll_offset + i
                is_sel = (sel_lo <= abs_idx <= sel_hi and sel_lo >= 0)
                is_inv = ("INVALID HEX:" in line or "INVALID" in line)
                is_bell = ("[BELL " in line or "BELL DTMF" in line)
                if is_sel:
                    pygame.draw.rect(panel_surf, (42, 88, 155, 195), (6, row_y - 1, w - 12, 19), border_radius=3)
                txt_col = (255, 145, 205) if is_inv else ((255, 255, 255) if is_sel else ((255, 225, 95) if is_bell else COLOR_TEXT))
                row_font = self.font_sm_bold if (is_inv or is_bell) else self.font_sm_thin
                panel_surf.blit(row_font.render(line[:max_chars], True, txt_col), (10, row_y))
                self.scroller_line_rects.append((abs_idx, pygame.Rect(px + 6, py + row_y - 1, w - 12, 19)))
            for i, line in enumerate([]):
                pass
            for i, line in enumerate([]):
                if y_cursor + (i + 1) * 20 > h - 4:
                    break
                panel_surf.blit(self.font_sm_thin.render(line[:max_chars], True, COLOR_TEXT), (10, y_cursor + i * 20))
            self._draw_panel_resize_grip(panel_surf, scroller["id"], px, py)
            self.screen.blit(panel_surf, (px, py))

        addr_table = state.get("address_table")
        if addr_table:
            lx, ly = self.get_elem_logical_pos(addr_table)
            px, py = self.logical_to_screen(lx, ly)
            base_w, base_h = self.get_panel_base_size("address_table", addr_table)
            w, h = max(220, int(base_w * self.zoom)), max(85, int(base_h * self.zoom))
            panel_surf = self._get_telem_scratch_surface("addr_table", w, h)
            panel_surf.fill(COLOR_HUD_BG)
            border_col = COLOR_SELECT_RING if self.selected_id == addr_table["id"] else COLOR_HUD_BORDER
            pygame.draw.rect(panel_surf, border_col, (0, 0, w, h), 2, border_radius=6)

            self.addr_table_panel_rect = pygame.Rect(px, py, w, h)
            self.addr_table_btn_rects.clear()

            wius_dict = addr_table.get("wius", {})
            wius_list = list(wius_dict.items())

            # Sort wius_list according to self.wiu_sort_by ("wiu", "rssi", "pkts")
            def _get_wiu_numeric_key(item):
                wid, winfo = item
                wid_str = str(wid).strip()
                m = re.search(r'\d+', wid_str)
                return (int(m.group(0)) if m else 0, wid_str)

            cur_sort = getattr(self, "wiu_sort_by", "wiu")
            cur_desc = getattr(self, "wiu_sort_desc", False)
            if cur_sort == "rssi":
                def _sort_key(item):
                    wid, winfo = item
                    r = winfo.get("avg_rssi", winfo.get("rssi_avg"))
                    if r is None:
                        r = winfo.get("last_rssi")
                    try:
                        val = float(r)
                    except (ValueError, TypeError):
                        val = -999.0 if cur_desc else 999.0
                    return (val, _get_wiu_numeric_key(item))
                wius_list.sort(key=_sort_key, reverse=cur_desc)
            elif cur_sort == "pkts":
                def _sort_key(item):
                    wid, winfo = item
                    try:
                        pkts = int(winfo.get("packet_count", 0) or 0)
                    except (ValueError, TypeError):
                        pkts = 0
                    return (pkts, _get_wiu_numeric_key(item))
                wius_list.sort(key=_sort_key, reverse=cur_desc)
            else:
                # Default to WIU ids
                wius_list.sort(key=_get_wiu_numeric_key, reverse=cur_desc)

            total_unique = addr_table.get("total_unique_wius", len(wius_dict))
            total_items = len(wius_list)
            self.addr_table_total_items = total_items

            avail_rows = max(1, (h - 52) // 19)
            self.addr_table_avail_rows = avail_rows
            max_scroll = max(0, total_items - avail_rows)
            self.wiu_scroll_offset = max(0, min(max_scroll, self.wiu_scroll_offset))

            title_base = self.get_elem_label(addr_table) if addr_table.get("label") else "WIU ADDRESS TABLE"
            curr_page = (self.wiu_scroll_offset // avail_rows) + 1 if avail_rows > 0 else 1
            total_pages = max(1, (total_items + avail_rows - 1) // avail_rows) if avail_rows > 0 else 1
            if total_items > avail_rows:
                title = f"{title_base} ({total_unique}) [Pg {curr_page}/{total_pages}]"
            else:
                title = f"{title_base}  (Total: {total_unique})"

            # Clickable timeline (Research Mode), paging, and sort header buttons: [Sort] [Top] [<PgUp] [PgDn>] [Tl]
            sort_lbl = f"Sort:{cur_sort.upper()}"
            btn_defs = ([("timeline", "Tl")] if getattr(self, "research_mode", False) else []) + [
                ("pgdn", "PgDn>"), ("pgup", "<PgUp"), ("top", "Top"), ("sort_cycle", sort_lbl)
            ]
            bx_cur = w - 8
            for b_key, b_lbl in btn_defs:
                ts = self.font_sm_bold.render(b_lbl, True, (235, 245, 255))
                bw_btn = ts.get_width() + 10
                bx_cur -= bw_btn
                if bx_cur < 155:
                    break
                local_r = pygame.Rect(bx_cur, 5, bw_btn, 19)
                is_active = (b_key == "top" and self.wiu_scroll_offset > 0) or \
                            (b_key == "pgup" and self.wiu_scroll_offset > 0) or \
                            (b_key == "pgdn" and self.wiu_scroll_offset < max_scroll) or \
                            (b_key == "sort_cycle") or \
                            (b_key == "timeline" and self.wiu_timeline_open)
                bg_b = (20, 85, 125) if is_active else (32, 42, 58)
                border_b = (0, 210, 255) if is_active else COLOR_HUD_BORDER
                pygame.draw.rect(panel_surf, bg_b, local_r, border_radius=4)
                pygame.draw.rect(panel_surf, border_b, local_r, 1, border_radius=4)
                panel_surf.blit(ts, (bx_cur + 5, 7))
                self.addr_table_btn_rects[b_key] = pygame.Rect(px + bx_cur, py + 5, bw_btn, 19)
                bx_cur -= 4

            panel_surf.blit(self.font_md.render(title, True, COLOR_CROSSING_OPEN), (10, 7))

            scale_x = max(1.0, w / 520.0)
            col_x = [int(round(ox * scale_x)) for ox in (10, 78, 174, 218, 254, 326, 396, 434, 478)]
            hdr_cols = [
                ("AVG RSSI", "rssi"),
                ("WIU", "wiu"),
                ("RR", None),
                ("CH", None),
                ("LAST RSSI", None),
                ("MAX RSSI", None),
                ("BITS/D", None),
                ("SEQ", None),
                ("PKTS", "pkts"),
            ]
            for ci, (cname, col_key) in enumerate(hdr_cols):
                if col_x[ci] < w - 18:
                    if col_key and cur_sort == col_key:
                        arrow = " \u25bc" if cur_desc else " \u25b2"
                        disp_hdr = cname + arrow
                        hdr_col = (0, 240, 255)
                    else:
                        disp_hdr = cname
                        hdr_col = COLOR_LANDMARK
                    txt_surf = self.font_sm_bold.render(disp_hdr, True, hdr_col)
                    panel_surf.blit(txt_surf, (col_x[ci], 28))
                    if col_key:
                        next_x = col_x[ci + 1] if ci + 1 < len(col_x) else w - 10
                        hdr_click_w = max(txt_surf.get_width() + 4, min(next_x - col_x[ci] - 2, 70))
                        self.addr_table_btn_rects[f"sort_{col_key}"] = pygame.Rect(px + col_x[ci], py + 26, hdr_click_w, 18)

            layout_elements = state.get("elements", {})
            layout_wiu_ids = {
                int(el["wiu_id"])
                for el in layout_elements.values()
                if el.get("wiu_id") is not None and str(el.get("wiu_id")).lstrip("-").isdigit()
            }
            layout_ctc_specs = [
                str(el.get("ctc_id")).strip()
                for el in layout_elements.values()
                if el.get("ctc_id") and str(el.get("ctc_id")).strip()
            ]
            ref_now_wiu = self.get_reference_now(state)

            m_pos = pygame.mouse.get_pos()
            can_hover = (not self.train_assign_active and not self.show_coverage_map)
            if can_hover and self.readonly_inspector_id and self.inspector_rect.width > 0:
                if self.inspector_rect.collidepoint(m_pos):
                    can_hover = False

            self.hovered_wiu_row = None
            self.hovered_wiu_row_rect = None
            self.wiu_table_row_rects = []

            visible_wius = wius_list[self.wiu_scroll_offset : self.wiu_scroll_offset + avail_rows]
            for idx, (wid, winfo) in enumerate(visible_wius):
                row_y = 46 + idx * 19
                if row_y + 19 > h - 4:
                    break
                chs = ",".join(map(str, winfo.get("channels", [])))
                rr_code = str(winfo.get("rr_code", "DEF"))
                wid_str = str(wid)
                is_ctc_row = bool(winfo.get("is_ctc")) or (
                    not wid_str.lstrip("-").isdigit() and rr_code.upper() == "CTC"
                )
                wid_nnn = wid_str[1:4] if len(wid_str) >= 4 else ""
                rr_name = "CTC" if is_ctc_row else str(winfo.get("rr_name") or self.rrdata.get(rr_code) or self.rrdata.get(wid_nnn) or rr_code)
                if is_ctc_row:
                    if layout_elements:
                        on_layout = any(ctc_id_matches(spec, wid_str) for spec in layout_ctc_specs)
                    else:
                        on_layout = bool(winfo.get("on_layout"))
                else:
                    on_layout = bool(winfo.get("on_layout")) or (wid_str.lstrip("-").isdigit() and int(wid_str) in layout_wiu_ids)
                last_seen = float(winfo.get("last_seen", 0.0) or 0.0)
                age_s = max(0.0, ref_now_wiu - last_seen) if last_seen > 0 else self.stale_timeout_sec
                fade = min(1.0, max(0.0, age_s / max(1.0, self.stale_timeout_sec)))
                if on_layout:
                    # Bright cyan fading to dim cyan/teal
                    r_c = int(round(45 + (35 - 45) * fade))
                    g_c = int(round(255 + (115 - 255) * fade))
                    b_c = int(round(255 + (130 - 255) * fade))
                else:
                    # Bright white fading to dim gray
                    r_c = int(round(255 + (110 - 255) * fade))
                    g_c = int(round(255 + (116 - 255) * fade))
                    b_c = int(round(255 + (128 - 255) * fade))
                row_col = (r_c, g_c, b_c)
                if is_ctc_row:
                    disp_wiu = wid_str
                else:
                    wiu_name = winfo.get("wiu_name") or self.lookup_wiu_name(wid)
                    disp_wiu = winfo.get("wiu_display_name") or format_wiu_display_name(wiu_name, wid)

                # Row hit-testing for hover pointer & click-to-research
                row_screen_rect = pygame.Rect(px + 6, py + row_y, w - 12, 18)
                self.wiu_table_row_rects.append((row_screen_rect, {"wid": wid, "winfo": winfo, "is_ctc": is_ctc_row}))
                is_row_hovered = can_hover and row_screen_rect.collidepoint(m_pos)
                if is_row_hovered:
                    self.hovered_wiu_row = {
                        "wid": wid,
                        "winfo": winfo,
                        "disp_wiu": disp_wiu,
                        "is_ctc": is_ctc_row,
                        "rect": row_screen_rect,
                    }
                    self.hovered_wiu_row_rect = row_screen_rect
                    row_hl = pygame.Surface((w - 12, 18), pygame.SRCALPHA)
                    row_hl.fill((20, 80, 120, 150))
                    panel_surf.blit(row_hl, (6, row_y))
                    pygame.draw.rect(panel_surf, (0, 230, 255, 220), (6, row_y, w - 12, 18), 1, border_radius=3)

                last_r = winfo.get("last_rssi")
                last_r_str = f"{float(last_r):.1f}dBm" if last_r is not None else "---"
                avg_r = winfo.get("avg_rssi", winfo.get("rssi_avg"))
                avg_r_str = f"{float(avg_r):.1f}dBm" if avg_r is not None else last_r_str
                max_r = winfo.get("high_watermark_rssi")
                max_r_str = f"{float(max_r):.1f}dBm" if max_r is not None else "---"

                font_row = self.font_sm_bold if fade < 0.25 else self.font_sm_thin
                wiu_col_max_px = max(48, col_x[2] - col_x[1] - 6)
                disp_wiu_cell = disp_wiu
                if font_row.size(disp_wiu_cell)[0] > wiu_col_max_px:
                    while len(disp_wiu_cell) > 3 and font_row.size(disp_wiu_cell + "..")[0] > wiu_col_max_px:
                        disp_wiu_cell = disp_wiu_cell[:-1]
                    disp_wiu_cell = disp_wiu_cell + ".."

                b_bits = int(winfo.get("base_bits") or 0)
                chg_n = int(winfo.get("change_count") or 0)
                bits_d_str = "CTC" if is_ctc_row else (f"{b_bits}b/{chg_n}" if (b_bits > 0 and chg_n > 0) else (f"{b_bits}b" if b_bits > 0 else "---"))

                vals = (
                    avg_r_str,
                    disp_wiu_cell,
                    rr_name[:7],
                    chs[:4],
                    last_r_str,
                    max_r_str,
                    bits_d_str[:7],
                    str(winfo.get("last_sequence", 0)),
                    str(winfo.get("packet_count", 0)),
                )
                for ci, cval in enumerate(vals):
                    if col_x[ci] < w - 14:
                        c_rgb = (255, 205, 85) if (ci == 6 and not is_ctc_row and chg_n > 0) else row_col
                        panel_surf.blit(font_row.render(cval, True, c_rgb), (col_x[ci], row_y))

            self._draw_panel_resize_grip(panel_surf, addr_table["id"], px, py)
            self.screen.blit(panel_surf, (px, py))

        train_scroller = state.get("train_scroller")
        self.train_board_panel_rect = pygame.Rect(0, 0, 0, 0)
        self.train_board_btn_rects = {}
        self.train_board_sort_rects = []
        if train_scroller:
            lx, ly = self.get_elem_logical_pos(train_scroller)
            px, py = self.logical_to_screen(lx, ly)
            base_w, base_h = self.get_panel_base_size("train_scroller", train_scroller)
            w, h = max(360, int(base_w * self.zoom)), max(95, int(base_h * self.zoom))
            self.train_board_panel_rect = pygame.Rect(px, py, w, h)
            panel_surf = self._get_telem_scratch_surface("train_board", w, h)
            panel_surf.fill(COLOR_HUD_BG)
            border_col = COLOR_SELECT_RING if self.selected_id == train_scroller["id"] else COLOR_HUD_BORDER
            pygame.draw.rect(panel_surf, border_col, (0, 0, w, h), 2, border_radius=6)

            # Filter visible trains, then apply active column / recent-activity sort (or pinned board_order)
            filtered_trains = []
            for trn in train_scroller.get("trains", []):
                if not self.show_inferred_trains and not trn.get("is_rf_train"):
                    le = trn.get("last_element_id") or trn.get("current_element_id")
                    if le and le in state.get("elements", {}):
                        el_st = state["elements"][le]
                        if el_st.get("inferred_occupied") and not el_st.get("hw_occupied"):
                            continue
                filtered_trains.append(trn)
            filtered_trains = sort_train_board_rows(
                filtered_trains,
                sort_col=self.train_board_sort_col,
                sort_desc=self.train_board_sort_desc,
            )

            avail_rows = max(1, (h - 52) // 19)
            total_items = len(filtered_trains)
            self.train_board_avail_rows = avail_rows
            self.train_board_total_items = total_items
            max_scroll = max(0, total_items - avail_rows)
            self.train_board_scroll_offset = max(0, min(max_scroll, self.train_board_scroll_offset))

            raw_lbl = self.get_elem_label(train_scroller) if train_scroller.get("label") else ""
            title_base = "TRAIN BOARD" if (not raw_lbl or raw_lbl.strip().upper() == "TRAIN SCROLLER") else raw_lbl
            curr_page = (self.train_board_scroll_offset // avail_rows) + 1 if avail_rows > 0 else 1
            total_pages = max(1, (total_items + avail_rows - 1) // avail_rows) if avail_rows > 0 else 1
            if total_items > avail_rows:
                title = f"{title_base} ({total_items}) [Pg {curr_page}/{total_pages}]"
            else:
                title = f"{title_base}  (Total: {total_items})"

            # Right-aligned header buttons: [Recent v/^] always available + [Top] [<PgUp] [PgDn>] when multi-page
            m_pos = pygame.mouse.get_pos()
            bx_cur = w - 8
            hdr_btns: List[Tuple[str, str, bool]] = []
            if total_items > avail_rows:
                hdr_btns.extend([
                    ("pgdn", "PgDn>", self.train_board_scroll_offset < max_scroll),
                    ("pgup", "<PgUp", self.train_board_scroll_offset > 0),
                    ("top", "Top", self.train_board_scroll_offset > 0),
                ])
            rec_active = (self.train_board_sort_col == "recent")
            rec_lbl = ("Recent v" if self.train_board_sort_desc else "Recent ^") if rec_active else "Recent"
            hdr_btns.append(("recent", rec_lbl, rec_active))
            if getattr(self, "research_mode", False):
                hdr_btns.append(("add_train", "+Add", self.obs_train_modal_active))
            for b_key, b_lbl, is_active in hdr_btns:
                ts_b = self.font_sm_bold.render(
                    b_lbl,
                    True,
                    (220, 255, 235) if b_key == "add_train" else ((255, 235, 130) if (b_key == "recent" and is_active) else (235, 245, 255)),
                )
                bw_btn = ts_b.get_width() + 10
                bx_cur -= bw_btn
                if bx_cur < 155:
                    break
                local_r = pygame.Rect(bx_cur, 5, bw_btn, 19)
                scr_r = pygame.Rect(px + bx_cur, py + 5, bw_btn, 19)
                is_hov = scr_r.collidepoint(m_pos)
                if b_key == "add_train":
                    bg_b = (32, 118, 82) if (is_active or is_hov) else (24, 78, 56)
                    border_b = (85, 245, 175)
                elif b_key == "recent" and is_active:
                    bg_b = (42, 92, 132)
                    border_b = (255, 210, 75)
                elif is_active or is_hov:
                    bg_b = (20, 85, 125)
                    border_b = (0, 210, 255)
                else:
                    bg_b = (32, 42, 58)
                    border_b = COLOR_HUD_BORDER
                pygame.draw.rect(panel_surf, bg_b, local_r, border_radius=4)
                pygame.draw.rect(panel_surf, border_b, local_r, 1, border_radius=4)
                panel_surf.blit(ts_b, (bx_cur + 5, 7))
                self.train_board_btn_rects[b_key] = scr_r
                bx_cur -= 4

            panel_surf.blit(self.font_md.render(title, True, COLOR_CROSSING_OPEN), (10, 7))

            # Column layout: SOURCE | TRAIN / NAME | SPD/PWR | DIR | SIG | TRD | PSI | MOT | LGT | LOC/INFO | [x]
            # Sortable columns: source, name, spd_pwr, dir, sig, trd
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
                    is_sorted = (sort_k is not None and self.train_board_sort_col == sort_k)
                    arrow = (" v" if self.train_board_sort_desc else " ^") if is_sorted else ""
                    disp_hdr = f"{clbl}{arrow}"
                    hit_w = min(cw, max(24, (w - 26) - cx))
                    hdr_scr_rect = pygame.Rect(px + cx - 2, py + 26, hit_w, 16)
                    is_hdr_hov = (sort_k is not None and hdr_scr_rect.collidepoint(m_pos))
                    if sort_k is not None:
                        self.train_board_sort_rects.append((hdr_scr_rect, sort_k))
                    if is_sorted:
                        pygame.draw.rect(panel_surf, (28, 66, 98), (cx - 2, 26, hit_w, 16), border_radius=3)
                        hdr_col = (255, 225, 95)
                    elif is_hdr_hov:
                        pygame.draw.rect(panel_surf, (24, 46, 70), (cx - 2, 26, hit_w, 16), border_radius=3)
                        hdr_col = (120, 230, 255)
                    else:
                        hdr_col = COLOR_LANDMARK
                    panel_surf.blit(self.font_sm_bold.render(disp_hdr, True, hdr_col), (cx, 28))
            pygame.draw.line(panel_surf, (55, 75, 105), (10, 43), (w - 10, 43), 1)

            drawn_idx = 0
            self._train_scroller_row_rects = []
            self._train_scroller_del_rects = []
            self.hovered_train = None
            self.hovered_train_rect = None
            now_wall = time.time()

            can_hover = (not self.train_assign_active and not self.show_coverage_map)
            if can_hover and self.readonly_inspector_id and self.inspector_rect.width > 0:
                if self.inspector_rect.collidepoint(m_pos):
                    can_hover = False
            visible_trains = filtered_trains[self.train_board_scroll_offset : self.train_board_scroll_offset + avail_rows]
            for trn in visible_trains:
                if 46 + (drawn_idx + 1) * 19 > h - 4:
                    break
                st = trn.get("status", "Confirmed")
                src = str(trn.get("train_source") or "PTC Inferred")
                is_rf = bool(trn.get("is_rf_train", False))
                is_dimmed = bool(trn.get("is_dimmed", False))

                # Smooth color fading based on elapsed time since last received packet
                last_rx_ts = float(trn.get("last_packet_ts") or trn.get("updated_ts") or now_wall)
                age_sec = max(0.0, now_wall - last_rx_ts)
                fade_max = float(trn.get("rf_timeout_sec") or RF_TRAIN_TIMEOUT_SEC) if is_rf else 180.0

                disp_name = trn.get("assigned_name") or trn.get("train_name", "TRN")
                if trn.get("assigned_id"):
                    disp_name = f"{disp_name} (#{trn['assigned_id']})"
                spd_txt = trn.get("speed_str") or (f"{trn.get('speed_mph', 0.0):.1f}MPH" if trn.get("speed_mph") is not None else "Unk.")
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

                row_y = 46 + drawn_idx * 19
                row_screen_rect = pygame.Rect(px + 10, py + row_y, w - 38, 18)
                self._train_scroller_row_rects.append((row_screen_rect, trn))

                # Delete train row button [x]
                del_btn_rect = pygame.Rect(px + w - 24, py + row_y + 1, 16, 16)
                t_del_key = trn.get("train_key") or trn.get("train_name")
                self._train_scroller_del_rects.append((del_btn_rect, t_del_key))
                is_del_h = del_btn_rect.collidepoint(m_pos)
                del_c = (255, 75, 75) if is_del_h else (160, 80, 80)
                del_surf = self.font_sm_bold.render("x", True, del_c)
                del_x = (w - 24) + (16 - del_surf.get_width()) // 2
                del_y = (row_y + 1) + (16 - del_surf.get_height()) // 2
                panel_surf.blit(del_surf, (del_x, del_y))

                # Highlight row if hovered
                is_row_hovered = can_hover and row_screen_rect.collidepoint(m_pos) and not is_del_h
                if is_row_hovered:
                    self.hovered_train = trn
                    self.hovered_train_rect = row_screen_rect
                    row_hl = pygame.Surface((w - 38, 18), pygame.SRCALPHA)
                    row_hl.fill((35, 75, 125, 160))
                    panel_surf.blit(row_hl, (10, row_y))
                    pygame.draw.rect(panel_surf, (80, 200, 255, 230), (10, row_y, w - 38, 18), 1, border_radius=3)

                # Base source & text colors
                if src == "Observed" or trn.get("is_observed"):
                    src_badge = "Observed"
                    base_src_col = (75, 245, 225)
                    base_col = (205, 255, 248)
                    age_sec = 0.0  # Keep active observed monitors crisp & unfaded
                elif src == "HOT/EOT/DPU":
                    src_badge = "HOT/EOT/DPU"
                    base_src_col = (75, 245, 195)
                    base_col = (195, 255, 235)
                elif src == "HOT/EOT":
                    src_badge = "HOT/EOT"
                    base_src_col = (255, 105, 180)
                    base_col = (255, 195, 225)
                elif src == "DPU":
                    src_badge = "DPU"
                    base_src_col = (255, 165, 65)
                    base_col = (255, 215, 155)
                elif src == "PTC Loco":
                    src_badge = "PTC Loco"
                    base_src_col = (155, 175, 255)
                    base_col = (210, 225, 255)
                elif src == "EMP":
                    src_badge = "EMP"
                    base_src_col = (185, 135, 255)
                    base_col = (220, 195, 255)
                else:
                    src_badge = "PTC Inf" if st != "Confirmed" else "PTC Cnf"
                    if st == "Potential":
                        base_src_col = (255, 185, 40)
                        base_col = (255, 215, 130)
                    elif st == "Inferred":
                        base_src_col = (75, 205, 255)
                        base_col = (160, 220, 255)
                    else:
                        base_src_col = (90, 255, 130)
                        base_col = (180, 255, 190)

                if is_dimmed:
                    st_col = (120, 125, 135)
                    col = (130, 135, 145)
                else:
                    st_col = fade_rgb_by_age(base_src_col, age_sec, fade_max)
                    col = fade_rgb_by_age(base_col, age_sec, fade_max)

                if trend_code == "TOWARDS":
                    trd_col = fade_rgb_by_age((70, 245, 135), age_sec, fade_max)
                elif trend_code == "AWAY":
                    trd_col = fade_rgb_by_age((255, 125, 85), age_sec, fade_max)
                else:
                    trd_col = fade_rgb_by_age((145, 155, 170), age_sec, fade_max)

                mot_col = fade_rgb_by_age(
                    (80, 245, 140) if mot_txt == "MOV" else ((255, 195, 70) if mot_txt == "STOP" else (125, 130, 140)),
                    age_sec, fade_max,
                )
                lgt_col = fade_rgb_by_age(
                    (255, 235, 95) if lgt_txt == "ON" else (125, 130, 140),
                    age_sec, fade_max,
                )

                # Draw columns within panel bounds (leaving space for [x] button)
                right_lim = w - 28
                panel_surf.blit(self.font_sm_bold.render(src_badge[:11], True, st_col), (10, row_y))
                if 102 + 20 < right_lim:
                    panel_surf.blit(self.font_sm_thin.render(disp_name[:18], True, col), (102, row_y))
                if 234 + 20 < right_lim:
                    panel_surf.blit(self.font_sm_thin.render(spd_txt[:9], True, col), (234, row_y))
                if 302 + 16 < right_lim:
                    panel_surf.blit(self.font_sm_thin.render(dir_txt[:4], True, col), (302, row_y))
                if 344 + 20 < right_lim:
                    panel_surf.blit(self.font_sm_thin.render(sig_txt[:7], True, col), (344, row_y))
                if 398 + 20 < right_lim:
                    panel_surf.blit(self.font_sm_bold.render(trd_txt[:5], True, trd_col), (398, row_y))
                if 446 + 18 < right_lim:
                    panel_surf.blit(self.font_sm_thin.render(psi_txt[:4], True, col), (446, row_y))
                if 484 + 18 < right_lim:
                    panel_surf.blit(self.font_sm_bold.render(mot_txt[:4], True, mot_col), (484, row_y))
                if 526 + 16 < right_lim:
                    panel_surf.blit(self.font_sm_bold.render(lgt_txt[:3], True, lgt_col), (526, row_y))
                if 562 + 24 < right_lim and loc_txt:
                    rem_chars = max(6, int((right_lim - 562) / 6.5))
                    panel_surf.blit(self.font_sm_thin.render(loc_txt[:rem_chars], True, col), (562, row_y))
                drawn_idx += 1
            self._draw_panel_resize_grip(panel_surf, train_scroller["id"], px, py)
            self.screen.blit(panel_surf, (px, py))

        # 4. CHAT PANEL
        self.chat_panel_rect = pygame.Rect(0, 0, 0, 0)
        self.chat_btn_rects.clear()
        self.chat_sender_rects.clear()
        chat_panel = state.get("chat")
        if not chat_panel:
            for el in state.get("elements", {}).values():
                if isinstance(el, dict) and el.get("elem_type") == "chat":
                    chat_panel = el
                    break
        if chat_panel:
            self._ingest_chat_messages_from_state(chat_panel)
            lx, ly = self.get_elem_logical_pos(chat_panel)
            px, py = self.logical_to_screen(lx, ly)
            base_w, base_h = self.get_panel_base_size("chat", chat_panel)
            w, h = max(320, int(base_w * self.zoom)), max(150, int(base_h * self.zoom))
            self.chat_panel_rect = pygame.Rect(px, py, w, h)

            panel_surf = self._get_telem_scratch_surface("chat", w, h)
            panel_surf.fill(COLOR_HUD_BG)
            border_col = COLOR_SELECT_RING if self.selected_id == chat_panel.get("id", "SYS_CHAT") else COLOR_HUD_BORDER
            pygame.draw.rect(panel_surf, border_col, (0, 0, w, h), 2, border_radius=6)

            my_id = self.get_viewer_chat_identity(state)
            my_disp = self.chat_identity_store.resolve_display_name(my_id)
            id_badge = f"{my_disp}" if my_disp == my_id else f"{my_disp} ({my_id})"
            title_base = self.get_elem_label(chat_panel) if chat_panel.get("label") else "CHAT"
            title = f"{title_base} [{id_badge[:18]}]"
            panel_surf.blit(self.font_md.render(title, True, COLOR_CROSSING_OPEN), (10, 6))

            # Top row control buttons: [Clear] [PgDn>] [<PgUp] [ID/Names] [Mute]
            top_btns = [
                ("clear", "Clear", (95, 38, 38)),
                ("pgdn", "PgDn>", (36, 52, 74)),
                ("pgup", "<PgUp", (36, 52, 74)),
                ("id_names", "ID/Names", (32, 85, 115)),
                ("mute", "Mute:ON" if self.chat_mute_all else "Mute:OFF", (185, 42, 42) if self.chat_mute_all else (36, 52, 74)),
            ]
            bx_cur = w - 8
            for b_key, b_lbl, bg_b in top_btns:
                ts = self.font_sm_bold.render(b_lbl, True, (240, 248, 255))
                bw_btn = ts.get_width() + 10
                bx_cur -= bw_btn
                if bx_cur < 120:
                    break
                local_r = pygame.Rect(bx_cur, 5, bw_btn, 19)
                pygame.draw.rect(panel_surf, bg_b, local_r, border_radius=4)
                pygame.draw.rect(panel_surf, COLOR_HUD_BORDER, local_r, 1, border_radius=4)
                panel_surf.blit(ts, (bx_cur + 5, 7))
                self.chat_btn_rects[b_key] = pygame.Rect(px + bx_cur, py + 5, bw_btn, 19)
                bx_cur -= 4

            # Second row: Include RegEx & Exclude RegEx filters
            cursor_on = (int(time.time() * 2) % 2) == 0
            filter_y = 27
            half_w = max(90, (w - 24) // 2)
            inc_rect_local = pygame.Rect(8, filter_y, half_w - 2, 19)
            exc_rect_local = pygame.Rect(8 + half_w + 4, filter_y, w - 16 - half_w - 4, 19)

            inc_act = (self.chat_active_field == "include_regex")
            exc_act = (self.chat_active_field == "exclude_regex")
            inc_valid = (not self.chat_include_regex.strip()) or (compile_safe_chat_regex(self.chat_include_regex) is not None)
            exc_valid = (not self.chat_exclude_regex.strip()) or (compile_safe_chat_regex(self.chat_exclude_regex) is not None)

            pygame.draw.rect(panel_surf, (14, 20, 30), inc_rect_local, border_radius=3)
            inc_bd = (255, 85, 85) if not inc_valid else ((80, 225, 255) if inc_act else (55, 75, 100))
            pygame.draw.rect(panel_surf, inc_bd, inc_rect_local, 1, border_radius=3)
            inc_txt = f"Incl RegEx: {self.chat_include_regex}" + ("|" if (inc_act and cursor_on) else "")
            panel_surf.blit(self.font_sm_thin.render(inc_txt[:max(10, (inc_rect_local.width - 10) // 7)], True, (190, 235, 255) if inc_act or self.chat_include_regex else (120, 140, 165)), (inc_rect_local.x + 5, inc_rect_local.y + 2))
            self.chat_btn_rects["input_include_regex"] = pygame.Rect(px + inc_rect_local.x, py + inc_rect_local.y, inc_rect_local.width, inc_rect_local.height)

            pygame.draw.rect(panel_surf, (14, 20, 30), exc_rect_local, border_radius=3)
            exc_bd = (255, 85, 85) if not exc_valid else ((255, 175, 80) if exc_act else (55, 75, 100))
            pygame.draw.rect(panel_surf, exc_bd, exc_rect_local, 1, border_radius=3)
            exc_txt = f"Excl RegEx: {self.chat_exclude_regex}" + ("|" if (exc_act and cursor_on) else "")
            panel_surf.blit(self.font_sm_thin.render(exc_txt[:max(10, (exc_rect_local.width - 10) // 7)], True, (255, 210, 175) if exc_act or self.chat_exclude_regex else (120, 140, 165)), (exc_rect_local.x + 5, exc_rect_local.y + 2))
            self.chat_btn_rects["input_exclude_regex"] = pygame.Rect(px + exc_rect_local.x, py + exc_rect_local.y, exc_rect_local.width, exc_rect_local.height)

            # Permanent Chat notice banner (always visible regardless of Clear, Mute, Scroll, or RegEx filters)
            notice_text = getattr(self, "chat_permanent_notice", CHAT_PERMANENT_NOTICE)
            notice_y = 49
            max_notice_w = max(80, w - 26)
            notice_lines: List[str] = []
            cur_line = ""
            for word in notice_text.split(" "):
                cand = f"{cur_line} {word}".strip() if cur_line else word
                if self.font_sm_thin.size(cand)[0] <= max_notice_w or not cur_line:
                    cur_line = cand
                else:
                    notice_lines.append(cur_line)
                    cur_line = word
            if cur_line:
                notice_lines.append(cur_line)
            if not notice_lines:
                notice_lines = [notice_text]
            notice_line_h = 14
            notice_h = len(notice_lines) * notice_line_h + 6
            pygame.draw.rect(panel_surf, (44, 34, 14, 225), (8, notice_y, w - 16, notice_h), border_radius=4)
            pygame.draw.rect(panel_surf, (175, 130, 48), (8, notice_y, w - 16, notice_h), 1, border_radius=4)
            for n_i, n_line in enumerate(notice_lines):
                n_surf = self.font_sm_thin.render(n_line, True, (255, 222, 128))
                panel_surf.blit(n_surf, (13, notice_y + 3 + n_i * notice_line_h))

            # Message list area
            msg_top_y = notice_y + notice_h + 3
            input_bar_h = 26
            msg_bot_y = h - input_bar_h - 6
            msg_area_h = max(24, msg_bot_y - msg_top_y)
            row_h = 18
            avail_rows = max(1, msg_area_h // row_h)
            self.chat_avail_rows = avail_rows

            pygame.draw.rect(panel_surf, (10, 14, 22, 215), (8, msg_top_y, w - 16, msg_area_h), border_radius=4)
            pygame.draw.rect(panel_surf, (42, 58, 80), (8, msg_top_y, w - 16, msg_area_h), 1, border_radius=4)

            if self.chat_mute_all:
                mute_msg = "CHAT MUTED (Click [Mute:ON] to unmute)"
                msurf = self.font_sm_bold.render(mute_msg, True, (255, 120, 120))
                panel_surf.blit(msurf, (max(14, (w - msurf.get_width()) // 2), msg_top_y + msg_area_h // 2 - 8))
            else:
                filtered_msgs = self.get_filtered_chat_messages(state)
                max_off = max(0, len(filtered_msgs) - avail_rows)
                self.chat_scroll_offset = max(0, min(max_off, self.chat_scroll_offset))
                end_idx = len(filtered_msgs) - self.chat_scroll_offset
                start_idx = max(0, end_idx - avail_rows)
                visible_msgs = filtered_msgs[start_idx:end_idx]

                for r_i, m in enumerate(visible_msgs):
                    ry = msg_top_y + 3 + r_i * row_h
                    if ry + row_h > msg_bot_y:
                        break
                    t_str = str(m.get("time_str") or "00:00:00")
                    sender_id = str(m.get("sender_identity") or m.get("sender") or "Unknown")
                    sender_disp = self.chat_identity_store.resolve_display_name(sender_id)
                    targets = m.get("target_identities") or []
                    is_dm = len(targets) > 0

                    x_cur = 12
                    # Timestamp
                    ts_surf = self.font_sm_thin.render(f"[{t_str}] ", True, (130, 150, 175))
                    panel_surf.blit(ts_surf, (x_cur, ry))
                    x_cur += ts_surf.get_width()

                    # Clickable Sender Identity/Name badge
                    s_col = (255, 210, 95) if is_dm else (95, 225, 255)
                    s_surf = self.font_sm_bold.render(f"<{sender_disp}>: ", True, s_col)
                    panel_surf.blit(s_surf, (x_cur, ry))
                    self.chat_sender_rects.append((pygame.Rect(px + x_cur, py + ry, s_surf.get_width(), row_h), sender_id))
                    x_cur += s_surf.get_width()

                    # Rich text message body with @<identity> -> @<name> resolution
                    disp_body = self.chat_identity_store.replace_identities_with_names_in_text(str(m.get("text") or ""))
                    spans = parse_chat_formatted_spans(disp_body)
                    max_x = w - 14
                    for sp in spans:
                        if x_cur >= max_x:
                            break
                        fnt = self._get_chat_font(bold=sp["bold"], italic=sp["italic"], underline=sp["underline"])
                        avail_px = max_x - x_cur
                        txt_chunk = sp["text"]
                        if fnt.size(txt_chunk)[0] > avail_px:
                            est_chars = max(1, int(avail_px / 7.2))
                            txt_chunk = txt_chunk[:est_chars]
                        sp_surf = fnt.render(txt_chunk, True, sp["color"])
                        panel_surf.blit(sp_surf, (x_cur, ry))
                        x_cur += sp_surf.get_width()

            # Bottom bar: formatting buttons [B] [I] [U] [Col] + text input field + [Send]
            bot_y = h - input_bar_h - 4
            bx_left = 8
            for fk, flbl in (("fmt_b", "B"), ("fmt_i", "I"), ("fmt_u", "U"), ("fmt_color", "Col")):
                fs = self.font_sm_bold.render(flbl, True, (225, 235, 250))
                fbw = fs.get_width() + 8
                r_loc = pygame.Rect(bx_left, bot_y + 2, fbw, 20)
                pygame.draw.rect(panel_surf, (34, 48, 68), r_loc, border_radius=3)
                pygame.draw.rect(panel_surf, COLOR_HUD_BORDER, r_loc, 1, border_radius=3)
                panel_surf.blit(fs, (bx_left + 4, bot_y + 4))
                self.chat_btn_rects[fk] = pygame.Rect(px + bx_left, py + bot_y + 2, fbw, 20)
                bx_left += fbw + 3

            send_w = 46
            send_x = w - send_w - 18
            send_loc = pygame.Rect(send_x, bot_y + 2, send_w, 20)
            pygame.draw.rect(panel_surf, (32, 118, 72), send_loc, border_radius=4)
            pygame.draw.rect(panel_surf, (85, 225, 140), send_loc, 1, border_radius=4)
            s_lbl = self.font_sm_bold.render("Send", True, (255, 255, 255))
            panel_surf.blit(s_lbl, (send_x + (send_w - s_lbl.get_width()) // 2, bot_y + 4))
            self.chat_btn_rects["send"] = pygame.Rect(px + send_x, py + bot_y + 2, send_w, 20)

            inp_w = max(60, send_x - bx_left - 4)
            inp_loc = pygame.Rect(bx_left, bot_y + 2, inp_w, 20)
            msg_act = (self.chat_active_field == "message")
            pygame.draw.rect(panel_surf, (12, 16, 24), inp_loc, border_radius=4)
            pygame.draw.rect(panel_surf, (80, 230, 255) if msg_act else (65, 85, 110), inp_loc, 2 if msg_act else 1, border_radius=4)
            if self.chat_input_buffer or msg_act:
                max_inp_chars = max(8, (inp_w - 12) // 7)
                disp_inp = self.chat_input_buffer[-max_inp_chars:] + ("|" if (msg_act and cursor_on) else "")
                panel_surf.blit(self.font_sm.render(disp_inp, True, (245, 250, 255)), (inp_loc.x + 6, inp_loc.y + 3))
            else:
                ph = "Type message (@name, **bold**, [red]..."
                panel_surf.blit(self.font_sm_thin.render(ph[:max(8, (inp_w - 12) // 7)], True, (110, 125, 145)), (inp_loc.x + 6, inp_loc.y + 3))
            self.chat_btn_rects["input_message"] = pygame.Rect(px + inp_loc.x, py + inp_loc.y, inp_loc.width, inp_loc.height)

            self._draw_panel_resize_grip(panel_surf, chat_panel.get("id", "SYS_CHAT"), px, py)
            self.screen.blit(panel_surf, (px, py))

        # 5. EMP CONVERSATION TRACKER PANEL
        self.emp_panel_rect = pygame.Rect(0, 0, 0, 0)
        self.emp_panel_btn_rects = {}
        self.emp_panel_sort_rects = []
        self.emp_panel_row_rects = []
        self.emp_panel_del_rects = []
        self.emp_panel_col_dividers = []
        self.emp_panel_cell_rects = []
        self.hovered_emp_row = None
        self.hovered_emp_row_rect = None
        self.hovered_emp_matches = []
        self.hovered_emp_any_row = None
        self.hovered_emp_any_rect = None
        emp_panel = state.get("emp_panel")
        if emp_panel and isinstance(emp_panel, dict):
            lx, ly = self.get_elem_logical_pos(emp_panel)
            px, py = self.logical_to_screen(lx, ly)
            base_w, base_h = self.get_panel_base_size("emp_panel", emp_panel)
            w, h = max(360, int(base_w * self.zoom)), max(110, int(base_h * self.zoom))
            self.emp_panel_rect = pygame.Rect(px, py, w, h)

            panel_surf = pygame.Surface((w, h), pygame.SRCALPHA)
            panel_surf.fill(COLOR_HUD_BG)
            ep_id = emp_panel.get("id", "SYS_EMP_PANEL")
            border_col = COLOR_SELECT_RING if self.selected_id == ep_id else COLOR_HUD_BORDER
            pygame.draw.rect(panel_surf, border_col, (0, 0, w, h), 2, border_radius=6)

            tracking_on = bool(emp_panel.get("tracking_enabled", True))
            raw_entries = list(emp_panel.get("entries") or [])
            entries = sort_emp_rows(
                raw_entries,
                sort_col=getattr(self, "emp_sort_col", "recent"),
                sort_desc=getattr(self, "emp_sort_desc", True),
                msg_names=getattr(self, "emp_msg_names", None),
            )
            tot_convs = int(emp_panel.get("total_conversations", len(entries)) or 0)
            pkts_rx = int(emp_panel.get("packets_received", 0) or 0)
            fade_max = max(5.0, float(emp_panel.get("fade_timeout_sec", 300.0) or 300.0))

            row_h = 19
            avail_rows = max(1, (h - 54) // row_h)
            total_items = len(entries)
            self.emp_avail_rows = avail_rows
            self.emp_total_items = total_items
            max_scroll = max(0, total_items - avail_rows)
            self.emp_scroll_offset = max(0, min(max_scroll, self.emp_scroll_offset))

            raw_lbl = self.get_elem_label(emp_panel) if emp_panel.get("label") else ""
            lbl_str = f" | {raw_lbl}" if raw_lbl and raw_lbl.upper() not in ("EMP TRACKER", "EMP MONITOR") else ""
            curr_page = (self.emp_scroll_offset // avail_rows) + 1 if avail_rows > 0 else 1
            total_pages = max(1, (total_items + avail_rows - 1) // avail_rows) if avail_rows > 0 else 1
            pg_suffix = f" Pg {curr_page}/{total_pages}" if total_items > avail_rows else ""
            if tracking_on:
                hdr_txt = f"EMP TRACKER{lbl_str}  [{tot_convs} Links | {pkts_rx} Pkts{pg_suffix}]"
                hdr_col = (90, 225, 255)
            else:
                hdr_txt = f"EMP TRACKER{lbl_str}  [DISABLED]"
                hdr_col = (180, 140, 110)

            # Right-aligned scroll + Recent sort buttons matching Train Board & Packet Scroller
            m_pos = pygame.mouse.get_pos()
            bx_cur = w - 8
            hdr_btns: List[Tuple[str, str, bool]] = []
            if total_items > avail_rows:
                hdr_btns.extend([
                    ("pgdn", "PgDn>", self.emp_scroll_offset < max_scroll),
                    ("pgup", "<PgUp", self.emp_scroll_offset > 0),
                    ("top", "Top", self.emp_scroll_offset > 0),
                ])
            rec_active = (getattr(self, "emp_sort_col", "recent") == "recent")
            rec_desc = getattr(self, "emp_sort_desc", True)
            rec_lbl = ("Recent v" if rec_desc else "Recent ^") if rec_active else "Recent"
            hdr_btns.append(("recent", rec_lbl, rec_active))
            for b_key, b_lbl, is_active in hdr_btns:
                ts_b = self.font_sm_bold.render(
                    b_lbl,
                    True,
                    (255, 235, 130) if (b_key == "recent" and is_active) else (235, 245, 255),
                )
                bw_btn = ts_b.get_width() + 10
                bx_cur -= bw_btn
                if bx_cur < 185:
                    break
                local_r = pygame.Rect(bx_cur, 5, bw_btn, 19)
                scr_r = pygame.Rect(px + bx_cur, py + 5, bw_btn, 19)
                is_hov = scr_r.collidepoint(m_pos)
                if b_key == "recent" and is_active:
                    bg_b = (42, 92, 132)
                    border_b = (255, 210, 75)
                elif is_active or is_hov:
                    bg_b = (20, 85, 125)
                    border_b = (0, 210, 255)
                else:
                    bg_b = (32, 42, 58)
                    border_b = COLOR_HUD_BORDER
                pygame.draw.rect(panel_surf, bg_b, local_r, border_radius=4)
                pygame.draw.rect(panel_surf, border_b, local_r, 1, border_radius=4)
                panel_surf.blit(ts_b, (bx_cur + 5, 7))
                self.emp_panel_btn_rects[b_key] = scr_r
                bx_cur -= 4

            panel_surf.blit(self.font_md.render(hdr_txt, True, hdr_col), (10, 7))

            # Sortable & resizable column headers
            col_y = 28
            self.emp_col_resize_elem_id = ep_id
            if not getattr(self, "emp_col_widths", None):
                self.emp_col_widths = self.prefs.get_emp_col_widths(ep_id)
            sb_pad = 12 if total_items > avail_rows else 6
            del_w = 20
            right_reserved = (108 + del_w + sb_pad) if w >= 480 else (del_w + sb_pad)
            avail_cols_w = max(180, w - 16 - right_reserved)
            self.emp_col_resize_max_w = max(140, avail_cols_w - 130)

            def_msg_w = 170 if w >= 480 else 120
            def_link_w = 172 if w >= 480 else max(80, avail_cols_w - def_msg_w - 10)
            min_sum_reserve = 54 if w >= 420 else 0
            msg_max = max(70, avail_cols_w - 85 - min_sum_reserve - 12)
            msg_w = max(70, min(msg_max, int(self.emp_col_widths.get("msg") or def_msg_w)))
            link_x = 10 + msg_w + 6
            link_max = max(85, avail_cols_w - msg_w - min_sum_reserve - 12)
            link_w = max(85, min(link_max, int(self.emp_col_widths.get("link") or def_link_w)))
            sum_x = link_x + link_w + 6
            del_x = w - 20 - sb_pad
            rssi_x = w - 128 - sb_pad
            cnt_x = w - 68 - sb_pad
            sum_w = max(40, (rssi_x if w >= 480 else del_x) - sum_x - 6)

            emp_cols: List[Tuple[int, int, str, str]] = [
                (10, msg_w, "MSG", "msg"),
                (link_x, link_w, "FROM -> TO", "link"),
            ]
            if w >= 420 and sum_w >= 48:
                emp_cols.append((sum_x, sum_w, "SUMMARY", "summary"))
            if w >= 480:
                emp_cols.append((rssi_x, 54, "RSSI", "rssi"))
                emp_cols.append((cnt_x, 40, "CNT", "cnt"))

            cur_sort_col = getattr(self, "emp_sort_col", "recent")
            cur_sort_desc = getattr(self, "emp_sort_desc", True)
            prev_hdr_clip = panel_surf.get_clip()
            for cx, cw, clbl, sort_k in emp_cols:
                is_sorted = (cur_sort_col == sort_k)
                arrow = (" v" if cur_sort_desc else " ^") if is_sorted else ""
                disp_hdr = f"{clbl}{arrow}"
                hdr_scr_rect = pygame.Rect(px + cx - 2, py + col_y - 2, max(20, cw - 3), 16)
                is_hdr_hov = hdr_scr_rect.collidepoint(m_pos)
                self.emp_panel_sort_rects.append((hdr_scr_rect, sort_k))
                if is_sorted:
                    pygame.draw.rect(panel_surf, (28, 66, 98), (cx - 2, col_y - 2, max(20, cw), 16), border_radius=3)
                    hdr_c = (255, 225, 95)
                elif is_hdr_hov:
                    pygame.draw.rect(panel_surf, (24, 46, 70), (cx - 2, col_y - 2, max(20, cw), 16), border_radius=3)
                    hdr_c = (120, 230, 255)
                else:
                    hdr_c = (150, 175, 210)
                panel_surf.set_clip(pygame.Rect(cx - 2, col_y - 2, max(20, cw), 16))
                panel_surf.blit(self.font_sm_bold.render(disp_hdr, True, hdr_c), (cx, col_y))
                panel_surf.set_clip(prev_hdr_clip)

            # Resizable vertical dividers after MSG and FROM -> TO headers
            divider_specs = [
                ("msg", 10 + msg_w + 3, msg_w),
                ("link", link_x + link_w + 3, link_w),
            ]
            for div_key, div_x, div_cur_w in divider_specs:
                if div_x >= w - 16:
                    continue
                div_scr_rect = pygame.Rect(px + div_x - 5, py + col_y - 2, 10, 18)
                self.emp_panel_col_dividers.append((div_scr_rect, div_key, div_cur_w))
                is_div_active = (getattr(self, "emp_col_resizing_key", None) == div_key) or div_scr_rect.collidepoint(m_pos)
                div_col = (110, 235, 255) if is_div_active else (70, 95, 130)
                pygame.draw.line(panel_surf, div_col, (div_x, col_y - 1), (div_x, col_y + 14), 2 if is_div_active else 1)
                if is_div_active:
                    pygame.draw.line(panel_surf, (45, 115, 150), (div_x, 47), (div_x, h - 8), 1)
            pygame.draw.line(panel_surf, (55, 75, 105), (10, 46), (w - 10, 46), 1)

            if not entries:
                empty_msg = "EMP tracking disabled (`emp on` in engine to enable)" if not tracking_on else "Listening for tracked Class D EMP conversations..."
                panel_surf.blit(self.font_sm.render(empty_msg, True, COLOR_TEXT_DIM), (12, 56))
            else:
                now_ts = time.time()
                tier_colors = {
                    "red": (255, 72, 72),
                    "cyan": (55, 225, 240),
                    "blue": (95, 170, 255),
                    "normal": (195, 205, 220),
                }
                emp_names_map = getattr(self, "emp_msg_names", None) or {}
                vis_entries = entries[self.emp_scroll_offset: self.emp_scroll_offset + avail_rows]
                prev_row_clip = panel_surf.get_clip()

                def _blit_emp_cell(col_x: int, col_w: int, c_key: str, col_k: str, f_obj, text_val: str, col_rgb):
                    cw_eff = max(12, int(col_w))
                    txt_surf = f_obj.render(text_val, True, col_rgb)
                    max_hx = max(0, txt_surf.get_width() - cw_eff + 6)
                    cur_hx = max(0, min(max_hx, int(self.emp_cell_hscroll.get((c_key, col_k), 0) or 0)))
                    if cur_hx > 0:
                        self.emp_cell_hscroll[(c_key, col_k)] = cur_hx
                    cell_scr = pygame.Rect(px + col_x, py + ry - 1, cw_eff, row_h)
                    self.emp_panel_cell_rects.append((cell_scr, c_key, col_k, max_hx))
                    panel_surf.set_clip(pygame.Rect(col_x, ry - 1, cw_eff, row_h))
                    panel_surf.blit(txt_surf, (col_x - cur_hx, ry))
                    panel_surf.set_clip(prev_row_clip)
                    if max_hx > 0:
                        if cur_hx > 0:
                            panel_surf.blit(self.font_sm_bold.render("<", True, (255, 220, 95)), (col_x - 2, ry))
                        if cur_hx < max_hx:
                            panel_surf.blit(self.font_sm_bold.render(">", True, (120, 225, 255)), (col_x + cw_eff - 6, ry))

                elements_map = state.get("elements") or {}
                for idx, entry in enumerate(vis_entries):
                    ry = 50 + idx * row_h
                    row_local_rect = pygame.Rect(6, ry - 1, w - 18, row_h)
                    row_scr_rect = pygame.Rect(px + 6, py + ry - 1, w - 18, row_h)
                    corr_matches = find_correlated_elements_for_emp(entry, elements_map)
                    eff_lat, eff_lon, corr_eid, corr_el = resolve_emp_row_gps(entry, corr_matches)
                    is_correlated = bool(corr_matches)
                    has_gps = eff_lat is not None and eff_lon is not None

                    row_entry = dict(entry)
                    has_emp_gps = entry.get("lat") is not None and entry.get("lon") is not None
                    row_entry["gps_from_emp"] = has_emp_gps
                    if eff_lat is not None and eff_lon is not None:
                        row_entry["lat"] = eff_lat
                        row_entry["lon"] = eff_lon
                    if corr_eid:
                        row_entry["correlated_elem_id"] = corr_eid
                    self.emp_panel_row_rects.append((row_scr_rect, row_entry))

                    conv_k = str(entry.get("conv_key") or f"{entry.get('src', '?')}->{entry.get('dst', '?')}")
                    del_btn_scr = pygame.Rect(px + del_x, py + ry, 16, 15)
                    self.emp_panel_del_rects.append((del_btn_scr, conv_k))
                    is_del_hov = del_btn_scr.collidepoint(m_pos)

                    is_row_hov = row_scr_rect.collidepoint(m_pos) and not is_del_hov
                    if is_row_hov:
                        self.hovered_emp_any_row = row_entry
                        self.hovered_emp_any_rect = row_scr_rect
                        if is_correlated:
                            self.hovered_emp_row = row_entry
                            self.hovered_emp_row_rect = row_scr_rect
                            self.hovered_emp_matches = corr_matches
                        if int(entry.get("history_count", 0) or 0) > 1 or int(entry.get("packet_count", 0) or 0) > 1:
                            self._request_emp_history_async(
                                conv_k,
                                packet_count=int(entry.get("packet_count", 0) or 0),
                            )

                    is_row_map_sel = bool(
                        has_gps
                        and self.map_selected_conv_key
                        and self.map_selected_conv_key == entry.get("conv_key")
                    )
                    is_row_hist_sel = bool(
                        self.emp_history_conv_key
                        and self.emp_history_conv_key == entry.get("conv_key")
                    )
                    if is_row_map_sel or is_row_hist_sel:
                        fill_sel = (74, 24, 58, 190) if is_correlated else (24, 72, 92, 180)
                        ring_sel = (255, 110, 205) if is_correlated else (0, 225, 255)
                        pygame.draw.rect(panel_surf, fill_sel, row_local_rect, border_radius=3)
                        pygame.draw.rect(panel_surf, ring_sel, row_local_rect, 1, border_radius=3)
                    elif is_row_hov and is_correlated:
                        pygame.draw.rect(panel_surf, (68, 26, 56, 170), row_local_rect, border_radius=3)
                        pygame.draw.rect(panel_surf, (255, 110, 205), row_local_rect, 1, border_radius=3)
                    elif is_row_hov and has_gps:
                        pygame.draw.rect(panel_surf, (30, 58, 78, 150), row_local_rect, border_radius=3)

                    tier = str(entry.get("tier", "normal")).lower()
                    is_persistent = bool(entry.get("persistent", tier in ("red", "cyan", "blue")))
                    base_col = (255, 110, 205) if is_correlated else tier_colors.get(tier, (195, 205, 220))
                    last_seen = float(entry.get("last_seen", 0.0) or 0.0)
                    age_sec = max(0.0, now_ts - last_seen) if last_seen > 0.0 else float(entry.get("age_sec", fade_max) or fade_max)
                    row_col = base_col if is_persistent else fade_rgb_by_age(base_col, age_sec, fade_max)

                    del_col = (255, 80, 80) if is_del_hov else ((210, 110, 115) if is_persistent else (155, 85, 90))
                    del_surf = self.font_sm_bold.render("x", True, del_col)
                    panel_surf.blit(del_surf, (del_x + (16 - del_surf.get_width()) // 2, ry + (15 - del_surf.get_height()) // 2))

                    emsg_str = str(entry.get("emsg_id", "") or "").strip()
                    local_desc = str(emp_names_map.get(emsg_str) or "").strip() if emsg_str else ""
                    entry_desc = str(entry.get("emsg_name") or "").strip()
                    desc_txt = local_desc if local_desc else entry_desc
                    if desc_txt and desc_txt != emsg_str and desc_txt != f"EMP {emsg_str}":
                        msg_cell = f"E{emsg_str} {desc_txt}" if emsg_str else desc_txt
                    else:
                        msg_cell = f"E{emsg_str}" if emsg_str else "EMP"

                    conv_k = str(entry.get("conv_key") or f"{entry.get('src', '?')}->{entry.get('dst', '?')}")
                    pair_txt = f"{entry.get('src', '?')} -> {entry.get('dst', '?')}"
                    info_txt = str(entry.get("summary") or desc_txt or "")
                    loco_id = entry.get("loco_id")
                    if loco_id and str(loco_id) not in pair_txt:
                        info_txt = f"[{loco_id}] {info_txt}".strip()
                    if is_correlated and corr_eid:
                        corr_lbl = str((corr_el or {}).get("label") or corr_eid).strip()
                        if corr_lbl and corr_lbl not in info_txt:
                            info_txt = f"@{corr_lbl} | {info_txt}".strip(" |")
                    if has_gps and not info_txt.startswith("[GPS]"):
                        info_txt = f"[GPS] {info_txt}".strip()

                    _blit_emp_cell(10, msg_w, conv_k, "msg", self.font_sm_bold, msg_cell, row_col)
                    _blit_emp_cell(link_x, link_w, conv_k, "link", self.font_sm, pair_txt, row_col)
                    if w >= 420 and sum_w >= 48:
                        _blit_emp_cell(sum_x, sum_w, conv_k, "summary", self.font_sm, info_txt, row_col)
                    if w >= 480:
                        lrssi = entry.get("last_rssi")
                        rssi_txt = f"{int(round(float(lrssi)))}dB" if lrssi is not None else "--"
                        cnt_txt = str(int(entry.get("packet_count", 1) or 1))
                        panel_surf.blit(self.font_sm.render(rssi_txt[:6], True, row_col), (rssi_x, ry))
                        panel_surf.blit(self.font_sm.render(cnt_txt[:5], True, row_col), (cnt_x, ry))

                # Right-edge scrollbar track + thumb when scrollable
                if total_items > avail_rows:
                    sb_x = w - 9
                    sb_y = 50
                    sb_h = max(20, avail_rows * row_h - 2)
                    pygame.draw.rect(panel_surf, (30, 38, 52), (sb_x, sb_y, 5, sb_h), border_radius=2)
                    thumb_h = max(14, int(sb_h * (avail_rows / float(total_items))))
                    travel = max(1, sb_h - thumb_h)
                    thumb_y = sb_y + int(travel * (self.emp_scroll_offset / float(max(1, max_scroll))))
                    pygame.draw.rect(panel_surf, (80, 175, 225), (sb_x, thumb_y, 5, thumb_h), border_radius=2)

            self._draw_panel_resize_grip(panel_surf, ep_id, px, py)
            self.screen.blit(panel_surf, (px, py))

    def draw_hovered_train_locator(self, state: dict):
        """Draws visual indicators on the layout canvas to pinpoint where the train is when hovering over its row in Train Scroller."""
        if not self.hovered_train or not isinstance(state, dict):
            return
        if self.train_assign_active or self.show_coverage_map or self.obs_sig_modal_active or self.obs_train_modal_active:
            return

        trn = self.hovered_train
        elements = state.get("elements", {})
        if not elements:
            return

        # 1. Resolve target element id
        target_id = trn.get("current_element_id")
        if not target_id or target_id not in elements:
            target_id = trn.get("last_element_id")
        if not target_id or target_id not in elements:
            loc_str = str(trn.get("last_location", "")).strip()
            cand = loc_str.split()[0] if loc_str else ""
            if cand in elements:
                target_id = cand
        if not target_id or target_id not in elements:
            target_id = trn.get("current_signal_id")
        if not target_id or target_id not in elements:
            target_id = trn.get("initial_signal_id")
        if not target_id or target_id not in elements:
            for pid in trn.get("path_element_ids", []):
                if pid in elements:
                    target_id = pid
                    break

        if not target_id or target_id not in elements:
            # For standalone RF trains (HOT/EOT, DPU, HOT/EOT/DPU, EMP) without a layout track element,
            # render a floating RF telemetry card next to the hovered Train Scroller row.
            if trn.get("is_rf_train") and self.hovered_train_rect:
                rr = self.hovered_train_rect
                src_lbl = str(trn.get("train_source") or "HOT/EOT/DPU")
                disp_name = trn.get("assigned_name") or trn.get("train_name", "RF-TRN")
                rssi_a = trn.get("rssi_avg")
                sig_s = f"{rssi_a:.1f} dBFS" if rssi_a is not None else "N/A"
                trd_s = f"{trn.get('rssi_trend_label', '---')} ({trn.get('rssi_delta_db', 0.0):+.1f}dB)" if rssi_a is not None else "---"
                psi_s = f"{trn['psi']} PSI" if trn.get("psi") is not None else "---"
                mot_s = str(trn.get("motion") or "---")
                lgt_s = str(trn.get("light_str") or "---")
                age_s = max(0.0, time.time() - float(trn.get("last_packet_ts") or trn.get("updated_ts") or time.time()))
                rem_s = max(0.0, float(trn.get("rf_timeout_sec") or RF_TRAIN_TIMEOUT_SEC) - age_s)
                lines = [
                    f"{disp_name}  [{src_lbl}]  (Click to rename, [x] to delete)",
                    f"SIG: {sig_s} {trd_s} | BP: {psi_s} | MOT: {mot_s} | LGT: {lgt_s}",
                ]
                extra = []
                if trn.get("loco_id"):
                    if trn.get("loco_rr"):
                        extra.append(f"RR:{trn['loco_rr']}")
                    if trn.get("loco_channel"):
                        extra.append(f"Ch:{trn['loco_channel']}")
                    f_c = int(trn.get("loco_from_count", 0))
                    t_c = int(trn.get("loco_to_count", 0))
                    if f_c or t_c:
                        extra.append(f"TX:{f_c}/TO:{t_c}")
                    if trn.get("loco_raw"):
                        extra.append(f"Addr:{trn['loco_raw']}")
                    if trn.get("loco_peer_addr"):
                        extra.append(f"Peer:{trn['loco_peer_addr']}")
                    if trn.get("loco_ptc_src") or trn.get("loco_ptc_dst"):
                        extra.append(f"PTC:{trn.get('loco_ptc_src', '?')}->{trn.get('loco_ptc_dst', '?')}")
                if trn.get("eot_unit_id") is not None:
                    extra.append(f"EOT:#{int(trn['eot_unit_id']):05d}")
                if trn.get("hot_seen"):
                    extra.append(f"HOT:{trn.get('hot_cmd') or 'RX'}")
                if trn.get("dpu_trid") is not None and trn.get("dpu_trid") != 0:
                    extra.append(f"DPU Tr:{trn['dpu_trid']}")
                if trn.get("dpu_addrs"):
                    extra.append(f"ADDR:{','.join(str(a) for a in trn['dpu_addrs'][:3])}")
                if trn.get("dpu_power"):
                    extra.append(f"Pwr:{trn['dpu_power']} {trn.get('dpu_rev') or ''}".strip())
                if trn.get("dpu_alarms"):
                    extra.append(f"ALARM:{','.join(trn['dpu_alarms'])}")
                extra.append(f"LastRX:{int(age_s)}s (Exp:{int(rem_s//60)}m{int(rem_s%60):02d}s)")
                lines.append(" | ".join(extra))

                surfs = [self.font_sm_bold.render(lines[0], True, (255, 255, 255))] + [
                    self.font_sm_thin.render(ln, True, (190, 235, 255)) for ln in lines[1:]
                ]
                bw = max(s.get_width() for s in surfs) + 20
                bh = sum(s.get_height() + 3 for s in surfs) + 14
                bx = max(10, min(self.width - bw - 10, rr.left))
                by = rr.bottom + 6 if (rr.bottom + bh + 12 < self.height) else max(35, rr.top - bh - 6)
                card = pygame.Surface((bw, bh), pygame.SRCALPHA)
                card.fill((14, 22, 34, 238))
                pygame.draw.rect(card, (75, 230, 195, 235), (0, 0, bw, bh), 2, border_radius=6)
                cy = 7
                for s in surfs:
                    card.blit(s, (10, cy))
                    cy += s.get_height() + 3
                self.screen.blit(card, (bx, by))
            return

        target_el = elements[target_id]
        lx, ly = self.get_elem_logical_pos(target_el)
        sx, sy = self.logical_to_screen(lx, ly)

        st = trn.get("status", "Confirmed")
        is_dimmed = trn.get("is_dimmed", False)
        now = time.time()
        pulse = (now * 2.5) % 1.0

        if is_dimmed:
            theme_rgb = (165, 175, 190)
            badge_bg = (30, 35, 45, 225)
        elif st == "Potential":
            theme_rgb = (255, 210, 60)
            badge_bg = (50, 42, 12, 230)
        elif st == "Inferred":
            theme_rgb = (70, 210, 255)
            badge_bg = (14, 38, 58, 230)
        else:
            theme_rgb = (50, 255, 160)
            badge_bg = (12, 48, 32, 230)

        overlay_surf = pygame.Surface((self.width, self.height), pygame.SRCALPHA)

        # Check if train is off-screen
        is_offscreen = (sx < 25 or sx > self.width - 25 or sy < 35 or sy > self.height - 35)

        if is_offscreen:
            csx = max(40, min(self.width - 40, sx))
            csy = max(60, min(self.height - 60, sy))

            # Leader line towards edge
            if self.hovered_train_rect:
                rr = self.hovered_train_rect
                ax = rr.left if csx < rr.left else (rr.right if csx > rr.right else rr.centerx)
                ay = rr.centery
                pygame.draw.line(overlay_surf, (*theme_rgb, 60), (ax, ay), (csx, csy), 3)
                pygame.draw.line(overlay_surf, (255, 255, 255, 170), (ax, ay), (csx, csy), 1)
                pygame.draw.circle(overlay_surf, (*theme_rgb, 230), (ax, ay), 4)

            # Draw edge beacon & pointing triangle towards (sx, sy)
            angle = math.atan2(sy - csy, sx - csx)
            arr_len = 16
            tip_x = csx + math.cos(angle) * arr_len
            tip_y = csy + math.sin(angle) * arr_len
            p1_x = csx + math.cos(angle + 2.5) * (arr_len * 0.7)
            p1_y = csy + math.sin(angle + 2.5) * (arr_len * 0.7)
            p2_x = csx + math.cos(angle - 2.5) * (arr_len * 0.7)
            p2_y = csy + math.sin(angle - 2.5) * (arr_len * 0.7)
            pygame.draw.polygon(overlay_surf, (*theme_rgb, 240), [(tip_x, tip_y), (p1_x, p1_y), (p2_x, p2_y)])

            disp_tname = trn.get("assigned_name") or trn.get("train_name", "TRN")
            tag_txt = f"{disp_tname} (OFF-SCREEN)"
            tag_surf = self.font_sm_bold.render(tag_txt, True, theme_rgb)
            tw, th = tag_surf.get_width() + 14, tag_surf.get_height() + 8
            tx = max(10, min(self.width - tw - 10, csx - tw // 2))
            ty = max(35, min(self.height - th - 35, csy - th - 10))
            pygame.draw.rect(overlay_surf, badge_bg, (tx, ty, tw, th), border_radius=4)
            pygame.draw.rect(overlay_surf, (*theme_rgb, 220), (tx, ty, tw, th), 1, border_radius=4)
            overlay_surf.blit(tag_surf, (tx + 7, ty + 4))

            self.screen.blit(overlay_surf, (0, 0))
            return

        # On-screen highlighting:
        # A. Highlight path elements if available
        path_ids = trn.get("path_element_ids", [])
        if path_ids:
            for pid in path_ids:
                if pid != target_id and pid in elements:
                    pel = elements[pid]
                    plx, ply = self.get_elem_logical_pos(pel)
                    psx, psy = self.logical_to_screen(plx, ply)
                    p_rad = max(4, int(6 * self.zoom))
                    pygame.draw.circle(overlay_surf, (*theme_rgb, 60), (psx, psy), p_rad + 3)
                    pygame.draw.circle(overlay_surf, (*theme_rgb, 120), (psx, psy), p_rad, 2)

        # B. Highlight entire track bar(s) occupied by this train (single or multi-block continuous span)
        hl_track_ids = [oid for oid in (trn.get("occupied_elements") or []) if oid in elements]
        if target_id not in hl_track_ids:
            hl_track_ids.append(target_id)
        for h_id in hl_track_ids:
            h_el = elements.get(h_id)
            if h_el and h_el.get("elem_type") == "track":
                p0, p1 = self._get_track_endpoints_logical(h_el)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                bar_w = max(4, int(6 * self.zoom))
                pygame.draw.line(overlay_surf, (*theme_rgb, 70), s0, s1, bar_w + 12)
                pygame.draw.line(overlay_surf, (*theme_rgb, 140), s0, s1, bar_w + 6)
                pygame.draw.line(overlay_surf, (255, 255, 255, 230), s0, s1, bar_w + 2)

        # C. Pulsating radar reticle at (sx, sy)
        base_r = max(10, int(15 * self.zoom))
        ping_r = base_r + int(24 * pulse * self.zoom)
        ping_alpha = max(0, int(220 * (1.0 - pulse)))
        pygame.draw.circle(overlay_surf, (*theme_rgb, ping_alpha), (sx, sy), ping_r, 2)

        pygame.draw.circle(overlay_surf, (*theme_rgb, 80), (sx, sy), base_r + 4)
        pygame.draw.circle(overlay_surf, (*theme_rgb, 240), (sx, sy), base_r + 1, 2)
        pygame.draw.circle(overlay_surf, (255, 255, 255, 230), (sx, sy), max(2, int(3 * self.zoom)))

        # Reticle crosshair ticks
        tick_len = max(5, int(8 * self.zoom))
        gap = base_r + 3
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx, sy - gap - tick_len), (sx, sy - gap), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx, sy + gap), (sx, sy + gap + tick_len), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx - gap - tick_len, sy), (sx - gap, sy), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx + gap, sy), (sx + gap + tick_len, sy), 2)

        # D. Leader guide line from train scroller row to target element
        if self.hovered_train_rect:
            rr = self.hovered_train_rect
            if sx < rr.left:
                ax, ay = rr.left, rr.centery
            elif sx > rr.right:
                ax, ay = rr.right, rr.centery
            else:
                ax, ay = rr.centerx, rr.top if sy < rr.top else rr.bottom

            pygame.draw.line(overlay_surf, (*theme_rgb, 60), (ax, ay), (sx, sy), 3)
            pygame.draw.line(overlay_surf, (255, 255, 255, 170), (ax, ay), (sx, sy), 1)
            pygame.draw.circle(overlay_surf, (*theme_rgb, 230), (ax, ay), 4)

        # E. Callout Box / Banner near (sx, sy)
        disp_name = trn.get("assigned_name") or trn.get("train_name", "TRN")
        if trn.get("assigned_id"):
            disp_name = f"{disp_name} (#{trn['assigned_id']})"
        spd_val = trn.get("speed_mph")
        spd_str = f"{spd_val:.1f} MPH" if spd_val is not None else trn.get("speed_str", "Unk.")
        dir_str = str(trn.get("direction") or "")
        loc_str = str(trn.get("last_location") or target_id)
        rx_tag = " [● RX ACTIVE]" if trn.get("is_receiving_packets") else ""
        dim_str = " (DIMMED/TIMEOUT)" if is_dimmed else ""

        line1 = f"TRAIN: {disp_name}{rx_tag}{dim_str}"
        line2 = f"STATUS: {st.upper()} | SPEED: {spd_str} {dir_str} | AT: {loc_str}"

        surf1 = self.font_sm_bold.render(line1, True, (255, 255, 255))
        surf2 = self.font_sm_thin.render(line2, True, theme_rgb)

        box_w = max(surf1.get_width(), surf2.get_width()) + 20
        box_h = surf1.get_height() + surf2.get_height() + 14

        box_x = sx - box_w // 2
        box_y = sy - base_r - box_h - 12
        if box_y < 40:
            box_y = sy + base_r + 14
        box_x = max(10, min(self.width - box_w - 10, box_x))
        box_y = max(35, min(self.height - box_h - 35, box_y))

        pygame.draw.rect(overlay_surf, badge_bg, (box_x, box_y, box_w, box_h), border_radius=6)
        pygame.draw.rect(overlay_surf, (*theme_rgb, 240), (box_x, box_y, box_w, box_h), 2, border_radius=6)
        pygame.draw.rect(overlay_surf, (255, 255, 255, 120), (box_x + 1, box_y + 1, box_w - 2, box_h - 2), 1, border_radius=5)

        overlay_surf.blit(surf1, (box_x + 10, box_y + 6))
        overlay_surf.blit(surf2, (box_x + 10, box_y + 8 + surf1.get_height()))

        if box_y < sy:
            ptr_pts = [(sx, sy - base_r - 2), (sx - 6, box_y + box_h), (sx + 6, box_y + box_h)]
        else:
            ptr_pts = [(sx, sy + base_r + 2), (sx - 6, box_y), (sx + 6, box_y)]
        pygame.draw.polygon(overlay_surf, (*theme_rgb, 240), ptr_pts)

        self.screen.blit(overlay_surf, (0, 0))

    def _find_layout_elements_for_wiu(self, wid: Any, elements: dict) -> List[Tuple[str, dict]]:
        if wid is None or not elements:
            return []
        matches = []
        wid_str = str(wid).strip().lower()
        wid_int = None
        try:
            wid_int = int(wid)
        except (ValueError, TypeError):
            pass

        for eid, el in elements.items():
            if not isinstance(el, dict):
                continue
            matched = False
            # Check wiu_id
            w = el.get("wiu_id")
            if w is not None:
                if wid_int is not None:
                    try:
                        if int(w) == wid_int:
                            matched = True
                    except (ValueError, TypeError):
                        pass
                if not matched and str(w).strip().lower() == wid_str:
                    matched = True

            # Check radio_id / radioid
            if not matched:
                r = el.get("radio_id", el.get("radioid"))
                if r is not None:
                    if wid_int is not None:
                        try:
                            if int(r) == wid_int:
                                matched = True
                        except (ValueError, TypeError):
                            pass
                    if not matched and str(r).strip().lower() == wid_str:
                        matched = True

            # Check ctc_id (single substring, comma-separated multi-RR list, or r"regex")
            if not matched:
                el_ctc = el.get("ctc_id")
                if el_ctc and ctc_id_matches(el_ctc, str(wid)):
                    matched = True

            # Check direct element id
            if not matched and str(eid).strip().lower() == wid_str:
                matched = True

            if matched:
                matches.append((eid, el))

        # Sort matches so primary elements come first: base > signal > turnout > track > display
        prio_map = {"base": 0, "signal": 1, "turnout": 2, "track": 3, "crossing": 4}
        matches.sort(key=lambda item: prio_map.get(item[1].get("elem_type", ""), 99))
        return matches

    def _draw_canvas_element_locator(
        self,
        matches: List[Tuple[str, dict]],
        row_rect: Optional[pygame.Rect],
        theme_rgb: Tuple[int, int, int],
        badge_bg: Tuple[int, int, int, int],
        offscreen_tag: str,
        line1: str,
        line2: str,
        line3: str,
    ):
        """Shared locator overlay: highlights matched elements, radar reticle, guide line & banner."""
        if not matches:
            return
        primary_id, primary_el = matches[0]
        lx, ly = self.get_elem_logical_pos(primary_el)
        sx, sy = self.logical_to_screen(lx, ly)

        now = time.time()
        pulse = (now * 2.5) % 1.0
        overlay_surf = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
        is_offscreen = (sx < 25 or sx > self.width - 25 or sy < 35 or sy > self.height - 35)

        if is_offscreen:
            csx = max(40, min(self.width - 40, sx))
            csy = max(60, min(self.height - 60, sy))
            if row_rect is not None:
                ax = row_rect.left if csx < row_rect.left else (row_rect.right if csx > row_rect.right else row_rect.centerx)
                ay = row_rect.centery
                pygame.draw.line(overlay_surf, (*theme_rgb, 60), (ax, ay), (csx, csy), 3)
                pygame.draw.line(overlay_surf, (255, 255, 255, 170), (ax, ay), (csx, csy), 1)
                pygame.draw.circle(overlay_surf, (*theme_rgb, 230), (ax, ay), 4)

            angle = math.atan2(sy - csy, sx - csx)
            arr_len = 16
            tip_x = csx + math.cos(angle) * arr_len
            tip_y = csy + math.sin(angle) * arr_len
            p1_x = csx + math.cos(angle + 2.5) * (arr_len * 0.7)
            p1_y = csy + math.sin(angle + 2.5) * (arr_len * 0.7)
            p2_x = csx + math.cos(angle - 2.5) * (arr_len * 0.7)
            p2_y = csy + math.sin(angle - 2.5) * (arr_len * 0.7)
            pygame.draw.polygon(overlay_surf, (*theme_rgb, 240), [(tip_x, tip_y), (p1_x, p1_y), (p2_x, p2_y)])

            tag_surf = self.font_sm_bold.render(offscreen_tag, True, theme_rgb)
            tw, th = tag_surf.get_width() + 14, tag_surf.get_height() + 8
            tx = max(10, min(self.width - tw - 10, csx - tw // 2))
            ty = max(35, min(self.height - th - 35, csy - th - 10))
            pygame.draw.rect(overlay_surf, badge_bg, (tx, ty, tw, th), border_radius=4)
            pygame.draw.rect(overlay_surf, (*theme_rgb, 220), (tx, ty, tw, th), 1, border_radius=4)
            overlay_surf.blit(tag_surf, (tx + 7, ty + 4))
            self.screen.blit(overlay_surf, (0, 0))
            return

        for mid, mel in matches:
            if mid != primary_id:
                mlx, mly = self.get_elem_logical_pos(mel)
                msx, msy = self.logical_to_screen(mlx, mly)
                m_rad = max(4, int(6 * self.zoom))
                pygame.draw.circle(overlay_surf, (*theme_rgb, 60), (msx, msy), m_rad + 3)
                pygame.draw.circle(overlay_surf, (*theme_rgb, 140), (msx, msy), m_rad, 2)
            if mel.get("elem_type") == "track":
                p0, p1 = self._get_track_endpoints_logical(mel)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                bar_w = max(4, int(6 * self.zoom))
                pygame.draw.line(overlay_surf, (*theme_rgb, 70), s0, s1, bar_w + 10)
                pygame.draw.line(overlay_surf, (255, 255, 255, 200), s0, s1, bar_w + 2)

        base_r = max(10, int(15 * self.zoom))
        ping_r = base_r + int(24 * pulse * self.zoom)
        ping_alpha = max(0, int(220 * (1.0 - pulse)))
        pygame.draw.circle(overlay_surf, (*theme_rgb, ping_alpha), (sx, sy), ping_r, 2)
        pygame.draw.circle(overlay_surf, (*theme_rgb, 80), (sx, sy), base_r + 4)
        pygame.draw.circle(overlay_surf, (*theme_rgb, 240), (sx, sy), base_r + 1, 2)
        pygame.draw.circle(overlay_surf, (255, 255, 255, 230), (sx, sy), max(2, int(3 * self.zoom)))

        tick_len = max(5, int(8 * self.zoom))
        gap = base_r + 3
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx, sy - gap - tick_len), (sx, sy - gap), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx, sy + gap), (sx, sy + gap + tick_len), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx - gap - tick_len, sy), (sx - gap, sy), 2)
        pygame.draw.line(overlay_surf, (*theme_rgb, 220), (sx + gap, sy), (sx + gap + tick_len, sy), 2)

        if row_rect is not None:
            if sx < row_rect.left:
                ax, ay = row_rect.left, row_rect.centery
            elif sx > row_rect.right:
                ax, ay = row_rect.right, row_rect.centery
            else:
                ax, ay = row_rect.centerx, row_rect.top if sy < row_rect.top else row_rect.bottom
            pygame.draw.line(overlay_surf, (*theme_rgb, 60), (ax, ay), (sx, sy), 3)
            pygame.draw.line(overlay_surf, (255, 255, 255, 170), (ax, ay), (sx, sy), 1)
            pygame.draw.circle(overlay_surf, (*theme_rgb, 230), (ax, ay), 4)

        surf1 = self.font_sm_bold.render(line1, True, (255, 255, 255))
        surf2 = self.font_sm_thin.render(line2, True, theme_rgb)
        surf3 = self.font_sm_thin.render(line3, True, (235, 210, 245))
        box_w = max(surf1.get_width(), surf2.get_width(), surf3.get_width()) + 20
        box_h = surf1.get_height() + surf2.get_height() + surf3.get_height() + 16
        box_x = max(10, min(self.width - box_w - 10, sx - box_w // 2))
        box_y = sy - base_r - box_h - 12
        if box_y < 40:
            box_y = sy + base_r + 14
        box_y = max(35, min(self.height - box_h - 35, box_y))

        pygame.draw.rect(overlay_surf, badge_bg, (box_x, box_y, box_w, box_h), border_radius=6)
        pygame.draw.rect(overlay_surf, (*theme_rgb, 220), (box_x, box_y, box_w, box_h), 1, border_radius=6)
        overlay_surf.blit(surf1, (box_x + 10, box_y + 4))
        overlay_surf.blit(surf2, (box_x + 10, box_y + 4 + surf1.get_height() + 2))
        overlay_surf.blit(surf3, (box_x + 10, box_y + 6 + surf1.get_height() + surf2.get_height()))
        self.screen.blit(overlay_surf, (0, 0))

    def draw_hovered_wiu_locator(self, state: dict):
        """Draws visual indicators on the layout canvas to pinpoint layout elements corresponding to the hovered WIU in the address table."""
        if not self.hovered_wiu_row or not isinstance(state, dict):
            return
        if self.train_assign_active or self.show_coverage_map or self.obs_sig_modal_active or self.obs_train_modal_active:
            return

        elements = state.get("elements", {})
        if not elements:
            return

        wid = self.hovered_wiu_row.get("wid")
        winfo = self.hovered_wiu_row.get("winfo", {})
        disp_wiu = self.hovered_wiu_row.get("disp_wiu") or str(wid)
        is_ctc_row = bool(self.hovered_wiu_row.get("is_ctc")) or bool(winfo.get("is_ctc"))

        matches = self._find_layout_elements_for_wiu(wid, elements)
        if not matches:
            return

        primary_id, primary_el = matches[0]
        target_etype = primary_el.get("elem_type", "element").upper()
        avg_r = winfo.get("avg_rssi", primary_el.get("avg_rssi", primary_el.get("rssi_avg")))
        avg_str = f"{float(avg_r):.1f} dBm" if avg_r is not None else "---"
        last_r = winfo.get("last_rssi", primary_el.get("last_rssi"))
        last_str = f"{float(last_r):.1f} dBm" if last_r is not None else "---"
        pkt_cnt = winfo.get("packet_count", primary_el.get("packets_received", 0))
        chs = ",".join(map(str, winfo.get("channels", []))) or str(primary_el.get("channel", "---"))

        off_tag = f"CTC {disp_wiu} ({primary_id}) (OFF-SCREEN)" if is_ctc_row else f"WIU {disp_wiu} ({primary_id}) (OFF-SCREEN)"
        line1 = f"CTC: {disp_wiu}" if is_ctc_row else f"WIU: {disp_wiu} (ID: {wid})"
        line2 = f"ELEMENT: {primary_id} ({target_etype}) | RSSI AVG: {avg_str} | LAST: {last_str}"
        line3 = f"PACKETS: {pkt_cnt} | CHANNELS: {chs}" + (f" | +{len(matches) - 1} linked" if len(matches) > 1 else "")
        self._draw_canvas_element_locator(
            matches,
            self.hovered_wiu_row_rect,
            (0, 230, 255),
            (14, 38, 58, 230),
            off_tag,
            line1,
            line2,
            line3,
        )

    def draw_hovered_emp_locator(self, state: dict):
        """Points from a hovered CTC-correlated EMP row to its matching layout element(s)."""
        if not getattr(self, "hovered_emp_row", None) or not isinstance(state, dict):
            return
        if self.train_assign_active or self.show_coverage_map or self.obs_sig_modal_active or self.obs_train_modal_active:
            return
        elements = state.get("elements", {})
        if not elements:
            return
        row = self.hovered_emp_row
        matches = getattr(self, "hovered_emp_matches", None) or find_correlated_elements_for_emp(row, elements)
        if not matches:
            return

        primary_id, primary_el = matches[0]
        target_etype = str(primary_el.get("elem_type") or "element").upper()
        lbl = str(primary_el.get("label") or primary_id).strip()
        ctc_spec = str(primary_el.get("ctc_id") or "").strip()
        emsg_s = str(row.get("emsg_id") or "").strip()
        pair_s = f"{row.get('src', '?')} -> {row.get('dst', '?')}"
        gps = primary_el.get("gps")
        gps_s = f" | GPS: {float(gps[0]):.4f},{float(gps[1]):.4f}" if (isinstance(gps, (list, tuple)) and len(gps) >= 2) else ""

        off_tag = f"EMP E{emsg_s} -> {lbl} (OFF-SCREEN)"
        line1 = f"EMP E{emsg_s}: {pair_s}"
        line2 = f"ELEMENT: {lbl} ({target_etype} / {primary_id}) | CTC: {ctc_spec}"
        line3 = (f"LINKED: {len(matches)} elements" if len(matches) > 1 else "CTC CORRELATED") + gps_s
        self._draw_canvas_element_locator(
            matches,
            getattr(self, "hovered_emp_row_rect", None),
            (255, 110, 205),
            (54, 14, 42, 230),
            off_tag,
            line1,
            line2,
            line3,
        )

    @staticmethod
    def _fmt_switch_val(el: dict) -> str:
        raw = el.get("raw_switch_val")
        if raw is None:
            return f"No data (assumed {'NORMAL' if el.get('state', 0) == 0 else 'REVERSE'})"
        desc = el.get("switch_desc") or {0: "OUT OF CORRESPONDENCE", 1: "NORMAL", 2: "REVERSE", 3: "INVALID/FAULT"}.get(int(raw), "?")
        return f"{int(raw)} (0b{int(raw):02b}) - {desc}"

    @staticmethod
    def _fmt_occ_val(el: dict) -> str:
        raw = el.get("raw_occ_val")
        if raw is None:
            return "No data"
        return f"{int(raw)} - {'OCCUPIED' if int(raw) == 1 else 'CLEAR'}"

    def _build_readonly_inspector_fields(self, el: dict, ref_now: float) -> List[Tuple[str, str, bool]]:
        """Returns list of (label, value, is_telemetry_highlight) for the Read-Only Element Inspector."""
        etype = el.get("elem_type", "unknown")
        lx, ly = self.get_elem_logical_pos(el)
        lbl = self.get_elem_label(el)
        fields: List[Tuple[str, str, bool]] = [
            ("Element ID", str(el.get("id", "")), False),
            ("Element Type", str(etype), False),
            ("Display Name", str(lbl or ""), False),
            ("Label Position", str(el.get("label_pos", "top")), False),
            ("Logical X, Y", f"{lx:.1f}, {ly:.1f}", False),
        ]
        if etype == "track":
            nbr_parts = []
            if isinstance(el.get("neighbors"), dict):
                for d, nlist in el["neighbors"].items():
                    for nid in nlist:
                        nbr_parts.append(f"{d}:{nid}")
            fields.extend([
                ("Orientation", str(el.get("orientation", "E-W")), False),
                ("Track Length (Miles)", str(el.get("length_miles", 0.5)), False),
                ("Neighbors", ", ".join(nbr_parts) or "None", False),
                ("Parallel Track", str(el.get("parallel_track_id") or "None"), False),
                ("Railroads (RR:ID)", str(el.get("railroads") or "None"), False),
                ("Subdivisions (RR:ID)", str(el.get("subdivisions") or "None"), False),
                ("Has HW Occ Bit", str(bool(el.get("has_occ_bit", False))), False),
                ("WIU ID", str(el.get("wiu_id") or "None"), False),
                ("Occ Bit Offset", str(el.get("occ_bit_offset") if el.get("occ_bit_offset") is not None else "None"), False),
                ("CTC ID", str(el.get("ctc_id") or "None"), False),
                ("CTC Rules", str(el.get("ctc_rules") or "None"), False),
            ])
        elif etype == "turnout":
            fields.extend([
                ("WIU ID", str(el.get("wiu_id") or "None"), False),
                ("Switch Bits Offset (2b)", str(el.get("cmd_bit_offset") if el.get("cmd_bit_offset") is not None else "None"), False),
                ("Switch Position", self._fmt_switch_val(el), True),
                ("Point Orientation", str(el.get("orientation", "E")), False),
                ("Common Leg", str(el.get("common_neighbor") or "None"), False),
                ("Normal Leg (Dir)", f"{el.get('normal_neighbor') or 'None'} ({el.get('normal_dir', 'E')})", False),
                ("Reverse Leg (Dir)", f"{el.get('reverse_neighbor') or 'None'} ({el.get('reverse_dir', 'NE')})", False),
                ("Guarding Signals", ", ".join(el.get("guarded_by_signals", [])) or "None", False),
                ("Has HW Occ Bit", str(bool(el.get("has_occ_bit", False))), False),
                ("Occ Bit Offset", str(el.get("occ_bit_offset") if el.get("occ_bit_offset") is not None else "None"), False),
                ("CTC ID", str(el.get("ctc_id") or "None"), False),
                ("CTC Rules", str(el.get("ctc_rules") or "None"), False),
            ])
        elif etype == "signal":
            fields.extend([
                ("WIU ID", str(el.get("wiu_id") or "None"), False),
                ("Signal Bits Offset (5b)", str(el.get("sig_bit_offset") if el.get("sig_bit_offset") is not None else "None"), False),
                ("Head Position", str(el.get("position", "top")), False),
                ("Gov Direction", str(el.get("direction", "E")), False),
                ("Protects Element", str(el.get("protects_element") or "None"), False),
                ("Rear Element", str(el.get("rear_element") or "None"), False),
                ("Has HW Occ Bit", str(bool(el.get("has_occ_bit", False))), False),
                ("Occ Bit Offset", str(el.get("occ_bit_offset") if el.get("occ_bit_offset") is not None else "None"), False),
                ("Signal Override / RR", str(el.get("signal_rules") or el.get("signal_override") or "None"), False),
                ("CTC ID", str(el.get("ctc_id") or "None"), False),
                ("CTC Rules", str(el.get("ctc_rules") or "None"), False),
            ])
        elif etype == "crossing":
            fields.append(("Monitored Tracks", ", ".join(el.get("monitored_tracks", [])) or "None", False))
            fields.append(("Gate Source", str(el.get("gate_source") or "IDLE"), True))
            fields.append(("DTMF Active (Bell)", "YES" if el.get("dtmf_active") else "No", True))
            fields.append(("DTMF Activate Code", str(el.get("dtmf_activate_code") or "None"), False))
            fields.append(("DTMF Deactivate Code", str(el.get("dtmf_deactivate_code") or "None"), False))
            dtmf_ch = el.get("dtmf_channel")
            fields.append(("DTMF AAR Channel", f"Ch {int(dtmf_ch):03d}" if dtmf_ch is not None else "Any", False))
            fields.append(("DTMF Hold Timeout", f"{int(round(float(el.get('dtmf_hold_timeout_sec', 90.0) or 90.0)))} s", False))
            last_code = str(el.get("last_dtmf_code") or "")
            if last_code:
                last_ch = el.get("last_dtmf_channel")
                ch_sfx = f" (Ch {int(last_ch):03d})" if last_ch is not None else ""
                fields.append(("Last DTMF Code", f"{last_code}{ch_sfx}", True))
        elif etype == "base":
            fields.append(("Radio Channel (Config)", str(el.get("channel", 1)), False))
            rad_id = el.get("radio_id")
            fields.append(("Radio ID", str(rad_id) if rad_id is not None else "None", False))
            channels = el.get("channels") or []
            chan_details = el.get("channel_details") or {}
            detail_keys = [k for k in chan_details.keys() if re.match(r"^chan_?(\d+)$", k, re.IGNORECASE)]
            if detail_keys:
                def _c_sort(k):
                    m = re.match(r"^chan_?(\d+)$", k, re.IGNORECASE)
                    return int(m.group(1)) if m else 999
                detail_keys.sort(key=_c_sort)
                for idx, k in enumerate(detail_keys[:6]):
                    v = chan_details[k]
                    fields.append((f"Channel {idx + 1} [{k}]", _format_channel_val(v), True))
                for idx in range(len(detail_keys), 6):
                    fields.append((f"Channel {idx + 1} [chan_{idx}]", "---", True))
            elif channels:
                for idx in range(min(6, len(channels))):
                    fields.append((f"Channel {idx + 1} [chan_{idx}]", _format_channel_val(channels[idx]), True))
                for idx in range(len(channels), 6):
                    fields.append((f"Channel {idx + 1} [chan_{idx}]", "---", True))
            else:
                for idx in range(6):
                    fields.append((f"Channel {idx + 1} [chan_{idx}]", "No data (offline)", True))
        elif etype in ("ptc_datetime", "date_time", "datetime"):
            fields.extend([
                ("Last Decoded Date/Time", str(el.get("datetime_str") or el.get("last_datetime_str") or "None"), True),
                ("Year", str(el.get("year") or "None"), False),
                ("Month", str(el.get("month") or "None"), False),
                ("Day", str(el.get("day") or "None"), False),
                ("Hour", str(el.get("hour") or "None"), False),
                ("Minute", str(el.get("minute") or "None"), False),
                ("Second", str(el.get("second") or "None"), False),
                ("Source WIU / Node", str(el.get("last_source_wiu") or "None"), False),
                ("Filter WIU ID", str(el.get("wiu_id") or "Any (All Nodes)"), False),
            ])
        elif etype == "track_jump":
            fields.extend([
                ("Connector Letter", str(el.get("letter", "A")), False),
                ("Connected Element", str(el.get("connected_element") or "None"), False),
                ("Continue Direction", str(el.get("direction", "E")), False),
                ("Paired Jump ID", str(el.get("paired_jump_id") or "None"), False),
            ])
        elif etype == "address_table":
            bw, bh = self.get_panel_base_size(etype, el)
            fields.extend([
                ("Max List Rows", str(el.get("extra_info") or el.get("max_len") or 10), False),
                ("Panel Size (W x H)", f"{bw} x {bh} px", False),
            ])
            wius_dict = el.get("wius", {})
            for wid, winfo in wius_dict.items():
                raw_name = winfo.get("wiu_name") or self.lookup_wiu_name(wid)
                disp_name = winfo.get("wiu_display_name") or format_wiu_display_name(raw_name, wid)
                label_txt = f"WIU: {disp_name}" if disp_name != str(wid) else f"WIU {wid}"
                val_txt = f"ID: {wid}  (RR: {winfo.get('rr_name', 'DEF')}, Pkts: {winfo.get('packet_count', 0)})"
                fields.append((label_txt, val_txt, True))
        elif etype in ("packet_scroller", "train_scroller", "chat", "emp_panel"):
            bw, bh = self.get_panel_base_size(etype, el)
            fields.extend([
                ("Max List Rows", str(el.get("extra_info") or el.get("max_len") or (50 if etype == "chat" else (12 if etype == "emp_panel" else 10))), False),
                ("Panel Size (W x H)", f"{bw} x {bh} px", False),
            ])

        if etype not in ("packet_scroller", "address_table", "train_scroller", "chat", "emp_panel"):
            mp = el.get("mile_marker")
            gps = el.get("gps")
            tx_gps = el.get("transmitted_gps")
            if tx_gps and len(tx_gps) >= 2:
                gps_str = f"{tx_gps[0]:.6f}, {tx_gps[1]:.6f} (Transmitted)"
            elif gps and len(gps) >= 2:
                gps_str = f"{gps[0]:.6f}, {gps[1]:.6f}"
            else:
                gps_str = "None"
            fields.extend([
                ("Mile Marker (MP)", str(mp) if mp is not None else "None", False),
                ("GPS (lat, lon)", gps_str, bool(tx_gps)),
            ])

        if etype in ("track", "turnout", "signal") and (el.get("has_occ_bit") or el.get("raw_occ_val") is not None):
            fields.append(("Occupancy Bit", self._fmt_occ_val(el), True))

        # Live Telemetry Fields (Total Packets Received, Time Since Last Packet, Last Status)
        pkts_rx = el.get("packets_received")
        if pkts_rx is None:
            pkts_rx = el.get("packets_relayed", el.get("total_packets", 0))
        last_ts = float(el.get("last_packet_ts", 0.0) or 0.0)
        if last_ts > 0.0:
            age_sec = max(0.0, ref_now - last_ts)
            if age_sec < 60.0:
                since_str = f"{age_sec:.1f}s ago"
            else:
                mins, secs = divmod(int(age_sec), 60)
                hrs, mins = divmod(mins, 60)
                since_str = f"{hrs:02d}:{mins:02d}:{secs:02d} ago ({age_sec:.0f}s)"
        else:
            since_str = "Never (No packets yet)"

        last_status = (
            el.get("last_status")
            or el.get("status")
            or el.get("alignment")
            or el.get("gate_status")
            or "IDLE"
        )
        fields.extend([
            ("Total Packets Received", str(pkts_rx), True),
            ("Time Since Last Packet", since_str, True),
            ("Last Status", str(last_status), True),
        ])

        avg_rssi = el.get("avg_rssi", el.get("rssi_avg"))
        last_rssi = el.get("last_rssi")
        if avg_rssi is not None:
            try:
                fields.append(("RSSI (Sliding Avg)", f"{float(avg_rssi):.1f} dBm", True))
            except (ValueError, TypeError):
                fields.append(("RSSI (Sliding Avg)", f"{avg_rssi} dBm", True))
        if last_rssi is not None:
            try:
                fields.append(("Last RSSI", f"{float(last_rssi):.1f} dBm", True))
            except (ValueError, TypeError):
                fields.append(("Last RSSI", f"{last_rssi} dBm", True))

        return fields

    def draw_readonly_inspector(self, state: Optional[dict], ref_now: float):
        if not state or not self.readonly_inspector_id:
            return
        target = self._lookup_any_element(state, self.readonly_inspector_id)
        if not target:
            self.readonly_inspector_id = None
            return

        rows = self._build_readonly_inspector_fields(target, ref_now)
        row_h = 25
        is_base = (target.get("elem_type") == "base")
        title = f"[BASE STATION] {target.get('id')} — 6 TRANSMITTED CHANNELS" if is_base else f"[READ-ONLY] ELEMENT INSPECTOR: {target.get('id')} ({target.get('elem_type', '').upper()})"

        rack_h = 44 if is_base else 0
        card_gap = 6

        editable_map = {
            "WIU ID": "wiu_id",
            "Occ Bit Offset": "occ_bit_offset",
            "Switch Bits Offset (2b)": "cmd_bit_offset",
            "Signal Bits Offset (5b)": "sig_bit_offset",
            "CTC ID": "ctc_id",
            "CTC Rules": "ctc_rules",
            "Railroads (RR:ID)": "railroads",
            "Subdivisions (RR:ID)": "subdivisions",
        }
        lbl_w = max(
            (self.font_sm_bold.size(f"{r[0]} [ Temp Edit ]" if r[0] in editable_map else r[0])[0] for r in rows),
            default=170,
        ) + 22
        val_w = max(
            (
                self.font_sm_bold.size(
                    self.inspector_edit_buffers.get(editable_map[r[0]], r[1]) + "_"
                    if r[0] in editable_map and editable_map[r[0]] in self.inspector_edit_buffers
                    else r[1]
                )[0]
                for r in rows
            ),
            default=220,
        ) + 26
        title_w = self.font_md.size(title)[0] + 36

        # Raw Packet Hex String formatting (small and broken up into 16-byte lines)
        raw_hex = target.get("last_raw_hex") or target.get("raw_hex") or ""
        self.inspector_last_raw_hex = raw_hex
        hex_lines = format_hex_lines(raw_hex, bytes_per_line=16) if raw_hex else []
        hex_display_lines = hex_lines if hex_lines else ["(No raw packet received for this element yet)"]
        hex_line_h = 16
        hex_inner_h = max(26, len(hex_display_lines) * hex_line_h + 8)
        hex_section_h = 24 + hex_inner_h + 8

        min_w = 540 if is_base else 490
        panel_w = min(self.width - 24, max(min_w, lbl_w + val_w + 28, title_w))
        box_w = panel_w - lbl_w - 24
        panel_h = 78 + (rack_h + 10 if is_base else 0) + len(rows) * row_h + hex_section_h

        if self.inspector_pos is None:
            px, py = (self.width - panel_w) // 2, (self.height - panel_h) // 2
        else:
            px, py = self.inspector_pos
        px = min(max(12, px), max(12, self.width - panel_w - 12))
        py = min(max(54, py), max(54, self.height - panel_h - 42))
        self.inspector_pos = (px, py)
        self.inspector_rect = pygame.Rect(px, py, panel_w, panel_h)

        surf = pygame.Surface((panel_w, panel_h), pygame.SRCALPHA)
        surf.fill((18, 24, 34, 242))
        pygame.draw.rect(surf, COLOR_SELECT_RING, (0, 0, panel_w, panel_h), 2, border_radius=7)
        self.screen.blit(surf, (px, py))

        self.screen.blit(self.font_md.render(title, True, COLOR_EDIT_ACCENT), (px + 12, py + 8))
        self.inspector_edit_rects.clear()
        self.inspector_apply_ovr_rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_revert_ovr_rect = pygame.Rect(0, 0, 0, 0)
        self.inspector_obs_sig_rect = pygame.Rect(0, 0, 0, 0)
        has_editable = False

        if is_base:
            channels = target.get("channels") or []
            chan_details = target.get("channel_details") or {}
            detail_keys = [k for k in chan_details.keys() if re.match(r"^chan_?(\d+)$", k, re.IGNORECASE)]
            if detail_keys:
                def _c_sort(k):
                    m = re.match(r"^chan_?(\d+)$", k, re.IGNORECASE)
                    return int(m.group(1)) if m else 999
                detail_keys.sort(key=_c_sort)

            card_w = max(40, (panel_w - 24 - 5 * card_gap) // 6)
            for c_idx in range(6):
                cx = px + 12 + c_idx * (card_w + card_gap)
                cy = py + 34
                c_rect = pygame.Rect(cx, cy, card_w, rack_h)

                if detail_keys and c_idx < len(detail_keys):
                    k_name = detail_keys[c_idx]
                    raw_val = chan_details[k_name]
                elif c_idx < len(channels):
                    k_name = f"chan_{c_idx}"
                    raw_val = channels[c_idx]
                else:
                    k_name = f"chan_{c_idx}"
                    raw_val = None

                val_str = _format_channel_val(raw_val)
                has_val = (raw_val is not None and val_str not in ("---", "No data (offline)"))

                bg_col = (20, 52, 62) if has_val else (24, 28, 38)
                bd_col = (65, 215, 245) if has_val else (50, 60, 75)
                tx_col = (110, 245, 175) if has_val else (130, 140, 155)

                pygame.draw.rect(self.screen, bg_col, c_rect, border_radius=4)
                pygame.draw.rect(self.screen, bd_col, c_rect, 1, border_radius=4)

                hdr_surf = self.font_sm_bold.render(f"CH {c_idx + 1}", True, (255, 230, 100) if has_val else (140, 150, 165))
                self.screen.blit(hdr_surf, (cx + (card_w - hdr_surf.get_width()) // 2, cy + 4))

                disp_c = val_str[:9]
                val_surf = self.font_sm_bold.render(disp_c, True, tx_col)
                self.screen.blit(val_surf, (cx + (card_w - val_surf.get_width()) // 2, cy + 22))

        for idx, (flbl, fval, is_telem) in enumerate(rows):
            fy = py + 34 + (rack_h + 10 if is_base else 0) + idx * row_h
            edit_key = editable_map.get(flbl)
            if edit_key is not None:
                has_editable = True
            is_active_fld = (edit_key is not None and self.inspector_active_field == edit_key)
            l_col = COLOR_EDIT_ACCENT if edit_key else (COLOR_LANDMARK if is_telem else COLOR_TEXT_DIM)
            lbl_txt = f"{flbl} [ Temp Edit ]" if edit_key else flbl
            self.screen.blit(self.font_sm_bold.render(lbl_txt, True, l_col), (px + 12, fy + 4))

            box_rect = pygame.Rect(px + lbl_w, fy, box_w, row_h - 3)
            if edit_key:
                self.inspector_edit_rects[edit_key] = box_rect
                if edit_key not in self.inspector_edit_buffers:
                    raw_v = target.get(edit_key)
                    self.inspector_edit_buffers[edit_key] = str(raw_v) if raw_v is not None else ""
                disp_v = self.inspector_edit_buffers.get(edit_key, "")
                if is_active_fld:
                    disp_v = f"{disp_v}_"
                bg_c = (44, 58, 86) if is_active_fld else (30, 42, 62)
                bd_c = COLOR_EDIT_ACCENT if is_active_fld else COLOR_SELECT_RING
                v_col = (255, 235, 120) if is_active_fld else (150, 230, 255)
            else:
                disp_v = fval
                bg_c = (28, 42, 58) if is_telem else (24, 30, 42)
                bd_c = COLOR_SELECT_RING if is_telem else COLOR_HUD_BORDER
                v_col = (110, 245, 150) if is_telem else COLOR_TEXT
            pygame.draw.rect(self.screen, bg_c, box_rect, border_radius=4)
            pygame.draw.rect(self.screen, bd_c, box_rect, 1, border_radius=4)
            prev_clip = self.screen.get_clip()
            self.screen.set_clip(box_rect.inflate(-6, -2))
            txt_s = self.font_sm_bold.render(disp_v, True, v_col)
            txt_x = box_rect.x + 8
            if is_active_fld and txt_s.get_width() > box_rect.width - 14:
                txt_x = box_rect.right - 8 - txt_s.get_width()
            self.screen.blit(txt_s, (txt_x, box_rect.y + 4))
            self.screen.set_clip(prev_clip)

        # Render Raw Packet Hex string section
        hex_y = py + 36 + (rack_h + 10 if is_base else 0) + len(rows) * row_h
        self.screen.blit(self.font_sm_bold.render("Last Raw Packet Hex:", True, COLOR_EDIT_ACCENT), (px + 12, hex_y + 2))
        copy_w = 84
        copy_rect = pygame.Rect(px + panel_w - copy_w - 12, hex_y - 2, copy_w, 22)
        self.inspector_copy_hex_rect = copy_rect
        copy_bg = (35, 95, 140) if raw_hex else (42, 48, 60)
        pygame.draw.rect(self.screen, copy_bg, copy_rect, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, copy_rect, 1, border_radius=4)
        cp_txt = self.font_sm_bold.render("Copy Hex", True, (255, 255, 255) if raw_hex else (130, 140, 155))
        self.screen.blit(cp_txt, (copy_rect.x + (copy_w - cp_txt.get_width()) // 2, copy_rect.y + 4))

        # For Signal elements (Research Mode), add 1-click [Obs Signal] button to set/update observed aspect
        if getattr(self, "research_mode", False) and str(target.get("elem_type") or "").lower() == "signal":
            obs_w = 96
            obs_rect = pygame.Rect(copy_rect.x - obs_w - 8, hex_y - 2, obs_w, 22)
            self.inspector_obs_sig_rect = obs_rect
            pygame.draw.rect(self.screen, (26, 108, 82), obs_rect, border_radius=4)
            pygame.draw.rect(self.screen, (95, 250, 185), obs_rect, 1, border_radius=4)
            os_txt = self.font_sm_bold.render("Obs Signal", True, (230, 255, 240))
            self.screen.blit(os_txt, (obs_rect.x + (obs_w - os_txt.get_width()) // 2, obs_rect.y + 4))

        # Inset container for small broken-up hex lines
        box_y = hex_y + 24
        box_w_hex = panel_w - 24
        box_rect = pygame.Rect(px + 12, box_y, box_w_hex, hex_inner_h)
        pygame.draw.rect(self.screen, (12, 16, 24), box_rect, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, box_rect, 1, border_radius=4)

        for l_idx, h_line in enumerate(hex_display_lines):
            line_y = box_y + 4 + l_idx * hex_line_h
            line_col = (110, 245, 175) if raw_hex else COLOR_TEXT_DIM
            self.screen.blit(self.font_sm_thin.render(h_line, True, line_col), (box_rect.x + 8, line_y))

        btn_y = box_y + hex_inner_h + 10
        if has_editable:
            apply_w = 155
            rev_w = 145
            self.inspector_apply_ovr_rect = pygame.Rect(px + 12, btn_y, apply_w, 28)
            self.inspector_revert_ovr_rect = pygame.Rect(px + 12 + apply_w + 8, btn_y, rev_w, 28)
            pygame.draw.rect(self.screen, (32, 118, 72), self.inspector_apply_ovr_rect, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, self.inspector_apply_ovr_rect, 1, border_radius=4)
            aps = self.font_sm_bold.render("Apply Temp (Enter)", True, (255, 255, 255))
            self.screen.blit(aps, (self.inspector_apply_ovr_rect.x + (apply_w - aps.get_width()) // 2, btn_y + 7))

            applied_b = ((state.get("wiu_research") or {}).get("applied_bindings") or {}) if isinstance(state, dict) else {}
            has_ovr = (self.readonly_inspector_id in self.temp_wiu_overrides) or (self.readonly_inspector_id in applied_b)
            rev_bg = (165, 95, 28) if has_ovr else (55, 64, 78)
            pygame.draw.rect(self.screen, rev_bg, self.inspector_revert_ovr_rect, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_HUD_BORDER, self.inspector_revert_ovr_rect, 1, border_radius=4)
            rvs = self.font_sm_bold.render("Revert to Original", True, (255, 255, 255))
            self.screen.blit(rvs, (self.inspector_revert_ovr_rect.x + (rev_w - rvs.get_width()) // 2, btn_y + 7))
        else:
            hint = self.font_sm_thin.render("Details Inspector (Drag panel to move)", True, COLOR_TEXT_DIM)
            self.screen.blit(hint, (px + 12, btn_y + 7))

        close_w = 130
        close_x = px + panel_w - close_w - 12
        self.inspector_close_rect = pygame.Rect(close_x, btn_y, close_w, 28)
        pygame.draw.rect(self.screen, (135, 45, 45), self.inspector_close_rect, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, self.inspector_close_rect, 1, border_radius=4)
        cs = self.font_sm_bold.render("Close (Esc)", True, (255, 255, 255))
        self.screen.blit(cs, (close_x + (close_w - cs.get_width()) // 2, btn_y + 7))
        hint = self.font_sm_thin.render("" if has_editable else "Details Inspector (Drag panel to move)", True, COLOR_TEXT_DIM)
        self.screen.blit(hint, (px + 12, btn_y + 7))

    # -----------------------------------------------------------------
    # CTC Bits Diagnostic Panel (Invoked with 'c' on a highlighted element)
    # -----------------------------------------------------------------
    def _resolve_highlighted_layout_element(self, state: Optional[dict]) -> Optional[str]:
        """Resolves the currently highlighted layout element: hovered under mouse -> inspector -> selected."""
        if not state:
            return None
        elements = state.get("elements", {})
        if not elements:
            return None
        mx, my = pygame.mouse.get_pos()
        # Ignore mouse hover if cursor is over the CTC panel itself
        over_ctc = bool(self.ctc_panel_elem_id and self.ctc_panel_rect.width > 0 and self.ctc_panel_rect.collidepoint(mx, my))
        if not over_ctc:
            hov_id = self.pick_layout_element_at_screen(mx, my)
            if hov_id and hov_id in elements:
                return hov_id
        if self.readonly_inspector_id and self.readonly_inspector_id in elements:
            return self.readonly_inspector_id
        if self.selected_id and self.selected_id in elements:
            return self.selected_id
        return None

    def _toggle_ctc_bits_panel(self):
        """Invoked by pressing 'c': opens or toggles the CTC Bits Diagnostic Panel for the highlighted element."""
        state = self.current_state()
        target_id = self._resolve_highlighted_layout_element(state)
        if target_id:
            if self.ctc_panel_elem_id == target_id:
                self.ctc_panel_elem_id = None
                self.ctc_panel_dragging = False
                self.status_toast = f"Closed CTC Bits panel for '{target_id}'"
            else:
                self.ctc_panel_elem_id = target_id
                self.ctc_panel_lsb_override = None
                self.ctc_panel_dragging = False
                tgt_el = self._lookup_any_element(state, target_id) if state else None
                tgt_cid = str((tgt_el or {}).get("ctc_id") or "").strip()
                if tgt_cid:
                    self._pin_research_target_async(f"PIN_RESEARCH_CTC {tgt_cid}")
                self.status_toast = f"CTC Bits panel opened for '{target_id}' (C or Esc to close)"
        elif self.ctc_panel_elem_id:
            self.ctc_panel_elem_id = None
            self.ctc_panel_dragging = False
            self.status_toast = "Closed CTC Bits panel"
        else:
            self.status_toast = "Highlight or select an element, then press 'c' to inspect CTC bits"

    @staticmethod
    def _collect_ctc_packets_for_element(state: Optional[dict], el: dict, limit: int = 6) -> List[dict]:
        """Collects the most recent CTC packets matching this element's `ctc_id`, newest first."""
        if not state or not el:
            return []
        el_cid = str(el.get("ctc_id") or "").strip()
        hist = state.get("ctc_packet_history")
        if not el_cid or not isinstance(hist, dict):
            return []
        matched: List[dict] = []
        for cid_key, items in hist.items():
            if not isinstance(items, list) or not items:
                continue
            sample_cid = str(items[-1].get("ctc_id") or cid_key)
            if ctc_id_matches(el_cid, sample_cid):
                for item in items:
                    if isinstance(item, dict):
                        matched.append(item)
        matched.sort(key=lambda p: float(p.get("ts", 0.0) or 0.0), reverse=True)
        return matched[:limit]

    @staticmethod
    def _eval_ctc_packet_effect(
        el: dict,
        pkt: dict,
        k_int: Optional[int],
        c_int: Optional[int],
        display_lsb_left: Optional[bool] = None,
    ) -> Tuple[str, Tuple[int, int, int]]:
        """Evaluates how a CTC packet relates to an element's configured rules (optionally with display-only LSB) and returns (tag, rgb)."""
        rules_str = str(el.get("ctc_rules") or "").strip()
        if not rules_str:
            return "NO RULES", (135, 145, 160)
        if display_lsb_left is not None:
            stripped = re.sub(r"^\s*LSB[-_]?(?:LT|RT)\s*:\s*", "", rules_str, flags=re.IGNORECASE).strip()
            rules_str = f"{'LSB-LT' if display_lsb_left else 'LSB-RT'}:{stripped}" if stripped else rules_str
        kc = str(pkt.get("kc") or "").strip().upper()
        pkt_kc = kc if kc in ("K", "C") else None
        bits_hex = str(pkt.get("bits_hex") or "").strip()
        bit_width = int(pkt.get("bit_width") or 128)
        pkt_int = int(bits_hex, 16) if bits_hex else None
        toks = set(str(t).lower() for t in (pkt.get("tokens") or []))

        prim = evaluate_ctc_rules_optional(
            rules_str,
            active_tokens=toks,
            ctc_rules_int=pkt_int,
            bit_width=bit_width,
            pkt_kc=pkt_kc,
            ctc_k_int=k_int if pkt_int is not None else None,
            ctc_c_int=c_int if pkt_int is not None else None,
        )
        oos = evaluate_ctc_oos_rules(
            rules_str,
            active_tokens=toks,
            ctc_rules_int=pkt_int,
            bit_width=bit_width,
            pkt_kc=pkt_kc,
        )
        if prim is None and oos is None:
            return f"IGN({kc or '?'})", (115, 125, 142)

        etype = str(el.get("elem_type") or "track").lower()
        if etype == "track":
            if oos is True and prim is True:
                return "OCC+OOS", (255, 95, 185)
            if oos is True:
                return "OOS", (255, 85, 195)
            if prim is True:
                return "OCC", (255, 85, 85)
            if oos is False and prim is None:
                return "OOS:CLR", (135, 225, 165)
            return "CLR", (135, 225, 165)
        if etype == "turnout":
            return ("REV", (255, 195, 70)) if prim else ("NRM", (135, 225, 165))
        if etype == "signal":
            return ("GRN", (60, 235, 110)) if prim else ("RED", (255, 85, 85))
        return ("HIT", (80, 235, 150)) if prim else ("CLR", (150, 165, 185))

    def draw_ctc_bits_panel(self, state: Optional[dict], ref_now: float):
        """
        Compact single-row 128-bit CTC Bits Inspector (invoked with 'c' on a highlighted element):
          - Fits all 128 bits (16 byte groups: 11..18 through 161..168) in ONE row using 2x2 pixel blocks.
          - Color encodes state & role:
              * Static bits -> pale colors; Changed bits (flipped vs prior same-type packet) -> bright colors.
              * K (Indication) = Cyan, C (Command) = Amber, *(Bare K|C) = Gold, Z (OOS) = Magenta.
              * Both 0 and 1 bits are rendered as distinct 2x2 pixels.
          - Includes a display-only [LSB-RT / LSB-LT] toggle button so the user can flip bit order on screen
            and immediately see if packet bits align better with configured rules.
        """
        self.ctc_panel_cell_hits = []
        if not state or not self.ctc_panel_elem_id:
            self.ctc_panel_rect = pygame.Rect(0, 0, 0, 0)
            return
        target = self._lookup_any_element(state, self.ctc_panel_elem_id)
        if not target:
            self.ctc_panel_elem_id = None
            self.ctc_panel_rect = pygame.Rect(0, 0, 0, 0)
            return

        # Distinct colors for K / C / *(K|C) / Z — Bright (changed / highlight) vs Pale (static)
        COL_K_BRIGHT = (0, 245, 255)
        COL_K_PALE   = (82, 152, 168)
        COL_K_ZERO   = (34, 54, 62)

        COL_C_BRIGHT = (255, 190, 45)
        COL_C_PALE   = (176, 136, 82)
        COL_C_ZERO   = (58, 46, 30)

        COL_ANY_BRIGHT = (255, 245, 90)
        COL_ANY_PALE   = (178, 170, 102)
        COL_ANY_ZERO   = (58, 56, 34)

        COL_Z_BRIGHT = (255, 80, 210)
        COL_Z_PALE   = (174, 96, 148)
        COL_Z_ZERO   = (58, 34, 50)

        f_xs = self._get_adjusted_font(9, bold=False)
        f_xs_b = self._get_adjusted_font(9, bold=True)
        f_sm = self._get_adjusted_font(10, bold=False)
        f_sm_b = self._get_adjusted_font(10, bold=True)

        eid = str(target.get("id", ""))
        etype = str(target.get("elem_type", "element")).upper()
        el_lbl = str(self.get_elem_label(target) or "").strip()
        el_cid = str(target.get("ctc_id") or "").strip()
        el_rules = str(target.get("ctc_rules") or "").strip()
        status_src = str(target.get("status_source") or "").upper()
        last_status = str(target.get("last_status") or target.get("status") or "IDLE")

        spec = parse_ctc_rule_bit_specs(el_rules)
        cfg_lsb_left = bool(spec.get("lsb_left", True))
        # Display-only LSB setting: defaults to element's configured LSB unless flipped by user
        view_lsb_left = cfg_lsb_left if self.ctc_panel_lsb_override is None else bool(self.ctc_panel_lsb_override)
        self.ctc_panel_effective_lsb_left = view_lsb_left
        lsb_flipped = (view_lsb_left != cfg_lsb_left)

        cfg_bits: Dict[int, List[dict]] = spec.get("bits", {})
        ctc_cache_key = f"{eid}|{el_cid.lower()}"
        live_pkts = self._collect_ctc_packets_for_element(state, target, limit=6)
        cached_pkts = self._ctc_panel_last_pkts.get(ctc_cache_key) or []
        ctc_using_held = False
        if live_pkts:
            live_sig = tuple(
                (
                    round(float(p.get("ts") or 0.0), 3),
                    str(p.get("kc") or ""),
                    str(p.get("bits_hex") or ""),
                    str(p.get("ctc_id") or ""),
                )
                for p in live_pkts if isinstance(p, dict)
            )
            ctc_src_cache = getattr(self, "_ctc_panel_last_src", None)
            if ctc_src_cache is not None and cached_pkts and ctc_src_cache.get(ctc_cache_key) == live_sig:
                pkts_desc = cached_pkts
            else:
                # Merge live + cached packets (deduped) so previously seen packets never flicker out
                seen_keys = set()
                merged_pkts: List[dict] = []
                for p in live_pkts + list(cached_pkts):
                    if not isinstance(p, dict):
                        continue
                    pk = (
                        round(float(p.get("ts") or 0.0), 3),
                        str(p.get("kc") or ""),
                        str(p.get("bits_hex") or ""),
                        str(p.get("ctc_id") or ""),
                    )
                    if pk in seen_keys:
                        continue
                    seen_keys.add(pk)
                    merged_pkts.append(copy.deepcopy(p))
                merged_pkts.sort(key=lambda p: float(p.get("ts", 0.0) or 0.0), reverse=True)
                pkts_desc = merged_pkts[:6]
                self._ctc_panel_last_pkts[ctc_cache_key] = pkts_desc
                if ctc_src_cache is not None:
                    ctc_src_cache[ctc_cache_key] = live_sig
        elif cached_pkts:
            pkts_desc = cached_pkts
            ctc_using_held = True
        else:
            pkts_desc = []

        # Hold last non-IDLE status inside CTC Research Panel ONLY (element on canvas still times out normally)
        if status_src and last_status.upper() != "IDLE":
            self._ctc_panel_last_status[ctc_cache_key] = (status_src, last_status)
        elif pkts_desc and ctc_cache_key in self._ctc_panel_last_status and (not status_src or last_status.upper() == "IDLE"):
            status_src, last_status = self._ctc_panel_last_status[ctc_cache_key]

        # Decode bit maps for each packet & track bit changes vs prior packet of the same K/C type
        pkts_chrono = list(reversed(pkts_desc))
        chrono_decoded: List[Dict[str, Any]] = []
        run_k: Optional[int] = None
        run_c: Optional[int] = None
        prev_bits_by_kc: Dict[str, Dict[int, int]] = {}
        for pkt in pkts_chrono:
            kc = str(pkt.get("kc") or "?").upper()
            bhex = str(pkt.get("bits_hex") or "").strip()
            bw = int(pkt.get("bit_width") or 128)
            bmap = extract_ctc_packet_bit_map(bhex, bit_width=bw, lsb_left=view_lsb_left) if bhex else {}
            pkt_int = int(bhex, 16) if bhex else None
            if pkt_int is not None:
                if kc == "K":
                    run_k = pkt_int
                elif kc == "C":
                    run_c = pkt_int
                else:
                    run_k = pkt_int
                    run_c = pkt_int
            prev_same = prev_bits_by_kc.get(kc, {})
            changed = {bn for bn, bv in bmap.items() if bn in prev_same and prev_same[bn] != bv}
            if bmap:
                prev_bits_by_kc[kc] = bmap
            eff_tag, eff_col = self._eval_ctc_packet_effect(
                target, pkt, run_k, run_c, display_lsb_left=view_lsb_left
            )
            chrono_decoded.append({
                "pkt": pkt,
                "kc": kc,
                "bmap": bmap,
                "changed": changed,
                "eff_tag": eff_tag,
                "eff_col": eff_col,
            })
        rows_newest = list(reversed(chrono_decoded))

        eff_k_map = extract_ctc_packet_bit_map(f"{run_k:032X}", bit_width=128, lsb_left=view_lsb_left) if run_k is not None else {}
        eff_c_map = extract_ctc_packet_bit_map(f"{run_c:032X}", bit_width=128, lsb_left=view_lsb_left) if run_c is not None else {}

        # Compact single-row 128-bit geometry: 16 groups * 8 bits @ 4px pitch + 3px group gap = 557px
        left_col_w = 154
        bit_pitch = 4
        dot_sz = 2
        group_gap = 3
        grid_w = 16 * (8 * bit_pitch) + 15 * group_gap  # 557 px for all 128 bits in one row!
        right_col_gap = 8
        right_col_w = max(120, min(232, self.width - 16 - (left_col_w + grid_w + right_col_gap + 22)))
        panel_w = min(self.width - 16, left_col_w + grid_w + right_col_gap + right_col_w + 22)

        hdr_h = 56
        grp_hdr_h = 14
        cfg_row_h = 11
        eff_row_h = 11
        pkt_row_h = 13
        n_pkt_rows = max(1, len(rows_newest))
        footer_h = 22
        panel_h = min(self.height - 80, hdr_h + grp_hdr_h + cfg_row_h + eff_row_h + n_pkt_rows * pkt_row_h + footer_h + 10)

        if self.ctc_panel_pos is None:
            px = max(10, (self.width - panel_w) // 2)
            py = max(52, (self.height - panel_h) // 2)
        else:
            px, py = self.ctc_panel_pos
        px = min(max(8, px), max(8, self.width - panel_w - 8))
        py = min(max(50, py), max(50, self.height - panel_h - 36))
        self.ctc_panel_pos = (px, py)
        self.ctc_panel_rect = pygame.Rect(px, py, panel_w, panel_h)

        # Panel frame (cached)
        bg_surf = self._get_panel_bg_surface(
            panel_w, panel_h, (12, 16, 25, 245), (0, 200, 235), hdr_h=23, hdr_rgba=(20, 30, 46, 255), border_radius=6
        )
        self.screen.blit(bg_surf, (px, py))

        # Compact Title Bar + [LSB-RT / LSB-LT] display-only button + [X] Close
        ctc_held_tag = " [held]" if ctc_using_held else ""
        title_txt = f"CTC 128b: {eid} ({etype})" + (f" - {el_lbl}" if el_lbl else "") + ctc_held_tag
        self.screen.blit(f_sm_b.render(title_txt[:54], True, COL_K_BRIGHT), (px + 8, py + 5))

        close_w = 56
        lsb_w = 104
        self.ctc_panel_close_rect = pygame.Rect(px + panel_w - close_w - 6, py + 3, close_w, 18)
        self.ctc_panel_lsb_rect = pygame.Rect(self.ctc_panel_close_rect.x - lsb_w - 6, py + 3, lsb_w, 18)

        lsb_txt = f"{'LSB-LT' if view_lsb_left else 'LSB-RT'}{'*' if lsb_flipped else ''} (Flip)"
        lsb_bg = (82, 58, 22) if lsb_flipped else (28, 44, 66)
        lsb_bd = COL_C_BRIGHT if lsb_flipped else (80, 145, 210)
        pygame.draw.rect(self.screen, lsb_bg, self.ctc_panel_lsb_rect, border_radius=3)
        pygame.draw.rect(self.screen, lsb_bd, self.ctc_panel_lsb_rect, 1, border_radius=3)
        ls_btn = f_xs_b.render(lsb_txt, True, (255, 235, 160) if lsb_flipped else (210, 235, 255))
        self.screen.blit(ls_btn, (self.ctc_panel_lsb_rect.x + (lsb_w - ls_btn.get_width()) // 2, self.ctc_panel_lsb_rect.y + 4))

        pygame.draw.rect(self.screen, (130, 40, 44), self.ctc_panel_close_rect, border_radius=3)
        pygame.draw.rect(self.screen, COLOR_HUD_BORDER, self.ctc_panel_close_rect, 1, border_radius=3)
        cl_btn = f_xs_b.render("Close", True, (255, 255, 255))
        self.screen.blit(cl_btn, (self.ctc_panel_close_rect.x + (close_w - cl_btn.get_width()) // 2, self.ctc_panel_close_rect.y + 4))

        # Compact 2-line Status & Config Header
        st_y = py + 27
        if status_src == "CTC":
            src_badge = f"CTC (No TO, {int(round(self.stale_timeout_sec * 5))}s fade)"
            src_col = COL_K_BRIGHT
        elif status_src == "PTC":
            src_badge = f"PTC (Overrides CTC)"
            src_col = (75, 235, 130)
        else:
            src_badge = "IDLE"
            src_col = COLOR_TEXT_DIM

        st_col = (255, 95, 95) if ("OCCUPIED" in last_status.upper() or "STOP" in last_status.upper()) else (
            COL_Z_BRIGHT if "OUT OF SERVICE" in last_status.upper() else (
                (85, 240, 135) if ("GO" in last_status.upper() or "GREEN" in last_status.upper() or "CLEAR" in last_status.upper()) else (235, 242, 250)
            )
        )
        self.screen.blit(f_sm_b.render(f"Status: {last_status[:44]}", True, st_col), (px + 8, st_y))
        s_src = f_sm_b.render(src_badge, True, src_col)
        self.screen.blit(s_src, (px + panel_w - s_src.get_width() - 8, st_y))

        cfg_y = py + 41
        cid_disp = el_cid if el_cid else "(None)"
        rules_disp = el_rules if el_rules else "(None)"
        view_tag = f" [VIEW:{'LSB-LT' if view_lsb_left else 'LSB-RT'}*]" if lsb_flipped else ""
        self.screen.blit(f_xs.render(f"ID: {cid_disp[:34]} | Rules: {rules_disp[:56]}{view_tag}", True, (190, 212, 235)), (px + 8, cfg_y))
        pygame.draw.line(self.screen, (40, 58, 82), (px + 6, py + hdr_h - 2), (px + panel_w - 6, py + hdr_h - 2), 1)

        def _role_palette(letter: str) -> Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]]:
            """Returns (bright_1, pale_1, zero_static) for a CTC role letter ('K', 'C', '', 'Z')."""
            if letter == "Z":
                return COL_Z_BRIGHT, COL_Z_PALE, COL_Z_ZERO
            if letter == "K":
                return COL_K_BRIGHT, COL_K_PALE, COL_K_ZERO
            if letter == "C":
                return COL_C_BRIGHT, COL_C_PALE, COL_C_ZERO
            return COL_ANY_BRIGHT, COL_ANY_PALE, COL_ANY_ZERO

        def _cfg_bit_info(bn: int) -> Tuple[Optional[str], Tuple[int, int, int], str]:
            entries = cfg_bits.get(bn)
            if not entries:
                return None, (50, 60, 74), ""
            letters = [e["letter"] for e in entries]
            desc = ", ".join(
                f"{e['token']}({'OOS' if e['clause'] == 'oos' else ('K-Ind' if e['letter'] == 'K' else ('C-Cmd' if e['letter'] == 'C' else 'K|C'))})"
                for e in entries
            )
            if "Z" in letters:
                lt = "Z"
            elif "" in letters or ("K" in letters and "C" in letters):
                lt = ""
            elif "K" in letters:
                lt = "K"
            else:
                lt = "C"
            b_col, _, _ = _role_palette(lt)
            return lt, b_col, desc

        def _bit_applies_to_kc(bn: int, pkt_kc: str) -> Tuple[bool, str]:
            entries = cfg_bits.get(bn)
            if not entries:
                return False, ""
            for e in entries:
                lt = e["letter"]
                if lt == "" or pkt_kc not in ("K", "C"):
                    return True, lt
                if lt in ("K", "Z") and pkt_kc == "K":
                    return True, lt
                if lt == "C" and pkt_kc == "C":
                    return True, lt
            return False, entries[0]["letter"]

        # Grid coordinates
        grid_x0 = px + left_col_w + 8
        bits_str_x = grid_x0 + grid_w + right_col_gap
        bits_str_w = max(60, (px + panel_w - 8) - bits_str_x)
        grp_y = py + hdr_h
        cfg_row_y = grp_y + grp_hdr_h
        eff_row_y = cfg_row_y + cfg_row_h
        pkt_y0 = eff_row_y + eff_row_h
        grid_bot_y = pkt_y0 + n_pkt_rows * pkt_row_h

        # Precompute x position for each of the 128 CTC bit numbers (11..18 through 161..168)
        bit_x_map: List[Tuple[int, int]] = []
        for g_idx in range(16):
            g_num = g_idx + 1
            gx = grid_x0 + g_idx * (8 * bit_pitch + group_gap)
            # Subtle alternating byte-group background tint
            if g_idx % 2 == 1:
                pygame.draw.rect(self.screen, (16, 22, 34), (gx - 1, cfg_row_y, 8 * bit_pitch + 1, grid_bot_y - cfg_row_y))
            # Byte group header number (1..16 -> bits 11..18 to 161..168)
            gl = f_xs_b.render(str(g_num), True, (125, 178, 220))
            self.screen.blit(gl, (gx + (8 * bit_pitch - gl.get_width()) // 2, grp_y + 2))
            for ones in range(1, 9):
                bn = g_num * 10 + ones
                cx = gx + (ones - 1) * bit_pitch
                bit_x_map.append((bn, cx))
                # Subtle vertical column guide for configured bits so alignment jumps out immediately!
                if bn in cfg_bits:
                    _, c_col, _ = _cfg_bit_info(bn)
                    guide_surf = pygame.Surface((bit_pitch, max(1, grid_bot_y - cfg_row_y)), pygame.SRCALPHA)
                    guide_surf.fill((c_col[0], c_col[1], c_col[2], 26))
                    self.screen.blit(guide_surf, (cx, cfg_row_y))

        mx, my = pygame.mouse.get_pos()
        hover_detail: Optional[str] = None
        hover_col_x: Optional[int] = None

        # Row labels on left & right column header
        self.screen.blit(f_xs_b.render("Byte Group (1x..16x):", True, (130, 152, 180)), (px + 8, grp_y + 2))
        self.screen.blit(f_xs_b.render("Active Bits (K/C)", True, (130, 175, 215)), (bits_str_x, grp_y + 2))
        self.screen.blit(f_xs_b.render("CFG (K/C/*/Z)", True, (215, 228, 245)), (px + 8, cfg_row_y + 1))
        eff_k_s = "K" if run_k is not None else "-"
        eff_c_s = "C" if run_c is not None else "-"
        self.screen.blit(f_xs_b.render(f"EFF [{eff_k_s}|{eff_c_s}]", True, (165, 208, 232)), (px + 8, eff_row_y + 1))

        def _blit_clipped_bits_str(text: str, y_pos: int, row_h: int, color: Tuple[int, int, int], hover_prefix: str):
            nonlocal hover_detail
            clip_r = pygame.Rect(bits_str_x, y_pos, bits_str_w, row_h)
            prev_clip = self.screen.get_clip()
            self.screen.set_clip(clip_r)
            self.screen.blit(f_xs.render(text, True, color), (bits_str_x, y_pos + 1))
            self.screen.set_clip(prev_clip)
            if clip_r.collidepoint(mx, my):
                hover_detail = f"{hover_prefix}: {text}"

        cfg_tok_list = [e["token"] for bn in sorted(cfg_bits.keys()) for e in cfg_bits[bn]]
        _blit_clipped_bits_str(
            ",".join(cfg_tok_list) if cfg_tok_list else "(none)",
            cfg_row_y,
            cfg_row_h,
            (205, 220, 240) if cfg_tok_list else (85, 95, 112),
            "CFG bits",
        )
        eff_tok_parts: List[str] = []
        if eff_k_map:
            eff_tok_parts.extend(f"K{bn}" for bn in sorted(eff_k_map.keys()) if eff_k_map[bn] == 1)
        if eff_c_map:
            eff_tok_parts.extend(f"C{bn}" for bn in sorted(eff_c_map.keys()) if eff_c_map[bn] == 1)
        _blit_clipped_bits_str(
            ",".join(eff_tok_parts) if eff_tok_parts else "(none)",
            eff_row_y,
            eff_row_h,
            (155, 198, 225) if eff_tok_parts else (80, 90, 108),
            "EFF active bits",
        )

        # Draw CFG row (2x2 pixel markers)
        cfg_dot_y = cfg_row_y + (cfg_row_h - dot_sz) // 2
        for bn, cx in bit_x_map:
            lt, b_col, desc = _cfg_bit_info(bn)
            if lt is not None:
                # 4x4 soft halo + 2x2 bright pixel for configured bit
                pygame.draw.rect(self.screen, (b_col[0] // 3, b_col[1] // 3, b_col[2] // 3), (cx, cfg_dot_y - 1, 4, 4))
                pygame.draw.rect(self.screen, b_col, (cx + 1, cfg_dot_y, dot_sz, dot_sz))
            else:
                pygame.draw.rect(self.screen, (28, 34, 46), (cx + 1, cfg_dot_y, dot_sz, dot_sz))
            if cx <= mx < cx + bit_pitch and cfg_row_y <= my < cfg_row_y + cfg_row_h:
                hover_col_x = cx
                bnum = ctc_n_to_bit_num(bn)
                hover_detail = f"Bit {bn} (raw b{bnum}) | {'CFG: ' + desc if desc else 'Unconfigured'}"

        # Draw EFF (K|C) row (2x2 pixel markers)
        eff_dot_y = eff_row_y + (eff_row_h - dot_sz) // 2
        for bn, cx in bit_x_map:
            kv = eff_k_map.get(bn)
            cv = eff_c_map.get(bn)
            lt, _, desc = _cfg_bit_info(bn)
            if lt is not None:
                entries = cfg_bits.get(bn, [])
                lset = {e["letter"] for e in entries}
                if "" in lset or ("K" in lset and "C" in lset):
                    ev = 1 if (kv == 1 or cv == 1) else (0 if (kv is not None or cv is not None) else None)
                elif "K" in lset or "Z" in lset:
                    ev = kv
                elif "C" in lset:
                    ev = cv
                else:
                    ev = None
                b_col, p_col, z_col = _role_palette(lt)
                pix_col = (24, 28, 38) if ev is None else (b_col if ev == 1 else z_col)
            else:
                ev = 1 if (kv == 1 or cv == 1) else (0 if (kv is not None or cv is not None) else None)
                pix_col = (24, 28, 38) if ev is None else ((98, 128, 162) if ev == 1 else (32, 38, 48))
            pygame.draw.rect(self.screen, pix_col, (cx + 1, eff_dot_y, dot_sz, dot_sz))
            if cx <= mx < cx + bit_pitch and eff_row_y <= my < eff_row_y + eff_row_h:
                hover_col_x = cx
                bnum = ctc_n_to_bit_num(bn)
                ks = "-" if kv is None else str(kv)
                cs = "-" if cv is None else str(cv)
                hover_detail = f"Bit {bn} (raw b{bnum}) | Latest K={ks} C={cs}" + (f" | CFG: {desc}" if desc else "")

        # Draw Last Received CTC Messages (all 128 bits as 2x2 pixels in one row each!)
        ry = pkt_y0
        if not rows_newest:
            msg = "No CTC packets received yet for this CTC ID." if el_cid else "No CTC ID configured (set in Inspector)."
            self.screen.blit(f_xs.render(msg, True, (140, 155, 175)), (px + 8, ry + 1))
        else:
            for p_idx, row in enumerate(rows_newest):
                pkt = row["pkt"]
                kc = row["kc"]
                bmap = row["bmap"]
                changed = row["changed"]
                eff_tag = row["eff_tag"]
                eff_col = row["eff_col"]

                ts_val = float(pkt.get("ts", 0.0) or 0.0)
                t_str = time.strftime("%H:%M:%S", time.localtime(ts_val)) if ts_val > 0 else "--:--:--"

                # Compact left metadata: #1 14:52:01 [K] OCC
                kc_col = COL_K_BRIGHT if kc == "K" else (COL_C_BRIGHT if kc == "C" else (150, 165, 185))
                self.screen.blit(f_xs.render(f"#{p_idx + 1} {t_str}", True, (168, 186, 208)), (px + 8, ry + 1))
                kc_rect = pygame.Rect(px + 72, ry + 1, 14, pkt_row_h - 2)
                pygame.draw.rect(self.screen, (kc_col[0] // 4, kc_col[1] // 4, kc_col[2] // 4), kc_rect, border_radius=2)
                pygame.draw.rect(self.screen, kc_col, kc_rect, 1, border_radius=2)
                ks_s = f_xs_b.render(kc[:1], True, kc_col)
                self.screen.blit(ks_s, (kc_rect.x + (kc_rect.width - ks_s.get_width()) // 2, kc_rect.y + 1))
                self.screen.blit(f_xs_b.render(eff_tag[:9], True, eff_col), (px + 90, ry + 1))

                # 128 bits rendered as 2x2 pixels (static = pale, changed = bright!)
                dot_y = ry + (pkt_row_h - dot_sz) // 2
                for bn, cx in bit_x_map:
                    bv = bmap.get(bn)
                    is_chg = bn in changed
                    is_cfg = bn in cfg_bits
                    applies, role_lt = _bit_applies_to_kc(bn, kc)

                    if bv is None:
                        pix_col = (22, 26, 36)
                        halo_col = None
                    elif bv == 1:
                        if is_cfg and applies:
                            b_col, p_col, _ = _role_palette(role_lt)
                            pix_col = b_col if is_chg else p_col
                            halo_col = (b_col[0] // 3, b_col[1] // 3, b_col[2] // 3) if is_chg else None
                        elif is_cfg and not applies:
                            pix_col = (170, 180, 198) if is_chg else (96, 104, 118)
                            halo_col = None
                        else:
                            # Unconfigured 1: pale slate-blue when static, bright cyan-white when changed!
                            pix_col = (150, 245, 255) if is_chg else (90, 118, 148)
                            halo_col = (42, 85, 108) if is_chg else None
                    else:
                        # Bit == 0 (both 0 and 1 shown; changed 1->0 is brighter than static 0!)
                        if is_cfg and applies:
                            _, _, z_col = _role_palette(role_lt)
                            pix_col = (165, 210, 228) if is_chg else z_col
                            halo_col = (55, 78, 92) if is_chg else None
                        elif is_cfg and not applies:
                            pix_col = (95, 105, 120) if is_chg else (32, 38, 48)
                            halo_col = None
                        else:
                            pix_col = (145, 105, 122) if is_chg else (32, 38, 48)
                            halo_col = None

                    if halo_col is not None:
                        pygame.draw.rect(self.screen, halo_col, (cx, dot_y - 1, 4, 4))
                    pygame.draw.rect(self.screen, pix_col, (cx + 1, dot_y, dot_sz, dot_sz))

                    if cx <= mx < cx + bit_pitch and ry <= my < ry + pkt_row_h:
                        hover_col_x = cx
                        bnum = ctc_n_to_bit_num(bn)
                        _, _, desc = _cfg_bit_info(bn)
                        chg_s = " [CHANGED]" if is_chg else " [static]"
                        match_s = (
                            "MATCHED" if (is_cfg and applies) else
                            ("IGNORED(dir)" if is_cfg else "uncfg")
                        )
                        cfg_s = f" | CFG:{desc}" if desc else ""
                        hover_detail = (
                            f"Bit {bn} (b{bnum})={bv}{chg_s} | #{p_idx + 1} [{kc}] {t_str} -> {eff_tag} ({match_s}){cfg_s}"
                        )

                # Right of dots: actual active K/C bits string for this packet (respects display-only LSB flip)
                if bmap:
                    kc_pfx = kc if kc in ("K", "C") else ""
                    active_toks = [f"{kc_pfx}{bn}" for bn in sorted(bmap.keys()) if bmap[bn] == 1]
                    pkt_bits_str = ",".join(active_toks) if active_toks else "(all 0)"
                else:
                    pkt_bits_str = str(pkt.get("str_rules") or ",".join(pkt.get("tokens") or []) or "(all 0)")
                str_col = (140, 225, 245) if kc == "K" else ((248, 198, 110) if kc == "C" else (180, 195, 215))
                if pkt_bits_str == "(all 0)":
                    str_col = (85, 95, 112)
                _blit_clipped_bits_str(pkt_bits_str, ry, pkt_row_h, str_col, f"#{p_idx + 1} [{kc}] {t_str}")
                ry += pkt_row_h

        # Vertical hairline on hovered bit column for instant alignment check
        if hover_col_x is not None:
            pygame.draw.rect(self.screen, (255, 255, 255), (hover_col_x, cfg_row_y - 1, bit_pitch, grid_bot_y - cfg_row_y + 1), 1)

        # Compact Footer: hovered bit readout OR color legend
        fy = py + panel_h - footer_h + 3
        pygame.draw.line(self.screen, (40, 58, 82), (px + 6, fy - 3), (px + panel_w - 6, fy - 3), 1)
        if hover_detail:
            self.screen.blit(f_xs_b.render(hover_detail[:112], True, (235, 245, 255)), (px + 8, fy + 2))
        else:
            legend = [
                ("K:Ind", COL_K_BRIGHT),
                ("C:Cmd", COL_C_BRIGHT),
                ("*:K|C", COL_ANY_BRIGHT),
                ("Z:OOS", COL_Z_BRIGHT),
                ("Pale=Static", (125, 145, 168)),
                ("Bright=Changed", (150, 245, 255)),
                ("| Hover bit / Flip LSB / Drag / C=Close", COLOR_TEXT_DIM),
            ]
            lx_cur = px + 8
            for l_txt, l_col in legend:
                ls = f_xs_b.render(l_txt, True, l_col) if l_col != COLOR_TEXT_DIM else f_xs.render(l_txt, True, l_col)
                if lx_cur + ls.get_width() > px + panel_w - 6:
                    break
                self.screen.blit(ls, (lx_cur, fy + 2))
                lx_cur += ls.get_width() + 9

    def _open_wiu_research_for(self, wiu_id_str: str, elem_id: Optional[str] = None):
        """Opens the PTC WIU Bit Research Panel for `wiu_id_str` (mapped or unmapped)."""
        wid_clean = str(wiu_id_str or "").strip()
        if not wid_clean:
            return
        state = self.current_state()
        if elem_id is None and state:
            # Auto-link first matching layout element if one exists (for 1-click Try Live)
            elements = state.get("elements", {})
            for eid, el in elements.items():
                ewid = el.get("wiu_id")
                if ewid is not None and str(ewid).strip() == wid_clean:
                    elem_id = eid
                    break
        self.wiu_panel_wiu_id = wid_clean
        self.wiu_panel_elem_id = elem_id
        self.wiu_panel_probe_bit = None
        if wid_clean.lstrip("-").isdigit():
            self._pin_research_target_async(f"PIN_RESEARCH_WIU {wid_clean}")
        self.status_toast = f"WIU Research Panel opened for WIU {wid_clean} (click bit to pin probe, P/Esc to close)"

    def _toggle_wiu_research_panel(self):
        """Toggles the PTC WIU Bit Research Panel ('p' hotkey) for selected/hovered element or hovered WIU Table row."""
        state = self.current_state()
        if not state:
            self.wiu_panel_wiu_id = None
            return
        mx, my = pygame.mouse.get_pos()
        # 1. If hovering a WIU Address Table row, target that WIU directly
        if self.hovered_wiu_row and not self.hovered_wiu_row.get("is_ctc"):
            wid_str = str(self.hovered_wiu_row.get("wid") or "").strip()
            if wid_str:
                if self.wiu_panel_wiu_id == wid_str:
                    self.wiu_panel_wiu_id = None
                    self.wiu_panel_elem_id = None
                    self.status_toast = "WIU Research Panel closed"
                else:
                    self._open_wiu_research_for(wid_str, elem_id=None)
                return

        # 2. Otherwise target selected or hovered layout element with a wiu_id
        target_id = self.selected_id or self.pick_element_at_screen(mx, my)
        elements = state.get("elements", {})
        if target_id and target_id in elements:
            el = elements[target_id]
            ewid = el.get("wiu_id")
            if ewid is None and el.get("elem_type") == "base":
                ewid = el.get("radio_id")
            if ewid is not None and str(ewid).strip():
                wid_str = str(ewid).strip()
                if self.wiu_panel_wiu_id == wid_str and self.wiu_panel_elem_id == target_id:
                    self.wiu_panel_wiu_id = None
                    self.wiu_panel_elem_id = None
                    self.status_toast = "WIU Research Panel closed"
                else:
                    self._open_wiu_research_for(wid_str, elem_id=target_id)
                return
        if self.wiu_panel_wiu_id:
            self.wiu_panel_wiu_id = None
            self.wiu_panel_elem_id = None
            self.status_toast = "WIU Research Panel closed"
        else:
            self.status_toast = "Select/hover a WIU element or click a WIU Table row, then press 'P'"

    def _export_wiu_discovery_from_engine(self):
        """Requests Engine to export discovered WIU addresses, bit candidates & confirmed ground truth for Creator."""
        resp = self._send_engine_command("EXPORT_WIU_DISCOVERY")
        if resp and resp.get("ok"):
            cnt = int(resp.get("wiu_count", 0))
            conf_cnt = int(resp.get("confirmed_count", 0))
            fp = os.path.basename(str(resp.get("filepath") or "wiu_discovery.json"))
            conf_tag = f", {conf_cnt} confirmed ground-truth" if conf_cnt > 0 else ""
            self.status_toast = f"Exported {cnt} WIU discoveries{conf_tag} -> {fp} (ready for ApexBOSCreator)"
        else:
            err = resp.get("error") if isinstance(resp, dict) else "Engine unreachable"
            self.status_toast = f"WIU discovery export failed: {err}"

    def _apply_wiu_panel_probe_override(self):
        """Applies the pinned probe bit offset as a live session-only Temp Override on the linked layout element."""
        if not self.wiu_panel_elem_id or self.wiu_panel_probe_bit is None:
            self.status_toast = "Click a bit column first to select a probe offset"
            return
        state = self.current_state()
        if not state:
            return
        el = state.get("elements", {}).get(self.wiu_panel_elem_id)
        if not el:
            return
        etype = str(el.get("elem_type") or "").lower()
        off = int(self.wiu_panel_probe_bit)
        ovr = {"id": self.wiu_panel_elem_id}
        if self.wiu_panel_wiu_id and str(self.wiu_panel_wiu_id).lstrip("-").isdigit():
            ovr["wiu_id"] = int(self.wiu_panel_wiu_id)
        if etype == "signal":
            ovr["sig_bit_offset"] = off
            fld_lbl = f"sig_bit_offset={off}"
        elif etype == "turnout":
            ovr["cmd_bit_offset"] = off
            fld_lbl = f"cmd_bit_offset={off}"
        elif etype == "track":
            ovr["occ_bit_offset"] = off
            fld_lbl = f"occ_bit_offset={off}"
        else:
            self.status_toast = f"Element '{self.wiu_panel_elem_id}' does not support bit offset override"
            return
        self._send_temp_override_to_engine("SET_TEMP_OVERRIDE", ovr)
        # Update local state optimistically
        for k, v in ovr.items():
            if k != "id":
                el[k] = v
        self.status_toast = f"Temp Override applied on {self.wiu_panel_elem_id}: {fld_lbl} (live preview)"

    def _toggle_wiu_lock_field(self, kind: str):
        """
        Pins/unpins a known field ('sig', 'sw', 'occ') at `self.wiu_panel_probe_bit` (or 'clear' to reset),
        constraining the 1D DP bit classifier so remaining neighboring bits snap to optimal boundaries live.
        """
        wid = str(self.wiu_panel_wiu_id or "").strip()
        if not wid:
            return
        if kind == "clear":
            self.wiu_panel_locked_fields.pop(wid, None)
            self.status_toast = f"WIU {wid}: cleared all locked fields (reverted to auto DP)"
            return
        if self.wiu_panel_probe_bit is None:
            self.status_toast = "Click a bit column first to choose an offset to lock"
            return
        off = int(self.wiu_panel_probe_bit)
        w_map = {"sig": 5, "sw": 2, "occ": 1}
        if kind not in w_map:
            return
        w_new = w_map[kind]
        cur = list(self.wiu_panel_locked_fields.get(wid) or [])
        # Toggle off if exact same lock already exists
        exact = [lf for lf in cur if lf.get("kind") == kind and int(lf.get("offset", -1)) == off]
        if exact:
            cur = [lf for lf in cur if not (lf.get("kind") == kind and int(lf.get("offset", -1)) == off)]
            if cur:
                self.wiu_panel_locked_fields[wid] = cur
            else:
                self.wiu_panel_locked_fields.pop(wid, None)
            self.status_toast = f"WIU {wid}: unlocked {kind.upper()}@{off}"
            return
        # Remove any existing locks whose bit span overlaps [off .. off + w_new - 1]
        new_end = off + w_new
        kept = []
        for lf in cur:
            lo = int(lf.get("offset", -1))
            lw = w_map.get(str(lf.get("kind") or ""), 1)
            if new_end <= lo or off >= lo + lw:
                kept.append(lf)
        kept.append({"kind": kind, "offset": off})
        kept.sort(key=lambda lf: int(lf["offset"]))
        self.wiu_panel_locked_fields[wid] = kept
        self.status_toast = f"WIU {wid}: locked {kind.upper()}@{off} — DP re-solved remaining bits ({len(kept)} locked)"

    @staticmethod
    def _wiu_lamp_rgb(color_name: Optional[str]) -> Tuple[int, int, int]:
        c = str(color_name or "").lower()
        if "green" in c:
            return (55, 240, 105)
        if "yellow" in c:
            return (255, 215, 45)
        if "red" in c:
            return (255, 70, 70)
        if "lunar" in c:
            return (210, 235, 255)
        if "black" in c or "dark" in c:
            return (50, 55, 65)
        return (215, 75, 230)

    def draw_wiu_research_panel(self, state: Optional[dict], ref_now: float):
        """
        PTC WIU Bit Research Panel (invoked with 'p' on a WIU element or by clicking any WIU Table row):
          - Shows change-deduplicated `_packet_rules_` transition history (static=pale, flipped=bright).
          - Overlays layout-mapped bit ranges (SIG/SW/OCC/OVERLAP) vs 1D DP auto-classified 5b/2b/1b fields.
          - Supports railroad-specific `signals_NNN.json` decoding and interactive user Field Locking
            ([+Sig] / [+Sw] / [+Occ] / [Clr]) that constrains the DP solver live on remaining bits.
          - Interactive bit-offset probe (hover or click to pin) with 1-click [Try @i] live Temp Override
            and [Export] discovery JSON for ApexBOSCreator.
        """
        self.wiu_panel_bit_rects = []
        self.wiu_panel_try_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_panel_lock_btn_rects = {}
        if not state or not self.wiu_panel_wiu_id:
            self.wiu_panel_rect = pygame.Rect(0, 0, 0, 0)
            return

        wid_str = str(self.wiu_panel_wiu_id)
        wiu_res_all = (state.get("wiu_research") or {}).get("wius", {})
        live_wdata = wiu_res_all.get(wid_str) or {}
        wiu_using_held = False
        if live_wdata.get("transitions"):
            wdata = live_wdata
            tr_live = live_wdata.get("transitions") or ()
            w_sig = (id(live_wdata), len(tr_live), tr_live[-1].get("last_ts") if tr_live else None, tr_live[-1].get("count") if tr_live else None)
            wsrc = getattr(self, "_wiu_panel_last_wdata_src", None)
            if wsrc is None or wsrc.get(wid_str) != w_sig or wid_str not in self._wiu_panel_last_wdata:
                self._wiu_panel_last_wdata[wid_str] = copy.deepcopy(live_wdata)
                if wsrc is not None:
                    wsrc[wid_str] = w_sig
        elif self._wiu_panel_last_wdata.get(wid_str):
            wdata = self._wiu_panel_last_wdata[wid_str]
            wiu_using_held = True
        else:
            wdata = live_wdata
        transitions = list(wdata.get("transitions") or [])
        ever_changed = set(int(b) for b in (wdata.get("ever_changed") or []))
        raw_rr_tbl = wdata.get("signal_table") or {}
        rr_sig_tbl = {int(k): v for k, v in raw_rr_tbl.items() if str(k).isdigit()} if isinstance(raw_rr_tbl, dict) else {}
        if not rr_sig_tbl:
            rr_sig_tbl = DEFAULT_SIGNAL_TABLE

        user_locks = list(self.wiu_panel_locked_fields.get(wid_str) or [])
        if user_locks and transitions:
            re_anal = analyze_wiu_bit_fields(transitions, signal_table=rr_sig_tbl, locked_fields=user_locks)
            sug_sigs = list(re_anal.get("suggested_signals") or [])
            sug_sws = list(re_anal.get("suggested_switches") or [])
            sug_occs = list(re_anal.get("suggested_occs") or [])
        else:
            sug_sigs = list(wdata.get("suggested_signals") or [])
            sug_sws = list(wdata.get("suggested_switches") or [])
            sug_occs = list(wdata.get("suggested_occs") or [])
        ctc_matches = list(wdata.get("ctc_matches") or [])

        # Determine bit width (fallback to 16 if no payload captured yet)
        base_bits = int(wdata.get("base_bits") or 0)
        if base_bits <= 0 and transitions:
            base_bits = max(int(t.get("base_bits") or len(str(t.get("bits_bin") or ""))) for t in transitions)
        base_bits = max(8, min(64, base_bits if base_bits > 0 else 16))

        # Collect layout elements bound to this WIU to draw mapped-bit overlay
        elements = state.get("elements", {})
        mapped_bits: Dict[int, List[Tuple[str, str]]] = {}
        bound_elems: List[str] = []
        for eid, el in elements.items():
            ewid = el.get("wiu_id")
            if ewid is None or str(ewid).strip() != wid_str:
                continue
            bound_elems.append(eid)
            et = str(el.get("elem_type") or "").lower()
            if et == "signal" and el.get("sig_bit_offset") is not None:
                o = int(el["sig_bit_offset"])
                for k in range(o, min(base_bits, o + 5)):
                    mapped_bits.setdefault(k, []).append(("SIG", eid))
            elif et == "turnout" and el.get("cmd_bit_offset") is not None:
                o = int(el["cmd_bit_offset"])
                for k in range(o, min(base_bits, o + 2)):
                    mapped_bits.setdefault(k, []).append(("SW", eid))
            if el.get("has_occ_bit") and el.get("occ_bit_offset") is not None:
                o = int(el["occ_bit_offset"])
                if 0 <= o < base_bits:
                    mapped_bits.setdefault(o, []).append(("OCC", eid))

        # Build auto-suggestion lookup by bit index
        sug_by_bit: Dict[int, Tuple[str, dict]] = {}
        for item in sug_sigs:
            for k in range(item["offset"], min(base_bits, item["offset"] + 5)):
                sug_by_bit[k] = ("SIG", item)
        for item in sug_sws:
            for k in range(item["offset"], min(base_bits, item["offset"] + 2)):
                sug_by_bit.setdefault(k, ("SW", item))
        for item in sug_occs:
            o = item["offset"]
            if 0 <= o < base_bits:
                sug_by_bit.setdefault(o, ("OCC", item))

        f_xs = self._get_adjusted_font(9, bold=False)
        f_xs_b = self._get_adjusted_font(9, bold=True)
        f_sm = self._get_adjusted_font(10, bold=False)
        f_sm_b = self._get_adjusted_font(10, bold=True)

        addr_wius = (state.get("address_table") or {}).get("wius", {})
        live_winfo = addr_wius.get(wid_str) or {}
        if live_winfo:
            winfo = live_winfo
            wi_src = getattr(self, "_wiu_panel_last_winfo_src", None)
            wi_sig = id(live_winfo)
            if wi_src is None or wi_src.get(wid_str) != wi_sig or wid_str not in self._wiu_panel_last_winfo:
                self._wiu_panel_last_winfo[wid_str] = copy.deepcopy(live_winfo)
                if wi_src is not None:
                    wi_src[wid_str] = wi_sig
        else:
            winfo = self._wiu_panel_last_winfo.get(wid_str) or {}
        rr_name = str(winfo.get("rr_name") or (self.rrdata.get(wid_str[1:4]) if len(wid_str) >= 4 else "") or "PTC")
        wiu_name = str(winfo.get("wiu_name") or self.lookup_wiu_name(wid_str) or "")
        chg_total = int(wdata.get("change_count") or winfo.get("change_count") or max(0, len(transitions) - 1))

        # Panel geometry: dynamically sizes cell pitch so 16..64 bits fit comfortably in one row
        left_col_w = 136
        cell_w = 14 if base_bits <= 32 else (11 if base_bits <= 48 else 9)
        nibble_gap = 3
        grid_w = base_bits * cell_w + ((base_bits - 1) // 4) * nibble_gap
        right_col_w = 195
        panel_w = min(self.width - 16, max(640, left_col_w + grid_w + right_col_w + 26))
        if left_col_w + grid_w + right_col_w + 26 > panel_w:
            right_col_w = max(110, panel_w - left_col_w - grid_w - 26)

        hdr_h = 56
        idx_row_h = 14
        map_row_h = 14
        sug_row_h = 13
        row_h = 15
        rows_desc = list(reversed(transitions[-8:]))
        n_rows = max(1, len(rows_desc))
        probe_h = 48
        panel_h = min(self.height - 70, hdr_h + idx_row_h + map_row_h + sug_row_h + n_rows * row_h + probe_h + 12)

        if self.wiu_panel_pos is None:
            px = max(10, (self.width - panel_w) // 2)
            py = max(52, (self.height - panel_h) // 2)
        else:
            px, py = self.wiu_panel_pos
        px = min(max(8, px), max(8, self.width - panel_w - 8))
        py = min(max(50, py), max(50, self.height - panel_h - 36))
        self.wiu_panel_pos = (px, py)
        self.wiu_panel_rect = pygame.Rect(px, py, panel_w, panel_h)

        # Panel frame (cached)
        bg_surf = self._get_panel_bg_surface(
            panel_w, panel_h, (12, 17, 26, 246), (70, 215, 255), hdr_h=23, hdr_rgba=(20, 32, 50, 255), border_radius=6
        )
        self.screen.blit(bg_surf, (px, py))

        # Title bar + [Timeline] [Export] [Close]
        title_name = f" ({wiu_name[:22]})" if wiu_name else ""
        held_tag = " [held]" if wiu_using_held else ""
        title_txt = f"WIU Research: {wid_str}{title_name} [{rr_name}, {base_bits}b, {chg_total} chg]{held_tag}"
        self.screen.blit(f_sm_b.render(title_txt[:66], True, (90, 235, 255)), (px + 8, py + 5))

        close_w, exp_w, tl_w = 50, 62, 66
        self.wiu_panel_close_rect = pygame.Rect(px + panel_w - close_w - 6, py + 3, close_w, 18)
        self.wiu_panel_export_rect = pygame.Rect(self.wiu_panel_close_rect.x - exp_w - 5, py + 3, exp_w, 18)
        self.wiu_panel_timeline_rect = pygame.Rect(self.wiu_panel_export_rect.x - tl_w - 5, py + 3, tl_w, 18)

        for r_btn, lbl, bg_c, bd_c, fg_c in (
            (self.wiu_panel_timeline_rect, "Timeline", (24, 60, 88) if self.wiu_timeline_open else (26, 40, 60), (70, 195, 245), (210, 240, 255)),
            (self.wiu_panel_export_rect, "Export", (26, 68, 48), (75, 215, 130), (215, 255, 225)),
            (self.wiu_panel_close_rect, "Close", (130, 40, 44), COLOR_HUD_BORDER, (255, 255, 255)),
        ):
            pygame.draw.rect(self.screen, bg_c, r_btn, border_radius=3)
            pygame.draw.rect(self.screen, bd_c, r_btn, 1, border_radius=3)
            bs = f_xs_b.render(lbl, True, fg_c)
            self.screen.blit(bs, (r_btn.x + (r_btn.width - bs.get_width()) // 2, r_btn.y + 4))

        # Sub-header line 1: Bound layout elements + lock indicator
        linked_el = elements.get(self.wiu_panel_elem_id) if self.wiu_panel_elem_id else None
        if linked_el:
            el_info = f"Linked: {self.wiu_panel_elem_id} ({str(linked_el.get('elem_type', '')).upper()})"
            if bound_elems and len(bound_elems) > 1:
                el_info += f" | All on WIU: {', '.join(bound_elems[:5])}"
        elif bound_elems:
            el_info = f"Layout Elements: {', '.join(bound_elems[:6])}"
        else:
            el_info = "Unmapped WIU (pin any bit + lock known Sig/Sw/Occ to refine DP, or Export for Creator)"
        if user_locks:
            el_info += f"  [Locked: {len(user_locks)}]"
        obs_by = list(wdata.get("observed_by_trains") or [])
        if obs_by:
            ot_s = ", ".join(f"{o.get('train_name', o.get('obs_id'))}({o.get('direction')})->{o.get('candidate_elem') or '?'}" for o in obs_by[:2])
            el_info += f"  | Obs: {ot_s}"
        self.screen.blit(f_xs_b.render(el_info[:114], True, (215, 232, 248)), (px + 8, py + 27))

        # Sub-header line 2: Auto-classified summary + statistical CTC correlation hint
        sug_parts = []
        if sug_sigs:
            sug_parts.append("Sig@" + ",".join(str(s["offset"]) + ("*" if s.get("locked") else "") for s in sug_sigs[:4]))
        if sug_sws:
            sug_parts.append("Sw@" + ",".join(str(s["offset"]) + ("*" if s.get("locked") else "") for s in sug_sws[:4]))
        if sug_occs:
            sug_parts.append("Occ@" + ",".join(str(o["offset"]) + ("*" if o.get("locked") else "") for o in sug_occs[:4]))
        sug_line = ("DP+Lock: " if user_locks else "Auto DP: ") + (" | ".join(sug_parts) if sug_parts else "Waiting for bit transitions...")
        if ctc_matches:
            top_c = ctc_matches[0]
            lift_s = f", {top_c['lift']}xL" if top_c.get("lift") is not None else ""
            sig_s = f", s{top_c['sigma_dt']}s" if top_c.get("sigma_dt") is not None else f", ~{top_c.get('avg_dt', 0)}s"
            sug_line += f"  ||  CTC: {top_c['ctc_id']} ({top_c['count']}x{lift_s}{sig_s})"
        self.screen.blit(f_xs.render(sug_line[:118], True, (255, 215, 110) if ctc_matches else (160, 210, 235)), (px + 8, py + 41))
        pygame.draw.line(self.screen, (40, 58, 82), (px + 6, py + hdr_h - 2), (px + panel_w - 6, py + hdr_h - 2), 1)

        # Bit column x positions
        grid_x0 = px + left_col_w + 8
        right_x0 = grid_x0 + grid_w + 10
        idx_y = py + hdr_h
        map_y = idx_y + idx_row_h
        sug_y = map_y + map_row_h
        rows_y0 = sug_y + sug_row_h
        grid_bot_y = rows_y0 + n_rows * row_h

        bit_xs: List[int] = []
        for i in range(base_bits):
            bx = grid_x0 + i * cell_w + (i // 4) * nibble_gap
            bit_xs.append(bx)
            col_r = pygame.Rect(bx, idx_y, cell_w, grid_bot_y - idx_y)
            self.wiu_panel_bit_rects.append((i, col_r))

        mx, my = pygame.mouse.get_pos()
        hovered_bit: Optional[int] = None
        for i, bx in enumerate(bit_xs):
            if bx <= mx < bx + cell_w and idx_y <= my < grid_bot_y:
                hovered_bit = i
                break

        # Row labels
        self.screen.blit(f_xs_b.render("Bit Offset (MSB->LSB):", True, (130, 165, 200)), (px + 8, idx_y + 2))
        self.screen.blit(f_xs_b.render("Mapped (Layout):", True, (185, 220, 200)), (px + 8, map_y + 2))
        self.screen.blit(f_xs_b.render("Auto-DP (*=Locked):", True, (230, 210, 145)), (px + 8, sug_y + 1))
        if right_x0 + 50 < px + panel_w:
            self.screen.blit(f_xs_b.render(f"Decoded ({rr_name})", True, (130, 175, 215)), (right_x0, idx_y + 2))

        # Draw bit index numbers, Mapped overlay row, and Auto-Detect row
        for i, bx in enumerate(bit_xs):
            # Subtle nibble alternating tint
            if (i // 4) % 2 == 1:
                pygame.draw.rect(self.screen, (17, 24, 36), (bx, map_y, cell_w, grid_bot_y - map_y))
            # Index header (show all when cell_w>=14, else every 2nd/4th)
            if cell_w >= 14 or i % 2 == 0:
                idx_col = (255, 225, 110) if i in ever_changed else (120, 145, 172)
                s_i = f_xs.render(str(i), True, idx_col)
                self.screen.blit(s_i, (bx + max(0, (cell_w - s_i.get_width()) // 2), idx_y + 2))

            # Mapped layout bit bar
            owners = mapped_bits.get(i)
            if owners:
                if len(owners) > 1:
                    m_col = (240, 70, 220)  # Overlap warning
                    m_ch = "!"
                elif owners[0][0] == "SIG":
                    m_col = (55, 210, 110)
                    m_ch = "S"
                elif owners[0][0] == "SW":
                    m_col = (245, 185, 50)
                    m_ch = "W"
                else:
                    m_col = (245, 85, 85)
                    m_ch = "O"
                pygame.draw.rect(self.screen, m_col, (bx + 1, map_y + 2, cell_w - 2, map_row_h - 4), border_radius=2)
                if cell_w >= 11:
                    cs = f_xs_b.render(m_ch, True, (10, 14, 20))
                    self.screen.blit(cs, (bx + (cell_w - cs.get_width()) // 2, map_y + 2))
            else:
                pygame.draw.rect(self.screen, (30, 38, 52), (bx + 1, map_y + 4, cell_w - 2, map_row_h - 8))

            # Auto-Detect / Locked DP bar
            sug = sug_by_bit.get(i)
            if sug:
                s_kind, s_item = sug
                is_hi = (s_item.get("confidence") == "high")
                is_locked = bool(s_item.get("locked"))
                if s_kind == "SIG":
                    sc = (40, 220, 120) if is_hi else (45, 120, 82)
                    sch = "S"
                elif s_kind == "SW":
                    sc = (255, 195, 55) if is_hi else (138, 110, 52)
                    sch = "W"
                else:
                    sc = (255, 95, 95) if is_hi else (145, 70, 70)
                    sch = "O"
                cell_r = pygame.Rect(bx + 1, sug_y + 2, cell_w - 2, sug_row_h - 4)
                pygame.draw.rect(self.screen, sc, cell_r, 0 if (is_hi or is_locked) else 1, border_radius=2)
                if is_locked:
                    pygame.draw.rect(self.screen, (255, 255, 255), cell_r, 1, border_radius=2)
                if (is_hi or is_locked) and cell_w >= 11:
                    cs = f_xs_b.render(sch, True, (10, 14, 20))
                    self.screen.blit(cs, (bx + (cell_w - cs.get_width()) // 2, sug_y + 1))

        # Draw change-deduplicated transition rows (newest on top)
        if not rows_desc:
            self.screen.blit(f_xs.render("No 0x33/0x34 payload transitions recorded yet for this WIU.", True, (150, 165, 185)), (px + 8, rows_y0 + 2))
        else:
            for r_idx, tr in enumerate(rows_desc):
                ry = rows_y0 + r_idx * row_h
                if r_idx % 2 == 1:
                    pygame.draw.rect(self.screen, (16, 22, 33), (px + 6, ry, panel_w - 12, row_h))
                ts_val = float(tr.get("ts") or 0.0)
                t_str = time.strftime("%H:%M:%S", time.localtime(ts_val)) if ts_val > 0 else "--:--:--"
                cnt = int(tr.get("count") or 1)
                chg_set = set(int(b) for b in (tr.get("changed_bits") or []))
                lbl_l = f"{t_str} x{cnt:<3} d{len(chg_set)}"
                self.screen.blit(f_xs.render(lbl_l, True, (220, 238, 255) if r_idx == 0 else (155, 175, 198)), (px + 8, ry + 2))

                bstr = str(tr.get("bits_bin") or "").zfill(base_bits)[-base_bits:]
                for i, bx in enumerate(bit_xs):
                    bit_v = bstr[i]
                    is_chg = (i in chg_set)
                    is_ever = (i in ever_changed)
                    if bit_v == "1":
                        bg_c = (0, 240, 255) if is_chg else ((95, 185, 205) if is_ever else (58, 102, 122))
                        fg_c = (8, 14, 22)
                    else:
                        bg_c = (155, 65, 45) if is_chg else ((34, 46, 62) if is_ever else (24, 30, 42))
                        fg_c = (255, 230, 210) if is_chg else (100, 118, 140)
                    pygame.draw.rect(self.screen, bg_c, (bx + 1, ry + 2, cell_w - 2, row_h - 4), border_radius=2)
                    if cell_w >= 11:
                        bs = f_xs_b.render(bit_v, True, fg_c) if is_chg else f_xs.render(bit_v, True, fg_c)
                        self.screen.blit(bs, (bx + (cell_w - bs.get_width()) // 2, ry + 2))

                # Right-side compact decoded summary for this transition (using railroad-specific signal table)
                if right_x0 + 40 < px + panel_w - 6:
                    dec_parts = []
                    for s_it in sug_sigs[:2]:
                        so = s_it["offset"]
                        if so + 5 <= len(bstr):
                            sv = int(bstr[so : so + 5], 2)
                            asp = rr_sig_tbl.get(sv, "?")
                            top_c = resolve_signal_lamp_aspect(asp, "top") or "?"
                            dec_parts.append(f"S@{so}:{sv}({top_c[:3]})")
                    for w_it in sug_sws[:2]:
                        wo = w_it["offset"]
                        if wo + 2 <= len(bstr):
                            wv = int(bstr[wo : wo + 2], 2)
                            w_lbl = {0: "OOC", 1: "NRM", 2: "REV", 3: "INV"}.get(wv, "?")
                            dec_parts.append(f"W@{wo}:{w_lbl}")
                    for o_it in sug_occs[:2]:
                        oo = o_it["offset"]
                        if oo < len(bstr):
                            dec_parts.append(f"O@{oo}:{bstr[oo]}")
                    sum_txt = " ".join(dec_parts) if dec_parts else f"0x{tr.get('rules_hex', '')}"
                    clip_r = pygame.Rect(right_x0, ry, max(40, px + panel_w - 8 - right_x0), row_h)
                    prev_clip = self.screen.get_clip()
                    self.screen.set_clip(clip_r)
                    self.screen.blit(f_xs.render(sum_txt, True, (190, 225, 245)), (right_x0, ry + 2))
                    self.screen.set_clip(prev_clip)

        # Highlight active probe window (hovered bit or pinned bit)
        probe_bit = hovered_bit if hovered_bit is not None else self.wiu_panel_probe_bit
        if probe_bit is not None and 0 <= probe_bit < base_bits:
            bx = bit_xs[probe_bit]
            pygame.draw.rect(self.screen, (255, 255, 255), (bx, idx_y, cell_w, grid_bot_y - idx_y), 1)
            # Subtle 5-bit window bracket showing signal span [probe_bit..probe_bit+4]
            if probe_bit + 4 < base_bits:
                bx_end = bit_xs[probe_bit + 4] + cell_w
                pygame.draw.line(self.screen, (75, 235, 130), (bx, idx_y - 1), (bx_end, idx_y - 1), 2)

        # Bottom Interactive 1b / 2b / 5b Probe Bar + [+Sig]/[+Sw]/[+Occ]/[Clr] + [Try @i]
        py_probe = py + panel_h - probe_h
        pygame.draw.line(self.screen, (40, 58, 82), (px + 6, py_probe), (px + panel_w - 6, py_probe), 1)

        if probe_bit is not None and rows_desc:
            latest_bin = str(rows_desc[0].get("bits_bin") or "").zfill(base_bits)[-base_bits:]
            occ_v = latest_bin[probe_bit]
            sw_txt = "n/a"
            if probe_bit + 2 <= base_bits:
                sw_val = int(latest_bin[probe_bit : probe_bit + 2], 2)
                sw_txt = f"{latest_bin[probe_bit:probe_bit+2]}={TURNOUT_VALUE_DESC.get(sw_val, '?')[:7]}"
            sig_txt = "n/a"
            sig_lamp_col = None
            if probe_bit + 5 <= base_bits:
                sig_val = int(latest_bin[probe_bit : probe_bit + 5], 2)
                asp_str = rr_sig_tbl.get(sig_val, "top:mg")
                sig_lamp_col = self._wiu_lamp_rgb(resolve_signal_lamp_aspect(asp_str, "top"))
                sig_txt = f"{sig_val} ({asp_str[:22]})"

            pin_tag = "[PIN]" if (self.wiu_panel_probe_bit == probe_bit and hovered_bit is None) else ""
            l1 = f"Probe @b{probe_bit}{pin_tag}:  1b Occ={occ_v}  |  2b Sw={sw_txt}  |  5b Sig={sig_txt}"
            self.screen.blit(f_xs_b.render(l1[:104], True, (235, 245, 255)), (px + 8, py_probe + 5))
            if sig_lamp_col is not None:
                pygame.draw.circle(self.screen, sig_lamp_col, (px + panel_w - 14, py_probe + 10), 5)

            # Right-aligned action buttons on probe row 2: [+Sig] [+Sw] [+Occ] [Clr] [Try @i]
            cur_rx = px + panel_w - 8
            btn_y = py_probe + 22
            btn_h = 19
            if linked_el and self.wiu_panel_probe_bit is not None:
                try_w = 64
                cur_rx -= try_w
                self.wiu_panel_try_rect = pygame.Rect(cur_rx, btn_y, try_w, btn_h)
                pygame.draw.rect(self.screen, (28, 95, 58), self.wiu_panel_try_rect, border_radius=3)
                pygame.draw.rect(self.screen, (80, 245, 145), self.wiu_panel_try_rect, 1, border_radius=3)
                ts_btn = f_xs_b.render(f"Try @{self.wiu_panel_probe_bit}", True, (230, 255, 235))
                self.screen.blit(ts_btn, (self.wiu_panel_try_rect.x + (try_w - ts_btn.get_width()) // 2, btn_y + 4))
                cur_rx -= 5

            if user_locks:
                clr_w = 34
                cur_rx -= clr_w
                r_clr = pygame.Rect(cur_rx, btn_y, clr_w, btn_h)
                self.wiu_panel_lock_btn_rects["clear"] = r_clr
                pygame.draw.rect(self.screen, (95, 42, 46), r_clr, border_radius=3)
                pygame.draw.rect(self.screen, (220, 110, 110), r_clr, 1, border_radius=3)
                bs = f_xs_b.render("Clr", True, (255, 230, 230))
                self.screen.blit(bs, (r_clr.x + (clr_w - bs.get_width()) // 2, btn_y + 4))
                cur_rx -= 4

            if self.wiu_panel_probe_bit is not None:
                lock_defs = [
                    ("occ", "+Occ", 40, (115, 40, 44), (245, 105, 105), 1),
                    ("sw", "+Sw", 36, (115, 86, 28), (245, 195, 65), 2),
                    ("sig", "+Sig", 38, (28, 86, 52), (65, 225, 125), 5),
                ]
                for lk_k, lk_lbl, lk_w, lk_bg, lk_bd, lk_span in lock_defs:
                    if int(self.wiu_panel_probe_bit) + lk_span > base_bits:
                        continue
                    cur_rx -= lk_w
                    r_lk = pygame.Rect(cur_rx, btn_y, lk_w, btn_h)
                    self.wiu_panel_lock_btn_rects[lk_k] = r_lk
                    is_active_lk = any(lf.get("kind") == lk_k and int(lf.get("offset", -1)) == int(self.wiu_panel_probe_bit) for lf in user_locks)
                    pygame.draw.rect(self.screen, lk_bd if is_active_lk else lk_bg, r_lk, border_radius=3)
                    pygame.draw.rect(self.screen, (255, 255, 255) if is_active_lk else lk_bd, r_lk, 1, border_radius=3)
                    bs = f_xs_b.render(lk_lbl, True, (10, 14, 20) if is_active_lk else (235, 245, 255))
                    self.screen.blit(bs, (r_lk.x + (lk_w - bs.get_width()) // 2, btn_y + 4))
                    cur_rx -= 4

            # Line 2 left side: Observed history values + mapped owner (clipped cleanly before buttons)
            hist_5 = []
            if probe_bit + 5 <= base_bits:
                hist_5 = list(dict.fromkeys(int(str(t.get("bits_bin") or "").zfill(base_bits)[-base_bits:][probe_bit:probe_bit+5], 2) for t in transitions))
            own_list = mapped_bits.get(probe_bit) or []
            own_s = ", ".join(f"{k}:{e}" for k, e in own_list) if own_list else "Unmapped"
            l2 = f"Owner: {own_s} | 5b vals: {hist_5[:6]} | Click bit to pin & lock"
            clip_l2 = pygame.Rect(px + 8, py_probe + 23, max(80, cur_rx - (px + 12)), 18)
            prev_clip = self.screen.get_clip()
            self.screen.set_clip(clip_l2)
            self.screen.blit(f_xs.render(l2, True, (165, 195, 222)), (px + 8, py_probe + 25))
            self.screen.set_clip(prev_clip)
        else:
            help1 = "Hover/click any bit offset to probe 1b Occ / 2b Switch / 5b Signal | Click bit then [+Sig]/[+Sw]/[+Occ] to lock DP"
            help2 = "Static=Pale | Flipped=Bright Cyan/Coral | Click [Export] to save <layout>_wiu_discovery.json for Creator"
            self.screen.blit(f_xs.render(help1[:116], True, (165, 190, 215)), (px + 8, py_probe + 6))
            self.screen.blit(f_xs.render(help2[:116], True, COLOR_TEXT_DIM), (px + 8, py_probe + 25))
            if user_locks:
                clr_w = 40
                r_clr = pygame.Rect(px + panel_w - clr_w - 8, py_probe + 22, clr_w, 19)
                self.wiu_panel_lock_btn_rects["clear"] = r_clr
                pygame.draw.rect(self.screen, (95, 42, 46), r_clr, border_radius=3)
                pygame.draw.rect(self.screen, (220, 110, 110), r_clr, 1, border_radius=3)
                bs = f_xs_b.render("Clr", True, (255, 230, 230))
                self.screen.blit(bs, (r_clr.x + (clr_w - bs.get_width()) // 2, r_clr.y + 4))

    def _apply_inferred_rr_subdiv_to_track(self, info: dict):
        """Applies inferred RR:ID and Subdiv:ID from an unfiltered observed train to its start track as a live Temp Override."""
        tid = str(info.get("track_id") or "").strip()
        if not tid:
            return
        ovr: Dict[str, Any] = {"id": tid}
        rr_s = str(info.get("railroads") or "").strip()
        sub_s = str(info.get("subdivisions") or "").strip()
        if rr_s:
            ovr["railroads"] = rr_s
        if sub_s:
            ovr["subdivisions"] = sub_s
        if len(ovr) <= 1:
            return
        self._send_temp_override_to_engine("SET_TEMP_OVERRIDE", ovr)
        state = self.current_state()
        if state and tid in (state.get("elements") or {}):
            if rr_s:
                state["elements"][tid]["railroads"] = rr_s
            if sub_s:
                state["elements"][tid]["subdivisions"] = sub_s
        self.status_toast = f"Applied inferred RR=[{rr_s or '-'}] Sub=[{sub_s or '-'}] to track {tid} (live filter active)"

    def draw_hovered_discovery_locator(self, state: Optional[dict]):
        """
        Points directly to the Track, Turnout, or Signal on the layout whenever the user hovers over
        a discovered/potential WIU, CTC, or corridor branch row inside the Observed Train Discoveries dialog.
        """
        tgt = getattr(self, "hovered_discovery_target", None)
        if not tgt or not isinstance(state, dict) or not self.wiu_timeline_open:
            return
        if self.train_assign_active or self.show_coverage_map or self.obs_sig_modal_active or self.obs_train_modal_active:
            return
        elements = state.get("elements") or {}
        if not elements:
            return

        matches: List[Tuple[str, dict, str]] = []  # (elem_id, elem_dict, role_tag)
        seen_ids = set()

        mapped_eid = str(tgt.get("mapped_elem") or "").strip()
        if mapped_eid and mapped_eid in elements:
            matches.append((mapped_eid, elements[mapped_eid], "MAPPED"))
            seen_ids.add(mapped_eid)

        # Also check all layout elements bound to this WIU ID or CTC ID
        kind = str(tgt.get("kind") or "WIU").upper()
        item_id = tgt.get("id")
        if item_id:
            if kind == "WIU":
                for eid, el in self._find_layout_elements_for_wiu(item_id, elements):
                    if eid not in seen_ids:
                        matches.append((eid, el, "MAPPED"))
                        seen_ids.add(eid)
            elif kind == "CTC":
                for eid, el in elements.items():
                    if eid not in seen_ids and el.get("ctc_id") and ctc_id_matches(el.get("ctc_id"), str(item_id)):
                        matches.append((eid, el, "MAPPED"))
                        seen_ids.add(eid)

        cand_eid = str(tgt.get("candidate_elem") or "").strip()
        if not matches and cand_eid and cand_eid in elements:
            matches.append((cand_eid, elements[cand_eid], "POTENTIAL"))
            seen_ids.add(cand_eid)
            # Also highlight any signals directly protecting or behind this potential track/turnout
            for eid, el in elements.items():
                if eid in seen_ids or el.get("elem_type") != "signal":
                    continue
                if el.get("protects_element") == cand_eid or el.get("rear_element") == cand_eid:
                    matches.append((eid, el, "CORRIDOR SIG"))
                    seen_ids.add(eid)

        if not matches:
            return

        primary_id, primary_el, primary_role = matches[0]
        lx, ly = self.get_elem_logical_pos(primary_el)
        sx, sy = self.logical_to_screen(lx, ly)

        is_potential = (primary_role == "POTENTIAL")
        theme_rgb = (255, 205, 65) if is_potential else (75, 245, 225)
        badge_bg = (36, 28, 12, 232) if is_potential else (12, 38, 48, 232)
        pulse = (time.time() * 2.5) % 1.0
        overlay = pygame.Surface((self.width, self.height), pygame.SRCALPHA)

        is_offscreen = (sx < 25 or sx > self.width - 25 or sy < 35 or sy > self.height - 35)
        rr = tgt.get("row_rect")
        if is_offscreen:
            csx = max(40, min(self.width - 40, sx))
            csy = max(60, min(self.height - 60, sy))
            if isinstance(rr, pygame.Rect):
                ax = rr.left if csx < rr.left else (rr.right if csx > rr.right else rr.centerx)
                ay = rr.centery
                pygame.draw.line(overlay, (*theme_rgb, 80), (ax, ay), (csx, csy), 3)
                pygame.draw.line(overlay, (255, 255, 255, 190), (ax, ay), (csx, csy), 1)
                pygame.draw.circle(overlay, (*theme_rgb, 240), (ax, ay), 4)
            angle = math.atan2(sy - csy, sx - csx)
            tip_x, tip_y = csx + math.cos(angle) * 16, csy + math.sin(angle) * 16
            p1 = (csx + math.cos(angle + 2.5) * 11, csy + math.sin(angle + 2.5) * 11)
            p2 = (csx + math.cos(angle - 2.5) * 11, csy + math.sin(angle - 2.5) * 11)
            pygame.draw.polygon(overlay, (*theme_rgb, 245), [(tip_x, tip_y), p1, p2])
            tag_txt = f"{primary_role}: {primary_id} ({primary_el.get('elem_type', '').upper()}) (OFF-SCREEN)"
            ts = self.font_sm_bold.render(tag_txt, True, theme_rgb)
            tw, th = ts.get_width() + 14, ts.get_height() + 8
            tx = max(10, min(self.width - tw - 10, csx - tw // 2))
            ty = max(35, min(self.height - th - 35, csy - th - 10))
            pygame.draw.rect(overlay, badge_bg, (tx, ty, tw, th), border_radius=4)
            pygame.draw.rect(overlay, (*theme_rgb, 230), (tx, ty, tw, th), 1, border_radius=4)
            overlay.blit(ts, (tx + 7, ty + 4))
            self.screen.blit(overlay, (0, 0))
            return

        # Highlight all matching Track / Turnout / Signal elements
        for mid, mel, _mrole in matches:
            mlx, mly = self.get_elem_logical_pos(mel)
            msx, msy = self.logical_to_screen(mlx, mly)
            if mel.get("elem_type") == "track":
                p0, p1 = self._get_track_endpoints_logical(mel)
                s0 = self.logical_to_screen(p0[0], p0[1])
                s1 = self.logical_to_screen(p1[0], p1[1])
                bar_w = max(4, int(6 * self.zoom))
                pygame.draw.line(overlay, (*theme_rgb, 80), s0, s1, bar_w + 10)
                pygame.draw.line(overlay, (255, 255, 255, 210), s0, s1, bar_w + 2)
            elif mid != primary_id:
                m_rad = max(5, int(7 * self.zoom))
                pygame.draw.circle(overlay, (*theme_rgb, 75), (msx, msy), m_rad + 3)
                pygame.draw.circle(overlay, (*theme_rgb, 210), (msx, msy), m_rad, 2)

        # Pulsating radar reticle at primary element
        base_r = max(10, int(15 * self.zoom))
        ping_r = base_r + int(22 * pulse * self.zoom)
        ping_alpha = max(0, int(220 * (1.0 - pulse)))
        pygame.draw.circle(overlay, (*theme_rgb, ping_alpha), (sx, sy), ping_r, 2)
        pygame.draw.circle(overlay, (*theme_rgb, 75), (sx, sy), base_r + 4)
        pygame.draw.circle(overlay, (*theme_rgb, 245), (sx, sy), base_r + 1, 2)
        pygame.draw.circle(overlay, (255, 255, 255, 235), (sx, sy), max(2, int(3 * self.zoom)))

        # Leader guide line from hovered Discovery row to primary element on layout
        if isinstance(rr, pygame.Rect):
            if sx < rr.left:
                ax, ay = rr.left, rr.centery
            elif sx > rr.right:
                ax, ay = rr.right, rr.centery
            else:
                ax, ay = rr.centerx, rr.top if sy < rr.top else rr.bottom
            pygame.draw.line(overlay, (*theme_rgb, 75), (ax, ay), (sx, sy), 3)
            pygame.draw.line(overlay, (255, 255, 255, 185), (ax, ay), (sx, sy), 1)
            pygame.draw.circle(overlay, (*theme_rgb, 240), (ax, ay), 4)

        # Callout badge beside target element
        el_type_u = str(primary_el.get("elem_type") or "ELEM").upper()
        el_lbl = f" ({primary_el['label']})" if primary_el.get("label") else ""
        src_lbl = str(tgt.get("label") or f"{kind} {item_id or ''}").strip()
        l1 = f"{primary_role}: {primary_id}{el_lbl} [{el_type_u}]"
        l2 = src_lbl + (f" | +{len(matches) - 1} linked" if len(matches) > 1 else "")
        s1 = self.font_sm_bold.render(l1[:54], True, (255, 255, 255))
        s2 = self.font_sm_thin.render(l2[:58], True, theme_rgb)
        bw = max(s1.get_width(), s2.get_width()) + 14
        bh = s1.get_height() + s2.get_height() + 10
        bx = max(10, min(self.width - bw - 10, sx - bw // 2))
        by = max(48, sy - base_r - bh - 10)
        if by < 50:
            by = min(self.height - bh - 10, sy + base_r + 10)
        pygame.draw.rect(overlay, badge_bg, (bx, by, bw, bh), border_radius=5)
        pygame.draw.rect(overlay, (*theme_rgb, 230), (bx, by, bw, bh), 1, border_radius=5)
        overlay.blit(s1, (bx + 7, by + 4))
        overlay.blit(s2, (bx + 7, by + 6 + s1.get_height()))
        self.screen.blit(overlay, (0, 0))

    def _filter_wiu_timeline_events(
        self,
        timeline: List[dict],
        state: dict,
    ) -> Tuple[List[dict], str, bool]:
        """
        Filters WIU/CTC Timeline events by the combined (Railroad, Subdivision) definitions
        of all active observed trains (falling back to the layout's configured RR/SubDiv when
        no observed train defines one). Recomputes `delta_s` across consecutive kept events so
        inter-bungalow passage intervals stay accurate.
        Returns `(filtered_events, summary_label, has_criteria)`.
        """
        wres_root = state.get("wiu_research") or {}
        observed_trains = list(wres_root.get("observed_trains") or [])
        standalone_signals = list(wres_root.get("observed_signals") or [])

        # Per-train / per-standalone-signal (rrs, subs) filter pairs so multi-source filtering unions cleanly
        # without cross-multiplying Source A's RR with Source B's Subdivision.
        criteria: List[Tuple[List[Tuple[str, int, str]], List[Tuple[str, int, str]]]] = []
        rr_labels: List[str] = []
        sub_labels: List[str] = []
        has_train_crit = False
        has_sig_crit = False

        for ot in observed_trains:
            raw_rrs = ot.get("railroads") or []
            raw_subs = ot.get("subdivisions") or []
            rrs = parse_rr_id_csv(", ".join(str(x) for x in raw_rrs))
            subs = parse_rr_id_csv(", ".join(str(x) for x in raw_subs))
            if rrs or subs:
                criteria.append((rrs, subs))
                has_train_crit = True
                for r in raw_rrs:
                    rs = str(r).strip()
                    if rs and rs not in rr_labels:
                        rr_labels.append(rs)
                for s in raw_subs:
                    ss = str(s).strip()
                    if ss and ss not in sub_labels:
                        sub_labels.append(ss)

        for osig in standalone_signals:
            raw_rrs = osig.get("railroads") or []
            raw_subs = osig.get("subdivisions") or []
            rrs = parse_rr_id_csv(", ".join(str(x) for x in raw_rrs))
            subs = parse_rr_id_csv(", ".join(str(x) for x in raw_subs))
            if rrs or subs:
                criteria.append((rrs, subs))
                has_sig_crit = True
                for r in raw_rrs:
                    rs = str(r).strip()
                    if rs and rs not in rr_labels:
                        rr_labels.append(rs)
                for s in raw_subs:
                    ss = str(s).strip()
                    if ss and ss not in sub_labels:
                        sub_labels.append(ss)

        if has_train_crit and has_sig_crit:
            source_lbl = "Obs Trains+Sigs"
        elif has_sig_crit:
            source_lbl = "Obs Signals"
        else:
            source_lbl = "Obs Trains"

        # Fallback to layout's configured RR/Subdiv if no observed train defines RR/Subdiv yet
        if not criteria:
            raw_l_rrs = list(wres_root.get("layout_railroads") or [])
            raw_l_subs = list(wres_root.get("layout_subdivisions") or [])
            if not raw_l_rrs and not raw_l_subs:
                for el in (state.get("elements") or {}).values():
                    if isinstance(el, dict) and el.get("elem_type") in ("track", "turnout"):
                        for tok in parse_rr_id_csv(el.get("railroads", "")):
                            s_tok = f"{tok[0]}:{tok[2]}"
                            if s_tok not in raw_l_rrs:
                                raw_l_rrs.append(s_tok)
                        for tok in parse_rr_id_csv(el.get("subdivisions", "")):
                            s_tok = f"{tok[0]}:{tok[2]}"
                            if s_tok not in raw_l_subs:
                                raw_l_subs.append(s_tok)
            l_rrs = parse_rr_id_csv(", ".join(str(x) for x in raw_l_rrs))
            l_subs = parse_rr_id_csv(", ".join(str(x) for x in raw_l_subs))
            if l_rrs or l_subs:
                criteria.append((l_rrs, l_subs))
                rr_labels = [str(x).strip() for x in raw_l_rrs if str(x).strip()]
                sub_labels = [str(x).strip() for x in raw_l_subs if str(x).strip()]
                source_lbl = "Layout"

        if not criteria:
            return list(timeline), "No RR/SubDiv defined (showing all)", False

        kept: List[dict] = []
        prev_ts: Optional[float] = None
        for ev in timeline:
            kind = str(ev.get("kind") or "WIU").upper()
            if kind == "WIU":
                if ev.get("rr_id") is not None or ev.get("subdiv_id") is not None:
                    pkt_info = {
                        "rr_id": ev.get("rr_id"),
                        "rr_name": ev.get("rr_name") or "",
                        "subdiv_id": ev.get("subdiv_id"),
                    }
                else:
                    pkt_info = extract_wiu_rr_and_subdiv(ev.get("id"), self.rrdata)
            else:
                if ev.get("rr_names") is not None or ev.get("subdiv_ids") is not None:
                    pkt_info = {
                        "rr_names": ev.get("rr_names") or ([] if not ev.get("rr_name") else [ev.get("rr_name")]),
                        "rr_ids": ev.get("rr_ids") or [],
                        "subdiv_ids": ev.get("subdiv_ids") or ([] if ev.get("subdiv_id") is None else [ev.get("subdiv_id")]),
                        "text_tokens": ev.get("text_tokens") or [],
                    }
                else:
                    pkt_info = extract_ctc_rr_and_subdiv(ev.get("id", ""), rrdata=self.rrdata)

            if any(match_packet_to_rr_subdiv(c_rrs, c_subs, pkt_info, kind=kind, rrdata=self.rrdata)[0] for c_rrs, c_subs in criteria):
                ec = dict(ev)
                ev_ts = float(ev.get("ts", 0.0) or 0.0)
                ec["delta_s"] = round(max(0.0, ev_ts - prev_ts), 1) if prev_ts is not None else 0.0
                kept.append(ec)
                prev_ts = ev_ts

        parts = []
        if rr_labels:
            parts.append("RR=" + ",".join(rr_labels))
        if sub_labels:
            parts.append("Sub=" + ",".join(sub_labels))
        lbl = f"Filter [{source_lbl}]: {' '.join(parts)}"
        return kept, lbl, True

    def draw_wiu_timeline_panel(self, state: Optional[dict], ref_now: float):
        """
        Phase 2/3 WIU/CTC Activity Change Timeline, Corridor Sequence & Observed-Train Discovery Panel ('t' or [Tl]):
          - Events view: chronological WIU bit-flip waves interleaved with CTC CP changes and +dt seconds,
            with an optional combined RR/SubDiv toggle filter for active observed trains.
          - Corridor view: reconstructed linear WIU physical order from repeated sequential passage waves.
          - Observed view: per-observed-train downstream WIU & CTC discoveries filtered by track RR & Subdivision.
          - Clicking any WIU row or node opens the WIU Bit Research Panel for that WIU.
        """
        self.wiu_timeline_row_rects = []
        self.wiu_timeline_apply_rr_rects = []
        self.wiu_timeline_action_rects = []
        self.hovered_discovery_target = None
        self.wiu_timeline_mode_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_obs_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_filter_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_reset_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_resize_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_scrollbar_track_rect = pygame.Rect(0, 0, 0, 0)
        self.wiu_timeline_scrollbar_thumb_rect = pygame.Rect(0, 0, 0, 0)
        if not state or not self.wiu_timeline_open:
            self.wiu_timeline_rect = pygame.Rect(0, 0, 0, 0)
            return

        wres_root = state.get("wiu_research") or {}
        timeline = list(wres_root.get("timeline") or [])
        corridor_chains = list(wres_root.get("corridor_chains") or [])
        observed_trains = list(wres_root.get("observed_trains") or [])
        standalone_signals = list(wres_root.get("observed_signals") or [])
        applied_bindings = dict(wres_root.get("applied_bindings") or {})
        plant_items = [
            p for p in (wres_root.get("plants") or [])
            if isinstance(p, dict) and (
                p.get("signal_inferences")
                or p.get("wiu_inference")
                or p.get("switch_inference")
                or p.get("ctc_matches")
                or (
                    (p.get("switch_bound") is not None or p.get("wiu_bound") is not None)
                    and (p.get("turnout_id") in applied_bindings or p.get("turnout_id") in self.temp_wiu_overrides)
                )
            )
        ]
        is_corridor = (self.wiu_timeline_mode == "corridor")
        is_observed = (self.wiu_timeline_mode == "observed")
        is_events = (not is_corridor and not is_observed)
        filter_summary = ""
        filter_has_criteria = False
        if is_events and self.wiu_timeline_rr_filter:
            tl_f_key = (id(state), len(timeline), timeline[-1].get("ts") if timeline else None, len(observed_trains), len(standalone_signals))
            tl_fc = getattr(self, "_tl_filter_cache", None)
            if tl_fc is not None and tl_fc[0] == tl_f_key:
                filtered_tl, filter_summary, filter_has_criteria = tl_fc[1]
            else:
                filtered_tl, filter_summary, filter_has_criteria = self._filter_wiu_timeline_events(timeline, state)
                self._tl_filter_cache = (tl_f_key, (filtered_tl, filter_summary, filter_has_criteria))
            rows = list(reversed(filtered_tl[-80:]))
        else:
            filtered_tl = timeline
            rows = list(reversed(timeline[-80:]))

        f_xs = self._get_adjusted_font(9, bold=False)
        f_xs_b = self._get_adjusted_font(9, bold=True)
        f_sm_b = self._get_adjusted_font(10, bold=True)

        filter_bar_h = 16 if (is_events and self.wiu_timeline_rr_filter) else 0
        hdr_h = 40 + filter_bar_h
        row_h = 16
        footer_h = 20

        # Auto-size (comfortably bounded within viewport) unless user resized via bottom-right corner grip
        auto_w = min(max(480, self.width - 20), 680)
        max_auto_h = max(240, self.height - 110)
        if is_corridor:
            auto_body_h = max(84, sum(22 + len(ch.get("nodes") or []) * 22 for ch in corridor_chains[:4]) + 10)
            auto_h = min(max_auto_h, hdr_h + auto_body_h + footer_h + 8)
        elif is_observed:
            n_sig_lines = (1 + len(standalone_signals)) if standalone_signals else 0
            n_plant_lines = (1 + sum(
                2
                + len(pl.get("signal_inferences") or ())
                + (1 if (
                    pl.get("switch_inference")
                    or pl.get("wiu_inference")
                    or (
                        (pl.get("switch_bound") is not None or pl.get("wiu_bound") is not None)
                        and (pl.get("turnout_id") in applied_bindings or pl.get("turnout_id") in self.temp_wiu_overrides)
                    )
                ) else 0)
                + min(1, len(pl.get("ctc_matches") or ()))
                for pl in plant_items
            )) if plant_items else 0
            n_obs_lines = n_sig_lines + n_plant_lines + sum(
                4
                + len(ot.get("observed_signals") or [])
                + len(ot.get("discovered_wius") or [])
                + len(ot.get("discovered_ctcs") or [])
                for ot in observed_trains
            )
            auto_body_h = max(116, n_obs_lines * 18 + 18)
            auto_h = min(max_auto_h, hdr_h + auto_body_h + footer_h + 8)
        else:
            auto_h = min(max_auto_h, hdr_h + max(1, min(16, len(rows))) * row_h + footer_h + 8)

        if self.wiu_timeline_size is not None:
            panel_w = max(460, int(self.wiu_timeline_size[0]))
            panel_h = max(160, int(self.wiu_timeline_size[1]))
        else:
            panel_w = auto_w
            panel_h = auto_h

        # World-anchored positioning: allows dragging the Discoveries/Timeline window beyond the
        # visible viewport (out of the way) and panning the layout back to it whenever needed!
        z = max(1e-4, float(self.zoom))
        if self.wiu_timeline_world_pos is None:
            if self.wiu_timeline_pos is not None:
                init_px, init_py = self.wiu_timeline_pos
            else:
                init_px = max(12, self.width - panel_w - 18)
                init_py = 56
            self.wiu_timeline_world_pos = ((init_px - self.cam_x) / z, (init_py - self.cam_y) / z)
        wx_tl, wy_tl = self.wiu_timeline_world_pos
        px = int(round(wx_tl * z + self.cam_x))
        py = int(round(wy_tl * z + self.cam_y))
        self.wiu_timeline_pos = (px, py)
        self.wiu_timeline_rect = pygame.Rect(px, py, panel_w, panel_h)
        if not pygame.Rect(0, 0, self.width, self.height).colliderect(self.wiu_timeline_rect):
            return

        frame_c = (75, 245, 225) if is_observed else ((85, 225, 195) if is_corridor else (255, 195, 70))
        bg = self._get_panel_bg_surface(
            panel_w, panel_h, (12, 16, 25, 245), frame_c, hdr_h=23, hdr_rgba=(24, 32, 48, 255), border_radius=6
        )
        self.screen.blit(bg, (px, py))

        obs_total_cnt = len(observed_trains) + len(standalone_signals)
        if is_observed:
            sig_tag = f", {len(standalone_signals)} sig" if standalone_signals else ""
            title_lbl = f"Observed Discoveries ({len(observed_trains)} trn{sig_tag})  (drag)"
            title_c = (95, 245, 225)
        elif is_corridor:
            title_lbl = f"WIU Corridor Order ({len(corridor_chains)})  (drag)"
            title_c = (115, 245, 210)
        else:
            cnt_lbl = f"{len(filtered_tl)}/{len(timeline)}" if (self.wiu_timeline_rr_filter and filter_has_criteria) else f"{len(timeline)}"
            title_lbl = f"WIU / CTC Timeline ({cnt_lbl})  (drag)"
            title_c = (255, 210, 95)
        close_w, rst_w, exp_w, mode_w, obs_w, flt_w = 44, 66, 50, 74, 62, 68
        self.wiu_timeline_close_rect = pygame.Rect(px + panel_w - close_w - 6, py + 3, close_w, 18)
        self.wiu_timeline_reset_rect = pygame.Rect(self.wiu_timeline_close_rect.x - rst_w - 4, py + 3, rst_w, 18)
        self.wiu_timeline_export_rect = pygame.Rect(self.wiu_timeline_reset_rect.x - exp_w - 4, py + 3, exp_w, 18)
        self.wiu_timeline_mode_rect = pygame.Rect(self.wiu_timeline_export_rect.x - mode_w - 4, py + 3, mode_w, 18)
        self.wiu_timeline_obs_rect = pygame.Rect(self.wiu_timeline_mode_rect.x - obs_w - 4, py + 3, obs_w, 18)
        mode_lbl = "Events" if is_corridor else (f"Corridor({len(corridor_chains)})" if corridor_chains else "Corridor")
        obs_lbl = "Events" if is_observed else (f"Obs({obs_total_cnt})" if obs_total_cnt else "Observed")
        hdr_btns = [
            (self.wiu_timeline_obs_rect, obs_lbl, (24, 88, 86) if is_observed else (26, 44, 62), (75, 245, 225), (220, 255, 250)),
            (self.wiu_timeline_mode_rect, mode_lbl, (24, 72, 74) if is_corridor else (32, 48, 72), (85, 225, 195), (220, 255, 245)),
            (self.wiu_timeline_export_rect, "Export", (26, 68, 48), (75, 215, 130), (215, 255, 225)),
            (self.wiu_timeline_reset_rect, "Start Over", (96, 36, 40), (235, 115, 115), (255, 215, 215)),
            (self.wiu_timeline_close_rect, "Close", (130, 40, 44), COLOR_HUD_BORDER, (255, 255, 255)),
        ]
        if is_events:
            self.wiu_timeline_filter_rect = pygame.Rect(self.wiu_timeline_obs_rect.x - flt_w - 4, py + 3, flt_w, 18)
            flt_lbl = "RR/Sub:ON" if self.wiu_timeline_rr_filter else "RR/Sub:ALL"
            hdr_btns.insert(
                0,
                (
                    self.wiu_timeline_filter_rect,
                    flt_lbl,
                    (78, 58, 16) if self.wiu_timeline_rr_filter else (28, 38, 56),
                    (255, 210, 75) if self.wiu_timeline_rr_filter else (115, 140, 170),
                    (255, 240, 175) if self.wiu_timeline_rr_filter else (195, 210, 230),
                ),
            )
        left_hdr_x = hdr_btns[0][0].x - 6
        t_clip = pygame.Rect(px + 6, py + 2, max(50, left_hdr_x - (px + 6)), 20)
        prev_tc = self.screen.get_clip()
        self.screen.set_clip(t_clip)
        self.screen.blit(f_sm_b.render(title_lbl, True, title_c), (px + 8, py + 5))
        self.screen.set_clip(prev_tc)
        for r_btn, lbl, bg_c, bd_c, fg_c in hdr_btns:
            pygame.draw.rect(self.screen, bg_c, r_btn, border_radius=3)
            pygame.draw.rect(self.screen, bd_c, r_btn, 1, border_radius=3)
            bs = f_xs_b.render(lbl, True, fg_c)
            self.screen.blit(bs, (r_btn.x + (r_btn.width - bs.get_width()) // 2, r_btn.y + 4))

        mx, my = pygame.mouse.get_pos()
        y0 = py + hdr_h
        sb_gutter = 14
        right_edge = px + panel_w - sb_gutter
        body_rect = pygame.Rect(px + 4, y0, max(60, panel_w - sb_gutter - 4), max(24, panel_h - hdr_h - footer_h - 4))
        in_body = body_rect.collidepoint(mx, my)
        scroll_y = max(0, int(self.wiu_timeline_scroll_y))
        dyn_chars = max(56, (body_rect.width - 130) // 6)
        dyn_wide_chars = max(68, (body_rect.width - 42) // 6)

        def _row_vis(y_top: int, h: int) -> bool:
            return (y_top + h > body_rect.top) and (y_top < body_rect.bottom)

        def _clip_hit(r: pygame.Rect) -> Optional[pygame.Rect]:
            cr = r.clip(body_rect)
            return cr if (cr.width > 0 and cr.height > 0) else None

        # Draw fixed sub-headers above scrollable body
        if is_observed:
            sub_clip = pygame.Rect(px + 6, py + 24, max(40, panel_w - 78), 16)
            prev_c = self.screen.get_clip()
            self.screen.set_clip(sub_clip)
            self.screen.blit(
                f_xs_b.render("Observed Signals (standalone, no train needed) & Observed Train corridor discoveries:", True, (145, 215, 225)),
                (px + 8, py + 26),
            )
            self.screen.set_clip(prev_c)
            sa_btn_w = 56
            sa_btn_r = pygame.Rect(px + panel_w - sa_btn_w - 10, py + 24, sa_btn_w, 15)
            self.wiu_timeline_action_rects.append((sa_btn_r, {"action": "add_sig", "ot": None}))
            is_sa_h = sa_btn_r.collidepoint(mx, my)
            pygame.draw.rect(self.screen, (32, 112, 86) if is_sa_h else (22, 70, 56), sa_btn_r, border_radius=3)
            pygame.draw.rect(self.screen, (95, 250, 185), sa_btn_r, 1, border_radius=3)
            sasurf = f_xs_b.render("+Signal", True, (225, 255, 240))
            self.screen.blit(sasurf, (sa_btn_r.x + (sa_btn_w - sasurf.get_width()) // 2, sa_btn_r.y + 2))
        elif is_corridor:
            self.screen.blit(
                f_xs_b.render("Inferred physical track sequence (single-SDR passage waves; *CLOSEST = peak avg RSSI):", True, (145, 200, 215)),
                (px + 8, py + 26),
            )
        else:
            if self.wiu_timeline_rr_filter:
                bar_r = pygame.Rect(px + 6, py + 25, panel_w - 12, 14)
                pygame.draw.rect(self.screen, (42, 34, 16) if filter_has_criteria else (30, 34, 44), bar_r, border_radius=3)
                pygame.draw.rect(self.screen, (210, 175, 65) if filter_has_criteria else (95, 110, 135), bar_r, 1, border_radius=3)
                fs_txt = f"{filter_summary}  ({len(filtered_tl)}/{len(timeline)} events)" if filter_has_criteria else filter_summary
                self.screen.blit(
                    f_xs_b.render(fs_txt[:dyn_wide_chars], True, (255, 230, 135) if filter_has_criteria else (185, 195, 210)),
                    (bar_r.x + 6, bar_r.y + 1),
                )
            hy = py + 26 + filter_bar_h
            cols = [(8, "TIME"), (62, "+dt"), (102, "TYPE"), (140, "ADDRESS / NAME"), (320, "CHANGED / BITS"), (466, "CTC MATCH / RSSI")]
            for cx, clbl in cols:
                if px + cx < right_edge - 24:
                    self.screen.blit(f_xs_b.render(clbl, True, (145, 175, 205)), (px + cx, hy))

        # Scrollable & clipped body area
        prev_clip = self.screen.get_clip()
        self.screen.set_clip(body_rect)
        cy = y0 + 2 - scroll_y

        if is_observed:
            if not observed_trains and not standalone_signals and not plant_items:
                self.screen.blit(f_xs.render("No observed signals or trains active yet.", True, (185, 205, 225)), (px + 10, cy + 4))
                self.screen.blit(
                    f_xs.render("Click [+Signal] above (or [Obs Signal] in a Signal's Inspector) to watch a signal before a train arrives,", True, COLOR_TEXT_DIM),
                    (px + 10, cy + 22),
                )
                self.screen.blit(
                    f_xs.render("or click [+Add] on the Train Board to monitor a moving train along its downstream corridor.", True, COLOR_TEXT_DIM),
                    (px + 10, cy + 38),
                )
                cy += 58
            else:
                state_elems = state.get("elements") or {}

                def _has_applied(eid: str, keys: Tuple[str, ...]) -> bool:
                    if not eid:
                        return False
                    if any(k in (applied_bindings.get(eid) or ()) for k in keys):
                        return True
                    tov = self.temp_wiu_overrides.get(eid) or {}
                    return any(k in tov for k in keys)

                def _draw_clr_btn(btn_r: pygame.Rect, act: dict, tip: str):
                    hit = _clip_hit(btn_r)
                    if hit:
                        self.wiu_timeline_action_rects.append((hit, act))
                    hov = in_body and btn_r.collidepoint(mx, my)
                    pygame.draw.rect(self.screen, (128, 62, 32) if hov else (78, 38, 22), btn_r, border_radius=3)
                    pygame.draw.rect(self.screen, (255, 165, 95), btn_r, 1, border_radius=3)
                    cs = f_xs_b.render("Clr", True, (255, 225, 195))
                    self.screen.blit(cs, (btn_r.x + (btn_r.width - cs.get_width()) // 2, btn_r.y + 2))
                    if hov:
                        self.hovered_discovery_target = {
                            "row_rect": btn_r, "kind": "TRACK", "id": act.get("elem_id") or "",
                            "mapped_elem": act.get("elem_id") or "", "candidate_elem": act.get("elem_id") or "",
                            "label": tip,
                        }

                def _draw_obs_sig_row(osig: dict, ot_obj: Optional[dict]):
                    nonlocal cy
                    if _row_vis(cy, 16):
                        sid = str(osig.get("signal_id") or "")
                        pos_tag = {"top": "top", "middle": "mid", "bottom": "bot"}.get(str(osig.get("position") or "top").lower(), "top")
                        hist_pts = [str(o.get("short") or "") for o in (osig.get("observations") or [])[-4:] if o.get("short")]
                        hist_s = "->".join(hist_pts) if hist_pts else str(osig.get("current_short") or "?")
                        s_rrs = osig.get("railroads") or []
                        s_subs = osig.get("subdivisions") or []
                        scope_s = f" [{','.join(s_rrs + s_subs)}]" if (ot_obj is None and (s_rrs or s_subs)) else ""
                        wcands = osig.get("wiu_candidates") or []
                        top_wc = wcands[0] if wcands else None
                        can_apply = bool(top_wc and sid in state_elems)
                        has_clr = bool(sid in state_elems and _has_applied(sid, ("wiu_id", "sig_bit_offset")))
                        cur_el = state_elems.get(sid) or {}
                        done_s = bool(
                            can_apply
                            and str(cur_el.get("wiu_id")) == str(top_wc.get("wiu_id"))
                            and cur_el.get("sig_bit_offset") == top_wc.get("sig_bit_offset")
                        )

                        del_r = pygame.Rect(right_edge - 18, cy, 16, 15)
                        clr_w = 30 if has_clr else 0
                        app_w = 42 if can_apply else 0
                        upd_w = 34
                        cur_x = del_r.x
                        clr_r = None
                        if has_clr:
                            clr_r = pygame.Rect(cur_x - clr_w - 4, cy, clr_w, 15)
                            cur_x = clr_r.x
                        app_r = None
                        if can_apply:
                            app_r = pygame.Rect(cur_x - app_w - 4, cy, app_w, 15)
                            cur_x = app_r.x
                        upd_r = pygame.Rect(cur_x - upd_w - 4, cy, upd_w, 15)
                        row_right_x = upd_r.x - 6
                        s_row = pygame.Rect(px + 10, cy, max(60, row_right_x - (px + 10)), 15)

                        s_hit = _clip_hit(s_row)
                        if top_wc and s_hit:
                            self.wiu_timeline_row_rects.append((s_hit, {"kind": "WIU", "id": str(top_wc.get("wiu_id"))}))
                        if in_body and s_row.collidepoint(mx, my):
                            pygame.draw.rect(self.screen, (24, 62, 54), s_row, border_radius=2)
                            self.hovered_discovery_target = {
                                "row_rect": s_row, "kind": "SIGNAL", "id": sid,
                                "mapped_elem": sid if sid in state_elems else "",
                                "candidate_elem": sid,
                                "label": (
                                    f"Sig {sid} ({pos_tag}) [{hist_s}]{scope_s} -> WIU {top_wc['wiu_id']} @b{top_wc['sig_bit_offset']} ({top_wc['confidence']})"
                                    if top_wc else f"Sig {sid} ({pos_tag}) [{hist_s}]{scope_s}"
                                ),
                            }

                        if top_wc:
                            conf_u = str(top_wc.get("confidence") or "low").upper()
                            dt_v = top_wc.get("min_dt")
                            dt_s = f" {dt_v:.0f}s" if isinstance(dt_v, (int, float)) and dt_v <= 180.0 else ""
                            match_s = (
                                f" -> WIU {top_wc['wiu_id']} @b{top_wc['sig_bit_offset']} "
                                f"({conf_u} {top_wc.get('matched', 0)}/{top_wc.get('total', 1)}{dt_s})"
                            )
                            s_col = (
                                (105, 255, 165) if conf_u == "HIGH"
                                else ((255, 225, 115) if conf_u == "MED" else (160, 215, 235))
                            )
                        else:
                            match_s = " -> matching WIUs..."
                            s_col = (155, 185, 205)

                        sig_line = f"  Sig {sid} ({pos_tag}){scope_s} [{hist_s}]{match_s}"
                        self.screen.blit(f_xs_b.render(sig_line[:dyn_chars], True, s_col), (s_row.x + 2, cy + 1))

                        u_hit = _clip_hit(upd_r)
                        if u_hit:
                            self.wiu_timeline_action_rects.append((u_hit, {"action": "upd_sig", "ot": ot_obj, "sig": osig}))
                        upd_h = in_body and upd_r.collidepoint(mx, my)
                        pygame.draw.rect(self.screen, (36, 98, 128) if upd_h else (24, 56, 78), upd_r, border_radius=3)
                        pygame.draw.rect(self.screen, (110, 220, 255), upd_r, 1, border_radius=3)
                        usurf = f_xs_b.render("Upd", True, (225, 248, 255))
                        self.screen.blit(usurf, (upd_r.x + (upd_w - usurf.get_width()) // 2, upd_r.y + 2))

                        if app_r is not None:
                            a_hit = _clip_hit(app_r)
                            if a_hit:
                                self.wiu_timeline_action_rects.append((a_hit, {
                                    "action": "apply_sig_wiu",
                                    "signal_id": sid,
                                    "wiu_id": top_wc["wiu_id"],
                                    "sig_bit_offset": top_wc["sig_bit_offset"],
                                }))
                            app_h = in_body and app_r.collidepoint(mx, my)
                            pygame.draw.rect(self.screen, (32, 118, 68) if app_h else ((18, 58, 40) if done_s else (22, 74, 46)), app_r, border_radius=3)
                            pygame.draw.rect(self.screen, (95, 245, 155), app_r, 1, border_radius=3)
                            apsurf = f_xs_b.render("Done" if done_s else "Apply", True, (225, 255, 235))
                            self.screen.blit(apsurf, (app_r.x + (app_w - apsurf.get_width()) // 2, app_r.y + 2))
                            if app_h:
                                self.hovered_discovery_target = {
                                    "row_rect": app_r, "kind": "SIGNAL", "id": sid,
                                    "mapped_elem": sid, "candidate_elem": sid,
                                    "label": f"Session override: set {sid} -> WIU {top_wc['wiu_id']} @b{top_wc['sig_bit_offset']}",
                                }
                        if clr_r is not None:
                            _draw_clr_btn(
                                clr_r,
                                {"action": "clear_wiu", "elem_id": sid},
                                f"Clear applied WIU/bits on signal {sid}",
                            )

                        d_hit = _clip_hit(del_r)
                        if d_hit:
                            self.wiu_timeline_action_rects.append((d_hit, {
                                "action": "remove_sig",
                                "obs_id": (ot_obj.get("obs_id") if ot_obj else ""),
                                "signal_id": sid,
                            }))
                        del_h = in_body and del_r.collidepoint(mx, my)
                        pygame.draw.rect(self.screen, (130, 40, 44) if del_h else (44, 28, 34), del_r, border_radius=2)
                        self.screen.blit(f_xs_b.render("x", True, (255, 180, 180)), (del_r.x + 5, del_r.y + 1))
                    cy += 16

                # Standalone Observed Signals section (works with zero observed trains!)
                if standalone_signals:
                    if _row_vis(cy, 16):
                        self.screen.blit(
                            f_xs_b.render(f"Standalone Signals ({len(standalone_signals)}) - RR/SubDiv auto-inherited from protecting/rear tracks:", True, (115, 255, 195)),
                            (px + 8, cy + 1),
                        )
                    cy += 16
                    for osig in standalone_signals:
                        _draw_obs_sig_row(osig, None)
                    cy += 4

                # Plant (turnout) inferences: sibling/guard signal bindings, switch bits, site-matching CTC IDs
                if plant_items:
                    if _row_vis(cy, 16):
                        self.screen.blit(
                            f_xs_b.render(f"Turnout Plants ({len(plant_items)}) - signals / switch bits / CTC inferred from layout design:", True, (255, 215, 130)),
                            (px + 8, cy + 1),
                        )
                    cy += 16

                    def _plant_row(text: str, col, act: Optional[dict], tip: str, elem_id: str, done: bool = False, clr_act: Optional[dict] = None):
                        nonlocal cy
                        if _row_vis(cy, 16):
                            pa_w = 42 if act else 0
                            pc_w = 30 if clr_act else 0
                            btns_w = (pa_w + 4 if act else 0) + (pc_w + 4 if clr_act else 0)
                            pr = pygame.Rect(px + 10, cy, max(60, right_edge - (px + 10) - 4 - btns_w), 15)
                            if in_body and pr.collidepoint(mx, my):
                                pygame.draw.rect(self.screen, (52, 44, 22), pr, border_radius=2)
                                self.hovered_discovery_target = {
                                    "row_rect": pr, "kind": "TRACK", "id": elem_id,
                                    "mapped_elem": elem_id, "candidate_elem": elem_id, "label": tip,
                                }
                            self.screen.blit(f_xs.render(text[:dyn_wide_chars], True, col), (px + 12, cy + 1))
                            bx_cur = pr.right + 4
                            if act:
                                ar = pygame.Rect(bx_cur, cy, pa_w, 15)
                                ahit = _clip_hit(ar)
                                if ahit:
                                    self.wiu_timeline_action_rects.append((ahit, act))
                                ah = in_body and ar.collidepoint(mx, my)
                                pygame.draw.rect(self.screen, (32, 118, 68) if ah else ((18, 58, 40) if done else (22, 74, 46)), ar, border_radius=3)
                                pygame.draw.rect(self.screen, (95, 245, 155), ar, 1, border_radius=3)
                                asf = f_xs_b.render("Done" if done else "Apply", True, (225, 255, 235))
                                self.screen.blit(asf, (ar.x + (pa_w - asf.get_width()) // 2, ar.y + 2))
                                if ah:
                                    self.hovered_discovery_target = {
                                        "row_rect": ar, "kind": "TRACK", "id": elem_id,
                                        "mapped_elem": elem_id, "candidate_elem": elem_id, "label": "Session override: " + tip,
                                    }
                                bx_cur = ar.right + 4
                            if clr_act:
                                _draw_clr_btn(pygame.Rect(bx_cur, cy, pc_w, 15), clr_act, f"Clear applied binding on {elem_id}")
                        cy += 16

                    for pl in plant_items:
                        tid_p = str(pl.get("turnout_id") or "")
                        _plant_row(
                            f"  Plant {tid_p}  WIU {pl.get('wiu_id') if pl.get('wiu_id') is not None else '?'}  guards: "
                            + ", ".join(f"{g.get('signal_id')}({str(g.get('position') or 'top')[:3]})" for g in (pl.get("guards") or [])),
                            (255, 225, 150), None, "", tid_p,
                        )
                        for si in (pl.get("signal_inferences") or []):
                            sid_p = str(si.get("signal_id") or "")
                            cur_el = state_elems.get(sid_p) or {}
                            done_s = (
                                str(cur_el.get("wiu_id")) == str(si.get("wiu_id"))
                                and cur_el.get("sig_bit_offset") == si.get("sig_bit_offset")
                            )
                            _plant_row(
                                f"    Sig {sid_p} -> WIU {si.get('wiu_id')} @b{si.get('sig_bit_offset')} ({str(si.get('confidence') or '').upper()}, {si.get('source')}) {si.get('reason') or ''}",
                                (105, 255, 165) if si.get("confidence") == "high" else (255, 225, 115),
                                {"action": "apply_sig_wiu", "signal_id": sid_p, "wiu_id": si.get("wiu_id"), "sig_bit_offset": si.get("sig_bit_offset")}
                                if sid_p in state_elems else None,
                                f"{sid_p} -> WIU {si.get('wiu_id')} @bit {si.get('sig_bit_offset')}", sid_p, done_s,
                                clr_act={"action": "clear_wiu", "elem_id": sid_p} if _has_applied(sid_p, ("wiu_id", "sig_bit_offset")) else None,
                            )
                        swi = pl.get("switch_inference")
                        wi_p = pl.get("wiu_inference")
                        has_sw_clr = tid_p in state_elems and _has_applied(tid_p, ("cmd_bit_offset", "wiu_id"))
                        t_el = state_elems.get(tid_p) or {}
                        if swi:
                            _plant_row(
                                f"    Switch {tid_p} -> WIU {swi.get('wiu_id')} sw@b{swi.get('cmd_bit_offset')} ({str(swi.get('confidence') or '').upper()}) {swi.get('evidence') or ''}",
                                (105, 255, 165) if swi.get("confidence") == "high" else (255, 225, 115),
                                {"action": "apply_plant_sw", "turnout_id": tid_p, "wiu_id": swi.get("wiu_id"), "cmd_bit_offset": swi.get("cmd_bit_offset")}
                                if tid_p in state_elems else None,
                                f"turnout {tid_p} -> WIU {swi.get('wiu_id')} switch bits @{swi.get('cmd_bit_offset')}", tid_p,
                                t_el.get("cmd_bit_offset") == swi.get("cmd_bit_offset") and str(t_el.get("wiu_id")) == str(swi.get("wiu_id")),
                                clr_act={"action": "clear_wiu", "elem_id": tid_p} if has_sw_clr else None,
                            )
                        elif wi_p:
                            _plant_row(
                                f"    Turnout {tid_p} -> WIU {wi_p.get('wiu_id')} ({str(wi_p.get('confidence') or '').upper()}) {wi_p.get('reason') or ''}",
                                (105, 255, 165) if wi_p.get("confidence") == "high" else (255, 225, 115),
                                {"action": "apply_plant_sw", "turnout_id": tid_p, "wiu_id": wi_p.get("wiu_id"), "cmd_bit_offset": wi_p.get("cmd_bit_offset")}
                                if tid_p in state_elems else None,
                                f"turnout {tid_p} -> WIU {wi_p.get('wiu_id')}", tid_p,
                                str(t_el.get("wiu_id")) == str(wi_p.get("wiu_id")),
                                clr_act={"action": "clear_wiu", "elem_id": tid_p} if has_sw_clr else None,
                            )
                        elif pl.get("switch_bound") is not None:
                            _plant_row(
                                f"    Switch {tid_p}: bits bound @b{pl.get('switch_bound')}",
                                (150, 190, 170), None, f"Clear applied switch bits on {tid_p}", tid_p,
                                clr_act={"action": "clear_wiu", "elem_id": tid_p} if has_sw_clr else None,
                            )
                        elif pl.get("wiu_bound") is not None and (tid_p in applied_bindings or tid_p in self.temp_wiu_overrides):
                            _plant_row(
                                f"    Turnout {tid_p}: WIU {pl.get('wiu_bound')}",
                                (150, 190, 170), None, f"Clear applied WIU on {tid_p}", tid_p,
                                clr_act={"action": "clear_wiu", "elem_id": tid_p} if has_sw_clr else None,
                            )
                        for cm in (pl.get("ctc_matches") or [])[:1]:
                            _plant_row(
                                f"    [SITE] CTC {cm.get('ctc_id')} x{cm.get('change_count', 0)} turnout rule:{cm.get('turnout_ctc_rules') or '?'}",
                                (255, 200, 120),
                                {"action": "apply_ctc", "elem_id": tid_p, "ctc_id": cm.get("ctc_id"), "ctc_rules": cm.get("turnout_ctc_rules") or ""}
                                if tid_p in state_elems else None,
                                f"turnout {tid_p} -> CTC {cm.get('ctc_id')} rules {cm.get('turnout_ctc_rules') or ''}", tid_p,
                                bool(cm.get("already_applied")),
                                clr_act={"action": "clear_ctc", "elem_id": tid_p} if _has_applied(tid_p, ("ctc_id", "ctc_rules")) else None,
                            )
                    cy += 4

                # Show selected observed train first if set (render ALL trains, scrollable!)
                ordered_obs = list(observed_trains)
                if self.obs_train_selected_id:
                    ordered_obs.sort(key=lambda o: 0 if o.get("obs_id") == self.obs_train_selected_id else 1)
                for ot in ordered_obs:
                    if _row_vis(cy, 17):
                        rr_s = ",".join(ot.get("railroads") or []) or "ALL(auto-infer)"
                        sub_s = ",".join(ot.get("subdivisions") or []) or "ALL(auto-infer)"
                        hdr_t = f"{ot.get('name')} [{ot.get('direction')}] @{ot.get('current_element_id')} (start {ot.get('start_track_id')}) | RR:{rr_s} | Sub:{sub_s}"
                        self.screen.blit(f_xs_b.render(hdr_t[:dyn_chars], True, (95, 245, 225)), (px + 8, cy + 1))

                        loc_w = 56
                        loc_r = pygame.Rect(right_edge - loc_w - 2, cy, loc_w, 15)
                        l_hit = _clip_hit(loc_r)
                        if l_hit:
                            self.wiu_timeline_action_rects.append((l_hit, {"action": "set_loc", "ot": ot}))
                        is_loc_h = in_body and loc_r.collidepoint(mx, my)
                        pygame.draw.rect(self.screen, (48, 86, 122) if is_loc_h else (30, 52, 78), loc_r, border_radius=3)
                        pygame.draw.rect(self.screen, (255, 210, 85), loc_r, 1, border_radius=3)
                        lsurf = f_xs_b.render("Set Loc", True, (255, 235, 160))
                        self.screen.blit(lsurf, (loc_r.x + (loc_w - lsurf.get_width()) // 2, loc_r.y + 2))
                        if is_loc_h:
                            self.hovered_discovery_target = {
                                "row_rect": loc_r, "kind": "TRACK", "id": ot.get("current_element_id"),
                                "mapped_elem": ot.get("current_element_id"), "candidate_elem": ot.get("current_element_id"),
                                "label": f"{ot.get('name')} current loc",
                            }

                        sig_btn_w = 40
                        sig_btn_r = pygame.Rect(loc_r.x - sig_btn_w - 5, cy, sig_btn_w, 15)
                        sb_hit = _clip_hit(sig_btn_r)
                        if sb_hit:
                            self.wiu_timeline_action_rects.append((sb_hit, {"action": "add_sig", "ot": ot}))
                        is_sig_h = in_body and sig_btn_r.collidepoint(mx, my)
                        pygame.draw.rect(self.screen, (32, 108, 84) if is_sig_h else (22, 66, 54), sig_btn_r, border_radius=3)
                        pygame.draw.rect(self.screen, (95, 250, 185), sig_btn_r, 1, border_radius=3)
                        ssurf = f_xs_b.render("+Sig", True, (220, 255, 238))
                        self.screen.blit(ssurf, (sig_btn_r.x + (sig_btn_w - ssurf.get_width()) // 2, sig_btn_r.y + 2))
                    cy += 17

                    # Inferred Line banner + 1-click [Apply RR/Sub] when RR and/or Subdiv is missing
                    fmode = str(ot.get("filter_mode") or "rr+subdiv")
                    inf_rr = str(ot.get("inferred_railroads") or "").strip()
                    inf_sub = str(ot.get("inferred_subdivisions") or "").strip()
                    cands = ot.get("inferred_line_candidates") or []
                    if fmode != "rr+subdiv" and (inf_rr or inf_sub):
                        if _row_vis(cy, 17):
                            top_conf = cands[0].get("confidence", "med") if cands else "med"
                            mono_pct = int(round(float(cands[0].get("monotonic_ratio", 0.0)) * 100)) if cands else 0
                            inf_txt = f"  Inferred Line ({top_conf}, mono {mono_pct}%): RR=[{inf_rr or '-'}] Sub=[{inf_sub or '-'}]"
                            self.screen.blit(f_xs_b.render(inf_txt[:dyn_chars], True, (255, 225, 105)), (px + 10, cy + 1))
                            ap_w = 88
                            ap_r = pygame.Rect(right_edge - ap_w - 2, cy, ap_w, 15)
                            ap_hit = _clip_hit(ap_r)
                            if ap_hit:
                                self.wiu_timeline_apply_rr_rects.append((ap_hit, {
                                    "track_id": ot.get("start_track_id"),
                                    "railroads": inf_rr if not (ot.get("railroads") or []) else "",
                                    "subdivisions": inf_sub if not (ot.get("subdivisions") or []) else "",
                                }))
                            pygame.draw.rect(self.screen, (28, 86, 56), ap_r, border_radius=3)
                            pygame.draw.rect(self.screen, (85, 240, 155), ap_r, 1, border_radius=3)
                            asurf = f_xs_b.render("Apply RR/Sub", True, (225, 255, 235))
                            self.screen.blit(asurf, (ap_r.x + (ap_w - asurf.get_width()) // 2, ap_r.y + 2))
                        cy += 17

                    # Discard incorrect corridors strip: inferred (RR, Subdiv) clusters + diverging turnout branches
                    b_choices = ot.get("branch_choices") or []
                    has_disc_chips = bool(cands) or bool(b_choices)
                    if has_disc_chips:
                        if _row_vis(cy, 17):
                            cx_chip = px + 10
                            lbl_dc = f_xs_b.render("Discard:", True, (190, 155, 165))
                            self.screen.blit(lbl_dc, (cx_chip, cy + 2))
                            cx_chip += lbl_dc.get_width() + 5
                            for cand in cands[:2]:
                                clbl = cand.get("subdiv_str") or cand.get("rr_str") or f"{cand.get('rr_name') or '?'}:{cand.get('subdiv_id') if cand.get('subdiv_id') is not None else '*'}"
                                chip_txt = f"{clbl} x"
                                csurf = f_xs_b.render(chip_txt, True, (255, 205, 205))
                                cw = csurf.get_width() + 10
                                if cx_chip + cw > right_edge - 2:
                                    break
                                cr = pygame.Rect(cx_chip, cy, cw, 15)
                                c_hit = _clip_hit(cr)
                                if c_hit:
                                    self.wiu_timeline_action_rects.append((c_hit, {
                                        "action": "discard_rr_sub",
                                        "obs_id": ot.get("obs_id"),
                                        "rr_name": cand.get("rr_name") or "",
                                        "rr_id": cand.get("rr_id"),
                                        "subdiv_id": cand.get("subdiv_id"),
                                        "label": clbl,
                                    }))
                                c_hov = in_body and cr.collidepoint(mx, my)
                                pygame.draw.rect(self.screen, (120, 42, 46) if c_hov else (62, 32, 38), cr, border_radius=3)
                                pygame.draw.rect(self.screen, (240, 105, 105), cr, 1, border_radius=3)
                                self.screen.blit(csurf, (cr.x + 5, cr.y + 2))
                                cx_chip += cw + 5
                            for bch in b_choices[:2]:
                                for bid in (bch.get("branches") or []):
                                    btxt = f"Br:{bid} x"
                                    bsurf = f_xs_b.render(btxt, True, (255, 225, 165))
                                    bw = bsurf.get_width() + 10
                                    if cx_chip + bw > right_edge - 2:
                                        break
                                    br = pygame.Rect(cx_chip, cy, bw, 15)
                                    b_hit = _clip_hit(br)
                                    if b_hit:
                                        self.wiu_timeline_action_rects.append((b_hit, {
                                            "action": "discard_branch",
                                            "obs_id": ot.get("obs_id"),
                                            "branch_elem_id": bid,
                                            "label": f"Branch {bid}",
                                        }))
                                    b_hov = in_body and br.collidepoint(mx, my)
                                    pygame.draw.rect(self.screen, (118, 72, 28) if b_hov else (66, 46, 26), br, border_radius=3)
                                    pygame.draw.rect(self.screen, (245, 175, 75), br, 1, border_radius=3)
                                    self.screen.blit(bsurf, (br.x + 5, br.y + 2))
                                    if b_hov:
                                        self.hovered_discovery_target = {
                                            "row_rect": br, "kind": "BRANCH", "id": bid,
                                            "mapped_elem": bid, "candidate_elem": bid,
                                            "label": f"Turnout {bch.get('turnout_id')} -> discard branch {bid}",
                                        }
                                    cx_chip += bw + 5
                        cy += 17

                    obs_sigs = ot.get("observed_signals") or []
                    for osig in obs_sigs:
                        _draw_obs_sig_row(osig, ot)

                    dwius = ot.get("discovered_wius") or []
                    dctcs = ot.get("discovered_ctcs") or []
                    if any(d.get("line_likelihood") != "background" for d in dwius):
                        dwius = [d for d in dwius if d.get("line_likelihood") != "background"]
                    if any(c.get("site_wiu_id") is not None for c in dctcs):
                        dctcs = [c for c in dctcs if c.get("site_wiu_id") is not None or c.get("mapped_elem")]
                    elif any(c.get("line_likelihood") != "background" for c in dctcs):
                        dctcs = [c for c in dctcs if c.get("line_likelihood") != "background"]
                    if not dwius and not dctcs and not obs_sigs:
                        if _row_vis(cy, 16):
                            w_msg = (
                                "  Tracking ALL WIU/CTC changes to infer which RR/Subdiv & equipment are on this line..."
                                if fmode != "rr+subdiv" else "  Watching downstream corridor for matching WIU/CTC bit changes..."
                            )
                            self.screen.blit(f_xs.render(w_msg, True, COLOR_TEXT_DIM), (px + 10, cy))
                        cy += 16
                    for dw in dwius:
                        if _row_vis(cy, 16):
                            wid_s = str(dw.get("wiu_id") or "")
                            ap_w = dw.get("apply") if isinstance(dw.get("apply"), dict) else None
                            w_eid = str(ap_w.get("elem_id") or "") if ap_w else str(dw.get("mapped_elem") or "")
                            w_el = state_elems.get(w_eid) if w_eid in state_elems else None
                            is_to_target = bool(w_el and str(w_el.get("type") or "").lower() == "turnout")
                            can_wiu_apply = bool(ap_w and w_eid in state_elems and is_to_target)
                            has_wiu_clr = bool(is_to_target and _has_applied(w_eid, ("wiu_id", "cmd_bit_offset")))
                            w_app_w = 42 if can_wiu_apply else 0
                            w_clr_w = 30 if has_wiu_clr else 0
                            w_btns_w = (w_app_w + 4 if can_wiu_apply else 0) + (w_clr_w + 4 if has_wiu_clr else 0)
                            r_row = pygame.Rect(px + 10, cy, max(60, right_edge - (px + 10) - 22 - w_btns_w), 15)
                            r_hit = _clip_hit(r_row)
                            if r_hit:
                                self.wiu_timeline_row_rects.append((r_hit, {"kind": "WIU", "id": wid_s}))
                            if in_body and r_row.collidepoint(mx, my):
                                pygame.draw.rect(self.screen, (26, 62, 86), r_row, border_radius=2)
                                self.hovered_discovery_target = {
                                    "row_rect": r_row, "kind": "WIU", "id": wid_s,
                                    "mapped_elem": dw.get("mapped_elem") or "",
                                    "candidate_elem": dw.get("candidate_elem") or "",
                                    "label": f"WIU {wid_s} ({dw.get('rr_name') or '?'} sub:{dw.get('subdiv_id')}) {dw.get('inferred_hint') or ''}".strip(),
                                }
                            llk = str(dw.get("line_likelihood") or "on_line")
                            ll_tag = "[LINE] " if (fmode != "rr+subdiv" and llk == "on_line") else ("[bg] " if llk == "background" else "")
                            cand_s = dw.get("mapped_elem") or f"cand:{dw.get('candidate_elem') or '?'}"
                            hint_s = f" | {dw['inferred_hint']}" if dw.get("inferred_hint") else ""
                            attr_s = " [AMBIG]" if dw.get("attribution") == "ambiguous" else ""
                            line = f"  {ll_tag}WIU {wid_s} ({dw.get('rr_name') or '?'} sub:{dw.get('subdiv_id')}) x{dw.get('change_count', 1)} -> {cand_s}{hint_s}{attr_s}"
                            r_col = (120, 134, 152) if llk == "background" else ((255, 215, 110) if attr_s else (175, 240, 255))
                            self.screen.blit(f_xs.render(line[:dyn_wide_chars], True, r_col), (r_row.x + 2, cy + 1))
                            dx_r = pygame.Rect(right_edge - 18, cy, 16, 15)
                            wx_cur = dx_r.x
                            if has_wiu_clr:
                                wc_r = pygame.Rect(wx_cur - w_clr_w - 4, cy, w_clr_w, 15)
                                _draw_clr_btn(wc_r, {"action": "clear_wiu", "elem_id": w_eid}, f"Clear applied WIU on {w_eid}")
                                wx_cur = wc_r.x
                            if can_wiu_apply:
                                wa_r = pygame.Rect(wx_cur - w_app_w - 4, cy, w_app_w, 15)
                                wa_hit = _clip_hit(wa_r)
                                if wa_hit:
                                    self.wiu_timeline_action_rects.append((wa_hit, {
                                        "action": "apply_plant_sw",
                                        "turnout_id": ap_w["turnout_id"],
                                        "wiu_id": ap_w["wiu_id"],
                                        "cmd_bit_offset": ap_w.get("cmd_bit_offset"),
                                    }))
                                wa_h = in_body and wa_r.collidepoint(mx, my)
                                done_w = bool(ap_w.get("already_applied"))
                                pygame.draw.rect(self.screen, (32, 118, 68) if wa_h else ((18, 58, 40) if done_w else (22, 74, 46)), wa_r, border_radius=3)
                                pygame.draw.rect(self.screen, (95, 245, 155), wa_r, 1, border_radius=3)
                                wasurf = f_xs_b.render("Done" if done_w else "Apply", True, (225, 255, 235))
                                self.screen.blit(wasurf, (wa_r.x + (w_app_w - wasurf.get_width()) // 2, wa_r.y + 2))
                                if wa_h:
                                    self.hovered_discovery_target = {
                                        "row_rect": wa_r, "kind": "WIU", "id": wid_s,
                                        "mapped_elem": dw.get("mapped_elem") or "",
                                        "candidate_elem": w_eid,
                                        "label": f"Session override: turnout {w_eid} -> WIU {ap_w['wiu_id']}",
                                    }
                            dx_hit = _clip_hit(dx_r)
                            if dx_hit:
                                self.wiu_timeline_action_rects.append((dx_hit, {
                                    "action": "discard_rr_sub",
                                    "obs_id": ot.get("obs_id"),
                                    "rr_name": dw.get("rr_name") or "",
                                    "rr_id": dw.get("rr_id"),
                                    "subdiv_id": dw.get("subdiv_id"),
                                    "label": f"{dw.get('rr_name') or '?'}:{dw.get('subdiv_id')}",
                                }))
                            dx_h = in_body and dx_r.collidepoint(mx, my)
                            pygame.draw.rect(self.screen, (130, 40, 44) if dx_h else (44, 28, 34), dx_r, border_radius=2)
                            self.screen.blit(f_xs_b.render("x", True, (255, 180, 180)), (dx_r.x + 5, dx_r.y + 1))
                        cy += 16
                    for dc in dctcs:
                        if _row_vis(cy, 16):
                            ap_d = dc.get("apply") if isinstance(dc.get("apply"), dict) else None
                            can_ctc_apply = bool(ap_d and ap_d.get("elem_id") in state_elems)
                            ap_eid = str(ap_d.get("elem_id") or "") if ap_d else str(dc.get("mapped_elem") or "")
                            has_ctc_clr = bool(ap_eid in state_elems and _has_applied(ap_eid, ("ctc_id", "ctc_rules")))
                            ctc_app_w = 42 if can_ctc_apply else 0
                            ctc_clr_w = 30 if has_ctc_clr else 0
                            btns_cw = (ctc_app_w + 4 if can_ctc_apply else 0) + (ctc_clr_w + 4 if has_ctc_clr else 0)
                            c_row = pygame.Rect(px + 10, cy, max(60, right_edge - (px + 10) - 22 - btns_cw), 15)
                            if in_body and c_row.collidepoint(mx, my):
                                pygame.draw.rect(self.screen, (52, 32, 62), c_row, border_radius=2)
                                self.hovered_discovery_target = {
                                    "row_rect": c_row, "kind": "CTC", "id": str(dc.get("ctc_id") or ""),
                                    "mapped_elem": dc.get("mapped_elem") or "",
                                    "candidate_elem": dc.get("candidate_elem") or "",
                                    "label": f"CTC {dc.get('ctc_id')} [{dc.get('kc', '?')}] {dc.get('last_summary', '')[:20]}".strip(),
                                }
                            llk = str(dc.get("line_likelihood") or "on_line")
                            ll_tag = "[LINE] " if (fmode != "rr+subdiv" and llk == "on_line") else ("[bg] " if llk == "background" else "")
                            site_tag = "[SITE] " if dc.get("site_wiu_id") is not None else ""
                            cand_s = dc.get("mapped_elem") or f"cand:{dc.get('candidate_elem') or '?'}"
                            attr_s = " [AMBIG]" if dc.get("attribution") == "ambiguous" else ""
                            rule_s = f" rule:{ap_d['ctc_rules']}" if (ap_d and ap_d.get("ctc_rules")) else ""
                            line = f"  {ll_tag}{site_tag}CTC {dc.get('ctc_id')} [{dc.get('kc', '?')}] x{dc.get('change_count', 1)} -> {cand_s}{rule_s} | {dc.get('last_summary', '')[:22]}{attr_s}"
                            c_col = (120, 134, 152) if llk == "background" else ((255, 200, 120) if site_tag else (255, 165, 235))
                            self.screen.blit(f_xs.render(line[:dyn_wide_chars], True, c_col), (px + 12, cy + 1))
                            dx_r = pygame.Rect(right_edge - 18, cy, 16, 15)
                            cx_cur = dx_r.x
                            if has_ctc_clr:
                                cc_r = pygame.Rect(cx_cur - ctc_clr_w - 4, cy, ctc_clr_w, 15)
                                _draw_clr_btn(cc_r, {"action": "clear_ctc", "elem_id": ap_eid}, f"Clear applied CTC on {ap_eid}")
                                cx_cur = cc_r.x
                            if can_ctc_apply:
                                ca_r = pygame.Rect(cx_cur - ctc_app_w - 4, cy, ctc_app_w, 15)
                                ca_hit = _clip_hit(ca_r)
                                if ca_hit:
                                    self.wiu_timeline_action_rects.append((ca_hit, {
                                        "action": "apply_ctc",
                                        "elem_id": ap_d["elem_id"],
                                        "ctc_id": ap_d["ctc_id"],
                                        "ctc_rules": ap_d.get("ctc_rules") or "",
                                    }))
                                ca_h = in_body and ca_r.collidepoint(mx, my)
                                done_c = bool(ap_d.get("already_applied"))
                                pygame.draw.rect(self.screen, (32, 118, 68) if ca_h else ((18, 58, 40) if done_c else (22, 74, 46)), ca_r, border_radius=3)
                                pygame.draw.rect(self.screen, (95, 245, 155), ca_r, 1, border_radius=3)
                                casurf = f_xs_b.render("Done" if done_c else "Apply", True, (225, 255, 235))
                                self.screen.blit(casurf, (ca_r.x + (ctc_app_w - casurf.get_width()) // 2, ca_r.y + 2))
                                if ca_h:
                                    self.hovered_discovery_target = {
                                        "row_rect": ca_r, "kind": "CTC", "id": str(dc.get("ctc_id") or ""),
                                        "mapped_elem": ap_d["elem_id"], "candidate_elem": ap_d["elem_id"],
                                        "label": (
                                            f"Session override: {ap_d['elem_type']} {ap_d['elem_id']} -> CTC {ap_d['ctc_id']}"
                                            f"{' rules ' + ap_d['ctc_rules'] if ap_d.get('ctc_rules') else ''} ({ap_d.get('reason', '')})"
                                        ),
                                    }
                            dx_hit = _clip_hit(dx_r)
                            if dx_hit:
                                self.wiu_timeline_action_rects.append((dx_hit, {
                                    "action": "discard_rr_sub",
                                    "obs_id": ot.get("obs_id"),
                                    "rr_name": dc.get("rr_name") or "",
                                    "rr_id": None,
                                    "subdiv_id": dc.get("subdiv_id"),
                                    "label": f"{dc.get('rr_name') or dc.get('ctc_id')}",
                                }))
                            dx_h = in_body and dx_r.collidepoint(mx, my)
                            pygame.draw.rect(self.screen, (130, 40, 44) if dx_h else (44, 28, 34), dx_r, border_radius=2)
                            self.screen.blit(f_xs_b.render("x", True, (255, 180, 180)), (dx_r.x + 5, dx_r.y + 1))
                        cy += 16
                    cy += 5
        elif is_corridor:
            if not corridor_chains:
                self.screen.blit(f_xs.render("No WIU corridor chains inferred yet.", True, (185, 205, 225)), (px + 10, cy + 4))
                self.screen.blit(
                    f_xs.render("Wait for >= 2 trains to pass consecutive WIUs (12s-300s apart) to reconstruct track order.", True, COLOR_TEXT_DIM),
                    (px + 10, cy + 22),
                )
                cy += 44
            else:
                for c_idx, ch in enumerate(corridor_chains):
                    nodes = ch.get("nodes") or []
                    hops = ch.get("hops") or []
                    ch_rr = str(ch.get("rr_name") or ch.get("rr_code") or "").strip()
                    ch_sub = ch.get("subdiv_id")
                    rs_tag = f" [{ch_rr} Sub {ch_sub}]" if (ch_rr and ch_sub is not None) else (f" [{ch_rr}]" if ch_rr else "")
                    if _row_vis(cy, 16):
                        self.screen.blit(f_xs_b.render(f"Corridor #{c_idx + 1}{rs_tag} ({len(nodes)} WIUs):", True, (115, 245, 210)), (px + 8, cy))
                    cy += 16
                    for n_idx, nd in enumerate(nodes):
                        if _row_vis(cy, 18):
                            wid_s = str(nd.get("wiu_id") or "")
                            is_anc = bool(nd.get("is_closest_anchor"))
                            row_r = pygame.Rect(px + 12, cy, max(60, right_edge - (px + 12) - 4), 18)
                            r_hit = _clip_hit(row_r)
                            if r_hit:
                                self.wiu_timeline_row_rects.append((r_hit, {"kind": "WIU", "id": wid_s}))
                            is_hov = in_body and row_r.collidepoint(mx, my)
                            bg_r = (32, 70, 96) if is_hov else ((42, 48, 22) if is_anc else (20, 30, 44))
                            bd_r = (255, 215, 70) if is_anc else (60, 120, 150)
                            pygame.draw.rect(self.screen, bg_r, row_r, border_radius=3)
                            pygame.draw.rect(self.screen, bd_r, row_r, 1, border_radius=3)

                            nm = f" ({nd['name']})" if nd.get("name") else ""
                            bits_t = f" {nd['base_bits']}b" if nd.get("base_bits") else ""
                            rssi_t = f" {float(nd['avg_rssi']):.1f}dBm" if nd.get("avg_rssi") is not None else ""
                            anc_t = "  *CLOSEST" if is_anc else ""
                            ctc_t = f"  CTC:{nd['ctc_id']}" if nd.get("ctc_id") else ""
                            hop_t = ""
                            if n_idx < len(hops):
                                hp = hops[n_idx]
                                hop_t = f"   |  next: ~{hp.get('median_dt_s', 0)}s ({hp.get('count', 0)}x)"
                            line_txt = f"{n_idx + 1}. WIU {wid_s}{nm}{bits_t}{rssi_t}{anc_t}{ctc_t}{hop_t}"
                            self.screen.blit(f_xs_b.render(line_txt[:dyn_wide_chars], True, (255, 228, 115) if is_anc else (220, 240, 255)), (row_r.x + 6, row_r.y + 3))
                        cy += 21
                    cy += 4
        else:
            if not rows:
                empty_msg = (
                    "No WIU/CTC events match active RR/SubDiv filter yet (click [RR/Sub:ON] to view all)."
                    if (self.wiu_timeline_rr_filter and filter_has_criteria and timeline)
                    else "No WIU or CTC state changes recorded yet."
                )
                self.screen.blit(f_xs.render(empty_msg, True, (150, 165, 185)), (px + 10, cy + 2))
                cy += 20
            else:
                for idx, ev in enumerate(rows):
                    if _row_vis(cy, row_h):
                        r_rect = pygame.Rect(px + 4, cy, max(60, right_edge - (px + 4) - 2), row_h)
                        r_hit = _clip_hit(r_rect)
                        if r_hit:
                            self.wiu_timeline_row_rects.append((r_hit, ev))
                        is_hov = in_body and r_rect.collidepoint(mx, my)
                        if is_hov:
                            pygame.draw.rect(self.screen, (26, 56, 86), r_rect, border_radius=2)
                        elif idx % 2 == 1:
                            pygame.draw.rect(self.screen, (16, 22, 33), r_rect)

                        kind = str(ev.get("kind") or "WIU")
                        ts_v = float(ev.get("ts") or 0.0)
                        t_s = time.strftime("%H:%M:%S", time.localtime(ts_v)) if ts_v > 0 else "--:--:--"
                        dt_s = f"+{float(ev.get('delta_s') or 0.0):.1f}s"
                        k_col = (0, 235, 255) if kind == "WIU" else (255, 115, 220)
                        id_disp = str(ev.get("id") or "")
                        if ev.get("name"):
                            id_disp = f"{id_disp} ({ev['name']})"
                        sum_s = str(ev.get("summary") or "")
                        hint_s = str(ev.get("ctc_hint") or "")
                        if not hint_s and ev.get("rssi") is not None:
                            hint_s = f"{float(ev['rssi']):.1f}dBm ch{ev.get('channel', 0)}"

                        self.screen.blit(f_xs.render(t_s, True, (195, 210, 228)), (px + 8, cy + 2))
                        self.screen.blit(f_xs.render(dt_s, True, (255, 210, 115)), (px + 62, cy + 2))
                        self.screen.blit(f_xs_b.render(kind, True, k_col), (px + 102, cy + 2))
                        self.screen.blit(f_xs.render(id_disp[:28], True, (230, 240, 252)), (px + 140, cy + 2))
                        self.screen.blit(f_xs.render(sum_s[:22], True, (175, 220, 240)), (px + 320, cy + 2))
                        if px + 466 < right_edge - 20:
                            self.screen.blit(f_xs.render(hint_s[:26], True, (110, 245, 165) if ev.get("ctc_hint") else (150, 165, 185)), (px + 466, cy + 2))
                    cy += row_h

        self.screen.set_clip(prev_clip)

        # Update vertical scroll bounds & render scrollbar when content exceeds body viewport
        content_h = max(0, (cy + scroll_y) - y0)
        self.wiu_timeline_max_scroll_y = max(0, content_h - body_rect.height)
        if self.wiu_timeline_scroll_y > self.wiu_timeline_max_scroll_y:
            self.wiu_timeline_scroll_y = self.wiu_timeline_max_scroll_y

        if self.wiu_timeline_max_scroll_y > 0 and body_rect.height >= 24:
            sb_track = pygame.Rect(px + panel_w - 11, body_rect.y + 2, 7, max(16, body_rect.height - 4))
            self.wiu_timeline_scrollbar_track_rect = sb_track
            pygame.draw.rect(self.screen, (22, 30, 44), sb_track, border_radius=3)
            thumb_h = max(22, int(round(sb_track.height * (body_rect.height / float(max(1, content_h))))))
            thumb_h = min(sb_track.height, thumb_h)
            usable_h = max(1, sb_track.height - thumb_h)
            frac = self.wiu_timeline_scroll_y / float(max(1, self.wiu_timeline_max_scroll_y))
            thumb_y = sb_track.y + int(round(frac * usable_h))
            sb_thumb = pygame.Rect(sb_track.x, thumb_y, sb_track.width, thumb_h)
            self.wiu_timeline_scrollbar_thumb_rect = sb_thumb
            sb_active = self.wiu_timeline_scrollbar_dragging or sb_thumb.collidepoint(mx, my)
            pygame.draw.rect(self.screen, frame_c if sb_active else (95, 145, 175), sb_thumb, border_radius=3)

        fy = py + panel_h - footer_h + 3
        pygame.draw.line(self.screen, (40, 58, 82), (px + 6, fy - 3), (px + panel_w - 6, fy - 3), 1)
        scroll_hint = f" | Scroll {int(round(100 * self.wiu_timeline_scroll_y / max(1, self.wiu_timeline_max_scroll_y)))}%" if self.wiu_timeline_max_scroll_y > 0 else ""
        foot_txt = (
            f"Wheel/Bar=Scroll | Corner=Resize | Drag=Move | Click WIU=Bit Research{scroll_hint} | T/Esc=Close"
            if is_observed else (
                f"Click WIU in corridor=Bit Research | Wheel/Bar=Scroll | Corner=Resize{scroll_hint} | T/Esc=Close"
                if is_corridor else f"Click WIU=Bit Research | Wheel/Bar=Scroll | Corner=Resize{scroll_hint} | T/Esc=Close"
            )
        )
        foot_clip = pygame.Rect(px + 6, fy, max(40, panel_w - 28), footer_h - 3)
        prev_fc = self.screen.get_clip()
        self.screen.set_clip(foot_clip)
        self.screen.blit(f_xs.render(foot_txt, True, COLOR_TEXT_DIM), (px + 8, fy + 2))
        self.screen.set_clip(prev_fc)

        # Bottom-right resize grip handle (drag to resize width & height)
        rz_r = pygame.Rect(px + panel_w - 16, py + panel_h - 16, 16, 16)
        self.wiu_timeline_resize_rect = rz_r
        rz_col = (255, 255, 255) if (self.wiu_timeline_resizing or rz_r.collidepoint(mx, my)) else frame_c
        for d in (4, 8, 12):
            pygame.draw.line(self.screen, rz_col, (rz_r.right - d, rz_r.bottom - 2), (rz_r.right - 2, rz_r.bottom - d), 1)

    def _handle_emp_panel_wheel(
        self,
        mx: int,
        my: int,
        event_y: int,
        event_x: int = 0,
        shift_down: bool = False,
    ):
        """Handles vertical row scrolling and Shift+Scroll horizontal cell inspection inside EMP Panel."""
        self.last_scrolled_panel = "emp_panel"
        if shift_down or (event_x != 0 and event_y == 0):
            for cell_rect, c_key, col_k, max_hx in getattr(self, "emp_panel_cell_rects", []):
                if cell_rect.collidepoint(mx, my):
                    scroll_dir = -int(event_y) if (shift_down and event_y != 0) else int(event_x)
                    if scroll_dir != 0:
                        cur_hx = int(self.emp_cell_hscroll.get((c_key, col_k), 0) or 0)
                        new_hx = max(0, min(int(max_hx), cur_hx + scroll_dir * 36))
                        self.emp_cell_hscroll[(c_key, col_k)] = new_hx
                    return
        page_step = max(1, getattr(self, "emp_avail_rows", 8))
        step = 2 if not shift_down else page_step
        delta = -step if event_y > 0 else step
        max_scroll = max(0, getattr(self, "emp_total_items", 0) - page_step)
        self.emp_scroll_offset = max(0, min(max_scroll, self.emp_scroll_offset + delta))

    def _select_emp_row_map_at(self, mx: int, my: int) -> bool:
        """Selects an EMP conversation row to show its link history popup (and GPS map if present)."""
        for row_rect, entry in getattr(self, "emp_panel_row_rects", []):
            if row_rect.collidepoint(mx, my):
                self.last_scrolled_panel = "emp_panel"
                ck = str(entry.get("conv_key") or "")
                if ck:
                    self.emp_history_conv_key = ck
                    self.emp_history_scroll = 0
                    self._request_emp_history_async(ck, packet_count=int(entry.get("packet_count", 0) or 0))
                if entry.get("lat") is not None and entry.get("lon") is not None:
                    try:
                        lat_v = float(entry["lat"])
                        lon_v = float(entry["lon"])
                    except (ValueError, TypeError):
                        return True
                    self.map_selected_id = None
                    self.map_selected_gps = (lat_v, lon_v)
                    self.map_selected_conv_key = ck
                    if entry.get("gps_from_emp"):
                        who = str(entry.get("loco_id") or entry.get("src") or "?").strip()
                    else:
                        who = str(entry.get("correlated_elem_id") or entry.get("loco_id") or entry.get("src") or "?").strip()
                    self.map_selected_label = f"E{entry.get('emsg_id', '')} {who} ({lat_v:.5f}, {lon_v:.5f})"
                    self.status_toast = f"Showing GPS Map & Link History for {self.map_selected_label} (Esc to close)"
                else:
                    self.map_selected_gps = None
                    self.map_selected_conv_key = None
                    self.map_selected_label = ""
                    self.status_toast = (
                        f"Showing Link History for E{entry.get('emsg_id', '')} ({entry.get('src', '?')} -> {entry.get('dst', '?')}) — no GPS coordinates"
                    )
                return True
        return False

    def _request_emp_history_async(self, conv_key: str, packet_count: int = 0):
        """Fetches recent EMP link history over Engine TCP port 5008 without blocking UI rendering."""
        ck = str(conv_key or "").strip()
        if not ck:
            return
        now = time.time()
        with self.emp_history_lock:
            cached = self.emp_history_cache.get(ck)
            if ck in self.emp_history_inflight:
                return
            if cached is not None:
                age = now - float(cached.get("fetched_at", 0.0) or 0.0)
                if age < 0.45:
                    return
                if cached.get("packet_count") == packet_count and age < 5.0:
                    return
            self.emp_history_inflight.add(ck)

        def _worker():
            payload_res: Optional[dict] = None
            try:
                with socket.create_connection((self.engine_host, self.engine_port), timeout=1.2) as sock:
                    sock.sendall(f"GET_EMP_HISTORY {ck}\n".encode("utf-8"))
                    chunks = []
                    while True:
                        chunk = sock.recv(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("ok"):
                        payload_res = parsed
            except Exception:
                payload_res = None
            with self.emp_history_lock:
                self.emp_history_inflight.discard(ck)
                if len(self.emp_history_cache) >= 64 and ck not in self.emp_history_cache:
                    oldest_k = min(
                        self.emp_history_cache.keys(),
                        key=lambda k: float(self.emp_history_cache[k].get("fetched_at", 0.0) or 0.0),
                    )
                    self.emp_history_cache.pop(oldest_k, None)
                prev = self.emp_history_cache.get(ck)
                self.emp_history_cache[ck] = {
                    "payload": payload_res if payload_res is not None else (prev.get("payload") if prev else None),
                    "packet_count": packet_count,
                    "fetched_at": time.time(),
                    "offline": payload_res is None,
                }

        threading.Thread(target=_worker, daemon=True).start()

    def _get_emp_history_entries(self, conv_key: str, live_row: Optional[dict] = None) -> List[dict]:
        """Returns cached Engine history entries, falling back cleanly to live row metadata."""
        ck = str(conv_key or "").strip()
        with self.emp_history_lock:
            cached = self.emp_history_cache.get(ck)
            payload = dict(cached["payload"]) if (cached and isinstance(cached.get("payload"), dict)) else None
        if payload and isinstance(payload.get("entries"), list) and payload["entries"]:
            return list(payload["entries"])
        if live_row:
            fb = {
                "ts": live_row.get("last_seen", 0.0),
                "emsg_id": live_row.get("emsg_id", ""),
                "emsg_name": live_row.get("emsg_name", ""),
                "tier": live_row.get("tier", "normal"),
                "summary": live_row.get("summary", ""),
                "rssi": live_row.get("last_rssi"),
            }
            if live_row.get("lat") is not None and live_row.get("lon") is not None:
                fb["lat"] = live_row["lat"]
                fb["lon"] = live_row["lon"]
            return [fb]
        return []

    @staticmethod
    def _wrap_text_to_px_width(font_obj, text: str, max_px: int) -> List[str]:
        """Word-wraps text cleanly to fit within max_px, splitting long unspaced tokens."""
        max_w = max(40, int(max_px))
        out_lines: List[str] = []
        for raw_para in str(text or "").splitlines():
            para = raw_para.strip()
            if not para:
                continue
            cur = ""
            for tok in para.split():
                cand = f"{cur} {tok}".strip() if cur else tok
                if font_obj.size(cand)[0] <= max_w:
                    cur = cand
                    continue
                if cur:
                    out_lines.append(cur)
                    cur = ""
                if font_obj.size(tok)[0] <= max_w:
                    cur = tok
                else:
                    piece = ""
                    for ch in tok:
                        if piece and font_obj.size(piece + ch)[0] > max_w:
                            out_lines.append(piece)
                            piece = ch
                        else:
                            piece += ch
                    cur = piece
            if cur:
                out_lines.append(cur)
        return out_lines

    def draw_emp_history_popup(self, state: Optional[dict]):
        """Draws the resizable, line-wrapped EMP Link History card (on click) or brief preview tooltip (on hover)."""
        self.emp_history_rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_close_rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_resize_rect = pygame.Rect(0, 0, 0, 0)
        self.emp_history_row_rects = []
        self.emp_history_max_scroll = 0
        self._emp_history_wrap_counts: List[int] = []
        if not state or self.train_assign_active or self.show_coverage_map or self.obs_sig_modal_active or self.obs_train_modal_active:
            return
        emp_st = state.get("emp_panel") if isinstance(state, dict) else None
        entries_map = {str(r.get("conv_key") or ""): r for r in ((emp_st or {}).get("entries") or [])}

        # Case A: Pinned interactive EMP Link History Card after clicking a row
        if self.emp_history_conv_key:
            ck = self.emp_history_conv_key
            live_row = entries_map.get(ck)
            if live_row is not None:
                self._request_emp_history_async(ck, packet_count=int(live_row.get("packet_count", 0) or 0))
            hist_entries = self._get_emp_history_entries(ck, live_row)
            tier_colors = {
                "red": (255, 82, 82),
                "cyan": (65, 230, 245),
                "blue": (105, 180, 255),
                "normal": (205, 215, 232),
            }
            if self.emp_history_size is None:
                sw, sh = self.prefs.get_size("SYS_EMP_HISTORY", 720, 280)
                self.emp_history_size = (int(sw), int(sh))
            raw_w, raw_h = self.emp_history_size
            pop_w = max(420, min(max(420, self.width - 16), int(raw_w)))
            pop_h = max(160, min(max(160, self.height - 80), int(raw_h)))

            if self.emp_history_pos is None:
                ep_r = self.emp_panel_rect
                px = ep_r.x if ep_r.width > 0 else 24
                py = (ep_r.bottom + 8) if ep_r.width > 0 else 80
                if py + pop_h > self.height - 46 and ep_r.y - pop_h - 8 >= 52:
                    py = ep_r.y - pop_h - 8
            else:
                px, py = self.emp_history_pos
            px = max(8, min(self.width - pop_w - 8, int(px)))
            py = max(52, min(self.height - pop_h - 28, int(py)))
            card_r = pygame.Rect(px, py, pop_w, pop_h)
            if self.map_inset_rect.width > 0 and card_r.colliderect(self.map_inset_rect) and self.emp_history_pos is None:
                alt_x = max(8, self.map_inset_rect.x - pop_w - 12)
                if alt_x + pop_w < self.map_inset_rect.x:
                    card_r.x = alt_x
                    px = alt_x

            self.emp_history_rect = card_r
            surf = pygame.Surface((pop_w, pop_h), pygame.SRCALPHA)
            surf.fill((12, 18, 28, 240))
            pygame.draw.rect(surf, (0, 210, 255), (0, 0, pop_w, pop_h), 1, border_radius=6)
            link_disp = ck.replace("->", " -> ")
            pkt_c = int((live_row or {}).get("packet_count", len(hist_entries)) or len(hist_entries))
            hdr_s = f"EMP LINK HISTORY: {link_disp} ({pkt_c} pkts)"
            prev_clip = surf.get_clip()
            surf.set_clip(pygame.Rect(10, 4, max(80, pop_w - 42), 20))
            surf.blit(self.font_sm_bold.render(hdr_s, True, (115, 235, 255)), (10, 7))
            surf.set_clip(prev_clip)

            close_r_local = pygame.Rect(pop_w - 24, 5, 18, 18)
            self.emp_history_close_rect = pygame.Rect(px + close_r_local.x, py + close_r_local.y, 18, 18)
            m_pos = pygame.mouse.get_pos()
            c_hov = self.emp_history_close_rect.collidepoint(m_pos)
            pygame.draw.rect(surf, (130, 42, 52) if c_hov else (55, 32, 42), close_r_local, border_radius=3)
            pygame.draw.rect(surf, (230, 95, 105), close_r_local, 1, border_radius=3)
            surf.blit(self.font_sm_bold.render("X", True, (245, 230, 235)), (close_r_local.x + 5, close_r_local.y + 2))
            pygame.draw.line(surf, (45, 68, 95), (8, 27), (pop_w - 8, 27), 1)

            body_top = 31
            body_bot = pop_h - 24
            body_h = max(36, body_bot - body_top)
            body_w = max(120, pop_w - 22)
            body_wrap_w = max(160, body_w - 28)

            # Pre-wrap every history entry into multi-line blocks
            blocks = []
            content_h = 0
            for item in hist_entries:
                ename = str(item.get("emsg_name") or "").strip()
                raw_sum = str(item.get("summary") or "").strip()
                if not raw_sum and ename:
                    raw_sum = ename
                w_lines = self._wrap_text_to_px_width(self.font_sm, raw_sum, body_wrap_w) if raw_sum else []
                self._emp_history_wrap_counts.append(len(w_lines))
                blk_h = 20 + (len(w_lines) * 16 + 3 if w_lines else 2)
                blocks.append((item, w_lines, blk_h))
                content_h += blk_h + 3

            self.emp_history_max_scroll = max(0, content_h - body_h)
            self.emp_history_scroll = max(0, min(self.emp_history_max_scroll, self.emp_history_scroll))
            body_rect_local = pygame.Rect(6, body_top, body_w, body_h)
            body_rect_scr = pygame.Rect(px + 6, py + body_top, body_w, body_h)

            if not blocks:
                surf.blit(self.font_sm.render("No history available yet for this link.", True, COLOR_TEXT_DIM), (12, 34))
            else:
                surf.set_clip(body_rect_local)
                cur_y = body_top - self.emp_history_scroll
                for idx, (item, w_lines, blk_h) in enumerate(blocks):
                    row_l = pygame.Rect(6, cur_y, body_w, blk_h)
                    if cur_y + blk_h >= body_top and cur_y <= body_bot:
                        row_s = pygame.Rect(px + 6, py + cur_y, body_w, blk_h).clip(body_rect_scr)
                        if row_s.height > 0:
                            self.emp_history_row_rects.append((row_s, item))
                        has_it_gps = item.get("lat") is not None and item.get("lon") is not None
                        if row_s.width > 0 and row_s.collidepoint(m_pos):
                            pygame.draw.rect(surf, (28, 62, 92) if has_it_gps else (24, 38, 56), row_l, border_radius=3)
                        elif idx % 2 == 1:
                            pygame.draw.rect(surf, (16, 23, 34), row_l, border_radius=2)

                        ts_v = float(item.get("ts") or 0.0)
                        t_s = time.strftime("%H:%M:%S", time.localtime(ts_v)) if ts_v > 0 else "--:--:--"
                        eid_s = str(item.get("emsg_id") or "")
                        ename = str(item.get("emsg_name") or "").strip()
                        t_col = tier_colors.get(str(item.get("tier") or "normal").lower(), (205, 215, 232))
                        surf.blit(self.font_sm.render(t_s, True, (150, 170, 195)), (10, cur_y + 2))

                        msg_lbl = f"E{eid_s} {ename}" if (ename and ename != f"EMP {eid_s}") else f"E{eid_s}"
                        hdr_max_w = max(80, pop_w - (180 if has_it_gps else 140))
                        surf.set_clip(body_rect_local.clip(pygame.Rect(74, cur_y, hdr_max_w, 18)))
                        surf.blit(self.font_sm_bold.render(msg_lbl, True, t_col), (74, cur_y + 2))
                        surf.set_clip(body_rect_local)

                        if has_it_gps:
                            gps_r = pygame.Rect(pop_w - 94, cur_y + 2, 34, 15)
                            pygame.draw.rect(surf, (24, 82, 96), gps_r, border_radius=3)
                            pygame.draw.rect(surf, (0, 210, 240), gps_r, 1, border_radius=3)
                            surf.blit(self.font_sm.render("GPS", True, (225, 250, 255)), (gps_r.x + 5, gps_r.y + 1))

                        r_v = item.get("rssi")
                        r_txt = f"{int(round(float(r_v)))}dB" if r_v is not None else "--"
                        surf.blit(self.font_sm.render(r_txt[:6], True, (160, 185, 210)), (pop_w - 56, cur_y + 2))

                        for li, line_txt in enumerate(w_lines):
                            ly_off = cur_y + 20 + li * 16
                            surf.blit(self.font_sm.render(line_txt, True, (225, 235, 248)), (24, ly_off))
                    cur_y += blk_h + 3
                surf.set_clip(prev_clip)

                # Right-edge scrollbar when wrapped content exceeds visible viewport
                if self.emp_history_max_scroll > 0 and body_h >= 24:
                    sb_x = pop_w - 11
                    pygame.draw.rect(surf, (22, 30, 44), (sb_x, body_top, 5, body_h), border_radius=2)
                    thumb_h = max(18, int(round(body_h * (body_h / float(max(1, content_h))))))
                    thumb_h = min(body_h, thumb_h)
                    usable = max(1, body_h - thumb_h)
                    frac = self.emp_history_scroll / float(max(1, self.emp_history_max_scroll))
                    thumb_y = body_top + int(round(frac * usable))
                    pygame.draw.rect(surf, (80, 185, 235), (sb_x, thumb_y, 5, thumb_h), border_radius=2)

            foot_y = pop_h - 19
            pygame.draw.line(surf, (40, 58, 82), (8, foot_y - 3), (pop_w - 8, foot_y - 3), 1)
            foot_s = "Newest first | Drag=Move | Corner=Resize | Wheel=Scroll | Click [GPS] row=Map | Esc=Close"
            surf.set_clip(pygame.Rect(8, foot_y - 1, max(60, pop_w - 28), 18))
            surf.blit(self.font_sm.render(foot_s, True, COLOR_TEXT_DIM), (10, foot_y))
            surf.set_clip(prev_clip)

            # Bottom-right resize grip handle (drag to resize width & height)
            rz_local = pygame.Rect(pop_w - 16, pop_h - 16, 16, 16)
            self.emp_history_resize_rect = pygame.Rect(px + rz_local.x, py + rz_local.y, 16, 16)
            rz_col = (255, 255, 255) if (self.emp_history_resizing or self.emp_history_resize_rect.collidepoint(m_pos)) else (0, 210, 255)
            for d in (4, 8, 12):
                pygame.draw.line(surf, rz_col, (rz_local.right - d, rz_local.bottom - 2), (rz_local.right - 2, rz_local.bottom - d), 1)

            self.screen.blit(surf, (px, py))
            return

        # Case B: Compact non-blocking hover preview tooltip when row has >=2 messages (and no CTC locator collision)
        hov_row = getattr(self, "hovered_emp_any_row", None)
        hov_rect = getattr(self, "hovered_emp_any_rect", None)
        if hov_row and hov_rect and getattr(self, "hovered_emp_row", None) is None:
            hc = int(hov_row.get("history_count", 0) or 0)
            if hc > 1:
                ck_h = str(hov_row.get("conv_key") or "")
                h_list = self._get_emp_history_entries(ck_h, hov_row)[:4]
                if h_list:
                    tip_w = min(560, max(320, self.width - 40))
                    tip_h = 26 + len(h_list) * 18 + 10
                    tx = max(8, min(self.width - tip_w - 8, hov_rect.x + 12))
                    ty = hov_rect.bottom + 4
                    if ty + tip_h > self.height - 28:
                        ty = max(52, hov_rect.top - tip_h - 4)
                    tsurf = pygame.Surface((tip_w, tip_h), pygame.SRCALPHA)
                    tsurf.fill((12, 18, 28, 232))
                    pygame.draw.rect(tsurf, (65, 165, 215), (0, 0, tip_w, tip_h), 1, border_radius=5)
                    tsurf.blit(self.font_sm_bold.render(f"Recent on link ({len(h_list)}/{hc}) - Click row to pin:", True, (120, 225, 255)), (8, 5))
                    prev_tc = tsurf.get_clip()
                    for idx, it in enumerate(h_list):
                        ry = 24 + idx * 18
                        ts_v = float(it.get("ts") or 0.0)
                        t_s = time.strftime("%H:%M:%S", time.localtime(ts_v)) if ts_v > 0 else "--:--:--"
                        line_t = f"{t_s} E{it.get('emsg_id', '')}: {it.get('summary') or it.get('emsg_name') or ''}"
                        tsurf.set_clip(pygame.Rect(8, ry, tip_w - 16, 17))
                        tsurf.blit(self.font_sm.render(line_t, True, (220, 232, 245)), (8, ry))
                    tsurf.set_clip(prev_tc)
                    self.screen.blit(tsurf, (tx, ty))

    def _adjust_map_inset_zoom(self, delta: int) -> int:
        """Adjusts zoom level (4..18) for the floating GPS map inset."""
        cur_z = int(getattr(self.map_manager, "zoom", 12) or 12)
        new_z = max(4, min(18, cur_z + int(delta)))
        self.map_manager.zoom = new_z
        self.status_toast = f"GPS Map Zoom: Z{new_z} (Wheel or +/- on map)"
        return new_z

    def draw_gps_map_inset_if_selected(self, state: Optional[dict]):
        self.map_inset_rect = pygame.Rect(0, 0, 0, 0)
        self.map_inset_zoom_in_rect = pygame.Rect(0, 0, 0, 0)
        self.map_inset_zoom_out_rect = pygame.Rect(0, 0, 0, 0)
        if not state:
            return
        elements = state.get("elements", {})
        target_gps: Optional[Tuple[float, float]] = None
        all_gps_pts: List[Tuple[float, float, bool]] = []
        caption = ""

        if self.map_selected_gps is not None:
            # Refresh coordinates if live EMP conversation updates while inset is open
            if self.map_selected_conv_key:
                emp_st = state.get("emp_panel") or {}
                for row in (emp_st.get("entries") or []):
                    if row.get("conv_key") == self.map_selected_conv_key:
                        corr_matches = find_correlated_elements_for_emp(row, elements)
                        la, lo, corr_eid, _ = resolve_emp_row_gps(row, corr_matches)
                        if la is not None and lo is not None:
                            self.map_selected_gps = (la, lo)
                            has_own = (row.get("lat") is not None and row.get("lon") is not None)
                            who = str(row.get("loco_id") or row.get("src") or "?").strip() if has_own else str(corr_eid or row.get("loco_id") or row.get("src") or "?").strip()
                            self.map_selected_label = f"E{row.get('emsg_id', '')} {who} ({la:.5f}, {lo:.5f})"
                        break
            target_gps = (float(self.map_selected_gps[0]), float(self.map_selected_gps[1]))
            all_gps_pts = [
                (float(el["gps"][0]), float(el["gps"][1]), False)
                for el in elements.values()
                if el.get("gps") and len(el["gps"]) >= 2
            ]
            all_gps_pts.append((target_gps[0], target_gps[1], True))
            caption = self.map_selected_label
        elif self.map_selected_id:
            sel_el = elements.get(self.map_selected_id)
            if not sel_el or not sel_el.get("gps"):
                return
            target_gps = (float(sel_el["gps"][0]), float(sel_el["gps"][1]))
            all_gps_pts = [
                (float(el["gps"][0]), float(el["gps"][1]), eid == self.map_selected_id)
                for eid, el in elements.items()
                if el.get("gps") and len(el["gps"]) >= 2
            ]
        else:
            return

        map_w, map_h = 280, 210
        inset_surf = self.map_manager.render_gps_inset(target_gps, all_gps_pts, width=map_w, height=map_h)
        if caption:
            cap_surf = self.font_sm.render(caption[:44], True, (220, 245, 255))
            cap_bg = pygame.Surface((cap_surf.get_width() + 10, cap_surf.get_height() + 6), pygame.SRCALPHA)
            cap_bg.fill((12, 18, 28, 215))
            inset_surf.blit(cap_bg, (4, 4))
            inset_surf.blit(cap_surf, (9, 7))
        dest_x = self.width - map_w - 16
        dest_y = self.height - map_h - 46
        self.map_inset_rect = pygame.Rect(dest_x, dest_y, map_w, map_h)
        self.screen.blit(inset_surf, (dest_x, dest_y))

        # Zoom controls (- / Z# / +) on bottom-right corner of the GPS inset
        m_pos = pygame.mouse.get_pos()
        cur_z = int(getattr(self.map_manager, "zoom", 12) or 12)
        btn_sz = 20
        plus_r = pygame.Rect(dest_x + map_w - btn_sz - 6, dest_y + map_h - btn_sz - 6, btn_sz, btn_sz)
        minus_r = pygame.Rect(plus_r.x - btn_sz - 4, plus_r.y, btn_sz, btn_sz)
        self.map_inset_zoom_in_rect = plus_r
        self.map_inset_zoom_out_rect = minus_r

        z_surf = self.font_sm.render(f"Z{cur_z}", True, (220, 238, 255))
        z_bg = pygame.Surface((z_surf.get_width() + 10, btn_sz), pygame.SRCALPHA)
        z_bg.fill((12, 18, 28, 205))
        z_x = minus_r.x - z_bg.get_width() - 4
        self.screen.blit(z_bg, (z_x, plus_r.y))
        self.screen.blit(z_surf, (z_x + 5, plus_r.y + 3))

        for b_rect, b_lbl in ((minus_r, "-"), (plus_r, "+")):
            hov = b_rect.collidepoint(m_pos)
            pygame.draw.rect(self.screen, (28, 86, 128) if hov else (20, 28, 42), b_rect, border_radius=4)
            pygame.draw.rect(self.screen, (0, 225, 255) if hov else (95, 130, 175), b_rect, 1, border_radius=4)
            t_s = self.font_sm_bold.render(b_lbl, True, (240, 248, 255))
            self.screen.blit(t_s, (b_rect.x + (btn_sz - t_s.get_width()) // 2, b_rect.y + 2))

    def draw_hud(self, state: Optional[dict]):
        bar_h = 46
        hud_surf = self._get_panel_bg_surface(
            self.width, bar_h, (18, 22, 32, 240), border_rgb=None, line_edge=("bottom", COLOR_HUD_BORDER, 2)
        )
        self.screen.blit(hud_surf, (0, 0))

        self.hud_buttons.clear()
        is_logging = bool(state.get("raw_packet_logging")) if state else False
        flash_rec = (int(time.time() * 2.0) % 2) == 0
        rec_label = ("* REC LOG" if flash_rec else "* REC LOG") if is_logging else "RawLog:Off"

        is_res_mode = bool(getattr(self, "research_mode", False))
        btn_specs = [
            ("prev", "<< Prev [", 10, 74),
            ("pause", "Resume (Space)" if self.paused else "Pause (Space)", 88, 118),
            ("next", "Next ] >>", 210, 74),
            ("live", "LIVE (L)", 288, 70),
            ("edit", f"Edit: {'ON' if self.edit_mode else 'OFF'} (E)", 362, 102),
            ("save", "Save Prefs (S)", 468, 108),
            ("toggle_labels", "Lbls(On)" if self.show_labels else "Lbls(Off)", 580, 72),
            ("toggle_inferred", "InfTrns(On)" if self.show_inferred_trains else "InfTrns(Off)", 656, 92),
            ("toggle_raw_log", rec_label, 752, 92),
            ("coverage_map", "CovMap (M)", 848, 92),
            ("banc_layouts", "CloudLayouts (B)", 944, 116),
            ("local_layout", "Layout (O)", 1064, 88),
            ("toggle_research_mode", "Mode: Research" if is_res_mode else "Mode: Monitor", 1156, 116),
        ]

        for key, text, bx, bw in btn_specs:
            rect = pygame.Rect(bx, 8, bw, 30)
            self.hud_buttons[key] = rect
            active = (key == "pause" and self.paused) or (key == "edit" and self.edit_mode)
            if key == "toggle_raw_log" and is_logging:
                bg = (195, 35, 35) if flash_rec else (115, 25, 25)
            elif key == "toggle_research_mode":
                bg = (20, 132, 148) if is_res_mode else (36, 58, 86)
            elif key == "coverage_map" and self.show_coverage_map:
                bg = (35, 140, 75)
            elif key == "banc_layouts" and self.banc_coverage_modal:
                bg = (32, 115, 125)
            elif key == "local_layout" and self.local_layout_prompt_active:
                bg = (35, 80, 135)
            elif active:
                bg = (210, 120, 25)
            else:
                bg = (38, 48, 66)
            pygame.draw.rect(self.screen, bg, rect, border_radius=5)
            border_c = (85, 235, 255) if (key == "toggle_research_mode" and is_res_mode) else COLOR_HUD_BORDER
            pygame.draw.rect(self.screen, border_c, rect, 1, border_radius=5)
            t_surf = self.font_sm_bold.render(text, True, (255, 255, 255))
            self.screen.blit(t_surf, (bx + (bw - t_surf.get_width()) // 2, 15))

        hist_len = len(self.live_history)
        cur_idx = self.paused_idx + 1 if self.paused and self.paused_history else hist_len
        mode_badge = f"PAUSED ({cur_idx}/{len(self.paused_history)})" if self.paused and self.paused_history else f"LIVE ({cur_idx}/{HISTORY_MAX_LEN})"
        badge_col = COLOR_EDIT_ACCENT if self.paused else COLOR_TRACK_GREEN

        ver_str = state.get("version", VERSION) if state else VERSION
        layout_name = self.prefs.layout_filename
        status_str = f"{layout_name} | {self.zoom:.2f}x | Rx:{hist_len}"
        badge_surf = self.font_md.render(mode_badge, True, badge_col)
        self.screen.blit(badge_surf, (1280, 14))
        self.screen.blit(self.font_sm_thin.render(status_str, True, COLOR_TEXT), (1288 + badge_surf.get_width(), 16))

        footer_h = 34

        # Draw suggested local layout completion popup
        if self.local_layout_prompt_active and getattr(self, "local_layout_suggestions", None):
            suggestions = self.local_layout_suggestions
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

            hdr_lbl = self.font_sm.render("LOCAL LAYOUTS  (Tab = Complete,  \u2191\u2193 = Select,  Click = Choose,  Dbl-Click / Enter = Load)", True, (130, 175, 220))
            self.screen.blit(hdr_lbl, (pop_x + 10, pop_y + 4))
            pygame.draw.line(self.screen, (40, 65, 95), (pop_x + 6, pop_y + hdr_h), (pop_x + pop_w - 6, pop_y + hdr_h), 1)

            mx_pos, my_pos = pygame.mouse.get_pos()
            self.local_layout_suggestion_rects.clear()

            for idx, cand in enumerate(suggestions):
                ry = pop_y + hdr_h + 4 + idx * row_h
                r = pygame.Rect(pop_x + 4, ry, pop_w - 8, row_h - 2)
                self.local_layout_suggestion_rects.append((r, cand))

                is_sel = (idx == self.local_layout_selected_idx)
                is_hov = r.collidepoint(mx_pos, my_pos)

                if is_sel:
                    pygame.draw.rect(self.screen, (35, 80, 135), r, border_radius=4)
                    pygame.draw.rect(self.screen, COLOR_EDIT_ACCENT, r, 1, border_radius=4)
                elif is_hov:
                    pygame.draw.rect(self.screen, (28, 48, 75), r, border_radius=4)

                tag_surf = self.font_sm_bold.render("[FILE]", True, (100, 180, 240))
                self.screen.blit(tag_surf, (r.x + 8, r.y + 3))

                txt_color = (255, 255, 255) if is_sel else ((220, 235, 255) if is_hov else COLOR_TEXT)
                item_surf = self.font_sm.render(cand, True, txt_color)
                self.screen.blit(item_surf, (r.x + 60, r.y + 3))

        foot_surf = self._get_panel_bg_surface(
            self.width, footer_h, (18, 22, 32, 235), border_rgb=None, line_edge=("top", COLOR_HUD_BORDER, 1)
        )
        self.screen.blit(foot_surf, (0, self.height - footer_h))

        if self.local_layout_prompt_active:
            btn_w = 104
            btn_h = 24
            btn_x = max(14, self.width - btn_w - 14)
            btn_y = self.height - footer_h + (footer_h - btn_h) // 2
            browse_rect = pygame.Rect(btn_x, btn_y, btn_w, btn_h)
            self.local_layout_browse_rect = browse_rect
            mx_p, my_p = pygame.mouse.get_pos()
            hov = browse_rect.collidepoint(mx_p, my_p)
            pygame.draw.rect(self.screen, (48, 108, 168) if hov else (34, 76, 122), browse_rect, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_EDIT_ACCENT if hov else (95, 155, 215), browse_rect, 1, border_radius=4)
            br_lbl = self.font_sm_bold.render("Browse...", True, (245, 250, 255))
            self.screen.blit(br_lbl, (browse_rect.centerx - br_lbl.get_width() // 2, browse_rect.centery - br_lbl.get_height() // 2))

            prompt = f"LOAD LOCAL LAYOUT > {self.local_layout_buffer}_   (Enter=Load in Engine, Esc=Cancel, Tab=Complete, Ctrl+BS=Clear)"
            clip_w = max(40, btn_x - 24)
            prev_clip = self.screen.get_clip()
            self.screen.set_clip(pygame.Rect(14, self.height - footer_h, clip_w, footer_h))
            self.screen.blit(self.font_md.render(prompt, True, COLOR_EDIT_ACCENT), (14, self.height - 25))
            self.screen.set_clip(prev_clip)
        elif self.renaming_active and self.selected_id:
            self.local_layout_browse_rect = pygame.Rect(0, 0, 0, 0)
            prompt = f"RENAME [{self.selected_id}] > {self.rename_buffer}_   (Enter=Save, Esc=Cancel, Ctrl+BS=Clear)"
            self.screen.blit(self.font_md.render(prompt, True, COLOR_EDIT_ACCENT), (14, self.height - 25))
        elif self.selected_id and state:
            self.local_layout_browse_rect = pygame.Rect(0, 0, 0, 0)
            target = self._lookup_any_element(state, self.selected_id)
            if target:
                lx, ly = self.get_elem_logical_pos(target)
                lbl = self.get_elem_label(target)
                gps_info = f" | GPS: {target['gps']}" if target.get("gps") else ""
                info = (
                    f"[{VERSION}] Selected: {self.selected_id} ({target.get('elem_type')}) | "
                    f"Label: '{lbl}' | Pos: ({lx:.1f},{ly:.1f}) | WIU: {target.get('wiu_id', 'None')}{gps_info} | C=CTC Bits"
                )
                self.screen.blit(self.font_sm_bold.render(info, True, COLOR_SELECT_RING), (14, self.height - 23))
        else:
            self.local_layout_browse_rect = pygame.Rect(0, 0, 0, 0)
            if getattr(self, "research_mode", False):
                help_txt = f"[{VERSION}] [RESEARCH MODE] {self.status_toast}  |  P=WIU Bits | C=CTC Bits | T=Timeline | F2=Monitor Mode"
            else:
                help_txt = f"[{VERSION}] [MONITOR MODE] {self.status_toast}  |  Right-Click=GPS Map | Dbl-Click=Details | F2=Research Mode"
            self.screen.blit(self.font_sm_thin.render(help_txt, True, COLOR_TEXT_DIM), (14, self.height - 23))

    def close(self):
        self._heartbeat_running = False
        self._stream_running = False
        if hasattr(self, "_stream_sock") and self._stream_sock:
            try:
                self._stream_sock.close()
            except OSError:
                pass
        try:
            self.receiver.close()
        except Exception:
            pass
        for attr in ("_stream_thread", "_heartbeat_thread"):
            th = getattr(self, attr, None)
            if th is not None and th.is_alive() and th is not threading.current_thread():
                th.join(timeout=0.3)

    shutdown = close

    @staticmethod
    def _state_needs_flash(state: Optional[dict]) -> bool:
        """Return True if any collision, flashing aspect, or flashing signal needs 4 Hz blink redraws."""
        if not isinstance(state, dict):
            return False
        if state.get("collisions"):
            return True
        elements = state.get("elements")
        if isinstance(elements, dict):
            for el in elements.values():
                if isinstance(el, dict) and (el.get("flashing") or el.get("collision_warning")):
                    return True
        wiu_res = state.get("wiu_research")
        if isinstance(wiu_res, dict):
            obs_sigs = wiu_res.get("observed_signals")
            if isinstance(obs_sigs, list):
                for s in obs_sigs:
                    if isinstance(s, dict) and s.get("flashing"):
                        return True
        return False

    def run(self):
        running = True
        last_flash_on = None
        last_idle_draw_ts = 0.0
        last_toast = getattr(self, "status_toast", "")
        has_flashing = self._state_needs_flash(self.current_state())
        force_redraw = True
        try:
            while running:
                incoming_states = self.receiver.poll_packets()
                while self._pending_stream_states:
                    try:
                        incoming_states.append(self._pending_stream_states.popleft())
                    except IndexError:
                        break
                while self._pending_heartbeat_states:
                    try:
                        incoming_states.append(self._pending_heartbeat_states.popleft())
                    except IndexError:
                        break
                if incoming_states:
                    self.last_packet_time = time.time()
                    for st in incoming_states:
                        self.total_packets_received += 1
                        self._record_live_state(st)
                    has_flashing = self._state_needs_flash(self.current_state())

                running = self.handle_events()
                had_input = bool(getattr(self, "_last_events_had_activity", False))
                now_ts = time.time()
                flash_on = (int(now_ts * 4.0) % 2) == 0
                cur_toast = getattr(self, "status_toast", "")
                toast_changed = cur_toast != last_toast
                modal_cursor_active = bool(
                    self.renaming_active
                    or self.train_assign_active
                    or self.obs_train_modal_active
                    or self.obs_sig_modal_active
                    or self.chat_id_modal_active
                    or self.chat_active_field
                    or self.local_layout_prompt_active
                )
                flash_changed = (has_flashing or modal_cursor_active) and (flash_on != last_flash_on)
                idle_tick = (now_ts - last_idle_draw_ts) >= 0.5
                dirty = force_redraw or bool(incoming_states) or had_input or toast_changed or flash_changed or idle_tick

                if dirty:
                    self.screen.fill(COLOR_BG)
                    self.draw_grid()

                    state = self.current_state()
                    if state:
                        ref_now = self.get_reference_now(state)
                        elements = state.get("elements", {})
                        self.draw_layout_state(state, flash_on, ref_now)
                        self.draw_nodes_and_overlays(elements, flash_on, ref_now)
                        in_research_ui = bool(getattr(self, "research_mode", False))
                        if in_research_ui:
                            self.draw_observed_trains_overlay(state)
                        self.draw_telemetry_panels(state)
                        self.draw_hovered_train_locator(state)
                        self.draw_hovered_wiu_locator(state)
                        self.draw_hovered_emp_locator(state)
                        self.draw_gps_map_inset_if_selected(state)
                        self.draw_emp_history_popup(state)
                        self.draw_readonly_inspector(state, ref_now)
                        if in_research_ui:
                            self.draw_ctc_bits_panel(state, ref_now)
                            self.draw_wiu_research_panel(state, ref_now)
                            self.draw_wiu_timeline_panel(state, ref_now)
                            self.draw_hovered_discovery_locator(state)

                    if self.show_coverage_map:
                        self.coverage_map_view.draw(
                            self.screen, state, self.width, self.height,
                            self.font_sm_bold, self.font_sm_thin, self.font_md, self.font_lg
                        )

                    self.draw_hud(state)
                    if self.confirm_start_over_active:
                        self.draw_confirm_start_over_modal()
                    elif self.chat_id_modal_active:
                        self.draw_chat_identity_dialog()
                    elif self.obs_sig_modal_active:
                        self.draw_observed_signal_modal(state)
                    elif self.obs_train_modal_active:
                        self.draw_observed_train_modal(state)
                    elif self.train_assign_active:
                        self.draw_train_assign_dialog()
                    else:
                        self._draw_element_hover_tooltip(state)
                    if self.banc_coverage_modal:
                        self.banc_coverage_modal.draw(self.screen, self.font_sm, self.font_md, self.font_sm_bold)
                    pygame.display.flip()

                    force_redraw = False
                    last_flash_on = flash_on
                    last_toast = cur_toast
                    last_idle_draw_ts = now_ts
                    is_interacting = had_input or bool(
                        getattr(self, "is_panning", False)
                        or getattr(self, "dragging_id", None)
                        or getattr(self, "resizing_panel_id", None)
                    )
                    self.clock.tick(35 if is_interacting else 24)
                else:
                    # Yield CPU cleanly when scene is idle so host PC stays responsive
                    pygame.time.wait(30)
        finally:
            self.save_preferences()
            self.close()
            pygame.quit()


def main():
    parser = argparse.ArgumentParser(description=f"Pygame Railroad Dispatcher Display Engine ({VERSION})")
    parser.add_argument("--config", default="config.json", help="Path to config.json (loads viewer configuration)")
    parser.add_argument("--mcast-group", default=None, help=f"UDP Multicast group (default: {DEFAULT_MCAST_GROUP})")
    parser.add_argument("--mcast-port", type=int, default=None, help=f"UDP Multicast port (default: {DEFAULT_MCAST_PORT})")
    parser.add_argument("--engine-host", default=None, help=f"Remote DispatcherEngine TCP host (default: {DEFAULT_ENGINE_HOST})")
    parser.add_argument("--engine-port", type=int, default=None, help=f"Remote DispatcherEngine TCP port (default: {DEFAULT_ENGINE_PORT})")
    parser.add_argument("--stale-timeout", type=float, default=None, help="Seconds of inactivity before element turns gray")
    parser.add_argument("--bind-ip", "--interface", default=None, help="Local network interface IP to bind/listen for multicast")
    parser.add_argument("--banc-config", default=None, help="Path to configuration file with Banc parameters")
    args = parser.parse_args()

    cfg_viewer = {}
    cfg_file = args.config
    if not os.path.exists(cfg_file):
        alt = os.path.join("config", cfg_file)
        if os.path.exists(alt):
            cfg_file = alt

    if cfg_file and os.path.exists(cfg_file):
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
                if isinstance(cdata, dict):
                    cfg_viewer = cdata.get("viewer", {})
        except Exception:
            pass

    mcast_group = args.mcast_group or cfg_viewer.get("mcast_group") or DEFAULT_MCAST_GROUP
    mcast_port = int(args.mcast_port or cfg_viewer.get("mcast_port") or DEFAULT_MCAST_PORT)
    engine_host = args.engine_host or cfg_viewer.get("engine_host") or DEFAULT_ENGINE_HOST
    engine_port = int(args.engine_port or cfg_viewer.get("engine_port") or DEFAULT_ENGINE_PORT)
    stale_timeout = float(args.stale_timeout or cfg_viewer.get("stale_timeout") or 15.0)
    banc_config_path = args.banc_config or (cfg_file if (cfg_file and os.path.exists(cfg_file)) else None)

    app = DispatcherPygameRenderer(
        mcast_group=mcast_group,
        mcast_port=mcast_port,
        engine_host=engine_host,
        engine_port=engine_port,
        stale_timeout_sec=stale_timeout,
        bind_ip=args.bind_ip,
        banc_config=banc_config_path,
    )
    app.run()


if __name__ == "__main__":
    main()