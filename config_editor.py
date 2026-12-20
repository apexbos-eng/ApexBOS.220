#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
config_editor.py - Two-Mode Terminal UI (TUI) Configuration Editor for ApexBOS config.json.

Features:
  - Modal keyboard design safe for all Linux & Windows terminals (no Ctrl+S / F-key reliance):
      * VIEW mode (default):
          e / i / Enter : Enter EDIT mode on the active editable parameter
          Space         : Quick-toggle boolean parameter
          s             : Save (atomic write + overwrite single *.bak backup)
          a             : Save As...
          v             : Revert pending changes
          l             : Reload from disk (warns on unsaved changes)
          f             : Revert to factory settings
          /             : Filter fields by path, help, or value (Esc clears filter)
          Tab / BTab    : Jump between configuration sections
          q             : Quit (warns on unsaved changes)
      * EDIT mode:
          Esc / Enter   : Exit back to VIEW mode
          Left/Right    : Move cursor inside field
          Home / End    : Jump to start / end of field
          Ins           : Toggle Insert / Overwrite mode
          Backspace/Del : Delete characters before / at cursor
          Typing        : Live syntax checking on every keystroke
  - Left-margin dependency connector lines linking coupled parameters across sections
    (e.g., Flux <-> Engine <-> Viewer multicast/TCP/Banc/Grabber settings) + non-enforced
    soft reminders when one dependent parameter changes.
  - Auto-generated read-only fields (`grabber.processes`, `grabber.process_count`,
    `grabber.base_zmq_port`, `version`) computed from primary settings and protected
    from direct manual editing.
"""

from __future__ import division

import argparse
import copy
import ipaddress
import json
import os
import shutil
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import curses
except ImportError:  # pragma: no cover
    curses = None  # type: ignore[assignment]

import config_loader


# ---------------------------------------------------------------------------
# Section ordering, field specs, auto-generated fields, and dependency graph
# ---------------------------------------------------------------------------

SECTION_ORDER: Tuple[str, ...] = (
    "__meta__",
    "common",
    "common.banc",
    "common.multicast",
    "common.emp",
    "common.privacy",
    "grabber",
    "latch",
    "fred",
    "vox",
    "flux",
    "engine",
    "engine.connections",
    "viewer",
    "creator",
    "banc",
    "spy",
    "packfig",
)

SECTION_TITLES: Dict[str, str] = {
    "__meta__": "Metadata",
    "common": "Common Topology",
    "common.banc": "Common Banc Settings",
    "common.multicast": "Common Multicast Defaults",
    "common.emp": "Common EMP Privacy",
    "common.privacy": "Common Privacy",
    "grabber": "Grabber (PTC 220 MHz)",
    "latch": "Latch (ATCS 900 MHz)",
    "fred": "Fred (EOT/HOT/DPU/RLC 450 MHz)",
    "vox": "Vox (AAR 160 MHz Voice & DTMF)",
    "flux": "Flux Telemetry Relay",
    "engine": "Dispatcher Engine",
    "engine.connections": "Engine Connections",
    "viewer": "Dispatcher Viewer",
    "creator": "Track Layout Creator",
    "banc": "ApexBOSBanc Cloud Server",
    "spy": "ApexBOSSpy Packet Monitor",
    "packfig": "PackFIG Signal Tool",
}


# Auto-generated / read-only fields: value cannot be edited directly in the form.
# `sources` documents which editable fields drive auto-regeneration.
AUTO_GENERATED_SPECS: Dict[str, Dict[str, Any]] = {
    "version": {
        "kind": "str",
        "sources": "software release metadata",
        "help": "Read-only ApexBOS configuration schema version managed by the application.",
    },
    "grabber.process_count": {
        "kind": "int",
        "min": 1,
        "max": 64,
        "sources": "len(grabber.ports)",
        "help": "Auto-generated from len(grabber.ports). Add or remove ports in grabber.ports instead.",
    },
    "grabber.base_zmq_port": {
        "kind": "port",
        "sources": "grabber.ports[0]",
        "help": "Auto-generated as the first port in grabber.ports.",
    },
    "grabber.processes": {
        "kind": "json_list",
        "sources": "grabber.ports, grabber.device, grabber.ppm, grabber.gain",
        "help": (
            "Auto-generated worker process descriptor list ([{index, device, ppm, gain, zmq_port}, ...]) "
            "used by legacy config sync and firewall setup. Updated automatically from grabber.ports, "
            "grabber.device, grabber.ppm, and grabber.gain."
        ),
    },
}


# Cross-section coupled parameters. Modifying any member updates auto fields and
# warns the user to review dependent editable peers without enforcing changes.
DEPENDENCY_GROUPS: Tuple[Tuple[str, str, Tuple[str, ...], str], ...] = (
    (
        "flux_mcast_group",
        "Flux -> Engine Multicast Group",
        ("flux.multicast_group", "engine.connections.mcast_group", "common.multicast.flux_group"),
        "Flux publishes UDP telemetry here and Engine listens here (different hosts/relays may differ intentionally).",
    ),
    (
        "flux_mcast_port",
        "Flux -> Engine Multicast Port",
        ("flux.multicast_port", "engine.connections.mcast_port", "common.multicast.flux_port"),
        "UDP multicast port shared between Flux relay output and Engine input.",
    ),
    (
        "engine_mcast_group",
        "Engine -> Viewer Multicast Group",
        ("engine.mcast_group", "viewer.mcast_group", "common.multicast.engine_group"),
        "Engine broadcasts layout state to Viewers on this multicast group.",
    ),
    (
        "engine_mcast_port",
        "Engine -> Viewer Multicast Port",
        ("engine.mcast_port", "viewer.mcast_port", "common.multicast.engine_port"),
        "Engine broadcasts layout state to Viewers on this UDP port.",
    ),
    (
        "engine_layout_port",
        "Engine <-> Viewer Layout TCP Port",
        ("engine.layout_port", "viewer.engine_port"),
        "Viewer fetches layout geometry from Engine on this TCP port.",
    ),
    (
        "grabber_ports",
        "Grabber Worker Ports & Consumers",
        (
            "grabber.ports",
            "grabber.process_count",
            "grabber.base_zmq_port",
            "grabber.processes",
            "flux.sources",
            "spy.connect_endpoints",
        ),
        "Flux/Spy connect to Grabber worker ZMQ ports; Grabber auto fields mirror grabber.ports.",
    ),
    (
        "grabber_worker_hw",
        "Grabber Worker Hardware Mirror",
        ("grabber.device", "grabber.ppm", "grabber.gain", "grabber.processes"),
        "grabber.processes automatically mirrors device, ppm, gain, and ports.",
    ),
    (
        "banc_enabled",
        "Banc Cloud Enabled Flag",
        ("common.banc.enabled", "engine.connections.banc_enabled", "viewer.banc_enabled", "creator.banc_enabled"),
        "Controls Banc cloud integration across modules.",
    ),
    (
        "banc_host",
        "Banc Server Host",
        ("common.banc.host", "flux.cloud_server", "engine.connections.banc_host", "viewer.banc_host", "creator.banc_host", "banc.bind_host"),
        "Banc hostname/IP across publisher/consumer/server sections (remote clients may specify external hosts).",
    ),
    (
        "banc_port",
        "Banc TCP Port",
        ("common.banc.port", "flux.cloud_port", "engine.connections.banc_port", "viewer.banc_port", "creator.banc_port", "banc.port"),
        "Main TCP port exposed by ApexBOSBanc.",
    ),
    (
        "banc_auth",
        "Banc Authentication Secret",
        ("common.banc.auth_secret", "flux.auth_secret", "engine.connections.auth_secret", "viewer.auth_secret", "creator.auth_secret", "banc.auth_secret"),
        "Shared HMAC authentication secret across Banc producers and consumers.",
    ),
    (
        "banc_enc_key",
        "Banc Encryption Key",
        ("common.banc.encryption_key", "flux.encryption_key", "engine.connections.encryption_key", "viewer.encryption_key", "creator.encryption_key", "banc.encryption_key"),
        "Shared Fernet 44-char base64 encryption key for Banc streams.",
    ),
    (
        "banc_ui",
        "Banc / Creator Web UI Port",
        ("common.banc.ui_port", "banc.ui_port", "creator.banc_ui_port"),
        "HTTP dashboard / API port for Banc status and Creator publishing.",
    ),
    (
        "emp_enabled",
        "EMP Tracking Mirror",
        ("common.emp.enabled", "engine.emp_enabled", "viewer.emp_enabled"),
        "Controls EMP message tracking and panel rendering.",
    ),
    (
        "privacy_gps",
        "GPS Blurring Privacy Mirror",
        ("common.privacy.blur_gps", "engine.blur_gps", "viewer.blur_gps"),
        "Privacy blurring for reported GPS/SDR coordinates.",
    ),
    (
        "default_layout",
        "Default Layout File Path",
        ("engine.default_layout", "viewer.default_layout", "creator.default_layout"),
        "Track layout JSON loaded by Engine, Viewer, and Creator.",
    ),
    (
        "parser_rules",
        "Active Parser Rule Sets",
        ("engine.parsers", "spy.rules"),
        "Signal decoding rule files shared by Dispatcher Engine and ApexBOSSpy.",
    ),
    (
        "window_mode",
        "GUI Startup Window Mode",
        ("viewer.window_mode", "creator.window_mode", "chroma.window_mode"),
        "Startup window placement for GUI apps ('maximized', 'suggested', or 'last').",
    ),
    (
        "enable_why",
        "Enable Inference Why? Diagnostics",
        ("engine.enable_why", "viewer.enable_why"),
        "Enable live train-inference 'Why?' overlay, audit log, and engine diagnostic payload (disabled by default).",
    ),
)


# Exact per-field schema specifications: validation rule + contextual help
FIELD_TYPE_SPECS: Dict[str, Dict[str, Any]] = {
    "version": {**AUTO_GENERATED_SPECS["version"], "read_only": True},
    "common.deployment_mode": {
        "kind": "enum",
        "choices": ("local", "cloud", "engines_viewers", "client", "display", "viewer_only", "engine_viewer"),
        "help": "Deployment role: 'local' (LAN multicast), 'cloud' (with Banc), or 'engines_viewers' (display client).",
    },
    "common.packet_source": {
        "kind": "enum",
        "choices": ("flux", "banc"),
        "help": "Primary packet transport for engines: 'flux' (UDP multicast) or 'banc' (cloud/TCP).",
    },
    "common.banc_location": {
        "kind": "enum",
        "choices": ("none", "local", "remote"),
        "help": "Where ApexBOSBanc runs relative to this host ('none', 'local', or 'remote').",
    },
    "common.ip_version": {
        "kind": "enum",
        "choices": ("ipv4", "ipv6"),
        "help": "Preferred IP protocol family ('ipv4' or 'ipv6') detected for network endpoints.",
    },
    "common.banc.enabled": {
        "kind": "bool",
        "help": "Enable or disable Banc cloud telemetry client/forwarding globally.",
    },
    "common.banc.host": {
        "kind": "host",
        "allow_none": True,
        "help": "Hostname or IPv4/IPv6 address of the ApexBOSBanc server (or 'none' when disabled).",
    },
    "common.banc.port": {
        "kind": "port",
        "help": "TCP port used by ApexBOSBanc data stream (default 23009).",
    },
    "common.banc.ui_port": {
        "kind": "port",
        "help": "TCP port for the Banc status web UI (default 23010).",
    },
    "common.banc.auth_secret": {
        "kind": "str",
        "help": "Shared secret used to authenticate nodes connecting to Banc.",
    },
    "common.banc.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet symmetric encryption key (44-char base64url) or blank for no Banc encryption.",
    },
    "common.banc.identity": {
        "kind": "str",
        "non_empty": True,
        "help": "Unique node identifier reported to Banc (must be non-empty).",
    },
    "common.banc.banc_initial_history_sec": {
        "kind": "int",
        "min": 0,
        "max": 86400,
        "help": "Seconds of buffered history requested from Banc on initial connection (0-86400).",
    },
    "common.multicast.flux_group": {
        "kind": "mcast_ip",
        "help": "UDP multicast group shared between Flux relay and Dispatcher Engine (e.g. 239.1.1.1).",
    },
    "common.multicast.flux_port": {
        "kind": "port",
        "help": "UDP multicast port for Flux -> Engine packet relay (default 23003).",
    },
    "common.multicast.engine_group": {
        "kind": "mcast_ip",
        "help": "UDP multicast group used by Engine to broadcast state to Viewers (e.g. 224.1.1.1).",
    },
    "common.multicast.engine_port": {
        "kind": "port",
        "help": "UDP multicast port for Engine -> Viewer state updates (default 5007).",
    },
    "common.multicast.interface": {
        "kind": "ip",
        "help": "Local interface IP to bind multicast sockets on ('0.0.0.0' for system default).",
    },
    "common.emp.enabled": {
        "kind": "bool",
        "help": "Global toggle for EMP bulletin/diagnostic monitoring and panel visibility.",
    },
    "common.privacy.blur_gps": {
        "kind": "bool",
        "help": "Blur reported GPS / SDR reception coordinates for station location privacy.",
    },
    "grabber.chans": {
        "kind": "chans_str",
        "help": (
            "Single canonical PTC channel list with lock flags (e.g. '77, 81., 101l, 102'). "
            "Append '.' or 'l' after a channel to lock it."
        ),
    },
    "grabber.process_count": {**AUTO_GENERATED_SPECS["grabber.process_count"], "read_only": True},
    "grabber.ports": {
        "kind": "int_list",
        "min": 1024,
        "max": 65535,
        "help": "JSON list of Grabber ZMQ PUB ports (e.g. [18077, 18081]); drives process_count, base_zmq_port & processes.",
    },
    "grabber.base_zmq_port": {**AUTO_GENERATED_SPECS["grabber.base_zmq_port"], "read_only": True},
    "grabber.sample_rate": {
        "kind": "int",
        "min": 225001,
        "max": 20000000,
        "help": "SDR sample rate in Hz (e.g. 2048000 or 2304000).",
    },
    "grabber.gain": {
        "kind": "gain",
        "help": "SDR tuner gain in dB (e.g. '20.7', '0') or 'auto' for AGC.",
    },
    "grabber.ppm": {
        "kind": "int",
        "min": -500,
        "max": 500,
        "help": "Crystal oscillator frequency correction in PPM (-500 to +500).",
    },
    "grabber.auto_tune": {
        "kind": "bool",
        "help": "Enable automatic frequency/PPM/gain tracking while Grabber runs.",
    },
    "grabber.bias_tee": {
        "kind": "int",
        "min": 0,
        "max": 1,
        "help": "Enable RTL-SDR Bias-T LNA power (1 = ON, 0 = OFF).",
    },
    "grabber.device": {
        "kind": "int",
        "min": 0,
        "max": 64,
        "help": "RTL-SDR / SDR USB device index for 220 MHz Grabber (default 0).",
    },
    "grabber.sdr_mode": {
        "kind": "enum",
        "choices": ("auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"),
        "help": "SDR acquisition backend ('auto', 'pipe', 'tcp', 'rtlsdr', 'rsptcp', 'soapy', 'stdin').",
    },
    "grabber.rtl_sdr_bin": {
        "kind": "nullable_str",
        "help": "Optional explicit path to rtl_sdr executable (null for auto-discovery).",
    },
    "grabber.rtl_tcp_bin": {
        "kind": "nullable_str",
        "help": "Optional explicit path to rtl_tcp executable (null for auto-discovery).",
    },
    "grabber.rsp_tcp_bin": {
        "kind": "nullable_str",
        "help": "Optional explicit path to SDRplay rsp_tcp executable (null for auto-discovery).",
    },
    "grabber.rsp_extended": {
        "kind": "bool",
        "help": "Enable 14/16-bit CS16 extended mode when connected to rsp_tcp.",
    },
    "grabber.soapy_args": {
        "kind": "nullable_str",
        "help": "Optional SoapySDR device args string (e.g. 'driver=sdrplay') or null.",
    },
    "grabber.rtlsdr_dll_dir": {
        "kind": "nullable_str",
        "help": "Optional folder containing librtlsdr / rtlsdr.dll on Windows (or null).",
    },
    "grabber.rtl_tcp_host": {
        "kind": "host",
        "help": "Host address for rtl_tcp / rsp_tcp server connection (default 127.0.0.1).",
    },
    "grabber.rtl_tcp_port": {
        "kind": "port",
        "help": "TCP port for rtl_tcp / rsp_tcp connection (default 1234).",
    },
    "grabber.dedup_ttl": {
        "kind": "float",
        "min": 0.0,
        "max": 60.0,
        "help": "Grabber packet deduplication window in seconds (0.0-60.0).",
    },
    "grabber.filter_ctrl": {
        "kind": "bool",
        "help": "Filter control-channel housekeeping frames inside Grabber.",
    },
    "grabber.processes": {**AUTO_GENERATED_SPECS["grabber.processes"], "read_only": True},
    "latch.chans": {
        "kind": "str",
        "non_empty": True,
        "help": "ATCS 900 MHz channels for ApexBOSLatch (e.g. 'BCP1,BCP2,BCP3,BCP4,BCP5,BCP6').",
    },
    "fred.chans": {
        "kind": "str",
        "non_empty": True,
        "help": "EOT/HOT/DPU/RLC 450 MHz channels for ApexBOSFred (e.g. 'EOT,DPU3,DPU4').",
    },
    "vox.chans": {
        "kind": "str",
        "non_empty": True,
        "help": "AAR 160 MHz VHF voice/DTMF channels for ApexBOSVox (e.g. '14,22,28,36,42,50,58,66,72,84').",
    },
    "flux.sources": {
        "kind": "endpoints",
        "help": "Comma-separated or JSON list of ZMQ host:port Grabber sources read by Flux.",
    },
    "flux.command_port": {
        "kind": "port",
        "help": "ZMQ REP control port exposed by ApexBOSFlux (default 56781).",
    },
    "flux.burst_max_packets": {
        "kind": "int",
        "min": 1,
        "max": 100000,
        "help": "Maximum packets queued/relayed per Flux cloud upload burst.",
    },
    "flux.burst_interval_sec": {
        "kind": "int",
        "min": 1,
        "max": 86400,
        "help": "Interval in seconds between periodic Flux cloud burst flushes.",
    },
    "flux.multicast_group": {
        "kind": "mcast_ip",
        "help": "UDP multicast group on which Flux publishes packets to local Dispatcher Engines.",
    },
    "flux.multicast_port": {
        "kind": "port",
        "help": "UDP multicast port on which Flux publishes packets (default 23003).",
    },
    "flux.cloud_server": {
        "kind": "host",
        "allow_none": True,
        "help": "Remote Banc server hostname/IP for Flux uplink, or 'None' in local mode.",
    },
    "flux.cloud_port": {
        "kind": "port",
        "allow_zero": True,
        "help": "TCP port of remote Banc server for Flux uplink (0 when local/disabled).",
    },
    "flux.auth_secret": {
        "kind": "str",
        "help": "Authentication secret sent by Flux to Banc.",
    },
    "flux.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet encryption key used by Flux for Banc uplink.",
    },
    "engine.default_layout": {
        "kind": "str",
        "non_empty": True,
        "help": "Default track layout JSON loaded by Dispatcher Engine (e.g. 'layouts/arrow_layout.json').",
    },
    "engine.layout_port": {
        "kind": "port",
        "help": "TCP port on which Engine serves layout JSON to Viewers (default 5008).",
    },
    "engine.mcast_group": {
        "kind": "mcast_ip",
        "help": "UDP multicast group on which Engine broadcasts display state to Viewers (e.g. 224.1.1.1).",
    },
    "engine.mcast_port": {
        "kind": "port",
        "help": "UDP multicast port for Engine -> Viewer display state broadcast (default 5007).",
    },
    "engine.dedup_ttl": {
        "kind": "float",
        "min": 0.0,
        "max": 60.0,
        "help": "Engine duplicate packet suppression window in seconds.",
    },
    "engine.time_scale": {
        "kind": "float",
        "min": 0.1,
        "max": 86400.0,
        "help": "Simulation / replay time multiplier used by Engine.",
    },
    "engine.inferred_timeout_sec": {
        "kind": "float",
        "min": 1.0,
        "max": 86400.0,
        "help": "Seconds before unrefreshed inferred occupancy clears.",
    },
    "engine.train_logic_interval_sec": {
        "kind": "float",
        "min": 0.1,
        "max": 300.0,
        "help": "Interval in seconds between Dispatcher Engine train-tracking updates.",
    },
    "engine.enable_why": {
        "kind": "bool",
        "help": "Enable train-inference 'Why?' diagnostic tracking and broadcast payload (default: false).",
    },
    "engine.emp_tracking_enabled": {
        "kind": "bool",
        "help": "Enable EMP message tracking and panel telemetry in Engine.",
    },
    "engine.emp_track_only_configured_ids": {
        "kind": "bool",
        "help": "When True, only track EMP message IDs explicitly listed in emp_tracked_message_ids.",
    },
    "engine.emp_fade_timeout_sec": {
        "kind": "float",
        "min": 1.0,
        "max": 86400.0,
        "help": "Seconds before non-pinned EMP messages begin fading.",
    },
    "engine.emp_expire_timeout_sec": {
        "kind": "float",
        "min": 1.0,
        "max": 604800.0,
        "help": "Seconds before non-pinned EMP messages expire from the panel.",
    },
    "engine.emp_tracked_message_ids": {
        "kind": "str",
        "non_empty": True,
        "help": "'*' for all EMP message IDs or comma-separated ID list (e.g. '1030,1071,2070').",
    },
    "engine.emp_red_alert_msg_ids": {
        "kind": "str_list",
        "help": "JSON list of EMP IDs highlighted in red & pinned until user deletes them.",
    },
    "engine.emp_cyan_msg_ids": {
        "kind": "str_list",
        "help": "JSON list of EMP IDs highlighted in cyan & pinned until user deletes them.",
    },
    "engine.emp_blue_alert_msg_ids": {
        "kind": "str_list",
        "help": "JSON list of EMP IDs highlighted in blue & pinned until user deletes them.",
    },
    "engine.special_locos_file": {
        "kind": "str",
        "non_empty": True,
        "help": "Path to JSON watchlist of special locomotives to track across CTC, Radio, EMP, DPU, and EOT.",
    },
    "engine.special_locos_track_in_boards": {
        "kind": "bool",
        "help": "Track/highlight special locos in Train Board / EMP Panel even if no Special Locos Panel is in the layout.",
    },
    "engine.special_locos_max_packets": {
        "kind": "int",
        "min": 0,
        "max": 50000,
        "help": "Max packet sightings retained per special locomotive (0 = unlimited by count; bound by retention time only).",
    },
    "engine.special_locos_max_locations": {
        "kind": "int",
        "min": 5,
        "max": 200,
        "help": "Max recent location breadcrumbs retained per special locomotive (oldest dropped first).",
    },
    "engine.special_locos_history_retention_sec": {
        "kind": "float",
        "min": 30.0,
        "max": 604800.0,
        "help": "Seconds before older special locomotive packet/location history entries expire (default 10800 = 3 hours; 0=disable age pruning).",
    },
    "engine.parsers": {
        "kind": "str_list",
        "help": "Ordered JSON array of packet decoder rule filenames loaded by Engine.",
    },
    "engine.connections.mcast_group": {
        "kind": "mcast_ip",
        "help": "Flux multicast group that Engine listens on for incoming telemetry.",
    },
    "engine.connections.mcast_port": {
        "kind": "port",
        "help": "Flux multicast UDP port that Engine listens on.",
    },
    "engine.connections.banc_host": {
        "kind": "host",
        "allow_none": True,
        "help": "Banc server host used by Engine (or 'none' when using local Flux).",
    },
    "engine.connections.banc_port": {
        "kind": "port_or_none",
        "help": "Banc TCP port used by Engine (or 'none' when local/disabled).",
    },
    "engine.connections.auth_secret": {
        "kind": "str",
        "help": "Authentication secret used by Engine when connecting to Banc.",
    },
    "engine.connections.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet encryption key used by Engine when decoding Banc traffic.",
    },
    "engine.connections.identity": {
        "kind": "str",
        "non_empty": True,
        "help": "Node identity sent by Engine to Banc.",
    },
    "engine.connections.banc_initial_history_sec": {
        "kind": "int",
        "min": 0,
        "max": 86400,
        "help": "Seconds of initial Banc history fetched by Engine at startup.",
    },
    "viewer.default_layout": {
        "kind": "str",
        "non_empty": True,
        "help": "Default fallback layout JSON used by ApexBOS Viewer.",
    },
    "viewer.engine_host": {
        "kind": "host",
        "help": "Hostname or IP of the Dispatcher Engine serving layout definitions.",
    },
    "viewer.engine_port": {
        "kind": "port",
        "help": "TCP layout server port on Dispatcher Engine (default 5008).",
    },
    "viewer.mcast_group": {
        "kind": "mcast_ip",
        "help": "UDP multicast group Viewer subscribes to for Engine state updates.",
    },
    "viewer.mcast_port": {
        "kind": "port",
        "help": "UDP multicast port Viewer listens on (default 5007).",
    },
    "viewer.stale_timeout": {
        "kind": "float",
        "min": 1.0,
        "max": 86400.0,
        "help": "Seconds without Engine heartbeat before Viewer marks telemetry stale.",
    },
    "viewer.banc_host": {
        "kind": "host",
        "allow_none": True,
        "help": "Banc server hostname/IP used by Viewer if Banc integration is enabled.",
    },
    "viewer.banc_port": {
        "kind": "port_or_none",
        "help": "Banc TCP port used by Viewer (or 'none').",
    },
    "viewer.auth_secret": {
        "kind": "str",
        "help": "Banc authentication secret used by Viewer.",
    },
    "viewer.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet encryption key used by Viewer.",
    },
    "viewer.identity": {
        "kind": "str",
        "non_empty": True,
        "help": "Node identity string used by Viewer.",
    },
    "viewer.window_mode": {
        "kind": "enum",
        "choices": ("maximized", "suggested", "last"),
        "help": "Startup window state for Viewer: 'maximized' (default), 'suggested' (built-in default size), or 'last' (restore last size, position & maximized state).",
    },
    "viewer.enable_why": {
        "kind": "bool",
        "help": "Show 'Why?(I)' train-inference overlay, audit drawer, and tooltip diagnostics (default: false).",
    },
    "creator.db_path": {
        "kind": "str",
        "non_empty": True,
        "help": "Path to SQLite WIU/database file used by ApexBOSCreator.",
    },
    "creator.default_layout": {
        "kind": "str",
        "non_empty": True,
        "help": "Default layout JSON opened/saved in ApexBOSCreator.",
    },
    "creator.window_mode": {
        "kind": "enum",
        "choices": ("maximized", "suggested", "last"),
        "help": "Startup window state for Creator: 'maximized' (default), 'suggested' (built-in default size), or 'last' (restore last size, position & maximized state).",
    },
    "chroma.window_mode": {
        "kind": "enum",
        "choices": ("maximized", "suggested", "last"),
        "help": "Startup window state for ApexBOSChroma: 'maximized' (default), 'suggested' (built-in default size), or 'last' (restore last size, position & maximized state).",
    },
    "creator.banc_host": {
        "kind": "host",
        "allow_none": True,
        "help": "Banc server hostname/IP queried by Creator for discovered WIUs.",
    },
    "creator.banc_port": {
        "kind": "port_or_none",
        "help": "Banc TCP port queried by Creator (or 'none').",
    },
    "creator.auth_secret": {
        "kind": "str",
        "help": "Banc authentication secret used by Creator.",
    },
    "creator.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet encryption key used by Creator.",
    },
    "creator.identity": {
        "kind": "str",
        "non_empty": True,
        "help": "Node identity reported by Creator when querying Banc.",
    },
    "banc.port": {
        "kind": "port",
        "help": "TCP listen port for ApexBOSBanc relay server (default 23009).",
    },
    "banc.ui_port": {
        "kind": "port",
        "help": "TCP listen port for ApexBOSBanc web UI / API (default 23010).",
    },
    "banc.auth_secret": {
        "kind": "str",
        "help": "Authentication secret required by ApexBOSBanc clients.",
    },
    "banc.encryption_key": {
        "kind": "fernet_key",
        "help": "Fernet encryption key used by ApexBOSBanc.",
    },
    "banc.whitelist_file": {
        "kind": "str",
        "non_empty": True,
        "help": "Path to node identity whitelist file read by ApexBOSBanc.",
    },
    "banc.db_path": {
        "kind": "str",
        "non_empty": True,
        "help": "SQLite history database file path used by ApexBOSBanc.",
    },
    "banc.db_retention_sec": {
        "kind": "int",
        "min": 60,
        "max": 31536000,
        "help": "Packet history retention period in Banc SQLite database (seconds).",
    },
    "banc.stats_interval_sec": {
        "kind": "int",
        "min": 5,
        "max": 86400,
        "help": "Seconds between Banc traffic statistics summaries.",
    },
    "banc.bind_host": {
        "kind": "ip",
        "allow_auto": True,
        "help": "Local interface IP for ApexBOSBanc server sockets ('auto', '0.0.0.0', or '::').",
    },
    "banc.mirrors": {
        "kind": "json_list",
        "help": "JSON list of upstream Banc mirror endpoints/dictionaries.",
    },
    "spy.connect_endpoints": {
        "kind": "endpoints",
        "help": "Comma-separated or JSON list of ZMQ host:port streams inspected by ApexBOSSpy.",
    },
    "spy.dvr_size": {
        "kind": "int",
        "min": 10,
        "max": 1000000,
        "help": "Packet scrollback buffer capacity in ApexBOSSpy.",
    },
    "spy.filter_channel": {
        "kind": "str",
        "help": "Optional initial channel filter string in ApexBOSSpy (blank for all channels).",
    },
    "spy.rules": {
        "kind": "str_list",
        "help": "JSON list of rule filenames loaded by ApexBOSSpy.",
    },
    "packfig.default_rules": {
        "kind": "str",
        "non_empty": True,
        "help": "Default signals JSON ruleset loaded by PackFIG.",
    },
}

SUFFIX_SPECS: Tuple[Tuple[str, Dict[str, Any]], ...] = (
    (".enabled", {"kind": "bool", "help": "Enable or disable this subsystem module."}),
    (".device", {"kind": "int", "min": 0, "max": 64, "help": "USB SDR device index (0 = first dongle)."}),
    (".zmq_port", {"kind": "port", "help": "ZMQ PUB port broadcasting decoded packets from this demodulator."}),
    (".chroma_port", {"kind": "port", "help": "ZMQ XPUB waterfall IQ tap port for ApexBOSChroma."}),
    (".ctrl_port", {"kind": "port", "help": "ZMQ REP RPC control port for ApexBOSChroma."}),
    (".gain", {"kind": "gain", "help": "Tuner gain in dB (e.g. '28.0', '0') or 'auto' for AGC."}),
    (".ppm", {"kind": "int", "min": -500, "max": 500, "help": "Crystal oscillator correction in PPM."}),
    (".bias_tee", {"kind": "int", "min": 0, "max": 1, "help": "Bias-T 4.5V power toggle (1 = ON, 0 = OFF)."}),
    (".sdr_mode", {
        "kind": "enum",
        "choices": ("auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"),
        "help": "SDR input mode ('auto', 'pipe', 'tcp', 'rtlsdr', 'rsptcp', 'soapy', 'stdin').",
    }),
    (".region_lat", {"kind": "float", "min": -85.0, "max": 85.0, "help": "Blurred SDR coverage center latitude (-85 to +85)."}),
    (".region_lon", {"kind": "float", "min": -180.0, "max": 180.0, "help": "Blurred SDR coverage center longitude (-180 to +180)."}),
    (".region_radius_mi", {"kind": "float", "min": 0.5, "max": 250.0, "help": "Approximate SDR RF reception radius in miles."}),
    (".banc_enabled", {"kind": "bool", "help": "Enable Banc client connection for this module."}),
    (".banc_ui_port", {"kind": "port", "help": "Banc web UI HTTP port used by this module."}),
    (".blur_gps", {"kind": "bool", "help": "Enable privacy blurring on coordinates emitted by this module."}),
    (".emp_enabled", {"kind": "bool", "help": "Enable EMP alert tracking/rendering in this module."}),
)


def resolve_field_spec(path: str, value: Any) -> Dict[str, Any]:
    """Resolves exact validation spec & context help text for any config key path."""
    if path in FIELD_TYPE_SPECS:
        return dict(FIELD_TYPE_SPECS[path])
    for suffix, spec in SUFFIX_SPECS:
        if path.endswith(suffix):
            return dict(spec)
    if isinstance(value, bool):
        return {"kind": "bool", "help": f"Boolean setting for '{path}' (true or false)."}
    if isinstance(value, int):
        return {"kind": "int", "help": f"Integer setting for '{path}'."}
    if isinstance(value, float):
        return {"kind": "float", "help": f"Floating-point setting for '{path}'."}
    if isinstance(value, list):
        return {"kind": "json_list", "help": f"JSON array value for '{path}'."}
    if value is None:
        return {"kind": "nullable_str", "help": f"Optional string setting for '{path}' (or 'null')."}
    return {"kind": "str", "help": f"String setting for '{path}'."}


def get_dependent_paths(path: str) -> Tuple[List[str], List[str]]:
    """
    Returns (ordered_partner_paths, group_notes) for every dependency group
    that contains `path`, excluding `path` itself.
    """
    seen: Set[str] = set()
    partners: List[str] = []
    notes: List[str] = []
    for _gid, title, members, note in DEPENDENCY_GROUPS:
        if path in members:
            notes.append(f"{title}: {note}")
            for m in members:
                if m != path and m not in seen:
                    seen.add(m)
                    partners.append(m)
    return partners, notes


def format_value_for_editor(value: Any, kind: str) -> str:
    """Serializes a Python config value into an editable single-line string."""
    if kind == "bool":
        return "true" if bool(value) else "false"
    if kind in ("int_list", "str_list", "json_list"):
        return json.dumps(value if isinstance(value, list) else [])
    if kind == "nullable_str":
        return "null" if value is None else str(value)
    if value is None:
        return "null" if kind in ("port_or_none",) else ""
    if kind == "endpoints" and isinstance(value, list):
        return ", ".join(str(x) for x in value)
    return str(value)


def _is_valid_host(host_str: str) -> bool:
    s = host_str.strip()
    if not s or any(ch.isspace() for ch in s):
        return False
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        pass
    if len(s) > 253:
        return False
    labels = s.split(".")
    for lbl in labels:
        if not lbl or len(lbl) > 63:
            return False
        if lbl.startswith("-") or lbl.endswith("-"):
            return False
        if not all(c.isalnum() or c == "-" for c in lbl):
            return False
    return True


def _validate_endpoint_token(tok: str) -> Optional[str]:
    s = tok.strip()
    if not s:
        return "Empty endpoint token"
    if "://" in s:
        s = s.split("://", 1)[1]
    host = ""
    port_s = ""
    if s.startswith("["):
        end_br = s.find("]")
        if end_br < 0 or end_br + 1 >= len(s) or s[end_br + 1] != ":":
            return f"Invalid IPv6 endpoint '{tok}' (expected [host]:port)"
        host = s[1:end_br]
        port_s = s[end_br + 2:]
    else:
        if ":" not in s:
            return f"Endpoint '{tok}' must include :port"
        host, port_s = s.rsplit(":", 1)
    if not _is_valid_host(host):
        return f"Invalid host '{host}' in endpoint '{tok}'"
    try:
        p = int(port_s)
    except ValueError:
        return f"Invalid port '{port_s}' in endpoint '{tok}'"
    if not (1 <= p <= 65535):
        return f"Port {p} out of range (1-65535) in '{tok}'"
    return None


def parse_and_validate(text: str, spec: Dict[str, Any]) -> Tuple[bool, Any, str]:
    """
    Validates raw edited text against `spec`.
    Returns (is_valid, parsed_python_value, error_message).
    """
    kind = str(spec.get("kind", "str"))
    raw = text.strip()

    if kind == "bool":
        low = raw.lower()
        if low in ("true", "1", "yes", "on", "y"):
            return True, True, ""
        if low in ("false", "0", "no", "off", "n"):
            return True, False, ""
        return False, None, "Must be boolean: true/false (or 1/0, yes/no)"

    if kind == "int":
        if not raw:
            return False, None, "Integer value cannot be empty"
        try:
            val = int(raw)
        except ValueError:
            return False, None, f"Invalid integer: '{raw}'"
        if "min" in spec and val < int(spec["min"]):
            return False, None, f"Value {val} < minimum {spec['min']}"
        if "max" in spec and val > int(spec["max"]):
            return False, None, f"Value {val} > maximum {spec['max']}"
        return True, val, ""

    if kind == "float":
        if not raw:
            return False, None, "Number cannot be empty"
        try:
            val = float(raw)
        except ValueError:
            return False, None, f"Invalid number: '{raw}'"
        if "min" in spec and val < float(spec["min"]):
            return False, None, f"Value {val} < minimum {spec['min']}"
        if "max" in spec and val > float(spec["max"]):
            return False, None, f"Value {val} > maximum {spec['max']}"
        return True, val, ""

    if kind == "port":
        if not raw:
            return False, None, "Port cannot be empty"
        try:
            val = int(raw)
        except ValueError:
            return False, None, f"Port must be an integer: '{raw}'"
        if spec.get("allow_zero") and val == 0:
            return True, 0, ""
        if not (1 <= val <= 65535):
            return False, None, f"Port {val} out of valid range (1-65535)"
        return True, val, ""

    if kind == "port_or_none":
        if raw.lower() in ("none", "null", ""):
            return True, "none", ""
        try:
            val = int(raw)
        except ValueError:
            return False, None, f"Must be 'none' or integer port 1-65535 (got '{raw}')"
        if not (1 <= val <= 65535):
            return False, None, f"Port {val} out of range (1-65535)"
        return True, val, ""

    if kind == "ip":
        if spec.get("allow_auto") and raw.lower() == "auto":
            return True, "auto", ""
        try:
            ipaddress.ip_address(raw)
            return True, raw, ""
        except ValueError:
            return False, None, f"Invalid IPv4/IPv6 address: '{raw}'"

    if kind == "mcast_ip":
        if raw.lower() in ("none", "null"):
            return False, None, "Multicast group must be a valid IPv4/IPv6 multicast address"
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return False, None, f"Invalid IP address: '{raw}'"
        if not addr.is_multicast:
            return False, None, f"{raw} is not a multicast address (e.g. 224.0.0.0-239.255.255.255 or ff00::/8)"
        return True, raw, ""

    if kind == "host":
        if spec.get("allow_none") and raw.lower() in ("none", "null"):
            return True, ("None" if raw == "None" else raw.lower()), ""
        if not _is_valid_host(raw):
            return False, None, f"Invalid hostname or IP address: '{raw}'"
        return True, raw, ""

    if kind == "enum":
        choices = tuple(spec.get("choices") or ())
        low = raw.lower()
        if low in choices:
            return True, low, ""
        return False, None, f"Must be one of: {', '.join(choices)}"

    if kind == "gain":
        if raw.lower() == "auto":
            return True, "auto", ""
        try:
            g = float(raw)
        except ValueError:
            return False, None, "Gain must be 'auto' or numeric dB (0-60)"
        if not (0.0 <= g <= 60.0):
            return False, None, f"Gain {g} out of typical SDR range (0-60 dB)"
        return True, raw, ""

    if kind == "fernet_key":
        if not raw:
            return True, "", ""
        if not config_loader.is_valid_encryption_key(raw):
            return False, None, "Invalid Fernet key (must be 44-char base64url AES-256 key, or blank)"
        return True, raw, ""

    if kind == "chans_str":
        if not raw:
            return False, None, "Channel list cannot be empty"
        _, clean_ch, _ = config_loader.parse_channels_with_locks(raw)
        if not clean_ch:
            return False, None, "No valid ITC channels parsed (range 77-172, e.g. '77, 81., 101')"
        return True, text.strip(), ""

    if kind == "endpoints":
        if not raw or raw.lower() in ("none", "null"):
            return True, "", ""
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not parts:
            return False, None, "Provide host:port entries separated by commas"
        for part in parts:
            err = _validate_endpoint_token(part)
            if err:
                return False, None, err
        return True, ", ".join(parts), ""

    if kind in ("int_list", "str_list", "json_list"):
        try:
            parsed = json.loads(text)
        except Exception as exc:
            return False, None, f"Invalid JSON array syntax: {exc}"
        if not isinstance(parsed, list):
            return False, None, "Expected JSON array [...]"
        if kind == "int_list":
            out_ints: List[int] = []
            for item in parsed:
                if isinstance(item, bool) or not isinstance(item, int):
                    return False, None, f"All items must be integers (found {item!r})"
                if "min" in spec and item < int(spec["min"]):
                    return False, None, f"Item {item} < minimum {spec['min']}"
                if "max" in spec and item > int(spec["max"]):
                    return False, None, f"Item {item} > maximum {spec['max']}"
                out_ints.append(item)
            return True, out_ints, ""
        if kind == "str_list":
            for item in parsed:
                if not isinstance(item, str) or not item.strip():
                    return False, None, f"All items must be non-empty strings (found {item!r})"
            return True, parsed, ""
        return True, parsed, ""

    if kind == "nullable_str":
        if raw.lower() in ("null", "none", ""):
            return True, None, ""
        return True, text, ""

    # Default string
    if spec.get("non_empty") and not raw:
        return False, None, "Value cannot be empty"
    return True, text, ""


def build_dependency_gutter(
    display_items: List[Tuple[str, str, Optional[int]]],
    fields: List[Any],
    selected_field_idx: Optional[int],
    scroll_top: int,
    visible_rows: int,
) -> Tuple[List[Tuple[str, str]], bool, bool]:
    """
    Computes a 3-character left-margin connector gutter for every row visible in
    `display_items[scroll_top : scroll_top + visible_rows]`.

    Returns (gutter_entries, has_above_link, has_below_link) where each entry is
    `(chars_3col, style)` with `style` in {"active", "linked", "line", "none"}.
    """
    win_end = min(len(display_items), scroll_top + max(1, visible_rows))
    win_items = display_items[scroll_top:win_end]
    empty = [("   ", "none") for _ in win_items]

    if selected_field_idx is None or not (0 <= selected_field_idx < len(fields)):
        return empty, False, False

    sel_path = fields[selected_field_idx].path
    partners, _ = get_dependent_paths(sel_path)
    if not partners:
        return empty, False, False

    partner_set = set(partners)
    sel_disp_idx: Optional[int] = None
    linked_disp_indices: List[int] = []

    for d_idx, (kind, _sec, f_idx) in enumerate(display_items):
        if kind != "FIELD" or f_idx is None:
            continue
        p = fields[f_idx].path
        if f_idx == selected_field_idx:
            sel_disp_idx = d_idx
        elif p in partner_set:
            linked_disp_indices.append(d_idx)

    if sel_disp_idx is None or not linked_disp_indices:
        return empty, False, False

    all_nodes = sorted(set([sel_disp_idx] + linked_disp_indices))
    top_node = all_nodes[0]
    bot_node = all_nodes[-1]
    node_set = set(all_nodes)
    has_above = top_node < scroll_top
    has_below = bot_node >= win_end

    result: List[Tuple[str, str]] = []
    for off, (kind, _sec, _f_idx) in enumerate(win_items):
        d_idx = scroll_top + off
        if d_idx < top_node or d_idx > bot_node:
            result.append(("   ", "none"))
            continue

        is_sel = (d_idx == sel_disp_idx)
        is_node = (d_idx in node_set)

        if not is_node:
            # Span trunk passing across unrelated rows/headers between coupled items
            if off == 0 and has_above:
                result.append(("^| ", "line"))
            elif off == len(win_items) - 1 and has_below:
                result.append(("v| ", "line"))
            else:
                result.append((" | ", "line"))
            continue

        # Node row: choose top, middle, or bottom elbow
        if d_idx == top_node and not has_above:
            prefix = " ,-" if len(all_nodes) > 1 else " --"
        elif d_idx == bot_node and not has_below:
            prefix = " '-"
        else:
            prefix = " |-"

        if is_sel:
            # Make active connector distinct
            ch_end = "*" if prefix.endswith("-") else "-"
            result.append((prefix[:2] + ch_end, "active"))
        else:
            result.append((prefix[:2] + ">", "linked"))

    return result, has_above, has_below


# ---------------------------------------------------------------------------
# FieldRow & ConfigEditorModel
# ---------------------------------------------------------------------------

class FieldRow:
    """Represents one flattened leaf parameter inside config.json."""

    def __init__(self, path: str, section: str, label: str, value: Any, spec: Dict[str, Any]):
        self.path = path
        self.section = section
        self.label = label
        self.spec = spec
        self.kind = str(spec.get("kind", "str"))
        self.read_only = bool(spec.get("read_only", False))
        self.auto_source = str(spec.get("sources", ""))
        self.orig_value = copy.deepcopy(value)
        self.value = copy.deepcopy(value)
        self.text = format_value_for_editor(value, self.kind)
        self.orig_text = self.text
        self.cursor = len(self.text)
        self.valid = True
        self.error = ""
        self.validate_now()

    def validate_now(self) -> bool:
        ok, parsed, err = parse_and_validate(self.text, self.spec)
        self.valid = ok
        self.error = err
        if ok:
            self.value = parsed
        return ok

    @property
    def modified(self) -> bool:
        if self.text != self.orig_text:
            return True
        if self.valid and self.value != self.orig_value:
            return True
        return False


class ConfigEditorModel:
    """Stateful model backing the two-mode TUI config editor & unit tests."""

    def __init__(self, config_path: Optional[str] = None):
        self.config_path = config_path or config_loader.CONFIG_FILENAME
        self.raw_data: Dict[str, Any] = {}
        self.fields: List[FieldRow] = []
        self.visible_indices: List[int] = []
        self.selected_vis_pos: int = 0
        self.filter_text: str = ""
        self.insert_mode: bool = True
        self.mode: str = "VIEW"  # "VIEW" (default) | "EDIT"
        self._edit_start_text: Optional[str] = None
        self.status_msg: str = "VIEW mode: press 'e'/'i' to edit, 's' to save, 'q' to quit."
        self.last_dependency_warning: str = ""
        self.dep_attention_paths: Set[str] = set()
        self._load_internal()

    @staticmethod
    def _section_sort_key(sec_name: str) -> Tuple[int, str]:
        try:
            return SECTION_ORDER.index(sec_name), sec_name
        except ValueError:
            return len(SECTION_ORDER) + 1, sec_name

    def _flatten_into_fields(self, data: Dict[str, Any], orig_ref: Optional[Dict[str, Any]] = None) -> List[FieldRow]:
        collected: List[Tuple[str, str, str, Any]] = []

        def _walk(node: Any, prefix: str):
            if isinstance(node, dict):
                for k, v in node.items():
                    nxt = f"{prefix}.{k}" if prefix else str(k)
                    if isinstance(v, dict):
                        _walk(v, nxt)
                    else:
                        if "." in nxt:
                            parts = nxt.split(".")
                            if len(parts) >= 3 and f"{parts[0]}.{parts[1]}" in SECTION_TITLES:
                                sec = f"{parts[0]}.{parts[1]}"
                                lbl = ".".join(parts[2:])
                            else:
                                sec = parts[0]
                                lbl = ".".join(parts[1:])
                        else:
                            sec = "__meta__"
                            lbl = nxt
                        collected.append((sec, lbl, nxt, v))

        _walk(data, "")
        collected.sort(key=lambda item: (self._section_sort_key(item[0])[0], item[0], item[1]))

        rows: List[FieldRow] = []
        for sec, lbl, path, val in collected:
            spec = resolve_field_spec(path, val)
            row = FieldRow(path=path, section=sec, label=lbl, value=val, spec=spec)
            if orig_ref is not None:
                found, oval = self._lookup_path(orig_ref, path)
                if found:
                    row.orig_value = copy.deepcopy(oval)
                    row.orig_text = format_value_for_editor(oval, row.kind)
            elif row.valid:
                row.orig_value = copy.deepcopy(row.value)
                row.orig_text = row.text
            rows.append(row)
        return rows

    @staticmethod
    def _lookup_path(data: Dict[str, Any], path: str) -> Tuple[bool, Any]:
        cur: Any = data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return False, None
            cur = cur[part]
        return True, cur

    def _load_internal(self):
        if os.path.isfile(self.config_path):
            with open(self.config_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError(f"Root JSON in '{self.config_path}' must be an object")
            self.raw_data = config_loader.normalize_unified_config(copy.deepcopy(loaded))
        else:
            self.raw_data = config_loader.normalize_unified_config(config_loader.generate_template_config())
        self.fields = self._flatten_into_fields(self.raw_data)
        self.mode = "VIEW"
        self._edit_start_text = None
        self.last_dependency_warning = ""
        self.dep_attention_paths.clear()
        self.apply_filter(self.filter_text)

    @property
    def dirty(self) -> bool:
        return any(f.modified for f in self.fields)

    def current_field(self) -> Optional[FieldRow]:
        if not self.visible_indices:
            return None
        pos = max(0, min(self.selected_vis_pos, len(self.visible_indices) - 1))
        self.selected_vis_pos = pos
        return self.fields[self.visible_indices[pos]]

    def get_field(self, path: str) -> Optional[FieldRow]:
        for f in self.fields:
            if f.path == path:
                return f
        return None

    def apply_filter(self, query: str):
        self.filter_text = query.strip()
        q_low = self.filter_text.lower()
        cur = self.current_field()
        cur_path = cur.path if cur else None
        if not q_low:
            self.visible_indices = list(range(len(self.fields)))
        else:
            self.visible_indices = [
                i for i, f in enumerate(self.fields)
                if q_low in f.path.lower()
                or q_low in str(f.spec.get("help", "")).lower()
                or q_low in f.text.lower()
            ]
        if not self.visible_indices:
            self.selected_vis_pos = 0
            return
        if cur_path:
            for pos, f_idx in enumerate(self.visible_indices):
                if self.fields[f_idx].path == cur_path:
                    self.selected_vis_pos = pos
                    return
        self.selected_vis_pos = max(0, min(self.selected_vis_pos, len(self.visible_indices) - 1))

    # --- Two-Mode State Transitions ----------------------------------------

    def enter_edit_mode(self) -> Tuple[bool, str]:
        row = self.current_field()
        if row is None:
            return False, "No field selected."
        if row.read_only:
            msg = f"'{row.path}' is auto-generated from {row.auto_source} (read-only)."
            self.status_msg = msg
            return False, msg
        self.mode = "EDIT"
        row.cursor = len(row.text)
        self._edit_start_text = row.text
        self.status_msg = f"EDIT mode: '{row.path}' (Esc or Enter to return to VIEW mode)"
        return True, self.status_msg

    def exit_edit_mode(self) -> Tuple[bool, str]:
        row = self.current_field()
        self.mode = "VIEW"
        if row is not None:
            row.validate_now()
            self.sync_derived_fields()
            if row.valid and self._edit_start_text is not None and row.text != self._edit_start_text:
                self._notify_dependents(row)
            elif not row.valid:
                self.status_msg = f"Syntax error on '{row.path}': {row.error}"
            else:
                self.dep_attention_paths.discard(row.path)
                self.status_msg = f"VIEW mode: finished '{row.path}'."
        self._edit_start_text = None
        return True, self.status_msg

    # --- Derived Auto-Generated Parameters & Dependency Warnings -----------

    def sync_derived_fields(self):
        """Recomputes auto-generated read-only fields from primary editable settings."""
        f_ports = self.get_field("grabber.ports")
        f_dev = self.get_field("grabber.device")
        f_ppm = self.get_field("grabber.ppm")
        f_gain = self.get_field("grabber.gain")
        if not f_ports or not f_ports.valid or not isinstance(f_ports.value, list):
            return

        ports_list = [int(p) for p in f_ports.value]
        dev_val = int(f_dev.value) if (f_dev and f_dev.valid) else 0
        ppm_val = int(f_ppm.value) if (f_ppm and f_ppm.valid) else 0
        gain_val = str(f_gain.value) if (f_gain and f_gain.valid) else "auto"

        updates: Dict[str, Any] = {
            "grabber.process_count": len(ports_list),
            "grabber.base_zmq_port": ports_list[0] if ports_list else 18077,
            "grabber.processes": config_loader.build_grabber_processes(
                ports_list,
                device_index=dev_val,
                ppm=ppm_val,
                gain=gain_val,
            ),
        }
        for path, new_val in updates.items():
            target = self.get_field(path)
            if target is not None:
                target.value = copy.deepcopy(new_val)
                target.text = format_value_for_editor(new_val, target.kind)
                target.cursor = len(target.text)
                target.valid = True
                target.error = ""

    def _update_dep_attention(self, row: FieldRow):
        """Updates `dep_attention_paths` so related editable parameters show a flashing red '!' for review."""
        self.dep_attention_paths.discard(row.path)
        partners, _ = get_dependent_paths(row.path)
        if row.modified:
            for p in partners:
                prow = self.get_field(p)
                if prow is not None and not prow.read_only and not prow.modified:
                    self.dep_attention_paths.add(p)

        # Prune any flagged path if none of its dependency group members remain modified
        still_flagged: Set[str] = set()
        for q_path in self.dep_attention_paths:
            q_partners, _ = get_dependent_paths(q_path)
            if any((self.get_field(m) is not None and self.get_field(m).modified) for m in q_partners):  # type: ignore[union-attr]
                still_flagged.add(q_path)
        self.dep_attention_paths = still_flagged

    def _notify_dependents(self, row: FieldRow):
        self._update_dep_attention(row)
        partners, _ = get_dependent_paths(row.path)
        if not partners:
            return
        editable_partners = []
        auto_partners = []
        for p in partners:
            prow = self.get_field(p)
            if prow is not None and prow.read_only:
                auto_partners.append(p)
            else:
                editable_partners.append(p)

        parts: List[str] = []
        if auto_partners:
            parts.append(f"auto-updated: {', '.join(auto_partners)}")
        if editable_partners:
            parts.append(f"review/update dependent(s): {', '.join(editable_partners)} (not enforced)")
        warn = f"Modified '{row.path}' -> " + "; ".join(parts)
        self.last_dependency_warning = warn
        self.status_msg = warn

    def _after_field_mutated(self, row: FieldRow, trigger_dep_warn: bool = True):
        ok = row.validate_now()
        self.sync_derived_fields()
        if ok and trigger_dep_warn:
            if row.modified:
                self._notify_dependents(row)
            else:
                self._update_dep_attention(row)

    # --- Navigation & Section Jumping --------------------------------------

    def move_selection(self, delta: int):
        if not self.visible_indices:
            return
        self.selected_vis_pos = max(0, min(len(self.visible_indices) - 1, self.selected_vis_pos + delta))
        row = self.current_field()
        if row is not None:
            row.cursor = max(0, min(row.cursor, len(row.text)))

    def jump_section(self, direction: int = 1):
        if not self.visible_indices:
            return
        cur = self.current_field()
        cur_sec = cur.section if cur else ""
        n = len(self.visible_indices)
        step = 1 if direction >= 0 else -1
        for k in range(1, n + 1):
            pos = (self.selected_vis_pos + step * k) % n
            sec = self.fields[self.visible_indices[pos]].section
            if sec != cur_sec:
                if step < 0:
                    while pos > 0 and self.fields[self.visible_indices[pos - 1]].section == sec:
                        pos -= 1
                self.selected_vis_pos = pos
                return

    # --- Line Editing Operations -------------------------------------------

    def move_cursor_left(self):
        row = self.current_field()
        if row:
            row.cursor = max(0, row.cursor - 1)

    def move_cursor_right(self):
        row = self.current_field()
        if row:
            row.cursor = min(len(row.text), row.cursor + 1)

    def move_cursor_home(self):
        row = self.current_field()
        if row:
            row.cursor = 0

    def move_cursor_end(self):
        row = self.current_field()
        if row:
            row.cursor = len(row.text)

    def insert_char(self, ch: str) -> bool:
        row = self.current_field()
        if not row or not ch:
            return False
        if row.read_only:
            self.status_msg = f"'{row.path}' is auto-generated (read-only)."
            return False
        pos = max(0, min(row.cursor, len(row.text)))
        if self.insert_mode or pos == len(row.text):
            row.text = row.text[:pos] + ch + row.text[pos:]
            row.cursor = pos + len(ch)
        else:
            row.text = row.text[:pos] + ch + row.text[pos + 1:]
            row.cursor = pos + len(ch)
        self._after_field_mutated(row, trigger_dep_warn=(self.mode != "EDIT"))
        return True

    def backspace(self) -> bool:
        row = self.current_field()
        if not row or row.read_only or row.cursor <= 0:
            if row and row.read_only:
                self.status_msg = f"'{row.path}' is auto-generated (read-only)."
            return False
        pos = row.cursor
        row.text = row.text[:pos - 1] + row.text[pos:]
        row.cursor = pos - 1
        self._after_field_mutated(row, trigger_dep_warn=(self.mode != "EDIT"))
        return True

    def delete_char(self) -> bool:
        row = self.current_field()
        if not row or row.read_only or row.cursor >= len(row.text):
            if row and row.read_only:
                self.status_msg = f"'{row.path}' is auto-generated (read-only)."
            return False
        pos = row.cursor
        row.text = row.text[:pos] + row.text[pos + 1:]
        self._after_field_mutated(row, trigger_dep_warn=(self.mode != "EDIT"))
        return True

    def clear_current_field(self) -> bool:
        row = self.current_field()
        if not row or row.read_only:
            if row and row.read_only:
                self.status_msg = f"'{row.path}' is auto-generated (read-only)."
            return False
        row.text = ""
        row.cursor = 0
        self._after_field_mutated(row, trigger_dep_warn=(self.mode != "EDIT"))
        return True

    def toggle_current_bool(self) -> bool:
        row = self.current_field()
        if not row or row.kind != "bool" or row.read_only:
            return False
        cur = bool(row.value) if row.valid else (row.text.strip().lower() in ("true", "1", "yes", "on"))
        row.text = "false" if cur else "true"
        row.cursor = len(row.text)
        self._after_field_mutated(row, trigger_dep_warn=True)
        return True

    # --- Persistence & State Recovery --------------------------------------

    def invalid_fields(self) -> List[FieldRow]:
        return [f for f in self.fields if not f.valid]

    def build_config_dict(self) -> Dict[str, Any]:
        self.sync_derived_fields()
        out = copy.deepcopy(self.raw_data)
        for row in self.fields:
            row.validate_now()
            parts = row.path.split(".")
            cur: Any = out
            for part in parts[:-1]:
                if not isinstance(cur.get(part), dict):
                    cur[part] = {}
                cur = cur[part]
            cur[parts[-1]] = copy.deepcopy(row.value)
        return config_loader.normalize_unified_config(out)

    @staticmethod
    def create_backup(target_path: str) -> Optional[str]:
        """Copies existing `target_path` to `<target_path>.bak`, overwriting any prior backup."""
        if not target_path or not os.path.isfile(target_path):
            return None
        bak_path = target_path + ".bak"
        shutil.copy2(target_path, bak_path)
        return bak_path

    def save_to(self, target_path: Optional[str] = None) -> Tuple[bool, str]:
        bad = self.invalid_fields()
        if bad:
            first = bad[0]
            msg = f"Cannot save: syntax error in '{first.path}': {first.error}"
            self.status_msg = msg
            return False, msg

        dst = target_path or self.config_path
        if not dst or not str(dst).strip():
            return False, "Target path cannot be empty."
        dst = os.path.abspath(dst)
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)

        data = self.build_config_dict()
        bak = self.create_backup(dst)
        tmp_path = dst + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, dst)

        self.config_path = dst
        self.raw_data = copy.deepcopy(data)
        for f in self.fields:
            f.orig_value = copy.deepcopy(f.value)
            f.text = format_value_for_editor(f.value, f.kind)
            f.orig_text = f.text
            f.cursor = min(f.cursor, len(f.text))
        self.last_dependency_warning = ""
        self.dep_attention_paths.clear()
        bak_note = f" (backup overwritten: {os.path.basename(bak)})" if bak else ""
        msg = f"Saved {dst}{bak_note}"
        self.status_msg = msg
        return True, msg

    def save(self) -> Tuple[bool, str]:
        return self.save_to(self.config_path)

    def save_as(self, new_path: str) -> Tuple[bool, str]:
        return self.save_to(new_path)

    def revert_pending(self) -> str:
        for f in self.fields:
            f.value = copy.deepcopy(f.orig_value)
            f.text = f.orig_text
            f.cursor = len(f.text)
            f.validate_now()
        self.sync_derived_fields()
        self.mode = "VIEW"
        self._edit_start_text = None
        self.last_dependency_warning = ""
        self.dep_attention_paths.clear()
        self.status_msg = "Reverted all pending unsaved changes."
        return self.status_msg

    def reload_from_disk(self, force: bool = False) -> Tuple[str, str]:
        if self.dirty and not force:
            return "NEEDS_CONFIRM", "Unsaved changes exist! Discard pending edits and reload from disk?"
        self._load_internal()
        self.status_msg = f"Reloaded configuration from {self.config_path}"
        return "RELOADED", self.status_msg

    def revert_to_factory(self) -> str:
        factory = config_loader.normalize_unified_config(config_loader.generate_template_config())
        orig_snapshot = copy.deepcopy(self.raw_data)
        cur_sel = self.current_field()
        cur_path = cur_sel.path if cur_sel else None
        self.fields = self._flatten_into_fields(factory, orig_ref=orig_snapshot)
        self.sync_derived_fields()
        self.apply_filter(self.filter_text)
        if cur_path:
            for pos, f_idx in enumerate(self.visible_indices):
                if self.fields[f_idx].path == cur_path:
                    self.selected_vis_pos = pos
                    break
        self.mode = "VIEW"
        self._edit_start_text = None
        self.last_dependency_warning = ""
        self.dep_attention_paths.clear()
        self.status_msg = "Loaded factory defaults into editor buffer (press 's' to save)."
        return self.status_msg

    def request_exit(self, force: bool = False) -> str:
        if self.dirty and not force:
            return "NEEDS_CONFIRM"
        return "EXIT"


# ---------------------------------------------------------------------------
# Curses TUI Rendering & Two-Mode Event Loop
# ---------------------------------------------------------------------------

def _safe_addnstr(win, y: int, x: int, text: str, max_n: int, attr: int = 0):
    if max_n <= 0 or y < 0 or x < 0:
        return
    try:
        win.addnstr(y, x, text, max_n, attr)
    except Exception:
        pass


def _is_escape_key(ch: Any) -> bool:
    return ch == "\x1b" or ch == 27


def _is_enter_key(ch: Any) -> bool:
    return ch in ("\n", "\r", 10, 13) or (curses is not None and ch == getattr(curses, "KEY_ENTER", 343))


def _prompt_modal_line(
    stdscr,
    title: str,
    initial: str = "",
    pairs: Optional[Dict[str, int]] = None,
) -> Optional[str]:
    """Displays a centered high-contrast single-line input modal (Save As / Filter). Esc cancels."""
    p = pairs or _init_colors()
    buf = list(initial)
    cur = len(buf)
    select_all = False
    while True:
        h, w = stdscr.getmaxyx()
        box_w = min(max(48, len(title) + 12), w - 4)
        box_h = 7
        y0 = max(1, (h - box_h) // 2)
        x0 = max(2, (w - box_w) // 2)

        win = curses.newwin(box_h, box_w, y0, x0)
        try:
            win.bkgd(" ", p.get("modal", curses.A_NORMAL))
        except Exception:
            pass
        win.keypad(True)
        win.box()
        _safe_addnstr(win, 1, 2, title, box_w - 4, p.get("modal_title", curses.A_BOLD))
        _safe_addnstr(win, 3, 2, "> ", 2, p.get("modal_title", curses.A_BOLD))
        avail = max(4, box_w - 7)
        _safe_addnstr(win, 3, 4, " " * avail, avail, p.get("input_box", curses.A_REVERSE))
        txt = "".join(buf)
        scroll = max(0, cur - avail + 1)
        shown = txt[scroll:scroll + avail]
        box_attr = p.get("input_box", curses.A_REVERSE)
        if select_all and shown:
            _safe_addnstr(win, 3, 4, " " * avail, avail, box_attr)
            _safe_addnstr(win, 3, 4, shown, len(shown), box_attr | curses.A_BOLD)
        else:
            _safe_addnstr(win, 3, 4, shown.ljust(avail), avail, box_attr)
        _safe_addnstr(win, 5, 2, "[Enter] Confirm  [Ctrl+A] Select All  [Esc] Cancel", box_w - 4, p.get("modal", curses.A_NORMAL))
        try:
            win.move(3, 4 + max(0, min(cur - scroll, avail)))
        except Exception:
            pass
        win.refresh()

        ch = win.get_wch()
        if _is_escape_key(ch):
            return None
        if _is_enter_key(ch):
            return "".join(buf)
        if ch in ("\x01", 1):
            select_all = bool(buf)
            cur = len(buf)
        elif ch in ("\x15", 21):
            buf = []
            cur = 0
            select_all = False
        elif ch in (curses.KEY_BACKSPACE, "\b", "\x7f", 8, 127):
            if select_all:
                buf = []
                cur = 0
                select_all = False
            elif cur > 0:
                del buf[cur - 1]
                cur -= 1
        elif ch == curses.KEY_DC:
            if select_all:
                buf = []
                cur = 0
                select_all = False
            elif cur < len(buf):
                del buf[cur]
        elif ch == curses.KEY_LEFT:
            select_all = False
            cur = max(0, cur - 1)
        elif ch == curses.KEY_RIGHT:
            select_all = False
            cur = min(len(buf), cur + 1)
        elif ch == curses.KEY_HOME:
            select_all = False
            cur = 0
        elif ch == curses.KEY_END:
            select_all = False
            cur = len(buf)
        elif isinstance(ch, str) and len(ch) == 1 and ch.isprintable():
            if select_all:
                buf = [ch]
                cur = 1
                select_all = False
            else:
                buf.insert(cur, ch)
                cur += 1


def _prompt_modal_confirm(
    stdscr,
    title: str,
    prompt: str,
    options: Tuple[Tuple[str, str], ...],
    pairs: Optional[Dict[str, int]] = None,
) -> str:
    """High-contrast modal confirmation dialog returning the pressed lowercase key."""
    p = pairs or _init_colors()
    valid_keys = {k.lower() for k, _ in options}
    hint = "   ".join(f"[{k.upper()}] {lbl}" for k, lbl in options)
    while True:
        h, w = stdscr.getmaxyx()
        box_w = min(max(48, len(prompt) + 6, len(hint) + 6), w - 4)
        box_h = 6
        y0 = max(1, (h - box_h) // 2)
        x0 = max(2, (w - box_w) // 2)
        win = curses.newwin(box_h, box_w, y0, x0)
        try:
            win.bkgd(" ", p.get("modal", curses.A_NORMAL))
        except Exception:
            pass
        win.keypad(True)
        win.box()
        _safe_addnstr(win, 1, 2, title, box_w - 4, p.get("modal_title", curses.A_BOLD))
        _safe_addnstr(win, 2, 2, prompt, box_w - 4, p.get("modal", curses.A_NORMAL))
        _safe_addnstr(win, 4, 2, hint, box_w - 4, p.get("modal_hint", curses.A_BOLD))
        win.refresh()
        ch = win.get_wch()
        if _is_escape_key(ch):
            return "c" if "c" in valid_keys else ("n" if "n" in valid_keys else "")
        if isinstance(ch, str) and ch.lower() in valid_keys:
            return ch.lower()


def _init_colors() -> Dict[str, int]:
    """
    Initializes explicit foreground-on-background color pairs so every region
    maintains strong contrast regardless of light or dark terminal themes.
    """
    pairs = {
        "normal": curses.A_NORMAL,
        "header": curses.A_BOLD | curses.A_REVERSE,
        "section": curses.A_BOLD,
        "ok": curses.A_BOLD,
        "err": curses.A_BOLD | curses.A_REVERSE,
        "warn": curses.A_BOLD,
        "dim": curses.A_NORMAL,
        "sel": curses.A_REVERSE | curses.A_BOLD,
        "sel_edit": curses.A_REVERSE | curses.A_BOLD,
        "sel_err": curses.A_REVERSE | curses.A_BOLD,
        "view_pill": curses.A_BOLD | curses.A_REVERSE,
        "edit_pill": curses.A_BOLD | curses.A_REVERSE,
        "dep_active": curses.A_BOLD | curses.A_REVERSE,
        "dep_link": curses.A_BOLD,
        "dep_line": curses.A_NORMAL,
        "auto": curses.A_BOLD,
        "modal": curses.A_NORMAL,
        "modal_title": curses.A_BOLD,
        "modal_hint": curses.A_BOLD,
        "input_box": curses.A_REVERSE | curses.A_BOLD,
        "help_title": curses.A_BOLD | curses.A_REVERSE,
        "help_body": curses.A_NORMAL,
        "dep_alert_hi": curses.A_BOLD | curses.A_REVERSE | getattr(curses, "A_BLINK", 0),
        "dep_alert_lo": curses.A_BOLD | getattr(curses, "A_BLINK", 0),
    }
    try:
        if curses.has_colors():
            curses.start_color()
            # Explicitly avoid dark-yellow/teal backgrounds and avoid A_BOLD on COLOR_BLACK
            # (which renders as medium gray on Windows conhost / PDCurses).
            curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLACK)    # Base canvas / primary text
            curses.init_pair(2, curses.COLOR_CYAN, curses.COLOR_BLACK)     # Sections / [AUTO] / dependency trunk
            curses.init_pair(3, curses.COLOR_GREEN, curses.COLOR_BLACK)    # Valid [OK] / status
            curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK)   # Modified / warnings / linked peers
            curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_RED)      # Syntax errors & flashing [!] hi phase
            curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_WHITE)    # Selected row in VIEW mode (true black on white)
            curses.init_pair(7, curses.COLOR_YELLOW, curses.COLOR_BLUE)    # Selected row in EDIT mode (bright yellow on navy)
            curses.init_pair(8, curses.COLOR_WHITE, curses.COLOR_BLUE)     # Header bars & modals (bright white on navy)
            curses.init_pair(9, curses.COLOR_WHITE, curses.COLOR_GREEN)    # [ VIEW ] mode pill (bright white on green)
            curses.init_pair(10, curses.COLOR_BLACK, curses.COLOR_WHITE)   # High-contrast modal input box (true black on white)
            curses.init_pair(11, curses.COLOR_WHITE, curses.COLOR_MAGENTA) # [ EDIT ] mode pill & bar (bright white on purple)
            curses.init_pair(12, curses.COLOR_RED, curses.COLOR_BLACK)     # Flashing red '!' dependent review alert (lo phase)

            pairs["normal"] = curses.color_pair(1)
            pairs["header"] = curses.color_pair(8) | curses.A_BOLD
            pairs["section"] = curses.color_pair(2) | curses.A_BOLD
            pairs["ok"] = curses.color_pair(3) | curses.A_BOLD
            pairs["err"] = curses.color_pair(5) | curses.A_BOLD
            pairs["warn"] = curses.color_pair(4) | curses.A_BOLD
            pairs["dim"] = curses.color_pair(1)
            pairs["sel"] = curses.color_pair(6)            # Keep true COLOR_BLACK (no A_BOLD -> gray on Windows)
            pairs["sel_edit"] = curses.color_pair(7) | curses.A_BOLD
            pairs["sel_err"] = curses.color_pair(5) | curses.A_BOLD
            pairs["view_pill"] = curses.color_pair(9) | curses.A_BOLD
            pairs["edit_pill"] = curses.color_pair(11) | curses.A_BOLD
            pairs["dep_active"] = curses.color_pair(4) | curses.A_BOLD
            pairs["dep_link"] = curses.color_pair(4) | curses.A_BOLD
            pairs["dep_line"] = curses.color_pair(2) | curses.A_BOLD
            pairs["auto"] = curses.color_pair(2) | curses.A_BOLD
            pairs["modal"] = curses.color_pair(8)
            pairs["modal_title"] = curses.color_pair(7) | curses.A_BOLD
            pairs["modal_hint"] = curses.color_pair(7) | curses.A_BOLD
            pairs["input_box"] = curses.color_pair(10)     # Keep true COLOR_BLACK (no A_BOLD -> gray on Windows)
            pairs["help_title"] = curses.color_pair(8) | curses.A_BOLD
            pairs["help_body"] = curses.color_pair(1)
            blink_attr = getattr(curses, "A_BLINK", 0)
            pairs["dep_alert_hi"] = curses.color_pair(5) | curses.A_BOLD | blink_attr
            pairs["dep_alert_lo"] = curses.color_pair(12) | curses.A_BOLD | blink_attr
    except Exception:
        pass
    return pairs


def _build_display_items(model: ConfigEditorModel) -> List[Tuple[str, str, Optional[int]]]:
    display_items: List[Tuple[str, str, Optional[int]]] = []
    prev_sec: Optional[str] = None
    for f_idx in model.visible_indices:
        f = model.fields[f_idx]
        if f.section != prev_sec:
            display_items.append(("HEADER", f.section, None))
            prev_sec = f.section
        display_items.append(("FIELD", f.section, f_idx))
    return display_items


def _compute_vertical_layout(h: int) -> Tuple[int, int]:
    """
    Splits terminal height below top bar & above key bar cleanly (~3/4 edit, ~1/4 help/messages).
    Returns (edit_rows, bottom_rows) where `bottom_rows` includes its top separator line.
    """
    avail = max(6, h - 2)
    bottom_h = max(6, round(avail * 0.25))
    if avail - bottom_h < 3:
        bottom_h = max(3, avail - 3)
    edit_h = max(3, avail - bottom_h)
    return edit_h, bottom_h


def _wrap_text(text: str, width: int) -> List[str]:
    """Word-wraps `text` cleanly into lines of at most `width` characters."""
    if width <= 8:
        return [text[:max(1, width)]] if text else []
    words = str(text or "").split()
    if not words:
        return []
    lines: List[str] = []
    buf: List[str] = []
    cur_len = 0
    for wd in words:
        add_len = len(wd) if not buf else len(wd) + 1
        if cur_len + add_len > width and buf:
            lines.append(" ".join(buf))
            buf = [wd]
            cur_len = len(wd)
        else:
            buf.append(wd)
            cur_len += add_len
    if buf:
        lines.append(" ".join(buf))
    return lines


def _handle_view_key(
    stdscr,
    model: ConfigEditorModel,
    ch: Any,
    pairs: Optional[Dict[str, int]] = None,
) -> Tuple[bool, Optional[str]]:
    """Handles key input in VIEW mode. Returns (should_exit, message_override)."""
    if ch in (curses.KEY_UP, "k"):
        model.move_selection(-1)
    elif ch in (curses.KEY_DOWN, "j"):
        model.move_selection(1)
    elif ch == curses.KEY_PPAGE:
        h, _ = stdscr.getmaxyx()
        edit_h, _ = _compute_vertical_layout(h)
        model.move_selection(-max(1, edit_h - 1))
    elif ch == curses.KEY_NPAGE:
        h, _ = stdscr.getmaxyx()
        edit_h, _ = _compute_vertical_layout(h)
        model.move_selection(max(1, edit_h - 1))
    elif ch in (curses.KEY_HOME, "g"):
        model.selected_vis_pos = 0
    elif ch in (curses.KEY_END, "G"):
        if model.visible_indices:
            model.selected_vis_pos = len(model.visible_indices) - 1
    elif ch == "\t":
        model.jump_section(1)
    elif ch == getattr(curses, "KEY_BTAB", 353):
        model.jump_section(-1)
    elif ch in ("e", "i") or _is_enter_key(ch):
        model.enter_edit_mode()
    elif ch == " ":
        row = model.current_field()
        if row and row.kind == "bool" and not row.read_only:
            model.toggle_current_bool()
        elif row and not row.read_only:
            model.enter_edit_mode()
        elif row and row.read_only:
            model.status_msg = f"'{row.path}' is auto-generated from {row.auto_source} (read-only)."
    elif ch == "s":
        model.save()
    elif ch == "a":
        new_p = _prompt_modal_line(stdscr, "Save Configuration As", model.config_path, pairs=pairs)
        if new_p is not None and new_p.strip():
            model.save_as(new_p.strip())
    elif ch == "v":
        if model.dirty:
            ans = _prompt_modal_confirm(
                stdscr,
                "Revert Pending Changes",
                "Discard all unsaved edits and restore last saved values?",
                (("y", "Revert"), ("n", "Cancel")),
                pairs=pairs,
            )
            if ans == "y":
                model.revert_pending()
        else:
            model.status_msg = "No pending changes to revert."
    elif ch == "l":
        status, prompt = model.reload_from_disk(force=False)
        if status == "NEEDS_CONFIRM":
            ans = _prompt_modal_confirm(
                stdscr,
                "Unsaved Changes",
                prompt,
                (("y", "Reload & Discard"), ("n", "Cancel")),
                pairs=pairs,
            )
            if ans == "y":
                model.reload_from_disk(force=True)
    elif ch == "f":
        ans = _prompt_modal_confirm(
            stdscr,
            "Revert to Factory Settings",
            "Replace current values with factory defaults? (Saves only after 's')",
            (("y", "Factory Reset"), ("n", "Cancel")),
            pairs=pairs,
        )
        if ans == "y":
            model.revert_to_factory()
    elif ch == "/":
        q = _prompt_modal_line(stdscr, "Filter Parameters (blank shows all)", model.filter_text, pairs=pairs)
        if q is not None:
            model.apply_filter(q)
            model.status_msg = f"Filter '{model.filter_text}': {len(model.visible_indices)} field(s)" if model.filter_text else "Filter cleared."
    elif _is_escape_key(ch):
        if model.filter_text:
            model.apply_filter("")
            model.status_msg = "Cleared filter."
        else:
            model.status_msg = "VIEW mode: press 'e' or 'i' to edit selected field, 'q' to quit."
    elif ch in ("q",):
        if model.request_exit(force=False) == "EXIT":
            return True, None
        ans = _prompt_modal_confirm(
            stdscr,
            "Unsaved Changes",
            "Save changes to config.json before quitting?",
            (("y", "Save & Quit"), ("n", "Discard & Quit"), ("c", "Cancel")),
            pairs=pairs,
        )
        if ans == "y":
            ok, _ = model.save()
            if ok:
                return True, None
        elif ans == "n":
            return True, None
    elif ch in ("?", "h"):
        model.status_msg = (
            "VIEW Keys: e/i=Edit | Space=Bool | s=Save | a=SaveAs | v=Revert | "
            "l=Reload | f=Factory | /=Filter | Tab=Section | q=Quit"
        )
    return False, None


def _handle_edit_key(model: ConfigEditorModel, ch: Any) -> bool:
    """Handles key input in EDIT mode. Esc or Enter returns to VIEW mode."""
    if _is_escape_key(ch) or _is_enter_key(ch):
        model.exit_edit_mode()
        return True
    if ch == curses.KEY_LEFT:
        model.move_cursor_left()
    elif ch == curses.KEY_RIGHT:
        model.move_cursor_right()
    elif ch == curses.KEY_HOME:
        model.move_cursor_home()
    elif ch == curses.KEY_END:
        model.move_cursor_end()
    elif ch == curses.KEY_IC:
        model.insert_mode = not model.insert_mode
    elif ch in (curses.KEY_BACKSPACE, "\b", "\x7f", 8, 127):
        model.backspace()
    elif ch == curses.KEY_DC:
        model.delete_char()
    elif ch == "\x15":  # Optional Ctrl+U convenience
        model.clear_current_field()
    elif isinstance(ch, str) and len(ch) == 1 and ch.isprintable():
        row = model.current_field()
        if row and row.kind == "bool" and ch.lower() in (" ", "t", "f", "1", "0"):
            if ch == " ":
                model.toggle_current_bool()
                return True
        model.insert_char(ch)
    return True


def _run_curses_editor(stdscr, model: ConfigEditorModel):
    if curses is None:
        raise RuntimeError("curses is unavailable in this Python environment")

    try:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
    except Exception:
        pass
    try:
        curses.raw()
    except Exception:
        pass
    try:
        stdscr.keypad(True)
    except Exception:
        pass

    pairs = _init_colors()
    try:
        stdscr.bkgd(" ", pairs["normal"])
    except Exception:
        pass
    try:
        stdscr.timeout(400)
    except Exception:
        pass
    scroll_top = 0

    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        flash_on = bool(int(time.monotonic() * 2.5) % 2)
        flash_attr = pairs["dep_alert_hi"] if flash_on else pairs["dep_alert_lo"]

        # Header Bar (Line 0)
        mode_pill = " EDIT " if model.mode == "EDIT" else " VIEW "
        mode_attr = pairs["edit_pill"] if model.mode == "EDIT" else pairs["view_pill"]
        ins_tag = "[INS]" if model.insert_mode else "[OVR]"
        mod_tag = " [MODIFIED]" if model.dirty else ""
        bad_cnt = len(model.invalid_fields())
        err_tag = f" | ERRORS:{bad_cnt}" if bad_cnt else ""
        dep_cnt = len(model.dep_attention_paths)
        dep_tag = f" | REVIEW!:{dep_cnt}" if dep_cnt else ""
        flt_tag = f" | Filter:'{model.filter_text}'" if model.filter_text else ""

        _safe_addnstr(stdscr, 0, 0, " " * w, w, pairs["header"])
        _safe_addnstr(stdscr, 0, 1, mode_pill, len(mode_pill), mode_attr)
        hdr_rest = (
            f" ApexBOS Config Editor {ins_tag}{mod_tag} | "
            f"{os.path.basename(model.config_path)} ({len(model.visible_indices)}/{len(model.fields)}){err_tag}{dep_tag}{flt_tag}"
        )
        _safe_addnstr(stdscr, 0, 2 + len(mode_pill), hdr_rest, max(0, w - 3 - len(mode_pill)), pairs["header"])

        # Vertical Split: Top ~3/4 for Editing, Bottom ~1/4 for Help, Dependents & Messages
        edit_h, bottom_h = _compute_vertical_layout(h)
        bottom_y = 1 + edit_h

        # Full-width columns in the Editing Pane so long values expand cleanly on resize
        key_w = min(38, max(18, int(w * 0.28)))
        val_w = max(10, w - 3 - key_w - 15)

        display_items = _build_display_items(model)
        cur_row = model.current_field()
        cur_field_idx = model.visible_indices[model.selected_vis_pos] if model.visible_indices else None

        sel_disp_idx = 0
        for d_i, (k, _sec, f_i) in enumerate(display_items):
            if k == "FIELD" and f_i == cur_field_idx:
                sel_disp_idx = d_i
                break

        if sel_disp_idx < scroll_top:
            scroll_top = max(0, sel_disp_idx - (1 if sel_disp_idx > 0 and display_items[sel_disp_idx - 1][0] == "HEADER" else 0))
        elif sel_disp_idx >= scroll_top + edit_h:
            scroll_top = sel_disp_idx - edit_h + 1

        gutter_entries, _has_above, _has_below = build_dependency_gutter(
            display_items,
            model.fields,
            cur_field_idx,
            scroll_top,
            edit_h,
        )

        # Draw Top (~3/4 height) Full-Width Parameter List & Edit Area
        for row_off in range(edit_h):
            y = 1 + row_off
            _safe_addnstr(stdscr, y, 0, " " * w, w, pairs["normal"])
            d_i = scroll_top + row_off
            if d_i >= len(display_items):
                continue

            g_str, g_style = gutter_entries[row_off] if row_off < len(gutter_entries) else ("   ", "none")
            g_attr = pairs["dep_active"] if g_style == "active" else (
                pairs["dep_link"] if g_style == "linked" else (pairs["dep_line"] if g_style == "line" else pairs["normal"])
            )
            _safe_addnstr(stdscr, y, 0, g_str, 3, g_attr)

            kind, sec, f_idx = display_items[d_i]
            if kind == "HEADER":
                sec_title = f"[{SECTION_TITLES.get(sec, sec)}]"
                _safe_addnstr(stdscr, y, 3, f" {sec_title}".ljust(max(0, w - 3)), max(0, w - 3), pairs["section"])
                continue

            f = model.fields[f_idx]  # type: ignore[index]
            is_sel = (f_idx == cur_field_idx)
            needs_dep_review = (f.path in model.dep_attention_paths)
            mod_mark = "!" if needs_dep_review else ("*" if f.modified else " ")
            auto_tag = "[AUTO]" if f.read_only else ""
            link_mark = "[!]" if needs_dep_review else ("<->" if get_dependent_paths(f.path)[0] else "")
            status_tag = "[OK]" if f.valid else "[ERR]"
            lbl_text = f.label
            if len(lbl_text) > key_w - 2:
                lbl_text = lbl_text[:key_w - 5] + "..."

            val_show = f.text
            if is_sel and model.mode == "EDIT":
                v_scroll = max(0, f.cursor - val_w + 1)
                val_clip = val_show[v_scroll:v_scroll + val_w]
            else:
                val_clip = val_show if len(val_show) <= val_w else val_show[:val_w - 3] + "..."

            meta_badge = auto_tag or link_mark
            line_str = f"{mod_mark}{lbl_text:<{key_w}}: {val_clip:<{val_w}} {meta_badge:6s} {status_tag}"
            if is_sel:
                if model.mode == "EDIT":
                    attr = pairs["sel_edit"] if f.valid else pairs["sel_err"]
                else:
                    attr = pairs["sel_err"] if not f.valid else pairs["sel"]
            elif not f.valid:
                attr = pairs["err"]
            elif f.modified:
                attr = pairs["warn"]
            elif f.read_only:
                attr = pairs["auto"]
            else:
                attr = pairs["dim"]
            _safe_addnstr(stdscr, y, 3, line_str.ljust(max(0, w - 3)), max(0, w - 3), attr)
            if needs_dep_review:
                _safe_addnstr(stdscr, y, 3, "!", 1, flash_attr)
                badge_x = 3 + 1 + key_w + 2 + val_w + 1
                _safe_addnstr(stdscr, y, badge_x, "[!]", 3, flash_attr)

        # Draw Bottom (~1/4 height) Help, Dependent Suggestions & Messages Pane
        sep_title = " HELP, DEPENDENCIES & MESSAGES "
        sep_bar = (sep_title + ("-" * max(0, w - len(sep_title)))).ljust(w)
        _safe_addnstr(stdscr, bottom_y, 0, sep_bar, w, pairs["help_title"])

        pane_start_y = bottom_y + 1
        pane_end_y = h - 1  # exclusive (row h-1 is always the key shortcut bar)
        for py in range(pane_start_y, pane_end_y):
            _safe_addnstr(stdscr, py, 0, " " * w, w, pairs["help_body"])

        # Reserve bottom message lines inside the 1/4 pane for active warnings & status
        msg_lines: List[Tuple[str, int]] = []
        if model.last_dependency_warning:
            msg_lines.append((f" [!] {model.last_dependency_warning}", pairs["warn"]))
        stat_attr = pairs["err"] if (bad_cnt and "Cannot save" in model.status_msg) else (pairs["warn"] if model.dirty else pairs["ok"])
        msg_lines.append((f" Status: {model.status_msg}", stat_attr))

        avail_help_rows = max(1, pane_end_y - pane_start_y - len(msg_lines))
        hy = pane_start_y

        if cur_row and avail_help_rows >= 1:
            ro_lbl = f" [AUTO from {cur_row.auto_source}]" if cur_row.read_only else ""
            st_lbl = "VALID" if cur_row.valid else f"ERR: {cur_row.error}"
            meta_line = f" Key: {cur_row.path}  |  Type: {cur_row.kind}{ro_lbl}  |  Check: {st_lbl}"
            meta_attr = pairs["err"] if not cur_row.valid else (pairs["auto"] if cur_row.read_only else pairs["section"])
            _safe_addnstr(stdscr, hy, 0, meta_line, w, meta_attr)
            hy += 1

            for h_line in _wrap_text(str(cur_row.spec.get("help", "")), max(16, w - 2)):
                if hy >= pane_start_y + avail_help_rows:
                    break
                _safe_addnstr(stdscr, hy, 1, h_line, max(0, w - 2), pairs["help_body"])
                hy += 1

            partners, _notes = get_dependent_paths(cur_row.path)
            if partners and hy < pane_start_y + avail_help_rows:
                dep_items = []
                for p_path in partners:
                    prow = model.get_field(p_path)
                    pval = prow.text if prow else "?"
                    if len(pval) > 24:
                        pval = pval[:21] + "..."
                    p_auto = " [AUTO]" if (prow and prow.read_only) else ""
                    p_flag = "!" if p_path in model.dep_attention_paths else ""
                    dep_items.append(f"{p_flag}{p_path}={pval}{p_auto}")
                dep_text = "Dependents (non-enforced): " + ", ".join(dep_items)
                for d_line in _wrap_text(dep_text, max(16, w - 2)):
                    if hy >= pane_start_y + avail_help_rows:
                        break
                    _safe_addnstr(stdscr, hy, 1, d_line, max(0, w - 2), pairs["warn"])
                    hy += 1

        # Draw pinned warning & status lines at the bottom of the 1/4 panel
        msg_y = max(pane_start_y, pane_end_y - len(msg_lines))
        for m_txt, m_attr in msg_lines:
            if msg_y < pane_end_y:
                _safe_addnstr(stdscr, msg_y, 0, m_txt.ljust(w), w, m_attr)
                msg_y += 1

        # Shortcut Key Bar (Last row h - 1)
        if model.mode == "EDIT":
            key_bar = " [EDIT MODE]  Esc / Enter=Finish Edit (View Mode)   Arrows/Home/End=Move   Ins=INS/OVR   Bksp/Del=Delete"
            key_attr = pairs["edit_pill"]
        else:
            key_bar = " [VIEW]  e/i=Edit  Space=Bool  s=Save  a=SaveAs  v=Revert  l=Reload  f=Factory  /=Filter  Tab=Section  q=Quit"
            key_attr = pairs["header"]
        _safe_addnstr(stdscr, h - 1, 0, key_bar.ljust(w), w, key_attr)

        # Position terminal cursor when editing text
        if model.mode == "EDIT" and cur_row is not None:
            try:
                curses.curs_set(1)
            except Exception:
                pass
            v_scroll = max(0, cur_row.cursor - val_w + 1)
            cx = 3 + 1 + key_w + 2 + max(0, cur_row.cursor - v_scroll)
            cy = 1 + max(0, sel_disp_idx - scroll_top)
            try:
                stdscr.move(min(1 + edit_h - 1, cy), min(w - 1, cx))
            except Exception:
                pass
        else:
            try:
                curses.curs_set(0)
            except Exception:
                pass

        stdscr.refresh()
        _ce = getattr(curses, "error", None)
        curses_err = _ce if (isinstance(_ce, type) and issubclass(_ce, BaseException)) else None
        try:
            ch = stdscr.get_wch()
        except Exception as exc:
            if curses_err is not None and isinstance(exc, curses_err):
                # Periodic refresh on timeout to animate flashing red '!' alerts
                continue
            raise
        if ch == curses.KEY_RESIZE:
            continue
        if model.mode == "EDIT":
            _handle_edit_key(model, ch)
        else:
            should_exit, _ = _handle_view_key(stdscr, model, ch, pairs=pairs)
            if should_exit:
                return


def run_config_editor(config_path: Optional[str] = None) -> int:
    """Runs the interactive curses TUI configuration editor on `config_path`."""
    if curses is None:
        print("[ERR] curses module not available. Install 'windows-curses' on Windows.", file=sys.stderr)
        return 2
    model = ConfigEditorModel(config_path=config_path)
    curses.wrapper(lambda stdscr: _run_curses_editor(stdscr, model))
    return 0


def build_cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ApexBOS TUI Configuration Editor (config.json)")
    p.add_argument("config", nargs="?", default=config_loader.CONFIG_FILENAME, help="Path to config.json")
    p.add_argument("--done-marker", default=None, help="Optional file created cleanly when editor exits")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    rc = 0
    try:
        rc = run_config_editor(args.config)
    finally:
        if args.done_marker:
            try:
                parent = os.path.dirname(os.path.abspath(args.done_marker))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(args.done_marker, "w", encoding="utf-8") as mf:
                    mf.write("done\n")
            except Exception:
                pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
