from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import ssl
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlsplit, urlunsplit
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, Request

import certifi

from video_downloader.browser_session import BROWSER_USER_AGENT, BrowserResolveResult, remove_exported_cookie_file, resolve_with_browser
from video_downloader.core import (
    CookieOptions,
    DownloadResult,
    FormatOption,
    ImageItem,
    VideoDownloaderError,
    VideoInfo,
    download_direct_video,
    download_images,
    download_video,
    extract_url_from_text,
    image_ext_from_url,
    make_direct_video_info,
    make_image_info,
    parse_video,
    validated_tiktok_info,
)
from video_downloader.platforms import douyin, xiaohongshu


StatusHook = Callable[[str], None]


@dataclass(frozen=True)
class ResolvedVideo:
    info: VideoInfo
    cookie_file: Path | None = None
    browser_result: BrowserResolveResult | None = None
    source: str = "yt-dlp"


@dataclass(frozen=True)
class BrowserMetadata:
    title: str
    uploader: str
    channel: str
    extractor: str
    webpage_url: str
    video_id: str | None = None


def resolve_video(text: str, status_hook: StatusHook | None = None) -> ResolvedVideo:
    url = extract_url_from_text(text)
    if status_hook:
        status_hook("正在解析视频...")

    if urlsplit(url).netloc.lower() in xiaohongshu.SHORT_HOSTS:
        shortlink_target = resolve_xiaohongshu_shortlink(url)
        if not shortlink_target:
            raise VideoDownloaderError(
                "小红书短链未能定位到笔记，请重新分享或粘贴完整笔记地址。",
                code="unverified_media",
            )
        url = shortlink_target
    if is_xiaohongshu_url(url):
        return resolve_xiaohongshu(url, status_hook)

    direct_image = resolve_direct_image_url(url)
    if direct_image:
        return direct_image

    if douyin.is_douyin_url(url):
        douyin_result = resolve_douyin_share(url)
        if douyin_result:
            return douyin_result

    is_douyin_gallery_candidate = douyin.is_douyin_url(url) and (
        douyin.looks_like_image_page(url) or urlparse(url).netloc.lower() == "v.douyin.com"
    )
    if not is_douyin_gallery_candidate and not is_tiktok_photo_url(url):
        try:
            return ResolvedVideo(info=parse_video(url), source="yt-dlp")
        except VideoDownloaderError as first_error:
            if not should_use_browser_fallback(first_error, url):
                raise public_error(first_error, url)

    return resolve_browser_fallback(url, status_hook)


def resolve_xiaohongshu(url: str, status_hook: StatusHook | None) -> ResolvedVideo:
    expected = xiaohongshu.note_id(url)
    if not expected:
        raise VideoDownloaderError("小红书没有返回目标笔记，请重新复制完整的公开笔记链接。", code="unverified_media")
    # Only known videos benefit from yt-dlp's format selection. Untyped notes can be galleries.
    if parse_qs(urlsplit(url).query).get("type") == ["video"]:
        try:
            info = parse_video(url)
        except VideoDownloaderError as exc:
            if exc.code in {"cookies_required", "login_required", "platform_verification_required", "geo_restricted"}:
                raise public_error(exc, url)
        else:
            if info.video_id != expected or xiaohongshu.note_id(info.webpage_url) != expected:
                raise VideoDownloaderError("小红书没有返回目标笔记，请重新复制完整的公开笔记链接。", code="unverified_media")
            # Keep the original request URL internal for yt-dlp; expose only the clean post link.
            return ResolvedVideo(info=replace(info, webpage_url=xiaohongshu.public_url(url)), source="yt-dlp")
    return resolve_browser_fallback(url, status_hook)


def resolve_browser_fallback(url: str, status_hook: StatusHook | None = None) -> ResolvedVideo:
    if status_hook:
        status_hook("正在解析视频...")
    cookie_files: list[Path | None] = []
    retained_cookie_file: Path | None = None
    try:
        try:
            browser_result = resolve_with_browser(url)
        except Exception as exc:
            raise VideoDownloaderError("该视频需要平台验证，当前无法无感解析。", code="browser_fallback_failed", raw_message=str(exc)) from exc
        cookie_files.append(browser_result.cookie_file)
        if not browser_result.tiktok_item and not browser_result.tiktok_image_urls:
            photo_document = tiktok_photo_document_url(browser_result.final_url)
            if photo_document:
                if status_hook:
                    status_hook("正在重新读取公开页面...")
                browser_result = resolve_with_browser(photo_document)
                cookie_files.append(browser_result.cookie_file)
                if tiktok_post_id(browser_result.final_url) != tiktok_post_id(photo_document):
                    raise VideoDownloaderError("TikTok 没有返回该图文的完整图片资源，请重新复制链接后再试。", code="incomplete_gallery")
        resolved = resolve_from_browser_result(url, browser_result)
        retained_cookie_file = resolved.cookie_file
        return resolved
    finally:
        for cookie_file in cookie_files:
            if cookie_file != retained_cookie_file:
                remove_exported_cookie_file(cookie_file)


def resolve_from_browser_result(url: str, browser_result: BrowserResolveResult) -> ResolvedVideo:
    cookie_file = browser_result.cookie_file
    if is_xiaohongshu_url(url) or is_xiaohongshu_url(browser_result.final_url):
        access_error = xiaohongshu_access_error(browser_result)
        if access_error:
            raise access_error
        info = xiaohongshu.note_info(url, browser_result)
        return ResolvedVideo(info=info, source="xiaohongshu-note")
    if douyin.is_douyin_url(url) and browser_result.douyin_image_urls:
        image_result = direct_browser_image_fallback(url, browser_result)
        if image_result:
            return image_result
    if douyin.is_douyin_url(url) and douyin.looks_like_image_page(
        browser_result.final_url, browser_result.canonical_url,
    ):
        raise VideoDownloaderError(
            "抖音没有返回该图文的完整图片资源，请重新复制链接后再试。",
            code="incomplete_gallery",
        )
    if douyin.is_douyin_url(url):
        share_info = douyin.share_info_from_browser_result(browser_result)
        if share_info and share_info.media_type == "video":
            return make_douyin_resolved_video(url, share_info)
    if is_tiktok_photo_url(url) or is_tiktok_photo_url(browser_result.final_url):
        image_result = direct_browser_image_fallback(url, browser_result)
        if image_result:
            return image_result
        raise VideoDownloaderError(
            "TikTok 没有返回该图文的完整图片资源，请重新复制链接后再试。",
            code="incomplete_gallery",
        )
    if is_tiktok_video_url(url) or is_tiktok_video_url(browser_result.final_url):
        fallback = direct_browser_fallback(url, browser_result, cookie_file)
        if fallback:
            return fallback
        raise VideoDownloaderError(
            "TikTok 页面没有返回可确认的完整视频文件，无法将播放分片当作下载结果。",
            code="media_unreachable",
        )
    if is_instagram_url(url):
        if browser_result.post_media_type == 8 and browser_result.post_has_video:
            raise VideoDownloaderError("该帖子混合了图片和视频，当前不能完整保存；未使用封面或推荐内容代替。", code="mixed_media_unsupported")
        if browser_result.post_incomplete:
            raise VideoDownloaderError("平台未返回完整组图，请稍后重新解析。", code="incomplete_gallery")
        if browser_result.post_image_urls:
            image_result = direct_browser_image_fallback(url, browser_result)
            if image_result:
                return image_result
    cookie_options = CookieOptions(cookie_file=str(cookie_file)) if cookie_file else CookieOptions()

    candidate_urls = candidate_parse_urls(url, browser_result)
    last_error: VideoDownloaderError | None = None
    for candidate_url in candidate_urls:
        try:
            info = parse_video(candidate_url, cookies=cookie_options)
            if browser_result.video_url and not info.preview_url:
                info = replace(
                    info,
                    preview_url=browser_result.video_url,
                    cookie_file=str(cookie_file) if cookie_file else None,
                    http_headers=browser_result.http_headers,
                )
            elif cookie_file and not info.cookie_file:
                info = replace(info, cookie_file=str(cookie_file))
            return ResolvedVideo(info=info, cookie_file=cookie_file, browser_result=browser_result, source="browser+yt-dlp")
        except VideoDownloaderError as exc:
            last_error = exc

    fallback = direct_browser_fallback(url, browser_result, cookie_file)
    if fallback:
        return fallback

    image_fallback = direct_browser_image_fallback(url, browser_result)
    if image_fallback:
        return image_fallback

    if douyin.is_douyin_url(url) and browser_result.video_url_source == "network":
        raise VideoDownloaderError("平台没有返回可确认的目标视频资源，请重新复制链接后再试。", code="unverified_media")

    if douyin.is_douyin_url(url) and douyin.looks_like_homepage(browser_result):
        raise VideoDownloaderError("链接已失效或平台未返回具体视频，请重新复制分享链接。", code="platform_link_expired")

    if last_error:
        raise public_error(last_error, url)
    raise VideoDownloaderError("该视频需要平台验证，当前无法无感解析。", code="platform_verification_required")


def resolve_douyin_share(url: str) -> ResolvedVideo | None:
    try:
        share_info = douyin.resolve_share_info(url)
    except Exception:
        return None
    if not share_info:
        return None
    return make_douyin_resolved_video(url, share_info)


def make_douyin_resolved_video(url: str, share_info: douyin.DouyinShareInfo) -> ResolvedVideo:
    if share_info.media_type == "image":
        images = [
            ImageItem(
                url=image_url,
                thumbnail_url=image_url,
                ext=image_ext_from_url(image_url) or "jpg",
                note="抖音图文",
                http_headers=share_info.http_headers,
                alternative_urls=share_info.image_candidates[index][1:] if index < len(share_info.image_candidates) else [],
            )
            for index, image_url in enumerate(share_info.image_urls)
        ]
        info = make_image_info(
            url=url,
            webpage_url=share_info.webpage_url,
            title=share_info.title,
            uploader=share_info.uploader,
            channel=share_info.uploader,
            images=images,
            thumbnail=share_info.thumbnail_url,
            extractor="Douyin",
            http_headers=share_info.http_headers,
            video_id=share_info.aweme_id,
        )
        return ResolvedVideo(info=info, source="douyin-share")

    ratio = douyin.playback_ratio(share_info.play_url or "")
    resolution = f"{ratio}p" if ratio else "未知分辨率"
    if share_info.width and share_info.height:
        resolution = f"{share_info.width}x{share_info.height}"
    info = make_direct_video_info(
        url=share_info.play_url or "",
        webpage_url=share_info.webpage_url,
        title=share_info.title,
        uploader=share_info.uploader,
        channel=share_info.uploader,
        thumbnail=share_info.thumbnail_url,
        duration=share_info.duration,
        ext="mp4",
        preview_url=share_info.play_url,
        extractor="Douyin",
        http_headers=share_info.http_headers,
        video_id=share_info.aweme_id,
        alternative_video_urls=share_info.play_candidates,
    )
    if info.formats:
        first = info.formats[0]
        info = replace(
            info,
            formats=[
                replace(
                    first,
                    resolution=resolution,
                    note="优先原始资源",
                )
            ],
        )
    return ResolvedVideo(info=info, source="douyin-share")


def resolve_direct_image_url(url: str) -> ResolvedVideo | None:
    ext = image_ext_from_url(url)
    if not ext:
        return None
    image = ImageItem(url=url, thumbnail_url=url, ext=ext, note="直接图片链接")
    info = make_image_info(
        url=url,
        webpage_url=url,
        title="图片",
        uploader="未知作者",
        channel="未知频道",
        images=[image],
        thumbnail=url,
        extractor="Image",
    )
    return ResolvedVideo(info=info, source="direct-image")


def candidate_parse_urls(original_url: str, browser_result: BrowserResolveResult) -> list[str]:
    candidates: list[str] = []
    if douyin.is_douyin_url(original_url):
        normalized = douyin.normalized_video_url(browser_result)
        if normalized:
            candidates.append(normalized)

    for value in [browser_result.canonical_url, browser_result.final_url, original_url]:
        if value and value not in candidates:
            candidates.append(value)
    return candidates


def direct_browser_fallback(
    original_url: str,
    browser_result: BrowserResolveResult,
    cookie_file: Path | None,
) -> ResolvedVideo | None:
    if not browser_result.video_url:
        return None
    # Bilibili og:video points to an HTML player; page-wide media may be recommendations.
    if any(is_bilibili_url(value) for value in (original_url, browser_result.final_url)):
        return None
    if is_tiktok_video_url(original_url) or is_tiktok_video_url(browser_result.final_url):
        return tiktok_browser_video(original_url, browser_result, cookie_file)
    if is_instagram_url(original_url):
        if browser_result.post_media_type in {1, 8} or browser_result.post_image_urls:
            return None
        if browser_result.video_url_source not in {"post", "og"}:
            return None
    if douyin.is_douyin_url(original_url) and not douyin.normalized_video_url(browser_result):
        return None
    if douyin.is_douyin_url(original_url) and douyin.looks_like_image_page(
        browser_result.final_url,
        browser_result.canonical_url,
    ):
        return None
    if douyin.is_douyin_url(original_url) and browser_result.video_url_source == "network":
        return None

    metadata = browser_metadata(original_url, browser_result)
    media_url = browser_download_url(original_url, browser_result.video_url, browser_result)
    audio_url = browser_audio_url(original_url, browser_result)
    info = make_direct_video_info(
        url=media_url,
        webpage_url=metadata.webpage_url,
        title=metadata.title,
        uploader=metadata.uploader,
        channel=metadata.channel,
        thumbnail=browser_result.thumbnail_url,
        preview_url=media_url,
        extractor=metadata.extractor,
        cookie_file=str(cookie_file) if cookie_file else None,
        http_headers=browser_result.http_headers,
        video_id=metadata.video_id,
        audio_url=audio_url,
    )
    return ResolvedVideo(info=info, cookie_file=cookie_file, browser_result=browser_result, source="browser")


def direct_browser_image_fallback(
    original_url: str,
    browser_result: BrowserResolveResult,
) -> ResolvedVideo | None:
    tiktok_photo_page = is_tiktok_photo_url(original_url) or is_tiktok_photo_url(browser_result.final_url)
    instagram_page = any(
        is_instagram_url(value)
        for value in (original_url, browser_result.final_url, browser_result.canonical_url)
        if value
    )
    if instagram_page:
        if browser_result.post_has_video or browser_result.post_media_type == 2 or browser_result.post_incomplete:
            return None
        # A thumbnail alone cannot prove that a carousel was fully extracted.
        image_urls = dedupe_urls(browser_result.post_image_urls)
    elif douyin.is_douyin_url(original_url):
        image_urls = dedupe_urls(browser_result.douyin_image_urls)
    elif tiktok_photo_page:
        if browser_result.tiktok_item is not None:
            return tiktok_browser_gallery(original_url, browser_result)
        image_urls = dedupe_urls(browser_result.tiktok_image_urls)
    else:
        image_urls = dedupe_urls(browser_result.image_urls)
    if not image_urls:
        return None
    # YouTube and Bilibili pages expose thumbnails, and often several
    # related images, even when the video itself could not be extracted.
    # Never turn that verification failure into a misleading image result.
    if any(
        is_youtube_url(value) or is_bilibili_url(value)
        for value in (original_url, browser_result.final_url, browser_result.canonical_url)
        if value
    ):
        return None
    if is_instagram_reel_url(original_url) or is_instagram_reel_url(browser_result.canonical_url or ""):
        return None
    if douyin.is_douyin_url(original_url):
        if douyin.looks_like_homepage(browser_result):
            return None
    headers = browser_result.http_headers
    image_limit = 50 if instagram_page or douyin.is_douyin_url(original_url) or tiktok_photo_page else 12
    title = clean_title(browser_result.title)
    if instagram_page and title.casefold() == "instagram":
        title = "Instagram 图文"
    if tiktok_photo_page and title.casefold().startswith(("log in", "login", "登录", "登陆")):
        title = "TikTok 图文"
    images = [
        ImageItem(
            url=image_url,
            thumbnail_url=image_url,
            ext=image_ext_from_url(image_url) or "jpg",
            note="页面图片",
            http_headers=headers,
        )
        for image_url in image_urls[:image_limit]
    ]
    info = make_image_info(
        url=original_url,
        webpage_url=browser_result.canonical_url or browser_result.final_url or original_url,
        title=title or "图片",
        uploader="未知作者",
        channel="未知频道",
        images=images,
        thumbnail=browser_result.thumbnail_url,
        extractor="Image",
        http_headers=headers,
    )
    return ResolvedVideo(info=info, browser_result=browser_result, source="browser-image")


def is_bilibili_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com")


def tiktok_post_id(url: str) -> str | None:
    if not (is_tiktok_video_url(url) or is_tiktok_photo_url(url)):
        return None
    match = re.match(r"^/@[^/]+/(?:video|photo)/(\d+)(?:/|$)", urlparse(url).path)
    return match.group(1) if match else None


def tiktok_photo_document_url(url: str) -> str | None:
    if not is_tiktok_photo_url(url):
        return None
    parts = urlsplit(url)
    path = re.sub(r"^(/@[^/]+)/photo/", r"\1/video/", parts.path)
    return urlunsplit(parts._replace(path=path))


def tiktok_public_item(original_url: str, result: BrowserResolveResult) -> dict | None:
    item = result.tiktok_item
    post_id = tiktok_post_id(result.final_url)
    if not isinstance(item, dict) or not post_id or str(item.get("id")) != post_id:
        return None
    original_id = tiktok_post_id(original_url)
    if original_id and original_id != post_id:
        return None
    if any(item.get(key) for key in ("privateItem", "secret", "forFriend", "isProhibited", "takeDown")):
        return None
    return item


def tiktok_browser_gallery(original_url: str, result: BrowserResolveResult) -> ResolvedVideo | None:
    item = tiktok_public_item(original_url, result)
    if not item or not isinstance(item.get("imagePost"), dict):
        return None
    entries = item["imagePost"].get("images")
    if not isinstance(entries, list) or not 0 < len(entries) <= 50:
        return None
    images = []
    for entry in entries:
        address = entry.get("imageURL") if isinstance(entry, dict) else None
        urls = address.get("urlList") if isinstance(address, dict) else None
        urls = [value for value in urls if isinstance(value, str) and value.startswith(("http://", "https://"))] if isinstance(urls, list) else []
        if not urls:
            raise VideoDownloaderError("TikTok 没有返回该图文的完整图片资源，请重新复制链接后再试。", code="incomplete_gallery")
        images.append(ImageItem(url=urls[0], alternative_urls=urls[1:], ext=image_ext_from_url(urls[0]) or "jpg"))
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    info = make_image_info(
        url=original_url, webpage_url=result.final_url, title=str(item.get("desc") or "TikTok 图文"),
        uploader=str(author.get("nickname") or author.get("uniqueId") or "未知作者"),
        channel=str(author.get("uniqueId") or "未知频道"), images=images,
        thumbnail=result.thumbnail_url, extractor="TikTok", video_id=str(item["id"]),
        http_headers=result.http_headers,
    )
    return ResolvedVideo(info=info, browser_result=result, source="browser-image")


def tiktok_browser_video(
    original_url: str, result: BrowserResolveResult, cookie_file: Path | None,
) -> ResolvedVideo | None:
    item = tiktok_public_item(original_url, result)
    if not item:
        return None
    if item.get("imagePost"):
        return None
    video = item.get("video")
    if not isinstance(video, dict):
        return None
    duration = video.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        return None

    # Use only unmodified URLs supplied for this post, never page-wide playback fragments.
    addresses = [video.get("PlayAddrStruct")]
    bitrates = video.get("bitrateInfo")
    if isinstance(bitrates, list):
        addresses.extend(entry.get("PlayAddr") for entry in bitrates if isinstance(entry, dict))
    candidates = []
    for address in addresses:
        if not isinstance(address, dict) or not isinstance(address.get("UrlList"), list):
            continue
        candidates.extend(value for value in address["UrlList"] if isinstance(value, str))
    candidates.extend(value for value in (video.get("playAddr"), video.get("downloadAddr")) if isinstance(value, str))
    urls = [value for value in dedupe_urls(candidates) if urlparse(value).scheme in {"http", "https"}][:24]
    if not urls:
        return None
    formats = [{"format_id": str(index), "url": value, "ext": "mp4",
                "vcodec": "unknown", "acodec": "unknown"} for index, value in enumerate(urls)]
    verified = validated_tiktok_info({"formats": formats, "http_headers": result.http_headers})
    media_url = verified["formats"][0]["url"]
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    info = make_direct_video_info(
        url=media_url, webpage_url=result.final_url, title=str(item.get("desc") or result.title),
        uploader=str(author.get("nickname") or author.get("uniqueId") or "未知作者"),
        duration=duration, thumbnail=result.thumbnail_url, extractor="TikTok",
        video_id=str(item["id"]), http_headers=result.http_headers,
        cookie_file=str(cookie_file) if cookie_file else None,
    )
    return ResolvedVideo(info=info, cookie_file=cookie_file, browser_result=result, source="browser")


def download_resolved_video(
    resolved: ResolvedVideo,
    selected: FormatOption | None,
    output_dir: str | Path,
    progress_hook=None,
    status_hook: StatusHook | None = None,
) -> DownloadResult:
    if resolved.info.media_type == "image":
        return download_images(
            info=resolved.info,
            output_dir=output_dir,
            progress_hook=progress_hook,
        )

    cookie_file = resolved.info.cookie_file or (str(resolved.cookie_file) if resolved.cookie_file else None)
    cookies = CookieOptions(cookie_file=cookie_file) if cookie_file else CookieOptions()

    if resolved.source in {"douyin-share", "xiaohongshu-note"}:
        return download_direct_video(
            info=resolved.info,
            output_dir=output_dir,
            progress_hook=progress_hook,
        )
    if selected and selected.key == "direct-best":
        try:
            return download_direct_video(
                info=resolved.info,
                output_dir=output_dir,
                progress_hook=progress_hook,
            )
        except VideoDownloaderError as exc:
            if resolved.source not in {"browser", "browser+yt-dlp"} or not resolved.browser_result:
                raise exc
            if exc.code not in {"resource_not_found", "resource_forbidden", "network_timeout", "unknown", "incomplete_media_fragment", "invalid_media"}:
                raise exc
            if status_hook:
                status_hook("下载地址已刷新，正在重新下载...")
            refreshed = resolve_with_browser(resolved.browser_result.requested_url)
            try:
                refreshed_fallback = direct_browser_fallback(resolved.browser_result.requested_url, refreshed, refreshed.cookie_file)
                if not refreshed_fallback:
                    raise VideoDownloaderError("平台没有返回可下载的视频资源，请重新复制链接后再试。", code="browser_download_refresh_failed") from exc
                return download_direct_video(
                    info=refreshed_fallback.info,
                    output_dir=output_dir,
                    progress_hook=progress_hook,
                )
            finally:
                remove_exported_cookie_file(refreshed.cookie_file)

    if resolved.source not in {"browser", "browser+yt-dlp"} or not resolved.browser_result:
        return download_video(
            url=resolved.info.url,
            selector=selected.selector if selected else "bestvideo+bestaudio/best",
            output_dir=output_dir,
            progress_hook=progress_hook,
            cookies=cookies,
            http_headers=resolved.info.http_headers,
        )

    try:
        return download_video(
            url=resolved.info.url,
            selector=selected.selector if selected else "bestvideo+bestaudio/best",
            output_dir=output_dir,
            progress_hook=progress_hook,
            cookies=cookies,
            http_headers=resolved.info.http_headers,
        )
    except VideoDownloaderError as exc:
        if exc.code not in {"resource_not_found", "resource_forbidden", "network_timeout", "unknown"}:
            raise exc

    if status_hook:
        status_hook("下载地址已刷新，正在重新下载...")
    refreshed = resolve_with_browser(resolved.browser_result.requested_url)
    try:
        refreshed_fallback = direct_browser_fallback(resolved.browser_result.requested_url, refreshed, refreshed.cookie_file)
        if not refreshed_fallback:
            raise VideoDownloaderError("平台没有返回可下载的视频资源，请重新复制链接后再试。", code="browser_download_refresh_failed")

        refreshed_info = refreshed_fallback.info
        refreshed_cookies = (
            CookieOptions(cookie_file=refreshed_info.cookie_file)
            if refreshed_info.cookie_file
            else CookieOptions()
        )
        return download_video(
            url=refreshed_info.url,
            selector=refreshed_info.formats[0].selector,
            output_dir=output_dir,
            progress_hook=progress_hook,
            cookies=refreshed_cookies,
            http_headers=refreshed_info.http_headers,
        )
    finally:
        remove_exported_cookie_file(refreshed.cookie_file)


def should_use_browser_fallback(error: VideoDownloaderError, url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if error.code == "media_unreachable" and (host == "tiktok.com" or host.endswith(".tiktok.com")):
        return True
    if douyin.is_douyin_url(url):
        return True
    if is_xiaohongshu_url(url):
        return True
    if is_instagram_url(url):
        return True
    return error.code in {"unsupported_url", "cookies_required", "login_required", "network_timeout", "unknown", "parse_format_unavailable"}


def public_error(error: VideoDownloaderError, url: str) -> VideoDownloaderError:
    if douyin.is_douyin_url(url) and error.code in {"douyin_shortlink_home", "unsupported_url"}:
        return VideoDownloaderError("链接已失效或平台未返回具体视频，请重新复制分享链接。", code="platform_link_expired", raw_message=error.raw_message)
    if error.code in {"cookies_required", "login_required", "cookies_load_failed", "auto_cookies_failed"}:
        return VideoDownloaderError("该视频需要平台验证，当前无法无感解析。", code="platform_verification_required", raw_message=error.raw_message)
    if error.code == "unsupported_url":
        return VideoDownloaderError("暂不支持这个链接，或平台没有返回可解析的视频。", code=error.code, raw_message=error.raw_message)
    if "no video could be found in this tweet" in (error.raw_message or "").lower():
        return VideoDownloaderError(
            "这条 X 帖子未返回可确认的视频；如果是图片帖，目前无法完整解析。",
            code="unsupported_media",
            raw_message=error.raw_message,
        )
    return error


def clean_title(title: str | None) -> str:
    if not title:
        return ""
    title = title.strip()
    suffixes = [" - 抖音", " - Douyin", " | 抖音", " | Douyin", " • Instagram photos and videos"]
    for suffix in suffixes:
        if title.endswith(suffix):
            title = title[: -len(suffix)]
    return title.strip()


def browser_metadata(original_url: str, browser_result: BrowserResolveResult) -> BrowserMetadata:
    webpage_url = browser_result.canonical_url or browser_result.final_url or original_url
    if (
        is_instagram_url(original_url)
        or is_instagram_url(browser_result.final_url)
        or is_instagram_url(browser_result.canonical_url or "")
    ):
        return instagram_browser_metadata(original_url, browser_result)
    title = clean_title(browser_result.title)
    if title.lower() in {"instagram", "log in", "登录"}:
        title = ""
    title = title or clean_description_title(browser_result.description) or "未命名视频"
    return BrowserMetadata(
        title=title,
        uploader="未知作者",
        channel="未知频道",
        extractor="Browser",
        webpage_url=webpage_url,
    )


def instagram_browser_metadata(original_url: str, browser_result: BrowserResolveResult) -> BrowserMetadata:
    webpage_url = browser_result.canonical_url or browser_result.final_url or original_url
    shortcode = instagram_shortcode(webpage_url) or instagram_shortcode(original_url)
    uploader, caption = instagram_caption_from_description(browser_result.description or "")

    if not uploader:
        uploader = instagram_uploader_from_excerpt(browser_result.html_excerpt)
    if not caption:
        caption = instagram_caption_from_excerpt(browser_result.html_excerpt)

    title = clean_instagram_text(caption)
    if not title:
        title = clean_title(browser_result.title)
    if title.lower() in {"instagram", "log in", "登录"}:
        title = ""
    if not title and uploader:
        title = f"Instagram Reel by {uploader}"
    if not title:
        title = "Instagram Reel"

    return BrowserMetadata(
        title=title,
        uploader=uploader or "未知作者",
        channel=uploader or "未知频道",
        extractor="Instagram",
        webpage_url=webpage_url,
        video_id=shortcode,
    )


def instagram_caption_from_description(description: str) -> tuple[str, str]:
    if not description:
        return "", ""
    normalized = " ".join(description.split())
    match = re.search(
        r"-\s*([A-Za-z0-9_.]+)\s*[，,]\s*[^:：]{0,120}[:：]\s*[\"“](.+?)[\"”]\.?\s*$",
        normalized,
    )
    if match:
        return match.group(1).strip(), match.group(2).strip()

    match = re.search(r"-\s*([A-Za-z0-9_.]+)\s*[，,]\s*(.+)$", normalized)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return "", ""


def instagram_uploader_from_excerpt(excerpt: str) -> str:
    if not excerpt:
        return ""
    for token in re.findall(r"\b[A-Za-z0-9_][A-Za-z0-9_.]{2,29}\b", excerpt):
        lowered = token.lower()
        if lowered not in {"instagram", "reels", "login", "meta"}:
            return token
    return ""


def instagram_caption_from_excerpt(excerpt: str) -> str:
    if not excerpt:
        return ""
    lines = [line.strip() for line in re.split(r"[\n|]", excerpt) if line.strip()]
    for line in lines:
        if "#" in line and len(line) > 8:
            return line
    return ""


def clean_description_title(description: str | None) -> str:
    if not description:
        return ""
    title = " ".join(description.split()).strip()
    if len(title) > 180:
        title = title[:180].rstrip() + "..."
    return title


def clean_instagram_text(value: str | None) -> str:
    if not value:
        return ""
    value = " ".join(value.split()).strip(" \"“”'")
    value = re.sub(r"\s+", " ", value).strip()
    return value


def browser_download_url(original_url: str, media_url: str, browser_result: BrowserResolveResult | None = None) -> str:
    if is_instagram_url(original_url):
        return strip_byte_range_query(media_url)
    return media_url


def browser_audio_url(original_url: str, browser_result: BrowserResolveResult) -> str | None:
    # Page-wide network candidates may belong to recommendations, not this post.
    return None


def select_instagram_media_url(urls: list[str], *, want_audio: bool) -> str | None:
    candidates = [
        url
        for url in dedupe_urls(urls)
        if ".mp4" in url.lower() and instagram_media_is_audio(url) == want_audio
    ]
    if not candidates:
        return None
    return max(candidates, key=instagram_media_score)


def instagram_media_is_audio(url: str) -> bool:
    metadata = instagram_media_metadata(url)
    tag = str(metadata.get("vencode_tag") or metadata.get("encode_tag") or "").lower()
    if "audio" in tag:
        return True
    path = urlparse(url).path.lower()
    return "/m78/" in path and "dash_ln_heaac" in tag


def instagram_media_score(url: str) -> tuple[int, int, int]:
    metadata = instagram_media_metadata(url)
    tag = str(metadata.get("vencode_tag") or metadata.get("encode_tag") or "").lower()
    bitrate = as_int(metadata.get("bitrate"))
    resolution = 0
    match = re.search(r"(\d{3,4})p", tag)
    if match:
        resolution = int(match.group(1))
    return (resolution, bitrate, -len(url))


def instagram_media_metadata(url: str) -> dict[str, object]:
    query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    raw = query.get("efg")
    if not raw:
        return {}
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore")
        value = json.loads(decoded)
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def as_int(value: object) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0


def strip_byte_range_query(url: str) -> str:
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in {"bytestart", "byteend"}
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def dedupe_urls(urls: list[str]) -> list[str]:
    result: list[str] = []
    for url in urls:
        if url and url not in result:
            result.append(url)
    return result


def is_xiaohongshu_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host in xiaohongshu.SHORT_HOSTS or host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_xiaohongshu_shortlink(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.netloc.lower() not in xiaohongshu.SHORT_HOSTS:
        return None
    if not re.fullmatch(r"/o/[A-Za-z0-9]+/?", parsed.path):
        return None

    request_url = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))
    request = Request(request_url, headers={"User-Agent": BROWSER_USER_AGENT, "Accept-Encoding": "gzip"})
    # The next redirect may lead to /login, so inspect only the short link's first hop.
    opener = build_opener(_NoRedirect, HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    try:
        with opener.open(request, timeout=10):
            return None
    except HTTPError as exc:
        location = exc.headers.get("Location") if 300 <= exc.code < 400 else None
        exc.close()
    except OSError as exc:
        raise VideoDownloaderError("网络超时，请稍后重试。", code="network_timeout") from exc
    except ValueError:
        return None

    if not location:
        return None
    try:
        target = urlsplit(location)
    except ValueError:
        return None
    if target.scheme != "https" or target.netloc.lower() not in {"xiaohongshu.com", "www.xiaohongshu.com"}:
        return None
    if not re.fullmatch(r"/(?:explore|discovery/item)/[0-9a-fA-F]+/?", target.path):
        return None
    return location


def is_tiktok_photo_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    return (host == "tiktok.com" or host.endswith(".tiktok.com")) and bool(
        re.match(r"^/@[^/]+/photo/\d+(?:/|$)", parsed.path)
    )


def is_tiktok_video_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    return (host == "tiktok.com" or host.endswith(".tiktok.com")) and bool(
        re.match(r"^/@[^/]+/video/\d+(?:/|$)", parsed.path)
    )


def xiaohongshu_access_error(result: BrowserResolveResult) -> VideoDownloaderError | None:
    final = urlsplit(result.final_url)
    path = final.path.rstrip("/")
    codes = parse_qs(final.query).get("error_code", [])
    if "300012" in codes and "300031" in codes:
        return VideoDownloaderError(
            "小红书提示笔记暂时无法浏览，且当前网络访问受限。请稍后在浏览器中确认。",
            code="platform_network_restricted",
        )
    if "300012" in codes:
        return VideoDownloaderError("小红书限制了当前网络的访问，请稍后在小红书确认笔记可以公开浏览。", code="platform_network_restricted")
    if "300031" in codes:
        return VideoDownloaderError("小红书提示当前笔记暂时无法浏览，请在小红书确认后重新分享。", code="platform_note_unavailable")
    if path == "/404" or path.startswith("/404/"):
        return VideoDownloaderError(
            "小红书没有返回目标笔记，链接可能已失效或缺少分享参数；请重新复制完整的公开笔记链接。",
            code="platform_link_expired",
        )
    if result.xhs_login_required or path in {"/login", "/website-login/error"}:
        return VideoDownloaderError(
            "小红书要求登录或验证，当前无法解析该链接。",
            code="platform_verification_required",
        )
    if result.blocked_reason == "页面加载超时" and not result.xhs_note:
        return VideoDownloaderError("网络超时，请稍后重试。", code="network_timeout")
    return None


def is_instagram_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host in {"instagram.com", "www.instagram.com"} or host.endswith(".instagram.com")


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def is_instagram_reel_url(url: str) -> bool:
    if not is_instagram_url(url):
        return False
    path = urlparse(url).path.lower()
    return path.startswith("/reel/") or path.startswith("/tv/")


def instagram_shortcode(url: str) -> str | None:
    path = urlparse(url).path
    match = re.search(r"/(?:reel|p|tv)/([^/?#]+)/?", path, flags=re.IGNORECASE)
    if not match:
        return None
    return match.group(1)
