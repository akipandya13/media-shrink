"""
Core media compression engine.

Design goals:
  * Walk a source tree one file at a time, classify each file, and only touch
    what the caller asked for (MPEG-4 video by default).
  * Preserve resolution and perceptual quality; shrink bytes.
  * Never destroy anything: sources are opened read-only, output goes elsewhere,
    and if a re-encode comes out larger than the original we keep the original.
  * Stream progress back to a callback so a UI can follow along.

Usable standalone:
    python -m app.compressor /data/input /data/output --scope video --crf 24
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Iterable, Optional

# --------------------------------------------------------------------------
# File type tables
# --------------------------------------------------------------------------

VIDEO_EXT = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".flv",
    ".mpg", ".mpeg", ".m2ts", ".ts", ".3gp", ".ogv", ".mts", ".vob",
}
IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".gif",
    ".heic", ".heif", ".avif",
}
AUDIO_EXT = {
    ".mp3", ".aac", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".opus",
    ".wma", ".aiff", ".aif",
}

# ffprobe reports every member of the ISO base media family under this name.
MPEG4_FORMATS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}
MPEG4_EXT = {".mp4", ".m4v", ".m4a", ".mov"}

SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", ".mediashrink.json"}

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass
class Settings:
    # --- what to touch ---------------------------------------------------
    do_video: bool = True
    mpeg4_only: bool = True          # video pass limited to MPEG-4 containers
    do_image: bool = False
    do_audio: bool = False
    copy_others: bool = False        # untouched files are copied through

    # --- video -----------------------------------------------------------
    video_codec: str = "h265"        # h264 | h265 | av1 | vp9
    crf: int = 26                    # lower = better quality, bigger file
    preset: str = "slow"             # x264/x265 speed<->efficiency dial
    max_edge: int = 0                # 0 = keep native resolution
    fps_cap: int = 0                 # 0 = keep native frame rate
    video_audio_codec: str = "aac"   # aac | opus | copy
    video_audio_bitrate: str = "128k"

    # --- images ----------------------------------------------------------
    image_format: str = "keep"       # keep | jpeg | webp | avif
    image_quality: int = 82
    image_max_edge: int = 0
    strip_metadata: bool = True

    # --- audio -----------------------------------------------------------
    audio_codec: str = "aac"         # aac | mp3 | opus
    audio_bitrate: str = "128k"

    # --- behaviour -------------------------------------------------------
    keep_original_if_bigger: bool = True
    overwrite_existing: bool = False
    min_gain_percent: float = 2.0    # below this, keep the original instead
    workers: int = 1

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        fields = {f for f in cls.__dataclass_fields__}
        clean = {k: v for k, v in (data or {}).items() if k in fields}
        s = cls(**clean)
        s.crf = max(0, min(63, int(s.crf)))
        s.image_quality = max(1, min(100, int(s.image_quality)))
        s.workers = max(1, min(8, int(s.workers)))
        return s


@dataclass
class FileInfo:
    rel: str
    size: int
    kind: str            # video | image | audio | other
    ext: str
    mpeg4: bool = False
    duration: float = 0.0
    width: int = 0
    height: int = 0
    codec: str = ""


@dataclass
class Result:
    rel: str
    kind: str
    action: str          # compressed | copied | skipped | failed | cancelled
    in_bytes: int = 0
    out_bytes: int = 0
    seconds: float = 0.0
    out_rel: str = ""
    detail: str = ""

    @property
    def saved(self) -> int:
        return max(0, self.in_bytes - self.out_bytes)


# --------------------------------------------------------------------------
# ffmpeg helpers
# --------------------------------------------------------------------------

_encoder_cache: Optional[set] = None


def available_encoders() -> set:
    """Which encoders this ffmpeg build actually has, cached."""
    global _encoder_cache
    if _encoder_cache is None:
        found = set()
        try:
            out = subprocess.run(
                ["ffmpeg", "-hide_banner", "-encoders"],
                capture_output=True, text=True, timeout=20,
            ).stdout
            for line in out.splitlines():
                m = re.match(r"^\s*[A-Z.]{6}\s+(\S+)", line)
                if m:
                    found.add(m.group(1))
        except Exception:
            pass
        _encoder_cache = found
    return _encoder_cache


ENCODER_CHOICES = {
    "h264": ["libx264"],
    "h265": ["libx265"],
    "av1": ["libsvtav1", "libaom-av1"],
    "vp9": ["libvpx-vp9"],
}


def resolve_encoder(codec: str) -> Optional[str]:
    have = available_encoders()
    for name in ENCODER_CHOICES.get(codec, []):
        if name in have:
            return name
    return None


def supported_video_codecs() -> list:
    return [c for c in ENCODER_CHOICES if resolve_encoder(c)]


def ffmpeg_version() -> str:
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True,
                             text=True, timeout=10).stdout
        return out.splitlines()[0] if out else "unknown"
    except Exception:
        return "ffmpeg not found"


def ffprobe(path: Path) -> dict:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return json.loads(out.stdout) if out.stdout else {}
    except Exception:
        return {}


def _video_stream(probe: dict) -> dict:
    for s in probe.get("streams", []):
        if s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic", 0) != 1:
            return s
    return {}


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                return abs(int(float(sd["rotation"]))) % 180
            except Exception:
                pass
    tag = (stream.get("tags") or {}).get("rotate")
    if tag:
        try:
            return abs(int(float(tag))) % 180
        except Exception:
            pass
    return 0


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def classify(path: Path, probe: Optional[dict] = None) -> FileInfo:
    ext = path.suffix.lower()
    size = path.stat().st_size
    kind = "other"
    if ext in VIDEO_EXT:
        kind = "video"
    elif ext in IMAGE_EXT:
        kind = "image"
    elif ext in AUDIO_EXT:
        kind = "audio"

    info = FileInfo(rel="", size=size, kind=kind, ext=ext)

    if kind in ("video", "audio"):
        probe = probe if probe is not None else ffprobe(path)
        fmt = probe.get("format", {})
        names = set((fmt.get("format_name") or "").split(","))
        try:
            info.duration = float(fmt.get("duration") or 0)
        except (TypeError, ValueError):
            info.duration = 0.0
        vs = _video_stream(probe)
        if kind == "video":
            if not vs:
                # container says video, streams say otherwise
                info.kind = "audio" if any(
                    s.get("codec_type") == "audio" for s in probe.get("streams", [])
                ) else "other"
            else:
                w, h = int(vs.get("width") or 0), int(vs.get("height") or 0)
                if _rotation(vs) == 90:
                    w, h = h, w
                info.width, info.height = w, h
                info.codec = vs.get("codec_name", "")
                info.mpeg4 = bool(names & MPEG4_FORMATS) or ext in MPEG4_EXT
        else:
            for s in probe.get("streams", []):
                if s.get("codec_type") == "audio":
                    info.codec = s.get("codec_name", "")
                    break
    return info


def scan(root: Path) -> list:
    """List every candidate file under root, cheaply (no ffprobe)."""
    items = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name in SKIP_NAMES or p.name.startswith("._"):
            continue
        ext = p.suffix.lower()
        kind = ("video" if ext in VIDEO_EXT else
                "image" if ext in IMAGE_EXT else
                "audio" if ext in AUDIO_EXT else "other")
        items.append(FileInfo(rel=str(p.relative_to(root)), size=p.stat().st_size,
                              kind=kind, ext=ext, mpeg4=(ext in MPEG4_EXT)))
    return items


# --------------------------------------------------------------------------
# Command construction
# --------------------------------------------------------------------------


def target_dimensions(w: int, h: int, max_edge: int):
    """Scale so the longest side fits max_edge, keeping both sides even."""
    if not max_edge or not w or not h or max(w, h) <= max_edge:
        return None
    ratio = max_edge / float(max(w, h))
    nw = max(2, int(round(w * ratio / 2)) * 2)
    nh = max(2, int(round(h * ratio / 2)) * 2)
    return nw, nh


def video_output_ext(codec: str) -> str:
    return ".webm" if codec == "vp9" else ".mp4"


def build_video_cmd(src: Path, dst: Path, s: Settings, info: FileInfo,
                    probe: dict) -> list:
    encoder = resolve_encoder(s.video_codec)
    if not encoder:
        raise RuntimeError(f"no encoder available for {s.video_codec}")

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-i", str(src)]

    filters = []
    dims = target_dimensions(info.width, info.height, s.max_edge)
    if dims:
        filters.append(f"scale={dims[0]}:{dims[1]}:flags=lanczos")
    if s.fps_cap:
        filters.append(f"fps={s.fps_cap}")
    if filters:
        cmd += ["-vf", ",".join(filters)]

    cmd += ["-map", "0:v:0", "-map", "0:a?", "-c:v", encoder]

    if encoder == "libx264":
        cmd += ["-crf", str(s.crf), "-preset", s.preset,
                "-profile:v", "high", "-pix_fmt", "yuv420p"]
    elif encoder == "libx265":
        cmd += ["-crf", str(s.crf), "-preset", s.preset, "-tag:v", "hvc1"]
    elif encoder == "libsvtav1":
        cmd += ["-crf", str(s.crf), "-preset", _svt_preset(s.preset),
                "-svtav1-params", "tune=0"]
    elif encoder == "libaom-av1":
        cmd += ["-crf", str(s.crf), "-b:v", "0", "-cpu-used", "5",
                "-row-mt", "1"]
    elif encoder == "libvpx-vp9":
        cmd += ["-crf", str(s.crf), "-b:v", "0", "-row-mt", "1",
                "-deadline", "good", "-cpu-used", "2"]

    has_audio = any(st.get("codec_type") == "audio" for st in probe.get("streams", []))
    if not has_audio:
        cmd += ["-an"]
    elif s.video_audio_codec == "copy":
        cmd += ["-c:a", "copy"]
    elif s.video_audio_codec == "opus" and s.video_codec == "vp9":
        cmd += ["-c:a", "libopus", "-b:a", s.video_audio_bitrate]
    elif s.video_audio_codec == "opus":
        cmd += ["-c:a", "libopus", "-b:a", s.video_audio_bitrate]
    else:
        cmd += ["-c:a", "aac", "-b:a", s.video_audio_bitrate, "-ac", "2"]

    cmd += ["-map_metadata", "0", "-threads", "0"]
    if dst.suffix.lower() in (".mp4", ".m4v", ".mov"):
        cmd += ["-movflags", "+faststart"]
    cmd += ["-progress", "pipe:1", "-nostats", str(dst)]
    return cmd


def _svt_preset(preset: str) -> str:
    """Map x264-style preset names onto SVT-AV1's 0-13 scale."""
    table = {"veryslow": "2", "slower": "3", "slow": "5", "medium": "7",
             "fast": "8", "faster": "9", "veryfast": "10", "ultrafast": "12"}
    return table.get(preset, "6")


def build_audio_cmd(src: Path, dst: Path, s: Settings) -> list:
    codec = {"aac": "aac", "mp3": "libmp3lame", "opus": "libopus"}.get(s.audio_codec, "aac")
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(src), "-vn", "-map", "0:a:0", "-c:a", codec,
            "-b:a", s.audio_bitrate, "-map_metadata", "0",
            "-progress", "pipe:1", "-nostats", str(dst)]


def audio_output_ext(codec: str) -> str:
    return {"aac": ".m4a", "mp3": ".mp3", "opus": ".opus"}.get(codec, ".m4a")


# --------------------------------------------------------------------------
# Running ffmpeg with progress
# --------------------------------------------------------------------------


def run_ffmpeg(cmd: list, duration: float,
               on_progress: Optional[Callable[[float], None]] = None,
               cancel: Optional[threading.Event] = None) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)
    try:
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.terminate()
                raise KeyboardInterrupt("cancelled")
            if on_progress and duration > 0 and line.startswith("out_time_us="):
                try:
                    us = float(line.strip().split("=", 1)[1])
                    on_progress(max(0.0, min(1.0, us / 1_000_000 / duration)))
                except (ValueError, ZeroDivisionError):
                    pass
    finally:
        if proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.stdout.close()
        proc.stderr.close()
    if proc.returncode != 0:
        tail = " ".join(stderr.strip().splitlines()[-3:])[:400]
        raise RuntimeError(tail or f"ffmpeg exited with {proc.returncode}")


# --------------------------------------------------------------------------
# Image compression (Pillow)
# --------------------------------------------------------------------------


IMAGE_EXT_FOR = {"jpeg": ".jpg", "webp": ".webp", "png": ".png", "avif": ".avif"}


def image_target_format(src: Path, s: Settings) -> str:
    """Which encoder an image will be written with, honouring 'keep'."""
    if s.image_format != "keep":
        return s.image_format
    ext = src.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "jpeg"
    if ext == ".webp":
        return "webp"
    if ext == ".png":
        return "png"
    if ext == ".avif":
        return "avif"
    return "jpeg"


def compress_image(src: Path, dst_dir: Path, rel: Path, s: Settings) -> Path:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = None
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        fmt = image_target_format(src, s)
        dst = dst_dir / rel.with_suffix(IMAGE_EXT_FOR[fmt])
        dst.parent.mkdir(parents=True, exist_ok=True)

        if s.image_max_edge and max(im.size) > s.image_max_edge:
            im.thumbnail((s.image_max_edge, s.image_max_edge), Image.LANCZOS)

        params = {}
        if fmt == "jpeg":
            if im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            params = dict(quality=s.image_quality, optimize=True,
                          progressive=True, subsampling="4:2:0")
        elif fmt == "webp":
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            params = dict(quality=s.image_quality, method=6)
        elif fmt == "avif":
            params = dict(quality=s.image_quality)
        elif fmt == "png":
            params = dict(optimize=True, compress_level=9)

        if not s.strip_metadata:
            exif = im.info.get("exif")
            if exif and fmt in ("jpeg", "webp"):
                params["exif"] = exif
        im.save(dst, format=fmt.upper(), **params)
    return dst


# --------------------------------------------------------------------------
# Per-file processing
# --------------------------------------------------------------------------


def wanted(info: FileInfo, s: Settings) -> bool:
    if info.kind == "video":
        return s.do_video and (info.mpeg4 or not s.mpeg4_only)
    if info.kind == "image":
        return s.do_image
    if info.kind == "audio":
        return s.do_audio
    return False


def process_file(src_root: Path, dst_root: Path, rel: str, s: Settings,
                 on_progress: Optional[Callable[[float], None]] = None,
                 cancel: Optional[threading.Event] = None) -> Result:
    src = src_root / rel
    rel_path = Path(rel)
    in_bytes = src.stat().st_size
    started = time.time()

    probe = ffprobe(src) if Path(rel).suffix.lower() in VIDEO_EXT | AUDIO_EXT else {}
    info = classify(src, probe)
    info.rel = rel

    if not wanted(info, s):
        if s.copy_others:
            dst = dst_root / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            return Result(rel, info.kind, "copied", in_bytes, in_bytes,
                          time.time() - started, str(rel_path),
                          "passed through untouched")
        return Result(rel, info.kind, "skipped", in_bytes, 0,
                      time.time() - started, "", "not selected for this run")

    # Where does it land?
    if info.kind == "video":
        out_rel = rel_path.with_suffix(video_output_ext(s.video_codec))
    elif info.kind == "audio":
        out_rel = rel_path.with_suffix(audio_output_ext(s.audio_codec))
    else:
        out_rel = rel_path.with_suffix(IMAGE_EXT_FOR[image_target_format(src, s)])

    final = dst_root / out_rel
    if final.exists() and not s.overwrite_existing:
        return Result(rel, info.kind, "skipped", in_bytes, final.stat().st_size,
                      time.time() - started, str(out_rel), "already in output")

    final.parent.mkdir(parents=True, exist_ok=True)
    # ffmpeg picks its muxer from the extension, so the part file keeps it.
    tmp = final.with_name(f".{final.stem}.part{final.suffix}")

    try:
        if info.kind == "image":
            produced = compress_image(src, dst_root, rel_path, s)
            out_rel = produced.relative_to(dst_root)
            final = produced
            if on_progress:
                on_progress(1.0)
        else:
            cmd = (build_video_cmd(src, tmp, s, info, probe) if info.kind == "video"
                   else build_audio_cmd(src, tmp, s))
            run_ffmpeg(cmd, info.duration, on_progress, cancel)
            tmp.replace(final)

        out_bytes = final.stat().st_size
        gain = (in_bytes - out_bytes) / in_bytes * 100 if in_bytes else 0

        if s.keep_original_if_bigger and gain < s.min_gain_percent:
            final.unlink(missing_ok=True)
            keep = dst_root / rel_path
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, keep)
            return Result(rel, info.kind, "copied", in_bytes, in_bytes,
                          time.time() - started, str(rel_path),
                          f"re-encode only saved {gain:.1f}% — kept the original")

        return Result(rel, info.kind, "compressed", in_bytes, out_bytes,
                      time.time() - started, str(out_rel),
                      f"{info.codec or info.ext.lstrip('.')} → {s.video_codec if info.kind == 'video' else s.audio_codec if info.kind == 'audio' else s.image_format}")

    except KeyboardInterrupt:
        tmp.unlink(missing_ok=True)
        return Result(rel, info.kind, "cancelled", in_bytes, 0,
                      time.time() - started, "", "stopped before finishing")
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        return Result(rel, info.kind, "failed", in_bytes, 0,
                      time.time() - started, "", str(exc)[:400])


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Shrink media files into another directory.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--scope", default="mpeg4",
                    choices=["mpeg4", "video", "media", "all"],
                    help="mpeg4: MPEG-4 video only (default). video: any video. "
                         "media: video+image+audio. all: media plus copy everything else.")
    ap.add_argument("--codec", default="h265", choices=list(ENCODER_CHOICES))
    ap.add_argument("--crf", type=int, default=26)
    ap.add_argument("--preset", default="slow")
    ap.add_argument("--max-edge", type=int, default=0)
    ap.add_argument("--image-quality", type=int, default=82)
    ap.add_argument("--image-format", default="keep", choices=["keep", "jpeg", "webp", "avif"])
    ap.add_argument("--audio-bitrate", default="128k")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args(argv)

    s = Settings(
        do_video=True,
        mpeg4_only=(args.scope == "mpeg4"),
        do_image=args.scope in ("media", "all"),
        do_audio=args.scope in ("media", "all"),
        copy_others=(args.scope == "all"),
        video_codec=args.codec, crf=args.crf, preset=args.preset,
        max_edge=args.max_edge, image_quality=args.image_quality,
        image_format=args.image_format, audio_bitrate=args.audio_bitrate,
        overwrite_existing=args.overwrite,
    )

    src_root, dst_root = Path(args.input).resolve(), Path(args.output).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    files = scan(src_root)
    total_in = total_out = 0

    touched = 0
    for i, f in enumerate(files, 1):
        print(f"[{i}/{len(files)}] {f.rel} ", end="", flush=True)
        r = process_file(src_root, dst_root, f.rel, s)
        if r.action not in ("skipped", "failed", "cancelled"):
            total_in += r.in_bytes
            total_out += r.out_bytes
            touched += 1
        print(f"{r.action}  {human(r.in_bytes)} → {human(r.out_bytes)}  ({r.detail})")

    saved = total_in - total_out
    pct = saved / total_in * 100 if total_in else 0
    print(f"\n{touched} of {len(files)} files written: {human(total_in)} → "
          f"{human(total_out)}  ({human(saved)} reclaimed, {pct:.1f}%)")
    return 0


def human(n: int) -> str:
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < step:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= step
    return f"{n:.1f} PB"


if __name__ == "__main__":
    raise SystemExit(main())
