"""Upload one finished video file (e.g. a YouTube Short) using the repo's YouTube secrets.

Used by .github/workflows/upload_video.yml:
  python tools/upload_video.py <path> "<title>" "<description>" "<comma,separated,tags>"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import publish  # noqa: E402


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit('Usage: upload_video.py <path> "<title>" ["<description>"] ["tag1,tag2"]')
    path = Path(sys.argv[1])
    if not path.exists():
        sys.exit(f"File not found: {path}")
    title = sys.argv[2]
    description = sys.argv[3] if len(sys.argv) > 3 else ""
    tags = [t.strip() for t in (sys.argv[4] if len(sys.argv) > 4 else "").split(",") if t.strip()]
    url = publish.youtube_upload(path, title, description, tags)
    print(f"UPLOADED: {url}")


if __name__ == "__main__":
    main()
