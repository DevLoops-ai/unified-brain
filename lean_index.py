"""The lean index of a repository: where each name is defined and which
pieces contain each word. It holds clues only. The code itself is not in
it: a piece's body is always read from the file on disk.

One SQLite file per repository, in ~/.rogue-protector/lean/. Three tables:

  files   each file's date and size when it was cut
  pieces  each piece: its address (file, name, line, kind)
  words   each word and the pieces whose body contains it

A word is an unbroken run of letters, digits and underscores. So a search
text made only of those characters lies inside one word of every body that
contains it, and the table answers "which pieces contain this text" exactly.

Before a question the files' dates and sizes are compared with the table;
files that changed are cut again and their rows replaced. The first time,
that is every file (seconds for a repository of a few thousand files).
"""

import atexit
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zlib

FOLDER = os.path.join(os.path.expanduser("~"), ".rogue-protector", "lean")

# ── one position ─────────────────────────────────────────────────────────────
# There is one index, not one per repository. When another repository is
# asked about, the index is emptied and filled again for that repository.
# Nothing is kept beside it, so the storage does not grow with the number
# of repositories. (Before, every repository folder left a file of its own
# here, and nothing ever removed one.)
#
# Two engines can run at the same time: the app's, and one started for a
# benchmark run. They must not share the position. The engine that starts
# first holds a lock on it for as long as it lives. Another engine takes a
# position of its own in a temporary folder beside it, which is removed when
# that engine ends, or, if it was killed, when the next engine starts.
_slot = None
_slot_held = None                 # the open lock file of this engine's position


def _try_lock(path: str):
    """The file, opened and locked for this process alone, or None when
    another process holds it. The lock ends with the process."""
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def slot() -> str:
    """The folder of this engine's one position (the SQLite index, and
    Semble's saved index beside it)."""
    global _slot, _slot_held
    if _slot:
        return _slot
    os.makedirs(FOLDER, exist_ok=True)
    for name in os.listdir(FOLDER):        # left by an engine that was killed
        path = os.path.join(FOLDER, name)
        if name.startswith("extra-") and os.path.isdir(path):
            free = _try_lock(os.path.join(path, "lock"))
            if free:
                free.close()
                shutil.rmtree(path, ignore_errors=True)
    main = os.path.join(FOLDER, "one")
    os.makedirs(main, exist_ok=True)
    _slot_held = _try_lock(os.path.join(main, "lock"))
    if _slot_held:
        _slot = main
    else:
        _slot = os.path.join(FOLDER, f"extra-{os.getpid()}")
        os.makedirs(_slot, exist_ok=True)
        _slot_held = _try_lock(os.path.join(_slot, "lock"))
        atexit.register(shutil.rmtree, _slot, True)
        print("🪶 one position: another engine holds it, so this engine "
              f"keeps its index in {_slot} until it ends.")
    return _slot


WORD = re.compile(r"[A-Za-z0-9_]+")
ONE_WORD = re.compile(r"[A-Za-z0-9_]+\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);
CREATE TABLE IF NOT EXISTS pieces(id INTEGER PRIMARY KEY, dk TEXT, path TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS words(word TEXT, piece INTEGER);
CREATE TABLE IF NOT EXISTS cuts(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER, pieces BLOB);
CREATE INDEX IF NOT EXISTS words_word ON words(word);
CREATE INDEX IF NOT EXISTS words_piece ON words(piece);
CREATE INDEX IF NOT EXISTS pieces_name ON pieces(name);
CREATE INDEX IF NOT EXISTS pieces_path ON pieces(path);
"""


def file_for(repo: str) -> str:
    """The one index file. Which repository it holds is written in it."""
    return os.path.join(slot(), "index.db")


class LeanIndex:
    def __init__(self, repo: str):
        self.repo = repo
        self.file = file_for(repo)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.file, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        # One position: the index holds one repository. When it holds
        # another one, it is emptied; update() then fills it for this one.
        self._db.execute("CREATE TABLE IF NOT EXISTS holds(repo TEXT)")
        row = self._db.execute("SELECT repo FROM holds").fetchone()
        self.took_over_from = None     # the repository that was in the position
        if row is None or row[0] != repo:
            if row is not None:
                self.took_over_from = row[0]
                for table in ("files", "pieces", "words", "cuts"):
                    self._db.execute(f"DELETE FROM {table}")
                print(f"🪶 one position: the index held {row[0]}; it is "
                      f"emptied and filled again for {repo}.")
            self._db.execute("DELETE FROM holds")
            self._db.execute("INSERT INTO holds(repo) VALUES (?)", (repo,))
            self._db.commit()
        self._vocab = None        # every different word, kept in memory
        self._updating = False    # inside update(): its own commit saves all

    # ── the saved cuts ─────────────────────────────────────────────────────
    def cut_get(self, path: str, mtime: int, size: int):
        """The saved cut of a file, or None when there is none or the file's
        date or size is not the one it was cut at."""
        with self._lock:
            row = self._db.execute(
                "SELECT mtime, size, pieces FROM cuts WHERE path = ?",
                (path,)).fetchone()
        if not row or row[0] != mtime or row[1] != size:
            return None
        try:
            return [tuple(p) for p in json.loads(zlib.decompress(row[2]))]
        except Exception:
            return None

    def cut_put(self, path: str, mtime: int, size: int, pieces: list) -> None:
        """Saves a file's cut in place of the one saved before."""
        try:
            blob = zlib.compress(
                json.dumps(pieces, ensure_ascii=False).encode("utf-8"), 1)
        except Exception:
            return                # a body that cannot be written: not saved
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO cuts VALUES(?,?,?,?)",
                             (path, mtime, size, blob))
            if not self._updating:
                self._db.commit()

    # ── keeping it up to date ──────────────────────────────────────────────
    def update(self, files: list, pieces_of) -> dict:
        """Brings the tables in line with the files as they are now.
        `files`: the repository's files. `pieces_of(path)`: that file cut
        into (address, name, line, kind, body). Returns what was done."""
        t0 = time.time()
        now = {}
        for path in files:
            try:
                st = os.stat(os.path.join(self.repo, path))
            except OSError:
                continue
            now[path] = (st.st_mtime_ns, st.st_size)
        with self._lock:
            have = {p: (m, s) for p, m, s in
                    self._db.execute("SELECT path, mtime, size FROM files")}
            gone = [p for p in have if p not in now]
            # a saved cut of a file that is no longer there is removed
            _old = [p for (p,) in self._db.execute("SELECT path FROM cuts")
                    if p not in now]
            for p in _old:
                self._db.execute("DELETE FROM cuts WHERE path = ?", (p,))
            if _old:
                self._db.commit()
            changed = [p for p in now if have.get(p) != now[p]]
            if not gone and not changed:
                return {"files": len(now), "cut": 0, "gone": 0,
                        "secs": round(time.time() - t0, 2)}
            cur = self._db.cursor()
            self._updating = True
            first = not have             # an empty index: nothing to replace,
            if first:                    # and the lookup lists are made at the end
                for name in ("words_word", "words_piece", "pieces_name",
                             "pieces_path"):
                    cur.execute(f"DROP INDEX IF EXISTS {name}")
            for path in ([] if first else gone + changed):
                cur.execute("DELETE FROM words WHERE piece IN "
                            "(SELECT id FROM pieces WHERE path = ?)", (path,))
                cur.execute("DELETE FROM pieces WHERE path = ?", (path,))
                cur.execute("DELETE FROM files WHERE path = ?", (path,))
            next_id = (cur.execute("SELECT max(id) FROM pieces").fetchone()[0]
                       or 0) + 1
            for path in changed:
                rows, words = [], []
                for dk, name, _line, _kind, body in pieces_of(path):
                    rows.append((next_id, dk, path, name))
                    words.extend((w, next_id) for w in set(WORD.findall(body)))
                    next_id += 1
                cur.executemany("INSERT INTO pieces VALUES(?,?,?,?)", rows)
                cur.executemany("INSERT INTO words VALUES(?,?)", words)
                cur.execute("INSERT INTO files VALUES(?,?,?)",
                            (path, now[path][0], now[path][1]))
            if first:
                cur.executescript(SCHEMA)
            self._updating = False
            self._db.commit()
            self._vocab = None
            return {"files": len(now), "cut": len(changed), "gone": len(gone),
                    "secs": round(time.time() - t0, 2)}

    # ── the two questions it answers ───────────────────────────────────────
    def get(self, name: str, default=()) -> list:
        """The addresses of the pieces called `name`."""
        with self._lock:
            got = [r[0] for r in self._db.execute(
                "SELECT dk FROM pieces WHERE name = ?", (name,))]
        return got or list(default)

    def containing(self, text: str):
        """Which pieces can contain `text`: (sure, {file: {address, ...}}).
        sure=True: every piece named does contain it (the text is one word
        or part of one). sure=False: the text has other characters too (a
        file name, `a->b`); the pieces named contain its longest word, and
        the caller checks their bodies. None: the text has no word at all,
        and the table cannot help."""
        parts = WORD.findall(text)
        if not parts:
            return None
        sure = bool(ONE_WORD.match(text))
        key = text if sure else max(parts, key=len)
        with self._lock:
            if self._vocab is None:
                self._vocab = [r[0] for r in self._db.execute(
                    "SELECT DISTINCT word FROM words")]
            hits = [w for w in self._vocab if key in w]
            out: dict = {}
            for i in range(0, len(hits), 900):
                part = hits[i:i + 900]
                marks = ",".join("?" * len(part))
                for dk, path in self._db.execute(
                        "SELECT DISTINCT p.dk, p.path FROM words w "
                        "JOIN pieces p ON p.id = w.piece "
                        f"WHERE w.word IN ({marks})", part):
                    out.setdefault(path, set()).add(dk)
        return sure, out

    def close(self) -> None:
        """Lets the file go (the store of another repository takes over)."""
        with self._lock:
            self._db.close()

    def counts(self) -> tuple:
        with self._lock:
            return (self._db.execute("SELECT count(*) FROM files").fetchone()[0],
                    self._db.execute("SELECT count(*) FROM pieces").fetchone()[0],
                    self._db.execute("SELECT count(*) FROM words").fetchone()[0])