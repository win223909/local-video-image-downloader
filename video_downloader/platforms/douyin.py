from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import ssl
from typing import Any
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, urlparse

from video_downloader.browser_session import BrowserResolveResult, default_http_headers

import certifi


DOUYIN_HOSTS = {"douyin.com", "www.douyin.com", "v.douyin.com", "iesdouyin.com", "www.iesdouyin.com"}
CONTENT_ID_PATTERN = re.compile(
    r"(?:douyin\.com/(?:video|note|slides)/|aweme_id=|modal_id=|note_id=|item_id=)(?P<id>\d{10,})"
)
IMAGE_PAGE_PATTERN = re.compile(r"douyin\.com/(?:note|slides)/\d{10,}")
IMAGE_POST_INFO_KEYS = ("image_post_info", "imagePost", "image_post", "imagePostInfo")
IMAGE_CONTAINER_KEYS = (
    "images",
    "image_infos",
    "image_list",
    "imageList",
    "image_infos_v2",
    "image_list_v2",
)
IMAGE_POST_MEDIA_TYPES = {"2", "42", "image", "photo", "image_post", "imagepost", "slides"}
IMAGE_POST_AWEME_TYPES = {"68", "image", "photo", "slides"}
ROUTER_DATA_MARKER = "window._ROUTER_DATA = "
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)


@dataclass(frozen=True)
class DouyinShareInfo:
    aweme_id: str
    title: str
    uploader: str
    webpage_url: str
    media_type: str
    play_url: str | None
    image_urls: list[str]
    thumbnail_url: str | None
    duration: int | None
    width: int | None
    height: int | None
    http_headers: dict[str, str]
    image_candidates: list[list[str]] = field(default_factory=list)
    play_candidates: list[str] = field(default_factory=list)


def is_douyin_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host in DOUYIN_HOSTS or host.endswith(".douyin.com")


def extract_video_id(*values: str | None) -> str | None:
    for value in values:
        if not value:
            continue
        match = CONTENT_ID_PATTERN.search(value)
        if match:
            return match.group("id")
    return None


def normalized_video_url(result: BrowserResolveResult) -> str | None:
    video_id = extract_video_id(result.final_url, result.canonical_url, result.html_excerpt)
    if video_id:
        return f"https://www.douyin.com/video/{video_id}"
    return None


def resolve_share_info(url: str, timeout: int = 20) -> DouyinShareInfo | None:
    target = mobile_share_url(url)
    html, final_url = fetch_mobile_share_page(target, timeout=timeout)
    router_data = parse_router_data(html)
    item = find_aweme_item(router_data, extract_video_id(url, final_url))
    if not item:
        return None
    return share_info_from_item(item, final_url)


def share_info_from_browser_result(result: BrowserResolveResult) -> DouyinShareInfo | None:
    expected_id = extract_video_id(result.final_url, result.canonical_url)
    if not expected_id:
        return None
    for item in result.douyin_detail_items:
        if str(item.get("aweme_id") or "") == expected_id:
            return share_info_from_item(item, result.final_url)
    return None


def share_info_from_item(item: dict[str, Any], final_url: str) -> DouyinShareInfo | None:
    aweme_id = str(item.get("aweme_id") or item.get("group_id_str") or "")
    if not aweme_id:
        return None

    video = item.get("video") or {}
    image_urls = collect_image_urls(item)
    image_post = is_image_post(item, final_url, image_urls=image_urls)
    if image_post and not image_urls:
        return None
    streams = {} if image_post else playback_streams(video)
    play_candidates = list(streams)
    play_url = None if image_post else preferred_play_addr(play_candidates, final_url)
    if not play_url and not image_urls:
        return None

    duration_ms = video.get("duration")
    duration = int(duration_ms / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 1000 else duration_ms
    page_kind = "note" if image_post else "video"
    webpage_url = f"https://www.douyin.com/{page_kind}/{aweme_id}"
    thumbnail_url = (
        first_url(video.get("cover"))
        or first_url(video.get("origin_cover"))
        or first_url(video.get("dynamic_cover"))
        or (image_urls[0] if image_urls else None)
    )
    return DouyinShareInfo(
        aweme_id=aweme_id,
        title=str(item.get("desc") or ("抖音图文" if image_post else "抖音视频")),
        uploader=str((item.get("author") or {}).get("nickname") or "未知作者"),
        webpage_url=webpage_url,
        media_type="image" if image_post else "video",
        play_url=play_url,
        image_urls=image_urls,
        thumbnail_url=thumbnail_url,
        duration=int(duration) if isinstance(duration, (int, float)) else None,
        width=streams[play_url][0] if play_url else None,
        height=streams[play_url][1] if play_url else None,
        http_headers={
            **default_http_headers(final_url or webpage_url),
            "User-Agent": MOBILE_USER_AGENT,
            "Referer": final_url or webpage_url,
        },
        image_candidates=collect_image_candidates(item),
        play_candidates=[candidate for candidate in play_candidates if candidate != play_url],
    )


def mobile_share_url(url: str) -> str:
    video_id = extract_video_id(url)
    if video_id:
        return f"https://www.iesdouyin.com/share/video/{video_id}/"
    return url


def looks_like_image_page(*values: str | None) -> bool:
    return any(value and IMAGE_PAGE_PATTERN.search(value) for value in values)


def fetch_mobile_share_page(url: str, timeout: int) -> tuple[str, str]:
    request = Request(
        url,
        headers={
            "User-Agent": MOBILE_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    with urlopen(request, timeout=timeout, context=ssl_context()) as response:
        body = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        return body.decode(charset, errors="ignore"), response.geturl()


def ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


def parse_router_data(html: str) -> dict[str, Any]:
    start = html.find(ROUTER_DATA_MARKER)
    if start < 0:
        return {}
    start += len(ROUTER_DATA_MARKER)
    end = html.find("</script>", start)
    if end < 0:
        return {}
    raw = html[start:end].strip().rstrip(";")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def find_aweme_item(data: dict[str, Any], expected_id: str | None = None) -> dict[str, Any] | None:
    for item in iter_aweme_items(data):
        aweme_id = str(item.get("aweme_id") or item.get("group_id_str") or "")
        if expected_id and aweme_id != expected_id:
            continue
        if (
            first_url((item.get("video") or {}).get("play_addr"))
            or collect_image_urls(item)
            or is_image_post(item)
        ):
            return item
    return None


def iter_aweme_items(value: Any):
    if isinstance(value, dict):
        item_list = value.get("item_list")
        if isinstance(item_list, list):
            for item in item_list:
                if isinstance(item, dict):
                    yield item
        for child in value.values():
            yield from iter_aweme_items(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_aweme_items(child)


def first_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    if not isinstance(value, dict):
        return None
    for key in ("url_list", "urlList", "urls", "download_url_list", "downloadUrlList"):
        urls = value.get(key)
        if not isinstance(urls, list):
            continue
        for url in urls:
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    url = value.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    return None


def playback_ratio(url: str) -> int | None:
    value = parse_qs(urlparse(url).query).get("ratio", [""])[0]
    return int(value[:-1]) if re.fullmatch(r"\d{3,4}p", value) else None


def playback_streams(video: dict[str, Any]) -> dict[str, tuple[int | None, int | None]]:
    # The post dimensions describe the upload, not necessarily the public rendition.
    addresses = [video.get("play_addr")]
    rates = video.get("bit_rate")
    if isinstance(rates, list):
        addresses.extend(rate.get("play_addr") for rate in rates if isinstance(rate, dict))
    streams = {}
    for address in addresses:
        width = as_int(address.get("width")) if isinstance(address, dict) else None
        height = as_int(address.get("height")) if isinstance(address, dict) else None
        for url in collect_urls_from_values([address]):
            ratio = playback_ratio(url)
            size = min(width or 0, height or 0)
            dimensions = (width, height) if size > 0 and ratio in (None, size) else (None, None)
            streams[url] = (ratio or size, dimensions)
    return {url: dims for url, (_, dims) in sorted(streams.items(), key=lambda item: -item[1][0])}


def preferred_play_addr(value: Any, referer: str | None) -> str | None:
    candidates = collect_urls_from_values([value])
    for url in candidates:
        if preferred_video_url(url, referer):
            return url
    return candidates[0] if candidates else None


def preferred_video_url(url: str | None, referer: str | None) -> str | None:
    if not url:
        return None
    headers = {
        **default_http_headers(referer or url),
        "User-Agent": MOBILE_USER_AGENT,
        "Referer": referer or url,
    }
    return url if video_url_works(url, headers) else None


def video_url_works(url: str, headers: dict[str, str]) -> bool:
    request = Request(url, headers={**headers, "Range": "bytes=0-1"})
    try:
        with urlopen(request, timeout=6, context=ssl_context()) as response:
            content_type = (response.headers.get("content-type") or "").lower()
            return 200 <= getattr(response, "status", 200) < 400 and "video" in content_type
    except OSError:
        return False


def dedupe_urls(urls: list[str | None]) -> list[str]:
    result: list[str] = []
    for url in urls:
        if url and url not in result:
            result.append(url)
    return result


def collect_image_urls(item: dict[str, Any]) -> list[str]:
    return [candidates[0] for candidates in collect_image_candidates(item)]


def collect_image_candidates(item: dict[str, Any]) -> list[list[str]]:
    groups: list[list[str]] = []
    seen: set[str] = set()
    for image in iter_image_entries(item):
        candidates = image_url_candidates(image)
        if candidates and not seen.intersection(candidates):
            groups.append(candidates)
            seen.update(candidates)
    return groups


def iter_image_entries(item: dict[str, Any]):
    containers: list[Any] = [item.get(key) for key in IMAGE_CONTAINER_KEYS]
    for info_key in IMAGE_POST_INFO_KEYS:
        image_post_info = item.get(info_key)
        if isinstance(image_post_info, dict):
            containers.extend(image_post_info.get(key) for key in IMAGE_CONTAINER_KEYS)
        elif isinstance(image_post_info, list):
            containers.append(image_post_info)
    for container in containers:
        if isinstance(container, list):
            for image in container:
                if isinstance(image, (dict, str)):
                    yield image


def image_url_candidates(image: Any) -> list[str]:
    if isinstance(image, str):
        return [image] if image.startswith(("http://", "https://")) else []
    if not isinstance(image, dict):
        return []
    clean_candidates: list[Any] = [
        image.get("download_url"),
        image.get("download_url_list"),
        image.get("downloadUrl"),
        image.get("downloadUrlList"),
        image.get("origin_url"),
        image.get("originUrl"),
        image.get("origin_image"),
        image.get("originImage"),
        image.get("display_image"),
        image.get("displayImage"),
        image.get("url"),
        image.get("url_list"),
        image.get("urlList"),
        image.get("large"),
    ]
    urls = collect_urls_from_values(clean_candidates)
    if urls:
        return urls

    fallback_candidates = [
        value
        for key, value in image.items()
        if "watermark" not in str(key).lower() and "avatar" not in str(key).lower()
    ]
    return collect_urls_from_values(fallback_candidates)


def collect_urls_from_values(values: list[Any]) -> list[str]:
    urls: list[str] = []
    for value in values:
        for url in iter_urls(value):
            if url not in urls:
                urls.append(url)
    return urls


def iter_urls(value: Any):
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            yield value
        return
    if isinstance(value, list):
        for child in value:
            yield from iter_urls(child)
        return
    if isinstance(value, dict):
        direct = first_url(value)
        if direct:
            yield direct
        for key in ("url_list", "urlList", "urls", "download_url_list", "downloadUrlList"):
            yield from iter_urls(value.get(key))


def is_image_post(
    item: dict[str, Any],
    final_url: str | None = None,
    *,
    image_urls: list[str] | None = None,
) -> bool:
    if looks_like_image_page(final_url):
        return True

    for key in ("is_slides", "is_image_post", "isImagePost"):
        if item.get(key) is True:
            return True
    media_type = str(item.get("media_type") or item.get("mediaType") or "").lower()
    if media_type in IMAGE_POST_MEDIA_TYPES:
        return True
    aweme_type = str(item.get("aweme_type") or item.get("awemeType") or "").lower()
    if aweme_type in IMAGE_POST_AWEME_TYPES:
        return True

    if image_urls is None:
        image_urls = collect_image_urls(item)
    if image_urls:
        return True
    return any(True for _ in iter_image_entries(item))


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def looks_like_homepage(result: BrowserResolveResult) -> bool:
    parsed = urlparse(result.final_url)
    path = parsed.path.rstrip("/")
    return parsed.netloc.endswith("douyin.com") and path in {"", "/home", "/jingxuan"}
