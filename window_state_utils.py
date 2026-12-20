#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Portable window sizing, positioning, and maximize/restore persistence for
ApexBOS SDL2 Pygame applications (Viewer, Creator, Chroma) across Windows,
Linux (X11 / Wayland), and macOS.
"""

import json
import os
import warnings
from typing import Any, Dict, List, Optional, Set, Tuple


WINDOW_MODE_MAXIMIZED = "maximized"
WINDOW_MODE_SUGGESTED = "suggested"
WINDOW_MODE_LAST = "last"
VALID_WINDOW_MODES = (WINDOW_MODE_MAXIMIZED, WINDOW_MODE_SUGGESTED, WINDOW_MODE_LAST)
DEFAULT_GEOMETRY_FILENAME = "prefs_window_geometry.json"

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def normalize_window_mode(raw: Any, default: str = WINDOW_MODE_MAXIMIZED) -> str:
    """Normalizes window_mode config values to 'maximized', 'suggested', or 'last'."""
    val = str(raw or "").strip().lower()
    if val in ("maximized", "max", "full", "zoom", "zoomed"):
        return WINDOW_MODE_MAXIMIZED
    if val in ("suggested", "default", "normal", "windowed"):
        return WINDOW_MODE_SUGGESTED
    if val in ("last", "remember", "previous", "restore"):
        return WINDOW_MODE_LAST
    return default if default in VALID_WINDOW_MODES else WINDOW_MODE_MAXIMIZED


def _resolve_config_candidates(config_path: Optional[str] = None) -> List[str]:
    candidates: List[str] = []
    if config_path:
        p = str(config_path).strip()
        if p:
            candidates.append(p)
            candidates.append(os.path.join(_BASE_DIR, p))
    candidates.extend([
        os.path.join(os.getcwd(), "config.json"),
        os.path.join(os.getcwd(), "config", "config.json"),
        os.path.join(_BASE_DIR, "config.json"),
        os.path.join(_BASE_DIR, "config", "config.json"),
    ])
    seen = set()
    out: List[str] = []
    for c in candidates:
        nc = os.path.abspath(c)
        if nc not in seen:
            seen.add(nc)
            out.append(nc)
    return out


def resolve_app_window_mode(
    app_key: str,
    config_path: Optional[str] = None,
    default_mode: str = WINDOW_MODE_MAXIMIZED,
) -> str:
    """Reads `<app_key>.window_mode` from unified config.json, defaulting to 'maximized'."""
    sec_key = str(app_key or "").strip().lower()
    for cand in _resolve_config_candidates(config_path):
        if not os.path.isfile(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                sec = data.get(sec_key)
                if isinstance(sec, dict) and "window_mode" in sec:
                    return normalize_window_mode(sec.get("window_mode"), default=default_mode)
        except Exception:
            continue
    return normalize_window_mode(default_mode)


def resolve_geometry_filepath(geometry_path: Optional[str] = None, base_dir: Optional[str] = None) -> str:
    """Returns path to the local user window geometry persistence file."""
    if geometry_path and str(geometry_path).strip():
        return os.path.abspath(str(geometry_path).strip())
    root = base_dir if (base_dir and str(base_dir).strip()) else _BASE_DIR
    return os.path.join(os.path.abspath(root), DEFAULT_GEOMETRY_FILENAME)


def _is_dummy_driver(pygame_mod: Any) -> bool:
    try:
        return str(pygame_mod.display.get_driver() or "").strip().lower() == "dummy"
    except Exception:
        return False


def _is_wayland_driver(pygame_mod: Any) -> bool:
    try:
        return str(pygame_mod.display.get_driver() or "").strip().lower() == "wayland"
    except Exception:
        return False


_SDL2_WINDOW_CACHE: Dict[int, Any] = {}
_SDL2_WINDOW_KEEPALIVE: List[Any] = []
_SDL2_QUIT_REGISTERED: Set[int] = set()


def _clear_sdl2_window_cache():
    _SDL2_WINDOW_CACHE.clear()
    _SDL2_WINDOW_KEEPALIVE.clear()
    _SDL2_QUIT_REGISTERED.clear()


def _get_sdl2_window(pygame_mod: Any) -> Any:
    """
    Returns pygame._sdl2.video.Window for the active display, or None if unavailable.

    Caches and retains a strong reference until pygame.quit() so upstream pygame 2.x
    does not leave SDL_Window's 'pg_window' user-data pointing to a freed PyObject*
    across Window.from_display_module() -> dict_from_event() in pygame.event.get().
    """
    try:
        if hasattr(pygame_mod, "display") and not pygame_mod.display.get_init():
            _clear_sdl2_window_cache()
            return None
        if hasattr(pygame_mod, "display") and pygame_mod.display.get_surface() is None:
            return None
    except Exception:
        return None

    mod_id = id(pygame_mod)
    cached = _SDL2_WINDOW_CACHE.get(mod_id)
    if cached is not None:
        return cached

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from pygame._sdl2.video import Window  # type: ignore
            win = Window.from_display_module()
            if win is not None:
                _SDL2_WINDOW_CACHE[mod_id] = win
                if win not in _SDL2_WINDOW_KEEPALIVE:
                    _SDL2_WINDOW_KEEPALIVE.append(win)
                if mod_id not in _SDL2_QUIT_REGISTERED and hasattr(pygame_mod, "register_quit"):
                    _SDL2_QUIT_REGISTERED.add(mod_id)
                    try:
                        pygame_mod.register_quit(_clear_sdl2_window_cache)
                    except Exception:
                        pass
            return win
    except Exception:
        return None


def _get_desktop_sizes(pygame_mod: Any) -> List[Tuple[int, int]]:
    if _is_dummy_driver(pygame_mod):
        return []
    try:
        sizes = pygame_mod.display.get_desktop_sizes()
        out: List[Tuple[int, int]] = []
        for item in (sizes or ()):
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                dw, dh = int(item[0]), int(item[1])
                if dw > 100 and dh > 100:
                    out.append((dw, dh))
        if out:
            return out
    except Exception:
        pass
    try:
        info = pygame_mod.display.Info()
        dw = int(getattr(info, "current_w", 0) or 0)
        dh = int(getattr(info, "current_h", 0) or 0)
        if dw > 100 and dh > 100:
            return [(dw, dh)]
    except Exception:
        pass
    return []


def _is_valid_window_pos(x: Optional[int], y: Optional[int]) -> bool:
    if x is None or y is None:
        return False
    # Filter Windows minimized sentinel (-32000, -32000) and absurd off-screen values
    if x < -10000 or y < -10000 or x > 30000 or y > 30000:
        return False
    return True


def _clamp_geometry_to_desktops(
    x: Optional[int],
    y: Optional[int],
    w: int,
    h: int,
    min_w: int,
    min_h: int,
    desktops: List[Tuple[int, int]],
) -> Tuple[Optional[int], Optional[int], int, int]:
    """Clamps restored window dimensions and validates position against active displays."""
    cw = max(min_w, int(w))
    ch = max(min_h, int(h))
    if not desktops:
        return (x if _is_valid_window_pos(x, y) else None, y if _is_valid_window_pos(x, y) else None, cw, ch)

    max_dw = max(d[0] for d in desktops)
    max_dh = max(d[1] for d in desktops)
    total_w = sum(d[0] for d in desktops)
    cw = min(cw, max(min_w, max_dw))
    ch = min(ch, max(min_h, max_dh))

    if not _is_valid_window_pos(x, y):
        return (None, None, cw, ch)

    assert x is not None and y is not None
    if len(desktops) == 1:
        dw, dh = desktops[0]
        # Allow minor negative border offset (-24 px on Win/X11) while rescuing disconnected-screen coords
        if x < -40 or x > max(0, dw - 120) or y < -24 or y > max(0, dh - 80):
            return (None, None, cw, ch)
        return (x, max(0, y), cw, ch)

    # Multi-monitor: allow spanning negative left/above or extended right/down within combined desktop span
    if x < -(total_w - 80) or x > max(0, total_w - 80) or y < -(max_dh - 60) or y > max(0, max_dh * len(desktops) - 60):
        return (None, None, cw, ch)
    return (x, y, cw, ch)


class WindowStateManager:
    """Manages startup placement, maximize/restore tracking, and exit geometry persistence."""

    def __init__(
        self,
        app_key: str,
        default_width: int,
        default_height: int,
        min_width: int = 320,
        min_height: int = 240,
        config_path: Optional[str] = None,
        geometry_path: Optional[str] = None,
        window_mode: Optional[str] = None,
    ):
        self.app_key: str = str(app_key or "app").strip().lower()
        self.min_width: int = max(160, int(min_width))
        self.min_height: int = max(120, int(min_height))
        self.default_width: int = max(self.min_width, int(default_width))
        self.default_height: int = max(self.min_height, int(default_height))
        self.mode: str = (
            normalize_window_mode(window_mode)
            if window_mode is not None
            else resolve_app_window_mode(self.app_key, config_path=config_path)
        )
        self._explicit_geometry_path: bool = bool(geometry_path and str(geometry_path).strip())
        self.geometry_path: str = resolve_geometry_filepath(geometry_path)
        self.saved_entry: Dict[str, Any] = self._load_saved_entry()

        self.is_maximized: bool = False
        self.normal_x: Optional[int] = None
        self.normal_y: Optional[int] = None
        self.normal_width: int = self.default_width
        self.normal_height: int = self.default_height
        self._had_sdl_win_pos: bool = False
        self._prev_sdl_win_pos: Optional[str] = None
        self._applied_startup_mode: bool = False

    def _load_saved_entry(self) -> Dict[str, Any]:
        if not os.path.isfile(self.geometry_path):
            return {}
        try:
            with open(self.geometry_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                ent = data.get(self.app_key)
                if isinstance(ent, dict):
                    return dict(ent)
        except Exception:
            pass
        return {}

    def prepare_before_set_mode(
        self,
        pygame_mod: Any,
        explicit_width: Optional[int] = None,
        explicit_height: Optional[int] = None,
    ) -> Tuple[int, int]:
        """Computes startup (width, height) and sets SDL_VIDEO_WINDOW_POS if restoring 'last'."""
        self._had_sdl_win_pos = "SDL_VIDEO_WINDOW_POS" in os.environ
        self._prev_sdl_win_pos = os.environ.get("SDL_VIDEO_WINDOW_POS")

        base_w = max(self.min_width, int(explicit_width)) if explicit_width else self.default_width
        base_h = max(self.min_height, int(explicit_height)) if explicit_height else self.default_height
        self.normal_width = base_w
        self.normal_height = base_h
        self.normal_x = None
        self.normal_y = None

        if self.mode == WINDOW_MODE_LAST and self.saved_entry:
            try:
                raw_w = int(self.saved_entry.get("width") or base_w)
            except (TypeError, ValueError):
                raw_w = base_w
            try:
                raw_h = int(self.saved_entry.get("height") or base_h)
            except (TypeError, ValueError):
                raw_h = base_h
            raw_x = self.saved_entry.get("x")
            raw_y = self.saved_entry.get("y")
            try:
                px_i = int(raw_x) if raw_x is not None else None
                py_i = int(raw_y) if raw_y is not None else None
            except (TypeError, ValueError):
                px_i, py_i = None, None

            desktops = _get_desktop_sizes(pygame_mod)
            cx, cy, cw, ch = _clamp_geometry_to_desktops(
                px_i, py_i, raw_w, raw_h, self.min_width, self.min_height, desktops
            )
            self.normal_width = cw
            self.normal_height = ch
            self.normal_x = cx
            self.normal_y = cy
            if cx is not None and cy is not None and not _is_wayland_driver(pygame_mod):
                os.environ["SDL_VIDEO_WINDOW_POS"] = f"{cx},{cy}"
            return (cw, ch)

        return (base_w, base_h)

    def apply_after_set_mode(self, pygame_mod: Any, screen: Any = None) -> Tuple[int, int]:
        """Restores env var, applies saved position / maximize state, and returns current (w, h)."""
        if self._had_sdl_win_pos:
            if self._prev_sdl_win_pos is not None:
                os.environ["SDL_VIDEO_WINDOW_POS"] = self._prev_sdl_win_pos
        else:
            os.environ.pop("SDL_VIDEO_WINDOW_POS", None)

        win = _get_sdl2_window(pygame_mod)
        dummy = _is_dummy_driver(pygame_mod)
        wayland = _is_wayland_driver(pygame_mod)

        if (
            self.mode == WINDOW_MODE_LAST
            and self.normal_x is not None
            and self.normal_y is not None
            and win is not None
            and not dummy
            and not wayland
        ):
            try:
                win.position = (int(self.normal_x), int(self.normal_y))
            except Exception:
                pass

        should_max = (
            self.mode == WINDOW_MODE_MAXIMIZED
            or (self.mode == WINDOW_MODE_LAST and bool(self.saved_entry.get("maximized")))
        )
        self.is_maximized = bool(should_max)
        if should_max:
            maximized_ok = False
            if win is not None and hasattr(win, "maximize"):
                try:
                    win.maximize()
                    maximized_ok = True
                except Exception:
                    maximized_ok = False
            if not maximized_ok and not dummy:
                desktops = _get_desktop_sizes(pygame_mod)
                if desktops:
                    dw, dh = desktops[0]
                    fw = max(self.min_width, dw - 16)
                    fh = max(self.min_height, dh - 64)
                    try:
                        pygame_mod.display.set_mode((fw, fh), pygame_mod.RESIZABLE)
                        _SDL2_WINDOW_CACHE.pop(id(pygame_mod), None)
                    except Exception:
                        pass
            try:
                pygame_mod.event.pump()
            except Exception:
                pass

        cur_w, cur_h = self.normal_width, self.normal_height
        surf = None
        try:
            surf = pygame_mod.display.get_surface()
        except Exception:
            surf = None
        if surf is None:
            surf = screen
        if surf is not None:
            try:
                sw, sh = surf.get_size()
                if sw > 0 and sh > 0:
                    cur_w, cur_h = max(self.min_width, int(sw)), max(self.min_height, int(sh))
            except Exception:
                pass
        elif win is not None:
            try:
                ww, wh = win.size
                if ww > 0 and wh > 0:
                    cur_w, cur_h = max(self.min_width, int(ww)), max(self.min_height, int(wh))
            except Exception:
                pass

        if not self.is_maximized and win is not None and not dummy and not wayland:
            try:
                wx, wy = win.position
                if _is_valid_window_pos(int(wx), int(wy)):
                    self.normal_x, self.normal_y = int(wx), int(wy)
            except Exception:
                pass

        self._applied_startup_mode = True
        return (cur_w, cur_h)

    def handle_event(self, pygame_mod: Any, event: Any) -> Optional[Tuple[int, int]]:
        """Processes Pygame/SDL2 window state events. Returns new (w, h) if resized, else None."""
        ev_type = getattr(event, "type", None)
        ev_max = getattr(pygame_mod, "WINDOWMAXIMIZED", -1)
        ev_rest = getattr(pygame_mod, "WINDOWRESTORED", -1)
        ev_moved = getattr(pygame_mod, "WINDOWMOVED", -1)
        ev_sz_chg = getattr(pygame_mod, "WINDOWSIZECHANGED", -1)

        if ev_type == ev_max:
            self.is_maximized = True
            return None

        if ev_type == ev_rest:
            self.is_maximized = False
            win = _get_sdl2_window(pygame_mod)
            if win is not None and not _is_dummy_driver(pygame_mod):
                try:
                    ww, wh = win.size
                    if ww >= self.min_width and wh >= self.min_height:
                        self.normal_width, self.normal_height = int(ww), int(wh)
                except Exception:
                    pass
                if not _is_wayland_driver(pygame_mod):
                    try:
                        wx, wy = win.position
                        if _is_valid_window_pos(int(wx), int(wy)):
                            self.normal_x, self.normal_y = int(wx), int(wy)
                    except Exception:
                        pass
            return None

        if ev_type == ev_moved:
            if not self.is_maximized and not _is_wayland_driver(pygame_mod):
                ex = getattr(event, "x", None)
                ey = getattr(event, "y", None)
                if ex is None or ey is None:
                    win = _get_sdl2_window(pygame_mod)
                    if win is not None and not _is_dummy_driver(pygame_mod):
                        try:
                            ex, ey = win.position
                        except Exception:
                            ex, ey = None, None
                try:
                    if ex is not None and ey is not None:
                        ix, iy = int(ex), int(ey)
                        if _is_valid_window_pos(ix, iy):
                            self.normal_x, self.normal_y = ix, iy
                except (TypeError, ValueError):
                    pass
            return None

        if ev_type == pygame_mod.VIDEORESIZE or (ev_sz_chg != -1 and ev_type == ev_sz_chg):
            raw_w = getattr(event, "w", None)
            if raw_w is None:
                raw_w = getattr(event, "x", None)
            raw_h = getattr(event, "h", None)
            if raw_h is None:
                raw_h = getattr(event, "y", None)
            if raw_w is None or raw_h is None:
                return None
            nw = max(self.min_width, int(raw_w))
            nh = max(self.min_height, int(raw_h))
            if not self.is_maximized:
                self.normal_width = nw
                self.normal_height = nh
                if not _is_wayland_driver(pygame_mod) and not _is_dummy_driver(pygame_mod):
                    win = _get_sdl2_window(pygame_mod)
                    if win is not None:
                        try:
                            wx, wy = win.position
                            if _is_valid_window_pos(int(wx), int(wy)):
                                self.normal_x, self.normal_y = int(wx), int(wy)
                        except Exception:
                            pass
            return (nw, nh)

        return None

    def save_state(self, pygame_mod: Any = None):
        """Atomically persists window geometry & maximized state for this app."""
        if pygame_mod is not None and _is_dummy_driver(pygame_mod) and not self._explicit_geometry_path:
            return
        if pygame_mod is not None:
            try:
                if pygame_mod.display.get_init() and not self.is_maximized and not _is_dummy_driver(pygame_mod):
                    surf = pygame_mod.display.get_surface()
                    if surf is not None:
                        sw, sh = surf.get_size()
                        if sw >= self.min_width and sh >= self.min_height:
                            self.normal_width = int(sw)
                            self.normal_height = int(sh)
                    if not _is_dummy_driver(pygame_mod) and not _is_wayland_driver(pygame_mod):
                        win = _get_sdl2_window(pygame_mod)
                        if win is not None:
                            try:
                                wx, wy = win.position
                                if _is_valid_window_pos(int(wx), int(wy)):
                                    self.normal_x, self.normal_y = int(wx), int(wy)
                            except Exception:
                                pass
            except Exception:
                pass

        all_data: Dict[str, Any] = {}
        if os.path.isfile(self.geometry_path):
            try:
                with open(self.geometry_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    all_data = loaded
            except Exception:
                all_data = {}

        all_data[self.app_key] = {
            "x": self.normal_x,
            "y": self.normal_y,
            "width": int(self.normal_width),
            "height": int(self.normal_height),
            "maximized": bool(self.is_maximized),
        }
        try:
            parent = os.path.dirname(os.path.abspath(self.geometry_path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            tmp_path = self.geometry_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(all_data, fh, indent=2)
            os.replace(tmp_path, self.geometry_path)
        except Exception:
            pass


def safe_sysfont(
    pygame_mod: Any,
    name: Optional[str],
    size: int,
    bold: bool = False,
    italic: bool = False,
):
    """Safely loads a Pygame SysFont, falling back cleanly if system fonts are missing."""
    sz = max(5, int(size))
    candidates: List[Optional[str]] = []
    if name:
        candidates.append(name)
        for part in str(name).split(","):
            p = part.strip()
            if p and p not in candidates:
                candidates.append(p)
    for fallback in ("Liberation Mono", "Ubuntu Mono", "DejaVu Sans Mono", "monospace", None):
        if fallback not in candidates:
            candidates.append(fallback)
    for cand in candidates:
        try:
            return pygame_mod.font.SysFont(cand, sz, bold=bool(bold), italic=bool(italic))
        except Exception:
            continue
    return pygame_mod.font.Font(None, max(8, sz))

