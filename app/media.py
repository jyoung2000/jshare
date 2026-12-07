"""ffprobe/ffmpeg pipeline.

For each share it decides how to make a file every browser, Discord and iMessage can
play, then builds a poster frame and a short preview clip:

  direct    - already H.264/AAC MP4 within the quality limits: served straight off the NAS
  remux     - H.264 in another container (MKV etc.): streams copied into MP4, no re-encode
  transcode - anything else (HEVC, 10-bit, HDR, clips, burned-in subs): H.264/AAC MP4
  audio     - music/podcasts: cover art (or a waveform) + audio rendered as a still-image MP4,
              so Discord and iMessage get a playable embed too
  image     - served as-is, with a resized JPEG for the preview card
"""
import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

from . import card, config, db, metadata

log = logging.getLogger("jshare.media")

HDR_TRC = {"smpte2084", "arib-std-b67"}
BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
PREVIEW_MAX_BYTES = 8 * 1024 * 1024  # iMessage inline previews top out around 10 MB total

QUEUE: asyncio.Queue = asyncio.Queue()
RUNNING: dict[str, asyncio.subprocess.Process] = {}


class JobError(Exception):
    pass


# ---------------------------------------------------------------- paths

def cache_dir(token: str) -> Path:
    return config.CACHE_DIR / token


def source_path(share: dict) -> Path:
    return config.MEDIA_DIR / share["src_path"]


def served_path(share: dict) -> Path:
    if share["mode"] in ("direct", "image"):
        return source_path(share)
    return cache_dir(share["token"]) / "video.mp4"


def preview_path(share: dict) -> Path | None:
    if share["preview"] == "preview":
        return cache_dir(share["token"]) / "preview.mp4"
    if share["preview"] == "video":
        return served_path(share)
    return None


def thumb_path(share: dict) -> Path:
    return cache_dir(share["token"]) / "thumb.jpg"


def alive(token: str) -> bool:
    return db.get(token) is not None


# ---------------------------------------------------------------- probing

async def _run(args: list[str], timeout: float = 120) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise JobError(f"{args[0]} timed out")
    return proc.returncode, out, err


async def probe(path: Path) -> dict:
    rc, out, err = await _run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)], 60
    )
    if rc != 0:
        raise JobError("ffprobe could not read the file: " + err.decode(errors="replace").strip()[-300:])
    return json.loads(out or b"{}")


def streams(info: dict, ctype: str) -> list[dict]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == ctype]


def video_stream(info: dict) -> dict | None:
    for s in streams(info, "video"):
        if not s.get("disposition", {}).get("attached_pic"):
            return s
    return None


def attached_pic(info: dict) -> dict | None:
    for s in streams(info, "video"):
        if s.get("disposition", {}).get("attached_pic"):
            return s
    return None


def pick(candidates: list[dict], index: int | None) -> dict | None:
    if index is not None:
        for s in candidates:
            if s["index"] == index:
                return s
    for s in candidates:
        if s.get("disposition", {}).get("default"):
            return s
    return candidates[0] if candidates else None


def duration(info: dict, stream: dict | None = None) -> float:
    for v in (info.get("format", {}).get("duration"), (stream or {}).get("duration")):
        try:
            d = float(v)
            if d > 0:
                return d
        except (TypeError, ValueError):
            pass
    return 0.0


def display_dims(v: dict) -> tuple[int, int]:
    """Width/height as the viewer sees them (non-square pixels and phone rotation applied)."""
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    try:
        n, d = (int(x) for x in (v.get("sample_aspect_ratio") or "1:1").split(":"))
        if n > 0 and d > 0 and n != d:
            w = round(w * n / d)
    except ValueError:
        pass
    rot = 0
    try:
        rot = int(float(v.get("tags", {}).get("rotate", 0)))
    except ValueError:
        pass
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                rot = int(float(sd["rotation"]))
            except ValueError:
                pass
    if abs(rot) % 180 == 90:
        w, h = h, w
    return w, h


def fit(w: int, h: int, short_max: int | None) -> tuple[int, int]:
    """Scale so the short side is at most short_max, keeping even dimensions."""
    if short_max and min(w, h) > short_max:
        f = short_max / min(w, h)
        w, h = w * f, h * f
    return max(2, int(round(w / 2)) * 2), max(2, int(round(h / 2)) * 2)


def fit_long(w: int, h: int, long_max: int) -> tuple[int, int]:
    if max(w, h) > long_max:
        f = long_max / max(w, h)
        w, h = w * f, h * f
    return max(2, int(round(w / 2)) * 2), max(2, int(round(h / 2)) * 2)


async def image_dims(path: Path) -> tuple[int, int]:
    info = await probe(path)
    s = (info.get("streams") or [{}])[0]
    return int(s.get("width") or 0), int(s.get("height") or 0)


def _tail(log_path: Path, lines: int = 4) -> str:
    try:
        data = log_path.read_bytes()[-4000:].decode(errors="replace")
    except OSError:
        return ""
    keep = [l for l in data.splitlines() if l.strip() and not l.startswith("$ ")]
    return " | ".join(keep[-lines:])[-600:]


# ---------------------------------------------------------------- ffmpeg runner

async def ffmpeg(token: str, args: list[str], total: float, log_path: Path,
                 span: tuple[float, float] = (0.0, 1.0)) -> None:
    """Run ffmpeg, mapping its -progress output onto [span] of the share's progress bar."""
    lo, hi = span
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *args]
    with open(log_path, "ab") as lf:
        lf.write(("\n$ " + " ".join(cmd) + "\n").encode())
        lf.flush()
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=lf)
        RUNNING[token] = proc
        last = 0.0
        try:
            async for line in proc.stdout:
                if total > 0 and line.startswith(b"out_time_us="):
                    try:
                        t = int(line.split(b"=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    now = time.monotonic()
                    if now - last >= 1:
                        last = now
                        db.update(token, progress=round(lo + (hi - lo) * min(1.0, max(0.0, t / total)), 4))
            rc = await proc.wait()
        finally:
            RUNNING.pop(token, None)
    if rc != 0:
        raise JobError(f"ffmpeg failed ({rc}): {_tail(log_path)}")


# ---------------------------------------------------------------- video

def _clip(opts: dict, dur: float) -> tuple[float, float, bool]:
    start = max(0.0, float(opts.get("start") or 0))
    end = float(opts.get("end") or 0)
    if dur and end:
        end = min(end, dur)
    stop = end or dur
    if stop and start >= stop:
        raise JobError("Start time is after the end of the clip")
    return start, (stop - start) if stop else 0.0, bool(start or end)


def _transcode_args(src_in: Path, v: dict, a: dict | None, sub: dict | None, sub_rel: int | None,
                    start: float, out_dur: float, clip: bool, tw: int, th: int,
                    cap: int, crf: int, hw: str, dst: Path) -> list[str]:
    args: list[str] = []
    if start > 0:
        args += ["-ss", f"{start:.3f}"]
    if hw == "vaapi":
        args += ["-init_hw_device", f"vaapi=va:{config.VAAPI_DEVICE}", "-filter_hw_device", "va"]
    args += ["-i", str(src_in)]

    chain: list[str] = []
    if v.get("color_transfer") in HDR_TRC:  # HDR10 / HLG -> SDR so it doesn't look washed out
        chain += [
            f"zscale=w={tw}:h={th}:tin={v['color_transfer']}:min=bt2020nc:pin=bt2020:t=linear:npl=100",
            "format=gbrpf32le", "zscale=p=bt709", "tonemap=tonemap=hable:desat=0",
            "zscale=t=bt709:m=bt709:r=tv",
        ]
    else:
        chain.append(f"scale={tw}:{th}")
    chain.append("setsar=1")
    if sub is not None and sub.get("codec_name") not in BITMAP_SUBS:
        # src_in is a symlink with a filter-safe name; shift timestamps back for clips so subs line up
        burn = f"subtitles=filename={src_in}:si={sub_rel}"
        chain += [f"setpts=PTS+{start:.3f}/TB", burn, "setpts=PTS-STARTPTS"] if start > 0 else [burn]
    chain += ["format=nv12", "hwupload"] if hw == "vaapi" else ["format=yuv420p"]

    vin = f"[0:{v['index']}]"
    if sub is not None and sub.get("codec_name") in BITMAP_SUBS:  # PGS / DVD subs: overlay before scaling
        graph = f"{vin}[0:{sub['index']}]overlay[ov];[ov]{','.join(chain)}[v]"
    else:
        graph = f"{vin}{','.join(chain)}[v]"

    args += ["-filter_complex", graph, "-map", "[v]"]
    if a:
        args += ["-map", f"0:{a['index']}", "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    if clip and out_dur:
        args += ["-t", f"{out_dur:.3f}"]
    if hw == "vaapi":
        args += ["-c:v", "h264_vaapi", "-rc_mode", "VBR", "-b:v", str(int(cap * 0.7)), "-maxrate", str(cap)]
    else:
        args += ["-c:v", "libx264", "-preset", config.X264_PRESET, "-crf", str(crf),
                 "-maxrate", str(cap), "-bufsize", str(cap * 2), "-profile:v", "high"]
    args += ["-sn", "-dn", "-map_chapters", "-1", "-map_metadata", "-1",
             "-movflags", "+faststart", "-f", "mp4", str(dst)]
    return args


async def do_video(s: dict, info: dict, out: Path, logp: Path) -> dict:
    token, o = s["token"], s["options"]
    src = source_path(s)
    v = video_stream(info)
    if not v:
        raise JobError("No video stream found in this file")
    auds, subs = streams(info, "audio"), streams(info, "subtitle")
    a = pick(auds, o.get("audio_index"))
    sub = next((x for x in subs if x["index"] == o.get("sub_index")), None)
    dur = duration(info, v)
    start, out_dur, clip = _clip(o, dur)
    short_max, cap, crf = config.QUALITIES.get(o.get("quality"), config.QUALITIES[config.DEFAULT_QUALITY])
    dw, dh = display_dims(v)
    fmt = info.get("format", {})
    br = int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else 0

    copyable = (
        v.get("codec_name") == "h264"
        and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
        and v.get("color_transfer") not in HDR_TRC
        and (not short_max or min(dw, dh) <= short_max)
        and (br == 0 or br <= cap * 1.3)
        and not clip
        and sub is None
    )
    if copyable:
        is_mp4 = src.suffix.lower() in (".mp4", ".m4v", ".mov") and "mp4" in fmt.get("format_name", "")
        audio_ok = a is None or (a.get("codec_name") in ("aac", "mp3") and a is auds[0])
        if is_mp4 and audio_ok:
            return {"mode": "direct", "width": dw, "height": dh, "duration": dur, "size": src.stat().st_size}
        tmp, dst = out / "video.part.mp4", out / "video.mp4"
        args = ["-i", str(src), "-map", f"0:{v['index']}"]
        if a:
            args += ["-map", f"0:{a['index']}"]
        args += ["-c:v", "copy"]
        if a:
            args += ["-c:a", "copy"] if a.get("codec_name") in ("aac", "mp3") else ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        args += ["-sn", "-dn", "-map_chapters", "-1", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
        try:
            await ffmpeg(token, args, dur, logp, (0.0, 0.92))
            tmp.replace(dst)
            return {"mode": "remux", "duration": dur, "size": dst.stat().st_size}
        except JobError as e:
            if not alive(token):
                raise
            log.warning("remux failed for %s, transcoding instead: %s", token, e)

    tw, th = fit(dw, dh, short_max)
    src_in, sub_rel = src, None
    if sub is not None:
        sub_rel = subs.index(sub)
        if sub.get("codec_name") not in BITMAP_SUBS:
            link = out / f"src{src.suffix.lower()}"
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(src)
            src_in = link

    tmp, dst = out / "video.part.mp4", out / "video.mp4"
    encoders = ["vaapi", "none"] if config.HWACCEL == "vaapi" else ["none"]
    for i, hw in enumerate(encoders):
        try:
            args = _transcode_args(src_in, v, a, sub, sub_rel, start, out_dur, clip, tw, th, cap, crf, hw, tmp)
            await ffmpeg(token, args, out_dur, logp, (0.0, 0.92))
            break
        except JobError as e:
            if i == len(encoders) - 1 or not alive(token):
                raise
            log.warning("VAAPI encode failed for %s, falling back to libx264: %s", token, e)
    tmp.replace(dst)
    return {"mode": "transcode", "duration": out_dur, "size": dst.stat().st_size}


# ---------------------------------------------------------------- audio

async def do_audio(s: dict, info: dict, out: Path, logp: Path) -> dict:
    token, o = s["token"], s["options"]
    src = source_path(s)
    a = pick(streams(info, "audio"), o.get("audio_index"))
    if not a:
        raise JobError("No audio stream found in this file")
    start, out_dur, _ = _clip(o, duration(info, a))
    thumb = out / "thumb.jpg"

    pic = attached_pic(info)
    if pic:
        args = ["-i", str(src), "-map", f"0:{pic['index']}", "-frames:v", "1",
                "-vf", "scale=720:720:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-q:v", "3", str(thumb)]
    else:
        args = ["-t", "900", "-i", str(src), "-filter_complex",
                f"[0:{a['index']}]aformat=channel_layouts=mono,showwavespic=s=1280x720:colors={config.THEME_COLOR}",
                "-frames:v", "1", "-q:v", "3", str(thumb)]
    try:
        await ffmpeg(token, args, 0, logp)
    except JobError:
        # last resort: plain colour card
        await ffmpeg(token, ["-f", "lavfi", "-i", f"color=c={config.THEME_COLOR}:s=1280x720", "-frames:v", "1", str(thumb)], 0, logp)

    tmp, dst = out / "video.part.mp4", out / "video.mp4"
    args = ["-loop", "1", "-framerate", "2", "-i", str(thumb)]
    if start > 0:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(src), "-map", "0:v", "-map", f"1:{a['index']}",
             "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "26",
             "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
             "-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    if out_dur:
        args += ["-t", f"{out_dur:.3f}"]
    args += ["-shortest", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    await ffmpeg(token, args, out_dur, logp, (0.05, 0.92))
    tmp.replace(dst)
    return {"mode": "audio", "duration": out_dur, "size": dst.stat().st_size}


# ---------------------------------------------------------------- image

async def do_image(s: dict, info: dict, out: Path, logp: Path) -> dict:
    src = source_path(s)
    v = (streams(info, "video") or [None])[0]
    if not v:
        raise JobError("Could not read this image")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    tw, th = fit_long(w, h, 1600)
    await ffmpeg(s["token"], ["-i", str(src), "-frames:v", "1", "-vf", f"scale={tw}:{th}", "-q:v", "3",
                              str(out / "thumb.jpg")], 0, logp)
    return {"mode": "image", "width": w, "height": h, "size": src.stat().st_size, "preview": None}


# ---------------------------------------------------------------- poster + preview

async def make_thumb(token: str, served: Path, at: float, out: Path, logp: Path) -> None:
    await ffmpeg(token, ["-ss", f"{at:.3f}", "-i", str(served), "-frames:v", "1",
                         "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(out / "thumb.jpg")], 0, logp)


async def make_preview(token: str, kind: str, served: Path, size: int, out_dur: float,
                       w: int, h: int, at: float, out: Path, logp: Path) -> str | None:
    """Short, small clip for crawlers that need a <10 MB og:video (iMessage, etc.)."""
    if size <= PREVIEW_MAX_BYTES:
        return "video"
    dst = out / "preview.mp4"
    if kind == "audio":
        args = ["-i", str(served), "-t", "30", "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(dst)]
    else:
        secs = config.PREVIEW_SECONDS
        pw, ph = fit(w, h, 480)
        args = ["-ss", f"{at:.3f}", "-i", str(served), "-t", str(secs), "-map", "0:v:0", "-map", "0:a:0?",
                "-vf", f"scale={pw}:{ph},setsar=1,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-maxrate", "1200k", "-bufsize", "2400k",
                "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", "-f", "mp4", str(dst)]
    await ffmpeg(token, args, 0, logp)
    if dst.stat().st_size > PREVIEW_MAX_BYTES:
        dst.unlink()
        return None
    return "preview"


# ---------------------------------------------------------------- job

async def process(token: str) -> None:
    s = db.get(token)
    if not s:
        return
    out = cache_dir(token)
    out.mkdir(parents=True, exist_ok=True)
    logp = out / "ffmpeg.log"
    db.update(token, status="processing", progress=0, error=None)

    src = source_path(s)
    if not src.is_file():
        raise JobError("The source file is no longer on the NAS")
    info = await probe(src)
    kind = s["kind"]
    if kind == "video" and not video_stream(info) and streams(info, "audio"):
        kind = "audio"  # e.g. an .mp4 that only holds audio
        db.update(token, kind=kind)

    if kind == "image":
        r = await do_image(s, info, out, logp)
    elif kind == "audio":
        r = await do_audio(s, info, out, logp)
    else:
        r = await do_video(s, info, out, logp)
    if not alive(token):
        return

    if kind != "image":
        served = src if r["mode"] == "direct" else out / "video.mp4"
        if r["mode"] != "direct":
            vi = await probe(served)
            vs = video_stream(vi)
            if vs:
                r["width"], r["height"] = display_dims(vs)
            r["duration"] = duration(vi, vs) or r.get("duration")
        dur = r.get("duration") or 0
        at = min(dur * 0.15, 120) if dur > config.PREVIEW_SECONDS + 2 else 0
        if kind == "video":
            await make_thumb(token, served, at, out, logp)
        db.update(token, progress=0.96)
        try:
            r["preview"] = await make_preview(token, kind, served, r["size"], dur,
                                              r.get("width") or 0, r.get("height") or 0, at, out, logp)
        except JobError as e:
            log.warning("preview clip failed for %s: %s", token, e)
            r["preview"] = None

    if kind == "video" and s["options"].get("metadata", True) and alive(token):
        db.update(token, progress=0.98)
        r["meta"] = await attach_metadata(s, src, out, r)

    if not alive(token):
        return
    r["thumb_w"], r["thumb_h"] = await image_dims(out / "thumb.jpg")
    db.update(token, status="ready", progress=1, error=None, **r)
    log.info("share %s ready (%s)", token, r["mode"])


META_FILES = ("card.jpg", "meta_poster.jpg", "meta_backdrop.jpg", "meta_still.jpg")


async def attach_metadata(s: dict, src: Path, out: Path, r: dict) -> dict | None:
    """Look up movie/TV info and render the info card. Never fails the share."""
    token, opts = s["token"], s["options"]
    try:
        m = await metadata.resolve(src, out, opts.get("meta_id"))
    except Exception as e:  # noqa: BLE001
        log.warning("metadata lookup failed for %s: %s", token, e)
        return None
    m["at"] = int(time.time())  # cache-buster for the card URL after a re-match
    if m.get("matched") and config.INFO_CARD and opts.get("card", True):
        try:
            dims = await asyncio.to_thread(card.render, m, out, out / "thumb.jpg",
                                           r.get("width") or 0, r.get("height") or 0, config.THEME_COLOR)
            if dims:
                m["card"], m["card_w"], m["card_h"] = True, dims[0], dims[1]
        except Exception as e:  # noqa: BLE001
            log.warning("info card failed for %s: %s", token, e)
    if m.get("matched") and opts.get("auto_title"):
        t = metadata.display_title(m)
        if t:
            r["title"] = t[:200]
    return m


async def refresh_metadata(token: str, meta_id: str | None, enabled: bool = True) -> dict:
    """Redo only the movie/TV info for a ready share (no re-encode)."""
    s = db.get(token)
    opts = {**s["options"], "meta_id": (meta_id or "").strip() or None, "metadata": enabled}
    db.update(token, options=opts)
    s = db.get(token)
    out = cache_dir(token)
    for f in META_FILES:
        (out / f).unlink(missing_ok=True)
    r = {"width": s["width"], "height": s["height"]}
    m = await attach_metadata(s, source_path(s), out, r) if enabled else None
    db.update(token, meta=m, **({"title": r["title"]} if "title" in r else {}))
    return db.get(token)


async def worker(n: int) -> None:
    while True:
        token = await QUEUE.get()
        try:
            await process(token)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - surface any failure on the share card
            log.exception("job %s failed", token)
            if alive(token):
                db.update(token, status="error", error=str(e)[:800])
        finally:
            QUEUE.task_done()


def purge(token: str) -> None:
    """Delete a share: DB row first (so the worker stops), then the process, then files."""
    db.delete(token)
    proc = RUNNING.get(token)
    if proc and proc.returncode is None:
        proc.kill()
    shutil.rmtree(cache_dir(token), ignore_errors=True)


async def janitor() -> None:
    while True:
        try:
            for t in db.expired_tokens():
                log.info("share %s expired", t)
                purge(t)
            known = {s["token"] for s in db.all_shares()}
            for d in config.CACHE_DIR.iterdir():
                if d.is_dir() and not d.name.startswith("_") and d.name not in known and d.name not in RUNNING:
                    shutil.rmtree(d, ignore_errors=True)
            previews = config.CACHE_DIR / "_preview"  # admin "match preview" scratch space
            if previews.is_dir():
                for d in previews.iterdir():
                    if time.time() - d.stat().st_mtime > 3600:
                        shutil.rmtree(d, ignore_errors=True)
        except Exception:  # noqa: BLE001
            log.exception("janitor pass failed")
        await asyncio.sleep(900)
