# 🎵 Blissful - Lidarr Music Downloader

A hardened fork of Blissful that keeps Lidarr libraries full: automatic gap-fill from YouTube Music, SoundCloud, YouTube and Bandcamp, with 403 mitigation, wanted-album search, stale-torrent cleanup, failed-import recovery, and an observable job queue.

Blissful is a Flask microservice that fills missing tracks in a Lidarr library by searching configurable sources (YouTube Music, SoundCloud, YouTube and Bandcamp by default; Spotify, Discogs and MusicBrainz for metadata, AcoustID for fingerprint verification) and importing them with FFmpeg processing and Lidarr-compatible naming. This fork adds what upstream lacks: a self-contained Deno + PO-token runtime that fights YouTube/YouTube Music 403s, a CI-published multi-arch image, a Wanted Search tab with a dry-run-by-default Lidarr-first cascade into Blissful gap-fill, stale-torrent cleanup driven strictly by Lidarr's Activity Queue, native failed-import recovery with duration/tag verification, and persistent job history with live logs, retries, cancellation and failure reasons. Optional bearer-token auth makes it safe to expose beyond a trusted LAN.

![Version](https://img.shields.io/badge/version-1.0.0-blue.svg)
![Python](https://img.shields.io/badge/python-3.8+-green.svg)
![License](https://img.shields.io/badge/license-Unlicense-blue.svg)
![Docker](https://img.shields.io/badge/docker-build%20from%20source-blue?logo=docker)

> **About this fork:** This project is a fork of [Angablade/Blissful](https://github.com/Angablade/Blissful), created to implement standing roadmap items from the upstream project and add a number of my own desired features. It is maintained independently and is not affiliated with the upstream author.

---

## 📸 Screenshots & Videos

### 🎬 Demo Videos

<table>
  <tr>
    <td width="50%">
      <h4>Blissful Interface Overview</h4>
      <a href="../promo/blissful.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>Complete walkthrough of the Blissful interface and features</i></p>
    </td>
    <td width="50%">
      <h4>Lidarr Integration Demo</h4>
      <a href="../promo/lidarr.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>See how Blissful integrates seamlessly with Lidarr</i></p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h4>Drag & Drop Source Priority</h4>
      <a href="../promo/draganddrop.mp4">
        <img src="https://img.shields.io/badge/▶️-Watch_Demo-blue?style=for-the-badge" alt="Watch Demo">
      </a>
      <p><i>Easily customize download source priorities</i></p>
    </td>
    <td width="50%">
      <h4>Request System</h4>
      <img src="../promo/requestspage.png" alt="Request Page Screenshot" width="100%">
      <p><i>User-friendly request page for music requests</i></p>
    </td>
  </tr>
</table>

---

## ✨ Features

- 🎵 **Automatic Music Downloads** - Download missing tracks from YouTube, SoundCloud, Bandcamp, and more
- 🔄 **Lidarr Integration** - Seamlessly integrates with your existing Lidarr setup
- 🎯 **High Quality Audio** - Configurable quality settings (up to 320kbps)
- 🔌 **Browser Userscript** - One-click downloads directly from Lidarr's web interface
- 🩹 **Gap-Only Album Downloads** - Manual album downloads queue only the tracks Lidarr still reports missing
- 👥 **Request System** - Let users request artists via Jellyfin/Emby/Plex authentication
- 🎛️ **Audio Processing** - Normalization, format conversion, metadata embedding
- 🗺️ **Path Mapping** - Support for remote/Docker Lidarr instances
- 🔁 **Failed Import Recovery** - Retry unhealthy Lidarr imports with native duration/tag verification
- 🔎 **Wanted Search** - Search missing albums and clean up stale torrents, dry-run by default
- **🧱 Architecture** - Module boundaries, run-state ownership and invariants
- 🔍 **Source Priorities** - Configure preferred download sources and candidates per source
- 🏷️ **Metadata Providers** - Reorderable Spotify/Discogs/MusicBrainz and AcoustID fingerprint verification of downloads
- 🔐 **Optional YouTube login** - Embedded browser sign-in (compose `--profile youtube-login`) with automatic cookie capture
  See `docs/youtube-login.md` for setup and security notes.
- 🛡️ **403-Resilient Downloads** - Bundled Deno runtime and PO-token sidecar keep YouTube/YouTube Music working
- 📥 **Persistent Job Queue** - Downloads tab with history, live logs, automatic retries with backoff, details and cancellation
- ⚙️ **Concurrent Runs** - Two download workers; a wanted search and a stale cleanup can run at the same time
- 🎯 **Per-Track Retry** - Failed tracks are listed on the Downloads tab and can be retried individually
- ⏬ **Follow the Log** - Details open at the newest entry; scrolling up pauses following, and Jump to last resumes it
- 📱 **Compact Toast** - On mobile, tap the job toast to shrink it to a rounded square and tap again to expand
- 🧭 **Sticky Table Headers** - Column labels stay visible while scrolling the Downloads, Wanted and in-app documentation tables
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
4. Blissful handles the rest automatically!

---

## 🐳 Docker

### Quick Start with Docker (Recommended)

**Build from this fork (recommended):** the included Compose file builds the
image and starts the `blissful-pot` PO-token sidecar on the same network. CI also
publishes `fkurevija/blissful:latest` from this fork, which has the same runtime
baked in.

```bash
git clone https://github.com/fkurevija/Blissful.git
cd Blissful/Blissful
docker compose up -d --build
```

### Docker Compose

```bash
# Download docker-compose.yml from the repository
# Or use this configuration:

services:
  blissful:
    build: .
    container_name: blissful
    ports:
      - "7373:7373"
    volumes:
      - ./config.json:/app/config.json
      - ./downloads:/app/downloads
      - ./yt-dlp.conf:/app/downloads/yt-dlp.conf:ro
    restart: unless-stopped
  blissful-pot:
    image: brainicism/bgutil-ytdlp-pot-provider:latest
    container_name: blissful-pot
    restart: unless-stopped

# Start the container
docker-compose up -d

# View logs
docker-compose logs -f blissful
```

### Build from Source (Optional)

```bash
# Clone and build locally
git clone https://github.com/fkurevija/Blissful.git
cd Blissful

# Build the image
docker build -t blissful .

# Run the container
docker run -d -p 7373:7373 \
  -v $(pwd)/config.json:/app/config.json \
  -v $(pwd)/downloads:/app/downloads \
  --name blissful \
  blissful
```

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

## 📥 Wanted Search & Downloads

The **Wanted** tab can search Lidarr's missing albums and cascade failed searches
into Blissful's own yt-dlp bridge, or gap-fill stale torrents directly. Actions
are dry-run by default. A short toast shows progress and links to the **Downloads**
tab, where you can inspect the job queue/history, see failure reasons and retry
jobs. See [wanted-search.md](wanted-search.md) and
[failed-imports.md](failed-imports.md).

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

- **Backend:** Flask (Python)
- **Download Engine:** yt-dlp
- **Audio Processing:** FFmpeg
- **Frontend:** HTML5, CSS3, JavaScript
- **Markdown Rendering:** marked.js

---

## 📁 Project Structure

```
Blissful/
├── Blissful.py           # Main application
├── extend/               # Modular managers
│   ├── config_manager.py
│   ├── download_manager.py
│   ├── lidarr_client.py
│   ├── auth_manager.py
│   └── ...
├── templates/            # HTML templates
│   └── tabs/            # Tab components
├── static/              # Static assets
│   ├── css/
│   ├── js/
│   └── lidarr-userscript.user.js
├── docs/                # Documentation
├── downloads/           # Download directory
└── config.json         # Configuration file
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
