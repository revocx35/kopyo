<img src="kopyo/static/icon.svg" width="64" height="64" alt="">

# Kopyo

Your own streaming app. It plays the movies and shows you have, and gets the ones you don't.

- **Home**: your library, what you were watching, new episodes. Skips intros and credits it finds itself.
- **Discover**: the IMDb catalogue. Press Download and Radarr or Sonarr gets the title. When the download is too slow, or nothing is found, the built-in **ADM** sends an AI agent looking, and hands the job back if it finds nothing better.
- **Subtitles**: pick the languages once and every title gets them. One button fetches a whole show, all seasons, also from inside the player. Timing is checked against the video and corrected, and a delay can be set for one episode, a season or the whole show.
- **Jellyfin**: if you use it too, what you watch in one is watched in the other, down to the minute.
- **Admin**: for admins only. Downloads, who is watching, folders, people, connections, agents.

Radarr, Sonarr and qBittorrent keep running on their own. Kopyo converts video on Intel, AMD or NVIDIA graphics, and only when a browser can't play the file as it is.

## Install

You need Docker with Compose, and one existing folder that holds your movies and shows folders.

```bash
cp .env.example .env          # set KOPYO_MEDIA_HOST and KOPYO_TLS_NAMES
mkdir -p data && sudo chown 1000:1000 data && sudo chmod 700 data
docker compose up -d --build
```

If your media belongs to another user, set `KOPYO_UID` and `KOPYO_GID` in `.env` and give `data` to those numbers instead of 1000.

Open `https://<your server>:8460` from your home network. The browser warns about the certificate because Kopyo made it itself. Continue, or install `https://<your server>:8460/ca.pem` on your devices to get rid of the warning.

The first person to open Kopyo creates the admin account. The first account can only be created from the home network. After that the admin adds everyone else under Admin → People.

Then, in Admin:

1. **Library**: choose the folders.
2. **Connections**: address and API key of Radarr and Sonarr, and the qBittorrent login. If Radarr sees a film as `/data/movies` and Kopyo as `/media/movies`, choose Kopyo's folder in the same dialog, and it translates.
   For Jellyfin, enter its address and an API key (Jellyfin: Dashboard, API Keys), then choose who is who. The first time, both histories are combined.
3. **Subtitles for everything**: languages, and whether files go next to the video, where other players see them too.
4. **When ADM takes over**: how slow, and for how long.

Kopyo's user (`KOPYO_UID`, 1000 by default) needs write access to the media folders for ADM's finds and for subtitles next to the video. For playing, read access is enough.

### Graphics card

Intel and AMD: set `COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml` and `KOPYO_RENDER_GID` (from `stat -c %g /dev/dri/renderD128`) in `.env`. NVIDIA: `COMPOSE_FILE=docker-compose.yml:docker-compose.nvidia.yml`, with the NVIDIA container toolkit on the host. Kopyo tries a real conversion at start and says under Admin → Playback what it uses.

### ADM's agents

ADM needs a machine with Claude Code, Codex or Hermes signed in. telerouter (0.46 or newer) offers every agent it allows apps to start; older versions only Claude Code. Set up as many as you like, choose a default agent and model, and pick another one when you give a single request to ADM. Two ways to reach it, under Admin → Connections → ADM:

- **SSH**: add the machine, put Kopyo's public key in that user's `authorized_keys`, confirm the host key, press Test. The agent reaches Kopyo through the same SSH connection.
- **telerouter**: its address, a token that may start agent sessions, and Kopyo's own address in return.

Each job gets a token that is good for one title and one library folder, and dies with the job. The agent can list that folder and add video files to it. It can't overwrite, delete or run anything on the server. On its own machine it can do whatever its user may do, and Hermes runs without asking for permission (Codex can change only the job's folder unless you allow more), so give it a user of its own.

## Reaching it from outside

Put a reverse proxy with a real certificate in front and set `KOPYO_TRUSTED_PROXIES` to its address, so that sign-in limits see the real visitors. Block `/mcp` and `/upload/` there: agents use the home network or SSH. Turn on two-step sign-in for admins (click your name).

## Phones

The page works on phones and can be added to the home screen. For Android there is also a native app, [kopyo_android](https://github.com/revocx35/kopyo_android). It downloads films and episodes for watching without a connection: the original file, or a smaller copy that Kopyo makes first (1080p, 720p, 480p or 360p). Admin → Playback sets how much room these copies may use while phones fetch them.

## Samsung TV

There is an app for Samsung TVs from 2022 on, made for the remote control: [tizen/README.md](tizen/README.md). Other TVs with a browser can open `https://<your server>/tv`.

## Settings in `.env`

All of them are in [.env.example](.env.example) with a short explanation. Everything else is set in the app.

## Backup

Stop Kopyo first (`docker compose stop`): copied while it runs, the databases can miss the latest changes. Then copy `data/` without `data/cache/` and `data/staging/`. It contains API keys and private keys.

## Working on it

[AGENTS.md](AGENTS.md) has the commands and rules, [ARCHITECTURE.md](ARCHITECTURE.md) explains how it works and what it protects against. Files by others are listed in [licenses/](licenses/README.md).
