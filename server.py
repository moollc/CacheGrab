#!/usr/bin/env python3
"""
CacheGrab — local Brave/Chrome cache media scanner + browser UI.

Architecture (SlopoMode-style):
  disk cache → carve audio/video/images into ./extracted → localhost UI → play/download
"""
from __future__ import annotations

import argparse
import os
import hashlib
import json
import mimetypes
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FFPROBE = shutil.which("ffprobe") or shutil.which("ffprobe.exe") or "ffprobe"
FFMPEG = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe") or "ffmpeg"

ROOT = Path(__file__).resolve().parent
EXTRACTED = ROOT / "extracted"
STATIC = ROOT / "static"
META_PATH = EXTRACTED / "index.json"

HOME = Path.home()


def default_cache_roots() -> list[Path]:
    """Browser HTTP cache dirs on macOS, Windows, and Linux (common profiles)."""
    roots: list[Path] = []
    # macOS
    roots += [
        HOME / "Library/Caches/BraveSoftware/Brave-Browser/Default/Cache/Cache_Data",
        HOME / "Library/Caches/Google/Chrome/Default/Cache/Cache_Data",
        HOME / "Library/Caches/Chromium/Default/Cache/Cache_Data",
    ]
    # Windows
    local = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData/Local"))
    roots += [
        local / "BraveSoftware/Brave-Browser/User Data/Default/Cache/Cache_Data",
        local / "Google/Chrome/User Data/Default/Cache/Cache_Data",
        local / "Chromium/User Data/Default/Cache/Cache_Data",
    ]
    # Linux
    roots += [
        HOME / ".cache/BraveSoftware/Brave-Browser/Default/Cache/Cache_Data",
        HOME / ".cache/google-chrome/Default/Cache/Cache_Data",
        HOME / ".cache/chromium/Default/Cache/Cache_Data",
        HOME / ".config/BraveSoftware/Brave-Browser/Default/Cache/Cache_Data",
        HOME / ".config/google-chrome/Default/Cache/Cache_Data",
        HOME / ".config/chromium/Default/Cache/Cache_Data",
    ]
    return roots


# Lazy: resolved at runtime so tests can monkeypatch HOME
DEFAULT_CACHE_ROOTS = None  # use default_cache_roots() in main/scan


URL_RE = re.compile(rb"https?://[^\x00-\x1f\x7f\"'<>\s]{12,400}")
MEDIA_URL_HINT = re.compile(
    rb"https?://[^\x00-\x1f\x7f\"'<>\s]*"
    rb"(?:preview|/audio/|/video/|/image|/img|\.mp3|\.m4a|\.wav|\.mp4|\.webm|\.mov|"
    rb"\.jpe?g|\.png|\.gif|\.webp|\.avif|cloudfront|storyblocks|audioblocks|videoblocks)"
    rb"[^\x00-\x1f\x7f\"'<>\s]*",
    re.I,
)

# Images: allow small Google Image Search thumbs (~encrypted-tbn can be <10KB)
KIND_MIN = {"audio": 80_000, "video": 120_000, "image": 2_500}
KIND_MAX = {"audio": 30 * 1024 * 1024, "video": 120 * 1024 * 1024, "image": 20 * 1024 * 1024}


def ensure_dirs() -> None:
    EXTRACTED.mkdir(parents=True, exist_ok=True)
    STATIC.mkdir(parents=True, exist_ok=True)


def load_meta() -> dict:
    if META_PATH.exists():
        try:
            return json.loads(META_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"items": {}}


def save_meta(meta: dict) -> None:
    META_PATH.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _mpeg_frame_len(header: bytes) -> int | None:
    if len(header) < 4:
        return None
    if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return None
    version_bits = (header[1] >> 3) & 0x03
    layer_bits = (header[1] >> 1) & 0x03
    if version_bits == 1 or layer_bits == 0:
        return None
    bitrate_idx = (header[2] >> 4) & 0x0F
    sample_idx = (header[2] >> 2) & 0x03
    padding = (header[2] >> 1) & 0x01
    if bitrate_idx in (0, 15) or sample_idx == 3:
        return None
    bitrates_v1_l3 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
    bitrates_v2_l3 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
    samples_v1 = [44100, 48000, 32000]
    samples_v2 = [22050, 24000, 16000]
    if version_bits == 3 and layer_bits == 1:
        br = bitrates_v1_l3[bitrate_idx] * 1000
        sr = samples_v1[sample_idx]
        return int(144 * br / sr) + padding
    if version_bits in (0, 2) and layer_bits == 1:
        br = bitrates_v2_l3[bitrate_idx] * 1000
        sr = samples_v2[sample_idx]
        return int(72 * br / sr) + padding
    return None


def _looks_like_mp3(data: bytes, offset: int) -> bool:
    if data[offset : offset + 3] == b"ID3":
        if len(data) < offset + 10:
            return True
        size = (
            ((data[offset + 6] & 0x7F) << 21)
            | ((data[offset + 7] & 0x7F) << 14)
            | ((data[offset + 8] & 0x7F) << 7)
            | (data[offset + 9] & 0x7F)
        )
        frame_off = offset + 10 + size
        if frame_off + 4 > len(data):
            return True
        offset = frame_off
    pos = offset
    for _ in range(3):
        if pos + 4 > len(data):
            return False
        fl = _mpeg_frame_len(data[pos : pos + 4])
        if not fl or fl < 24 or fl > 4000:
            return False
        pos += fl
    return True


def detect_media(head: bytes) -> dict | None:
    """
    Inspect the first chunk of a cache blob.
    Returns {offset, kind, ext} or None.
    Prefer images → audio → video when multiple could match (order chosen carefully).
    """
    if len(head) < 16:
        return None

    # --- Images (check early; small files) ---
    # PNG
    png = head.find(b"\x89PNG\r\n\x1a\n")
    if 0 <= png < 4096:
        return {"offset": png, "kind": "image", "ext": ".png"}
    # JPEG
    for i in range(min(len(head) - 2, 4096)):
        if head[i] == 0xFF and head[i + 1] == 0xD8 and head[i + 2] == 0xFF:
            return {"offset": i, "kind": "image", "ext": ".jpg"}
    # GIF
    for mag in (b"GIF87a", b"GIF89a"):
        g = head.find(mag)
        if 0 <= g < 4096:
            return {"offset": g, "kind": "image", "ext": ".gif"}
    # WEBP
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return {"offset": 0, "kind": "image", "ext": ".webp"}
    riff = head.find(b"RIFF")
    if 0 <= riff < 64 and head[riff + 8 : riff + 12] == b"WEBP":
        return {"offset": riff, "kind": "image", "ext": ".webp"}

    # --- Audio ---
    id3 = head.find(b"ID3")
    if 0 <= id3 < 8192 and _looks_like_mp3(head, id3):
        return {"offset": id3, "kind": "audio", "ext": ".mp3"}

    limit = min(len(head) - 1, 8192)
    for i in range(limit):
        if head[i] == 0xFF and (head[i + 1] & 0xE0) == 0xE0:
            if _looks_like_mp3(head, i):
                return {"offset": i, "kind": "audio", "ext": ".mp3"}

    for magic, ext in ((b"fLaC", ".flac"), (b"OggS", ".ogg")):
        off = head.find(magic)
        if 0 <= off < 4096:
            return {"offset": off, "kind": "audio", "ext": ext}

    if head[:4] == b"RIFF" and b"WAVE" in head[:16]:
        return {"offset": 0, "kind": "audio", "ext": ".wav"}
    if head[4:8] == b"RIFF" and b"WAVE" in head[4:20]:
        return {"offset": 4, "kind": "audio", "ext": ".wav"}

    # ftyp containers — often after Chrome cache header (offset can be hundreds–thousands)
    ftyp = head.find(b"ftyp")
    if 0 <= ftyp < 4096:
        brand = head[ftyp : ftyp + 16]
        # ISO BMFF box size is 4 bytes before 'ftyp'
        off = ftyp - 4 if ftyp >= 4 else ftyp
        if b"M4A" in brand:
            return {"offset": off, "kind": "audio", "ext": ".m4a"}
        # dash / isom / mp42 etc. → video (fragmented segments still useful to grab)
        if any(
            b in brand
            for b in (
                b"isom", b"iso2", b"iso5", b"iso6", b"mp41", b"mp42",
                b"avc1", b"dash", b"MSNV", b"ndas", b"cmfc", b"mp71",
            )
        ):
            return {"offset": off, "kind": "video", "ext": ".mp4"}
        if b"qt  " in brand:
            return {"offset": off, "kind": "video", "ext": ".mov"}
        # generic mp4 brand
        if b"mp4" in brand.lower() or brand[0:3] == b"mp4":
            return {"offset": off, "kind": "video", "ext": ".mp4"}

    # WebM / Matroska (EBML) — also after cache header sometimes
    ebml = head.find(b"\x1aE\xdf\xa3")
    if 0 <= ebml < 4096:
        return {"offset": ebml, "kind": "video", "ext": ".webm"}

    return None


def extract_urls(data: bytes) -> list[str]:
    found: list[str] = []
    chunk = data[: min(len(data), 64_000)]
    for m in MEDIA_URL_HINT.finditer(chunk):
        u = m.group(0).decode("utf-8", "replace").rstrip(".,);]")
        for cut in (
            ".mp3", ".m4a", ".wav", ".mp4", ".webm", ".mov",
            ".jpg", ".jpeg", ".png", ".gif", ".webp", ".json",
        ):
            low = u.lower()
            if cut in low:
                idx = low.find(cut)
                u = u[: idx + len(cut)]
                break
        if u not in found:
            found.append(u)
    if not found:
        for m in URL_RE.finditer(chunk[:32_000]):
            u = m.group(0).decode("utf-8", "replace")
            low = u.lower()
            if any(
                x in low
                for x in (
                    "audio", "video", "image", "img", "mp3", "mp4", "png", "jpg",
                    "preview", "cloudfront", "storyblocks", "media",
                )
            ):
                if u not in found:
                    found.append(u)
    return found[:8]


def guess_title(urls: list[str], file_hash: str, kind: str) -> str:
    for u in urls:
        base = u.rsplit("/", 1)[-1]
        base = re.sub(
            r"\.(mp3|m4a|wav|mp4|webm|mov|jpe?g|png|gif|webp|json)$",
            "",
            base,
            flags=re.I,
        )
        base = re.sub(r"_(NWM|WM)$", "", base, flags=re.I)
        base = re.sub(r"^(audioblocks|videoblocks)-", "", base, flags=re.I)
        # strip query junk if any slipped through
        base = base.split("?")[0]
        base = base.replace("-", " ").replace("_", " ")
        if len(base) > 3 and not base.startswith("http"):
            return base[:80]
    return f"{kind}-{file_hash[:10]}"


def kind_from_ext(ext: str) -> str:
    ext = (ext or "").lower()
    if ext in (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac"):
        return "audio"
    if ext in (".mp4", ".webm", ".mov", ".mkv", ".m4v"):
        return "video"
    if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp"):
        return "image"
    return "audio"


def mp4_box_types(path: Path, max_boxes: int = 16) -> list[str]:
    """Return top-level ISO-BMFF box types near start of file."""
    try:
        data = path.read_bytes()[: 2_000_000]
    except OSError:
        return []
    ftyp = data.find(b"ftyp")
    start = ftyp - 4 if ftyp >= 4 else 0
    data = data[start:]
    i = 0
    types: list[str] = []
    while i + 8 <= len(data) and len(types) < max_boxes:
        size = struct.unpack(">I", data[i : i + 4])[0]
        typ = data[i + 4 : i + 8]
        if size < 8 or size > len(data):
            types.append(typ.decode("latin1", "replace"))
            break
        types.append(typ.decode("latin1", "replace"))
        i += size
    return types


def probe_media(path: Path, kind: str) -> dict:
    """
    Check if a carved file is actually playable.
    Browser can play complete progressive MP4/WebM; most failures are
    incomplete cache segments (mdat without moov) or truncated DASH fragments.
    """
    info: dict = {
        "playable": True,
        "reason": "",
        "codecs": [],
        "duration": None,
        "structure": [],
    }
    if kind == "image":
        # light check: magic already validated at carve time
        return info
    if kind == "video":
        boxes = mp4_box_types(path)
        info["structure"] = boxes
        if boxes and "ftyp" in boxes and "moov" not in boxes and "mdat" in boxes:
            info["playable"] = False
            info["reason"] = (
                "Incomplete segment: has video data (mdat) but no index (moov). "
                "Typical of streaming/DASH cache pieces — browser cannot play alone."
            )
            return info
        if boxes and "moof" in boxes and "moov" not in boxes:
            info["playable"] = False
            info["reason"] = (
                "DASH fragment (moof/mdat) without init segment. "
                "Needs init+segments remuxed — not a full file."
            )
            return info

    if not Path(FFPROBE).is_file():
        if kind == "video" and info.get("structure") and "moov" in info["structure"]:
            return info
        return info

    try:
        r = subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-show_entries",
                "format=duration,format_name:stream=codec_type,codec_name",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        info["playable"] = False
        info["reason"] = f"ffprobe failed: {e}"
        return info

    if r.returncode != 0:
        err = (r.stderr or r.stdout or "unreadable").strip().split("\n")[-1]
        info["playable"] = False
        if "moov atom not found" in err:
            info["reason"] = (
                "Incomplete MP4 (moov atom not found). "
                "Cache only saved media data, not a full file."
            )
        else:
            info["reason"] = err[:200]
        return info

    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        info["playable"] = False
        info["reason"] = "ffprobe returned invalid JSON"
        return info

    streams = data.get("streams") or []
    codecs = []
    has_av = False
    for s in streams:
        cn = s.get("codec_name")
        ct = s.get("codec_type")
        if cn:
            codecs.append(f"{ct}:{cn}" if ct else cn)
        if ct in ("video", "audio"):
            has_av = True
    info["codecs"] = codecs
    dur = (data.get("format") or {}).get("duration")
    try:
        info["duration"] = float(dur) if dur is not None else None
    except (TypeError, ValueError):
        info["duration"] = None

    if kind == "video" and not any(c.startswith("video:") for c in codecs):
        info["playable"] = False
        info["reason"] = "No video stream found (maybe audio-only or corrupt)."
    elif kind == "audio" and not has_av and not codecs:
        info["playable"] = False
        info["reason"] = "No audio stream found."
    else:
        info["playable"] = True
        info["reason"] = ""
    return info


def remux_video(path: Path) -> dict:
    """
    Try lossless remux to a clean .mp4 (copy codecs).
    Helps browser-playable edge cases; cannot invent missing moov/init data.
    """
    if not Path(FFMPEG).is_file():
        return {"ok": False, "error": "ffmpeg not found"}
    out = path.with_name(path.stem + "_remux.mp4")
    try:
        r = subprocess.run(
            [
                FFMPEG,
                "-y",
                "-i",
                str(path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}
    if r.returncode != 0 or not out.is_file() or out.stat().st_size < 1000:
        err = (r.stderr or "").strip().split("\n")[-1]
        if out.exists():
            try:
                out.unlink()
            except OSError:
                pass
        return {"ok": False, "error": err[:240] or "remux failed"}
    probe = probe_media(out, "video")
    if not probe.get("playable"):
        try:
            out.unlink()
        except OSError:
            pass
        return {"ok": False, "error": probe.get("reason") or "remux still unplayable"}
    return {"ok": True, "filename": out.name, "path": str(out), "probe": probe}


def scan_caches(
    cache_roots: list[Path],
    *,
    max_age_hours: float | None = 72.0,
    max_files: int = 8000,
) -> dict:
    """Scan cache dirs; carve audio / video / images into EXTRACTED."""
    ensure_dirs()
    meta = load_meta()
    items: dict = meta.setdefault("items", {})
    now = time.time()
    cutoff = now - (max_age_hours * 3600) if max_age_hours else None

    min_any = min(KIND_MIN.values())
    max_any = max(KIND_MAX.values())

    candidates: list[Path] = []
    for root in cache_roots:
        if not root.is_dir():
            continue
        try:
            for p in root.iterdir():
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_size < min_any or st.st_size > max_any:
                    continue
                if cutoff and st.st_mtime < cutoff:
                    continue
                if p.name in ("the-real-index",) or p.suffix == ".db":
                    continue
                if p.parent.name == "index-dir":
                    continue
                candidates.append(p)
        except OSError as e:
            print(f"[warn] cannot read {root}: {e}", file=sys.stderr)

    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    candidates = candidates[:max_files]

    added = 0
    skipped = 0
    scanned = 0
    by_kind_added = {"audio": 0, "video": 0, "image": 0}

    for p in candidates:
        scanned += 1
        try:
            st = p.stat()
            with p.open("rb") as f:
                head = f.read(24_576)
                det = detect_media(head)
                if det is None:
                    continue
                kind = det["kind"]
                ext = det["ext"]
                off = det["offset"]
                if st.st_size > KIND_MAX[kind]:
                    continue
                f.seek(0)
                url_probe = f.read(min(st.st_size, 48_000))
                f.seek(off)
                payload = f.read()
        except OSError:
            continue

        if len(payload) < KIND_MIN[kind]:
            continue

        h = hashlib.sha256()
        h.update(struct.pack(">Q", len(payload)))
        h.update(kind.encode())
        h.update(payload[: 256 * 1024])
        if len(payload) <= 512 * 1024:
            h.update(payload[256 * 1024 :])
        else:
            h.update(payload[-64 * 1024 :])
        content_id = h.hexdigest()[:24]

        if content_id in items:
            # Keep true cache recency; don't stamp last_seen=now on every re-hit
            # (that buried new Google Images under thousands of equal timestamps).
            prev = items[content_id]
            prev["source_path"] = str(p)
            prev["source_mtime"] = max(float(prev.get("source_mtime") or 0), float(st.st_mtime))
            prev["kind"] = kind
            skipped += 1
            continue

        urls = extract_urls(url_probe)
        title = guess_title(urls, content_id, kind)
        safe = re.sub(r"[^\w\-]+", "_", title).strip("_")[:60] or content_id
        filename = f"{safe}_{content_id}{ext}"
        out_path = EXTRACTED / filename
        n = 1
        while out_path.exists():
            filename = f"{safe}_{content_id}_{n}{ext}"
            out_path = EXTRACTED / filename
            n += 1

        out_path.write_bytes(payload)
        probe = probe_media(out_path, kind) if kind in ("video", "audio") else {"playable": True}
        items[content_id] = {
            "id": content_id,
            "kind": kind,
            "title": title,
            "filename": filename,
            "ext": ext,
            "bytes": len(payload),
            "urls": urls,
            "source_path": str(p),
            "source_mtime": st.st_mtime,
            "extracted_at": now,
            "last_seen": now,
            "playable": probe.get("playable", True),
            "play_reason": probe.get("reason") or "",
            "codecs": probe.get("codecs") or [],
            "duration": probe.get("duration"),
            "structure": probe.get("structure") or [],
        }
        added += 1
        by_kind_added[kind] = by_kind_added.get(kind, 0) + 1
        flag = "" if items[content_id]["playable"] else " [unplayable]"
        print(f"[+] [{kind}]{flag} {filename}  ({len(payload)/1024:.0f} KB)  {title}")

    # backfill kind on old entries
    for it in items.values():
        if "kind" not in it:
            it["kind"] = kind_from_ext(it.get("ext", ""))

    meta["items"] = items
    meta["last_scan"] = now
    counts = {"audio": 0, "video": 0, "image": 0}
    for it in items.values():
        k = it.get("kind") or kind_from_ext(it.get("ext", ""))
        counts[k] = counts.get(k, 0) + 1

    meta["last_scan_stats"] = {
        "scanned": scanned,
        "added": added,
        "added_by_kind": by_kind_added,
        "skipped_existing": skipped,
        "total_items": len(items),
        "counts": counts,
    }
    save_meta(meta)
    return meta["last_scan_stats"]


def ensure_probe(it: dict, path: Path, meta: dict | None = None) -> dict:
    """Backfill playable flag for older library entries."""
    if it.get("kind") not in ("video", "audio"):
        it.setdefault("playable", True)
        return it
    if "playable" in it and it.get("probed"):
        return it
    probe = probe_media(path, it.get("kind") or "video")
    it["playable"] = probe.get("playable", False)
    it["play_reason"] = probe.get("reason") or ""
    it["codecs"] = probe.get("codecs") or []
    it["duration"] = probe.get("duration")
    it["structure"] = probe.get("structure") or []
    it["probed"] = True
    # persist if we have meta handle
    if meta is not None and it.get("id") in meta.get("items", {}):
        meta["items"][it["id"]].update(
            {
                "playable": it["playable"],
                "play_reason": it["play_reason"],
                "codecs": it["codecs"],
                "duration": it["duration"],
                "structure": it["structure"],
                "probed": True,
            }
        )
    return it


def items_list(
    meta: dict | None = None,
    kind: str | None = None,
    *,
    probe: bool = True,
    playable_only: bool | None = None,
) -> list[dict]:
    meta = meta or load_meta()
    items = list(meta.get("items", {}).values())
    live = []
    dirty = False
    for it in items:
        path = EXTRACTED / it["filename"]
        if not path.is_file():
            continue
        it = dict(it)
        if "kind" not in it:
            it["kind"] = kind_from_ext(it.get("ext", ""))
        if kind and it["kind"] != kind:
            continue
        if probe and it.get("kind") == "video" and not it.get("probed"):
            ensure_probe(it, path, meta)
            dirty = True
        it["play_url"] = f"/media/{urllib.parse.quote(it['filename'])}"
        it["download_url"] = f"/media/{urllib.parse.quote(it['filename'])}?download=1"
        it["bytes_h"] = _human(it.get("bytes") or path.stat().st_size)
        it["age_h"] = _age(it.get("last_seen") or it.get("extracted_at") or 0)
        if it.get("duration"):
            try:
                d = float(it["duration"])
                it["duration_h"] = f"{int(d//60)}:{int(d%60):02d}"
            except (TypeError, ValueError):
                it["duration_h"] = ""
        else:
            it["duration_h"] = ""
        if playable_only is True and not it.get("playable", True):
            continue
        if playable_only is False and it.get("playable", True):
            continue
        live.append(it)
    if dirty:
        save_meta(meta)
    # Prefer browser-cache file time (source_mtime) so "just opened in Google Images" floats up
    def _recency(x: dict) -> float:
        return float(
            x.get("source_mtime")
            or x.get("extracted_at")
            or x.get("last_seen")
            or 0
        )

    live.sort(key=_recency, reverse=True)
    return live


def counts_live() -> dict:
    c = {"audio": 0, "video": 0, "image": 0, "all": 0}
    for it in items_list():
        k = it.get("kind") or "audio"
        c[k] = c.get(k, 0) + 1
        c["all"] += 1
    return c


def _human(n: int) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _age(ts: float) -> str:
    if not ts:
        return "—"
    sec = max(0, time.time() - ts)
    if sec < 60:
        return f"{int(sec)}s ago"
    if sec < 3600:
        return f"{int(sec/60)}m ago"
    if sec < 86400:
        return f"{int(sec/3600)}h ago"
    return f"{int(sec/86400)}d ago"


class Handler(SimpleHTTPRequestHandler):
    server_version = "CacheGrab/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[http] " + (fmt % args) + "\n")

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            return self._json({"ok": True, "app": "CacheGrab", "version": "1.1"})

        if path == "/api/counts":
            return self._json(
                {"counts": counts_live(), "last_scan": load_meta().get("last_scan")}
            )

        if path == "/api/items":
            kind = (qs.get("kind") or ["audio"])[0] or "audio"
            if kind == "all":
                kind = None
            # optional limit to keep UI snappy (images can be thousands)
            try:
                limit = int((qs.get("limit") or ["0"])[0] or 0)
            except ValueError:
                limit = 0
            playable_q = (qs.get("playable") or [""])[0]
            playable_only = None
            if playable_q in ("1", "true", "yes"):
                playable_only = True
            elif playable_q in ("0", "false", "no"):
                playable_only = False
            items = items_list(kind=kind, playable_only=playable_only)
            truncated = False
            if limit > 0 and len(items) > limit:
                items = items[:limit]
                truncated = True
            return self._json(
                {
                    "items": items,
                    "counts": counts_live(),
                    "kind": kind or "all",
                    "truncated": truncated,
                    "last_scan": load_meta().get("last_scan"),
                    "ffmpeg": bool(Path(FFMPEG).is_file()),
                }
            )

        if path == "/api/remux":
            # GET /api/remux?id=...
            mid = (qs.get("id") or [""])[0]
            meta = load_meta()
            it = meta.get("items", {}).get(mid)
            if not it:
                return self._json({"ok": False, "error": "unknown id"}, 404)
            src = EXTRACTED / it["filename"]
            if not src.is_file():
                return self._json({"ok": False, "error": "file missing"}, 404)
            result = remux_video(src)
            if not result.get("ok"):
                return self._json(result, 400)
            # register remuxed file as new library item
            new_name = result["filename"]
            new_path = EXTRACTED / new_name
            content_id = hashlib.sha256(new_name.encode()).hexdigest()[:24]
            probe = result.get("probe") or probe_media(new_path, "video")
            meta["items"][content_id] = {
                "id": content_id,
                "kind": "video",
                "title": (it.get("title") or "video") + " (remux)",
                "filename": new_name,
                "ext": ".mp4",
                "bytes": new_path.stat().st_size,
                "urls": it.get("urls") or [],
                "source_path": str(src),
                "extracted_at": time.time(),
                "last_seen": time.time(),
                "playable": True,
                "play_reason": "",
                "codecs": probe.get("codecs") or [],
                "duration": probe.get("duration"),
                "structure": probe.get("structure") or [],
                "probed": True,
                "remux_of": mid,
            }
            save_meta(meta)
            return self._json({"ok": True, "id": content_id, "filename": new_name})

        if path == "/api/scan":
            raw_h = qs.get("hours", ["72"])[0]
            hours = float(raw_h) if raw_h not in ("", None) else 72.0
            max_age = None if hours <= 0 else hours
            stats = scan_caches(self.server.cache_roots, max_age_hours=max_age)  # type: ignore[attr-defined]
            return self._json(
                {
                    "ok": True,
                    "stats": stats,
                    "counts": counts_live(),
                }
            )

        if path.startswith("/media/"):
            name = urllib.parse.unquote(path[len("/media/") :])
            name = Path(name).name
            fpath = EXTRACTED / name
            if not fpath.is_file():
                self.send_error(404, "Not found")
                return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            # help browsers for carved files
            if name.endswith(".mp3"):
                ctype = "audio/mpeg"
            elif name.endswith(".m4a"):
                ctype = "audio/mp4"
            elif name.endswith(".mp4"):
                ctype = "video/mp4"
            elif name.endswith(".webm"):
                ctype = "video/webm"
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            if qs.get("download"):
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            else:
                self.send_header("Content-Disposition", f'inline; filename="{name}"')
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return

        if path in ("/", ""):
            self.path = "/index.html"
        return SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/scan":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                body = {}
            hours = body.get("hours", 72)
            try:
                hours_f = float(hours) if hours is not None else 72.0
            except (TypeError, ValueError):
                hours_f = 72.0
            max_age = None if hours_f <= 0 else hours_f
            stats = scan_caches(
                self.server.cache_roots,  # type: ignore[attr-defined]
                max_age_hours=max_age,
            )
            return self._json(
                {
                    "ok": True,
                    "stats": stats,
                    "counts": counts_live(),
                }
            )
        self.send_error(404)


def main() -> None:
    ap = argparse.ArgumentParser(description="CacheGrab — browser cache media → local UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9877)
    ap.add_argument("--scan-on-start", action="store_true", default=True)
    ap.add_argument("--no-scan-on-start", action="store_true")
    ap.add_argument("--hours", type=float, default=72, help="Only scan cache files newer than this")
    ap.add_argument("--cache", action="append", default=[], help="Extra Cache_Data directory")
    args = ap.parse_args()

    ensure_dirs()
    roots = [Path(p) for p in args.cache] if args.cache else []
    roots.extend(default_cache_roots())
    seen = set()
    cache_roots = []
    for r in roots:
        key = str(r.resolve()) if r.exists() else str(r)
        if key in seen:
            continue
        seen.add(key)
        cache_roots.append(r)

    if not args.no_scan_on_start and args.scan_on_start:
        print("Scanning browser caches (audio + video + images)…")
        stats = scan_caches(cache_roots, max_age_hours=args.hours)
        print(
            f"Scan done: scanned={stats['scanned']} added={stats['added']} "
            f"by_kind={stats.get('added_by_kind')} total={stats['total_items']} "
            f"counts={stats.get('counts')}"
        )

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.cache_roots = cache_roots  # type: ignore[attr-defined]
    print(f"CacheGrab running at http://{args.host}:{args.port}/")
    print(f"Extracted files: {EXTRACTED}")
    print("Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
