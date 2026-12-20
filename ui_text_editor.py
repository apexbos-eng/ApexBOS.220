# -*- coding: utf-8 -*-
"""
ui_text_editor.py - Shared Cross-Platform Single-Line Text Editing Utility.

Provides standard desktop text editing across all ApexBOS GUI & modal inputs:
  * Standard held-key repeat (`pygame.key.set_repeat`) across Windows/Linux/macOS
  * Cursor positioning anywhere in the string (`Left`/`Right`, `Ctrl+Left`/`Ctrl+Right`,
    `Home`/`End`, and mouse click-to-cursor)
  * Insertion at cursor, `Backspace` before cursor, `Delete` after cursor
  * `Ctrl+A` / `Cmd+A` Select All (with highlight + replace-on-type/backspace/delete)
  * `Ctrl+C`, `Ctrl+X`, `Ctrl+V` clipboard operations & `Ctrl+Backspace` clear
  * Horizontal scroll keeping the active cursor inside fixed-width input boxes
"""

import time
from typing import Any, Callable, Dict, Optional, Tuple


DEFAULT_REPEAT_DELAY_MS = 380
DEFAULT_REPEAT_INTERVAL_MS = 38

_repeat_configured = False


def enable_key_repeat(
    delay_ms: int = DEFAULT_REPEAT_DELAY_MS,
    interval_ms: int = DEFAULT_REPEAT_INTERVAL_MS,
    pygame_mod: Any = None,
    force: bool = False,
) -> bool:
    """Enables OS-standard held-key repeat in pygame without failing in headless environments."""
    global _repeat_configured
    if _repeat_configured and not force:
        return True
    try:
        pg = pygame_mod
        if pg is None:
            import pygame as pg
        if hasattr(pg, "get_init") and not pg.get_init():
            return False
        pg.key.set_repeat(int(delay_ms), int(interval_ms))
        _repeat_configured = True
        return True
    except Exception:
        return False


def reset_key_repeat_state():
    """Allows re-applying key repeat after pygame.quit()/pygame.init() cycles."""
    global _repeat_configured
    _repeat_configured = False


def clipboard_set(text: str, pygame_mod: Any = None) -> bool:
    """Copies text to system clipboard using pygame.scrap with tkinter fallback."""
    s = str(text or "")
    try:
        pg = pygame_mod
        if pg is None:
            import pygame as pg
        if pg.scrap.get_init():
            pg.scrap.put(pg.SCRAP_TEXT, s.encode("utf-8"))
            return True
    except Exception:
        pass
    try:
        import tkinter as tk
        r = tk.Tk()
        r.withdraw()
        r.clipboard_clear()
        r.clipboard_append(s)
        r.update()
        r.destroy()
        return True
    except Exception:
        return False


def clipboard_get(pygame_mod: Any = None) -> str:
    """Reads text from system clipboard using pygame.scrap with tkinter fallback."""
    try:
        pg = pygame_mod
        if pg is None:
            import pygame as pg
        if pg.scrap.get_init():
            raw = pg.scrap.get(pg.SCRAP_TEXT)
            if raw:
                return raw.decode("utf-8", errors="ignore").rstrip("\x00")
    except Exception:
        pass
    try:
        import tkinter as tk
        r = tk.Tk()
        r.withdraw()
        val = r.clipboard_get()
        r.destroy()
        return str(val or "")
    except Exception:
        return ""


def _word_jump_left(text: str, pos: int) -> int:
    i = max(0, min(len(text), pos))
    while i > 0 and text[i - 1].isspace():
        i -= 1
    while i > 0 and not text[i - 1].isspace():
        i -= 1
    return i


def _word_jump_right(text: str, pos: int) -> int:
    n = len(text)
    i = max(0, min(n, pos))
    while i < n and not text[i].isspace():
        i += 1
    while i < n and text[i].isspace():
        i += 1
    return i


class TextEditController:
    """
    Stateful per-field cursor/selection/scroll controller for single-line pygame text inputs.
    Keeps raw string buffers outside (preserving full compatibility with existing dicts/attrs)
    while adding cursor movement, mid-string edit, select-all, clipboard, and click-to-cursor.
    """

    def __init__(
        self,
        clipboard_get_fn: Optional[Callable[[], str]] = None,
        clipboard_set_fn: Optional[Callable[[str], Any]] = None,
    ):
        self._states: Dict[str, Dict[str, Any]] = {}
        self._clipboard_get_fn = clipboard_get_fn
        self._clipboard_set_fn = clipboard_set_fn

    def _entry(self, key_id: str, text: Optional[str] = None) -> Dict[str, Any]:
        k = str(key_id or "__default__")
        st = self._states.get(k)
        if st is None:
            init_len = len(text) if text is not None else 0
            st = {
                "cursor": init_len,
                "select_all": False,
                "scroll_idx": 0,
                "last_edit_ts": 0.0,
                "text_x": 0,
                "font": None,
                "box_rect": None,
                "last_text": text,
            }
            self._states[k] = st
        elif text is not None:
            n = len(text)
            if st.get("last_text") != text and st["cursor"] > n:
                st["cursor"] = n
            st["cursor"] = max(0, min(n, int(st["cursor"])))
            st["last_text"] = text
        return st

    def get_cursor(self, key_id: str = "__default__", text: Optional[str] = None) -> int:
        st = self._entry(key_id, text)
        return st["cursor"]

    def set_cursor(
        self,
        key_id: str,
        pos: int,
        text: Optional[str] = None,
        select_all: Optional[bool] = None,
    ) -> int:
        st = self._entry(key_id, text)
        if text is not None:
            pos = max(0, min(len(text), int(pos)))
        else:
            pos = max(0, int(pos))
        st["cursor"] = pos
        if select_all is not None:
            st["select_all"] = bool(select_all)
        st["last_edit_ts"] = time.time()
        return pos

    def get_select_all(self, key_id: str = "__default__") -> bool:
        st = self._states.get(str(key_id or "__default__"))
        return bool(st["select_all"]) if st else False

    def set_select_all(self, key_id: str, flag: bool, text: Optional[str] = None):
        st = self._entry(key_id, text)
        st["select_all"] = bool(flag)
        if flag and text is not None:
            st["cursor"] = len(text)
        st["last_edit_ts"] = time.time()

    def activate(self, key_id: str, text: str = "", select_all: bool = False):
        """Initializes or focuses a field with cursor placed at end."""
        k = str(key_id or "__default__")
        st = self._entry(k, text)
        st["cursor"] = len(text)
        st["select_all"] = bool(select_all)
        st["scroll_idx"] = 0
        st["last_text"] = text
        st["last_edit_ts"] = time.time()

    def clear_state(self, key_id: Optional[str] = None):
        if key_id is None:
            self._states.clear()
        else:
            self._states.pop(str(key_id), None)

    def _get_clip(self) -> str:
        if callable(self._clipboard_get_fn):
            try:
                return str(self._clipboard_get_fn() or "")
            except Exception:
                return ""
        return clipboard_get()

    def _set_clip(self, text: str) -> bool:
        if callable(self._clipboard_set_fn):
            try:
                self._clipboard_set_fn(text)
                return True
            except Exception:
                return False
        return clipboard_set(text)

    def handle_key(
        self,
        event: Any,
        current_text: str,
        key_id: str = "__default__",
        select_all: Optional[bool] = None,
        max_len: Optional[int] = None,
        char_filter: Optional[Callable[[str], bool]] = None,
        allow_ctrl_bs_clear: bool = True,
        allow_clipboard: bool = True,
    ) -> Tuple[str, bool, bool]:
        """
        Processes a pygame KEYDOWN event on `current_text`.
        Returns `(new_text, handled, text_changed)`.
        """
        import pygame

        enable_key_repeat(pygame_mod=pygame)
        buf = str(current_text or "")
        st = self._entry(key_id, buf)
        if select_all is not None:
            st["select_all"] = bool(select_all)
        pos = max(0, min(len(buf), int(st["cursor"])))
        sel_all = bool(st["select_all"])
        mod = int(getattr(event, "mod", 0) or 0)
        ctrl = bool(mod & (pygame.KMOD_CTRL | getattr(pygame, "KMOD_META", 0)))
        key = getattr(event, "key", None)

        if ctrl and key == pygame.K_a:
            st["select_all"] = True
            st["cursor"] = len(buf)
            st["last_edit_ts"] = time.time()
            return buf, True, False

        if allow_clipboard and ctrl and key == pygame.K_c:
            if buf:
                self._set_clip(buf)
            return buf, True, False

        if allow_clipboard and ctrl and key == pygame.K_x:
            if buf:
                self._set_clip(buf)
            if sel_all or pos == len(buf):
                new_buf = ""
                st["cursor"] = 0
                st["select_all"] = False
                st["last_text"] = new_buf
                st["last_edit_ts"] = time.time()
                return new_buf, True, (new_buf != buf)
            return buf, True, False

        if allow_clipboard and ctrl and key == pygame.K_v:
            raw_clip = self._get_clip().replace("\r", "").split("\n")[0]
            pasted = "".join(
                ch for ch in raw_clip
                if ch.isprintable() and ch not in ("\r", "\n", "\t") and (char_filter is None or char_filter(ch))
            )
            if pasted:
                if sel_all or not buf:
                    new_buf = pasted[:max_len] if max_len is not None else pasted
                    st["cursor"] = len(new_buf)
                else:
                    if max_len is not None:
                        rem = max(0, int(max_len) - len(buf))
                        pasted = pasted[:rem]
                    new_buf = buf[:pos] + pasted + buf[pos:]
                    st["cursor"] = pos + len(pasted)
                st["select_all"] = False
                st["last_text"] = new_buf
                st["last_edit_ts"] = time.time()
                return new_buf, True, (new_buf != buf)
            st["select_all"] = False
            return buf, True, False

        if key == pygame.K_LEFT:
            st["select_all"] = False
            st["cursor"] = _word_jump_left(buf, pos) if ctrl else max(0, pos - 1)
            st["last_edit_ts"] = time.time()
            return buf, True, False

        if key == pygame.K_RIGHT:
            st["select_all"] = False
            st["cursor"] = _word_jump_right(buf, pos) if ctrl else min(len(buf), pos + 1)
            st["last_edit_ts"] = time.time()
            return buf, True, False

        if key == pygame.K_HOME:
            st["select_all"] = False
            st["cursor"] = 0
            st["last_edit_ts"] = time.time()
            return buf, True, False

        if key == pygame.K_END:
            st["select_all"] = False
            st["cursor"] = len(buf)
            st["last_edit_ts"] = time.time()
            return buf, True, False

        if key == pygame.K_BACKSPACE:
            if sel_all or (allow_ctrl_bs_clear and ctrl):
                new_buf = ""
                st["cursor"] = 0
            elif pos > 0:
                new_buf = buf[: pos - 1] + buf[pos:]
                st["cursor"] = pos - 1
            else:
                new_buf = buf
            st["select_all"] = False
            st["last_text"] = new_buf
            st["last_edit_ts"] = time.time()
            return new_buf, True, (new_buf != buf)

        if key == pygame.K_DELETE:
            if sel_all:
                new_buf = ""
                st["cursor"] = 0
            elif pos < len(buf):
                new_buf = buf[:pos] + buf[pos + 1 :]
            else:
                new_buf = buf
            st["select_all"] = False
            st["last_text"] = new_buf
            st["last_edit_ts"] = time.time()
            return new_buf, True, (new_buf != buf)

        u = getattr(event, "unicode", "") or ""
        if u and not ctrl:
            chars = [
                ch for ch in u
                if ch.isprintable() and ch not in ("\r", "\n", "\t") and (char_filter is None or char_filter(ch))
            ]
            if chars:
                ins = "".join(chars)
                if sel_all:
                    new_buf = ins[:max_len] if max_len is not None else ins
                    st["cursor"] = len(new_buf)
                else:
                    if max_len is not None:
                        rem = max(0, int(max_len) - len(buf))
                        ins = ins[:rem]
                    new_buf = buf[:pos] + ins + buf[pos:]
                    st["cursor"] = pos + len(ins)
                st["select_all"] = False
                st["last_text"] = new_buf
                st["last_edit_ts"] = time.time()
                return new_buf, True, (new_buf != buf)

        return buf, False, False

    @staticmethod
    def hit_test_cursor(
        text: str,
        font: Any,
        text_start_x: int,
        mouse_x: int,
        scroll_idx: int = 0,
    ) -> int:
        """Maps a screen X coordinate inside a rendered text box to the nearest string index."""
        buf = str(text or "")
        n = len(buf)
        s_idx = max(0, min(n, int(scroll_idx or 0)))
        if font is None or not hasattr(font, "size"):
            return n
        rel_x = int(mouse_x) - int(text_start_x)
        if rel_x <= 0:
            return s_idx
        best_pos = s_idx
        best_dist = float("inf")
        for idx in range(s_idx, n + 1):
            w = font.size(buf[s_idx:idx])[0]
            d = abs(rel_x - w)
            if d < best_dist:
                best_dist = d
                best_pos = idx
        return best_pos

    def click_in_box(
        self,
        key_id: str,
        current_text: str,
        mouse_x: int,
        font: Any = None,
        box_rect: Any = None,
        pad_x: int = 6,
        text_x: Optional[int] = None,
    ) -> int:
        """Positions cursor at the clicked character in `current_text` and clears select-all."""
        buf = str(current_text or "")
        st = self._entry(key_id, buf)
        use_font = font if font is not None else st.get("font")
        if text_x is not None:
            use_x = int(text_x)
        elif st.get("text_x"):
            use_x = int(st["text_x"])
        elif box_rect is not None:
            use_x = int(box_rect.x) + int(pad_x)
        else:
            use_x = int(mouse_x)
        scroll_idx = int(st.get("scroll_idx", 0) or 0)
        new_pos = self.hit_test_cursor(buf, use_font, use_x, mouse_x, scroll_idx=scroll_idx)
        st["cursor"] = new_pos
        st["select_all"] = False
        st["last_text"] = buf
        st["last_edit_ts"] = time.time()
        return new_pos

    @staticmethod
    def compute_scroll_offset(
        text: str,
        cursor: int,
        font: Any,
        inner_w: int,
        prev_scroll: int = 0,
    ) -> int:
        """Keeps the active cursor inside a fixed pixel width by adjusting left scroll index."""
        buf = str(text or "")
        n = len(buf)
        cur = max(0, min(n, int(cursor)))
        s_idx = max(0, min(cur, int(prev_scroll or 0)))
        if inner_w <= 8 or font is None or not hasattr(font, "size"):
            return 0
        usable_w = max(8, int(inner_w) - 4)
        if cur < s_idx:
            s_idx = cur
        while s_idx < cur and font.size(buf[s_idx:cur])[0] > usable_w:
            s_idx += 1
        # Pull left if there is trailing space and full tail fits
        while s_idx > 0 and font.size(buf[s_idx - 1 : max(cur, n)])[0] <= usable_w:
            s_idx -= 1
        return s_idx

    def draw_text_in_box(
        self,
        surface: Any,
        box_rect: Any,
        font: Any,
        text: str,
        key_id: str = "__default__",
        is_active: bool = True,
        text_color: Tuple[int, int, int] = (240, 245, 255),
        placeholder: str = "",
        placeholder_color: Tuple[int, int, int] = (120, 140, 165),
        sel_bg: Tuple[int, int, int] = (45, 95, 165),
        cursor_color: Tuple[int, int, int] = (255, 255, 255),
        pad_x: int = 6,
        text_y: Optional[int] = None,
        clip_rect: Any = None,
        select_all_override: Optional[bool] = None,
        prefix: str = "",
        prefix_color: Optional[Tuple[int, int, int]] = None,
        screen_offset: Tuple[int, int] = (0, 0),
    ):
        """
        Draws single-line text inside `box_rect` with horizontal scroll, select-all highlight,
        blinking/live vertical cursor bar, and caches layout metrics for click-to-cursor.
        `screen_offset` translates local panel surface coords to screen coords for mouse hits.
        """
        import pygame

        buf = str(text or "")
        st = self._entry(key_id, buf)
        if select_all_override is not None:
            st["select_all"] = bool(select_all_override)
        cur = max(0, min(len(buf), int(st["cursor"])))

        ty = int(text_y) if text_y is not None else (box_rect.y + max(2, (box_rect.height - font.get_height()) // 2))
        px_start = int(box_rect.x) + int(pad_x)
        if prefix:
            p_surf = font.render(prefix, True, prefix_color or text_color)
            pref_w = p_surf.get_width()
        else:
            p_surf = None
            pref_w = 0

        text_x_local = px_start + pref_w
        inner_w = max(12, int(box_rect.right) - int(pad_x) - text_x_local)
        if is_active:
            scroll_idx = self.compute_scroll_offset(buf, cur, font, inner_w, prev_scroll=st.get("scroll_idx", 0))
        else:
            scroll_idx = 0
        st["scroll_idx"] = scroll_idx
        st["font"] = font
        st["text_x"] = text_x_local + int(screen_offset[0])
        st["box_rect"] = pygame.Rect(
            box_rect.x + int(screen_offset[0]),
            box_rect.y + int(screen_offset[1]),
            box_rect.width,
            box_rect.height,
        )

        c_rect = clip_rect if clip_rect is not None else box_rect.inflate(-4, -2)
        prev_clip = surface.get_clip()
        surface.set_clip(c_rect)
        try:
            if p_surf is not None:
                surface.blit(p_surf, (px_start, ty))

            if buf:
                vis = buf[scroll_idx:]
                if is_active and st["select_all"]:
                    vis_w = font.size(vis)[0]
                    sel_w = max(4, min(inner_w, vis_w + 4))
                    sel_rect = pygame.Rect(text_x_local - 1, max(box_rect.y + 2, ty - 1), sel_w, min(box_rect.height - 4, font.get_height() + 2))
                    pygame.draw.rect(surface, sel_bg, sel_rect, border_radius=2)
                t_surf = font.render(vis, True, text_color)
                surface.blit(t_surf, (text_x_local, ty))
            elif placeholder:
                ph_surf = font.render(placeholder, True, placeholder_color)
                surface.blit(ph_surf, (text_x_local, ty))

            if is_active:
                now = time.time()
                recently_edited = (now - float(st.get("last_edit_ts", 0.0) or 0.0)) < 0.55
                blink_on = recently_edited or ((int(now * 2.0) % 2) == 0)
                if blink_on:
                    cx = text_x_local + font.size(buf[scroll_idx:cur])[0]
                    cx = max(text_x_local, min(box_rect.right - 3, cx))
                    cy_top = max(box_rect.y + 3, ty)
                    cy_bot = min(box_rect.bottom - 3, ty + font.get_height() - 1)
                    if cy_bot <= cy_top:
                        cy_bot = cy_top + 10
                    pygame.draw.line(surface, cursor_color, (cx, cy_top), (cx, cy_bot), 2)
        finally:
            surface.set_clip(prev_clip)
