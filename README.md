# Plex Recently Added Backdater

A single-file local web app that pushes movies, TV shows and music albums out of
Plex's **Recently Added** rows by shifting their "added at" date, along with
everything inside them (seasons, episodes, tracks).

It's useful after a re-import, a migration or a bulk rip, when Plex suddenly
shows hundreds of "new" items.

- One Python file, standard library only, Python 3.8+
- Windows, macOS and Linux (including Docker installs)
- Writes go through Plex's own **Plex SQLite** binary, in one transaction

> **Warning:** this edits Plex's database directly. Stop Plex Media Server first,
> and keep a backup. The app can make one for you. Use it at your own risk.

## Quick start

1. **Stop Plex Media Server** completely.
2. Run the app:

   ```sh
   python3 plex_backdate_webapp.py
   ```

   On Windows, use `python plex_backdate_webapp.py`. Your browser opens at
   `http://127.0.0.1:8765/`.
3. Pick a library, tick the items to backdate, choose an amount (30 days to
   2 years, or a custom number of days) and click **Review & Apply**.
4. Click **Create Backup Now**, tick the safety check, and apply.
5. Start Plex again.

The app finds the Plex database and the `Plex SQLite` binary on its own. If it
can't, set them in **Settings**, or pass `--db` and `--sqlite`, or set the
`PLEX_DB` and `PLEX_SQLITE` environment variables.

### Linux

Plex's files belong to the `plex` user, so run the app as that user:

```sh
sudo -u plex python3 plex_backdate_webapp.py --no-browser
```

If you start it as root, it switches to the database owner's account before
doing anything. That way every file it creates (backups, `-wal`/`-shm`) stays
usable by Plex.

On a headless server, keep the default `127.0.0.1` binding and use an SSH
tunnel from your desktop. Then open `http://127.0.0.1:8765/` on your desktop:

```sh
ssh -L 8765:127.0.0.1:8765 you@your-server
```

### Where it looks

| OS      | Database | Plex SQLite |
|---------|----------|-------------|
| Windows | `%LOCALAPPDATA%\Plex Media Server\...` | `C:\Program Files\Plex\Plex Media Server\Plex SQLite.exe` |
| macOS   | `~/Library/Application Support/Plex Media Server/...` | `/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite` |
| Linux   | `/var/lib/plexmediaserver/...`, snap, Arch (`/var/lib/plex`), `$PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR` | `/usr/lib/plexmediaserver/Plex SQLite`, snap |
| Docker  | `/config/Library/Application Support/Plex Media Server/...` | `/usr/lib/plexmediaserver/Plex SQLite` |

## What it does

- **Lists** every movie, TV and music library, with the most recently added
  items first, in the same order Plex uses:
  - **Movies and albums** by their own date.
  - **TV shows** by their newest episode, so an old show with a new episode
    counts as recently added.
- **Shifts** each selected item and everything beneath it by the same amount:
  - a movie on its own
  - a TV show with all its seasons and episodes
  - an album with all its tracks

  Each item moves relative to its own date, so the order within your
  selection is kept.
- **Sets to the current date**, if you want the opposite: the item and everything
  beneath it get the current date and time, so it counts as just added.
- **Reviews** before writing. The review screen shows each item's old and new
  date, and how many seasons, episodes or tracks move with it.
- **Undo:** the last change can be reversed, even after a restart. The details
  are kept in `~/.plex_backdater/last_op.json`. For "Set to current date" that
  file holds every original date, so Undo puts back exactly what was there. Only
  the most recent change can be undone.

### Safety

- **Backups** use SQLite's backup function, so they include data Plex hasn't
  written into the main database file yet (the `-wal` file). They are saved
  next to the database as `com.plexapp.plugins.library.db.backup-<timestamp>`.
- **Plex must be stopped.** The server refuses to write while Plex Media
  Server is running. An override exists for when detection is wrong.
- **Leftover WAL data warning:** if the `-wal` file is not empty, Plex may not
  have shut down cleanly, and the app warns you.
- **Only real items move.** Only movies, shows and albums can be shifted.
  Deleted items, artists, single seasons and photos are rejected.
- **Every write is checked.** It runs as one Plex SQLite transaction and is
  verified afterwards by re-reading the database. If something fails, the app
  says whether anything actually changed.
- **Local only:**
  - The app listens on `127.0.0.1`, checks the `Host` header (which blocks
    DNS rebinding), and requires a session token for every change.
  - Binding to any other address needs `--allow-remote`.
  - It will only run a binary named `Plex SQLite`.

## Options

```
--port PORT           Port to listen on (default 8765; 0 = any free port)
--db PATH             Path to com.plexapp.plugins.library.db
--sqlite PATH         Path to the 'Plex SQLite' binary
--no-browser          Don't open a browser
--host ADDR           Bind address (default 127.0.0.1)
--allow-remote        Allow a non-loopback --host (anyone who can reach it can edit your DB)
--allowed-host NAME   Extra Host header name to accept (repeatable)
```

## Tests

The tests never touch a real Plex install. They build a throwaway fake database
and use a stock `sqlite3` command-line binary as a stand-in for `Plex SQLite`:

```sh
python3 tests/test_safety.py [path/to/sqlite3]
python3 tests/test_libraries_and_platforms.py [path/to/sqlite3]
python3 tests/test_data_safety.py [path/to/sqlite3]
```

The tests were run on Windows. The Linux and macOS code paths (process
detection, file paths, switching from root) are covered only by simulated
tests. Reports from real Linux and macOS servers are welcome.

## License

MIT. See [LICENSE](LICENSE).
