# 🎵 Blissful - Lidarr Music Downloader

A hardened fork of Blissful that keeps Lidarr libraries full: automatic gap-fill from YouTube Music, SoundCloud, YouTube and Bandcamp, with 403 mitigation, wanted-album search, stale-torrent cleanup, failed-import recovery, and an observable job queue.

Blissful is a Flask microservice that fills missing tracks in a Lidarr library by searching configurable sources (YouTube Music, SoundCloud, YouTube and Bandcamp by default; Spotify, Discogs and MusicBrainz for metadata, AcoustID for fingerprint verification) and importing them with FFmpeg processing and Lidarr-compatible naming. This fork adds what upstream lacks: a self-contained Deno + PO-token runtime that fights YouTube/YouTube Music 403s, a CI-published multi-arch image, a Wanted Search tab with a dry-run-by-default Lidarr-first cascade into Blissful gap-fill, stale-torrent cleanup driven strictly by Lidarr's Activity Queue, native failed-import recovery with duration/tag verification, and persistent job history with live logs, retries, cancellation and failure reasons. Optional bearer-token auth makes it safe to expose beyond a trusted LAN.

<p align="center">
<img src="https://img.shields.io/badge/version-1.0.0-blue.svg?style=for-the-badge" alt="Version" />
<img src="https://img.shields.io/badge/python-3.8+-2D7044.svg?style=for-the-badge" alt="Python" />
<img src="https://img.shields.io/badge/license-Unlicense-blue.svg?style=for-the-badge" alt="License" />
<img src="https://img.shields.io/badge/docker-build%20from%20source-blue.svg?style=for-the-badge&logo=docker" alt="Docker" />
<a href="https://github.com/fkurevija/Blissful/actions/workflows/tests.yml"><img src="https://github.com/fkurevija/Blissful/actions/workflows/tests.yml/badge.svg" alt="CI" /></a>
<a href="https://github.com/fkurevija/Blissful/actions/workflows/docker-publish.yml"><img src="https://github.com/fkurevija/Blissful/actions/workflows/docker-publish.yml/badge.svg" alt="Docker Build" /></a>
</p>

> **About this fork:** This project is a fork of [Angablade/Blissful](https://github.com/Angablade/Blissful), created to implement standing roadmap items from the upstream project and add a number of my own desired features. It is maintained independently and is not affiliated with the upstream author.

> **Architecture:** See [architecture.md](docs/architecture.md) for module boundaries, run-state ownership, fragility review, and non-negotiable invariants.

---

## 📸 Screenshots & Videos

### 🎬 Demo Videos

<table>
  <tr>
    <td width="50%">
      <h4>Blissful Interface Overview</h4>
      <a href="promo/blissful.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>Complete walkthrough of the Blissful interface and features</i></p>
    </td>
    <td width="50%">
      <h4>Lidarr Integration Demo</h4>
      <a href="promo/lidarr.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>See how Blissful integrates seamlessly with Lidarr</i></p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h4>Drag & Drop Source Priority</h4>
      <a href="promo/draganddrop.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>Easily customize download source priorities</i></p>
    </td>
    <td width="50%">
      <h4>Request System</h4>
      <img src="promo/requestspage.png" alt="Request Page Screenshot" width="100%">
      <p><i>User-friendly request page for music requests</i></p>
    </td>
  </tr>
</table>

---

## ✨ Features
  <p align="center">
    <img src="docs/screenshots/home.png" alt="Blissful home dashboard" width="280" />
  </p>
  <em>Home dashboard — request status, recent jobs, quick actions</em>


- 🎵 **Automatic Music Downloads** - Download missing tracks from YouTube, SoundCloud, Bandcamp, and more
- 🔄 **Lidarr Integration** - Seamlessly integrates with your existing Lidarr setup
- 🎯 **High Quality Audio** - Configurable quality settings (up to 320kbps)
- 🔌 **Browser Userscript** - One-click downloads directly from Lidarr's web interface
- 🩹 **Gap-Only Album Downloads** - Manual album downloads queue only the tracks Lidarr still reports missing
- 👥 **Request System** - Let users request artists via Jellyfin/Emby/Plex authentication
  <p align="center">
    <img src="docs/screenshots/requests.png" alt="Request System" width="280" />
  </p>
  <em>Request artists via Jellyfin/Emby/Plex</em>

- 🎛️ **Audio Processing** - Normalization, format conversion, metadata embedding
- 🗺️ **Path Mapping** - Support for remote/Docker Lidarr instances
  <p align="center">
    <img src="docs/screenshots/mapping.png" alt="Path Mapping" width="280" />
  </p>
  <em>Map remote/Docker Lidarr paths</em>

- 🔁 **Failed Import Recovery** - Retry unhealthy Lidarr imports with native duration/tag verification
- 🔎 **Wanted Search** - Search missing albums and clean up stale torrents, dry-run by default
  <p align="center">
    <img src="docs/screenshots/wanted.png" alt="Wanted Search & Stale Cleanup" width="280" />
  </p>
  <em>Search missing albums; clean stale torrents (dry-run by default)</em>

- 🔍 **Source Priorities** - Configure preferred download sources and candidates per source
  <p align="center">
    <img src="docs/screenshots/sources.png" alt="Download Source Priorities" width="280" />
  </p>
  <em>Preferred sources and per-source candidates</em>

- 🏷️ **Metadata Providers** - Reorderable Spotify/Discogs/MusicBrainz and AcoustID fingerprint verification of downloads
- 🔐 **Optional YouTube login** - Embedded browser sign-in (compose `--profile youtube-login`) with automatic cookie capture
  See `docs/youtube-login.md` for setup and security notes.
- 🛡️ **403-Resilient Downloads** - Bundled Deno runtime and PO-token sidecar keep YouTube/YouTube Music working
- 📥 **Persistent Job Queue** - Downloads tab with history, live logs, automatic retries with backoff, details and cancellation
- ⚙️ **Concurrent Runs** - Two download workers; a wanted search and a stale cleanup can run at the same time
- 🎯 **Per-Track Retry** - Failed tracks are listed on the Downloads tab and can be retried individually
- ⏬ **Follow the Log** - Details open at the newest entry; scrolling up pauses following, and Jump to last resumes it
- 📱 **Compact Toast** - On mobile, tap the job toast to shrink it to a rounded square and tap again to expand
- 🧱 **Hardened Architecture** - One owner for run state, validated configuration, and CI-enforced tests to reduce regressions
- 🔐 **Optional API Security** - Bearer-token auth and restricted CORS for exposing Blissful beyond a trusted LAN
- 🚫 **Bounded Retries** - Automatic retries are capped at 5 rounds / 5 attempts per job; after the cap the job stops requeuing and keeps the reason.
- 🕰️ **Duration Two-Pass Fallback** - Tracks rejected by the primary duration tolerance are retried as a second pass against a looser fallback tolerance (`max_duration_fallback_deviation`), keeping the closest candidate.

---

## 🚀 Quick Start

### Prerequisites

- Python 3.8 or higher
- FFmpeg (for audio conversion)
- Lidarr (running and accessible)

### Installation

```bash
# 1. Clone the repository
git clone https://github.com/fkurevija/Blissful.git
cd Blissful

# 2. Install dependencies
pip install -r requirements.txt

# 3. Start Blissful
python run.py
```

The application will start on **http://localhost:7373**

---

## ⚙️ Configuration

1. **Open the web interface:** http://localhost:7373
2. **Configure Lidarr:**
   - Go to the **Lidarr** tab
   - Enter your Lidarr URL and API key
   - Click **Test Connection**
3. **Configure Download Settings:**
   - Go to the **Settings** tab
   - Choose your preferred format (MP3, FLAC, etc.)
   - Set quality (128k - 320k)
4. **Save your settings!**

---

## 🎬 Using the Userscript

### Install the Userscript

1. Install a userscript manager:
   - [Tampermonkey](https://www.tampermonkey.net/) (Chrome, Firefox, Edge, Safari)
   - [Greasemonkey](https://www.greasespot.net/) (Firefox)

2. In Blissful, go to the **Userscript** tab
3. Click **Download Userscript**
4. Your userscript manager will open - click **Install**

### Using It

1. Go to any album page in Lidarr
2. You'll see 🎵 icons next to missing tracks
3. Click an icon to download that track
4. On an artist or wanted/missing page, click 🎵 on an album row to backfill only its missing tracks
5. Blissful handles the rest automatically!

---

## 🐳 Docker

### Quick Start with Docker (Recommended)

**Build from this fork (recommended):** the included Compose file builds the
image and starts the `blissful-pot` PO-token sidecar on the same network.

```bash
git clone https://github.com/fkurevija/Blissful.git
docker compose up -d --build
```

### Docker Compose

```bash
# Clone this fork and use its Compose file: it builds the image from source
# and starts the blissful-pot PO-token sidecar on the same network.
git clone https://github.com/fkurevija/Blissful.git
docker compose up -d --build

# View logs
docker compose logs -f blissful
docker compose logs -f blissful-pot
```

**Published image:** GitHub Actions builds and pushes `fkurevija/blissful:latest`
(multi-arch: amd64 + arm64) from this fork on every push to `master` and on `v*`
tags. Once the `DOCKERHUB_TOKEN` repository secret is configured you can simply
`docker pull fkurevija/blissful:latest`. It already contains Deno and the
PO-token plugin; still start `blissful-pot` from this repo's Compose file.

### Publishing images (maintainers)

`.github/workflows/docker-publish.yml` builds `<DOCKERHUB_USERNAME>/blissful` for linux/amd64
and linux/arm64 on pushes to `master`, on `v*` tags and via `workflow_dispatch`.
Pull requests build only, without pushing. Create a Docker Hub access token with
**Read/Write** scope, then add **both** required repository secrets from a
checkout of your fork (locally, never in chat):

```bash
gh secret set DOCKERHUB_USERNAME -b "<your Docker Hub username>"
gh secret set DOCKERHUB_TOKEN -b "<your Docker Hub access token>"
```

The workflow fails fast if either secret is missing.

Tags are `latest` on `master`, plus branch/semver/SHA tags. The image contains
Deno + the PO-token plugin; run the `blissful-pot` sidecar from this repo's
Compose file.

### Build from Source (Optional)

```bash
# Clone and build locally
git clone https://github.com/fkurevija/Blissful.git

# Build the image
docker build -t blissful .

# Run the container
docker run -d -p 7373:7373 \
  -v $(pwd)/config.json:/app/config.json \
  -v $(pwd)/downloads:/app/downloads \
  --name blissful \
  blissful
```

### YouTube / YouTube Music 403s — read this first

YouTube and YouTube Music regularly return **HTTP 403** to a bare yt-dlp install. Fixing it needs two things:

1. **A JavaScript runtime** — Deno 2.x, which yt-dlp uses to solve YouTube's JS challenges.
2. **A PO-token provider** — the `blissful-pot` sidecar (`brainicism/bgutil-ytdlp-pot-provider`), which supplies the proof-of-origin tokens YouTube now expects.

**Building from this repository fixes both automatically.** The Dockerfile bakes in Deno 2.x, `yt-dlp>=2026.10.26` and `bgutil-ytdlp-pot-provider>=2.0.2`; `yt-dlp.conf` points at `/usr/local/bin/deno` and `http://blissful-pot:4416`; and `docker-compose.yml` starts the sidecar on the **same Docker network** with no published host port. Just `docker compose up -d --build` — no manual patching, no bind-mounting a patched Python file.

**Using the image published from this fork (`fkurevija/blissful:latest`)?** It already contains Deno and the PO-token plugin; just run this repo's Compose file so the `blissful-pot` sidecar is present.

**Using an older image not built from this fork?** Bootstrap the runtime once into your persistent downloads directory:

```bash
docker cp scripts/setup-ytdlp-runtime.sh blissful:/tmp/setup-ytdlp-runtime.sh
docker exec -u 0 blissful sh /tmp/setup-ytdlp-runtime.sh
```

The script is idempotent and installs Deno + the Python packages under `YT_DLP_HOME` (default `/app/downloads/pylib`) and writes a matching `yt-dlp.conf`. See [docs/getting-started.md](docs/getting-started.md) for details.

**Verify it:**

```bash
curl -s http://localhost:7373/api/health
# With the runtime update this reports:
#   "js_runtime_available": true,
#   "pot_provider_reachable": true
```

> ⚠️ PO tokens **reduce** 403s but do **not guarantee** they never happen. YouTube changes its defenses; keep yt-dlp updated and expect occasional failures to fall through to your other sources.

---

## 📚 Documentation

Comprehensive documentation is available in the **Docs** tab of the web interface:

- **📋 Overview** - Introduction and features
- **🚀 Getting Started** - Detailed installation guide
- **⚙️ Configuration** - Advanced settings and options
- **🎵 Request System** - Setting up user requests
- **🔧 Troubleshooting** - Common issues and solutions
- **🔁 Failed Imports** - Native, dry-run-by-default recovery of Lidarr failed imports
- **🔎 Wanted Search** - Search Lidarr wanted albums and clean up stale torrents
- **📥 Downloads** - Job queue, history, progress and retries

---

## 🎯 Use Cases

### Home Media Server
Download missing tracks from your music collection automatically.

### Multi-User Setup
Allow family/friends to request artists via Jellyfin/Emby authentication.

### Remote Server
Use path mapping to handle Lidarr running on a different machine or Docker.

---

## 🛠️ Technology Stack
  <p align="center">
    <img src="docs/screenshots/tools.png" alt="Tools — yt-dlp / FFmpeg management" width="280" />
  </p>
  <em>yt-dlp, FFmpeg, Deno runtime management</em>


- **Backend:** Flask (Python)
- **Download Engine:** yt-dlp
- **Audio Processing:** FFmpeg
- **Frontend:** HTML5, CSS3, JavaScript
- **Markdown Rendering:** marked.js

---

## 📁 Project Structure

```
Blissful.py           # Main application
Dockerfile            # Self-contained image (ffmpeg, Deno, yt-dlp, PO provider)
docker-compose.yml    # Blissful + blissful-pot sidecar on one network
entrypoint.sh         # Fixes bind-mount ownership, drops to PUID:PGID
requirements.txt      # yt-dlp>=2026.10.26, bgutil-ytdlp-pot-provider>=2.0.2
scripts/
├── setup-ytdlp-runtime.sh  # Bootstrap for older images without the runtime
start.bat
start.sh
UNLICENSE
yt-dlp.conf           # Deno + PO-token provider runtime options
extend/               # Modular managers
├── config_manager.py
├── download_manager.py
├── lidarr_client.py
├── auth_manager.py
└── ...
templates/            # HTML templates
└── tabs/            # Tab components
static/              # Static assets
├── css/
├── js/
└── lidarr-userscript.user.js
docs/                # Documentation
├── architecture.md
├── architecture-refactor-plan.md
├── configuration.md
├── failed-imports.md
├── getting-started.md
├── images/ui-overview.png
├── job-search-architecture.md
├── README.md
├── request-system.md
├── troubleshooting.md
├── wanted-search.md
└── youtube-login.md
downloads/           # Download directory
promo/               # Demo videos and screenshots
├── blissful.mp4
├── draganddrop.mp4
├── lidarr.mp4
└── requestspage.png
tests/               # Test suite
config.json         # Configuration file (create from config.json.example)
```

---

## ⚡ API Endpoints

### Download Track
```bash
POST /api/download-track
Content-Type: application/json

{
  "artist": "Metallica",
  "title": "Enter Sandman",
  "album": "Metallica"
}
```

### Download Album (missing tracks only)
```bash
POST /api/download-album
Content-Type: application/json

{
  "artist": "Metallica",
  "album": "Metallica",
  "album_id": 42,
  "tracks": [
    {"title": "Enter Sandman"},
    {"title": "Sad But True"}
  ]
}
```

With `album_id`, Blissful checks Lidarr's track file status and queues **only the
tracks Lidarr still reports as missing**. Tracks Lidarr has already imported are
skipped and counted in `skipped_existing`; nothing is queued when the album has no
gaps. A Lidarr lookup failure falls back to the supplied list so a manual download
still works while Lidarr is unavailable. Without `album_id`, the explicit track list
is used unchanged.

### Health Check
```bash
GET /api/health
```

### Automation endpoints

| Endpoint | Purpose |
|----------|---------|
| `GET /api/wanted` | Lidarr Wanted → Missing list (paginated server-side) |
| `GET /api/stale-torrents` | Unhealthy/stale Activity Queue records |
| `POST /api/wanted/search` | `{ "mode": "all"|"selected", "album_ids": [], "apply": false }` — dry-run by default |
| `POST /api/stale-torrents/cleanup` | `{ "record_ids": [], "apply": false }` — deletes queue entries only after import is confirmed |
| `GET /api/jobs` / `POST /api/jobs/<id>/retry` | Inspect and retry queued album downloads |
| `GET /api/wanted/status` | Feature flags and active run status |

For CLI automation use `--json-only` (or pipe the command): logs are suppressed
so the combined output is a single JSON report.

---

## 🔧 Configuration File

The `config.json` file stores all your settings:

```json
{
  "lidarr_url": "http://localhost:8686",
  "lidarr_api_key": "your-api-key",
  "output_format": "mp3",
  "quality": "320k",
  "enable_requests": true,
  "source_priorities": [
    {"name": "YouTube Music", "search": "music.youtube.com", "enabled": true},
    {"name": "SoundCloud", "search": "soundcloud.com", "enabled": true},
    {"name": "YouTube", "search": "youtube.com", "enabled": true},
    {"name": "Bandcamp", "search": "bandcamp.com", "enabled": true}
  ]
}
```

---

## 🤝 Contributing

Contributions are welcome! Here's how you can help:

1. 🐛 **Report bugs** - Open an issue with details
2. 💡 **Suggest features** - Share your ideas
3. 📝 **Improve documentation** - Help make it better
4. 🔧 **Submit pull requests** - Fix bugs or add features

---

## 🙏 Credits

**Maintained by:** [fkurevija](https://github.com/fkurevija)<br>
**Documentation:** this fork's `docs/` directory

### Built With:
- [Flask](https://flask.palletsprojects.com/) - Web framework
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) - Download engine
- [FFmpeg](https://ffmpeg.org/) - Audio conversion
- [Lidarr](https://lidarr.audio/) - Music library management

---

## 📞 Support

Need help?

- 📖 **Documentation** - Check the Docs tab in the web interface
- 🐛 **Bug Reports** - [Open an issue](https://github.com/fkurevija/Blissful/issues)
- 💬 **Questions** - [Open an issue in this fork](https://github.com/fkurevija/Blissful/issues)

---

## 🤖 AI Disclosure

Portions of this codebase, documentation, or tests were generated or refactored with the assistance of AI tools (e.g. GitHub Copilot, Claude, ChatGPT). All AI-generated outputs have been reviewed, tested, and verified by human maintainers.

## 📄 License

This project is released into the **public domain** using [The Unlicense](https://unlicense.org/).

You can copy, modify, distribute and perform the work, even for commercial purposes, all without asking permission.

See the [UNLICENSE](UNLICENSE) file for details.

**TL;DR:** Do whatever you want with this code. No warranty, no liability, no strings attached.

