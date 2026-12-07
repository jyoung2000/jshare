# Claude Code prompt: publish jShare to GitHub and install it on Unraid

Run this with Claude Code from inside the extracted `jshare` folder (the one with `Dockerfile`, `app/`, `unraid/`, `.github/`). Use Opus 5.5 at extra effort. Paste everything below the line.

---

Publish the jShare project in the current folder to https://github.com/jyoung2000/jshare, let GitHub Actions build the image to `ghcr.io/jyoung2000/jshare:latest`, then install it as a native Docker container on my Unraid server TOWER. Load the lean-session skill first and follow it: capped output, no log dumps, one verification pass per phase.

## Facts
- I'm on Windows. Use PowerShell, and call `curl.exe` (not the `curl` alias). `ssh` and `scp` are the built-in OpenSSH client.
- Unraid: TOWER at `192.168.8.81`, user `root`. Media should be at `/mnt/jnas/jMedia` (verify this). The server has an Intel iGPU, which may or may not show up as `/dev/dri`.
- Ports: 8780 is the public share port and 8781 is the LAN-only admin UI. Appdata goes in `/mnt/user/appdata/jshare/{data,cache}`.
- The repo already contains `.github/workflows/docker-publish.yml` (builds and pushes to GHCR on every push to main), `unraid/jshare.xml` (Unraid template), `unraid/icon.png`, `.gitignore` and `.env.example`.

## Ask me once, up front (one message, then don't stop again unless something below says to)
1. Repo visibility: **public** (recommended: no secrets are in the code and the image pulls without a login) or **private**.
2. Admin password for the jShare UI.
3. The public base URL if I already know it (for example `https://share.mydomain.com`). Otherwise use `http://192.168.8.81:8780` for now and we'll do Phase 3 later.
4. Optional TMDB and OMDb API keys. Leave them blank if I skip.
Never echo the password or keys back in chat, commit them, or write them anywhere except the two files on TOWER named in Phase 2.

## Phase 1: GitHub
1. Check that the folder has `Dockerfile`, `app/main.py`, `unraid/jshare.xml` and `.github/workflows/docker-publish.yml`, and that there's no `.env` file. Grep the tree for anything that looks like a real key or password and stop if you find one.
2. Run `git --version` and `gh auth status`. If gh isn't logged in, ask me to run `gh auth login` and wait. If gh isn't installed, use plain git with Git Credential Manager.
3. Run `gh repo view jyoung2000/jshare`.
   - If the repo doesn't exist, create it with the visibility I chose: `gh repo create jyoung2000/jshare --<public|private> --source . --remote origin`.
   - If it exists and is empty, add it as `origin`.
   - If it exists with commits, fetch and look at them first. If it only has GitHub's starter README/LICENSE, merge with `--allow-unrelated-histories` and keep our README. If it has real code, stop and ask me. **Never force-push.**
4. Run `git init -b main` if needed, then `git add -A`. Show me `git status --short | Select-Object -First 40`, commit as `jShare v1.1: NAS share links with Discord/iMessage embeds and IMDb/NFO poster cards`, and push to `main`.
5. Watch the build: `gh run list --workflow "Publish image" -L 1`, then `gh run watch <id> --exit-status`.
   - If it fails, run `gh run view <id> --log-failed`, keep only the last 60 lines, and make the smallest fix the log points to. For example, bump an action's major version if the error is about the action itself, or fix the Dockerfile line it names.
   - Commit, push and watch again. Stop after 3 failed attempts and tell me what's failing.

## Phase 2: Install on TOWER
1. Check SSH: `ssh -o BatchMode=yes -o ConnectTimeout=8 root@192.168.8.81 "cat /etc/unraid-version"`. If that fails, ask me to enable SSH under Settings → Management Access and paste my Windows public key (`~/.ssh/id_ed25519.pub`; create it with `ssh-keygen -t ed25519` if it's missing) into Users → root → SSH authorized keys. Then retry. Don't use password-based automation.
2. Preflight, in one ssh call with short output:
   - the media path: `ls -d /mnt/jnas/jMedia`. If it's missing, run `ls -d /mnt/*/jMedia` and use whatever exists.
   - `ls /dev/dri`
   - port usage on 8780/8781: `ss -ltn | grep -E ':878[01] '` and `docker ps -a --format '{{.Names}} {{.Ports}}' | grep -E '878[01]|jshare'`
   - disk space: `df -h /mnt/user/appdata /var/lib/docker | tail -n 3`
   Rules:
   - If a port is taken, move both host ports to the next free pair (for example 8790/8791) and tell me.
   - If `/var/lib/docker` is over 90% used, stop and tell me before pulling. The image is about 1 GB.
   - If a container named `jshare` already exists, ask me before replacing it.
3. Pull the image: `docker logout ghcr.io; docker pull ghcr.io/jyoung2000/jshare:latest`. If that's denied:
   - **Public repo:** the package defaults to private. Ask me to open https://github.com/users/jyoung2000/packages/container/jshare/settings → Danger Zone → Change visibility → Public, then retry.
   - **Private repo:** ask me for a classic PAT with only `read:packages`. Log in on TOWER by piping it through stdin (`docker login ghcr.io -u jyoung2000 --password-stdin`), never as an argument, and don't save it anywhere.
4. Write these two files locally first, then `scp` them to TOWER:
   - **Template:** copy `unraid/jshare.xml` to `my-jshare.xml` and fill in the real media path, ports, PUBLIC_BASE_URL, ADMIN_PASSWORD (XML-escape `& < > " '`), HWACCEL and any keys.
     - If `/dev/dri` is missing, set HWACCEL to `none` and delete the `Intel GPU` Config line.
     - Copy it to `/boot/config/plugins/dockerMan/templates-user/my-jshare.xml`. This makes the container editable from the Unraid Docker tab.
   - **Env file:** `jshare.env` with the same variables, one `KEY=value` per line, including `TZ=America/Chicago`. Copy it to `/mnt/user/appdata/jshare/jshare.env` and `chmod 600` it.
   - Delete both local copies afterwards.
5. Create the container with `mkdir -p` on the appdata folders, then:
   ```
   docker run -d --name=jshare --net=bridge --restart=unless-stopped \
     --env-file /mnt/user/appdata/jshare/jshare.env \
     -e HOST_OS=Unraid -e HOST_HOSTNAME=TOWER -e HOST_CONTAINERNAME=jshare \
     -l net.unraid.docker.managed=dockerman \
     -l 'net.unraid.docker.webui=http://[IP]:[PORT:8781]/' \
     -l 'net.unraid.docker.icon=https://raw.githubusercontent.com/jyoung2000/jshare/main/unraid/icon.png' \
     -p 8780:8780/tcp -p 8781:8781/tcp \
     -v <media path>:/media:ro \
     -v /mnt/user/appdata/jshare/data:/data:rw \
     -v /mnt/user/appdata/jshare/cache:/cache:rw \
     --device=/dev/dri \
     ghcr.io/jyoung2000/jshare:latest
   ```
   Drop `--device=/dev/dri` if it's missing, and use the host ports from step 2 if you had to change them. Keep container port 8781 for the admin UI, since jShare decides public vs. admin by the container port.
6. Verify, with short output only:
   - `docker ps --filter name=jshare --format '{{.Status}}'`
   - `docker logs --tail 15 jshare` should include the "public share server on :8780" line.
   - `curl -s localhost:8780/healthz` should return `{"ok":true}`.
   - `docker exec jshare vainfo 2>&1 | grep -m2 -i 'H264.*EncSlice'`. If nothing matches and HWACCEL is vaapi, switch to `none` in both files and recreate the container.
   - From Windows: `curl.exe -s -o NUL -w "%{http_code}" http://192.168.8.81:8781/login` should return 200.
7. End-to-end test: log in to the admin API with a cookie jar and find a small video under the media path (a file under 300 MB). Create a share with `POST /api/shares {"path": "<relative path>", "expires_hours": 1}` and poll `GET /api/shares` until it's `ready` (5-minute limit). Then:
   - check that `curl.exe -sA "Discordbot/2.0" http://192.168.8.81:8780/s/<token>` contains `og:video` and `og:image`
   - report whether movie/TV info matched
   - delete the test share.

## Phase 3: Public URL (only if I gave one, or say "do Phase 3")
- **Cloudflare (preferred, since I already run Zero Trust tunnels):** add the public hostname → `http://192.168.8.81:8780`, plus a Cache Rule that bypasses cache for that hostname. If my tunnel is remote-managed, give me the exact clicks in the Zero Trust dashboard and wait. Don't ask for a Cloudflare API token unless I offer one.
- **Tailscale Funnel alternative:** `tailscale funnel --bg 8780` on a tailnet machine that can reach TOWER.
- Then update PUBLIC_BASE_URL in both TOWER files, recreate the container the same way, and re-run the Phase 2 step 7 test against the public https URL from outside the container.

## Finish
- Write `session-notes.md` in this folder covering: repo URL, image tag, the container run command (with secrets shown as `***`), the file locations on TOWER, which encoder is active (GPU or CPU), the public URL status, and anything left for me.
- Reply in under 12 lines: repo link, Actions status, admin URL, public URL, GPU active yes/no, and any manual steps remaining.
- Updating later: push to main → Actions rebuilds → Unraid Docker tab → Check for Updates → Apply Update. Also put this in the notes.
