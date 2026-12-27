"""(GUARD_STORE=disk) The chain's view of a repository without an index.

The chain in codebase_qa_service.py asks its store a few things: where a name
is defined, how many definitions it has, the body of one piece, which pieces
a file has, which whole files exist, and where a text is used. DiskStore
answers these from the working folder itself, at the moment they are asked:

    git finds the files that hold a name or a text (git grep), and
    only those files are cut into pieces, with the same cutter the ingest
    uses (ingester.extract_symbols_from_bytes), so the pieces and their
    addresses are the same as in the index.

Nothing is prepared in advance, nothing is written to disk, no embeddings
are made and no model is called. A file that was cut is kept in memory and
cut again only when its size or time of change is different, so a file the
agent has just written is read as written.

Read: the files git knows and the new files git does not ignore. Not read:
files git ignores, and binary files (git grep does not search them).

Not covered (the chain is given empty answers and goes on): history (a range
of commits), stored descriptions, and the ids of stored skills.
"""
import os
import re
import stat
import subprocess
import tempfile
import threading

WHOLE_FILE = ("<module>", "<blob>")   # the names of a file's own top piece


class _Pipe:
    """The batched reads the chain makes. Questions about many names at once
    are answered with one search over the repository for all of them."""

    def __init__(self, store):
        self._store, self._calls = store, []

    def __getattr__(self, name):
        def _add(*args, **kwargs):
            self._calls.append((name, args))
            return self
        return _add

    def execute(self):
        names = [args[0][len("symbol_name:"):] for name, args in self._calls
                 if name in ("scard", "smembers") and args
                 and str(args[0]).startswith("symbol_name:")]
        if len(names) > 1:
            self._store._files_with(names)
        out = [getattr(self._store, name)(*args) for name, args in self._calls]
        self._calls = []
        return out


class DiskStore:
    def __init__(self, repo: str):
        self.repo = os.path.abspath(repo)
        self._lock = threading.RLock()
        self._cut: dict = {}       # path -> (time of change, size, [piece, ...])
        self._with: dict = {}      # name -> [path, ...]: the files that hold it
        self._listing = None       # every file that is read
        self._new = None           # the new files git does not know yet
        self.cut_files = 0         # how many files were cut since refresh()

    def refresh(self) -> None:
        """Before a new command: what git finds is asked again. The cut
        files stay; each is checked against the disk when it is used."""
        with self._lock:
            self._with, self._listing, self._new = {}, None, None
            self.cut_files = 0

    # ── git ────────────────────────────────────────────────────────────────
    def _git(self, *args) -> str:
        out = subprocess.run(["git", "-C", self.repo, *args],
                             capture_output=True)
        # git grep ends with 1 when nothing was found: not an error
        return out.stdout.decode("utf-8", "replace")

    def _files(self) -> list:
        import ingester
        with self._lock:
            if self._listing is None:
                self._listing = sorted(
                    p for p in self._git("ls-files", "-co",
                                         "--exclude-standard", "-z").split("\0")
                    if p and ingester.is_ingestable(p))
            return self._listing

    def _new_files(self) -> dict:
        """The text of the new files git does not know yet (and does not
        ignore): path -> text. git's own search covers the files it knows;
        these few are searched here."""
        import ingester
        with self._lock:
            if self._new is None:
                self._new = {}
                for p in self._git("ls-files", "-o", "--exclude-standard",
                                   "-z").split("\0"):
                    if not p or not ingester.is_ingestable(p):
                        continue
                    try:
                        with open(os.path.join(self.repo, p), "rb") as f:
                            data = f.read()
                    except OSError:
                        continue
                    if b"\0" not in data:             # not a binary file
                        self._new[p] = data.decode("utf-8", "replace")
            return self._new

    def _files_with(self, names: list) -> dict:
        """For each name, the files that hold it as a whole word. One git
        search for all the names that were not asked before."""
        import ingester
        with self._lock:
            new = [n for n in dict.fromkeys(names)
                   if n and n not in self._with and n not in WHOLE_FILE
                   and "\n" not in n]
            if new:
                found: dict = {n: set() for n in new}
                with tempfile.NamedTemporaryFile("w", suffix=".txt",
                                                 encoding="utf-8") as f:
                    f.write("\n".join(new) + "\n")
                    f.flush()
                    out = self._git("grep", "-I", "-z", "-n", "-o", "-w",
                                    "-F", "-f", f.name)
                for line in out.split("\n"):
                    path, _sep, rest = line.partition("\0")
                    _line, _sep, match = rest.partition("\0")
                    if match in found and ingester.is_ingestable(path):
                        found[match].add(path)
                for path, text in self._new_files().items():
                    for n in new:
                        if n in text and re.search(
                                r"(?<!\w)" + re.escape(n) + r"(?!\w)", text):
                            found[n].add(path)
                for n in new:
                    self._with[n] = sorted(found[n])
            return {n: self._with.get(n, []) for n in names}

    # ── cutting one file ───────────────────────────────────────────────────
    def _pieces(self, path: str) -> list:
        """The pieces of one file: (address, name, line, type, body)."""
        import ingester
        full = os.path.join(self.repo, path)
        try:
            st = os.stat(full)
        except OSError:
            return []
        if not stat.S_ISREG(st.st_mode):
            return []
        with self._lock:      # one file is cut at a time: the cutter's
            old = self._cut.get(path)          # parsers are shared
            if old and old[0] == st.st_mtime_ns and old[1] == st.st_size:
                return old[2]
            try:
                with open(full, "rb") as f:
                    syms = ingester.extract_symbols_from_bytes(
                        f.read(), path) or []
            except Exception as e:
                print(f"⚠️  disk store: {path} could not be cut "
                      f"({type(e).__name__}: {str(e)[:120]})")
                syms = []
            pieces = sorted(
                (ingester.local_def_key(path, s), s["name"], s["line"],
                 s["structureType"], s.get("code") or "") for s in syms)
            self._cut[path] = (st.st_mtime_ns, st.st_size, pieces)
            self.cut_files += 1
            return pieces

    # ── what the chain asks ────────────────────────────────────────────────
    def smembers(self, key: str) -> set:
        if key.startswith("symbol_name:"):
            name = key[len("symbol_name:"):]
            if name == "<module>":
                # every file, without cutting any: a file's own top piece is
                # looked up when its body is asked for (hget)
                return {f"symbol:{p}:<module>:1:module" for p in self._files()}
            if name == "<blob>":
                return set()
            return {"symbol:" + dk
                    for path in self._files_with([name])[name]
                    for dk, n, _l, _k, _b in self._pieces(path) if n == name}
        if key.startswith("file_symbols:"):
            return {"symbol:" + p[0]
                    for p in self._pieces(key[len("file_symbols:"):])}
        return set()

    def scard(self, key: str) -> int:
        return len(self.smembers(key))

    def hget(self, key: str, field: str):
        if not key.startswith("code:") or field != "body":
            return None
        dk = key[len("code:"):]
        # address = path:name:line:type; the path may hold ":" itself
        path, name = dk.rsplit(":", 3)[:2] if dk.count(":") >= 3 else (dk, "")
        pieces = self._pieces(path)
        for p in pieces:
            if p[0] == dk:
                return p[4]
        if name in WHOLE_FILE:
            for p in pieces:
                if p[1] in WHOLE_FILE:
                    return p[4]
        return None

    def lrange(self, key: str, start: int, end: int) -> list:
        return []

    def get(self, key: str):
        return None

    def hvals(self, key: str) -> list:
        return []

    def zrank(self, key: str, member):
        return None

    def mget(self, keys) -> list:
        return [None for _ in keys]

    def pipeline(self, transaction: bool = False) -> _Pipe:
        return _Pipe(self)

    def grep(self, pattern: str, max_results: int) -> dict:
        """Every piece whose body holds `pattern`, in the form
        skills_lib.grep_code_ft returns for the current state. git finds the
        files; they are cut one by one until the count is settled. As in the
        index's search, the count stops at four times max_results."""
        import ingester
        stop = max_results * 4
        rows, matched, scanned = [], 0, 0
        files = sorted(
            {p for p in self._git("grep", "-I", "-l", "-z", "-F", "-e",
                                  pattern).split("\0")
             if p and ingester.is_ingestable(p)}
            | {p for p, text in self._new_files().items()
               if pattern in text}) if pattern else []
        for path in files:
            for dk, name, line, kind, body in self._pieces(path):
                scanned += 1
                if pattern in body:
                    matched += 1
                    if len(rows) < max_results:
                        rows.append({"def_key": dk, "file": path,
                                     "symbol": name, "struct_type": kind,
                                     "line": str(line), "body": body})
            if matched >= stop:
                break
        return {"rows": rows, "total_matched": matched,
                "total_is_exact": matched < stop,
                "candidates_scanned": scanned, "window_dropped": 0,
                "code_at_partial": False}