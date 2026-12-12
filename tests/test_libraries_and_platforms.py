"""Movie/TV/music support and Linux/macOS helpers (simulated).

These tests never touch a real Plex install: they build a throwaway fake
database and use a stock sqlite3 binary renamed to 'Plex SQLite'.
Run:  python3 tests/test_libraries_and_platforms.py [path/to/sqlite3]
"""
import http.client
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SRC_SQLITE = sys.argv[1] if len(sys.argv) > 1 else shutil.which("sqlite3")
if not SRC_SQLITE:
    sys.exit("Needs a stock sqlite3 command-line binary (stands in for 'Plex SQLite'): "
             "pass its path as the first argument or put it on PATH.")
EXE = ".exe" if os.name == "nt" else ""
import plex_backdate_webapp as app  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

work = Path(tempfile.mkdtemp(prefix="backdater-items-"))
plex_sqlite = work / f"Plex SQLite{EXE}"
shutil.copy(SRC_SQLITE, plex_sqlite)
db = work / "com.plexapp.plugins.library.db"
app.LAST_OP_PATH = work / "state" / "last_op.json"

T0 = 1_765_000_000
DAY = 86400
c = sqlite3.connect(db)
c.execute("""CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, parent_id INTEGER,
    metadata_type INTEGER, title TEXT, year INTEGER, added_at INTEGER,
    library_section_id INTEGER, deleted_at INTEGER)""")
c.execute("CREATE TABLE library_sections (id INTEGER PRIMARY KEY, name TEXT, section_type INTEGER)")
c.executemany("INSERT INTO library_sections VALUES (?,?,?)",
              [(1, "Films", 1), (2, "Series", 2), (3, "Tunes", 8), (4, "Pics", 13)])
rows = [
    # movies
    (100, None, 1, "Movie A", 1999, T0 - 10 * DAY, 1, None),
    (101, None, 1, "Deleted Movie", 2001, T0, 1, T0),
    # TV: old show row, but its newest episode was added yesterday
    (200, None, 2, "Show S", 2008, T0 - 400 * DAY, 2, None),
    (201, 200, 3, "Season 1", None, T0 - 400 * DAY, 2, None),
    (202, 201, 4, "Ep 1", None, T0 - 400 * DAY, 2, None),
    (203, 201, 4, "Ep 2", None, T0 - 1 * DAY, 2, None),
    (204, 201, 4, "Deleted ep", None, T0, 2, T0),  # deleted: must not count as newest
    # music
    (300, None, 8, "Artist Z", None, T0 - 20 * DAY, 3, None),
    (301, 300, 9, "Album Q", None, T0 - 20 * DAY, 3, None),
    (302, 301, 10, "Track 1", None, T0 - 20 * DAY, 3, None),
    (303, 301, 10, "Track 2", None, T0 - 20 * DAY, 3, None),
    # Old album whose track carries a newer date than everything else (the
    # real-world case): Plex's music hub still ranks it by the album's date.
    (310, 300, 9, "Old Album", None, T0 - 300 * DAY, 3, None),
    (311, 310, 10, "Re-added track", None, T0, 3, None),
    # photo: must never be listed or shifted
    (400, None, 13, "Photo", None, T0, 4, None),
]
c.executemany("INSERT INTO metadata_items VALUES (?,?,?,?,?,?,?,?)", rows)
c.commit()
c.close()
ORIG = {r[0]: r[5] for r in rows}

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

def added(i):
    with sqlite3.connect(db) as cc:
        return cc.execute("SELECT added_at FROM metadata_items WHERE id=?", (i,)).fetchone()[0]

state = app.AppState(db_override=str(db), sqlite_override=str(plex_sqlite))
server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(state))
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
real_check = app.check_plex_status
app.check_plex_status = lambda p: {**real_check(p), "running": False}

def req(method, path, body=None):
    cc = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": f"127.0.0.1:{port}"}
    if method == "POST":
        headers.update({"X-Session-Token": state.session_token, "Content-Type": "application/json"})
    cc.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    r = cc.getresponse()
    data = r.read()
    cc.close()
    return r.status, json.loads(data) if data else None

# --- Listing -------------------------------------------------------------------
st, d = req("GET", "/api/items?limit=0")
ids = [i["id"] for i in d["items"]]
check("I1 lists movie, show and album only (no deleted/photo/artist/children)", sorted(ids) == [100, 200, 301, 310], ids)
check("I2 order: show (by newest episode), then movie, then albums by their OWN date", ids == [200, 100, 301, 310], ids)
by_id = {i["id"]: i for i in d["items"]}
check("I3 types and details", (by_id[100]["type"], by_id[100]["details"], by_id[200]["type"], by_id[200]["details"],
      by_id[301]["type"], by_id[301]["details"]) == ("movie", "1999", "show", "2008", "album", "Artist Z"),
      {k: (v["type"], v["details"]) for k, v in by_id.items()})
check("I4 show reports newest inside = newest live episode (deleted ep ignored)",
      by_id[200]["newest_added_at"] == T0 - DAY and by_id[100]["newest_added_at"] is None, by_id[200])
libs = [(l["name"], l["kind"], l["item_count"]) for l in d["libraries"]]
check("I5 libraries with kinds; photo library absent",
      libs == [("Films", "movies", 1), ("Series", "tv", 1), ("Tunes", "music", 2)], libs)
st, d2 = req("GET", "/api/items?limit=0&section=2")
check("I6 TV library filter", [i["id"] for i in d2["items"]] == [200] and d2["total_count"] == 1, d2)
st, d3 = req("GET", "/api/items?limit=1")
check("I7 limit applies after newest-first ordering", [i["id"] for i in d3["items"]] == [200] and d3["total_count"] == 4, d3)
check("I7b album with a newer track: no 'newest inside', not pulled up",
      by_id[310]["newest_added_at"] is None and ids.index(310) == 3, by_id[310])

# --- Preview -------------------------------------------------------------------
st, p = req("POST", "/api/preview", {"item_ids": [200, 301], "shift_days": 30})
show = next(i for i in p["items"] if i["id"] == 200)
check("I8 preview breaks down nested rows by type (deleted ep still moves with its show)",
      p["descendants_by_type"] == {"season": 1, "episode": 3, "track": 2} and p["descendant_count"] == 6, p)
check("I9 preview shows newest-inside before and after",
      show["new_newest_added_at_fmt"] == app.format_date(T0 - DAY - 30 * DAY), show)

# --- Apply ---------------------------------------------------------------------
st, r = req("POST", "/api/apply", {"item_ids": [200], "shift_days": 30, "confirmed_stopped": True})
check("I10 apply show: show + season + 3 episodes, verified",
      st == 200 and r["rows_changed"] == 5 and r["verified"] is True, r)
check("I11 every row under the show moved by exactly 30 days",
      all(added(i) == ORIG[i] - 30 * DAY for i in (200, 201, 202, 203, 204)))
st, r = req("POST", "/api/apply", {"item_ids": [100], "shift_days": 7, "direction": "forward", "confirmed_stopped": True})
check("I12 apply movie forward 7 days: 1 row", st == 200 and r["rows_changed"] == 1 and added(100) == ORIG[100] + 7 * DAY, r)
st, r = req("POST", "/api/apply", {"item_ids": [300], "shift_days": 7, "confirmed_stopped": True})
check("I13 artist ID rejected, untouched", st == 400 and added(300) == ORIG[300] and added(301) == ORIG[301], r)
st, r = req("POST", "/api/apply", {"item_ids": [400], "shift_days": 7, "confirmed_stopped": True})
check("I14 photo ID rejected, untouched", st == 400 and added(400) == ORIG[400], r)
st, r = req("POST", "/api/apply", {"item_ids": [201], "shift_days": 7, "confirmed_stopped": True})
check("I15 season on its own rejected", st == 400 and added(201) == ORIG[201] - 30 * DAY, r)
check("I16 photo untouched by direct apply_shift (SQL guard)",
      app.apply_shift(plex_sqlite, db, [400], DAY)["rows_changed"] == 0 and added(400) == ORIG[400])

# --- Set to current date, and its exact undo ---------------------------------------
import time
TREE = (200, 201, 202, 203, 204)
with sqlite3.connect(db) as cc:
    cc.execute("UPDATE metadata_items SET added_at=NULL WHERE id=202")  # NULL must survive undo
start = {i: added(i) for i in TREE}
others = {i: added(i) for i in ORIG if i not in TREE}
st, r = req("POST", "/api/apply", {"item_ids": [200], "direction": "restore", "confirmed_stopped": True})
check("N1 restore refused when there is nothing to restore", st == 409, r)
st, p = req("POST", "/api/preview", {"item_ids": [200], "direction": "now"})
check("N2 preview shows the current date", abs(p["items"][0]["new_added_at"] - time.time()) < 5, p)
t = int(time.time())
st, r = req("POST", "/api/apply", {"item_ids": [200], "direction": "now", "confirmed_stopped": True})
vals = {added(i) for i in TREE}
check("N3 show and everything inside get one current date, verified",
      st == 200 and r["verified"] is True and r["rows_changed"] == 5 and len(vals) == 1 and 0 <= vals.pop() - t < 10, r)
check("N4 nothing else touched", all(added(i) == v for i, v in others.items()))
st, stat = req("GET", "/api/status")
check("N5 per-row dates stay out of API replies", "originals" not in r and "originals" not in stat["last_op"])
state.last_op = app.load_last_op()  # as after an app restart
st, p = req("POST", "/api/preview", {"item_ids": [200], "direction": "restore"})
check("N6 undo preview shows the original date", p["items"][0]["new_added_at"] == start[200], p)
# A failed write must keep the previous undo info usable.
real_set = app.apply_set_date
def boom(*a): raise RuntimeError("simulated")
app.apply_set_date = boom
st, r = req("POST", "/api/apply", {"item_ids": [301], "direction": "now", "confirmed_stopped": True})
app.apply_set_date = real_set
check("N7 failed write: nothing changed, earlier undo info kept",
      st == 500 and "confirms nothing was changed" in r["error"] and app.load_last_op()["item_ids"] == [200], r)
st, r = req("POST", "/api/apply", {"item_ids": [200], "direction": "restore", "confirmed_stopped": True})
check("N8 undo restores every row exactly, including NULL",
      st == 200 and r["verified"] is True and {i: added(i) for i in TREE} == start, r)
check("N9 nothing left to undo afterwards", state.last_op is None and not app.LAST_OP_PATH.exists())
# Rows changed by something else since must not be overwritten by undo.
req("POST", "/api/apply", {"item_ids": [301], "direction": "now", "confirmed_stopped": True})
with sqlite3.connect(db) as cc:
    cc.execute("UPDATE metadata_items SET added_at=12345 WHERE id=302")
st, r = req("POST", "/api/apply", {"item_ids": [301], "direction": "restore", "confirmed_stopped": True})
check("N10 undo skips rows changed since, reports it, keeps the saved dates",
      added(302) == 12345 and added(303) == ORIG[303] and r["verified"] is False and app.load_last_op() is not None, r)
many = {i: (None if i % 7 == 0 else i) for i in range(1, 3001)}
big = work / "big.db"
with sqlite3.connect(big) as cc:
    cc.execute("CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, added_at INTEGER)")
    cc.executemany("INSERT INTO metadata_items VALUES (?, 99)", [(i,) for i in many])
app.apply_restore(plex_sqlite, big, many, 99)
with sqlite3.connect(big) as cc:
    check("N11 large undo (3,000 rows) restores exactly", dict(cc.execute("SELECT id, added_at FROM metadata_items")) == many)
st, r = req("POST", "/api/apply", {"item_ids": [100], "shift_days": 1, "confirmed_stopped": True})

# --- Undo record ---------------------------------------------------------------
saved = json.loads(app.LAST_OP_PATH.read_text())
check("I17 undo record uses item_ids", saved["item_ids"] == [100] and saved["item_count"] == 1, saved)
app.LAST_OP_PATH.write_text(json.dumps({"db_path": str(db), "album_ids": [301], "album_count": 1,
                                        "shift_days": 5, "direction": "back", "applied_at": "x"}))
legacy = app.load_last_op()
check("I18 old album-format undo file still loads", legacy and legacy["item_ids"] == [301] and legacy["item_count"] == 1, legacy)
server.shutdown()

# --- Linux /proc process detection (simulated) -----------------------------------
proc = work / "proc"
def fake_proc(pid, cmdline, comm):
    d = proc / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(cmdline)
    (d / "comm").write_text(comm + "\n")
fake_proc(10, b"/usr/lib/plexmediaserver/Plex Media Server\0", "Plex Media Serv")
fake_proc(11, b"sudo\0python3\0app.py\0--db\0/var/lib/plexmediaserver/Library/Application Support/Plex Media Server/x.db\0", "sudo")
fake_proc(12, b"tail\0-f\0/var/lib/plexmediaserver/Library/Application Support/Plex Media Server/Logs/a.log\0", "tail")
fake_proc(13, b"", "Plex Media Serv")  # cmdline unreadable/empty: fall back to comm
fake_proc(14, b"/usr/lib/plexmediaserver/Plex Media Scanner\0", "Plex Media Scan")
(proc / "self").mkdir()
check("I19 /proc: finds the server by executable name only (no sudo/tail/scanner false positives)",
      app.find_plex_pids_proc(proc, exclude_pid=99) == [10, 13], app.find_plex_pids_proc(proc))
check("I20 /proc: own PID excluded", app.find_plex_pids_proc(proc, exclude_pid=10) == [13])
check("I21 /proc missing -> None (falls back to ps)", app.find_plex_pids_proc(work / "nope") is None)

# --- macOS ps output (simulated) ----------------------------------------------------
ps = """  1 /sbin/launchd
 501 /Applications/Plex Media Server.app/Contents/MacOS/Plex Media Server
 502 /Applications/Plex Media Server.app/Contents/MacOS/Plex Tuner Service
 777 /usr/bin/python3
garbage line
"""
check("I22 macOS ps parsing finds the server only", app.parse_ps_output(ps, exclude_pid=777) == [501])
check("I23 Linux ps (truncated comm) parsing", app.parse_ps_output("  42 Plex Media Serv\n  43 bash\n") == [42])

# --- Path candidates per OS ------------------------------------------------------------
home = Path("/home/u")
lin = [PurePosixPath(p.as_posix()) for p in app.plex_db_candidates("Linux", {}, home)]
check("I24 Linux DB candidates include deb, snap and Arch paths",
      PurePosixPath("/var/lib/plexmediaserver/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db") in lin
      and PurePosixPath("/var/snap/plexmediaserver/common/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db") in lin
      and PurePosixPath("/var/lib/plex/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db") in lin, lin)
custom = app.plex_db_candidates("Linux", {"PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR": "/data/plex"}, home)
check("I25 Plex's own support-dir variable is checked first",
      custom[0].as_posix() == "/data/plex/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db", custom[0])
mac = [p.as_posix() for p in app.plex_db_candidates("Darwin", {}, Path("/Users/u"))]
check("I26 macOS DB candidate", "/Users/u/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db" in mac, mac)
macsql = [p.as_posix() for p in app.plex_sqlite_candidates("Darwin", {}, Path("/Users/u"))]
linsql = [p.as_posix() for p in app.plex_sqlite_candidates("Linux", {}, home)]
check("I27 Plex SQLite candidates for macOS and Linux",
      "/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite" in macsql
      and "/usr/lib/plexmediaserver/Plex SQLite" in linsql, (macsql, linsql))
check("I28 ownership helpers are no-ops when the DB is ours",
      app.ownership_warning(db) is None and app.drop_privileges_to_db_owner(db) is None)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if failed else 0)
