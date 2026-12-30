"""Instagram photos and albums without a login, read from the public embed page.

Without cookies gallery-dl gets 401 from Instagram's API, but /embed/captioned/ still shows public posts
(the method Open EasyX uses). Videos stay with yt-dlp, which needs no login for public reels.
"""

import html
import json
import re
from pathlib import Path
from urllib.parse import urlparse

_POST = re.compile(r"^https?://(?:www\.|m\.)?instagram\.com/(?:[\w.]+/)?(?:p|reels?|tv)/([\w-]+)", re.IGNORECASE)
_CONTEXT = re.compile(r'"contextJSON":("(?:[^"\\]|\\.)*")')
_IMG = re.compile(r'<img\b[^>]*\bclass="[^"]*EmbeddedMediaImage[^"]*"[^>]*>', re.IGNORECASE)
_CDN = (".cdninstagram.com", ".fbcdn.net")
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4"}


def shortcode(url: str) -> str | None:
    m = _POST.match(url)
    return m.group(1) if m else None


def parse(page: str) -> dict:
    """{'uploader', 'items': [media url, ...], 'sure'} from an embed page. Raises when it is not whole.

    'sure' is False when the page only shows a picture: for a video post that would be its cover."""
    m = _CONTEXT.search(page)
    media = None
    if m:
        media = ((json.loads(json.loads(m.group(1))) or {}).get("gql_data") or {}).get("shortcode_media")
    if media:
        edges = (media.get("edge_sidecar_to_children") or {}).get("edges") or []
        nodes = [e["node"] for e in edges] or [media]
        items = [n.get("video_url") or (None if n.get("is_video") else n.get("display_url")) for n in nodes]
        if not all(items):
            raise ValueError("Instagram embed page left out part of the post")
        return {"uploader": (media.get("owner") or {}).get("username"), "items": items, "sure": True}
    if '"isSidecar":true' in page:
        raise ValueError("Instagram embed page shows only the first picture of this album")
    tag = _IMG.search(page)
    src = re.search(r'\bsrc="([^"]+)"', tag.group(0)) if tag else None
    if not src:
        raise ValueError("Instagram embed page shows no picture (private, removed or video post)")
    user = re.search(r'\balt="Instagram post shared by (?:@|&#064;)([\w.]+)"', tag.group(0))
    return {"uploader": user.group(1) if user else None, "items": [html.unescape(src.group(1))],
            "sure": False}


def _get(url: str, timeout: int = 60):
    from curl_cffi import requests

    r = requests.get(url, impersonate="chrome", timeout=timeout)
    r.raise_for_status()
    return r


def look_up(url: str) -> dict:
    return parse(_get(f"https://www.instagram.com/p/{shortcode(url)}/embed/captioned/", 20).text)


def download(url: str, base_dir: str) -> list[str]:
    """Save every picture and video of a public post; the folder layout is gallery-dl's."""
    code, post = shortcode(url), look_up(url)
    user = re.sub(r"[^\w.-]", "", post["uploader"] or "").strip(".") or "unknown"
    out = Path(base_dir) / "instagram" / user
    out.mkdir(parents=True, exist_ok=True)
    files = []
    for n, src in enumerate(post["items"], 1):
        parts = urlparse(src)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(_CDN):
            raise ValueError("Instagram embed page points outside Instagram's media servers")
        r = _get(src)
        ext = _EXT.get(r.headers.get("content-type", "").split(";")[0].strip().lower())
        if not ext or not r.content:
            raise ValueError("Instagram did not return a picture or video")
        path = out / f"{code}_{n}.{ext}"
        path.write_bytes(r.content)
        files.append(str(path))
    return files
