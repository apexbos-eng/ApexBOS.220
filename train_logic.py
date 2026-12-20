# -*- coding: utf-8 -*-
"""
train_logic.py - Unified Train Tracking & Inference Engine (v26.117.2)

Shared train tracking and inference logic used by DispatcherEngine and ApexBOSCreator:
1. Lined up path detection (>1 segments indicating go & green) -> Potential train.
2. Review potential trains: discard new potential train if another train already exists
   on any part of this continuous path going in the same direction.
3. First signal drops to restricted -> Status transitions to "Inferred", expects next signal.
4. Next signal drops to restricted -> Status transitions to "Confirmed". If GPS available
   for both initial and current signals, estimate speed in MPH; otherwise "-.-MPH".
5. Dropping any signal other than the expected next signal on the same path going the
   same direction does not create a new train; keeps existing train and watches expected signal.
6. Opposite direction signal drops are ignored.
7. Downstream signals monitored and evaluated sequentially one at a time.
8. Multiple independent paths and multiple trains tracked concurrently.
9. If next signal lacks GPS, maintain the last estimated speed.
10. User-assigned Train ID and Name; matching _node_id_ in packet sets RX indicator;
    '_speed_' in packet updates train speed.
11. Timeout starts when next signal in lined path stops receiving updates or train reaches
    edge of layout -> dims train on layout and scroller. If next signal drops during countdown,
    train resumes motion and reactivates. Otherwise deletes train when timeout expires.
"""

import re
import threading
from collections import deque
from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple, Any, Set
import math
import time
from datetime import datetime, timezone, timedelta
from version import VERSION
try:
    from parse_packets import sanitize_loco_name, parse_loco_address_match
except ImportError:
    def sanitize_loco_name(raw: Any) -> str:
        if raw is None:
            return ""
        s = re.sub(r"[^A-Za-z0-9_\- ]+", "", str(raw).replace("\ufffd", ""))
        return re.sub(r"\s+", " ", s).strip(" _-").upper()

    def parse_loco_address_match(text: Any, require_digits: bool = False):
        return ("", "", "")

# Train source labels displayed in Engine, Viewer, Creator, and Train Scroller
TRAIN_SOURCE_PTC = "PTC Inferred"
TRAIN_SOURCE_EMP = "EMP"
TRAIN_SOURCE_HOT_EOT = "HOT/EOT"
TRAIN_SOURCE_DPU = "DPU"
TRAIN_SOURCE_HOT_EOT_DPU = "HOT/EOT/DPU"
TRAIN_SOURCE_OBSERVED = "Observed"
TRAIN_SOURCE_LOCO = "PTC Loco"

# RF train lifecycle & correlation parameters
RF_TRAIN_TIMEOUT_SEC = 420.0        # 7 minutes of inactivity -> delete EOT/HOT or DPU train
MAX_SIGNAL_HISTORY_ENTRIES = 60     # Bounded per-train signal path history limit
RF_BOARD_MIN_PACKETS = 2            # Minimum confirmed valid packets before promoting HOT/EOT/DPU onto Train Board
RF_CORRELATION_WINDOW_SEC = 12.0    # Max lag for DPU brake/pressure change -> EOT response
RF_MOTION_CORR_WINDOW_SEC = 15.0    # Max lag for DPU traction/stop change -> EOT motion change
RF_RSSI_WINDOW_SIZE = 10            # Sliding average RSSI sample window
RF_RSSI_MAX_AGE_SEC = 180.0         # Drop RSSI samples older than 3 min from trend window
RF_RSSI_TREND_THRESH_DB = 1.5       # +/- dB shift between older & newer half -> Towards / Away


def compute_train_fade_factor(age_sec: float, max_age_sec: float = RF_TRAIN_TIMEOUT_SEC) -> float:
    """
    Returns a normalized fade factor in [0.0, 1.0]:
      0.0 = brand-new packet (full brightness)
      1.0 = reached inactivity expiration (fully faded)
    """
    if max_age_sec <= 0.0:
        return 0.0
    return max(0.0, min(1.0, float(age_sec) / float(max_age_sec)))


def fade_rgb_by_age(
    base_rgb: Tuple[int, int, int],
    age_sec: float,
    max_age_sec: float = RF_TRAIN_TIMEOUT_SEC,
    target_rgb: Tuple[int, int, int] = (78, 84, 96),
) -> Tuple[int, int, int]:
    """Smoothly fades a base RGB color toward muted slate based on time since last packet."""
    f = compute_train_fade_factor(age_sec, max_age_sec)
    # Mild curve keeps freshly-active trains bright and smoothly dims them across minutes 1..7
    w = f ** 0.85
    return (
        int(round(base_rgb[0] + (target_rgb[0] - base_rgb[0]) * w)),
        int(round(base_rgb[1] + (target_rgb[1] - base_rgb[1]) * w)),
        int(round(base_rgb[2] + (target_rgb[2] - base_rgb[2]) * w)),
    )


_HAS_DATETIME_FROMISOFORMAT = hasattr(datetime, "fromisoformat")
_RE_ISO_OFFSET = re.compile(r"([+-])(\d{2}):?(\d{2})$")


def _parse_iso_timestamp(ts_str: str) -> float:
    s = ts_str.strip()
    if _HAS_DATETIME_FROMISOFORMAT:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    tzinfo = None
    if s.endswith("Z"):
        tzinfo = timezone.utc
        s = s[:-1]
    else:
        m_off = _RE_ISO_OFFSET.search(s)
        if m_off:
            sign = 1 if m_off.group(1) == "+" else -1
            tzinfo = timezone(sign * timedelta(hours=int(m_off.group(2)), minutes=int(m_off.group(3))))
            s = s[:m_off.start()]
    s = s.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            if tzinfo is not None:
                dt = dt.replace(tzinfo=tzinfo)
            return dt.timestamp()
        except ValueError:
            continue
    raise ValueError(f"Invalid isoformat string: {ts_str!r}")


def _coerce_packet_ts(raw_ts: Any) -> float:
    if isinstance(raw_ts, (int, float)) and float(raw_ts) > 0.0:
        return float(raw_ts)
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            return float(raw_ts)
        except ValueError:
            try:
                return _parse_iso_timestamp(raw_ts)
            except Exception:
                pass
    return time.time()


def _format_dpu_short_power(power: Optional[str]) -> str:
    p = str(power or "").strip().upper()
    if not p:
        return "---"
    if p == "IDLE":
        return "Idle"
    if p == "IDLMD":
        return "IdlMd"
    if p == "SETOT":
        return "SetOut"
    if p == "BSTUP":
        return "DBSet"
    if p.startswith("B") and len(p) >= 2:
        try:
            return f"DB{float(p[1:]):.1f}"
        except ValueError:
            return p[:6]
    return p[:6]


TRAIN_BOARD_SORTABLE_COLS = ("source", "name", "spd_pwr", "dir", "sig", "trd", "recent")
TRAIN_BOARD_DEFAULT_DESC: Dict[str, bool] = {
    "source": False,
    "name": False,
    "spd_pwr": True,
    "dir": False,
    "sig": True,
    "trd": True,
    "recent": True,
}


def cycle_train_board_sort(
    cur_col: Optional[str],
    cur_desc: bool,
    clicked_col: str,
) -> Tuple[Optional[str], bool]:
    """
    Cycles Train Board sort state on click:
      - Inactive column -> activate in natural direction (desc for SIG/TRD/SPD/Recent, asc for Source/Name/DIR)
      - Same column (1st direction) -> reverse direction
      - Same column (2nd direction) -> reset to None (pinned stable board_order)
    """
    col = str(clicked_col or "").strip().lower()
    if col not in TRAIN_BOARD_SORTABLE_COLS:
        return cur_col, cur_desc
    default_desc = TRAIN_BOARD_DEFAULT_DESC.get(col, False)
    if cur_col != col:
        return col, default_desc
    if bool(cur_desc) == default_desc:
        return col, (not default_desc)
    return None, False


def _natural_sort_key(text: str) -> Tuple[Tuple[int, Any], ...]:
    parts = re.split(r"(\d+)", str(text or ""))
    out: List[Tuple[int, Any]] = []
    for p in parts:
        if not p:
            continue
        if p.isdigit():
            out.append((0, int(p)))
        else:
            out.append((1, p.lower()))
    return tuple(out)


def is_train_visible_on_board(trn: dict) -> bool:
    """
    Returns False for un-dropped 'Potential' corridors and bare hardware occupancy;
    returns True for Tentative ('Inferred') and Confirmed inference trains (so Tentative
    trains appear on the Train Board and can be deleted manually) and all other train types.
    """
    if not isinstance(trn, dict):
        return False
    if trn.get("is_hw_occupancy_only"):
        return False
    if trn.get("is_rf_train") or trn.get("is_observed"):
        return True
    src = str(trn.get("train_source") or trn.get("source") or TRAIN_SOURCE_PTC)
    if src != TRAIN_SOURCE_PTC:
        return True
    st = str(trn.get("status") or trn.get("state") or "")
    return st in ("Inferred", "Confirmed")


def is_train_tagged_on_layout(trn: dict) -> bool:
    """
    Returns False for unconfirmed inference trains ('Potential' or 'Inferred');
    returns True for confirmed inference trains and all other train types
    (HOT/EOT, DPU, HOT/EOT/DPU, EMP, PTC Loco, Observed) when drawing layout tags.
    """
    if not isinstance(trn, dict):
        return False
    if trn.get("is_hw_occupancy_only"):
        return False
    if trn.get("is_rf_train") or trn.get("is_observed"):
        return True
    src = str(trn.get("train_source") or trn.get("source") or TRAIN_SOURCE_PTC)
    if src != TRAIN_SOURCE_PTC:
        return True
    st = str(trn.get("status") or trn.get("state") or "")
    return st == "Confirmed"


def _train_source_sort_badge(trn: dict) -> str:
    src = str(trn.get("train_source") or TRAIN_SOURCE_PTC)
    if src in (TRAIN_SOURCE_HOT_EOT_DPU, TRAIN_SOURCE_HOT_EOT, TRAIN_SOURCE_DPU, TRAIN_SOURCE_EMP, TRAIN_SOURCE_OBSERVED, TRAIN_SOURCE_LOCO):
        return src
    st = str(trn.get("status") or "Confirmed")
    return "PTC Cnf" if st == "Confirmed" else "PTC Inf"


def _train_spd_pwr_sort_value(trn: dict) -> Optional[Tuple[int, float]]:
    spd_mph = trn.get("speed_mph")
    if isinstance(spd_mph, (int, float)):
        return (1, float(spd_mph))
    raw = str(trn.get("speed_str") or trn.get("dpu_power") or "").strip().upper()
    if not raw or raw in ("---", "-.-MPH", "-.- MPH", "UNK.", "UNK", "UNKNOWN", "N/A"):
        return None
    m_mph = re.match(r"^(-?\d+(?:\.\d+)?)\s*MPH$", raw)
    if m_mph:
        return (1, float(m_mph.group(1)))
    if raw in ("IDLE", "IDLMD", "SETOT", "SETOUT"):
        return (0, 0.0)
    if raw in ("BSTUP", "DBSET"):
        return (0, -0.001)
    if raw.startswith("N") and raw[1:].isdigit():
        return (0, float(int(raw[1:])))
    if raw.startswith("DB") and len(raw) > 2:
        try:
            return (0, -max(0.01, float(raw[2:])))
        except ValueError:
            return None
    if raw.startswith("B") and len(raw) > 1:
        try:
            return (0, -max(0.01, float(raw[1:])))
        except ValueError:
            return None
    try:
        return (1, float(raw))
    except ValueError:
        return None


def sort_train_board_rows(
    trains: List[dict],
    sort_col: Optional[str] = None,
    sort_desc: bool = False,
) -> List[dict]:
    """
    Sorts Train Board rows by the selected column (`source`, `name`, `spd_pwr`, `dir`, `sig`, `trd`, `recent`)
    or returns rows in pinned stable `board_order` when `sort_col` is None.
    Rows with missing/unknown values for numeric/directional columns always stay at the bottom.
    """
    base = sorted(
        list(trains or []),
        key=lambda r: (int(r.get("board_order", 0)), float(r.get("created_ts", 0.0))),
    )
    if not sort_col or sort_col not in TRAIN_BOARD_SORTABLE_COLS:
        return base

    if sort_col == "recent":
        return sorted(
            base,
            key=lambda r: float(r.get("last_packet_ts") or r.get("updated_ts") or r.get("created_ts") or 0.0),
            reverse=bool(sort_desc),
        )

    if sort_col == "source":
        return sorted(
            base,
            key=lambda r: _train_source_sort_badge(r).lower(),
            reverse=bool(sort_desc),
        )

    if sort_col == "name":
        def _disp_name(r: dict) -> str:
            dn = str(r.get("assigned_name") or r.get("train_name") or "TRN")
            if r.get("assigned_id"):
                dn = f"{dn} (#{r['assigned_id']})"
            return dn
        return sorted(
            base,
            key=lambda r: _natural_sort_key(_disp_name(r)),
            reverse=bool(sort_desc),
        )

    present: List[Tuple[Any, dict]] = []
    missing: List[dict] = []

    if sort_col == "spd_pwr":
        for r in base:
            v = _train_spd_pwr_sort_value(r)
            if v is None:
                missing.append(r)
            else:
                present.append((v, r))
    elif sort_col == "dir":
        for r in base:
            d = str(r.get("direction") or "").strip().upper()
            if not d or d in ("---", "NONE", "UNK", "UNKNOWN"):
                missing.append(r)
            else:
                present.append((d, r))
    elif sort_col == "sig":
        for r in base:
            sig = r.get("rssi_avg")
            if sig is None:
                sig = r.get("rssi_dbfs")
            if sig is None:
                missing.append(r)
            else:
                try:
                    present.append((float(sig), r))
                except (ValueError, TypeError):
                    missing.append(r)
    elif sort_col == "trd":
        trend_rank = {"TOWARDS": 3, "STEADY": 2, "AWAY": 1}
        for r in base:
            tc = str(r.get("rssi_trend") or "NONE").strip().upper()
            rk = trend_rank.get(tc)
            if rk is None:
                missing.append(r)
            else:
                delta = float(r.get("rssi_delta_db") or 0.0)
                present.append(((rk, delta), r))
    else:
        return base

    present.sort(key=lambda item: item[0], reverse=bool(sort_desc))
    return [r for _, r in present] + missing

OPPOSITE_DIR: Dict[str, str] = {
    "E": "W", "W": "E",
    "N": "S", "S": "N",
    "NE": "SW", "SW": "NE",
    "NW": "SE", "SE": "NW",
}

COMPATIBLE_DIRS: Dict[str, Tuple[str, ...]] = {
    "E": ("E", "NE", "SE"),
    "W": ("W", "NW", "SW"),
    "N": ("N", "NE", "NW"),
    "S": ("S", "SE", "SW"),
    "NE": ("NE", "E", "N"),
    "NW": ("NW", "W", "N"),
    "SE": ("SE", "E", "S"),
    "SW": ("SW", "W", "S"),
}


def haversine_miles(pos1: Tuple[float, float], pos2: Tuple[float, float]) -> float:
    """Calculate great-circle distance between two (lat, lon) points in miles."""
    try:
        lat1, lon1 = math.radians(float(pos1[0])), math.radians(float(pos1[1]))
        lat2, lon2 = math.radians(float(pos2[0])), math.radians(float(pos2[1]))
    except (ValueError, TypeError, IndexError):
        return 0.0
    r_miles = 3958.8
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r_miles * c


def get_signal_gps(sig: Any, elements: Optional[Dict[str, Any]] = None) -> Optional[Tuple[float, float]]:
    """Resolve GPS coordinates for a signal element."""
    if not sig:
        return None
    raw_gps = getattr(sig, "gps", None)
    if raw_gps:
        try:
            return (float(raw_gps[0]), float(raw_gps[1]))
        except (ValueError, TypeError, IndexError):
            pass
    # Fallback: check protects_element or rear_element track GPS if available
    if elements:
        for tid in (getattr(sig, "protects_element", None), getattr(sig, "rear_element", None)):
            if tid and tid in elements:
                t_el = elements[tid]
                t_gps = getattr(t_el, "gps", None)
                if t_gps:
                    try:
                        return (float(t_gps[0]), float(t_gps[1]))
                    except (ValueError, TypeError, IndexError):
                        pass
    return None


def get_element_gps_any(el: Any, elements: Optional[Dict[str, Any]] = None) -> Optional[Tuple[float, float]]:
    """Resolve GPS coordinates for any layout element (signal, track segment, turnout)."""
    if not el:
        return None
    raw_gps = getattr(el, "gps", None)
    if raw_gps:
        try:
            return (float(raw_gps[0]), float(raw_gps[1]))
        except (ValueError, TypeError, IndexError):
            pass
    if getattr(el, "elem_type", "") == "signal" or hasattr(el, "is_permissive"):
        return get_signal_gps(el, elements)
    if elements:
        eid = getattr(el, "id", None)
        if eid:
            for other in elements.values():
                if getattr(other, "elem_type", "") == "signal" or hasattr(other, "is_permissive"):
                    if getattr(other, "protects_element", None) == eid or getattr(other, "rear_element", None) == eid:
                        sg = get_signal_gps(other, elements)
                        if sg:
                            return sg
    return None


def _safe_tracker_lock(train_tracker: Any):
    return getattr(train_tracker, "_lock", None)


@contextmanager
def _lock_tracker(train_tracker: Any):
    lock = _safe_tracker_lock(train_tracker)
    if lock is not None:
        lock.acquire()
    try:
        yield
    finally:
        if lock is not None:
            lock.release()


class TrainTracker:
    """
    Maintains the list of active trains (Potential, Inferred, Confirmed)
    and user metadata assignments. Backward compatible with TrainScroller.
    """
    def __init__(self, x: int = 86, y: int = 25, max_len: int = 10, width: int = 680, height: int = 165, rf_min_packets: int = RF_BOARD_MIN_PACKETS):
        self._lock = threading.RLock()
        self.id = "SYS_TRAIN_SCROLLER"
        self.elem_type = "train_scroller"
        self.x = x
        self.y = y
        self.max_len = max_len
        self.width = int(width) if width and int(width) > 0 else 680
        self.height = int(height) if height and int(height) > 0 else 165
        self.rf_min_packets: int = max(1, int(rf_min_packets))
        self.trains: Dict[str, dict] = {}
        self._rf_pending: Dict[str, dict] = {}
        self._next_train_num: int = 101
        self._next_board_order: int = 1
        self._rssi_history: Dict[str, List[Tuple[float, float]]] = {}
        self._rf_events: Dict[str, List[Tuple[float, str, Any]]] = {}
        self._pair_corr_scores: Dict[Tuple[str, str], Tuple[float, float]] = {}
        self._consumed_corr_events: Set[Tuple[str, float, str, str, float, str]] = set()
        # Top-down signal inference diagnostics & audit log (disabled by default unless enabled)
        self.enable_why: bool = False
        self._inference_seq: int = 0
        self.inference_audit: deque = deque(maxlen=100)
        self.mast_diagnostics: Dict[str, dict] = {}
        self._mast_perm_history: Dict[Tuple[Any, ...], float] = {}
        self._recent_signal_drops: deque = deque(maxlen=64)

    def record_inference_event(
        self,
        kind: str,
        ts: float,
        signal_id: str = "",
        mast_key: Any = None,
        train_key: str = "",
        element_id: str = "",
        direction: str = "",
        hop: int = 0,
        speed_mph: Optional[float] = None,
        reason_code: str = "",
        summary: str = "",
    ) -> dict:
        """Records a structured decision event into the bounded live inference audit log and mast diagnostics."""
        if not getattr(self, "enable_why", False):
            return {}
        with self._lock:
            self._inference_seq += 1
            seq = self._inference_seq
            try:
                t_val = float(ts)
            except (TypeError, ValueError):
                t_val = time.time()
            t_str = time.strftime("%H:%M:%S", time.localtime(t_val))
            entry = {
                "seq": seq,
                "ts": round(t_val, 3),
                "time_str": t_str,
                "kind": str(kind or "INFO"),
                "signal_id": str(signal_id or ""),
                "mast_key": "|".join(str(x) for x in mast_key) if isinstance(mast_key, (tuple, list)) else str(mast_key or ""),
                "train_key": str(train_key or ""),
                "element_id": str(element_id or ""),
                "direction": str(direction or ""),
                "hop": int(hop or 0),
                "speed_mph": round(float(speed_mph), 1) if speed_mph is not None else None,
                "reason_code": str(reason_code or ""),
                "summary": str(summary or ""),
            }
            self.inference_audit.append(entry)
            if signal_id and entry["kind"] != "INIT_STATE":
                mrec = self.mast_diagnostics.setdefault(signal_id, {"history": []})
                mrec["last_ts"] = round(t_val, 3)
                mrec["last_time_str"] = t_str
                mrec["outcome"] = entry["kind"]
                mrec["reason_code"] = entry["reason_code"]
                mrec["summary"] = entry["summary"]
                mrec["train_key"] = entry["train_key"]
                hist = mrec["history"]
                hist.append({
                    "seq": seq,
                    "time_str": t_str,
                    "outcome": entry["kind"],
                    "reason_code": entry["reason_code"],
                    "summary": entry["summary"],
                    "train_key": entry["train_key"],
                })
                if len(hist) > 4:
                    del hist[:-4]
                if len(self.mast_diagnostics) > 80:
                    excess = len(self.mast_diagnostics) - 80
                    oldest_keys = sorted(
                        self.mast_diagnostics.keys(),
                        key=lambda k: float((self.mast_diagnostics.get(k) or {}).get("last_ts") or 0.0),
                    )[:excess]
                    for ok_k in oldest_keys:
                        self.mast_diagnostics.pop(ok_k, None)
            return entry

    def get_inference_audit_snapshot(self, limit: int = 50) -> List[dict]:
        with self._lock:
            entries = list(self.inference_audit)
            if limit > 0 and len(entries) > limit:
                entries = entries[-limit:]
            return list(reversed(entries))

    def _alloc_board_order(self) -> int:
        order = self._next_board_order
        self._next_board_order += 1
        return order

    def get_trains_snapshot(self) -> Dict[str, dict]:
        """Returns a thread-safe shallow snapshot of tracked train records."""
        with self._lock:
            return dict(self.trains)

    @property
    def total_packets(self) -> int:
        with self._lock:
            return len(self.trains)

    def get_or_create_potential_train(
        self,
        sig: Any,
        path: List[Tuple[str, str]],
        downstream_sigs: List[str],
        timestamp: float
    ) -> str:
        """Finds or creates a Potential train record for a lined up path."""
        with self._lock:
            return self._get_or_create_potential_train_locked(sig, path, downstream_sigs, timestamp)

    def _get_or_create_potential_train_locked(
        self,
        sig: Any,
        path: List[Tuple[str, str]],
        downstream_sigs: List[str],
        timestamp: float
    ) -> str:
        sig_id = getattr(sig, "id", "")
        sig_dir = getattr(sig, "direction", "E")
        prot_el = getattr(sig, "protects_element", "")
        all_eids = [p[0] for p in path]
        ahead_eids = [eid for eid in all_eids if eid != prot_el]

        for tkey, trn in list(self.trains.items()):
            if trn.get("initial_signal_id") == sig_id and (
                trn.get("status") == "Potential"
                or (
                    trn.get("status") in ("Inferred", "Confirmed")
                    and sig_id not in (trn.get("passed_signals") or ())
                )
            ):
                trn["downstream_signals"] = list(downstream_sigs)
                trn["ahead_elements"] = list(ahead_eids)
                trn["full_path"] = list(trn.get("passed_elements", [])) + ([trn.get("current_element_id")] if trn.get("current_element_id") else []) + list(ahead_eids)
                trn["path_element_ids"] = list(trn["full_path"])
                if not trn.get("expected_signal_id") and downstream_sigs:
                    trn["expected_signal_id"] = downstream_sigs[0]
                return tkey

        train_key = f"TRN-{self._next_train_num}"
        self._next_train_num += 1

        exp_sig = downstream_sigs[0] if downstream_sigs else None

        rec = {
            "train_key": train_key,
            "train_name": train_key,
            "board_order": self._alloc_board_order(),
            "train_source": TRAIN_SOURCE_PTC,
            "is_rf_train": False,
            "assigned_id": None,
            "assigned_name": None,
            "status": "Potential",
            "direction": sig_dir,
            "speed_mph": None,
            "speed_str": "-.-MPH",
            "initial_signal_id": sig_id,
            "current_signal_id": sig_id,
            "expected_signal_id": exp_sig,
            "passed_signals": [],
            "downstream_signals": list(downstream_sigs),
            "passed_elements": [],
            "current_element_id": prot_el,
            "ahead_elements": list(ahead_eids),
            "full_path": list(all_eids),
            "path_element_ids": list(all_eids),
            "last_location": f"{prot_el}",
            "is_dimmed": False,
            "timeout_start_ts": None,
            "is_receiving_packets": False,
            "packets_received": 0,
            "last_packet_ts": timestamp,
            "rssi_dbfs": None,
            "rssi_avg": None,
            "rssi_delta_db": 0.0,
            "rssi_trend": "NONE",
            "rssi_trend_label": "---",
            "psi": None,
            "motion": None,
            "marker_light": None,
            "light_str": "---",
            "rf_protocols": [],
            "created_ts": timestamp,
            "updated_ts": timestamp,
            "time_str": time.strftime("%H:%M:%S", time.localtime(timestamp)),
        }
        self.trains[train_key] = rec
        return train_key

    def assign_info(
        self,
        train_key: str,
        assigned_id: Optional[Any] = None,
        assigned_name: Optional[str] = None,
        last_packets_by_wiu: Optional[dict] = None
    ) -> dict:
        """Assigns an ID and/or Name to a train and correlates with packets."""
        with self._lock:
            return self._assign_info_locked(
                train_key,
                assigned_id=assigned_id,
                assigned_name=assigned_name,
                last_packets_by_wiu=last_packets_by_wiu,
            )

    def _assign_info_locked(
        self,
        train_key: str,
        assigned_id: Optional[Any] = None,
        assigned_name: Optional[str] = None,
        last_packets_by_wiu: Optional[dict] = None
    ) -> dict:
        matched = None
        if train_key in self.trains:
            matched = self.trains[train_key]
        else:
            for trn in list(self.trains.values()):
                if trn.get("train_name") == train_key or str(trn.get("assigned_id")) == str(train_key):
                    matched = trn
                    break
        if not matched:
            return {"error": f"Train '{train_key}' not found"}

        if assigned_id not in (None, ""):
            matched["assigned_id"] = str(assigned_id).strip()
        elif assigned_id == "":
            matched["assigned_id"] = None

        if assigned_name not in (None, ""):
            matched["assigned_name"] = str(assigned_name).strip()
        elif assigned_name == "":
            matched["assigned_name"] = None

        if matched.get("assigned_id") and last_packets_by_wiu:
            try:
                nid = int(matched["assigned_id"])
                if nid in last_packets_by_wiu:
                    pkt = last_packets_by_wiu[nid]
                    matched["is_receiving_packets"] = True
                    matched["packets_received"] = matched.get("packets_received", 0) + 1
                    matched["last_packet_ts"] = pkt.get("timestamp", time.time())
                    if "_speed_" in pkt:
                        try:
                            s = float(pkt["_speed_"])
                            matched["speed_mph"] = round(s, 1)
                            matched["speed_str"] = f"{s:.1f} MPH"
                        except (ValueError, TypeError):
                            pass
            except (ValueError, TypeError):
                pass
        return matched

    def _update_rssi_stats(self, train_key: str, rec: dict, raw_rssi: Any, ts: float):
        """Updates sliding-average RSSI and Towards/Away/Steady movement indicator."""
        if raw_rssi is None:
            return
        try:
            rssi_val = float(raw_rssi)
        except (ValueError, TypeError):
            return
        if not math.isfinite(rssi_val) or rssi_val <= -140.0 or rssi_val >= 20.0:
            return

        hist = self._rssi_history.setdefault(train_key, [])
        hist.append((ts, rssi_val))
        cutoff = ts - RF_RSSI_MAX_AGE_SEC
        hist = [(t, r) for (t, r) in hist if t >= cutoff][-RF_RSSI_WINDOW_SIZE:]
        self._rssi_history[train_key] = hist

        vals = [r for _, r in hist]
        avg_window = vals[-6:]
        avg_rssi = sum(avg_window) / float(len(avg_window))
        delta = 0.0
        trend = "NONE"
        trend_label = "---"

        if len(hist) >= 4:
            # Compare the most recent sliding sub-window (up to 3 samples) against the
            # immediately preceding sub-window so Towards -> Away flips cleanly right after peak passage.
            half = min(3, len(hist) // 2)
            tail_vals = vals[-(2 * half):]
            old_avg = sum(tail_vals[:half]) / float(half)
            new_avg = sum(tail_vals[half:]) / float(half)
            delta = new_avg - old_avg
            if delta >= RF_RSSI_TREND_THRESH_DB:
                trend = "TOWARDS"
                trend_label = "▲TWD"
            elif delta <= -RF_RSSI_TREND_THRESH_DB:
                trend = "AWAY"
                trend_label = "▼AWY"
            else:
                trend = "STEADY"
                trend_label = "─STD"
        elif len(hist) == 3:
            old_avg = vals[0]
            new_avg = 0.5 * (vals[1] + vals[2])
            delta = new_avg - old_avg
            if delta >= RF_RSSI_TREND_THRESH_DB:
                trend = "TOWARDS"
                trend_label = "▲TWD"
            elif delta <= -RF_RSSI_TREND_THRESH_DB:
                trend = "AWAY"
                trend_label = "▼AWY"
            else:
                trend = "STEADY"
                trend_label = "─STD"
        elif len(hist) == 2 and abs(hist[1][0] - hist[0][0]) >= 1.0:
            delta = hist[1][1] - hist[0][1]
            if delta >= RF_RSSI_TREND_THRESH_DB:
                trend = "TOWARDS"
                trend_label = "▲TWD"
            elif delta <= -RF_RSSI_TREND_THRESH_DB:
                trend = "AWAY"
                trend_label = "▼AWY"
            else:
                trend = "STEADY"
                trend_label = "─STD"

        rec["rssi_dbfs"] = round(rssi_val, 1)
        rec["rssi_avg"] = round(avg_rssi, 1)
        rec["rssi_delta_db"] = round(delta, 1)
        rec["rssi_trend"] = trend
        rec["rssi_trend_label"] = trend_label

    def _record_rf_event(self, train_key: str, ts: float, event_kind: str, val: Any = None):
        ev_list = self._rf_events.setdefault(train_key, [])
        ev_list.append((ts, event_kind, val))
        # Retain recent 45s window of state-change events for correlation
        cutoff = ts - 45.0
        self._rf_events[train_key] = [e for e in ev_list if e[0] >= cutoff][-24:]

    def _apply_rf_telemetry_to_record(self, train_key: str, rec: dict, parsed_pkt: dict, proto: str, ts: float):
        """Enriches an existing train record (RF or PTC-linked) with HOT/EOT/DPU telemetry."""
        prots = list(rec.get("rf_protocols") or [])
        if proto and proto not in prots:
            prots.append(proto)
        rec["rf_protocols"] = prots

        rssi_raw = parsed_pkt.get("rssi") if parsed_pkt.get("rssi") is not None else parsed_pkt.get("rssi_dbfs")
        self._update_rssi_stats(train_key, rec, rssi_raw, ts)

        rec["is_receiving_packets"] = True
        rec["packets_received"] = int(rec.get("packets_received", 0)) + 1
        rec["last_packet_ts"] = ts
        rec["updated_ts"] = ts
        rec["time_str"] = time.strftime("%H:%M:%S", time.localtime(ts))
        rec["is_dimmed"] = False

        if proto in ("eot", "hot"):
            uid = parsed_pkt.get("unit_id")
            if uid is None:
                uid = parsed_pkt.get("_node_id_")
            if uid is not None:
                try:
                    rec["eot_unit_id"] = int(uid)
                except (ValueError, TypeError):
                    pass
            if proto == "hot":
                rec["hot_seen"] = True
                if parsed_pkt.get("emergency"):
                    rec["hot_cmd"] = "EMERG"
                elif parsed_pkt.get("armed"):
                    rec["hot_cmd"] = "ARM"
                else:
                    rec["hot_cmd"] = "STAT"
                if parsed_pkt.get("emergency"):
                    rec["emergency"] = True
            else:
                rec["eot_seen"] = True
                if parsed_pkt.get("pressure_psi") is not None:
                    try:
                        rec["psi"] = int(parsed_pkt["pressure_psi"])
                        rec["_eot_psi_ts"] = ts
                    except (ValueError, TypeError):
                        pass
                if parsed_pkt.get("motion") is not None:
                    mov = bool(parsed_pkt["motion"])
                    rec["motion"] = "MOV" if mov else "STOP"
                    rec["_eot_motion_ts"] = ts
                if parsed_pkt.get("marker_light") is not None:
                    ml = bool(parsed_pkt["marker_light"])
                    rec["marker_light"] = ml
                    rec["light_str"] = "ON" if ml else "OFF"
                if parsed_pkt.get("battery_pct") is not None:
                    rec["battery_pct"] = int(parsed_pkt["battery_pct"])
                if parsed_pkt.get("armed") is not None:
                    rec["armed"] = bool(parsed_pkt["armed"])
                if parsed_pkt.get("emergency") is not None:
                    rec["emergency"] = bool(parsed_pkt["emergency"])

        elif proto == "dpu":
            addr = parsed_pkt.get("ADDR") if parsed_pkt.get("ADDR") is not None else parsed_pkt.get("loco_id")
            trid = parsed_pkt.get("TRID")
            tp = str(parsed_pkt.get("TP") or "").strip().upper()
            power = parsed_pkt.get("Power") or parsed_pkt.get("throttle")
            rev = parsed_pkt.get("REV")
            nrm = parsed_pkt.get("NRM")
            mtr = parsed_pkt.get("MTR")
            prk = parsed_pkt.get("PRK")
            alarms = parsed_pkt.get("AL")

            if trid is not None:
                try:
                    t_i = int(trid)
                    if t_i > 0 or rec.get("dpu_trid") is None:
                        rec["dpu_trid"] = t_i
                except (ValueError, TypeError):
                    pass
            if addr is not None:
                try:
                    a_i = int(addr)
                    addrs = list(rec.get("dpu_addrs") or [])
                    if a_i not in addrs:
                        addrs.append(a_i)
                    rec["dpu_addrs"] = addrs
                except (ValueError, TypeError):
                    pass
            if nrm is not None:
                try:
                    rec["dpu_nrm"] = int(nrm)
                except (ValueError, TypeError):
                    pass
            if power:
                rec["dpu_power"] = str(power).strip().upper()
                if rec.get("is_rf_train"):
                    rec["speed_str"] = _format_dpu_short_power(rec["dpu_power"])
            if rev:
                rec["dpu_rev"] = str(rev).strip().upper()
                if rec.get("is_rf_train"):
                    rec["direction"] = rec["dpu_rev"]
            if isinstance(alarms, list):
                rec["dpu_alarms"] = [str(a) for a in alarms]
            if tp == "ST" and parsed_pkt.get("BP") is not None:
                try:
                    # Prefer fresher EOT PSI if received within the last 15s, else update from DPU ST BP
                    if (ts - float(rec.get("_eot_psi_ts") or 0.0)) > 15.0 or rec.get("psi") is None:
                        rec["psi"] = int(parsed_pkt["BP"])
                except (ValueError, TypeError):
                    pass
            # Only infer motion from DPU if EOT has not reported motion recently
            if (ts - float(rec.get("_eot_motion_ts") or 0.0)) > 30.0 or rec.get("motion") is None:
                pwr_u = str(power or "").upper()
                if mtr == 1 or (pwr_u.startswith("N") and pwr_u[1:].isdigit()):
                    rec["motion"] = "MOV"
                elif prk == 1 or pwr_u == "SETOT":
                    rec["motion"] = "STOP"

        # Refresh human-readable RF summary info column
        if rec.get("is_rf_train"):
            info_parts: List[str] = []
            if rec.get("eot_unit_id") is not None:
                if rec.get("hot_seen") and rec.get("hot_cmd"):
                    info_parts.append(f"HOT:{rec['hot_cmd']}")
                elif rec.get("armed"):
                    info_parts.append("Arm")
                if rec.get("emergency"):
                    info_parts.append("EMERG")
            if rec.get("dpu_trid") or rec.get("dpu_addrs"):
                if rec.get("dpu_nrm"):
                    info_parts.append(f"{rec['dpu_nrm']}rem")
                if rec.get("dpu_alarms"):
                    info_parts.append(f"AL:{','.join(rec['dpu_alarms'])}")
            if rec.get("merged_confidence"):
                info_parts.append("Linked")
            rec["last_location"] = " ".join(info_parts) if info_parts else (rec.get("train_source") or "RF")

    def _apply_loco_telemetry_to_record(self, train_key: str, rec: dict, parsed_pkt: dict, ts: float):
        """Enriches a locomotive (or linked train) record with all known fields from a PTC/EMP locomotive packet."""
        prots = list(rec.get("rf_protocols") or [])
        if "loco" not in prots:
            prots.append("loco")
        rec["rf_protocols"] = prots

        loco_id = sanitize_loco_name(parsed_pkt.get("_loco_") or parsed_pkt.get("loco_id") or "")
        if loco_id:
            rec["loco_id"] = loco_id
        loco_raw = re.sub(r"[^\x20-\x7e]", "", str(parsed_pkt.get("_loco_raw_") or "")).strip()
        if loco_raw:
            rec["loco_raw"] = loco_raw

        # Extract Railroad from packet field, _loco_raw_ ('l.<rr>+<id>' / 'l.<rr>.<id>'), or leading alpha prefix of _loco_
        rr = sanitize_loco_name(parsed_pkt.get("railroad") or parsed_pkt.get("_rr_") or "")
        if not rr and loco_raw:
            _, _, parsed_rr = parse_loco_address_match(loco_raw, require_digits=False)
            if parsed_rr:
                rr = parsed_rr
            else:
                rparts = [p.strip() for p in loco_raw.split(".") if p.strip()]
                if len(rparts) >= 2 and rparts[0].lower() == "l":
                    head_rr = rparts[1].split("+", 1)[0].strip()
                    if head_rr.isalpha():
                        rr = head_rr.upper()
        if not rr and loco_id:
            m_rr = re.match(r"^([A-Za-z]{2,5})\d", loco_id)
            if m_rr:
                rr = m_rr.group(1).upper()
        if rr:
            rec["loco_rr"] = rr

        # Parse EMP NUL-separated source/destination address strings from _addr_ (if present)
        raw_addr = parsed_pkt.get("_addr_")
        emp_src = ""
        emp_dst = ""
        if isinstance(raw_addr, str) and raw_addr:
            addr_parts = [re.sub(r"[^\x20-\x7e]", "", p).strip() for p in raw_addr.split("\x00")]
            addr_parts = [p for p in addr_parts if p]
            if len(addr_parts) >= 1:
                emp_src = addr_parts[0]
            if len(addr_parts) >= 2:
                emp_dst = addr_parts[1]
        if emp_src:
            rec["loco_emp_src"] = emp_src
        if emp_dst:
            rec["loco_emp_dst"] = emp_dst

        # Determine whether packet is FROM locomotive (direct loco TX) or TO locomotive (from BOS/wayside)
        is_from_loco: Optional[bool] = None
        loco_idx_raw = parsed_pkt.get("_loco_idx_")
        if loco_idx_raw is not None:
            try:
                li = int(loco_idx_raw)
                if li == 0:
                    is_from_loco = True
                elif li > 0:
                    is_from_loco = False
            except (ValueError, TypeError):
                pass
        if is_from_loco is None:
            if emp_src.lower().startswith("l."):
                is_from_loco = True
            elif emp_dst.lower().startswith("l."):
                is_from_loco = False

        if is_from_loco is True:
            rec["loco_from_count"] = int(rec.get("loco_from_count", 0)) + 1
            if emp_dst:
                rec["loco_peer_addr"] = emp_dst
        elif is_from_loco is False:
            rec["loco_to_count"] = int(rec.get("loco_to_count", 0)) + 1
            if emp_src:
                rec["loco_peer_addr"] = emp_src

        # Record 24-bit PTC transport source/destination node addresses
        ptc_src = parsed_pkt.get("_src_")
        ptc_dst = parsed_pkt.get("_dst_")
        if ptc_src is not None and str(ptc_src).strip() != "":
            rec["loco_ptc_src"] = str(ptc_src).strip()
        if ptc_dst is not None and str(ptc_dst).strip() != "":
            rec["loco_ptc_dst"] = str(ptc_dst).strip()
        if parsed_pkt.get("_src_n_") is not None:
            rec["loco_ptc_src_hex"] = str(parsed_pkt.get("_src_n_")).strip()
        if parsed_pkt.get("_dst_n_") is not None:
            rec["loco_ptc_dst_hex"] = str(parsed_pkt.get("_dst_n_")).strip()
        if is_from_loco is True and ptc_src is not None:
            rec["loco_ptc_id"] = str(ptc_src).strip()
        elif is_from_loco is False and ptc_dst is not None:
            rec["loco_ptc_id"] = str(ptc_dst).strip()

        # Channel
        ch_raw = parsed_pkt.get("Channel") if parsed_pkt.get("Channel") not in (None, 0, "") else parsed_pkt.get("channel_meta")
        if ch_raw not in (None, "", 0):
            try:
                ch_i = int(ch_raw)
                if ch_i > 0:
                    rec["loco_channel"] = ch_i
            except (ValueError, TypeError):
                pass

        # RSSI & trend: prefer direct FROM-loco TX RSSI once heard so fixed base-station TO-loco RSSI doesn't distort trend
        rssi_raw = parsed_pkt.get("rssi") if parsed_pkt.get("rssi") is not None else parsed_pkt.get("rssi_dbfs")
        if is_from_loco is True:
            if not rec.get("_has_direct_loco_rssi"):
                self._rssi_history[train_key] = []
                rec["_has_direct_loco_rssi"] = True
            self._update_rssi_stats(train_key, rec, rssi_raw, ts)
        elif not rec.get("_has_direct_loco_rssi"):
            self._update_rssi_stats(train_key, rec, rssi_raw, ts)

        # Optional speed, direction, GPS, PSI, motion fields if present in locomotive rules
        spd_raw = parsed_pkt.get("_speed_") if parsed_pkt.get("_speed_") is not None else parsed_pkt.get("speed_mph")
        if spd_raw is not None:
            try:
                s = float(spd_raw)
                rec["speed_mph"] = round(s, 1)
                rec["speed_str"] = f"{s:.1f} MPH"
            except (ValueError, TypeError):
                pass
        dir_raw = parsed_pkt.get("direction") or parsed_pkt.get("_direction_")
        if dir_raw is not None and str(dir_raw).strip():
            rec["direction"] = str(dir_raw).strip()
        if parsed_pkt.get("pressure_psi") is not None:
            try:
                rec["psi"] = int(parsed_pkt["pressure_psi"])
            except (ValueError, TypeError):
                pass
        if parsed_pkt.get("motion") is not None:
            mv = parsed_pkt["motion"]
            if isinstance(mv, bool):
                rec["motion"] = "MOV" if mv else "STOP"
            elif str(mv).strip():
                rec["motion"] = str(mv).strip().upper()[:4]
        pkt_lat = parsed_pkt.get("lat") if parsed_pkt.get("lat") is not None else parsed_pkt.get("latitude")
        pkt_lon = parsed_pkt.get("lon") if parsed_pkt.get("lon") is not None else parsed_pkt.get("longitude")
        if (pkt_lat is None or pkt_lon is None) and isinstance(parsed_pkt.get("gps"), (list, tuple)) and len(parsed_pkt["gps"]) >= 2:
            pkt_lat, pkt_lon = parsed_pkt["gps"][0], parsed_pkt["gps"][1]
        if pkt_lat is not None and pkt_lon is not None:
            try:
                fla, flo = float(pkt_lat), float(pkt_lon)
                if math.isfinite(fla) and math.isfinite(flo) and -90.0 <= fla <= 90.0 and -180.0 <= flo <= 180.0 and not (fla == 0.0 and flo == 0.0):
                    rec["loco_gps"] = [fla, flo]
            except (ValueError, TypeError):
                pass

        # Enrich Train Board locomotive with parsed Class D EMP message info (when present)
        emsg_raw = parsed_pkt.get("_emsg_")
        if emsg_raw is not None:
            emsg_id = str(emsg_raw).strip()
            rec["loco_emp_emsg"] = emsg_id
            if parsed_pkt.get("_emsg_name_"):
                rec["loco_emp_name"] = str(parsed_pkt["_emsg_name_"])
            if parsed_pkt.get("_emp_summary_"):
                rec["loco_emp_summary"] = str(parsed_pkt["_emp_summary_"])[:96]
        extra_emp = parsed_pkt.get("_emp_extra_") if isinstance(parsed_pkt.get("_emp_extra_"), dict) else None
        if extra_emp:
            if extra_emp.get("tons") or extra_emp.get("cars"):
                c_parts = []
                if extra_emp.get("tons"):
                    c_parts.append(f"{int(extra_emp['tons']):,}t")
                if extra_emp.get("cars"):
                    c_parts.append(f"{int(extra_emp['cars'])}c")
                if extra_emp.get("feet"):
                    c_parts.append(f"{int(extra_emp['feet']):,}ft")
                rec["loco_consist_info"] = " ".join(c_parts)
            if extra_emp.get("fault_alert"):
                rec["loco_fault_alert"] = str(extra_emp["fault_alert"])[:80]
            if extra_emp.get("lat") is not None and extra_emp.get("lon") is not None:
                try:
                    ela, elo = float(extra_emp["lat"]), float(extra_emp["lon"])
                    if math.isfinite(ela) and math.isfinite(elo) and -90.0 <= ela <= 90.0 and -180.0 <= elo <= 180.0 and not (ela == 0.0 and elo == 0.0):
                        rec["loco_gps"] = [round(ela, 6), round(elo, 6)]
                except (ValueError, TypeError):
                    pass

        rec["is_receiving_packets"] = True
        rec["packets_received"] = int(rec.get("packets_received", 0)) + 1
        rec["last_packet_ts"] = ts
        rec["updated_ts"] = ts
        rec["time_str"] = time.strftime("%H:%M:%S", time.localtime(ts))
        rec["is_dimmed"] = False

        # Refresh concise LOC/INFO summary for standalone locomotive rows (do not overwrite PTC/Observed track location)
        if rec.get("train_source") == TRAIN_SOURCE_LOCO:
            explicit_loc = str(parsed_pkt.get("location") or "").strip()
            if explicit_loc:
                rec["last_location"] = explicit_loc
            elif rec.get("loco_gps"):
                glat, glon = rec["loco_gps"]
                rec["last_location"] = f"GPS:{glat:.4f},{glon:.4f}"
            else:
                info_parts: List[str] = []
                if rec.get("loco_channel"):
                    info_parts.append(f"Ch:{rec['loco_channel']}")
                f_cnt = int(rec.get("loco_from_count", 0))
                t_cnt = int(rec.get("loco_to_count", 0))
                if f_cnt > 0 and t_cnt > 0:
                    info_parts.append("TX/TO")
                elif f_cnt > 0:
                    info_parts.append("TX")
                elif t_cnt > 0:
                    info_parts.append("TO")
                if rec.get("loco_peer_addr"):
                    info_parts.append(str(rec["loco_peer_addr"])[:20])
                elif rec.get("loco_ptc_id"):
                    info_parts.append(f"PTC:{rec['loco_ptc_id']}")
                if rec.get("loco_emp_emsg"):
                    e_tag = f"E{rec['loco_emp_emsg']}"
                    if rec.get("loco_consist_info"):
                        e_tag = f"{e_tag} {rec['loco_consist_info']}"
                    info_parts.append(e_tag)
                info_parts.append(f"({rec['packets_received']}p)")
                rec["last_location"] = " ".join(info_parts) if info_parts else "Loco"

    def _merge_eot_and_dpu_trains(self, eot_key: str, dpu_key: str, score: float, now: float) -> Optional[str]:
        """Merges a correlated standalone HOT/EOT train with a standalone DPU consist into one HOT/EOT/DPU entry."""
        eot_rec = self.trains.get(eot_key)
        dpu_rec = self.trains.get(dpu_key)
        if not eot_rec or not dpu_rec:
            return None

        # Keep EOT key, EOT ID, and exact board_order row position; mark source as HOT/EOT/DPU
        merged = dict(eot_rec)
        merged["train_source"] = TRAIN_SOURCE_HOT_EOT_DPU
        merged["is_rf_train"] = True
        merged["merged_confidence"] = round(float(score), 1)
        merged["merged_ts"] = now

        if not merged.get("assigned_name") and dpu_rec.get("assigned_name"):
            merged["assigned_name"] = dpu_rec["assigned_name"]
        if not merged.get("assigned_id") and dpu_rec.get("assigned_id"):
            merged["assigned_id"] = dpu_rec["assigned_id"]

        eot_uid = merged.get("eot_unit_id")
        dpu_trid = dpu_rec.get("dpu_trid")
        dpu_addrs = list(dpu_rec.get("dpu_addrs") or [])
        # Always use the reliable 5-digit EOT ID as the train name (TRID can be 0 / unreliable)
        if eot_uid is not None:
            merged["train_name"] = f"EOT #{int(eot_uid):05d}"

        merged["dpu_trid"] = dpu_trid if (dpu_trid and int(dpu_trid) > 0) else None
        merged["dpu_addrs"] = dpu_addrs
        merged["dpu_nrm"] = dpu_rec.get("dpu_nrm", 0)
        merged["dpu_power"] = dpu_rec.get("dpu_power")
        merged["dpu_rev"] = dpu_rec.get("dpu_rev")
        merged["dpu_alarms"] = list(dpu_rec.get("dpu_alarms") or [])
        if merged.get("dpu_power"):
            merged["speed_str"] = _format_dpu_short_power(merged["dpu_power"])
        if merged.get("dpu_rev"):
            merged["direction"] = merged["dpu_rev"]
        if merged.get("psi") is None and dpu_rec.get("psi") is not None:
            merged["psi"] = dpu_rec["psi"]
        if merged.get("motion") is None and dpu_rec.get("motion") is not None:
            merged["motion"] = dpu_rec["motion"]

        prots = list(merged.get("rf_protocols") or [])
        for p in (dpu_rec.get("rf_protocols") or []):
            if p not in prots:
                prots.append(p)
        merged["rf_protocols"] = prots
        merged["packets_received"] = int(eot_rec.get("packets_received", 0)) + int(dpu_rec.get("packets_received", 0))
        merged["last_packet_ts"] = max(float(eot_rec.get("last_packet_ts", 0.0)), float(dpu_rec.get("last_packet_ts", 0.0)))
        merged["updated_ts"] = max(float(eot_rec.get("updated_ts", 0.0)), float(dpu_rec.get("updated_ts", 0.0)))

        # Combine RSSI sliding histories sorted by timestamp
        comb_rssi = sorted(
            list(self._rssi_history.get(eot_key, [])) + list(self._rssi_history.get(dpu_key, [])),
            key=lambda x: x[0],
        )[-RF_RSSI_WINDOW_SIZE:]
        if comb_rssi:
            self._rssi_history[eot_key] = comb_rssi[:-1]
            self._update_rssi_stats(eot_key, merged, comb_rssi[-1][1], comb_rssi[-1][0])

        # Refresh summary location/info string
        info_parts: List[str] = []
        if merged.get("hot_seen") and merged.get("hot_cmd"):
            info_parts.append(f"HOT:{merged['hot_cmd']}")
        elif merged.get("armed"):
            info_parts.append("Arm")
        if merged.get("dpu_nrm"):
            info_parts.append(f"{merged['dpu_nrm']}rem")
        if merged.get("dpu_alarms"):
            info_parts.append(f"AL:{','.join(merged['dpu_alarms'])}")
        info_parts.append("Linked")
        merged["last_location"] = " ".join(info_parts)

        self.trains[eot_key] = merged
        self.trains.pop(dpu_key, None)
        self._rssi_history.pop(dpu_key, None)
        self._rf_events.pop(eot_key, None)
        self._rf_events.pop(dpu_key, None)
        self._pair_corr_scores = {
            pk: sc for pk, sc in self._pair_corr_scores.items()
            if eot_key not in pk and dpu_key not in pk
        }
        return eot_key

    def _attempt_eot_dpu_correlation(self, trigger_key: str, now: float):
        """
        Infers whether an unmerged HOT/EOT train belongs to an unmerged DPU consist by
        scoring sequential correlated state changes:
          - DPU brake reduction / BP drop -> EOT pressure drop within 0..12s (+3, +1 if PSI matches within 6)
          - DPU brake release / BP rise   -> EOT pressure rise within 0..12s (+2)
          - DPU traction start / stop     -> EOT motion start / stop within 0..15s (+2)
          - Simultaneous Emergency        -> +4
        Merges only when confidence >= 4.0 and unambiguously ahead of any rival candidate (+2.0 margin).
        """
        trig = self.trains.get(trigger_key)
        if not trig or not trig.get("is_rf_train"):
            return
        src = trig.get("train_source")
        if src not in (TRAIN_SOURCE_HOT_EOT, TRAIN_SOURCE_DPU):
            return

        # Decay stale pair scores (> 180s without reinforcement)
        self._pair_corr_scores = {
            pk: (sc, pts) for pk, (sc, pts) in self._pair_corr_scores.items()
            if (now - pts) <= 180.0 and pk[0] in self.trains and pk[1] in self.trains
        }

        if src == TRAIN_SOURCE_HOT_EOT:
            eot_keys = [trigger_key]
            dpu_keys = [k for k, t in list(self.trains.items()) if t.get("train_source") == TRAIN_SOURCE_DPU]
        else:
            eot_keys = [k for k, t in list(self.trains.items()) if t.get("train_source") == TRAIN_SOURCE_HOT_EOT]
            dpu_keys = [trigger_key]

        if not eot_keys or not dpu_keys:
            return

        for ek in eot_keys:
            e_evs = self._rf_events.get(ek, [])
            if not e_evs:
                continue
            for dk in dpu_keys:
                d_evs = self._rf_events.get(dk, [])
                if not d_evs:
                    continue
                pair_k = (ek, dk)
                cur_score, cur_ts = self._pair_corr_scores.get(pair_k, (0.0, now))
                added = 0.0
                for d_ts, d_kind, d_val in d_evs:
                    for e_ts, e_kind, e_val in e_evs:
                        dt = e_ts - d_ts  # Positive when DPU command precedes EOT response
                        sig_tok = (dk, round(d_ts, 3), d_kind, ek, round(e_ts, 3), e_kind)
                        if sig_tok in self._consumed_corr_events:
                            continue
                        pts = 0.0
                        if d_kind == "bp_drop" and e_kind == "bp_drop" and -2.0 <= dt <= RF_CORRELATION_WINDOW_SEC:
                            pts = 3.0
                            if isinstance(d_val, (int, float)) and isinstance(e_val, (int, float)):
                                if abs(float(d_val) - float(e_val)) <= 6.0:
                                    pts += 1.0
                        elif d_kind == "bp_rise" and e_kind == "bp_rise" and -2.0 <= dt <= RF_CORRELATION_WINDOW_SEC:
                            pts = 2.0
                        elif d_kind == "motion_start" and e_kind == "motion_start" and -2.0 <= dt <= RF_MOTION_CORR_WINDOW_SEC:
                            pts = 2.0
                        elif d_kind == "motion_stop" and e_kind == "motion_stop" and -2.0 <= dt <= RF_MOTION_CORR_WINDOW_SEC:
                            pts = 2.0
                        elif d_kind == "emergency" and e_kind == "emergency" and abs(dt) <= 8.0:
                            pts = 4.0
                        if pts > 0.0:
                            self._consumed_corr_events.add(sig_tok)
                            if len(self._consumed_corr_events) > 512:
                                self._consumed_corr_events.clear()
                            added += pts
                if added > 0.0:
                    self._pair_corr_scores[pair_k] = (cur_score + added, now)

        # Evaluate whether any EOT candidate has an unambiguous winning DPU match (score >= 4.0, lead >= 2.0)
        for ek in list(eot_keys):
            if ek not in self.trains or self.trains[ek].get("train_source") != TRAIN_SOURCE_HOT_EOT:
                continue
            cand_scores = sorted(
                [(sc, dk) for (pek, dk), (sc, _) in self._pair_corr_scores.items()
                 if pek == ek and dk in self.trains and self.trains[dk].get("train_source") == TRAIN_SOURCE_DPU],
                reverse=True,
            )
            if not cand_scores:
                continue
            best_sc, best_dk = cand_scores[0]
            second_sc = cand_scores[1][0] if len(cand_scores) > 1 else 0.0
            # Also ensure best_dk does not have a competing higher-scoring EOT match
            rival_eot = [
                sc for (pek, pdk), (sc, _) in self._pair_corr_scores.items()
                if pdk == best_dk and pek != ek and pek in self.trains
            ]
            rival_max = max(rival_eot) if rival_eot else 0.0
            if best_sc >= 4.0 and (best_sc - second_sc) >= 2.0 and (best_sc - rival_max) >= 2.0:
                self._merge_eot_and_dpu_trains(ek, best_dk, best_sc, now)

    def check_packet(self, parsed_pkt: dict):
        """
        Rule 10 + Unified RF Train Tracking (EMP / PTC Inferred / HOT / EOT / DPU):
          - If a packet matches a user-assigned train ID (_node_id_ / unit_id / ADDR / TRID),
            updates RX indicator, _speed_, and enriches that train with any RF telemetry.
          - Otherwise, tracks standalone HOT/EOT (unified by 5-digit EOT unit_id) and DPU
            consists (unified by TRID) as RF trains with sliding-avg RSSI & Towards/Away trend,
            and runs sequential state-change correlation to merge EOT/HOT + DPU when proven.
          - Supports future EMP protocol packets with source 'EMP'.
        """
        with self._lock:
            return self._check_packet_locked(parsed_pkt)

    def _check_packet_locked(self, parsed_pkt: dict):
        if not isinstance(parsed_pkt, dict):
            return
        ts = _coerce_packet_ts(parsed_pkt.get("timestamp"))
        proto = str(parsed_pkt.get("protocol") or "").strip().lower()

        # 0. Future EMP source hook
        if proto == "emp" or parsed_pkt.get("_emp_train_"):
            emp_id = parsed_pkt.get("train_id") or parsed_pkt.get("_node_id_") or parsed_pkt.get("unit_id") or "EMP"
            tkey = f"EMP-{emp_id}"
            rec = self.trains.get(tkey)
            if rec is None:
                rec = {
                    "train_key": tkey,
                    "train_name": f"EMP #{emp_id}",
                    "board_order": self._alloc_board_order(),
                    "train_source": TRAIN_SOURCE_EMP,
                    "is_rf_train": True,
                    "assigned_id": str(emp_id),
                    "assigned_name": parsed_pkt.get("train_name"),
                    "status": "Active",
                    "direction": str(parsed_pkt.get("direction") or "---"),
                    "speed_mph": parsed_pkt.get("_speed_"),
                    "speed_str": f"{float(parsed_pkt['_speed_']):.1f} MPH" if parsed_pkt.get("_speed_") is not None else "-.-MPH",
                    "last_location": str(parsed_pkt.get("location") or "EMP"),
                    "is_dimmed": False,
                    "is_receiving_packets": True,
                    "packets_received": 0,
                    "last_packet_ts": ts,
                    "rssi_dbfs": None,
                    "rssi_avg": None,
                    "rssi_delta_db": 0.0,
                    "rssi_trend": "NONE",
                    "rssi_trend_label": "---",
                    "psi": parsed_pkt.get("pressure_psi"),
                    "motion": None,
                    "marker_light": None,
                    "light_str": "---",
                    "rf_protocols": ["emp"],
                    "created_ts": ts,
                    "updated_ts": ts,
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                }
                self.trains[tkey] = rec
            self._apply_rf_telemetry_to_record(tkey, rec, parsed_pkt, "emp", ts)
            if parsed_pkt.get("_speed_") is not None:
                try:
                    s = float(parsed_pkt["_speed_"])
                    rec["speed_mph"] = round(s, 1)
                    rec["speed_str"] = f"{s:.1f} MPH"
                except (ValueError, TypeError):
                    pass
            return

        # 1. Rule 10: Check if packet matches any existing train's user-assigned ID
        is_loco_pkt = bool(parsed_pkt.get("is_locomotive", False)) or bool(str(parsed_pkt.get("_loco_") or "").strip())
        candidate_ids: Set[str] = set()
        candidate_ids_upper: Set[str] = set()
        for fld in ("_loco_", "_node_id_", "unit_id", "ADDR", "loco_id", "TRID"):
            v = parsed_pkt.get(fld)
            if v is not None and str(v).strip() != "":
                # TRID=0 is common/unlinked on DPU frames -> never treat "0" as a matchable train ID
                if fld == "TRID":
                    try:
                        if int(v) == 0:
                            continue
                    except (ValueError, TypeError):
                        pass
                s_val = str(v).strip()
                candidate_ids.add(s_val)
                candidate_ids_upper.add(s_val.upper())
                if fld == "unit_id":
                    try:
                        z_val = f"{int(v):05d}"
                        candidate_ids.add(z_val)
                        candidate_ids_upper.add(z_val.upper())
                    except (ValueError, TypeError):
                        pass

        matched_assigned_non_rf = False
        if candidate_ids:
            for tkey, trn in list(self.trains.items()):
                aid = trn.get("assigned_id")
                if aid is not None and (str(aid).strip() in candidate_ids or str(aid).strip().upper() in candidate_ids_upper):
                    if is_loco_pkt:
                        self._apply_loco_telemetry_to_record(tkey, trn, parsed_pkt, ts)
                        if not trn.get("is_rf_train"):
                            matched_assigned_non_rf = True
                    elif proto in ("eot", "hot", "dpu"):
                        self._apply_rf_telemetry_to_record(tkey, trn, parsed_pkt, proto, ts)
                        if not trn.get("is_rf_train"):
                            matched_assigned_non_rf = True
                    else:
                        trn["is_receiving_packets"] = True
                        trn["packets_received"] = int(trn.get("packets_received", 0)) + 1
                        trn["last_packet_ts"] = ts
                        rssi_raw = parsed_pkt.get("rssi") if parsed_pkt.get("rssi") is not None else parsed_pkt.get("rssi_dbfs")
                        self._update_rssi_stats(tkey, trn, rssi_raw, ts)
                    if "_speed_" in parsed_pkt and parsed_pkt["_speed_"] is not None:
                        try:
                            s = float(parsed_pkt["_speed_"])
                            trn["speed_mph"] = round(s, 1)
                            trn["speed_str"] = f"{s:.1f} MPH"
                        except (ValueError, TypeError):
                            pass

        # If a HOT/EOT/DPU or Locomotive packet already attached to a user-assigned PTC/Observed track train, do not create a duplicate row
        if matched_assigned_non_rf:
            return

        # 1b. Standalone PTC/EMP Locomotive packet tracking (loco_rules.json: is_locomotive=True, _loco_='UP3321')
        if is_loco_pkt:
            loco_id = sanitize_loco_name(parsed_pkt.get("_loco_") or parsed_pkt.get("loco_id") or "")
            if not loco_id:
                return
            tkey = f"LOCO-{loco_id.upper()}"
            rec = self.trains.get(tkey)
            if rec is None:
                for k, trn in list(self.trains.items()):
                    if str(trn.get("loco_id") or "").strip().upper() == loco_id.upper():
                        tkey = k
                        rec = trn
                        break
            if rec is None:
                rec = {
                    "train_key": tkey,
                    "train_name": loco_id,
                    "board_order": self._alloc_board_order(),
                    "train_source": TRAIN_SOURCE_LOCO,
                    "is_rf_train": True,
                    "assigned_id": None,
                    "assigned_name": parsed_pkt.get("train_name") or None,
                    "status": "Active",
                    "direction": "---",
                    "speed_mph": None,
                    "speed_str": "---",
                    "last_location": "Loco",
                    "is_dimmed": False,
                    "is_receiving_packets": True,
                    "packets_received": 0,
                    "last_packet_ts": ts,
                    "loco_id": loco_id,
                    "loco_from_count": 0,
                    "loco_to_count": 0,
                    "rssi_dbfs": None,
                    "rssi_avg": None,
                    "rssi_delta_db": 0.0,
                    "rssi_trend": "NONE",
                    "rssi_trend_label": "---",
                    "psi": None,
                    "motion": None,
                    "marker_light": None,
                    "light_str": "---",
                    "rf_protocols": ["loco"],
                    "created_ts": ts,
                    "updated_ts": ts,
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                }
                self.trains[tkey] = rec
            self._apply_loco_telemetry_to_record(tkey, rec, parsed_pkt, ts)
            return

        # 2. Standalone HOT / EOT tracking (unified by shared 5-digit AAR S-9152 unit_id)
        if proto in ("eot", "hot"):
            uid_raw = parsed_pkt.get("unit_id")
            if uid_raw is None:
                uid_raw = parsed_pkt.get("_node_id_")
            if uid_raw is None:
                return
            try:
                uid = int(uid_raw)
            except (ValueError, TypeError):
                return
            # AAR S-5701 / S-9152 EOT unit IDs are strictly 5 decimal digits (00001..99999)
            if not (1 <= uid <= 99999):
                return

            # Find existing EOT/HOT or already-merged HOT/EOT/DPU train on the board OR in pending staging
            target_key = None
            in_board = False
            for k, trn in list(self.trains.items()):
                if trn.get("is_rf_train") and trn.get("eot_unit_id") == uid:
                    target_key = k
                    in_board = True
                    break
            if target_key is None:
                for k, trn in self._rf_pending.items():
                    if trn.get("eot_unit_id") == uid:
                        target_key = k
                        break
            if target_key is None:
                target_key = f"RF-EOT-{uid:05d}"
                new_rec = {
                    "train_key": target_key,
                    "train_name": f"EOT #{uid:05d}",
                    "train_source": TRAIN_SOURCE_HOT_EOT,
                    "is_rf_train": True,
                    "assigned_id": None,
                    "assigned_name": None,
                    "status": "Active",
                    "direction": "---",
                    "speed_mph": None,
                    "speed_str": "---",
                    "last_location": "HOT/EOT",
                    "is_dimmed": False,
                    "is_receiving_packets": True,
                    "packets_received": 0,
                    "last_packet_ts": ts,
                    "eot_unit_id": uid,
                    "hot_seen": False,
                    "eot_seen": False,
                    "hot_cmd": None,
                    "rssi_dbfs": None,
                    "rssi_avg": None,
                    "rssi_delta_db": 0.0,
                    "rssi_trend": "NONE",
                    "rssi_trend_label": "---",
                    "psi": None,
                    "motion": None,
                    "marker_light": None,
                    "light_str": "---",
                    "rf_protocols": [],
                    "created_ts": ts,
                    "updated_ts": ts,
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                }
                if self.rf_min_packets <= 1:
                    new_rec["board_order"] = self._alloc_board_order()
                    self.trains[target_key] = new_rec
                    in_board = True
                else:
                    self._rf_pending[target_key] = new_rec

            rec = self.trains[target_key] if in_board else self._rf_pending[target_key]
            prev_psi = rec.get("psi")
            prev_mov = rec.get("motion")
            prev_emg = bool(rec.get("emergency", False))

            self._apply_rf_telemetry_to_record(target_key, rec, parsed_pkt, proto, ts)

            # Promote staged RF candidate onto Train Board once it reaches rf_min_packets (default: 2)
            if not in_board and int(rec.get("packets_received", 0)) >= self.rf_min_packets:
                rec["board_order"] = self._alloc_board_order()
                self.trains[target_key] = rec
                self._rf_pending.pop(target_key, None)
                in_board = True

            # Log state-change events for sequential EOT <-> DPU correlation
            if rec.get("train_source") == TRAIN_SOURCE_HOT_EOT:
                new_psi = rec.get("psi")
                if prev_psi is not None and new_psi is not None:
                    if (new_psi - prev_psi) <= -2:
                        self._record_rf_event(target_key, ts, "bp_drop", new_psi)
                    elif (new_psi - prev_psi) >= 2:
                        self._record_rf_event(target_key, ts, "bp_rise", new_psi)
                new_mov = rec.get("motion")
                if prev_mov is not None and new_mov is not None and new_mov != prev_mov:
                    self._record_rf_event(target_key, ts, "motion_start" if new_mov == "MOV" else "motion_stop", new_mov)
                if bool(rec.get("emergency", False)) and not prev_emg:
                    self._record_rf_event(target_key, ts, "emergency", True)
                if in_board:
                    self._attempt_eot_dpu_correlation(target_key, ts)
            return

        # 3. Standalone DPU tracking: look up primarily by permanent 16-bit hardware ADDR
        # (TRID is often 0 / unreliable across trains; only group by TRID when TRID > 0).
        # Never add unverified CRC-less DPU_BURST hits to the Train Board!
        if proto == "dpu":
            if parsed_pkt.get("crc_ok") is False or str(parsed_pkt.get("type_name") or "").upper() == "DPU_BURST":
                return
            trid_raw = parsed_pkt.get("TRID")
            addr_raw = parsed_pkt.get("ADDR") if parsed_pkt.get("ADDR") is not None else parsed_pkt.get("loco_id")
            if addr_raw is None:
                addr_raw = parsed_pkt.get("_node_id_")
            try:
                trid = int(trid_raw or 0)
            except (ValueError, TypeError):
                trid = 0
            try:
                addr = int(addr_raw or 0)
            except (ValueError, TypeError):
                addr = 0
            if trid == 0 and addr == 0:
                return

            target_key = None
            in_board = False
            # Priority 1: Exact hardware ADDR lookup on board (standalone DPU or merged HOT/EOT/DPU)
            if addr > 0:
                for k, trn in list(self.trains.items()):
                    if trn.get("is_rf_train") and addr in (trn.get("dpu_addrs") or []):
                        target_key = k
                        in_board = True
                        break
            # Priority 2: Non-zero TRID consist lookup on board
            if target_key is None and trid > 0:
                for k, trn in list(self.trains.items()):
                    if trn.get("is_rf_train") and trn.get("dpu_trid") == trid:
                        target_key = k
                        in_board = True
                        break
            # Priority 3: Check pending staging candidates
            if target_key is None and addr > 0:
                for k, trn in self._rf_pending.items():
                    if addr in (trn.get("dpu_addrs") or []):
                        target_key = k
                        break
            if target_key is None and trid > 0:
                for k, trn in self._rf_pending.items():
                    if trn.get("dpu_trid") == trid:
                        target_key = k
                        break
            if target_key is None:
                target_key = f"RF-DPU-{addr}" if addr > 0 else f"RF-DPU-T{trid}"
                dname = f"DPU #{addr}" if addr > 0 else f"DPU Tr:{trid}"
                new_rec = {
                    "train_key": target_key,
                    "train_name": dname,
                    "train_source": TRAIN_SOURCE_DPU,
                    "is_rf_train": True,
                    "assigned_id": None,
                    "assigned_name": None,
                    "status": "Active",
                    "direction": "---",
                    "speed_mph": None,
                    "speed_str": "---",
                    "last_location": "DPU",
                    "is_dimmed": False,
                    "is_receiving_packets": True,
                    "packets_received": 0,
                    "last_packet_ts": ts,
                    "dpu_trid": trid if trid > 0 else None,
                    "dpu_addrs": [addr] if addr > 0 else [],
                    "dpu_nrm": int(parsed_pkt.get("NRM") or 0),
                    "dpu_power": None,
                    "dpu_rev": None,
                    "dpu_alarms": [],
                    "rssi_dbfs": None,
                    "rssi_avg": None,
                    "rssi_delta_db": 0.0,
                    "rssi_trend": "NONE",
                    "rssi_trend_label": "---",
                    "psi": None,
                    "motion": None,
                    "marker_light": None,
                    "light_str": "---",
                    "rf_protocols": [],
                    "created_ts": ts,
                    "updated_ts": ts,
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts)),
                }
                if self.rf_min_packets <= 1:
                    new_rec["board_order"] = self._alloc_board_order()
                    self.trains[target_key] = new_rec
                    in_board = True
                else:
                    self._rf_pending[target_key] = new_rec

            rec = self.trains[target_key] if in_board else self._rf_pending[target_key]
            prev_psi = rec.get("psi")
            prev_pwr = str(rec.get("dpu_power") or "").upper()
            prev_mtr = 1 if (prev_pwr.startswith("N") and prev_pwr[1:].isdigit()) else 0
            prev_bpred = rec.get("_last_dpu_bpred")

            self._apply_rf_telemetry_to_record(target_key, rec, parsed_pkt, proto, ts)

            # Promote staged DPU candidate onto Train Board once it reaches rf_min_packets (default: 2)
            if not in_board and int(rec.get("packets_received", 0)) >= self.rf_min_packets:
                rec["board_order"] = self._alloc_board_order()
                self.trains[target_key] = rec
                self._rf_pending.pop(target_key, None)
                in_board = True

            # Log state-change events for sequential DPU <-> EOT correlation
            if rec.get("train_source") == TRAIN_SOURCE_DPU:
                tp = str(parsed_pkt.get("TP") or "").upper()
                bpred = parsed_pkt.get("BPRED")
                new_psi = rec.get("psi")
                new_pwr = str(rec.get("dpu_power") or "").upper()
                new_mtr = 1 if (parsed_pkt.get("MTR") == 1 or (new_pwr.startswith("N") and new_pwr[1:].isdigit())) else 0
                alarms = [str(a).upper() for a in (parsed_pkt.get("AL") or [])]

                if tp == "CM":
                    if bpred == "EMER":
                        self._record_rf_event(target_key, ts, "emergency", True)
                        self._record_rf_event(target_key, ts, "bp_drop", None)
                    elif isinstance(bpred, (int, float)) and bpred > 0 and bpred != prev_bpred:
                        est_bp = (prev_psi - int(bpred)) if prev_psi is not None else None
                        self._record_rf_event(target_key, ts, "bp_drop", est_bp)
                    elif bpred == "REL" and isinstance(prev_bpred, (int, float)) and prev_bpred > 0:
                        self._record_rf_event(target_key, ts, "bp_rise", None)
                    rec["_last_dpu_bpred"] = bpred
                elif tp == "ST":
                    if prev_psi is not None and new_psi is not None:
                        if (new_psi - prev_psi) <= -2:
                            self._record_rf_event(target_key, ts, "bp_drop", new_psi)
                        elif (new_psi - prev_psi) >= 2:
                            self._record_rf_event(target_key, ts, "bp_rise", new_psi)
                    if "EMR" in alarms or "BPDR" in alarms:
                        self._record_rf_event(target_key, ts, "emergency", True)

                if prev_pwr and new_pwr != prev_pwr:
                    if prev_mtr == 0 and new_mtr == 1:
                        self._record_rf_event(target_key, ts, "motion_start", new_pwr)
                    elif prev_mtr == 1 and (new_mtr == 0 or new_pwr == "SETOT" or parsed_pkt.get("PRK") == 1):
                        self._record_rf_event(target_key, ts, "motion_stop", new_pwr)
                if in_board:
                    self._attempt_eot_dpu_correlation(target_key, ts)

    def update_or_assign_train(
        self,
        elem_id: str,
        elem_label: str,
        prev_elem_id: Optional[str],
        speed_mph: Optional[float],
        direction: Optional[str],
        timestamp: float,
        known_name: Optional[str] = None
    ) -> str:
        """Updates or advances an active train to a newly occupied element."""
        with self._lock:
            return self._update_or_assign_train_locked(
                elem_id, elem_label, prev_elem_id, speed_mph, direction, timestamp, known_name=known_name
            )

    def _update_or_assign_train_locked(
        self,
        elem_id: str,
        elem_label: str,
        prev_elem_id: Optional[str],
        speed_mph: Optional[float],
        direction: Optional[str],
        timestamp: float,
        known_name: Optional[str] = None
    ) -> str:
        train_name = known_name
        if not train_name and prev_elem_id:
            for tname, info in list(self.trains.items()):
                if info.get("last_element_id") == prev_elem_id and (timestamp - info.get("updated_ts", 0)) < 45.0:
                    train_name = tname
                    break
        if not train_name:
            for tname, info in list(self.trains.items()):
                if info.get("last_element_id") == elem_id or info.get("current_element_id") == elem_id:
                    train_name = tname
                    break
        if not train_name:
            train_name = f"TRN-{self._next_train_num}"
            self._next_train_num += 1

        prev_rec = self.trains.get(train_name, {})
        resolved_speed = speed_mph if speed_mph is not None else prev_rec.get("speed_mph")
        resolved_dir = direction or prev_rec.get("direction", "E")

        rec = dict(prev_rec)
        if "board_order" not in rec:
            rec["board_order"] = self._alloc_board_order()
        rec.update({
            "train_key": train_name,
            "train_name": train_name,
            "train_source": rec.get("train_source", TRAIN_SOURCE_PTC),
            "is_rf_train": rec.get("is_rf_train", False),
            "status": rec.get("status", "Inferred"),
            "speed_mph": resolved_speed,
            "speed_str": f"{resolved_speed:.1f} MPH" if resolved_speed is not None else ("-.-MPH" if rec.get("speed_str") in ("Unk.", "UNK.", None, "") else rec.get("speed_str", "-.-MPH")),
            "direction": resolved_dir,
            "last_element_id": elem_id,
            "current_element_id": elem_id,
            "last_location": f"{elem_id} ({elem_label})" if elem_label else elem_id,
            "updated_ts": timestamp,
            "time_str": time.strftime("%H:%M:%S", time.localtime(timestamp)),
            "is_dimmed": rec.get("is_dimmed", False),
            "is_receiving_packets": rec.get("is_receiving_packets", False),
            "packets_received": rec.get("packets_received", 0),
            "last_packet_ts": rec.get("last_packet_ts") or timestamp,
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
        self.trains[train_name] = rec
        return train_name

    def apply_rf_location_estimates(self, estimates: List[dict]) -> int:
        """
        Enriches active RF trains (HOT/EOT/DPU) with anonymized multi-SDR RF location
        and heading estimates fetched from Banc Cloud (GET_ESTIMATES category='train').
        Returns the number of train rows updated.
        """
        with self._lock:
            return self._apply_rf_location_estimates_locked(estimates)

    def _apply_rf_location_estimates_locked(self, estimates: List[dict]) -> int:
        if not estimates or not self.trains:
            return 0
        by_eot: Dict[str, dict] = {}
        by_dpu: Dict[str, dict] = {}
        for est in estimates:
            if not isinstance(est, dict):
                continue
            tx_key = str(est.get("tx_key") or "").strip().lower()
            uid = str(est.get("unit_id") or "").strip()
            proto = str(est.get("proto") or "").strip().lower()
            if not uid or est.get("est_lat") is None or est.get("est_lon") is None:
                continue
            if proto in ("eot", "hot") or tx_key.startswith(("eot:", "hot:")):
                norm_u = uid.zfill(5) if uid.isdigit() else uid
                prev = by_eot.get(norm_u)
                # Prefer higher-confidence or newer estimate when both HOT and EOT exist
                if prev is None or float(est.get("updated_ts", 0.0)) >= float(prev.get("updated_ts", 0.0)):
                    by_eot[norm_u] = est
            elif proto == "dpu" or tx_key.startswith("dpu:"):
                prev = by_dpu.get(uid)
                if prev is None or float(est.get("updated_ts", 0.0)) >= float(prev.get("updated_ts", 0.0)):
                    by_dpu[uid] = est

        updated = 0
        for rec in list(self.trains.values()):
            if not rec.get("is_rf_train"):
                continue
            matched = None
            eot_id = rec.get("eot_id")
            if eot_id is not None:
                norm_e = str(eot_id).strip().zfill(5) if str(eot_id).strip().isdigit() else str(eot_id).strip()
                matched = by_eot.get(norm_e)
            if matched is None:
                dpu_addr = rec.get("dpu_addr") or rec.get("dpu_id")
                if dpu_addr is not None:
                    matched = by_dpu.get(str(dpu_addr).strip())
            if matched is None:
                continue

            est_lat = float(matched["est_lat"])
            est_lon = float(matched["est_lon"])
            est_rad_km = float(matched.get("est_radius_km", 6.0))
            est_rad_mi = est_rad_km * 0.621371192
            conf = str(matched.get("confidence") or "low")
            hdg_deg = matched.get("heading_deg")
            hdg_card = str(matched.get("heading_cardinal") or "").strip()
            spd_mph = matched.get("speed_mph")

            rec["est_gps"] = [est_lat, est_lon]
            rec["est_radius_km"] = round(est_rad_km, 2)
            rec["est_confidence"] = conf
            rec["est_heading_deg"] = hdg_deg
            rec["est_heading_cardinal"] = hdg_card
            rec["est_speed_mph"] = spd_mph
            rec["est_sample_count"] = int(matched.get("sample_count", 0))
            rec["est_updated_ts"] = float(matched.get("updated_ts", 0.0))

            hdg_part = f" {hdg_card}" if hdg_card else ""
            rec["last_location"] = f"RF~{est_lat:.3f},{est_lon:.3f} (±{est_rad_mi:.1f}mi{hdg_part})"
            if hdg_card and str(rec.get("direction") or "").strip() in ("", "---", "?", "Unk."):
                rec["direction"] = f"~{hdg_card}"
            updated += 1
        return updated

    def delete_train(self, train_key: str) -> Optional[dict]:
        """Deletes a train by its key or assigned identifier."""
        with self._lock:
            matched_key = None
            if train_key in self.trains:
                matched_key = train_key
            else:
                for k, trn in list(self.trains.items()):
                    if trn.get("train_name") == train_key or str(trn.get("assigned_id")) == str(train_key):
                        matched_key = k
                        break
            if matched_key:
                self._rssi_history.pop(matched_key, None)
                self._rf_events.pop(matched_key, None)
                self._pair_corr_scores = {
                    pk: sc for pk, sc in self._pair_corr_scores.items()
                    if matched_key not in pk
                }
                removed = self.trains.pop(matched_key, None)
                if isinstance(removed, dict):
                    removed.pop("_signal_history", None)
                return removed
            return None

    def get_train_signal_history(self, train_key: str) -> dict:
        """Returns bounded signal path history for a train (newest first)."""
        q = str(train_key or "").strip()
        if not q:
            return {"ok": False, "error": "Missing train key", "entries": []}
        with self._lock:
            trn = self.trains.get(q)
            if trn is None:
                for t in self.trains.values():
                    if t.get("train_name") == q or str(t.get("assigned_id") or "") == q:
                        trn = t
                        break
            if not isinstance(trn, dict):
                return {"ok": False, "error": "Train not found", "train_key": q, "entries": []}
            hist = list(trn.get("_signal_history") or ())
            return {
                "ok": True,
                "train_key": str(trn.get("train_key") or q),
                "train_name": str(trn.get("assigned_name") or trn.get("train_name") or q),
                "status": str(trn.get("status") or ""),
                "entries": [dict(e) for e in reversed(hist)],
            }

    def prune_rf_trains(self, now: Optional[float] = None, rf_max_age: float = RF_TRAIN_TIMEOUT_SEC) -> List[str]:
        """Deletes EOT/HOT, DPU, and EMP RF trains (and stale 1-packet candidates) after 7 minutes (420s) of inactivity."""
        with self._lock:
            return self._prune_rf_trains_locked(now=now, rf_max_age=rf_max_age)

    def _prune_rf_trains_locked(self, now: Optional[float] = None, rf_max_age: float = RF_TRAIN_TIMEOUT_SEC) -> List[str]:
        cur_now = float(now) if now is not None else time.time()
        expired_pending = [
            tkey for tkey, rec in self._rf_pending.items()
            if (cur_now - float(rec.get("last_packet_ts") or rec.get("updated_ts") or 0.0)) >= float(rf_max_age)
        ]
        for tkey in expired_pending:
            self._rf_pending.pop(tkey, None)
            self._rssi_history.pop(tkey, None)
            self._rf_events.pop(tkey, None)

        if len(self._rf_pending) > 256:
            ordered_p = sorted(
                self._rf_pending.keys(),
                key=lambda k: float(self._rf_pending[k].get("last_packet_ts") or self._rf_pending[k].get("updated_ts") or 0.0),
            )
            for tkey in ordered_p[: len(self._rf_pending) - 256]:
                self._rf_pending.pop(tkey, None)
                self._rssi_history.pop(tkey, None)
                self._rf_events.pop(tkey, None)

        expired = [
            tkey for tkey, rec in list(self.trains.items())
            if rec.get("is_rf_train")
            and (cur_now - float(rec.get("last_packet_ts") or rec.get("updated_ts") or 0.0)) >= float(rf_max_age)
        ]
        for tkey in expired:
            self.delete_train(tkey)

        rf_keys = [
            k for k, r in list(self.trains.items())
            if r.get("is_rf_train") and not r.get("assigned_id") and not r.get("assigned_name")
        ]
        if len(rf_keys) > 256:
            rf_keys.sort(
                key=lambda k: float(self.trains[k].get("last_packet_ts") or self.trains[k].get("updated_ts") or 0.0)
            )
            for tkey in rf_keys[: len(rf_keys) - 256]:
                if self.delete_train(tkey) is not None:
                    expired.append(tkey)

        if self._pair_corr_scores:
            self._pair_corr_scores = {
                pk: (sc, pts) for pk, (sc, pts) in self._pair_corr_scores.items()
                if (cur_now - pts) <= 180.0 and pk[0] in self.trains and pk[1] in self.trains
            }
        return expired

    def prune_inactive(self, active_elem_ids: set, now: float, max_age: float = 180.0):
        """Cleans up stale orphaned PTC records (max_age) and expired RF trains (7 minutes / 420s)."""
        with self._lock:
            self.prune_rf_trains(now=now, rf_max_age=RF_TRAIN_TIMEOUT_SEC)
            to_delete = []
            for tname, rec in list(self.trains.items()):
                if rec.get("is_rf_train") or rec.get("is_observed") or rec.get("status") == "Potential" or bool(rec.get("initial_signal_id")):
                    continue
                if rec.get("current_element_id") in active_elem_ids or rec.get("last_element_id") in active_elem_ids:
                    continue
                occ_elems = rec.get("occupied_elements") or []
                if any(eid in active_elem_ids for eid in occ_elems):
                    continue
                if (now - rec.get("updated_ts", 0.0)) > max_age:
                    to_delete.append(tname)
            for tname in to_delete:
                self.delete_train(tname)

    def to_state_dict(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> dict:
        """Serializes all trains on the Train Board in stable row order (no row jumping on updates)."""
        with self._lock:
            return self._to_state_dict_locked(layout_wiu_ids=layout_wiu_ids, rrdata=rrdata, now=now)

    def _to_state_dict_locked(self, layout_wiu_ids: Optional[set] = None, rrdata: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> dict:
        cur_now = float(now) if now is not None else time.time()
        self.prune_rf_trains(now=cur_now, rf_max_age=RF_TRAIN_TIMEOUT_SEC)
        # Keep stable board_order ascending so rows stay pinned in place until deleted
        trains_snapshot = list(self.trains.values())
        for r in trains_snapshot:
            if "board_order" not in r:
                r["board_order"] = self._alloc_board_order()
        sorted_raw = sorted(
            (r for r in trains_snapshot if is_train_visible_on_board(r)),
            key=lambda r: (int(r.get("board_order", 0)), float(r.get("created_ts", 0.0))),
        )
        sorted_trains: List[dict] = []
        for rec in sorted_raw:
            out_r = {k: v for k, v in rec.items() if not k.startswith("_")}
            if "_inferred_span_elements" in rec:
                out_r["inferred_span_elements"] = list(rec.get("_inferred_span_elements") or [])
            if "_signal_history" in rec:
                out_r["signal_history_count"] = len(rec.get("_signal_history") or ())
            out_r.setdefault("train_source", TRAIN_SOURCE_PTC)
            out_r.setdefault("is_rf_train", False)
            out_r.setdefault("rssi_avg", None)
            out_r.setdefault("rssi_trend", "NONE")
            out_r.setdefault("rssi_trend_label", "---")
            out_r.setdefault("psi", None)
            out_r.setdefault("motion", None)
            out_r.setdefault("marker_light", None)
            out_r.setdefault("light_str", "---")
            ref_ts = float(out_r.get("last_packet_ts") or out_r.get("updated_ts") or cur_now)
            age_s = max(0.0, cur_now - ref_ts)
            max_age_s = RF_TRAIN_TIMEOUT_SEC if out_r.get("is_rf_train") else 180.0
            out_r["age_sec"] = round(age_s, 1)
            out_r["rf_timeout_sec"] = RF_TRAIN_TIMEOUT_SEC if out_r.get("is_rf_train") else None
            out_r["fade_factor"] = round(compute_train_fade_factor(age_s, max_age_s), 3)
            sorted_trains.append(out_r)
        last_ts = max((r.get("updated_ts", 0.0) for r in sorted_raw), default=0.0)
        tentative_trains: List[dict] = []
        for r in trains_snapshot:
            if not r.get("is_rf_train") and not r.get("is_observed") and r.get("status") in ("Potential", "Inferred", "Confirmed"):
                tentative_trains.append({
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
                    "last_drop_reason": r.get("_last_drop_reason", ""),
                })
        return {
            "id": self.id,
            "elem_type": self.elem_type,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "max_len": self.max_len,
            "packets_received": len(sorted_trains),
            "last_packet_ts": last_ts,
            "last_status": f"{len(sorted_trains)} train(s) tracked",
            "trains": sorted_trains,
            "tentative_trains": tentative_trains,
            "inference_seq": int(self._inference_seq),
            "inference_audit": [dict(e) for e in list(self.inference_audit)[-50:]][::-1],
        }


# Maintain backward-compatible class aliases
TrainScroller = TrainTracker
TrainBoard = TrainTracker


class SignalMastEdge:
    """
    Precompiled directed track corridor between two facing governing Signal Masts
    (or from a mast to an open layout boundary). Stores static topology, required
    turnout positions, block list, and length so runtime alignment checks are O(1)
    and completely decoupled from hardware/inferred track occupancy.
    """
    __slots__ = (
        "from_mast",
        "to_mast",
        "to_sig_ids",
        "to_dirs",
        "span_elements",
        "span_dirs",
        "required_turnouts",
        "allowed_from_sig_ids",
        "distance_miles",
        "entry_dir",
        "exit_dir",
    )

    def __init__(
        self,
        from_mast: Tuple[Any, ...],
        to_mast: Optional[Tuple[Any, ...]],
        to_sig_ids: Tuple[str, ...],
        to_dirs: Tuple[str, ...],
        span_elements: Tuple[str, ...],
        span_dirs: Tuple[str, ...],
        required_turnouts: Tuple[Tuple[str, int], ...],
        allowed_from_sig_ids: Optional[Tuple[str, ...]],
        distance_miles: float,
        entry_dir: str,
        exit_dir: str,
    ):
        self.from_mast = from_mast
        self.to_mast = to_mast
        self.to_sig_ids = to_sig_ids
        self.to_dirs = to_dirs
        self.span_elements = span_elements
        self.span_dirs = span_dirs
        self.required_turnouts = required_turnouts
        self.allowed_from_sig_ids = allowed_from_sig_ids
        self.distance_miles = float(distance_miles)
        self.entry_dir = entry_dir
        self.exit_dir = exit_dir

    def is_aligned(self, elements: Dict[str, Any], from_sig_id: Optional[str] = None) -> bool:
        if self.allowed_from_sig_ids is not None and from_sig_id:
            if from_sig_id not in self.allowed_from_sig_ids:
                return False
        for tid, req_st in self.required_turnouts:
            t_el = elements.get(tid)
            if t_el is None:
                return False
            cur_st = getattr(t_el, "_state", getattr(t_el, "switch_state", 0))
            if cur_st != req_st:
                return False
        return True


class SignalMastNode:
    """Precompiled logical signal mast grouping all heads sharing (protects, rear, dir)."""
    __slots__ = (
        "mast_key",
        "canonical_id",
        "signal_ids",
        "signals",
        "direction",
        "protects_element",
        "rear_element",
        "edges_out",
    )

    def __init__(self, mast_key: Tuple[Any, ...], sigs: List[Any]):
        pos_rank = {"top": 0, "middle": 1, "mid": 1, "bottom": 2, "bot": 2}
        ordered = sorted(
            sigs,
            key=lambda s: (
                pos_rank.get(str(getattr(s, "position", "top")).lower(), 9),
                str(getattr(s, "id", "")),
            ),
        )
        first = ordered[0]
        self.mast_key = mast_key
        self.canonical_id = str(getattr(first, "id", ""))
        self.signal_ids = tuple(str(getattr(s, "id", "")) for s in ordered)
        self.signals = tuple(ordered)
        self.direction = str(getattr(first, "direction", "E") or "E")
        self.protects_element = getattr(first, "protects_element", None)
        self.rear_element = getattr(first, "rear_element", None) or None
        self.edges_out: List[SignalMastEdge] = []

    def is_permissive(self, elements: Dict[str, Any], only_aligned: bool = True) -> bool:
        for s in self.signals:
            if getattr(s, "is_dark", False):
                continue
            if not getattr(s, "is_permissive", False):
                continue
            if only_aligned and self.protects_element:
                prot_el = elements.get(self.protects_element)
                if prot_el is not None and getattr(prot_el, "elem_type", "") == "turnout":
                    if self.rear_element == getattr(prot_el, "common_neighbor", None):
                        st = getattr(prot_el, "_state", 0)
                        pos = str(getattr(s, "position", "top")).lower()
                        if st == 0 and pos != "top":
                            continue
                        if st == 1 and pos not in ("middle", "mid", "bottom", "bot"):
                            continue
            return True
        return False

    def is_restricted(self) -> bool:
        non_dark = [s for s in self.signals if not getattr(s, "is_dark", False)]
        return bool(non_dark) and all(getattr(s, "is_restricted", False) for s in non_dark)


class SignalGraph:
    """
    Precompiled directed mast-to-mast Signal Graph over all tracks, turnouts,
    and TrackJumps. Enables O(1) edge alignment checks, K-hop forward search,
    and span resolution completely independent of track occupancy.
    """

    def __init__(self, elements: Dict[str, Any], jump_fn: Optional[Any] = None, sigs_by_elem: Optional[Dict[str, List[Any]]] = None):
        self.nodes: Dict[Tuple[Any, ...], SignalMastNode] = {}
        self.sig_to_mast: Dict[str, Tuple[Any, ...]] = {}
        self._build(elements, jump_fn=jump_fn, sigs_by_elem=sigs_by_elem)

    @staticmethod
    def mast_key(sig: Any) -> Tuple[Any, ...]:
        prot = getattr(sig, "protects_element", None) or ""
        rear = getattr(sig, "rear_element", None) or ""
        sdir = getattr(sig, "direction", None) or "E"
        if prot or rear:
            return (prot, rear, sdir)
        return ("SIG", str(getattr(sig, "id", "")))

    def get_mast_for_signal(self, sig_or_id: Any) -> Optional[SignalMastNode]:
        if sig_or_id is None:
            return None
        sid = sig_or_id if isinstance(sig_or_id, str) else getattr(sig_or_id, "id", "")
        mk = self.sig_to_mast.get(str(sid))
        if mk is not None:
            return self.nodes.get(mk)
        if not isinstance(sig_or_id, str):
            return self.nodes.get(self.mast_key(sig_or_id))
        return None

    def _build(self, elements: Dict[str, Any], jump_fn: Optional[Any] = None, sigs_by_elem: Optional[Dict[str, List[Any]]] = None):
        by_mast: Dict[Tuple[Any, ...], List[Any]] = {}
        local_sigs_by_elem: Dict[str, List[Any]] = sigs_by_elem if sigs_by_elem is not None else {}
        build_sbe = (sigs_by_elem is None)
        for el in elements.values():
            if getattr(el, "elem_type", "") == "signal" or hasattr(el, "is_permissive"):
                mk = self.mast_key(el)
                by_mast.setdefault(mk, []).append(el)
                if build_sbe:
                    sp = getattr(el, "protects_element", None)
                    sr = getattr(el, "rear_element", None)
                    if sp:
                        local_sigs_by_elem.setdefault(sp, []).append(el)
                    if sr and sr != sp:
                        local_sigs_by_elem.setdefault(sr, []).append(el)

        for mk, sigs in by_mast.items():
            node = SignalMastNode(mk, sigs)
            self.nodes[mk] = node
            for s in sigs:
                sid = str(getattr(s, "id", ""))
                if sid:
                    self.sig_to_mast[sid] = mk

        resolver = jump_fn or (lambda nid, ndir, cid: TrainInferenceManager.resolve_through_jump(elements, nid, ndir, cid))

        for mk, node in self.nodes.items():
            self._compile_node_edges(node, elements, local_sigs_by_elem, resolver)

    def _compile_node_edges(
        self,
        node: SignalMastNode,
        elements: Dict[str, Any],
        sigs_by_elem: Dict[str, List[Any]],
        jump_fn: Any,
    ):
        start_id = node.protects_element
        if not start_id or start_id not in elements:
            return
        init_prev = node.rear_element
        first_el = elements.get(start_id)
        if first_el and getattr(first_el, "elem_type", "") == "track":
            nbrs = getattr(first_el, "neighbors", {}) or {}
            if init_prev in nbrs.get(node.direction, []):
                init_prev = None

        # DFS stack entries: (curr_id, prev_id, curr_dir, span_eids, span_dirs, req_turnouts, visited_set, dist_mi, allowed_sids)
        stack: List[Tuple[Any, ...]] = [
            (start_id, init_prev, node.direction, [], [], [], set(), 0.0, None)
        ]
        seen_edge_sigs: Set[Tuple[Any, ...]] = set()

        while stack:
            curr_id, prev_id, curr_dir, span_eids, span_dirs, req_tos, visited, dist_mi, allowed_sids = stack.pop()
            if not curr_id or curr_id in visited or len(span_eids) > 120:
                continue
            curr_el = elements.get(curr_id)
            if curr_el is None:
                continue
            etype = getattr(curr_el, "elem_type", "")
            if etype not in ("track", "turnout"):
                continue

            el_len = float(getattr(curr_el, "length_miles", 0.5) or 0.5)
            new_dist = dist_mi + max(0.0, el_len)
            new_visited = set(visited)
            new_visited.add(curr_id)

            branches: List[Tuple[Optional[str], str, str, Tuple[Tuple[str, int], ...], Optional[Tuple[str, ...]]]] = []
            if etype == "track":
                if hasattr(curr_el, "next_in_direction"):
                    nid, ndir = curr_el.next_in_direction(curr_dir, prev_id=prev_id)
                else:
                    nid, ndir = (None, curr_dir)
                branches.append((nid, ndir, curr_dir, (), allowed_sids))
            else:
                common_nbr = getattr(curr_el, "common_neighbor", None)
                norm_nbr = getattr(curr_el, "normal_neighbor", None)
                rev_nbr = getattr(curr_el, "reverse_neighbor", None)
                orient = getattr(curr_el, "orientation", "")
                norm_dir = getattr(curr_el, "normal_dir", curr_dir) or curr_dir
                rev_dir = getattr(curr_el, "reverse_dir", curr_dir) or curr_dir
                is_first_step = (len(span_eids) == 0)

                def _mast_heads_with_shared_hw(pos_filter: Tuple[str, ...]) -> Tuple[str, ...]:
                    prim_sigs = [s for s in node.signals if str(getattr(s, "position", "top")).lower() in pos_filter]
                    if not prim_sigs:
                        return ()
                    shared_wiu = {
                        (getattr(s, "wiu_id", None), getattr(s, "sig_bit_offset", None))
                        for s in prim_sigs
                        if getattr(s, "wiu_id", None) is not None and getattr(s, "sig_bit_offset", None) is not None
                    }
                    shared_ctc = {
                        (str(getattr(s, "ctc_id", "") or "").strip().lower(), str(getattr(s, "ctc_rules", "") or "").strip())
                        for s in prim_sigs
                        if str(getattr(s, "ctc_id", "") or "").strip() and str(getattr(s, "ctc_rules", "") or "").strip()
                    }
                    if not shared_wiu and not shared_ctc:
                        return tuple(str(getattr(s, "id", "")) for s in prim_sigs)
                    out_ids: List[str] = []
                    for s in node.signals:
                        sid_s = str(getattr(s, "id", ""))
                        if not sid_s:
                            continue
                        wkey = (getattr(s, "wiu_id", None), getattr(s, "sig_bit_offset", None))
                        ckey = (str(getattr(s, "ctc_id", "") or "").strip().lower(), str(getattr(s, "ctc_rules", "") or "").strip())
                        if (
                            s in prim_sigs
                            or (wkey in shared_wiu)
                            or (ckey in shared_ctc)
                        ):
                            if sid_s not in out_ids:
                                out_ids.append(sid_s)
                    return tuple(out_ids)

                if prev_id == common_nbr or (not prev_id and curr_dir in COMPATIBLE_DIRS.get(orient, ())) or (prev_id not in (norm_nbr, rev_nbr) and curr_dir in COMPATIBLE_DIRS.get(orient, ())):
                    # Facing into turnout common leg -> can take normal (0) or reverse (1)
                    if norm_nbr:
                        a0 = allowed_sids
                        if is_first_step and prev_id == common_nbr:
                            a0 = _mast_heads_with_shared_hw(("top",))
                        if a0 is None or len(a0) > 0:
                            branches.append((norm_nbr, norm_dir, norm_dir, ((curr_id, 0),), a0))
                    if rev_nbr:
                        a1 = allowed_sids
                        if is_first_step and prev_id == common_nbr:
                            a1 = _mast_heads_with_shared_hw(("middle", "mid", "bottom", "bot"))
                        if a1 is None or len(a1) > 0:
                            branches.append((rev_nbr, rev_dir, rev_dir, ((curr_id, 1),), a1))
                else:
                    # Converging from normal or reverse leg toward common leg
                    exit_dir = OPPOSITE_DIR.get(orient, curr_dir)
                    if prev_id == norm_nbr:
                        branches.append((common_nbr, exit_dir, exit_dir, ((curr_id, 0),), allowed_sids))
                    elif prev_id == rev_nbr:
                        branches.append((common_nbr, exit_dir, exit_dir, ((curr_id, 1),), allowed_sids))
                    else:
                        if norm_nbr:
                            branches.append((common_nbr, exit_dir, exit_dir, ((curr_id, 0),), allowed_sids))
                        if rev_nbr:
                            branches.append((common_nbr, exit_dir, exit_dir, ((curr_id, 1),), allowed_sids))

            for raw_next_id, raw_next_dir, elem_dir, add_tos, br_allowed in branches:
                new_span = list(span_eids) + [curr_id]
                new_dirs = list(span_dirs) + [elem_dir]
                new_tos = list(req_tos) + list(add_tos)
                next_id, next_dir = jump_fn(raw_next_id, raw_next_dir, curr_id)

                # Turnout-to-turnout crossover alignment requirement when entering next_id turnout from a leg
                if next_id and next_id in elements:
                    nel = elements[next_id]
                    if getattr(nel, "elem_type", "") == "turnout":
                        n_norm = getattr(nel, "normal_neighbor", None)
                        n_rev = getattr(nel, "reverse_neighbor", None)
                        if curr_id == n_norm and (next_id, 0) not in new_tos:
                            if any(tid == next_id and st != 0 for tid, st in new_tos):
                                continue
                            new_tos.append((next_id, 0))
                        elif curr_id == n_rev and (next_id, 1) not in new_tos:
                            if any(tid == next_id and st != 1 for tid, st in new_tos):
                                continue
                            new_tos.append((next_id, 1))

                if not next_id or next_id not in elements:
                    esig = (None, tuple(new_span), tuple(new_tos), br_allowed)
                    if esig not in seen_edge_sigs:
                        seen_edge_sigs.add(esig)
                        node.edges_out.append(SignalMastEdge(
                            from_mast=node.mast_key,
                            to_mast=None,
                            to_sig_ids=(),
                            to_dirs=(),
                            span_elements=tuple(new_span),
                            span_dirs=tuple(new_dirs),
                            required_turnouts=tuple(new_tos),
                            allowed_from_sig_ids=br_allowed,
                            distance_miles=new_dist,
                            entry_dir=node.direction,
                            exit_dir=elem_dir,
                        ))
                    continue

                step_dir = next_dir or curr_dir
                step_opp = OPPOSITE_DIR.get(step_dir, "")
                step_compat = COMPATIBLE_DIRS.get(step_dir, (step_dir,))
                # Check if a downstream facing mast begins at boundary (curr_id -> next_id)
                facing_masts: Dict[Tuple[Any, ...], SignalMastNode] = {}
                for s in sigs_by_elem.get(next_id, ()):
                    s_dir = getattr(s, "direction", "")
                    s_rear = getattr(s, "rear_element", None) or None
                    s_prot = getattr(s, "protects_element", None)
                    dir_ok = (
                        s_dir == step_dir
                        or s_dir in step_compat
                        or step_dir in COMPATIBLE_DIRS.get(s_dir, (s_dir,))
                        or (s_rear == curr_id and s_prot == next_id and s_dir != step_opp)
                    )
                    if not dir_ok:
                        continue
                    s_mk = self.sig_to_mast.get(str(getattr(s, "id", ""))) or self.mast_key(s)
                    if s_mk == node.mast_key:
                        continue
                    if (
                        (s_rear == curr_id and s_prot == next_id)
                        or (s_prot == curr_id and s_rear == next_id)
                        or (s_prot == next_id and (not s_rear or s_rear == curr_id or s_rear in new_visited))
                    ):
                        mnode = self.nodes.get(s_mk)
                        if mnode is not None:
                            facing_masts[s_mk] = mnode

                if facing_masts:
                    for tmk, mnode in facing_masts.items():
                        esig = (tmk, tuple(new_span), tuple(new_tos), br_allowed)
                        if esig not in seen_edge_sigs:
                            seen_edge_sigs.add(esig)
                            node.edges_out.append(SignalMastEdge(
                                from_mast=node.mast_key,
                                to_mast=tmk,
                                to_sig_ids=mnode.signal_ids,
                                to_dirs=(mnode.direction,),
                                span_elements=tuple(new_span),
                                span_dirs=tuple(new_dirs),
                                required_turnouts=tuple(new_tos),
                                allowed_from_sig_ids=br_allowed,
                                distance_miles=new_dist,
                                entry_dir=node.direction,
                                exit_dir=mnode.direction,
                            ))
                else:
                    stack.append((next_id, curr_id, step_dir, new_span, new_dirs, new_tos, new_visited, new_dist, br_allowed))

    def get_aligned_edges(self, sig_or_mast: Any, elements: Dict[str, Any], from_sig_id: Optional[str] = None) -> List[SignalMastEdge]:
        if isinstance(sig_or_mast, SignalMastNode):
            node = sig_or_mast
        elif isinstance(sig_or_mast, tuple):
            node = self.nodes.get(sig_or_mast)
        else:
            node = self.get_mast_for_signal(sig_or_mast)
            if from_sig_id is None and sig_or_mast is not None:
                from_sig_id = str(getattr(sig_or_mast, "id", ""))
        if node is None:
            return []
        return [e for e in node.edges_out if e.is_aligned(elements, from_sig_id=from_sig_id)]

    def find_k_hop_targets(
        self,
        from_sig: Any,
        elements: Dict[str, Any],
        max_hops: int = 3,
    ) -> Dict[Tuple[Any, ...], List[dict]]:
        """
        Bounded BFS over currently aligned MastEdges (completely independent of track
        occupancy) returning all reachable SignalMastNodes within `1..max_hops`.
        """
        start_node = self.get_mast_for_signal(from_sig)
        if start_node is None:
            return {}
        from_sid = str(getattr(from_sig, "id", ""))
        results: Dict[Tuple[Any, ...], List[dict]] = {}
        # Queue: (curr_node, curr_sig_id, hop, path_masts, path_sigs, combined_span, total_dist)
        queue: List[Tuple[SignalMastNode, Optional[str], int, List[Tuple[Any, ...]], List[str], List[str], float]] = [
            (start_node, from_sid, 0, [start_node.mast_key], [], [], 0.0)
        ]
        while queue:
            cnode, csid, hop, pmasts, psigs, pspan, pdist = queue.pop(0)
            if hop >= max_hops:
                continue
            for edge in self.get_aligned_edges(cnode, elements, from_sig_id=csid):
                if edge.to_mast is None or edge.to_mast in pmasts:
                    continue
                tnode = self.nodes.get(edge.to_mast)
                if tnode is None:
                    continue
                nhop = hop + 1
                n_masts = pmasts + [edge.to_mast]
                n_span = pspan + list(edge.span_elements)
                n_dist = pdist + edge.distance_miles
                n_sigs = psigs + [tnode.canonical_id]
                rec = {
                    "hops": nhop,
                    "to_mast": edge.to_mast,
                    "to_node": tnode,
                    "intervening_masts": pmasts[1:],
                    "intervening_sigs": psigs,
                    "span_elements": n_span,
                    "distance_miles": n_dist,
                }
                results.setdefault(edge.to_mast, []).append(rec)
                if nhop < max_hops:
                    queue.append((tnode, None, nhop, n_masts, n_sigs, n_span, n_dist))
        return results

    def trace_span_until_next_go(
        self,
        sig: Any,
        elements: Dict[str, Any],
        max_edges: int = 1,
    ) -> Tuple[List[str], List[str], Optional[str]]:
        """
        Traces the SINGLE signal-to-signal block forward from `sig` up to the
        very next facing SignalMastNode (`edge.to_mast`) along currently aligned
        turnouts (regardless of whether the next signal is GO, STOP, or DARK),
        so a single train never spans across multiple signals.
        Returns (span_element_ids, downstream_sig_ids, stop_before_elem_id).
        """
        start_node = self.get_mast_for_signal(sig)
        if start_node is None:
            return [], [], None
        sid = str(getattr(sig, "id", ""))
        span: List[str] = []
        ds_sigs: List[str] = []
        stop_elem: Optional[str] = None
        seen_masts: Set[Tuple[Any, ...]] = {start_node.mast_key}
        curr_node: Optional[SignalMastNode] = start_node
        curr_sid: Optional[str] = sid

        for _ in range(max(1, int(max_edges or 1))):
            if curr_node is None:
                break
            aligned = self.get_aligned_edges(curr_node, elements, from_sig_id=curr_sid)
            if not aligned:
                break
            edge = aligned[0]
            for eid in edge.span_elements:
                if eid not in span:
                    span.append(eid)
            if edge.to_mast is None:
                break
            tnode = self.nodes.get(edge.to_mast)
            if tnode is None:
                break
            for ts_id in tnode.signal_ids:
                if ts_id not in ds_sigs and ts_id != sid:
                    ds_sigs.append(ts_id)
            # Always stop right before the very next facing signal mast so one train spans strictly 1 signal block
            stop_elem = tnode.protects_element
            break

        return span, ds_sigs, stop_elem


class TrainInferenceManager:
    """
    Top-Down Railroad Tracking & Inference Engine:
    - Precompiled mast-to-mast SignalGraph completely decoupled from hardware occupancy
    - Route-cancel burst & flicker filtering
    - Track-Before-Confirm (ARMED -> TENTATIVE -> CONFIRMED -> COASTING)
    - GNN K-hop data association with live audit & per-element explainability
    """

    _cached_elem_id: Optional[int] = None
    _cached_elem_len: int = -1
    _cached_jumps_by_conn: Dict[str, Any] = {}
    _cached_jump_els: List[Any] = []
    _cached_turnouts: List[Any] = []
    _cached_signals: List[Any] = []
    _cached_tracks: List[Any] = []
    _cached_track_turnouts: List[Any] = []
    _cached_static_track_adj: Dict[str, Set[str]] = {}
    _cached_static_track_fn_key: Optional[Any] = None
    _cached_aligned_adj: Dict[str, Set[str]] = {}
    _cached_aligned_key: Optional[Any] = None
    _cached_sig_boundaries: Set[Tuple[str, str, str]] = set()
    _cached_sigs_by_elem: Dict[str, List[Any]] = {}
    _cached_sig_sep_pairs: Set[Tuple[str, str]] = set()
    _cached_gap_by_end: Dict[str, List[Tuple[str, str, str]]] = {}
    _prev_gap_ids: Dict[int, Set[str]] = {}
    _cached_reachable: Dict[Tuple[str, str, int], Set[str]] = {}
    _cached_signal_graph: Optional[SignalGraph] = None

    @classmethod
    def invalidate_caches(cls):
        cls._cached_elem_id = None
        cls._cached_elem_len = -1
        cls._cached_jump_els = []
        cls._cached_turnouts = []
        cls._cached_signals = []
        cls._cached_tracks = []
        cls._cached_track_turnouts = []
        cls._cached_static_track_adj = {}
        cls._cached_static_track_fn_key = None
        cls._cached_aligned_adj = {}
        cls._cached_aligned_key = None
        cls._cached_sig_sep_pairs = set()
        cls._cached_gap_by_end = {}
        cls._prev_gap_ids.clear()
        cls._cached_reachable.clear()
        cls._cached_signal_graph = None

    @classmethod
    def _ensure_topology_caches(cls, elements: Dict[str, Any]):
        if cls._cached_elem_id != id(elements) or cls._cached_elem_len != len(elements):
            j_map: Dict[str, Any] = {}
            j_els: List[Any] = []
            turnouts: List[Any] = []
            signals: List[Any] = []
            tracks: List[Any] = []
            track_turnouts: List[Any] = []
            s_set: Set[Tuple[str, str, str]] = set()
            s_by_el: Dict[str, List[Any]] = {}
            sig_sep: Set[Tuple[str, str]] = set()
            for el in elements.values():
                et = getattr(el, "elem_type", "")
                if et == "track":
                    tracks.append(el)
                    track_turnouts.append(el)
                elif et == "turnout":
                    turnouts.append(el)
                    track_turnouts.append(el)
                elif et == "track_jump":
                    j_els.append(el)
                    conn = getattr(el, "connected_element", None)
                    if conn:
                        j_map[conn] = el
                elif et == "signal" or hasattr(el, "is_permissive"):
                    signals.append(el)
                    s_dir = getattr(el, "direction", "")
                    s_rear = getattr(el, "rear_element", None)
                    s_prot = getattr(el, "protects_element", None)
                    if s_prot:
                        s_by_el.setdefault(s_prot, []).append(el)
                    if s_rear and s_rear != s_prot:
                        s_by_el.setdefault(s_rear, []).append(el)
                    if s_rear and s_prot:
                        sig_sep.add((s_rear, s_prot))
                        sig_sep.add((s_prot, s_rear))
                        if s_dir:
                            s_set.add((s_rear, s_prot, s_dir))
                            s_set.add((s_prot, s_rear, s_dir))

            # Include single-ended signals (protects_element or rear_element only) using neighbor direction
            for el in signals:
                s_dir = getattr(el, "direction", "")
                s_rear = getattr(el, "rear_element", None)
                s_prot = getattr(el, "protects_element", None)
                if s_prot and not s_rear and s_dir:
                    prot_obj = elements.get(s_prot)
                    if prot_obj is not None:
                        opp = OPPOSITE_DIR.get(s_dir, "")
                        nbrs = getattr(prot_obj, "neighbors", None) or {}
                        cands = nbrs.get(opp, []) if opp else []
                        for nid in ([cands] if isinstance(cands, str) else cands):
                            if nid:
                                sig_sep.add((nid, s_prot))
                                sig_sep.add((s_prot, nid))
                elif s_rear and not s_prot and s_dir:
                    rear_obj = elements.get(s_rear)
                    if rear_obj is not None:
                        nbrs = getattr(rear_obj, "neighbors", None) or {}
                        cands = nbrs.get(s_dir, [])
                        for nid in ([cands] if isinstance(cands, str) else cands):
                            if nid:
                                sig_sep.add((s_rear, nid))
                                sig_sep.add((nid, s_rear))

            # Precompute direct 3-track unseparated triples (u <-> mid <-> v) for O(K) middle-gap occupancy inference
            gap_by_end: Dict[str, List[Tuple[str, str, str]]] = {}
            seen_triples: Set[Tuple[str, str, str]] = set()
            for mid_el in tracks:
                mid_id = getattr(mid_el, "id", "")
                if not mid_id:
                    continue
                nbrs = getattr(mid_el, "neighbors", None) or {}
                if len(nbrs) < 2:
                    continue
                port_tracks: List[Tuple[str, str]] = []
                for ndir, nval in nbrs.items():
                    cands = [nval] if isinstance(nval, str) else list(nval or [])
                    for nid in cands:
                        if not nid or nid == mid_id or (mid_id, nid) in sig_sep:
                            continue
                        nbr_obj = elements.get(nid)
                        if nbr_obj is not None and getattr(nbr_obj, "elem_type", "") == "track":
                            port_tracks.append((ndir, nid))
                if len(port_tracks) < 2:
                    continue
                n_pt = len(port_tracks)
                for i in range(n_pt):
                    d1, u = port_tracks[i]
                    for j in range(i + 1, n_pt):
                        d2, v = port_tracks[j]
                        if u == v or d1 == d2:
                            continue
                        a, b = (u, v) if u < v else (v, u)
                        key = (a, mid_id, b)
                        if key in seen_triples:
                            continue
                        seen_triples.add(key)
                        gap_by_end.setdefault(a, []).append(key)
                        gap_by_end.setdefault(b, []).append(key)

            cls._cached_elem_id = id(elements)
            cls._cached_elem_len = len(elements)
            cls._cached_jumps_by_conn = j_map
            cls._cached_jump_els = j_els
            cls._cached_turnouts = turnouts
            cls._cached_signals = signals
            cls._cached_tracks = tracks
            cls._cached_track_turnouts = track_turnouts
            cls._cached_static_track_adj = {}
            cls._cached_static_track_fn_key = None
            cls._cached_aligned_adj = {}
            cls._cached_aligned_key = None
            cls._cached_sig_boundaries = s_set
            cls._cached_sigs_by_elem = s_by_el
            cls._cached_sig_sep_pairs = sig_sep
            cls._cached_gap_by_end = gap_by_end
            cls._prev_gap_ids.pop(id(elements), None)
            cls._cached_reachable.clear()
            cls._cached_signal_graph = SignalGraph(elements, sigs_by_elem=s_by_el)

    @classmethod
    def get_signal_graph(cls, elements: Dict[str, Any]) -> SignalGraph:
        cls._ensure_topology_caches(elements)
        if cls._cached_signal_graph is None:
            cls._cached_signal_graph = SignalGraph(elements, sigs_by_elem=cls._cached_sigs_by_elem)
        return cls._cached_signal_graph

    @classmethod
    def resolve_through_jump(
        cls,
        elements: Dict[str, Any],
        next_id: Optional[str],
        next_dir: str,
        curr_id: Optional[str] = None
    ) -> Tuple[Optional[str], str]:
        """Traverse through TrackJump pairings if encountered."""
        jump_el = None
        if next_id and next_id in elements:
            cand = elements[next_id]
            if getattr(cand, "elem_type", "") == "track_jump":
                jump_el = cand
        elif curr_id and curr_id in elements:
            cls._ensure_topology_caches(elements)
            if not cls._cached_jump_els:
                return next_id, next_dir
            cand_j = cls._cached_jumps_by_conn.get(curr_id)
            if cand_j is not None and getattr(cand_j, "connected_element", None) == curr_id and getattr(cand_j, "id", "") in elements:
                jump_el = cand_j
            else:
                for el in cls._cached_jump_els:
                    if getattr(el, "connected_element", None) == curr_id:
                        jump_el = el
                        cls._cached_jumps_by_conn[curr_id] = el
                        break
        if not jump_el:
            return next_id, next_dir

        partner = None
        paired_id = getattr(jump_el, "paired_jump_id", None)
        if paired_id and paired_id in elements:
            p = elements[paired_id]
            if getattr(p, "elem_type", "") == "track_jump" and getattr(p, "id", "") != getattr(jump_el, "id", ""):
                partner = p
        if not partner:
            target_letter = (getattr(jump_el, "letter", "") or "").strip().upper()
            if target_letter:
                cls._ensure_topology_caches(elements)
                j_id = getattr(jump_el, "id", "")
                for el in cls._cached_jump_els:
                    if (
                        getattr(el, "id", "") != j_id
                        and (getattr(el, "letter", "") or "").strip().upper() == target_letter
                    ):
                        partner = el
                        break
        if partner and getattr(partner, "connected_element", None):
            return partner.connected_element, next_dir
        return next_id, next_dir

    @classmethod
    def trace_signal_green_path(
        cls,
        sig: Any,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
        ignore_occupancy: bool = False,
    ) -> List[Tuple[str, str]]:
        """
        Traces the downstream lined path from a permissive signal across connected
        tracks, turnouts (respecting switch alignment), and track jumps.
        When ignore_occupancy=True, track/turnout occupancy bits never truncate the path.
        """
        path: List[Tuple[str, str]] = []
        curr_id = getattr(sig, "protects_element", None)
        prev_id = getattr(sig, "rear_element", None)
        curr_dir = getattr(sig, "direction", "E")
        visited: Set[str] = set()

        first_el = elements.get(curr_id) if curr_id else None
        if first_el and getattr(first_el, "elem_type", "") == "track":
            neighbors = getattr(first_el, "neighbors", {})
            if prev_id in neighbors.get(curr_dir, []):
                prev_id = None
        if first_el and getattr(first_el, "elem_type", "") == "turnout":
            if prev_id == getattr(first_el, "common_neighbor", None):
                st = getattr(first_el, "_state", 0)
                pos = getattr(sig, "position", "")
                if st == 0 and pos != "top":
                    return []
                if st == 1 and pos not in ("middle", "bottom"):
                    return []

        jump_fn = resolve_jump_fn or (lambda nid, ndir, cid: cls.resolve_through_jump(elements, nid, ndir, cid))

        cls._ensure_topology_caches(elements)
        sigs_by_elem = cls._cached_sigs_by_elem

        while curr_id and curr_id not in visited:
            visited.add(curr_id)
            curr_el = elements.get(curr_id)
            if not curr_el:
                break
            etype = getattr(curr_el, "elem_type", "")
            if etype not in ("track", "turnout"):
                break
            if not ignore_occupancy and getattr(curr_el, "is_occupied", False):
                break

            next_id, next_dir = None, curr_dir
            if etype == "track":
                if hasattr(curr_el, "next_in_direction"):
                    next_id, next_dir = curr_el.next_in_direction(curr_dir, prev_id=prev_id)
                elem_dir = curr_dir
            elif etype == "turnout":
                common_nbr = getattr(curr_el, "common_neighbor", None)
                orient = getattr(curr_el, "orientation", "")
                if prev_id == common_nbr or curr_dir in COMPATIBLE_DIRS.get(orient, ()):
                    next_id = curr_el.active_branch_neighbor() if hasattr(curr_el, "active_branch_neighbor") else None
                    next_dir = curr_el.active_branch_dir() if hasattr(curr_el, "active_branch_dir") else curr_dir
                    elem_dir = next_dir
                else:
                    next_id = common_nbr
                    next_dir = OPPOSITE_DIR.get(orient, curr_dir)
                    elem_dir = next_dir
            else:
                elem_dir = curr_dir

            path.append((curr_id, elem_dir))
            next_id, next_dir = jump_fn(next_id, next_dir, curr_id)

            if not next_id:
                break
            next_el = elements.get(next_id)
            if next_el and getattr(next_el, "elem_type", "") == "turnout":
                norm_nbr = getattr(next_el, "normal_neighbor", None)
                rev_nbr = getattr(next_el, "reverse_neighbor", None)
                if curr_id in (norm_nbr, rev_nbr):
                    active_nbr = next_el.active_branch_neighbor() if hasattr(next_el, "active_branch_neighbor") else None
                    if curr_id != active_nbr:
                        break

            # Check intervening signals facing step_dir into next_id (never treat unrelated opposite-leg signals as blocking)
            step_dir = next_dir or curr_dir
            step_opp = OPPOSITE_DIR.get(step_dir, "")
            step_compat = COMPATIBLE_DIRS.get(step_dir, (step_dir,))
            cand_sigs = sigs_by_elem.get(next_id, ())
            facing_sigs = []
            for s in cand_sigs:
                s_dir = getattr(s, "direction", "")
                s_prot = getattr(s, "protects_element", None)
                s_rear = getattr(s, "rear_element", None)
                if not (
                    s_dir == step_dir
                    or s_dir in step_compat
                    or step_dir in COMPATIBLE_DIRS.get(s_dir, (s_dir,))
                    or (s_rear == curr_id and s_prot == next_id and s_dir != step_opp)
                ):
                    continue
                if (
                    (s_rear == curr_id and s_prot == next_id)
                    or (s_prot == curr_id and s_rear == next_id)
                    or (s_prot == next_id and (not s_rear or s_rear in visited))
                ):
                    facing_sigs.append(s)
            facing_sigs = cls._select_governing_mast_heads(facing_sigs, curr_id, elements, single=False)
            active_sigs = [s for s in facing_sigs if not getattr(s, "is_dark", False)]
            if active_sigs and all(getattr(s, "is_restricted", False) for s in active_sigs):
                break

            prev_id, curr_id, curr_dir = curr_id, next_id, next_dir

        return path

    @staticmethod
    def _is_same_signal_mast(sig_a: Any, sig_b: Any) -> bool:
        if sig_a is None or sig_b is None:
            return False
        return (
            getattr(sig_a, "protects_element", None) == getattr(sig_b, "protects_element", None)
            and getattr(sig_a, "direction", None) == getattr(sig_b, "direction", None)
            and (getattr(sig_a, "rear_element", None) or None) == (getattr(sig_b, "rear_element", None) or None)
        )

    @classmethod
    def _select_governing_mast_heads(
        cls,
        heads: List[Any],
        curr_id: Optional[str],
        elements: Dict[str, Any],
        single: bool = False,
    ) -> List[Any]:
        """Filters multi-head signal mast heads by turnout route alignment and active permissive aspect."""
        if len(heads) <= 1:
            return heads
        # Group by mast identity so independent masts at the same step are filtered separately
        mast_groups: Dict[Tuple[Any, Any, Any], List[Any]] = {}
        order: List[Tuple[Any, Any, Any]] = []
        for s in heads:
            mk = (
                getattr(s, "protects_element", None),
                getattr(s, "rear_element", None) or None,
                getattr(s, "direction", None),
            )
            if mk not in mast_groups:
                mast_groups[mk] = []
                order.append(mk)
            mast_groups[mk].append(s)

        pos_pref_norm = {"top": 0, "middle": 1, "mid": 1, "bottom": 2, "bot": 2}
        pos_pref_rev = {"bottom": 0, "bot": 0, "middle": 1, "mid": 1, "top": 2}
        selected: List[Any] = []
        for mk in order:
            grp = mast_groups[mk]
            if len(grp) == 1:
                selected.append(grp[0])
                continue
            prot_id, rear_id, _ = mk
            target_el = elements.get(prot_id) if prot_id else None
            filtered = grp
            st = None
            if target_el is not None and getattr(target_el, "elem_type", "") == "turnout":
                com_id = getattr(target_el, "common_neighbor", None)
                if rear_id == com_id or (not rear_id and curr_id == com_id):
                    st = getattr(target_el, "_state", 0)
                    want_pos = ("top",) if st == 0 else ("middle", "mid", "bottom", "bot")
                    pos_matches = [s for s in grp if str(getattr(s, "position", "top")).lower() in want_pos]
                    if pos_matches:
                        filtered = pos_matches
            # If one head on the mast is actively permissive while others are red, prefer the permissive head(s)
            perm_matches = [
                s for s in filtered
                if getattr(s, "is_permissive", False) and not getattr(s, "is_dark", False)
            ]
            if perm_matches:
                filtered = perm_matches
            if single and len(filtered) > 1:
                rank_map = pos_pref_rev if st == 1 else pos_pref_norm
                filtered = [min(filtered, key=lambda s: rank_map.get(str(getattr(s, "position", "top")).lower(), 9))]
            selected.extend(filtered)
        return selected

    @classmethod
    def extract_downstream_signals(
        cls,
        sig: Any,
        path: List[Tuple[str, str]],
        elements: Dict[str, Any]
    ) -> List[str]:
        """Extracts all downstream signals along the path in order."""
        if not path:
            return []
        sig_id = getattr(sig, "id", "")
        downstream: List[str] = []
        cls._ensure_topology_caches(elements)
        sigs_by_elem = cls._cached_sigs_by_elem
        visited_so_far: Set[str] = set()

        for i in range(len(path)):
            curr_id, curr_dir = path[i]
            visited_so_far.add(curr_id)
            next_id = path[i + 1][0] if i + 1 < len(path) else None
            curr_el = elements.get(curr_id)
            step_cands: List[Any] = []
            seen_cand: Set[int] = set()
            cands = list(sigs_by_elem.get(curr_id, ()))
            if next_id:
                cands.extend(sigs_by_elem.get(next_id, ()))
            for s in cands:
                if id(s) in seen_cand:
                    continue
                seen_cand.add(id(s))
                s_id = getattr(s, "id", "")
                s_dir = getattr(s, "direction", "")
                s_rear = getattr(s, "rear_element", None) or None
                s_prot = getattr(s, "protects_element", None)
                dir_ok = (
                    s_dir == curr_dir
                    or s_dir in COMPATIBLE_DIRS.get(curr_dir, (curr_dir,))
                    or curr_dir in COMPATIBLE_DIRS.get(s_dir, (s_dir,))
                    or (next_id and s_rear == curr_id and s_prot == next_id and s_dir != OPPOSITE_DIR.get(curr_dir, ""))
                )
                if s_id == sig_id or cls._is_same_signal_mast(s, sig) or not dir_ok:
                    continue
                is_match = False
                if next_id:
                    if (
                        (s_rear == curr_id and s_prot == next_id)
                        or (s_prot == curr_id and s_rear == next_id)
                        or (s_prot == next_id and (not s_rear or s_rear in visited_so_far) and s_id not in downstream)
                    ):
                        is_match = True
                elif i > 0:
                    if s_prot == curr_id and (not s_rear or s_rear in visited_so_far):
                        is_match = True
                    elif s_rear == curr_id and s_prot:
                        # End-of-path restricted signal protecting next element in curr_dir: verify active route allows curr_id -> s_prot
                        if curr_el is not None and getattr(curr_el, "elem_type", "") == "turnout":
                            com_id = getattr(curr_el, "common_neighbor", None)
                            act_id = curr_el.active_branch_neighbor() if hasattr(curr_el, "active_branch_neighbor") else None
                            prev_path_id = path[i - 1][0] if i > 0 else None
                            if prev_path_id == com_id:
                                is_match = (s_prot == act_id)
                            else:
                                is_match = (s_prot == com_id)
                        else:
                            is_match = True
                if is_match and s_id not in downstream:
                    step_cands.append(s)
            for s in cls._select_governing_mast_heads(step_cands, curr_id, elements, single=True):
                sid = getattr(s, "id", "")
                if sid and sid not in downstream:
                    downstream.append(sid)
        return downstream

    @classmethod
    def are_elements_continuous(
        cls,
        el1_id: str,
        el2_id: str,
        travel_dir: str,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None
    ) -> bool:
        """Determines if two track/turnout elements are directly connected in travel_dir."""
        if not el1_id or not el2_id:
            return False
        if el1_id == el2_id:
            return True
        el1 = elements.get(el1_id)
        el2 = elements.get(el2_id)
        if not el1 or not el2:
            return False

        jump_fn = resolve_jump_fn or (lambda nid, ndir, cid: cls.resolve_through_jump(elements, nid, ndir, cid))

        if getattr(el1, "elem_type", "") == "track":
            nxt, _ = el1.next_in_direction(travel_dir) if hasattr(el1, "next_in_direction") else (None, travel_dir)
            res, _ = jump_fn(nxt, travel_dir, el1_id)
            if nxt == el2_id or res == el2_id:
                return True
            neighbors = getattr(el1, "neighbors", {})
            if el2_id in neighbors.get(travel_dir, []):
                return True
            for compat in COMPATIBLE_DIRS.get(travel_dir, (travel_dir,)):
                if el2_id in neighbors.get(compat, []):
                    return True
            opp = OPPOSITE_DIR.get(travel_dir)
            for ndir, nval in neighbors.items():
                if ndir != opp:
                    cands = [nval] if isinstance(nval, str) else list(nval)
                    if el2_id in cands:
                        return True

        if getattr(el1, "elem_type", "") == "turnout":
            act = el1.active_branch_neighbor() if hasattr(el1, "active_branch_neighbor") else None
            com = getattr(el1, "common_neighbor", None)
            norm = getattr(el1, "normal_neighbor", None)
            rev = getattr(el1, "reverse_neighbor", None)
            ori1 = str(getattr(el1, "orientation", "") or "").upper()
            opp_t = OPPOSITE_DIR.get(travel_dir, "")
            if ori1 and travel_dir in COMPATIBLE_DIRS.get(ori1, (ori1,)):
                fwd_exits = (act, norm, rev)
            elif ori1 and opp_t in COMPATIBLE_DIRS.get(ori1, (ori1,)):
                fwd_exits = (com,)
            else:
                fwd_exits = (act, norm, rev, com)
            for cand_id in fwd_exits:
                if not cand_id:
                    continue
                if cand_id == el2_id:
                    return True
                res, _ = jump_fn(cand_id, travel_dir, el1_id)
                if res == el2_id:
                    return True

        opp_dir = OPPOSITE_DIR.get(travel_dir, "")
        if opp_dir and getattr(el2, "elem_type", "") == "track":
            neighbors = getattr(el2, "neighbors", {})
            if el1_id in neighbors.get(opp_dir, []):
                return True
            for compat in COMPATIBLE_DIRS.get(opp_dir, (opp_dir,)):
                if el1_id in neighbors.get(compat, []):
                    return True

        if getattr(el2, "elem_type", "") == "turnout":
            com2 = getattr(el2, "common_neighbor", None)
            norm2 = getattr(el2, "normal_neighbor", None)
            rev2 = getattr(el2, "reverse_neighbor", None)
            ori2 = str(getattr(el2, "orientation", "") or "").upper()
            if ori2 and travel_dir in COMPATIBLE_DIRS.get(ori2, (ori2,)):
                if el1_id == com2:
                    return True
            elif ori2 and opp_dir in COMPATIBLE_DIRS.get(ori2, (ori2,)):
                if el1_id in (norm2, rev2):
                    return True
            elif el1_id in (com2, norm2, rev2):
                return True

        # Signal boundary check (O(1) via cached boundary set)
        cls._ensure_topology_caches(elements)
        if (el1_id, el2_id, travel_dir) in cls._cached_sig_boundaries:
            return True

        return False

    @classmethod
    def is_path_reachable(
        cls,
        start_id: str,
        target_id: str,
        travel_dir: str,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
        max_depth: int = 6
    ) -> bool:
        """Determines if target_id can be reached from start_id within max_depth steps."""
        if not start_id or not target_id:
            return False
        if start_id == target_id:
            return True
        cls._ensure_topology_caches(elements)
        cache_key = (start_id, travel_dir, max_depth)
        reached = cls._cached_reachable.get(cache_key)
        if reached is not None:
            return target_id in reached

        curr_id = start_id
        curr_dir = travel_dir
        prev_id = None
        visited: Set[str] = set()
        jump_fn = resolve_jump_fn or (lambda nid, ndir, cid: cls.resolve_through_jump(elements, nid, ndir, cid))

        for _ in range(max_depth):
            visited.add(curr_id)
            el = elements.get(curr_id)
            if not el:
                break
            nxt_id = None
            etype = getattr(el, "elem_type", "")
            if etype == "track":
                nxt_id, curr_dir = el.next_in_direction(curr_dir, prev_id=prev_id) if hasattr(el, "next_in_direction") else (None, curr_dir)
            elif etype == "turnout":
                common_nbr = getattr(el, "common_neighbor", None)
                orient = getattr(el, "orientation", "")
                if prev_id == common_nbr or curr_dir in COMPATIBLE_DIRS.get(orient, ()):
                    nxt_id = el.active_branch_neighbor() if hasattr(el, "active_branch_neighbor") else None
                    curr_dir = el.active_branch_dir() if hasattr(el, "active_branch_dir") else curr_dir
                else:
                    nxt_id = common_nbr
                    curr_dir = OPPOSITE_DIR.get(orient, curr_dir)
            nxt_id, curr_dir = jump_fn(nxt_id, curr_dir, curr_id)
            if not nxt_id or nxt_id in visited:
                break
            prev_id, curr_id = curr_id, nxt_id
            visited.add(curr_id)
        cls._cached_reachable[cache_key] = visited
        return target_id in visited

    @classmethod
    def are_trains_on_same_continuous_path(
        cls,
        trn1: dict,
        trn2: dict,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None
    ) -> Tuple[bool, bool]:
        """
        Determines whether two trains are on the same continuous path going in the same direction.
        Returns: (is_same_continuous_path, trn1_is_upstream)
        """
        d1 = trn1.get("direction")
        d2 = trn2.get("direction")
        if not d1 or not d2:
            return False, True
        # Opposite travel directions are never the same unidirectional train path
        # EXCEPT when one train's forward SignalGraph corridor explicitly reaches the other around a U-turn curve
        d_opp = (OPPOSITE_DIR.get(d1) == d2)
        sig1 = trn1.get("initial_signal_id")
        sig2 = trn2.get("initial_signal_id")
        ps1 = set(trn1.get("passed_signals") or ())
        ps2 = set(trn2.get("passed_signals") or ())
        ds1 = trn1.get("downstream_signals") or []
        ds2 = trn2.get("downstream_signals") or []
        exp1 = trn1.get("expected_signal_id")
        exp2 = trn2.get("expected_signal_id")
        if d_opp:
            fwd_turn_linked = (
                (sig2 and sig2 not in ps1 and (sig2 in ds1 or sig2 == exp1))
                or (sig1 and sig1 not in ps2 and (sig1 in ds2 or sig1 == exp2))
            )
            if not fwd_turn_linked:
                return False, True

        def _active_forward_path(t: dict) -> List[str]:
            if t.get("status") in ("Inferred", "Confirmed"):
                fwd: List[str] = []
                cur = t.get("current_element_id")
                if cur:
                    fwd.append(cur)
                for eid in (t.get("ahead_elements") or ()):
                    if eid and eid not in fwd:
                        fwd.append(eid)
                return fwd or list(t.get("path_element_ids") or ())
            return list(t.get("path_element_ids") or ())

        p1 = _active_forward_path(trn1)
        p2 = _active_forward_path(trn2)

        # 1. Downstream signal explicitly in forward path (not already passed)
        if sig2 and sig2 not in ps1 and (sig2 in ds1 or sig2 == exp1):
            return True, True
        if sig1 and sig1 not in ps2 and (sig1 in ds2 or sig1 == exp2):
            return True, False

        # 2. Overlapping forward track elements
        overlap = set(p1) & set(p2)
        if overlap:
            overlap_p1 = [eid for eid in p1 if eid in overlap]
            overlap_p2 = [eid for eid in p2 if eid in overlap]
            if overlap_p1 == overlap_p2:
                idx1 = p1.index(overlap_p1[0])
                idx2 = p2.index(overlap_p1[0])
                return True, (idx1 >= idx2)
            else:
                return False, True

        # 3. End-to-start element continuity
        if p1 and p2:
            if (cls.are_elements_continuous(p1[-1], p2[0], d1, elements, resolve_jump_fn) or
                cls.are_elements_continuous(p1[-1], p2[0], d2, elements, resolve_jump_fn) or
                cls.is_path_reachable(p1[-1], p2[0], d1, elements, resolve_jump_fn) or
                cls.is_path_reachable(p1[-1], p2[0], d2, elements, resolve_jump_fn)):
                return True, True
            if (cls.are_elements_continuous(p2[-1], p1[0], d1, elements, resolve_jump_fn) or
                cls.are_elements_continuous(p2[-1], p1[0], d2, elements, resolve_jump_fn) or
                cls.is_path_reachable(p2[-1], p1[0], d1, elements, resolve_jump_fn) or
                cls.is_path_reachable(p2[-1], p1[0], d2, elements, resolve_jump_fn)):
                return True, False

        # 4. Entry signal connection
        if sig2 and p1:
            s2 = elements.get(sig2)
            if s2 and (getattr(s2, "rear_element", None) in p1 or getattr(s2, "protects_element", None) == p1[-1]):
                return True, True
        if sig1 and p2:
            s1 = elements.get(sig1)
            if s1 and (getattr(s1, "rear_element", None) in p2 or getattr(s1, "protects_element", None) == p2[-1]):
                return True, False

        return False, True

    @classmethod
    def merge_two_potential_trains(cls, train_tracker: TrainTracker, upstream_key: str, downstream_key: str, elements: Optional[Dict[str, Any]] = None):
        """Merges duplicate downstream potential train into upstream potential train."""
        up_trn = train_tracker.trains.get(upstream_key)
        down_trn = train_tracker.trains.get(downstream_key)
        if not up_trn or not down_trn:
            return

        up_passed = list(up_trn.get("passed_elements", []))
        up_curr = up_trn.get("current_element_id")
        up_ahead = list(up_trn.get("ahead_elements", []))

        down_elems = list(down_trn.get("path_element_ids", []))
        for eid in down_elems:
            if eid not in up_ahead and eid not in up_passed and eid != up_curr:
                up_ahead.append(eid)
        up_trn["ahead_elements"] = up_ahead

        up_sigs = list(up_trn.get("downstream_signals", []))
        up_init = up_trn.get("initial_signal_id")
        up_curr_sig = up_trn.get("current_signal_id")
        up_passed_sigs = list(up_trn.get("passed_signals", []))
        excluded_sids = {s for s in ([up_init, up_curr_sig] + up_passed_sigs) if s}
        excluded_objs = [elements.get(s) for s in excluded_sids] if elements else []
        excluded_objs = [o for o in excluded_objs if o is not None]
        ds_objs = [elements.get(s) for s in up_sigs] if elements else []
        ds_objs = [o for o in ds_objs if o is not None]

        def _can_merge_sig(cand_sid: Optional[str]) -> bool:
            if not cand_sid or cand_sid in up_sigs or cand_sid in excluded_sids:
                return False
            if elements:
                c_obj = elements.get(cand_sid)
                if c_obj is not None:
                    if any(cls._is_same_signal_mast(c_obj, xo) for xo in excluded_objs):
                        return False
                    if any(cls._is_same_signal_mast(c_obj, do) for do in ds_objs):
                        return False
            return True

        down_init = down_trn.get("initial_signal_id")
        if _can_merge_sig(down_init):
            up_sigs.append(down_init)
            if elements and elements.get(down_init) is not None:
                ds_objs.append(elements[down_init])
        for sid in down_trn.get("downstream_signals", []):
            if _can_merge_sig(sid):
                up_sigs.append(sid)
                if elements and elements.get(sid) is not None:
                    ds_objs.append(elements[sid])
        up_trn["downstream_signals"] = up_sigs

        if not up_trn.get("expected_signal_id") and up_sigs:
            up_trn["expected_signal_id"] = up_sigs[0]

        up_trn["full_path"] = list(up_passed) + ([up_curr] if up_curr else []) + list(up_ahead)
        up_trn["path_element_ids"] = list(up_trn["full_path"])

        if not up_trn.get("assigned_name") and down_trn.get("assigned_name"):
            up_trn["assigned_name"] = down_trn["assigned_name"]
        if not up_trn.get("assigned_id") and down_trn.get("assigned_id"):
            up_trn["assigned_id"] = down_trn["assigned_id"]

        train_tracker.trains.pop(downstream_key, None)

    @classmethod
    def merge_potential_trains_on_continuous_paths(
        cls,
        train_tracker: TrainTracker,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None
    ):
        """
        Rule 2: Review all potential trains and if there are any already one on any part
        of the same continuous path going the same direction, merge/discard duplicates.
        """
        with _lock_tracker(train_tracker):
            return cls._merge_potential_trains_on_continuous_paths_locked(train_tracker, elements, resolve_jump_fn)

    @classmethod
    def _merge_potential_trains_on_continuous_paths_locked(
        cls,
        train_tracker: TrainTracker,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None
    ):
        non_cont_pairs: Set[Tuple[str, str]] = set()
        while True:
            merged = False
            train_items = list(train_tracker.trains.items())
            for i in range(len(train_items)):
                key1, trn1 = train_items[i]
                if trn1.get("status") != "Potential":
                    continue
                for j in range(i + 1, len(train_items)):
                    key2, trn2 = train_items[j]
                    if trn2.get("status") != "Potential":
                        continue
                    pair_k = (key1, key2) if key1 < key2 else (key2, key1)
                    if pair_k in non_cont_pairs:
                        continue
                    is_cont, trn1_is_up = cls.are_trains_on_same_continuous_path(trn1, trn2, elements, resolve_jump_fn)
                    if is_cont:
                        up_k = key1 if trn1_is_up else key2
                        down_k = key2 if trn1_is_up else key1
                        cls.merge_two_potential_trains(train_tracker, up_k, down_k, elements=elements)
                        non_cont_pairs = {pk for pk in non_cont_pairs if up_k not in pk and down_k not in pk}
                        merged = True
                        break
                    else:
                        non_cont_pairs.add(pair_k)
                if merged:
                    break

            if not merged:
                # Also check potential train against active Inferred or Confirmed trains on the same path
                for key_pot, trn_pot in list(train_tracker.trains.items()):
                    if trn_pot.get("status") != "Potential":
                        continue
                    for key_act, trn_act in list(train_tracker.trains.items()):
                        if trn_act.get("status") not in ("Inferred", "Confirmed") or key_pot == key_act:
                            continue
                        pair_k = (key_act, key_pot)
                        if pair_k in non_cont_pairs:
                            continue
                        is_cont, act_is_up = cls.are_trains_on_same_continuous_path(trn_act, trn_pot, elements, resolve_jump_fn)
                        if is_cont and act_is_up:
                            cls.merge_two_potential_trains(train_tracker, key_act, key_pot, elements=elements)
                            non_cont_pairs = {pk for pk in non_cont_pairs if key_act not in pk and key_pot not in pk}
                            merged = True
                            break
                        else:
                            non_cont_pairs.add(pair_k)
                    if merged:
                        break

            if not merged:
                break

    @classmethod
    def _truncate_corridors_before_lead_trains(cls, train_tracker: TrainTracker, elements: Dict[str, Any]):
        """
        Ensures a following train NEVER retains downstream_signals or ahead_elements
        at or past another active Inferred/Confirmed train ahead of it on the same corridor.
        Prevents rear trains (e.g. back at a terminal) from claiming or blaming Rule 5 drops
        near a lead train further down the line.
        """
        active_trns = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and not t.get("is_observed") and t.get("status") in ("Inferred", "Confirmed")
        ]
        if len(active_trns) < 2:
            return
        for tkey, trn in active_trns:
            tdir = trn.get("direction")
            ds = list(trn.get("downstream_signals") or ())
            ahead = list(trn.get("ahead_elements") or ())
            if not ds and not ahead:
                continue
            trn_curr_sig = trn.get("current_signal_id")
            trn_passed = set(trn.get("passed_signals") or ())
            trn_rank = (int(trn.get("board_order", 0) or 0), str(tkey))
            ds_set = set(ds)
            ahead_set = set(ahead)
            lead_curr_sigs: Set[str] = set()
            beyond_lead_sigs: Set[str] = set()
            stop_elems: Set[str] = set()
            for okey, otrn in active_trns:
                if okey == tkey:
                    continue
                odir = otrn.get("direction")
                if OPPOSITE_DIR.get(tdir) == odir:
                    continue
                oc_sig = otrn.get("current_signal_id")
                oc_el = otrn.get("current_element_id")
                if oc_sig and oc_sig in trn_passed and oc_sig != trn_curr_sig:
                    continue
                if oc_sig and oc_sig == trn_curr_sig:
                    o_rank = (int(otrn.get("board_order", 0) or 0), str(okey))
                    if o_rank >= trn_rank:
                        continue
                    o_exp = otrn.get("expected_signal_id")
                    if o_exp:
                        lead_curr_sigs.add(o_exp)
                    for ods in (otrn.get("downstream_signals") or ()):
                        if ods != o_exp:
                            beyond_lead_sigs.add(ods)
                    continue
                if (not oc_sig or oc_sig not in ds_set) and (not oc_el or oc_el not in ahead_set):
                    continue
                if oc_sig:
                    lead_curr_sigs.add(oc_sig)
                if oc_el:
                    stop_elems.add(oc_el)
                if otrn.get("expected_signal_id"):
                    beyond_lead_sigs.add(otrn["expected_signal_id"])
                for ods in (otrn.get("downstream_signals") or ()):
                    beyond_lead_sigs.add(ods)
            if not lead_curr_sigs and not beyond_lead_sigs and not stop_elems:
                continue
            new_ds: List[str] = []
            truncated = False
            for sid in ds:
                if sid in beyond_lead_sigs and sid not in lead_curr_sigs:
                    truncated = True
                    break
                if sid in lead_curr_sigs:
                    # Retain the lead train's mast ONLY when it is the very next expected signal
                    # (new_ds empty) so a 1-block-behind follower does not collapse to at_edge (None).
                    if not new_ds:
                        new_ds.append(sid)
                    if len(ds) > len(new_ds):
                        truncated = True
                    break
                sobj = elements.get(sid)
                s_prot = getattr(sobj, "protects_element", None) if sobj else None
                if s_prot and s_prot in stop_elems:
                    if not new_ds:
                        new_ds.append(sid)
                    if len(ds) > len(new_ds):
                        truncated = True
                    break
                new_ds.append(sid)
            new_ahead: List[str] = []
            for eid in ahead:
                if eid in stop_elems:
                    truncated = True
                    break
                new_ahead.append(eid)
            if truncated:
                trn["downstream_signals"] = new_ds
                trn["ahead_elements"] = new_ahead
                trn["expected_signal_id"] = new_ds[0] if new_ds else None
                trn["full_path"] = list(trn.get("passed_elements") or ()) + ([trn.get("current_element_id")] if trn.get("current_element_id") else []) + new_ahead
                trn["path_element_ids"] = list(trn["full_path"])

    @classmethod
    def notify_signal_dropped(
        cls,
        sig: Any,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        get_signal_gps_fn: Optional[Any] = None,
        resolve_jump_fn: Optional[Any] = None
    ) -> Optional[dict]:
        """
        Handles signal transition to restricted (dropping to red).
        Applies Rules 3, 4, 5, 6, 7, 9, 11:
        - Rule 3: First signal drops -> Transition Potential to Inferred.
        - Rule 4: Expected next signal drops -> Transition Inferred to Confirmed & estimate speed.
        - Rule 5: Non-next signal on same path drops -> Keep existing train, ignore new train.
        - Rule 6: Opposite direction signals drops -> Ignored.
        - Rule 9: Next signal lacks GPS -> Maintain last estimated speed.
        - Rule 11: If train was dimmed / counting down timeout, reactivate it.
        """
        with _lock_tracker(train_tracker):
            return cls._notify_signal_dropped_locked(
                sig, elements, train_tracker, now,
                get_signal_gps_fn=get_signal_gps_fn, resolve_jump_fn=resolve_jump_fn,
            )

    @classmethod
    def _record_audit(
        cls,
        train_tracker: Any,
        kind: str,
        ts: float,
        signal_id: str = "",
        mast_key: Any = None,
        train_key: str = "",
        element_id: str = "",
        direction: str = "",
        hop: int = 0,
        speed_mph: Optional[float] = None,
        reason_code: str = "",
        summary: str = "",
        sig_obj: Optional[Any] = None,
    ):
        if not getattr(train_tracker, "enable_why", False):
            return
        rec_fn = getattr(train_tracker, "record_inference_event", None)
        if callable(rec_fn):
            rec_fn(
                kind=kind,
                ts=ts,
                signal_id=signal_id,
                mast_key=mast_key,
                train_key=train_key,
                element_id=element_id,
                direction=direction,
                hop=hop,
                speed_mph=speed_mph,
                reason_code=reason_code,
                summary=summary,
            )
        if sig_obj is not None:
            sig_obj._inference_why = f"{kind} ({reason_code}): {summary}" if reason_code else f"{kind}: {summary}"

    @classmethod
    def _compute_forward_from_signal(
        cls,
        sig: Any,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
    ) -> Tuple[List[str], List[str]]:
        """
        Computes ordered (ahead_elements_after_prot, downstream_signal_ids) from `sig`
        strictly along aligned topology, completely ignoring hardware/inferred occupancy.
        """
        prot_el = getattr(sig, "protects_element", None)
        sig_id = getattr(sig, "id", "")
        fwd_path = cls.trace_signal_green_path(sig, elements, resolve_jump_fn, ignore_occupancy=True)
        ahead_eids: List[str] = []
        ds_sigs: List[str] = []
        if fwd_path:
            ahead_eids = [p[0] for p in fwd_path if p[0] != prot_el]
            ds_sigs = cls.extract_downstream_signals(sig, fwd_path, elements)

        # Also query precompiled SignalGraph so restricted signals immediately downstream
        # (such as a next STOP mast guarding a crossover) are ALWAYS captured cleanly.
        sgraph = cls.get_signal_graph(elements)
        sg_span, sg_ds, _ = sgraph.trace_span_until_next_go(sig, elements)
        for eid in sg_span:
            if eid and eid != prot_el and eid not in ahead_eids:
                ahead_eids.append(eid)
        if not ds_sigs:
            ds_sigs = [s for s in sg_ds if s != sig_id and not cls._is_same_signal_mast(elements.get(s), sig)]
        else:
            seen_ds_masts = {sgraph.sig_to_mast.get(sig_id) or sgraph.mast_key(sig)}
            for es in ds_sigs:
                emk = sgraph.sig_to_mast.get(es)
                if emk is not None:
                    seen_ds_masts.add(emk)
            # Ensure first immediate facing mast on the aligned graph is present if missing (no duplicate mast heads)
            for s in sg_ds:
                if not s or s == sig_id or s in ds_sigs:
                    continue
                smk = sgraph.sig_to_mast.get(s)
                if smk is not None and smk in seen_ds_masts:
                    continue
                ds_sigs.append(s)
                if smk is not None:
                    seen_ds_masts.add(smk)
        return ahead_eids, ds_sigs

    @staticmethod
    def _append_signal_history(
        trn: dict,
        sig: Any,
        ts: float,
        event_label: str,
        gps_resolver: Optional[Any] = None,
        elements: Optional[Dict[str, Any]] = None,
    ):
        """Appends a bounded signal traversal record (max MAX_SIGNAL_HISTORY_ENTRIES) onto `trn['_signal_history']`."""
        if not isinstance(trn, dict) or sig is None:
            return
        sig_id = str(getattr(sig, "id", "") or "").strip()
        if not sig_id:
            return
        sig_gps = None
        if gps_resolver is not None:
            try:
                sig_gps = gps_resolver(sig)
            except Exception:
                sig_gps = None
        if not sig_gps:
            raw_g = getattr(sig, "gps", None)
            if isinstance(raw_g, (list, tuple)) and len(raw_g) >= 2:
                sig_gps = (float(raw_g[0]), float(raw_g[1]))
        lat_v = None
        lon_v = None
        if isinstance(sig_gps, (list, tuple)) and len(sig_gps) >= 2:
            try:
                la = float(sig_gps[0])
                lo = float(sig_gps[1])
                if math.isfinite(la) and math.isfinite(lo) and not (la == 0.0 and lo == 0.0):
                    lat_v = la
                    lon_v = lo
            except (TypeError, ValueError):
                pass
        entry = {
            "signal_id": sig_id,
            "label": str(getattr(sig, "label", "") or "").strip(),
            "direction": str(getattr(sig, "direction", "") or ""),
            "aspect": str(getattr(sig, "_lamp_aspect", "") or "").lower(),
            "element_id": str(getattr(sig, "protects_element", "") or ""),
            "mile_marker": getattr(sig, "mile_marker", None),
            "ts": float(ts),
            "speed_mph": trn.get("speed_mph"),
            "event": str(event_label or "Drop"),
            "lat": lat_v,
            "lon": lon_v,
        }
        hist = trn.setdefault("_signal_history", [])
        if hist and hist[-1].get("signal_id") == sig_id:
            hist[-1] = entry
        else:
            hist.append(entry)
            if len(hist) > MAX_SIGNAL_HISTORY_ENTRIES:
                del hist[:-MAX_SIGNAL_HISTORY_ENTRIES]

    @classmethod
    def _remove_tentative_trains_on_confirmed_paths_locked(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
    ) -> List[str]:
        """
        Remove any tentative ('Inferred' or 'Potential') train when a 'Confirmed' train
        currently occupies ('takes up') or is lined/approaching ('about to take up')
        the same path/corridor, clearing orphaned tentative element flags.
        """
        confirmed_trns = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and not t.get("is_observed") and t.get("status") == "Confirmed"
        ]
        tentative_trns = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and not t.get("is_observed") and t.get("status") in ("Inferred", "Potential")
        ]
        if not confirmed_trns or not tentative_trns:
            return []

        sgraph = cls.get_signal_graph(elements)
        confirmed_masts: Set[Tuple[Any, ...]] = set()
        for _, ctr in confirmed_trns:
            cmk = sgraph.sig_to_mast.get(ctr.get("current_signal_id") or "")
            if cmk is not None:
                confirmed_masts.add(cmk)

        conf_profiles = []
        for ckey, ctrn in confirmed_trns:
            c_dir = ctrn.get("direction")
            c_sig = ctrn.get("current_signal_id")
            c_el = ctrn.get("current_element_id")
            c_mast = sgraph.sig_to_mast.get(c_sig or "")
            c_occ = set(ctrn.get("_inferred_span_elements") or ())
            if c_el:
                c_occ.add(c_el)
            c_fwd_elems: Set[str] = set()
            c_fwd_sigs: Set[str] = set()
            c_raw_ds = list(ctrn.get("downstream_signals") or ())
            c_exp_sig = ctrn.get("expected_signal_id")
            if c_exp_sig:
                c_fwd_sigs.add(c_exp_sig)
            c_fwd_masts: Set[Tuple[Any, ...]] = set()

            c_sig_obj = elements.get(c_sig) if c_sig else None
            if c_sig_obj is not None:
                # Only prune tentative trains inside the confirmed train's immediate aligned 1..2 hop
                # horizon (so a genuine lead train >= 3+ blocks ahead or behind an unlined switch is never wiped).
                k_targets = sgraph.find_k_hop_targets(c_sig_obj, elements, max_hops=2)
                for tmk, recs in k_targets.items():
                    for rec in recs:
                        inter = rec.get("intervening_masts") or ()
                        if any(im in confirmed_masts and im != c_mast for im in inter):
                            continue
                        inter_sigs = rec.get("intervening_sigs") or ()
                        # For 2-hop lookahead beyond an intermediate mast, require intermediate signal not already held red unless already in downstream_signals
                        if rec.get("hops", 1) > 1 and inter_sigs:
                            mid_sobj = elements.get(inter_sigs[0])
                            if mid_sobj is not None and getattr(mid_sobj, "is_restricted", False) and inter_sigs[0] not in c_raw_ds:
                                continue
                        c_fwd_masts.add(tmk)
                        for se in (rec.get("span_elements") or ()):
                            c_fwd_elems.add(se)
                        tnode = rec.get("to_node")
                        for t_sid in (getattr(tnode, "signal_ids", ()) if tnode else ()):
                            c_fwd_sigs.add(t_sid)
                            t_sobj = elements.get(t_sid)
                            tp = getattr(t_sobj, "protects_element", None) if t_sobj else None
                            if tp:
                                c_fwd_elems.add(tp)
            else:
                for dsid in c_raw_ds[:2]:
                    c_fwd_sigs.add(dsid)
                for ae in list(ctrn.get("ahead_elements") or ())[:4]:
                    c_fwd_elems.add(ae)

            for fs in c_fwd_sigs:
                fmk = sgraph.sig_to_mast.get(fs)
                if fmk is not None:
                    c_fwd_masts.add(fmk)

            conf_profiles.append((ckey, ctrn, c_dir, c_sig, c_mast, c_occ, c_fwd_elems, c_fwd_sigs, c_fwd_masts))

        removed_keys: List[str] = []
        pruned_records: List[Tuple[str, dict, str]] = []
        for tkey, ttrn in tentative_trns:
            t_status = ttrn.get("status")
            t_dir = ttrn.get("direction")
            t_sig = ttrn.get("current_signal_id")
            t_init_sig = ttrn.get("initial_signal_id")
            t_el = ttrn.get("current_element_id")
            t_mast = sgraph.sig_to_mast.get(t_sig or "") or sgraph.sig_to_mast.get(t_init_sig or "")
            t_occ = set(ttrn.get("_inferred_span_elements") or ())
            if t_el:
                t_occ.add(t_el)
            t_path = set(ttrn.get("path_element_ids") or ())

            matched_conf_key = None
            for ckey, ctrn, c_dir, c_sig, c_mast, c_occ, c_fwd_elems, c_fwd_sigs, c_fwd_masts in conf_profiles:
                is_opposite = bool(c_dir and t_dir and OPPOSITE_DIR.get(c_dir) == t_dir)
                same_flow_ahead = (
                    (bool(t_sig) and t_sig in c_fwd_sigs)
                    or (bool(t_init_sig) and t_init_sig in c_fwd_sigs)
                    or (t_mast is not None and t_mast in c_fwd_masts)
                )
                # 1. Confirmed train currently occupies ('takes up') the tentative train's span/signal
                if t_occ and (t_occ & c_occ):
                    matched_conf_key = ckey
                    break
                if (not is_opposite or same_flow_ahead) and (
                    (bool(t_sig) and t_sig == c_sig)
                    or (t_mast is not None and c_mast is not None and t_mast == c_mast)
                ):
                    matched_conf_key = ckey
                    break
                # 2. Confirmed train is lined/approaching ('about to take up') the tentative train's path
                if not is_opposite or same_flow_ahead:
                    if t_status == "Inferred":
                        if (t_occ and (t_occ & c_fwd_elems)) or same_flow_ahead:
                            matched_conf_key = ckey
                            break
                    else:  # Potential (ARMED corridor)
                        if (
                            (bool(t_init_sig) and (t_init_sig == c_sig or t_init_sig in c_fwd_sigs))
                            or same_flow_ahead
                            or bool(t_path & (c_occ | c_fwd_elems))
                        ):
                            matched_conf_key = ckey
                            break

            if matched_conf_key:
                train_tracker.trains.pop(tkey, None)
                removed_keys.append(tkey)
                pruned_records.append((tkey, ttrn, matched_conf_key))

        if pruned_records:
            still_claimed_elems: Set[str] = set()
            for rem_trn in list(train_tracker.trains.values()):
                if not rem_trn.get("is_rf_train") and rem_trn.get("status") in ("Inferred", "Confirmed"):
                    for sid in (rem_trn.get("_inferred_span_elements") or ()):
                        still_claimed_elems.add(sid)
                    if rem_trn.get("current_element_id"):
                        still_claimed_elems.add(rem_trn["current_element_id"])

            for tkey, ttrn, conf_key in pruned_records:
                if ttrn.get("status") == "Inferred":
                    t_sig_obj = elements.get(ttrn.get("current_signal_id") or "")
                    clear_ids = set(ttrn.get("_inferred_span_elements") or ())
                    if ttrn.get("current_element_id"):
                        clear_ids.add(ttrn["current_element_id"])
                    for cid in clear_ids:
                        if cid in still_claimed_elems:
                            continue
                        el_c = elements.get(cid)
                        if el_c and not getattr(el_c, "_gap_inferred", False):
                            el_c._inferred_occupied = False
                            if hasattr(el_c, "_inferred_confirmed"):
                                el_c._inferred_confirmed = False
                            el_c._train_name = None
                            el_c._estimated_speed_mph = None
                            el_c._train_direction = None
                            el_c._is_dimmed = False
                            if getattr(train_tracker, "enable_why", False):
                                el_c._inference_why = f"Removed tentative {tkey}: path taken by confirmed {conf_key}"
                    cls._record_audit(
                        train_tracker, "PRUNED_TENTATIVE", now,
                        signal_id=str(ttrn.get("current_signal_id") or ttrn.get("initial_signal_id") or ""),
                        train_key=tkey,
                        element_id=str(ttrn.get("current_element_id") or ""),
                        direction=ttrn.get("direction", ""),
                        reason_code="CONFIRMED_TOOK_PATH",
                        summary=f"Removed tentative {tkey}: path taken/entered by confirmed {conf_key}",
                        sig_obj=t_sig_obj,
                    )
        return removed_keys

    @classmethod
    def _truncate_corridors_before_lead_trains(cls, train_tracker: TrainTracker, elements: Dict[str, Any]):
        """
        Ensures a following train NEVER retains downstream_signals or ahead_elements
        at or past another active Inferred/Confirmed train ahead of it on the same corridor.
        Prevents rear trains (e.g. back at a terminal) from claiming or blaming Rule 5 drops
        near a lead train further down the line.
        """
        active_trns = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and not t.get("is_observed") and t.get("status") in ("Inferred", "Confirmed")
        ]
        if len(active_trns) < 2:
            return
        for tkey, trn in active_trns:
            tdir = trn.get("direction")
            ds = list(trn.get("downstream_signals") or ())
            ahead = list(trn.get("ahead_elements") or ())
            if not ds and not ahead:
                continue
            trn_curr_sig = trn.get("current_signal_id")
            trn_passed = set(trn.get("passed_signals") or ())
            trn_rank = (int(trn.get("board_order", 0) or 0), str(tkey))
            ds_set = set(ds)
            ahead_set = set(ahead)
            lead_curr_sigs: Set[str] = set()
            beyond_lead_sigs: Set[str] = set()
            stop_elems: Set[str] = set()
            for okey, otrn in active_trns:
                if okey == tkey:
                    continue
                odir = otrn.get("direction")
                if OPPOSITE_DIR.get(tdir) == odir:
                    continue
                oc_sig = otrn.get("current_signal_id")
                oc_el = otrn.get("current_element_id")
                if oc_sig and oc_sig in trn_passed and oc_sig != trn_curr_sig:
                    continue
                if oc_sig and oc_sig == trn_curr_sig:
                    o_rank = (int(otrn.get("board_order", 0) or 0), str(okey))
                    if o_rank >= trn_rank:
                        continue
                    o_exp = otrn.get("expected_signal_id")
                    if o_exp:
                        lead_curr_sigs.add(o_exp)
                    for ods in (otrn.get("downstream_signals") or ()):
                        if ods != o_exp:
                            beyond_lead_sigs.add(ods)
                    continue
                if (not oc_sig or oc_sig not in ds_set) and (not oc_el or oc_el not in ahead_set):
                    continue
                if oc_sig:
                    lead_curr_sigs.add(oc_sig)
                if oc_el:
                    stop_elems.add(oc_el)
                if otrn.get("expected_signal_id"):
                    beyond_lead_sigs.add(otrn["expected_signal_id"])
                for ods in (otrn.get("downstream_signals") or ()):
                    beyond_lead_sigs.add(ods)
            if not lead_curr_sigs and not beyond_lead_sigs and not stop_elems:
                continue
            new_ds: List[str] = []
            truncated = False
            for sid in ds:
                if sid in beyond_lead_sigs and sid not in lead_curr_sigs:
                    truncated = True
                    break
                if sid in lead_curr_sigs:
                    # Retain the lead train's mast ONLY when it is the very next expected signal
                    # (new_ds empty) so a 1-block-behind follower does not collapse to at_edge (None).
                    if not new_ds:
                        new_ds.append(sid)
                    if len(ds) > len(new_ds):
                        truncated = True
                    break
                sobj = elements.get(sid)
                s_prot = getattr(sobj, "protects_element", None) if sobj else None
                if s_prot and s_prot in stop_elems:
                    if not new_ds:
                        new_ds.append(sid)
                    if len(ds) > len(new_ds):
                        truncated = True
                    break
                new_ds.append(sid)
            new_ahead: List[str] = []
            for eid in ahead:
                if eid in stop_elems:
                    truncated = True
                    break
                new_ahead.append(eid)
            if truncated:
                trn["downstream_signals"] = new_ds
                trn["ahead_elements"] = new_ahead
                trn["expected_signal_id"] = new_ds[0] if new_ds else None
                trn["full_path"] = list(trn.get("passed_elements") or ()) + ([trn.get("current_element_id")] if trn.get("current_element_id") else []) + new_ahead
                trn["path_element_ids"] = list(trn["full_path"])

    @staticmethod
    def _are_distinct_assigned_locos(trn_a: dict, trn_b: dict) -> bool:
        """Return True only when both trains carry explicit, distinct loco/train IDs or names."""
        id_a = str(trn_a.get("assigned_id") or "").strip().upper()
        id_b = str(trn_b.get("assigned_id") or "").strip().upper()
        if id_a and id_b and id_a != id_b:
            return True
        name_a = str(trn_a.get("assigned_name") or "").strip().upper()
        name_b = str(trn_b.get("assigned_name") or "").strip().upper()
        if name_a and name_b and name_a != name_b:
            return True
        return False

    @staticmethod
    def _has_unbroken_hw_occupancy_from_rec(
        trail_curr_el_id: Optional[str],
        lead_curr_el_id: Optional[str],
        rec: dict,
        elements: Dict[str, Any],
    ) -> bool:
        """
        Return True when at least one hardware-occupancy-equipped element lies on the
        corridor connecting trailing and leading trains AND every such element on that
        path is currently hardware-occupied (zero clear track circuit gap between them).
        Never creates occupancy blocks on layouts lacking has_occ_bit.
        """
        cand_ids: List[str] = []
        seen: Set[str] = set()
        for eid in (
            ([trail_curr_el_id] if trail_curr_el_id else [])
            + list(rec.get("span_elements") or ())
            + ([lead_curr_el_id] if lead_curr_el_id else [])
        ):
            if eid and eid not in seen:
                seen.add(eid)
                cand_ids.append(eid)
        if not cand_ids:
            return False
        occ_bit_count = 0
        for eid in cand_ids:
            el = elements.get(eid)
            if el is None:
                continue
            if getattr(el, "has_occ_bit", False):
                occ_bit_count += 1
                if not bool(getattr(el, "_hw_occupied", False)):
                    return False
        return occ_bit_count >= 1

    @staticmethod
    def _consume_mast_permissive_window(
        drop_mk: Tuple[Any, ...],
        train_tracker: TrainTracker,
        now: float,
    ) -> Tuple[float, float]:
        """Record and consume the most recent permissive window (enter_ts, last_perm_ts) for drop_mk."""
        perm_hist = getattr(train_tracker, "_mast_perm_history", None)
        perm_start = getattr(train_tracker, "_mast_perm_start", None)
        perm_win = getattr(train_tracker, "_mast_last_perm_window", None)
        if not isinstance(perm_win, dict):
            perm_win = {}
            train_tracker._mast_last_perm_window = perm_win
        last_ts = float(perm_hist.pop(drop_mk, 0.0) or 0.0) if isinstance(perm_hist, dict) else 0.0
        start_ts = float(perm_start.pop(drop_mk, 0.0) or 0.0) if isinstance(perm_start, dict) else 0.0
        if last_ts > 0.0 or start_ts > 0.0:
            win = (start_ts or last_ts or now, last_ts or start_ts or now)
            perm_win[drop_mk] = win
            return win
        existing = perm_win.get(drop_mk)
        if isinstance(existing, tuple) and len(existing) == 2:
            return (float(existing[0] or 0.0), float(existing[1] or 0.0))
        return (0.0, 0.0)

    @classmethod
    def _merge_trailing_train_into_leader_locked(
        cls,
        lead_trn: dict,
        trail_key: str,
        trail_trn: dict,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        sgraph: SignalGraph,
        reason_code: str,
        summary: str,
    ) -> None:
        """Fold a duplicate trailing detection into the lead train and clean exclusive visual spans."""
        if trail_trn.get("status") == "Confirmed" and lead_trn.get("status") != "Confirmed":
            lead_trn["status"] = "Confirmed"

        for fld in ("assigned_id", "assigned_name", "train_name", "loco_id"):
            if not lead_trn.get(fld) and trail_trn.get(fld):
                lead_trn[fld] = trail_trn[fld]

        lead_curr = lead_trn.get("current_element_id")
        lead_passed_el = list(lead_trn.get("passed_elements") or ())
        lead_el_set = set(lead_passed_el)
        if lead_curr:
            lead_el_set.add(lead_curr)

        trail_hist_els = list(trail_trn.get("passed_elements") or ())
        trail_curr = trail_trn.get("current_element_id")
        if trail_curr and trail_curr not in trail_hist_els:
            trail_hist_els.append(trail_curr)
        prepend_els = [eid for eid in trail_hist_els if eid and eid not in lead_el_set]
        if prepend_els:
            merged_els = prepend_els + lead_passed_el
            if len(merged_els) > 48:
                del merged_els[:-48]
            lead_trn["passed_elements"] = merged_els

        lead_passed_sigs = list(lead_trn.get("passed_signals") or ())
        lead_sig_set = set(lead_passed_sigs)
        prepend_sigs = [sid for sid in (trail_trn.get("passed_signals") or ()) if sid and sid not in lead_sig_set]
        if prepend_sigs:
            merged_sigs = prepend_sigs + lead_passed_sigs
            if len(merged_sigs) > 48:
                del merged_sigs[:-48]
            lead_trn["passed_signals"] = merged_sigs

        lead_pass_ts = lead_trn.setdefault("_mast_pass_ts", {})
        for mk_t, ts_t in (trail_trn.get("_mast_pass_ts") or {}).items():
            prev_v = float(lead_pass_ts.get(mk_t, 0.0) or 0.0)
            if float(ts_t or 0.0) > prev_v:
                lead_pass_ts[mk_t] = float(ts_t)

        trail_sh = trail_trn.get("signal_history")
        if isinstance(trail_sh, list) and trail_sh:
            lead_sh = lead_trn.setdefault("signal_history", [])
            existing_pairs = {(str(e.get("signal_id") or ""), float(e.get("timestamp") or 0.0)) for e in lead_sh if isinstance(e, dict)}
            added_sh = [
                e for e in trail_sh
                if isinstance(e, dict) and (str(e.get("signal_id") or ""), float(e.get("timestamp") or 0.0)) not in existing_pairs
            ]
            if added_sh:
                combined_sh = added_sh + lead_sh
                combined_sh.sort(key=lambda e: float(e.get("timestamp") or 0.0))
                if len(combined_sh) > 64:
                    del combined_sh[:-64]
                lead_trn["signal_history"] = combined_sh

        lead_trn["full_path"] = list(lead_trn.get("passed_elements") or ()) + ([lead_curr] if lead_curr else []) + list(lead_trn.get("ahead_elements") or ())
        lead_trn["path_element_ids"] = list(lead_trn["full_path"])

        # Clear trail-only inferred highlights not owned by another active train
        other_owned: Set[str] = set()
        for ok, o_trn in list(train_tracker.trains.items()):
            if ok == trail_key or o_trn.get("is_rf_train") or o_trn.get("status") not in ("Inferred", "Confirmed"):
                continue
            for oe in (o_trn.get("_inferred_span_elements") or ()):
                other_owned.add(oe)
            if o_trn.get("current_element_id"):
                other_owned.add(o_trn["current_element_id"])

        trail_clear_ids = set(trail_trn.get("_inferred_span_elements") or ())
        if trail_curr:
            trail_clear_ids.add(trail_curr)
        for cid in trail_clear_ids:
            if cid in other_owned:
                continue
            el_c = elements.get(cid)
            if el_c and not getattr(el_c, "_gap_inferred", False):
                el_c._inferred_occupied = False
                if hasattr(el_c, "_inferred_confirmed"):
                    el_c._inferred_confirmed = False
                el_c._train_name = None
                el_c._estimated_speed_mph = None
                el_c._train_direction = None
                el_c._is_dimmed = False
                if getattr(train_tracker, "enable_why", False):
                    el_c._inference_why = summary

        lead_sig = elements.get(lead_trn.get("current_signal_id") or "")
        lead_mk = sgraph.sig_to_mast.get(lead_trn.get("current_signal_id") or "") if sgraph else None
        cls._record_audit(
            train_tracker, "CONSOLIDATED", now,
            signal_id=str(lead_trn.get("current_signal_id") or ""),
            mast_key=lead_mk,
            train_key=lead_trn.get("train_key", ""),
            element_id=str(lead_curr or ""),
            direction=lead_trn.get("direction", ""),
            reason_code=reason_code,
            summary=summary,
            sig_obj=lead_sig,
        )
        train_tracker.trains.pop(trail_key, None)

    @classmethod
    def _consolidate_duplicate_trains_locked(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        sgraph: Optional[SignalGraph] = None,
    ) -> None:
        """
        Consolidate two same-corridor following detections (1..2 hops apart) into one physical
        train ONLY when proven to be a single physical train split by either:
        1. Unbroken hardware occupancy across all has_occ_bit blocks separating them (long train), or
        2. The trailing detection's mast never underwent a permissive clear cycle after the lead train
           passed or initialized ahead (zero-clear / out-of-order tail split).
        Genuine following fleeting trains whose separating mast re-cleared permissive and have no
        unbroken hardware occupancy proof remain distinct.
        """
        active_items: List[Tuple[str, dict]] = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and t.get("status") in ("Inferred", "Confirmed")
        ]
        if len(active_items) < 2:
            return
        if sgraph is None:
            sgraph = cls.get_signal_graph(elements)
        perm_win = getattr(train_tracker, "_mast_last_perm_window", {}) or {}
        perm_hist = getattr(train_tracker, "_mast_perm_history", {}) or {}

        mast_to_tkeys: Dict[Tuple[Any, ...], Set[str]] = {}
        lead_targets_by_mk: Dict[Tuple[Any, ...], List[Tuple[str, dict]]] = {}
        for k, t in active_items:
            csid = t.get("current_signal_id") or ""
            cmk = sgraph.sig_to_mast.get(csid)
            if cmk is not None:
                mast_to_tkeys.setdefault(cmk, set()).add(k)
                lead_targets_by_mk.setdefault(cmk, []).append((k, t))

        # Process Confirmed leaders first so leading Confirmed trains absorb duplicate Inferred tails cleanly
        active_items.sort(key=lambda kv: (0 if kv[1].get("status") == "Confirmed" else 1, float(kv[1].get("board_order", 0) or 0)))
        removed_keys: Set[str] = set()

        for trail_key, trail_trn in active_items:
            if trail_key in removed_keys or trail_key not in train_tracker.trains:
                continue
            t_sig_id = trail_trn.get("current_signal_id") or ""
            t_sig_obj = elements.get(t_sig_id)
            if t_sig_obj is None:
                continue
            trail_mk = sgraph.sig_to_mast.get(t_sig_id)
            t_dir = trail_trn.get("direction")

            k_targets = sgraph.find_k_hop_targets(t_sig_obj, elements, max_hops=2)
            if not k_targets:
                continue

            best_merge: Optional[Tuple[int, str, dict, str, str]] = None
            for lead_mk, recs in k_targets.items():
                cand_leads = lead_targets_by_mk.get(lead_mk)
                if not cand_leads:
                    continue
                rec = recs[0]
                hops = int(rec.get("hops", 1) or 1)
                inter_masts = rec.get("intervening_masts") or ()
                # Never merge across an intervening mast occupied by a third distinct train
                if any(
                    any(ok != trail_key and ok not in removed_keys for ok in mast_to_tkeys.get(im, ()))
                    for im in inter_masts
                ):
                    continue

                for lead_key, lead_trn in cand_leads:
                    if lead_key == trail_key or lead_key in removed_keys or lead_key not in train_tracker.trains:
                        continue
                    if OPPOSITE_DIR.get(t_dir) == lead_trn.get("direction"):
                        continue
                    if cls._are_distinct_assigned_locos(lead_trn, trail_trn):
                        continue

                    # Proof 1: Unbroken hardware occupancy across all has_occ_bit blocks on corridor
                    if cls._has_unbroken_hw_occupancy_from_rec(
                        trail_trn.get("current_element_id"),
                        lead_trn.get("current_element_id"),
                        rec,
                        elements,
                    ):
                        best_merge = (
                            hops, lead_key, lead_trn,
                            "CONSOLIDATED_HW_OCCUPANCY",
                            f"Merged duplicate {trail_key} into {lead_key} (unbroken HW occupancy across {hops} hop)",
                        )
                        break

                    # Proof 2: Zero-clear / out-of-order tail split (mast never cleared permissive after lead passed/started)
                    pw = perm_win.get(trail_mk) if trail_mk is not None else None
                    pw_start = float(pw[0] or 0.0) if pw else 0.0
                    pw_end = float(pw[1] or 0.0) if pw else 0.0
                    active_perm_ts = float(perm_hist.get(trail_mk, 0.0) or 0.0) if trail_mk is not None else 0.0
                    max_perm_ts = max(pw_end, active_perm_ts)

                    lead_pass_ts_map = lead_trn.get("_mast_pass_ts") or {}
                    if trail_mk is not None and trail_mk in lead_pass_ts_map:
                        t_pass = float(lead_pass_ts_map[trail_mk] or 0.0)
                        if max_perm_ts <= t_pass:
                            best_merge = (
                                hops, lead_key, lead_trn,
                                "CONSOLIDATED_ZERO_CLEAR",
                                f"Merged {trail_key} into {lead_key} ({t_sig_id} did not re-clear permissive after {lead_key} passed)",
                            )
                            break
                    elif trail_trn.get("status") == "Inferred":
                        lead_first_ts = float(lead_trn.get("first_drop_ts") or lead_trn.get("initial_drop_ts") or 0.0)
                        trail_first_ts = float(trail_trn.get("first_drop_ts") or trail_trn.get("initial_drop_ts") or 0.0)
                        if (
                            lead_first_ts > 0.0
                            and 0.0 <= abs(trail_first_ts - lead_first_ts) <= 20.0
                            and pw_start < lead_first_ts
                            and active_perm_ts <= lead_first_ts
                        ):
                            best_merge = (
                                hops, lead_key, lead_trn,
                                "CONSOLIDATED_TAIL_SPLIT",
                                f"Merged late tail {trail_key} ({t_sig_id}) into lead {lead_key}",
                            )
                            break
                if best_merge is not None:
                    break

            if best_merge is not None:
                _, lead_key, lead_trn, r_code, summary = best_merge
                cls._merge_trailing_train_into_leader_locked(
                    lead_trn, trail_key, trail_trn, elements, train_tracker, now, sgraph, r_code, summary,
                )
                removed_keys.add(trail_key)

    @classmethod
    def notify_signal_dropped(
        cls,
        sig: Any,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        get_signal_gps_fn: Optional[Any] = None,
        resolve_jump_fn: Optional[Any] = None,
        _from_batch_eval: bool = False,
    ) -> Optional[dict]:
        """
        Top-Down handler for a signal mast transitioning from Permissive to Restricted:
        1. GNN K-Hop Association against active TENTATIVE (Inferred) / CONFIRMED trains
           along aligned SignalGraph edges (1..3 hops forward; never backward, never opposite dir,
           never suppressed by track occupancy).
        2. Promotes matching ARMED (Potential) corridor or creates new TENTATIVE (Inferred)
           candidate (kept off Train Board until confirmed by a 2nd signal drop).
        3. Stamps decoupled red span & provenance onto tracks/signals/audit log.
        """
        with _lock_tracker(train_tracker):
            return cls._notify_signal_dropped_locked(
                sig, elements, train_tracker, now,
                get_signal_gps_fn=get_signal_gps_fn,
                resolve_jump_fn=resolve_jump_fn,
                _from_batch_eval=_from_batch_eval,
            )

    @classmethod
    def _notify_signal_dropped_locked(
        cls,
        sig: Any,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        get_signal_gps_fn: Optional[Any] = None,
        resolve_jump_fn: Optional[Any] = None,
        _from_batch_eval: bool = False,
    ) -> Optional[dict]:
        sig_id = getattr(sig, "id", "")
        sig_dir = getattr(sig, "direction", "E")
        prot_id = getattr(sig, "protects_element", None)
        gps_resolver = get_signal_gps_fn or (lambda s: get_signal_gps(s, elements))
        sgraph = cls.get_signal_graph(elements)
        drop_mk = sgraph.sig_to_mast.get(sig_id) or sgraph.mast_key(sig)

        # Keep batch eval flag synchronized so Signal.process_packet + eval don't double-fire
        drop_perm_win = cls._consume_mast_permissive_window(drop_mk, train_tracker, now)
        if not _from_batch_eval:
            sig._prev_eval_permissive = getattr(sig, "is_permissive", False)
            sig._prev_eval_restricted = getattr(sig, "is_restricted", False)
            if str(getattr(sig, "_lamp_aspect", "gray") or "gray").lower() != "gray":
                sig._prev_eval_non_gray = True

        # 1. Top-Down GNN K-Hop Candidate Scoring across active Tentative/Confirmed trains
        best_match_trn = None
        best_score = float("inf")
        best_hop = 0
        best_skipped: List[str] = []
        best_is_expected = False
        best_dist_mi = 0.0
        reject_notes: List[str] = []
        train_reject_codes: Dict[str, str] = {}
        train_k_targets: Dict[str, Set[Tuple[Any, ...]]] = {}

        confirmed_occupied_masts: Set[Tuple[Any, ...]] = set()
        confirmed_lead_trains: List[Tuple[str, dict, Optional[Tuple[Any, ...]]]] = []
        for tk_l, t in list(train_tracker.trains.items()):
            if not t.get("is_rf_train") and t.get("status") == "Confirmed":
                csid = t.get("current_signal_id")
                cmk = sgraph.sig_to_mast.get(csid or "")
                if cmk is not None:
                    confirmed_occupied_masts.add(cmk)
                confirmed_lead_trains.append((tk_l, t, cmk))

        for tkey, trn in list(train_tracker.trains.items()):
            if trn.get("is_rf_train"):
                continue
            status = trn.get("status")
            if status not in ("Inferred", "Confirmed"):
                continue
            trn_dir = trn.get("direction")
            exp_sig = trn.get("expected_signal_id")
            exp_obj = elements.get(exp_sig) if exp_sig else None
            is_expected = (exp_sig == sig_id) or (
                exp_obj is not None and cls._is_same_signal_mast(sig, exp_obj)
            )
            is_downstream = (sig_id in (trn.get("downstream_signals") or ()))

            # Never reject a forward curving track (90/180-deg turn) if expected, downstream, or SignalGraph-reachable
            curr_sig_id = trn.get("current_signal_id")
            curr_sig_obj = elements.get(curr_sig_id) if curr_sig_id else None
            k_targets = (
                sgraph.find_k_hop_targets(curr_sig_obj, elements, max_hops=3)
                if curr_sig_obj is not None
                else {}
            )
            in_k_targets = (drop_mk in k_targets)
            train_k_targets[tkey] = set(k_targets.keys())

            # Rule 6: Opposite direction is rejected unless explicitly expected or reachable forward around a turn
            if not is_expected and not is_downstream and not in_k_targets and OPPOSITE_DIR.get(trn_dir) == sig_dir:
                reject_notes.append(f"{tkey}:OPPOSITE_DIR({trn_dir}!={sig_dir})")
                train_reject_codes[tkey] = "OPPOSITE_DIR"
                continue

            # Never match backward onto already-passed signals or passed elements
            passed_sigs = trn.get("passed_signals") or ()
            passed_elems = trn.get("passed_elements") or ()
            if sig_id in passed_sigs or (prot_id and prot_id in passed_elems and not is_expected):
                reject_notes.append(f"{tkey}:ALREADY_PASSED")
                train_reject_codes[tkey] = "ALREADY_PASSED"
                continue

            hop = 0
            skipped: List[str] = []
            hop_dist = 0.0

            if is_expected:
                hop = 1
                # Prevent a trailing train from leapfrogging a Confirmed lead train that sits ahead of it
                # or shares the same signal mast and is already expecting this drop.
                curr_mk_trn = sgraph.sig_to_mast.get(curr_sig_id or "") if curr_sig_id else None
                trn_rank = (int(trn.get("board_order", 0) or 0), str(tkey))
                blocked_by_lead_key = None
                for l_key, l_trn, l_mk in confirmed_lead_trains:
                    if l_key == tkey or OPPOSITE_DIR.get(trn_dir) == l_trn.get("direction"):
                        continue
                    l_csig = l_trn.get("current_signal_id")
                    l_esig = l_trn.get("expected_signal_id")
                    l_exp_mk = sgraph.sig_to_mast.get(l_esig or "") if l_esig else None
                    lead_expects_drop = (l_esig == sig_id) or (l_exp_mk is not None and l_exp_mk == drop_mk)
                    if not lead_expects_drop:
                        continue
                    if curr_mk_trn is not None and l_mk == curr_mk_trn:
                        l_rank = (int(l_trn.get("board_order", 0) or 0), str(l_key))
                        if l_rank < trn_rank:
                            blocked_by_lead_key = l_key
                            break
                    elif l_csig and l_csig != curr_sig_id and l_csig in (trn.get("downstream_signals") or ()):
                        blocked_by_lead_key = l_key
                        break
                if blocked_by_lead_key is not None:
                    reject_notes.append(f"{tkey}:BLOCKED_BY_LEAD({blocked_by_lead_key})")
                    train_reject_codes[tkey] = "BLOCKED_BY_TRAIN_AHEAD"
                    continue
            else:
                # Query precompiled SignalGraph for 1..3 aligned hops ahead from train's current signal
                hop_cands = k_targets.get(drop_mk) or []
                if hop_cands:
                    cand_h = min(hop_cands, key=lambda c: (c["hops"], c["distance_miles"]))
                    c_hops = int(cand_h["hops"])
                    c_inter_masts = cand_h.get("intervening_masts") or ()
                    c_inter_sigs = list(cand_h.get("intervening_sigs") or ())
                    c_dist = float(cand_h.get("distance_miles") or 0.0)

                    # Block multi-hop jump if another Confirmed train currently guards an intermediate mast
                    if c_hops > 1 and any(
                        im in confirmed_occupied_masts and im != drop_mk
                        for im in c_inter_masts
                    ):
                        reject_notes.append(f"{tkey}:BLOCKED_BY_TRAIN_AHEAD")
                        train_reject_codes[tkey] = "BLOCKED_BY_TRAIN_AHEAD"
                        continue

                    # Kinematic plausibility gate for skipped-signal recovery (hop >= 2)
                    if c_hops > 1:
                        ref_ts_k = trn.get("last_gps_ts") or trn.get("updated_ts") or trn.get("initial_drop_ts") or now
                        dt_k = float(now) - float(ref_ts_k)
                        inter_all_non_perm = bool(c_inter_sigs) and all(
                            (elements.get(isid) is not None)
                            and (getattr(elements.get(isid), "is_restricted", False) or getattr(elements.get(isid), "is_dark", False))
                            for isid in c_inter_sigs
                        )
                        sig_gps_k = gps_resolver(sig)
                        ref_gps_k = trn.get("last_gps") or trn.get("initial_gps")
                        if dt_k < 1.0:
                            reject_notes.append(f"{tkey}:SKIP_DT_TOO_SHORT({dt_k:.2f}s)")
                            train_reject_codes[tkey] = "SKIP_DT_TOO_SHORT"
                            continue
                        if sig_gps_k and ref_gps_k and not inter_all_non_perm:
                            gps_d = haversine_miles(ref_gps_k, sig_gps_k)
                            if gps_d > 0.01 and (gps_d / max(dt_k, 0.1)) * 3600.0 > 150.0:
                                reject_notes.append(f"{tkey}:KINEMATIC_SKIP_REJECT(>150mph)")
                                train_reject_codes[tkey] = "KINEMATIC_SKIP_REJECT"
                                continue

                    hop = c_hops
                    skipped = c_inter_sigs
                    hop_dist = c_dist
                elif exp_sig is None and OPPOSITE_DIR.get(trn_dir) != sig_dir:
                    # Reactivate/connect edge-held train if forward topology now connects to prot_id
                    curr_el_id = trn.get("current_element_id")
                    if curr_el_id and prot_id and trn_dir and (
                        is_downstream
                        or cls.are_elements_continuous(curr_el_id, prot_id, trn_dir, elements, resolve_jump_fn)
                        or cls.is_path_reachable(curr_el_id, prot_id, trn_dir, elements, resolve_jump_fn, max_depth=8)
                    ):
                        hop = 1
                elif is_downstream:
                    # If strictly signal-after-next (index 1 immediately past exp_sig) dropped Permissive -> Red
                    # AND exp_sig itself is already Red/Dark (missed intermediate drop + post-pass switch move),
                    # recover across exp_sig instead of stalling indefinitely on exp_sig.
                    ds_for_rescue = trn.get("downstream_signals") or ()
                    exp_is_non_perm = (
                        exp_obj is not None
                        and (getattr(exp_obj, "is_restricted", False) or getattr(exp_obj, "is_dark", False))
                    )
                    exp_mk_chk = sgraph.sig_to_mast.get(exp_sig or "") if exp_sig else None
                    exp_held_by_conf = (exp_mk_chk is not None and exp_mk_chk in confirmed_occupied_masts)
                    dt_rescue = float(now) - float(trn.get("updated_ts") or trn.get("initial_drop_ts") or now)
                    if (
                        exp_is_non_perm
                        and not exp_held_by_conf
                        and dt_rescue >= 1.0
                        and len(ds_for_rescue) >= 2
                        and ds_for_rescue[0] == exp_sig
                        and ds_for_rescue[1] == sig_id
                    ):
                        hop = 2
                        skipped = [exp_sig]
                    else:
                        # Non-next signal on downstream_signals with no valid forward SignalGraph edge -> Rule 5
                        reject_notes.append(f"{tkey}:SKIPPED_NON_NEXT_UNLINKED")
                        train_reject_codes[tkey] = "SKIPPED_NON_NEXT_UNLINKED"
                        continue

            if hop <= 0:
                continue

            # Score match (prefer 1-hop expected, confirmed, earlier lead train, and tight ETA)
            score = (
                (hop - 1) * 1000.0
                + (0.0 if is_expected else 50.0)
                + (0.0 if status == "Confirmed" else 10.0)
                + min(5.0, float(trn.get("board_order", 0) or 0) * 0.001)
            )
            spd_est = trn.get("speed_mph")
            ref_ts_s = trn.get("last_gps_ts") or trn.get("updated_ts") or now
            dt_s = max(0.1, float(now) - float(ref_ts_s))
            if spd_est and spd_est > 1.0 and hop_dist > 0.0:
                exp_dt = (hop_dist / float(spd_est)) * 3600.0
                score += min(200.0, abs(dt_s - exp_dt) * 0.5)

            if score < best_score:
                best_score = score
                best_match_trn = trn
                best_hop = hop
                best_skipped = skipped
                best_is_expected = is_expected
                best_dist_mi = hop_dist

        matched_expected = best_match_trn
        if matched_expected is not None:
            sig._unclaimed_drop_ts = 0.0

        # 2. Rule 3: Match existing Potential (ARMED) corridor if no active train claimed this drop
        matched_potential = None
        if not matched_expected:
            for tkey, trn in list(train_tracker.trains.items()):
                if trn.get("status") == "Potential" and trn.get("initial_signal_id") == sig_id:
                    matched_potential = trn
                    break

        if matched_expected:
            pot_keys = [
                k for k, t in list(train_tracker.trains.items())
                if t.get("status") == "Potential" and (t.get("initial_signal_id") == sig_id or sig_id in t.get("path_element_ids", []))
            ]
            for k in pot_keys:
                train_tracker.trains.pop(k, None)

        # 3. Rule 5 explicit guard: if sig is explicitly listed in downstream_signals of an active
        # train as non-next AND no closer active train sits between that train and sig, keep existing train.
        # Record _unclaimed_drop_ts so if an approaching lead train drops the prior signal right after,
        # it can seamlessly catch up across the out-of-order drop.
        if not matched_potential and not matched_expected:
            cls._truncate_corridors_before_lead_trains(train_tracker, elements)
            for tkey, trn in list(train_tracker.trains.items()):
                if trn.get("status") in ("Inferred", "Confirmed"):
                    ds_list = trn.get("downstream_signals", [])
                    if sig_id in ds_list and sig_id != trn.get("expected_signal_id"):
                        idx_sig = ds_list.index(sig_id)
                        # Only attribute to trn if sig is within close lookahead AND still reachable via aligned turnouts
                        if idx_sig <= 4 and train_reject_codes.get(tkey) != "OPPOSITE_DIR":
                            is_aligned_ahead = drop_mk in train_k_targets.get(tkey, ())
                            if not is_aligned_ahead:
                                c_sig_obj = elements.get(trn.get("current_signal_id"))
                                if c_sig_obj is not None:
                                    is_aligned_ahead = drop_mk in sgraph.find_k_hop_targets(c_sig_obj, elements, max_hops=5)
                            if not is_aligned_ahead:
                                continue
                            sig._unclaimed_drop_ts = now
                            cls._record_audit(
                                train_tracker, "SKIPPED_NON_NEXT", now,
                                signal_id=sig_id, mast_key=drop_mk, train_key=tkey,
                                element_id=str(prot_id or ""), direction=sig_dir,
                                reason_code="NON_NEXT_SIGNAL",
                                summary=f"{sig_id} dropped out-of-order while {tkey} expects {trn.get('expected_signal_id')}",
                                sig_obj=sig,
                            )
                            return trn
            # Check if sig was rejected by a close approaching train (e.g. >150mph / dt<1.0s out-of-order drop)
            if reject_notes:
                sig._unclaimed_drop_ts = now

        # 4. Fallback: Spawn ARMED->TENTATIVE candidate along occupancy-independent forward corridor
        if not matched_potential and not matched_expected:
            fwd_path = cls.trace_signal_green_path(sig, elements, resolve_jump_fn, ignore_occupancy=True)
            if not fwd_path:
                fwd_path = [(prot_id or "", sig_dir)]
            ahead_eids_fb, ds_sigs_fb = cls._compute_forward_from_signal(sig, elements, resolve_jump_fn)
            path_eids_drop = [p[0] for p in fwd_path]
            for eid in ahead_eids_fb:
                if eid and eid not in path_eids_drop:
                    path_eids_drop.append(eid)
            path_set = set(path_eids_drop)

            has_existing = False
            blocking_tkey = ""
            for trn in list(train_tracker.trains.values()):
                if trn.get("is_rf_train") or trn.get("status") not in ("Inferred", "Confirmed"):
                    continue
                t_dir = trn.get("direction")
                trn_ds = trn.get("downstream_signals", [])
                trn_ahead = trn.get("ahead_elements", [])
                is_fwd_curved = (
                    sig_id in trn_ds
                    or sig_id == trn.get("expected_signal_id")
                    or (prot_id and prot_id in trn_ahead)
                )
                if not is_fwd_curved and OPPOSITE_DIR.get(t_dir) == sig_dir:
                    continue
                if trn.get("status") in ("Inferred", "Confirmed") and prot_id and (
                    prot_id == trn.get("current_element_id")
                    or prot_id in (trn.get("_inferred_span_elements") or ())
                ) and (not OPPOSITE_DIR.get(t_dir) == sig_dir or is_fwd_curved):
                    has_existing = True
                    blocking_tkey = trn.get("train_key", "")
                    break
                if trn.get("status") in ("Inferred", "Confirmed"):
                    # Do not let distant (>=4 hops), unlined-switch, or blocked upstream trains suppress
                    # spawning a real train at `sig` when Step 1 & Step 3 already declined to claim it.
                    t_key_c = trn.get("train_key", "")
                    if train_reject_codes.get(t_key_c) in (
                        "SKIPPED_NON_NEXT_UNLINKED",
                        "BLOCKED_BY_TRAIN_AHEAD",
                        "OPPOSITE_DIR",
                        "ALREADY_PASSED",
                    ):
                        continue
                    if drop_mk not in train_k_targets.get(t_key_c, ()):
                        continue
                    if train_reject_codes.get(t_key_c) in ("KINEMATIC_SKIP_REJECT", "SKIP_DT_TOO_SHORT"):
                        sig._unclaimed_drop_ts = now
                        has_existing = True
                        blocking_tkey = t_key_c
                        break
                if is_fwd_curved or (set(trn_ahead) & path_set):
                    has_existing = True
                    blocking_tkey = trn.get("train_key", "")
                    break
                fwd_trn_path = ([trn.get("current_element_id")] if trn.get("current_element_id") else []) + list(trn_ahead)
                if not fwd_trn_path and trn.get("status") == "Potential":
                    fwd_trn_path = list(trn.get("path_element_ids") or ())
                overlap = set(fwd_trn_path) & path_set
                if overlap:
                    overlap_path = [e for e in path_eids_drop if e in overlap]
                    overlap_trn = [e for e in fwd_trn_path if e in overlap]
                    if overlap_path == overlap_trn:
                        has_existing = True
                        blocking_tkey = trn.get("train_key", "")
                        break
            if has_existing:
                reason_str = ", ".join(reject_notes[:2]) if reject_notes else f"OVERLAP({blocking_tkey})"
                cls._record_audit(
                    train_tracker, "REJECTED", now,
                    signal_id=sig_id, mast_key=drop_mk, train_key=blocking_tkey,
                    element_id=str(prot_id or ""), direction=sig_dir,
                    reason_code="ALREADY_COVERED",
                    summary=f"{sig_id} overlaps active {blocking_tkey} forward corridor ({reason_str})",
                    sig_obj=sig,
                )
                return None

            # Upstream late-drop / continuous-HW-occupancy fold:
            # If sig is 1..2 hops directly upstream of an active lead train (same corridor) and either
            # unbroken HW occupancy spans them OR sig never went permissive strictly after lead started/passed,
            # fold sig into lead's passed tail instead of spawning a duplicate train.
            up_targets = sgraph.find_k_hop_targets(sig, elements, max_hops=2)
            if up_targets:
                active_by_mk: Dict[Tuple[Any, ...], dict] = {}
                for t_up in list(train_tracker.trains.values()):
                    if t_up.get("is_rf_train") or t_up.get("status") not in ("Inferred", "Confirmed"):
                        continue
                    up_mk = sgraph.sig_to_mast.get(t_up.get("current_signal_id") or "")
                    if up_mk is not None and up_mk not in active_by_mk:
                        active_by_mk[up_mk] = t_up
                for target_mk, recs in up_targets.items():
                    lead_t = active_by_mk.get(target_mk)
                    if lead_t is None or OPPOSITE_DIR.get(sig_dir) == lead_t.get("direction"):
                        continue
                    rec = recs[0]
                    inter_masts = rec.get("intervening_masts") or ()
                    if any(im in active_by_mk for im in inter_masts):
                        continue
                    pw_s, pw_e = drop_perm_win
                    lead_pass_ts = float((lead_t.get("_mast_pass_ts") or {}).get(drop_mk, 0.0) or 0.0)
                    lead_first_ts = float(lead_t.get("first_drop_ts") or lead_t.get("initial_drop_ts") or 0.0)
                    is_hw_continuous = cls._has_unbroken_hw_occupancy_from_rec(
                        prot_id, lead_t.get("current_element_id"), rec, elements,
                    )
                    is_zero_clear_repeat = (lead_pass_ts > 0.0 and pw_e <= lead_pass_ts)
                    is_tail_late_drop = (
                        lead_pass_ts <= 0.0
                        and lead_first_ts > 0.0
                        and 0.0 <= (now - lead_first_ts) <= 20.0
                        and pw_s < lead_first_ts
                    )
                    if is_hw_continuous or is_zero_clear_repeat or is_tail_late_drop:
                        l_psigs = lead_t.setdefault("passed_signals", [])
                        if sig_id not in l_psigs:
                            l_psigs.insert(0, sig_id)
                            if len(l_psigs) > 48:
                                del l_psigs[:-48]
                        l_pels = lead_t.setdefault("passed_elements", [])
                        if prot_id and prot_id != lead_t.get("current_element_id") and prot_id not in l_pels:
                            l_pels.insert(0, prot_id)
                            if len(l_pels) > 48:
                                del l_pels[:-48]
                        lead_t.setdefault("_mast_pass_ts", {})[drop_mk] = now
                        lead_t["full_path"] = list(l_pels) + ([lead_t.get("current_element_id")] if lead_t.get("current_element_id") else []) + list(lead_t.get("ahead_elements") or ())
                        lead_t["path_element_ids"] = list(lead_t["full_path"])
                        cls._record_audit(
                            train_tracker, "ABSORBED_TAIL_DROP", now,
                            signal_id=sig_id, mast_key=drop_mk,
                            train_key=lead_t.get("train_key", ""),
                            element_id=str(prot_id or ""), direction=sig_dir,
                            reason_code=(
                                "TAIL_HW_OCCUPANCY" if is_hw_continuous else
                                ("ZERO_CLEAR_REPEAT" if is_zero_clear_repeat else "LATE_TAIL_DROP")
                            ),
                            summary=f"{sig_id} tail drop absorbed into lead {lead_t.get('train_key', '')}",
                            sig_obj=sig,
                        )
                        return lead_t

            tkey = train_tracker.get_or_create_potential_train(sig, fwd_path, ds_sigs_fb, now)
            matched_potential = train_tracker.trains.get(tkey)

        # -------------------------------------------------------------
        # Transition 1: ARMED (Potential) -> TENTATIVE (Inferred)
        # -------------------------------------------------------------
        if matched_potential:
            trn = matched_potential
            trn["status"] = "Inferred"
            trn["direction"] = sig_dir
            trn["current_signal_id"] = sig_id
            if sig_id not in trn.get("passed_signals", []):
                trn.setdefault("passed_signals", []).append(sig_id)
            trn.setdefault("_mast_pass_ts", {})[drop_mk] = now
            trn["_spawn_perm_window"] = drop_perm_win
            trn["first_drop_ts"] = now
            trn["initial_drop_ts"] = now
            trn["updated_ts"] = now
            trn["time_str"] = time.strftime("%H:%M:%S", time.localtime(now))
            trn["current_element_id"] = prot_id
            trn["last_location"] = f"{prot_id}"

            ahead_eids, fwd_sigs = cls._compute_forward_from_signal(sig, elements, resolve_jump_fn)
            if fwd_sigs or ahead_eids:
                combined_sigs = list(fwd_sigs)
                for sid in trn.get("downstream_signals", []):
                    if sid not in combined_sigs and sid != sig_id and sid not in trn.get("passed_signals", []):
                        combined_sigs.append(sid)
                trn["downstream_signals"] = combined_sigs
                trn["expected_signal_id"] = combined_sigs[0] if combined_sigs else None
                combined_ahead = [e for e in ahead_eids if e != prot_id]
                for eid in trn.get("ahead_elements", []):
                    if eid not in combined_ahead and eid != prot_id:
                        combined_ahead.append(eid)
                trn["ahead_elements"] = combined_ahead
            else:
                ds_list = [s for s in trn.get("downstream_signals", []) if s != sig_id]
                trn["downstream_signals"] = ds_list
                trn["expected_signal_id"] = ds_list[0] if ds_list else None
                trn["ahead_elements"] = [e for e in trn.get("ahead_elements", []) if e != prot_id]

            trn["passed_elements"] = list(trn.get("passed_elements", []))
            trn["full_path"] = list(trn["passed_elements"]) + ([prot_id] if prot_id else []) + list(trn["ahead_elements"])
            trn["path_element_ids"] = list(trn["full_path"])
            trn["is_dimmed"] = False
            trn["timeout_start_ts"] = None
            trn["_skipped_signals"] = []

            sig_gps = gps_resolver(sig)
            if sig_gps:
                trn["initial_gps"] = sig_gps
                trn["last_gps"] = sig_gps
                trn["last_gps_ts"] = now
                trn["last_gps_sig_id"] = sig_id

            tname = trn.get("assigned_name") or trn.get("train_name")
            exp_next = trn.get("expected_signal_id") or "END"
            why_msg = f"1st drop at {sig_id}; awaiting {exp_next} to confirm"
            trn["_last_drop_reason"] = why_msg
            cls._append_signal_history(trn, sig, now, "1st Drop", gps_resolver=gps_resolver, elements=elements)
            cls._apply_signal_dropped_red_span(
                sig, trn, elements, now, tname=tname,
                enable_why=bool(getattr(train_tracker, "enable_why", False)),
            )
            cls._truncate_corridors_before_lead_trains(train_tracker, elements)
            cls._record_audit(
                train_tracker, "CREATED_TENTATIVE", now,
                signal_id=sig_id, mast_key=drop_mk, train_key=trn.get("train_key", ""),
                element_id=str(prot_id or ""), direction=sig_dir, hop=1,
                reason_code="TENTATIVE_1ST_DROP",
                summary=why_msg,
                sig_obj=sig,
            )
            return trn

        # -------------------------------------------------------------
        # Transition 2: TENTATIVE / CONFIRMED -> CONFIRMED & Advance (GNN K-Hop)
        # -------------------------------------------------------------
        if matched_expected:
            trn = matched_expected
            was_status = trn.get("status")
            was_dimmed = bool(trn.get("is_dimmed", False))
            trn["status"] = "Confirmed"
            trn["direction"] = sig_dir
            trn["is_dimmed"] = False
            trn["timeout_start_ts"] = None

            sig_gps = gps_resolver(sig)
            ref_gps = trn.get("last_gps") or trn.get("initial_gps")
            ref_ts = trn.get("last_gps_ts") or trn.get("initial_drop_ts")
            if not ref_gps:
                init_sig = elements.get(trn.get("initial_signal_id"))
                if init_sig:
                    ref_gps = gps_resolver(init_sig)
                    ref_ts = trn.get("initial_drop_ts") or trn.get("created_ts")

            if sig_gps:
                if ref_gps and ref_ts:
                    dist_miles = haversine_miles(ref_gps, sig_gps)
                    dt = now - ref_ts
                    if dt >= 1.0 and dist_miles > 0.001:
                        spd = (dist_miles / dt) * 3600.0
                        if spd <= 150.0:
                            trn["speed_mph"] = round(spd, 1)
                            trn["speed_str"] = f"{round(spd, 1)} MPH"
                            trn["last_gps"] = sig_gps
                            trn["last_gps_ts"] = now
                            trn["last_gps_sig_id"] = sig_id
                        else:
                            if trn.get("speed_mph") is not None:
                                trn["speed_str"] = f"{trn['speed_mph']:.1f} MPH"
                            else:
                                trn["speed_str"] = "-.-MPH"
                    elif trn.get("speed_mph") is not None:
                        trn["speed_str"] = f"{trn['speed_mph']:.1f} MPH"
                    else:
                        trn["speed_str"] = "-.-MPH"
                else:
                    trn["last_gps"] = sig_gps
                    trn["last_gps_ts"] = now
                    trn["last_gps_sig_id"] = sig_id
                    if trn.get("speed_mph") is not None:
                        trn["speed_str"] = f"{trn['speed_mph']:.1f} MPH"
                    else:
                        trn["speed_str"] = "-.-MPH"
            else:
                if trn.get("speed_mph") is not None:
                    trn["speed_str"] = f"{trn['speed_mph']:.1f} MPH"
                else:
                    trn["speed_str"] = "-.-MPH"

            prev_el_id = trn.get("current_element_id")
            new_el_id = prot_id

            if prev_el_id and prev_el_id != new_el_id:
                prev_el = elements.get(prev_el_id)
                if prev_el and not getattr(prev_el, "_gap_inferred", False):
                    prev_el._inferred_occupied = False
                    if hasattr(prev_el, "_inferred_confirmed"):
                        prev_el._inferred_confirmed = False
                    prev_el._train_name = None
                    prev_el._estimated_speed_mph = None
                    prev_el._train_direction = None
                    prev_el._is_dimmed = False

            passed_elems = trn.setdefault("passed_elements", [])
            ahead_elems = trn.get("ahead_elements", [])
            if prev_el_id and prev_el_id not in passed_elems and prev_el_id != new_el_id:
                passed_elems.append(prev_el_id)

            if new_el_id in ahead_elems:
                idx = ahead_elems.index(new_el_id)
                for tel in ahead_elems[:idx]:
                    if tel not in passed_elems:
                        passed_elems.append(tel)
                remaining_ahead = ahead_elems[idx + 1:]
            else:
                remaining_ahead = [e for e in ahead_elems if e != new_el_id]
            if len(passed_elems) > 48:
                del passed_elems[:-48]

            trn["current_signal_id"] = sig_id
            passed_sigs = trn.setdefault("passed_signals", [])
            for sk_sid in best_skipped:
                if sk_sid and sk_sid not in passed_sigs:
                    passed_sigs.append(sk_sid)
            if sig_id not in passed_sigs:
                passed_sigs.append(sig_id)
            if len(passed_sigs) > 48:
                del passed_sigs[:-48]
            trn.setdefault("_mast_pass_ts", {})[drop_mk] = now
            trn["_skipped_signals"] = list(best_skipped)

            trn["current_element_id"] = new_el_id
            trn["last_location"] = f"{new_el_id}"
            trn["updated_ts"] = now
            trn["time_str"] = time.strftime("%H:%M:%S", time.localtime(now))

            ahead_eids, fwd_sigs = cls._compute_forward_from_signal(sig, elements, resolve_jump_fn)
            if fwd_sigs or ahead_eids:
                combined_sigs = list(fwd_sigs)
                # Preserve remaining downstream signals only past sig_id and matching mast
                for sid in trn.get("downstream_signals", []):
                    if sid in combined_sigs or sid == sig_id or sid in passed_sigs:
                        continue
                    s_obj = elements.get(sid)
                    if s_obj is not None and cls._is_same_signal_mast(s_obj, sig):
                        continue
                    combined_sigs.append(sid)
                trn["downstream_signals"] = combined_sigs
                trn["expected_signal_id"] = combined_sigs[0] if combined_sigs else None
                combined_ahead = [e for e in ahead_eids if e != new_el_id and e not in passed_elems]
                new_el_obj = elements.get(new_el_id) if new_el_id else None
                unlined_branch_id = None
                if new_el_obj is not None and getattr(new_el_obj, "elem_type", "") == "turnout":
                    st_new = getattr(new_el_obj, "_state", 0)
                    unlined_branch_id = getattr(new_el_obj, "reverse_neighbor" if st_new == 0 else "normal_neighbor", None)
                for eid in remaining_ahead:
                    if eid == unlined_branch_id:
                        break
                    if eid not in combined_ahead and eid != new_el_id and eid not in passed_elems:
                        combined_ahead.append(eid)
                trn["ahead_elements"] = combined_ahead
            else:
                ds_list = trn.get("downstream_signals", [])
                if sig_id in ds_list:
                    s_idx = ds_list.index(sig_id)
                    ds_list = ds_list[s_idx + 1:]
                else:
                    ds_list = [s for s in ds_list if s != sig_id and s not in passed_sigs]
                ds_list = [
                    s for s in ds_list
                    if not (elements.get(s) is not None and cls._is_same_signal_mast(elements.get(s), sig))
                ]
                trn["downstream_signals"] = ds_list
                trn["expected_signal_id"] = ds_list[0] if ds_list else None
                trn["ahead_elements"] = remaining_ahead

            trn["full_path"] = list(trn["passed_elements"]) + ([new_el_id] if new_el_id else []) + list(trn["ahead_elements"])
            trn["path_element_ids"] = list(trn["full_path"])

            tname = trn.get("assigned_name") or trn.get("train_name")
            exp_next = trn.get("expected_signal_id") or "END"
            if best_hop > 1 and best_skipped:
                ev_kind = "KHOP_ADVANCED"
                r_code = f"SKIP_{best_hop}HOP"
                why_msg = f"K-hop ({best_hop}) skipped [{','.join(best_skipped)}] -> {sig_id} (next: {exp_next})"
            elif was_status == "Inferred":
                ev_kind = "CONFIRMED"
                r_code = "CONFIRMED_2ND_DROP"
                why_msg = f"Confirmed at {sig_id} ({trn.get('speed_str', '-.-MPH')}); next: {exp_next}"
            elif was_dimmed:
                ev_kind = "REACTIVATED"
                r_code = "COAST_RESUMED"
                why_msg = f"Resumed at {sig_id} ({trn.get('speed_str', '-.-MPH')}); next: {exp_next}"
            else:
                ev_kind = "ADVANCED"
                r_code = "EXPECTED_DROP"
                why_msg = f"Advanced to {sig_id} ({trn.get('speed_str', '-.-MPH')}); next: {exp_next}"
            trn["_last_drop_reason"] = why_msg
            for sk_sid in best_skipped:
                sk_obj = elements.get(sk_sid) if sk_sid else None
                if sk_obj is not None:
                    cls._append_signal_history(trn, sk_obj, now, "Skipped", gps_resolver=gps_resolver, elements=elements)
            cls._append_signal_history(
                trn, sig, now,
                "Confirmed" if was_status == "Inferred" else "Advanced",
                gps_resolver=gps_resolver, elements=elements,
            )
            cls._remove_tentative_trains_on_confirmed_paths_locked(elements, train_tracker, now)
            cls._apply_signal_dropped_red_span(
                sig, trn, elements, now, tname=tname, prev_el_id=prev_el_id,
                enable_why=bool(getattr(train_tracker, "enable_why", False)),
            )
            cls._truncate_corridors_before_lead_trains(train_tracker, elements)
            cls._record_audit(
                train_tracker, ev_kind, now,
                signal_id=sig_id, mast_key=drop_mk, train_key=trn.get("train_key", ""),
                element_id=str(new_el_id or ""), direction=sig_dir, hop=best_hop,
                speed_mph=trn.get("speed_mph"),
                reason_code=r_code, summary=why_msg, sig_obj=sig,
            )
            # Out-of-order catch-up: if the newly expected next signal ALREADY dropped unclaimed within <= 60s
            # right before this signal dropped, seamlessly advance onto it cleanly (up to 2 steps).
            exp_after_id = trn.get("expected_signal_id")
            exp_after_el = elements.get(exp_after_id) if exp_after_id else None
            if (
                exp_after_el is not None
                and getattr(exp_after_el, "is_restricted", False)
                and int(trn.get("_catchup_depth", 0) or 0) < 2
            ):
                uncl_ts = float(getattr(exp_after_el, "_unclaimed_drop_ts", 0.0) or 0.0)
                if uncl_ts > 0.0 and 0.0 <= (now - uncl_ts) <= 60.0:
                    exp_after_el._unclaimed_drop_ts = 0.0
                    trn["_catchup_depth"] = int(trn.get("_catchup_depth", 0) or 0) + 1
                    try:
                        cls._notify_signal_dropped_locked(
                            exp_after_el, elements, train_tracker, now,
                            get_signal_gps_fn=gps_resolver, resolve_jump_fn=resolve_jump_fn,
                            _from_batch_eval=True,
                        )
                    finally:
                        trn["_catchup_depth"] = 0
            return trn

        return None

    @classmethod
    def _apply_signal_dropped_red_span(
        cls,
        sig: Any,
        trn: dict,
        elements: Dict[str, Any],
        now: float,
        tname: Optional[str] = None,
        prev_el_id: Optional[str] = None,
        enable_why: bool = False,
    ):
        """
        Highlights all track/turnout sections in the active path from the last dropped red
        signal all the way to (just before) the next permissive ('GO') signal in the path.
        Completely decoupled from hardware occupancy bits (`has_occ_bit` / `_hw_occupied`)
        so signal inference never turns white on missing/lagging field occupancy packets.
        """
        cur_el_id = getattr(sig, "protects_element", None)
        sig_id = getattr(sig, "id", "")
        sig_dir = getattr(sig, "direction", "E")
        ordered_path: List[str] = []

        sgraph = cls.get_signal_graph(elements)
        sg_span, _, sg_stop = sgraph.trace_span_until_next_go(sig, elements, max_edges=1)
        if sg_span:
            ordered_path = list(sg_span)
        else:
            if cur_el_id:
                ordered_path.append(cur_el_id)
            for eid in (trn.get("ahead_elements") or []):
                if eid and eid not in ordered_path:
                    ordered_path.append(eid)

        # Find stop boundary: the very first downstream signal mast (never span across multiple signals)
        stop_el_id: Optional[str] = sg_stop
        if stop_el_id is None:
            for ds_id in (trn.get("downstream_signals") or []):
                ds_obj = elements.get(ds_id)
                if not ds_obj:
                    continue
                ds_prot = getattr(ds_obj, "protects_element", None)
                if not ds_prot or ds_prot == cur_el_id:
                    continue
                stop_el_id = ds_prot
                break

        span_ids: List[str] = []
        if sg_span and sg_stop is not None:
            # SignalGraph Edge 1 already ends strictly before the next signal's protects_element
            span_ids = list(sg_span)
        elif stop_el_id and stop_el_id in ordered_path:
            for eid in ordered_path:
                if eid == stop_el_id:
                    break
                span_ids.append(eid)
        elif cur_el_id:
            span_ids = [cur_el_id]

        # Safety stop: never bleed red past an active permissive ('GO') signal facing along this corridor
        cls._ensure_topology_caches(elements)
        sigs_by_el = cls._cached_sigs_by_elem
        sig_opp_dir = OPPOSITE_DIR.get(sig_dir, "")
        for s_idx in range(1, len(span_ids)):
            s_eid = span_ids[s_idx]
            prev_s_eid = span_ids[s_idx - 1]
            has_live_go = False
            for sc in sigs_by_el.get(s_eid, ()):
                if getattr(sc, "id", "") == sig_id:
                    continue
                if getattr(sc, "protects_element", None) != s_eid:
                    continue
                if getattr(sc, "is_dark", False) or not getattr(sc, "is_permissive", False):
                    continue
                sc_rear = getattr(sc, "rear_element", None)
                if sc_rear and sc_rear != prev_s_eid and sc_rear not in span_ids[:s_idx]:
                    continue
                sc_dir = getattr(sc, "direction", "")
                if sc_dir != sig_opp_dir or sc_rear == prev_s_eid:
                    has_live_go = True
                    break
            if has_live_go:
                span_ids = span_ids[:s_idx]
                break

        # Clear previously held inferred span elements & passed blocks that carried this train's metadata
        new_span_set = set(span_ids)
        old_span = list(trn.get("_inferred_span_elements") or [])
        if prev_el_id and prev_el_id not in old_span:
            old_span.append(prev_el_id)
        for p_id in (trn.get("passed_elements") or ()):
            if p_id not in old_span:
                old_span.append(p_id)
        t_aliases = {x for x in (trn.get("train_key"), trn.get("train_name"), trn.get("assigned_name"), tname) if x}
        for old_id in old_span:
            if old_id in new_span_set:
                continue
            old_el = elements.get(old_id)
            if old_el is not None and not getattr(old_el, "_gap_inferred", False):
                if getattr(old_el, "_train_name", None) in t_aliases or getattr(old_el, "_train_name", None) is None:
                    old_el._inferred_occupied = False
                    if hasattr(old_el, "_inferred_confirmed"):
                        old_el._inferred_confirmed = False
                    old_el._train_name = None
                    old_el._estimated_speed_mph = None
                    old_el._train_direction = None
                    old_el._is_dimmed = False
                    if enable_why:
                        old_el._inference_why = f"Cleared behind {tname or trn.get('train_key', '')} @ {sig_id}"

        # Mark all sections in the span between the red signal and the next GO signal as red / light-red
        why_on = bool(enable_why)
        is_conf = (trn.get("status") == "Confirmed")
        spd = trn.get("speed_mph")
        exp_next = trn.get("expected_signal_id") or "END"
        span_why = f"{'CONFIRMED' if is_conf else 'TENTATIVE'} {tname or trn.get('train_key', '')} ({sig_dir}): {sig_id}->{exp_next}" if why_on else ""
        stamped_ids: List[str] = []
        for eid in span_ids:
            el = elements.get(eid)
            if el is None:
                continue
            stamped_ids.append(eid)
            el._inferred_occupied = True
            if hasattr(el, "_inferred_confirmed"):
                el._inferred_confirmed = is_conf
            el._inferred_timestamp = now
            el._last_packet_ts = max(float(getattr(el, "_last_packet_ts", 0.0) or 0.0), now)
            el._train_direction = sig_dir
            el._train_name = tname
            el._estimated_speed_mph = spd
            el._is_dimmed = False
            if why_on:
                el._inference_why = span_why
        trn["_inferred_span_elements"] = stamped_ids

    @classmethod
    def evaluate_middle_track_gap_occupancy(
        cls,
        elements: Dict[str, Any],
        now: float,
        engine: Optional[Any] = None,
        active_sig_span_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """
        O(occupied_tracks) gap inference: if two TrackSegments are occupied (CTC or PTC)
        with exactly one unoccupied TrackSegment directly between them and NO signal or turnout
        separating any of the three sections, infers the middle section as occupied (red).
        Active PTC status on the middle block takes strict precedence over inference.
        """
        cls._ensure_topology_caches(elements)
        gap_by_end = cls._cached_gap_by_end
        if not gap_by_end:
            return set()

        elem_cache_key = id(elements)
        prev_gaps = cls._prev_gap_ids.get(elem_cache_key, set())
        hw_occ_tracks = {
            getattr(el, "id", "")
            for el in cls._cached_tracks
            if getattr(el, "_hw_occupied", False)
        }
        if not hw_occ_tracks and not prev_gaps:
            return set()

        new_gaps: Set[str] = set()
        for a in hw_occ_tracks:
            for end_a, mid_id, end_b in gap_by_end.get(a, ()):
                if end_a != a or end_b not in hw_occ_tracks:
                    continue
                mid_el = elements.get(mid_id)
                if (
                    mid_el is None
                    or getattr(mid_el, "_hw_occupied", False)
                    or getattr(mid_el, "_out_of_service", False)
                ):
                    continue
                # PTC has strict precedence over CTC / inference: if fresh PTC clears mid_el, skip inferring it
                if getattr(mid_el, "_status_source", "") == "ptc":
                    if engine is not None and hasattr(mid_el, "is_ptc_active"):
                        if mid_el.is_ptc_active(engine, now_ts=now):
                            continue
                    else:
                        last_ptc = float(getattr(mid_el, "_last_ptc_ts", 0.0) or 0.0)
                        if last_ptc > 0.0 and (now - last_ptc) < 120.0:
                            continue

                new_gaps.add(mid_id)
                mid_el._inferred_occupied = True
                mid_el._gap_inferred = True
                if hasattr(mid_el, "_inferred_confirmed"):
                    mid_el._inferred_confirmed = True
                mid_el._inferred_timestamp = now
                mid_el._is_dimmed = False
                if float(getattr(mid_el, "_last_packet_ts", 0.0) or 0.0) <= 0.0:
                    mid_el._last_packet_ts = now
                if not getattr(mid_el, "_train_name", None):
                    el_a = elements.get(end_a)
                    el_b = elements.get(end_b)
                    mid_el._train_name = getattr(el_a, "_train_name", None) or getattr(el_b, "_train_name", None)
                    mid_el._train_direction = getattr(el_a, "_train_direction", None) or getattr(el_b, "_train_direction", None)

        for stale_id in prev_gaps - new_gaps:
            sel = elements.get(stale_id)
            if sel is None:
                continue
            if getattr(sel, "_gap_inferred", False):
                sel._gap_inferred = False
            if (
                not getattr(sel, "_hw_occupied", False)
                and (not active_sig_span_ids or stale_id not in active_sig_span_ids)
            ):
                sel._inferred_occupied = False
                if hasattr(sel, "_inferred_confirmed"):
                    sel._inferred_confirmed = False
                sel._train_name = None
                sel._estimated_speed_mph = None
                sel._train_direction = None
                sel._is_dimmed = False

        cls._prev_gap_ids[elem_cache_key] = new_gaps
        return new_gaps

    @classmethod
    def _build_aligned_rail_graph(
        cls,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
    ) -> Dict[str, Set[str]]:
        """
        Builds an undirected physical rail adjacency graph over all TrackSegment and Turnout
        elements following each Turnout's CURRENT alignment (common <-> active_branch):
          - Track <-> Track via neighbors or paired TrackJumps.
          - Turnout <-> common_neighbor and Turnout <-> active_branch_neighbor() only
            (the inactive diverging/normal leg is disconnected by the switch points).
          - Turnout <-> Turnout crossovers require reciprocal active-port alignment on both switches.
        """
        cls._ensure_topology_caches(elements)
        jump_fn = resolve_jump_fn or (lambda nid, ndir, cid: cls.resolve_through_jump(elements, nid, ndir, cid))
        use_cache = len(elements) > 256
        if resolve_jump_fn is None:
            fn_key: Any = None
        else:
            fn_self = getattr(resolve_jump_fn, "__self__", None)
            fn_func = getattr(resolve_jump_fn, "__func__", resolve_jump_fn)
            fn_key = (id(fn_self) if fn_self is not None else 0, id(fn_func))

        turnout_sig: Optional[Tuple[Any, ...]] = None
        if use_cache:
            turnout_sig = (
                id(elements),
                len(elements),
                fn_key,
                tuple(
                    (
                        getattr(el, "id", ""),
                        getattr(el, "_state", getattr(el, "switch_state", 0)),
                        getattr(el, "common_neighbor", None),
                        getattr(el, "normal_neighbor", None),
                        getattr(el, "reverse_neighbor", None),
                    )
                    for el in cls._cached_turnouts
                ),
            )
            if cls._cached_aligned_key == turnout_sig and cls._cached_aligned_adj:
                return cls._cached_aligned_adj

        # 2. Build (or reuse for large layouts) static Track <-> Track edges
        if use_cache and cls._cached_static_track_adj and cls._cached_static_track_fn_key == fn_key:
            adj: Dict[str, Set[str]] = {k: set(v) for k, v in cls._cached_static_track_adj.items()}
        else:
            adj = {}
            for el in cls._cached_tracks:
                eid = getattr(el, "id", "")
                if not eid:
                    continue
                adj.setdefault(eid, set())
                neighbors = getattr(el, "neighbors", None) or {}
                for ndir, nval in neighbors.items():
                    cands = [nval] if isinstance(nval, str) else list(nval or [])
                    for cid in cands:
                        if not cid:
                            continue
                        rid, _ = jump_fn(cid, ndir, eid)
                        if rid and rid != eid and rid in elements:
                            if getattr(elements[rid], "elem_type", "") == "track":
                                adj.setdefault(eid, set()).add(rid)
                                adj.setdefault(rid, set()).add(eid)
                if cls._cached_jump_els:
                    j_rid, _ = jump_fn(None, "E", eid)
                    if j_rid and j_rid != eid and j_rid in elements:
                        if getattr(elements[j_rid], "elem_type", "") == "track":
                            adj.setdefault(eid, set()).add(j_rid)
                            adj.setdefault(j_rid, set()).add(eid)
            if use_cache:
                cls._cached_static_track_adj = {k: set(v) for k, v in adj.items()}
                cls._cached_static_track_fn_key = fn_key

        # 1. Resolve each Turnout's active 2-port endpoints (common & active branch)
        turnout_ports: Dict[str, Set[str]] = {}
        for el in cls._cached_turnouts:
            eid = getattr(el, "id", "")
            if not eid:
                continue
            c_raw = getattr(el, "common_neighbor", None) or None
            a_raw = el.active_branch_neighbor() if hasattr(el, "active_branch_neighbor") else None
            orient = getattr(el, "orientation", "E") or "E"
            c_dir = OPPOSITE_DIR.get(orient, "W")
            a_dir = el.active_branch_dir() if hasattr(el, "active_branch_dir") else orient
            ports: Set[str] = set()
            if c_raw:
                cid, _ = jump_fn(c_raw, c_dir, eid)
                if cid and cid != eid and cid in elements:
                    ports.add(cid)
            if a_raw:
                aid, _ = jump_fn(a_raw, a_dir, eid)
                if aid and aid != eid and aid in elements:
                    ports.add(aid)
            turnout_ports[eid] = ports
            adj.setdefault(eid, set())

        # 3. Add Turnout <-> aligned neighbor edges (with reciprocal check for Turnout <-> Turnout crossovers)
        for wid, ports in turnout_ports.items():
            for pid in ports:
                p_el = elements.get(pid)
                p_type = getattr(p_el, "elem_type", "")
                if p_type == "track":
                    adj.setdefault(wid, set()).add(pid)
                    adj.setdefault(pid, set()).add(wid)
                elif p_type == "turnout":
                    if wid in turnout_ports.get(pid, ()):
                        adj.setdefault(wid, set()).add(pid)
                        adj.setdefault(pid, set()).add(wid)

        if use_cache:
            cls._cached_aligned_adj = adj
            cls._cached_aligned_key = turnout_sig

        return adj

    @classmethod
    def _order_cluster_chain(
        cls,
        occ_set: Set[str],
        bridged_turnouts: Set[str],
        adj: Dict[str, Set[str]],
        elements: Dict[str, Any],
    ) -> List[str]:
        """Orders a connected cluster of occupied elements into a continuous linear chain."""
        if len(occ_set) <= 1:
            return list(occ_set)

        sub_nodes = occ_set | bridged_turnouts
        sub_adj: Dict[str, List[str]] = {}
        for nid in sub_nodes:
            nbrs = sorted(
                (v for v in adj.get(nid, ()) if v in sub_nodes),
                key=lambda k: (getattr(elements.get(k), "x", 0), getattr(elements.get(k), "y", 0), k),
            )
            sub_adj[nid] = nbrs

        # Pick deterministic chain endpoint (prefer degree <= 1 occupied node, leftmost/topmost)
        occ_endpoints = [nid for nid in occ_set if len(sub_adj.get(nid, ())) <= 1]
        if occ_endpoints:
            start = min(
                occ_endpoints,
                key=lambda k: (getattr(elements.get(k), "x", 0), getattr(elements.get(k), "y", 0), k),
            )
        else:
            start = min(
                occ_set,
                key=lambda k: (getattr(elements.get(k), "x", 0), getattr(elements.get(k), "y", 0), k),
            )

        ordered: List[str] = []
        visited: Set[str] = set()
        stack: List[str] = [start]
        while stack:
            u = stack.pop()
            if u in visited:
                continue
            visited.add(u)
            if u in occ_set:
                ordered.append(u)
            # Push in reverse order so lowest (x, y, id) neighbor is explored first
            for v in reversed(sub_adj.get(u, ())):
                if v not in visited:
                    stack.append(v)
        for nid in sorted(occ_set, key=lambda k: (getattr(elements.get(k), "x", 0), getattr(elements.get(k), "y", 0), k)):
            if nid not in ordered:
                ordered.append(nid)
        return ordered

    @classmethod
    def find_occupied_track_clusters(
        cls,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
        include_inferred: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Groups all continuous occupied track/turnout elements into connected clusters,
        bridging through any aligned Turnout along its current active route (Normal or Reverse)
        and through paired TrackJumps.
        """
        cls._ensure_topology_caches(elements)
        occ_ids: Set[str] = set()
        for el in cls._cached_track_turnouts:
            if getattr(el, "_hw_occupied", False) or (include_inferred and getattr(el, "is_occupied", False)):
                eid = getattr(el, "id", "")
                if eid:
                    occ_ids.add(eid)
        if not occ_ids:
            return []

        adj = cls._build_aligned_rail_graph(elements, resolve_jump_fn)
        visited_occ: Set[str] = set()
        clusters: List[Dict[str, Any]] = []

        for start_id in sorted(occ_ids):
            if start_id in visited_occ:
                continue
            # BFS across occupied nodes AND aligned turnouts (never across unoccupied TrackSegments)
            comp_visited: Set[str] = {start_id}
            queue: List[str] = [start_id]
            comp_occ: Set[str] = {start_id}
            comp_turnouts: Set[str] = set()
            while queue:
                u = queue.pop(0)
                for v in adj.get(u, ()):
                    if v in comp_visited:
                        continue
                    v_el = elements.get(v)
                    if not v_el:
                        continue
                    if v in occ_ids:
                        comp_visited.add(v)
                        comp_occ.add(v)
                        queue.append(v)
                    elif getattr(v_el, "elem_type", "") == "turnout":
                        comp_visited.add(v)
                        comp_turnouts.add(v)
                        queue.append(v)

            visited_occ.update(comp_occ)

            # Prune dead-end unoccupied turnouts that do not bridge between >=2 nodes in the component
            bridged_turnouts = set(comp_turnouts)
            changed = True
            while changed and bridged_turnouts:
                changed = False
                sub_nodes = comp_occ | bridged_turnouts
                for wid in list(bridged_turnouts):
                    deg = sum(1 for nbr in adj.get(wid, ()) if nbr in sub_nodes)
                    if deg < 2:
                        bridged_turnouts.discard(wid)
                        changed = True

            ordered_occ = cls._order_cluster_chain(comp_occ, bridged_turnouts, adj, elements)
            clusters.append({
                "elements": ordered_occ,
                "element_set": comp_occ,
                "bridged_turnouts": sorted(bridged_turnouts),
                "adj": adj,
            })

        return clusters

    @classmethod
    def get_connected_occupied_cluster(
        cls,
        elem_id: str,
        elements: Dict[str, Any],
        resolve_jump_fn: Optional[Any] = None,
        include_inferred: bool = False,
    ) -> List[str]:
        """Returns the ordered list of continuous occupied elements connected to `elem_id` (through aligned turnouts)."""
        if not elem_id or elem_id not in elements:
            return []
        for cl in cls.find_occupied_track_clusters(elements, resolve_jump_fn, include_inferred=include_inferred):
            if elem_id in cl["element_set"]:
                return list(cl["elements"])
        return []

    @classmethod
    def _infer_direction_between_elements(
        cls,
        from_el: Any,
        to_el: Any,
        elements: Dict[str, Any],
        adj: Optional[Dict[str, Set[str]]] = None,
    ) -> Optional[str]:
        """Infers compass travel direction from `from_el` toward `to_el` (direct, via bridged turnout, GPS, or x/y)."""
        if not from_el or not to_el:
            return None
        from_id = getattr(from_el, "id", "")
        to_id = getattr(to_el, "id", "")
        if not from_id or not to_id or from_id == to_id:
            return None

        # 1. Direct neighbor check on from_el
        if getattr(from_el, "elem_type", "") == "track":
            for ndir, nval in (getattr(from_el, "neighbors", None) or {}).items():
                cands = [nval] if isinstance(nval, str) else list(nval or [])
                if to_id in cands:
                    return ndir
        elif getattr(from_el, "elem_type", "") == "turnout":
            if hasattr(from_el, "active_branch_neighbor") and from_el.active_branch_neighbor() == to_id:
                return from_el.active_branch_dir() if hasattr(from_el, "active_branch_dir") else getattr(from_el, "orientation", "E")
            if getattr(from_el, "common_neighbor", None) == to_id:
                return OPPOSITE_DIR.get(getattr(from_el, "orientation", "E"), "W")

        # 2. First hop along aligned graph (when separated by one or more bridged turnouts)
        if adj and from_id in adj:
            parent: Dict[str, Optional[str]] = {from_id: None}
            q: List[str] = [from_id]
            found = False
            while q and len(parent) <= 16:
                u = q.pop(0)
                if u == to_id:
                    found = True
                    break
                for v in adj.get(u, ()):
                    if v not in parent:
                        parent[v] = u
                        q.append(v)
            if found:
                hop = to_id
                while parent.get(hop) is not None and parent[hop] != from_id:
                    hop = parent[hop]
                if hop and hop != from_id and getattr(from_el, "elem_type", "") == "track":
                    for ndir, nval in (getattr(from_el, "neighbors", None) or {}).items():
                        cands = [nval] if isinstance(nval, str) else list(nval or [])
                        if hop in cands:
                            return ndir

        # 3. Reverse direct neighbor check on to_el
        if getattr(to_el, "elem_type", "") == "track":
            for ndir, nval in (getattr(to_el, "neighbors", None) or {}).items():
                cands = [nval] if isinstance(nval, str) else list(nval or [])
                if from_id in cands:
                    return OPPOSITE_DIR.get(ndir, ndir)

        # 4. GPS delta
        g1 = get_element_gps_any(from_el, elements)
        g2 = get_element_gps_any(to_el, elements)
        if g1 and g2:
            dlat = g2[0] - g1[0]
            dlon = g2[1] - g1[1]
            if abs(dlat) > 1e-6 or abs(dlon) > 1e-6:
                if abs(dlon) >= abs(dlat):
                    return "E" if dlon > 0 else "W"
                return "N" if dlat > 0 else "S"

        # 5. Logical canvas (x, y) delta (screen y increases downward = South)
        dx = float(getattr(to_el, "x", 0) or 0) - float(getattr(from_el, "x", 0) or 0)
        dy = float(getattr(to_el, "y", 0) or 0) - float(getattr(from_el, "y", 0) or 0)
        if abs(dx) > 1e-6 or abs(dy) > 1e-6:
            if abs(dx) >= abs(dy):
                return "E" if dx > 0 else "W"
            return "S" if dy > 0 else "N"
        return None

    @classmethod
    def _estimate_speed_between_elements(
        cls,
        from_el: Any,
        to_el: Any,
        dt_sec: float,
        elements: Dict[str, Any],
    ) -> Optional[float]:
        """Estimates speed in MPH between two layout elements if distance and elapsed time are valid."""
        if not from_el or not to_el or dt_sec < 1.0 or dt_sec > 600.0:
            return None
        dist_miles = None
        g1 = get_element_gps_any(from_el, elements)
        g2 = get_element_gps_any(to_el, elements)
        if g1 and g2:
            dist_miles = haversine_miles(g1, g2)
        else:
            mm1 = getattr(from_el, "mile_marker", None)
            mm2 = getattr(to_el, "mile_marker", None)
            if mm1 is not None and mm2 is not None:
                try:
                    dist_miles = abs(float(mm2) - float(mm1))
                except (ValueError, TypeError):
                    dist_miles = None
        if dist_miles is not None and 0.001 <= dist_miles <= 25.0:
            spd = (dist_miles / dt_sec) * 3600.0
            if spd <= 150.0:
                return round(spd, 1)
        return None

    @classmethod
    def _merge_hw_train_records(
        cls,
        train_tracker: TrainTracker,
        keep_key: str,
        drop_key: str,
        elements: Dict[str, Any],
    ):
        """Merges a duplicate occupied-track train (`drop_key`) into `keep_key`, preserving metadata."""
        keep = train_tracker.trains.get(keep_key)
        drop = train_tracker.trains.get(drop_key)
        if not keep or not drop or keep_key == drop_key:
            return

        if not keep.get("assigned_name") and drop.get("assigned_name"):
            keep["assigned_name"] = drop["assigned_name"]
        if not keep.get("assigned_id") and drop.get("assigned_id"):
            keep["assigned_id"] = drop["assigned_id"]
        if keep.get("speed_mph") is None and drop.get("speed_mph") is not None:
            keep["speed_mph"] = drop["speed_mph"]
            keep["speed_str"] = drop.get("speed_str") or f"{drop['speed_mph']:.1f} MPH"
        if keep.get("status") != "Confirmed" and drop.get("status") == "Confirmed":
            keep["status"] = "Confirmed"
        if not keep.get("initial_signal_id") and drop.get("initial_signal_id"):
            keep["initial_signal_id"] = drop["initial_signal_id"]
        if not keep.get("expected_signal_id") and drop.get("expected_signal_id"):
            keep["expected_signal_id"] = drop["expected_signal_id"]
        for fld in ("passed_elements", "ahead_elements", "passed_signals", "downstream_signals", "occupied_elements", "bridged_turnouts", "_inferred_span_elements"):
            dst = keep.setdefault(fld, [])
            for item in (drop.get(fld) or []):
                if item not in dst:
                    dst.append(item)
        keep["packets_received"] = int(keep.get("packets_received", 0)) + int(drop.get("packets_received", 0))
        keep["is_receiving_packets"] = bool(keep.get("is_receiving_packets") or drop.get("is_receiving_packets"))
        keep["last_packet_ts"] = max(float(keep.get("last_packet_ts") or 0.0), float(drop.get("last_packet_ts") or 0.0))
        keep["updated_ts"] = max(float(keep.get("updated_ts") or 0.0), float(drop.get("updated_ts") or 0.0))
        keep["created_ts"] = min(float(keep.get("created_ts") or keep["updated_ts"]), float(drop.get("created_ts") or keep["updated_ts"]))

        # Clear any stale inferred occupancy left behind solely by drop's old element (unless kept by keep)
        keep_held = set(keep.get("occupied_elements") or []) | set(keep.get("_inferred_span_elements") or [])
        if keep.get("current_element_id"):
            keep_held.add(keep["current_element_id"])
        drop_curr = elements.get(drop.get("current_element_id"))
        if (
            drop_curr
            and drop.get("current_element_id") not in keep_held
            and not getattr(drop_curr, "_hw_occupied", False)
            and not getattr(drop_curr, "_gap_inferred", False)
            and getattr(drop_curr, "_inferred_occupied", False)
        ):
            drop_curr._inferred_occupied = False
            drop_curr._train_name = None
            drop_curr._estimated_speed_mph = None
            drop_curr._train_direction = None
            drop_curr._is_dimmed = False

        # Re-stamp keep's train identity onto merged occupied elements
        stamp_name = keep.get("assigned_name") or keep.get("train_name")
        for oid in (keep.get("occupied_elements") or []):
            oel = elements.get(oid)
            if oel is not None and hasattr(oel, "_train_name"):
                oel._train_name = stamp_name

        train_tracker.trains.pop(drop_key, None)

    @classmethod
    def consolidate_occupied_track_trains(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        resolve_jump_fn: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        Best-effort consolidation of continuous hardware-occupied tracks (including through
        aligned turnouts, whichever way they point, and paired TrackJumps) into unified trains:
          - Merges multiple trains spanning the same continuous occupied cluster into ONE train.
          - Assigns one train per continuous occupied cluster (never creating duplicate trains
            for adjacent occupied blocks or across aligned switches/crossovers).
          - Splits cleanly into separate trains if an occupied cluster disconnects (middle clears
            or switch throws against it).
          - Infers head block (`current_element_id`), travel direction, and speed from block
            occupancy timestamps & topology, and stamps consistent train metadata onto every
            occupied element in the cluster (preventing false self-collisions).
        """
        with _lock_tracker(train_tracker):
            return cls._consolidate_occupied_track_trains_locked(
                elements=elements,
                train_tracker=train_tracker,
                now=now,
                resolve_jump_fn=resolve_jump_fn,
            )

    @classmethod
    def _consolidate_occupied_track_trains_locked(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        resolve_jump_fn: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        # Sync _hw_occupied_since_ts for any tracks/turnouts toggled directly (e.g. Sim mode or tests)
        cls._ensure_topology_caches(elements)
        hw_occ_ids: Set[str] = set()
        for el in cls._cached_track_turnouts:
            eid = getattr(el, "id", "")
            if not eid:
                continue
            if getattr(el, "_hw_occupied", False):
                hw_occ_ids.add(eid)
                if float(getattr(el, "_hw_occupied_since_ts", 0.0) or 0.0) <= 0.0:
                    el._hw_occupied_since_ts = float(getattr(el, "_last_packet_ts", 0.0) or now)
            else:
                if float(getattr(el, "_hw_occupied_since_ts", 0.0) or 0.0) > 0.0:
                    el._hw_occupied_since_ts = 0.0

        # Prune cleared HW-only elements from trains' display metadata WITHOUT mutating passed_elements
        for trn in list(train_tracker.trains.values()):
            if trn.get("is_rf_train"):
                continue
            old_occ = trn.get("occupied_elements")
            if old_occ:
                trn["occupied_elements"] = [eid for eid in old_occ if eid in hw_occ_ids]

        clusters = cls.find_occupied_track_clusters(elements, resolve_jump_fn, include_inferred=False)
        if not clusters:
            return []

        adj = clusters[0]["adj"]

        # Map only active signal-driven trains (occupied tracks are never standalone trains)
        def _train_priority(tkey: str) -> Tuple[int, int, int, float]:
            trn = train_tracker.trains[tkey]
            has_user = 0 if (trn.get("assigned_name") or trn.get("assigned_id")) else 1
            st_rank = 0 if trn.get("status") == "Confirmed" else (1 if trn.get("status") == "Inferred" else 2)
            return (has_user, st_rank, int(trn.get("board_order", 999999)), float(trn.get("created_ts", 0.0)))

        active_curr_ids = {
            trn.get("current_element_id")
            for trn in list(train_tracker.trains.values())
            if not trn.get("is_rf_train")
            and not trn.get("is_hw_occupancy_only")
            and bool(trn.get("initial_signal_id"))
            and trn.get("status") in ("Inferred", "Confirmed")
        }
        clusters.sort(
            key=lambda cl: (
                0 if (cl["element_set"] & active_curr_ids) else 1,
                -len(cl["elements"]),
                cl["elements"][0] if cl["elements"] else "",
            )
        )

        claimed_keys: Set[str] = set()

        for cl in clusters:
            ordered = cl["elements"]
            c_set = cl["element_set"]
            bridged = cl["bridged_turnouts"]
            c_and_bridges = c_set | set(bridged)

            # Find existing signal-driven trains overlapping or immediately handing off into this cluster
            matched_keys: List[str] = []
            for tkey, trn in list(train_tracker.trains.items()):
                if tkey in claimed_keys or trn.get("is_rf_train") or trn.get("is_hw_occupancy_only"):
                    continue
                if not trn.get("initial_signal_id"):
                    continue
                if trn.get("status") not in ("Inferred", "Confirmed"):
                    continue
                curr_id = trn.get("current_element_id")
                last_id = trn.get("last_element_id")
                occ_list = trn.get("occupied_elements") or []
                span_set = set(trn.get("_inferred_span_elements") or ())

                direct_hit = (
                    (curr_id in c_set)
                    or (last_id in c_set)
                    or bool(set(occ_list) & c_set)
                    or bool(span_set & c_and_bridges)
                )
                if direct_hit:
                    matched_keys.append(tkey)
                    continue

                if curr_id:
                    curr_el_obj = elements.get(curr_id)
                    if (
                        curr_id not in hw_occ_ids
                        and curr_el_obj
                        and getattr(curr_el_obj, "_inferred_occupied", False)
                    ) or trn.get("status") == "Confirmed":
                        nbrs = set(adj.get(curr_id, ()))
                        expanded_nbrs = set(nbrs)
                        for n in nbrs:
                            if getattr(elements.get(n), "elem_type", "") == "turnout":
                                expanded_nbrs.update(adj.get(n, ()))
                        if (expanded_nbrs & c_and_bridges) and (
                            bool(c_set & set(trn.get("ahead_elements") or []))
                            or bool(c_set & set(trn.get("path_element_ids") or []))
                            or trn.get("status") == "Confirmed"
                        ):
                            matched_keys.append(tkey)

            # Occupied tracks with no matching signal-driven train never create train IDs or Train Board entries
            if not matched_keys:
                for eid in ordered:
                    el = elements.get(eid)
                    if el is None:
                        continue
                    if not getattr(el, "_inferred_occupied", False):
                        if hasattr(el, "_train_name"):
                            el._train_name = None
                        if hasattr(el, "_train_direction"):
                            el._train_direction = None
                        if hasattr(el, "_estimated_speed_mph"):
                            el._estimated_speed_mph = None
                        if hasattr(el, "_is_dimmed"):
                            el._is_dimmed = False
                continue

            # Never collapse two distinct Confirmed signal-driven trains moving opposing
            if len(matched_keys) >= 2:
                matched_keys.sort(key=_train_priority)
                win_k = matched_keys[0]
                win_t = train_tracker.trains[win_k]
                filtered_merge: List[str] = [win_k]
                for other_k in matched_keys[1:]:
                    other_t = train_tracker.trains[other_k]
                    is_opposing_sig_confirmed = (
                        win_t.get("status") == "Confirmed"
                        and other_t.get("status") == "Confirmed"
                        and OPPOSITE_DIR.get(win_t.get("direction")) == other_t.get("direction")
                        and win_t.get("current_element_id") != other_t.get("current_element_id")
                    )
                    if not is_opposing_sig_confirmed:
                        filtered_merge.append(other_k)
                matched_keys = filtered_merge

            matched_keys.sort(key=_train_priority)
            win_key = matched_keys[0]
            # Never merge two distinct signal-driven trains inside HW occupancy consolidation
            for drop_k in matched_keys[1:]:
                dt_obj = train_tracker.trains.get(drop_k)
                if dt_obj and dt_obj.get("initial_signal_id"):
                    continue
                cls._merge_hw_train_records(train_tracker, win_key, drop_k, elements)
            win_trn = train_tracker.trains[win_key]
            claimed_keys.add(win_key)
            # Attach occupied_elements strictly as parallel telemetry metadata without touching signal-train state or dimming
            win_trn["occupied_elements"] = list(ordered)
            win_trn["bridged_turnouts"] = list(bridged)
            for eid in ordered:
                el = elements.get(eid)
                if el is not None and not getattr(el, "_inferred_occupied", False):
                    if hasattr(el, "_train_name"):
                        el._train_name = None
                    if hasattr(el, "_train_direction"):
                        el._train_direction = None
                    if hasattr(el, "_estimated_speed_mph"):
                        el._estimated_speed_mph = None

        # Post-pass: efficiently merge any overlapping/adjacent unconfirmed occupancy trains into Confirmed trains
        cls.merge_occupancy_and_confirmed_trains(elements, train_tracker, adj=adj, resolve_jump_fn=resolve_jump_fn)
        return clusters

    @classmethod
    def merge_occupancy_and_confirmed_trains(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        adj: Optional[Dict[str, Set[str]]] = None,
        resolve_jump_fn: Optional[Any] = None,
    ) -> int:
        """
        O(N_trains) merge of unconfirmed occupancy trains with Confirmed trains when
        overlap, 1-hop alignment, forward-path continuity, or a gap-inferred bridge shows
        they represent one physical train (including out-of-order occupancy packets).
        Returns number of merges performed.
        """
        with _lock_tracker(train_tracker):
            return cls._merge_occupancy_and_confirmed_trains_locked(
                elements=elements,
                train_tracker=train_tracker,
                adj=adj,
                resolve_jump_fn=resolve_jump_fn,
            )

    @classmethod
    def _merge_occupancy_and_confirmed_trains_locked(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        adj: Optional[Dict[str, Set[str]]] = None,
        resolve_jump_fn: Optional[Any] = None,
    ) -> int:
        non_rf = [
            (k, t) for k, t in list(train_tracker.trains.items())
            if not t.get("is_rf_train") and t.get("status") in ("Inferred", "Confirmed")
        ]
        if len(non_rf) < 2:
            return 0
        conf_items = [(k, t) for k, t in non_rf if t.get("status") == "Confirmed"]
        if not conf_items:
            return 0

        if adj is None:
            adj = cls._build_aligned_rail_graph(elements, resolve_jump_fn)

        def _footprint(t: dict) -> Set[str]:
            fp: Set[str] = set(t.get("occupied_elements") or ())
            fp.update(t.get("_inferred_span_elements") or ())
            if t.get("current_element_id"):
                fp.add(t["current_element_id"])
            return fp

        merges = 0
        merged_away: Set[str] = set()
        for ckey, ctrn in conf_items:
            if ckey in merged_away or ckey not in train_tracker.trains:
                continue
            c_dir = str(ctrn.get("direction") or "").upper()
            c_fp = _footprint(ctrn)
            if not c_fp:
                continue
            c_path = set(ctrn.get("ahead_elements") or ()) | set(ctrn.get("passed_elements") or ()) | set(ctrn.get("_inferred_span_elements") or ())
            c_adj1: Set[str] = set()
            for u in c_fp:
                for v in adj.get(u, ()):
                    c_adj1.add(v)
                    if getattr(elements.get(v), "elem_type", "") == "turnout":
                        c_adj1.update(adj.get(v, ()))
            c_adj2: Set[str] = set(c_adj1)
            for u in c_adj1:
                c_adj2.update(adj.get(u, ()))

            for okey, otrn in list(train_tracker.trains.items()):
                if okey == ckey or okey in merged_away or otrn.get("is_rf_train"):
                    continue
                if otrn.get("status") not in ("Inferred", "Confirmed"):
                    continue
                # Never collapse or delete ANY signal-driven train (Potential, Inferred, or Confirmed)
                if bool(otrn.get("initial_signal_id")):
                    continue
                o_fp = _footprint(otrn)
                if not o_fp:
                    continue
                o_dir = str(otrn.get("direction") or "").upper()
                opposing = bool(c_dir and o_dir and OPPOSITE_DIR.get(c_dir) == o_dir)

                overlap = bool(c_fp & o_fp)
                adj_touch = bool(c_adj1 & o_fp)
                bridged_ahead_or_gap = bool(c_adj2 & o_fp) and (
                    bool(o_fp & c_path)
                    or any(getattr(elements.get(g), "_gap_inferred", False) for g in c_adj1)
                )

                if overlap or ((adj_touch or bridged_ahead_or_gap) and (not opposing or otrn.get("status") != "Confirmed")):
                    if otrn.get("status") == "Confirmed" and not overlap and not adj_touch:
                        continue
                    cls._merge_hw_train_records(train_tracker, ckey, okey, elements)
                    merged_away.add(okey)
                    merges += 1
                    c_fp = _footprint(ctrn)
                    for u in o_fp:
                        for v in adj.get(u, ()):
                            c_adj1.add(v)
                            c_adj2.add(v)

        return merges

    @classmethod
    def evaluate_system_trains(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        inferred_timeout_sec: float = 15.0,
        get_signal_gps_fn: Optional[Any] = None,
        resolve_jump_fn: Optional[Any] = None,
        engine: Optional[Any] = None,
    ) -> Set[str]:
        """
        Runs periodic system evaluation across all signals, paths, and active trains.
        - Checks for signals dropping from permissive to restricted.
        - Detects lined up paths (>1 segment green) -> Potential trains.
        - Merges / de-duplicates potential trains on the same continuous path.
        - Infers unoccupied middle track gaps between adjacent occupied track sections.
        - Manages timeout countdowns, dimming, and deletion (Rule 11).
        """
        with _lock_tracker(train_tracker):
            return cls._evaluate_system_trains_locked(
                elements=elements,
                train_tracker=train_tracker,
                now=now,
                inferred_timeout_sec=inferred_timeout_sec,
                get_signal_gps_fn=get_signal_gps_fn,
                resolve_jump_fn=resolve_jump_fn,
                engine=engine,
            )

    @classmethod
    def _detect_simultaneous_cancel_masts(
        cls,
        dropped_sigs: List[Any],
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
    ) -> Set[Tuple[Any, ...]]:
        """
        Detects simultaneous back-office route cancellations / knock-downs where >=2
        consecutive masts along the same Potential corridor drop to Stop in the exact same
        evaluation burst with no active Tentative/Confirmed train behind them.
        """
        if len(dropped_sigs) < 2:
            return set()
        sgraph = cls.get_signal_graph(elements)
        drop_masts: Dict[Tuple[Any, ...], Any] = {}
        for s in dropped_sigs:
            mk = sgraph.sig_to_mast.get(getattr(s, "id", "")) or sgraph.mast_key(s)
            drop_masts[mk] = s

        active_expected_mks: Set[Tuple[Any, ...]] = set()
        for t in list(train_tracker.trains.values()):
            if t.get("status") in ("Inferred", "Confirmed") and not t.get("is_rf_train"):
                esid = t.get("expected_signal_id")
                if esid and esid in sgraph.sig_to_mast:
                    active_expected_mks.add(sgraph.sig_to_mast[esid])
                for dsid in (t.get("downstream_signals") or ()):
                    if dsid in sgraph.sig_to_mast:
                        active_expected_mks.add(sgraph.sig_to_mast[dsid])

        cancelled: Set[Tuple[Any, ...]] = set()
        for mk, sig in drop_masts.items():
            if mk in active_expected_mks:
                continue
            kt = sgraph.find_k_hop_targets(sig, elements, max_hops=2)
            chain = [tmk for tmk in kt.keys() if tmk in drop_masts and tmk not in active_expected_mks]
            if chain:
                cancelled.add(mk)
                cancelled.update(chain)
        return cancelled

    @classmethod
    def _evaluate_system_trains_locked(
        cls,
        elements: Dict[str, Any],
        train_tracker: TrainTracker,
        now: float,
        inferred_timeout_sec: float = 15.0,
        get_signal_gps_fn: Optional[Any] = None,
        resolve_jump_fn: Optional[Any] = None,
        engine: Optional[Any] = None,
    ) -> Set[str]:
        active_occ_ids: Set[str] = set()
        gps_resolver = get_signal_gps_fn or (lambda s: get_signal_gps(s, elements))
        cls._ensure_topology_caches(elements)
        cls._cached_reachable.clear()
        sgraph = cls.get_signal_graph(elements)

        # Clear green path flags and ONLY orphaned expired inferred occupancies (active train spans are governed by Rule 11)
        owned_inferred_ids: Set[str] = set()
        for t in list(train_tracker.trains.values()):
            if not t.get("is_rf_train") and t.get("status") in ("Inferred", "Confirmed"):
                for sid in (t.get("_inferred_span_elements") or ()):
                    owned_inferred_ids.add(sid)
                if t.get("current_element_id"):
                    owned_inferred_ids.add(t["current_element_id"])

        for el in cls._cached_track_turnouts:
            el._green_path = False
            el._green_path_dir = None
            el_id = getattr(el, "id", "")
            if (
                getattr(el, "_inferred_occupied", False)
                and not getattr(el, "_gap_inferred", False)
                and el_id not in owned_inferred_ids
                and (now - getattr(el, "_inferred_timestamp", now)) >= inferred_timeout_sec
            ):
                el._inferred_occupied = False
                if hasattr(el, "_inferred_confirmed"):
                    el._inferred_confirmed = False
                el._estimated_speed_mph = None
                el._train_direction = None
                el._train_name = None
                el._is_dimmed = False
                el._inference_why = ""
            if getattr(el, "is_occupied", False):
                active_occ_ids.add(el_id)

        # 0. Scan signal transitions with 30s dark-bridge flicker tolerance, expected-signal
        #    DARK->RED advance, startup gray baseline filtering, and route-cancel burst check
        permissive_signals: List[Any] = []
        newly_dropped_sigs: List[Any] = []
        perm_hist = getattr(train_tracker, "_mast_perm_history", None)
        if not isinstance(perm_hist, dict):
            perm_hist = {}
            train_tracker._mast_perm_history = perm_hist
        perm_start = getattr(train_tracker, "_mast_perm_start", None)
        if not isinstance(perm_start, dict):
            perm_start = {}
            train_tracker._mast_perm_start = perm_start
        perm_win = getattr(train_tracker, "_mast_last_perm_window", None)
        if not isinstance(perm_win, dict):
            perm_win = {}
            train_tracker._mast_last_perm_window = perm_win
        if perm_hist:
            stale_pmks = [pk for pk, pts in perm_hist.items() if (now - float(pts or 0.0)) > 60.0]
            for pk in stale_pmks:
                perm_hist.pop(pk, None)
                perm_start.pop(pk, None)
        if perm_win:
            stale_winks = [pk for pk, pw in perm_win.items() if (now - float((pw[1] if isinstance(pw, tuple) and len(pw) == 2 else 0.0) or 0.0)) > 600.0]
            for pk in stale_winks:
                perm_win.pop(pk, None)

        active_expect_masts: Set[Tuple[Any, ...]] = set()
        active_expect_sigs: Set[str] = set()
        for trn_chk in list(train_tracker.trains.values()):
            if trn_chk.get("is_rf_train") or trn_chk.get("status") not in ("Inferred", "Confirmed"):
                continue
            exp_chk = trn_chk.get("expected_signal_id")
            if exp_chk:
                active_expect_sigs.add(exp_chk)
                emk = sgraph.sig_to_mast.get(exp_chk)
                if emk is not None:
                    active_expect_masts.add(emk)
            for ds_chk in (trn_chk.get("downstream_signals") or ()):
                active_expect_sigs.add(ds_chk)
                dmk = sgraph.sig_to_mast.get(ds_chk)
                if dmk is not None:
                    active_expect_masts.add(dmk)
            cs_chk = trn_chk.get("current_signal_id")
            cs_obj = elements.get(cs_chk) if cs_chk else None
            if cs_obj is not None:
                for kh_mk in sgraph.find_k_hop_targets(cs_obj, elements, max_hops=2).keys():
                    active_expect_masts.add(kh_mk)

        for sig in cls._cached_signals:
            sig_id = getattr(sig, "id", "")
            mk = sgraph.sig_to_mast.get(sig_id) or sgraph.mast_key(sig)
            was_perm = getattr(sig, "_prev_eval_permissive", None)
            was_non_gray = getattr(sig, "_prev_eval_non_gray", False)
            cur_aspect = str(getattr(sig, "_lamp_aspect", "gray") or "gray").lower()
            is_non_gray = (cur_aspect != "gray")
            is_perm = getattr(sig, "is_permissive", False) and not getattr(sig, "is_dark", False)
            is_rest = getattr(sig, "is_restricted", False)
            last_perm_ts = float(perm_hist.get(mk, 0.0) or 0.0)
            recent_perm_bridge = (last_perm_ts > 0.0 and (now - last_perm_ts) <= 30.0 and was_perm is not True and getattr(sig, "_prev_eval_restricted", False) is not True)

            if is_rest and (was_perm is True or recent_perm_bridge):
                newly_dropped_sigs.append(sig)
                perm_win[mk] = (float(perm_start.pop(mk, last_perm_ts or now) or now), float(last_perm_ts or now))
                perm_hist.pop(mk, None)
            elif is_rest and (was_perm is not True) and (getattr(sig, "_prev_eval_restricted", False) is not True):
                if (sig_id in active_expect_sigs) or (mk in active_expect_masts):
                    # Active train is already expecting or 1..2 hops ahead of this signal (approach-lit / missed GREEN packet)
                    newly_dropped_sigs.append(sig)
                    perm_win[mk] = (float(perm_start.pop(mk, last_perm_ts or now) or now), float(last_perm_ts or now))
                    perm_hist.pop(mk, None)
                elif not was_non_gray:
                    # First baseline RED seen from startup "gray" -> log INIT_STATE (not REJECTED)
                    cls._record_audit(
                        train_tracker, "INIT_STATE", now,
                        signal_id=sig_id, mast_key=mk,
                        element_id=str(getattr(sig, "protects_element", "") or ""),
                        direction=getattr(sig, "direction", "E"),
                        reason_code="INITIAL_RED",
                        summary=f"{sig_id} reported initial restricted baseline (startup gray)",
                        sig_obj=sig,
                    )
                elif was_perm is False and getattr(sig, "_prev_eval_restricted", None) is False and last_perm_ts <= 0.0:
                    cls._record_audit(
                        train_tracker, "REJECTED", now,
                        signal_id=sig_id, mast_key=mk,
                        element_id=str(getattr(sig, "protects_element", "") or ""),
                        direction=getattr(sig, "direction", "E"),
                        reason_code="NO_PREV_PERMISSIVE",
                        summary=f"{sig_id} became restricted from DARK without prior permissive indication",
                        sig_obj=sig,
                    )

            sig._prev_eval_permissive = is_perm
            sig._prev_eval_restricted = is_rest
            if is_non_gray:
                sig._prev_eval_non_gray = True
            if is_perm:
                if mk not in perm_start:
                    perm_start[mk] = now
                perm_hist[mk] = now
                sig._unclaimed_drop_ts = 0.0
                permissive_signals.append(sig)

        cancelled_mks = cls._detect_simultaneous_cancel_masts(newly_dropped_sigs, elements, train_tracker)
        for sig in newly_dropped_sigs:
            sig_id = getattr(sig, "id", "")
            mk = sgraph.sig_to_mast.get(sig_id) or sgraph.mast_key(sig)
            if mk in cancelled_mks:
                cls._record_audit(
                    train_tracker, "ROUTE_CANCELLED", now,
                    signal_id=sig_id, mast_key=mk,
                    element_id=str(getattr(sig, "protects_element", "") or ""),
                    direction=getattr(sig, "direction", "E"),
                    reason_code="ROUTE_CANCEL_BURST",
                    summary=f"{sig_id} dropped simultaneously with consecutive signals (route cancel)",
                    sig_obj=sig,
                )
                continue
            cls._notify_signal_dropped_locked(
                sig, elements, train_tracker, now,
                get_signal_gps_fn=gps_resolver,
                resolve_jump_fn=resolve_jump_fn,
                _from_batch_eval=True,
            )

        cls._remove_tentative_trains_on_confirmed_paths_locked(elements, train_tracker, now)
        cls._consolidate_duplicate_trains_locked(elements, train_tracker, now, sgraph=sgraph)

        # Cancel bounced unconfirmed TENTATIVE trains if their origin signal re-cleared permissive without advancing
        for tkey, trn in list(train_tracker.trains.items()):
            if trn.get("is_rf_train") or trn.get("status") != "Inferred":
                continue
            init_sid = trn.get("initial_signal_id")
            if init_sid and trn.get("current_signal_id") == init_sid:
                init_sig = elements.get(init_sid)
                if init_sig is not None and getattr(init_sig, "is_permissive", False) and not getattr(init_sig, "is_dark", False):
                    clear_ids = set(trn.get("_inferred_span_elements") or ())
                    if trn.get("current_element_id"):
                        clear_ids.add(trn["current_element_id"])
                    for cid in clear_ids:
                        el_c = elements.get(cid)
                        if el_c and not getattr(el_c, "_gap_inferred", False):
                            el_c._inferred_occupied = False
                            if hasattr(el_c, "_inferred_confirmed"):
                                el_c._inferred_confirmed = False
                            el_c._train_name = None
                            el_c._estimated_speed_mph = None
                            el_c._train_direction = None
                            el_c._is_dimmed = False
                            if getattr(train_tracker, "enable_why", False):
                                el_c._inference_why = f"Cleared: {init_sid} returned green before confirmation"
                    cls._record_audit(
                        train_tracker, "BOUNCED", now,
                        signal_id=init_sid, train_key=tkey,
                        element_id=str(trn.get("current_element_id") or ""),
                        direction=trn.get("direction", ""),
                        reason_code="BOUNCED_BACK_PERMISSIVE",
                        summary=f"Tentative {tkey} withdrew: {init_sid} cleared back permissive",
                        sig_obj=init_sig,
                    )
                    train_tracker.trains.pop(tkey, None)

        # 1. Paint visual green paths (stopping at occupied blocks for render) & trace inference corridors (ignoring occupancy!)
        all_paths: List[Tuple[Any, List[Tuple[str, str]]]] = []
        green_inf_dirs_by_elem: Dict[str, Set[str]] = {}
        for sig in permissive_signals:
            vis_path = cls.trace_signal_green_path(sig, elements, resolve_jump_fn, ignore_occupancy=False)
            if vis_path:
                for elem_id, elem_dir in vis_path:
                    obj = elements.get(elem_id)
                    if obj and getattr(obj, "elem_type", "") in ("track", "turnout") and not getattr(obj, "is_occupied", False):
                        obj._green_path = True
                        obj._green_path_dir = elem_dir
            inf_path = cls.trace_signal_green_path(sig, elements, resolve_jump_fn, ignore_occupancy=True)
            if inf_path:
                all_paths.append((sig, inf_path))
                for elem_id, elem_dir in inf_path:
                    if elem_id:
                        green_inf_dirs_by_elem.setdefault(elem_id, set()).add(elem_dir)

        # Sort candidate paths by length descending (longest / most upstream entry path first)
        all_paths.sort(key=lambda item: len(item[1]), reverse=True)
        active_lined_entry_signals: Set[str] = set()

        for sig, path in all_paths:
            if len(path) > 1:
                sig_id = getattr(sig, "id", "")
                sig_dir = getattr(sig, "direction", "E")
                prot_el = getattr(sig, "protects_element", None)
                path_eids = [p[0] for p in path]

                is_duplicate = False
                matched_existing = None
                for tkey, trn in list(train_tracker.trains.items()):
                    if trn.get("is_rf_train"):
                        continue
                    trn_dir = trn.get("direction", sig_dir)
                    pass_sigs_set = set(trn.get("passed_signals") or ())
                    pass_elems_set = set(trn.get("passed_elements") or ())
                    exp_id_cur = trn.get("expected_signal_id")
                    exp_el_cur = elements.get(exp_id_cur) if exp_id_cur else None
                    is_exp_mast_sib = (
                        exp_el_cur is not None
                        and cls._is_same_signal_mast(sig, exp_el_cur)
                        and getattr(exp_el_cur, "is_restricted", False)
                    )
                    is_fwd_on_curve = (
                        sig_id == exp_id_cur
                        or is_exp_mast_sib
                        or sig_id in trn.get("downstream_signals", [])
                        or (prot_el and prot_el in trn.get("ahead_elements", []))
                    )
                    if not is_fwd_on_curve and OPPOSITE_DIR.get(trn_dir) == sig_dir:
                        continue
                    if trn.get("initial_signal_id") == sig_id and sig_id not in pass_sigs_set:
                        is_duplicate = True
                        matched_existing = trn
                        break
                    if sig_id == exp_id_cur or is_exp_mast_sib or sig_id in trn.get("downstream_signals", []):
                        is_duplicate = True
                        matched_existing = trn
                        break
                    if sig_id in pass_sigs_set or prot_el in pass_elems_set:
                        continue
                    ahead_elems = trn.get("ahead_elements", [])
                    if prot_el in ahead_elems:
                        is_duplicate = True
                        matched_existing = trn
                        break
                    overlap_ahead = set(path_eids) & set(ahead_elems)
                    if overlap_ahead:
                        op = [e for e in path_eids if e in overlap_ahead]
                        oa = [e for e in ahead_elems if e in overlap_ahead]
                        if op == oa:
                            is_duplicate = True
                            matched_existing = trn
                            break
                    curr_el = trn.get("current_element_id")
                    if curr_el and curr_el != prot_el and (
                        cls.are_elements_continuous(curr_el, prot_el, trn_dir, elements, resolve_jump_fn)
                        or cls.is_path_reachable(curr_el, prot_el, trn_dir, elements, resolve_jump_fn, max_depth=6)
                    ):
                        is_duplicate = True
                        matched_existing = trn
                        break
                    if trn.get("status") == "Potential":
                        trn_path = trn.get("path_element_ids", [])
                        overlap = set(path_eids) & set(trn_path)
                        if overlap:
                            op = [e for e in path_eids if e in overlap]
                            ot = [e for e in trn_path if e in overlap]
                            if op == ot:
                                is_duplicate = True
                                matched_existing = trn
                                break

                if is_duplicate and matched_existing:
                    active_lined_entry_signals.add(sig_id)
                    init_sig = matched_existing.get("initial_signal_id")
                    if init_sig:
                        active_lined_entry_signals.add(init_sig)
                    ahead = matched_existing.setdefault("ahead_elements", [])
                    passed = matched_existing.get("passed_elements", [])
                    curr = matched_existing.get("current_element_id")
                    for eid in path_eids:
                        if eid not in ahead and eid not in passed and eid != curr:
                            ahead.append(eid)

                    new_ds = cls.extract_downstream_signals(sig, path, elements)
                    ds = matched_existing.setdefault("downstream_signals", [])
                    pass_sigs = matched_existing.get("passed_signals", [])
                    curr_sig = matched_existing.get("current_signal_id")
                    init_sig_el = elements.get(init_sig) if init_sig else None
                    curr_sig_el = elements.get(curr_sig) if curr_sig else None
                    excluded_sids = {s for s in ([init_sig, curr_sig] + list(pass_sigs)) if s}
                    excluded_mks = {
                        sgraph.sig_to_mast.get(s) for s in excluded_sids if sgraph.sig_to_mast.get(s) is not None
                    }
                    ds_mks = {
                        sgraph.sig_to_mast.get(s) for s in ds if sgraph.sig_to_mast.get(s) is not None
                    }

                    def _can_append_ds(cand_sid: str) -> bool:
                        if not cand_sid or cand_sid in ds or cand_sid in excluded_sids:
                            return False
                        cand_mk = sgraph.sig_to_mast.get(cand_sid)
                        if cand_mk is not None and (cand_mk in excluded_mks or cand_mk in ds_mks):
                            return False
                        cand_obj = elements.get(cand_sid)
                        if cand_obj is not None and (
                            (init_sig_el is not None and cls._is_same_signal_mast(cand_obj, init_sig_el))
                            or (curr_sig_el is not None and cls._is_same_signal_mast(cand_obj, curr_sig_el))
                        ):
                            return False
                        return True

                    if _can_append_ds(sig_id):
                        ds.append(sig_id)
                        if sgraph.sig_to_mast.get(sig_id) is not None:
                            ds_mks.add(sgraph.sig_to_mast[sig_id])
                    for sid in new_ds:
                        if _can_append_ds(sid):
                            ds.append(sid)
                            if sgraph.sig_to_mast.get(sid) is not None:
                                ds_mks.add(sgraph.sig_to_mast[sid])

                    exp_id = matched_existing.get("expected_signal_id")
                    exp_el = elements.get(exp_id) if exp_id else None
                    if (
                        exp_el is not None
                        and exp_id != sig_id
                        and cls._is_same_signal_mast(sig, exp_el)
                        and getattr(exp_el, "is_restricted", False)
                    ):
                        if sig_id in ds:
                            ds.remove(sig_id)
                        ds[:] = [sig_id] + [s for s in ds if not cls._is_same_signal_mast(elements.get(s), sig)]
                        matched_existing["expected_signal_id"] = sig_id
                    elif not matched_existing.get("expected_signal_id") and ds:
                        matched_existing["expected_signal_id"] = ds[0]

                    matched_existing["full_path"] = list(passed) + ([curr] if curr else []) + list(ahead)
                    matched_existing["path_element_ids"] = list(matched_existing["full_path"])
                elif not is_duplicate:
                    active_lined_entry_signals.add(sig_id)
                    downstream_sigs = cls.extract_downstream_signals(sig, path, elements)
                    train_tracker.get_or_create_potential_train(sig, path, downstream_sigs, now)

        # Merge continuous potential trains (Rule 2)
        cls.merge_potential_trains_on_continuous_paths(train_tracker, elements, resolve_jump_fn)

        # 2. Clean up Potential (ARMED) trains whose lined path is no longer permissive / lined up
        potential_to_delete = [
            tkey for tkey, trn in list(train_tracker.trains.items())
            if trn.get("status") == "Potential" and trn.get("initial_signal_id") not in active_lined_entry_signals
        ]
        for tkey in potential_to_delete:
            train_tracker.trains.pop(tkey, None)

        cls.merge_potential_trains_on_continuous_paths(train_tracker, elements, resolve_jump_fn)
        cls._remove_tentative_trains_on_confirmed_paths_locked(elements, train_tracker, now)
        cls._truncate_corridors_before_lead_trains(train_tracker, elements)

        # 2.5. Attach parallel hardware occupancy cluster metadata (never creates/alters signal trains)
        cls.consolidate_occupied_track_trains(elements, train_tracker, now, resolve_jump_fn)

        # 2.6. Infer middle dark/unoccupied track between two occupied tracks (no separating signal/turnout, PTC > CTC)
        active_sig_spans: Set[str] = set()
        for t in list(train_tracker.trains.values()):
            if not t.get("is_rf_train") and t.get("status") in ("Inferred", "Confirmed"):
                is_t_conf = (t.get("status") == "Confirmed")
                for sid in (t.get("_inferred_span_elements") or ()):
                    active_sig_spans.add(sid)
                    s_el = elements.get(sid)
                    if s_el is not None and getattr(s_el, "_inferred_occupied", False) and hasattr(s_el, "_inferred_confirmed"):
                        s_el._inferred_confirmed = is_t_conf
        cls.evaluate_middle_track_gap_occupancy(elements, now, engine=engine, active_sig_span_ids=active_sig_spans)

        # 3. Rule 11: Coasting / Timeout, Dimming, Reactivation, and Deletion (purely signal-driven!)
        # Index active trains guarding each mast/element so a follower stopped on a Red block signal
        # behind a lead train does not expire while waiting cleanly in fleet.
        active_mast_holders: Dict[Tuple[Any, ...], Set[str]] = {}
        active_elem_holders: Dict[str, Set[str]] = {}
        for h_key, h_trn in list(train_tracker.trains.items()):
            if h_trn.get("is_rf_train") or h_trn.get("status") not in ("Inferred", "Confirmed"):
                continue
            h_csig = h_trn.get("current_signal_id")
            if h_csig:
                h_mk = sgraph.sig_to_mast.get(h_csig)
                if h_mk is not None:
                    active_mast_holders.setdefault(h_mk, set()).add(h_key)
            for h_eid in (h_trn.get("_inferred_span_elements") or ()):
                active_elem_holders.setdefault(h_eid, set()).add(h_key)
            if h_trn.get("current_element_id"):
                active_elem_holders.setdefault(h_trn["current_element_id"], set()).add(h_key)

        trains_to_delete: List[Tuple[str, str, str]] = []
        for tkey, trn in list(train_tracker.trains.items()):
            if trn.get("is_rf_train"):
                continue
            if trn.get("status") in ("Inferred", "Confirmed"):
                t_status_r11 = trn.get("status")
                occ_chk_ids = list(trn.get("_inferred_span_elements") or ())
                curr_chk_id = trn.get("current_element_id")
                if curr_chk_id and curr_chk_id not in occ_chk_ids:
                    occ_chk_ids.append(curr_chk_id)

                exp_sig_id = trn.get("expected_signal_id")
                at_edge = (exp_sig_id is None)
                stale_signal = False
                stale_reason = ""
                held_behind_lead = False
                eff_timeout_sec = (
                    max(60.0, float(inferred_timeout_sec) * 4.0)
                    if (t_status_r11 == "Confirmed" and not at_edge)
                    else float(inferred_timeout_sec)
                )
                if at_edge:
                    stale_reason = "AT_LAYOUT_EDGE_OR_UNLINED"
                else:
                    exp_sig = elements.get(exp_sig_id)
                    if exp_sig is None:
                        stale_signal = True
                        stale_reason = f"MISSING_SIG({exp_sig_id})"
                    else:
                        exp_mk = sgraph.sig_to_mast.get(exp_sig_id)
                        exp_prot = getattr(exp_sig, "protects_element", None)
                        lead_at_exp = bool(
                            (exp_mk is not None and any(k != tkey for k in active_mast_holders.get(exp_mk, ())))
                            or (exp_prot and any(k != tkey for k in active_elem_holders.get(exp_prot, ())))
                        )
                        exp_is_rest = bool(getattr(exp_sig, "is_restricted", False))
                        if lead_at_exp and exp_is_rest:
                            held_behind_lead = True
                            stale_signal = False
                        elif getattr(exp_sig, "_status_source", "") == "ctc":
                            stale_signal = False
                        else:
                            sig_last_rx = getattr(exp_sig, "_last_packet_ts", 0.0) or 0.0
                            if sig_last_rx > 0:
                                if (now - sig_last_rx) >= eff_timeout_sec:
                                    stale_signal = True
                                    stale_reason = f"STALE_SIG({exp_sig_id}:{now - sig_last_rx:.0f}s)"
                            else:
                                if (now - trn.get("updated_ts", now)) >= eff_timeout_sec:
                                    stale_signal = True
                                    stale_reason = f"TIMEOUT({exp_sig_id}:{now - trn.get('updated_ts', now):.0f}s)"

                        # Vital-signaling opposing-route ghost detector:
                        # An active opposing GREEN route crossing the train's own current element proves
                        # the block is no longer physically held by a stopped train.
                        trn_dir_r11 = trn.get("direction", "")
                        opp_dir_r11 = OPPOSITE_DIR.get(trn_dir_r11, "")
                        opp_dirs_set = COMPATIBLE_DIRS.get(opp_dir_r11, (opp_dir_r11,)) if opp_dir_r11 else ()
                        cur_inf_dirs = green_inf_dirs_by_elem.get(curr_chk_id or "", ())
                        has_opp_green_over_curr = bool(
                            opp_dirs_set
                            and cur_inf_dirs
                            and any(gd in opp_dirs_set for gd in cur_inf_dirs)
                        )
                        if has_opp_green_over_curr and not held_behind_lead:
                            if trn.get("_opp_green_since") is None:
                                trn["_opp_green_since"] = now
                            opp_elapsed = float(now) - float(trn.get("_opp_green_since") or now)
                            idle_elapsed = float(now) - float(trn.get("updated_ts") or now)
                            opp_grace = max(15.0, float(inferred_timeout_sec) * 2.5)
                            if opp_elapsed >= opp_grace and idle_elapsed >= opp_grace:
                                stale_signal = True
                                stale_reason = f"OPPOSITE_ROUTE_GREEN({opp_elapsed:.0f}s)"
                                eff_timeout_sec = max(10.0, float(inferred_timeout_sec))
                        else:
                            trn["_opp_green_since"] = None

                        # Train-advancement ceiling even when WIU heartbeats / CTC keep arriving:
                        # Preserve trains parked at RED (40+ min) while expiring ghosts stalled on GREEN (3..10 min).
                        if not stale_signal and not held_behind_lead:
                            idle_sec = float(now) - float(trn.get("updated_ts") or now)
                            if exp_is_rest:
                                red_stall_limit = max(2400.0, float(inferred_timeout_sec) * 80.0)
                                if idle_sec >= red_stall_limit:
                                    stale_signal = True
                                    stale_reason = f"RED_HOLD_MAX_AGE({idle_sec:.0f}s)"
                            elif getattr(exp_sig, "is_permissive", False):
                                green_stall_limit = (
                                    max(600.0, float(inferred_timeout_sec) * 20.0)
                                    if t_status_r11 == "Confirmed"
                                    else max(180.0, float(inferred_timeout_sec) * 6.0)
                                )
                                if idle_sec >= green_stall_limit:
                                    stale_signal = True
                                    stale_reason = f"GREEN_STALL({exp_sig_id}:{idle_sec:.0f}s)"

                if at_edge or stale_signal:
                    if trn.get("timeout_start_ts") is None:
                        trn["timeout_start_ts"] = now
                        trn["is_dimmed"] = True
                        for oid in occ_chk_ids:
                            el_o = elements.get(oid)
                            if el_o:
                                el_o._is_dimmed = True
                        cls._record_audit(
                            train_tracker, "COASTING", now,
                            signal_id=str(exp_sig_id or trn.get("current_signal_id") or ""),
                            train_key=tkey,
                            element_id=str(curr_chk_id or ""),
                            direction=trn.get("direction", ""),
                            reason_code=stale_reason or "COASTING",
                            summary=f"{tkey} dimming/coasting ({stale_reason})",
                        )
                    else:
                        if (now - trn["timeout_start_ts"]) >= eff_timeout_sec:
                            trains_to_delete.append((tkey, stale_reason or "TIMEOUT", str(exp_sig_id or "")))
                else:
                    if (trn.get("is_dimmed") or trn.get("timeout_start_ts") is not None) and (not at_edge or held_behind_lead):
                        trn["is_dimmed"] = False
                        trn["timeout_start_ts"] = None
                        for oid in occ_chk_ids:
                            el_o = elements.get(oid)
                            if el_o:
                                el_o._is_dimmed = False

        for tkey, exp_reason, exp_sid in trains_to_delete:
            deleted_trn = train_tracker.delete_train(tkey)
            if deleted_trn:
                cls._record_audit(
                    train_tracker, "EXPIRED", now,
                    signal_id=exp_sid or str(deleted_trn.get("current_signal_id") or ""),
                    train_key=tkey,
                    element_id=str(deleted_trn.get("current_element_id") or ""),
                    direction=deleted_trn.get("direction", ""),
                    reason_code=exp_reason,
                    summary=f"Expired {tkey} after coasting ({exp_reason})",
                )
                clear_ids = set(deleted_trn.get("_inferred_span_elements") or ())
                if deleted_trn.get("current_element_id"):
                    clear_ids.add(deleted_trn["current_element_id"])
                for cid in clear_ids:
                    el_c = elements.get(cid)
                    if el_c and not getattr(el_c, "_gap_inferred", False):
                        el_c._inferred_occupied = False
                        if hasattr(el_c, "_inferred_confirmed"):
                            el_c._inferred_confirmed = False
                        el_c._train_name = None
                        el_c._estimated_speed_mph = None
                        el_c._train_direction = None
                        el_c._is_dimmed = False
                        if getattr(train_tracker, "enable_why", False):
                            el_c._inference_why = f"Expired {tkey} ({exp_reason})"

        # Refresh concise parallel occupancy & idle explanations on track/turnout elements
        if getattr(train_tracker, "enable_why", False):
            for el in cls._cached_track_turnouts:
                if getattr(el, "_hw_occupied", False) and not getattr(el, "_inferred_occupied", False):
                    src = str(getattr(el, "_status_source", "") or "hw").upper()
                    el._inference_why = f"HW OCC ({src}) [parallel layer - not a signal train]"
                elif getattr(el, "_gap_inferred", False):
                    el._inference_why = "Middle-track gap inferred between 2 occupied blocks"
                elif getattr(el, "_green_path", False) and not getattr(el, "_inferred_occupied", False):
                    el._inference_why = f"ARMED green corridor ({getattr(el, '_green_path_dir', '') or '?'})"

        train_tracker.prune_inactive(active_occ_ids, now)
        return active_occ_ids
