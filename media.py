"""Voiceover (edge-tts), subtitles (.srt) and 3D scene images (Cloudflare Workers AI FLUX)."""
from __future__ import annotations

import asyncio
import base64
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from utils import PipelineError, env, get_logger, probe_duration, require_binary, run

log = get_logger("media")

WIDTH, HEIGHT = 1080, 1920
FLUX_MODEL = "@cf/black-forest-labs/flux-1-schnell"


# ---------------------------------------------------------------------------
# Subtitles
# ---------------------------------------------------------------------------

@dataclass
class Cue:
    start: float  # seconds
    end: float
    text: str


def _fmt_srt_time(t: float) -> str:
    t = max(t, 0.0)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues: list[Cue], path: Path) -> Path:
    lines = []
    for i, c in enumerate(cues, start=1):
        lines += [str(i), f"{_fmt_srt_time(c.start)} --> {_fmt_srt_time(c.end)}", c.text, ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def read_srt(path: Path) -> list[Cue]:
    cues: list[Cue] = []
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8").strip())
    ts = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip()]
        for idx, line in enumerate(lines):
            m = ts.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
                end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
                cues.append(Cue(start, end, " ".join(lines[idx + 1 :])))
                break
    return cues


def _norm(word: str) -> str:
    # keep letters of every script (incl. Devanagari vowel signs), drop punctuation
    return "".join(ch for ch in word.lower() if ch.isalnum() or 0x0900 <= ord(ch) <= 0x097F)


def _group_words(words: list[tuple[float, float, str]], source_text: str, total: float) -> list[Cue]:
    """Group word timings into short, punchy mobile subtitle cues (max 4 words / ~2.2 s).

    Word-boundary events usually drop punctuation, so we re-align them with the
    original text to show proper punctuation on screen.
    """
    tokens = source_text.split()
    ti = 0
    aligned: list[tuple[float, float, str]] = []
    for start, end, w in words:
        nw = _norm(w)
        shown = w
        for look in range(ti, min(ti + 4, len(tokens))):
            if _norm(tokens[look]) == nw or (nw and _norm(tokens[look]).startswith(nw)):
                shown, ti = tokens[look], look + 1
                break
        aligned.append((start, end, shown))

    cues: list[Cue] = []
    bucket: list[tuple[float, float, str]] = []
    for item in aligned:
        bucket.append(item)
        span = bucket[-1][1] - bucket[0][0]
        if len(bucket) >= 4 or span >= 2.2 or re.search(r"[.!?,;:।]['\"”’]?$", item[2]):
            cues.append(Cue(bucket[0][0], bucket[-1][1], " ".join(b[2] for b in bucket)))
            bucket = []
    if bucket:
        cues.append(Cue(bucket[0][0], bucket[-1][1], " ".join(b[2] for b in bucket)))

    # make cues contiguous (no flicker between words) and clamp to audio length
    for i in range(len(cues) - 1):
        if cues[i + 1].start - cues[i].end < 0.35:
            cues[i].end = cues[i + 1].start
    if cues:
        cues[-1].end = min(max(cues[-1].end, cues[-1].start + 0.6), total)
    return cues


def _even_cues(text: str, total: float) -> list[Cue]:
    """Fallback when TTS gives no word timings: spread words evenly over the audio."""
    words = text.split()
    if not words:
        return []
    per = total / len(words)
    timed = [(i * per, (i + 1) * per, w) for i, w in enumerate(words)]
    return _group_words(timed, text, total)


# ---------------------------------------------------------------------------
# Voiceover
# ---------------------------------------------------------------------------

async def _edge_tts_stream(text: str, voice: str, rate: str, pitch: str, mp3_path: Path):
    import edge_tts  # imported lazily so --mock works without the package

    try:
        communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
    except TypeError:  # edge-tts < 7 has no 'boundary' arg (word boundaries are default)
        communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)

    words: list[tuple[float, float, str]] = []
    with open(mp3_path, "wb") as fh:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                fh.write(chunk["data"])
            elif ctype == "WordBoundary":
                start = chunk["offset"] / 10_000_000  # 100-ns ticks -> seconds
                dur = chunk["duration"] / 10_000_000
                words.append((start, start + dur, chunk["text"]))
    return words


def synthesize(text: str, mp3_path: Path, srt_path: Path, mock: bool = False) -> float:
    """Create an .mp3 voiceover + synced .srt for `text`. Returns audio duration (s)."""
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    if mock:
        seconds = max(2.0, len(text.split()) / 2.6)
        run([require_binary("ffmpeg"), "-y", "-f", "lavfi", "-i",
             f"sine=frequency=220:sample_rate=24000:duration={seconds:.2f}",
             "-af", "volume=0.05", "-c:a", "libmp3lame", "-b:a", "64k", str(mp3_path)])
        duration = probe_duration(mp3_path)
        write_srt(_even_cues(text, duration), srt_path)
        return duration

    hindi = (env("STORY_LANGUAGE", "english") or "").lower().startswith("hi")
    voice = env("TTS_VOICE") or ("hi-IN-MadhurNeural" if hindi else "en-US-JennyNeural")
    rate = env("TTS_RATE", "-5%")
    pitch = env("TTS_PITCH", "+0Hz")
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            words = asyncio.run(_edge_tts_stream(text, voice, rate, pitch, mp3_path))
            if mp3_path.stat().st_size < 1000:
                raise PipelineError("edge-tts returned empty audio")
            duration = probe_duration(mp3_path)
            cues = _group_words(words, text, duration) if words else _even_cues(text, duration)
            write_srt(cues, srt_path)
            log.info("TTS %s: %.1fs, %d cues", mp3_path.name, duration, len(cues))
            return duration
        except Exception as exc:  # network hiccups are common, retry
            last_exc = exc
            log.warning("edge-tts attempt %d failed: %s", attempt, exc)
            time.sleep(4 * attempt)
    raise PipelineError(f"edge-tts failed after retries: {last_exc}")


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def _crop_to_vertical(src: Path, dst: Path) -> None:
    """Scale (cover) + centre-crop any image to exactly 1080x1920 JPEG."""
    run([
        require_binary("ffmpeg"), "-y", "-i", str(src),
        "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
               f"crop={WIDTH}:{HEIGHT},setsar=1",
        "-frames:v", "1", "-q:v", "2", str(dst),
    ])


def _flux_request(prompt: str) -> bytes:
    account = env("CLOUDFLARE_ACCOUNT_ID", required=True)
    token = env("CLOUDFLARE_API_TOKEN", required=True)
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{FLUX_MODEL}"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"prompt": prompt[:2048], "steps": 4},
        timeout=120,
    )
    if resp.status_code == 429 or resp.status_code >= 500:
        raise requests.HTTPError(f"retryable {resp.status_code}: {resp.text[:300]}")
    if resp.status_code >= 400:
        raise PipelineError(f"Cloudflare AI error {resp.status_code}: {resp.text[:500]}")
    if resp.headers.get("content-type", "").startswith("image/"):
        return resp.content
    data = resp.json()
    if not data.get("success", True):
        raise PipelineError(f"Cloudflare AI error: {data.get('errors')}")
    image_b64 = (data.get("result") or {}).get("image")
    if not image_b64:
        raise PipelineError(f"No image in Cloudflare response: {str(data)[:300]}")
    return base64.b64decode(image_b64)


def generate_image(prompt: str, out_path: Path, mock: bool = False, label: str = "") -> Path:
    """Generate one 1080x1920 3D scene image. Re-uses an existing file (safe re-runs)."""
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if mock:
        hue = (sum(map(ord, label or prompt)) * 37) % 360
        run([
            require_binary("ffmpeg"), "-y", "-f", "lavfi",
            "-i", f"color=c=0x2b4a6f:s={WIDTH}x{HEIGHT}:d=1",
            "-vf", f"hue=h={hue},drawgrid=w=120:h=120:t=2:c=white@0.25,"
                   f"drawtext=text='{(label or 'scene').replace(':', ' ')}':fontcolor=white:"
                   f"fontsize=90:x=(w-text_w)/2:y=(h-text_h)/2",
            "-frames:v", "1", "-q:v", "3", str(out_path),
        ])
        return out_path

    raw_path = out_path.with_suffix(".raw")
    last_exc: Exception | None = None
    for attempt in range(1, 6):
        try:
            raw_path.write_bytes(_flux_request(prompt))
            _crop_to_vertical(raw_path, out_path)
            raw_path.unlink(missing_ok=True)
            log.info("Image %s ready", out_path.name)
            return out_path
        except (requests.RequestException, PipelineError) as exc:
            last_exc = exc
            wait = min(8 * attempt, 40)
            log.warning("FLUX attempt %d for %s failed: %s (retry in %ss)", attempt, out_path.name, exc, wait)
            time.sleep(wait)
    raise PipelineError(f"Image generation failed for {out_path.name}: {last_exc}")


def generate_scene_images(prompts: list[str], out_dir: Path, mock: bool = False) -> list[Path]:
    """Generate every scene image for one part. If a single scene keeps failing
    (e.g. a safety-filter false positive), the previous scene image is reused so
    one bad prompt never kills the whole day's post."""
    out_dir.mkdir(parents=True, exist_ok=True)
    images: list[Path] = []
    for i, prompt in enumerate(prompts, start=1):
        path = out_dir / f"scene_{i:02d}.jpg"
        try:
            images.append(generate_image(prompt, path, mock=mock, label=f"Scene {i}"))
        except PipelineError as exc:
            if not images:
                raise
            log.error("Scene %d failed permanently (%s) - reusing previous image", i, exc)
            images.append(images[-1])
        if not mock:
            time.sleep(float(env("FLUX_DELAY_SECONDS", "1.5")))  # be gentle with rate limits
    return images
