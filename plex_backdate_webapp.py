#!/usr/bin/env python3
"""
Plex Recently Added Backdater — Self-Contained Local Web App

A zero-dependency, single-file web application for shifting the "added at"
date of movies, TV shows and music albums (and everything inside them:
seasons, episodes, tracks) in Plex Media Server's SQLite database, using the
official 'Plex SQLite' binary. Use it to push items out of "Recently Added".

Runs on Windows, macOS and Linux (including Docker). Requires Python 3.8 or
newer, standard library only.

Usage:
    python3 plex_backdate_webapp.py
    python3 plex_backdate_webapp.py --port 8765 --no-browser
    python3 plex_backdate_webapp.py --db /path/to/com.plexapp.plugins.library.db --sqlite "/path/to/Plex SQLite"

Linux: Plex's files belong to the 'plex' user, so run the app as that user:
    sudo -u plex python3 plex_backdate_webapp.py --no-browser
If started as root, the app switches to the database owner's account by itself
so every file it creates (backups, -wal/-shm) stays readable by Plex.

Headless server: keep the default 127.0.0.1 binding and use an SSH tunnel from
your desktop, then open http://127.0.0.1:8765/ locally:
    ssh -L 8765:127.0.0.1:8765 user@server
"""

from __future__ import annotations  # lets `X | None` hints work before Python 3.10

import sys

if sys.version_info < (3, 8):
    sys.exit(
        "Plex Recently Added Backdater requires Python 3.8 or newer "
        f"(this is {sys.version.split()[0]})."
    )

import argparse
from contextlib import closing
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse
import webbrowser

DEFAULT_ITEM_LIMIT = 100
DEFAULT_PAGE_SIZE = 25
DEFAULT_BACKDATE_DAYS = 365
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
SECONDS_PER_DAY = 24 * 60 * 60
MAX_SHIFT_DAYS = 365 * 50  # 50 years sanity bound

# Plex metadata_items.metadata_type values.
METADATA_TYPE_NAMES = {
    1: "movie",
    2: "show",
    3: "season",
    4: "episode",
    8: "artist",
    9: "album",
    10: "track",
}
# What can be selected: the natural "item" of each library kind. Shifting one
# also shifts everything beneath it (show -> seasons -> episodes; album -> tracks).
TOP_LEVEL_TYPES = {1: "movie", 2: "show", 9: "album"}
TOP_LEVEL_TYPES_SQL = "(" + ", ".join(str(t) for t in sorted(TOP_LEVEL_TYPES)) + ")"
LIBRARY_KIND_BY_TYPE = {1: "movies", 2: "tv", 9: "music"}

# Host header names accepted by default (guards against DNS rebinding).
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
# The write path executes this binary, so only accept Plex's own SQLite build.
ALLOWED_SQLITE_NAMES = frozenset({"plex sqlite", "plex sqlite.exe"})
# Executable name of the server process on every platform (Linux truncates
# process names to 15 characters in /proc/<pid>/comm).
PLEX_PROCESS_NAMES = frozenset({"plex media server", "plex media server.exe", "plex media serv"})

DB_RELATIVE = Path("Plex Media Server") / "Plug-in Support" / "Databases" / "com.plexapp.plugins.library.db"


# Where the most recent change is remembered so Undo survives a page reload
# or a restart of this app. main() may move it (see drop_privileges_to_db_owner).
LAST_OP_PATH = Path.home() / ".plex_backdater" / "last_op.json"


def load_last_op() -> dict | None:
    try:
        data = json.loads(LAST_OP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # Files written by older versions only handled albums.
    if "item_ids" not in data and "album_ids" in data:
        data["item_ids"] = data.pop("album_ids")
        data["item_count"] = data.pop("album_count", len(data["item_ids"]))
    required = ("db_path", "item_ids", "shift_days", "direction", "applied_at")
    if any(k not in data for k in required):
        return None
    # "now" erased the old dates, so it can only be undone with the saved ones.
    if data["direction"] == "now" and not (data.get("originals") and data.get("set_to")):
        return None
    data.setdefault("item_count", len(data["item_ids"]))
    return data


def public_op(record: dict | None) -> dict | None:
    """The saved change without its per-row dates, which can be very large."""
    if record is None:
        return None
    return {k: v for k, v in record.items() if k != "originals"}


def clear_last_op() -> None:
    try:
        LAST_OP_PATH.unlink()
    except FileNotFoundError:
        pass


def save_last_op(record: dict) -> None:
    """Writes atomically so a crash mid-write cannot leave a corrupt file."""
    LAST_OP_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LAST_OP_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    os.replace(tmp, LAST_OP_PATH)


def same_db(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return False


def is_plex_sqlite_name(path: Path) -> bool:
    return path.name.lower() in ALLOWED_SQLITE_NAMES


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Plex path & process detection
# ---------------------------------------------------------------------------

def plex_db_candidates(system: str | None = None, env: dict | None = None, home: Path | None = None) -> list[Path]:
    """Every place a Plex library database is commonly found, most likely first."""
    system = system or platform.system()
    env = os.environ if env is None else env
    home = home or Path.home()
    candidates: list[Path] = []

    # Plex's own setting for a custom data location (Linux/FreeBSD installs).
    support_dir = env.get("PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR")
    if support_dir:
        candidates.append(Path(support_dir) / DB_RELATIVE)

    # Docker images (plexinc/pms-docker, linuxserver/plex) mount data at /config.
    candidates.append(Path("/config/Library/Application Support") / DB_RELATIVE)

    if system == "Windows":
        local_app_data = env.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / DB_RELATIVE)
    elif system == "Darwin":
        candidates.append(home / "Library" / "Application Support" / DB_RELATIVE)
    else:  # Linux and other Unix
        candidates += [
            Path("/var/lib/plexmediaserver/Library/Application Support") / DB_RELATIVE,  # .deb/.rpm
            Path("/var/snap/plexmediaserver/common/Library/Application Support") / DB_RELATIVE,  # snap
            Path("/var/lib/plex") / DB_RELATIVE,  # Arch Linux (AUR)
            home / "snap" / "plexmediaserver" / "common" / "Library" / "Application Support" / DB_RELATIVE,
            home / "Library" / "Application Support" / DB_RELATIVE,  # run as the plex user with HOME set
        ]
    return candidates


def get_plex_db_path() -> Path:
    """Automatically resolves the Plex Library DB path across platforms."""
    override = os.environ.get("PLEX_DB")
    if override:
        return Path(override)

    candidates = plex_db_candidates()
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:  # e.g. permission denied on a parent directory
            continue
    raise FileNotFoundError(
        "Could not find the Plex database. Set PLEX_DB, pass --db, or set the path in "
        "Settings. Checked: " + "; ".join(str(c) for c in candidates)
    )


def plex_sqlite_candidates(system: str | None = None, env: dict | None = None, home: Path | None = None) -> list[Path]:
    system = system or platform.system()
    env = os.environ if env is None else env
    home = home or Path.home()
    candidates: list[Path] = []
    if system == "Windows":
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            base = env.get(var)
            if base:
                candidates.append(Path(base) / "Plex" / "Plex Media Server" / "Plex SQLite.exe")
    elif system == "Darwin":
        candidates += [
            Path("/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite"),
            home / "Applications" / "Plex Media Server.app" / "Contents" / "MacOS" / "Plex SQLite",
        ]
    else:  # Linux / Docker / snap
        candidates += [
            Path("/usr/lib/plexmediaserver/Plex SQLite"),
            Path("/snap/plexmediaserver/current/Plex SQLite"),
            Path("/snap/plexmediaserver/current/usr/lib/plexmediaserver/Plex SQLite"),
        ]
    return candidates


def get_plex_sqlite_path() -> Path:
    """
    Locates the 'Plex SQLite' binary shipped with Plex Media Server.
    Plex's DB has triggers that use Plex-specific FTS tokenizers, so writes
    must go through this binary rather than Python's stock sqlite3.
    Override with the PLEX_SQLITE environment variable if installed elsewhere.
    """
    override = os.environ.get("PLEX_SQLITE")
    if override:
        return Path(override)

    candidates = plex_sqlite_candidates()
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    found = shutil.which("Plex SQLite")
    if found:
        return Path(found)

    raise FileNotFoundError(
        "Could not find the 'Plex SQLite' binary. Set PLEX_SQLITE or configure "
        "it in Settings. Checked: " + ", ".join(str(c) for c in candidates)
    )


def _is_plex_process_name(name: str) -> bool:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    return base in PLEX_PROCESS_NAMES


def find_plex_pids_proc(proc_root: Path = Path("/proc"), exclude_pid: int | None = None) -> list[int] | None:
    """
    Linux: finds Plex Media Server by the executable name of each process.
    Matching argv[0] exactly (not the whole command line, as `pgrep -f` does)
    avoids false positives from e.g. `sudo python3 ... --db ".../Plex Media Server/..."`
    or `tail -f ".../Plex Media Server/Logs/..."`. Returns None if /proc is unusable.
    """
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    pids = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == exclude_pid:
            continue
        try:
            argv0 = (entry / "cmdline").read_bytes().split(b"\0", 1)[0].decode("utf-8", "replace")
        except OSError:
            argv0 = ""
        name = argv0
        if not name:  # kernel threads / unreadable: fall back to the short name
            try:
                name = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
        if _is_plex_process_name(name):
            pids.append(pid)
    return sorted(pids)


def parse_ps_output(output: str, exclude_pid: int | None = None) -> list[int]:
    """Parses `ps -axo pid=,comm=` (macOS shows the full executable path in comm)."""
    pids = []
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid != exclude_pid and _is_plex_process_name(parts[1]):
            pids.append(pid)
    return pids


def check_plex_status(db_path: Path | None) -> dict:
    """Best-effort check for whether Plex Media Server is running or left unflushed WAL data."""
    running = None
    detail = "Process check unavailable"
    system = platform.system()
    own_pid = os.getpid()

    try:
        if system == "Windows":
            proc = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq Plex Media Server.exe", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                running = "plex media server.exe" in proc.stdout.lower()
        else:
            pids = find_plex_pids_proc(exclude_pid=own_pid) if system == "Linux" else None
            if pids is None:  # macOS, BSD, or Linux without a usable /proc
                proc = subprocess.run(
                    ["ps", "-axo", "pid=,comm="],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    pids = parse_ps_output(proc.stdout, exclude_pid=own_pid)
            if pids is not None:
                running = bool(pids)
                if running:
                    detail = f"Plex Media Server is running (PID {', '.join(str(p) for p in pids[:3])})."
        if running is True and system == "Windows":
            detail = "Plex Media Server.exe is currently running."
        elif running is False:
            detail = "Plex Media Server process not detected."
    except (OSError, subprocess.SubprocessError):
        running = None
        detail = "Could not query running processes."

    if running is False and Path("/.dockerenv").exists():
        detail += " (Inside Docker this only sees processes in this container.)"

    # Only a NON-EMPTY -wal file means changes were never folded back into the
    # main database (e.g. Plex crashed or is still running undetected). Empty
    # -wal and -shm files are harmless: this app's own read-only connection
    # creates them and is not allowed to delete them afterwards.
    wal_bytes = 0
    if db_path is not None:
        try:
            wal_bytes = Path(str(db_path) + "-wal").stat().st_size
        except OSError:
            wal_bytes = 0

    return {
        "running": running,
        "wal_present": wal_bytes > 0,
        "wal_bytes": wal_bytes,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# File ownership (Linux / macOS)
# ---------------------------------------------------------------------------

def _user_name(uid: int) -> str:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return f"uid {uid}"


def ownership_warning(db_path: Path | None) -> str | None:
    """
    On Unix, files this app creates (backups, -wal/-shm, journals) are owned by
    the user running it. If that is not the database's owner, Plex may later be
    unable to open them, so warn.
    """
    if os.name != "posix" or db_path is None:
        return None
    try:
        owner_uid = db_path.stat().st_uid
    except OSError:
        return None
    me = os.geteuid()
    if me == owner_uid:
        return None
    owner = _user_name(owner_uid)
    return (
        f"This app is running as '{_user_name(me)}', but the database belongs to '{owner}'. "
        f"Files it creates may be unusable by Plex. Quit and restart it as that user, e.g. "
        f"sudo -u {owner.replace('uid ', '#')} python3 {Path(sys.argv[0]).name}"
    )


def drop_privileges_to_db_owner(db_path: Path) -> tuple[str, Path | None] | None:
    """
    If running as root on Unix and the database belongs to another account
    (normally 'plex'), permanently switch to that account. Every file the app
    then creates is owned by Plex's user, exactly as if Plex had made it.
    Returns (user name, home directory or None) when it switched, else None.
    """
    if os.name != "posix" or os.geteuid() != 0:
        return None
    st = db_path.stat()
    if st.st_uid == 0:
        return None
    name = None
    home = None
    gid = st.st_gid
    try:
        import pwd

        pw = pwd.getpwuid(st.st_uid)
        name, gid = pw.pw_name, pw.pw_gid
        home = Path(pw.pw_dir) if pw.pw_dir else None
    except (ImportError, KeyError):
        pass  # e.g. a Docker PUID with no passwd entry
    try:
        if name:
            os.initgroups(name, gid)
        else:
            os.setgroups([gid])
    except (OSError, AttributeError):
        os.setgroups([gid])
    os.setgid(gid)
    os.setuid(st.st_uid)
    os.environ["HOME"] = str(home) if home else os.environ.get("HOME", "/")
    return (name or f"uid {st.st_uid}"), home


# ---------------------------------------------------------------------------
# Database operations (read-only via sqlite3; writes via Plex SQLite binary)
# ---------------------------------------------------------------------------

def format_date(ts) -> str:
    """Converts a Plex epoch timestamp to text, tolerating NULL/garbage values."""
    if ts is None:
        return "unknown"
    if isinstance(ts, str):
        return ts  # stored as text by an old Plex version or another tool
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError, TypeError):
        return "invalid"


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    return conn


def _item_query_parts(conn: sqlite3.Connection) -> dict:
    """
    Builds the shared pieces of the item queries. Columns are detected rather
    than assumed so the tool degrades gracefully on older or unusual schemas:
    - deleted_at: Plex keeps deleted items in metadata_items with this set.
    - library_section_id / library_sections: which library an item is in.
    - year: release year, shown for movies and shows.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(metadata_items);")}
    has_sections_table = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'library_sections';"
        ).fetchone()
        is not None
    )
    has_deleted = "deleted_at" in cols
    where = [f"items.metadata_type IN {TOP_LEVEL_TYPES_SQL}"]
    if has_deleted:
        where.append("items.deleted_at IS NULL")
    has_section_col = "library_section_id" in cols
    if has_section_col and has_sections_table:
        lib_select = "items.library_section_id, sections.name"
        lib_join = "LEFT JOIN library_sections AS sections ON items.library_section_id = sections.id"
    elif has_section_col:
        lib_select = "items.library_section_id, NULL"
        lib_join = ""
    else:
        lib_select = "NULL, NULL"
        lib_join = ""

    # Sort key, matching how Plex orders its own Recently Added hubs:
    # - Movies and albums: the item's own added_at. (Plex's music hub ignores
    #   track dates; tracks can carry later dates than their album, e.g. after
    #   a track was re-added, and must not pull the album up the list.)
    # - TV shows: the latest added_at of the show, its seasons or episodes, so
    #   an old show that just got a new episode counts as recently added.
    # Dates that are not whole numbers (text) are skipped: they compare as
    # larger than any number, and cannot be ranked against real ones.
    own_sql = "CASE WHEN typeof(items.added_at) = 'integer' THEN items.added_at ELSE 0 END"
    live_c = " AND c.deleted_at IS NULL" if has_deleted else ""
    live_g = " AND g.deleted_at IS NULL" if has_deleted else ""
    newest_sql = f"""CASE WHEN items.metadata_type = 2 THEN MAX(
        {own_sql},
        IFNULL((SELECT MAX(c.added_at) FROM metadata_items AS c
                WHERE c.parent_id = items.id AND typeof(c.added_at) = 'integer'{live_c}), 0),
        IFNULL((SELECT MAX(g.added_at) FROM metadata_items AS c
                JOIN metadata_items AS g ON g.parent_id = c.id
                WHERE c.parent_id = items.id AND typeof(g.added_at) = 'integer'{live_c}{live_g}), 0)
    ) ELSE {own_sql} END"""
    return {
        "where": where,
        "lib_select": lib_select,
        "lib_join": lib_join,
        "has_sections": has_section_col,
        "year_select": "items.year" if "year" in cols else "NULL",
        "newest_sql": newest_sql,
    }


def _item_select_sql(parts: dict, where_sql: str) -> str:
    return f"""
        SELECT items.id, items.metadata_type, items.title, parents.title,
               {parts['year_select']}, items.added_at, {parts['newest_sql']} AS newest,
               {parts['lib_select']}
        FROM metadata_items AS items
        LEFT JOIN metadata_items AS parents ON items.parent_id = parents.id
        {parts['lib_join']}
        WHERE {where_sql}
        ORDER BY newest DESC, items.id DESC
    """


def _item_row_to_dict(row) -> dict:
    item_id, mtype, title, parent_title, year, added_at, newest, section_id, section_name = row
    kind = TOP_LEVEL_TYPES.get(mtype, "item")
    if kind == "album":
        details = parent_title or "Unknown Artist"
    else:
        details = str(year) if year else ""
    newest = int(newest) if newest else None
    added = added_at if isinstance(added_at, int) else None
    return {
        "id": int(item_id),
        "type": kind,
        "title": title or f"(Untitled {kind})",
        "details": details,
        "added_at": added,
        "added_at_fmt": format_date(added_at),
        # Only reported when something inside is newer than the item itself.
        "newest_added_at": newest if (newest and (added is None or newest > added)) else None,
        "newest_added_at_fmt": format_date(newest) if (newest and (added is None or newest > added)) else None,
        "library_id": int(section_id) if section_id is not None else None,
        "library": section_name or (f"Library {section_id}" if section_id is not None else None),
    }


def fetch_recent_items(
    db_path: Path,
    limit: int = DEFAULT_ITEM_LIMIT,
    section_id: int | None = None,
) -> tuple[list[dict], int, list[dict]]:
    """
    Reads the most recently added movies, shows and albums (non-deleted) using
    a read-only connection, optionally limited to one library.
    Returns (items, total_count, libraries); libraries lists every movie, TV
    and music library that has items, with its kind and item count.
    """
    with closing(_connect_readonly(db_path)) as conn:
        parts = _item_query_parts(conn)
        where = list(parts["where"])
        params: list = []
        if section_id is not None and parts["has_sections"]:
            where.append("items.library_section_id = ?")
            params.append(int(section_id))
        where_sql = " AND ".join(where)

        total_count = conn.execute(
            f"SELECT COUNT(*) FROM metadata_items AS items WHERE {where_sql};", params
        ).fetchone()[0]

        base_sql = _item_select_sql(parts, where_sql)
        if limit and limit > 0:
            rows = conn.execute(base_sql + " LIMIT ?;", params + [int(limit)]).fetchall()
        else:
            rows = conn.execute(base_sql + ";", params).fetchall()

        libraries = []
        if parts["has_sections"]:
            lib_rows = conn.execute(
                f"""
                SELECT {parts['lib_select']}, MIN(items.metadata_type), COUNT(*)
                FROM metadata_items AS items
                {parts['lib_join']}
                WHERE {" AND ".join(parts["where"])}
                GROUP BY items.library_section_id
                ORDER BY 2, 1;
                """
            ).fetchall()
            libraries = [
                {
                    "id": int(sid),
                    "name": name or f"Library {sid}",
                    "kind": LIBRARY_KIND_BY_TYPE.get(mtype, "other"),
                    "item_count": int(count),
                }
                for sid, name, mtype, count in lib_rows
                if sid is not None
            ]

    items = []
    for rank, row in enumerate(rows, 1):
        item = _item_row_to_dict(row)
        item["rank"] = rank
        items.append(item)
    return items, int(total_count), libraries


def fetch_items_by_ids(db_path: Path, item_ids: list[int]) -> list[dict]:
    """Reads specific (non-deleted) movies, shows or albums by ID, read-only."""
    clean_ids = sorted({int(i) for i in item_ids})
    if not clean_ids:
        return []
    placeholders = ",".join("?" for _ in clean_ids)
    with closing(_connect_readonly(db_path)) as conn:
        parts = _item_query_parts(conn)
        where_sql = " AND ".join(parts["where"] + [f"items.id IN ({placeholders})"])
        rows = conn.execute(_item_select_sql(parts, where_sql) + ";", clean_ids).fetchall()
    return [_item_row_to_dict(row) for row in rows]


def count_descendants(db_path: Path, item_ids: list[int]) -> dict:
    """
    Counts the rows beneath the given items (seasons, episodes, tracks), by
    kind, read-only. Returns {"total": n, "by_type": {"episode": n, ...}}.
    """
    clean_ids = sorted({int(i) for i in item_ids})
    if not clean_ids:
        return {"total": 0, "by_type": {}}
    id_list = ",".join(str(i) for i in clean_ids)
    with closing(_connect_readonly(db_path)) as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE tree(id) AS (
                SELECT id FROM metadata_items WHERE parent_id IN ({id_list})
                UNION
                SELECT m.id FROM metadata_items AS m JOIN tree AS t ON m.parent_id = t.id
            )
            SELECT m.metadata_type, COUNT(*)
            FROM metadata_items AS m JOIN tree ON m.id = tree.id
            GROUP BY m.metadata_type;
            """
        ).fetchall()
    by_type: dict[str, int] = {}
    for mtype, count in rows:
        name = METADATA_TYPE_NAMES.get(mtype, "other")
        by_type[name] = by_type.get(name, 0) + int(count)
    return {"total": sum(by_type.values()), "by_type": by_type}


def unsupported_dates_error(db_path: Path, item_ids: list[int]) -> str | None:
    """
    Explains why the items cannot be changed if they, or anything inside them,
    have a date not stored as a whole number. Arithmetic on a text date like
    '2021-03-14' silently yields nonsense, so those are never touched.
    """
    if not item_ids:
        return None
    with closing(_connect_readonly(db_path)) as conn:
        count = conn.execute(
            f"{_tree_cte(item_ids)} SELECT COUNT(*) FROM metadata_items WHERE id IN "
            "(SELECT id FROM tree) AND typeof(added_at) NOT IN ('integer', 'null');"
        ).fetchone()[0]
    if not count:
        return None
    return (
        f"{count} date(s) in this selection are stored in a format this app cannot safely "
        "change (text instead of a number, as in old Plex databases). Nothing was changed."
    )


def create_db_backup(db_path: Path) -> dict:
    """Creates a timestamped backup copy of the Plex database alongside the original."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_name = f"{db_path.name}.backup-{timestamp}"
    backup_path = db_path.parent / backup_name
    counter = 1
    # Written under a temporary name, so an interrupted copy can never be
    # mistaken for a usable backup.
    partial_path = db_path.parent / f"{backup_name}.partial"
    while backup_path.exists() or partial_path.exists():
        backup_name = f"{db_path.name}.backup-{timestamp}-{counter}"
        backup_path = db_path.parent / backup_name
        partial_path = db_path.parent / f"{backup_name}.partial"
        counter += 1
    # Use SQLite's online backup API rather than a raw file copy: it reads
    # through any -wal file, so the backup reflects all committed data and is
    # internally consistent even if the WAL has not been checkpointed.
    try:
        with closing(_connect_readonly(db_path)) as src, closing(
            sqlite3.connect(str(partial_path))
        ) as dst:
            src.backup(dst)
        os.replace(partial_path, backup_path)
    except BaseException:
        try:
            partial_path.unlink()
        except OSError:
            pass
        raise
    stat = backup_path.stat()
    return {
        "filename": backup_name,
        "backup_path": str(backup_path),
        "db_path": str(db_path),
        "size_bytes": stat.st_size,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _tree_cte(item_ids: list[int]) -> str:
    """SQL for the given movies, shows and albums plus every row beneath them."""
    id_list = ",".join(str(int(i)) for i in item_ids)
    return f"""WITH RECURSIVE tree(id) AS (
    SELECT id FROM metadata_items
    WHERE id IN ({id_list}) AND metadata_type IN {TOP_LEVEL_TYPES_SQL}
    UNION
    SELECT m.id FROM metadata_items AS m JOIN tree AS t ON m.parent_id = t.id
)"""


def _run_update(plex_sqlite: Path, db_path: Path, update_sql: str) -> dict:
    """
    Runs SQL ending in one UPDATE through Plex SQLite, in one transaction.
    Returns {"rows_changed": int (-1 if unknown), "warning": str | None}.
    """
    sql = f".bail on\nBEGIN;\n{update_sql.strip()}\nSELECT changes();\nCOMMIT;\n"
    cmd = [str(plex_sqlite), str(db_path)]
    result = subprocess.run(
        cmd,
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=True,  # Ctrl+C in the terminal must not reach it (Unix)
    )
    # '.bail on' makes Plex SQLite exit non-zero on the first error, before
    # COMMIT, so the exit code (not the presence of stderr text) decides
    # success. Stderr on a zero exit is passed back as a warning.
    if result.returncode != 0:
        raise RuntimeError(
            f"Plex SQLite failed (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    lines = [ln.strip() for ln in result.stdout.strip().splitlines() if ln.strip()]
    try:
        rows_changed = int(lines[-1])
    except (ValueError, IndexError):
        rows_changed = -1
    return {"rows_changed": rows_changed, "warning": result.stderr.strip() or None}


def apply_shift(
    plex_sqlite: Path,
    db_path: Path,
    item_ids: list[int],
    shift_seconds: int,
) -> dict:
    """
    Shifts each item (movie, show or album), and every row below it (seasons,
    episodes, tracks), by shift_seconds relative to its own added_at, using
    the Plex SQLite binary, in one transaction.
    Positive shift_seconds moves timestamps backward (older); negative moves forward.
    Only movies, shows and albums are used as roots, so a stray ID can never
    shift an artist, a season on its own, or a photo.
    Returns {"rows_changed": int (-1 if unknown), "warning": str | None}.
    """
    clean_ids = sorted({int(i) for i in item_ids})
    if not clean_ids:
        raise ValueError("No item IDs provided.")

    shift_int = int(shift_seconds)
    if shift_int == 0:
        raise ValueError("Shift amount must be non-zero.")

    op = "-" if shift_int > 0 else "+"
    amount = abs(shift_int)

    return _run_update(plex_sqlite, db_path, f"""
{_tree_cte(clean_ids)}
UPDATE metadata_items
SET added_at = added_at {op} {amount}
WHERE id IN (SELECT id FROM tree) AND typeof(added_at) = 'integer';
""")


def read_tree_dates(db_path: Path, item_ids: list[int]) -> dict[int, int | None]:
    """added_at of the given items and every row beneath them, by row ID."""
    if not item_ids:
        return {}
    with closing(_connect_readonly(db_path)) as conn:
        return dict(
            conn.execute(
                f"{_tree_cte(item_ids)} SELECT id, added_at FROM metadata_items "
                "WHERE id IN (SELECT id FROM tree);"
            ).fetchall()
        )


def apply_set_date(plex_sqlite: Path, db_path: Path, item_ids: list[int], timestamp: int) -> dict:
    """Gives each item, and every row beneath it, the same added_at."""
    return _run_update(plex_sqlite, db_path, f"""
{_tree_cte(item_ids)}
UPDATE metadata_items SET added_at = {int(timestamp)}
WHERE id IN (SELECT id FROM tree);
""")


def apply_restore(plex_sqlite: Path, db_path: Path, originals: dict[int, int | None], set_to: int) -> dict:
    """
    Undoes apply_set_date: puts back each row's saved date. Rows whose date is
    no longer the one we set were changed by something else and are left alone.
    """
    pairs = [
        f"({int(i)},{'NULL' if ts is None else int(ts)})" for i, ts in originals.items()
    ]
    inserts = "\n".join(
        f"INSERT INTO temp.saved_dates VALUES {','.join(pairs[n:n + 400])};"
        for n in range(0, len(pairs), 400)
    )
    return _run_update(plex_sqlite, db_path, f"""
CREATE TEMP TABLE saved_dates (id INTEGER PRIMARY KEY, added_at INTEGER);
{inserts}
UPDATE metadata_items
SET added_at = (SELECT d.added_at FROM temp.saved_dates AS d WHERE d.id = metadata_items.id)
WHERE id IN (SELECT id FROM temp.saved_dates) AND added_at = {int(set_to)};
""")


def verify_dates(db_path: Path, item_ids: list[int], before: dict, wanted: dict) -> dict:
    """Like verify_shift, but checks every row against an exact expected date."""
    after = read_tree_dates(db_path, item_ids)
    ids = [i for i in wanted if i in before]
    shifted = sum(1 for i in ids if i in after and after[i] == wanted[i])
    unchanged = sum(1 for i in ids if after.get(i) == before[i] and before[i] != wanted[i])
    return {
        "expected": len(ids),
        "shifted": shifted,
        "unchanged": unchanged,
        "other": len(ids) - shifted - unchanged,
        "ok": shifted == len(ids),
    }


def verify_shift(db_path: Path, before: list[dict], signed_seconds: int) -> dict:
    """
    Re-reads the items after a write and compares each added_at with its
    value before the write. Items whose added_at was NULL are not expected
    to change.
    """
    after = {
        i["id"]: i["added_at"]
        for i in fetch_items_by_ids(db_path, [i["id"] for i in before])
    }
    expected = shifted = unchanged = other = 0
    for item in before:
        old = item["added_at"]
        new = after.get(item["id"])
        if old is None:
            continue
        expected += 1
        if new == old - signed_seconds:
            shifted += 1
        elif new == old:
            unchanged += 1
        else:
            other += 1
    return {
        "expected": expected,
        "shifted": shifted,
        "unchanged": unchanged,
        "other": other,
        "ok": shifted == expected and other == 0,
    }


# ---------------------------------------------------------------------------
# Application State & HTTP Server
# ---------------------------------------------------------------------------

class AppState:
    def __init__(self, db_override: str | None = None, sqlite_override: str | None = None):
        self.lock = threading.Lock()
        # Serializes operations that write files (backup, apply).
        self.write_lock = threading.Lock()
        self.quitting = False  # set once Quit holds write_lock for good
        self.allowed_hosts: set[str] = set(LOOPBACK_HOSTNAMES)
        self.session_token = secrets.token_hex(24)
        self.db_path: Path | None = None
        self.db_error: str | None = None
        self.sqlite_path: Path | None = None
        self.sqlite_error: str | None = None
        self.last_backup: dict | None = None
        self.last_op: dict | None = load_last_op()
        self.server: ThreadingHTTPServer | None = None
        self.configure(db_override, sqlite_override, auto_detect_missing=True)

    def configure(
        self,
        db_str: str | None = None,
        sqlite_str: str | None = None,
        auto_detect_missing: bool = False,
    ) -> None:
        with self.lock:
            if db_str is not None and db_str.strip():
                self.db_path = Path(db_str.strip()).expanduser()
                self.db_error = None
            elif auto_detect_missing or db_str == "":
                try:
                    self.db_path = get_plex_db_path()
                    self.db_error = None
                except FileNotFoundError as exc:
                    self.db_path = None
                    self.db_error = str(exc)

            if sqlite_str is not None and sqlite_str.strip():
                self.sqlite_path = Path(sqlite_str.strip()).expanduser()
                self.sqlite_error = None
            elif auto_detect_missing or sqlite_str == "":
                try:
                    self.sqlite_path = get_plex_sqlite_path()
                    self.sqlite_error = None
                except FileNotFoundError as exc:
                    self.sqlite_path = None
                    self.sqlite_error = str(exc)

    def restorable_op(self, db_path: Path) -> dict | None:
        """The last change, if it was a "set to current date" on this database."""
        with self.lock:
            op = self.last_op
        if op and op["direction"] == "now" and same_db(op["db_path"], db_path):
            return op
        return None

    def get_status(self) -> dict:
        with self.lock:
            db_path = self.db_path
            db_error = self.db_error
            sqlite_path = self.sqlite_path
            sqlite_error = self.sqlite_error
            last_backup = self.last_backup
            last_op = self.last_op

        db_exists = bool(db_path and db_path.is_file())
        db_size = None
        if db_exists and db_path is not None:
            try:
                db_size = db_path.stat().st_size
            except OSError:
                db_size = None
        elif db_path is not None and not db_error:
            db_error = f"Database file not found at: {db_path}"

        sqlite_exists = bool(sqlite_path and sqlite_path.is_file())
        if sqlite_path is not None and not sqlite_exists and not sqlite_error:
            sqlite_error = f"Plex SQLite binary not found at: {sqlite_path}"
        if sqlite_exists and sqlite_path is not None and not is_plex_sqlite_name(sqlite_path):
            sqlite_exists = False
            sqlite_error = (
                f"Refusing to use {sqlite_path.name!r}: the binary must be Plex's own "
                "'Plex SQLite' (or 'Plex SQLite.exe')."
            )

        plex_status = check_plex_status(db_path if db_exists else None)
        owner_warning = ownership_warning(db_path) if db_exists else None

        return {
            "db_path": str(db_path) if db_path else "",
            "db_exists": db_exists,
            "db_size": db_size,
            "db_error": db_error,
            "sqlite_path": str(sqlite_path) if sqlite_path else "",
            "sqlite_exists": sqlite_exists,
            "sqlite_error": sqlite_error,
            "plex_status": plex_status,
            "owner_warning": owner_warning,
            "last_backup": last_backup if (last_backup and db_path and same_db(last_backup["db_path"], db_path)) else None,
            # Only offer Undo for a change made to the database currently configured.
            "last_op": public_op(last_op) if (last_op and db_path and same_db(last_op["db_path"], db_path)) else None,
            "platform": platform.system(),
            "defaults": {
                "item_limit": DEFAULT_ITEM_LIMIT,
                "page_size": DEFAULT_PAGE_SIZE,
                "backdate_days": DEFAULT_BACKDATE_DAYS,
            },
        }


def parse_shift_params(payload: dict) -> tuple[int, str, int]:
    """
    Validates shift_days and direction, returning (shift_days, direction,
    signed_seconds). "now" (set to the current date) and "restore" (undo of
    "now") use no day count, so both numbers are 0.
    """
    direction = str(payload.get("direction", "back")).strip().lower()
    if direction in ("now", "restore"):
        return 0, direction, 0
    if direction not in ("back", "forward"):
        raise ValueError("Direction must be 'back', 'forward', 'now' or 'restore'.")

    raw_days = payload.get("shift_days", DEFAULT_BACKDATE_DAYS)
    try:
        shift_days = int(raw_days)
    except (TypeError, ValueError) as exc:
        raise ValueError("Shift days must be a whole number.") from exc

    if shift_days < 1 or shift_days > MAX_SHIFT_DAYS:
        raise ValueError(f"Shift days must be between 1 and {MAX_SHIFT_DAYS}.")

    signed_seconds = shift_days * SECONDS_PER_DAY
    if direction == "forward":
        signed_seconds = -signed_seconds
    return shift_days, direction, signed_seconds


def parse_item_ids(payload: dict) -> list[int]:
    raw_ids = payload.get("item_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("Select at least one item.")
    clean = []
    seen = set()
    for item in raw_ids:
        try:
            val = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid item ID: {item!r}") from exc
        if val not in seen:
            seen.add(val)
            clean.append(val)
    return clean


def is_for_other_db(payload: dict, db_path: Path) -> bool:
    """
    True if the page built this request from a different database than the one
    now configured. Item IDs overlap between databases, so acting on it would
    change unrelated items.
    """
    expected = payload.get("db_path")
    return expected is not None and not same_db(str(expected), db_path)


OTHER_DB_ERROR = (
    "The database was switched since this list was loaded. Nothing was changed. "
    "Click Refresh and select the items again."
)


def make_handler(state: AppState):
    rendered_html = (
        HTML_TEMPLATE.replace("__SESSION_TOKEN__", state.session_token)
        .replace("__MAX_SHIFT_DAYS__", str(MAX_SHIFT_DAYS))
        .encode("utf-8")
    )

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Keep terminal output quiet unless debugging
            pass

        def _send_bytes(self, status: int, content_type: str, data: bytes):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: dict):
            data = json.dumps(payload).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", data)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > 2 * 1024 * 1024:
                raise ValueError("Request body too large.")
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def _check_host(self) -> bool:
            """
            Rejects requests whose Host header is not an expected name. This
            blocks DNS-rebinding attacks, where a malicious site points its own
            domain at 127.0.0.1 and could otherwise read the page (and its
            session token) and drive the API.
            """
            host = (self.headers.get("Host") or "").strip().lower()
            if host.startswith("["):
                name = host.split("]", 1)[0] + "]"
            else:
                name = host.rsplit(":", 1)[0] if ":" in host else host
            if name in state.allowed_hosts:
                return True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Host not allowed."})
            return False

        def _require_token(self) -> bool:
            token = self.headers.get("X-Session-Token", "")
            if not secrets.compare_digest(token, state.session_token):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Invalid or missing session token. Reload the page."},
                )
                return False
            return True

        def do_GET(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", rendered_html)
                return

            if path == "/favicon.ico":
                self._send_bytes(HTTPStatus.NO_CONTENT, "image/x-icon", b"")
                return

            if path == "/api/status":
                self._send_json(HTTPStatus.OK, state.get_status())
                return

            if path == "/api/items":
                params = parse_qs(parsed.query)
                raw_limit = params.get("limit", [str(DEFAULT_ITEM_LIMIT)])[0]
                try:
                    limit = int(raw_limit)
                    if limit < 0 or limit > 50000:
                        limit = DEFAULT_ITEM_LIMIT
                except ValueError:
                    limit = DEFAULT_ITEM_LIMIT
                raw_section = (params.get("section", [""])[0] or "").strip()
                try:
                    section_id = int(raw_section) if raw_section else None
                except ValueError:
                    section_id = None

                with state.lock:
                    db_path = state.db_path

                if not db_path or not db_path.is_file():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Plex database not found: {db_path or '(not configured)'}"},
                    )
                    return

                try:
                    items, total_count, libraries = fetch_recent_items(
                        db_path, limit=limit, section_id=section_id
                    )
                except sqlite3.Error as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Could not read database: {exc}"},
                    )
                    return

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "items": items,
                        "total_count": total_count,
                        "libraries": libraries,
                        "section": section_id,
                        "limit": limit,
                        "fetched_at": datetime.now().strftime("%H:%M:%S"),
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})

        def do_POST(self):
            if not self._check_host():
                return
            if not self._require_token():
                return

            parsed = urlparse(self.path)
            path = parsed.path

            try:
                payload = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/config":
                db_str = payload.get("db_path")
                sqlite_str = payload.get("sqlite_path")
                reset = bool(payload.get("reset", False))
                if reset:
                    state.configure("", "", auto_detect_missing=True)
                else:
                    state.configure(
                        db_str if isinstance(db_str, str) else None,
                        sqlite_str if isinstance(sqlite_str, str) else None,
                        auto_detect_missing=False,
                    )
                self._send_json(HTTPStatus.OK, state.get_status())
                return

            if path == "/api/backup":
                with state.lock:
                    db_path = state.db_path
                if not db_path or not db_path.is_file():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Database file not found; cannot create backup."},
                    )
                    return
                if not state.write_lock.acquire(blocking=False):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "Another backup or write is in progress. Try again shortly."},
                    )
                    return
                try:
                    backup_info = create_db_backup(db_path)
                    with state.lock:
                        state.last_backup = backup_info
                except (OSError, sqlite3.Error) as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Backup failed: {exc}"},
                    )
                    return
                finally:
                    state.write_lock.release()
                self._send_json(HTTPStatus.OK, backup_info)
                return

            if path == "/api/preview":
                try:
                    item_ids = parse_item_ids(payload)
                    shift_days, direction, signed_seconds = parse_shift_params(payload)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                with state.lock:
                    db_path = state.db_path
                if not db_path or not db_path.is_file():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Database file not found."},
                    )
                    return

                if is_for_other_db(payload, db_path):
                    self._send_json(HTTPStatus.CONFLICT, {"error": OTHER_DB_ERROR})
                    return

                originals: dict = {}
                if direction == "restore":
                    op = state.restorable_op(db_path)
                    if op is None:
                        self._send_json(HTTPStatus.CONFLICT, {"error": "There is no saved \"set to current date\" change to undo for this database."})
                        return
                    item_ids = op["item_ids"]
                    originals = dict(op["originals"])
                now = int(time.time())

                try:
                    items = fetch_items_by_ids(db_path, item_ids)
                    descendants = count_descendants(db_path, [i["id"] for i in items])
                    date_error = None if direction == "restore" else unsupported_dates_error(db_path, item_ids)
                except sqlite3.Error as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Database query failed: {exc}"},
                    )
                    return

                if date_error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": date_error})
                    return

                for item in items:
                    ts = item["added_at"]
                    if direction in ("now", "restore"):
                        new_ts = now if direction == "now" else originals.get(item["id"])
                        item["new_added_at"] = new_ts
                        item["new_added_at_fmt"] = format_date(new_ts)
                        item["new_newest_added_at_fmt"] = format_date(new_ts)
                        continue
                    if ts is not None:
                        new_ts = ts - signed_seconds
                        item["new_added_at"] = new_ts
                        item["new_added_at_fmt"] = format_date(new_ts)
                    else:
                        item["new_added_at"] = None
                        item["new_added_at_fmt"] = "unchanged (NULL)"
                    newest = item["newest_added_at"]
                    item["new_newest_added_at_fmt"] = (
                        format_date(newest - signed_seconds) if newest is not None else None
                    )

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "items": items,
                        "descendant_count": descendants["total"],
                        "descendants_by_type": descendants["by_type"],
                        "shift_days": shift_days,
                        "direction": direction,
                        "plex_status": check_plex_status(db_path),
                    },
                )
                return

            if path == "/api/apply":
                if not payload.get("confirmed_stopped"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Please confirm Plex is stopped and backed up before applying."},
                    )
                    return

                try:
                    item_ids = parse_item_ids(payload)
                    shift_days, direction, signed_seconds = parse_shift_params(payload)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                with state.lock:
                    db_path = state.db_path
                    sqlite_path = state.sqlite_path

                if not db_path or not db_path.is_file():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Database file not found."},
                    )
                    return
                if is_for_other_db(payload, db_path):
                    self._send_json(HTTPStatus.CONFLICT, {"error": OTHER_DB_ERROR})
                    return
                if not sqlite_path or not sqlite_path.is_file():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Plex SQLite binary not found. Configure its path in Settings."},
                    )
                    return
                if not is_plex_sqlite_name(sqlite_path):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "The configured SQLite binary is not 'Plex SQLite'; refusing to run it."},
                    )
                    return

                plex = check_plex_status(db_path)
                if plex["running"] is True and not payload.get("force_running"):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {
                            "error": "Plex Media Server appears to be running. Stop it before "
                            "applying, or tick the override if the detection is wrong.",
                            "plex_running": True,
                        },
                    )
                    return

                if not state.write_lock.acquire(blocking=False):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "Another backup or write is in progress. Try again shortly."},
                    )
                    return
                try:
                    self._apply_locked(
                        db_path, sqlite_path, item_ids, shift_days, direction, signed_seconds
                    )
                finally:
                    state.write_lock.release()
                return

            if path == "/api/shutdown":
                # Exiting mid-write would let Plex SQLite finish with no undo
                # info saved. The lock is kept, so nothing new can start either.
                if not state.write_lock.acquire(blocking=False):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "A backup or write is still running. Quit again once it has finished."},
                    )
                    return
                state.quitting = True
                self._send_json(HTTPStatus.OK, {"status": "shutting_down"})
                if state.server is not None:
                    threading.Thread(target=state.server.shutdown, daemon=True).start()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})

        def _apply_locked(
            self,
            db_path: Path,
            sqlite_path: Path,
            item_ids: list[int],
            shift_days: int,
            direction: str,
            signed_seconds: int,
        ) -> None:
            """Runs the change and verifies it. Caller must hold state.write_lock."""
            restoring = None
            if direction == "restore":
                restoring = state.restorable_op(db_path)
                if restoring is None:
                    self._send_json(HTTPStatus.CONFLICT, {"error": "There is no saved \"set to current date\" change to undo for this database."})
                    return
                item_ids = restoring["item_ids"]

            try:
                before = fetch_items_by_ids(db_path, item_ids)
                dates_before = read_tree_dates(db_path, item_ids) if signed_seconds == 0 else {}
                date_error = None if restoring else unsupported_dates_error(db_path, item_ids)
            except sqlite3.Error as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"Could not read the selected items: {exc}. Nothing was changed."},
                )
                return

            if date_error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": date_error})
                return

            found = {a["id"] for a in before}
            missing = [i for i in item_ids if i not in found]
            # Undo must still work for the rest if Plex has since removed an item.
            if missing and not restoring:
                shown = ", ".join(str(i) for i in missing[:10])
                more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": f"These IDs are not movies, shows or albums, or no longer exist: "
                        f"{shown}{more}. Nothing was changed."
                    },
                )
                return

            record = {
                "db_path": str(db_path),
                "item_ids": item_ids,
                "item_count": len(item_ids),
                "shift_days": shift_days,
                "direction": direction,
                "applied_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            last_op_error = None
            with state.lock:
                previous_op = state.last_op

            def remember(op: dict | None) -> None:
                nonlocal last_op_error
                with state.lock:
                    state.last_op = op
                try:
                    if op is None:
                        clear_last_op()
                    else:
                        save_last_op(op)
                    last_op_error = None
                except OSError as exc:
                    last_op_error = f"Could not update undo info in {LAST_OP_PATH}: {exc}"

            if direction == "now":
                set_to = int(time.time())
                record["set_to"] = set_to
                record["originals"] = list(dates_before.items())
                wanted = dict.fromkeys(dates_before, set_to)
                # Saved BEFORE writing: once the write lands, this is the only
                # record of the old dates, even if the app dies right after.
                remember(record)
                if last_op_error:
                    with state.lock:
                        state.last_op = previous_op
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": f"{last_op_error}. The original dates could not be saved, "
                            "so this could not have been undone. Nothing was changed."
                        },
                    )
                    return
                run = lambda: apply_set_date(sqlite_path, db_path, item_ids, set_to)
            elif restoring:
                wanted = dict(restoring["originals"])
                run = lambda: apply_restore(sqlite_path, db_path, wanted, restoring["set_to"])
            else:
                wanted = {}
                run = lambda: apply_shift(sqlite_path, db_path, item_ids, signed_seconds)

            def verify() -> dict:
                if signed_seconds == 0:
                    return verify_dates(db_path, item_ids, dates_before, wanted)
                return verify_shift(db_path, before, signed_seconds)

            try:
                result = run()
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                # Re-read to tell the user what actually happened instead of guessing.
                try:
                    if signed_seconds == 0:
                        changed = sum(
                            1 for i, ts in read_tree_dates(db_path, item_ids).items()
                            if ts != dates_before.get(i)
                        )
                    else:
                        check = verify()
                        changed = check["shifted"] + check["other"]
                    if changed == 0:
                        note = "Re-check of the database confirms nothing was changed."
                        if direction == "now":
                            remember(previous_op)
                    else:
                        note = (
                            f"WARNING: re-check shows {changed} date(s) WERE changed. "
                            "Inspect the database or restore your backup."
                        )
                except sqlite3.Error as verify_exc:
                    note = (
                        f"Could not re-read the database to check ({verify_exc}); "
                        "verify the items manually."
                    )
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{exc} {note}"})
                return

            try:
                check = verify()
                verified = check["ok"]
            except sqlite3.Error:
                check = None
                verified = None

            record["rows_changed"] = result["rows_changed"]
            if restoring:
                # Keep the saved dates unless every one is confirmed back in place.
                if verified:
                    remember(None)
            else:
                remember(record)

            self._send_json(
                HTTPStatus.OK,
                {
                    **public_op(record),
                    "warning": result["warning"],
                    "verified": verified,
                    "verify": check,
                    "last_op_error": last_op_error,
                },
            )

    return Handler


# ---------------------------------------------------------------------------
# Embedded Self-Contained Web UI (HTML + CSS + Vanilla JS)
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Plex Recently Added Backdater</title>
<style>
  :root {
    --bg: #0d0f14;
    --bg-elev: #151821;
    --bg-card: #1b1f2b;
    --bg-hover: #232838;
    --bg-selected: rgba(229, 160, 13, 0.11);
    --border: rgba(255, 255, 255, 0.08);
    --border-strong: rgba(255, 255, 255, 0.16);
    --text: #eef1f7;
    --text-muted: #939db2;
    --text-dim: #677189;
    --accent: #e5a00d;
    --accent-hover: #f5b324;
    --accent-text: #111318;
    --green: #34d399;
    --green-bg: rgba(52, 211, 153, 0.12);
    --red: #f87171;
    --red-bg: rgba(248, 113, 113, 0.13);
    --amber: #fbbf24;
    --amber-bg: rgba(251, 191, 36, 0.13);
    --radius: 10px;
    --radius-sm: 7px;
    --shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
    --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, Helvetica, Arial, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--font);
    font-size: 14px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }

  .app {
    max-width: 1180px;
    margin: 0 auto;
    padding: 24px 20px 104px;
  }

  /* Header */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    margin-bottom: 18px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .brand-icon {
    width: 38px;
    height: 38px;
    border-radius: 10px;
    background: linear-gradient(135deg, #e5a00d 0%, #c97d06 100%);
    color: #111318;
    display: grid;
    place-items: center;
    font-weight: 800;
    font-size: 18px;
    box-shadow: 0 4px 14px rgba(229, 160, 13, 0.3);
    flex-shrink: 0;
  }
  .brand h1 {
    margin: 0;
    font-size: 19px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .brand p {
    margin: 1px 0 0;
    font-size: 12.5px;
    color: var(--text-muted);
  }
  .topbar-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Buttons */
  button, select, input {
    font-family: inherit;
    font-size: 13.5px;
  }
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    padding: 8px 13px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border-strong);
    background: var(--bg-card);
    color: var(--text);
    font-weight: 500;
    cursor: pointer;
    transition: background 0.15s, border-color 0.15s, transform 0.08s;
    white-space: nowrap;
  }
  .btn:hover:not(:disabled) {
    background: var(--bg-hover);
    border-color: rgba(255, 255, 255, 0.24);
  }
  .btn:active:not(:disabled) { transform: translateY(1px); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary {
    background: var(--accent);
    border-color: var(--accent);
    color: var(--accent-text);
    font-weight: 600;
  }
  .btn-primary:hover:not(:disabled) {
    background: var(--accent-hover);
    border-color: var(--accent-hover);
  }
  .btn-ghost {
    background: transparent;
    border-color: var(--border);
  }
  .btn-danger-ghost {
    background: transparent;
    border-color: rgba(248, 113, 113, 0.3);
    color: var(--red);
  }
  .btn-danger-ghost:hover:not(:disabled) {
    background: var(--red-bg);
    border-color: rgba(248, 113, 113, 0.5);
  }
  .btn-sm { padding: 5px 10px; font-size: 12.5px; }

  /* Status Strip */
  .status-strip {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }
  .status-card {
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 11px 14px;
    display: flex;
    align-items: center;
    gap: 11px;
    min-width: 0;
  }
  .status-card.ok { border-color: rgba(52, 211, 153, 0.22); }
  .status-card.warn { border-color: rgba(251, 191, 36, 0.35); background: rgba(251, 191, 36, 0.04); }
  .status-card.err { border-color: rgba(248, 113, 113, 0.4); background: rgba(248, 113, 113, 0.05); }
  .dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    flex-shrink: 0;
    background: var(--text-dim);
  }
  .dot.ok { background: var(--green); box-shadow: 0 0 8px rgba(52, 211, 153, 0.6); }
  .dot.warn { background: var(--amber); box-shadow: 0 0 8px rgba(251, 191, 36, 0.6); }
  .dot.err { background: var(--red); box-shadow: 0 0 8px rgba(248, 113, 113, 0.65); }
  .status-body { min-width: 0; flex: 1; }
  .status-label {
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-dim);
    font-weight: 600;
  }
  .status-value {
    font-size: 13px;
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-sub {
    font-size: 11.5px;
    color: var(--text-muted);
    font-family: var(--mono);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Alert banner */
  .banner {
    border-radius: var(--radius);
    padding: 12px 15px;
    margin-bottom: 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 13px;
  }
  .banner.warn {
    background: var(--amber-bg);
    border: 1px solid rgba(251, 191, 36, 0.35);
    color: #fde68a;
  }
  .banner.err {
    background: var(--red-bg);
    border: 1px solid rgba(248, 113, 113, 0.4);
    color: #fecaca;
  }
  .banner.ok {
    background: var(--green-bg);
    border: 1px solid rgba(52, 211, 153, 0.35);
    color: #a7f3d0;
  }
  .hidden { display: none !important; }

  /* Settings Drawer */
  .settings-panel {
    background: var(--bg-elev);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius);
    padding: 16px;
    margin-bottom: 16px;
  }
  .settings-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }
  @media (max-width: 760px) { .settings-grid { grid-template-columns: 1fr; } }
  .field label {
    display: block;
    font-size: 12px;
    font-weight: 600;
    color: var(--text-muted);
    margin-bottom: 5px;
  }
  .input, .select {
    width: 100%;
    padding: 8px 11px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border-strong);
    background: var(--bg);
    color: var(--text);
    outline: none;
    transition: border-color 0.15s;
  }
  .input:focus, .select:focus { border-color: var(--accent); }
  .input.invalid, .input.invalid:focus { border-color: var(--red); background: var(--red-bg); }
  .input-mono { font-family: var(--mono); font-size: 12.5px; }
  .settings-footer {
    margin-top: 12px;
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }

  /* Main Panel & Toolbar */
  .panel {
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow: hidden;
  }
  .toolbar {
    padding: 13px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .toolbar-left, .toolbar-right {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .search-wrap {
    position: relative;
    width: 280px;
    max-width: 100%;
  }
  .search-wrap input {
    padding-left: 32px;
    padding-right: 28px;
  }
  .search-icon {
    position: absolute;
    left: 10px;
    top: 50%;
    transform: translateY(-50%);
    color: var(--text-dim);
    pointer-events: none;
    font-size: 13px;
  }
  .search-clear {
    position: absolute;
    right: 6px;
    top: 50%;
    transform: translateY(-50%);
    background: none;
    border: none;
    color: var(--text-muted);
    cursor: pointer;
    padding: 2px 5px;
    font-size: 14px;
    line-height: 1;
  }
  .search-clear:hover { color: var(--text); }

  .pill-toggle {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 7px 11px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: transparent;
    color: var(--text-muted);
    cursor: pointer;
    font-size: 13px;
  }
  .pill-toggle.active {
    background: rgba(229, 160, 13, 0.14);
    border-color: rgba(229, 160, 13, 0.5);
    color: var(--accent-hover);
    font-weight: 600;
  }
  .badge {
    background: rgba(255, 255, 255, 0.12);
    color: var(--text);
    padding: 1px 6px;
    border-radius: 999px;
    font-size: 11.5px;
    font-variant-numeric: tabular-nums;
  }
  .pill-toggle.active .badge {
    background: var(--accent);
    color: var(--accent-text);
  }

  .inline-control {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--text-muted);
    font-size: 12.5px;
  }
  .inline-control .select {
    width: auto;
    padding: 6px 9px;
    font-size: 12.5px;
  }
  .inline-control .input {
    width: 78px;
    padding: 6px 8px;
    font-size: 12.5px;
  }

  /* Table */
  .table-wrap { overflow-x: auto; }
  table {
    width: 100%;
    border-collapse: collapse;
    text-align: left;
  }
  thead th {
    padding: 10px 14px;
    font-size: 11.5px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--text-dim);
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid var(--border);
    user-select: none;
  }
  tbody tr {
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.1s;
  }
  tbody tr:last-child { border-bottom: none; }
  tbody tr:hover { background: var(--bg-hover); }
  tbody tr.selected { background: var(--bg-selected); }
  tbody tr.selected:hover { background: rgba(229, 160, 13, 0.17); }
  td {
    padding: 10px 14px;
    vertical-align: middle;
  }
  .col-check { width: 42px; text-align: center; }
  .col-rank {
    width: 64px;
    font-family: var(--mono);
    font-size: 12.5px;
    color: var(--text-dim);
    font-variant-numeric: tabular-nums;
  }
  .col-name { font-weight: 500; color: var(--text); }
  .col-details { color: var(--text-muted); }
  .type-tag {
    display: inline-block;
    font-size: 10.5px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 1px 6px;
    margin-right: 6px;
    border-radius: 4px;
    border: 1px solid var(--border-strong);
    color: var(--text-muted);
    vertical-align: 1px;
    white-space: nowrap;
  }
  .type-tag.movie { color: #93c5fd; border-color: rgba(147, 197, 253, 0.35); }
  .type-tag.show { color: #c4b5fd; border-color: rgba(196, 181, 253, 0.35); }
  .type-tag.album { color: #6ee7b7; border-color: rgba(110, 231, 183, 0.35); }
  .newest-note { display: block; font-size: 11.5px; color: var(--text-dim); margin-top: 2px; }
  .col-title { color: #d5dce9; }
  .col-date {
    width: 225px;
    font-family: var(--mono);
    font-size: 12.5px;
    color: var(--text-muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .lib-tag {
    display: block;
    font-size: 11.5px;
    color: var(--text-dim);
    margin-top: 2px;
  }
  .target-preview {
    display: block;
    font-size: 11.5px;
    color: var(--accent-hover);
    margin-top: 2px;
  }
  input[type="checkbox"] {
    width: 16px;
    height: 16px;
    accent-color: var(--accent);
    cursor: pointer;
    vertical-align: middle;
  }

  .empty-state {
    padding: 48px 20px;
    text-align: center;
    color: var(--text-muted);
  }
  .empty-state h3 { margin: 0 0 6px; color: var(--text); font-size: 15px; }
  .empty-state p { margin: 0; font-size: 13px; }

  /* Pagination */
  .pager {
    padding: 12px 16px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 12.5px;
    color: var(--text-muted);
  }
  .pager-controls { display: flex; align-items: center; gap: 8px; }
  .hint-keys { color: var(--text-dim); font-size: 12px; }
  kbd {
    background: var(--bg-card);
    border: 1px solid var(--border-strong);
    border-radius: 4px;
    padding: 1px 5px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-muted);
  }

  /* Sticky Selection Action Bar */
  .action-bar {
    position: fixed;
    left: 50%;
    bottom: 20px;
    transform: translateX(-50%) translateY(120px);
    width: min(920px, calc(100% - 28px));
    background: rgba(24, 28, 39, 0.96);
    backdrop-filter: blur(12px);
    border: 1px solid rgba(229, 160, 13, 0.45);
    border-radius: 12px;
    padding: 12px 16px;
    box-shadow: var(--shadow);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    transition: transform 0.2s cubic-bezier(0.2, 0.8, 0.2, 1), opacity 0.2s;
    opacity: 0;
    pointer-events: none;
    z-index: 40;
  }
  .action-bar.visible {
    transform: translateX(-50%) translateY(0);
    opacity: 1;
    pointer-events: auto;
  }
  .action-summary {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .action-count {
    font-weight: 700;
    color: var(--accent-hover);
    font-variant-numeric: tabular-nums;
  }
  .action-controls {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Modal */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(5, 7, 11, 0.75);
    backdrop-filter: blur(4px);
    display: grid;
    place-items: center;
    padding: 20px;
    z-index: 80;
  }
  .modal {
    width: min(700px, 100%);
    max-height: 88vh;
    background: var(--bg-elev);
    border: 1px solid var(--border-strong);
    border-radius: 12px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  .modal-header {
    padding: 16px 20px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .modal-header h2 { margin: 0; font-size: 16.5px; }
  .modal-body {
    padding: 16px 20px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  /* Keep each section at its natural height; the body scrolls instead of
     squashing the item list when the dialog is taller than the window. */
  .modal-body > * { flex-shrink: 0; }
  .preview-list {
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
    max-height: 270px;
    overflow-y: auto;
  }
  .preview-item {
    padding: 9px 12px;
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
  }
  .preview-item:last-child { border-bottom: none; }
  .preview-name { font-size: 13px; }
  .preview-name strong { color: var(--text); }
  .preview-dates {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--text-muted);
    white-space: nowrap;
  }
  .preview-dates .new-date { color: var(--accent-hover); font-weight: 600; }
  .descendant-note {
    font-size: 13px;
    color: var(--text-muted);
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 9px 12px;
  }
  .safety-check {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    padding: 12px;
    border-radius: var(--radius-sm);
    background: rgba(251, 191, 36, 0.08);
    border: 1px solid rgba(251, 191, 36, 0.3);
    cursor: pointer;
    user-select: none;
  }
  .safety-check input { margin-top: 2px; flex-shrink: 0; }
  .safety-check span { font-size: 13px; color: #fef3c7; }
  .modal-footer {
    padding: 14px 20px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }

  /* Toast */
  .toast-wrap {
    position: fixed;
    top: 18px;
    right: 18px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    z-index: 100;
    max-width: min(420px, calc(100% - 36px));
  }
  .toast {
    background: var(--bg-card);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius-sm);
    padding: 11px 14px;
    box-shadow: var(--shadow);
    font-size: 13px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .toast.ok { border-color: rgba(52, 211, 153, 0.5); }
  .toast.err { border-color: rgba(248, 113, 113, 0.55); color: #fecaca; }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <div class="brand-icon" aria-hidden="true">&#9654;</div>
      <div>
        <h1>Plex Recently Added Backdater</h1>
        <p>Shift Recently Added dates for movies, TV shows &amp; music albums (and everything inside them) via Plex SQLite</p>
      </div>
    </div>
    <div class="topbar-actions">
      <button class="btn" id="btnBackup" type="button" title="Copy the Plex database to a timestamped backup file">Backup DB</button>
      <button class="btn" id="btnRefresh" type="button" title="Reload items and status from disk">Refresh</button>
      <button class="btn" id="btnSettings" type="button">Settings</button>
      <button class="btn btn-danger-ghost" id="btnQuit" type="button" title="Stop the local web server">Quit</button>
    </div>
  </header>

  <section class="status-strip" aria-label="Environment status">
    <div class="status-card" id="cardPlex">
      <span class="dot" id="dotPlex"></span>
      <div class="status-body">
        <div class="status-label">Plex Media Server</div>
        <div class="status-value" id="valPlex">Checking...</div>
        <div class="status-sub" id="subPlex">Stop Plex before writing</div>
      </div>
    </div>
    <div class="status-card" id="cardDb">
      <span class="dot" id="dotDb"></span>
      <div class="status-body">
        <div class="status-label">Library Database</div>
        <div class="status-value" id="valDb">Checking...</div>
        <div class="status-sub" id="subDb" title=""></div>
      </div>
    </div>
    <div class="status-card" id="cardSqlite">
      <span class="dot" id="dotSqlite"></span>
      <div class="status-body">
        <div class="status-label">Plex SQLite Binary</div>
        <div class="status-value" id="valSqlite">Checking...</div>
        <div class="status-sub" id="subSqlite" title=""></div>
      </div>
    </div>
  </section>

  <div class="banner err hidden" id="bannerAlert">
    <span id="bannerAlertText"></span>
    <button class="btn btn-sm" id="bannerAlertBtn" type="button">Open Settings</button>
  </div>

  <div class="banner ok hidden" id="bannerResult">
    <span id="bannerResultText"></span>
    <div style="display:flex;gap:8px;align-items:center;">
      <button class="btn btn-sm hidden" id="btnUndoLast" type="button">Undo This Shift</button>
      <button class="btn btn-sm btn-ghost" id="btnDismissResult" type="button">Dismiss</button>
    </div>
  </div>

  <section class="settings-panel hidden" id="settingsPanel" aria-label="Path configuration">
    <div class="settings-grid">
      <div class="field">
        <label for="inputDbPath">Plex Database Path (com.plexapp.plugins.library.db)</label>
        <input class="input input-mono" id="inputDbPath" type="text" placeholder="Auto-detected path">
      </div>
      <div class="field">
        <label for="inputSqlitePath">Plex SQLite Binary Path</label>
        <input class="input input-mono" id="inputSqlitePath" type="text" placeholder="Auto-detected path">
      </div>
    </div>
    <div class="settings-footer">
      <button class="btn btn-ghost btn-sm" id="btnResetConfig" type="button">Auto-Detect Defaults</button>
      <button class="btn btn-primary btn-sm" id="btnSaveConfig" type="button">Save &amp; Reload</button>
    </div>
  </section>

  <main class="panel">
    <div class="toolbar">
      <div class="toolbar-left">
        <div class="search-wrap">
          <span class="search-icon" aria-hidden="true">&#128269;</span>
          <input class="input" id="searchInput" type="text" placeholder="Filter by title, artist or year (press /)" autocomplete="off">
          <button class="search-clear hidden" id="searchClear" type="button" title="Clear filter">&times;</button>
        </div>
        <button class="pill-toggle" id="btnSelectedOnly" type="button">
          Selected <span class="badge" id="selectedBadge">0</span>
        </button>
      </div>
      <div class="toolbar-right">
        <label class="inline-control hidden" id="libraryControl">
          Library
          <select class="select" id="selectLibrary">
            <option value="">All libraries</option>
          </select>
        </label>
        <label class="inline-control">
          Fetch
          <select class="select" id="selectLimit">
            <option value="50">50</option>
            <option value="100" selected>100</option>
            <option value="250">250</option>
            <option value="500">500</option>
            <option value="0">All</option>
          </select>
        </label>
        <label class="inline-control">
          Per page
          <select class="select" id="selectPageSize">
            <option value="25" selected>25</option>
            <option value="50">50</option>
            <option value="100">100</option>
          </select>
        </label>
      </div>
    </div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th class="col-check">
              <input type="checkbox" id="checkPage" title="Select / deselect all rows on this page" aria-label="Select all on page">
            </th>
            <th class="col-rank">#</th>
            <th>Title</th>
            <th>Details</th>
            <th class="col-date">Added At</th>
          </tr>
        </thead>
        <tbody id="itemTbody">
          <tr>
            <td colspan="5" class="empty-state"><h3>Loading...</h3></td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="pager">
      <div>
        <span id="pagerSummary">0 items</span>
        <span class="hint-keys">&nbsp;&middot;&nbsp;Tip: <kbd>Shift</kbd>+Click selects a range, <kbd>/</kbd> searches</span>
      </div>
      <div class="pager-controls">
        <button class="btn btn-sm" id="btnPrev" type="button">&larr; Prev</button>
        <span id="pagerPage">Page 1 / 1</span>
        <button class="btn btn-sm" id="btnNext" type="button">Next &rarr;</button>
      </div>
    </div>
  </main>
</div>

<!-- Sticky Bottom Action Bar -->
<div class="action-bar" id="actionBar" role="region" aria-label="Selection actions">
  <div class="action-summary">
    <span class="action-count" id="actionCount">0 items selected</span>
    <button class="btn btn-sm btn-ghost" id="btnClearSel" type="button">Clear</button>
  </div>
  <div class="action-controls">
    <label class="inline-control">
      Action
      <select class="select" id="selectDirection">
        <option value="back" selected>Backdate (-)</option>
        <option value="forward">Shift forward (+)</option>
        <option value="now">Set to current date</option>
      </select>
    </label>
    <label class="inline-control" id="amountControl">
      Amount
      <select class="select" id="selectShiftPreset">
        <option value="30">30 days</option>
        <option value="180">6 months (180d)</option>
        <option value="365" selected>1 year (365d)</option>
        <option value="730">2 years (730d)</option>
        <option value="custom">Custom days...</option>
      </select>
    </label>
    <input class="input hidden" id="inputCustomDays" type="number" min="1" max="__MAX_SHIFT_DAYS__" step="1" value="365" style="width:86px;" aria-label="Custom days">
    <button class="btn btn-primary" id="btnReview" type="button">Review &amp; Apply &rarr;</button>
  </div>
</div>

<!-- Confirmation Modal -->
<div class="modal-backdrop hidden" id="modalBackdrop" role="dialog" aria-modal="true" aria-labelledby="modalTitle">
  <div class="modal">
    <div class="modal-header">
      <h2 id="modalTitle">Confirm Database Update</h2>
      <button class="btn btn-sm btn-ghost" id="btnModalClose" type="button" aria-label="Close">&times;</button>
    </div>
    <div class="modal-body">
      <div class="banner err hidden" id="modalPlexWarn" style="margin-bottom:0;">
        <span id="modalPlexWarnText"></span>
        <label class="hidden" id="forceRunningLabel" style="display:flex;gap:8px;align-items:center;font-size:12.5px;cursor:pointer;">
          <input type="checkbox" id="checkForceRunning">
          Detection is wrong: Plex is really stopped. Write anyway.
        </label>
      </div>

      <div id="modalSummaryText" style="font-size:13.5px;color:var(--text);"></div>

      <div class="preview-list" id="previewList"></div>

      <div class="descendant-note" id="descendantNote"></div>

      <label class="safety-check">
        <input type="checkbox" id="checkSafety">
        <span><strong>Required safety check:</strong> I have completely closed Plex Media Server and backed up my database.</span>
      </label>
    </div>
    <div class="modal-footer">
      <div style="display:flex;align-items:center;gap:8px;">
        <button class="btn btn-sm" id="btnModalBackup" type="button">Create Backup Now</button>
        <span id="modalBackupStatus" style="font-size:12px;color:var(--text-muted);"></span>
      </div>
      <div style="display:flex;gap:8px;margin-left:auto;">
        <button class="btn" id="btnModalCancel" type="button">Cancel</button>
        <button class="btn btn-primary" id="btnModalApply" type="button" disabled>Apply Changes</button>
      </div>
    </div>
  </div>
</div>

<div class="toast-wrap" id="toastWrap" aria-live="polite"></div>

<script>
(() => {
  const SESSION_TOKEN = "__SESSION_TOKEN__";
  const MAX_SHIFT_DAYS = __MAX_SHIFT_DAYS__;

  const state = {
    status: null,
    items: [],
    totalInDb: 0,
    libraries: [],
    section: "",
    limit: 100,
    pageSize: 25,
    page: 0,
    query: "",
    selectedOnly: false,
    selectedIds: new Set(),
    lastClickedIndex: null,
    pendingApply: null,
    lastOp: null,
    dbPath: null, // database the list, selection and Undo below belong to
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    if (bytes == null) return "";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let i = 0;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function formatEpoch(sec) {
    if (sec == null) return "unknown";
    const d = new Date(sec * 1000);
    if (Number.isNaN(d.getTime())) return "invalid";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function toast(message, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.innerHTML = `<span>${escapeHtml(message)}</span>`;
    $("toastWrap").appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 4500);
  }

  async function api(url, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.method && opts.method !== "GET") {
      headers["Content-Type"] = "application/json";
      headers["X-Session-Token"] = SESSION_TOKEN;
    }
    const res = await fetch(url, Object.assign({}, opts, { headers }));
    let data = {};
    try { data = await res.json(); } catch (_) {}
    if (!res.ok) {
      throw Object.assign(new Error(data.error || `Request failed (${res.status})`), { status: res.status });
    }
    return data;
  }

  function getShiftSpec() {
    const preset = $("selectShiftPreset").value;
    const direction = $("selectDirection").value;
    if (direction === "now") return { shift_days: 0, direction, valid: true, error: "" };
    if (preset !== "custom") {
      return { shift_days: parseInt(preset, 10), direction, valid: true, error: "" };
    }
    const raw = $("inputCustomDays").value.trim();
    const days = Number(raw);
    if (raw === "" || !Number.isInteger(days) || days < 1 || days > MAX_SHIFT_DAYS) {
      return {
        shift_days: null,
        direction,
        valid: false,
        error: `Custom days must be a whole number from 1 to ${MAX_SHIFT_DAYS}.`,
      };
    }
    return { shift_days: days, direction, valid: true, error: "" };
  }

  // What a change did, e.g. "backdated 2 items by 30 days".
  function describeOp(op, n) {
    const items = plural(n, "item");
    if (op.direction === "now") return `set ${items} to the current date`;
    if (op.direction === "restore") return `put back the original dates of ${items}`;
    return `${op.direction === "back" ? "backdated" : "shifted forward"} ${items} by ${plural(op.shift_days, "day")}`;
  }

  function updateAmountControls() {
    const now = $("selectDirection").value === "now";
    $("amountControl").classList.toggle("hidden", now);
    $("inputCustomDays").classList.toggle("hidden", now || $("selectShiftPreset").value !== "custom");
  }

  function updateReviewButton() {
    const spec = getShiftSpec();
    const input = $("inputCustomDays");
    input.classList.toggle("invalid", !spec.valid);
    input.title = spec.error;
    $("btnReview").disabled =
      state.selectedIds.size === 0 || !state.status?.sqlite_exists || !spec.valid;
    $("btnReview").title = spec.error;
  }

  const TYPE_LABELS = { movie: "Movie", show: "TV show", album: "Album" };
  const KIND_NOUNS = { movies: "movie", tv: "show", music: "album" };
  const PLURALS = { season: "seasons", episode: "episodes", track: "tracks", other: "other rows" };

  function plural(n, word, many) {
    return `${n.toLocaleString()} ${n === 1 ? word : (many || word + "s")}`;
  }

  function describeDescendants(byType) {
    const order = ["season", "episode", "track", "other"];
    const parts = order
      .filter((k) => byType && byType[k])
      .map((k) => plural(byType[k], k === "other" ? "other row" : k, PLURALS[k]));
    if (!parts.length) return "";
    return parts.length === 1 ? parts[0] : parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1];
  }

  function getFilteredItems() {
    const needle = state.query.trim().toLowerCase();
    return state.items.filter((a) => {
      if (state.selectedOnly && !state.selectedIds.has(a.id)) return false;
      if (!needle) return true;
      return a.title.toLowerCase().includes(needle)
        || (a.details || "").toLowerCase().includes(needle)
        || (TYPE_LABELS[a.type] || "").toLowerCase().includes(needle);
    });
  }

  function renderStatus() {
    const st = state.status;
    if (!st) return;

    // Plex process card
    const ps = st.plex_status || {};
    const cardPlex = $("cardPlex");
    const dotPlex = $("dotPlex");
    cardPlex.className = "status-card";
    dotPlex.className = "dot";
    $("subPlex").title = "";
    if (ps.running === true) {
      cardPlex.classList.add("err");
      dotPlex.classList.add("err");
      $("valPlex").textContent = "Plex Is Running!";
      $("subPlex").textContent = "Close Plex Media Server before writing";
    } else if (ps.wal_present) {
      cardPlex.classList.add("warn");
      dotPlex.classList.add("warn");
      $("valPlex").textContent = "Unflushed WAL Data Present";
      $("subPlex").textContent = `${formatBytes(ps.wal_bytes)} in -wal; Plex may not have shut down cleanly`;
      $("subPlex").title =
        "The -wal file holds database changes that were never folded into the main file. " +
        "That usually means Plex crashed or is still running somewhere this app can't see. " +
        "Start and cleanly stop Plex once to flush it, or make sure Plex is really stopped before writing.";
    } else if (ps.running === false) {
      cardPlex.classList.add("ok");
      dotPlex.classList.add("ok");
      $("valPlex").textContent = "Not Running";
      $("subPlex").textContent = "Safe to inspect; back up before writing";
    } else {
      cardPlex.classList.add("warn");
      dotPlex.classList.add("warn");
      $("valPlex").textContent = "Verify Manually";
      $("subPlex").textContent = ps.detail || "Ensure Plex is stopped";
    }

    // DB card
    const cardDb = $("cardDb");
    const dotDb = $("dotDb");
    cardDb.className = "status-card " + (st.db_exists ? "ok" : "err");
    dotDb.className = "dot " + (st.db_exists ? "ok" : "err");
    $("valDb").textContent = st.db_exists
      ? `Found (${formatBytes(st.db_size)})`
      : "Database Not Found";
    $("subDb").textContent = st.db_path || st.db_error || "Not configured";
    $("subDb").title = st.db_path || "";

    // Plex SQLite card
    const cardSql = $("cardSqlite");
    const dotSql = $("dotSqlite");
    cardSql.className = "status-card " + (st.sqlite_exists ? "ok" : "warn");
    dotSql.className = "dot " + (st.sqlite_exists ? "ok" : "warn");
    $("valSqlite").textContent = st.sqlite_exists ? "Ready for Writes" : "Binary Not Found";
    $("subSqlite").textContent = st.sqlite_path || st.sqlite_error || "Not configured";
    $("subSqlite").title = st.sqlite_path || "";

    // Settings inputs
    $("inputDbPath").value = st.db_path || "";
    $("inputSqlitePath").value = st.sqlite_path || "";

    // Alert banner
    const issues = [];
    if (!st.db_exists) issues.push(st.db_error || "Plex database file was not found.");
    if (st.owner_warning) issues.push(st.owner_warning);
    if (!st.sqlite_exists) issues.push(st.sqlite_error || "'Plex SQLite' binary was not found (required for writes).");
    if (issues.length) {
      $("bannerAlertText").textContent = issues.join(" ");
      $("bannerAlert").classList.remove("hidden");
    } else {
      $("bannerAlert").classList.add("hidden");
    }

    $("btnBackup").disabled = !st.db_exists;
    if (st.last_backup) {
      $("modalBackupStatus").textContent = `Backed up at ${st.last_backup.created_at}`;
      $("modalBackupStatus").title = st.last_backup.backup_path;
    } else {
      $("modalBackupStatus").textContent = "";
      $("modalBackupStatus").title = "";
    }
  }

  function renderTable() {
    const filtered = getFilteredItems();
    const pages = Math.max(1, Math.ceil(filtered.length / state.pageSize));
    if (state.page >= pages) state.page = pages - 1;
    if (state.page < 0) state.page = 0;

    const start = state.page * state.pageSize;
    const chunk = filtered.slice(start, start + state.pageSize);
    const shiftSpec = getShiftSpec();
    const deltaSec = shiftSpec.valid
      ? shiftSpec.shift_days * 86400 * (shiftSpec.direction === "back" ? -1 : 1)
      : null;

    // Only label rows with their library when several are mixed in one list.
    const showLibrary = state.libraries.length > 1 && state.section === "";

    const tbody = $("itemTbody");
    if (!state.status || !state.status.db_exists) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">
        <h3>Plex database not connected</h3>
        <p>Click <strong>Settings</strong> above to set the path to <code>com.plexapp.plugins.library.db</code>.</p>
      </td></tr>`;
    } else if (chunk.length === 0) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">
        <h3>Nothing to show</h3>
        <p>${state.query || state.selectedOnly ? "Try clearing your filter or search query." : "No movies, TV shows or music albums were found in this database."}</p>
      </td></tr>`;
    } else {
      tbody.innerHTML = chunk.map((a, idx) => {
        const checked = state.selectedIds.has(a.id);
        const target = shiftSpec.direction === "now"
          ? Math.floor(Date.now() / 1000)
          : (a.added_at != null && deltaSec != null ? a.added_at + deltaSec : null);
        const targetHtml = checked && target != null
          ? `<span class="target-preview">&rarr; ${escapeHtml(formatEpoch(target))}</span>`
          : "";
        const newestHtml = a.newest_added_at_fmt
          ? `<span class="newest-note" title="Newest ${a.type === "show" ? "season/episode" : "track"} inside">newest inside: ${escapeHtml(a.newest_added_at_fmt)}</span>`
          : "";
        return `<tr data-id="${a.id}" data-idx="${start + idx}" class="${checked ? "selected" : ""}">
          <td class="col-check"><input type="checkbox" ${checked ? "checked" : ""} aria-label="Select ${escapeHtml(a.title)}"></td>
          <td class="col-rank">${a.rank}</td>
          <td class="col-name">${escapeHtml(a.title)}${showLibrary && a.library ? `<span class="lib-tag">${escapeHtml(a.library)}</span>` : ""}</td>
          <td class="col-details"><span class="type-tag ${escapeHtml(a.type)}">${escapeHtml(TYPE_LABELS[a.type] || a.type)}</span>${escapeHtml(a.details || "")}</td>
          <td class="col-date">${escapeHtml(a.added_at_fmt)}${newestHtml}${targetHtml}</td>
        </tr>`;
      }).join("");
    }

    // Header select-all checkbox state
    const checkPage = $("checkPage");
    const pageIds = chunk.map((a) => a.id);
    const selectedOnPage = pageIds.filter((id) => state.selectedIds.has(id)).length;
    checkPage.disabled = pageIds.length === 0;
    checkPage.checked = pageIds.length > 0 && selectedOnPage === pageIds.length;
    checkPage.indeterminate = selectedOnPage > 0 && selectedOnPage < pageIds.length;

    // Pager text
    const showingStart = filtered.length ? start + 1 : 0;
    const showingEnd = start + chunk.length;
    const scope = state.section !== "" ? "in this library" : "in DB";
    const extra = state.totalInDb > state.items.length
      ? ` (loaded ${state.items.length} most recent of ${state.totalInDb.toLocaleString()} ${scope})`
      : ` (${state.totalInDb.toLocaleString()} total ${scope})`;
    $("pagerSummary").textContent = `Showing ${showingStart}-${showingEnd} of ${filtered.length}${extra}`;
    $("pagerPage").textContent = `Page ${state.page + 1} / ${pages}`;
    $("btnPrev").disabled = state.page <= 0;
    $("btnNext").disabled = state.page >= pages - 1;

    // Selection UI
    const count = state.selectedIds.size;
    $("selectedBadge").textContent = String(count);
    $("btnSelectedOnly").classList.toggle("active", state.selectedOnly);
    $("actionCount").textContent = `${plural(count, "item")} selected`;
    $("actionBar").classList.toggle("visible", count > 0);
    updateReviewButton();
  }

  function renderLibraryControl() {
    const libs = state.libraries;
    // Shown whenever there is any library to pick, so a single movie or TV
    // library can still be chosen on its own.
    $("libraryControl").classList.toggle("hidden", libs.length === 0);
    $("selectLibrary").innerHTML =
      `<option value="">All libraries</option>` +
      libs.map((l) =>
        `<option value="${l.id}">${escapeHtml(l.name)} (${plural(l.item_count, KIND_NOUNS[l.kind] || "item")})</option>`
      ).join("");
    $("selectLibrary").value = state.section;
  }

  function showRestoredLastOp(op) {
    state.lastOp = op;
    const n = op.item_count ?? op.item_ids.length;
    $("bannerResultText").textContent =
      `Last change (${op.applied_at}): ${describeOp(op, n)}. You can still undo it.`;
    $("bannerResult").className = "banner ok";
    $("btnUndoLast").classList.remove("hidden");
  }

  async function loadAll() {
    try {
      state.status = await api("/api/status");
      renderStatus();
      if (state.dbPath !== state.status.db_path) {
        // First load, or the database was switched. Item IDs overlap between
        // databases, so nothing picked in the old one may carry over.
        state.dbPath = state.status.db_path;
        state.selectedIds.clear();
        state.selectedOnly = false;
        state.lastClickedIndex = null;
        state.lastOp = null;
        state.items = [];
        closeModal();
        $("bannerResult").classList.add("hidden");
        // Offer Undo for a change made to this database earlier.
        if (state.status.last_op) showRestoredLastOp(state.status.last_op);
      }
    } catch (err) {
      toast(err.message, "err");
      return;
    }

    if (!state.status.db_exists) {
      state.items = [];
      state.totalInDb = 0;
      renderTable();
      return;
    }

    try {
      const data = await api(
        `/api/items?limit=${encodeURIComponent(state.limit)}&section=${encodeURIComponent(state.section)}`
      );
      state.libraries = data.libraries || [];
      if (state.section !== "" && !state.libraries.some((l) => String(l.id) === state.section)) {
        // The chosen library no longer has items (or was removed): fall back to all.
        state.section = "";
        renderLibraryControl();
        return loadAll();
      }
      renderLibraryControl();
      state.items = data.items || [];
      state.totalInDb = data.total_count || 0;
      // Prune selected IDs that are no longer in the loaded list
      const validIds = new Set(state.items.map((a) => a.id));
      for (const id of [...state.selectedIds]) {
        if (!validIds.has(id)) state.selectedIds.delete(id);
      }
      renderTable();
    } catch (err) {
      toast(err.message, "err");
      state.items = [];
      renderTable();
    }
  }

  async function runBackup(buttonEl) {
    const prevText = buttonEl.textContent;
    buttonEl.disabled = true;
    buttonEl.textContent = "Backing up...";
    try {
      const info = await api("/api/backup", { method: "POST", body: "{}" });
      if (state.status) state.status.last_backup = info;
      $("modalBackupStatus").textContent = `Backed up at ${info.created_at}`;
      $("modalBackupStatus").title = info.backup_path;
      toast(`Backup created: ${info.filename} (${formatBytes(info.size_bytes)})`, "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      buttonEl.disabled = false;
      buttonEl.textContent = prevText;
    }
  }

  async function openReviewModal(overrideSpec = null) {
    const ids = overrideSpec ? overrideSpec.item_ids : [...state.selectedIds];
    if (!ids.length) return;
    const spec = overrideSpec || getShiftSpec();
    if (!overrideSpec && !spec.valid) {
      toast(spec.error, "err");
      return;
    }

    const dbPath = spec.db_path || state.dbPath;
    $("btnReview").disabled = true;
    try {
      const preview = await api("/api/preview", {
        method: "POST",
        body: JSON.stringify({
          item_ids: ids,
          shift_days: spec.shift_days,
          direction: spec.direction,
          db_path: dbPath,
        }),
      });
      state.pendingApply = {
        item_ids: preview.items.map((a) => a.id),
        shift_days: preview.shift_days,
        direction: preview.direction,
        db_path: dbPath,
      };

      const count = `<strong>${plural(preview.items.length, "item")}</strong>`;
      if (preview.direction === "now") {
        $("modalSummaryText").innerHTML =
          `You are about to set ${count} to <strong>the current date and time</strong>, so ${preview.items.length === 1 ? "it counts" : "they count"} as just added:`;
      } else if (preview.direction === "restore") {
        $("modalSummaryText").innerHTML = `You are about to <strong>put back the original dates</strong> of ${count}:`;
      } else {
        const verb = preview.direction === "back" ? "backdate" : "shift forward";
        const daysLabel = preview.shift_days === 365 ? "1 year (365 days)" : plural(preview.shift_days, "day");
        $("modalSummaryText").innerHTML =
          `You are about to <strong>${verb}</strong> ${count} by <strong>${daysLabel}</strong> (each relative to its current <code>added_at</code> timestamp):`;
      }

      $("previewList").innerHTML = preview.items.map((a) => `
        <div class="preview-item">
          <div class="preview-name"><span class="type-tag ${escapeHtml(a.type)}">${escapeHtml(TYPE_LABELS[a.type] || a.type)}</span><strong>${escapeHtml(a.title)}</strong>${a.details ? ` &mdash; ${escapeHtml(a.details)}` : ""}${a.library && state.libraries.length > 1 ? ` <span style="color:var(--text-dim);font-size:12px;">(${escapeHtml(a.library)})</span>` : ""}</div>
          <div class="preview-dates">${escapeHtml(a.added_at_fmt)} &rarr; <span class="new-date">${escapeHtml(a.new_added_at_fmt)}</span>${a.newest_added_at_fmt ? `<span class="newest-note">newest inside: ${escapeHtml(a.newest_added_at_fmt)} &rarr; ${escapeHtml(a.new_newest_added_at_fmt)}</span>` : ""}</div>
        </div>
      `).join("");

      $("descendantNote").textContent =
        preview.descendant_count
          ? `${{ now: "Everything inside gets the same date", restore: "Everything inside gets its own original date back" }[preview.direction] || "Everything inside moves by the same amount"}: ${describeDescendants(preview.descendants_by_type)}, all in a single Plex SQLite transaction.`
          : "Nothing is nested inside the selected item" + (preview.items.length === 1 ? "" : "s") + "; only " + (preview.items.length === 1 ? "its" : "their") + " own date changes.";

      const ps = preview.plex_status || {};
      if (ps.running === true || ps.wal_present) {
        $("modalPlexWarnText").textContent = ps.running
          ? "Warning: Plex Media Server appears to be running right now! Close Plex completely before clicking Apply."
          : `Warning: the database's -wal file holds ${formatBytes(ps.wal_bytes)} of changes not yet folded into the main file, so Plex may not have shut down cleanly. Make sure Plex is fully stopped before writing.`;
        $("modalPlexWarn").classList.remove("hidden");
      } else {
        $("modalPlexWarn").classList.add("hidden");
      }
      $("checkForceRunning").checked = false;
      $("forceRunningLabel").classList.toggle("hidden", ps.running !== true);

      $("checkSafety").checked = false;
      $("btnModalApply").disabled = true;
      $("btnModalApply").textContent = "Apply Changes";
      $("modalBackdrop").classList.remove("hidden");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      updateReviewButton();
    }
  }

  function closeModal() {
    $("modalBackdrop").classList.add("hidden");
    state.pendingApply = null;
  }

  async function executeApply() {
    if (!state.pendingApply || !$("checkSafety").checked) return;
    const btn = $("btnModalApply");
    btn.disabled = true;
    btn.textContent = "Writing to DB...";
    try {
      const res = await api("/api/apply", {
        method: "POST",
        body: JSON.stringify({
          item_ids: state.pendingApply.item_ids,
          shift_days: state.pendingApply.shift_days,
          direction: state.pendingApply.direction,
          db_path: state.pendingApply.db_path,
          confirmed_stopped: true,
          force_running: $("checkForceRunning").checked,
        }),
      });
      closeModal();
      state.selectedIds.clear();
      state.selectedOnly = false;
      state.lastOp = res;

      const rowText = res.rows_changed >= 0
        ? `${res.rows_changed.toLocaleString()} database row${res.rows_changed === 1 ? "" : "s"} modified`
        : "Update committed";
      let verifyText;
      if (res.verified === true) {
        verifyText = " Verified by re-reading the database.";
      } else if (res.verified === false) {
        const v = res.verify || {};
        verifyText = ` WARNING: re-check found only ${v.shifted} of ${v.expected} dates changed as expected. Inspect the database or restore your backup.`;
      } else {
        verifyText = " (Could not re-read the database to verify; check manually.)";
      }
      if (res.warning) verifyText += ` Plex SQLite warning: ${res.warning}`;
      if (res.last_op_error) verifyText += ` (${res.last_op_error}; Undo will only work until you reload.)`;
      $("bannerResultText").textContent =
        `${res.verified === false ? "Committed with problems." : "Success!"} ${rowText} (${describeOp(res, res.item_count)}).${verifyText}`;
      $("bannerResult").className = "banner " + (res.verified === true && !res.warning ? "ok" : "warn");
      // A completed restore has nothing left to undo; a partial one can be retried.
      if (res.direction === "restore") state.lastOp = res.verified ? null : { ...res, direction: "now" };
      $("btnUndoLast").classList.toggle("hidden", !state.lastOp);
      toast(`Updated ${res.rows_changed >= 0 ? res.rows_changed + " rows" : "database"} successfully.`, "ok");
      await loadAll();
    } catch (err) {
      toast(err.message, "err");
      btn.disabled = !$("checkSafety").checked;
      btn.textContent = "Apply Changes";
    }
  }

  // Event wiring
  $("itemTbody").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-id]");
    if (!tr) return;
    const id = parseInt(tr.dataset.id, 10);
    const idx = parseInt(tr.dataset.idx, 10);
    const filtered = getFilteredItems();

    if (e.shiftKey && state.lastClickedIndex != null) {
      window.getSelection()?.removeAllRanges();
      const lo = Math.min(state.lastClickedIndex, idx);
      const hi = Math.max(state.lastClickedIndex, idx);
      const shouldSelect = !state.selectedIds.has(id);
      for (let i = lo; i <= hi; i++) {
        if (filtered[i]) {
          if (shouldSelect) state.selectedIds.add(filtered[i].id);
          else state.selectedIds.delete(filtered[i].id);
        }
      }
    } else {
      if (state.selectedIds.has(id)) state.selectedIds.delete(id);
      else state.selectedIds.add(id);
    }
    state.lastClickedIndex = idx;
    renderTable();
  });

  $("checkPage").addEventListener("change", (e) => {
    const filtered = getFilteredItems();
    const start = state.page * state.pageSize;
    const chunk = filtered.slice(start, start + state.pageSize);
    for (const a of chunk) {
      if (e.target.checked) state.selectedIds.add(a.id);
      else state.selectedIds.delete(a.id);
    }
    renderTable();
  });

  $("searchInput").addEventListener("input", (e) => {
    state.query = e.target.value;
    state.page = 0;
    state.lastClickedIndex = null;
    $("searchClear").classList.toggle("hidden", !state.query);
    renderTable();
  });

  $("searchClear").addEventListener("click", () => {
    state.query = "";
    $("searchInput").value = "";
    $("searchClear").classList.add("hidden");
    state.page = 0;
    renderTable();
    $("searchInput").focus();
  });

  $("btnSelectedOnly").addEventListener("click", () => {
    state.selectedOnly = !state.selectedOnly;
    state.page = 0;
    renderTable();
  });

  $("selectLimit").addEventListener("change", (e) => {
    state.limit = parseInt(e.target.value, 10);
    state.page = 0;
    loadAll();
  });

  $("selectLibrary").addEventListener("change", (e) => {
    state.section = e.target.value;
    state.page = 0;
    state.lastClickedIndex = null;
    loadAll();
  });

  $("selectPageSize").addEventListener("change", (e) => {
    state.pageSize = parseInt(e.target.value, 10);
    state.page = 0;
    renderTable();
  });

  $("selectDirection").addEventListener("change", () => {
    updateAmountControls();
    renderTable();
  });
  $("selectShiftPreset").addEventListener("change", (e) => {
    const custom = e.target.value === "custom";
    updateAmountControls();
    if (custom) $("inputCustomDays").focus();
    renderTable();
  });
  $("inputCustomDays").addEventListener("input", renderTable);

  $("btnPrev").addEventListener("click", () => { state.page--; renderTable(); });
  $("btnNext").addEventListener("click", () => { state.page++; renderTable(); });
  $("btnClearSel").addEventListener("click", () => {
    state.selectedIds.clear();
    state.selectedOnly = false;
    renderTable();
  });

  $("btnBackup").addEventListener("click", () => runBackup($("btnBackup")));
  $("btnModalBackup").addEventListener("click", () => runBackup($("btnModalBackup")));
  $("btnRefresh").addEventListener("click", loadAll);
  $("btnSettings").addEventListener("click", () => $("settingsPanel").classList.toggle("hidden"));
  $("bannerAlertBtn").addEventListener("click", () => $("settingsPanel").classList.remove("hidden"));

  $("btnSaveConfig").addEventListener("click", async () => {
    try {
      state.status = await api("/api/config", {
        method: "POST",
        body: JSON.stringify({
          db_path: $("inputDbPath").value,
          sqlite_path: $("inputSqlitePath").value,
        }),
      });
      renderStatus();
      await loadAll();
      toast("Configuration updated.", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("btnResetConfig").addEventListener("click", async () => {
    try {
      state.status = await api("/api/config", {
        method: "POST",
        body: JSON.stringify({ reset: true }),
      });
      renderStatus();
      await loadAll();
      toast("Reset to auto-detected paths.", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("btnReview").addEventListener("click", () => openReviewModal());
  $("btnUndoLast").addEventListener("click", () => {
    if (!state.lastOp) return;
    openReviewModal({
      item_ids: state.lastOp.item_ids,
      shift_days: state.lastOp.shift_days,
      db_path: state.lastOp.db_path,
      direction: { back: "forward", forward: "back", now: "restore" }[state.lastOp.direction],
    });
  });
  $("btnDismissResult").addEventListener("click", () => $("bannerResult").classList.add("hidden"));

  $("checkSafety").addEventListener("change", (e) => {
    $("btnModalApply").disabled = !e.target.checked;
  });
  $("btnModalApply").addEventListener("click", executeApply);
  $("btnModalCancel").addEventListener("click", closeModal);
  $("btnModalClose").addEventListener("click", closeModal);
  $("modalBackdrop").addEventListener("click", (e) => {
    if (e.target === $("modalBackdrop")) closeModal();
  });

  $("btnQuit").addEventListener("click", async () => {
    try {
      await api("/api/shutdown", { method: "POST", body: "{}" });
    } catch (err) {
      // An answer from the server means it refused and is still running.
      if (err.status) {
        toast(err.message, "err");
        return;
      }
    }
    document.body.innerHTML = `<div style="min-height:100vh;display:grid;place-items:center;padding:24px;text-align:center;">
      <div>
        <h2 style="margin:0 0 8px;">Plex Recently Added Backdater Stopped</h2>
        <p style="color:#939db2;margin:0;">The local server has shut down cleanly. You can close this tab.</p>
      </div>
    </div>`;
  });

  // Keyboard shortcuts
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("modalBackdrop").classList.contains("hidden")) {
      closeModal();
      return;
    }
    if (e.key === "/" && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA") {
      e.preventDefault();
      $("searchInput").focus();
      $("searchInput").select();
    }
  });

  loadAll();
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the self-contained Plex Recently Added Backdater web application."
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", DEFAULT_HOST),
        help=f"Bind address (default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", DEFAULT_PORT)),
        help=f"Port to listen on; 0 picks any free port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to com.plexapp.plugins.library.db (overrides auto-detection)",
    )
    parser.add_argument(
        "--sqlite",
        default=None,
        help="Path to the 'Plex SQLite' binary (overrides auto-detection)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow binding to a non-loopback address. Anyone who can reach it can "
        "load the page and write to your Plex database.",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra hostname/IP accepted in the Host header (repeatable). "
        "Needed when reaching the app by a name other than localhost/127.0.0.1.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the default web browser",
    )
    return parser.parse_args(argv)


def wait_for_writes(state: AppState) -> None:
    """Blocks until no backup or write is running, then keeps new ones out."""
    if state.quitting or state.write_lock.acquire(blocking=False):
        return
    print("Waiting for the running backup or write to finish (Ctrl+C again to quit anyway)...", flush=True)
    # Short waits, because Windows cannot interrupt a blocked acquire().
    while not state.write_lock.acquire(timeout=0.5):
        pass


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    wildcard = args.host in ("0.0.0.0", "::", "")
    if not is_loopback_host(args.host) and not args.allow_remote:
        print(
            f"Refusing to bind to non-loopback address {args.host!r}: anyone who can "
            "reach it could modify your Plex database. Use --host 127.0.0.1, or pass "
            "--allow-remote if you really mean it. (Check that a HOST environment "
            "variable is not setting this.)",
            file=sys.stderr,
        )
        return 2

    state = AppState(db_override=args.db, sqlite_override=args.sqlite)

    # Unix: never create files as root next to Plex's database. If started as
    # root, become the database's owner (normally 'plex') for good.
    global LAST_OP_PATH
    switched = None
    with state.lock:
        db_path = state.db_path
    if db_path is not None and db_path.is_file():
        try:
            switched = drop_privileges_to_db_owner(db_path)
        except OSError as exc:
            print(
                "Running as root, but could not switch to the account that owns the Plex "
                f"database ({exc}). Refusing to continue: files created as root would be "
                "unusable by Plex. Run it as the Plex user instead, e.g.\n"
                f"    sudo -u plex python3 {Path(sys.argv[0]).name}",
                file=sys.stderr,
            )
            return 2
        if switched:
            user, home = switched
            if home is not None and os.access(home, os.W_OK):
                LAST_OP_PATH = home / ".plex_backdater" / "last_op.json"
            else:
                LAST_OP_PATH = db_path.parent / "plex_backdater_last_op.json"
            state.last_op = load_last_op()
            print(
                f"Started as root: switched to '{user}', the owner of the Plex database, so "
                "files this app creates stay usable by Plex.",
                flush=True,
            )

    if not wildcard:
        host_name = args.host.lower()
        state.allowed_hosts.add(f"[{host_name}]" if ":" in host_name else host_name)
    for extra in args.allowed_host:
        extra = extra.strip().lower()
        if extra:
            state.allowed_hosts.add(f"[{extra.strip('[]')}]" if ":" in extra else extra)
    if not is_loopback_host(args.host):
        print(
            "WARNING: listening on a non-loopback address. Requests are accepted only "
            f"for Host names: {', '.join(sorted(state.allowed_hosts))} "
            "(add more with --allowed-host).",
            flush=True,
        )

    handler_cls = make_handler(state)
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    except OSError as exc:
        if args.port != 0:
            print(f"Port {args.port} unavailable ({exc}); binding to an open port instead...")
            server = ThreadingHTTPServer((args.host, 0), handler_cls)
        else:
            raise

    state.server = server
    bound_host, bound_port = server.server_address[:2]
    if bound_host in ("0.0.0.0", "", "::"):
        display_host = "127.0.0.1"
    elif ":" in bound_host:
        display_host = f"[{bound_host}]"
    else:
        display_host = bound_host
    url = f"http://{display_host}:{bound_port}/"

    print(f"Plex Recently Added Backdater running at {url}", flush=True)
    print("Ensure Plex Media Server is completely stopped before applying changes.", flush=True)
    print("Press Ctrl+C (or click Quit in the web UI) to stop.", flush=True)

    # A Linux box with no graphical session (typical Plex server) has no
    # browser to open; point the user at an SSH tunnel instead.
    headless = platform.system() == "Linux" and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    if headless and is_loopback_host(args.host):
        print(
            "No desktop session detected. From your own computer, open a tunnel and then "
            f"browse to http://127.0.0.1:{bound_port}/ there:\n"
            f"    ssh -L {bound_port}:127.0.0.1:{bound_port} <user>@<this-server>",
            flush=True,
        )

    if not args.no_browser and not headless and not switched:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        try:
            wait_for_writes(state)
        except KeyboardInterrupt:
            print("Quit without waiting. Check the last change or backup before relying on it.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
