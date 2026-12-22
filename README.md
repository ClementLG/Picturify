<h1 align="center">Picturify</h1>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-blue.svg" alt="Python">
  <img src="https://img.shields.io/badge/-Flask-grey?style=flat&logo=flask" alt="Flask">
  <img src="https://img.shields.io/badge/-Docker-grey?logo=docker" alt="Docker">
  <a href="https://github.com/ClementLG/Picturify/blob/main/LICENSE">
    <img src="https://img.shields.io/github/license/ClementLG/Picturify" alt="License">
  </a>
</p>

<p align="center">
  <a href="https://www.buymeacoffee.com/clementlg">
    <img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" alt="Buy Me A Coffee">
  </a>
</p>

---

**Picturify** is a self-hosted, privacy-first web application for inspecting, auditing, editing, fuzzing, watermarking, and **losslessly stripping** photo metadata (**EXIF, Adobe XMP, IPTC, GPS, and embedded thumbnails**).

Built with **Flask** and **Bulma** with 100% self-hosted frontend assets (zero external CDNs or tracking), it supports both single-photo inspection and multi-file batch workflows without degrading image quality.

<p align="center">
  <img src="imgs/demo/home.png" alt="Home Screen" width="45%">
  <img src="imgs/demo/edition.png" alt="Edition Screen" width="45%">
</p>

## Features

### Lossless Processing & Broad Format Support
*   **Bit-for-Bit Lossless Metadata Ops**: Strips, edits, filters, and fuzzes metadata directly at the container level on **JPEG, PNG, and WebP** (at `IMAGE_QUALITY=100`) without decoding or re-encoding pixels.
*   **Color & Quality Preservation**: Preserves **ICC color profiles**, alpha transparency, and visual EXIF orientation automatically.
*   **Complete Cross-Container Scrubbing**: Synchronizes deletions across **EXIF, Adobe XMP, and IPTC** (including Lightroom `CreatorTool` / edit history and embedded EXIF thumbnails) so ghost tags never reappear in Windows Explorer or macOS.
*   **Wide Format Support**: **JPEG, PNG, WebP, AVIF, HEIC/HEIF, TIFF**, plus pure-Python camera **RAW** extraction (**CR3, CR2, DNG, NEF, ARW, ORF, RW2, RAF, PEF**).

### Privacy, Inspection & Editing
*   **Visual Privacy Audit**: Automatic `0–100` privacy score highlighting GPS leaks, camera/lens serial numbers, Lightroom XMP history, IPTC records, and embedded thumbnails, with 1-click sensitive risk cleanup.
*   **Detailed XMP & IPTC Inspector**: Inspect and strip Adobe XMP (`CreatorTool`, RAW filename, develop settings count, edit history) and IPTC/Photoshop fields individually.
*   **GPS Location Fuzzing**: Cryptographically shifts GPS coordinates within a chosen radius (`1–25 km`), strips secondary high-precision GPS tags (altitude, timestamp, bearing, speed) and XMP GPS data, with a live radius preview on Leaflet.
*   **Interactive Metadata Viewer & Editor**: Instant tag search filter, selective tag deletion, inline EXIF editor, custom tag addition, and clickable/draggable Leaflet geolocation map.
*   **Advanced Watermarking with Live Preview**: Text and/or transparent PNG/WebP logo overlay, custom color with auto-contrast drop shadow, opacity, size presets, diagonal tiled mosaic mode, and real-time HiDPI `<canvas>` preview.
*   **Smart & Custom Templates (JSON Import/Export)**: Built-in modes (`Flickr`, `Photography`, `Privacy`) plus browser-saved custom metadata templates with JSON import/export, usable on single photos and batches.

### Batch Processing & Resilient Uploads
*   **Chunked Resumable Uploads**: Drag & drop multiple photos with 2 MB chunked transfers, progress bar, cancel support, and automatic exponential-backoff retries for slow or unstable connections.
*   **Batch Actions & ZIP Export**: Purify, fuzz GPS, or apply built-in/custom templates across an entire batch in parallel, then download everything in a single ZIP archive.

### Security & Multi-User Operations
*   **Privacy by Design**: Session-isolated private storage (`UPLOAD_FOLDER` outside `static/`), strict IDOR ownership checks, `Cache-Control: no-store` on all dynamic/photo routes, and zero third-party CDNs.
*   **Hardened Web Stack**: Strict nonce-based Content Security Policy (`script-src 'self' 'nonce-...'`), CSRF protection, `X-Frame-Options: DENY`, `COOP`/`CORP`, `Permissions-Policy`, HSTS, anti-decompression-bomb cap (`50 MP`), per-IP sliding-window rate limiting, and non-root Docker execution (`cap_drop: ALL`, `no-new-privileges`).
*   **Smart Concurrent Auto-Cleanup**: Deterministic background sweeper daemon (multi-worker safe) with sliding idle TTL (`FILE_TTL_MINUTES`), activity-aware keepalive, active-user eviction grace period, and fair-share per-session storage quotas.
*   **Light & Dark UI**: Clean responsive interface with automatic system dark-mode detection and Gzip-compressed static assets.

---

## Configuration

Copy `.env.example` to `.env` and adjust as needed:

```bash
cp .env.example .env
```

Key environment variables (see [.env.example](.env.example) for the full list):

| Variable | Description | Default |
| :--- | :--- | :--- |
| `FLASK_ENV` | `production` (Gunicorn) or `development` (Flask debug) | `production` |
| `SECRET_KEY` | Strong random hex key for signed sessions & CSRF | Auto-generated locally |
| `FORCE_HTTPS` | Enforce HTTPS redirect & HSTS (enable behind TLS proxy) | `false` |
| `SESSION_COOKIE_SECURE` | Mark session cookies as `Secure` | Same as `FORCE_HTTPS` |
| `PROXY_FIX_COUNT` | Trusted reverse proxies in front of app (`1` for Nginx/Traefik, `0` direct) | `0` |
| `MAX_UPLOAD_MB` | Maximum size of a single uploaded file (MB) | `150` |
| `MAX_BATCH_SIZE` | Maximum files per batch | `10` |
| `MAX_IMAGE_PIXELS` | Decompression-bomb pixel limit | `50000000` |
| `STORAGE_MAX_MB` | Global disk budget before LRU eviction (MB) | `500` |
| `STORAGE_MAX_FILES` | Global max stored files before LRU eviction | `100` |
| `SESSION_MAX_MB` | Fair-share storage budget per user session (MB) | `150` |
| `FILE_TTL_MINUTES` | Sliding idle TTL before auto-deletion (minutes) | `5` |
| `CLEANUP_INTERVAL_SECONDS` | Background sweeper cadence (seconds) | `60` |
| `RATE_LIMIT_ENABLED` | Enable per-IP sliding-window rate limiting | `true` |
| `IMAGE_QUALITY` | Default output quality (`100` = true lossless container ops) | `100` |
| `IMAGE_SUBSAMPLING` | JPEG chroma subsampling when compressing (`0`=4:4:4, `2`=4:2:0) | `0` |

> **Production note:** Generate a strong secret key with `python -c "import secrets; print(secrets.token_hex(32))"` and set `FORCE_HTTPS=true`, `SESSION_COOKIE_SECURE=true`, and `PROXY_FIX_COUNT=1` when exposing Picturify on the internet behind a reverse proxy.

---

## Installation

### Docker — Production (Recommended)

```bash
git clone https://github.com/ClementLG/Picturify.git
cd Picturify
cp .env.example .env
# Edit .env with your SECRET_KEY and production settings
docker compose up -d --build
```

### Docker — Development (Live Reload)

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Access the application at `http://127.0.0.1:5000`.

### Manual Setup (Python 3.11+)

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
FLASK_ENV=development python run.py
```

---

## REST API

Stateless endpoints (temporary files are purged immediately after processing):

*   `GET /api/v1/health` — Health check (`{"status": "ok"}`).
*   `POST /api/v1/analyze` — Multipart `image` upload; returns JSON with image dimensions/ICC, EXIF, XMP, IPTC, GPS coordinates, and Privacy Audit score.
*   `POST /api/v1/purify` — Multipart `image` upload (optional `quality=1..100`, default `100` lossless); returns the purified image binary with its real MIME type.

```bash
curl -F "image=@photo.jpg" http://127.0.0.1:5000/api/v1/analyze
curl -F "image=@photo.jpg" http://127.0.0.1:5000/api/v1/purify -o purified.jpg
```

---

## Running Tests

```bash
python tests/run_tests.py
```

---

## License

This project is licensed under the [GPLv3 License](LICENSE).
