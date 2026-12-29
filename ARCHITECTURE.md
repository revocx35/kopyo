# Kopyo architecture

One Python process (FastAPI under uvicorn) with SQLite, ffmpeg as child processes, and a page of plain JavaScript modules. Two listeners: HTTPS on 8460 for people, and plain HTTP on 127.0.0.1:8461 that only ADM's agents reach, through SSH tunnels Kopyo opens itself.

```
browser ── HTTPS ──> guard ──> library, playback, subtitles, requests, admin
                                  │            │                    │
                       media folders       ffmpeg (GPU)      Radarr / Sonarr / qBittorrent / Jellyfin
                                  ▲                                 │ too slow, or nothing found
                                  └── ADM <── MCP + uploads ── AI agent on another machine
outside: Cinemeta (metadata, artwork), OpenSubtitles through Stremio (subtitles)
```

## Data
Everything is in `/data`: `config.json` (settings and service keys, 0600), `kopyo.db` (users, sessions, library, progress, requests, subtitle jobs), `adm.db` (agent jobs, uploads, imports), `tls/`, `ssh/`, `subtitles/`, `cache/` (artwork, extracted subtitles, video being converted, copies for phones), `staging/` (agents' uploads). Statements are short and run on the event loop; long reads run in a thread.

## Library
A scan every 30 minutes, and after changes, lists the folders, reads names (`names.py`) and file contents (`ffprobe`), and matches titles against Cinemeta by name and year. Radarr's and Sonarr's own folder list settles doubts. For titles Cinemeta has nothing about, mostly new ones, Radarr and Sonarr are asked for the id (exact name of the folder or file, same year) and the details, which they have from TMDB and TheTVDB, and an admin can correct a match. Files that disappear are hidden at once and forgotten after 14 days; a whole library that is not mounted changes nothing. Progress belongs to title, season and episode, so a better copy keeps it.

## Native titles and artwork
The admin selects countries for the server. Without a key, Cinemeta supplies the countries, Radarr supplies original film names when available and TVMaze supplies show names and posters. Wikidata links IMDb IDs to original titles and native Wikipedia articles. Only portrait images from the matching article are considered. A TMDB API Read Access Token optionally adds original-language posters and logos. Removing the token switches back to the keyless sources. Display metadata is cached in `meta_cache` for seven days by IMDb ID, source mode and country selection. Partial matches retry after 30 minutes, and a temporary fallback poster expires in five minutes. Any selected origin qualifies. A small foreground queue handles the first cards, with a bounded background queue for the rest. Later visits pick up results that arrived after the 1.5 second wait (four seconds for searches and title pages). The display name changes only on response cards. Web, TV and Android use `art_variant` to separate pictures in their caches. If a native image is missing the usual poster or the title as text takes its place. No TMDB calls are made by default.

## Playback

Full SBS files with two full-width views are converted to the left view for streaming and smaller downloads. Original downloads keep both views. The player uses the dimensions of one view even for files scanned before this change.
`transcode.plan` picks the cheapest way the browser can play: the file itself (with ranges), the same video repackaged as HLS, or converted video. Conversion uses VAAPI or NVENC, tested at start with a real encode, and falls back to the processor when one file fails. HDR is tone-mapped for SDR screens. The TV requests AAC for E-AC-3 and Opus because Tizen can accept the audio codec probe but reject the combined MP4 stream. This leaves compatible video untouched.

A session belongs to one player. Its ffmpeg is paused when far enough ahead, watched segments are deleted, and it ends 75 seconds after the last sign of life. Seeking outside the buffer starts a new *generation* at that place, so the page's clock is `offset + currentTime`. A newer seek makes an older one answer 409. If they arrive in the wrong order, the page asks for the newer one again. Progress saves carry the time they were taken, so a delayed one cannot undo a newer one or a mark set by hand.

**Intros and credits** come from chapter names, else from comparing sound: chromaprint fingerprints of the episodes of a season, where the longest stretch two episodes share near the start is the theme song. In longer seasons several pairs must agree.

**Subtitles** come from files next to the video, text tracks inside it, and downloads. The page only gets plain cues as JSON. Asking for a language in the player selects an existing full track when available. For shows it also requests missing episodes. The player reports slow extraction and retries gateway timeouts while the server fills its cache.

**Preparing subtitles.** Once a new or replaced movie or TV episode passes probing, the scanner queues its embedded text tracks in `subtitle_extractions`. One worker reads one video file at a time and extracts all languages together. Pending work survives restarts. Playback shares the same lock and cache, so it can start a queued file ahead of other jobs or wait for a running extraction. Failed or evicted tracks can be read again on demand. Unchanged movies and episodes do not enter the queue. The cache holds up to 300 MiB and identifies tracks by media ID, modification time, file size and stream index.

**Subtitle appearance** stays on each device. The web and TV players keep size in `kopyo.subsize` and the other choices in `kopyo.captions`. The Look menu styles the cue text, with placement on the outer box to clear the player controls. Reset leaves language and delay alone.

**Delays** (`subtitle_delays`) belong to a person and a language, and to an episode, a season or a show; season or episode -1 means all of them. The narrowest one counts. Setting one for a season or a show removes that person's narrower ones, so it really counts everywhere; setting one for an episode is an exception and leaves the rest. When a fetched subtitle or the video itself is replaced, delays set for just that episode go. The player saves 0.6 seconds after the last press, and before the next episode asks.

## Jellyfin
Optional. An admin enters Jellyfin's address and API key and says which Jellyfin person is which Kopyo account (`jellyfin_links`, one to one). `jellyfin.py` then keeps watched, unwatched and the position within a film the same on both sides.

For each person and Jellyfin item, `jellyfin_state` holds what both sides said when they last agreed. A side that differs from that has news and the other one gets it; when both have news, the later one counts. The first time there is no such memory, so both histories are combined and nothing is taken away. The same happens when progress is missing here without a mark in `unwatched`, or when Jellyfin suddenly knows nothing about nearly everything it knew (at least twenty items and nine in ten): lost data is given back, not copied. The price: somebody who really unmarks nearly their whole history in Jellyfin gets it back.

Items are the same when they are the same file (path below the library folder), else by IMDb id, and season and episode for shows. An item found neither way is left alone. Several items in Jellyfin can be one title here; they are decided together, and progress on one says more than a mark taken off another. A file with two episodes counts as its first one, as everywhere in Kopyo.

Changes made here are sent within seconds. Every 20 seconds Kopyo asks for the 50 items played last. Everything is compared at least every 30 minutes and at most every minute, depending on how long it takes; that also finds what was marked as unwatched in Jellyfin. After an outage everything is compared. Before anything is written to Jellyfin, that item is read again, because somebody may be watching it. An answer without readable data is skipped. The links belong to one Jellyfin server (its id is in `facts`): at another one syncing stops until an admin says again who is who.

## Files for phones
The Android app keeps films on the phone. `GET /api/media/{id}/offline` says what there is: the original, and smaller copies (1080p to 360p, H.264, also HEVC when the GPU encodes it) with their expected size; a copy that would save less than a tenth is not offered. `POST /api/offline` makes a job. The original is ready at once and is read straight from the library. A copy is converted as a whole to `cache/offline/`, one at a time and at low priority, and stands still while people who watch need the converter. Whole files rather than a stream, so that a phone can go on after a break (`GET /api/offline/{id}/file` with ranges) and knows the size beforehand. Copies wait until there is room (`playback.offline_gb`). The phone deletes the job when it has the file; what nobody fetched for three days is removed. Subtitles, artwork, markers and progress come from the same endpoints the page uses. The room is reserved for the largest a copy can become and watched while converting; a job that can never fit fails instead of blocking the others. An original is checked at the opened file, so a replaced file is noticed before the next scan. Marking as unwatched is remembered (`unwatched`), so that a phone that was offline for weeks does not bring an old place back. `/api/session` names the server (`facts`), so that apps can keep the things of two servers apart.

## Getting subtitles
A job exists for every file and chosen language that is missing, and for what people ask for (a film, or always every season and episode of a show). The file being watched goes before all others (`wanted` 2). Candidates are ranked by release, checked (right episode, whole length, talk in every part of a combined episode), and aligned with a text track in the video when there is one: shifted, or stretched for another frame rate. Nothing found: another try after 2, 4, 8 … at most 30 days. An outage stops the queue for ten minutes. Files saved next to the video are never written over somebody else's.

## Requests
```
new -> searching -> downloading -> importing -> done
              \          | too slow / nothing found / cannot be imported
               \-----> adm -> importing -> done
                          \-> found nothing better: back to searching / downloading
```
One loop (`acquire.py`, every 15 s) moves each open request. Radarr and Sonarr stay in charge of what belongs in the library: ADM puts its files into the folder they chose and they are told to look again. Without them ADM works alone. The state before the first change (monitoring, seasons, episodes, downloads already there) is saved with the request, so cancelling restores exactly that and removes only what the request started. While ADM works the slow download keeps running or is paused, as set; a paused one is resumed even when qBittorrent was away at the time.

## ADM
A job starts an agent on another machine: Claude Code, Codex or Hermes, through telerouter or directly over SSH. `Adm.runners()` lists what is set up: `telerouter` is the machine named in the settings (else its Claude Code), `tr:<id>` its other machines as last seen by `Adm.look()`, anything else one of Kopyo's own machine entries; the job keeps the admin's choice in `runner` and `model`, and an empty model means the default of that agent. Codex runs with `--ignore-user-config`, so the owner's own tool servers stay out of the job, and its events are translated by `sshrun.from_codex`. It gets a task text and a token for Kopyo's MCP server: look at the title's folder, start an upload, import, finish or give up. Uploads can be resumed. A file is checked to be a playable video before it is placed. Long copies go on in the background while the agent asks again; a shutdown stops them cleanly, and an import cut off by a crash is recognised when the agent repeats it. A half-written file is removed only when it is the very one Kopyo noted down as its own. A stopped agent is reminded, then the job fails and the request goes back to the normal way.

## Home
`shelves.py` groups the library into rows by genre. A row needs at least five titles, a title stands in at most two rows, big genres are split into movies and shows, and small libraries get few rows instead of thin ones. Order and featured titles change daily, not per visit. Rows need genres: catalogue searches answer without them, so a scan fetches the details of titles that lack them. Nothing of this is stored in new tables.

## The page
Hash routes (`#/movies/<genre>` and the like for a filtered wall), one screen at a time, elements built by `h()` from text only. `ui.js` holds the backdrop ("room"), whose dark tone colours the page. A screen gets a `view` object whose timers, clean-ups and backdrop calls do nothing once it was left. The last 30 visits keep their own scroll position, search and filters in memory. Discover also keeps the loaded results. Signing out clears these visits and preferences. API actions require a JSON response so that a proxy sign-in page cannot be mistaken for success. Confirmation dialogs focus the safe choice first. Phones get the main navigation as a bar at the bottom. Motion is switched off for people whose system asks for that.

## Television
`/tv` is the same page with another shell: `tv.html` loads `compat.js`, then `tv.js`, which imports `app.js`. The screens are not written twice. `ui.TV` turns off the few things that make no sense there (Admin, choosing agents, large video buffers). `tv.js` catches every key first and moves the focus by geometry; screens that rebuild themselves lose the focused element, so it remembers a description and finds the same action again, never just what stands in its place: Cancel may have become Download. An OK that arrives right after such a jump is ignored. In the player it presses the keys the player already knows. `tv.css` replaces `app.css`: TVs from 2022 stay on Chromium 85 for ever, and most of `app.css` is newer than that.

The TV's chip is slow, so nothing large may be repainted while something moves. Each backdrop is a layer of its own (`ui.scene`): the fading edges are drawn into a canvas once and the title's tone lies behind it, so changing titles only fades a layer in. Pictures are decoded off the main thread (`ui.bitmap`). Rows scroll as layers of their own, and `scroll` listeners do nothing on the TV unless the screen needs them.

The app in `tizen/` holds only the address. It checks `/api/health` (the one answer other sites may read, and it says nothing private), registers the media keys, asks the TV about HDR and goes to `/tv`. So the page is first-party: the ordinary cookie, CSRF token and CSP apply, and there are no tokens on the TV. Signing in uses the TV's keyboard, there is no pairing. A package built for one server opens only that one. Leaving walks back in history, step by step, to the app's own page, which closes the app; if that fails, the page says to hold the Back button.

## Threat model
Kopyo may face the internet. Protected: accounts, service keys, the media folders, the machines agents run on.

- **First account.** There is no setup code by choice. Until the first account exists, only private addresses may create it, and not through an unlisted proxy. Whoever is on the home network first becomes admin.
- **Sign-in.** argon2id, the same time for unknown users, growing lockout per address, per account and overall, optional TOTP whose codes work once. Sessions are random, stored as hashes, end after idle and absolute limits, and are deleted at sign-out, password change or when a user is disabled.
- **Requests from browsers.** `__Host-` cookie (Secure, HttpOnly, SameSite), CSRF token on every change, cross-site requests refused, strict CSP without inline code or outside hosts, HSTS, no framing, no caching of private answers, 256 KB body limit.
- **TVs** get no rights of their own: a TV is a browser with a session, ended by signing out, by a password change or by the usual limits. The app opens only `https`, and a package built for one server cannot be sent anywhere else. A TV refuses self-signed certificates; the answer is a real one, never plain HTTP.
- **Members** can watch, keep films on their phone, request, cancel their own requests, fetch subtitles and replace fetched ones for everybody. They see that a title is on its way and how far, whoever asked for it. They cannot link themselves to Jellyfin, because that would show them anybody's history. They cannot see settings, who asked for or watches what, agent texts, file paths or service errors in full.
- **Outbound.** Certificates are always checked. Plain HTTP only to addresses on the local network that the admin enters. Redirects only to listed hosts, answers limited in size, also after unpacking. A saved key is dropped when its address changes. Jellyfin only has keys with full rights; Kopyo uses its key to read people and items and to write what was watched. Browsers never talk to metadata or subtitle services.
- **Files.** Libraries must lie below `KOPYO_MEDIA_ROOTS`. What is played, read or written is checked on the opened file or folder itself (`files.open_inside`), so a link put there later leads nowhere. ffmpeg and ffprobe get that open file, may use only the `file` protocol, and only real video containers: no playlists, scripts or pictures.
- **Agents are not trusted with the server.** A job token reaches one title, one library folder, one job, and dies with it. No overwriting, no deleting, no hidden files, only media types. Text from agents is shown as text, marked as theirs.
- **Agents are trusted with their own machine.** They read web pages while they can run commands there, and Hermes runs with `--yolo` (nobody could answer its questions). Codex runs in its own sandbox by default: it writes only in the job's folder, but reads everything its user can and uses the network. A malicious page could mislead one. Give them a user of their own with nothing valuable. Kopyo pins the machine's SSH host key.
- **Container.** Runs as an ordinary user, read-only, no capabilities, no new privileges, memory and process limits, one port.

Accepted: the certificate is self-signed unless one is supplied; service keys lie unencrypted in `config.json` (0600), because the server needs them unattended; an admin can do anything Kopyo can.
