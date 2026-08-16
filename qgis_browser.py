"""Full-screen directory picker used by /move.

curses when there is a real terminal, a numbered prompt when there isn't.
"""

from __future__ import annotations

import os
from pathlib import Path

SPATIAL_SUFFIXES = {
    ".gpkg", ".shp", ".geojson", ".json", ".kml", ".kmz", ".gml", ".csv", ".tif",
    ".tiff", ".vrt", ".asc", ".img", ".nc", ".las", ".laz", ".copc", ".fgb",
    ".parquet", ".qgs", ".qgz", ".gpx", ".dxf", ".sqlite", ".mbtiles", ".dem",
}

HELP = "↑↓ move   ⏎ open   s select   n new folder   h hidden   ~ home   q cancel"


def scan(path: Path, show_hidden: bool) -> tuple[list[Path], int]:
    """(subdirectories, count of spatial files in this directory)."""
    dirs: list[Path] = []
    spatial = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                if not show_hidden and entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        dirs.append(Path(entry.path))
                    elif Path(entry.name).suffix.lower() in SPATIAL_SUFFIXES:
                        spatial += 1
                except OSError:
                    continue
    except (PermissionError, FileNotFoundError):
        pass
    dirs.sort(key=lambda p: p.name.lower())
    return dirs, spatial


def _loop(stdscr, start: Path) -> Path | None:
    import curses

    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)

    current = start.resolve()
    show_hidden = False
    idx = 0
    top = 0
    message = ""

    while True:
        dirs, spatial = scan(current, show_hidden)
        rows: list[tuple[str, Path | None]] = [("../", current.parent)] if current.parent != current else []
        rows += [(d.name + "/", d) for d in dirs]
        idx = max(0, min(idx, len(rows) - 1)) if rows else 0

        h, w = stdscr.getmaxyx()
        body = max(1, h - 6)
        if idx < top:
            top = idx
        elif idx >= top + body:
            top = idx - body + 1

        stdscr.erase()
        title = "Select a workspace folder"
        stdscr.addnstr(0, 0, title.ljust(w - 1), w - 1, curses.A_BOLD | curses.A_REVERSE)
        stdscr.addnstr(1, 0, str(current), w - 1)
        counts = f"{len(dirs)} folders · {spatial} spatial file(s) here"
        stdscr.addnstr(2, 0, counts, w - 1, curses.A_DIM)

        if not rows:
            stdscr.addnstr(4, 2, "(no subfolders)", w - 3, curses.A_DIM)
        for i, (label, _) in enumerate(rows[top : top + body]):
            y = 4 + i
            if y >= h - 2:
                break
            attr = curses.A_REVERSE if (top + i) == idx else curses.A_NORMAL
            stdscr.addnstr(y, 2, label.ljust(w - 4), w - 4, attr)

        stdscr.addnstr(h - 2, 0, (message or HELP)[: w - 1], w - 1, curses.A_DIM)
        stdscr.refresh()

        try:
            key = stdscr.getch()
        except KeyboardInterrupt:
            return None
        message = ""

        if key in (curses.KEY_UP, ord("k")):
            idx = max(0, idx - 1)
        elif key in (curses.KEY_DOWN, ord("j")):
            idx = min(len(rows) - 1, idx + 1) if rows else 0
        elif key == curses.KEY_PPAGE:
            idx = max(0, idx - body)
        elif key == curses.KEY_NPAGE:
            idx = min(max(0, len(rows) - 1), idx + body)
        elif key == curses.KEY_HOME:
            idx = 0
        elif key == curses.KEY_END:
            idx = max(0, len(rows) - 1)
        elif key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")):
            if rows:
                target = rows[idx][1]
                if target and os.access(target, os.R_OK):
                    current, idx, top = target.resolve(), 0, 0
                else:
                    message = "cannot open that folder"
        elif key in (curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127):
            if key == ord("h"):
                show_hidden = not show_hidden
                idx, top = 0, 0
            elif current.parent != current:
                current, idx, top = current.parent, 0, 0
        elif key in (ord("s"), ord("S")):
            return current
        elif key == ord("~"):
            current, idx, top = Path.home(), 0, 0
        elif key in (ord("n"), ord("N")):
            curses.echo()
            stdscr.addnstr(h - 1, 0, "new folder name: ".ljust(w - 1), w - 1)
            stdscr.refresh()
            try:
                name = stdscr.getstr(h - 1, 17, 80).decode().strip()
            except Exception:
                name = ""
            curses.noecho()
            if name:
                try:
                    (current / name).mkdir(parents=True, exist_ok=True)
                    message = f"created {name}/"
                except OSError as exc:
                    message = f"could not create: {exc}"
        elif key in (ord("q"), ord("Q"), 27):
            return None
        elif key == curses.KEY_RESIZE:
            continue


def prompt_directory(start: Path) -> Path | None:
    """Numbered fallback for when curses is unavailable."""
    current = start.resolve()
    while True:
        dirs, spatial = scan(current, False)
        print(f"\n  {current}  ({spatial} spatial files)")
        print("   0) .. parent")
        for i, d in enumerate(dirs[:40], start=1):
            print(f"  {i:2}) {d.name}/")
        try:
            choice = input("  number to open, 's' to select this folder, 'q' to cancel: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if choice.lower() in ("q", ""):
            return None
        if choice.lower() == "s":
            return current
        if choice == "0":
            current = current.parent
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(dirs[:40]):
            current = dirs[int(choice) - 1]


def pick_directory(start: Path) -> Path | None:
    """Browse for a directory; returns None if cancelled."""
    import sys

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return prompt_directory(start)
    try:
        import curses
    except ImportError:
        return prompt_directory(start)
    try:
        return curses.wrapper(_loop, start)
    except Exception:
        return prompt_directory(start)
