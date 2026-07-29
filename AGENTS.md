# CacheGrab — agent notes

## What this is

Local Python server + static UI. Scans browser HTTP disk cache, carves media into `extracted/`, serves `http://127.0.0.1:9877/`.

## Run

```bash
python3 server.py --no-scan-on-start --port 9877
# or
./run-bg.sh
```

Health: `GET /api/health`  
Scan: `POST /api/scan` JSON `{"hours": 24}`  
List: `GET /api/items?kind=audio|video|image&limit=50`

## Rules

- Do not commit `extracted/`, logs, or pid files.
- Do not hard-code user home directories in new code; use `Path.home()` / env / `--cache`.
- Commits: plain English subject only (no `feat:` / `fix:` prefixes). See workspace hooks if present.
- Prefer stdlib; keep zero required pip deps unless the maintainer agrees.

## Done when

- `python3 -m py_compile server.py` succeeds
- `GET /api/health` returns ok while server runs
