"""URL canonicalization, query-parameter stripping, and short-link resolution."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import httpx

from models import Platform

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
_TIKTOK_VIDEO_RE = re.compile(r"^/@([^/]+)/(video|photo)/(\d+)(?:/.*)?$", re.IGNORECASE)
_INSTAGRAM_REEL_RE = re.compile(
    r"^(?:/[^/]+)?/(reel|reels|p|tv)/([A-Za-z0-9_-]+)(?:/.*)?$",
    re.IGNORECASE,
)

_SHORT_LINK_HOSTS = frozenset({
    "vm.tiktok.com",
    "vt.tiktok.com",
    "instagr.am",
    "www.instagr.am",
})


class UnsupportedPlatformError(ValueError):
    """Raised when a URL does not belong to YouTube, TikTok, or Instagram."""


class InvalidVideoURLError(ValueError):
    """Raised when a URL is malformed or does not point to a supported video/reel."""


def _ensure_scheme(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise InvalidVideoURLError("Video URL cannot be empty.")
    if "://" not in url:
        url = f"https://{url}"
    return url


def _clean_host(netloc: str) -> str:
    host = netloc.split("@")[-1].split(":")[0].lower().strip(".")
    return host


def detect_platform(url: str) -> Platform:
    """Detect the video platform from a URL hostname."""
    parsed = urlparse(_ensure_scheme(url))
    host = _clean_host(parsed.netloc)

    if host in {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        return Platform.YOUTUBE
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return Platform.TIKTOK
    if host in {"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am", "www.instagr.am"}:
        return Platform.INSTAGRAM

    raise UnsupportedPlatformError(
        f"Unsupported platform host {host!r}. Supported platforms: YouTube, TikTok, Instagram."
    )


def is_short_link(url: str) -> bool:
    """Return True if the URL uses a redirect short-link that must be resolved via HTTP."""
    parsed = urlparse(_ensure_scheme(url))
    host = _clean_host(parsed.netloc)
    if host in _SHORT_LINK_HOSTS:
        return True
    if host.endswith("tiktok.com") and parsed.path.lower().startswith("/t/"):
        return True
    return False


def extract_youtube_video_id(url: str) -> str:
    """Extract the canonical YouTube video ID from Shorts, watch, or youtu.be URLs."""
    parsed = urlparse(_ensure_scheme(url))
    host = _clean_host(parsed.netloc)
    path_parts = [part for part in parsed.path.split("/") if part]

    video_id: str | None = None
    if host == "youtu.be":
        if path_parts:
            video_id = path_parts[0]
    elif path_parts and path_parts[0].lower() in {"shorts", "embed", "live", "v"}:
        if len(path_parts) >= 2:
            video_id = path_parts[1]
    elif parsed.path.rstrip("/") == "/watch" or parsed.path == "":
        query = parse_qs(parsed.query)
        if "v" in query and query["v"]:
            video_id = query["v"][0]

    if not video_id or not _YOUTUBE_ID_RE.match(video_id):
        raise InvalidVideoURLError(f"Could not extract a valid YouTube video ID from {url!r}.")
    return video_id


def normalize_video_url_sync(url: str) -> tuple[Platform, str]:
    """Synchronously canonicalize a resolved video URL and strip tracking query params."""
    ensured = _ensure_scheme(url)
    parsed = urlparse(ensured)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidVideoURLError(f"Invalid URL: {url!r}")

    platform = detect_platform(ensured)

    if platform == Platform.YOUTUBE:
        video_id = extract_youtube_video_id(ensured)
        return Platform.YOUTUBE, f"https://www.youtube.com/watch?v={video_id}"

    # Strip all query parameters, fragments, and trailing slashes for TikTok and Instagram.
    clean_path = parsed.path.rstrip("/")

    if platform == Platform.TIKTOK:
        match = _TIKTOK_VIDEO_RE.match(clean_path)
        if not match:
            raise InvalidVideoURLError(
                f"Invalid TikTok video URL: {url!r}. Expected format like https://www.tiktok.com/@user/video/12345"
            )
        handle, kind, video_id = match.groups()
        return Platform.TIKTOK, f"https://www.tiktok.com/@{handle.lower()}/{kind.lower()}/{video_id}"

    if platform == Platform.INSTAGRAM:
        match = _INSTAGRAM_REEL_RE.match(clean_path)
        if not match:
            raise InvalidVideoURLError(
                f"Invalid Instagram Reel/Post URL: {url!r}. Expected format like https://www.instagram.com/reel/SHORTCODE"
            )
        kind, shortcode = match.groups()
        canonical_kind = "reel" if kind.lower() in {"reel", "reels"} else kind.lower()
        return Platform.INSTAGRAM, f"https://www.instagram.com/{canonical_kind}/{shortcode}"

    raise UnsupportedPlatformError(f"Unsupported platform: {platform}")


async def resolve_short_url(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,
) -> str:
    """Resolve HTTP redirects for short links (e.g., vm.tiktok.com, tiktok.com/t/, instagr.am)."""
    ensured = _ensure_scheme(url)
    headers = {"User-Agent": BROWSER_USER_AGENT}

    async def _do_resolve(http_client: httpx.AsyncClient) -> str:
        try:
            response = await http_client.head(ensured, headers=headers, follow_redirects=True)
            if response.status_code in {403, 405}:
                response = await http_client.get(ensured, headers=headers, follow_redirects=True)
            return str(response.url)
        except httpx.HTTPError as exc:
            raise InvalidVideoURLError(f"Failed to resolve short link {url!r}: {exc}") from exc

    if client is not None:
        return await _do_resolve(client)

    async with httpx.AsyncClient(timeout=timeout) as temp_client:
        return await _do_resolve(temp_client)


async def normalize_video_url(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[Platform, str]:
    """Resolve short-links if needed and return (Platform, canonical_normalized_url)."""
    ensured = _ensure_scheme(url)
    detect_platform(ensured)

    target = ensured
    if is_short_link(ensured):
        target = await resolve_short_url(ensured, client=client)

    return normalize_video_url_sync(target)
