# ApexBOS.220: Railway Dispatcher Simulation & 220 MHz Telemetry Analysis Suite

A minimalist railway dispatching game and trackside board simulator—or maybe something tuned a little closer to the real mainline. Built for armchair dispatchers who like their virtual boards suspiciously lifelike.

![ApexBOS.220 Trackside Board](images/ApexBOSCreatorSimulation.png)

> [!IMPORTANT]
> ### Disclaimer & Non-Affiliation
> **ApexBOS is NOT a real Positive Train Control (PTC) system and is not certified or approved for operational railway control.**
> ApexBOS is an experimental software suite and reference tool developed strictly for amateur train enthusiasts, hobbyists, and digital radio listeners. It attempts to demodulate and decode digital telemetry packets transmitted across the 220 MHz VHF spectrum to facilitate amateur research and visualize the simulated or observed operational status of track elements defined on a layout schematic.
> 
> **ApexBOS does NOT send control commands to physical railway equipment, does not guarantee data accuracy, and must NEVER be used for train movement control, safety-critical interlocking decisions, collision prevention, or actual railroad dispatching.**

---

## What's New in `v26.1220.17` (Since `v26.1210.03`)

- **Special Locomotives Tracking & Global Watchlist (`special_locos.py`, Creator, Viewer, Engine)**:
  - Add a **Special Locos Panel (`+SpecLocos`)** to any layout in Creator and maintain a single **global watchlist** (CTC IDs, human names/aliases, 24-bit radio IDs, DPU/TRID, and HOT/EOT IDs) editable directly in both **Creator** and **Viewer**.
  - Dual-gated engine logic tracks sighted locomotives without polluting normal layouts, estimates accuracy-tiered GPS position and heading, renders map breadcrumb trails, fades panel colors gracefully with inactivity, provides **Clear Sighted** reset, and highlights matches on the Train Board and EMP Panel.
- **Top-Down Train Inference & Decoupled Occupancy (`train_logic.py`, Engine & Viewer)**:
  - Switched train tracking to a **top-down signal-aspect corridor model** completely decoupled from track occupancy (occupied blocks continue rendering red without generating phantom trains or false collisions).
  - Tracks **Confirmed** (dark red) and **Tentative** (lighter red) trains while suppressing redundant tentative overlays once confirmed trains enter the corridor, prunes stale/negative-TTI collision alerts, adds an optional **`Why?`** inference audit log (disabled by default), and adds a **Confirmed Train Path History** dialog (`Path History` -> click signal or **`Map All`**).
- **Rich Class D EMP Decoding & Train Board GPS (`emp_panel.py`, Viewer, Engine)**:
  - Reassembles multi-fragment bulletins, fault reports, and diagnostic messages with expanded ASCII text, speed-restriction and track-designator extraction, automatic PII/foreman/engineer/`TAT#` redaction, red-alert handling for message **`2083` (`0x0823`)**, **`10201` LCCM** coordinate parsing, strict loco-to-loco attribution filtering, and 35 saved history entries per EMP row.
  - Added clickable **`GPS`** buttons on PTC Loco rows in the Train Board and an **`EMP Messages`** button inside Edit Train Info with scroll-position preservation, a **`Top`** button, clickable **`w.*` CTC GPS** pins, and **`Map All`**.
- **Creator OSM Infrastructure Overlays & Mutual Turnout/Signal Binding (`ApexBOSCreator.py`, `atcs_converter.py`)**:
  - Big Map GPS Picker (`B`) now supports on-demand **OpenStreetMap Overpass** overlays (**`Signals`**, **`Turnouts`**, **`Crossings`**, **`Tracks`**) within the current viewport with mirror progress status and local caching.
  - Mutual **Signal $\leftrightarrow$ Turnout** binding automatically syncs protecting signals and turnout guarding signals (plus rear track selection); ATCS `.lay` converter now extracts `K` and `C` bits; connected track sides hide redundant resize handles; and `Z`/`X` keys zoom smoothly.
- **High-Throughput Performance, Resilience & Viewer Polish (`View_ApexBOS.220.py`, `dispatcher_engine.py`, `ApexBOSFlux.py`)**:
  - Startup layout pre-compilation, bounded overnight cache aging (preserving static wayside WIU/CTC IDs indefinitely), viewport-culled Viewer drawing, 3-second pulsating change halos on updated signals/turnouts, fixed bottom/middle signal head click hitboxes, explicit turnout switch-point gaps, and self-healing **ApexBOSFlux** ZMQ receiver recovery.
  - Corner-docked Train Board / EMP hover tooltips so nearby rows remain visible, enlarged opaque hovered train cards, `-.-MPH` display for unknown speeds, portable `window_mode` (`maximized` default / `suggested` / `last` including upstream Linux `pygame._sdl2.video.Window` fixes), active-panel **Z-order event isolation** across Viewer and Creator, verification error hover pointers + 3-second highlight rings in Creator, and a shared **`ui_text_editor.py`** package delivering key repeat, cursor navigation (`Left`/`Right`/`Home`/`End`/`Ctrl+Arrow`/click), `Delete`, `Ctrl+A`/`C`/`X`/`V` across all GUIs and the TUI Config Editor.
- **Interactive Split K|C CTC Research, 35-Row WIU Decoding & Special Loco Audio (`View_ApexBOS.220.py`, `special_locos.py`)**:
  - Resizable **CTC Research** panel splits each bit cell into `1x2 K` (left) and `1x2 C` (right) pixels, separates `K Δ` / `C Δ` columns, draws `CFG`/`EFF` & `EFF/#1` dividers, adds header element checkmarks with colored bit numbers, flags unconfigured changed bits, and draws cross-panel hover pointers.
  - Resizable **WIU Research** expands to 35 transitions with decoded colored signal heads, `NRM`/`REV` turnout glyphs, and numeric bit values; Special Locos Panel adds toggleable **`Snd:ON/OFF`** arrival audio alerts and 3-hour time-bounded history.
- **Station Name Resolution, Decimal IDs & Channel Staleness (`id_name_db.py`, `ApexBOSGrabber.py`, `ApexBOSChroma.py`, Viewer)**:
  - Shared background SQLite WAL dictionary (`config/id_names.db`) populated asynchronously by Engine and Creator (`GET_ID_NAMES` IPC) plus explicit `*_dec` decimal telemetry from Grabber allows **ApexBOSChroma** and **Viewer's WIU Table** (separate `ID` & sortable/resizable `NAME` columns + **`Clr Cache`** buttons) to display real equipment names and clean decimal IDs without raw hex or engine blocking.
  - Monitored Chroma channels (even locked ones) turn **orange** after 60s without decoded packets and progressively fade toward gray until the next decode; Creator Base Station elements accept alphanumeric `radio_id` values.

---

## What's New in `v26.1210.03` (Since `v26.1205.10`)

- **Automatic GitHub Release Update Check & Direct Download (`ApexBOSLauncher.py` & `update.py`)**:
  - **One-Shot Startup Check**: On startup, `ApexBOSLauncher.py` checks `apexbos-eng/ApexBOS.220` GitHub Releases once in the background against your installed `version.py` and displays an update notification when a newer version is available.
  - **Automated Download & Install (`[D]`)**: `update.py` now includes **`[D] Download latest from GitHub`**, downloading the latest release `.zip` and `.sha256` sidecar from GitHub, verifying the SHA-256 checksum automatically, and performing the same safe snapshot, config/rule merge, and rollback-protected install as offline ZIP updates.
- **Cross-Platform Drag-and-Drop Layout Loading (`ApexBOSCreator.py`, `View_ApexBOS.220.py`, `dispatcher_engine.py`)**:
  - Drag and drop any layout file (`.json`, `.itcvl`, or `.lay`) directly onto the **ApexBOS Creator** or **ApexBOS Viewer** window across **Windows, Linux (`file://` URI decoding), and macOS**.
  - **Creator** protects unsaved work with its save/discard/cancel modal before loading; **Viewer** sends arbitrary local paths cleanly to a connected Engine over TCP (`LOAD_LAYOUT_DATA`) or falls back to local Viewer rendering when disconnected.
- **Native OS `Browse...` File Dialogs on All Load/Save Prompts (`install_utils.py`, Creator & Viewer)**:
  - Added a clickable **`Browse...`** button to every file Load and Save prompt in **ApexBOS Creator** (`Load`, `Save As`, `Save Frag`, `Import ITCVL`, `Import ATCS`, `Merge`, `Load Log`, plus the `Load Fragment` picker) and **ApexBOS Viewer** (`Layout (O)` prompt).
  - Runs safely alongside Pygame/SDL2 across all three OSes via an isolated subprocess / native dialog helper (`tkinter.filedialog` on Windows/Linux, native Finder `osascript` on macOS, and automatic `zenity`/`kdialog`/`yad` fallback on minimal Linux systems without `python3-tk`).

---

## What's New in `v26.1205.10` (Since `v26.1127.14`)

- **New Component — ApexBOSVox ([`ApexBOSVox.py`](ApexBOSVox.py) / [VOX_README.md](VOX_README.md))**: Clean-room **160 MHz AAR VHF (Ch 007–097, `160.215–161.565 MHz`) NFM Live Voice Monitor & DTMF Crossing Receiver**. Uses a **Shared Overlap-Save FFT Channelizer** (~40× speedup, decoding all 10 default or all 91 AAR channels in real time), a **dedicated child `multiprocessing.Process` speaker sink** (`sounddevice`/PortAudio primary with `pygame.mixer` fallback and `mute`/`unmute`/`audio`/`vol` controls), **baked `-6 dB/octave` FM de-emphasis + `275–2800 Hz` voice FIR + STFT Wiener spectral hiss suppression**, and **user-adjustable FM-quieting / RSSI squelch (`sq`)** with hysteresis and hang timer.
- **WIU / CTC Research Mode vs. Monitoring Mode (`ApexBOS.220.py` & `View_ApexBOS.220.py`)**: Press **`F2`** (or click **`Mode: Monitor`**) to toggle between fast **Simple Monitoring Mode** and **WIU/CTC Research Mode**, unlocking live **WIU Bits (`P`)**, **CTC Bits (`C`)**, and **WIU/CTC Activity Timeline & Observed Train Discoveries (`T`)** with turnout/plant switch inference, `[Apply]` auto-binding, colored **Observed Signal Halos**, layout-tied `<layout_stem>_wiu_discovery.json` export, and `Start Over`.
- **Locomotive Telemetry (`config/loco_rules.json`)**: Engine & Viewer now decode locomotive packets and populate Train Board Locos.
- **Privacy-First Class D EMP Monitoring (`emp_panel.py` / `config/emp_rules.json`)**: Optional conversation tracking for non-private Class D EMP traffic (alert tiers, CTC correlation, GPS map pin, and locomotive linkage). To monitor EMP messages in the Viewer, **the EMP Panel (`+EMP`) must be added to your layout** in Creator. Private/crew/employee EMP message IDs are permanently blocked and personal/foreman/EIC names in bulletins are automatically censored across raw logs, cache, and UI.
- **UI/UX Upgrades in Viewer & Creator**: Top HUD buttons take click priority over floating panels; **double-click** filename autocomplete suggestions to load/save immediately; **ApexBOS Creator** adds smart non-occluding property editor placement, `Ctrl/Shift` modifier picking, middle-click signal `Protects <-> Rear` swap, bit-offset suggestions, last-GPS pick reuse, startup last-layout resume, and automatic `<layout_stem>_wiu_discovery.json` import prompts.
- **Grabber, Flux, Engine & Viewer Efficiency**: Shared binary-delta Engine→Viewer streaming (`ABBD`/`ABD1`/`ABD2`), binary frame fast-path in Flux (`b'I'`/`b'A{'`/`b'E{'`/`b'B{'`), restored Grabber demodulator filter yield with `0.5s` TIU refresh, dynamic minimum sample-rate calculation, graceful `MemoryError` recovery, and minimal `2s` `I/O Flow` indicator.
- **Compliance & Setup (`ApexBOSBanc` & `setup_wizard.py`)**: Red & Yellow **47 U.S.C. § 605** legal warning banner on Banc console startup (auto-skipped for boot/scripts), Telnet welcome, and Setup Wizard Step 3; plus Setup Wizard Step 1 `sounddevice` recommendation for ApexBOSVox and Python 3.6+ compatibility.

---

## Table of Contents

1. [Ecosystem Overview: The Dual-World Architecture](#ecosystem-overview-the-dual-world-architecture)
2. [Component Catalog & Role Index](#component-catalog--role-index)
3. [Network Topology, Architecture & Port Reference](#network-topology-architecture--port-reference)
4. [Installation & Setup Paths](#installation--setup-paths)
   - [Path A: Automated Setup Wizard (`setup.bat` / `setup.sh`)](#path-a-automated-setup-wizard-setupbat--setupsh)
   - [Path B: Manual Command-Line Installation](#path-b-manual-command-line-installation)
5. [Update & Maintenance Paths](#update--maintenance-paths)
   - [Path A: Automated In-Place Updater (`update.bat` / `update.sh`)](#path-a-automated-in-place-updater-updatebat--updatesh)
   - [Path B: Manual Git / Archive Upgrade](#path-b-manual-git--archive-upgrade)
6. [Practical "How-To" Operational Guides](#practical-how-to-operational-guides)
   - [How to 1: Full Local Stack (SDR $\rightarrow$ Grabber $\rightarrow$ Flux $\rightarrow$ Engine $\rightarrow$ Viewer)](#how-to-1-full-local-stack-sdr--grabber--flux--engine--viewer)
   - [How to 2: Just an SDR (Demodulate & Spy Without Pygame)](#how-to-2-just-an-sdr-demodulate--spy-without-pygame)
   - [How to 3: Feed a Remote Cloud Banc (Field Sensor Station)](#how-to-3-feed-a-remote-cloud-banc-field-sensor-station)
   - [How to 4: Cloud-Fed Dispatching (No Local Antenna Required)](#how-to-4-cloud-fed-dispatching-no-local-antenna-required)
   - [How to 5: Multiple Dispatch Displays Across Different Computers](#how-to-5-multiple-dispatch-displays-across-different-computers)
   - [How to 6: Designing, Managing & Switching Multiple Layouts](#how-to-6-designing-managing--switching-multiple-layouts)
7. [Hardware Requirements & SDR Tuning](#hardware-requirements--sdr-tuning)
8. [Community Credits & Protocol Compatibility](#community-credits--protocol-compatibility)

---

## Ecosystem Overview: The Dual-World Architecture

Is ApexBOS a lightweight desktop train simulation game where you route trains across custom schematic interlocking boards? Or is it an SDR-powered physical telemetry processor decoding real-world 220 MHz digital railway packets from nearby tracks?

The answer is **both**. ApexBOS is architected as a modular ecosystem where the boundary between simulation and live telemetry ingestion is completely transparent:

- **Offline Simulation Mode**: You can author track layouts, drop switches, signals, and block circuits, and simulate train progression with an internal kinematic crank engine—all without an antenna or external feed.
- **Live Telemetry Observation Mode**: Connect an inexpensive Software-Defined Radio (SDR), tune to 220 MHz railway telemetry frequencies, and the exact same layout board animates in real time as wayside interface units report switch points, signal aspects, and track circuit drops from passing trains.

```
       +---------------------------------------------------------------------------------+
       |                        PHYSICAL RF & CLOUD INGRESS LAYER                        |
       |  220 MHz Airwaves (RTL-SDR)   <--->   ApexBOSBanc Cloud Telemetry (TCP/IPv6)    |
       +---------------------------------------+-----------------------------------------+
                                               |
                                               v
       +---------------------------------------------------------------------------------+
       |                      TELEMETRY RELAY & STREAMING LAYER                          |
       |  ApexBOSGrabber (Baseband Demod)  -->  ApexBOSFlux (Multicast Aggregator)       |
       +---------------------------------------+-----------------------------------------+
                                               |
                                               v
       +---------------------------------------------------------------------------------+
       |                    CORE STATE SYNTHESIS & LOGIC ENGINE                          |
       |  ApexBOS Dispatcher Engine (ApexBOS.220.py / dispatcher_engine.py)             |
       |  - Bitfield Rule Engine               - Dynamic Headway & Collision Warning     |
       |  - Wayside Node Address Resolver      - Compressed Delta-Frame Broadcast        |
       +-------------------+---------------------------------------+---------------------+
                           |                                       |
                           v                                       v
       +---------------------------------------+ +---------------------------------------+
       |           VIEWER INTERFACE            | |      RF ANALYSIS & DEVELOPER SUITE    |
       |  ApexBOS Viewer (Pygame Display)      | |  ApexBOSChroma (RF Spectrum/Waterfall)|
       |  - Interactive Track Schematic        | |  PackFIG (Packet Disassembler)        |
       |  - Train Tracking & GPS Speed         | |  ApexBOSSpy (ANSI Protocol Spy)       |
       |  - Foamer Chat & Audio Annunciator    | |  ApexBOSCreator (Layout Studio)       |
       +---------------------------------------+ +---------------------------------------+
```

---

## Component Catalog & Role Index

ApexBOS is partitioned into modular, independently executable components. Each component is thoroughly documented in its own dedicated README:

| Component | Source File | Documentation | Role & Capabilities |
| :--- | :--- | :--- | :--- |
| **ApexBOSGrabber** | [ApexBOSGrabber.py](ApexBOSGrabber.py) | [GRABBER_README.md](GRABBER_README.md) | High-speed 220 MHz PTC SDR receiver and $\pi/4$-DQPSK demodulator. Decodes 220 MHz bursts, executes Viterbi and Reed-Solomon FEC, filters noisy control packets (`0x01`/`0x04`/`0x05`) outbound by default while counting them in stats and showing all packets in Chroma, and publishes streams over ZeroMQ PUB sockets (`18071`–`18131`) and UDP. |
| **ApexBOSLatch** | [ApexBOSLatch.py](ApexBOSLatch.py) | [LATCH_README.md](LATCH_README.md) | Clean-room 900 MHz ATCS (AAR Spec 200) 4800 bps 2-FSK + BCH(48, 32) SDR demodulator. Monitors 935 MHz BCP and 896 MHz MCP channels on a dedicated SDR (with independent gain/PPM) and publishes unified telemetry to Flux, Engine, Packet Scroller, Spy (`18201`), and Chroma (`18299`/`18298`). |
| **ApexBOSFred** | [ApexBOSFred.py](ApexBOSFred.py) | [FRED_README.md](FRED_README.md) | Clean-room 450 MHz EOT/HOT (AAR S-9152) 1200-baud coherent FFSK + BCH(63, 45) & DPU/RLC SDR demodulator (with independent gain/PPM). Decodes rear brake pressure, motion, marker light, battery health, and DPU consist telemetry into Flux, Engine Train Board, Packet Scroller, Spy (`18301`), and Chroma (`18399`/`18398`). |
| **ApexBOSVox** | [ApexBOSVox.py](ApexBOSVox.py) | [VOX_README.md](VOX_README.md) | Clean-room 160 MHz AAR VHF (Ch 007–097) NFM Live Voice Monitor & ITU-T Q.23 DTMF crossing/wayside tone decoder. Runs a Shared Overlap-Save FFT Channelizer, dedicated speaker process (`sounddevice` / `pygame.mixer`) with de-emphasis + Wiener hiss removal + adjustable squelch (`sq`), and publishes DTMF frames (`b'B{...}'`) on `18401` and Chroma IQ/control on `18499`/`18498`. |
| **ApexBOSScanner** | [ApexBOSScanner.py](ApexBOSScanner.py) | [SCANNER_README.md](SCANNER_README.md) | Automated ITC 220 MHz channel scanner & master oscillator PPM calibrator. Hunts active PTC channels (97–176), sweeps tuner offsets $\pm 4$ PPM, calculates consensus tuner PPM and safe gain headroom, and updates Grabber configurations. |
| **ApexBOSChroma** | [ApexBOSChroma.py](ApexBOSChroma.py) | [CHROMA_README.md](CHROMA_README.md) | Real-time multi-band Pygame FFT spectrum analyzer & scrolling waterfall covering **PTC 220 MHz**, **ATCS 935/896 MHz**, **FRED 457/452 MHz**, and **BELL/VOX 160 MHz AAR VHF** (RTL-SDR, SDRplay, SoapySDR, Standalone, & `--mock`). Features dynamic Native/Wideband (`2.304 MS/s`) switching, live PPM/Gain/Bias-T controls, high-contrast EMP black-dot blips, and full all-packet visibility via Grabber's XPUB tap. |
| **ApexBOSFlux** | [ApexBOSFlux.py](ApexBOSFlux.py) | [FLUX_README.md](FLUX_README.md) | Asynchronous multi-channel, multi-band telemetry aggregator. Collects ZMQ streams from Grabber, Latch, Fred, and Vox, performs sliding-window deduplication, relays packets locally on UDP multicast (`239.1.1.1:23003`), and uploads encrypted bursts (plus optional opt-in private sensor anchors) to Banc Cloud. |
| **ApexBOSBanc** | [ApexBOSBanc.py](ApexBOSBanc.py)<br/>[rf_localizer.py](rf_localizer.py) | [BANC_README.md](BANC_README.md) | Dual-stack (IPv4/IPv6) cloud telemetry server. Features SQLite WAL storage, rolling TOTP authentication (`mosfet_auth`), centralized layout distribution, inter-station Foamer Chat relay (TCP `23009`), and a **privacy-preserving multi-SDR RF Triangulation Engine** (`rf_localizer.py`) estimating stationary WIU and moving EOT/HOT/DPU locations under strict k-anonymity. |
| **Dispatcher Engine** | [ApexBOS.220.py](ApexBOS.220.py)<br/>[dispatcher_engine.py](dispatcher_engine.py) | [ENGINE_README.md](ENGINE_README.md) | The computational heart of the system. Compiles layout geometries, ingests 220/900/450 MHz telemetry from multicast or Banc, resolves WIU & CTC rules (`K`/`C`/letterless/Out-of-Service `; Z...` bits, PTC-over-CTC priority), infers PTC & EOT/HOT/DPU trains, reloads the Viewer's active layout on `'r'`, and broadcasts delta frames (`224.1.1.1:5007`). |
| **ApexBOS Viewer** | [View_ApexBOS.220.py](View_ApexBOS.220.py) | [VIEWER_README.md](VIEWER_README.md) | Hardware-accelerated Pygame trackside display. Renders glowing clear/route/occupied/dotted-OOS track blocks, multi-head signals, power turnouts, sortable **Train Board** (PTC + EOT/HOT/DPU), drag-and-drop & native OS `Browse...` layout loading (`O`), minimal labels with `<fn±N>` font sizing, live session-only WIU/Bit/CTC Inspector overrides, right-click GPS mini-map, WIU table, and operator chat. |
| **ApexBOS Creator** | [ApexBOSCreator.py](ApexBOSCreator.py) | [CREATOR_README.md](CREATOR_README.md) | Graphical layout authoring environment. Features GPS Big Map satellite alignment, Banc RF-estimated WIU hints, drag-and-drop & native OS `Browse...` dialogs on all file load/save prompts, 1-cell magnetic track welding, 45-degree batch rotation, Shift-hover relationship leaders, `<fn±N>` label sizing, CTC multi-address/OOS rule editing, legacy ATCS `.lay` import, and 4-state crank simulation. |
| **ApexBOSSpy** | [ApexBOSSpy.py](ApexBOSSpy.py) | [SPY_README.md](SPY_README.md) | Dual-panel ANSI terminal protocol analyzer (with automatic plain-text fallback on non-ANSI terminals). Splits incoming 220/900/450 MHz traffic into Known vs. Unknown packets, validates fields against modular JSON rules (`ctc_rules.json`, `dpu_rules.json`, `atcs_rules.json`, etc.), and supports live rule reloading (`'r'`) without restarting. |
| **PackFIG** | [PackFIG.py](PackFIG.py) | [PACKFIG_README.md](PACKFIG_README.md) | Interactive visual binary packet disassembler. Features real-time type autocompletion, green/yellow unparsed byte maps, and exports parsing schemas directly to native ApexBOS JSON (`config/*rules.json`) or legacy ITCMon formats (`--alt`). |
| **Setup Wizard** | [setup_wizard.py](setup_wizard.py)<br/>`setup.bat` / `setup.sh` | [Installation Guide](#installation--setup-paths) | Interactive cross-platform setup wizard. Automates Python dependencies, topology selection, per-SDR independent Gain & PPM configuration (Grabber, Latch, Fred), optional initial 220 MHz channel scan, opt-in private RF localization anchor, and system service installation. |
| **In-Place Updater** | [update.py](update.py)<br/>`update.bat` / `update.sh` | [Update Guide](#update--maintenance-paths) | Automated in-place software updater with Launcher GitHub version check, optional `[D]` GitHub release download + SHA-256 integrity verification, strategic `config/*rules.json` merging, automatic user data preservation, instant rollback, and clean exit prompting manual Launcher restart from the desktop icon. |

---

## Network Topology, Architecture & Port Reference

The diagram below illustrates the end-to-end data pipeline across local hardware, network relays, cloud servers, and client display terminals:

```mermaid
flowchart TD
    subgraph RF_Layer["1. RF Ingestion - Local Site (Multi-SDR Ready)"]
        ANT["220 / 900 / 450 / 160 MHz Antennas"] --> SDR["RTL-SDR / SDRplay RSP1B / SoapySDR"]
        SDR --> GRAB["ApexBOSGrabber.py<br/>220 MHz PTC Demod"]
        SDR --> LATCH["ApexBOSLatch.py<br/>900 MHz ATCS Demod"]
        SDR --> FRED["ApexBOSFred.py<br/>450 MHz EOT/HOT Demod"]
        SDR --> VOX["ApexBOSVox.py<br/>160 MHz AAR Voice + DTMF"]
    end

    subgraph Relay_Layer["2. Telemetry Aggregation"]
        GRAB -->|"ZMQ PUB 18071..18131"| FLUX["ApexBOSFlux.py<br/>Local Multicast Relay"]
        LATCH -->|"ZMQ PUB 18201"| FLUX
        FRED -->|"ZMQ PUB 18301"| FLUX
        VOX -->|"ZMQ PUB 18401"| FLUX
        GRAB -.->|"ZeroMQ or UDP"| SPY["ApexBOSSpy.py<br/>Packet Inspector"]
        GRAB -.->|"ZMQ XPUB 18099 + REP 18098"| CHROMA["ApexBOSChroma.py<br/>Multi-Band RF Spectrum"]
        LATCH -.->|"XPUB 18299 / REP 18298"| CHROMA
        FRED -.->|"XPUB 18399 / REP 18398"| CHROMA
        VOX -.->|"XPUB 18499 / REP 18498"| CHROMA
    end

    subgraph Cloud_Layer["3. Cloud WAN Infrastructure"]
        FLUX -->|"TCP 23009 Encrypted Uplink"| BANC["ApexBOSBanc.py<br/>Cloud Telemetry Hub"]
        BANC -->|"HTTP 23010"| WEB["Banc Telemetry UI"]
    end

    subgraph Processing_Layer["4. State Synthesis"]
        FLUX -->|"UDP Multicast 239.1.1.1:23003"| ENG["ApexBOS Dispatcher Engine<br/>ApexBOS.220.py"]
        BANC -->|"TCP 23009 Encrypted Stream"| ENG
    end

    subgraph Display_Layer["5. Visual Terminals"]
        ENG -->|"UDP Multicast 224.1.1.1:5007 - Delta Frames"| VIEW1["Viewer 1 - Local Host"]
        ENG -->|"UDP Multicast 224.1.1.1:5007 - Delta Frames"| VIEW2["Viewer 2 - LAN Terminal"]
        ENG -->|"TCP 5008 - Layout Handshake"| VIEW1
        ENG -->|"TCP 5008 - Layout Handshake"| VIEW2
    end
```

### Complete Network Port Reference Table

| Port / Address | Transport Protocol | Direction | Source Component | Destination Component | Purpose & Description |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `18071`–`18131` | TCP (ZeroMQ PUB/SUB) | Unicast | ApexBOSGrabber | ApexBOSFlux / Spy / Chroma | High-speed channelized telemetry slices published by Grabber demodulator workers (starting at 18071, 18000 + channel). |
| `18098`–`18099` | TCP (ZeroMQ REP / XPUB) | Localhost | ApexBOSGrabber | ApexBOSChroma | Localhost-only gated IQ spectrum tap (`18099`, 0% load when unsubscribed) and live SDR control bridge (`18098`) for ApexBOSChroma (220 MHz PTC). |
| `18201` / `18298`–`18299` | TCP (ZeroMQ PUB / REP / XPUB) | Unicast / Localhost | ApexBOSLatch | Flux / Spy / Chroma | 900 MHz ATCS decoded telemetry stream (`18201`), Chroma control bridge (`18298`), and gated IQ spectrum tap (`18299`). |
| `18301` / `18398`–`18399` | TCP (ZeroMQ PUB / REP / XPUB) | Unicast / Localhost | ApexBOSFred | Flux / Spy / Chroma | 450 MHz EOT/HOT decoded telemetry stream (`18301`), Chroma control bridge (`18398`), and gated IQ spectrum tap (`18399`). |
| `18401` / `18498`–`18499` | TCP (ZeroMQ PUB / REP / XPUB) | Unicast / Localhost | ApexBOSVox | Flux / Spy / Chroma | 160 MHz AAR VHF DTMF crossing telemetry stream (`18401`), Chroma control bridge (`18498`), and gated IQ spectrum tap (`18499`). |
| `239.1.1.1:23003` | UDP Multicast | Local LAN | ApexBOSFlux | Dispatcher Engine / Spy | Local area network telemetry distribution for sub-millisecond packet delivery. |
| `23009` | TCP (Dual-Stack IPv4/IPv6) | WAN / LAN | ApexBOSFlux / Engine / Viewer | ApexBOSBanc Cloud | Encrypted cloud telemetry uplink, packet archives, layout synchronization, and Foamer Chat. |
| `23010` | TCP (HTTP / Telnet) | Localhost / LAN | Browser / Terminal | ApexBOSBanc | Banc cloud telemetry monitoring dashboard, active connection table, and cooldown manager. |
| `224.1.1.1:5007` | UDP Multicast | Local LAN | Dispatcher Engine | ApexBOS Viewer | Real-time layout delta-frame broadcast (LZ4/ZLIB compressed state updates, 10–30 Hz). |
| `5008` | TCP | Unicast | ApexBOS Viewer | Dispatcher Engine | Viewer initial connection handshake, static layout geometry transfer, and time sync. |

> [!TIP]
> **Windows Firewall Configuration**:
> Windows Defender Firewall blocks inbound UDP multicast by default. To unblock ApexBOS telemetry on Windows, run [enable_firewall.bat](enable_firewall.bat) as Administrator, or paste the following into an Administrator PowerShell prompt:
> ```powershell
> New-NetFirewallRule -DisplayName "ApexBOS Inbound UDP Multicast" -Direction Inbound -LocalPort 23003,5007 -Protocol UDP -Action Allow -Profile Domain,Private,Public
> New-NetFirewallRule -DisplayName "ApexBOS Inbound TCP Services" -Direction Inbound -LocalPort 1234,5008,18071-18135,23009,23010 -Protocol TCP -Action Allow -Profile Domain,Private,Public
> New-NetFirewallRule -DisplayName "ApexBOS Inbound IGMP" -Direction Inbound -Protocol 2 -Action Allow -Profile Domain,Private,Public
> route add 224.0.0.0 mask 240.0.0.0 0.0.0.0 metric 1
> ```

---

## Installation & Setup Paths

ApexBOS supports two installation paths: an automated interactive wizard or manual command-line installation.

### Path A: Automated Setup Wizard (`setup.bat` / `setup.sh`)

The automated installer configures your environment, creates a virtual environment, installs Python packages, sets up RTL-SDR drivers, configures cloud credentials, and optionally registers background services.

#### On Windows:
1. Double-click [setup.bat](setup.bat), or open PowerShell / Command Prompt:
   ```cmd
   cd C:\ApexBOS.220
   setup.bat
   ```
2. The wizard prompts you to choose your topology:
   - **Local Network Only**: For standalone SDR setups or pure simulation.
   - **With Cloud Support**: Connect to a remote Banc server or host Banc locally.
3. Select your radio channels, enter Banc host credentials (if using cloud), and let the wizard complete.

#### On Linux / macOS:
```bash
cd /opt/ApexBOS.220
chmod +x setup.sh
./setup.sh
```

---

### Path B: Manual Command-Line Installation

If you prefer full control over your Python environment, follow these step-by-step instructions:

#### Step 1: Verify Python Version
ApexBOS requires **Python 3.8 through 3.14**:
```bash
python --version
# or on Windows:
py -3 --version
```

#### Step 2: Create and Activate Virtual Environment
```bash
# Windows (PowerShell)
py -3 -m venv venv
.\venv\Scripts\Activate.ps1

# Windows (Command Prompt)
py -3 -m venv venv
.\venv\Scripts\activate.bat

# Linux / macOS
python3 -m venv venv
source venv/bin/activate
```

#### Step 3: Install Required Dependencies
Install the required packages from [requirements.txt](requirements.txt):
```bash
pip install -r requirements.txt
```
*Core packages installed*: `pygame-ce` (or `pygame`), `pyzmq`, `cryptography`, `requests`, `urllib3`, `lz4`.

#### Step 4: SDR Driver & Library Setup
If you plan to ingest live 220 MHz radio signals:
- **Windows**:
  1. Plug in your RTL-SDR USB dongle.
  2. Download and run [Zadig](https://zadig.akeo.ie/).
  3. Select **Options $\rightarrow$ List All Devices**, pick your RTL2838 / RTL-SDR device, and install the **WinUSB** driver.
  4. Ensure `rtlsdr.dll` and `libusb-1.0.dll` are located in your working directory or system PATH.
- **Linux (Ubuntu/Debian)**:
  ```bash
  sudo apt-get update
  sudo apt-get install -y rtl-sdr librtlsdr-dev
  # Install udev rule to allow non-root USB access:
  sudo wget -O /etc/udev/rules.d/20-rtlsdr.rules https://raw.githubusercontent.com/osmocom/rtl-sdr/master/rtl-sdr.rules
  sudo udevadm control --reload-rules && sudo udevadm trigger
  ```

---

## Update & Maintenance Paths

### Path A: Automated In-Place Updater (`update.bat` / `update.sh`)

The ApexBOS updater safely updates the codebase from local `ApexBOS-v*.zip` packages, via **`[B]` Browse...** / **`[P]` Enter a path**, or directly via **`[D]` Download latest from GitHub** (`apexbos-eng/ApexBOS.220` releases, checked once automatically when `ApexBOSLauncher.py` starts), while preserving all your custom layouts (`layouts/*.json`), user preferences (`prefs_*.json`), database records (`banc.db`), and customized configuration files:

```bash
# Windows
update.bat

# Linux / macOS
./update.sh
```

The updater executes in two safe stages:
1. **Verification & Snapshot**: Validates the distribution archive, stops active processes, and creates a full snapshot in `backups/update_<old>_<timestamp>/`.
2. **Deep Configuration & Rule Merge**: Updates system code and official parser rules (`config/*rules.json`, including `ctc_rules.json` ordered before generic `x70_rules.json`) while deep-merging newly added settings into your existing `config.json` and preserving custom user rules.

Once installation finishes, the updater does **not** automatically relaunch the Launcher—it confirms that the update installed successfully and prompts you to press **Enter** to close the shell and restart the Launcher from the desktop icon.

> [!TIP]
> **Automatic Terminal ANSI Fallback**: All console-based ApexBOS applications (`Grabber`, `Latch`, `Fred`, `Scanner`, `Flux`, `Banc`, and `Spy`) automatically detect terminals that lack ANSI/VT100 escape support (such as Legacy Windows Console, `TERM=dumb`, `NO_COLOR`, or redirected log pipes) and switch seamlessly to clean plain-text scroll mode (`--no-tui --no-color`).

> [!TIP]
> **Instant Rollback**: If an update causes an issue, immediately restore the prior working state with:
> ```bash
> python update.py --rollback latest
> ```

---

### Path B: Manual Git / Archive Upgrade

If managing via Git:
```bash
git pull origin main
pip install -r requirements.txt --upgrade
```

---

## Practical "How-To" Operational Guides

Here are step-by-step command-line walkthroughs for the most common deployment and operational scenarios.

---

### How to 1: Full Local Stack (SDR $\rightarrow$ Grabber $\rightarrow$ Flux $\rightarrow$ Engine $\rightarrow$ Viewer)

Run the entire pipeline on a single computer equipped with an RTL-SDR dongle and a 220 MHz antenna.

```mermaid
flowchart LR
    SDR["RTL-SDR Dongle"] --> GRAB["ApexBOSGrabber"]
    GRAB -->|"ZMQ 18071..18103"| FLUX["ApexBOSFlux"]
    FLUX -->|"UDP Multicast 239.1.1.1:23003"| ENG["ApexBOS.220 Engine"]
    ENG -->|"UDP Multicast 224.1.1.1:5007"| VIEW["ApexBOS Viewer"]
```

#### Step 1: Terminal 1 — Start the SDR Demodulator (Grabber)

> [!TIP]
> **Not sure which 220 MHz channels are active in your area?**
> Run the automated scanner to hunt active channels (97–176) and calibrate tuner PPM:
> ```bash
> python ApexBOSScanner.py --dwell 3.5
> ```
> Or in `ApexBOSLauncher.py`, click **[Scan 220 MHz Channels]** (or **[SCAN]** on the Grabber row) to automatically inherit your SDR settings and apply discovered channels directly to `config.json`. See [SCANNER_README.md](SCANNER_README.md).

Tune Grabber to monitor active 220 MHz telemetry channels (e.g. 71, 101, 102) via RTL-SDR pipe:
```bash
python ApexBOSGrabber.py --channels 71,101,102 --pipe --gain 42
```
*You will see the ANSI dashboard show RF sample flow and decoded packet counters on ports 18071, 18101, etc.*

#### Step 2: Terminal 2 — Start the Local Telemetry Relay (Flux)
Flux subscribes to the Grabber channels, deduplicates frames, and rebroadcasts them on local multicast:
```bash
python ApexBOSFlux.py --display
```

#### Step 3: Terminal 3 — Start the Dispatcher Engine
Launch the Engine with your chosen track layout. The Engine ingests multicast telemetry, resolves WIU bit offsets, and tracks train movements:
```bash
python ApexBOS.220.py --layout layouts/arrow_layout.json --source mcast
```

#### Step 4: Terminal 4 — Launch the Graphical Viewer
Open the Pygame trackside dispatcher display:
```bash
python View_ApexBOS.220.py
```
*The board will light up. As trains drop track circuits and line signals in the real world, the virtual board reflects their movements.*

---

### How to 2: Just an SDR (Demodulate & Spy Without Pygame)

Ideal for field monitoring, checking antenna reception, or reverse-engineering unknown radio telemetry without loading layouts or graphical user interfaces.

```mermaid
flowchart LR
    SDR["RTL-SDR Dongle"] --> GRAB["ApexBOSGrabber"]
    GRAB -->|"ZMQ PUB 18071"| SPY["ApexBOSSpy Terminal"]
```

#### Step 1: Terminal 1 — Launch Grabber on Target Channel
Tune Grabber to monitor channel 71 in pipe mode:
```bash
python ApexBOSGrabber.py --channels 71 --pipe
```

#### Step 2: Terminal 2 — Launch ApexBOSSpy Protocol Analyzer
Connect Spy directly to the local Grabber process:
```bash
python ApexBOSSpy.py --connect 18071
```
*Features available in Spy*:
- **Upper Panel**: Shows validated, decoded wayside packets with field breakdown.
- **Lower Panel**: Shows raw unparsed hex and printable ASCII strings.
- Press **`'r'`** at any time to hot-reload parsing rules from `config/*.json` without dropping packets.
- Press **`'p'`** to pause scrolling and inspect byte fields.

---

### How to 3: Feed a Remote Cloud Banc (Field Sensor Station)

Set up a headless remote station (such as a Raspberry Pi or trackside PC) that receives 220 MHz radio signals and uploads encrypted telemetry bursts to a central cloud Banc server.

```mermaid
flowchart LR
    SDR["Trackside RTL-SDR"] --> GRAB["ApexBOSGrabber"]
    GRAB -->|"ZMQ"| FLUX["ApexBOSFlux"]
    FLUX -->|"TCP 23009 Encrypted Uplink"| BANC["Remote Banc Cloud"]
```

#### Step 1: Configure Cloud Credentials in `MosFET.json`
Edit your local `MosFET.json` to define the cloud server endpoint and encryption key:
```json
{
  "banc_enabled": true,
  "banc_host": "banc.yourdomain.com",
  "banc_port": 23009,
  "banc_secret": "YourSecretPhraseMin8Chars",
  "banc_encryption_key": "YOUR_44_CHARACTER_BASE64_FERNET_KEY=",
  "burst_interval": 3.0,
  "sources": [
    "tcp://127.0.0.1:18071",
    "tcp://127.0.0.1:18101"
  ]
}
```

#### Step 2: Launch Grabber in Daemon Mode
```bash
python ApexBOSGrabber.py --channels 71,101 --pipe --workers 2
```

#### Step 3: Launch Flux with Cloud Uplink
```bash
python ApexBOSFlux.py --config MosFET.json --display
```
*Flux will establish an authenticated connection to the cloud Banc server via rolling TOTP and stream real-time packet bursts over IPv4 or IPv6.*

---

### How to 4: Cloud-Fed Dispatching (No Local Antenna Required)

If you do not have an SDR antenna or live in an area without 220 MHz railway traffic, you can feed your Dispatcher Engine directly from a remote peer's Banc cloud server.

```mermaid
flowchart LR
    BANC["Remote Banc Cloud"] -->|"TCP 23009"| ENG["ApexBOS Dispatcher Engine"]
    ENG -->|"TCP 5008 and UDP 5007"| VIEW["Local ApexBOS Viewer"]
```

#### Step 1: Configure Banc Credentials in `config.json`
Set your Banc credentials in your local `config.json`:
```json
{
  "banc_host": "banc.yourdomain.com",
  "banc_port": 23009,
  "auth_secret": "YourSecretPhraseMin8Chars",
  "encryption_key": "YOUR_44_CHARACTER_BASE64_FERNET_KEY="
}
```

#### Step 2: Start the Dispatcher Engine in Banc Mode
```bash
python ApexBOS.220.py --layout layouts/arrow_layout.json --source banc
```
*The Engine connects to the cloud server, synchronizes recent packet history, and begins streaming live telemetry.*

#### Step 3: Start the Viewer Display
```bash
python View_ApexBOS.220.py
```

---

### How to 5: Multiple Dispatch Displays Across Different Computers

You can run a single Dispatcher Engine on a central machine and connect multiple Viewers running on different computers across your local network or VPN.

```mermaid
flowchart TD
    ENG["Host PC: Dispatcher Engine<br/>IP: 192.168.1.100"]
    ENG -->|"UDP Multicast 224.1.1.1:5007 - Delta Frames"| V1["Client PC 1: Viewer"]
    ENG -->|"UDP Multicast 224.1.1.1:5007 - Delta Frames"| V2["Client PC 2: Viewer"]
    V1 -->|"TCP 5008 - Initial Geometry"| ENG
    V2 -->|"TCP 5008 - Initial Geometry"| ENG
```

#### Step 1: Start Dispatcher Engine on the Host Computer (e.g. `192.168.1.100`)
```bash
python ApexBOS.220.py --layout layouts/arrow_layout.json --layout-port 5008
```

#### Step 2: Launch Viewers on Remote Client Computers
On each client computer connected to the same LAN:
```bash
python View_ApexBOS.220.py --engine-host 192.168.1.100 --engine-port 5008
```
*How it works*:
1. Each client Viewer performs a one-time TCP handshake to `192.168.1.100:5008` to download the static layout geometry.
2. The Viewer then listens on local UDP multicast `224.1.1.1:5007` to receive real-time, low-latency delta state frames broadcast by the Engine.

---

### How to 6: Designing, Managing & Switching Multiple Layouts

ApexBOS allows you to design custom layouts, organize them in the `layouts/` directory, and switch between them seamlessly.

#### Step 1: Launch ApexBOS Creator to Build or Edit a Layout
```bash
python ApexBOSCreator.py --layout layouts/MyCustomSubdivision.json
```
- Press **`'B'`** to open the **GPS Big Map Modal**. Pan to physical railway coordinates on OpenStreetMap or ESRI Satellite imagery.
- Click any physical turnout or signal on the satellite map to instantiate it directly onto the schematic grid.
- Press **`'a'`** to invoke the **Automatic Topology Assistant**, which wires neighbor tracks, normal/reverse switch legs, and signal governance.
- Press **`'k'`** to engage the **Kinematic Crank Simulator** to verify that trains traverse interlockings and display green clear signals.
- Press **`'v'`** to run the **Automated Layout Audit**, checking for orphaned endpoints, short circuits, or unmapped WIU addresses.
- Press **`Ctrl+S`** to save your layout.

#### Step 2: Run the Engine with Your Specific Layout
Launch the Engine referencing your newly created layout:
```bash
python ApexBOS.220.py --layout layouts/MyCustomSubdivision.json
```

#### Step 3: Run Multiple Independent Layout Engines Simultaneously
To monitor two different subdivisions at the same time on the same machine, run two Engine instances configured with distinct ports:

**Instance 1 (Subdivision A)**:
```bash
python ApexBOS.220.py --layout layouts/SubdivisionA.json --layout-port 5008 --engine-mcast-port 5007
python View_ApexBOS.220.py --engine-port 5008 --mcast-port 5007
```

**Instance 2 (Subdivision B)**:
```bash
python ApexBOS.220.py --layout layouts/SubdivisionB.json --layout-port 5018 --engine-mcast-port 5017
python View_ApexBOS.220.py --engine-port 5018 --mcast-port 5017
```

---

## Hardware Requirements & SDR Tuning

### Recommended SDR Hardware
- **RTL-SDR Blog V3 / V4**: High-stability TCXO ($\le 1\text{ PPM}$), SMA connector, software-controllable bias-tee. Excellent value for 220 MHz reception (supported via `--pipe`, `--rtl-tcp`, `--rtlsdr`, and `--soapy`).
- **SDRplay RSP1B / RSP1A / RSPdx / RSPduo**: 14-bit ADC (~84 dB dynamic range), 0.5 PPM TCXO, built-in 4.7 V Bias-T, and strong adjacent-band/pager immunity. Supported in Grabber and Chroma via **SDRplay `rsp_tcp`** (`--rsp-tcp`, including Extended 16-bit `--rsp-16bit` mode) and **SoapySDR** (`--soapy --soapy-args "driver=sdrplay"` via `SoapySDRPlay3`). Requires the official **SDRplay API v3.15+** installed for RSP1B.
- **Airspy R2 / Mini & HackRF One**: Supported via **SoapySDR** (`--soapy`) for native 16-bit `CS16` multi-MHz spectrum capture.

### Antennas & RF Filtering
- **Tuned 220 MHz Ground Plane or Yagi**: A vertical whip cut to approximately 12.8 inches (quarter-wave) or a tuned directional Yagi provides strong signal gain.
- **220 MHz Bandpass Filter**: Highly recommended in urban environments. Attenuates strong out-of-band interference (broadcast FM at 88–108 MHz and VHF paging at 152–158 MHz) that can overload the SDR tuner.

### Automatic Frequency Calibration, Live Spectrum & Gain Optimization
- **ApexBOSScanner**: Built-in channel scanner and oscillator calibration tool ([ApexBOSScanner.py](ApexBOSScanner.py) / [SCANNER_README.md](SCANNER_README.md)). Sweeps channels 97 to 176, identifies active transmitters via physical-layer 64-bit unique word correlation, performs a $\pm 4\text{ PPM}$ sweep to find the consensus tuner offset, and calculates the optimal RF gain providing $\ge 12\text{ dB}$ headroom to prevent front-end clipping. Run standalone or from the Launcher dashboard.
- **ApexBOSChroma**: Real-time multi-band FFT spectrum analyzer & scrolling waterfall ([ApexBOSChroma.py](ApexBOSChroma.py) / [CHROMA_README.md](CHROMA_README.md)). Attaches directly to a running Grabber, Latch, Fred, or Vox without impacting demodulation (or runs standalone directly on the RTL-SDR/SDRplay/SoapySDR), letting you visually inspect signal quality across **220 MHz PTC**, **900 MHz ATCS**, **450 MHz EOT/HOT/DPU**, and **160 MHz AAR VHF**, ADC clipping, fading RSSI peaks, and flowing packet blips while adjusting PPM, Gain, Bias-T, Wideband (`2.304 MS/s`), and monitored channels live.
- **ApexBOSVox (160 MHz AAR VHF Voice + DTMF)**: Run `python ApexBOSVox.py` (or enable Step 9 in `setup_wizard.py`, installing the optional `sounddevice` package recommended on Step 1 for lowest-latency PortAudio output) to monitor live railroad voice dispatchers on computer speakers with baked `-6 dB/oct` FM de-emphasis + Wiener hiss suppression (`mute`/`unmute`/`m`, `audio <ch|all>`, `vol <0-100>`, `sq <dB|auto|+|->`) while decoding crossing/wayside DTMF commands into Flux/Engine. See [VOX_README.md](VOX_README.md) for full details.

---

## Community Credits & Protocol Compatibility

- **ITCMon Compatibility**: Compatible with ITCMon layouts and rule formats via PackFIG's `--alt` export flag.
- **Community Thanks**: Deep gratitude to the railway enthusiast community, including the **Rail Roading Groups.io** communities (such as **ATCSMon** and **PTC Talk**), and to the dedicated amateur railway radio community whose collective research makes trackside telemetry analysis accessible to enthusiasts everywhere.

---

### Software License & Privacy Policy
- **Software License**: ApexBOS.220 is free and open-source software licensed under the **MIT License**. See [LICENSE](LICENSE) for complete terms, copyright notices, and warranty disclaimers.
- **Privacy Policy**: Neither the software nor the developer collects any personal identifying information (PII). All signal processing and configuration stay strictly local. See [PRIVACY.md](PRIVACY.md) for full privacy details, security guidelines, and open-source user notices.
