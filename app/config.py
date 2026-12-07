"""Runtime configuration, all from environment variables."""
import os
import secrets
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


SITE_NAME = _env("SITE_NAME", "jShare")
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL", "http://localhost:8780").rstrip("/")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")
THEME_COLOR = _env("THEME_COLOR", "#7c5cff")

PUBLIC_PORT = _int("PUBLIC_PORT", 8780)
ADMIN_PORT = _int("ADMIN_PORT", 8781)

MEDIA_DIR = Path(_env("MEDIA_DIR", "/media")).resolve()
DATA_DIR = Path(_env("DATA_DIR", "/data"))
CACHE_DIR = Path(_env("CACHE_DIR", "/cache"))

# none | vaapi   (vaapi = Intel/AMD iGPU through /dev/dri)
HWACCEL = _env("HWACCEL", "none").lower()
VAAPI_DEVICE = _env("VAAPI_DEVICE", "/dev/dri/renderD128")
X264_PRESET = _env("X264_PRESET", "veryfast")
MAX_JOBS = max(1, _int("MAX_CONCURRENT_JOBS", 1))

DEFAULT_QUALITY = _env("DEFAULT_QUALITY", "1080")
DEFAULT_EXPIRY_HOURS = _int("DEFAULT_EXPIRY_HOURS", 168)  # 0 = never
PREVIEW_SECONDS = max(3, _int("PREVIEW_SECONDS", 8))
# Library search: how often the background index is rebuilt, and top-level (or relative)
# folders to leave out of search results, e.g. "backup,sync". Browsing still shows them.
SEARCH_REFRESH_MINUTES = _int("SEARCH_REFRESH_MINUTES", 60)
SEARCH_EXCLUDE = [x.strip().strip("/") for x in _env("SEARCH_EXCLUDE").split(",") if x.strip()]
# Crawlers whose user agent matches one of these get the full video in og:video.
# Everyone else (iMessage, Telegram, Slack, ...) gets the short preview clip,
# because iMessage only plays inline previews under ~10 MB.
FULL_VIDEO_BOTS = [b.strip().lower() for b in _env("FULL_VIDEO_BOTS", "discordbot").split(",") if b.strip()]

# Movie/TV/anime info. Local .nfo files and artwork are always used; these keys add online lookups.
TMDB_API_KEY = _env("TMDB_API_KEY")          # free: themoviedb.org/settings/api (v3 key or v4 read token)
OMDB_API_KEY = _env("OMDB_API_KEY")          # free: omdbapi.com/apikey.aspx (IMDb ratings)
TMDB_LANGUAGE = _env("TMDB_LANGUAGE", "en-US")
INFO_CARD = _env("INFO_CARD", "true").lower() not in ("0", "false", "no", "off")

DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _secret() -> str:
    env = _env("SECRET_KEY")
    if env:
        return env
    f = DATA_DIR / "secret.key"
    if f.exists():
        return f.read_text().strip()
    key = secrets.token_hex(32)
    f.write_text(key)
    return key


SECRET_KEY = _secret()

# quality -> (max short side in px or None, max bitrate bps, x264 crf)
QUALITIES = {
    "original": (None, 16_000_000, 20),
    "1080": (1080, 8_000_000, 22),
    "720": (720, 4_000_000, 23),
    "480": (480, 1_500_000, 24),
}
if DEFAULT_QUALITY not in QUALITIES:
    DEFAULT_QUALITY = "1080"

VIDEO_EXT = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".3gp", ".ogv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma", ".alac", ".aiff", ".aif"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".tif", ".tiff", ".heic"}
BROWSER_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp"}


def kind_of(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    return None
