# jShare

Share movies, shows, clips, music and photos from the NAS as a link. Paste the link in Discord and the video plays right there in the chat. Text it to an iPhone and it shows an autoplaying preview. Anyone who taps it gets a clean player page in their browser.

## How each app shows a link

| Where the link is pasted | What people see |
|---|---|
| **Discord** | An inline video player that plays the full share inside Discord |
| **iMessage** (iPhone/Mac) | An autoplaying, muted preview clip a few seconds long. Tapping it opens the full player page. Apple caps inline previews at about 10 MB, so iMessage gets the short clip and not the whole movie. |
| **Android / RCS / SMS, Slack, WhatsApp, etc.** | A preview card with the poster frame and title. Tapping opens the player page. |
| **Browser** | The player page: HTML5 video, seeking, and an optional download button |

Music gets the same treatment. The album art, or a generated waveform if there's no art, is turned into a still-image video with the audio, so Discord and iMessage can play songs inline too.

## What happens when you create a share

The container picks the cheapest way to make the file playable everywhere:

- **direct**: the file is already H.264/AAC MP4 within your quality limit, so it streams straight off the NAS with no copy.
- **remux**: H.264 in an MKV or similar is copied into MP4 without re-encoding (takes seconds).
- **transcode**: HEVC, 10-bit, AV1, HDR, high bitrates, clips and burned-in subtitles get encoded to H.264/AAC. HDR is tone-mapped to SDR so it doesn't look washed out. With `HWACCEL=vaapi` this runs on the Intel iGPU and falls back to the CPU automatically if that fails.

Every share also gets a poster JPEG and a short preview MP4. A share link only goes live once processing has finished, and the admin UI won't let you copy it before then. That matters because Discord caches a link's preview for about 30 minutes.

Admin UI features: a folder browser for the NAS, clip start/end times (share a single scene), an audio track picker (for dual-audio anime), burned-in subtitles (both text ASS/SRT and image PGS/DVD), quality presets, an expiry time, an optional original-file download, view counts, and delete or retry.

**Search and permanent links.** The search box at the top of the admin UI searches the whole library (file and folder names, every word must match, e.g. `breaking bad s01e01`). The index is built in the background at startup and refreshed every `SEARCH_REFRESH_MINUTES`; use *rescan* after adding files. Next to each video in the results, **▶** opens it in a new tab and **🔗** copies a link. Both make a **permanent** link that never expires, and asking again for the same file (same quality/clip/tracks) returns the same link instead of making a new copy. The composer has the same two buttons, which use whatever quality, tracks and clip you picked. A permanent link stays until you delete it in the Shares list; transcoded copies stay in `/cache` for as long as the link exists.

## Movie, TV and anime info

Video shares can carry the poster, title, IMDb rating, plot and more:

- **Discord**: the preview frame becomes a **poster card** (poster, title, year, runtime, rating, genres, plot over the backdrop) until someone presses play. A line above the title shows `★ 8.7/10 IMDb · 1999 · 2h 16m · R · Action` and links to the IMDb page. Discord only shows that line through oEmbed, so jShare serves an oEmbed file for each share.
- **Android / RCS / Slack / WhatsApp**: the poster card is the big preview image, with the plot as the description.
- **iMessage**: the matched title, such as `Breaking Bad · S1·E3 · ...And the Bag's in the River`.
- **Share page**: the poster, show/season/episode, a rating linked to IMDb, plot, director, cast, and a blurred backdrop.

Where the info comes from, in order (later sources only fill gaps):

1. **Files next to your media** (always on, no keys). These are what Jellyfin, Kodi, tinyMediaManager, Radarr and Sonarr write:
   - Movies: `<file>.nfo` or `movie.nfo`, plus `poster.jpg`/`folder.jpg`/`<file>-poster.jpg` and `fanart.jpg`/`backdrop.jpg`
   - TV and anime: `tvshow.nfo` in the show folder, `<episode>.nfo`, `<episode>-thumb.jpg`, `Season 01/folder.jpg` or `season01-poster.jpg`, the show's `poster.jpg`/`fanart.jpg`
   - Kodi's newer `<ratings>` block is read, and an IMDb rating is preferred over the others.
   - In Jellyfin these files exist only if you turn on, per library, **Metadata savers → Nfo** and **Save artwork into media folders**, then refresh metadata. Otherwise Jellyfin keeps everything in its own database.
2. **IDs in folder or file names**: `Movie (1999) [imdbid-tt0133093]`, `{tmdb-603}`, `[tmdbid-209867]`, `[tvdbid-81189]`. These give an exact match with no guessing.
3. **TMDB** (set `TMDB_API_KEY`, free for personal use): looks up by ID, otherwise searches by the cleaned-up title and year from the filename, and checks that the title matches closely. It also fetches episode titles, plots and stills, and maps absolute anime numbering (`[SubsPlease] Show - 30`) onto TMDB seasons. TMDB only asks for attribution, and the share page credits it whenever its data is used.
4. **OMDb** (set `OMDB_API_KEY`, free key with 1,000 lookups a day): the actual **IMDb rating** and vote count. IMDb has no public API, so OMDb is how jShare gets IMDb numbers when the .nfo doesn't have them.

When you pick a video in the admin UI, the composer shows the match first. If it's wrong, paste an IMDb or TMDB link (an episode link works too) and press **Look up**. You can also turn the info or the poster card off for that share. Shares you've already made have a **Match** button that redoes only the info, without re-encoding. Files that look like phone or camera clips (`IMG_1234`, `PXL_…`, dated names) are never searched online.

## Install on Unraid

Every push to `main` builds the image with GitHub Actions and publishes it as `ghcr.io/jyoung2000/jshare:latest`, so Unraid just pulls it.

**Option A: Unraid template (recommended)**

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-jshare.xml \
  https://raw.githubusercontent.com/jyoung2000/jshare/main/unraid/jshare.xml
```

Then go to **Docker → Add Container → Template: jshare**, set the admin password, the public base URL and your media path, and click **Apply**. To update, use **Check for Updates** on the Docker tab once Actions has built a new image.

**Option B: Docker Compose** (Compose Manager plugin, or `docker compose` on the command line)

```bash
git clone https://github.com/jyoung2000/jshare /mnt/user/appdata/jshare/src && cd /mnt/user/appdata/jshare/src
cp .env.example .env && nano .env      # set PUBLIC_BASE_URL and ADMIN_PASSWORD
nano docker-compose.yml                # check the /media path
docker compose up -d
```

To build from source instead of pulling, uncomment `build: .` in `docker-compose.yml` and run `docker compose up -d --build`.

- Admin UI: `http://<unraid-ip>:8781` (LAN only)
- Public links: `https://<your public host>/s/<token>`

## Putting the public port online

Discord and Apple fetch the link from their own servers, so **port 8780 has to be reachable from the internet over HTTPS**. Expose only 8780. Port 8781 (admin) should stay on the LAN.

**Option A: Cloudflare Tunnel** (you already run Zero Trust tunnels)
In your tunnel, add the public hostname `share.yourdomain.com` with service `http://<unraid-ip>:8780`, then set `PUBLIC_BASE_URL=https://share.yourdomain.com`.
Also add a Cache Rule that **bypasses cache** for that hostname, because Cloudflare caches `.mp4` by default.
Heads-up: Cloudflare's terms limit serving video through its regular CDN/tunnel on non-Stream plans. Occasional personal shares are a grey area, and heavy use could get flagged.

**Option B: Tailscale Funnel** (avoids Cloudflare's video terms)
On a tailnet machine that can reach the container (for example the Unraid Tailscale plugin), run `tailscale funnel --bg 8780`. Then set `PUBLIC_BASE_URL=https://<machine>.tailf5264c.ts.net`. Funnel has to be enabled for the tailnet in the Tailscale admin console first.

**Option C: Reverse proxy** (Nginx Proxy Manager, Caddy, SWAG) with port 443 forwarded on the Deco.

## Settings (`.env`)

| Variable | Default | What it does |
|---|---|---|
| `PUBLIC_BASE_URL` | `http://localhost:8780` | Public HTTPS address used in links and embed tags. **Must be https for Discord.** |
| `ADMIN_PASSWORD` | (none) | Admin UI password. Logins are refused if unset. |
| `HWACCEL` | `none` | `vaapi` for the Intel iGPU (needs `/dev/dri` passed through) |
| `DEFAULT_QUALITY` | `1080` | `original`, `1080`, `720` or `480`. Caps the short side and the bitrate (16 / 8 / 4 / 1.5 Mbps). |
| `DEFAULT_EXPIRY_HOURS` | `168` | Default expiry for new shares, `0` = never. Expired shares and their cache files are deleted automatically. |
| `PREVIEW_SECONDS` | `8` | Length of the iMessage/other-app preview clip |
| `SEARCH_REFRESH_MINUTES` | `60` | How often the library search index is rebuilt (the admin UI also has a *rescan* link) |
| `SEARCH_EXCLUDE` | *(empty)* | Comma-separated folders (relative to the media folder) to leave out of search, e.g. `backup,sync`. Browsing still shows them. |
| `MAX_CONCURRENT_JOBS` | `1` | Transcodes running at once |
| `X264_PRESET` | `veryfast` | CPU encoder speed/quality tradeoff |
| `FULL_VIDEO_BOTS` | `discordbot` | User-agent substrings that get the full video in `og:video`. All other crawlers get the preview clip. |
| `TMDB_API_KEY` | (none) | TMDB v3 API key or v4 read token. Turns on online lookups for files without an .nfo. |
| `OMDB_API_KEY` | (none) | OMDb key for IMDb ratings |
| `TMDB_LANGUAGE` | `en-US` | Language for TMDB titles and plots |
| `INFO_CARD` | `true` | `false` = always use a plain video frame as the embed image |
| `SITE_NAME`, `THEME_COLOR` | `jShare`, `#7c5cff` | Name and embed accent color shown in Discord |
| `PUBLIC_PORT`, `ADMIN_PORT` | `8780`, `8781` | Ports inside the container |

Upload speed is the real limit for viewers outside your home. If remote playback stutters, use 720p shares.

## Security model

- The public port serves only `/s/<token>` share pages and their media files, and only for live tokens. It has no file browsing and no admin routes.
- Tokens are random (64-bit). Expired or deleted shares return 404 right away.
- Media is mounted read-only. Admin paths are resolved and confined to `/media`.
- The admin session is an HMAC-signed cookie. Changing `ADMIN_PASSWORD` logs everyone out.

## Troubleshooting

- **Only a plain link in Discord**: run `curl -A "Discordbot/2.0" https://share.../s/<token> | grep og:` from outside your network. You should see `og:video` and `og:image` pointing at your public HTTPS URL. If you pasted the link before it was ready, re-paste it with `?v=2` on the end to skip Discord's cache.
- **No inline video in iMessage**: the preview clip has to stay under about 10 MB. Lower `PREVIEW_SECONDS`, or check that `/p/<token>.mp4` loads.
- **A share failed**: the share card shows the ffmpeg error. The full log is at `cache/<token>/ffmpeg.log`.
- **No poster or info on a share**: open the composer for that file and read the "Movie / TV info" box. It names the source it used, or says nothing was found and why. Check the .nfo/artwork naming above, add an ID to the folder name, or set `TMDB_API_KEY`.
- **Discord still shows the old preview after a re-match**: Discord caches previews for about 30 minutes. Re-paste the link with `?v=2` on the end.
- **Missing glyphs in burned-in subtitles or anime titles**: fonts embedded in the MKV are used automatically, and the image includes Noto CJK fonts by default. If you built with `--build-arg CJK_FONTS=false` to save about 60 MB, Japanese/Chinese/Korean titles will show as boxes.
- **Check the GPU**: `docker exec jshare vainfo` should list H.264 encode entrypoints (`VAEntrypointEncSlice`).
