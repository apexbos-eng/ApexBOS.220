# ApexBOSVox: 160 MHz AAR VHF Live Voice Monitor & DTMF Crossing SDR Demodulator

> [!IMPORTANT]
> **Disclaimer & Intended Use**: **ApexBOS is NOT a real railway safety, dispatching, or grade-crossing control system and is not affiliated with any railroad or government agency.** ApexBOSVox is an independent, clean-room MIT-licensed passive receive-only tool developed for amateur train enthusiasts and RF telemetry hobbyists. It never transmits and must never be used for train movement control, safety-critical railway operations, or commercial dispatching.

**ApexBOSVox** ([ApexBOSVox.py](ApexBOSVox.py)) is a standalone, clean-room Python/NumPy Software-Defined Radio (SDR) **160 MHz AAR VHF NFM Live Voice Monitor & ITU-T Q.23 DTMF Grade Crossing Demodulator** covering North American railroad VHF channels **Ch 007–097 (`160.2150–161.5650 MHz`)** and narrowband splinter channels **Ch 107–197 (`160.2225+ MHz`)**.

Designed to run on a dedicated SDR alongside [ApexBOSGrabber](GRABBER_README.md) (220 MHz PTC), [ApexBOSLatch](LATCH_README.md) (900 MHz ATCS), and [ApexBOSFred](FRED_README.md) (450 MHz EOT/HOT/DPU), `ApexBOSVox` demodulates live crew/dispatcher voice directly to your computer speakers while decoding trackside/grade-crossing DTMF tone sequences into [ApexBOSFlux](FLUX_README.md), [Dispatcher Engine](ENGINE_README.md), [ApexBOSSpy](SPY_README.md), and [ApexBOSChroma](CHROMA_README.md) (`v26.1205.10`, Python 3.6+ compatible).

---

## Table of Contents

1. [Display Overview (`VoxMainScreen.png`)](#display-overview-voxmainscreenpng)
2. [Multi-SDR Architecture & Ecosystem Integration](#multi-sdr-architecture--ecosystem-integration)
3. [AAR VHF Band & Shared Overlap-Save FFT Channelizer](#aar-vhf-band--shared-overlap-save-fft-channelizer)
4. [Voice Audio Conditioning, Squelch & Dedicated Speaker Process](#voice-audio-conditioning-squelch--dedicated-speaker-process)
5. [ITU-T Q.23 DTMF Grade Crossing & Dispatcher Engine Integration](#itu-t-q23-dtmf-grade-crossing--dispatcher-engine-integration)
6. [Quick Start & Multi-SDR Examples](#quick-start--multi-sdr-examples)
7. [Interactive Console Commands & Controls](#interactive-console-commands--controls)
8. [Command-Line & Setup Wizard Reference](#command-line--setup-wizard-reference)

---

## Display Overview (`VoxMainScreen.png`)

![ApexBOSVox Main Screen](images/Vox/VoxMainScreen.png)

- **Top Banner**: Displays version, elapsed uptime, active SDR driver/format, hardware sample rate, RF gain, bias-T state, PPM correction, and tuned center frequency (e.g., `160.8450 MHz` when covering the AAR VHF band at `1.92 MS/s`).
- **I/O Flow & Monitored Channels**: Tracks real-time SDR reader vs. demodulator sample throughput, active ZMQ/Chroma ports (`ZMQ:18401 Chroma:18499/18498`), Peak RSSI, Auto-PPM (`7s`), and Lazy PID Auto-Tuner state.
- **Per-Channel Metrics Table (`AAR007`–`AAR097`)**: Lists frequency, protocol (`DTMF`), sync detections, Good/Bad decodes, live channel RSSI (`dBFS`), and deduplicated/raw packets per minute.
- **Recent Decoded Sequences & Voice Status Rows**: Shows decoded crossing/wayside DTMF codes with tone durations, alongside dedicated **Speaker Audio** (`UNMUTED` / `MUTED`, `Listen: ALL MIX` or solo `AARxxx`, `Vol`) and **Squelch** (`AUTO (SNR>8.0dB+Quieting)` or explicit `dBFS`) telemetry bars.

---

## Multi-SDR Architecture & Ecosystem Integration

```mermaid
flowchart LR
    SDR3["Dedicated SDR #3<br/>(160 MHz VHF Antenna)"] --> VOX["ApexBOSVox.py<br/>Overlap-Save FFT Channelizer"]
    VOX -->|"Shared Memory / Pipe<br/>16 kHz Audio"| SPK["Dedicated Child Audio Process<br/>sounddevice / pygame.mixer"]
    VOX -->|"ZMQ PUB :18401<br/>b'B{...}' DTMF JSON"| FLUX["ApexBOSFlux.py"]
    VOX -.->|"ZMQ PUB :18401"| SPY["ApexBOSSpy.py"]
    VOX -.->|"Gated XPUB :18499 + REP :18498"| CHROMA["ApexBOSChroma.py --band bell"]
    FLUX -->|"UDP Multicast 239.1.1.1:23003"| ENG["DispatcherEngine + Crossing Gates"]
```

- **Unified SDR Backends**: Supports **RTL-SDR** (`--pipe`, `--rtlsdr`, `--rtl-tcp`), **SDRplay RSP1B / RSP1A / RSPdx / RSPduo** (`--rsp-tcp`, `--rsp-16bit`), **SoapySDR** (`--soapy`), raw `--stdin` playback, and offline `--mock` DTMF test generation, with independent per-SDR **Device Index** (default `3`, leaving `0=Grabber`, `1=Latch`, `2=Fred`), **Gain**, and **PPM** configuration.
- **Chroma & ANSI Fallback**: Attach `python ApexBOSChroma.py --band bell` (or click Chroma's `Band:` button to select `160 MHz AAR VHF`) for real-time RF waterfall monitoring and live mute/channel/squelch/gain/PPM bridging on port `18498`/`18499`—with zero overhead on Vox when Chroma is closed. Non-ANSI consoles automatically fall back to clean plain-text scrolling (`--no-tui --no-color`).

---

## AAR VHF Band & Shared Overlap-Save FFT Channelizer

- **Standard & Splinter Channels**: Monitors AAR Ch `007` (`160.2150 MHz`) through Ch `097` (`161.5650 MHz`) on `15 kHz` centers (default active list: `14, 22, 28, 36, 42, 50, 58, 66, 72, 84`), plus narrowband splinter channels Ch `107–197` (`160.2225+ MHz`).
- **Full-Band Capture on One SDR**: The entire `1.35 MHz` AAR VHF allocation (`Ch 007–097`) fits simultaneously inside a single `1.92 MS/s` RTL-SDR capture centered near `160.89 MHz` (auto-narrowing to `960 kS/s` when monitored channels span `<= 600 kHz`).
- **Shared Overlap-Save FFT Channelizer (~40× Speedup)**: Instead of running separate complex LO mixers per channel across `1.92 MS/s` raw IQ, a single shared vectorized FFT transforms overlapping IQ blocks once and slices/IFFTs all monitored `12.5 kHz` channels directly to `16 kHz` baseband (`VOX_DEMOD_RATE = 16000`). This allows monitoring **all 91 AAR channels (`--all`)** simultaneously in real time with minimal CPU load.

---

## Voice Audio Conditioning, Squelch & Dedicated Speaker Process

- **Dedicated Child `multiprocessing.Process` Speaker Sink**: Audio playback runs in an isolated child process fed over lock-free pipes, preventing terminal redraws, GIL pauses, or ZMQ bursts from causing audio clicks or pulsing dropouts.
  - **Recommended Backend (`sounddevice`)**: Primary low-latency PortAudio output (`pip install sounddevice`, also recommended on **Setup Wizard Step 1**).
  - **Automatic Fallback (`pygame.mixer`)**: Used seamlessly when `sounddevice` is unavailable.
- **Broadcast-Clean NFM Voice Chain (Low CPU)**:
  1. **FM Discriminator & Baked `-6 dB/octave` De-Emphasis**: Corrects standard FM transmitter `+6 dB/octave` pre-emphasis treble boost.
  2. **Linear-Phase `275–2800 Hz` Voice Bandpass FIR**: Strips sub-audible CTCSS/PL hum and ultrasonic out-of-band noise.
  3. **256-Point STFT Overlap-Add Wiener Hiss Suppressor**: Attenuates carrier background hiss (`~ -17 dB` floor) in `< 0.5 ms` per 60 ms chunk while preserving speech clarity.
  4. **Soft Pause Expander, RMS AGC & Soft Limiter**: Smoothly evens weak vs. strong crew transmissions without ear-splitting pops.
- **Carrier + FM Noise-Quieting Squelch (`sq`)**:
  - **Default `auto` mode**: Measures ultrasonic noise quieting alongside SNR (`--squelch-snr 8.0` default) with `2.5 dB` hysteresis and `0.25 s` hang timer—opening instantly on clean NFM voice/DTMF while staying silent on static white noise.
  - **Manual threshold**: Set exact dBFS (`sq -52`), nudge relatively (`sq +` / `sq -`), or open raw audio (`sq open`).

---

## ITU-T Q.23 DTMF Grade Crossing & Dispatcher Engine Integration

- **Voice-Immune Goertzel Detector**: Continuously runs dual-tone ITU-T Q.23 Goertzel energy correlation (`697/770/852/941 Hz` low × `1209/1336/1477/1633 Hz` high) with twist/harmonic rejection across all monitored AAR channels—**even while speaker voice is muted (`--mute` / `m`)**.
- **Wire Format (`ZMQ PUB :18401`)**: Emits `b'B'` + compact JSON envelope carrying `"protocol": "bell"`, `"dtmf_code"`, `"channel"`, `"freq_hz"`, `"rssi"`, `"tone_ms"`, and `"_scroll_ptc_"` (`BELL DTMF Ch <ch> [<code...>]`).
- **Dispatcher Engine Crossings**: Configure any `Crossing` element in **ApexBOS Creator** with:
  - `dtmf_channel`: AAR VHF channel filter (e.g. `42`)
  - `dtmf_activate_code` / `dtmf_deactivate_code`: Comma-separated DTMF codes (e.g. `*123, 1231` / `#123`)
  - `dtmf_hold_timeout_sec`: Auto-open hold window if no deactivate code is heard (default `90 s`).
  - Matching DTMF activations transition the Viewer crossing indicator to **`GATE DOWN (DTMF)`** or **`(TRACK+DTMF)`** alongside track-occupancy approaches.

---

## Quick Start & Multi-SDR Examples

```bash
# 1. Monitor default 10 AAR VHF channels with live squelched voice + DTMF decoding:
python ApexBOSVox.py --device 3

# 2. Monitor ALL 91 AAR VHF channels (Ch 7-97, 160.215-161.565 MHz) at 1.92 MS/s:
python ApexBOSVox.py --device 3 --all --gain auto

# 3. Run DTMF-only crossing receiver with speakers muted at startup:
python ApexBOSVox.py --device 3 --chans 42,66 --mute

# 4. Solo speaker audio on AAR Ch 42 with manual -54 dBFS squelch and 60% volume:
python ApexBOSVox.py --device 3 --audio-ch 42 --squelch -54 --volume 60

# 5. Offline synthetic DTMF crossing tone test (no SDR required):
python ApexBOSVox.py --mock

# 6. Inspect 160 MHz AAR VHF RF waterfall & live Vox status in Chroma:
python ApexBOSChroma.py --band bell
```

---

## Interactive Console Commands & Controls

In addition to all standard [Grabber](GRABBER_README.md) tuner/channel commands (`p <ppm>`, `g <gain|auto>`, `b <0|1>`, `e <0-2>`, `autopm`, `tune`, `afc`, `dedup`, `+ <ch>`, `- <ch>`, `lock <ch>`, `unlock <ch>`, `chans`, `reset`, `q`), `ApexBOSVox` provides live audio and squelch controls at the `Command >` prompt:

| Command | Arguments | Action |
| :--- | :---: | :--- |
| **`m` / `mute`** | `[on\|off]` | Toggle mute or mute speaker voice output (DTMF decoding keeps running). |
| **`u` / `unmute`** | — | Unmute live NFM speaker audio. |
| **`audio` / `listen`** | `<ch> \| all` | Solo speaker output onto one AAR channel (e.g. `audio 42`) or mix all (`audio all`). |
| **`vol` / `volume`** | `<0-100>` | Adjust speaker output gain (`0–100%` or `0.0–1.0`). |
| **`sq` / `squelch`** | `<dB> \| auto [snr] \| + \| - \| open` | Set manual dBFS squelch (e.g. `sq -52`), return to FM-quieting `sq auto`, step `±2 dB` (`sq +`/`sq -`), or open raw discriminator audio (`sq open`). |

---

## Command-Line & Setup Wizard Reference

- **Setup Wizard (`setup_wizard.py`)**: Step 1 recommends installing optional `sounddevice` for optimal PortAudio output; dedicated **Step 9 (ApexBOSVox Setup)** configures AAR VHF channel selection, SDR device index, gain, PPM, squelch, and audio startup defaults. When enabled, **ApexBOSLauncher** adds a one-click `ApexBOSVox` launch/stop control.

| Flag | Default | Description |
| :--- | :---: | :--- |
| `--chans <list>` | `14,22,28,36,42,50,58,66,72,84` | Comma-separated AAR VHF channels or ranges (e.g. `14,28,42` or `7-97`). |
| `--all` | `False` | Monitor all 91 standard AAR VHF channels (`Ch 7–97`, `160.215–161.565 MHz`). |
| `--mute`, `--no-audio` | `False` | Start with speaker voice audio muted (DTMF decoding stays active). |
| `--audio-ch`, `--listen` | *All mix* | Solo speaker voice output to one AAR channel. |
| `--volume <float>` | `0.8` | Speaker voice output volume (`0.0–1.0` or `0–100%`). |
| `--squelch`, `--sq` | `auto` | Squelch threshold: `'auto'` (FM quieting + SNR), dBFS (e.g. `'-52'`), or `'open'`. |
| `--squelch-snr <dB>` | `8.0` | Carrier squelch SNR threshold in dB when `--squelch auto` is active. |
| `--min-digits <int>` | `2` | Minimum DTMF digits per decoded tone sequence. |
| `--seq-timeout <sec>` | `1.2` | Inter-sequence silence timeout before emitting DTMF frame. |
| `--device <idx>` | Config / `3` | SDR device index (default leaves `0=Grabber`, `1=Latch`, `2=Fred`). |
| `--rate <sps>` | `0` (`Auto`) | Sample rate (`0` selects `960 kS/s` narrow or `1.92 MS/s` full-band). |
| `--gain <dB\|auto>` | Config | Tuner gain in dB (`0` or `'auto'` for AGC). |
| `--ppm <int>` | Config / `0` | Master oscillator PPM correction (`--no-auto-ppm` disables `7s` drift tracking). |
| `-b`, `--bias-tee <0\|1>` | `0` | Enable/disable bias-tee power (`--afc` enables per-channel AFC; `--auto-tune` starts PID). |
| `--zmq-port <port>` | `18401` | ZMQ PUB port for Flux, Engine, Spy, and Chroma blips. |
| `--chroma-port` / `--ctrl-port` | `18499` / `18498` | Gated ZMQ XPUB IQ tap and REP control bridge for Chroma. |
| `--sdr-mode <mode>` | `auto` | `auto`, `pipe`, `tcp`, `rtlsdr`, `rsptcp`, `soapy`, `stdin` (plus `--rsp-tcp`, `--rsp-16bit`, `--soapy`). |
| `--mock` | `False` | Run with synthetic AAR VHF DTMF crossing tone sequences without SDR hardware. |
| `--no-tui`, `--no-color` | `False` | Force plain-text console logging without ANSI/TUI redraws. |

---

## Ecosystem Cross-Links

- [README.md](README.md) — Main ApexBOS Suite Overview & Port Map
- [ENGINE_README.md](ENGINE_README.md) — Dispatcher Engine & Crossing DTMF Integration
- [VIEWER_README.md](VIEWER_README.md) — Graphical Dispatcher Display
- [CREATOR_README.md](CREATOR_README.md) — Layout Studio & Crossing DTMF Property Config
- [CHROMA_README.md](CHROMA_README.md) — Multi-Band RF Spectrum & Waterfall (`--band bell`)
- [FLUX_README.md](FLUX_README.md) & [SPY_README.md](SPY_README.md) — Telemetry Relay & Protocol Analyzer
