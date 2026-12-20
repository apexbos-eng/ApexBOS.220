"""
install_utils.py - Shared helpers for ApexBOS update.py and uninstall.py (v26.1113.01)
Copyright (c) 2026 AB. Licensed under the MIT License.

Standard-library only, so the updater/uninstaller run even when third-party packages are missing.
"""

import os
import re
import sys
import json
import hashlib
import fnmatch
import shutil
import subprocess
import threading
import urllib.parse
from typing import List, Tuple, Optional, Dict, Any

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

INSTALL_DIR = os.path.dirname(os.path.abspath(__file__))
MANIFEST_NAME = "MANIFEST.json"                 # inside the distribution zip
LOCAL_MANIFEST_NAME = ".apexbos_manifest.json"  # written into the install dir by update.py / setup
INSTALL_RECORD_NAME = "install_record.json"
GITHUB_REPO = "apexbos-eng/ApexBOS.220"
ALLOWED_GITHUB_HOSTS = (
    "github.com",
    "githubusercontent.com",
)

# Scripts whose processes belong to an ApexBOS installation.
APEXBOS_SCRIPTS = (
    "ApexBOSGrabber.py", "ApexBOSLatch.py", "ApexBOSFred.py", "ApexBOSVox.py", "ApexBOSFlux.py",
    "ApexBOS.220.py", "View_ApexBOS.220.py", "ApexBOSCreator.py", "ApexBOSBanc.py",
    "ApexBOSChroma.py", "ApexBOSSpy.py", "PackFIG.py", "ApexBOSScanner.py",
)

# Files that belong to the user: never overwritten by an update, only created if missing.
USER_OWNED_PATTERNS = (
    "config.json", "config.json.bak.*", INSTALL_RECORD_NAME, LOCAL_MANIFEST_NAME,
    "grabber_config.json", "MosFET.json", "banc.json",
    "config/special_locos.json", "config/special_locos.json.bak*", "*special_locos*.json",
    "prefs_*.json", "user_display_prefs.json",
    "layouts/*", "config/*layout*.json", "*layout*.json",
    "*.db", "*.itcvl", "frags/*", "backups/*",
)

# Shipped data files the user may have customised: replaced only if unmodified since the last install
# (3-way compare against the previous manifest); otherwise the new version is saved as '<name>.new'.
MANAGED_DATA_PATTERNS = (
    "config/*", "*rules.json", "*_rule.json", "signals_default.json", "ptc_status_parser.json", "thanks.txt",
)


def is_rule_file(rel_path: str) -> bool:
    """True if `rel_path` is a packet parser rule file (e.g. config/ctc_rules.json, config/*.rules.json)."""
    rp = rel_path.replace("\\", "/")
    base = rp.rsplit("/", 1)[-1].lower()
    return base.endswith("rules.json") or base.endswith("_rule.json") or base.endswith(".rule.json")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def matches_any(rel_path: str, patterns) -> bool:
    rp = rel_path.replace("\\", "/")
    base = rp.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(rp, p) or ("/" not in p and fnmatch.fnmatch(base, p) and "/" not in rp) for p in patterns)


def is_user_owned(rel_path: str) -> bool:
    return matches_any(rel_path, USER_OWNED_PATTERNS)


def is_managed_data(rel_path: str) -> bool:
    return matches_any(rel_path, MANAGED_DATA_PATTERNS)


def parse_version(ver: Any) -> Tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", str(ver or "")))


def read_version_text(text: str) -> Optional[str]:
    m = re.search(r"""VERSION\s*=\s*["']([^"']+)["']""", text)
    return m.group(1) if m else None


def installed_version(install_dir: str = INSTALL_DIR) -> Optional[str]:
    p = os.path.join(install_dir, "version.py")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return read_version_text(f.read())
    except OSError:
        return None


def load_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, data: Any):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def is_dev_checkout(install_dir: str = INSTALL_DIR) -> bool:
    """A git working copy (developer checkout) must never be purged by the uninstaller."""
    return os.path.exists(os.path.join(install_dir, ".git"))


def looks_like_install(install_dir: str = INSTALL_DIR) -> bool:
    return all(os.path.isfile(os.path.join(install_dir, n)) for n in ("ApexBOSLauncher.py", "version.py"))


# ---------------------------------------------------------------------------
# Running-process detection / termination (no third-party dependencies)
# ---------------------------------------------------------------------------

def _protected_pids() -> set:
    pids = {os.getpid()}
    try:
        pids.add(os.getppid())
    except Exception:
        pass
    return pids


def _scan_linux_proc_rows(scripts_low: Tuple[str, ...], protected: set) -> Optional[List[Tuple[int, str, str]]]:
    """Reads matching Python processes directly from Linux /proc without spawning a `ps` subprocess."""
    if not sys.platform.startswith("linux") or not os.path.isdir("/proc"):
        return None
    rows: List[Tuple[int, str, str]] = []
    try:
        with os.scandir("/proc") as it:
            for entry in it:
                pid_str = entry.name
                if not pid_str.isdigit():
                    continue
                pid = int(pid_str)
                if pid in protected:
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as cf:
                        raw_cmd = cf.read(8192)
                except OSError:
                    continue
                if not raw_cmd:
                    continue
                cmd = " ".join(p.decode("utf-8", "replace") for p in raw_cmd.split(b"\x00") if p).strip()
                if not cmd:
                    continue
                low = cmd.lower()
                if "python" not in low or not any(s in low for s in scripts_low):
                    continue
                comm = ""
                try:
                    with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as nf:
                        comm = nf.read(128).strip()
                except OSError:
                    pass
                rows.append((pid, comm, cmd))
        return rows
    except OSError:
        return None


def list_apexbos_processes(include_launcher: bool = False) -> List[Dict[str, Any]]:
    """Lists running ApexBOS application processes: [{'pid': int, 'name': str, 'cmd': str}, ...] (self/parent excluded)."""
    scripts = list(APEXBOS_SCRIPTS) + (["ApexBOSLauncher.py"] if include_launcher else [])
    scripts_low = tuple(s.lower() for s in scripts)
    protected = _protected_pids()
    found: List[Dict[str, Any]] = []
    rows: List[Tuple[int, str, str]] = []

    try:
        if sys.platform == "win32":
            ps = ("Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%'\" | Where-Object { $_.CommandLine } | "
                  "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
            kw: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "universal_newlines": True,
                "timeout": 30,
            }
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kw["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                kw["creationflags"] = 0x08000000
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                **kw
            ).stdout.strip()
            if out:
                data = json.loads(out)
                if isinstance(data, dict):
                    data = [data]
                rows = [(int(d["ProcessId"]), str(d.get("Name") or ""), str(d["CommandLine"])) for d in data]
        else:
            proc_rows = _scan_linux_proc_rows(scripts_low, protected)
            if proc_rows is not None:
                rows = proc_rows
            else:
                out = subprocess.run(
                    ["ps", "-eo", "pid=,comm=,args="],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    timeout=30,
                ).stdout
                for line in out.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split(None, 2)
                    if len(parts) >= 3 and parts[0].isdigit():
                        rows.append((int(parts[0]), parts[1], parts[2]))
    except Exception:
        return []

    for pid, name, cmd in rows:
        if pid in protected:
            continue
        low = cmd.lower()
        if "python" not in low:
            continue
        if any(s in low for s in scripts_low):
            found.append({"pid": pid, "name": name, "cmd": cmd})
    return found


def stop_processes(procs: List[Dict[str, Any]]) -> List[int]:
    """Terminates the given processes (and their children). Returns the PIDs that were signalled."""
    stopped = []
    for p in procs:
        pid = p["pid"]
        try:
            if sys.platform == "win32":
                tk_kw: Dict[str, Any] = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "timeout": 30,
                }
                if hasattr(subprocess, "CREATE_NO_WINDOW"):
                    tk_kw["creationflags"] = subprocess.CREATE_NO_WINDOW
                else:
                    tk_kw["creationflags"] = 0x08000000
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    **tk_kw
                )
            else:
                import signal
                os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except Exception:
            pass
    return stopped


def known_shortcut_paths() -> List[str]:
    """Locations where setup_wizard.create_desktop_shortcuts() may have written shortcuts."""
    home = os.path.expanduser("~")
    paths: List[str] = []
    if sys.platform == "win32":
        desktop_dirs = [
            os.path.join(os.environ.get("USERPROFILE", home), "Desktop"),
            os.path.join(os.environ.get("USERPROFILE", home), "OneDrive", "Desktop"),
        ]
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=10,
            ).stdout.strip()
            if out:
                desktop_dirs.insert(0, out)
        except Exception:
            pass
        seen = set()
        for d in desktop_dirs:
            norm_d = os.path.normcase(os.path.abspath(d))
            if norm_d not in seen:
                seen.add(norm_d)
                paths.append(os.path.join(d, "ApexBOS Control Center.lnk"))
        return paths
    if sys.platform == "darwin":
        return [os.path.join(home, "Desktop", "ApexBOS Control Center.command")]
    desktop_dirs = [os.path.join(home, "Desktop")]
    try:
        out = subprocess.run(
            ["xdg-user-dir", "DESKTOP"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=5,
        ).stdout.strip()
        if out and out not in desktop_dirs:
            desktop_dirs.insert(0, out)
    except Exception:
        pass
    for d in desktop_dirs:
        paths.append(os.path.join(d, "ApexBOS.desktop"))
    paths.append(os.path.join(home, ".local", "share", "applications", "ApexBOS.desktop"))
    return paths


def shortcut_points_to(path: str, install_dir: str = INSTALL_DIR) -> bool:
    """True if the shortcut at `path` launches this installation (so we never delete another install's shortcut)."""
    if not os.path.isfile(path):
        return False
    targets = {
        os.path.normcase(os.path.abspath(install_dir)),
        os.path.normcase(os.path.realpath(install_dir)),
    }
    try:
        if path.lower().endswith(".lnk"):
            ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
                  "Write-Output ($s.TargetPath+'|'+$s.WorkingDirectory+'|'+$s.Arguments)" % path.replace("'", "''"))
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=30,
            ).stdout
            norm_out = os.path.normcase(out)
            return any(t in norm_out for t in targets)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            norm_txt = os.path.normcase(f.read())
            return any(t in norm_txt for t in targets)
    except Exception:
        return False


def confirm(prompt: str, default: bool = False, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        ans = input(prompt + suffix).strip().lower()
    except EOFError:
        return default
    if not ans:
        return default
    return ans in ("y", "yes")


def launch_launcher_detached(install_dir: str = INSTALL_DIR):
    """Restarts the Control Center after an update/cancel."""
    script = os.path.join(install_dir, "ApexBOSLauncher.py")
    if not os.path.isfile(script):
        return
    kwargs: Dict[str, Any] = {
        "cwd": install_dir,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        # Avoid DETACHED_PROCESS (0x08) which breaks subsequent console and GUI allocations;
        # CREATE_NEW_PROCESS_GROUP (0x200) allows clean, independent process execution.
        kwargs["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, script], **kwargs)
    except Exception as exc:
        print(f"[!] Could not restart the Control Center: {exc}")


# ---------------------------------------------------------------------------
# GitHub release discovery & verified ZIP download (stdlib-only, Python 3.6+)
# ---------------------------------------------------------------------------

def is_allowed_github_url(url: str) -> bool:
    """True only if `url` is HTTPS and hosted on GitHub / GitHub CDN domains."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == base or host.endswith("." + base) for base in ALLOWED_GITHUB_HOSTS)


def _build_github_opener():
    import urllib.request

    class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            from urllib.parse import urljoin
            resolved = urljoin(req.full_url, newurl)
            if not is_allowed_github_url(resolved):
                raise ValueError(f"Blocked unsafe redirect outside GitHub: {resolved}")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(_RestrictedRedirectHandler())


def _github_headers() -> Dict[str, str]:
    ver = installed_version() or "dev"
    return {
        "User-Agent": f"ApexBOS-Updater/{ver}",
        "Accept": "application/octet-stream, application/json, */*",
    }


def _extract_release_tag_from_url(url: str) -> Optional[str]:
    from urllib.parse import urlparse, unquote
    parsed = urlparse(str(url or ""))
    m = re.search(r"/releases/tag/([^/?#]+)$", parsed.path)
    if not m:
        return None
    return unquote(m.group(1)).strip()


def check_latest_github_release(
    current_version: Optional[str] = None,
    repo: str = GITHUB_REPO,
    timeout: float = 4.0,
    verify_asset: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    One-shot check against GitHub `releases/latest` (no REST API rate-limit quota).
    Returns None if unreachable/offline or tag/asset is unavailable; otherwise returns:
      {'repo', 'tag', 'zip_name', 'zip_url', 'sha256_url', 'current_version', 'is_newer'}
    """
    import urllib.request

    cur_v = current_version if current_version is not None else (installed_version() or "")
    latest_url = f"https://github.com/{repo}/releases/latest"
    if not is_allowed_github_url(latest_url):
        return None

    try:
        opener = _build_github_opener()
        headers = _github_headers()
    except Exception:
        return None
    try:
        req = urllib.request.Request(latest_url, headers=headers, method="HEAD")
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
    except Exception:
        # Some proxies/servers reject HEAD on /releases/latest; retry cleanly with GET
        try:
            req = urllib.request.Request(latest_url, headers=headers, method="GET")
            with opener.open(req, timeout=timeout) as resp:
                final_url = resp.geturl()
        except Exception:
            return None

    tag = _extract_release_tag_from_url(final_url)
    if not tag:
        return None

    zip_name = f"ApexBOS-{tag}.zip"
    zip_url = f"https://github.com/{repo}/releases/download/{tag}/{zip_name}"
    sha256_url = f"{zip_url}.sha256"

    if verify_asset:
        try:
            head_req = urllib.request.Request(zip_url, headers=headers, method="HEAD")
            with opener.open(head_req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) >= 400:
                    return None
        except Exception:
            return None

    remote_tuple = parse_version(tag)
    local_tuple = parse_version(cur_v)
    is_newer = bool(remote_tuple and (not local_tuple or remote_tuple > local_tuple))
    return {
        "repo": repo,
        "tag": tag,
        "zip_name": zip_name,
        "zip_url": zip_url,
        "sha256_url": sha256_url,
        "current_version": cur_v,
        "is_newer": is_newer,
    }


def _download_file(opener, url: str, dest_path: str, timeout: float = 60.0, progress_cb=None):
    import urllib.request

    if not is_allowed_github_url(url):
        raise ValueError(f"Refusing download from non-GitHub URL: {url}")
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    part_path = dest_path + ".part"
    req = urllib.request.Request(url, headers=_github_headers(), method="GET")
    with opener.open(req, timeout=timeout) as resp:
        total_raw = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
        total = int(total_raw) if (total_raw and str(total_raw).isdigit()) else 0
        downloaded = 0
        with open(part_path, "wb") as out_f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out_f.write(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    try:
                        progress_cb(downloaded, total)
                    except Exception:
                        pass
    os.replace(part_path, dest_path)


def download_github_release(
    release_info: Dict[str, Any],
    dest_dir: str,
    timeout: float = 60.0,
    progress_cb=None,
) -> Tuple[str, Optional[str]]:
    """
    Downloads the release ZIP and its `.sha256` sidecar from GitHub into `dest_dir`.
    Returns `(zip_path, sha256_path_or_None)`.
    """
    zip_name = str(release_info.get("zip_name") or "").strip()
    zip_url = str(release_info.get("zip_url") or "").strip()
    sha_url = str(release_info.get("sha256_url") or "").strip()
    if not zip_name or not zip_url:
        raise ValueError("Missing release ZIP metadata.")

    opener = _build_github_opener()
    zip_path = os.path.join(dest_dir, os.path.basename(zip_name))
    _download_file(opener, zip_url, zip_path, timeout=timeout, progress_cb=progress_cb)

    sha_path: Optional[str] = None
    if sha_url:
        cand_sha = zip_path + ".sha256"
        try:
            _download_file(opener, sha_url, cand_sha, timeout=min(15.0, timeout))
            sha_path = cand_sha
        except Exception:
            sha_path = None
    return zip_path, sha_path


def normalize_dropped_file_path(raw_path: Any) -> Optional[str]:
    """
    Normalizes a file path delivered by a drag-and-drop event (pygame.DROPFILE)
    across Windows, Linux (X11/Wayland file:// URIs), and macOS.
    Returns None if the payload cannot be resolved to a non-empty path.
    """
    if raw_path is None:
        return None
    if isinstance(raw_path, bytes):
        text = raw_path.decode("utf-8", errors="replace")
    else:
        text = str(raw_path)

    # Some Linux file managers send URI lists separated by newlines; take first entry
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines:
        return None
    text = lines[0]

    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        text = text[1:-1].strip()
    if not text:
        return None

    if text.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(text)
        path_part = urllib.parse.unquote(parsed.path or "")
        netloc = urllib.parse.unquote(parsed.netloc or "")
        if netloc and netloc.lower() != "localhost":
            if os.name == "nt" or sys.platform == "win32":
                path_part = "//" + netloc + path_part
            else:
                path_part = "/" + netloc + path_part
        # Strip leading slash before Windows drive letter (file:///C:/foo -> C:/foo)
        if (os.name == "nt" or sys.platform == "win32") and len(path_part) >= 3 and path_part[0] == "/" and path_part[1].isalpha() and path_part[2] == ":":
            path_part = path_part[1:]
        elif not (os.name == "nt" or sys.platform == "win32") and path_part.startswith("//"):
            # POSIX preserves exactly two leading slashes per IEEE Std 1003.1; collapse extra URI slashes
            path_part = "/" + path_part.lstrip("/")
        text = path_part

    if not text:
        return None
    text = os.path.expanduser(text)
    return os.path.normpath(text)


def _build_dialog_subprocess_env() -> Dict[str, str]:
    """Returns a clean environment so child GUI file dialogs do not inherit SDL hooks."""
    env = dict(os.environ)
    for k in (
        "SDL_WINDOWID",
        "SDL_VIDEO_WINDOW_POS",
        "SDL_VIDEO_CENTERED",
        "SDL_RENDER_DRIVER",
        "SDL_FRAMEBUFFER_ACCELERATION",
        "SDL_VIDEO_X11_XSHM",
        "SDL_VIDEO_X11_NET_WM_BYPASS_COMPOSITOR",
        "LIBGL_ALWAYS_SOFTWARE",
        "GALLIUM_DRIVER",
    ):
        env.pop(k, None)
    return env


def _clean_dialog_dir_and_file(
    initial_dir: Optional[str],
    initial_file: Optional[str],
    mode: str = "open",
) -> Tuple[Optional[str], Optional[str]]:
    init_dir = None
    if initial_dir:
        expanded = os.path.expanduser(str(initial_dir))
        if os.path.isdir(expanded):
            init_dir = os.path.abspath(expanded)
    init_file = os.path.basename(str(initial_file).strip()) if initial_file else None
    if init_file == "":
        init_file = None
    if mode != "save" and init_file:
        # Avoid pre-filling a non-existent filename in open dialogs (causes GTK/Tk quirks on Linux)
        check_base = init_dir or os.getcwd()
        if not os.path.isfile(os.path.join(check_base, init_file)):
            init_file = None
    return init_dir, init_file


def _normalize_filetypes_for_platform(
    filetypes: Optional[List[Tuple[str, str]]],
    plat: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Normalizes filetype tuples; uses '*' rather than '*.*' on POSIX so extensionless files match."""
    cur_plat = plat or sys.platform
    out: List[Tuple[str, str]] = []
    for label, pat in (filetypes or []):
        toks = [t.strip() for t in str(pat or "").replace(",", " ").replace(";", " ").split() if t.strip()]
        if not cur_plat.startswith("win"):
            toks = ["*" if t == "*.*" else t for t in toks]
        clean_pat = " ".join(toks) if toks else ("*.*" if cur_plat.startswith("win") else "*")
        out.append((str(label), clean_pat))
    return out


def _parse_extensions_from_filetypes(filetypes: Optional[List[Tuple[str, str]]]) -> List[str]:
    exts: List[str] = []
    if not filetypes:
        return exts
    for _, pat in filetypes:
        for token in str(pat or "").replace(",", " ").replace(";", " ").split():
            tok = token.strip()
            if tok.startswith("*."):
                ext = tok[2:].strip().lower()
                if ext and ext != "*" and ext not in exts:
                    exts.append(ext)
            elif tok.startswith(".") and len(tok) > 1:
                ext = tok[1:].strip().lower()
                if ext and ext != "*" and ext not in exts:
                    exts.append(ext)
    return exts


def _ensure_default_ext(selected: str, default_ext: Optional[str]) -> str:
    if not selected or not default_ext:
        return selected
    ext = default_ext if str(default_ext).startswith(".") else "." + str(default_ext)
    base = os.path.basename(selected)
    if "." not in base:
        return selected + ext
    return selected


def _tk_file_dialog_subprocess(
    mode: str,
    title: Optional[str],
    initial_dir: Optional[str],
    initial_file: Optional[str],
    default_ext: Optional[str],
    filetypes: Optional[List[Tuple[str, str]]],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    """
    Runs tkinter.filedialog in a clean isolated child Python process so Pygame's
    SDL2 event/Cocoa loop never conflicts with Tk across Windows, Linux, and macOS.
    Returns (handled, selected_path_or_None).
    """
    py_exe = sys.executable
    if not py_exe:
        return False, None

    norm_filetypes: List[List[str]] = []
    for label, pat in _normalize_filetypes_for_platform(filetypes, plat=sys.platform):
        norm_filetypes.append([label, pat])

    payload = {
        "mode": "save" if mode == "save" else "open",
        "title": title or ("Save File" if mode == "save" else "Open File"),
        "initialdir": initial_dir,
        "initialfile": initial_file,
        "defaultextension": default_ext or "",
        "filetypes": norm_filetypes,
        "is_linux": bool(sys.platform.startswith("linux")),
    }
    helper_code = (
        "import json, sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "cfg = json.loads(sys.stdin.read())\n"
        "root = tk.Tk()\n"
        "if cfg.get('is_linux'):\n"
        "    # On X11/Wayland, keep an invisible mapped parent rather than withdraw()+-topmost so tkfbox focus/selection works.\n"
        "    root.geometry('1x1+0+0')\n"
        "    try:\n"
        "        root.attributes('-alpha', 0.0)\n"
        "    except Exception:\n"
        "        pass\n"
        "    root.update()\n"
        "else:\n"
        "    root.withdraw()\n"
        "    try:\n"
        "        root.attributes('-topmost', True)\n"
        "    except Exception:\n"
        "        pass\n"
        "kw = {'title': cfg.get('title'), 'parent': root}\n"
        "if cfg.get('initialdir'): kw['initialdir'] = cfg['initialdir']\n"
        "if cfg.get('initialfile'): kw['initialfile'] = cfg['initialfile']\n"
        "if cfg.get('filetypes'): kw['filetypes'] = [tuple(x) for x in cfg['filetypes']]\n"
        "if cfg.get('mode') == 'save':\n"
        "    if cfg.get('defaultextension'): kw['defaultextension'] = cfg['defaultextension']\n"
        "    sel = filedialog.asksaveasfilename(**kw)\n"
        "else:\n"
        "    sel = filedialog.askopenfilename(**kw)\n"
        "try:\n"
        "    root.destroy()\n"
        "except Exception:\n"
        "    pass\n"
        "print(json.dumps({'ok': True, 'path': sel or ''}))\n"
    )
    run_kw: Dict[str, Any] = {
        "input": json.dumps(payload).encode("utf-8"),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": _build_dialog_subprocess_env(),
        "timeout": timeout,
    }
    if sys.platform == "win32":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    try:
        proc = subprocess.run([py_exe, "-c", helper_code], **run_kw)
    except subprocess.TimeoutExpired:
        return True, None
    except Exception:
        return False, None

    if proc.returncode != 0:
        return False, None

    out_text = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    if not out_text:
        return False, None
    last_line = out_text.splitlines()[-1].strip()
    try:
        res = json.loads(last_line)
    except Exception:
        return False, None
    if not isinstance(res, dict) or not res.get("ok"):
        return False, None
    selected = str(res.get("path") or "").strip()
    if not selected:
        return True, None
    return True, os.path.normpath(selected)


def _macos_osascript_file_dialog(
    mode: str,
    title: Optional[str],
    initial_dir: Optional[str],
    initial_file: Optional[str],
    default_ext: Optional[str],
    filetypes: Optional[List[Tuple[str, str]]],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    """Invokes macOS native Finder file dialog via osascript."""
    osa = shutil.which("osascript")
    if not osa:
        return False, None

    def _as_escape(s: str) -> str:
        return str(s).replace("\\", "\\\\").replace('"', '\\"')

    prompt_text = _as_escape(title or ("Save File" if mode == "save" else "Open File"))
    if mode == "save":
        parts = [f'choose file name with prompt "{prompt_text}"']
        if initial_file:
            parts.append(f'default name "{_as_escape(initial_file)}"')
        if initial_dir:
            parts.append(f'default location POSIX file "{_as_escape(initial_dir)}"')
        script = f'POSIX path of ({" ".join(parts)})'
    else:
        parts = [f'choose file with prompt "{prompt_text}"']
        exts = _parse_extensions_from_filetypes(filetypes)
        if exts:
            ext_list = ", ".join(f'"{_as_escape(e)}"' for e in exts)
            parts.append(f"of type {{{ext_list}}}")
        if initial_dir:
            parts.append(f'default location POSIX file "{_as_escape(initial_dir)}"')
        script = f'POSIX path of ({" ".join(parts)})'

    try:
        proc = subprocess.run(
            [osa, "-e", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_build_dialog_subprocess_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return True, None
    except Exception:
        return False, None

    if proc.returncode == 0:
        selected = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if not selected:
            return True, None
        if mode == "save":
            selected = _ensure_default_ext(selected, default_ext)
        return True, os.path.normpath(selected)

    err_text = (proc.stderr or b"").decode("utf-8", errors="replace")
    if "-128" in err_text or "user canceled" in err_text.lower() or "cancelled" in err_text.lower():
        return True, None
    return False, None


def _run_zenity_dialog(
    zenity_exe: str,
    mode: str,
    dlg_title: str,
    init_target: Optional[str],
    default_ext: Optional[str],
    filetypes: List[Tuple[str, str]],
    env: Dict[str, str],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    cmd = [zenity_exe, "--file-selection", f"--title={dlg_title}"]
    if mode == "save":
        cmd.extend(["--save", "--confirm-overwrite"])
    if init_target:
        cmd.append(f"--filename={init_target}")
    for label, pat in filetypes:
        toks = [tok for tok in pat.split() if tok]
        if toks:
            exp_toks: List[str] = []
            for tok in toks:
                exp_toks.append(tok)
                if tok.startswith("*.") and tok[2:].isalpha():
                    up = "*." + tok[2:].upper()
                    if up not in exp_toks:
                        exp_toks.append(up)
            pats = " ".join(exp_toks)
            cmd.append(f"--file-filter={label} | {pats}")
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return True, None
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None

    if proc.returncode == 0:
        sel = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if not sel:
            return True, None
        if mode == "save":
            sel = _ensure_default_ext(sel, default_ext)
        return True, os.path.normpath(sel)
    err_low = (proc.stderr or b"").decode("utf-8", errors="replace").lower()
    if proc.returncode == 127 or "cannot open display" in err_low:
        return False, None
    # Once zenity displayed and exited (cancel=1/5, WM close, etc.), never cascade to kdialog/yad
    return True, None


def _run_kdialog_dialog(
    kdialog_exe: str,
    mode: str,
    dlg_title: str,
    init_target: Optional[str],
    default_ext: Optional[str],
    filetypes: List[Tuple[str, str]],
    env: Dict[str, str],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    cmd = [kdialog_exe, "--title", dlg_title]
    cmd.append("--getsavefilename" if mode == "save" else "--getopenfilename")
    cmd.append(init_target or os.getcwd())
    k_filters = [f"{label} ({pat})" for label, pat in filetypes if pat]
    if k_filters:
        cmd.append(";;".join(k_filters))
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return True, None
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None

    if proc.returncode == 0:
        sel = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if not sel:
            return True, None
        if mode == "save":
            sel = _ensure_default_ext(sel, default_ext)
        return True, os.path.normpath(sel)
    err_low = (proc.stderr or b"").decode("utf-8", errors="replace").lower()
    if proc.returncode == 127 or "cannot connect to x server" in err_low or "could not connect to display" in err_low:
        return False, None
    return True, None


def _run_yad_dialog(
    yad_exe: str,
    mode: str,
    dlg_title: str,
    init_target: Optional[str],
    default_ext: Optional[str],
    filetypes: List[Tuple[str, str]],
    env: Dict[str, str],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    cmd = [yad_exe, "--file", f"--title={dlg_title}"]
    if mode == "save":
        cmd.extend(["--save", "--confirm-overwrite"])
    if init_target:
        cmd.append(f"--filename={init_target}")
    for label, pat in filetypes:
        if pat:
            cmd.append(f"--file-filter={label} | {pat}")
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return True, None
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None

    if proc.returncode == 0:
        sel = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        if not sel:
            return True, None
        if mode == "save":
            sel = _ensure_default_ext(sel, default_ext)
        return True, os.path.normpath(sel)
    err_low = (proc.stderr or b"").decode("utf-8", errors="replace").lower()
    if proc.returncode == 127 or "cannot open display" in err_low:
        return False, None
    return True, None


def _linux_native_file_dialog(
    mode: str,
    title: Optional[str],
    initial_dir: Optional[str],
    initial_file: Optional[str],
    default_ext: Optional[str],
    filetypes: Optional[List[Tuple[str, str]]],
    timeout: float,
) -> Tuple[bool, Optional[str]]:
    """Native Linux dialog via zenity, kdialog, or yad (respecting desktop environment)."""
    env = _build_dialog_subprocess_env()
    dlg_title = title or ("Save File" if mode == "save" else "Open File")
    norm_types = _normalize_filetypes_for_platform(filetypes, plat="linux")
    init_target = None
    if initial_dir and initial_file:
        init_target = os.path.join(initial_dir, initial_file)
    elif initial_dir:
        init_target = initial_dir.rstrip(os.sep) + os.sep
    elif initial_file:
        init_target = initial_file

    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("DESKTOP_SESSION") or "").lower()
    prefer_kde = ("kde" in desktop or "plasma" in desktop)

    order = ("kdialog", "zenity", "yad") if prefer_kde else ("zenity", "kdialog", "yad")
    for tool in order:
        exe = shutil.which(tool)
        if not exe:
            continue
        if tool == "zenity":
            handled, sel = _run_zenity_dialog(exe, mode, dlg_title, init_target, default_ext, norm_types, env, timeout)
        elif tool == "kdialog":
            handled, sel = _run_kdialog_dialog(exe, mode, dlg_title, init_target, default_ext, norm_types, env, timeout)
        else:
            handled, sel = _run_yad_dialog(exe, mode, dlg_title, init_target, default_ext, norm_types, env, timeout)
        if handled:
            return True, sel

    return False, None


def open_native_file_dialog(
    mode: str = "open",
    title: Optional[str] = None,
    initial_dir: Optional[str] = None,
    initial_file: Optional[str] = None,
    default_ext: Optional[str] = None,
    filetypes: Optional[List[Tuple[str, str]]] = None,
    timeout: float = 300.0,
) -> Optional[str]:
    """
    Opens a native OS Open/Save file dialog safely alongside a running Pygame/SDL2 window
    on Windows, Linux, and macOS. Returns the selected file path string, or None if cancelled.
    """
    norm_mode = "save" if str(mode or "").lower() == "save" else "open"
    init_dir, init_file = _clean_dialog_dir_and_file(initial_dir, initial_file, mode=norm_mode)
    plat = sys.platform

    if plat == "darwin":
        handled, selected = _macos_osascript_file_dialog(
            norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
        )
        if handled:
            return selected
        handled, selected = _tk_file_dialog_subprocess(
            norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
        )
        return selected if handled else None

    if plat.startswith("linux"):
        # Prefer genuine GTK/KDE desktop file chooser on Linux, falling back to Tk if unavailable
        handled, selected = _linux_native_file_dialog(
            norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
        )
        if handled:
            return selected
        handled, selected = _tk_file_dialog_subprocess(
            norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
        )
        return selected if handled else None

    handled, selected = _tk_file_dialog_subprocess(
        norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
    )
    if handled:
        return selected

    if os.name == "posix":
        handled, selected = _linux_native_file_dialog(
            norm_mode, title, init_dir, init_file, default_ext, filetypes, timeout
        )
        if handled:
            return selected

    return None


_BROWSE_DIALOG_LOCK = threading.Lock()


def invoke_file_dialog_with_pump(dialog_fn, pygame_mod=None, **kwargs) -> Optional[str]:
    """
    Executes `dialog_fn(**kwargs)` on a background thread while keeping a Pygame/SDL2
    window responsive and discarding queued clicks/Escape keys so Linux X11 WMs
    neither freeze nor re-trigger multiple file dialogs upon close.
    """
    if not callable(dialog_fn):
        return None
    if not _BROWSE_DIALOG_LOCK.acquire(blocking=False):
        return None

    drain_types = []
    if pygame_mod is not None:
        evt_mod = getattr(pygame_mod, "event", None)
        if evt_mod is not None:
            for ename in ("MOUSEBUTTONDOWN", "MOUSEBUTTONUP", "KEYDOWN", "KEYUP", "TEXTINPUT", "MOUSEWHEEL"):
                et = getattr(pygame_mod, ename, None)
                if et is not None:
                    drain_types.append(et)

    def _drain_events():
        if pygame_mod is None:
            return
        try:
            evt_mod = getattr(pygame_mod, "event", None)
            if evt_mod is None:
                return
            evt_mod.pump()
            if drain_types:
                evt_mod.clear(drain_types)
        except Exception:
            pass

    try:
        _drain_events()
        result_box: Dict[str, Optional[str]] = {"path": None}

        def _worker():
            try:
                result_box["path"] = dialog_fn(**kwargs)
            except Exception:
                result_box["path"] = None

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        while th.is_alive():
            th.join(timeout=0.03)
            _drain_events()

        _drain_events()
        return result_box["path"]
    finally:
        _BROWSE_DIALOG_LOCK.release()
