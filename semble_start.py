"""(QA_START=semble) A question answered with no index of our own.

Where reading starts is found by Semble (https://github.com/MinishLab/semble):
a search over the files of a repository that runs on this machine, with no
key and no network after its model is downloaded once. Semble keeps its own
cache and reads again only the files that changed, so a new commit or
another branch needs no ingest.

Semble answers with chunks: a file and a range of lines. The chain does not
read chunks. It reads the pieces our own cutter makes (disk_store.py), so
each chunk is turned into the pieces of that file that share a line with it,
in Semble's order. From there everything is as before: the judge scores the
pieces, the chain follows names on disk, the writer answers.

Nothing here is used unless QA_START=semble. The guard's checks do not use it.

SEMBLE_CONTENT: what Semble searches, separated by commas (code, docs,
config). Default: all three, as the ingest takes in files of every kind.
SEMBLE_RERANK=0: Semble's own reranking for code is off (it ranks test
files, examples and legacy code lower). Default 1 = Semble's default.
"""
import json
import os
import shutil
import subprocess
import threading
import time

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

import disk_store
import skills_lib

router = APIRouter()
_lock = threading.Lock()          # one Semble search or index build at a time
_stores: dict = {}                # repository -> SembleStore
_repo = ""                        # the repository questions are asked about


class SembleStore(disk_store.DiskStore):
    """The files of a repository as the chain reads them, and one more
    thing: the pieces a question starts from."""

    def __init__(self, repo: str):
        super().__init__(repo)
        self._given: set = set()  # addresses handed out as starting pieces
        self.found_by: dict = {}  # piece -> number of the query that found it
        self._lean = None         # the lean index, see _definitions()
        self._lean_checked = False  # compared with the files for this question
        self._tracked = None      # the files git knows, for this question
        self._texts: dict = {}    # file -> its bytes, for this question

    # Where a name is defined, and which pieces contain a name. DiskStore
    # answers both by searching the repository with git and reading through
    # the files it finds. That is right for the guard, which asks about a
    # few names. A question asks about dozens of names per step, and on
    # disk that took ten seconds. So here the answers come from the lean
    # index (lean_index.py): a small SQLite file with each piece's address
    # and each word's pieces. It holds no code. A body is still read from
    # the file on disk. Before each question the files' dates are compared
    # with the index, and files that changed are cut again.

    def refresh(self) -> None:
        super().refresh()
        with self._lock:
            self._lean_checked = False
            self._tracked, self._texts = None, {}

    def _pieces(self, path: str) -> list:
        """A file's cut. It is kept in the lean index's file as well as in
        memory, so the repository is not cut again after a restart. A saved
        cut is used only when the file still has the date and size it was
        cut at; otherwise the file is cut again and the saved cut
        replaced."""
        import lean_index
        try:
            st = os.stat(os.path.join(self.repo, path))
        except OSError:
            return []
        with self._lock:
            old = self._cut.get(path)
            if old and old[0] == st.st_mtime_ns and old[1] == st.st_size:
                return old[2]
            if self._lean is None:
                self._lean = lean_index.LeanIndex(self.repo)
            lean = self._lean
        got = lean.cut_get(path, st.st_mtime_ns, st.st_size)
        if got is not None:
            with self._lock:
                self._cut[path] = (st.st_mtime_ns, st.st_size, got)
            return got
        pieces = super()._pieces(path)
        with self._lock:
            now = self._cut.get(path)
        if now and now[2] is pieces:
            lean.cut_put(path, now[0], now[1], pieces)
        return pieces

    def _definitions(self):
        """The lean index, in line with the files as they are now."""
        import lean_index
        with self._lock:
            if self._lean is None:
                self._lean = lean_index.LeanIndex(self.repo)
            if not self._lean_checked:
                did = self._lean.update(self._files(), self._pieces)
                self.lean_did = did       # for the footer of the question
                self._lean_checked = True
                if did["cut"] or did["gone"]:
                    n_files, n_pieces, n_words = self._lean.counts()
                    print(f"🪶 lean index: {did['cut']} file(s) cut, "
                          f"{did['gone']} gone, in {did['secs']}s. It holds "
                          f"{n_files} files, {n_pieces} pieces, "
                          f"{n_words} word entries.")
            return self._lean

    def _file_holds(self, path: str, pattern: str) -> bool:
        """Whether the file itself holds `pattern`, by the rules of the
        search on disk (DiskStore.grep): a file git knows is read as it is
        now and skipped when git would call it binary; a new file counts
        when it is text. A piece's body can hold words the cutter added (the
        note about lines taken out, the #ifdef lines around a function), so
        the body alone is not enough: the file is the evidence."""
        new = self._new_files()
        if path in new:
            return pattern in new[path]
        with self._lock:
            if self._tracked is None:
                self._tracked = set(self._git("ls-files", "-z").split("\0"))
            if path not in self._tracked:
                return False
            data = self._texts.get(path)
            if data is None:
                try:
                    with open(os.path.join(self.repo, path), "rb") as f:
                        data = f.read()
                except OSError:
                    data = b"\0"
                self._texts[path] = data
        return b"\0" not in data[:8000] and pattern.encode("utf-8") in data

    def grep(self, pattern: str, max_results: int) -> dict:
        """Every piece whose body holds `pattern`, in the form DiskStore.grep
        returns it and counted the same way. The lean index names the
        pieces; their bodies are read from the files."""
        found = self._definitions().containing(pattern) if pattern else None
        if found is None:
            return super().grep(pattern, max_results)
        sure, by_file = found
        stop = max_results * 4
        rows, matched, scanned = [], 0, 0
        for path in sorted(by_file):
            if not self._file_holds(path, pattern):
                continue
            want = by_file[path]
            if sure and len(rows) >= max_results:
                matched += len(want)       # no body is needed any more
                scanned += len(want)
            else:
                for dk, name, line, kind, body in self._pieces(path):
                    if dk not in want:
                        continue
                    scanned += 1
                    if sure or pattern in body:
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

    def _files_with(self, names: list) -> dict:
        """Not searched for here: see _definitions()."""
        return {n: [] for n in names}

    def smembers(self, key: str) -> set:
        if key.startswith("symbol_name:"):
            name = key[len("symbol_name:"):]
            if name not in disk_store.WHOLE_FILE:
                return {"symbol:" + dk
                        for dk in self._definitions().get(name, ())}
        return super().smembers(key)

    def kinds(self) -> dict:
        """The kinds of files of the repository as Semble sorts them:
        {"code": {"c": 240, ...}, "docs": {...}, "config": {...}}."""
        from pathlib import Path
        from semble import ContentType
        from semble.index import files as sf
        out = {t.value: {} for t in ContentType}
        for path in self._files():
            kind = sf.detect_language(Path(path))
            for t, langs in sf._CONTENT_TYPE_LANGUAGES.items():
                if kind in langs:
                    out[t.value][kind] = out[t.value].get(kind, 0) + 1
        return {g: dict(sorted(k.items(), key=lambda t: -t[1]))
                for g, k in out.items()}

    def _index(self, content=None):
        """Semble's index of the repository.

        SEMBLE_KEEP_INDEX=1 (default 0 = as before: Semble is asked for the
        index on every call, which reads the repository again in full unless
        a saved index exists):
        the index is saved after it is built and kept in memory. On the next
        call only Semble's own check runs (every file's date against the
        saved index). The index in memory is used again when that check says
        nothing changed AND the saved index is still the one held here (its
        file was not touched by another program). In every other case Semble
        is asked as before. If the check cannot be called, also as before."""
        from semble import ContentType, SembleIndex
        wanted = list(content or ()) or [w.strip() for w in os.environ.get(
            "SEMBLE_CONTENT", "code,docs,config").split(",") if w.strip()]
        if wanted == ["judge"]:            # the judge chose nothing: all
            wanted = ["code", "docs", "config"]
        types = tuple(ContentType(w) for w in wanted)
        self.index_how = "built or loaded by Semble"
        # One position (lean_index.slot): Semble saves its index in this
        # engine's position, and only for the repository asked about now.
        # The saved index of any other repository is removed first.
        try:
            import lean_index
            from semble.cache import cache_key
            place = os.path.join(lean_index.slot(), "semble")
            os.makedirs(place, exist_ok=True)
            os.environ["SEMBLE_CACHE_LOCATION"] = place
            mine = cache_key(self.repo)
            for name in os.listdir(place):
                if name != mine:
                    shutil.rmtree(os.path.join(place, name), ignore_errors=True)
        except Exception as e:
            print(f"⚠️  Semble index: its one position could not be set "
                  f"({str(e)[:200]}); Semble keeps it where it did before")
        if os.environ.get("SEMBLE_KEEP_INDEX", "0") != "1":
            return SembleIndex.from_path(self.repo, content=types)
        try:
            from semble.cache import (find_index_from_cache_folder,
                                      get_validated_cache, save_index_to_cache)

            def saved_id(folder):
                """Which saved index this is: the date and size of its file."""
                try:
                    st = os.stat(os.path.join(str(folder), "metadata.json"))
                    return (st.st_mtime_ns, st.st_size)
                except OSError:
                    return None

            key = tuple(sorted(wanted))
            kept = getattr(self, "_kept", None)
            if kept is None:
                kept = self._kept = {}
            folder = find_index_from_cache_folder(self.repo, types)
            before = saved_id(folder)
            held = kept.get(key)
            if (held and before is not None and held[1] == before
                    and get_validated_cache(self.repo, None, types)):
                self.index_how = "kept in memory"
                return held[0]
            index = SembleIndex.from_path(self.repo, content=types)
            if index.loaded_from_disk:
                self.index_how = "loaded from the saved index"
                after = saved_id(folder)
                # kept only when the saved index did not change while loading
                kept[key] = (index, after) if after == before else None
            else:
                self.index_how = "built"
                save_index_to_cache(index, self.repo)
                kept[key] = (index, saved_id(folder))
            return index
        except Exception as e:
            print(f"⚠️  Semble index: keeping it in memory failed "
                  f"({str(e)[:200]}); asked from Semble as before")
            self.index_how = "built or loaded by Semble"
            return SembleIndex.from_path(self.repo, content=types)

    def start_pieces(self, queries, k: int, skip=(), content=None) -> tuple[list, dict]:
        """The addresses of the pieces to start from, best first, and what
        was done (for the log). `queries` is one search query or several.

        A long function is several chunks and one piece, so k chunks can
        hold fewer than k pieces. More chunks are asked for until there are
        k pieces or Semble has no more chunks.

        Several queries: each one is searched for up to k pieces. The lists
        are then merged in turns (the first piece of each query, then the
        second of each, ...) and a piece is counted once."""
        if isinstance(queries, str):
            queries = [queries]
        rerank = os.environ.get("SEMBLE_RERANK", "1") != "0"
        with _lock:
            t0 = time.time()
            index = self._index(content)
            built = round(time.time() - t0, 2)
            total = index.stats.total_chunks
            t0 = time.time()
            lists, chunks = [], 0
            for query in queries:
                n = min(max(k, 1), max(total, 1))
                while True:
                    hits = index.search(query, top_k=n,
                                        rerank=None if rerank else False)
                    one = self._to_pieces(hits, k, skip)
                    if len(one) >= k or len(hits) < n or n >= total:
                        break
                    n = min(n * 2, total)
                lists.append(one)
                chunks += len(hits)
            out, seen = [], set()
            for i in range(max((len(one) for one in lists), default=0)):
                for one in lists:
                    if i < len(one) and one[i] not in seen:
                        seen.add(one[i])
                        out.append(one[i])
            # Which query found each piece: a part of the question goes
            # before the whole question (the first query), and among the
            # parts the one that ranks the piece best.
            found: dict = {}
            for qi, one in enumerate(lists):
                for rank, dk in enumerate(one):
                    old = found.get(dk)
                    if (old is None or (old[0] == 0 and qi > 0)
                            or (qi > 0 and rank < old[1])):
                        found[dk] = (qi, rank)
            self.found_by = {dk: found[dk][0] for dk in out}
            self._given = set(out)
            return out, {"chunks": chunks, "of": total, "pieces": len(out),
                         "files": index.stats.indexed_files,
                         "queries": len(queries),
                         "per_query": [len(one) for one in lists],
                         "index_secs": built,
                         "index_how": getattr(self, "index_how", ""),
                         "search_secs": round(time.time() - t0, 2)}

    def _to_pieces(self, hits: list, k: int, skip=()) -> list:
        """Each chunk, in order, as the pieces that share a line with it.
        The file's own top piece (<module>) is the code outside every other
        piece, so it is taken only when no other piece shares a line."""
        out, seen = [], set()
        for hit in hits:
            c = hit.chunk
            named, top = [], []
            for dk, name, line, _kind, body in self._pieces(c.file_path):
                if name in disk_store.WHOLE_FILE:
                    top.append((line, dk))
                elif line <= c.end_line and line + body.count("\n") >= c.start_line:
                    named.append((line, dk))
            for _line, dk in sorted(named or top):
                if dk not in seen and dk not in skip:
                    seen.add(dk)
                    out.append(dk)
            if len(out) >= k:
                break
        return out[:k]

    def mget(self, keys) -> list:
        """The judge's scoring step reads one record per candidate. For a
        starting piece handed out above, the record says where the piece
        is; every other key is answered as DiskStore answers it (nothing)."""
        out = []
        for key in keys:
            dk = key[len("skill:"):] if str(key).startswith("skill:") else ""
            p = skills_lib.parse_def_key(dk) if dk in self._given else None
            out.append(json.dumps({"def_key": dk,
                                   "skill_name": f"{p[1]} ({p[0]})"})
                       if p else None)
        return out


def repo() -> str:
    return _repo


def set_repo(folder: str) -> str:
    """The repository questions are asked about: the git folder `folder`
    is in. Returns its top folder."""
    global _repo
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise ValueError("This folder does not exist.")
    top = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0:
        raise ValueError("This folder is not a git repository.")
    _repo = os.path.realpath(top.stdout.strip())
    return _repo


def store() -> SembleStore:
    """The store of the chosen repository. Before each question what git
    finds is asked again, so files that changed are read as they are now."""
    if not _repo:
        raise RuntimeError("Choose a repository for the questions first "
                           "(the QA tab).")
    with _lock:
        if _repo not in _stores:
            # One position: the index holds one repository at a time. The
            # store of the repository asked about before is let go, and with
            # it its index in memory and its hold on the index file.
            for old in _stores.values():
                if old._lean is not None:
                    old._lean.close()
            _stores.clear()
            _stores[_repo] = SembleStore(_repo)
        else:
            _stores[_repo].refresh()
        return _stores[_repo]


# ── entry points ──────────────────────────────────────────────────────────────

def attach(app, service) -> None:
    """Called once by codebase_qa_service.py: the question page at /qa and
    the entry points that say which repository it asks about."""
    from templates import HTML

    @router.get("/qa", response_class=HTMLResponse)
    def qa_page():
        return HTMLResponse(HTML)

    @router.get("/api/qa/repo")
    def qa_repo():
        return {"repo": _repo}

    @router.post("/api/qa/repo")
    def qa_set_repo(folder: str):
        try:
            return {"repo": set_repo(folder)}
        except ValueError as e:
            return {"repo": _repo, "error": str(e)}

    app.include_router(router)