"""Story script generation.

Produces ONE JSON script for a whole multi-part story so characters, plot and
visual style stay consistent across every Instagram part and the stitched
YouTube video.

Providers (set LLM_PROVIDER):
  anthropic  -> Claude Messages API          (ANTHROPIC_API_KEY)  - paid API
  groq       -> Groq OpenAI-compatible API   (GROQ_API_KEY)       - free tier
  gemini     -> Google Gemini API            (GEMINI_API_KEY)     - free tier
  auto       -> try every provider that has a key, in LLM_FALLBACK_ORDER
"""
from __future__ import annotations

import json
import re
import time

import requests

from utils import PipelineError, env, get_logger

log = get_logger("llm")

STYLE_SUFFIX = (
    "3D animated film still, Pixar style, Disney animation quality, expressive cute "
    "animal characters, big emotive eyes, cinematic lighting, soft global illumination, "
    "rich detailed fur and feather textures, vibrant colors, shallow depth of field, "
    "vertical 9:16 composition, 8k render"
)

NARRATION_MIN_WORDS = 150
NARRATION_MAX_WORDS = 190
SCENES_MIN = 10
SCENES_MAX = 12
HTTP_TIMEOUT = 180

SYSTEM_PROMPT = """You are an award-winning children's animation writer and storyboard artist.
You write short, warm, gripping 3D animated animal stories for vertical video
(Instagram Reels + YouTube). You always answer with ONE valid JSON object and nothing else."""

USER_TEMPLATE = """Write a complete {total_parts}-part animated animal story based on this idea:

"{instruction}"

Return STRICT JSON (no markdown, no comments) with exactly this shape:
{{
  "character_sheet": "One dense paragraph describing EVERY main animal character's exact look: species, size, fur/feather colour and pattern, eye colour, facial features, clothing/accessories. Identical wording will be prepended to every image prompt, so be concrete and visual. Max 90 words.",
  "youtube_title": "Catchy title for the FULL combined story, max 90 characters",
  "youtube_description": "3-5 sentence description of the full story, followed by a blank line and 5-8 hashtags",
  "youtube_tags": ["10-15 short tags"],
  "parts": [
    {{
      "part_number": 1,
      "narration": "{min_words}-{max_words} words of spoken storytelling for this part, with narration and short character dialogue. Plain text only, no stage directions, no emojis, no 'Part 1' labels. Each part must continue seamlessly from the previous one so all parts read as one story when joined. Only the LAST part resolves the story.",
      "cliffhanger_outro": "One short sentence, spoken after the narration on Instagram only, e.g. 'Follow for Part 2 to find out what happens next!'. For the final part use a sign-off like 'Follow for more animal adventures!'",
      "instagram_caption": "Engaging caption that includes the text 'Part 1 of {total_parts}', 1-2 emojis, a question to drive comments, and 8-12 relevant hashtags",
      "scenes": [
        "{min_scenes}-{max_scenes} detailed visual prompts in story order, each matching a narration beat. Describe camera angle, action, setting, mood and lighting. Do NOT repeat the character sheet here and do NOT write any text/letters into the image."
      ]
    }}
  ]
}}

Style:
- {language_rule}
- Warm, cozy, cute "animal family" storytelling (for example a mother animal and her
  little one, best friends, grandparents and grandkids): everyday adventures, small
  problems, kindness, teamwork, a sweet happy ending and a gentle lesson.
- Short sentences. Easy words a 6-year-old understands. A little fun dialogue.
- Scenes must be easy to picture: cute 3D animal characters doing clear actions
  (cooking, playing, riding a bicycle, picking fruit, hugging, laughing).

Hard rules:
- "parts" must contain exactly {total_parts} items with part_number 1..{total_parts}.
- Every narration MUST be between {min_words} and {max_words} words (about 60-75 seconds spoken).
- Every part must have between {min_scenes} and {max_scenes} scenes.
- Family-friendly, no violence beyond gentle peril, no brand names, no real people.
- Keep the same character names and looks across all parts.
- "scenes", "character_sheet" and "youtube_tags" must ALWAYS be written in English
  (they are image prompts / search tags), whatever the story language is.
"""


# ---------------------------------------------------------------------------
# Provider calls
# ---------------------------------------------------------------------------

def _call_anthropic(system: str, user: str) -> str:
    key = env("ANTHROPIC_API_KEY", required=True)
    model = env("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 8000,
            "temperature": 0.9,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        },
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code >= 400:
        raise PipelineError(f"Anthropic API error {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


GROQ_PREFERRED = [
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "moonshotai/kimi-k2-instruct",
    "qwen/qwen3-32b",
    "openai/gpt-oss-20b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "llama-3.1-8b-instant",
]
_groq_model_cache: str | None = None


def _groq_models(key: str) -> list[str]:
    resp = requests.get(
        "https://api.groq.com/openai/v1/models",
        headers={"Authorization": f"Bearer {key}"},
        timeout=30,
    )
    if resp.status_code >= 400:
        raise PipelineError(f"Groq models list error {resp.status_code}: {resp.text[:300]}")
    return [m["id"] for m in resp.json().get("data", []) if m.get("active", True)]


def _pick_groq_model(key: str) -> str:
    """Use GROQ_MODEL if set, otherwise the best model this key can actually use."""
    global _groq_model_cache
    if _groq_model_cache:
        return _groq_model_cache
    wanted = env("GROQ_MODEL")
    available = _groq_models(key)
    log.info("Groq models available to this key: %s", ", ".join(sorted(available)))
    if wanted and wanted in available:
        _groq_model_cache = wanted
    else:
        if wanted:
            log.warning("GROQ_MODEL '%s' is not available to this key - choosing automatically", wanted)
        skip = ("whisper", "guard", "tts", "playai", "orpheus", "prompt-guard", "compound")
        chat = [m for m in available if not any(x in m.lower() for x in skip)]
        choice = next((m for m in GROQ_PREFERRED if m in chat), chat[0] if chat else None)
        if not choice:
            raise PipelineError("No usable Groq chat model found for this API key")
        _groq_model_cache = choice
    log.info("Using Groq model: %s", _groq_model_cache)
    return _groq_model_cache


def _call_groq(system: str, user: str) -> str:
    key = env("GROQ_API_KEY", required=True)
    model = _pick_groq_model(key)
    payload = {
        "model": model,
        "temperature": 0.9,
        "max_completion_tokens": 8000,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code == 400 and "response_format" in resp.text:
        payload.pop("response_format")  # some models don't support JSON mode
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
    if resp.status_code >= 400:
        raise PipelineError(f"Groq API error {resp.status_code}: {resp.text[:500]}")
    return resp.json()["choices"][0]["message"]["content"]


def _call_gemini(system: str, user: str) -> str:
    key = env("GEMINI_API_KEY", required=True)
    model = env("GEMINI_MODEL", "gemini-2.5-flash")
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0.9,
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
            },
        },
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code >= 400:
        raise PipelineError(f"Gemini API error {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    try:
        return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    except (KeyError, IndexError) as exc:
        raise PipelineError(f"Unexpected Gemini response: {str(data)[:500]}") from exc


PROVIDERS = {"anthropic": _call_anthropic, "groq": _call_groq, "gemini": _call_gemini}
PROVIDER_KEYS = {"anthropic": "ANTHROPIC_API_KEY", "groq": "GROQ_API_KEY", "gemini": "GEMINI_API_KEY"}


def _provider_chain() -> list[str]:
    choice = (env("LLM_PROVIDER", "auto") or "auto").lower()
    order = [
        p.strip().lower()
        for p in (env("LLM_FALLBACK_ORDER", "anthropic,groq,gemini") or "").split(",")
        if p.strip()
    ]
    if choice != "auto":
        if choice not in PROVIDERS:
            raise PipelineError(f"Unknown LLM_PROVIDER '{choice}'")
        # chosen provider first, then any other configured provider as fallback
        order = [choice] + [p for p in order if p != choice]
    chain = [p for p in order if p in PROVIDERS and env(PROVIDER_KEYS[p])]
    if not chain:
        raise PipelineError(
            "No LLM API key found. Set ANTHROPIC_API_KEY, GROQ_API_KEY or GEMINI_API_KEY."
        )
    return chain


# ---------------------------------------------------------------------------
# Parsing & validation
# ---------------------------------------------------------------------------

def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise PipelineError("LLM did not return JSON")
        return json.loads(text[start : end + 1])


def _word_count(text: str) -> int:
    # whitespace split works for English and Hindi (Devanagari vowel signs are not \w)
    return len([w for w in text.split() if any(ch.isalnum() for ch in w)])


def story_language() -> str:
    lang = (env("STORY_LANGUAGE", "english") or "english").strip().lower()
    return "hindi" if lang.startswith("hi") else "english"


def language_rule() -> str:
    if story_language() == "hindi":
        return ("Write narration, cliffhanger_outro, instagram_caption, youtube_title and "
                "youtube_description in simple, everyday spoken HINDI using Devanagari script "
                "(बोलचाल की आसान हिंदी, जैसे बच्चों की कहानी). Hashtags may be in English.")
    return ("Write everything in very simple, clear ENGLISH (easy words, short sentences), "
            "like a bedtime story for young children.")


def validate_script(script: dict, total_parts: int) -> list[str]:
    """Return a list of human-readable problems (empty list == valid)."""
    problems: list[str] = []
    for key in ("character_sheet", "youtube_title", "youtube_description", "youtube_tags", "parts"):
        if not script.get(key):
            problems.append(f"missing '{key}'")
    parts = script.get("parts") or []
    if len(parts) != total_parts:
        problems.append(f"expected {total_parts} parts, got {len(parts)}")
    for i, part in enumerate(parts, start=1):
        for key in ("narration", "cliffhanger_outro", "instagram_caption", "scenes"):
            if not part.get(key):
                problems.append(f"part {i}: missing '{key}'")
        words = _word_count(part.get("narration", ""))
        # allow a little slack; LLMs rarely hit exact counts
        if not (NARRATION_MIN_WORDS - 15 <= words <= NARRATION_MAX_WORDS + 20):
            problems.append(
                f"part {i}: narration has {words} words "
                f"(need {NARRATION_MIN_WORDS}-{NARRATION_MAX_WORDS})"
            )
        n_scenes = len(part.get("scenes") or [])
        if n_scenes < 8:  # we can pad 8-9 up to 10, fewer is a real problem
            problems.append(f"part {i}: only {n_scenes} scenes (need {SCENES_MIN}-{SCENES_MAX})")
    return problems


def normalise_script(script: dict, total_parts: int, story_instruction: str) -> dict:
    """Clean up a validated script and attach the final, style-enforced image prompts."""
    sheet = " ".join(str(script["character_sheet"]).split())
    tags = script.get("youtube_tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    tags = [str(t).strip().lstrip("#")[:60] for t in tags if str(t).strip()]
    # YouTube: total tag characters must stay under 500
    kept, total = [], 0
    for t in tags:
        if total + len(t) + 2 > 480:
            break
        kept.append(t)
        total += len(t) + 2

    parts = []
    for i, part in enumerate(sorted(script["parts"], key=lambda p: int(p.get("part_number", 0) or 0)), 1):
        scenes = [" ".join(str(s).split()) for s in part["scenes"] if str(s).strip()]
        while len(scenes) < SCENES_MIN:  # pad by re-using beats as close-up variations
            scenes.append(f"close-up reaction shot, {scenes[len(scenes) % len(scenes)]}")
        scenes = scenes[:SCENES_MAX]
        caption = str(part["instagram_caption"]).strip()
        tag = f"Part {i} of {total_parts}"
        if tag.lower() not in caption.lower():
            caption = f"{tag} ✨\n\n{caption}"
        parts.append(
            {
                "part_number": i,
                "narration": " ".join(str(part["narration"]).split()),
                "cliffhanger_outro": " ".join(str(part["cliffhanger_outro"]).split()),
                "instagram_caption": caption[:2150],  # IG caption limit is 2200
                "scenes": scenes,
                "image_prompts": [build_image_prompt(sheet, s) for s in scenes],
            }
        )

    return {
        "story_instruction": story_instruction,
        "character_sheet": sheet,
        "style": STYLE_SUFFIX,
        "youtube_title": str(script["youtube_title"]).strip()[:100],
        "youtube_description": str(script["youtube_description"]).strip()[:4900],
        "youtube_tags": kept,
        "total_parts": total_parts,
        "parts": parts,
    }


def build_image_prompt(character_sheet: str, scene: str) -> str:
    """Character sheet first (consistency), scene, then the enforced 3D style.

    FLUX on Workers AI accepts at most 2048 characters, so the scene is trimmed
    if needed – never the character sheet or the style.
    """
    head = f"Characters: {character_sheet}. Scene: "
    tail = f". Style: {STYLE_SUFFIX}. No text, no letters, no watermark."
    budget = 2040 - len(head) - len(tail)
    return head + scene[: max(budget, 200)] + tail


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_story_script(story_instruction: str, total_parts: int, attempts: int = 3) -> dict:
    if total_parts not in (3, 4):
        raise PipelineError(f"total_parts must be 3 or 4, got {total_parts}")

    user = USER_TEMPLATE.format(
        language_rule=language_rule(),
        instruction=story_instruction.strip(),
        total_parts=total_parts,
        min_words=NARRATION_MIN_WORDS,
        max_words=NARRATION_MAX_WORDS,
        min_scenes=SCENES_MIN,
        max_scenes=SCENES_MAX,
    )
    last_error: Exception | None = None
    for provider in _provider_chain():
        prompt = user
        for attempt in range(1, attempts + 1):
            try:
                log.info("Generating script with %s (attempt %d/%d)", provider, attempt, attempts)
                raw = PROVIDERS[provider](SYSTEM_PROMPT, prompt)
                script = _extract_json(raw)
                problems = validate_script(script, total_parts)
                if not problems:
                    log.info("Script OK from %s", provider)
                    return normalise_script(script, total_parts, story_instruction)
                log.warning("Script failed validation: %s", "; ".join(problems))
                prompt = (
                    user
                    + "\n\nYour previous answer had these problems, fix ALL of them:\n- "
                    + "\n- ".join(problems)
                )
                last_error = PipelineError("; ".join(problems))
            except (PipelineError, requests.RequestException, json.JSONDecodeError, KeyError) as exc:
                log.warning("%s attempt %d failed: %s", provider, attempt, exc)
                last_error = exc
                time.sleep(min(5 * attempt, 20))
        log.warning("Provider %s exhausted, trying next fallback (if any)", provider)
    raise PipelineError(f"All LLM providers failed. Last error: {last_error}")


def mock_story_script(story_instruction: str, total_parts: int) -> dict:
    """Offline script used by --mock so the whole pipeline can be tested without keys."""
    sentence = (
        "Pip the little red fox tiptoed through the glowing forest, his bright green scarf "
        "fluttering as fireflies danced around him and the old owl whispered a secret about "
        "the river. "
    )
    narration = (sentence * 6).strip()  # ~160 words
    parts = []
    for n in range(1, total_parts + 1):
        last = n == total_parts
        parts.append(
            {
                "part_number": n,
                "narration": narration,
                "cliffhanger_outro": (
                    "Follow for more animal adventures!" if last
                    else f"Follow for Part {n + 1} to see what happens next!"
                ),
                "instagram_caption": f"Part {n} of {total_parts} - Pip's big adventure! #animation #fox",
                "scenes": [f"mock scene {s} of part {n}" for s in range(1, 11)],
            }
        )
    script = {
        "character_sheet": "Pip, a small red fox with a fluffy white-tipped tail, amber eyes and a green knitted scarf.",
        "youtube_title": "Pip the Fox and the Glowing River (Full Story)",
        "youtube_description": "A mock story used for offline testing.\n\n#animation #kids",
        "youtube_tags": ["animation", "fox", "kids story"],
        "parts": parts,
    }
    return normalise_script(script, total_parts, story_instruction)


# ---------------------------------------------------------------------------
# New story ideas (used automatically when stories.csv runs out)
# ---------------------------------------------------------------------------

IDEA_PROMPT = """Invent ONE brand-new, original story idea for a short 3D animated animal video
for young children. Cozy "animal family" style: e.g. a mother animal and her little one,
siblings, best friends or grandparents; an everyday adventure (cooking, gardening, a picnic,
a festival, fixing something, helping a neighbour), a small problem, kindness and a sweet
happy ending with a gentle lesson. Cute animals only, no real people or brands.

It must be clearly DIFFERENT from these earlier ideas (different animals and plot):
{previous}

Answer with JSON only: {{"idea": "2-3 sentences describing the characters (with names) and the plot"}}"""


def generate_story_idea(previous: list[str]) -> str:
    recent = "\n".join(f"- {p[:160]}" for p in previous[-25:]) or "- (none)"
    prompt = IDEA_PROMPT.format(previous=recent)
    last_error: Exception | None = None
    for provider in _provider_chain():
        for attempt in range(1, 3):
            try:
                data = _extract_json(PROVIDERS[provider](SYSTEM_PROMPT, prompt))
                idea = " ".join(str(data.get("idea", "")).split())
                if len(idea) > 40:
                    return idea[:600]
                last_error = PipelineError("idea too short")
            except (PipelineError, requests.RequestException, json.JSONDecodeError, KeyError) as exc:
                last_error = exc
                time.sleep(3 * attempt)
    raise PipelineError(f"Could not generate a new story idea: {last_error}")


def mock_story_idea() -> str:
    return "A little hedgehog named Hari helps his grandma bake a giant berry pie for the forest festival."
