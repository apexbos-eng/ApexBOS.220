"""
setup_wizard.py - ApexBOS Cross-Platform Installation & Setup Wizard (v26.1113.01)
Copyright (c) 2026 AB. Licensed under the MIT License.

Guides the user through:
  1. Python package dependency verification and live-progress installation.
  2. Deployment topology selection:
       Option 1: Local network only (IPv4, no Banc).
       Option 2: With Cloud support (Banc present: Local Banc vs Remote Cloud Banc with IPv4/IPv6 auto-detection).
  3. Banc host / port.
  4. Security: authentication secret (typed by you) and a freshly generated encryption key
     (or an existing key when joining an existing Banc). Neither is ever shipped in the distribution.
  5. Grabber radio channel allocation across N worker processes for channels [77..172].
  6. SDR hardware: RTL-SDR device index (--device) and, when rtl_tcp is not on PATH, the path to the
     rtl_tcp / rtl_sdr executable or to the rtlsdr DLL folder (Windows).
  7. System boot automation (Windows Task Scheduler, Linux systemd, macOS launchd) + shortcuts.
Writes config.json, the legacy config files and install_record.json (used by uninstall.py).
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
import json
import math
import time
import hashlib
import asyncio
import zipfile
import tempfile
import getpass
import importlib.util
import shutil
import socket
import ipaddress
import subprocess
import threading
import urllib.request
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple, Set, Callable

# Python 3.6 subprocess.run compatibility (capture_output and text were added in 3.7)
if sys.version_info < (3, 7):
    _orig_subprocess_run = subprocess.run

    def _compat_subprocess_run(*args, **kwargs):
        if "capture_output" in kwargs:
            if kwargs.pop("capture_output"):
                kwargs.setdefault("stdout", subprocess.PIPE)
                kwargs.setdefault("stderr", subprocess.PIPE)
        if "text" in kwargs:
            text_val = kwargs.pop("text")
            if "universal_newlines" not in kwargs:
                kwargs["universal_newlines"] = text_val
        return _orig_subprocess_run(*args, **kwargs)

    subprocess.run = _compat_subprocess_run

import config_loader
from version import VERSION

# Required package definitions
DEPENDENCIES = [
    ("pygame-ce", "pygame", "Core UI Rendering & Audio Engine (pygame-ce / pygame)"),
    ("pyzmq", "zmq", "ZeroMQ High-Speed Message Bus for Grabber, Flux, & Spy"),
    ("numpy", "numpy", "SDR Baseband DSP, Fast Demodulation, & Reed-Solomon"),
    ("cryptography", "cryptography", "Fernet Token & Packet Cryptography for Banc/MosFET"),
    ("lz4", "lz4", "High-Throughput State Compression between Engine & Viewer"),
]
if sys.platform == "win32":
    DEPENDENCIES.append(("windows-curses", "curses", "Console TUI Support for Windows"))

OPTIONAL_RECOMMENDED_DEPS = [
    ("sounddevice", "sounddevice", "Low-Latency PortAudio Speaker Audio for ApexBOSVox (Recommended; falls back to pygame)"),
]

COLOR_BG = (14, 18, 24)
COLOR_CARD = (20, 26, 36)
COLOR_BORDER = (65, 85, 115)
COLOR_ACCENT = (255, 185, 40)
COLOR_YELLOW = (255, 220, 75)
COLOR_GREEN = (50, 225, 110)
COLOR_RED = (245, 50, 50)
COLOR_TEXT = (225, 235, 248)
COLOR_TEXT_DIM = (130, 142, 160)
COLOR_BTN_HOVER = (40, 55, 78)

# Packages pip-installed by the wizard during this run (recorded for the uninstaller).
INSTALLED_PACKAGES: List[str] = []


# ---------------------------------------------------------------------------
# Dependency Verification & Installer Worker
# ---------------------------------------------------------------------------

def check_missing_dependencies() -> List[Tuple[str, str, str]]:
    """Returns list of (pkg_name, import_name, description) that are missing."""
    missing = []
    for pkg_name, import_name, desc in DEPENDENCIES:
        try:
            __import__(import_name)
        except ImportError:
            # Check if pygame was imported instead of pygame-ce
            if import_name == "pygame":
                try:
                    import pygame
                    continue
                except ImportError:
                    pass
            missing.append((pkg_name, import_name, desc))
    return missing


def check_missing_optional_dependencies() -> List[Tuple[str, str, str]]:
    """Returns list of recommended optional (pkg_name, import_name, description) that are missing."""
    missing = []
    for pkg_name, import_name, desc in OPTIONAL_RECOMMENDED_DEPS:
        try:
            if importlib.util.find_spec(import_name) is None:
                missing.append((pkg_name, import_name, desc))
        except Exception:
            missing.append((pkg_name, import_name, desc))
    return missing


def install_package_stream(pkg_name: str, output_callback=None, find_links: Optional[str] = None) -> bool:
    """
    Installs a python package via pip streaming output.
    With find_links the install is fully offline (--no-index --find-links <folder of wheels>).
    """
    cmd = [sys.executable, "-m", "pip", "install"]
    if find_links:
        cmd += ["--no-index", "--find-links", find_links]
    cmd.append(pkg_name)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            universal_newlines=True,
        )
        for line in proc.stdout:
            clean_l = line.strip()
            if output_callback and clean_l:
                output_callback(clean_l)
        proc.wait()
        ok = proc.returncode == 0
        if ok and pkg_name not in INSTALLED_PACKAGES:
            INSTALLED_PACKAGES.append(pkg_name)
        return ok
    except Exception as e:
        if output_callback:
            output_callback(f"Installation error: {e}")
        return False


def ensure_pyrtlsdr(output_callback=None) -> bool:
    """Installs the optional 'pyrtlsdr' package (needed for direct rtlsdr mode) if it is missing."""
    if importlib.util.find_spec("rtlsdr") is not None:
        return True
    return install_package_stream("pyrtlsdr", output_callback=output_callback)


# ---------------------------------------------------------------------------
# Desktop Shortcut Creation
# ---------------------------------------------------------------------------

def create_desktop_shortcuts(working_dir: str) -> List[str]:
    """Creates OS-native shortcuts on Desktop for ApexBOSLauncher. Returns the shortcut paths created."""
    wdir = os.path.abspath(working_dir)
    launcher_script = os.path.join(wdir, "ApexBOSLauncher.py")
    py_exe = sys.executable
    created: List[str] = []

    if sys.platform == "win32":
        desktop_dir = ""
        try:
            desktop_dir = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=10,
            ).stdout.strip()
        except Exception:
            desktop_dir = ""
        if not desktop_dir or not os.path.exists(desktop_dir):
            desktop_dir = os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")
        if os.path.exists(desktop_dir):
            lnk = os.path.join(desktop_dir, 'ApexBOS Control Center.lnk')
            ps_script = f"""
$WshShell = New-Object -comObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut("{lnk}")
$Shortcut.TargetPath = "{py_exe}"
$Shortcut.Arguments = '"{launcher_script}"'
$Shortcut.WorkingDirectory = "{wdir}"
$Shortcut.Description = "ApexBOS Railroad Dispatcher Control Center"
$Shortcut.Save()
"""
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_script],
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                if os.path.isfile(lnk):
                    created.append(lnk)
            except Exception:
                pass

    elif sys.platform == "darwin":
        desktop_dir = os.path.expanduser("~/Desktop")
        if os.path.exists(desktop_dir):
            shortcut_cmd = os.path.join(desktop_dir, "ApexBOS Control Center.command")
            try:
                with open(shortcut_cmd, "w", encoding="utf-8") as f:
                    f.write(f"#!/bin/bash\ncd '{wdir}' && '{py_exe}' '{launcher_script}'\n")
                os.chmod(shortcut_cmd, 0o755)
                created.append(shortcut_cmd)
            except Exception:
                pass

    else:
        desktop_dir = ""
        try:
            desktop_dir = subprocess.run(
                ["xdg-user-dir", "DESKTOP"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=5,
            ).stdout.strip()
        except Exception:
            desktop_dir = ""
        if not desktop_dir or not os.path.exists(desktop_dir):
            desktop_dir = os.path.expanduser("~/Desktop")
        apps_dir = os.path.expanduser("~/.local/share/applications")
        desktop_entry = f"""[Desktop Entry]
Type=Application
Name=ApexBOS Control Center
Comment=ApexBOS Railroad Dispatcher Control Center
Exec={py_exe} {launcher_script}
Path={wdir}
Terminal=false
Categories=Utility;
"""
        for d in (desktop_dir, apps_dir):
            if os.path.exists(d):
                p = os.path.join(d, "ApexBOS.desktop")
                try:
                    with open(p, "w", encoding="utf-8") as f:
                        f.write(desktop_entry)
                    os.chmod(p, 0o755)
                    created.append(p)
                except Exception:
                    pass
    return created


# ---------------------------------------------------------------------------
# Shared Helpers (CLI + GUI)
# ---------------------------------------------------------------------------

def parse_endpoint(text: str, default_port: int = 23009) -> Tuple[str, int]:
    """Parses 'host', 'host:port', '[ipv6]:port' or a bare IPv6 address into (host, port)."""
    t = (text or "").strip()
    if t.startswith("[") and "]" in t:
        host = t[1:t.index("]")]
        rest = t[t.index("]") + 1:]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else default_port
        return host, port
    if t.count(":") == 1:
        host, p = t.split(":")
        return host, int(p) if p.isdigit() else default_port
    return t, default_port


def load_existing_config(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Returns the current config.json (unified format) or None."""
    p = path or config_loader.CONFIG_FILENAME
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "common" in data:
                return data
        except Exception:
            return None
    return None


def existing_secrets(cfg: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    if not cfg:
        return "", ""
    auth, key = config_loader._canonical_secrets(cfg)
    return auth, (key if config_loader.is_valid_encryption_key(key) else "")


def copy_to_clipboard(text: str) -> bool:
    """Copies text to the system clipboard across platforms (Windows clip.exe or pygame.scrap fallback)."""
    if sys.platform == "win32":
        try:
            p = subprocess.Popen(["clip"], stdin=subprocess.PIPE, shell=False)
            p.communicate(input=text.encode("utf-16-le"))
            if p.returncode == 0:
                return True
        except Exception:
            pass
    try:
        import pygame.scrap
        if not pygame.scrap.get_init():
            pygame.scrap.init()
        pygame.scrap.put(pygame.SCRAP_TEXT, text.encode("utf-8"))
        return True
    except Exception:
        pass
    return False


def prompt_editable(prompt: str, default: str) -> str:
    """
    Prompts the user in the CLI with an editable default string.
    Supports in-place arrow key navigation (Left/Right, Home/End), Delete, and Backspace.
    Falls back gracefully to standard input() in non-interactive / piped environments.
    """
    if not sys.stdin.isatty():
        try:
            val = input(f"{prompt} [{default}]: ").strip()
            return val if val else default
        except (EOFError, IOError):
            return default

    if sys.platform == "win32":
        try:
            import msvcrt
            buf = list(default)
            pos = len(buf)
            p_str = f"{prompt}: "
            sys.stdout.write(p_str + "".join(buf))
            sys.stdout.flush()
            while True:
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    res = "".join(buf).strip()
                    return res if res else default
                elif ch == "\x03":  # Ctrl+C
                    raise KeyboardInterrupt
                elif ch in ("\x00", "\xe0"):  # Extended key
                    code = msvcrt.getwch()
                    if code == "K":    # Left arrow
                        if pos > 0:
                            pos -= 1
                    elif code == "M":  # Right arrow
                        if pos < len(buf):
                            pos += 1
                    elif code == "G":  # Home
                        pos = 0
                    elif code == "O":  # End
                        pos = len(buf)
                    elif code == "S":  # Delete
                        if pos < len(buf):
                            buf.pop(pos)
                elif ch == "\x08":     # Backspace
                    if pos > 0:
                        pos -= 1
                        buf.pop(pos)
                elif ch.isprintable():
                    buf.insert(pos, ch)
                    pos += 1

                # Redraw line with prompt, text, and place cursor at pos
                line = "".join(buf)
                sys.stdout.write("\r" + " " * (len(p_str) + len(line) + 8) + "\r")
                sys.stdout.write(p_str + line)
                back_count = len(line) - pos
                if back_count > 0:
                    sys.stdout.write("\b" * back_count)
                sys.stdout.flush()
        except Exception:
            try:
                val = input(f"{prompt} [{default}]: ").strip()
                return val if val else default
            except (EOFError, IOError):
                return default
    else:
        try:
            import readline
            readline.set_startup_hook(lambda: readline.insert_text(default))
            try:
                val = input(f"{prompt}: ")
            finally:
                readline.set_startup_hook()
            return val.strip() if val.strip() else default
        except Exception:
            try:
                val = input(f"{prompt} [{default}]: ").strip()
                return val if val else default
            except (EOFError, IOError):
                return default


def resolve_preserved_parser_rules(
    existing: Optional[Dict[str, Any]],
    working_dir: Optional[str] = None,
) -> Tuple[List[str], List[str], List[str], List[str]]:
    """
    Safely resolves engine.parsers and spy.rules for fresh setup or setup re-run:
      * On fresh setup: returns canonical defaults (including ctc_rules.json & any new rules in config.defaults.json).
      * On re-run with an existing config.json: preserves all user custom rules & ordering while
        safely inserting newly shipped default rules at their strategic relative positions
        (e.g. ctc_rules.json before x70_rules.json). Never modifies rule files on disk.
    Returns (engine_parsers, spy_rules, added_engine, added_spy).
    """
    default_engine = config_loader.resolve_default_parser_rules(base_dir=working_dir, section="engine")
    default_spy = config_loader.resolve_default_parser_rules(base_dir=working_dir, section="spy")

    if not isinstance(existing, dict):
        return default_engine, default_spy, [], []

    ex_eng = (existing.get("engine") or {}).get("parsers")
    if not isinstance(ex_eng, list) or not ex_eng:
        ex_eng = existing.get("parsers") if isinstance(existing.get("parsers"), list) else None
    if isinstance(ex_eng, list) and ex_eng:
        merged_eng, added_eng = config_loader.merge_rule_list(ex_eng, default_engine)
    else:
        merged_eng, added_eng = default_engine, []

    ex_spy = (existing.get("spy") or {}).get("rules")
    if isinstance(ex_spy, list) and ex_spy:
        merged_spy, added_spy = config_loader.merge_rule_list(ex_spy, default_spy)
    else:
        merged_spy, added_spy = default_spy, []

    return merged_eng, merged_spy, added_eng, added_spy


def finalize_install(
    cfg: Dict[str, Any],
    autostart: bool,
    working_dir: Optional[str] = None,
    create_shortcuts: Optional[bool] = None,
) -> Dict[str, Any]:
    """Writes config.json + legacy configs + install record; sets up boot services and shortcuts."""
    wdir = os.path.abspath(working_dir or os.getcwd())
    cfg_path = os.path.join(wdir, config_loader.CONFIG_FILENAME)
    backup_path = None
    if os.path.isfile(cfg_path):
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = f"{cfg_path}.bak.setup_{stamp}"
            shutil.copy2(cfg_path, backup_path)
        except OSError:
            backup_path = None
    config_loader.save_unified_config(cfg, cfg_path)
    config_loader.sync_legacy_configs(cfg, target_dir=wdir)
    fw_files = config_loader.save_windows_firewall_files(cfg, target_dir=wdir)

    boot = None
    if autostart:
        is_ev = (cfg.get("common", {}).get("deployment_mode") == "engines_viewers")
        boot = config_loader.configure_boot_services(
            enable_grabber=not is_ev, enable_flux=not is_ev, working_dir=wdir,
            config_path=os.path.join(wdir, config_loader.CONFIG_FILENAME),
        )

    # Shortcuts only make sense when running inside a real installation folder.
    if create_shortcuts is None:
        create_shortcuts = os.path.isfile(os.path.join(wdir, "ApexBOSLauncher.py"))
    shortcuts = create_desktop_shortcuts(wdir) if create_shortcuts else []

    rec_path = os.path.join(wdir, config_loader.INSTALL_RECORD_FILENAME)
    rec: Dict[str, Any] = {}
    if os.path.isfile(rec_path):
        try:
            with open(rec_path, "r", encoding="utf-8") as f:
                rec = json.load(f) or {}
        except Exception:
            rec = {}
    rec.setdefault("installed_at", datetime.now().isoformat(timespec="seconds"))
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    rec["version"] = VERSION
    rec["install_dir"] = wdir
    rec["python"] = sys.executable
    rec["platform"] = sys.platform
    rec["packages_installed"] = sorted(set(rec.get("packages_installed", [])) | set(INSTALLED_PACKAGES))
    rec["shortcuts"] = sorted(set(rec.get("shortcuts", [])) | set(shortcuts))
    rec["firewall_files"] = [fw_files[0], fw_files[1]]
    if boot is not None:
        rec["boot_services"] = {"grabber": boot.get("grabber", False), "flux": boot.get("flux", False),
                                "created": boot.get("created", [])}
    try:
        with open(rec_path, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
    except OSError:
        pass
    # Seed .apexbos_manifest.json from shipped MANIFEST.json on first setup so future
    # updates can reliably perform 3-way hash comparisons for unmodified vs user-edited rules.
    shipped_manifest = os.path.join(wdir, "MANIFEST.json")
    local_manifest = os.path.join(wdir, ".apexbos_manifest.json")
    if os.path.isfile(shipped_manifest) and not os.path.isfile(local_manifest):
        try:
            shutil.copy2(shipped_manifest, local_manifest)
        except OSError:
            pass

    return {"boot": boot, "shortcuts": shortcuts, "record": rec_path, "firewall_files": fw_files}


def _describe_sdr(sdr: Dict[str, Any], device: int) -> str:
    parts = [f"mode={sdr.get('mode', 'auto')}", f"device={device}"]
    for k in ("rtl_tcp_bin", "rtl_sdr_bin", "rtlsdr_dll_dir"):
        if sdr.get(k):
            parts.append(f"{k}={sdr[k]}")
    return ", ".join(parts)


def collect_local_identities(target_host: str, extra_identities: Optional[List[str]] = None) -> List[str]:
    """Computes node identity hashes for this installation targeting `target_host`."""
    identities: List[str] = []

    def _add(val: str):
        if val and val not in identities:
            identities.append(val)

    if extra_identities:
        for eid in extra_identities:
            if eid and eid != "ApexNode_01":
                _add(str(eid).strip())

    try:
        import mosfet_client
        clean_host = mosfet_client.normalize_host_arg(target_host)
        ident = asyncio.run(mosfet_client.generate_identity(clean_host))
        _add(ident)
    except Exception:
        pass

    return identities


def build_banc_deploy_zip(
    output_zip: str,
    banc_port: int,
    auth_secret: str,
    encryption_key: str,
    identities: List[str],
    ip_mode: str = "auto",
) -> str:
    """Packages ApexBOSBanc.py, version.py, mosfet_auth.py, mosfet_client.py, banc.json, whitelist.txt, and requirements into a ZIP."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    banc_cfg = {
        "port": int(banc_port),
        "ui_port": int(banc_port) + 1,
        "ip_mode": ip_mode,
        "auth_secret": auth_secret,
        "encryption_key": encryption_key,
        "whitelist_file": "whitelist.txt",
        "db_path": "banc.db",
        "db_retention_sec": 86400,
        "stats_interval_sec": 300,
        "mirrors": [],
    }
    whitelist_txt = "\n".join(identities) + ("\n" if identities else "")
    reqs_txt = "cryptography\ncolorama\n"

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fn in ("ApexBOSBanc.py", "version.py", "mosfet_auth.py", "mosfet_client.py", "start_banc.sh"):
            src = os.path.join(base_dir, fn)
            if os.path.isfile(src):
                zinfo = zipfile.ZipInfo.from_file(src, arcname=fn)
                if fn.endswith(".sh"):
                    zinfo.external_attr = 0o755 << 16
                with open(src, "rb") as f_in:
                    zf.writestr(zinfo, f_in.read())
        zf.writestr("banc.json", json.dumps(banc_cfg, indent=2) + "\n")
        zf.writestr("whitelist.txt", whitelist_txt)
        zf.writestr("requirements_banc.txt", reqs_txt)
    return output_zip


def deploy_banc_via_ssh(
    host: str,
    ssh_user: str,
    ssh_port: int = 22,
    ssh_key: str = "",
    banc_port: int = 23009,
    auth_secret: str = "",
    encryption_key: str = "",
    identities: Optional[List[str]] = None,
    progress_cb=None,
) -> Tuple[bool, str]:
    """
    Packages ApexBOSBanc with whitelisted identities, SCPs the ZIP to the remote
    user's home directory, unzips it via SSH, installs cryptography if needed,
    and starts ApexBOSBanc.py in the background.
    """
    def _log(msg: str):
        if progress_cb:
            progress_cb(msg)

    clean_host = host.strip().strip("[]")
    if not clean_host or not ssh_user.strip():
        return False, "Remote host and SSH username are required."

    if not shutil.which("scp") or not shutil.which("ssh"):
        return False, "OpenSSH client ('ssh' and 'scp') not found on PATH."

    _log("Computing local node identities for whitelist...")
    idents = list(identities) if identities is not None else collect_local_identities(clean_host)
    ip_mode = config_loader.detect_ip_version(clean_host)

    with tempfile.TemporaryDirectory(prefix="apexbos_banc_deploy_") as td:
        zip_path = os.path.join(td, "banc_deploy.zip")
        _log("Packaging ApexBOSBanc + banc.json + whitelist.txt...")
        build_banc_deploy_zip(
            output_zip=zip_path,
            banc_port=banc_port,
            auth_secret=auth_secret,
            encryption_key=encryption_key,
            identities=idents,
            ip_mode=ip_mode,
        )

        scp_host = f"[{clean_host}]" if ":" in clean_host else clean_host
        scp_cmd = [
            "scp",
            "-P", str(int(ssh_port)),
            "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
        ]
        if ssh_key.strip():
            scp_cmd.extend(["-i", os.path.expanduser(ssh_key.strip())])
        scp_cmd.extend([zip_path, f"{ssh_user.strip()}@{scp_host}:~/banc_deploy.zip"])

        _log(f"Uploading banc_deploy.zip to {ssh_user.strip()}@{scp_host}:~/ ...")
        try:
            res_scp = subprocess.run(
                scp_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=45,
            )
        except Exception as exc:
            return False, f"SCP connection error: {exc}"
        if res_scp.returncode != 0:
            err = (res_scp.stderr or res_scp.stdout or f"exit code {res_scp.returncode}").strip()
            return False, f"SCP failed: {err}"

        remote_cmd = (
            "mkdir -p ~/ApexBOSBanc && cd ~/ApexBOSBanc && "
            "(unzip -o ~/banc_deploy.zip >/dev/null 2>&1 || python3 -m zipfile -e ~/banc_deploy.zip .) && "
            "chmod +x start_banc.sh 2>/dev/null || true; "
            "bash start_banc.sh"
        )
        ssh_cmd = [
            "ssh",
            "-p", str(int(ssh_port)),
            "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
        ]
        if ssh_key.strip():
            ssh_cmd.extend(["-i", os.path.expanduser(ssh_key.strip())])
        ssh_cmd.extend([f"{ssh_user.strip()}@{clean_host}", remote_cmd])

        cmd_display = f"ssh -p {ssh_port} {ssh_user.strip()}@{clean_host} \"{remote_cmd}\""
        _log(f"Starting ApexBOSBanc on {clean_host}:{banc_port} via SSH...")
        _log(f"Command: {cmd_display}")
        try:
            res_ssh = subprocess.run(
                ssh_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=60,
            )
        except Exception as exc:
            err_msg = f"SSH execution error: {exc}\nCommand: {cmd_display}"
            _log(f"[!] {err_msg}")
            return False, err_msg
        if res_ssh.returncode != 0:
            err_out = (res_ssh.stderr or res_ssh.stdout or f"exit code {res_ssh.returncode}").strip()
            if res_ssh.stdout and res_ssh.stdout.strip() and res_ssh.stdout.strip() not in err_out:
                err_out = f"{err_out}\n{res_ssh.stdout.strip()}"
            err_msg = f"SSH remote start failed. Exit code {res_ssh.returncode}.\nCommand: {cmd_display}\nDetails: {err_out}"
            _log(f"[!] {err_msg}")
            return False, err_msg
        else:
            if res_ssh.stdout and res_ssh.stdout.strip():
                for out_line in res_ssh.stdout.strip().splitlines():
                    _log(f"  {out_line}")

    return True, f"Cloud Banc deployed & started on {clean_host}:{banc_port} (whitelisted {len(idents)} identity/ies)."


# ---------------------------------------------------------------------------
# CLI Setup Wizard (for Headless, SSH, or --cli mode)
# ---------------------------------------------------------------------------

def _ask_secret(prompt: str) -> str:
    try:
        return getpass.getpass(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def print_cli_sec605_warning(use_color: Optional[bool] = None):
    """Prints the 47 U.S.C. Sec. 605 unauthorized communications warning in Red & Yellow for CLI Banc setup."""
    if use_color is None:
        try:
            _, use_color, _ = config_loader.init_terminal_mode(no_color=False, announce_fallback=False)
        except Exception:
            use_color = False
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "\u00a7".encode(enc)
        sec_sym = "\u00a7"
    except Exception:
        sec_sym = "Sec."
    bar = "=" * 78
    if use_color:
        r = "\033[91;1m"
        y = "\033[93m"
        bg = "\033[41;1;93m"
        rst = "\033[0m"
    else:
        r = y = bg = rst = ""
    print(f"\n{r}{bar}{rst}")
    print(f"{bg}  LEGAL WARNING: 47 U.S.C. {sec_sym} 605 - UNAUTHORIZED PUBLICATION OR USE OF COMMUNICATIONS  {rst}")
    print(f"{r}{bar}{rst}")
    print(f"{y}  Under {r}47 U.S.C. {sec_sym} 605{rst}{y}, unauthorized interception, divulgence, publication, or use{rst}")
    print(f"{y}  of non-public communications for your own benefit or another's benefit is{rst}")
    print(f"{y}  prohibited by federal law. Ensure your ApexBOSBanc deployment complies with law.{rst}")
    print(f"{r}{bar}{rst}")


def run_cli_wizard(
    auto_defaults: bool = False,
    auth_secret: Optional[str] = None,
    encryption_key: Optional[str] = None,
    device_index: Optional[int] = None,
    sdr_path: Optional[str] = None,
    atcs_device_index: Optional[int] = None,
    fred_device_index: Optional[int] = None,
    vox_device_index: Optional[int] = None,
    bell_device_index: Optional[int] = None,
) -> Dict[str, Any]:
    if vox_device_index is None:
        vox_device_index = bell_device_index
    """Runs the full interactive or automated CLI setup wizard."""
    print("=" * 78)
    print(f"  ApexBOS Setup & Deployment Wizard ({VERSION})")
    print("=" * 78)

    existing = load_existing_config()
    ex_auth, ex_key = existing_secrets(existing)
    ex_grab = (existing or {}).get("grabber", {})
    ex_ident = (
        ((existing or {}).get("common") or {}).get("banc", {}).get("identity")
        or ((existing or {}).get("engine", {}).get("connections", {})).get("identity")
    )
    if ex_ident and ex_ident != "ApexNode_01":
        node_identity = ex_ident
    else:
        node_identity = config_loader.generate_unique_identity()
    if existing:
        print(f"[i] Existing configuration found (version {existing.get('version', '?')}); "
              f"your previous settings are offered as defaults.")

    # 1. Dependencies
    missing = check_missing_dependencies()
    if missing:
        print(f"\n[!] Detected {len(missing)} missing Python package(s):")
        for pkg, _, desc in missing:
            print(f"    - {pkg:16s} ({desc})")
        if not auto_defaults:
            ans = input("\n[?] Install missing packages now via pip? [Y/n]: ").strip().lower()
            if ans in ("", "y", "yes"):
                for pkg, _, _ in missing:
                    print(f"[*] Installing {pkg}...")
                    ok = install_package_stream(pkg, output_callback=lambda l: print(f"    {l}"))
                    if not ok:
                        print(f"[!] Warning: Installation of {pkg} reported issues.")
        else:
            for pkg, _, _ in missing:
                install_package_stream(pkg)
    else:
        print("[+] All core dependencies verified and installed.")

    missing_opt = check_missing_optional_dependencies()
    if missing_opt:
        print("\n[TIP] Recommended optional package(s) for ApexBOSVox speaker voice:")
        for pkg, _, desc in missing_opt:
            print(f"    - {pkg:16s} ({desc})")
        if not auto_defaults and sys.stdin is not None and sys.stdin.isatty():
            ans_opt = input("[?] Install recommended 'sounddevice' now via pip? [Y/n]: ").strip().lower()
            if ans_opt in ("", "y", "yes"):
                for pkg, _, _ in missing_opt:
                    print(f"[*] Installing {pkg}...")
                    ok_opt = install_package_stream(pkg, output_callback=lambda l: print(f"    {l}"))
                    if not ok_opt:
                        print(f"[!] Note: Could not install {pkg} (ApexBOSVox will fall back to pygame.mixer).")
        else:
            print("    -> Install anytime with: pip install sounddevice (ApexBOSVox falls back to pygame.mixer if omitted).")

    # 2. Deployment Topology
    print("\n--- Step 2: Deployment Topology ---")
    print("  [1] Local Network Only (IPv4, No Banc)")
    print("  [2] With Cloud Support (ApexBOSBanc Present)")
    print("  [3] Engines and Viewers Only (Display Workstation / Client)")
    if auto_defaults:
        dep_choice = "2"
    else:
        dep_choice = input("[?] Select deployment option [1-3] (default: 2): ").strip() or "2"

    if dep_choice == "3":
        deployment_mode = "engines_viewers"
    elif dep_choice == "1":
        deployment_mode = "local"
    else:
        deployment_mode = "cloud"

    banc_location = "remote"
    banc_host = "127.0.0.1"
    banc_port = 23009
    ip_ver = "ipv4"
    packet_source = "flux"
    flux_mcast_group = "239.1.1.1"
    flux_mcast_port = 23003

    if deployment_mode == "engines_viewers":
        print("\n--- Step 3: Packet Source & Network Connection ---")
        print("  Select the source of packets for Engines and Viewers:")
        print("    [1] Network Flux Relay (UDP Multicast)")
        print("    [2] ApexBOSBanc Cloud Server (TCP)")
        if auto_defaults:
            src_choice = "1"
        else:
            src_choice = input("[?] Select packet source [1-2] (default: 1): ").strip() or "1"

        packet_source = "banc" if src_choice == "2" else "flux"

        if packet_source == "flux":
            ex_conn = (existing or {}).get("engine", {}).get("connections", {})
            ex_mcast = (existing or {}).get("common", {}).get("multicast", {})
            default_grp = ex_conn.get("mcast_group") or ex_mcast.get("flux_group") or "239.1.1.1"
            default_prt = str(ex_conn.get("mcast_port") or ex_mcast.get("flux_port") or 23003)

            if auto_defaults:
                flux_mcast_group = default_grp
                flux_mcast_port = int(default_prt)
            else:
                grp_in = input(f"[?] Flux Multicast Group (default: {default_grp}): ").strip() or default_grp
                flux_mcast_group = grp_in
                prt_in = input(f"[?] Flux Multicast Port (default: {default_prt}): ").strip() or default_prt
                flux_mcast_port = int(prt_in) if prt_in.isdigit() else 23003

            print(f"[+] Configured Flux packet source: {flux_mcast_group}:{flux_mcast_port}")
            auth = auth_secret or ex_auth or config_loader.generate_auth_secret()
            key = encryption_key if config_loader.is_valid_encryption_key(encryption_key) else (ex_key or config_loader.generate_encryption_key())
            banc_host = "none"
            banc_port = 23009
            banc_location = "none"
        else:
            print_cli_sec605_warning()
            flux_mcast_group = None
            flux_mcast_port = None
            ex_conn = (existing or {}).get("engine", {}).get("connections", {})
            ex_banc = (existing or {}).get("common", {}).get("banc", {})
            default_b_host = ex_conn.get("banc_host") or ex_banc.get("host") or "127.0.0.1"
            if str(default_b_host).strip().lower() in ("none", "null"):
                default_b_host = "127.0.0.1"
            default_b_port = str(ex_conn.get("banc_port") or ex_banc.get("port") or 23009)
            default_ep = f"{default_b_host}:{default_b_port}"

            if auto_defaults:
                host_in = default_ep
            else:
                host_in = input(f"[?] Remote Banc IP/Host and Port (default: {default_ep}): ").strip() or default_ep
            banc_host, banc_port = parse_endpoint(host_in, default_port=int(default_b_port) if default_b_port.isdigit() else 23009)
            banc_location = "remote"

            if auth_secret:
                auth = auth_secret
            elif auto_defaults:
                auth = ex_auth or config_loader.generate_auth_secret()
            else:
                hint = "Enter keeps the existing one" if ex_auth else "Enter generates a random one"
                while True:
                    first = _ask_secret(f"[?] Banc authentication secret (auth_secret; {hint}): ")
                    if not first:
                        auth = ex_auth or config_loader.generate_auth_secret()
                        if not ex_auth:
                            print(f"    Generated auth_secret: {auth}")
                        break
                    if len(first) < config_loader.MIN_AUTH_SECRET_LEN:
                        print(f"    Too short: use at least {config_loader.MIN_AUTH_SECRET_LEN} characters.")
                        continue
                    if _ask_secret("[?] Repeat the secret: ") != first:
                        print("    The two entries do not match; try again.")
                        continue
                    auth = first
                    break

            if encryption_key and config_loader.is_valid_encryption_key(encryption_key):
                key = encryption_key.strip()
            elif auto_defaults:
                key = ex_key or config_loader.generate_encryption_key()
            else:
                print("  Encryption key (Fernet):")
                print("    [1] Paste an EXISTING key from Banc server (Recommended)")
                print("    [2] Generate a NEW key")
                if ex_key:
                    print("    [3] Keep the key already in config.json")
                default_choice = "3" if ex_key else "1"
                choice = input(f"[?] Select [1-{3 if ex_key else 2}] (default {default_choice}): ").strip() or default_choice
                if choice == "3" and ex_key:
                    key = ex_key
                elif choice == "2":
                    key = config_loader.generate_encryption_key()
                    print(f"    Generated encryption_key: {key}")
                else:
                    while True:
                        typed = input("[?] Paste the existing encryption key: ").strip()
                        if config_loader.is_valid_encryption_key(typed):
                            key = typed
                            break
                        print("    Not a valid key (must be 44 characters of URL-safe base64).")

            ip_ver = config_loader.detect_ip_version(banc_host)
            print(f"[+] Configured Banc packet source at {banc_host}:{banc_port} (Detected protocol: {ip_ver.upper()})")
            idents = collect_local_identities(banc_host, extra_identities=[node_identity])
            print("\n  [!] Reminder: Ensure your workstation identity is whitelisted on the remote Banc server (whitelist.txt):")
            for ident in idents:
                print(f"        - {ident}")

        # Set defaults for bypassed steps
        num_procs = 0
        chans_input = None
        parsed_ports = None
        dev = 0
        atcs_dev = config_loader.DEFAULT_ATCS_DEVICE
        fred_dev = config_loader.DEFAULT_FRED_DEVICE
        vox_dev = config_loader.DEFAULT_VOX_DEVICE
        latch_enabled = False
        latch_chans = "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6"
        fred_enabled = False
        fred_chans = "EOT,DPU3,DPU4"
        vox_enabled = False
        vox_chans = config_loader.DEFAULT_VOX_CHANS
        gain_val = "auto"
        ppm_val = 0
        sdr = {"mode": "auto", "rtl_sdr_bin": None, "rtl_tcp_bin": None, "rtlsdr_dll_dir": None}

    elif deployment_mode == "cloud":
        print("\n--- Step 3: Cloud Banc Configuration ---")
        print_cli_sec605_warning()
        print("  [A] Local Banc (Runs locally or on LAN on IPv4: 127.0.0.1)")
        print("  [B] Remote Cloud Banc (Hosted on remote cloud computer)")
        if auto_defaults:
            sub_choice = "B"
        else:
            sub_choice = input("[?] Select cloud location [A-B] (default: B): ").strip().upper() or "B"

        if sub_choice == "A":
            banc_location = "local"
            banc_host = "127.0.0.1"
        else:
            banc_location = "remote"
            if auto_defaults:
                remote_mode = "1"
                host_in = "127.0.0.1:23009"
                banc_host, banc_port = parse_endpoint(host_in)
            else:
                print("\n  Remote Cloud Banc Setup:")
                print("    [1] Already have Banc installed (enter host, port, secret & encryption key)")
                print("    [2] Setup Cloud Banc from scratch (deploy via SSH/SCP to a cloud Linux VM)")
                remote_mode = input("[?] Select remote Banc option [1-2] (default: 1): ").strip() or "1"

                if remote_mode == "2":
                    print("\n  --- Cloud Linux VM Prerequisites ---")
                    print("  A cloud Linux VM must be running with SSH access in a cloud such as AWS, Azure, or Google Cloud.")
                    print("  Ensure Python 3 is installed and inbound TCP ports for SSH (22) and Banc (23009) are open.")
                    input("  Press Enter once your Linux VM is ready (Next)... ")
                    while True:
                        vm_host = input("[?] Remote VM Host / IP (default 127.0.0.1): ").strip() or "127.0.0.1"
                        ssh_user = input("[?] SSH Username (e.g. ubuntu, ec2-user, azureuser): ").strip()
                        ssh_port_in = input("[?] SSH Port (default 22): ").strip() or "22"
                        banc_port_in = input("[?] Banc Port (default 23009): ").strip() or "23009"
                        ssh_key = input("[?] Path to SSH private key (.pem/id_rsa, optional): ").strip()
                        ssh_port = int(ssh_port_in) if ssh_port_in.isdigit() else 22
                        banc_port = int(banc_port_in) if banc_port_in.isdigit() else 23009
                        banc_host = vm_host.strip("[]")

                        auth_secret = auth_secret or ex_auth or config_loader.generate_auth_secret()
                        encryption_key = (
                            encryption_key if config_loader.is_valid_encryption_key(encryption_key)
                            else (ex_key or config_loader.generate_encryption_key())
                        )
                        ok_dep, dep_msg = deploy_banc_via_ssh(
                            host=banc_host,
                            ssh_user=ssh_user,
                            ssh_port=ssh_port,
                            ssh_key=ssh_key,
                            banc_port=banc_port,
                            auth_secret=auth_secret,
                            encryption_key=encryption_key,
                            identities=collect_local_identities(banc_host, extra_identities=[node_identity]),
                            progress_cb=lambda m: print(f"    [*] {m}"),
                        )
                        if ok_dep:
                            print(f"  [+] {dep_msg}")
                            break
                        print(f"\n  [!] Deployment Error: {dep_msg}")
                        retry = input("  [?] Retry / edit connection [R], proceed anyway [P], or switch to existing Banc [E]? [R/p/e]: ").strip().lower()
                        if retry in ("p", "proceed"):
                            print("  [!] Proceeding with setup anyway. Remote Banc configuration will be saved to config.json.")
                            banc_host = vm_host.strip("[]")
                            banc_port = int(banc_port_in) if str(banc_port_in).isdigit() else 23009
                            break
                        elif retry in ("e", "existing"):
                            host_in = input("[?] Enter remote Banc IP/Host and Port: ").strip() or "127.0.0.1:23009"
                            banc_host, banc_port = parse_endpoint(host_in)
                            break
                else:
                    host_in = input("[?] Enter remote Banc IP/Host and Port [e.g. [2600:1f18::1]:23009 or 127.0.0.1:23009]: ").strip() or "127.0.0.1:23009"
                    banc_host, banc_port = parse_endpoint(host_in)
                    idents = collect_local_identities(banc_host, extra_identities=[node_identity])
                    print("\n  [!] Reminder: Ensure your applications (Flux, Engine, Viewer, Creator) are whitelisted")
                    print("      on the remote Banc server (whitelist.txt). Local node identities:")
                    for ident in idents:
                        print(f"        - {ident}")

        ip_ver = config_loader.detect_ip_version(banc_host)
        print(f"[+] Configured Banc at {banc_host}:{banc_port} (Detected protocol: {ip_ver.upper()})")

    if deployment_mode != "engines_viewers":
        # 4. Security
        print("\n--- Step 4: Security (authentication secret & encryption key) ---")
        if deployment_mode == "local":
            auth = auth_secret or ex_auth or config_loader.generate_auth_secret()
            key = encryption_key if config_loader.is_valid_encryption_key(encryption_key) else (ex_key or config_loader.generate_encryption_key())
            print("  Local-only mode: unique credentials were generated automatically and stored in config.json.")
        else:
            # --- auth_secret ---
            if auth_secret:
                auth = auth_secret
            elif auto_defaults:
                auth = ex_auth or config_loader.generate_auth_secret()
            else:
                hint = "Enter keeps the existing one" if ex_auth else "Enter generates a random one"
                while True:
                    first = _ask_secret(f"[?] Banc authentication secret (auth_secret; {hint}): ")
                    if not first:
                        auth = ex_auth or config_loader.generate_auth_secret()
                        if not ex_auth:
                            print(f"    Generated auth_secret: {auth}")
                            print("    (write it down - every node using this Banc needs the same secret)")
                        break
                    if len(first) < config_loader.MIN_AUTH_SECRET_LEN:
                        print(f"    Too short: use at least {config_loader.MIN_AUTH_SECRET_LEN} characters.")
                        continue
                    if _ask_secret("[?] Repeat the secret: ") != first:
                        print("    The two entries do not match; try again.")
                        continue
                    auth = first
                    break

            # --- encryption key ---
            if encryption_key and config_loader.is_valid_encryption_key(encryption_key):
                key = encryption_key.strip()
            elif auto_defaults:
                key = ex_key or config_loader.generate_encryption_key()
            else:
                print("  Encryption key (Fernet):")
                print("    [1] Generate a NEW key (setting up a new Banc deployment)")
                print("    [2] Enter an EXISTING key (joining an existing Banc / other nodes)")
                if ex_key:
                    print("    [3] Keep the key already in config.json")
                default_choice = "3" if ex_key else "1"
                choice = input(f"[?] Select [1-{3 if ex_key else 2}] (default {default_choice}): ").strip() or default_choice
                if choice == "3" and ex_key:
                    key = ex_key
                elif choice == "2":
                    while True:
                        typed = input("[?] Paste the existing encryption key: ").strip()
                        if config_loader.is_valid_encryption_key(typed):
                            key = typed
                            break
                        print("    Not a valid key (must be 44 characters of URL-safe base64).")
                else:
                    key = config_loader.generate_encryption_key()
                    print(f"    Generated encryption_key: {key}")
                    print("    (stored in config.json; copy it to every node that talks to this Banc)")

        # 5. Grabber Channels & Processes
        print("\n--- Step 5: Radio Channels & Multiprocessing Setup (1 RTL-SDR, Bias-T ON, Auto-tune OFF) ---")
        max_procs = config_loader.get_max_allowed_procs()
        cpu_threads = os.cpu_count()
        if cpu_threads:
            print(f"  CPU detected: {cpu_threads} logical threads (max recommended Grabber processes: {max_procs})")
        else:
            print(f"  Max recommended Grabber processes: {max_procs}")

        # Channels
        default_chans_str = str(ex_grab.get("chans") or "")
        if not default_chans_str:
            if isinstance(ex_grab.get("channels"), (list, tuple)):
                default_chans_str = ", ".join(str(c) for c in ex_grab.get("channels"))
            else:
                default_chans_str = config_loader.DEFAULT_CHANNELS_STR

        # Initial 220 MHz Channel Scan Option
        scan_opt_in = False
        if "--scan" in sys.argv:
            scan_opt_in = True
        elif not auto_defaults:
            print("\n  [Initial 220 MHz Channel Scan & SDR Calibration]")
            print("  ApexBOS can perform an initial channel scan (10s dwell per channel) to automatically")
            print("  detect active PTC frequencies in your area and calibrate SDR tuner PPM.")
            opt_ans = input("  [?] Perform initial 220 MHz channel scan now? [y/N]: ").strip().lower()
            if opt_ans in ("y", "yes"):
                scan_opt_in = True

        if scan_opt_in:
            print("\n  [*] Starting initial 220 MHz channel scan (10.0s dwell per channel)...")
            try:
                import ApexBOSScanner
                scan_dev = device_index if device_index is not None else int(ex_grab.get("device", 0) if str(ex_grab.get("device", 0)).isdigit() else 0)
                ex_ppm_val = int(ex_grab.get("ppm", ex_grab.get("frequency_correction", 0)))
                ex_gain_raw = str(ex_grab.get("gain", "20.7"))
                ex_gain_val = float(ex_gain_raw) if ex_gain_raw.replace('.', '', 1).isdigit() else 20.7
                use_mock_scan = ("--mock" in sys.argv or os.environ.get("APEXBOS_MOCK_SCAN") == "1")

                s_ch = int(_arg_value("--start-ch") or ex_grab.get("start_ch") or 97)
                e_ch = int(_arg_value("--end-ch") or ex_grab.get("end_ch") or 176)
                dwell_arg = _arg_value("--dwell") or _arg_value("-d")
                dwell_val = float(dwell_arg) if dwell_arg else 10.0
                inband_arg = _arg_value("--inband-duration")
                inband_val = float(inband_arg) if inband_arg else 10.0
                opt_arg = _arg_value("--opt-duration")
                opt_val = float(opt_arg) if opt_arg else 5.0

                scanner = ApexBOSScanner.ApexBOSChannelScanner(
                    start_ch=s_ch,
                    end_ch=e_ch,
                    base_ppm=ex_ppm_val,
                    gain=ex_gain_val,
                    device_idx=scan_dev,
                    bias_tee=True,
                    probe_duration_sec=dwell_val,
                    inband_duration=inband_val,
                    opt_duration_sec=opt_val,
                    use_mock=use_mock_scan,
                    verbose=True,
                )
                scanner.run()

                if scanner.active_channels:
                    sorted_detected = sorted(scanner.active_channels)
                    locked_set = set(getattr(scanner, "crc_verified_channels", set())) & set(sorted_detected)
                    for ch, info in scanner.scan_results.items():
                        if info.get("crc_5s", 0) > 0:
                            locked_set.add(ch)
                    locked_detected = sorted(locked_set)
                    chans_tokens = [f"{c}." if c in locked_set else str(c) for c in sorted_detected]
                    chans_tokens_str = ", ".join(chans_tokens)
                    rec_ppm = scanner.recommended_ppm
                    peak_rssi = max((r["avg_rssi"] for r in scanner.scan_results.values()), default=-20.0)
                    rec_gain = 16.6 if peak_rssi > -6.0 else (20.7 if peak_rssi > -12.0 else 22.9)

                    print("\n  " + "=" * 68)
                    print(f"  Initial Scan Complete: {len(sorted_detected)} Active Channels Detected")
                    print(f"    Channels (--chans)  : {chans_tokens_str}")
                    print(f"    Locked (CRC Valid)  : {', '.join(f'{c}.' for c in locked_detected) if locked_detected else 'None'}")
                    print(f"    Consensus PPM       : {rec_ppm:+d}")
                    print(f"    Recommended Gain    : {rec_gain:.1f} dB")
                    print("  " + "=" * 68)

                    apply_scan_defaults = True
                    if not auto_defaults:
                        apply_ans = input("  [?] Offer scan results as default configuration for the Grabber? [Y/n]: ").strip().lower()
                        if apply_ans in ("n", "no"):
                            apply_scan_defaults = False

                    if apply_scan_defaults:
                        default_chans_str = chans_tokens_str
                        ex_grab["chans"] = chans_tokens_str
                        ex_grab["ppm"] = rec_ppm
                        ex_grab["gain"] = f"{rec_gain:.1f}"
                        calc_procs = min(len(sorted_detected), max_procs)
                        ex_grab["process_count"] = calc_procs
                        suggested_p = config_loader.generate_default_ports(sorted_detected, calc_procs)
                        ex_grab["ports"] = suggested_p
                        print(f"  [+] Applied scan results as defaults for channels ({len(locked_detected)} locked), PPM, and gain.")
                else:
                    print("\n  [!] Initial scan completed, but no active channels were detected.")
                    print("      Continuing with standard defaults.")
            except Exception as scan_err:
                print(f"\n  [!] Initial scan encountered an error: {scan_err}")
                print("      Continuing with standard defaults.")

        print("  Specify PTC channels to monitor (comma-separated or ranges).")
        print("  Tip: Lock a channel to prevent re-tuning by appending '.' or 'l' (e.g. 101, 102., 107l).")
        if auto_defaults:
            chans_input = default_chans_str
        else:
            chans_input = prompt_editable(f"[?] PTC channels list (use arrows/del/backspace to edit)", default_chans_str)

        raw_chans, clean_channels, locked_channels = config_loader.parse_channels_with_locks(chans_input)
        print(f"  Configured: {len(clean_channels)} channels ({len(locked_channels)} locked): {clean_channels[:6]}... (locked: {sorted(list(locked_channels)) if locked_channels else 'none'})")

        # Number of processes
        default_procs = str(min(int(ex_grab.get("process_count", 2)), max_procs))
        if auto_defaults:
            procs_in = default_procs
        else:
            procs_in = input(f"[?] Number of Grabber processes for the single RTL-SDR? [1-{max_procs}] (default: {default_procs}): ").strip() or default_procs
        try:
            num_procs = max(1, min(max_procs, int(procs_in)))
        except ValueError:
            num_procs = min(2, max_procs)

        # Network ports per process
        # Automatically suggest ports corresponding to the specified channel numbers (18000 + channel_no)
        suggested_ports = config_loader.generate_default_ports(clean_channels, num_procs)
        default_ports_str = ", ".join(str(p) for p in suggested_ports)

        print(f"  Suggested --procs ports based on channels: {default_ports_str}")
        print(f"  Select network port for each process (ZMQ PUB --procs option for Grabber).")
        if auto_defaults:
            ports_input = default_ports_str
        else:
            ports_input = prompt_editable(f"[?] Network ports for {num_procs} process(es) (comma-separated)", default_ports_str)

        parsed_ports = []
        for p in ports_input.split(","):
            p = p.strip()
            if p.isdigit() and 1024 <= int(p) <= 65535:
                parsed_ports.append(int(p))
        while len(parsed_ports) < num_procs:
            fallback_p = suggested_ports[len(parsed_ports)] if len(parsed_ports) < len(suggested_ports) else ((max(parsed_ports) + 1) if parsed_ports else 18071)
            next_p = fallback_p
            while next_p in parsed_ports:
                next_p += 1
            parsed_ports.append(next_p)
        parsed_ports = parsed_ports[:num_procs]

        print(f"  * Grabber processes ({num_procs}) will broadcast on ZMQ ports: {', '.join(str(p) for p in parsed_ports)}")
        print(f"  * (Note: Grabber automatically re-arranges channels for each proc at runtime)")

        # 6. SDR hardware
        print("\n--- Step 6: SDR Hardware & Interface ---")
        ex_latch = (existing or {}).get("latch", {}) if isinstance((existing or {}).get("latch"), dict) else {}
        ex_fred = (existing or {}).get("fred", {}) if isinstance((existing or {}).get("fred"), dict) else {}
        ex_vox = (existing or {}).get("vox", {}) if isinstance((existing or {}).get("vox"), dict) else ((existing or {}).get("bell", {}) if isinstance((existing or {}).get("bell"), dict) else {})
        default_dev = int(ex_grab.get("device", 0)) if str(ex_grab.get("device", 0)).isdigit() else 0
        raw_atcs_def = ex_latch.get("device", ex_grab.get("atcs_device", config_loader.DEFAULT_ATCS_DEVICE))
        default_atcs_dev = int(raw_atcs_def) if str(raw_atcs_def).isdigit() else config_loader.DEFAULT_ATCS_DEVICE
        raw_fred_def = ex_fred.get("device", ex_grab.get("fred_device", config_loader.DEFAULT_FRED_DEVICE))
        default_fred_dev = int(raw_fred_def) if str(raw_fred_def).isdigit() else config_loader.DEFAULT_FRED_DEVICE
        raw_vox_def = ex_vox.get("device", ex_grab.get("vox_device", ex_grab.get("bell_device", config_loader.DEFAULT_VOX_DEVICE)))
        default_vox_dev = int(raw_vox_def) if str(raw_vox_def).isdigit() else config_loader.DEFAULT_VOX_DEVICE

        if device_index is not None:
            dev = max(0, int(device_index))
        elif auto_defaults:
            dev = default_dev
        else:
            dev_in = input(f"[?] SDR device index for PTC 220 MHz Grabber (--device; 0 = first dongle) (default: {default_dev}): ").strip()
            dev = max(0, int(dev_in)) if dev_in.isdigit() else default_dev

        if atcs_device_index is not None:
            atcs_dev = max(0, int(atcs_device_index))
        elif auto_defaults:
            atcs_dev = default_atcs_dev
        else:
            atcs_in = input(f"[?] SDR device index for ATCS 900 MHz (ApexBOSLatch --device) (default: {default_atcs_dev}): ").strip()
            atcs_dev = max(0, int(atcs_in)) if atcs_in.isdigit() else default_atcs_dev

        if fred_device_index is not None:
            fred_dev = max(0, int(fred_device_index))
        elif auto_defaults:
            fred_dev = default_fred_dev
        else:
            fred_in = input(f"[?] SDR device index for EOT/HOT 450 MHz (ApexBOSFred --device) (default: {default_fred_dev}): ").strip()
            fred_dev = max(0, int(fred_in)) if fred_in.isdigit() else default_fred_dev

        if vox_device_index is not None:
            vox_dev = max(0, int(vox_device_index))
        elif auto_defaults:
            vox_dev = default_vox_dev
        else:
            vox_in = input(f"[?] SDR device index for AAR 160 MHz Voice & DTMF (ApexBOSVox --device) (default: {default_vox_dev}): ").strip()
            vox_dev = max(0, int(vox_in)) if vox_in.isdigit() else default_vox_dev

        default_gain = str(ex_grab.get("gain", "auto"))
        if auto_defaults:
            gain_val = default_gain
        else:
            gain_in = input(f"[?] RTL-SDR tuner gain in dB, or 'auto' for AGC (default: {default_gain}): ").strip()
            gain_val = gain_in if gain_in else default_gain

        default_ppm = int(ex_grab.get("ppm", ex_grab.get("frequency_correction", 0)))
        if auto_defaults:
            ppm_val = default_ppm
        else:
            ppm_in = input(f"[?] RTL-SDR frequency correction in PPM (default: {default_ppm}): ").strip()
            try:
                ppm_val = int(ppm_in) if ppm_in else default_ppm
            except ValueError:
                ppm_val = default_ppm

        existing_sdr = config_loader._sdr_from_cfg(ex_grab)
        default_sdr_mode = str(ex_grab.get("sdr_mode") or existing_sdr.get("mode") or "auto").strip().lower()
        if default_sdr_mode not in ("auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"):
            default_sdr_mode = "auto"

        print("  Select SDR hardware access mode:")
        print("    [1] auto    (probe and auto-detect available interface)")
        print("    [2] pipe    (read raw I/Q from rtl_sdr subprocess pipe)")
        print("    [3] tcp     (connect to rtl_tcp server locally or over network)")
        print("    [4] rtlsdr  (read raw I/Q directly using Python rtlsdr package)")
        print("    [5] rsptcp  (SDRplay RSP1B/RSP1A/RSPdx via rsp_tcp server)")
        print("    [6] soapy   (SDRplay/Airspy/HackRF/RTL-SDR via SoapySDR CS16)")
        print("    [7] stdin   (read raw I/Q from standard input)")

        if auto_defaults:
            sdr_mode_choice = default_sdr_mode
        else:
            mode_in = input(f"[?] SDR access mode [auto/pipe/tcp/rtlsdr/rsptcp/soapy/stdin] (default: {default_sdr_mode}): ").strip().lower()
            mode_map = {"1": "auto", "2": "pipe", "3": "tcp", "4": "rtlsdr", "5": "rsptcp", "6": "soapy", "7": "stdin"}
            sdr_mode_choice = mode_map.get(mode_in, mode_in) if mode_in else default_sdr_mode
            if sdr_mode_choice not in ("auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"):
                sdr_mode_choice = default_sdr_mode

        default_tcp_host = str(ex_grab.get("rtl_tcp_host") or existing_sdr.get("rtl_tcp_host") or "127.0.0.1").strip()
        default_tcp_port = int(ex_grab.get("rtl_tcp_port") or existing_sdr.get("rtl_tcp_port") or 1234)

        if sdr_mode_choice in ("tcp", "rsptcp"):
            srv_lbl = "RSP-TCP" if sdr_mode_choice == "rsptcp" else "RTL-TCP"
            if auto_defaults:
                tcp_host_val = default_tcp_host
                tcp_port_val = default_tcp_port
            else:
                host_in = input(f"[?] {srv_lbl} server host/IP (default: {default_tcp_host}): ").strip()
                tcp_host_val = host_in if host_in else default_tcp_host
                port_in = input(f"[?] {srv_lbl} server port (default: {default_tcp_port}): ").strip()
                try:
                    tcp_port_val = int(port_in) if port_in else default_tcp_port
                except ValueError:
                    tcp_port_val = default_tcp_port
        else:
            tcp_host_val = default_tcp_host
            tcp_port_val = default_tcp_port

        has_existing_paths = any(existing_sdr.get(k) for k in ("rtl_sdr_bin", "rtl_tcp_bin", "rsp_tcp_bin", "rtlsdr_dll_dir"))
        env = config_loader.detect_sdr_environment(existing_sdr.get("rtlsdr_dll_dir"))
        print(f"  rtl_sdr  (pipe)  : {env['rtl_sdr_on_path'] or 'not found'}")
        print(f"  rtl_tcp  (TCP)   : {env['rtl_tcp_on_path'] or 'not found'}")
        rtlsdr_desc = "OK" + (f" ({env['auto_rtlsdr_dll_dir']})" if env.get("auto_rtlsdr_dll_dir") else "")
        print(f"  pyrtlsdr library : {rtlsdr_desc if env['pyrtlsdr_ok'] else 'not available (' + str(env['pyrtlsdr_error']) + ')'}")
        rsp_desc = env.get("rsp_tcp_bin") or ("API detected (install rsp_tcp)" if env.get("sdrplay_api_ok") else "not found")
        print(f"  SDRplay rsp_tcp  : {rsp_desc}")
        soapy_desc = "OK" if env.get("soapysdr_ok") else f"not available ({env.get('soapysdr_error')})"
        print(f"  SoapySDR library : {soapy_desc}")

        auto_ready = (
            (sdr_mode_choice == "rsptcp" and bool(env.get("rsp_tcp_bin")))
            or (sdr_mode_choice == "soapy" and bool(env.get("soapysdr_ok")))
            or (sdr_mode_choice == "rtlsdr" and bool(env.get("pyrtlsdr_ok")))
            or (sdr_mode_choice == "pipe" and bool(env.get("rtl_sdr_on_path")))
            or (sdr_mode_choice in ("auto", "tcp") and bool(env.get("rtl_tcp_on_path") or env.get("rtl_sdr_on_path") or env.get("pyrtlsdr_ok")))
        )

        sdr: Dict[str, Any]
        if sdr_path:
            sdr = config_loader.build_sdr_settings(sdr_path, env)
            if sdr.get("error"):
                print(f"[!] {sdr['error']}")
        elif has_existing_paths:
            sdr = dict(existing_sdr)
            print(f"  Keeping previously configured SDR paths: {_describe_sdr(sdr, dev)}")
        elif auto_ready or auto_defaults:
            sdr = config_loader.build_sdr_settings(None, env)
        else:
            print("  No SDR tools/libraries were auto-detected in PATH or standard install folders.")
            if sys.platform == "win32":
                print("  Note: Zadig only installs the WinUSB kernel driver; drop rtlsdr.dll + libusb-1.0.dll")
                print("  into the ApexBOS folder, or enter the folder path below.")
            else:
                print("  Enter the path to rtl_tcp / rtl_sdr / rsp_tcp, or the folder containing them.")
            sdr = config_loader.build_sdr_settings(None, env)
            while True:
                p_in = input("[?] SDR tools path (Enter to skip): ").strip()
                if not p_in:
                    break
                cand = config_loader.build_sdr_settings(p_in, env)
                if cand.get("error"):
                    print(f"    {cand['error']}")
                    continue
                sdr = cand
                break
        sdr["mode"] = sdr_mode_choice
        sdr["rtl_tcp_host"] = tcp_host_val
        sdr["rtl_tcp_port"] = tcp_port_val
        print(f"[+] Grabber SDR settings: {_describe_sdr(sdr, dev)} (mode: {sdr_mode_choice})")

        if sdr.get("mode") == "rtlsdr" and importlib.util.find_spec("rtlsdr") is None:
            do_inst = True if auto_defaults else (input("[?] Direct mode needs the 'pyrtlsdr' package. Install it now? [Y/n]: ").strip().lower() in ("", "y", "yes"))
            if do_inst:
                ensure_pyrtlsdr(output_callback=lambda l: print(f"    {l}"))

        # 7. Dedicated ATCS (ApexBOSLatch) Configuration (no scanner)
        print("\n--- Step 7: ATCS 900 MHz (ApexBOSLatch) Configuration ---")
        default_latch_en = bool(ex_latch.get("enabled", True))
        default_latch_chans = str(ex_latch.get("chans") or "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6")
        default_latch_gain = str(ex_latch.get("gain", gain_val) or gain_val).strip()
        try:
            default_latch_ppm = int(ex_latch.get("ppm", ppm_val))
        except (ValueError, TypeError):
            default_latch_ppm = ppm_val
        if auto_defaults:
            latch_enabled = default_latch_en
            latch_chans = default_latch_chans
            latch_gain_val = default_latch_gain
            latch_ppm_val = default_latch_ppm
        else:
            en_def_s = "Y/n" if default_latch_en else "y/N"
            en_in = input(f"[?] Include ApexBOSLatch (900 MHz ATCS) on Launcher? [{en_def_s}]: ").strip().lower()
            latch_enabled = default_latch_en if not en_in else (en_in in ("y", "yes"))
            if latch_enabled:
                ch_in = input(
                    f"[?] ATCS channels to monitor (BCP1-BCP6, MCP1-MCP6, or 1-6,11-16) (default: {default_latch_chans}): "
                ).strip()
                latch_chans = ch_in if ch_in else default_latch_chans
                lg_in = input(f"[?] Latch SDR Tuner Gain (dB or 'auto') (default: {default_latch_gain}): ").strip()
                latch_gain_val = lg_in if lg_in else default_latch_gain
                lp_in = input(f"[?] Latch SDR Freq Correction PPM (default: {default_latch_ppm}): ").strip()
                try:
                    latch_ppm_val = int(lp_in) if lp_in else default_latch_ppm
                except ValueError:
                    latch_ppm_val = default_latch_ppm
            else:
                latch_chans = default_latch_chans
                latch_gain_val = default_latch_gain
                latch_ppm_val = default_latch_ppm

        # 8. Dedicated EOT/HOT/DPU/RLC (ApexBOSFred) Configuration (no scanner)
        print("\n--- Step 8: EOT/HOT/DPU/RLC 450 MHz (ApexBOSFred) Configuration ---")
        default_fred_en = bool(ex_fred.get("enabled", True))
        default_fred_chans = str(ex_fred.get("chans") or "EOT,DPU3,DPU4")
        default_fred_gain = str(ex_fred.get("gain", gain_val) or gain_val).strip()
        try:
            default_fred_ppm = int(ex_fred.get("ppm", ppm_val))
        except (ValueError, TypeError):
            default_fred_ppm = ppm_val
        if auto_defaults:
            fred_enabled = default_fred_en
            fred_chans = default_fred_chans
            fred_gain_val = default_fred_gain
            fred_ppm_val = default_fred_ppm
        else:
            en_def_s = "Y/n" if default_fred_en else "y/N"
            en_in = input(f"[?] Include ApexBOSFred (450 MHz EOT/HOT/DPU/RLC) on Launcher? [{en_def_s}]: ").strip().lower()
            fred_enabled = default_fred_en if not en_in else (en_in in ("y", "yes"))
            if fred_enabled:
                ch_in = input(
                    f"[?] Fred channels (EOT,HOT,DPU1-4,RLC1-5 or 1-11) (default: {default_fred_chans}): "
                ).strip()
                fred_chans = ch_in if ch_in else default_fred_chans
                fg_in = input(f"[?] Fred SDR Tuner Gain (dB or 'auto') (default: {default_fred_gain}): ").strip()
                fred_gain_val = fg_in if fg_in else default_fred_gain
                fp_in = input(f"[?] Fred SDR Freq Correction PPM (default: {default_fred_ppm}): ").strip()
                try:
                    fred_ppm_val = int(fp_in) if fp_in else default_fred_ppm
                except ValueError:
                    fred_ppm_val = default_fred_ppm
            else:
                fred_chans = default_fred_chans
                fred_gain_val = default_fred_gain
                fred_ppm_val = default_fred_ppm

        # 9. Dedicated AAR 160 MHz Voice & DTMF Crossings (ApexBOSVox) Configuration
        print("\n--- Step 9: AAR 160 MHz Voice & DTMF Crossings (ApexBOSVox) Configuration ---")
        default_vox_en = bool(ex_vox.get("enabled", True))
        default_vox_chans = str(ex_vox.get("chans") or config_loader.DEFAULT_VOX_CHANS)
        default_vox_gain = str(ex_vox.get("gain", gain_val) or gain_val).strip()
        try:
            default_vox_ppm = int(ex_vox.get("ppm", ppm_val))
        except (ValueError, TypeError):
            default_vox_ppm = ppm_val
        if auto_defaults:
            vox_enabled = default_vox_en
            vox_chans = default_vox_chans
            vox_gain_val = default_vox_gain
            vox_ppm_val = default_vox_ppm
        else:
            en_def_s = "Y/n" if default_vox_en else "y/N"
            en_in = input(f"[?] Include ApexBOSVox (160 MHz AAR VHF Voice & DTMF) on Launcher? [{en_def_s}]: ").strip().lower()
            vox_enabled = default_vox_en if not en_in else (en_in in ("y", "yes"))
            if vox_enabled:
                ch_in = input(
                    f"[?] Vox AAR channels (007-097, e.g. 14,22,28,36,42,50,58,66,72,84) (default: {default_vox_chans}): "
                ).strip()
                vox_chans = ch_in if ch_in else default_vox_chans
                vg_in = input(f"[?] Vox SDR Tuner Gain (dB or 'auto') (default: {default_vox_gain}): ").strip()
                vox_gain_val = vg_in if vg_in else default_vox_gain
                vp_in = input(f"[?] Vox SDR Freq Correction PPM (default: {default_vox_ppm}): ").strip()
                try:
                    vox_ppm_val = int(vp_in) if vp_in else default_vox_ppm
                except ValueError:
                    vox_ppm_val = default_vox_ppm
            else:
                vox_chans = default_vox_chans
                vox_gain_val = default_vox_gain
                vox_ppm_val = default_vox_ppm

    # 10. Boot Services
    print("\n--- Step 10: System Boot Automation ---")
    if auto_defaults:
        boot_in = "n"
    else:
        if deployment_mode == "engines_viewers":
            boot_in = input("[?] Configure ApexBOS Control Center to start automatically on system boot? [y/N]: ").strip().lower()
        else:
            boot_in = input("[?] Configure Grabber & Flux to start automatically on system boot? [y/N]: ").strip().lower()
    autostart = boot_in in ("y", "yes")

    # Generate and save
    ex_flux = (existing or {}).get("flux", {})
    burst_max = int(ex_flux["burst_max_packets"]) if ("burst_max_packets" in ex_flux and ex_flux["burst_max_packets"] != 1000) else 100
    burst_int = int(ex_flux["burst_interval_sec"]) if ("burst_interval_sec" in ex_flux and ex_flux["burst_interval_sec"] != 600) else 120

    ex_eng_conns = (existing or {}).get("engine", {}).get("connections", {})
    banc_init_hist = int(ex_eng_conns.get("banc_initial_history_sec", 60))
    merged_parsers, merged_spy_rules, added_eng_rules, added_spy_rules = resolve_preserved_parser_rules(existing)

    cfg = config_loader.generate_unified_config(
        deployment_mode=deployment_mode,
        banc_location=banc_location,
        banc_host=banc_host,
        banc_port=banc_port,
        auth_secret=auth,
        encryption_key=key,
        identity=node_identity,
        process_count=num_procs,
        channels=chans_input,
        ports=parsed_ports,
        device_index=dev,
        atcs_device_index=atcs_dev,
        fred_device_index=fred_dev,
        vox_device_index=vox_dev,
        latch_enabled=latch_enabled,
        latch_chans=latch_chans,
        fred_enabled=fred_enabled,
        fred_chans=fred_chans,
        vox_enabled=vox_enabled,
        vox_chans=vox_chans,
        sdr=sdr,
        gain=gain_val,
        ppm=ppm_val,
        latch_gain=latch_gain_val if deployment_mode != "engines_viewers" else None,
        latch_ppm=latch_ppm_val if deployment_mode != "engines_viewers" else None,
        fred_gain=fred_gain_val if deployment_mode != "engines_viewers" else None,
        fred_ppm=fred_ppm_val if deployment_mode != "engines_viewers" else None,
        vox_gain=vox_gain_val if deployment_mode != "engines_viewers" else None,
        vox_ppm=vox_ppm_val if deployment_mode != "engines_viewers" else None,
        packet_source=packet_source,
        flux_mcast_group=flux_mcast_group,
        flux_mcast_port=flux_mcast_port,
        burst_max_packets=burst_max,
        burst_interval_sec=burst_int,
        banc_initial_history_sec=banc_init_hist,
        sdr_mode=sdr_mode_choice if deployment_mode != "engines_viewers" else None,
        rtl_tcp_host=tcp_host_val if deployment_mode != "engines_viewers" else None,
        rtl_tcp_port=tcp_port_val if deployment_mode != "engines_viewers" else None,
        parsers=merged_parsers,
        spy_rules=merged_spy_rules,
    )
    config_loader.preserve_emp_config(existing, cfg)
    res = finalize_install(cfg, autostart)
    print("\n[+] Saved master configuration -> config.json")
    if existing and (added_eng_rules or added_spy_rules):
        merged_note = sorted(set(added_eng_rules) | set(added_spy_rules))
        print(f"[+] Preserved your parser rules and safely added new default rule(s): {', '.join(merged_note)}")
    print("[+] Synchronized legacy configs (grabber_config.json, MosFET.json, banc.json)")
    if res["boot"]:
        print(f"[+] Configured boot services for {res['boot']['platform']}: {res['boot']['details']}")
    if res["shortcuts"]:
        print(f"[+] Created Desktop shortcuts: {len(res['shortcuts'])}")
    if sys.platform == "win32":
        fw = config_loader.generate_windows_firewall_commands(cfg)
        print("\n" + "=" * 78)
        print("  Windows 11 Firewall & Multicast Configuration")
        print("=" * 78)
        print("  Notice: Windows Defender Firewall blocks Grabber TCP ports and Multicast UDP")
        print("  packets by default on clean Windows 11 installations.")
        print()
        print("  To allow Flux and Engine to receive all packets, copy and paste this command")
        print("  into an Administrator PowerShell prompt:")
        print()
        print("    " + fw["ps_oneliner"])
        print()
        print("  Or run the auto-elevating script generated in this folder:")
        print("    .\\enable_firewall.bat")
        print("=" * 78)
    print("=" * 78)
    print("  Setup complete! Run 'python ApexBOSLauncher.py' to launch.")
    print("=" * 78)
    return cfg


# ---------------------------------------------------------------------------
# Pygame GUI Setup Wizard
# ---------------------------------------------------------------------------

STEP_TITLES = [
    "",
    "Step 1 of 10: System Dependencies & Python Packages",
    "Step 2 of 10: Deployment Topology Selection",
    "Step 3 of 10: Banc Cloud & Network Configuration",
    "Step 4 of 10: Security - Authentication Secret & Encryption Key",
    "Step 5 of 10: PTC Radio Channels & Multiprocessing Setup",
    "Step 6 of 10: PTC Grabber SDR Hardware & Paths",
    "Step 7 of 10: ATCS 900 MHz (ApexBOSLatch) Setup",
    "Step 8 of 10: EOT/HOT/DPU/RLC 450 MHz (ApexBOSFred) Setup",
    "Step 9 of 10: AAR 160 MHz Voice & DTMF (ApexBOSVox) Setup",
    "Step 10 of 10: Boot Automation & Desktop Shortcuts",
]


class WizardTileMapManager:
    """Lightweight Web Mercator tile fetcher & cache for the Setup Wizard RF area picker."""

    def __init__(self, cache_dir: Optional[str] = None):
        base_dir = os.path.dirname(os.path.abspath(__file__))
        self.cache_dir = cache_dir or os.path.join(base_dir, "map_cache")
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
        except Exception:
            pass
        self.surface_cache: Dict[Tuple[str, int, int, int], Any] = {}
        self.pending: set = set()
        self.lock = threading.Lock()

    @staticmethod
    def latlon_to_world_px(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
        lat_rad = math.radians(max(-85.0511, min(85.0511, float(lat))))
        n = 2.0 ** int(zoom)
        x = (float(lon) + 180.0) / 360.0 * n * 256.0
        y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * 256.0
        return x, y

    @staticmethod
    def world_px_to_latlon(px: float, py: float, zoom: int) -> Tuple[float, float]:
        n = 2.0 ** int(zoom)
        lon = (float(px) / (n * 256.0)) * 360.0 - 180.0
        val = max(-50.0, min(50.0, math.pi * (1.0 - 2.0 * float(py) / (n * 256.0))))
        lat = math.degrees(math.atan(math.sinh(val)))
        return max(-85.0511, min(85.0511, lat)), max(-180.0, min(180.0, lon))

    @staticmethod
    def miles_to_pixels(miles: float, lat: float, zoom: int) -> float:
        meters = max(0.1, float(miles)) * 1609.344
        cos_lat = max(0.15, math.cos(math.radians(max(-80.0, min(80.0, float(lat))))))
        meters_per_px = (156543.03392 * cos_lat) / (2.0 ** int(zoom))
        return max(4.0, meters / max(0.01, meters_per_px))

    def _tile_filepath(self, z: int, x: int, y: int, layer: str = "osm") -> str:
        ext = "jpg" if layer == "sat" else "png"
        return os.path.join(self.cache_dir, f"{layer}_{z}_{x}_{y}.{ext}")

    def _fetch_worker(self, z: int, x: int, y: int, layer: str = "osm"):
        path = self._tile_filepath(z, x, y, layer)
        if not os.path.exists(path):
            if layer == "sat":
                url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
            else:
                url = f"https://tile.openstreetmap.org/{z}/{x}/{y}.png"
            req = urllib.request.Request(url, headers={"User-Agent": f"ApexBOSSetup/{VERSION} (MIT License)"})
            try:
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    data = resp.read()
                with open(path, "wb") as f:
                    f.write(data)
            except Exception:
                pass
        with self.lock:
            self.pending.discard((layer, z, x, y))

    def get_tile_surface(self, z: int, x: int, y: int, layer: str = "osm"):
        import pygame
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
        if os.environ.get("SDL_VIDEODRIVER", "").lower() == "dummy":
            return None
        with self.lock:
            if key not in self.pending:
                self.pending.add(key)
                threading.Thread(target=self._fetch_worker, args=(z, x, y, layer), daemon=True).start()
        return None


class SdrRegionMapModal:
    """
    Optional privacy-preserving map picker modal for Grabber / Latch / Fred SDRs.
    When the user clicks a map location, a one-time cryptographically random offset
    (2.5-4.5 mi) is applied and the reported radius is padded to enclose the full RF
    reception area. Only the blurred region dict is returned on Save; raw click GPS
    is discarded immediately.
    """

    def __init__(
        self,
        tile_mgr: WizardTileMapManager,
        target_key: str,
        title: str,
        existing_region: Optional[Dict[str, float]],
        default_radius_mi: float,
        min_radius_mi: float,
        max_radius_mi: float,
        on_save_cb: Callable[[Optional[Dict[str, float]]], None],
        on_cancel_cb: Callable[[], None],
        fonts: Tuple[Any, Any, Any],
    ):
        import pygame
        self.tile_mgr = tile_mgr
        self.target_key = target_key
        self.title = title
        self.min_radius_mi = float(min_radius_mi)
        self.max_radius_mi = float(max_radius_mi)
        self.on_save_cb = on_save_cb
        self.on_cancel_cb = on_cancel_cb
        self.font_h2, self.font_body, self.font_sm = fonts

        self.layer = "osm"
        self.is_panning = False
        self.pan_has_moved = False
        self.pan_start_mouse = (0, 0)
        self.pan_start_world_px = (0.0, 0.0)

        self.raw_pick_latlon: Optional[Tuple[float, float]] = None
        self.loc_optin: bool = bool(isinstance(existing_region, dict) and existing_region.get("loc_optin", False))
        self.loc_latlon: Optional[Tuple[float, float]] = None
        if self.loc_optin and isinstance(existing_region, dict):
            if existing_region.get("loc_lat") is not None and existing_region.get("loc_lon") is not None:
                try:
                    self.loc_latlon = (float(existing_region["loc_lat"]), float(existing_region["loc_lon"]))
                except (ValueError, TypeError):
                    self.loc_latlon = None
        if isinstance(existing_region, dict) and existing_region.get("region_lat") is not None:
            self.blurred_region: Optional[Dict[str, float]] = config_loader.sanitize_sdr_region(
                existing_region, default_radius_mi=default_radius_mi
            )
            self.center_lat = float(existing_region["region_lat"])
            self.center_lon = float(existing_region["region_lon"])
            self.rx_radius_mi = max(
                self.min_radius_mi,
                min(self.max_radius_mi, float(existing_region.get("region_radius_mi", default_radius_mi)) - 3.0),
            )
            self.zoom = 9
        else:
            self.blurred_region = None
            self.center_lat = 39.8283
            self.center_lon = -98.5795
            self.rx_radius_mi = float(default_radius_mi)
            self.zoom = 4

        self.modal_rect = pygame.Rect(30, 20, 800, 600)
        self.map_rect = pygame.Rect(46, 82, 768, 366)
        self.btn_rects: Dict[str, pygame.Rect] = {}
        self._build_rects()

    def _build_rects(self):
        import pygame
        mr = self.modal_rect
        self.btn_rects = {
            "zoom_in": pygame.Rect(mr.right - 216, mr.y + 16, 34, 28),
            "zoom_out": pygame.Rect(mr.right - 176, mr.y + 16, 34, 28),
            "layer": pygame.Rect(mr.right - 134, mr.y + 16, 118, 28),
            "rad_minus": pygame.Rect(mr.x + 178, mr.bottom - 122, 32, 26),
            "rad_plus": pygame.Rect(mr.x + 286, mr.bottom - 122, 32, 26),
            "loc_optin": pygame.Rect(mr.x + 16, mr.bottom - 90, 560, 22),
            "save": pygame.Rect(mr.right - 178, mr.bottom - 46, 162, 34),
            "clear": pygame.Rect(mr.right - 278, mr.bottom - 46, 90, 34),
            "cancel": pygame.Rect(mr.x + 16, mr.bottom - 46, 96, 34),
        }

    def apply_picked_location(self, lat: float, lon: float, rx_radius_mi: Optional[float] = None, rng: Optional[Any] = None) -> Dict[str, float]:
        """Generates a fresh privacy-blurred circle from a clicked map coordinate."""
        if rx_radius_mi is not None:
            self.rx_radius_mi = max(self.min_radius_mi, min(self.max_radius_mi, float(rx_radius_mi)))
        self.raw_pick_latlon = (float(lat), float(lon))
        self.blurred_region = config_loader.blur_sdr_gps_for_privacy(
            lat, lon, rx_radius_mi=self.rx_radius_mi, rng=rng
        )
        return dict(self.blurred_region)

    def _adjust_radius(self, delta_mi: float):
        new_r = max(self.min_radius_mi, min(self.max_radius_mi, round(self.rx_radius_mi + delta_mi, 1)))
        if new_r == self.rx_radius_mi:
            return
        self.rx_radius_mi = new_r
        if self.raw_pick_latlon is not None:
            # Re-blur around current ephemeral click with new radius
            self.blurred_region = config_loader.blur_sdr_gps_for_privacy(
                self.raw_pick_latlon[0], self.raw_pick_latlon[1], rx_radius_mi=self.rx_radius_mi
            )
        elif self.blurred_region is not None:
            # Adjust existing blurred radius without re-rolling center
            self.blurred_region["region_radius_mi"] = round(min(80.0, self.rx_radius_mi + 3.5), 2)

    def _zoom_at(self, mx: int, my: int, delta_z: int):
        new_z = max(3, min(16, self.zoom + delta_z))
        if new_z == self.zoom:
            return
        if self.map_rect.collidepoint(mx, my):
            cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            dx = mx - self.map_rect.centerx
            dy = my - self.map_rect.centery
            h_lat, h_lon = self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)
            self.zoom = new_z
            nx, ny = self.tile_mgr.latlon_to_world_px(h_lat, h_lon, self.zoom)
            self.center_lat, self.center_lon = self.tile_mgr.world_px_to_latlon(nx - dx, ny - dy, self.zoom)
        else:
            self.zoom = new_z

    def _screen_to_latlon(self, mx: int, my: int) -> Tuple[float, float]:
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        dx = mx - self.map_rect.centerx
        dy = my - self.map_rect.centery
        return self.tile_mgr.world_px_to_latlon(cx_px + dx, cy_px + dy, self.zoom)

    def _latlon_to_screen(self, lat: float, lon: float) -> Tuple[int, int]:
        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        tx_px, ty_px = self.tile_mgr.latlon_to_world_px(lat, lon, self.zoom)
        return int(round(self.map_rect.centerx + (tx_px - cx_px))), int(round(self.map_rect.centery + (ty_px - cy_px)))

    def handle_event(self, event) -> bool:
        import pygame
        if event.type == pygame.KEYDOWN:
            if event.key == pygame.K_ESCAPE:
                self.raw_pick_latlon = None
                self.on_cancel_cb()
                return True
            if event.key in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS):
                self._zoom_at(self.map_rect.centerx, self.map_rect.centery, 1)
                return True
            if event.key in (pygame.K_MINUS, pygame.K_KP_MINUS):
                self._zoom_at(self.map_rect.centerx, self.map_rect.centery, -1)
                return True
            return True

        if event.type == pygame.MOUSEWHEEL:
            mx, my = pygame.mouse.get_pos()
            self._zoom_at(mx, my, 1 if event.y > 0 else -1)
            return True

        if event.type == pygame.MOUSEBUTTONDOWN:
            pos = event.pos
            if event.button == 4:
                self._zoom_at(pos[0], pos[1], 1)
                return True
            if event.button == 5:
                self._zoom_at(pos[0], pos[1], -1)
                return True
            if event.button != 1:
                return True

            if self.btn_rects["zoom_in"].collidepoint(pos):
                self._zoom_at(self.map_rect.centerx, self.map_rect.centery, 1)
            elif self.btn_rects["zoom_out"].collidepoint(pos):
                self._zoom_at(self.map_rect.centerx, self.map_rect.centery, -1)
            elif self.btn_rects["layer"].collidepoint(pos):
                self.layer = "sat" if self.layer == "osm" else "osm"
            elif self.btn_rects["rad_minus"].collidepoint(pos):
                self._adjust_radius(-2.0)
            elif self.btn_rects["rad_plus"].collidepoint(pos):
                self._adjust_radius(2.0)
            elif self.btn_rects["loc_optin"].collidepoint(pos):
                self.loc_optin = not self.loc_optin
            elif self.btn_rects["save"].collidepoint(pos):
                # Persist sanitized blurred region; only attach ~275m quantized anchor if explicitly opted in
                picked_for_optin = self.raw_pick_latlon or self.loc_latlon
                self.raw_pick_latlon = None
                clean = config_loader.sanitize_sdr_region(self.blurred_region) if self.blurred_region else None
                if clean and self.loc_optin and picked_for_optin is not None:
                    priv = config_loader.sanitize_private_sdr_sensor({
                        "loc_optin": True,
                        "loc_lat": picked_for_optin[0],
                        "loc_lon": picked_for_optin[1],
                    })
                    if priv:
                        clean = dict(clean)
                        clean.update(priv)
                self.on_save_cb(clean)
            elif self.btn_rects["clear"].collidepoint(pos):
                self.raw_pick_latlon = None
                self.loc_latlon = None
                self.loc_optin = False
                self.blurred_region = None
                self.on_save_cb(None)
            elif self.btn_rects["cancel"].collidepoint(pos):
                self.raw_pick_latlon = None
                self.on_cancel_cb()
            elif self.map_rect.collidepoint(pos):
                self.is_panning = True
                self.pan_has_moved = False
                self.pan_start_mouse = pos
                self.pan_start_world_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
            return True

        if event.type == pygame.MOUSEMOTION and self.is_panning:
            dx = event.pos[0] - self.pan_start_mouse[0]
            dy = event.pos[1] - self.pan_start_mouse[1]
            if abs(dx) > 4 or abs(dy) > 4:
                self.pan_has_moved = True
            if self.pan_has_moved:
                nx = self.pan_start_world_px[0] - dx
                ny = self.pan_start_world_px[1] - dy
                self.center_lat, self.center_lon = self.tile_mgr.world_px_to_latlon(nx, ny, self.zoom)
            return True

        if event.type == pygame.MOUSEBUTTONUP and event.button == 1 and self.is_panning:
            self.is_panning = False
            if not self.pan_has_moved and self.map_rect.collidepoint(event.pos):
                lat, lon = self._screen_to_latlon(event.pos[0], event.pos[1])
                self.apply_picked_location(lat, lon)
                if self.zoom < 8:
                    self.center_lat, self.center_lon = lat, lon
                    self.zoom = 8
            return True

        return True

    def draw(self, screen):
        import pygame
        dim = pygame.Surface(screen.get_size(), pygame.SRCALPHA)
        dim.fill((6, 10, 18, 200))
        screen.blit(dim, (0, 0))

        mr = self.modal_rect
        pygame.draw.rect(screen, COLOR_CARD, mr, border_radius=8)
        pygame.draw.rect(screen, COLOR_ACCENT, mr, 2, border_radius=8)

        title_lbl = self.font_h2.render(self.title, True, COLOR_ACCENT)
        screen.blit(title_lbl, (mr.x + 16, mr.y + 18))
        sub_lbl = self.font_sm.render(
            "Click map to pick approx. SDR area | Drag to pan | Scroll or +/- to zoom",
            True, COLOR_TEXT_DIM,
        )
        screen.blit(sub_lbl, (mr.x + 16, mr.y + 52))

        # Draw map viewport
        map_r = self.map_rect
        pygame.draw.rect(screen, (16, 24, 36), map_r)
        prev_clip = screen.get_clip()
        screen.set_clip(map_r)

        cx_px, cy_px = self.tile_mgr.latlon_to_world_px(self.center_lat, self.center_lon, self.zoom)
        n_tiles = 2 ** self.zoom
        min_tx = int((cx_px - map_r.w / 2.0) // 256)
        max_tx = int((cx_px + map_r.w / 2.0) // 256)
        min_ty = max(0, int((cy_px - map_r.h / 2.0) // 256))
        max_ty = min(n_tiles - 1, int((cy_px + map_r.h / 2.0) // 256))

        any_tile = False
        for tx in range(min_tx, max_tx + 1):
            wrapped_tx = tx % n_tiles
            for ty in range(min_ty, max_ty + 1):
                surf = self.tile_mgr.get_tile_surface(self.zoom, wrapped_tx, ty, self.layer)
                sx = int(round(map_r.centerx + (tx * 256.0 - cx_px)))
                sy = int(round(map_r.centery + (ty * 256.0 - cy_px)))
                if surf is not None:
                    screen.blit(surf, (sx, sy))
                    any_tile = True
                else:
                    pygame.draw.rect(screen, (20, 30, 44), (sx, sy, 256, 256))
                    pygame.draw.rect(screen, (32, 46, 64), (sx, sy, 256, 256), 1)

        if not any_tile:
            # Helpful lat/lon graticule fallback while loading or offline
            hint = self.font_sm.render(
                f"Map center: {self.center_lat:.3f}, {self.center_lon:.3f} (Zoom {self.zoom})",
                True, COLOR_TEXT_DIM,
            )
            screen.blit(hint, (map_r.x + 12, map_r.y + 10))

        # Draw blurred anonymous region circle (the ONLY data sent to Banc)
        if self.blurred_region is not None:
            b_lat = float(self.blurred_region["region_lat"])
            b_lon = float(self.blurred_region["region_lon"])
            b_rad_mi = float(self.blurred_region["region_radius_mi"])
            bx, by = self._latlon_to_screen(b_lat, b_lon)
            rad_px = int(round(self.tile_mgr.miles_to_pixels(b_rad_mi, b_lat, self.zoom)))
            rad_px = max(8, min(1400, rad_px))
            overlay = pygame.Surface((map_r.w, map_r.h), pygame.SRCALPHA)
            pygame.draw.circle(overlay, (0, 212, 255, 52), (bx - map_r.x, by - map_r.y), rad_px)
            pygame.draw.circle(overlay, (0, 212, 255, 220), (bx - map_r.x, by - map_r.y), rad_px, 2)
            screen.blit(overlay, map_r.topleft)
            pygame.draw.circle(screen, COLOR_ACCENT, (bx, by), 4)
            lbl_b = self.font_sm.render(f"Anonymous Banc Region (~{b_rad_mi:.1f} mi)", True, COLOR_ACCENT)
            screen.blit(lbl_b, (bx + 8, by - 16))

        # Draw subtle local preview of user's clicked point (never persisted!)
        if self.raw_pick_latlon is not None:
            px, py = self._latlon_to_screen(self.raw_pick_latlon[0], self.raw_pick_latlon[1])
            rx_px = int(round(self.tile_mgr.miles_to_pixels(self.rx_radius_mi, self.raw_pick_latlon[0], self.zoom)))
            rx_px = max(5, min(1200, rx_px))
            pygame.draw.circle(screen, COLOR_YELLOW, (px, py), rx_px, 1)
            pygame.draw.circle(screen, COLOR_YELLOW, (px, py), 4)

        screen.set_clip(prev_clip)
        pygame.draw.rect(screen, COLOR_BORDER, map_r, 1)

        # Controls below map
        r_lbl = self.font_body.render("RF Rx Radius:", True, COLOR_TEXT)
        screen.blit(r_lbl, (mr.x + 16, mr.bottom - 118))
        rad_val_lbl = self.font_h2.render(f"{self.rx_radius_mi:.0f} mi", True, COLOR_ACCENT)
        screen.blit(rad_val_lbl, (mr.x + 218, mr.bottom - 118))

        if self.blurred_region is not None:
            info_txt = (
                f"Blurred Center: {self.blurred_region['region_lat']:.3f}, "
                f"{self.blurred_region['region_lon']:.3f}  |  Radius: "
                f"{self.blurred_region['region_radius_mi']:.1f} mi"
            )
            info_col = COLOR_GREEN
        else:
            info_txt = "No location picked yet — click anywhere on the map (or Cancel for Auto)."
            info_col = COLOR_TEXT_DIM
        screen.blit(self.font_sm.render(info_txt, True, info_col), (mr.x + 335, mr.bottom - 115))

        # Optional opt-in checkbox for private server-only k>=3 RF triangulation
        cb_r = self.btn_rects["loc_optin"]
        box_r = pygame.Rect(cb_r.x, cb_r.y + 3, 16, 16)
        pygame.draw.rect(screen, COLOR_ACCENT if self.loc_optin else COLOR_BORDER, box_r, 0 if self.loc_optin else 2, border_radius=3)
        if self.loc_optin:
            chk_s = self.font_sm.render("X", True, (10, 10, 10))
            screen.blit(chk_s, chk_s.get_rect(center=box_r.center))
        opt_txt = "Opt-in: Private server RF triangulation (~275m grid, decoupled ID, k>=3 anonymous, never shared)"
        screen.blit(
            self.font_sm.render(opt_txt, True, COLOR_ACCENT if self.loc_optin else COLOR_TEXT_DIM),
            (box_r.right + 8, cb_r.y + 3),
        )

        priv_txt = (
            "Privacy: Default stores ONLY the 2.5-4.5 mi blurred circle. Opt-in sends ~275m cell to primary Banc only."
        )
        screen.blit(self.font_sm.render(priv_txt, True, COLOR_TEXT_DIM), (mr.x + 16, mr.bottom - 66))

        # Buttons
        btn_specs = [
            ("zoom_in", "+", COLOR_BTN_HOVER, COLOR_TEXT),
            ("zoom_out", "-", COLOR_BTN_HOVER, COLOR_TEXT),
            ("layer", "View: Street" if self.layer == "osm" else "View: Satellite", COLOR_BTN_HOVER, COLOR_TEXT),
            ("rad_minus", "-", COLOR_BTN_HOVER, COLOR_TEXT),
            ("rad_plus", "+", COLOR_BTN_HOVER, COLOR_TEXT),
            ("cancel", "Cancel", COLOR_BORDER, COLOR_TEXT),
            ("clear", "Clear", (110, 48, 48), COLOR_TEXT),
            ("save", "Save Blurred Area", COLOR_ACCENT if self.blurred_region else COLOR_BORDER, (10, 10, 10) if self.blurred_region else COLOR_TEXT_DIM),
        ]
        for b_key, b_txt, b_bg, b_fg in btn_specs:
            r = self.btn_rects[b_key]
            pygame.draw.rect(screen, b_bg, r, border_radius=4)
            lbl = self.font_sm.render(b_txt, True, b_fg)
            screen.blit(lbl, lbl.get_rect(center=r.center))


class PygameSetupWizard:
    """Rich graphical setup wizard using Pygame."""

    def __init__(self):
        import pygame
        pygame.init()
        pygame.font.init()

        self.width = 860
        self.height = 640
        self.screen = pygame.display.set_mode((self.width, self.height))
        pygame.display.set_caption(f"ApexBOS Setup & Deployment Wizard ({VERSION})")
        try:
            from ui_text_editor import TextEditController, enable_key_repeat
            enable_key_repeat(pygame_mod=pygame)
            self.text_editor = TextEditController(clipboard_get_fn=self._clipboard_text)
        except Exception:
            self.text_editor = None

        self.clock = pygame.time.Clock()
        try:
            from window_state_utils import safe_sysfont as _sf
        except Exception:
            def _sf(pg, nm, sz, bold=False):
                return pg.font.SysFont(nm, sz, bold=bold)
        self.font_title = _sf(pygame, "Consolas,DejaVu Sans Mono,monospace", 20, bold=True)
        self.font_h2 = _sf(pygame, "Consolas,DejaVu Sans Mono,monospace", 15, bold=True)
        self.font_body = _sf(pygame, "Consolas,DejaVu Sans Mono,monospace", 13)
        self.font_sm = _sf(pygame, "Consolas,DejaVu Sans Mono,monospace", 11)

        self.step = 1
        self.total_steps = 10

        # Existing configuration provides defaults when re-running the wizard
        self.existing = load_existing_config()
        self.ex_auth, self.ex_key = existing_secrets(self.existing)
        ex_grab = (self.existing or {}).get("grabber", {})
        ex_ident = (
            ((self.existing or {}).get("common") or {}).get("banc", {}).get("identity")
            or ((self.existing or {}).get("engine", {}).get("connections", {})).get("identity")
        )
        if ex_ident and ex_ident != "ApexNode_01":
            self.node_identity = ex_ident
        else:
            self.node_identity = config_loader.generate_unique_identity()

        # Form state
        self.missing_deps = check_missing_dependencies()
        self.missing_optional_deps = check_missing_optional_dependencies()
        self.install_log: List[str] = []
        self.installing: bool = False
        self.install_progress: float = 0.0

        common_cfg = ((self.existing or {}).get("common") or {})
        ex_dep = common_cfg.get("deployment_mode", "cloud")
        if ex_dep in ("engines_viewers", "client", "display"):
            self.deployment_mode = "engines_viewers"
        elif ex_dep == "local":
            self.deployment_mode = "local"
        else:
            self.deployment_mode = "cloud"
        self.packet_source = common_cfg.get("packet_source", "flux")
        self.banc_location = "remote"        # "local" or "remote"
        self.remote_banc_mode = "existing"   # "existing" | "scratch"
        self.remote_substep: Optional[str] = None  # None | "vm_prereq" | "ssh_deploy"
        self.banc_ip_version = "ipv4"
        self.cpu_threads = os.cpu_count()
        self.max_allowed_procs = config_loader.get_max_allowed_procs()
        self.process_count = max(1, min(self.max_allowed_procs, int(ex_grab.get("process_count", min(2, self.max_allowed_procs)))))
        self.autostart_boot = False
        self.completed = False

        # Channel defaults
        ex_chans_str = str(ex_grab.get("chans") or "")
        if not ex_chans_str:
            if isinstance(ex_grab.get("channels"), (list, tuple)):
                ex_chans_str = ", ".join(str(c) for c in ex_grab.get("channels"))
            else:
                ex_chans_str = config_loader.DEFAULT_CHANNELS_STR

        # Port defaults
        ex_ports_list = ex_grab.get("ports")
        if not ex_ports_list and ex_grab.get("procs"):
            try:
                ex_ports_list = [int(p.strip()) for p in str(ex_grab.get("procs")).split(",") if p.strip().isdigit()]
            except Exception:
                ex_ports_list = None
        if not ex_ports_list or len(ex_ports_list) != self.process_count:
            _, clean_init_ch, _ = config_loader.parse_channels_with_locks(ex_chans_str)
            ex_ports_list = config_loader.generate_default_ports(clean_init_ch, self.process_count)

        ex_ports_str = ", ".join(str(p) for p in ex_ports_list)

        banc_cfg = common_cfg.get("banc") or {}
        host_default = "127.0.0.1:23009"
        if banc_cfg.get("enabled") and banc_cfg.get("host"):
            host_default = config_loader.format_endpoint(banc_cfg["host"], banc_cfg.get("port", 23009))

        ex_conn = ((self.existing or {}).get("engine", {}).get("connections", {}))
        ex_mcast = common_cfg.get("multicast", {})
        default_flux_grp = ex_conn.get("mcast_group") or ex_mcast.get("flux_group") or "239.1.1.1"
        default_flux_prt = str(ex_conn.get("mcast_port") or ex_mcast.get("flux_port") or 23003)

        self.fields: Dict[str, str] = {
            "banc_host": host_default,
            "auth_secret": self.ex_auth,
            "enc_key": self.ex_key or config_loader.generate_encryption_key(),
            "flux_mcast_group": default_flux_grp,
            "flux_mcast_port": default_flux_prt,
            "grabber_chans": ex_chans_str,
            "grabber_ports": ex_ports_str,
            "sdr_path": "",
            "sdr_gain": str(ex_grab.get("gain", "auto")),
            "sdr_ppm": str(ex_grab.get("ppm", ex_grab.get("frequency_correction", 0))),
            "ssh_host": "",
            "ssh_user": "ubuntu",
            "ssh_port": "22",
            "ssh_banc_port": "23009",
            "ssh_key": "",
        }
        self.ssh_deploying = False
        self.ssh_deploy_ok = False
        self.ssh_deploy_attempted = False
        self.ssh_deploy_error: Optional[str] = None
        self.ssh_deploy_log: List[str] = []
        self.local_identities: List[str] = [self.node_identity]
        self.custom_ports_edited = False
        if self.deployment_mode == "engines_viewers":
            self.key_mode = "existing"
            if not self.ex_key:
                self.fields["enc_key"] = ""
        else:
            self.key_mode = "existing" if self.ex_key else "generate"   # "generate" (new key) | "existing"
        self.show_secret = False
        self.active_field: Optional[str] = None
        self.cursor_pos: int = 0
        self.field_scroll: Dict[str, int] = {}
        self.select_all_active: bool = False

        self.device_index = int(ex_grab.get("device", 0)) if str(ex_grab.get("device", 0)).isdigit() else 0
        ex_latch_g = (self.existing or {}).get("latch", {}) if isinstance((self.existing or {}).get("latch"), dict) else {}
        ex_fred_g = (self.existing or {}).get("fred", {}) if isinstance((self.existing or {}).get("fred"), dict) else {}
        ex_vox_g = (self.existing or {}).get("vox", {}) if isinstance((self.existing or {}).get("vox"), dict) else ((self.existing or {}).get("bell", {}) if isinstance((self.existing or {}).get("bell"), dict) else {})
        raw_atcs_g = ex_latch_g.get("device", ex_grab.get("atcs_device", config_loader.DEFAULT_ATCS_DEVICE))
        raw_fred_g = ex_fred_g.get("device", ex_grab.get("fred_device", config_loader.DEFAULT_FRED_DEVICE))
        raw_vox_g = ex_vox_g.get("device", ex_grab.get("vox_device", ex_grab.get("bell_device", config_loader.DEFAULT_VOX_DEVICE)))
        self.atcs_device_index = int(raw_atcs_g) if str(raw_atcs_g).isdigit() else config_loader.DEFAULT_ATCS_DEVICE
        self.fred_device_index = int(raw_fred_g) if str(raw_fred_g).isdigit() else config_loader.DEFAULT_FRED_DEVICE
        self.vox_device_index = int(raw_vox_g) if str(raw_vox_g).isdigit() else config_loader.DEFAULT_VOX_DEVICE
        self.latch_enabled = bool(ex_latch_g.get("enabled", True))
        self.fred_enabled = bool(ex_fred_g.get("enabled", True))
        self.vox_enabled = bool(ex_vox_g.get("enabled", True))
        self.fields["latch_chans"] = str(ex_latch_g.get("chans") or "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6")
        self.fields["latch_gain"] = str(ex_latch_g.get("gain", ex_grab.get("gain", "auto")))
        self.fields["latch_ppm"] = str(ex_latch_g.get("ppm", ex_grab.get("ppm", ex_grab.get("frequency_correction", 0))))
        self.fields["fred_chans"] = str(ex_fred_g.get("chans") or "EOT,DPU3,DPU4")
        self.fields["fred_gain"] = str(ex_fred_g.get("gain", ex_grab.get("gain", "auto")))
        self.fields["fred_ppm"] = str(ex_fred_g.get("ppm", ex_grab.get("ppm", ex_grab.get("frequency_correction", 0))))
        self.fields["vox_chans"] = str(ex_vox_g.get("chans") or config_loader.DEFAULT_VOX_CHANS)
        self.fields["vox_gain"] = str(ex_vox_g.get("gain", ex_grab.get("gain", "auto")))
        self.fields["vox_ppm"] = str(ex_vox_g.get("ppm", ex_grab.get("ppm", ex_grab.get("frequency_correction", 0))))
        def _load_region_with_optin(sec_dict, def_rad):
            reg = config_loader.sanitize_sdr_region(sec_dict, default_radius_mi=def_rad)
            if reg is not None:
                priv = config_loader.sanitize_private_sdr_sensor(sec_dict)
                if priv:
                    reg = dict(reg)
                    reg.update(priv)
            return reg

        self.grabber_region: Optional[Dict[str, Any]] = _load_region_with_optin(
            ex_grab, config_loader.DEFAULT_PTC_RX_RADIUS_MI
        )
        self.latch_region: Optional[Dict[str, Any]] = _load_region_with_optin(
            ex_latch_g, config_loader.DEFAULT_ATCS_RX_RADIUS_MI
        )
        self.fred_region: Optional[Dict[str, Any]] = _load_region_with_optin(
            ex_fred_g, config_loader.DEFAULT_FRED_RX_RADIUS_MI
        )
        self.vox_region: Optional[Dict[str, Any]] = _load_region_with_optin(
            ex_vox_g, config_loader.DEFAULT_VOX_RX_RADIUS_MI
        )
        self.region_map_modal: Optional[SdrRegionMapModal] = None
        self._tile_mgr: Optional[WizardTileMapManager] = None
        self.existing_sdr = config_loader._sdr_from_cfg(ex_grab)
        self.sdr_mode = str(ex_grab.get("sdr_mode") or self.existing_sdr.get("mode") or "auto").strip().lower()
        if self.sdr_mode not in ("auto", "pipe", "tcp", "rtlsdr", "rsptcp", "soapy", "stdin"):
            self.sdr_mode = "auto"
        self.fields["rtl_tcp_host"] = str(ex_grab.get("rtl_tcp_host") or self.existing_sdr.get("rtl_tcp_host") or "127.0.0.1")
        self.fields["rtl_tcp_port"] = str(ex_grab.get("rtl_tcp_port") or self.existing_sdr.get("rtl_tcp_port") or "1234")
        self.sdr: Dict[str, Any] = dict(self.existing_sdr) if any(
            self.existing_sdr.get(k) for k in ("rtl_sdr_bin", "rtl_tcp_bin", "rtlsdr_dll_dir")) else {
            "mode": self.sdr_mode, "rtl_sdr_bin": None, "rtl_tcp_bin": None, "rtlsdr_dll_dir": None, "error": None}
        self.sdr["mode"] = self.sdr_mode
        self.sdr["rtl_tcp_host"] = self.fields["rtl_tcp_host"]
        self.sdr["rtl_tcp_port"] = int(self.fields["rtl_tcp_port"]) if self.fields["rtl_tcp_port"].isdigit() else 1234
        self.sdr_env: Optional[Dict[str, Any]] = None

        self.status_msg = ""
        self.firewall_toast: Optional[str] = None
        self.scanning = False
        self.scan_progress = ""
        self.scan_summary = ""
        self.scan_active_channels: List[int] = []
        self.scan_locked_channels: List[int] = []
        self.scan_recommended_ppm: int = 0
        self.scan_recommended_gain: float = 20.7
        self._scan_proc = None

    # ----- layout ---------------------------------------------------------
    def _rect(self, name: str):
        import pygame
        layout = {
            "next": (self.width - 150, self.height - 55, 125, 38),
            "back": (25, self.height - 55, 100, 38),
            "install": (35, 492, 260, 38),
            "install_opt": (315, 492, 330, 38),
            "card_local": (35, 130, 790, 92),
            "card_cloud": (35, 234, 790, 92),
            "card_client": (35, 338, 790, 95),
            "loc_local": (50, 150, 500, 28),
            "loc_remote": (50, 185, 500, 28),
            "remote_existing": (75, 228, 620, 28),
            "remote_scratch": (75, 260, 620, 28),
            "banc_host": (75, 330, 500, 36),
            "src_flux": (50, 142, 500, 28),
            "src_banc": (50, 174, 500, 28),
            "flux_mcast_group": (50, 240, 350, 36),
            "flux_mcast_port": (430, 240, 200, 36),
            "ssh_host": (50, 145, 420, 34),
            "ssh_port": (490, 145, 110, 34),
            "ssh_banc_port": (620, 145, 150, 34),
            "ssh_user": (50, 212, 290, 34),
            "ssh_key": (360, 212, 410, 34),
            "ssh_deploy_btn": (50, 260, 270, 36),
            "ssh_proceed_btn": (335, 260, 180, 36),
            "auth_secret": (50, 140, 500, 36),
            "auth_show": (565, 140, 90, 36),
            "auth_gen": (665, 140, 150, 36),
            "key_gen": (50, 235, 600, 28),
            "key_exist": (50, 268, 600, 28),
            "enc_key": (50, 305, 520, 36),
            "key_paste": (580, 305, 100, 36),
            "key_regen": (690, 305, 120, 36),
            "scan_channels": (550, 105, 260, 32),
            "grabber_chans": (50, 155, 760, 34),
            "procs_minus": (50, 252, 40, 34),
            "procs_val": (95, 252, 70, 34),
            "procs_plus": (170, 252, 40, 34),
            "proc_preset_1": (230, 252, 60, 34),
            "proc_preset_2": (298, 252, 65, 34),
            "proc_preset_4": (371, 252, 65, 34),
            "proc_preset_max": (444, 252, 95, 34),
            "grabber_ports": (50, 325, 620, 34),
            "ports_auto": (680, 325, 130, 34),
            "dev_minus": (50, 140, 40, 36),
            "dev_val": (95, 140, 70, 36),
            "dev_plus": (170, 140, 40, 36),
            "sdr_gain": (260, 140, 230, 36),
            "sdr_ppm": (530, 140, 260, 36),
            "grabber_map_btn": (50, 502, 185, 32),
            "grabber_map_clear": (244, 502, 68, 32),
            # Dedicated Step 7 (ATCS Latch) widgets
            "latch_enable_cb": (45, 128, 520, 28),
            "atcs_dev_minus": (50, 196, 40, 34),
            "atcs_dev_val": (95, 196, 70, 34),
            "atcs_dev_plus": (170, 196, 40, 34),
            "latch_gain": (260, 196, 230, 34),
            "latch_ppm": (530, 196, 265, 34),
            "latch_chans": (50, 268, 745, 34),
            "latch_preset_bcp": (50, 310, 220, 30),
            "latch_preset_mcp": (285, 310, 220, 30),
            "latch_map_btn": (50, 372, 175, 32),
            "latch_same_grabber": (235, 372, 155, 32),
            "latch_map_clear": (400, 372, 62, 32),
            # Dedicated Step 8 (EOT/HOT/DPU/RLC Fred) widgets
            "fred_enable_cb": (45, 128, 560, 28),
            "fred_dev_minus": (50, 196, 40, 34),
            "fred_dev_val": (95, 196, 70, 34),
            "fred_dev_plus": (170, 196, 40, 34),
            "fred_gain": (260, 196, 230, 34),
            "fred_ppm": (530, 196, 265, 34),
            "fred_chans": (50, 268, 745, 34),
            "fred_preset_457": (50, 310, 185, 30),
            "fred_preset_452": (245, 310, 200, 30),
            "fred_preset_eot": (455, 310, 130, 30),
            "fred_preset_all": (595, 310, 200, 30),
            "fred_map_btn": (50, 372, 175, 32),
            "fred_same_grabber": (235, 372, 155, 32),
            "fred_map_clear": (400, 372, 62, 32),
            # Dedicated Step 9 (AAR 160 MHz Voice & DTMF Crossings Vox) widgets
            "vox_enable_cb": (45, 128, 600, 28),
            "vox_dev_minus": (50, 196, 40, 34),
            "vox_dev_val": (95, 196, 70, 34),
            "vox_dev_plus": (170, 196, 40, 34),
            "vox_gain": (260, 196, 230, 34),
            "vox_ppm": (530, 196, 265, 34),
            "vox_chans": (50, 268, 745, 34),
            "vox_preset_common": (50, 310, 185, 30),
            "vox_preset_low": (245, 310, 175, 30),
            "vox_preset_mid": (430, 310, 175, 30),
            "vox_preset_high": (615, 310, 180, 30),
            "vox_map_btn": (50, 372, 175, 32),
            "vox_same_grabber": (235, 372, 155, 32),
            "vox_map_clear": (400, 372, 62, 32),
            "sdr_mode_auto": (50, 205, 100, 32),
            "sdr_mode_pipe": (156, 205, 100, 32),
            "sdr_mode_tcp": (262, 205, 100, 32),
            "sdr_mode_rtlsdr": (368, 205, 100, 32),
            "sdr_mode_rsptcp": (474, 205, 100, 32),
            "sdr_mode_soapy": (580, 205, 100, 32),
            "sdr_mode_stdin": (686, 205, 104, 32),
            "rtl_tcp_host": (185, 246, 320, 32),
            "rtl_tcp_port": (565, 246, 120, 32),
            "sdr_path": (50, 372, 745, 36),
            "boot_cb": (40, 138, 600, 30),
            "firewall_copy": (55, 272, 250, 34),
            "firewall_apply": (320, 272, 210, 34),
        }
        if getattr(self, "step", None) == 6 and getattr(self, "sdr_mode", "auto") in ("tcp", "rsptcp"):
            layout["sdr_path"] = (50, 392, 745, 34)
        if getattr(self, "deployment_mode", None) == "engines_viewers" and getattr(self, "step", None) == 3 and getattr(self, "packet_source", None) == "banc":
            layout["banc_host"] = (50, 230, 480, 36)
            layout["auth_secret"] = (50, 298, 480, 36)
            layout["auth_show"] = (545, 298, 90, 36)
            layout["auth_gen"] = (645, 298, 165, 36)
            layout["enc_key"] = (50, 366, 520, 36)
            layout["key_paste"] = (580, 366, 100, 36)
            layout["key_regen"] = (690, 366, 120, 36)
        return pygame.Rect(*layout[name])

    def _proc_rect(self, n: int):
        import pygame
        return pygame.Rect(35 + (n - 1) * 85, 195, 75, 38)

    # ----- optional privacy-blurred SDR region helpers ----------------------
    def _get_tile_mgr(self) -> WizardTileMapManager:
        if self._tile_mgr is None:
            self._tile_mgr = WizardTileMapManager()
        return self._tile_mgr

    def set_sdr_region_from_gps(
        self,
        target: str,
        lat: float,
        lon: float,
        rx_radius_mi: Optional[float] = None,
        rng: Optional[Any] = None,
    ) -> Dict[str, float]:
        """Applies one-time privacy blur to (lat, lon) and stores ONLY the blurred region."""
        defaults = {
            "grabber": config_loader.DEFAULT_PTC_RX_RADIUS_MI,
            "latch": config_loader.DEFAULT_ATCS_RX_RADIUS_MI,
            "fred": config_loader.DEFAULT_FRED_RX_RADIUS_MI,
        }
        rad = float(rx_radius_mi) if rx_radius_mi is not None else defaults.get(target, 12.0)
        blurred = config_loader.blur_sdr_gps_for_privacy(lat, lon, rx_radius_mi=rad, rng=rng)
        setattr(self, f"{target}_region", blurred)
        return dict(blurred)

    def copy_grabber_region_to(self, target: str) -> Optional[Dict[str, float]]:
        """Copies Grabber's already-blurred RF area center to Latch or Fred (adjusting radius for Fred)."""
        if not self.grabber_region:
            self.status_msg = "Set Grabber RF Area on Step 6 first (or click Map to pick directly)."
            return None
        copied = dict(self.grabber_region)
        if target == "fred":
            # Keep Grabber's blurred center, cap enclosing radius to Fred's ~12-16 mi RF footprint
            copied["region_radius_mi"] = round(min(float(copied.get("region_radius_mi", 16.0)), 16.0), 2)
        elif target in ("vox", "bell"):
            # Keep Grabber's blurred center, cap enclosing radius to Vox's ~15-20 mi VHF RF footprint
            copied["region_radius_mi"] = round(min(float(copied.get("region_radius_mi", 20.0)), 20.0), 2)
            target = "vox"
        setattr(self, f"{target}_region", copied)
        self.status_msg = ""
        return dict(copied)

    def clear_sdr_region(self, target: str):
        if target == "bell":
            target = "vox"
        setattr(self, f"{target}_region", None)

    def _open_region_map_modal(self, target: str):
        if target == "bell":
            target = "vox"
        specs = {
            "grabber": ("PTC Grabber — Optional Approx. RF Area", config_loader.DEFAULT_PTC_RX_RADIUS_MI, 6.0, 45.0),
            "latch": ("ATCS Latch — Optional Approx. RF Area", config_loader.DEFAULT_ATCS_RX_RADIUS_MI, 6.0, 40.0),
            "fred": ("Fred (450 MHz EOT/HOT/DPU) — Optional RF Area", config_loader.DEFAULT_FRED_RX_RADIUS_MI, 6.0, 24.0),
            "vox": ("Vox (160 MHz AAR Voice & DTMF) — Optional RF Area", config_loader.DEFAULT_VOX_RX_RADIUS_MI, 6.0, 30.0),
        }
        title, def_r, min_r, max_r = specs.get(target, specs["fred"])
        existing = getattr(self, f"{target}_region", None)
        if existing is None and target != "grabber" and self.grabber_region is not None:
            # Start map centered near Grabber's already-blurred area for convenience without overwriting yet
            seed_view = dict(self.grabber_region)
            seed_view["region_radius_mi"] = round(def_r + 3.0, 2)
        else:
            seed_view = existing

        def _on_save(res: Optional[Dict[str, float]]):
            setattr(self, f"{target}_region", res)
            self.region_map_modal = None
            self.status_msg = ""

        def _on_cancel():
            self.region_map_modal = None

        self.region_map_modal = SdrRegionMapModal(
            tile_mgr=self._get_tile_mgr(),
            target_key=target,
            title=title,
            existing_region=seed_view,
            default_radius_mi=def_r,
            min_radius_mi=min_r,
            max_radius_mi=max_r,
            on_save_cb=_on_save,
            on_cancel_cb=_on_cancel,
            fonts=(self.font_h2, self.font_body, self.font_sm),
        )

    @staticmethod
    def _format_region_summary(reg: Optional[Dict[str, Any]], auto_txt: str) -> Tuple[str, bool]:
        if isinstance(reg, dict) and reg.get("region_lat") is not None and reg.get("region_lon") is not None:
            rad = float(reg.get("region_radius_mi", 12.0))
            opt = " [+Triang]" if reg.get("loc_optin") else ""
            return f"Blurred ~{rad:.1f} mi @ {float(reg['region_lat']):.2f}, {float(reg['region_lon']):.2f}{opt}", True
        return auto_txt, False

    # ----- main loop -------------------------------------------------------
    def run(self) -> Optional[Dict[str, Any]]:
        import pygame
        running = True
        while running:
            self.clock.tick(30)
            events = pygame.event.get()
            for event in events:
                if event.type == pygame.QUIT:
                    return None
                if self.region_map_modal is not None:
                    self.region_map_modal.handle_event(event)
                    continue
                elif event.type == pygame.KEYDOWN:
                    self._handle_keydown(event)
                elif event.type == pygame.MOUSEBUTTONDOWN:
                    self._handle_mouse(event)

            self._draw()
            pygame.display.flip()

            if self.completed:
                time.sleep(0.3)
                running = False

        return self._build_and_install()

    def _build_and_install(self) -> Dict[str, Any]:
        dep_mode_val = self.deployment_mode
        banc_loc_val = self.banc_location
        pkt_src_val = getattr(self, "packet_source", "flux")
        flux_grp = self.fields.get("flux_mcast_group", "239.1.1.1").strip() or "239.1.1.1"
        flux_prt_raw = self.fields.get("flux_mcast_port", "23003").strip()
        flux_prt = int(flux_prt_raw) if flux_prt_raw.isdigit() else 23003

        if dep_mode_val == "engines_viewers":
            if pkt_src_val == "flux":
                host, port = "none", 23009
                banc_loc_val = "none"
                auth = self.fields.get("auth_secret") or self.ex_auth or config_loader.generate_auth_secret()
                key = self.fields.get("enc_key") or self.ex_key or config_loader.generate_encryption_key()
            else:
                host, port = parse_endpoint(self.fields["banc_host"])
                banc_loc_val = "remote"
                auth = self.fields["auth_secret"]
                key = self.fields["enc_key"]
                flux_grp = None
                flux_prt = None
            procs_count = 0
            chans_val = None
            ports_list = None
            dev_idx = 0
            sdr_val = None
            gain_str = "auto"
            ppm_int = 0
        elif dep_mode_val == "local":
            host, port = "127.0.0.1", 23009
            banc_loc_val = "none"
            auth = self.fields["auth_secret"] or self.ex_auth or config_loader.generate_auth_secret()
            key = self.ex_key or config_loader.generate_encryption_key()
            self._eval_sdr()
            if self.sdr.get("mode") == "rtlsdr":
                ensure_pyrtlsdr()
            gain_str = self.fields.get("sdr_gain", "auto").strip() or "auto"
            ppm_raw = self.fields.get("sdr_ppm", "0").strip()
            ppm_int = int(ppm_raw) if ppm_raw.lstrip("-").isdigit() else 0
            ports_list = [int(p.strip()) for p in self.fields.get("grabber_ports", "").split(",") if p.strip().isdigit()]
            procs_count = self.process_count
            chans_val = self.fields.get("grabber_chans")
            dev_idx = self.device_index
            sdr_val = self.sdr
        else: # cloud
            if self.banc_location == "local":
                host, port = "127.0.0.1", 23009
            else:
                host, port = parse_endpoint(self.fields["banc_host"])
            auth = self.fields["auth_secret"]
            key = self.fields["enc_key"]
            self._eval_sdr()
            if self.sdr.get("mode") == "rtlsdr":
                ensure_pyrtlsdr()
            gain_str = self.fields.get("sdr_gain", "auto").strip() or "auto"
            ppm_raw = self.fields.get("sdr_ppm", "0").strip()
            ppm_int = int(ppm_raw) if ppm_raw.lstrip("-").isdigit() else 0
            ports_list = [int(p.strip()) for p in self.fields.get("grabber_ports", "").split(",") if p.strip().isdigit()]
            procs_count = self.process_count
            chans_val = self.fields.get("grabber_chans")
            dev_idx = self.device_index
            sdr_val = self.sdr

        mode_val = getattr(self, "sdr_mode", "auto")
        tcp_h = self.fields.get("rtl_tcp_host", "127.0.0.1").strip() or "127.0.0.1"
        tcp_p_raw = self.fields.get("rtl_tcp_port", "1234").strip()
        tcp_p = int(tcp_p_raw) if tcp_p_raw.isdigit() else 1234
        if sdr_val is not None and isinstance(sdr_val, dict):
            sdr_val["mode"] = mode_val
            sdr_val["rtl_tcp_host"] = tcp_h
            sdr_val["rtl_tcp_port"] = tcp_p

        ex_flux = (self.existing or {}).get("flux", {})
        burst_max = int(ex_flux["burst_max_packets"]) if ("burst_max_packets" in ex_flux and ex_flux["burst_max_packets"] != 1000) else 100
        burst_int = int(ex_flux["burst_interval_sec"]) if ("burst_interval_sec" in ex_flux and ex_flux["burst_interval_sec"] != 600) else 120

        ex_eng_conns = (self.existing or {}).get("engine", {}).get("connections", {})
        banc_init_hist = int(ex_eng_conns.get("banc_initial_history_sec", 60))

        latch_gain_str = self.fields.get("latch_gain", gain_str).strip() or gain_str
        latch_ppm_raw = self.fields.get("latch_ppm", str(ppm_int)).strip()
        try:
            latch_ppm_int = int(latch_ppm_raw) if latch_ppm_raw else ppm_int
        except ValueError:
            latch_ppm_int = ppm_int
        fred_gain_str = self.fields.get("fred_gain", gain_str).strip() or gain_str
        fred_ppm_raw = self.fields.get("fred_ppm", str(ppm_int)).strip()
        try:
            fred_ppm_int = int(fred_ppm_raw) if fred_ppm_raw else ppm_int
        except ValueError:
            fred_ppm_int = ppm_int
        vox_gain_str = self.fields.get("vox_gain", gain_str).strip() or gain_str
        vox_ppm_raw = self.fields.get("vox_ppm", str(ppm_int)).strip()
        try:
            vox_ppm_int = int(vox_ppm_raw) if vox_ppm_raw else ppm_int
        except ValueError:
            vox_ppm_int = ppm_int

        merged_parsers, merged_spy_rules, _, _ = resolve_preserved_parser_rules(self.existing)

        cfg = config_loader.generate_unified_config(
            deployment_mode=dep_mode_val,
            banc_location=banc_loc_val,
            banc_host=host,
            banc_port=port,
            auth_secret=auth,
            encryption_key=key,
            identity=self.node_identity,
            process_count=procs_count,
            channels=chans_val,
            ports=ports_list,
            device_index=dev_idx,
            atcs_device_index=getattr(self, "atcs_device_index", config_loader.DEFAULT_ATCS_DEVICE),
            fred_device_index=getattr(self, "fred_device_index", config_loader.DEFAULT_FRED_DEVICE),
            vox_device_index=getattr(self, "vox_device_index", config_loader.DEFAULT_VOX_DEVICE),
            latch_enabled=(getattr(self, "latch_enabled", True) if dep_mode_val != "engines_viewers" else False),
            latch_chans=self.fields.get("latch_chans", "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6").strip() or "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6",
            fred_enabled=(getattr(self, "fred_enabled", True) if dep_mode_val != "engines_viewers" else False),
            fred_chans=self.fields.get("fred_chans", "EOT,DPU3,DPU4").strip() or "EOT,DPU3,DPU4",
            vox_enabled=(getattr(self, "vox_enabled", True) if dep_mode_val != "engines_viewers" else False),
            vox_chans=self.fields.get("vox_chans", config_loader.DEFAULT_VOX_CHANS).strip() or config_loader.DEFAULT_VOX_CHANS,
            sdr=sdr_val,
            gain=gain_str,
            ppm=ppm_int,
            latch_gain=latch_gain_str if dep_mode_val != "engines_viewers" else None,
            latch_ppm=latch_ppm_int if dep_mode_val != "engines_viewers" else None,
            fred_gain=fred_gain_str if dep_mode_val != "engines_viewers" else None,
            fred_ppm=fred_ppm_int if dep_mode_val != "engines_viewers" else None,
            vox_gain=vox_gain_str if dep_mode_val != "engines_viewers" else None,
            vox_ppm=vox_ppm_int if dep_mode_val != "engines_viewers" else None,
            packet_source=pkt_src_val,
            flux_mcast_group=flux_grp,
            flux_mcast_port=flux_prt,
            burst_max_packets=burst_max,
            burst_interval_sec=burst_int,
            banc_initial_history_sec=banc_init_hist,
            sdr_mode=mode_val if dep_mode_val != "engines_viewers" else None,
            rtl_tcp_host=tcp_h if dep_mode_val != "engines_viewers" else None,
            rtl_tcp_port=tcp_p if dep_mode_val != "engines_viewers" else None,
            grabber_region=self.grabber_region if dep_mode_val != "engines_viewers" else None,
            latch_region=self.latch_region if dep_mode_val != "engines_viewers" else None,
            fred_region=self.fred_region if dep_mode_val != "engines_viewers" else None,
            vox_region=self.vox_region if dep_mode_val != "engines_viewers" else None,
            parsers=merged_parsers,
            spy_rules=merged_spy_rules,
        )
        config_loader.preserve_emp_config(self.existing, cfg)
        finalize_install(cfg, self.autostart_boot)
        return cfg

    # ----- input -------------------------------------------------------------
    def _clipboard_text(self) -> str:
        import pygame
        # 1. Primary: Use pygame.scrap (native SDL clipboard, cross-platform Windows/Linux/macOS)
        try:
            raw = pygame.scrap.get_text()
            if raw:
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8", errors="replace")
                    except Exception:
                        raw = raw.decode("latin1", errors="replace")
                clean = str(raw).replace("\ufeff", "").replace("\x00", "").strip()
                if clean:
                    return clean.splitlines()[0]
        except Exception:
            pass

        # 2. Windows fallback: direct Win32 API via ctypes with strict 64-bit argument/return types
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32

                user32.OpenClipboard.argtypes = [wintypes.HWND]
                user32.OpenClipboard.restype = wintypes.BOOL
                user32.CloseClipboard.argtypes = []
                user32.CloseClipboard.restype = wintypes.BOOL
                user32.GetClipboardData.argtypes = [wintypes.UINT]
                user32.GetClipboardData.restype = wintypes.HANDLE
                kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalLock.restype = wintypes.LPVOID
                kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalUnlock.restype = wintypes.BOOL

                CF_UNICODETEXT = 13
                if user32.OpenClipboard(None):
                    try:
                        h_clip = user32.GetClipboardData(CF_UNICODETEXT)
                        if h_clip:
                            p_clip = kernel32.GlobalLock(h_clip)
                            if p_clip:
                                try:
                                    txt = ctypes.c_wchar_p(p_clip).value
                                    if txt:
                                        clean = str(txt).replace("\ufeff", "").replace("\x00", "").strip()
                                        if clean:
                                            return clean.splitlines()[0]
                                finally:
                                    kernel32.GlobalUnlock(h_clip)
                    finally:
                        user32.CloseClipboard()
            except Exception:
                pass

        return ""

    def _field_editable(self, name: str) -> bool:
        if name == "enc_key":
            if getattr(self, "deployment_mode", None) == "engines_viewers":
                return True
            if getattr(self, "step", None) == 3 and getattr(self, "packet_source", None) == "banc":
                return True
            return self.key_mode == "existing"
        return True

    def _set_active(self, name: Optional[str]):
        prev = self.active_field
        self.active_field = name
        self.select_all_active = False
        if name and name in self.fields:
            self.cursor_pos = len(self.fields[name])
            if getattr(self, "text_editor", None) is not None:
                self.text_editor.activate(name, self.fields[name], select_all=False)
        if prev == "sdr_path" and name != "sdr_path":
            self._eval_sdr()
        if prev == "grabber_chans" and name != "grabber_chans":
            self._on_grabber_chans_changed()

    def _on_grabber_chans_changed(self):
        """When user finishes specifying --chans, automatically suggest procs ports corresponding to channel numbers."""
        raw_val = self.fields.get("grabber_chans", "").strip()
        if not raw_val:
            return
        _, clean_chans, _ = config_loader.parse_channels_with_locks(raw_val)
        if clean_chans:
            ports = config_loader.generate_default_ports(clean_chans, self.process_count)
            self.fields["grabber_ports"] = ", ".join(str(p) for p in ports)
            self.custom_ports_edited = False

    def _calc_cursor_pos(self, name: str, click_x: int) -> int:
        """Calculates character index corresponding to click_x inside field name."""
        text = self.fields.get(name, "")
        r = self._rect(name)
        ed = getattr(self, "text_editor", None)
        if ed is not None:
            pos = ed.click_in_box(name, text, click_x, font=self.font_body, box_rect=r, pad_x=10)
            self.select_all_active = False
            return pos
        scroll = self.field_scroll.get(name, 0)
        rel_x = click_x - (r.x + 10)
        if rel_x <= 0:
            return scroll
        best_pos = scroll
        min_dist = float("inf")
        for i in range(scroll, len(text) + 1):
            substr = text[scroll:i]
            w = self.font_body.size(substr)[0]
            dist = abs(w - rel_x)
            if dist < min_dist:
                min_dist = dist
                best_pos = i
            elif w > rel_x:
                break
        return best_pos

    def _handle_keydown(self, event):
        import pygame
        name = self.active_field
        if not name or not self._field_editable(name):
            return
        buf = self.fields[name]
        pos = max(0, min(len(buf), self.cursor_pos))

        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_ESCAPE, pygame.K_TAB):
            self._set_active(None)
            self.select_all_active = False
            return
        if name == "enc_key" and (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_META)) and event.key == pygame.K_v:
            clip_val = self._clipboard_text()
            pasted = "".join(ch for ch in clip_val if ch.isprintable()).strip().strip("'\"")
            if pasted and (len(pasted) >= 40 or getattr(self, "select_all_active", False)):
                buf = pasted
                self.cursor_pos = len(buf)
                self.select_all_active = False
                if getattr(self, "text_editor", None) is not None:
                    self.text_editor.activate(name, buf, select_all=False)
                self.fields[name] = buf
                return

        ed = getattr(self, "text_editor", None)
        if ed is not None:
            ed.set_cursor(name, pos, buf, select_all=bool(getattr(self, "select_all_active", False)))
            new_buf, handled, changed = ed.handle_key(
                event, buf, key_id=name, select_all=bool(getattr(self, "select_all_active", False)),
                allow_ctrl_bs_clear=False,
            )
            if handled:
                self.select_all_active = ed.get_select_all(name)
                self.cursor_pos = ed.get_cursor(name, new_buf)
                if changed:
                    self.fields[name] = new_buf
                    if name == "grabber_ports":
                        self.custom_ports_edited = True
                    elif name == "banc_host":
                        self.banc_ip_version = config_loader.detect_ip_version(parse_endpoint(new_buf)[0])
                return

        elif (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_META)) and event.key == pygame.K_a:
            self.select_all_active = True
            return
        elif (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_META)) and event.key == pygame.K_v:
            clip_val = self._clipboard_text()
            pasted = "".join(ch for ch in clip_val if ch.isprintable()).strip().strip("'\"")
            if pasted:
                if name == "enc_key" and (len(pasted) >= 40 or getattr(self, "select_all_active", False)):
                    buf = pasted
                    self.cursor_pos = len(buf)
                elif getattr(self, "select_all_active", False):
                    buf = pasted
                    self.cursor_pos = len(buf)
                else:
                    buf = buf[:pos] + pasted + buf[pos:]
                    self.cursor_pos = pos + len(pasted)
            self.select_all_active = False
        elif event.key == pygame.K_BACKSPACE:
            if getattr(self, "select_all_active", False):
                buf = ""
                self.cursor_pos = 0
                self.select_all_active = False
            elif pos > 0:
                buf = buf[:pos - 1] + buf[pos:]
                self.cursor_pos = pos - 1
        elif event.key == pygame.K_DELETE:
            if getattr(self, "select_all_active", False):
                buf = ""
                self.cursor_pos = 0
                self.select_all_active = False
            elif pos < len(buf):
                buf = buf[:pos] + buf[pos + 1:]
                # cursor_pos stays pos
        elif event.key == pygame.K_LEFT:
            self.select_all_active = False
            self.cursor_pos = max(0, pos - 1)
            return
        elif event.key == pygame.K_RIGHT:
            self.select_all_active = False
            self.cursor_pos = min(len(buf), pos + 1)
            return
        elif event.key == pygame.K_HOME:
            self.select_all_active = False
            self.cursor_pos = 0
            return
        elif event.key == pygame.K_END:
            self.select_all_active = False
            self.cursor_pos = len(buf)
            return
        elif event.unicode and event.unicode.isprintable() and not (event.mod & (pygame.KMOD_CTRL | pygame.KMOD_META)):
            if getattr(self, "select_all_active", False):
                buf = event.unicode
                self.cursor_pos = len(buf)
                self.select_all_active = False
            else:
                buf = buf[:pos] + event.unicode + buf[pos:]
                self.cursor_pos = pos + len(event.unicode)

        self.fields[name] = buf
        if name == "grabber_ports":
            self.custom_ports_edited = True
        elif name == "banc_host":
            self.banc_ip_version = config_loader.detect_ip_version(parse_endpoint(buf)[0])

    def _eval_sdr(self):
        """Re-evaluates the SDR settings from the typed path (and PATH detection)."""
        path = self.fields["sdr_path"].strip()
        if self.sdr_env is None:
            self.sdr_env = config_loader.detect_sdr_environment(self.sdr.get("rtlsdr_dll_dir"))
        if path:
            self.sdr = config_loader.build_sdr_settings(path, self.sdr_env)
        elif not any(self.existing_sdr.get(k) for k in ("rtl_sdr_bin", "rtl_tcp_bin", "rtlsdr_dll_dir")):
            self.sdr = config_loader.build_sdr_settings(None, self.sdr_env)
        else:
            self.sdr = dict(self.existing_sdr)
            self.sdr["error"] = None
        if hasattr(self, "sdr_mode") and self.sdr_mode:
            self.sdr["mode"] = self.sdr_mode
            self.sdr["rtl_tcp_host"] = self.fields.get("rtl_tcp_host", "127.0.0.1").strip() or "127.0.0.1"
            try:
                self.sdr["rtl_tcp_port"] = int(self.fields.get("rtl_tcp_port", "1234").strip() or "1234")
            except ValueError:
                self.sdr["rtl_tcp_port"] = 1234

    def _can_advance(self) -> Tuple[bool, str]:
        if self.deployment_mode == "engines_viewers":
            if self.step == 3:
                if getattr(self, "packet_source", "flux") == "flux":
                    if not self.fields.get("flux_mcast_group", "").strip():
                        return False, "Enter the Flux Multicast Group (e.g. 239.1.1.1)."
                    prt = self.fields.get("flux_mcast_port", "").strip()
                    if not prt.isdigit() or not (1024 <= int(prt) <= 65535):
                        return False, "Enter a valid Flux Multicast Port (1024-65535)."
                    return True, ""
                else: # banc
                    if not parse_endpoint(self.fields.get("banc_host", ""))[0]:
                        return False, "Enter the Banc host / IP (e.g. 192.168.1.10:23009)."
                    if len(self.fields.get("auth_secret", "")) < config_loader.MIN_AUTH_SECRET_LEN:
                        return False, f"The authentication secret needs at least {config_loader.MIN_AUTH_SECRET_LEN} characters."
                    if not config_loader.is_valid_encryption_key(self.fields.get("enc_key", "")):
                        return False, "The encryption key is not valid (44 characters, URL-safe base64). Press 'New Key' or paste a valid key."
                    return True, ""
            return True, ""

        if self.step == 3 and self.deployment_mode == "cloud" and self.banc_location == "remote":
            if self.remote_substep is None and self.remote_banc_mode == "existing":
                if not parse_endpoint(self.fields["banc_host"])[0]:
                    return False, "Enter the Banc host / IP (and optional port)."
            elif self.remote_substep == "ssh_deploy":
                if self.ssh_deploying:
                    return False, "Cloud Banc deployment is in progress..."
                if not self.ssh_deploy_ok:
                    if self.ssh_deploy_attempted:
                        return True, ""
                    return False, "Click 'Deploy & Start Cloud Banc' first, or click '< Back' to edit/switch."
        if self.step == 4 and self.deployment_mode == "cloud":
            if len(self.fields["auth_secret"]) < config_loader.MIN_AUTH_SECRET_LEN:
                return False, f"The authentication secret needs at least {config_loader.MIN_AUTH_SECRET_LEN} characters."
            if not config_loader.is_valid_encryption_key(self.fields["enc_key"]):
                return False, "The encryption key is not valid (44 characters, URL-safe base64). Generate a new one or paste a valid key."
        if self.step == 5:
            if not self.fields.get("grabber_chans", "").strip():
                return False, "Specify at least one valid radio channel (e.g. 101, 102., 107l)."
            raw_ch, clean_chans, _ = config_loader.parse_channels_with_locks(self.fields.get("grabber_chans", ""))
            if not clean_chans:
                return False, "Specify at least one valid radio channel (e.g. 101, 102., 107l)."
            ports = [p.strip() for p in self.fields.get("grabber_ports", "").split(",") if p.strip()]
            valid_ports = []
            for p in ports:
                if not p.isdigit() or not (1024 <= int(p) <= 65535):
                    return False, f"Invalid port '{p}'. Ports must be integers between 1024 and 65535."
                valid_ports.append(int(p))
            if len(valid_ports) != self.process_count:
                return False, f"Process count is {self.process_count}, but {len(valid_ports)} port(s) were specified. Click 'Auto Ports' or provide {self.process_count} comma-separated ports."
            if len(set(valid_ports)) != len(valid_ports):
                return False, "Duplicate ports detected. Each Grabber process requires a unique port."
        if self.step == 6:
            self._eval_sdr()
            if getattr(self, "sdr_mode", "auto") == "tcp":
                h = self.fields.get("rtl_tcp_host", "").strip()
                if not h:
                    return False, "Enter the RTL-TCP server host or IP address (e.g. 127.0.0.1)."
                p = self.fields.get("rtl_tcp_port", "").strip()
                if not p.isdigit() or not (1 <= int(p) <= 65535):
                    return False, "Enter a valid RTL-TCP server port (1-65535)."
            if self.fields["sdr_path"].strip() and self.sdr.get("error"):
                return False, self.sdr["error"]
        if self.step == 7 and getattr(self, "latch_enabled", True):
            lg = self.fields.get("latch_gain", "auto").strip().lower()
            if lg and lg != "auto":
                try:
                    float(lg)
                except ValueError:
                    return False, "Latch Tuner Gain must be 'auto' or a number in dB (e.g. 28.0)."
            lp = self.fields.get("latch_ppm", "0").strip()
            if lp:
                try:
                    int(lp)
                except ValueError:
                    return False, "Latch Freq Correction (PPM) must be an integer (e.g. 0, -15, 20)."
        if self.step == 8 and getattr(self, "fred_enabled", True):
            fg = self.fields.get("fred_gain", "auto").strip().lower()
            if fg and fg != "auto":
                try:
                    float(fg)
                except ValueError:
                    return False, "Fred Tuner Gain must be 'auto' or a number in dB (e.g. 28.0)."
            fp = self.fields.get("fred_ppm", "0").strip()
            if fp:
                try:
                    int(fp)
                except ValueError:
                    return False, "Fred Freq Correction (PPM) must be an integer (e.g. 0, -15, 20)."
        if self.step == 9 and getattr(self, "vox_enabled", True):
            vg = self.fields.get("vox_gain", "auto").strip().lower()
            if vg and vg != "auto":
                try:
                    float(vg)
                except ValueError:
                    return False, "Vox Tuner Gain must be 'auto' or a number in dB (e.g. 28.0)."
            vp = self.fields.get("vox_ppm", "0").strip()
            if vp:
                try:
                    int(vp)
                except ValueError:
                    return False, "Vox Freq Correction (PPM) must be an integer (e.g. 0, -15, 20)."
        return True, ""

    def _handle_mouse(self, event):
        import pygame
        if isinstance(event, (tuple, list)):
            pos = tuple(event)
        elif hasattr(event, "button"):
            if event.button != 1:
                return
            pos = event.pos
        elif hasattr(event, "pos"):
            pos = event.pos
        else:
            return

        # Navigation buttons (Next / Back)
        if self._rect("next").collidepoint(pos):
            if self.active_field:
                self._set_active(None)
            ok, msg = self._can_advance()
            self.status_msg = msg
            if ok:
                if self.deployment_mode == "engines_viewers":
                    if self.step == 2:
                        self.step = 3
                        return
                    elif self.step == 3:
                        if getattr(self, "packet_source", "flux") == "banc":
                            h = parse_endpoint(self.fields["banc_host"])[0]
                            threading.Thread(
                                target=lambda: setattr(self, "local_identities", collect_local_identities(h, [self.node_identity])),
                                daemon=True,
                            ).start()
                        self.step = 10
                        return
                    elif self.step >= 10:
                        self.completed = True
                        return

                if self.step == 3 and self.deployment_mode == "cloud" and self.banc_location == "remote":
                    if self.remote_substep is None and self.remote_banc_mode == "scratch":
                        if not self.fields["ssh_host"]:
                            cur_h = parse_endpoint(self.fields["banc_host"])[0]
                            if cur_h and cur_h != "127.0.0.1":
                                self.fields["ssh_host"] = cur_h
                        self.remote_substep = "vm_prereq"
                        return
                    elif self.remote_substep == "vm_prereq":
                        self.remote_substep = "ssh_deploy"
                        return
                    elif self.remote_substep == "ssh_deploy":
                        host = self.fields["ssh_host"].strip().strip("[]") or "127.0.0.1"
                        b_port = int(self.fields["ssh_banc_port"]) if self.fields["ssh_banc_port"].strip().isdigit() else 23009
                        self.fields["banc_host"] = config_loader.format_endpoint(host, b_port)
                        self.banc_ip_version = config_loader.detect_ip_version(host)
                        self.remote_substep = None
                    elif self.remote_substep is None and self.remote_banc_mode == "existing":
                        h = parse_endpoint(self.fields["banc_host"])[0]
                        threading.Thread(
                            target=lambda: setattr(self, "local_identities", collect_local_identities(h, [self.node_identity])),
                            daemon=True,
                        ).start()
                if self.step < self.total_steps:
                    self.step += 1
                else:
                    self.completed = True
            return
        if self._rect("back").collidepoint(pos):
            self._set_active(None)
            self.status_msg = ""
            if self.deployment_mode == "engines_viewers":
                if self.step >= 10:
                    self.step = 3
                    return
                elif self.step == 3:
                    self.step = 2
                    return
                elif self.step == 2:
                    self.step = 1
                    return
            if self.step == 3 and self.remote_substep == "ssh_deploy":
                self.remote_substep = "vm_prereq"
                return
            if self.step == 3 and self.remote_substep == "vm_prereq":
                self.remote_substep = None
                return
            if self.step == 4 and self.deployment_mode == "cloud" and self.banc_location == "remote" and self.remote_banc_mode == "scratch":
                self.step = 3
                self.remote_substep = "ssh_deploy"
                return
            if self.step > 1:
                self.step -= 1
            return

        if self.step == 1:
            if self._rect("install").collidepoint(pos) and not self.installing and self.missing_deps:
                self._trigger_dependency_install()
            elif self._rect("install_opt").collidepoint(pos) and not self.installing and self.missing_optional_deps:
                self._trigger_dependency_install(targets=list(self.missing_optional_deps))

        elif self.step == 2:
            if self._rect("card_local").collidepoint(pos):
                self.deployment_mode = "local"
            elif self._rect("card_cloud").collidepoint(pos):
                self.deployment_mode = "cloud"
            elif self._rect("card_client").collidepoint(pos):
                self.deployment_mode = "engines_viewers"
                self.key_mode = "existing"
                if not self.ex_key:
                    self.fields["enc_key"] = ""

        elif self.step == 3:
            if self.deployment_mode == "engines_viewers":
                if self._rect("src_flux").collidepoint(pos):
                    self.packet_source = "flux"
                    self._set_active(None)
                elif self._rect("src_banc").collidepoint(pos):
                    self.packet_source = "banc"
                    self.key_mode = "existing"
                    self._set_active(None)
                elif getattr(self, "packet_source", "flux") == "flux":
                    for fn in ("flux_mcast_group", "flux_mcast_port"):
                        if self._rect(fn).collidepoint(pos):
                            self._set_active(fn)
                            self.cursor_pos = self._calc_cursor_pos(fn, pos[0])
                            return
                    self._set_active(None)
                else: # banc
                    if self._rect("auth_show").collidepoint(pos):
                        self.show_secret = not self.show_secret
                    elif self._rect("auth_gen").collidepoint(pos):
                        self.fields["auth_secret"] = config_loader.generate_auth_secret()
                        self.show_secret = True
                    elif self._rect("key_paste").collidepoint(pos):
                        clip = self._clipboard_text()
                        if clip:
                            self.fields["enc_key"] = clip.strip().strip("'\"")
                            self.key_mode = "existing"
                            self._set_active("enc_key")
                            self.cursor_pos = len(self.fields["enc_key"])
                            self.status_msg = "Encryption key pasted from clipboard."
                        else:
                            self.status_msg = "Clipboard is empty. Copy key to clipboard first."
                    elif self._rect("key_regen").collidepoint(pos):
                        self.fields["enc_key"] = config_loader.generate_encryption_key()
                        self.key_mode = "existing"
                        self._set_active("enc_key")
                        self.cursor_pos = len(self.fields["enc_key"])
                        self.status_msg = "Generated new random Fernet encryption key."
                    for fn in ("banc_host", "auth_secret", "enc_key"):
                        if self._rect(fn).collidepoint(pos):
                            if fn == "enc_key":
                                self.key_mode = "existing"
                            self._set_active(fn)
                            self.cursor_pos = self._calc_cursor_pos(fn, pos[0])
                            return
                    self._set_active(None)
                return

            if self.remote_substep == "vm_prereq":
                self._set_active(None)
            elif self.remote_substep == "ssh_deploy":
                if self._rect("ssh_deploy_btn").collidepoint(pos) and not self.ssh_deploying:
                    self._trigger_ssh_banc_deploy()
                if (
                    not self.ssh_deploy_ok
                    and self.ssh_deploy_attempted
                    and not self.ssh_deploying
                    and self._rect("ssh_proceed_btn").collidepoint(pos)
                ):
                    host = self.fields["ssh_host"].strip().strip("[]") or "127.0.0.1"
                    b_port = int(self.fields["ssh_banc_port"]) if self.fields["ssh_banc_port"].strip().isdigit() else 23009
                    self.fields["banc_host"] = config_loader.format_endpoint(host, b_port)
                    self.banc_ip_version = config_loader.detect_ip_version(host)
                    self.remote_substep = None
                    self.step += 1
                    return
                for fname in ("ssh_host", "ssh_port", "ssh_banc_port", "ssh_user", "ssh_key"):
                    if self._rect(fname).collidepoint(pos):
                        self._set_active(fname)
                        self.cursor_pos = self._calc_cursor_pos(fname, pos[0])
                        return
                self._set_active(None)
            else:
                if self._rect("loc_local").collidepoint(pos):
                    self.banc_location = "local"
                    self.fields["banc_host"] = "127.0.0.1:23009"
                    self.banc_ip_version = "ipv4"
                elif self._rect("loc_remote").collidepoint(pos):
                    self.banc_location = "remote"
                elif self.banc_location == "remote" and self._rect("remote_existing").collidepoint(pos):
                    self.remote_banc_mode = "existing"
                elif self.banc_location == "remote" and self._rect("remote_scratch").collidepoint(pos):
                    self.remote_banc_mode = "scratch"
                if (
                    self.deployment_mode == "cloud"
                    and self.banc_location == "remote"
                    and self.remote_banc_mode == "existing"
                    and self._rect("banc_host").collidepoint(pos)
                ):
                    self._set_active("banc_host")
                    self.cursor_pos = self._calc_cursor_pos("banc_host", pos[0])
                else:
                    self._set_active(None)

        elif self.step == 4 and self.deployment_mode == "cloud":
            if self._rect("auth_show").collidepoint(pos):
                self.show_secret = not self.show_secret
            elif self._rect("auth_gen").collidepoint(pos):
                self.fields["auth_secret"] = config_loader.generate_auth_secret()
                self.show_secret = True
            elif self._rect("key_gen").collidepoint(pos):
                self.key_mode = "generate"
                self.fields["enc_key"] = config_loader.generate_encryption_key()
            elif self._rect("key_exist").collidepoint(pos):
                if self.key_mode != "existing":
                    self.key_mode = "existing"
                    self.fields["enc_key"] = self.ex_key
            elif self._rect("key_paste").collidepoint(pos):
                clip = self._clipboard_text()
                if clip:
                    self.key_mode = "existing"
                    self.fields["enc_key"] = clip.strip().strip("'\"")
                    self.cursor_pos = len(self.fields["enc_key"])
                    self._set_active("enc_key")
                    self.status_msg = "Encryption key pasted from clipboard."
                else:
                    self.status_msg = "Clipboard is empty. Copy key to clipboard first."
            elif self._rect("key_regen").collidepoint(pos) and self.key_mode == "generate":
                self.fields["enc_key"] = config_loader.generate_encryption_key()
            if self._rect("auth_secret").collidepoint(pos):
                self._set_active("auth_secret")
                self.cursor_pos = self._calc_cursor_pos("auth_secret", pos[0])
            elif self._rect("enc_key").collidepoint(pos):
                self.key_mode = "existing"
                self._set_active("enc_key")
                self.cursor_pos = self._calc_cursor_pos("enc_key", pos[0])
            else:
                self._set_active(None)

        elif self.step == 5:
            if self._rect("scan_channels").collidepoint(pos) and not getattr(self, "scanning", False):
                self._trigger_channel_scan()
                return
            elif self._rect("grabber_chans").collidepoint(pos):
                self._set_active("grabber_chans")
                self.cursor_pos = self._calc_cursor_pos("grabber_chans", pos[0])
                return
            elif self._rect("grabber_ports").collidepoint(pos):
                self._set_active("grabber_ports")
                self.cursor_pos = self._calc_cursor_pos("grabber_ports", pos[0])
                return
            elif self._rect("procs_minus").collidepoint(pos):
                self._set_active(None)
                if self.process_count > 1:
                    self.process_count -= 1
                    self._sync_ports_for_procs()
                return
            elif self._rect("procs_plus").collidepoint(pos):
                self._set_active(None)
                if self.process_count < self.max_allowed_procs:
                    self.process_count += 1
                    self._sync_ports_for_procs()
                return
            elif self._rect("proc_preset_1").collidepoint(pos):
                self._set_active(None)
                self.process_count = 1
                self._sync_ports_for_procs()
                return
            elif self._rect("proc_preset_2").collidepoint(pos):
                self._set_active(None)
                self.process_count = min(2, self.max_allowed_procs)
                self._sync_ports_for_procs()
                return
            elif self._rect("proc_preset_4").collidepoint(pos):
                self._set_active(None)
                self.process_count = min(4, self.max_allowed_procs)
                self._sync_ports_for_procs()
                return
            elif self._rect("proc_preset_max").collidepoint(pos):
                self._set_active(None)
                self.process_count = self.max_allowed_procs
                self._sync_ports_for_procs()
                return
            elif self._rect("ports_auto").collidepoint(pos):
                self._set_active(None)
                self._regenerate_auto_ports()
                return
            else:
                self._set_active(None)

        elif self.step == 6:
            if self._rect("dev_minus").collidepoint(pos):
                self.device_index = max(0, self.device_index - 1)
            elif self._rect("dev_plus").collidepoint(pos):
                self.device_index = min(15, self.device_index + 1)
            elif self._rect("sdr_gain").collidepoint(pos):
                self._set_active("sdr_gain")
                self.cursor_pos = self._calc_cursor_pos("sdr_gain", pos[0])
            elif self._rect("sdr_ppm").collidepoint(pos):
                self._set_active("sdr_ppm")
                self.cursor_pos = self._calc_cursor_pos("sdr_ppm", pos[0])
            elif self._rect("sdr_mode_auto").collidepoint(pos):
                self.sdr_mode = "auto"
                self._set_active(None)
            elif self._rect("sdr_mode_pipe").collidepoint(pos):
                self.sdr_mode = "pipe"
                self._set_active(None)
            elif self._rect("sdr_mode_tcp").collidepoint(pos):
                self.sdr_mode = "tcp"
                self._set_active(None)
            elif self._rect("sdr_mode_rtlsdr").collidepoint(pos):
                self.sdr_mode = "rtlsdr"
                self._set_active(None)
            elif self._rect("sdr_mode_rsptcp").collidepoint(pos):
                self.sdr_mode = "rsptcp"
                self._set_active(None)
            elif self._rect("sdr_mode_soapy").collidepoint(pos):
                self.sdr_mode = "soapy"
                self._set_active(None)
            elif self._rect("sdr_mode_stdin").collidepoint(pos):
                self.sdr_mode = "stdin"
                self._set_active(None)
            elif getattr(self, "sdr_mode", "auto") in ("tcp", "rsptcp") and self._rect("rtl_tcp_host").collidepoint(pos):
                self._set_active("rtl_tcp_host")
                self.cursor_pos = self._calc_cursor_pos("rtl_tcp_host", pos[0])
            elif getattr(self, "sdr_mode", "auto") in ("tcp", "rsptcp") and self._rect("rtl_tcp_port").collidepoint(pos):
                self._set_active("rtl_tcp_port")
                self.cursor_pos = self._calc_cursor_pos("rtl_tcp_port", pos[0])
            elif self._rect("sdr_path").collidepoint(pos):
                self._set_active("sdr_path")
                self.cursor_pos = self._calc_cursor_pos("sdr_path", pos[0])
            elif self._rect("grabber_map_btn").collidepoint(pos):
                self._set_active(None)
                self._open_region_map_modal("grabber")
            elif self.grabber_region is not None and self._rect("grabber_map_clear").collidepoint(pos):
                self._set_active(None)
                self.clear_sdr_region("grabber")
            else:
                self._set_active(None)

        elif self.step == 7:
            if self._rect("latch_enable_cb").collidepoint(pos):
                self.latch_enabled = not self.latch_enabled
                self._set_active(None)
            elif self.latch_enabled:
                if self._rect("atcs_dev_minus").collidepoint(pos):
                    self.atcs_device_index = max(0, self.atcs_device_index - 1)
                elif self._rect("atcs_dev_plus").collidepoint(pos):
                    self.atcs_device_index = min(15, self.atcs_device_index + 1)
                elif self._rect("latch_gain").collidepoint(pos):
                    self._set_active("latch_gain")
                    self.cursor_pos = self._calc_cursor_pos("latch_gain", pos[0])
                elif self._rect("latch_ppm").collidepoint(pos):
                    self._set_active("latch_ppm")
                    self.cursor_pos = self._calc_cursor_pos("latch_ppm", pos[0])
                elif self._rect("latch_map_btn").collidepoint(pos):
                    self._set_active(None)
                    self._open_region_map_modal("latch")
                elif self._rect("latch_same_grabber").collidepoint(pos):
                    self._set_active(None)
                    self.copy_grabber_region_to("latch")
                elif self.latch_region is not None and self._rect("latch_map_clear").collidepoint(pos):
                    self._set_active(None)
                    self.clear_sdr_region("latch")
                elif self._rect("latch_chans").collidepoint(pos):
                    self._set_active("latch_chans")
                    self.cursor_pos = self._calc_cursor_pos("latch_chans", pos[0])
                elif self._rect("latch_preset_bcp").collidepoint(pos):
                    self.fields["latch_chans"] = "BCP1,BCP2,BCP3,BCP4,BCP5,BCP6"
                    self._set_active(None)
                elif self._rect("latch_preset_mcp").collidepoint(pos):
                    self.fields["latch_chans"] = "MCP1,MCP2,MCP3,MCP4,MCP5,MCP6"
                    self._set_active(None)
                else:
                    self._set_active(None)

        elif self.step == 8:
            if self._rect("fred_enable_cb").collidepoint(pos):
                self.fred_enabled = not self.fred_enabled
                self._set_active(None)
            elif self.fred_enabled:
                if self._rect("fred_dev_minus").collidepoint(pos):
                    self.fred_device_index = max(0, self.fred_device_index - 1)
                elif self._rect("fred_dev_plus").collidepoint(pos):
                    self.fred_device_index = min(15, self.fred_device_index + 1)
                elif self._rect("fred_gain").collidepoint(pos):
                    self._set_active("fred_gain")
                    self.cursor_pos = self._calc_cursor_pos("fred_gain", pos[0])
                elif self._rect("fred_ppm").collidepoint(pos):
                    self._set_active("fred_ppm")
                    self.cursor_pos = self._calc_cursor_pos("fred_ppm", pos[0])
                elif self._rect("fred_map_btn").collidepoint(pos):
                    self._set_active(None)
                    self._open_region_map_modal("fred")
                elif self._rect("fred_same_grabber").collidepoint(pos):
                    self._set_active(None)
                    self.copy_grabber_region_to("fred")
                elif self.fred_region is not None and self._rect("fred_map_clear").collidepoint(pos):
                    self._set_active(None)
                    self.clear_sdr_region("fred")
                elif self._rect("fred_chans").collidepoint(pos):
                    self._set_active("fred_chans")
                    self.cursor_pos = self._calc_cursor_pos("fred_chans", pos[0])
                elif self._rect("fred_preset_457").collidepoint(pos):
                    self.fields["fred_chans"] = "EOT,DPU3,DPU4"
                    self._set_active(None)
                elif self._rect("fred_preset_452").collidepoint(pos):
                    self.fields["fred_chans"] = "HOT,DPU1,DPU2,RLC1,RLC2,RLC3,RLC4,RLC5"
                    self._set_active(None)
                elif self._rect("fred_preset_eot").collidepoint(pos):
                    self.fields["fred_chans"] = "EOT"
                    self._set_active(None)
                elif self._rect("fred_preset_all").collidepoint(pos):
                    self.fields["fred_chans"] = "EOT,HOT,DPU1,DPU2,DPU3,DPU4,RLC1,RLC2,RLC3,RLC4,RLC5"
                    self._set_active(None)
                else:
                    self._set_active(None)

        elif self.step == 9:
            if self._rect("vox_enable_cb").collidepoint(pos):
                self.vox_enabled = not self.vox_enabled
                self._set_active(None)
            elif self.vox_enabled:
                if self._rect("vox_dev_minus").collidepoint(pos):
                    self.vox_device_index = max(0, self.vox_device_index - 1)
                elif self._rect("vox_dev_plus").collidepoint(pos):
                    self.vox_device_index = min(15, self.vox_device_index + 1)
                elif self._rect("vox_gain").collidepoint(pos):
                    self._set_active("vox_gain")
                    self.cursor_pos = self._calc_cursor_pos("vox_gain", pos[0])
                elif self._rect("vox_ppm").collidepoint(pos):
                    self._set_active("vox_ppm")
                    self.cursor_pos = self._calc_cursor_pos("vox_ppm", pos[0])
                elif self._rect("vox_map_btn").collidepoint(pos):
                    self._set_active(None)
                    self._open_region_map_modal("vox")
                elif self._rect("vox_same_grabber").collidepoint(pos):
                    self._set_active(None)
                    self.copy_grabber_region_to("vox")
                elif self.vox_region is not None and self._rect("vox_map_clear").collidepoint(pos):
                    self._set_active(None)
                    self.clear_sdr_region("vox")
                elif self._rect("vox_chans").collidepoint(pos):
                    self._set_active("vox_chans")
                    self.cursor_pos = self._calc_cursor_pos("vox_chans", pos[0])
                elif self._rect("vox_preset_common").collidepoint(pos):
                    self.fields["vox_chans"] = config_loader.DEFAULT_VOX_CHANS
                    self._set_active(None)
                elif self._rect("vox_preset_low").collidepoint(pos):
                    self.fields["vox_chans"] = "7,11,14,18,22,26,28,32,36"
                    self._set_active(None)
                elif self._rect("vox_preset_mid").collidepoint(pos):
                    self.fields["vox_chans"] = "38,42,46,50,54,58,62,66"
                    self._set_active(None)
                elif self._rect("vox_preset_high").collidepoint(pos):
                    self.fields["vox_chans"] = "68,72,76,80,84,88,92,96"
                    self._set_active(None)
                else:
                    self._set_active(None)

        elif self.step == 10:
            if self._rect("boot_cb").collidepoint(pos):
                self.autostart_boot = not self.autostart_boot
            elif self._rect("firewall_copy").collidepoint(pos):
                fw = config_loader.generate_windows_firewall_commands(self.existing)
                copied = copy_to_clipboard(fw["ps_oneliner"])
                self.firewall_toast = "Copied to clipboard!" if copied else "Copy failed (script saved)"
            elif self._rect("firewall_apply").collidepoint(pos):
                config_loader.launch_firewall_script()
                self.firewall_toast = "Launched enable_firewall.bat!"

    def _sync_ports_for_procs(self):
        """Adjusts the ports list when process_count changes, deriving ports from channels."""
        _, clean_chans, _ = config_loader.parse_channels_with_locks(self.fields.get("grabber_chans", ""))
        suggested = config_loader.generate_default_ports(clean_chans, self.process_count)
        if getattr(self, "custom_ports_edited", False):
            raw_ports = [p.strip() for p in self.fields.get("grabber_ports", "").split(",") if p.strip().isdigit()]
            valid_ports = [int(p) for p in raw_ports if 1024 <= int(p) <= 65535]
            if len(valid_ports) == self.process_count:
                return
            elif len(valid_ports) < self.process_count:
                for s in suggested:
                    if s not in valid_ports:
                        valid_ports.append(s)
                    if len(valid_ports) == self.process_count:
                        break
            else:
                valid_ports = valid_ports[:self.process_count]
            self.fields["grabber_ports"] = ", ".join(str(p) for p in valid_ports)
        else:
            self.fields["grabber_ports"] = ", ".join(str(p) for p in suggested)

    def _regenerate_auto_ports(self):
        """Forces regeneration of default ports for the current process_count and channels."""
        self.custom_ports_edited = False
        _, clean_chans, _ = config_loader.parse_channels_with_locks(self.fields.get("grabber_chans", ""))
        ports = config_loader.generate_default_ports(clean_chans, self.process_count)
        self.fields["grabber_ports"] = ", ".join(str(p) for p in ports)

    def _apply_scan_results_payload(self, data: Dict[str, Any]):
        """Applies a scan results dict (from apexbos_scan_results.json or scanner object) to wizard fields."""
        active_ch = sorted(int(c) for c in (data.get("active_channels") or []))
        if active_ch:
            locked_set = {int(c) for c in (data.get("locked_channels") or [])} & set(active_ch)
            for ch_k, info in (data.get("channel_details") or {}).items():
                try:
                    if int(info.get("crc_5s", 0) or 0) > 0:
                        ch_num = int(info.get("channel", ch_k))
                        if ch_num in active_ch:
                            locked_set.add(ch_num)
                except (ValueError, TypeError):
                    pass
            locked_ch = sorted(locked_set)
            chans_tokens = [f"{c}." if c in locked_set else str(c) for c in active_ch]
            chans_tokens_str = ", ".join(chans_tokens)

            rec_ppm = int(data.get("recommended_ppm", 0) or 0)
            rec_gain_val = data.get("recommended_gain")
            if rec_gain_val is None:
                ch_dets = data.get("channel_details") or {}
                peak_rssi = max((float(r.get("avg_rssi", -20.0)) for r in ch_dets.values()), default=-20.0)
                rec_gain = 16.6 if peak_rssi > -6.0 else (20.7 if peak_rssi > -12.0 else 22.9)
            else:
                rec_gain = float(rec_gain_val)

            self.scan_active_channels = active_ch
            self.scan_locked_channels = locked_ch
            self.scan_recommended_ppm = rec_ppm
            self.scan_recommended_gain = rec_gain

            # Offer scan results as default configuration for the Grabber
            self.fields["grabber_chans"] = chans_tokens_str
            self.fields["sdr_ppm"] = str(rec_ppm)
            self.fields["sdr_gain"] = f"{rec_gain:.1f}"
            self.process_count = max(1, min(len(active_ch), self.max_allowed_procs))
            self.custom_ports_edited = False
            self._sync_ports_for_procs()
            locked_desc = f"{len(locked_ch)} locked" if locked_ch else "0 locked"
            self.scan_summary = f"Detected {len(active_ch)} channels ({chans_tokens_str}, {locked_desc}), PPM {rec_ppm:+d}, Gain {rec_gain:.1f} dB (applied)."
            self.status_msg = f"Scan complete: Applied {len(active_ch)} channels ({len(locked_ch)} locked) and PPM {rec_ppm:+d} to Grabber."
        else:
            self.scan_active_channels = []
            self.scan_locked_channels = []
            self.scan_summary = "Scan complete: No active channels detected (kept existing config)."
            self.status_msg = "Scan complete: No channels detected. Verify antenna/SDR."

    def _trigger_channel_scan(self, force_terminal: bool = False):
        """
        Launches ApexBOSScanner in its own native terminal window so the operator sees live
        Phase 0/1/2 progress and interactive controls, then automatically imports the discovered
        channels, locks, PPM, and gain into the Setup Wizard once the scan finishes.
        """
        if getattr(self, "scanning", False):
            return
        self.scanning = True
        self.scan_progress = "Launching scanner terminal..."
        self.scan_summary = ""
        self.scan_active_channels = []
        self.scan_locked_channels = []

        sdr_dev = self.device_index
        ppm_raw = self.fields.get("sdr_ppm", "0").strip()
        base_ppm = int(ppm_raw) if ppm_raw.lstrip("-").isdigit() else 0
        gain_raw = self.fields.get("sdr_gain", "auto").strip()
        gain_val = float(gain_raw) if gain_raw.replace('.', '', 1).isdigit() else 20.7
        bias_tee = bool((self.existing or {}).get("grabber", {}).get("bias_tee", 1))
        use_mock_scan = ("--mock" in sys.argv or os.environ.get("APEXBOS_MOCK_SCAN") == "1")

        s_ch = int(_arg_value("--start-ch") or 97)
        e_ch = int(_arg_value("--end-ch") or 176)
        dwell_arg = _arg_value("--dwell") or _arg_value("-d")
        dwell_val = float(dwell_arg) if dwell_arg else 10.0
        inband_arg = _arg_value("--inband-duration")
        inband_val = float(inband_arg) if inband_arg else 10.0
        opt_arg = _arg_value("--opt-duration")
        opt_val = float(opt_arg) if opt_arg else 5.0

        is_headless_mock = (
            use_mock_scan
            and not force_terminal
            and os.environ.get("SDL_VIDEODRIVER", "").lower() == "dummy"
        )

        if is_headless_mock:
            def _mock_worker():
                try:
                    import ApexBOSScanner

                    def _prog_cb(msg):
                        self.scan_progress = msg

                    scanner = ApexBOSScanner.ApexBOSChannelScanner(
                        start_ch=s_ch,
                        end_ch=e_ch,
                        base_ppm=base_ppm,
                        gain=gain_val,
                        device_idx=sdr_dev,
                        bias_tee=bias_tee,
                        probe_duration_sec=dwell_val,
                        inband_duration=inband_val,
                        opt_duration_sec=opt_val,
                        use_mock=True,
                        verbose=True,
                        progress_cb=_prog_cb,
                    )
                    scanner.run()

                    sorted_ch = sorted(scanner.active_channels) if scanner.active_channels else []
                    locked_set = set(getattr(scanner, "crc_verified_channels", set())) & set(sorted_ch)
                    for ch, info in scanner.scan_results.items():
                        if info.get("crc_5s", 0) > 0:
                            locked_set.add(ch)
                    peak_rssi = max((r["avg_rssi"] for r in scanner.scan_results.values()), default=-20.0)
                    rec_gain = 16.6 if peak_rssi > -6.0 else (20.7 if peak_rssi > -12.0 else 22.9)
                    self._apply_scan_results_payload({
                        "active_channels": sorted_ch,
                        "locked_channels": sorted(locked_set),
                        "recommended_ppm": scanner.recommended_ppm,
                        "recommended_gain": rec_gain,
                        "channel_details": {str(k): v for k, v in scanner.scan_results.items()},
                    })
                except Exception as e:
                    self.scan_summary = f"Scan failed: {e}"
                    self.status_msg = f"Scan error: {str(e)[:80]}"
                finally:
                    self.scanning = False

            threading.Thread(target=_mock_worker, daemon=True).start()
            return

        # Interactive GUI mode: launch ApexBOSScanner.py in its own native terminal window
        scan_out_dir = tempfile.mkdtemp(prefix="apexbos_wiz_scan_")
        results_json_path = os.path.join(scan_out_dir, "apexbos_scan_results.json")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        scanner_script = os.path.join(script_dir, "ApexBOSScanner.py")

        args: List[str] = [
            "--dwell", f"{dwell_val:.1f}",
            "--start-ch", str(s_ch),
            "--end-ch", str(e_ch),
            "--inband-duration", f"{inband_val:.1f}",
            "--opt-dwell", f"{opt_val:.1f}",
            "--ppm", str(base_ppm),
            "--output-dir", scan_out_dir,
            "--no-update-prompt",
        ]
        if gain_raw and gain_raw.lower() != "auto" and gain_raw.replace(".", "", 1).isdigit():
            args.extend(["--gain", gain_raw])
        if sdr_dev:
            args.extend(["--device", str(sdr_dev)])
        if bias_tee:
            args.append("--bias-tee")
        if use_mock_scan:
            args.append("--mock")

        title = f"ApexBOS Initial 220 MHz Scan (Dwell {dwell_val:.1f}s | PPM {base_ppm} | Bias-T {'ON' if bias_tee else 'OFF'})"
        try:
            import ApexBOSLauncher
            marker = ApexBOSLauncher.get_stop_marker_path("scanner")
            ApexBOSLauncher._clear_stop_marker(marker)
            proc = ApexBOSLauncher.spawn_in_new_terminal(
                title,
                scanner_script,
                args,
                cwd=script_dir,
                keep_open="on_error",
                stop_marker=marker,
            )
        except Exception as e:
            proc = None
            self.scanning = False
            self.scan_summary = f"Scan failed: {e}"
            self.status_msg = f"Failed to launch scanner terminal: {str(e)[:80]}"
            return

        if proc is None:
            self.scanning = False
            self.scan_summary = "Scan failed: could not open scanner terminal."
            self.status_msg = "Failed to launch scanner terminal window."
            return

        self._scan_proc = proc
        self.scan_progress = "Scanner running in terminal window... (waiting for results)"
        self.status_msg = "Initial scan opened in a new terminal window. Results will apply automatically when finished."

        def _watch_terminal_scan():
            try:
                import install_utils
            except Exception:
                install_utils = None

            start_t = time.time()
            last_proc_check = 0.0
            seen_running = False
            try:
                while self.scanning:
                    if os.path.exists(results_json_path):
                        time.sleep(0.15)
                        try:
                            with open(results_json_path, "r", encoding="utf-8") as f:
                                data = json.load(f)
                            if isinstance(data, dict) and "active_channels" in data:
                                self._apply_scan_results_payload(data)
                                return
                        except Exception:
                            pass

                    now = time.time()
                    if (now - last_proc_check) >= 1.5:
                        last_proc_check = now
                        scanner_alive = False
                        if install_utils is not None:
                            try:
                                for pr in install_utils.list_apexbos_processes(include_launcher=False):
                                    cmd_low = str(pr.get("cmd") or "").lower()
                                    exe_low = str(pr.get("name") or "").lower()
                                    if exe_low in ("cmd.exe", "wt.exe", "bash", "sh", "zsh", "osascript"):
                                        continue
                                    if "apexbosscanner.py" in cmd_low:
                                        scanner_alive = True
                                        break
                            except Exception:
                                if proc is not None and proc.poll() is None:
                                    scanner_alive = True
                        elif proc is not None and proc.poll() is None:
                            scanner_alive = True

                        if scanner_alive:
                            seen_running = True
                        elif seen_running or (now - start_t > 15.0):
                            if os.path.exists(results_json_path):
                                try:
                                    with open(results_json_path, "r", encoding="utf-8") as f:
                                        data = json.load(f)
                                    if isinstance(data, dict) and "active_channels" in data:
                                        self._apply_scan_results_payload(data)
                                        return
                                except Exception:
                                    pass
                            self.scan_summary = "Scanner exited without results (kept existing config)."
                            self.status_msg = "Scanner closed without results. Check terminal window or retry."
                            return

                    time.sleep(0.4)
            except Exception as e:
                self.scan_summary = f"Scan watcher error: {e}"
                self.status_msg = f"Scan error: {str(e)[:80]}"
            finally:
                self.scanning = False
                self._scan_proc = None

        threading.Thread(target=_watch_terminal_scan, daemon=True).start()

    def _trigger_ssh_banc_deploy(self):
        """Packages Banc + whitelist and deploys to the cloud Linux VM via SCP/SSH."""
        host = self.fields["ssh_host"].strip().strip("[]")
        user = self.fields["ssh_user"].strip()
        if not host or not user:
            self.status_msg = "Enter both the VM Host/IP and SSH Username."
            return
        ssh_port = int(self.fields["ssh_port"]) if self.fields["ssh_port"].strip().isdigit() else 22
        banc_port = int(self.fields["ssh_banc_port"]) if self.fields["ssh_banc_port"].strip().isdigit() else 23009
        ssh_key = self.fields["ssh_key"].strip()

        if len(self.fields["auth_secret"]) < config_loader.MIN_AUTH_SECRET_LEN:
            self.fields["auth_secret"] = self.ex_auth or config_loader.generate_auth_secret()
        if not config_loader.is_valid_encryption_key(self.fields["enc_key"]):
            self.fields["enc_key"] = self.ex_key or config_loader.generate_encryption_key()
            self.key_mode = "generate"

        self.ssh_deploying = True
        self.ssh_deploy_ok = False
        self.ssh_deploy_attempted = True
        self.ssh_deploy_error = None
        self.status_msg = ""
        self.ssh_deploy_log = [f"Starting Cloud Banc deployment to {user}@{host}:{banc_port}..."]

        def _worker():
            deployed_idents = self.local_identities if self.local_identities else collect_local_identities(host, [self.node_identity])
            ok, msg = deploy_banc_via_ssh(
                host=host,
                ssh_user=user,
                ssh_port=ssh_port,
                ssh_key=ssh_key,
                banc_port=banc_port,
                auth_secret=self.fields["auth_secret"],
                encryption_key=self.fields["enc_key"],
                identities=deployed_idents,
                progress_cb=lambda m: self.ssh_deploy_log.append(m),
            )
            self.ssh_deploy_log.append(msg)
            self.ssh_deploy_ok = ok
            self.ssh_deploying = False
            self.fields["banc_host"] = config_loader.format_endpoint(host, banc_port)
            self.banc_ip_version = config_loader.detect_ip_version(host)
            if ok:
                self.ssh_deploy_error = None
                self.status_msg = ""
            else:
                self.ssh_deploy_error = msg
                self.status_msg = f"Deployment error: {msg[:100]}"

        threading.Thread(target=_worker, daemon=True).start()

    def _trigger_dependency_install(self, targets: Optional[List[Tuple[str, str, str]]] = None):
        """Spawns background installation thread for required or optional packages."""
        pkgs = list(targets) if targets is not None else list(self.missing_deps)
        if not pkgs:
            return
        self.installing = True
        self.install_log.append("Starting automated package installation via pip...")

        def _worker():
            total = len(pkgs)
            for idx, (pkg, _, _) in enumerate(pkgs):
                self.install_log.append(f"Downloading & installing {pkg}...")
                install_package_stream(pkg, output_callback=lambda l: self.install_log.append(l[-80:]))
                self.install_progress = (idx + 1) / float(total)
            self.missing_deps = check_missing_dependencies()
            self.missing_optional_deps = check_missing_optional_dependencies()
            self.installing = False
            self.install_log.append("Dependency installation completed.")

        th = threading.Thread(target=_worker, daemon=True)
        th.start()

    # ----- drawing helpers -------------------------------------------------------
    def _draw_field(self, name: str, masked: bool = False, placeholder: str = ""):
        import pygame
        r = self._rect(name)
        editable = self._field_editable(name)
        active = (self.active_field == name)
        pygame.draw.rect(self.screen, (24, 32, 45) if editable else (18, 24, 33), r, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_ACCENT if active else COLOR_BORDER, r, 2 if active else 1, border_radius=4)

        text = self.fields[name]
        shown = ("*" * len(text)) if (masked and not self.show_secret) else text
        max_w = r.w - 20

        if not shown and not active and placeholder:
            lbl = self.font_body.render(placeholder, True, COLOR_TEXT_DIM)
            self.screen.blit(lbl, (r.x + 10, r.y + 9))
            return

        scroll = self.field_scroll.get(name, 0)
        scroll = max(0, min(len(shown), scroll))

        if active:
            pos = max(0, min(len(shown), self.cursor_pos))
            if pos < scroll:
                scroll = pos
            while scroll < pos and self.font_body.size(shown[scroll:pos])[0] > max_w - 15:
                scroll += 1
            while scroll > 0 and self.font_body.size(shown[scroll:])[0] < max_w - 25:
                scroll = max(0, scroll - 1)
        else:
            if self.font_body.size(shown)[0] <= max_w:
                scroll = 0

        self.field_scroll[name] = scroll

        visible_slice = shown[scroll:]
        while visible_slice and self.font_body.size(visible_slice)[0] > max_w:
            visible_slice = visible_slice[:-1]

        if active and getattr(self, "select_all_active", False) and visible_slice:
            sel_w = min(max_w, self.font_body.size(visible_slice)[0] + 4)
            sel_r = pygame.Rect(r.x + 8, r.y + 6, sel_w, r.h - 12)
            pygame.draw.rect(self.screen, (35, 75, 125), sel_r, border_radius=2)

        lbl = self.font_body.render(visible_slice, True, COLOR_TEXT if editable else COLOR_TEXT_DIM)
        self.screen.blit(lbl, (r.x + 10, r.y + 9))

        # Render vertical blinking cursor bar
        if active and (int(time.time() * 2) % 2 == 0):
            pos = max(0, min(len(shown), self.cursor_pos))
            cursor_in_slice = pos - scroll
            if 0 <= cursor_in_slice <= len(visible_slice):
                cx = r.x + 10 + self.font_body.size(visible_slice[:cursor_in_slice])[0]
                pygame.draw.line(self.screen, COLOR_ACCENT, (cx, r.y + 7), (cx, r.y + r.h - 8), 2)

    def _draw_button(self, name: str, text: str, color=COLOR_BORDER, text_color=COLOR_TEXT):
        import pygame
        r = self._rect(name)
        pygame.draw.rect(self.screen, color, r, border_radius=4)
        lbl = self.font_sm.render(text, True, text_color)
        self.screen.blit(lbl, lbl.get_rect(center=r.center))

    def _draw_radio(self, name: str, selected: bool, text: str):
        import pygame
        r = self._rect(name)
        pygame.draw.circle(self.screen, COLOR_ACCENT if selected else COLOR_BORDER, (r.x + 12, r.centery), 7, 0 if selected else 2)
        lbl = self.font_body.render(text, True, COLOR_TEXT)
        self.screen.blit(lbl, (r.x + 32, r.y + 6))

    def _draw_wrapped_text(
        self,
        text: str,
        x: int,
        y: int,
        max_width: int,
        color,
        font=None,
        line_spacing: int = 18,
        max_lines: int = 4,
    ) -> int:
        """Renders multiline or word-wrapped text within max_width, returning the ending y position."""
        if font is None:
            font = self.font_sm
        lines = []
        for raw_line in str(text).splitlines():
            words = raw_line.split(" ")
            current_line = ""
            for word in words:
                test_line = f"{current_line} {word}".strip() if current_line else word
                if font.size(test_line)[0] <= max_width:
                    current_line = test_line
                else:
                    if current_line:
                        lines.append(current_line)
                    while font.size(word)[0] > max_width and len(word) > 10:
                        lines.append(word[: max_width // 8])
                        word = word[max_width // 8 :]
                    current_line = word
            if current_line:
                lines.append(current_line)

        if max_lines and len(lines) > max_lines:
            lines = lines[:max_lines]
            if not lines[-1].endswith("..."):
                lines[-1] = lines[-1][: max(1, len(lines[-1]) - 3)] + "..."

        curr_y = y
        for l in lines:
            rendered = font.render(l, True, color)
            self.screen.blit(rendered, (x, curr_y))
            curr_y += line_spacing
        return curr_y

    def _draw(self):
        import pygame
        self.screen.fill(COLOR_BG)

        # Header Bar
        pygame.draw.rect(self.screen, COLOR_CARD, (0, 0, self.width, 60))
        pygame.draw.line(self.screen, COLOR_BORDER, (0, 60), (self.width, 60), 1)

        title = self.font_title.render("ApexBOS Setup & Deployment Wizard", True, COLOR_TEXT)
        ver_lbl = self.font_sm.render(f"Version: {VERSION}", True, COLOR_ACCENT)
        self.screen.blit(title, (25, 12))
        self.screen.blit(ver_lbl, (self.width - 150, 20))

        # Subheader Step Counter
        pygame.draw.rect(self.screen, (22, 28, 40), (0, 61, self.width, 32))
        if self.deployment_mode == "engines_viewers":
            ev_titles = {
                1: "Step 1 of 4: System Dependencies & Python Packages",
                2: "Step 2 of 4: Deployment Topology Selection",
                3: "Step 3 of 4: Packet Source & Network Connection",
                10: "Step 4 of 4: Boot Automation & Windows Firewall",
            }
            lbl_text = ev_titles.get(self.step, f"Step {self.step} of 4")
        else:
            lbl_text = STEP_TITLES[self.step]
        lbl_step = self.font_h2.render(lbl_text, True, COLOR_ACCENT)
        self.screen.blit(lbl_step, (25, 68))

        getattr(self, f"_draw_step{self.step}")()

        # Status line (suppressed during ssh_deploy to prevent collision with detailed error & instructions)
        if self.status_msg and self.remote_substep != "ssh_deploy":
            msg = self.font_sm.render(self.status_msg[:120], True, COLOR_RED)
            self.screen.blit(msg, (35, self.height - 92))

        # Bottom Bar & Navigation Buttons
        pygame.draw.rect(self.screen, COLOR_CARD, (0, self.height - 70, self.width, 70))
        pygame.draw.line(self.screen, COLOR_BORDER, (0, self.height - 70), (self.width, self.height - 70), 1)

        btn_next = self._rect("next")
        next_txt = "Finish" if (self.step == self.total_steps or (self.deployment_mode == "engines_viewers" and self.step == 10)) else "Next Step >"
        pygame.draw.rect(self.screen, COLOR_ACCENT, btn_next, border_radius=4)
        lbl_next = self.font_h2.render(next_txt, True, (10, 10, 10))
        self.screen.blit(lbl_next, lbl_next.get_rect(center=btn_next.center))

        if self.step > 1:
            btn_back = self._rect("back")
            pygame.draw.rect(self.screen, COLOR_BORDER, btn_back, border_radius=4)
            lbl_back = self.font_body.render("< Back", True, COLOR_TEXT)
            self.screen.blit(lbl_back, lbl_back.get_rect(center=btn_back.center))

        if self.region_map_modal is not None:
            self.region_map_modal.draw(self.screen)

    def _draw_step1(self):
        import pygame
        txt = self.font_body.render("Checking required & recommended runtime packages for your platform:", True, COLOR_TEXT)
        self.screen.blit(txt, (35, 108))

        y = 136
        for pkg_name, import_name, desc in DEPENDENCIES:
            card_r = pygame.Rect(35, y, 790, 41)
            pygame.draw.rect(self.screen, COLOR_CARD, card_r, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_BORDER, card_r, 1, border_radius=4)

            p_lbl = self.font_h2.render(pkg_name, True, COLOR_TEXT)
            d_lbl = self.font_sm.render(desc, True, COLOR_TEXT_DIM)
            self.screen.blit(p_lbl, (50, y + 4))
            self.screen.blit(d_lbl, (50, y + 23))

            is_missing = any(pkg_name == m[0] for m in self.missing_deps)
            status_txt = "MISSING" if is_missing else "INSTALLED"
            color = COLOR_RED if is_missing else COLOR_GREEN
            st_lbl = self.font_h2.render(status_txt, True, color)
            self.screen.blit(st_lbl, (card_r.right - 120, y + 12))
            y += 46

        opt_hdr = self.font_sm.render("Recommended Optional Package (for smooth ApexBOSVox speaker voice output):", True, COLOR_ACCENT)
        self.screen.blit(opt_hdr, (35, max(416, y + 2)))
        opt_y = max(435, y + 20)
        for pkg_name, import_name, desc in OPTIONAL_RECOMMENDED_DEPS:
            card_r = pygame.Rect(35, opt_y, 790, 44)
            pygame.draw.rect(self.screen, COLOR_CARD, card_r, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_BORDER, card_r, 1, border_radius=4)

            p_lbl = self.font_h2.render(f"{pkg_name}  [RECOMMENDED]", True, COLOR_ACCENT)
            d_lbl = self.font_sm.render(desc, True, COLOR_TEXT_DIM)
            self.screen.blit(p_lbl, (50, opt_y + 5))
            self.screen.blit(d_lbl, (50, opt_y + 24))

            is_opt_missing = any(pkg_name == m[0] for m in self.missing_optional_deps)
            status_txt = "RECOMMENDED" if is_opt_missing else "INSTALLED"
            color = COLOR_YELLOW if is_opt_missing else COLOR_GREEN
            st_lbl = self.font_h2.render(status_txt, True, color)
            self.screen.blit(st_lbl, (card_r.right - 135, opt_y + 13))
            opt_y += 50

        if self.missing_deps:
            btn_r = self._rect("install")
            pygame.draw.rect(self.screen, COLOR_GREEN if not self.installing else COLOR_BORDER, btn_r, border_radius=4)
            btn_lbl = self.font_h2.render("Install Missing Packages" if not self.installing else "Installing...", True, (10, 10, 10))
            self.screen.blit(btn_lbl, btn_lbl.get_rect(center=btn_r.center))

        if self.missing_optional_deps:
            btn_opt = self._rect("install_opt")
            pygame.draw.rect(self.screen, COLOR_ACCENT if not self.installing else COLOR_BORDER, btn_opt, border_radius=4)
            opt_txt = "Install Recommended (sounddevice)" if not self.installing else "Installing..."
            opt_lbl = self.font_h2.render(opt_txt, True, (10, 10, 10))
            self.screen.blit(opt_lbl, opt_lbl.get_rect(center=btn_opt.center))

        if self.install_log:
            last_line = self.install_log[-1]
            log_lbl = self.font_sm.render(last_line[:85], True, COLOR_ACCENT)
            self.screen.blit(log_lbl, (35, 536))

    def _draw_step2(self):
        import pygame
        txt = self.font_body.render("Choose how you want to deploy and network the ApexBOS modules:", True, COLOR_TEXT)
        self.screen.blit(txt, (35, 105))

        r1 = self._rect("card_local")
        sel1 = (self.deployment_mode == "local")
        pygame.draw.rect(self.screen, (28, 36, 50) if sel1 else COLOR_CARD, r1, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_ACCENT if sel1 else COLOR_BORDER, r1, 2 if sel1 else 1, border_radius=6)

        c1 = self.font_h2.render("Option 1: Local Network Only (No Banc)", True, COLOR_ACCENT if sel1 else COLOR_TEXT)
        d1 = self.font_body.render("Pure local IPv4 operation with local RTL-SDR radio, Grabber, Flux and Engine over UDP multicast.", True, COLOR_TEXT_DIM)
        d2 = self.font_sm.render("Banc cloud syncing, remote layouts, and remote Foamer Chat are disabled.", True, COLOR_TEXT_DIM)
        self.screen.blit(c1, (55, 138))
        self.screen.blit(d1, (55, 166))
        self.screen.blit(d2, (55, 188))

        r2 = self._rect("card_cloud")
        sel2 = (self.deployment_mode == "cloud")
        pygame.draw.rect(self.screen, (28, 36, 50) if sel2 else COLOR_CARD, r2, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_ACCENT if sel2 else COLOR_BORDER, r2, 2 if sel2 else 1, border_radius=6)

        c2 = self.font_h2.render("Option 2: With Cloud Support (ApexBOSBanc Present) [Recommended for Full Nodes]", True, COLOR_ACCENT if sel2 else COLOR_TEXT)
        d3 = self.font_body.render("Runs local radio Grabber & Flux, and connects to Banc for layout synchronization and multi-user chat.", True, COLOR_TEXT_DIM)
        d4 = self.font_sm.render("Supports running Banc locally on IPv4 or in the cloud with automatic IPv4/IPv6 detection.", True, COLOR_TEXT_DIM)
        self.screen.blit(c2, (55, 242))
        self.screen.blit(d3, (55, 270))
        self.screen.blit(d4, (55, 292))

        r3 = self._rect("card_client")
        sel3 = (self.deployment_mode == "engines_viewers")
        pygame.draw.rect(self.screen, (28, 36, 50) if sel3 else COLOR_CARD, r3, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_ACCENT if sel3 else COLOR_BORDER, r3, 2 if sel3 else 1, border_radius=6)

        c3 = self.font_h2.render("Option 3: Engines & Viewers Only (Display Workstation / Client)", True, COLOR_ACCENT if sel3 else COLOR_TEXT)
        d5 = self.font_body.render("Deploys Dispatcher Engines and Railroad Viewers without a local radio receiver or Grabber processes.", True, COLOR_TEXT_DIM)
        d6 = self.font_sm.render("Receives packets remotely from a Network Flux Relay (UDP multicast) or Banc Cloud Server (TCP).", True, COLOR_TEXT_DIM)
        self.screen.blit(c3, (55, 346))
        self.screen.blit(d5, (55, 374))
        self.screen.blit(d6, (55, 396))

    def _draw_step3_engines_viewers(self):
        import pygame
        txt = self.font_body.render("Select the source of packets for Dispatcher Engines and Railroad Viewers:", True, COLOR_TEXT)
        self.screen.blit(txt, (35, 112))

        self._draw_radio("src_flux", self.packet_source == "flux", "1) Network Flux Relay (UDP Multicast)")
        self._draw_radio("src_banc", self.packet_source == "banc", "2) ApexBOSBanc Cloud Server (TCP)")

        if self.packet_source == "flux":
            self.screen.blit(self.font_h2.render("Flux Multicast Group:", True, COLOR_TEXT), (50, 218))
            self.screen.blit(self.font_h2.render("Flux Multicast Port:", True, COLOR_TEXT), (430, 218))
            self._draw_field("flux_mcast_group", placeholder="e.g. 239.1.1.1")
            self._draw_field("flux_mcast_port", placeholder="e.g. 23003")

            hint = self.font_sm.render("Local Engines subscribe to this multicast stream to receive raw packet telemetry from your network Flux.", True, COLOR_TEXT_DIM)
            self.screen.blit(hint, (50, 285))

            card = pygame.Rect(50, 320, 760, 150)
            pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
            pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)

            self.screen.blit(self.font_h2.render("Network Multicast Reception Architecture:", True, COLOR_ACCENT), (65, 332))
            self.screen.blit(self.font_sm.render("• No local RTL-SDR radio hardware or Grabber processes are executed on this workstation.", True, COLOR_TEXT), (65, 360))
            self.screen.blit(self.font_sm.render("• Local Engines join the configured multicast group to ingest live packet bursts from the LAN.", True, COLOR_TEXT), (65, 382))
            self.screen.blit(self.font_sm.render("• Railroad Viewers connect to local Engines over dedicated local ports (5007..5037, 5008..5038).", True, COLOR_TEXT_DIM), (65, 404))
            self.screen.blit(self.font_sm.render("• Windows Firewall multicast routing rules will be generated automatically in Step 4.", True, COLOR_GREEN), (65, 426))

        else: # banc
            self.screen.blit(self.font_h2.render("ApexBOSBanc Host / IP and Port:", True, COLOR_TEXT), (50, 208))
            self._draw_field("banc_host", placeholder="e.g. 192.168.1.10:23009 or [2600:1f18::1]:23009")

            badge_color = COLOR_GREEN if self.banc_ip_version == "ipv6" else COLOR_ACCENT
            b_lbl = self.font_h2.render(f"Detected: {self.banc_ip_version.upper()} Network", True, badge_color)
            self.screen.blit(b_lbl, (550, 238))

            self.screen.blit(self.font_h2.render("Authentication Secret (auth_secret):", True, COLOR_TEXT), (50, 276))
            self._draw_field("auth_secret", masked=True, placeholder="Banc authentication secret (min 8 characters)")
            self._draw_button("auth_show", "Hide" if self.show_secret else "Show")
            self._draw_button("auth_gen", "Generate random", COLOR_BTN_HOVER)

            self.screen.blit(self.font_h2.render("Fernet Encryption Key (encryption_key):", True, COLOR_TEXT), (50, 344))
            self._draw_field("enc_key", placeholder="Paste 44-character Fernet key from Banc (or click Paste)")
            self._draw_button("key_paste", "📋 Paste", COLOR_BTN_HOVER)
            self._draw_button("key_regen", "New Key", COLOR_BTN_HOVER)

            card = pygame.Rect(50, 405, 760, 74)
            pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
            pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)
            self.screen.blit(self.font_h2.render("Banc Whitelist Configuration:", True, COLOR_ACCENT), (65, 412))
            self.screen.blit(self.font_sm.render("Ensure this client workstation identity is listed in whitelist.txt on the Banc server:", True, COLOR_TEXT), (65, 433))
            id_txt = ", ".join(self.local_identities[:4]) if self.local_identities else self.node_identity
            self.screen.blit(self.font_body.render(f"Identity: {id_txt}", True, COLOR_GREEN), (65, 452))
            self._draw_sec605_warning_box(50, 484, 760, 58, compact=True)

    def _draw_sec605_warning_box(self, x: int, y: int, w: int, h: int, compact: bool = False):
        """Renders the 47 U.S.C. Sec. 605 Red & Yellow legal warning card during Banc setup."""
        import pygame
        box = pygame.Rect(x, y, w, h)
        pygame.draw.rect(self.screen, (42, 12, 14), box, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_RED, box, 2, border_radius=6)
        hdr_h = 20 if compact else 24
        pygame.draw.rect(self.screen, (175, 24, 24), (x, y, w, hdr_h), border_radius=4)
        title = "LEGAL WARNING: 47 U.S.C. \u00a7 605 - UNAUTHORIZED PUBLICATION OR USE OF COMMUNICATIONS"
        t_font = self.font_sm if compact else self.font_h2
        t_surf = t_font.render(title, True, COLOR_YELLOW)
        self.screen.blit(t_surf, (x + 10, y + (3 if compact else 4)))
        if compact:
            msg = (
                "Unauthorized interception, divulgence, publication, or use of non-public communications "
                "violates federal law (47 U.S.C. \u00a7 605). Operate Banc in compliance with applicable law."
            )
            self._draw_wrapped_text(msg, x + 10, y + hdr_h + 4, w - 20, COLOR_YELLOW, line_spacing=14, max_lines=2)
        else:
            msg = (
                "Under 47 U.S.C. \u00a7 605, unauthorized interception, receipt, divulgence, publication, or use "
                "of non-public communications for your own or another's benefit is prohibited by federal law "
                "and carries civil and criminal penalties. Ensure your ApexBOSBanc deployment complies with law."
            )
            self._draw_wrapped_text(msg, x + 12, y + hdr_h + 7, w - 24, COLOR_YELLOW, line_spacing=16, max_lines=4)

    def _draw_step3(self):
        import pygame
        if self.deployment_mode == "engines_viewers":
            self._draw_step3_engines_viewers()
            return

        if self.deployment_mode == "local":
            txt = self.font_body.render("Local Network Only mode is selected. Banc is disabled.", True, COLOR_TEXT)
            self.screen.blit(txt, (35, 120))
            return

        if self.remote_substep == "vm_prereq":
            h1 = self.font_h2.render("Setup Cloud Banc from Scratch - Cloud Linux VM Prerequisites", True, COLOR_ACCENT)
            self.screen.blit(h1, (35, 115))
            box = pygame.Rect(35, 150, 790, 285)
            pygame.draw.rect(self.screen, COLOR_CARD, box, border_radius=6)
            pygame.draw.rect(self.screen, COLOR_BORDER, box, 1, border_radius=6)
            lines = [
                ("Before deploying ApexBOSBanc, ensure you have a cloud Linux VM running:", COLOR_TEXT),
                ("  1. Provision a Linux VM in AWS (EC2), Microsoft Azure, or Google Cloud (GCE).", COLOR_TEXT_DIM),
                ("  2. Ensure SSH access is enabled (port 22) and Python 3 is installed on the VM.", COLOR_TEXT_DIM),
                ("  3. Open inbound TCP ports in your cloud Security Group / Firewall:", COLOR_TEXT_DIM),
                ("       - SSH (default 22) for automated upload & startup", COLOR_TEXT_DIM),
                ("       - Banc Data Port (default 23009) and optional UI Port (23010)", COLOR_TEXT_DIM),
                ("  4. Have your SSH username (e.g. ubuntu, ec2-user, azureuser) and SSH key/agent ready.", COLOR_TEXT_DIM),
                ("", COLOR_TEXT),
                ("Once your Linux VM is running and reachable via SSH, click 'Next Step >' to deploy.", COLOR_GREEN),
            ]
            ly = 166
            for text_line, col in lines:
                self.screen.blit(self.font_body.render(text_line, True, col), (55, ly))
                ly += 27
            self._draw_sec605_warning_box(35, 444, 790, 96, compact=False)
            return

        if self.remote_substep == "ssh_deploy":
            h1 = self.font_h2.render("Deploy & Start Cloud Banc on Linux VM (via SCP + SSH)", True, COLOR_ACCENT)
            self.screen.blit(h1, (35, 105))

            self.screen.blit(self.font_sm.render("VM Host / IP:", True, COLOR_TEXT), (50, 127))
            self.screen.blit(self.font_sm.render("SSH Port:", True, COLOR_TEXT), (490, 127))
            self.screen.blit(self.font_sm.render("Banc Port:", True, COLOR_TEXT), (620, 127))
            self._draw_field("ssh_host", placeholder="e.g. 54.12.34.56 or [2600:1f18::1]")
            self._draw_field("ssh_port", placeholder="22")
            self._draw_field("ssh_banc_port", placeholder="23009")

            self.screen.blit(self.font_sm.render("SSH Username:", True, COLOR_TEXT), (50, 194))
            self.screen.blit(self.font_sm.render("SSH Key Path (optional .pem / id_rsa):", True, COLOR_TEXT), (360, 194))
            self._draw_field("ssh_user", placeholder="ubuntu / ec2-user / root")
            self._draw_field("ssh_key", placeholder="Leave blank for default SSH key / agent")

            btn_col = COLOR_GREEN if self.ssh_deploy_ok else (COLOR_BORDER if self.ssh_deploying else COLOR_ACCENT)
            btn_txt = "Deployed & Running" if self.ssh_deploy_ok else ("Deploying..." if self.ssh_deploying else "Deploy & Start Cloud Banc")
            self._draw_button("ssh_deploy_btn", btn_txt, btn_col, (10, 10, 10) if not self.ssh_deploying else COLOR_TEXT)

            if not self.ssh_deploy_ok and self.ssh_deploy_attempted and not self.ssh_deploying:
                self._draw_button("ssh_proceed_btn", "Proceed Anyway >", (200, 110, 40), (255, 255, 255))
            elif not self.ssh_deploy_ok and not self.ssh_deploying:
                info = self.font_sm.render("Packages ApexBOSBanc + whitelist.txt, SCPs to ~/, unzips & starts.", True, COLOR_TEXT_DIM)
                self.screen.blit(info, (335, 270))
            elif self.ssh_deploy_ok:
                info = self.font_sm.render("Deployment successful! Click 'Next Step >' to continue.", True, COLOR_GREEN)
                self.screen.blit(info, (335, 270))

            log_box = pygame.Rect(50, 305, 760, 130)
            pygame.draw.rect(self.screen, (10, 14, 20), log_box, border_radius=4)
            pygame.draw.rect(self.screen, COLOR_BORDER, log_box, 1, border_radius=4)
            ly = 313
            for line in self.ssh_deploy_log[-6:]:
                col = COLOR_GREEN if ("deployed & started" in line.lower() or "[+]" in line) else (
                    COLOR_RED if ("failed" in line.lower() or "error" in line.lower() or "[!]" in line) else COLOR_TEXT_DIM
                )
                self.screen.blit(self.font_sm.render(line[:100], True, col), (60, ly))
                ly += 19

            if not self.ssh_deploy_ok and self.ssh_deploy_attempted and not self.ssh_deploying:
                err_text = self.ssh_deploy_error or "Deployment failed."
                ey = self._draw_wrapped_text(f"Error: {err_text}", 50, 444, 760, COLOR_RED, line_spacing=17, max_lines=3)
                instruction = "Deployment encountered an error. Click 'Proceed Anyway >' or 'Next Step >' to finish setup."
                self._draw_wrapped_text(instruction, 50, ey + 4, 760, (255, 190, 80), line_spacing=17, max_lines=2)
            else:
                self._draw_sec605_warning_box(50, 444, 760, 96, compact=False)
            return

        txt = self.font_body.render("Select where ApexBOSBanc is hosted and how you want to configure it:", True, COLOR_TEXT)
        self.screen.blit(txt, (35, 112))

        self._draw_radio("loc_local", self.banc_location == "local", "Local Banc (Runs locally on IPv4: 127.0.0.1:23009)")
        self._draw_radio("loc_remote", self.banc_location == "remote", "Remote Cloud Banc (Hosted on a remote cloud server)")

        if self.banc_location == "remote":
            self._draw_radio("remote_existing", self.remote_banc_mode == "existing", "1) Already have Banc installed (enter host, port, secret & key)")
            self._draw_radio("remote_scratch", self.remote_banc_mode == "scratch", "2) Setup Cloud Banc from scratch (deploy via SSH to AWS/Azure/GCP VM)")

            if self.remote_banc_mode == "existing":
                p_lbl = self.font_h2.render("Remote Cloud Host / IP and Port:", True, COLOR_TEXT)
                self.screen.blit(p_lbl, (75, 302))
                self._draw_field("banc_host")

                badge_color = COLOR_GREEN if self.banc_ip_version == "ipv6" else COLOR_ACCENT
                b_lbl = self.font_h2.render(f"Detected: {self.banc_ip_version.upper()} Network", True, badge_color)
                self.screen.blit(b_lbl, (595, 338))

                hint = self.font_sm.render("Accepts IPv4 (e.g. 192.168.1.10:23009), IPv6 (e.g. [2600:1f18::1]:23009), or hostnames.", True, COLOR_TEXT_DIM)
                self.screen.blit(hint, (75, 378))
            else:
                hint = self.font_sm.render("Click 'Next Step >' to review Linux VM requirements and deploy ApexBOSBanc via SCP/SSH.", True, COLOR_ACCENT)
                self.screen.blit(hint, (75, 310))

        self._draw_sec605_warning_box(35, 412, 790, 120, compact=False)

    def _draw_step4(self):
        if self.deployment_mode == "local":
            t1 = self.font_body.render("Local Network Only mode: Banc is not used.", True, COLOR_TEXT)
            t2 = self.font_sm.render("A unique authentication secret and encryption key are generated automatically and stored in config.json.", True, COLOR_TEXT_DIM)
            self.screen.blit(t1, (35, 120))
            self.screen.blit(t2, (35, 145))
            return

        l1 = self.font_h2.render("Authentication secret (auth_secret) - shared by every node using this Banc:", True, COLOR_TEXT)
        self.screen.blit(l1, (50, 112))
        self._draw_field("auth_secret", masked=True, placeholder="Type a secret (min 8 characters) or press Generate")
        self._draw_button("auth_show", "Hide" if self.show_secret else "Show")
        self._draw_button("auth_gen", "Generate random", COLOR_BTN_HOVER)

        l2 = self.font_h2.render("Encryption key (encryption_key):", True, COLOR_TEXT)
        self.screen.blit(l2, (50, 205))
        self._draw_radio("key_gen", self.key_mode == "generate", "Generate a NEW key (setting up a new Banc deployment)")
        self._draw_radio("key_exist", self.key_mode == "existing", "Use an EXISTING key (joining an existing Banc / keep current)")
        self._draw_field("enc_key", placeholder="Paste the existing 44-character key (Ctrl+V)")
        self._draw_button("key_paste", "📋 Paste", COLOR_BTN_HOVER)
        if self.key_mode == "generate":
            self._draw_button("key_regen", "New key", COLOR_BTN_HOVER)

        n1 = self.font_sm.render("The secret and key are written only to your local config.json - they are never part of the distribution ZIP.", True, COLOR_TEXT_DIM)
        n2 = self.font_sm.render("Copy the same secret + key to every Flux / Engine / Viewer / Creator node that connects to this Banc.", True, COLOR_TEXT_DIM)
        self.screen.blit(n1, (50, 365))
        self.screen.blit(n2, (50, 385))

        if self.banc_location == "remote" and self.remote_banc_mode == "existing":
            import pygame
            wbox = pygame.Rect(50, 415, 765, 110)
            pygame.draw.rect(self.screen, COLOR_CARD, wbox, border_radius=5)
            pygame.draw.rect(self.screen, COLOR_ACCENT, wbox, 1, border_radius=5)
            self.screen.blit(self.font_h2.render("Reminder: Whitelist Applications on Remote Banc", True, COLOR_ACCENT), (65, 425))
            self.screen.blit(self.font_sm.render("Add your local node identities to whitelist.txt on the remote Banc for Flux, Engine, Viewer & Creator:", True, COLOR_TEXT), (65, 450))
            id_txt = ", ".join(self.local_identities[:4]) if self.local_identities else "(computing local identities...)"
            self.screen.blit(self.font_body.render(f"Identities: {id_txt}", True, COLOR_GREEN), (65, 475))

    def _draw_step5(self):
        import pygame
        # 1. Channels
        lbl_ch = self.font_h2.render("Radio Channels (--chans):", True, COLOR_TEXT)
        self.screen.blit(lbl_ch, (50, 108))

        # Initial Scan button
        btn_scan_col = COLOR_BORDER if self.scanning else COLOR_ACCENT
        btn_scan_txt = "Scanning... (10s Dwell)" if self.scanning else "🔍 Initial Scan (10s Dwell)"
        self._draw_button("scan_channels", btn_scan_txt, btn_scan_col, COLOR_TEXT_DIM if self.scanning else (10, 10, 10))

        tip_ch = self.font_sm.render(
            "Comma-separated numbers or ranges. Append '.' or 'l' to lock a channel (e.g. 101, 102., 107l).",
            True, COLOR_TEXT_DIM
        )
        self.screen.blit(tip_ch, (50, 131))
        self._draw_field("grabber_chans", placeholder="e.g. 101, 102., 107l, 111-120")

        # Live channel stats / Scan progress
        if getattr(self, "scanning", False):
            scan_txt = self.font_sm.render(f"Scanning 220 MHz band... {self.scan_progress[:75]}", True, COLOR_GREEN)
            self.screen.blit(scan_txt, (50, 194))
        elif getattr(self, "scan_summary", ""):
            has_found = bool(getattr(self, "scan_active_channels", []))
            scan_col = COLOR_GREEN if has_found else (255, 190, 80)
            prefix = "✓" if has_found else "!"
            scan_txt = self.font_sm.render(f"{prefix} {self.scan_summary[:90]}", True, scan_col)
            self.screen.blit(scan_txt, (50, 194))
        else:
            chans_input = self.fields.get("grabber_chans", "").strip()
            if chans_input:
                raw_ch, clean_chans, locked_chans = config_loader.parse_channels_with_locks(chans_input)
                locked_text = f"Locked ({len(locked_chans)}): {', '.join(str(c) for c in sorted(list(locked_chans)))}" if locked_chans else "No locked channels"
                stats_txt = self.font_sm.render(
                    f"Total Channels: {len(clean_chans)}  |  {locked_text}",
                    True, COLOR_ACCENT
                )
            else:
                stats_txt = self.font_sm.render("No channels specified. Enter channel numbers.", True, COLOR_ERR)
            self.screen.blit(stats_txt, (50, 194))

        # 2. Worker Processes
        cpu_str = f"CPU threads: {self.cpu_threads or 'unknown'}"
        lbl_pr = self.font_h2.render(
            f"Grabber Worker Processes:  ({cpu_str}, max allowed: {self.max_allowed_procs})",
            True, COLOR_TEXT
        )
        self.screen.blit(lbl_pr, (50, 225))

        self._draw_button("procs_minus", "-", COLOR_BTN_HOVER)
        pygame.draw.rect(self.screen, (24, 32, 45), self._rect("procs_val"), border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, self._rect("procs_val"), 1, border_radius=4)
        pv = self.font_h2.render(str(self.process_count), True, COLOR_ACCENT)
        self.screen.blit(pv, pv.get_rect(center=self._rect("procs_val").center))
        self._draw_button("procs_plus", "+", COLOR_BTN_HOVER)

        # Presets
        presets = [
            ("proc_preset_1", 1, "1 Proc"),
            ("proc_preset_2", 2, "2 Procs"),
            ("proc_preset_4", 4, "4 Procs"),
            ("proc_preset_max", self.max_allowed_procs, f"Max ({self.max_allowed_procs})"),
        ]
        for r_name, p_val, label in presets:
            sel = (self.process_count == p_val)
            self._draw_button(r_name, label, COLOR_ACCENT if sel else COLOR_CARD, (10, 10, 10) if sel else COLOR_TEXT)

        # 3. Ports
        lbl_po = self.font_h2.render(
            f"Network Ports per Process (--procs; {self.process_count} required):",
            True, COLOR_TEXT
        )
        self.screen.blit(lbl_po, (50, 298))
        self._draw_field("grabber_ports", placeholder="e.g. 18071, 18072")
        self._draw_button("ports_auto", "Auto Ports", COLOR_BTN_HOVER)

        # 4. Architecture & Runtime balancing info card
        card = pygame.Rect(50, 375, 760, 180)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=4)

        t_card = self.font_h2.render("Architecture & Runtime Channel Balancing:", True, COLOR_ACCENT)
        self.screen.blit(t_card, (65, 387))

        note1 = self.font_sm.render(
            "• Grabber automatically re-arranges channels across worker processes at runtime based on spectrum.",
            True, COLOR_TEXT
        )
        self.screen.blit(note1, (65, 410))
        note2 = self.font_sm.render(
            "• Locked channels (marked with '.' or 'l') will remain fixed to their designated worker process.",
            True, COLOR_TEXT
        )
        self.screen.blit(note2, (65, 428))
        note3 = self.font_sm.render(
            "• Each process broadcasts on its assigned network port for Flux and Engine to receive (18000 + channel).",
            True, COLOR_TEXT_DIM
        )
        self.screen.blit(note3, (65, 446))

        # Show ports preview
        ports_raw = [p.strip() for p in self.fields.get("grabber_ports", "").split(",") if p.strip()]
        y_proc = 472
        if len(ports_raw) <= 4:
            items = list(enumerate(ports_raw))
        else:
            items = list(enumerate(ports_raw[:3])) + [(-1, "..."), (len(ports_raw) - 1, ports_raw[-1])]

        for idx, p in items:
            if idx == -1:
                p_text = "... additional worker processes ..."
                color = COLOR_TEXT_DIM
            else:
                p_text = f"Worker #{idx}: ZMQ PUB tcp://127.0.0.1:{p}  (Flux source endpoint)"
                color = COLOR_TEXT
            r_txt = self.font_sm.render(p_text, True, color)
            self.screen.blit(r_txt, (75, y_proc))
            y_proc += 18

    def _draw_step6(self):
        import pygame
        if self.sdr_env is None:
            self.sdr_env = config_loader.detect_sdr_environment(self.sdr.get("rtlsdr_dll_dir"))
        env = self.sdr_env

        l1 = self.font_h2.render("PTC Grabber Device Index:", True, COLOR_TEXT)
        self.screen.blit(l1, (50, 112))
        self._draw_button("dev_minus", "-", COLOR_BTN_HOVER)
        pygame.draw.rect(self.screen, (24, 32, 45), self._rect("dev_val"), border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, self._rect("dev_val"), 1, border_radius=4)
        dv = self.font_h2.render(str(self.device_index), True, COLOR_ACCENT)
        self.screen.blit(dv, dv.get_rect(center=self._rect("dev_val").center))
        self._draw_button("dev_plus", "+", COLOR_BTN_HOVER)

        l_gain = self.font_h2.render("Tuner Gain (dB or 'auto'):", True, COLOR_TEXT)
        self.screen.blit(l_gain, (260, 112))
        self._draw_field("sdr_gain", placeholder="e.g. auto, 42.0")

        l_ppm = self.font_h2.render("Freq Correction (PPM):", True, COLOR_TEXT)
        self.screen.blit(l_ppm, (530, 112))
        self._draw_field("sdr_ppm", placeholder="e.g. 0")

        # RTL-SDR Access Mode selector
        l_mode = self.font_h2.render("SDR Access Mode (--sdr-mode):", True, COLOR_TEXT)
        self.screen.blit(l_mode, (50, 182))
        modes = [
            ("sdr_mode_auto", "auto", "Auto"),
            ("sdr_mode_pipe", "pipe", "Pipe"),
            ("sdr_mode_tcp", "tcp", "RTL-TCP"),
            ("sdr_mode_rtlsdr", "rtlsdr", "RTLSDR"),
            ("sdr_mode_rsptcp", "rsptcp", "RSP-TCP"),
            ("sdr_mode_soapy", "soapy", "SoapySDR"),
            ("sdr_mode_stdin", "stdin", "Stdin"),
        ]
        cur_mode = getattr(self, "sdr_mode", "auto")
        for btn_key, mode_val, mode_label in modes:
            is_sel = (cur_mode == mode_val)
            bg = COLOR_ACCENT if is_sel else COLOR_CARD
            fg = (10, 10, 10) if is_sel else COLOR_TEXT
            self._draw_button(btn_key, mode_label, bg, fg)

        if cur_mode in ("tcp", "rsptcp"):
            l_thost = self.font_body.render("RSP-TCP Host / IP:" if cur_mode == "rsptcp" else "RTL-TCP Host / IP:", True, COLOR_TEXT)
            self.screen.blit(l_thost, (50, 252))
            self._draw_field("rtl_tcp_host", placeholder="e.g. 127.0.0.1")
            l_tport = self.font_body.render("Port:", True, COLOR_TEXT)
            self.screen.blit(l_tport, (520, 252))
            self._draw_field("rtl_tcp_port", placeholder="1234")
            card_y = 286
            card_h = 80
            path_lbl_y = 372
        else:
            card_y = 246
            card_h = 96
            path_lbl_y = 348

        card = pygame.Rect(35, card_y, 790, card_h)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=4)
        py_ok_lbl = (
            f"OK ({env['auto_rtlsdr_dll_dir']})" if (env.get("pyrtlsdr_ok") and env.get("auto_rtlsdr_dll_dir"))
            else ("OK" if env.get("pyrtlsdr_ok") else None)
        )
        rsp_soapy_parts = []
        if env.get("rsp_tcp_bin"):
            rsp_soapy_parts.append(f"rsp_tcp: {env['rsp_tcp_bin']}")
        elif env.get("sdrplay_api_ok"):
            rsp_soapy_parts.append("SDRplay API OK")
        if env.get("soapysdr_ok"):
            rsp_soapy_parts.append("SoapySDR OK")
        elif env.get("soapysdr_lib_dir"):
            rsp_soapy_parts.append("SoapySDR lib (Py ABI mismatch)")
        rsp_soapy_val = " | ".join(rsp_soapy_parts) if rsp_soapy_parts else None
        rows = [
            ("rtl_sdr  (pipe mode)", env.get("rtl_sdr_on_path")),
            ("rtl_tcp  (TCP mode)", env.get("rtl_tcp_on_path")),
            ("pyrtlsdr (direct)", py_ok_lbl),
            ("SDRplay / SoapySDR", rsp_soapy_val),
        ]
        row_y = card_y + 5
        row_spacing = 18 if cur_mode in ("tcp", "rsptcp") else 22
        for name, found in rows:
            n_lbl = self.font_sm.render(name, True, COLOR_TEXT)
            s_txt = str(found)[:72] if found else "not auto-detected"
            s_lbl = self.font_sm.render(s_txt, True, COLOR_GREEN if found else COLOR_TEXT_DIM)
            self.screen.blit(n_lbl, (50, row_y))
            self.screen.blit(s_lbl, (230, row_y))
            row_y += row_spacing

        l2_txt = (
            "Path to rtl_tcp / rtl_sdr / rsp_tcp, or rtlsdr.dll folder (Zadig installs WinUSB only):"
            if sys.platform == "win32"
            else "Path to rtl_tcp / rtl_sdr / rsp_tcp executable, or librtlsdr library folder:"
        )
        l2 = self.font_sm.render(l2_txt, True, COLOR_TEXT)
        self.screen.blit(l2, (50, path_lbl_y))
        self._draw_field("sdr_path", placeholder="(optional) path ...")

        y = path_lbl_y + 60
        if self.fields["sdr_path"].strip() and self.sdr.get("error"):
            e = self.font_sm.render(str(self.sdr["error"])[:110], True, COLOR_RED)
            self.screen.blit(e, (50, y))
            y += 20
        else:
            for k, label in (("rtl_tcp_bin", "rtl_tcp"), ("rtl_sdr_bin", "rtl_sdr"), ("rsp_tcp_bin", "rsp_tcp"), ("rtlsdr_dll_dir", "DLL folder")):
                if self.sdr.get(k):
                    t = self.font_sm.render(f"{label}: {self.sdr[k]}"[:110], True, COLOR_GREEN)
                    self.screen.blit(t, (50, y))
                    y += 18
        gain_disp = self.fields.get("sdr_gain", "auto")
        ppm_disp = self.fields.get("sdr_ppm", "0")
        if cur_mode in ("tcp", "rsptcp"):
            thost_disp = self.fields.get("rtl_tcp_host", "127.0.0.1").strip() or "127.0.0.1"
            tport_disp = self.fields.get("rtl_tcp_port", "1234").strip() or "1234"
            mode_desc = f"mode = {cur_mode} ({thost_disp}:{tport_disp})"
        else:
            mode_desc = f"mode = {cur_mode}"
        mode_lbl = self.font_h2.render(f"Grabber will use: {mode_desc}, dev = {self.device_index}, gain = {gain_disp}, ppm = {ppm_disp}", True, COLOR_ACCENT)
        self.screen.blit(mode_lbl, (50, max(y + 4, 465)))

        # Optional privacy-blurred RF Area picker for Grabber SDR
        self._draw_button("grabber_map_btn", "Set RF Area (Map)...", COLOR_BTN_HOVER)
        g_sum, g_set = self._format_region_summary(self.grabber_region, "RF Area: Auto (optional — click Map to set)")
        if g_set:
            self._draw_button("grabber_map_clear", "Clear", (110, 48, 48))
            sum_x = 324
        else:
            sum_x = 248
        self.screen.blit(self.font_sm.render(g_sum, True, COLOR_GREEN if g_set else COLOR_TEXT_DIM), (sum_x, 511))

    def _draw_step7(self):
        import pygame
        intro = self.font_body.render("Configure optional 900 MHz ATCS (ApexBOSLatch) demodulator on a dedicated SDR:", True, COLOR_TEXT)
        self.screen.blit(intro, (35, 98))

        # Include / Exclude Checkbox
        box_r = pygame.Rect(45, 132, 20, 20)
        pygame.draw.rect(self.screen, (24, 32, 45), box_r, border_radius=3)
        pygame.draw.rect(self.screen, COLOR_ACCENT if self.latch_enabled else COLOR_BORDER, box_r, 1, border_radius=3)
        if self.latch_enabled:
            pygame.draw.rect(self.screen, COLOR_ACCENT, (box_r.x + 3, box_r.y + 3, 14, 14), border_radius=2)
        cb_lbl = self.font_h2.render(
            "Include ApexBOSLatch (900 MHz ATCS) on Launcher" if self.latch_enabled else "Exclude ApexBOSLatch (ATCS disabled — hidden from Launcher)",
            True, COLOR_GREEN if self.latch_enabled else COLOR_TEXT_DIM,
        )
        self.screen.blit(cb_lbl, (76, 132))

        if not self.latch_enabled:
            note = self.font_body.render("Unchecked: ApexBOSLatch will be excluded. Click Next Step to continue.", True, COLOR_TEXT_DIM)
            self.screen.blit(note, (50, 195))
            return

        l_dev = self.font_h2.render("ATCS Device Index:", True, COLOR_TEXT)
        self.screen.blit(l_dev, (50, 172))
        self._draw_button("atcs_dev_minus", "-", COLOR_BTN_HOVER)
        pygame.draw.rect(self.screen, (24, 32, 45), self._rect("atcs_dev_val"), border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, self._rect("atcs_dev_val"), 1, border_radius=4)
        adv = self.font_h2.render(str(self.atcs_device_index), True, COLOR_ACCENT)
        self.screen.blit(adv, adv.get_rect(center=self._rect("atcs_dev_val").center))
        self._draw_button("atcs_dev_plus", "+", COLOR_BTN_HOVER)

        l_lgain = self.font_h2.render("Tuner Gain (dB or 'auto'):", True, COLOR_TEXT)
        self.screen.blit(l_lgain, (260, 172))
        self._draw_field("latch_gain", placeholder="e.g. auto, 28.0")

        l_lppm = self.font_h2.render("Freq Correction (PPM):", True, COLOR_TEXT)
        self.screen.blit(l_lppm, (530, 172))
        self._draw_field("latch_ppm", placeholder="e.g. 0")

        l_ch = self.font_h2.render("ATCS Channels to Monitor (BCP1-BCP6, MCP1-MCP6, or 1-6 / 11-16):", True, COLOR_TEXT)
        self.screen.blit(l_ch, (50, 244))
        self._draw_field("latch_chans", placeholder="e.g. BCP1,BCP2,BCP3,BCP4,BCP5,BCP6")
        self._draw_button("latch_preset_bcp", "Preset: BCP 1-6 (935 MHz)", COLOR_BTN_HOVER)
        self._draw_button("latch_preset_mcp", "Preset: MCP 1-6 (896 MHz)", COLOR_BTN_HOVER)

        # Optional privacy-blurred RF Area picker for Latch SDR
        l_reg_hdr = self.font_sm.render("Optional RF Area (Privacy-Blurred for Banc):", True, COLOR_TEXT_DIM)
        self.screen.blit(l_reg_hdr, (50, 352))
        self._draw_button("latch_map_btn", "Set RF Area (Map)...", COLOR_BTN_HOVER)
        self._draw_button("latch_same_grabber", "Same as Grabber", COLOR_BTN_HOVER if self.grabber_region else COLOR_CARD, COLOR_TEXT if self.grabber_region else COLOR_TEXT_DIM)
        l_sum, l_set = self._format_region_summary(self.latch_region, "RF Area: Auto (inherits Grabber / PTC)")
        if l_set:
            self._draw_button("latch_map_clear", "Clear", (110, 48, 48))
            l_sum_x = 472
        else:
            l_sum_x = 402
        self.screen.blit(self.font_sm.render(l_sum, True, COLOR_GREEN if l_set else COLOR_TEXT_DIM), (l_sum_x, 381))

        card = pygame.Rect(45, 418, 760, 124)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)
        info_lines = [
            "Pre-FCC 900 MHz ATCS Channel Plan (F-1..F-6):",
            "  BCP1-BCP6 (935.8875, 935.9375, 935.9875, 936.8875, 936.9375, 936.9875 MHz)",
            "  MCP1-MCP6 (896.8875, 896.9375, 896.9875, 897.8875, 897.9375, 897.9875 MHz)",
            "Note: If both BCP & MCP are listed on an RTL-SDR, Latch automatically selects the",
            "larger frequency group (preferring MCP on a tie). ZMQ PUB :18201 | Chroma :18299/:18298.",
        ]
        for idx_l, txt_l in enumerate(info_lines):
            c_l = COLOR_ACCENT if idx_l == 0 else COLOR_TEXT_DIM
            self.screen.blit(self.font_sm.render(txt_l, True, c_l), (60, 430 + idx_l * 20))

    def _draw_step8(self):
        import pygame
        intro = self.font_body.render("Configure optional 450 MHz EOT/HOT/DPU/RLC (ApexBOSFred) demodulator on a dedicated SDR:", True, COLOR_TEXT)
        self.screen.blit(intro, (35, 98))

        # Include / Exclude Checkbox
        box_r = pygame.Rect(45, 132, 20, 20)
        pygame.draw.rect(self.screen, (24, 32, 45), box_r, border_radius=3)
        pygame.draw.rect(self.screen, COLOR_ACCENT if self.fred_enabled else COLOR_BORDER, box_r, 1, border_radius=3)
        if self.fred_enabled:
            pygame.draw.rect(self.screen, COLOR_ACCENT, (box_r.x + 3, box_r.y + 3, 14, 14), border_radius=2)
        cb_lbl = self.font_h2.render(
            "Include ApexBOSFred (450 MHz EOT/HOT/DPU/RLC) on Launcher" if self.fred_enabled else "Exclude ApexBOSFred (Fred disabled — hidden from Launcher)",
            True, COLOR_GREEN if self.fred_enabled else COLOR_TEXT_DIM,
        )
        self.screen.blit(cb_lbl, (76, 132))

        if not self.fred_enabled:
            note = self.font_body.render("Unchecked: ApexBOSFred will be excluded. Click Next Step to continue.", True, COLOR_TEXT_DIM)
            self.screen.blit(note, (50, 195))
            return

        l_dev = self.font_h2.render("Fred Device Index:", True, COLOR_TEXT)
        self.screen.blit(l_dev, (50, 172))
        self._draw_button("fred_dev_minus", "-", COLOR_BTN_HOVER)
        pygame.draw.rect(self.screen, (24, 32, 45), self._rect("fred_dev_val"), border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, self._rect("fred_dev_val"), 1, border_radius=4)
        fdv = self.font_h2.render(str(self.fred_device_index), True, COLOR_ACCENT)
        self.screen.blit(fdv, fdv.get_rect(center=self._rect("fred_dev_val").center))
        self._draw_button("fred_dev_plus", "+", COLOR_BTN_HOVER)

        l_fgain = self.font_h2.render("Tuner Gain (dB or 'auto'):", True, COLOR_TEXT)
        self.screen.blit(l_fgain, (260, 172))
        self._draw_field("fred_gain", placeholder="e.g. auto, 28.0")

        l_fppm = self.font_h2.render("Freq Correction (PPM):", True, COLOR_TEXT)
        self.screen.blit(l_fppm, (530, 172))
        self._draw_field("fred_ppm", placeholder="e.g. 0")

        l_ch = self.font_h2.render("Channels to Monitor (mnemonics or IDs: EOT, HOT, DPU1-4, RLC1-5, 1-11):", True, COLOR_TEXT)
        self.screen.blit(l_ch, (50, 244))
        self._draw_field("fred_chans", placeholder="e.g. EOT,DPU3,DPU4 or HOT,DPU1,RLC1,4,7")
        self._draw_button("fred_preset_457", "457 MHz (EOT+DPU3/4)", COLOR_BTN_HOVER)
        self._draw_button("fred_preset_452", "452 MHz (HOT+DPU+RLC)", COLOR_BTN_HOVER)
        self._draw_button("fred_preset_eot", "EOT Only", COLOR_BTN_HOVER)
        self._draw_button("fred_preset_all", "All 11 (Wideband SDR)", COLOR_BTN_HOVER)

        # Optional privacy-blurred RF Area picker for Fred SDR (10-16 mi regional EOT/HOT scoping)
        f_reg_hdr = self.font_sm.render("Optional RF Area (10-16 mi EOT/HOT Scoping for Banc):", True, COLOR_TEXT_DIM)
        self.screen.blit(f_reg_hdr, (50, 352))
        self._draw_button("fred_map_btn", "Set RF Area (Map)...", COLOR_BTN_HOVER)
        self._draw_button("fred_same_grabber", "Same as Grabber", COLOR_BTN_HOVER if self.grabber_region else COLOR_CARD, COLOR_TEXT if self.grabber_region else COLOR_TEXT_DIM)
        f_sum, f_set = self._format_region_summary(self.fred_region, "RF Area: Auto (uses Grabber / PTC WIU)")
        if f_set:
            self._draw_button("fred_map_clear", "Clear", (110, 48, 48))
            f_sum_x = 472
        else:
            f_sum_x = 402
        self.screen.blit(self.font_sm.render(f_sum, True, COLOR_GREEN if f_set else COLOR_TEXT_DIM), (f_sum_x, 381))

        card = pygame.Rect(45, 418, 760, 128)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)
        info_lines = [
            "450 MHz Railroad Telemetry Channel Plan:",
            "  457 MHz Group (25 kHz):  EOT (457.9375), DPU3 (457.9250), DPU4 (457.9500)",
            "  452 MHz Group (44 kHz):  HOT (452.9375), DPU1 (452.9250), DPU2 (452.9500),",
            "                           RLC1-5 (452.93125, .94375, .95625, .96250, .96875)",
            "Note: On an RTL-SDR, if channels span > 2 MHz, Fred selects the larger frequency",
            "group (preferring the EOT 457 MHz group on a tie). ZMQ PUB :18301 | Chroma :18399/:18398.",
        ]
        for idx_l, txt_l in enumerate(info_lines):
            c_l = COLOR_ACCENT if idx_l == 0 else COLOR_TEXT_DIM
            self.screen.blit(self.font_sm.render(txt_l, True, c_l), (60, 428 + idx_l * 19))

    def _draw_step9(self):
        import pygame
        intro = self.font_body.render("Configure optional 160 MHz AAR VHF Voice & DTMF crossing (ApexBOSVox) receiver on a dedicated SDR:", True, COLOR_TEXT)
        self.screen.blit(intro, (35, 98))

        # Include / Exclude Checkbox
        box_r = pygame.Rect(45, 132, 20, 20)
        pygame.draw.rect(self.screen, (24, 32, 45), box_r, border_radius=3)
        pygame.draw.rect(self.screen, COLOR_ACCENT if self.vox_enabled else COLOR_BORDER, box_r, 1, border_radius=3)
        if self.vox_enabled:
            pygame.draw.rect(self.screen, COLOR_ACCENT, (box_r.x + 3, box_r.y + 3, 14, 14), border_radius=2)
        cb_lbl = self.font_h2.render(
            "Include ApexBOSVox (160 MHz AAR VHF Voice & DTMF) on Launcher" if self.vox_enabled else "Exclude ApexBOSVox (Vox disabled — hidden from Launcher)",
            True, COLOR_GREEN if self.vox_enabled else COLOR_TEXT_DIM,
        )
        self.screen.blit(cb_lbl, (76, 132))

        if not self.vox_enabled:
            note = self.font_body.render("Unchecked: ApexBOSVox will be excluded. Click Next Step to continue.", True, COLOR_TEXT_DIM)
            self.screen.blit(note, (50, 195))
            return

        l_dev = self.font_h2.render("Vox Device Index:", True, COLOR_TEXT)
        self.screen.blit(l_dev, (50, 172))
        self._draw_button("vox_dev_minus", "-", COLOR_BTN_HOVER)
        pygame.draw.rect(self.screen, (24, 32, 45), self._rect("vox_dev_val"), border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, self._rect("vox_dev_val"), 1, border_radius=4)
        bdv = self.font_h2.render(str(self.vox_device_index), True, COLOR_ACCENT)
        self.screen.blit(bdv, bdv.get_rect(center=self._rect("vox_dev_val").center))
        self._draw_button("vox_dev_plus", "+", COLOR_BTN_HOVER)

        l_bgain = self.font_h2.render("Tuner Gain (dB or 'auto'):", True, COLOR_TEXT)
        self.screen.blit(l_bgain, (260, 172))
        self._draw_field("vox_gain", placeholder="e.g. auto, 28.0")

        l_bppm = self.font_h2.render("Freq Correction (PPM):", True, COLOR_TEXT)
        self.screen.blit(l_bppm, (530, 172))
        self._draw_field("vox_ppm", placeholder="e.g. 0")

        l_ch = self.font_h2.render("AAR VHF Channels to Monitor (Ch 007-097, e.g. 14,22,28,36,42,50,58,66,72,84):", True, COLOR_TEXT)
        self.screen.blit(l_ch, (50, 244))
        self._draw_field("vox_chans", placeholder="e.g. 14,22,28,36,42,50,58,66,72,84")
        self._draw_button("vox_preset_common", "Common Road (10 Ch)", COLOR_BTN_HOVER)
        self._draw_button("vox_preset_low", "Low Band (07-36)", COLOR_BTN_HOVER)
        self._draw_button("vox_preset_mid", "Mid Band (38-66)", COLOR_BTN_HOVER)
        self._draw_button("vox_preset_high", "High Band (68-96)", COLOR_BTN_HOVER)

        # Optional privacy-blurred RF Area picker for Vox SDR (15-20 mi VHF scoping)
        b_reg_hdr = self.font_sm.render("Optional RF Area (15-20 mi AAR VHF Scoping for Banc):", True, COLOR_TEXT_DIM)
        self.screen.blit(b_reg_hdr, (50, 352))
        self._draw_button("vox_map_btn", "Set RF Area (Map)...", COLOR_BTN_HOVER)
        self._draw_button("vox_same_grabber", "Same as Grabber", COLOR_BTN_HOVER if self.grabber_region else COLOR_CARD, COLOR_TEXT if self.grabber_region else COLOR_TEXT_DIM)
        b_sum, b_set = self._format_region_summary(self.vox_region, "RF Area: Auto (uses Grabber / PTC WIU)")
        if b_set:
            self._draw_button("vox_map_clear", "Clear", (110, 48, 48))
            b_sum_x = 472
        else:
            b_sum_x = 402
        self.screen.blit(self.font_sm.render(b_sum, True, COLOR_GREEN if b_set else COLOR_TEXT_DIM), (b_sum_x, 381))

        card = pygame.Rect(45, 418, 760, 128)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)
        info_lines = [
            "160 MHz AAR VHF Band (Ch 007 - 097, 160.215 - 161.565 MHz, 1.35 MHz total span):",
            "  A single 1.92 MS/s RTL-SDR covers ALL 91 AAR voice channels simultaneously!",
            "  ApexBOSVox decodes AAR VHF radio voice (to speakers) and locomotive DTMF codes",
            "  (e.g. *123 / #123) and drives Crossing elements in ApexBOS Engine & Viewer.",
            "  Configure each Crossing's DTMF codes in ApexBOSCreator.",
            "  Ports: ZMQ PUB :18401 | Chroma IQ :18499 | Chroma Ctrl :18498.",
        ]
        for idx_l, txt_l in enumerate(info_lines):
            c_l = COLOR_ACCENT if idx_l == 0 else COLOR_TEXT_DIM
            self.screen.blit(self.font_sm.render(txt_l, True, c_l), (60, 428 + idx_l * 19))

    def _draw_step10(self):
        import pygame
        txt = self.font_body.render("Configure automatic startup services, firewall permissions, and shortcuts:", True, COLOR_TEXT)
        self.screen.blit(txt, (35, 105))

        # Boot Service Checkbox
        box_r = pygame.Rect(40, 138, 20, 20)
        pygame.draw.rect(self.screen, (24, 32, 45), box_r, border_radius=3)
        pygame.draw.rect(self.screen, COLOR_ACCENT if self.autostart_boot else COLOR_BORDER, box_r, 1, border_radius=3)
        if self.autostart_boot:
            pygame.draw.rect(self.screen, COLOR_ACCENT, (box_r.x + 3, box_r.y + 3, 14, 14), border_radius=2)

        lbl_boot_txt = "Automatically start ApexBOS Control Center on system boot" if self.deployment_mode == "engines_viewers" else "Automatically start Grabber and Flux on system boot"
        lbl = self.font_h2.render(lbl_boot_txt, True, COLOR_TEXT)
        self.screen.blit(lbl, (72, 138))

        os_name = "Windows Task Scheduler" if sys.platform == "win32" else ("macOS LaunchAgents" if sys.platform == "darwin" else "Linux systemd")
        sub = self.font_sm.render(f"Configures native daemon background services using {os_name}.", True, COLOR_TEXT_DIM)
        self.screen.blit(sub, (72, 162))

        # Windows Firewall & Multicast Card
        fw_card = pygame.Rect(40, 190, 780, 175)
        pygame.draw.rect(self.screen, COLOR_CARD, fw_card, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_BORDER, fw_card, 1, border_radius=6)

        fw_title = self.font_h2.render("Windows 11 Firewall & Multicast Groups (Required on Windows 11)", True, COLOR_ACCENT)
        self.screen.blit(fw_title, (55, 202))
        fw_d1 = self.font_body.render("Windows Defender blocks Grabber TCP ports and Multicast UDP by default.", True, COLOR_TEXT)
        self.screen.blit(fw_d1, (55, 226))
        fw_d2 = self.font_sm.render("enable_firewall.bat and enable_firewall.ps1 were generated in the install folder.", True, COLOR_TEXT_DIM)
        self.screen.blit(fw_d2, (55, 246))

        self._draw_button("firewall_copy", "📋 Copy PowerShell Command", COLOR_BTN_HOVER)
        self._draw_button("firewall_apply", "⚡ Apply Rules (Admin)", COLOR_BTN_HOVER)

        if getattr(self, "firewall_toast", None):
            t_msg = self.font_sm.render(self.firewall_toast, True, COLOR_GREEN)
            self.screen.blit(t_msg, (545, 280))

        p_box = pygame.Rect(55, 318, 750, 36)
        pygame.draw.rect(self.screen, (15, 20, 28), p_box, border_radius=4)
        pygame.draw.rect(self.screen, COLOR_BORDER, p_box, 1, border_radius=4)
        p_txt = self.font_sm.render(
            "New-NetFirewallRule -DisplayName 'ApexBOS Inbound UDP' -LocalPort 23003,5007 ...; route add 224.0.0.0 ...",
            True, (170, 215, 255)
        )
        self.screen.blit(p_txt, (65, 328))

        # Desktop Shortcuts & Control Center
        card = pygame.Rect(40, 378, 780, 155)
        pygame.draw.rect(self.screen, COLOR_CARD, card, border_radius=6)
        pygame.draw.rect(self.screen, COLOR_BORDER, card, 1, border_radius=6)

        sc_title = self.font_h2.render("Desktop Shortcuts & Control Center", True, COLOR_ACCENT)
        sc_d1 = self.font_body.render("The wizard will generate one-click Desktop and Application shortcuts for:", True, COLOR_TEXT)
        sc_d2 = self.font_sm.render(" - ApexBOS Control Center (ApexBOSLauncher.py) - Central Management Dashboard", True, COLOR_TEXT_DIM)
        sc_d3 = self.font_sm.render(" - Start Local Monitoring / Start Remote Monitoring / ApexBOS Creator Studio", True, COLOR_TEXT_DIM)
        self.screen.blit(sc_title, (55, 390))
        self.screen.blit(sc_d1, (55, 414))
        self.screen.blit(sc_d2, (55, 434))
        self.screen.blit(sc_d3, (55, 454))

        u = self.font_sm.render("Update:    python update.py [--zip ApexBOS-vXX.zip]   (keeps your configuration)", True, COLOR_TEXT_DIM)
        v = self.font_sm.render("Uninstall: python uninstall.py   (or the 'Uninstall' button in the Control Center)", True, COLOR_TEXT_DIM)
        self.screen.blit(u, (55, 482))
        self.screen.blit(v, (55, 502))


def _arg_value(flag: str) -> Optional[str]:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def main():
    if "--cli" in sys.argv or os.environ.get("SDL_VIDEODRIVER") == "dummy":
        dev = _arg_value("--device")
        atcs_dev = _arg_value("--atcs-device")
        fred_dev = _arg_value("--fred-device")
        vox_dev = _arg_value("--vox-device") or _arg_value("--bell-device")
        run_cli_wizard(
            auto_defaults=("--yes" in sys.argv),
            auth_secret=_arg_value("--auth-secret"),
            encryption_key=_arg_value("--encryption-key"),
            device_index=int(dev) if dev and dev.isdigit() else None,
            atcs_device_index=int(atcs_dev) if atcs_dev and atcs_dev.isdigit() else None,
            fred_device_index=int(fred_dev) if fred_dev and fred_dev.isdigit() else None,
            vox_device_index=int(vox_dev) if vox_dev and vox_dev.isdigit() else None,
            sdr_path=_arg_value("--sdr-path"),
        )
    else:
        try:
            wiz = PygameSetupWizard()
            wiz.run()
        except Exception as e:
            print(f"[!] Pygame UI failed ({e}); falling back to CLI setup wizard.", file=sys.stderr)
            run_cli_wizard()


if __name__ == "__main__":
    main()
