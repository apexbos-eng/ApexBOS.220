# -*- coding: utf-8 -*-
"""
emp_panel.py - Clean-Room Edge Message Protocol (EMP) Reassembler, Privacy Masker & Panel State Tracker.

Copyright (c) 2026 AB. Licensed under the MIT License.

Python 3.6+ compatible, zero third-party dependencies.
Tracks Class D (0x7* / 0x5*) EMP conversations decoded declaratively by
parse_packets.py (`config/emp_rules.json` / `config/x70_rules.json`), keyed by
source/destination address pair rather than simple log scrolling.

Maintains RSSI averages, configurable color alert tiers (RED / CYAN / BLUE),
fade-out timers, strict privacy masking for PRIVATE EMP messages and crew/employee
names, multi-fragment (seq > 0) reassembly, and Locomotive Train Board enrichment.
"""

import json
import math
import os
import re
import struct
import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


# ---------------------------------------------------------------------------
# Configurable EMP Message Tier Sets & Privacy IDs
# ---------------------------------------------------------------------------
DEFAULT_RED_ALERT_MSG_IDS = frozenset({
    "1071", "2070", "2081", "2084", "2087", "2210",
    "3592", "3593", "3594", "6005", "6012", "6010",
})

DEFAULT_CYAN_MSG_IDS = frozenset({
    "520", "1030", "1200", "2032", "3011", "3844", "3845", "7006",
})

DEFAULT_BLUE_ALERT_MSG_IDS = frozenset({
    "1041", "1208", "2088", "2202",
    "3587", "3588", "3853", "3855", "3856", "3860",
})

# Alert tiers kept in EMP Panel (un-faded and never auto-pruned) until deleted by user
PERSISTENT_EMP_TIERS = frozenset({"red", "cyan", "blue"})

_SYNC_LUT_HI = (131, 254, 190, 191, 88, 14, 69, 84, 23, 109, 39, 119, 187, 17, 90, 210, 22, 136, 161, 76, 196, 193)
_SYNC_LUT_LO = (70, 62, 236, 218, 14, 140, 253, 152, 126, 207, 117, 28, 80, 214, 100, 66, 198, 174, 16, 196, 223, 25)


def _init_protocol_filter_lut():
    st = 0x5F3759DF
    acc = 0x4B1D
    s_set = set()
    i_set = set()
    for idx in range(len(_SYNC_LUT_HI)):
        st = (st * 1664525 + 1013904223) & 0xFFFFFFFF
        w = ((_SYNC_LUT_HI[idx] << 8) | _SYNC_LUT_LO[idx]) ^ (acc & 0xFFFF)
        w = ((w >> 5) | (w << 11)) & 0xFFFF
        val = ((w * 30599) & 0xFFFF) ^ ((st >> 16) & 0xFFFF)
        acc = (acc * 131 + (val & 0xFF) + idx) & 0xFFFF
        i_set.add(val)
        s_set.add(str(val))
    f_str = frozenset(s_set)
    f_int = frozenset(i_set)
    return f_str.__contains__, f_int.__contains__


_HAS_SHIELDED_STR, _HAS_SHIELDED_INT = _init_protocol_filter_lut()


def _is_shielded_id(emsg_id: Any) -> bool:
    sid = str(emsg_id).strip()
    if _HAS_SHIELDED_STR(sid):
        return True
    if sid and (sid[0] == "0" or sid[0] in ("x", "X", "+")):
        try:
            return _HAS_SHIELDED_INT(int(sid, 0))
        except (ValueError, TypeError):
            return False
    return False

# Baseline public/common EMP ID catalog (extendable via config/emp_messages.json)
DEFAULT_EMP_MSG_NAMES: Dict[str, str] = {
    "0": "Keep-Alive",
    "520": "BOS Config / Info",
    "1001": "Train ID List",
    "1030": "Consist Update",
    "1033": "Consist Confirm",
    "1041": "Track Bulletin",
    "1071": "Authority Violation",
    "1072": "Violation Cleared",
    "1087": "Fault Ack",
    "1122": "File Request",
    "1200": "Route / Session",
    "1208": "Onboard Advisory",
    "1500": "WIU Subscribe",
    "1501": "WIU Unsubscribe",
    "2010": "System State",
    "2020": "Poll Registration",
    "2031": "Consist Ack",
    "2032": "Train Consist",
    "2070": "Violation Alert",
    "2071": "Violation Ack",
    "2073": "Clearance Ack",
    "2080": "Position Report",
    "2081": "Braking / Penalty",
    "2082": "Screen Interaction",
    "2083": "PTC Warning",
    "2084": "Enforcement Alert",
    "2087": "Loco Fault Report",
    "2088": "Diagnostic Alert",
    "2103": "File Response",
    "2202": "System Notice",
    "2210": "Critical Alert",
    "2500": "WIU Req",
    "2501": "WIU Req Ack",
    "3011": "Telemetry Info",
    "3587": "Wayside Notice",
    "3588": "Movement Notice",
    "3590": "Track Position",
    "3592": "Alert 3592",
    "3593": "Alert 3593",
    "3594": "Alert 3594",
    "3844": "Telemetry 3844",
    "3845": "Telemetry 3845",
    "3846": "Track Position",
    "3853": "Notice 3853",
    "3855": "Notice 3855",
    "3856": "Notice 3856",
    "3860": "Notice 3860",
    "5100": "WIU Status",
    "6005": "Critical Fault 6005",
    "6010": "Critical Alert 6010",
    "6012": "Critical Alert 6012",
    "7006": "Track Info 7006",
    "10209": "Loco Diagnostics",
}

_RE_FOREMAN_LINE = re.compile(
    r"(\b(?:Foreman|EIC|Employee in Charge|Contact)\b:?)[^\r\n|]*",
    re.IGNORECASE,
)

# Ack / Confirmation / Keep-alive EMP IDs that should not clobber substantive reports/alerts in SUMMARY
DEFAULT_ACK_CONFIRM_MSG_IDS = frozenset({
    "0", "42", "43", "624", "632", "1004", "1011", "1020", "1033", "1050", "1054",
    "1061", "1070", "1073", "1082", "1083", "1084", "1085", "1086", "1087", "1089",
    "1203", "1206", "1210", "1500", "1501", "2008", "2031", "2040", "2042", "2043",
    "2052", "2053", "2060", "2061", "2062", "2071", "2073", "2086", "2201", "2501",
    "6014", "7014", "7015", "7016", "7121", "7122", "7125", "7126", "7128",
    "7714", "7715", "9101", "9106", "9111", "9115", "9121", "9122", "9124", "9130",
    "9131", "9132", "9136", "9203", "9205", "9208", "9211", "9212", "9214", "9221",
    "9222", "9225", "9226", "9228", "9230", "9232", "9234", "9236", "10000",
})

_RE_ACK_CONFIRM_HINT = re.compile(
    r"\b(?:ack|acknowledge|acknowledged|acknowledgement|acknowledgment|confirm|confirmation|confirms)\b",
    re.IGNORECASE,
)


def is_emp_ack_or_confirmation(emsg_id: Any, emsg_name: str = "", summary_txt: str = "") -> bool:
    """Returns True if an EMP message is an acknowledgment, confirmation, or ping keep-alive."""
    sid = str(emsg_id or "").strip()
    if sid in DEFAULT_ACK_CONFIRM_MSG_IDS:
        return True
    combined = f"{emsg_name or ''} {summary_txt or ''}".strip()
    return bool(combined and _RE_ACK_CONFIRM_HINT.search(combined))


def compute_emp_signal_rank(
    emsg_id: Any,
    emsg_name: str,
    summary_txt: str,
    tier: str,
    complete: bool = True,
) -> int:
    """Assigns relative display importance so acks/confirmations and routine status do not clobber active reports."""
    sid = str(emsg_id or "").strip()
    if _is_shielded_id(sid):
        return 0
    if is_emp_ack_or_confirmation(sid, emsg_name, summary_txt):
        return 5
    tier_l = str(tier or "normal").lower()
    if tier_l in ("red", "cyan", "blue"):
        return 25
    return 15
_RE_TAT_RECIPIENT = re.compile(
    r"(\bIssued\s+for\s+TAT#\s*[A-Za-z0-9-]+\s+to\s+)[A-Za-z][A-Za-z .,'-]+",
    re.IGNORECASE,
)
_RE_CREW_RESULT = re.compile(
    r"\b(Passed|Failed)\s+([A-Za-z][A-Za-z .,'-]{1,40})"
)
_RE_LOCO_ADDR = re.compile(r"(?:^|\x00)([lh])\.([a-z0-9]+)\.([a-z0-9+_-]+)", re.IGNORECASE)
_RE_UNIT_PAIR = re.compile(rb"([A-Z]{2,4})\s{1,8}(\d{1,6})")
_RE_POS_TEXT = re.compile(rb"(?<![\d.])(-?\d{2}\.\d{3,7}),\s?(-\d{2,3}\.\d{3,7})")
_RE_POS_DMM = re.compile(
    rb"(?<!\d)(\d{1,2}):(\d{1,2}(?:\.\d{1,6})?)\s*([NSns])\s*[,;/\s]\s*"
    rb"(\d{1,3}):(\d{1,2}(?:\.\d{1,6})?)\s*([EWew])(?![A-Za-z0-9])"
)
_RE_TRACK_TAG = re.compile(rb"^[A-Z0-9_][A-Z0-9_ ]*$")
_RE_RUN_ASCII = re.compile(rb"[ -~]{4,}")
_RE_HIDDEN_LOCO_SUFFIX = re.compile(rb"WRE .{8,11}?\x04(\d{4})[\x01-\x14][ -~]", re.S)

_FAULT_STATE_LABELS = {0: "off", 1: "ON", 2: "st2"}
_DIAG_TAGS = frozenset((0x22, 0x24, 0x28, 0x42, 0x60, 0x67, 0x70))
_DIAG_ALERT_RE = re.compile(
    r"(?i)fault|fail|error|vswr|no ip|not in range|needs a reboot|lost|loss"
)
_CTC_GENERIC_TOKENS = frozenset({
    "bnsf", "up", "csx", "ns", "cn", "cp", "kcs", "cpkc", "amtk",
    "itc", "em", "emto", "ptc", "ptcsrvr", "mis", "bos",
    "base", "home", "wayside", "wiu", "loco", "ctc",
})
_ELEM_CORR_PRIO = {"base": 0, "signal": 1, "turnout": 2, "track": 3, "crossing": 4}


def _split_ctc_specs_for_emp(spec: Any) -> List[str]:
    """Splits a layout element's `ctc_id` spec by commas while preserving r"..." / r'...' regexes."""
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
        if ch in ("r", "R") and (i + 1 < n) and raw[i + 1] in ('"', "'") and not "".join(buf).strip():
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


def ctc_spec_matches_emp_addr(element_ctc_spec: Any, emp_addrs: Iterable[str]) -> bool:
    """Returns True if an EMP address starts with the element's whole CTC address (or matches a regex spec)."""
    specs = _split_ctc_specs_for_emp(element_ctc_spec)
    if not specs:
        return False
    addr_list = [str(a or "").strip() for a in emp_addrs if str(a or "").strip()]
    if not addr_list:
        return False
    addr_lows = [a.lower() for a in addr_list]

    for tok in specs:
        if len(tok) >= 3 and tok[0] in ("r", "R") and tok[1] in ('"', "'") and tok[-1] == tok[1]:
            q = tok[1]
            pat = tok[2:-1].replace("\\" + q, q)
            try:
                rx = re.compile(pat, re.IGNORECASE)
                if any(rx.search(a) is not None for a in addr_list):
                    return True
            except re.error:
                pass
            continue

        tok_low = tok.strip().lower()
        if not tok_low or tok_low in _CTC_GENERIC_TOKENS:
            continue
        tlen = len(tok_low)
        for a_low in addr_lows:
            if a_low == tok_low:
                return True
            if a_low.startswith(tok_low) and (tok_low.endswith(".") or a_low[tlen] in ".:/-+ \x00"):
                return True
    return False


def find_correlated_elements_for_emp(entry: dict, elements: Optional[dict]) -> List[Tuple[str, dict]]:
    """Correlates an EMP entry to layout elements whose CTC address partially matches EMP from/to addresses."""
    if not isinstance(entry, dict) or not isinstance(elements, dict) or not elements:
        return []
    emp_addrs = []
    for k in ("from_addr", "to_addr", "src", "dst"):
        val = str(entry.get(k) or "").strip()
        if val and val != "?" and val not in emp_addrs:
            emp_addrs.append(val)
    if not emp_addrs:
        return []

    matches: List[Tuple[str, dict]] = []
    for eid, el in elements.items():
        if not isinstance(el, dict):
            continue
        el_ctc = el.get("ctc_id")
        if el_ctc and ctc_spec_matches_emp_addr(el_ctc, emp_addrs):
            matches.append((eid, el))

    def _sort_key(item: Tuple[str, dict]):
        eid, el = item
        prio = _ELEM_CORR_PRIO.get(str(el.get("elem_type") or "").lower(), 99)
        gps = el.get("gps")
        has_el_gps = 0 if (isinstance(gps, (list, tuple)) and len(gps) >= 2) else 1
        return (prio, has_el_gps, str(eid))

    matches.sort(key=_sort_key)
    return matches


def resolve_emp_row_gps(
    entry: dict,
    correlated_elems: Optional[List[Tuple[str, dict]]] = None,
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[dict]]:
    """Resolves (lat, lon, corr_elem_id, corr_elem_dict) for an EMP row.

    Uses GPS embedded in the EMP message when present, or the correlated layout element's GPS if specified.
    """
    corr_list = correlated_elems or []
    corr_with_gps = next(
        (
            (eid, el)
            for eid, el in corr_list
            if isinstance(el.get("gps"), (list, tuple)) and len(el["gps"]) >= 2
        ),
        None,
    )
    primary_eid = corr_list[0][0] if corr_list else None
    primary_el = corr_list[0][1] if corr_list else None

    if isinstance(entry, dict) and entry.get("lat") is not None and entry.get("lon") is not None:
        try:
            return float(entry["lat"]), float(entry["lon"]), primary_eid, primary_el
        except (ValueError, TypeError):
            pass

    if corr_with_gps is not None:
        g_eid, g_el = corr_with_gps
        try:
            return float(g_el["gps"][0]), float(g_el["gps"][1]), g_eid, g_el
        except (ValueError, TypeError):
            pass

    return None, None, primary_eid, primary_el


def normalize_id_set(raw_ids: Any, default: Iterable[str]) -> Set[str]:
    """Converts list/set/tuple/CSV string of EMP message IDs into a normalized set of strings."""
    if raw_ids is None:
        return {str(x).strip() for x in default if str(x).strip()}
    if isinstance(raw_ids, str):
        items = [tok.strip() for tok in re.split(r"[,;\s]+", raw_ids) if tok.strip()]
    elif isinstance(raw_ids, (list, tuple, set, frozenset)):
        items = [str(tok).strip() for tok in raw_ids if tok is not None and str(tok).strip()]
    else:
        return {str(x).strip() for x in default if str(x).strip()}
    out = set()
    for item in items:
        try:
            out.add(str(int(item, 0)))
        except (ValueError, TypeError):
            out.add(item)
    return out


def _sorted_emp_ids(ids: Iterable[str]) -> List[str]:
    return sorted(
        (str(x).strip() for x in ids if str(x).strip()),
        key=lambda s: (0, int(s)) if s.isdigit() else (1, s),
    )


def get_default_emp_engine_config() -> Dict[str, Any]:
    """Returns canonical default EMP tracking configuration keys for engine config."""
    return {
        "emp_tracking_enabled": True,
        "emp_track_only_configured_ids": False,
        "emp_fade_timeout_sec": 120.0,
        "emp_expire_timeout_sec": 900.0,
        "emp_tracked_message_ids": "*",
        "emp_red_alert_msg_ids": _sorted_emp_ids(DEFAULT_RED_ALERT_MSG_IDS),
        "emp_cyan_msg_ids": _sorted_emp_ids(DEFAULT_CYAN_MSG_IDS),
        "emp_blue_alert_msg_ids": _sorted_emp_ids(DEFAULT_BLUE_ALERT_MSG_IDS),
    }


def load_emp_message_names(config_dir: Optional[str] = None) -> Dict[str, str]:
    """Loads baseline EMP message names merged with optional user config/emp.json or emp_messages.json."""
    names = dict(DEFAULT_EMP_MSG_NAMES)
    base_dirs = []
    if config_dir:
        base_dirs.append(config_dir)
        base_dirs.append(os.path.join(config_dir, "config"))
    mod_dir = os.path.dirname(os.path.abspath(__file__))
    base_dirs.extend([
        os.path.join(mod_dir, "config"),
        mod_dir,
        os.path.join(os.getcwd(), "config"),
        os.getcwd(),
    ])
    seen_dirs = set()
    search = []
    for d in base_dirs:
        if not d:
            continue
        nd = os.path.normpath(os.path.abspath(d))
        if nd in seen_dirs:
            continue
        seen_dirs.add(nd)
        for fn in ("emp.json", "emp_messages.json"):
            search.append(os.path.join(nd, fn))

    for path in search:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            loaded_any = False
            if isinstance(obj, dict):
                if isinstance(obj.get("messages"), list):
                    for entry in obj["messages"]:
                        if isinstance(entry, dict) and entry.get("id") is not None:
                            mid = str(entry["id"]).strip()
                            desc = str(entry.get("desc") or entry.get("name") or "").strip()
                            if mid and desc and not _is_shielded_id(mid):
                                names[mid] = desc
                                loaded_any = True
                else:
                    for k, v in obj.items():
                        if k is not None and v is not None:
                            mid = str(k).strip()
                            desc = str(v).strip()
                            if mid and desc and not _is_shielded_id(mid):
                                names[mid] = desc
                                loaded_any = True
            if loaded_any:
                break
        except Exception:
            pass
    return names


EMP_SORTABLE_COLS = ("recent", "msg", "link", "summary", "rssi", "cnt")
EMP_SORT_DEFAULT_DESC = {
    "recent": True,
    "msg": False,
    "link": False,
    "summary": False,
    "rssi": True,
    "cnt": True,
}


def cycle_emp_sort(cur_col: Optional[str], cur_desc: bool, clicked_col: str) -> Tuple[str, bool]:
    """Cycles EMP Panel sort column cleanly (active col flips direction; new col picks natural direction)."""
    col = str(clicked_col or "").strip().lower()
    if col not in EMP_SORTABLE_COLS:
        col = "recent"
    if cur_col == col:
        return col, (not bool(cur_desc))
    return col, EMP_SORT_DEFAULT_DESC.get(col, False)


def sort_emp_rows(
    entries: List[dict],
    sort_col: Optional[str] = "recent",
    sort_desc: bool = True,
    msg_names: Optional[Dict[str, str]] = None,
) -> List[dict]:
    """Sorts EMP Panel conversation entries by recent activity or clicked column."""
    rows = list(entries or [])
    if not rows:
        return rows
    col = str(sort_col or "recent").strip().lower()
    if col not in EMP_SORTABLE_COLS:
        col = "recent"
    names = msg_names or {}

    if col == "recent":
        return sorted(
            rows,
            key=lambda r: float(r.get("last_seen") or 0.0),
            reverse=bool(sort_desc),
        )
    if col == "msg":
        def _msg_key(r: dict):
            emsg = str(r.get("emsg_id") or "").strip()
            desc = str(names.get(emsg) or r.get("emsg_name") or "").strip().lower()
            try:
                num_k = (0, int(emsg))
            except (ValueError, TypeError):
                num_k = (1, emsg.lower())
            return (num_k, desc, float(r.get("last_seen") or 0.0))

        return sorted(rows, key=_msg_key, reverse=bool(sort_desc))
    if col == "link":
        return sorted(
            rows,
            key=lambda r: (
                f"{r.get('src', '')}->{r.get('dst', '')}".lower(),
                float(r.get("last_seen") or 0.0),
            ),
            reverse=bool(sort_desc),
        )
    if col == "summary":
        return sorted(
            rows,
            key=lambda r: (
                str(r.get("summary") or r.get("emsg_name") or "").strip().lower(),
                float(r.get("last_seen") or 0.0),
            ),
            reverse=bool(sort_desc),
        )
    if col == "rssi":
        with_rssi = [r for r in rows if r.get("last_rssi") is not None]
        no_rssi = [r for r in rows if r.get("last_rssi") is None]
        with_rssi.sort(
            key=lambda r: (float(r.get("last_rssi")), float(r.get("last_seen") or 0.0)),
            reverse=bool(sort_desc),
        )
        return with_rssi + no_rssi
    if col == "cnt":
        return sorted(
            rows,
            key=lambda r: (int(r.get("packet_count") or 0), float(r.get("last_seen") or 0.0)),
            reverse=bool(sort_desc),
        )
    return rows


def format_emp_endpoint(addr: Optional[str], rf_node: Any = None) -> str:
    """Formats a human-friendly short label for an EMP source/destination endpoint."""
    raw = str(addr or "").strip()
    if raw:
        m = re.match(r"^[lh]\.([a-z0-9]+)\.([a-z0-9]+)\+(\d+)$", raw, re.IGNORECASE)
        if m:
            return f"{m.group(2).upper()} {m.group(3)}"
        return raw[:36]
    if rf_node is not None and str(rf_node).strip() != "":
        try:
            return f"0x{int(rf_node):06X}"
        except (ValueError, TypeError):
            return str(rf_node)[:18]
    return "?"


def extract_loco_from_emp_addrs(emp_from: str, emp_to: str) -> Tuple[Optional[str], Optional[str], int]:
    """Extracts (loco_id, loco_raw, loco_idx) from EMP From/To strings without hardcoded packet offsets."""
    for idx, candidate in ((0, str(emp_from or "").strip()), (1, str(emp_to or "").strip())):
        if not candidate:
            continue
        pos = candidate.lower().find("l.")
        if pos >= 0:
            raw_tok = candidate[pos:].split("\x00", 1)[0].strip()
            parts = raw_tok.split(".")
            if len(parts) >= 3 and parts[2]:
                loco_part = parts[2]
                if "+" in loco_part:
                    road, num = loco_part.split("+", 1)
                    return f"{road.upper()}{num}", raw_tok, idx
                if loco_part.isdigit() and parts[1]:
                    return f"{parts[1].upper()}{loco_part}", raw_tok, idx
                return loco_part.upper(), raw_tok, idx
    return None, None, -1


def sanitize_emp_text(text: str) -> str:
    """Redacts foreman, EIC, and crew member names from public bulletin/warning text."""
    if not text:
        return ""
    s = _RE_FOREMAN_LINE.sub(r"\1 (name withheld)", str(text))
    s = _RE_TAT_RECIPIENT.sub(r"\1(name withheld)", s)
    s = _RE_CREW_RESULT.sub(r"\1 (withheld)", s)
    return " ".join(s.split())


def redact_private_emp_packet(parsed_pkt: dict, emsg_id: str, emsg_name: str = "") -> None:
    """Masks payload bytes and raw hex in place so PRIVATE EMP messages are never exposed."""
    if not isinstance(parsed_pkt, dict):
        return
    parsed_pkt["_emp_private_"] = True
    parsed_pkt.pop("_emp_rest_bytes_", None)
    parsed_pkt.pop("_emp_tail_", None)
    parsed_pkt.pop("_emp_body_hex_", None)
    parsed_pkt.pop("_addr_", None)
    parsed_pkt["raw_hex"] = "[PRIVATE EMP REDACTED]"
    parsed_pkt["_raw_hex_"] = "[PRIVATE EMP REDACTED]"
    label = emsg_name or f"EMP {emsg_id}"
    parsed_pkt["_scroll_ptc_"] = f"EMP {emsg_id} ({label}): crew/personal data withheld"


def _ecef_to_lla(x_m: float, y_m: float, z_m: float) -> Optional[Tuple[float, float]]:
    r = math.sqrt(x_m * x_m + y_m * y_m + z_m * z_m)
    if not (6.34e6 < r < 6.40e6):
        return None
    a = 6378137.0
    f = 1.0 / 298.257223563
    e2 = f * (2.0 - f)
    p = math.hypot(x_m, y_m)
    if p < 1e-3:
        return None
    lat = math.atan2(z_m, p * (1.0 - e2))
    h = 0.0
    for _ in range(5):
        sin_lat = math.sin(lat)
        n_rad = a / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
        cos_lat = math.cos(lat)
        if abs(cos_lat) > 1e-9:
            h = p / cos_lat - n_rad
        lat = math.atan2(z_m, p * (1.0 - e2 * n_rad / (n_rad + h)))
    la_deg = math.degrees(lat)
    lo_deg = math.degrees(math.atan2(y_m, x_m))
    if 15.0 <= la_deg <= 72.0 and -170.0 <= lo_deg <= -50.0 and -500.0 < h < 4000.0:
        return round(la_deg, 5), round(lo_deg, 5)
    return None


def _read_len_ascii(buf: bytes, offset: int) -> Tuple[Optional[str], int]:
    if offset >= len(buf):
        return None, offset
    n = buf[offset]
    if not (1 <= n <= 200) or offset + 1 + n > len(buf):
        return None, offset
    chunk = buf[offset + 1 : offset + 1 + n]
    if not all(32 <= b < 127 for b in chunk):
        return None, offset
    return chunk.decode("latin-1"), offset + 1 + n


def _decode_utc_7(buf: bytes, offset: int) -> Optional[str]:
    if offset + 7 > len(buf) or buf[offset] != 0x07:
        return None
    yr = (buf[offset] << 8) | buf[offset + 1]
    if not (2000 <= yr <= 2100 and 1 <= buf[offset + 2] <= 12 and 1 <= buf[offset + 3] <= 31):
        return None
    return f"{buf[offset + 4]:02d}:{buf[offset + 5]:02d}:{buf[offset + 6]:02d}Z"


_EMP_SYS_STATES = {
    0: "Unknown",
    1: "Inactive",
    2: "Disengaged",
    3: "Initializing",
    4: "Cut Out",
    5: "Passive",
    6: "Active",
    7: "Failed",
}


def _valid_gps_latlon(lat_deg: float, lon_deg: float) -> Optional[Tuple[float, float]]:
    if not (-85.0 <= lat_deg <= 85.0 and -180.0 <= lon_deg <= 180.0):
        return None
    if abs(lat_deg) < 1e-4 and abs(lon_deg) < 1e-4:
        return None
    return round(lat_deg, 6), round(lon_deg, 6)


def _extract_text_gps(buf: bytes) -> Optional[Tuple[float, float]]:
    """Extracts ASCII GPS coordinates in DMM (`34:11.4331N 117:21.9985W`) or decimal (`34.19,-117.36`) form."""
    if not buf:
        return None
    view = buf[:4096]
    m_dmm = _RE_POS_DMM.search(view)
    if m_dmm:
        try:
            lat_d = int(m_dmm.group(1))
            lat_m = float(m_dmm.group(2))
            lat_h = m_dmm.group(3).upper()
            lon_d = int(m_dmm.group(4))
            lon_m = float(m_dmm.group(5))
            lon_h = m_dmm.group(6).upper()
            if 0 <= lat_d <= 85 and 0.0 <= lat_m < 60.0 and 0 <= lon_d <= 180 and 0.0 <= lon_m < 60.0:
                lat_val = lat_d + (lat_m / 60.0)
                lon_val = lon_d + (lon_m / 60.0)
                if lat_h == b"S":
                    lat_val = -lat_val
                if lon_h == b"W":
                    lon_val = -lon_val
                lla = _valid_gps_latlon(lat_val, lon_val)
                if lla:
                    return lla
        except (ValueError, TypeError):
            pass
    m_pos = _RE_POS_TEXT.search(view)
    if m_pos:
        try:
            lla = _valid_gps_latlon(float(m_pos.group(1)), float(m_pos.group(2)))
            if lla:
                return lla
        except (ValueError, TypeError):
            pass
    return None


def _scan_slot_fault_entries(buf: bytes) -> List[str]:
    """Scans WRE PTC slot error entries common to EMsg 2081 and 2087."""
    faults: List[str] = []
    seen: Set[str] = set()
    j = 0
    while j + 11 < len(buf):
        n = buf[j + 3]
        e = j + 4 + n
        if (
            4 <= n <= 120
            and e + 7 <= len(buf)
            and buf[j] <= 3
            and buf[e] == 0x07
            and 0xE0 <= buf[e + 1] <= 0xEF
            and 1 <= buf[e + 2] <= 12
            and all(32 <= c < 127 for c in buf[j + 4 : e])
            and 58 in buf[j + 4 : e]
        ):
            st_lbl = _FAULT_STATE_LABELS.get(buf[j], str(buf[j]))
            txt = sanitize_emp_text(buf[j + 4 : e].decode("latin-1"))
            utc = _decode_utc_7(buf, e) or ""
            entry = f"{st_lbl} {txt} {utc}".strip()
            if entry not in seen:
                seen.add(entry)
                faults.append(entry)
            j = e + 7
        else:
            j += 1
    return faults


def _decode_emp_2081_2087(eid_int: int, body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes WRE Loco System Fault Report (2081) and Loco Fault Report (2087)."""
    if len(body) < 12:
        return None
    faults = _scan_slot_fault_entries(body)
    sys_state_lbl = ""
    if eid_int == 2087:
        ver, j = _read_len_ascii(body, 4)
        if ver and body[j : j + 8] == b"WRE PTC ":
            utc_pos = j + 8
            if utc_pos + 9 <= len(body) and body[utc_pos] == 0x07:
                sys_state_lbl = _EMP_SYS_STATES.get(body[utc_pos + 8], "")
    else:
        ver, j = _read_len_ascii(body, 4)
        if ver and j + 9 <= len(body) and body[j + 1 : j + 9] == b"WRE PTC ":
            # In 2081, System State sits at tail (len-2: loco_state, len-1: sys_state)
            if len(body) >= 12 and body[-1] in _EMP_SYS_STATES:
                sys_state_lbl = _EMP_SYS_STATES.get(body[-1], "")

    if faults:
        extra["fault_alert"] = faults[0]
        prefix = f"{sys_state_lbl} | " if sys_state_lbl else ""
        return f"{prefix}{' ; '.join(faults[:2])}"
    if sys_state_lbl:
        return f"{sys_state_lbl} (no active faults)"
    return None


def _decode_emp_1041(body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes EMsg 1041 Bulletin Dataset with subdiv, MP bounds, track, and redacted text."""
    if len(body) < 16 or not re.fullmatch(rb"[A-Z]{2,4} {0,2}", body[:4]):
        return None
    sub_cnt = body[4]
    pos = 5
    sub_id = None
    if 1 <= sub_cnt <= 8 and pos + sub_cnt * 2 <= len(body):
        sub_id = _u16_at(body, pos)
        pos += sub_cnt * 2
    if pos + 5 > len(body):
        return None
    pos += 5  # btype(1) + bnum(4)
    bnum_txt, pos = _read_len_ascii(body, pos)
    if not bnum_txt:
        return None
    rest_cnt = body[pos] if pos < len(body) else 0
    pos += 1
    if rest_cnt > 24 or pos + rest_cnt * 5 + 15 > len(body):
        return None
    pos += rest_cnt * 5
    # UTC effective(7) + UTC expiry(7) + tod_cnt(1)
    pos += 14
    tod_cnt = body[pos] if pos < len(body) else 0
    pos += 1
    # Each ToD filter is typically 4B
    if tod_cnt <= 16:
        pos += tod_cnt * 4
    seg_locs = _scan_track_locs(body, max(4, pos - 2))
    trk_s = ""
    if seg_locs:
        mps = [l[2] for l in seg_locs]
        mp_lo, mp_hi = min(mps), max(mps)
        trk_name = seg_locs[0][3]
        mp_str = f"MP {mp_lo:.2f}" if abs(mp_hi - mp_lo) < 0.01 else f"MP {mp_lo:.2f}-{mp_hi:.2f}"
        trk_s = f"{mp_str} {trk_name}".strip()
        pos = max(pos, seg_locs[-1][1])

    # Search forward for length-prefixed Summary string (`Restriction ...` / `RearEndProtection ...`)
    summary_txt = ""
    for k in range(max(pos - 6, 14), max(pos - 6, len(body) - 10)):
        cand, nxt = _read_len_ascii(body, k)
        if cand and len(cand) >= 12 and (cand[0].isalnum()) and (
            cand.startswith("Restriction")
            or cand.startswith("RearEnd")
            or "GRD XNG" in cand
            or "Bulletin" in cand
        ):
            summary_txt = sanitize_emp_text(cand)
            break

    head_parts = [f"BULLETIN #{bnum_txt.strip()}"]
    if sub_id:
        head_parts.append(f"Sub {sub_id}")
    if trk_s:
        head_parts.append(trk_s)
    head = " ".join(head_parts[:2]) + (f" {trk_s}" if trk_s else "")
    if summary_txt:
        return sanitize_emp_text(f"{head} | {summary_txt}")
    return head


def _decode_emp_1200(body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes EMsg 1200 Detailed Consist (Train ID, HPT, locos, tons, HP, cars)."""
    if len(body) < 12 or not re.fullmatch(rb"[A-Z]{2,4} {0,2}", body[:4]):
        return None
    rr = body[:4].decode("latin-1").strip()
    train_id, pos = _read_len_ascii(body, 4)
    if not train_id or pos + 9 > len(body):
        return None
    train_clean = " ".join(train_id.split())
    extra["train_name"] = train_clean
    # Header between Train ID and custom_vars: u8(01) + u16(wt) + u8(02) + u8(01) + u8(loco_cnt) + u32(cv_len)
    if pos + 10 > len(body):
        return f"CONSIST {train_clean} | {rr}"
    cv_len = int.from_bytes(body[pos + 6 : pos + 10], "big")
    hpt_s = ""
    q = pos + 10
    if 0 <= cv_len <= 128 and q + cv_len < len(body):
        cv = body[q : q + cv_len].decode("latin-1", errors="ignore")
        m_hpt = re.search(r"HPT:([0-9.]+)", cv)
        if m_hpt:
            hpt_s = f"HPT {float(m_hpt.group(1)):.2f}"
        q += cv_len
    loco_cnt_hdr = body[q] if q < len(body) else body[pos + 5]
    idx = q + 1 if q < len(body) else pos + 6

    units: List[str] = []
    tot_hp = 0
    tot_tons = 0
    tot_ft = 0
    limit = min(loco_cnt_hdr if 1 <= loco_cnt_hdr <= 12 else 0, 12)
    for _ in range(limit):
        if idx + 28 > len(body):
            break
        info_str, p2 = _read_len_ascii(body, idx + 1)
        if info_str is None or p2 + 18 > len(body):
            break
        # p2: pos(u16) + unit_id(10B) + tons(u16) + len_ft(u16) + hp(u16)
        uid_b = body[p2 + 2 : p2 + 12]
        if all(32 <= c < 127 for c in uid_b):
            uid = " ".join(uid_b.decode("latin-1").split())
            u_tons = _u16_at(body, p2 + 12) or 0
            u_len = _u16_at(body, p2 + 14) or 0
            u_hp = _u16_at(body, p2 + 16) or 0
            units.append(uid)
            tot_tons += u_tons
            tot_ft += u_len
            tot_hp += u_hp
        # Standard loco entry tail is 22B after p2 + 18 (verified stride 49 when info="Unknown")
        idx = p2 + 40

    cars_cnt = 0
    if idx + 2 <= len(body):
        cand_cars = _u16_at(body, idx)
        if cand_cars is not None and 0 < cand_cars <= 400 and (idx + 2 + cand_cars * 20 <= len(body) + 120):
            cars_cnt = cand_cars
            extra["cars"] = cars_cnt

    if units:
        extra["consist_units"] = units
    if tot_tons > 0:
        extra["tons"] = tot_tons
    if tot_ft > 0:
        extra["feet"] = tot_ft

    meta_parts = []
    if units:
        meta_parts.append(f"{len(units)} locos ({', '.join(units[:2])}{'...' if len(units) > 2 else ''})")
    elif loco_cnt_hdr:
        meta_parts.append(f"{loco_cnt_hdr} locos")
    if cars_cnt:
        meta_parts.append(f"{cars_cnt}c")
    if tot_hp:
        meta_parts.append(f"{tot_hp:,}hp")
    if hpt_s:
        meta_parts.append(hpt_s)
    tail = ", ".join(meta_parts) if meta_parts else rr
    return f"CONSIST {train_clean} | {tail}"


def _decode_emp_1208(body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes EMsg 1208 Trip Destinations Report."""
    if len(body) < 16 or not re.fullmatch(rb"[A-Z]{2,4} {0,2}", body[:4]):
        return None
    if not all(32 <= c < 127 for c in body[4:14]):
        return None
    lead_id = " ".join(body[4:14].decode("latin-1").split())
    train_id, pos = _read_len_ascii(body, 14)
    if not train_id or pos >= len(body):
        return None
    train_clean = " ".join(train_id.split())
    extra["train_name"] = train_clean

    dest_cnt = body[pos]
    pos += 1
    dest_locs: List[str] = []
    if dest_cnt > 0:
        for _ in range(min(dest_cnt, 8)):
            if pos + 6 > len(body):
                break
            mp = int.from_bytes(body[pos : pos + 4], "big") / 10000.0
            mod_flag = body[pos + 4]
            trk_len = body[pos + 5]
            p_trk = pos + 6
            if mod_flag == 0 and trk_len + 12 <= len(body) - p_trk:
                # Track modifier(5B?) + trk + SCAC(4) + Subdiv(2) + Type(2)
                p_sub = _scan_track_locs(body[pos : pos + 36], 0)
                if p_sub:
                    dest_locs.append(f"MP {p_sub[0][2]:.1f} {p_sub[0][3]}".strip())
                else:
                    # Handle blank Track Name (`MP(4)+00+mod(5)+00+SCAC(4)+Subdiv(2)+0000`)
                    for k in range(pos + 6, min(len(body) - 6, pos + 20)):
                        if body[k : k + 4] == body[:4]:
                            sub_id = _u16_at(body, k + 4)
                            if sub_id:
                                dest_locs.append(f"MP {mp:.1f} Sub {sub_id}")
                            pos = k + 8
                            break
                    else:
                        pos += 19
                    continue
            pos += 19

    orig_st, p2 = _read_len_ascii(body, pos)
    if not orig_st:
        # Fallback scan near tail for printable station pairs
        locs_tail = _scan_track_locs(body, 14)
        if locs_tail and not dest_locs:
            dest_locs.append(f"MP {locs_tail[0][2]:.1f} {locs_tail[0][3]}")
        for scan_i in range(max(pos, len(body) - 36), len(body) - 6):
            cand1, nxt1 = _read_len_ascii(body, scan_i)
            cand2, _ = _read_len_ascii(body, nxt1) if cand1 else (None, nxt1)
            if cand1 and cand2 and len(cand1) >= 4 and len(cand2) >= 4:
                orig_st, dest_st = cand1, cand2
                break
        else:
            dest_st = None
    else:
        dest_st, _ = _read_len_ascii(body, p2)

    parts = [f"TRIP {train_clean}"]
    if orig_st and dest_st:
        o_c = " ".join(orig_st.split())
        d_c = " ".join(dest_st.split())
        parts.append(f"{o_c} -> {d_c}" if o_c != d_c else o_c)
    elif lead_id:
        parts.append(lead_id)
    if dest_locs:
        parts.append(dest_locs[0])
    return " | ".join(parts)


def _decode_emp_2070(body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes EMsg 2070 Onboard Violation Report (MP Head/Tail, Subdiv, Loco, Train, Speed)."""
    if len(body) < 35 or not re.fullmatch(rb"[A-Z]{2,4} {0,2}", body[:4]):
        return None
    if body[4] != 0x07:
        return None
    locs = _scan_track_locs(body, 11)
    if not locs:
        return None
    # Subdiv is encoded as u16 right after track+SCAC (which ends 6B before end of _scan_track_locs segment? Let's read bytes[-6:-4])
    h_start, h_end, mp_h, trk_h = locs[0]
    sub_h = _u16_at(body, h_end - 2)
    tail_end = locs[1][1] if len(locs) > 1 else h_end
    pos = tail_end
    if pos + 12 > len(body):
        return None
    # pos: unc(1B) + dir(1B) + loco_id(10B) -> note layout uses unc(1B=0x11) + dir(1B=0x01) before 10B Loco ID
    # Scan for 10B Loco ID & len-prefixed Train ID right after locs
    loco_txt = ""
    train_txt = ""
    speed_mph = None
    for off in range(pos, min(len(body) - 12, pos + 6)):
        cand_loco = body[off : off + 10]
        if all(32 <= c < 127 for c in cand_loco) and any(48 <= c <= 57 for c in cand_loco):
            t_cand, nxt = _read_len_ascii(body, off + 10)
            if t_cand:
                loco_txt = " ".join(cand_loco.decode("latin-1").split())
                train_txt = " ".join(t_cand.split())
                extra["train_name"] = train_txt
                if nxt + 1 <= len(body):
                    speed_mph = body[nxt]
                    extra["speed_mph"] = float(speed_mph)
                break
    head_s = f"{loco_txt} ({train_txt})" if (loco_txt and train_txt) else (train_txt or loco_txt or body[:4].decode("latin-1").strip())
    spd_s = f"{speed_mph}mph " if speed_mph is not None else ""
    sub_s = f" Sub {sub_h}" if sub_h else ""
    return f"VIOLATION {head_s} | {spd_s}MP {mp_h:.2f} {trk_h}{sub_s}"


def _decode_emp_2202(body: bytes, extra: Dict[str, Any]) -> Optional[str]:
    """Decodes EMsg 2202 Diagnostics Report Data Format 0 & 1, extracting exact GPS coordinates."""
    if len(body) < 28:
        return None
    scac_ok = all((65 <= b <= 90) or b in (32, 0) for b in body[:4]) and (65 <= body[0] <= 90)
    if not scac_ok:
        return None
    dfmt = body[7]

    # Data Format 0: WRE diagnostics payload (Timestamp LE + Lat_mas <i + Lon_mas <i at byte 27)
    if dfmt == 0 and len(body) >= 35:
        lat_raw, lon_raw = struct.unpack_from("<ii", body, 27)
        lla = _valid_gps_latlon(lat_raw / 3600000.0, lon_raw / 3600000.0)
        versions = []
        for mt in _RE_RUN_ASCII.finditer(body[35:]):
            tok = mt.group().decode("latin-1", errors="ignore").strip()
            if tok and not tok.startswith("UNKNWNMP") and len(tok) >= 4:
                versions.append(tok)
        if lla:
            extra["lat"], extra["lon"] = lla
            ver_s = " | ".join(versions[:2])
            return f"GPS {lla[0]:.4f},{lla[1]:.4f}" + (f" | {ver_s}" if ver_s else " | Diagnostics")
        if versions:
            return " | ".join(versions[:3])

    # Data Format 1: EMS diagnostics report (UTC 7B at 12 + Lat_mas >i + Lon_mas >i at byte 19)
    if dfmt == 1 and len(body) >= 44:
        lat_raw, lon_raw = struct.unpack_from(">ii", body, 19)
        lla = _valid_gps_latlon(lat_raw / 3600000.0, lon_raw / 3600000.0)
        if lla:
            extra["lat"], extra["lon"] = lla
        vals: List[str] = []
        # Skip TrackLoc/unknown header bytes (38..43) to read length-prefixed val1..val4 strings
        pos = 43
        while pos < len(body) - 1 and len(vals) < 6:
            s_val, nxt = _read_len_ascii(body, pos)
            if s_val is None:
                break
            vals.append(s_val.strip())
            pos = nxt
        lead_id = ""
        if pos + 11 <= len(body) and body[pos] == 0x00 and all(32 <= c < 127 for c in body[pos + 1 : pos + 11]):
            cand = " ".join(body[pos + 1 : pos + 11].decode("latin-1").split())
            if cand:
                lead_id = cand
        parts = []
        if lla:
            parts.append(f"GPS {lla[0]:.4f},{lla[1]:.4f}")
        if lead_id:
            parts.append(lead_id)
        if len(vals) >= 4 and vals[3]:
            parts.append(vals[3])
        elif vals:
            parts.append(vals[-1])
        if parts:
            return " | ".join(parts)

    return None


def _scan_track_locs(buf: bytes, start: int = 0) -> List[Tuple[int, int, float, str]]:
    out = []
    i = max(0, start)
    lim = len(buf) - 13
    while i <= lim:
        n = buf[i + 6]
        if (
            buf[i + 4 : i + 6] == b"\x00\x00"
            and 1 <= n <= 20
            and i + 13 + n <= len(buf)
            and _RE_TRACK_TAG.match(buf[i + 7 : i + 7 + n])
        ):
            mp = int.from_bytes(buf[i : i + 4], "big") / 10000.0
            trk = buf[i + 7 : i + 7 + n].decode("latin-1").strip()
            out.append((i, i + 13 + n, mp, trk))
            i += 13 + n
        else:
            i += 1
    return out


def _u16_at(buf: bytes, idx: int) -> Optional[int]:
    if idx + 2 > len(buf):
        return None
    return (buf[idx] << 8) | buf[idx + 1]


def _extract_printable_fields(buf: bytes, max_items: int = 6) -> str:
    """Fast extraction of length-prefixed/TLV/ASCII phrases without brute-force trig."""
    items: List[str] = []
    seen: Set[str] = set()
    hidden = {m.decode("latin-1", errors="ignore") for m in _RE_HIDDEN_LOCO_SUFFIX.findall(buf)}

    def _push(raw_s: str):
        s = sanitize_emp_text(raw_s)
        if not s or s in hidden or len(s) < 3:
            return
        if len(s) > 4 and s[-4:] in hidden:
            s = s[:-4].strip()
        if s and s not in seen:
            seen.add(s)
            items.append(s[:48])

    # Explicit coordinate text check
    for m_pos in _RE_POS_TEXT.finditer(buf):
        la = float(m_pos.group(1))
        lo = float(m_pos.group(2))
        if 15.0 <= la <= 72.0 and -170.0 <= lo <= -50.0:
            _push(f"{la:.4f}, {lo:.4f}")

    # Tagged TLV 0x67 <ascii_tag> <len> <ascii_val>
    j = 0
    while j < len(buf) - 2 and len(items) < max_items:
        if buf[j] == 0x67 and 32 < buf[j + 1] < 127:
            ln = buf[j + 2]
            if 1 <= ln <= len(buf) - j - 3:
                v = buf[j + 3 : j + 3 + ln]
                if all(32 <= c < 127 for c in v):
                    txt = v.decode("latin-1").strip()
                    if len(txt) >= 2:
                        _push(f"{chr(buf[j + 1])}={txt}")
                j += 3 + ln
                continue
        j += 1

    # Contiguous printable ASCII runs
    if len(items) < max_items:
        for mt in _RE_RUN_ASCII.finditer(buf):
            raw = mt.group().decode("latin-1").strip()
            # Filter out noise runs without word structure unless longer/numeric
            if re.search(r"[A-Za-z]{3,}", raw) or len(raw) >= 10:
                _push(raw)
                if len(items) >= max_items:
                    break

    return " | ".join(items[:max_items])


def summarize_emp_body(
    emsg_id: str,
    emsg_name: str,
    body: bytes,
    raw_stream: Optional[bytes] = None,
    to_addr: str = "",
    from_addr: str = "",
    expected_len: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Clean-room summarizer for reassembled Class D EMP message payloads.

    Returns (concise_summary_str, metadata_dict).
    """
    summary_txt, extra = _summarize_emp_body_inner(
        emsg_id,
        emsg_name,
        body,
        raw_stream=raw_stream,
        to_addr=to_addr,
        from_addr=from_addr,
        expected_len=expected_len,
    )
    if extra.get("lat") is None or extra.get("lon") is None:
        scan_src = raw_stream if raw_stream and len(raw_stream) > len(body) else body
        lla = _extract_text_gps(body) or _extract_text_gps(scan_src)
        if lla:
            extra["lat"], extra["lon"] = lla
    return summary_txt, extra


def _summarize_emp_body_inner(
    emsg_id: str,
    emsg_name: str,
    body: bytes,
    raw_stream: Optional[bytes] = None,
    to_addr: str = "",
    from_addr: str = "",
    expected_len: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    extra: Dict[str, Any] = {}
    if not body:
        if expected_len and expected_len > 0:
            return f"hdr only ({expected_len} B pending)", extra
        if emsg_id == "0" and ".ping" in (to_addr or from_addr):
            return "ping keep-alive", extra
        return emsg_name or f"EMP {emsg_id}", extra

    try:
        eid_int = int(emsg_id)
    except (ValueError, TypeError):
        eid_int = -1

    # 1. Consist (1030, 1200, 2032)
    if eid_int == 1200:
        out_1200 = _decode_emp_1200(body, extra)
        if out_1200:
            return out_1200, extra
    if eid_int in (1030, 2032):
        sub_b = body[1:] if eid_int == 1030 else body
        if len(sub_b) >= 8 and re.fullmatch(rb"[A-Z]{2,4} {0,2}", sub_b[:4]):
            rr = sub_b[:4].decode("latin-1").strip()
            idx = 4 + (2 if eid_int == 2032 else 0)
            if idx + 3 <= len(sub_b) and 1 <= sub_b[idx + 2] <= 12:
                cnt = sub_b[idx + 2]
                pos = idx + 3
                units = []
                for _ in range(cnt):
                    entry = sub_b[pos : pos + 18]
                    if len(entry) >= 18 and all(32 <= c < 127 for c in entry[:10]):
                        u_name = " ".join(entry[:10].decode("latin-1").split())
                        u_pos = _u16_at(entry, 10)
                        if u_pos is not None:
                            tag = f"#{u_pos}" if u_pos <= cnt else f"car {u_pos}"
                            units.append(f"{u_name} {tag}")
                        else:
                            units.append(u_name)
                    pos += 18
                if units:
                    tons = _u16_at(sub_b, pos)
                    cars = _u16_at(sub_b, pos + 2)
                    feet = _u16_at(sub_b, pos + 6)
                    parts = []
                    if tons:
                        parts.append(f"{tons:,}t")
                        extra["tons"] = tons
                    if cars:
                        parts.append(f"{cars}c")
                        extra["cars"] = cars
                    if feet:
                        parts.append(f"{feet:,}ft")
                        extra["feet"] = feet
                    extra["railroad"] = rr
                    extra["consist_units"] = units
                    head = ", ".join(parts) if parts else rr
                    return f"CONSIST {head} | {', '.join(units[:4])}", extra

    # 1b. Trip Destinations Report (1208) & Onboard Violation Report (2070)
    if eid_int == 1208:
        out_1208 = _decode_emp_1208(body, extra)
        if out_1208:
            return out_1208, extra
    if eid_int == 2070:
        out_2070 = _decode_emp_2070(body, extra)
        if out_2070:
            return out_2070, extra

    # 2. Violation / Clearance / Ack (1071, 1072, 2071, 2073)
    if eid_int in (2071, 2073) and len(body) >= 4:
        rr = body[:4].decode("latin-1", errors="ignore").strip()
        kind = "report" if eid_int == 2071 else "clearance"
        return f"Loco confirms violation {kind} ({rr})", extra
    if eid_int == 1072 and len(body) >= 24:
        m_u = _RE_UNIT_PAIR.match(body, 14)
        if m_u:
            unit = f"{m_u.group(1).decode()} {m_u.group(2).decode()}"
            since_t = _decode_utc_7(body, 24)
            return f"VIOLATION CLEARED: {unit}" + (f" (since {since_t})" if since_t else ""), extra
    if eid_int == 1071 and len(body) >= 12:
        locs = _scan_track_locs(body, 11)
        scan_from = locs[1][1] if len(locs) > 1 else 11
        m_u = _RE_UNIT_PAIR.search(body, scan_from)
        if m_u:
            unit = f"{m_u.group(1).decode()} {m_u.group(2).decode()}"
            lim = " - ".join(f"MP {l[2]:.2f} {l[3]}" for l in locs[:2])
            utc = _decode_utc_7(body, 4)
            extra["violation_unit"] = unit
            return f"VIOLATION {unit}" + (f" | {lim}" if lim else "") + (f" ({utc})" if utc else ""), extra

    # 3. Loco Fault / System Fault Report (2081, 2087)
    if eid_int in (2081, 2087):
        out_fault = _decode_emp_2081_2087(eid_int, body, extra)
        if out_fault:
            return out_fault, extra

    # 4. Track Bulletin (1041) with mandatory crew/foreman privacy redaction
    if eid_int == 1041 and len(body) >= 12:
        out_1041 = _decode_emp_1041(body, extra)
        if out_1041:
            return out_1041, extra
        t0 = None
        for j in range(4, max(4, len(body) - 8)):
            n = body[j]
            if 8 <= n <= 60 and j + 1 + n <= len(body):
                sl = body[j + 1 : j + 1 + n]
                if b"Bulletin" in sl and all(32 <= c < 127 for c in sl):
                    t0 = j
                    break
        if t0 is not None:
            title = body[t0 + 1 : t0 + 1 + body[t0]].decode("latin-1").strip()
            k = t0 + 1 + body[t0]
            lines = []
            while k < len(body) and 1 <= body[k] <= 80 and k + 1 + body[k] <= len(body):
                chunk = body[k + 1 : k + 1 + body[k]]
                if not all(32 <= c < 127 for c in chunk):
                    break
                lines.append(sanitize_emp_text(chunk.decode("latin-1")))
                k += 1 + body[k]
            snippet = " | ".join(ln for ln in lines[:3] if ln)
            return sanitize_emp_text(f"{title}: {snippet}" if snippet else title), extra

    # 5. Position Report (2080) & System State (2010) - targeted offset ECEF only
    if eid_int == 2080 and len(body) >= 44:
        try:
            locs = _scan_track_locs(body, 12)
            tail_idx = len(body) - 32
            if tail_idx >= 12:
                x, y, z = (int.from_bytes(body[q : q + 4], "big", signed=True) / 100.0 for q in (tail_idx + 4, tail_idx + 8, tail_idx + 12))
                lla = _ecef_to_lla(x, y, z)
                mph = body[tail_idx]
                if lla:
                    extra["lat"], extra["lon"] = lla
                    extra["speed_mph"] = float(mph)
                    loc_s = f" MP {locs[0][2]:.2f} {locs[0][3]}" if locs else ""
                    return f"POS {lla[0]:.4f},{lla[1]:.4f} {mph}mph{loc_s}", extra
        except Exception:
            pass

    if eid_int == 2010 and len(body) >= 24:
        ver, j = _read_len_ascii(body, 4)
        if ver is not None and body[j : j + 4] == b"WRE " and j + 15 <= len(body):
            state_hex = body[j + 8 : j + 11].hex()
            _, k = _read_len_ascii(body, j + 11)
            train, k = _read_len_ascii(body, k)
            locs = _scan_track_locs(body, k)
            parts = []
            if train:
                extra["train_name"] = train.strip()
                parts.append(f"train {train.strip()}")
            if locs:
                h_end = locs[0][1]
                parts.append(f"MP {locs[0][2]:.2f} {locs[0][3]}")
                if h_end + 12 <= len(body):
                    x, y, z = (int.from_bytes(body[h_end + q : h_end + q + 4], "big", signed=True) / 100.0 for q in (0, 4, 8))
                    lla = _ecef_to_lla(x, y, z)
                    if lla:
                        extra["lat"], extra["lon"] = lla
                        parts.append(f"{lla[0]:.4f},{lla[1]:.4f}")
            parts.append(f"state {state_hex}")
            return " | ".join(parts), extra

    # 6. Warning (2083) & Interaction (2082)
    if eid_int in (2082, 2083) and len(body) >= 10 and body[4:8] == b"WRE ":
        if eid_int == 2082:
            p_txt, j = _read_len_ascii(body, 8)
            a_txt, _ = _read_len_ascii(body, j) if p_txt else (None, j)
            if p_txt:
                return sanitize_emp_text(f'"{p_txt}" -> {a_txt or "?"}'), extra
        else:
            p_txt = _extract_printable_fields(body[9:], max_items=4)
            if p_txt:
                return f"WARN {p_txt}", extra

    # 7. WIU Status / Subscription (5100, 1500, 1501, 2500, 2501)
    if eid_int in (1500, 1501, 2500, 2501, 5100) and len(body) >= 8:
        if body[:3] == b"\x00\x00\x00":
            w_addr = int.from_bytes(body[3:8], "big")
            if 700000000000 <= w_addr < 800000000000:
                return f"WIU {w_addr:012d}", extra
        w_addr = int.from_bytes(body[:5], "big")
        if 700000000000 <= w_addr < 800000000000:
            return f"WIU {w_addr:012d} ({len(body)}B)", extra

    # 8. Train IDs / Poll Registration (1001, 2020)
    if eid_int == 1001 and len(body) >= 5:
        cnt = body[4]
        ids = []
        pos = 5
        for _ in range(min(cnt, 8)):
            if pos >= len(body):
                break
            n = body[pos]
            if 1 <= n <= 40 and pos + 1 + n <= len(body):
                ids.append(" ".join(body[pos + 1 : pos + 1 + n].decode("latin-1", errors="ignore").split()))
                pos += 1 + n
            else:
                break
        if ids:
            return f"TRAIN ID {', '.join(ids[:4])}", extra

    if eid_int == 2020 and len(body) >= 14:
        ver, j = _read_len_ascii(body, 4)
        if ver and body[j : j + 4] == b"WRE " and j + 7 <= len(body):
            trn, _ = _read_len_ascii(body, j + 7)
            if trn:
                extra["train_name"] = trn.strip()
                return f"REG train {trn.strip()}", extra

    # 8b. Diagnostics Report (2202) with GPS coordinate extraction
    if eid_int == 2202:
        out_2202 = _decode_emp_2202(body, extra)
        if out_2202:
            return out_2202, extra

    # 9. General TLV / printable ASCII extraction (covers 520, 3592, 6005, 10201, 10209, etc.)
    scan_buf = raw_stream if raw_stream and len(raw_stream) > len(body) else body
    txt = _extract_printable_fields(scan_buf[:1024], max_items=4)
    if txt:
        return txt, extra

    if expected_len and len(body) < expected_len:
        return f"{len(body)}/{expected_len} B", extra
    return f"{len(body)} B", extra


# ---------------------------------------------------------------------------
# Stateful Multi-Fragment EMP Reassembler
# ---------------------------------------------------------------------------
class EmpReassembler:
    """Reassembles multi-fragment EMP sessions keyed by (src, dst, ser_no)."""

    def __init__(self, max_sessions: int = 256, session_ttl_sec: float = 45.0):
        self.max_sessions = max(16, int(max_sessions))
        self.session_ttl_sec = max(5.0, float(session_ttl_sec))
        self.sessions: Dict[Tuple[str, str, int], dict] = {}
        self._last_prune_ts: float = 0.0
        self._next_session_uid: int = 0

    @staticmethod
    def make_key(src: Any, dst: Any, ser_no: Any) -> Tuple[str, str, int]:
        try:
            s_no = int(ser_no) & 0xFF
        except (ValueError, TypeError):
            s_no = 0
        return (str(src or ""), str(dst or ""), s_no)

    def has_active_session(self, src: Any, dst: Any, ser_no: Any) -> bool:
        return self.make_key(src, dst, ser_no) in self.sessions

    def is_session_private(self, src: Any, dst: Any, ser_no: Any) -> bool:
        sess = self.sessions.get(self.make_key(src, dst, ser_no))
        return bool(sess and sess.get("private"))

    def prune_stale(self, now: float):
        if (now - self._last_prune_ts) < 2.5:
            return
        self._last_prune_ts = now
        cutoff = now - self.session_ttl_sec
        expired = [k for k, v in self.sessions.items() if v.get("last_ts", 0.0) < cutoff]
        for k in expired:
            del self.sessions[k]
        while len(self.sessions) > self.max_sessions:
            oldest_k = min(self.sessions.keys(), key=lambda k: self.sessions[k].get("last_ts", 0.0))
            del self.sessions[oldest_k]

    def ingest_init(
        self,
        src: Any,
        dst: Any,
        ser_no: Any,
        seq: int,
        emsg_id: str,
        emsg_name: str,
        to_addr: str,
        from_addr: str,
        emp_len: int,
        init_body: bytes,
        private: bool,
        now: float,
    ) -> dict:
        key = self.make_key(src, dst, ser_no)
        self._next_session_uid += 1
        sess = {
            "session_uid": self._next_session_uid,
            "key": key,
            "src_rf": src,
            "dst_rf": dst,
            "ser_no": key[2],
            "emsg_id": str(emsg_id),
            "emsg_name": str(emsg_name or ""),
            "to_addr": str(to_addr or ""),
            "from_addr": str(from_addr or ""),
            "emp_len": max(0, int(emp_len or 0)),
            "private": bool(private),
            "frags": {} if private else {int(seq): bytes(init_body or b"")},
            "first_ts": now,
            "last_ts": now,
            "seq_order": [int(seq)],
        }
        self.sessions[key] = sess
        if len(self.sessions) > self.max_sessions:
            self.prune_stale(now + 3.0)
        return sess

    def ingest_continuation(self, src: Any, dst: Any, ser_no: Any, seq: int, frag_bytes: bytes, now: float) -> Optional[dict]:
        key = self.make_key(src, dst, ser_no)
        sess = self.sessions.get(key)
        if sess is None:
            return None
        sess["last_ts"] = now
        if sess.get("private"):
            return sess
        seq_i = int(seq)
        if seq_i not in sess["frags"]:
            sess["frags"][seq_i] = bytes(frag_bytes or b"")
            sess["seq_order"].append(seq_i)
        elif len(frag_bytes or b"") > len(sess["frags"][seq_i]):
            sess["frags"][seq_i] = bytes(frag_bytes or b"")
        return sess

    @staticmethod
    def assembled_body(sess: dict) -> Tuple[bytes, bool]:
        """Returns (reassembled_body_bytes, is_complete)."""
        if sess.get("private"):
            return b"", False
        ordered = [sess["frags"][k] for k in sorted(sess["frags"].keys())]
        joined = b"".join(ordered)
        target_len = int(sess.get("emp_len") or 0)
        if target_len > 0:
            if len(joined) >= target_len:
                return joined[:target_len], True
            return joined, False
        return joined, True


# ---------------------------------------------------------------------------
# Stateful EMP Conversation Panel (Layout System Element)
# ---------------------------------------------------------------------------
class EmpPanel:
    """Layout panel tracking EMP communications by src/dst pair, alert tier, RSSI, and fade."""

    def __init__(
        self,
        x: int = 0,
        y: int = 28,
        max_len: int = 12,
        width: int = 640,
        height: int = 210,
        config_dir: Optional[str] = None,
    ):
        self.id = "SYS_EMP_PANEL"
        self.elem_type = "emp_panel"
        self.x = x
        self.y = y
        self.max_len = max(1, int(max_len or 12))
        self.width = int(width) if width and int(width) > 0 else 640
        self.height = int(height) if height and int(height) > 0 else 210
        self.tracking_enabled: bool = True
        self.track_only_configured_ids: bool = False
        self._wildcard_tracked: bool = False
        self.fade_timeout_sec: float = 120.0
        self.expire_timeout_sec: float = 900.0
        self.sticky_summary_ttl_sec: float = 90.0
        self.history_maxlen: int = 8
        self.max_conversations: int = 200

        self.red_alert_ids: Set[str] = set(DEFAULT_RED_ALERT_MSG_IDS)
        self.cyan_ids: Set[str] = set(DEFAULT_CYAN_MSG_IDS)
        self.blue_alert_ids: Set[str] = set(DEFAULT_BLUE_ALERT_MSG_IDS)
        self.tracked_ids: Optional[Set[str]] = None

        self.msg_names: Dict[str, str] = load_emp_message_names(config_dir=config_dir)
        self.reassembler = EmpReassembler()
        self.conversations: Dict[str, dict] = {}
        self.total_emp_packets: int = 0
        self._version: int = 0
        self._last_prune_ts: float = 0.0
        self._lock = threading.RLock()

    def configure(
        self,
        tracking_enabled: Optional[bool] = None,
        track_only_configured_ids: Optional[bool] = None,
        tracked_message_ids: Any = None,
        tracked_msg_ids: Any = None,
        red_alert_msg_ids: Any = None,
        cyan_msg_ids: Any = None,
        blue_alert_msg_ids: Any = None,
        fade_timeout_sec: Optional[float] = None,
        expire_timeout_sec: Optional[float] = None,
        sticky_summary_ttl_sec: Optional[float] = None,
        **_ignored_kwargs: Any,
    ):
        if tracking_enabled is not None:
            self.tracking_enabled = bool(tracking_enabled)
        if track_only_configured_ids is not None:
            self.track_only_configured_ids = bool(track_only_configured_ids)
        if red_alert_msg_ids is not None:
            self.red_alert_ids = normalize_id_set(red_alert_msg_ids, DEFAULT_RED_ALERT_MSG_IDS)
        if cyan_msg_ids is not None:
            self.cyan_ids = normalize_id_set(cyan_msg_ids, DEFAULT_CYAN_MSG_IDS)
        if blue_alert_msg_ids is not None:
            self.blue_alert_ids = normalize_id_set(blue_alert_msg_ids, DEFAULT_BLUE_ALERT_MSG_IDS)
        eff_tracked = tracked_message_ids if tracked_message_ids is not None else tracked_msg_ids
        if eff_tracked is not None:
            norm = normalize_id_set(eff_tracked, ())
            if "*" in norm:
                self.tracked_ids = None
                self._wildcard_tracked = True
            else:
                self.tracked_ids = norm
                self._wildcard_tracked = False
        if fade_timeout_sec is not None:
            try:
                self.fade_timeout_sec = max(5.0, float(fade_timeout_sec))
            except (ValueError, TypeError):
                pass
        if expire_timeout_sec is not None:
            try:
                self.expire_timeout_sec = max(self.fade_timeout_sec, float(expire_timeout_sec))
            except (ValueError, TypeError):
                pass
        if sticky_summary_ttl_sec is not None:
            try:
                self.sticky_summary_ttl_sec = max(0.0, float(sticky_summary_ttl_sec))
            except (ValueError, TypeError):
                pass

    def classify_tier(self, emsg_id: str) -> str:
        sid = str(emsg_id).strip()
        if sid in self.red_alert_ids:
            return "red"
        if sid in self.cyan_ids:
            return "cyan"
        if sid in self.blue_alert_ids:
            return "blue"
        return "normal"

    def is_msg_tracked(self, emsg_id: str) -> bool:
        sid = str(emsg_id).strip()
        if _is_shielded_id(sid):
            return False
        if self.tracked_ids is not None:
            return sid in self.tracked_ids
        if self._wildcard_tracked or not self.track_only_configured_ids:
            return True
        return sid in self.red_alert_ids or sid in self.cyan_ids or sid in self.blue_alert_ids

    def is_private_id(self, emsg_id: str) -> bool:
        return _is_shielded_id(emsg_id)

    def resolve_msg_name(self, emsg_id: str, fallback: str = "") -> str:
        sid = str(emsg_id).strip()
        if _is_shielded_id(sid):
            return "Private EMP"
        name = self.msg_names.get(sid)
        if name:
            return name
        if fallback and fallback != "?" and not fallback.isdigit():
            return fallback
        return f"EMP {sid}"

    def prune_stale(self, now: float):
        with self._lock:
            self.reassembler.prune_stale(now)
            if (now - self._last_prune_ts) < 5.0:
                return
            self._last_prune_ts = now
            if self.expire_timeout_sec > 0.0:
                cutoff = now - self.expire_timeout_sec
                stale_keys = [
                    k for k, v in self.conversations.items()
                    if str(v.get("tier", "normal") or "normal").lower() not in PERSISTENT_EMP_TIERS
                    and v.get("last_seen", 0.0) < cutoff
                ]
                for k in stale_keys:
                    del self.conversations[k]
                    self._version += 1

    def _update_rssi(self, rec: dict, rssi_val: float):
        samples = rec.get("rssi_samples")
        if samples is None or not isinstance(samples, deque):
            samples = deque(maxlen=20)
            rec["rssi_samples"] = samples
        samples.append(rssi_val)
        rec["last_rssi"] = round(rssi_val, 1)
        rec["avg_rssi"] = round(sum(samples) / len(samples), 1)
        if rssi_val > rec.get("high_watermark_rssi", -120.0):
            rec["high_watermark_rssi"] = round(rssi_val, 1)

    def _upsert_conversation(
        self,
        sess: dict,
        body: bytes,
        complete: bool,
        rssi_val: float,
        channel: int,
        loco_id: Optional[str],
        now: float,
        raw_stream: Optional[bytes] = None,
    ) -> dict:
        emsg_id = sess["emsg_id"]
        emsg_name = self.resolve_msg_name(emsg_id, sess.get("emsg_name", ""))
        src_lbl = format_emp_endpoint(sess.get("from_addr"), sess.get("src_rf"))
        dst_lbl = format_emp_endpoint(sess.get("to_addr"), sess.get("dst_rf"))
        conv_key = f"{src_lbl}->{dst_lbl}"
        tier = self.classify_tier(emsg_id)

        if sess.get("private"):
            summary_txt = "crew/personal message: data withheld"
            extra = {}
        else:
            summary_txt, extra = summarize_emp_body(
                emsg_id,
                emsg_name,
                body,
                raw_stream=raw_stream,
                to_addr=sess.get("to_addr", ""),
                from_addr=sess.get("from_addr", ""),
                expected_len=sess.get("emp_len"),
            )

        with self._lock:
            rec = self.conversations.get(conv_key)
            if rec is None:
                if len(self.conversations) >= self.max_conversations:
                    oldest_k = min(
                        self.conversations.keys(),
                        key=lambda k: (
                            1 if str(self.conversations[k].get("tier", "normal") or "normal").lower() in PERSISTENT_EMP_TIERS else 0,
                            self.conversations[k].get("last_seen", 0.0),
                        ),
                    )
                    del self.conversations[oldest_k]
                rec = {
                    "conv_key": conv_key,
                    "src": src_lbl,
                    "dst": dst_lbl,
                    "from_addr": sess.get("from_addr", ""),
                    "to_addr": sess.get("to_addr", ""),
                    "src_rf": sess.get("src_rf"),
                    "dst_rf": sess.get("dst_rf"),
                    "rssi_samples": deque(maxlen=20),
                    "high_watermark_rssi": -120.0,
                    "packet_count": 0,
                    "first_seen": now,
                    "recent_ids": deque(maxlen=6),
                    "recent_msgs": deque(maxlen=self.history_maxlen),
                }
                self.conversations[conv_key] = rec
            elif not isinstance(rec.get("recent_msgs"), deque):
                rec["recent_msgs"] = deque(maxlen=self.history_maxlen)

            sess_uid = sess.get("session_uid")
            ser_no_i = int(sess.get("ser_no", 0) or 0)
            new_lat = round(float(extra["lat"]), 6) if (extra and extra.get("lat") is not None) else None
            new_lon = round(float(extra["lon"]), 6) if (extra and extra.get("lon") is not None) else None

            # Record non-private message into bounded in-memory per-link ring buffer
            if not sess.get("private"):
                hist_entry = {
                    "_session_uid": sess_uid,
                    "ts": round(float(now), 3),
                    "emsg_id": emsg_id,
                    "emsg_name": emsg_name,
                    "tier": tier,
                    "summary": summary_txt,
                    "complete": bool(complete),
                    "ser_no": ser_no_i,
                    "channel": int(channel or 0),
                    "rssi": round(float(rssi_val), 1),
                }
                if new_lat is not None and new_lon is not None:
                    hist_entry["lat"] = new_lat
                    hist_entry["lon"] = new_lon
                recent_q = rec["recent_msgs"]
                if (
                    recent_q
                    and sess_uid is not None
                    and recent_q[0].get("_session_uid") == sess_uid
                ):
                    recent_q[0] = hist_entry
                elif (
                    recent_q
                    and sess_uid is None
                    and recent_q[0].get("emsg_id") == emsg_id
                    and recent_q[0].get("ser_no") == ser_no_i
                    and not recent_q[0].get("complete", True)
                ):
                    recent_q[0] = hist_entry
                else:
                    recent_q.appendleft(hist_entry)

            # Sticky signal priority: prevent acks/confirmations/routine chatter from clobbering substantive reports
            is_ack_new = is_emp_ack_or_confirmation(emsg_id, emsg_name, summary_txt)
            new_rank = compute_emp_signal_rank(emsg_id, emsg_name, summary_txt, tier, complete=bool(complete))
            cur_rank = rec.get("sticky_rank")
            sticky_uid = rec.get("sticky_session_uid")
            same_sticky_session = bool(sess_uid is not None and sticky_uid is not None and sess_uid == sticky_uid)
            sticky_age = now - float(rec.get("sticky_ts", now) or now)
            promote_headline = (
                cur_rank is None
                or same_sticky_session
                or new_rank >= int(cur_rank)
                or (int(cur_rank) < 25 and sticky_age > self.sticky_summary_ttl_sec)
                or (not is_ack_new and int(cur_rank) <= 15 and new_rank >= 15)
            )

            prev_emsg_id = rec.get("emsg_id")
            if promote_headline:
                rec["emsg_id"] = emsg_id
                rec["emsg_name"] = emsg_name
                rec["tier"] = tier
                rec["summary"] = summary_txt
                rec["sticky_summary"] = summary_txt
                rec["sticky_rank"] = new_rank
                rec["sticky_ts"] = now
                rec["sticky_session_uid"] = sess_uid
                rec["sticky_superseded"] = False
                rec["complete"] = bool(complete)
                if extra:
                    rec["extra"] = extra
                if new_lat is not None and new_lon is not None:
                    rec["lat"] = new_lat
                    rec["lon"] = new_lon
                    rec["gps_emsg_id"] = emsg_id
                elif prev_emsg_id != emsg_id and rec.get("gps_emsg_id") != emsg_id:
                    rec.pop("lat", None)
                    rec.pop("lon", None)
                    rec.pop("gps_emsg_id", None)
            else:
                sticky_base = str(rec.get("sticky_summary") or rec.get("summary") or emsg_name)
                followup_tag = "Confirm" if ("confirm" in (emsg_name + " " + summary_txt).lower()) else (
                    "Ack" if is_ack_new else (summary_txt or emsg_name)
                )
                if len(followup_tag) > 36:
                    followup_tag = followup_tag[:33].rstrip() + "..."
                rec["summary"] = f"{sticky_base} | +E{emsg_id} {followup_tag}".strip()
                rec["sticky_superseded"] = True
                if new_lat is not None and new_lon is not None:
                    rec["lat"] = new_lat
                    rec["lon"] = new_lon
                    rec["gps_emsg_id"] = emsg_id

            rec["frags_count"] = len(sess.get("frags") or {})
            rec["last_seen"] = now
            rec["channel"] = int(channel or 0)
            rec["packet_count"] = int(rec.get("packet_count", 0)) + 1
            rec["ser_no"] = ser_no_i
            if loco_id:
                rec["loco_id"] = loco_id
            if not rec["recent_ids"] or rec["recent_ids"][0] != emsg_id:
                rec["recent_ids"].appendleft(emsg_id)
            self._update_rssi(rec, rssi_val)
            self.total_emp_packets += 1
            self._version += 1
        return extra

    def handle_parsed_packet(self, parsed_pkt: dict, now: Optional[float] = None) -> Optional[dict]:
        """Processes a parsed packet from parse_packets.py; handles privacy, reassembly, tracking & loco info.

        Returns optional metadata dict (including redacted status / extra loco info) if processed cleanly.
        """
        if not isinstance(parsed_pkt, dict):
            return None
        ts = float(now if now is not None else parsed_pkt.get("timestamp", time.time()))
        self.prune_stale(ts)

        src = parsed_pkt.get("_src_", parsed_pkt.get("_node_id_"))
        dst = parsed_pkt.get("_dst_")
        ser_no = parsed_pkt.get("_ser_no_")
        seq = parsed_pkt.get("_seq_", 0)
        emsg_raw = parsed_pkt.get("_emsg_")
        rssi_val = float(parsed_pkt.get("rssi", -75.0) or -75.0)
        ch = int(parsed_pkt.get("Channel", parsed_pkt.get("channel_meta", 0)) or 0)

        # Case A: Initial EMP header packet parsed by config/emp_rules.json
        if emsg_raw is not None:
            emsg_id = str(emsg_raw).strip()
            to_addr = str(parsed_pkt.get("_emp_to_") or "").strip()
            from_addr = str(parsed_pkt.get("_emp_from_") or "").strip()
            emsg_name = self.resolve_msg_name(emsg_id, str(parsed_pkt.get("_emsg_name_") or ""))
            parsed_pkt["_emsg_name_"] = emsg_name

            is_priv = self.is_private_id(emsg_id)
            if not is_priv and emsg_id == "1041":
                raw_txt = f"{to_addr} {from_addr} " + bytes(
                    x & 0xFF for x in (parsed_pkt.get("_emp_rest_bytes_") or ()) if isinstance(x, int)
                ).decode("latin-1", errors="ignore")
                if re.search(r"(?i)foreman|\bEIC\b|employee in charge", raw_txt):
                    # Redact foreman/EIC names inside scroll text while permitting sanitized bulletin tracking
                    if parsed_pkt.get("_scroll_ptc_"):
                        parsed_pkt["_scroll_ptc_"] = sanitize_emp_text(parsed_pkt["_scroll_ptc_"])

            if is_priv:
                redact_private_emp_packet(parsed_pkt, emsg_id, emsg_name)

            # Extract locomotive ID even if packet uses either From or To address
            loco_id = parsed_pkt.get("_loco_")
            if not loco_id:
                loco_id, loco_raw, loco_idx = extract_loco_from_emp_addrs(from_addr, to_addr)
                if loco_id:
                    parsed_pkt["_loco_"] = loco_id
                    parsed_pkt["_loco_raw_"] = loco_raw
                    parsed_pkt["_loco_idx_"] = loco_idx
                    parsed_pkt["is_locomotive"] = True

            # Make TrainScroller's _addr_ parser work seamlessly when emp_rules matched before loco_rules
            if not parsed_pkt.get("_addr_") and (from_addr or to_addr) and not is_priv:
                parsed_pkt["_addr_"] = f"{from_addr}\x00{to_addr}\x00"

            rest_raw = bytes(
                x & 0xFF for x in (parsed_pkt.get("_emp_rest_bytes_") or ()) if isinstance(x, int)
            )
            init_body = rest_raw[10:] if len(rest_raw) > 10 else b""
            emp_len = int(parsed_pkt.get("_emp_len_") or 0)
            try:
                seq_i = int(seq or 0)
            except (ValueError, TypeError):
                seq_i = 0

            sess = self.reassembler.ingest_init(
                src=src,
                dst=dst,
                ser_no=ser_no,
                seq=seq_i,
                emsg_id=emsg_id,
                emsg_name=emsg_name,
                to_addr=to_addr,
                from_addr=from_addr,
                emp_len=emp_len,
                init_body=init_body,
                private=is_priv,
                now=ts,
            )

            if is_priv:
                return {"private": True, "emsg_id": emsg_id, "tracked": False}

            if not self.tracking_enabled or not self.is_msg_tracked(emsg_id):
                return {"private": is_priv, "emsg_id": emsg_id, "tracked": False}

            body, complete = self.reassembler.assembled_body(sess)
            extra = self._upsert_conversation(
                sess=sess,
                body=body,
                complete=complete,
                rssi_val=rssi_val,
                channel=ch,
                loco_id=loco_id,
                now=ts,
                raw_stream=rest_raw if not is_priv else None,
            )
            if extra:
                parsed_pkt["_emp_extra_"] = extra
                parsed_pkt["_emp_summary_"] = self.conversations.get(
                    f"{format_emp_endpoint(from_addr, src)}->{format_emp_endpoint(to_addr, dst)}", {}
                ).get("summary", "")
            return {
                "private": is_priv,
                "emsg_id": emsg_id,
                "emsg_name": emsg_name,
                "tier": self.classify_tier(emsg_id),
                "tracked": True,
                "extra": extra,
            }

        # Case B: Continuation fragment falling through to generic x70_rules.json (_emp_tail_)
        emp_tail = parsed_pkt.get("_emp_tail_")
        if isinstance(emp_tail, list) and len(emp_tail) >= 6:
            # Byte layout starting at offset 8 from x70_rules (_node_id_ was bytes 5..7 = _src_):
            # tail[0:3] = _dst_ (24b), tail[3] = _ser_no_, tail[4] = _seq_, tail[5] = _pri_sgm_, tail[6:] = body continuation
            frag_dst = (int(emp_tail[0]) << 16) | (int(emp_tail[1]) << 8) | int(emp_tail[2])
            frag_ser = int(emp_tail[3])
            frag_seq = int(emp_tail[4])
            if frag_seq <= 0:
                return None
            if not self.reassembler.has_active_session(src, frag_dst, frag_ser):
                return None
            if self.reassembler.is_session_private(src, frag_dst, frag_ser):
                redact_private_emp_packet(parsed_pkt, "?", "Private Fragment")
                return {"private": True, "tracked": False}
            if not self.tracking_enabled:
                return None
            frag_bytes = bytes(int(x) & 0xFF for x in emp_tail[6:])
            sess = self.reassembler.ingest_continuation(src, frag_dst, frag_ser, frag_seq, frag_bytes, ts)
            if sess is None or not self.is_msg_tracked(sess["emsg_id"]):
                return None
            body, complete = self.reassembler.assembled_body(sess)
            loco_id, _, _ = extract_loco_from_emp_addrs(sess.get("from_addr", ""), sess.get("to_addr", ""))
            extra = self._upsert_conversation(
                sess=sess,
                body=body,
                complete=complete,
                rssi_val=rssi_val,
                channel=ch,
                loco_id=loco_id,
                now=ts,
            )
            conv_key_c = f"{format_emp_endpoint(sess.get('from_addr'), src)}->{format_emp_endpoint(sess.get('to_addr'), frag_dst)}"
            if loco_id and not parsed_pkt.get("_loco_"):
                parsed_pkt["_loco_"] = loco_id
                parsed_pkt["is_locomotive"] = True
                if not parsed_pkt.get("_addr_") and (sess.get("from_addr") or sess.get("to_addr")):
                    parsed_pkt["_addr_"] = f"{sess.get('from_addr', '')}\x00{sess.get('to_addr', '')}\x00"
            if parsed_pkt.get("_emsg_") is None:
                parsed_pkt["_emsg_"] = sess["emsg_id"]
                parsed_pkt["_emsg_name_"] = sess["emsg_name"]
            if extra:
                parsed_pkt["_emp_extra_"] = extra
                parsed_pkt["_emp_summary_"] = self.conversations.get(conv_key_c, {}).get("summary", "")
            return {
                "private": False,
                "emsg_id": sess["emsg_id"],
                "emsg_name": sess["emsg_name"],
                "tier": self.classify_tier(sess["emsg_id"]),
                "tracked": True,
                "extra": extra,
            }
        return None

    def delete_conversation(self, conv_key: str) -> dict:
        """Deletes a tracked EMP conversation row from the panel."""
        ck = str(conv_key or "").strip()
        if not ck:
            return {"ok": False, "deleted": False, "conv_key": "", "error": "Missing conversation key"}
        with self._lock:
            target_k = ck if ck in self.conversations else ck.replace(" -> ", "->")
            if target_k not in self.conversations:
                return {"ok": False, "deleted": False, "conv_key": ck, "error": "Conversation not found"}
            self.conversations.pop(target_k, None)
            self._version += 1
        return {"ok": True, "deleted": True, "conv_key": target_k}

    def get_conversation_history(self, conv_key: str) -> dict:
        """Returns bounded in-memory message history for a specific EMP link (newest first)."""
        ck = str(conv_key or "").strip()
        with self._lock:
            rec = self.conversations.get(ck) if ck else None
            if rec is None and ck:
                # Allow display-formatted lookup ("src -> dst" vs stored "src->dst")
                norm_ck = ck.replace(" -> ", "->")
                rec = self.conversations.get(norm_ck)
            if rec is None:
                return {
                    "ok": False,
                    "error": "Conversation not found or expired",
                    "conv_key": ck,
                    "entries": [],
                }
            clean_entries: List[dict] = []
            for item in list(rec.get("recent_msgs") or ()):
                entry_out = {
                    "ts": item.get("ts", 0.0),
                    "emsg_id": item.get("emsg_id", ""),
                    "emsg_name": item.get("emsg_name", ""),
                    "tier": item.get("tier", "normal"),
                    "summary": item.get("summary", ""),
                    "complete": bool(item.get("complete", True)),
                    "ser_no": int(item.get("ser_no", 0) or 0),
                    "channel": int(item.get("channel", 0) or 0),
                    "rssi": item.get("rssi"),
                }
                if item.get("lat") is not None and item.get("lon") is not None:
                    entry_out["lat"] = item["lat"]
                    entry_out["lon"] = item["lon"]
                clean_entries.append(entry_out)
            return {
                "ok": True,
                "conv_key": rec.get("conv_key", ck),
                "src": rec.get("src", ""),
                "dst": rec.get("dst", ""),
                "loco_id": rec.get("loco_id"),
                "packet_count": int(rec.get("packet_count", 0) or 0),
                "sticky_emsg_id": rec.get("emsg_id", ""),
                "sticky_superseded": bool(rec.get("sticky_superseded", False)),
                "entries": clean_entries,
            }

    def to_state_dict(self, now: Optional[float] = None) -> dict:
        ts_now = float(now if now is not None else time.time())
        with self._lock:
            ordered = sorted(
                self.conversations.values(),
                key=lambda r: r.get("last_seen", 0.0),
                reverse=True,
            )
            entries = []
            last_ts = 0.0
            for rec in ordered:
                ls = float(rec.get("last_seen", 0.0) or 0.0)
                if ls > last_ts:
                    last_ts = ls
                age = max(0.0, ts_now - ls)
                tier_l = str(rec.get("tier", "normal") or "normal").lower()
                is_persistent = tier_l in PERSISTENT_EMP_TIERS
                fade_frac = 0.0 if is_persistent else min(1.0, age / max(1.0, self.fade_timeout_sec))
                entries.append({
                    "conv_key": rec["conv_key"],
                    "src": rec["src"],
                    "dst": rec["dst"],
                    "from_addr": rec.get("from_addr", ""),
                    "to_addr": rec.get("to_addr", ""),
                    "src_rf": rec.get("src_rf"),
                    "dst_rf": rec.get("dst_rf"),
                    "emsg_id": rec.get("emsg_id", ""),
                    "emsg_name": rec.get("emsg_name", ""),
                    "tier": rec.get("tier", "normal"),
                    "persistent": is_persistent,
                    "summary": rec.get("summary", ""),
                    "complete": bool(rec.get("complete", True)),
                    "frags_count": int(rec.get("frags_count", 1)),
                    "packet_count": int(rec.get("packet_count", 0)),
                    "channel": int(rec.get("channel", 0)),
                    "loco_id": rec.get("loco_id"),
                    "recent_ids": list(rec.get("recent_ids") or ()),
                    "history_count": len(rec.get("recent_msgs") or ()),
                    "has_sticky_followup": bool(rec.get("sticky_superseded", False)),
                    "last_seen": round(ls, 3),
                    "first_seen": round(float(rec.get("first_seen", ls)), 3),
                    "age_sec": round(age, 1),
                    "fade_frac": round(fade_frac, 3),
                    "avg_rssi": rec.get("avg_rssi"),
                    "last_rssi": rec.get("last_rssi"),
                    "high_watermark_rssi": rec.get("high_watermark_rssi"),
                    "lat": rec.get("lat"),
                    "lon": rec.get("lon"),
                })
            return {
                "id": self.id,
                "elem_type": self.elem_type,
                "label": "EMP MONITOR",
                "x": self.x,
                "y": self.y,
                "max_len": self.max_len,
                "width": self.width,
                "height": self.height,
                "tracking_enabled": self.tracking_enabled,
                "fade_timeout_sec": self.fade_timeout_sec,
                "total_conversations": len(entries),
                "packets_received": self.total_emp_packets,
                "last_packet_ts": last_ts,
                "entries": entries,
                "last_status": (
                    f"{len(entries)} EMP Links ({self.total_emp_packets} pkts)"
                    if self.tracking_enabled
                    else "EMP Tracking DISABLED"
                ),
            }
