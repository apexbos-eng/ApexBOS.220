#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ApexBOSVox.py - AAR VHF (160 MHz) Voice & DTMF Grade Crossing / Wayside SDR Demodulator
Copyright (c) 2026 AB. Licensed under the MIT License.

Clean-room Python/NumPy SDR receiver, NFM voice speaker monitor, and ITU-T Q.23 DTMF
decoder for North American Association of American Railroads (AAR) VHF channels
(Channels 007-097, 160.2150-161.5650 MHz, 12.5 kHz narrowband FM):
  - Passively monitors multiple AAR VHF channels simultaneously on a single SDR
    (the entire 1.35 MHz AAR VHF band fits inside one 1.92 MS/s RTL-SDR capture).
  - Demodulates NFM voice on un-squelched active channels, removes DC/CTCSS tones,
    applies AGC/limiting, mixes active channels cleanly, and streams audio to
    computer speakers cross-platform (sounddevice/PortAudio primary, pygame.mixer
    fallback) with interactive 'mute' / 'unmute' / 'audio <ch|all>' / 'vol' controls.
  - Decodes DTMF activation / deactivation tone sequences transmitted by locomotive
    or MOW radios to control radio-activated grade crossings (and DTMF switches).
  - Full Grabber-style TUI with gain, PPM, bias-T, channel add/remove/lock,
    Auto-PPM, Lazy PID Auto-Tuner, and live per-channel metrics.
  - Publishes unified telemetry into:
      * ApexBOSFlux / DispatcherEngine / Layout Packet Scroller (ZMQ PUB :18401)
      * ApexBOSSpy protocol inspector
      * ApexBOSChroma RF spectrum & waterfall (gated XPUB :18499, REP control :18498)

Disclaimer: Passive receive-only railfan / RF research tool. Never transmits.
Not for operational railway use.
"""

import argparse
import collections
import json
import math
import multiprocessing
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

try:
    import zmq
except ImportError:
    zmq = None

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import ApexBOSGrabber as grabber
import ApexBOSLatch as latch_mod
import config_loader
from version import VERSION, __version__

# ---------------------------------------------------------------------------
# AAR VHF Voice Band, DTMF & Audio Constants
# ---------------------------------------------------------------------------
DEFAULT_VOX_ZMQ_PORT = 18401
DEFAULT_VOX_CHROMA_PORT = 18499
DEFAULT_VOX_CTRL_PORT = 18498

AAR_CH_MIN = 7
AAR_CH_MAX = 97
AAR_BASE_HZ = 160215000       # AAR Ch 007 = 160.2150 MHz
AAR_STEP_HZ = 15000           # 15 kHz standard AAR channel spacing (Ch 007..097 -> 160.215..161.565 MHz)
AAR_BAND_CENTER_HZ = 160890000  # Midpoint of AAR Ch 007 (160.215) .. Ch 097 (161.565)
AAR_SPLINTER_MIN = 107
AAR_SPLINTER_MAX = 197
AAR_SPLINTER_BASE_HZ = 160222500  # Narrowband splinter Ch 107 = 160.2225 MHz (+7.5 kHz)

VOX_DEMOD_RATE = 16000              # Exact 16 kHz voice/DTMF baseband (divides 1.92M/120, 960k/60, 2.048M/128, 240k/15)
VOX_DEFAULT_SAMPLE_RATE = 1920000   # Covers entire 1.35 MHz AAR VHF band (Ch 007-097) on one RTL-SDR!
VOX_NARROW_SAMPLE_RATE = 960000     # Alias-free R820T rate when monitored span <= 600 kHz
VOX_CHANNEL_BW_HZ = 12500           # 12.5 kHz narrowband FM channel width (+/- 6.25 kHz)

# Precomputed uint8 -> float32 centered IQ lookup table (avoids per-chunk array casts)
_U8_TO_F32_LUT = np.arange(256, dtype=np.float32) - np.float32(127.5)

# Backward-compatible constant aliases
DEFAULT_BELL_ZMQ_PORT = DEFAULT_VOX_ZMQ_PORT
DEFAULT_BELL_CHROMA_PORT = DEFAULT_VOX_CHROMA_PORT
DEFAULT_BELL_CTRL_PORT = DEFAULT_VOX_CTRL_PORT
BELL_DEMOD_RATE = VOX_DEMOD_RATE
BELL_DEFAULT_SAMPLE_RATE = VOX_DEFAULT_SAMPLE_RATE
BELL_NARROW_SAMPLE_RATE = VOX_NARROW_SAMPLE_RATE
BELL_CHANNEL_BW_HZ = VOX_CHANNEL_BW_HZ

# Standard ITU-T Q.23 DTMF frequencies (Hz)
DTMF_LOW_FREQS = (697.0, 770.0, 852.0, 941.0)
DTMF_HIGH_FREQS = (1209.0, 1336.0, 1477.0, 1633.0)
DTMF_KEYPAD = (
    ("1", "2", "3", "A"),
    ("4", "5", "6", "B"),
    ("7", "8", "9", "C"),
    ("*", "0", "#", "D"),
)
DTMF_CHAR_TO_FREQS: Dict[str, Tuple[float, float]] = {
    DTMF_KEYPAD[r][c]: (DTMF_LOW_FREQS[r], DTMF_HIGH_FREQS[c])
    for r in range(4)
    for c in range(4)
}

DEFAULT_VOX_CHANNELS: List[int] = [14, 22, 28, 36, 42, 50, 58, 66, 72, 84]
DEFAULT_VOX_CHANNELS_STR = ",".join(str(c) for c in DEFAULT_VOX_CHANNELS)
DEFAULT_BELL_CHANNELS = DEFAULT_VOX_CHANNELS
DEFAULT_BELL_CHANNELS_STR = DEFAULT_VOX_CHANNELS_STR


def vox_channel_frequency(channel_num: int) -> int:
    """Returns AAR VHF channel center frequency in Hz (Ch 7..97 standard, 107..197 narrowband splinter)."""
    ch = int(channel_num)
    if AAR_CH_MIN <= ch <= AAR_CH_MAX:
        return AAR_BASE_HZ + (ch - AAR_CH_MIN) * AAR_STEP_HZ
    if AAR_SPLINTER_MIN <= ch <= AAR_SPLINTER_MAX:
        return AAR_SPLINTER_BASE_HZ + (ch - AAR_SPLINTER_MIN) * AAR_STEP_HZ
    return AAR_BASE_HZ + (ch - AAR_CH_MIN) * AAR_STEP_HZ


bell_channel_frequency = vox_channel_frequency


def freq_to_nearest_aar_channel(freq_hz: float) -> Tuple[int, float]:
    """Returns (nearest_aar_channel, offset_hz_from_center) across AAR Ch 007..097."""
    ch = int(round((float(freq_hz) - float(AAR_BASE_HZ)) / float(AAR_STEP_HZ))) + AAR_CH_MIN
    ch = max(AAR_CH_MIN, min(AAR_CH_MAX, ch))
    return ch, float(freq_hz) - float(vox_channel_frequency(ch))


def is_valid_vox_channel(ch: int) -> bool:
    return (AAR_CH_MIN <= int(ch) <= AAR_CH_MAX) or (AAR_SPLINTER_MIN <= int(ch) <= AAR_SPLINTER_MAX)


is_valid_bell_channel = is_valid_vox_channel


BELL_CHANNELS: Dict[int, Tuple[int, str, str]] = {
    ch: (vox_channel_frequency(ch), f"AAR{ch:03d}", f"AAR Ch {ch:03d} ({vox_channel_frequency(ch)/1e6:.4f} MHz)")
    for ch in range(AAR_CH_MIN, AAR_CH_MAX + 1)
}
VOX_CHANNELS = BELL_CHANNELS


# ---------------------------------------------------------------------------
# Voice-Band Audio Conditioning & Cross-Platform Speaker Sink
# ---------------------------------------------------------------------------
def _design_voice_bpf_taps(sample_rate: float = float(VOX_DEMOD_RATE), num_taps: int = 63) -> np.ndarray:
    """
    Linear-phase communications voice FIR (280 Hz - 2,800 Hz) with baked -6 dB/octave
    FM de-emphasis and strict zero DC gain. Strips DC offset, sub-audible CTCSS/PL tones
    (< 250 Hz), high-frequency FM discriminator hiss (> 2.8 kHz), and normalizes TX
    pre-emphasis at zero extra runtime CPU cost.
    """
    fs = max(8000.0, float(sample_rate))
    n_taps = int(num_taps) if int(num_taps) % 2 == 1 else int(num_taps) + 1
    n_fft_d = 512
    f_grid = np.fft.rfftfreq(n_fft_d, d=1.0 / fs)
    hi_cut = min(2750.0, fs * 0.40)
    hi_stop = min(3250.0, fs * 0.46)
    H = np.zeros_like(f_grid, dtype=np.float64)
    for i, f in enumerate(f_grid):
        if f < 275.0 or f > hi_stop:
            H[i] = 0.0
        else:
            lo_w = 1.0 if f >= 335.0 else 0.5 * (1.0 - math.cos(math.pi * (f - 275.0) / 60.0))
            hi_w = 1.0 if f <= hi_cut else 0.5 * (1.0 + math.cos(math.pi * (f - hi_cut) / max(50.0, hi_stop - hi_cut)))
            de = 1.0 / math.sqrt(1.0 + (f / 480.0) ** 2)
            H[i] = lo_w * hi_w * de

    imp = np.fft.irfft(H, n=n_fft_d)
    imp = np.roll(imp, n_taps // 2)[:n_taps]
    imp *= np.hanning(n_taps)
    imp -= np.mean(imp)

    # Normalize passband gain cleanly at ~550 Hz
    resp = np.abs(np.fft.rfft(imp, n=1024))
    idx_ref = min(len(resp) - 1, max(1, int(round(550.0 / (fs / 1024.0)))))
    ref_gain = float(resp[idx_ref])
    if ref_gain > 1e-9:
        imp = imp / ref_gain
    return np.ascontiguousarray(imp[::-1], dtype=np.float32)


class VoiceAudioConditioner:
    """
    Low-CPU NumPy voice audio conditioner for 16 kHz NFM discriminator output:
      - Bandpass FIR (280-2800 Hz) with baked -6 dB/oct FM de-emphasis (zero extra CPU).
      - Lightweight 256-pt STFT overlap-add Wiener hiss suppressor (< 0.5 ms per 60 ms).
      - Soft pause downward expander + calibrated RMS AGC + tanh soft limiter.
      - ~10 ms squelch-open fade-in ramp.
    """

    def __init__(self, sample_rate: float = float(VOX_DEMOD_RATE), enable_denoise: bool = True):
        self.sample_rate = float(sample_rate)
        self.enable_denoise = bool(enable_denoise)
        self._bpf_taps = _design_voice_bpf_taps(self.sample_rate, num_taps=63)
        self._bpf_tail = np.zeros(0, dtype=np.float32)
        self._agc_rms: float = 0.25
        self._squelch_was_open: bool = False
        self._fade_samples = max(32, int(round(self.sample_rate * 0.010)))

        # Lightweight 256-pt 50% overlap-add Wiener spectral hiss suppressor
        self._ola_n = 256
        self._ola_hop = 128
        self._ola_win = np.sin(math.pi * (np.arange(self._ola_n, dtype=np.float32) + 0.5) / float(self._ola_n))
        freqs_b = np.fft.rfftfreq(self._ola_n, d=1.0 / max(8000.0, self.sample_rate))
        self._ola_tilt = (1.0 / np.maximum(0.15, np.sqrt(1.0 + (freqs_b / 480.0) ** 2))).astype(np.float32) ** 2
        self._ola_in_tail = np.zeros(self._ola_hop, dtype=np.float32)
        self._ola_accum = np.zeros(self._ola_hop, dtype=np.float32)
        self._noise_psd: Optional[np.ndarray] = None
        self._prev_gain = np.ones(self._ola_n // 2 + 1, dtype=np.float32)
        self._noise_floor_rms: float = 0.02

    def notify_squelch_closed(self):
        self._squelch_was_open = False
        self._bpf_tail = np.zeros(0, dtype=np.float32)
        self._ola_in_tail = np.zeros(self._ola_hop, dtype=np.float32)
        self._ola_accum = np.zeros(self._ola_hop, dtype=np.float32)
        self._noise_psd = None
        self._prev_gain.fill(1.0)

    def condition_linear(self, disc_audio: np.ndarray) -> np.ndarray:
        """Applies DC removal + CTCSS-rejecting -6 dB/oct de-emphasized bandpass FIR (linear)."""
        if disc_audio is None or len(disc_audio) == 0:
            return np.zeros(0, dtype=np.float32)
        x = disc_audio.astype(np.float32, copy=False)
        x = x - np.float32(np.mean(x))
        if len(self._bpf_tail) > 0:
            full = np.concatenate([self._bpf_tail, x])
        else:
            pad_len = len(self._bpf_taps) - 1
            full = np.concatenate([np.zeros(pad_len, dtype=np.float32), x])
        t_len = len(self._bpf_taps)
        self._bpf_tail = full[-(t_len - 1):].copy()
        return np.convolve(full, self._bpf_taps, mode="valid").astype(np.float32, copy=False)

    def _spectral_denoise_ola(self, x: np.ndarray) -> np.ndarray:
        """Fast 256-pt STFT overlap-add Wiener hiss reduction + soft pause expander (~0.5 ms CPU)."""
        if len(x) == 0:
            return x
        N = self._ola_n
        hop = self._ola_hop
        win = self._ola_win
        in_buf = np.concatenate([self._ola_in_tail, x])
        n_buf = len(in_buf)
        if n_buf < N:
            self._ola_in_tail = in_buf.copy()
            return np.zeros(0, dtype=np.float32)

        n_frames = (n_buf - N) // hop + 1
        out_chunks: List[np.ndarray] = []
        pos = 0
        for _ in range(n_frames):
            frame = in_buf[pos:pos + N] * win
            spec = np.fft.rfft(frame)
            psd = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32, copy=False)

            # Unbiased chi^2_2 spectral floor estimator (mean = 1.4427 * median) across de-emphasized voice bins
            est_flat = 1.4427 * float(np.median(psd[4:46] / self._ola_tilt[4:46]))
            est_curve = np.maximum(np.float32(1e-10), (np.float32(est_flat) * self._ola_tilt).astype(np.float32))
            if self._noise_psd is None:
                self._noise_psd = est_curve.copy()

            frame_e = float(np.dot(frame, frame))
            noise_e = float(self._noise_psd[0] + 2.0 * np.sum(self._noise_psd[1:-1]) + self._noise_psd[-1]) / float(N)
            e_ratio = frame_e / max(1e-10, noise_e)

            if e_ratio < 2.2:
                # Quiet / inter-word pause frame: symmetric update tracks true hiss spectrum with zero downward bias
                self._noise_psd = np.maximum(np.float32(1e-10), np.float32(0.82) * self._noise_psd + np.float32(0.18) * psd)
            else:
                # Active voice frame: follow slow upward/downward drift only on inter-harmonic noise floor
                self._noise_psd = np.maximum(np.float32(1e-10), np.float32(0.97) * self._noise_psd + np.float32(0.03) * np.minimum(psd, est_curve))

            noise_e = float(self._noise_psd[0] + 2.0 * np.sum(self._noise_psd[1:-1]) + self._noise_psd[-1]) / float(N)
            self._noise_floor_rms = math.sqrt(max(1e-10, noise_e / float(N)))
            e_ratio = frame_e / max(1e-10, noise_e)

            # Smooth Wiener spectral gain with 0.14 (~ -17 dB) floor + extra sub-250 Hz CTCSS scrub
            alpha = np.float32(2.0)
            target_g = np.clip((psd - alpha * self._noise_psd) / (psd + np.float32(1e-10)), np.float32(0.14), np.float32(1.0))
            target_g[:4] *= np.float32(0.15)
            g = np.float32(0.45) * self._prev_gain + np.float32(0.55) * target_g
            self._prev_gain = g

            y = (np.fft.irfft(spec * g, n=N) * win).astype(np.float32, copy=False)

            # Soft downward expander on quiet inter-word pauses (exact Parseval energy ratio!)
            if e_ratio < 2.2:
                pause_g = 0.22 + 0.78 * max(0.0, min(1.0, (e_ratio - 0.90) / 1.30))
                y = y * np.float32(pause_g)

            out_chunks.append(self._ola_accum + y[:hop])
            self._ola_accum = y[hop:].copy()
            pos += hop

        self._ola_in_tail = in_buf[pos:].copy()
        return np.concatenate(out_chunks) if len(out_chunks) > 1 else out_chunks[0]

    def finish_voice(self, linear_filtered: np.ndarray) -> np.ndarray:
        """Applies spectral hiss reduction, voice-gated AGC, limiter, and fade-in."""
        if linear_filtered is None or len(linear_filtered) == 0:
            return np.zeros(0, dtype=np.float32)

        sig = self._spectral_denoise_ola(linear_filtered) if self.enable_denoise else linear_filtered
        if len(sig) == 0:
            return sig

        rms = float(math.sqrt(max(1e-10, float(np.mean(sig * sig)))))
        # Only adapt AGC upward/downward toward true voice levels; never boost low hiss floor
        if rms > max(0.04, 1.4 * self._noise_floor_rms):
            self._agc_rms = 0.90 * self._agc_rms + 0.10 * rms
        gain = min(3.0, max(0.30, 0.24 / max(0.08, self._agc_rms)))
        out = np.tanh(sig * np.float32(gain)).astype(np.float32, copy=False)

        if not self._squelch_was_open:
            n_ramp = min(len(out), self._fade_samples)
            if n_ramp > 0:
                out = out.copy()
                out[:n_ramp] *= np.linspace(0.0, 1.0, n_ramp, dtype=np.float32)
            self._squelch_was_open = True
        return out

    def process(self, disc_audio: np.ndarray) -> np.ndarray:
        """Conditions raw FM discriminator radians into float32 normalized mono audio in [-1.0, 1.0]."""
        linear = self.condition_linear(disc_audio)
        return self.finish_voice(linear)


def mix_active_voice_chunks(chunks: List[np.ndarray], volume: float = 0.8) -> np.ndarray:
    """Mixes one or more normalized float32 voice chunks into clipped int16 mono PCM."""
    if not chunks or volume <= 0.0:
        return np.zeros(0, dtype=np.int16)
    vol = min(1.0, max(0.0, float(volume)))
    if len(chunks) == 1:
        scaled = np.clip(chunks[0] * np.float32(vol * 32767.0), -32767.0, 32767.0)
        return scaled.astype(np.int16)
    max_len = max(len(c) for c in chunks)
    if max_len == 0:
        return np.zeros(0, dtype=np.int16)
    acc = np.zeros(max_len, dtype=np.float32)
    for c in chunks:
        acc[:len(c)] += c
    norm = np.float32(vol * 32767.0 / math.sqrt(float(len(chunks))))
    return np.clip(acc * norm, -32767.0, 32767.0).astype(np.int16)


def _vox_audio_process_main(
    sample_rate: int,
    preferred_backend: str,
    initial_muted: bool,
    pcm_q: Any,
    ctrl_q: Any,
    status_q: Any,
    stop_ev: Any,
):
    """
    Dedicated child OS process for speaker audio playback.
    Isolates PortAudio / pygame.mixer feeding from GIL / NumPy SDR demodulation and TUI
    rendering, and applies a ~220 ms jitter ring buffer so continuous voice never pulsates.
    """
    lock = threading.Lock()
    ring: collections.deque = collections.deque()
    ring_state: Dict[str, Any] = {
        "buf_samples": 0,
        "cb_rem": np.zeros(0, dtype=np.int16),
        "muted": bool(initial_muted),
        "primed": False,
        "first_fill_t": 0.0,
        "last_audio_t": 0.0,
    }
    jitter_target = max(960, int(round(sample_rate * 0.16)))
    max_ring_samples = max(jitter_target * 3, int(round(sample_rate * 0.85)))

    sd_stream = None
    pg_mod = None
    pg_channel = None
    backend = "none"
    last_error = ""

    def _clear_ring():
        ring.clear()
        ring_state["buf_samples"] = 0
        ring_state["cb_rem"] = np.zeros(0, dtype=np.int16)
        ring_state["primed"] = False
        ring_state["first_fill_t"] = 0.0

    def _sd_callback(outdata, frames, time_info, status):
        out_col = outdata[:, 0]
        if ring_state["muted"] or stop_ev.is_set():
            out_col.fill(0)
            return
        now_m = time.monotonic()
        written = 0
        with lock:
            if not ring_state["primed"]:
                if ring_state["buf_samples"] >= jitter_target or (
                    ring_state["buf_samples"] > 0
                    and ring_state["first_fill_t"] > 0.0
                    and (now_m - ring_state["first_fill_t"]) >= 0.20
                ):
                    ring_state["primed"] = True
                else:
                    out_col.fill(0)
                    return

            rem = ring_state["cb_rem"]
            if len(rem) > 0:
                take = min(frames, len(rem))
                out_col[:take] = rem[:take]
                ring_state["cb_rem"] = rem[take:]
                ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - take)
                written += take

            while written < frames and ring:
                chunk = ring.popleft()
                need = frames - written
                if len(chunk) <= need:
                    out_col[written:written + len(chunk)] = chunk
                    ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - len(chunk))
                    written += len(chunk)
                else:
                    out_col[written:] = chunk[:need]
                    ring_state["cb_rem"] = chunk[need:]
                    ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - need)
                    written = frames

            if written == 0 and (now_m - ring_state["last_audio_t"]) >= 0.18:
                ring_state["primed"] = False
                ring_state["first_fill_t"] = 0.0

        if written < frames:
            out_col[written:].fill(0)

    try_sd = preferred_backend in ("auto", "sounddevice", "sd")
    try_pg = preferred_backend in ("auto", "pygame", "mixer")

    if try_sd:
        try:
            import sounddevice as sd
            stream = sd.OutputStream(
                samplerate=sample_rate,
                channels=1,
                dtype="int16",
                blocksize=480,
                callback=_sd_callback,
            )
            stream.start()
            sd_stream = stream
            backend = "sounddevice"
        except Exception as exc:
            last_error = str(exc)

    if backend == "none" and try_pg:
        try:
            if sys.platform != "win32" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
            import pygame
            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=sample_rate, size=-16, channels=1, buffer=1024)
            init_cfg = pygame.mixer.get_init()
            if init_cfg and init_cfg[0] != sample_rate:
                pygame.mixer.quit()
                pygame.mixer.init(frequency=sample_rate, size=-16, channels=1, buffer=1024)
            pg_mod = pygame
            pg_channel = pygame.mixer.Channel(0)
            backend = "pygame"
        except Exception as exc:
            last_error = str(exc)

    try:
        status_q.put_nowait((backend, last_error))
    except Exception:
        pass

    try:
        while not stop_ev.is_set():
            # Drain control commands promptly
            while True:
                try:
                    msg = ctrl_q.get_nowait()
                except Exception:
                    break
                if not isinstance(msg, tuple) or not msg:
                    continue
                op = msg[0]
                if op == "stop":
                    stop_ev.set()
                    break
                elif op == "mute":
                    m_val = bool(msg[1])
                    with lock:
                        ring_state["muted"] = m_val
                        if m_val:
                            _clear_ring()
                    if m_val and pg_channel is not None:
                        try:
                            pg_channel.stop()
                        except Exception:
                            pass
                    if m_val:
                        while True:
                            try:
                                pcm_q.get_nowait()
                            except Exception:
                                break
            if stop_ev.is_set():
                break

            # Pull newly arrived PCM frames from parent queue
            got_pcm = False
            try:
                first_raw = pcm_q.get(timeout=0.008)
            except Exception:
                first_raw = None

            batch: List[np.ndarray] = []
            if first_raw is not None:
                got_pcm = True
                arr = np.frombuffer(first_raw, dtype=np.int16)
                if len(arr) > 0:
                    batch.append(arr)
                while True:
                    try:
                        more_raw = pcm_q.get_nowait()
                    except Exception:
                        break
                    arr2 = np.frombuffer(more_raw, dtype=np.int16)
                    if len(arr2) > 0:
                        batch.append(arr2)

            if batch:
                now_m = time.monotonic()
                with lock:
                    if not ring_state["muted"]:
                        for arr in batch:
                            ring.append(arr)
                            ring_state["buf_samples"] += len(arr)
                            if ring_state["first_fill_t"] <= 0.0:
                                ring_state["first_fill_t"] = now_m
                            ring_state["last_audio_t"] = now_m
                        while ring_state["buf_samples"] > max_ring_samples and ring:
                            dropped = ring.popleft()
                            ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - len(dropped))

            if backend == "pygame" and pg_mod is not None and pg_channel is not None and not ring_state["muted"]:
                try:
                    now_m = time.monotonic()
                    busy = bool(pg_channel.get_busy())
                    queued = pg_channel.get_queue() is not None
                    if not (busy and queued):
                        with lock:
                            ready = ring_state["primed"] or (
                                ring_state["buf_samples"] >= jitter_target
                                or (
                                    ring_state["buf_samples"] > 0
                                    and ring_state["first_fill_t"] > 0.0
                                    and (now_m - ring_state["first_fill_t"]) >= 0.20
                                )
                            )
                            parts: List[np.ndarray] = []
                            if ready and ring_state["buf_samples"] > 0:
                                ring_state["primed"] = True
                                target_pop = int(round(sample_rate * (0.20 if not busy else 0.16)))
                                popped = 0
                                if len(ring_state["cb_rem"]) > 0:
                                    parts.append(ring_state["cb_rem"])
                                    popped += len(ring_state["cb_rem"])
                                    ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - len(ring_state["cb_rem"]))
                                    ring_state["cb_rem"] = np.zeros(0, dtype=np.int16)
                                while ring and popped < target_pop:
                                    a = ring.popleft()
                                    parts.append(a)
                                    popped += len(a)
                                    ring_state["buf_samples"] = max(0, ring_state["buf_samples"] - len(a))
                            elif busy and (now_m - ring_state["last_audio_t"]) >= 0.18:
                                ring_state["primed"] = False
                                ring_state["first_fill_t"] = 0.0

                        if parts:
                            pcm = parts[0] if len(parts) == 1 else np.concatenate(parts)
                            snd = pg_mod.mixer.Sound(buffer=pcm.tobytes())
                            if not pg_channel.get_busy():
                                pg_channel.play(snd)
                            elif pg_channel.get_queue() is None:
                                pg_channel.queue(snd)
                except Exception:
                    pass
            elif not got_pcm and backend != "sounddevice":
                time.sleep(0.005)
    finally:
        with lock:
            _clear_ring()
        if sd_stream is not None:
            try:
                sd_stream.stop()
                sd_stream.close()
            except Exception:
                pass
        if pg_channel is not None:
            try:
                pg_channel.stop()
            except Exception:
                pass


class _SdrAsyncReader:
    """
    Decouples SDR stream USB/TCP reads from multi-channel DSP and TUI rendering using a
    bounded queue so slow CPU frames never drop/chop USB buffers.
    """

    def __init__(self, stream: Any, need_bytes: int, max_chunks: int = 24):
        self.stream = stream
        self.need_bytes = int(need_bytes)
        self._q: "queue.Queue[bytes]" = queue.Queue(maxsize=max(4, int(max_chunks)))
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._run, name="ApexBOSVoxSdrReader", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop_ev.is_set():
            try:
                raw = self.stream.read_exact_bytes(self.need_bytes)
            except Exception:
                time.sleep(0.01)
                continue
            if not raw or len(raw) < self.need_bytes:
                time.sleep(0.005)
                continue
            try:
                self._q.put_nowait(raw)
            except queue.Full:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._q.put_nowait(raw)
                except queue.Full:
                    pass

    def get_chunk(self, timeout: float = 0.05) -> Optional[bytes]:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self):
        self._stop_ev.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None


class VoxAudioSink:
    """
    Cross-platform asynchronous speaker sink for 16 kHz mono PCM voice playback.
    Runs speaker feeding in a dedicated child `multiprocessing.Process` with a ~220 ms
    jitter ring buffer (`sounddevice`/PortAudio primary, `pygame.mixer` fallback) to
    eliminate GIL/demod stuttering, falling back cleanly to no-op on headless hosts.
    """

    def __init__(
        self,
        sample_rate: int = VOX_DEMOD_RATE,
        muted: bool = False,
        volume: float = 0.8,
        listen_channel: Optional[int] = None,
        preferred_backend: str = "auto",
        use_process: Optional[bool] = None,
    ):
        self.sample_rate = int(sample_rate)
        self.muted = bool(muted)
        self.volume = min(1.0, max(0.0, float(volume)))
        self.listen_channel = int(listen_channel) if listen_channel is not None else None
        self.preferred_backend = str(preferred_backend or "auto").strip().lower()

        if use_process is None:
            # Keep in-process when disabled ("none") or when a synthetic unit-test mock module is injected
            sd_mod = sys.modules.get("sounddevice")
            sd_is_mock = (sd_mod is not None and getattr(sd_mod, "__spec__", None) is None)
            if self.preferred_backend == "none" or (self.preferred_backend == "sounddevice" and sd_is_mock):
                self.use_process = False
            else:
                self.use_process = True
        else:
            self.use_process = bool(use_process)

        self.backend = "none"
        self.last_error = ""
        self._lock = threading.Lock()
        self._pcm_queue: collections.deque = collections.deque(maxlen=16)
        self._cb_rem = np.zeros(0, dtype=np.int16)
        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._sd_stream = None
        self._pg_channel = None
        self._pg_thread = None
        self._pg_mod = None
        self._proc = None
        self._proc_pcm_q = None
        self._proc_ctrl_q = None
        self._proc_status_q = None
        self._proc_stop_ev = None
        self._opened = False

    def _poll_proc_status(self, timeout: float = 0.0):
        if self._proc_status_q is None:
            return
        try:
            if timeout > 0.0:
                bk, err = self._proc_status_q.get(timeout=timeout)
            else:
                bk, err = self._proc_status_q.get_nowait()
            self.backend = str(bk or "none")
            if err:
                self.last_error = str(err)
        except Exception:
            pass

    def start(self) -> str:
        """Initializes dedicated audio process/backend lazily (skipped while muted)."""
        if self._opened or self.muted:
            return self.backend
        self._stop_ev.clear()

        if self.preferred_backend == "none":
            self.backend = "none"
            self._opened = True
            return self.backend

        if self.use_process:
            try:
                ctx = multiprocessing.get_context("spawn") if sys.platform == "win32" else multiprocessing
                self._proc_pcm_q = ctx.Queue(maxsize=32)
                self._proc_ctrl_q = ctx.Queue(maxsize=16)
                self._proc_status_q = ctx.Queue(maxsize=4)
                self._proc_stop_ev = ctx.Event()
                self._proc = ctx.Process(
                    target=_vox_audio_process_main,
                    args=(
                        self.sample_rate,
                        self.preferred_backend,
                        self.muted,
                        self._proc_pcm_q,
                        self._proc_ctrl_q,
                        self._proc_status_q,
                        self._proc_stop_ev,
                    ),
                    name="ApexBOSVoxAudioProc",
                    daemon=True,
                )
                self._proc.start()
                self._opened = True
                self._poll_proc_status(timeout=1.0)
                return self.backend
            except Exception as exc:
                self.last_error = str(exc)
                self.use_process = False
                self._proc = None

        try_sd = self.preferred_backend in ("auto", "sounddevice", "sd")
        try_pg = self.preferred_backend in ("auto", "pygame", "mixer")

        if try_sd and self._try_start_sounddevice():
            self._opened = True
            return self.backend
        if try_pg and self._try_start_pygame():
            self._opened = True
            return self.backend
        self.backend = "none"
        return self.backend

    def _try_start_sounddevice(self) -> bool:
        try:
            import sounddevice as sd
            stream = sd.OutputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=960,
                callback=self._sd_callback,
            )
            stream.start()
            self._sd_stream = stream
            self.backend = "sounddevice"
            return True
        except Exception as exc:
            self.last_error = str(exc)
            return False

    def _sd_callback(self, outdata, frames, time_info, status):
        out_col = outdata[:, 0]
        if self.muted or self._stop_ev.is_set():
            out_col.fill(0)
            return
        written = 0
        with self._lock:
            if len(self._cb_rem) > 0:
                take = min(frames, len(self._cb_rem))
                out_col[:take] = self._cb_rem[:take]
                self._cb_rem = self._cb_rem[take:]
                written += take
            while written < frames and self._pcm_queue:
                chunk = self._pcm_queue.popleft()
                need = frames - written
                if len(chunk) <= need:
                    out_col[written:written + len(chunk)] = chunk
                    written += len(chunk)
                else:
                    out_col[written:] = chunk[:need]
                    self._cb_rem = chunk[need:]
                    written = frames
        if written < frames:
            out_col[written:].fill(0)

    def _try_start_pygame(self) -> bool:
        try:
            if sys.platform != "win32" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
            import pygame
            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=self.sample_rate, size=-16, channels=1, buffer=1024)
            init_cfg = pygame.mixer.get_init()
            if init_cfg and init_cfg[0] != self.sample_rate:
                pygame.mixer.quit()
                pygame.mixer.init(frequency=self.sample_rate, size=-16, channels=1, buffer=1024)
            self._pg_mod = pygame
            self._pg_channel = pygame.mixer.Channel(0)
            self.backend = "pygame"
            self._pg_thread = threading.Thread(
                target=self._pygame_feeder_loop,
                name="ApexBOSVoxAudio",
                daemon=True,
            )
            self._pg_thread.start()
            return True
        except Exception as exc:
            self.last_error = str(exc)
            return False

    def _pygame_feeder_loop(self):
        pg = self._pg_mod
        ch = self._pg_channel
        if pg is None or ch is None:
            return
        while not self._stop_ev.is_set():
            self._wake_ev.wait(0.01)
            self._wake_ev.clear()
            if self._stop_ev.is_set():
                break
            if self.muted:
                try:
                    ch.stop()
                except Exception:
                    pass
                with self._lock:
                    self._pcm_queue.clear()
                    self._cb_rem = np.zeros(0, dtype=np.int16)
                continue
            try:
                busy = bool(ch.get_busy())
                queued = ch.get_queue() is not None
                if busy and queued:
                    continue
                parts = []
                total_samps = 0
                with self._lock:
                    while self._pcm_queue and total_samps < int(self.sample_rate * 0.22):
                        arr = self._pcm_queue.popleft()
                        parts.append(arr)
                        total_samps += len(arr)
                if not parts:
                    continue
                pcm = parts[0] if len(parts) == 1 else np.concatenate(parts)
                snd = pg.mixer.Sound(buffer=pcm.tobytes())
                if not ch.get_busy():
                    ch.play(snd)
                elif ch.get_queue() is None:
                    ch.queue(snd)
            except Exception:
                pass

    def push_pcm(self, pcm_int16: np.ndarray):
        """Queues 16 kHz mono int16 PCM safely without blocking the caller thread."""
        if self.muted or pcm_int16 is None or len(pcm_int16) == 0:
            return
        if not self._opened:
            self.start()
        if self._proc is not None:
            self._poll_proc_status(0.0)
        if self.backend == "none" and self._proc is None:
            return
        if pcm_int16.dtype != np.int16:
            pcm_int16 = np.clip(pcm_int16, -32767, 32767).astype(np.int16)
        pcm_arr = np.ascontiguousarray(pcm_int16, dtype=np.int16)
        if self._proc is not None and self._proc_pcm_q is not None and self._proc.is_alive():
            raw_b = pcm_arr.tobytes()
            try:
                self._proc_pcm_q.put_nowait(raw_b)
            except Exception:
                try:
                    self._proc_pcm_q.get_nowait()
                except Exception:
                    pass
                try:
                    self._proc_pcm_q.put_nowait(raw_b)
                except Exception:
                    pass
            return
        with self._lock:
            self._pcm_queue.append(pcm_arr)
        self._wake_ev.set()

    def set_muted(self, muted: bool):
        new_val = bool(muted)
        self.muted = new_val
        if new_val:
            with self._lock:
                self._pcm_queue.clear()
                self._cb_rem = np.zeros(0, dtype=np.int16)
            if self._pg_channel is not None:
                try:
                    self._pg_channel.stop()
                except Exception:
                    pass
        else:
            if not self._opened:
                self.start()
        if self._proc_ctrl_q is not None and self._proc is not None and self._proc.is_alive():
            try:
                self._proc_ctrl_q.put_nowait(("mute", new_val))
            except Exception:
                pass
        self._wake_ev.set()

    def toggle_mute(self) -> bool:
        self.set_muted(not self.muted)
        return self.muted

    def close(self):
        self._stop_ev.set()
        self._wake_ev.set()
        if self._proc_stop_ev is not None:
            try:
                self._proc_stop_ev.set()
            except Exception:
                pass
        if self._proc_ctrl_q is not None:
            try:
                self._proc_ctrl_q.put_nowait(("stop",))
            except Exception:
                pass
        if self._proc is not None:
            try:
                if self._proc.is_alive():
                    self._proc.join(timeout=0.8)
                if self._proc.is_alive():
                    self._proc.terminate()
                    self._proc.join(timeout=0.3)
            except Exception:
                pass
            self._proc = None
        for q_obj in (self._proc_pcm_q, self._proc_ctrl_q, self._proc_status_q):
            if q_obj is not None:
                try:
                    q_obj.close()
                    q_obj.cancel_join_thread()
                except Exception:
                    pass
        self._proc_pcm_q = None
        self._proc_ctrl_q = None
        self._proc_status_q = None
        self._proc_stop_ev = None

        with self._lock:
            self._pcm_queue.clear()
            self._cb_rem = np.zeros(0, dtype=np.int16)
        if self._sd_stream is not None:
            try:
                self._sd_stream.stop()
                self._sd_stream.close()
            except Exception:
                pass
            self._sd_stream = None
        if self._pg_channel is not None:
            try:
                self._pg_channel.stop()
            except Exception:
                pass
            self._pg_channel = None
        if self._pg_thread is not None and self._pg_thread.is_alive():
            self._pg_thread.join(timeout=0.4)
        self._pg_thread = None
        self._opened = False


# ---------------------------------------------------------------------------
# Clean-Room ITU-T Q.23 DTMF Tone & Sequence Detector (Goertzel Filter Bank)
# ---------------------------------------------------------------------------
class DtmfToneDetector:
    """
    Voice-immune Goertzel DTMF decoder for NFM audio streams (default 16 kHz):
      - Evaluates all 8 fundamental DTMF tones + 8 second-harmonic rejection bins
        on Hann-windowed overlapping frames (24 ms window, 12 ms hop).
      - Enforces twist tolerance, dominant-pair isolation, energy ratio, and
        second-harmonic suppression to prevent false triggers on human voice.
      - Assembles multi-digit DTMF sequences (e.g. '*1234', '551', '#123') and
        emits completed sequences upon inter-sequence silence or carrier drop.
    """

    def __init__(
        self,
        sample_rate: float = float(VOX_DEMOD_RATE),
        min_tone_ms: float = 36.0,
        min_gap_ms: float = 24.0,
        seq_timeout_sec: float = 1.2,
        min_digits: int = 2,
        max_digits: int = 16,
    ):
        self.sample_rate = float(sample_rate)
        self.win_n = max(128, int(round(self.sample_rate * 0.024)))   # 24 ms (~384 samples @ 16 kHz)
        self.hop_n = max(64, self.win_n // 2)                         # 12 ms hop (~192 samples)
        self.hop_ms = (self.hop_n * 1000.0) / self.sample_rate
        self.min_tone_hops = max(2, int(round(float(min_tone_ms) / self.hop_ms)))
        self.min_gap_hops = max(1, int(round(float(min_gap_ms) / self.hop_ms)))
        self.seq_timeout_sec = max(0.25, float(seq_timeout_sec))
        self.min_digits = max(1, int(min_digits))
        self.max_digits = max(self.min_digits, int(max_digits))

        self._window = np.hanning(self.win_n).astype(np.float32)
        self._win_energy_norm = float(np.sum(self._window ** 2)) + 1e-12
        n_idx = np.arange(self.win_n, dtype=np.float32)

        all_freqs = list(DTMF_LOW_FREQS) + list(DTMF_HIGH_FREQS)
        harm_freqs = [2.0 * f for f in all_freqs]
        self._basis_fund = np.exp(
            -2j * np.pi * np.outer(all_freqs, n_idx) / self.sample_rate
        ).astype(np.complex64)
        self._basis_harm = np.exp(
            -2j * np.pi * np.outer(harm_freqs, n_idx) / self.sample_rate
        ).astype(np.complex64)

        self._audio_tail = np.zeros(0, dtype=np.float32)
        self._cur_sym: Optional[str] = None
        self._cur_sym_hops: int = 0
        self._cur_sym_emitted: bool = False
        self._gap_hops: int = 0

        self._seq_digits: List[str] = []
        self._seq_tone_ms: List[int] = []
        self._seq_last_tone_time: float = 0.0
        self._stream_time_sec: float = 0.0

    def reset_sequence(self):
        self._seq_digits.clear()
        self._seq_tone_ms.clear()
        self._seq_last_tone_time = 0.0

    def _classify_frame(self, frame: np.ndarray) -> Optional[str]:
        wf = (frame - float(np.mean(frame))) * self._window
        total_e = float(np.dot(wf, wf))
        if total_e < 1e-6:
            return None

        fund_proj = self._basis_fund @ wf
        fund_p = (2.0 * (fund_proj.real ** 2 + fund_proj.imag ** 2)) / self._win_energy_norm
        low_p = fund_p[:4]
        high_p = fund_p[4:]

        li = int(np.argmax(low_p))
        hi = int(np.argmax(high_p))
        p_low = float(low_p[li])
        p_high = float(high_p[hi])
        if p_low <= 1e-10 or p_high <= 1e-10:
            return None

        pair_ratio = (p_low + p_high) / (total_e + 1e-12)
        if pair_ratio < 0.42:
            return None

        twist_db = abs(10.0 * math.log10((p_high + 1e-12) / (p_low + 1e-12)))
        if twist_db > 10.5:
            return None

        low_sorted = np.sort(low_p)
        high_sorted = np.sort(high_p)
        if (p_low / (float(low_sorted[-2]) + 1e-12)) < 7.0:
            return None
        if (p_high / (float(high_sorted[-2]) + 1e-12)) < 7.0:
            return None

        harm_proj = self._basis_harm @ wf
        harm_p = (2.0 * (harm_proj.real ** 2 + harm_proj.imag ** 2)) / self._win_energy_norm
        if p_low < float(harm_p[li]) * 5.0 or p_high < float(harm_p[4 + hi]) * 5.0:
            return None

        return DTMF_KEYPAD[li][hi]

    def _flush_pending_if_ready(self, force: bool = False) -> Optional[Tuple[str, List[int]]]:
        if not self._seq_digits:
            return None
        if force or (self._stream_time_sec - self._seq_last_tone_time) >= self.seq_timeout_sec or len(self._seq_digits) >= self.max_digits:
            code = "".join(self._seq_digits)
            durs = list(self._seq_tone_ms)
            self.reset_sequence()
            if len(code) >= self.min_digits:
                return (code, durs)
        return None

    def flush(self) -> Optional[Tuple[str, List[int]]]:
        """Forces completion of any buffered DTMF sequence (e.g. on carrier squelch drop)."""
        if self._cur_sym is not None and self._cur_sym_emitted and self._seq_tone_ms:
            self._seq_tone_ms[-1] = int(round(self._cur_sym_hops * self.hop_ms))
        self._cur_sym = None
        self._cur_sym_hops = 0
        self._cur_sym_emitted = False
        self._gap_hops = self.min_gap_hops
        return self._flush_pending_if_ready(force=True)

    def process_audio(self, audio: np.ndarray, carrier_active: bool = True) -> List[Tuple[str, List[int]]]:
        """Feeds demodulated NFM audio samples and returns any completed (dtmf_code, tone_ms_list) sequences."""
        out: List[Tuple[str, List[int]]] = []
        if audio is None or len(audio) == 0:
            if not carrier_active:
                flushed = self.flush()
                if flushed is not None:
                    out.append(flushed)
            return out

        if not carrier_active:
            self._stream_time_sec += len(audio) / self.sample_rate
            self._audio_tail = np.zeros(0, dtype=np.float32)
            flushed = self.flush()
            if flushed is not None:
                out.append(flushed)
            return out

        buf = np.concatenate([self._audio_tail, audio.astype(np.float32, copy=False)]) if len(self._audio_tail) > 0 else audio.astype(np.float32, copy=False)
        pos = 0
        n_buf = len(buf)
        while pos + self.win_n <= n_buf:
            frame = buf[pos : pos + self.win_n]
            pos += self.hop_n
            self._stream_time_sec += self.hop_ms / 1000.0
            sym = self._classify_frame(frame)

            if sym is not None:
                if sym == self._cur_sym:
                    self._cur_sym_hops += 1
                    self._gap_hops = 0
                    if not self._cur_sym_emitted and self._cur_sym_hops >= self.min_tone_hops:
                        self._seq_digits.append(sym)
                        self._seq_tone_ms.append(int(round(self._cur_sym_hops * self.hop_ms)))
                        self._cur_sym_emitted = True
                        self._seq_last_tone_time = self._stream_time_sec
                        if len(self._seq_digits) >= self.max_digits:
                            flushed = self._flush_pending_if_ready(force=True)
                            if flushed is not None:
                                out.append(flushed)
                    elif self._cur_sym_emitted and self._seq_tone_ms:
                        self._seq_tone_ms[-1] = int(round(self._cur_sym_hops * self.hop_ms))
                        self._seq_last_tone_time = self._stream_time_sec
                else:
                    self._cur_sym = sym
                    self._cur_sym_hops = 1
                    self._cur_sym_emitted = False
                    self._gap_hops = 0
            else:
                self._gap_hops += 1
                if self._gap_hops >= self.min_gap_hops:
                    self._cur_sym = None
                    self._cur_sym_hops = 0
                    self._cur_sym_emitted = False
                flushed = self._flush_pending_if_ready(force=False)
                if flushed is not None:
                    out.append(flushed)

        self._audio_tail = buf[pos:].copy() if pos < n_buf else np.zeros(0, dtype=np.float32)
        return out


# ---------------------------------------------------------------------------
# Synthetic NFM DTMF & Voice IQ Signal Generators (for --mock & Tests)
# ---------------------------------------------------------------------------
def generate_vox_audio_iq(
    audio_waveform: np.ndarray,
    sample_rate: int = VOX_DEFAULT_SAMPLE_RATE,
    center_freq: int = AAR_BAND_CENTER_HZ,
    channel_freq: int = 160740000,
    audio_rate: int = VOX_DEMOD_RATE,
    fm_dev_hz: float = 2500.0,
    snr_db: float = 24.0,
    seed: int = 160,
) -> bytes:
    """Synthesizes realistic 8-bit unsigned RTL-SDR IQ bytes from any 16 kHz mono audio waveform."""
    rng = np.random.default_rng(seed)
    sr = float(sample_rate)
    audio_arr = np.asarray(audio_waveform, dtype=np.float32)
    t_in = np.linspace(0.0, 1.0, len(audio_arr), endpoint=False)
    n_tot = max(1, int(round(len(audio_arr) * (sr / float(audio_rate)))))
    t_out = np.linspace(0.0, 1.0, n_tot, endpoint=False)
    audio_up = np.interp(t_out, t_in, audio_arr).astype(np.float64)

    phase_fm = 2.0 * math.pi * (fm_dev_hz / sr) * np.cumsum(audio_up, dtype=np.float64)
    df_hz = float(channel_freq - center_freq)
    t_all = np.arange(n_tot, dtype=np.float64) / sr
    carrier = np.exp(1j * (2.0 * math.pi * df_hz * t_all + phase_fm)).astype(np.complex64)

    amp = 42.0
    noise_std = amp / (10.0 ** (float(snr_db) / 20.0)) / math.sqrt(2.0)
    noise = (rng.standard_normal(n_tot) + 1j * rng.standard_normal(n_tot)).astype(np.complex64) * float(noise_std)
    sig = carrier * amp + noise

    i_u8 = np.clip(np.round(sig.real + 127.5), 0, 255).astype(np.uint8)
    q_u8 = np.clip(np.round(sig.imag + 127.5), 0, 255).astype(np.uint8)
    inter = np.empty(n_tot * 2, dtype=np.uint8)
    inter[0::2] = i_u8
    inter[1::2] = q_u8
    return inter.tobytes()


def generate_bell_dtmf_iq(
    code: str,
    sample_rate: int = VOX_DEFAULT_SAMPLE_RATE,
    center_freq: int = AAR_BAND_CENTER_HZ,
    channel_freq: int = 160740000,
    tone_ms: float = 85.0,
    gap_ms: float = 55.0,
    lead_silence_ms: float = 40.0,
    tail_silence_ms: float = 160.0,
    fm_dev_hz: float = 2500.0,
    snr_db: float = 22.0,
    seed: int = 160,
) -> bytes:
    """Generates realistic 8-bit unsigned RTL-SDR IQ bytes containing an NFM DTMF sequence."""
    rng = np.random.default_rng(seed)
    sr = float(sample_rate)
    audio_segs: List[np.ndarray] = []

    n_lead = int(round(sr * lead_silence_ms / 1000.0))
    if n_lead > 0:
        audio_segs.append(np.zeros(n_lead, dtype=np.float32))

    n_tone = max(1, int(round(sr * tone_ms / 1000.0)))
    n_gap = max(1, int(round(sr * gap_ms / 1000.0)))
    t_tone = np.arange(n_tone, dtype=np.float64) / sr

    for idx_c, ch_sym in enumerate(str(code).strip().upper()):
        pair = DTMF_CHAR_TO_FREQS.get(ch_sym)
        if pair is None:
            continue
        f_lo, f_hi = pair
        wave = 0.5 * (np.sin(2.0 * math.pi * f_lo * t_tone) + np.sin(2.0 * math.pi * f_hi * t_tone))
        audio_segs.append(wave.astype(np.float32))
        if idx_c + 1 < len(code):
            audio_segs.append(np.zeros(n_gap, dtype=np.float32))

    n_tail = int(round(sr * tail_silence_ms / 1000.0))
    if n_tail > 0:
        audio_segs.append(np.zeros(n_tail, dtype=np.float32))

    audio = np.concatenate(audio_segs) if audio_segs else np.zeros(int(sr * 0.1), dtype=np.float32)
    n_tot = len(audio)
    phase_fm = 2.0 * math.pi * (fm_dev_hz / sr) * np.cumsum(audio, dtype=np.float64)
    df_hz = float(channel_freq - center_freq)
    t_all = np.arange(n_tot, dtype=np.float64) / sr
    carrier = np.exp(1j * (2.0 * math.pi * df_hz * t_all + phase_fm)).astype(np.complex64)

    amp = 42.0
    noise_std = amp / (10.0 ** (float(snr_db) / 20.0)) / math.sqrt(2.0)
    noise = (rng.standard_normal(n_tot) + 1j * rng.standard_normal(n_tot)).astype(np.complex64) * float(noise_std)
    sig = carrier * amp + noise

    i_u8 = np.clip(np.round(sig.real + 127.5), 0, 255).astype(np.uint8)
    q_u8 = np.clip(np.round(sig.imag + 127.5), 0, 255).astype(np.uint8)
    inter = np.empty(n_tot * 2, dtype=np.uint8)
    inter[0::2] = i_u8
    inter[1::2] = q_u8
    return inter.tobytes()


generate_vox_dtmf_iq = generate_bell_dtmf_iq


# ---------------------------------------------------------------------------
# Per-Channel NFM Voice + DTMF Demodulator (Two-Stage Fast Decimation)
# ---------------------------------------------------------------------------
def _choose_two_stage_decim(total_decim: int) -> Tuple[int, int]:
    """Splits a large integer decimation ratio into two fast stages (d1, d2) with d1 * d2 == total_decim."""
    d = max(1, int(total_decim))
    if d <= 16:
        return d, 1
    best = (d, 1)
    root = int(math.sqrt(d))
    for k in range(root, 1, -1):
        if d % k == 0:
            d1, d2 = max(k, d // k), min(k, d // k)
            best = (d1, d2)
            break
    return best


class VoxChannelDemodulator:
    """
    Monitors a single AAR VHF 12.5 kHz narrowband FM channel for BOTH live voice audio
    and DTMF crossing/switch tones:
      - Frequency shifts channel to baseband & decimates in two stages to 16 kHz complex baseband.
      - Tracks channel noise floor and gates heavy FM discrimination/voice/DTMF work
        behind carrier squelch (zero CPU wasted on atan2/Goertzel during channel silence).
      - Conditions un-squelched voice audio (300-3400 Hz BPF, AGC, soft limiting) for
        speaker playback alongside Goertzel DTMF sequence emission.
    """

    def __init__(
        self,
        input_rate: int,
        channel_id: int,
        freq_hz: int,
        min_digits: int = 2,
        seq_timeout_sec: float = 1.2,
        squelch_snr_db: float = 8.0,
        squelch_db: Optional[float] = None,
        squelch_hang_sec: float = 0.25,
    ):
        self.input_rate = int(input_rate)
        self.channel_id = int(channel_id)
        self.freq_hz = int(freq_hz)
        self.squelch_snr_db = float(squelch_snr_db)
        self.squelch_db: Optional[float] = float(squelch_db) if squelch_db is not None else None
        self.squelch_hang_sec = max(0.0, float(squelch_hang_sec))

        total_decim = max(1, int(round(float(self.input_rate) / float(VOX_DEMOD_RATE))))
        self.d1, self.d2 = _choose_two_stage_decim(total_decim)
        self.mid_rate = float(self.input_rate) / float(self.d1)
        self.actual_demod_rate = self.mid_rate / float(self.d2)

        cut1 = min(0.45, max(0.02, 0.42 / float(self.d1)))
        taps1 = min(191, max(45, 6 * self.d1 + 1))
        if taps1 % 2 == 0:
            taps1 += 1
        self.lpf1 = grabber.WindowedSincFilter(self.d1, cut1, taps1)

        cut2 = min(0.45, 6000.0 / float(self.mid_rate))
        taps2 = min(127, max(35, 6 * self.d2 + 1))
        if taps2 % 2 == 0:
            taps2 += 1
        self.lpf2 = grabber.WindowedSincFilter(self.d2, cut2, taps2)

        self.detector = DtmfToneDetector(
            sample_rate=self.actual_demod_rate,
            min_digits=min_digits,
            seq_timeout_sec=seq_timeout_sec,
        )
        self.voice_conditioner = VoiceAudioConditioner(sample_rate=self.actual_demod_rate)
        self.phase_acc = 0.0
        self.prev_sample = np.complex64(1.0 + 0.0j)
        self._noise_floor_db: Optional[float] = None
        self._squelch_open: bool = False
        self._stream_time_sec: float = 0.0
        self._squelch_hang_until: float = 0.0
        self._carrier_drop_chunks: int = 3
        self.last_carrier_active: bool = False
        self.last_voice_audio: Optional[np.ndarray] = None
        self.last_hp_rms: float = 2.0

        self.last_sync_count = 0
        self.last_fec_good = 0
        self.last_fec_bad = 0
        self.last_bursts = 0

    def set_squelch(self, squelch_db: Optional[float] = None, squelch_snr_db: Optional[float] = None):
        self.squelch_db = float(squelch_db) if squelch_db is not None else None
        if squelch_snr_db is not None:
            self.squelch_snr_db = max(1.0, float(squelch_snr_db))

    def _build_packet(self, code: str, tone_ms: List[int], rssi_db: float, snr_db: float, est_df_hz: float) -> Dict[str, Any]:
        hex_str = code.encode("ascii", errors="ignore").hex().upper()
        return {
            "protocol": "bell",
            "type_name": "BELL_DTMF",
            "channel": self.channel_id,
            "aar_channel": self.channel_id,
            "freq_hz": self.freq_hz,
            "freq_offset_hz": round(float(est_df_hz), 1),
            "dtmf_code": code,
            "code": code,
            "digits": len(code),
            "tone_ms": tone_ms,
            "rssi": round(float(rssi_db), 2),
            "rssi_dbfs": round(float(rssi_db), 2),
            "snr_db": round(float(snr_db), 1),
            "rate": "DTMF",
            "hex": hex_str,
            "length": len(code),
            "timestamp": datetime.now().isoformat(),
            "_scroll_ptc_": f"[VOX AAR{self.channel_id:03d}] DTMF '{code}' ({self.freq_hz/1e6:.4f} MHz)",
        }

    def process_iq(
        self,
        iq_complex: np.ndarray,
        center_freq: int,
        capture_voice: bool = False,
    ) -> Tuple[List[Dict[str, Any]], float]:
        self.last_voice_audio = None
        n = len(iq_complex)
        if n == 0:
            return [], -100.0
        df = float(self.freq_hz - center_freq)
        dt = 1.0 / float(self.input_rate)
        idx = np.arange(n, dtype=np.float64)
        lo = np.exp(-2j * math.pi * (self.phase_acc + df * idx * dt)).astype(np.complex64)
        self.phase_acc = float((self.phase_acc + df * n * dt) % 1.0)

        bb = self.lpf2.process(self.lpf1.process(iq_complex * lo))
        return self.process_baseband(bb, capture_voice=capture_voice)

    def process_baseband(
        self,
        bb: np.ndarray,
        capture_voice: bool = False,
    ) -> Tuple[List[Dict[str, Any]], float]:
        self.last_voice_audio = None
        if len(bb) < 32:
            return [], -100.0

        ch_rssi = grabber.compute_signal_power_dbfs(bb)
        chunk_dur = float(len(bb)) / float(max(1.0, self.actual_demod_rate))
        self._stream_time_sec += chunk_dur

        blk_n = max(64, int(round(self.actual_demod_rate * 0.02)))
        n_blks = max(1, len(bb) // blk_n)
        pwr = (bb[: n_blks * blk_n].real ** 2 + bb[: n_blks * blk_n].imag ** 2).reshape(n_blks, blk_n)
        blk_db = 10.0 * np.log10(np.mean(pwr, axis=1) / (127.5 ** 2) + 1e-12)
        min_blk_db = float(np.percentile(blk_db, 20))
        peak_blk_db = float(np.max(blk_db))

        # Freeze baseline noise-floor tracking while squelch is open so steady carriers do not choke themselves
        if self._noise_floor_db is None:
            self._noise_floor_db = min_blk_db
        elif not self._squelch_open:
            if min_blk_db < self._noise_floor_db:
                self._noise_floor_db = 0.75 * self._noise_floor_db + 0.25 * min_blk_db
            else:
                self._noise_floor_db = 0.94 * self._noise_floor_db + 0.06 * min_blk_db

        snr_db = max(0.0, peak_blk_db - float(self._noise_floor_db))

        if self.squelch_db is not None:
            # Explicit user dBFS squelch threshold with 2.5 dB hysteresis + hang timer
            open_crit = float(ch_rssi) >= float(self.squelch_db)
            hold_crit = float(ch_rssi) >= (float(self.squelch_db) - 2.5)
        else:
            # AUTO mode: fast 400-sample FM noise-quieting discriminator probe + SNR
            probe = bb[: min(len(bb), 400)]
            if len(probe) >= 16:
                probe_disc = np.angle(probe[1:] * np.conj(probe[:-1])).astype(np.float32)
                hp_rms = float(math.sqrt(float(np.mean(np.diff(probe_disc) ** 2))))
            else:
                hp_rms = 2.0
            self.last_hp_rms = hp_rms
            hiss_thresh = max(0.32, min(1.30, 1.35 - 0.075 * float(self.squelch_snr_db)))
            open_crit = (hp_rms <= hiss_thresh) or (snr_db >= float(self.squelch_snr_db) and hp_rms <= 1.20)
            hold_crit = (hp_rms <= (hiss_thresh + 0.20)) or (
                snr_db >= max(2.0, float(self.squelch_snr_db) - 2.5) and hp_rms <= 1.30
            )

        if open_crit:
            self._squelch_open = True
            self._squelch_hang_until = self._stream_time_sec + self.squelch_hang_sec
        elif self._squelch_open:
            if hold_crit or (self._stream_time_sec < self._squelch_hang_until):
                self._squelch_open = True
            else:
                self._squelch_open = False

        carrier_active = self._squelch_open
        self.last_carrier_active = carrier_active

        if not carrier_active:
            self.prev_sample = bb[-1]
            self._carrier_drop_chunks += 1
            self.voice_conditioner.notify_squelch_closed()
            if self._carrier_drop_chunks >= 2:
                seqs = self.detector.process_audio(np.zeros(0, dtype=np.float32), carrier_active=False)
            else:
                seqs = []
            packets = [self._build_packet(code, durs, ch_rssi, snr_db, 0.0) for code, durs in seqs]
            self.last_sync_count = len(packets)
            self.last_fec_good = len(packets)
            self.last_fec_bad = 0
            self.last_bursts = 0
            return packets, ch_rssi

        ext = np.empty(len(bb) + 1, dtype=np.complex64)
        ext[0] = self.prev_sample
        ext[1:] = bb
        self.prev_sample = bb[-1]
        disc = np.angle(ext[1:] * np.conj(ext[:-1])).astype(np.float32)

        est_df_hz = max(-5500.0, min(5500.0, float(np.median(disc) * self.actual_demod_rate / (2.0 * math.pi))))

        self._carrier_drop_chunks = 0
        linear_audio = self.voice_conditioner.condition_linear(disc)
        seqs = self.detector.process_audio(linear_audio, carrier_active=True)

        if capture_voice:
            self.last_voice_audio = self.voice_conditioner.finish_voice(linear_audio)

        packets = [self._build_packet(code, durs, ch_rssi, snr_db, est_df_hz) for code, durs in seqs]
        self.last_sync_count = len(packets)
        self.last_fec_good = len(packets)
        self.last_fec_bad = 0
        self.last_bursts = 1
        return packets, ch_rssi

    def flush(self, rssi_db: float = -60.0) -> List[Dict[str, Any]]:
        res = self.detector.flush()
        if res is None:
            return []
        code, durs = res
        return [self._build_packet(code, durs, rssi_db, 15.0, 0.0)]


BellChannelDemodulator = VoxChannelDemodulator


class SharedOverlapSaveChannelizer:
    """
    Shared Batched Overlap-Save FFT Channelizer (~35-50x faster than per-channel time-domain DDC).
    Computes ONE shared wideband FFT across all IQ samples and slices all monitored 12.5 kHz AAR
    channels into phase-continuous 16 kHz complex baseband arrays in a single batched IFFT pass.
    """

    def __init__(
        self,
        input_rate: int,
        center_freq: int,
        freqs_by_ch: Dict[int, int],
        target_demod_rate: int = VOX_DEMOD_RATE,
    ):
        self.input_rate = int(input_rate)
        self.center_freq = int(center_freq)
        self.decim = max(4, int(round(float(self.input_rate) / float(target_demod_rate))))
        self.actual_demod_rate = float(self.input_rate) / float(self.decim)
        self.M = 128
        self.V_out = 32
        self.L_out = self.M - self.V_out  # 96 output samples per block
        self.V_in = self.V_out * self.decim
        self.step = self.L_out * self.decim
        self.N_fft = self.M * self.decim

        # Exact Blackman windowed-sinc FIR confined inside [0..V_in] -> zero circular aliasing
        L_fir = self.V_in + 1
        mid = (L_fir - 1) // 2
        m_idx = np.arange(L_fir, dtype=np.float64) - float(mid)
        fc = min(0.45 / float(self.decim), 5600.0 / float(self.input_rate))
        h_raw = (2.0 * fc * np.sinc(2.0 * fc * m_idx)) * np.blackman(L_fir)
        h_raw /= max(1e-12, float(np.sum(h_raw)))
        h_pad = np.zeros(self.N_fft, dtype=np.complex64)
        h_pad[:L_fir] = h_raw.astype(np.float32)

        off = (np.arange(self.M) + (self.M // 2)) % self.M - (self.M // 2)
        self._H_m = (np.fft.fft(h_pad)[off] / float(self.decim)).astype(np.complex64)

        self.channel_ids = sorted(freqs_by_ch.keys())
        self.bin_hz = float(self.input_rate) / float(self.N_fft)
        k0_list: List[int] = []
        rem_df_list: List[float] = []
        idx_rows: List[np.ndarray] = []
        for ch in self.channel_ids:
            df = float(freqs_by_ch[ch] - self.center_freq)
            k0 = int(round(df / self.bin_hz))
            k0_list.append(k0)
            rem_df_list.append(df - float(k0) * self.bin_hz)
            idx_rows.append((k0 + off) % self.N_fft)

        if self.channel_ids:
            self._k0_arr = np.asarray(k0_list, dtype=np.int64)
            self._rem_df = rem_df_list
            self._idx_bank = np.stack(idx_rows, axis=0)  # (C, M)
        else:
            self._k0_arr = np.zeros(0, dtype=np.int64)
            self._rem_df = []
            self._idx_bank = np.zeros((0, self.M), dtype=np.int64)

        self._rem_phase = [0.0 for _ in self.channel_ids]
        self._overlap = np.zeros(self.V_in, dtype=np.complex64)
        self._blk_global = 0

    def channelize(self, iq_complex: np.ndarray) -> Dict[int, np.ndarray]:
        if len(self.channel_ids) == 0 or len(iq_complex) == 0:
            return {}
        iq_c = iq_complex.astype(np.complex64, copy=False)
        work = np.concatenate([self._overlap, iq_c])
        if len(work) < self.N_fft:
            self._overlap = work.copy()
            return {}

        K = (len(work) - self.V_in) // self.step
        if K <= 0:
            self._overlap = work.copy()
            return {}

        self._overlap = work[K * self.step:].copy()
        s0 = work.strides[0]
        frames = np.lib.stride_tricks.as_strided(
            work,
            shape=(K, self.N_fft),
            strides=(self.step * s0, s0),
        )
        spec = np.fft.fft(frames, axis=1)  # (K, N_fft)
        bank = spec[:, self._idx_bank] * self._H_m[None, None, :]  # (K, C, M)

        b_idx = np.arange(self._blk_global, self._blk_global + K, dtype=np.float64)
        blk_ph = np.exp(
            -2j * math.pi * ((self._k0_arr[None, :] * float(self.step) * b_idx[:, None]) % float(self.N_fft)) / float(self.N_fft)
        ).astype(np.complex64)  # (K, C)

        td = np.fft.ifft(bank, axis=2)[:, :, self.V_out:] * blk_ph[:, :, None]  # (K, C, L_out)
        C = len(self.channel_ids)
        n_out = K * self.L_out
        bb_all = np.transpose(td, (1, 0, 2)).reshape(C, n_out)
        self._blk_global += K

        out: Dict[int, np.ndarray] = {}
        n_idx = None
        for i, ch in enumerate(self.channel_ids):
            bb = bb_all[i]
            rem_df = self._rem_df[i]
            if abs(rem_df) > 0.05:
                if n_idx is None:
                    n_idx = np.arange(n_out, dtype=np.float64)
                dt_out = 1.0 / float(self.actual_demod_rate)
                ph0 = self._rem_phase[i]
                bb = bb * np.exp(-2j * math.pi * (ph0 + rem_df * n_idx * dt_out)).astype(np.complex64)
                self._rem_phase[i] = float((ph0 + rem_df * n_out * dt_out) % 1.0)
            out[ch] = bb
        return out


def build_vox_wire_frames(pkt: Dict[str, Any]) -> Tuple[bytes, List[bytes]]:
    """
    Encodes a decoded AAR VHF DTMF packet into unified ApexBOSFlux/Engine/Spy/Chroma ZMQ multipart frames:
      Frame 0: b'B' + JSON envelope (self-describing across Flux multicast -> Engine & Spy)
      Frame 1: ASCII hex + RSSI
      Frame 2: JSON metadata (for Chroma blips & Spy)
      Frame 3: RSSI tag
    """
    payload_json = json.dumps(pkt, separators=(",", ":")).encode("utf-8")
    wire_frame = b"B" + payload_json
    rssi_val = float(pkt.get("rssi", -75.0))
    hex_str = str(pkt.get("hex") or "")
    hex_frame = f"{hex_str} RSSI:{rssi_val:.1f}".encode("ascii")
    rssi_frame = f"RSSI:{rssi_val:.1f}".encode("ascii")
    return wire_frame, [wire_frame, hex_frame, payload_json, rssi_frame]


build_bell_wire_frames = build_vox_wire_frames


# ---------------------------------------------------------------------------
# ApexBOSVox Application Controller (Voice + DTMF + Multi-SDR + Grabber TUI)
# ---------------------------------------------------------------------------
class ApexBOSVoxApp(latch_mod.GrabberStyleDemodMixin):
    """
    Standalone 160 MHz AAR VHF Voice Monitor & DTMF Grade Crossing Demodulator:
      - Monitors North American AAR VHF voice channels (Ch 007-097, 160.215-161.565 MHz).
      - Streams live squelch-gated voice audio to computer speakers with 'mute'/'unmute'/'m'.
      - Full Grabber-style TUI, commands, per-channel metrics, Auto-PPM, PID Auto-Tuner,
        and live Chroma IQ/control bridge.
    """

    APP_DISPLAY_NAME = "ApexBOSVox"
    FEC_STAGE_LABEL = "DTMF Sequences Decoded   "
    RECENT_HEADER_LABEL = " Recent Decoded AAR VHF DTMF Crossing / Wayside Sequences:"

    def __init__(self, args):
        self.args = args
        self.locked_channels: Set[int] = set()
        self.channels = self._parse_channels(args, locked_out=self.locked_channels)
        self.stream_kind = "mock" if getattr(args, "mock", False) else grabber.resolve_sdr_stream_kind(args)
        self.soapy_args = str(getattr(args, "soapy_args", None) or "").strip()
        self.gain_db, self.gain_tenths = grabber.parse_gain_value(args.gain)
        self.ppm = int(args.ppm)
        self.bias_tee = bool(args.bias_tee)
        self.device = int(args.device)
        self.zmq_port = int(args.zmq_port)
        self.chroma_port = int(args.chroma_port)
        self.ctrl_port = int(args.ctrl_port)
        self.min_digits = max(1, int(getattr(args, "min_digits", 2) or 2))
        self.seq_timeout_sec = max(0.25, float(getattr(args, "seq_timeout", 1.2) or 1.2))
        self.squelch_snr_db = float(getattr(args, "squelch_snr", 8.0) or 8.0)
        self.squelch_db: Optional[float] = self._parse_squelch_value(getattr(args, "squelch", None))
        self.live_max_ch_rssi: float = -100.0
        self.sample_format = "u8"
        self.bytes_per_sample = 2
        self._stop_ev = threading.Event()
        self.stream = None
        self.demods: Dict[int, VoxChannelDemodulator] = {}
        self.channelizer: Optional[SharedOverlapSaveChannelizer] = None
        self.freqs_by_ch: Dict[int, int] = {}
        self.center_freq = AAR_BAND_CENTER_HZ
        self.sample_rate = VOX_DEFAULT_SAMPLE_RATE

        # Speaker voice playback controls
        start_muted = bool(getattr(args, "mute", False))
        audio_vol = float(getattr(args, "volume", 0.8) if getattr(args, "volume", None) is not None else 0.8)
        if audio_vol > 1.0:
            audio_vol /= 100.0
        raw_audio_ch = getattr(args, "audio_ch", None)
        if raw_audio_ch is not None and str(raw_audio_ch).strip().lower() in ("all", "mix", ""):
            raw_audio_ch = None
        elif raw_audio_ch is not None:
            try:
                raw_audio_ch = int(raw_audio_ch)
            except (ValueError, TypeError):
                raw_audio_ch = None
        self.audio_sink = VoxAudioSink(
            sample_rate=VOX_DEMOD_RATE,
            muted=start_muted,
            volume=audio_vol,
            listen_channel=raw_audio_ch,
        )
        self.active_voice_channels: List[int] = []

        self._init_grabber_ui_state(args)
        self._reconfigure_channels()

    @staticmethod
    def _parse_squelch_value(raw_val: Any) -> Optional[float]:
        if raw_val is None:
            return None
        s = str(raw_val).strip().lower().replace("dbfs", "").replace("db", "").strip()
        if not s or s in ("auto", "snr", "quieting"):
            return None
        if s in ("open", "off", "none"):
            return -120.0
        try:
            return max(-120.0, min(0.0, float(s)))
        except ValueError:
            return None

    def _apply_squelch_to_demods(self):
        for demod in self.demods.values():
            demod.set_squelch(squelch_db=self.squelch_db, squelch_snr_db=self.squelch_snr_db)

    def _format_squelch_summary(self) -> str:
        if self.squelch_db is None:
            return f"AUTO (SNR>{self.squelch_snr_db:.1f}dB+Quieting)"
        if self.squelch_db <= -115.0:
            return "OPEN (0dB Monitor)"
        return f"{self.squelch_db:.1f} dBFS"

    @staticmethod
    def _parse_single_channel_static(raw_tok: str) -> Tuple[Optional[int], bool]:
        s = str(raw_tok or "").strip()
        if not s:
            return None, False
        is_lock = bool(re.search(r"[\.\*lLpP]+$", s))
        core = re.sub(r"[\.\*lLpP]+$", "", s).strip().lower()
        core = re.sub(r"^(aar|ch)", "", core).strip()
        if core.isdigit():
            c = int(core)
            if is_valid_vox_channel(c):
                return c, is_lock
        return None, False

    def _parse_single_channel_token(self, tok: str) -> Tuple[Optional[int], bool]:
        return self._parse_single_channel_static(tok)

    @classmethod
    def _parse_channels(cls, args, locked_out: Optional[Set[int]] = None) -> List[int]:
        if getattr(args, "all_chans", False):
            return list(range(AAR_CH_MIN, AAR_CH_MAX + 1))
        chans_arg = getattr(args, "chans", None)
        if chans_arg:
            out: List[int] = []
            for tok in str(chans_arg).split(","):
                tok = tok.strip()
                if not tok:
                    continue
                m_rng = re.match(r"^(?:aar|ch)?(\d+)\s*-\s*(?:aar|ch)?(\d+)([\.\*lLpP]*)$", tok, flags=re.IGNORECASE)
                if m_rng:
                    a, b = int(m_rng.group(1)), int(m_rng.group(2))
                    is_lk = bool(m_rng.group(3))
                    for c in range(min(a, b), max(a, b) + 1):
                        if is_valid_vox_channel(c):
                            if c not in out:
                                out.append(c)
                            if is_lk and locked_out is not None:
                                locked_out.add(c)
                    continue
                ch, is_lk = cls._parse_single_channel_static(tok)
                if ch is not None:
                    if ch not in out:
                        out.append(ch)
                    if is_lk and locked_out is not None:
                        locked_out.add(ch)
            if out:
                return sorted(out)
        return list(DEFAULT_VOX_CHANNELS)

    def _channel_short_label(self, ch: int) -> str:
        return f"AAR{int(ch):03d}"

    def _channel_proto_label(self, ch: int) -> str:
        return "DTMF"

    def _format_recent_detail(self, pkt: Dict[str, Any]) -> str:
        code = str(pkt.get("dtmf_code") or pkt.get("code") or "")
        ch = int(pkt.get("channel") or 0)
        f_mhz = float(pkt.get("freq_hz") or vox_channel_frequency(ch)) / 1e6
        durs = pkt.get("tone_ms") or []
        avg_ms = int(round(sum(durs) / float(len(durs)))) if durs else 0
        dur_s = f" ~{avg_ms}ms" if avg_ms > 0 else ""
        return f"DTMF '{code}' ({f_mhz:.4f}MHz{dur_s})"

    def handle_terminal_input(self, command_line: str):
        raw_cmd = (command_line or "").strip()
        if not raw_cmd:
            return
        tokens = raw_cmd.replace("=", " ").replace(":", " ").split()
        cmd = tokens[0].lower()

        if cmd in ("m", "mute"):
            if len(tokens) > 1:
                sub = tokens[1].lower()
                if sub in ("1", "on", "true", "yes"):
                    self.audio_sink.set_muted(True)
                elif sub in ("0", "off", "false", "no"):
                    self.audio_sink.set_muted(False)
                else:
                    self.audio_sink.toggle_mute()
            else:
                if cmd == "mute":
                    self.audio_sink.set_muted(True)
                else:
                    self.audio_sink.toggle_mute()
            st = "MUTED" if self.audio_sink.muted else f"UNMUTED ({self.audio_sink.backend})"
            self.status_banner = f"Speaker audio: {st}"
            return

        if cmd in ("u", "unmute"):
            self.audio_sink.set_muted(False)
            self.status_banner = f"Speaker audio: UNMUTED ({self.audio_sink.backend})"
            return

        if cmd in ("audio", "listen", "spk", "speaker"):
            if len(tokens) > 1:
                arg = tokens[1].lower()
                if arg in ("all", "mix", "any", "*"):
                    self.audio_sink.listen_channel = None
                    self.status_banner = "Speaker audio channel filter: ALL active AAR channels"
                else:
                    ch, _ = self._parse_single_channel_token(tokens[1])
                    if ch is not None:
                        self.audio_sink.listen_channel = ch
                        if self.audio_sink.muted:
                            self.audio_sink.set_muted(False)
                        self.status_banner = f"Speaker solo channel: AAR{ch:03d}"
                    else:
                        self.status_banner = f"Invalid AAR channel '{tokens[1]}' (use 'audio <ch>' or 'audio all')"
            else:
                cur = f"AAR{self.audio_sink.listen_channel:03d}" if self.audio_sink.listen_channel else "ALL"
                st = "MUTED" if self.audio_sink.muted else "UNMUTED"
                self.status_banner = f"Speaker audio [{st}] | Channel: {cur} | Vol: {int(round(self.audio_sink.volume * 100))}%"
            return

        if cmd in ("vol", "volume"):
            if len(tokens) > 1:
                try:
                    raw_v = float(tokens[1].rstrip("%"))
                    vol = raw_v / 100.0 if raw_v > 1.0 else raw_v
                    self.audio_sink.volume = min(1.0, max(0.0, vol))
                    self.status_banner = f"Speaker volume set to {int(round(self.audio_sink.volume * 100))}%"
                except ValueError:
                    self.status_banner = f"Invalid volume '{tokens[1]}' (use 0-100)"
            else:
                self.status_banner = f"Speaker volume: {int(round(self.audio_sink.volume * 100))}%"
            return

        if cmd in ("sq", "squelch"):
            if len(tokens) > 1:
                arg1 = tokens[1].strip().lower()
                if arg1 in ("auto", "snr"):
                    self.squelch_db = None
                    if len(tokens) > 2:
                        try:
                            self.squelch_snr_db = max(1.0, min(30.0, float(tokens[2].rstrip("db"))))
                        except ValueError:
                            pass
                    self._apply_squelch_to_demods()
                    self.status_banner = f"Squelch set to {self._format_squelch_summary()}"
                elif arg1 in ("open", "off", "none"):
                    self.squelch_db = -120.0
                    self._apply_squelch_to_demods()
                    self.status_banner = "Squelch OPEN (monitoring raw channel audio)"
                elif arg1 in ("+", "up", "tight", "tighter"):
                    if self.squelch_db is None:
                        base = round(self.live_max_ch_rssi + 3.0) if self.live_max_ch_rssi > -95.0 else -50.0
                        self.squelch_db = max(-100.0, min(-5.0, float(base)))
                    else:
                        self.squelch_db = min(0.0, self.squelch_db + 2.0)
                    self._apply_squelch_to_demods()
                    self.status_banner = f"Squelch tightened to {self._format_squelch_summary()}"
                elif arg1 in ("-", "down", "loose", "looser"):
                    if self.squelch_db is None:
                        base = round(self.live_max_ch_rssi - 2.0) if self.live_max_ch_rssi > -95.0 else -60.0
                        self.squelch_db = max(-120.0, min(-5.0, float(base)))
                    else:
                        self.squelch_db = max(-120.0, self.squelch_db - 2.0)
                    self._apply_squelch_to_demods()
                    self.status_banner = f"Squelch loosened to {self._format_squelch_summary()}"
                else:
                    parsed = self._parse_squelch_value(tokens[1])
                    if parsed is not None:
                        self.squelch_db = parsed
                        self._apply_squelch_to_demods()
                        self.status_banner = f"Squelch threshold set to {self._format_squelch_summary()}"
                    else:
                        self.status_banner = f"Invalid squelch '{tokens[1]}' (use 'sq -52', 'sq auto', 'sq +', 'sq -', or 'sq open')"
            else:
                self.status_banner = f"Squelch: {self._format_squelch_summary()} | Peak Ch RSSI: {self.live_max_ch_rssi:.1f} dBFS"
            return

        super().handle_terminal_input(command_line)

    def build_render_lines(self, current_time: float) -> List[str]:
        lines = super().build_render_lines(current_time)
        st = "MUTED" if self.audio_sink.muted else f"UNMUTED ({self.audio_sink.backend})"
        st_col = grabber.COLOR_RED if self.audio_sink.muted else grabber.COLOR_GREEN + grabber.COLOR_BOLD
        ch_scope = f"AAR{self.audio_sink.listen_channel:03d}" if self.audio_sink.listen_channel else "ALL MIX"
        vol_pct = int(round(self.audio_sink.volume * 100))
        act_str = ", ".join(f"AAR{c:03d}" for c in self.active_voice_channels[:4]) if self.active_voice_channels else "idle"
        sq_str = self._format_squelch_summary()
        pk_str = f"{self.live_max_ch_rssi:.1f} dBFS" if self.live_max_ch_rssi > -99.0 else "--"
        voice_line = (
            f" Speaker Audio: [{self.colorize(st_col, st)}] | Listen: {self.colorize(grabber.COLOR_CYAN, ch_scope)} "
            f"| Vol: {vol_pct}% | Active: {act_str}"
        )
        sq_line = (
            f" Squelch      : {self.colorize(grabber.COLOR_YELLOW, sq_str)} "
            f"| Peak Ch RSSI: {pk_str}"
        )
        # Insert cleanly right above the last separator before Status / Controls
        insert_idx = max(0, len(lines) - 4)
        lines.insert(insert_idx, voice_line)
        lines.insert(insert_idx + 1, sq_line)
        lines.append(
            self.colorize(grabber.COLOR_DIM, "           'm'/'mute'/'unmute' | 'audio <ch|all>' | 'vol <0-100>' | 'sq <dB|auto|+|->'")
        )
        return lines

    def _reconfigure_channels(self):
        is_rsp = (self.stream_kind == "rsptcp") or (self.stream_kind == "soapy" and "sdrplay" in self.soapy_args.lower())
        is_wideband_sdr = is_rsp or (self.stream_kind == "soapy") or (self.stream_kind == "mock")
        if not is_wideband_sdr:
            selected, skipped = latch_mod.select_channels_for_sdr_bandwidth(
                self.channels,
                vox_channel_frequency,
                max_span_hz=latch_mod.RTLSDR_MAX_SPAN_HZ,
            )
            if skipped:
                self.channels = selected
                self.status_banner = f"RTL-SDR span limit: monitoring {len(selected)} AAR ch (skipped {len(skipped)})"
            else:
                self.channels = selected

        self.freqs_by_ch = {ch: vox_channel_frequency(ch) for ch in self.channels}
        freqs = list(self.freqs_by_ch.values())
        raw_cf = int(round(0.5 * (min(freqs) + max(freqs)))) if freqs else AAR_BAND_CENTER_HZ
        self.center_freq = grabber.avoid_channel_center_dc_offset(raw_cf, freqs, channel_spacing_hz=AAR_STEP_HZ)
        span = (max(freqs) - min(freqs)) if len(freqs) > 1 else 0
        req_rate = int(getattr(self.args, "rate", 0) or 0)
        if is_rsp:
            min_rate = grabber.DirectRspTcpSource.RSP_MIN_RATE
            needed = int(math.ceil((span + 200000) / 192000.0) * 192000)
            self.sample_rate = max(min_rate, needed, req_rate)
            if self.sample_rate % 192000 != 0:
                self.sample_rate = int(math.ceil(self.sample_rate / 192000.0) * 192000)
        else:
            if span <= 600000:
                needed = VOX_NARROW_SAMPLE_RATE
            else:
                needed = max(VOX_DEFAULT_SAMPLE_RATE, int(math.ceil((span + 200000) / 192000.0) * 192000))
            target_rate = req_rate if req_rate > 0 else needed
            if not is_wideband_sdr:
                target_rate = min(target_rate, latch_mod.RTLSDR_MAX_RATE_HZ)
            self.sample_rate = grabber.sanitize_rtlsdr_sample_rate(target_rate)
        self._apply_hw_params(freq=self.center_freq)
        self._rebuild_demods()

    def _rebuild_demods(self):
        self.demods = {
            ch: VoxChannelDemodulator(
                self.sample_rate,
                ch,
                self.freqs_by_ch[ch],
                min_digits=self.min_digits,
                seq_timeout_sec=self.seq_timeout_sec,
                squelch_snr_db=self.squelch_snr_db,
                squelch_db=self.squelch_db,
            )
            for ch in self.channels
        }
        if self.channels and self.sample_rate >= (VOX_DEMOD_RATE * 4):
            self.channelizer = SharedOverlapSaveChannelizer(
                input_rate=self.sample_rate,
                center_freq=self.center_freq,
                freqs_by_ch=self.freqs_by_ch,
                target_demod_rate=VOX_DEMOD_RATE,
            )
        else:
            self.channelizer = None

    def get_chroma_state_dict(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "band": "vox",
            "protocol": "bell",
            "stream_kind": self.stream_kind,
            "center_freq": int(self.center_freq),
            "sample_rate": int(self.sample_rate),
            "base_sample_rate": int(self.sample_rate),
            "sample_format": self.sample_format,
            "wideband": (len(self.channels) > 1 and (max(self.freqs_by_ch.values()) - min(self.freqs_by_ch.values())) > 800000),
            "ppm": int(self.ppm),
            "gain_db": float(self.gain_db),
            "gain_tenths": int(self.gain_tenths),
            "bias_tee": bool(self.bias_tee),
            "auto_ppm": bool(self.auto_ppm_enabled),
            "channels": sorted(self.channels),
            "locked_channels": sorted(self.locked_channels),
            "worker_ports": [self.zmq_port],
            "chroma_port": self.chroma_port,
            "peak_rssi": round(float(self.peak_rssi), 2),
            "total_packets": int(self.total_packets),
            "muted": bool(self.audio_sink.muted),
            "audio_backend": str(self.audio_sink.backend),
            "audio_channel": self.audio_sink.listen_channel,
            "audio_volume": round(float(self.audio_sink.volume), 2),
            "squelch_db": self.squelch_db,
            "squelch_snr_db": round(float(self.squelch_snr_db), 1),
        }

    def handle_control_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd") or "").strip().lower()
        try:
            if cmd in ("get_state", "ping"):
                return self.get_chroma_state_dict()
            elif cmd == "set_mute":
                self.audio_sink.set_muted(bool(req.get("muted", True)))
                return self.get_chroma_state_dict()
            elif cmd == "set_audio_channel":
                ch_val = req.get("channel")
                self.audio_sink.listen_channel = int(ch_val) if ch_val is not None else None
                return self.get_chroma_state_dict()
            elif cmd == "set_squelch":
                raw_sq = req.get("squelch_db", req.get("squelch"))
                self.squelch_db = self._parse_squelch_value(raw_sq)
                if req.get("squelch_snr_db") is not None:
                    self.squelch_snr_db = max(1.0, min(30.0, float(req["squelch_snr_db"])))
                self._apply_squelch_to_demods()
                return self.get_chroma_state_dict()
            elif cmd == "set_ppm":
                self.handle_terminal_input(f"p {int(req['ppm'])}")
                return self.get_chroma_state_dict()
            elif cmd == "set_gain":
                self.handle_terminal_input(f"g {req['gain']}")
                return self.get_chroma_state_dict()
            elif cmd == "set_bias_tee":
                self.handle_terminal_input(f"b {1 if req['bias_tee'] else 0}")
                return self.get_chroma_state_dict()
            elif cmd == "set_auto_ppm":
                self.handle_terminal_input(f"autopm {'on' if req['enabled'] else 'off'}")
                return self.get_chroma_state_dict()
            elif cmd == "add_channel":
                ch = int(req["channel"])
                if not is_valid_vox_channel(ch):
                    return {"ok": False, "error": f"Invalid AAR VHF channel {ch} (valid: 7-97, 107-197)"}
                self.handle_terminal_input(f"+ {ch}")
                return self.get_chroma_state_dict()
            elif cmd == "remove_channel":
                self.handle_terminal_input(f"- {int(req['channel'])}")
                return self.get_chroma_state_dict()
            elif cmd == "toggle_channel":
                ch = int(req["channel"])
                self.handle_terminal_input(f"- {ch}" if ch in self.channels else f"+ {ch}")
                return self.get_chroma_state_dict()
            elif cmd == "lock_channel":
                ch = int(req["channel"])
                self.handle_terminal_input(f"lock {ch}" if req.get("locked", True) else f"unlock {ch}")
                return self.get_chroma_state_dict()
            return {"ok": False, "error": f"Unknown command: {cmd}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _open_stream(self):
        a = self.args
        if self.stream_kind == "pipe":
            bin_p = grabber.detect_rtl_sdr_executable(a.rtl_sdr_bin)
            return grabber.SubprocessPipeSource(bin_p, self.center_freq, self.sample_rate, self.gain_db, self.ppm, self.device, bias_tee=self.bias_tee)
        if self.stream_kind == "tcp":
            return grabber.DirectRtlTcpSource(a.host, a.port, self.center_freq, self.sample_rate, self.gain_db, self.ppm, bias_tee=self.bias_tee)
        if self.stream_kind == "rtlsdr":
            return grabber.DirectRtlSdrSource(self.center_freq, self.sample_rate, self.gain_db, self.ppm, self.device, bias_tee=self.bias_tee)
        if self.stream_kind == "rsptcp":
            s = grabber.DirectRspTcpSource(
                a.host, a.port, self.center_freq, self.sample_rate, self.gain_db, self.ppm,
                bias_tee=self.bias_tee, extended_16bit=bool(a.rsp_extended),
                lna_state=int(a.rsp_lna_state or 0), antenna=a.rsp_antenna, notch=a.rsp_notch,
                sample_format_override=a.sample_format,
            )
            self.sample_rate = s.sample_rate
            self.sample_format = s.sample_format
            self.bytes_per_sample = s.bytes_per_sample
            self._rebuild_demods()
            return s
        if self.stream_kind == "soapy":
            s = grabber.DirectSoapySdrSource(
                self.center_freq, self.sample_rate, self.gain_db, self.ppm, self.device,
                bias_tee=self.bias_tee, soapy_args=self.soapy_args, lna_state=a.rsp_lna_state, antenna=a.rsp_antenna,
            )
            self.sample_rate = s.sample_rate
            self.sample_format = s.sample_format
            self.bytes_per_sample = s.bytes_per_sample
            self._rebuild_demods()
            return s
        if self.stream_kind == "stdin":
            if a.sample_format == "s16":
                self.sample_format = "s16"
                self.bytes_per_sample = 4
            return grabber.StandardInputStreamSource()
        return None

    def run(self):
        ctx = zmq.Context() if zmq is not None else None
        pub = xpub = rep = None
        chroma_subs = 0
        last_chroma_send = 0.0
        last_render = 0.0

        try:
            if not self.audio_sink.muted:
                self.audio_sink.start()

            if ctx is not None:
                pub = ctx.socket(zmq.PUB)
                config_loader.configure_zmq_socket_keepalive(pub, zmq_mod=zmq)
                pub.bind(f"tcp://*:{self.zmq_port}")
                if self.chroma_port > 0:
                    xpub = ctx.socket(zmq.XPUB)
                    xpub.setsockopt(zmq.SNDHWM, 2)
                    xpub.setsockopt(zmq.LINGER, 0)
                    xpub.bind(f"tcp://127.0.0.1:{self.chroma_port}")
                if self.ctrl_port > 0:
                    rep = ctx.socket(zmq.REP)
                    rep.setsockopt(zmq.LINGER, 0)
                    rep.bind(f"tcp://127.0.0.1:{self.ctrl_port}")

            if self.stream_kind != "mock":
                self.stream = self._open_stream()

            if not self.no_tui and sys.stdin and sys.stdin.isatty():
                self.cmd_thread = grabber.TerminalCommandListener(self.handle_terminal_input, self.shutdown_flag, app=self)
                self.cmd_thread.start()
            else:
                ch_desc = ", ".join(self._channel_short_label(c) for c in self.channels[:10])
                if len(self.channels) > 10:
                    ch_desc += f" (+{len(self.channels) - 10})"
                aud_st = "MUTED" if self.audio_sink.muted else f"Audio:{self.audio_sink.backend}"
                print(
                    f"[*] ApexBOSVox ({VERSION}) | AAR VHF 160 MHz Voice & DTMF | "
                    f"Mode: {self.stream_kind} ({self.sample_format}) | {aud_st} | "
                    f"Center: {self.center_freq/1e6:.4f} MHz | Rate: {self.sample_rate/1e6:.3f} MS/s | "
                    f"[{ch_desc}] | ZMQ:{self.zmq_port}"
                )

            sdr_reader: Optional[_SdrAsyncReader] = None
            mock_codes = ("*123", "#123", "*401", "8821", "#401")
            mock_idx = 0

            while not self._stop_ev.is_set() and not self.shutdown_flag.is_set():
                if rep is not None:
                    for _ in range(4):
                        try:
                            raw_req = rep.recv(flags=zmq.NOBLOCK)
                            resp = self.handle_control_request(json.loads(raw_req.decode("utf-8")))
                            rep.send(json.dumps(resp).encode("utf-8"), flags=zmq.NOBLOCK)
                        except Exception:
                            break

                if xpub is not None:
                    while True:
                        try:
                            ev = xpub.recv(flags=zmq.NOBLOCK)
                            if ev and ev[0] == 1:
                                chroma_subs += 1
                            elif ev and ev[0] == 0:
                                chroma_subs = max(0, chroma_subs - 1)
                        except Exception:
                            break

                chunk_samps = max(16384, int(round(self.sample_rate * 0.06)))
                if self.stream_kind == "mock":
                    ch_m = self.channels[mock_idx % len(self.channels)]
                    code_m = mock_codes[mock_idx % len(mock_codes)]
                    raw_chunk = generate_bell_dtmf_iq(
                        code_m,
                        sample_rate=self.sample_rate,
                        center_freq=self.center_freq,
                        channel_freq=self.freqs_by_ch[ch_m],
                        tail_silence_ms=max(250.0, self.seq_timeout_sec * 1000.0 + 100.0),
                        seed=160 + mock_idx,
                    )
                    mock_idx += 1
                    time.sleep(0.55)
                else:
                    need_bytes = chunk_samps * self.bytes_per_sample
                    if sdr_reader is None or sdr_reader.need_bytes != need_bytes:
                        if sdr_reader is not None:
                            sdr_reader.stop()
                        sdr_reader = _SdrAsyncReader(self.stream, need_bytes=need_bytes, max_chunks=32)
                        sdr_reader.start()
                    raw_chunk = sdr_reader.get_chunk(timeout=0.05)
                    if not raw_chunk or len(raw_chunk) < need_bytes:
                        continue

                n_samps = len(raw_chunk) // self.bytes_per_sample
                self.reader_bytes_read += len(raw_chunk)
                self.reader_samples_read += n_samps
                self.reader_chunks_read += 1

                if self.sample_format == "s16":
                    arr = np.frombuffer(raw_chunk, dtype="<i2").astype(np.float32) * np.float32(127.5 / 32768.0)
                else:
                    arr = _U8_TO_F32_LUT[np.frombuffer(raw_chunk, dtype=np.uint8)]
                iq = arr[0::2] + 1j * arr[1::2]
                self.demod_samples_proc += len(iq)
                self.demod_chunks_proc += 1

                now_t = time.time()
                want_audio = not self.audio_sink.muted
                listen_ch = self.audio_sink.listen_channel
                voice_chunks: List[np.ndarray] = []
                active_chs: List[int] = []
                chunk_max_rssi = -100.0

                bb_by_ch = self.channelizer.channelize(iq) if self.channelizer is not None else {}

                for ch, demod in list(self.demods.items()):
                    cap_ch = want_audio and (listen_ch is None or listen_ch == ch)
                    if self.channelizer is not None:
                        bb_ch = bb_by_ch.get(ch)
                        if bb_ch is None or len(bb_ch) == 0:
                            continue
                        pkts, ch_rssi = demod.process_baseband(bb_ch, capture_voice=cap_ch)
                    else:
                        pkts, ch_rssi = demod.process_iq(iq, self.center_freq, capture_voice=cap_ch)
                    if ch_rssi > chunk_max_rssi:
                        chunk_max_rssi = ch_rssi
                    if demod.last_carrier_active:
                        active_chs.append(ch)
                        if cap_ch and demod.last_voice_audio is not None and len(demod.last_voice_audio) > 0:
                            voice_chunks.append(demod.last_voice_audio)

                    self._record_chunk_metrics(
                        ch, ch_rssi,
                        getattr(demod, "last_sync_count", len(pkts)),
                        getattr(demod, "last_fec_good", len(pkts)),
                        getattr(demod, "last_fec_bad", 0),
                        getattr(demod, "last_bursts", 0),
                        now_t,
                    )
                    for pkt in pkts:
                        if self._is_duplicate_packet(ch, pkt.get("hex", ""), now_t):
                            continue
                        self._record_unique_packet(pkt, now_t)
                        _, zmq_frames = build_vox_wire_frames(pkt)
                        if pub is not None:
                            try:
                                pub.send_multipart(zmq_frames, flags=zmq.NOBLOCK)
                            except Exception:
                                pass
                        if self.no_tui or not (sys.stdin and sys.stdin.isatty()):
                            print(f"[{time.strftime('%H:%M:%S')}] {pkt['_scroll_ptc_']} | RSSI:{pkt['rssi']:.1f} dBFS")

                self.live_max_ch_rssi = chunk_max_rssi
                self.active_voice_channels = active_chs
                if voice_chunks and not self.audio_sink.muted:
                    pcm = mix_active_voice_chunks(voice_chunks, volume=self.audio_sink.volume)
                    self.audio_sink.push_pcm(pcm)

                if xpub is not None and chroma_subs > 0 and (now_t - last_chroma_send) >= 0.038:
                    last_chroma_send = now_t
                    max_b = 65536 * self.bytes_per_sample
                    iq_slice = raw_chunk[-max_b:] if len(raw_chunk) > max_b else raw_chunk
                    meta = self.get_chroma_state_dict()
                    meta["timestamp"] = now_t
                    try:
                        xpub.send_multipart([b"IQ", json.dumps(meta).encode("utf-8"), iq_slice], flags=zmq.NOBLOCK)
                    except Exception:
                        pass

                if not self.no_tui and (now_t - last_render) >= 0.45:
                    last_render = now_t
                    self.render_screen(now_t)
        except KeyboardInterrupt:
            pass
        finally:
            self._stop_ev.set()
            self.shutdown_flag.set()
            if sdr_reader is not None:
                sdr_reader.stop()
            self.audio_sink.close()
            if self.stream:
                try:
                    self.stream.close()
                except Exception:
                    pass
            for s in (pub, xpub, rep):
                if s is not None:
                    try:
                        s.close(linger=0)
                    except Exception:
                        pass
            if ctx is not None:
                try:
                    ctx.term()
                except Exception:
                    pass


ApexBOSBellApp = ApexBOSVoxApp


def build_cli_parser() -> argparse.ArgumentParser:
    _aux = config_loader.get_aux_demod_ports()
    cfg_ports = _aux.get("vox") or _aux.get("bell") or {}
    def_dev = int(cfg_ports.get("device", 3))
    def_gain = str(cfg_ports.get("gain", "28.0") or "28.0").strip()
    def_ppm = int(cfg_ports.get("ppm", 0) or 0)
    def_zmq = int(cfg_ports.get("zmq_port", DEFAULT_VOX_ZMQ_PORT))
    def_chroma = int(cfg_ports.get("chroma_port", DEFAULT_VOX_CHROMA_PORT))
    def_ctrl = int(cfg_ports.get("ctrl_port", DEFAULT_VOX_CTRL_PORT))

    p = argparse.ArgumentParser(
        description=f"ApexBOSVox ({VERSION}) - AAR VHF 160 MHz Voice & DTMF Grade Crossing SDR Demodulator"
    )
    p.add_argument("--chans", default=None, help=f"AAR VHF channels or ranges (7-97, e.g. '14,28,42,66' or '7-97'). Default: {DEFAULT_VOX_CHANNELS_STR}")
    p.add_argument("--all", dest="all_chans", action="store_true", help="Monitor all 91 standard AAR VHF channels (Ch 7-97, 160.215-161.565 MHz)")
    p.add_argument("--mute", "--no-audio", dest="mute", action="store_true", default=False, help="Start with speaker voice audio muted (DTMF decoding stays active)")
    p.add_argument("--audio-ch", "--listen", dest="audio_ch", default=None, help="Solo speaker voice output to one AAR channel (default: mix all active channels)")
    p.add_argument("--volume", type=float, default=0.8, help="Speaker voice output volume (0.0-1.0 or 0-100%%, default: 0.8)")
    p.add_argument("--afc", action="store_true", default=False, help="Enable per-channel AFC at startup (default: OFF)")
    p.add_argument("--device", type=int, default=def_dev, help=f"SDR device index (config/default: {def_dev}, leaving 0=Grabber, 1=Latch, 2=Fred)")
    p.add_argument("--rate", type=int, default=0, help="SDR sample rate in S/s (0=auto: 960kS/s narrow or 1.92MS/s full AAR VHF band)")
    p.add_argument("--gain", default=def_gain, help=f"Tuner gain in dB (0 or 'auto' for AGC, config/default: {def_gain})")
    p.add_argument("--ppm", type=int, default=def_ppm, help=f"Master oscillator PPM correction (config/default: {def_ppm})")
    p.add_argument("-b", "--bias-tee", dest="bias_tee", type=int, default=0, choices=[0, 1], help="Enable bias tee (default: 0)")
    p.add_argument("--min-digits", type=int, default=2, help="Minimum DTMF digits per sequence (default: 2)")
    p.add_argument("--seq-timeout", type=float, default=1.2, help="Inter-sequence silence timeout in seconds (default: 1.2)")
    p.add_argument("--squelch", "--sq", dest="squelch", default="auto", help="Squelch threshold: 'auto' (FM quieting+SNR), dBFS (e.g. '-52'), or 'open' (default: auto)")
    p.add_argument("--squelch-snr", type=float, default=8.0, help="Carrier squelch SNR threshold in dB for auto mode (default: 8.0)")
    p.add_argument("--dedup-ttl", type=float, default=0.5, help="Duplicate sequence suppression window in seconds (default: 0.5)")
    p.add_argument("--auto-tune", action="store_true", help="Enable Lazy PID Auto-Tuner at startup")
    p.add_argument("--no-auto-ppm", action="store_true", help="Disable automatic 7s PPM drift tracking")
    p.add_argument("--no-tui", action="store_true", help="Run in plain console log mode instead of Grabber-style TUI")
    p.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors")
    p.add_argument("--zmq-port", type=int, default=def_zmq, help=f"ZMQ PUB output port (default: {def_zmq})")
    p.add_argument("--chroma-port", type=int, default=def_chroma, help=f"Chroma XPUB IQ tap port (default: {def_chroma})")
    p.add_argument("--ctrl-port", type=int, default=def_ctrl, help=f"Chroma REP control port (default: {def_ctrl})")
    p.add_argument("--mock", action="store_true", help="Run with synthetic AAR VHF DTMF crossing tone sequences (no SDR needed)")
    # Shared SDR mode flags (identical to ApexBOSGrabber / ApexBOSFred)
    p.add_argument("--pipe", action="store_true")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--rtl-tcp", action="store_true")
    p.add_argument("--rsp-tcp", "--rsptcp", dest="rsp_tcp", action="store_true")
    p.add_argument("--rsp-tcp-bin", default=None)
    p.add_argument("--rsp-16bit", "--rsp-extended", dest="rsp_extended", action="store_true")
    p.add_argument("--rsp-lna-state", type=int, default=0)
    p.add_argument("--rsp-antenna", default=None)
    p.add_argument("--rsp-notch", type=int, default=None)
    p.add_argument("--soapy", "--soapysdr", dest="soapy", action="store_true")
    p.add_argument("--soapy-args", default=None)
    p.add_argument("--rtlsdr", "--pyrtlsdr", dest="rtlsdr", action="store_true")
    p.add_argument("--rtl-sdr-bin", default=None)
    p.add_argument("--rtlsdr-dll-dir", default=None)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", "--rtl-port", dest="port", type=int, default=1234)
    p.add_argument("--sample-format", default="auto", choices=["auto", "u8", "s16"])
    p.add_argument("--sdr-mode", default="auto", choices=["auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"])
    return p


def main():
    multiprocessing.freeze_support()
    args = build_cli_parser().parse_args()
    app = ApexBOSVoxApp(args)
    app.run()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
