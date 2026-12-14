"""Publish JSON article files through the protected public article API."""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path


def request(url, method, token, body, content_type):
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Article API returned HTTP {exc.code}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default="content/public-articles")
    parser.add_argument("--assets-dir", default="content/public-articles/assets")
    parser.add_argument("--base-url", default=os.getenv("PUBLIC_ARTICLE_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--slug", help="Publish one article by its filename slug")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kinopub_parser.settings")
    import django

    django.setup()
    from django.conf import settings

    token = settings.PUBLIC_ARTICLE_API_TOKEN
    if not token:
        sys.exit("PUBLIC_ARTICLE_API_TOKEN is not configured in this environment")

    directory = Path(args.directory)
    assets = Path(args.assets_dir)
    files = [directory / f"{args.slug}.json"] if args.slug else sorted(directory.glob("*.json"))
    if not files or any(not file.is_file() for file in files):
        sys.exit("No matching article JSON files found")

    base = args.base_url.rstrip("/")
    for path in files:
        article = json.loads(path.read_text(encoding="utf-8"))
        slug = path.stem

        def resolve_asset(image):
            if not isinstance(image, dict):
                return
            source = image.get("src", "")
            if source.startswith("asset:"):
                filename = source.removeprefix("asset:")
                if (
                    not re.fullmatch(
                        r"[A-Za-z0-9_-][A-Za-z0-9._-]*\.(?:png|jpe?g|webp)",
                        filename,
                        re.IGNORECASE,
                    )
                    or ".." in filename
                ):
                    raise ValueError(f"Invalid committed article asset path in {slug}")
                local_image = assets / slug / filename
                if not local_image.is_file():
                    raise FileNotFoundError(f"Article image not found: {local_image}")
                image["src"] = f"/articles/assets/{slug}/{filename}"

        for block in article.get("content_blocks", []):
            resolve_asset(block)
            # Procedure screenshots are nested on their matching step, so each
            # action keeps its own evidence and a stable, Git-backed URL.
            resolve_asset(block.get("image"))
        request(
            f"{base}/api/internal/articles/{slug}/",
            "PUT",
            token,
            json.dumps(article, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )
        print(f"Published {slug}")


if __name__ == "__main__":
    main()
