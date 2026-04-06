# 📻 Radio-Shack

**A professional-grade Internet radio broadcasting platform built in Python.**

Radio-Shack is a fully modular, production-ready system for managing live and
pre-recorded audio streams, encoding in multiple formats, scheduling content,
and distributing to global listeners with minimal latency.

---

## Feature Overview

| Module | Features |
|--------|----------|
| **Audio Input** | File (MP3/WAV/FLAC/OGG/AAC), Live mic, Remote HTTP/Icecast feeds |
| **DSP Pipeline** | Noise gate → Normaliser → Compressor → 3-band EQ → Limiter |
| **Encoding** | PCM passthrough, MP3 (lameenc), Opus, AAC (via ffmpeg) |
| **Streaming** | Built-in HTTP server, Icecast source client, HLS segment writer |
| **Scheduling** | Cron-style show scheduling, override stack, jingle insertion |
| **AI Automation** | TF-IDF recommendations, targeted ad insertion, quality monitor |
| **Payments** | Bitcoin Lightning Network via LNbits, LND, or mock mode |
| **Analytics** | Top tracks, listener sessions, bandwidth, revenue dashboards |
| **GUI** | PyQt6/PySide6 dark dashboard — VU meter, waveform, live controls |
| **Database** | SQLAlchemy (SQLite default, PostgreSQL ready), JSON fallback |

---

## Quick Start

### 1 — Install dependencies

```bash
# Clone / unzip the project
cd Radio-Shack

# Create a virtual environment (recommended)
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# Install Python packages
pip install -r requirements.txt

# Install ffmpeg (required for MP3/AAC/remote feeds)
# Ubuntu/Debian:
sudo apt install ffmpeg

# macOS:
brew install ffmpeg
```

### 2 — Launch the GUI

```bash
python main.py
```

The dashboard will open.  Click **GO LIVE** to start broadcasting.
Point any HTTP streaming client (VLC, foobar2000, browser) at:

```
http://localhost:8000/live
```

### 3 — Headless broadcast (server / CI)

```bash
python main.py --headless
```

### 4 — Demo mode (no real audio required)

```bash
python main.py --demo
```

All audio sources are replaced with silence.  Useful for testing the
streaming pipeline, dashboard, and payment flows without hardware.

### 5 — Scan a music directory

```bash
python main.py --scan-dir /path/to/your/music
```

Recursively finds all audio files, builds a `default` playlist, and launches.

---

## Configuration

All settings live in `config/settings.yaml`.  The file is extensively commented.
Every value can also be set via environment variable:

```bash
# Syntax: RS_<SECTION>__<KEY>=value
RS_STREAMING__HTTP_PORT=9000
RS_AUDIO_PROCESSING__CODEC=mp3
RS_MICROPAYMENTS__ENABLED=true
RS_AUDIO_PROCESSING__BITRATE_KBPS=192
```

### Key settings

```yaml
streaming:
  http_port: 8000           # Listener port
  mounts:
    - name: "/live"         # http://host:8000/live
    - name: "/hq"           # http://host:8000/hq

audio_processing:
  codec: "mp3"              # pcm | mp3 | opus | aac
  bitrate_kbps: 128

micropayments:
  enabled: true
  backend: "lnbits"
  lnbits_url: "https://your-lnbits.instance"
  lnbits_api_key: "your_api_key"
```

---

## Project Structure

```
Radio-Shack/
├── main.py               Entry point — CLI arg parsing + launch
├── core.py               Central orchestrator — lifecycle, broadcast loop
├── audio_input.py        Audio ingestion (file / mic / remote)
├── audio_processing.py   DSP chain: gate → norm → comp → EQ → limit → encode
├── streaming.py          HTTP server, Icecast client, HLS writer
├── playlist_manager.py   Playlist CRUD, scheduling, jingle insertion
├── ai_automation.py      Recommendations, ad engine, quality monitor
├── micropayments.py      Lightning Network invoice / subscription engine
├── db.py                 SQLAlchemy persistence + JSON fallback
├── gui.py                PyQt6/PySide6 dashboard
├── utils.py              Logging, config, helpers, event bus
│
├── config/
│   └── settings.yaml     Master configuration
│
├── playlists/
│   ├── default.json      Default playlist
│   └── jazz_evening.json Example jazz playlist
│
├── templates/
│   ├── schedule_template.json  Cron-style scheduling template
│   └── ai_params.json          AI automation parameters
│
├── tests/
│   └── test_radio_shack.py     Comprehensive unit test suite
│
├── logs/                       Auto-created on first run
├── requirements.txt
└── README.md
```

---

## Streaming Protocols

### Built-in HTTP (Icecast-compatible)

No external software required.  Listeners connect directly:

```
http://your-server:8000/live
http://your-server:8000/hq
```

Works with VLC, foobar2000, Winamp, MPD, and any ICY-compatible client.

### Push to external Icecast server

```yaml
streaming:
  icecast:
    enabled: true
    host: "icecast.example.com"
    port: 8000
    mount: "/radio-shack"
    password: "your_source_password"
```

### HLS (Apple HTTP Live Streaming)

```yaml
streaming:
  hls:
    enabled: true
    output_dir: "/var/www/html/hls"
    segment_duration_s: 6.0
```

Serve `/var/www/html/hls/playlist.m3u8` via nginx / Apache.
Compatible with Safari, iOS, hls.js, Video.js.

---

## Playlist Management

### JSON format

```json
{
  "name": "my_playlist",
  "mode": "sequential",
  "repeat": true,
  "tracks": [
    {
      "title": "My Track",
      "artist": "The Artist",
      "source": "/music/track.mp3",
      "input_type": "FILE",
      "duration_s": 210.0,
      "tags": { "genre": "electronic", "bpm": 128 }
    }
  ]
}
```

Place JSON files in the `playlists/` directory — they are loaded automatically.

### M3U format

Standard `#EXTM3U` playlists are also supported.  Place `.m3u` files in the
`playlists/` directory.

### Playlist modes

| Mode | Description |
|------|-------------|
| `sequential` | Play tracks in order, repeat when exhausted |
| `shuffle` | Randomise order, re-shuffle when exhausted |
| `weighted` | Higher-weighted tracks appear more frequently |

---

## Show Scheduling

Edit `templates/schedule_template.json` or use the GUI's SCHEDULE tab:

```json
{
  "name": "Morning Drive",
  "playlist_name": "default",
  "cron_expr": "0 6 * * 1-5",
  "duration_minutes": 180,
  "priority": 5
}
```

`cron_expr` uses standard 5-field cron syntax.  Install `croniter` for full
support; without it, only `"0 HH * * *"` daily patterns are supported.

---

## Bitcoin / Lightning Payments

Radio-Shack integrates with the Lightning Network for:
- **Subscriptions** — monthly / annual / lifetime access tiers
- **Donations** — listener-initiated one-time payments
- **Revenue tracking** — per-show breakdown in the Analytics tab

### LNbits setup (recommended for self-hosting)

1. Deploy [LNbits](https://lnbits.com) or use a hosted instance.
2. Create a wallet and copy the Invoice/read key.
3. Update `config/settings.yaml`:

```yaml
micropayments:
  enabled: true
  backend: "lnbits"
  lnbits_url: "https://legend.lnbits.com"
  lnbits_api_key: "your_invoice_key"
```

### Mock mode (development)

```yaml
micropayments:
  enabled: true
  backend: "mock"   # Invoices auto-pay after 5 seconds
```

---

## DSP Pipeline Details

```
Raw PCM frame (float32)
       │
       ▼
  [Noise Gate]       Attenuates < −60 dBFS to remove hiss
       │
       ▼
  [Normaliser]       Adaptive gain targeting −14 LUFS (EBU R128)
       │
       ▼
  [Compressor]       4:1 ratio, −18 dB threshold, 5 ms attack
       │
       ▼
  [3-band EQ]        Low shelf / Mid peak / High shelf (optional)
       │
       ▼
  [Limiter]          Hard ceiling at −1 dBFS — prevents clipping
       │
       ▼
  [Encoder]          PCM → MP3 / Opus / AAC bytes
       │
       ▼
  StreamingServer    Fan-out to all connected listeners
```

All parameters are adjustable live via the **PROCESSING** tab without
restarting the broadcast.

---

## Running Tests

```bash
# With pytest (recommended)
pip install pytest pytest-cov
pytest tests/ -v

# Or via main.py
python main.py --test

# With coverage report
pytest tests/ --cov=. --cov-report=html
```

---

## Production Deployment

### systemd service

```ini
[Unit]
Description=Radio-Shack Internet Radio
After=network.target

[Service]
Type=simple
User=radio
WorkingDirectory=/opt/radio-shack
ExecStart=/opt/radio-shack/.venv/bin/python main.py --headless
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

### nginx reverse proxy (for HLS / HTTP streams)

```nginx
server {
    listen 80;
    server_name radio.example.com;

    location /live {
        proxy_pass http://127.0.0.1:8000/live;
        proxy_buffering off;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /hls/ {
        root /var/www;
        add_header Cache-Control "no-cache";
        add_header Access-Control-Allow-Origin "*";
    }
}
```

### PostgreSQL (production database)

```yaml
database:
  url: "postgresql+psycopg2://radio:password@localhost/radio_shack"
```

```bash
pip install psycopg2-binary
```

---

## Architecture Notes

- **Thread model**: One background `BroadcastLoop` thread drives the entire
  audio pipeline.  The HTTP server runs its own thread per connection.
  The GUI runs on the main thread with Qt timers for periodic updates.
  All shared state is protected by `threading.RLock`.

- **Frame-based processing**: Audio is processed in 2048-sample chunks
  (~46 ms at 44.1 kHz).  This gives low latency while keeping DSP
  overhead manageable.

- **Graceful degradation**: Every optional dependency (soundfile, pydub,
  sounddevice, scikit-learn, lameenc, PyYAML) has a fallback.  The
  platform will run in reduced-capability mode if libraries are absent,
  rather than crashing.

- **Hot-reloading**: DSP parameters, codec settings, and AI aggressiveness
  can all be changed at runtime from the GUI without restarting the broadcast.

---

## Licence

MIT — use freely for personal and commercial radio broadcasting.

---

*Built with Python 3.11+ · SQLAlchemy · NumPy · PyQt6 · Lightning Network*
