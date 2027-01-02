# Kopyo: notes for agents

One streaming app: plays a local library, sends requests to Radarr/Sonarr (separate services), watches qBittorrent, and has **ADM** (an AI-agent download manager) built in. Python (FastAPI, SQLite) and a plain-JavaScript page. Read [ARCHITECTURE.md](ARCHITECTURE.md) before changing how parts work together.

**Status:** in use on the owner's server since December 2026 (where: shared notes, not here). There are no database migrations yet: new tables are simply added (`CREATE TABLE IF NOT EXISTS`), but a changed column needs a migration, a fresh `data/` is no longer an option.

## Layout
- `kopyo/web.py`: app assembly, the guard (sessions, CSRF, admin role, headers), static files. `accounts.py`, `security.py`: sign-in.
- `config.py` (settings from the UI, `data/config.json`), `settings.py` (`KOPYO_*` environment), `db.py` (schema), `ctx.py` (what every part shares).
- `library.py`, `names.py`, `probe.py`, `meta.py`: scanning, identifying, progress, artwork. `shelves.py`: which rows Home shows (pure functions, no database). `files.py`: changing files in folders others write to.
- `playback.py`, `transcode.py`: sessions and ffmpeg. `offline.py`: files for keeping on a phone. `markers.py`: intros and credits. `subs.py`: showing subtitles. `subfetch.py`: getting them. `dubs.py`: sidecar dubbed audio tracks and ADM dub jobs. `dubsync.py`: M&E audio auto-sync (FFT + GCC-PHAT, lossless stream-copy for simple shifts, pitch-preserving re-encode for drift/cuts).
- `languages.py`: which languages the subtitle and sound menus show.
- `jellyfin.py`: keeping what people watched the same in Jellyfin.
- `acquire.py` (requests, the state machine), `arr.py` (Radarr, Sonarr, qBittorrent clients).
- `kopyo/adm/`: the built-in ADM, taken from the stand-alone ADM project. `jobs.py` job loop, `mcp.py` the agents' tools, `api.py` agent endpoints and admin settings, `sshrun.py` agents over SSH, `remote.py` telerouter, `library.py` placing files.
- `kopyo/adm/sandbox.py` speaks ACP. `sandbox/` holds the optional Docker launcher, image and setup instructions.
- `kopyo/static/`: the page. `ui.js` helpers, icons, dialogs and the backdrop, `app.js` router and sign-in, `navigation.js` shared sidebar and phone controls, `cards.js` posters, logos and rows, `home.js`, `browse.js` (Discover and the walls), `title.js`, `requests.js` (asking for titles, download states), `player.js`, `admin.js`, `adm.js` (choosing agent and model). One `app.css`. No build step.
- The television version, `/tv`: `tv.html`, `tv.js` (moves the focus with a remote control, on top of the same screens), `tv.css` (its only stylesheet), `compat.js` (what Chromium 85 lacks). `tizen/`: the small app for Samsung TVs that opens it, and `build.py` to pack it.
- `tests/`: `fakes.py` (outside world), `services.py` (fake Radarr/Sonarr/qBittorrent/Jellyfin/telerouter), one file per area.
- `design/`: the four mockups the owner chose from. Kopyo is built from `2-spotlight.html`; the folder is history.

## Commands
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -n 4        # 316 tests, about 40 s, needs ffmpeg and ffprobe
/usr/local/bin/heavy node tests/captions.cjs  # 3 playback scenarios including existing subtitles and TV reconnect, with Playwright, Chromium and ffmpeg
/usr/local/bin/heavy node tests/ui.cjs   # 3 browser scenarios, needs Playwright and Chromium
.venv/bin/ruff check kopyo tests
KOPYO_DATA_DIR=./dev KOPYO_MEDIA_ROOTS=/path/to/media .venv/bin/python -m kopyo      # https://127.0.0.1:8460
docker compose up -d --build
```
On the dev host, run docker builds and headless browsers through `/usr/local/bin/heavy`, one at a time.

## Conventions
- Lines up to about 130 characters (not enforced), comments say why. Interface text is plain English, no jargon, no dashes between clauses.
- New routes are private by default; only `web.PUBLIC` is open. Everything for admins lives under `/api/admin/`: the guard checks the role there, so nothing else has to.
- Media folders may hang (network shares): touch them only through `ctx.fs()` / `ctx.stream()`.
- Outbound calls go through `net.py`: certificates checked, size limits, host allow-list.
- Text that comes from agents or services goes through `net.quote()`; members get it stripped by `net.shown()`.
- In the page: `h()` for every element (text only, never HTML), styles through CSS classes or the `style` property (the CSP forbids inline ones). In a screen use `view.every`, `view.end`, `view.enter` and `view.name`, never the global versions: a screen can still be loading when it is already left.
- Update this file, ARCHITECTURE.md and the test count together with the change.

## Never do
- Add pairing or setup codes. The first user creates the admin account, the admin creates the rest.
- Rely on hiding the Admin tab: the server checks the role.
- Overwrite or delete a file in a media folder without `files.py`; other programs write there too.
- Turn off certificate checks, or put secrets in URLs, logs, notes or API answers (`config.redact`).
- Edit the owner's own Hermes, Claude Code or Codex configuration on agent machines.
- Commit `design/art/` (third-party artwork), `.env` or `data/`.
- Scrape the TMDB website (it answers 403). Metadata comes from Cinemeta, and from Radarr and Sonarr when it has none (`Meta.spare`).

## Gotchas
- The ADM status belongs in the sidebar on wide screens and TV, and on one line in phone and player headers and uses /api/adm/activity. Keep agent text out of them and preserve member ownership checks for requests and dubs. Use dub_status for both toasts and Sound menu notes, and `store.percent()` for the number: it hides a download percentage the agent has not renewed for five minutes.
- Multi-episode dub jobs require worker uploads. Use unmodified source audio, never remix library audio. Keep the two-rejection limit per episode, leaving retryable errors out of the count. Keep imported_targets across turns and require every target for complete_request. Refuse the first fail_request for missing targets with fewer than two rejections (`fallback_checked`) so the agent searches another independent source before giving up. Partial failures leave synced tracks available.
- The agent maps downloads and per-file completion markers in downloads.json. Keep adm/dubworker.py standalone. Never use file size as proof of completion. The adw_ credential can upload and import for its active job only. Preserve the heartbeat, import and SSH output checks before retrying a silent job.
- Simple shifts can use seven matching samples. SyncQueue limits heavy jobs to two, admitting only one during playback. Key cached reference envelopes by media version and track. A full sync reads the whole video over the network (20 GB takes about 4 minutes at 1 Gbit/s). `dubsync` stops on a stall, not on a short total time, and `SyncSlow` must never tell the agent to look for another copy.
- `/api/home` holds only the rows, `/api/library` every title (without descriptions). A new genre row is a line in `shelves.SHELVES`.
- An `IntersectionObserver` reports changes only: after adding cards, observe again, or a wall stops loading for fast scrollers.
- Home's rows use `content-visibility`: full page screenshots can show gaps that no visitor sees.
- New or replaced movies and TV episodes with embedded text tracks go to `subtitle_extractions` immediately after probing. Keep background and playback extraction under the same per-file lock. Unchanged files are never requeued on a scan.
- Use transcode.for_display before planning playback or smaller downloads so Full SBS files show one view.
- The player's clock is `offset + video.currentTime`: the server starts a new stream at each far seek.
- Cinemeta answers `/meta/movie/<id of a show>` with an invented film: the kind must match.
- Native names and artwork are display-only. Country selection works without a TMDB token. Apply them to response cards, never to file matching or acquisition. Use art_variant in poster and logo URLs.
- Offer languages from `languages.shown()`, not `config.LANGS`, which is what Kopyo knows. Only answers to clients are filtered: playback, fetching and dub jobs still see every track.
- Titles without a match have keys like `l12` and no artwork.
- `hls.min.js` is the *light* build: no alternative audio or subtitle tracks, the server handles those.
- `kopyo/security.py` and `kopyo/adm/` have siblings in the owner's ADM and telerouter projects: a security fix here probably belongs there too.
- Kopyo's own certificate is re-issued when its names or addresses change. Browsers that accepted it by hand ask again; installing `/ca.pem` avoids that.
- Text from agents can repeat their tokens: `store.hide()` runs on everything `store.py` keeps and on every line `sshrun.poll` reads.
- `runner` is `telerouter`, `tr:<machine id>` or an SSH machine's id: ask `via_telerouter()`, never compare with one word.
- Whatever changes `progress` for a person must call `lib.tell()`, or Jellyfin hears of it only at the next full comparison. `jellyfin.py` itself must not call it.
- Jellyfin 12.4 keeps `Played: true` while something is watched a second time: a position above zero counts more than `Played`. Marking as unwatched clears `LastPlayedDate` and `PlayCount`.
- Several agents on one host are several machine entries, each with its own tunnel port (picked when none is given).
- The Android app is its own repo, `kopyo_android`. It uses the same API with the same cookie and CSRF token: a changed answer or a new screen here must reach it too. The page itself must also work at phone width.
- A select in the player's menu needs its own keys: `player.js` leaves them alone while it has the focus.
- Keep the TV Home preload list in tv.html aligned with the startup imports. Run tests/ui.cjs to check deferred routes and remote focus.
- The TV page does not claim Opus or E-AC-3: Chromium 85 can reject them in the MP4 pieces that today's ffmpeg makes. The server sends AAC instead.
- `offline.mtime` and `size` pin the original a phone is fetching: when the file is replaced, the rest of it would not fit, so the job ends with a 404 and the phone starts again.
- **The TV page is held back** (owner, 2026-12-30): `tv.js` loads `tv-app.js`, based on d9bccfc with the requested sidebar shared through `navigation.js`. When lifting the hold, keep the sidebar, deferred TV imports and reload recovery. Change the tv-app.js preload in tv.html to app.js. Release it only when the owner says so, by reverting the commit "Hold the TV page". Security fixes in `app.js` belong in both until then.
- **A change to a screen changes the TV too.** Samsung TVs from 2022 run Chromium 85 and never get a newer one: check `/tv` for new classes (they need a rule in `tv.css`), new kinds of controls (`CAN` in `tv.js`), and new browser functions (`compat.js`). No `color-mix`, `inset`, `aspect-ratio`, `:has` or `:focus-visible` in `tv.css`; `test_tv.py` checks that.
- In `tv.css`, animate only `transform` and `opacity`. No CSS masks, blurred shadows or colour transitions on anything large, and no custom property that changes on `body`: each made the real TV stutter. `test_tv.py` checks the worst of these.
- Testing `/tv`: Chromium snapshot `Linux_x64/782790` is that version. It has no H.264, so use a VP9 file, and its DevTools ignore WebSocket pings (switch keepalive off). The keys are arrows, Enter, and Escape for Back.
- Tizen's own functions (`tizen`, `webapis`) are not promised to pages that come from a server. What needs them happens in `tizen/app/start.js`, which passes HDR on as `/tv?hdr=1`.
- Built-in Hermes uses ACP over hermes.sock. Keep provider credentials and Docker control outside job containers. Count ACP activity before silent-job recovery. Keep the private disk-backed job directory separate from Hermes state. Never fall back to the system disk.
