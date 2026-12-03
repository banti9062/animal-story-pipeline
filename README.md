# 3D Animal Story Pipeline (Instagram Reels + YouTube, ₹0/month)

Every day this repo, running on GitHub Actions:

1. Takes the next story idea from `stories.csv`. For a new story it writes the **whole 3–4 part script once** to `scripts/story_{id}.json`, so characters, plot and look stay the same in every part.
2. Makes **one part per day**: a voiceover with edge-tts, synced subtitles, 10–12 Pixar-style 3D images from FLUX on Cloudflare Workers AI, Ken Burns motion, and burned-in captions.
3. Posts that part as an **Instagram Reel**, ending with a cliffhanger line.
4. After the last part, **joins all clean parts** (no cliffhangers) into one 3–5 minute video and uploads it to **YouTube**.

```
Day 1 ─ Part 1 ─► Instagram Reel          (clean copy saved in R2)
Day 2 ─ Part 2 ─► Instagram Reel          (clean copy saved in R2)
Day 3 ─ Part 3 ─► Instagram Reel ─► stitch 1+2+3 ─► YouTube ─► R2 cleanup
Day 4 ─ next story starts…
```

## Folder structure

```
animal-story-pipeline/
├── .github/workflows/daily_video.yml   # daily cron job
├── main.py          # orchestrator + stories.csv state machine + CLI
├── llm.py           # story script (Claude / Groq / Gemini, with fallback)
├── media.py         # edge-tts voiceover, .srt subtitles, FLUX 3D images
├── video.py         # FFmpeg: Ken Burns, subtitles, reel/clean parts, full stitch
├── publish.py       # Cloudflare R2, Instagram Graph API, YouTube Data API
├── utils.py         # logging, env vars, ffmpeg helpers
├── tools/get_youtube_token.py   # run once locally to get the YouTube refresh token
├── stories.csv      # your story queue + progress
├── scripts/         # saved story scripts (committed by the bot)
├── requirements.txt
└── .env.example
```

Generated files go to `output/` and `work/`. Git ignores both folders.

## stories.csv

| column | meaning |
|---|---|
| `story_id` | unique number |
| `story_instruction` | your story idea in plain English |
| `total_parts` | 3 or 4 |
| `current_part` | last part posted (the bot updates this) |
| `status` | `Pending` → `In Progress` → `Awaiting YouTube` → `Published` |
| `instagram_ids` | posted Reel media IDs, separated by `;` |
| `youtube_url` | link to the full video |

To queue more stories, add rows with `status=Pending` and `current_part=0`.

---

## Setup, step by step

### 1. LLM key (pick at least one)

| Provider | Cost | Where to get the key | GitHub Secret |
|---|---|---|---|
| Groq | free tier | https://console.groq.com/keys | `GROQ_API_KEY` |
| Gemini | free tier | https://aistudio.google.com/apikey | `GEMINI_API_KEY` |
| Anthropic Claude | **paid** | https://console.anthropic.com | `ANTHROPIC_API_KEY` |

With `LLM_PROVIDER=auto` (the default), every provider that has a key is tried in turn. To keep the cost at **₹0/month**, use Groq and/or Gemini only. Leave the Anthropic key empty, or set the repo variable `LLM_FALLBACK_ORDER=groq,gemini,anthropic`.

### 2. Cloudflare: Workers AI (images) + R2 (video storage)

1. Create a free account at https://dash.cloudflare.com. Copy your **Account ID** (right sidebar on the overview page) into `CLOUDFLARE_ACCOUNT_ID`.
2. **API token:** go to My Profile → API Tokens → Create Token → *Custom token*. Give it the permission **Account → Workers AI → Read**. Save it as `CLOUDFLARE_API_TOKEN`.
3. **R2:** in the sidebar open R2 → enable it (the free plan needs a card on file but costs nothing within the free limits) → **Create bucket**, e.g. `story-videos`. Save the name as `R2_BUCKET`.
4. **R2 keys:** R2 → *Manage R2 API Tokens* → Create API token → **Object Read & Write**, limited to that bucket. Save the keys as `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`.
5. The bucket can stay **private**. The bot gives Instagram a 6-hour pre-signed link. If you want a public link instead, turn on the bucket's r2.dev URL and put it in `R2_PUBLIC_BASE_URL`.

Each day uses about 11–13 FLUX images, which fits inside the Workers AI free daily allowance. The clean parts kept in R2 between days are a few hundred MB at most, well inside R2's free storage.

### 3. Instagram Graph API

Requirements: an Instagram **Business or Creator** account, linked to a **Facebook Page**.

1. Go to https://developers.facebook.com → My Apps → **Create App** → type *Business*.
2. Add the **Instagram** product (*API setup with Facebook login*).
3. Open **Graph API Explorer**, select your app, and add these permissions: `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management`. Click *Generate Access Token* and log in.
4. Get your IG user ID: run `GET me/accounts?fields=instagram_business_account{id,username}`. The `instagram_business_account.id` value is your `IG_USER_ID`.
5. **Long-lived token** (strongly recommended): in Meta Business Settings → **System users**, create an Admin system user, assign it your app and your Page/IG account, then *Generate token* with the permissions above and expiry **Never**. Save it as `IG_ACCESS_TOKEN`.
   (A normal user token lasts at most 60 days, so you would have to refresh it by hand.)
6. Your app can stay in *Development* mode as long as you only post to accounts owned by the app's admins.

> `IG_MARK_AI_GENERATED=true` sends `is_ai_generated=true` with the Reel. If Meta's API rejects that field on your API version, the bot logs a warning and posts without it. Instagram may also add its own "AI info" label.

### 4. YouTube Data API v3

1. Go to https://console.cloud.google.com → create a project → *APIs & Services → Library* → enable **YouTube Data API v3**.
2. *OAuth consent screen* → External → fill in the app name and your email → add the scope `.../auth/youtube.upload` → add yourself as a test user.
3. **Important:** click **Publish app** (move it to *In production*). While the app is in *Testing*, Google expires refresh tokens after 7 days and the daily job stops working. An unverified app is fine for your own channel; just click through the warning when you log in.
4. *Credentials → Create credentials → OAuth client ID* → **Desktop app** → download the JSON file.
5. On your own computer:
   ```bash
   pip install google-auth-oauthlib
   python tools/get_youtube_token.py client_secret_xxx.json
   ```
   Log in with the channel's Google account. The script prints `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` and `YOUTUBE_REFRESH_TOKEN`.
6. **Audit note:** Google locks videos uploaded through new, un-audited API projects to **Private**. To publish them publicly, submit the free [YouTube API Services audit form](https://support.google.com/youtube/contact/yt_api_form). Until it is approved, change the video to Public by hand in YouTube Studio.
7. Uploads set `containsSyntheticMedia=true`, which is YouTube's "altered or synthetic content" disclosure. If your channel is aimed at children, set the repo variable `YOUTUBE_MADE_FOR_KIDS=true`.

### 5. Add GitHub Secrets

In the repo go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Required |
|---|---|
| `GROQ_API_KEY` / `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` | at least one |
| `CLOUDFLARE_ACCOUNT_ID` | ✅ |
| `CLOUDFLARE_API_TOKEN` | ✅ |
| `R2_ACCESS_KEY_ID` | ✅ |
| `R2_SECRET_ACCESS_KEY` | ✅ |
| `R2_BUCKET` | ✅ |
| `R2_PUBLIC_BASE_URL` | optional |
| `IG_USER_ID` | ✅ |
| `IG_ACCESS_TOKEN` | ✅ |
| `YOUTUBE_CLIENT_ID` | ✅ |
| `YOUTUBE_CLIENT_SECRET` | ✅ |
| `YOUTUBE_REFRESH_TOKEN` | ✅ |

Optional **Variables** (on the *Variables* tab): `STORY_LANGUAGE` (`english` or `hindi`), `LLM_PROVIDER`, `LLM_FALLBACK_ORDER`, `ANTHROPIC_MODEL`, `TTS_VOICE`, `YOUTUBE_PRIVACY` (`public`/`unlisted`/`private`), `YOUTUBE_MADE_FOR_KIDS`, `IG_GRAPH_HOST`.

Also check **Settings → Actions → General → Workflow permissions** is set to **Read and write** so the bot can commit `stories.csv`.

### 6. First run

1. Go to **Actions → Daily animal story video → Run workflow** and tick **Dry run**. This generates everything but publishes nothing. Download the `videos-N` artifact and watch the Reel.
2. If you're happy with it, run again without Dry run, or just wait for the daily schedule: **10:00 AM IST** (`30 4 * * *` UTC). To change the time, edit the cron line in `.github/workflows/daily_video.yml`.

---

## Local testing

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
# FFmpeg must be installed: sudo apt install ffmpeg   |  brew install ffmpeg  |  winget install ffmpeg
cp .env.example .env    # fill in your keys

python main.py --mock --all-parts   # 100% offline: fake script, placeholder images, test tone
python main.py --dry-run            # real script/voice/images for the next part, no posting
python main.py --dry-run --all-parts --story-id 2   # render a whole story + full YouTube video
python main.py                      # the real thing (posts to Instagram/YouTube)
```

`--dry-run` and `--mock` never change `stories.csv`. A dry-run script is saved to `output/dryrun_story_{id}.json`, not to `scripts/`.

## Reliability notes

- State is saved **after every successful post**. If YouTube fails after the last Reel went out, the story stays `Awaiting YouTube` and the next run only retries the YouTube step.
- The clean parts are uploaded to R2 **before** Instagram publishing, so the final stitch always has its inputs. If a part is missing anyway, it is re-rendered from the saved script.
- If one scene image fails (for example, a safety-filter false positive), the previous image is reused instead of cancelling the day's post.
- Video specs: 1080×1920, H.264 `yuv420p`, 30 fps, AAC 48 kHz, `+faststart`. All of these are accepted by both Instagram Reels and YouTube.
