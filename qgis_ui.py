"""Terminal front-ends.

CursesUI  — full-screen: scrolling output pane, status bar, its own input line.
            The UI thread owns the screen, so nothing can trample what you type.
PlainConsole — line-by-line printing, keeps native scrollback (`--plain`).

Both satisfy the same small protocol: line(), confirm(), busy(), idle().
"""

from __future__ import annotations

import queue
import shutil
import sys
import textwrap
import threading
import time

STYLES = ("", "dim", "bold", "cyan", "green", "yellow", "red", "magenta")

ANSI = {
    "dim": "2",
    "code": "32",
    "bold": "1",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "magenta": "35",
    "cyan": "36",
}


# --------------------------------------------------------------------------
# plain
# --------------------------------------------------------------------------


class PlainConsole:
    """Prints as it goes; keeps terminal scrollback."""

    def __init__(self, use_color: bool = True) -> None:
        self.use_color = use_color and sys.stdout.isatty()
        self._spinner_on = False
        self._label = "thinking"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _paint(self, text: str, style: str) -> str:
        code = ANSI.get(style)
        return f"\033[{code}m{text}\033[0m" if (code and self.use_color) else text

    def width(self) -> int:
        return max(50, min(shutil.get_terminal_size((100, 24)).columns, 120))

    def line(self, text: str = "", style: str = "") -> None:
        was = self._spinner_on
        self.idle()
        print(self._paint(text, style))
        if was:
            self.busy(self._label)

    def busy(self, label: str = "thinking") -> None:
        if not self.use_color or self._spinner_on:
            self._label = label
            return
        self._label = label
        self._spinner_on = True
        self._stop.clear()

        def run() -> None:
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            i = 0
            start = time.time()
            while not self._stop.is_set():
                sys.stdout.write(
                    f"\r\033[K\033[2m{frames[i % len(frames)]} {self._label} "
                    f"{int(time.time() - start)}s\033[0m"
                )
                sys.stdout.flush()
                i += 1
                self._stop.wait(0.09)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def idle(self) -> None:
        if not self._spinner_on:
            return
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.3)
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
        self._spinner_on = False

    def mark_block(self, kind: str) -> None:
        """No-op: line mode has the terminal's own selection."""

    def ask(self, question: str, secret: bool = False) -> str:
        import getpass

        self.idle()
        try:
            return (getpass.getpass(f"  {question} ") if secret else input(f"  {question} ")).strip()
        except (EOFError, KeyboardInterrupt):
            return ""

    def approve(self, summary: str, tool: str) -> str:
        self.idle()
        try:
            answer = input(f"  ◇ {summary}? [y allow once / a allow session / n decline] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "deny"
        return {"y": "allow", "": "allow", "a": "session"}.get(answer, "deny")

    def choose(self, question: str, options: list[str]) -> int:
        for i, option in enumerate(options, start=1):
            self.line(f"  {i:>2}. {option}")
        answer = self.ask(f"{question} (1-{len(options)}, blank to cancel):")
        if not answer.isdigit() or not (1 <= int(answer) <= len(options)):
            return -1
        return int(answer) - 1

    def confirm(self, question: str) -> bool:
        self.idle()
        try:
            return input(f"  {question} [y/N] ").strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False


# --------------------------------------------------------------------------
# curses
# --------------------------------------------------------------------------


class CursesUI:
    """Full-screen UI: output pane on top, status bar, input line at the bottom."""

    PROMPT = "qgis ❯ "
    MAX_LINES = 6000

    def __init__(self, verbose: bool = False) -> None:
        self.raw: list[tuple[str, str]] = []
        self.pending: queue.Queue = queue.Queue()
        self.scroll = 0  # lines above the bottom; 0 follows the tail
        self.buffer = ""
        self.cursor = 0
        self.history: list[str] = []
        self.hist_idx: int | None = None
        self.draft = ""
        self.status = ""
        self.show_thinking = False
        self.has_thinking = False
        self.blocks: list[dict] = []      # message boundaries in self.raw
        self.select_idx: int | None = None  # index into self.blocks while selecting
        self.notice = ""
        self.mouse_on = True  # clicks expand thoughts; the wheel scrolls
        self.busy_label = ""
        self.busy_since = 0.0
        self._wrapped: list[tuple[str, str]] | None = None
        self._wrapped_w = -1
        self._stdscr = None
        self._pairs: dict[str, int] = {}
        self.on_submit = None  # set by the app
        self.on_interrupt = None
        self.quit = False
        self._last_esc = 0.0
        self._last_sigint = 0.0
        self._pending: list = []
        self._approval: dict | None = None
        self._mouse: dict | None = None
        self.sel_from: tuple[int, int] | None = None   # (wrapped line, column)
        self.sel_to: tuple[int, int] | None = None
        self._dragging = False
        self.input_sel: tuple[int, int] | None = None  # selection inside the input line
        self._input_anchor = 0
        self._dragging_input = False
        self._input_scroll = 0

    # -- output ----------------------------------------------------------

    BLOCK = "\x00block"

    def line(self, text: str = "", style: str = "") -> None:
        """Thread-safe: worker threads may call this while the UI redraws."""
        self.pending.put((style, text))

    def mark_block(self, kind: str) -> None:
        """Record where a new message starts: yours, a reply, a tool call, a thought."""
        self.pending.put((self.BLOCK, kind))

    def _drain(self) -> bool:
        got = False
        while True:
            try:
                style, text = self.pending.get_nowait()
            except queue.Empty:
                break
            if style == self.BLOCK:
                self.blocks.append({"start": len(self.raw), "kind": text})
                continue
            self.raw.append((style, text))
            got = True
        if got:
            if len(self.raw) > self.MAX_LINES:
                dropped = len(self.raw) - self.MAX_LINES
                del self.raw[:dropped]
                for b in self.blocks:
                    b["start"] -= dropped
                self.blocks = [b for b in self.blocks if b["start"] >= 0]
            self._wrapped = None
        return got

    def width(self) -> int:
        if self._stdscr is None:
            return 100
        return max(40, self._stdscr.getmaxyx()[1])

    def busy(self, label: str = "thinking") -> None:
        self.busy_label = label
        if not self.busy_since:
            self.busy_since = time.time()

    def idle(self) -> None:
        self.busy_label = ""
        self.busy_since = 0.0

    # -- rendering -------------------------------------------------------

    def _wrap(self, w: int) -> list[tuple[str, str]]:
        if self._wrapped is not None and self._wrapped_w == (w, self.show_thinking):
            return self._wrapped
        out: list[tuple[str, str]] = []
        self._raw_map = []
        self._wrap_to_raw: list[int] = []
        for raw_idx, (style, text) in enumerate(self.raw):
            self._raw_map.append(len(out))
            while len(self._wrap_to_raw) < len(out):
                self._wrap_to_raw.append(max(0, raw_idx - 1))
            if style == "thinking" and not self.show_thinking:
                continue
            if not text:
                out.append((style, ""))
                continue
            indent = " " * (len(text) - len(text.lstrip(" ")))
            for chunk in text.split("\n"):
                if len(chunk) <= w:
                    out.append((style, chunk))
                else:
                    out.extend(
                        (style, piece)
                        for piece in textwrap.wrap(
                            chunk, width=w, subsequent_indent=indent + "  ",
                            drop_whitespace=False, replace_whitespace=False,
                        )
                    )
        while len(self._wrap_to_raw) < len(out):
            self._wrap_to_raw.append(max(0, len(self.raw) - 1))
        self._wrapped = out
        self._wrapped_w = (w, self.show_thinking)
        return out

    MD_INLINE = None  # compiled on first use

    def _segments(self, text: str, base):
        """Split a line into (text, attr) runs, honouring **bold**, `code`, *em*."""
        import curses
        import re as _re

        if CursesUI.MD_INLINE is None:
            CursesUI.MD_INLINE = _re.compile(r"\*\*(.+?)\*\*|`([^`]+)`|(?<![\w*])\*([^*\n]+)\*(?![\w*])")
        out, pos = [], 0
        for m in CursesUI.MD_INLINE.finditer(text):
            if m.start() > pos:
                out.append((text[pos : m.start()], base))
            if m.group(1) is not None:
                out.append((m.group(1), base | curses.A_BOLD))
            elif m.group(2) is not None:
                code = base
                pair = self._pairs.get("green")
                if pair:
                    try:
                        code = curses.color_pair(pair)
                    except curses.error:
                        code = base
                out.append((m.group(2), code | curses.A_BOLD))
            else:
                out.append((m.group(3), base | curses.A_UNDERLINE))
            pos = m.end()
        if pos < len(text):
            out.append((text[pos:], base))
        return out or [(text, base)]

    def _drag_span(self, line_index: int, length: int):
        """Columns of `line_index` covered by the current drag selection."""
        if not self.sel_from or not self.sel_to:
            return None
        (l1, c1), (l2, c2) = sorted([self.sel_from, self.sel_to])
        if not (l1 <= line_index <= l2):
            return None
        start = c1 if line_index == l1 else 0
        finish = c2 if line_index == l2 else length
        return start, min(finish, length)

    def _attr(self, style: str):
        import curses

        if style == "bold":
            return curses.A_BOLD
        if style in ("dim", "thinking"):
            return curses.A_DIM
        if style == "code":
            pair = self._pairs.get("green")
            return curses.color_pair(pair) if pair else curses.A_NORMAL
        if style == "thought":
            pair = self._pairs.get("cyan")
            return (curses.color_pair(pair) if pair else curses.A_NORMAL) | curses.A_DIM
        pair = self._pairs.get(style)
        return curses.color_pair(pair) if pair else curses.A_NORMAL

    def draw(self) -> None:
        import curses

        stdscr = self._stdscr
        h, w = stdscr.getmaxyx()
        body = max(1, h - 2)
        lines = self._wrap(w)

        max_scroll = max(0, len(lines) - body)
        self.scroll = min(self.scroll, max_scroll)
        end = len(lines) - self.scroll
        view = lines[max(0, end - body) : end]

        hi_from = hi_to = -1
        if self.select_idx is not None and getattr(self, "_raw_map", None):
            start, end_raw = self.block_range(self.select_idx)
            if start < len(self._raw_map):
                hi_from = self._raw_map[start]
                hi_to = self._raw_map[end_raw] if end_raw < len(self._raw_map) else len(lines)

        stdscr.erase()
        for i, (style, text) in enumerate(view):
            attr = self._attr(style)
            absolute = max(0, end - body) + i
            drag_span = self._drag_span(absolute, len(text))
            if hi_from <= absolute < hi_to:
                attr = curses.A_REVERSE | (curses.A_BOLD if style == "magenta" else 0)
                text = text.ljust(w - 1)
            try:
                if hi_from <= absolute < hi_to or style in ("dim", "thinking", "code"):
                    stdscr.addnstr(i, 0, text, w - 1, attr)
                else:
                    col = 0
                    for chunk, chunk_attr in self._segments(text, attr):
                        if col >= w - 1:
                            break
                        stdscr.addnstr(i, col, chunk, w - 1 - col, chunk_attr)
                        col += len(chunk)
                if drag_span:
                    a, b = drag_span
                    if b > a:
                        stdscr.addnstr(i, a, text[a:b], min(b - a, max(0, w - 1 - a)),
                                       curses.A_REVERSE)
            except curses.error:
                pass

        # status bar
        if self.busy_label:
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            spin = frames[int(time.time() * 11) % len(frames)]
            left = f"{spin} {self.busy_label} {int(time.time() - self.busy_since)}s"
            if self.has_thinking:
                verb = "hide" if self.show_thinking else "show"
                how = "click here" if self.mouse_on else "Ctrl-T"
                left += f"  ·  {how} to {verb} reasoning"
        elif self._approval:
            left = (f"◇ {self._approval['summary']}?  "
                    "y allow once · a allow for the session · n decline")
        elif self.select_idx is not None:
            kind = self.blocks[self.select_idx]["kind"] if self.blocks else "?"
            left = (
                f"select {self.select_idx + 1}/{len(self.blocks)} ({kind})  ·  "
                "↑↓ choose · y copy · Esc exit"
            )
        else:
            left = self.notice or self.status or "ready"
            if self.has_thinking and not self.notice:
                verb = "hide" if self.show_thinking else "show"
                how = "click" if self.mouse_on else "Ctrl-T"
                left += f"  ·  {how} to {verb} reasoning"
        right = f"↑{self.scroll}" if self.scroll else ""
        bar = f" {left}".ljust(max(0, w - 1 - len(right))) + right
        try:
            stdscr.addnstr(h - 2, 0, bar[: w - 1], w - 1, curses.A_REVERSE)
        except curses.error:
            pass

        # input line
        prompt_attr = self._attr("magenta") | curses.A_BOLD
        try:
            stdscr.addnstr(h - 1, 0, self.PROMPT, w - 1, prompt_attr)
        except curses.error:
            pass
        avail = w - len(self.PROMPT) - 1
        start = max(0, self.cursor - avail + 1)
        self._input_scroll = start
        visible = self.buffer[start : start + avail]
        try:
            stdscr.addnstr(h - 1, len(self.PROMPT), visible, avail)
            if self.input_sel:
                a, b = self.input_sel
                a, b = max(a, start), min(b, start + avail)
                if b > a:
                    stdscr.addnstr(h - 1, len(self.PROMPT) + (a - start),
                                   self.buffer[a:b], b - a, curses.A_REVERSE)
        except curses.error:
            pass
        try:
            stdscr.move(h - 1, len(self.PROMPT) + (self.cursor - start))
        except curses.error:
            pass
        stdscr.refresh()

    # -- input -----------------------------------------------------------

    def _submit(self) -> None:
        text = self.buffer.strip()
        self.buffer = ""
        self.cursor = 0
        self.input_sel = None
        self.hist_idx = None
        if not text:
            return
        if not self.history or self.history[-1] != text:
            self.history.append(text)
        if self.on_submit:
            self.on_submit(text)

    def _history(self, delta: int) -> None:
        if not self.history:
            return
        if self.hist_idx is None:
            if delta > 0:
                return
            self.draft = self.buffer
            self.hist_idx = len(self.history) - 1
        else:
            self.hist_idx += delta
            if self.hist_idx >= len(self.history):
                self.hist_idx = None
                self.buffer = self.draft
                self.cursor = len(self.buffer)
                return
            self.hist_idx = max(0, self.hist_idx)
        self.buffer = self.history[self.hist_idx]
        self.cursor = len(self.buffer)

    MOUSE = "\x00mouse"
    WORD_LEFT = "\x00wordleft"
    WORD_RIGHT = "\x00wordright"

    CSI_KEYS = {
        "A": "KEY_UP", "B": "KEY_DOWN", "C": "KEY_RIGHT", "D": "KEY_LEFT",
        "H": "KEY_HOME", "F": "KEY_END", "5~": "KEY_PPAGE", "6~": "KEY_NPAGE",
        "3~": "KEY_DC", "1;2A": "KEY_SR", "1;2B": "KEY_SF",
    }
    # Option/Alt + ← →  and Ctrl + ← →  in the common terminals
    CSI_WORD = {
        "1;3D": WORD_LEFT, "1;3C": WORD_RIGHT,
        "1;5D": WORD_LEFT, "1;5C": WORD_RIGHT,
        "1;9D": WORD_LEFT, "1;9C": WORD_RIGHT,
        "5D": WORD_LEFT, "5C": WORD_RIGHT,
    }

    @staticmethod
    def _parse_sgr(report: str, final: str):
        """'0;42;7' + 'M' -> {'button': 0, 'col': 41, 'row': 6, 'pressed': True}"""
        parts = report.split(";")
        if len(parts) != 3:
            return None
        try:
            button, col, row = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            return None
        return {"button": button, "col": col - 1, "row": row - 1, "pressed": final == "M"}

    def _resolve_escape(self):
        """Decode an escape sequence ourselves.

        terminfo only lists the application-mode arrows (ESC O A), so a terminal
        sending the normal-mode form (ESC [ A) would otherwise leak a bare Esc —
        which means an accidental interrupt or a dropped select mode.
        """
        import curses

        stdscr = self._stdscr
        stdscr.timeout(15)
        try:
            try:
                nxt = stdscr.get_wch()
            except curses.error:
                return "\x1b"  # nothing followed: a real Esc press
            if nxt == "\x1b":
                self._pending.append("\x1b")
                return "\x1b"
            if isinstance(nxt, str) and nxt in ("b", "B"):
                return self.WORD_LEFT   # Option+← arrives as Meta-b
            if isinstance(nxt, str) and nxt in ("f", "F"):
                return self.WORD_RIGHT  # Option+→ arrives as Meta-f
            if not isinstance(nxt, str) or nxt not in "[O":
                # Meta-<something we do not bind>: swallow it rather than
                # letting the bare character land in the input line
                return None
            body = ""
            if nxt == "[":
                try:
                    peek = stdscr.get_wch()
                except curses.error:
                    peek = None
                if peek == "<":  # SGR mouse: ESC [ < button ; col ; row M|m
                    report = ""
                    for _ in range(16):
                        try:
                            ch = stdscr.get_wch()
                        except curses.error:
                            break
                        if not isinstance(ch, str):
                            break
                        if ch in "Mm":
                            self._mouse = self._parse_sgr(report, ch)
                            return self.MOUSE if self._mouse else None
                        report += ch
                    return None
                if peek is not None:
                    body = peek if isinstance(peek, str) else ""
                    if body.isalpha() or body == "~":
                        name = self.CSI_KEYS.get(body)
                        return getattr(curses, name) if name else None
            for _ in range(8):
                try:
                    ch = stdscr.get_wch()
                except curses.error:
                    break
                if not isinstance(ch, str):
                    break
                body += ch
                if ch.isalpha() or ch == "~":
                    break
            if body in self.CSI_WORD:
                return self.CSI_WORD[body]
            name = self.CSI_KEYS.get(body)
            return getattr(curses, name) if name else None  # unknown: swallow it
        finally:
            stdscr.timeout(50)

    def _key(self, ch) -> None:
        import curses

        if self._answer_approval(ch):
            return

        if isinstance(ch, str):
            code = ord(ch) if len(ch) == 1 else -1
        else:
            code = ch

        if self.select_idx is not None:
            if ch in (curses.KEY_UP, "k"):
                self.move_selection(-1)
            elif ch in (curses.KEY_DOWN, "j"):
                self.move_selection(1)
            elif ch in ("y", "\r", "\n", curses.KEY_ENTER, 10, 13):
                self.copy_selection()
            elif ch == "t":
                self.toggle_thinking()
                self._show_selection()
            elif ch == curses.KEY_PPAGE:
                self.move_selection(-5)
            elif ch == curses.KEY_NPAGE:
                self.move_selection(5)
            elif ch == self.MOUSE:
                pass  # fall through to the mouse handler below
            elif code == 27 or ch in ("q", "\x16"):
                self.exit_select()
                return
            else:
                return
            if ch != self.MOUSE:
                return

        if ch == "\x16":  # ctrl-v: highlight messages
            self.enter_select()
            return

        if code == 27:  # Esc — twice in a second cancels the running turn
            now = time.time()
            if now - self._last_esc <= 1.0:
                self._last_esc = 0.0
                if self.busy_label and self.on_interrupt:
                    self.on_interrupt()
            else:
                self._last_esc = now
            return
        self._last_esc = 0.0

        if ch in (curses.KEY_ENTER, "\n", "\r", 10, 13):
            self._submit()
        elif ch in (curses.KEY_BACKSPACE, "\x7f", "\b", 127, 8):
            if self.drop_input_selection():
                pass
            elif self.cursor:
                self.buffer = self.buffer[: self.cursor - 1] + self.buffer[self.cursor :]
                self.cursor -= 1
        elif ch == curses.KEY_DC:
            if not self.drop_input_selection():
                self.buffer = self.buffer[: self.cursor] + self.buffer[self.cursor + 1 :]
        elif ch == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
        elif ch == curses.KEY_RIGHT:
            self.cursor = min(len(self.buffer), self.cursor + 1)
        elif ch == self.WORD_LEFT:
            i = self.cursor
            while i > 0 and self.buffer[i - 1].isspace():
                i -= 1
            while i > 0 and not self.buffer[i - 1].isspace():
                i -= 1
            self.cursor = i
        elif ch == self.WORD_RIGHT:
            i, n = self.cursor, len(self.buffer)
            while i < n and self.buffer[i].isspace():
                i += 1
            while i < n and not self.buffer[i].isspace():
                i += 1
            self.cursor = i
        elif ch in (curses.KEY_HOME, "\x01"):
            self.cursor = 0
        elif ch in (curses.KEY_END, "\x05"):
            self.cursor = len(self.buffer)
        elif ch == curses.KEY_UP:
            self._history(-1)
        elif ch == curses.KEY_DOWN:
            self._history(1)
        elif ch == curses.KEY_PPAGE:
            self.scroll += max(1, self._stdscr.getmaxyx()[0] - 3)
        elif ch == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - max(1, self._stdscr.getmaxyx()[0] - 3))
        elif ch == curses.KEY_SR:  # shift-up
            self.scroll += 1
        elif ch == curses.KEY_SF:  # shift-down
            self.scroll = max(0, self.scroll - 1)
        elif ch == "\x0b":  # ctrl-k
            self.buffer = self.buffer[: self.cursor]
        elif ch == "\x15":  # ctrl-u
            self.buffer = self.buffer[self.cursor :]
            self.cursor = 0
        elif ch == "\x17":  # ctrl-w
            left = self.buffer[: self.cursor].rstrip()
            cut = left.rfind(" ") + 1
            self.buffer = self.buffer[:cut] + self.buffer[self.cursor :]
            self.cursor = cut
        elif ch == "\x03":  # ctrl-c
            if self.busy_label and self.on_interrupt and time.time() - self._last_sigint > 2:
                self._last_sigint = time.time()
                self.on_interrupt()
            else:
                self.quit = True
        elif ch == "\x04":  # ctrl-d
            self.quit = True
        elif ch == "\x0c":  # ctrl-l
            self.scroll = 0
        elif ch == self.MOUSE:
            self._handle_mouse()
        elif ch == curses.KEY_RESIZE:
            self._wrapped = None
        elif isinstance(ch, str) and ch.isprintable():
            self.drop_input_selection()
            self.buffer = self.buffer[: self.cursor] + ch + self.buffer[self.cursor :]
            self.cursor += len(ch)

    # -- modals ----------------------------------------------------------

    # -- selecting messages ----------------------------------------------

    def block_range(self, idx: int) -> tuple[int, int]:
        """(first, last+1) raw-line indices of block idx."""
        start = self.blocks[idx]["start"]
        end = self.blocks[idx + 1]["start"] if idx + 1 < len(self.blocks) else len(self.raw)
        return start, end

    def block_text(self, idx: int) -> str:
        start, end = self.block_range(idx)
        keep = [t for st, t in self.raw[start:end] if st != "thinking" or self.show_thinking]
        return "\n".join(keep).rstrip()

    def enter_select(self) -> None:
        if not self.blocks:
            self.notice = "nothing to select yet"
            return
        self.select_idx = len(self.blocks) - 1  # the current message
        self.notice = ""
        self._show_selection()

    def exit_select(self) -> None:
        self.select_idx = None
        self.scroll = 0
        self.notice = ""

    def move_selection(self, delta: int) -> None:
        if self.select_idx is None:
            return
        self.select_idx = max(0, min(len(self.blocks) - 1, self.select_idx + delta))
        self._show_selection()

    def _show_selection(self) -> None:
        """Scroll so the highlighted message is on screen."""
        if self.select_idx is None or self._stdscr is None:
            return
        lines = self._wrap(self.width())
        raw_map = getattr(self, "_raw_map", [])
        start, end = self.block_range(self.select_idx)
        if not raw_map or start >= len(raw_map):
            return
        top = raw_map[start]
        bottom = raw_map[end] if end < len(raw_map) else len(lines)
        body = max(1, self._stdscr.getmaxyx()[0] - 2)
        # keep the block's first line visible, showing as much of it as fits
        want_end = min(len(lines), max(bottom, top + body))
        self.scroll = max(0, len(lines) - want_end)

    def copy_selection(self) -> None:
        import subprocess

        if self.select_idx is None:
            return
        text = self.block_text(self.select_idx)
        if not text.strip():
            self.notice = "nothing to copy"
            return
        try:
            subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=10)
            self.notice = f"copied {len(text.splitlines())} lines to the clipboard"
        except (OSError, subprocess.SubprocessError):
            path = "/tmp/qgis-agent-copy.txt"
            try:
                with open(path, "w") as fh:
                    fh.write(text)
                self.notice = f"no clipboard tool — saved to {path}"
            except OSError as exc:
                self.notice = f"could not copy: {exc}"

    WHEEL_UP, WHEEL_DOWN, DRAG_LEFT = 64, 65, 32

    def _screen_to_text(self, row: int, col: int) -> tuple[int, int]:
        """Screen cell -> (index into the wrapped lines, column)."""
        lines = self._wrap(self.width())
        body = max(1, self._stdscr.getmaxyx()[0] - 2)
        first = max(0, len(lines) - self.scroll - body)
        idx = max(0, min(len(lines) - 1, first + max(0, row)))
        width = len(lines[idx][1]) if idx < len(lines) else 0
        return idx, max(0, min(width, col))

    def _input_index(self, col: int) -> int:
        """Screen column on the input row -> index into the typed text."""
        return max(0, min(len(self.buffer), self._input_scroll + col - len(self.PROMPT)))

    def input_selection_text(self) -> str:
        if not self.input_sel:
            return ""
        a, b = self.input_sel
        return self.buffer[a:b]

    def drop_input_selection(self) -> bool:
        """Delete the selected text; True if anything was removed."""
        if not self.input_sel:
            return False
        a, b = self.input_sel
        self.buffer = self.buffer[:a] + self.buffer[b:]
        self.cursor = a
        self.input_sel = None
        return True

    def selected_text(self) -> str:
        if not self.sel_from or not self.sel_to:
            return ""
        lines = self._wrap(self.width())
        (l1, c1), (l2, c2) = sorted([self.sel_from, self.sel_to])
        if l1 == l2:
            return lines[l1][1][c1:c2] if l1 < len(lines) else ""
        out = [lines[l1][1][c1:]]
        out += [lines[i][1] for i in range(l1 + 1, min(l2, len(lines)))]
        if l2 < len(lines):
            out.append(lines[l2][1][:c2])
        return "\n".join(out)

    def copy_text(self, text: str) -> None:
        import subprocess

        if not text.strip():
            return
        try:
            subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=10)
            chars = len(text)
            self.notice = f"copied {chars} character{'s' if chars != 1 else ''}"
        except (OSError, subprocess.SubprocessError):
            self.notice = "no clipboard tool available"

    def _handle_mouse(self) -> None:
        event = self._mouse
        self._mouse = None
        if not event:
            return
        button, row, col, pressed = event["button"], event["row"], event["col"], event["pressed"]
        height = self._stdscr.getmaxyx()[0]

        if button == self.WHEEL_UP:
            self.scroll += 3
            return
        if button == self.WHEEL_DOWN:
            self.scroll = max(0, self.scroll - 3)
            return

        if button == self.DRAG_LEFT and self._dragging_input:   # selecting in the input line
            self.cursor = self._input_index(col)
            lo, hi = sorted((self._input_anchor, self.cursor))
            self.input_sel = (lo, hi) if hi > lo else None
            return

        if button == self.DRAG_LEFT and self._dragging:     # dragging with button held
            if row < height - 2:
                self.sel_to = self._screen_to_text(row, col)
            elif row >= height - 2 and self.scroll > 0:      # dragged past the bottom
                self.scroll = max(0, self.scroll - 1)
            return

        if button != 0:
            return

        if pressed:
            if row == height - 1:            # the input line
                self.cursor = self._input_index(col)
                self._input_anchor = self.cursor
                self.input_sel = None
                self._dragging_input = True
                return
            if row >= height - 2:
                if row == height - 2:
                    self.toggle_thinking()
                return
            self.sel_from = self.sel_to = self._screen_to_text(row, col)
            self._dragging = True
            return

        # button released
        if self._dragging_input:
            self._dragging_input = False
            if self.input_sel:
                self.copy_text(self.input_selection_text())
            return
        self._dragging = False
        if self.sel_from and self.sel_to and self.sel_from != self.sel_to:
            self.copy_text(self.selected_text())
        else:
            self.sel_from = self.sel_to = None
            if row < height - 2:
                self._click_line(row)

    def _click_line(self, row: int) -> None:
        """Clicking a 'thought' header expands or collapses the reasoning."""
        lines = self._wrap(self.width())
        body = max(1, self._stdscr.getmaxyx()[0] - 2)
        end = len(lines) - self.scroll
        view_start = max(0, end - body)
        idx = view_start + row
        if 0 <= idx >= len(lines):
            return
        raw_map = getattr(self, "_raw_map", [])
        if self.select_idx is not None and raw_map:
            # pick whichever message owns the clicked line
            for b in range(len(self.blocks) - 1, -1, -1):
                start, _ = self.block_range(b)
                if start < len(raw_map) and raw_map[start] <= idx:
                    self.select_idx = b
                    self._show_selection()
                    return
            return
        if 0 <= idx < len(lines) and lines[idx][0] == "thought":
            self.toggle_thinking_anchored(idx, row)


    def _set_mouse(self, on: bool) -> None:
        """Enable X11 button reporting with SGR encoding, and parse it ourselves.

        curses.mousemask is useless here: this ncurses build has no
        BUTTON5_PRESSED, so wheel-down never arrives. Asking the terminal
        directly gives both wheel directions and exact click coordinates.
        """
        sys.stdout.write(
            "\033[?1000h\033[?1002h\033[?1006h" if on else "\033[?1006l\033[?1002l\033[?1000l"
        )
        sys.stdout.flush()

    def toggle_thinking(self) -> None:
        self.show_thinking = not self.show_thinking
        self._wrapped = None
        if self.show_thinking and not self.has_thinking:
            self.line("  (no reasoning yet — it appears here as the model thinks)", "dim")

    def ask(self, question: str, secret: bool = False) -> str:
        """Blocking single-line prompt in the status bar (UI thread only).

        With secret=True the text is echoed as dots and never enters the
        transcript, the input history or the log.
        """
        import curses

        stdscr = self._stdscr
        buf = ""
        stdscr.timeout(-1)
        try:
            while True:
                h, w = stdscr.getmaxyx()
                shown = ("•" * len(buf)) if secret else buf
                line = f" {question} {shown}"
                try:
                    stdscr.addnstr(h - 2, 0, line.ljust(w - 1)[: w - 1], w - 1, curses.A_REVERSE)
                    stdscr.move(h - 2, min(w - 2, len(line)))
                except curses.error:
                    pass
                stdscr.refresh()
                try:
                    ch = stdscr.get_wch()
                except (curses.error, KeyboardInterrupt):
                    return ""
                if ch in ("\n", "\r", curses.KEY_ENTER, 10, 13):
                    return buf.strip()
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\b", 127, 8):
                    buf = buf[:-1]
                elif ch == "\x1b":
                    return ""
                elif isinstance(ch, str) and ch.isprintable():
                    buf += ch
        finally:
            stdscr.timeout(50)

    def choose(self, question: str, options: list[str]) -> int:
        """Numbered chooser in the status bar; returns the index or -1."""
        for i, option in enumerate(options, start=1):
            self.line(f"  {i:>2}. {option}")
        self._drain()
        self.draw()
        answer = self.ask(f"{question} (1-{len(options)}, Esc to cancel):")
        if not answer.isdigit() or not (1 <= int(answer) <= len(options)):
            return -1
        return int(answer) - 1

    def approve(self, summary: str, tool: str) -> str:
        """Ask permission for one action. Returns allow / session / deny.

        Called from the approval thread, so the answer is collected by the UI
        loop and handed back here.
        """
        import threading

        answered = threading.Event()
        self._approval = {"summary": summary, "tool": tool, "answer": None, "event": answered}
        self.line(f"◇ {summary}?", "yellow")
        answered.wait(timeout=600)
        answer = (self._approval or {}).get("answer") or "deny"
        self._approval = None
        self.line({"allow": "  allowed once", "session": "  allowed for this session",
                   "deny": "  declined"}[answer], "dim")
        return answer

    def _answer_approval(self, key) -> bool:
        """Handle a keypress while an approval is pending. True if consumed."""
        pending = self._approval
        if not pending or pending.get("answer"):
            return False
        choice = {"y": "allow", "\n": "allow", "\r": "allow", "a": "session",
                  "n": "deny", "\x1b": "deny", "d": "deny"}.get(
            key if isinstance(key, str) else "", None)
        if choice is None:
            return True  # swallow anything else while we wait
        pending["answer"] = choice
        pending["event"].set()
        return True

    def confirm(self, question: str) -> bool:
        """Blocking y/n in the status bar (called from the UI thread only)."""
        import curses

        stdscr = self._stdscr
        h, w = stdscr.getmaxyx()
        prompt = f" {question} [y/N] "
        stdscr.addnstr(h - 2, 0, prompt.ljust(w - 1)[: w - 1], w - 1, curses.A_REVERSE)
        stdscr.refresh()
        stdscr.timeout(-1)
        try:
            answer = stdscr.get_wch()
        except Exception:
            answer = ""
        stdscr.timeout(50)
        return isinstance(answer, str) and answer.lower() == "y"

    def browse(self, start):
        """Run the folder picker on our own screen, then restore."""
        import qgis_browser

        result = qgis_browser._loop(self._stdscr, start)
        self._stdscr.timeout(50)
        self._wrapped = None
        return result

    # -- loop ------------------------------------------------------------

    def run(self, setup) -> None:
        import curses

        def claim_control_keys():
            """Stop the tty eating ^V (literal-next), ^T (status) and ^O (discard).

            cbreak leaves IEXTEN on, so those never reach the app otherwise.
            Returns the previous settings for restoration.
            """
            import termios

            fd = sys.stdin.fileno()
            try:
                saved = termios.tcgetattr(fd)
            except termios.error:
                return None
            attrs = termios.tcgetattr(fd)
            attrs[3] &= ~termios.IEXTEN
            disabled = getattr(termios, "_POSIX_VDISABLE", 0) or 0
            for name in ("VLNEXT", "VSTATUS", "VDISCARD"):
                idx = getattr(termios, name, None)
                if idx is not None:
                    try:
                        attrs[6][idx] = disabled
                    except (IndexError, TypeError):
                        pass
            try:
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            except termios.error:
                return saved
            return saved

        def main(stdscr):
            self._stdscr = stdscr
            try:
                curses.start_color()
                curses.use_default_colors()
                for i, name in enumerate(("red", "green", "yellow", "magenta", "cyan"), start=1):
                    colour = {
                        "red": curses.COLOR_RED,
                        "green": curses.COLOR_GREEN,
                        "yellow": curses.COLOR_YELLOW,
                        "magenta": curses.COLOR_MAGENTA,
                        "cyan": curses.COLOR_CYAN,
                    }[name]
                    curses.init_pair(i, colour, -1)
                    self._pairs[name] = i
            except curses.error:
                pass
            try:  # otherwise ncurses waits ~1s to see if Esc starts a sequence
                curses.set_escdelay(25)
            except (AttributeError, curses.error):
                pass
            stdscr.timeout(50)
            stdscr.keypad(True)
            self._set_mouse(self.mouse_on)
            try:
                curses.curs_set(1)
            except curses.error:
                pass

            saved_term = claim_control_keys()
            try:
                self._loop(setup)
            except KeyboardInterrupt:
                self.quit = True
            finally:
                self._set_mouse(False)
                if saved_term is not None:
                    import termios

                    try:
                        # TCSANOW, not TCSADRAIN: draining can block for ever if the
                        # far end of the terminal has stopped reading
                        termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, saved_term)
                    except termios.error:
                        pass

        curses.wrapper(main)

    def _loop(self, setup) -> None:
        import curses

        stdscr = self._stdscr
        if True:
            setup()
            while not self.quit:
                dirty = self._drain()
                if self._pending:
                    ch = self._pending.pop(0)
                else:
                    try:
                        ch = stdscr.get_wch()
                    except curses.error:
                        ch = None
                    except KeyboardInterrupt:
                        ch = "\x03"
                    if ch == "\x1b":
                        ch = self._resolve_escape()
                if ch is not None:
                    self._key(ch)
                    dirty = True
                if dirty or self.busy_label:
                    self.draw()
