#!/usr/bin/env python3
# Copyright by AB
# Licensed under the MIT License.
"""
Railroad Dispatcher Display Logic Engine (v26.117.2)
Features:
  - Added label_pos ('top', 'bottom', 'left', 'right') to BaseElement.
  - TCP Layout Server (serves layout dictionary & layout_filename to remote renderers)
  - External PacketParser integration via parse_packets.py
  - Sequence rollover validation & bitwise extraction (_packet_rules_ and _base_)
  - Cached regional signals_NNN.json tables & 'over' token lamp position matching
  - Active Train Tracker & Scroller (Train ID/Name, Speed MPH, Direction, Last Element)
  - Train collision prediction & state-delta-only UDP multicast broadcasting
"""

import argparse
import atexit
import copy
import hashlib
import json
import struct
import zlib
try:
    import lz4.frame as lz4_frame
except ImportError:
    lz4_frame = None
try:
    import id_name_db as _id_name_db
except Exception:
    _id_name_db = None

CHUNK_MAGIC_ZLIB = b"ABZ1"
CHUNK_MAGIC_LZ4 = b"ABL1"
CHUNK_MAGIC_DELTA_RAW = b"ABBD"
CHUNK_MAGIC_DELTA_ZLIB = b"ABD1"
CHUNK_MAGIC_DELTA_LZ4 = b"ABD2"
FLUX_BIN_HDR0 = b"ABF0"
FLUX_BIN_HDR1 = b"ABF1"
FLUX_BIN_HDR0_STRUCT = struct.Struct("!H")
FLUX_BIN_HDR1_STRUCT = struct.Struct("!Hf")
DELTA_HDR_STRUCT = struct.Struct("!IdIIfIIIIB")
DELTA_FIXED_KEYS = frozenset((
    "_layout_epoch",
    "timestamp",
    "tx_frames",
    "suppressed_frames",
    "dedup_ttl",
    "packet_cache_count",
    "packet_cache_size",
    "raw_log_count",
    "saved_packets_count",
    "raw_packet_logging",
    "research_mode",
))
CHUNK_HEADER_FMT = "!4sIIHH"
CHUNK_HEADER_SIZE = struct.calcsize(CHUNK_HEADER_FMT)  # 16 bytes
MAX_UDP_CHUNK_SIZE = 1400  # MTU-safe chunk size: prevents IP packet fragmentation across physical LAN/Wi-Fi
import datetime
import math
import os
import re
import select
import socket
import sys
import tempfile
import threading
import time
import weakref
from collections import deque
from functools import lru_cache
try:
    from dataclasses import dataclass, field, asdict, fields
except ImportError:
    raise ImportError("Python 3.6 requires the 'dataclasses' package. Install it via: pip install dataclasses")
from typing import Dict, List, Optional, Tuple, Any, Set

from parse_packets import (
    PacketParser,
    parse_loco_address_match,
    extract_loco_from_bytes,
    sanitize_loco_name,
)

RE_CH_RSSI_BYTES = re.compile(rb"^CH(\d{3})(?::RSSI=([+-]?\d+(?:\.\d+)?))?:")
RE_CH_RSSI_STR = re.compile(r"^CH(\d{3})(?::RSSI=([+-]?\d+(?:\.\d+)?))?:")
RE_LABEL_FONT_TAG = re.compile(r"<fn\s*([+-]\s*\d+)\s*>", re.IGNORECASE)


def parse_label_font_tag(raw_label: Any) -> Tuple[str, int]:
    """
    Parses and strips relative font-size adjustment tags (<fn+N> / <fn-N>) from an element name.
    Example: '<fn+3>Main Yard' -> ('Main Yard', 3), 'CP 42 <fn-2>' -> ('CP 42', -2).
    """
    text = str(raw_label or "")
    if not text or "<fn" not in text.lower():
        return text.strip(), 0
    delta = 0
    for m in RE_LABEL_FONT_TAG.finditer(text):
        try:
            delta += int(m.group(1).replace(" ", ""))
        except (ValueError, TypeError):
            pass
    clean = RE_LABEL_FONT_TAG.sub("", text)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean, delta
FIREWALL_HELP_NOTICE = """
Windows Firewall Requirement:
  To ingest UDP multicast packets from ApexBOSFlux or Grabber on Windows,
  Windows Defender Firewall must allow incoming UDP and TCP traffic, IGMP, and multicast routes.
  Run enable_firewall.bat as Administrator, or paste this command into an Administrator PowerShell prompt:
    New-NetFirewallRule -DisplayName "ApexBOS Inbound UDP Multicast" -Direction Inbound -LocalPort 23003,5007 -Protocol UDP -Action Allow -Profile Domain,Private,Public; New-NetFirewallRule -DisplayName "ApexBOS Inbound TCP Services" -Direction Inbound -LocalPort 1234,5008,18000-18175,20101-20175,23009,23010,56781 -Protocol TCP -Action Allow -Profile Domain,Private,Public; New-NetFirewallRule -DisplayName "ApexBOS Inbound IGMP" -Direction Inbound -Protocol 2 -Action Allow -Profile Domain,Private,Public; route add 224.0.0.0 mask 240.0.0.0 0.0.0.0 metric 1
"""
from version import VERSION, __version__
from emp_panel import EmpPanel
from special_locos import SpecialLocoTracker, resolve_global_special_locos_filepath, resolve_special_locos_filepath
from train_logic import (
    TrainTracker,
    TrainScroller,
    TrainInferenceManager,
    haversine_miles,
    get_signal_gps as resolve_signal_gps,
    get_element_gps_any as resolve_element_gps,
)

def _make_json_serializable(obj: Any) -> Any:
    if isinstance(obj, (bytes, bytearray)):
        return obj.hex().upper()
    if isinstance(obj, dict):
        return {str(k): _make_json_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, deque, set)):
        return [_make_json_serializable(v) for v in obj]
    if isinstance(obj, (int, float, str, bool)) or obj is None:
        return obj
    return str(obj)


DEFAULT_SIGNAL_TABLE: Dict[int, str] = {
    0: "top:mg,mid:mg,bot:mg",
    1: "top:mg,mid:mg,bot:mg",
    2: "top:yl",
    3: "top:rd,mid:rd,bot:gr",
    4: "top:yl,mid:fgr",
    5: "top:yl,mid:rd",
    6: "top:rd,mid:yl",
    7: "top:mg,mid:mg,bot:mg",
    8: "top:mg,mid:mg,bot:mg",
    9: "top:mg,mid:mg,bot:mg",
    10: "top:rd,mid:yl,bot:yl",
    11: "top:rd,mid:fyl",
    12: "top:fyl",
    13: "top:mg,mid:mg,bot:mg",
    14: "top:rdi",
    15: "top:bk,mid:bk,bot:bk",
    16: "top:yl,mid:yl",
    17: "top:rd,mid:yl",
    18: "top:rd,mid:gr",
    19: "top:mg,mid:mg,bot:mg",
    20: "top:yl,mid:gr",
    21: "top:mg,mid:mg,bot:mg",
    22: "top:frd",
    23: "top:mg,mid:mg,bot:mg",
    24: "top:gr",
    25: "top:mg,mid:mg,bot:mg",
    26: "top:rd,mid:fyl",
    27: "top:mg,mid:mg,bot:mg",
    28: "top:yl,mid:frd",
    29: "top:mg,mid:mg,bot:mg",
    30: "top:rd,mid:rd,bot:rd",
    31: "top:mg,mid:mg,bot:mg",
    32: "top:gy,mid:gy,bot:gy",
}

SIGNAL_POS_ALIASES: Dict[str, str] = {
    "top": "top", "t": "top", "0": "top",
    "middle": "middle", "mid": "middle", "m": "middle", "1": "middle",
    "bottom": "bottom", "bot": "bottom", "btm": "bottom", "b": "bottom", "2": "bottom",
}

SIGNAL_COLOR_ALIASES: Dict[str, str] = {
    "gr": "green", "gn": "green", "g": "green", "green": "green",
    "fgr": "flashing_green", "f_gr": "flashing_green", "fgn": "flashing_green", "f_gn": "flashing_green", "fg": "flashing_green", "flashing_green": "flashing_green",
    "yl": "yellow", "yw": "yellow", "y": "yellow", "yellow": "yellow",
    "fyl": "flashing_yellow", "f_yl": "flashing_yellow", "fyw": "flashing_yellow", "f_yw": "flashing_yellow", "fy": "flashing_yellow", "flashing_yellow": "flashing_yellow",
    "rd": "red", "r": "red", "red": "red",
    "frd": "flashing_red", "f_rd": "flashing_red", "fr": "flashing_red", "flashing_red": "flashing_red",
    "rdi": "red_intermediate", "rd_i": "red_intermediate", "red_intermediate": "red_intermediate",
    "mg": "magenta", "m": "magenta", "magenta": "magenta",
    "fmg": "flashing_magenta", "f_mg": "flashing_magenta", "fm": "flashing_magenta", "flashing_magenta": "flashing_magenta",
    "bk": "black", "blk": "black", "k": "black", "black": "black",
    "dk": "dark", "dark": "dark",
    "gy": "gray", "gr_y": "gray", "grey": "gray", "gray": "gray",
    "lu": "lunar", "l": "lunar", "lunar": "lunar",
    "flu": "flashing_lunar", "fl": "flashing_lunar", "flashing_lunar": "flashing_lunar",
}


@lru_cache(maxsize=2048)
def resolve_signal_lamp_aspect(aspect_str: str, position: str, infer_lower: bool = True) -> Optional[str]:
    """Resolves a compact ('top:fgr,bot:rd,mid:f_mg') or legacy ('red_over_green') signal aspect string for a given head position."""
    raw = (aspect_str or "").strip()
    if not raw:
        return None
    norm_pos = SIGNAL_POS_ALIASES.get((position or "top").strip().lower(), "top")

    if ":" in raw:
        pos_map: Dict[str, str] = {}
        for part in raw.split(","):
            part = part.strip()
            if ":" not in part:
                continue
            k_raw, v_raw = part.split(":", 1)
            k_norm = SIGNAL_POS_ALIASES.get(k_raw.strip().lower(), k_raw.strip().lower())
            v_low = v_raw.strip().lower()
            if v_low in SIGNAL_COLOR_ALIASES:
                c_norm = SIGNAL_COLOR_ALIASES[v_low]
            elif v_low.startswith(("f_", "f")) and len(v_low) >= 3:
                sub = v_low[2:] if v_low.startswith("f_") else v_low[1:]
                base_c = SIGNAL_COLOR_ALIASES.get(sub, sub)
                c_norm = f"flashing_{base_c}" if not base_c.startswith("flashing_") else base_c
            else:
                c_norm = v_low
            pos_map[k_norm] = c_norm

        if norm_pos in pos_map:
            return pos_map[norm_pos]
        # If a single-token entry like "top:gr" is evaluated for top, it matched above;
        # if only one head was specified and all heads share it (e.g. "all:mg"), check "all":
        if "all" in pos_map:
            return pos_map["all"]
        # When an upper-head aspect string ("top:gr", "top:rd,mid:yl", "top:rdi", etc.) omits
        # "bottom"/"middle", infer the lower head color instead of returning None so shared-WIU
        # lower heads never remain frozen on an earlier permissive aspect.
        if infer_lower and "top" in pos_map and norm_pos in ("middle", "bottom"):
            top_c = pos_map["top"]
            if top_c in ("black", "dark", "gray", "magenta"):
                return top_c
            return "red"
        return None

    tokens = raw.split("_over_")
    pos_idx = POSITION_INDEX_MAP.get(norm_pos, 0)
    if pos_idx < len(tokens):
        tok = tokens[pos_idx].strip().lower()
        return SIGNAL_COLOR_ALIASES.get(tok, tok)
    return None

POSITION_INDEX_MAP = {"top": 0, "middle": 1, "bottom": 2}

# ATCS/PTC WIU 2-bit switch position indication:
#   01 (1) = NORMAL, 10 (2) = REVERSE, 00 (0) = out of correspondence / in transit, 11 (3) = invalid.
# Maps raw value -> internal alignment (0 = normal, 1 = reverse). Unmapped values keep last alignment.
TURNOUT_VALUE_MAP: Dict[int, int] = {1: 0, 2: 1}
TURNOUT_VALUE_DESC: Dict[int, str] = {0: "OUT OF CORRESPONDENCE", 1: "NORMAL", 2: "REVERSE", 3: "INVALID/FAULT"}
OPPOSITE_DIR = {"E": "W", "W": "E", "N": "S", "S": "N", "NE": "SW", "SW": "NE", "NW": "SE", "SE": "NW"}
COMPATIBLE_DIRS = {
    "E": ("E", "NE", "SE"), "W": ("W", "NW", "SW"),
    "N": ("N", "NE", "NW"), "S": ("S", "SE", "SW"),
    "NE": ("NE", "N", "E"), "NW": ("NW", "N", "W"),
    "SE": ("SE", "S", "E"), "SW": ("SW", "S", "W"),
}

def parse_signal_rules(rule_str: str) -> Tuple[Optional[str], Dict[int, Dict[str, str]]]:
    """
    Parses signal operation overwrite string.
    Supports:
      - RR override: '<RRR>' or 'DEF' / '<DEF>'
      - Individual value overwrite: e.g. 32:"t:flashing_green,m:magenta,b:black", 5:"t:rd,b:gr"
        Supports full color names as well as abbreviations.
    Returns (rr_override, {signal_val: {position: normalized_color}})
    """
    if not rule_str:
        return None, {}

    raw = str(rule_str).strip()
    rr_override = None

    # Check for <RRR> pattern
    m_rr = re.search(r"<([A-Za-z0-9_]+)>", raw)
    if m_rr:
        rr_override = m_rr.group(1).strip()
    elif re.search(r"\bDEF\b|\bDEFAULT\b", raw, re.IGNORECASE):
        rr_override = "DEF"

    value_overrides: Dict[int, Dict[str, str]] = {}
    pattern = r'(\d+)\s*:\s*(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_,:]+))'
    for match in re.finditer(pattern, raw):
        v_num = int(match.group(1))
        content = match.group(2) or match.group(3) or match.group(4) or ""
        head_map: Dict[str, str] = {}
        for part in content.split(","):
            part = part.strip()
            if ":" not in part:
                continue
            k_raw, c_raw = part.split(":", 1)
            k_norm = SIGNAL_POS_ALIASES.get(k_raw.strip().lower(), k_raw.strip().lower())
            c_low = c_raw.strip().lower()
            if c_low in SIGNAL_COLOR_ALIASES:
                c_norm = SIGNAL_COLOR_ALIASES[c_low]
            elif c_low.startswith(("f_", "f")) and len(c_low) >= 2:
                sub = c_low[2:] if c_low.startswith("f_") else c_low[1:]
                base_c = SIGNAL_COLOR_ALIASES.get(sub, sub)
                c_norm = f"flashing_{base_c}" if not base_c.startswith("flashing_") else base_c
            else:
                c_norm = c_low
            head_map[k_norm] = c_norm
        if head_map:
            value_overrides[v_num] = head_map

    return rr_override, value_overrides


def split_ctc_id_specs(spec: Any) -> List[str]:
    r"""
    Splits a layout element's `ctc_id` configuration into individual match specs.
    Supports:
      - Single substring:  'cp.oak'
      - Comma-separated list for multi-railroad elements:  'up.oak, bnsf.oak, amtk.oak'
      - Regular expressions starting with r/R and enclosed in quotes (single or double),
        standalone or mixed in a comma-separated list, including commas inside regex quantifiers:
          r"^(up|bnsf)\.cp\d{1,3}$"
          up.oak, r'bnsf\.cp[0-9]{1,2}'
    """
    raw = str(spec or "").strip()
    if not raw:
        return []
    tokens: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(raw[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            i += 1
            continue

        # Not inside quotes: check for r"..." / r'...' (or R"..." / R'...') at token start
        if ch in ("r", "R") and (i + 1 < n) and raw[i + 1] in ('"', "'"):
            if not "".join(buf).strip():
                in_quote = raw[i + 1]
                buf.append(ch)
                buf.append(in_quote)
                i += 2
                continue

        if ch == ",":
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        tokens.append(tail)
    return tokens


def _extract_ctc_regex_pattern(token: str) -> Optional[str]:
    """If `token` is formatted as r"..." or r'...' (or R"..." / R'...'), returns the inner regex pattern."""
    t = str(token or "").strip()
    if len(t) >= 3 and t[0] in ("r", "R") and t[1] in ('"', "'") and t[-1] == t[1]:
        q = t[1]
        inner = t[2:-1]
        # Unescape escaped quote delimiters only, preserving all regex escapes (\d, \., \s, etc.)
        return inner.replace("\\" + q, q)
    return None


@lru_cache(maxsize=256)
def _compile_ctc_regex(pattern: str) -> Optional[Any]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def ctc_id_matches(element_ctc_spec: Any, packet_ctc_id: Any) -> bool:
    """
    Returns True if `packet_ctc_id` matches `element_ctc_spec`.
    Supports single substring, comma-separated lists of substrings, and quoted regexes
    (`r"pattern"` / `r'pattern'`). Matching is case-insensitive.
    """
    el_raw = str(element_ctc_spec or "").strip()
    pkt_raw = str(packet_ctc_id or "").strip()
    if not el_raw or not pkt_raw:
        return False
    pkt_low = pkt_raw.lower()
    pkt_no0 = pkt_low.lstrip("0")
    specs = split_ctc_id_specs(el_raw)
    for tok in specs:
        pat = _extract_ctc_regex_pattern(tok)
        if pat is not None:
            rx = _compile_ctc_regex(pat)
            if rx is not None and rx.search(pkt_raw) is not None:
                return True
        else:
            tok_low = tok.lower()
            if tok_low and tok_low in pkt_low:
                return True
            if tok_low.isdigit() and pkt_low.isdigit() and tok_low.lstrip("0") == pkt_no0:
                return True
    return False


# Precomputed 128-bit CTC lookup tables (tens=1..16, ones=1..8):
#   bitNum = (tens << 3) - ones
_CTC_N_TO_BIT_128: Dict[int, int] = {
    t * 10 + o: (t << 3) - o for t in range(1, 17) for o in range(1, 9)
}
_CTC_BIT_MASK_RT_128: Dict[int, int] = {
    n: (1 << b) for n, b in _CTC_N_TO_BIT_128.items()
}
_CTC_BIT_MASK_LT_128: Dict[int, int] = {
    n: (1 << (127 - b)) for n, b in _CTC_N_TO_BIT_128.items()
}
_RE_CTC_BIT_ATOM = re.compile(r"([kcz]?)(\d+)")


def normalize_ctc_kc(raw_kc: Any) -> Optional[str]:
    """Normalizes a CTC packet `_kc_` field to 'K' (indication), 'C' (command), or None."""
    if raw_kc is None:
        return None
    s = str(raw_kc).strip().upper()
    return s if s in ("K", "C") else None


def extract_packet_kc(parsed_pkt: Any) -> Optional[str]:
    """Extracts normalized `_kc_` ('K' or 'C') from a parsed CTC packet dict, or None if absent."""
    if not isinstance(parsed_pkt, dict):
        return None
    raw = parsed_pkt.get("_kc_")
    if raw is None:
        raw = parsed_pkt.get("kc")
    return normalize_ctc_kc(raw)


def _ctc_letter_matches_kc(letter: str, pkt_kc: Optional[str]) -> bool:
    """
    Checks whether a CTC rule bit prefix letter matches the incoming packet's `_kc_` type:
      - '' (bare integer, e.g. '11'): matches BOTH 'K' and 'C' packets.
      - 'k': matches 'K' (indication) packets only.
      - 'c': matches 'C' (command) packets only.
      - 'z': matches 'K' (indication) packets only (Out-of-Service indications).
      - When `pkt_kc` is None (packet omits `_kc_`), all prefixes match for backward compatibility.
    """
    if pkt_kc is None or not letter:
        return True
    if letter == "k" or letter == "z":
        return pkt_kc == "K"
    if letter == "c":
        return pkt_kc == "C"
    return False


def ctc_n_to_bit_num(n: int) -> Optional[int]:
    """
    Converts decimal CTC bit label N (e.g. 11..18, 21..28, ..., 161..168) to 0-based bitNum:
        bitNum = (tens << 3) - ones   
    Uses an O(1) lookup table for standard 128-bit labels (11..168) and falls back to
    single-division `divmod` arithmetic for larger bit widths.
    Returns None if tens < 1 or ones digit is outside 1..8.
    """
    if type(n) is int:
        hit = _CTC_N_TO_BIT_128.get(n)
        if hit is not None:
            return hit
        if n <= 168:
            return None
        tens, ones = divmod(n, 10)
        return ((tens << 3) - ones) if (1 <= ones <= 8) else None
    if isinstance(n, bool):
        return None
    try:
        n_int = int(n)
    except (ValueError, TypeError):
        return None
    hit = _CTC_N_TO_BIT_128.get(n_int)
    if hit is not None:
        return hit
    if n_int <= 168:
        return None
    tens, ones = divmod(n_int, 10)
    return ((tens << 3) - ones) if (1 <= ones <= 8) else None


def _ctc_bit_mask(bit_n: int, lsb_left: bool = True, bit_width: int = 128) -> int:
    """Returns precomputed/computed integer bitmask (1 << shift) for CTC bit label N, or 0 if invalid."""
    if bit_width == 128 and type(bit_n) is int:
        return (_CTC_BIT_MASK_LT_128 if lsb_left else _CTC_BIT_MASK_RT_128).get(bit_n, 0)
    bit_num = ctc_n_to_bit_num(bit_n)
    if bit_num is None:
        return 0
    width = max(1, int(bit_width or 128))
    shift = (width - 1 - bit_num) if lsb_left else bit_num
    if shift < 0 or shift >= width:
        return 0
    return 1 << shift


def coerce_ctc_rules_int(raw_val: Any) -> Optional[int]:
    """Coerces a packet's `_ctc_rules_` field into an integer (supports int, bytes, hex/bin/dec strings)."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, int):
        return raw_val
    if isinstance(raw_val, (bytes, bytearray)):
        return int.from_bytes(raw_val, "big", signed=False)
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        sl = s.lower()
        if sl.startswith("0x"):
            return int(s, 16)
        if sl.startswith("0b"):
            return int(s, 2)
        if len(s) >= 8 and set(s) <= {"0", "1"}:
            return int(s, 2)
        return int(s, 10)
    except ValueError:
        try:
            return int(s, 16)
        except ValueError:
            return None


def ctc_bit_is_set(
    ctc_rules_int: int,
    bit_n: int,
    lsb_left: bool = True,
    bit_width: int = 128,
) -> bool:
    """
    Tests bit N (from KN / CN / ZN) in a packet's `_ctc_rules_` integer:
      bitNum = (tens << 3) - ones
      - LSB-LT (lsb_left=True, default): LSB is on the left (transmitted first) -> (val & (1 << (bit_width - 1 - bitNum))) != 0
      - LSB-RT (lsb_left=False):         LSB is on the right (transmitted last) -> (val & (1 << bitNum)) != 0
    """
    mask = _ctc_bit_mask(bit_n, lsb_left=lsb_left, bit_width=bit_width)
    return bool(mask and (int(ctc_rules_int) & mask))


def _split_top_level_commas(expr: str) -> List[str]:
    """Splits a CTC rule string on top-level commas (outside parentheses)."""
    parts: List[str] = []
    depth = 0
    buf: List[str] = []
    for ch in expr:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_lsb_prefix(text: str, default_lsb_left: bool) -> Tuple[str, bool]:
    """Parses optional leading `LSB-LT:` or `LSB-RT:` prefix (case-insensitive)."""
    m = re.match(r"^\s*LSB[-_]?(LT|RT)\s*:\s*(.*)$", text, flags=re.IGNORECASE)
    if m:
        return m.group(2).strip(), (m.group(1).upper() == "LT")
    return text.strip(), default_lsb_left


_CTC_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(\()|"
    r"(\))|"
    r"(!|~|\bNOT\b)|"
    r"(&&|&|\bAND\b(?!/OR\b))|"
    r"(\^|\bXOR\b)|"
    r"(\|\||\||\bAND/OR\b|\bOR\b|/)|"
    r"(,)|"
    r"([A-Za-z0-9_.:=-]+)"
    r")",
    flags=re.IGNORECASE,
)


def _parse_ctc_clause_ast(
    clause: str,
    default_lsb_left: bool,
    bit_width: int,
    pkt_kc: Optional[str] = None,
) -> Optional[Tuple[tuple, bool, bool]]:
    """
    Compiles a single CTC rule clause once into (ast_node, has_bit_atoms, has_matching_kc_bit)
    with pre-resolved bitmasks scoped to `pkt_kc` ('K', 'C', or None).
    """
    clause, lsb_left = _strip_lsb_prefix(clause, default_lsb_left)
    if not clause:
        return None

    tokens: List[Tuple[str, str]] = []
    pos = 0
    n_len = len(clause)
    while pos < n_len:
        m = _CTC_TOKEN_RE.match(clause, pos)
        if not m:
            pos += 1
            continue
        pos = m.end()
        if m.group(1):
            tokens.append(("LPAREN", "("))
        elif m.group(2):
            tokens.append(("RPAREN", ")"))
        elif m.group(3):
            tokens.append(("NOT", "!"))
        elif m.group(4):
            tokens.append(("AND", "AND"))
        elif m.group(5):
            tokens.append(("XOR", "XOR"))
        elif m.group(6):
            tokens.append(("OR", "OR"))
        elif m.group(7):
            tokens.append(("COMMA", ","))
        elif m.group(8):
            tokens.append(("ATOM", m.group(8)))

    if not tokens:
        return None

    idx = [0]
    n_tok = len(tokens)
    has_bit_atoms = [False]
    has_matching_kc = [False]

    def _parse_comma() -> tuple:
        # Commas inside parentheses act as lowest-precedence AND, matching top-level commas:
        # e.g. '(C1 and/or C12, K21 AND/OR K32)' == '(C1 OR C12) AND (K21 OR K32)'.
        node = _parse_or()
        while idx[0] < n_tok and tokens[idx[0]][0] == "COMMA":
            idx[0] += 1
            rhs = _parse_or()
            node = ("AND", node, rhs)
        return node

    def _parse_or() -> tuple:
        node = _parse_xor()
        while idx[0] < n_tok and tokens[idx[0]][0] == "OR":
            idx[0] += 1
            rhs = _parse_xor()
            node = ("OR", node, rhs)
        return node

    def _parse_xor() -> tuple:
        node = _parse_and()
        while idx[0] < n_tok and tokens[idx[0]][0] == "XOR":
            idx[0] += 1
            rhs = _parse_and()
            node = ("XOR", node, rhs)
        return node

    def _parse_and() -> tuple:
        node = _parse_not()
        while idx[0] < n_tok and tokens[idx[0]][0] == "AND":
            idx[0] += 1
            rhs = _parse_not()
            node = ("AND", node, rhs)
        return node

    def _parse_not() -> tuple:
        if idx[0] < n_tok and tokens[idx[0]][0] == "NOT":
            idx[0] += 1
            child = _parse_not()
            # Never invert a non-matching K/C direction into True (e.g. '!K11 OR !C11' on a C packet)
            if child[0] == "KC_MISMATCH":
                return child
            return ("NOT", child)
        return _parse_primary()

    def _parse_primary() -> tuple:
        if idx[0] >= n_tok:
            return ("CONST", False)
        kind, text = tokens[idx[0]]
        if kind == "LPAREN":
            idx[0] += 1
            node = _parse_comma()
            if idx[0] < n_tok and tokens[idx[0]][0] == "RPAREN":
                idx[0] += 1
            return node
        if kind == "ATOM":
            idx[0] += 1
            al = text.strip().lower()
            if not al or al in ("false", "0"):
                return ("CONST", False)
            if al in ("true", "1"):
                return ("CONST", True)
            m_bit = _RE_CTC_BIT_ATOM.fullmatch(al)
            if m_bit:
                letter, digits = m_bit.group(1), m_bit.group(2)
                has_bit_atoms[0] = True
                if _ctc_letter_matches_kc(letter, pkt_kc):
                    has_matching_kc[0] = True
                    mask = _ctc_bit_mask(int(digits), lsb_left=lsb_left, bit_width=bit_width)
                    return ("BIT", mask, al, letter)
                return ("KC_MISMATCH", al)
            return ("TOK", al)
        # Unexpected operator token -> consume to prevent infinite loop
        idx[0] += 1
        return ("CONST", False)

    return _parse_comma(), has_bit_atoms[0], has_matching_kc[0]


def _extract_fast_int_matcher(node: tuple) -> Optional[Tuple[str, int]]:
    """
    Collapses pure positive OR-only or AND-only CTC bit ASTs into a single bitmask operation:
      - ("OR", mask)   -> bool(val & mask)
      - ("AND", mask)  -> (val & mask) == mask
      - ("CONST", 0|1) -> constant bool
    Returns None when general AST evaluation is required (NOT, XOR, mixed ops, symbolic tokens).
    """
    op = node[0]
    if op == "CONST":
        return ("CONST", 1 if node[1] else 0)
    if op == "KC_MISMATCH":
        return ("CONST", 0)
    if op == "BIT":
        return ("OR", node[1])

    def _collect_or_mask(n: tuple) -> Optional[int]:
        nop = n[0]
        if nop == "BIT":
            return n[1]
        if nop == "KC_MISMATCH":
            return 0
        if nop == "CONST":
            return None if n[1] else 0
        if nop == "OR":
            lm = _collect_or_mask(n[1])
            if lm is None:
                return None
            rm = _collect_or_mask(n[2])
            if rm is None:
                return None
            return lm | rm
        return None

    or_mask = _collect_or_mask(node)
    if or_mask is not None:
        return ("OR", or_mask)

    def _collect_and_mask(n: tuple) -> Optional[int]:
        nop = n[0]
        if nop == "BIT":
            return -1 if n[1] == 0 else n[1]
        if nop == "KC_MISMATCH":
            return -1
        if nop == "CONST":
            return 0 if n[1] else -1
        if nop == "AND":
            lm = _collect_and_mask(n[1])
            if lm is None:
                return None
            rm = _collect_and_mask(n[2])
            if rm is None:
                return None
            if lm == -1 or rm == -1:
                return -1
            return lm | rm
        return None

    and_mask = _collect_and_mask(node)
    if and_mask is not None:
        if and_mask == -1:
            return ("CONST", 0)
        if and_mask == 0:
            return ("CONST", 1)
        return ("AND", and_mask)

    return None


def _eval_ctc_ast(node: tuple, ctc_rules_int: Optional[int], active_tokens: set) -> bool:
    """Fast evaluator for a compiled CTC rule AST."""
    op = node[0]
    if op == "BIT":
        if ctc_rules_int is not None:
            m = node[1]
            return bool(m and (ctc_rules_int & m))
        al = node[2]
        if al in active_tokens:
            return True
        # Bare integer bit (letter == "") also matches 'k<N>' or 'c<N>' in symbolic token mode
        if len(node) > 3 and node[3] == "":
            return (f"k{al}" in active_tokens) or (f"c{al}" in active_tokens)
        return False
    if op == "KC_MISMATCH":
        return False
    if op == "OR":
        return _eval_ctc_ast(node[1], ctc_rules_int, active_tokens) or _eval_ctc_ast(node[2], ctc_rules_int, active_tokens)
    if op == "AND":
        return _eval_ctc_ast(node[1], ctc_rules_int, active_tokens) and _eval_ctc_ast(node[2], ctc_rules_int, active_tokens)
    if op == "NOT":
        return not _eval_ctc_ast(node[1], ctc_rules_int, active_tokens)
    if op == "XOR":
        return _eval_ctc_ast(node[1], ctc_rules_int, active_tokens) ^ _eval_ctc_ast(node[2], ctc_rules_int, active_tokens)
    if op == "TOK":
        return node[1] in active_tokens
    if op == "CONST":
        return bool(node[1])
    return False


def _collect_ctc_required_tokens(node: tuple) -> Optional[Set[str]]:
    """
    Returns a set of lowercase tokens such that when `ctc_rules_int is None`,
    `node` CANNOT evaluate True if `active_tokens` contains none of them.
    Returns None when the AST can evaluate True without any trigger token
    (e.g. negation `NOT` or `CONST(True)`).
    """
    op = node[0]
    if op == "CONST":
        return None if node[1] else set()
    if op == "KC_MISMATCH":
        return set()
    if op == "BIT":
        al = node[2]
        if len(node) > 3 and node[3] == "":
            return {al, f"k{al}", f"c{al}"}
        return {al}
    if op == "TOK":
        return {node[1]}
    if op == "NOT":
        return None
    if op == "AND":
        left = _collect_ctc_required_tokens(node[1])
        right = _collect_ctc_required_tokens(node[2])
        if left is not None and not left:
            return set()
        if right is not None and not right:
            return set()
        if left is not None and right is not None:
            return left if len(left) <= len(right) else right
        return left if left is not None else right
    if op in ("OR", "XOR"):
        left = _collect_ctc_required_tokens(node[1])
        if left is None:
            return None
        right = _collect_ctc_required_tokens(node[2])
        if right is None:
            return None
        return left | right
    return None


def _eval_compiled_ctc_program(
    compiled: Optional[Tuple[tuple, Optional[Tuple[str, int]]]],
    active_tokens: Optional[set],
    ctc_rules_int: Optional[int],
) -> bool:
    """Runs a compiled (ast, fast_int_matcher) program against integer or symbolic CTC state."""
    if compiled is None:
        return False
    ast_node, fast = compiled
    if ctc_rules_int is not None:
        val = int(ctc_rules_int)
        if fast is not None:
            mode, mask = fast
            if mode == "OR":
                return bool(val & mask)
            if mode == "AND":
                return (val & mask) == mask
            return bool(mask)
        toks = active_tokens if isinstance(active_tokens, set) else set()
        return _eval_ctc_ast(ast_node, val, toks)
    toks = active_tokens if isinstance(active_tokens, set) else set()
    return _eval_ctc_ast(ast_node, None, toks)


@lru_cache(maxsize=8192)
def _compile_ctc_clause_cached(
    clause: str,
    lsb_left: bool,
    bit_width: int,
    pkt_kc: Optional[str] = None,
) -> Optional[Tuple[tuple, Optional[Tuple[str, int]]]]:
    parsed = _parse_ctc_clause_ast(clause, lsb_left, bit_width, pkt_kc=pkt_kc)
    if parsed is None:
        return None
    ast_node, has_bits, has_matching_kc = parsed
    if pkt_kc is not None and has_bits and not has_matching_kc:
        return None
    return (ast_node, _extract_fast_int_matcher(ast_node))


def _eval_ctc_clause(
    clause: str,
    active_tokens: set,
    ctc_rules_int: Optional[int],
    lsb_left: bool,
    bit_width: int,
    pkt_kc: Optional[str] = None,
) -> bool:
    """Evaluates a single CTC rule clause using the compiled/cached AST & bitmask fast path."""
    width = max(1, int(bit_width or 128))
    kc = normalize_ctc_kc(pkt_kc)
    compiled = _compile_ctc_clause_cached(str(clause or ""), bool(lsb_left), width, kc)
    return _eval_compiled_ctc_program(compiled, active_tokens, ctc_rules_int)


RE_CTC_Z_TOKEN = re.compile(r"\bz\d+\b", re.IGNORECASE)


@lru_cache(maxsize=1024)
def split_ctc_rules_and_oos(rules_str: str) -> Tuple[str, str]:
    """
    Splits a CTC rules string into (primary_logic_rule, oos_z_rule) separated by ';'.
    Z bits (Out-of-Service) are NOT part of primary occupancy/switch/signal logic;
    they are appended after ';' and can be OR'd between themselves (e.g. 'K11; Z21 OR Z22').
    Preserves any leading 'LSB-LT:' / 'LSB-RT:' prefix on both parts.
    """
    if not rules_str:
        return "", ""
    raw = str(rules_str).strip()
    if not raw:
        return "", ""
    body, lsb_left = _strip_lsb_prefix(raw, default_lsb_left=True)
    has_explicit_prefix = bool(re.match(r"^(?:LSB[-_]?(?:LT|RT))\s*:\s*", raw, re.IGNORECASE))
    prefix = ("LSB-LT:" if lsb_left else "LSB-RT:") if has_explicit_prefix else ""

    parts = [p.strip() for p in body.split(";") if p.strip()]
    primary_parts: List[str] = []
    oos_parts: List[str] = []
    for p in parts:
        if RE_CTC_Z_TOKEN.search(p):
            oos_parts.append(p)
        else:
            primary_parts.append(p)

    def _attach_prefix(expr: str) -> str:
        if not expr:
            return ""
        if prefix and not re.match(r"^(?:LSB-(?:LT|RT))\s*:", expr, re.IGNORECASE):
            return f"{prefix}{expr}"
        return expr

    primary_expr = _attach_prefix(", ".join(primary_parts)) if primary_parts else ""
    oos_expr = _attach_prefix(" OR ".join(oos_parts)) if oos_parts else ""
    return primary_expr, oos_expr


def _compile_ctc_expr_group(
    expr_str: str,
    join_op: str,
    bit_width: int,
    pkt_kc: Optional[str] = None,
) -> Optional[Tuple[tuple, Optional[Tuple[str, int]]]]:
    if not expr_str:
        return None
    body, lsb_left = _strip_lsb_prefix(expr_str, default_lsb_left=True)
    if not body:
        return None
    clauses = _split_top_level_commas(body)
    if not clauses:
        return None
    combined: Optional[tuple] = None
    any_bits = False
    any_matching_kc = False
    for clause in clauses:
        parsed = _parse_ctc_clause_ast(clause, lsb_left, bit_width, pkt_kc=pkt_kc)
        if parsed is None:
            ast_node = ("CONST", False)
        else:
            ast_node, c_has_bits, c_has_kc = parsed
            any_bits = any_bits or c_has_bits
            any_matching_kc = any_matching_kc or c_has_kc
        combined = ast_node if combined is None else (join_op, combined, ast_node)
    if combined is None:
        return None
    if pkt_kc is not None and any_bits and not any_matching_kc:
        return None
    return (combined, _extract_fast_int_matcher(combined))


@lru_cache(maxsize=8192)
def _compile_ctc_rule_bundle(
    rules_str: str,
    bit_width: int,
    pkt_kc: Optional[str] = None,
) -> Tuple[
    Optional[Tuple[tuple, Optional[Tuple[str, int]]]],
    Optional[Tuple[tuple, Optional[Tuple[str, int]]]],
]:
    """
    Compiles and caches both primary and OOS Z rule evaluators for a (rules_str, bit_width, pkt_kc) tuple.
    Either slot is None when absent or when its bit letters do not apply to `pkt_kc`.
    """
    primary_str, oos_str = split_ctc_rules_and_oos(rules_str)
    primary_prog = _compile_ctc_expr_group(primary_str, "AND", bit_width, pkt_kc=pkt_kc) if primary_str else None
    oos_prog = _compile_ctc_expr_group(oos_str, "OR", bit_width, pkt_kc=pkt_kc) if oos_str else None
    return primary_prog, oos_prog


def _eval_ctc_ast_combined(
    node: tuple,
    k_int: Optional[int],
    c_int: Optional[int],
    active_tokens: set,
) -> Optional[bool]:
    """
    Evaluates a full-scope CTC AST against latest K (indication) and C (command) bitfields:
      - 'k' / 'z' bits read from `k_int` (None if no K packet received yet).
      - 'c' bits read from `c_int` (None if no C packet received yet).
      - '' (bare letterless integer, e.g. '11') reads from `(k_int | c_int)` so it acts
        whenever bit N is 1 in EITHER K or C!
    """
    op = node[0]
    if op == "BIT":
        m = node[1]
        al = node[2]
        letter = node[3] if len(node) > 3 else ""
        if letter == "":
            if k_int is not None or c_int is not None:
                eff = (int(k_int) if k_int is not None else 0) | (int(c_int) if c_int is not None else 0)
                return bool(m and (eff & m))
            return (al in active_tokens) or (f"k{al}" in active_tokens) or (f"c{al}" in active_tokens)
        if letter in ("k", "z"):
            if k_int is not None:
                return bool(m and (int(k_int) & m))
            return None
        if letter == "c":
            if c_int is not None:
                return bool(m and (int(c_int) & m))
            return None
        return False
    if op == "KC_MISMATCH":
        return None
    if op == "NOT":
        child = _eval_ctc_ast_combined(node[1], k_int, c_int, active_tokens)
        return None if child is None else (not child)
    if op == "OR":
        lv = _eval_ctc_ast_combined(node[1], k_int, c_int, active_tokens)
        if lv is True:
            return True
        rv = _eval_ctc_ast_combined(node[2], k_int, c_int, active_tokens)
        if rv is True:
            return True
        if lv is None and rv is None:
            return None
        return False
    if op == "AND":
        lv = _eval_ctc_ast_combined(node[1], k_int, c_int, active_tokens)
        if lv is False:
            return False
        rv = _eval_ctc_ast_combined(node[2], k_int, c_int, active_tokens)
        if rv is False:
            return False
        if lv is True and rv is True:
            return True
        return False
    if op == "XOR":
        lv = _eval_ctc_ast_combined(node[1], k_int, c_int, active_tokens)
        rv = _eval_ctc_ast_combined(node[2], k_int, c_int, active_tokens)
        return bool(lv) ^ bool(rv)
    if op == "TOK":
        return node[1] in active_tokens
    if op == "CONST":
        return bool(node[1])
    return False


def evaluate_ctc_rules_optional(
    rules_str: str,
    active_tokens: Optional[set] = None,
    ctc_rules_int: Optional[int] = None,
    bit_width: int = 128,
    pkt_kc: Optional[str] = None,
    ctc_k_int: Optional[int] = None,
    ctc_c_int: Optional[int] = None,
) -> Optional[bool]:
    """
    Evaluates the primary (non-Z) CTC rule string scoped to `pkt_kc` ('K', 'C', or None).
    Returns None if no primary rule is defined OR if the rule's bit letters do not apply to `pkt_kc`
    (e.g., a 'K11' indication rule receiving a '_kc_ == C' command packet), so callers preserve existing state.
    When `ctc_k_int` / `ctc_c_int` are supplied, bare letterless bits (e.g. '11') evaluate True if bit N is
    1 in EITHER the latest K or latest C packet (`(k_int | c_int)`), and mixed K/C rules evaluate each
    direction against its respective latest bitfield.
    """
    if not rules_str:
        return None
    width = max(1, int(bit_width or 128))
    kc = normalize_ctc_kc(pkt_kc)
    primary_prog, _ = _compile_ctc_rule_bundle(str(rules_str), width, kc)
    if primary_prog is None:
        return None
    if ctc_k_int is not None or ctc_c_int is not None:
        full_prog, _ = _compile_ctc_rule_bundle(str(rules_str), width, None)
        if full_prog is None:
            return None
        toks = active_tokens if isinstance(active_tokens, set) else set()
        res = _eval_ctc_ast_combined(full_prog[0], ctc_k_int, ctc_c_int, toks)
        return None if res is None else bool(res)
    return _eval_compiled_ctc_program(primary_prog, active_tokens, ctc_rules_int)


def evaluate_ctc_rules(
    rules_str: str,
    active_tokens: Optional[set] = None,
    ctc_rules_int: Optional[int] = None,
    bit_width: int = 128,
    pkt_kc: Optional[str] = None,
    ctc_k_int: Optional[int] = None,
    ctc_c_int: Optional[int] = None,
) -> bool:
    """
    Evaluates the primary (non-Z) CTC rule string against either:
      1. A packet's 128-bit integer `_ctc_rules_` (when `ctc_rules_int` is provided):
         - KN matches only `_kc_ == 'K'` (indications); CN matches only `_kc_ == 'C'` (commands);
           bare integer N (e.g. `11`) matches BOTH 'K' and 'C' packets (1 in either K or C).
         - bitNum = (tens << 3) - ones
         - Default or `LSB-LT:` puts LSB on the left (transmitted first);
           optional prefix `LSB-RT:` puts LSB on the right (transmitted last).
         - Any `; Z...` out-of-service clauses are excluded from primary logic.
      2. Legacy symbolic `active_tokens` set (when `ctc_rules_int` is None).
    """
    res = evaluate_ctc_rules_optional(
        rules_str,
        active_tokens=active_tokens,
        ctc_rules_int=ctc_rules_int,
        bit_width=bit_width,
        pkt_kc=pkt_kc,
        ctc_k_int=ctc_k_int,
        ctc_c_int=ctc_c_int,
    )
    return bool(res)


def evaluate_ctc_oos_rules(
    rules_str: str,
    active_tokens: Optional[set] = None,
    ctc_rules_int: Optional[int] = None,
    bit_width: int = 128,
    pkt_kc: Optional[str] = None,
) -> Optional[bool]:
    """
    Evaluates the Out-of-Service (`; Z...`) portion of a CTC rules string.
    Z bits only match when `_kc_` is 'K' (indications) or omitted (`pkt_kc is None`).
    Returns None if no Z bits are defined or `pkt_kc` is 'C', True if any OOS Z bit matches,
    or False if Z bits apply and none match.
    """
    if not rules_str:
        return None
    width = max(1, int(bit_width or 128))
    kc = normalize_ctc_kc(pkt_kc)
    _, oos_prog = _compile_ctc_rule_bundle(str(rules_str), width, kc)
    if oos_prog is None:
        return None
    return _eval_compiled_ctc_program(oos_prog, active_tokens, ctc_rules_int)


def parse_ctc_rule_bit_specs(rules_str: str) -> Dict[str, Any]:
    """
    Parses a CTC rules string into structured per-bit metadata for visual inspection:
      - lsb_left: bool
      - primary_str: str
      - oos_str: str
      - bits: {bit_n (int): [{"letter": "K"|"C"|""|"Z", "negated": bool, "clause": "primary"|"oos", "token": str}]}
      - ordered_bits: sorted list of unique CTC bit numbers configured
    """
    raw = str(rules_str or "").strip()
    _, lsb_left = _strip_lsb_prefix(raw, default_lsb_left=True)
    primary_str, oos_str = split_ctc_rules_and_oos(raw)
    bits_map: Dict[int, List[Dict[str, Any]]] = {}

    def _scan_expr(expr: str, clause_kind: str):
        if not expr:
            return
        body, _ = _strip_lsb_prefix(expr, default_lsb_left=lsb_left)
        pos = 0
        n_len = len(body)
        pending_not = False
        while pos < n_len:
            m = _CTC_TOKEN_RE.match(body, pos)
            if not m:
                pos += 1
                continue
            pos = m.end()
            if m.group(3):  # NOT
                pending_not = not pending_not
            elif m.group(8):  # ATOM
                atom = m.group(8).strip()
                al = atom.lower()
                mb = _RE_CTC_BIT_ATOM.fullmatch(al)
                if mb:
                    letter = mb.group(1).upper()
                    n_val = int(mb.group(2))
                    if ctc_n_to_bit_num(n_val) is not None:
                        entry = {
                            "letter": letter,  # "K", "C", "Z", or ""
                            "negated": pending_not,
                            "clause": clause_kind,
                            "token": f"{'!' if pending_not else ''}{letter}{n_val}",
                        }
                        lst = bits_map.setdefault(n_val, [])
                        if not any(
                            x["letter"] == entry["letter"]
                            and x["negated"] == entry["negated"]
                            and x["clause"] == entry["clause"]
                            for x in lst
                        ):
                            lst.append(entry)
                pending_not = False
            elif not m.group(1):  # reset NOT unless opening paren right after NOT
                pending_not = False

    _scan_expr(primary_str, "primary")
    _scan_expr(oos_str, "oos")
    return {
        "lsb_left": lsb_left,
        "primary_str": primary_str,
        "oos_str": oos_str,
        "bits": bits_map,
        "ordered_bits": sorted(bits_map.keys()),
    }


def extract_ctc_packet_bit_map(
    bits_hex: str,
    bit_width: int = 128,
    lsb_left: bool = True,
) -> Dict[int, int]:
    """
    Decodes a hex-encoded CTC bitfield into `{bit_n: 0|1}` for every valid CTC bit number
    (11..18, 21..28, ..., up to `bit_width // 8` byte groups).
    """
    width = max(8, int(bit_width or 128))
    groups = max(1, min(16, width // 8))
    try:
        val = int(str(bits_hex or "0").strip(), 16) if str(bits_hex or "").strip() else 0
    except ValueError:
        val = 0
    out: Dict[int, int] = {}
    for tens in range(1, groups + 1):
        base = tens * 10
        row_shift = tens << 3
        for ones in range(1, 9):
            bit_num = row_shift - ones
            if bit_num < width:
                shift = (width - 1 - bit_num) if lsb_left else bit_num
                out[base + ones] = (val >> shift) & 1
    return out


def get_layout_discovery_filename(layout_name_or_path: Optional[str]) -> str:
    """
    Returns the layout-tied WIU discovery filename `<layout_stem>_wiu_discovery.json`
    (e.g. 'layouts/yuma_sub.json' -> 'yuma_sub_wiu_discovery.json'), or 'wiu_discovery.json'
    if no layout name is set.
    """
    raw = str(layout_name_or_path or "").strip()
    if not raw:
        return "wiu_discovery.json"
    base = os.path.basename(raw)
    stem, _ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._\-]+", "_", stem).strip("._-")
    if not stem:
        return "wiu_discovery.json"
    return f"{stem}_wiu_discovery.json"


@lru_cache(maxsize=512)
def _is_valid_wiu_signal_aspect(aspect_str: Optional[str]) -> bool:
    """Returns True if a signal-table aspect string defines a real (non-magenta/non-undefined) aspect."""
    if not aspect_str:
        return False
    s = str(aspect_str).strip().lower()
    if not s:
        return False
    # Undefined/unmapped slots in DEFAULT_SIGNAL_TABLE are 'top:mg,mid:mg,bot:mg'
    for p in s.split(","):
        p = p.strip()
        if not p:
            continue
        c = p.split(":", 1)[1].strip() if ":" in p else p
        c = SIGNAL_COLOR_ALIASES.get(c, c)
        if c not in ("magenta", "flashing_magenta", "gray", ""):
            return True
    return False


def _signal_aspect_tier(val: int, aspect_str: str) -> int:
    """
    Classifies a valid 5-bit signal value into realism tiers for time-weighted DP scoring:
      3 = Primary resting/common aspect (Stop 30/14, Dark 15, Clear 24)
      2 = Standard running aspect (Approach 2, Flashing Red 22, Flashing Yellow 12, Diverging Clear 3/18/20)
      1 = Valid secondary/rare aspect
    """
    if val in (30, 14, 15, 24):
        return 3
    if val in (2, 3, 12, 18, 20, 22):
        return 2
    s = str(aspect_str or "").lower()
    if any(tok in s for tok in ("rd", "gr", "yl", "bk", "dk")):
        return 1
    return 0


_OBS_SIG_TOKEN_MAP: Dict[str, str] = {
    "gr": "gr", "g": "gr", "green": "gr",
    "fgr": "fgr", "fg": "fgr", "flashing_green": "fgr", "flash_green": "fgr",
    "yl": "yl", "y": "yl", "yellow": "yl",
    "fyl": "fyl", "fy": "fyl", "flashing_yellow": "fyl", "flash_yellow": "fyl",
    "rd": "rd", "r": "rd", "red": "rd", "rdi": "rd",
    "frd": "frd", "fr": "frd", "flashing_red": "frd", "flash_red": "frd",
    "bk": "bk", "dk": "bk", "dark": "bk", "black": "bk", "off": "bk", "none": "bk",
    "ln": "ln", "lunar": "ln", "fln": "fln", "flashing_lunar": "fln",
}

_OBS_SIG_SHORT_LABEL: Dict[str, str] = {
    "gr": "GR", "fgr": "fGR",
    "yl": "YL", "fyl": "fYL",
    "rd": "RD", "frd": "fRD",
    "bk": "BK", "ln": "LN", "fln": "fLN",
}

_OBS_SIG_BASE_COLOR: Dict[str, str] = {
    "gr": "gr", "fgr": "gr",
    "yl": "yl", "fyl": "yl",
    "rd": "rd", "frd": "rd",
    "bk": "bk",
    "ln": "ln", "fln": "ln",
}


@lru_cache(maxsize=256)
def _normalize_signal_head_token_str(s: str) -> str:
    s_clean = s.strip().lower().replace("-", "_").replace(" ", "_")
    if not s_clean:
        return ""
    return _OBS_SIG_TOKEN_MAP.get(s_clean, "")


def normalize_signal_head_token(tok: Any) -> str:
    """Normalizes a single head color/lamp token to canonical short code (gr/fgr/yl/fyl/rd/frd/bk/ln)."""
    if tok is None:
        return ""
    return _normalize_signal_head_token_str(tok if isinstance(tok, str) else str(tok))


@lru_cache(maxsize=512)
def _parse_signal_aspect_heads_cached(raw: str) -> Tuple[Tuple[str, str], ...]:
    out: List[Tuple[str, str]] = []
    if ":" in raw:
        seen_k = {}
        for part in raw.split(","):
            part = part.strip()
            if not part or ":" not in part:
                continue
            k, v = part.split(":", 1)
            kl = k.strip().lower()
            if kl in ("top", "mid", "bot"):
                nv = _normalize_signal_head_token_str(v)
                if nv:
                    seen_k[kl] = nv
        return tuple(seen_k.items())
    sep = "/" if "/" in raw else ("," if "," in raw else None)
    toks = [t.strip() for t in (raw.split(sep) if sep else [raw]) if t.strip()]
    for pos, tok in zip(("top", "mid", "bot"), toks):
        nv = _normalize_signal_head_token_str(tok)
        if nv:
            out.append((pos, nv))
    return tuple(out)


def parse_signal_aspect_heads(aspect_str: Optional[str]) -> Dict[str, str]:
    """
    Parses a signal aspect string such as 'top:yl,mid:gr', 'top:rd,mid:rd,bot:rd',
    or slash notation 'GR/RD' into {'top': ..., 'mid': ..., 'bot': ...} with canonical tokens.
    """
    if not aspect_str:
        return {}
    raw = aspect_str.strip() if isinstance(aspect_str, str) else str(aspect_str).strip()
    if not raw:
        return {}
    return dict(_parse_signal_aspect_heads_cached(raw))


def format_signal_heads_short(heads: Dict[str, str], num_heads: int = 1) -> str:
    """Formats observed signal heads into a compact display label like 'GR', 'GR/RD', or 'YL/fGR/RD'."""
    n = max(1, min(3, int(num_heads or 1)))
    keys = ("top", "mid", "bot")[:n]
    parts = []
    for k in keys:
        tok = normalize_signal_head_token((heads or {}).get(k))
        parts.append(_OBS_SIG_SHORT_LABEL.get(tok, tok.upper() if tok else "?"))
    return "/".join(parts)


@lru_cache(maxsize=4096)
def _score_observed_heads_cached(
    obs_top: str,
    obs_mid: str,
    obs_bot: str,
    n: int,
    table_aspect: str,
) -> float:
    if not _is_valid_wiu_signal_aspect(table_aspect):
        return 0.0
    tbl = _parse_signal_aspect_heads_cached(table_aspect.strip())
    if not tbl:
        return 0.0
    tbl_d = dict(tbl)
    if "top" not in tbl_d:
        return 0.0

    is_rdi = ("rdi" in table_aspect.lower())

    def _head_compat(o_tok: str, t_tok: str, allow_dark_red: bool = False) -> float:
        if not o_tok or not t_tok:
            return 0.0
        if o_tok == t_tok:
            if o_tok == "rd" and is_rdi and not allow_dark_red:
                return 0.95
            return 1.0
        if _OBS_SIG_BASE_COLOR.get(o_tok) == _OBS_SIG_BASE_COLOR.get(t_tok):
            return 0.35
        if allow_dark_red and ((o_tok == "bk" and t_tok == "rd") or (o_tok == "rd" and t_tok == "bk")):
            return 0.45
        return 0.0

    top_s = _head_compat(obs_top, tbl_d["top"], allow_dark_red=False)
    if top_s <= 0.0:
        return 0.0

    if n == 1:
        if "mid" in tbl_d and tbl_d["mid"] not in ("rd", "bk"):
            return 0.0
        if "bot" in tbl_d and tbl_d["bot"] not in ("rd", "bk"):
            return 0.0
        if "mid" not in tbl_d and "bot" not in tbl_d:
            return round(top_s, 4)
        return round(top_s * (1.0 if obs_top in ("rd", "bk") else 0.92), 4)

    if n == 2:
        if not obs_mid:
            return 0.0
        if "bot" in tbl_d and tbl_d["bot"] not in ("rd", "bk"):
            return 0.0
        if "mid" in tbl_d:
            mid_s = _head_compat(obs_mid, tbl_d["mid"], allow_dark_red=True)
            if mid_s <= 0.0:
                return 0.0
            return round(0.55 * top_s + 0.45 * mid_s, 4)
        if obs_mid in ("rd", "bk"):
            return round(top_s * 0.88, 4)
        return 0.0

    if not obs_mid or not obs_bot:
        return 0.0
    if "mid" in tbl_d:
        mid_s = _head_compat(obs_mid, tbl_d["mid"], allow_dark_red=True)
    else:
        mid_s = 0.88 if obs_mid in ("rd", "bk") else 0.0
    if "bot" in tbl_d:
        bot_s = _head_compat(obs_bot, tbl_d["bot"], allow_dark_red=True)
    else:
        bot_s = 0.88 if obs_bot in ("rd", "bk") else 0.0
    if mid_s <= 0.0 or bot_s <= 0.0:
        return 0.0
    return round(0.40 * top_s + 0.35 * mid_s + 0.25 * bot_s, 4)


def score_observed_heads_against_table_aspect(
    obs_heads: Dict[str, str],
    num_heads: int,
    table_aspect: Optional[str],
) -> float:
    """
    Scores how well a user-observed 1-, 2-, or 3-head signal aspect matches a railroad
    5-bit signal-table aspect string (from signals_NNN.json / signals_default.json).
    Returns a compatibility score in [0.0, 1.0], where 0.0 means incompatible.
    """
    if not table_aspect:
        return 0.0
    n = max(1, min(3, int(num_heads or 1)))
    oh = obs_heads or {}
    obs_top = normalize_signal_head_token(oh.get("top"))
    if not obs_top:
        return 0.0
    obs_mid = normalize_signal_head_token(oh.get("mid")) if n >= 2 else ""
    obs_bot = normalize_signal_head_token(oh.get("bot")) if n >= 3 else ""
    return _score_observed_heads_cached(
        obs_top, obs_mid, obs_bot, n,
        table_aspect if isinstance(table_aspect, str) else str(table_aspect),
    )


@lru_cache(maxsize=64)
def _normalize_signal_head_position_str(s: str) -> str:
    raw = s.strip().lower()
    if raw in ("middle", "mid", "m", "2"):
        return "middle"
    if raw in ("bottom", "bot", "b", "3"):
        return "bottom"
    return "top"


def normalize_signal_head_position(pos: Any) -> str:
    """Normalizes a Signal element's `position` attribute to canonical 'top', 'middle', or 'bottom'."""
    if not pos:
        return "top"
    return _normalize_signal_head_position_str(pos if isinstance(pos, str) else str(pos))


@lru_cache(maxsize=4096)
def _score_observed_single_head_cached(
    obs_color: str,
    position: str,
    table_aspect: str,
) -> float:
    if not _is_valid_wiu_signal_aspect(table_aspect):
        return 0.0
    o_tok = _normalize_signal_head_token_str(obs_color)
    if not o_tok:
        return 0.0
    pos_norm = _normalize_signal_head_position_str(position)
    resolved = resolve_signal_lamp_aspect(table_aspect, pos_norm)
    is_rdi = ("rdi" in table_aspect.lower())

    if resolved is not None:
        t_tok = _normalize_signal_head_token_str(resolved)
        if not t_tok:
            return 0.0
        if o_tok == t_tok:
            if o_tok == "rd" and is_rdi and pos_norm == "top":
                return 0.95
            return 1.0
        if _OBS_SIG_BASE_COLOR.get(o_tok) == _OBS_SIG_BASE_COLOR.get(t_tok):
            return 0.35
        if pos_norm in ("middle", "bottom") and ((o_tok == "bk" and t_tok == "rd") or (o_tok == "rd" and t_tok == "bk")):
            return 0.45
        return 0.0

    # Shorthand table entries (e.g. 24: 'top:gr', 2: 'top:yl', 14: 'top:rdi') omit lower heads:
    # lower heads rest at Red or Dark on Clear/Approach, never permissive Green/Yellow.
    if pos_norm in ("middle", "bottom") and o_tok in ("rd", "bk"):
        return 0.85
    return 0.0


def score_observed_single_head_against_table_aspect(
    obs_color: str,
    position: str,
    table_aspect: Optional[str],
) -> float:
    """
    Scores a single observed signal head (at its configured Signal `position`: 'top', 'middle',
    or 'bottom') against a railroad 5-bit signal-table aspect string without needing to know
    how many heads exist on the mast.
    """
    if not table_aspect or not obs_color:
        return 0.0
    return _score_observed_single_head_cached(
        obs_color if isinstance(obs_color, str) else str(obs_color),
        position if isinstance(position, str) else str(position or "top"),
        table_aspect if isinstance(table_aspect, str) else str(table_aspect),
    )


def analyze_wiu_bit_fields(
    transitions: List[dict],
    signal_table: Optional[Dict[int, str]] = None,
    locked_fields: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """
    Upgraded whole-word WIU bit-field classifier using:
      1. Co-flip boundary matrix (penalizes windows straddling independently flipping devices).
      2. Beacon-duration time-weighted aspect priors & transition realism (using railroad signals_NNN.json).
      3. Strict 2-bit switch temporal trajectory scoring (01 -> short 00 -> 10 / reverse; rejects 00<->01 single-bitters).
      4. Causal Signal-drop-to-Stop <-> 1-bit Occupancy-rise pairing.
      5. Optimal 1D Dynamic Programming whole-word segmentation (honoring any user `locked_fields`).
    """
    sig_tbl = signal_table if isinstance(signal_table, dict) and signal_table else DEFAULT_SIGNAL_TABLE
    valid_trans = [
        t for t in (transitions or [])
        if isinstance(t, dict) and str(t.get("bits_bin") or "")
    ]
    if not valid_trans:
        return {
            "base_bits": 0,
            "ever_changed": [],
            "signal_candidates": [],
            "switch_candidates": [],
            "occ_candidates": [],
            "suggested_signals": [],
            "suggested_switches": [],
            "suggested_occs": [],
        }

    base_bits = max(int(t.get("base_bits") or len(str(t.get("bits_bin") or ""))) for t in valid_trans)
    base_bits = max(1, min(128, base_bits))
    norm_bins = [str(t.get("bits_bin") or "").zfill(base_bits)[-base_bits:] for t in valid_trans]
    weights = [max(1, int(t.get("count") or 1)) for t in valid_trans]
    total_w = float(sum(weights))

    # Auto-exclude 32-bit trailing HMAC/CRC authentication tag if present in unstripped transitions:
    # Real ITC 0x33/0x34 packets end in a 4-byte (32-bit) HMAC/CRC where ~16 of the last 32 bits
    # flip pseudo-randomly on every sequence increment even when all status bits are static.
    if base_bits >= 40 and len(norm_bins) >= 3:
        tail_start = base_bits - 32
        tail_changed = sum(
            1 for i in range(tail_start, base_bits)
            if len({b[i] for b in norm_bins}) >= 2
        )
        if tail_changed >= 20:
            step_tail_flips = [
                sum(1 for i in range(tail_start, base_bits) if norm_bins[t_i - 1][i] != norm_bins[t_i][i])
                for t_i in range(1, len(norm_bins))
            ]
            if (sum(step_tail_flips) / float(max(1, len(step_tail_flips)))) >= 7.5:
                base_bits = tail_start
                norm_bins = [b[:base_bits] for b in norm_bins]

    # Bits that took both '0' and '1' across observed states
    ever_changed = [
        i for i in range(base_bits)
        if len({b[i] for b in norm_bins}) >= 2
    ]
    ever_changed_set = set(ever_changed)

    # Co-flip matrix: bit_flips[i] and co_flip[i][j] across consecutive state transitions
    bit_flips = [0] * base_bits
    co_flip: List[List[int]] = [[0] * base_bits for _ in range(base_bits)]
    step_flips: List[set] = []
    for t_idx in range(1, len(norm_bins)):
        prev_b, curr_b = norm_bins[t_idx - 1], norm_bins[t_idx]
        fl = [k for k in range(base_bits) if prev_b[k] != curr_b[k]]
        step_flips.append(set(fl))
        for a in fl:
            bit_flips[a] += 1
            for b in fl:
                co_flip[a][b] += 1

    def _window_cohesion_delta(start: int, width: int, allow_sequential_pair: bool = False) -> float:
        """
        Rewards cohesive co-flipping fields and heavily penalizes windows that straddle
        disjoint co-flip components or split a strongly co-flipping edge partner.
        When `allow_sequential_pair=True` (for 2-bit switches throwing 01 -> 00 -> 10 across
        two consecutive steps), alternating bit flips inside the 2-bit pair are treated as cohesive.
        """
        active = [k for k in range(start, start + width) if bit_flips[k] > 0]
        if not active:
            return 0.0
        if allow_sequential_pair and width == 2 and len(active) == 2:
            delta = 14.0
        else:
            # Count connected components of active bits under co_flip > 0
            seen = set()
            n_comp = 0
            for a in active:
                if a in seen:
                    continue
                n_comp += 1
                stack = [a]
                seen.add(a)
                while stack:
                    u = stack.pop()
                    for v in active:
                        if v not in seen and co_flip[u][v] > 0:
                            seen.add(v)
                            stack.append(v)
            delta = 14.0 if (n_comp == 1 and len(active) >= 2) else (-55.0 * (n_comp - 1))

        # Penalize if an edge bit flips together with its immediate outside neighbor on >= 60% of its flips
        # (strong evidence the true field actually extends across that boundary)
        if start > 0 and bit_flips[start - 1] > 0:
            for k in active:
                if co_flip[start - 1][k] > 0:
                    ratio = co_flip[start - 1][k] / float(max(1, min(bit_flips[start - 1], bit_flips[k])))
                    if ratio >= 0.6:
                        delta -= 22.0
                        break
        end_idx = start + width
        if end_idx < base_bits and bit_flips[end_idx] > 0:
            for k in active:
                if co_flip[end_idx][k] > 0:
                    ratio = co_flip[end_idx][k] / float(max(1, min(bit_flips[end_idx], bit_flips[k])))
                    if ratio >= 0.6:
                        delta -= 22.0
                        break
        return delta

    # Parse user locked_fields (if any) into span map
    locked_map: Dict[int, dict] = {}
    locked_bits = set()
    for lf in (locked_fields or []):
        if not isinstance(lf, dict):
            continue
        lk = str(lf.get("kind") or "").strip().lower()
        try:
            lo = int(lf.get("offset"))
        except (ValueError, TypeError):
            continue
        lw = 5 if lk == "sig" else (2 if lk == "sw" else (1 if lk == "occ" else 0))
        if lw <= 0 or lo < 0 or lo + lw > base_bits:
            continue
        span = set(range(lo, lo + lw))
        if span & locked_bits:
            continue
        locked_bits.update(span)
        locked_map[lo] = {"kind": lk, "offset": lo, "width": lw}

    # Precompute 1-bit rising edges (0 -> 1) per step for causal Signal-Drop -> Occupancy-Rise coupling
    occ_rise_steps: Dict[int, set] = {}
    for i in ever_changed:
        rises = set()
        for t_idx in range(1, len(norm_bins)):
            if norm_bins[t_idx - 1][i] == "0" and norm_bins[t_idx][i] == "1":
                rises.add(t_idx)
        if rises:
            occ_rise_steps[i] = rises

    # 1. Score 5-bit Signal Aspect candidates
    permissive_vals = {2, 3, 4, 5, 6, 12, 16, 18, 20, 24}
    stop_vals = {14, 22, 30}
    sig_by_off: Dict[int, dict] = {}
    signal_candidates: List[dict] = []
    causal_occ_bonus: Dict[int, float] = {}

    for i in range(0, max(0, base_bits - 4)):
        vals = [int(b[i : i + 5], 2) for b in norm_bins]
        uniq = list(dict.fromkeys(vals))
        aspects = [str(sig_tbl.get(v, DEFAULT_SIGNAL_TABLE.get(v, "top:mg,mid:mg,bot:mg"))) for v in uniq]
        if not all(_is_valid_wiu_signal_aspect(a) for a in aspects):
            continue

        val_w: Dict[int, float] = {}
        for v, w in zip(vals, weights):
            val_w[v] = val_w.get(v, 0.0) + float(w)
        dom_val = max(val_w.items(), key=lambda kv: kv[1])[0]
        dom_frac = val_w[dom_val] / total_w
        dom_tier = _signal_aspect_tier(dom_val, sig_tbl.get(dom_val, DEFAULT_SIGNAL_TABLE.get(dom_val, "")))
        changed_in_win = any(k in ever_changed_set for k in range(i, i + 5))

        if len(uniq) >= 2 and changed_in_win:
            score = 92.0 + min(24.0, (len(uniq) - 1) * 8.0)
            # Beacon-duration resting-state prior
            if dom_tier == 3:
                score += 24.0 + (10.0 if dom_frac >= 0.5 else 0.0)
            elif dom_tier == 2:
                score += 10.0
            else:
                score -= 22.0
            # Classic aspect progression bonus (Stop <-> Clear/Approach)
            uniq_set = set(uniq)
            if (uniq_set & stop_vals) and (uniq_set & permissive_vals):
                score += 18.0
            elif not (uniq_set & (stop_vals | permissive_vals | {15})):
                score -= 24.0
            # Transition realism count
            good_trans = 0
            drop_steps = set()
            for t_idx in range(1, len(vals)):
                a, b_v = vals[t_idx - 1], vals[t_idx]
                if a != b_v:
                    if (a in permissive_vals and b_v in stop_vals):
                        good_trans += 1
                        drop_steps.add(t_idx)
                    elif (a in stop_vals and b_v in permissive_vals) or (a in permissive_vals and b_v in permissive_vals):
                        good_trans += 1
            score += min(20.0, good_trans * 6.0)
            # Co-flip boundary cohesion
            score += _window_cohesion_delta(i, 5)
            # Causal coupling: signal drops permissive -> stop on exact step an external 1-bit rises 0 -> 1
            if drop_steps:
                for ok_bit, rises in occ_rise_steps.items():
                    if not (i <= ok_bit < i + 5) and (drop_steps & rises):
                        score += 16.0
                        causal_occ_bonus[ok_bit] = max(causal_occ_bonus.get(ok_bit, 0.0), 18.0)
                        break
            conf = "high" if score >= 95.0 else ("med" if score >= 55.0 else "low")
        else:
            # Static 5-bit window: only plausible for classic resting aspects (Stop 30/14, Dark 15, Clear 24)
            if dom_val == 30:
                score, conf = 42.0, "med"
            elif dom_val == 24:
                score, conf = 34.0, "med"
            elif dom_val in (14, 15):
                score, conf = 26.0, "low"
            elif dom_val in (2, 22):
                score, conf = 18.0, "low"
            else:
                continue

        item = {
            "offset": i,
            "width": 5,
            "confidence": conf,
            "score": round(score, 1),
            "values": uniq[:6],
            "aspects": aspects[:6],
            "changed": changed_in_win,
        }
        sig_by_off[i] = item
        signal_candidates.append(item)

    # 2. Score 2-bit Switch Alignment candidates (01=NORMAL, 10=REVERSE, 00=OOC; 11=INVALID)
    sw_by_off: Dict[int, dict] = {}
    switch_candidates: List[dict] = []
    for i in range(0, max(0, base_bits - 1)):
        vals = [int(b[i : i + 2], 2) for b in norm_bins]
        uniq_set = set(vals)
        if 3 in uniq_set:
            continue
        uniq = list(dict.fromkeys(vals))
        val_w: Dict[int, float] = {}
        for v, w in zip(vals, weights):
            val_w[v] = val_w.get(v, 0.0) + float(w)

        if 1 in uniq_set and 2 in uniq_set:
            # Toggled Normal (01) <-> Reverse (10)
            score = 96.0
            has_ooc_throw = False
            for t_idx in range(1, len(vals) - 1):
                if vals[t_idx] == 0 and {vals[t_idx - 1], vals[t_idx + 1]} == {1, 2}:
                    has_ooc_throw = True
                    break
            if has_ooc_throw:
                score += 36.0
                note = "01->00->10"
            else:
                note = "NRM<->REV"
            if 0 in uniq_set:
                ooc_frac = val_w.get(0, 0.0) / total_w
                score += 10.0 if ooc_frac <= 0.35 else -18.0
            score += _window_cohesion_delta(i, 2, allow_sequential_pair=(0 in uniq_set))
            conf = "high" if score >= 85.0 else "med"
        elif uniq_set in ({1}, {2}):
            # Static switch candidate (low score so it never breaks a static Stop=30=11110 signal)
            score = 14.0
            conf = "low"
            note = "NRM(static)" if 1 in uniq_set else "REV(static)"
        else:
            # {00, 01} or {00, 10} = single flipping bit next to constant 0 -> 1-bit occ, NOT a switch
            continue

        item = {
            "offset": i,
            "width": 2,
            "confidence": conf,
            "score": round(score, 1),
            "values": uniq[:4],
            "note": note,
            "changed": len(uniq_set) >= 2,
        }
        sw_by_off[i] = item
        switch_candidates.append(item)

    # 3. Score 1-bit Occupancy candidates
    occ_by_off: Dict[int, dict] = {}
    occ_candidates: List[dict] = []
    for i in ever_changed:
        vals = [int(b[i]) for b in norm_bins]
        flips = sum(1 for a, c in zip(vals, vals[1:]) if a != c)
        # Check if this bit flips independently (alone) at least once vs always bundled with neighbors
        solo_flips = sum(1 for sf in step_flips if i in sf and len(sf) == 1)
        adj_bundled = 0
        for nb in (i - 1, i + 1):
            if 0 <= nb < base_bits and bit_flips[nb] > 0:
                if co_flip[i][nb] >= max(1, int(0.8 * bit_flips[i])):
                    adj_bundled += 1
        score = 34.0 + min(16.0, flips * 4.0) + (10.0 if solo_flips > 0 else 0.0) + causal_occ_bonus.get(i, 0.0)
        if adj_bundled >= 1 and solo_flips == 0 and causal_occ_bonus.get(i, 0.0) <= 0.0:
            score -= 10.0
        item = {
            "offset": i,
            "width": 1,
            "confidence": "high" if score >= 36.0 else "med",
            "score": round(score, 1),
            "flips": flips,
            "current": vals[-1],
        }
        occ_by_off[i] = item
        occ_candidates.append(item)

    # 4. Optimal 1D Dynamic Programming Whole-Word Segmentation over 0..base_bits
    NEG_INF = -1e12
    dp = [NEG_INF] * (base_bits + 1)
    choice: List[Optional[Tuple[str, int, Any]]] = [None] * (base_bits + 1)
    dp[0] = 0.0

    for pos in range(base_bits):
        if dp[pos] <= NEG_INF / 2:
            continue

        # If a user locked a field starting right at `pos`, force that exact choice!
        if pos in locked_map:
            lf = locked_map[pos]
            lk, lw = lf["kind"], lf["width"]
            if lk == "sig":
                vals_l = [int(b[pos : pos + 5], 2) for b in norm_bins]
                uniq_l = list(dict.fromkeys(vals_l))
                asps_l = [str(sig_tbl.get(v, DEFAULT_SIGNAL_TABLE.get(v, "top:mg,mid:mg,bot:mg"))) for v in uniq_l]
                l_item = {
                    "offset": pos, "width": 5, "confidence": "locked", "locked": True, "score": 999.0,
                    "values": uniq_l[:6], "aspects": asps_l[:6], "changed": any(k in ever_changed_set for k in range(pos, pos + 5)),
                }
            elif lk == "sw":
                vals_l = [int(b[pos : pos + 2], 2) for b in norm_bins]
                uniq_l = list(dict.fromkeys(vals_l))
                l_item = {
                    "offset": pos, "width": 2, "confidence": "locked", "locked": True, "score": 999.0,
                    "values": uniq_l[:4], "note": "LOCKED", "changed": len(uniq_l) >= 2,
                }
            else:
                vals_l = [int(b[pos]) for b in norm_bins]
                l_item = {
                    "offset": pos, "width": 1, "confidence": "locked", "locked": True, "score": 999.0,
                    "flips": sum(1 for a, c in zip(vals_l, vals_l[1:]) if a != c), "current": vals_l[-1],
                }
            cand_val = dp[pos] + 500.0
            if cand_val > dp[pos + lw]:
                dp[pos + lw] = cand_val
                choice[pos + lw] = (lk, pos, l_item)
            continue

        # Never start an unlocked choice inside a locked bit span
        if pos in locked_bits:
            continue

        align_bonus = 2.0 if (pos == 0 or pos % 4 == 0) else 0.0

        # Option A: 5-bit Signal at `pos`
        if pos in sig_by_off and not (set(range(pos, pos + 5)) & locked_bits):
            sc = sig_by_off[pos]
            if sc["score"] > 10.0:
                v_next = dp[pos] + sc["score"] + align_bonus
                if v_next > dp[pos + 5]:
                    dp[pos + 5] = v_next
                    choice[pos + 5] = ("sig", pos, sc)

        # Option B: 2-bit Switch at `pos`
        if pos in sw_by_off and not (set(range(pos, pos + 2)) & locked_bits):
            sw = sw_by_off[pos]
            if sw["score"] > 8.0:
                v_next = dp[pos] + sw["score"] + (1.0 if pos == 0 else 0.0)
                if v_next > dp[pos + 2]:
                    dp[pos + 2] = v_next
                    choice[pos + 2] = ("sw", pos, sw)

        # Option C: 1-bit Occupancy at `pos` (only for changing bits)
        if pos in occ_by_off:
            oc = occ_by_off[pos]
            v_next = dp[pos] + oc["score"]
            if v_next > dp[pos + 1]:
                dp[pos + 1] = v_next
                choice[pos + 1] = ("occ", pos, oc)

        # Option D: 1-bit Static / Padding skip
        if pos in ever_changed_set:
            skip_sc = -28.0  # Strongly prefer explaining changing bits
        else:
            bit_val = norm_bins[-1][pos]
            skip_sc = 2.0 if bit_val == "0" else 0.0
        v_skip = dp[pos] + skip_sc
        if v_skip > dp[pos + 1]:
            dp[pos + 1] = v_skip
            choice[pos + 1] = ("pad", pos, None)

    # Backtrack optimal partition
    suggested_signals: List[dict] = []
    suggested_switches: List[dict] = []
    suggested_occs: List[dict] = []
    cur = base_bits
    while cur > 0 and choice[cur] is not None:
        ck, prev_pos, item = choice[cur]
        if ck == "sig" and item is not None:
            suggested_signals.append(item)
        elif ck == "sw" and item is not None:
            suggested_switches.append(item)
        elif ck == "occ" and item is not None:
            suggested_occs.append(item)
        cur = prev_pos

    suggested_signals.sort(key=lambda x: x["offset"])
    suggested_switches.sort(key=lambda x: x["offset"])
    suggested_occs.sort(key=lambda x: x["offset"])

    return {
        "base_bits": base_bits,
        "ever_changed": ever_changed,
        "signal_candidates": sorted(signal_candidates, key=lambda x: (-x["score"], x["offset"]))[:16],
        "switch_candidates": sorted(switch_candidates, key=lambda x: (-x["score"], x["offset"]))[:16],
        "occ_candidates": occ_candidates[:24],
        "suggested_signals": suggested_signals[:12],
        "suggested_switches": suggested_switches[:12],
        "suggested_occs": suggested_occs[:16],
    }


RR_NAME_ALIASES: Dict[str, Tuple[str, ...]] = {
    "CSX": ("CSX", "CSXT"),
    "CSXT": ("CSX", "CSXT"),
    "CP": ("CP", "CPRS", "CPKC"),
    "CPRS": ("CP", "CPRS", "CPKC"),
    "CPKC": ("CP", "CPRS", "CPKC"),
    "AMTK": ("AMTK", "AMT", "AMTRAK"),
    "AMT": ("AMTK", "AMT", "AMTRAK"),
    "AMTRAK": ("AMTK", "AMT", "AMTRAK"),
    "SCAX": ("SCAX", "METROLINK"),
    "METROLINK": ("SCAX", "METROLINK"),
    "UP": ("UP", "UPRR"),
    "UPRR": ("UP", "UPRR"),
    "BNSF": ("BNSF",),
    "NS": ("NS", "NSR"),
    "NSR": ("NS", "NSR"),
    "CN": ("CN", "IC"),
    "KCS": ("KCS",),
    "KCT": ("KCT",),
    "METX": ("METX",),
    "SEPTA": ("SEPTA",),
    "NJTR": ("NJTR",),
    "MRL": ("MRL",),
    "FEC": ("FEC",),
    "TRE": ("TRE",),
    "CFRC": ("CFRC",),
    "NMRX": ("NMRX",),
    "JPBX": ("JPBX",),
    "SFRV": ("SFRV",),
    "BRC": ("BRC",),
    "CSSB": ("CSSB",),
    "CSAO": ("CSAO",),
}


def _is_known_rr_name(name: Any, rrdata: Optional[Dict[str, str]] = None) -> bool:
    """True when `name` is a recognized railroad abbreviation/alias (e.g. UP, BNSF, SCAX), not a subdivision name (e.g. YUMA)."""
    nu = str(name or "").strip().upper()
    if not nu or nu in ("DEF", "DEFAULT", "RADIO", "UNK"):
        return False
    if nu in RR_NAME_ALIASES:
        return True
    if rrdata:
        for v in rrdata.values():
            vu = str(v or "").strip().upper()
            if vu and vu != "DEFAULT" and vu == nu:
                return True
    return False


def _strip_wiu_hmac_trailer(parsed_data: dict, pkt_rules: int, base_bits: int) -> Tuple[int, int, int]:
    """
    Strips the trailing 32-bit (4-byte) HMAC/CRC authentication tag from real ITC 0x33/0x34 WIU
    packets parsed by `x33_rule.json` (`length: "end"`). Preserves MSB-aligned bit offsets 0..(N-33)
    while preventing static heartbeat beacons from firing false WIU state changes on every sequence bump.
    Returns `(status_rules_int, status_bits, stripped_bits)`.
    """
    bb = max(1, min(128, int(base_bits)))
    t_raw = str(parsed_data.get("Type") if parsed_data.get("Type") is not None else parsed_data.get("_type_", "")).strip().lower()
    if t_raw.startswith("0x"):
        t_raw = t_raw[2:]
    is_itc_wiu = t_raw in ("33", "34", "51", "52")
    if is_itc_wiu and bb >= 40 and (bb % 8 == 0):
        status_bits = bb - 32
        status_rules = (int(pkt_rules) & ((1 << bb) - 1)) >> 32
        return status_rules, status_bits, 32
    return int(pkt_rules) & ((1 << bb) - 1), bb, 0


def _rr_names_equivalent(a: str, b: str) -> bool:
    au = str(a or "").strip().upper()
    bu = str(b or "").strip().upper()
    if not au or not bu:
        return False
    if au == bu:
        return True
    if bu in RR_NAME_ALIASES.get(au, (au,)) or au in RR_NAME_ALIASES.get(bu, (bu,)):
        return True
    return False


_RE_CTC_SPLIT = re.compile(r"[._\-/:\s]+")
_RE_CTC_SUBDIV_PREFIX = re.compile(r"(?:SUB|SD|SUBDIV|S)(\d{1,5})")
_RRDATA_LOOKUP_CACHE: Dict[Tuple[int, int], Tuple[frozenset, Dict[str, str]]] = {}
_WIU_RR_SUBDIV_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
_CTC_RR_SUBDIV_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}


def _get_rrdata_lookup(rrdata: Optional[Dict[str, str]]) -> Tuple[frozenset, Dict[str, str]]:
    if not rrdata:
        return frozenset(RR_NAME_ALIASES.keys()), {}
    key = (id(rrdata), len(rrdata))
    cached = _RRDATA_LOOKUP_CACHE.get(key)
    if cached is not None:
        return cached
    known_rrs = {str(v).strip().upper() for v in rrdata.values() if str(v).strip() and str(v).strip().upper() != "DEFAULT"}
    known_rrs.update(RR_NAME_ALIASES.keys())
    code_to_rr = {str(k).strip(): str(v).strip().upper() for k, v in rrdata.items() if str(k).strip().isdigit()}
    res = (frozenset(known_rrs), code_to_rr)
    if len(_RRDATA_LOOKUP_CACHE) > 32:
        _RRDATA_LOOKUP_CACHE.clear()
    _RRDATA_LOOKUP_CACHE[key] = res
    return res


@lru_cache(maxsize=512)
def _parse_rr_id_csv_cached(raw: str) -> Tuple[Tuple[str, int, str], ...]:
    out: List[Tuple[str, int, str]] = []
    seen = set()
    for part in raw.split(","):
        tok = part.strip()
        if not tok or ":" not in tok:
            continue
        name_p, id_p = tok.split(":", 1)
        name_u = name_p.strip().upper()
        id_s = id_p.strip()
        if not name_u or not id_s.isdigit():
            continue
        id_i = int(id_s)
        key = (name_u, id_i)
        if key not in seen:
            seen.add(key)
            out.append((name_u, id_i, id_s))
    return tuple(out)


def parse_rr_id_csv(spec: Any) -> List[Tuple[str, int, str]]:
    """
    Parses a CSV of `RRName:ID` entries (e.g. 'UP:802, BNSF:076' or 'UP:359, BNSF:447')
    where RRName is a non-empty string and ID is an integer.
    Returns list of `(rr_name_upper, id_int, raw_id_str)`.
    """
    if spec is None:
        return []
    raw = spec.strip() if isinstance(spec, str) else str(spec).strip()
    if not raw:
        return []
    return list(_parse_rr_id_csv_cached(raw))


def validate_rr_id_csv(spec: Any) -> Tuple[bool, str]:
    """
    Validates that a CSV string is empty or consists strictly of `RRName:ID` pairs
    where RRName is a non-empty string and ID is an integer.
    """
    raw = str(spec or "").strip()
    if not raw:
        return True, ""
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if ":" not in tok:
            return False, f"Invalid entry '{tok}': expected RRName:ID (e.g. UP:802, BNSF:076)"
        name_p, id_p = tok.split(":", 1)
        name_s = name_p.strip()
        id_s = id_p.strip()
        if not name_s or not re.fullmatch(r"[A-Za-z0-9_\-\s]+", name_s) or not any(ch.isalpha() for ch in name_s):
            return False, f"Invalid RRName in '{tok}': must be a railroad name string (e.g. UP:802)"
        if not re.fullmatch(r"\d+", id_s):
            return False, f"Invalid ID in '{tok}': ID must be an integer (e.g. UP:802)"
    return True, ""


def extract_wiu_rr_and_subdiv(wiu_id: Any, rrdata: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """
    Decodes standard 12-digit PTC WIU address `7[RRR][SSS][DDDDD]`:
      - rr_id (int) & rr_code (3-digit str) & rr_name (via rrdata)
      - subdiv_id (int) & subdiv_code (3-digit str)
      - device_id (int, trailing milepost/device digits for linear direction progression)
    """
    if wiu_id is None:
        return {
            "rr_id": None, "rr_code": "", "rr_name": "",
            "subdiv_id": None, "subdiv_code": "", "device_id": None,
        }
    s = wiu_id.strip() if isinstance(wiu_id, str) else str(wiu_id).strip()
    ck = (s, id(rrdata) if rrdata else 0, len(rrdata) if rrdata else 0)
    cached = _WIU_RR_SUBDIV_CACHE.get(ck)
    if cached is not None:
        return dict(cached)
    out: Dict[str, Any] = {
        "rr_id": None,
        "rr_code": "",
        "rr_name": "",
        "subdiv_id": None,
        "subdiv_code": "",
        "device_id": None,
    }
    if not s.isdigit():
        return out
    wid_i = int(s)
    if wid_i > 10_000_000 and len(s) >= 7:
        rr_code = s[1:4]
        sub_code = s[4:7]
        out["rr_code"] = rr_code
        out["rr_id"] = int(rr_code)
        rr_nm = (rrdata or {}).get(rr_code) or (rrdata or {}).get(str(int(rr_code)).zfill(3)) or ""
        out["rr_name"] = str(rr_nm).strip().upper()
        out["subdiv_code"] = sub_code
        out["subdiv_id"] = int(sub_code)
        if len(s) > 7 and s[7:].isdigit():
            out["device_id"] = int(s[7:])
    elif len(s) >= 4:
        rr_code = s[1:4]
        if rr_code in (rrdata or {}):
            out["rr_code"] = rr_code
            out["rr_id"] = int(rr_code)
            out["rr_name"] = str((rrdata or {})[rr_code]).strip().upper()
    if len(_WIU_RR_SUBDIV_CACHE) > 4096:
        _WIU_RR_SUBDIV_CACHE.clear()
    _WIU_RR_SUBDIV_CACHE[ck] = out
    return dict(out)


def wiu_site_ctc_prefix(wiu_id: Any, rrdata: Optional[Dict[str, str]] = None) -> str:
    """
    Maps a 12-digit WIU `7[RRR][SUB][NNNNN]` to the lower-case CTC ID prefix `rr.SUBNNN`
    that EMP/ITCM CTC IDs mimic (`rr.SUBNNN.XX.*`, e.g. `up.359003.01.wdc`), where `rr` is the
    lower-case railroad name, `SUB` the subdivision code, `NNN` the leading 3 digits of the
    WIU/CP number (`NNNNN`), `XX` an unrelated number, and `.*` an optional node suffix (`.wdc`,
    `.ping`, `.mdm`, ...). Returns '' when the WIU cannot be decoded.
    """
    s = str(wiu_id if wiu_id is not None else "").strip()
    if not s.isdigit() or len(s) < 10 or not s.startswith("7"):
        return ""
    wi = extract_wiu_rr_and_subdiv(s, rrdata)
    rr_nm = str(wi.get("rr_name") or wi.get("rr_code") or "").strip().lower()
    if not rr_nm or wi.get("subdiv_code") in (None, ""):
        return ""
    return f"{rr_nm}.{wi['subdiv_code']}{s[7:10]}"


def extract_ctc_rr_and_subdiv(
    ctc_id: Any,
    parsed_pkt: Optional[dict] = None,
    rrdata: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Extracts railroad name(s)/ID(s), subdivision ID(s), optional site/device ID, and text tokens
    from a CTC packet's `_ctc_id_` and explicit packet fields.
    Supports:
      - EMP/ITCM wayside format: 'w.up.359003.01', 'o.bnsf.447012.01' -> RR='UP', subdiv=359, device_id=3, site='003'
      - Dotted subdiv format:    'UP.359.CP12.IND', 'BNSF.SUB447.OAK' -> RR='UP', subdiv=359
      - Named subdiv format:     'UP.YUMA.CP12.IND' -> RR='UP', text_tokens=['YUMA', 'CP12', 'IND']
      - 12-digit WIU-like token: '780235900303' -> RR='UP'(802), subdiv=359, device_id=303
    """
    cid_s = ctc_id.strip() if isinstance(ctc_id, str) else str(ctc_id or "").strip()
    pkt = parsed_pkt if isinstance(parsed_pkt, dict) else None
    cacheable = (pkt is None)
    if cacheable:
        ck = (cid_s, id(rrdata) if rrdata else 0, len(rrdata) if rrdata else 0)
        cached = _CTC_RR_SUBDIV_CACHE.get(ck)
        if cached is not None:
            return {
                "rr_names": list(cached["rr_names"]),
                "rr_ids": list(cached["rr_ids"]),
                "subdiv_ids": list(cached["subdiv_ids"]),
                "text_tokens": list(cached["text_tokens"]),
                "rr_name": cached["rr_name"],
                "rr_id": cached["rr_id"],
                "subdiv_id": cached["subdiv_id"],
                "device_id": cached["device_id"],
                "site_code": cached["site_code"],
            }
    rr_names: List[str] = []
    rr_ids: List[int] = []
    subdiv_ids: List[int] = []
    text_tokens: List[str] = []
    device_id: Optional[int] = None
    site_code: str = ""

    known_rrs, code_to_rr = _get_rrdata_lookup(rrdata)

    # Explicit packet fields (if parser extracted them)
    if pkt:
        for fk in ("_rr_", "rr", "rr_name", "_rr_name_"):
            v = pkt.get(fk)
            if v and str(v).strip():
                vu = str(v).strip().upper()
                if vu not in rr_names:
                    rr_names.append(vu)
        for fk in ("_rr_id_", "rr_id", "_rr_code_"):
            v = pkt.get(fk)
            if v is not None and str(v).strip().isdigit():
                vi = int(str(v).strip())
                if vi not in rr_ids:
                    rr_ids.append(vi)
                rn = code_to_rr.get(str(vi).zfill(3))
                if rn and rn not in rr_names:
                    rr_names.append(rn)
        for fk in ("_subdiv_", "_subdiv_id_", "subdiv", "subdiv_id", "sub_id", "subdivision", "_sub_id_"):
            v = pkt.get(fk)
            if v is not None and str(v).strip().isdigit():
                vi = int(str(v).strip())
                if vi not in subdiv_ids:
                    subdiv_ids.append(vi)

    # Parse _ctc_id_ segments (split by . _ - / : whitespace)
    raw_tokens = [t for t in _RE_CTC_SPLIT.split(cid_s) if t]
    has_compound_subdiv = False
    compound_subdiv_idx: Optional[int] = None
    for idx, tok in enumerate(raw_tokens):
        tu = tok.upper()
        # In `rr.SUBNNN.XX.*` (or `w.rr.SUBNNN.XX.*`), tokens after `SUBNNN` are an unrelated
        # number (`XX`) and node suffix (`.wdc`, `.ping`, `.mdm`, ...) irrelevant to RR/Subdiv/site.
        if has_compound_subdiv and compound_subdiv_idx is not None and idx > compound_subdiv_idx:
            continue
        # Alpha token (e.g. 'w', 'up', 'bnsf', 'yuma', 'cp12', 'ind')
        if tu.isalpha():
            in_rr_pos = (
                idx == 0
                or (idx == 1 and raw_tokens[0].upper() in ("W", "O", "C", "CTC", "EMP", "BOS", "WIU", "L", "M", "H"))
            )
            if in_rr_pos and (tu in known_rrs or (idx == 0 and 2 <= len(tu) <= 6 and tu not in ("CTC", "IND", "CMD", "EMP", "BOS", "WIU"))):
                if tu not in rr_names:
                    rr_names.append(tu)
            elif len(tu) >= 2 and tu not in text_tokens:
                text_tokens.append(tu)
            continue
        # Explicit subdivision prefix like SUB359, SD359, S359, SUB042
        m_sub = _RE_CTC_SUBDIV_PREFIX.fullmatch(tu)
        if m_sub:
            sv = int(m_sub.group(1))
            if sv not in subdiv_ids:
                subdiv_ids.append(sv)
            has_compound_subdiv = True
            continue
        # Pure numeric token
        if tu.isdigit():
            nv = int(tu)
            # 12-digit PTC WIU-style numeric token 7[RRR][SSS][DDDDD]
            if len(tu) >= 11 and tu.startswith("7"):
                wi = extract_wiu_rr_and_subdiv(tu, rrdata)
                if wi.get("rr_id") is not None and wi["rr_id"] not in rr_ids:
                    rr_ids.append(int(wi["rr_id"]))
                if wi.get("rr_name") and wi["rr_name"] not in rr_names:
                    rr_names.append(wi["rr_name"])
                if wi.get("subdiv_id") is not None and wi["subdiv_id"] not in subdiv_ids:
                    subdiv_ids.append(int(wi["subdiv_id"]))
                if wi.get("device_id") is not None and device_id is None:
                    device_id = int(wi["device_id"])
                    site_code = tu[7:]
                has_compound_subdiv = True
                compound_subdiv_idx = idx
                continue
            # Leading numeric RR code (e.g. 802.359.CP12)
            if idx == 0 and (tu in code_to_rr or tu.zfill(3) in code_to_rr):
                if nv not in rr_ids:
                    rr_ids.append(nv)
                rn = code_to_rr.get(tu) or code_to_rr.get(tu.zfill(3))
                if rn and rn not in rr_names:
                    rr_names.append(rn)
                continue
            # EMP/ITCM compound wayside token: 5-8 digits [SUB][NNN...] e.g. '359003' in 'up.359003.01.wdc' or 'w.up.359003.01'
            # Leading 3 digits = subdivision code (359), trailing digits = WIU/CP number (003)
            if 5 <= len(tu) <= 8:
                sub_prefix = int(tu[:3])
                tail_str = tu[3:]
                if sub_prefix not in subdiv_ids:
                    subdiv_ids.append(sub_prefix)
                if device_id is None and tail_str.isdigit():
                    device_id = int(tail_str)
                    site_code = tail_str
                has_compound_subdiv = True
                compound_subdiv_idx = idx
                continue
            if nv not in subdiv_ids:
                subdiv_ids.append(nv)
        else:
            if tu not in text_tokens:
                text_tokens.append(tu)

    # Also backfill rr_id from rrdata when rr_name is known (e.g. 'UP' -> 802)
    if rr_names and not rr_ids and rrdata:
        for k_code, v_rr in rrdata.items():
            if str(k_code).isdigit() and any(_rr_names_equivalent(rn, v_rr) for rn in rr_names):
                ki = int(str(k_code))
                if ki not in rr_ids:
                    rr_ids.append(ki)

    res = {
        "rr_names": rr_names,
        "rr_ids": rr_ids,
        "subdiv_ids": subdiv_ids,
        "text_tokens": text_tokens,
        "rr_name": rr_names[0] if rr_names else "",
        "rr_id": rr_ids[0] if rr_ids else None,
        "subdiv_id": subdiv_ids[0] if subdiv_ids else None,
        "device_id": device_id,
        "site_code": site_code,
    }
    if cacheable:
        if len(_CTC_RR_SUBDIV_CACHE) > 4096:
            _CTC_RR_SUBDIV_CACHE.clear()
        _CTC_RR_SUBDIV_CACHE[ck] = res
        return {
            "rr_names": list(rr_names),
            "rr_ids": list(rr_ids),
            "subdiv_ids": list(subdiv_ids),
            "text_tokens": list(text_tokens),
            "rr_name": res["rr_name"],
            "rr_id": res["rr_id"],
            "subdiv_id": res["subdiv_id"],
            "device_id": res["device_id"],
            "site_code": res["site_code"],
        }
    return res


def match_packet_to_rr_subdiv(
    track_rrs: List[Tuple[str, int, str]],
    track_subs: List[Tuple[str, int, str]],
    pkt_info: Dict[str, Any],
    kind: str = "WIU",
    rrdata: Optional[Dict[str, str]] = None,
) -> Tuple[bool, str, str]:
    """
    Matches a decoded WIU or CTC packet's RR & Subdivision metadata against a track's
    configured `railroads` (`RRName:ID`, e.g. `UP:802`) and `subdivisions`
    (accepts BOTH `RRName:SubID` like `UP:359` AND `SubdivName:SubID` like `YUMA:359`!).
    Returns `(matched, match_level, detail_str)`.
    """
    if not track_rrs and not track_subs:
        return True, "unfiltered", ""

    kind_u = str(kind or "WIU").upper()
    if kind_u == "WIU":
        p_rr_id = pkt_info.get("rr_id")
        p_rr_name = str(pkt_info.get("rr_name") or "").upper()
        p_sub_id = pkt_info.get("subdiv_id")

        matched_rr_name = ""
        if track_rrs:
            rr_ok = False
            for r_name, r_id, _raw in track_rrs:
                if (p_rr_id is not None and p_rr_id == r_id) or (p_rr_name and _rr_names_equivalent(p_rr_name, r_name)):
                    rr_ok = True
                    matched_rr_name = r_name
                    break
            if not rr_ok:
                return False, "", ""

        matched_sub = ""
        if track_subs:
            if p_sub_id is None:
                return False, "", ""
            sub_ok = False
            for s_label, s_id, _raw in track_subs:
                if p_sub_id != s_id:
                    continue
                # s_label can be EITHER a Railroad name (UP:359) OR a Subdivision name (YUMA:359).
                # Only enforce RR agreement when s_label is actually a recognized railroad name!
                if _is_known_rr_name(s_label, rrdata):
                    if matched_rr_name and not _rr_names_equivalent(matched_rr_name, s_label):
                        continue
                    if p_rr_name and _is_known_rr_name(p_rr_name, rrdata) and not _rr_names_equivalent(p_rr_name, s_label):
                        continue
                sub_ok = True
                matched_sub = f"{s_label}:{s_id}"
                if not matched_rr_name and _is_known_rr_name(s_label, rrdata):
                    matched_rr_name = s_label
                break
            if not sub_ok:
                return False, "", ""

        if track_rrs and track_subs:
            return True, "rr+subdiv", matched_sub or matched_rr_name
        if track_subs:
            return True, "subdiv", matched_sub
        return True, "rr", matched_rr_name

    # CTC matching
    p_rr_names = [str(x).upper() for x in (pkt_info.get("rr_names") or []) if x]
    p_rr_ids = [int(x) for x in (pkt_info.get("rr_ids") or []) if x is not None]
    p_sub_ids = [int(x) for x in (pkt_info.get("subdiv_ids") or []) if x is not None]
    p_text_toks = {str(x).upper() for x in (pkt_info.get("text_tokens") or []) if x}

    # Build allowed RR specs from track_rrs (and fallback ONLY to known RR names present in track_subs)
    eff_rrs = list(track_rrs) if track_rrs else [
        (s_label, -1, "") for s_label, _sid, _raw in track_subs if _is_known_rr_name(s_label, rrdata)
    ]
    matched_rr_name = ""
    if eff_rrs:
        rr_ok = False
        for r_name, r_id, _raw in eff_rrs:
            if any(_rr_names_equivalent(pn, r_name) for pn in p_rr_names) or (r_id >= 0 and r_id in p_rr_ids):
                rr_ok = True
                matched_rr_name = r_name
                break
        if not rr_ok:
            return False, "", ""

    if track_subs:
        if p_sub_ids:
            for s_label, s_id, _raw in track_subs:
                if s_id in p_sub_ids:
                    if _is_known_rr_name(s_label, rrdata) and matched_rr_name and not _rr_names_equivalent(matched_rr_name, s_label):
                        continue
                    return True, "rr+subdiv", f"{s_label}:{s_id}"
            # Explicit numeric subdivision token was present in CTC ID and did NOT match -> reject!
            return False, "", ""
        # No numeric subdivision token: check if subdivision name itself appears in CTC text tokens (e.g. UP.YUMA.CP12.IND + YUMA:359)
        for s_label, s_id, _raw in track_subs:
            if not _is_known_rr_name(s_label, rrdata) and s_label.upper() in p_text_toks:
                return True, "rr+subdiv", f"{s_label}:{s_id}"
        # CTC ID matched RR (e.g. UP.OAK.CP12.IND) with no numeric subdivision token -> allow as RR-level match
        if matched_rr_name:
            return True, "rr", matched_rr_name
        return False, "", ""

    return True, "rr", matched_rr_name


_CTC_PKT_TLS = threading.local()


@dataclass
class BaseElement:
    id: str
    elem_type: str = "element"
    x: int = 0
    y: int = 0
    label: str = ""
    label_pos: str = "top"
    wiu_id: Optional[int] = None
    radio_id: Optional[Any] = None
    gps: Optional[Tuple[float, float]] = None
    mile_marker: Optional[float] = None
    ctc_id: str = ""
    ctc_rules: str = ""
    _last_packet_ts: float = field(default=0.0, repr=False)
    _packets_received: int = field(default=0, repr=False)
    _last_raw_hex: str = field(default="", repr=False)
    _last_ptc_ts: float = field(default=0.0, repr=False)
    _last_ctc_ts: float = field(default=0.0, repr=False)
    _status_source: str = field(default="", repr=False)
    _ctc_k_int: Optional[int] = field(default=None, repr=False)
    _ctc_k_bits: int = field(default=128, repr=False)
    _ctc_k_hex: str = field(default="", repr=False)
    _ctc_c_int: Optional[int] = field(default=None, repr=False)
    _ctc_c_bits: int = field(default=128, repr=False)
    _ctc_c_hex: str = field(default="", repr=False)
    _last_rssi: Optional[float] = field(default=None, repr=False)
    _rssi_samples: Any = field(default_factory=lambda: deque(maxlen=20), repr=False)

    def is_ptc_active(self, engine: Any, now_ts: Optional[float] = None) -> bool:
        """
        True if this element has received a matching PTC (WIU ID) packet within the PTC timeout window.
        While PTC is active, CTC logic is ignored for this element; once PTC times out, CTC may update
        the element until overwritten by the next PTC packet.
        """
        last_ptc = float(getattr(self, "_last_ptc_ts", 0.0) or 0.0)
        if last_ptc <= 0.0:
            return False
        ts = float(now_ts if now_ts is not None else time.time())
        timeout_sec = float(
            getattr(engine, "ptc_timeout_sec", None)
            or getattr(engine, "inferred_timeout_sec", None)
            or 120.0
        )
        return (ts - last_ptc) < timeout_sec

    def add_rssi_sample(self, rssi: Any):
        if not hasattr(self, "_rssi_samples") or self._rssi_samples is None:
            self._rssi_samples = deque(maxlen=20)
        try:
            val = float(rssi)
            self._rssi_samples.append(val)
            self._last_rssi = val
        except (ValueError, TypeError):
            pass

    @property
    def rssi_avg(self) -> Optional[float]:
        samples = getattr(self, "_rssi_samples", None)
        if not samples:
            return self._last_rssi
        return round(sum(samples) / len(samples), 1)

    @property
    def avg_rssi(self) -> Optional[float]:
        return self.rssi_avg

    def update_rssi_from_packet(self, parsed_pkt: dict) -> bool:
        if not parsed_pkt or not isinstance(parsed_pkt, dict):
            return False
        rad_id = getattr(self, "radio_id", None)
        rad_id2 = getattr(self, "radioid", None)
        if self.wiu_id is None and rad_id is None and rad_id2 is None:
            return False

        src_id = parsed_pkt.get("_src_Id_")
        if src_id is None:
            src_id = parsed_pkt.get("_src_id_")
        if src_id is None:
            src_id = parsed_pkt.get("src_id")
        if src_id is None:
            for k, v in parsed_pkt.items():
                if isinstance(k, str) and k.strip().lower() in ("_src_id_", "_src_id", "src_id", "_srcid_"):
                    if v is not None and str(v).strip() != "":
                        src_id = v
                        break
        elif isinstance(src_id, str) and not src_id.strip():
            src_id = None

        matched = False
        if src_id is not None:
            for tid in (self.wiu_id, rad_id, rad_id2):
                if tid is not None and self._wiu_matches(tid, src_id):
                    matched = True
                    break
        else:
            node_id = parsed_pkt.get("_node_id_")
            if node_id is not None:
                if getattr(self, "elem_type", "") == "base":
                    tids = (rad_id, rad_id2, self.wiu_id)
                else:
                    tids = (self.wiu_id, rad_id, rad_id2)
                for tid in tids:
                    if tid is not None and self._wiu_matches(tid, node_id):
                        matched = True
                        break

        if matched:
            rssi = parsed_pkt.get("rssi")
            if rssi is not None:
                self.add_rssi_sample(rssi)
        return matched

    @staticmethod
    def _extract_ctc_tokens(parsed_pkt: dict) -> set:
        cached = getattr(_CTC_PKT_TLS, "entry", None)
        if cached is not None and cached[0] is parsed_pkt:
            toks_cached = cached[1]
            if toks_cached is not None:
                return toks_cached
        pkt_ctc = parsed_pkt.get("_ctc_id_") or parsed_pkt.get("ctc_id")
        active_tokens = set()
        if pkt_ctc:
            for tok in re.split(r"[,;\s]+", str(pkt_ctc).strip()):
                if tok:
                    active_tokens.add(tok.lower())

        for k, v in parsed_pkt.items():
            if str(k).startswith("_"):
                if k in ("_tokens_", "_ctc_tokens_") and isinstance(v, (list, tuple, set)):
                    for item in v:
                        active_tokens.add(str(item).lower())
                continue
            if isinstance(v, (list, tuple, set)):
                for item in v:
                    active_tokens.add(str(item).lower())
            elif v in (1, True, "1", "true", "on", "active") or (isinstance(v, int) and v != 0):
                active_tokens.add(str(k).lower())
            elif isinstance(v, str):
                active_tokens.add(v.lower())
        if cached is not None and cached[0] is parsed_pkt:
            cached[1] = active_tokens
        return active_tokens

    @staticmethod
    def _extract_ctc_rules_int_and_width(parsed_pkt: dict) -> Tuple[Optional[int], int]:
        """Extracts optional 128-bit integer `_ctc_rules_` and bit width from parsed_pkt."""
        if not isinstance(parsed_pkt, dict):
            return None, 128
        cached = getattr(_CTC_PKT_TLS, "entry", None)
        if cached is not None and cached[0] is parsed_pkt and cached[2] is not None:
            return cached[2]
        raw_r = parsed_pkt.get("_ctc_rules_")
        if raw_r is None:
            raw_r = parsed_pkt.get("ctc_rules")
        val = coerce_ctc_rules_int(raw_r)
        if val is None:
            res = (None, 128)
            if cached is not None and cached[0] is parsed_pkt:
                cached[2] = res
            return res
        raw_w = parsed_pkt.get("_ctc_base_")
        if raw_w is None:
            raw_w = parsed_pkt.get("_ctc_bits_")
        try:
            width = int(raw_w) if raw_w is not None and int(raw_w) > 0 else 128
        except (ValueError, TypeError):
            width = 128
        res = (val, width)
        if cached is not None and cached[0] is parsed_pkt:
            cached[2] = res
        return res

    def _ctc_id_matches_packet(self, parsed_pkt: dict) -> Optional[bool]:
        """
        Checks whether this element's `ctc_id` is addressed by the packet's `_ctc_id_` string:
        supports single substring, comma-separated multi-railroad lists, and quoted regexes
        (`r"..."` / `r'...'`) matched against packet `_ctc_id_` / `ctc_id` / `mcp_addr`.
        Returns True on match, False if both element and packet carry CTC IDs and none match, else None.
        """
        el_cid = str(self.ctc_id or "").strip()
        pkt_ids = [
            str(x).strip()
            for x in (parsed_pkt.get("_ctc_id_"), parsed_pkt.get("ctc_id"), parsed_pkt.get("mcp_addr"))
            if x is not None and str(x).strip()
        ]
        if not el_cid or not pkt_ids:
            return None
        for pid in pkt_ids:
            if ctc_id_matches(el_cid, pid):
                return True
        return False

    def _record_ctc_kc_bits(self, parsed_pkt: dict, ctc_int: Optional[int], ctc_bits: int):
        """Caches the latest K (indication) and C (command) bitfields received for this element."""
        if ctc_int is None:
            return
        pkt_kc = extract_packet_kc(parsed_pkt)
        width = int(ctc_bits or 128)
        hex_digits = (max(8, width) + 3) // 4
        bhex = f"{int(ctc_int):0{hex_digits}X}"
        if pkt_kc == "K":
            self._ctc_k_int = int(ctc_int)
            self._ctc_k_bits = width
            self._ctc_k_hex = bhex
        elif pkt_kc == "C":
            self._ctc_c_int = int(ctc_int)
            self._ctc_c_bits = width
            self._ctc_c_hex = bhex
        else:
            # Packet omits _kc_ (legacy format) -> update both so evaluation stays consistent
            self._ctc_k_int = int(ctc_int)
            self._ctc_k_bits = width
            self._ctc_k_hex = bhex
            self._ctc_c_int = int(ctc_int)
            self._ctc_c_bits = width
            self._ctc_c_hex = bhex

    def _evaluate_ctc_rule_for_packet(self, parsed_pkt: dict) -> Optional[bool]:
        """
        Evaluates primary (non-Z) `self.ctc_rules` against packet `_ctc_rules_` int or tokens,
        honoring packet `_kc_` ('K' indication vs 'C' command).
        For bare letterless bits (e.g. '11'), evaluates against combined `(last K | last C)`
        so the element acts whenever bit N is 1 in EITHER K or C.
        Returns None if no primary rules exist or if the rule does not apply to this packet's `_kc_`.
        """
        if not self.ctc_rules:
            return None
        ctc_int, ctc_bits = self._extract_ctc_rules_int_and_width(parsed_pkt)
        active_tokens = self._extract_ctc_tokens(parsed_pkt)
        pkt_kc = extract_packet_kc(parsed_pkt)
        use_k = self._ctc_k_int if ctc_int is not None else None
        use_c = self._ctc_c_int if ctc_int is not None else None
        if ctc_int is not None and use_k is None and use_c is None:
            if pkt_kc == "K":
                use_k = int(ctc_int)
            elif pkt_kc == "C":
                use_c = int(ctc_int)
        return evaluate_ctc_rules_optional(
            self.ctc_rules,
            active_tokens=active_tokens,
            ctc_rules_int=ctc_int,
            bit_width=ctc_bits,
            pkt_kc=pkt_kc,
            ctc_k_int=use_k,
            ctc_c_int=use_c,
        )

    def _evaluate_ctc_oos_for_packet(self, parsed_pkt: dict) -> Optional[bool]:
        """
        Evaluates Out-of-Service (`; Z...`) portion of `self.ctc_rules`.
        Z bits only apply when packet `_kc_` is 'K' (indications) or omitted.
        Returns None if no Z rules exist or packet `_kc_` is 'C'.
        """
        if not self.ctc_rules:
            return None
        ctc_int, ctc_bits = self._extract_ctc_rules_int_and_width(parsed_pkt)
        active_tokens = self._extract_ctc_tokens(parsed_pkt)
        pkt_kc = extract_packet_kc(parsed_pkt)
        return evaluate_ctc_oos_rules(
            self.ctc_rules,
            active_tokens=active_tokens,
            ctc_rules_int=ctc_int,
            bit_width=ctc_bits,
            pkt_kc=pkt_kc,
        )

    def check_ctc_match(self, parsed_pkt: dict) -> bool:
        pkt_ctc = parsed_pkt.get("_ctc_id_") or parsed_pkt.get("ctc_id")
        ctc_int, _ = self._extract_ctc_rules_int_and_width(parsed_pkt)
        if not pkt_ctc and ctc_int is None and not self.ctc_rules:
            return False

        cid_match = self._ctc_id_matches_packet(parsed_pkt)
        # If this element is scoped to a specific ctc_id and the packet carries a non-matching _ctc_id_, reject
        if cid_match is False:
            return False

        # When packet carries a 128-bit _ctc_rules_ integer, require explicit ctc_id match if element has one
        if ctc_int is not None:
            if cid_match is not True:
                return False
            if self.ctc_rules:
                primary_eval = self._evaluate_ctc_rule_for_packet(parsed_pkt)
                oos_eval = self._evaluate_ctc_oos_for_packet(parsed_pkt)
                matched = bool(primary_eval is True or oos_eval is True)
            else:
                matched = True
            if matched:
                self._last_ctc_ts = float(parsed_pkt.get("timestamp", time.time()))
            return matched

        active_tokens = self._extract_ctc_tokens(parsed_pkt)
        pkt_kc = extract_packet_kc(parsed_pkt)

        matched = False
        if self.ctc_rules:
            if evaluate_ctc_rules(self.ctc_rules, active_tokens, pkt_kc=pkt_kc):
                matched = True

        if not matched and pkt_ctc:
            if parsed_pkt.get("protocol") == "atcs" and self.ctc_rules:
                # Scoped ATCS element with explicit ctc_rules only fires ctc_active when its rule matches
                return False
            c_val = str(pkt_ctc).strip().lower()
            if self.ctc_id and (cid_match is True or ctc_id_matches(self.ctc_id, pkt_ctc)):
                matched = True
            elif not self.ctc_id and c_val == self.id.strip().lower():
                matched = True

        if matched:
            self._last_ctc_ts = float(parsed_pkt.get("timestamp", time.time()))
            return True
        return False

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        ts = float(parsed_pkt.get("timestamp", time.time()))
        self.update_rssi_from_packet(parsed_pkt)
        if parsed_pkt.get("protocol") != "atcs" and self._matches_wiu(parsed_pkt.get("_node_id_")):
            self._last_ptc_ts = ts
            self._last_ctc_ts = 0.0
            self._status_source = "ptc"
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            return
        if not self.is_ptc_active(engine, now_ts=ts):
            self.check_ctc_match(parsed_pkt)

    @staticmethod
    def _wiu_matches(wiu_id: Any, node_id: Any) -> bool:
        if wiu_id is None or node_id is None:
            return False
        if wiu_id == node_id:
            return True
        if type(wiu_id) is int and type(node_id) is int:
            return False
        try:
            return int(wiu_id) == int(node_id)
        except (ValueError, TypeError):
            return str(wiu_id).strip().lower() == str(node_id).strip().lower()

    def _matches_wiu(self, node_id: Any) -> bool:
        return self._wiu_matches(self.wiu_id, node_id)

    @staticmethod
    def _extract_packet_rules_and_base(parsed_pkt: dict) -> Optional[Tuple[int, int]]:
        """Safely extracts (pkt_rules_int, base_bits) from a parsed packet, computing base_bits if _base_ is missing."""
        if "_packet_rules_" not in parsed_pkt:
            return None
        raw_rules = parsed_pkt["_packet_rules_"]
        pkt_rules = None
        inferred_bits = None
        if isinstance(raw_rules, int):
            pkt_rules = raw_rules
        elif isinstance(raw_rules, str):
            s = raw_rules.strip()
            if not s:
                return None
            if s.startswith(("0b", "0B", "0x", "0X")):
                try:
                    pkt_rules = int(s, 0)
                except ValueError:
                    return None
            elif all(c in "01" for c in s) and (len(s) > 1 and s.startswith("0") or "_base_" not in parsed_pkt):
                try:
                    pkt_rules = int(s, 2)
                    inferred_bits = len(s)
                except ValueError:
                    return None
            else:
                try:
                    pkt_rules = int(s, 10)
                except ValueError:
                    try:
                        pkt_rules = int(s, 2)
                        inferred_bits = len(s)
                    except ValueError:
                        return None
        else:
            try:
                pkt_rules = int(raw_rules)
            except (ValueError, TypeError):
                return None

        base_bits = None
        if "_base_" in parsed_pkt and parsed_pkt["_base_"] is not None:
            try:
                base_bits = int(parsed_pkt["_base_"])
            except (ValueError, TypeError):
                base_bits = None

        if base_bits is None or base_bits <= 0:
            raw_hex = parsed_pkt.get("raw_hex") or parsed_pkt.get("_raw_hex_") or ""
            clean_hex = re.sub(r"[^0-9a-fA-F]", "", str(raw_hex))
            if len(clean_hex) >= 24 and len(clean_hex) % 2 == 0:
                base_bits = (len(clean_hex) // 2) * 8 - 88
            elif inferred_bits is not None and inferred_bits > 0:
                base_bits = inferred_bits
            elif "pr" in parsed_pkt and isinstance(parsed_pkt["pr"], str) and parsed_pkt["pr"]:
                pr_len = len(parsed_pkt["pr"].strip())
                base_bits = ((pr_len + 7) // 8) * 8
            elif pkt_rules is not None and pkt_rules >= 0:
                blen = max(8, pkt_rules.bit_length())
                base_bits = ((blen + 7) // 8) * 8

        if pkt_rules is None or base_bits is None or base_bits <= 0:
            return None
        return pkt_rules, base_bits

    def to_config_dict(self) -> dict:
        cls = self.__class__
        pub_fields = getattr(cls, "_PUBLIC_FIELD_NAMES", None)
        if pub_fields is None:
            pub_fields = tuple(f.name for f in fields(cls) if not f.name.startswith("_"))
            cls._PUBLIC_FIELD_NAMES = pub_fields
        sd = self.__dict__
        d = {k: sd[k] for k in pub_fields}
        for k, v in d.items():
            tv = type(v)
            if tv is dict:
                d[k] = {dk: dv[:] if type(dv) is list else dv for dk, dv in v.items()}
            elif tv is list:
                d[k] = v[:]
        return d

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None, now_ts: Optional[float] = None) -> dict:
        d = self.to_config_dict()
        cur_now = float(now_ts) if now_ts is not None else time.time()
        d["last_packet_ts"] = self._last_packet_ts
        d["packets_received"] = self._packets_received
        d["raw_hex"] = self._last_raw_hex
        d["last_raw_hex"] = self._last_raw_hex
        d["ctc_id"] = self.ctc_id
        d["ctc_rules"] = self.ctc_rules
        d["ctc_active"] = (cur_now - self._last_ctc_ts < 5.0) if self._last_ctc_ts > 0 else False
        d["status_source"] = self._status_source
        d["ctc_status_driven"] = (self._status_source == "ctc")
        d["last_ctc_ts"] = self._last_ctc_ts
        d["last_ptc_ts"] = self._last_ptc_ts
        if self._ctc_k_int is not None:
            d["ctc_k_hex"] = self._ctc_k_hex or f"{int(self._ctc_k_int):0{(max(8, int(self._ctc_k_bits or 128)) + 3) // 4}X}"
            d["ctc_k_width"] = int(self._ctc_k_bits or 128)
        if self._ctc_c_int is not None:
            d["ctc_c_hex"] = self._ctc_c_hex or f"{int(self._ctc_c_int):0{(max(8, int(self._ctc_c_bits or 128)) + 3) // 4}X}"
            d["ctc_c_width"] = int(self._ctc_c_bits or 128)
        r_avg = self.rssi_avg if self._rssi_samples else None
        d["last_rssi"] = self._last_rssi
        d["avg_rssi"] = r_avg
        d["rssi_avg"] = r_avg
        return d


@dataclass
class TrackSegment(BaseElement):
    elem_type: str = "track"
    orientation: str = "E-W"
    length_miles: float = 0.5
    neighbors: Dict[str, List[str]] = field(default_factory=dict)
    parallel_track_id: Optional[str] = None
    has_occ_bit: bool = False
    occ_bit_offset: Optional[int] = None
    railroads: str = ""
    subdivisions: str = ""

    _hw_occupied: bool = field(default=False, repr=False)
    _hw_occupied_since_ts: float = field(default=0.0, repr=False)
    _inferred_occupied: bool = field(default=False, repr=False)
    _inferred_confirmed: bool = field(default=False, repr=False)
    _inferred_timestamp: float = field(default=0.0, repr=False)
    _green_path: bool = field(default=False, repr=False)
    _green_path_dir: Optional[str] = field(default=None, repr=False)
    _train_name: Optional[str] = field(default=None, repr=False)
    _train_direction: Optional[str] = field(default=None, repr=False)
    _estimated_speed_mph: Optional[float] = field(default=None, repr=False)
    _collision_warning: bool = field(default=False, repr=False)
    _collision_details: str = field(default="", repr=False)
    _is_dimmed: bool = field(default=False, repr=False)
    _out_of_service: bool = field(default=False, repr=False)
    _inference_why: str = field(default="", repr=False)

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        ts = float(parsed_pkt.get("timestamp", time.time()))
        self.update_rssi_from_packet(parsed_pkt)

        # 1. PTC (WIU ID) logic ALWAYS takes strict priority over CTC logic.
        if parsed_pkt.get("protocol") != "atcs" and self._matches_wiu(parsed_pkt.get("_node_id_")):
            self._last_ptc_ts = ts
            self._last_ctc_ts = 0.0
            self._status_source = "ptc"
            self._out_of_service = False
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            if not self.has_occ_bit:
                return
            rb = self._extract_packet_rules_and_base(parsed_pkt)
            if rb is None:
                return

            pkt_rules, base_bits = rb
            bit_no = self.occ_bit_offset

            if bit_no is not None and (base_bits - bit_no - 1) >= 0:
                occup_val = (pkt_rules >> (base_bits - bit_no - 1)) % 2
                self._raw_occ_val = occup_val
                prev_occ = self._hw_occupied
                self._hw_occupied = (occup_val == 1)
                if self._hw_occupied:
                    if not prev_occ:
                        self._hw_occupied_since_ts = ts
                        engine.record_train_sighting(self.id, ts)
                else:
                    self._hw_occupied_since_ts = 0.0
                    if not getattr(self, "_inferred_occupied", False):
                        self._estimated_speed_mph = None
                        self._train_direction = None
                        self._train_name = None
            return

        # 2. Ignore all CTC logic while fresh PTC (WIU ID) data is active for this element.
        if self.is_ptc_active(engine, now_ts=ts):
            return

        ctc_hit = self.check_ctc_match(parsed_pkt)
        ctc_int, _ = self._extract_ctc_rules_int_and_width(parsed_pkt)
        cid_match = self._ctc_id_matches_packet(parsed_pkt)

        # Direct 128-bit _ctc_rules_ packet addressed to this element by _ctc_id_
        if ctc_int is not None and cid_match is True:
            _, ctc_bits = self._extract_ctc_rules_int_and_width(parsed_pkt)
            self._record_ctc_kc_bits(parsed_pkt, ctc_int, ctc_bits)
            primary_eval = self._evaluate_ctc_rule_for_packet(parsed_pkt)
            oos_eval = self._evaluate_ctc_oos_for_packet(parsed_pkt)
            # If this track has CTC rules and none apply to the packet's _kc_ (e.g. K/Z rules on a C packet),
            # preserve existing track state untouched.
            if self.ctc_rules and primary_eval is None and oos_eval is None:
                return
            self._last_ctc_ts = ts
            self._status_source = "ctc"
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            if parsed_pkt.get("rssi") is not None:
                self.add_rssi_sample(parsed_pkt["rssi"])
            if primary_eval is not None:
                occ_val = bool(primary_eval)
                prev_occ = self._hw_occupied
                self._hw_occupied = occ_val
                self._raw_occ_val = 1 if occ_val else 0
                if self._hw_occupied:
                    if not prev_occ:
                        self._hw_occupied_since_ts = ts
                        engine.record_train_sighting(self.id, ts)
                else:
                    self._hw_occupied_since_ts = 0.0
                    if not getattr(self, "_inferred_occupied", False):
                        self._estimated_speed_mph = None
                        self._train_direction = None
                        self._train_name = None
            if oos_eval is not None:
                self._out_of_service = bool(oos_eval)
            return

        if parsed_pkt.get("protocol") == "atcs":
            if cid_match is True or (cid_match is None and ctc_hit):
                self._last_ctc_ts = ts
                self._status_source = "ctc"
                self._last_packet_ts = ts
                self._packets_received += 1
                raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
                if raw_hex:
                    self._last_raw_hex = str(raw_hex)
                if parsed_pkt.get("rssi") is not None:
                    self.add_rssi_sample(parsed_pkt["rssi"])
                hints = parsed_pkt.get("atcs_state_hints") if isinstance(parsed_pkt.get("atcs_state_hints"), dict) else {}
                primary_rule, oos_rule = split_ctc_rules_and_oos(self.ctc_rules)
                occ_val = None
                if primary_rule:
                    occ_val = bool(ctc_hit)
                elif "occupied" in hints:
                    occ_val = bool(hints["occupied"])
                if occ_val is not None:
                    prev_occ = self._hw_occupied
                    self._hw_occupied = occ_val
                    self._raw_occ_val = 1 if occ_val else 0
                    if self._hw_occupied:
                        if not prev_occ:
                            self._hw_occupied_since_ts = ts
                            engine.record_train_sighting(self.id, ts)
                    else:
                        self._hw_occupied_since_ts = 0.0
                        if not getattr(self, "_inferred_occupied", False):
                            self._estimated_speed_mph = None
                            self._train_direction = None
                            self._train_name = None
                if oos_rule:
                    oos_hit = self._evaluate_ctc_oos_for_packet(parsed_pkt)
                    if oos_hit is not None:
                        self._out_of_service = bool(oos_hit)

    def next_in_direction(self, travel_dir: str, prev_id: Optional[str] = None) -> Tuple[Optional[str], str]:
        if travel_dir in self.neighbors and self.neighbors[travel_dir]:
            raw = self.neighbors[travel_dir]
            cands = [raw] if isinstance(raw, str) else list(raw)
            for cand in cands:
                if cand != prev_id:
                    return cand, travel_dir
        for compat_dir in COMPATIBLE_DIRS.get(travel_dir, (travel_dir,)):
            raw = self.neighbors.get(compat_dir, [])
            cands = [raw] if isinstance(raw, str) else list(raw)
            for cand in cands:
                if cand != prev_id:
                    return cand, compat_dir
        # Fallback for curved tracks (e.g. turning 90 degrees from West to North):
        # find any non-opposite neighbor that is not prev_id
        opp = OPPOSITE_DIR.get(travel_dir)
        for ndir, raw in self.neighbors.items():
            if ndir == opp:
                continue
            cands = [raw] if isinstance(raw, str) else list(raw)
            for cand in cands:
                if cand and cand != prev_id:
                    return cand, ndir
        return None, travel_dir

    @property
    def is_occupied(self) -> bool:
        return self._hw_occupied or self._inferred_occupied

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        color = "WHITE"
        if self._collision_warning or self.is_occupied:
            color = "RED"
        elif self._green_path and not self._out_of_service:
            color = "GREEN"
        if self._collision_warning:
            last_st = f"COLLISION ALERT ({self._collision_details})"
        elif self._out_of_service and self.is_occupied:
            last_st = f"OUT OF SERVICE (OCCUPIED){f' - {self._train_name}' if self._train_name else ''}"
        elif self._out_of_service:
            last_st = "OUT OF SERVICE (EMPTY)"
        elif self._hw_occupied:
            last_st = f"OCCUPIED (HW){f' - {self._train_name}' if self._train_name else ''}"
        elif self._inferred_occupied:
            last_st = f"OCCUPIED (INFERRED){f' - {self._train_name}' if self._train_name else ''}"
        elif self._green_path:
            last_st = "CLEAR (GREEN ROUTE)"
        else:
            last_st = "UNOCCUPIED (CLEAR)"
        d.update({
            "hw_occupied": self._hw_occupied, "inferred_occupied": self._inferred_occupied,
            "inferred_confirmed": getattr(self, "_inferred_confirmed", False),
            "occupied": self.is_occupied, "out_of_service": self._out_of_service,
            "green_path": self._green_path, "green_path_dir": self._green_path_dir, "display_color": color,
            "train_name": self._train_name, "train_direction": self._train_direction,
            "estimated_speed_mph": self._estimated_speed_mph, "collision_warning": self._collision_warning,
            "collision_details": self._collision_details, "last_status": last_st,
            "is_dimmed": getattr(self, "_is_dimmed", False),
            "raw_occ_val": getattr(self, "_raw_occ_val", None),
            "inference_why": str(getattr(self, "_inference_why", "") or ""),
        })
        return d


@dataclass
class Turnout(BaseElement):
    elem_type: str = "turnout"
    common_neighbor: str = ""
    normal_neighbor: str = ""
    reverse_neighbor: str = ""
    orientation: str = "E"
    normal_dir: str = "E"
    reverse_dir: str = "NE"
    cmd_bit_offset: Optional[int] = None
    has_occ_bit: bool = False
    occ_bit_offset: Optional[int] = None
    guarded_by_signals: List[str] = field(default_factory=list)

    _state: int = field(default=0, repr=False)
    _raw_switch_val: Optional[int] = field(default=None, repr=False)
    _out_of_corr: bool = field(default=False, repr=False)
    _raw_occ_val: Optional[int] = field(default=None, repr=False)
    _hw_occupied: bool = field(default=False, repr=False)
    _hw_occupied_since_ts: float = field(default=0.0, repr=False)
    _inferred_occupied: bool = field(default=False, repr=False)
    _inferred_confirmed: bool = field(default=False, repr=False)
    _inferred_timestamp: float = field(default=0.0, repr=False)
    _green_path: bool = field(default=False, repr=False)
    _green_path_dir: Optional[str] = field(default=None, repr=False)
    _train_name: Optional[str] = field(default=None, repr=False)
    _train_direction: Optional[str] = field(default=None, repr=False)
    _estimated_speed_mph: Optional[float] = field(default=None, repr=False)
    _collision_warning: bool = field(default=False, repr=False)
    _collision_details: str = field(default="", repr=False)
    _is_dimmed: bool = field(default=False, repr=False)
    _out_of_service: bool = field(default=False, repr=False)
    _inference_why: str = field(default="", repr=False)

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        ts = float(parsed_pkt.get("timestamp", time.time()))
        self.update_rssi_from_packet(parsed_pkt)

        # 1. PTC (WIU ID) logic ALWAYS takes strict priority over CTC logic.
        if parsed_pkt.get("protocol") != "atcs" and self._matches_wiu(parsed_pkt.get("_node_id_")):
            self._last_ptc_ts = ts
            self._last_ctc_ts = 0.0
            self._status_source = "ptc"
            self._out_of_service = False
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            for adj_id in (self.common_neighbor, self.normal_neighbor, self.reverse_neighbor):
                if adj_id and hasattr(engine, "elements"):
                    adj_el = engine.elements.get(adj_id)
                    if adj_el and getattr(adj_el, "wiu_id", None) is None:
                        adj_el._last_packet_ts = ts
            rb = self._extract_packet_rules_and_base(parsed_pkt)
            if rb is None:
                return

            pkt_rules, base_bits = rb

            if self.cmd_bit_offset is not None and (base_bits - self.cmd_bit_offset - 2) >= 0:
                turnout_val = (pkt_rules >> (base_bits - self.cmd_bit_offset - 2)) % 4
                self._raw_switch_val = turnout_val
                mapped = TURNOUT_VALUE_MAP.get(turnout_val)
                if mapped is not None:
                    self._state = mapped
                    self._out_of_corr = False
                else:
                    self._out_of_corr = True

            if self.has_occ_bit and self.occ_bit_offset is not None and (base_bits - self.occ_bit_offset - 1) >= 0:
                occup_val = (pkt_rules >> (base_bits - self.occ_bit_offset - 1)) % 2
                self._raw_occ_val = occup_val
                prev_occ = self._hw_occupied
                self._hw_occupied = (occup_val == 1)
                if self._hw_occupied:
                    if not prev_occ:
                        self._hw_occupied_since_ts = ts
                        engine.record_train_sighting(self.id, ts)
                else:
                    self._hw_occupied_since_ts = 0.0
                    if not getattr(self, "_inferred_occupied", False):
                        self._estimated_speed_mph = None
                        self._train_direction = None
                        self._train_name = None
            return

        # 2. Ignore all CTC logic while fresh PTC (WIU ID) data is active for this turnout.
        if self.is_ptc_active(engine, now_ts=ts):
            return

        ctc_hit = self.check_ctc_match(parsed_pkt)
        ctc_int, _ = self._extract_ctc_rules_int_and_width(parsed_pkt)
        cid_match = self._ctc_id_matches_packet(parsed_pkt)

        # Direct 128-bit _ctc_rules_ packet addressed to this turnout by _ctc_id_:
        # Rule evaluates True -> Reversed (_state=1), False -> Normal (_state=0).
        # E.g. 'K11' -> reversed if bit=1 on K packet; '!K11' -> normal if bit=1 on K packet; '11' -> matches K or C.
        if ctc_int is not None and cid_match is True:
            _, ctc_bits = self._extract_ctc_rules_int_and_width(parsed_pkt)
            self._record_ctc_kc_bits(parsed_pkt, ctc_int, ctc_bits)
            primary_eval = self._evaluate_ctc_rule_for_packet(parsed_pkt)
            if self.ctc_rules and primary_eval is None:
                return
            self._last_ctc_ts = ts
            self._status_source = "ctc"
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            if parsed_pkt.get("rssi") is not None:
                self.add_rssi_sample(parsed_pkt["rssi"])
            if primary_eval is not None:
                self._state = 1 if primary_eval else 0
                self._out_of_corr = False
            return

        if parsed_pkt.get("protocol") == "atcs":
            if cid_match is True or (cid_match is None and ctc_hit):
                self._last_ctc_ts = ts
                self._status_source = "ctc"
                self._last_packet_ts = ts
                self._packets_received += 1
                raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
                if raw_hex:
                    self._last_raw_hex = str(raw_hex)
                if parsed_pkt.get("rssi") is not None:
                    self.add_rssi_sample(parsed_pkt["rssi"])
                hints = parsed_pkt.get("atcs_state_hints") if isinstance(parsed_pkt.get("atcs_state_hints"), dict) else {}
                toks = self._extract_ctc_tokens(parsed_pkt)
                sw_hint = str(hints.get("switch") or "").lower()
                if self.ctc_rules:
                    self._state = 1 if ctc_hit else 0
                    self._out_of_corr = False
                elif sw_hint == "reverse" or (not sw_hint and any(t in toks for t in ("k12", "k14", "c12", "c14"))):
                    self._state = 1
                    self._out_of_corr = False
                elif sw_hint == "normal" or (not sw_hint and any(t in toks for t in ("k11", "k13", "c11", "c13"))):
                    self._state = 0
                    self._out_of_corr = False
                if "occupied" in hints:
                    prev_occ = self._hw_occupied
                    self._hw_occupied = bool(hints["occupied"])
                    self._raw_occ_val = 1 if self._hw_occupied else 0
                    if self._hw_occupied:
                        if not prev_occ:
                            self._hw_occupied_since_ts = ts
                            engine.record_train_sighting(self.id, ts)
                    else:
                        self._hw_occupied_since_ts = 0.0
                        if not getattr(self, "_inferred_occupied", False):
                            self._estimated_speed_mph = None
                            self._train_direction = None
                            self._train_name = None

    @property
    def is_occupied(self) -> bool:
        return self._hw_occupied or self._inferred_occupied

    def active_branch_neighbor(self) -> str:
        return self.normal_neighbor if self._state == 0 else self.reverse_neighbor

    def active_branch_dir(self) -> str:
        return self.normal_dir if self._state == 0 else self.reverse_dir

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        if self._collision_warning or self.is_occupied: color = "RED"
        elif self._green_path: color = "GREEN"
        else: color = "WHITE"
        align_str = "STRAIGHT (NORMAL)" if self._state == 0 else "DIVERGING (REVERSE)"
        if self._out_of_corr:
            align_str = f"{TURNOUT_VALUE_DESC.get(self._raw_switch_val, 'UNKNOWN')} (last: {align_str})"
        occ_str = " | OCCUPIED (HW)" if self._hw_occupied else (" | OCCUPIED (INFERRED)" if self._inferred_occupied else (" | GREEN PATH" if self._green_path else ""))
        d.update({
            "state": self._state,
            "alignment": "STRAIGHT" if self._state == 0 else "DIVERGING",
            "raw_switch_val": self._raw_switch_val,
            "switch_desc": TURNOUT_VALUE_DESC.get(self._raw_switch_val, "NO DATA") if self._raw_switch_val is not None else "NO DATA",
            "out_of_correspondence": self._out_of_corr,
            "raw_occ_val": self._raw_occ_val,
            "hw_occupied": self._hw_occupied, "inferred_occupied": self._inferred_occupied,
            "inferred_confirmed": getattr(self, "_inferred_confirmed", False),
            "occupied": self.is_occupied, "green_path": self._green_path, "green_path_dir": self._green_path_dir, "display_color": color,
            "train_name": self._train_name, "train_direction": self._train_direction,
            "estimated_speed_mph": self._estimated_speed_mph, "collision_warning": self._collision_warning,
            "collision_details": self._collision_details, "last_status": f"{align_str}{occ_str}",
            "is_dimmed": getattr(self, "_is_dimmed", False),
            "inference_why": str(getattr(self, "_inference_why", "") or ""),
        })
        return d


@dataclass
class Signal(BaseElement):
    elem_type: str = "signal"
    position: str = "top"
    direction: str = "E"
    protects_element: str = ""
    rear_element: str = ""
    governed_route: Optional[str] = None
    sig_bit_offset: Optional[int] = None
    has_occ_bit: bool = False
    occ_bit_offset: Optional[int] = None
    signal_rules: str = ""
    signal_override: str = ""

    _signal_val: int = field(default=32, repr=False)
    _raw_aspect_str: str = field(default="gray", repr=False)
    _lamp_aspect: str = field(default="gray", repr=False)
    _prev_lamp_aspect: str = field(default="gray", repr=False)
    _last_reported_color: Optional[str] = field(default=None, repr=False)
    _dropped_to_red_ts: Optional[float] = field(default=None, repr=False)
    _hw_occupied: bool = field(default=False, repr=False)
    _inference_why: str = field(default="", repr=False)

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        ts = float(parsed_pkt.get("timestamp", time.time()))
        self.update_rssi_from_packet(parsed_pkt)

        # 1. PTC (WIU ID) logic ALWAYS takes strict priority over CTC logic.
        if parsed_pkt.get("protocol") != "atcs" and self._matches_wiu(parsed_pkt.get("_node_id_")):
            self._last_ptc_ts = ts
            self._last_ctc_ts = 0.0
            self._status_source = "ptc"
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            for adj_id in (self.protects_element, self.rear_element):
                if adj_id and hasattr(engine, "elements"):
                    adj_el = engine.elements.get(adj_id)
                    if adj_el and getattr(adj_el, "wiu_id", None) is None:
                        adj_el._last_packet_ts = ts
            rb = self._extract_packet_rules_and_base(parsed_pkt)
            if rb is None:
                return

            pkt_rules, base_bits = rb
            bit_no = self.sig_bit_offset

            if bit_no is not None and (base_bits - bit_no - 5) >= 0:
                signal_val = (pkt_rules >> (base_bits - bit_no - 5)) % 32
                rule_str = self.signal_rules or self.signal_override or ""
                aspect_str = engine.lookup_signal_aspect(self.wiu_id, signal_val, signal_rules=rule_str)
                resolved_lamp = resolve_signal_lamp_aspect(aspect_str, self.position)

                if resolved_lamp is not None:
                    was_permissive = self.is_permissive
                    self._prev_lamp_aspect = self._lamp_aspect
                    self._signal_val = signal_val
                    self._raw_aspect_str = aspect_str
                    self._lamp_aspect = resolved_lamp.lower()
                    c = self.base_color
                    if c not in ("GRAY", "DARK", "BLACK"):
                        self._last_reported_color = c

                    if was_permissive and self.is_restricted:
                        self._dropped_to_red_ts = ts
                        engine.notify_signal_dropped(self, ts)

            if self.has_occ_bit and self.occ_bit_offset is not None and (base_bits - self.occ_bit_offset - 1) >= 0:
                occup_val = (pkt_rules >> (base_bits - self.occ_bit_offset - 1)) % 2
                self._hw_occupied = (occup_val == 1)
            return

        # 2. Ignore all CTC logic while fresh PTC (WIU ID) data is active for this signal.
        if self.is_ptc_active(engine, now_ts=ts):
            return

        ctc_hit = self.check_ctc_match(parsed_pkt)
        ctc_int, _ = self._extract_ctc_rules_int_and_width(parsed_pkt)
        cid_match = self._ctc_id_matches_packet(parsed_pkt)

        # Direct 128-bit _ctc_rules_ packet addressed to this signal by _ctc_id_:
        # Rule evaluates True -> Green, False -> Red.
        # E.g. 'K32' -> Green if bit=1 on K packet; '!K32' -> Red if bit=1 on K packet; '32' -> matches K or C.
        if ctc_int is not None and cid_match is True:
            _, ctc_bits = self._extract_ctc_rules_int_and_width(parsed_pkt)
            self._record_ctc_kc_bits(parsed_pkt, ctc_int, ctc_bits)
            primary_eval = self._evaluate_ctc_rule_for_packet(parsed_pkt)
            if self.ctc_rules and primary_eval is None:
                return
            self._last_ctc_ts = ts
            self._status_source = "ctc"
            self._last_packet_ts = ts
            self._packets_received += 1
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)
            if parsed_pkt.get("rssi") is not None:
                self.add_rssi_sample(parsed_pkt["rssi"])
            if primary_eval is not None:
                new_lamp = "green" if primary_eval else "red"
                was_perm = self.is_permissive
                self._prev_lamp_aspect = self._lamp_aspect
                self._raw_aspect_str = new_lamp
                self._lamp_aspect = new_lamp
                self._last_reported_color = self.base_color
                if was_perm and self.is_restricted:
                    self._dropped_to_red_ts = ts
                    engine.notify_signal_dropped(self, ts)
            return

        if parsed_pkt.get("protocol") == "atcs":
            if cid_match is True or (cid_match is None and ctc_hit):
                self._last_ctc_ts = ts
                self._status_source = "ctc"
                self._last_packet_ts = ts
                self._packets_received += 1
                raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
                if raw_hex:
                    self._last_raw_hex = str(raw_hex)
                if parsed_pkt.get("rssi") is not None:
                    self.add_rssi_sample(parsed_pkt["rssi"])
                hints = parsed_pkt.get("atcs_state_hints") if isinstance(parsed_pkt.get("atcs_state_hints"), dict) else {}
                new_lamp = None
                if self.ctc_rules:
                    new_lamp = "green" if ctc_hit else "red"
                elif hints.get("signal"):
                    new_lamp = str(hints["signal"]).lower()
                if new_lamp:
                    was_perm = self.is_permissive
                    self._prev_lamp_aspect = self._lamp_aspect
                    self._raw_aspect_str = new_lamp
                    self._lamp_aspect = new_lamp
                    self._last_reported_color = self.base_color
                    if was_perm and self.is_restricted:
                        self._dropped_to_red_ts = ts
                        engine.notify_signal_dropped(self, ts)

    @property
    def is_dark(self) -> bool: return self._lamp_aspect in ("black", "gray", "dark")
    @property
    def is_stop_red(self) -> bool: return self._lamp_aspect in ("red", "red_intermediate")
    @property
    def is_mow_magenta(self) -> bool: return "magenta" in self._lamp_aspect
    @property
    def is_restricted(self) -> bool: return self.is_stop_red or self.is_mow_magenta
    @property
    def is_permissive(self) -> bool: return not self.is_dark and not self.is_restricted
    @property
    def is_flashing(self) -> bool: return self._lamp_aspect.startswith("flashing_")
    @property
    def base_color(self) -> str: return self._lamp_aspect.replace("flashing_", "").replace("_intermediate", "").upper()
    @property
    def last_reported_color(self) -> str: return self._last_reported_color or self.base_color

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        if self.is_dark: status = "DARK"
        elif self.is_stop_red: status = "STOP"
        elif self.is_mow_magenta: status = "MOW_STOP"
        else: status = "GO"
        d.update({
            "signal_val": self._signal_val, "aspect_code": self._signal_val,
            "raw_aspect_str": self._raw_aspect_str, "lamp_aspect": self._lamp_aspect,
            "base_color": self.base_color, "flashing": self.is_flashing,
            "last_reported_color": self.last_reported_color,
            "heads": [self._lamp_aspect.upper()], "status": status, "hw_occupied": self._hw_occupied,
            "last_status": f"{status} ({self._lamp_aspect.upper()} - Code {self._signal_val})",
            "signal_rules": self.signal_rules or self.signal_override,
            "signal_override": self.signal_rules or self.signal_override,
            "inference_why": str(getattr(self, "_inference_why", "") or ""),
        })
        return d


@dataclass
class Crossing(BaseElement):
    monitored_tracks: List[str] = field(default_factory=list)
    dtmf_activate_code: str = ""
    dtmf_deactivate_code: str = ""
    dtmf_channel: Optional[int] = None
    dtmf_hold_timeout_sec: float = 90.0
    _gate_status: str = field(default="OPEN", repr=False)
    _dtmf_active: bool = field(default=False, repr=False)
    _dtmf_activated_ts: float = field(default=0.0, repr=False)
    _last_dtmf_code: str = field(default="", repr=False)
    _last_dtmf_channel: Optional[int] = field(default=None, repr=False)
    _gate_source: str = field(default="", repr=False)

    def __post_init__(self):
        if self.dtmf_channel not in (None, ""):
            try:
                self.dtmf_channel = int(self.dtmf_channel)
            except (ValueError, TypeError):
                self.dtmf_channel = None
        else:
            self.dtmf_channel = None
        try:
            v = float(self.dtmf_hold_timeout_sec)
            self.dtmf_hold_timeout_sec = v if v > 0 else 90.0
        except (ValueError, TypeError):
            self.dtmf_hold_timeout_sec = 90.0
        self.dtmf_activate_code = str(self.dtmf_activate_code or "").strip()
        self.dtmf_deactivate_code = str(self.dtmf_deactivate_code or "").strip()

    @staticmethod
    def _parse_dtmf_codes(raw: str) -> List[str]:
        if not raw:
            return []
        parts = re.split(r"[,;\s]+", str(raw).strip().upper())
        return [p for p in parts if p]

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        proto = str(parsed_pkt.get("protocol") or "").strip().lower()
        if proto not in ("bell", "dtmf"):
            return
        code = str(parsed_pkt.get("dtmf_code") or parsed_pkt.get("code") or "").strip().upper()
        if not code:
            return
        act_codes = self._parse_dtmf_codes(self.dtmf_activate_code)
        deact_codes = self._parse_dtmf_codes(self.dtmf_deactivate_code)
        if not act_codes and not deact_codes:
            return
        pkt_ch_raw = parsed_pkt.get("aar_channel")
        if pkt_ch_raw is None:
            pkt_ch_raw = parsed_pkt.get("channel")
        if pkt_ch_raw is None:
            pkt_ch_raw = parsed_pkt.get("Channel")
        pkt_ch_int: Optional[int] = None
        if pkt_ch_raw is not None:
            try:
                c_v = int(pkt_ch_raw)
                if c_v > 0:
                    pkt_ch_int = c_v
            except (ValueError, TypeError):
                pkt_ch_int = None
        if self.dtmf_channel is not None and pkt_ch_int is not None and pkt_ch_int != int(self.dtmf_channel):
            return

        now_ts = float(parsed_pkt.get("timestamp") or time.time())
        if deact_codes and code in deact_codes:
            self._dtmf_active = False
            self._dtmf_activated_ts = 0.0
            self._last_dtmf_code = code
            self._last_dtmf_channel = pkt_ch_int
            self._packets_received += 1
            self._last_packet_ts = now_ts
            self._last_raw_hex = str(parsed_pkt.get("raw_hex") or parsed_pkt.get("hex") or "")
            self.update_rssi_from_packet(parsed_pkt)
        elif act_codes and code in act_codes:
            self._dtmf_active = True
            self._dtmf_activated_ts = now_ts
            self._last_dtmf_code = code
            self._last_dtmf_channel = pkt_ch_int
            self._packets_received += 1
            self._last_packet_ts = now_ts
            self._last_raw_hex = str(parsed_pkt.get("raw_hex") or parsed_pkt.get("hex") or "")
            self.update_rssi_from_packet(parsed_pkt)

    def evaluate_gate_status(self, occupied_nearby: bool, now: float) -> bool:
        hold_sec = float(self.dtmf_hold_timeout_sec or 90.0)
        if hold_sec <= 0.0:
            hold_sec = 90.0
        if self._dtmf_active and self._dtmf_activated_ts > 0.0 and (now - self._dtmf_activated_ts) >= hold_sec:
            self._dtmf_active = False
        prev_gate = self._gate_status
        is_down = bool(occupied_nearby or self._dtmf_active)
        self._gate_status = "DOWN" if is_down else "OPEN"
        if occupied_nearby and self._dtmf_active:
            self._gate_source = "TRACK+DTMF"
        elif self._dtmf_active:
            self._gate_source = "DTMF"
        elif occupied_nearby:
            self._gate_source = "TRACK"
        else:
            self._gate_source = ""
        if self._gate_status != prev_gate or occupied_nearby or self._dtmf_active:
            self._last_packet_ts = now
        return self._gate_status != prev_gate

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        d["gate_status"] = self._gate_status
        d["dtmf_active"] = bool(self._dtmf_active)
        d["gate_source"] = self._gate_source
        d["last_dtmf_code"] = self._last_dtmf_code
        d["last_dtmf_channel"] = self._last_dtmf_channel
        src_suffix = f" ({self._gate_source})" if self._gate_source else ""
        d["last_status"] = f"GATE {self._gate_status}{src_suffix}"
        return d

@dataclass
class BaseRadio(BaseElement):
    channel: int = 1
    radio_id: Optional[Any] = None
    _packets_relayed: int = field(default=0, repr=False)
    _config_gps: Optional[Tuple[float, float]] = field(default=None, repr=False)
    transmitted_gps: Optional[Tuple[float, float]] = field(default=None, repr=False)
    channels: List[Any] = field(default_factory=list, repr=False)
    channel_details: Dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        if self._config_gps is None and self.gps is not None:
            self._config_gps = tuple(self.gps) if isinstance(self.gps, (list, tuple)) else self.gps
        if self.radio_id is not None:
            if isinstance(self.radio_id, str):
                s_rad = self.radio_id.strip()
                if not s_rad:
                    self.radio_id = None
                elif s_rad.lstrip("-").isdigit() and re.fullmatch(r"-?\d+", s_rad):
                    self.radio_id = int(s_rad)
                else:
                    self.radio_id = s_rad
            else:
                try:
                    self.radio_id = int(self.radio_id)
                except (ValueError, TypeError):
                    s_rad = str(self.radio_id).strip()
                    self.radio_id = s_rad if s_rad else None

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        self.update_rssi_from_packet(parsed_pkt)
        node_id = parsed_pkt.get("_node_id_")
        ch_val = parsed_pkt.get("channel_meta", parsed_pkt.get("Channel"))
        if ch_val is not None and ch_val == self.channel:
            self._packets_relayed += 1

        matched_radio = False
        target_id = self.radio_id if self.radio_id is not None else self.wiu_id
        if target_id is not None and node_id is not None:
            matched_radio = self._wiu_matches(target_id, node_id)
        elif target_id is None:
            if ch_val is not None and ch_val == self.channel:
                matched_radio = True
            elif any(k.startswith("chan_") for k in parsed_pkt):
                matched_radio = True

        if matched_radio:
            self._packets_received += 1
            self._last_packet_ts = parsed_pkt.get("timestamp", time.time())
            raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
            if raw_hex:
                self._last_raw_hex = str(raw_hex)

            # Extract 6 channels defined by chan_n in the base packet dictionary
            chan_entries = []
            for k, v in parsed_pkt.items():
                m = re.match(r"^chan_?(\d+)$", k, re.IGNORECASE)
                if m:
                    chan_entries.append((int(m.group(1)), k, v))

            if chan_entries:
                chan_entries.sort(key=lambda item: item[0])
                self.channels = [item[2] for item in chan_entries[:6]]
                self.channel_details = {item[1]: item[2] for item in chan_entries[:6]}
            elif "channels" in parsed_pkt and isinstance(parsed_pkt["channels"], list):
                self.channels = parsed_pkt["channels"][:6]
                self.channel_details = {f"chan_{i}": v for i, v in enumerate(self.channels)}

            # Extract GPS coordinates defined by lat and lon in base packet dictionary
            lat = parsed_pkt.get("lat")
            if lat is None:
                lat = parsed_pkt.get("latitude")
            lon = parsed_pkt.get("lon")
            if lon is None:
                lon = parsed_pkt.get("longitude")

            if lat is not None and lon is not None:
                try:
                    lat_f = float(lat)
                    lon_f = float(lon)
                    if self._config_gps is None and self.gps is not None and self.transmitted_gps is None:
                        self._config_gps = tuple(self.gps) if isinstance(self.gps, (list, tuple)) else self.gps
                    self.transmitted_gps = (lat_f, lon_f)
                    self.gps = (lat_f, lon_f)
                except (ValueError, TypeError):
                    pass

    def to_config_dict(self) -> dict:
        d = super().to_config_dict()
        if self.transmitted_gps is not None:
            d["gps"] = self._config_gps
        d.pop("channels", None)
        d.pop("channel_details", None)
        d.pop("transmitted_gps", None)
        return d

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict(layout_wiu_ids, rrdata)
        d["radio_id"] = self.radio_id
        d["packets_relayed"] = self._packets_relayed
        if self.transmitted_gps is not None:
            d["gps"] = self.transmitted_gps
            d["transmitted_gps"] = self.transmitted_gps
        d["channels"] = list(self.channels)
        d["channel_details"] = dict(self.channel_details)
        id_str = f" [ID:{self.radio_id}]" if self.radio_id is not None else ""
        d["last_status"] = f"CHANNEL {self.channel} BASE{id_str} ({self._packets_relayed} pkts)"
        return d

@dataclass
class TrackJump(BaseElement):
    letter: str = "A"
    paired_jump_id: str = ""
    direction: str = "E"
    connected_element: str = ""

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        d["last_status"] = f"CONNECTOR [{self.letter}] -> {self.paired_jump_id or 'UNPAIRED'} (Adj: {self.connected_element or 'None'})"
        return d

@dataclass
class DisplayElement(BaseElement):
    extra_info: str = ""
    width: int = 0
    height: int = 0
    watchlist_file: str = ""

    def to_config_dict(self) -> dict:
        d = super().to_config_dict()
        d.pop("watchlist_file", None)
        return d

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict()
        d["last_status"] = f"{self.elem_type.upper()} ({self.label or self.id})"
        return d


@dataclass
class PTCDateTime(BaseElement):
    width: int = 240
    height: int = 50
    last_datetime_str: str = "--- --:--:-- UTC"
    year: Optional[int] = None
    month: Optional[int] = None
    day: Optional[int] = None
    hour: Optional[int] = None
    minute: Optional[int] = None
    second: Optional[int] = None
    last_source_wiu: Optional[Any] = None

    def process_packet(self, parsed_pkt: dict, engine: "DispatcherEngine"):
        self.update_rssi_from_packet(parsed_pkt)
        pkt_type = parsed_pkt.get("_type_")
        is_dt = False
        if pkt_type is not None:
            s_type = str(pkt_type).strip()
            if s_type in ("Date/Time", "Date/Time:", "DateTime", "PTC Date/Time") or s_type.startswith("Date/Time"):
                is_dt = True
            elif pkt_type == 6:
                is_dt = True
        elif any(k in parsed_pkt for k in ("year2", "year")) and all(k in parsed_pkt for k in ("mon", "day", "hh", "mm", "ss")):
            is_dt = True

        if not is_dt:
            return

        target_wiu = getattr(self, "wiu_id", None)
        node_id = parsed_pkt.get("_node_id_")
        if target_wiu is not None and node_id is not None:
            try:
                if int(target_wiu) != int(node_id):
                    return
            except (ValueError, TypeError):
                if str(target_wiu) != str(node_id):
                    return

        year_val = parsed_pkt.get("year2", parsed_pkt.get("year"))
        mon_val = parsed_pkt.get("mon", parsed_pkt.get("month"))
        day_val = parsed_pkt.get("day")
        hh_val = parsed_pkt.get("hh", parsed_pkt.get("hour"))
        mm_val = parsed_pkt.get("mm", parsed_pkt.get("minute"))
        ss_val = parsed_pkt.get("ss", parsed_pkt.get("second"))

        dt_str = ""
        if year_val is not None and mon_val is not None and day_val is not None and hh_val is not None and mm_val is not None and ss_val is not None:
            try:
                y = int(year_val)
                if y < 100:
                    y += 2000
                m = int(mon_val)
                d = int(day_val)
                h = int(hh_val)
                mi = int(mm_val)
                s = int(ss_val)
                dt_str = f"{y:04d}-{m:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d} UTC"
                self.year, self.month, self.day = y, m, d
                self.hour, self.minute, self.second = h, mi, s
            except (ValueError, TypeError):
                pass

        if not dt_str and parsed_pkt.get("_scroll_ptc_"):
            m = re.search(r"(\d{1,2}:\d{2}:\d{2})\s+(\d{1,2}/\d{1,2}/\d{2,4})", str(parsed_pkt["_scroll_ptc_"]))
            if m:
                dt_str = f"{m.group(2)} {m.group(1)} UTC"

        if not dt_str and parsed_pkt.get("datetime"):
            dt_str = str(parsed_pkt["datetime"])

        if dt_str:
            self.last_datetime_str = dt_str

        self._packets_received += 1
        self._last_packet_ts = parsed_pkt.get("timestamp", time.time())
        self.last_source_wiu = node_id
        raw_hex = parsed_pkt.get("raw_hex", parsed_pkt.get("_raw_hex_", ""))
        if raw_hex:
            self._last_raw_hex = str(raw_hex)
        self._active = True

    def to_config_dict(self) -> dict:
        d = super().to_config_dict()
        d["width"] = getattr(self, "width", 240) or 240
        d["height"] = getattr(self, "height", 50) or 50
        return d

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        d = super().to_state_dict(layout_wiu_ids, rrdata)
        d["datetime_str"] = self.last_datetime_str
        d["last_datetime_str"] = self.last_datetime_str
        d["year"] = self.year
        d["month"] = self.month
        d["day"] = self.day
        d["hour"] = self.hour
        d["minute"] = self.minute
        d["second"] = self.second
        d["last_source_wiu"] = self.last_source_wiu
        d["packets_received"] = self._packets_received
        d["last_packet_ts"] = self._last_packet_ts
        d["last_raw_hex"] = getattr(self, "_last_raw_hex", "")
        d["width"] = getattr(self, "width", 240) or 240
        d["height"] = getattr(self, "height", 50) or 50
        d["last_status"] = f"PTC CLOCK: {self.last_datetime_str} ({self._packets_received} pkts)"
        return d

# =====================================================================
# SYSTEM TELEMETRY DISPLAY ELEMENTS
# =====================================================================

class PacketScroller:
    def __init__(self, x: int = 0, y: int = 25, max_len: int = 12, width: int = 580, height: int = 195):
        self.id = "SYS_PACKET_SCROLLER"
        self.elem_type = "packet_scroller"
        self.x, self.y, self.max_len = x, y, max_len
        self.width = int(width) if width and int(width) > 0 else 580
        self.height = int(height) if height and int(height) > 0 else 195
        self.packets: deque = deque(maxlen=max(300, max_len * 20))
        self.start_time: float = time.time()
        self.total_packets: int = 0
        self.packet_times: deque = deque()
        self.channel_totals: Dict[int, int] = {}
        self.channel_times: Dict[int, deque] = {}

    def clear(self):
        self.packets.clear()
        self.packet_times.clear()
        self.channel_totals.clear()
        self.channel_times.clear()
        self.total_packets = 0
        self.start_time = time.time()

    def _prune_old_timestamps(self, now: float):
        while self.packet_times and now - self.packet_times[0] > 60.0:
            self.packet_times.popleft()
        empty_chs = []
        for ch, ch_q in self.channel_times.items():
            while ch_q and now - ch_q[0] > 60.0:
                ch_q.popleft()
            if not ch_q:
                empty_chs.append(ch)
        if empty_chs and len(self.channel_totals) > 64:
            for ch in empty_chs:
                if len(self.channel_totals) <= 64:
                    break
                self.channel_times.pop(ch, None)
                self.channel_totals.pop(ch, None)

    def add_packet(self, parsed_pkt: dict):
        now = float(parsed_pkt.get("timestamp") or time.time())
        scroll_txt = parsed_pkt.get("_scroll_ptc_", "")
        rssi = parsed_pkt.get("rssi", -75.0)
        ch_meta = parsed_pkt.get("channel_meta")
        ch_raw = ch_meta if (ch_meta is not None and ch_meta != 0) else parsed_pkt.get("Channel", ch_meta or 0)
        try:
            ch = int(ch_raw) if ch_raw is not None else 0
        except (ValueError, TypeError):
            ch = 0
        seq = parsed_pkt.get("_sequence_", "-")
        self.total_packets += 1
        self.packet_times.append(now)
        self.channel_totals[ch] = self.channel_totals.get(ch, 0) + 1
        self.channel_times.setdefault(ch, deque()).append(now)
        self._prune_old_timestamps(now)
        self.packets.appendleft(f"[{time.strftime('%H:%M:%S')}] Ch:{ch} Seq:{seq} RSSI:{rssi:.1f}dBm | {scroll_txt}")

    def add_invalid_packet(self, raw_packet: Any, meta: Optional[dict] = None):
        now = time.time()
        meta = meta or {}
        rssi = meta.get("rssi", -75.0)
        ch_raw = meta.get("channel", 0)
        try:
            ch = int(ch_raw) if ch_raw is not None else 0
        except (ValueError, TypeError):
            ch = 0
        if isinstance(raw_packet, (bytes, bytearray)):
            hex_str = bytes(raw_packet).hex().upper()
        elif isinstance(raw_packet, str):
            s = raw_packet.strip()
            hex_str = s.upper() if all(c in "0123456789abcdefABCDEF" for c in s) and s else s.encode("utf-8", errors="ignore").hex().upper()
        else:
            hex_str = str(raw_packet)
        self.total_packets += 1
        self.packet_times.append(now)
        self.channel_totals[ch] = self.channel_totals.get(ch, 0) + 1
        self.channel_times.setdefault(ch, deque()).append(now)
        self._prune_old_timestamps(now)
        self.packets.appendleft(f"[{time.strftime('%H:%M:%S')}] Ch:{ch} RSSI:{rssi:.1f}dBm | INVALID HEX: {hex_str}")

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None) -> dict:
        now = time.time()
        self._prune_old_timestamps(now)
        elapsed_sec = max(0.0, now - self.start_time)
        el_int = int(elapsed_sec)
        elapsed_str = f"{el_int // 3600:02d}:{(el_int % 3600) // 60:02d}:{el_int % 60:02d}"
        channel_stats = {
            str(ch): {
                "total": self.channel_totals[ch],
                "ppm": len(self.channel_times.get(ch, ())),
            }
            for ch in sorted(self.channel_totals.keys())
        }
        return {
            "id": self.id,
            "elem_type": self.elem_type,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "max_len": self.max_len,
            "start_time": self.start_time,
            "elapsed_sec": round(elapsed_sec, 1),
            "elapsed_str": elapsed_str,
            "total_packets": self.total_packets,
            "total_ppm": len(self.packet_times),
            "channel_stats": channel_stats,
            "entries": list(self.packets),
            "packets_received": self.total_packets,
            "last_packet_ts": self.packet_times[-1] if self.packet_times else 0.0,
            "last_status": f"{self.total_packets} pkts ({len(self.packet_times)}/min)",
        }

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


class AddressTable:
    DEFAULT_MAX_AGE_SEC = 1800.0
    DEFAULT_MAX_ENTRIES = 512

    def __init__(
        self,
        x: int = 46,
        y: int = 25,
        max_len: int = 10,
        width: int = 520,
        height: int = 150,
        dedup_ttl: float = 0.4,
        max_age_sec: Optional[float] = None,
        max_entries: Optional[int] = None,
    ):
        self.id = "SYS_ADDRESS_TABLE"
        self.elem_type = "address_table"
        self.x, self.y = x, y
        self.max_len = max_len
        self.width = int(width) if width and int(width) > 0 else 520
        self.height = int(height) if height and int(height) > 0 else 150
        self.wius: Dict[Any, dict] = {}
        self.dedup_ttl: float = max(0.0, float(dedup_ttl))
        self.max_age_sec: float = (
            max(0.0, float(max_age_sec))
            if max_age_sec is not None
            else float(self.DEFAULT_MAX_AGE_SEC)
        )
        self.max_entries: int = (
            max(16, int(max_entries))
            if max_entries is not None
            else int(self.DEFAULT_MAX_ENTRIES)
        )
        self._total_packets: int = 0
        self._last_prune_mono: float = 0.0
        self.layout_wiu_ids: set = set()
        self.layout_ctc_specs: Tuple[str, ...] = ()
        self._sorted_keys_snap: Optional[tuple] = None
        self._sorted_keys_order: List[Any] = []
        self._ctc_match_cache: Dict[Tuple[str, Tuple[str, ...]], bool] = {}

    def clear(self):
        self.wius.clear()
        self._total_packets = 0
        self._sorted_keys_snap = None
        self._sorted_keys_order.clear()
        self._ctc_match_cache.clear()

    @property
    def total_packets(self) -> int:
        if len(self.wius) == 0:
            return 0
        return int(self._total_packets)

    def _is_entry_persistent(self, key: Any, rec: dict, prot: set, ctc_specs: Tuple[str, ...]) -> bool:
        """True for static wayside equipment (switches, tracks, signals) and layout-bound WIU/CTC IDs."""
        if rec.get("_is_wayside"):
            return True
        if prot and (key in prot or str(key) in prot):
            return True
        if rec.get("is_ctc") and ctc_specs:
            raw_name = str(key)
            cache = self._ctc_match_cache
            ckey = (raw_name, ctc_specs)
            hit = cache.get(ckey)
            if hit is None:
                hit = any(ctc_id_matches(spec, raw_name) for spec in ctc_specs)
                if len(cache) > 4096:
                    cache.clear()
                cache[ckey] = hit
            if hit:
                return True
        return False

    def prune_stale(
        self,
        now_mono: Optional[float] = None,
        protected_keys: Optional[set] = None,
        force: bool = False,
        protected_ctc_specs: Tuple[str, ...] = (),
    ) -> int:
        """Expires inactive dynamic IDs while preserving wayside switches, tracks, and signals indefinitely."""
        n_wius = len(self.wius)
        if n_wius == 0:
            return 0
        cur_m = float(now_mono if now_mono is not None else time.monotonic())
        over_cap = n_wius > self.max_entries
        if not force and not over_cap and (cur_m - self._last_prune_mono) < 10.0:
            return 0
        self._last_prune_mono = cur_m

        prot = set(getattr(self, "layout_wiu_ids", ()) or ())
        if protected_keys:
            prot.update(protected_keys)
        specs_raw = protected_ctc_specs if protected_ctc_specs else getattr(self, "layout_ctc_specs", ())
        ctc_specs = tuple(str(s).strip() for s in (specs_raw or ()) if s and str(s).strip())
        removed = 0
        removed_pkts = 0
        max_age = float(getattr(self, "max_age_sec", 0.0) or 0.0)
        if max_age > 0.0:
            stale_keys = [
                k for k, rec in self.wius.items()
                if not self._is_entry_persistent(k, rec, prot, ctc_specs)
                and (cur_m - float(rec.get("_mono_seen", cur_m))) >= max_age
            ]
            for k in stale_keys:
                old = self.wius.pop(k, None)
                if old is not None:
                    removed += 1
                    removed_pkts += int(old.get("packet_count", 0) or 0)

        if len(self.wius) > self.max_entries:
            dynamic_keys = [
                k for k, rec in self.wius.items()
                if not self._is_entry_persistent(k, rec, prot, ctc_specs)
            ]
            # Only cap dynamic entries; wayside switches/tracks/signals remain indefinitely.
            excess = len(self.wius) - self.max_entries
            if dynamic_keys and excess > 0:
                dynamic_keys.sort(key=lambda k: float(self.wius[k].get("_mono_seen", 0.0)))
                for k in dynamic_keys[:excess]:
                    old = self.wius.pop(k, None)
                    if old is not None:
                        removed += 1
                        removed_pkts += int(old.get("packet_count", 0) or 0)

        if removed:
            self._total_packets = max(0, int(self._total_packets) - removed_pkts)
            self._sorted_keys_snap = None
        return removed

    @staticmethod
    def _is_wayside_ctc_packet(ctc_id_str: str, parsed_pkt: dict) -> bool:
        s_low = str(ctc_id_str or "").strip().lower()
        if not s_low or s_low.startswith(("l.", "loco:", "eot", "dpu")):
            return False
        if parsed_pkt.get("_ctc_rules_") is not None or parsed_pkt.get("ctc_rules") is not None:
            return True
        return str(parsed_pkt.get("protocol") or "").strip().lower() == "atcs"

    @staticmethod
    def _is_wayside_wiu_packet(wiu_id: Any, parsed_pkt: dict) -> bool:
        if parsed_pkt.get("_packet_rules_") is not None:
            return True
        try:
            return int(wiu_id) > 0xFFFFFF
        except (ValueError, TypeError):
            return False

    def _record_ctc_entry(
        self,
        ctc_id_str: str,
        parsed_pkt: dict,
        ch: Any,
        rssi_val: float,
        seq: Any,
        now_t: float,
    ):
        """Records or updates a received CTC address entry in the WIU/Address table."""
        if not ctc_id_str:
            return
        now_m = time.monotonic()
        is_ws = self._is_wayside_ctc_packet(ctc_id_str, parsed_pkt)
        if ctc_id_str not in self.wius:
            samples = deque(maxlen=20)
            samples.append(rssi_val)
            avg = round(sum(samples) / len(samples), 1)
            self.wius[ctc_id_str] = {
                "wiu_id": ctc_id_str,
                "ctc_id": ctc_id_str,
                "is_ctc": True,
                "rr_code": "CTC",
                "rr_name": "CTC",
                "channels": {ch},
                "high_watermark_rssi": rssi_val,
                "last_rssi": rssi_val,
                "rssi_samples": samples,
                "avg_rssi": avg,
                "rssi_avg": avg,
                "last_sequence": seq if seq is not None else 0,
                "packet_count": 1,
                "last_seen": parsed_pkt.get("timestamp", now_t),
                "last_seq_time": now_t,
                "_mono_seen": now_m,
                "_is_wayside": is_ws,
            }
        else:
            rec = self.wius[ctc_id_str]
            rec["is_ctc"] = True
            rec["ctc_id"] = ctc_id_str
            rec["rr_code"] = "CTC"
            rec["rr_name"] = "CTC"
            rec["channels"].add(ch)
            rec["last_rssi"] = rssi_val
            if rssi_val > rec.get("high_watermark_rssi", -99.0):
                rec["high_watermark_rssi"] = rssi_val
            if "rssi_samples" not in rec or not isinstance(rec["rssi_samples"], deque):
                rec["rssi_samples"] = deque(maxlen=20)
            rec["rssi_samples"].append(rssi_val)
            rec["avg_rssi"] = round(sum(rec["rssi_samples"]) / len(rec["rssi_samples"]), 1)
            rec["rssi_avg"] = rec["avg_rssi"]
            if seq is not None:
                rec["last_sequence"] = seq
                rec["last_seq_time"] = now_t
            rec["packet_count"] += 1
            rec["last_seen"] = parsed_pkt.get("timestamp", now_t)
            rec["_mono_seen"] = now_m
            if is_ws:
                rec["_is_wayside"] = True
        self._total_packets += 1
        self.prune_stale(now_mono=now_m)

    def check_and_update_sequence(self, parsed_pkt: dict, rrdata: Optional[Dict[str, str]] = None) -> bool:
        wiu_id = parsed_pkt.get("_node_id_")
        pkt_ctc_id = str(parsed_pkt.get("_ctc_id_") or parsed_pkt.get("ctc_id") or "").strip()
        ch_meta = parsed_pkt.get("channel_meta")
        ch = ch_meta if (ch_meta is not None and ch_meta != 0) else parsed_pkt.get("Channel", ch_meta or 0)
        rssi = parsed_pkt.get("rssi", -99.0)
        try:
            rssi_val = float(rssi)
        except (ValueError, TypeError):
            rssi_val = -99.0
        now_t = float(parsed_pkt.get("timestamp") or time.time())
        seq = parsed_pkt.get("_sequence_")
        ctc_seq = seq if seq is not None else parsed_pkt.get("_seq_")

        if wiu_id is None:
            # Record received CTC addresses directly into the WIU/Address table and allow packet through.
            if pkt_ctc_id:
                self._record_ctc_entry(pkt_ctc_id, parsed_pkt, ch, rssi_val, ctc_seq, now_t)
                return True
            if parsed_pkt.get("_ctc_rules_") is not None:
                return True
            if str(parsed_pkt.get("protocol") or "").strip().lower() in ("bell", "dtmf"):
                return True
            if parsed_pkt.get("_emsg_") is not None or parsed_pkt.get("_emp_private_"):
                return True
            return False
        try:
            wiu_id = int(wiu_id)
        except (ValueError, TypeError):
            pass
        ttl = getattr(self, "dedup_ttl", 0.4)
        if wiu_id in self.wius and seq is not None:
            last_seq = self.wius[wiu_id].get("last_sequence")
            last_t = float(self.wius[wiu_id].get("last_seq_time", self.wius[wiu_id].get("last_seen", 0.0)))
            if last_seq is not None:
                seq_int, last_int = int(seq), int(last_seq)
                if ttl > 0.0:
                    if (now_t - last_t) < ttl:
                        if seq_int == last_int: return False
                        if (seq_int - last_int) % 256 >= 128: return False

        if isinstance(wiu_id, int) and wiu_id > 10000000:
            rr_code = str(wiu_id)[1:4] if len(str(wiu_id)) >= 4 else "DEF"
        elif isinstance(wiu_id, str) and wiu_id.isdigit() and int(wiu_id) > 10000000:
            rr_code = str(wiu_id)[1:4] if len(str(wiu_id)) >= 4 else "DEF"
        else: rr_code = "RADIO"

        # Check for _src_Id_ in parsed_pkt
        src_id = None
        for k, v in parsed_pkt.items():
            if str(k).strip().lower() in ("_src_id_", "_src_id", "src_id", "_srcid_"):
                if v is not None and str(v).strip() != "":
                    try:
                        src_id = int(v)
                    except (ValueError, TypeError):
                        src_id = v
                    break

        if src_id is not None and src_id in self.wius and src_id != wiu_id:
            s_rec = self.wius[src_id]
            s_rec["last_rssi"] = rssi_val
            if "rssi_samples" not in s_rec or not isinstance(s_rec["rssi_samples"], deque):
                s_rec["rssi_samples"] = deque(maxlen=20)
            s_rec["rssi_samples"].append(rssi_val)
            s_rec["avg_rssi"] = round(sum(s_rec["rssi_samples"]) / len(s_rec["rssi_samples"]), 1)
            s_rec["rssi_avg"] = s_rec["avg_rssi"]
            if rssi_val > s_rec.get("high_watermark_rssi", -99.0):
                s_rec["high_watermark_rssi"] = rssi_val

        now_m = time.monotonic()
        is_ws_wiu = self._is_wayside_wiu_packet(wiu_id, parsed_pkt)
        if wiu_id not in self.wius:
            samples = deque(maxlen=20)
            samples.append(rssi_val)
            avg = round(sum(samples) / len(samples), 1)
            self.wius[wiu_id] = {
                "wiu_id": wiu_id, "rr_code": rr_code,
                "rr_name": (rrdata or {}).get(rr_code, rr_code),
                "channels": {ch}, "high_watermark_rssi": rssi_val,
                "last_rssi": rssi_val, "rssi_samples": samples,
                "avg_rssi": avg, "rssi_avg": avg,
                "last_sequence": seq, "packet_count": 1,
                "last_seen": parsed_pkt.get("timestamp", now_t),
                "last_seq_time": now_t,
                "_mono_seen": now_m,
                "_is_wayside": is_ws_wiu,
            }
        else:
            rec = self.wius[wiu_id]
            rec["rr_name"] = (rrdata or {}).get(rr_code, rr_code)
            rec["channels"].add(ch)
            rec["last_rssi"] = rssi_val
            if rssi_val > rec.get("high_watermark_rssi", -99.0):
                rec["high_watermark_rssi"] = rssi_val
            if "rssi_samples" not in rec or not isinstance(rec["rssi_samples"], deque):
                rec["rssi_samples"] = deque(maxlen=20)
            rec["rssi_samples"].append(rssi_val)
            rec["avg_rssi"] = round(sum(rec["rssi_samples"]) / len(rec["rssi_samples"]), 1)
            rec["rssi_avg"] = rec["avg_rssi"]
            if seq is not None:
                rec["last_sequence"] = seq
                rec["last_seq_time"] = now_t
            rec["packet_count"] += 1
            rec["last_seen"] = parsed_pkt.get("timestamp", now_t)
            rec["_mono_seen"] = now_m
            if is_ws_wiu:
                rec["_is_wayside"] = True
        self._total_packets += 1
        self.prune_stale(now_mono=now_m)
        if pkt_ctc_id and pkt_ctc_id != str(wiu_id):
            self._record_ctc_entry(pkt_ctc_id, parsed_pkt, ch, rssi_val, ctc_seq, now_t)
        return True

    def to_state_dict(
        self,
        layout_wiu_ids: Optional[set] = None,
        rrdata: Optional[Dict[str, str]] = None,
        layout_wiu_names: Optional[Dict[int, str]] = None,
        element_avg_rssi: Optional[dict] = None,
        layout_ctc_specs: Optional[List[str]] = None,
    ) -> dict:
        serialized = {}
        ctc_specs_tuple = tuple(str(s).strip() for s in (layout_ctc_specs or []) if s and str(s).strip())
        prot_keys = set(layout_wiu_ids or ())
        prot_keys.update(ctc_specs_tuple)
        self.prune_stale(protected_keys=prot_keys, protected_ctc_specs=ctc_specs_tuple)
        keys_snap = tuple(self.wius.keys())
        if keys_snap != getattr(self, "_sorted_keys_snap", None):
            self._sorted_keys_snap = keys_snap
            self._sorted_keys_order = sorted(
                keys_snap,
                key=lambda k: (0, int(k)) if str(k).lstrip("-").isdigit() else (1, str(k)),
                reverse=True,
            )
        ctc_match_cache = getattr(self, "_ctc_match_cache", None)
        if ctc_match_cache is None:
            ctc_match_cache = {}
            self._ctc_match_cache = ctc_match_cache
        elif len(ctc_match_cache) > 4096:
            ctc_match_cache.clear()
        wiu_names = layout_wiu_names or {}
        wiu_id_set = layout_wiu_ids or set()
        rr_map = rrdata or {}
        tot_pkts = 0
        last_ts = 0.0
        for wid in self._sorted_keys_order:
            rec = self.wius.get(wid)
            if rec is None:
                continue
            tot_pkts += rec.get("packet_count", 0)
            rec_ts = rec.get("last_seen", 0.0)
            if rec_ts > last_ts:
                last_ts = rec_ts
            is_ctc = bool(rec.get("is_ctc"))
            if is_ctc:
                wid_int = -1
                raw_name = str(wid)
                disp_name = str(wid)
                ckey = (raw_name, ctc_specs_tuple)
                on_layout = ctc_match_cache.get(ckey)
                if on_layout is None:
                    on_layout = any(ctc_id_matches(spec, raw_name) for spec in ctc_specs_tuple)
                    ctc_match_cache[ckey] = on_layout
            else:
                wid_str = str(wid).strip()
                try:
                    wid_int = int(wid)
                except (ValueError, TypeError):
                    wid_int = -1
                raw_name = (
                    wiu_names.get(wid_int, "")
                    or wiu_names.get(wid_str, "")
                    or wiu_names.get(wid_str.lower(), "")
                    or rec.get("wiu_name", "")
                )
                disp_name = format_wiu_display_name(raw_name, wid)
                on_layout = (
                    (wid_int != -1 and wid_int in wiu_id_set)
                    or (wid_str in wiu_id_set)
                    or (wid_str.lower() in wiu_id_set)
                )
            rec_dict = {k: v for k, v in rec.items() if k != "rssi_samples" and not k.startswith("_")}
            avg_rssi = rec.get("avg_rssi")
            if not is_ctc and element_avg_rssi:
                el_avg = element_avg_rssi.get(
                    wid_int if wid_int != -1 else wid_str,
                    element_avg_rssi.get(wid_str, element_avg_rssi.get(wid_str.lower())),
                )
                if el_avg is not None:
                    avg_rssi = el_avg
            elif avg_rssi is None and "rssi_samples" in rec and rec["rssi_samples"]:
                avg_rssi = round(sum(rec["rssi_samples"]) / len(rec["rssi_samples"]), 1)
            elif avg_rssi is None:
                avg_rssi = rec.get("last_rssi")
            rec_dict["avg_rssi"] = avg_rssi
            rec_dict["rssi_avg"] = avg_rssi
            rec_dict["last_rssi"] = rec.get("last_rssi")
            serialized[str(wid)] = {
                **rec_dict,
                "is_ctc": is_ctc,
                "wiu_name": raw_name,
                "wiu_display_name": disp_name,
                "rr_name": "CTC" if is_ctc else rr_map.get(rec.get("rr_code", "DEF"), rec.get("rr_name", rec.get("rr_code", "DEF"))),
                "on_layout": on_layout,
                "channels": sorted(list(rec["channels"])),
            }
        return {
            "id": self.id, "elem_type": self.elem_type, "x": self.x, "y": self.y,
            "width": self.width, "height": self.height, "max_len": self.max_len,
            "total_unique_wius": len(self.wius),
            "wius": serialized, "packets_received": tot_pkts, "last_packet_ts": last_ts,
            "last_status": f"{len(self.wius)} Active WIUs ({tot_pkts} pkts)",
        }


class ChatPanel:
    """Short encrypted text chat element state manager for DispatcherEngine."""
    def __init__(
        self,
        x: int = 76,
        y: int = 22,
        max_len: int = 12,
        width: int = 460,
        height: int = 220,
    ):
        self.id = "SYS_CHAT"
        self.elem_type = "chat"
        self.x = x
        self.y = y
        self.max_len = max_len
        self.width = width
        self.height = height
        self.messages: deque = deque(maxlen=250)
        self._seen_keys: set = set()
        self._local_seq: int = 0
        self.total_messages: int = 0
        self.last_message_ts: float = 0.0

    def add_message(self, msg: dict) -> Optional[dict]:
        import mosfet_client
        if not isinstance(msg, dict):
            return None
        raw_text = msg.get("text", "")
        clean_text = mosfet_client.sanitize_chat_text(raw_text)
        if not clean_text:
            return None

        sender_id = mosfet_client.sanitize_chat_identity(
            msg.get("sender_identity") or msg.get("identity") or msg.get("sender") or "Anonymous"
        ) or "Anonymous"

        try:
            ts = float(msg.get("timestamp") or time.time())
        except (ValueError, TypeError):
            ts = time.time()

        raw_id = msg.get("msg_id") if msg.get("msg_id") is not None else msg.get("id")
        try:
            msg_id = int(raw_id) if raw_id is not None else 0
        except (ValueError, TypeError):
            msg_id = 0

        if msg_id > 0:
            dedup_key = ("id", msg_id, sender_id, clean_text)
        else:
            dedup_key = ("ts", sender_id, int(ts // 2), clean_text)

        bucket_key = ("bucket", sender_id, int(ts // 2), clean_text)
        if dedup_key in self._seen_keys or (msg_id == 0 and bucket_key in self._seen_keys):
            return None

        self._seen_keys.add(dedup_key)
        self._seen_keys.add(bucket_key)
        if len(self._seen_keys) > 1000:
            # Prune oldest arbitrary half when set grows large
            self._seen_keys = set(list(self._seen_keys)[-500:])

        if msg_id <= 0:
            self._local_seq += 1
            msg_id = self._local_seq
        elif msg_id > self._local_seq:
            self._local_seq = msg_id

        raw_targets = msg.get("target_identities")
        targets: List[str] = []
        if isinstance(raw_targets, list):
            for t in raw_targets:
                ct = mosfet_client.sanitize_chat_identity(t)
                if ct and ct not in targets:
                    targets.append(ct)
        for m in mosfet_client.extract_chat_mentions(clean_text):
            if m not in targets:
                targets.append(m)

        dt_obj = datetime.datetime.fromtimestamp(ts)
        time_str = msg.get("time_str") or dt_obj.strftime("%H:%M:%S")
        date_str = msg.get("date_str") or dt_obj.strftime("%Y-%m-%d %H:%M:%S")

        record = {
            "msg_id": msg_id,
            "timestamp": ts,
            "time_str": str(time_str)[:16],
            "date_str": str(date_str)[:32],
            "sender_identity": sender_id,
            "text": clean_text,
            "target_identities": targets[:16],
        }
        self.messages.append(record)
        self.total_messages += 1
        if ts > self.last_message_ts:
            self.last_message_ts = ts
        return record

    def clear(self):
        self.messages.clear()

    def to_state_dict(self, active_identity: str = "") -> dict:
        msg_list = list(self.messages)
        entries = [
            f"[{m.get('time_str', '')}] {m.get('sender_identity', 'Anon')}: {m.get('text', '')}"
            for m in msg_list
        ]
        return {
            "id": self.id,
            "elem_type": self.elem_type,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "max_len": self.max_len,
            "active_identity": active_identity,
            "messages": msg_list,
            "entries": entries,
            "total_messages": self.total_messages,
            "packets_received": len(msg_list),
            "last_packet_ts": self.last_message_ts,
            "last_status": f"{len(msg_list)} Chat Msg(s)",
        }

# TrainTracker / TrainScroller imported from train_logic

# =====================================================================
# STATIC RULE PARSER INDEXER (O(1) DISPATCH, STRICT CONFIG ORDER)
# =====================================================================

class _RuleParserIndex:
    """Pre-indexes leading byte constraints and minimum byte lengths of PacketParsers.

    Maintains strict configured evaluation order without reordering parsers or
    introducing false negatives before branches, loops, or dynamic-length fields.
    """

    _KEY_MAP = {"n": "name", "t": "type", "it": "item_type", "l": "length", "fmt": "format", "ex": "expected"}
    _TYPE_MAP = {
        "u8": "uint8", "i8": "int8", "u16": "uint16", "i16": "int16",
        "u32": "uint32", "i32": "int32", "u64": "uint64", "i64": "int64",
        "f16": "float16", "f32": "float32", "f64": "float64",
        "k": "skip", "ib": "int_bits", "s": "string", "s0": "string_0", "cl": "calc",
    }
    _BASIC_BITS = {
        "uint8": 8, "int8": 8,
        "uint16": 16, "int16": 16,
        "uint32": 32, "int32": 32,
        "uint64": 64, "int64": 64,
        "float16": 16, "float": 32, "float32": 32, "float64": 64,
    }

    def __init__(self, parsers: List[PacketParser]):
        self.key = (
            len(parsers),
            tuple((id(p), id(getattr(p, "rules", None))) for p in parsers),
        )
        raw_profiles = []
        offset_counts: Dict[int, int] = {}

        for parser_obj in parsers:
            min_len, byte_masks = self._extract_profile(parser_obj)
            raw_profiles.append((parser_obj, min_len, byte_masks))
            for off in byte_masks:
                offset_counts[off] = offset_counts.get(off, 0) + 1

        # Select the single byte offset constrained by the most parsers (>= 2) as O(1) bucket key
        best_offset = None
        best_count = 1
        for off in sorted(offset_counts.keys()):
            cnt = offset_counts[off]
            if cnt > best_count:
                best_count = cnt
                best_offset = off

        self.key_offset: Optional[int] = best_offset
        all_entries = []
        for parser_obj, min_len, byte_masks in raw_profiles:
            ordered_constraints = tuple(
                (off, frozenset(allowed))
                for off, allowed in sorted(byte_masks.items(), key=lambda kv: (len(kv[1]), kv[0]))
            )
            all_entries.append((parser_obj, min_len, ordered_constraints))
        self.all_entries = tuple(all_entries)

        if best_offset is not None:
            buckets = []
            for b in range(256):
                b_entries = []
                for parser_obj, min_len, byte_masks in raw_profiles:
                    allowed_at_key = byte_masks.get(best_offset)
                    if allowed_at_key is not None and b not in allowed_at_key:
                        continue
                    rem = tuple(
                        (off, frozenset(allowed))
                        for off, allowed in sorted(byte_masks.items(), key=lambda kv: (len(kv[1]), kv[0]))
                        if off != best_offset
                    )
                    b_entries.append((parser_obj, min_len, rem))
                buckets.append(tuple(b_entries))
            self.buckets: Optional[Tuple[tuple, ...]] = tuple(buckets)
        else:
            self.buckets = None

    @classmethod
    def _conv_expected_item(cls, val: Any) -> Any:
        if isinstance(val, str) and val.lower().startswith("0x"):
            try:
                return int(val, 16)
            except ValueError:
                return val
        return val

    @classmethod
    def _extract_expected(cls, rule: dict) -> Tuple[bool, Optional[list]]:
        has_ex = "expected" in rule
        has_in = "expected_in" in rule
        if not has_ex and not has_in:
            return False, None
        vals: Optional[list] = None
        if has_ex:
            vals = [cls._conv_expected_item(rule["expected"])]
        if has_in and isinstance(rule["expected_in"], (list, tuple, set)):
            in_vals = [cls._conv_expected_item(v) for v in rule["expected_in"]]
            if vals is None:
                vals = in_vals
            else:
                vals = [v for v in vals if v in in_vals]
        return True, vals

    @classmethod
    def _intersect_mask(cls, byte_masks: Dict[int, set], offset: int, allowed: set):
        if offset in byte_masks:
            byte_masks[offset] = byte_masks[offset].intersection(allowed)
        else:
            byte_masks[offset] = set(allowed)

    @classmethod
    def _extract_profile(cls, parser_obj: Any) -> Tuple[int, Dict[int, set]]:
        rules = getattr(parser_obj, "rules", None)
        if isinstance(rules, dict):
            rules = rules.get("rules", rules.get("rs"))
        if not isinstance(rules, list):
            return 0, {}

        bit_pos = 0
        min_bits = 0
        byte_masks: Dict[int, set] = {}

        for raw_rule in rules:
            if not isinstance(raw_rule, dict):
                break
            rule = {}
            for k, v in raw_rule.items():
                nk = cls._KEY_MAP.get(k, k)
                if nk in ("type", "item_type") and isinstance(v, str):
                    rule[nk] = cls._TYPE_MAP.get(v, v)
                else:
                    rule[nk] = v

            rtype = rule.get("type")
            if rtype in ("section", "end_section", "printf", "cpychk", "calc"):
                continue

            if rtype == "skip":
                length = rule.get("length", 1) if "length" in rule else 1
                if isinstance(length, int) and not isinstance(length, bool) and length >= 0:
                    bit_pos += length * 8
                    if bit_pos > min_bits:
                        min_bits = bit_pos
                    continue
                break

            has_exp, exp_vals = cls._extract_expected(rule)

            if rtype in ("bit", "bool"):
                if has_exp and exp_vals is not None:
                    boff = bit_pos // 8
                    bshift = 7 - (bit_pos % 8)
                    allowed = set()
                    for b in range(256):
                        raw_b = (b >> bshift) & 1
                        cmp_b = bool(raw_b) if rtype == "bool" else raw_b
                        if cmp_b in exp_vals:
                            allowed.add(b)
                    cls._intersect_mask(byte_masks, boff, allowed)
                bit_pos += 1
                if bit_pos > min_bits:
                    min_bits = bit_pos
                continue

            if rtype == "int_bits":
                length = rule.get("length", 0)
                if isinstance(length, int) and not isinstance(length, bool) and length >= 0:
                    if has_exp and exp_vals is not None and length > 0:
                        start_byte = bit_pos // 8
                        end_byte = (bit_pos + length - 1) // 8
                        has_fmt = "format" in rule
                        if start_byte == end_byte:
                            shift = 8 - ((bit_pos % 8) + length)
                            mask = (1 << length) - 1
                            allowed_field_ints = set()
                            for v in range(1 << length):
                                cmp_v = v if has_fmt else f"{v:0{length}b}"
                                if cmp_v in exp_vals:
                                    allowed_field_ints.add(v)
                            allowed_bytes = {
                                b for b in range(256) if ((b >> shift) & mask) in allowed_field_ints
                            }
                            cls._intersect_mask(byte_masks, start_byte, allowed_bytes)
                        elif (bit_pos % 8 == 0) and (length % 8 == 0) and has_fmt and length <= 32:
                            nbytes = length // 8
                            max_val = 1 << length
                            if all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v < max_val for v in exp_vals):
                                per_byte = [set() for _ in range(nbytes)]
                                for v in exp_vals:
                                    for i in range(nbytes):
                                        per_byte[i].add((v >> (8 * (nbytes - 1 - i))) & 0xFF)
                                for i in range(nbytes):
                                    cls._intersect_mask(byte_masks, start_byte + i, per_byte[i])
                    bit_pos += length
                    if bit_pos > min_bits:
                        min_bits = bit_pos
                    continue
                break

            if rtype in cls._BASIC_BITS:
                size_bits = cls._BASIC_BITS[rtype]
                if (bit_pos % 8 == 0) and has_exp and exp_vals is not None:
                    boff = bit_pos // 8
                    if size_bits == 8:
                        signed = (rtype == "int8")
                        allowed = set()
                        for b in range(256):
                            v = (b - 256) if (signed and b >= 128) else b
                            if v in exp_vals:
                                allowed.add(b)
                        cls._intersect_mask(byte_masks, boff, allowed)
                    elif rtype in ("uint16", "uint32"):
                        nbytes = size_bits // 8
                        max_val = 1 << size_bits
                        if all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v < max_val for v in exp_vals):
                            per_byte = [set() for _ in range(nbytes)]
                            for v in exp_vals:
                                for i in range(nbytes):
                                    per_byte[i].add((v >> (8 * (nbytes - 1 - i))) & 0xFF)
                            for i in range(nbytes):
                                cls._intersect_mask(byte_masks, boff + i, per_byte[i])
                bit_pos += size_bits
                if bit_pos > min_bits:
                    min_bits = bit_pos
                continue

            if rtype in ("string", "bcd"):
                length = rule.get("length", 0)
                if isinstance(length, int) and not isinstance(length, bool) and length >= 0:
                    bit_pos += length * 8
                    if bit_pos > min_bits:
                        min_bits = bit_pos
                    continue
                break

            # Variable-length or conditional construct (branch, loop, array, string_0, unknown):
            # stop extending min_bits/constraints to avoid false negatives.
            break

        return (min_bits + 7) // 8, byte_masks

    def parse_first(self, cand: bytes) -> Optional[dict]:
        """Tries matching parsers in exact configured order, skipping statically impossible rules."""
        clen = len(cand)
        if self.buckets is not None and self.key_offset is not None and clen > self.key_offset:
            entries = self.buckets[cand[self.key_offset]]
        else:
            entries = self.all_entries

        for parser_obj, min_len, constraints in entries:
            if clen < min_len:
                continue
            ok = True
            for off, allowed in constraints:
                if cand[off] not in allowed:
                    ok = False
                    break
            if not ok:
                continue
            try:
                res = parser_obj.parse(cand)
                if isinstance(res, dict) and res.get("is_valid"):
                    return dict(res.get("data", res))
            except Exception:
                pass
        return None


# =====================================================================
# CORE DISPATCHER LOGIC ENGINE & TCP LAYOUT SERVER
# =====================================================================

class DispatcherEngine:
    def __init__(
        self,
        config: Optional[dict] = None,
        layout_filepath: Optional[str] = None,
        inferred_timeout_sec: float = 8.0,
        mcast_group: str = "224.1.1.1",
        mcast_port: int = 5007,
        layout_server_port: int = 5008,
        time_scale: float = 360.0,
        packet_cache_size: Optional[int] = None,
        train_logic_interval_sec: float = 7.0,
        dedup_ttl: Optional[float] = None,
        unicast_clients: Optional[List[str]] = None,
    ):
        self.version = VERSION
        self.config = config or {}
        if "engine" in self.config and isinstance(self.config["engine"], dict):
            eng_sub = self.config["engine"]
            if "parsers" in eng_sub and "parsers" not in self.config:
                self.config["parsers"] = eng_sub["parsers"]
            if "connections" in eng_sub and "connections" not in self.config:
                self.config["connections"] = eng_sub["connections"]
        self.quiet: bool = bool(self.config.get("quiet", False))
        self.log_fn = self.config.get("log_fn", None)
        self.banc_layout_name: Optional[str] = None
        self.load_packet_cache_enabled: bool = bool(self.config.get("load_packet_cache", True))
        self.save_packet_cache_enabled: bool = bool(self.config.get("save_packet_cache", True))
        if "config_dir" in self.config and self.config.get("config_dir"):
            self.config_dir = self.config.get("config_dir")
        else:
            cfg_p = self.config.get("config_path")
            if cfg_p:
                abs_cfg_dir = os.path.dirname(os.path.abspath(str(cfg_p)))
                if os.path.basename(abs_cfg_dir).lower() == "config":
                    abs_cfg_dir = os.path.dirname(abs_cfg_dir) or abs_cfg_dir
                self.config_dir = abs_cfg_dir
            else:
                self.config_dir = os.getcwd()
        self._base_config_dir = self.config_dir
        self.inferred_timeout_sec = self.config.get("inferred_timeout_sec", inferred_timeout_sec)
        self.collision_warning_timeout_sec: float = max(1.0, float(self.config.get("collision_warning_timeout_sec", 60.0)))
        self._collision_warning_state: Dict[Tuple[str, str], dict] = {}
        self._prev_collision_elem_ids: Set[str] = set()
        self.train_logic_interval_sec = float(self.config.get("train_logic_interval_sec", train_logic_interval_sec))
        self.last_train_eval_ts: float = 0.0
        self.fast_logic_interval_sec: float = float(self.config.get("fast_logic_interval_sec", 0.15))
        self._explicit_fast_logic_interval: bool = "fast_logic_interval_sec" in self.config
        self._last_fast_logic_ts: float = 0.0
        self.broadcast_min_interval_sec: float = float(self.config.get("broadcast_min_interval_sec", 0.05))
        self._explicit_broadcast_min_interval: bool = "broadcast_min_interval_sec" in self.config
        self._pending_broadcast: bool = False
        self._pending_broadcast_ts: float = 0.0
        self._pending_force_fast: bool = False
        self._pending_special_loco_enrich: bool = False
        self._last_broadcast_wall_ts: float = 0.0
        raw_wiu_exp = self.config.get("wiu_expire_sec", self.config.get("address_table_expire_sec"))
        try:
            self.wiu_expire_sec: float = max(0.0, float(raw_wiu_exp)) if raw_wiu_exp is not None else 1800.0
        except (ValueError, TypeError):
            self.wiu_expire_sec = 1800.0
        raw_at_cap = self.config.get("address_table_max_entries")
        try:
            self.address_table_max_entries: int = max(16, int(raw_at_cap)) if raw_at_cap is not None else 512
        except (ValueError, TypeError):
            self.address_table_max_entries = 512
        self._wiu_pkt_mono: Dict[int, float] = {}
        self._ctc_pkt_mono: Dict[str, float] = {}
        self._ctc_kc_pkt_mono: Dict[Tuple[str, str], float] = {}
        self._tracked_wiu_mono: Dict[str, float] = {}
        self._last_cache_prune_mono: float = 0.0
        self._parser_index_cache: Optional[_RuleParserIndex] = None
        self._dispatch_index: Optional[dict] = None
        self.enable_train_inference: bool = bool(self.config.get("enable_train_inference", True))
        _eng_sec = self.config.get("engine") if isinstance(self.config.get("engine"), dict) else {}
        self.enable_why: bool = bool(self.config.get("enable_why", _eng_sec.get("enable_why", False)))
        self.time_scale = self.config.get("time_scale", time_scale)
        chosen_layout = (
            layout_filepath
            or self.config.get("default_layout")
            or self.config.get("layout", "complex_layout.json")
        )
        self.layout_filepath: str = self._resolve_layout_path(chosen_layout)
        self.layout_filename: str = os.path.basename(self.layout_filepath)

        cfg_dedup = (
            dedup_ttl
            if dedup_ttl is not None
            else self.config.get("dedup_ttl", self.config.get("dedup_window", 0.4))
        )
        try:
            self.dedup_ttl: float = max(0.0, float(cfg_dedup))
        except (ValueError, TypeError):
            self.dedup_ttl = 0.4

        self.parsers: List[PacketParser] = []
        self.reload_parsers()
        self.atcs_decoder = None
        self.dsu_decoder = None
        self.rlc_decoder = None
        self._aux_recent_seen: Dict[Tuple[str, str, int], float] = {}
        try:
            import ApexBOSLatch as _latch_mod
            self.atcs_decoder = _latch_mod.AtcsRulesDecoder(config_dir=self.config_dir)
        except Exception:
            self.atcs_decoder = None
        try:
            import ApexBOSFred as _fred_mod
            self.dsu_decoder = _fred_mod.DsuPacketDecoder(config_dir=self.config_dir)
            self.rlc_decoder = _fred_mod.RlcRulesDecoder(config_dir=self.config_dir)
        except Exception:
            self.dsu_decoder = None
            self.rlc_decoder = None

        self.signal_tables_cache: Dict[str, Dict[int, str]] = {}
        self.rrdata: Dict[str, str] = {}
        self.thanks_text: str = ""
        # Operating mode: False = Simple Monitoring (default, fast packet display & train detection);
        #                 True  = WIU/CTC Detection & Research (collects bit history, correlations, observed trains/signals).
        self.research_mode: bool = bool(self.config.get("research_mode", False))
        self._orig_element_bindings: Dict[str, dict] = {}
        self.confirmed_element_overrides: Dict[str, dict] = {}  # elem_id -> user-applied ground-truth bindings
        self.last_packets_by_wiu: Dict[int, dict] = {}
        self.last_packets_by_ctc: Dict[str, dict] = {}
        self.last_packets_by_ctc_kc: Dict[Tuple[str, str], dict] = {}
        self.ctc_packet_history: Dict[str, deque] = {}
        self._ctc_history_seq: int = 0
        self.wiu_change_history: Dict[int, deque] = {}
        self.wiu_change_timeline: deque = deque(maxlen=120)
        self.wiu_ctc_correlations: Dict[int, Dict[str, dict]] = {}
        self._wiu_research_seq: int = 0
        self._wiu_beacon_seq: int = 0
        self._wiu_corridor_seq: int = 0
        self._layout_bindings_ver: int = 0
        self._wiu_analysis_cache: Dict[Tuple[int, int], Tuple[tuple, dict]] = {}
        self._wiu_sig_scoring_cache: Dict[int, Tuple[tuple, Optional[dict]]] = {}
        self._sig_wiu_pair_cache: Dict[Tuple[str, int], Tuple[tuple, List[dict]]] = {}
        self._compact_sig_table_cache: Dict[int, Tuple[int, Dict[str, str]]] = {}
        self._layout_rr_subdiv_cache: Optional[Tuple[tuple, Tuple[List[Tuple[str, int, str]], List[Tuple[str, int, str]]]]] = None
        self._scored_corrs_cache: Optional[Tuple[tuple, Dict[int, List[dict]]]] = None
        self._corridor_chains_cache: Optional[Tuple[tuple, List[dict]]] = None
        self._standalone_sig_match_key: Optional[tuple] = None
        self._export_ctc_hist_cache: Optional[Tuple[tuple, Dict[str, List[dict]]]] = None
        self._export_wiu_research_cache: Optional[Tuple[tuple, Dict[str, Any]]] = None
        self._ctc_last_bits_by_key: Dict[Tuple[str, str], str] = {}
        self._wiu_research_start_ts: Optional[float] = None
        self._wiu_research_last_ts: float = 0.0
        self._wiu_change_counts: Dict[int, int] = {}
        self._ctc_change_counts: Dict[str, int] = {}
        self._wiu_wave_events: deque = deque(maxlen=400)
        self._wiu_last_wave_ts: Dict[int, float] = {}
        self._wiu_wave_counts: Dict[int, int] = {}
        self.wiu_corridor_edges: Dict[Tuple[int, int], dict] = {}
        self.observed_trains: Dict[str, dict] = {}
        self.standalone_observed_signals: Dict[str, dict] = {}  # signal_id -> standalone observed signal (no train needed)
        self._learned_dir_wiu_trend: Dict[Tuple[Any, Any, str], int] = {}  # (rr_id, sub_id, dir) -> +1/-1
        self._learned_track_wius: Dict[str, int] = {}  # track_id -> confirmed local bungalow WIU ID (RSSI-independent)
        self._next_obs_train_num: int = 1
        self._pinned_research_wiu_ids: List[int] = []   # WIU IDs pinned by Viewer WIU Research Panel
        self._pinned_research_ctc_ids: List[str] = []   # CTC IDs pinned by Viewer CTC Research Panel
        self.elements: Dict[str, BaseElement] = {}
        self._sorted_element_ids: List[str] = []

        self.scroller_enabled = False
        self.address_table_enabled = False
        self.train_scroller_enabled = False
        self.scroller = PacketScroller(x=0, y=22, max_len=10)
        self.address_table = AddressTable(
            x=26,
            y=22,
            dedup_ttl=self.dedup_ttl,
            max_age_sec=self.wiu_expire_sec,
            max_entries=self.address_table_max_entries,
        )
        self.train_scroller = TrainScroller(x=50, y=22, max_len=10)
        self.train_scroller.enable_why = bool(getattr(self, "enable_why", False))
        self.chat_enabled = False
        self.chat_panel = ChatPanel(x=76, y=22, max_len=12, width=460, height=220)
        self.emp_panel_enabled = False
        self.emp_panel = EmpPanel(x=0, y=28, max_len=12, width=640, height=210, config_dir=self.config_dir)
        nested_eng_cfg = self.config.get("engine") if isinstance(self.config.get("engine"), dict) else {}

        def _emp_cfg(key: str, default: Any = None) -> Any:
            if key in self.config:
                return self.config.get(key)
            return nested_eng_cfg.get(key, default)

        tok_only = _emp_cfg("emp_track_only_configured_ids")
        if tok_only is None:
            tok_only = _emp_cfg("emp_track_only_cofigured_ids", True)
        tracked_ids_cfg = _emp_cfg("emp_tracked_message_ids")
        if tracked_ids_cfg is None:
            tracked_ids_cfg = _emp_cfg("emp_tracked_msg_ids")

        self.emp_panel.configure(
            tracking_enabled=_emp_cfg("emp_tracking_enabled", True),
            track_only_configured_ids=tok_only,
            tracked_message_ids=tracked_ids_cfg,
            red_alert_msg_ids=_emp_cfg("emp_red_alert_msg_ids"),
            cyan_msg_ids=_emp_cfg("emp_cyan_msg_ids"),
            blue_alert_msg_ids=_emp_cfg("emp_blue_alert_msg_ids"),
            fade_timeout_sec=_emp_cfg("emp_fade_timeout_sec"),
            expire_timeout_sec=_emp_cfg("emp_expire_timeout_sec"),
        )
        self.special_locos_panel_enabled = False
        self._configured_special_locos_file = _emp_cfg("special_locos_file")
        self.special_loco_tracker = SpecialLocoTracker(
            x=0,
            y=46,
            max_len=10,
            width=640,
            height=200,
            watchlist_path=self._configured_special_locos_file or resolve_global_special_locos_filepath(config_dir=self._base_config_dir),
            config_dir=self._base_config_dir,
            track_in_boards_cfg=bool(_emp_cfg("special_locos_track_in_boards", False)),
            max_packet_history=int(_emp_cfg("special_locos_max_packets", 0) if _emp_cfg("special_locos_max_packets", None) is not None else 0),
            max_location_history=int(_emp_cfg("special_locos_max_locations", 25) or 25),
            history_retention_sec=float(_emp_cfg("special_locos_history_retention_sec", 10800.0) if _emp_cfg("special_locos_history_retention_sec", None) is not None else 10800.0),
        )
        self._chat_lock = threading.Lock()
        self._last_banc_chat_id: int = 0
        self._last_banc_chat_ts: float = 0.0
        conn_cfg = self.config.get("connections", {}) if isinstance(self.config.get("connections"), dict) else {}
        raw_cfg_ident = conn_cfg.get("identity") or self.config.get("identity") or ""
        self.chat_self_identity: str = str(raw_cfg_ident).strip() if str(raw_cfg_ident).strip().lower() not in ("", "auto", "none") else ""
        self.chat_self_name: str = ""
        self.chat_contacts: Dict[str, str] = {}
        self._load_local_chat_identities()

        self.recent_sightings: deque = deque(maxlen=25)
        self.active_collisions: List[dict] = []
        self._last_transmitted_signature: str = ""
        self.transmitted_frames_count: int = 0
        self.suppressed_frames_count: int = 0
        self.last_ingest_status: str = "IDLE"
        self.last_parsed_packet: Optional[dict] = None
        self.last_seen_banc_time: float = 0.0

        self.mcast_group = self.config.get("engine_mcast_group", self.config.get("mcast_group", mcast_group))
        self.mcast_port = int(self.config.get("engine_mcast_port", self.config.get("mcast_port", mcast_port)))
        self._mcast_transfer_id: int = 0
        cfg_clients = self.config.get("unicast_clients", [])
        if isinstance(cfg_clients, str):
            cfg_clients = [c.strip() for c in cfg_clients.split(",") if c.strip()]
        self.unicast_clients: List[str] = list(unicast_clients or cfg_clients or [])
        self._client_subscribers: Dict[str, float] = {}
        self._clients_lock = threading.Lock()
        self._tcp_stream_clients: List[socket.socket] = []
        self._tcp_bin_clients: Dict[socket.socket, dict] = {}
        self._tcp_stream_lock = threading.Lock()
        self._egress_interfaces: List[str] = []
        self._last_egress_if_refresh: float = 0.0

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        except (AttributeError, OSError):
            pass
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1048576)
        except (AttributeError, OSError) as ex:
            print(f"Exception: {ex}")
            raise
        try:
            self.sock.setblocking(False)
        except (AttributeError, OSError):
            pass
        self._server_socket = None
        self._sock_finalizer = weakref.finalize(self, self._finalize_engine_resources, self.sock, None)
        self._sock_lock = threading.Lock()

        self.layout_server_host = self.config.get("layout_server_host", "0.0.0.0")
        self.layout_server_port = int(self.config.get("layout_server_port", layout_server_port))
        self._server_thread: Optional[threading.Thread] = None
        self._server_running: bool = False
        self._server_state_box: List[Any] = [False, None]

        # In-memory RAM packet history cache (default 1000, loaded from configuration if present)
        cfg_cache_size = (
            packet_cache_size
            or self.config.get("packet_cache_size")
            or self.config.get("packet_history_limit")
            or self.config.get("packet_cache_limit")
            or 1000
        )
        try:
            self.packet_cache_size: int = max(1, int(cfg_cache_size))
        except (ValueError, TypeError):
            self.packet_cache_size = 1000

        self.packet_cache: deque = deque(maxlen=self.packet_cache_size)
        self.packet_history = self.packet_cache
        self.last_raw_hex: str = ""
        self.raw_packet_logging: bool = False
        self.raw_log_filepath: str = os.path.join(tempfile.gettempdir(), "apexbos_raw_packets.log")
        self.raw_log_count: int = 0
        self._running: bool = True

        # Saved packets with _save_ in dictionary to temporary storage
        self.saved_packets_dir: str = self.config.get("saved_packets_dir", tempfile.gettempdir())
        self.saved_packet_extension: str = self.config.get("saved_packet_extension", "")
        self.saved_packets_count: int = 0
        self.last_saved_packet_file: Optional[str] = None
        self.saved_packets_files: List[str] = []

        self.quiet: bool = bool(self.config.get("quiet", False))
        self.log_fn = self.config.get("log_fn", None)
        self.banc_layout_name: Optional[str] = None

        # WIU Metadata Tracking (for ApexBOSBanc sync)
        self._wiu_sync_lock = threading.Lock()
        self._tracked_wius: Dict[str, dict] = {}
        self._dirty_wiu_ids: set = set()
        self._wiu_last_report_ts: Dict[str, float] = {}

        # Non-blocking ID->Name local SQLite WAL registry (lazy background flush only on new/changed names)
        _explicit_db_path = self.config.get("id_name_db_path")
        self.id_name_db_enabled: bool = bool(
            self.config.get("id_name_db_enabled", bool(_explicit_db_path) or self.save_packet_cache_enabled)
        )
        self._id_name_db_path: str = os.path.abspath(
            str(_explicit_db_path)
            if _explicit_db_path
            else os.path.join(self._base_config_dir or os.getcwd(), "config", "id_names.db")
        )
        self._id_name_db = _id_name_db.IdNameDatabase(self._id_name_db_path) if (_id_name_db is not None and self.id_name_db_enabled) else None
        self._id_name_lock = threading.Lock()
        self._id_name_seen: Dict[str, Tuple[str, int]] = {}
        self._id_name_pending: Dict[str, Tuple[str, str, str, str]] = {}
        self._id_name_last_flush_mono: float = time.monotonic()
        try:
            self._id_name_flush_interval_sec: float = max(1.0, float(self.config.get("id_name_flush_interval_sec", 30.0)))
        except (ValueError, TypeError):
            self._id_name_flush_interval_sec = 30.0
        self._id_name_flush_thread: Optional[threading.Thread] = None

        # Register exit handler via weakref so shutdown()/GC do not retain closed test engines
        self._atexit_cb = None
        if self.save_packet_cache_enabled:
            eng_ref = weakref.ref(self)

            def _exit_save_cache():
                inst = eng_ref()
                if inst is not None:
                    inst._on_process_exit()

            self._atexit_cb = _exit_save_cache
            atexit.register(self._atexit_cb)

        if self.layout_filepath and os.path.exists(self.layout_filepath):
            self.load_layout(self.layout_filepath)
        elif self.load_packet_cache_enabled:
            self.load_packet_cache_from_temp(self.layout_filepath)

        if self.config.get("start_layout_server", True):
            self.start_layout_server()

    def _resolve_layout_path(self, layout_file: Optional[str]) -> str:
        if not layout_file:
            return ""
        if os.path.exists(layout_file):
            return os.path.abspath(layout_file)

        script_dir = os.path.dirname(os.path.abspath(__file__))
        fname = os.path.basename(layout_file)
        candidates = [
            os.path.join(script_dir, layout_file),
            os.path.join(script_dir, "layouts", fname),
            os.path.join(script_dir, "config", fname),
            os.path.join(script_dir, fname),
        ]
        if hasattr(self, "config_dir") and self.config_dir:
            candidates.extend([
                os.path.join(self.config_dir, layout_file),
                os.path.join(self.config_dir, "layouts", fname),
                os.path.join(self.config_dir, "config", fname),
                os.path.join(self.config_dir, fname),
            ])
        cfg_path = self.config.get("config_path") if hasattr(self, "config") and isinstance(self.config, dict) else None
        if cfg_path:
            p_dir = os.path.dirname(os.path.abspath(cfg_path))
            candidates.extend([
                os.path.join(p_dir, layout_file),
                os.path.join(p_dir, "layouts", fname),
                os.path.join(p_dir, "config", fname),
                os.path.join(p_dir, fname),
            ])
        candidates.extend([
            os.path.join(os.getcwd(), layout_file),
            os.path.join(os.getcwd(), "layouts", fname),
            os.path.join(os.getcwd(), "config", fname),
            os.path.join(os.getcwd(), fname),
        ])

        for cand in candidates:
            if os.path.exists(cand):
                return os.path.abspath(cand)

        return os.path.abspath(os.path.join(script_dir, layout_file))

    def _engine_log(self, level: str, msg: str):
        if self.log_fn:
            try:
                self.log_fn(level, msg)
                return
            except Exception:
                pass
        if not self.quiet:
            print(f"[{level}] {msg}" if not msg.startswith("[") else msg, flush=True)

    def reload_parsers(self):
        msg = ""
        cfgFile = self.config.get("config_path")
        msg = f"| {cfgFile}"
        cfg = []
        if cfgFile is not None and os.path.exists(cfgFile):
            with open(cfgFile, "r", encoding="utf-8") as f: cfg = json.load(f)
            if isinstance(cfg, dict):
                eng_sub = cfg.get("engine", {}) if isinstance(cfg.get("engine"), dict) else {}
                if "parsers" in eng_sub:
                    self.config["parsers"] = eng_sub["parsers"]
                    msg = f"| cfg file: {cfgFile} (engine.parsers) |"
                elif "parsers" in cfg:
                    self.config["parsers"] = cfg["parsers"]
                    msg = f"| cfg file: {cfgFile} |"
        self.parsers.clear()
        search_dirs = [self.config_dir, os.getcwd(), os.path.join(os.getcwd(), "config")]
        for rule_entry in self.config.get("parsers", []):
            if isinstance(rule_entry, (dict, list)):
                self.parsers.append(PacketParser(rule_entry))
            elif isinstance(rule_entry, str):
                candidates = [rule_entry] if os.path.isabs(rule_entry) else [os.path.join(d, rule_entry) for d in search_dirs]
                for rule_path in candidates:
                    if os.path.exists(rule_path):
                        try:
                            with open(rule_path, "r", encoding="utf-8") as f:
                                rules_obj = json.load(f)
                            self.parsers.append(PacketParser(rules_obj))
                            break
                        except Exception:
                            pass
        self.signal_tables_cache = {}
        self._parser_index_cache = None
        self._load_auxiliary_files()
        return msg

    def reload_all_lookups(self) -> str:
        """Reload parsers, rrdata, thanks.txt, signal tables, ATCS/RLC rules, and re-evaluate the layout state."""
        msg = self.reload_parsers()
        if getattr(self, "atcs_decoder", None) is not None:
            try:
                self.atcs_decoder.reload(force=True)
            except Exception:
                pass
        if getattr(self, "dsu_decoder", None) is not None:
            try:
                self.dsu_decoder.reload(force=True)
            except Exception:
                pass
        if getattr(self, "rlc_decoder", None) is not None:
            try:
                self.rlc_decoder.reload(force=True)
            except Exception:
                pass
        n_sig = 0
        for d in [self.config_dir, os.getcwd(), os.path.join(os.getcwd(), "config")]:
            try:
                n_sig += len([fn for fn in os.listdir(d) if fn.startswith("signals_") and fn.endswith(".json")])
            except OSError:
                pass
        # Re-apply last known packets so signal aspects / turnouts use the fresh lookups
        for pkt in list(self.last_packets_by_wiu.values()):
            for el in self.elements.values():
                if getattr(el, "wiu_id", None) == pkt.get("_node_id_"):
                    try:
                        el.process_packet(pkt, self)
                    except Exception:
                        pass
        self._evaluate_system_logic(time.time())
        if hasattr(self, "special_loco_tracker"):
            try:
                g_dir = getattr(self, "_base_config_dir", None) or os.getcwd()
                g_wf = getattr(self, "_configured_special_locos_file", None) or resolve_global_special_locos_filepath(config_dir=g_dir)
                self.special_loco_tracker.reload(g_wf, config_dir=g_dir)
                self.special_loco_tracker.index_layout_elements(self.elements)
                if self.special_loco_tracker.enabled:
                    self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
            except Exception:
                pass
        self.broadcast_state(self.get_render_state())
        return f"{len(self.parsers)} parser(s), {len(self.rrdata)} railroad(s), {n_sig} signal table file(s), {msg}"

    def _load_auxiliary_files(self):
        script_dir = os.path.dirname(os.path.abspath(__file__))
        search_dirs = [
            self.config_dir,
            os.getcwd(),
            os.path.join(os.getcwd(), "config"),
            script_dir,
            os.path.join(script_dir, "config"),
        ]
        self.rrdata = {}
        for d in search_dirs:
            rr_path = os.path.join(d, "rrdata.json")
            if os.path.exists(rr_path):
                try:
                    with open(rr_path, "r", encoding="utf-8") as f:
                        raw_rr = json.load(f)
                        if isinstance(raw_rr, dict):
                            self.rrdata = {str(k): str(v) for k, v in raw_rr.items()}
                    break
                except Exception:
                    pass
        self.thanks_text = ""
        for d in search_dirs:
            th_path = os.path.join(d, "thanks.txt")
            if os.path.exists(th_path):
                try:
                    with open(th_path, "r", encoding="utf-8") as f:
                        self.thanks_text = f.read().strip()
                    break
                except Exception:
                    pass

    def _discover_egress_interfaces(self) -> List[str]:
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
        for probe_dest in [("8.8.8.8", 80), ("1.1.1.1", 80), ("192.168.1.1", 80), ("10.0.0.1", 80)]:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.connect(probe_dest)
                    pip = probe.getsockname()[0]
                    if pip and not pip.startswith("127.") and pip not in ips:
                        ips.append(pip)
            except Exception:
                pass
        return ips

    def get_egress_interfaces(self) -> List[str]:
        now = time.time()
        if (now - self._last_egress_if_refresh) > 30.0 or not self._egress_interfaces:
            self._egress_interfaces = self._discover_egress_interfaces()
            self._last_egress_if_refresh = now
        return self._egress_interfaces

    def register_client_subscriber(self, client_ip: str):
        if not client_ip or client_ip in ("127.0.0.1", "localhost", "0.0.0.0"):
            return
        with self._clients_lock:
            is_new = client_ip not in self._client_subscribers
            self._client_subscribers[client_ip] = time.time()
        if is_new:
            self._engine_log("INFO", f"Registered remote client subscriber for state updates: {client_ip}:{self.mcast_port}")

    def unregister_client_subscriber(self, client_ip: str):
        if not client_ip:
            return
        with self._clients_lock:
            if client_ip in self._client_subscribers:
                del self._client_subscribers[client_ip]
                self._engine_log("INFO", f"Unregistered remote client subscriber: {client_ip}")

    @staticmethod
    def _finalize_engine_resources(udp_sock, srv_box):
        if udp_sock is not None:
            try:
                udp_sock.close()
            except OSError:
                pass
        if isinstance(srv_box, list) and len(srv_box) >= 2:
            srv_box[0] = False
            srv = srv_box[1]
            srv_box[1] = None
            if srv is not None:
                try:
                    srv.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    srv.close()
                except OSError:
                    pass

    def start_layout_server(self):
        if self._server_running:
            return
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((self.layout_server_host, self.layout_server_port))
            srv.listen(10)
            srv.settimeout(0.5)
            self.layout_server_port = int(srv.getsockname()[1])
        except OSError as exc:
            self._engine_log("WARN", f"Layout TCP server on port {self.layout_server_port} could not bind: {exc}")
            try:
                srv.close()
            except OSError:
                pass
            return
        self._server_socket = srv
        self._server_running = True
        self._server_state_box = [True, srv]
        if getattr(self, "_sock_finalizer", None) is not None and self._sock_finalizer.alive:
            try:
                self._sock_finalizer.detach()
            except Exception:
                pass
        self._sock_finalizer = weakref.finalize(
            self, self._finalize_engine_resources, self.sock, self._server_state_box
        )
        self._server_thread = threading.Thread(
            target=self._layout_server_worker,
            args=(weakref.ref(self), self._server_state_box, srv),
            daemon=True,
        )
        self._server_thread.start()

    @staticmethod
    def _layout_server_worker(engine_ref, state_box, srv):
        try:
            while state_box[0]:
                eng = engine_ref()
                if eng is None or not eng._server_running:
                    break
                del eng
                try:
                    conn, client_addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                eng = engine_ref()
                if eng is None or not eng._server_running:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    break
                threading.Thread(
                    target=eng._handle_layout_client,
                    args=(conn, client_addr),
                    daemon=True,
                ).start()
                del eng
        finally:
            state_box[0] = False
            try:
                srv.close()
            except OSError:
                pass
            eng = engine_ref()
            if eng is not None and getattr(eng, "_server_socket", None) is srv:
                eng._server_socket = None

    def _layout_server_loop(self, srv=None):
        if srv is None:
            srv = getattr(self, "_server_socket", None)
        if srv is None:
            return
        try:
            while self._server_running:
                try:
                    conn, client_addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=self._handle_layout_client,
                    args=(conn, client_addr),
                    daemon=True,
                ).start()
        finally:
            try:
                srv.close()
            except OSError:
                pass
            if getattr(self, "_server_socket", None) is srv:
                self._server_socket = None

    def _handle_layout_client(self, conn: socket.socket, client_addr: Tuple[str, int]):
        client_ip = client_addr[0] if client_addr else None
        if client_ip:
            self.register_client_subscriber(client_ip)
        try:
            conn.settimeout(3.0)
            req_bytes = conn.recv(4096)
            if req_bytes.startswith(b"LOAD_LAYOUT_DATA "):
                while b"\n" not in req_bytes and len(req_bytes) < 10 * 1024 * 1024:
                    more = conn.recv(65536)
                    if not more:
                        break
                    req_bytes += more
            req_raw = req_bytes.decode("utf-8", errors="ignore").strip()
            if not req_raw:
                try: conn.close()
                except OSError: pass
                return

            if req_raw.startswith("STREAM_STATE") or req_raw.startswith("SUBSCRIBE_STREAM"):
                is_bin_stream = "BIN" in req_raw.split()
                if client_ip:
                    self.register_client_subscriber(client_ip)
                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except (AttributeError, OSError):
                    pass
                conn.settimeout(5.0)
                # Build initial frame before acquiring _tcp_stream_lock, then send and register atomically
                # so no broadcast immediately after snapshot receipt can miss this client.
                try:
                    state = self.get_render_state()
                    raw_json = json.dumps(state, separators=(",", ":")).encode("utf-8")
                    if lz4_frame is not None:
                        compressed = lz4_frame.compress(raw_json)
                        magic = CHUNK_MAGIC_LZ4
                    else:
                        compressed = zlib.compress(raw_json, level=1)
                        magic = CHUNK_MAGIC_ZLIB
                    hdr = struct.pack("!I4s", len(compressed), magic)
                    init_frame = hdr + compressed
                except Exception:
                    try: conn.close()
                    except OSError: pass
                    return

                with self._tcp_stream_lock:
                    try:
                        conn.sendall(init_frame)
                    except Exception:
                        try: conn.close()
                        except OSError: pass
                        return
                    self._tcp_stream_clients.append(conn)
                    if is_bin_stream:
                        self._tcp_bin_clients[conn] = state

                self._engine_log("INFO", f"Active real-time TCP {'binary-delta ' if is_bin_stream else ''}state stream connected for {client_ip}:{client_addr[1]}")
                # Monitor client disconnect via select without calling recv() while no data is ready
                try:
                    while self._server_running:
                        r, _, _ = select.select([conn], [], [], 2.0)
                        if r:
                            data = conn.recv(1024)
                            if not data:
                                break
                except Exception:
                    pass
                finally:
                    with self._tcp_stream_lock:
                        if conn in self._tcp_stream_clients:
                            self._tcp_stream_clients.remove(conn)
                        if conn in self._tcp_bin_clients:
                            del self._tcp_bin_clients[conn]
                    try:
                        conn.close()
                    except OSError:
                        pass
                return

            with conn:
                try:
                    if req_raw.startswith("SUBSCRIBE") or req_raw.startswith("HEARTBEAT") or req_raw.startswith("PING"):
                        if client_ip:
                            self.register_client_subscriber(client_ip)
                        payload = {
                            "ok": True,
                            "registered": client_ip,
                            "mcast_group": self.mcast_group,
                            "mcast_port": self.mcast_port,
                            "current_state": self.get_render_state(),
                        }
                    elif req_raw.startswith("UNSUBSCRIBE"):
                        if client_ip:
                            self.unregister_client_subscriber(client_ip)
                        payload = {"ok": True, "unsubscribed": client_ip}
                    elif req_raw.startswith("SET_TEMP_OVERRIDE "):
                        try:
                            ovr_data = json.loads(req_raw[len("SET_TEMP_OVERRIDE "):].strip())
                            self.apply_temp_override(ovr_data)
                            payload = {"ok": True, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("REVERT_TEMP_OVERRIDE "):
                        try:
                            rev_data = json.loads(req_raw[len("REVERT_TEMP_OVERRIDE "):].strip())
                            self.revert_temp_override(rev_data.get("id"))
                            payload = {"ok": True, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("CLEAR_APPLIED_BINDING "):
                        try:
                            clr_data = json.loads(req_raw[len("CLEAR_APPLIED_BINDING "):].strip())
                            res_c = self.clear_applied_binding(
                                clr_data.get("id"),
                                scope=str(clr_data.get("scope") or "all"),
                            )
                            payload = {"ok": bool(res_c.get("ok")), "result": res_c, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("RESET_DISCOVERY") or req_raw.startswith("START_OVER"):
                        try:
                            res_r = self.reset_research_and_revert_layout()
                            payload = {"ok": True, "result": res_r, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("SET_RESEARCH_MODE"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg = parts[1].strip().lower() if len(parts) > 1 else ""
                            if arg in ("1", "true", "on", "yes", "research"):
                                enabled = True
                            elif arg in ("0", "false", "off", "no", "monitor", "simple"):
                                enabled = False
                            else:
                                enabled = not bool(getattr(self, "research_mode", False))
                            self.set_research_mode(enabled)
                            payload = {"ok": True, "research_mode": self.research_mode, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("EXPORT_WIU_DISCOVERY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            target_f = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
                            exp_res = self.export_wiu_discovery(target_f)
                            payload = {"ok": True, **exp_res}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw == "GET_ID_NAMES":
                        try:
                            payload = {"ok": True, "names": self.get_known_id_names_map()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("SAVE_PACKET_HISTORY") or req_raw.startswith("SAVE_HISTORY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            target_f = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
                            saved_path = self.save_packet_history(target_f)
                            payload = {"ok": True, "saved_path": saved_path, "packet_count": len(self.packet_cache)}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("TOGGLE_RAW_LOGGING") or req_raw.startswith("TOGGLE_RAW_PACKET_LOGGING"):
                        is_on = self.toggle_raw_packet_logging()
                        payload = {
                            "ok": True,
                            "raw_packet_logging": is_on,
                            "raw_log_filepath": self.raw_log_filepath,
                            "raw_log_count": self.raw_log_count,
                            "current_state": self.get_render_state(),
                        }
                    elif req_raw.startswith("SET_RAW_LOGGING"):
                        parts = req_raw.split(maxsplit=1)
                        flag = True if len(parts) > 1 and parts[1].strip().upper() in ("1", "TRUE", "ON") else False
                        is_on = self.toggle_raw_packet_logging(enabled=flag)
                        payload = {
                            "ok": True,
                            "raw_packet_logging": is_on,
                            "raw_log_filepath": self.raw_log_filepath,
                            "raw_log_count": self.raw_log_count,
                            "current_state": self.get_render_state(),
                        }
                    elif req_raw.startswith("ASSIGN_TRAIN_INFO") or req_raw.startswith("SET_TRAIN_INFO"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.assign_train_info(data)
                            payload = {"ok": True, "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("DELETE_TRAIN") or req_raw.startswith("REMOVE_TRAIN"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            t_arg = parts[1].strip() if len(parts) > 1 else ""
                            if t_arg.startswith("{"):
                                p_data = json.loads(t_arg)
                                t_key = p_data.get("train_key") or p_data.get("train_name")
                            else:
                                t_key = t_arg
                            res = self.delete_train(t_key)
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("ADD_OBSERVED_TRAIN"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.add_observed_train(
                                name=str(data.get("name") or "").strip(),
                                track_id=str(data.get("track_id") or "").strip(),
                                direction=str(data.get("direction") or "E").strip().upper(),
                            )
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("REMOVE_OBSERVED_TRAIN"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            o_arg = parts[1].strip() if len(parts) > 1 else ""
                            if o_arg.startswith("{"):
                                o_key = json.loads(o_arg).get("obs_id", "")
                            else:
                                o_key = o_arg
                            res = self.remove_observed_train(o_key)
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("UPDATE_OBSERVED_TRAIN"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.update_observed_train_location(
                                obs_id=str(data.get("obs_id") or "").strip(),
                                track_id=str(data.get("track_id") or "").strip(),
                                direction=data.get("direction"),
                                name=data.get("name"),
                            )
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("DISCARD_OBSERVED_CORRIDOR"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.discard_observed_train_corridor(
                                obs_id=str(data.get("obs_id") or "").strip(),
                                rr_name=str(data.get("rr_name") or "").strip(),
                                rr_id=data.get("rr_id"),
                                subdiv_id=data.get("subdiv_id"),
                                branch_elem_id=data.get("branch_elem_id"),
                            )
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("UPDATE_OBSERVED_SIGNAL"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.record_observed_train_signal(
                                obs_id=str(data.get("obs_id") or "").strip(),
                                signal_id=str(data.get("signal_id") or "").strip(),
                                heads=data.get("heads"),
                                num_heads=data.get("num_heads"),
                                now_ts=data.get("ts"),
                                aspect=data.get("aspect"),
                                position=data.get("position"),
                            )
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("REMOVE_OBSERVED_SIGNAL"):
                        try:
                            body = req_raw.split(maxsplit=1)[1].strip()
                            data = json.loads(body)
                            res = self.remove_observed_train_signal(
                                obs_id=str(data.get("obs_id") or "").strip(),
                                signal_id=str(data.get("signal_id") or "").strip(),
                            )
                            payload = {"ok": res.get("ok", False), "result": res, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("PIN_RESEARCH_WIU"):
                        try:
                            wid_s = req_raw.split(maxsplit=1)[1].strip()
                            wid_i = int(wid_s)
                            if wid_i in self._pinned_research_wiu_ids:
                                self._pinned_research_wiu_ids.remove(wid_i)
                            self._pinned_research_wiu_ids.append(wid_i)
                            if len(self._pinned_research_wiu_ids) > 64:
                                del self._pinned_research_wiu_ids[:-64]
                            self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
                            payload = {"ok": True, "pinned_wiu_id": wid_i, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("PIN_RESEARCH_CTC"):
                        try:
                            cid_s = req_raw.split(maxsplit=1)[1].strip()
                            if cid_s:
                                cid_l = cid_s.lower()
                                if cid_l in self._pinned_research_ctc_ids:
                                    self._pinned_research_ctc_ids.remove(cid_l)
                                self._pinned_research_ctc_ids.append(cid_l)
                                if len(self._pinned_research_ctc_ids) > 64:
                                    del self._pinned_research_ctc_ids[:-64]
                                self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
                            payload = {"ok": True, "pinned_ctc_id": cid_s, "current_state": self.get_render_state()}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("GET_SAVED_PACKETS") or req_raw.startswith("GET_SAVED_PACKET_FILES"):
                        payload = {
                            "ok": True,
                            "saved_packets_count": getattr(self, "saved_packets_count", 0),
                            "last_saved_packet_file": getattr(self, "last_saved_packet_file", None),
                            "saved_packets_files": list(getattr(self, "saved_packets_files", [])),
                        }
                    elif req_raw.startswith("GET_PACKET_HISTORY") or req_raw.startswith("GET_PACKET_CACHE"):
                        payload = {
                            "ok": True,
                            "packet_count": len(self.packet_cache),
                            "packet_cache_size": self.packet_cache_size,
                            "packets": list(self.packet_cache),
                        }
                    elif req_raw.startswith("GET_EMP_HISTORY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("conv_key") or "")
                                except Exception:
                                    pass
                            payload = self.emp_panel.get_conversation_history(arg_s)
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "entries": []}
                    elif req_raw.startswith("GET_LOCO_EMP_HISTORY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            extra_ids = []
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("loco_id") or j_arg.get("key") or "")
                                    extra_ids = [
                                        v for v in (
                                            j_arg.get("loco_raw"),
                                            j_arg.get("ptc_id"),
                                            j_arg.get("assigned_id"),
                                        )
                                        if v
                                    ]
                                except Exception:
                                    pass
                            payload = self.emp_panel.get_loco_history(arg_s, extra_ids=extra_ids)
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "entries": []}
                    elif req_raw.startswith("GET_SPECIAL_LOCO_HISTORY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("key") or "")
                                except Exception:
                                    pass
                            payload = self.special_loco_tracker.get_history(arg_s)
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "packets": [], "locations": []}
                    elif req_raw.startswith("GET_TRAIN_PATH_HISTORY"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("train_key") or j_arg.get("key") or "")
                                except Exception:
                                    pass
                            payload = self.train_scroller.get_train_signal_history(arg_s)
                            if payload.get("ok"):
                                for ent in payload.get("entries", []):
                                    sid = str(ent.get("signal_id") or "")
                                    sig_el = self.elements.get(sid) if sid else None
                                    if sig_el is not None:
                                        if not ent.get("label"):
                                            ent["label"] = str(getattr(sig_el, "label", "") or "")
                                        if ent.get("mile_marker") is None:
                                            ent["mile_marker"] = getattr(sig_el, "mile_marker", None)
                                        if ent.get("lat") is None or ent.get("lon") is None:
                                            g_pt = self.get_signal_gps(sig_el)
                                            if g_pt and len(g_pt) >= 2:
                                                ent["lat"] = float(g_pt[0])
                                                ent["lon"] = float(g_pt[1])
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "entries": []}
                    elif req_raw.startswith("CLEAR_SPECIAL_LOCO_SPOTTED") or req_raw.startswith("UNSPOT_SPECIAL_LOCO"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("key") or "")
                                except Exception:
                                    pass
                            res = self.special_loco_tracker.clear_spotted(arg_s)
                            if res.get("ok") and self.special_loco_tracker.enabled:
                                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
                            self._last_transmitted_signature = self._compute_logical_signature()
                            st_now = self.get_render_state()
                            self.broadcast_state(st_now)
                            payload = {"ok": bool(res.get("ok")), "result": res, "current_state": st_now}
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("RELOAD_SPECIAL_LOCOS"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
                            if arg_s:
                                self._configured_special_locos_file = arg_s
                            g_dir = getattr(self, "_base_config_dir", None) or os.getcwd()
                            cnt_sl = self.special_loco_tracker.reload(arg_s or getattr(self, "_configured_special_locos_file", None), config_dir=g_dir)
                            self.special_loco_tracker.index_layout_elements(self.elements)
                            if self.special_loco_tracker.enabled:
                                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
                            self._last_transmitted_signature = self._compute_logical_signature()
                            st_now = self.get_render_state()
                            self.broadcast_state(st_now)
                            payload = {
                                "ok": True,
                                "count": cnt_sl,
                                "enabled": self.special_loco_tracker.enabled,
                                "watchlist_path": self.special_loco_tracker.watchlist_path,
                                "current_state": st_now,
                            }
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("DELETE_EMP_CONVERSATION") or req_raw.startswith("DELETE_EMP"):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            arg_s = parts[1].strip() if len(parts) > 1 else ""
                            if arg_s.startswith("{"):
                                try:
                                    j_arg = json.loads(arg_s)
                                    arg_s = str(j_arg.get("conv_key") or "")
                                except Exception:
                                    pass
                            res = self.delete_emp_conversation(arg_s)
                            payload = {
                                "ok": bool(res.get("ok")),
                                "result": res,
                                "current_state": self.get_render_state(),
                            }
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("GET_LOCAL_LAYOUTS") or req_raw.startswith("LIST_LOCAL_LAYOUTS"):
                        try:
                            payload = self.get_local_layouts()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "layouts": []}
                    elif req_raw.startswith("LOAD_LOCAL_LAYOUT "):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            lay_name = parts[1].strip() if len(parts) > 1 else ""
                            if lay_name.startswith("{"):
                                try:
                                    j_data = json.loads(lay_name)
                                    lay_name = j_data.get("layout") or j_data.get("name") or j_data.get("layout_name") or lay_name
                                except Exception:
                                    pass
                            payload = self.load_local_layout(lay_name)
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("LOAD_LAYOUT_DATA "):
                        try:
                            raw_json = req_raw[len("LOAD_LAYOUT_DATA "):].strip()
                            payload_obj = json.loads(raw_json) if raw_json else {}
                            lay_dict = payload_obj.get("layout") if isinstance(payload_obj, dict) and "layout" in payload_obj else payload_obj
                            if not isinstance(lay_dict, dict):
                                payload = {"ok": False, "error": "Invalid layout payload"}
                            else:
                                lay_fname = str((payload_obj.get("layout_filename") if isinstance(payload_obj, dict) else None) or lay_dict.get("layout_filename") or "dropped_layout.json")
                                lay_fp = (payload_obj.get("filepath") if isinstance(payload_obj, dict) else None) or None
                                cfg_dir = os.path.dirname(os.path.abspath(lay_fp)) if lay_fp else None
                                self.load_layout_data(lay_dict, layout_filename=lay_fname, config_dir=cfg_dir, filepath=lay_fp)
                                state = self.get_render_state()
                                self.broadcast_state(state)
                                payload = {
                                    "ok": True,
                                    "layout_filename": self.layout_filename,
                                    "layout_filepath": lay_fp or "",
                                    "elements_count": len(self.elements),
                                    "current_state": state,
                                }
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("LOAD_BANC_LAYOUT ") or req_raw.startswith("LOAD_LAYOUT "):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            lay_name = parts[1].strip() if len(parts) > 1 else ""
                            payload = self.load_banc_layout(lay_name)
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("GET_BANC_LAYOUTS") or req_raw.startswith("LIST_BANC_LAYOUTS"):
                        try:
                            payload = self.get_banc_layouts()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc), "layouts": []}
                    elif req_raw.startswith("SEND_CHAT ") or req_raw.startswith("CHAT_SEND "):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            body = parts[1].strip() if len(parts) > 1 else "{}"
                            if body.startswith("{"):
                                chat_req = json.loads(body)
                            else:
                                chat_req = {"text": body}
                            payload = self.send_chat_message(
                                text=chat_req.get("text", ""),
                                sender=chat_req.get("sender") or chat_req.get("identity"),
                                contacts=chat_req.get("contacts"),
                            )
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("CLEAR_CHAT") or req_raw.startswith("CHAT_CLEAR"):
                        try:
                            payload = self.clear_chat_messages()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("CLEAR_WIU_CACHE"):
                        try:
                            payload = self.clear_wiu_table_cache()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("CLEAR_SIGNAL_PACKETS") or req_raw.startswith("CLEAR_PACKET_CACHE"):
                        try:
                            payload = self.clear_signal_packets_cache()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("CLEAR_ALL_CACHES"):
                        try:
                            payload = self.clear_all_viewer_caches()
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    elif req_raw.startswith("SET_CHAT_IDENTITY_MAP ") or req_raw.startswith("UPDATE_CHAT_CONTACTS "):
                        try:
                            parts = req_raw.split(maxsplit=1)
                            body = parts[1].strip() if len(parts) > 1 else "{}"
                            map_data = json.loads(body) if body.startswith("{") else {}
                            payload = self.set_chat_identity_map(
                                self_identity=map_data.get("self_identity"),
                                self_name=map_data.get("self_name"),
                                contacts=map_data.get("contacts"),
                                persist=bool(map_data.get("persist", True)),
                            )
                        except Exception as exc:
                            payload = {"ok": False, "error": str(exc)}
                    else:
                        payload = {"version": self.version, "layout_filename": self.layout_filename, "thanks_text": self.thanks_text, "rrdata": self.rrdata, "layout": self.get_layout_dict(), "current_state": self.get_render_state()}
                    conn.sendall(json.dumps(payload).encode("utf-8") + b"\n")
                    try:
                        conn.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                except OSError:
                    pass
        except OSError:
            pass

    def _sync_system_panels_from_elements(self):
        for el in self.elements.values():
            if el.elem_type == "packet_scroller":
                self.scroller_enabled = True
                max_r = int(getattr(el, "extra_info", 10)) if str(getattr(el, "extra_info", "")).isdigit() else 10
                self.scroller.x, self.scroller.y = el.x, el.y
                self.scroller.max_len = max_r
                self.scroller.width = getattr(el, "width", 0) or 580
                self.scroller.height = getattr(el, "height", 0) or 195
            elif el.elem_type == "address_table":
                self.address_table_enabled = True
                max_r = int(getattr(el, "extra_info", 10)) if str(getattr(el, "extra_info", "")).isdigit() else 10
                self.address_table.x, self.address_table.y = el.x, el.y
                self.address_table.max_len = max_r
                self.address_table.width = getattr(el, "width", 0) or 450
                self.address_table.height = getattr(el, "height", 0) or 150
            elif el.elem_type == "train_scroller":
                self.train_scroller_enabled = True
                max_r = int(getattr(el, "extra_info", 10)) if str(getattr(el, "extra_info", "")).isdigit() else 10
                self.train_scroller.x, self.train_scroller.y = el.x, el.y
                self.train_scroller.max_len = max_r
                self.train_scroller.width = getattr(el, "width", 0) or 430
                self.train_scroller.height = getattr(el, "height", 0) or 150
            elif el.elem_type == "chat":
                self.chat_enabled = True
                max_r = int(getattr(el, "extra_info", 12)) if str(getattr(el, "extra_info", "")).isdigit() else 12
                self.chat_panel.x, self.chat_panel.y = el.x, el.y
                self.chat_panel.max_len = max_r
                self.chat_panel.width = getattr(el, "width", 0) or 460
                self.chat_panel.height = getattr(el, "height", 0) or 220
            elif el.elem_type == "emp_panel":
                self.emp_panel_enabled = True
                max_r = int(getattr(el, "extra_info", 12)) if str(getattr(el, "extra_info", "")).isdigit() else 12
                self.emp_panel.x, self.emp_panel.y = el.x, el.y
                self.emp_panel.max_len = max_r
                self.emp_panel.width = getattr(el, "width", 0) or 640
                self.emp_panel.height = getattr(el, "height", 0) or 210
            elif el.elem_type == "special_locos_panel":
                self.special_locos_panel_enabled = True
                max_r = int(getattr(el, "extra_info", 10)) if str(getattr(el, "extra_info", "")).isdigit() else 10
                self.special_loco_tracker.x = el.x
                self.special_loco_tracker.y = el.y
                self.special_loco_tracker.max_len = max_r
                self.special_loco_tracker.width = getattr(el, "width", 0) or 640
                self.special_loco_tracker.height = getattr(el, "height", 0) or 200
        self.special_loco_tracker.set_gates(
            panel_in_layout=self.special_locos_panel_enabled,
            boards_in_layout=bool(self.train_scroller_enabled or self.emp_panel_enabled),
        )

    def set_emp_tracking_enabled(self, enabled: bool) -> bool:
        self.emp_panel.configure(tracking_enabled=bool(enabled))
        self.emp_panel._version += 1
        return bool(self.emp_panel.tracking_enabled)

    def configure_emp_tracking(self, **kwargs):
        self.emp_panel.configure(**kwargs)
        self.emp_panel._version += 1

    def delete_emp_conversation(self, conv_key: str) -> dict:
        res = self.emp_panel.delete_conversation(conv_key)
        if res.get("ok"):
            self._last_transmitted_signature = self._compute_logical_signature()
            self.broadcast_state(self.get_render_state())
        return res

    def get_layout_dict(self) -> dict:
        self._sync_system_panels_from_elements()
        data = {
            "version": self.version,
            "layout_filename": self.layout_filename,
            "thanks_text": self.thanks_text,
            "rrdata": self.rrdata,
            "inferred_timeout_sec": self.inferred_timeout_sec,
            "train_logic_interval_sec": self.train_logic_interval_sec,
            "packet_cache_size": self.packet_cache_size,
            "elements": [el.to_config_dict() for el in self.elements.values()],
        }
        if self.scroller_enabled:
            data["scroller"] = {"x": self.scroller.x, "y": self.scroller.y, "max_len": self.scroller.max_len, "width": self.scroller.width, "height": self.scroller.height}
        if self.address_table_enabled:
            data["address_table"] = {"x": self.address_table.x, "y": self.address_table.y, "max_len": self.address_table.max_len, "width": self.address_table.width, "height": self.address_table.height}
        if self.train_scroller_enabled:
            data["train_scroller"] = {"x": self.train_scroller.x, "y": self.train_scroller.y, "max_len": self.train_scroller.max_len, "width": self.train_scroller.width, "height": self.train_scroller.height}
        if getattr(self, "chat_enabled", False):
            data["chat"] = {"x": self.chat_panel.x, "y": self.chat_panel.y, "max_len": self.chat_panel.max_len, "width": self.chat_panel.width, "height": self.chat_panel.height}
        if getattr(self, "emp_panel_enabled", False):
            data["emp_panel"] = {"x": self.emp_panel.x, "y": self.emp_panel.y, "max_len": self.emp_panel.max_len, "width": self.emp_panel.width, "height": self.emp_panel.height}
        if getattr(self, "special_locos_panel_enabled", False):
            data["special_locos_panel"] = {
                "x": self.special_loco_tracker.x,
                "y": self.special_loco_tracker.y,
                "max_len": self.special_loco_tracker.max_len,
                "width": self.special_loco_tracker.width,
                "height": self.special_loco_tracker.height,
            }
        source_info = getattr(self, "source_info", None)
        if source_info is None and isinstance(getattr(self, "raw_layout_data", None), dict):
            source_info = self.raw_layout_data.get("source")
        if source_info is not None:
            data["source"] = copy.deepcopy(source_info)
        return data

    def save_layout(self, filepath: str):
        self.layout_filepath = filepath
        self.layout_filename = os.path.basename(filepath)
        self.config_dir = os.path.dirname(os.path.abspath(filepath)) or os.getcwd()
        self._load_auxiliary_files()
        data = self.get_layout_dict()
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def load_layout_data(self, data: dict, layout_filename: str = "banc_layout.json", config_dir: Optional[str] = None, filepath: Optional[str] = None, banc_layout_name: Optional[str] = None, _announce_open: bool = True):
        """Loads a layout directly from an in-memory dictionary (e.g. from Banc Cloud) or pre-parsed layout."""
        resolved_name = os.path.basename(filepath) if filepath else layout_filename
        if _announce_open and resolved_name:
            self._engine_log("INFO", f"Opening layout '{resolved_name}'...")
        # Save cache for the current layout before switching to a new layout
        if self.save_packet_cache_enabled and hasattr(self, "packet_cache") and self.packet_cache and (filepath is None or self.layout_filepath != filepath):
            self.save_packet_cache_to_temp()

        # If raw ITCVL dictionary is passed directly, auto-convert it
        if isinstance(data, dict) and (data.get("fileFormat") == "itcvl" or ("layout" in data and "elements" not in data)):
            try:
                import itcvl_converter
                data = itcvl_converter.convert_itcvl_data(data, layout_filename=layout_filename, save_fragments=False)
            except Exception:
                pass

        self.banc_layout_name = banc_layout_name
        self.layout_filepath = filepath or os.path.join(os.getcwd(), layout_filename)
        self.layout_filename = os.path.basename(self.layout_filepath) if self.layout_filepath else layout_filename
        if config_dir:
            self.config_dir = config_dir
        elif filepath:
            self.config_dir = os.path.dirname(os.path.abspath(filepath))
        elif not getattr(self, "config_dir", None):
            self.config_dir = os.getcwd()
        self._load_auxiliary_files()
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        self._wiu_analysis_cache.clear()
        self._wiu_sig_scoring_cache.clear()
        self._sig_wiu_pair_cache.clear()
        self._compact_sig_table_cache.clear()
        self._layout_rr_subdiv_cache = None
        self._scored_corrs_cache = None
        self._corridor_chains_cache = None
        self._standalone_sig_match_key = None
        self._export_ctc_hist_cache = None
        self._export_wiu_research_cache = None
        self._learned_dir_wiu_trend.clear()
        self._learned_track_wius.clear()
        self.confirmed_element_overrides.clear()
        self.raw_layout_data = data
        self.source_info = copy.deepcopy(data.get("source")) if isinstance(data, dict) and "source" in data else None

        # Check for packet_cache_size in layout configuration
        cfg_cache_size = data.get("packet_cache_size") or data.get("packet_history_limit") or data.get("packet_cache_limit")
        if cfg_cache_size is not None:
            try:
                self.set_packet_cache_size(int(cfg_cache_size))
            except (ValueError, TypeError):
                pass

        self.inferred_timeout_sec = data.get("inferred_timeout_sec", self.inferred_timeout_sec)
        self.train_logic_interval_sec = float(data.get("train_logic_interval_sec", self.train_logic_interval_sec))
        self.scroller_enabled = "scroller" in data
        self.address_table_enabled = "address_table" in data
        self.train_scroller_enabled = "train_scroller" in data
        self.chat_enabled = "chat" in data
        self.emp_panel_enabled = "emp_panel" in data
        self.special_locos_panel_enabled = "special_locos_panel" in data

        sc = data.get("scroller") or {}
        self.scroller = PacketScroller(sc.get("x", 0), sc.get("y", 22), sc.get("max_len", 10), sc.get("width", 580), sc.get("height", 195))
        at = data.get("address_table") or {}
        self.address_table = AddressTable(
            at.get("x", 26),
            at.get("y", 22),
            at.get("max_len", 10),
            at.get("width", 450),
            at.get("height", 150),
            dedup_ttl=getattr(self, "dedup_ttl", 0.4),
            max_age_sec=getattr(self, "wiu_expire_sec", 1800.0),
            max_entries=getattr(self, "address_table_max_entries", 512),
        )
        ts = data.get("train_scroller") or {}
        self.train_scroller = TrainScroller(ts.get("x", 50), ts.get("y", 22), ts.get("max_len", 10), ts.get("width", 430), ts.get("height", 150))
        self.train_scroller.enable_why = bool(getattr(self, "enable_why", False))
        ch = data.get("chat") or {}
        existing_msgs = list(self.chat_panel.messages) if hasattr(self, "chat_panel") else []
        existing_seen = set(self.chat_panel._seen_keys) if hasattr(self, "chat_panel") else set()
        existing_tot = getattr(self.chat_panel, "total_messages", 0) if hasattr(self, "chat_panel") else 0
        existing_ts = getattr(self.chat_panel, "last_message_ts", 0.0) if hasattr(self, "chat_panel") else 0.0
        self.chat_panel = ChatPanel(ch.get("x", 76), ch.get("y", 22), ch.get("max_len", 12), ch.get("width", 460), ch.get("height", 220))
        self.chat_panel.messages.extend(existing_msgs)
        self.chat_panel._seen_keys.update(existing_seen)
        self.chat_panel.total_messages = existing_tot
        self.chat_panel.last_message_ts = existing_ts
        ep = data.get("emp_panel") or {}
        if hasattr(self, "emp_panel"):
            self.emp_panel.x = ep.get("x", self.emp_panel.x)
            self.emp_panel.y = ep.get("y", self.emp_panel.y)
            self.emp_panel.max_len = ep.get("max_len", self.emp_panel.max_len)
            self.emp_panel.width = ep.get("width", 640) or 640
            self.emp_panel.height = ep.get("height", 210) or 210
        slp = data.get("special_locos_panel") or {}
        if hasattr(self, "special_loco_tracker"):
            self.special_loco_tracker.x = slp.get("x", self.special_loco_tracker.x)
            self.special_loco_tracker.y = slp.get("y", self.special_loco_tracker.y)
            self.special_loco_tracker.max_len = slp.get("max_len", self.special_loco_tracker.max_len)
            self.special_loco_tracker.width = slp.get("width", 640) or 640
            self.special_loco_tracker.height = slp.get("height", 200) or 200

        self.elements.clear()
        self.observed_trains.clear()
        self.standalone_observed_signals.clear()
        type_map = {
            "track": TrackSegment, "turnout": Turnout, "signal": Signal, "crossing": Crossing,
            "base": BaseRadio, "track_jump": TrackJump, "ptc_datetime": PTCDateTime,
            "date_time": PTCDateTime, "datetime": PTCDateTime,
            "station": DisplayElement, "label": DisplayElement,
            "bridge": DisplayElement, "diamond": DisplayElement,
            "packet_scroller": DisplayElement, "address_table": DisplayElement, "train_scroller": DisplayElement,
            "chat": DisplayElement, "emp_panel": DisplayElement, "special_locos_panel": DisplayElement,
        }
        valid_keys_cache: Dict[type, set] = {}
        for item in data.get("elements", []):
            item_copy = dict(item)
            item_copy.setdefault("label_pos", "top")
            if "radioid" in item_copy and "radio_id" not in item_copy:
                item_copy["radio_id"] = item_copy["radioid"]
            etype = item_copy["elem_type"]
            cls = type_map.get(etype, DisplayElement)
            if item_copy.get("gps"):
                item_copy["gps"] = tuple(item_copy["gps"])
            valid_keys = valid_keys_cache.get(cls)
            if valid_keys is None:
                valid_keys = {f.name for f in fields(cls) if f.init}
                valid_keys_cache[cls] = valid_keys
            filtered_kwargs = {k: v for k, v in item_copy.items() if k in valid_keys}
            el_obj = cls(**filtered_kwargs)
            self.elements[item_copy["id"]] = el_obj

            if etype == "packet_scroller":
                self.scroller_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 10
                self.scroller = PacketScroller(el_obj.x, el_obj.y, max_r, getattr(el_obj, "width", 0) or 580, getattr(el_obj, "height", 0) or 195)
            elif etype == "address_table":
                self.address_table_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 10
                self.address_table = AddressTable(
                    el_obj.x,
                    el_obj.y,
                    max_r,
                    getattr(el_obj, "width", 0) or 450,
                    getattr(el_obj, "height", 0) or 150,
                    dedup_ttl=getattr(self, "dedup_ttl", 0.4),
                    max_age_sec=getattr(self, "wiu_expire_sec", 1800.0),
                    max_entries=getattr(self, "address_table_max_entries", 512),
                )
            elif etype == "train_scroller":
                self.train_scroller_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 10
                self.train_scroller = TrainScroller(el_obj.x, el_obj.y, max_r, getattr(el_obj, "width", 0) or 430, getattr(el_obj, "height", 0) or 150)
                self.train_scroller.enable_why = bool(getattr(self, "enable_why", False))
            elif etype == "chat":
                self.chat_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 12
                self.chat_panel.x = el_obj.x
                self.chat_panel.y = el_obj.y
                self.chat_panel.max_len = max_r
                self.chat_panel.width = getattr(el_obj, "width", 0) or 460
                self.chat_panel.height = getattr(el_obj, "height", 0) or 220
            elif etype == "emp_panel":
                self.emp_panel_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 12
                self.emp_panel.x = el_obj.x
                self.emp_panel.y = el_obj.y
                self.emp_panel.max_len = max_r
                self.emp_panel.width = getattr(el_obj, "width", 0) or 640
                self.emp_panel.height = getattr(el_obj, "height", 0) or 210
            elif etype == "special_locos_panel":
                self.special_locos_panel_enabled = True
                max_r = int(el_obj.extra_info) if str(el_obj.extra_info).isdigit() else 10
                self.special_loco_tracker.x = el_obj.x
                self.special_loco_tracker.y = el_obj.y
                self.special_loco_tracker.max_len = max_r
                self.special_loco_tracker.width = getattr(el_obj, "width", 0) or 640
                self.special_loco_tracker.height = getattr(el_obj, "height", 0) or 200
        elem_cnt = len(self.elements)
        t_compile_start = time.time()
        self._engine_log(
            "INFO",
            f"Compiling layout '{self.layout_filename}' with {elem_cnt} elements, please wait...",
        )
        self._invalidate_dispatch_index()
        self._collision_warning_state.clear()
        self._prev_collision_elem_ids.clear()
        TrainInferenceManager.invalidate_caches()
        if hasattr(self, "special_loco_tracker"):
            boards_present = bool(self.train_scroller_enabled or self.emp_panel_enabled)
            self.special_loco_tracker.set_gates(
                panel_in_layout=self.special_locos_panel_enabled,
                boards_in_layout=boards_present,
            )
            gate_wants_tracking = bool(
                self.special_locos_panel_enabled
                or (getattr(self.special_loco_tracker, "track_in_boards_cfg", False) and boards_present)
            )
            if gate_wants_tracking:
                # Special locos list is strictly global across all layouts (never per-layout watchlist_file)
                reload_dir = getattr(self, "_base_config_dir", None) or os.getcwd()
                target_wf = getattr(self, "_configured_special_locos_file", None) or resolve_global_special_locos_filepath(config_dir=reload_dir)
                self.special_loco_tracker.reload(target_wf, config_dir=reload_dir)
            self.special_loco_tracker.index_layout_elements(self.elements)
            if self.special_loco_tracker.enabled:
                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)

        self._sorted_element_ids = sorted(self.elements.keys())
        self._precompile_layout_caches()
        is_large_layout = elem_cnt >= 500
        if not getattr(self, "_explicit_fast_logic_interval", False):
            base_fast = float(self.config.get("fast_logic_interval_sec", 0.15))
            if elem_cnt >= 2000:
                self.fast_logic_interval_sec = max(base_fast, 0.35)
            elif is_large_layout:
                self.fast_logic_interval_sec = max(base_fast, 0.25)
            else:
                self.fast_logic_interval_sec = base_fast
        if not getattr(self, "_explicit_broadcast_min_interval", False):
            base_bcast = float(self.config.get("broadcast_min_interval_sec", 0.05))
            if elem_cnt >= 2000:
                self.broadcast_min_interval_sec = max(base_bcast, 0.40)
            elif is_large_layout:
                self.broadcast_min_interval_sec = max(base_bcast, 0.20)
            else:
                self.broadcast_min_interval_sec = base_bcast
        self._refresh_wius_from_layout()
        if hasattr(self, "_sync_address_table_layout_protections"):
            self._sync_address_table_layout_protections()
        if hasattr(self, "_stage_layout_id_names"):
            self._stage_layout_id_names()
        self.layout_geo_footprint = self._compute_layout_geo_footprint()

        compile_elapsed = time.time() - t_compile_start
        self._engine_log(
            "INFO",
            f"Compiled layout '{self.layout_filename}' ({elem_cnt} elements) in {compile_elapsed:.2f}s.",
        )

        # Load cached packet history for this layout, if available, upon startup / layout load
        if self.layout_filepath and self.load_packet_cache_enabled:
            self.load_packet_cache_from_temp(self.layout_filepath)

    def _precompile_layout_caches(self):
        """Eagerly builds element indices, CTC matchers/rules, jump maps, and inference topology graphs."""
        idx = self._get_dispatch_index()
        self._resolve_through_jump(None, "")
        TrainInferenceManager._ensure_topology_caches(self.elements)
        seen_rules: set = set()
        for el in idx.get("ctc_rules", ()):
            rstr = str(getattr(el, "ctc_rules", "") or "").strip()
            if rstr and rstr not in seen_rules:
                seen_rules.add(rstr)
                try:
                    _compile_ctc_rule_bundle(rstr, 128, None)
                    _compile_ctc_rule_bundle(rstr, 128, "K")
                    _compile_ctc_rule_bundle(rstr, 128, "C")
                except Exception:
                    pass

    def _compute_layout_geo_footprint(self) -> Optional[Tuple[float, float, float]]:
        """
        Computes the active public layout's geographic centroid and max radius (km):
          (center_lat, center_lon, radius_km)
        Used by Banc consumers for privacy-preserving server-side regional filtering of
        short-range 450 MHz EOT/HOT/DPU/RLC telemetry. Returns None if layout has no GPS.
        """
        pts: List[Tuple[float, float]] = []
        for el in self.elements.values():
            gps = getattr(el, "gps", None)
            if isinstance(gps, (list, tuple)) and len(gps) >= 2:
                try:
                    lat, lon = float(gps[0]), float(gps[1])
                    if -85.0 <= lat <= 85.0 and -180.0 <= lon <= 180.0 and not (lat == 0.0 and lon == 0.0):
                        pts.append((lat, lon))
                except (ValueError, TypeError):
                    pass

        if not pts and isinstance(getattr(self, "raw_layout_data", None), dict):
            for k in ("gps", "center_gps"):
                gps = self.raw_layout_data.get(k)
                if isinstance(gps, (list, tuple)) and len(gps) >= 2:
                    try:
                        lat, lon = float(gps[0]), float(gps[1])
                        if -85.0 <= lat <= 85.0 and -180.0 <= lon <= 180.0 and not (lat == 0.0 and lon == 0.0):
                            pts.append((lat, lon))
                    except (ValueError, TypeError):
                        pass

        if not pts:
            return None

        c_lat = sum(p[0] for p in pts) / len(pts)
        c_lon = sum(p[1] for p in pts) / len(pts)
        max_km = 0.0
        for lat, lon in pts:
            d_km = haversine_miles((c_lat, c_lon), (lat, lon)) * 1.609344
            if d_km > max_km:
                max_km = d_km
        # Ensure at least a 10 km floor around single-point or compact layouts
        return (round(c_lat, 5), round(c_lon, 5), round(max(10.0, max_km), 2))

    def load_layout(self, filepath: str):
        self._engine_log("INFO", f"Opening layout '{os.path.basename(filepath)}' ({filepath})...")
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.load_layout_data(
            data,
            layout_filename=os.path.basename(filepath),
            config_dir=os.path.dirname(os.path.abspath(filepath)) or os.getcwd(),
            filepath=filepath,
            _announce_open=False,
        )

    def load_banc_layout(self, layout_name: str, banc_client=None) -> dict:
        """Downloads a layout from Banc Cloud, loads it into the engine, and broadcasts state."""
        import mosfet_client
        client = banc_client or mosfet_client.create_banc_client_from_config(self.config.get("config_path"))
        if not client:
            return {"ok": False, "error": "Banc client not configured"}
        self._engine_log("INFO", f"Opening layout '{layout_name}' from ApexBOSBanc Cloud...")
        try:
            data = client.download_layout_sync(layout_name)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not data:
            return {"ok": False, "error": f"Failed to download layout '{layout_name}'"}

        clean_name = os.path.basename(layout_name)
        if not clean_name.lower().endswith(".json"):
            clean_name += ".json"
        target_fname = f"banc_{clean_name}"
        self.load_layout_data(data, layout_filename=target_fname, banc_layout_name=layout_name, _announce_open=False)
        state = self.get_render_state()
        self.broadcast_state(state)
        return {
            "ok": True,
            "layout_filename": self.layout_filename,
            "elements_count": len(self.elements),
            "current_state": state,
        }

    def get_layouts_dir(self) -> str:
        """Finds or creates the primary layouts directory."""
        candidates = []
        if getattr(self, "config_dir", None):
            candidates.append(os.path.join(self.config_dir, "layouts"))
        script_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(script_dir, "layouts"))
        candidates.append(os.path.join(os.getcwd(), "layouts"))
        for cand in candidates:
            if os.path.isdir(cand):
                return cand
        target = os.path.join(script_dir, "layouts")
        os.makedirs(target, exist_ok=True)
        return target

    def get_local_layouts(self) -> dict:
        """Scans the layouts subfolder for layout files and returns their names."""
        layout_files = set()
        candidates = []
        if getattr(self, "config_dir", None):
            candidates.append(os.path.join(self.config_dir, "layouts"))
        script_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(script_dir, "layouts"))
        candidates.append(os.path.join(os.getcwd(), "layouts"))

        seen_dirs = set()
        for d in candidates:
            norm_d = os.path.abspath(d)
            if norm_d in seen_dirs or not os.path.isdir(norm_d):
                continue
            seen_dirs.add(norm_d)
            try:
                for entry in os.listdir(norm_d):
                    if entry.startswith(".") or entry.startswith("__"):
                        continue
                    if entry.lower().endswith((".json", ".itcvl")):
                        layout_files.add(entry)
            except Exception:
                pass

        sorted_layouts = sorted(list(layout_files), key=lambda s: s.lower())
        return {"ok": True, "layouts": sorted_layouts}

    def load_local_layout(self, layout_name: str) -> dict:
        """Loads a layout file from the layouts subfolder into the engine and broadcasts state."""
        clean_name = os.path.basename(layout_name.strip())
        if not clean_name:
            return {"ok": False, "error": "No layout name specified"}
        name_with_ext = clean_name if clean_name.lower().endswith((".json", ".itcvl")) else f"{clean_name}.json"

        candidates = []
        if getattr(self, "config_dir", None):
            candidates.append(os.path.join(self.config_dir, "layouts", name_with_ext))
            candidates.append(os.path.join(self.config_dir, "layouts", clean_name))
            candidates.append(os.path.join(self.config_dir, name_with_ext))
            candidates.append(os.path.join(self.config_dir, clean_name))
        script_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(script_dir, "layouts", name_with_ext))
        candidates.append(os.path.join(script_dir, "layouts", clean_name))
        candidates.append(os.path.join(os.getcwd(), "layouts", name_with_ext))
        candidates.append(os.path.join(os.getcwd(), "layouts", clean_name))

        candidates.append(self._resolve_layout_path(os.path.join("layouts", name_with_ext)))
        candidates.append(self._resolve_layout_path(name_with_ext))
        candidates.append(self._resolve_layout_path(clean_name))

        target_file = None
        for cand in candidates:
            if cand and os.path.isfile(cand):
                target_file = os.path.abspath(cand)
                break

        if not target_file:
            return {"ok": False, "error": f"Local layout '{layout_name}' not found in layouts directory"}

        try:
            self.load_layout(target_file)
            state = self.get_render_state()
            self.broadcast_state(state)
            return {
                "ok": True,
                "layout_filename": self.layout_filename,
                "layout_filepath": target_file,
                "elements_count": len(self.elements),
                "current_state": state,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Failed to load layout '{target_file}': {exc}"}

    def get_banc_layouts(self, banc_client=None) -> dict:
        """Retrieves the list of remote Banc layouts."""
        import mosfet_client
        client = banc_client or mosfet_client.create_banc_client_from_config(self.config.get("config_path"))
        if not client:
            return {"ok": False, "error": "Banc client not configured", "layouts": []}
        try:
            layouts = client.list_layouts_sync()
            return {"ok": True, "layouts": layouts}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "layouts": []}

    # -----------------------------------------------------------------
    # Secure Short Message Chat Service (Viewer <-> Engine <-> Banc)
    # -----------------------------------------------------------------
    def _get_chat_identity_store_path(self) -> str:
        custom_path = self.config.get("chat_identities_path")
        if custom_path:
            return str(custom_path)
        target_dir = self.config_dir or os.getcwd()
        if os.path.basename(os.path.abspath(target_dir)).lower() == "layouts":
            target_dir = os.path.dirname(os.path.abspath(target_dir)) or os.getcwd()
        return os.path.join(target_dir, ".apexbos_chat_identities.json")

    def _load_local_chat_identities(self):
        path = self._get_chat_identity_store_path()
        if not os.path.exists(path):
            return
        try:
            import mosfet_client
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            s_id = mosfet_client.sanitize_chat_identity(data.get("self_identity") or "")
            s_name = str(data.get("self_name") or "").strip()[:48]
            if s_id and not self.chat_self_identity:
                self.chat_self_identity = s_id
            if s_name:
                self.chat_self_name = s_name
            raw_contacts = data.get("contacts")
            if isinstance(raw_contacts, dict):
                for k, v in raw_contacts.items():
                    ck = mosfet_client.sanitize_chat_identity(k)
                    cv = str(v or "").strip()[:48]
                    if ck and cv:
                        self.chat_contacts[ck] = cv
        except Exception:
            pass

    def _save_local_chat_identities(self):
        path = self._get_chat_identity_store_path()
        try:
            payload = {
                "self_identity": self.chat_self_identity,
                "self_name": self.chat_self_name,
                "contacts": dict(self.chat_contacts),
                "updated_at": time.time(),
            }
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass

    def get_active_chat_identity(self) -> str:
        import mosfet_client
        if getattr(self, "chat_self_identity", ""):
            clean = mosfet_client.sanitize_chat_identity(self.chat_self_identity)
            if clean:
                return clean
        conn_cfg = self.config.get("connections", {}) if isinstance(self.config.get("connections"), dict) else {}
        cfg_id = conn_cfg.get("identity") or self.config.get("identity")
        if cfg_id and str(cfg_id).strip().lower() not in ("", "auto", "none", "initializing...", "generating id..."):
            clean = mosfet_client.sanitize_chat_identity(cfg_id)
            if clean:
                return clean
        return "Dispatcher"

    def set_chat_identity_map(
        self,
        self_identity: Optional[str] = None,
        self_name: Optional[str] = None,
        contacts: Optional[Dict[str, str]] = None,
        persist: bool = True,
    ) -> dict:
        """Associates local user's identity with their name and incoming identities with names.
        Stored strictly locally; never broadcast or leaked to Banc or layout JSON.
        """
        import mosfet_client
        with self._chat_lock:
            if self_identity is not None:
                clean_id = mosfet_client.sanitize_chat_identity(self_identity)
                if clean_id:
                    self.chat_self_identity = clean_id
            if self_name is not None:
                clean_name = re.sub(r"[\x00-\x1f\x7f<>]", "", str(self_name)).strip()[:48]
                self.chat_self_name = clean_name
            if isinstance(contacts, dict):
                new_contacts: Dict[str, str] = {}
                for k, v in contacts.items():
                    ck = mosfet_client.sanitize_chat_identity(k)
                    cv = re.sub(r"[\x00-\x1f\x7f<>]", "", str(v or "")).strip()[:48]
                    if ck and cv:
                        new_contacts[ck] = cv
                self.chat_contacts.update(new_contacts)
                # Allow deleting empty mappings if explicitly passed as ""
                for k, v in contacts.items():
                    ck = mosfet_client.sanitize_chat_identity(k)
                    if ck and v == "" and ck in self.chat_contacts:
                        del self.chat_contacts[ck]
            if persist:
                self._save_local_chat_identities()
        return {
            "ok": True,
            "active_identity": self.get_active_chat_identity(),
            "contacts_count": len(self.chat_contacts),
        }

    def get_chat_fernet(self):
        """Returns the Fernet cipher using the exact same encryption_key used to decrypt packets from Banc."""
        from cryptography.fernet import Fernet
        conn_cfg = self.config.get("connections", {}) if isinstance(self.config.get("connections"), dict) else {}
        enc_key = (
            conn_cfg.get("encryption_key")
            or self.config.get("encryption_key")
            or "X0V6d2t5SG5zR1BBZ0xNblp6U3p3VmpvT2R6WnB6VGs="
        )
        return Fernet(enc_key.encode("utf-8") if isinstance(enc_key, str) else enc_key)

    def encrypt_chat_payload(self, payload: Any) -> bytes:
        """Encrypts a chat message dictionary or string using the same Fernet method as Banc packets."""
        fernet = self.get_chat_fernet()
        if isinstance(payload, (dict, list)):
            raw_bytes = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, bytes):
            raw_bytes = payload
        else:
            raw_bytes = str(payload).encode("utf-8")
        return fernet.encrypt(raw_bytes)

    def decrypt_chat_payload(self, encrypted_token: bytes) -> Any:
        """Decrypts an encrypted chat payload using the same Fernet method as Banc packets."""
        fernet = self.get_chat_fernet()
        raw_bytes = fernet.decrypt(encrypted_token)
        text = raw_bytes.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except Exception:
            return text

    def get_node_identity(self) -> str:
        import mosfet_client
        conn_cfg = self.config.get("connections", {}) if isinstance(self.config.get("connections"), dict) else {}
        cfg_id = conn_cfg.get("identity") or self.config.get("identity")
        if cfg_id and str(cfg_id).strip().lower() not in ("", "auto", "none", "initializing...", "generating id..."):
            clean = mosfet_client.sanitize_chat_identity(cfg_id)
            if clean:
                return clean
        return "ApexNode"

    def _create_chat_banc_client(self, override_client=None):
        if override_client is not None:
            return override_client
        import mosfet_client
        conn_cfg = self.config.get("connections", {}) if isinstance(self.config.get("connections"), dict) else {}
        host = conn_cfg.get("banc_host") or self.config.get("banc_host") or self.config.get("cloud_server")
        port = conn_cfg.get("banc_port") or self.config.get("banc_port") or self.config.get("cloud_port")
        auth = conn_cfg.get("auth_secret") or self.config.get("auth_secret")
        enc = conn_cfg.get("encryption_key") or self.config.get("encryption_key")
        node_id = self.get_node_identity()
        if host and str(host).lower() != "none" and port and auth and enc:
            try:
                return mosfet_client.BancClient(
                    host=str(host),
                    port=int(port),
                    secret_key=str(auth),
                    encryption_key=str(enc),
                    identity=node_id,
                )
            except Exception:
                return None
        cfg_path = self.config.get("config_path")
        if cfg_path and os.path.exists(str(cfg_path)):
            try:
                client = mosfet_client.create_banc_client_from_config(str(cfg_path))
                if client:
                    client.identity = node_id
                return client
            except Exception:
                pass
        return None

    def convert_chat_names_to_identities(
        self,
        text: str,
        extra_contacts: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, List[str]]:
        """Converts any @<name> or @name in outgoing text to @<identity> (@identity),
        and scrubs any accidental name references so names are never sent in the open.
        Returns (converted_text, target_identities).
        """
        import mosfet_client
        if not text:
            return "", []

        name_to_id: Dict[str, str] = {}
        with self._chat_lock:
            merged_contacts = dict(self.chat_contacts)
            if isinstance(extra_contacts, dict):
                for k, v in extra_contacts.items():
                    ck = mosfet_client.sanitize_chat_identity(k)
                    cv = str(v or "").strip()
                    if ck and cv:
                        merged_contacts[ck] = cv
            for ident, name in merged_contacts.items():
                clean_id = mosfet_client.sanitize_chat_identity(ident)
                clean_name = str(name or "").strip()
                if clean_id and clean_name:
                    name_to_id[clean_name.lower()] = clean_id
                    # Also index underscore/compact variant for @Name_With_Spaces
                    compact = re.sub(r"\s+", "_", clean_name.lower())
                    name_to_id[compact] = clean_id
                    no_space = re.sub(r"\s+", "", clean_name.lower())
                    if no_space:
                        name_to_id[no_space] = clean_id

            active_self_id = self.get_active_chat_identity()
            if self.chat_self_name and active_self_id:
                sn = self.chat_self_name.strip().lower()
                if sn:
                    name_to_id[sn] = active_self_id
                    name_to_id[re.sub(r"\s+", "_", sn)] = active_self_id

        converted = str(text)
        targets: List[str] = []

        # 1. Replace explicit bracketed @<name_or_id>
        def _replace_bracketed(match):
            token = match.group(1).strip()
            tl = token.lower()
            if tl in name_to_id:
                resolved_id = name_to_id[tl]
            else:
                resolved_id = mosfet_client.sanitize_chat_identity(token)
            if resolved_id:
                if resolved_id not in targets:
                    targets.append(resolved_id)
                return f"@{resolved_id}"
            return ""

        converted = re.sub(r"@<([^<>\r\n]{1,64})>", _replace_bracketed, converted)

        # 2. Replace @<name> without brackets (longest known names first so multi-word names match)
        if name_to_id:
            sorted_names = sorted(name_to_id.keys(), key=len, reverse=True)
            for n_lower in sorted_names:
                resolved_id = name_to_id[n_lower]
                pattern = re.compile(r"(?<!\w)@" + re.escape(n_lower) + r"(?=$|[\s,.:;!?\)\]\}])", re.IGNORECASE)
                if pattern.search(converted):
                    if resolved_id not in targets:
                        targets.append(resolved_id)
                    converted = pattern.sub(f"@{resolved_id}", converted)

        # 3. Extract any remaining direct @identity mentions
        for m in mosfet_client.extract_chat_mentions(converted):
            if m not in targets:
                targets.append(m)

        return converted, targets

    def resolve_sender_identity(self, raw_sender: Optional[str], extra_contacts: Optional[Dict[str, str]] = None) -> str:
        """Ensures sender is always converted from any display name to identity. Never sends names in the open."""
        import mosfet_client
        active_id = self.get_active_chat_identity()
        if not raw_sender:
            return active_id
        cand = str(raw_sender).strip()
        if not cand:
            return active_id
        # If raw_sender matches self_name, always convert to self_identity
        if self.chat_self_name and cand.lower() == self.chat_self_name.strip().lower():
            return active_id
        # If raw_sender matches any known contact name, convert to that contact's identity
        with self._chat_lock:
            for ident, name in self.chat_contacts.items():
                if name and cand.lower() == name.strip().lower():
                    return mosfet_client.sanitize_chat_identity(ident) or active_id
        if isinstance(extra_contacts, dict):
            for ident, name in extra_contacts.items():
                if name and cand.lower() == str(name).strip().lower():
                    return mosfet_client.sanitize_chat_identity(ident) or active_id
        return mosfet_client.sanitize_chat_identity(cand) or active_id

    def send_chat_message(
        self,
        text: str,
        sender: Optional[str] = None,
        banc_client=None,
        contacts: Optional[Dict[str, str]] = None,
    ) -> dict:
        """Accepts a message from Viewer, converts names to identities, sanitizes against threats,
        encrypts & relays via Banc (if configured), records in ChatPanel, and broadcasts state via multicast.
        """
        import mosfet_client
        if isinstance(contacts, dict) and contacts:
            self.set_chat_identity_map(contacts=contacts, persist=True)

        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "Empty chat message"}

        # Convert @<name> / @name -> @identity before sanitization so names are never sent in the open
        converted_text, targets = self.convert_chat_names_to_identities(text, extra_contacts=contacts)
        clean_text = mosfet_client.sanitize_chat_text(converted_text)
        if not clean_text:
            return {"ok": False, "error": "Message rejected by security filter"}

        # Ensure any mentions inside sanitized text are included in targets
        for m in mosfet_client.extract_chat_mentions(clean_text):
            if m not in targets:
                targets.append(m)

        sender_identity = self.resolve_sender_identity(sender, extra_contacts=contacts)
        client = self._create_chat_banc_client(override_client=banc_client)

        banc_msg_record = None
        banc_relayed = False
        if client is not None:
            try:
                client.identity = sender_identity
                resp = client.send_chat_message_sync(clean_text, target_identities=targets)
                if isinstance(resp, dict) and resp.get("ok"):
                    banc_relayed = True
                    banc_msg_record = resp.get("message")
            except Exception as exc:
                self._engine_log("WARN", f"Banc chat send warning: {exc}")

        if isinstance(banc_msg_record, dict):
            rec = self.chat_panel.add_message(banc_msg_record) or banc_msg_record
            try:
                mid = int(banc_msg_record.get("msg_id") or 0)
                if mid > self._last_banc_chat_id:
                    self._last_banc_chat_id = mid
            except (ValueError, TypeError):
                pass
        else:
            now_ts = time.time()
            local_msg = {
                "timestamp": now_ts,
                "sender_identity": sender_identity,
                "text": clean_text,
                "target_identities": targets,
            }
            rec = self.chat_panel.add_message(local_msg) or local_msg

        self._last_transmitted_signature = self._compute_logical_signature()
        self.transmitted_frames_count += 1
        state = self.get_render_state()
        self.broadcast_state(state)
        return {
            "ok": True,
            "status": "ok",
            "banc_relayed": banc_relayed,
            "message": rec,
            "current_state": state,
        }

    def ingest_chat_messages(self, messages: List[Any], broadcast: bool = True) -> int:
        """Ingests decrypted (or encrypted token) chat messages from Banc into the Engine and broadcasts via multicast."""
        if not messages:
            return 0
        added = 0
        for item in messages:
            msg_dict = None
            if isinstance(item, (bytes, bytearray)):
                try:
                    dec = self.decrypt_chat_payload(bytes(item))
                    if isinstance(dec, dict):
                        msg_dict = dec
                        if "messages" in dec and isinstance(dec["messages"], list):
                            added += self.ingest_chat_messages(dec["messages"], broadcast=False)
                            continue
                except Exception:
                    continue
            elif isinstance(item, dict):
                msg_dict = item
            if isinstance(msg_dict, dict):
                rec = self.chat_panel.add_message(msg_dict)
                if rec is not None:
                    added += 1
                try:
                    mid = int(msg_dict.get("msg_id") or 0)
                    if mid > self._last_banc_chat_id:
                        self._last_banc_chat_id = mid
                    mts = float(msg_dict.get("timestamp") or 0.0)
                    if mts > self._last_banc_chat_ts:
                        self._last_banc_chat_ts = mts
                except (ValueError, TypeError):
                    pass
        if added > 0 and broadcast:
            self._last_transmitted_signature = self._compute_logical_signature()
            self.transmitted_frames_count += 1
            state = self.get_render_state()
            self.broadcast_state(state)
        return added

    def poll_banc_chat(self, banc_client=None) -> int:
        """Polls Banc for new encrypted chat messages addressed to this Engine's identity or broadcast,
        decrypts them, and broadcasts state via multicast.
        """
        client = self._create_chat_banc_client(override_client=banc_client)
        if client is None:
            return 0
        try:
            client.identity = self.get_active_chat_identity()
            msgs = client.get_chat_messages_sync(
                since_id=self._last_banc_chat_id,
                since_ts=self._last_banc_chat_ts,
            )
            if msgs:
                return self.ingest_chat_messages(msgs, broadcast=True)
        except Exception:
            pass
        return 0

    def clear_chat_messages(self) -> dict:
        self.chat_panel.clear()
        self._last_transmitted_signature = self._compute_logical_signature()
        self.transmitted_frames_count += 1
        state = self.get_render_state()
        self.broadcast_state(state)
        return {"ok": True, "current_state": state}

    def clear_wiu_table_cache(self, broadcast: bool = True) -> dict:
        """Clears the WIU/CTC address table cache and associated WIU/CTC signal packet lookup/research caches."""
        cleared_wius = len(self.address_table.wius) if getattr(self, "address_table", None) else 0
        if getattr(self, "address_table", None) is not None:
            self.address_table.clear()

        for attr in (
            "last_packets_by_wiu",
            "_wiu_pkt_mono",
            "last_packets_by_ctc",
            "_ctc_pkt_mono",
            "last_packets_by_ctc_kc",
            "_ctc_kc_pkt_mono",
            "wiu_change_history",
            "ctc_packet_history",
            "_ctc_last_bits_by_key",
            "_ctc_last_int_by_key",
            "_ctc_ever_changed_bits",
            "wiu_change_timeline",
            "wiu_ctc_correlations",
            "wiu_corridor_edges",
            "_wiu_change_counts",
            "_ctc_change_counts",
            "_wiu_wave_events",
            "_wiu_last_wave_ts",
            "_wiu_wave_counts",
            "_wiu_analysis_cache",
            "_wiu_sig_scoring_cache",
            "_sig_wiu_pair_cache",
        ):
            obj = getattr(self, attr, None)
            if isinstance(obj, (dict, list, set, deque)):
                obj.clear()
        self._scored_corrs_cache = None
        self._corridor_chains_cache = None
        self._export_ctc_hist_cache = None
        self._export_wiu_research_cache = None
        self._ctc_history_seq = 0
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0) or 0) + 1
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0) or 0) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        state = self.get_render_state()
        if broadcast:
            self.transmitted_frames_count += 1
            self.broadcast_state(state)
        return {"ok": True, "cleared_wius": cleared_wius, "current_state": state}

    def clear_signal_packets_cache(self, broadcast: bool = True) -> dict:
        """Clears cached packets (RAM + temp cache file), Packet Scroller history, and stale element signal data."""
        cleared_pkts = len(self.packet_cache) if getattr(self, "packet_cache", None) is not None else 0
        if getattr(self, "packet_cache", None) is not None:
            self.packet_cache.clear()

        removed_temp = False
        try:
            temp_path = self.get_layout_temp_cache_path()
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)
                removed_temp = True
        except Exception:
            pass

        if getattr(self, "scroller", None) is not None:
            self.scroller.clear()

        for attr in (
            "last_packets_by_wiu",
            "_wiu_pkt_mono",
            "last_packets_by_ctc",
            "_ctc_pkt_mono",
            "last_packets_by_ctc_kc",
            "_ctc_kc_pkt_mono",
        ):
            obj = getattr(self, attr, None)
            if isinstance(obj, dict):
                obj.clear()

        for el in self.elements.values():
            el._last_packet_ts = 0.0
            el._packets_received = 0
            el._last_raw_hex = ""
            el._last_ptc_ts = 0.0
            el._last_ctc_ts = 0.0
            el._status_source = ""
            el._ctc_k_int = None
            el._ctc_c_int = None
            el._ctc_k_hex = ""
            el._ctc_c_hex = ""
            el._last_rssi = None
            if hasattr(el, "_rssi_samples") and isinstance(el._rssi_samples, deque):
                el._rssi_samples.clear()
            if hasattr(el, "_hw_occupied"):
                el._hw_occupied = False
                el._hw_occupied_since_ts = 0.0
                el._raw_occ_val = None
            if hasattr(el, "_state"):
                el._state = 0
                el._out_of_corr = False
                el._raw_switch_val = None
            if hasattr(el, "_signal_val"):
                el._signal_val = 32
                el._raw_aspect_str = "gray"
                el._lamp_aspect = "gray"
            if isinstance(el, BaseRadio):
                el._packets_relayed = 0
                el.channels.clear()
                el.channel_details.clear()

        if hasattr(self, "active_collisions") and isinstance(self.active_collisions, list):
            self.active_collisions.clear()
        self.last_raw_hex = ""
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0) or 0) + 1
        self._evaluate_system_logic(time.time())
        self._last_transmitted_signature = self._compute_logical_signature()
        state = self.get_render_state()
        if broadcast:
            self.transmitted_frames_count += 1
            self.broadcast_state(state)
        return {
            "ok": True,
            "cleared_packets": cleared_pkts,
            "removed_temp_file": removed_temp,
            "current_state": state,
        }

    def clear_all_viewer_caches(self) -> dict:
        """Clears both WIU table cache and cached signal/packet history, then broadcasts refreshed state."""
        r_wiu = self.clear_wiu_table_cache(broadcast=False)
        r_pkt = self.clear_signal_packets_cache(broadcast=False)
        self.transmitted_frames_count += 1
        state = self.get_render_state()
        self.broadcast_state(state)
        return {
            "ok": True,
            "cleared_wius": r_wiu.get("cleared_wius", 0),
            "cleared_packets": r_pkt.get("cleared_packets", 0),
            "removed_temp_file": r_pkt.get("removed_temp_file", False),
            "current_state": state,
        }

    def lookup_signal_aspect(self, wiu_id: Optional[int], signal_val: int, signal_rules: Optional[str] = None) -> str:
        if "default" not in self.signal_tables_cache:
            def_tbl = dict(DEFAULT_SIGNAL_TABLE)
            for d in [self.config_dir, os.getcwd(), os.path.join(os.getcwd(), "config")]:
                def_file = os.path.join(d, "signals_default.json")
                if os.path.exists(def_file):
                    try:
                        with open(def_file, "r", encoding="utf-8") as f:
                            raw_def = json.load(f)
                            def_tbl.update({int(k): str(v) for k, v in raw_def.items() if str(k).isdigit()})
                        break
                    except Exception:
                        pass
            self.signal_tables_cache["default"] = def_tbl

        default_tbl = self.signal_tables_cache["default"]

        rr_override, val_overrides = parse_signal_rules(signal_rules) if signal_rules else (None, {})

        # Determine base signal table according to precedence:
        # Precedence: RR override (or 'DEF') -> signals_NNN.json (wiu_id) -> default table
        base_tbl = default_tbl
        if rr_override:
            rr_clean = rr_override.strip().upper()
            if rr_clean in ("DEF", "DEFAULT"):
                base_tbl = default_tbl
            else:
                if rr_clean in self.signal_tables_cache:
                    base_tbl = self.signal_tables_cache[rr_clean]
                else:
                    tbl = dict(default_tbl)
                    cand_names = [f"signals_{rr_clean}.json", f"signals_{rr_override}.json"]
                    for k, v in (self.rrdata or {}).items():
                        if str(v).strip().upper() == rr_clean:
                            cand_names.append(f"signals_{k}.json")

                    found = False
                    for d in [self.config_dir, os.getcwd(), os.path.join(os.getcwd(), "config")]:
                        for c_fname in cand_names:
                            cand_path = os.path.join(d, c_fname)
                            if os.path.exists(cand_path):
                                try:
                                    with open(cand_path, "r", encoding="utf-8") as f:
                                        raw_tbl = json.load(f)
                                        tbl.update({int(k): str(v) for k, v in raw_tbl.items() if str(k).isdigit()})
                                    found = True
                                    break
                                except Exception:
                                    pass
                        if found:
                            break
                    self.signal_tables_cache[rr_clean] = tbl
                    base_tbl = tbl
        elif wiu_id is not None:
            wiu_str = str(wiu_id)
            nnn = wiu_str[1:4] if len(wiu_str) >= 4 else "default"
            if nnn not in self.signal_tables_cache:
                tbl = dict(default_tbl)
                for d in [self.config_dir, os.getcwd(), os.path.join(os.getcwd(), "config")]:
                    cand_file = os.path.join(d, f"signals_{nnn}.json")
                    if os.path.exists(cand_file):
                        try:
                            with open(cand_file, "r", encoding="utf-8") as f:
                                raw_tbl = json.load(f)
                                tbl.update({int(k): str(v) for k, v in raw_tbl.items() if str(k).isdigit()})
                            break
                        except Exception:
                            pass
                self.signal_tables_cache[nnn] = tbl
            base_tbl = self.signal_tables_cache[nnn]

        base_aspect = base_tbl.get(signal_val, default_tbl.get(signal_val, "top:mg,mid:mg,bot:mg"))

        # Individual value overwrite takes highest precedence
        if val_overrides and signal_val in val_overrides:
            head_map: Dict[str, str] = {}
            for part in str(base_aspect).split(","):
                part = part.strip()
                if ":" in part:
                    k, v = part.split(":", 1)
                    k_norm = SIGNAL_POS_ALIASES.get(k.strip().lower(), k.strip().lower())
                    head_map[k_norm] = v.strip().lower()

            for pos_k, col_v in val_overrides[signal_val].items():
                head_map[pos_k] = col_v

            ordered_parts = []
            for h in ("top", "middle", "bottom"):
                if h in head_map:
                    ordered_parts.append(f"{h}:{head_map[h]}")
            for h, c in head_map.items():
                if h not in ("top", "middle", "bottom"):
                    ordered_parts.append(f"{h}:{c}")
            return ",".join(ordered_parts)

        return base_aspect

    def get_signal_gps(self, sig: Signal) -> Optional[Tuple[float, float]]:
        """Resolve GPS coordinates for a signal."""
        if sig.gps:
            try:
                return (float(sig.gps[0]), float(sig.gps[1]))
            except (ValueError, TypeError, IndexError):
                pass
        return None

    def _get_element_gps_any(self, el: BaseElement) -> Optional[Tuple[float, float]]:
        """Resolve GPS coordinates for any layout element (signal, track segment, turnout)."""
        if el.gps:
            try:
                return (float(el.gps[0]), float(el.gps[1]))
            except (ValueError, TypeError, IndexError):
                pass
        if isinstance(el, Signal):
            return self.get_signal_gps(el)
        for other in self.elements.values():
            if isinstance(other, Signal) and (other.protects_element == el.id or other.rear_element == el.id):
                sg = self.get_signal_gps(other)
                if sg:
                    return sg
        return None

    @staticmethod
    def _haversine_miles(gps1: Tuple[float, float], gps2: Tuple[float, float]) -> float:
        R_miles = 3958.8
        lat1, lon1 = math.radians(gps1[0]), math.radians(gps1[1])
        lat2, lon2 = math.radians(gps2[0]), math.radians(gps2[1])
        dlat, dlon = lat2 - lat1, lon2 - lon1
        a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        return 2 * R_miles * math.asin(math.sqrt(a))

    def _infer_direction_between(self, prev_el: BaseElement, curr_el: BaseElement) -> Optional[str]:
        if isinstance(prev_el, TrackSegment):
            for d, nbrs in prev_el.neighbors.items():
                if curr_el.id in nbrs: return d
        if curr_el.gps and prev_el.gps:
            dlat = curr_el.gps[0] - prev_el.gps[0]
            dlon = curr_el.gps[1] - prev_el.gps[1]
            if abs(dlon) >= abs(dlat): return "E" if dlon > 0 else "W"
            return "N" if dlat > 0 else "S"
        return None

    def record_train_sighting(self, elem_id: str, timestamp: float, direction_hint: Optional[str] = None):
        curr_el = self.elements.get(elem_id)
        if not curr_el:
            return
        if getattr(curr_el, "_hw_occupied", False) and float(getattr(curr_el, "_hw_occupied_since_ts", 0.0) or 0.0) <= 0.0:
            curr_el._hw_occupied_since_ts = timestamp
        # Hardware track occupancy is not treated as a standalone train and does not get a train ID.
        if not getattr(curr_el, "_inferred_occupied", False):
            if hasattr(curr_el, "_train_name"):
                curr_el._train_name = None
            if hasattr(curr_el, "_estimated_speed_mph"):
                curr_el._estimated_speed_mph = None
            if hasattr(curr_el, "_train_direction"):
                curr_el._train_direction = None

        # Attach occupied tracks only to existing signal-driven trains (never creating new HW-occupancy trains)
        TrainInferenceManager.consolidate_occupied_track_trains(
            elements=self.elements,
            train_tracker=self.train_scroller,
            now=timestamp,
            resolve_jump_fn=self._resolve_through_jump,
        )

    def notify_signal_dropped(self, sig: Signal, timestamp: float):
        if not getattr(self, "enable_train_inference", True):
            return
        TrainInferenceManager.notify_signal_dropped(
            sig=sig,
            elements=self.elements,
            train_tracker=self.train_scroller,
            now=timestamp,
            get_signal_gps_fn=self.get_signal_gps,
            resolve_jump_fn=self._resolve_through_jump,
        )
        self._evaluate_system_logic(timestamp, force=True)

    def _resolve_through_jump(self, next_id: Optional[str], next_dir: str, curr_id: Optional[str] = None) -> Tuple[Optional[str], str]:
        """If next_id is a TrackJump, or if next_id is None and curr_id connects to a TrackJump, traverse to the paired TrackJump's connected_element."""
        ver = (int(getattr(self, "_layout_bindings_ver", 0)), len(self.elements))
        if getattr(self, "_jump_cache_ver", None) != ver:
            jump_els: List[TrackJump] = []
            by_conn: Dict[str, TrackJump] = {}
            by_letter: Dict[str, List[TrackJump]] = {}
            for el in self.elements.values():
                if isinstance(el, TrackJump):
                    jump_els.append(el)
                    if el.connected_element:
                        by_conn[el.connected_element] = el
                    ltr = (el.letter or "").strip().upper()
                    if ltr:
                        by_letter.setdefault(ltr, []).append(el)
            self._jump_elements = jump_els
            self._jumps_by_conn = by_conn
            self._jumps_by_letter = by_letter
            self._jump_cache_ver = ver

        jump_els = getattr(self, "_jump_elements", ())
        if not jump_els:
            return next_id, next_dir

        jump_el: Optional[TrackJump] = None
        if next_id:
            cand = self.elements.get(next_id)
            if isinstance(cand, TrackJump):
                jump_el = cand
        elif curr_id:
            cand_j = self._jumps_by_conn.get(curr_id)
            if cand_j is not None and cand_j.connected_element == curr_id and cand_j.id in self.elements:
                jump_el = cand_j
            else:
                for el in jump_els:
                    if el.connected_element == curr_id:
                        jump_el = el
                        self._jumps_by_conn[curr_id] = el
                        break
        if not jump_el:
            return next_id, next_dir

        partner: Optional[TrackJump] = None
        if jump_el.paired_jump_id:
            p = self.elements.get(jump_el.paired_jump_id)
            if isinstance(p, TrackJump) and p.id != jump_el.id:
                partner = p
        if not partner and jump_el.letter:
            target_letter = jump_el.letter.strip().upper()
            for el in self._jumps_by_letter.get(target_letter, ()):
                if el.id != jump_el.id and (el.letter or "").strip().upper() == target_letter:
                    partner = el
                    break
            if not partner:
                for el in jump_els:
                    if el.id != jump_el.id and (el.letter or "").strip().upper() == target_letter:
                        partner = el
                        break
        if partner and partner.connected_element:
            return partner.connected_element, (partner.direction or next_dir)
        return None, next_dir

    def _find_adjacent_block(self, start_el: Optional[BaseElement], direction: str) -> Optional[BaseElement]:
        if not start_el: return None
        nxt_id, nxt_dir = None, direction
        if isinstance(start_el, TrackSegment):
            nxt_id, nxt_dir = start_el.next_in_direction(direction)
        elif isinstance(start_el, Turnout):
            nxt_id = start_el.active_branch_neighbor()
        nxt_id, _ = self._resolve_through_jump(nxt_id, nxt_dir, curr_id=start_el.id)
        return self.elements.get(nxt_id) if nxt_id else None

    def _project_train_path(self, start_id: str, travel_dir: str, steps: int = 3) -> List[str]:
        projected = []
        curr_id, prev_id, curr_dir = start_id, None, travel_dir or "E"
        for _ in range(steps):
            curr_el = self.elements.get(curr_id)
            if not curr_el: break
            next_id, next_dir = None, curr_dir
            if isinstance(curr_el, TrackSegment):
                next_id, next_dir = curr_el.next_in_direction(curr_dir, prev_id=prev_id)
            elif isinstance(curr_el, Turnout):
                if prev_id == curr_el.common_neighbor or curr_dir in COMPATIBLE_DIRS.get(curr_el.orientation, ()):
                    next_id, next_dir = curr_el.active_branch_neighbor(), curr_el.active_branch_dir()
                else:
                    next_id, next_dir = curr_el.common_neighbor, OPPOSITE_DIR.get(curr_el.orientation, curr_dir)
            next_id, next_dir = self._resolve_through_jump(next_id, next_dir, curr_id=curr_id)
            if not next_id or next_id in projected: break
            projected.append(next_id)
            prev_id, curr_id, curr_dir = curr_id, next_id, next_dir
        return projected

    def _detect_train_collisions(self, now: Optional[float] = None):
        """
        Detects head-on collision hazards ONLY between Confirmed trains moving towards
        each other on the same aligned track path and separated by at most 1 signal.
        Hardware track occupancy (_hw_occupied) plays no role in collision warnings.
        """
        now_ts = float(now if now is not None else time.time())
        self.active_collisions.clear()
        prev_ids = getattr(self, "_prev_collision_elem_ids", None)
        if prev_ids:
            for eid in prev_ids:
                el = self.elements.get(eid)
                if el is not None and hasattr(el, "_collision_warning"):
                    el._collision_warning = False
                    el._collision_details = ""
            prev_ids.clear()
        else:
            self._prev_collision_elem_ids = set()

        confirmed_trains: List[dict] = []
        for trn in list(self.train_scroller.get_trains_snapshot().values()):
            if trn.get("is_rf_train") or trn.get("is_hw_occupancy_only") or trn.get("status") != "Confirmed":
                continue
            pos_id = trn.get("current_element_id")
            dir_s = str(trn.get("direction") or "").strip().upper()
            if pos_id and pos_id in self.elements and dir_s in OPPOSITE_DIR:
                confirmed_trains.append(trn)

        if len(confirmed_trains) < 2:
            self._collision_warning_state.clear()
            return

        TrainInferenceManager._ensure_topology_caches(self.elements)
        sig_sep_pairs = TrainInferenceManager._cached_sig_sep_pairs
        seen_pairs: Set[Tuple[str, str]] = set()
        active_pair_keys: Set[Tuple[str, str]] = set()
        new_marked_ids: Set[str] = set()
        col_timeout_sec = max(1.0, float(getattr(self, "collision_warning_timeout_sec", 60.0) or 60.0))

        for i, trn_a in enumerate(confirmed_trains):
            tkey_a = str(trn_a.get("train_key") or trn_a.get("train_name") or i)
            pos_a = trn_a.get("current_element_id")
            dir_a = str(trn_a.get("direction") or "").strip().upper()
            el_a = self.elements.get(pos_a)
            if el_a is None:
                continue
            aid_a = str(trn_a.get("assigned_id") or "").strip()
            aname_a = str(trn_a.get("assigned_name") or "").strip()

            for j in range(i + 1, len(confirmed_trains)):
                trn_b = confirmed_trains[j]
                tkey_b = str(trn_b.get("train_key") or trn_b.get("train_name") or j)
                if tkey_a == tkey_b:
                    continue
                if aid_a and aid_a == str(trn_b.get("assigned_id") or "").strip():
                    continue
                if aname_a and aname_a == str(trn_b.get("assigned_name") or "").strip():
                    continue

                dir_b = str(trn_b.get("direction") or "").strip().upper()
                if OPPOSITE_DIR.get(dir_a) != dir_b:
                    continue

                pos_b = trn_b.get("current_element_id")
                el_b = self.elements.get(pos_b)
                if el_b is None:
                    continue

                pair_key = (tkey_a, tkey_b) if tkey_a <= tkey_b else (tkey_b, tkey_a)
                if pair_key in seen_pairs:
                    continue

                found_b = False
                sections_between = 0
                signals_between = 0
                intermediate_elements: List[str] = []

                if pos_a == pos_b:
                    found_b = True
                else:
                    curr_id = pos_a
                    curr_dir = dir_a
                    prev_id: Optional[str] = None
                    visited_trace: Set[str] = {pos_a}
                    for hop in range(1, 33):
                        curr_el = self.elements.get(curr_id)
                        next_id: Optional[str] = None
                        next_dir = curr_dir
                        if isinstance(curr_el, TrackSegment):
                            next_id, next_dir = curr_el.next_in_direction(curr_dir, prev_id=prev_id)
                        elif isinstance(curr_el, Turnout):
                            orient = getattr(curr_el, "orientation", "E") or "E"
                            c_nbr = curr_el.common_neighbor
                            a_nbr = curr_el.active_branch_neighbor()
                            if prev_id is None:
                                if curr_dir in COMPATIBLE_DIRS.get(orient, ()):
                                    next_id, next_dir = a_nbr, curr_el.active_branch_dir()
                                else:
                                    next_id, next_dir = c_nbr, OPPOSITE_DIR.get(orient, curr_dir)
                            elif prev_id == c_nbr:
                                next_id, next_dir = a_nbr, curr_el.active_branch_dir()
                            elif prev_id == a_nbr:
                                next_id, next_dir = c_nbr, OPPOSITE_DIR.get(orient, curr_dir)
                            else:
                                break
                        else:
                            break

                        next_id, next_dir = self._resolve_through_jump(next_id, next_dir, curr_id=curr_id)
                        if not next_id or next_id in visited_trace:
                            break

                        if (curr_id, next_id) in sig_sep_pairs:
                            signals_between += 1
                            if signals_between > 1:
                                break

                        cand = self.elements.get(next_id)
                        if isinstance(cand, TrackSegment):
                            pass
                        elif isinstance(cand, Turnout):
                            c_nbr2 = cand.common_neighbor
                            a_nbr2 = cand.active_branch_neighbor()
                            if curr_id not in (c_nbr2, a_nbr2):
                                break
                        else:
                            break

                        if cand.id == pos_b:
                            found_b = True
                            sections_between = len(intermediate_elements)
                            break

                        intermediate_elements.append(cand.id)
                        visited_trace.add(cand.id)
                        prev_id, curr_id, curr_dir = curr_id, next_id, next_dir

                if found_b and signals_between <= 1:
                    seen_pairs.add(pair_key)
                    active_pair_keys.add(pair_key)
                    spd_a = trn_a.get("speed_mph")
                    if spd_a is None:
                        spd_a = getattr(el_a, "_estimated_speed_mph", None)
                    spd_a = float(spd_a) if spd_a is not None else 25.0
                    spd_b = trn_b.get("speed_mph")
                    if spd_b is None:
                        spd_b = getattr(el_b, "_estimated_speed_mph", None)
                    spd_b = float(spd_b) if spd_b is not None else 25.0

                    closing_mph = spd_a + spd_b
                    if closing_mph <= 0.0:
                        continue

                    dist_miles = 0.5 * (sections_between + 1)
                    gps_a = getattr(el_a, "gps", None)
                    gps_b = getattr(el_b, "gps", None)
                    if gps_a and gps_b:
                        dist_miles = max(0.05, self._haversine_miles(gps_a, gps_b))
                    ttc_raw = round((dist_miles / max(1.0, closing_mph)) * 3600.0, 1)
                    if ttc_raw <= 0.0:
                        continue

                    pair_sig = (dir_a, dir_b)
                    cst = self._collision_warning_state.get(pair_key)
                    if cst is None or cst.get("sig") != pair_sig:
                        cst = {
                            "first_ts": now_ts,
                            "base_ttc": ttc_raw,
                            "sig": pair_sig,
                            "expired": False,
                        }
                        self._collision_warning_state[pair_key] = cst

                    elapsed = max(0.0, now_ts - float(cst["first_ts"]))
                    remaining_ttc = round(min(ttc_raw, float(cst["base_ttc"]) - elapsed), 1)
                    if cst.get("expired") or remaining_ttc <= 0.0 or elapsed >= col_timeout_sec:
                        cst["expired"] = True
                        continue

                    desc_a = str(trn_a.get("assigned_name") or trn_a.get("train_name") or el_a.id)
                    desc_b = str(trn_b.get("assigned_name") or trn_b.get("train_name") or el_b.id)
                    alert_msg = (
                        f"HEAD_ON WARNING: {desc_a} ({dir_a}) & {desc_b} ({dir_b}) "
                        f"on same track ({signals_between} signal(s), {sections_between} section(s) apart) ~{remaining_ttc}s to impact"
                    )

                    self.active_collisions.append({
                        "type": "HEAD_ON",
                        "train_a": desc_a,
                        "train_b": desc_b,
                        "focal_element": intermediate_elements[0] if intermediate_elements else el_a.id,
                        "signals_apart": signals_between,
                        "sections_apart": sections_between,
                        "distance_miles": round(dist_miles, 2),
                        "closing_speed_mph": round(closing_mph, 1),
                        "ttc_sec": remaining_ttc,
                        "elapsed_sec": round(elapsed, 1),
                        "timeout_sec": col_timeout_sec,
                        "message": alert_msg,
                    })

                    el_a._collision_warning = True
                    el_a._collision_details = alert_msg
                    el_b._collision_warning = True
                    el_b._collision_details = alert_msg
                    new_marked_ids.add(el_a.id)
                    new_marked_ids.add(el_b.id)
                    for mid_id in intermediate_elements:
                        mid_el = self.elements.get(mid_id)
                        if mid_el:
                            mid_el._collision_warning = True
                            mid_el._collision_details = alert_msg
                            new_marked_ids.add(mid_id)

        self._prev_collision_elem_ids = new_marked_ids
        if self._collision_warning_state:
            for old_k in [k for k in self._collision_warning_state if k not in active_pair_keys]:
                del self._collision_warning_state[old_k]

    def _refresh_green_paths_and_crossings(self, now: float):
        """Immediately updates middle-track gap occupancy, green route paths on tracks/turnouts, and crossing gates."""
        active_sig_spans: Set[str] = set()
        for t in list(self.train_scroller.get_trains_snapshot().values()):
            if not t.get("is_rf_train") and t.get("status") in ("Inferred", "Confirmed"):
                for sid in (t.get("_inferred_span_elements") or ()):
                    active_sig_spans.add(sid)
        TrainInferenceManager.evaluate_middle_track_gap_occupancy(
            self.elements, now, engine=self, active_sig_span_ids=active_sig_spans
        )
        idx = self._get_dispatch_index()
        signals = idx["signals"]
        track_turnouts = idx["track_turnouts"]
        gp_sig = (
            int(getattr(self, "_layout_bindings_ver", 0)),
            tuple(el._lamp_aspect for el in signals),
            tuple((el._state, el._hw_occupied, el._inferred_occupied, getattr(el, "_gap_inferred", False)) if el.elem_type == "turnout" else (el._hw_occupied, el._inferred_occupied, el._out_of_service, getattr(el, "_gap_inferred", False)) for el in track_turnouts),
        )
        if getattr(self, "_last_green_path_sig", None) != gp_sig:
            self._last_green_path_sig = gp_sig
            for el in track_turnouts:
                el._green_path = False
                el._green_path_dir = None

            elems = self.elements
            trace_fn = TrainInferenceManager.trace_signal_green_path
            jump_fn = self._resolve_through_jump
            for sig in signals:
                if sig.is_permissive and not sig.is_dark:
                    path = trace_fn(sig, elems, jump_fn)
                    if path:
                        for elem_id, elem_dir in path:
                            obj = elems.get(elem_id)
                            if isinstance(obj, (TrackSegment, Turnout)) and not obj.is_occupied:
                                obj._green_path = True
                                obj._green_path_dir = elem_dir

        for el in idx["crossing"]:
            occupied_nearby = any(getattr(self.elements.get(tid), "is_occupied", False) for tid in el.monitored_tracks)
            el.evaluate_gate_status(occupied_nearby, now)

    def _evaluate_system_logic(self, now: float, force: bool = True, force_fast: bool = True):
        if not force and self.train_logic_interval_sec > 0:
            if (now - self.last_train_eval_ts) < self.train_logic_interval_sec:
                fast_iv = float(getattr(self, "fast_logic_interval_sec", 0.15) or 0.0)
                last_fast = float(getattr(self, "_last_fast_logic_ts", 0.0) or 0.0)
                if (not force_fast) and fast_iv > 0.0 and last_fast > 0.0 and (now - last_fast) < fast_iv:
                    return
                self._last_fast_logic_ts = now
                self.train_scroller.prune_rf_trains(now=now)
                TrainInferenceManager.consolidate_occupied_track_trains(
                    elements=self.elements,
                    train_tracker=self.train_scroller,
                    now=now,
                    resolve_jump_fn=self._resolve_through_jump,
                )
                self._refresh_green_paths_and_crossings(now)
                if hasattr(self, "emp_panel"):
                    self.emp_panel.prune_stale(now)
                if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
                    self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
                return
        self.last_train_eval_ts = now
        self._last_fast_logic_ts = now
        if hasattr(self, "emp_panel"):
            self.emp_panel.prune_stale(now)

        TrainInferenceManager.evaluate_system_trains(
            elements=self.elements,
            train_tracker=self.train_scroller,
            now=now,
            inferred_timeout_sec=self.inferred_timeout_sec,
            get_signal_gps_fn=self.get_signal_gps,
            resolve_jump_fn=self._resolve_through_jump,
            engine=self,
        )

        for el in self._get_dispatch_index()["crossing"]:
            occupied_nearby = any(getattr(self.elements.get(tid), "is_occupied", False) for tid in el.monitored_tracks)
            el.evaluate_gate_status(occupied_nearby, now)
        self._detect_train_collisions(now=now)
        if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
            self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)

    def apply_rf_location_estimates(self, estimates: List[dict]) -> int:
        """Applies Banc multi-SDR RF estimates to TrainTracker and SpecialLocoTracker."""
        updated = self.train_scroller.apply_rf_location_estimates(estimates)
        if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
            sl_upd = self.special_loco_tracker.enrich_from_rf_estimates(estimates)
            self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
            if sl_upd:
                self._last_transmitted_signature = self._compute_logical_signature()
                self.broadcast_state(self.get_render_state())
        return updated

    def _trace_signal_green_path(self, sig: Signal) -> List[Tuple[str, str]]:
        return TrainInferenceManager.trace_signal_green_path(sig, self.elements, self._resolve_through_jump)

    def _extract_downstream_signals(self, sig: Signal, path: List[Tuple[str, str]]) -> List[str]:
        return TrainInferenceManager.extract_downstream_signals(sig, path, self.elements)

    def _are_elements_continuous(self, el1_id: str, el2_id: str, travel_dir: str) -> bool:
        return TrainInferenceManager.are_elements_continuous(el1_id, el2_id, travel_dir, self.elements, self._resolve_through_jump)

    def _is_path_reachable(self, start_id: str, target_id: str, travel_dir: str, max_depth: int = 6) -> bool:
        return TrainInferenceManager.is_path_reachable(start_id, target_id, travel_dir, self.elements, self._resolve_through_jump, max_depth)

    def _are_trains_on_same_continuous_path(self, trn1: dict, trn2: dict) -> Tuple[bool, bool]:
        return TrainInferenceManager.are_trains_on_same_continuous_path(trn1, trn2, self.elements, self._resolve_through_jump)

    def _merge_two_potential_trains(self, upstream_key: str, downstream_key: str):
        TrainInferenceManager.merge_two_potential_trains(self.train_scroller, upstream_key, downstream_key)

    def _merge_potential_trains_on_continuous_paths(self):
        TrainInferenceManager.merge_potential_trains_on_continuous_paths(self.train_scroller, self.elements, self._resolve_through_jump)

    def delete_train(self, train_key: str) -> dict:
        if train_key and train_key in getattr(self, "observed_trains", {}):
            return self.remove_observed_train(train_key)
        deleted = self.train_scroller.delete_train(train_key)
        if deleted:
            clear_ids = set(deleted.get("_inferred_span_elements") or ())
            if deleted.get("current_element_id"):
                clear_ids.add(deleted["current_element_id"])
            for cid in clear_ids:
                curr_el = self.elements.get(cid)
                if curr_el and not getattr(curr_el, "_gap_inferred", False):
                    curr_el._inferred_occupied = False
                    if hasattr(curr_el, "_inferred_confirmed"):
                        curr_el._inferred_confirmed = False
                    curr_el._train_name = None
                    curr_el._estimated_speed_mph = None
                    curr_el._train_direction = None
                    curr_el._is_dimmed = False
                    curr_el._inference_why = ""
            self._last_transmitted_signature = self._compute_logical_signature()
            self.broadcast_state(self.get_render_state())
            return {"ok": True, "deleted": deleted.get("train_key")}
        return {"ok": False, "error": f"Train '{train_key}' not found"}

    def assign_train_info(self, data_or_key: Any, assigned_id: Optional[Any] = None, assigned_name: Optional[str] = None) -> dict:
        if isinstance(data_or_key, dict):
            tkey = data_or_key.get("train_key") or data_or_key.get("train_name")
            assigned_id = data_or_key.get("assigned_id")
            assigned_name = data_or_key.get("assigned_name")
        else:
            tkey = str(data_or_key)
        res = self.train_scroller.assign_info(
            tkey,
            assigned_id=assigned_id,
            assigned_name=assigned_name,
            last_packets_by_wiu=self.last_packets_by_wiu
        )
        if isinstance(res, dict) and "error" not in res:
            curr_el = self.elements.get(res.get("current_element_id"))
            if curr_el:
                curr_el._train_name = res.get("assigned_name") or res.get("train_name")
            if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
            self._last_transmitted_signature = self._compute_logical_signature()
            self.broadcast_state(self.get_render_state())
        return res

    def _compute_logical_signature(self) -> tuple:
        parts: List[Any] = [self.version]
        append = parts.append
        for eid, el, kind in self._get_dispatch_index()["dynamic_sig_els"]:
            if kind == 0:
                append((
                    0, eid, el._hw_occupied, el._inferred_occupied, getattr(el, "_inferred_confirmed", False),
                    el._out_of_service, el._green_path, el._green_path_dir, el._train_name, el._train_direction,
                    el._estimated_speed_mph, el._collision_warning, el._packets_received, round(el._last_packet_ts, 3),
                ))
            elif kind == 1:
                append((
                    1, eid, el._state, el._hw_occupied, el._inferred_occupied, getattr(el, "_inferred_confirmed", False),
                    el._green_path, el._green_path_dir, el._collision_warning, el._packets_received, round(el._last_packet_ts, 3),
                ))
            elif kind == 2:
                append((2, eid, el._lamp_aspect, el._hw_occupied, el._packets_received, round(el._last_packet_ts, 3)))
            elif kind == 3:
                append((3, eid, el._gate_status, el._dtmf_active, el._last_dtmf_code, el._packets_received, round(el._last_packet_ts, 3)))
            elif kind == 4:
                append((4, eid, el.radio_id, el._packets_received, el._packets_relayed))
            elif kind == 5:
                append((5, eid, el.last_datetime_str, el._packets_received))
        if self.active_collisions:
            append(tuple(col["message"] for col in self.active_collisions))
        if self.scroller_enabled:
            append(("pkts", self.scroller.total_packets))
        if getattr(self, "address_table_enabled", False):
            append(("at", self.address_table.total_packets))
        if getattr(self, "train_scroller_enabled", False):
            ts_snap = self.train_scroller.get_trains_snapshot()
            append((
                "ts",
                len(ts_snap),
                tuple(
                    (
                        k, v.get("train_source"), v.get("status"), v.get("is_dimmed"), v.get("speed_str"),
                        v.get("direction"), v.get("is_receiving_packets"), v.get("assigned_name"), v.get("assigned_id"),
                        v.get("rssi_avg"), v.get("rssi_trend"), v.get("psi"), v.get("motion"), v.get("light_str"),
                        v.get("last_location"), v.get("loco_gps"), v.get("packets_received"),
                    )
                    for k, v in sorted(ts_snap.items())
                ),
            ))
        if getattr(self, "chat_enabled", False) or (hasattr(self, "chat_panel") and len(self.chat_panel.messages) > 0):
            append(("chat", self.chat_panel.total_messages, len(self.chat_panel.messages)))
        if getattr(self, "emp_panel_enabled", False) or (hasattr(self, "emp_panel") and len(self.emp_panel.conversations) > 0):
            append(("emp", self.emp_panel._version, self.emp_panel.tracking_enabled, len(self.emp_panel.conversations)))
        if hasattr(self, "special_loco_tracker") and (getattr(self, "special_locos_panel_enabled", False) or self.special_loco_tracker.enabled):
            append(("sl", self.special_loco_tracker._version, self.special_loco_tracker.enabled))
        append(("cache", len(self.packet_cache), getattr(self, "_ctc_history_seq", 0), getattr(self, "_wiu_research_seq", 0)))
        return tuple(parts)

    def _get_parser_index(self) -> _RuleParserIndex:
        cur = getattr(self, "_parser_index_cache", None)
        cur_key = (
            len(self.parsers),
            tuple((id(p), id(getattr(p, "rules", None))) for p in self.parsers),
        )
        if cur is None or cur.key != cur_key:
            cur = _RuleParserIndex(self.parsers)
            self._parser_index_cache = cur
        return cur

    def _append_raw_packet_log(self, hex_str: str, meta: Optional[dict]):
        if not getattr(self, "raw_packet_logging", False):
            return
        try:
            ch_log = meta.get("channel", 0) if meta else 0
            rssi_log = meta.get("rssi", -75.0) if meta else -75.0
            log_entry = {
                "timestamp": time.time(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "channel": ch_log,
                "rssi": round(rssi_log, 1) if isinstance(rssi_log, (int, float)) else rssi_log,
                "hex": hex_str,
                "raw_hex": hex_str,
            }
            with open(self.raw_log_filepath, "a", encoding="utf-8") as f_log:
                f_log.write(json.dumps(log_entry) + "\n")
            self.raw_log_count += 1
        except Exception as exc:
            self._engine_log("WARN", f"Failed writing raw packet log: {exc}")

    def ingest_raw_packet(
        self,
        raw_packet: Any,
        meta: Optional[dict] = None,
        defer_broadcast: bool = False,
    ) -> Optional[dict]:
        # Check Banc time-based deduplication: discard packets already seen based on time
        if meta and meta.get("source") == "BANC":
            banc_time = float(meta.get("stamp_received") or meta.get("timestamp") or meta.get("unix_ts") or 0.0)
            if banc_time > 0.0 and self.last_seen_banc_time > 0.0 and banc_time < (self.last_seen_banc_time - 0.001):
                self.last_ingest_status = "ALREADY_SEEN_TIME"
                return self.get_render_state()
            if banc_time > self.last_seen_banc_time:
                self.last_seen_banc_time = banc_time

        # Determine full raw hex string of incoming packet before and after transport stripping
        if isinstance(raw_packet, (bytes, bytearray)):
            # Strip optional binary/ASCII channel/RSSI header injected by Flux BEFORE hex encoding (only if not already stripped)
            if not (meta and meta.get("_prefix_stripped")):
                if len(raw_packet) > 10 and raw_packet[:4] == FLUX_BIN_HDR1:
                    mosfet_ch, rssi_val = FLUX_BIN_HDR1_STRUCT.unpack_from(raw_packet, 4)
                    meta = dict(meta or {})
                    meta["channel"] = mosfet_ch
                    meta["rssi"] = float(rssi_val)
                    raw_packet = bytes(raw_packet[10:])
                elif len(raw_packet) > 6 and raw_packet[:4] == FLUX_BIN_HDR0:
                    (mosfet_ch,) = FLUX_BIN_HDR0_STRUCT.unpack_from(raw_packet, 4)
                    meta = dict(meta or {})
                    meta["channel"] = mosfet_ch
                    raw_packet = bytes(raw_packet[6:])
                elif len(raw_packet) > 6 and raw_packet[:2] == b"CH" and raw_packet[2:5].isdigit():
                    if raw_packet[5:11] == b":RSSI=":
                        colon_idx = raw_packet.find(b":", 11)
                        if 11 < colon_idx <= 26:
                            try:
                                rssi_val = float(raw_packet[11:colon_idx])
                                mosfet_ch = int(raw_packet[2:5])
                                meta = dict(meta or {})
                                meta["channel"] = mosfet_ch
                                meta["rssi"] = rssi_val
                                raw_packet = bytes(raw_packet[colon_idx + 1:])
                            except ValueError:
                                pass
                    elif raw_packet[5:6] == b":":
                        mosfet_ch = int(raw_packet[2:5])
                        meta = dict(meta or {})
                        meta["channel"] = mosfet_ch
                        raw_packet = bytes(raw_packet[6:])
                    else:
                        m_ch = RE_CH_RSSI_BYTES.match(raw_packet)
                        if m_ch:
                            mosfet_ch = int(m_ch.group(1))
                            meta = dict(meta or {})
                            meta["channel"] = mosfet_ch
                            if m_ch.group(2):
                                try:
                                    meta["rssi"] = float(m_ch.group(2))
                                except ValueError:
                                    pass
                            raw_packet = bytes(raw_packet[m_ch.end():])
            orig_raw_hex = bytes(raw_packet).hex().upper()
        elif isinstance(raw_packet, str):
            m_ch = RE_CH_RSSI_STR.match(raw_packet)
            if m_ch:
                mosfet_ch = int(m_ch.group(1))
                meta = dict(meta or {})
                meta["channel"] = mosfet_ch
                if m_ch.group(2):
                    try:
                        meta["rssi"] = float(m_ch.group(2))
                    except ValueError:
                        pass
                raw_packet = raw_packet[m_ch.end():]
            clean_s = raw_packet.strip().replace(" ", "")
            if len(clean_s) >= 2 and len(clean_s) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in clean_s):
                orig_raw_hex = clean_s.upper()
                try:
                    raw_packet = bytes.fromhex(clean_s)
                except Exception:
                    pass
            else:
                orig_raw_hex = clean_s.encode("utf-8", errors="ignore").hex().upper()
        elif isinstance(raw_packet, dict):
            orig_raw_hex = (
                raw_packet.get("raw_hex")
                or raw_packet.get("_raw_hex_")
                or raw_packet.get("hex")
                or ""
            )
            if not orig_raw_hex and "bytes" in raw_packet and isinstance(raw_packet["bytes"], (bytes, bytearray)):
                orig_raw_hex = bytes(raw_packet["bytes"]).hex().upper()
            if not orig_raw_hex:
                orig_raw_hex = str(raw_packet).encode("utf-8", errors="ignore").hex().upper()
        else:
            orig_raw_hex = str(raw_packet).encode("utf-8", errors="ignore").hex().upper()

        # Also strip leading 'I' framing marker from MosFET ZMQ packets if present before raw bytes
        candidates = [raw_packet]
        if isinstance(raw_packet, (bytes, bytearray)) and raw_packet.startswith(b"I") and len(raw_packet) > 1:
            candidates.append(bytes(raw_packet[1:]))

        self.last_raw_hex = orig_raw_hex

        parsed_data = None
        if isinstance(raw_packet, dict) and (raw_packet.get("is_valid", True) or "_save_" in raw_packet or "_type_" in raw_packet or "_node_id_" in raw_packet):
            parsed_data = dict(raw_packet.get("data", raw_packet))
        # Unified hook for ApexBOSLatch (ATCS 900 MHz), ApexBOSFred (450 MHz EOT/HOT/DPU/RLC),
        # and ApexBOSVox (160 MHz AAR VHF Voice & DTMF grade crossing tones).
        # Arriving identically via Flux Multicast, Banc Cloud (hex-encoded envelope or raw + b2/b3), or direct ZMQ
        if not parsed_data and isinstance(raw_packet, (bytes, bytearray)):
            env_obj = None
            if len(raw_packet) > 2 and raw_packet[:2] in (b"A{", b"E{", b"B{"):
                try:
                    cand_env = json.loads(bytes(raw_packet[1:]).decode("utf-8"))
                    if isinstance(cand_env, dict) and cand_env.get("protocol") in ("atcs", "eot", "hot", "dpu", "dsu", "rlc", "bell", "dtmf"):
                        env_obj = cand_env
                except Exception:
                    env_obj = None
            elif meta:
                meta_b2 = int(meta.get("b2", 0) or 0)
                meta_proto = str(meta.get("protocol") or meta.get("b3") or "").strip().strip('"').lower()
                if meta_b2 == 1 or meta_proto == "atcs":
                    # Raw 12-byte ATCS payload fallback when stored without JSON envelope in Banc
                    try:
                        if len(raw_packet) >= 12:
                            import ApexBOSLatch as _latch_mod
                            w0 = int.from_bytes(raw_packet[0:4], "big")
                            w1 = int.from_bytes(raw_packet[4:8], "big")
                            w2 = int.from_bytes(raw_packet[8:12], "big")
                            env_obj = _latch_mod.parse_atcs_frame_words([w0, w1, w2])
                            if isinstance(env_obj, dict):
                                env_obj["channel"] = int(meta.get("channel") or 0)
                                env_obj["rssi"] = float(meta.get("rssi", -75.0))
                    except Exception:
                        env_obj = None
                elif meta_b2 == 2 or meta_proto in ("eot", "hot", "dpu", "dsu", "rlc", "fred"):
                    # Raw EOT/HOT/DPU/DSU/RLC payload fallback when stored without JSON envelope in Banc
                    try:
                        import ApexBOSFred as _fred_mod
                        ch_m = int(meta.get("channel") or 1)
                        if meta_proto in ("eot", "hot") or (meta_proto == "fred" and len(raw_packet) == 6):
                            if len(raw_packet) >= 6:
                                data45 = int.from_bytes(raw_packet[:6], "big") & ((1 << 45) - 1)
                                env_obj = _fred_mod.parse_fred_data45(data45, channel_id=ch_m)
                        elif meta_proto in ("dpu", "dsu"):
                            env_obj = _fred_mod.parse_dpu_payload(bytes(raw_packet), ch_m)
                        elif meta_proto == "rlc":
                            env_obj = _fred_mod.parse_rlc_payload(bytes(raw_packet), ch_m)
                        if isinstance(env_obj, dict):
                            env_obj["channel"] = ch_m
                            env_obj["rssi"] = float(meta.get("rssi", -75.0))
                    except Exception:
                        env_obj = None
                elif meta_b2 == 3 or meta_proto in ("bell", "dtmf"):
                    # Raw ASCII DTMF fallback when stored without JSON envelope in Banc
                    try:
                        code_txt = bytes(raw_packet).decode("ascii", errors="ignore").strip().upper()
                        code_txt = "".join(c for c in code_txt if c in "0123456789*#ABCD")
                        if code_txt:
                            ch_m = int(meta.get("channel") or 0)
                            env_obj = {
                                "protocol": "bell",
                                "type_name": "BELL_DTMF",
                                "dtmf_code": code_txt,
                                "code": code_txt,
                                "channel": ch_m,
                                "aar_channel": ch_m,
                                "rssi": float(meta.get("rssi", -75.0)),
                                "hex": code_txt.encode("ascii").hex().upper(),
                                "_scroll_ptc_": f"BELL DTMF Ch{ch_m:03d} | Code '{code_txt}'",
                                "is_valid": True,
                            }
                    except Exception:
                        env_obj = None

            if isinstance(env_obj, dict) and env_obj.get("protocol") in ("atcs", "eot", "hot", "dpu", "dsu", "rlc", "bell", "dtmf"):
                # Dedup identical aux frames arriving via both Flux multicast and direct local ZMQ
                # (Skip wall-clock suppression for BANC so rapid startup history bursts are never dropped)
                is_banc_src = bool(meta and meta.get("source") == "BANC")
                if not is_banc_src:
                    aux_key = (
                        str(env_obj.get("protocol")),
                        str(env_obj.get("hex") or ""),
                        int(env_obj.get("channel") or 0),
                    )
                    now_mono = time.monotonic()
                    prev_mono = self._aux_recent_seen.get(aux_key)
                    if prev_mono is not None and (now_mono - prev_mono) < max(0.05, min(0.35, float(self.dedup_ttl or 0.35))):
                        self.suppressed_frames_count += 1
                        self.last_ingest_status = "DUPLICATE_SEQ"
                        return None
                    self._aux_recent_seen[aux_key] = now_mono
                    if len(self._aux_recent_seen) > 256:
                        cutoff = now_mono - 2.0
                        self._aux_recent_seen = {k: v for k, v in self._aux_recent_seen.items() if v >= cutoff}

                proto_env = str(env_obj.get("protocol") or "").lower()
                if proto_env == "atcs" and self.atcs_decoder is not None:
                    # Always apply Engine's local config/atcs_rules.json (or default Spec 200 fallback)
                    parsed_data = self.atcs_decoder.decode(env_obj)
                elif proto_env in ("dpu", "dsu") and self.dsu_decoder is not None:
                    # Full DSU/DPU header, routing, power, brake, telemetry & alarm decoding
                    parsed_data = self.dsu_decoder.decode(env_obj)
                elif proto_env == "rlc" and self.rlc_decoder is not None:
                    # Look for config/rlc_rules.json; if missing, use existing fallback decoding
                    parsed_data = self.rlc_decoder.decode(env_obj)
                else:
                    parsed_data = dict(env_obj)
                parsed_data.setdefault("is_valid", True)
                if "hex" in parsed_data and parsed_data["hex"]:
                    orig_raw_hex = str(parsed_data["hex"]).upper()
                if "rssi" in parsed_data and (not meta or "rssi" not in meta):
                    meta = dict(meta or {})
                    meta["rssi"] = parsed_data["rssi"]
                if "channel" in parsed_data and (not meta or "channel" not in meta):
                    meta = dict(meta or {})
                    meta["channel"] = parsed_data["channel"]
        if not parsed_data:
            # Strictly respect configured parser order (specific rules first, generic catch-all last)
            # and stop immediately on the first valid match without reordering self.parsers.
            parser_idx = self._get_parser_index()
            for cand in candidates:
                if isinstance(cand, (bytes, bytearray)):
                    parsed_data = parser_idx.parse_first(cand)
                else:
                    for parser_obj in self.parsers:
                        try:
                            res = parser_obj.parse(cand)
                            if isinstance(res, dict) and res.get("is_valid"):
                                parsed_data = dict(res.get("data", res))
                                break
                        except Exception:
                            pass
                if parsed_data:
                    break
        if not parsed_data:
            self._append_raw_packet_log(orig_raw_hex, meta)
            self.last_ingest_status = "INVALID"
            self.last_parsed_packet = None
            raw_for_hex = candidates[-1] if candidates else raw_packet
            self.last_invalid_hex = orig_raw_hex
            self.scroller.add_invalid_packet(raw_for_hex, meta=meta)
            now_inv_ts = time.time()
            self.packet_cache.append({
                "is_valid": False,
                "raw_hex": orig_raw_hex,
                "timestamp": now_inv_ts,
                "channel": meta.get("channel", 0) if meta else 0,
                "rssi": meta.get("rssi", -75.0) if meta else -75.0,
                "status": "INVALID",
            })
            if self.scroller_enabled:
                if defer_broadcast:
                    self._pending_broadcast = True
                    if now_inv_ts > getattr(self, "_pending_broadcast_ts", 0.0):
                        self._pending_broadcast_ts = now_inv_ts
                    return None
                self._pending_broadcast = False
                self._last_broadcast_wall_ts = time.monotonic()
                self._last_transmitted_signature = self._compute_logical_signature()
                self.transmitted_frames_count += 1
                state = self.get_render_state()
                self.broadcast_state(state)
                return state
            return None

        parsed_data["timestamp"] = time.time()
        parsed_data["raw_hex"] = orig_raw_hex
        parsed_data["_raw_hex_"] = orig_raw_hex
        if meta:
            parsed_data["rssi"] = meta.get("rssi", -75.0)
            meta_ch = meta.get("channel")
            if meta_ch is not None and int(meta_ch) > 0:
                parsed_data["channel_meta"] = int(meta_ch)
                parsed_data["Channel"] = int(meta_ch)
            else:
                parsed_data["channel_meta"] = parsed_data.get("Channel", 0)
            parsed_data["is_locomotive"] = bool(parsed_data.get("is_locomotive", False) or meta.get("is_locomotive", False))
        else:
            parsed_data["rssi"] = -75.0
            parsed_data.setdefault("is_locomotive", False)

        # Sanitize decoded _loco_ (prevents UTF-8/binary garbage chars in Train Board names)
        if parsed_data.get("_loco_") is not None:
            clean_l = sanitize_loco_name(parsed_data.get("_loco_"))
            if clean_l:
                parsed_data["_loco_"] = clean_l
            else:
                parsed_data.pop("_loco_", None)
                if not str(parsed_data.get("loco_id") or "").strip():
                    parsed_data["is_locomotive"] = False

        # Fallback extraction: catch Class D / continuation packets (_emp_tail_, _addr_) carrying
        # clean locomotive addresses like l.<rr>+<NNNN> even when earlier rules matched
        if not (str(parsed_data.get("_loco_") or parsed_data.get("loco_id") or "").strip()):
            emp_tail_b = parsed_data.get("_emp_tail_")
            if emp_tail_b is not None:
                l_id, l_raw, _l_rr, clean_a = extract_loco_from_bytes(emp_tail_b, require_digits=True)
                if l_id:
                    parsed_data["_loco_"] = l_id
                    if l_raw:
                        parsed_data["_loco_raw_"] = l_raw
                    if clean_a and not parsed_data.get("_addr_"):
                        parsed_data["_addr_"] = clean_a
                    parsed_data["is_locomotive"] = True
            elif isinstance(parsed_data.get("_addr_"), str) and "l." in parsed_data["_addr_"].lower():
                l_id, l_raw, _l_rr = parse_loco_address_match(parsed_data["_addr_"], require_digits=True)
                if l_id:
                    parsed_data["_loco_"] = l_id
                    if l_raw:
                        parsed_data["_loco_raw_"] = l_raw
                    parsed_data["is_locomotive"] = True

        # Process Class D EMP messages (reassembly, PRIVATE redaction, src/dst conversation tracking, loco metadata)
        emp_res = None
        if hasattr(self, "emp_panel") and self.emp_panel is not None:
            emp_res = self.emp_panel.handle_parsed_packet(parsed_data, now=parsed_data["timestamp"])
            if isinstance(emp_res, dict):
                if emp_res.get("private"):
                    orig_raw_hex = parsed_data.get("raw_hex", "[PRIVATE EMP REDACTED]")
                    self.last_raw_hex = orig_raw_hex
                extra_emp = emp_res.get("extra")
                if isinstance(extra_emp, dict):
                    if extra_emp.get("speed_mph") is not None and parsed_data.get("speed_mph") is None:
                        parsed_data["speed_mph"] = extra_emp["speed_mph"]
                    if extra_emp.get("lat") is not None and parsed_data.get("lat") is None:
                        parsed_data["lat"] = extra_emp["lat"]
                    if extra_emp.get("lon") is not None and parsed_data.get("lon") is None:
                        parsed_data["lon"] = extra_emp["lon"]

        if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
            sl_hit = self.special_loco_tracker.ingest_packet(
                parsed_data,
                emp_res=emp_res,
                elements=self.elements,
                now=parsed_data["timestamp"],
            )
            if sl_hit and isinstance(emp_res, dict) and isinstance(emp_res.get("entry"), dict):
                e_ent = emp_res["entry"]
                e_ent["special_loco_key"] = sl_hit["key"]
                e_ent["special_loco_name"] = sl_hit["name"]
                e_ent["special_loco_color"] = sl_hit["color"]
                e_ent["special_loco_via"] = sl_hit["via"]
                if hasattr(self, "emp_panel"):
                    self.emp_panel._version += 1

        self._append_raw_packet_log(orig_raw_hex, meta)
        self.last_parsed_packet = parsed_data
        cache_copy = dict(parsed_data)
        cache_copy.pop("_emp_rest_bytes_", None)
        cache_copy.pop("_emp_tail_", None)
        self.packet_cache.append(cache_copy)

        # Save decoded packets that have an element "_save_" in their dictionary
        if self._should_save_packet(parsed_data):
            self.save_saved_packet(parsed_data, raw_hex=orig_raw_hex)

        if parsed_data.get("is_locomotive", False):
            # Never add locomotive frames to wayside WIU tables or wayside element states;
            # when a locomotive ID (_loco_ / loco_id) is decoded, track it on the Train Board.
            has_loco_id = bool(str(parsed_data.get("_loco_") or parsed_data.get("loco_id") or "").strip())
            if not has_loco_id:
                self.last_ingest_status = "LOCOMOTIVE_IGNORED"
                return None
            if not parsed_data.get("_hide_scroller_"):
                self.scroller.add_packet(parsed_data)
            self.train_scroller.check_packet(parsed_data)
            if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
                if defer_broadcast:
                    self._pending_special_loco_enrich = True
                else:
                    self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
            if defer_broadcast:
                self._pending_broadcast = True
                pkt_ts = float(parsed_data["timestamp"])
                if pkt_ts > getattr(self, "_pending_broadcast_ts", 0.0):
                    self._pending_broadcast_ts = pkt_ts
                self.last_ingest_status = "DEFERRED"
                return None
            sig = self._compute_logical_signature()
            if sig != self._last_transmitted_signature:
                self._last_transmitted_signature = sig
                self.transmitted_frames_count += 1
                self.last_ingest_status = "BROADCAST"
                self._pending_broadcast = False
                self._last_broadcast_wall_ts = time.monotonic()
                state = self.get_render_state()
                self.broadcast_state(state)
                return state
            self.suppressed_frames_count += 1
            self.last_ingest_status = "NO_STATE_CHANGE"
            return None
        if not self.address_table.check_and_update_sequence(parsed_data, self.rrdata):
            self.suppressed_frames_count += 1
            self.last_ingest_status = "DUPLICATE_SEQ"
            return None

        now_mono_rx = time.monotonic()
        wiu_node_id = parsed_data.get("_node_id_")
        raw_ctc_id = parsed_data.get("_ctc_id_") or parsed_data.get("ctc_id") or parsed_data.get("mcp_addr")
        in_research = bool(getattr(self, "research_mode", False))
        if raw_ctc_id is not None and str(raw_ctc_id).strip():
            cid_str = str(raw_ctc_id).strip()
            if in_research:
                self._record_ctc_packet_history(parsed_data, cid_str)
            else:
                cid_k = cid_str.lower()
                kc_k = extract_packet_kc(parsed_data) or "?"
                self.last_packets_by_ctc[cid_k] = parsed_data
                self._ctc_pkt_mono[cid_k] = now_mono_rx
                self.last_packets_by_ctc_kc[(cid_k, kc_k)] = parsed_data
                self._ctc_kc_pkt_mono[(cid_k, kc_k)] = now_mono_rx
        if wiu_node_id is not None:
            try:
                wiu_id_int = int(wiu_node_id)
                self.last_packets_by_wiu[wiu_id_int] = parsed_data
                self._wiu_pkt_mono[wiu_id_int] = now_mono_rx
                if in_research:
                    self._record_wiu_packet_history(parsed_data, wiu_id_int)
            except (ValueError, TypeError):
                pass
            pkt_name = (
                parsed_data.get("_wiu_name_")
                or parsed_data.get("wiu_name")
                or parsed_data.get("_node_name_")
                or parsed_data.get("node_name")
                or parsed_data.get("name")
                or self.get_layout_wiu_name(wiu_node_id)
            )
            pkt_lat = parsed_data.get("lat") if parsed_data.get("lat") is not None else parsed_data.get("latitude")
            pkt_lon = parsed_data.get("lon") if parsed_data.get("lon") is not None else parsed_data.get("longitude")
            pkt_gps = parsed_data.get("gps")
            pkt_ctc = (
                parsed_data.get("_ctc_id_")
                or parsed_data.get("ctc_id")
                or parsed_data.get("_ctc_addresses_")
                or parsed_data.get("ctc_addresses")
            )
            pkt_has_ctc = bool(parsed_data.get("has_ctc")) or bool(pkt_ctc)
            self._record_wiu_info(
                wiu_node_id,
                name=pkt_name,
                gps=pkt_gps,
                lat=pkt_lat,
                lon=pkt_lon,
                has_ctc=pkt_has_ctc,
                ctc_addresses=pkt_ctc,
                overwrite_gps=(pkt_gps is not None or (pkt_lat is not None and pkt_lon is not None)),
                refresh_on_seen=True,
            )
        if not parsed_data.get("_hide_scroller_"):
            self.scroller.add_packet(parsed_data)
        self.train_scroller.check_packet(parsed_data)
        if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
            if defer_broadcast:
                self._pending_special_loco_enrich = True
            else:
                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
        self._dispatch_packet_to_elements(parsed_data)

        if defer_broadcast:
            self._pending_broadcast = True
            pkt_ts = float(parsed_data["timestamp"])
            if pkt_ts > getattr(self, "_pending_broadcast_ts", 0.0):
                self._pending_broadcast_ts = pkt_ts
            if str(parsed_data.get("protocol") or "").strip().lower() in ("bell", "dtmf"):
                self._pending_force_fast = True
            self.last_ingest_status = "DEFERRED"
            return None

        return self._finalize_ingest_broadcast(parsed_data["timestamp"], force_logic=False, force_fast=True)

    def _finalize_ingest_broadcast(
        self,
        eval_ts: float,
        force_logic: bool = False,
        force_fast: bool = False,
    ) -> Optional[dict]:
        self._pending_broadcast = False
        pending_fast = bool(getattr(self, "_pending_force_fast", False))
        self._pending_force_fast = False
        self._last_broadcast_wall_ts = time.monotonic()
        self.prune_stale_caches(now_mono=self._last_broadcast_wall_ts)
        self._evaluate_system_logic(eval_ts, force=force_logic, force_fast=(force_fast or pending_fast))
        if getattr(self, "_pending_special_loco_enrich", False):
            self._pending_special_loco_enrich = False
            if hasattr(self, "special_loco_tracker") and self.special_loco_tracker.enabled:
                self.special_loco_tracker.enrich_from_train_records(self.train_scroller.get_trains_snapshot(), elements=self.elements)
        sig = self._compute_logical_signature()
        if sig != self._last_transmitted_signature:
            self._last_transmitted_signature = sig
            self.transmitted_frames_count += 1
            self.last_ingest_status = "BROADCAST"
            state = self.get_render_state()
            self.broadcast_state(state)
            return state
        else:
            self.suppressed_frames_count += 1
            self.last_ingest_status = "NO_STATE_CHANGE"
            return None

    def flush_pending_broadcast(
        self,
        force_logic: bool = False,
        min_interval_sec: Optional[float] = None,
    ) -> Optional[dict]:
        """Flushes deferred ingest state evaluation and state broadcast if due.

        When `min_interval_sec` > 0 and `force_logic` is False, coalesces bursts so
        renders/broadcasts occur at most once per `min_interval_sec`.
        """
        if not getattr(self, "_pending_broadcast", False) and not force_logic:
            return None
        if min_interval_sec is not None and min_interval_sec > 0.0 and not force_logic:
            now_mono = time.monotonic()
            last_mono = float(getattr(self, "_last_broadcast_wall_ts", 0.0) or 0.0)
            if last_mono > 0.0 and (now_mono - last_mono) < min_interval_sec:
                return None
        eval_ts = float(getattr(self, "_pending_broadcast_ts", 0.0) or time.time())
        return self._finalize_ingest_broadcast(eval_ts, force_logic=force_logic, force_fast=False)

    def set_research_mode(self, enabled: bool) -> bool:
        """
        Switches Engine between Simple Monitoring Mode (`False`, default) and WIU/CTC Research Mode (`True`).
        In Simple Monitoring Mode, WIU/CTC bit-history recording, correlation, corridor chains, and
        discovery exports are skipped for maximum packet-processing and rendering performance.
        """
        self.research_mode = bool(enabled)
        self._export_wiu_research_cache = None
        self._export_ctc_hist_cache = None
        self._last_transmitted_signature = None
        mode_lbl = "WIU/CTC RESEARCH" if self.research_mode else "SIMPLE MONITORING"
        self._engine_log("INFO", f"Operating mode switched to: {mode_lbl}")
        self.broadcast_state(self.get_render_state())
        return self.research_mode

    def apply_temp_override(self, ovr: dict):
        eid = ovr.get("id")
        if not eid or eid not in self.elements:
            return
        el = self.elements[eid]
        # Layout design: heads of one mast (same protected element + same rear track, different head position)
        # share the same WIU id and bit set -> propagate WIU/signal-bit applies to every sibling head.
        if isinstance(el, Signal) and not ovr.get("_via_sibling") and ("wiu_id" in ovr or "sig_bit_offset" in ovr):
            for sb in self._signal_sibling_map().get(eid, ()):
                sub_ovr: Dict[str, Any] = {"id": sb, "_via_sibling": eid}
                for k_s in ("wiu_id", "sig_bit_offset"):
                    if k_s in ovr:
                        sub_ovr[k_s] = ovr[k_s]
                self.apply_temp_override(sub_ovr)
        if eid not in self._orig_element_bindings:
            self._orig_element_bindings[eid] = {
                "wiu_id": getattr(el, "wiu_id", None),
                "has_occ_bit": getattr(el, "has_occ_bit", False),
                "occ_bit_offset": getattr(el, "occ_bit_offset", None),
                "cmd_bit_offset": getattr(el, "cmd_bit_offset", None),
                "sig_bit_offset": getattr(el, "sig_bit_offset", None),
                "ctc_id": getattr(el, "ctc_id", ""),
                "ctc_rules": getattr(el, "ctc_rules", ""),
                "railroads": getattr(el, "railroads", ""),
                "subdivisions": getattr(el, "subdivisions", ""),
            }
        if "wiu_id" in ovr:
            el.wiu_id = int(ovr["wiu_id"]) if ovr["wiu_id"] not in (None, "") else None
        if "occ_bit_offset" in ovr and hasattr(el, "occ_bit_offset"):
            v = ovr["occ_bit_offset"]
            el.occ_bit_offset = int(v) if v not in (None, "") else None
            if hasattr(el, "has_occ_bit"):
                el.has_occ_bit = el.occ_bit_offset is not None
        if "cmd_bit_offset" in ovr and hasattr(el, "cmd_bit_offset"):
            v = ovr["cmd_bit_offset"]
            el.cmd_bit_offset = int(v) if v not in (None, "") else None
        if "sig_bit_offset" in ovr and hasattr(el, "sig_bit_offset"):
            v = ovr["sig_bit_offset"]
            el.sig_bit_offset = int(v) if v not in (None, "") else None
        if "ctc_id" in ovr and hasattr(el, "ctc_id"):
            v = ovr["ctc_id"]
            el.ctc_id = "" if v in (None, "") else str(v).strip()
        if "ctc_rules" in ovr and hasattr(el, "ctc_rules"):
            v = ovr["ctc_rules"]
            el.ctc_rules = "" if v in (None, "") else str(v).strip()
        if "railroads" in ovr and hasattr(el, "railroads"):
            v = ovr["railroads"]
            el.railroads = "" if v in (None, "") else str(v).strip()
            self._refresh_observed_train_corridors()
        if "subdivisions" in ovr and hasattr(el, "subdivisions"):
            v = ovr["subdivisions"]
            el.subdivisions = "" if v in (None, "") else str(v).strip()
            self._refresh_observed_train_corridors()
        if el.wiu_id is not None and int(el.wiu_id) in self.last_packets_by_wiu:
            el.process_packet(self.last_packets_by_wiu[int(el.wiu_id)], self)
        self._replay_ctc_packets_for_element(el)
        # Persist user-applied bindings as confirmed ground truth (survives deleting observed signal/train entries!)
        if not hasattr(self, "confirmed_element_overrides"):
            self.confirmed_element_overrides = {}
        prev_conf = self.confirmed_element_overrides.get(eid) or {}
        applied_flds = list(prev_conf.get("applied_fields") or [])
        for k_f in ("wiu_id", "sig_bit_offset", "occ_bit_offset", "cmd_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions"):
            if k_f in ovr and hasattr(el, k_f) and k_f not in applied_flds:
                applied_flds.append(k_f)
        self.confirmed_element_overrides[eid] = {
            "elem_id": eid,
            "elem_type": el.elem_type,
            "ground_truth": True,
            "via_sibling": ovr.get("_via_sibling"),
            "applied_fields": applied_flds,
            "position": getattr(el, "position", None) if isinstance(el, Signal) else None,
            "wiu_id": getattr(el, "wiu_id", None),
            "sig_bit_offset": getattr(el, "sig_bit_offset", None),
            "occ_bit_offset": getattr(el, "occ_bit_offset", None),
            "has_occ_bit": bool(getattr(el, "has_occ_bit", False)),
            "cmd_bit_offset": getattr(el, "cmd_bit_offset", None),
            "ctc_id": getattr(el, "ctc_id", "") or "",
            "ctc_rules": getattr(el, "ctc_rules", "") or "",
            "railroads": getattr(el, "railroads", "") or "",
            "subdivisions": getattr(el, "subdivisions", "") or "",
            "confirmed_ts": round(time.time(), 3),
        }
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        if hasattr(self, "_sync_address_table_layout_protections"):
            self._sync_address_table_layout_protections()
        self._refresh_observed_train_corridors()
        self._evaluate_system_logic(time.time())
        self.broadcast_state(self.get_render_state())

    def _clear_element_stale_runtime(self, el: BaseElement):
        """Resets cached PTC/CTC runtime flags on an element after clearing or reverting bindings."""
        if getattr(el, "wiu_id", None) is None:
            el._last_ptc_ts = 0.0
            if getattr(el, "_status_source", "") == "ptc":
                el._status_source = ""
                el._last_packet_ts = 0.0
                if hasattr(el, "_hw_occupied"):
                    el._hw_occupied = False
                    el._hw_occupied_since_ts = 0.0
                if hasattr(el, "_raw_occ_val"):
                    el._raw_occ_val = None
                if hasattr(el, "_state"):
                    el._state = 0
                    el._out_of_corr = False
                    el._raw_switch_val = None
                if hasattr(el, "_signal_val"):
                    el._signal_val = 32
                    el._raw_aspect_str = "gray"
                    el._lamp_aspect = "gray"
        elif isinstance(el, Signal) and getattr(el, "sig_bit_offset", None) is None:
            el._signal_val = 32
            el._raw_aspect_str = "gray"
            el._lamp_aspect = "gray"
        elif isinstance(el, Turnout) and getattr(el, "cmd_bit_offset", None) is None and getattr(el, "_status_source", "") == "ptc":
            el._state = 0
            el._out_of_corr = False
            el._raw_switch_val = None
        if not str(getattr(el, "ctc_id", "") or "").strip():
            el._ctc_k_int = None
            el._ctc_c_int = None
            if hasattr(el, "_ctc_k_hex"):
                el._ctc_k_hex = ""
            if hasattr(el, "_ctc_c_hex"):
                el._ctc_c_hex = ""
            el._last_ctc_ts = 0.0
            if getattr(el, "_status_source", "") == "ctc":
                el._status_source = ""
                el._last_packet_ts = 0.0
                if hasattr(el, "_hw_occupied"):
                    el._hw_occupied = False
                    el._hw_occupied_since_ts = 0.0
                if hasattr(el, "_raw_occ_val"):
                    el._raw_occ_val = None
                if hasattr(el, "_state"):
                    el._state = 0
                    el._out_of_corr = False
                if hasattr(el, "_signal_val"):
                    el._signal_val = 32
                    el._raw_aspect_str = "gray"
                    el._lamp_aspect = "gray"

    def _apply_binding_restore(self, eid: str, fields: Tuple[str, ...]) -> bool:
        """Restores `fields` on `eid` from `_orig_element_bindings` (or clears to default if unrecorded)."""
        el = self.elements.get(eid)
        if el is None:
            return False
        orig = self._orig_element_bindings.get(eid)
        defaults = {
            "wiu_id": None, "has_occ_bit": False, "occ_bit_offset": None,
            "cmd_bit_offset": None, "sig_bit_offset": None,
            "ctc_id": "", "ctc_rules": "", "railroads": "", "subdivisions": "",
        }
        for k in fields:
            if not hasattr(el, k):
                continue
            val = orig[k] if (orig is not None and k in orig) else defaults.get(k)
            setattr(el, k, val)
        if hasattr(el, "has_occ_bit") and hasattr(el, "occ_bit_offset"):
            if orig is not None and "occ_bit_offset" in fields and "has_occ_bit" in orig:
                el.has_occ_bit = bool(orig["has_occ_bit"])
            elif el.occ_bit_offset is None:
                el.has_occ_bit = False
        self._clear_element_stale_runtime(el)
        if el.wiu_id is not None and int(el.wiu_id) in self.last_packets_by_wiu:
            el.process_packet(self.last_packets_by_wiu[int(el.wiu_id)], self)
        self._replay_ctc_packets_for_element(el)
        # Update confirmed ground truth and _orig_element_bindings bookkeeping
        if hasattr(self, "confirmed_element_overrides") and eid in self.confirmed_element_overrides:
            crec = self.confirmed_element_overrides[eid]
            rem_flds = [f for f in (crec.get("applied_fields") or []) if f not in fields]
            if not rem_flds:
                self.confirmed_element_overrides.pop(eid, None)
            else:
                crec["applied_fields"] = rem_flds
                crec["wiu_id"] = getattr(el, "wiu_id", None)
                crec["sig_bit_offset"] = getattr(el, "sig_bit_offset", None)
                crec["occ_bit_offset"] = getattr(el, "occ_bit_offset", None)
                crec["has_occ_bit"] = bool(getattr(el, "has_occ_bit", False))
                crec["cmd_bit_offset"] = getattr(el, "cmd_bit_offset", None)
                crec["ctc_id"] = getattr(el, "ctc_id", "") or ""
                crec["ctc_rules"] = getattr(el, "ctc_rules", "") or ""
                crec["railroads"] = getattr(el, "railroads", "") or ""
                crec["subdivisions"] = getattr(el, "subdivisions", "") or ""
        if orig is not None and all(getattr(el, k, None) == orig.get(k) for k in orig if hasattr(el, k)):
            self._orig_element_bindings.pop(eid, None)
        return True

    def revert_temp_override(self, eid: Optional[str]):
        if not eid or eid not in self._orig_element_bindings or eid not in self.elements:
            return
        targets = [eid]
        for ceid, crec in list((getattr(self, "confirmed_element_overrides", None) or {}).items()):
            if isinstance(crec, dict) and crec.get("via_sibling") == eid and ceid in self.elements:
                targets.append(ceid)
        all_flds = ("wiu_id", "has_occ_bit", "occ_bit_offset", "cmd_bit_offset", "sig_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions")
        for tid in targets:
            self._apply_binding_restore(tid, all_flds)
            self._orig_element_bindings.pop(tid, None)
            if hasattr(self, "confirmed_element_overrides"):
                self.confirmed_element_overrides.pop(tid, None)
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._refresh_observed_train_corridors()
        self._evaluate_system_logic(time.time())
        self.broadcast_state(self.get_render_state())

    def clear_applied_binding(self, eid: Optional[str], scope: str = "all") -> dict:
        """
        Clears a user-applied WIU (`scope='wiu'`), CTC (`scope='ctc'`), or all bindings (`scope='all'`)
        on element `eid` (and any same-mast sibling heads applied `via_sibling`), restoring original
        layout values and removing them from confirmed ground truth.
        """
        sid = str(eid or "").strip()
        if not sid or sid not in self.elements:
            return {"ok": False, "error": f"Element '{sid}' not found"}
        sc = str(scope or "all").strip().lower()
        if sc == "wiu":
            flds: Tuple[str, ...] = ("wiu_id", "has_occ_bit", "occ_bit_offset", "cmd_bit_offset", "sig_bit_offset")
        elif sc == "ctc":
            flds = ("ctc_id", "ctc_rules")
        else:
            sc = "all"
            flds = ("wiu_id", "has_occ_bit", "occ_bit_offset", "cmd_bit_offset", "sig_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions")

        targets = [sid]
        if sc in ("wiu", "all") and isinstance(self.elements.get(sid), Signal):
            for sb in self._signal_sibling_map().get(sid, ()):
                crec = (getattr(self, "confirmed_element_overrides", None) or {}).get(sb)
                if isinstance(crec, dict) and crec.get("via_sibling") == sid:
                    targets.append(sb)
        cleared: List[str] = []
        for tid in targets:
            if self._apply_binding_restore(tid, flds):
                cleared.append(tid)
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._refresh_observed_train_corridors()
        self._evaluate_system_logic(time.time())
        self.broadcast_state(self.get_render_state())
        return {"ok": True, "elem_id": sid, "scope": sc, "cleared": cleared}

    def reset_research_and_revert_layout(self) -> dict:
        """
        "Start Over": reverts every temporarily applied/overridden element binding back to the
        original layout and discards all accumulated WIU/CTC discovery history, correlations,
        corridors, observed trains/signals, and turnout passage records.
        """
        all_flds = ("wiu_id", "has_occ_bit", "occ_bit_offset", "cmd_bit_offset", "sig_bit_offset", "ctc_id", "ctc_rules", "railroads", "subdivisions")
        reverted = 0
        for eid in list(self._orig_element_bindings.keys()):
            if self._apply_binding_restore(eid, all_flds):
                reverted += 1
        self._orig_element_bindings.clear()
        self.confirmed_element_overrides.clear()

        for oid in list(self.observed_trains.keys()):
            self.train_scroller.delete_train(oid)
        self.observed_trains.clear()
        self.standalone_observed_signals.clear()

        self.wiu_change_history.clear()
        self.ctc_packet_history.clear()
        self._ctc_history_seq = 0
        self.wiu_change_timeline.clear()
        self.wiu_ctc_correlations.clear()
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._wiu_beacon_seq = 0
        self._wiu_corridor_seq = 0
        self._wiu_analysis_cache.clear()
        self._wiu_sig_scoring_cache.clear()
        self._sig_wiu_pair_cache.clear()
        self._scored_corrs_cache = None
        self._corridor_chains_cache = None
        self._standalone_sig_match_key = None
        self._export_ctc_hist_cache = None
        self._export_wiu_research_cache = None
        self._layout_rr_subdiv_cache = None
        self._ctc_last_bits_by_key.clear()
        if hasattr(self, "_ctc_last_int_by_key"):
            self._ctc_last_int_by_key.clear()
        if hasattr(self, "_ctc_ever_changed_bits"):
            self._ctc_ever_changed_bits.clear()
        if hasattr(self, "_turnout_passage_truth"):
            self._turnout_passage_truth.clear()
        self._wiu_research_start_ts = None
        self._wiu_research_last_ts = 0.0
        self._wiu_change_counts.clear()
        self._ctc_change_counts.clear()
        self._wiu_wave_events.clear()
        self._wiu_last_wave_ts.clear()
        self._wiu_wave_counts.clear()
        self.wiu_corridor_edges.clear()
        self._learned_dir_wiu_trend.clear()
        self._learned_track_wius.clear()
        self._next_obs_train_num = 1
        self._pinned_research_wiu_ids.clear()
        self._pinned_research_ctc_ids.clear()
        for wrec in self.address_table.wius.values():
            if isinstance(wrec, dict):
                wrec["suggested_ctc_id"] = ""
                wrec["change_count"] = 0

        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self._evaluate_system_logic(time.time())
        self.broadcast_state(self.get_render_state())
        return {"ok": True, "reverted_count": reverted}

    def _record_ctc_packet_history(self, parsed_data: dict, cid_raw: str):
        """Records compact per-CTC-ID packet history (last 8 packets) for Viewer CTC Bits panel & replay."""
        now_m = time.monotonic()
        cid_key = cid_raw.lower()
        self.last_packets_by_ctc[cid_key] = parsed_data
        self._ctc_pkt_mono[cid_key] = now_m
        kc = extract_packet_kc(parsed_data) or "?"
        self.last_packets_by_ctc_kc[(cid_key, kc)] = parsed_data
        self._ctc_kc_pkt_mono[(cid_key, kc)] = now_m

        ctc_int, ctc_bits = BaseElement._extract_ctc_rules_int_and_width(parsed_data)
        tokens: List[str] = []
        if ctc_int is None:
            tokens = sorted(BaseElement._extract_ctc_tokens(parsed_data))[:24]
            if not tokens and parsed_data.get("protocol") != "atcs":
                return

        hex_digits = (max(8, int(ctc_bits or 128)) + 3) // 4
        bits_hex = f"{int(ctc_int):0{hex_digits}X}" if ctc_int is not None else ""
        bits_sig = bits_hex if bits_hex else ",".join(tokens)
        prev_sig = self._ctc_last_bits_by_key.get((cid_key, kc))
        # Only create a history row when any bit (for this K/C stream) actually changes.
        if prev_sig is not None and prev_sig == bits_sig:
            return
        entry = {
            "ts": round(float(parsed_data.get("timestamp", time.time())), 3),
            "kc": kc,
            "ctc_id": cid_raw,
            "bits_hex": bits_hex,
            "bit_width": int(ctc_bits) if ctc_int is not None else 0,
            "str_rules": str(parsed_data.get("_str_rules_") or "")[:120],
            "channel": int(parsed_data.get("channel_meta") or parsed_data.get("Channel") or 0),
            "rssi": round(float(parsed_data["rssi"]), 1) if parsed_data.get("rssi") is not None else None,
            "tokens": tokens,
        }
        dq = self.ctc_packet_history.get(cid_key)
        if dq is None:
            dq = deque(maxlen=35)
            self.ctc_packet_history[cid_key] = dq
        dq.append(entry)
        self._ctc_history_seq = int(getattr(self, "_ctc_history_seq", 0)) + 1
        if len(self.ctc_packet_history) > 256:
            pinned_ctcs = set(getattr(self, "_pinned_research_ctc_ids", ()))
            evict_key = next(
                (k for k in self.ctc_packet_history if k != cid_key and k not in pinned_ctcs and not any(ctc_id_matches(p, k) for p in pinned_ctcs)),
                None,
            )
            if evict_key is not None:
                self.ctc_packet_history.pop(evict_key, None)
                self._ctc_change_counts.pop(evict_key, None)
                for ck_sub in [k for k in self._ctc_last_bits_by_key if k[0] == evict_key]:
                    self._ctc_last_bits_by_key.pop(ck_sub, None)
                if hasattr(self, "_ctc_last_int_by_key"):
                    for ck_sub in [k for k in self._ctc_last_int_by_key if k[0] == evict_key]:
                        self._ctc_last_int_by_key.pop(ck_sub, None)
                if hasattr(self, "_ctc_ever_changed_bits"):
                    for ck_sub in [k for k in self._ctc_ever_changed_bits if str(k[0]).lower() == evict_key]:
                        self._ctc_ever_changed_bits.pop(ck_sub, None)

        # Record CTC payload changes in the unified WIU/CTC timeline and correlate with recent WIU flips
        if not hasattr(self, "_ctc_last_int_by_key"):
            self._ctc_last_int_by_key = {}
        if not hasattr(self, "_ctc_ever_changed_bits"):
            self._ctc_ever_changed_bits = {}
        if prev_sig != bits_sig:
            prev_int = self._ctc_last_int_by_key.get((cid_key, kc))
            diff_tokens: List[str] = []
            if ctc_int is not None and prev_int is not None:
                n_bytes = max(1, min(16, (int(ctc_bits or 128) + 7) // 8))
                cur_b = (int(ctc_int) & ((1 << (n_bytes * 8)) - 1)).to_bytes(n_bytes, "big")
                prv_b = (int(prev_int) & ((1 << (n_bytes * 8)) - 1)).to_bytes(n_bytes, "big")
                ev_set = self._ctc_ever_changed_bits.setdefault((cid_raw, kc), set())
                for b_idx in range(n_bytes):
                    xv = cur_b[b_idx] ^ prv_b[b_idx]
                    if not xv:
                        continue
                    for bit_o in range(1, 9):
                        m = 1 << (bit_o - 1)
                        if xv & m:
                            tok_nm = f"{kc}{b_idx + 1}{bit_o}"
                            ev_set.add(tok_nm)
                            sign = "+" if (cur_b[b_idx] & m) else "-"
                            diff_tokens.append(f"{sign}{tok_nm}")
            if ctc_int is not None:
                self._ctc_last_int_by_key[(cid_key, kc)] = int(ctc_int)
            self._ctc_last_bits_by_key[(cid_key, kc)] = bits_sig
            ev_ts = float(entry["ts"])
            if prev_sig is not None or bits_sig:
                if self._wiu_research_start_ts is None or ev_ts < self._wiu_research_start_ts:
                    self._wiu_research_start_ts = ev_ts
                if ev_ts > self._wiu_research_last_ts:
                    self._wiu_research_last_ts = ev_ts
                self._ctc_change_counts[cid_raw] = int(self._ctc_change_counts.get(cid_raw, 0)) + 1
                diff_str = ",".join(diff_tokens[:8]) + (".." if len(diff_tokens) > 8 else "")
                base_sum = entry["str_rules"] or (",".join(tokens[:6]) if tokens else bits_sig[:16])
                summary_str = f"Δ[{diff_str}] {base_sum}" if diff_str else base_sum
                self.wiu_change_timeline.append({
                    "ts": round(ev_ts, 3),
                    "kind": "CTC",
                    "id": cid_raw,
                    "kc": kc,
                    "summary": summary_str[:64],
                    "changed_bits": diff_tokens[:16],
                    "base_bits": int(entry["bit_width"] or 128),
                    "channel": entry["channel"],
                    "rssi": entry["rssi"],
                })
                self._correlate_ctc_event_with_wius(cid_raw, ev_ts, kc=kc)
                self._monitor_observed_trains_on_ctc_change(cid_raw, ev_ts, kc=kc, summary_str=summary_str, parsed_data=parsed_data, changed_bits=list(diff_tokens))

    def _get_signal_table_for_wiu(self, wiu_id: Optional[int]) -> Dict[int, str]:
        """Returns the cached signal aspect lookup table for `wiu_id` (signals_NNN.json or default)."""
        # Trigger standard lazy table load via lookup_signal_aspect
        self.lookup_signal_aspect(wiu_id, 30)
        if wiu_id is not None:
            wiu_str = str(wiu_id)
            nnn = wiu_str[1:4] if len(wiu_str) >= 4 else "default"
            if nnn in self.signal_tables_cache:
                return self.signal_tables_cache[nnn]
        return self.signal_tables_cache.get("default", DEFAULT_SIGNAL_TABLE)

    def _wiu_ctc_rr_subdiv_affinity(self, wiu_id: int, ctc_id: str) -> Tuple[bool, bool, bool]:
        """
        Checks Railroad / Subdivision compatibility & site/CP number affinity between a WIU and CTC ID.
        Returns `(compatible, same_rr_and_subdiv, same_site_code)`:
          - Rejects (`compatible=False`) if both sides have known RR or Subdiv that explicitly disagree.
          - Sets `same_site_code=True` when e.g. `up.359003.01.wdc` / `w.up.359003.01` (SUB=359, site 003)
            matches WIU `780235900303` (`7` + RR `802` + SUB `359` + CP/WIU `00303`).
        """
        wi = extract_wiu_rr_and_subdiv(wiu_id, self.rrdata)
        ci = extract_ctc_rr_and_subdiv(ctc_id, rrdata=self.rrdata)
        w_rr_nm = str(wi.get("rr_name") or "").upper()
        w_rr_id = wi.get("rr_id")
        w_sub = wi.get("subdiv_id")
        w_dev = wi.get("device_id")

        c_rr_nms = [str(x).upper() for x in (ci.get("rr_names") or []) if x]
        c_known_rrs = [cn for cn in c_rr_nms if _is_known_rr_name(cn, self.rrdata)]
        c_rr_ids = [int(x) for x in (ci.get("rr_ids") or []) if x is not None]
        c_subs = [int(x) for x in (ci.get("subdiv_ids") or []) if x is not None]
        c_dev = ci.get("device_id")

        rr_match = False
        if (w_rr_nm and _is_known_rr_name(w_rr_nm, self.rrdata)) or w_rr_id is not None:
            if c_known_rrs or c_rr_ids:
                rr_ok = (
                    (w_rr_nm and any(_rr_names_equivalent(w_rr_nm, cn) for cn in c_known_rrs))
                    or (w_rr_id is not None and int(w_rr_id) in c_rr_ids)
                )
                if not rr_ok:
                    return False, False, False
                rr_match = True

        sub_match = False
        if w_sub is not None and c_subs:
            if int(w_sub) not in c_subs:
                return False, False, False
            sub_match = True

        same_site = False
        if w_dev is not None and c_dev is not None and (rr_match or sub_match):
            w_dev_i = int(w_dev)
            c_dev_i = int(c_dev)
            if w_dev_i == c_dev_i or (w_dev_i >= 100 and (w_dev_i // 100) == c_dev_i):
                same_site = True
            else:
                w_dev_s = str(wiu_id)[7:] if len(str(wiu_id)) > 7 else str(w_dev_i)
                c_site_s = str(ci.get("site_code") or "")
                if c_site_s and w_dev_s.startswith(c_site_s):
                    same_site = True

        return True, bool(rr_match and sub_match), same_site

    def _bump_wiu_ctc_correlation(self, wiu_id: int, ctc_id: str, signed_dt: float, ts: float, kc: str = "?"):
        """Records a signed-lag (ts_ctc - ts_wiu) co-occurrence for statistical Lift / sigma_dt / IDF scoring."""
        if not ctc_id:
            return
        compat, _same_rs, _same_site = self._wiu_ctc_rr_subdiv_affinity(int(wiu_id), ctc_id)
        if not compat:
            return
        cmap = self.wiu_ctc_correlations.setdefault(int(wiu_id), {})
        rec = cmap.get(ctc_id)
        if rec is None:
            dts = deque(maxlen=32)
            dts.append(round(float(signed_dt), 3))
            cmap[ctc_id] = {
                "ctc_id": ctc_id,
                "count": 1,
                "dts": dts,
                "k_count": 1 if kc == "K" else 0,
                "c_count": 1 if kc == "C" else 0,
                "last_ts": round(ts, 3),
            }
        else:
            rec["count"] = int(rec.get("count", 0)) + 1
            if not isinstance(rec.get("dts"), deque):
                rec["dts"] = deque(rec.get("dts") or [], maxlen=32)
            rec["dts"].append(round(float(signed_dt), 3))
            if kc == "K":
                rec["k_count"] = int(rec.get("k_count", 0)) + 1
            elif kc == "C":
                rec["c_count"] = int(rec.get("c_count", 0)) + 1
            rec["last_ts"] = round(ts, 3)

    def _correlate_wiu_event_with_ctcs(self, wiu_id: int, ts_wiu: float):
        """
        Matches a WIU change at `ts_wiu` against recent CTC changes using causal windows:
          - CTC K (Indication): -1.5s <= (ts_ctc - ts_wiu) <= +3.5s
          - CTC C (Command):    -6.0s <= (ts_ctc - ts_wiu) <= +1.0s
          - Other/Unknown:      -3.5s <= (ts_ctc - ts_wiu) <= +3.5s
        """
        seen_cids = set()
        for ev in reversed(self.wiu_change_timeline):
            age = ts_wiu - float(ev.get("ts", 0.0) or 0.0)
            if age > 6.0:
                break
            if ev.get("kind") != "CTC":
                continue
            ts_ctc = float(ev.get("ts", 0.0) or 0.0)
            signed_dt = ts_ctc - ts_wiu
            kc = str(ev.get("kc") or "?").upper()
            in_win = (
                (-1.5 <= signed_dt <= 3.5) if kc == "K"
                else ((-6.0 <= signed_dt <= 1.0) if kc == "C" else (-3.5 <= signed_dt <= 3.5))
            )
            if in_win:
                cid = str(ev.get("id") or "").strip()
                if cid and cid not in seen_cids:
                    seen_cids.add(cid)
                    self._bump_wiu_ctc_correlation(wiu_id, cid, signed_dt, ts_wiu, kc=kc)

    def _correlate_ctc_event_with_wius(self, ctc_id: str, ts_ctc: float, kc: str = "?"):
        seen_wius = set()
        kc_u = str(kc or "?").upper()
        max_lookback = 3.5 if kc_u != "C" else 1.5
        for ev in reversed(self.wiu_change_timeline):
            age = ts_ctc - float(ev.get("ts", 0.0) or 0.0)
            if age > max_lookback:
                break
            if ev.get("kind") != "WIU":
                continue
            ts_wiu = float(ev.get("ts", 0.0) or 0.0)
            signed_dt = ts_ctc - ts_wiu
            in_win = (
                (-1.5 <= signed_dt <= 3.5) if kc_u == "K"
                else ((-6.0 <= signed_dt <= 1.0) if kc_u == "C" else (-3.5 <= signed_dt <= 3.5))
            )
            if in_win:
                try:
                    wid = int(ev.get("id"))
                except (ValueError, TypeError):
                    continue
                if wid not in seen_wius:
                    seen_wius.add(wid)
                    self._bump_wiu_ctc_correlation(wid, ctc_id, signed_dt, ts_ctc, kc=kc_u)

    def _get_cached_wiu_analysis(self, wid: int, dq: deque, limit: int, sig_tbl: Dict[int, str]) -> dict:
        """Returns cached `analyze_wiu_bit_fields` output for a WIU when its transition deque and signal table are unchanged."""
        dq_len = len(dq)
        eff_limit = dq_len if (limit <= 0 or dq_len <= limit) else limit
        last_tr = dq[-1] if dq else None
        sig_key = (
            dq_len,
            last_tr.get("ts") if isinstance(last_tr, dict) else None,
            last_tr.get("last_ts") if isinstance(last_tr, dict) else None,
            last_tr.get("count") if isinstance(last_tr, dict) else None,
            last_tr.get("bits_bin") if isinstance(last_tr, dict) else None,
            id(sig_tbl),
        )
        ck = (wid, eff_limit)
        cached = self._wiu_analysis_cache.get(ck)
        if cached is not None and cached[0] == sig_key:
            return cached[1]
        trans_list = list(dq)[-eff_limit:] if eff_limit < dq_len else list(dq)
        analysis = analyze_wiu_bit_fields(trans_list, signal_table=sig_tbl)
        if len(self._wiu_analysis_cache) > 512:
            self._wiu_analysis_cache.clear()
        self._wiu_analysis_cache[ck] = (sig_key, analysis)
        return analysis

    def _get_compact_sig_table(self, sig_tbl: Dict[int, str]) -> Dict[str, str]:
        """Returns cached non-magenta compact signal table dict for `sig_tbl`."""
        tid = id(sig_tbl)
        tlen = len(sig_tbl)
        cached = self._compact_sig_table_cache.get(tid)
        if cached is not None and cached[0] == tlen:
            return cached[1]
        compact = {
            str(k): v for k, v in sig_tbl.items()
            if _is_valid_wiu_signal_aspect(v)
        }
        if len(self._compact_sig_table_cache) > 64:
            self._compact_sig_table_cache.clear()
        self._compact_sig_table_cache[tid] = (tlen, compact)
        return compact

    def _get_cached_wiu_sig_scoring(self, wid: int, dq: deque) -> Optional[dict]:
        """Returns cached per-WIU intervals, DP signal map, and valid 5-bit offsets for observed-signal scoring."""
        sig_tbl = self._get_signal_table_for_wiu(wid)
        last_tr = dq[-1] if dq else None
        sig_key = (
            len(dq),
            last_tr.get("ts") if isinstance(last_tr, dict) else None,
            last_tr.get("last_ts") if isinstance(last_tr, dict) else None,
            last_tr.get("count") if isinstance(last_tr, dict) else None,
            last_tr.get("bits_bin") if isinstance(last_tr, dict) else None,
            id(sig_tbl),
        )
        cached = self._wiu_sig_scoring_cache.get(wid)
        if cached is not None and cached[0] == sig_key:
            return cached[1]

        trans_list = [t for t in list(dq)[-24:] if isinstance(t, dict) and str(t.get("bits_bin") or "")]
        if not trans_list:
            self._wiu_sig_scoring_cache[wid] = (sig_key, None)
            return None
        base_bits = max(int(t.get("base_bits") or len(str(t.get("bits_bin") or ""))) for t in trans_list)
        base_bits = max(1, min(128, base_bits))
        norm_bins = [str(t.get("bits_bin") or "").zfill(base_bits)[-base_bits:] for t in trans_list]
        # Auto-strip 32-bit trailing HMAC/CRC if present (matches analyze_wiu_bit_fields)
        if base_bits >= 40 and len(norm_bins) >= 3:
            tail_start = base_bits - 32
            tail_changed = sum(1 for i in range(tail_start, base_bits) if len({b[i] for b in norm_bins}) >= 2)
            if tail_changed >= 20:
                step_flips = [
                    sum(1 for i in range(tail_start, base_bits) if norm_bins[k - 1][i] != norm_bins[k][i])
                    for k in range(1, len(norm_bins))
                ]
                if (sum(step_flips) / float(max(1, len(step_flips)))) >= 7.5:
                    base_bits = tail_start
                    norm_bins = [b[:base_bits] for b in norm_bins]
        if base_bits < 5:
            self._wiu_sig_scoring_cache[wid] = (sig_key, None)
            return None

        analysis = self._get_cached_wiu_analysis(wid, dq, 24, sig_tbl)
        dp_sig_map = {int(s["offset"]): s for s in (analysis.get("suggested_signals") or [])}
        dp_occ_offsets = tuple(int(o["offset"]) for o in (analysis.get("suggested_occs") or ()))
        intervals = [
            (
                float(t.get("first_ts") or t.get("ts") or 0.0),
                float(t.get("last_ts") or t.get("first_ts") or t.get("ts") or 0.0),
            )
            for t in trans_list
        ]
        # Pre-extract valid 5-bit signal offsets & their aspect sequences
        offsets_data: List[Tuple[int, List[int], List[str]]] = []
        for off in range(0, base_bits - 4):
            vals = [int(b[off : off + 5], 2) for b in norm_bins]
            aspects = [str(sig_tbl.get(v, DEFAULT_SIGNAL_TABLE.get(v, "top:mg,mid:mg,bot:mg"))) for v in vals]
            if all(_is_valid_wiu_signal_aspect(a) for a in aspects):
                offsets_data.append((off, vals, aspects))

        res = {
            "intervals": intervals,
            "dp_sig_map": dp_sig_map,
            "dp_occ_offsets": dp_occ_offsets,
            "norm_bins": norm_bins,
            "offsets_data": offsets_data,
        } if offsets_data else None
        if len(self._wiu_sig_scoring_cache) > 512:
            self._wiu_sig_scoring_cache.clear()
        self._wiu_sig_scoring_cache[wid] = (sig_key, res)
        return res

    def _score_wiu_ctc_correlations(self, ref_now: Optional[float] = None) -> Dict[int, List[dict]]:
        """
        Ranks WIU <-> CTC Control Point correlations using:
          - Lift (observed / expected-by-background-rate) to eliminate busy/closest CP dominance,
          - Dice overlap 2K / (N_W + N_C),
          - Lag consistency (low sigma_dt), and
          - IDF fanout penalty (1 / log2(2 + num_wius_matching_C)).
        Applies strict qualification gates (K >= 3, Lift >= 2.2, Dice >= 0.15, sigma_dt <= 1.6s)
        so noisy coincidences are rejected rather than falsely assigned.
        """
        if not self.wiu_ctc_correlations:
            return {}
        end_ts = max(float(ref_now or 0.0), float(self._wiu_research_last_ts or 0.0))
        start_ts = float(self._wiu_research_start_ts) if self._wiu_research_start_ts is not None else end_ts
        span_t = max(60.0, end_ts - start_ts)
        corr_key = (
            self._wiu_research_seq,
            self._ctc_history_seq,
            round(end_ts, 2),
            round(start_ts, 2),
            len(self.wiu_ctc_correlations),
            sum(self._wiu_change_counts.values()),
            sum(self._ctc_change_counts.values()),
        )
        cached_corr = getattr(self, "_scored_corrs_cache", None)
        if cached_corr is not None and cached_corr[0] == corr_key:
            return cached_corr[1]
        win_width = 5.0  # Effective causal window width (seconds)

        # Compute fanout per CTC ID across distinct WIUs with >= 2 co-occurrences
        ctc_fanout: Dict[str, int] = {}
        for _wid, cmap in self.wiu_ctc_correlations.items():
            for cid, rec in cmap.items():
                if int(rec.get("count", 0)) >= 2:
                    ctc_fanout[cid] = ctc_fanout.get(cid, 0) + 1

        ranked_out: Dict[int, List[dict]] = {}
        for wid, cmap in self.wiu_ctc_correlations.items():
            n_w = max(1, int(self._wiu_change_counts.get(wid, 0)))
            scored: List[dict] = []
            for cid, rec in cmap.items():
                k_cnt = int(rec.get("count", 0))
                n_c = max(1, int(self._ctc_change_counts.get(cid, k_cnt)))
                eff_k = min(k_cnt, n_w, n_c)
                compat, same_rs, same_site = self._wiu_ctc_rr_subdiv_affinity(wid, cid)
                if not compat:
                    continue
                min_k_req = 2 if (same_rs and same_site) else 3
                if eff_k < min_k_req:
                    continue
                dts = list(rec.get("dts") or [])
                if not dts:
                    continue
                mean_dt = sum(dts) / float(len(dts))
                var_dt = sum((d - mean_dt) ** 2 for d in dts) / float(len(dts))
                sigma_dt = math.sqrt(max(0.0, var_dt))
                avg_abs_dt = sum(abs(d) for d in dts) / float(len(dts))

                expected = float(n_w) * min(1.0, (float(n_c) * win_width) / span_t)
                lift = float(eff_k) / max(0.02, expected)
                dice = (2.0 * float(eff_k)) / float(n_w + n_c)
                fanout = max(1, ctc_fanout.get(cid, 1))
                idf = 1.0 / math.log2(2.0 + float(fanout - 1))
                tightness = 1.0 / (1.0 + sigma_dt)

                # Reject busy/noisy background coincidences
                min_dice = 0.10 if (same_rs and same_site) else 0.15
                if lift < 2.2 or dice < min_dice or sigma_dt > 1.6:
                    continue

                affinity_mult = (2.0 if same_site else 1.0) * (1.35 if same_rs else 1.0)
                score = min(lift, 50.0) * dice * tightness * idf * math.log2(1.0 + float(eff_k)) * affinity_mult
                conf = "high" if ((eff_k >= 4 and lift >= 6.0 and dice >= 0.35 and sigma_dt <= 1.0) or (same_rs and same_site and eff_k >= 2 and lift >= 4.0 and sigma_dt <= 1.2)) else "med"
                scored.append({
                    "ctc_id": cid,
                    "count": eff_k,
                    "avg_dt": round(avg_abs_dt, 2),
                    "mean_dt": round(mean_dt, 2),
                    "sigma_dt": round(sigma_dt, 2),
                    "lift": round(lift, 1),
                    "dice": round(dice, 2),
                    "score": round(score, 2),
                    "confidence": conf,
                    "last_ts": rec.get("last_ts", 0.0),
                })

            scored.sort(key=lambda r: (-r["score"], -r["count"], r["sigma_dt"]))
            # Reduce choices to the highest confidence tier (1 clear winner, at most 2 near-ties)
            if scored:
                conf_ord = {"high": 2, "med": 1, "low": 0}
                best_tier = max(conf_ord.get(r.get("confidence"), 0) for r in scored)
                top_tier = [r for r in scored if conf_ord.get(r.get("confidence"), 0) == best_tier]
                if len(top_tier) >= 2 and top_tier[0]["score"] > top_tier[1]["score"] * 1.15:
                    scored = top_tier[:1]
                else:
                    scored = top_tier[:2]
            # Keep top matches (and sync AddressTable suggested_ctc_id cleanly)
            ranked_out[wid] = scored
            if wid in self.address_table.wius:
                if scored:
                    self.address_table.wius[wid]["suggested_ctc_id"] = scored[0]["ctc_id"]
                    self.address_table.wius[wid]["suggested_ctc_count"] = scored[0]["count"]
                    self.address_table.wius[wid]["suggested_ctc_lift"] = scored[0]["lift"]
                else:
                    self.address_table.wius[wid]["suggested_ctc_id"] = ""
                    self.address_table.wius[wid]["suggested_ctc_count"] = 0
                    self.address_table.wius[wid]["suggested_ctc_lift"] = 0.0

        self._scored_corrs_cache = (corr_key, ranked_out)
        return ranked_out

    def _get_layout_rr_subdiv_filter(self) -> Tuple[List[Tuple[str, int, str]], List[Tuple[str, int, str]]]:
        """Collects the union of configured `railroads` and `subdivisions` across layout Track/Turnout elements."""
        ck = (getattr(self, "_layout_bindings_ver", 0), len(self.elements))
        cached = getattr(self, "_layout_rr_subdiv_cache", None)
        if cached is not None and cached[0] == ck:
            return cached[1]
        rrs: List[Tuple[str, int, str]] = []
        subs: List[Tuple[str, int, str]] = []
        seen_r, seen_s = set(), set()
        for el in self.elements.values():
            if not isinstance(el, (TrackSegment, Turnout)):
                continue
            for item in parse_rr_id_csv(getattr(el, "railroads", "")):
                if (item[0], item[1]) not in seen_r:
                    seen_r.add((item[0], item[1]))
                    rrs.append(item)
            for item in parse_rr_id_csv(getattr(el, "subdivisions", "")):
                if (item[0], item[1]) not in seen_s:
                    seen_s.add((item[0], item[1]))
                    subs.append(item)
        res = (rrs, subs)
        self._layout_rr_subdiv_cache = (ck, res)
        return res

    def _record_wiu_corridor_wave(self, wiu_id: int, ts: float):
        """
        Records debounced WIU passage waves (>=15s per WIU) and links sequential WIU pairs
        occurring 12s..300s apart within the same (RR, Subdivision) to reconstruct single-SDR
        physical corridor ordering without cross-railroad contamination.
        """
        last_w = float(self._wiu_last_wave_ts.get(wiu_id, -1e9))
        if (ts - last_w) < 15.0:
            return
        self._wiu_last_wave_ts[wiu_id] = ts
        self._wiu_wave_counts[wiu_id] = int(self._wiu_wave_counts.get(wiu_id, 0)) + 1

        cur_info = extract_wiu_rr_and_subdiv(wiu_id, self.rrdata)
        cur_rr = cur_info.get("rr_id")
        cur_sub = cur_info.get("subdiv_id")

        # Link against recent distinct WIU waves within 12s..300s on the SAME (RR, Subdiv)
        seen_prev = set()
        for prev_ts, prev_wid in reversed(self._wiu_wave_events):
            dt = ts - prev_ts
            if dt > 300.0:
                break
            if dt < 12.0 or prev_wid == wiu_id or prev_wid in seen_prev:
                continue
            prev_info = extract_wiu_rr_and_subdiv(prev_wid, self.rrdata)
            prev_rr = prev_info.get("rr_id")
            prev_sub = prev_info.get("subdiv_id")
            if cur_rr is not None and prev_rr is not None and int(cur_rr) != int(prev_rr):
                continue
            if cur_sub is not None and prev_sub is not None and int(cur_sub) != int(prev_sub):
                continue
            seen_prev.add(prev_wid)
            ek = (prev_wid, wiu_id)
            erec = self.wiu_corridor_edges.get(ek)
            if erec is None:
                dts = deque(maxlen=16)
                dts.append(round(dt, 1))
                self.wiu_corridor_edges[ek] = {"count": 1, "dts": dts, "last_ts": round(ts, 3)}
            else:
                erec["count"] = int(erec.get("count", 0)) + 1
                erec["dts"].append(round(dt, 1))
                erec["last_ts"] = round(ts, 3)
            self._wiu_corridor_seq = int(getattr(self, "_wiu_corridor_seq", 0)) + 1

        self._wiu_wave_events.append((ts, wiu_id))

    def compute_wiu_corridor_chains(self, ref_now: Optional[float] = None) -> List[dict]:
        """
        Single-SDR corridor reconstruction: uses repeated sequential WIU passage pairs (A->B / B->A)
        weighted by Lift and timing consistency (preferring shorter direct hops over multi-hop skips)
        to reconstruct linear WIU order along the track, anchored by steady RSSI peak (closest bungalow).
        """
        if not self.wiu_corridor_edges:
            return []
        end_ts = max(float(ref_now or 0.0), float(self._wiu_research_last_ts or 0.0))
        start_ts = float(self._wiu_research_start_ts) if self._wiu_research_start_ts is not None else end_ts
        span_t = max(300.0, end_ts - start_ts)
        chain_key = (
            getattr(self, "_wiu_corridor_seq", 0),
            self._ctc_history_seq,
            getattr(self, "_layout_bindings_ver", 0),
            int(end_ts // 15.0),
            int(start_ts // 15.0),
            len(self.wiu_corridor_edges),
            sum(self._wiu_wave_counts.values()),
        )
        cached_ch = getattr(self, "_corridor_chains_cache", None)
        if cached_ch is not None and cached_ch[0] == chain_key:
            return cached_ch[1]

        layout_rrs, layout_subs = self._get_layout_rr_subdiv_filter()
        has_layout_filter = bool(layout_rrs or layout_subs)
        wid_allowed_cache: Dict[int, bool] = {}

        def _wid_passes_layout(wid_chk: int) -> bool:
            res_b = wid_allowed_cache.get(wid_chk)
            if res_b is not None:
                return res_b
            res_b = match_packet_to_rr_subdiv(
                layout_rrs, layout_subs, extract_wiu_rr_and_subdiv(wid_chk, self.rrdata), kind="WIU", rrdata=self.rrdata
            )[0]
            wid_allowed_cache[wid_chk] = res_b
            return res_b

        # Aggregate undirected pair metrics from directed edges (A->B) and (B->A)
        pairs: Dict[Tuple[int, int], list] = {}
        for (a, b), erec in self.wiu_corridor_edges.items():
            if has_layout_filter and (not _wid_passes_layout(a) and not _wid_passes_layout(b)):
                continue
            u, v = (a, b) if a < b else (b, a)
            p = pairs.get((u, v))
            cnt_e = int(erec.get("count", 0))
            dts_e = erec.get("dts")
            if p is None:
                p = [cnt_e if a == u else 0, 0 if a == u else cnt_e, list(dts_e) if dts_e else []]
                pairs[(u, v)] = p
            else:
                if a == u:
                    p[0] += cnt_e
                else:
                    p[1] += cnt_e
                if dts_e:
                    p[2].extend(dts_e)

        # Score candidate undirected neighbor links (prefer high count, tight dt, short hop dt, bidirectional)
        adj_cands: Dict[int, List[Tuple[float, int, tuple]]] = {}
        wave_counts = self._wiu_wave_counts
        inv_span = 288.0 / span_t
        for (u, v), (fwd, rev, dts_raw) in pairs.items():
            tot = fwd + rev
            n_dts = len(dts_raw)
            if tot < 2 or not n_dts:
                continue
            dts_raw.sort()
            med_dt = dts_raw[n_dts >> 1]
            mean_dt = sum(dts_raw) / float(n_dts)
            var_dt = sum((d - mean_dt) * (d - mean_dt) for d in dts_raw) / float(n_dts)
            sigma_dt = math.sqrt(var_dt) if var_dt > 0.0 else 0.0
            n_u = wave_counts.get(u, tot)
            if n_u < 1:
                n_u = 1
            n_v = wave_counts.get(v, tot)
            if n_v < 1:
                n_v = 1
            mn_uv, mx_uv = (n_u, n_v) if n_u <= n_v else (n_v, n_u)
            frac = mx_uv * inv_span
            expected = float(mn_uv) * (1.0 if frac > 1.0 else frac)
            lift = float(tot) / (0.05 if expected < 0.05 else expected)
            bidir_bonus = 1.35 if (fwd >= 1 and rev >= 1) else 1.0
            # Strongly favor shorter direct hops (adjacent bungalows) over 2-hop skips
            hop_score = (float(tot) * bidir_bonus * (20.0 if lift > 20.0 else lift)) / ((1.0 + sigma_dt / 15.0) * (1.0 + med_dt / 60.0))
            raw_meta = (u, v, tot, fwd, rev, med_dt, sigma_dt, hop_score)
            adj_cands.setdefault(u, []).append((hop_score, v, raw_meta))
            adj_cands.setdefault(v, []).append((hop_score, u, raw_meta))

        if not adj_cands:
            self._corridor_chains_cache = (chain_key, [])
            return []

        # Keep reciprocal strong edges (each node keeps at most top-2 linear neighbors)
        top2: Dict[int, set] = {}
        edge_meta: Dict[Tuple[int, int], dict] = {}
        for node, lst in adj_cands.items():
            lst.sort(key=lambda x: -x[0])
            top_slice = lst[:2]
            top2[node] = {nbr for _, nbr, _ in top_slice}
            for _sc, nbr, (mu, mv, mtot, mfwd, mrev, mmed, msig, msc) in top_slice:
                ek = (node, nbr) if node < nbr else (nbr, node)
                if ek not in edge_meta:
                    edge_meta[ek] = {
                        "u": mu, "v": mv, "tot": mtot, "fwd": mfwd, "rev": mrev,
                        "median_dt_s": round(mmed, 1), "sigma_dt_s": round(msig, 1), "score": round(msc, 2),
                    }

        # Prune transitive 2-hop triangle shortcuts (if A-B and B-C exist and dt(A,C) ~ dt(A,B)+dt(B,C), drop A-C)
        graph: Dict[int, List[int]] = {n: [] for n in top2}
        for (u, v), meta in edge_meta.items():
            if v in top2.get(u, ()) and u in top2.get(v, ()):
                graph.setdefault(u, []).append(v)
                graph.setdefault(v, []).append(u)

        for (u, v), meta_uv in list(edge_meta.items()):
            if v not in graph.get(u, ()):
                continue
            shared = set(graph.get(u, ())) & set(graph.get(v, ()))
            for mid in shared:
                m1 = edge_meta.get((u, mid) if u < mid else (mid, u))
                m2 = edge_meta.get((v, mid) if v < mid else (mid, v))
                if m1 and m2 and meta_uv["median_dt_s"] > max(m1["median_dt_s"], m2["median_dt_s"]) * 1.2:
                    if v in graph[u]:
                        graph[u].remove(v)
                    if u in graph[v]:
                        graph[v].remove(u)
                    break

        # Extract linear chains from connected components
        visited = set()
        chains: List[dict] = []
        scored_corrs = self._score_wiu_ctc_correlations(ref_now=end_ts)

        for start_n in sorted(graph.keys()):
            if start_n in visited or not graph[start_n]:
                continue
            # Collect component
            comp = []
            q = [start_n]
            comp_seen = {start_n}
            while q:
                cur = q.pop(0)
                comp.append(cur)
                for nb in graph.get(cur, ()):
                    if nb not in comp_seen:
                        comp_seen.add(nb)
                        q.append(nb)
            visited.update(comp_seen)
            if len(comp) < 2:
                continue

            # Walk from an endpoint (degree == 1) to order the corridor linearly
            endpoints = [n for n in comp if len(graph.get(n, ())) == 1]
            cur = min(endpoints) if endpoints else min(comp)
            ordered: List[int] = [cur]
            walked = {cur}
            while True:
                nxts = [nb for nb in graph.get(cur, ()) if nb not in walked]
                if not nxts:
                    break
                cur = nxts[0]
                ordered.append(cur)
                walked.add(cur)

            # Identify closest bungalow anchor by highest steady avg_rssi
            best_rssi = -999.0
            anchor_wid = None
            nodes_out: List[dict] = []
            for wid in ordered:
                wrec = self.address_table.wius.get(wid, {})
                avg_r = wrec.get("avg_rssi")
                if avg_r is not None and float(avg_r) > best_rssi:
                    best_rssi = float(avg_r)
                    anchor_wid = wid
                c_list = scored_corrs.get(wid) or []
                nodes_out.append({
                    "wiu_id": wid,
                    "name": self.get_layout_wiu_name(wid) or wrec.get("wiu_name", ""),
                    "base_bits": int(wrec.get("base_bits") or 0),
                    "avg_rssi": avg_r,
                    "ctc_id": c_list[0]["ctc_id"] if c_list else "",
                    "is_closest_anchor": False,
                })
            for nd in nodes_out:
                if anchor_wid is not None and nd["wiu_id"] == anchor_wid:
                    nd["is_closest_anchor"] = True

            hops_out: List[dict] = []
            for idx in range(len(ordered) - 1):
                a, b = ordered[idx], ordered[idx + 1]
                em = edge_meta.get((a, b) if a < b else (b, a)) or {}
                hops_out.append({
                    "from": a,
                    "to": b,
                    "median_dt_s": em.get("median_dt_s", 0.0),
                    "count": em.get("tot", 0),
                    "fwd": em.get("fwd", 0) if a < b else em.get("rev", 0),
                    "rev": em.get("rev", 0) if a < b else em.get("fwd", 0),
                })

            # Tag chain with its dominant RR / Subdivision and filter to layout's configured RR/Subdiv if specified
            first_info = extract_wiu_rr_and_subdiv(ordered[0], self.rrdata)
            ch_rr_code = str(first_info.get("rr_code") or "")
            ch_rr_name = str(first_info.get("rr_name") or ch_rr_code or "")
            ch_sub_id = first_info.get("subdiv_id")

            if has_layout_filter:
                if not any(_wid_passes_layout(wid) for wid in ordered):
                    continue

            chains.append({
                "rr_code": ch_rr_code,
                "rr_name": ch_rr_name,
                "subdiv_id": ch_sub_id,
                "nodes": nodes_out,
                "hops": hops_out,
            })

        chains.sort(key=lambda c: -len(c["nodes"]))
        res_chains = chains[:6]
        self._corridor_chains_cache = (chain_key, res_chains)
        return res_chains

    def _record_wiu_packet_history(self, parsed_data: dict, wiu_id: int):
        """
        Records change-deduplicated PTC WIU `_packet_rules_` transition history (last 16 distinct
        states per WIU), appends bit-change events to `wiu_change_timeline`, feeds single-SDR
        corridor wave tracking, and correlates timing against recent CTC changes.
        """
        rb = BaseElement._extract_packet_rules_and_base(parsed_data)
        if rb is None:
            return
        raw_pkt_rules, raw_base_bits = rb
        pkt_rules, base_bits, _stripped_hmac = _strip_wiu_hmac_trailer(parsed_data, raw_pkt_rules, raw_base_bits)
        base_bits = max(1, min(128, int(base_bits)))
        ts = float(parsed_data.get("timestamp", time.time()))
        ch = int(parsed_data.get("channel_meta") or parsed_data.get("Channel") or 0)
        rssi = round(float(parsed_data["rssi"]), 1) if parsed_data.get("rssi") is not None else None
        seq = parsed_data.get("_sequence_")
        bits_bin = format(int(pkt_rules) & ((1 << base_bits) - 1), f"0{base_bits}b")
        hex_digits = (base_bits + 3) // 4
        rules_hex = f"{int(pkt_rules) & ((1 << base_bits) - 1):0{hex_digits}X}"

        dq = self.wiu_change_history.get(wiu_id)
        if dq is None:
            dq = deque(maxlen=35)
            self.wiu_change_history[wiu_id] = dq
            if len(self.wiu_change_history) > 256:
                pinned_wids = set(getattr(self, "_pinned_research_wiu_ids", ()))
                evict_k = next((k for k in self.wiu_change_history if k != wiu_id and k not in pinned_wids), None)
                if evict_k is not None:
                    self.wiu_change_history.pop(evict_k, None)
                    self._wiu_change_counts.pop(evict_k, None)
                    self._wiu_last_wave_ts.pop(evict_k, None)
                    self._wiu_wave_counts.pop(evict_k, None)
                    self.wiu_ctc_correlations.pop(evict_k, None)
                    for ek in [k for k in self.wiu_corridor_edges if evict_k in k]:
                        self.wiu_corridor_edges.pop(ek, None)

        if dq and dq[-1].get("bits_bin") == bits_bin and int(dq[-1].get("base_bits", 0)) == base_bits:
            # Identical steady beacon: increment count & last_ts without duplicating row
            dq[-1]["count"] = int(dq[-1].get("count", 1)) + 1
            dq[-1]["last_ts"] = round(ts, 3)
            dq[-1]["rssi"] = rssi
            self._wiu_beacon_seq = int(getattr(self, "_wiu_beacon_seq", 0)) + 1
            if wiu_id in self.address_table.wius:
                self.address_table.wius[wiu_id]["base_bits"] = base_bits
            return

        changed_bits: List[int] = []
        is_state_change = False
        if dq:
            prev_bin = str(dq[-1].get("bits_bin") or "").zfill(base_bits)[-base_bits:]
            changed_bits = [i for i in range(base_bits) if prev_bin[i] != bits_bin[i]]
            is_state_change = bool(changed_bits)

        entry = {
            "ts": round(ts, 3),
            "last_ts": round(ts, 3),
            "count": 1,
            "rules_int": int(pkt_rules),
            "rules_hex": rules_hex,
            "bits_bin": bits_bin,
            "base_bits": base_bits,
            "changed_bits": changed_bits,
            "channel": ch,
            "rssi": rssi,
            "seq": seq,
        }
        dq.append(entry)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1

        # Update AddressTable metadata (base_bits & transition change_count)
        if wiu_id in self.address_table.wius:
            wrec = self.address_table.wius[wiu_id]
            wrec["base_bits"] = base_bits
            wrec["change_count"] = int(wrec.get("change_count", 0)) + (1 if is_state_change else 0)

        # Append actual payload changes to the chronological corridor timeline & statistical correlators
        if is_state_change:
            if self._wiu_research_start_ts is None or ts < self._wiu_research_start_ts:
                self._wiu_research_start_ts = ts
            if ts > self._wiu_research_last_ts:
                self._wiu_research_last_ts = ts
            self._wiu_change_counts[wiu_id] = int(self._wiu_change_counts.get(wiu_id, 0)) + 1
            wiu_str = str(wiu_id)
            rr_code = wiu_str[1:4] if (wiu_id > 10000000 and len(wiu_str) >= 4) else "DEF"
            rr_name = (self.rrdata or {}).get(rr_code, rr_code)
            chg_str = ",".join(f"b{b}" for b in changed_bits[:8]) + (".." if len(changed_bits) > 8 else "")
            self.wiu_change_timeline.append({
                "ts": round(ts, 3),
                "kind": "WIU",
                "id": str(wiu_id),
                "rr_name": rr_name,
                "name": self.get_layout_wiu_name(wiu_id) or "",
                "summary": f"{chg_str} ({base_bits}b)",
                "changed_bits": changed_bits[:16],
                "base_bits": base_bits,
                "channel": ch,
                "rssi": rssi,
            })
            self._correlate_wiu_event_with_ctcs(wiu_id, ts)
            self._monitor_observed_trains_on_wiu_change(wiu_id, ts, changed_bits, base_bits, rssi)
            self._record_wiu_corridor_wave(wiu_id, ts)
        if getattr(self, "standalone_observed_signals", None):
            # Only re-score standalone signals if this WIU can match at least one of them
            pkt_info_s = extract_wiu_rr_and_subdiv(wiu_id, self.rrdata)
            need_rescore = False
            for sid_s, srec_s in self.standalone_observed_signals.items():
                el_s = self.elements.get(sid_s)
                if el_s is not None and getattr(el_s, "wiu_id", None) is not None and int(el_s.wiu_id) == wiu_id:
                    need_rescore = True
                    break
                rrs_s = srec_s.get("rr_tuples") or []
                subs_s = srec_s.get("sub_tuples") or []
                if not rrs_s and not subs_s:
                    need_rescore = True
                    break
                if match_packet_to_rr_subdiv(rrs_s, subs_s, pkt_info_s, kind="WIU", rrdata=self.rrdata)[0]:
                    need_rescore = True
                    break
            if need_rescore:
                self._match_standalone_observed_signals()

    # -----------------------------------------------------------------
    # Observed-Train Downstream WIU & CTC Monitoring (Multi-Train + Opposite Dirs)
    # -----------------------------------------------------------------
    def _compute_downstream_corridor(
        self,
        start_elem_id: str,
        direction: str,
        max_steps: int = 40,
        excluded_elems: Optional[set] = None,
    ) -> dict:
        """
        Walks the layout topology downstream from `start_elem_id` in `direction`, collecting:
          - Ordered downstream Track/Turnout steps with inherited/specific `railroads` & `subdivisions`
          - Associated Signals (tagged same-dir vs opposite-dir) & Crossings
          - Mapped WIUs and CTC IDs along the corridor + inferred 12-digit WIU device_id trend (+1/-1)
          - Diverging branch choices at facing turnouts (so users can discard an incorrect branch)
        """
        dir_u = str(direction or "E").strip().upper()
        if dir_u not in OPPOSITE_DIR:
            dir_u = "E"
        excl = set(excluded_elems or ())
        start_el = self.elements.get(start_elem_id)
        if not start_el:
            return {
                "steps": [], "corridor_rrs": [], "corridor_subs": [],
                "mapped_wius": {}, "mapped_ctcs": [], "unmapped_elems": [],
                "wiu_id_trend": {}, "elem_step_idx": {}, "branch_choices": [],
            }

        # Pre-index signals, crossings, and reciprocal track/turnout neighbors (so one-sided links still walk cleanly)
        sigs_by_elem: Dict[str, List[Signal]] = {}
        xings_by_elem: Dict[str, List[Crossing]] = {}
        rev_nbrs: Dict[Tuple[str, str], List[str]] = {}
        for el in self.elements.values():
            if isinstance(el, Signal):
                if el.protects_element:
                    sigs_by_elem.setdefault(el.protects_element, []).append(el)
                if el.rear_element and el.rear_element != el.protects_element:
                    sigs_by_elem.setdefault(el.rear_element, []).append(el)
            elif isinstance(el, Crossing):
                for mt in (el.monitored_tracks or []):
                    xings_by_elem.setdefault(mt, []).append(el)
            elif isinstance(el, TrackSegment):
                for d_k, n_list in (el.neighbors or {}).items():
                    opp_k = OPPOSITE_DIR.get(str(d_k).upper())
                    if not opp_k:
                        continue
                    for nb_id in (n_list or []):
                        if nb_id and nb_id != el.id:
                            lst = rev_nbrs.setdefault((nb_id, opp_k), [])
                            if el.id not in lst:
                                lst.append(el.id)
            elif isinstance(el, Turnout):
                t_or = str(getattr(el, "orientation", "E") or "E").upper()
                opp_or = OPPOSITE_DIR.get(t_or, "W")
                if el.common_neighbor:
                    lst = rev_nbrs.setdefault((el.common_neighbor, t_or), [])
                    if el.id not in lst:
                        lst.append(el.id)
                n_dir = str(getattr(el, "normal_dir", t_or) or t_or).upper()
                if el.normal_neighbor and OPPOSITE_DIR.get(n_dir):
                    lst = rev_nbrs.setdefault((el.normal_neighbor, OPPOSITE_DIR[n_dir]), [])
                    if el.id not in lst:
                        lst.append(el.id)
                r_dir = str(getattr(el, "reverse_dir", t_or) or t_or).upper()
                if el.reverse_neighbor and OPPOSITE_DIR.get(r_dir):
                    lst = rev_nbrs.setdefault((el.reverse_neighbor, OPPOSITE_DIR[r_dir]), [])
                    if el.id not in lst:
                        lst.append(el.id)

        steps: List[dict] = []
        visited = set()
        elem_step_idx: Dict[str, int] = {}
        mapped_wius: Dict[int, List[dict]] = {}
        mapped_ctcs: List[dict] = []
        all_rrs: List[Tuple[str, int, str]] = []
        all_subs: List[Tuple[str, int, str]] = []
        seen_rr_keys = set()
        seen_sub_keys = set()
        branch_choices: List[dict] = []

        init_rrs = parse_rr_id_csv(getattr(start_el, "railroads", ""))
        init_subs = parse_rr_id_csv(getattr(start_el, "subdivisions", ""))
        # Queue items: (elem_id, travel_dir, prev_id, cum_miles, inherited_rrs, inherited_subs)
        queue: deque = deque([(start_elem_id, dir_u, None, 0.0, init_rrs, init_subs)])

        while queue and len(steps) < max_steps:
            eid, cur_dir, prev_id, cum_mi, inh_rrs, inh_subs = queue.popleft()
            if not eid or eid in visited or eid not in self.elements:
                continue
            if eid != start_elem_id and eid in excl:
                continue
            el = self.elements[eid]
            if not isinstance(el, (TrackSegment, Turnout)):
                continue
            visited.add(eid)
            step_idx = len(steps)
            elem_step_idx[eid] = step_idx

            own_rrs = parse_rr_id_csv(getattr(el, "railroads", ""))
            own_subs = parse_rr_id_csv(getattr(el, "subdivisions", ""))
            eff_rrs = own_rrs if own_rrs else list(inh_rrs)
            eff_subs = own_subs if own_subs else list(inh_subs)
            for item in eff_rrs:
                if (item[0], item[1]) not in seen_rr_keys:
                    seen_rr_keys.add((item[0], item[1]))
                    all_rrs.append(item)
            for item in eff_subs:
                if (item[0], item[1]) not in seen_sub_keys:
                    seen_sub_keys.add((item[0], item[1]))
                    all_subs.append(item)

            assoc_sigs: List[dict] = []
            for sig in sigs_by_elem.get(eid, []):
                s_dir = str(getattr(sig, "direction", "") or "").upper()
                opp_d = OPPOSITE_DIR.get(cur_dir, "")
                if s_dir == cur_dir or s_dir in COMPATIBLE_DIRS.get(cur_dir, ()):
                    d_rel = "same"
                elif s_dir == opp_d or s_dir in COMPATIBLE_DIRS.get(opp_d, ()):
                    d_rel = "opp"
                else:
                    d_rel = "any"
                assoc_sigs.append({
                    "id": sig.id,
                    "direction": s_dir,
                    "dir_rel": d_rel,
                    "wiu_id": sig.wiu_id,
                    "ctc_id": getattr(sig, "ctc_id", "") or "",
                })
                if sig.wiu_id is not None:
                    mapped_wius.setdefault(int(sig.wiu_id), []).append({
                        "step_idx": step_idx, "elem_id": sig.id, "elem_type": "signal", "dir_rel": d_rel,
                    })
                if getattr(sig, "ctc_id", ""):
                    mapped_ctcs.append({
                        "step_idx": step_idx, "elem_id": sig.id, "elem_type": "signal",
                        "dir_rel": d_rel, "ctc_id": sig.ctc_id,
                    })

            if el.wiu_id is not None:
                mapped_wius.setdefault(int(el.wiu_id), []).append({
                    "step_idx": step_idx, "elem_id": eid, "elem_type": el.elem_type, "dir_rel": "any",
                })
            if getattr(el, "ctc_id", ""):
                mapped_ctcs.append({
                    "step_idx": step_idx, "elem_id": eid, "elem_type": el.elem_type,
                    "dir_rel": "any", "ctc_id": el.ctc_id,
                })

            seg_len = float(getattr(el, "length_miles", 0.5) or 0.5) if isinstance(el, TrackSegment) else 0.1
            steps.append({
                "step_idx": step_idx,
                "elem_id": eid,
                "label": getattr(el, "label", "") or "",
                "elem_type": el.elem_type,
                "travel_dir": cur_dir,
                "cum_miles": round(cum_mi, 2),
                "railroads": eff_rrs,
                "subdivisions": eff_subs,
                "wiu_id": el.wiu_id,
                "ctc_id": getattr(el, "ctc_id", "") or "",
                "signals": assoc_sigs,
                "crossings": [x.id for x in xings_by_elem.get(eid, [])],
            })

            # Advance downstream along topology (prioritizing aligned leg at Turnouts, also including diverging leg)
            next_cands: List[Tuple[Optional[str], str]] = []
            if isinstance(el, TrackSegment):
                nid, ndir = el.next_in_direction(cur_dir, prev_id=prev_id)
                if not nid:
                    # Reciprocal fallback if only the downstream neighbor stored the link back to `eid`
                    for cand_dir in (cur_dir,) + tuple(COMPATIBLE_DIRS.get(cur_dir, ())):
                        for rn in rev_nbrs.get((eid, cand_dir), ()):
                            if rn != prev_id and rn not in visited and rn not in excl:
                                nid, ndir = rn, cand_dir
                                break
                        if nid:
                            break
                nid, ndir = self._resolve_through_jump(nid, ndir, curr_id=eid)
                if nid:
                    next_cands.append((nid, ndir))
            elif isinstance(el, Turnout):
                if prev_id and prev_id in (el.normal_neighbor, el.reverse_neighbor):
                    nid, ndir = self._resolve_through_jump(el.common_neighbor, cur_dir, curr_id=eid)
                    if nid:
                        next_cands.append((nid, ndir))
                else:
                    # Facing points: prioritize active alignment, but monitor both normal & reverse branches
                    first_leg = (el.reverse_neighbor, el.reverse_dir or cur_dir) if el._state == "REVERSE" else (el.normal_neighbor, el.normal_dir or cur_dir)
                    second_leg = (el.normal_neighbor, el.normal_dir or cur_dir) if el._state == "REVERSE" else (el.reverse_neighbor, el.reverse_dir or cur_dir)
                    leg_added = []
                    for leg_id, leg_dir in (first_leg, second_leg):
                        if leg_id and leg_id != prev_id and leg_id not in excl:
                            rnid, rndir = self._resolve_through_jump(leg_id, leg_dir, curr_id=eid)
                            if rnid and rnid not in excl:
                                next_cands.append((rnid, rndir))
                                leg_added.append(rnid)
                    if len(leg_added) >= 2:
                        branch_choices.append({
                            "turnout_id": eid,
                            "branches": leg_added[:2],
                        })

            for nid, ndir in next_cands:
                if nid and nid not in visited:
                    queue.append((nid, ndir, eid, cum_mi + seg_len, eff_rrs, eff_subs))

        # Infer 12-digit WIU device_id trend (+1 ascending / -1 descending) per (rr_id, subdiv_id)
        # from any >=2 mapped WIUs at distinct corridor steps
        wiu_id_trend: Dict[Tuple[Optional[int], Optional[int]], int] = {}
        pts_by_rs: Dict[Tuple[Optional[int], Optional[int]], List[Tuple[int, int]]] = {}
        for wid, mlist in mapped_wius.items():
            winfo = extract_wiu_rr_and_subdiv(wid, self.rrdata)
            dev_id = winfo.get("device_id")
            if dev_id is not None:
                min_step = min(m["step_idx"] for m in mlist)
                rk = (winfo.get("rr_id"), winfo.get("subdiv_id"))
                pts_by_rs.setdefault(rk, []).append((min_step, int(dev_id)))
        for rk, pts in pts_by_rs.items():
            pts.sort(key=lambda x: x[0])
            if len(pts) >= 2 and pts[-1][0] > pts[0][0]:
                diff = pts[-1][1] - pts[0][1]
                if diff != 0:
                    wiu_id_trend[rk] = 1 if diff > 0 else -1

        unmapped_elems = [
            st["elem_id"] for st in steps
            if st["wiu_id"] is None and not st["ctc_id"]
        ]
        return {
            "steps": steps,
            "corridor_rrs": all_rrs,
            "corridor_subs": all_subs,
            "mapped_wius": mapped_wius,
            "mapped_ctcs": mapped_ctcs,
            "unmapped_elems": unmapped_elems,
            "wiu_id_trend": wiu_id_trend,
            "elem_step_idx": elem_step_idx,
            "branch_choices": branch_choices,
        }

    def _refresh_observed_train_corridors(self):
        self._layout_bindings_ver = int(getattr(self, "_layout_bindings_ver", 0)) + 1
        for ot in self.observed_trains.values():
            base_tid = ot.get("corridor_anchor_track_id") or ot["start_track_id"]
            ot["corridor"] = self._compute_downstream_corridor(
                base_tid, ot["direction"], excluded_elems=ot.get("discarded_branches")
            )

    def _sync_observed_train_board_row(self, ot: dict, now_ts: Optional[float] = None):
        ts = float(now_ts if now_ts is not None else time.time())
        obs_id = ot["obs_id"]
        cur_eid = ot.get("current_element_id") or ot["start_track_id"]
        cur_el = self.elements.get(cur_eid)
        cur_lbl = getattr(cur_el, "label", "") if cur_el else ""
        n_wiu = len(ot.get("discovered_wius") or {})
        n_ctc = len(ot.get("discovered_ctcs") or {})
        inf_tag = ""
        if not (ot.get("corridor") or {}).get("corridor_subs") and ot.get("_last_inferred_sub"):
            inf_tag = f" ~{ot['_last_inferred_sub'].split(',')[0].strip()}"
        elif not (ot.get("corridor") or {}).get("corridor_rrs") and ot.get("_last_inferred_rr"):
            inf_tag = f" ~{ot['_last_inferred_rr'].split(',')[0].strip()}"
        loc_base = f"{cur_eid} ({cur_lbl})" if cur_lbl else cur_eid
        loc_info = f"{loc_base} [{n_wiu}W/{n_ctc}C{inf_tag}]" if (n_wiu or n_ctc) else f"{loc_base} [Mon]"

        with self.train_scroller._lock:
            prev_rec = self.train_scroller.trains.get(obs_id, {})
            rec = dict(prev_rec)
            if "board_order" not in rec:
                rec["board_order"] = self.train_scroller._alloc_board_order()
            rec.update({
                "train_key": obs_id,
                "train_name": ot["name"],
                "assigned_name": ot["name"],
                "train_source": "Observed",
                "is_rf_train": False,
                "is_observed": True,
                "obs_id": obs_id,
                "status": "Observed",
                "speed_mph": None,
                "speed_str": f"{n_wiu}W/{n_ctc}C" if (n_wiu or n_ctc) else "Watch",
                "direction": ot["direction"],
                "start_track_id": ot["start_track_id"],
                "last_element_id": cur_eid,
                "current_element_id": cur_eid,
                "last_location": loc_info,
                "created_ts": ot.get("created_ts", ts),
                "updated_ts": ot.get("last_event_ts") or ts,
                "last_packet_ts": ot.get("last_event_ts") or ts,
                "time_str": time.strftime("%H:%M:%S", time.localtime(ot.get("last_event_ts") or ts)),
                "is_dimmed": False,
                "is_receiving_packets": bool(n_wiu or n_ctc),
                "packets_received": len(ot.get("events") or []),
                "observed_wiu_count": n_wiu,
                "observed_ctc_count": n_ctc,
                "color_idx": ot.get("color_idx", 0),
            })
            rec.setdefault("rssi_dbfs", None)
            rec.setdefault("rssi_avg", None)
            rec.setdefault("rssi_delta_db", 0.0)
            rec.setdefault("rssi_trend", "NONE")
            rec.setdefault("rssi_trend_label", "---")
            rec.setdefault("psi", None)
            rec.setdefault("motion", None)
            rec.setdefault("marker_light", None)
            rec.setdefault("light_str", "---")
            rec.setdefault("rf_protocols", [])
            self.train_scroller.trains[obs_id] = rec

    def add_observed_train(self, name: str, track_id: str, direction: str, now_ts: Optional[float] = None) -> dict:
        """
        Registers a user-observed train on `track_id` moving in `direction`.
        Monitors that track and all downstream equipment matching the track/corridor's
        Railroads & Subdivisions in both WIU and CTC packets. Supports multiple concurrent
        trains including two going opposite directions on the same line.
        """
        tid = str(track_id or "").strip()
        if not tid or tid not in self.elements:
            return {"ok": False, "error": f"Track element '{tid}' not found in layout"}
        el = self.elements[tid]
        if not isinstance(el, (TrackSegment, Turnout)):
            return {"ok": False, "error": f"Element '{tid}' is not a track or turnout"}

        dir_u = str(direction or "E").strip().upper()
        if dir_u not in OPPOSITE_DIR:
            dir_u = "E"

        ts = float(now_ts if now_ts is not None else time.time())
        obs_num = self._next_obs_train_num
        self._next_obs_train_num += 1
        obs_id = f"OBS-{obs_num}"
        disp_name = str(name or "").strip() or obs_id

        corridor = self._compute_downstream_corridor(tid, dir_u)
        ot = {
            "obs_id": obs_id,
            "name": disp_name,
            "start_track_id": tid,
            "current_element_id": tid,
            "direction": dir_u,
            "created_ts": ts,
            "last_event_ts": ts,
            "progress_idx": 0,
            "color_idx": (obs_num - 1) % 6,
            "corridor": corridor,
            "events": deque(maxlen=60),
            "discovered_wius": {},        # wid (int) -> discovery summary dict
            "discovered_ctcs": {},        # cid (str) -> discovery summary dict
            "observed_dev_seq": {},       # (rr_id, sub_id) -> list of device_ids seen in order
            "last_wiu_id": None,
            "last_wiu_ts": 0.0,
            "unmapped_cursor": 0,
            "discarded_rr_subs": [],
            "discarded_branches": set(),
            "corridor_anchor_track_id": tid,
            "observed_signals": {},       # signal_id -> observed multi-head signal record & WIU candidates
        }
        self.observed_trains[obs_id] = ot
        # Link any local standalone observed signals at start_track_id and seed local WIU anchor if identified
        self._seed_observed_train_from_local_signals(ot, ts)
        self._sync_observed_train_board_row(ot, now_ts=ts)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {
            "ok": True,
            "obs_id": obs_id,
            "name": disp_name,
            "track_id": tid,
            "direction": dir_u,
            "corridor_len": len(corridor["steps"]),
            "railroads": [f"{r[0]}:{r[2]}" for r in corridor["corridor_rrs"]],
            "subdivisions": [f"{s[0]}:{s[2]}" for s in corridor["corridor_subs"]],
            "anchored_wiu_id": ot.get("local_anchor_wiu_id"),
        }

    def remove_observed_train(self, obs_id: str) -> dict:
        oid = str(obs_id or "").strip()
        removed = self.observed_trains.pop(oid, None)
        self.train_scroller.delete_train(oid)
        if removed is not None:
            self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
            self._last_transmitted_signature = self._compute_logical_signature()
            self.broadcast_state(self.get_render_state())
            return {"ok": True, "removed": oid}
        return {"ok": False, "error": f"Observed train '{oid}' not found"}

    def _resolve_signal_rr_and_subdiv(
        self, signal_id: str
    ) -> Tuple[List[Tuple[str, int, str]], List[Tuple[str, int, str]], List[str]]:
        """
        Resolves Railroad (`RRName:ID`) and Subdivision (`SubdivName:ID`) filters for a layout
        Signal from its own config plus the tracks/turnouts it protects (`protects_element`)
        and rears (`rear_element`). If either endpoint is a Turnout or lacks RR/Subdiv,
        walks 1 hop to its connected tracks (`common_element`, `normal_element`, `reverse_element`,
        and `neighbors`). Returns `(rrs, subs, source_elem_ids)`.
        """
        sid = str(signal_id or "").strip()
        el = self.elements.get(sid)
        if el is None:
            return [], [], []

        rrs: List[Tuple[str, int, str]] = []
        subs: List[Tuple[str, int, str]] = []
        seen_rr: set = set()
        seen_sub: set = set()
        sources: List[str] = []

        def _collect_from(eid: str) -> bool:
            node = self.elements.get(eid)
            if node is None:
                return False
            got_any = False
            for r in parse_rr_id_csv(getattr(node, "railroads", "")):
                k = (r[0], r[1])
                if k not in seen_rr:
                    seen_rr.add(k)
                    rrs.append(r)
                got_any = True
            for s in parse_rr_id_csv(getattr(node, "subdivisions", "")):
                k = (s[0], s[1])
                if k not in seen_sub:
                    seen_sub.add(k)
                    subs.append(s)
                got_any = True
            if got_any and eid not in sources:
                sources.append(eid)
            return got_any

        # 1. Direct signal + protects_element + rear_element
        _collect_from(sid)
        adj_ids: List[str] = []
        for attr in ("protects_element", "rear_element"):
            v = str(getattr(el, attr, "") or "").strip()
            if v and v not in adj_ids:
                adj_ids.append(v)

        for aid in adj_ids:
            got = _collect_from(aid)
            node = self.elements.get(aid)
            # 2. If endpoint is a Turnout or has missing RR/Subdiv, inspect its directly connected tracks (1 hop)
            if node is not None and (isinstance(node, Turnout) or not got or not rrs or not subs):
                hop_ids: List[str] = []
                for t_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                    tv = str(getattr(node, t_attr, "") or "").strip()
                    if tv and tv not in hop_ids:
                        hop_ids.append(tv)
                nbrs = getattr(node, "neighbors", None)
                if isinstance(nbrs, dict):
                    for nv in nbrs.values():
                        nvs = str(nv or "").strip()
                        if nvs and nvs not in hop_ids:
                            hop_ids.append(nvs)
                for hid in hop_ids:
                    _collect_from(hid)

        return rrs, subs, sources

    @staticmethod
    def _normalize_observed_signal_heads_input(
        heads: Any, num_heads: Optional[int] = None
    ) -> Tuple[Optional[Dict[str, str]], int, str]:
        """Normalizes heads input (dict/list/str) -> (clean_heads_or_None, num_heads, short_label)."""
        parsed_heads: Dict[str, str] = {}
        if isinstance(heads, dict):
            for k in ("top", "mid", "bot"):
                nv = normalize_signal_head_token(heads.get(k))
                if nv:
                    parsed_heads[k] = nv
        elif isinstance(heads, (list, tuple)):
            for pos, tok in zip(("top", "mid", "bot"), heads):
                nv = normalize_signal_head_token(tok)
                if nv:
                    parsed_heads[pos] = nv
        elif isinstance(heads, str):
            parsed_heads = parse_signal_aspect_heads(heads)

        if "top" not in parsed_heads:
            return None, 1, ""

        if num_heads is not None:
            try:
                n_heads = max(1, min(3, int(num_heads)))
            except (ValueError, TypeError):
                n_heads = 1
        else:
            if "bot" in parsed_heads:
                n_heads = 3
            elif "mid" in parsed_heads:
                n_heads = 2
            else:
                n_heads = 1

        clean_heads: Dict[str, str] = {"top": parsed_heads["top"]}
        if n_heads >= 2:
            clean_heads["mid"] = parsed_heads.get("mid") or "rd"
        if n_heads >= 3:
            clean_heads["bot"] = parsed_heads.get("bot") or "rd"
        return clean_heads, n_heads, format_signal_heads_short(clean_heads, n_heads)

    def _resolve_observed_signal_position(self, signal_id: str, position: Optional[str] = None) -> str:
        """Resolves a Signal element's head position ('top', 'middle', 'bottom') from layout or explicit arg."""
        el = self.elements.get(str(signal_id or "").strip())
        if el is not None and getattr(el, "position", None):
            return normalize_signal_head_position(getattr(el, "position", "top"))
        if position is not None and str(position).strip():
            return normalize_signal_head_position(position)
        return "top"

    def _build_observed_signal_entry(
        self,
        signal_id: str,
        heads: Any = None,
        num_heads: Optional[int] = None,
        aspect: Optional[str] = None,
        position: Optional[str] = None,
    ) -> Tuple[Optional[dict], str]:
        """
        Normalizes either single-head `(aspect, position)` (default for layout Signal elements)
        or legacy multi-head `(heads, num_heads)` into a unified observation payload.
        """
        pos_norm = self._resolve_observed_signal_position(signal_id, position=position)
        pos_key = {"top": "top", "middle": "mid", "bottom": "bot"}[pos_norm]

        # Single-head path: explicit `aspect`, or single-token string/single-key dict
        asp_tok = normalize_signal_head_token(aspect) if aspect is not None else ""
        if not asp_tok and isinstance(heads, str) and "/" not in heads and "," not in heads and ":" not in heads:
            asp_tok = normalize_signal_head_token(heads)
        if not asp_tok and isinstance(heads, dict) and num_heads in (None, 1):
            non_empty = [(k, normalize_signal_head_token(v)) for k, v in heads.items() if normalize_signal_head_token(v)]
            if len(non_empty) == 1:
                k_raw, tok_v = non_empty[0]
                if position is None and signal_id not in self.elements:
                    pos_norm = normalize_signal_head_position(k_raw)
                    pos_key = {"top": "top", "middle": "mid", "bottom": "bot"}[pos_norm]
                asp_tok = tok_v

        if asp_tok and (num_heads is None or int(num_heads) <= 1):
            short_lbl = _OBS_SIG_SHORT_LABEL.get(asp_tok, asp_tok.upper())
            return {
                "single_head": True,
                "position": pos_norm,
                "aspect": asp_tok,
                "num_heads": 1,
                "heads": {pos_key: asp_tok},
                "short": short_lbl,
            }, ""

        # Backward-compatible multi-head path
        clean_heads, n_heads, short_lbl = self._normalize_observed_signal_heads_input(heads, num_heads)
        if clean_heads is None:
            return None, "Signal head aspect is required"
        return {
            "single_head": (n_heads == 1),
            "position": pos_norm,
            "aspect": clean_heads.get(pos_key) or clean_heads.get("top") or "",
            "num_heads": n_heads,
            "heads": clean_heads,
            "short": short_lbl,
        }, ""

    def record_standalone_observed_signal(
        self,
        signal_id: str,
        heads: Any = None,
        num_heads: Optional[int] = None,
        now_ts: Optional[float] = None,
        aspect: Optional[str] = None,
        position: Optional[str] = None,
    ) -> dict:
        """
        Records or updates a standalone user-observed signal indication (single head using the
        Signal element's `position`: top/middle/bottom) WITHOUT requiring an active observed train.
        Automatically resolves Railroad and Subdivision filters from the signal's protecting/rear
        tracks (and connected turnout legs) to approximate matching WIU IDs and 5-bit offsets.
        """
        obs_sigs = self.standalone_observed_signals
        sid = str(signal_id or "").strip()
        if not sid:
            idx = 1
            while f"SIG-{idx}" in obs_sigs:
                idx += 1
            sid = f"SIG-{idx}"

        norm, err = self._build_observed_signal_entry(
            sid, heads=heads, num_heads=num_heads, aspect=aspect, position=position
        )
        if norm is None:
            return {"ok": False, "error": err or "Signal head aspect is required"}

        clean_heads = norm["heads"]
        n_heads = norm["num_heads"]
        short_lbl = norm["short"]
        pos_norm = norm["position"]
        asp_tok = norm["aspect"]

        ts = float(now_ts if now_ts is not None else time.time())
        rrs, subs, sources = self._resolve_signal_rr_and_subdiv(sid)
        rr_strs = [f"{r[0]}:{r[2]}" for r in rrs]
        sub_strs = [f"{s[0]}:{s[2]}" for s in subs]

        rec = obs_sigs.get(sid)
        if rec is None:
            rec = {
                "signal_id": sid,
                "standalone": True,
                "position": pos_norm,
                "num_heads": n_heads,
                "current_aspect": asp_tok,
                "current_heads": dict(clean_heads),
                "current_short": short_lbl,
                "railroads": rr_strs,
                "subdivisions": sub_strs,
                "rr_tuples": list(rrs),
                "sub_tuples": list(subs),
                "rr_sources": list(sources),
                "first_ts": round(ts, 3),
                "last_ts": round(ts, 3),
                "observations": [],
                "wiu_candidates": [],
            }
            obs_sigs[sid] = rec
        else:
            rec["position"] = pos_norm
            rec["num_heads"] = n_heads
            rec["current_aspect"] = asp_tok
            rec["current_heads"] = dict(clean_heads)
            rec["current_short"] = short_lbl
            rec["railroads"] = rr_strs
            rec["subdivisions"] = sub_strs
            rec["rr_tuples"] = list(rrs)
            rec["sub_tuples"] = list(subs)
            rec["rr_sources"] = list(sources)
            rec["last_ts"] = round(ts, 3)

        obs_list = rec.setdefault("observations", [])
        if (
            obs_list
            and obs_list[-1].get("heads") == clean_heads
            and obs_list[-1].get("position") == pos_norm
            and int(obs_list[-1].get("num_heads") or 1) == n_heads
            and abs(ts - float(obs_list[-1].get("ts") or 0.0)) < 1.5
        ):
            obs_list[-1]["ts"] = round(ts, 3)
        else:
            obs_list.append({
                "ts": round(ts, 3),
                "single_head": bool(norm["single_head"]),
                "position": pos_norm,
                "aspect": asp_tok,
                "heads": dict(clean_heads),
                "num_heads": n_heads,
                "short": short_lbl,
            })
            if len(obs_list) > 12:
                del obs_list[:-12]

        self._match_standalone_observed_signals()
        # Propagate newly identified local signal anchor to any unanchored observed trains starting near this signal
        for ot_a in self.observed_trains.values():
            self._try_anchor_observed_train_from_signals(ot_a, ts)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {
            "ok": True,
            "obs_id": "",
            "standalone": True,
            "signal_id": sid,
            "position": pos_norm,
            "num_heads": n_heads,
            "current_aspect": asp_tok,
            "current_short": short_lbl,
            "railroads": rr_strs,
            "subdivisions": sub_strs,
            "rr_sources": sources,
            "observations_count": len(obs_list),
            "wiu_candidates": list(rec.get("wiu_candidates") or []),
        }

    def remove_standalone_observed_signal(self, signal_id: str) -> dict:
        sid = str(signal_id or "").strip()
        if sid not in self.standalone_observed_signals:
            return {"ok": False, "error": f"Standalone observed signal '{sid}' not found"}
        self.standalone_observed_signals.pop(sid, None)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {"ok": True, "obs_id": "", "standalone": True, "removed_signal_id": sid}

    def record_observed_train_signal(
        self,
        obs_id: str,
        signal_id: str,
        heads: Any = None,
        num_heads: Optional[int] = None,
        now_ts: Optional[float] = None,
        aspect: Optional[str] = None,
        position: Optional[str] = None,
    ) -> dict:
        """
        Records or updates a user-observed signal aspect (using the Signal element's `position`:
        top/middle/bottom) for an observed train, or as a standalone signal when `obs_id` is empty.
        """
        oid = str(obs_id or "").strip()
        if not oid:
            return self.record_standalone_observed_signal(
                signal_id=signal_id, heads=heads, num_heads=num_heads, now_ts=now_ts, aspect=aspect, position=position
            )
        ot = self.observed_trains.get(oid)
        if ot is None:
            return {"ok": False, "error": f"Observed train '{oid}' not found"}

        obs_sigs = ot.setdefault("observed_signals", {})
        sid = str(signal_id or "").strip()
        if not sid:
            idx = 1
            while f"SIG-{idx}" in obs_sigs:
                idx += 1
            sid = f"SIG-{idx}"

        norm, err = self._build_observed_signal_entry(
            sid, heads=heads, num_heads=num_heads, aspect=aspect, position=position
        )
        if norm is None:
            return {"ok": False, "error": err or "Signal head aspect is required"}

        clean_heads = norm["heads"]
        n_heads = norm["num_heads"]
        short_lbl = norm["short"]
        pos_norm = norm["position"]
        asp_tok = norm["aspect"]

        ts = float(now_ts if now_ts is not None else time.time())

        rec = obs_sigs.get(sid)
        prev_short = None
        if rec is None:
            rec = {
                "signal_id": sid,
                "position": pos_norm,
                "num_heads": n_heads,
                "current_aspect": asp_tok,
                "current_heads": dict(clean_heads),
                "current_short": short_lbl,
                "first_ts": round(ts, 3),
                "last_ts": round(ts, 3),
                "observations": [],
                "wiu_candidates": [],
            }
            obs_sigs[sid] = rec
        else:
            prev_short = rec.get("current_short")
            rec["position"] = pos_norm
            rec["num_heads"] = n_heads
            rec["current_aspect"] = asp_tok
            rec["current_heads"] = dict(clean_heads)
            rec["current_short"] = short_lbl
            rec["last_ts"] = round(ts, 3)

        obs_list = rec.setdefault("observations", [])
        if (
            obs_list
            and obs_list[-1].get("heads") == clean_heads
            and obs_list[-1].get("position") == pos_norm
            and int(obs_list[-1].get("num_heads") or 1) == n_heads
            and abs(ts - float(obs_list[-1].get("ts") or 0.0)) < 1.5
        ):
            obs_list[-1]["ts"] = round(ts, 3)
        else:
            obs_list.append({
                "ts": round(ts, 3),
                "single_head": bool(norm["single_head"]),
                "position": pos_norm,
                "aspect": asp_tok,
                "heads": dict(clean_heads),
                "num_heads": n_heads,
                "short": short_lbl,
            })
            if len(obs_list) > 12:
                del obs_list[:-12]

        prev_ev_ts = float(ot.get("last_event_ts") or ts)
        ot["last_event_ts"] = max(prev_ev_ts, ts)
        ev_sum = f"{sid}: {prev_short} -> {short_lbl}" if (prev_short and prev_short != short_lbl) else f"{sid}: {short_lbl}"
        ot["events"].append({
            "ts": round(ts, 3),
            "delta_s": round(max(0.0, ts - prev_ev_ts), 1),
            "kind": "SIG",
            "id": sid,
            "rr_name": "",
            "subdiv_id": None,
            "match_level": "observed",
            "summary": ev_sum,
            "inferred_hint": "",
            "mapped_elem": sid if sid in self.elements else "",
            "candidate_elem": sid,
            "attribution": "high",
            "rssi": None,
        })

        self._match_observed_signals_to_wius(ot)
        self._try_anchor_observed_train_from_signals(ot, ts)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {
            "ok": True,
            "obs_id": oid,
            "signal_id": sid,
            "position": pos_norm,
            "num_heads": n_heads,
            "current_aspect": asp_tok,
            "current_short": short_lbl,
            "observations_count": len(obs_list),
            "wiu_candidates": list(rec.get("wiu_candidates") or []),
        }

    def remove_observed_train_signal(self, obs_id: str, signal_id: str) -> dict:
        oid = str(obs_id or "").strip()
        if not oid:
            return self.remove_standalone_observed_signal(signal_id)
        sid = str(signal_id or "").strip()
        ot = self.observed_trains.get(oid)
        if ot is None:
            return {"ok": False, "error": f"Observed train '{oid}' not found"}
        obs_sigs = ot.get("observed_signals") or {}
        if sid not in obs_sigs:
            return {"ok": False, "error": f"Observed signal '{sid}' not found on '{oid}'"}
        obs_sigs.pop(sid, None)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {"ok": True, "obs_id": oid, "removed_signal_id": sid}

    def _signal_local_tracks(self, signal_id: str) -> set:
        """Returns the set of Track/Turnout IDs directly associated with `signal_id` (plus 1-hop Turnout neighbors)."""
        tracks = set()
        el = self.elements.get(signal_id)
        if el is None:
            return tracks
        for attr in ("protects_element", "rear_element"):
            tid = str(getattr(el, attr, "") or "").strip()
            if not tid:
                continue
            tracks.add(tid)
            tel = self.elements.get(tid)
            if isinstance(tel, Turnout):
                for t_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                    ntid = str(getattr(tel, t_attr, "") or "").strip()
                    if ntid:
                        tracks.add(ntid)
        return tracks

    # ------------------------------------------------------------------
    # Layout-design priors: same-mast sibling heads, turnout plants, switch bits, plant CTC IDs
    # ------------------------------------------------------------------
    _PERMISSIVE_LAMP_COLORS = frozenset({
        "green", "yellow", "flashing_green", "flashing_yellow", "lunar", "flashing_lunar",
    })

    @staticmethod
    def _signal_binding_of(el: Any) -> Optional[Tuple[int, int]]:
        """Returns `(wiu_id, sig_bit_offset)` when the layout element carries both, else None."""
        if el is None:
            return None
        w = getattr(el, "wiu_id", None)
        o = getattr(el, "sig_bit_offset", None)
        if w is None or o is None:
            return None
        try:
            return int(w), int(o)
        except (ValueError, TypeError):
            return None

    def _signal_sibling_map(self) -> Dict[str, List[str]]:
        """
        `signal_id -> [sibling signal ids]` for layout signals that protect the SAME element from the
        SAME rear track but differ in head position (top/middle/bottom). By layout design such signals
        are heads of one mast: same WIU id and the same set of signal bits.
        """
        t2s_by_sig: Dict[str, List[str]] = {}
        for eid, el in self.elements.items():
            if isinstance(el, Turnout):
                for sid in (el.guarded_by_signals or ()):
                    t2s_by_sig.setdefault(sid, []).append(eid)
        groups: Dict[Tuple[str, str, str], List[str]] = {}
        for sid, el in self.elements.items():
            if not isinstance(el, Signal):
                continue
            prot = str(el.protects_element or "").strip()
            if not prot:
                g_turns = t2s_by_sig.get(sid) or []
                if len(g_turns) == 1:
                    prot = g_turns[0]
            if not prot:
                continue
            rear = str(el.rear_element or "").strip()
            dkey = "" if rear else str(el.direction or "").strip().upper()
            groups.setdefault((prot, rear, dkey), []).append(sid)
        out: Dict[str, List[str]] = {}
        for members in groups.values():
            if len(members) < 2:
                continue
            poss = {m: normalize_signal_head_position(self.elements[m].position) for m in members}
            for sid in members:
                sibs = [m for m in members if m != sid and poss[m] != poss[sid]]
                if sibs:
                    out[sid] = sibs
        return out

    def _turnout_guard_index(self) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
        """Returns `(turnout_id -> guarding signal ids, signal_id -> guarded turnout ids)`."""
        t2s: Dict[str, List[str]] = {}
        for eid, el in self.elements.items():
            if isinstance(el, Signal):
                tid = str(el.protects_element or "").strip()
                if tid and isinstance(self.elements.get(tid), Turnout):
                    lst = t2s.setdefault(tid, [])
                    if eid not in lst:
                        lst.append(eid)
            elif isinstance(el, Turnout):
                for sid in (el.guarded_by_signals or ()):
                    if isinstance(self.elements.get(sid), Signal):
                        lst = t2s.setdefault(eid, [])
                        if sid not in lst:
                            lst.append(sid)
        s2t: Dict[str, List[str]] = {}
        for tid, sids in t2s.items():
            for sid in sids:
                s2t.setdefault(sid, []).append(tid)
        return t2s, s2t

    def _turnout_plant_components(self) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], List[dict]]:
        """
        Groups turnouts and their guarding signals into connected interlocking plants (single
        turnouts, parallel-track crossovers, or ladders) by traversing:
          1. Turnout <-> Guarding Signal <-> Another Turnout (signals guarding multiple switches),
          2. Direct Turnout <-> Turnout neighbors (common/normal/reverse_neighbor),
          3. Crossover track link (two turnouts sharing the same `reverse_neighbor` TrackSegment).
        Never merges two turnouts explicitly bound to different WIU IDs.
        Returns `(t2s, s2t, components)` where each component has `turnouts`, `signals`, and `bound_wiu`.
        """
        t2s, s2t = self._turnout_guard_index()
        turnout_ids = sorted(eid for eid, el in self.elements.items() if isinstance(el, Turnout))
        if not turnout_ids:
            return t2s, s2t, []

        adj: Dict[str, set] = {tid: set() for tid in turnout_ids}

        def _link(a: str, b: str):
            if a == b or a not in adj or b not in adj:
                return
            wa = getattr(self.elements.get(a), "wiu_id", None)
            wb = getattr(self.elements.get(b), "wiu_id", None)
            if wa is not None and wb is not None:
                try:
                    if int(wa) != int(wb):
                        return
                except (ValueError, TypeError):
                    pass
            adj[a].add(b)
            adj[b].add(a)

        # 1. Shared guarding signals (guard -> switches -> their guards -> ...)
        for tids in s2t.values():
            if len(tids) >= 2:
                for i in range(len(tids)):
                    for j in range(i + 1, len(tids)):
                        _link(tids[i], tids[j])

        # 2. Direct turnout-to-turnout neighbor & 3. Shared reverse crossover leg
        rev_by_track: Dict[str, List[str]] = {}
        for tid in turnout_ids:
            t = self.elements[tid]
            for attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                nb = str(getattr(t, attr, "") or "").strip()
                if nb in adj:
                    _link(tid, nb)
            rv = str(getattr(t, "reverse_neighbor", "") or "").strip()
            if rv and isinstance(self.elements.get(rv), TrackSegment):
                rev_by_track.setdefault(rv, []).append(tid)
        for tids in rev_by_track.values():
            if len(tids) >= 2:
                for i in range(len(tids)):
                    for j in range(i + 1, len(tids)):
                        _link(tids[i], tids[j])

        seen: set = set()
        components: List[dict] = []
        for tid in turnout_ids:
            if tid in seen:
                continue
            comp_t: List[str] = []
            q = deque([tid])
            seen.add(tid)
            while q:
                cur = q.popleft()
                comp_t.append(cur)
                for nxt in sorted(adj.get(cur, ())):
                    if nxt not in seen:
                        seen.add(nxt)
                        q.append(nxt)
            comp_t.sort()
            sig_set: List[str] = []
            seen_s: set = set()
            for ct in comp_t:
                for sid in t2s.get(ct, ()):
                    if sid not in seen_s:
                        seen_s.add(sid)
                        sig_set.append(sid)
            wid_votes: Dict[int, int] = {}
            for ct in comp_t:
                w = getattr(self.elements.get(ct), "wiu_id", None)
                if w is not None:
                    try:
                        wid_votes[int(w)] = wid_votes.get(int(w), 0) + 1
                    except (ValueError, TypeError):
                        pass
            for sid in sig_set:
                b = self._signal_binding_of(self.elements.get(sid))
                w = b[0] if b is not None else getattr(self.elements.get(sid), "wiu_id", None)
                if w is not None:
                    try:
                        wid_votes[int(w)] = wid_votes.get(int(w), 0) + 1
                    except (ValueError, TypeError):
                        pass
            bound_wiu = max(wid_votes.items(), key=lambda kv: (kv[1], -kv[0]))[0] if wid_votes else None
            components.append({"turnouts": comp_t, "signals": sig_set, "bound_wiu": bound_wiu})
        return t2s, s2t, components

    def _signal_layout_context_wids(self, sids: Any) -> set:
        """WIU ids already bound on sibling heads or anywhere in the same connected turnout plant as `sids`."""
        out: set = set()
        sib = self._signal_sibling_map()
        _t2s, s2t, comps = self._turnout_plant_components()
        comp_by_t = {tid: c for c in comps for tid in c["turnouts"]}
        for sid in sids:
            others = list(sib.get(sid, ()))
            for tid in s2t.get(sid, ()):
                c = comp_by_t.get(tid)
                if c:
                    others.extend(c["signals"])
                    others.extend(c["turnouts"])
            for o in others:
                el_o = self.elements.get(o)
                b = self._signal_binding_of(el_o)
                w = b[0] if b is not None else getattr(el_o, "wiu_id", None)
                if w is not None:
                    try:
                        out.add(int(w))
                    except (ValueError, TypeError):
                        pass
        return out

    def _apply_signal_layout_priors(
        self, obs_sigs: Dict[str, dict], raw: Dict[str, List[dict]]
    ) -> Dict[str, List[dict]]:
        """
        Re-weights raw (wiu_id, sig_bit_offset) candidates of observed signals with layout-design knowledge:
          - same-mast siblings (same protected element + same rear track, different head position) share the
            exact same WIU id + bit window -> pool evidence between observed siblings and strongly favor the
            binding already applied to a sibling;
          - signals guarding any turnout across the connected interlocking plant share the plant bungalow
            (same WIU id) on DISJOINT 5-bit windows -> favor same-WIU disjoint candidates across the whole
            plant (both bound and simultaneously observed peers), penalize overlapping/identical windows.
        """
        sib = self._signal_sibling_map()
        _t2s, s2t, comps = self._turnout_plant_components()
        if not sib and not s2t:
            return raw
        comp_by_t = {tid: c for c in comps for tid in c["turnouts"]}

        def _bump(c: dict, pts: float, tag: str):
            c["score"] = round(float(c["score"]) + pts, 1)
            c.setdefault("layout_prior", []).append(tag)
            if pts > 0 and c["matched"] == c["total"]:
                if c["score"] >= 145.0:
                    c["confidence"] = "high"
                elif c["score"] >= 75.0 and c["confidence"] == "low":
                    c["confidence"] = "med"

        out: Dict[str, List[dict]] = {}
        for sid, rec in obs_sigs.items():
            n_obs = len(rec.get("observations") or ())
            cands = [dict(c) for c in (raw.get(sid) or [])]
            by_key = {(int(c["wiu_id"]), int(c["sig_bit_offset"])): c for c in cands}
            my_sibs = sib.get(sid, ())
            for sb in my_sibs:
                b = self._signal_binding_of(self.elements.get(sb))
                if b is not None and b in by_key:
                    _bump(by_key[b], 34.0, f"sibling_bound:{sb}")
                if sb in obs_sigs:
                    for c2 in (raw.get(sb) or ()):
                        key = (int(c2["wiu_id"]), int(c2["sig_bit_offset"]))
                        if key in by_key:
                            _bump(by_key[key], min(30.0, 0.3 * float(c2["score"])), f"sibling_obs:{sb}")
                        elif n_obs > 0 and int(c2.get("matched") or 0) >= 1:
                            inj = dict(c2)
                            inj["score"] = round(float(c2["score"]) * 0.8, 1)
                            inj["total"] = n_obs
                            inj["matched"] = min(n_obs, int(c2["matched"]))
                            inj["via_sibling"] = sb
                            inj["layout_prior"] = [f"sibling_obs:{sb}"]
                            inj["corroborated_signals"] = 1
                            if inj.get("confidence") == "high":
                                inj["confidence"] = "med"
                            cands.append(inj)
                            by_key[key] = inj

            # Collect connected plant turnouts & non-sibling plant guards
            seen_comps = []
            plant_turns: List[str] = []
            plant_guards: List[str] = []
            for tid in s2t.get(sid, ()):
                cp = comp_by_t.get(tid)
                if cp and id(cp) not in seen_comps:
                    seen_comps.append(id(cp))
                    for ct in cp["turnouts"]:
                        if ct not in plant_turns:
                            plant_turns.append(ct)
                    for cg in cp["signals"]:
                        if cg != sid and cg not in my_sibs and cg not in plant_guards:
                            plant_guards.append(cg)

            # Turnouts in this plant already carrying a WIU ID corroborate that WIU ID
            plant_twids = {
                int(self.elements[ct].wiu_id)
                for ct in plant_turns
                if getattr(self.elements.get(ct), "wiu_id", None) is not None
            }
            for tw in plant_twids:
                for key, c in by_key.items():
                    if key[0] == tw:
                        _bump(c, 20.0, f"plant_turnout_wiu:{tw}")

            for g in plant_guards:
                gb = self._signal_binding_of(self.elements.get(g))
                if gb is not None:
                    gw, go = gb
                    for key, c in by_key.items():
                        if key[0] != gw:
                            continue
                        d = abs(key[1] - go)
                        if d >= 5:
                            _bump(c, 24.0, f"plant:{g}")
                        elif d == 0:
                            _bump(c, -30.0, f"same_bits_as_other_mast:{g}")
                        else:
                            _bump(c, -22.0, f"overlaps:{g}")
                elif g in obs_sigs:
                    peer_best: Dict[int, set] = {}
                    for c2 in (raw.get(g) or ()):
                        if c2.get("confidence") in ("high", "med"):
                            peer_best.setdefault(int(c2["wiu_id"]), set()).add(int(c2["sig_bit_offset"]))
                    for key, c in by_key.items():
                        poffs = peer_best.get(key[0])
                        if not poffs:
                            continue
                        if any(abs(key[1] - po) >= 5 for po in poffs):
                            _bump(c, 16.0, f"plant_obs:{g}")
                        elif key[1] in poffs:
                            _bump(c, -18.0, f"plant_obs_same_bits:{g}")
            out[sid] = cands
        for sid, lst in raw.items():
            out.setdefault(sid, lst)
        return out

    # ---- WIU snapshot helpers & plant (turnout) inference -------------------------------------------------
    def _wiu_state_snapshots(self, wid: int, limit: int = 24) -> Tuple[List[str], List[Tuple[float, float]], int]:
        """Returns `(normalized bit strings, (first_ts, last_ts) intervals, base_bits)` of a WIU's recent distinct states."""
        dq = (self.wiu_change_history or {}).get(wid)
        if not dq:
            return [], [], 0
        trans = [t for t in list(dq)[-limit:] if isinstance(t, dict) and str(t.get("bits_bin") or "")]
        if not trans:
            return [], [], 0
        raw_base = max(int(t.get("base_bits") or len(str(t.get("bits_bin") or ""))) for t in trans)
        raw_base = max(1, min(128, raw_base))
        bins = [str(t["bits_bin"]).zfill(raw_base)[-raw_base:] for t in trans]
        try:
            an = self._get_cached_wiu_analysis(wid, dq, limit, self._get_signal_table_for_wiu(wid))
            ab = int(an.get("base_bits") or 0)
        except Exception:
            ab = 0
        if 0 < ab < raw_base:
            bins = [b[:ab] for b in bins]
            raw_base = ab
        ivs = [
            (
                float(t.get("first_ts") or t.get("ts") or 0.0),
                float(t.get("last_ts") or t.get("first_ts") or t.get("ts") or 0.0),
            )
            for t in trans
        ]
        return bins, ivs, raw_base

    @classmethod
    def _aspect_route_class(cls, aspect_str: str) -> Optional[str]:
        """'N' when the TOP head is permissive, 'D' (diverging) when top is restrictive but a lower head is permissive."""
        perm = cls._PERMISSIVE_LAMP_COLORS
        top = resolve_signal_lamp_aspect(aspect_str, "top")
        if top in perm:
            return "N"
        if (resolve_signal_lamp_aspect(aspect_str, "middle") in perm
                or resolve_signal_lamp_aspect(aspect_str, "bottom") in perm):
            return "D"
        return None

    @staticmethod
    def _guard_approach_side(g: Any, t: Any) -> str:
        """Which leg of turnout `t` signal `g` approaches from: 'common' (facing-point), 'normal', 'reverse', or ''."""
        rear = str(getattr(g, "rear_element", "") or "").strip()
        if not rear:
            return ""
        if rear == str(getattr(t, "common_neighbor", "") or "").strip():
            return "common"
        if rear == str(getattr(t, "normal_neighbor", "") or "").strip():
            return "normal"
        if rear == str(getattr(t, "reverse_neighbor", "") or "").strip():
            return "reverse"
        return ""

    def _expected_switch_states(
        self, t: Any, wid: int, bins: List[str], inferred_guards: Optional[Dict[str, Tuple[int, int]]] = None
    ) -> List[Optional[str]]:
        """
        Per WIU state snapshot, the switch alignment ('N'/'R'/None) implied by the aspects of signals guarding `t`
        (bound or plant-inferred) on `wid`: facing-point signal => TOP head permissive means NORMAL (top head
        protects the normal position), a lower head permissive with a restrictive top means REVERSE; a signal
        approaching from the normal/reverse leg with any permissive aspect means that leg is lined.
        Same-mast heads sharing an `(offset, side)` vote once cleanly per mast.
        """
        t2s, _ = self._turnout_guard_index()
        sig_tbl = self._get_signal_table_for_wiu(wid)
        guards: List[Tuple[Any, int, str]] = []
        seen_mast: set = set()
        for sid in t2s.get(t.id, ()):
            g = self.elements.get(sid)
            if g is None:
                continue
            b = self._signal_binding_of(g) or (inferred_guards or {}).get(sid)
            if b is None or int(b[0]) != int(wid):
                continue
            side = self._guard_approach_side(g, t) or "common"
            mk = (int(b[1]), side)
            if mk in seen_mast:
                continue
            seen_mast.add(mk)
            guards.append((g, int(b[1]), side))
        out: List[Optional[str]] = []
        for bs in bins:
            votes: List[str] = []
            for g, off, side in guards:
                if off + 5 > len(bs):
                    continue
                asp = str(sig_tbl.get(int(bs[off:off + 5], 2), DEFAULT_SIGNAL_TABLE.get(int(bs[off:off + 5], 2), "")))
                cls = self._aspect_route_class(asp)
                if cls is None:
                    continue
                if side == "common":
                    votes.append("N" if cls == "N" else "R")
                elif side == "normal":
                    votes.append("N")
                else:
                    votes.append("R")
            if not votes:
                out.append(None)
                continue
            n_n, n_r = votes.count("N"), votes.count("R")
            out.append("N" if n_n > n_r else ("R" if n_r > n_n else None))
        return out

    def _wiu_claimed_bits(self, wid: int, skip_id: str = "") -> set:
        """Bit positions of `wid` already claimed by layout signals / switches / occupancy bindings."""
        used: set = set()
        for eid, el in self.elements.items():
            if eid == skip_id or getattr(el, "wiu_id", None) is None:
                continue
            try:
                if int(el.wiu_id) != int(wid):
                    continue
            except (ValueError, TypeError):
                continue
            so = getattr(el, "sig_bit_offset", None)
            if so is not None:
                used.update(range(int(so), int(so) + 5))
            co = getattr(el, "cmd_bit_offset", None)
            if co is not None:
                used.update(range(int(co), int(co) + 2))
            oo = getattr(el, "occ_bit_offset", None)
            if oo is not None and getattr(el, "has_occ_bit", True):
                used.add(int(oo))
        return used

    def _infer_switch_bits(
        self,
        t: Any,
        wid: int,
        inferred_guards: Optional[Dict[str, Tuple[int, int]]] = None,
        extra_claimed: Optional[set] = None,
    ) -> Optional[dict]:
        """
        Finds the 2-bit switch window (`cmd_bit_offset`; 01=Normal, 10=Reverse) of turnout `t` inside WIU `wid` by:
          (1) windows that only take switch values {00,01,10} and actually toggle between 01 and 10;
          (2) agreement with the route implied by guarding signals (top head -> normal, lower head -> reverse);
          (3) agreement with user-reported train passages through `t` (which leg the train took);
          (4) the DP bit-field classifier's own switch suggestions.
        """
        bins, ivs, nb = self._wiu_state_snapshots(wid)
        if len(bins) < 2 or nb < 2:
            return None
        claimed = self._wiu_claimed_bits(wid, skip_id=t.id)
        if extra_claimed:
            claimed |= set(extra_claimed)
        exp = self._expected_switch_states(t, wid, bins, inferred_guards=inferred_guards)
        truth_list = list((getattr(self, "_turnout_passage_truth", None) or {}).get(t.id) or ())
        try:
            dp_sw = {
                int(s["offset"])
                for s in (self._get_cached_wiu_analysis(
                    wid, self.wiu_change_history[wid], 24, self._get_signal_table_for_wiu(wid)
                ).get("suggested_switches") or [])
            }
        except Exception:
            dp_sw = set()
        cands: List[dict] = []
        for off in range(0, nb - 1):
            if off in claimed or (off + 1) in claimed:
                continue
            vals = [int(b[off:off + 2], 2) for b in bins]
            if any(v == 3 for v in vals):
                continue
            core = {v for v in vals if v in (1, 2)}
            if core != {1, 2}:
                continue
            agree = disagree = 0
            for v, e in zip(vals, exp):
                if e is None or v not in (1, 2):
                    continue
                if (v == 1) == (e == "N"):
                    agree += 1
                else:
                    disagree += 1
            p_agree = p_dis = 0
            for ts_p, st_p, _ob in truth_list:
                idx = None
                for i, (f_ts, l_ts) in enumerate(ivs):
                    if f_ts <= ts_p + 2.0:
                        idx = i
                if idx is None or vals[idx] not in (1, 2):
                    continue
                if (vals[idx] == 1) == (st_p == "N"):
                    p_agree += 1
                else:
                    p_dis += 1
            score = 10.0 * agree - 14.0 * disagree + 16.0 * p_agree - 20.0 * p_dis + 6.0
            if off in dp_sw:
                score += 10.0
            if 0 in vals:
                score += 3.0  # in-transit 00 observed between 01 and 10: classic switch throw
            conf = "low"
            if (agree + p_agree) >= 3 and (disagree + p_dis) == 0:
                conf = "high"
            elif (agree + p_agree) >= 1 and (disagree + p_dis) == 0:
                conf = "med"
            cands.append({
                "cmd_bit_offset": off,
                "score": round(score, 1),
                "confidence": conf,
                "agree": agree,
                "disagree": disagree,
                "passage_agree": p_agree,
                "passage_disagree": p_dis,
                "dp_switch": off in dp_sw,
            })
        if not cands:
            return None
        cands.sort(key=lambda c: (-c["score"], c["cmd_bit_offset"]))
        # Only suggest switch bits when there is real corroboration (no low-confidence guesses or non-high ties)
        top_c = cands[0]
        if top_c["confidence"] == "low" or (top_c["disagree"] + top_c["passage_disagree"]) > 0:
            return None
        if len(cands) >= 2 and top_c["confidence"] != "high" and (top_c["score"] - cands[1]["score"]) < 3.0:
            return None
        best = dict(top_c)
        best["wiu_id"] = int(wid)
        best["turnout_id"] = t.id
        best["candidates"] = [dict(top_c)]
        best["evidence"] = (
            f"sw bits @{best['cmd_bit_offset']} toggle 01<->10; signals agree {best['agree']}/"
            f"{best['agree'] + best['disagree']}, passages agree {best['passage_agree']}/"
            f"{best['passage_agree'] + best['passage_disagree']}"
        )
        return best

    def _record_turnout_passage(self, ot: dict, old_idx: int, new_idx: int, ts: float):
        """
        When the user moves an observed train beyond a turnout on its corridor, the leg it took reveals the
        turnout's alignment at that moment (normal vs reverse) -> ground truth for decoding switch bits.
        """
        steps = (ot.get("corridor") or {}).get("steps") or []
        if not steps or new_idx <= old_idx:
            return
        store = getattr(self, "_turnout_passage_truth", None)
        if store is None:
            store = {}
            self._turnout_passage_truth = store
        for j in range(max(0, old_idx), min(new_idx, len(steps) - 1)):
            el = self.elements.get(steps[j].get("elem_id"))
            if not isinstance(el, Turnout):
                continue
            nxt = steps[j + 1].get("elem_id")
            prv = steps[j - 1].get("elem_id") if j > 0 else None
            state = None
            if nxt and nxt == el.normal_neighbor:
                state = "N"
            elif nxt and nxt == el.reverse_neighbor:
                state = "R"
            elif nxt and nxt == el.common_neighbor:
                if prv and prv == el.normal_neighbor:
                    state = "N"
                elif prv and prv == el.reverse_neighbor:
                    state = "R"
            if state is None:
                continue
            lst = store.setdefault(el.id, [])
            if lst and abs(float(lst[-1][0]) - ts) < 30.0 and lst[-1][1] == state:
                continue
            lst.append((round(ts, 3), state, ot.get("obs_id")))
            del lst[:-8]

    def _applied_wiu_ids(self) -> set:
        """WIU ids the user explicitly applied/confirmed on layout elements (ground truth)."""
        out: set = set()
        for rec in (getattr(self, "confirmed_element_overrides", None) or {}).values():
            if isinstance(rec, dict) and rec.get("wiu_id") is not None:
                try:
                    out.add(int(rec["wiu_id"]))
                except (ValueError, TypeError):
                    pass
        return out

    def _ctc_site_applied_wiu(self, ctc_id: Any) -> Optional[int]:
        """The user-applied WIU whose `7RRRSUBNNNNN` maps to this CTC ID's `rr.SUBNNN.XX.*` site, if any."""
        cid = str(ctc_id or "").strip()
        if not cid:
            return None
        for wid in sorted(self._applied_wiu_ids()):
            compat, _rs, same_site = self._wiu_ctc_rr_subdiv_affinity(wid, cid)
            if compat and same_site:
                return wid
        return None

    def _plant_elements_for_wiu(self, wid: int) -> List[str]:
        """Turnouts (including connected crossover/ladder plants), then tracks around `wid` lacking a CTC binding."""
        turnouts: List[str] = []
        tracks: List[str] = []
        t2s, _s2t, comps = self._turnout_plant_components()
        comp_by_t = {tid: c for c in comps for tid in c["turnouts"]}
        for el in self.elements.values():
            if not isinstance(el, Signal):
                continue
            b = self._signal_binding_of(el)
            if b is None or b[0] != int(wid):
                continue
            for attr in ("protects_element", "rear_element"):
                eid = str(getattr(el, attr, "") or "").strip()
                tel = self.elements.get(eid)
                if tel is None:
                    continue
                if isinstance(tel, Turnout):
                    comp = comp_by_t.get(eid)
                    t_grp = comp["turnouts"] if (comp and (comp.get("bound_wiu") in (None, int(wid)))) else [eid]
                    for ct in t_grp:
                        if ct not in turnouts:
                            turnouts.append(ct)
                        t_el = self.elements.get(ct)
                        if isinstance(t_el, Turnout):
                            for n_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                                nid = str(getattr(t_el, n_attr, "") or "").strip()
                                if nid and isinstance(self.elements.get(nid), TrackSegment) and nid not in tracks:
                                    tracks.append(nid)
                elif isinstance(tel, TrackSegment) and eid not in tracks:
                    tracks.append(eid)
        for tid, t_el in self.elements.items():
            if isinstance(t_el, Turnout) and getattr(t_el, "wiu_id", None) is not None:
                try:
                    if int(t_el.wiu_id) == int(wid) and tid not in turnouts:
                        turnouts.append(tid)
                        for n_attr in ("common_neighbor", "normal_neighbor", "reverse_neighbor"):
                            nid = str(getattr(t_el, n_attr, "") or "").strip()
                            if nid and isinstance(self.elements.get(nid), TrackSegment) and nid not in tracks:
                                tracks.append(nid)
                except (ValueError, TypeError):
                    pass
        out = [e for e in turnouts + tracks if not str(getattr(self.elements[e], "ctc_id", "") or "").strip()]
        return out

    def _infer_ctc_rule(
        self, el: Any, events: List[dict], truth: Optional[List[Tuple[float, str, Any]]] = None,
        switch_flips: Optional[List[Tuple[float, str]]] = None,
    ) -> Tuple[str, List[str]]:
        """
        Suggests a `ctc_rules` expression from observed CTC bit changes (`{"ts","kc","bits":["+K11","-K12"]}`):
          - Track occupancy: the bit that rose when the train arrived ('K11'), or fell ('!K11');
          - Turnout (True => Reversed): bit rising together with a reverse alignment ('K11'), with a normal
            alignment ('!K11') -- alignment known from user passage truth or decoded switch-bit flips;
          - Signal (True => Green): the bit that FELL when the observed signal dropped ('K11').
        Returns `(best_rule, alternates)`.
        """
        tok_re = re.compile(r"^([+-])([A-Za-z]\d+)$")
        votes: Dict[str, float] = {}

        def _vote(rule: str, w: float):
            votes[rule] = votes.get(rule, 0.0) + w

        def _toks(ev: dict) -> List[Tuple[str, str]]:
            res = []
            for b in (ev.get("bits") or ev.get("changed_bits") or ()):
                m = tok_re.match(str(b).strip())
                if m:
                    res.append((m.group(1), m.group(2).upper()))
            return res

        evs = sorted((e for e in events if _toks(e)), key=lambda e: float(e.get("ts") or 0.0))
        if not evs:
            return "", []
        ks = [e for e in evs if str(e.get("kc") or "K").upper() != "C"]
        if ks:
            evs = ks
        if isinstance(el, Turnout):
            refs: List[Tuple[float, str, float]] = (
                [(float(a), b, 90.0) for a, b, *_ in (truth or ())]  # user-reported passage: coarse timing
                + [(float(a), b, 8.0) for a, b in (switch_flips or ())]  # decoded switch flips: tight timing
            )
            for ref_ts, state, lim in refs:
                best_e = min(evs, key=lambda e: abs(float(e.get("ts") or 0.0) - ref_ts))
                if abs(float(best_e.get("ts") or 0.0) - ref_ts) > lim:
                    continue
                for sign, tok in _toks(best_e):
                    direct = (state == "R") == (sign == "+")
                    _vote(tok if direct else "!" + tok, 1.0)
            if not votes:
                for sign, tok in _toks(evs[0]):
                    _vote(tok if sign == "+" else "!" + tok, 0.25)
        elif isinstance(el, Signal):
            for e in evs:
                for sign, tok in _toks(e):
                    if sign == "-":
                        _vote(tok, 1.0)
                    else:
                        _vote("!" + tok, 0.5)
        else:
            first = evs[0]
            for sign, tok in _toks(first):
                _vote(tok if sign == "+" else "!" + tok, 1.0 if sign == "+" else 0.6)
            for e in evs[1:]:
                for sign, tok in _toks(e):
                    r = tok if sign == "+" else "!" + tok
                    if r in votes:
                        votes[r] += 0.25
        if not votes:
            return "", []
        ranked = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))
        return ranked[0][0], [r for r, _ in ranked[1:4]]

    def _ctc_apply_descriptor(self, ot: dict, dc: dict) -> Optional[dict]:
        """Builds the Viewer [Apply] payload for a CTC packet discovered by observed train `ot`."""
        target = str(dc.get("mapped_elem") or dc.get("candidate_elem") or "").strip()
        el = self.elements.get(target) if target else None
        if not isinstance(el, (TrackSegment, Turnout, Signal)):
            return None
        cid = str(dc.get("ctc_id") or "").strip()
        if not cid:
            return None
        truth = (getattr(self, "_turnout_passage_truth", None) or {}).get(target) if isinstance(el, Turnout) else None
        rule, alts = self._infer_ctc_rule(el, list(dc.get("bit_events") or ()), truth=truth)
        cur_cid = str(getattr(el, "ctc_id", "") or "").strip()
        site_w = dc.get("site_wiu_id")
        return {
            "elem_id": target,
            "elem_type": el.elem_type,
            "ctc_id": cid,
            "ctc_rules": rule,
            "alt_rules": alts,
            "already_applied": bool(cur_cid and ctc_id_matches(cur_cid, cid) and (not rule or str(el.ctc_rules or "") == rule)),
            "site_match": site_w is not None,
            "site_wiu_id": site_w,
            "reason": (
                f"site match with applied WIU {site_w}" if site_w is not None
                else f"observed with train {ot.get('name') or ot.get('obs_id')}"
            ),
        }

    def _wiu_turnout_apply_descriptor(self, dw: dict) -> Optional[dict]:
        """Builds the Viewer [Apply] payload for an observed-train WIU targeting a layout Turnout."""
        target = str(dw.get("mapped_elem") or dw.get("candidate_elem") or "").strip()
        t = self.elements.get(target) if target else None
        if not isinstance(t, Turnout):
            return None
        try:
            wid = int(dw["wiu_id"])
        except (ValueError, TypeError, KeyError):
            return None
        sw_inf = self._infer_switch_bits(t, wid) if t.cmd_bit_offset is None else None
        cmd_off = sw_inf["cmd_bit_offset"] if sw_inf is not None else t.cmd_bit_offset
        cur_w = getattr(t, "wiu_id", None)
        already = (
            cur_w is not None
            and int(cur_w) == wid
            and (cmd_off is None or t.cmd_bit_offset == cmd_off)
        )
        return {
            "turnout_id": target,
            "elem_id": target,
            "elem_type": "turnout",
            "wiu_id": wid,
            "cmd_bit_offset": int(cmd_off) if cmd_off is not None else None,
            "confidence": sw_inf["confidence"] if sw_inf is not None else ("high" if dw.get("attribution") == "high" else "med"),
            "already_applied": bool(already),
        }

    def compute_plant_inferences(self) -> List[dict]:
        """
        Analyzes each connected turnout plant (single turnout, parallel-track crossover, or ladder)
        by transitively following guarding signals <-> turnouts across the plant:
          - `signal_inferences`: WIU id + bit window for unbound guarding signals (sibling exact copy,
            observed aspect match, or unique remaining free signal window after plant bit exclusions);
          - `wiu_inference`: inferred WIU ID for an unbound turnout from its plant / multi-head guards;
          - `switch_inference`: 2-bit switch window decoded from guarding signals + passage truth;
          - `ctc_matches`: highest-confidence site-matching CTC ID (`rr.SUBNNN.XX.*`) for the plant.
        """
        t2s, s2t, comps = self._turnout_plant_components()
        if not t2s:
            return []
        sib = self._signal_sibling_map()
        truth_all = getattr(self, "_turnout_passage_truth", None) or {}

        # Merge standalone + train-attached observed signal records for plant resolution
        obs_sig_lookup: Dict[str, dict] = {}
        for sid_s, rec_s in (getattr(self, "standalone_observed_signals", None) or {}).items():
            obs_sig_lookup[sid_s] = rec_s
        for ot in (self.observed_trains or {}).values():
            if ot.get("observed_signals"):
                self._match_observed_signals_to_wius(ot)
            for sid_s, rec_s in (ot.get("observed_signals") or {}).items():
                if sid_s not in obs_sig_lookup or len(rec_s.get("wiu_candidates") or ()) > len(obs_sig_lookup[sid_s].get("wiu_candidates") or ()):
                    obs_sig_lookup[sid_s] = rec_s

        dp_sigs_cache: Dict[int, List[int]] = {}

        def _dp_sigs_for(wid: int) -> List[int]:
            if wid in dp_sigs_cache:
                return dp_sigs_cache[wid]
            offs: List[int] = []
            if (self.wiu_change_history or {}).get(wid):
                try:
                    an = self._get_cached_wiu_analysis(
                        wid, self.wiu_change_history[wid], 24, self._get_signal_table_for_wiu(wid)
                    )
                    offs = [int(s["offset"]) for s in (an.get("suggested_signals") or [])]
                except Exception:
                    offs = []
            dp_sigs_cache[wid] = offs
            return offs

        plants: List[dict] = []
        for comp in comps:
            comp_turns = [tid for tid in comp["turnouts"] if tid in t2s and isinstance(self.elements.get(tid), Turnout)]
            if not comp_turns:
                continue
            comp_sigs = [sid for sid in comp["signals"] if isinstance(self.elements.get(sid), Signal)]

            # Observed consensus WIU per turnout and across the plant (when signals not yet applied)
            obs_votes_by_t: Dict[str, Dict[int, List[str]]] = {}
            obs_votes_comp: Dict[int, List[str]] = {}
            for tid in comp_turns:
                tv: Dict[int, List[str]] = {}
                for sid in t2s.get(tid, ()):
                    for wc in (obs_sig_lookup.get(sid, {}).get("wiu_candidates") or []):
                        if wc.get("confidence") in ("high", "med"):
                            try:
                                wid_c = int(wc["wiu_id"])
                            except (ValueError, TypeError):
                                continue
                            tv.setdefault(wid_c, []).append(sid)
                            if sid not in obs_votes_comp.get(wid_c, ()):
                                obs_votes_comp.setdefault(wid_c, []).append(sid)
                obs_votes_by_t[tid] = tv

            # Pick plant-wide WIU: applied/bound elements first, else >=2 guarding signals agreeing
            comp_wiu = comp.get("bound_wiu")
            if comp_wiu is None and obs_votes_comp:
                multi_obs = [(wid_c, sids_c) for wid_c, sids_c in obs_votes_comp.items() if len(sids_c) >= 2]
                if len(multi_obs) == 1:
                    comp_wiu = multi_obs[0][0]
                elif multi_obs:
                    comp_wiu = max(multi_obs, key=lambda kv: (len(kv[1]), -kv[0]))[0]

            # Per-turnout anchor WIU (own bound/multi-guard WIU, falling back to connected plant WIU)
            eff_wiu: Dict[str, Optional[int]] = {}
            for tid in comp_turns:
                t = self.elements[tid]
                direct_votes: Dict[int, int] = {}
                for sid in t2s.get(tid, ()):
                    el_g = self.elements.get(sid)
                    b = self._signal_binding_of(el_g)
                    gw = b[0] if b is not None else getattr(el_g, "wiu_id", None)
                    if gw is not None:
                        try:
                            direct_votes[int(gw)] = direct_votes.get(int(gw), 0) + 1
                        except (ValueError, TypeError):
                            pass
                if t.wiu_id is not None:
                    try:
                        direct_votes[int(t.wiu_id)] = direct_votes.get(int(t.wiu_id), 0) + 1
                    except (ValueError, TypeError):
                        pass
                if direct_votes:
                    eff_wiu[tid] = max(direct_votes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
                elif obs_votes_by_t.get(tid):
                    # Two+ guards/heads on this turnout observed on same WIU (high/med) identify its WIU
                    tv = obs_votes_by_t[tid]
                    multi_t = [(w, s) for w, s in tv.items() if len(s) >= 2]
                    if multi_t:
                        eff_wiu[tid] = max(multi_t, key=lambda kv: (len(kv[1]), -kv[0]))[0]
                    else:
                        eff_wiu[tid] = comp_wiu
                else:
                    eff_wiu[tid] = comp_wiu

            # Stage A: resolve same-mast siblings & directly observed guards; Stage B: decode switches using strong
            # claims so a speculative DP signal window cannot overlap/block a 2-bit switch; Stage C: resolve unique
            # remaining free DP signal windows; Stage D: retry switch decoding if newly resolved signals unlocked one.
            claimed_by_wid: Dict[int, set] = {}
            strong_claimed_by_wid: Dict[int, set] = {}
            resolved_guards: Dict[str, Tuple[int, int]] = {}
            resolved_sig_inf: Dict[str, dict] = {}
            for sid in comp_sigs:
                b = self._signal_binding_of(self.elements[sid])
                if b is not None:
                    resolved_guards[sid] = b
                    for cmap in (claimed_by_wid, strong_claimed_by_wid):
                        cmap.setdefault(b[0], set(self._wiu_claimed_bits(b[0]))).update(range(b[1], b[1] + 5))

            def _resolve_guard_pass(allow_dp_guess: bool) -> None:
                for _pass in range(len(comp_sigs) + 1):
                    progressed = False
                    for sid in comp_sigs:
                        if sid in resolved_guards:
                            continue
                        # Pass 1: exact same-mast sibling (bound or resolved earlier)
                        exact = None
                        for sb in sib.get(sid, ()):
                            if sb in resolved_guards:
                                exact = (sb, resolved_guards[sb])
                                break
                        if exact is not None:
                            wid_e, off_e = exact[1]
                            resolved_guards[sid] = (wid_e, off_e)
                            resolved_sig_inf[sid] = {
                                "signal_id": sid, "wiu_id": wid_e, "sig_bit_offset": off_e,
                                "confidence": "high", "source": "sibling", "via": exact[0],
                                "reason": f"same mast as {exact[0]} (same protects/rear, different head)",
                            }
                            for cmap in (claimed_by_wid, strong_claimed_by_wid):
                                cmap.setdefault(wid_e, set(self._wiu_claimed_bits(wid_e))).update(range(off_e, off_e + 5))
                            progressed = True
                            continue

                        # Determine target WIU for this guard from its guarded turnouts (or plant WIU)
                        g_votes: Dict[int, int] = {}
                        for tid in s2t.get(sid, ()):
                            w = eff_wiu.get(tid)
                            if w is not None:
                                g_votes[w] = g_votes.get(w, 0) + 1
                        g_wid = max(g_votes.items(), key=lambda kv: (kv[1], -kv[0]))[0] if g_votes else comp_wiu
                        if g_wid is None:
                            continue
                        cset = claimed_by_wid.setdefault(g_wid, set(self._wiu_claimed_bits(g_wid)))
                        scset = strong_claimed_by_wid.setdefault(g_wid, set(self._wiu_claimed_bits(g_wid)))

                        # Pass 2: observed aspect candidates matching g_wid without bit collision
                        obs_c = [
                            c for c in (obs_sig_lookup.get(sid, {}).get("wiu_candidates") or [])
                            if int(c.get("wiu_id", -1)) == g_wid
                            and c.get("confidence") in ("high", "med")
                            and not any(b in cset for b in range(int(c["sig_bit_offset"]), int(c["sig_bit_offset"]) + 5))
                        ]
                        if obs_c:
                            off_o = int(obs_c[0]["sig_bit_offset"])
                            resolved_guards[sid] = (g_wid, off_o)
                            resolved_sig_inf[sid] = {
                                "signal_id": sid, "wiu_id": g_wid, "sig_bit_offset": off_o,
                                "confidence": obs_c[0]["confidence"], "source": "observed",
                                "reason": f"observed aspects match plant WIU {g_wid} (disjoint bits)",
                            }
                            cset.update(range(off_o, off_o + 5))
                            scset.update(range(off_o, off_o + 5))
                            progressed = True
                            continue

                        if not allow_dp_guess:
                            continue
                        # Pass 3: unique remaining unclaimed DP signal window in g_wid
                        free = [o for o in _dp_sigs_for(g_wid) if not any(b in cset for b in range(o, o + 5))]
                        if len(free) == 1:
                            off_f = free[0]
                            resolved_guards[sid] = (g_wid, off_f)
                            resolved_sig_inf[sid] = {
                                "signal_id": sid, "wiu_id": g_wid, "sig_bit_offset": off_f,
                                "confidence": "med", "source": "plant_wiu",
                                "reason": f"unique free signal window in plant WIU {g_wid} (disjoint from other guards)",
                            }
                            cset.update(range(off_f, off_f + 5))
                            progressed = True
                    if not progressed:
                        break

            def _decode_plant_switches(existing: Dict[str, Optional[dict]]) -> None:
                for tid in comp_turns:
                    if existing.get(tid) is not None:
                        continue
                    t = self.elements[tid]
                    anchor = eff_wiu.get(tid)
                    sw_wid = int(t.wiu_id) if t.wiu_id is not None else anchor
                    if sw_wid is None or t.cmd_bit_offset is not None:
                        continue
                    sw_cset = strong_claimed_by_wid.get(int(sw_wid))
                    sw_i = self._infer_switch_bits(
                        t, int(sw_wid), inferred_guards=resolved_guards, extra_claimed=sw_cset
                    )
                    if sw_i is not None:
                        existing[tid] = sw_i
                        bits_sw = range(int(sw_i["cmd_bit_offset"]), int(sw_i["cmd_bit_offset"]) + 2)
                        for cmap in (claimed_by_wid, strong_claimed_by_wid):
                            cmap.setdefault(int(sw_wid), set(self._wiu_claimed_bits(int(sw_wid)))).update(bits_sw)

            _resolve_guard_pass(allow_dp_guess=False)
            sw_inf_by_tid: Dict[str, Optional[dict]] = {}
            _decode_plant_switches(sw_inf_by_tid)
            _resolve_guard_pass(allow_dp_guess=True)
            _decode_plant_switches(sw_inf_by_tid)

            # Build per-turnout inference entries (switch bits excluded progressively per plant WIU)
            for tid in comp_turns:
                t = self.elements[tid]
                guards = [self.elements[s] for s in t2s[tid] if isinstance(self.elements.get(s), Signal)]
                anchor = eff_wiu.get(tid)
                sig_infs = [resolved_sig_inf[g.id] for g in guards if g.id in resolved_sig_inf]
                sw_inf = sw_inf_by_tid.get(tid)

                # Turnout WIU ID inference (especially when >=2 heads/guards on this turnout point to anchor)
                wiu_inf = None
                if t.wiu_id is None and anchor is not None:
                    supp_guards = [
                        g for g in guards
                        if (g.id in resolved_guards and resolved_guards[g.id][0] == anchor)
                        or (getattr(g, "wiu_id", None) is not None and int(g.wiu_id) == anchor)
                    ]
                    supp_positions = {normalize_signal_head_position(g.position) for g in supp_guards}
                    if len(supp_positions) >= 2 or len(supp_guards) >= 2 or (sw_inf is not None and sw_inf.get("confidence") == "high"):
                        w_conf = "high"
                    else:
                        w_conf = "med"
                    if len(supp_positions) >= 2:
                        w_reason = f"{len(supp_positions)} heads ({','.join(sorted(supp_positions))}) on WIU {anchor}"
                    elif supp_guards:
                        w_reason = f"guard signal(s) ({','.join(g.id for g in supp_guards[:3])}) on WIU {anchor}"
                    else:
                        w_reason = f"connected plant shares WIU {anchor}"
                    wiu_inf = {
                        "turnout_id": tid,
                        "wiu_id": int(anchor),
                        "cmd_bit_offset": int(sw_inf["cmd_bit_offset"]) if sw_inf is not None else None,
                        "confidence": w_conf,
                        "supporting_guards": [g.id for g in supp_guards],
                        "reason": w_reason,
                    }

                entry: Dict[str, Any] = {
                    "turnout_id": tid,
                    "wiu_id": anchor,
                    "plant_turnouts": list(comp_turns),
                    "guards": [
                        {
                            "signal_id": g.id,
                            "position": normalize_signal_head_position(g.position),
                            "rear_element": g.rear_element or "",
                            "approach": self._guard_approach_side(g, t) or "?",
                            "wiu_id": (self._signal_binding_of(g) or (None, None))[0],
                            "sig_bit_offset": (self._signal_binding_of(g) or (None, None))[1],
                        }
                        for g in guards
                    ],
                    "signal_inferences": sig_infs,
                    "wiu_inference": wiu_inf,
                    "wiu_bound": int(t.wiu_id) if t.wiu_id is not None else None,
                    "switch_inference": sw_inf,
                    "switch_bound": t.cmd_bit_offset,
                    "passage_truth": [
                        {"ts": a, "state": b, "obs_id": c} for a, b, c in (truth_all.get(tid) or ())
                    ],
                    "ctc_matches": [],
                }

                # CTC site matches (`rr.SUBNNN.XX.*`)
                if anchor is not None:
                    ids: set = set(str(k) for k in (self._ctc_change_counts or {}).keys())
                    for dq_c in (self.ctc_packet_history or {}).values():
                        if dq_c and dq_c[-1].get("ctc_id"):
                            ids.add(str(dq_c[-1]["ctc_id"]))
                    ev_chg = getattr(self, "_ctc_ever_changed_bits", None) or {}
                    flips: List[Tuple[float, str]] = []
                    if sw_inf is not None and sw_inf.get("wiu_id") is not None:
                        bins, ivs, _nb = self._wiu_state_snapshots(int(sw_inf["wiu_id"]))
                        off_s = int(sw_inf["cmd_bit_offset"])
                        prev_v = None
                        for bs, iv in zip(bins, ivs):
                            v = int(bs[off_s:off_s + 2], 2)
                            if v in (1, 2):
                                if prev_v is not None and v != prev_v:
                                    flips.append((iv[0], "N" if v == 1 else "R"))
                                prev_v = v
                    for cid in sorted(ids):
                        compat, _rs, same_site = self._wiu_ctc_rr_subdiv_affinity(int(anchor), cid)
                        if not (compat and same_site):
                            continue
                        evs = [
                            {"ts": e.get("ts"), "kc": e.get("kc"), "bits": e.get("changed_bits")}
                            for e in (self.wiu_change_timeline or ())
                            if e.get("kind") == "CTC" and str(e.get("id")) == cid
                        ]
                        rule, alts = self._infer_ctc_rule(
                            t, evs, truth=list(truth_all.get(tid) or ()), switch_flips=flips
                        )
                        entry["ctc_matches"].append({
                            "ctc_id": cid,
                            "priority": "site_match",
                            "change_count": int((self._ctc_change_counts or {}).get(cid, 0)),
                            "ever_changed_k_bits": sorted(ev_chg.get((cid, "K"), set())),
                            "ever_changed_c_bits": sorted(ev_chg.get((cid, "C"), set())),
                            "turnout_ctc_rules": rule,
                            "alt_rules": alts[:1] if rule else [],
                            "already_applied": bool(str(t.ctc_id or "").strip() and ctc_id_matches(t.ctc_id, cid)),
                        })
                    if entry["ctc_matches"]:
                        entry["ctc_matches"].sort(
                            key=lambda cm: (0 if cm.get("turnout_ctc_rules") else 1, -int(cm.get("change_count") or 0), str(cm.get("ctc_id") or ""))
                        )
                        if any(cm.get("turnout_ctc_rules") for cm in entry["ctc_matches"]):
                            entry["ctc_matches"] = [cm for cm in entry["ctc_matches"] if cm.get("turnout_ctc_rules")][:1]
                        else:
                            entry["ctc_matches"] = entry["ctc_matches"][:1]
                plants.append(entry)
        plants.sort(key=lambda p: p["turnout_id"])
        return plants

    def _signals_are_colocated(self, sid_a: str, sid_b: str) -> Tuple[bool, bool]:
        """
        Returns `(is_colocated, is_same_mast)` for two distinct Signal elements:
          - `is_same_mast`: same direction + same protects_element (e.g. top & bottom heads on one mast)
          - `is_colocated`: opposing or sibling signals at the same signal location / CP bungalow
            (sharing a protected/rear track/turnout or within <= 6.0 logical grid units).
        """
        if sid_a == sid_b:
            return False, False
        ea = self.elements.get(sid_a)
        eb = self.elements.get(sid_b)
        if ea is None or eb is None:
            return False, False
        dir_a = str(getattr(ea, "direction", "") or "").strip().upper()
        dir_b = str(getattr(eb, "direction", "") or "").strip().upper()
        prot_a = str(getattr(ea, "protects_element", "") or "").strip()
        prot_b = str(getattr(eb, "protects_element", "") or "").strip()
        rear_a = str(getattr(ea, "rear_element", "") or "").strip()
        rear_b = str(getattr(eb, "rear_element", "") or "").strip()
        pos_a = normalize_signal_head_position(getattr(ea, "position", "top"))
        pos_b = normalize_signal_head_position(getattr(eb, "position", "top"))
        # Layout-design rule: signals that protect the SAME element from the SAME rear track but differ
        # only in head position (top/middle/bottom) are heads of one mast -> same WIU id + same bit set.
        # (When neither signal names a rear track, fall back to identical travel direction.)
        if prot_a and prot_a == prot_b and pos_a != pos_b and rear_a == rear_b and (rear_a or (dir_a and dir_a == dir_b)):
            return True, True
        if self._signal_local_tracks(sid_a) & self._signal_local_tracks(sid_b):
            return True, False
        try:
            dx = float(getattr(ea, "x", 0.0)) - float(getattr(eb, "x", 0.0))
            dy = float(getattr(ea, "y", 0.0)) - float(getattr(eb, "y", 0.0))
            if (dx * dx + dy * dy) <= 36.0:  # <= 6 grid units (same signal bridge / CP)
                return True, False
        except (ValueError, TypeError):
            pass
        return False, False

    @staticmethod
    def _keep_highest_confidence(cands: List[dict], max_items: int = 2) -> List[dict]:
        """Filters sorted candidates down to ONLY the highest confidence tier present (1 winner, <= max_items on ties)."""
        if not cands:
            return []
        rank_map = {"high": 2, "med": 1, "low": 0}
        c_sorted = sorted(cands, key=lambda c: (-int(c.get("matched") or 0), -float(c.get("score") or 0.0), int(c.get("wiu_id") or 0), int(c.get("sig_bit_offset") or 0)))
        best_rank = max(rank_map.get(str(c.get("confidence") or "low").lower(), 0) for c in c_sorted)
        top_matched = int(c_sorted[0].get("matched") or 0)
        tier = [
            c for c in c_sorted
            if rank_map.get(str(c.get("confidence") or "low").lower(), 0) == best_rank
            and int(c.get("matched") or 0) == top_matched
        ]
        if not tier:
            return c_sorted[:1]
        top_score = float(tier[0].get("score") or 0.0)
        tier = [c for c in tier if (top_score - float(c.get("score") or 0.0)) <= 10.0]
        if len(tier) >= 2 and (top_score - float(tier[1].get("score") or 0.0)) > 2.0:
            return tier[:1]
        return tier[:max_items]

    def _apply_colocated_signal_bungalow_bonus(self, obs_sigs: Dict[str, dict], raw_cands_by_sid: Dict[str, List[dict]]):
        """
        Jointly corroborates co-located observed signals (e.g. opposing East=Green & West=Red
        signals at the user's spot, or multi-head lamps on the same mast):
          - Opposing/sibling signals at the same spot wired to the SAME WIU bungalow have distinct
            non-overlapping 5-bit windows (`|off_a - off_b| >= 5`) -> strong +24.0 corroboration!
          - Twin-track sibling WIUs at the same milepost/CP (`dev_id // 100` match, `|diff| <= 5`) -> +14.0!
          - Multi-head lamps on the same mast share the EXACT SAME `(wiu_id, sig_bit_offset)` -> +28.0!
        """
        sids = list(obs_sigs.keys())
        # Layout-design priors (same-mast siblings share WIU+bits; plant guards share the WIU with disjoint bits)
        raw_cands_by_sid = self._apply_signal_layout_priors(obs_sigs, raw_cands_by_sid)
        if len(sids) < 2:
            for sid, rec in obs_sigs.items():
                cands = list(raw_cands_by_sid.get(sid) or [])
                rec["wiu_candidates"] = self._keep_highest_confidence(cands)
            return

        # Precompute (wiu_id -> set of matched offsets, and site -> set of wids) per signal
        sid_wid_offs: Dict[str, Dict[int, set]] = {}
        sid_site_wids: Dict[str, Dict[Tuple[Any, Any, int], List[Tuple[int, int]]]] = {}
        for sid in sids:
            wm: Dict[int, set] = {}
            sm: Dict[Tuple[Any, Any, int], List[Tuple[int, int]]] = {}
            for c in (raw_cands_by_sid.get(sid) or ()):
                wid = int(c["wiu_id"])
                off = int(c["sig_bit_offset"])
                wm.setdefault(wid, set()).add(off)
                wi = extract_wiu_rr_and_subdiv(wid, self.rrdata)
                dv = wi.get("device_id")
                if dv is not None and int(dv) >= 100:
                    sk = (wi.get("rr_id"), wi.get("subdiv_id"), int(dv) // 100)
                    sm.setdefault(sk, []).append((wid, int(dv)))
            sid_wid_offs[sid] = wm
            sid_site_wids[sid] = sm

        for sid in sids:
            rec = obs_sigs[sid]
            raw_list = raw_cands_by_sid.get(sid) or []
            if not raw_list:
                rec["wiu_candidates"] = []
                continue
            coloc_peers: List[Tuple[str, bool]] = []
            for other_sid in sids:
                if other_sid == sid:
                    continue
                is_col, is_mast = self._signals_are_colocated(sid, other_sid)
                if is_col:
                    coloc_peers.append((other_sid, is_mast))
            if not coloc_peers:
                rec["wiu_candidates"] = self._keep_highest_confidence(raw_list)
                continue

            boosted: List[dict] = []
            for c in raw_list:
                wid = int(c["wiu_id"])
                off = int(c["sig_bit_offset"])
                bonus = 0.0
                corrob_cnt = 0
                wi = extract_wiu_rr_and_subdiv(wid, self.rrdata)
                dv = wi.get("device_id")
                sk = (wi.get("rr_id"), wi.get("subdiv_id"), int(dv) // 100) if (dv is not None and int(dv) >= 100) else None
                for peer_sid, is_mast in coloc_peers:
                    peer_offs = sid_wid_offs.get(peer_sid, {}).get(wid)
                    if peer_offs:
                        if is_mast:
                            if off in peer_offs:
                                bonus += 28.0
                                corrob_cnt += 1
                                continue
                        else:
                            if any(abs(off - po) >= 5 for po in peer_offs):
                                bonus += 24.0
                                corrob_cnt += 1
                                continue
                    if not is_mast and sk is not None:
                        peer_twins = sid_site_wids.get(peer_sid, {}).get(sk) or []
                        if any(pwid != wid and abs(pdv - int(dv)) <= 5 for pwid, pdv in peer_twins):
                            bonus += 14.0
                            corrob_cnt += 1
                if bonus > 0.0:
                    cc = dict(c)
                    new_sc = round(float(c["score"]) + min(48.0, bonus), 1)
                    cc["score"] = new_sc
                    cc["corroborated_signals"] = corrob_cnt
                    if cc["matched"] == cc["total"] and new_sc >= 145.0:
                        cc["confidence"] = "high"
                    elif cc["matched"] == cc["total"] and new_sc >= 75.0 and cc["confidence"] == "low":
                        cc["confidence"] = "med"
                    boosted.append(cc)
                else:
                    boosted.append(c)
            rec["wiu_candidates"] = self._keep_highest_confidence(boosted)

    def _seed_observed_train_from_local_signals(self, ot: dict, ts: float):
        """Ensures standalone observed signals are freshly scored and anchors `ot` to its local spot WIU if known."""
        if self.standalone_observed_signals:
            self._match_standalone_observed_signals()
        self._try_anchor_observed_train_from_signals(ot, ts)

    def _try_anchor_observed_train_from_signals(self, ot: dict, ts: float):
        """
        If observed train `ot` starts on an unmapped track and has not yet anchored a local WIU,
        checks any observed signals (on `ot` OR standalone) associated with `start_track_id`.
        When a local signal identifies the user's bungalow WIU (confidence high/med or corroborated),
        anchors `ot` at that WIU (`step 0`) so downstream tracking immediately follows from the user's spot!
        """
        if ot.get("local_anchor_wiu_id") is not None or ot.get("discovered_wius"):
            return
        start_tid = str(ot.get("start_track_id") or "").strip()
        if not start_tid:
            return
        start_el = self.elements.get(start_tid)
        if start_el is not None and getattr(start_el, "wiu_id", None) is not None:
            return  # Start track is already explicitly mapped to a static WIU

        corr = ot.get("corridor") or {}
        corr_rrs = corr.get("corridor_rrs") or []
        corr_subs = corr.get("corridor_subs") or []
        disc_rr_subs = ot.get("discarded_rr_subs") or []

        # Collect candidate local signals tied to start_track_id (both train-attached and standalone)
        local_recs: List[dict] = []
        for pool in (ot.get("observed_signals") or {}, self.standalone_observed_signals or {}):
            for sid, srec in pool.items():
                if start_tid in self._signal_local_tracks(sid):
                    local_recs.append(srec)

        # Vote across local signals for the strongest corroborated bungalow WIU
        wiu_votes: Dict[int, Tuple[float, int, dict]] = {}  # wid -> (best_score, vote_cnt, best_cand)
        for srec in local_recs:
            cands = srec.get("wiu_candidates") or []
            if not cands:
                continue
            top_c = cands[0]
            wid = int(top_c["wiu_id"])
            conf = str(top_c.get("confidence") or "low")
            sc = float(top_c.get("score") or 0.0)
            corrob = int(top_c.get("corroborated_signals") or 0)
            if conf not in ("high", "med") and corrob < 1 and sc < 85.0:
                continue
            pkt_info = extract_wiu_rr_and_subdiv(wid, self.rrdata)
            if disc_rr_subs and any(self._packet_matches_discarded_rr_sub(d, pkt_info, "WIU") for d in disc_rr_subs):
                continue
            if corr_rrs or corr_subs:
                ok_m, _, _ = match_packet_to_rr_subdiv(corr_rrs, corr_subs, pkt_info, kind="WIU", rrdata=self.rrdata)
                if not ok_m:
                    continue
            prev = wiu_votes.get(wid)
            if prev is None:
                wiu_votes[wid] = (sc, 1, top_c)
            else:
                wiu_votes[wid] = (max(prev[0], sc), prev[1] + 1, top_c if sc > prev[0] else prev[2])

        best_wid: Optional[int] = None
        vote_cnt = 0
        best_c: dict = {}
        anchor_source = "signal_anchor"
        if wiu_votes:
            best_wid, (best_sc, vote_cnt, best_c) = max(
                wiu_votes.items(),
                key=lambda kv: (kv[1][1], kv[1][0]),
            )
            # Remember this confirmed local bungalow for future trains at start_tid (RSSI-independent!)
            self._learned_track_wius[start_tid] = best_wid
        else:
            # Fallback: reuse previously learned local bungalow WIU for this exact start track (works with Banc / no RSSI)
            learned_wid = (getattr(self, "_learned_track_wius", None) or {}).get(start_tid)
            if learned_wid is not None and learned_wid in (self.wiu_change_history or {}):
                pkt_info_l = extract_wiu_rr_and_subdiv(learned_wid, self.rrdata)
                disc_ok = not (disc_rr_subs and any(self._packet_matches_discarded_rr_sub(d, pkt_info_l, "WIU") for d in disc_rr_subs))
                rr_ok = True
                if corr_rrs or corr_subs:
                    rr_ok = match_packet_to_rr_subdiv(corr_rrs, corr_subs, pkt_info_l, kind="WIU", rrdata=self.rrdata)[0]
                if disc_ok and rr_ok:
                    best_wid = int(learned_wid)
                    anchor_source = "learned_track_anchor"

        if best_wid is None:
            return
        pkt_info = extract_wiu_rr_and_subdiv(best_wid, self.rrdata)
        dev_id = pkt_info.get("device_id")
        rk = (pkt_info.get("rr_id"), pkt_info.get("subdiv_id"))
        ot["local_anchor_wiu_id"] = best_wid
        ot["last_wiu_id"] = best_wid
        ot["last_wiu_ts"] = ts
        if dev_id is not None:
            seq_l = ot.setdefault("observed_dev_seq", {}).setdefault(rk, [])
            if not seq_l:
                seq_l.append(int(dev_id))

        # Seed step 0 discovered WIU anchored to start_track_id so next downstream WIU advances to step 1
        dq = self.wiu_change_history.get(best_wid)
        inferred_hint = ""
        if dq and len(dq) >= 2:
            anal = self._get_cached_wiu_analysis(best_wid, dq, 10, self._get_signal_table_for_wiu(best_wid))
            hp = []
            if anal["suggested_signals"]:
                hp.append("Sig@" + ",".join(str(s["offset"]) for s in anal["suggested_signals"][:2]))
            if anal["suggested_switches"]:
                hp.append("Sw@" + ",".join(str(w["offset"]) for w in anal["suggested_switches"][:2]))
            if anal["suggested_occs"]:
                hp.append("Occ@" + ",".join(str(o["offset"]) for o in anal["suggested_occs"][:2]))
            inferred_hint = " ".join(hp)
        if not inferred_hint and best_c.get("sig_bit_offset") is not None:
            inferred_hint = f"Sig@{best_c['sig_bit_offset']}"

        ot["discovered_wius"][best_wid] = {
            "wiu_id": best_wid,
            "first_ts": round(ts, 3),
            "last_ts": round(ts, 3),
            "change_count": 1,
            "rr_name": pkt_info.get("rr_name") or pkt_info.get("rr_code") or "",
            "rr_code": pkt_info.get("rr_code") or "",
            "rr_id": pkt_info.get("rr_id"),
            "subdiv_id": pkt_info.get("subdiv_id"),
            "subdiv_code": pkt_info.get("subdiv_code") or "",
            "device_id": dev_id,
            "match_level": anchor_source,
            "mapped_elem": "",
            "candidate_elem": start_tid,
            "inferred_hint": inferred_hint,
            "attribution": "high" if (vote_cnt >= 2 or best_c.get("confidence") == "high" or anchor_source == "learned_track_anchor") else "med",
            "order_idx": 0,
            "anchored_from_signal": (anchor_source == "signal_anchor"),
        }
        ot["unmapped_cursor"] = max(1, int(ot.get("unmapped_cursor") or 0))
        self._infer_observed_train_line_candidates(ot)

    def _match_standalone_observed_signals(self):
        """Re-scores all standalone observed signals using RR/SubDiv inherited from their protecting/rear tracks, with joint co-located bungalow corroboration."""
        if not self.standalone_observed_signals:
            return
        hist = self.wiu_change_history or {}
        mkey = (
            self._wiu_research_seq,
            getattr(self, "_layout_bindings_ver", 0),
            len(hist),
            sum(len(dq) for dq in hist.values()),
            tuple((sid, len(r.get("observations") or ()), r.get("last_ts")) for sid, r in self.standalone_observed_signals.items()),
        )
        if getattr(self, "_standalone_sig_match_key", None) == mkey:
            return
        raw_by_sid: Dict[str, List[dict]] = {}
        for sid, rec in list(self.standalone_observed_signals.items()):
            rrs, subs, sources = self._resolve_signal_rr_and_subdiv(sid)
            rec["railroads"] = [f"{r[0]}:{r[2]}" for r in rrs]
            rec["subdivisions"] = [f"{s[0]}:{s[2]}" for s in subs]
            rec["rr_tuples"] = list(rrs)
            rec["sub_tuples"] = list(subs)
            rec["rr_sources"] = list(sources)
            scored_map = self._score_observed_signals_against_wius(
                obs_sigs={sid: rec},
                corr_rrs=rrs,
                corr_subs=subs,
                disc_rr_subs=[],
                disc_wius={},
                return_raw_candidates=True,
            )
            raw_by_sid[sid] = (scored_map or {}).get(sid, [])
        self._apply_colocated_signal_bungalow_bonus(self.standalone_observed_signals, raw_by_sid)
        self._standalone_sig_match_key = mkey

    def _export_standalone_observed_signals(self) -> List[dict]:
        """Exports standalone observed signals (not tied to any train) with resolved RR/SubDiv and WIU candidates."""
        if not self.standalone_observed_signals:
            return []
        self._match_standalone_observed_signals()
        out: List[dict] = []
        for rec in sorted(
            self.standalone_observed_signals.values(),
            key=lambda r: float(r.get("first_ts") or 0.0),
        ):
            out.append({
                "signal_id": rec.get("signal_id") or "",
                "standalone": True,
                "position": rec.get("position") or "top",
                "num_heads": int(rec.get("num_heads") or 1),
                "current_aspect": rec.get("current_aspect") or "",
                "current_heads": dict(rec.get("current_heads") or {}),
                "current_short": rec.get("current_short") or "",
                "railroads": list(rec.get("railroads") or []),
                "subdivisions": list(rec.get("subdivisions") or []),
                "rr_sources": list(rec.get("rr_sources") or []),
                "first_ts": rec.get("first_ts"),
                "last_ts": rec.get("last_ts"),
                "observations": list(rec.get("observations") or []),
                "wiu_candidates": list(rec.get("wiu_candidates") or []),
            })
        return out

    def _match_observed_signals_to_wius(self, ot: dict):
        """
        Approximates each user-observed (1-, 2-, or 3-head) signal on observed train `ot`
        to candidate (wiu_id, sig_bit_offset) pairs by aligning the chronological observed
        aspect sequence against railroad-specific 5-bit signal tables in WIU change histories.
        """
        obs_sigs = ot.get("observed_signals") or {}
        if not obs_sigs:
            return
        hist = self.wiu_change_history or {}
        skey = (
            self._wiu_research_seq,
            getattr(self, "_layout_bindings_ver", 0),
            len(hist),
            sum(len(dq) for dq in hist.values()),
            len(ot.get("discovered_wius") or {}),
            len(ot.get("discarded_rr_subs") or ()),
            tuple((sid, len(r.get("observations") or ()), r.get("last_ts")) for sid, r in obs_sigs.items()),
        )
        if ot.get("_sig_match_key") == skey:
            return
        corr = ot.get("corridor") or {}
        self._score_observed_signals_against_wius(
            obs_sigs=obs_sigs,
            corr_rrs=corr.get("corridor_rrs") or [],
            corr_subs=corr.get("corridor_subs") or [],
            disc_rr_subs=ot.get("discarded_rr_subs") or [],
            disc_wius=ot.get("discovered_wius") or {},
        )
        ot["_sig_match_key"] = skey

    def _score_observed_signals_against_wius(
        self,
        obs_sigs: Dict[str, dict],
        corr_rrs: List[Tuple[str, int, str]],
        corr_subs: List[Tuple[str, int, str]],
        disc_rr_subs: Optional[List[dict]] = None,
        disc_wius: Optional[Dict[int, dict]] = None,
        return_raw_candidates: bool = False,
    ) -> Optional[Dict[str, List[dict]]]:
        """
        Shared scorer that ranks candidate (wiu_id, sig_bit_offset) pairs for a dict of
        observed signals scoped to `(corr_rrs, corr_subs)` (or all WIUs when unfiltered).
        """
        if not obs_sigs:
            return {} if return_raw_candidates else None
        disc_rr_subs = disc_rr_subs or []
        disc_wius = disc_wius or {}

        # Gather candidate WIUs scoped to this train's RR/SubDiv corridor (or all WIUs if unfiltered)
        cand_wids: List[int] = []
        wiu_pkt_infos: Dict[int, dict] = {}
        mapped_sig_wids: Dict[str, Optional[int]] = {}
        for sid in obs_sigs:
            el = self.elements.get(sid)
            w_m = getattr(el, "wiu_id", None) if el is not None else None
            mapped_sig_wids[sid] = int(w_m) if w_m is not None else None
        extra_wids = {w for w in mapped_sig_wids.values() if w is not None}
        extra_wids |= self._signal_layout_context_wids(list(obs_sigs.keys()))

        for wid, dq in (self.wiu_change_history or {}).items():
            if not dq:
                continue
            pkt_info = extract_wiu_rr_and_subdiv(wid, self.rrdata)
            if disc_rr_subs and any(
                self._packet_matches_discarded_rr_sub(d, pkt_info, "WIU")
                for d in disc_rr_subs
            ):
                continue
            in_disc = wid in disc_wius
            in_mapped = wid in extra_wids
            if not in_disc and not in_mapped and (corr_rrs or corr_subs):
                ok_m, _, _ = match_packet_to_rr_subdiv(corr_rrs, corr_subs, pkt_info, kind="WIU", rrdata=self.rrdata)
                if not ok_m:
                    continue
            cand_wids.append(wid)
            wiu_pkt_infos[wid] = pkt_info

        if not cand_wids:
            for rec in obs_sigs.values():
                rec["wiu_candidates"] = []
            return {sid: [] for sid in obs_sigs} if return_raw_candidates else None

        # Precompute normalized bit strings, signal tables, and DP suggested signals per candidate WIU (cached per WIU)
        wiu_cache: Dict[int, dict] = {}
        for wid in cand_wids:
            dq = self.wiu_change_history.get(wid)
            if not dq:
                continue
            base_wdata = self._get_cached_wiu_sig_scoring(wid, dq)
            if not base_wdata:
                continue
            wiu_cache[wid] = {
                "base_id": id(base_wdata),
                "intervals": base_wdata["intervals"],
                "dp_sig_map": base_wdata["dp_sig_map"],
                "dp_occ_offsets": base_wdata["dp_occ_offsets"],
                "norm_bins": base_wdata["norm_bins"],
                "offsets_data": base_wdata["offsets_data"],
                "pkt_info": wiu_pkt_infos[wid],
            }

        # Score each observed signal against every cached (wiu_id, sig_bit_offset)
        raw_by_sid: Dict[str, List[dict]] = {}
        for sid, rec in obs_sigs.items():
            obs_list = rec.get("observations") or []
            if not obs_list:
                rec["wiu_candidates"] = []
                raw_by_sid[sid] = []
                continue
            n_obs = len(obs_list)
            distinct_obs = len({(o.get("position") or "top", o.get("num_heads"), o.get("short")) for o in obs_list})
            has_multi_permissive = any(
                (
                    o.get("single_head")
                    and normalize_signal_head_position(o.get("position")) in ("middle", "bottom")
                    and normalize_signal_head_token(o.get("aspect")) not in ("", "rd", "bk")
                )
                or (
                    int(o.get("num_heads") or 1) >= 2
                    and (
                        normalize_signal_head_token((o.get("heads") or {}).get("mid")) not in ("", "rd", "bk")
                        or normalize_signal_head_token((o.get("heads") or {}).get("bot")) not in ("", "rd", "bk")
                    )
                )
                for o in obs_list
            )
            mapped_wid = mapped_sig_wids.get(sid)
            obs_key = tuple(
                (
                    o.get("ts"), o.get("short"), o.get("aspect"),
                    o.get("position") or rec.get("position") or "top",
                    bool(o.get("single_head")), int(o.get("num_heads") or 1),
                    tuple(sorted((o.get("heads") or {}).items())) if o.get("heads") else (),
                )
                for o in obs_list
            )
            pair_cache = getattr(self, "_sig_wiu_pair_cache", None)
            scored_cands: List[dict] = []

            for wid, wdata in wiu_cache.items():
                intervals = wdata["intervals"]
                n_tr = len(intervals)
                dp_sig_map = wdata["dp_sig_map"]
                pkt_info = wdata["pkt_info"]
                dw = disc_wius.get(wid)
                line_lik = (dw.get("line_likelihood") if isinstance(dw, dict) else None) or ""
                if line_lik == "on_line":
                    corridor_bonus = 16.0
                elif dw is not None:
                    corridor_bonus = 10.0
                else:
                    corridor_bonus = 0.0
                if mapped_wid is not None and wid == mapped_wid:
                    corridor_bonus += 6.0

                # RSSI is intentionally NOT weighted here: the user may be far from the SDR or
                # consuming packets via Banc Cloud where RSSI is remote, mixed, or unavailable.
                pair_ck = (obs_key, wdata["base_id"], corridor_bonus)
                if pair_cache is not None:
                    cached_pair = pair_cache.get((sid, wid))
                    if cached_pair is not None and cached_pair[0] == pair_ck:
                        scored_cands.extend(cached_pair[1])
                        continue

                # Detect if user observed a permissive -> Stop/Red drop (train passing signal!)
                obs_had_drop_to_red = False
                if n_obs >= 2:
                    for oi in range(1, n_obs):
                        prev_o = normalize_signal_head_token(obs_list[oi - 1].get("aspect") or (obs_list[oi - 1].get("heads") or {}).get("top"))
                        curr_o = normalize_signal_head_token(obs_list[oi].get("aspect") or (obs_list[oi].get("heads") or {}).get("top"))
                        if prev_o in ("gr", "fgr", "yl", "fyl") and curr_o in ("rd", "frd"):
                            obs_had_drop_to_red = True
                            break
                dp_occ_offs = wdata.get("dp_occ_offsets") or ()
                norm_bins_w = wdata.get("norm_bins") or ()

                wid_cands: List[dict] = []
                for off, vals, aspects in wdata["offsets_data"]:
                    # Compatibility matrix [o_idx][t_idx]
                    compat = []
                    for o in obs_list:
                        if o.get("single_head") and o.get("aspect"):
                            pos_o = str(o.get("position") or rec.get("position") or "top")
                            asp_o = str(o.get("aspect") or "")
                            compat.append([
                                _score_observed_single_head_cached(asp_o, pos_o, aspects[t_i])
                                for t_i in range(n_tr)
                            ])
                        else:
                            compat.append([
                                score_observed_heads_against_table_aspect(
                                    o.get("heads") or {}, int(o.get("num_heads") or 1), aspects[t_i]
                                )
                                for t_i in range(n_tr)
                            ])

                    # Quick reject if zero observations match any transition
                    if not any(q > 0.0 for row in compat for q in row):
                        continue

                    # DP over chronological subsequence alignment:
                    # state[t_idx] = best (matched_cnt, step_score, min_dt, matched_vals_tuple, last_obs_short)
                    # We iterate o_idx = 0..n_obs-1 and optionally match o_idx to transition t_i.
                    # If o_idx differs from the previously matched observation's aspect, require t_i > prev_t
                    # so aspect changes MUST match actual forward WIU transitions!
                    # Represent dp[o_idx][t_i] = best alignment ending with o_idx matched at t_i.
                    best_overall: Optional[Tuple[int, float, float, Tuple[int, ...], int]] = None
                    # dp_prev maps t_i -> (matched_cnt, score_sum, min_dt, vals_tup, obs_short_str)
                    dp_by_obs: List[Dict[int, Tuple[int, float, float, Tuple[int, ...], str]]] = []

                    for o_idx, obs in enumerate(obs_list):
                        o_ts = float(obs.get("ts") or 0.0)
                        o_short = str(obs.get("short") or "")
                        cur_map: Dict[int, Tuple[int, float, float, Tuple[int, ...], str]] = {}
                        for t_i in range(n_tr):
                            q = compat[o_idx][t_i]
                            if q <= 0.0:
                                continue
                            f_ts, l_ts = intervals[t_i]
                            if f_ts <= o_ts <= l_ts:
                                dt_iv = 0.0
                            else:
                                dt_iv = min(abs(o_ts - f_ts), abs(o_ts - l_ts))
                            if dt_iv <= 5.0:
                                t_bonus = 24.0
                            elif dt_iv <= 20.0:
                                t_bonus = 18.0
                            elif dt_iv <= 60.0:
                                t_bonus = 10.0
                            elif dt_iv <= 180.0:
                                t_bonus = 4.0
                            else:
                                t_bonus = 0.0

                            # Extra transition-edge sync bonus when aspect changed into t_i near o_ts
                            edge_bonus = 0.0
                            eff_dt = dt_iv
                            if t_i > 0 and vals[t_i] != vals[t_i - 1]:
                                dt_edge = abs(o_ts - f_ts)
                                if o_idx > 0:
                                    eff_dt = min(eff_dt, dt_edge)
                                    if dt_edge <= 15.0:
                                        edge_bonus = 35.0
                                    elif dt_edge <= 45.0:
                                        edge_bonus = 22.0
                                    elif dt_edge <= 120.0:
                                        edge_bonus = 10.0
                                elif dt_edge <= 30.0:
                                    edge_bonus = 8.0

                            step_pts = 50.0 * q + t_bonus + edge_bonus
                            # Option 1: start a subsequence at (o_idx, t_i)
                            best_here = (1, step_pts, eff_dt, (vals[t_i],), o_short)

                            # Option 2: extend from any earlier matched observation p_o < o_idx
                            for p_o in range(o_idx):
                                prev_map = dp_by_obs[p_o]
                                for p_t, (p_cnt, p_sc, p_dt, p_vt, p_sh) in prev_map.items():
                                    if p_sh != o_short:
                                        if t_i <= p_t:
                                            continue
                                    else:
                                        if t_i < p_t:
                                            continue
                                    cand_cnt = p_cnt + 1
                                    cand_sc = p_sc + step_pts
                                    cand_dt = min(p_dt, eff_dt)
                                    if (cand_cnt, cand_sc) > (best_here[0], best_here[1]):
                                        best_here = (cand_cnt, cand_sc, cand_dt, p_vt + (vals[t_i],), o_short)

                            cur_map[t_i] = best_here
                            ov = (best_here[0], best_here[1], best_here[2], best_here[3], t_i)
                            if best_overall is None or (ov[0], ov[1]) > (best_overall[0], best_overall[1]):
                                best_overall = ov

                        dp_by_obs.append(cur_map)

                    if best_overall is None:
                        continue

                    matched_cnt, align_pts, best_dt, matched_vals, end_t_i = best_overall
                    total_score = align_pts

                    # Full-sequence match bonus
                    if matched_cnt == n_obs:
                        if n_obs == 1:
                            total_score += 25.0
                        else:
                            total_score += 55.0 + 15.0 * (n_obs - 2)

                    # Current/latest state match bonus
                    latest_q = compat[-1][-1]
                    if latest_q > 0.0:
                        total_score += 18.0 * latest_q

                    # Dynamic change reward / static penalty when user observed an aspect change
                    changed_flag = len(set(vals)) >= 2
                    if changed_flag:
                        total_score += 14.0
                    elif distinct_obs >= 2:
                        total_score -= 30.0

                    # Physical train-passage corroboration (RSSI-independent): when user observed a
                    # permissive -> Stop/Red drop, reward WIUs that ALSO flip a 1-bit occupancy bit 0->1
                    # outside [off, off+5) at or right next to the matched transition!
                    if obs_had_drop_to_red and changed_flag and norm_bins_w and 0 < end_t_i < len(norm_bins_w):
                        occ_hit = False
                        end_ts_iv = intervals[end_t_i][0]
                        for ti_c in range(max(1, end_t_i - 1), min(len(norm_bins_w), end_t_i + 2)):
                            if abs(intervals[ti_c][0] - end_ts_iv) > 15.0:
                                continue
                            b_prev = norm_bins_w[ti_c - 1]
                            b_curr = norm_bins_w[ti_c]
                            if dp_occ_offs:
                                for ob in dp_occ_offs:
                                    if (ob < off or ob >= off + 5) and ob < len(b_curr) and b_prev[ob] == "0" and b_curr[ob] == "1":
                                        occ_hit = True
                                        break
                            if not occ_hit:
                                for ob in range(len(b_curr)):
                                    if (ob < off or ob >= off + 5) and b_prev[ob] == "0" and b_curr[ob] == "1":
                                        occ_hit = True
                                        break
                            if occ_hit:
                                break
                        if occ_hit:
                            total_score += 14.0

                    # DP whole-word signal-field prior
                    dp_entry = dp_sig_map.get(off)
                    if dp_entry is not None:
                        total_score += 18.0
                        if dp_entry.get("changed"):
                            total_score += 8.0

                    # Multi-head permissive specificity bonus
                    if has_multi_permissive and any(max(row) >= 0.95 for row in compat):
                        total_score += 18.0

                    total_score += corridor_bonus

                    if (
                        (n_obs >= 2 and matched_cnt == n_obs and distinct_obs >= 2 and best_dt <= 60.0 and total_score >= 140.0)
                        or (matched_cnt == n_obs and total_score >= 165.0)
                    ):
                        conf = "high"
                    elif matched_cnt == n_obs and total_score >= 75.0:
                        conf = "med"
                    else:
                        conf = "low"

                    wid_cands.append({
                        "wiu_id": wid,
                        "sig_bit_offset": off,
                        "score": round(total_score, 1),
                        "confidence": conf,
                        "matched": matched_cnt,
                        "total": n_obs,
                        "min_dt": round(best_dt, 1),
                        "current_val": vals[-1],
                        "current_aspect": aspects[-1],
                        "matched_vals": list(matched_vals),
                        "changed": changed_flag,
                        "dp_signal": dp_entry is not None,
                        "rr_name": pkt_info.get("rr_name") or pkt_info.get("rr_code") or "",
                        "subdiv_id": pkt_info.get("subdiv_id"),
                    })

                if pair_cache is not None:
                    if len(pair_cache) > 4096:
                        pair_cache.clear()
                    pair_cache[(sid, wid)] = (pair_ck, wid_cands)
                scored_cands.extend(wid_cands)

            raw_by_sid[sid] = scored_cands

        if return_raw_candidates:
            return raw_by_sid
        self._apply_colocated_signal_bungalow_bonus(obs_sigs, raw_by_sid)
        return None

    @staticmethod
    def _packet_matches_discarded_rr_sub(disc: dict, pkt_info: Dict[str, Any], kind: str) -> bool:
        d_rr = str(disc.get("rr_name") or "").strip().upper()
        d_rr_id = disc.get("rr_id")
        d_sub = disc.get("subdiv_id")
        if kind == "WIU":
            p_rr = str(pkt_info.get("rr_name") or "").strip().upper()
            p_rr_id = pkt_info.get("rr_id")
            p_sub = pkt_info.get("subdiv_id")
            rr_hit = (
                (d_rr_id is not None and p_rr_id is not None and int(d_rr_id) == int(p_rr_id))
                or (d_rr and p_rr and _rr_names_equivalent(d_rr, p_rr))
                or (not d_rr and d_rr_id is None)
            )
            if not rr_hit:
                return False
            if d_sub is not None:
                return p_sub is not None and int(p_sub) == int(d_sub)
            return True
        # CTC packet
        p_rrs = [str(x).upper() for x in (pkt_info.get("rr_names") or []) if x]
        p_rr_ids = [int(x) for x in (pkt_info.get("rr_ids") or []) if x is not None]
        p_subs = [int(x) for x in (pkt_info.get("subdiv_ids") or []) if x is not None]
        rr_hit = (
            (d_rr_id is not None and int(d_rr_id) in p_rr_ids)
            or (d_rr and any(_rr_names_equivalent(d_rr, pr) for pr in p_rrs))
            or (not d_rr and d_rr_id is None)
        )
        if not rr_hit:
            return False
        if d_sub is not None:
            if p_subs:
                return int(d_sub) in p_subs
            return False
        return True

    def discard_observed_train_corridor(
        self,
        obs_id: str,
        rr_name: str = "",
        rr_id: Optional[int] = None,
        subdiv_id: Optional[int] = None,
        branch_elem_id: Optional[str] = None,
    ) -> dict:
        """
        Discards an incorrect corridor for observed train `obs_id`:
          - Either an incorrect inferred `(rr_name/rr_id, subdiv_id)` corridor (purging its WIUs/CTCs
            and blocking future hits from that RR/Subdiv on this train), AND/OR
          - An incorrect diverging layout track branch (`branch_elem_id`), recomputing the downstream corridor.
        """
        oid = str(obs_id or "").strip()
        ot = self.observed_trains.get(oid)
        if not ot:
            return {"ok": False, "error": f"Observed train '{oid}' not found"}

        purged_wius = 0
        purged_ctcs = 0
        disc_rr_u = str(rr_name or "").strip().upper()
        disc_rr_i = int(rr_id) if (rr_id is not None and str(rr_id).strip().lstrip("-").isdigit()) else None
        disc_sub_i = int(subdiv_id) if (subdiv_id is not None and str(subdiv_id).strip().lstrip("-").isdigit()) else None

        if disc_rr_u or disc_rr_i is not None or disc_sub_i is not None:
            disc_rec = {"rr_name": disc_rr_u, "rr_id": disc_rr_i, "subdiv_id": disc_sub_i}
            dlist = ot.setdefault("discarded_rr_subs", [])
            if disc_rec not in dlist:
                dlist.append(disc_rec)
            # Retroactively purge discovered WIUs & CTCs belonging to this discarded corridor
            for wid in list((ot.get("discovered_wius") or {}).keys()):
                winfo = extract_wiu_rr_and_subdiv(wid, self.rrdata)
                if self._packet_matches_discarded_rr_sub(disc_rec, winfo, "WIU"):
                    ot["discovered_wius"].pop(wid, None)
                    purged_wius += 1
                    if ot.get("last_wiu_id") == wid:
                        ot["last_wiu_id"] = None
            for cid in list((ot.get("discovered_ctcs") or {}).keys()):
                dc = ot["discovered_ctcs"][cid]
                cinfo = {
                    "rr_names": [dc.get("rr_name")] if dc.get("rr_name") else [],
                    "rr_ids": [],
                    "subdiv_ids": [dc.get("subdiv_id")] if dc.get("subdiv_id") is not None else [],
                }
                if self._packet_matches_discarded_rr_sub(disc_rec, cinfo, "CTC"):
                    ot["discovered_ctcs"].pop(cid, None)
                    purged_ctcs += 1
            for rk in list((ot.get("observed_dev_seq") or {}).keys()):
                if (disc_rr_i is None or rk[0] == disc_rr_i) and (disc_sub_i is None or rk[1] == disc_sub_i):
                    ot["observed_dev_seq"].pop(rk, None)

        b_eid = str(branch_elem_id or "").strip()
        if b_eid:
            d_br = ot.setdefault("discarded_branches", set())
            d_br.add(b_eid)
            anchor = ot.get("corridor_anchor_track_id") or ot["start_track_id"]
            prev_corr = ot.get("corridor") or {}
            new_corr = self._compute_downstream_corridor(anchor, ot["direction"], excluded_elems=d_br)
            if not new_corr["corridor_rrs"] and prev_corr.get("corridor_rrs"):
                new_corr["corridor_rrs"] = list(prev_corr["corridor_rrs"])
            if not new_corr["corridor_subs"] and prev_corr.get("corridor_subs"):
                new_corr["corridor_subs"] = list(prev_corr["corridor_subs"])
            ot["corridor"] = new_corr
            valid_elems = set(new_corr["elem_step_idx"].keys())
            for wid, dw in list((ot.get("discovered_wius") or {}).items()):
                me = dw.get("mapped_elem")
                if me and me in self.elements and isinstance(self.elements[me], (TrackSegment, Turnout)) and me not in valid_elems:
                    ot["discovered_wius"].pop(wid, None)
                    purged_wius += 1

        self._infer_observed_train_line_candidates(ot)
        self._sync_observed_train_board_row(ot)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {
            "ok": True,
            "obs_id": oid,
            "purged_wius": purged_wius,
            "purged_ctcs": purged_ctcs,
            "corridor_len": len((ot.get("corridor") or {}).get("steps") or []),
        }

    def update_observed_train_location(
        self,
        obs_id: str,
        track_id: str,
        direction: Optional[str] = None,
        name: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict:
        """
        Manually updates an existing observed train's current track location (and optionally
        direction or display name), advancing its progress cursor or recomputing its downstream
        corridor while preserving discovered WIUs/CTCs and discarded corridors.
        """
        oid = str(obs_id or "").strip()
        ot = self.observed_trains.get(oid)
        if not ot:
            return {"ok": False, "error": f"Observed train '{oid}' not found"}
        tid = str(track_id or "").strip()
        if not tid or tid not in self.elements:
            return {"ok": False, "error": f"Track element '{tid}' not found in layout"}
        el = self.elements[tid]
        if not isinstance(el, (TrackSegment, Turnout)):
            return {"ok": False, "error": f"Element '{tid}' is not a track or turnout"}

        ts = float(now_ts if now_ts is not None else time.time())
        if name is not None and str(name).strip():
            ot["name"] = str(name).strip()

        new_dir = str(direction or ot["direction"]).strip().upper()
        if new_dir not in OPPOSITE_DIR:
            new_dir = ot["direction"]

        prev_corr = ot.get("corridor") or {}
        if new_dir == ot["direction"] and tid in (prev_corr.get("elem_step_idx") or {}):
            old_progress = int(ot.get("progress_idx") or 0)
            ot["progress_idx"] = int(prev_corr["elem_step_idx"][tid])
            ot["current_element_id"] = tid
            ot["unmapped_cursor"] = 0
            # User moved the train beyond turnout(s): the leg taken reveals their alignment (switch-bit ground truth)
            self._record_turnout_passage(ot, old_progress, int(ot["progress_idx"]), ts)
        else:
            new_corr = self._compute_downstream_corridor(
                tid, new_dir, excluded_elems=ot.get("discarded_branches")
            )
            if not new_corr["corridor_rrs"] and prev_corr.get("corridor_rrs"):
                new_corr["corridor_rrs"] = list(prev_corr["corridor_rrs"])
            if not new_corr["corridor_subs"] and prev_corr.get("corridor_subs"):
                new_corr["corridor_subs"] = list(prev_corr["corridor_subs"])
            ot["corridor"] = new_corr
            ot["corridor_anchor_track_id"] = tid
            ot["direction"] = new_dir
            ot["current_element_id"] = tid
            ot["progress_idx"] = 0
            ot["unmapped_cursor"] = 0

        ot["last_event_ts"] = ts
        self._infer_observed_train_line_candidates(ot)
        self._sync_observed_train_board_row(ot, now_ts=ts)
        self._wiu_research_seq = int(getattr(self, "_wiu_research_seq", 0)) + 1
        self._last_transmitted_signature = self._compute_logical_signature()
        self.broadcast_state(self.get_render_state())
        return {
            "ok": True,
            "obs_id": oid,
            "name": ot["name"],
            "track_id": tid,
            "direction": ot["direction"],
            "progress_idx": ot["progress_idx"],
            "corridor_len": len((ot.get("corridor") or {}).get("steps") or []),
        }

    def _score_observed_train_attribution(
        self,
        ot: dict,
        kind: str,
        pkt_id: Any,
        ts: float,
        pkt_info: Dict[str, Any],
        rssi: Optional[float] = None,
    ) -> Optional[dict]:
        """
        Evaluates whether a WIU or CTC change matches observed train `ot`'s active/downstream
        corridor (RR + Subdivision gate) and computes a disambiguation score so multiple trains —
        including two traveling opposite directions on the same line — attribute changes cleanly.
        """
        corridor = ot.get("corridor") or {}
        steps = corridor.get("steps") or []
        if not steps:
            return None
        # Respect any user-discarded (RR, Subdiv) corridors for this train
        for disc in (ot.get("discarded_rr_subs") or []):
            if self._packet_matches_discarded_rr_sub(disc, pkt_info, kind):
                return None
        prog_idx = int(ot.get("progress_idx") or 0)
        active_steps = steps[prog_idx:] if prog_idx < len(steps) else steps[-1:]

        # Gather RR & Subdivision specs from current + downstream steps (falling back to corridor union)
        rem_rrs: List[Tuple[str, int, str]] = []
        rem_subs: List[Tuple[str, int, str]] = []
        seen_r, seen_s = set(), set()
        for st in active_steps:
            for item in st.get("railroads") or []:
                if (item[0], item[1]) not in seen_r:
                    seen_r.add((item[0], item[1]))
                    rem_rrs.append(item)
            for item in st.get("subdivisions") or []:
                if (item[0], item[1]) not in seen_s:
                    seen_s.add((item[0], item[1]))
                    rem_subs.append(item)
        if not rem_rrs:
            rem_rrs = list(corridor.get("corridor_rrs") or [])
        if not rem_subs:
            rem_subs = list(corridor.get("corridor_subs") or [])

        # Check if packet is directly mapped to a layout element in this corridor
        mapped_hit = None
        if kind == "WIU":
            m_list = (corridor.get("mapped_wius") or {}).get(int(pkt_id))
            if m_list:
                # Prefer same-direction signal or downstream step >= prog_idx
                best_m = None
                for m in m_list:
                    if m["dir_rel"] == "opp":
                        # Signal facing opposite direction: only relevant to opposite-direction train!
                        if best_m is None:
                            best_m = m
                        continue
                    if best_m is None or best_m["dir_rel"] == "opp":
                        best_m = m
                    elif (m["step_idx"] >= prog_idx) and (best_m["step_idx"] < prog_idx or m["step_idx"] < best_m["step_idx"]):
                        best_m = m
                mapped_hit = best_m
        else:
            cid_s = str(pkt_id or "")
            for m in (corridor.get("mapped_ctcs") or []):
                if ctc_id_matches(m.get("ctc_id", ""), cid_s):
                    if mapped_hit is None or (m["dir_rel"] != "opp" and mapped_hit["dir_rel"] == "opp"):
                        mapped_hit = m
                    elif m["dir_rel"] != "opp" and m["step_idx"] >= prog_idx and (mapped_hit["step_idx"] < prog_idx or m["step_idx"] < mapped_hit["step_idx"]):
                        mapped_hit = m

        # If this packet belongs ONLY to a signal facing the OPPOSITE direction, reject for this train!
        if mapped_hit is not None and mapped_hit.get("elem_type") == "signal" and mapped_hit.get("dir_rel") == "opp":
            return None

        # Railroad & Subdivision filter gate (bypassed only when packet is directly mapped to a downstream element on this corridor)
        matched_rr_sub, match_level, match_detail = match_packet_to_rr_subdiv(
            rem_rrs, rem_subs, pkt_info, kind=kind, rrdata=self.rrdata
        )
        if not matched_rr_sub:
            if mapped_hit is not None and mapped_hit["step_idx"] >= prog_idx:
                match_level = "mapped"
                match_detail = mapped_hit["elem_id"]
            else:
                return None

        score = 25.0
        if match_level == "rr+subdiv":
            score += 22.0
        elif match_level == "subdiv":
            score += 16.0
        elif match_level == "rr":
            score += 8.0

        # 1. Mapped element progression & directional cue
        mapped_elem = ""
        mapped_step_idx = None
        if mapped_hit is not None:
            mapped_elem = mapped_hit["elem_id"]
            mapped_step_idx = int(mapped_hit["step_idx"])
            delta_steps = mapped_step_idx - prog_idx
            if delta_steps >= 0:
                # Directly on or ahead of train's current position! Closer downstream scores higher.
                score += max(20.0, 95.0 - delta_steps * 6.0)
                if mapped_hit.get("dir_rel") == "same":
                    score += 30.0
            else:
                # Element is already behind this train's progress cursor
                if delta_steps < -1:
                    score -= 45.0
                else:
                    score += 10.0  # Immediate rear clearing as train exits previous block

        # 2. 12-digit WIU device/milepost progression cue (critical for unmapped opposite-direction disambiguation!)
        if kind == "WIU":
            wid_i = int(pkt_id)
            dev_id = pkt_info.get("device_id")
            rk = (pkt_info.get("rr_id"), pkt_info.get("subdiv_id"))
            last_wid = ot.get("last_wiu_id")
            last_wts = float(ot.get("last_wiu_ts", 0.0) or 0.0)
            is_wrong_dir_or_jump = False
            if dev_id is not None:
                # Combine layout-known trend, empirically observed trend on this train, and cross-train learned trend
                trend = (corridor.get("wiu_id_trend") or {}).get(rk)
                obs_seq = ot.get("observed_dev_seq", {}).get(rk) or []
                if trend is None and len(obs_seq) >= 2:
                    d_emp = obs_seq[-1] - obs_seq[0]
                    if d_emp != 0:
                        trend = 1 if d_emp > 0 else -1
                if trend is None:
                    trend = (getattr(self, "_learned_dir_wiu_trend", None) or {}).get((rk[0], rk[1], ot.get("direction", "E")))

                # Anchor device_id: last observed device_id on this train, local signal anchor, OR starting track/signal mapped WIU
                anchor_dev = obs_seq[-1] if obs_seq else None
                if anchor_dev is None:
                    start_w = ot.get("local_anchor_wiu_id")
                    if start_w is None:
                        start_w = steps[prog_idx].get("wiu_id")
                    if start_w is None:
                        for s_meta in (steps[prog_idx].get("signals") or ()):
                            if s_meta.get("wiu_id") is not None and s_meta.get("dir_rel") != "opp":
                                start_w = s_meta["wiu_id"]
                                break
                    if start_w is not None:
                        sw_info = extract_wiu_rr_and_subdiv(start_w, self.rrdata)
                        if (sw_info.get("rr_id"), sw_info.get("subdiv_id")) == rk:
                            anchor_dev = sw_info.get("device_id")

                if anchor_dev is not None:
                    diff = int(dev_id) - int(anchor_dev)
                    # Twin-track sibling bungalows at the same milepost/CP (e.g. 780235900403 & 780235900404)
                    # share the same leading site digits (dev_id // 100) and should NOT be penalized as backwards!
                    same_twin_site = (
                        diff != 0
                        and int(dev_id) >= 100
                        and int(anchor_dev) >= 100
                        and (int(dev_id) // 100) == (int(anchor_dev) // 100)
                        and abs(diff) <= 5
                    )
                    # Estimate typical hop size from previous non-twin hops to reject unrelated distant trains on same subdiv
                    non_twin_steps = [
                        abs(obs_seq[k] - obs_seq[k - 1])
                        for k in range(1, len(obs_seq))
                        if abs(obs_seq[k] - obs_seq[k - 1]) > 5
                    ]
                    typical_step = (sorted(non_twin_steps)[len(non_twin_steps) // 2]) if non_twin_steps else None
                    max_plausible_jump = max(1200, int(typical_step * 6)) if typical_step is not None else 2500

                    if diff == 0:
                        score += 35.0  # Follow-up flip on the exact same WIU this train is passing!
                    elif same_twin_site:
                        score += 30.0  # Sibling track WIU at the exact same control point / milepost!
                    elif mapped_hit is None and abs(diff) > max_plausible_jump and (last_wts <= 0.0 or (ts - last_wts) < 240.0):
                        # Distant unrelated train many miles away on the same subdivision -> reject so it never hijacks tracking!
                        score -= 55.0
                        is_wrong_dir_or_jump = True
                    elif trend is not None:
                        if (diff > 0 and trend > 0) or (diff < 0 and trend < 0):
                            # Monotonically ahead in this train's exact travel direction!
                            dist_pen = min(38.0, math.log10(1.0 + abs(diff)) * 10.5)
                            score += 48.0 - dist_pen
                        else:
                            # Moving backwards relative to this train's travel direction -> belongs to opposite train!
                            score -= 40.0
                            is_wrong_dir_or_jump = True
                    else:
                        # No established trend yet: mild proximity bonus to anchor
                        score += max(0.0, 14.0 - math.log10(1.0 + abs(diff)) * 3.0)
                elif not (ot.get("discovered_wius") or {}):
                    # Brand-new unanchored train: prefer temporal sync with user's train-arrival click
                    # (RSSI-independent so Banc Cloud and remote SDRs work identically to a local SDR!)
                    created_ts = float(ot.get("created_ts") or 0.0)
                    if created_ts > 0.0:
                        dt_cr = ts - created_ts
                        if -15.0 <= dt_cr <= 60.0:
                            score += 12.0 * (1.0 - abs(dt_cr) / 60.0)

            # 3. Confirmed learned corridor chain adjacency (directed edges) & recent wave continuity
            #    Never grant adjacency/recency bonuses to packets contradicted by known direction trend or distant jump!
            if not is_wrong_dir_or_jump:
                if last_wid is not None and last_wid != wid_i:
                    e_fwd = self.wiu_corridor_edges.get((last_wid, wid_i))
                    e_rev = self.wiu_corridor_edges.get((wid_i, last_wid))
                    fwd_cnt = int(e_fwd.get("count", 0)) if e_fwd else 0
                    rev_cnt = int(e_rev.get("count", 0)) if e_rev else 0
                    if fwd_cnt >= 2:
                        score += 34.0
                    elif fwd_cnt == 1:
                        score += 20.0
                    elif rev_cnt >= 2:
                        score += 16.0
                    if last_wts > 0.0 and 0.0 <= (ts - last_wts) <= 90.0:
                        score += 14.0 * (1.0 - (ts - last_wts) / 90.0)
                elif last_wid == wid_i and (ts - last_wts) <= 45.0:
                    score += 28.0

            # 4. Already-known WIU on this train gets continuity bonus
            if wid_i in (ot.get("discovered_wius") or {}):
                score += 18.0
        else:
            cid_s = str(pkt_id or "")
            if cid_s in (ot.get("discovered_ctcs") or {}):
                score += 20.0
            # User-applied WIU -> CTC packets mimicking it (rr.SUBNNN.XX.* for 7RRRSUBNNNNN) are prioritized
            if self._ctc_site_applied_wiu(cid_s) is not None:
                score += 30.0
            # If this CTC change occurred right alongside this train's last WIU change (within 5s), boost strongly!
            if ot.get("last_wiu_ts") and abs(ts - float(ot["last_wiu_ts"])) <= 5.0:
                score += 28.0
            # Site/CP progression cue for EMP/ITCM CTC IDs like w.up.359003.01 (device_id = 3)
            c_dev = pkt_info.get("device_id")
            if c_dev is not None:
                c_dev_i = int(c_dev)
                # Direct site match with this train's last observed WIU (e.g. w.up.359003.01 <-> 780235900303)
                last_wid = ot.get("last_wiu_id")
                if last_wid is not None:
                    lw_info = extract_wiu_rr_and_subdiv(last_wid, self.rrdata)
                    lw_dev = lw_info.get("device_id")
                    if lw_dev is not None and (int(lw_dev) == c_dev_i or (int(lw_dev) >= 100 and (int(lw_dev) // 100) == c_dev_i)):
                        score += 34.0
                # Monotonic CTC site progression when multiple trains share this RR/Subdiv
                c_rk = (pkt_info.get("rr_id"), pkt_info.get("subdiv_id"))
                ctc_seq = (ot.get("observed_ctc_dev_seq") or {}).get(c_rk) or []
                if ctc_seq:
                    c_diff = c_dev_i - int(ctc_seq[-1])
                    if c_diff == 0:
                        score += 24.0
                    elif len(ctc_seq) >= 2:
                        c_trend = 1 if (ctc_seq[-1] - ctc_seq[0]) > 0 else (-1 if (ctc_seq[-1] - ctc_seq[0]) < 0 else 0)
                        if c_trend != 0:
                            if (c_diff > 0 and c_trend > 0) or (c_diff < 0 and c_trend < 0):
                                score += max(8.0, 32.0 - math.log10(1.0 + abs(c_diff)) * 8.0)
                            else:
                                score -= 30.0

        # Reject strongly negative-scoring behind/wrong-direction matches
        if score < 15.0:
            return None

        return {
            "obs_id": ot["obs_id"],
            "score": round(score, 2),
            "match_level": match_level,
            "match_detail": match_detail,
            "mapped_elem": mapped_elem,
            "mapped_step_idx": mapped_step_idx,
        }

    def _pick_candidate_downstream_element(self, ot: dict, mapped_elem: str) -> str:
        """Suggests the next unmapped downstream element along `ot`'s corridor for an unmapped WIU/CTC."""
        if mapped_elem:
            return mapped_elem
        corridor = ot.get("corridor") or {}
        steps = corridor.get("steps") or []
        prog_idx = int(ot.get("progress_idx") or 0)
        unmapped_ahead = [
            st["elem_id"] for st in steps[prog_idx:]
            if st["wiu_id"] is None and not st["ctc_id"]
        ]
        if not unmapped_ahead:
            return steps[min(prog_idx, len(steps) - 1)]["elem_id"] if steps else ot["start_track_id"]
        cur = int(ot.get("unmapped_cursor") or 0)
        return unmapped_ahead[min(cur, len(unmapped_ahead) - 1)]

    def _monitor_observed_trains_on_wiu_change(
        self,
        wiu_id: int,
        ts: float,
        changed_bits: List[int],
        base_bits: int,
        rssi: Optional[float],
    ):
        if not self.observed_trains:
            return
        pkt_info = extract_wiu_rr_and_subdiv(wiu_id, self.rrdata)
        scored_trains: List[dict] = []
        for ot in self.observed_trains.values():
            res = self._score_observed_train_attribution(ot, "WIU", wiu_id, ts, pkt_info, rssi=rssi)
            if res is not None:
                scored_trains.append(res)
        if not scored_trains:
            return

        scored_trains.sort(key=lambda r: -r["score"])
        top = scored_trains[0]
        # Disambiguate: if top train clearly leads (>= 8 pts ahead of #2), assign exclusively to top train.
        # Otherwise (true tie between two crossing trains with no cue yet), record on tied trains marked 'ambiguous'.
        winners = [top]
        is_ambig = False
        if len(scored_trains) >= 2 and (top["score"] - scored_trains[1]["score"]) < 8.0:
            is_ambig = True
            winners = [r for r in scored_trains if (top["score"] - r["score"]) < 8.0][:2]

        # Run quick bit-role hint from current WIU change history
        dq = self.wiu_change_history.get(wiu_id)
        inferred_hint = ""
        if dq and len(dq) >= 2:
            anal = self._get_cached_wiu_analysis(wiu_id, dq, 10, self._get_signal_table_for_wiu(wiu_id))
            hp = []
            if anal["suggested_signals"]:
                hp.append("Sig@" + ",".join(str(s["offset"]) for s in anal["suggested_signals"][:2]))
            if anal["suggested_switches"]:
                hp.append("Sw@" + ",".join(str(w["offset"]) for w in anal["suggested_switches"][:2]))
            if anal["suggested_occs"]:
                hp.append("Occ@" + ",".join(str(o["offset"]) for o in anal["suggested_occs"][:2]))
            inferred_hint = " ".join(hp)

        chg_s = ",".join(f"b{b}" for b in changed_bits[:6]) + (".." if len(changed_bits) > 6 else "")
        rk = (pkt_info.get("rr_id"), pkt_info.get("subdiv_id"))
        dev_id = pkt_info.get("device_id")

        for win in winners:
            ot = self.observed_trains[win["obs_id"]]
            attr_conf = "ambiguous" if is_ambig else ("high" if win["score"] >= 70.0 else "med")
            mapped_el = win["mapped_elem"]
            mapped_idx = win["mapped_step_idx"]

            # Advance train progress cursor when a mapped downstream element activates
            if mapped_idx is not None and not is_ambig and mapped_idx >= int(ot.get("progress_idx") or 0):
                ot["progress_idx"] = mapped_idx
                ot["current_element_id"] = (ot["corridor"]["steps"][mapped_idx]["elem_id"]
                                            if mapped_idx < len(ot["corridor"]["steps"]) else ot["current_element_id"])
                ot["unmapped_cursor"] = 0

            is_new_wiu = (wiu_id not in ot["discovered_wius"])
            if is_new_wiu:
                cand_el = self._pick_candidate_downstream_element(ot, mapped_el)
                if not mapped_el and not is_ambig:
                    ot["unmapped_cursor"] = int(ot.get("unmapped_cursor") or 0) + 1
                ot["discovered_wius"][wiu_id] = {
                    "wiu_id": wiu_id,
                    "first_ts": round(ts, 3),
                    "last_ts": round(ts, 3),
                    "change_count": 1,
                    "rr_name": pkt_info.get("rr_name") or pkt_info.get("rr_code") or "",
                    "rr_code": pkt_info.get("rr_code") or "",
                    "rr_id": pkt_info.get("rr_id"),
                    "subdiv_id": pkt_info.get("subdiv_id"),
                    "subdiv_code": pkt_info.get("subdiv_code") or "",
                    "device_id": pkt_info.get("device_id"),
                    "match_level": win["match_level"],
                    "mapped_elem": mapped_el,
                    "candidate_elem": cand_el,
                    "inferred_hint": inferred_hint,
                    "attribution": attr_conf,
                    "order_idx": len(ot["discovered_wius"]),
                }
            else:
                dw = ot["discovered_wius"][wiu_id]
                dw["last_ts"] = round(ts, 3)
                dw["change_count"] = int(dw.get("change_count", 0)) + 1
                if inferred_hint:
                    dw["inferred_hint"] = inferred_hint
                if not is_ambig and dw.get("attribution") == "ambiguous":
                    dw["attribution"] = attr_conf
                cand_el = dw.get("candidate_elem") or mapped_el

            if not is_ambig:
                if dev_id is not None:
                    seq_l = ot["observed_dev_seq"].setdefault(rk, [])
                    if not seq_l or seq_l[-1] != int(dev_id):
                        seq_l.append(int(dev_id))
                    # Learn empirical (RR, SubDiv, direction) device_id progression trend & its opposite!
                    if len(seq_l) >= 2 and rk[0] is not None:
                        step_d = seq_l[-1] - seq_l[-2]
                        is_twin = (
                            abs(step_d) <= 5
                            and seq_l[-1] >= 100
                            and seq_l[-2] >= 100
                            and (seq_l[-1] // 100) == (seq_l[-2] // 100)
                        )
                        if step_d != 0 and not is_twin:
                            overall_d = seq_l[-1] - seq_l[0]
                            if (step_d > 0 and overall_d > 0) or (step_d < 0 and overall_d < 0):
                                d_sign = 1 if step_d > 0 else -1
                                ot_dir = ot.get("direction", "E")
                                self._learned_dir_wiu_trend[(rk[0], rk[1], ot_dir)] = d_sign
                                opp_dir = OPPOSITE_DIR.get(ot_dir)
                                if opp_dir:
                                    self._learned_dir_wiu_trend[(rk[0], rk[1], opp_dir)] = -d_sign
                                # Also remember step-0 WIU for start_track_id once multi-hop progression confirms it
                                st_tid = str(ot.get("start_track_id") or "").strip()
                                if st_tid and st_tid not in self._learned_track_wius:
                                    first_dw = next(
                                        (dw_i for dw_i in (ot.get("discovered_wius") or {}).values() if int(dw_i.get("order_idx", -1)) == 0),
                                        None,
                                    )
                                    if first_dw and first_dw.get("wiu_id") is not None:
                                        self._learned_track_wius[st_tid] = int(first_dw["wiu_id"])
                ot["last_wiu_id"] = wiu_id
                ot["last_wiu_ts"] = ts

            prev_ev_ts = float(ot.get("last_event_ts") or ts)
            ot["last_event_ts"] = ts
            ot["events"].append({
                "ts": round(ts, 3),
                "delta_s": round(max(0.0, ts - prev_ev_ts), 1),
                "kind": "WIU",
                "id": str(wiu_id),
                "rr_name": pkt_info.get("rr_name") or pkt_info.get("rr_code") or "",
                "subdiv_id": pkt_info.get("subdiv_id"),
                "match_level": win["match_level"],
                "summary": f"{chg_s} ({base_bits}b)",
                "inferred_hint": inferred_hint,
                "mapped_elem": mapped_el,
                "candidate_elem": cand_el,
                "attribution": attr_conf,
                "rssi": rssi,
            })
            self._infer_observed_train_line_candidates(ot)
            self._sync_observed_train_board_row(ot, now_ts=ts)

        # Re-score user-observed signals on any observed train whose corridor matches this WIU
        for sr in scored_trains:
            ot_s = self.observed_trains.get(sr["obs_id"])
            if ot_s and ot_s.get("observed_signals"):
                self._match_observed_signals_to_wius(ot_s)

    def _infer_observed_train_line_candidates(self, ot: dict) -> dict:
        """
        Infers which (Railroad, Subdivision) cluster(s) and discovered WIUs/CTCs belong to the
        line carrying observed train `ot` — critical when the layout does not specify `railroads`
        and/or `subdivisions` on the track so ALL changes are tracked.
        Scores each (RR, Subdiv) cluster by:
          1. Sequential passage hops (distinct WIUs flipping 10s..360s apart)
          2. Monotonic 12-digit device_id/milepost sweep (d1 < d2 < d3 or d1 > d2 > d3)
          3. Train-passage bit signatures (Signal/Switch/Occ activity or >=2 transitions)
          4. Coupled WIU <-> CTC co-occurrence within <= 6s on the same RR/Subdiv
          5. Cross-train corroboration across multiple observed trains sharing this corridor
          6. Direct mapped corridor anchors & confirmed corridor chain edges (tot >= 2)
        """
        corr = ot.get("corridor") or {}
        has_rr_cfg = bool(corr.get("corridor_rrs"))
        has_sub_cfg = bool(corr.get("corridor_subs"))
        if has_rr_cfg and has_sub_cfg:
            filter_mode = "rr+subdiv"
        elif has_rr_cfg:
            filter_mode = "rr_only"
        elif has_sub_cfg:
            filter_mode = "subdiv_only"
        else:
            filter_mode = "unfiltered"

        dwius = ot.get("discovered_wius") or {}
        dctcs = ot.get("discovered_ctcs") or {}
        infer_key = (
            self._wiu_research_seq,
            self._ctc_history_seq,
            getattr(self, "_layout_bindings_ver", 0),
            len(dwius),
            len(dctcs),
            ot.get("last_event_ts"),
            len(ot.get("events") or ()),
            len(ot.get("discarded_rr_subs") or ()),
            filter_mode,
        )
        cached_inf = ot.get("_line_infer_cache")
        if cached_inf is not None and cached_inf[0] == infer_key:
            return cached_inf[1]
        clusters: Dict[Tuple[str, Optional[int], Optional[int]], dict] = {}

        # 1. Group discovered WIUs into (rr_name, rr_id, subdiv_id) clusters
        for wid, dw in sorted(dwius.items(), key=lambda kv: (float(kv[1].get("first_ts", 0.0)), int(kv[1].get("order_idx", 0)))):
            rr_nm = str(dw.get("rr_name") or "").strip().upper() or "UNK"
            rr_id = dw.get("rr_id")
            rr_code = str(dw.get("rr_code") or (str(rr_id).zfill(3) if rr_id is not None else ""))
            sub_id = dw.get("subdiv_id")
            sub_code = str(dw.get("subdiv_code") or (str(sub_id) if sub_id is not None else ""))
            ck = (rr_nm, rr_id, sub_id)
            cl = clusters.get(ck)
            if cl is None:
                cl = {
                    "rr_name": rr_nm,
                    "rr_id": rr_id,
                    "rr_code": rr_code,
                    "subdiv_id": sub_id,
                    "subdiv_code": sub_code,
                    "wius": [],
                    "ctcs": [],
                    "mapped_hits": 0,
                }
                clusters[ck] = cl
            cl["wius"].append(dw)
            if dw.get("mapped_elem"):
                cl["mapped_hits"] += 1

        # 2. Attach discovered CTCs to matching (rr_name, subdiv_id) cluster(s) (or create CTC-only cluster)
        for cid, dc in dctcs.items():
            c_rr = str(dc.get("rr_name") or "").strip().upper()
            c_sub = dc.get("subdiv_id")
            matched_keys = []
            for ck, cl in clusters.items():
                if c_rr and not _rr_names_equivalent(c_rr, cl["rr_name"]):
                    continue
                if c_sub is not None and cl["subdiv_id"] is not None and int(c_sub) != int(cl["subdiv_id"]):
                    continue
                if c_rr or c_sub is not None:
                    matched_keys.append(ck)
            if matched_keys:
                for ck in matched_keys:
                    clusters[ck]["ctcs"].append(dc)
                    if dc.get("mapped_elem"):
                        clusters[ck]["mapped_hits"] += 1
            elif c_rr:
                ck = (c_rr, None, c_sub)
                cl = clusters.setdefault(ck, {
                    "rr_name": c_rr, "rr_id": None, "rr_code": "",
                    "subdiv_id": c_sub, "subdiv_code": str(c_sub) if c_sub is not None else "",
                    "wius": [], "ctcs": [], "mapped_hits": 0,
                })
                cl["ctcs"].append(dc)
                if dc.get("mapped_elem"):
                    cl["mapped_hits"] += 1

        # Precompute corridor element set for cross-train corroboration
        my_corr_elems = {st["elem_id"] for st in (corr.get("steps") or [])}
        peer_trains = [
            other for oid, other in self.observed_trains.items()
            if oid != ot["obs_id"]
            and bool(my_corr_elems & {st["elem_id"] for st in ((other.get("corridor") or {}).get("steps") or [])})
        ]

        # 3. Score each cluster
        scored_clusters: List[dict] = []
        for ck, cl in clusters.items():
            w_list = sorted(cl["wius"], key=lambda x: float(x.get("first_ts", 0.0)))
            c_list = sorted(cl["ctcs"], key=lambda x: float(x.get("first_ts", 0.0)))
            n_w = len(w_list)
            score = 0.0

            # A. Distinct WIUs & sequential bungalow-to-bungalow passage hops (10s..360s)
            score += 18.0 * min(6, n_w)
            seq_hops = 0
            for a, b in zip(w_list, w_list[1:]):
                dt = float(b.get("first_ts", 0.0)) - float(a.get("first_ts", 0.0))
                if 10.0 <= dt <= 360.0:
                    seq_hops += 1
            score += min(84.0, seq_hops * 28.0)

            # B. Monotonic 12-digit device_id progression
            dev_ids = [int(w["device_id"]) for w in w_list if w.get("device_id") is not None]
            # Deduplicate consecutive identical device_ids
            uniq_devs: List[int] = []
            for d in dev_ids:
                if not uniq_devs or uniq_devs[-1] != d:
                    uniq_devs.append(d)
            mono_ratio = 0.0
            mono_dir = 0
            if len(uniq_devs) >= 2:
                n_inc = sum(1 for a, b in zip(uniq_devs, uniq_devs[1:]) if b > a)
                n_dec = sum(1 for a, b in zip(uniq_devs, uniq_devs[1:]) if b < a)
                tot_steps = max(1, n_inc + n_dec)
                mono_ratio = max(n_inc, n_dec) / float(tot_steps)
                mono_dir = 1 if n_inc > n_dec else (-1 if n_dec > n_inc else 0)
                if len(uniq_devs) >= 3:
                    if mono_ratio >= 0.8 and seq_hops >= 1:
                        score += 48.0
                    elif mono_ratio < 0.6:
                        score -= 22.0
                elif len(uniq_devs) == 2 and seq_hops >= 1:
                    score += 22.0

            # C. Train-passage bit signature (Sig/Sw/Occ detected or >=2 changes on WIU)
            active_pass_wius = sum(
                1 for w in w_list
                if int(w.get("change_count", 1)) >= 2
                or any(tok in str(w.get("inferred_hint") or "") for tok in ("Sig@", "Sw@", "Occ@"))
            )
            score += min(36.0, active_pass_wius * 12.0)

            # D. Coupled WIU <-> CTC co-occurrence within <= 6.0s on the same RR/Subdiv
            coupled_ctcs = 0
            for dc in c_list:
                c_ts_vals = (float(dc.get("first_ts", 0.0)), float(dc.get("last_ts", 0.0)))
                if any(
                    min(abs(ct - float(w.get("first_ts", 0.0))), abs(ct - float(w.get("last_ts", 0.0)))) <= 6.0
                    for ct in c_ts_vals for w in w_list
                ):
                    coupled_ctcs += 1
            score += min(44.0, coupled_ctcs * 22.0) + min(16.0, len(c_list) * 6.0)

            # E. Cross-train corroboration on the same corridor
            for peer in peer_trains:
                peer_same = [
                    pw for pw in (peer.get("discovered_wius") or {}).values()
                    if pw.get("rr_id") == cl["rr_id"] and pw.get("subdiv_id") == cl["subdiv_id"]
                ]
                if len(peer_same) >= 2:
                    score += 35.0
                    break

            # F. Direct mapped corridor anchor & confirmed corridor chain edges (tot >= 2)
            if cl["mapped_hits"] > 0:
                score += 55.0
            conf_edges = 0
            w_ids = [int(w["wiu_id"]) for w in w_list]
            for idx_a in range(len(w_ids)):
                for idx_b in range(idx_a + 1, len(w_ids)):
                    ek = (w_ids[idx_a], w_ids[idx_b]) if w_ids[idx_a] < w_ids[idx_b] else (w_ids[idx_b], w_ids[idx_a])
                    em = self.wiu_corridor_edges.get(ek)
                    if em and (int(em.get("fwd", 0)) + int(em.get("rev", 0))) >= 2:
                        conf_edges += 1
            if conf_edges > 0:
                score += min(32.0, conf_edges * 24.0)

            rr_str = f"{cl['rr_name']}:{cl['rr_code']}" if (cl["rr_name"] != "UNK" and cl["rr_code"]) else ""
            sub_str = f"{cl['rr_name']}:{cl['subdiv_id']}" if (cl["rr_name"] != "UNK" and cl["subdiv_id"] is not None) else ""
            scored_clusters.append({
                "key": ck,
                "rr_name": cl["rr_name"],
                "rr_id": cl["rr_id"],
                "rr_str": rr_str,
                "subdiv_id": cl["subdiv_id"],
                "subdiv_str": sub_str,
                "wiu_ids": w_ids,
                "ctc_ids": [str(dc.get("ctc_id") or "") for dc in c_list],
                "seq_hops": seq_hops,
                "monotonic_ratio": round(mono_ratio, 2),
                "mono_dir": mono_dir,
                "coupled_ctcs": coupled_ctcs,
                "score": round(score, 1),
                "confidence": "high" if score >= 95.0 else ("med" if score >= 55.0 else "low"),
                "is_on_line": False,
            })

        scored_clusters.sort(key=lambda c: (-c["score"], -len(c["wiu_ids"]), -c["seq_hops"]))

        # 4. Classify on_line vs candidate vs background
        on_line_keys = set()
        cand_keys = set()
        if scored_clusters:
            top_sc = scored_clusters[0]["score"]
            for sc in scored_clusters:
                if filter_mode == "rr+subdiv":
                    sc["is_on_line"] = True
                    on_line_keys.add(sc["key"])
                elif sc["score"] >= 55.0 and sc["score"] >= top_sc * 0.55:
                    sc["is_on_line"] = True
                    on_line_keys.add(sc["key"])
                elif sc["score"] >= 30.0 and sc["score"] >= top_sc * 0.35:
                    cand_keys.add(sc["key"])

        # Synthesize ready-to-use CSV strings for inferred_railroads and inferred_subdivisions
        inf_rr_list: List[str] = []
        inf_sub_list: List[str] = []
        src_clusters = [c for c in scored_clusters if c["is_on_line"]]
        if not src_clusters and scored_clusters and scored_clusters[0]["score"] >= 30.0:
            src_clusters = [scored_clusters[0]]
        for sc in src_clusters:
            if sc["rr_str"] and sc["rr_str"] not in inf_rr_list:
                inf_rr_list.append(sc["rr_str"])
            if sc["subdiv_str"] and sc["subdiv_str"] not in inf_sub_list:
                inf_sub_list.append(sc["subdiv_str"])

        inf_rr_csv = ", ".join(inf_rr_list)
        inf_sub_csv = ", ".join(inf_sub_list)
        ot["_last_inferred_rr"] = inf_rr_csv
        ot["_last_inferred_sub"] = inf_sub_csv

        # 5. Tag discovered_wius & discovered_ctcs with line_likelihood and re-assign clean candidate_elem for on_line WIUs
        steps = corr.get("steps") or []
        prog_idx = int(ot.get("progress_idx") or 0)
        unmapped_ahead = [st["elem_id"] for st in steps[prog_idx:] if st["wiu_id"] is None and not st["ctc_id"]]
        on_line_wiu_ids = {wid for sc in scored_clusters if sc["is_on_line"] for wid in sc["wiu_ids"]}
        cand_wiu_ids = {wid for sc in scored_clusters if sc["key"] in cand_keys for wid in sc["wiu_ids"]}
        on_line_ctc_ids = {cid for sc in scored_clusters if sc["is_on_line"] for cid in sc["ctc_ids"]}
        cand_ctc_ids = {cid for sc in scored_clusters if sc["key"] in cand_keys for cid in sc["ctc_ids"]}

        on_line_slot = 0
        for wid, dw in sorted(dwius.items(), key=lambda kv: (float(kv[1].get("first_ts", 0.0)), int(kv[1].get("order_idx", 0)))):
            if filter_mode == "rr+subdiv" or wid in on_line_wiu_ids:
                dw["line_likelihood"] = "on_line"
                if not dw.get("mapped_elem") and unmapped_ahead:
                    dw["candidate_elem"] = unmapped_ahead[min(on_line_slot, len(unmapped_ahead) - 1)]
                    on_line_slot += 1
            elif wid in cand_wiu_ids:
                dw["line_likelihood"] = "candidate"
            else:
                dw["line_likelihood"] = "background"

        for cid, dc in dctcs.items():
            if filter_mode == "rr+subdiv" or cid in on_line_ctc_ids:
                dc["line_likelihood"] = "on_line"
            elif cid in cand_ctc_ids:
                dc["line_likelihood"] = "candidate"
            else:
                dc["line_likelihood"] = "background"

        clean_clusters = [{k: v for k, v in sc.items() if k != "key"} for sc in scored_clusters[:4]]
        res_inf = {
            "filter_mode": filter_mode,
            "inferred_railroads": inf_rr_csv,
            "inferred_subdivisions": inf_sub_csv,
            "inferred_line_candidates": clean_clusters,
        }
        ot["_line_infer_cache"] = (infer_key, res_inf)
        return res_inf

    def _monitor_observed_trains_on_ctc_change(
        self,
        ctc_id: str,
        ts: float,
        kc: str,
        summary_str: str,
        parsed_data: dict,
        changed_bits: Optional[List[str]] = None,
    ):
        if not self.observed_trains or not ctc_id:
            return
        pkt_info = extract_ctc_rr_and_subdiv(ctc_id, parsed_pkt=parsed_data, rrdata=self.rrdata)
        site_wid = self._ctc_site_applied_wiu(ctc_id)
        scored_trains: List[dict] = []
        for ot in self.observed_trains.values():
            res = self._score_observed_train_attribution(ot, "CTC", ctc_id, ts, pkt_info)
            if res is not None:
                scored_trains.append(res)
        if not scored_trains:
            return

        scored_trains.sort(key=lambda r: -r["score"])
        top = scored_trains[0]
        winners = [top]
        is_ambig = False
        if len(scored_trains) >= 2 and (top["score"] - scored_trains[1]["score"]) < 8.0:
            is_ambig = True
            winners = [r for r in scored_trains if (top["score"] - r["score"]) < 8.0][:2]

        for win in winners:
            ot = self.observed_trains[win["obs_id"]]
            attr_conf = "ambiguous" if is_ambig else ("high" if win["score"] >= 70.0 else "med")
            mapped_el = win["mapped_elem"]
            mapped_idx = win["mapped_step_idx"]

            if mapped_idx is not None and not is_ambig and mapped_idx >= int(ot.get("progress_idx") or 0):
                ot["progress_idx"] = mapped_idx
                ot["current_element_id"] = (ot["corridor"]["steps"][mapped_idx]["elem_id"]
                                            if mapped_idx < len(ot["corridor"]["steps"]) else ot["current_element_id"])
                ot["unmapped_cursor"] = 0

            if ctc_id not in ot["discovered_ctcs"]:
                cand_el = self._pick_candidate_downstream_element(ot, mapped_el)
                if site_wid is not None and not mapped_el:
                    # Once the user applied a WIU, CTC packets from the same site (rr.SUBNNN.XX.*) are prioritized
                    # for the turnouts / track occupancies around that plant.
                    plant_els = self._plant_elements_for_wiu(site_wid)
                    in_corr = (ot.get("corridor") or {}).get("elem_step_idx") or {}
                    plant_els.sort(key=lambda e: (e not in in_corr,))
                    if plant_els:
                        cand_el = plant_els[0]
                ot["discovered_ctcs"][ctc_id] = {
                    "ctc_id": ctc_id,
                    "first_ts": round(ts, 3),
                    "last_ts": round(ts, 3),
                    "change_count": 1,
                    "kc": kc,
                    "rr_name": pkt_info.get("rr_name") or "",
                    "subdiv_id": pkt_info.get("subdiv_id"),
                    "match_level": win["match_level"],
                    "mapped_elem": mapped_el,
                    "candidate_elem": cand_el,
                    "last_summary": summary_str[:48],
                    "attribution": attr_conf,
                    "site_wiu_id": site_wid,
                    "bit_events": [],
                }
            else:
                dc = ot["discovered_ctcs"][ctc_id]
                dc["last_ts"] = round(ts, 3)
                dc["change_count"] = int(dc.get("change_count", 0)) + 1
                dc["last_summary"] = summary_str[:48]
                if site_wid is not None:
                    dc["site_wiu_id"] = site_wid
                cand_el = dc.get("candidate_elem") or mapped_el
            if changed_bits:
                bev = ot["discovered_ctcs"][ctc_id].setdefault("bit_events", [])
                bev.append({"ts": round(ts, 3), "kc": kc, "bits": list(changed_bits)[:16]})
                del bev[:-12]

            if not is_ambig and pkt_info.get("device_id") is not None:
                c_rk = (pkt_info.get("rr_id"), pkt_info.get("subdiv_id"))
                c_seq = ot.setdefault("observed_ctc_dev_seq", {}).setdefault(c_rk, [])
                if not c_seq or c_seq[-1] != int(pkt_info["device_id"]):
                    c_seq.append(int(pkt_info["device_id"]))

            prev_ev_ts = float(ot.get("last_event_ts") or ts)
            ot["last_event_ts"] = ts
            ot["events"].append({
                "ts": round(ts, 3),
                "delta_s": round(max(0.0, ts - prev_ev_ts), 1),
                "kind": "CTC",
                "id": ctc_id,
                "kc": kc,
                "rr_name": pkt_info.get("rr_name") or "",
                "subdiv_id": pkt_info.get("subdiv_id"),
                "device_id": pkt_info.get("device_id"),
                "match_level": win["match_level"],
                "summary": summary_str[:48],
                "mapped_elem": mapped_el,
                "candidate_elem": cand_el,
                "attribution": attr_conf,
            })
            self._infer_observed_train_line_candidates(ot)
            self._sync_observed_train_board_row(ot, now_ts=ts)

    def _export_observed_trains_summary(self) -> List[dict]:
        out: List[dict] = []
        lk_rank = {"on_line": 0, "candidate": 1, "background": 2}
        for ot in self.observed_trains.values():
            corr = ot.get("corridor") or {}
            steps = corr.get("steps") or []
            inf = self._infer_observed_train_line_candidates(ot)
            if ot.get("observed_signals"):
                self._match_observed_signals_to_wius(ot)
            obs_sigs_out = []
            for rec in sorted(
                (ot.get("observed_signals") or {}).values(),
                key=lambda r: float(r.get("first_ts") or 0.0),
            ):
                obs_sigs_out.append({
                    "signal_id": rec.get("signal_id") or "",
                    "position": rec.get("position") or "top",
                    "num_heads": int(rec.get("num_heads") or 1),
                    "current_aspect": rec.get("current_aspect") or "",
                    "current_heads": dict(rec.get("current_heads") or {}),
                    "current_short": rec.get("current_short") or "",
                    "first_ts": rec.get("first_ts"),
                    "last_ts": rec.get("last_ts"),
                    "observations": list(rec.get("observations") or []),
                    "wiu_candidates": list(rec.get("wiu_candidates") or []),
                })
            out.append({
                "obs_id": ot["obs_id"],
                "name": ot["name"],
                "start_track_id": ot["start_track_id"],
                "current_element_id": ot.get("current_element_id") or ot["start_track_id"],
                "direction": ot["direction"],
                "progress_idx": int(ot.get("progress_idx") or 0),
                "color_idx": int(ot.get("color_idx") or 0),
                "filter_mode": inf["filter_mode"],
                "corridor_elements": [st["elem_id"] for st in steps],
                "branch_choices": list(corr.get("branch_choices") or []),
                "discarded_rr_subs": list(ot.get("discarded_rr_subs") or []),
                "discarded_branches": sorted(list(ot.get("discarded_branches") or [])),
                "railroads": [f"{r[0]}:{r[2]}" for r in (corr.get("corridor_rrs") or [])],
                "subdivisions": [f"{s[0]}:{s[2]}" for s in (corr.get("corridor_subs") or [])],
                "inferred_railroads": inf["inferred_railroads"],
                "inferred_subdivisions": inf["inferred_subdivisions"],
                "inferred_line_candidates": inf["inferred_line_candidates"],
                "observed_signals": obs_sigs_out,
                "discovered_wius": [
                    self._with_wiu_turnout_apply(dw_rec)
                    for dw_rec in sorted(
                        (ot.get("discovered_wius") or {}).values(),
                        key=lambda x: (lk_rank.get(x.get("line_likelihood", "candidate"), 1), int(x.get("order_idx", 0)), float(x.get("first_ts", 0.0))),
                    )
                ],
                "discovered_ctcs": [
                    {**dc_rec, "apply": self._ctc_apply_descriptor(ot, dc_rec)}
                    for dc_rec in sorted(
                        (ot.get("discovered_ctcs") or {}).values(),
                        key=lambda x: (
                            0 if x.get("site_wiu_id") is not None else 1,
                            lk_rank.get(x.get("line_likelihood", "candidate"), 1),
                            float(x.get("first_ts", 0.0)),
                        ),
                    )
                ],
                "events": list(ot.get("events") or [])[-20:],
            })
        return out

    def _with_wiu_turnout_apply(self, dw_rec: dict) -> dict:
        ap_w = self._wiu_turnout_apply_descriptor(dw_rec)
        if ap_w is None:
            return dict(dw_rec)
        return {**dw_rec, "apply": ap_w}

    def _export_wiu_research_for_state(self) -> Dict[str, Any]:
        """Exports compact WIU change-deduplicated research data, statistical CTC correlations, timeline, and corridor chains."""
        hist = getattr(self, "wiu_change_history", None) or {}
        pinned_tuple = tuple(getattr(self, "_pinned_research_wiu_ids", ()))
        export_key = (
            self._wiu_research_seq,
            getattr(self, "_wiu_beacon_seq", 0),
            self._ctc_history_seq,
            getattr(self, "_layout_bindings_ver", 0),
            len(hist),
            sum(len(dq) for dq in hist.values()),
            len(getattr(self, "wiu_change_timeline", ())),
            len(self.observed_trains),
            len(getattr(self, "standalone_observed_signals", None) or ()),
            pinned_tuple,
            self._wiu_research_last_ts,
        )
        cached_exp = getattr(self, "_export_wiu_research_cache", None)
        if cached_exp is not None and cached_exp[0] == export_key:
            return cached_exp[1]

        scored_corrs = self._score_wiu_ctc_correlations(ref_now=self._wiu_research_last_ts)
        layout_wids: Set[int] = set()
        for el in self.elements.values():
            w_raw = getattr(el, "radio_id", None)
            if w_raw is None:
                w_raw = getattr(el, "wiu_id", None)
            if w_raw is not None:
                try:
                    layout_wids.add(int(w_raw))
                except (ValueError, TypeError):
                    pass
        pinned_wids = set(pinned_tuple)
        for ot in (self.observed_trains or {}).values():
            pinned_wids.update((ot.get("discovered_wius") or {}).keys())
            for srec in (ot.get("observed_signals") or {}).values():
                for wc in (srec.get("wiu_candidates") or []):
                    if wc.get("wiu_id") is not None:
                        pinned_wids.add(int(wc["wiu_id"]))
        for srec in (getattr(self, "standalone_observed_signals", None) or {}).values():
            for wc in (srec.get("wiu_candidates") or []):
                if wc.get("wiu_id") is not None:
                    pinned_wids.add(int(wc["wiu_id"]))
        must_export_wids = layout_wids | pinned_wids
        selected_wids: List[int] = []
        unmatched: List[Tuple[int, float, int]] = []
        for wid, dq in hist.items():
            if not dq:
                continue
            if wid in must_export_wids:
                selected_wids.append(wid)
            else:
                unmatched.append((len(dq), float(dq[-1].get("last_ts", 0.0) or 0.0), wid))
        # Prioritize unmapped WIUs that have observed bit changes, then most recently active (up to 64)
        unmatched.sort(key=lambda x: (x[0] > 1, x[1]), reverse=True)
        for _, _, wid in unmatched[:64]:
            selected_wids.append(wid)

        wius_out: Dict[str, dict] = {}
        for wid in selected_wids:
            dq = hist.get(wid)
            if not dq:
                continue
            trans_list = list(dq)[-35:]
            sig_tbl = self._get_signal_table_for_wiu(wid)
            analysis = self._get_cached_wiu_analysis(wid, dq, 35, sig_tbl)
            corrs = scored_corrs.get(wid) or []
            wrec = self.address_table.wius.get(wid, {})
            # Compact railroad signal table (only non-magenta entries) for accurate Viewer probe decoding
            compact_sig_tbl = self._get_compact_sig_table(sig_tbl)
            # Annotate any observed trains that discovered this WIU & its candidate downstream elements
            obs_tags: List[dict] = []
            for ot in self.observed_trains.values():
                dw = (ot.get("discovered_wius") or {}).get(wid)
                if dw:
                    obs_tags.append({
                        "obs_id": ot["obs_id"],
                        "train_name": ot["name"],
                        "direction": ot["direction"],
                        "candidate_elem": dw.get("candidate_elem") or "",
                        "attribution": dw.get("attribution") or "med",
                    })
            wius_out[str(wid)] = {
                "wiu_id": wid,
                "base_bits": analysis["base_bits"],
                "change_count": int(wrec.get("change_count", max(0, len(dq) - 1))),
                "transitions": trans_list,
                "ever_changed": analysis["ever_changed"],
                "suggested_signals": analysis["suggested_signals"],
                "suggested_switches": analysis["suggested_switches"],
                "suggested_occs": analysis["suggested_occs"],
                "ctc_matches": corrs,
                "signal_table": compact_sig_tbl,
                "observed_by_trains": obs_tags,
            }

        # Chronological timeline (newest last, compute delta_s from prior event)
        raw_tl = list(getattr(self, "wiu_change_timeline", ()))[-120:]
        tl_out: List[dict] = []
        prev_ts: Optional[float] = None
        for ev in raw_tl:
            e_copy = dict(ev)
            ev_ts = float(ev.get("ts", 0.0) or 0.0)
            e_copy["delta_s"] = round(max(0.0, ev_ts - prev_ts), 1) if prev_ts is not None else 0.0
            if e_copy.get("kind") == "WIU":
                try:
                    wid_i = int(e_copy["id"])
                    wi = extract_wiu_rr_and_subdiv(wid_i, self.rrdata)
                    e_copy["rr_id"] = wi.get("rr_id")
                    e_copy["rr_name"] = wi.get("rr_name") or e_copy.get("rr_name") or wi.get("rr_code") or ""
                    e_copy["subdiv_id"] = wi.get("subdiv_id")
                    clist = scored_corrs.get(wid_i) or []
                    if clist:
                        top_c = clist[0]
                        e_copy["ctc_hint"] = f"{top_c['ctc_id']} ({top_c['count']}x,{top_c['lift']:.0f}xL)"
                except (ValueError, TypeError):
                    pass
            elif e_copy.get("kind") == "CTC":
                ci = extract_ctc_rr_and_subdiv(e_copy.get("id", ""), rrdata=self.rrdata)
                e_copy["rr_names"] = ci.get("rr_names") or []
                e_copy["rr_ids"] = ci.get("rr_ids") or []
                e_copy["rr_name"] = ci.get("rr_name") or ""
                e_copy["subdiv_ids"] = ci.get("subdiv_ids") or []
                e_copy["subdiv_id"] = ci.get("subdiv_id")
                e_copy["text_tokens"] = ci.get("text_tokens") or []
            tl_out.append(e_copy)
            prev_ts = ev_ts

        lay_rrs, lay_subs = self._get_layout_rr_subdiv_filter()
        applied_bindings = {
            eid_c: list(crec.get("applied_fields") or [])
            for eid_c, crec in (getattr(self, "confirmed_element_overrides", None) or {}).items()
            if isinstance(crec, dict) and crec.get("applied_fields")
        }
        res_exp = {
            "wius": wius_out,
            "timeline": tl_out,
            "corridor_chains": self.compute_wiu_corridor_chains(ref_now=self._wiu_research_last_ts),
            "observed_trains": self._export_observed_trains_summary(),
            "observed_signals": self._export_standalone_observed_signals(),
            "plants": self.compute_plant_inferences(),
            "applied_bindings": applied_bindings,
            "layout_railroads": [f"{r[0]}:{r[2]}" for r in lay_rrs],
            "layout_subdivisions": [f"{s[0]}:{s[2]}" for s in lay_subs],
        }
        self._export_wiu_research_cache = (export_key, res_exp)
        return res_exp

    def export_wiu_discovery(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        """
        Exports all discovered WIU addresses, bit widths, statistically correlated CTC CP names,
        auto-classified signal/switch/occupancy bit offsets, and single-SDR corridor chains to JSON.
        When `filepath` is omitted, ties the output filename to the active layout
        (`<layout_stem>_wiu_discovery.json`) in the layout's directory.
        """
        if not filepath:
            layout_fp = getattr(self, "layout_filepath", None)
            layout_dir = os.path.dirname(os.path.abspath(layout_fp)) if layout_fp else ""
            if layout_dir and os.path.isdir(layout_dir):
                target_dir = layout_dir
            elif getattr(self, "config_dir", None) and os.path.isdir(self.config_dir):
                target_dir = self.config_dir
            else:
                target_dir = os.getcwd()
            disc_fname = get_layout_discovery_filename(self.layout_filename or layout_fp)
            filepath = os.path.join(target_dir, disc_fname)

        scored_corrs = self._score_wiu_ctc_correlations(ref_now=self._wiu_research_last_ts)
        corridor_chains = self.compute_wiu_corridor_chains(ref_now=self._wiu_research_last_ts)

        # Collect confirmed ground-truth element bindings applied in Viewer (persisted even if observed signal was deleted)
        confirmed_map = getattr(self, "confirmed_element_overrides", None) or {}
        confirmed_elements_export: List[dict] = []
        confirmed_elems_by_wiu: Dict[int, List[str]] = {}
        for eid_c in sorted(confirmed_map.keys()):
            crec = confirmed_map[eid_c]
            if not isinstance(crec, dict):
                continue
            c_entry = dict(crec)
            el_live = self.elements.get(eid_c)
            if el_live is not None:
                c_entry["elem_type"] = el_live.elem_type
                c_entry["wiu_id"] = getattr(el_live, "wiu_id", c_entry.get("wiu_id"))
                c_entry["sig_bit_offset"] = getattr(el_live, "sig_bit_offset", c_entry.get("sig_bit_offset"))
                c_entry["occ_bit_offset"] = getattr(el_live, "occ_bit_offset", c_entry.get("occ_bit_offset"))
                c_entry["has_occ_bit"] = bool(getattr(el_live, "has_occ_bit", c_entry.get("has_occ_bit", False)))
                c_entry["cmd_bit_offset"] = getattr(el_live, "cmd_bit_offset", c_entry.get("cmd_bit_offset"))
                c_entry["ctc_id"] = getattr(el_live, "ctc_id", c_entry.get("ctc_id", "")) or ""
                c_entry["ctc_rules"] = getattr(el_live, "ctc_rules", c_entry.get("ctc_rules", "")) or ""
                c_entry["railroads"] = getattr(el_live, "railroads", c_entry.get("railroads", "")) or ""
                c_entry["subdivisions"] = getattr(el_live, "subdivisions", c_entry.get("subdivisions", "")) or ""
            c_entry["ground_truth"] = True
            confirmed_elements_export.append(c_entry)
            if c_entry.get("wiu_id") is not None:
                try:
                    c_wid = int(c_entry["wiu_id"])
                    confirmed_elems_by_wiu.setdefault(c_wid, []).append(eid_c)
                except (ValueError, TypeError):
                    pass

        wius_export: Dict[str, dict] = {}
        all_wids = set(self.wiu_change_history.keys()) | set(confirmed_elems_by_wiu.keys())
        for wid, wrec in self.address_table.wius.items():
            if not wrec.get("is_ctc") and str(wid).lstrip("-").isdigit():
                all_wids.add(int(wid))

        for wid in sorted(all_wids):
            dq = self.wiu_change_history.get(wid)
            trans_list = list(dq) if dq else []
            sig_tbl = self._get_signal_table_for_wiu(wid)
            analysis = analyze_wiu_bit_fields(trans_list, signal_table=sig_tbl)
            corrs = scored_corrs.get(wid) or []
            wrec = self.address_table.wius.get(wid, {})
            wiu_str = str(wid)
            rr_code = str(wrec.get("rr_code") or (wiu_str[1:4] if (wid > 10000000 and len(wiu_str) >= 4) else "DEF"))
            rr_name = (self.rrdata or {}).get(rr_code, wrec.get("rr_name", rr_code))
            channels = sorted(list(wrec.get("channels", []))) if isinstance(wrec.get("channels"), (set, list)) else []
            obs_tags_e: List[dict] = []
            for ot in self.observed_trains.values():
                dw = (ot.get("discovered_wius") or {}).get(wid)
                if dw:
                    obs_tags_e.append({
                        "obs_id": ot["obs_id"],
                        "train_name": ot["name"],
                        "direction": ot["direction"],
                        "candidate_elem": dw.get("candidate_elem") or "",
                        "attribution": dw.get("attribution") or "med",
                    })
            wius_export[wiu_str] = {
                "wiu_id": wid,
                "name": self.get_layout_wiu_name(wid) or wrec.get("wiu_name", ""),
                "rr_code": rr_code,
                "rr_name": rr_name,
                "subdiv_id": extract_wiu_rr_and_subdiv(wid, self.rrdata).get("subdiv_id"),
                "max_base_bits": int(analysis["base_bits"] or wrec.get("base_bits") or 16),
                "channels": channels,
                "avg_rssi": wrec.get("avg_rssi"),
                "packet_count": int(wrec.get("packet_count", 0)),
                "change_count": int(wrec.get("change_count", max(0, len(trans_list) - 1))),
                "ever_changed": analysis["ever_changed"],
                "ctc_addresses": [c["ctc_id"] for c in corrs],
                "ctc_correlations": corrs,
                "suggested_signals": analysis["suggested_signals"],
                "suggested_switches": analysis["suggested_switches"],
                "suggested_occs": analysis["suggested_occs"],
                "observed_by_trains": obs_tags_e,
                "confirmed_ground_truth": wid in confirmed_elems_by_wiu,
                "confirmed_elements": confirmed_elems_by_wiu.get(wid, []),
            }

        # Export discovered CTC stations (RR, subdiv, site/device_id, changed K/C bits, correlated WIUs, observed trains)
        ctc_stations_export: Dict[str, dict] = {}
        ev_chg_map = getattr(self, "_ctc_ever_changed_bits", None) or {}
        corr_wius_by_ctc: Dict[str, List[dict]] = {}
        for wid_c, clist in scored_corrs.items():
            for citem in clist:
                corr_wius_by_ctc.setdefault(str(citem["ctc_id"]), []).append({
                    "wiu_id": wid_c,
                    "count": citem["count"],
                    "lift": citem["lift"],
                    "score": citem["score"],
                    "confidence": citem["confidence"],
                })
        all_ctc_ids = set(self._ctc_change_counts.keys())
        for dq_c in (self.ctc_packet_history or {}).values():
            if dq_c and dq_c[-1].get("ctc_id"):
                all_ctc_ids.add(str(dq_c[-1]["ctc_id"]))
        for cid_s in sorted(all_ctc_ids):
            ci = extract_ctc_rr_and_subdiv(cid_s, rrdata=self.rrdata)
            obs_c_tags = []
            for ot in self.observed_trains.values():
                dc = (ot.get("discovered_ctcs") or {}).get(cid_s)
                if dc:
                    obs_c_tags.append({
                        "obs_id": ot["obs_id"],
                        "train_name": ot["name"],
                        "direction": ot["direction"],
                        "candidate_elem": dc.get("candidate_elem") or "",
                        "attribution": dc.get("attribution") or "med",
                    })
            ctc_stations_export[cid_s] = {
                "ctc_id": cid_s,
                "rr_name": ci.get("rr_name") or "",
                "rr_id": ci.get("rr_id"),
                "subdiv_id": ci.get("subdiv_id"),
                "device_id": ci.get("device_id"),
                "change_count": int(self._ctc_change_counts.get(cid_s, 0)),
                "ever_changed_k_bits": sorted(ev_chg_map.get((cid_s, "K"), set())),
                "ever_changed_c_bits": sorted(ev_chg_map.get((cid_s, "C"), set())),
                "correlated_wius": sorted(corr_wius_by_ctc.get(cid_s, []), key=lambda x: -x["score"]),
                "observed_by_trains": obs_c_tags,
            }

        obs_summary = self._export_observed_trains_summary()
        standalone_sigs = self._export_standalone_observed_signals()
        payload = {
            "version": self.version,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "layout_filename": self.layout_filename,
            "layout_filepath": getattr(self, "layout_filepath", "") or "",
            "wius": wius_export,
            "ctc_stations": ctc_stations_export,
            "corridor_chains": corridor_chains,
            "observed_trains": obs_summary,
            "observed_signals": standalone_sigs,
            "plants": self.compute_plant_inferences(),
            "confirmed_elements": confirmed_elements_export,
        }
        os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return {
            "filepath": os.path.abspath(filepath),
            "wiu_count": len(wius_export),
            "ctc_count": len(ctc_stations_export),
            "chain_count": len(corridor_chains),
            "observed_train_count": len(obs_summary),
            "confirmed_count": len(confirmed_elements_export),
        }

    def _replay_ctc_packets_for_element(self, el: BaseElement):
        """Replays latest K and C packets chronologically for an element after temp override/revert."""
        el._ctc_k_int = None
        el._ctc_c_int = None
        if not getattr(el, "ctc_id", ""):
            self._clear_element_stale_runtime(el)
            return
        pool = list(getattr(self, "last_packets_by_ctc_kc", {}).values())
        if not pool and getattr(self, "last_packets_by_ctc", None):
            pool = list(self.last_packets_by_ctc.values())
        matched_pkts = [p for p in pool if el._ctc_id_matches_packet(p) is True]
        matched_pkts.sort(key=lambda p: float(p.get("timestamp", 0.0) or 0.0))
        for c_pkt in matched_pkts:
            el.process_packet(c_pkt, self)

    def _export_ctc_packet_history_for_state(self) -> Dict[str, List[dict]]:
        """Exports recent CTC packet change history (up to 35 packets per CTC ID) for Viewer CTC Bits panel."""
        hist = getattr(self, "ctc_packet_history", None)
        if not hist:
            return {}
        pinned_tuple = tuple(getattr(self, "_pinned_research_ctc_ids", ()))
        ck = (
            self._ctc_history_seq,
            getattr(self, "_layout_bindings_ver", 0),
            len(hist),
            pinned_tuple,
        )
        cached = getattr(self, "_export_ctc_hist_cache", None)
        if cached is not None and cached[0] == ck:
            return cached[1]
        layout_specs = [
            str(getattr(el, "ctc_id", "")).strip()
            for el in self.elements.values()
            if getattr(el, "ctc_id", None) and str(getattr(el, "ctc_id", "")).strip()
        ]
        pinned_specs = [str(s).strip() for s in pinned_tuple if s and str(s).strip()]
        must_specs = layout_specs + pinned_specs
        out: Dict[str, List[dict]] = {}
        unmatched: List[Tuple[float, str, List[dict]]] = []
        for cid_key, dq in hist.items():
            if not dq:
                continue
            items = list(dq)[-35:]
            cid_raw = str(items[-1].get("ctc_id") or cid_key)
            if any(ctc_id_matches(spec, cid_raw) for spec in must_specs):
                out[cid_key] = items
            else:
                last_ts = float(items[-1].get("ts", 0.0) or 0.0)
                unmatched.append((last_ts, cid_key, items))
        # Include up to 48 most recent unmatched CTC IDs so live temp-override tests see recent packets too
        if unmatched:
            unmatched.sort(key=lambda x: x[0], reverse=True)
            for _, cid_key, items in unmatched[:48]:
                out[cid_key] = items
        self._export_ctc_hist_cache = (ck, out)
        return out

    # -----------------------------------------------------------------
    # RAM Packet Cache & History Persistence
    # -----------------------------------------------------------------
    def get_layout_wiu_name(self, wiu_id: Any) -> str:
        """Looks up the WIU/Radio name from the loaded layout based on WIU or Radio ID."""
        if wiu_id is None:
            return ""
        wid_str = str(wiu_id).strip()
        if not wid_str:
            return ""
        wid_low = wid_str.lower()
        try:
            wid_int = int(wid_str)
        except (ValueError, TypeError):
            wid_int = None

        raw_data = getattr(self, "raw_layout_data", None)
        if isinstance(raw_data, dict):
            raw_wius = raw_data.get("wius")
            if isinstance(raw_wius, dict):
                entry = (
                    (raw_wius.get(str(wid_int)) or raw_wius.get(wid_int))
                    if wid_int is not None
                    else None
                )
                if entry is None:
                    entry = raw_wius.get(wid_str) or raw_wius.get(wid_low)
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
                elif isinstance(entry, dict):
                    name = entry.get("name") or entry.get("label") or ""
                    if str(name).strip():
                        return str(name).strip()
            elif isinstance(raw_wius, list):
                for item in raw_wius:
                    if isinstance(item, dict) and "wiu_id" in item:
                        matched = False
                        if wid_int is not None:
                            try:
                                matched = (int(item["wiu_id"]) == wid_int)
                            except (ValueError, TypeError):
                                matched = False
                        if not matched:
                            matched = (str(item["wiu_id"]).strip().lower() == wid_low)
                        if matched:
                            name = item.get("name") or item.get("label") or ""
                            if str(name).strip():
                                return str(name).strip()

        for el in self.elements.values():
            el_wid = getattr(el, "wiu_id", None)
            if el_wid is None and getattr(el, "elem_type", "") == "base":
                el_wid = getattr(el, "radio_id", None)
            if el_wid is not None:
                matched = False
                if wid_int is not None:
                    try:
                        matched = (int(el_wid) == wid_int)
                    except (ValueError, TypeError):
                        matched = False
                if not matched:
                    matched = (str(el_wid).strip().lower() == wid_low)
                if matched:
                    lbl = getattr(el, "label", "") or getattr(el, "name", "") or ""
                    if str(lbl).strip():
                        return str(lbl).strip()
        return ""

    def get_all_layout_wiu_names(self) -> Dict[Any, str]:
        """Returns a dict mapping wiu_id (int or trimmed alphanumeric str) to layout name."""
        names: Dict[Any, str] = {}
        raw_data = getattr(self, "raw_layout_data", None)
        if isinstance(raw_data, dict):
            raw_wius = raw_data.get("wius")
            if isinstance(raw_wius, dict):
                for k, v in raw_wius.items():
                    name = v if isinstance(v, str) else (v.get("name") or v.get("label") or "")
                    name_s = str(name).strip()
                    if not name_s:
                        continue
                    try:
                        wid = int(k)
                        names[wid] = name_s
                    except (ValueError, TypeError):
                        ks = str(k).strip()
                        if ks:
                            names[ks] = name_s
                            names[ks.lower()] = name_s
            elif isinstance(raw_wius, list):
                for item in raw_wius:
                    if isinstance(item, dict) and "wiu_id" in item:
                        name = item.get("name") or item.get("label") or ""
                        name_s = str(name).strip()
                        if not name_s:
                            continue
                        try:
                            wid = int(item["wiu_id"])
                            names[wid] = name_s
                        except (ValueError, TypeError):
                            ks = str(item["wiu_id"]).strip()
                            if ks:
                                names[ks] = name_s
                                names[ks.lower()] = name_s

        for el in self.elements.values():
            el_wid = getattr(el, "wiu_id", None)
            if el_wid is None and getattr(el, "elem_type", "") == "base":
                el_wid = getattr(el, "radio_id", None)
            if el_wid is not None:
                lbl = getattr(el, "label", "") or getattr(el, "name", "") or ""
                lbl_s = str(lbl).strip()
                if not lbl_s:
                    continue
                try:
                    wid = int(el_wid)
                    if wid not in names or not names[wid]:
                        names[wid] = lbl_s
                except (ValueError, TypeError):
                    ks = str(el_wid).strip()
                    if ks:
                        if ks not in names or not names[ks]:
                            names[ks] = lbl_s
                        if ks.lower() not in names or not names[ks.lower()]:
                            names[ks.lower()] = lbl_s
        return names

    def _stage_id_name(self, raw_id: Any, name: Any, kind: str = "", source: str = "engine_live", trigger_flush: bool = True):
        """Non-blocking RAM staging for new/changed ID -> Name pairs (zero I/O on packet hot path)."""
        if _id_name_db is None or getattr(self, "_id_name_db", None) is None:
            return
        k, disp = _id_name_db.normalize_id_keys(raw_id)
        nm = str(name or "").strip()
        if not k or not nm or nm.lower() == k or nm.lower() == disp.lower():
            return
        prio = int(_id_name_db.SOURCE_PRIORITY.get(source, 10))
        prev = self._id_name_seen.get(k)
        if prev is not None and prev[0] == nm and prev[1] >= prio:
            return
        with self._id_name_lock:
            prev_l = self._id_name_seen.get(k)
            if prev_l is not None and (prev_l[1] > prio or (prev_l[0] == nm and prev_l[1] == prio)):
                return
            self._id_name_seen[k] = (nm, prio)
            self._id_name_pending[k] = (k, nm, kind, source)
            should_flush = trigger_flush and ((time.monotonic() - self._id_name_last_flush_mono) >= self._id_name_flush_interval_sec)
        if should_flush:
            self._flush_id_names_async(sync=False)

    def _stage_layout_id_names(self):
        """Stages all ID->Name pairs from the currently loaded layout and flushes in background."""
        if _id_name_db is None or getattr(self, "_id_name_db", None) is None:
            return
        for raw_id, nm in self.get_all_layout_wiu_names().items():
            self._stage_id_name(raw_id, nm, kind="wiu", source="layout", trigger_flush=False)
        for el in self.elements.values():
            lbl = str(getattr(el, "label", "") or getattr(el, "name", "") or "").strip()
            if not lbl:
                continue
            et = str(getattr(el, "elem_type", "") or "").strip().lower()
            if et == "base" and getattr(el, "radio_id", None) is not None:
                self._stage_id_name(el.radio_id, lbl, kind="base", source="layout", trigger_flush=False)
            if getattr(el, "ctc_id", ""):
                self._stage_id_name(el.ctc_id, lbl, kind="ctc", source="layout", trigger_flush=False)
        self._flush_id_names_async(sync=False)

    def _flush_id_names_async(self, sync: bool = False):
        """Flushes staged new/changed ID -> Name entries to SQLite WAL DB off the ingest thread."""
        db = getattr(self, "_id_name_db", None)
        if db is None:
            return
        with self._id_name_lock:
            if not self._id_name_pending:
                return
            if not sync:
                th = getattr(self, "_id_name_flush_thread", None)
                if th is not None and th.is_alive():
                    return
                batch = list(self._id_name_pending.values())
                self._id_name_pending.clear()
                self._id_name_last_flush_mono = time.monotonic()

                def _bg_worker():
                    try:
                        db.upsert_many(batch)
                    except Exception:
                        pass

                t = threading.Thread(target=_bg_worker, daemon=True, name="EngineIdNameFlush")
                self._id_name_flush_thread = t
                t.start()
                return
            batch = list(self._id_name_pending.values())
            self._id_name_pending.clear()
            self._id_name_last_flush_mono = time.monotonic()
        try:
            db.upsert_many(batch)
        except Exception:
            pass

    def get_known_id_names_map(self) -> Dict[str, str]:
        """Returns consolidated normalized ID -> Name map for remote Viewer/Chroma one-shot sync."""
        out: Dict[str, str] = {}
        db = getattr(self, "_id_name_db", None)
        if db is not None:
            try:
                loaded, _ = db.load_all_names()
                out.update(loaded)
            except Exception:
                pass
        if _id_name_db is not None:
            with self._id_name_lock:
                for k, (nm, _prio) in self._id_name_seen.items():
                    if k and nm:
                        out[k] = nm
            for raw_id, nm in self.get_all_layout_wiu_names().items():
                k, _ = _id_name_db.normalize_id_keys(raw_id)
                if k and nm and nm.lower() != k:
                    out[k] = nm
        return out

    # -----------------------------------------------------------------
    # WIU Metadata Tracking & Synchronization Helpers
    # -----------------------------------------------------------------
    @staticmethod
    def _normalize_wiu_id_str(val: Any) -> str:
        if val is None or isinstance(val, bool):
            return ""
        s = str(val).strip()
        if not s:
            return ""
        if re.fullmatch(r"-?\d+", s):
            try:
                return str(int(s))
            except Exception:
                pass
        return s

    @staticmethod
    def _format_valid_gps(gps_val: Any = None, lat_val: Any = None, lon_val: Any = None) -> str:
        lat = None
        lon = None
        if isinstance(gps_val, (list, tuple)) and len(gps_val) >= 2:
            lat, lon = gps_val[0], gps_val[1]
        elif isinstance(gps_val, dict):
            lat = gps_val.get("lat") if gps_val.get("lat") is not None else gps_val.get("latitude")
            lon = gps_val.get("lon") if gps_val.get("lon") is not None else gps_val.get("longitude")
        elif isinstance(gps_val, str) and gps_val.strip():
            parts = [p.strip() for p in re.split(r"[,;\s]+", gps_val.strip("()[] ")) if p.strip()]
            if len(parts) >= 2:
                lat, lon = parts[0], parts[1]
        if lat is None or lon is None:
            if lat_val is not None and lon_val is not None:
                lat, lon = lat_val, lon_val
        if lat is None or lon is None:
            return ""
        try:
            lat_f = float(lat)
            lon_f = float(lon)
        except (ValueError, TypeError):
            return ""
        if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
            return ""
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            return ""
        if lat_f == 0.0 and lon_f == 0.0:
            return ""
        return f"{lat_f:.6f}, {lon_f:.6f}"

    @staticmethod
    def _extract_ctc_list(raw_val: Any) -> List[str]:
        tokens: List[str] = []
        seen = set()

        def _add(item: str):
            tok = str(item).strip()
            if not tok:
                return
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                tokens.append(tok)

        if raw_val is None or isinstance(raw_val, bool):
            return tokens
        if isinstance(raw_val, (list, tuple, set)):
            for elem in raw_val:
                if elem is not None and not isinstance(elem, bool):
                    for part in re.split(r"[,;]+", str(elem)):
                        _add(part)
        else:
            for part in re.split(r"[,;]+", str(raw_val)):
                _add(part)
        return tokens

    def _record_wiu_info(
        self,
        wiu_id: Any,
        name: Any = "",
        gps: Any = None,
        lat: Any = None,
        lon: Any = None,
        has_ctc: bool = False,
        ctc_addresses: Any = None,
        overwrite_name: bool = False,
        overwrite_gps: bool = False,
        refresh_on_seen: bool = False,
        mark_refresh_interval: float = 60.0,
    ):
        wid = self._normalize_wiu_id_str(wiu_id)
        if not wid:
            return
        norm_name = str(name).strip() if name is not None else ""
        norm_gps = self._format_valid_gps(gps, lat, lon)
        new_ctcs = self._extract_ctc_list(ctc_addresses)
        in_has_ctc = bool(has_ctc) or bool(new_ctcs)
        now = time.time()
        now_m = time.monotonic()

        with self._wiu_sync_lock:
            self._tracked_wiu_mono[wid] = now_m
            rec = self._tracked_wius.get(wid)
            if rec is None:
                self._tracked_wius[wid] = {
                    "wiu_id": wid,
                    "name": norm_name,
                    "gps": norm_gps,
                    "has_ctc": bool(in_has_ctc),
                    "ctc_addresses": ",".join(new_ctcs),
                }
                self._dirty_wiu_ids.add(wid)
                self._wiu_last_report_ts[wid] = now
                if norm_name:
                    self._stage_id_name(wid, norm_name, kind="wiu", source="engine_live")
                return

            changed = False
            if norm_name and (not rec.get("name") or (overwrite_name and norm_name != rec.get("name", ""))):
                rec["name"] = norm_name
                changed = True

            if norm_gps and (not rec.get("gps") or (overwrite_gps and norm_gps != rec.get("gps", ""))):
                rec["gps"] = norm_gps
                changed = True

            if new_ctcs:
                ex_ctcs = self._extract_ctc_list(rec.get("ctc_addresses", ""))
                merged = self._extract_ctc_list(ex_ctcs + new_ctcs)
                merged_csv = ",".join(merged)
                if merged_csv != rec.get("ctc_addresses", ""):
                    rec["ctc_addresses"] = merged_csv
                    changed = True

            new_has = bool(rec.get("has_ctc")) or bool(in_has_ctc) or bool(rec.get("ctc_addresses"))
            if new_has != bool(rec.get("has_ctc")):
                rec["has_ctc"] = new_has
                changed = True

            if changed or (refresh_on_seen and (now - self._wiu_last_report_ts.get(wid, 0.0)) >= mark_refresh_interval):
                self._dirty_wiu_ids.add(wid)
                self._wiu_last_report_ts[wid] = now
        if norm_name:
            self._stage_id_name(wid, norm_name, kind="wiu", source="engine_live")

    def _refresh_wius_from_layout(self):
        raw_data = getattr(self, "raw_layout_data", None)
        if isinstance(raw_data, dict):
            raw_wius = raw_data.get("wius")
            if isinstance(raw_wius, dict):
                for k, v in raw_wius.items():
                    if isinstance(v, str):
                        self._record_wiu_info(k, name=v, overwrite_name=True)
                    elif isinstance(v, dict):
                        self._record_wiu_info(
                            v.get("wiu_id", k),
                            name=v.get("name") or v.get("label") or "",
                            gps=v.get("gps"),
                            lat=v.get("lat") if v.get("lat") is not None else v.get("latitude"),
                            lon=v.get("lon") if v.get("lon") is not None else v.get("longitude"),
                            has_ctc=bool(v.get("has_ctc")),
                            ctc_addresses=v.get("ctc_addresses") or v.get("ctc_id") or v.get("ctc"),
                            overwrite_name=True,
                            overwrite_gps=True,
                        )
            elif isinstance(raw_wius, list):
                for item in raw_wius:
                    if isinstance(item, dict) and "wiu_id" in item:
                        self._record_wiu_info(
                            item.get("wiu_id"),
                            name=item.get("name") or item.get("label") or "",
                            gps=item.get("gps"),
                            lat=item.get("lat") if item.get("lat") is not None else item.get("latitude"),
                            lon=item.get("lon") if item.get("lon") is not None else item.get("longitude"),
                            has_ctc=bool(item.get("has_ctc")),
                            ctc_addresses=item.get("ctc_addresses") or item.get("ctc_id") or item.get("ctc"),
                            overwrite_name=True,
                            overwrite_gps=True,
                        )

        for el in self.elements.values():
            el_wid = getattr(el, "wiu_id", None)
            if el_wid is None and getattr(el, "elem_type", "") == "base":
                el_wid = getattr(el, "radio_id", None)
            if el_wid is None:
                continue
            el_name = getattr(el, "label", "") or getattr(el, "name", "") or ""
            el_gps = getattr(el, "gps", None)
            el_ctc = getattr(el, "ctc_id", "") or ""
            el_ctc_rules = getattr(el, "ctc_rules", "") or ""
            el_has_ctc = bool(str(el_ctc).strip()) or bool(str(el_ctc_rules).strip())
            self._record_wiu_info(
                el_wid,
                name=el_name,
                gps=el_gps,
                has_ctc=el_has_ctc,
                ctc_addresses=el_ctc,
            )

    def has_dirty_wius(self) -> bool:
        with self._wiu_sync_lock:
            return bool(self._dirty_wiu_ids)

    def get_tracked_wius(self) -> List[dict]:
        with self._wiu_sync_lock:
            return [dict(v) for v in self._tracked_wius.values()]

    def pop_dirty_wius(self) -> List[dict]:
        with self._wiu_sync_lock:
            if not self._dirty_wiu_ids:
                return []
            ids = list(self._dirty_wiu_ids)
            self._dirty_wiu_ids.clear()
            return [dict(self._tracked_wius[wid]) for wid in ids if wid in self._tracked_wius]

    def requeue_dirty_wius(self, wiu_ids: List[Any]):
        with self._wiu_sync_lock:
            for wid in wiu_ids:
                nwid = self._normalize_wiu_id_str(wid)
                if nwid and nwid in self._tracked_wius:
                    self._dirty_wiu_ids.add(nwid)

    @staticmethod
    def _prune_dict_by_age_and_cap(
        data_dict: dict,
        mono_dict: Dict[Any, float],
        now_m: float,
        max_age: float,
        max_entries: int,
        protected: Optional[set] = None,
        key_fn: Optional[Any] = None,
        persist_fn: Optional[Any] = None,
    ) -> int:
        if not data_dict:
            return 0
        prot = protected or ()

        def _is_kept(k, v):
            pk = key_fn(k) if key_fn is not None else k
            if pk in prot:
                return True
            if persist_fn is not None and persist_fn(k, v):
                return True
            return False

        removed = 0
        if max_age > 0.0:
            stale = []
            for k, v in data_dict.items():
                if _is_kept(k, v):
                    continue
                if (now_m - float(mono_dict.get(k, now_m))) >= max_age:
                    stale.append(k)
            for k in stale:
                data_dict.pop(k, None)
                mono_dict.pop(k, None)
                removed += 1
        if max_entries > 0 and len(data_dict) > max_entries:
            evictable = [k for k, v in data_dict.items() if not _is_kept(k, v)]
            excess = len(data_dict) - max_entries
            if evictable and excess > 0:
                evictable.sort(key=lambda k: float(mono_dict.get(k, 0.0)))
                for k in evictable[:excess]:
                    data_dict.pop(k, None)
                    mono_dict.pop(k, None)
                    removed += 1
        return removed

    def _sync_address_table_layout_protections(self) -> Tuple[set, set, set, set, Tuple[str, ...]]:
        """Collects layout wayside WIU/CTC identifiers and caches them on AddressTable."""
        prot_wiu_ints: set = set()
        prot_wiu_strs: set = set()
        prot_ctc_lowers: set = set()
        prot_ctc_raws: set = set()
        for el in self.elements.values():
            for wid_attr in ("wiu_id", "radio_id", "radioid"):
                w_val = getattr(el, wid_attr, None)
                if w_val is not None:
                    try:
                        wi = int(w_val)
                        prot_wiu_ints.add(wi)
                        prot_wiu_strs.add(str(wi))
                    except (ValueError, TypeError):
                        ws = str(w_val).strip()
                        if ws:
                            prot_wiu_strs.add(ws)
                            prot_wiu_strs.add(ws.lower())
            c_val = str(getattr(el, "ctc_id", "") or "").strip()
            if c_val:
                prot_ctc_raws.add(c_val)
                prot_ctc_lowers.add(c_val.lower())

        prot_ctc_specs = tuple(prot_ctc_raws)
        if hasattr(self, "address_table") and self.address_table is not None:
            self.address_table.layout_wiu_ids = set(prot_wiu_ints)
            self.address_table.layout_ctc_specs = prot_ctc_specs
        return prot_wiu_ints, prot_wiu_strs, prot_ctc_lowers, prot_ctc_raws, prot_ctc_specs

    def prune_stale_caches(self, now_mono: Optional[float] = None, force: bool = False) -> int:
        """Periodically expires aged dynamic WIU/CTC entries while keeping wayside switches, tracks, and signals."""
        cur_m = float(now_mono if now_mono is not None else time.monotonic())
        max_cap = max(16, int(getattr(self, "address_table_max_entries", 512) or 512))
        over_cap = (
            len(self.address_table.wius) > max_cap
            or len(self.last_packets_by_wiu) > max_cap
            or len(self.last_packets_by_ctc) > max_cap
            or len(self.last_packets_by_ctc_kc) > max_cap * 2
            or len(self._tracked_wius) > max_cap
        )
        if not force and not over_cap and (cur_m - float(getattr(self, "_last_cache_prune_mono", 0.0))) < 15.0:
            return 0
        self._last_cache_prune_mono = cur_m

        prot_wiu_ints, prot_wiu_strs, prot_ctc_lowers, prot_ctc_raws, prot_ctc_specs = (
            self._sync_address_table_layout_protections()
        )

        def _is_wayside_wiu_pkt(wid, pkt):
            return AddressTable._is_wayside_wiu_packet(wid, pkt) if isinstance(pkt, dict) else False

        def _is_wayside_ctc_entry(ckey, pkt):
            cid_s = ckey[0] if isinstance(ckey, tuple) else ckey
            if isinstance(pkt, dict) and AddressTable._is_wayside_ctc_packet(str(cid_s), pkt):
                return True
            if prot_ctc_specs:
                return any(ctc_id_matches(sp, str(cid_s)) for sp in prot_ctc_specs)
            return False

        def _is_wayside_tracked_wiu(wid_s, rec):
            if isinstance(rec, dict) and rec.get("has_ctc"):
                return True
            try:
                return int(wid_s) > 0xFFFFFF
            except (ValueError, TypeError):
                return False

        removed = 0
        at_prot = prot_wiu_ints | prot_wiu_strs | prot_ctc_raws
        removed += self.address_table.prune_stale(
            now_mono=cur_m,
            protected_keys=at_prot,
            force=force,
            protected_ctc_specs=prot_ctc_specs,
        )

        max_age = float(getattr(self, "wiu_expire_sec", 1800.0) or 0.0)
        removed += self._prune_dict_by_age_and_cap(
            self.last_packets_by_wiu,
            self._wiu_pkt_mono,
            cur_m,
            max_age,
            max_cap,
            protected=prot_wiu_ints,
            persist_fn=_is_wayside_wiu_pkt,
        )
        removed += self._prune_dict_by_age_and_cap(
            self.last_packets_by_ctc,
            self._ctc_pkt_mono,
            cur_m,
            max_age,
            max_cap,
            protected=prot_ctc_lowers,
            persist_fn=_is_wayside_ctc_entry,
        )
        removed += self._prune_dict_by_age_and_cap(
            self.last_packets_by_ctc_kc,
            self._ctc_kc_pkt_mono,
            cur_m,
            max_age,
            max_cap * 2,
            protected=prot_ctc_lowers,
            key_fn=lambda k: k[0],
            persist_fn=_is_wayside_ctc_entry,
        )

        with self._wiu_sync_lock:
            n_before = len(self._tracked_wius)
            self._prune_dict_by_age_and_cap(
                self._tracked_wius,
                self._tracked_wiu_mono,
                cur_m,
                max_age,
                max_cap,
                protected=prot_wiu_strs,
                persist_fn=_is_wayside_tracked_wiu,
            )
            removed += max(0, n_before - len(self._tracked_wius))
            for stale_id in [k for k in self._wiu_last_report_ts if k not in self._tracked_wius]:
                self._wiu_last_report_ts.pop(stale_id, None)
            self._dirty_wiu_ids.intersection_update(self._tracked_wius.keys())

        # Trim auxiliary lookup caches if they grew unexpectedly
        for aux_d in (
            self._wiu_change_counts,
            self._wiu_last_wave_ts,
            self._wiu_wave_counts,
            self.wiu_ctc_correlations,
            self.wiu_corridor_edges,
            self._ctc_change_counts,
            self._ctc_last_bits_by_key,
            getattr(self, "_ctc_last_int_by_key", None),
            getattr(self, "_ctc_ever_changed_bits", None),
        ):
            if isinstance(aux_d, dict) and len(aux_d) > max_cap:
                drop_n = len(aux_d) - max_cap
                for dk in list(aux_d.keys())[:drop_n]:
                    aux_d.pop(dk, None)
        return removed

    def set_dedup_ttl(self, ttl: float):
        """Update duplicate packet deduplication expiration TTL in seconds."""
        self.dedup_ttl = max(0.0, float(ttl))
        if hasattr(self, "address_table") and self.address_table is not None:
            self.address_table.dedup_ttl = self.dedup_ttl

    def set_packet_cache_size(self, size: int):
        """Update the packet cache size and resize the in-memory cache deque."""
        size = max(1, int(size))
        if size != self.packet_cache_size:
            self.packet_cache_size = size
            old_packets = list(self.packet_cache)
            self.packet_cache = deque(old_packets[-size:], maxlen=size)
            self.packet_history = self.packet_cache

    def get_layout_temp_cache_path(self, layout_filepath: Optional[str] = None) -> str:
        """Return the cross-platform temporary file path associated with the layout.
        Uses the system's official temporary directory (tempfile.gettempdir())
        compatible with Linux, Windows, and MacOS.
        """
        target_path = layout_filepath or self.layout_filepath or "default_layout.json"
        base_name = os.path.basename(target_path)
        safe_name = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', base_name)
        try:
            abs_norm = os.path.normcase(os.path.abspath(target_path))
        except Exception:
            abs_norm = str(target_path).lower()
        hash_tag = hashlib.sha256(abs_norm.encode("utf-8")).hexdigest()[:12]
        temp_dir = tempfile.gettempdir()
        filename = f"apexbos_packets_{safe_name}_{hash_tag}.json"
        return os.path.join(temp_dir, filename)

    def save_packet_cache_to_temp(self) -> Optional[str]:
        """Save the in-memory packet cache to the system's official temporary directory
        associated with the current layout.
        """
        if not hasattr(self, "packet_cache") or not self.packet_cache:
            return None
        try:
            temp_path = self.get_layout_temp_cache_path()
            cache_list = [_make_json_serializable(p) for p in self.packet_cache]
            payload = {
                "version": self.version,
                "layout_filename": self.layout_filename,
                "layout_filepath": os.path.abspath(self.layout_filepath) if self.layout_filepath else "",
                "saved_at": time.time(),
                "saved_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "packet_cache_size": self.packet_cache_size,
                "packet_count": len(cache_list),
                "packets": cache_list,
            }
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            return temp_path
        except Exception as exc:
            self._engine_log("WARN", f"Failed saving temporary packet cache: {exc}")
            return None

    def load_packet_cache_from_temp(self, layout_filepath: Optional[str] = None, apply_to_state: bool = True) -> int:
        """Load cached packets associated with the specified layout from the
        system's official temporary directory, if available.
        """
        temp_path = self.get_layout_temp_cache_path(layout_filepath)
        if not os.path.exists(temp_path):
            return 0
        try:
            with open(temp_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            raw_packets = data.get("packets") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if not raw_packets:
                return 0

            self.packet_cache.clear()
            slice_to_keep = raw_packets[-self.packet_cache_size:] if len(raw_packets) > self.packet_cache_size else raw_packets
            for p in slice_to_keep:
                if isinstance(p, dict):
                    self.packet_cache.append(p)

            if apply_to_state and self.elements:
                self.apply_cached_packets()

            self._engine_log("INFO", f"[{self.version}] Loaded {len(self.packet_cache)} cached packet(s) for layout '{self.layout_filename}' from {temp_path}.")
            return len(self.packet_cache)
        except Exception as exc:
            self._engine_log("WARN", f"Failed to load temporary packet cache from {temp_path}: {exc}")
            return 0

    @staticmethod
    def _norm_dispatch_id(val: Any) -> Any:
        if val is None:
            return None
        if type(val) is int:
            return val
        try:
            return int(val)
        except (ValueError, TypeError):
            s = str(val).strip().lower()
            return s if s else None

    def _invalidate_dispatch_index(self):
        self._dispatch_index = None
        self._jump_cache_ver = None

    def _get_dispatch_index(self) -> dict:
        ver = (int(getattr(self, "_layout_bindings_ver", 0)), len(self.elements))
        idx = getattr(self, "_dispatch_index", None)
        if idx is not None and idx.get("ver") == ver:
            return idx

        by_wiu: Dict[Any, List[BaseElement]] = {}
        crossing_els: List[BaseElement] = []
        base_dt_els: List[BaseElement] = []
        tracks_els: List[BaseElement] = []
        track_turnouts_els: List[BaseElement] = []
        signals_els: List[BaseElement] = []
        ctc_rules_els: List[BaseElement] = []
        ctc_no_id_rules_els: List[BaseElement] = []
        ctc_any_els: List[BaseElement] = []
        by_ctc_spec: Dict[str, List[BaseElement]] = {}
        by_id_lower: Dict[str, List[BaseElement]] = {}
        dynamic_sig_els: List[Tuple[str, BaseElement, int]] = []
        rssi_els: List[Tuple[int, BaseElement]] = []
        static_wiu_ids: Set[int] = set()
        static_ctc_specs: List[str] = []

        def _add_wiu(key_raw: Any, elem: BaseElement):
            nk = self._norm_dispatch_id(key_raw)
            if nk is None:
                return
            bucket = by_wiu.get(nk)
            if bucket is None:
                by_wiu[nk] = [elem]
            elif elem not in bucket:
                bucket.append(elem)

        sorted_ids = getattr(self, "_sorted_element_ids", None)
        if sorted_ids is None or len(sorted_ids) != len(self.elements):
            self._sorted_element_ids = sorted(self.elements.keys())
            sorted_ids = self._sorted_element_ids

        for eid in sorted_ids:
            el = self.elements[eid]
            et = getattr(el, "elem_type", "")
            if et == "crossing":
                crossing_els.append(el)
            if et in ("base", "ptc_datetime", "date_time", "datetime"):
                base_dt_els.append(el)

            if isinstance(el, TrackSegment):
                dynamic_sig_els.append((eid, el, 0))
                tracks_els.append(el)
                track_turnouts_els.append(el)
            elif isinstance(el, Turnout):
                dynamic_sig_els.append((eid, el, 1))
                track_turnouts_els.append(el)
            elif isinstance(el, Signal):
                dynamic_sig_els.append((eid, el, 2))
                signals_els.append(el)
            elif isinstance(el, Crossing):
                dynamic_sig_els.append((eid, el, 3))
            elif isinstance(el, BaseRadio):
                dynamic_sig_els.append((eid, el, 4))
            elif isinstance(el, PTCDateTime):
                dynamic_sig_els.append((eid, el, 5))

            has_ctc_rules = bool(getattr(el, "ctc_rules", ""))
            ctc_str = str(getattr(el, "ctc_id", "") or "").strip()
            has_ctc_id = bool(ctc_str)
            if has_ctc_rules:
                ctc_rules_els.append(el)
                if not has_ctc_id:
                    ctc_no_id_rules_els.append(el)
            if has_ctc_rules or has_ctc_id:
                ctc_any_els.append(el)
            if has_ctc_id:
                static_ctc_specs.append(ctc_str)
                by_ctc_spec.setdefault(ctc_str, []).append(el)

            eid_low = str(getattr(el, "id", "") or "").strip().lower()
            if eid_low:
                by_id_lower.setdefault(eid_low, []).append(el)

            wid_raw = getattr(el, "wiu_id", None)
            rid_raw = getattr(el, "radio_id", None)
            _add_wiu(wid_raw, el)
            _add_wiu(rid_raw, el)
            _add_wiu(getattr(el, "radioid", None), el)

            at_wid = wid_raw if wid_raw is not None else rid_raw
            if at_wid is not None:
                try:
                    at_wid_int = int(at_wid)
                    static_wiu_ids.add(at_wid_int)
                    rssi_els.append((at_wid_int, el))
                except (ValueError, TypeError):
                    at_wid_str = str(at_wid).strip()
                    if at_wid_str:
                        static_wiu_ids.add(at_wid_str)
                        static_wiu_ids.add(at_wid_str.lower())
                        rssi_els.append((at_wid_str, el))

        # Precompile per-distinct-ctc_id matchers so CTC packet lookup caches in O(1)
        ctc_matchers: List[Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[Any, ...], Tuple[BaseElement, ...]]] = []
        for spec_str, spec_els in by_ctc_spec.items():
            lit_lows: List[str] = []
            digit_nos: List[str] = []
            regexes: List[Any] = []
            for tok in split_ctc_id_specs(spec_str):
                pat = _extract_ctc_regex_pattern(tok)
                if pat is not None:
                    rx = _compile_ctc_regex(pat)
                    if rx is not None:
                        regexes.append(rx)
                else:
                    tl = tok.lower()
                    if tl:
                        lit_lows.append(tl)
                        if tl.isdigit():
                            digit_nos.append(tl.lstrip("0"))
            ctc_matchers.append((tuple(lit_lows), tuple(digit_nos), tuple(regexes), tuple(spec_els)))

        # Build inverted token index for ctc_rules elements so non-CTC packets skip
        # O(N_ctc) scans and dispatch in O(len(active_tokens))
        ctc_by_token: Dict[str, List[BaseElement]] = {}
        ctc_fallback_rules: List[BaseElement] = []
        for el in ctc_rules_els:
            rstr = str(getattr(el, "ctc_rules", "") or "").strip()
            if not rstr:
                continue
            try:
                p_prog, o_prog = _compile_ctc_rule_bundle(rstr, 128, None)
            except Exception:
                p_prog, o_prog = None, None
            triggers: Optional[Set[str]] = set()
            if p_prog is None and o_prog is None:
                triggers = None
            else:
                for sub_prog in (p_prog, o_prog):
                    if sub_prog is None:
                        continue
                    sub_trigs = _collect_ctc_required_tokens(sub_prog[0])
                    if sub_trigs is None:
                        triggers = None
                        break
                    triggers.update(sub_trigs)
            if triggers is None:
                ctc_fallback_rules.append(el)
            else:
                for trig in triggers:
                    if trig:
                        ctc_by_token.setdefault(trig, []).append(el)

        idx = {
            "ver": ver,
            "by_wiu": by_wiu,
            "crossing": crossing_els,
            "base_dt": base_dt_els,
            "tracks": tracks_els,
            "track_turnouts": track_turnouts_els,
            "signals": signals_els,
            "ctc_rules": ctc_rules_els,
            "ctc_no_id_rules": ctc_no_id_rules_els,
            "ctc_any": ctc_any_els,
            "ctc_matchers": ctc_matchers,
            "ctc_lookup_cache": {},
            "ctc_by_token": ctc_by_token,
            "ctc_fallback_rules": ctc_fallback_rules,
            "by_id_lower": by_id_lower,
            "dynamic_sig_els": dynamic_sig_els,
            "rssi_els": rssi_els,
            "static_wiu_ids": static_wiu_ids,
            "static_ctc_specs": static_ctc_specs,
            "static_wiu_names": self.get_all_layout_wiu_names(),
        }
        self._dispatch_index = idx
        return idx

    @staticmethod
    def _lookup_ctc_for_pid(idx: dict, pid: str) -> Tuple[BaseElement, ...]:
        """Returns cached tuple of elements matching a packet CTC/MCP ID string."""
        cache = idx["ctc_lookup_cache"]
        cached = cache.get(pid)
        if cached is not None:
            return cached
        if len(cache) >= 4096:
            cache.clear()
        pkt_low = pid.lower()
        pkt_is_digit = pkt_low.isdigit()
        pkt_no0 = pkt_low.lstrip("0") if pkt_is_digit else ""
        matched: List[BaseElement] = []
        seen_ids: Set[int] = set()
        for lit_lows, digit_nos, regexes, spec_els in idx["ctc_matchers"]:
            hit = False
            for tl in lit_lows:
                if tl in pkt_low:
                    hit = True
                    break
            if not hit and pkt_is_digit and digit_nos:
                for dn in digit_nos:
                    if dn == pkt_no0:
                        hit = True
                        break
            if not hit and regexes:
                for rx in regexes:
                    if rx.search(pid) is not None:
                        hit = True
                        break
            if hit:
                for el in spec_els:
                    oid = id(el)
                    if oid not in seen_ids:
                        seen_ids.add(oid)
                        matched.append(el)
        res = tuple(matched)
        cache[pid] = res
        return res

    def _dispatch_packet_to_elements(self, pkt: dict, catch_exceptions: bool = False):
        """Indexed O(1) packet dispatch across layout elements preserving exact match rules."""
        idx = self._get_dispatch_index()
        if str(pkt.get("protocol") or "").strip().lower() in ("bell", "dtmf"):
            for el in idx["crossing"]:
                if catch_exceptions:
                    try:
                        el.process_packet(pkt, self)
                    except Exception:
                        pass
                else:
                    el.process_packet(pkt, self)
            return

        node_id = pkt.get("_node_id_")
        pkt_ctc = pkt.get("_ctc_id_") or pkt.get("ctc_id")
        pkt_mcp = pkt.get("mcp_addr")
        pkt_ctc_ids: List[str] = []
        for raw_cid in (pkt.get("_ctc_id_"), pkt.get("ctc_id"), pkt_mcp):
            if raw_cid is not None:
                s_cid = str(raw_cid).strip()
                if s_cid and s_cid not in pkt_ctc_ids:
                    pkt_ctc_ids.append(s_cid)
        has_pkt_ctc = bool(pkt_ctc or pkt.get("_ctc_rules_") is not None)

        src_id = pkt.get("_src_Id_")
        if src_id is None:
            src_id = pkt.get("_src_id_")
        if src_id is None:
            src_id = pkt.get("src_id")
        if src_id is None:
            src_id = pkt.get("_srcid_")
        if src_id is None:
            src_id = pkt.get("_src_id")
        if isinstance(src_id, str) and not src_id.strip():
            src_id = None
        if src_id is None:
            for k, v in pkt.items():
                if isinstance(k, str) and "src" in k.lower() and k.strip().lower() in ("_src_id_", "_src_id", "src_id", "_srcid_"):
                    if v not in (None, ""):
                        src_id = v
                        break

        by_wiu = idx["by_wiu"]
        wiu_hits = by_wiu.get(self._norm_dispatch_id(node_id)) if node_id is not None else None
        src_hits = by_wiu.get(self._norm_dispatch_id(src_id)) if src_id is not None else None
        base_dt = idx["base_dt"]

        # Fast path when only one small bucket applies (most PTC WIU beacons)
        non_empty = []
        if wiu_hits:
            non_empty.append(wiu_hits)
        if src_hits and src_hits is not wiu_hits:
            non_empty.append(src_hits)
        if base_dt:
            non_empty.append(base_dt)

        prev_tls = getattr(_CTC_PKT_TLS, "entry", None)
        _CTC_PKT_TLS.entry = [pkt, None, None]
        try:
            if pkt_ctc_ids:
                for pid in pkt_ctc_ids:
                    c_hits = self._lookup_ctc_for_pid(idx, pid)
                    if c_hits:
                        non_empty.append(c_hits)
                if idx["ctc_no_id_rules"]:
                    non_empty.append(idx["ctc_no_id_rules"])
                if has_pkt_ctc and pkt_ctc:
                    id_hits = idx["by_id_lower"].get(str(pkt_ctc).strip().lower())
                    if id_hits:
                        non_empty.append(id_hits)
            elif idx["ctc_rules"]:
                ctc_int_val, _ = BaseElement._extract_ctc_rules_int_and_width(pkt)
                if ctc_int_val is None:
                    fb_rules = idx.get("ctc_fallback_rules")
                    if fb_rules:
                        non_empty.append(fb_rules)
                    ctc_tok_map = idx.get("ctc_by_token")
                    if ctc_tok_map:
                        active_toks = BaseElement._extract_ctc_tokens(pkt)
                        for tok in active_toks:
                            t_hits = ctc_tok_map.get(tok)
                            if t_hits:
                                non_empty.append(t_hits)

            if not non_empty:
                return
            if len(non_empty) == 1:
                targets = non_empty[0]
            else:
                seen = set()
                targets = []
                for bucket in non_empty:
                    for el in bucket:
                        eid = id(el)
                        if eid not in seen:
                            seen.add(eid)
                            targets.append(el)

            for el in targets:
                if catch_exceptions:
                    try:
                        el.process_packet(pkt, self)
                    except Exception:
                        pass
                else:
                    el.process_packet(pkt, self)
        finally:
            _CTC_PKT_TLS.entry = prev_tls

    def apply_cached_packets(self):
        """Replay cached packets to populate last WIU packets, address table, scroller, elements, and system logic."""
        for pkt in self.packet_cache:
            if not isinstance(pkt, dict):
                continue
            if not pkt.get("is_valid", True):
                if "raw_hex" in pkt:
                    self.scroller.add_invalid_packet(
                        pkt.get("raw_hex"),
                        meta={"rssi": pkt.get("rssi", -75.0), "channel": pkt.get("channel", 0)}
                    )
                continue

            if hasattr(self, "emp_panel") and self.emp_panel is not None:
                self.emp_panel.handle_parsed_packet(pkt, now=pkt.get("timestamp"))

            if pkt.get("is_locomotive", False):
                if str(pkt.get("_loco_") or pkt.get("loco_id") or "").strip():
                    if not pkt.get("_hide_scroller_"):
                        self.scroller.add_packet(pkt)
                    self.train_scroller.check_packet(pkt)
                continue

            wiu_node_id = pkt.get("_node_id_")
            in_research_r = bool(getattr(self, "research_mode", False))
            if wiu_node_id is not None:
                try:
                    wiu_id_int = int(wiu_node_id)
                    self.last_packets_by_wiu[wiu_id_int] = pkt
                    if in_research_r:
                        self._record_wiu_packet_history(pkt, wiu_id_int)
                except (ValueError, TypeError):
                    pass
            raw_ctc_id = pkt.get("_ctc_id_") or pkt.get("ctc_id") or pkt.get("mcp_addr")
            if raw_ctc_id is not None and str(raw_ctc_id).strip():
                cid_r = str(raw_ctc_id).strip()
                if in_research_r:
                    self._record_ctc_packet_history(pkt, cid_r)
                else:
                    cid_rk = cid_r.lower()
                    self.last_packets_by_ctc[cid_rk] = pkt
                    self.last_packets_by_ctc_kc[(cid_rk, extract_packet_kc(pkt) or "?")] = pkt

            self.address_table.check_and_update_sequence(pkt, self.rrdata)
            self.scroller.add_packet(pkt)
            self.train_scroller.check_packet(pkt)
            self._dispatch_packet_to_elements(pkt, catch_exceptions=True)

        if self.packet_cache:
            last_pkt = self.packet_cache[-1]
            ts = last_pkt.get("timestamp", time.time())
            self._evaluate_system_logic(ts)
            self._last_transmitted_signature = self._compute_logical_signature()

    def save_packet_history(self, filepath: Optional[str] = None) -> str:
        """Command to save the current packet cache history to a file.
        If filepath is None or empty, generates a timestamped file associated with
        the current layout in self.config_dir.
        Returns the absolute filepath written.
        """
        if not filepath:
            safe_name = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', os.path.basename(self.layout_filename or "layout"))
            timestamp_str = time.strftime("%Y%m%d_%H%M%S")
            filename = f"packet_history_{safe_name}_{timestamp_str}.json"
            filepath = os.path.join(self.config_dir or os.getcwd(), filename)

        abs_path = os.path.abspath(filepath)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)

        cache_list = [_make_json_serializable(p) for p in self.packet_cache]
        payload = {
            "version": self.version,
            "layout_filename": self.layout_filename,
            "layout_filepath": os.path.abspath(self.layout_filepath) if self.layout_filepath else "",
            "saved_at": time.time(),
            "saved_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "packet_cache_size": self.packet_cache_size,
            "packet_count": len(cache_list),
            "packets": cache_list,
        }

        with open(abs_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

        return abs_path

    def toggle_raw_packet_logging(self, enabled: Optional[bool] = None, filepath: Optional[str] = None) -> bool:
        """Command to toggle or set raw packet logging on/off (default off).
        When enabled, raw hex strings of incoming packets with channels and signal strengths
        are saved to a temporary log file independent of history or current layout.
        """
        if filepath:
            self.raw_log_filepath = filepath
        if enabled is not None:
            self.raw_packet_logging = bool(enabled)
        else:
            self.raw_packet_logging = not self.raw_packet_logging
        return self.raw_packet_logging

    def _should_save_packet(self, packet: Any) -> bool:
        """Check if packet contains an active '_save_' element in its dictionary."""
        if not isinstance(packet, dict) or "_save_" not in packet:
            return False
        val = packet.get("_save_")
        if val in (False, None, 0, "0", "false", "False", "no", "None"):
            return False
        return bool(val)

    def _extract_packet_datetime_digits(self, packet: dict) -> str:
        """Extract date/time state from packet fields or timestamp as a string of
        digits running together without any punctuation (e.g. YYYYMMDDHHMMSS).
        """
        # 1. Check if packet contains date/time components (e.g. from PTC Date/Time packet)
        year_val = packet.get("year2", packet.get("year", packet.get("yr")))
        mon_val = packet.get("mon", packet.get("month", packet.get("mo")))
        day_val = packet.get("day")
        hh_val = packet.get("hh", packet.get("hour", packet.get("hr")))
        mm_val = packet.get("mm", packet.get("minute", packet.get("min")))
        ss_val = packet.get("ss", packet.get("second", packet.get("sec")))

        if all(v is not None for v in (year_val, mon_val, day_val, hh_val, mm_val, ss_val)):
            try:
                y = int(year_val)
                if y < 100:
                    y += 2000
                m = int(mon_val)
                d = int(day_val)
                h = int(hh_val)
                mi = int(mm_val)
                s = int(ss_val)
                dt_obj = datetime.datetime(y, m, d, h, mi, s)
                return dt_obj.strftime("%Y%m%d%H%M%S")
            except Exception:
                pass

        # 2. Check if packet has explicit numeric timestamp (e.g. float or int epoch seconds)
        ts = packet.get("timestamp")
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                dt_obj = datetime.datetime.fromtimestamp(float(ts))
                return dt_obj.strftime("%Y%m%d%H%M%S")
            except Exception:
                pass

        # 3. Check for datetime string or time field containing digits
        for key in ("datetime", "date_time", "time", "date"):
            val = packet.get(key)
            if isinstance(val, str):
                digits_only = "".join(c for c in val if c.isdigit())
                if len(digits_only) >= 12:
                    return digits_only[:14]

        # 4. Fallback to current datetime
        return datetime.datetime.now().strftime("%Y%m%d%H%M%S")

    def save_saved_packet(
        self,
        packet: dict,
        raw_hex: Optional[str] = None,
        extension: Optional[str] = None,
    ) -> Optional[str]:
        """Save a decoded packet containing an element '_save_' in its dictionary
        to temporary storage (self.saved_packets_dir).
        Filename format has date/time state with all digits running together without punctuation.
        Ensures raw_hex string is included in the saved file.
        Saves one packet per file.
        Returns the absolute filepath written, or None if packet is not saved.
        """
        if not self._should_save_packet(packet):
            return None

        # Ensure raw_hex is included in the saved packet dictionary
        pkt_to_save = dict(packet)
        if raw_hex:
            pkt_to_save["raw_hex"] = raw_hex
            pkt_to_save.setdefault("_raw_hex_", raw_hex)
        elif not pkt_to_save.get("raw_hex"):
            rh = (
                pkt_to_save.get("_raw_hex_")
                or pkt_to_save.get("hex")
                or getattr(self, "last_raw_hex", "")
            )
            pkt_to_save["raw_hex"] = rh
            pkt_to_save.setdefault("_raw_hex_", rh)

        digits = self._extract_packet_datetime_digits(pkt_to_save)
        target_dir = getattr(self, "saved_packets_dir", tempfile.gettempdir())
        try:
            os.makedirs(target_dir, exist_ok=True)
        except Exception:
            pass

        ext = extension if extension is not None else getattr(self, "saved_packet_extension", "")

        # Format filename: all digits running together without any punctuation
        filename = f"{digits}{ext}"
        filepath = os.path.join(target_dir, filename)

        # Ensure one packet per file by resolving any name collisions with incrementing digits
        counter = 1
        while os.path.exists(filepath):
            filename = f"{digits}{counter:02d}{ext}"
            filepath = os.path.join(target_dir, filename)
            counter += 1

        try:
            serializable = _make_json_serializable(pkt_to_save)
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(serializable, f, indent=2)

            self.last_saved_packet_file = filepath
            self.saved_packets_count = getattr(self, "saved_packets_count", 0) + 1
            if not hasattr(self, "saved_packets_files") or not isinstance(self.saved_packets_files, list):
                self.saved_packets_files = []
            self.saved_packets_files.append(filepath)
            if len(self.saved_packets_files) > 250:
                del self.saved_packets_files[:-250]
            return filepath
        except Exception as exc:
            self._engine_log("WARN", f"Failed saving packet with _save_ to {filepath}: {exc}")
            return None

    # Aliases for saving history command
    save_history = save_packet_history
    export_packet_history = save_packet_history

    def _on_process_exit(self):
        """Automatically save packet cache to temporary storage when process exits."""
        try:
            if getattr(self, "save_packet_cache_enabled", True):
                self.save_packet_cache_to_temp()
        except Exception:
            pass

    def stop_layout_server(self):
        self._server_running = False
        box = getattr(self, "_server_state_box", None)
        if isinstance(box, list) and len(box) >= 2:
            box[0] = False
            box[1] = None
        with self._tcp_stream_lock:
            for s in self._tcp_stream_clients:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
            self._tcp_stream_clients.clear()
            if hasattr(self, "_tcp_bin_clients"):
                self._tcp_bin_clients.clear()
        srv = getattr(self, "_server_socket", None)
        if srv is not None:
            try:
                srv.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                srv.close()
            except OSError:
                pass
            self._server_socket = None
        th = getattr(self, "_server_thread", None)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=0.5)

    def shutdown(self):
        """Gracefully stop engine services and persist packet cache to layout's temporary storage."""
        self._running = False
        if hasattr(self, "_flush_id_names_async"):
            try:
                self._flush_id_names_async(sync=True)
            except Exception:
                pass
        if getattr(self, "save_packet_cache_enabled", True):
            self.save_packet_cache_to_temp()
        cb = getattr(self, "_atexit_cb", None)
        if cb is not None:
            try:
                atexit.unregister(cb)
            except Exception:
                pass
            self._atexit_cb = None
        self.stop_layout_server()
        try:
            self.sock.close()
        except OSError:
            pass

    stop = shutdown
    close = shutdown

    def _get_inference_debug_payload(self) -> dict:
        if not getattr(self, "enable_why", False):
            return {"enabled": False, "seq": 0, "audit": [], "masts": {}, "tentative": []}
        ts_obj = getattr(self, "train_scroller", None)
        if ts_obj is None:
            return {"enabled": True, "seq": 0, "audit": [], "masts": {}, "tentative": []}
        seq = int(getattr(ts_obj, "_inference_seq", 0) or 0)
        trains_snap = ts_obj.get_trains_snapshot() if hasattr(ts_obj, "get_trains_snapshot") else {}
        tent_key = tuple(
            (
                r.get("train_key"),
                r.get("status"),
                r.get("current_signal_id"),
                r.get("current_element_id"),
                r.get("expected_signal_id"),
                bool(r.get("is_dimmed", False)),
            )
            for r in trains_snap.values()
            if not r.get("is_rf_train") and not r.get("is_observed") and r.get("status") in ("Potential", "Inferred", "Confirmed")
        )
        cache_key = (seq, tent_key)
        cached = getattr(self, "_cached_inf_debug_payload", None)
        if isinstance(cached, tuple) and cached[0] == cache_key:
            return cached[1]
        tent_list = [
            {
                "train_key": r.get("train_key", ""),
                "status": r.get("status", ""),
                "direction": r.get("direction", ""),
                "current_signal_id": r.get("current_signal_id", ""),
                "current_element_id": r.get("current_element_id", ""),
                "expected_signal_id": r.get("expected_signal_id"),
                "downstream_signals": list(r.get("downstream_signals") or ())[:4],
                "skipped_signals": list(r.get("_skipped_signals") or ())[:4],
                "is_dimmed": bool(r.get("is_dimmed", False)),
                "speed_mph": r.get("speed_mph"),
                "last_drop_reason": str(r.get("_last_drop_reason", "") or ""),
            }
            for r in trains_snap.values()
            if not r.get("is_rf_train") and not r.get("is_observed") and r.get("status") in ("Potential", "Inferred", "Confirmed")
        ]
        masts_out = {}
        for msid, mrec in (getattr(ts_obj, "mast_diagnostics", None) or {}).items():
            masts_out[msid] = {
                "last_ts": mrec.get("last_ts"),
                "last_time_str": mrec.get("last_time_str", ""),
                "outcome": mrec.get("outcome", ""),
                "reason_code": mrec.get("reason_code", ""),
                "summary": mrec.get("summary", ""),
                "train_key": mrec.get("train_key", ""),
                "history": [dict(h) for h in (mrec.get("history") or ())[-4:]],
            }
        payload = {
            "enabled": True,
            "seq": seq,
            "audit": ts_obj.get_inference_audit_snapshot(limit=50) if hasattr(ts_obj, "get_inference_audit_snapshot") else [],
            "masts": masts_out,
            "tentative": tent_list,
        }
        self._cached_inf_debug_payload = (cache_key, payload)
        return payload

    def get_render_state(self) -> dict:
        self._sync_system_panels_from_elements()
        now_ts = time.time()
        addr_table_state = None
        if getattr(self, "address_table_enabled", False):
            idx = self._get_dispatch_index()
            element_avg_rssi = {}
            for wid_key, el in idx["rssi_els"]:
                avg_r = getattr(el, "rssi_avg", None)
                if avg_r is not None:
                    element_avg_rssi[wid_key] = avg_r
            addr_table_state = self.address_table.to_state_dict(
                idx["static_wiu_ids"],
                self.rrdata,
                layout_wiu_names=idx["static_wiu_names"],
                element_avg_rssi=element_avg_rssi,
                layout_ctc_specs=idx["static_ctc_specs"],
            )

        res_mode = bool(getattr(self, "research_mode", False))
        _has_sl = hasattr(self, "special_loco_tracker")
        _sl_enabled = bool(_has_sl and self.special_loco_tracker.enabled)
        _sl_panel_on = bool(_has_sl and getattr(self, "special_locos_panel_enabled", False))
        _sl_state = self.special_loco_tracker.to_state_dict(now=now_ts) if (_sl_enabled or _sl_panel_on) else None
        _sl_panel_state = (dict(_sl_state) if (_sl_enabled and _sl_state is not None) else _sl_state) if _sl_panel_on else None
        return {
            "version": self.version,
            "_layout_epoch": max(0, int(getattr(self, "_layout_bindings_ver", 0) or 0)) & 0xFFFFFFFF,
            "layout_filename": self.layout_filename,
            "thanks_text": self.thanks_text,
            "rrdata": self.rrdata,
            "timestamp": now_ts,
            "tx_frames": self.transmitted_frames_count,
            "suppressed_frames": self.suppressed_frames_count,
            "dedup_ttl": getattr(self, "dedup_ttl", 0.4),
            "packet_cache_count": len(self.packet_cache),
            "packet_cache_size": self.packet_cache_size,
            "last_raw_hex": getattr(self, "last_raw_hex", ""),
            "raw_packet_logging": getattr(self, "raw_packet_logging", False),
            "raw_log_filepath": getattr(self, "raw_log_filepath", ""),
            "raw_log_count": getattr(self, "raw_log_count", 0),
            "saved_packets_count": getattr(self, "saved_packets_count", 0),
            "last_saved_packet_file": getattr(self, "last_saved_packet_file", None),
            "collisions": list(self.active_collisions),
            "elements": {eid: el.to_state_dict() for eid, el in self.elements.items()},
            "packet_scroller": self.scroller.to_state_dict() if getattr(self, "scroller_enabled", False) else None,
            "address_table": addr_table_state,
            "train_scroller": self.train_scroller.to_state_dict(now=now_ts) if getattr(self, "train_scroller_enabled", False) else None,
            "chat": self.chat_panel.to_state_dict(active_identity=self.get_active_chat_identity()) if (getattr(self, "chat_enabled", False) or len(self.chat_panel.messages) > 0) else None,
            "emp_panel": self.emp_panel.to_state_dict(now=now_ts) if getattr(self, "emp_panel_enabled", False) else None,
            "special_locos": _sl_state if _sl_enabled else None,
            "special_locos_panel": _sl_panel_state,
            "chat_identity": self.get_active_chat_identity(),
            "research_mode": res_mode,
            "ctc_packet_history": self._export_ctc_packet_history_for_state() if res_mode else {},
            "wiu_research": self._export_wiu_research_for_state() if res_mode else {},
            "inference_debug": self._get_inference_debug_payload(),
        }

    @staticmethod
    def _compress_payload(
        raw_bytes: bytes,
        raw_magic: bytes,
        zlib_magic: bytes,
        lz4_magic: bytes,
        min_compress_len: int = 0,
    ) -> Tuple[bytes, bytes]:
        if min_compress_len > 0 and len(raw_bytes) < min_compress_len:
            return raw_bytes, raw_magic
        if lz4_frame is not None:
            return lz4_frame.compress(raw_bytes), lz4_magic
        return zlib.compress(raw_bytes, level=1), zlib_magic

    @classmethod
    def _build_bin_delta_frame(cls, prev_state: dict, state: dict) -> bytes:
        epoch = max(0, int(state.get("_layout_epoch", 0) or 0)) & 0xFFFFFFFF
        prev_epoch = max(0, int(prev_state.get("_layout_epoch", 0) or 0)) & 0xFFFFFFFF
        if epoch != prev_epoch:
            raw_json = json.dumps(state, separators=(",", ":")).encode("utf-8")
            comp, magic = cls._compress_payload(raw_json, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_LZ4)
            return struct.pack("!I4s", len(comp), magic) + comp

        flags = (1 if state.get("raw_packet_logging", False) else 0) | (2 if state.get("research_mode", False) else 0)
        hdr = DELTA_HDR_STRUCT.pack(
            epoch,
            float(state.get("timestamp", 0.0) or 0.0),
            max(0, int(state.get("tx_frames", 0) or 0)) & 0xFFFFFFFF,
            max(0, int(state.get("suppressed_frames", 0) or 0)) & 0xFFFFFFFF,
            float(state.get("dedup_ttl", 0.4) or 0.0),
            max(0, int(state.get("packet_cache_count", 0) or 0)) & 0xFFFFFFFF,
            max(0, int(state.get("packet_cache_size", 0) or 0)) & 0xFFFFFFFF,
            max(0, int(state.get("raw_log_count", 0) or 0)) & 0xFFFFFFFF,
            max(0, int(state.get("saved_packets_count", 0) or 0)) & 0xFFFFFFFF,
            flags,
        )

        tail: Dict[str, Any] = {}
        prev_elems = prev_state.get("elements") or {}
        cur_elems = state.get("elements") or {}
        del_eids = [eid for eid in prev_elems if eid not in cur_elems]
        set_elems = {
            eid: val
            for eid, val in cur_elems.items()
            if eid not in prev_elems or prev_elems[eid] != val
        }
        if del_eids:
            tail["elements_del"] = del_eids
        if set_elems:
            tail["elements_set"] = set_elems

        del_keys = [
            k for k in prev_state
            if k not in DELTA_FIXED_KEYS and k != "elements" and k not in state
        ]
        if del_keys:
            tail["_del_keys"] = del_keys

        for k, v in state.items():
            if k in DELTA_FIXED_KEYS or k == "elements":
                continue
            if k not in prev_state or prev_state[k] != v:
                tail[k] = v

        payload = hdr + json.dumps(tail, separators=(",", ":")).encode("utf-8") if tail else hdr
        comp, magic = cls._compress_payload(
            payload, CHUNK_MAGIC_DELTA_RAW, CHUNK_MAGIC_DELTA_ZLIB, CHUNK_MAGIC_DELTA_LZ4, min_compress_len=256
        )
        return struct.pack("!I4s", len(comp), magic) + comp

    def broadcast_state(self, state: dict):
        if "_layout_epoch" not in state:
            state["_layout_epoch"] = max(0, int(getattr(self, "_layout_bindings_ver", 0) or 0)) & 0xFFFFFFFF

        has_udp = int(getattr(self, "mcast_port", 0) or 0) > 0
        need_legacy_json = has_udp
        compressed = None
        magic = None

        # 1. Stream over persistent TCP state stream to connected remote/local viewers (zero latency, zero packet loss, bypasses firewalls/Wi-Fi multicast drop)
        with self._tcp_stream_lock:
            if self._tcp_stream_clients:
                bin_map = getattr(self, "_tcp_bin_clients", None)
                legacy_clients = []
                bin_clients = []
                for client_sock in self._tcp_stream_clients:
                    if bin_map is not None and client_sock in bin_map:
                        bin_clients.append((client_sock, bin_map[client_sock]))
                    else:
                        legacy_clients.append(client_sock)

                dead = []
                if bin_clients:
                    delta_frame_cache: Dict[int, bytes] = {}
                    for client_sock, prev_st in bin_clients:
                        if prev_st is None:
                            if compressed is None:
                                raw_json = json.dumps(state, separators=(",", ":")).encode("utf-8")
                                compressed, magic = self._compress_payload(
                                    raw_json, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_LZ4
                                )
                            frame = struct.pack("!I4s", len(compressed), magic) + compressed
                        else:
                            pid = id(prev_st)
                            frame = delta_frame_cache.get(pid)
                            if frame is None:
                                frame = self._build_bin_delta_frame(prev_st, state)
                                delta_frame_cache[pid] = frame
                        try:
                            client_sock.settimeout(0.05)
                            client_sock.sendall(frame)
                            if bin_map is not None:
                                bin_map[client_sock] = state
                        except Exception:
                            dead.append(client_sock)

                if legacy_clients:
                    need_legacy_json = True
                    if compressed is None:
                        raw_json = json.dumps(state, separators=(",", ":")).encode("utf-8")
                        compressed, magic = self._compress_payload(
                            raw_json, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_LZ4
                        )
                    tcp_frame = struct.pack("!I4s", len(compressed), magic) + compressed
                    for client_sock in legacy_clients:
                        try:
                            client_sock.settimeout(0.05)
                            client_sock.sendall(tcp_frame)
                        except Exception:
                            dead.append(client_sock)

                for d in dead:
                    if d in self._tcp_stream_clients:
                        self._tcp_stream_clients.remove(d)
                    if bin_map is not None and d in bin_map:
                        del bin_map[d]
                    try:
                        d.close()
                    except Exception:
                        pass

        if not has_udp:
            return

        if compressed is None:
            raw_json = json.dumps(state, separators=(",", ":")).encode("utf-8")
            compressed, magic = self._compress_payload(
                raw_json, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_ZLIB, CHUNK_MAGIC_LZ4
            )

        self._mcast_transfer_id = (self._mcast_transfer_id + 1) & 0xFFFFFFFF
        transfer_id = self._mcast_transfer_id
        total_len = len(compressed)

        # Break payload into chunks if exceeding MAX_UDP_CHUNK_SIZE
        if total_len <= MAX_UDP_CHUNK_SIZE:
            header = struct.pack(CHUNK_HEADER_FMT, magic, transfer_id, total_len, 0, 1)
            datagrams = [header + compressed]
        else:
            total_chunks = (total_len + MAX_UDP_CHUNK_SIZE - 1) // MAX_UDP_CHUNK_SIZE
            datagrams = []
            for idx in range(total_chunks):
                chunk_slice = compressed[idx * MAX_UDP_CHUNK_SIZE : (idx + 1) * MAX_UDP_CHUNK_SIZE]
                header = struct.pack(CHUNK_HEADER_FMT, magic, transfer_id, total_len, idx, total_chunks)
                datagrams.append(header + chunk_slice)

        if int(getattr(self, "mcast_port", 0) or 0) <= 0:
            return

        now = time.time()
        with self._clients_lock:
            stale = [ip for ip, ts in self._client_subscribers.items() if now - ts > 900.0]
            for ip in stale:
                del self._client_subscribers[ip]
            active_clients = set(self._client_subscribers.keys())
        active_clients.update(self.unicast_clients)
        active_clients.discard("127.0.0.1")
        active_clients.discard("localhost")

        egress_ifs = [ip for ip in self.get_egress_interfaces() if not ip.startswith("169.254.")]

        sock_lock = getattr(self, "_sock_lock", None)
        if sock_lock is None:
            self._sock_lock = threading.Lock()
            sock_lock = self._sock_lock

        with sock_lock:
            if not getattr(self, "sock", None):
                return
            try:
                self.sock.setblocking(False)
            except OSError:
                pass

            # 1. Multicast out each physical / active network interface
            if egress_ifs:
                for if_ip in egress_ifs:
                    try:
                        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(if_ip))
                        for dgram in datagrams:
                            self.sock.sendto(dgram, (self.mcast_group, self.mcast_port))
                    except (OSError, BlockingIOError):
                        pass
            else:
                # Fall back to default route if no physical egress interfaces discovered
                for dgram in datagrams:
                    try:
                        self.sock.sendto(dgram, (self.mcast_group, self.mcast_port))
                    except (OSError, BlockingIOError):
                        pass

            # 2. Always deliver to localhost loopback if mcast group is not loopback
            if self.mcast_group not in ("127.0.0.1", "localhost"):
                for dgram in datagrams:
                    try:
                        self.sock.sendto(dgram, ("127.0.0.1", self.mcast_port))
                    except (OSError, BlockingIOError):
                        pass

            # 3. Direct unicast to registered / configured remote Viewers
            for client_ip in active_clients:
                for dgram in datagrams:
                    try:
                        self.sock.sendto(dgram, (client_ip, self.mcast_port))
                    except (OSError, BlockingIOError):
                        pass


def _console_command_loop(engine: "DispatcherEngine"):
    print("Console command loop active: Type 'save [filepath]' to save packet history, 'status' for cache info, 'quit' to exit.")
    while getattr(engine, "_running", False):
        try:
            line = sys.stdin.readline()
            if not line:
                break
            cmd = line.strip()
            if not cmd:
                continue
            parts = cmd.split(maxsplit=1)
            action = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else None

            if action in ("delete", "del", "remove", "kill"):
                if arg:
                    res = engine.delete_train(arg)
                    print(f"[OK] Delete train: {res}")
                else:
                    print("[WARN] Usage: delete <train_key>")
            elif action in ("assign", "train", "assign_train"):
                if arg:
                    parts_sub = arg.split(maxsplit=2)
                    tkey = parts_sub[0]
                    aid = parts_sub[1] if len(parts_sub) > 1 else None
                    aname = parts_sub[2] if len(parts_sub) > 2 else None
                    res = engine.assign_train_info({"train_key": tkey, "assigned_id": aid, "assigned_name": aname})
                    print(f"[OK] Assigned train info: {res}")
            elif action in ("save", "save_history", "save_packet_history", "history"):
                out_path = engine.save_packet_history(arg)
                print(f"[OK] Saved {len(engine.packet_cache)} cached packets to '{out_path}'.")
            elif action in ("log", "raw_log", "toggle_log", "raw_logging"):
                toggled = engine.toggle_raw_packet_logging()
                st = "ENABLED" if toggled else "DISABLED"
                print(f"[OK] Raw packet logging {st} -> '{engine.raw_log_filepath}' (logged {engine.raw_log_count} pkts).")
            elif action in ("status", "cache", "info"):
                log_st = "ON" if engine.raw_packet_logging else "OFF"
                print(f"[INFO] Layout: '{engine.layout_filename}' | Cached: {len(engine.packet_cache)}/{engine.packet_cache_size} pkts | Dedup TTL: {engine.dedup_ttl:.2f}s | RawLog: {log_st} ({engine.raw_log_count} pkts) | Temp Cache: '{engine.get_layout_temp_cache_path()}'")
            elif action in ("dedup", "dup", "ttl", "set_dedup"):
                if arg:
                    try:
                        new_ttl = max(0.0, float(arg))
                        engine.set_dedup_ttl(new_ttl)
                        print(f"[OK] Dedup window TTL set to {new_ttl:.2f}s.")
                    except ValueError:
                        print(f"[ERROR] Invalid TTL '{arg}': must be a number in seconds.")
                else:
                    print(f"[INFO] Current Dedup Window TTL: {engine.dedup_ttl:.2f}s (use 'dedup <sec>' to change).")
            elif action in ("quit", "exit", "q"):
                engine.shutdown()
                break
            elif action in ("reload", "r"):
                msg = engine.reload_all_lookups()
                print(f"[OK] Reloaded: {msg}")
            elif action in ("help", "?"):
                print("Commands: dedup [sec] | save [filepath] | status | reload | quit")
            else:
                print(f"Unknown command: '{cmd}'. Type 'help' for available commands.")
        except Exception:
            break


def main():
    ap = argparse.ArgumentParser(
        description=f"Railroad Dispatcher Logic Engine ({VERSION})",
        epilog=FIREWALL_HELP_NOTICE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--layout", default="complex_layout.json", help="Layout JSON file to load and serve")
    ap.add_argument("--config", default=None, help="Optional host configuration JSON file")
    ap.add_argument("--mcast-group", default="224.1.1.1", help="Multicast IP group")
    ap.add_argument("--mcast-port", type=int, default=5007, help="Multicast UDP port")
    ap.add_argument("--layout-port", type=int, default=5008, help="TCP port to serve layout to remote renderers")
    ap.add_argument("--packet-cache-size", type=int, default=None, help="RAM packet cache size (default: 1000 or config)")
    ap.add_argument("--dedup-ttl", "--dedup-window", "--dedup-sec", dest="dedup_ttl", type=float, default=0.4, help="Duplicate packet deduplication TTL in seconds (default: 0.4s)")
    ap.add_argument("--client", "--unicast-client", dest="unicast_clients", action="append", default=[], help="Remote Viewer IP to stream state updates via unicast UDP (can specify multiple times)")
    args = ap.parse_args()

    cfg = {}
    if args.config and os.path.exists(args.config):
        with open(args.config, "r", encoding="utf-8") as f: cfg = json.load(f)
        cfg["config_path"] = args.config

    engine = DispatcherEngine(
        config=cfg,
        layout_filepath=args.layout,
        mcast_group=args.mcast_group,
        mcast_port=args.mcast_port,
        layout_server_port=args.layout_port,
        packet_cache_size=args.packet_cache_size,
        dedup_ttl=args.dedup_ttl,
        unicast_clients=args.unicast_clients,
    )
    print(f"[{VERSION}] DispatcherEngine serving layout '{engine.layout_filename}' on TCP port {engine.layout_server_port} and Multicast {engine.mcast_group}:{engine.mcast_port}.")
    print(f"[{VERSION}] RAM packet cache: {len(engine.packet_cache)}/{engine.packet_cache_size} packets. Temp storage: '{engine.get_layout_temp_cache_path()}'.")

    if sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        cmd_th = threading.Thread(target=_console_command_loop, args=(engine,), daemon=True)
        cmd_th.start()

    try:
        while engine._running:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nDispatcherEngine stopping...")
    finally:
        engine.shutdown()
        print("DispatcherEngine stopped.")

if __name__ == "__main__":
    main()
