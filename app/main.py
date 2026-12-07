"""jShare: share NAS media as links that play inline in Discord, iMessage and browsers.

One process, two ports:
  PUBLIC_PORT  share pages + media files only. This is the one you expose to the internet.
  ADMIN_PORT   the admin UI and API (plus share pages for previewing). Keep it on the LAN.
"""
import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import re
import secrets
import socket
import time
from contextlib import asynccontextmanager
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import config, db, media, metadata
from .search import INDEX

log = logging.getLogger("jshare")
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=BASE / "templates")

BOT_RE = re.compile(
    r"bot|crawl|spider|facebookexternalhit|slack|whatsapp|telegram|discord|skype|preview|embed|"
    r"curl|wget|python-requests|httpx|go-http-client",
    re.I,
)
CHUNK = 512 * 1024
ARTWORK_RE = re.compile(
    r"^(poster|folder|cover|fanart|backdrop\d*|background|banner|clearlogo|clearart|logo|landscape|disc|discart|"
    r"thumb|art|show|movie|season\d*(-poster|-banner|-landscape|-fanart)?|season-specials-poster)$"
    r"|-(poster|fanart|backdrop|thumb|banner|landscape|clearlogo|clearart|disc|discart|logo)$",
    re.I,
)


# ---------------------------------------------------------------- helpers

def fmt_dur(sec: float | None) -> str:
    sec = int(round(sec or 0))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(n: int | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def urls(s: dict) -> dict:
    b, t = config.PUBLIC_BASE_URL, s["token"]
    ext = Path(s["src_path"]).suffix.lower()
    return {
        "page": f"{b}/s/{t}",
        "embed": f"{b}/e/{t}",
        "video": f"{b}/v/{t}.mp4",
        "preview": f"{b}/p/{t}.mp4",
        "thumb": f"{b}/t/{t}.jpg",
        "card": f"{b}/c/{t}.jpg?v={(s.get('meta') or {}).get('at', 0)}",
        "oembed": f"{b}/oembed/{t}.json",
        "image": f"{b}/i/{t}{ext}",
        "download": f"{b}/d/{t}",
    }


def describe(s: dict) -> str:
    if s["kind"] == "image":
        return f"Image · {s['width']}×{s['height']}"
    bits = [("♪ " if s["kind"] == "audio" else "▶ ") + fmt_dur(s["duration"])]
    if s["kind"] == "video" and s["height"]:
        bits.append(f"{min(s['width'], s['height'])}p")
    return " · ".join(bits)


def file_response(request: Request, path: Path, media_type: str, download_name: str | None = None) -> Response:
    """Static file with HTTP Range support (needed for seeking and for Discord/iOS players)."""
    try:
        st = path.stat()
    except OSError:
        raise HTTPException(404)
    size = st.st_size
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
        "Last-Modified": formatdate(st.st_mtime, usegmt=True),
        "ETag": f'"{int(st.st_mtime)}-{size}"',
    }
    if download_name:
        ascii_name = download_name.encode("ascii", "ignore").decode() or "download"
        headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(download_name)}'
        )
    start, end, status = 0, size - 1, 200
    rng = request.headers.get("range")
    if rng and size > 0:
        m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*(?:,.*)?", rng)
        if not m or (not m.group(1) and not m.group(2)):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        if not m.group(1):
            start = max(0, size - int(m.group(2)))
        else:
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = max(0, end - start + 1)
    headers["Content-Length"] = str(length)
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=media_type)

    def body():
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    return StreamingResponse(body(), status_code=status, headers=headers, media_type=media_type)


def message(request: Request, title: str, text: str, code: int = 404) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "message.html", {"site": config.SITE_NAME, "title": title, "text": text}, status_code=code
    )


def ready_share(token: str, kinds: tuple[str, ...]) -> dict:
    s = db.get_live(token)
    if not s or s["status"] != "ready" or s["kind"] not in kinds:
        raise HTTPException(404)
    return s


# ---------------------------------------------------------------- public routes

pub = APIRouter()


@pub.get("/s/{token}", response_class=HTMLResponse)
def share_page(request: Request, token: str):
    s = db.get_live(token)
    if not s:
        return message(request, "Link not found", "This share has expired or was removed.")
    ua = request.headers.get("user-agent", "")
    ready = s["status"] == "ready"
    if ready and not BOT_RE.search(ua):
        db.add_view(token)

    u = urls(s)
    ctx = {
        "site": config.SITE_NAME, "theme": config.THEME_COLOR, "s": s, "u": u, "ready": ready,
        "desc": describe(s) if ready else "Processing…", "pct": int((s["progress"] or 0) * 100),
        "download": bool(s["options"].get("allow_download")),
        "og_video": None, "vw": s["width"], "vh": s["height"],
        "og_image": u["thumb"], "og_w": s["thumb_w"], "og_h": s["thumb_h"], "og_image_type": "image/jpeg",
    }
    if ready and s["kind"] in ("video", "audio"):
        full = any(b in ua.lower() for b in config.FULL_VIDEO_BOTS)
        if full or s["preview"] in (None, "video"):
            ctx["og_video"] = u["video"]
        else:
            ctx["og_video"] = u["preview"]
            if s["kind"] == "video":
                ctx["vw"], ctx["vh"] = media.fit(s["width"], s["height"], 480)
    elif ready and s["kind"] == "image":
        ext = Path(s["src_path"]).suffix.lower()
        if ext in config.BROWSER_IMAGE_EXT and (s["size"] or 0) <= 8 * 1024 * 1024:
            ctx.update(og_image=u["image"], og_w=s["width"], og_h=s["height"],
                       og_image_type=mimetypes.guess_type("x" + ext)[0] or "image/jpeg")
        ctx["inline_image"] = f"/i/{token}{ext}" if ext in config.BROWSER_IMAGE_EXT else f"/t/{token}.jpg"

    meta = s.get("meta") if ready else None
    if meta and meta.get("matched"):
        plot = meta.get("plot") or meta.get("show_plot")
        ctx.update(
            meta=meta, info_line=metadata.info_line(meta), link_url=metadata.link_url(meta),
            rating=metadata.rating_text(meta), runtime=metadata.fmt_runtime(meta.get("runtime")),
            ep_tag=metadata.episode_tag(meta),
        )
        if plot:
            ctx["desc"] = plot if len(plot) <= 300 else plot[:297].rsplit(" ", 1)[0] + "…"
        if meta.get("card"):
            ctx.update(og_image=u["card"], og_w=meta["card_w"], og_h=meta["card_h"], og_image_type="image/jpeg")

    resp = templates.TemplateResponse(request, "share.html", ctx)
    resp.headers["Vary"] = "User-Agent"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@pub.get("/e/{token}", response_class=HTMLResponse)
def embed_page(request: Request, token: str):
    s = ready_share(token, ("video", "audio"))
    return templates.TemplateResponse(request, "embed.html", {"s": s, "site": config.SITE_NAME})


@pub.api_route("/v/{token}.mp4", methods=["GET", "HEAD"])
def video_file(request: Request, token: str):
    s = ready_share(token, ("video", "audio"))
    return file_response(request, media.served_path(s), "video/mp4")


@pub.api_route("/p/{token}.mp4", methods=["GET", "HEAD"])
def preview_file(request: Request, token: str):
    s = ready_share(token, ("video", "audio"))
    p = media.preview_path(s) or media.served_path(s)
    return file_response(request, p, "video/mp4")


@pub.api_route("/t/{token}.jpg", methods=["GET", "HEAD"])
def thumb_file(request: Request, token: str):
    s = db.get_live(token)
    if not s:
        raise HTTPException(404)
    return file_response(request, media.thumb_path(s), "image/jpeg")


@pub.api_route("/c/{token}.jpg", methods=["GET", "HEAD"])
def card_file(request: Request, token: str):
    if not db.get_live(token):
        raise HTTPException(404)
    return file_response(request, media.cache_dir(token) / "card.jpg", "image/jpeg")


@pub.api_route("/m/{token}/{name}.jpg", methods=["GET", "HEAD"])
def meta_image(request: Request, token: str, name: str):
    if name not in ("poster", "backdrop", "still") or not db.get_live(token):
        raise HTTPException(404)
    return file_response(request, media.cache_dir(token) / f"meta_{name}.jpg", "image/jpeg")


@pub.get("/oembed/{token}.json")
def oembed(token: str):
    """Discord reads oEmbed for the author line: we put the rating/year/genres there, linked to IMDb."""
    s = db.get_live(token)
    m = (s or {}).get("meta") or {}
    if not m.get("matched"):
        raise HTTPException(404)
    data = {"version": "1.0", "type": "link", "title": s["title"], "provider_name": config.SITE_NAME}
    line, url = metadata.info_line(m), metadata.link_url(m)
    if line:
        data["author_name"] = line
    if url:
        data["author_url"] = url
    return data


@pub.api_route("/i/{token}.{ext}", methods=["GET", "HEAD"])
def image_file(request: Request, token: str, ext: str):
    s = ready_share(token, ("image",))
    p = media.source_path(s)
    return file_response(request, p, mimetypes.guess_type(p.name)[0] or "application/octet-stream")


@pub.api_route("/d/{token}", methods=["GET", "HEAD"])
def download_file(request: Request, token: str):
    s = ready_share(token, ("video", "audio", "image"))
    if not s["options"].get("allow_download"):
        raise HTTPException(404)
    p = media.source_path(s)
    return file_response(request, p, mimetypes.guess_type(p.name)[0] or "application/octet-stream", p.name)


@pub.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- admin auth

COOKIE = "jshare_admin"
SESSION_DAYS = 30


def _sig(ts: str) -> str:
    key = (config.SECRET_KEY + config.ADMIN_PASSWORD).encode()
    return hmac.new(key, f"admin:{ts}".encode(), hashlib.sha256).hexdigest()


def is_authed(request: Request) -> bool:
    if not config.ADMIN_PASSWORD:
        return False
    ts, _, sig = request.cookies.get(COOKIE, "").partition(".")
    if not ts.isdigit() or not hmac.compare_digest(sig, _sig(ts)):
        return False
    return time.time() - int(ts) < SESSION_DAYS * 86400


def require_admin(request: Request) -> None:
    if not is_authed(request):
        raise HTTPException(401, "Not logged in")


def safe_media_path(rel: str) -> Path:
    p = (config.MEDIA_DIR / (rel or "").lstrip("/")).resolve()
    if p != config.MEDIA_DIR and config.MEDIA_DIR not in p.parents:
        raise HTTPException(400, "Path is outside the media folder")
    return p


def rel_media(p: Path | str) -> str:
    r = os.path.relpath(p, config.MEDIA_DIR)
    return "" if r == "." else r.replace(os.sep, "/")


def natural(name: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name.lower())]


def pretty_title(p: Path) -> str:
    stem = p.stem
    if " " not in stem:
        stem = re.sub(r"[._]+", " ", stem)
    return stem.strip()[:200] or p.name


def parse_ts(v: str | float | None) -> float:
    if v is None or str(v).strip() == "":
        return 0.0
    try:
        parts = [float(x) for x in str(v).strip().split(":")]
    except ValueError:
        raise HTTPException(400, f"Bad time '{v}' - use seconds or h:mm:ss")
    total = 0.0
    for x in parts:
        total = total * 60 + x
    return max(0.0, total)


def meta_summary(m: dict | None, poster_url: str | None = None) -> dict | None:
    if not m:
        return None
    plot = m.get("plot") or m.get("show_plot") or ""
    return {
        "matched": bool(m.get("matched")), "type": m.get("type"),
        "title": metadata.display_title(m) if m.get("matched") else None,
        "line": metadata.info_line(m) if m.get("matched") else None,
        "plot": plot[:280], "sources": m.get("sources", []), "errors": m.get("errors"),
        "link": metadata.link_url(m), "card": bool(m.get("card")),
        "poster": poster_url if m.get("poster") else None,
    }


def share_json(s: dict) -> dict:
    expired = bool(s["expires_at"] and s["expires_at"] < time.time())
    m, t = s.get("meta") or {}, s["token"]
    thumb = None
    if s["status"] == "ready":
        thumb = f"/c/{t}.jpg?v={m.get('at', 0)}" if m.get("card") else f"/t/{t}.jpg"
    return {
        **{k: s[k] for k in ("token", "kind", "title", "status", "progress", "error", "mode", "width", "height",
                             "duration", "size", "views", "created_at", "expires_at", "src_path", "options")},
        "url": urls(s)["page"],
        "thumb": thumb,
        "expired": expired,
        "meta": meta_summary(m, f"/m/{t}/poster.jpg") if m else None,
    }


# ---------------------------------------------------------------- admin routes

adm = APIRouter()


@adm.get("/", response_class=HTMLResponse)
def admin_home(request: Request):
    if not is_authed(request):
        return RedirectResponse("/login", 303)
    cfg = {
        "site": config.SITE_NAME, "public_base": config.PUBLIC_BASE_URL,
        "qualities": list(config.QUALITIES), "default_quality": config.DEFAULT_QUALITY,
        "default_expiry": config.DEFAULT_EXPIRY_HOURS, "hwaccel": config.HWACCEL,
    }
    return templates.TemplateResponse(request, "admin.html", {"site": config.SITE_NAME, "cfg": cfg,
                                                              "theme": config.THEME_COLOR})


@adm.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    err = None if config.ADMIN_PASSWORD else "ADMIN_PASSWORD is not set on the container."
    return templates.TemplateResponse(request, "login.html", {"site": config.SITE_NAME, "error": err,
                                                              "theme": config.THEME_COLOR})


@adm.post("/login")
async def login(request: Request):
    form = await request.form()
    pw = str(form.get("password", ""))
    if config.ADMIN_PASSWORD and hmac.compare_digest(pw.encode(), config.ADMIN_PASSWORD.encode()):
        resp = RedirectResponse("/", 303)
        ts = str(int(time.time()))
        resp.set_cookie(COOKIE, f"{ts}.{_sig(ts)}", max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax")
        return resp
    await asyncio.sleep(1)
    return templates.TemplateResponse(request, "login.html", {"site": config.SITE_NAME, "error": "Wrong password.",
                                                              "theme": config.THEME_COLOR}, status_code=401)


@adm.post("/logout")
def logout():
    resp = RedirectResponse("/login", 303)
    resp.delete_cookie(COOKIE)
    return resp


@adm.get("/api/browse", dependencies=[Depends(require_admin)])
def api_browse(path: str = ""):
    p = safe_media_path(path)
    if not p.is_dir():
        raise HTTPException(404, "Folder not found")
    dirs, files = [], []
    with os.scandir(p) as it:
        for e in it:
            if e.name.startswith((".", "@")):
                continue
            try:
                if e.is_dir():
                    dirs.append({"name": e.name, "path": rel_media(e.path)})
                elif e.is_file():
                    kind = config.kind_of(Path(e.name))
                    if kind == "image" and ARTWORK_RE.search(Path(e.name).stem):
                        continue  # Jellyfin/Kodi/Plex artwork, not something you'd share
                    if kind:
                        st = e.stat()
                        files.append({"name": e.name, "path": rel_media(e.path), "kind": kind,
                                      "size": st.st_size, "mtime": st.st_mtime})
            except OSError:
                continue
    dirs.sort(key=lambda d: natural(d["name"]))
    files.sort(key=lambda f: natural(f["name"]))
    here = rel_media(p)
    parent = None if p == config.MEDIA_DIR else rel_media(p.parent)
    return {"path": here, "parent": parent, "dirs": dirs, "files": files}


@adm.get("/api/search", dependencies=[Depends(require_admin)])
def api_search(q: str = "", limit: int = 100, kinds: str = ""):
    ks = {k for k in kinds.split(",") if k in ("video", "audio", "image")} or None
    return INDEX.search(q[:200], max(1, min(limit, 500)), ks)


@adm.post("/api/search/reindex", dependencies=[Depends(require_admin)])
def api_reindex():
    return {"started": INDEX.rebuild_async(), "indexing": True}


@adm.get("/api/probe", dependencies=[Depends(require_admin)])
async def api_probe(path: str):
    p = safe_media_path(path)
    kind = config.kind_of(p)
    if not p.is_file() or not kind:
        raise HTTPException(404, "Not a media file")
    try:
        info = await media.probe(p)
    except media.JobError as e:
        raise HTTPException(422, str(e))
    v = media.video_stream(info)
    if kind == "video" and not v:
        kind = "audio"
    w, h = media.display_dims(v) if v else (0, 0)

    def tag(s, k):
        return (s.get("tags") or {}).get(k) or (s.get("tags") or {}).get(k.upper())

    return {
        "kind": kind, "size": p.stat().st_size, "duration": media.duration(info, v),
        "width": w, "height": h,
        "vcodec": v.get("codec_name") if v else None,
        "hdr": bool(v and v.get("color_transfer") in media.HDR_TRC),
        "audio": [{"index": s["index"], "codec": s.get("codec_name"), "channels": s.get("channels"),
                   "lang": tag(s, "language"), "title": tag(s, "title"),
                   "default": bool(s.get("disposition", {}).get("default"))}
                  for s in media.streams(info, "audio")],
        "subs": [{"index": s["index"], "codec": s.get("codec_name"), "lang": tag(s, "language"),
                  "title": tag(s, "title"), "bitmap": s.get("codec_name") in media.BITMAP_SUBS,
                  "forced": bool(s.get("disposition", {}).get("forced")),
                  "default": bool(s.get("disposition", {}).get("default"))}
                 for s in media.streams(info, "subtitle")],
    }


class ShareIn(BaseModel):
    path: str
    title: str | None = None
    quality: str | None = None
    expires_hours: float | None = None  # None = default, 0 = never
    start: str | None = None
    end: str | None = None
    audio_index: int | None = None
    sub_index: int | None = None
    allow_download: bool = False
    metadata: bool = True          # look up movie/TV/anime info
    meta_id: str | None = None     # manual match: IMDb/TMDB id or link
    card: bool = True              # use the info card as the embed image
    reuse: bool = False            # return an existing permanent share of the same file + options


class MetaIn(BaseModel):
    meta_id: str | None = None
    enabled: bool = True


class SharePatch(BaseModel):
    title: str | None = None
    expires_hours: float | None = None


def _expiry(hours: float | None) -> float | None:
    hrs = config.DEFAULT_EXPIRY_HOURS if hours is None else hours
    return time.time() + hrs * 3600 if hrs and hrs > 0 else None


@adm.get("/api/shares", dependencies=[Depends(require_admin)])
def api_shares():
    return [share_json(s) for s in db.all_shares()]


@adm.post("/api/shares", dependencies=[Depends(require_admin)])
async def api_create(body: ShareIn):
    p = safe_media_path(body.path)
    kind = config.kind_of(p)
    if not p.is_file() or not kind:
        raise HTTPException(404, "Not a media file")
    start, end = parse_ts(body.start), parse_ts(body.end)
    if end and start >= end:
        raise HTTPException(400, "End time must be after start time")
    opts = {
        "quality": body.quality if body.quality in config.QUALITIES else config.DEFAULT_QUALITY,
        "start": start, "end": end, "audio_index": body.audio_index, "sub_index": body.sub_index,
        "allow_download": body.allow_download,
        "metadata": body.metadata and kind == "video", "meta_id": (body.meta_id or "").strip() or None,
        "card": body.card, "auto_title": not (body.title or "").strip(),
    }
    title = (body.title or "").strip()[:200] or pretty_title(p)
    expires_at = _expiry(body.expires_hours)
    if body.reuse and expires_at is None:
        same = ("quality", "start", "end", "audio_index", "sub_index")
        for old in db.all_shares():
            if (old["src_path"] == rel_media(p) and old["expires_at"] is None and old["status"] != "error"
                    and all(old["options"].get(k) == opts[k] for k in same)):
                return {**share_json(old), "reused": True}
    token = secrets.token_urlsafe(8)
    s = db.create(token, kind, rel_media(p), title, expires_at, opts)
    await media.QUEUE.put(token)
    return share_json(s)


@adm.patch("/api/shares/{token}", dependencies=[Depends(require_admin)])
def api_patch(token: str, body: SharePatch):
    if not db.get(token):
        raise HTTPException(404)
    fields = {}
    if body.title is not None and body.title.strip():
        fields["title"] = body.title.strip()[:200]
    if body.expires_hours is not None:
        fields["expires_at"] = _expiry(body.expires_hours)
    if fields:
        db.update(token, **fields)
    return share_json(db.get(token))


@adm.post("/api/shares/{token}/retry", dependencies=[Depends(require_admin)])
async def api_retry(token: str):
    s = db.get(token)
    if not s:
        raise HTTPException(404)
    if s["status"] in ("queued", "processing"):
        raise HTTPException(409, "Already processing")
    db.update(token, status="queued", progress=0, error=None)
    await media.QUEUE.put(token)
    return share_json(db.get(token))


@adm.post("/api/shares/{token}/meta", dependencies=[Depends(require_admin)])
async def api_share_meta(token: str, body: MetaIn):
    s = db.get(token)
    if not s:
        raise HTTPException(404)
    if s["status"] != "ready":
        raise HTTPException(409, "Wait until processing finishes")
    if s["kind"] != "video":
        raise HTTPException(400, "Movie/TV info only applies to videos")
    return share_json(await media.refresh_metadata(token, body.meta_id, body.enabled))


_META_PREVIEW: dict[str, tuple[float, dict]] = {}


@adm.get("/api/meta", dependencies=[Depends(require_admin)])
async def api_meta(path: str, id: str = ""):
    """What jShare would match for a file, shown in the composer before creating the share."""
    p = safe_media_path(path)
    if not p.is_file() or config.kind_of(p) != "video":
        raise HTTPException(404, "Not a video file")
    key = hashlib.sha1(f"{p}|{id}|{bool(config.TMDB_API_KEY)}|{bool(config.OMDB_API_KEY)}".encode()).hexdigest()[:20]
    out = config.CACHE_DIR / "_preview" / key
    hit = _META_PREVIEW.get(key)
    if hit and time.time() - hit[0] < 600 and out.is_dir():
        m = hit[1]
    else:
        m = await metadata.resolve(p, out, id.strip() or None)
        _META_PREVIEW[key] = (time.time(), m)
    res = meta_summary(m, f"/api/meta/img/{key}/poster")
    res["online"] = {"tmdb": bool(config.TMDB_API_KEY), "omdb": bool(config.OMDB_API_KEY)}
    return res


@adm.api_route("/api/meta/img/{key}/{name}", methods=["GET", "HEAD"], dependencies=[Depends(require_admin)])
def api_meta_img(request: Request, key: str, name: str):
    if not re.fullmatch(r"[0-9a-f]{20}", key) or name not in ("poster", "backdrop", "still"):
        raise HTTPException(404)
    return file_response(request, config.CACHE_DIR / "_preview" / key / f"meta_{name}.jpg", "image/jpeg")


@adm.delete("/api/shares/{token}", dependencies=[Depends(require_admin)])
def api_delete(token: str):
    media.purge(token)
    return Response(status_code=204)


# ---------------------------------------------------------------- apps

@asynccontextmanager
async def lifespan(_app: FastAPI):
    tasks = [asyncio.create_task(media.worker(i)) for i in range(config.MAX_JOBS)]
    tasks.append(asyncio.create_task(media.janitor()))
    INDEX.start(ARTWORK_RE)
    for t in db.pending_tokens():  # resume work interrupted by a restart
        db.update(t, status="queued", progress=0)
        await media.QUEUE.put(t)
    yield
    for t in tasks:
        t.cancel()
    for p in list(media.RUNNING.values()):
        if p.returncode is None:
            p.kill()


def _make(lifespan_fn=None) -> FastAPI:
    a = FastAPI(lifespan=lifespan_fn, docs_url=None, redoc_url=None, openapi_url=None)
    a.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    return a


public_app = _make(lifespan)
public_app.include_router(pub)


@public_app.get("/", response_class=HTMLResponse)
def public_root(request: Request):
    return message(request, config.SITE_NAME, "Nothing to see here.")


admin_app = _make()
admin_app.include_router(adm)
admin_app.include_router(pub)


async def app(scope, receive, send):
    """Route by the local port the request arrived on."""
    if scope["type"] == "lifespan":
        return await public_app(scope, receive, send)
    port = (scope.get("server") or (None, None))[1]
    target = admin_app if port == config.ADMIN_PORT else public_app
    await target(scope, receive, send)


def _bind(port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.set_inheritable(True)
    return s


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.ADMIN_PASSWORD:
        log.warning("ADMIN_PASSWORD is not set - the admin UI will refuse all logins")
    if not config.PUBLIC_BASE_URL.startswith("https://"):
        log.warning("PUBLIC_BASE_URL is not https - Discord will not play videos inline")
    log.info("public share server on :%d, admin UI on :%d, media from %s, hwaccel=%s",
             config.PUBLIC_PORT, config.ADMIN_PORT, config.MEDIA_DIR, config.HWACCEL)
    cfg = uvicorn.Config(app, proxy_headers=True, forwarded_allow_ips="*", log_level="warning",
                         timeout_keep_alive=30)
    server = uvicorn.Server(cfg)
    asyncio.run(server.serve(sockets=[_bind(config.PUBLIC_PORT), _bind(config.ADMIN_PORT)]))


if __name__ == "__main__":
    main()
