"""FFmpeg video assembly: Ken Burns scenes + voiceover + burned-in subtitles,
Reel (with cliffhanger) and clean (without) versions, and the full YouTube stitch."""
from __future__ import annotations

import shutil
from pathlib import Path

from media import HEIGHT, WIDTH, Cue, read_srt
from utils import PipelineError, env, env_bool, get_logger, probe_duration, require_binary, run

log = get_logger("video")

FPS = 30
TAIL_SECONDS = 0.35  # tiny breath after each segment so cuts never feel abrupt
TRANSITION_FRAMES = 18  # 0.6 s soft transition between scenes
# gentle, story-book style transitions (cycled)
TRANSITIONS = ["fade", "smoothleft", "dissolve", "circleopen", "smoothright", "fadeblack", "radial", "smoothup"]


def _x264_args() -> list[str]:
    return [
        "-c:v", "libx264",
        "-preset", env("X264_PRESET", "veryfast"),
        "-crf", env("X264_CRF", "20"),
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-profile:v", "high",
    ]


AAC_ARGS = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


# ---------------------------------------------------------------------------
# Subtitles: SRT -> ASS with a bold mobile style at native 1080x1920
# ---------------------------------------------------------------------------

def _ass_time(t: float) -> str:
    cs = int(round(max(t, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def _ass_header() -> str:
    default_font = "Noto Sans Devanagari" if (env("STORY_LANGUAGE", "english") or "").lower().startswith("hi") else "DejaVu Sans"
    font = env("SUBTITLE_FONT", default_font)
    size = int(env("SUBTITLE_FONT_SIZE", "82"))
    margin_v = int(env("SUBTITLE_MARGIN_V", "420"))  # keeps text above IG's bottom UI
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,6,3,2,90,90,{margin_v},1
Style: Hook,{font},{size},&H0000E6FF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,6,3,2,90,90,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def write_ass(cues: list[Cue], path: Path) -> Path:
    return _write_events(path, _ass_header(), cues, "Main")


def _write_events(path: Path, header: str, cues: list[Cue], style: str) -> Path:
    # \fad = quick fade, \t scale pop-in for a lively "reels" feel
    pop = r"{\fad(40,0)\fscx92\fscy92\t(0,90,\fscx100\fscy100)}"
    lines = [
        f"Dialogue: 0,{_ass_time(c.start)},{_ass_time(c.end)},{style},,0,0,0,,{pop}{_ass_escape(c.text)}"
        for c in cues
    ]
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_hook_ass(cues: list[Cue], path: Path) -> Path:
    """Same as write_ass but the cliffhanger is shown in yellow for emphasis."""
    return _write_events(path, _ass_header(), cues, "Hook")


# ---------------------------------------------------------------------------
# Ken Burns scene clips
# ---------------------------------------------------------------------------

def _motion(index: int, frames: int) -> str:
    """Return a zoompan expression set; cycles through 5 smooth camera moves."""
    n = max(frames - 1, 1)
    p = f"(on/{n})"
    moves = [
        # slow push-in, centred
        (f"1+0.14*{p}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
        # slow pull-out, centred
        (f"1.14-0.14*{p}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
        # pan left -> right
        ("1.12", f"(iw-iw/zoom)*{p}", "ih/2-(ih/zoom/2)"),
        # pan right -> left
        ("1.12", f"(iw-iw/zoom)*(1-{p})", "ih/2-(ih/zoom/2)"),
        # tilt bottom -> top with gentle push
        (f"1.08+0.06*{p}", "iw/2-(iw/zoom/2)", f"(ih-ih/zoom)*(1-{p})"),
    ]
    z, x, y = moves[index % len(moves)]
    return f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"


def render_scene_clip(image: Path, frames: int, motion_index: int, out: Path) -> Path:
    # Upscale 2x before zoompan: removes the classic zoompan "jitter"
    vf = (
        f"scale={WIDTH * 2}:{HEIGHT * 2}:flags=lanczos,"
        f"{_motion(motion_index, frames)},"
        f"setsar=1,format=yuv420p"
    )
    run([
        require_binary("ffmpeg"), "-y", "-loglevel", "error",
        "-i", str(image),
        "-vf", vf,
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", "-r", str(FPS), "-an",
        str(out),
    ])
    return out


def _concat_list(paths: list[Path], list_path: Path) -> Path:
    list_path.write_text(
        "".join(f"file '{p.resolve().as_posix()}'\n" for p in paths), encoding="utf-8"
    )
    return list_path


# ---------------------------------------------------------------------------
# Segment = scenes + audio + subtitles
# ---------------------------------------------------------------------------

def build_segment(
    images: list[Path],
    audio: Path,
    srt: Path,
    out: Path,
    work_dir: Path,
    motion_offset: int = 0,
    hook_style: bool = False,
) -> Path:
    """Render one finished segment: audio duration split evenly across the images."""
    if not images:
        raise PipelineError("build_segment needs at least one image")
    work_dir.mkdir(parents=True, exist_ok=True)

    audio_dur = probe_duration(audio)
    total = audio_dur + TAIL_SECONDS
    total_frames = int(round(total * FPS))
    # cumulative boundaries so rounding errors never accumulate
    bounds = [int(round(total_frames * i / len(images))) for i in range(len(images) + 1)]

    n = len(images)
    xf = TRANSITION_FRAMES if n > 1 else 0
    clips = []
    for i, img in enumerate(images):
        frames = max(bounds[i + 1] - bounds[i], 2)
        if i < n - 1:
            frames += xf  # overlap that the next scene fades over
        clip = work_dir / f"{out.stem}_clip_{i:02d}.mp4"
        render_scene_clip(img, frames, motion_offset + i, clip)
        clips.append(clip)

    ass_path = work_dir / f"{out.stem}.ass"
    cues = read_srt(srt)
    (write_hook_ass if hook_style else write_ass)(cues, ass_path)

    # Soft transitions between scenes (xfade). Each xfade starts exactly where
    # the previous scene's own time ends, so total length == audio length.
    inputs: list[str] = []
    for c in clips:
        inputs += ["-i", c.name]
    chain, last = [], "[0:v]"
    for i in range(1, n):
        offset = bounds[i] / FPS
        kind = TRANSITIONS[(motion_offset + i) % len(TRANSITIONS)]
        label = f"[x{i}]"
        chain.append(f"{last}[{i}:v]xfade=transition={kind}:duration={xf / FPS:.3f}:offset={offset:.3f}{label}")
        last = label
    video_graph = ";".join(chain + [f"{last}ass={ass_path.name},fps={FPS},format=yuv420p[v]"])

    # run with cwd=work_dir so the ass filter gets a plain filename (no escaping issues)
    run(
        [
            require_binary("ffmpeg"), "-y", "-loglevel", "error",
            *inputs,
            "-i", str(audio.resolve()),
            "-filter_complex",
            f"{video_graph};[{n}:a]aresample=48000,apad[a]",
            "-map", "[v]", "-map", "[a]",
            "-t", f"{total:.3f}",
            *_x264_args(), *AAC_ARGS,
            "-movflags", "+faststart",
            str(out.resolve()),
        ],
        cwd=work_dir,
    )
    for c in clips:
        c.unlink(missing_ok=True)
    log.info("Segment %s: %.1fs", out.name, probe_duration(out))
    return out


def concat_videos(inputs: list[Path], out: Path, work_dir: Path) -> Path:
    """Join same-format MP4s. Video is stream-copied (fast, lossless); audio is
    re-encoded so AAC priming never causes clicks at the joins. Falls back to a
    full re-encode if stream copy is not possible."""
    work_dir.mkdir(parents=True, exist_ok=True)
    list_file = _concat_list(inputs, work_dir / f"{out.stem}_concat.txt")
    base = [require_binary("ffmpeg"), "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_file)]
    try:
        run(base + ["-c:v", "copy", *AAC_ARGS, "-movflags", "+faststart", str(out)])
    except PipelineError as exc:
        log.warning("Stream-copy concat failed (%s); re-encoding", exc)
        run(base + [*_x264_args(), *AAC_ARGS, "-movflags", "+faststart", str(out)])
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_part_videos(
    images: list[Path],
    narration_mp3: Path,
    narration_srt: Path,
    outro_mp3: Path,
    outro_srt: Path,
    clean_out: Path,
    reel_out: Path,
    work_dir: Path,
) -> tuple[Path, Path]:
    """Create the clean part (for the YouTube stitch) and the Reel (clean + cliffhanger)."""
    clean_out.parent.mkdir(parents=True, exist_ok=True)
    build_segment(images, narration_mp3, narration_srt, clean_out, work_dir)

    outro_seg = work_dir / f"{reel_out.stem}_outro.mp4"
    # cliffhanger plays over the final scene with a fresh camera move
    build_segment([images[-1]], outro_mp3, outro_srt, outro_seg, work_dir,
                  motion_offset=len(images) + 1, hook_style=True)
    concat_videos([clean_out, outro_seg], reel_out, work_dir)
    outro_seg.unlink(missing_ok=True)
    log.info("Reel %s: %.1fs | Clean %s: %.1fs",
             reel_out.name, probe_duration(reel_out), clean_out.name, probe_duration(clean_out))
    return clean_out, reel_out


def stitch_full_video(clean_parts: list[Path], out: Path, work_dir: Path) -> Path:
    missing = [p for p in clean_parts if not p.exists()]
    if missing:
        raise PipelineError(f"Cannot stitch, missing clean parts: {missing}")
    if env_bool("YOUTUBE_SUBSCRIBE_OVERLAY", True):
        joined = work_dir / f"{out.stem}_joined.mp4"
        concat_videos(clean_parts, joined, work_dir)
        final = add_subscribe_overlay(joined, out, work_dir)
        if final != out:  # overlay skipped -> use the plain joined video
            shutil.move(str(joined), str(out))
        else:
            joined.unlink(missing_ok=True)
    else:
        concat_videos(clean_parts, out, work_dir)
    dur = probe_duration(out)
    if not 150 <= dur <= 330:
        log.warning("Full video is %.0fs (target is 3-5 minutes)", dur)
    log.info("Full YouTube video %s: %.1fs", out.name, dur)
    return out


def cleanup_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------------------
# YouTube "SUBSCRIBE + bell" call-to-action overlay
# ---------------------------------------------------------------------------

def _make_subscribe_assets(work_dir: Path) -> tuple[Path, Path]:
    """Draw a red SUBSCRIBE pill and a bell icon as transparent PNGs (Pillow)."""
    from PIL import Image, ImageDraw, ImageFont

    work_dir.mkdir(parents=True, exist_ok=True)
    font_path = env("SUBSCRIBE_FONT_FILE", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    try:
        font = ImageFont.truetype(font_path, 66)
    except OSError:
        font = ImageFont.load_default()

    # --- pill -----------------------------------------------------------
    pw, ph = 560, 132
    pill = Image.new("RGBA", (pw + 16, ph + 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(pill)
    d.rounded_rectangle((8, 14, pw + 8, ph + 14), radius=26, fill=(0, 0, 0, 110))  # shadow
    d.rounded_rectangle((4, 4, pw + 4, ph + 4), radius=26, fill=(230, 33, 23, 255))
    text = "SUBSCRIBE"
    box = d.textbbox((0, 0), text, font=font)
    tx = 4 + (pw - (box[2] - box[0])) / 2 - box[0]
    ty = 4 + (ph - (box[3] - box[1])) / 2 - box[1]
    d.text((tx, ty), text, font=font, fill=(255, 255, 255, 255))
    pill_path = work_dir / "cta_subscribe.png"
    pill.save(pill_path)

    # --- bell (white circle, dark bell, with a little notification dot) ---
    s = 132
    bell = Image.new("RGBA", (s + 16, s + 16), (0, 0, 0, 0))
    b = ImageDraw.Draw(bell)
    b.ellipse((8, 14, s + 8, s + 14), fill=(0, 0, 0, 110))  # shadow
    b.ellipse((4, 4, s + 4, s + 4), fill=(255, 255, 255, 255))
    c = (40, 40, 40, 255)
    cx = 4 + s / 2
    b.ellipse((cx - 30, 30, cx + 30, 90), fill=c)              # dome
    b.polygon([(cx - 30, 60), (cx + 30, 60), (cx + 40, 96), (cx - 40, 96)], fill=c)  # body
    b.rounded_rectangle((cx - 46, 92, cx + 46, 104), radius=6, fill=c)  # rim
    b.ellipse((cx - 10, 100, cx + 10, 118), fill=c)            # clapper
    b.ellipse((cx - 6, 22, cx + 6, 34), fill=c)                # top knob
    b.ellipse((cx + 22, 18, cx + 46, 42), fill=(230, 33, 23, 255))  # red dot
    bell_path = work_dir / "cta_bell.png"
    bell.save(bell_path)
    return pill_path, bell_path


def add_subscribe_overlay(src: Path, out: Path, work_dir: Path) -> Path:
    """Pop in a SUBSCRIBE button with a ringing bell near the start and the end
    of the video. Falls back to the plain video if anything goes wrong."""
    try:
        pill, bell = _make_subscribe_assets(work_dir)
    except Exception as exc:  # Pillow missing etc. - never fail the upload for this
        log.warning("Subscribe overlay skipped (%s)", exc)
        return src

    dur = probe_duration(src)
    first = (4.0, min(10.0, dur * 0.3))          # early reminder
    last = (max(dur - 9.0, first[1] + 2), dur - 0.8)  # end reminder
    y = int(env("SUBSCRIBE_Y", "250"))
    pill_x = (WIDTH - (576 + 18 + 148)) // 2
    bell_x = pill_x + 576 + 18

    def fades(label_in: str, a: float, b: float, label_out: str) -> str:
        return (f"[{label_in}]fade=t=in:st={a:.2f}:d=0.35:alpha=1,"
                f"fade=t=out:st={b - 0.35:.2f}:d=0.35:alpha=1[{label_out}]")

    # bell "rings" (wiggles) for 0.8 s every 2 s
    ring = "if(lt(mod(t\\,2)\\,0.8)\\,0.32*sin(2*PI*6*t)\\,0)"
    fc = ";".join([
        "[1:v]format=rgba,split[p1][p2]",
        f"[2:v]format=rgba,rotate=a='{ring}':c=none:ow=iw:oh=ih,split[b1][b2]",
        fades("p1", *first, "pa"), fades("p2", *last, "pb"),
        fades("b1", *first, "ba"), fades("b2", *last, "bb"),
        f"[0:v][pa]overlay={pill_x}:{y}:enable='between(t,{first[0]:.2f},{first[1]:.2f})'[v1]",
        f"[v1][ba]overlay={bell_x}:{y - 8}:enable='between(t,{first[0]:.2f},{first[1]:.2f})'[v2]",
        f"[v2][pb]overlay={pill_x}:{y}:enable='between(t,{last[0]:.2f},{last[1]:.2f})'[v3]",
        f"[v3][bb]overlay={bell_x}:{y - 8}:enable='between(t,{last[0]:.2f},{last[1]:.2f})',format=yuv420p[v]",
    ])
    try:
        run([
            require_binary("ffmpeg"), "-y", "-loglevel", "error",
            "-i", str(src),
            "-loop", "1", "-framerate", str(FPS), "-i", str(pill),
            "-loop", "1", "-framerate", str(FPS), "-i", str(bell),
            "-filter_complex", fc,
            "-map", "[v]", "-map", "0:a",
            "-t", f"{dur:.3f}",
            *_x264_args(), "-c:a", "copy",
            "-movflags", "+faststart",
            str(out),
        ])
    except PipelineError as exc:
        log.warning("Subscribe overlay failed, uploading without it: %s", exc)
        return src
    log.info("Subscribe + bell overlay added (%.0f-%.0fs and %.0f-%.0fs)", *first, *last)
    return out
