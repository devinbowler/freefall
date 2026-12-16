"""Finding and opening the user's files without clicking through folders.

``find_files`` asks the Windows Search index first (it answers in a fraction of a
second and covers the user's folders, OneDrive and SharePoint libraries), then, if
that finds little, walks the user's folders and other drives by name for a few
seconds. ``open_path`` opens a document in its usual app, or a folder in File
Explorer. Neither runs programs: a program is started with ``open_app``.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import time
from collections import deque
from pathlib import Path

from .computer import InputError

log = logging.getLogger("voicepilot.files")

INDEX_TIMEOUT_S = 4.0
WALK_BUDGET_S = 4.0
MAX_RESULTS = 25

# Folders a person never means when they ask for "my file".
_SKIP_DIRS = {
    "$recycle.bin", "system volume information", "windows", "program files",
    "program files (x86)", "programdata", "appdata", "node_modules", ".git", ".venv",
    "venv", "__pycache__", ".cache", ".npm", ".nuget", "site-packages", "winsxs",
}
# Opening these would run code. Programs are started with open_app instead.
_RUNNABLE = {
    ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf",
    ".wsh", ".msi", ".msp", ".scr", ".hta", ".jar", ".reg", ".lnk", ".url", ".pif", ".cpl",
    ".msc", ".appref-ms", ".application", ".py", ".pyw", ".sh",
}


def _words(query: str) -> list[str]:
    return [w for w in re.split(r"[\s_\-.,]+", query.lower()) if w]


def _matches(name: str, words: list[str]) -> bool:
    flat = name.lower()
    return all(w in flat for w in words)


# ------------------------------------------------------------------- the index

def _search_index(words: list[str], folders_only: bool, limit: int) -> list[tuple[str, bool]]:
    """(path, is_folder) from the Windows Search index, newest first."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    conn = win32com.client.Dispatch("ADODB.Connection")
    conn.CommandTimeout = int(INDEX_TIMEOUT_S)
    conn.Open("Provider=Search.CollatorDSO;Extended Properties='Application=Windows';")
    try:
        conditions = []
        for word in words:
            safe = word.replace("'", "''").replace("%", "").replace("[", "").replace("_", " ")
            conditions.append(f"System.FileName LIKE '%{safe}%'")
        if folders_only:
            conditions.append("System.ItemType = 'Directory'")
        sql = (f"SELECT TOP {int(limit)} System.ItemPathDisplay, System.ItemType "
               f"FROM SystemIndex WHERE {' AND '.join(conditions)} "
               "ORDER BY System.DateModified DESC")
        rs = win32com.client.Dispatch("ADODB.Recordset")
        rs.Open(sql, conn)
        found: list[tuple[str, bool]] = []
        try:
            while not rs.EOF:
                path = rs.Fields.Item(0).Value
                kind = (rs.Fields.Item(1).Value or "")
                if path and "://" not in path:
                    found.append((str(path), kind == "Directory"))
                rs.MoveNext()
        finally:
            rs.Close()
        return found
    finally:
        conn.Close()


# -------------------------------------------------------------------- the walk

def _roots() -> list[Path]:
    """Where to walk: the user's own folder first, then every other drive."""
    roots = [Path.home()]
    try:
        import win32api
        import win32file
        for drive in win32api.GetLogicalDriveStrings().split("\0"):
            if not drive or drive[0].upper() == Path.home().drive[:1].upper():
                continue
            # 2 removable, 3 fixed, 4 network; skip CD drives and unmounted ones.
            if win32file.GetDriveType(drive) in (2, 3, 4) and os.path.isdir(drive):
                roots.append(Path(drive))
    except Exception as err:
        log.info("could not list drives: %s", err)
    return roots


def _walk(words: list[str], folders_only: bool, limit: int,
          skip: set[str]) -> list[tuple[str, bool]]:
    """Breadth-first by name, shallow folders first, within WALK_BUDGET_S."""
    deadline = time.monotonic() + WALK_BUDGET_S
    found: list[tuple[str, bool]] = []
    queue: deque[str] = deque(str(r) for r in _roots())
    while queue and time.monotonic() < deadline and len(found) < limit:
        folder = queue.popleft()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if name.lower() in _SKIP_DIRS or name.startswith("."):
                            continue
                        queue.append(entry.path)
                    elif folders_only:
                        continue
                    if _matches(name, words) and entry.path.lower() not in skip:
                        found.append((entry.path, is_dir))
                        if len(found) >= limit:
                            break
        except OSError:
            continue
    return found


# ------------------------------------------------------------------- the tools

def _describe(path: str, is_folder: bool) -> str:
    if is_folder:
        return f"[folder] {path}"
    try:
        stat = os.stat(path)
        when = dt.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d")
        size = stat.st_size
        human = (f"{size / 1e6:.1f} MB" if size >= 1e6 else f"{max(size // 1000, 1)} KB")
        return f"[file] {path}  (modified {when}, {human})"
    except OSError:
        return f"[file] {path}"


def find_files(query: str, folders_only: bool = False, limit: int = MAX_RESULTS) -> str:
    """Files and folders whose names contain every word of ``query``."""
    words = _words(query)
    if not words:
        raise InputError("say what to look for, e.g. 'annual report 2024'")
    limit = max(1, min(int(limit), 50))
    started = time.monotonic()
    found: list[tuple[str, bool]] = []
    try:
        found = _search_index(words, folders_only, limit)
    except Exception as err:          # the Search service may be off or still indexing
        log.info("Windows Search index unavailable: %s", err)
    if len(found) < 3:
        seen = {p.lower() for p, _ in found}
        found += _walk(words, folders_only, limit - len(found), seen)
    took = time.monotonic() - started
    log.info("find_files %r: %d result(s) in %.2fs", query, len(found), took)
    if not found:
        return (f"Nothing named like {query!r} was found in your folders or drives. Try "
                "fewer or different words, or part of the name.")
    lines = [f"{len(found)} match(es) for {query!r}, newest first where known:"]
    lines += [_describe(path, is_folder) for path, is_folder in found[:limit]]
    return "\n".join(lines)


def open_path(path: str) -> str:
    """Open a document in its usual app, or a folder in File Explorer."""
    target = os.path.expandvars(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isabs(target):
        raise InputError("give the full path, as find_files returned it")
    if not os.path.exists(target):
        raise InputError(f"{target!r} does not exist; use find_files to look for it")
    if os.path.isfile(target) and Path(target).suffix.lower() in _RUNNABLE:
        raise InputError("that file is a program or script, which open_path will not run; "
                         "use open_app for programs")
    os.startfile(target)        # noqa: S606 - documents and folders only (checked above)
    kind = "folder" if os.path.isdir(target) else "file"
    return f"Opened the {kind} {target}."
