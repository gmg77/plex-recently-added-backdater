"""Safety, security and correctness checks.

These tests never touch a real Plex install: they build a throwaway fake
database and use a stock sqlite3 binary renamed to 'Plex SQLite'.
Run:  python3 tests/test_safety.py [path/to/sqlite3]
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SRC_SQLITE = sys.argv[1] if len(sys.argv) > 1 else shutil.which("sqlite3")
if not SRC_SQLITE:
    sys.exit("Needs a stock sqlite3 command-line binary (stands in for 'Plex SQLite'): "
             "pass its path as the first argument or put it on PATH.")
EXE = ".exe" if os.name == "nt" else ""
import plex_backdate_webapp as app  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

work = Path(tempfile.mkdtemp(prefix="backdater-test-"))
plex_sqlite = work / f"Plex SQLite{EXE}"
shutil.copy(SRC_SQLITE, plex_sqlite)
bad_sqlite = work / "evil.exe"
shutil.copy(SRC_SQLITE, bad_sqlite)
db = work / "com.plexapp.plugins.library.db"

T0 = 1_700_000_000
DAY = 86400
conn = sqlite3.connect(db)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute("""CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, parent_id INTEGER,
    metadata_type INTEGER, title TEXT, added_at INTEGER, library_section_id INTEGER, deleted_at INTEGER)""")
conn.execute("CREATE TABLE library_sections (id INTEGER PRIMARY KEY, name TEXT, section_type INTEGER)")
conn.executemany("INSERT INTO library_sections VALUES (?,?,8)", [(1, "Music"), (2, "Audiobooks"), (5, "Movies")])
rows = [
    (1, None, 8, "Artist A", T0),
    (10, 1, 9, "Album X", T0 + 100),
    (11, 10, 10, "Track X1", T0 + 101),
    (12, 10, 10, "Track X2", T0 + 102),
    (20, 1, 9, "Album Y", T0 + 200),
    (21, 20, 10, "Track Y1", T0 + 201),
    (30, None, 1, "Some Movie", T0 + 300),
    (40, 1, 9, "Album Z (trigger fails)", T0 + 400),
    (41, 40, 10, "Track Z1", T0 + 401),
]
conn.executemany("INSERT INTO metadata_items VALUES (?,?,?,?,?,?,?)",
                 [r + ((2 if r[0] == 20 else 5 if r[0] == 30 else 1), None) for r in rows])
conn.execute("INSERT INTO metadata_items VALUES (60, 1, 9, 'Deleted album', ?, 1, ?)", (T0 + 600, T0 + 601))
conn.execute("""CREATE TRIGGER fail_z BEFORE UPDATE ON metadata_items
    WHEN NEW.id = 41 BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
conn.commit()
# Leave the writer open with WAL un-checkpointed: a raw file copy would miss these rows.
conn.execute("INSERT INTO metadata_items VALUES (50, 1, 9, 'WAL-only album', ?, 1, NULL)", (T0 + 500,))
conn.commit()
wal_size = Path(str(db) + "-wal").stat().st_size

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

def added(i):
    with sqlite3.connect(db) as c:
        return c.execute("SELECT added_at FROM metadata_items WHERE id=?", (i,)).fetchone()[0]

app.LAST_OP_PATH = work / "state" / "last_op.json"

# --- server -----------------------------------------------------------------
state = app.AppState(db_override=str(db), sqlite_override=str(plex_sqlite))
server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(state))
state.server = server
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

def req(method, path, body=None, host=None, token=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Session-Token"] = token
        headers["Content-Type"] = "application/json"
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data

plex_running = {"value": False}
real_check = app.check_plex_status
app.check_plex_status = lambda p: {**real_check(p), "running": plex_running["value"]}

# Fix 4: Host header
st, _ = req("GET", "/", host=f"evil.example:{port}")
check("4a GET / with foreign Host -> 403", st == 403, st)
st, body = req("GET", "/", host=f"localhost:{port}")
check("4b GET / with localhost Host -> 200", st == 200, st)
token = re.search(rb'SESSION_TOKEN = "([0-9a-f]+)"', body).group(1).decode()
st, _ = req("POST", "/api/backup", {}, host=f"evil.example:{port}", token=token)
check("4c POST with foreign Host -> 403 even with token", st == 403, st)

# Fix 4: SQLite binary name
st, body = req("POST", "/api/config", {"sqlite_path": str(bad_sqlite)}, token=token)
s = json.loads(body)
check("4d non-'Plex SQLite' binary rejected", s["sqlite_exists"] is False and "Refusing" in (s["sqlite_error"] or ""), s)
st, body = req("POST", "/api/apply", {"item_ids": [20], "shift_days": 1, "confirmed_stopped": True}, token=token)
check("4e apply refuses with bad binary configured", st == 400 and added(21) == T0 + 201, (st, body))
req("POST", "/api/config", {"sqlite_path": str(plex_sqlite)}, token=token)

# Fix 1: consistent backup includes WAL-only rows
st, body = req("POST", "/api/backup", {}, token=token)
info = json.loads(body)
check("1a backup -> 200", st == 200, body)
with sqlite3.connect(info["backup_path"]) as b:
    has_wal_row = b.execute("SELECT COUNT(*) FROM metadata_items WHERE id=50").fetchone()[0] == 1
    integrity = b.execute("PRAGMA integrity_check").fetchone()[0]
check(f"1b backup contains un-checkpointed WAL row (wal={wal_size}B)", has_wal_row)
check("1c backup integrity_check ok", integrity == "ok", integrity)

# Fix 6: write lock
state.write_lock.acquire()
st1, _ = req("POST", "/api/backup", {}, token=token)
st2, _ = req("POST", "/api/apply", {"item_ids": [20], "shift_days": 1, "confirmed_stopped": True}, token=token)
state.write_lock.release()
check("6 backup/apply while locked -> 409", st1 == 409 and st2 == 409, (st1, st2))

# Fix 3: only movies/shows/albums may be roots (artist id 1 is not one)
st, body = req("POST", "/api/apply", {"item_ids": [1, 20], "shift_days": 10, "confirmed_stopped": True}, token=token)
check("3a apply with artist ID -> 400, nothing changed",
      st == 400 and added(1) == T0 and added(20) == T0 + 200, (st, body))
r = app.apply_shift(plex_sqlite, db, [1], 10 * DAY)  # direct call: SQL-level guard
check("3b SQL guard: artist and its albums untouched by direct apply_shift",
      added(1) == T0 and added(10) == T0 + 100 and r["rows_changed"] == 0, r)

# Fix 2: server-side Plex-running check
plex_running["value"] = True
st, body = req("POST", "/api/apply", {"item_ids": [20], "shift_days": 1, "confirmed_stopped": True}, token=token)
check("2a apply while Plex running -> 409, unchanged", st == 409 and added(20) == T0 + 200, (st, body))
st, body = req("POST", "/api/apply", {"item_ids": [20], "shift_days": 1, "confirmed_stopped": True, "force_running": True}, token=token)
check("2b force_running override -> 200", st == 200 and added(20) == T0 + 200 - DAY, (st, body))
plex_running["value"] = False

# Fix 5: success path verified, descendants shifted
st, body = req("POST", "/api/apply", {"item_ids": [10], "shift_days": 365, "confirmed_stopped": True}, token=token)
res = json.loads(body)
check("5a apply -> verified true, 3 rows changed",
      st == 200 and res["verified"] is True and res["rows_changed"] == 3, res)
check("5b album + tracks shifted by 365d",
      [added(i) for i in (10, 11, 12)] == [T0 + 100 - 365 * DAY, T0 + 101 - 365 * DAY, T0 + 102 - 365 * DAY])


# Small bug: deleted albums excluded; libraries reported and filterable
st, body = req("GET", "/api/items?limit=0")
d = json.loads(body)
ids = {a["id"] for a in d["items"]}
check("S1 deleted album not listed", 60 not in ids and 10 in ids, ids)
check("S2 two libraries reported with counts",
      [(l["name"], l["item_count"]) for l in d["libraries"]] == [("Audiobooks", 1), ("Movies", 1), ("Music", 3)], d["libraries"])
check("S3 album rows carry library name", {a["id"]: a["library"] for a in d["items"]}.get(20) == "Audiobooks")
st, body = req("GET", "/api/items?limit=0&section=2")
d2 = json.loads(body)
check("S4 section filter: only that library, total matches",
      [a["id"] for a in d2["items"]] == [20] and d2["total_count"] == 1, d2)
st, body = req("GET", "/api/items?limit=0&section=abc")
check("S5 bad section param ignored", st == 200 and len(json.loads(body)["items"]) == len(d["items"]))
st, body = req("POST", "/api/apply", {"item_ids": [60], "shift_days": 3, "confirmed_stopped": True}, token=token)
check("S6 deleted album rejected by apply, unchanged", st == 400 and added(60) == T0 + 600, (st, body))

# Small bug: Undo info persisted and restored
saved = json.loads(app.LAST_OP_PATH.read_text())
check("S7 last change saved to disk", saved["item_ids"] == [10] and saved["direction"] == "back", saved)
fresh = app.AppState(db_override=str(db), sqlite_override=str(plex_sqlite))
lo = fresh.get_status()["last_op"]
check("S8 new app instance offers Undo for saved change", lo and lo["item_ids"] == [10] and lo["shift_days"] == 365, lo)
other = app.AppState(db_override=str(work / "other.db"), sqlite_override=str(plex_sqlite))
check("S9 Undo not offered for a different database", other.get_status()["last_op"] is None)

# Fix 5: failure path rolls back and says so after re-checking
st, body = req("POST", "/api/apply", {"item_ids": [40], "shift_days": 5, "confirmed_stopped": True}, token=token)
err = json.loads(body).get("error", "")
check("5c failing write -> 500, rolled back, re-check message",
      st == 500 and added(40) == T0 + 400 and "confirms nothing was changed" in err, (st, err))

server.shutdown()
conn.close()

# Fix 4: refuse non-loopback bind without --allow-remote
rc = app.main(["--host", "0.0.0.0", "--no-browser", "--db", str(db)])
check("4f non-loopback bind refused without --allow-remote", rc == 2, rc)

import ast
src = Path(app.__file__).read_text(encoding="utf-8")
try:
    ast.parse(src, feature_version=(3, 8)); ok38 = True
except SyntaxError as e:
    ok38 = str(e)
check("S10 source parses with Python 3.8 grammar", ok38 is True, ok38)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if failed else 0)
