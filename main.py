"""Daily multi-part 3D animal story pipeline.

Each run:
  1. Picks the active story from stories.csv (or starts the next Pending one and
     writes the whole 3-4 part script once to scripts/story_{id}.json).
  2. Renders the next part (voiceover, subtitles, 3D images, Ken Burns video).
  3. Posts it as an Instagram Reel (with cliffhanger) and stores the clean part in R2.
  4. After the final part: stitches all clean parts and uploads the full story to YouTube.

Usage:
  python main.py                    # normal daily run (publishes!)
  python main.py --dry-run          # real generation, NO publishing, NO state changes
  python main.py --mock --all-parts # fully offline test of every part + the stitch
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

import llm
import media
import video
from utils import (
    OUTPUT_DIR, ROOT, SCRIPTS_DIR, STORIES_CSV, WORK_DIR, PipelineError,
    ensure_dirs, get_logger, read_json, require_binary, run, write_json,
)

log = get_logger("main")

FIELDS = ["story_id", "story_instruction", "total_parts", "current_part",
          "status", "instagram_ids", "youtube_url"]

PENDING, IN_PROGRESS, AWAITING_YT, PUBLISHED = "Pending", "In Progress", "Awaiting YouTube", "Published"


# ---------------------------------------------------------------------------
# State (stories.csv)
# ---------------------------------------------------------------------------

def load_stories(path: Path) -> tuple[list[dict], list[str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fields = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]
    for f in FIELDS:
        if f not in fields:
            fields.append(f)
    for r in rows:
        for f in fields:
            r[f] = (r.get(f) or "").strip()
    return rows, fields


def save_stories(path: Path, rows: list[dict], fields: list[str]) -> None:
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)
    log.info("stories.csv updated")


def pick_story(rows: list[dict], story_id: str | None) -> dict | None:
    if story_id:
        for r in rows:
            if r["story_id"] == str(story_id):
                return r
        raise PipelineError(f"story_id {story_id} not found in stories.csv")
    for status in (AWAITING_YT, IN_PROGRESS, PENDING):  # finish what we started first
        for r in rows:
            if r["status"].lower() == status.lower():
                return r
    return None


def _int(value: str, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

def get_or_create_script(row: dict, mock: bool, dry_run: bool) -> tuple[dict, Path]:
    sid = row["story_id"]
    script_path = SCRIPTS_DIR / f"story_{sid}.json"
    if script_path.exists():
        log.info("Using saved script %s", script_path.name)
        return read_json(script_path), script_path

    total = min(max(_int(row["total_parts"], 3), 3), 4)
    instruction = row["story_instruction"]
    if not instruction:
        raise PipelineError(f"Story {sid} has an empty story_instruction")
    script = (llm.mock_story_script if mock else llm.generate_story_script)(instruction, total)

    if dry_run:  # never touch real state during a dry run
        script_path = OUTPUT_DIR / f"dryrun_story_{sid}.json"
    write_json(script_path, script)
    log.info("Script saved to %s", script_path.relative_to(ROOT))
    return script, script_path


def render_part(sid: str, script: dict, n: int, mock: bool) -> tuple[Path, Path]:
    part = script["parts"][n - 1]
    work = WORK_DIR / f"story_{sid}" / f"part_{n}"
    work.mkdir(parents=True, exist_ok=True)
    log.info("=== Story %s | Part %d of %d ===", sid, n, script["total_parts"])

    narr_mp3, narr_srt = work / "narration.mp3", work / "narration.srt"
    outro_mp3, outro_srt = work / "outro.mp3", work / "outro.srt"
    media.synthesize(part["narration"], narr_mp3, narr_srt, mock=mock)
    media.synthesize(part["cliffhanger_outro"], outro_mp3, outro_srt, mock=mock)

    prompts = part.get("image_prompts") or [
        llm.build_image_prompt(script["character_sheet"], s) for s in part["scenes"]
    ]
    images = media.generate_scene_images(prompts, work / "images", mock=mock)

    clean = OUTPUT_DIR / f"story_{sid}_part_{n}_clean.mp4"
    reel = OUTPUT_DIR / f"story_{sid}_part_{n}_reel.mp4"
    video.build_part_videos(images, narr_mp3, narr_srt, outro_mp3, outro_srt, clean, reel, work)
    # keep the .srt next to the videos for reference / manual uploads
    for src, name in ((narr_srt, f"story_{sid}_part_{n}.srt"),):
        (OUTPUT_DIR / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return clean, reel


def clean_part_key(sid: str, n: int) -> str:
    return f"parts/story_{sid}/part_{n}_clean.mp4"


def publish_part(row: dict, script: dict, n: int, clean: Path, reel: Path) -> None:
    import publish

    sid = row["story_id"]
    # 1) store the clean part FIRST so the final stitch can always find it
    publish.r2_upload(clean, clean_part_key(sid, n))

    # 2) temporary public copy of the reel for Instagram to fetch
    reel_key = f"reels/story_{sid}_part_{n}_reel.mp4"
    publish.r2_upload(reel, reel_key)
    try:
        result = publish.instagram_publish_reel(
            publish.r2_public_url(reel_key), script["parts"][n - 1]["instagram_caption"]
        )
    finally:
        publish.r2_delete(reel_key)

    ids = [i for i in row["instagram_ids"].split(";") if i]
    ids.append(result["id"])
    row["instagram_ids"] = ";".join(ids)
    row["current_part"] = str(n)
    row["status"] = AWAITING_YT if n >= script["total_parts"] else IN_PROGRESS


def collect_clean_parts(sid: str, script: dict, mock: bool, dry_run: bool) -> list[Path]:
    parts = []
    for n in range(1, script["total_parts"] + 1):
        local = OUTPUT_DIR / f"story_{sid}_part_{n}_clean.mp4"
        if not local.exists() and not dry_run:
            import publish
            if publish.r2_exists(clean_part_key(sid, n)):
                publish.r2_download(clean_part_key(sid, n), local)
        if not local.exists():
            log.warning("Clean part %d missing - re-rendering it (no publishing)", n)
            local, _ = render_part(sid, script, n, mock)
        parts.append(local)
    return parts


def youtube_phase(row: dict, script: dict, mock: bool, dry_run: bool) -> Path:
    sid = row["story_id"]
    parts = collect_clean_parts(sid, script, mock, dry_run)
    full = OUTPUT_DIR / f"story_{sid}_full_youtube.mp4"
    video.stitch_full_video(parts, full, WORK_DIR / f"story_{sid}")

    thumb = OUTPUT_DIR / f"story_{sid}_thumbnail.jpg"
    try:
        run([require_binary("ffmpeg"), "-y", "-loglevel", "error", "-ss", "4", "-i", str(full),
             "-frames:v", "1", "-vf", "scale=720:1280", "-q:v", "3", str(thumb)])
    except PipelineError as exc:
        log.warning("Thumbnail extraction failed: %s", exc)

    if dry_run:
        log.info("[dry-run] Would upload %s to YouTube as '%s'", full.name, script["youtube_title"])
        return full

    import publish
    url = publish.youtube_upload(
        full, script["youtube_title"], script["youtube_description"], script["youtube_tags"], thumb
    )
    row["youtube_url"] = url
    row["status"] = PUBLISHED
    return full


def write_summary(lines: list[str]) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Daily 3D animal story -> Instagram Reels + YouTube")
    ap.add_argument("--dry-run", action="store_true",
                    help="generate everything locally but do not publish or change stories.csv")
    ap.add_argument("--mock", action="store_true",
                    help="offline test: fake script, placeholder images, test-tone audio (implies --dry-run)")
    ap.add_argument("--all-parts", action="store_true",
                    help="(dry-run only) render every remaining part and the full YouTube stitch")
    ap.add_argument("--youtube-only", action="store_true",
                    help="skip Instagram: render ALL parts now, stitch and upload the full story to YouTube")
    ap.add_argument("--story-id", help="process this story_id instead of the next one in the queue")
    ap.add_argument("--csv", default=str(STORIES_CSV), help="path to stories.csv")
    args = ap.parse_args(argv)

    dry_run = args.dry_run or args.mock
    if args.all_parts and not dry_run:
        ap.error("--all-parts is only allowed with --dry-run or --mock")
    if args.youtube_only:
        args.all_parts = True  # every remaining part is rendered in this one run

    # Until Instagram is configured, a normal run publishes one full story
    # straight to YouTube (all parts rendered in this run, no Reels).
    if not dry_run and not args.youtube_only and not (
        os.getenv("IG_USER_ID") and os.getenv("IG_ACCESS_TOKEN")
    ):
        log.warning("Instagram secrets not set - running in YouTube-only mode.")
        args.youtube_only = True
        args.all_parts = True

    require_binary("ffmpeg")
    require_binary("ffprobe")
    ensure_dirs()
    csv_path = Path(args.csv)
    rows, fields = load_stories(csv_path)
    row = pick_story(rows, args.story_id)
    if row is None:
        # Queue is empty: let the AI invent a fresh, original story idea
        previous = [r["story_instruction"] for r in rows if r["story_instruction"]]
        idea = llm.mock_story_idea() if args.mock else llm.generate_story_idea(previous)
        next_id = max([_int(r["story_id"], 0) for r in rows] + [0]) + 1
        row = {f: "" for f in fields}
        row.update(story_id=str(next_id), story_instruction=idea, total_parts="3",
                   current_part="0", status=PENDING)
        rows.append(row)
        log.info("Story queue was empty - AI created story %s: %s", next_id, idea)
        if not dry_run:
            save_stories(csv_path, rows, fields)

    sid = row["story_id"]
    log.info("Story %s [%s]%s", sid, row["status"] or PENDING, " (DRY RUN)" if dry_run else "")
    if row["status"].lower() == PUBLISHED.lower():
        log.info("Story %s is already published.", sid)
        return 0

    script, _ = get_or_create_script(row, args.mock, dry_run)
    total = int(script["total_parts"])
    if row["status"].lower() == PENDING.lower() or not row["status"]:
        row.update(total_parts=str(total), current_part="0", status=IN_PROGRESS)
        if not dry_run:
            save_stories(csv_path, rows, fields)  # persist the started story right away

    summary = [f"## Story {sid}: {script['youtube_title']}"]
    current = _int(row["current_part"], 0)

    if row["status"] != AWAITING_YT:
        todo = list(range(current + 1, total + 1)) if args.all_parts else [current + 1]
        for n in todo:
            if n > total:
                break
            clean, reel = render_part(sid, script, n, args.mock)
            if dry_run:
                log.info("[dry-run] Reel ready: %s", reel)
                summary.append(f"- [dry-run] Part {n}/{total}: `{reel.name}`")
                continue
            if args.youtube_only:
                row["current_part"] = str(n)
                summary.append(f"- Part {n}/{total} rendered (Instagram skipped)")
                continue
            publish_part(row, script, n, clean, reel)
            save_stories(csv_path, rows, fields)  # save after EVERY successful post
            summary.append(f"- Part {n}/{total} posted to Instagram (media id `{row['instagram_ids'].split(';')[-1]}`)")
        last_done = todo[-1] if todo else current
    else:
        last_done = total

    if last_done >= total:
        full = youtube_phase(row, script, args.mock, dry_run)
        if dry_run:
            summary.append(f"- [dry-run] Full video: `{full.name}`")
        else:
            save_stories(csv_path, rows, fields)
            import publish
            publish.r2_delete_prefix(f"parts/story_{sid}/")
            video.cleanup_dir(WORK_DIR / f"story_{sid}")
            summary.append(f"- Full story on YouTube: {row['youtube_url']}")

    write_summary(summary)
    log.info("Done.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PipelineError as exc:
        log.error("Pipeline failed: %s", exc)
        sys.exit(1)
