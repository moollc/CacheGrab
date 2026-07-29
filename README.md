# CacheGrab

Local kit: scan **Brave / Chrome / Chromium** disk cache, carve **audio · video · images**, preview in a localhost UI, download.

No cloud account. No media ships with this repo — it only reads *your* browser cache after you browse.

## Requirements

- **Python 3.9+** (stdlib only — no `pip install`)
- Optional: **ffmpeg / ffprobe** on `PATH` (video playability probes + remux button)
- Browser that has already loaded media (so cache entries exist)

## Quick start

### macOS / Linux

```bash
cd CacheGrab
chmod +x run-bg.sh start.command
./run-bg.sh
```

Open **http://127.0.0.1:9877/**

Or foreground:

```bash
python3 server.py
```

### Windows

```bat
start.bat
```

Or:

```bat
python server.py --port 9877
```

## Usage

1. Open / play media in Brave or Chrome (previews, image search, etc.).
2. In CacheGrab: **Scan cache** (or leave the page open — it auto-scans about every 20s).
3. Use tabs **Audio · Video · Images**.
4. Play and **Download**.

Extracted files land in `extracted/` (gitignored).

## CLI

```bash
python3 server.py --host 127.0.0.1 --port 9877
python3 server.py --no-scan-on-start
python3 server.py --hours 24
python3 server.py --cache /path/to/Cache_Data
```

Environment:

- `CACHEGRAB_PORT` — default `9877`

## Notes

- **Incomplete video** (DASH fragments, `mdat` without `moov`) cannot play in a browser alone; the UI flags them. ffmpeg remux only helps when a real container index exists.
- Default cache roots cover common macOS / Windows / Linux profiles; pass `--cache` for custom paths.
- Temp / evaluation use of previews is your responsibility; license commercial stock when you ship finals.

## License

MIT — see [LICENSE](LICENSE).

## Credits

Maintained by **[moollc](https://github.com/moollc)**.
