"""Library-wide search.

A full walk of a big NAS library takes tens of seconds, so the index is built in a
background thread at startup, refreshed every SEARCH_REFRESH_MINUTES, and searches
always answer from the last complete index (or the partial one while the first
build is still running).
"""
import logging
import os
import re
import threading
import time

from . import config

log = logging.getLogger("jshare.search")

_SPLIT = re.compile(r"[\s._\-\[\]()]+")
KIND_ORDER = {"video": 0, "audio": 1, "image": 2}
# Player/scraper side folders full of thumbnails (Jellyfin trickplay, Kodi extrafanart, ...)
JUNK_DIRS = {"extrafanart", "extrathumbs", "trickplay", "metadata", "@eadir", "#recycle", "$recycle.bin"}


def norm(s: str) -> str:
    return " " + _SPLIT.sub(" ", s.lower()).strip() + " "


class Index:
    def __init__(self) -> None:
        self.files: list[tuple] = []   # (rel, norm_rel, norm_name, kind, size)
        self.dirs: list[tuple] = []    # (rel, norm_rel, norm_name)
        self.partial: list[tuple] = []
        self.partial_dirs: list[tuple] = []
        self.built_at = 0.0
        self.building = False
        self.took = 0.0
        self._lock = threading.Lock()
        self._artwork = None

    # ------------------------------------------------------------ building
    def start(self, artwork_re) -> None:
        self._artwork = artwork_re
        threading.Thread(target=self._loop, name="search-index", daemon=True).start()

    def _loop(self) -> None:
        while True:
            self.rebuild()
            time.sleep(max(5, config.SEARCH_REFRESH_MINUTES) * 60)

    def rebuild_async(self) -> bool:
        if self.building:
            return False
        threading.Thread(target=self.rebuild, name="search-reindex", daemon=True).start()
        return True

    def rebuild(self) -> None:
        with self._lock:
            if self.building:
                return
            self.building = True
        t0 = time.time()
        files, dirs = [], []
        self.partial, self.partial_dirs = files, dirs
        root = str(config.MEDIA_DIR)
        skip = {x.lower() for x in config.SEARCH_EXCLUDE}
        try:
            for cur, dnames, fnames in os.walk(root, onerror=lambda e: None):
                rel_dir = os.path.relpath(cur, root).replace(os.sep, "/")
                rel_dir = "" if rel_dir == "." else rel_dir
                keep = []
                for d in dnames:
                    if d.startswith((".", "@")) or d.lower().endswith(".trickplay") or d.lower() in JUNK_DIRS:
                        continue
                    r = f"{rel_dir}/{d}" if rel_dir else d
                    if r.lower() in skip or (not rel_dir and d.lower() in skip):
                        continue
                    keep.append(d)
                    dirs.append((r, norm(r), norm(d)))
                dnames[:] = keep
                for f in fnames:
                    if f.startswith((".", "@")):
                        continue
                    kind = config.kind_of(_P(f))
                    if not kind:
                        continue
                    if kind == "image" and self._artwork and self._artwork.search(os.path.splitext(f)[0]):
                        continue
                    r = f"{rel_dir}/{f}" if rel_dir else f
                    try:
                        size = os.stat(os.path.join(cur, f)).st_size
                    except OSError:
                        size = 0
                    files.append((r, norm(r), norm(os.path.splitext(f)[0]), kind, size))
            self.files, self.dirs = files, dirs
            self.built_at = time.time()
            self.took = self.built_at - t0
            log.info("search index: %d files, %d folders in %.1fs", len(files), len(dirs), self.took)
        except Exception:  # noqa: BLE001
            log.exception("search index build failed")
        finally:
            self.partial, self.partial_dirs = [], []
            self.building = False

    # ------------------------------------------------------------ querying
    def search(self, q: str, limit: int = 100, kinds: set[str] | None = None) -> dict:
        tokens = [t for t in norm(q).split() if t]
        ready = bool(self.built_at)
        files = self.files if ready else list(self.partial)
        dirs = self.dirs if ready else list(self.partial_dirs)
        out = {"q": q, "indexing": self.building, "ready": ready, "indexed": len(files),
               "built_at": self.built_at or None, "files": [], "dirs": [], "total": 0}
        if not tokens:
            return out
        phrase = " " + " ".join(tokens)

        def score(nrel: str, nname: str) -> float:
            s = 0.0
            for t in tokens:
                if t in nname:
                    s += 3
                if " " + t in nname:
                    s += 1  # matches at a word start
            if phrase in nname:
                s += 5
            return s - len(nrel) / 400

        hits = []
        for rel, nrel, nname, kind, size in files:
            if kinds and kind not in kinds:
                continue
            if all(t in nrel for t in tokens):
                hits.append((-score(nrel, nname), KIND_ORDER.get(kind, 9), rel, kind, size))
        hits.sort()
        out["total"] = len(hits)
        out["files"] = [{"path": r, "name": r.rsplit("/", 1)[-1], "folder": r.rsplit("/", 1)[0] if "/" in r else "",
                         "kind": k, "size": sz} for _, _, r, k, sz in hits[:limit]]

        dhits = []
        for rel, nrel, nname in dirs:
            if all(t in nname for t in tokens):  # folders only match on their own name
                dhits.append((-score(nrel, nname), rel))
        dhits.sort()
        out["dirs"] = [{"path": r, "name": r.rsplit("/", 1)[-1], "folder": r.rsplit("/", 1)[0] if "/" in r else ""}
                       for _, r in dhits[:12]]
        return out


class _P:
    """Tiny stand-in so config.kind_of() can read a suffix without building a Path."""
    __slots__ = ("suffix",)

    def __init__(self, name: str) -> None:
        self.suffix = os.path.splitext(name)[1]


INDEX = Index()
