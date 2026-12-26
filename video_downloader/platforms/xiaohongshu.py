from __future__ import annotations

import re
from urllib.parse import urlsplit

from video_downloader.browser_session import BrowserResolveResult, default_http_headers
from video_downloader.core import (
    ImageItem, VideoDownloaderError, VideoInfo, image_ext_from_url, make_direct_video_info, make_image_info,
)


SHORT_HOSTS = {"xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"}


def note_id(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.netloc.lower() not in {"www.xiaohongshu.com", "xiaohongshu.com"}:
        return None
    match = re.fullmatch(r"/(?:explore|discovery/item)/([a-fA-F0-9]+)/?", parsed.path)
    return match.group(1) if match else None


def public_url(url: str) -> str:
    return urlsplit(url)._replace(query="", fragment="").geturl()


def media_urls(values: list) -> list[str]:
    urls = []
    for value in values:
        if not isinstance(value, str) or value in urls:
            continue
        try:
            parsed = urlsplit(value)
        except ValueError:
            continue
        if parsed.scheme in {"https", "http"} and parsed.netloc.lower().endswith((".xhscdn.com", ".xiaohongshu.com")):
            urls.append(value)
    return urls


def note_info(requested_url: str, page: BrowserResolveResult) -> VideoInfo:
    note = page.xhs_note
    current = note_id(page.final_url)
    expected = note_id(requested_url)
    if not expected or current != expected or not isinstance(note, dict) or note.get("noteId") != current:
        raise VideoDownloaderError("小红书没有返回目标笔记，请重新复制完整的公开笔记链接。", code="unverified_media")

    # Never send the share parameters to the media CDN or persist them in the result.
    webpage = public_url(page.final_url)
    common = dict(
        title=str(note.get("title") or note.get("desc") or page.title or "小红书"),
        uploader=str(note.get("nickname") or "未知作者"),
        webpage_url=webpage, video_id=current, extractor="XiaoHongShu",
        http_headers=default_http_headers("https://www.xiaohongshu.com/"),
    )
    if note.get("type") == "video":
        streams = note.get("stream")
        candidates = []
        if isinstance(streams, dict):
            for group in streams.values():
                if not isinstance(group, list):
                    continue
                for stream in group:
                    if not isinstance(stream, dict):
                        continue
                    backups = stream.get("backupUrls")
                    urls = media_urls([stream.get("masterUrl"), *(backups if isinstance(backups, list) else [])])
                    if urls:
                        candidates.extend(urls)
        if not candidates:
            raise VideoDownloaderError("小红书没有返回目标笔记的视频流。", code="parse_format_unavailable")
        return make_direct_video_info(url=candidates[0], alternative_video_urls=candidates[1:], **common)

    # A video note also contains an imageList (its poster); never fall back to that.
    if note.get("type") != "normal":
        raise VideoDownloaderError("小红书没有返回可确认的笔记类型。", code="unverified_media")
    entries = note.get("imageList")
    incomplete = VideoDownloaderError("小红书没有返回完整组图，请重新分享笔记后再试。", code="incomplete_gallery")
    if not isinstance(entries, list) or not entries or note.get("imageCount") not in (None, len(entries)):
        raise incomplete
    images = []
    for item in entries:
        if not isinstance(item, dict):
            raise incomplete
        variants = item.get("infoList")
        values = [item.get("urlDefault"), item.get("url")]
        if isinstance(variants, list):
            values.extend(entry.get("url") for entry in variants if isinstance(entry, dict))
        urls = media_urls([*values, item.get("urlPre")])
        if not urls:
            raise incomplete
        images.append(ImageItem(url=urls[0], alternative_urls=urls[1:], ext=image_ext_from_url(urls[0]) or "jpg"))
    return make_image_info(url=webpage, images=images, **common)
