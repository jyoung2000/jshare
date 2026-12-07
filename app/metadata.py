"""Movie / TV / anime metadata for a shared file.

Lookup order (earlier wins, later only fills gaps):
  1. Sidecar files written by Jellyfin, Kodi, tinyMediaManager, Radarr/Sonarr, Plex local assets:
     <file>.nfo, movie.nfo, tvshow.nfo, <file>-poster/-fanart/-thumb, poster/folder/fanart,
     season01-poster, Season folder art.
  2. IDs in folder/file names: [imdbid-tt123], {imdb-tt123}, [tmdbid-123], {tmdb-123}, [tvdbid-123].
  3. TMDB (needs TMDB_API_KEY): exact match by ID, otherwise a title/year search with a
     similarity check. Episode titles/stills, absolute anime numbering mapped to seasons.
  4. OMDb (needs OMDB_API_KEY): the IMDb rating and vote count, plus text fields if TMDB is off.
"""
import asyncio
import difflib
import io
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageOps

from . import config

log = logging.getLogger("jshare.meta")

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".tbn")
LIBRARY_NAMES = {"movies", "films", "film", "tv", "tv shows", "shows", "series", "anime", "kids",
                 "documentaries", "media", "videos", "jmedia", "4k", "uhd", "cartoons"}
SEASON_DIR = re.compile(r"^(?:season|series|staffel|saison|temporada|s)[ ._-]*(\d{1,3})\b|^specials?$", re.I)
EP_PATTERNS = [
    re.compile(r"\b[Ss](\d{1,2})[ ._-]*[Ee](\d{1,4})"),
    re.compile(r"\b(\d{1,2})x(\d{2,3})\b"),
]
ANIME_ABS = re.compile(r"(?:^|\s)-\s*(?:E|EP)?(\d{1,4})(?:v\d)?(?=\s|$|\(|\[)", re.I)
EP_WORD = re.compile(r"\b(?:episode|ep)[ ._]?(\d{1,4})\b", re.I)
YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
JUNK = re.compile(
    r"\b(2160p|1440p|1080[pi]|720p|576p|480p|4k|uhd|hdr10\+?|hdr|dv|dovi|dolby ?vision|blu-?ray|bdrip|brrip|"
    r"bdremux|remux|web-?dl|web-?rip|webrip|web|hdtv|dvdrip|dvd|x264|x265|h ?26[45]|hevc|avc|av1|aac\d?|ac3|"
    r"eac3|dts(?:-hd)?|truehd|ddp?\d?|atmos|10 ?bit|8 ?bit|proper|repack|extended|unrated|imax|director'?s cut|"
    r"multi|dual[ -]?audio|subbed|dubbed)\b.*$",
    re.I,
)
CAMERA = re.compile(r"^(img|vid|pxl|dsc|dscn|mvi|gopr|gp|mov|dji|screen ?recording|signal)[ _-]?\d|^\d{4}[-_]\d{2}[-_]\d{2}|^\d+$", re.I)
ID_PATTERNS = {
    "imdb": re.compile(r"(?:imdbid|imdb)[-=: ]?(tt\d{7,9})", re.I),
    "tmdb": re.compile(r"(?:tmdbid|tmdb)[-=: ]?(\d+)", re.I),
    "tvdb": re.compile(r"(?:tvdbid|tvdb)[-=: ]?(\d+)", re.I),
}
TMDB = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/"


class MetaError(Exception):
    pass


# ---------------------------------------------------------------- small helpers

def _index(folder: Path) -> dict[str, Path]:
    """Case-insensitive file index for one folder."""
    try:
        return {p.name.lower(): p for p in folder.iterdir() if p.is_file()}
    except OSError:
        return {}


def _find_img(idx: dict[str, Path], names: list[str]) -> Path | None:
    for n in names:
        for ext in IMG_EXT:
            p = idx.get(f"{n.lower()}{ext}")
            if p:
                return p
    return None


def _is_library_root(d: Path) -> bool:
    return d == config.MEDIA_DIR or d.name.lower() in LIBRARY_NAMES or config.MEDIA_DIR not in d.parents


def _video_count(idx: dict[str, Path]) -> int:
    return sum(1 for n, p in idx.items()
               if p.suffix.lower() in config.VIDEO_EXT and not re.search(r"sample|trailer|-featurette|-extra", n))


def _num(v) -> int | None:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _set(m: dict, key: str, value) -> None:
    """Fill a field only if it is still empty."""
    if value in (None, "", [], {}):
        return
    if m.get(key) in (None, "", [], {}):
        m[key] = value


def clean_name(name: str) -> tuple[str, int | None]:
    """'The.Matrix.1999.1080p.BluRay.x264' -> ('The Matrix', 1999)."""
    s = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", name)
    if " " not in s.strip():
        s = re.sub(r"[._]+", " ", s)
    else:
        s = s.replace("_", " ")
    year = None
    matches = [m for m in YEAR.finditer(s) if m.start() > 0]
    if matches:
        m = matches[-1]
        year = int(m.group(1))
        s = s[:m.start()]
    s = JUNK.sub("", s)
    s = re.sub(r"\([^)]*\)?", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -_.,")
    return s, year


def parse_episode(stem: str) -> tuple[int | None, int, str] | None:
    """Return (season or None for absolute numbering, episode, text before the episode tag)."""
    for rx in EP_PATTERNS:
        m = rx.search(stem)
        if m:
            return int(m.group(1)), int(m.group(2)), stem[:m.start()]
    plain = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", stem)
    m = ANIME_ABS.search(plain)
    if m:
        n = int(m.group(1))
        if not (1900 <= n <= 2099):
            return None, n, plain[:m.start()]
    m = EP_WORD.search(plain)
    if m:
        return None, int(m.group(1)), plain[:m.start()]
    return None


def ids_from_names(*names: str) -> dict[str, str]:
    out = {}
    for n in names:
        for k, rx in ID_PATTERNS.items():
            m = rx.search(n)
            if m and k not in out:
                out[k] = m.group(1)
    return out


def similar(a: str, b: str) -> float:
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", (x or "").lower()).strip()
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


# ---------------------------------------------------------------- NFO

def read_nfo(path: Path) -> tuple[ET.Element | None, str]:
    try:
        raw = path.read_bytes()[:2_000_000].decode("utf-8", "replace").lstrip("﻿")
    except OSError:
        return None, ""
    m = re.search(r"<(movie|tvshow|episodedetails)\b", raw)
    if not m:
        return None, raw  # URL-only NFO: caller still scans raw text for an IMDb id
    end = f"</{m.group(1)}>"
    j = raw.find(end, m.start())
    xml = raw[m.start(): j + len(end)] if j > 0 else raw[m.start():]
    try:
        return ET.fromstring(xml), raw
    except ET.ParseError:
        return None, raw


def _t(el: ET.Element, tag: str) -> str | None:
    x = el.find(tag)
    return x.text.strip() if x is not None and x.text and x.text.strip() else None


def _ts(el: ET.Element, tag: str) -> list[str]:
    return [x.text.strip() for x in el.findall(tag) if x.text and x.text.strip()]


def nfo_fields(root: ET.Element | None, raw: str) -> dict:
    d: dict = {}
    ids: dict[str, str] = {}
    if root is not None:
        d["title"] = _t(root, "title")
        d["show"] = _t(root, "showtitle")
        d["plot"] = _t(root, "plot") or _t(root, "outline")
        d["tagline"] = _t(root, "tagline")
        d["premiered"] = _t(root, "premiered") or _t(root, "aired")
        y = _t(root, "year") or (d["premiered"] or "")[:4]
        d["year"] = _num(y)
        rt = _t(root, "runtime")
        if rt and re.match(r"\d+", rt):
            d["runtime"] = int(re.match(r"\d+", rt).group())
        cert = _t(root, "mpaa")
        if cert:
            cert = re.sub(r"^rated\s+", "", cert, flags=re.I).split(":")[-1].strip()
            d["certification"] = cert or None
        genres = []
        for g in _ts(root, "genre"):
            genres += [x.strip() for x in re.split(r"\s*/\s*", g) if x.strip()]
        d["genres"] = list(dict.fromkeys(genres))[:4]
        d["studio"] = (_ts(root, "studio") or [None])[0]
        d["directors"] = _ts(root, "director")[:2]
        d["cast"] = [a.findtext("name").strip() for a in root.findall("actor") if (a.findtext("name") or "").strip()][:5]
        d["season"] = _num(_t(root, "season"))
        d["episode"] = _num(_t(root, "episode"))

        # <ratings><rating name="imdb" default="true"><value>8.1</value><votes>..</votes></rating></ratings>
        cands = root.findall("ratings/rating")
        cands.sort(key=lambda r: ((r.get("name") or "").lower() == "imdb", r.get("default") == "true"), reverse=True)
        for r in cands:
            try:
                val = float(r.findtext("value") or "")
            except ValueError:
                continue
            mx = float(r.get("max") or 10) or 10
            name = (r.get("name") or "").lower()
            d["rating"] = round(val * 10 / mx, 1)
            d["votes"] = _num(re.sub(r"\D", "", r.findtext("votes") or ""))
            d["rating_source"] = {"imdb": "IMDb", "themoviedb": "TMDB", "tmdb": "TMDB", "tvdb": "TVDB",
                                  "anidb": "AniDB", "trakt": "Trakt"}.get(name)
            break
        if "rating" not in d:
            try:
                d["rating"] = round(float(_t(root, "rating") or ""), 1)
            except ValueError:
                pass

        for u in root.findall("uniqueid"):
            if u.text and u.text.strip():
                ids[(u.get("type") or "").lower()] = u.text.strip()
        for tag, key in (("imdbid", "imdb"), ("imdb_id", "imdb"), ("tmdbid", "tmdb"), ("tvdbid", "tvdb")):
            if _t(root, tag):
                ids.setdefault(key, _t(root, tag))
        legacy = _t(root, "id")
        if legacy and legacy.startswith("tt"):
            ids.setdefault("imdb", legacy)
    if "imdb" not in ids:
        m = re.search(r"\btt\d{7,9}\b", raw)
        if m:
            ids["imdb"] = m.group(0)
    if "tmdb" not in ids:
        m = re.search(r"themoviedb\.org/(?:movie|tv)/(\d+)", raw)
        if m:
            ids["tmdb"] = m.group(1)
    d["ids"] = ids
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


# ---------------------------------------------------------------- HTTP

def _get(url: str, params: dict | None = None, headers: dict | None = None, timeout: float = 10) -> dict | None:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "jShare/1.0", "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise MetaError(f"{urllib.parse.urlsplit(url).netloc} returned HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise MetaError(f"{urllib.parse.urlsplit(url).netloc} unreachable: {e}")


def tmdb(path: str, **params) -> dict | None:
    key = config.TMDB_API_KEY
    headers = {}
    if key.startswith("eyJ"):  # v4 read access token
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    params.setdefault("language", config.TMDB_LANGUAGE)
    return _get(TMDB + path, params, headers)


def omdb(**params) -> dict | None:
    d = _get("https://www.omdbapi.com/", {**params, "apikey": config.OMDB_API_KEY})
    return d if d and d.get("Response") == "True" else None


def _fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "jShare/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(15_000_000)


def save_image(src: Path | str, dst: Path, box: tuple[int, int]) -> bool:
    """Copy a local or remote image, resized to fit `box`, as JPEG."""
    try:
        data = src.read_bytes() if isinstance(src, Path) else _fetch_bytes(src)
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail(box, Image.LANCZOS)
        im.save(dst, "JPEG", quality=88, optimize=True)
        return True
    except Exception as e:  # noqa: BLE001 - bad art should never fail a share
        log.warning("could not use image %s: %s", src, e)
        return False


# ---------------------------------------------------------------- online lookups

def parse_override(value: str) -> dict:
    """Accepts tt123, an IMDb URL, a TMDB URL, 'movie:123' or 'tv:123'."""
    v = (value or "").strip()
    out: dict = {}
    m = re.search(r"tt\d{7,9}", v)
    if m:
        out["imdb"] = m.group(0)
    m = re.search(r"themoviedb\.org/(movie|tv)/(\d+)(?:[^/]*/season/(\d+)/episode/(\d+))?", v)
    if m:
        out["tmdb_type"], out["tmdb"] = m.group(1), m.group(2)
        if m.group(3):
            out["season"], out["episode"] = int(m.group(3)), int(m.group(4))
    m = re.fullmatch(r"(movie|tv)[:/ ](\d+)", v, re.I)
    if m:
        out["tmdb_type"], out["tmdb"] = m.group(1).lower(), m.group(2)
    return out


def _tmdb_find(ext_id: str, source: str) -> dict:
    r = tmdb(f"/find/{ext_id}", external_source=source) or {}
    if r.get("movie_results"):
        return {"tmdb_type": "movie", "tmdb": str(r["movie_results"][0]["id"])}
    if r.get("tv_episode_results"):
        e = r["tv_episode_results"][0]
        return {"tmdb_type": "tv", "tmdb": str(e["show_id"]), "season": e.get("season_number"),
                "episode": e.get("episode_number")}
    if r.get("tv_results"):
        return {"tmdb_type": "tv", "tmdb": str(r["tv_results"][0]["id"])}
    return {}


def _tmdb_search(kind: str, title: str, year: int | None) -> str | None:
    if not title or CAMERA.search(title):
        return None
    path, ykey, tkey = ("/search/movie", "primary_release_year", "title") if kind == "movie" else \
                       ("/search/tv", "first_air_date_year", "name")
    for params in ([{"query": title, ykey: year}] if year else []) + [{"query": title}]:
        results = (tmdb(path, **{k: v for k, v in params.items() if v}) or {}).get("results") or []
        best = None
        for r in results[:8]:
            score = max(similar(title, r.get(tkey)), similar(title, r.get("original_" + tkey)))
            date = r.get("release_date" if kind == "movie" else "first_air_date") or ""
            if year and date[:4].isdigit() and abs(int(date[:4]) - year) <= 1:
                score += 0.15
            if best is None or score > best[0]:
                best = (score, r)
        if best and best[0] >= 0.72:
            return str(best[1]["id"])
    return None


def _map_absolute(seasons: list[dict], n: int) -> tuple[int, int] | None:
    for se in sorted((x for x in seasons if (x.get("season_number") or 0) > 0), key=lambda x: x["season_number"]):
        c = se.get("episode_count") or 0
        if n <= c:
            return se["season_number"], n
        n -= c
    return None


def _cert_movie(d: dict) -> str | None:
    for r in (d.get("release_dates") or {}).get("results", []):
        if r.get("iso_3166_1") == "US":
            for x in r.get("release_dates", []):
                if x.get("certification"):
                    return x["certification"]
    return None


def _cert_tv(d: dict) -> str | None:
    for r in (d.get("content_ratings") or {}).get("results", []):
        if r.get("iso_3166_1") == "US" and r.get("rating"):
            return r["rating"]
    return None


def tmdb_fill(m: dict, hint: dict) -> None:
    kind = "movie" if m["type"] == "movie" else "tv"
    tid = hint.get("tmdb") if hint.get("tmdb_type") in (None, kind) else None
    if not tid:
        for src, key in (("imdb_id", "imdb"), ("tvdb_id", "tvdb")):
            if hint.get(key):
                found = _tmdb_find(hint[key], src)
                if found.get("tmdb_type") == kind:
                    tid = found["tmdb"]
                    if found.get("episode") and (m.get("episode") is None or hint.get("override")):
                        m["season"], m["episode"] = found.get("season"), found["episode"]
                    break
    if not tid:
        tid = _tmdb_search(kind, hint.get("title"), hint.get("year"))
    if not tid:
        return
    m["tmdb_id"], m["tmdb_type"] = tid, kind
    m["sources"].append("tmdb")

    if kind == "movie":
        d = tmdb(f"/movie/{tid}", append_to_response="external_ids,credits,release_dates") or {}
        _set(m, "title", d.get("title"))
        _set(m, "year", _num((d.get("release_date") or "")[:4]))
        _set(m, "plot", d.get("overview"))
        _set(m, "tagline", d.get("tagline"))
        _set(m, "runtime", d.get("runtime"))
        _set(m, "certification", _cert_movie(d))
        _set(m, "studio", ((d.get("production_companies") or [{}])[0]).get("name"))
        _set(m, "directors", [c["name"] for c in (d.get("credits") or {}).get("crew", []) if c.get("job") == "Director"][:2])
        _set(m, "imdb_id", d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id"))
    else:
        d = tmdb(f"/tv/{tid}", append_to_response="external_ids,content_ratings,credits") or {}
        _set(m, "show", d.get("name"))
        _set(m, "show_year", _num((d.get("first_air_date") or "")[:4]))
        _set(m, "certification", _cert_tv(d))
        _set(m, "studio", ((d.get("networks") or [{}])[0]).get("name"))
        _set(m, "show_imdb_id", (d.get("external_ids") or {}).get("imdb_id"))
        _set(m, "show_plot", d.get("overview"))
        ep = m.get("episode")
        if ep is not None:
            season = m.get("season")
            e = tmdb(f"/tv/{tid}/season/{season if season is not None else 1}/episode/{ep}",
                     append_to_response="external_ids")
            if not e:
                mapped = _map_absolute(d.get("seasons") or [], ep)
                if mapped and mapped != (season, ep):
                    m["season"], m["episode"] = mapped
                    e = tmdb(f"/tv/{tid}/season/{mapped[0]}/episode/{mapped[1]}", append_to_response="external_ids")
            elif season is None:
                m["season"] = 1
            if e:
                _set(m, "title", e.get("name"))
                _set(m, "plot", e.get("overview"))
                _set(m, "premiered", e.get("air_date"))
                _set(m, "year", _num((e.get("air_date") or "")[:4]))
                _set(m, "runtime", e.get("runtime"))
                _set(m, "imdb_id", (e.get("external_ids") or {}).get("imdb_id"))
                _set(m, "directors", [c["name"] for c in e.get("crew", []) if c.get("job") == "Director"][:2])
                if e.get("still_path"):
                    hint.setdefault("still_url", TMDB_IMG + "w780" + e["still_path"])
                if e.get("vote_count", 0) >= 5:
                    hint.setdefault("tmdb_rating", (round(e["vote_average"], 1), e["vote_count"]))
    _set(m, "genres", [g["name"] for g in d.get("genres", [])][:4])
    _set(m, "cast", [c["name"] for c in (d.get("credits") or {}).get("cast", [])][:5])
    if d.get("poster_path"):
        hint.setdefault("poster_url", TMDB_IMG + "w500" + d["poster_path"])
    if d.get("backdrop_path"):
        hint.setdefault("backdrop_url", TMDB_IMG + "w1280" + d["backdrop_path"])
    if d.get("vote_count", 0) >= 5:
        hint.setdefault("tmdb_rating", (round(d["vote_average"], 1), d["vote_count"]))


def omdb_fill(m: dict, hint: dict) -> None:
    imdb = m.get("imdb_id") or hint.get("imdb") or m.get("show_imdb_id")
    o = None
    if imdb:
        o = omdb(i=imdb)
        if o and m["type"] == "episode" and o.get("Type") == "series" and not m.get("show_imdb_id"):
            m["show_imdb_id"] = imdb
    elif not config.TMDB_API_KEY and hint.get("title") and not CAMERA.search(hint["title"]):
        params = {"t": hint["title"], "type": "movie" if m["type"] == "movie" else "series"}
        if hint.get("year"):
            params["y"] = hint["year"]
        o = omdb(**params)
        if o and similar(hint["title"], o.get("Title")) < 0.72:
            o = None
    if not o:
        return
    m["sources"].append("omdb")
    na = lambda v: None if v in (None, "", "N/A") else v
    if o.get("Type") == "episode" or m["type"] == "movie":
        _set(m, "imdb_id", o.get("imdbID"))
    if na(o.get("imdbRating")):
        m["rating"], m["rating_source"] = float(o["imdbRating"]), "IMDb"
        m["votes"] = _num((o.get("imdbVotes") or "").replace(",", ""))
        if o.get("Type") == "series" and m["type"] == "episode":
            m["rating_scope"] = "series"
    if m["type"] == "movie" or o.get("Type") == "episode":
        _set(m, "title", na(o.get("Title")))
        _set(m, "plot", na(o.get("Plot")))
        _set(m, "year", _num((na(o.get("Year")) or "")[:4]))
    _set(m, "genres", [g.strip() for g in (na(o.get("Genre")) or "").split(",") if g.strip()][:4])
    _set(m, "certification", na(o.get("Rated")))
    rt = re.match(r"\d+", na(o.get("Runtime")) or "")
    _set(m, "runtime", int(rt.group()) if rt else None)
    _set(m, "directors", [x.strip() for x in (na(o.get("Director")) or "").split(",") if x.strip()][:2])
    _set(m, "cast", [x.strip() for x in (na(o.get("Actors")) or "").split(",") if x.strip()][:5])


# ---------------------------------------------------------------- resolve

def resolve_sync(src: Path, out: Path, override: str | None = None) -> dict:
    folder, stem = src.parent, src.stem
    idx = _index(folder)
    m: dict = {"sources": []}
    hint: dict = {}
    art: dict[str, Path | None] = {}
    # A manual match only means something if we can look it up online.
    ov = parse_override(override) if override and (config.TMDB_API_KEY or config.OMDB_API_KEY) else {}

    own = idx.get(f"{stem.lower()}.nfo")
    root, raw = read_nfo(own) if own else (None, "")
    ep = parse_episode(stem)
    season_dir = bool(SEASON_DIR.match(folder.name)) and not _is_library_root(folder.parent)
    show_dir = folder.parent if season_dir else folder
    sh_idx = _index(show_dir) if show_dir != folder else idx
    if _is_library_root(show_dir):
        sh_idx = {}

    if root is not None and root.tag in ("movie", "episodedetails"):
        m["type"] = "movie" if root.tag == "movie" else "episode"
    elif ov.get("tmdb_type"):
        m["type"] = "movie" if ov["tmdb_type"] == "movie" else "episode"
    else:
        m["type"] = "episode" if (ep or "tvshow.nfo" in sh_idx or season_dir) else "movie"
    if ov.get("tmdb_type") == "tv" and m["type"] == "movie":
        m["type"] = "episode"

    if m["type"] == "movie":
        own_folder = not _is_library_root(folder) and (_video_count(idx) <= 1 or "movie.nfo" in idx)
        if root is None and own_folder and "movie.nfo" in idx:
            root, raw = read_nfo(idx["movie.nfo"])
        if not ov:
            f = nfo_fields(root, raw) if (root is not None or raw) else {}
            if f:
                hint.update(f.pop("ids", {}))
                m.update(f)
                m["sources"].append("nfo")
            art["poster"] = _find_img(idx, [f"{stem}-poster", stem] + (["poster", "folder", "cover", "movie"] if own_folder else []))
            art["backdrop"] = _find_img(idx, [f"{stem}-fanart", f"{stem}-backdrop"] +
                                        (["fanart", "backdrop", "background", "art", "backdrop1"] if own_folder else []))
        title, year = clean_name(folder.name if own_folder else stem)
        if not title:
            title, year = clean_name(stem)
        hint.setdefault("title", m.get("title") or title)
        hint.setdefault("year", m.get("year") or year)
        if not ov:
            for k, v in ids_from_names(folder.name, src.name).items():
                hint.setdefault(k, v)
        guess = {"title": title, "year": year}
    else:
        if root is not None and not ov:
            f = nfo_fields(root, raw)
            ep_ids = f.pop("ids", {})
            if ep_ids.get("imdb"):
                m["imdb_id"] = ep_ids["imdb"]  # the episode's own IMDb id
            m.update(f)
            m["sources"].append("nfo")
        if ep:
            if m.get("season") is None:
                m["season"] = ep[0]
            if m.get("episode") is None:
                m["episode"] = ep[1]
        if m.get("season") is None and season_dir:
            sm = re.search(r"\d+", folder.name)
            m["season"] = int(sm.group()) if sm else 0
        show_nfo = sh_idx.get("tvshow.nfo") or idx.get("tvshow.nfo")
        if show_nfo and not ov:
            sroot, sraw = read_nfo(show_nfo)
            sf = nfo_fields(sroot, sraw)
            for k, v in sf.pop("ids", {}).items():
                hint.setdefault(k, v)
            _set(m, "show", sf.get("title"))
            _set(m, "show_year", sf.get("year"))
            _set(m, "show_plot", sf.get("plot"))
            for k in ("genres", "certification", "studio", "cast"):
                _set(m, k, sf.get(k))
            if "rating" in sf and not m.get("rating"):
                m["rating"], m["rating_source"], m["votes"] = sf["rating"], sf.get("rating_source"), sf.get("votes")
                m["rating_scope"] = "series"
            if hint.get("imdb"):
                m.setdefault("show_imdb_id", hint["imdb"])
            if "nfo" not in m["sources"]:
                m["sources"].append("nfo")
        show_title, show_year = clean_name(show_dir.name) if not _is_library_root(show_dir) else ("", None)
        if not show_title and ep:
            show_title, show_year = clean_name(ep[2])
        guess = {"show": show_title, "show_year": show_year}
        hint.setdefault("title", m.get("show") or show_title)
        hint.setdefault("year", m.get("show_year") or show_year)
        if not ov:
            for k, v in ids_from_names(show_dir.name if sh_idx else "", src.name).items():
                hint.setdefault(k, v)
            s = m.get("season")
            art["still"] = _find_img(idx, [f"{stem}-thumb", stem]) or _find_img(_index(folder / "metadata"), [stem])
            season_names = []
            if s is not None:
                season_names = [f"season{s:02d}-poster", f"season{s:02d}", f"season{s}-poster", f"season {s}"]
                if s == 0:
                    season_names = ["season-specials-poster", "season00-poster"] + season_names
            art["poster"] = (_find_img(idx, ["folder", "poster", "cover"]) if season_dir else None) \
                or _find_img(sh_idx, season_names) or _find_img(sh_idx, ["poster", "folder", "cover", "show"])
            art["backdrop"] = _find_img(sh_idx, ["fanart", "backdrop", "background", "art"])

    if ov:
        hint["override"] = True
    for k in ("imdb", "tmdb", "tmdb_type", "season", "episode"):
        if ov.get(k) is not None:
            if k in ("season", "episode"):
                m[k] = ov[k]
            else:
                hint[k] = ov[k]
    if ov.get("imdb"):
        if m["type"] == "movie":
            m["imdb_id"] = ov["imdb"]

    errors = []
    # Only go online when the local files left something out (or the user forced a match).
    need_online = bool(ov) or "nfo" not in m["sources"] or not art.get("poster") \
        or not (m.get("plot") or m.get("show_plot"))
    if config.TMDB_API_KEY and need_online:
        try:
            tmdb_fill(m, hint)
        except MetaError as e:
            errors.append(str(e))
    if config.OMDB_API_KEY and m.get("rating_source") != "IMDb":
        try:
            omdb_fill(m, hint)
        except MetaError as e:
            errors.append(str(e))
    for k, v in guess.items():  # filename/folder guesses only fill what nothing better provided
        _set(m, k, v)
    if m.get("rating") is None and hint.get("tmdb_rating"):
        m["rating"], m["votes"] = hint["tmdb_rating"]
        m["rating_source"] = "TMDB"
    if m.get("imdb_id") is None and m["type"] == "movie" and hint.get("imdb"):
        m["imdb_id"] = hint["imdb"]
    if m["type"] == "episode" and not m.get("show_imdb_id") and hint.get("imdb") and hint.get("imdb") != m.get("imdb_id"):
        m["show_imdb_id"] = hint["imdb"]

    out.mkdir(parents=True, exist_ok=True)
    for slot, box, url_key in (("poster", (600, 900), "poster_url"), ("backdrop", (1280, 1280), "backdrop_url"),
                               ("still", (1280, 1280), "still_url")):
        source = art.get(slot) or hint.get(url_key)
        if source and save_image(source, out / f"meta_{slot}.jpg", box):
            m[slot] = True
            if isinstance(source, Path) and "files" not in m["sources"]:
                m["sources"].append("files")
    if m["type"] == "episode" and not m.get("title") and m.get("episode") is not None:
        m["title"] = f"Episode {m['episode']}"
    if m.get("plot"):
        m["plot"] = re.sub(r"\s+", " ", m["plot"]).strip()[:1200]
    m["matched"] = bool(m["sources"])
    if errors:
        m["errors"] = errors
    return m


async def resolve(src: Path, out: Path, override: str | None = None) -> dict:
    return await asyncio.to_thread(resolve_sync, src, out, override)


# ---------------------------------------------------------------- display helpers

def fmt_runtime(minutes: int | None) -> str | None:
    if not minutes:
        return None
    h, mi = divmod(int(minutes), 60)
    return f"{h}h {mi}m" if h else f"{mi}m"


def episode_tag(m: dict) -> str | None:
    if m.get("episode") is None:
        return None
    return f"S{m['season']}·E{m['episode']}" if m.get("season") is not None else f"E{m['episode']}"


def display_title(m: dict) -> str:
    if m["type"] == "movie":
        return f"{m['title']} ({m['year']})" if m.get("year") and m.get("title") else (m.get("title") or "")
    parts = [m.get("show"), episode_tag(m), m.get("title") if not str(m.get("title", "")).startswith("Episode ") else None]
    return " · ".join(p for p in parts if p)


def rating_text(m: dict) -> str | None:
    if m.get("rating") is None:
        return None
    src = m.get("rating_source")
    s = f"★ {m['rating']:.1f}/10" + (f" {src}" if src else "")
    if m.get("rating_scope") == "series":
        s += " (series)"
    return s


def info_line(m: dict) -> str:
    """One line for Discord's author slot: rating, year, runtime, genres."""
    bits = [rating_text(m)]
    if m["type"] == "episode":
        bits.append(episode_tag(m))
    bits += [str(m["year"]) if m.get("year") else None, fmt_runtime(m.get("runtime")),
             m.get("certification"), ", ".join(m.get("genres") or [])[:60] or None]
    return " · ".join(b for b in bits if b)[:250]


def link_url(m: dict) -> str | None:
    imdb = m.get("imdb_id") or m.get("show_imdb_id")
    if imdb:
        return f"https://www.imdb.com/title/{imdb}/"
    if m.get("tmdb_id"):
        return f"https://www.themoviedb.org/{m['tmdb_type']}/{m['tmdb_id']}"
    return None
