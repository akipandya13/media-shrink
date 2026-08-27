# MediaShrink

A local, browser-based batch re-encoder. Point it at a folder, it walks the files one
at a time, re-encodes the ones you asked for, and writes the results to a second
folder. Originals are never modified.

Default behaviour matches the common case: **only MPEG-4 video (.mp4/.m4v/.mov) gets
compressed**, at native resolution. Images, audio, and non-MPEG-4 video are opt-in.

## Quick start (macOS)

```bash
cd mediashrink
mkdir -p input output
cp ~/Movies/*.mp4 input/          # or drag files in from the web page later
docker compose up --build
```

Open <http://localhost:8080>.

First build takes a few minutes (it pulls ffmpeg). After that, `docker compose up`
starts in seconds. Stop with `Ctrl-C`, or `docker compose down`.

## What the folders mean

| Host path | Container path | Purpose |
|---|---|---|
| `./input` | `/data/input` | Source files. Read, never written to. Subfolders are walked recursively. |
| `./output` | `/data/output` | Compressed results, mirroring the input folder structure. |

Change the left-hand side of the `volumes:` lines in `docker-compose.yml` to point at
any folder on your Mac, e.g. `~/Movies/raw:/data/input`.

## Settings that matter

**CRF** is the quality dial and the main lever on size. It targets a constant
perceptual quality rather than a constant bitrate, so an easy scene gets fewer bits and
a complex one gets more. Lower = better = bigger. Sensible starting points: 20–23 for
H.264, 24–28 for H.265, 30–35 for AV1. Resolution is untouched by this — you keep every
pixel, they just cost fewer bits.

**Codec.** H.265 typically lands 30–50% below H.264 at matched quality and plays
natively on Apple hardware (the output is tagged `hvc1` so QuickTime and Photos accept
it). H.264 is the compatibility choice. AV1 goes smaller still and encodes far slower.

**Encoder effort** (`slow`, `medium`, `fast`…) trades CPU time for compression
efficiency at the same quality. `slow` is a good default; `veryslow` buys a few more
percent for a lot more time.

**Resolution** stays native unless you cap the longest side. Downscaling is the biggest
possible size win, but it is the one setting that actually discards detail.

**Keep the original when compressing barely helps** is on by default. If a re-encode
saves less than 2% — already-efficient files, short clips — the original is copied
through instead, so a second pass never degrades a file that was fine to begin with.

**Files at a time.** One is steadiest and gives clean per-file progress. ffmpeg already
uses all cores per file, so raising this mostly helps with many small files.

## Performance on a Mac

Docker Desktop can't reach VideoToolbox, so encoding is pure CPU inside the VM. On
Apple Silicon that's still fine for H.264/H.265, but expect roughly real-time-ish
speeds at `slow` on 1080p and slower on 4K. Give Docker Desktop more CPUs under
Settings → Resources if it feels sluggish.

If you want hardware encoding, run the same engine natively instead:

```bash
pip install pillow
python -m app.compressor ~/Movies/raw ~/Movies/small --scope mpeg4 --codec h265
```

…and add `-c:v hevc_videotoolbox` support by editing `build_video_cmd` in
`app/compressor.py`. Hardware encoders are much faster but produce larger files at the
same visual quality, which is why the container uses x264/x265.

## Command line

The engine runs standalone, no server needed:

```bash
python -m app.compressor INPUT OUTPUT \
  --scope mpeg4|video|media|all \
  --codec h265 --crf 26 --preset slow \
  --max-edge 1920 \
  --image-format webp --image-quality 82 \
  --audio-bitrate 128k --overwrite
```

`--scope` controls what gets touched: `mpeg4` (MPEG-4 video only), `video` (any video
container), `media` (video + images + audio), `all` (media, plus every other file
copied through unchanged).

Inside the container: `docker compose exec mediashrink python -m app.compressor /data/input /data/output --scope media`

## API

`GET /api/env`, `GET /api/files`, `POST /api/upload`, `POST /api/jobs`,
`GET /api/jobs/{id}`, `GET /api/jobs/{id}/stream` (server-sent events),
`POST /api/jobs/{id}/cancel`, `GET /api/output`, `GET /api/download?path=`,
`DELETE /api/output`. Interactive docs at `/api/docs`.

## Notes

- Bind to localhost only if you share a network you don't trust: change the port line to
  `"127.0.0.1:8080:8000"`. There is no authentication — it's a single-user local tool.
- Subtitle and extra audio tracks beyond the first are dropped on video re-encode.
- Stopping a run finishes nothing half-written: partial files are removed.
