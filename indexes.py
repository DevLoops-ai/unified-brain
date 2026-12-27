"""The indexes of the repositories.

The check for a problem that is solved only partly starts from the meaning of
what the human asked, and that needs an index with embeddings. Each
repository has its own index: one database file in
~/.rogue-protector/indexes/. The app makes it (next_claude.py with
--snapshot and --db); the guard only reads it. The rogue check does not use
it.

The index is used to find where reading starts. The code itself is read
from the files as they are now. So an index made from an older commit, or
from another branch, still serves; what it cannot find is code that is new
since then. state() says how far the index is from the code on disk, so
that this can be told to the user.

The embeddings go through OpenRouter with the OpenRouter key, so an index
can be made and used only when the app is set to OpenRouter.
"""
import hashlib
import os
import subprocess
import threading

import skills_lib
import store

HOME = os.path.join(os.path.expanduser("~"), ".rogue-protector")
FOLDER = os.path.join(HOME, "indexes")
EMBEDDER = "qwen"         # the code vectors of an index (through OpenRouter)

_lock = threading.Lock()
_open: dict = {}          # index file -> (which file on disk, text view, bytes view)


def _git(repo: str, *args) -> str:
    """What git answers, or "" when it cannot answer."""
    try:
        out = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                             text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def repo_of(folder: str) -> str:
    """The repository a folder belongs to: the top folder git names, by its
    real path. A folder that is not in git is taken as it is."""
    folder = os.path.abspath(folder or os.getcwd())
    return os.path.realpath(_git(folder, "rev-parse", "--show-toplevel")
                            or folder)


def file_for(repo: str) -> str:
    """The index file of a repository: its folder name, and a short mark
    made from its whole path, so two repositories with the same folder name
    do not share a file."""
    mark = hashlib.sha1(repo.encode("utf-8")).hexdigest()[:12]
    return os.path.join(FOLDER, f"{os.path.basename(repo) or 'repo'}-{mark}.db")


def _views(path: str):
    """The index file, opened once. When the file was deleted and made
    again (a new ingest), it is opened again: the old views would go on
    reading the deleted file."""
    st = os.stat(path)
    which = (st.st_dev, st.st_ino)
    with _lock:
        old = _open.get(path)
        if old and old[0] == which:
            return old[1], old[2]
        if old:
            old[1].close()
        text = store.open(path)
        _open[path] = (which, text, text.binary())
        return _open[path][1], _open[path][2]


def state(folder: str) -> dict:
    """What is known about the index of the repository `folder` is in.

    ready: the index can be used: the ingest of its commit is finished and
    its embeddings are stored. commits_not_in_index: commits the code on
    disk has and the index was not made from. commits_only_in_index: commits
    the index was made from that the code on disk does not have (another
    branch). Both are None when git does not know the index's commit."""
    repo = repo_of(folder)
    path = file_for(repo)
    out = {"repo": repo, "file": path, "ready": False,
           "openrouter": skills_lib.all_via_openrouter(),
           "commit": "", "made_at": None, "ingest": "", "embeddings": "",
           "error": "",
           "embedded": 0, "to_embed": 0,
           "head": _git(repo, "rev-parse", "HEAD"),
           "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
           "commits_not_in_index": None, "commits_only_in_index": None,
           "same_commit": False}
    if not os.path.isfile(path):
        return out
    try:
        r, _rb = _views(path)
        commit = r.get("resume_point") or ""
        run = r.hgetall("ingest_run") or {}
        emb = r.hgetall(f"embed_run:{EMBEDDER}") or {}
    except Exception as e:
        out["ingest"] = f"the index file could not be read ({type(e).__name__})"
        return out
    out["commit"] = commit
    out["made_at"] = int(run.get("finished_at") or 0) or None
    out["ingest"] = run.get("status") or ""
    out["error"] = run.get("last_error") or ""
    out["embeddings"] = emb.get("status") or ""
    out["embedded"] = int(emb.get("done") or 0)
    out["to_embed"] = int(emb.get("total") or 0)
    out["ready"] = bool(commit and out["ingest"] == "done"
                        and out["embeddings"] == "done")
    if commit and out["head"]:
        out["same_commit"] = commit == out["head"]
        a = _git(repo, "rev-list", "--count", f"{commit}..HEAD")
        b = _git(repo, "rev-list", "--count", f"HEAD..{commit}")
        if a.isdigit() and b.isdigit():
            out["commits_not_in_index"] = int(a)
            out["commits_only_in_index"] = int(b)
    return out


def release(folder: str) -> None:
    """Let go of the index file of the repository `folder` is in. The app
    asks for this before it deletes the file: Windows does not delete a
    file that is open. The file is opened again when it is next needed."""
    path = file_for(repo_of(folder))
    with _lock:
        old = _open.pop(path, None)
    if old:
        old[1].close()


def open_for(folder: str):
    """(text view, bytes view, state) of the index of the repository
    `folder` is in, or (None, None, state) when there is none to use."""
    s = state(folder)
    if not s["ready"]:
        return None, None, s
    r, rb = _views(s["file"])
    return r, rb, s