"""Run ONCE on your own computer to get a YouTube refresh token.

  pip install google-auth-oauthlib
  python tools/get_youtube_token.py path/to/client_secret.json

A browser opens -> log in with the Google account that owns the YouTube channel
-> allow access. The script prints YOUTUBE_CLIENT_ID / SECRET / REFRESH_TOKEN
for your GitHub Secrets. Never commit client_secret.json.
"""
import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: python tools/get_youtube_token.py client_secret.json")
    flow = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    with open(sys.argv[1], encoding="utf-8") as fh:
        info = json.load(fh)
    info = info.get("installed") or info.get("web") or {}
    print("\nAdd these as GitHub Secrets:\n")
    print(f"YOUTUBE_CLIENT_ID={info.get('client_id')}")
    print(f"YOUTUBE_CLIENT_SECRET={info.get('client_secret')}")
    print(f"YOUTUBE_REFRESH_TOKEN={creds.refresh_token}")


if __name__ == "__main__":
    main()
