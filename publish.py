"""Publishing: Cloudflare R2 (temporary hosting + part storage), Instagram Reels, YouTube."""
from __future__ import annotations

import time
from pathlib import Path

import requests

from utils import PipelineError, env, env_bool, get_logger

log = get_logger("publish")


# ---------------------------------------------------------------------------
# Cloudflare R2 (S3-compatible)
# ---------------------------------------------------------------------------

def _r2_client():
    import boto3  # lazy import so --dry-run / --mock work without boto3
    from botocore.config import Config

    account = env("CLOUDFLARE_ACCOUNT_ID", required=True)
    return boto3.client(
        "s3",
        endpoint_url=env("R2_ENDPOINT_URL", f"https://{account}.r2.cloudflarestorage.com"),
        aws_access_key_id=env("R2_ACCESS_KEY_ID", required=True),
        aws_secret_access_key=env("R2_SECRET_ACCESS_KEY", required=True),
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
    )


def _bucket() -> str:
    return env("R2_BUCKET", required=True)


def r2_upload(path: Path, key: str) -> None:
    log.info("R2 upload %s -> %s", path.name, key)
    _r2_client().upload_file(
        str(path), _bucket(), key, ExtraArgs={"ContentType": "video/mp4"}
    )


def r2_public_url(key: str) -> str:
    """Public URL Instagram's servers can download from.

    Uses R2_PUBLIC_BASE_URL (r2.dev subdomain or custom domain) when set,
    otherwise a 6-hour pre-signed GET URL (bucket can stay private)."""
    base = env("R2_PUBLIC_BASE_URL")
    if base:
        return f"{base.rstrip('/')}/{key}"
    return _r2_client().generate_presigned_url(
        "get_object", Params={"Bucket": _bucket(), "Key": key}, ExpiresIn=6 * 3600
    )


def r2_download(key: str, path: Path) -> Path:
    log.info("R2 download %s -> %s", key, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _r2_client().download_file(_bucket(), key, str(path))
    return path


def r2_exists(key: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        _r2_client().head_object(Bucket=_bucket(), Key=key)
        return True
    except ClientError:
        return False


def r2_delete(key: str) -> None:
    try:
        _r2_client().delete_object(Bucket=_bucket(), Key=key)
        log.info("R2 deleted %s", key)
    except Exception as exc:  # cleanup must never fail the run
        log.warning("R2 delete failed for %s: %s", key, exc)


def r2_delete_prefix(prefix: str) -> None:
    try:
        client = _r2_client()
        resp = client.list_objects_v2(Bucket=_bucket(), Prefix=prefix)
        for obj in resp.get("Contents", []):
            client.delete_object(Bucket=_bucket(), Key=obj["Key"])
            log.info("R2 deleted %s", obj["Key"])
    except Exception as exc:
        log.warning("R2 prefix cleanup failed for %s: %s", prefix, exc)


# ---------------------------------------------------------------------------
# Instagram Graph API (Reels)
# ---------------------------------------------------------------------------

def _graph_base() -> str:
    host = env("IG_GRAPH_HOST", "graph.facebook.com")
    version = env("IG_API_VERSION", "v21.0")
    return f"https://{host}/{version}"


def _ig_call(method: str, path: str, **params) -> dict:
    params["access_token"] = env("IG_ACCESS_TOKEN", required=True)
    url = f"{_graph_base()}/{path.lstrip('/')}"
    for attempt in range(1, 4):
        try:
            resp = requests.request(method, url, data=params if method == "POST" else None,
                                    params=params if method == "GET" else None, timeout=60)
        except requests.RequestException as exc:
            log.warning("Instagram network error (%s), retry %d", exc, attempt)
            time.sleep(5 * attempt)
            continue
        data = resp.json() if resp.content else {}
        if resp.status_code >= 500:
            log.warning("Instagram %s, retry %d", resp.status_code, attempt)
            time.sleep(5 * attempt)
            continue
        if resp.status_code >= 400 or "error" in data:
            raise PipelineError(f"Instagram API error {resp.status_code}: {data.get('error', data)}")
        return data
    raise PipelineError(f"Instagram API unreachable: {method} {path}")


def instagram_publish_reel(video_url: str, caption: str) -> dict:
    """Create a REELS container, wait until FINISHED, publish. Returns {'id','permalink'}."""
    ig_user = env("IG_USER_ID", required=True)
    params = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
    }
    if env_bool("IG_MARK_AI_GENERATED", True):
        params["is_ai_generated"] = "true"

    try:
        container = _ig_call("POST", f"{ig_user}/media", **params)
    except PipelineError as exc:
        # If this API version/account does not accept the AI flag, retry without it
        if "is_ai_generated" in params and "is_ai_generated" in str(exc):
            log.warning("Instagram rejected is_ai_generated; retrying without it: %s", exc)
            params.pop("is_ai_generated")
            container = _ig_call("POST", f"{ig_user}/media", **params)
        else:
            raise
    creation_id = container["id"]
    log.info("Instagram container %s created, waiting for processing...", creation_id)

    deadline = time.time() + int(env("IG_PROCESSING_TIMEOUT", "900"))
    status = None
    while time.time() < deadline:
        info = _ig_call("GET", creation_id, fields="status_code,status")
        status = info.get("status_code")
        if status == "FINISHED":
            break
        if status in {"ERROR", "EXPIRED"}:
            raise PipelineError(f"Instagram processing failed: {info}")
        time.sleep(10)
    if status != "FINISHED":
        raise PipelineError(f"Instagram processing timed out (last status: {status})")

    media_id = None
    for attempt in range(1, 6):
        try:
            media_id = _ig_call("POST", f"{ig_user}/media_publish", creation_id=creation_id)["id"]
            break
        except PipelineError as exc:  # "media not ready" happens occasionally right after FINISHED
            log.warning("media_publish attempt %d failed: %s", attempt, exc)
            time.sleep(10 * attempt)
    if not media_id:
        raise PipelineError("Instagram media_publish failed after retries")

    permalink = ""
    try:
        permalink = _ig_call("GET", media_id, fields="permalink").get("permalink", "")
    except PipelineError:
        pass
    log.info("Instagram Reel published: %s %s", media_id, permalink)
    return {"id": media_id, "permalink": permalink}


# ---------------------------------------------------------------------------
# YouTube Data API v3
# ---------------------------------------------------------------------------

def _youtube_client():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=env("YOUTUBE_REFRESH_TOKEN", required=True),
        client_id=env("YOUTUBE_CLIENT_ID", required=True),
        client_secret=env("YOUTUBE_CLIENT_SECRET", required=True),
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def _yt_lang() -> str:
    lang = env("YOUTUBE_LANGUAGE")
    if lang:
        return lang
    return "hi" if (env("STORY_LANGUAGE", "english") or "").lower().startswith("hi") else "en"


def youtube_upload(video: Path, title: str, description: str, tags: list[str],
                   thumbnail: Path | None = None) -> str:
    """Resumable upload with containsSyntheticMedia=True. Returns the video URL."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    youtube = _youtube_client()
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": env("YOUTUBE_CATEGORY_ID", "1"),  # 1 = Film & Animation
            "defaultLanguage": _yt_lang(),
            "defaultAudioLanguage": _yt_lang(),
        },
        "status": {
            "privacyStatus": env("YOUTUBE_PRIVACY", "public"),
            "selfDeclaredMadeForKids": env_bool("YOUTUBE_MADE_FOR_KIDS", False),
            "containsSyntheticMedia": True,
            "embeddable": True,
        },
    }
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log.info("YouTube upload %d%%", int(status.progress() * 100))
        except HttpError as exc:
            if exc.resp.status in (500, 502, 503, 504) and retries < 6:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise PipelineError(f"YouTube upload failed: {exc}") from exc
    video_id = response["id"]
    url = f"https://youtu.be/{video_id}"
    log.info("YouTube video uploaded: %s", url)

    if thumbnail and thumbnail.exists() and env_bool("YOUTUBE_SET_THUMBNAIL", True):
        try:  # needs a phone-verified channel; never fail the run for it
            youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(thumbnail))).execute()
            log.info("YouTube thumbnail set")
        except Exception as exc:
            log.warning("Could not set thumbnail (channel may need verification): %s", exc)
    return url
