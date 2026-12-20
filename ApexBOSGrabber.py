#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
# ApexBOSGrabber.py
#
# MIT License
#
# Copyright (c) 2026 AB
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
# ==============================================================================
"""
ApexBOSGrabber.py

ApexBOS High-Performance ITC Demodulator & Decoder

MIT License
Copyright (c) 2026 AB

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

Key Features:
- Native pi/4-DQPSK differential phase demodulation across 12 symbol sampling phases.
- Vectorized 1D convolution 64-bit unique word detector (forward & bit-reversed polarities).
- Viterbi K=7 rate-1/2 convolutional header decoder with 3-bit LFSR polynomial integrity check.
- High-speed header caching & guessing: caches valid headers and guesses common patterns with CRC verification.
- Block de-interleaving with shortened parity relocation supporting packets up to 350+ bytes.
- Reed-Solomon RS(16, 12) block forward error correction over GF(256) poly 0x11d with block-level syndrome fast-path and caching.
- Strict CRC-16/ARC (0xA001) frame verification across all packets.
- Real-time sliding window error rate statistics (60s rolling window) with instant reset on tuning changes (PPM, Gain, Bias-Tee).
- Full telemetry extraction: Beacons (0x02), Time (0x06), CNTL (0x05), WIU (0x33/0x34), and Class D (0x70).
- Multi-process pipelining with live I/Q sample throughput tracking and load-shedding protection.
- ZeroMQ PUB (MosFET b'I' binary frame + raw hex string + metadata JSON) and UDP datagram sockets.
- Dynamic on-the-fly tuning of PPM, Gain (dB or tenths), Bias-Tee, and active channels with automatic SDR retuning.
- Automatic SDR sample rate scaling (to integer multiples of 192k) when channel span requires wider bandwidth.
- Live colored ASCII terminal dashboard with real-time packet rates (PPM), sliding-window error rates, and telemetry.
"""

import argparse
import collections
import gc
import json
import math
import multiprocessing
import os
import queue
import re
import select
import signal
import socket
import struct
import subprocess
import shutil
import sys
import threading
import time
from datetime import datetime
from typing import Optional, Tuple, Dict, Any, List

# Ensure project modules can be imported
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Prevent BLAS/OpenMP thread oversubscription across multi-process demod workers
# so heavy NumPy operations never starve the OS compositor or input threads.
for _blas_env in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_blas_env, "1")

# ---------------------------------------------------------------------------
# Dependency Verification & Missing Package Detection
# ---------------------------------------------------------------------------
REQUIRED_PACKAGES = [
    ("numpy", "numpy", "High-performance array and DSP math"),
    ("zmq", "pyzmq", "ZeroMQ IPC message streaming"),
]

_MISSING_DEPENDENCIES = []
for _mod, _pkg, _desc in REQUIRED_PACKAGES:
    try:
        __import__(_mod)
    except ImportError:
        _MISSING_DEPENDENCIES.append((_pkg, _desc))


def check_required_dependencies(exit_on_failure: bool = True) -> List[str]:
    """
    Checks if all required external Python packages are installed.
    If any imports failed, prints installation commands and exits if exit_on_failure=True.
    Returns list of missing pip package names.
    """
    if _MISSING_DEPENDENCIES and exit_on_failure:
        py_cmd = sys.executable or "python"
        pip_pkgs = " ".join(p for p, _ in _MISSING_DEPENDENCIES)
        print("\n" + "=" * 76)
        print(" [!] ApexBOSGrabber: Missing Required Python Packages")
        print("=" * 76)
        print("The following package(s) must be installed to run ApexBOSGrabber:\n")
        for pkg, desc in _MISSING_DEPENDENCIES:
            print(f"  * {pkg:12s} - {desc}")
        print("\nPlease run the following command to install all missing packages:")
        print(f"    {py_cmd} -m pip install {pip_pkgs}\n")
        print("Or install individually:")
        for pkg, _ in _MISSING_DEPENDENCIES:
            print(f"    pip install {pkg}")
        print("=" * 76 + "\n")
        sys.exit(1)
    return [p for p, _ in _MISSING_DEPENDENCIES]


if _MISSING_DEPENDENCIES and __name__ == "__main__":
    check_required_dependencies(exit_on_failure=True)

try:
    import numpy as np
except ImportError:
    np = None

try:
    import zmq
except ImportError:
    zmq = None

from version import VERSION, __version__

# Python 3.6 - 3.9 compatibility
HAS_BIT_COUNT = hasattr(int, "bit_count")

# ---------------------------------------------------------------------------
# ANSI Terminal Colors & Styling
# ---------------------------------------------------------------------------
COLOR_RESET = "\033[0m"
COLOR_BOLD = "\033[1m"
COLOR_DIM = "\033[90m"
COLOR_RED = "\033[91m"
COLOR_GREEN = "\033[92m"
COLOR_YELLOW = "\033[93m"
COLOR_BLUE = "\033[94m"
COLOR_MAGENTA = "\033[95m"
COLOR_CYAN = "\033[96m"
COLOR_WHITE = "\033[97m"

# High-contrast background color styles for Total Demod Failure Rate
BG_FAIL_GREEN = "\033[48;5;28m"         # Vibrant green for failure rate < 15.0%
BG_FAIL_AMBER = "\033[48;5;214m"        # Amber for failure rate 15.1% - 45.0%
BG_FAIL_ORANGE = "\033[48;5;208m"       # Orange for failure rate 45.1% - 66.0%
BG_FAIL_DARK_ORANGE = "\033[48;5;166m"   # Dark orange for failure rate 66.1% - 98.0%
BG_FAIL_RED = "\033[48;5;196m"           # Red for high failure rate > 98.1%
BG_FAIL_GRAY = "\033[48;5;238m"          # Dark neutral gray when no sync signatures are detected

# Text contrast styles
FG_CONTRAST_BLACK = "\033[30m\033[1m"       # High contrast dark text on bright amber
FG_CONTRAST_DARK_GREEN = "\033[32m\033[1m"  # Dark green text for moderate failure rate band
FG_CONTRAST_WHITE = "\033[97m\033[1m"       # High contrast white text on colored backgrounds

class FailureRateStyle(tuple):
    """Encapsulates background color, status label, status color, and high-contrast foreground text style."""
    def __new__(cls, bg: str, tag: str, status_color: str, fg_contrast: str = FG_CONTRAST_WHITE):
        obj = super().__new__(cls, (bg, tag, status_color))
        obj.bg = bg
        obj.tag = tag
        obj.status_color = status_color
        obj.fg_contrast = fg_contrast
        return obj

    @property
    def fg(self):
        return self.fg_contrast

# 3-row half-block matrix digits for high-contrast, larger visibility on dashboard
LARGE_BLOCK_FONT_UNICODE = {
    "0": ["█▀█", "█ █", "▀▀▀"],
    "1": [" █ ", " █ ", " ▀ "],
    "2": ["▀▀█", "█▀▀", "▀▀▀"],
    "3": ["▀▀█", " ▀█", "▀▀▀"],
    "4": ["█ █", "▀▀█", "  ▀"],
    "5": ["█▀▀", " ▀█", "▀▀▀"],
    "6": ["█▀▀", "█▀█", "▀▀▀"],
    "7": ["▀▀█", "  █", "  ▀"],
    "8": ["█▀█", "█▀█", "▀▀▀"],
    "9": ["█▀█", " ▀█", "▀▀▀"],
    ".": [" ", " ", "█"],
    "-": ["   ", "▀▀▀", "   "],
    "%": ["▀ █", " █ ", "█ ▀"],
    " ": ["   ", "   ", "   "],
}

LARGE_BLOCK_FONT_ASCII = {
    "0": ["[#]", "| |", "[#]"],
    "1": [" # ", " # ", "###"],
    "2": ["##]", "[##", "###"],
    "3": ["##]", " -#", "##]"],
    "4": ["# #", "###", "  #"],
    "5": ["[##", "##]", "##]"],
    "6": ["[##", "[#]", "[#]"],
    "7": ["##]", "  #", "  #"],
    "8": ["[#]", "[#]", "[#]"],
    "9": ["[#]", "##]", "  #"],
    ".": [" ", " ", "."],
    "-": ["   ", "---", "   "],
    "%": ["o/ ", " / ", "/o "],
    " ": ["   ", "   ", "   "],
}


def get_large_block_font():
    """Returns Unicode block font if terminal encoding supports it, else ASCII fallback."""
    try:
        enc = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        "█▀".encode(enc)
        return LARGE_BLOCK_FONT_UNICODE
    except Exception:
        return LARGE_BLOCK_FONT_ASCII


def get_failure_rate_bg_and_tag(rate, use_256_color: bool = True):
    """
    Returns FailureRateStyle (bg_ansi, label_str, status_color, fg_contrast) depending on failure rate:
    - rate is None: Dark neutral gray background, bold white text (-- [NO SYNC])
    - rate < 15.0%: Green background, bold white text (<15%)
    - 15.0% < rate <= 45.0%: Amber background, dark green text (15.1% - 45%)
    - 45.0% < rate <= 66.0%: Orange background, bold white text (45.1% - 66%)
    - 66.0% < rate <= 98.0%: Dark orange background, bold white text (66.1% - 98%)
    - rate > 98.0%: Red background, bold white text (>98.1%)
    """
    if not use_256_color:
        # Standard 16-color SGR fallback for older Windows conhost / non-256color terminals
        if rate is None:
            return FailureRateStyle("\033[100m", "NO SYNC", COLOR_DIM, FG_CONTRAST_WHITE)
        elif rate <= 15.0:
            return FailureRateStyle("\033[42m", "OPTIMAL (<15%)", COLOR_GREEN, FG_CONTRAST_WHITE)
        elif rate <= 45.0:
            return FailureRateStyle("\033[43m", "MODERATE (15-45%)", "\033[32m", FG_CONTRAST_BLACK)
        elif rate <= 66.0:
            return FailureRateStyle("\033[43m", "ELEVATED (45-66%)", COLOR_YELLOW, FG_CONTRAST_BLACK)
        elif rate <= 98.0:
            return FailureRateStyle("\033[41m", "HIGH (66-98%)", COLOR_YELLOW, FG_CONTRAST_WHITE)
        else:
            return FailureRateStyle("\033[41m", "CRITICAL (>98.1%)", COLOR_RED, FG_CONTRAST_WHITE)
    if rate is None:
        return FailureRateStyle(BG_FAIL_GRAY, "NO SYNC", COLOR_DIM, FG_CONTRAST_WHITE)
    elif rate <= 15.0:
        return FailureRateStyle(BG_FAIL_GREEN, "OPTIMAL (<15%)", COLOR_GREEN, FG_CONTRAST_WHITE)
    elif rate <= 45.0:
        return FailureRateStyle(BG_FAIL_AMBER, "MODERATE (15-45%)", "\033[32m", FG_CONTRAST_DARK_GREEN)
    elif rate <= 66.0:
        return FailureRateStyle(BG_FAIL_ORANGE, "ELEVATED (45-66%)", COLOR_YELLOW, FG_CONTRAST_WHITE)
    elif rate <= 98.0:
        return FailureRateStyle(BG_FAIL_DARK_ORANGE, "HIGH (66-98%)", COLOR_YELLOW, FG_CONTRAST_WHITE)
    else:
        return FailureRateStyle(BG_FAIL_RED, "CRITICAL (>98.1%)", COLOR_RED, FG_CONTRAST_WHITE)

DEFAULT_SAMPLE_RATE = 192000
DEFAULT_CHUNK_SIZE = 148000  # I/Q samples
DEFAULT_CHROMA_IQ_PORT = 18099
DEFAULT_CHROMA_CTRL_PORT = 18098
CHROMA_WIDEBAND_RATE = 2304000  # 12 * 192 kS/s (covers full PTC Ch 97-176 cleanly)
RTLSDR_MAX_SAFE_SAMPLE_RATE = 2496000  # 13 * 192 kS/s (max reliable RTL2832U USB rate)
RSP_MIN_SAMPLE_RATE = 2112000  # 11 * 192 kS/s (safely above SDRplay 2.0 MS/s ADC floor)
PASSBAND_SAFE_HALF_RATIO = 0.44  # Keep monitored channels within +/-44% of Nyquist (anti-alias guard)
SLIDING_WINDOW_SECONDS = 60.0
SHORT_SLIDING_WINDOW_SECONDS = 5.0

# ---------------------------------------------------------------------------
# Protocol Constants & Bit Patterns
# ---------------------------------------------------------------------------
# 64-bit ITC unique word ("f337eeb637660672" MSB-first per nibble)
PTC_SYNC_BIT_STRING = "1111001100110111111011101011011000110111011001100000011001110010"
SYNC_WORD_LEN_BITS = 64
SYNC_WORD_INT64 = int(PTC_SYNC_BIT_STRING, 2)
SYNC_WORD_REV_INT64 = int(PTC_SYNC_BIT_STRING[::-1], 2)

# Pre-computed bipolar unique word vectors for vectorized cross-correlation
UW_FWD_BIPOLAR = np.array([1.0 if c == "1" else -1.0 for c in PTC_SYNC_BIT_STRING], dtype=np.float32)
UW_REV_BIPOLAR = np.array([1.0 if c == "1" else -1.0 for c in PTC_SYNC_BIT_STRING[::-1]], dtype=np.float32)

# Pre-computed ideal differential phase angles for the 32-symbol unique word
_SYNC_BITS_FWD = [int(c) for c in PTC_SYNC_BIT_STRING]
_SYNC_BITS_REV = [int(c) for c in PTC_SYNC_BIT_STRING[::-1]]
_IDEAL_DIBIT_ANGLES = {
    (0, 0): -math.pi / 4.0,       # -45 deg (fourth quadrant: imag <= 0, real >= 0)
    (1, 0): +math.pi / 4.0,       # +45 deg (first quadrant: imag > 0, real >= 0)
    (1, 1): +3.0 * math.pi / 4.0, # +135 deg (second quadrant: imag > 0, real < 0)
    (0, 1): -3.0 * math.pi / 4.0, # -135 deg (third quadrant: imag <= 0, real < 0)
}
SYNC_IDEAL_DIFF_ANGLES_FWD = np.array(
    [_IDEAL_DIBIT_ANGLES[(_SYNC_BITS_FWD[k], _SYNC_BITS_FWD[k + 1])] for k in range(0, 64, 2)],
    dtype=np.float32,
)
SYNC_IDEAL_DIFF_ANGLES_REV = np.array(
    [_IDEAL_DIBIT_ANGLES[(_SYNC_BITS_REV[k], _SYNC_BITS_REV[k + 1])] for k in range(0, 64, 2)],
    dtype=np.float32,
)


def estimate_sync_frequency_offset(diff_symbols_32: np.ndarray, baud_rate: float = 16000.0) -> Tuple[float, float, bool]:
    """
    Data-aided frequency offset and residual phase error estimator based on the 32-symbol unique word.
    Uses differential phase error variance to automatically resolve forward vs. reversed sync polarity.
    Returns:
    - delta_f_hz: Estimated carrier frequency offset in Hertz
    - mean_phase_error_rad: Mean phase rotation per symbol in radians
    - is_reversed_polarity: True if sync hit matched reversed bit pattern
    """
    if len(diff_symbols_32) < 32:
        return 0.0, 0.0, False

    d32 = diff_symbols_32[:32]
    pe_fwd = np.angle(d32 * np.exp(-1j * SYNC_IDEAL_DIFF_ANGLES_FWD))
    pe_rev = np.angle(d32 * np.exp(-1j * SYNC_IDEAL_DIFF_ANGLES_REV))

    var_fwd = float(np.var(pe_fwd))
    var_rev = float(np.var(pe_rev))

    if var_fwd <= var_rev:
        mean_err = float(np.mean(pe_fwd))
        is_rev = False
    else:
        mean_err = float(np.mean(pe_rev))
        is_rev = True

    Ts = 1.0 / max(1.0, float(baud_rate))
    delta_f = -mean_err / (2.0 * math.pi * Ts)
    return float(delta_f), float(mean_err), is_rev

# Header Convolutional Code: K=7, Rate 1/2
CONVOLUTIONAL_POLY_0 = 0x6D  # Tap mask A
CONVOLUTIONAL_POLY_1 = 0x4F  # Tap mask B

# ---------------------------------------------------------------------------
# Galois Field GF(2^8) & Reed-Solomon Tables
# ---------------------------------------------------------------------------
GALOIS_FIELD_EXP = [0] * 512
GALOIS_FIELD_LOG = [0] * 256
_lfsr_val = 1
for _idx in range(255):
    GALOIS_FIELD_EXP[_idx] = _lfsr_val
    GALOIS_FIELD_LOG[_lfsr_val] = _idx
    _lfsr_val <<= 1
    if _lfsr_val & 0x100:
        _lfsr_val ^= 0x11D
for _idx in range(255, 512):
    GALOIS_FIELD_EXP[_idx] = GALOIS_FIELD_EXP[_idx - 255]


def gf_mult(val_a: int, val_b: int) -> int:
    """Multiplication in GF(2^8)."""
    if not val_a or not val_b:
        return 0
    return GALOIS_FIELD_EXP[GALOIS_FIELD_LOG[val_a] + GALOIS_FIELD_LOG[val_b]]


def gf_inverse(val: int) -> int:
    """Multiplicative inverse in GF(2^8)."""
    return GALOIS_FIELD_EXP[255 - GALOIS_FIELD_LOG[val]]


# ---------------------------------------------------------------------------
# Frequency Calculations
# ---------------------------------------------------------------------------
def itc_channel_frequency(channel_num: int) -> int:
    """ITC frequency formula: 217 587 500 + (channel# * 25 000)."""
    return 217587500 + int(channel_num) * 25000


def avoid_channel_center_dc_offset(
    center_freq: int,
    channel_freqs,
    channel_spacing_hz: int = 25000,
    grid_base_hz: Optional[int] = None,
) -> int:
    """
    Ensures the SDR center frequency never lands on (or right near) a channel center,
    preventing zero-IF RTL-SDR DC spikes from sitting inside a monitored channel passband.

    When `center_freq` falls within ~45% of a channel half-width of any monitored channel
    (or any channel center on `grid_base_hz + k * channel_spacing_hz` when `grid_base_hz`
    is provided), offsets it onto the nearest channel boundary (+/- half channel spacing)
    that maximizes clearance from all monitored channels while keeping them balanced.
    """
    cf = int(round(center_freq))
    freqs = sorted({int(round(f)) for f in (channel_freqs or [])})

    step_hz = max(1000, int(channel_spacing_hz))
    if len(freqs) >= 2:
        min_adj = min(b - a for a, b in zip(freqs, freqs[1:]))
        if 1000 <= min_adj < step_hz:
            step_hz = int(min_adj)

    half_ch = max(1, step_hz // 2)
    guard_hz = max(1000, int(round(half_ch * 0.45)))

    min_dist_mon = min((abs(cf - f) for f in freqs), default=step_hz)
    grid_dist = step_hz
    if grid_base_hz is not None:
        rem = (cf - int(grid_base_hz)) % step_hz
        grid_dist = min(rem, step_hz - rem)

    if min(min_dist_mon, grid_dist) >= guard_hz:
        return cf

    if min_dist_mon < guard_hz and freqs:
        f_near = min(freqs, key=lambda f: abs(cf - f))
    elif grid_base_hz is not None:
        f_near = int(grid_base_hz) + int(round((cf - int(grid_base_hz)) / float(step_hz))) * step_hz
    else:
        f_near = cf

    cand_hi = int(f_near + half_ch)
    cand_lo = int(f_near - half_ch)

    def _score(cand: int):
        mon_clear = min((abs(cand - f) for f in freqs), default=half_ch)
        if grid_base_hz is not None:
            g_rem = (cand - int(grid_base_hz)) % step_hz
            g_clear = min(g_rem, step_hz - g_rem)
            eff_clear = min(mon_clear, g_clear)
        else:
            eff_clear = mon_clear
        max_span_dev = max((abs(cand - f) for f in freqs), default=0)
        return (eff_clear, mon_clear, -max_span_dev, 1 if cand == cand_hi else 0)

    return cand_hi if _score(cand_hi) >= _score(cand_lo) else cand_lo


def calculate_optimal_center_freq(channel_list, max_bandwidth: int = DEFAULT_SAMPLE_RATE) -> int:
    """
    Calculates center frequency for the channel list.
    If the channel span is within bandwidth, centers at the midpoint of all channels.
    If the channel span exceeds bandwidth, centers on the primary downlink cluster (<= 136).
    Never places the SDR center frequency in the middle of a 25 kHz PTC channel (offsets
    to the channel boundary to keep zero-IF RTL-SDR DC spurs out of active channels).
    """
    if not channel_list:
        return avoid_channel_center_dc_offset(
            itc_channel_frequency(101), [itc_channel_frequency(101)], channel_spacing_hz=25000, grid_base_hz=217587500
        )
    sorted_ch = sorted(channel_list)
    freqs = [itc_channel_frequency(ch) for ch in sorted_ch]
    span = max(freqs) - min(freqs)
    if span <= max_bandwidth:
        raw_cf = int(round((min(freqs) + max(freqs)) / 2.0))
        return avoid_channel_center_dc_offset(raw_cf, freqs, channel_spacing_hz=25000, grid_base_hz=217587500)

    base_chans = [ch for ch in sorted_ch if ch <= 136]
    if base_chans:
        base_freqs = [itc_channel_frequency(ch) for ch in base_chans]
        cluster = [f for f in base_freqs if f - min(base_freqs) <= max_bandwidth - 25000]
        if cluster:
            raw_cf = int(round((min(cluster) + max(cluster)) / 2.0))
            return avoid_channel_center_dc_offset(raw_cf, cluster, channel_spacing_hz=25000, grid_base_hz=217587500)

    cluster = [f for f in freqs if f - min(freqs) <= max_bandwidth - 25000]
    raw_cf = int(round((min(cluster) + max(cluster)) / 2.0))
    return avoid_channel_center_dc_offset(raw_cf, cluster, channel_spacing_hz=25000, grid_base_hz=217587500)


def channels_fit_in_passband(
    channel_list,
    center_freq: int,
    sample_rate: int,
    half_ratio: float = PASSBAND_SAFE_HALF_RATIO,
) -> bool:
    """
    Returns True if every channel in channel_list sits comfortably inside
    [center_freq - sample_rate * half_ratio, center_freq + sample_rate * half_ratio]
    with anti-aliasing edge margin.
    """
    if not channel_list:
        return True
    if not sample_rate or int(sample_rate) <= 0:
        return False
    half_safe = int(float(sample_rate) * float(half_ratio))
    cf = int(center_freq)
    return all(abs(itc_channel_frequency(ch) - cf) <= half_safe for ch in channel_list)


def calculate_required_sample_rate(
    channel_list,
    base_rate: int,
    stream_kind: str = "rtlsdr",
    is_sdrplay: bool = False,
    wideband_active: bool = False,
) -> int:
    """
    Computes the absolute minimum 192 kS/s-aligned SDR sample rate that fits all channels
    in channel_list inside +/-44% of Nyquist around the optimal DC-offset-safe center frequency.
    """
    sk = str(stream_kind or "rtlsdr").strip().lower()
    if is_sdrplay or sk == "rsptcp":
        min_hw = RSP_MIN_SAMPLE_RATE
        max_hw = 3840000  # 20 * 192 kS/s
    elif sk in ("pipe", "tcp", "rtlsdr"):
        min_hw = 960000
        max_hw = RTLSDR_MAX_SAFE_SAMPLE_RATE
    elif sk == "soapy":
        min_hw = 960000
        max_hw = 3840000
    else:
        min_hw = DEFAULT_SAMPLE_RATE
        max_hw = max(int(base_rate or DEFAULT_SAMPLE_RATE), RTLSDR_MAX_SAFE_SAMPLE_RATE)

    base_r = max(DEFAULT_SAMPLE_RATE, int(base_rate or DEFAULT_SAMPLE_RATE))
    floor_rate = max(base_r, min_hw)
    if wideband_active:
        floor_rate = max(floor_rate, int(CHROMA_WIDEBAND_RATE))
    if floor_rate % 192000 != 0:
        floor_rate = int(math.ceil(floor_rate / 192000.0) * 192000)

    if not channel_list:
        return min(floor_rate, max_hw)

    if sk == "stdin":
        freqs = [itc_channel_frequency(c) for c in channel_list]
        span = max(freqs) - min(freqs)
        if span + 50000 > base_r:
            needed = int(math.ceil((span + 50000) / 192000.0) * 192000)
        else:
            needed = base_r
        if wideband_active:
            needed = max(needed, int(CHROMA_WIDEBAND_RATE))
        return needed

    cand = min(floor_rate, max_hw)
    while cand < max_hw:
        opt_cf = calculate_optimal_center_freq(channel_list, max_bandwidth=cand)
        if channels_fit_in_passband(channel_list, opt_cf, cand):
            return cand
        cand += 192000
    return max_hw


def _parse_channel_token(raw_token) -> Tuple[Optional[int], bool]:
    """Parses a channel token such as '141', '141.', '133l', or '102p' into (channel_int, is_locked)."""
    if raw_token is None or isinstance(raw_token, bool):
        return None, False
    s = str(raw_token).strip()
    if not s:
        return None, False
    m = re.match(r"^(\d+)\s*([lpLP\.]+)?$", s)
    if m:
        return int(m.group(1)), bool(m.group(2))
    digits = re.sub(r"[^\d]", "", s)
    if digits:
        has_lock = bool(re.search(r"[lpLP\.]+$", s))
        return int(digits), has_lock
    return None, False


def load_channel_selection(arg_channels=None, json_path=None, return_locked=False):
    """
    Loads active channels from CLI argument, JSON file, or workspace default.
    Supports suffix 'l', 'p', or '.' to lock channels in (e.g. '102.', '102l', '102p').
    Returns sorted channel list, or (sorted_channel_list, set_of_locked_channels) if return_locked=True.
    """
    channel_set = set()
    locked_set = set()
    if arg_channels:
        raw_items = (
            list(arg_channels)
            if isinstance(arg_channels, (list, tuple, set))
            else str(arg_channels).split(",")
        )
        for item in raw_items:
            item = str(item).strip()
            if not item:
                continue
            if "-" in item:
                parts = item.split("-", 1)
                s_str, e_str = parts[0].strip(), parts[1].strip()
                m_s = re.match(r"^(\d+)\s*([lpLP\.]+)?$", s_str)
                m_e = re.match(r"^(\d+)\s*([lpLP\.]+)?$", e_str)
                if m_s and m_e:
                    s_ch, e_ch = int(m_s.group(1)), int(m_e.group(1))
                    is_lock = bool(m_s.group(2) or m_e.group(2))
                    rng = list(range(min(s_ch, e_ch), max(s_ch, e_ch) + 1))
                    channel_set.update(rng)
                    if is_lock:
                        locked_set.update(rng)
            else:
                ch, is_lock = _parse_channel_token(item)
                if ch is not None:
                    channel_set.add(ch)
                    if is_lock:
                        locked_set.add(ch)
        sorted_ch = sorted(channel_set)
        return (sorted_ch, locked_set) if return_locked else sorted_ch

    target_json = json_path or os.path.join(PROJECT_ROOT, "channels.json")
    if os.path.exists(target_json):
        try:
            with open(target_json, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                for entry in cfg.get("channels", []):
                    if "channel" in entry:
                        ch, tok_lock = _parse_channel_token(entry["channel"])
                        if ch is not None:
                            channel_set.add(ch)
                            if tok_lock or entry.get("locked") or entry.get("permanent"):
                                locked_set.add(ch)
            if channel_set:
                sorted_ch = sorted(channel_set)
                return (sorted_ch, locked_set) if return_locked else sorted_ch
        except Exception:
            pass

    default_chans = [101, 102, 107, 108, 113, 114, 125, 126]
    return (default_chans, locked_set) if return_locked else default_chans


def distribute_channels_across_workers(channel_list, worker_count: int):
    """Distributes channels evenly across worker processes."""
    if worker_count <= 0:
        return []
    sorted_unique = sorted(set(channel_list))
    buckets = [[] for _ in range(worker_count)]
    for idx, ch in enumerate(sorted_unique):
        buckets[idx % worker_count].append(ch)
    return buckets


# ---------------------------------------------------------------------------
# Baseband Decimator & Continuous Channelizer
# ---------------------------------------------------------------------------
class WindowedSincFilter:
    """Windowed-sinc FIR low-pass filter and integer decimator."""
    def __init__(self, decimation_factor: int, normalized_cutoff: float, tap_count: int):
        self.factor = max(1, decimation_factor)
        taps = tap_count if tap_count % 2 != 0 else tap_count + 1
        half_m = (taps - 1) / 2.0
        h_vals = []
        for i in range(taps):
            t = i - half_m
            sinc = 2.0 * normalized_cutoff if t == 0 else math.sin(2.0 * math.pi * normalized_cutoff * t) / (math.pi * t)
            hann = 0.5 - 0.5 * math.cos(2.0 * math.pi * i / (taps - 1))
            h_vals.append(sinc * hann)
        sum_h = sum(h_vals)
        self.taps = np.array([x / sum_h for x in h_vals], dtype=np.float32)
        self.tail = np.zeros(0, dtype=np.complex64)

    def reset(self):
        self.tail = np.zeros(0, dtype=np.complex64)

    def process(self, complex_in: np.ndarray) -> np.ndarray:
        if len(self.tail) > 0:
            full_in = np.concatenate([self.tail, complex_in])
        else:
            full_in = complex_in
        if len(full_in) < len(self.taps):
            self.tail = full_in
            return np.zeros(0, dtype=np.complex64)
        self.tail = full_in[-(len(self.taps) - 1):]
        filtered = np.convolve(full_in, self.taps[::-1], mode="valid")
        if self.factor > 1:
            return filtered[::self.factor]
        return filtered


class ContinuousChannelizer:
    """
    Channelizer maintaining continuous local oscillator phase and filter state across consecutive sample chunks.
    Maintains per-channel decimation filters to avoid state collision across channels.
    Decimates wideband SDR input down to 192 kS/s (Full-Rate) and 96 kS/s (Half-Rate).
    """
    def __init__(self, input_rate: int = DEFAULT_SAMPLE_RATE):
        self.input_rate = input_rate
        self.phase_accumulators = {}
        self.dec_fr = self.input_rate // 192000 if self.input_rate >= 192000 else 1
        self.decimators_fr = {}
        self.decimators_hr = {}

    def _get_decimators(self, target_ch: int):
        if target_ch not in self.decimators_fr:
            self.decimators_fr[target_ch] = WindowedSincFilter(
                self.dec_fr, 0.45 * 192000.0 / self.input_rate, 16 * self.dec_fr + 1
            )
            self.decimators_hr[target_ch] = WindowedSincFilter(
                2, 0.45 * 96000.0 / 192000.0, 33
            )
        return self.decimators_fr[target_ch], self.decimators_hr[target_ch]

    def reset(self):
        self.phase_accumulators.clear()
        self.decimators_fr.clear()
        self.decimators_hr.clear()

    def channelize(
        self,
        raw_iq_bytes: bytes,
        center_hz: int,
        target_ch: int,
        ch_freq_offset_hz: float = 0.0,
        sample_format: str = "u8",
    ):
        """
        Mixes raw I/Q bytes to channel baseband with optional per-channel frequency offset compensation.
        Supports both 8-bit unsigned RTL-SDR ('u8') and 16-bit signed CS16 ('s16', e.g. SDRplay RSP1B / SoapySDR)
        with zero overhead on the default 'u8' path.
        Produces:
        - y_fr: 192,000 S/s baseband (sps = 12 for Full-Rate 16 kbaud)
        - y_hr: 96,000 S/s baseband (sps = 12 for Half-Rate 8 kbaud)
        """
        if sample_format == "s16":
            arr = np.frombuffer(raw_iq_bytes, dtype="<i2").astype(np.float32) * (127.5 / 32768.0)
        else:
            arr = np.frombuffer(raw_iq_bytes, dtype=np.uint8).astype(np.float32) - 127.5
        n_samples = len(arr) // 2
        iq = arr[0::2] + 1j * arr[1::2]

        freq_offset = float(itc_channel_frequency(target_ch) + ch_freq_offset_hz - center_hz)
        phase0 = self.phase_accumulators.get(target_ch, 0.0)
        dt = 1.0 / self.input_rate
        indices = np.arange(n_samples)
        lo_mixing_table = np.exp(-2j * np.pi * (phase0 + freq_offset * indices * dt))
        next_phase = (phase0 + freq_offset * n_samples * dt) % 1.0
        self.phase_accumulators[target_ch] = float(next_phase)

        mixed = iq * lo_mixing_table
        dec_fr, dec_hr = self._get_decimators(target_ch)
        y_fr = dec_fr.process(mixed)
        y_hr = dec_hr.process(y_fr) if len(y_fr) > 33 else np.zeros(0, dtype=np.complex64)
        return y_fr, y_hr


# ---------------------------------------------------------------------------
# Power & RSSI Measurements
# ---------------------------------------------------------------------------
def compute_signal_power_dbfs(raw_or_complex, sample_format: str = "u8") -> float:
    """Calculates RMS signal power in dBFS (supports 'u8' RTL-SDR and 's16' CS16 SDRplay/SoapySDR)."""
    if isinstance(raw_or_complex, (bytes, bytearray)):
        if sample_format == "s16":
            arr = np.frombuffer(raw_or_complex, dtype="<i2").astype(np.float32) * (127.5 / 32768.0)
        else:
            arr = np.frombuffer(raw_or_complex, dtype=np.uint8).astype(np.float32) - 127.5
        if len(arr) < 2:
            return -100.0
        p_mean = np.mean(arr[0::2] ** 2 + arr[1::2] ** 2)
    elif isinstance(raw_or_complex, np.ndarray):
        if len(raw_or_complex) == 0:
            return -100.0
        p_mean = np.mean(np.abs(raw_or_complex) ** 2)
    else:
        return -100.0

    if p_mean <= 1e-12:
        return -100.0
    return float(10.0 * math.log10(p_mean / (127.5 * 127.5)))


# ---------------------------------------------------------------------------
# Native PHY: pi/4-DQPSK Demodulator & Sync Correlator
# ---------------------------------------------------------------------------
def demodulate_pi4_dqpsk(
    baseband_samples: np.ndarray,
    samples_per_symbol: int,
    sampling_phase: int,
    freq_offset_hz: float = 0.0,
    baud_rate: float = 16000.0,
    return_diff: bool = False,
):
    """
    Differential pi/4-DQPSK demodulator.
    diff = conj(sub[1:]) * sub[:-1]
    b0 = (diff.imag > 0.0)
    b1 = (diff.real < 0.0)
    If freq_offset_hz is specified, de-rotates diff by the expected phase error per symbol.
    If return_diff is True, returns (bit_stream, diff). Otherwise returns bit_stream.
    """
    sub = baseband_samples[sampling_phase::samples_per_symbol]
    if len(sub) < 2:
        empty = np.zeros(0, dtype=np.uint8)
        return (empty, np.zeros(0, dtype=np.complex64)) if return_diff else empty

    diff = np.conj(sub[1:]) * sub[:-1]
    if freq_offset_hz != 0.0:
        Ts = 1.0 / max(1.0, float(baud_rate))
        phase_bias = -2.0 * math.pi * float(freq_offset_hz) * Ts
        diff = diff * np.exp(-1j * phase_bias)

    dibit_b0 = (diff.imag > 0.0).astype(np.uint8)
    dibit_b1 = (diff.real < 0.0).astype(np.uint8)

    bit_stream = np.empty(len(dibit_b0) * 2, dtype=np.uint8)
    bit_stream[0::2] = dibit_b0
    bit_stream[1::2] = dibit_b1
    return (bit_stream, diff) if return_diff else bit_stream


def locate_unique_word_hits(bit_array: np.ndarray, max_hamming_errors: int = 8):
    """
    Slides 64-bit unique word over the bitstream using vectorized NumPy convolution.
    Tests both forward and bit-reversed polarities with Hamming distance <= max_hamming_errors.
    """
    num_bits = len(bit_array)
    if num_bits < SYNC_WORD_LEN_BITS:
        return []

    bipolar = np.where(bit_array > 0, 1.0, -1.0).astype(np.float32)
    corr_fwd = np.convolve(bipolar, UW_FWD_BIPOLAR[::-1], mode="valid")
    corr_rev = np.convolve(bipolar, UW_REV_BIPOLAR[::-1], mode="valid")

    err_fwd = np.round((64.0 - corr_fwd) * 0.5).astype(np.int32)
    err_rev = np.round((64.0 - corr_rev) * 0.5).astype(np.int32)
    best_err = np.minimum(err_fwd, err_rev)

    hit_indices = np.where(best_err <= max_hamming_errors)[0]
    hits = []
    last_pos = -100
    for p in hit_indices:
        p_int = int(p)
        if p_int - last_pos >= SYNC_WORD_LEN_BITS:
            hits.append((p_int, int(best_err[p_int])))
            last_pos = p_int

    return hits


def pack_bit_sequence_msb(bit_array: np.ndarray, start_pos: int, bit_count: int) -> bytes:
    """Packs bit array MSB-first into bytes."""
    end_pos = min(len(bit_array), start_pos + bit_count)
    selected = bit_array[start_pos:end_pos]
    full_bytes = len(selected) // 8
    out = bytearray(full_bytes + (1 if len(selected) % 8 else 0))

    for i in range(full_bytes):
        chunk = selected[i * 8:(i + 1) * 8]
        val = 0
        for b in chunk:
            val = (val << 1) | int(b)
        out[i] = val

    rem = len(selected) % 8
    if rem > 0:
        val = 0
        for b in selected[full_bytes * 8:]:
            val = (val << 1) | int(b)
        out[full_bytes] = val << (8 - rem)

    return bytes(out)


# ---------------------------------------------------------------------------
# FEC: Viterbi K=7 Rate-1/2 Header Decoder with Caching & Guessing
# ---------------------------------------------------------------------------
# Fast lookaside caches for confirmed valid headers
VITERBI_HEADER_CACHE = {}   # raw 6 bytes -> (is_valid, length, mode, type)
KNOWN_VALID_HEADERS = {}    # int48 -> (is_valid, length, mode, type)


def register_confirmed_header(header_bytes_6: bytes, decoded_tuple: tuple):
    """Caches confirmed valid header to optimize future lookups."""
    if len(header_bytes_6) >= 6:
        raw_hdr = bytes(header_bytes_6[:6])
        if len(VITERBI_HEADER_CACHE) < 4096:
            VITERBI_HEADER_CACHE[raw_hdr] = decoded_tuple
        raw_int = int.from_bytes(raw_hdr, "big")
        if len(KNOWN_VALID_HEADERS) < 256:
            KNOWN_VALID_HEADERS[raw_int] = decoded_tuple


def viterbi_trellis_decode_candidates(coded_bits_48: list, max_candidates: int = 8) -> list:
    """
    List-Viterbi decoder returning candidate information bit sequences (up to max_candidates),
    ordered by path metric cost (lowest cost first).
    Enables recovering valid headers when open-ended trellis states have near-tie metrics.
    """
    inf = 1 << 20
    path_metrics = [0] + [inf] * 63
    predecessors = [[-1] * 64 for _ in range(24)]

    for t in range(24):
        r0 = coded_bits_48[2 * t]
        r1 = coded_bits_48[2 * t + 1]
        new_path_metrics = [inf] * 64

        for st in range(64):
            if path_metrics[st] >= inf:
                continue
            for u in (0, 1):
                idx = (st << 1) | u
                ns = idx & 0x3F
                bm = ((bin(idx & CONVOLUTIONAL_POLY_0).count("1") % 2) ^ r0) + \
                     ((bin(idx & CONVOLUTIONAL_POLY_1).count("1") % 2) ^ r1)
                cost = path_metrics[st] + bm
                if cost < new_path_metrics[ns]:
                    new_path_metrics[ns] = cost
                    predecessors[t][ns] = st

        path_metrics = new_path_metrics

    sorted_states = sorted(range(64), key=lambda s: path_metrics[s])
    min_cost = path_metrics[sorted_states[0]]
    if min_cost >= inf:
        return []

    candidates = []
    for st in sorted_states[:max_candidates]:
        if path_metrics[st] > min_cost + 4:
            break
        out_bits = [0] * 24
        curr_st = st
        for t in range(23, -1, -1):
            out_bits[t] = curr_st & 1
            curr_st = predecessors[t][curr_st]
        candidates.append((out_bits, path_metrics[st]))

    return candidates


def viterbi_trellis_decode(coded_bits_48: list) -> list:
    """
    Viterbi decoder for 48 coded bits -> 24 information bits (K=7, rate 1/2).
    Generators: CONVOLUTIONAL_POLY_0 = 0x6D, CONVOLUTIONAL_POLY_1 = 0x4F.
    Returns the minimum metric path bits.
    """
    candidates = viterbi_trellis_decode_candidates(coded_bits_48, max_candidates=1)
    return candidates[0][0] if candidates else [0] * 24


def viterbi_decode_header_candidates(encoded_header_bytes: bytes, max_candidates: int = 8) -> list:
    """
    Decodes the 6 header bytes following the 64-bit unique word.
    Uses List-Viterbi trellis exploration and returns all candidate header tuples
    (is_valid, length, mode, type) that pass the 3-bit LFSR polynomial integrity check.
    """
    if len(encoded_header_bytes) < 6:
        return []

    raw_hdr = bytes(encoded_header_bytes[:6])
    cached = VITERBI_HEADER_CACHE.get(raw_hdr)
    if cached is not None:
        return [cached]

    # Fast guess lookup against known valid headers with Hamming distance <= 3
    raw_int = int.from_bytes(raw_hdr, "big")
    if HAS_BIT_COUNT:
        for known_int, decoded_tuple in KNOWN_VALID_HEADERS.items():
            if (raw_int ^ known_int).bit_count() <= 3:
                VITERBI_HEADER_CACHE[raw_hdr] = decoded_tuple
                return [decoded_tuple]
    else:
        for known_int, decoded_tuple in KNOWN_VALID_HEADERS.items():
            if bin(raw_int ^ known_int).count("1") <= 3:
                VITERBI_HEADER_CACHE[raw_hdr] = decoded_tuple
                return [decoded_tuple]

    # Full trellis decode with multi-candidate traceback
    coded_bits = []
    for k in range(48):
        byte_val = encoded_header_bytes[k >> 3]
        coded_bits.append((byte_val >> (7 - (k & 7))) & 1)

    candidates = viterbi_trellis_decode_candidates(coded_bits, max_candidates=max_candidates)
    valid_candidates = []

    for info_bits, cost in candidates:
        v_word = 0
        for b in info_bits:
            v_word = (v_word << 1) | b

        # 3-bit LFSR check: reduce bits 23..3 with poly 0x0B
        v_lfsr = v_word
        for bit_pos in range(23, 2, -1):
            if (v_lfsr >> bit_pos) & 1:
                v_lfsr ^= 0x0B << (bit_pos - 3)
        check_ok = (v_lfsr & 7) == 0
        if not check_ok:
            continue

        pkt_length = (v_word >> 15) & 0x1FF
        pkt_mode = (v_word >> 11) & 0xF
        pkt_type = (v_word >> 3) & 0xFF

        type_valid = (pkt_type != 0)
        is_valid = type_valid and (0 < pkt_length <= 511) and (0 <= pkt_mode <= 7)

        if is_valid:
            res = (True, pkt_length, pkt_mode, pkt_type)
            valid_candidates.append(res)

    if valid_candidates:
        best_res = valid_candidates[0]
        if len(VITERBI_HEADER_CACHE) < 4096:
            VITERBI_HEADER_CACHE[raw_hdr] = best_res
        if len(KNOWN_VALID_HEADERS) < 256:
            KNOWN_VALID_HEADERS[raw_int] = best_res

    return valid_candidates


def viterbi_decode_header(encoded_header_bytes: bytes):
    """
    Decodes the 6 header bytes following the 64-bit unique word.
    Optimized with fast lookups against known valid cached headers and List-Viterbi.
    Supports packets up to 350+ bytes (0 < pkt_length <= 511).
    Returns (is_valid, length, mode, type).
    """
    candidates = viterbi_decode_header_candidates(encoded_header_bytes, max_candidates=8)
    return candidates[0] if candidates else (False, 0, 0, 0)


# ---------------------------------------------------------------------------
# FEC: Reed-Solomon RS(16, 12) & CRC-16/ARC
# ---------------------------------------------------------------------------
RS_BLOCK_CACHE = {}  # 16-byte bytes -> (corrected_block, err_count)


def reed_solomon_block_decode(block_16):
    """
    Decodes one 16-byte block under shortened RS(16, 12) over GF(256) poly 0x11d.
    Uses syndrome check fast-path and LRU block cache for repetitive payloads/padding.
    Returns (corrected_bytes_16, error_count) or (original, -1) on uncorrectable.
    """
    r_bytes = list(block_16)
    nroots = 4

    # Calculate syndromes S_0 .. S_3
    syndromes = [0] * nroots
    has_errors = False
    for i in range(nroots):
        alpha_i = GALOIS_FIELD_EXP[i]
        acc = 0
        for b in r_bytes:
            acc = b ^ gf_mult(acc, alpha_i)
        syndromes[i] = acc
        if acc != 0:
            has_errors = True

    if not has_errors:
        return r_bytes, 0

    block_key = bytes(block_16)
    cached = RS_BLOCK_CACHE.get(block_key)
    if cached is not None:
        return list(cached[0]), cached[1]

    # Berlekamp-Massey algorithm
    C_poly = [0] * (nroots + 1)
    B_poly = [0] * (nroots + 1)
    C_poly[0] = 1
    B_poly[0] = 1
    L_deg = 0
    m_shift = 1
    b_val = 1

    for n_step in range(nroots):
        d_val = syndromes[n_step]
        for i in range(1, L_deg + 1):
            d_val ^= gf_mult(C_poly[i], syndromes[n_step - i])

        if d_val == 0:
            m_shift += 1
        else:
            T_poly = list(C_poly)
            mult_factor = gf_mult(d_val, gf_inverse(b_val))
            for i in range(nroots + 1 - m_shift):
                if B_poly[i]:
                    C_poly[i + m_shift] ^= gf_mult(mult_factor, B_poly[i])

            if 2 * L_deg <= n_step:
                L_deg = n_step + 1 - L_deg
                B_poly = T_poly
                b_val = d_val
                m_shift = 1
            else:
                m_shift += 1

    if L_deg <= 0 or L_deg > 2:
        return r_bytes, -1

    # Chien search
    errpos = []
    n_len = 16
    for i in range(n_len):
        li = n_len - 1 - i
        acc = 0
        for j in range(L_deg + 1):
            acc ^= gf_mult(C_poly[j], GALOIS_FIELD_EXP[((255 - li) * j) % 255])
        if acc == 0:
            errpos.append(i)

    if len(errpos) != L_deg:
        return r_bytes, -1

    # Forney formula
    omega = [0] * nroots
    for i in range(nroots):
        acc = 0
        for j in range(min(i, L_deg) + 1):
            acc ^= gf_mult(C_poly[j], syndromes[i - j])
        omega[i] = acc

    for k in range(len(errpos)):
        pos = errpos[k]
        li = n_len - 1 - pos
        x_inv = GALOIS_FIELD_EXP[(255 - li) % 255]
        numerator = 0
        for i in range(nroots):
            numerator ^= gf_mult(omega[i], GALOIS_FIELD_EXP[(i * GALOIS_FIELD_LOG[x_inv]) % 255])
        denominator = 0
        for j in range(1, L_deg + 1):
            if j & 1:
                denominator ^= gf_mult(C_poly[j], GALOIS_FIELD_EXP[((j - 1) * GALOIS_FIELD_LOG[x_inv]) % 255])
        if denominator:
            r_bytes[pos] ^= gf_mult(gf_mult(GALOIS_FIELD_EXP[li], numerator), gf_inverse(denominator))

    # Verify that all 4 syndromes of corrected block are strictly 0 (prevents false corrections)
    for i in range(nroots):
        alpha_i = GALOIS_FIELD_EXP[i]
        acc = 0
        for b in r_bytes:
            acc = b ^ gf_mult(acc, alpha_i)
        if acc != 0:
            return list(block_16), -1

    if len(RS_BLOCK_CACHE) < 2048:
        RS_BLOCK_CACHE[block_key] = (tuple(r_bytes), L_deg)
    return r_bytes, L_deg


def calculate_crc16_arc(data_bytes, length: int) -> int:
    """CRC-16/ARC (0xA001 reversed poly) over length bytes."""
    crc = 0
    for i in range(length):
        crc ^= data_bytes[i]
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if (crc & 1) else 0)
    return crc & 0xFFFF


def deinterleave_and_decode_blocks(
    data_slice: bytes, pkt_len: int, num_rs_blocks: int, l_max: Optional[int] = None
) -> Optional[list]:
    """
    De-interleaves data_slice into num_rs_blocks and RS(16, 12) decodes each block.
    Supports:
    - Monolithic interleaving (l_max=None): single matrix across all blocks
    - Chunked interleaving (l_max=12 or 6): partitions into groups of at most l_max blocks
    Returns extracted information byte stream on success, or None on failure.
    """
    if l_max is None or num_rs_blocks <= l_max:
        total_burst_bytes = pkt_len + 4 * num_rs_blocks
        if len(data_slice) < total_burst_bytes:
            return None

        deinterleaved_code_matrix = [0] * (num_rs_blocks * 16)
        k_ptr = 0
        for col_idx in range(16):
            for blk_idx in range(num_rs_blocks):
                pos = col_idx + 16 * blk_idx
                if pos < total_burst_bytes:
                    deinterleaved_code_matrix[pos] = data_slice[k_ptr]
                    k_ptr += 1

        for j in range(4):
            deinterleaved_code_matrix[num_rs_blocks * 16 - 1 - j] = deinterleaved_code_matrix[total_burst_bytes - 1 - j]
            deinterleaved_code_matrix[total_burst_bytes - 1 - j] = 0

        extracted_symbol_stream = []
        for blk_idx in range(num_rs_blocks):
            block_16 = deinterleaved_code_matrix[blk_idx * 16:(blk_idx + 1) * 16]
            corrected_block, err_count = reed_solomon_block_decode(block_16)
            if err_count < 0:
                return None
            extracted_symbol_stream.extend(corrected_block[:12])
        return extracted_symbol_stream

    # Grouped / Chunked de-interleaving with l_max
    extracted_symbol_stream = []
    bytes_consumed = 0
    rem_blocks = num_rs_blocks
    rem_data = pkt_len

    while rem_blocks > 0:
        cur_l = min(rem_blocks, l_max)
        is_last_chunk = (cur_l == rem_blocks)
        if is_last_chunk:
            cur_data_bytes = rem_data
            cur_burst_bytes = cur_data_bytes + 4 * cur_l
        else:
            cur_data_bytes = cur_l * 12
            cur_burst_bytes = cur_l * 16

        if len(data_slice) < bytes_consumed + cur_burst_bytes:
            return None

        chunk_slice = data_slice[bytes_consumed:bytes_consumed + cur_burst_bytes]
        bytes_consumed += cur_burst_bytes

        chunk_deint = [0] * (cur_l * 16)
        k_ptr = 0
        for col in range(16):
            for blk in range(cur_l):
                pos = col + 16 * blk
                if pos < cur_burst_bytes:
                    chunk_deint[pos] = chunk_slice[k_ptr]
                    k_ptr += 1

        if is_last_chunk:
            for j in range(4):
                chunk_deint[cur_l * 16 - 1 - j] = chunk_deint[cur_burst_bytes - 1 - j]
                chunk_deint[cur_burst_bytes - 1 - j] = 0

        for blk in range(cur_l):
            blk16 = chunk_deint[blk * 16:(blk + 1) * 16]
            corrected_block, err_count = reed_solomon_block_decode(blk16)
            if err_count < 0:
                return None
            extracted_symbol_stream.extend(corrected_block[:12])

        rem_blocks -= cur_l
        rem_data -= cur_data_bytes

    return extracted_symbol_stream


def fec_decode_itc_packet(packed_bytes: bytes, return_details: bool = False):
    """
    De-interleaves, RS-decodes, and CRC-verifies an ITC bit-packed stream.
    Supports packets up to 350+ bytes with both monolithic and chunked (L_max=12) interleaving.
    If return_details is True, returns (is_valid, packet_type, payload_bytes, stage_info).
    Otherwise returns (is_valid, packet_type, payload_bytes).
    """
    stage_info = {
        "header_ok": False,
        "rs_ok": False,
        "crc_ok": False,
        "pkt_type": 0,
        "pkt_len": 0,
    }
    if len(packed_bytes) < 14:
        if return_details:
            return False, 0, b"", stage_info
        return False, 0, b""

    cand_headers = viterbi_decode_header_candidates(packed_bytes[8:14], max_candidates=4)
    if not cand_headers:
        if return_details:
            return False, 0, b"", stage_info
        return False, 0, b""

    for hdr_ok, pkt_len, pkt_mode, pkt_type in cand_headers:
        if pkt_len <= 0 or pkt_len > 511:
            continue

        b_std = (pkt_len + 11) // 12
        b_alt = (pkt_len + 12) // 12
        cand_blocks = [b_std] if b_std == b_alt else [b_std, b_alt]

        header_accepted = False

        for num_rs_blocks in cand_blocks:
            total_burst_bytes = pkt_len + 4 * num_rs_blocks
            if num_rs_blocks <= 0 or num_rs_blocks > 64 or total_burst_bytes <= 0 or len(packed_bytes) < 14 + total_burst_bytes:
                continue

            if not header_accepted:
                stage_info["rs_ok"] = False
                stage_info["crc_ok"] = False
                stage_info["pkt_type"] = pkt_type
                stage_info["pkt_len"] = pkt_len
                stage_info["header_ok"] = True
                header_accepted = True

            data_slice = packed_bytes[14:14 + total_burst_bytes]

            # Interleaver strategies: for long packets (>12 blocks), test chunked L_max=12, monolithic, and L_max=6
            if num_rs_blocks > 12:
                l_max_options = [12, None, 6]
            elif num_rs_blocks > 6:
                l_max_options = [None, 6]
            else:
                l_max_options = [None]

            for l_max in l_max_options:
                extracted_symbol_stream = deinterleave_and_decode_blocks(
                    data_slice, pkt_len, num_rs_blocks, l_max=l_max
                )
                if extracted_symbol_stream is None:
                    continue

                stage_info["rs_ok"] = True

                # Verify CRC-16/ARC (always mandatory)
                if calculate_crc16_arc(extracted_symbol_stream, pkt_len) != 0:
                    continue
                stage_info["crc_ok"] = True

                # Register confirmed header in cache
                register_confirmed_header(packed_bytes[8:14], (True, pkt_len, pkt_mode, pkt_type))

                # Strip CRC/FCS trailer
                if pkt_type in (0x06, 0x07, 0x31, 0x33, 0x34) and pkt_len >= 6:
                    payload_len = pkt_len - 6
                else:
                    payload_len = max(0, pkt_len - 2)

                payload = bytes(extracted_symbol_stream[:payload_len])
                if return_details:
                    return True, pkt_type, payload, stage_info
                return True, pkt_type, payload

    if return_details:
        return False, 0, b"", stage_info
    return False, 0, b""


DEFAULT_FILTERED_OUTBOUND_TYPES = frozenset((0x01, 0x04, 0x05))  # QSTAT/ACK (0x01), ACQ (0x04), CNTL (0x05)


def should_filter_outbound_packet(pkt_type: int, filter_enabled: bool = True) -> bool:
    """
    Returns True if `pkt_type` should be withheld from ZMQ/UDP outbound transmission
    while still being counted in Grabber statistics.
    Filters QSTAT/ACK (0x01), ACQ (0x04), and CNTL (0x05) when enabled (default: ON).
    """
    return bool(filter_enabled and pkt_type in DEFAULT_FILTERED_OUTBOUND_TYPES)


# ---------------------------------------------------------------------------
# Telemetry Parser
# ---------------------------------------------------------------------------
def lookup_itc_packet_name(packet_type: int) -> str:
    """Human-readable packet type name."""
    names = {
        0x01: "QSTAT",
        0x02: "BEACON",
        0x03: "ACK",
        0x04: "ACQ",
        0x05: "CNTL",
        0x06: "TIME",
        0x07: "T07",
        0x31: "STAT31",
        0x33: "WIU",
        0x34: "WIU",
        0x70: "UNICAST",
    }
    return names.get(packet_type, f"TYPE_{packet_type:#04x}")


def extract_packet_telemetry(packet_type: int, payload: bytes) -> dict:
    """Parses packet payload into structured telemetry."""
    info = {"type_name": lookup_itc_packet_name(packet_type)}
    if not payload:
        return info

    try:
        if packet_type == 0x02 and len(payload) >= 22:
            radio_id = (payload[1] << 16) | (payload[2] << 8) | payload[3]
            lat_raw = struct.unpack(">i", payload[4:8])[0]
            lon_raw = struct.unpack(">i", payload[8:12])[0]
            info.update({
                "radio_id": f"{radio_id:06X}",
                "radio_id_dec": str(radio_id),
                "lat": round(lat_raw / 600000.0, 6),
                "lon": round(lon_raw / 600000.0, 6),
                "base_ch": payload[12],
                "base_rate": payload[13],
                "util": payload[14],
                "ch_list": list(payload[16:22]),
            })

        elif packet_type == 0x06 and len(payload) >= 9:
            tid = (payload[0] << 16) | (payload[1] << 8) | payload[2]
            year = ((payload[3] << 8) | payload[4]) & 0x7FFF
            month = payload[5]
            day = payload[6]
            hour = payload[7]
            minute = payload[8]
            second = payload[9] if len(payload) > 9 else 0
            info.update({
                "tid": f"{tid:06X}",
                "tid_dec": str(tid),
                "utc_time": f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}",
            })

        elif packet_type == 0x05 and len(payload) >= 3:
            tid = (payload[0] << 16) | (payload[1] << 8) | payload[2]
            seq = payload[3] if len(payload) > 3 else 0
            info.update({
                "tid": f"{tid:06X}",
                "tid_dec": str(tid),
                "seq": seq,
                "data_hex": payload[4:20].hex().upper() if len(payload) > 4 else "",
            })

        elif packet_type in (0x33, 0x34) and len(payload) >= 3:
            wiu_id = (payload[0] << 16) | (payload[1] << 8) | payload[2]
            info["wiu_id"] = f"{wiu_id:06X}"
            if len(payload) >= 5:
                wiu_id_40 = (
                    (payload[0] << 32)
                    | (payload[1] << 24)
                    | (payload[2] << 16)
                    | (payload[3] << 8)
                    | payload[4]
                )
                info["wiu_id_dec"] = str(wiu_id_40)
                info["wiu_id_24_dec"] = str(wiu_id)
            else:
                info["wiu_id_dec"] = str(wiu_id)
            if len(payload) >= 19:
                info["indicators"] = payload[3:19].hex().upper()
                sw_byte = payload[19] if len(payload) > 19 else 0
                sw_map = {0: "I", 1: "N", 2: "R", 3: "X"}
                info["switch"] = sw_map.get(sw_byte & 3, "?")

        elif ((0x50 <= packet_type <= 0x5F) or (0x70 <= packet_type <= 0x7F)) and len(payload) >= 6:
            info["emsg_name"] = f"EMP Class D (0x{packet_type:02X})"
        else:
            if len(payload) >= 3:
                tid = (payload[0] << 16) | (payload[1] << 8) | payload[2]
                info["tid"] = f"{tid:06X}"
                info["tid_dec"] = str(tid)
    except Exception:
        pass

    return info


def extract_base_packet_channels(packet_type: int, telemetry: dict) -> tuple:
    """
    Extracts base station's own channel and broadcast channel list from decoded packet telemetry.
    Returns (base_own_channel_or_None, list_of_valid_channels).
    """
    base_ch = None
    ch_list = []
    if packet_type == 0x02 or "base_ch" in telemetry or "ch_list" in telemetry:
        raw_b = telemetry.get("base_ch")
        if isinstance(raw_b, int) and 0 < raw_b < 255:
            base_ch = raw_b
        raw_list = telemetry.get("ch_list", [])
        if isinstance(raw_list, (list, tuple)):
            for c in raw_list:
                if isinstance(c, int) and 0 < c < 255 and c not in ch_list:
                    ch_list.append(c)
    return base_ch, ch_list


# ---------------------------------------------------------------------------
# SDR Stream Readers: Pipe, Stdin, RTL-TCP
# ---------------------------------------------------------------------------
def detect_rtl_sdr_executable(custom_path=None) -> str:
    """Finds rtl_sdr binary in system PATH or workspace."""
    if custom_path and os.path.exists(custom_path):
        return custom_path
    bin_name = "rtl_sdr.exe" if os.name == "nt" else "rtl_sdr"
    found = shutil.which(bin_name)
    if found:
        return found
    candidates = [
        bin_name,
        os.path.join(PROJECT_ROOT, bin_name),
        "/opt/homebrew/bin/rtl_sdr",
        "/usr/local/bin/rtl_sdr",
        "/usr/bin/rtl_sdr",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return bin_name


def is_rtl_sdr_available(custom_path=None) -> bool:
    """Checks if an rtl_sdr executable is actually present on disk or in system PATH."""
    bin_path = detect_rtl_sdr_executable(custom_path)
    if not bin_path:
        return False
    if os.path.isabs(bin_path) and os.path.exists(bin_path):
        return True
    if os.path.exists(bin_path):
        return True
    if shutil.which(bin_path):
        return True
    return False


def check_rtl_tcp_running(host: str = "127.0.0.1", port: int = 1234, timeout: float = 0.4) -> bool:
    """Checks if an active RTL-TCP server is listening on host:port."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (socket.error, OSError):
        return False


def detect_rtl_tcp_executable() -> Optional[str]:
    """Finds rtl_tcp executable in PATH or workspace."""
    bin_name = "rtl_tcp.exe" if os.name == "nt" else "rtl_tcp"
    found = shutil.which(bin_name)
    if found:
        return found
    candidates = [
        bin_name,
        os.path.join(PROJECT_ROOT, bin_name),
        "/opt/homebrew/bin/rtl_tcp",
        "/usr/local/bin/rtl_tcp",
        "/usr/bin/rtl_tcp",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def is_rtl_tcp_available() -> bool:
    """Checks if an rtl_tcp executable is available in PATH or workspace."""
    return detect_rtl_tcp_executable() is not None


def detect_rsp_tcp_executable(custom_path=None) -> Optional[str]:
    """Finds SDRplay rsp_tcp executable in custom path, PATH, workspace, or standard SDRplay install dirs."""
    if custom_path and os.path.isfile(str(custom_path)):
        return str(custom_path)
    bin_name = "rsp_tcp.exe" if os.name == "nt" else "rsp_tcp"
    found = shutil.which(bin_name)
    if found:
        return found
    candidates = [
        bin_name,
        os.path.join(PROJECT_ROOT, bin_name),
        "/opt/homebrew/bin/rsp_tcp",
        "/opt/local/bin/rsp_tcp",
        "/usr/local/bin/rsp_tcp",
        "/usr/bin/rsp_tcp",
        "/Library/SDRplayAPI/bin/rsp_tcp",
    ]
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates.extend([
            os.path.join(pf, "SDRplay", "rsp_tcp", "rsp_tcp.exe"),
            os.path.join(pf86, "SDRplay", "rsp_tcp", "rsp_tcp.exe"),
            os.path.join(pf, "SDRplay", "API", "x64", "rsp_tcp.exe"),
            os.path.join(pf, "SDRplay", "SDRconnect", "rsp_tcp.exe"),
            os.path.join(pf, "PothosSDR", "bin", "rsp_tcp.exe"),
        ])
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def is_rsp_tcp_available(custom_path=None) -> bool:
    """Checks if an rsp_tcp executable is available."""
    return detect_rsp_tcp_executable(custom_path) is not None


def is_soapysdr_available() -> Tuple[bool, Optional[str]]:
    """Checks if the SoapySDR Python module is installed and importable (auto-registering standard DLL dirs)."""
    soapy_lib_dir = None
    try:
        import config_loader as _cl
        soapy_lib_dir = _cl.apply_soapy_dll_dirs(PROJECT_ROOT)
    except Exception:
        pass
    try:
        import SoapySDR  # noqa: F401
        return True, None
    except ImportError:
        if soapy_lib_dir:
            py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
            return False, (
                f"SoapySDR library found in {soapy_lib_dir}, but Python {py_ver} 'SoapySDR' bindings are missing "
                f"(install matching Python/Conda-Forge bindings or use --rsp-tcp)"
            )
        return False, "Python 'SoapySDR' module is not installed (install via system packages, Conda-Forge, or PothosSDR)"
    except Exception as e:
        return False, f"Error importing 'SoapySDR': {e}"


def rsp_gain_db_to_ifgr(gain_db: float) -> int:
    """
    Maps Grabber's intuitive forward gain_db (0..50 dB, higher = louder)
    onto SDRplay's IF Gain Reduction (gRdB: 59 dB = minimum gain, 20 dB = maximum gain).
    """
    g = max(0.0, min(50.0, float(gain_db)))
    ifgr = int(round(59.0 - (g / 50.0) * 39.0))
    return max(20, min(59, ifgr))


_DLL_DIR_HANDLES: list = []


def apply_rtlsdr_dll_dir(path) -> None:
    """
    Makes a user-specified folder holding rtlsdr.dll / libusb-1.0.dll (or librtlsdr) visible to this
    process and to the processes it spawns (PATH + Windows DLL search path). The folder is exported in
    APEXBOS_RTLSDR_DLL_DIR so multiprocessing 'spawn' children re-apply it when they re-import this module.
    """
    if not path:
        return
    path = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isdir(path):
        return
    os.environ["APEXBOS_RTLSDR_DLL_DIR"] = path
    parts = os.environ.get("PATH", "").split(os.pathsep)
    if path not in parts:
        os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
    if hasattr(os, "add_dll_directory"):
        try:
            _DLL_DIR_HANDLES.append(os.add_dll_directory(path))
        except OSError:
            pass


apply_rtlsdr_dll_dir(os.environ.get("APEXBOS_RTLSDR_DLL_DIR"))


def is_rtlsdr_package_available() -> Tuple[bool, Optional[str]]:
    """
    Checks if rtlsdr (pyrtlsdr) package is installed and can load the underlying librtlsdr.
    Auto-discovers standard platform DLL/library paths if no explicit folder was set.
    Returns (True, None) on success, or (False, error_reason).
    """
    if not os.environ.get("APEXBOS_RTLSDR_DLL_DIR"):
        try:
            import config_loader as _cl
            found_dir = _cl.auto_discover_rtlsdr_dll_dir(PROJECT_ROOT)
            if found_dir:
                apply_rtlsdr_dll_dir(found_dir)
        except Exception:
            pass

    try:
        import rtlsdr
    except ImportError:
        return False, "Python 'pyrtlsdr' package is not installed (run: pip install pyrtlsdr)"
    except Exception as e:
        return False, f"Error importing 'rtlsdr': {e}"

    try:
        from rtlsdr import RtlSdr
        return True, None
    except Exception as e:
        return False, f"'rtlsdr' package installed but backend dynamic library failed to load: {e}"


def print_sdr_setup_guide():
    """Prints comprehensive setup instructions for all supported SDR modes and exits."""
    py_cmd = sys.executable or "python"
    print("\n" + "=" * 78)
    print(" [!] ApexBOSGrabber: No RTL-SDR Interface or Device Available")
    print("=" * 78)
    print("ApexBOSGrabber requires an RTL-SDR source to ingest 220 MHz PTC telemetry.")
    print("No active SDR source was detected. Please configure one of the modes below:\n")

    print("1. PIPE MODE (Default - Osmocom rtl_sdr command-line utility):")
    print("   Install the rtl_sdr binary and ensure it is in your system PATH:")
    print("   * Windows: Download 64-bit RelWithDebInfo binaries from osmocom.org or")
    print("              rtl-sdr.com, and place 'rtl_sdr.exe' in this directory or PATH.")
    print("   * Ubuntu/Debian:  sudo apt-get install rtl-sdr")
    print("   * macOS:          brew install librtlsdr")
    print("   Launch Grabber:   python ApexBOSGrabber.py --pipe\n")

    print("2. RTL-TCP MODE (Local or Network RTL-TCP Server):")
    print("   Connects to an rtl_tcp daemon listening over a network or localhost socket:")
    print("   * Start the server:  rtl_tcp -a 127.0.0.1 -p 1234")
    print("   * Launch Grabber:    python ApexBOSGrabber.py --rtl-tcp --host 127.0.0.1 --port 1234\n")

    print("3. DIRECT RTLSDR MODE (Python pyrtlsdr package):")
    print("   Communicates directly with the USB dongle in Python via ctypes:")
    print(f"   * Install package:   {py_cmd} -m pip install pyrtlsdr")
    print("   * Windows note:      Requires 'rtlsdr.dll' and 'libusb-1.0.dll' in PATH or")
    print("                        current folder, plus WinUSB driver installed via Zadig.")
    print("   * Launch Grabber:    python ApexBOSGrabber.py --rtlsdr\n")

    print("4. SDRPLAY RSP-TCP MODE (SDRplay RSP1B / RSP1A / RSPdx / RSPduo):")
    print("   Connects to SDRplay's official rsp_tcp server (standard 8-bit or -E 16-bit):")
    print("   * Prerequisite:      Install SDRplay API v3.15+ (required for RSP1B)")
    print("   * Start the server:  rsp_tcp -a 127.0.0.1 -p 1234 -E -T")
    print("   * Launch Grabber:    python ApexBOSGrabber.py --rsp-tcp --rate 2304000\n")

    print("5. SOAPYSDR MODE (SDRplay RSP1B via SoapySDRPlay3, Airspy, HackRF, RTL-SDR):")
    print("   Native direct-USB 16-bit CS16 streaming via SoapySDR Python bindings:")
    print("   * Launch Grabber:    python ApexBOSGrabber.py --soapy --soapy-args \"driver=sdrplay\"\n")

    print("6. STDIN STREAM MODE (Pipe raw I/Q from external tool or file):")
    print("   * Run:               rtl_sdr -f 220712500 -s 192000 - | python ApexBOSGrabber.py --stdin")
    print("=" * 78 + "\n")


def resolve_sdr_stream_kind(cli_args) -> str:
    """
    Resolves the SDR stream kind based on CLI flags, defaulting to pipe,
    and automatically probing alternate modes if pipe is unavailable.
    """
    # 0. User-specified rtlsdr library folder (Windows DLLs etc.) must be visible before any probing
    apply_rtlsdr_dll_dir(getattr(cli_args, "rtlsdr_dll_dir", None))

    # 1. Explicit user selections
    if getattr(cli_args, "stdin", False):
        return "stdin"
    if getattr(cli_args, "rsp_tcp", False):
        return "rsptcp"
    if getattr(cli_args, "soapy", False):
        return "soapy"
    if getattr(cli_args, "rtl_tcp", False):
        return "tcp"
    if getattr(cli_args, "rtlsdr", False):
        return "rtlsdr"
    if getattr(cli_args, "pipe", False):
        return "pipe"
    cfg_mode = str(getattr(cli_args, "sdr_mode", None) or "auto").strip().lower()
    if cfg_mode in ("stdin", "tcp", "rtlsdr", "pipe", "rsptcp", "soapy"):
        return cfg_mode

    # 2. Default: prefer pipe if rtl_sdr executable is actually present
    custom_bin = getattr(cli_args, "rtl_sdr_bin", None)
    if is_rtl_sdr_available(custom_bin):
        return "pipe"

    # 3. Auto-detection fallback:
    # 3a. Check if an RTL-TCP server is actively listening on host:port
    host = getattr(cli_args, "host", "127.0.0.1")
    port = getattr(cli_args, "port", 1234)
    if check_rtl_tcp_running(host, port):
        print(f"[*] Auto-detected active RTL-TCP server at {host}:{port} -> selecting TCP mode")
        return "tcp"

    # 3b. Check if rtlsdr (pyrtlsdr) package is installed and operational
    rtlsdr_ok, _ = is_rtlsdr_package_available()
    if rtlsdr_ok:
        print("[*] Auto-detected installed 'rtlsdr' package -> selecting direct RTLSDR mode")
        return "rtlsdr"

    # 3c. Check if rtl_tcp executable is available in PATH
    if is_rtl_tcp_available():
        print("[*] Auto-detected 'rtl_tcp' executable in system PATH -> selecting TCP mode")
        return "tcp"

    # 3d. Check if SDRplay rsp_tcp executable is available
    if is_rsp_tcp_available(getattr(cli_args, "rsp_tcp_bin", None)):
        print("[*] Auto-detected 'rsp_tcp' executable -> selecting SDRplay RSP-TCP mode")
        return "rsptcp"

    # 3e. Check if SoapySDR Python bindings are installed
    soapy_ok, _ = is_soapysdr_available()
    if soapy_ok:
        print("[*] Auto-detected installed 'SoapySDR' package -> selecting SoapySDR mode")
        return "soapy"

    # If none are available, default to pipe so that when run() is called,
    # the setup guide is displayed.
    return "pipe"


def parse_gain_value(gain_arg) -> Tuple[float, int]:
    """
    Parses gain argument into (gain_db: float, gain_tenths: int).
    Handles 'auto', 'agc', 0, values in dB (e.g. 42 or 42.0), and tenths of dB (e.g. 420).
    """
    if gain_arg is None:
        return 0.0, 0
    if isinstance(gain_arg, str):
        g_clean = gain_arg.strip().lower()
        if g_clean in ("auto", "agc", "0", "0.0"):
            return 0.0, 0
        try:
            val = float(g_clean)
        except ValueError:
            return 0.0, 0
    else:
        val = float(gain_arg)

    if val <= 0.0:
        return 0.0, 0
    if val <= 50.0:
        gain_db = float(val)
        gain_tenths = int(round(val * 10.0))
    else:
        gain_tenths = int(round(val))
        gain_db = round(gain_tenths / 10.0, 1)
    return gain_db, gain_tenths


RTLSDR_LOW_RATE_MIN = 225001
RTLSDR_LOW_RATE_MAX = 300000
RTLSDR_NARROW_RATE = 240000  # Exact 28.8 MHz / 120 and 5 * 48 kHz; narrowest reliable RTL2832U rate


def sanitize_rtlsdr_sample_rate(rate: int) -> int:
    """
    Maps a requested sample rate to a valid RTL2832U hardware rate:
      - Valid narrowband window: (225,000, 300,000] S/s (e.g. 240,000 / 250,000 / 288,000 S/s)
      - Valid wideband window:   >= 960,000 S/s aligned to 192 kS/s multiples
      - Rates <= 225,000 S/s (such as PTC's 192 kS/s baseband) or inside the RTL2832U
        forbidden dead zone (300,001..900,000 S/s) clamp safely to 960,000 S/s.
    """
    r = int(rate)
    if RTLSDR_LOW_RATE_MIN <= r <= RTLSDR_LOW_RATE_MAX:
        return r
    if r < 960000:
        return 960000
    if r % 192000 != 0:
        return int(math.ceil(r / 192000.0) * 192000)
    return r


class SubprocessPipeSource:
    """Spawns rtl_sdr as a subprocess and reads stdout."""
    def __init__(self, binary_path: str, center_freq: int, sample_rate: int, gain, ppm: int, device_idx: int = 0, bias_tee: bool = True):
        self.bin = binary_path
        self.center_freq = int(center_freq)
        self.sample_rate = sanitize_rtlsdr_sample_rate(int(sample_rate))
        self.gain_db, self.gain_tenths = parse_gain_value(gain)
        self.ppm = int(ppm)
        self.device = int(device_idx)
        self.bias_tee = bool(bias_tee)
        self.process = None
        self._spawn()

    def _spawn(self):
        gain_str = "0" if self.gain_db <= 0 else f"{self.gain_db:.1f}"
        cmd = [
            self.bin,
            "-f", str(self.center_freq),
            "-s", str(self.sample_rate),
            "-g", gain_str,
            "-p", str(self.ppm),
            "-d", str(self.device),
        ]
        if self.bias_tee:
            cmd.extend(["-b", "1"])
        cmd.append("-")

        flags = 0x08000000 if os.name == "nt" else 0
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                bufsize=262144,
            )
        except Exception as e:
            if self.bias_tee:
                # Retry without -b flag if older rtl_sdr binary rejects it
                try:
                    cmd_fallback = [
                        self.bin,
                        "-f", str(self.center_freq),
                        "-s", str(self.sample_rate),
                        "-g", gain_str,
                        "-p", str(self.ppm),
                        "-d", str(self.device),
                        "-",
                    ]
                    self.process = subprocess.Popen(
                        cmd_fallback,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        creationflags=flags,
                        bufsize=262144,
                    )
                    return
                except Exception:
                    pass
            self.process = None
            raise RuntimeError(f"Failed to start rtl_sdr ({self.bin}): {e}")

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        restart_needed = False
        if freq is not None and int(freq) != self.center_freq:
            self.center_freq = int(freq)
            restart_needed = True
        if rate is not None:
            new_r = sanitize_rtlsdr_sample_rate(int(rate))
            if new_r != self.sample_rate:
                self.sample_rate = new_r
                restart_needed = True
        if gain is not None:
            g_db, g_tenths = parse_gain_value(gain)
            if (g_db, g_tenths) != (self.gain_db, self.gain_tenths):
                self.gain_db, self.gain_tenths = g_db, g_tenths
                restart_needed = True
        if ppm is not None and int(ppm) != self.ppm:
            self.ppm = int(ppm)
            restart_needed = True
        if bias_tee is not None and bool(bias_tee) != self.bias_tee:
            self.bias_tee = bool(bias_tee)
            restart_needed = True

        if restart_needed:
            if self.process:
                try:
                    self.process.terminate()
                    self.process.wait(timeout=0.5)
                except Exception:
                    try:
                        self.process.kill()
                        self.process.wait(timeout=0.5)
                    except Exception:
                        pass
                self.process = None
                # Give Linux usbfs / Windows WinUSB a moment to release the RTL-SDR handle
                time.sleep(0.08)
            self._spawn()

    def read_exact_bytes(self, byte_count: int) -> bytes:
        if not self.process or not self.process.stdout:
            return b""
        buf = bytearray(byte_count)
        view = memoryview(buf)
        pos = 0
        while pos < byte_count:
            chunk = self.process.stdout.read(byte_count - pos)
            if not chunk:
                break
            view[pos:pos + len(chunk)] = chunk
            pos += len(chunk)
        return bytes(buf[:pos])

    def close(self):
        if self.process:
            try:
                self.process.terminate()
                self.process.wait(timeout=0.5)
            except Exception:
                try:
                    self.process.kill()
                    self.process.wait(timeout=0.5)
                except Exception:
                    pass
            try:
                if self.process.stdout:
                    self.process.stdout.close()
            except Exception:
                pass
            self.process = None


class StandardInputStreamSource:
    """Reads raw samples from standard input."""
    def __init__(self):
        pass

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        pass

    def read_exact_bytes(self, byte_count: int) -> bytes:
        buf = bytearray(byte_count)
        view = memoryview(buf)
        pos = 0
        while pos < byte_count:
            chunk = sys.stdin.buffer.read(byte_count - pos)
            if not chunk:
                break
            view[pos:pos + len(chunk)] = chunk
            pos += len(chunk)
        return bytes(buf[:pos])

    def close(self):
        pass


class DirectRtlTcpSource:
    """Connects to RTL-TCP server socket directly."""
    def __init__(self, host: str, port: int, center_freq: int, sample_rate: int, gain, ppm: int, bias_tee: bool = True):
        self.host = host
        self.port = port
        self.center_freq = center_freq
        self.sample_rate = sample_rate
        self.gain_db, self.gain_tenths = parse_gain_value(gain)
        self.ppm = ppm
        self.bias_tee = bool(bias_tee)
        self.sock = None
        self._connect()

    def _connect(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Configure large TCP receive buffer (2 MB) on Windows/Linux to prevent packet drops under load
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        except Exception:
            pass
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        self.sock.settimeout(5.0)
        self.sock.connect((self.host, self.port))
        hdr = b""
        while len(hdr) < 12:
            chunk = self.sock.recv(12 - len(hdr))
            if not chunk:
                raise ConnectionError("RTL-TCP closed during handshake")
            hdr += chunk

        # Hardware safety: RTL2832U chip physically rejects sample rates <= 225 kHz or between 300-900 kHz.
        # Allow valid narrowband rates (225,001..300,000 S/s, e.g. 240 kS/s) or 192k-aligned >= 960 kS/s.
        sdr_hardware_rate = sanitize_rtlsdr_sample_rate(self.sample_rate)
        self.sample_rate = sdr_hardware_rate

        self._send_command(0x02, sdr_hardware_rate)
        self._send_command(0x01, self.center_freq)
        self._send_command(0x05, self.ppm, signed=True)
        if self.gain_tenths == 0:
            self._send_command(0x03, 0)
            self._send_command(0x08, 1)
        else:
            self._send_command(0x03, 1)
            self._send_command(0x04, self.gain_tenths)
        if self.bias_tee:
            try:
                self._send_command(0x0E, 1)
            except Exception:
                pass

        # Allow rtl_tcp a moment to apply PLL registers, then drain any stale pre-tune buffers
        time.sleep(0.05)
        self.sock.setblocking(False)
        try:
            while True:
                drain = self.sock.recv(65536)
                if not drain:
                    break
        except (BlockingIOError, socket.error):
            pass
        self.sock.setblocking(True)
        self.sock.settimeout(2.0)

    def _send_command(self, cmd_id: int, arg_val: int, signed: bool = False):
        if not self.sock:
            return
        if signed:
            msg = bytes([cmd_id]) + struct.pack(">i", int(arg_val))
        else:
            msg = bytes([cmd_id]) + struct.pack(">I", int(arg_val) & 0xFFFFFFFF)
        self.sock.sendall(msg)

    def _drain_stale_buffer(self, wait_sec: float = 0.035):
        """Discard stale pre-retune TCP bytes while preserving 2-byte I/Q sample alignment."""
        if not self.sock:
            return
        if wait_sec > 0:
            time.sleep(wait_sec)
        total_drained = 0
        self.sock.setblocking(False)
        try:
            while True:
                drain = self.sock.recv(65536)
                if not drain:
                    break
                total_drained += len(drain)
        except (BlockingIOError, socket.error):
            pass
        self.sock.setblocking(True)
        self.sock.settimeout(2.0)
        rem = total_drained % 2
        if rem:
            try:
                self.sock.recv(2 - rem)
            except Exception:
                pass

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        rf_changed = False
        if rate is not None:
            new_r = sanitize_rtlsdr_sample_rate(int(rate))
            if new_r != self.sample_rate:
                self.sample_rate = new_r
                self._send_command(0x02, self.sample_rate)
                rf_changed = True
        if freq is not None and int(freq) != self.center_freq:
            self.center_freq = int(freq)
            self._send_command(0x01, self.center_freq)
            rf_changed = True
        if gain is not None:
            self.gain_db, self.gain_tenths = parse_gain_value(gain)
            if self.gain_tenths == 0:
                self._send_command(0x03, 0)
                self._send_command(0x08, 1)
            else:
                self._send_command(0x03, 1)
                self._send_command(0x04, self.gain_tenths)
        if ppm is not None:
            self.ppm = int(ppm)
            self._send_command(0x05, self.ppm, signed=True)
        if bias_tee is not None:
            self.bias_tee = bool(bias_tee)
            try:
                self._send_command(0x0E, 1 if self.bias_tee else 0)
            except Exception:
                pass
        if rf_changed:
            self._drain_stale_buffer()

    def read_exact_bytes(self, byte_count: int) -> bytes:
        if not self.sock:
            return b""
        buf = bytearray(byte_count)
        view = memoryview(buf)
        pos = 0
        while pos < byte_count:
            try:
                chunk = self.sock.recv(byte_count - pos)
            except socket.timeout:
                continue
            if not chunk:
                break
            view[pos:pos + len(chunk)] = chunk
            pos += len(chunk)
        return bytes(buf[:pos])

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class DirectRtlSdrSource:
    """
    Direct in-process RTL-SDR hardware interface utilizing the 'rtlsdr' (pyrtlsdr) package.
    Works across Linux, macOS, and Windows (with rtlsdr.dll and WinUSB driver).
    """
    def __init__(self, center_freq: int, sample_rate: int, gain, ppm: int, device_idx: int = 0, bias_tee: bool = True, sdr_client=None):
        self.device_idx = int(device_idx)
        self.center_freq = int(center_freq)
        self.sample_rate = int(sample_rate)
        self.gain_db, self.gain_tenths = parse_gain_value(gain)
        self.ppm = int(ppm)
        self.bias_tee = bool(bias_tee)
        self.sdr = sdr_client
        self._buffer = bytearray()
        if self.sdr is None:
            self._init_device()

    def _init_device(self):
        try:
            from rtlsdr import RtlSdr
        except ImportError as e:
            raise RuntimeError(
                f"The 'rtlsdr' package is not installed: {e}\n"
                f"Please run: {sys.executable} -m pip install pyrtlsdr"
            )
        try:
            self.sdr = RtlSdr(device_index=self.device_idx)
        except Exception as e:
            raise RuntimeError(f"Failed to open RTL-SDR device index {self.device_idx}: {e}")

        # Hardware safety: Ensure hardware rate complies with RTL2832U constraints
        hw_rate = sanitize_rtlsdr_sample_rate(self.sample_rate)
        self.sample_rate = hw_rate

        self.sdr.sample_rate = hw_rate
        self.sdr.center_freq = self.center_freq
        self.sdr.freq_correction = self.ppm
        self._apply_tuner_bandwidth()

        if self.gain_tenths == 0:
            self.sdr.gain = 'auto'
        else:
            self.sdr.gain = self.gain_db

        if self.bias_tee:
            try:
                if hasattr(self.sdr, "set_bias_tee"):
                    self.sdr.set_bias_tee(True)
            except Exception:
                pass

    def _apply_tuner_bandwidth(self):
        """Tighten R820T/R820T2 hardware analog IF filter to suppress out-of-band Nyquist aliasing."""
        if not self.sdr:
            return
        bw = int(min(max(300000, int(self.sample_rate * 0.92)), 2400000))
        try:
            if hasattr(self.sdr, "set_bandwidth"):
                self.sdr.set_bandwidth(bw)
            else:
                self.sdr.bandwidth = bw
        except Exception:
            pass

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        if not self.sdr:
            return
        rf_changed = False
        if rate is not None:
            hw_rate = sanitize_rtlsdr_sample_rate(int(rate))
            if hw_rate != self.sample_rate:
                self.sample_rate = hw_rate
                try:
                    self.sdr.sample_rate = self.sample_rate
                    self._apply_tuner_bandwidth()
                    rf_changed = True
                except Exception:
                    pass
        if freq is not None and int(freq) != self.center_freq:
            self.center_freq = int(freq)
            try:
                self.sdr.center_freq = self.center_freq
                rf_changed = True
            except Exception:
                pass
        if rf_changed:
            self._buffer.clear()
            try:
                if hasattr(self.sdr, "reset_buffer"):
                    self.sdr.reset_buffer()
            except Exception:
                pass
            try:
                if hasattr(self.sdr, "read_bytes"):
                    self.sdr.read_bytes(16384)
            except Exception:
                pass
        if gain is not None:
            g_db, g_tenths = parse_gain_value(gain)
            if (g_db, g_tenths) != (self.gain_db, self.gain_tenths):
                self.gain_db, self.gain_tenths = g_db, g_tenths
                try:
                    if self.gain_tenths == 0:
                        self.sdr.gain = 'auto'
                    else:
                        self.sdr.gain = self.gain_db
                except Exception:
                    pass
        if ppm is not None and int(ppm) != self.ppm:
            self.ppm = int(ppm)
            try:
                self.sdr.freq_correction = self.ppm
            except Exception:
                pass
        if bias_tee is not None and bool(bias_tee) != self.bias_tee:
            self.bias_tee = bool(bias_tee)
            try:
                if hasattr(self.sdr, "set_bias_tee"):
                    self.sdr.set_bias_tee(self.bias_tee)
            except Exception:
                pass

    def read_exact_bytes(self, byte_count: int) -> bytes:
        if not self.sdr:
            return b""
        chunk_align = 16384
        while len(self._buffer) < byte_count:
            needed = byte_count - len(self._buffer)
            read_size = max(chunk_align, ((needed + 511) // 512) * 512)
            try:
                raw = self.sdr.read_bytes(read_size)
                if not raw:
                    break
                self._buffer.extend(raw)
            except Exception:
                break
        if len(self._buffer) < byte_count:
            res = bytes(self._buffer)
            self._buffer.clear()
            return res
        res = bytes(self._buffer[:byte_count])
        del self._buffer[:byte_count]
        return res

    def close(self):
        if self.sdr:
            try:
                self.sdr.close()
            except Exception:
                pass
            self.sdr = None
        self._buffer.clear()


class DirectRspTcpSource:
    """
    Connects to SDRplay's official rsp_tcp server (RSPTCPServer) for RSP1B / RSP1A / RSPdx / RSPduo.
    - Supports both standard 8-bit rtl_tcp compatibility mode ('u8') and
      Extended Mode (-E, 'RSP0' 45-byte capability header, 16-bit signed CS16 's16').
    - Automatically enforces SDRplay native ADC rates >= 2.112 MS/s (multiples of 192 kS/s).
    - Maps Grabber gain, AGC, Bias-T, LNA state, antenna, and broadcast notch filters to
      rsp_tcp extended command IDs (0x1F..0x25) when extended mode is detected.
    """
    RSP_MIN_RATE = 2112000  # 11 * 192 kS/s (safely above RSP1B 2.0 MS/s native ADC floor)

    # SDRplay RSPTCPServer extended command IDs (rsp_tcp_api.h)
    CMD_RSP_ANTENNA = 0x1F
    CMD_RSP_LNA_STATE = 0x20
    CMD_RSP_IFGR = 0x21
    CMD_RSP_AGC = 0x22
    CMD_RSP_AGC_SETPOINT = 0x23
    CMD_RSP_NOTCH = 0x24
    CMD_RSP_BIAS_T = 0x25

    def __init__(
        self,
        host: str,
        port: int,
        center_freq: int,
        sample_rate: int,
        gain,
        ppm: int,
        bias_tee: bool = True,
        extended_16bit: bool = False,
        lna_state: int = 0,
        antenna: Optional[int] = None,
        notch: Optional[int] = None,
        sample_format_override: str = "auto",
    ):
        self.host = host
        self.port = int(port)
        self.center_freq = int(center_freq)
        self.sample_rate = self._align_rsp_rate(int(sample_rate))
        self.gain_db, self.gain_tenths = parse_gain_value(gain)
        self.ppm = int(ppm)
        self.bias_tee = bool(bias_tee)
        self.extended_16bit_requested = bool(extended_16bit)
        self.lna_state = max(0, min(9, int(lna_state or 0)))
        self.antenna = antenna
        self.notch = notch
        self.sample_format_override = str(sample_format_override or "auto").strip().lower()

        self.extended_mode = False
        self.rsp_caps_raw = b""
        self.sample_format = "s16" if (self.sample_format_override == "s16" or self.extended_16bit_requested) else "u8"
        self.bytes_per_sample = 4 if self.sample_format == "s16" else 2
        self._prefetched = bytearray()
        self.sock = None
        self._connect()

    @classmethod
    def _align_rsp_rate(cls, rate: int) -> int:
        r = int(rate)
        if r < cls.RSP_MIN_RATE:
            r = cls.RSP_MIN_RATE
        elif r % 192000 != 0:
            r = int(math.ceil(r / 192000.0) * 192000)
        return r

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def _connect(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except Exception:
            pass
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        self.sock.settimeout(5.0)
        self.sock.connect((self.host, self.port))

        # 1. Read standard 12-byte RTL0 compatibility greeting
        hdr = self._recv_exact(12)
        if len(hdr) < 12:
            raise ConnectionError("RSP-TCP closed during RTL0 handshake")

        # 2. Peek for optional 45-byte RSP0 extended capability header (sent when rsp_tcp -E is active)
        self.sock.settimeout(0.18)
        try:
            probe = self.sock.recv(4)
            if probe == b"RSP0":
                rest = self._recv_exact(41)
                self.rsp_caps_raw = probe + rest
                self.extended_mode = True
                if self.sample_format_override == "auto":
                    # rsp_tcp -E streams 16-bit signed CS16 IQ by default (or 8-bit if explicitly forced)
                    self.sample_format = "s16"
            elif probe:
                # Standard 8-bit stream started immediately; preserve bytes so zero IQ alignment is lost
                self._prefetched.extend(probe)
        except (socket.timeout, BlockingIOError):
            pass
        self.sock.settimeout(2.0)

        if self.sample_format_override in ("u8", "s16"):
            self.sample_format = self.sample_format_override
        elif self.extended_16bit_requested:
            self.sample_format = "s16"
        self.bytes_per_sample = 4 if self.sample_format == "s16" else 2

        # 3. Apply initial hardware parameters
        self._send_command(0x02, self.sample_rate)
        self._send_command(0x01, self.center_freq)
        self._send_command(0x05, self.ppm, signed=True)
        self._apply_gain_commands()
        self._apply_bias_tee_command()
        if self.extended_mode:
            if self.antenna is not None:
                self._send_command(self.CMD_RSP_ANTENNA, int(self.antenna))
            if self.notch is not None:
                self._send_command(self.CMD_RSP_NOTCH, int(self.notch))

        # Drain any stale pre-tune samples (aligned to bytes_per_sample)
        time.sleep(0.05)
        self._prefetched.clear()
        self.sock.setblocking(False)
        try:
            while True:
                drain = self.sock.recv(65536)
                if not drain:
                    break
        except (BlockingIOError, socket.error):
            pass
        self.sock.setblocking(True)
        self.sock.settimeout(2.0)

    def _send_command(self, cmd_id: int, arg_val: int, signed: bool = False):
        if not self.sock:
            return
        if signed:
            msg = bytes([cmd_id]) + struct.pack(">i", int(arg_val))
        else:
            msg = bytes([cmd_id]) + struct.pack(">I", int(arg_val) & 0xFFFFFFFF)
        self.sock.sendall(msg)

    def _apply_gain_commands(self):
        if self.extended_mode:
            if self.gain_tenths == 0:
                self._send_command(self.CMD_RSP_AGC, 1)
                self._send_command(self.CMD_RSP_LNA_STATE, self.lna_state)
            else:
                self._send_command(self.CMD_RSP_AGC, 0)
                self._send_command(self.CMD_RSP_LNA_STATE, self.lna_state)
                self._send_command(self.CMD_RSP_IFGR, rsp_gain_db_to_ifgr(self.gain_db))
        else:
            if self.gain_tenths == 0:
                self._send_command(0x03, 0)
                self._send_command(0x08, 1)
            else:
                self._send_command(0x03, 1)
                self._send_command(0x04, self.gain_tenths)

    def _apply_bias_tee_command(self):
        try:
            if self.extended_mode:
                self._send_command(self.CMD_RSP_BIAS_T, 1 if self.bias_tee else 0)
            else:
                self._send_command(0x0E, 1 if self.bias_tee else 0)
        except Exception:
            pass

    def _drain_stale_buffer(self, wait_sec: float = 0.035):
        """Discard stale pre-retune TCP bytes while preserving exact I/Q sample alignment."""
        if not self.sock:
            return
        if wait_sec > 0:
            time.sleep(wait_sec)
        self._prefetched.clear()
        total_drained = 0
        self.sock.setblocking(False)
        try:
            while True:
                drain = self.sock.recv(65536)
                if not drain:
                    break
                total_drained += len(drain)
        except (BlockingIOError, socket.error):
            pass
        self.sock.setblocking(True)
        self.sock.settimeout(2.0)
        bps = max(2, int(self.bytes_per_sample))
        rem = total_drained % bps
        if rem:
            try:
                self._recv_exact(bps - rem)
            except Exception:
                pass

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        rf_changed = False
        if rate is not None:
            aligned = self._align_rsp_rate(int(rate))
            if aligned != self.sample_rate:
                self.sample_rate = aligned
                self._send_command(0x02, self.sample_rate)
                rf_changed = True
        if freq is not None and int(freq) != self.center_freq:
            self.center_freq = int(freq)
            self._send_command(0x01, self.center_freq)
            rf_changed = True
        if gain is not None:
            self.gain_db, self.gain_tenths = parse_gain_value(gain)
            self._apply_gain_commands()
        if ppm is not None and int(ppm) != self.ppm:
            self.ppm = int(ppm)
            self._send_command(0x05, self.ppm, signed=True)
        if bias_tee is not None and bool(bias_tee) != self.bias_tee:
            self.bias_tee = bool(bias_tee)
            self._apply_bias_tee_command()
        if rf_changed:
            self._drain_stale_buffer()

    def read_exact_bytes(self, byte_count: int) -> bytes:
        if not self.sock:
            return b""
        buf = bytearray(byte_count)
        view = memoryview(buf)
        pos = 0
        if self._prefetched:
            take = min(len(self._prefetched), byte_count)
            view[:take] = self._prefetched[:take]
            del self._prefetched[:take]
            pos = take
        while pos < byte_count:
            try:
                chunk = self.sock.recv(byte_count - pos)
            except socket.timeout:
                continue
            if not chunk:
                break
            view[pos:pos + len(chunk)] = chunk
            pos += len(chunk)
        return bytes(buf[:pos])

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        self._prefetched.clear()


class DirectSoapySdrSource:
    """
    Generic SoapySDR hardware interface streaming native 16-bit signed CS16 I/Q ('s16').
    Supports SDRplay RSP1B / RSP1A / RSPdx / RSPduo (via SoapySDRPlay3),
    Airspy R2 / Mini, HackRF One, LimeSDR, PlutoSDR, and RTL-SDR.
    """

    def __init__(
        self,
        center_freq: int,
        sample_rate: int,
        gain,
        ppm: int,
        device_idx: int = 0,
        bias_tee: bool = True,
        soapy_args: Optional[str] = None,
        lna_state: Optional[int] = None,
        antenna: Optional[str] = None,
        soapy_module=None,
        soapy_device=None,
    ):
        self.device_idx = int(device_idx)
        self.center_freq = int(center_freq)
        self.soapy_args_str = str(soapy_args or "").strip()
        self.gain_db, self.gain_tenths = parse_gain_value(gain)
        self.ppm = int(ppm)
        self.bias_tee = bool(bias_tee)
        self.lna_state = lna_state
        self.antenna = antenna
        self.sample_format = "s16"
        self.bytes_per_sample = 4

        self._soapy = soapy_module
        self.sdr = soapy_device
        self.rx_stream = None
        self.driver_key = ""
        self._buffer = bytearray()
        self._rx_buf = np.empty(32768 * 2, dtype=np.int16)

        self.is_sdrplay = "sdrplay" in self.soapy_args_str.lower()
        self.sample_rate = self._align_rate(int(sample_rate))
        self._init_device()

    def _align_rate(self, rate: int) -> int:
        r = int(rate)
        if self.is_sdrplay:
            if r < DirectRspTcpSource.RSP_MIN_RATE:
                r = DirectRspTcpSource.RSP_MIN_RATE
            elif r % 192000 != 0:
                r = int(math.ceil(r / 192000.0) * 192000)
            return r
        return sanitize_rtlsdr_sample_rate(r)

    @staticmethod
    def _parse_soapy_args(args_str: str) -> Dict[str, str]:
        out: Dict[str, str] = {}
        if not args_str:
            return out
        for tok in str(args_str).split(","):
            tok = tok.strip()
            if "=" in tok:
                k, v = tok.split("=", 1)
                out[k.strip()] = v.strip()
            elif tok:
                out["driver"] = tok
        return out

    def _init_device(self):
        if self._soapy is None:
            try:
                import config_loader as _cl
                _cl.apply_soapy_dll_dirs(PROJECT_ROOT)
            except Exception:
                pass
            try:
                import SoapySDR
                self._soapy = SoapySDR
            except ImportError as e:
                raise RuntimeError(
                    f"Python 'SoapySDR' module is not installed: {e}\n"
                    f"Install SoapySDR (and SoapySDRPlay3 for SDRplay RSP1B) or use --rsp-tcp mode."
                )

        soapy = self._soapy
        if self.sdr is None:
            args_dict = self._parse_soapy_args(self.soapy_args_str)
            try:
                if args_dict:
                    self.sdr = soapy.Device(args_dict)
                else:
                    devs = soapy.Device.enumerate()
                    if not devs:
                        raise RuntimeError("No SoapySDR devices found")
                    idx = min(max(0, self.device_idx), len(devs) - 1)
                    self.sdr = soapy.Device(devs[idx])
            except Exception as e:
                raise RuntimeError(f"Failed to open SoapySDR device ({self.soapy_args_str or f'index {self.device_idx}'}): {e}")

        try:
            self.driver_key = str(self.sdr.getDriverKey() or "").lower()
            if "sdrplay" in self.driver_key:
                self.is_sdrplay = True
                self.sample_rate = self._align_rate(self.sample_rate)
        except Exception:
            pass

        rx_dir = getattr(soapy, "SOAPY_SDR_RX", 1)
        cs16_fmt = getattr(soapy, "SOAPY_SDR_CS16", "CS16")

        self.sdr.setSampleRate(rx_dir, 0, float(self.sample_rate))
        self.sdr.setFrequency(rx_dir, 0, float(self.center_freq))
        self._apply_ppm()
        self._apply_gain()
        self._apply_bias_tee()
        if self.antenna:
            try:
                self.sdr.setAntenna(rx_dir, 0, str(self.antenna))
            except Exception:
                pass

        self.rx_stream = self.sdr.setupStream(rx_dir, cs16_fmt, [0])
        self.sdr.activateStream(self.rx_stream)

    def _apply_ppm(self):
        if not self.sdr or not self._soapy:
            return
        rx_dir = getattr(self._soapy, "SOAPY_SDR_RX", 1)
        try:
            self.sdr.setFrequency(rx_dir, 0, "CORR", float(self.ppm))
        except Exception:
            try:
                self.sdr.setFrequencyCorrection(rx_dir, 0, float(self.ppm))
            except Exception:
                pass

    def _apply_gain(self):
        if not self.sdr or not self._soapy:
            return
        rx_dir = getattr(self._soapy, "SOAPY_SDR_RX", 1)
        try:
            if self.gain_tenths == 0:
                self.sdr.setGainMode(rx_dir, 0, True)
            else:
                self.sdr.setGainMode(rx_dir, 0, False)
                if self.is_sdrplay:
                    gains = []
                    try:
                        gains = list(self.sdr.listGains(rx_dir, 0) or [])
                    except Exception:
                        pass
                    if "IFGR" in gains:
                        self.sdr.setGain(rx_dir, 0, "IFGR", float(rsp_gain_db_to_ifgr(self.gain_db)))
                        if self.lna_state is not None and "RFGR" in gains:
                            self.sdr.setGain(rx_dir, 0, "RFGR", float(self.lna_state))
                    else:
                        self.sdr.setGain(rx_dir, 0, float(self.gain_db))
                else:
                    self.sdr.setGain(rx_dir, 0, float(self.gain_db))
        except Exception:
            pass

    def _apply_bias_tee(self):
        if not self.sdr:
            return
        val_str = "true" if self.bias_tee else "false"
        for key in ("biasT_ctrl", "biasT", "biastee"):
            try:
                self.sdr.writeSetting(key, val_str)
                return
            except Exception:
                continue

    def update_hardware_params(self, freq=None, gain=None, ppm=None, bias_tee=None, rate=None):
        if not self.sdr or not self._soapy:
            return
        rx_dir = getattr(self._soapy, "SOAPY_SDR_RX", 1)
        if rate is not None:
            new_r = self._align_rate(int(rate))
            if new_r != self.sample_rate:
                self.sample_rate = new_r
                try:
                    if self.rx_stream is not None:
                        self.sdr.deactivateStream(self.rx_stream)
                    self.sdr.setSampleRate(rx_dir, 0, float(self.sample_rate))
                    self._buffer.clear()
                    if self.rx_stream is not None:
                        self.sdr.activateStream(self.rx_stream)
                except Exception:
                    pass
        if freq is not None and int(freq) != self.center_freq:
            self.center_freq = int(freq)
            try:
                self.sdr.setFrequency(rx_dir, 0, float(self.center_freq))
            except Exception:
                pass
        if gain is not None:
            g_db, g_tenths = parse_gain_value(gain)
            if (g_db, g_tenths) != (self.gain_db, self.gain_tenths):
                self.gain_db, self.gain_tenths = g_db, g_tenths
                self._apply_gain()
        if ppm is not None and int(ppm) != self.ppm:
            self.ppm = int(ppm)
            self._apply_ppm()
        if bias_tee is not None and bool(bias_tee) != self.bias_tee:
            self.bias_tee = bool(bias_tee)
            self._apply_bias_tee()

    def read_exact_bytes(self, byte_count: int) -> bytes:
        if not self.sdr or self.rx_stream is None:
            return b""
        n_samps_req = max(1024, len(self._rx_buf) // 2)
        retries = 0
        while len(self._buffer) < byte_count:
            try:
                sr = self.sdr.readStream(self.rx_stream, [self._rx_buf], n_samps_req, timeoutUs=500000)
                ret = int(getattr(sr, "ret", sr))
            except Exception:
                break
            if ret > 0:
                retries = 0
                self._buffer.extend(self._rx_buf[:ret * 2].tobytes())
            elif ret == 0 or ret == -1:  # timeout / retry
                retries += 1
                if retries > 6:
                    break
            else:
                retries += 1
                if retries > 3:
                    break
        if len(self._buffer) < byte_count:
            res = bytes(self._buffer)
            self._buffer.clear()
            return res
        res = bytes(self._buffer[:byte_count])
        del self._buffer[:byte_count]
        return res

    def close(self):
        if self.sdr:
            if self.rx_stream is not None:
                try:
                    self.sdr.deactivateStream(self.rx_stream)
                except Exception:
                    pass
                try:
                    self.sdr.closeStream(self.rx_stream)
                except Exception:
                    pass
                self.rx_stream = None
            try:
                if hasattr(self.sdr, "close"):
                    self.sdr.close()
            except Exception:
                pass
            self.sdr = None
        self._buffer.clear()


# ---------------------------------------------------------------------------
# Cross-Platform Queue Utilities
# ---------------------------------------------------------------------------
def safe_queue_size(q, default: int = 0) -> int:
    """
    Safely retrieves multiprocessing.Queue size.
    Handles platforms like macOS (Darwin) where POSIX sem_getvalue() is unsupported
    and calling qsize() raises NotImplementedError.
    """
    try:
        return q.qsize()
    except (NotImplementedError, AttributeError, OSError):
        return default


# ---------------------------------------------------------------------------
# Worker Demodulator Process
# ---------------------------------------------------------------------------
def _set_low_worker_priority():
    """Lower demod worker CPU scheduling priority so OS desktop, mouse, and I/Q reader stay responsive."""
    try:
        if os.name == "nt":
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            k32 = ctypes.windll.kernel32
            k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
        else:
            if hasattr(os, "nice"):
                os.nice(15)
            sched_set = getattr(os, "sched_setscheduler", None)
            sched_batch = getattr(os, "SCHED_BATCH", None)
            sched_param = getattr(os, "sched_param", None)
            if sched_set is not None and sched_batch is not None and sched_param is not None:
                sched_set(0, sched_batch, sched_param(0))
    except Exception:
        pass


def native_demod_worker(
    worker_index: int,
    zmq_bind_port: int,
    udp_dest_port: int,
    assigned_channel_list: list,
    initial_center_freq: int,
    input_sample_rate: int,
    max_sync_errors: int,
    data_queue: multiprocessing.Queue,
    control_queue: multiprocessing.Queue,
    metrics_queue: multiprocessing.Queue,
    shutdown_flag: multiprocessing.Event,
    no_rssi: bool = False,
    afc_enabled: bool = False,
    afc_limit_hz: float = 500.0,
    dedup_ttl_sec: float = 1.0,
    filter_ctrl_packets: bool = True,
):
    """
    Dedicated worker process implementing native demodulation & decoding:
    - Channelizes assigned channels using ContinuousChannelizer.
    - Sweeps 12 sampling phases for both FR (192 k) and HR (96 k).
    - Vectorized 64-bit unique word correlation.
    - Viterbi K=7 rate 1/2 header decoding with fast-path header caching.
    - RS(16, 12) de-interleaving and CRC-16/ARC verification supporting up to 350+ bytes.
    - ZeroMQ PUB (MosFET b'I' binary + raw hex + JSON) and UDP datagram broadcasting.
    """
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, AttributeError):
        pass

    _set_low_worker_priority()

    import zmq

    # Setup ZeroMQ Publisher Socket
    zmq_ctx = zmq.Context()
    pub_socket = zmq_ctx.socket(zmq.PUB)
    try:
        import config_loader as _cfg_zmq
        _cfg_zmq.configure_zmq_socket_keepalive(pub_socket, zmq_mod=zmq)
    except Exception:
        pub_socket.setsockopt(zmq.LINGER, 0)
    pub_bound = False
    try:
        pub_socket.bind(f"tcp://*:{zmq_bind_port}")
        pub_bound = True
    except Exception as e:
        metrics_queue.put({
            "type": "error",
            "worker_idx": worker_index,
            "msg": f"Failed to bind ZMQ port {zmq_bind_port}: {e}",
        })

    # Setup UDP Socket
    udp_socket = None
    try:
        udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        udp_socket = None

    active_channels = list(assigned_channel_list)
    current_center_freq = initial_center_freq
    channelizer = ContinuousChannelizer(input_sample_rate)

    # Rolling sample buffers per channel (retaining 200 ms continuous for bursts up to 350+ bytes)
    channel_buffers_fr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
    channel_buffers_hr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
    channel_freq_offsets = {ch: 0.0 for ch in active_channels}
    afc_enabled = bool(afc_enabled)
    afc_limit_hz = abs(float(afc_limit_hz))
    filter_ctrl_packets = bool(filter_ctrl_packets)
    recent_packet_cache = collections.deque(maxlen=250)

    total_bursts_detected = 0
    total_packets_decoded = 0
    total_filtered_packets = 0
    total_dropped_bursts = 0
    total_samples_proc = 0
    total_banks_proc = 0
    total_sync_detected = 0
    total_headers_good = 0
    total_headers_bad = 0
    total_rs_good = 0
    total_rs_bad = 0
    total_crc_good = 0
    total_crc_bad = 0
    peak_burst_rssi = -100.0
    interval_peak_burst_rssi = -100.0
    worker_burst_rssi_history = collections.deque()

    last_reported_sync = 0
    last_reported_hdr_g = 0
    last_reported_hdr_b = 0
    last_reported_rs_g = 0
    last_reported_rs_b = 0
    last_reported_crc_g = 0
    last_reported_crc_b = 0
    last_metrics_time = time.time()

    # Drain any stale startup chunks that accumulated while the worker process was initializing
    while not data_queue.empty():
        try:
            data_queue.get_nowait()
        except queue.Empty:
            break

    try:
        while not shutdown_flag.is_set():
            # 1. Check control queue
            while not control_queue.empty():
                try:
                    req = control_queue.get_nowait()
                    if req.get("cmd") == "update_channels":
                        active_channels = list(req["channels"])
                        current_center_freq = req["center_freq"]
                        channelizer.reset()
                        channel_buffers_fr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                        channel_buffers_hr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                        for c in active_channels:
                            if c not in channel_freq_offsets:
                                channel_freq_offsets[c] = 0.0
                    elif req.get("cmd") == "set_afc":
                        if "enabled" in req:
                            afc_enabled = bool(req["enabled"])
                            if not afc_enabled:
                                for c in channel_freq_offsets:
                                    channel_freq_offsets[c] = 0.0
                        if "limit_hz" in req:
                            afc_limit_hz = abs(float(req["limit_hz"]))
                            for c in channel_freq_offsets:
                                channel_freq_offsets[c] = max(-afc_limit_hz, min(afc_limit_hz, channel_freq_offsets[c]))
                    elif req.get("cmd") == "set_dedup":
                        if "ttl_sec" in req:
                            dedup_ttl_sec = max(0.0, float(req["ttl_sec"]))
                    elif req.get("cmd") == "set_filter":
                        if "enabled" in req:
                            filter_ctrl_packets = bool(req["enabled"])
                    elif req.get("cmd") == "set_max_errors":
                        if "max_errors" in req:
                            max_sync_errors = max(0, int(req["max_errors"]))
                    elif req.get("cmd") == "set_rate":
                        new_rate = int(req.get("rate", channelizer.input_rate))
                        if "center_freq" in req and req["center_freq"] is not None:
                            current_center_freq = int(req["center_freq"])
                        if new_rate != channelizer.input_rate:
                            channelizer = ContinuousChannelizer(new_rate)
                        else:
                            channelizer.reset()
                        channel_buffers_fr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                        channel_buffers_hr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                    elif req.get("cmd") == "reset_peak_rssi":
                        peak_burst_rssi = -100.0
                        interval_peak_burst_rssi = -100.0
                        worker_burst_rssi_history.clear()
                except queue.Empty:
                    break

            # 2. Receive sample bank from reader queue
            try:
                bank_item = data_queue.get(timeout=0.05)
            except queue.Empty:
                continue

            if len(bank_item) >= 5:
                raw_bank, bank_rssi, chunk_rate, chunk_center, sample_format = (
                    bank_item[0], bank_item[1], int(bank_item[2]), int(bank_item[3]), str(bank_item[4] or "u8")
                )
            elif len(bank_item) >= 4:
                raw_bank, bank_rssi, chunk_rate, chunk_center = (
                    bank_item[0], bank_item[1], int(bank_item[2]), int(bank_item[3])
                )
                sample_format = "u8"
            else:
                raw_bank, bank_rssi = bank_item[0], bank_item[1]
                chunk_rate, chunk_center, sample_format = channelizer.input_rate, current_center_freq, "u8"

            if chunk_rate != channelizer.input_rate:
                channelizer = ContinuousChannelizer(chunk_rate)
                channel_buffers_fr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                channel_buffers_hr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
            if chunk_center != current_center_freq:
                current_center_freq = chunk_center
                channelizer.reset()
                channel_buffers_fr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}
                channel_buffers_hr = {ch: np.zeros(0, dtype=np.complex64) for ch in active_channels}

            bps = 4 if sample_format == "s16" else 2
            total_samples_proc += len(raw_bank) // bps
            total_banks_proc += 1
            queue_backlog = safe_queue_size(data_queue, 0)

            # 3. Channelize and demodulate across assigned channels with per-channel frequency offset compensation
            nyquist_guard_hz = channelizer.input_rate * 0.485
            n_chans_assigned = len(active_channels)
            for ch_idx, ch in enumerate(active_channels):
                # Strict Nyquist guard: never alias-decode an out-of-band channel onto another channel
                if abs(itc_channel_frequency(ch) - current_center_freq) > nyquist_guard_hz:
                    continue
                ch_df = channel_freq_offsets.get(ch, 0.0) if afc_enabled else 0.0
                try:
                    y_fr, y_hr = channelizer.channelize(
                        raw_bank, current_center_freq, ch, ch_freq_offset_hz=ch_df, sample_format=sample_format
                    )

                    # Maintain rolling buffer (expanded to 500ms FR / 600ms HR to capture long bursts up to 350+ bytes across chunks)
                    full_fr = np.concatenate([channel_buffers_fr.get(ch, np.zeros(0, dtype=np.complex64)), y_fr])
                    full_hr = np.concatenate([channel_buffers_hr.get(ch, np.zeros(0, dtype=np.complex64)), y_hr])
                    if len(full_fr) > 96000:
                        full_fr = full_fr[-96000:]
                    if len(full_hr) > 57600:
                        full_hr = full_hr[-57600:]
                    channel_buffers_fr[ch] = full_fr
                    channel_buffers_hr[ch] = full_hr
                except MemoryError:
                    # Gracefully shed old burst history on memory pressure without crashing worker
                    channel_buffers_fr.clear()
                    channel_buffers_hr.clear()
                    gc.collect()
                    continue

                # Test both Full-Rate (192 k, sps=12) and Half-Rate (96 k, sps=12)
                rate_modes = [
                    ("FR", full_fr, len(y_fr)),
                    ("HR", full_hr, len(y_hr)),
                ]

                for mode_label, baseband_buf, new_len in rate_modes:
                    if len(baseband_buf) < 144:  # At least 12 symbols
                        continue

                    current_baud = 16000.0 if mode_label == "FR" else 8000.0
                    burst_rssi = compute_signal_power_dbfs(baseband_buf[-new_len:])
                    if burst_rssi > interval_peak_burst_rssi:
                        interval_peak_burst_rssi = burst_rssi
                    if burst_rssi > peak_burst_rssi:
                        peak_burst_rssi = burst_rssi

                    # Load shedding only when deep queue backlog nears capacity (> 72) and burst is at noise floor (< -65 dBFS)
                    if queue_backlog > 72 and burst_rssi < -65.0:
                        total_dropped_bursts += 1
                        continue

                    # Sweep all 12 sampling phases
                    sps = 12
                    for phase_offset in range(sps):
                        bits, diff = demodulate_pi4_dqpsk(
                            baseband_buf,
                            sps,
                            phase_offset,
                            return_diff=True,
                        )
                        if len(bits) < SYNC_WORD_LEN_BITS:
                            continue

                        sync_hits = locate_unique_word_hits(bits, max_sync_errors)
                        total_bursts_detected += len(sync_hits)
                        total_sync_detected += len(sync_hits)

                        for bit_pos, sync_err in sync_hits:
                            sym_pos = bit_pos // 2
                            # Estimate residual frequency offset on unique word
                            if sym_pos + 32 <= len(diff):
                                burst_df, mean_err, is_rev = estimate_sync_frequency_offset(
                                    diff[sym_pos:sym_pos + 32],
                                    baud_rate=current_baud,
                                )
                            else:
                                burst_df, mean_err, is_rev = 0.0, 0.0, False

                            # Pack unique word (64 bits) + header (48 bits) + up to 512 bytes (supporting up to 350+ byte bursts)
                            max_pack_bytes = SYNC_WORD_LEN_BITS + 48 + 512 * 8
                            packed = pack_bit_sequence_msb(bits, bit_pos, max_pack_bytes)
                            is_valid, pkt_type, payload, stage_info = fec_decode_itc_packet(packed, return_details=True)

                            # AFC Fine De-rotation: If initial decode failed and residual phase rotation > 2.3 deg,
                            # attempt fine de-rotation of burst differential symbols
                            if not is_valid and abs(mean_err) > 0.04 and sym_pos + 32 <= len(diff):
                                max_syms = min(len(diff) - sym_pos, 32 + 24 + 512 * 4)
                                diff_slice = diff[sym_pos:sym_pos + max_syms]
                                diff_corrected = diff_slice * np.exp(-1j * mean_err)
                                c_b0 = (diff_corrected.imag > 0.0).astype(np.uint8)
                                c_b1 = (diff_corrected.real < 0.0).astype(np.uint8)
                                c_bits = np.empty(len(c_b0) * 2, dtype=np.uint8)
                                c_bits[0::2] = c_b0
                                c_bits[1::2] = c_b1
                                packed_c = pack_bit_sequence_msb(c_bits, 0, max_pack_bytes)
                                is_valid_c, pkt_type_c, payload_c, stage_info_c = fec_decode_itc_packet(packed_c, return_details=True)
                                if is_valid_c:
                                    is_valid = True
                                    pkt_type = pkt_type_c
                                    payload = payload_c
                                    stage_info = stage_info_c

                            # Update channel's running frequency offset (EMA) on confirmed CRC
                            if afc_enabled and is_valid and stage_info.get("crc_ok"):
                                cur_avg = channel_freq_offsets.get(ch, 0.0)
                                total_df = cur_avg + burst_df
                                channel_freq_offsets[ch] = max(-afc_limit_hz, min(afc_limit_hz, round(0.90 * cur_avg + 0.10 * total_df, 1)))

                            # 1. Header status
                            if not stage_info["header_ok"]:
                                total_headers_bad += 1
                                continue
                            total_headers_good += 1

                            # 2. RS payload status
                            if not stage_info["rs_ok"]:
                                total_rs_bad += 1
                                continue
                            total_rs_good += 1

                            # 3. CRC integrity status
                            if not stage_info["crc_ok"]:
                                total_crc_bad += 1
                                continue
                            total_crc_good += 1

                            if not is_valid or not payload:
                                continue

                            # Deduplication key and 1.0-second expiration check
                            dedup_key = (ch, pkt_type, payload[:20])
                            now_t = time.time()
                            if dedup_ttl_sec > 0:
                                # Clean up expired cache entries older than dedup_ttl_sec (1.0s default)
                                while recent_packet_cache and now_t - recent_packet_cache[0][1] >= dedup_ttl_sec:
                                    recent_packet_cache.popleft()

                                # Suppress duplicates seen within the expiration window (< 1.0s).
                                # After 1.0 second has elapsed, a packet must be emitted even if duplicate is cached.
                                if any(k == dedup_key and now_t - t < dedup_ttl_sec for k, t in recent_packet_cache):
                                    continue
                                recent_packet_cache.append((dedup_key, now_t))

                            total_packets_decoded += 1

                            # MosFET frame structure: b'I' (0x49), length (2 bytes BE), type (1 byte), flags (0x00), payload
                            mosfet_frame = bytes([
                                0x49,
                                (len(payload) >> 8) & 0xFF,
                                len(payload) & 0xFF,
                                pkt_type,
                                0x00,
                            ]) + payload
                            raw_hex_str = mosfet_frame.hex().upper()
                            pure_hex_bytes = raw_hex_str.encode("ascii")

                            # Parse telemetry
                            telemetry = extract_packet_telemetry(pkt_type, payload)

                            # Build metadata JSON
                            eff_ch_offset = channel_freq_offsets.get(ch, 0.0) if afc_enabled else 0.0
                            total_burst_df = round(eff_ch_offset + burst_df, 1)
                            metadata = {
                                "channel": ch,
                                "freq_hz": itc_channel_frequency(ch),
                                "freq_offset_hz": total_burst_df,
                                "ch_avg_offset_hz": round(eff_ch_offset, 1),
                                "rssi_dbfs": round(burst_rssi, 2),
                                "rssi": round(burst_rssi, 2),
                                "snr_db": round(max(0.0, burst_rssi + 45.0), 1),
                                "rate": mode_label,
                                "duplex": "Full-Duplex (32k)" if mode_label == "FR" else "Half-Duplex (16k)",
                                "type": pkt_type,
                                "type_name": telemetry.get("type_name", ""),
                                "sync_errors": sync_err,
                                "length": len(payload),
                                "hex": raw_hex_str,
                                "timestamp": datetime.now().isoformat(),
                                "telemetry": telemetry,
                                "stats": {
                                    "sync_detected": total_sync_detected,
                                    "headers_good": total_headers_good,
                                    "headers_bad": total_headers_bad,
                                    "rs_good": total_rs_good,
                                    "rs_bad": total_rs_bad,
                                    "crc_good": total_crc_good,
                                    "crc_bad": total_crc_bad,
                                },
                            }
                            # Check outbound filter (QSTAT/ACK 0x01, ACQ 0x04, CNTL 0x05):
                            # Filtered packets are still counted in Grabber statistics & telemetry,
                            # but are NOT transmitted over ZMQ or UDP.
                            is_filtered_out = should_filter_outbound_packet(pkt_type, filter_ctrl_packets)
                            if is_filtered_out:
                                total_filtered_packets += 1
                            else:
                                meta_bytes = json.dumps(metadata).encode("utf-8")

                                # Determine ZMQ & UDP payloads according to no_rssi configuration
                                if no_rssi:
                                    hex_output_bytes = pure_hex_bytes
                                    zmq_frames = [mosfet_frame, pure_hex_bytes, meta_bytes]
                                else:
                                    hex_rssi_str = f"{raw_hex_str} RSSI:{burst_rssi:.1f}"
                                    hex_output_bytes = hex_rssi_str.encode("ascii")
                                    rssi_frame = f"RSSI:{burst_rssi:.1f}".encode("ascii")
                                    zmq_frames = [mosfet_frame, hex_output_bytes, meta_bytes, rssi_frame]

                                # 1. Publish to ZMQ PUB socket
                                if pub_socket is not None:
                                    if not pub_bound:
                                        try:
                                            pub_socket.bind(f"tcp://*:{zmq_bind_port}")
                                            pub_bound = True
                                        except Exception:
                                            pass
                                    if pub_bound:
                                        try:
                                            pub_socket.send_multipart(zmq_frames, flags=zmq.NOBLOCK)
                                        except Exception:
                                            pass

                                # 2. Transmit to UDP socket
                                if udp_socket:
                                    try:
                                        udp_socket.sendto(hex_output_bytes + b"\n", ("127.0.0.1", udp_dest_port))
                                    except Exception:
                                        pass

                            # Notify stats queue (always counted in Grabber statistics even when filtered)
                            metrics_queue.put({
                                "type": "packet_event",
                                "worker_idx": worker_index,
                                "channel": ch,
                                "freq_hz": metadata["freq_hz"],
                                "rate": mode_label,
                                "pkt_type": pkt_type,
                                "desc": telemetry.get("type_name", f"Type {pkt_type:#04x}"),
                                "rssi": burst_rssi,
                                "snr": metadata["snr_db"],
                                "sync_errors": sync_err,
                                "length": len(payload),
                                "hex": raw_hex_str,
                                "telemetry": telemetry,
                                "timestamp": metadata["timestamp"],
                                "time_str": datetime.now().strftime("%H:%M:%S.%f")[:-3],
                                "freq_offset_hz": total_burst_df,
                                "filtered": is_filtered_out,
                            })

                # Cooperative CPU yield between channels when queue has ample headroom
                if n_chans_assigned > 1 and ch_idx + 1 < n_chans_assigned and queue_backlog <= 16:
                    time.sleep(0.002)

            # Yield CPU time to OS / UI / SDR reader while queue backlog stays well below overflow
            if queue_backlog <= 16:
                time.sleep(0.012)
            elif queue_backlog <= 48:
                time.sleep(0.004)

            # Periodic worker metrics report with deltas for sliding window
            now = time.time()
            if now - last_metrics_time >= 1.0:
                delta_sync = total_sync_detected - last_reported_sync
                delta_hdr_g = total_headers_good - last_reported_hdr_g
                delta_hdr_b = total_headers_bad - last_reported_hdr_b
                delta_rs_g = total_rs_good - last_reported_rs_g
                delta_rs_b = total_rs_bad - last_reported_rs_b
                delta_crc_g = total_crc_good - last_reported_crc_g
                delta_crc_b = total_crc_bad - last_reported_crc_b

                last_reported_sync = total_sync_detected
                last_reported_hdr_g = total_headers_good
                last_reported_hdr_b = total_headers_bad
                last_reported_rs_g = total_rs_good
                last_reported_rs_b = total_rs_bad
                last_reported_crc_g = total_crc_good
                last_reported_crc_b = total_crc_bad

                if interval_peak_burst_rssi > -99.0:
                    worker_burst_rssi_history.append((now, interval_peak_burst_rssi))
                    interval_peak_burst_rssi = -100.0
                while worker_burst_rssi_history and (now - worker_burst_rssi_history[0][0] > 60.0):
                    worker_burst_rssi_history.popleft()
                peak_burst_rssi = max((x[1] for x in worker_burst_rssi_history), default=-100.0)

                metrics_queue.put({
                    "type": "worker_report",
                    "worker_idx": worker_index,
                    "bursts": total_bursts_detected,
                    "packets": total_packets_decoded,
                    "filtered": total_filtered_packets,
                    "dropped": total_dropped_bursts,
                    "peak_rssi": peak_burst_rssi,
                    "backlog": queue_backlog,
                    "samples_proc": total_samples_proc,
                    "banks_proc": total_banks_proc,
                    "sync_detected": total_sync_detected,
                    "headers_good": total_headers_good,
                    "headers_bad": total_headers_bad,
                    "rs_good": total_rs_good,
                    "rs_bad": total_rs_bad,
                    "crc_good": total_crc_good,
                    "crc_bad": total_crc_bad,
                    "delta_sync": delta_sync,
                    "delta_hdr_g": delta_hdr_g,
                    "delta_hdr_b": delta_hdr_b,
                    "delta_rs_g": delta_rs_g,
                    "delta_rs_b": delta_rs_b,
                    "delta_crc_g": delta_crc_g,
                    "delta_crc_b": delta_crc_b,
                    "channel_freq_offsets": dict(channel_freq_offsets) if afc_enabled else {c: 0.0 for c in channel_freq_offsets},
                })
                last_metrics_time = now

    except KeyboardInterrupt:
        pass
    finally:
        try:
            pub_socket.close()
            zmq_ctx.term()
        except Exception:
            pass
        if udp_socket:
            try:
                udp_socket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# SDR Reader Worker Process
# ---------------------------------------------------------------------------
def sdr_stream_reader_worker(
    stream_kind: str,
    sdr_binary: str,
    host_addr: str,
    tcp_port: int,
    device_num: int,
    initial_center_freq: int,
    sample_rate: int,
    tuner_gain,
    ppm_correction: int,
    chunk_samples: int,
    worker_queues: list,
    control_queue: multiprocessing.Queue,
    metrics_queue: multiprocessing.Queue,
    shutdown_flag: multiprocessing.Event,
    bias_tee: bool = True,
    chroma_port: int = 18099,
    initial_meta: Optional[dict] = None,
    sdr_opts: Optional[dict] = None,
):
    """
    Dedicated SDR reader process:
    Acquires sample chunks from rtl_sdr pipe, stdin, rtl_tcp, pyrtlsdr, SDRplay rsp_tcp,
    or SoapySDR (8-bit u8 or 16-bit s16) and fans them out.
    Optionally publishes gated, non-blocking I/Q snapshots to ApexBOSChroma via ZMQ XPUB
    (zero overhead when no Chroma subscriber is connected).
    """
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, AttributeError):
        pass

    opts = dict(sdr_opts or {})
    stream = None
    center_freq = int(initial_center_freq)
    cur_sample_rate = int(sample_rate)
    gain = tuner_gain
    ppm = int(ppm_correction)
    bias = bool(bias_tee)
    base_chunk_sec = float(chunk_samples) / float(max(192000, cur_sample_rate))
    sample_format = str(opts.get("sample_format") or "auto").strip().lower()
    if sample_format not in ("u8", "s16"):
        sample_format = "u8"
    bytes_per_sample = 4 if sample_format == "s16" else 2
    bytes_per_chunk = chunk_samples * bytes_per_sample

    total_iq_samples = 0
    total_iq_bytes = 0
    total_chunks = 0
    last_reported_chunks = 0
    last_rx_ts = 0.0
    last_reader_report_time = time.time()

    # Optional gated XPUB spectrum tap for ApexBOSChroma (0% load when unsubscribed)
    chroma_ctx = None
    chroma_xpub = None
    chroma_subs = 0
    chroma_pkt_subs = 0
    last_chroma_send = 0.0
    chroma_meta: Dict[str, Any] = dict(initial_meta or {})
    if zmq is not None and chroma_port and int(chroma_port) > 0:
        try:
            chroma_ctx = zmq.Context()
            chroma_xpub = chroma_ctx.socket(zmq.XPUB)
            chroma_xpub.setsockopt(zmq.SNDHWM, 64)
            chroma_xpub.setsockopt(zmq.LINGER, 0)
            chroma_xpub.bind(f"tcp://127.0.0.1:{int(chroma_port)}")
        except Exception:
            if chroma_xpub is not None:
                try:
                    chroma_xpub.close(linger=0)
                except Exception:
                    pass
            chroma_xpub = None

    try:
        if stream_kind == "pipe":
            stream = SubprocessPipeSource(sdr_binary, center_freq, cur_sample_rate, gain, ppm, device_num, bias_tee=bias)
        elif stream_kind == "stdin":
            stream = StandardInputStreamSource()
        elif stream_kind == "tcp":
            stream = DirectRtlTcpSource(host_addr, tcp_port, center_freq, cur_sample_rate, gain, ppm, bias_tee=bias)
        elif stream_kind == "rtlsdr":
            stream = DirectRtlSdrSource(center_freq, cur_sample_rate, gain, ppm, device_num, bias_tee=bias)
        elif stream_kind == "rsptcp":
            stream = DirectRspTcpSource(
                host_addr,
                tcp_port,
                center_freq,
                cur_sample_rate,
                gain,
                ppm,
                bias_tee=bias,
                extended_16bit=bool(opts.get("rsp_extended", False)),
                lna_state=int(opts.get("rsp_lna_state", 0) or 0),
                antenna=opts.get("rsp_antenna"),
                notch=opts.get("rsp_notch"),
                sample_format_override=str(opts.get("sample_format") or "auto"),
            )
            cur_sample_rate = int(stream.sample_rate)
            sample_format = stream.sample_format
            bytes_per_sample = stream.bytes_per_sample
            bytes_per_chunk = chunk_samples * bytes_per_sample
        elif stream_kind == "soapy":
            stream = DirectSoapySdrSource(
                center_freq,
                cur_sample_rate,
                gain,
                ppm,
                device_num,
                bias_tee=bias,
                soapy_args=opts.get("soapy_args"),
                lna_state=opts.get("rsp_lna_state"),
                antenna=opts.get("rsp_antenna"),
            )
            cur_sample_rate = int(stream.sample_rate)
            sample_format = stream.sample_format
            bytes_per_sample = stream.bytes_per_sample
            bytes_per_chunk = chunk_samples * bytes_per_sample

        # Sync actual hardware sample_rate & center_freq back from initialized stream
        if stream is not None:
            actual_sr = getattr(stream, "sample_rate", None)
            actual_cf = getattr(stream, "center_freq", None)
            if actual_sr and int(actual_sr) != cur_sample_rate:
                cur_sample_rate = int(actual_sr)
                dec_f = max(1, cur_sample_rate // 192000)
                target_samps = max(16384, int(round(cur_sample_rate * base_chunk_sec)))
                align = max(256, dec_f * 256)
                target_samps = ((target_samps + align - 1) // align) * align
                bytes_per_chunk = target_samps * bytes_per_sample
            if actual_cf and int(actual_cf) != center_freq:
                center_freq = int(actual_cf)
    except Exception as e:
        metrics_queue.put({
            "type": "error",
            "worker_idx": -1,
            "msg": f"SDR stream init failed ({stream_kind}): {e}",
        })
        shutdown_flag.set()
        return

    g_db, g_tenths = parse_gain_value(gain)
    metrics_queue.put({
        "type": "reader_status",
        "stream": stream_kind,
        "center_freq": center_freq,
        "sample_rate": cur_sample_rate,
        "sample_format": sample_format,
        "gain_db": g_db,
        "gain": g_tenths,
        "ppm": ppm,
        "bias_tee": bias,
    })

    try:
        while not shutdown_flag.is_set():
            # Process hardware command requests
            rf_retuned = False
            while not control_queue.empty():
                try:
                    cmd_obj = control_queue.get_nowait()
                    cmd = cmd_obj.get("cmd")
                    if cmd == "set_freq":
                        new_freq = int(cmd_obj["freq"])
                        if new_freq != center_freq:
                            center_freq = new_freq
                            if stream:
                                stream.update_hardware_params(freq=center_freq)
                                actual_cf = getattr(stream, "center_freq", None)
                                if actual_cf:
                                    center_freq = int(actual_cf)
                            rf_retuned = True
                    elif cmd == "set_rate":
                        new_rate = int(cmd_obj["rate"])
                        new_freq = int(cmd_obj["freq"]) if cmd_obj.get("freq") is not None else center_freq
                        if new_rate != cur_sample_rate or new_freq != center_freq:
                            cur_sample_rate = new_rate
                            center_freq = new_freq
                            if stream:
                                stream.update_hardware_params(freq=center_freq, rate=cur_sample_rate)
                                actual_sr = getattr(stream, "sample_rate", None)
                                actual_cf = getattr(stream, "center_freq", None)
                                if actual_sr:
                                    cur_sample_rate = int(actual_sr)
                                if actual_cf:
                                    center_freq = int(actual_cf)
                            # Keep chunk duration proportional and aligned to 512 bytes & decimation factor
                            dec_f = max(1, cur_sample_rate // 192000)
                            target_samps = max(16384, int(round(cur_sample_rate * base_chunk_sec)))
                            align = max(256, dec_f * 256)
                            target_samps = ((target_samps + align - 1) // align) * align
                            bytes_per_chunk = target_samps * bytes_per_sample
                            rf_retuned = True
                    elif cmd == "set_gain":
                        gain = cmd_obj["gain"]
                        g_db, g_tenths = parse_gain_value(gain)
                        if stream:
                            stream.update_hardware_params(gain=gain)
                    elif cmd == "set_ppm":
                        ppm = int(cmd_obj["ppm"])
                        if stream:
                            stream.update_hardware_params(ppm=ppm)
                    elif cmd == "set_bias_tee":
                        bias = bool(cmd_obj["bias_tee"])
                        if stream:
                            stream.update_hardware_params(bias_tee=bias)
                    elif cmd == "set_meta":
                        meta_upd = cmd_obj.get("meta")
                        if isinstance(meta_upd, dict):
                            chroma_meta.update(meta_upd)
                    elif cmd == "chroma_pkt":
                        if chroma_xpub is not None and (chroma_pkt_subs > 0 or chroma_subs > 0):
                            pkt_meta = cmd_obj.get("meta")
                            if isinstance(pkt_meta, dict):
                                try:
                                    chroma_xpub.send_multipart(
                                        [b"PKT", json.dumps(pkt_meta).encode("utf-8")],
                                        flags=zmq.NOBLOCK,
                                    )
                                except Exception:
                                    pass
                except queue.Empty:
                    break

            if rf_retuned:
                # Drain stale pre-retune banks so demod workers and Chroma never mix old/new tuning
                for q in worker_queues:
                    while True:
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                        except Exception:
                            break
                if stream is not None and stream_kind != "stdin":
                    try:
                        settle_bytes = min(bytes_per_chunk, 32768 * bytes_per_sample)
                        stream.read_exact_bytes(settle_bytes)
                    except Exception:
                        pass
                try:
                    metrics_queue.put({
                        "type": "reader_status",
                        "stream": stream_kind,
                        "center_freq": center_freq,
                        "sample_rate": cur_sample_rate,
                        "sample_format": sample_format,
                        "gain_db": g_db,
                        "gain": g_tenths,
                        "ppm": ppm,
                        "bias_tee": bias,
                    })
                except Exception:
                    pass

            # Drain XPUB subscription events (non-blocking) to track active Chroma listeners
            if chroma_xpub is not None:
                prev_subs = chroma_subs
                while True:
                    try:
                        sub_ev = chroma_xpub.recv(flags=zmq.NOBLOCK)
                        if sub_ev:
                            topic = sub_ev[1:]
                            if sub_ev[0] == 1:
                                if topic in (b"", b"IQ"):
                                    chroma_subs += 1
                                if topic in (b"", b"PKT"):
                                    chroma_pkt_subs += 1
                            elif sub_ev[0] == 0:
                                if topic in (b"", b"IQ"):
                                    chroma_subs = max(0, chroma_subs - 1)
                                if topic in (b"", b"PKT"):
                                    chroma_pkt_subs = max(0, chroma_pkt_subs - 1)
                    except Exception:
                        break
                if chroma_subs != prev_subs:
                    try:
                        metrics_queue.put({"type": "chroma_sub_count", "count": chroma_subs})
                    except Exception:
                        pass

            raw_chunk = stream.read_exact_bytes(bytes_per_chunk)
            if not raw_chunk or len(raw_chunk) < bytes_per_chunk:
                time.sleep(0.01)
                continue

            chunk_len = len(raw_chunk)
            total_iq_bytes += chunk_len
            total_iq_samples += chunk_len // bytes_per_sample
            total_chunks += 1
            now_t = time.time()
            last_rx_ts = now_t

            # Compute chunk RMS power ONLY when Chroma IQ tap has active subscribers
            if chroma_xpub is not None and chroma_subs > 0:
                bank_rssi = compute_signal_power_dbfs(raw_chunk, sample_format=sample_format)
            else:
                bank_rssi = -100.0

            # Fan out to worker queues with deep lossless buffering & MemoryError guard
            tagged_bank = (raw_chunk, bank_rssi, cur_sample_rate, center_freq, sample_format)
            for q in worker_queues:
                try:
                    if q.qsize() > 80:
                        while q.qsize() > 56:
                            try:
                                q.get_nowait()  # Drain stale backlog only near queue capacity
                            except queue.Empty:
                                break
                except (NotImplementedError, AttributeError, OSError):
                    pass

                try:
                    q.put_nowait(tagged_bank)
                except queue.Full:
                    # On platforms where qsize() is unsupported or under deep backlog, drain oldest banks
                    try:
                        for _ in range(8):
                            q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(tagged_bank)
                    except (queue.Full, MemoryError):
                        pass
                except MemoryError:
                    # Gracefully recover from out-of-memory while buffering bursts
                    try:
                        for _ in range(16):
                            q.get_nowait()
                    except queue.Empty:
                        pass
                    gc.collect()
                    try:
                        q.put_nowait(tagged_bank)
                    except Exception:
                        pass

            # Gated non-blocking Chroma IQ snapshot tap (~26 Hz max, strictly skipped if no subscriber)
            if chroma_xpub is not None and chroma_subs > 0 and (now_t - last_chroma_send) >= 0.036:
                last_chroma_send = now_t
                try:
                    # Send up to 65536 IQ samples (131072 B for u8, 262144 B for s16) for low-variance Welch FFT
                    max_tap_bytes = 65536 * bytes_per_sample
                    iq_slice = raw_chunk[-max_tap_bytes:] if chunk_len > max_tap_bytes else raw_chunk
                    tap_meta = dict(chroma_meta) if chroma_meta else {}
                    # Authoritative reader-thread hardware state always wins over cached meta
                    tap_meta.update({
                        "center_freq": center_freq,
                        "sample_rate": cur_sample_rate,
                        "sample_format": sample_format,
                        "ppm": ppm,
                        "gain_db": g_db,
                        "bias_tee": bias,
                        "bank_rssi": round(float(bank_rssi), 2),
                        "timestamp": now_t,
                    })
                    chroma_xpub.send_multipart(
                        [b"IQ", json.dumps(tap_meta).encode("utf-8"), iq_slice],
                        flags=zmq.NOBLOCK,
                    )
                except Exception:
                    pass

            if now_t - last_reader_report_time >= 2.0:
                is_rx = total_chunks > last_reported_chunks
                last_reported_chunks = total_chunks
                try:
                    metrics_queue.put({
                        "type": "reader_report",
                        "samples_read": total_iq_samples,
                        "bytes_read": total_iq_bytes,
                        "chunks_read": total_chunks,
                        "receiving": is_rx,
                        "last_rx_ts": last_rx_ts,
                    })
                except MemoryError:
                    gc.collect()
                last_reader_report_time = now_t

    except KeyboardInterrupt:
        pass
    finally:
        if chroma_xpub is not None:
            try:
                chroma_xpub.close(linger=0)
            except Exception:
                pass
        if chroma_ctx is not None:
            try:
                chroma_ctx.term()
            except Exception:
                pass
        if stream:
            stream.close()


# ---------------------------------------------------------------------------
# Cross-Platform Terminal Support (Windows 11, Linux, macOS)
# ---------------------------------------------------------------------------
def init_cross_platform_terminal(no_color_flag: bool = False) -> bool:
    """
    Initializes terminal capabilities for Windows 10/11, Linux, and macOS.
    Enables ANSI Virtual Terminal Processing on Windows with read-back verification.
    Returns True if ANSI escape sequences (colors, cursor positioning) are supported.
    """
    try:
        import config_loader as _cfg_term
        _use_tui, _use_color, _ = _cfg_term.init_terminal_mode(
            no_tui=False,
            no_color=bool(no_color_flag),
            announce_fallback=False,
        )
        return bool(_use_color)
    except Exception:
        pass

    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if no_color_flag or os.environ.get("NO_COLOR"):
        return False

    if os.name == "nt":
        if not (hasattr(sys.stdout, "isatty") and sys.stdout.isatty()):
            return False
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            h_out = kernel32.GetStdHandle(-11)
            mode = wintypes.DWORD()
            if h_out and h_out != -1 and kernel32.GetConsoleMode(h_out, ctypes.byref(mode)):
                if (mode.value & 0x0004) == 0:
                    kernel32.SetConsoleMode(h_out, mode.value | 0x0004)
                verify = wintypes.DWORD()
                if kernel32.GetConsoleMode(h_out, ctypes.byref(verify)) and (verify.value & 0x0004):
                    return True
        except Exception:
            pass
        return False

    return bool(hasattr(sys.stdout, "isatty") and sys.stdout.isatty()) and (
        str(os.environ.get("TERM") or "").strip().lower() not in ("", "dumb")
    )


# Backwards-compatible alias used by auxiliary demodulators
enable_ansi_colors = init_cross_platform_terminal


class TerminalCommandListener(threading.Thread):
    """
    Cross-platform interactive terminal command listener for Windows 11, Linux, and macOS.
    Reads commands asynchronously from standard input and dispatches them to the application.
    Maintains an active input buffer so screen updates do not erase what the user is typing.
    Compatible with Windows Terminal (ConPTY), CMD, PowerShell, Linux shells, and macOS Terminal.
    """
    def __init__(self, dispatch_fn, shutdown_flag, app=None):
        super().__init__(name="TerminalCommandListener", daemon=True)
        self.dispatch_fn = dispatch_fn
        self.shutdown_flag = shutdown_flag
        self.app = app
        self._buffer = ""
        self._lock = threading.Lock()

    def get_current_buffer(self) -> str:
        with self._lock:
            return self._buffer

    def run(self):
        # Interactive mode under Windows with console TTY
        is_tty = hasattr(sys.stdin, "isatty") and sys.stdin.isatty()
        if sys.platform == "win32" and is_tty:
            import msvcrt
            while not self.shutdown_flag.is_set():
                try:
                    if msvcrt.kbhit():
                        ch = msvcrt.getwch()
                        if ch in ("\r", "\n"):
                            with self._lock:
                                cmd = self._buffer
                                self._buffer = ""
                            if cmd.strip():
                                self.dispatch_fn(cmd.strip())
                        elif ch in ("\x08", "\x7f"):  # Backspace
                            with self._lock:
                                if self._buffer:
                                    self._buffer = self._buffer[:-1]
                        elif ch == "\x03":  # Ctrl+C
                            self.shutdown_flag.set()
                            break
                        elif ch in ("\x00", "\xe0"):  # Extended key prefix (arrows, fn keys)
                            if msvcrt.kbhit():
                                msvcrt.getwch()
                        elif ch in ("q", "Q") and not self._buffer:
                            self.shutdown_flag.set()
                            break
                        elif ch in ("?", "h", "H") and not self._buffer:
                            self.dispatch_fn("h")
                        elif ord(ch) >= 32:
                            with self._lock:
                                self._buffer += ch
                    else:
                        time.sleep(0.05)
                except (EOFError, KeyboardInterrupt):
                    break
                except Exception:
                    time.sleep(0.05)
            return

        # Native Linux / macOS console keyboard listener using termios and tty
        if sys.platform != "win32" and is_tty:
            try:
                import termios
                import tty
                import select
                fd = sys.stdin.fileno()
                old_settings = termios.tcgetattr(fd)
                try:
                    # Put terminal in cbreak mode and disable local echo
                    tty.setcbreak(fd)
                    cbreak_settings = termios.tcgetattr(fd)
                    cbreak_settings[3] &= ~termios.ECHO
                    termios.tcsetattr(fd, termios.TCSADRAIN, cbreak_settings)

                    while not self.shutdown_flag.is_set():
                        try:
                            rlist, _, _ = select.select([sys.stdin], [], [], 0.15)
                            if not rlist:
                                continue
                            ch = sys.stdin.read(1)
                            if not ch:
                                continue

                            if ch in ("\r", "\n"):
                                with self._lock:
                                    cmd = self._buffer.strip()
                                    self._buffer = ""
                                if cmd:
                                    self.dispatch_fn(cmd)
                            elif ch in ("\x08", "\x7f"):  # Backspace
                                with self._lock:
                                    if self._buffer:
                                        self._buffer = self._buffer[:-1]
                            elif ch == "\x03":  # Ctrl+C
                                self.shutdown_flag.set()
                                break
                            elif ch == "\x1b":  # Escape / ANSI sequence (arrow keys, etc.)
                                while True:
                                    r_esc, _, _ = select.select([sys.stdin], [], [], 0.02)
                                    if r_esc:
                                        sys.stdin.read(1)
                                    else:
                                        break
                            elif ch in ("q", "Q") and not self._buffer:
                                self.shutdown_flag.set()
                                break
                            elif ch in ("?", "h", "H") and not self._buffer:
                                self.dispatch_fn("h")
                            elif ord(ch) >= 32:
                                with self._lock:
                                    self._buffer += ch
                        except Exception:
                            time.sleep(0.02)
                finally:
                    try:
                        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                    except Exception:
                        pass
                return
            except Exception:
                pass

        # Fallback line-reading loop for redirected streams, pipes, and non-interactive environments
        eof_count = 0
        while not self.shutdown_flag.is_set():
            try:
                line = sys.stdin.readline()
                if not line:
                    eof_count += 1
                    # Avoid tight spin loop if stdin is closed or redirected from /dev/null
                    if eof_count > 3 and not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
                        time.sleep(0.5)
                        continue
                    time.sleep(0.05)
                    continue
                eof_count = 0
                cmd_line = line.strip()
                if cmd_line:
                    self.dispatch_fn(cmd_line)
            except (EOFError, KeyboardInterrupt):
                break
            except Exception:
                time.sleep(0.05)


# ---------------------------------------------------------------------------
# Lazy PID Auto-Tuner
# ---------------------------------------------------------------------------
class LazyPidAutoTuner:
    """
    Automated Lazy PID Auto-Tuner for ApexBOSGrabber.
    Minimizes combined failure rates in Viterbi header decoding and Reed-Solomon payload correction
    by performing small bounded adjustments in PPM and Tuner Gain.

    Constraints:
    - Adjustments stay strictly within +-4 PPM and +-20 tenths of a dB (2.0 dB) from base settings.
    - Gain tuning is disabled when gain is set to AGC (base_gain_tenths == 0).
    - Evaluates with fast responsive interval (default: 5.0s interval) to allow rapid convergence.
    """
    def __init__(
        self,
        base_ppm: int = 0,
        base_gain_tenths: int = 0,
        enabled: bool = False,
        eval_interval: float = 5.0,
        kp: float = 1.2,
        ki: float = 0.15,
        kd: float = 0.25,
        min_samples: int = 4,
        max_offset_ppm: int = 4,
        max_offset_gain_tenths: int = 20,
    ):
        self.enabled = bool(enabled)
        self.eval_interval = float(eval_interval)
        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.min_samples = int(min_samples)
        self.max_offset_ppm = int(max_offset_ppm)
        self.max_offset_gain_tenths = int(max_offset_gain_tenths)

        self.base_ppm = int(base_ppm)
        self.base_gain_tenths = int(base_gain_tenths)

        # Offsets from base (strictly clamped)
        self.offset_ppm = 0
        self.offset_gain_tenths = 0

        # PID state
        self.integral_error = 0.0
        self.prev_error_rate: Optional[float] = None
        self.last_tune_time = 0.0
        self.last_adjustment_time = 0.0
        self.settling_time = 1.0
        self.last_p = 0.0
        self.last_i = 0.0
        self.last_d = 0.0

        # Search direction and alternation
        self.turn = "ppm"
        self.last_adjusted_param: Optional[str] = None
        self.dir_ppm = 1
        self.dir_gain = 5  # tenths of dB (+0.5 dB)
        self.no_progress_count = 0
        self.last_action_desc = "Initialized"

    def set_base_ppm(self, base_ppm: int):
        self.base_ppm = int(base_ppm)
        self.offset_ppm = 0
        self.prev_error_rate = None
        self.integral_error = 0.0

    def set_base_gain_tenths(self, base_gain_tenths: int):
        self.base_gain_tenths = int(base_gain_tenths)
        self.offset_gain_tenths = 0
        self.prev_error_rate = None
        self.integral_error = 0.0

    def get_effective_ppm(self) -> int:
        return self.base_ppm + self.offset_ppm

    def get_effective_gain_tenths(self) -> int:
        if self.base_gain_tenths == 0:
            return 0
        return self.base_gain_tenths + self.offset_gain_tenths

    def get_pid_terms(self) -> Tuple[float, float, float]:
        """Returns the latest evaluated (P, I, D) terms."""
        return (self.last_p, self.last_i, self.last_d)

    def reset_offsets(self):
        self.offset_ppm = 0
        self.offset_gain_tenths = 0
        self.prev_error_rate = None
        self.integral_error = 0.0
        self.last_p = 0.0
        self.last_i = 0.0
        self.last_d = 0.0
        self.last_adjusted_param = None
        self.last_action_desc = "Offsets reset to base"

    def compute_short_window_demod_fail_rate(self, rolling_deltas, current_time: float) -> Tuple[Optional[float], int, int]:
        """
        Calculates total demod failure rate as percentage of CRC matched packets to total Packet Sync Signatures seen
        over the short sliding window (SHORT_SLIDING_WINDOW_SECONDS).
        Returns (failure_rate_fraction, total_sync_seen, total_crc_matched).
        Returns (None, 0, 0) when 0 sync signatures are seen to prevent false 0.0% failure rate indication.
        """
        short_window = max(self.eval_interval, SHORT_SLIDING_WINDOW_SECONDS)
        settling_window = min(self.settling_time, self.eval_interval * 0.2)
        min_t = current_time - short_window
        if self.last_adjustment_time > 0:
            min_t = max(min_t, self.last_adjustment_time + settling_window)

        recent_records = [d for d in rolling_deltas if d[0] >= min_t]
        if not recent_records and rolling_deltas:
            recent_records = list(rolling_deltas)

        if not recent_records:
            return None, 0, 0

        sync_seen = sum(d[1] for d in recent_records)
        crc_matched = sum(d[6] for d in recent_records)

        if sync_seen == 0:
            return None, 0, 0

        fail_count = max(0, sync_seen - crc_matched)
        fail_rate = fail_count / sync_seen
        return fail_rate, sync_seen, crc_matched

    def step(self, rolling_deltas, current_time: float) -> Optional[dict]:
        """
        Executes one lazy evaluation step.
        Locks onto total demod failure rate over the short sliding window.
        Returns a dict describing adjustments:
        e.g. {"ppm": new_ppm} or {"gain_tenths": new_gain_tenths, "gain_db": new_gain_db}
        or None if no adjustment is made.
        """
        if not self.enabled:
            return None

        if current_time - self.last_tune_time < self.eval_interval:
            return None

        settling_window = min(self.settling_time, self.eval_interval * 0.2)
        if self.last_adjustment_time > 0 and (current_time - self.last_adjustment_time) < settling_window:
            return None

        err_rate, sync_seen, crc_matched = self.compute_short_window_demod_fail_rate(rolling_deltas, current_time)
        if sync_seen == 0 or err_rate is None:
            self.last_p = 0.0
            self.last_i = 0.0
            self.last_d = 0.0
            self.prev_error_rate = None
            self.last_action_desc = "PID stopped (0 sync signatures detected)"
            return None

        if sync_seen < self.min_samples:
            return None

        self.last_tune_time = current_time

        # Update PID terms locking onto demod failure rate (setpoint: 0.0)
        e = err_rate
        dt = self.eval_interval
        self.integral_error = max(-2.0, min(2.0, self.integral_error + e * (dt / 10.0)))

        delta_e = (e - self.prev_error_rate) if self.prev_error_rate is not None else 0.0

        p_term = self.kp * e
        i_term = self.ki * self.integral_error
        d_term = self.kd * delta_e
        pid_u = p_term + i_term + d_term

        self.last_p = round(p_term, 3)
        self.last_i = round(i_term, 3)
        self.last_d = round(d_term, 3)

        # If zero demod failure rate (100% CRC matched), hold current settings
        if e == 0.0:
            self.prev_error_rate = 0.0
            self.last_action_desc = (
                f"Optimal (0.0% demod fail: {crc_matched:,}/{sync_seen:,} CRC matched) "
                f"[P:{self.last_p:+.2f} I:{self.last_i:+.2f} D:{self.last_d:+.2f}]"
            )
            return None

        # Check search gradient feedback on demod failure rate
        if self.prev_error_rate is not None:
            if delta_e > 0.005:
                # Performance degraded: reverse direction of parameter that was modified
                if self.last_adjusted_param == "ppm":
                    self.dir_ppm = -self.dir_ppm
                elif self.last_adjusted_param == "gain":
                    self.dir_gain = -self.dir_gain
                self.no_progress_count = 0
            elif delta_e < -0.005:
                # Performance improved: keep direction
                self.no_progress_count = 0
            else:
                self.no_progress_count += 1
                if self.no_progress_count >= 2:
                    if self.last_adjusted_param == "ppm":
                        self.dir_ppm = -self.dir_ppm
                    elif self.last_adjusted_param == "gain":
                        self.dir_gain = -self.dir_gain
                    self.no_progress_count = 0

        self.prev_error_rate = e

        can_tune_gain = (self.base_gain_tenths > 0)
        target_param = self.turn
        if target_param == "gain" and not can_tune_gain:
            target_param = "ppm"

        adjustment = None

        if target_param == "ppm":
            self.turn = "gain" if can_tune_gain else "ppm"
            step_val = 1 if self.dir_ppm >= 0 else -1
            cand = self.offset_ppm + step_val
            if cand > self.max_offset_ppm:
                cand = self.max_offset_ppm
                self.dir_ppm = -1
            elif cand < -self.max_offset_ppm:
                cand = -self.max_offset_ppm
                self.dir_ppm = 1

            if cand != self.offset_ppm:
                self.offset_ppm = cand
                new_ppm = self.base_ppm + self.offset_ppm
                self.last_adjustment_time = current_time
                self.last_adjusted_param = "ppm"
                self.last_action_desc = (
                    f"PPM -> {new_ppm} (Δ{self.offset_ppm:+d}) | "
                    f"Demod Fail: {err_rate*100:.1f}% ({crc_matched:,}/{sync_seen:,} CRC) "
                    f"[P:{self.last_p:+.2f} I:{self.last_i:+.2f} D:{self.last_d:+.2f}]"
                )
                adjustment = {"ppm": new_ppm}

        elif target_param == "gain" and can_tune_gain:
            self.turn = "ppm"
            step_val = 5 if self.dir_gain >= 0 else -5
            cand = self.offset_gain_tenths + step_val
            if cand > self.max_offset_gain_tenths:
                cand = self.max_offset_gain_tenths
                self.dir_gain = -5
            elif cand < -self.max_offset_gain_tenths:
                cand = -self.max_offset_gain_tenths
                self.dir_gain = 5

            if cand != self.offset_gain_tenths:
                self.offset_gain_tenths = cand
                new_gain_tenths = self.base_gain_tenths + self.offset_gain_tenths
                new_gain_db = round(new_gain_tenths / 10.0, 1)
                self.last_adjustment_time = current_time
                self.last_adjusted_param = "gain"
                delta_db = self.offset_gain_tenths / 10.0
                self.last_action_desc = (
                    f"Gain -> {new_gain_db:.1f} dB (Δ{delta_db:+.1f} dB) | "
                    f"Demod Fail: {err_rate*100:.1f}% ({crc_matched:,}/{sync_seen:,} CRC) "
                    f"[P:{self.last_p:+.2f} I:{self.last_i:+.2f} D:{self.last_d:+.2f}]"
                )
                adjustment = {
                    "gain_tenths": new_gain_tenths,
                    "gain_db": new_gain_db,
                }

        return adjustment


# ---------------------------------------------------------------------------
# Application Controller
# ---------------------------------------------------------------------------
class ApexBOSGrabberApplication:
    def __init__(self, cli_args):
        self.args = cli_args
        req_no_tui = bool(getattr(cli_args, "no_tui", False))
        req_no_color = bool(getattr(cli_args, "no_color", False))
        try:
            import config_loader as _cfg_term
            _use_tui, _use_color, _ = _cfg_term.init_terminal_mode(
                no_tui=req_no_tui,
                no_color=req_no_color,
            )
            self.no_tui = not _use_tui
            self.use_color = _use_color
            self.use_256_color = bool(_use_color and _cfg_term.supports_256_color())
        except Exception:
            _ansi_ok = init_cross_platform_terminal(req_no_color)
            self.use_color = _ansi_ok and (not req_no_color)
            self.no_tui = req_no_tui or (not _ansi_ok)
            self.use_256_color = self.use_color
        self._last_plain_status = ""
        self.sample_rate = cli_args.rate
        self.chunk_size = cli_args.bank_size
        self.gain_db, self.gain_tenths = parse_gain_value(cli_args.gain)
        self.gain = self.gain_tenths
        self.ppm = cli_args.ppm
        self.device = cli_args.device
        self.max_errors = cli_args.max_errors
        self.bias_tee = bool(getattr(cli_args, "bias_tee", 1))
        self.no_rssi = bool(getattr(cli_args, "no_rssi", False))
        self.config_path = getattr(cli_args, "config", None)

        # SDR Source mode
        self.stream_kind = resolve_sdr_stream_kind(cli_args)
        self.sdr_binary = detect_rtl_sdr_executable(cli_args.rtl_sdr_bin)

        # Channels and center frequency
        self.channels, self.locked_channels = load_channel_selection(
            cli_args.chans, cli_args.chans_file, return_locked=True
        )
        self.locked_channels = set(self.locked_channels)
        freqs = [itc_channel_frequency(ch) for ch in self.channels]
        span = max(freqs) - min(freqs) if freqs else 0

        # Determine worker ports:
        # The --procs ports will should be calculated as 18000 + channel_no of the first channel for that process.
        if cli_args.workers is not None and cli_args.workers > 0:
            num_workers = cli_args.workers
            buckets = distribute_channels_across_workers(self.channels, num_workers)
            self.zmq_ports = [18000 + (b[0] if b else 71) for b in buckets] if cli_args.zmq_port is None else [cli_args.zmq_port + i for i in range(num_workers)]
        elif cli_args.procs:
            procs_tokens = [p.strip() for p in str(cli_args.procs).split(",") if p.strip()]
            if len(procs_tokens) == 1 and 1 <= int(procs_tokens[0]) <= 64:
                num_workers = max(1, int(procs_tokens[0]))
                buckets = distribute_channels_across_workers(self.channels, num_workers)
                self.zmq_ports = [18000 + (b[0] if b else 71) for b in buckets]
            elif cli_args.procs == "18071" and self.channels:
                self.zmq_ports = [18000 + self.channels[0]]
            else:
                self.zmq_ports = [int(p) for p in procs_tokens]
        else:
            self.zmq_ports = [18000 + (self.channels[0] if self.channels else 71)]
        self.worker_count = len(self.zmq_ports)
        self.udp_ports = [cli_args.udp_port or p for p in self.zmq_ports]

        # Ensure sample rate is hardware-compliant and gives clean anti-alias margin around all channels:
        # - RTL2832U (pipe, tcp, rtlsdr): 960 kS/s .. 2,496 kS/s (multiples of 192 kS/s)
        # - SDRplay RSP1B/RSP1A/RSPdx/RSPduo (rsptcp, soapy driver=sdrplay): >= 2,112 kS/s
        self.soapy_args = str(getattr(cli_args, "soapy_args", None) or "").strip()
        is_sdrplay_hw = (self.stream_kind == "rsptcp") or (
            self.stream_kind == "soapy" and "sdrplay" in self.soapy_args.lower()
        )
        self._is_sdrplay_hw = is_sdrplay_hw
        if cli_args.rate == DEFAULT_SAMPLE_RATE:
            auto_rate = calculate_required_sample_rate(
                self.channels,
                self.sample_rate,
                stream_kind=self.stream_kind,
                is_sdrplay=is_sdrplay_hw,
                wideband_active=False,
            )
            self.rate_auto_scaled = (auto_rate != self.sample_rate)
            self.sample_rate = auto_rate
        else:
            self.rate_auto_scaled = False
            if self.stream_kind in ("pipe", "tcp", "rtlsdr", "rsptcp", "soapy"):
                min_hardware_rate = RSP_MIN_SAMPLE_RATE if is_sdrplay_hw else 960000
                if self.sample_rate < min_hardware_rate:
                    self.sample_rate = min_hardware_rate
                    self.rate_auto_scaled = True
                elif self.sample_rate % 192000 != 0:
                    self.sample_rate = int(math.ceil(self.sample_rate / 192000.0) * 192000)

        self.center_freq = calculate_optimal_center_freq(self.channels, max_bandwidth=self.sample_rate)
        self.base_sample_rate = int(self.sample_rate)
        self._dynamic_min_base_rate = (
            int(self.sample_rate)
            if (self.stream_kind == "stdin" and cli_args.rate != DEFAULT_SAMPLE_RATE)
            else DEFAULT_SAMPLE_RATE
        )
        self.chroma_port = int(getattr(cli_args, "chroma_port", DEFAULT_CHROMA_IQ_PORT) or 0)
        self.ctrl_port = int(getattr(cli_args, "ctrl_port", DEFAULT_CHROMA_CTRL_PORT) or 0)
        self.wideband_active = False
        self.chroma_sub_count = 0
        self.chroma_last_disconnect_ts = 0.0
        self._ctrl_zmq_ctx = None
        self._ctrl_zmq_rep = None

        # Channels, base channel tracking & inactivity timeout
        self.channel_timeout = float(getattr(cli_args, "channel_timeout", 300.0))
        self.base_channels = set()
        self.start_time = time.time()
        self.last_inactivity_check = self.start_time
        self.channel_last_seen = {ch: self.start_time for ch in self.channels}
        self.channel_last_activity: Dict[int, float] = {}

        # Preserve first channel specified in --chans (or config/default)
        raw_chans_cli = getattr(cli_args, "chans", None)
        first_ch = None
        if raw_chans_cli:
            raw_items = (
                list(raw_chans_cli)
                if isinstance(raw_chans_cli, (list, tuple))
                else str(raw_chans_cli).split(",")
            )
            for item in raw_items:
                item_s = str(item).strip()
                if not item_s:
                    continue
                first_part = item_s.split("-", 1)[0].strip() if "-" in item_s else item_s
                parsed_ch, _ = _parse_channel_token(first_part)
                if parsed_ch is not None:
                    first_ch = parsed_ch
                    break
        if first_ch is not None:
            self.initial_first_channel = first_ch
        elif self.channels:
            self.initial_first_channel = self.channels[0]
        else:
            self.initial_first_channel = 101

        # IPC
        self.shutdown_flag = multiprocessing.Event()
        self.metrics_queue = multiprocessing.Queue()
        self.reader_ctrl_queue = multiprocessing.Queue()
        self.worker_data_queues = [multiprocessing.Queue(maxsize=96) for _ in range(self.worker_count)]
        self.worker_ctrl_queues = [multiprocessing.Queue() for _ in range(self.worker_count)]
        import weakref as _weakref
        self._ipc_finalizer = _weakref.finalize(
            self,
            self._close_ipc_queues,
            self.shutdown_flag,
            [self.metrics_queue, self.reader_ctrl_queue] + list(self.worker_data_queues) + list(self.worker_ctrl_queues),
        )

        # Reader metrics state
        self.reader_samples_read = 0
        self.reader_bytes_read = 0
        self.reader_chunks_read = 0
        self.reader_receiving = False
        self.reader_last_rx_ts = 0.0

        # Sliding window error rate deltas
        self.rolling_deltas = collections.deque()

        # Dashboard metrics state
        self.total_bursts = 0
        self.total_packets = 0
        self.total_filtered_packets = 0
        self.peak_rssi = -100.0
        self.peak_rssi_window = collections.deque()
        self.packet_timestamps = collections.deque()
        self.worker_packet_timestamps = [collections.deque() for _ in range(self.worker_count)]
        self.worker_raw_deltas = [collections.deque() for _ in range(self.worker_count)]
        self.worker_stats = {
            i: {
                "bursts": 0, "dropped": 0, "packets": 0, "peak_rssi": -100.0, "backlog": 0,
                "samples_proc": 0, "banks_proc": 0,
                "sync_detected": 0, "headers_good": 0, "headers_bad": 0,
                "rs_good": 0, "rs_bad": 0, "crc_good": 0, "crc_bad": 0,
            }
            for i in range(self.worker_count)
        }
        self.recent_events = collections.deque(maxlen=15)
        self.channel_freq_offsets: Dict[int, float] = {}
        # Frequency correction (Channel AFC) is disabled by default
        raw_afc = getattr(cli_args, "channel_afc", False)
        if isinstance(raw_afc, str):
            self.afc_enabled = raw_afc.strip().lower() in ("1", "on", "true", "yes", "enable", "start")
        else:
            self.afc_enabled = bool(raw_afc)
        self.afc_limit_hz = abs(float(getattr(cli_args, "afc_limit", 500.0)))
        self.dedup_ttl = float(getattr(cli_args, "dedup_ttl", 1.0))

        # Outbound packet filter for QSTAT/ACK (0x01), ACQ (0x04), CNTL (0x05) - enabled by default
        raw_flt = getattr(cli_args, "filter_ctrl", True)
        if isinstance(raw_flt, str):
            self.filter_ctrl_packets = raw_flt.strip().lower() in ("1", "on", "true", "yes", "enable", "start")
        else:
            self.filter_ctrl_packets = bool(raw_flt)

        # Automatic PPM adjustment based on sliding window average frequency offset (Δf)
        # Enabled by default: evaluates every 7s, adjusting PPM ±1 until |avg Δf| < 100 Hz
        raw_auto_ppm = getattr(cli_args, "auto_ppm", True)
        if isinstance(raw_auto_ppm, str):
            self.auto_ppm_enabled = raw_auto_ppm.strip().lower() in ("1", "on", "true", "yes", "enable", "start")
        else:
            self.auto_ppm_enabled = bool(raw_auto_ppm)
        self.auto_ppm_interval = 7.0
        self.last_auto_ppm_time = self.start_time
        self.packet_df_history = collections.deque(maxlen=2000)

        self.status_banner = f"Initialized ({self.stream_kind.upper()})"
        self.cmd_thread: Optional[TerminalCommandListener] = None

        # Base hardware tuning parameters & Lazy PID Auto-Tuner
        self.base_ppm = self.ppm
        self.base_gain_tenths = self.gain_tenths
        self.base_gain_db = self.gain_db
        auto_tune_flag = bool(getattr(cli_args, "auto_tune", False))
        tune_interval = float(getattr(cli_args, "tune_interval", 5.0))
        self.auto_tuner = LazyPidAutoTuner(
            base_ppm=self.base_ppm,
            base_gain_tenths=self.base_gain_tenths,
            enabled=auto_tune_flag,
            eval_interval=tune_interval,
            max_offset_ppm=4,
            max_offset_gain_tenths=20,
        )

    def get_sliding_window_average_df(self, current_time: float, window_sec: float = 60.0) -> Optional[float]:
        """
        Computes the average measured frequency offset (Δf) across all channels
        for all packets received within the sliding window (default: 60s).
        Returns None if no packets are in the sliding window.
        """
        if not hasattr(self, "packet_df_history"):
            self.packet_df_history = collections.deque(maxlen=2000)
            return None

        cutoff = current_time - window_sec
        while self.packet_df_history and self.packet_df_history[0][0] < cutoff:
            self.packet_df_history.popleft()

        if not self.packet_df_history:
            return None

        return float(np.mean([df for _, df in self.packet_df_history]))

    def step_auto_ppm(self, current_time: float) -> Optional[int]:
        """
        Automatic PPM adjustment based on the sliding window average measured
        frequency offsets for all channels for received packets (Δf).
        Evaluates every 7 seconds:
          - If avg Δf > +100 Hz : reduce PPM by 1
          - If avg Δf < -100 Hz : increase PPM by 1
          - If |avg Δf| <= 100 Hz : keep current PPM (within target deadband)
        """
        if not getattr(self, "auto_ppm_enabled", True):
            return None

        if current_time - self.last_auto_ppm_time < self.auto_ppm_interval:
            return None

        self.last_auto_ppm_time = current_time
        avg_df = self.get_sliding_window_average_df(current_time)
        if avg_df is None:
            return None

        adj = 0
        if avg_df > 100.0:
            adj = -1
        elif avg_df < -100.0:
            adj = +1

        if adj != 0:
            old_ppm = self.ppm
            self.ppm += adj
            self.base_ppm = self.ppm
            if hasattr(self, "auto_tuner") and self.auto_tuner:
                self.auto_tuner.set_base_ppm(self.ppm)
            self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
            self.packet_df_history.clear()
            action = "Reduced" if adj < 0 else "Increased"
            self.status_banner = f"Auto-PPM: avg Δf={avg_df:+.1f} Hz -> {action} PPM by 1 from {old_ppm:+d} to {self.ppm:+d}"
            return adj
        return 0

    def step_auto_tuner(self, current_time: float):
        if not hasattr(self, "auto_tuner") or not self.auto_tuner or not self.auto_tuner.enabled:
            return
        adj = self.auto_tuner.step(self.rolling_deltas, current_time)
        if adj:
            if "ppm" in adj:
                self.ppm = adj["ppm"]
                self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
                self.status_banner = f"Auto-Tune PID: {self.auto_tuner.last_action_desc}"
            elif "gain_tenths" in adj:
                self.gain_tenths = adj["gain_tenths"]
                self.gain_db = adj["gain_db"]
                self.gain = self.gain_tenths
                self.reader_ctrl_queue.put({"cmd": "set_gain", "gain": self.gain_tenths})
                self.reset_peak_rssi()
                self.status_banner = f"Auto-Tune PID: {self.auto_tuner.last_action_desc}"

    def colorize(self, code: str, text: str) -> str:
        return f"{code}{text}{COLOR_RESET}" if self.use_color else text

    def reset_peak_rssi(self):
        """Resets peak RSSI tracking across application, sliding window, and worker processes."""
        self.peak_rssi = -100.0
        if hasattr(self, "peak_rssi_window"):
            self.peak_rssi_window.clear()
        if hasattr(self, "worker_stats"):
            for st in self.worker_stats.values():
                st["peak_rssi"] = -100.0
        if hasattr(self, "worker_ctrl_queues"):
            for q in self.worker_ctrl_queues:
                try:
                    q.put({"cmd": "reset_peak_rssi"})
                except Exception:
                    pass

    def _clear_sliding_windows(self):
        self.rolling_deltas.clear()
        if hasattr(self, "worker_raw_deltas"):
            for q in self.worker_raw_deltas:
                q.clear()
        if hasattr(self, "packet_df_history"):
            self.packet_df_history.clear()
        self.reset_peak_rssi()

    def handle_terminal_input(self, command_line: str):
        raw_cmd = command_line.strip()
        if not raw_cmd:
            return

        # Normalize separators: convert '=' or ':' into space
        normalized = raw_cmd.replace("=", " ").replace(":", " ")
        tokens = normalized.split()
        if not tokens:
            return
        cmd = tokens[0].lower()

        # Handle attached arguments: e.g. "+107", "+141.", "-107", "p12", "p-5", "g42", "b1"
        if cmd.startswith("+") and len(cmd) > 1 and re.match(r"^\d[\d,lpLP\.\-]*$", cmd[1:]):
            tokens = ["+", cmd[1:]] + tokens[1:]
            cmd = "+"
        elif cmd.startswith("-") and len(cmd) > 1 and re.match(r"^\d[\d,lpLP\.\-]*$", cmd[1:]):
            tokens = ["-", cmd[1:]] + tokens[1:]
            cmd = "-"
        elif (cmd.startswith("p") and len(cmd) > 1 and (cmd[1:].isdigit() or (cmd[1] == "-" and cmd[2:].isdigit()))):
            tokens = ["p", cmd[1:]] + tokens[1:]
            cmd = "p"
        elif (cmd.startswith("g") and len(cmd) > 1 and (cmd[1:].replace(".", "").isdigit() or cmd[1:].lower() in ("auto", "agc"))):
            tokens = ["g", cmd[1:]] + tokens[1:]
            cmd = "g"
        elif (cmd.startswith("b") and len(cmd) > 1 and cmd[1:].lower() in ("0", "1", "on", "off", "true", "false")):
            tokens = ["b", cmd[1:]] + tokens[1:]
            cmd = "b"
        elif (cmd.startswith("e") and len(cmd) > 1 and cmd[1:].isdigit()):
            tokens = ["e", cmd[1:]] + tokens[1:]
            cmd = "e"
        elif cmd.startswith("dedup") and len(cmd) > 5 and cmd[5:].replace(".", "").isdigit():
            tokens = ["dedup", cmd[5:]] + tokens[1:]
            cmd = "dedup"

        if cmd in ("p", "ppm") and len(tokens) > 1:
            try:
                new_ppm = int(tokens[1])
                self.ppm = new_ppm
                self.base_ppm = new_ppm
                if hasattr(self, "auto_tuner") and self.auto_tuner:
                    self.auto_tuner.set_base_ppm(new_ppm)
                self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
                self._clear_sliding_windows()  # Reset sliding window on tuner change
                self.status_banner = f"PPM adjusted to {self.ppm} (window reset)"
            except ValueError:
                self.status_banner = f"Invalid PPM value: '{tokens[1]}'"

        elif cmd in ("g", "gain") and len(tokens) > 1:
            try:
                self.gain_db, self.gain_tenths = parse_gain_value(tokens[1])
                self.gain = self.gain_tenths
                self.base_gain_tenths = self.gain_tenths
                self.base_gain_db = self.gain_db
                if hasattr(self, "auto_tuner") and self.auto_tuner:
                    self.auto_tuner.set_base_gain_tenths(self.gain_tenths)
                self.reader_ctrl_queue.put({"cmd": "set_gain", "gain": self.gain})
                self._clear_sliding_windows()  # Reset sliding window on tuner change
                g_lbl = f"{self.gain_db:.1f} dB" if self.gain_tenths > 0 else "AGC"
                self.status_banner = f"Gain adjusted to {g_lbl} (window reset)"
            except ValueError:
                self.status_banner = f"Invalid Gain value: '{tokens[1]}'"

        elif cmd in ("b", "bias") and len(tokens) > 1:
            arg = tokens[1].lower()
            if arg in ("1", "on", "true", "yes", "enable"):
                self.bias_tee = True
            elif arg in ("0", "off", "false", "no", "disable"):
                self.bias_tee = False
            else:
                self.status_banner = f"Invalid bias value: '{tokens[1]}' (use 1/0 or on/off)"
                return
            self.reader_ctrl_queue.put({"cmd": "set_bias_tee", "bias_tee": self.bias_tee})
            self._clear_sliding_windows()  # Reset sliding window on bias change
            self.status_banner = f"Bias tee {'enabled (ON)' if self.bias_tee else 'disabled (OFF)'} (window reset)"

        elif cmd in ("+", "add") and len(tokens) > 1:
            try:
                raw_items = " ".join(tokens[1:]).replace(",", " ").split()
                added_ch = []
                locked_ch = []
                already_active = []
                now_t = time.time()

                for raw in raw_items:
                    raw = raw.strip()
                    if not raw:
                        continue
                    m = re.match(r"^(\d+)([lpLP\.]+)?$", raw)
                    if not m:
                        continue
                    ch = int(m.group(1))
                    is_lock = bool(m.group(2))
                    if is_lock:
                        self.locked_channels.add(ch)
                        locked_ch.append(ch)

                    if ch not in self.channels:
                        added_ch.append(ch)
                        self.channel_last_seen[ch] = now_t
                    else:
                        already_active.append(ch)

                if added_ch:
                    self.channels = sorted(set(self.channels) | set(added_ch))
                    self._update_pipeline_channels()
                    self._clear_sliding_windows()
                    lock_desc = f" (locked: {locked_ch})" if locked_ch else ""
                    self.status_banner = f"Added channel(s): {added_ch}{lock_desc} (re-arranged workers)"
                elif locked_ch:
                    self.status_banner = f"Locked active channel(s): {locked_ch}"
                elif already_active:
                    self.status_banner = f"Channel(s) already active: {already_active}"
                else:
                    self.status_banner = "Invalid channel number(s)"
            except Exception as e:
                self.status_banner = f"Error adding channel: {e}"

        elif cmd in ("-", "del", "remove") and len(tokens) > 1:
            try:
                raw_items = " ".join(tokens[1:]).replace(",", " ").split()
                del_nums = []
                for raw in raw_items:
                    m = re.match(r"^(\d+)", raw.strip())
                    if m:
                        del_nums.append(int(m.group(1)))
                cand_remaining = [c for c in self.channels if c not in del_nums]
                if not cand_remaining:
                    kept = self._pick_channel_to_keep(list(self.channels))
                    cand_remaining = [kept]
                    del_nums = [c for c in del_nums if c != kept]
                self.channels = sorted(cand_remaining)
                for c in del_nums:
                    self.channel_last_seen.pop(c, None)
                    self.base_channels.discard(c)
                    self.locked_channels.discard(c)
                self._update_pipeline_channels()
                self._clear_sliding_windows()
                self.status_banner = f"Removed channel(s): {del_nums} (re-arranged workers)"
            except ValueError:
                self.status_banner = "Invalid channel number"

        elif cmd in ("lock", "pin") and len(tokens) > 1:
            try:
                raw_items = " ".join(tokens[1:]).replace(",", " ").split()
                nums = []
                for raw in raw_items:
                    m = re.match(r"^(\d+)", raw.strip())
                    if m:
                        nums.append(int(m.group(1)))
                for ch in nums:
                    self.locked_channels.add(ch)
                    if ch not in self.channels:
                        self.channels = sorted(self.channels + [ch])
                        self.channel_last_seen[ch] = time.time()
                self._update_pipeline_channels()
                self.status_banner = f"Locked channel(s): {nums}"
            except Exception:
                self.status_banner = "Invalid channel to lock"

        elif cmd in ("unlock", "unpin") and len(tokens) > 1:
            try:
                raw_items = " ".join(tokens[1:]).replace(",", " ").split()
                nums = []
                for raw in raw_items:
                    m = re.match(r"^(\d+)", raw.strip())
                    if m:
                        nums.append(int(m.group(1)))
                for ch in nums:
                    self.locked_channels.discard(ch)
                self.status_banner = f"Unlocked channel(s): {nums}"
            except Exception:
                self.status_banner = "Invalid channel to unlock"

        elif cmd in ("c", "ch", "chans", "channels"):
            now = time.time()
            ch_info = []
            for c in self.channels:
                last_t = self.channel_last_activity.get(c) or self.channel_last_seen.get(c, self.start_time)
                age = max(0, int(now - last_t))
                flags = []
                if c in getattr(self, "locked_channels", set()):
                    flags.append("locked.")
                if c in self.base_channels:
                    flags.append("base*")
                flag_str = f" ({', '.join(flags)})" if flags else ""
                ch_info.append(f"{c}{flag_str} ({age}s ago)")
            self.status_banner = f"Channels ({len(self.channels)}): {', '.join(ch_info)}"

        elif cmd in ("tune", "pid", "autotune", "auto-tune"):
            if not hasattr(self, "auto_tuner") or not self.auto_tuner:
                self.status_banner = "Auto-Tune PID tuner not initialized"
            elif len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("1", "on", "true", "enable", "start"):
                    self.auto_tuner.enabled = True
                    g_lbl = f"{self.base_gain_db:.1f} dB" if self.base_gain_tenths > 0 else "AGC"
                    self.status_banner = f"Auto-Tune PID enabled (Base PPM: {self.base_ppm}, Base Gain: {g_lbl})"
                elif sub in ("0", "off", "false", "disable", "stop"):
                    self.auto_tuner.enabled = False
                    self.auto_tuner.reset_offsets()
                    self.ppm = self.base_ppm
                    self.gain_tenths = self.base_gain_tenths
                    self.gain_db = self.base_gain_db
                    self.gain = self.gain_tenths
                    self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
                    self.reader_ctrl_queue.put({"cmd": "set_gain", "gain": self.gain_tenths})
                    self.reset_peak_rssi()
                    g_lbl = f"{self.base_gain_db:.1f} dB" if self.base_gain_tenths > 0 else "AGC"
                    self.status_banner = f"Auto-Tune PID disabled (restored base PPM: {self.base_ppm}, Gain: {g_lbl})"
                elif sub in ("status", "info"):
                    st = "ON" if self.auto_tuner.enabled else "OFF"
                    d_p = self.ppm - self.base_ppm
                    d_g = (self.gain_tenths - self.base_gain_tenths) / 10.0
                    g_lbl = f"ΔGain: {d_g:+.1f} dB" if self.base_gain_tenths > 0 else "Gain: AGC"
                    p_val, i_val, d_val = self.auto_tuner.get_pid_terms()
                    self.status_banner = (
                        f"Auto-Tune PID: {st} | ΔPPM: {d_p:+d}, {g_lbl} | "
                        f"PID [P: {p_val:+.2f}, I: {i_val:+.2f}, D: {d_val:+.2f}] | "
                        f"{self.auto_tuner.last_action_desc}"
                    )
                elif sub in ("speed", "rate", "interval", "int") and len(tokens) > 2:
                    try:
                        new_iv = max(1.0, float(tokens[2]))
                        self.auto_tuner.eval_interval = new_iv
                        self.status_banner = f"Auto-Tune PID evaluation interval set to {new_iv:.1f}s"
                    except ValueError:
                        self.status_banner = f"Invalid tune interval '{tokens[2]}'"
                elif sub in ("window", "bound", "bounds", "limit", "limits") and len(tokens) > 3:
                    try:
                        ppm_lim = abs(int(tokens[2]))
                        gain_lim = abs(int(tokens[3]))
                        self.auto_tuner.max_offset_ppm = ppm_lim
                        self.auto_tuner.max_offset_gain_tenths = gain_lim
                        self.status_banner = f"Auto-Tune PID bounds set to ±{ppm_lim} PPM, ±{gain_lim/10.0:.1f} dB Gain"
                    except ValueError:
                        self.status_banner = f"Invalid tune bounds parameters"
                else:
                    self.status_banner = f"Invalid tune option '{tokens[1]}'. Use 'tune on', 'tune off', or 'tune interval <sec>'"
            else:
                if self.auto_tuner.enabled:
                    self.auto_tuner.enabled = False
                    self.auto_tuner.reset_offsets()
                    self.ppm = self.base_ppm
                    self.gain_tenths = self.base_gain_tenths
                    self.gain_db = self.base_gain_db
                    self.gain = self.gain_tenths
                    self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
                    self.reader_ctrl_queue.put({"cmd": "set_gain", "gain": self.gain_tenths})
                    self.reset_peak_rssi()
                    g_lbl = f"{self.base_gain_db:.1f} dB" if self.base_gain_tenths > 0 else "AGC"
                    self.status_banner = f"Auto-Tune PID disabled (restored base PPM: {self.base_ppm}, Gain: {g_lbl})"
                else:
                    self.auto_tuner.enabled = True
                    g_lbl = f"{self.base_gain_db:.1f} dB" if self.base_gain_tenths > 0 else "AGC"
                    self.status_banner = f"Auto-Tune PID enabled (Base PPM: {self.base_ppm}, Base Gain: {g_lbl})"

        elif cmd in ("afc", "chafc", "freq", "freq-corr"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("1", "on", "true", "yes", "enable", "start"):
                    self.afc_enabled = True
                    msg = {"cmd": "set_afc", "enabled": True, "limit_hz": self.afc_limit_hz}
                    for q in self.worker_ctrl_queues:
                        q.put(msg)
                    self.status_banner = f"Channel AFC enabled (window: ±{self.afc_limit_hz:.0f} Hz)"
                elif sub in ("0", "off", "false", "no", "disable", "stop"):
                    self.afc_enabled = False
                    self.channel_freq_offsets.clear()
                    msg = {"cmd": "set_afc", "enabled": False}
                    for q in self.worker_ctrl_queues:
                        q.put(msg)
                    self.status_banner = "Channel AFC disabled (offsets reset to 0 Hz)"
                elif sub in ("limit", "window", "max", "win", "cap") and len(tokens) > 2:
                    try:
                        new_lim = abs(float(tokens[2]))
                        self.afc_limit_hz = new_lim
                        msg = {"cmd": "set_afc", "limit_hz": self.afc_limit_hz}
                        for q in self.worker_ctrl_queues:
                            q.put(msg)
                        self.status_banner = f"Channel AFC window set to ±{self.afc_limit_hz:.0f} Hz"
                    except ValueError:
                        self.status_banner = f"Invalid AFC limit '{tokens[2]}'"
                elif sub in ("status", "info"):
                    st = "ON" if self.afc_enabled else "OFF"
                    self.status_banner = f"Channel AFC: {st} (window: ±{self.afc_limit_hz:.0f} Hz, tracking {len(self.channel_freq_offsets)} ch)"
                else:
                    try:
                        new_lim = abs(float(tokens[1]))
                        self.afc_limit_hz = new_lim
                        msg = {"cmd": "set_afc", "limit_hz": self.afc_limit_hz}
                        for q in self.worker_ctrl_queues:
                            q.put(msg)
                        self.status_banner = f"Channel AFC window set to ±{self.afc_limit_hz:.0f} Hz"
                    except ValueError:
                        self.status_banner = f"Invalid AFC option '{tokens[1]}'. Use 'afc on', 'afc off', or 'afc limit <hz>'"
            else:
                if self.afc_enabled:
                    self.afc_enabled = False
                    self.channel_freq_offsets.clear()
                    msg = {"cmd": "set_afc", "enabled": False}
                    for q in self.worker_ctrl_queues:
                        q.put(msg)
                    self.status_banner = "Channel AFC disabled (offsets reset to 0 Hz)"
                else:
                    self.afc_enabled = True
                    msg = {"cmd": "set_afc", "enabled": True, "limit_hz": self.afc_limit_hz}
                    for q in self.worker_ctrl_queues:
                        q.put(msg)
                    self.status_banner = f"Channel AFC enabled (window: ±{self.afc_limit_hz:.0f} Hz)"

        elif cmd in ("dedup", "dup"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("status", "info"):
                    self.status_banner = f"Dedup Window: {self.dedup_ttl:.2f}s"
                else:
                    val_str = tokens[2] if sub in ("window", "ttl", "sec", "win", "limit", "size") and len(tokens) > 2 else tokens[1]
                    try:
                        new_ttl = max(0.0, float(val_str))
                        self.dedup_ttl = new_ttl
                        msg = {"cmd": "set_dedup", "ttl_sec": self.dedup_ttl}
                        for q in self.worker_ctrl_queues:
                            q.put(msg)
                        self.status_banner = f"Dedup window size set to {self.dedup_ttl:.2f}s"
                    except ValueError:
                        self.status_banner = f"Invalid dedup window '{val_str}' (e.g. 'dedup 1.0')"
            else:
                self.status_banner = f"Dedup Window: {self.dedup_ttl:.2f}s (use 'dedup <sec>' to change)"

        elif cmd in ("e", "-e", "err", "errors", "max-errors", "max_errors"):
            if len(tokens) > 1:
                try:
                    new_err = max(0, int(tokens[1]))
                    self.max_errors = new_err
                    for q in self.worker_ctrl_queues:
                        q.put({"cmd": "set_max_errors", "max_errors": new_err})
                    self.status_banner = f"Maximum unique word bit errors (-E) set to {new_err}"
                except ValueError:
                    self.status_banner = f"Invalid error threshold: '{tokens[1]}'"
            else:
                self.status_banner = f"Current max unique word bit errors (-E): {self.max_errors} (use 'e <0-16>' to change)"

        elif cmd in ("autopm", "auto-ppm", "appm", "ppm-afc"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("1", "on", "true", "yes", "enable", "start"):
                    self.auto_ppm_enabled = True
                    self.last_auto_ppm_time = time.time()
                    self.status_banner = "Auto-PPM enabled (target: |Δf| < 100 Hz, 7s interval)"
                elif sub in ("0", "off", "false", "no", "disable", "stop"):
                    self.auto_ppm_enabled = False
                    self.status_banner = "Auto-PPM disabled"
                elif sub in ("status", "info"):
                    st = "ON" if self.auto_ppm_enabled else "OFF"
                    avg_df = self.get_sliding_window_average_df(time.time())
                    avg_str = f"avg Δf: {avg_df:+.1f} Hz" if avg_df is not None else "waiting for packets"
                    self.status_banner = f"Auto-PPM: {st} ({avg_str}, 7s interval, ±100 Hz threshold)"
                else:
                    self.status_banner = f"Invalid option '{tokens[1]}'. Use 'autopm on' or 'autopm off'"
            else:
                if self.auto_ppm_enabled:
                    self.auto_ppm_enabled = False
                    self.status_banner = "Auto-PPM disabled"
                else:
                    self.auto_ppm_enabled = True
                    self.last_auto_ppm_time = time.time()
                    self.status_banner = "Auto-PPM enabled (target: |Δf| < 100 Hz, 7s interval)"

        elif cmd in ("filter", "flt", "filter-ctrl", "filter_ctrl"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("1", "on", "true", "yes", "enable", "start"):
                    self.filter_ctrl_packets = True
                elif sub in ("0", "off", "false", "no", "disable", "stop"):
                    self.filter_ctrl_packets = False
                elif sub in ("status", "info"):
                    st = "ON" if self.filter_ctrl_packets else "OFF"
                    self.status_banner = f"Outbound Filter (0x01/0x04/0x05): {st} ({self.total_filtered_packets:,} filtered, all counted in stats)"
                    return
                else:
                    self.status_banner = f"Invalid filter option '{tokens[1]}'. Use 'filter on' or 'filter off'"
                    return
            else:
                self.filter_ctrl_packets = not self.filter_ctrl_packets
            for q in self.worker_ctrl_queues:
                q.put({"cmd": "set_filter", "enabled": self.filter_ctrl_packets})
            st = "ON (withholding 0x01/0x04/0x05 from ZMQ/UDP; still counted in stats)" if self.filter_ctrl_packets else "OFF (forwarding all packet types)"
            self.status_banner = f"Outbound Filter -> {st}"

        elif cmd in ("scan", "search"):
            self.status_banner = "Channel search: run 'python ApexBOSScanner.py' or 'python ApexBOSGrabber.py --scan'"

        elif cmd in ("q", "quit", "exit"):
            self.shutdown_flag.set()

        elif cmd in ("?", "h", "help"):
            self.status_banner = "Commands: p <ppm> | g <gain|auto> | b <0|1> | e <err> | autopm <on|off> | tune <on|off> | afc <on|off> | dedup <sec> | filter <on|off> | + <ch> | - <ch> | chans | scan | q"

    def _pick_channel_to_keep(self, pool: Optional[List[int]] = None) -> int:
        """
        Picks at least one channel to retain when channels would otherwise be exhausted:
        1. If a locked channel is present in the list, keep that one (preferring 102 if locked).
        2. If 102 is specified in the list, keep that one.
        3. Otherwise keep the last remaining channel that received activity.
        4. If none ever received activity, keep the first channel specified in the --chans command line option.
        """
        candidate_list = list(pool) if pool else list(self.channels)
        locked = getattr(self, "locked_channels", set())
        if 102 in candidate_list and 102 in locked:
            return 102
        for c in candidate_list:
            if c in locked:
                return c

        if 102 in candidate_list:
            return 102

        # Channels in candidate_list that have received activity (seen after start_time or in channel_last_activity)
        active_candidates = []
        for c in candidate_list:
            act_t = max(self.channel_last_activity.get(c, 0.0), self.channel_last_seen.get(c, 0.0))
            if act_t > self.start_time:
                active_candidates.append((c, act_t))

        if active_candidates:
            # Channel with the most recent activity
            active_candidates.sort(key=lambda item: item[1], reverse=True)
            return active_candidates[0][0]

        # If none ever received activity, keep the first channel specified in --chans
        if hasattr(self, "initial_first_channel") and self.initial_first_channel:
            return self.initial_first_channel

        return candidate_list[0] if candidate_list else 101

    def process_packet_channels(self, packet_type: int, telemetry: dict, heard_channel: Optional[int] = None) -> list:
        """
        Inspects base packet's own channel and its channel list, marks them as base-derived,
        and dynamically adds any missing channels to the application, re-arranging workers.
        Returns list of newly added channels.
        """
        now_t = time.time()
        if heard_channel is not None and isinstance(heard_channel, int) and 0 < heard_channel < 255:
            self.channel_last_seen[heard_channel] = now_t
            self.channel_last_activity[heard_channel] = now_t

        base_ch, ch_list = extract_base_packet_channels(packet_type, telemetry)
        base_candidates = set()
        if base_ch is not None:
            base_candidates.add(base_ch)
        for c in ch_list:
            base_candidates.add(c)
        if packet_type == 0x02 and heard_channel is not None and isinstance(heard_channel, int) and 0 < heard_channel < 255:
            base_candidates.add(heard_channel)

        newly_added = []
        if base_candidates:
            self.base_channels.update(base_candidates)
            missing = [c for c in sorted(base_candidates) if c not in self.channels]
            if missing:
                self.channels = sorted(set(self.channels) | set(missing))
                for c in missing:
                    self.channel_last_seen[c] = now_t
                self._update_pipeline_channels()
                self.rolling_deltas.clear()
                self.status_banner = f"Dynamically added base channel(s): {missing} (re-arranged workers)"
                newly_added = missing
        return newly_added

    def check_channel_timeouts(self, current_time: float) -> list:
        """
        Drops channels that have not received a packet within self.channel_timeout,
        unless the channel came from a base or is locked by user. Re-arranges workers if any are dropped.
        Always keeps at least one channel in the list according to retention rules:
        1. Keep locked channels if present.
        2. Keep 102 if present.
        3. Keep the last remaining channel that received activity.
        4. If none ever received activity, keep the first channel specified in --chans.
        Returns list of dropped channels.
        """
        dropped = []
        for c in list(self.channels):
            if c in self.base_channels or c in getattr(self, "locked_channels", set()):
                continue
            last_t = self.channel_last_seen.get(c, self.start_time)
            if current_time - last_t >= self.channel_timeout:
                dropped.append(c)

        if dropped:
            remaining = [c for c in self.channels if c not in dropped]
            if not remaining:
                kept = self._pick_channel_to_keep(list(self.channels))
                remaining = [kept]
                dropped = [c for c in dropped if c != kept]
            if dropped:
                self.channels = sorted(remaining)
                for c in dropped:
                    self.channel_last_seen.pop(c, None)
                self._update_pipeline_channels()
                self.rolling_deltas.clear()
                self.status_banner = f"Dropped inactive channel(s): {dropped} (re-arranged workers)"
        return dropped

    def _update_pipeline_channels(self):
        # Dynamically recalculate the absolute minimum sample rate needed to cover the
        # current active channel list on every channel-list change, while avoiding
        # unnecessary LO retuning when an in-band interior channel is toggled at the same rate.
        is_sdrplay_hw = bool(getattr(self, "_is_sdrplay_hw", False)) or (
            self.stream_kind == "rsptcp"
            or (self.stream_kind == "soapy" and "sdrplay" in str(getattr(self, "soapy_args", "")).lower())
        )
        cur_rate = int(self.sample_rate)
        cur_freq = int(self.center_freq)

        min_base = int(getattr(self, "_dynamic_min_base_rate", DEFAULT_SAMPLE_RATE))
        req_rate = calculate_required_sample_rate(
            self.channels,
            min_base,
            stream_kind=self.stream_kind,
            is_sdrplay=is_sdrplay_hw,
            wideband_active=bool(self.wideband_active),
        )

        if self.stream_kind != "stdin" and req_rate != cur_rate:
            target_rate = int(req_rate)
            if self.wideband_active and channels_fit_in_passband(self.channels, 221000000, target_rate):
                new_freq = 221000000
            else:
                new_freq = calculate_optimal_center_freq(self.channels, max_bandwidth=target_rate)
        elif channels_fit_in_passband(self.channels, cur_freq, cur_rate):
            target_rate = cur_rate
            new_freq = cur_freq
        else:
            target_rate = max(cur_rate, int(req_rate))
            if self.wideband_active and channels_fit_in_passband(self.channels, 221000000, target_rate):
                new_freq = 221000000
            else:
                new_freq = calculate_optimal_center_freq(self.channels, max_bandwidth=target_rate)

        self.rate_auto_scaled = (target_rate != min_base)

        rate_changed = (target_rate != cur_rate)
        freq_changed = (new_freq != cur_freq)
        if rate_changed:
            self.sample_rate = int(target_rate)
            self.center_freq = int(new_freq)
            self.reader_ctrl_queue.put({
                "cmd": "set_rate",
                "rate": self.sample_rate,
                "freq": self.center_freq,
            })
        elif freq_changed:
            self.center_freq = int(new_freq)
            self.reader_ctrl_queue.put({"cmd": "set_freq", "freq": self.center_freq})

        buckets = distribute_channels_across_workers(self.channels, self.worker_count)
        for i, b in enumerate(buckets):
            self.worker_ctrl_queues[i].put({
                "cmd": "update_channels",
                "channels": b,
                "center_freq": self.center_freq,
            })
            if rate_changed:
                self.worker_ctrl_queues[i].put({
                    "cmd": "set_rate",
                    "rate": self.sample_rate,
                    "center_freq": self.center_freq,
                })
        self._push_chroma_meta()

    def _chroma_meta_snapshot(self) -> Dict[str, Any]:
        return {
            "channels": sorted(self.channels),
            "locked_channels": sorted(self.locked_channels),
            "worker_ports": list(self.zmq_ports),
            "wideband": bool(self.wideband_active),
            "base_sample_rate": int(self.base_sample_rate),
            "auto_ppm": bool(getattr(self, "auto_ppm_enabled", True)),
            "auto_tune": bool(getattr(self, "auto_tune_enabled", False)),
            "peak_rssi": round(float(getattr(self, "peak_rssi", -100.0)), 2),
        }

    def _push_chroma_meta(self):
        try:
            self.reader_ctrl_queue.put({"cmd": "set_meta", "meta": self._chroma_meta_snapshot()})
        except Exception:
            pass

    def get_chroma_state_dict(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "stream_kind": self.stream_kind,
            "center_freq": int(self.center_freq),
            "sample_rate": int(self.sample_rate),
            "base_sample_rate": int(self.base_sample_rate),
            "wideband": bool(self.wideband_active),
            "wideband_rate": int(CHROMA_WIDEBAND_RATE),
            "ppm": int(self.ppm),
            "gain_db": float(self.gain_db),
            "gain_tenths": int(self.gain_tenths),
            "bias_tee": bool(self.bias_tee),
            "auto_ppm": bool(getattr(self, "auto_ppm_enabled", True)),
            "auto_tune": bool(getattr(self, "auto_tune_enabled", False)),
            "channels": sorted(self.channels),
            "locked_channels": sorted(self.locked_channels),
            "worker_ports": list(self.zmq_ports),
            "chroma_port": int(self.chroma_port),
            "peak_rssi": round(float(getattr(self, "peak_rssi", -100.0)), 2),
            "total_packets": int(getattr(self, "total_packets", 0)),
        }

    def set_wideband_mode(self, enabled: bool) -> Tuple[bool, str]:
        """Dynamically expands Grabber sample rate to 2.304 MS/s (Ch 97-176) for Chroma, or reverts to minimal rate."""
        enabled = bool(enabled)
        is_sdrplay_hw = bool(getattr(self, "_is_sdrplay_hw", False)) or (
            self.stream_kind == "rsptcp"
            or (self.stream_kind == "soapy" and "sdrplay" in str(getattr(self, "soapy_args", "")).lower())
        )
        if enabled:
            target_rate = calculate_required_sample_rate(
                self.channels,
                self.base_sample_rate,
                stream_kind=self.stream_kind,
                is_sdrplay=is_sdrplay_hw,
                wideband_active=True,
            )
            wb_center = 221000000
            if self.channels and channels_fit_in_passband(self.channels, wb_center, target_rate):
                target_center = wb_center
            else:
                target_center = calculate_optimal_center_freq(self.channels, max_bandwidth=target_rate)
            self.wideband_active = True
        else:
            # Compute minimum safe anti-alias rate for active channels
            target_rate = calculate_required_sample_rate(
                self.channels,
                self.base_sample_rate,
                stream_kind=self.stream_kind,
                is_sdrplay=is_sdrplay_hw,
                wideband_active=False,
            )
            target_center = calculate_optimal_center_freq(self.channels, max_bandwidth=target_rate)
            self.wideband_active = False

        changed = (target_rate != int(self.sample_rate)) or (target_center != int(self.center_freq))
        self.sample_rate = int(target_rate)
        self.center_freq = int(target_center)

        if changed:
            self.reader_ctrl_queue.put({
                "cmd": "set_rate",
                "rate": self.sample_rate,
                "freq": self.center_freq,
            })
            for q in self.worker_ctrl_queues:
                q.put({
                    "cmd": "set_rate",
                    "rate": self.sample_rate,
                    "center_freq": self.center_freq,
                })
            mode_lbl = "WIDEBAND (2.304 MS/s)" if self.wideband_active else f"NATIVE ({self.sample_rate / 1e6:.3f} MS/s)"
            self.status_banner = f"Chroma BW -> {mode_lbl} @ {self.center_freq / 1e6:.4f} MHz"

        self._push_chroma_meta()
        return True, f"Sample rate={self.sample_rate} S/s, center={self.center_freq} Hz"

    def handle_chroma_control_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Processes a JSON control request from ApexBOSChroma (runs on Grabber main loop)."""
        if not isinstance(req, dict):
            return {"ok": False, "error": "Invalid request payload"}
        cmd = str(req.get("cmd") or "").strip().lower()
        try:
            if cmd == "get_state" or cmd == "ping":
                return self.get_chroma_state_dict()
            elif cmd == "set_ppm":
                new_ppm = max(-150, min(150, int(req["ppm"])))
                self.ppm = new_ppm
                self.base_ppm = new_ppm
                self.reader_ctrl_queue.put({"cmd": "set_ppm", "ppm": self.ppm})
                self.status_banner = f"Chroma set PPM -> {self.ppm:+d}"
                self._push_chroma_meta()
                return self.get_chroma_state_dict()
            elif cmd == "set_gain":
                g_val = req["gain"]
                g_db, g_tenths = parse_gain_value(g_val)
                self.gain_db, self.gain_tenths = g_db, g_tenths
                self.base_gain_tenths = g_tenths
                self.reader_ctrl_queue.put({"cmd": "set_gain", "gain": g_val})
                g_lbl = f"{self.gain_db:.1f} dB" if self.gain_tenths > 0 else "AGC"
                self.status_banner = f"Chroma set Gain -> {g_lbl}"
                self._push_chroma_meta()
                return self.get_chroma_state_dict()
            elif cmd == "set_bias_tee":
                self.bias_tee = bool(req["bias_tee"])
                self.reader_ctrl_queue.put({"cmd": "set_bias_tee", "bias_tee": self.bias_tee})
                self.status_banner = f"Chroma set Bias-T -> {'ON' if self.bias_tee else 'OFF'}"
                self._push_chroma_meta()
                return self.get_chroma_state_dict()
            elif cmd == "set_auto_ppm":
                self.auto_ppm_enabled = bool(req["enabled"])
                self.status_banner = f"Chroma set Auto-PPM -> {'ON' if self.auto_ppm_enabled else 'OFF'}"
                self._push_chroma_meta()
                return self.get_chroma_state_dict()
            elif cmd == "set_auto_tune":
                self.auto_tune_enabled = bool(req["enabled"])
                self.status_banner = f"Chroma set Auto-Tune -> {'ON' if self.auto_tune_enabled else 'OFF'}"
                self._push_chroma_meta()
                return self.get_chroma_state_dict()
            elif cmd == "set_wideband":
                self.set_wideband_mode(bool(req.get("enabled", True)))
                return self.get_chroma_state_dict()
            elif cmd == "add_channel":
                ch = int(req["channel"])
                if not (1 <= ch <= 255):
                    return {"ok": False, "error": f"Invalid channel {ch}"}
                if ch not in self.channels:
                    self.channels.append(ch)
                    self.channels.sort()
                    self.channel_last_seen[ch] = time.time()
                if req.get("locked"):
                    self.locked_channels.add(ch)
                self._update_pipeline_channels()
                self.status_banner = f"Chroma added channel {ch}"
                return self.get_chroma_state_dict()
            elif cmd == "remove_channel":
                ch = int(req["channel"])
                if ch in self.channels:
                    if len(self.channels) <= 1:
                        return {"ok": False, "error": "Cannot remove last remaining channel"}
                    self.channels.remove(ch)
                    self.locked_channels.discard(ch)
                    self.channel_last_seen.pop(ch, None)
                    self._update_pipeline_channels()
                    self.status_banner = f"Chroma removed channel {ch}"
                return self.get_chroma_state_dict()
            else:
                return {"ok": False, "error": f"Unknown command: {cmd}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _start_chroma_ctrl_socket(self):
        if zmq is None or not self.ctrl_port or self.ctrl_port <= 0:
            return
        try:
            self._ctrl_zmq_ctx = zmq.Context()
            self._ctrl_zmq_rep = self._ctrl_zmq_ctx.socket(zmq.REP)
            self._ctrl_zmq_rep.setsockopt(zmq.LINGER, 0)
            self._ctrl_zmq_rep.bind(f"tcp://127.0.0.1:{int(self.ctrl_port)}")
        except Exception:
            self._stop_chroma_ctrl_socket()

    def _poll_chroma_ctrl_socket(self):
        if self._ctrl_zmq_rep is None:
            return
        for _ in range(8):
            try:
                raw_req = self._ctrl_zmq_rep.recv(flags=zmq.NOBLOCK)
            except Exception:
                break
            try:
                req = json.loads(raw_req.decode("utf-8"))
                resp = self.handle_chroma_control_request(req)
            except Exception as e:
                resp = {"ok": False, "error": str(e)}
            try:
                self._ctrl_zmq_rep.send(json.dumps(resp).encode("utf-8"), flags=zmq.NOBLOCK)
            except Exception:
                break

    def _stop_chroma_ctrl_socket(self):
        if self._ctrl_zmq_rep is not None:
            try:
                self._ctrl_zmq_rep.close(linger=0)
            except Exception:
                pass
            self._ctrl_zmq_rep = None
        if self._ctrl_zmq_ctx is not None:
            try:
                self._ctrl_zmq_ctx.term()
            except Exception:
                pass
            self._ctrl_zmq_ctx = None

    def process_metrics(self):
        """Processes all pending IPC messages from worker and reader queues."""
        while True:
            try:
                m = self.metrics_queue.get_nowait()
                m_type = m.get("type")
                if m_type == "worker_report":
                    idx = m.get("worker_idx", 0)
                    self.worker_stats[idx] = {
                        "bursts": m.get("bursts", 0),
                        "dropped": m.get("dropped", 0),
                        "packets": m.get("packets", 0),
                        "filtered": m.get("filtered", 0),
                        "peak_rssi": m.get("peak_rssi", -100.0),
                        "backlog": m.get("backlog", 0),
                        "samples_proc": m.get("samples_proc", 0),
                        "banks_proc": m.get("banks_proc", 0),
                        "sync_detected": m.get("sync_detected", 0),
                        "headers_good": m.get("headers_good", 0),
                        "headers_bad": m.get("headers_bad", 0),
                        "rs_good": m.get("rs_good", 0),
                        "rs_bad": m.get("rs_bad", 0),
                        "crc_good": m.get("crc_good", 0),
                        "crc_bad": m.get("crc_bad", 0),
                    }
                    w_peak = m.get("peak_rssi", -100.0)
                    now_t = time.time()
                    if w_peak > -99.0:
                        if hasattr(self, "peak_rssi_window"):
                            self.peak_rssi_window.append((now_t, w_peak))
                            while self.peak_rssi_window and (now_t - self.peak_rssi_window[0][0]) > 60.0:
                                self.peak_rssi_window.popleft()
                            self.peak_rssi = max((x[1] for x in self.peak_rssi_window), default=-100.0)
                        else:
                            if w_peak > self.peak_rssi:
                                self.peak_rssi = w_peak
                    if "channel_freq_offsets" in m:
                        if self.afc_enabled:
                            self.channel_freq_offsets.update(m["channel_freq_offsets"])
                        else:
                            self.channel_freq_offsets.clear()

                    # Record delta in sliding window
                    now_t = time.time()
                    delta_cg = m.get("delta_crc_g", 0)
                    self.rolling_deltas.append((
                        now_t,
                        m.get("delta_sync", 0),
                        m.get("delta_hdr_g", 0),
                        m.get("delta_hdr_b", 0),
                        m.get("delta_rs_g", 0),
                        m.get("delta_rs_b", 0),
                        delta_cg,
                        m.get("delta_crc_b", 0),
                    ))
                    if delta_cg > 0 and hasattr(self, "worker_raw_deltas") and idx < len(self.worker_raw_deltas):
                        self.worker_raw_deltas[idx].append((now_t, delta_cg))

                elif m_type == "reader_report":
                    self.reader_samples_read = m.get("samples_read", 0)
                    self.reader_bytes_read = m.get("bytes_read", 0)
                    self.reader_chunks_read = m.get("chunks_read", 0)
                    self.reader_receiving = bool(m.get("receiving", self.reader_chunks_read > 0))
                    self.reader_last_rx_ts = float(m.get("last_rx_ts", 0.0) or 0.0)

                elif m_type == "packet_event":
                    self.total_packets += 1
                    if m.get("filtered"):
                        self.total_filtered_packets += 1
                        # Forward filtered packet metadata ONLY to Chroma's gated XPUB tap (never to Flux/Engine/UDP)
                        # so Chroma's waterfall shows every decoded signal even when 0x01/0x04/0x05 are filtered outbound.
                        if getattr(self, "chroma_sub_count", 0) > 0 and hasattr(self, "reader_ctrl_queue"):
                            try:
                                ch_i = int(m.get("channel", 0) or 0)
                                rssi_v = round(float(m.get("rssi", -100.0)), 2)
                                self.reader_ctrl_queue.put_nowait({
                                    "cmd": "chroma_pkt",
                                    "meta": {
                                        "channel": ch_i,
                                        "freq_hz": m.get("freq_hz") or (itc_channel_frequency(ch_i) if ch_i > 0 else 0),
                                        "freq_offset_hz": m.get("freq_offset_hz", 0.0),
                                        "rssi_dbfs": rssi_v,
                                        "rssi": rssi_v,
                                        "snr_db": m.get("snr", round(max(0.0, rssi_v + 45.0), 1)),
                                        "rate": m.get("rate", "FR"),
                                        "type": int(m.get("pkt_type", 0) or 0),
                                        "type_name": m.get("desc", ""),
                                        "sync_errors": int(m.get("sync_errors", 0) or 0),
                                        "length": int(m.get("length", 0) or 0),
                                        "hex": m.get("hex", ""),
                                        "timestamp": m.get("timestamp") or datetime.now().isoformat(),
                                        "telemetry": m.get("telemetry") or {},
                                        "filtered": True,
                                    },
                                })
                            except Exception:
                                pass
                    now_t = time.time()
                    self.packet_timestamps.append(now_t)
                    self.worker_packet_timestamps[m["worker_idx"]].append(now_t)
                    self.recent_events.append(m)
                    p_rssi = m.get("rssi")
                    if p_rssi is not None and float(p_rssi) > -99.0:
                        if hasattr(self, "peak_rssi_window"):
                            self.peak_rssi_window.append((now_t, float(p_rssi)))
                            while self.peak_rssi_window and (now_t - self.peak_rssi_window[0][0]) > 60.0:
                                self.peak_rssi_window.popleft()
                            self.peak_rssi = max((x[1] for x in self.peak_rssi_window), default=-100.0)
                        else:
                            if float(p_rssi) > self.peak_rssi:
                                self.peak_rssi = float(p_rssi)
                    if "freq_offset_hz" in m:
                        self.packet_df_history.append((now_t, float(m["freq_offset_hz"])))
                    if "freq_offset_hz" in m and "channel" in m:
                        if self.afc_enabled:
                            self.channel_freq_offsets[m["channel"]] = m["freq_offset_hz"]
                    if "channel" in m and isinstance(m["channel"], int):
                        self.channel_last_activity[m["channel"]] = now_t
                        self.channel_last_seen[m["channel"]] = now_t

                    # Inspect base packet channels & dynamically add missing ones (re-arranges workers)
                    self.process_packet_channels(
                        m.get("pkt_type", 0),
                        m.get("telemetry", {}),
                        heard_channel=m.get("channel")
                    )

                    if getattr(self, "no_tui", False):
                        t_s = m.get("time_str") or datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        ch_s = m.get("channel", "?")
                        rt_s = m.get("rate", "FR")
                        desc_s = m.get("desc", f"0x{int(m.get('pkt_type', 0)):02X}")
                        rssi_s = float(m.get("rssi", -100.0))
                        df_s = float(m.get("freq_offset_hz", 0.0))
                        tel = m.get("telemetry") or {}
                        id_s = tel.get("wiu_id") or tel.get("tid") or tel.get("base_id") or tel.get("emsg_name") or ""
                        id_part = f" | {id_s}" if id_s else ""
                        print(f"[{t_s}] Ch {ch_s} {rt_s} | {desc_s}{id_part} | RSSI:{rssi_s:5.1f} dBFS | dF:{df_s:+6.1f} Hz", flush=True)

                elif m_type == "error":
                    self.status_banner = f"ERROR: {m.get('msg')}"

                elif m_type == "reader_status":
                    g_label = f"{m.get('gain_db', 0):.1f} dB" if m.get('gain_db', 0) > 0 else "AGC"
                    b_label = "Bias:ON" if m.get('bias_tee', False) else "Bias:OFF"
                    self.status_banner = f"SDR {m.get('stream').upper()} active @ {m.get('center_freq')/1e6:.4f} MHz ({g_label}, {b_label})"

                elif m_type == "chroma_sub_count":
                    cnt = int(m.get("count", 0))
                    prev_cnt = self.chroma_sub_count
                    self.chroma_sub_count = cnt
                    if cnt == 0 and prev_cnt > 0:
                        self.chroma_last_disconnect_ts = time.time()
                    elif cnt > 0:
                        self.chroma_last_disconnect_ts = 0.0
            except queue.Empty:
                break

    def _maybe_start_rtl_tcp_server(self):
        """
        In TCP mode, if no rtl_tcp server is listening on a local host:port, launch the rtl_tcp
        executable (user-specified --rtl-tcp-bin, else PATH/workspace) bound to the selected --device.
        """
        host = str(getattr(self.args, "host", "127.0.0.1") or "127.0.0.1")
        port = int(getattr(self.args, "port", 1234) or 1234)
        if check_rtl_tcp_running(host, port):
            return
        if host.strip("[]").lower() not in ("127.0.0.1", "localhost", "::1"):
            return
        exe = getattr(self.args, "rtl_tcp_bin", None)
        if exe and not os.path.isfile(exe):
            print(f"[!] Configured rtl_tcp executable not found: {exe}")
            exe = None
        exe = exe or detect_rtl_tcp_executable()
        if not exe:
            print(f"[!] No rtl_tcp server on {host}:{port} and no rtl_tcp executable found "
                  f"(specify one with --rtl-tcp-bin or re-run the setup wizard).")
            return
        exe_dir = os.path.dirname(os.path.abspath(exe))
        env = os.environ.copy()
        env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
        cmd = [exe, "-a", host.strip("[]"), "-p", str(port), "-d", str(self.device)]
        flags = 0x08000000 if os.name == "nt" else 0
        try:
            self._rtl_tcp_proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, cwd=exe_dir, creationflags=flags,
            )
        except Exception as exc:
            print(f"[!] Failed to start rtl_tcp ({exe}): {exc}")
            return
        for _ in range(30):
            if check_rtl_tcp_running(host, port):
                print(f"[*] Started rtl_tcp ({exe}) on {host}:{port}, device index {self.device}")
                return
            if self._rtl_tcp_proc.poll() is not None:
                print(f"[!] rtl_tcp exited immediately (device {self.device} busy or missing?)")
                self._rtl_tcp_proc = None
                return
            time.sleep(0.2)

    def _maybe_start_rsp_tcp_server(self):
        """
        In RSP-TCP mode (SDRplay RSP1B/RSP1A/RSPdx/RSPduo), if no rsp_tcp server is listening
        on a local host:port, launch rsp_tcp (user-specified --rsp-tcp-bin, else PATH/SDRplay dir).
        """
        host = str(getattr(self.args, "host", "127.0.0.1") or "127.0.0.1")
        port = int(getattr(self.args, "port", 1234) or 1234)
        if check_rtl_tcp_running(host, port):
            return
        if host.strip("[]").lower() not in ("127.0.0.1", "localhost", "::1"):
            return
        exe = getattr(self.args, "rsp_tcp_bin", None)
        if exe and not os.path.isfile(exe):
            print(f"[!] Configured rsp_tcp executable not found: {exe}")
            exe = None
        exe = exe or detect_rsp_tcp_executable()
        if not exe:
            print(f"[!] No rsp_tcp server on {host}:{port} and no rsp_tcp executable found "
                  f"(install SDRplay API v3.15+ & rsp_tcp, or specify --rsp-tcp-bin).")
            return
        exe_dir = os.path.dirname(os.path.abspath(exe))
        env = os.environ.copy()
        env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
        cmd = [exe, "-a", host.strip("[]"), "-p", str(port), "-d", str(self.device), "-s", str(self.sample_rate)]
        if bool(getattr(self.args, "rsp_extended", False)):
            cmd.extend(["-E", "-b", "16"])
        if self.bias_tee:
            cmd.append("-T")
        flags = 0x08000000 if os.name == "nt" else 0
        try:
            self._rtl_tcp_proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, cwd=exe_dir, creationflags=flags,
            )
        except Exception as exc:
            print(f"[!] Failed to start rsp_tcp ({exe}): {exc}")
            return
        for _ in range(35):
            if check_rtl_tcp_running(host, port):
                mode_s = "extended 16-bit (-E)" if getattr(self.args, "rsp_extended", False) else "standard 8-bit"
                print(f"[*] Started rsp_tcp ({exe}) on {host}:{port} [{mode_s}], device #{self.device}")
                return
            if self._rtl_tcp_proc.poll() is not None:
                print(f"[!] rsp_tcp exited immediately (check SDRplay API v3.15+ service & device #{self.device})")
                self._rtl_tcp_proc = None
                return
            time.sleep(0.2)

    def _stop_rtl_tcp_server(self):
        proc = getattr(self, "_rtl_tcp_proc", None)
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self._rtl_tcp_proc = None

    def run(self):
        self._rtl_tcp_proc = None
        if getattr(self.args, "scan_mode", False):
            from ApexBOSScanner import ApexBOSChannelScanner
            scanner = ApexBOSChannelScanner(
                start_ch=getattr(self.args, "start_ch", 97),
                end_ch=getattr(self.args, "end_ch", 176),
                base_ppm=self.ppm,
                gain=self.gain_db,
                device_idx=self.device,
                bias_tee=self.bias_tee,
                probe_duration_sec=getattr(self.args, "dwell", 2.0),
            )
            scanner.run()
            return

        # 0. Check SDR availability before spawning worker processes
        if self.stream_kind == "tcp":
            self._maybe_start_rtl_tcp_server()
        elif self.stream_kind == "rsptcp":
            self._maybe_start_rsp_tcp_server()
        if self.stream_kind == "pipe" and not is_rtl_sdr_available(self.sdr_binary):
            print_sdr_setup_guide()
            sys.exit(1)
        elif self.stream_kind == "soapy":
            ok, err = is_soapysdr_available()
            if not ok:
                print("\n" + "=" * 76)
                print(" [!] ApexBOSGrabber: SoapySDR Mode Error")
                print("=" * 76)
                print(f"Details: {err}\n")
                print("For SDRplay RSP1B via SoapySDR:")
                print("  1. Install official SDRplay API v3.15+.")
                print("  2. Install SoapySDR + SoapySDRPlay3 (Linux/Conda-Forge/PothosSDR).")
                print("  Or use SDRplay's official rsp_tcp with: --rsp-tcp --rate 2304000\n")
                print("=" * 76 + "\n")
                sys.exit(1)
        elif self.stream_kind == "rtlsdr":
            ok, err = is_rtlsdr_package_available()
            if not ok:
                py_cmd = sys.executable or "python"
                print("\n" + "=" * 76)
                print(" [!] ApexBOSGrabber: Direct RTL-SDR Mode Error")
                print("=" * 76)
                print(f"Details: {err}\n")
                print("To install the Python package, run:")
                print(f"    {py_cmd} -m pip install pyrtlsdr\n")
                if os.name == "nt":
                    print("On Windows, pyrtlsdr also requires:")
                    print("  1. 'rtlsdr.dll' and 'libusb-1.0.dll' in your PATH or current directory.")
                    print("  2. WinUSB driver installed for Interface 0 using Zadig (https://zadig.akeo.ie).\n")
                print("=" * 76 + "\n")
                sys.exit(1)

        buckets = distribute_channels_across_workers(self.channels, self.worker_count)

        # 1. Spawn Worker Processes
        workers = []
        for i in range(self.worker_count):
            p = multiprocessing.Process(
                target=native_demod_worker,
                args=(
                    i,
                    self.zmq_ports[i],
                    self.udp_ports[i],
                    buckets[i],
                    self.center_freq,
                    self.sample_rate,
                    self.max_errors,
                    self.worker_data_queues[i],
                    self.worker_ctrl_queues[i],
                    self.metrics_queue,
                    self.shutdown_flag,
                    self.no_rssi,
                    self.afc_enabled,
                    self.afc_limit_hz,
                    self.dedup_ttl,
                    self.filter_ctrl_packets,
                ),
                daemon=True,
            )
            p.start()
            workers.append(p)

        # 2. Spawn SDR Reader Process
        sdr_opts = {
            "rsp_extended": bool(getattr(self.args, "rsp_extended", False)),
            "rsp_lna_state": int(getattr(self.args, "rsp_lna_state", 0) or 0),
            "rsp_antenna": getattr(self.args, "rsp_antenna", None),
            "rsp_notch": getattr(self.args, "rsp_notch", None),
            "soapy_args": str(getattr(self.args, "soapy_args", None) or "").strip(),
            "sample_format": str(getattr(self.args, "sample_format", "auto") or "auto").strip().lower(),
        }
        reader_proc = multiprocessing.Process(
            target=sdr_stream_reader_worker,
            args=(
                self.stream_kind,
                self.sdr_binary,
                getattr(self.args, "host", "127.0.0.1"),
                getattr(self.args, "port", 1234),
                self.device,
                self.center_freq,
                self.sample_rate,
                self.gain_db,
                self.ppm,
                self.chunk_size,
                self.worker_data_queues,
                self.reader_ctrl_queue,
                self.metrics_queue,
                self.shutdown_flag,
                self.bias_tee,
                self.chroma_port,
                self._chroma_meta_snapshot(),
                sdr_opts,
            ),
            daemon=True,
        )
        reader_proc.start()

        # 2b. Start non-blocking Chroma Control ZMQ REP socket
        self._start_chroma_ctrl_socket()

        # 3. Start Command Listener Thread (interactive TUI only)
        if not getattr(self, "no_tui", False) and sys.stdin and sys.stdin.isatty():
            self.cmd_thread = TerminalCommandListener(self.handle_terminal_input, self.shutdown_flag, app=self)
            self.cmd_thread.start()
        else:
            self.cmd_thread = None
            print(
                f"[*] ApexBOSGrabber ({VERSION}) running in plain text scroll mode "
                f"| {self.stream_kind.upper()} @ {self.center_freq/1e6:.4f} MHz "
                f"({self.sample_rate/1e6:.3f} MS/s) | Ch: {self.channels}",
                flush=True,
            )

        last_render = time.time()
        last_plain_hb = last_render
        try:
            while not self.shutdown_flag.is_set():
                self.process_metrics()
                self._poll_chroma_ctrl_socket()

                now = time.time()
                # Auto-revert dynamic wideband mode 8s after last Chroma client disconnects
                if (
                    self.wideband_active
                    and self.chroma_sub_count == 0
                    and self.chroma_last_disconnect_ts > 0.0
                    and (now - self.chroma_last_disconnect_ts) >= 8.0
                ):
                    self.chroma_last_disconnect_ts = 0.0
                    self.set_wideband_mode(False)
                while self.packet_timestamps and now - self.packet_timestamps[0] > 60:
                    self.packet_timestamps.popleft()
                for q in self.worker_packet_timestamps:
                    while q and now - q[0] > 60:
                        q.popleft()
                if hasattr(self, "worker_raw_deltas"):
                    for q in self.worker_raw_deltas:
                        while q and now - q[0][0] > 60:
                            q.popleft()

                # Clean rolling deltas older than sliding window
                while self.rolling_deltas and (now - self.rolling_deltas[0][0]) > SLIDING_WINDOW_SECONDS:
                    self.rolling_deltas.popleft()
                if hasattr(self, "peak_rssi_window"):
                    while self.peak_rssi_window and (now - self.peak_rssi_window[0][0]) > 60.0:
                        self.peak_rssi_window.popleft()
                    if self.peak_rssi_window:
                        self.peak_rssi = max((x[1] for x in self.peak_rssi_window), default=-100.0)
                    else:
                        self.peak_rssi = -100.0

                # Check channel inactivity (drop non-base channels after 5 min timeout, re-arranges workers)
                if now - self.last_inactivity_check >= 1.0:
                    self.last_inactivity_check = now
                    self.check_channel_timeouts(now)

                # Automated lazy PID tuning step
                self.step_auto_tuner(now)

                # Automated PPM adjustment based on sliding window average Δf (7s interval)
                self.step_auto_ppm(now)

                if not getattr(self, "no_tui", False):
                    if now - last_render >= 0.5:
                        self.render_screen(now)
                        last_render = now
                else:
                    if self.status_banner and self.status_banner != getattr(self, "_last_plain_status", ""):
                        self._last_plain_status = self.status_banner
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] Status: {self.status_banner}", flush=True)
                    if (now - last_plain_hb) >= 30.0:
                        last_plain_hb = now
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] Heartbeat | Pkts:{self.total_packets} "
                            f"({len(self.packet_timestamps)}/min) | Peak:{self.peak_rssi:.1f} dBFS | "
                            f"PPM:{self.ppm:+d} | Ch:{self.channels}",
                            flush=True,
                        )

                self.shutdown_flag.wait(0.5)

        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown_flag.set()
            self._stop_chroma_ctrl_socket()
            time.sleep(0.2)
            reader_proc.terminate()
            for p in workers:
                p.terminate()
            self._stop_rtl_tcp_server()
            self.close()
            print(self.colorize(COLOR_YELLOW, "\nApexBOSGrabber pipeline terminated."))

    @staticmethod
    def _close_ipc_queues(shutdown_flag, queues):
        if shutdown_flag is not None:
            try:
                shutdown_flag.set()
            except Exception:
                pass
        for q in queues or ():
            if q is None:
                continue
            try:
                q.close()
            except Exception:
                pass
            try:
                q.cancel_join_thread()
            except Exception:
                pass

    def close(self):
        """Releases multiprocessing IPC queue pipe FDs and feeder threads."""
        qs = [
            getattr(self, "metrics_queue", None),
            getattr(self, "reader_ctrl_queue", None),
        ]
        qs.extend(getattr(self, "worker_data_queues", None) or [])
        qs.extend(getattr(self, "worker_ctrl_queues", None) or [])
        self._close_ipc_queues(getattr(self, "shutdown_flag", None), qs)

    shutdown = close

    @staticmethod
    def split_status_banner(banner: str, max_len: int = 65) -> Tuple[str, str]:
        """
        Splits long status banner into two lines for display on smaller terminal windows.
        Returns (line1, line2). If banner is short, line2 is empty string.
        """
        banner = banner.strip()
        if not banner:
            return "", ""
        if "\n" in banner:
            parts = banner.split("\n", 1)
            return parts[0].strip(), parts[1].strip()
        if len(banner) <= max_len and " | " not in banner:
            return banner, ""

        # Delimiters to try in order of preference
        for sep in (" | ", " -> ", " (use ", " (re-arranged", " (Gain:", " (locked:", " or 'python "):
            if sep in banner:
                idx = -1
                start = 0
                while True:
                    found = banner.find(sep, start)
                    if found == -1:
                        break
                    if 15 <= found <= max_len:
                        idx = found
                    elif found > max_len:
                        if idx == -1:
                            idx = found
                        break
                    start = found + len(sep)
                if idx != -1:
                    p1 = banner[:idx].strip()
                    p2 = banner[idx + (len(sep) if sep == " | " else 0):].strip()
                    return p1, p2

        # Fallback to last space <= max_len
        pos = banner.rfind(" ", 20, max_len)
        if pos != -1:
            return banner[:pos].strip(), banner[pos:].strip()
        return banner[:max_len].strip(), banner[max_len:].strip()

    def render_screen(self, current_time: float):
        if hasattr(self, "worker_raw_deltas"):
            for q in self.worker_raw_deltas:
                while q and current_time - q[0][0] > 60:
                    q.popleft()
        if hasattr(self, "peak_rssi_window"):
            while self.peak_rssi_window and (current_time - self.peak_rssi_window[0][0]) > 60.0:
                self.peak_rssi_window.popleft()
            if self.peak_rssi_window:
                self.peak_rssi = max((x[1] for x in self.peak_rssi_window), default=-100.0)
            else:
                self.peak_rssi = -100.0

        overall_ppm = len(self.packet_timestamps)
        total_b = sum(s["bursts"] for s in self.worker_stats.values())
        total_p = sum(s["packets"] for s in self.worker_stats.values())
        max_backlog = max((s["backlog"] for s in self.worker_stats.values()), default=0)
        total_dropped = sum(s["dropped"] for s in self.worker_stats.values())

        # Cumulative lifetime totals
        life_sync = sum(s.get("sync_detected", 0) for s in self.worker_stats.values())
        life_hdr_g = sum(s.get("headers_good", 0) for s in self.worker_stats.values())
        life_hdr_b = sum(s.get("headers_bad", 0) for s in self.worker_stats.values())
        life_rs_g = sum(s.get("rs_good", 0) for s in self.worker_stats.values())
        life_rs_b = sum(s.get("rs_bad", 0) for s in self.worker_stats.values())
        life_crc_g = sum(s.get("crc_good", 0) for s in self.worker_stats.values())
        life_crc_b = sum(s.get("crc_bad", 0) for s in self.worker_stats.values())

        # Sliding window totals (past 60 seconds)
        win_sync = sum(d[1] for d in self.rolling_deltas)
        win_hdr_g = sum(d[2] for d in self.rolling_deltas)
        win_hdr_b = sum(d[3] for d in self.rolling_deltas)
        win_rs_g = sum(d[4] for d in self.rolling_deltas)
        win_rs_b = sum(d[5] for d in self.rolling_deltas)
        win_crc_g = sum(d[6] for d in self.rolling_deltas)
        win_crc_b = sum(d[7] for d in self.rolling_deltas)

        # Short sliding window totals (past SHORT_SLIDING_WINDOW_SECONDS)
        short_cutoff = current_time - SHORT_SLIDING_WINDOW_SECONDS
        short_deltas = [d for d in self.rolling_deltas if d[0] >= short_cutoff]
        short_sync = sum(d[1] for d in short_deltas)
        short_crc_g = sum(d[6] for d in short_deltas)
        short_matched_pct = (short_crc_g / short_sync * 100.0) if short_sync > 0 else 0.0
        short_demod_fail_pct = max(0.0, 100.0 - short_matched_pct) if short_sync > 0 else None

        # 60s window demod failure and match rate
        win_matched_pct = (win_crc_g / win_sync * 100.0) if win_sync > 0 else 0.0
        win_demod_fail_pct = max(0.0, 100.0 - win_matched_pct) if win_sync > 0 else None

        # Percentage of bad in good: (bad / good) * 100 for sliding window
        hdr_bad_in_good = (win_hdr_b / win_hdr_g * 100.0) if win_hdr_g > 0 else (100.0 if win_hdr_b > 0 else 0.0)
        hdr_tot = win_hdr_g + win_hdr_b
        hdr_err_rate = (win_hdr_b / hdr_tot * 100.0) if hdr_tot > 0 else 0.0

        rs_processed = win_rs_g + win_rs_b
        rs_bad_in_good = (win_rs_b / win_rs_g * 100.0) if win_rs_g > 0 else (100.0 if win_rs_b > 0 else 0.0)
        rs_err_rate = (win_rs_b / rs_processed * 100.0) if rs_processed > 0 else 0.0

        crc_tot = win_crc_g + win_crc_b
        crc_bad_in_good = (win_crc_b / win_crc_g * 100.0) if win_crc_g > 0 else (100.0 if win_crc_b > 0 else 0.0)
        crc_err_rate = (win_crc_b / crc_tot * 100.0) if crc_tot > 0 else 0.0

        # Total I/Q sample statistics
        total_worker_samples = sum(s.get("samples_proc", 0) for s in self.worker_stats.values())
        total_worker_banks = sum(s.get("banks_proc", 0) for s in self.worker_stats.values())

        is_clipping = (self.peak_rssi >= 0.0)
        gain_str = f"{self.gain_db:.1f} dB" if self.gain_db > 0 else "AGC"
        gain_disp = self.colorize(COLOR_RED + COLOR_BOLD, f"{gain_str} [CLIP: GAIN HIGH]") if is_clipping else self.colorize(COLOR_WHITE, gain_str)

        elapsed_sec = int(max(0.0, current_time - self.start_time))
        el_h = elapsed_sec // 3600
        el_m = (elapsed_sec % 3600) // 60
        el_s = elapsed_sec % 60
        elapsed_str = f"{el_h:02d}:{el_m:02d}:{el_s:02d}"

        lines = []
        lines.append(self.colorize(COLOR_CYAN + COLOR_BOLD, "=" * 80))
        lines.append(
            self.colorize(COLOR_CYAN + COLOR_BOLD, f" ApexBOSGrabber ({VERSION}) ")
            + self.colorize(COLOR_DIM, "| Elapsed: ") + self.colorize(COLOR_WHITE + COLOR_BOLD, elapsed_str)
            + self.colorize(COLOR_DIM, " | SDR: ") + self.colorize(COLOR_WHITE + COLOR_BOLD, self.stream_kind.upper())
            + self.colorize(COLOR_DIM, " | Rate: ") + self.colorize(COLOR_WHITE, f"{self.sample_rate} S/s" + (" [AUTO]" if self.rate_auto_scaled else ""))
            + self.colorize(COLOR_DIM, " | Gain: ") + gain_disp
            + self.colorize(COLOR_DIM, " | Bias: ") + self.colorize(COLOR_GREEN if self.bias_tee else COLOR_DIM, "ON" if self.bias_tee else "OFF")
            + self.colorize(COLOR_DIM, " | PPM: ") + self.colorize(COLOR_WHITE, f"{self.ppm}")
            + self.colorize(COLOR_DIM, " | Err: ") + self.colorize(COLOR_YELLOW + COLOR_BOLD, str(self.max_errors))
            + self.colorize(COLOR_DIM, " | Center: ") + self.colorize(COLOR_GREEN, f"{self.center_freq / 1e6:.4f} MHz")
        )
        lines.append(self.colorize(COLOR_CYAN + COLOR_BOLD, "=" * 80))

        # Minimal SDR I/O Flow indicator (updated every ~2s from reader process)
        is_rx_active = (
            getattr(self, "reader_chunks_read", 0) > 0
            and (
                getattr(self, "reader_receiving", False)
                or (current_time - float(getattr(self, "reader_last_rx_ts", 0.0) or 0.0)) < 5.0
            )
        )
        if is_rx_active:
            io_status = self.colorize(COLOR_GREEN + COLOR_BOLD, "RECEIVING SDR I/Q")
            mb_read = float(getattr(self, "reader_bytes_read", 0) or 0) / (1024.0 * 1024.0)
            lines.append(
                f" I/O Flow: [{io_status}] {self.stream_kind.upper()} @ {self.sample_rate / 1e6:.3f} MS/s "
                f"({mb_read:.1f} MB buffered)"
            )
        else:
            io_status = self.colorize(COLOR_YELLOW + COLOR_BOLD, "WAITING FOR SDR DATA")
            lines.append(
                f" I/O Flow: [{io_status}] {self.stream_kind.upper()} @ {self.sample_rate / 1e6:.3f} MS/s"
            )
        if is_clipping:
            rssi_color = COLOR_RED + COLOR_BOLD
            rssi_str = f"{self.peak_rssi:.1f} dBFS [CLIPPING: Gain may be set too high!]"
        else:
            rssi_color = COLOR_MAGENTA + COLOR_BOLD
            rssi_str = f"{self.peak_rssi:.1f} dBFS"
        lines.append(
            f" Bursts: {self.colorize(COLOR_WHITE + COLOR_BOLD, str(total_b))}  "
            f"Pending Banks: {self.colorize(COLOR_GREEN if max_backlog <= 4 else (COLOR_YELLOW if max_backlog <= 12 else COLOR_RED), str(max_backlog))}  "
            f"Peak RSSI: {self.colorize(rssi_color, rssi_str)}  "
            f"Packets: {self.colorize(COLOR_GREEN + COLOR_BOLD, str(total_p))}  "
            f"PPM: {self.colorize(COLOR_GREEN + COLOR_BOLD, str(overall_ppm))} ({self.colorize(COLOR_CYAN, f'Raw: {win_crc_g:,}')})  "
            f"Dropped: {self.colorize(COLOR_RED if total_dropped else COLOR_DIM, str(total_dropped))}"
        )
        if is_clipping:
            lines.append(
                self.colorize(
                    COLOR_RED + COLOR_BOLD,
                    " [!] ADC CLIPPING DETECTED (Peak RSSI >= 0.0 dBFS): Gain may be set too high! Use 'g <gain>' to reduce."
                )
            )
        def _fmt_ch(c):
            s = str(c)
            if c in getattr(self, "locked_channels", set()):
                s += "."
            if c in self.base_channels:
                s += "*"
            return s

        ch_display = ", ".join(_fmt_ch(c) for c in self.channels)
        if len(ch_display) > 55:
            ch_display = ch_display[:52] + "..."
        locked_cnt = len(getattr(self, "locked_channels", set()))
        locked_tag = f", {locked_cnt} locked." if locked_cnt else ""
        lines.append(
            f" Channels ({len(self.channels)} active{locked_tag}, {len(self.base_channels)} base*): "
            f"{self.colorize(COLOR_CYAN, ch_display)}"
        )
        afc_on = getattr(self, "afc_enabled", False)
        if afc_on:
            if hasattr(self, "channel_freq_offsets") and self.channel_freq_offsets:
                active_offsets = [
                    f"{c}: {self.channel_freq_offsets[c]:+.0f}Hz"
                    for c in sorted(self.channel_freq_offsets.keys())
                    if c in self.channels and abs(self.channel_freq_offsets[c]) >= 1.0
                ]
                if active_offsets:
                    offsets_str = ", ".join(active_offsets)
                    if len(offsets_str) > 55:
                        offsets_str = offsets_str[:52] + "..."
                    lines.append(
                        f" Channel AFC Offsets (Δf) : "
                        f"{self.colorize(COLOR_YELLOW, offsets_str)}"
                    )
        else:
            lines.append(
                " Channel AFC Offsets (Δf) : "
                + self.colorize(COLOR_DIM, "[DISABLED - Offsets 0Hz] (use 'afc on' to enable)")
            )

        # Sliding window average measured frequency offset (Δf) across all channels
        avg_df = self.get_sliding_window_average_df(current_time)
        auto_ppm_on = getattr(self, "auto_ppm_enabled", True)
        if avg_df is not None:
            if abs(avg_df) <= 100.0:
                df_color = COLOR_GREEN + COLOR_BOLD
                df_tag = "[OPTIMAL: |Δf| < 100 Hz]"
            elif avg_df > 100.0:
                df_color = COLOR_YELLOW + COLOR_BOLD
                df_tag = "[HIGH: Δf > +100 Hz -> PPM -1]"
            else:
                df_color = COLOR_CYAN + COLOR_BOLD
                df_tag = "[LOW: Δf < -100 Hz -> PPM +1]"
            df_val_str = f"{avg_df:+.1f} Hz"
        else:
            df_color = COLOR_DIM
            df_tag = "[WAITING FOR PACKETS]"
            df_val_str = "-- Hz"

        auto_ppm_badge = self.colorize(COLOR_GREEN + COLOR_BOLD, "ON (7s check)") if auto_ppm_on else self.colorize(COLOR_DIM, "OFF")
        lines.append(
            f" Avg Packet Freq Offset (Δf) : "
            f"{self.colorize(df_color, df_val_str)} {self.colorize(df_color, df_tag)} | "
            f"Auto-PPM: {auto_ppm_badge}"
        )
        lines.append(self.colorize(COLOR_DIM, "-" * 80))

        # Pipeline Statistics & Failure Rates (60s Sliding Window)
        tune_on = self.auto_tuner.enabled if hasattr(self, "auto_tuner") and self.auto_tuner else False
        p_val, i_val, d_val = self.auto_tuner.get_pid_terms() if hasattr(self, "auto_tuner") and self.auto_tuner else (0.0, 0.0, 0.0)
        pid_str = f" [P: {p_val:+.2f}, I: {i_val:+.2f}, D: {d_val:+.2f}]"
        if tune_on:
            d_p = self.ppm - self.base_ppm
            d_g = (self.gain_tenths - self.base_gain_tenths) / 10.0
            g_str = f", ΔG: {d_g:+.1f} dB" if self.base_gain_tenths > 0 else " [Gain: AGC]"
            stop_str = " [STOPPED: NO SYNC]" if short_sync == 0 else ""
            tune_badge = self.colorize(COLOR_GREEN + COLOR_BOLD, f"ON (ΔPPM: {d_p:+d}{g_str}){stop_str}") + self.colorize(COLOR_CYAN, pid_str)
        else:
            tune_badge = self.colorize(COLOR_DIM, "OFF") + self.colorize(COLOR_DIM, pid_str)

        lines.append(
            self.colorize(COLOR_BOLD, f" Pipeline Detection & Decoding Integrity ({int(SLIDING_WINDOW_SECONDS)}s Sliding Window) | Auto-Tune PID: ")
            + tune_badge
            + self.colorize(COLOR_BOLD, ":")
        )
        if self.use_color:
            style = get_failure_rate_bg_and_tag(
                short_demod_fail_pct,
                use_256_color=getattr(self, "use_256_color", True),
            )
            bg_code = style.bg
            status_lbl = style.tag
            status_color = style.status_color
            fg_code = getattr(style, "fg_contrast", COLOR_WHITE + COLOR_BOLD)
            font = get_large_block_font()
            if short_demod_fail_pct is None:
                rate_str = " -- "
                tag_badge = f"{bg_code}{fg_code}   --% [{status_lbl}] {COLOR_RESET}"
            else:
                rate_str = f"{short_demod_fail_pct:5.1f}%"
                tag_badge = f"{bg_code}{fg_code} {short_demod_fail_pct:5.1f}% [{status_lbl}] {COLOR_RESET}"

            rows_num = [
                " ".join(font.get(c, ["   ", "   ", "   "])[r] for c in rate_str)
                for r in range(3)
            ]
            max_w = max(len(r) for r in rows_num)

            r0_num = f"{bg_code}{fg_code} {rows_num[0].ljust(max_w)} {COLOR_RESET}"
            r1_num = f"{bg_code}{fg_code} {rows_num[1].ljust(max_w)} {COLOR_RESET}"
            r2_num = f"{bg_code}{fg_code} {rows_num[2].ljust(max_w)} {COLOR_RESET}"

            r0_text = f"{self.colorize(COLOR_BOLD, 'Total Demod Failure Rate:')} {tag_badge}"
            if short_sync > 0:
                r1_text = (
                    f"{int(SHORT_SLIDING_WINDOW_SECONDS)}s Short Window: {self.colorize(COLOR_WHITE + COLOR_BOLD, f'{short_crc_g:,}')}/"
                    f"{self.colorize(COLOR_WHITE + COLOR_BOLD, f'{short_sync:,}')} CRC/Sync "
                    f"({self.colorize(COLOR_GREEN if short_matched_pct >= 90 else COLOR_YELLOW, f'{short_matched_pct:5.1f}% match')})"
                )
            else:
                r1_text = (
                    f"{int(SHORT_SLIDING_WINDOW_SECONDS)}s Short Window: {self.colorize(COLOR_DIM, f'{short_crc_g:,}/{short_sync:,} CRC/Sync (--.-% match)')}"
                )

            if win_sync > 0:
                r2_text = (
                    f"60s Total Window: {self.colorize(COLOR_WHITE, f'{win_demod_fail_pct:5.1f}% fail')} "
                    f"({win_crc_g:,}/{win_sync:,}) | {self.colorize(COLOR_DIM, 'PID Setpoint: 0.0%')}"
                )
            else:
                r2_text = (
                    f"60s Total Window: {self.colorize(COLOR_DIM, '--.-% fail (0/0)')} | {self.colorize(COLOR_DIM, 'PID: STOPPED (NO SYNC)')}"
                )

            lines.append(f"  {r0_num}  {r0_text}")
            lines.append(f"  {r1_num}  {r1_text}")
            lines.append(f"  {r2_num}  {r2_text}")
        else:
            if short_demod_fail_pct is None:
                lines.append(
                    f"  Total Demod Failure Rate : "
                    f"[ -- ] "
                    f"({int(SHORT_SLIDING_WINDOW_SECONDS)}s: {short_crc_g:,}/{short_sync:,} CRC/Sync, --.-% match) | "
                    f"60s: --.-% ({win_crc_g:,}/{win_sync:,}) | PID: STOPPED (NO SYNC)"
                )
            else:
                lines.append(
                    f"  Total Demod Failure Rate : "
                    f"[{short_demod_fail_pct:5.1f}%] "
                    f"({int(SHORT_SLIDING_WINDOW_SECONDS)}s: {short_crc_g:,}/{short_sync:,} CRC/Sync, {short_matched_pct:5.1f}% match) | "
                    f"60s: {win_demod_fail_pct:5.1f}% ({win_crc_g:,}/{win_sync:,})"
                )
        lines.append(
            f"  Packet Sync Signatures   : {self.colorize(COLOR_WHITE + COLOR_BOLD, f'{win_sync:,}')} detected (window)  |  "
            f"Lifetime: {self.colorize(COLOR_DIM, f'{life_sync:,}')}"
        )
        lines.append(
            f"  Viterbi Headers Decoded  : Good: {self.colorize(COLOR_GREEN, f'{win_hdr_g:,}')}  | "
            f"Failures: {self.colorize(COLOR_RED if win_hdr_b else COLOR_DIM, f'{win_hdr_b:,}')}  | "
            f"Bad in Good: {self.colorize(COLOR_YELLOW if hdr_bad_in_good > 5 else COLOR_GREEN, f'{hdr_bad_in_good:5.1f}%')} "
            f"({hdr_err_rate:4.1f}% failure rate)"
        )
        lines.append(
            f"  RS Payloads Processed    : Good: {self.colorize(COLOR_GREEN, f'{win_rs_g:,}')}  | "
            f"Failures: {self.colorize(COLOR_RED if win_rs_b else COLOR_DIM, f'{win_rs_b:,}')}  | "
            f"Bad in Good: {self.colorize(COLOR_YELLOW if rs_bad_in_good > 5 else COLOR_GREEN, f'{rs_bad_in_good:5.1f}%')} "
            f"({rs_err_rate:4.1f}% of {rs_processed:,} processed)"
        )
        lines.append(
            f"  CRC Matched Integrity    : Good: {self.colorize(COLOR_GREEN, f'{win_crc_g:,}')}  | "
            f"Failures: {self.colorize(COLOR_RED if win_crc_b else COLOR_DIM, f'{win_crc_b:,}')}  | "
            f"Bad in Good: {self.colorize(COLOR_YELLOW if crc_bad_in_good > 5 else COLOR_GREEN, f'{crc_bad_in_good:5.1f}%')} "
            f"({crc_err_rate:4.1f}% failure rate)"
        )
        lines.append(
            f"  Packets per Minute Rate  : "
            f"Unique: {self.colorize(COLOR_GREEN + COLOR_BOLD, f'{overall_ppm:,}')} Pkts/m (dedup)  |  "
            f"Raw Demod: {self.colorize(COLOR_CYAN + COLOR_BOLD, f'{win_crc_g:,}')} Pkts/m (pre-dedup)"
        )
        flt_on = bool(getattr(self, "filter_ctrl_packets", True))
        flt_cnt = int(getattr(self, "total_filtered_packets", 0))
        flt_badge = (
            self.colorize(COLOR_CYAN + COLOR_BOLD, f"ON ({flt_cnt:,} filtered)")
            if flt_on
            else self.colorize(COLOR_DIM, f"OFF ({flt_cnt:,} filtered)")
        )
        lines.append(
            f"  Lifetime Unique Packets  : "
            f"{self.colorize(COLOR_WHITE + COLOR_BOLD, f'{total_p:,}')} (deduplicated)  |  "
            f"Filter 0x01/04/05: {flt_badge}"
        )
        lines.append(self.colorize(COLOR_DIM, "-" * 80))

        # Per-Process Table
        table_hdr = " Proc | ZMQ Port | Chns           | Sync         | CRC G/B               | Pkts/m (Dedup/Raw) |"
        lines.append(self.colorize(COLOR_BOLD, table_hdr))
        buckets = distribute_channels_across_workers(self.channels, self.worker_count)
        for i in range(self.worker_count):
            st = self.worker_stats.get(i, {})
            ch_str = ",".join(str(c) for c in buckets[i])
            if len(ch_str) > 14:
                ch_str = ch_str[:11] + "..."
            proc_ppm = len(self.worker_packet_timestamps[i])
            raw_proc_ppm = sum(d[1] for d in self.worker_raw_deltas[i]) if (hasattr(self, "worker_raw_deltas") and i < len(self.worker_raw_deltas)) else 0
            ppm_display = f"{proc_ppm:,} / {raw_proc_ppm:,}"
            sync_c = st.get("sync_detected", 0)
            sync_str = f"{sync_c:,}"
            crc_g = st.get("crc_good", 0)
            crc_b = st.get("crc_bad", 0)
            crc_str = f"{crc_g:,}/{crc_b:,}"
            lines.append(
                f" #{i:<3} | {self.zmq_ports[i]:<8} | {ch_str:<14} | "
                f"{sync_str:<12} | {crc_str:<21} | {ppm_display:<18} |"
            )
        lines.append(self.colorize(COLOR_DIM, "-" * len(table_hdr)))

        # Recent Decoded Packets & Telemetry (6 lines pre-allocated for view consistency)
        lines.append(self.colorize(COLOR_BOLD, " Recent Decoded Packets (Viterbi K=7 + RS(16,12) + CRC-16/ARC verified):"))
        recent = list(self.recent_events)[-6:] if self.recent_events else []
        if not recent:
            lines.append(self.colorize(COLOR_DIM, "   (Listening for RF bursts across sampling phases...)"))
            for _ in range(5):
                lines.append("")
        else:
            for ev in recent:
                t_str = ev["time_str"]
                ch = ev["channel"]
                rate = ev["rate"]
                snr = ev["snr"]
                rssi = ev["rssi"]
                desc = ev["desc"]
                telem = ev.get("telemetry", {})

                detail_str = ""
                if "lat" in telem and "lon" in telem:
                    detail_str = f"Base {telem.get('radio_id')} ({telem['lat']:.4f}, {telem['lon']:.4f})"
                elif "utc_time" in telem:
                    detail_str = f"Time {telem['utc_time']}"
                elif "switch" in telem:
                    detail_str = f"WIU {telem.get('wiu_id')} Sw:{telem['switch']}"
                elif "emsg_name" in telem:
                    detail_str = f"EMP {telem['emsg_name']}"
                else:
                    detail_str = ev["hex"][:24] + ".."

                df_val = ev.get("freq_offset_hz")
                if df_val is not None:
                    if abs(df_val) > 9999:
                        raw_df = f"Δf:{int(round(df_val))//1000:+d}kHz"
                    else:
                        raw_df = f"Δf:{df_val:+.0f}Hz"
                else:
                    raw_df = "Δf:--Hz"
                df_str = f"{raw_df:>10s}"[:10]

                desc_str = f"{desc:<8s}"[:8]
                desc_colored = self.colorize(COLOR_DIM if ev.get("filtered") else COLOR_GREEN, desc_str)
                flt_tag = self.colorize(COLOR_DIM, " [FLT]") if ev.get("filtered") else ""

                lines.append(
                    f"   [{t_str}] Ch {ch:3d} ({rate:>3s}) | RSSI:{rssi:5.1f} SNR:{snr:4.1f} {df_str} | "
                    f"{desc_colored} | {self.colorize(COLOR_YELLOW, detail_str)}{flt_tag}"
                )
            for _ in range(6 - len(recent)):
                lines.append("")

        lines.append(self.colorize(COLOR_DIM, "-" * 80))
        p1, p2 = self.split_status_banner(self.status_banner, max_len=68)
        lines.append(f" Status: {self.colorize(COLOR_WHITE, p1)}")
        if p2:
            lines.append(f"         {self.colorize(COLOR_WHITE, p2)}")
        lines.append(
            self.colorize(
                COLOR_DIM,
                " Controls: 'p <ppm>', 'g <gain|auto>', 'b <0|1>', 'e <err>', 'autopm <on|off>', 'tune <on|off>'"
            )
        )
        lines.append(
            self.colorize(
                COLOR_DIM,
                "           'afc <on|off>', 'dedup <sec>', 'filter <on|off>', '+ <ch>', '- <ch>', 'chans', 'q' to quit"
            )
        )

        # Cross-platform screen refresh: VT cursor-home for Windows 11/Linux/macOS, or native clear fallback
        if self.use_color:
            sys.stdout.write("\033[H\033[2J")
        else:
            clear_cmd = "cls" if os.name == "nt" else "clear"
            try:
                os.system(clear_cmd)
            except Exception:
                sys.stdout.write("\n" * 2)

        current_cmd = self.cmd_thread.get_current_buffer() if hasattr(self, "cmd_thread") and self.cmd_thread else ""
        sys.stdout.write("\n".join(lines) + f"\n Command > {current_cmd}")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# Backward Compatibility Alias
# ---------------------------------------------------------------------------
EmpCDemodApplication = ApexBOSGrabberApplication


# ---------------------------------------------------------------------------
# Default Configuration & Parser Helpers
# ---------------------------------------------------------------------------
def get_grabber_default_config() -> dict:
    """Returns the default Grabber configuration dictionary."""
    return {
        "pipe": True,
        "stdin": False,
        "rtl_sdr_bin": None,
        "rtl_tcp": False,
        "rtlsdr": False,
        "host": "127.0.0.1",
        "port": 1234,
        "device": 0,
        "rtl_tcp_bin": None,
        "rtlsdr_dll_dir": None,
        "sdr_mode": "auto",
        "rate": DEFAULT_SAMPLE_RATE,
        "gain": "0",
        "bias_tee": 1,
        "ppm": 0,
        "bank_size": DEFAULT_CHUNK_SIZE,
        "max_errors": 8,
        "auto_tune": False,
        "tune_interval": 5.0,
        "channel_afc": False,
        "afc_limit": 500.0,
        "auto_ppm": True,
        "dedup_ttl": 1.0,
        "filter_ctrl": True,
        "chans": None,
        "chans_file": None,
        "channel_timeout": 300.0,
        "procs": "18071",
        "workers": None,
        "zmq_port": None,
        "udp_port": None,
        "no_color": False,
        "full": False,
        "all": False,
        "no_rssi": False,
    }


def generate_default_config(filepath: str = "grabber_config.json") -> str:
    """Writes an example configuration file with default values."""
    data = get_grabber_default_config()
    target_dir = os.path.dirname(os.path.abspath(filepath))
    if target_dir and not os.path.exists(target_dir):
        os.makedirs(target_dir, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
        f.write("\n")
    return filepath


class ApexBOSGrabberArgumentParser(argparse.ArgumentParser):
    """
    CLI Argument Parser for ApexBOSGrabber with optional --config JSON support.
    When --config is specified, configuration values from the JSON file override
    parser defaults, while explicit command-line flags retain precedence.
    """
    def parse_args(self, args=None, namespace=None):
        pre_parser = argparse.ArgumentParser(add_help=False)
        pre_parser.add_argument("--config", default=None)
        pre_args, _ = pre_parser.parse_known_args(args)

        if getattr(pre_args, "config", None):
            cfg_path = pre_args.config
            if not os.path.exists(cfg_path):
                self.error(f"Configuration file '{cfg_path}' not found.")
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_data = json.load(f)
            except Exception as exc:
                self.error(f"Failed to load configuration file '{cfg_path}': {exc}")

            if isinstance(cfg_data, dict):
                if "grabber" in cfg_data and isinstance(cfg_data["grabber"], dict):
                    merged = dict(cfg_data["grabber"])
                    for k, v in cfg_data.items():
                        if k != "grabber" and k not in merged:
                            merged[k] = v
                    cfg_data = merged

                clean_cfg = {}
                for k, v in cfg_data.items():
                    norm_k = str(k).strip().lower().replace("-", "_")
                    if norm_k in ("chans", "procs") and isinstance(v, (list, tuple)):
                        v = ",".join(str(item).strip() for item in v)
                    elif norm_k == "bias_tee" and isinstance(v, bool):
                        v = 1 if v else 0
                    elif norm_k == "gain" and not isinstance(v, str) and v is not None:
                        v = str(v)
                    clean_cfg[norm_k] = v

                # Handle aliases
                if "auto_ppm" in clean_cfg and isinstance(clean_cfg["auto_ppm"], str):
                    clean_cfg["auto_ppm"] = clean_cfg["auto_ppm"].strip().lower() in ("1", "on", "true", "yes", "enable")
                if "autopm" in clean_cfg and "auto_ppm" not in clean_cfg:
                    clean_cfg["auto_ppm"] = clean_cfg["autopm"]
                if "ppm_afc" in clean_cfg and "auto_ppm" not in clean_cfg:
                    clean_cfg["auto_ppm"] = clean_cfg["ppm_afc"]
                if "afc" in clean_cfg and "channel_afc" not in clean_cfg:
                    clean_cfg["channel_afc"] = clean_cfg["afc"]
                if "enable_afc" in clean_cfg and "channel_afc" not in clean_cfg:
                    clean_cfg["channel_afc"] = clean_cfg["enable_afc"]
                if "channel_afc" in clean_cfg and isinstance(clean_cfg["channel_afc"], str):
                    clean_cfg["channel_afc"] = clean_cfg["channel_afc"].strip().lower() in ("1", "on", "true", "yes", "enable")
                if "auto_tune_interval" in clean_cfg and "tune_interval" not in clean_cfg:
                    clean_cfg["tune_interval"] = clean_cfg["auto_tune_interval"]
                if "dedup_window" in clean_cfg and "dedup_ttl" not in clean_cfg:
                    clean_cfg["dedup_ttl"] = clean_cfg["dedup_window"]
                if "dedup_sec" in clean_cfg and "dedup_ttl" not in clean_cfg:
                    clean_cfg["dedup_ttl"] = clean_cfg["dedup_sec"]
                if "filter_ctrl_packets" in clean_cfg and "filter_ctrl" not in clean_cfg:
                    clean_cfg["filter_ctrl"] = clean_cfg["filter_ctrl_packets"]
                if "filter_ack" in clean_cfg and "filter_ctrl" not in clean_cfg:
                    clean_cfg["filter_ctrl"] = clean_cfg["filter_ack"]
                if "filter_ctrl" in clean_cfg and isinstance(clean_cfg["filter_ctrl"], str):
                    clean_cfg["filter_ctrl"] = clean_cfg["filter_ctrl"].strip().lower() in ("1", "on", "true", "yes", "enable")
                if "rtl_port" in clean_cfg and "port" not in clean_cfg:
                    clean_cfg["port"] = clean_cfg["rtl_port"]
                if "pyrtlsdr" in clean_cfg and "rtlsdr" not in clean_cfg:
                    clean_cfg["rtlsdr"] = clean_cfg["pyrtlsdr"]
                # Unified config.json uses 'channels' (list) / 'rtl_tcp_host' / 'rtl_tcp_port'
                if "channels" in clean_cfg and "chans" not in clean_cfg:
                    ch_val = clean_cfg["channels"]
                    clean_cfg["chans"] = ",".join(str(c).strip() for c in ch_val) if isinstance(ch_val, (list, tuple)) else ch_val
                if "rtl_tcp_host" in clean_cfg and "host" not in clean_cfg:
                    clean_cfg["host"] = clean_cfg["rtl_tcp_host"]
                if "rtl_tcp_port" in clean_cfg and "port" not in clean_cfg:
                    clean_cfg["port"] = clean_cfg["rtl_tcp_port"]

                self.set_defaults(**clean_cfg)

        return super().parse_args(args=args, namespace=namespace)


# ---------------------------------------------------------------------------
# CLI Parser
# ---------------------------------------------------------------------------
def build_cli_parser():
    parser = ApexBOSGrabberArgumentParser(
        description=f"ApexBOSGrabber ({VERSION}) - High-Performance ITCR/PTC SDR Demodulator & Decoder"
    )
    # Configuration File
    parser.add_argument(
        "--config",
        default=None,
        help="Path to JSON configuration file providing option values (e.g. 'grabber_config.json')",
    )
    parser.add_argument(
        "--gen-config",
        action="store_true",
        help="Generate an example configuration file with default values and exit",
    )

    # SDR Source Mode
    parser.add_argument("--pipe", action="store_true", help="Read raw I/Q from rtl_sdr subprocess pipe (default)")
    parser.add_argument("--stdin", action="store_true", help="Read raw I/Q from standard input")
    parser.add_argument("--rtl-sdr-bin", default=None, help="Custom path to rtl_sdr executable")
    parser.add_argument("--rtl-tcp", action="store_true", help="Connect directly to an RTL-TCP server")
    parser.add_argument(
        "--rsp-tcp", "--rsptcp",
        dest="rsp_tcp",
        action="store_true",
        default=False,
        help="Connect to SDRplay's rsp_tcp server (RSP1B / RSP1A / RSPdx / RSPduo; supports standard 8-bit & -E 16-bit)",
    )
    parser.add_argument("--rsp-tcp-bin", default=None, help="Path to the SDRplay rsp_tcp executable (auto-launched locally when in rsptcp mode)")
    parser.add_argument(
        "--rsp-16bit", "--rsp-extended",
        dest="rsp_extended",
        action="store_true",
        default=False,
        help="Enable SDRplay rsp_tcp Extended Mode (-E) with full 14/16-bit CS16 IQ resolution",
    )
    parser.add_argument("--rsp-lna-state", type=int, default=0, help="SDRplay LNA state 0..9 (0 = max sensitivity, default: 0)")
    parser.add_argument("--rsp-antenna", default=None, help="Optional SDRplay/SoapySDR antenna port selection")
    parser.add_argument("--rsp-notch", type=int, default=None, help="Optional SDRplay rsp_tcp broadcast notch filter bitmask")
    parser.add_argument(
        "--soapy", "--soapysdr",
        dest="soapy",
        action="store_true",
        default=False,
        help="Read native 16-bit CS16 I/Q directly via SoapySDR (SDRplay RSP1B via SoapySDRPlay3, Airspy, HackRF, RTL-SDR)",
    )
    parser.add_argument("--soapy-args", default=None, help="SoapySDR device selector string (e.g. 'driver=sdrplay' or 'driver=rtlsdr')")
    parser.add_argument(
        "--sample-format",
        default="auto",
        choices=["auto", "u8", "s16"],
        help="Raw IQ sample format override: 'u8' (8-bit unsigned RTL-SDR) or 's16' (16-bit signed CS16 SDRplay/SoapySDR, default: auto)",
    )
    parser.add_argument(
        "--rtlsdr", "--pyrtlsdr",
        dest="rtlsdr",
        action="store_true",
        default=False,
        help="Read raw I/Q directly using the Python rtlsdr package (pyrtlsdr)",
    )
    parser.add_argument(
        "--auto", "--auto-detect",
        dest="auto_mode",
        action="store_true",
        default=False,
        help="Automatically probe and select available SDR source (rtl_sdr, rtl_tcp, pyrtlsdr, rsp_tcp, or SoapySDR)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="RTL-TCP / RSP-TCP server host (default: 127.0.0.1)")
    parser.add_argument("--port", "--rtl-port", dest="port", type=int, default=1234, help="RTL-TCP / RSP-TCP port (default: 1234)")
    parser.add_argument("--device", type=int, default=0, help="SDR device index (default: 0)")
    parser.add_argument("--rtl-tcp-bin", default=None, help="Path to the rtl_tcp executable (started automatically in TCP mode when no server is listening locally)")
    parser.add_argument("--rtlsdr-dll-dir", default=None, help="Folder containing rtlsdr.dll / libusb-1.0.dll (or librtlsdr) for direct and TCP modes")
    parser.add_argument(
        "--sdr-mode",
        default="auto",
        choices=["auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"],
        help="SDR interface to use (default: auto-detect)",
    )

    # RF & Baseband Parameters
    parser.add_argument("--rate", type=int, default=DEFAULT_SAMPLE_RATE, help="SDR sample rate in S/s (default: 192000, auto-scaled if channels span wider bandwidth)")
    parser.add_argument("--gain", default="0", help="Tuner gain in dB or tenths of dB (0 for auto/AGC, e.g. '42', '42.0', or '420')")
    parser.add_argument("-b", "--bias-tee", dest="bias_tee", type=int, default=1, choices=[0, 1], help="Enable bias tee to power inline LNA / antenna amp (default: 1 = on, matches c_demod)")
    parser.add_argument("--ppm", type=int, default=0, help="Frequency correction in PPM (default: 0)")
    parser.add_argument("--bank-size", type=int, default=DEFAULT_CHUNK_SIZE, help=f"I/Q samples per bank (default: {DEFAULT_CHUNK_SIZE})")
    parser.add_argument("-E", "--max-errors", dest="max_errors", type=int, default=8, help="Max unique word Hamming bit errors (default: 8)")
    parser.add_argument("--auto-tune", action="store_true", default=False, help="Enable automated fast PID adjustments in PPM and Gain to minimize error rates (default: disabled)")
    parser.add_argument("--tune-interval", "--auto-tune-interval", type=float, default=5.0, help="Evaluation interval in seconds for automated PID tuner (default: 5.0s)")
    parser.add_argument("--pid", dest="auto_tune", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--auto-ppm", "--autopm", "--ppm-afc",
        dest="auto_ppm",
        nargs="?",
        const=True,
        default=True,
        help="Enable automatic PPM adjustment based on packet frequency offsets (default: enabled, use --no-auto-ppm to disable)",
    )
    parser.add_argument(
        "--no-auto-ppm", "--no-autopm", "--disable-auto-ppm",
        dest="auto_ppm",
        action="store_false",
        help="Disable automatic PPM adjustment",
    )
    parser.add_argument(
        "--channel-afc", "--afc", "--enable-afc",
        dest="channel_afc",
        nargs="?",
        const=True,
        default=False,
        help="Enable per-channel dynamic frequency error correction (default: disabled, use --afc to enable)",
    )
    parser.add_argument(
        "--no-channel-afc", "--no-afc", "--disable-afc",
        dest="channel_afc",
        action="store_false",
        help="Disable per-channel dynamic frequency error correction",
    )
    parser.add_argument("--afc-limit", "--afc-window", "--max-afc-offset", dest="afc_limit", type=float, default=500.0, help="Maximum allowable per-channel frequency correction in Hz (default: 500.0 Hz, cap: ±500 Hz)")
    parser.add_argument("--dedup-window", "--dedup-ttl", "--dedup-sec", dest="dedup_ttl", type=float, default=1.0, help="Duplicate packet deduplication expiration window in seconds (default: 1.0s, after 1.0s duplicate is re-emitted)")
    parser.add_argument(
        "--filter-ctrl", "--filter-ack",
        dest="filter_ctrl",
        action="store_true",
        default=True,
        help="Filter out QSTAT/ACK (0x01), ACQ (0x04), and CNTL (0x05) from ZMQ/UDP output while still counting them in Grabber stats (default: enabled)",
    )
    parser.add_argument(
        "--no-filter-ctrl", "--no-filter", "--send-all",
        dest="filter_ctrl",
        action="store_false",
        help="Disable outbound filtering and transmit QSTAT/ACK (0x01), ACQ (0x04), and CNTL (0x05) packets over ZMQ/UDP",
    )

    # Channels
    parser.add_argument("--chans", default=None, help="Comma-separated channels (e.g. '101,102.,107' or '101-134'); suffix 'l', 'p', or '.' locks channel in")
    parser.add_argument("--chans-file", default=None, help="Path to JSON channels file (e.g. channels.json)")
    parser.add_argument("--channel-timeout", type=float, default=300.0, help="Inactivity timeout in seconds before dropping non-base channels (default: 300 = 5 min)")

    # Multiprocessing & Network Outputs
    parser.add_argument("--procs", default="18071", help="Comma-separated ZMQ PUB ports (e.g. '18071,18072' or channel-derived)")
    parser.add_argument("--workers", type=int, default=None, help="Number of worker processes (overrides --procs port count)")
    parser.add_argument("--zmq-port", type=int, default=None, help="Base ZMQ PUB port (default: 18000 + first channel, e.g. 18071)")
    parser.add_argument("--udp-port", type=int, default=None, help="Base UDP port (default: same as ZMQ port)")
    parser.add_argument("--chroma-port", type=int, default=DEFAULT_CHROMA_IQ_PORT, help=f"Local ZMQ XPUB IQ tap port for ApexBOSChroma (default: {DEFAULT_CHROMA_IQ_PORT}, 0 to disable)")
    parser.add_argument("--ctrl-port", type=int, default=DEFAULT_CHROMA_CTRL_PORT, help=f"Local ZMQ REP control port for ApexBOSChroma (default: {DEFAULT_CHROMA_CTRL_PORT}, 0 to disable)")

    # Display & Compatibility
    parser.add_argument(
        "--scan", "--search",
        dest="scan_mode",
        action="store_true",
        default=False,
        help="Scan channel frequencies 97-176, optimize PPM (±4) per 5 sec, and generate start script",
    )
    parser.add_argument("--start-ch", type=int, default=97, help="Starting channel for scan mode (default: 97)")
    parser.add_argument("--end-ch", type=int, default=176, help="Ending channel for scan mode (default: 176)")
    parser.add_argument(
        "-d", "--dwell", "--dwell-time",
        type=float,
        default=2.0,
        dest="dwell",
        help="Observation dwell time per channel in seconds for scan mode (--scan) (default: 2.0s)",
    )
    parser.add_argument("--no-tui", action="store_true", help="Run in plain text scrolling log mode instead of interactive TUI")
    parser.add_argument("--no-color", action="store_true", help="Disable colored terminal output")
    parser.add_argument("--full", action="store_true", help="Print full packet hex and details")
    parser.add_argument("--all", action="store_true", help="Print all messages including unknown transmitters")
    parser.add_argument("--no-rssi", action="store_true", help="Send raw hex strings without RSSI to ZMQ and UDP (for legacy applications expecting pure hex)")

    return parser


def main():
    check_required_dependencies(exit_on_failure=True)

    parser = build_cli_parser()
    args = parser.parse_args()

    if getattr(args, "gen_config", False):
        target_path = args.config or "grabber_config.json"
        generate_default_config(target_path)
        print(f"[*] Generated default Grabber configuration: {target_path}")
        return 0

    if sys.platform == "win32":
        try:
            # Terminate lingering legacy s2p.exe demodulator processes squatting on ZMQ ports
            subprocess.run(["taskkill", "/F", "/IM", "s2p.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    app = ApexBOSGrabberApplication(args)
    app.run()
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
