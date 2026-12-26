import ast
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(headless=True)
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Playwright Chromium is not installed")
            raise
        yield browser
        browser.close()


def task_fixture(status="downloading", local=False):
    info = {"title": "Public-domain test fixture", "media_type": "video", "duration": 1,
            "preview_url": "/fixture-media.mp4", "webpage_url": "https://example.test/fixture",
            "formats": [{"key": key, "label": key, "ext": "mp4"} for key in ("first", "second")]}
    return {"task_id": "fixture", "status": status, "stage": "convert" if local else "download",
            "info": None if local else info, "local_conversion": local,
            "progress": {"percent": 0.4, "text": "Fixture progress"},
            "result": {"output_dir": "Fixture folder", "files": [], "file_items": []}}


def open_fixture(browser, task, width, *, url="http://127.0.0.1:17890/", language="zh", override_base=True):
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.add_init_script("localStorage.setItem('videoDownloaderLegalAccepted:v2', '1'); localStorage.setItem('videoDownloaderAgentToken', 'fixture-only');")
    context.add_init_script(f"localStorage.setItem('videoDownloaderLanguage', {json.dumps(language)});")
    if override_base:
        context.add_init_script("window.VIDEO_DOWNLOADER_AGENT_BASE = location.origin;")
    requests = []
    errors = []
    state = {"task": task, "fail_next": False}

    def route(route):
        path = urlsplit(route.request.url).path
        requests.append((route.request.method, path))
        if path in {"/", "/app.js", "/styles.css"} or path.startswith("/assets/"):
            file = ROOT / "web" / ("index.html" if path == "/" else path.lstrip("/"))
            route.fulfill(path=str(file))
            return
        if path == "/api/health":
            data = {"ok": True, "version": "0.1.52", "authenticated": True, "build_id": "fixture"}
        elif path == "/api/settings":
            data = {"download_dir": "Fixture folder"}
        elif path == "/api/update/check":
            data = {"current_version": "0.1.52", "latest_version": "0.1.52", "update_available": False}
        elif path == "/api/tasks/latest-result":
            data = {"task": state["task"]}
        elif path == "/api/tasks/fixture":
            if state["fail_next"]:
                state["fail_next"] = False
                route.fulfill(status=503, json={"detail": "Fixture temporary outage"})
                return
            data = state["task"]
        elif path == "/api/tasks/fixture/cancel":
            state["task"]["status"] = "cancelled"
            data = state["task"]
        elif path == "/api/tasks/fixture/convert/iphone" and route.request.method == "POST":
            state["task"].update(status="converting", stage="convert", error=None)
            data = {"task_id": "fixture"}
        elif path == "/api/tasks/history":
            data = {"cleared": 1}
            state["task"] = None
        elif path == "/fixture-media.mp4":
            route.fulfill(content_type="video/mp4", body=b"fixture")
            return
        else:
            route.fulfill(status=404, body="fixture route not found")
            return
        route.fulfill(json=data)

    context.route("**/*", route)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function("document.querySelector('#mainPanel') && !document.querySelector('#mainPanel').classList.contains('hidden')")
    return context, page, state, requests, errors


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("width", [320, 390, 1280])
def test_workspace_primary_action_and_empty_input_feedback(browser, width, language):
    context, page, state, requests, errors = open_fixture(browser, None, width, language=language)
    try:
        assert page.locator("#sourceInput").is_visible()
        assert page.locator("#conversionWorkspace").is_hidden()
        assert page.locator("#resolveButton").bounding_box()["y"] < 650
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#resolveButton").click()
        hint = page.locator("#resolveHint")
        assert hint.is_visible()
        assert hint.inner_text() == ("请先粘贴链接或分享文案。" if language == "zh" else "Paste a link or share text first.")
        assert page.locator("#sourceInput").get_attribute("aria-invalid") == "true"
        assert not any(path == "/api/tasks/resolve" for _, path in requests)
        page.locator("#sourceInput").fill("https://example.test/fixture")
        assert page.locator("#sourceInput").get_attribute("aria-invalid") is None
        page.locator("#conversionTab").click()
        assert page.locator("#conversionWorkspace").is_visible()
        assert page.locator("#downloadWorkspace").is_hidden()
        assert page.locator("#conversionTab").get_attribute("aria-selected") == "true"
        page.locator("#conversionTab").press("ArrowLeft")
        assert page.locator("#sourceInput").is_visible()
        assert page.locator("#sourceInput").input_value() == "https://example.test/fixture"
        assert page.locator("#downloadTab").get_attribute("aria-selected") == "true"
        page.locator("#downloadTab").press("End")
        assert page.locator("#conversionWorkspace").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize("url", ["http://192.168.1.45:17890/", "http://localhost:17890/"])
def test_console_links_follow_actual_agent_origin(browser, url):
    context, page, state, requests, errors = open_fixture(browser, None, 390, url=url, override_base=False)
    try:
        assert page.locator(".hero-console-button").is_hidden()
        assert page.locator('a[href="http://127.0.0.1:17890/"]').count() == 0
        for link in page.locator("a.console-button").all():
            assert link.get_attribute("href") == url
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_polling_preserves_preview_and_format_and_stop(browser, width):
    context, page, state, requests, errors = open_fixture(browser, task_fixture(), width)
    try:
        page.wait_for_selector("#previewArea video")
        page.evaluate("document.querySelector('#previewArea video').dataset.fixtureIdentity = 'original'; document.querySelector('#formatSelect').value = 'second'")
        state["fail_next"] = True
        page.wait_for_timeout(2200)
        assert page.locator("#previewArea video").get_attribute("data-fixture-identity") == "original"
        assert page.locator("#formatSelect").input_value() == "second"
        assert sum(path == "/fixture-media.mp4" for _, path in requests) == 1
        state["task"].update(status="converting", stage="convert")
        page.wait_for_function("document.querySelector('#stopDownloadButton').textContent.includes('停止转换')")
        assert page.locator("#previewArea video").count() == 0
        page.wait_for_timeout(1000)
        assert sum(path == "/fixture-media.mp4" for _, path in requests) == 1
        page.locator("#stopDownloadButton").click()
        page.wait_for_function("currentTask?.status === 'cancelled'")
        page.locator("#clearRecordsButton").click()
        page.wait_for_function("document.querySelector('#resultPanel').classList.contains('hidden')")
        assert ("DELETE", "/api/tasks/history") in requests
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize("status", ["cancelled", "failed"])
def test_download_conversion_can_retry_after_stop_or_failure_and_reload(browser, status):
    task = task_fixture("completed")
    task["result"]["file_items"] = [
        {"name": "cover.jpg", "index": 0},
        {"name": "clip.mp4", "index": 1, "can_convert_iphone": True},
    ]
    context, page, state, requests, errors = open_fixture(browser, task, 390)
    try:
        convert = page.locator(".convert-iphone-button")
        stop = page.locator("#stopDownloadButton")
        convert.click()
        stop.wait_for()
        assert convert.is_disabled()
        if status == "cancelled":
            stop.click()
            expected = "转换已停止。"
        else:
            expected = "转换失败，请稍后重试。"
            state["task"].update(status="failed", error=expected)
        stop.wait_for(state="hidden")
        assert page.locator("#progressText").inner_text() == expected
        assert convert.is_enabled()

        page.reload()
        convert.wait_for()
        assert page.locator("#downloadResult").is_visible()
        assert page.locator("#progressText").inner_text() == expected
        with page.expect_request("**/api/tasks/fixture/convert/iphone") as retry:
            convert.click()
        assert retry.value.post_data_json == {"file_index": 1}
        stop.wait_for()
        assert requests.count(("POST", "/api/tasks/fixture/convert/iphone")) == 2
        assert convert.is_disabled()
        assert not errors
    finally:
        context.close()


def test_failed_conversion_restores_legacy_file_list(browser):
    task = task_fixture("failed")
    task.update(stage="convert", result={"files": ["Fixture folder/clip.mp4"]})
    context, page, state, requests, errors = open_fixture(browser, task, 390)
    try:
        assert page.locator("#downloadResult .result-file-name").inner_text() == "clip.mp4"
        assert page.locator(".convert-iphone-button").count() == 0
        assert not errors
    finally:
        context.close()


def test_local_conversion_failure_overrides_stale_progress(browser):
    task = task_fixture("converting", local=True)
    task["result"]["file_items"] = [{"name": "clip.mp4", "path": "Fixture folder/clip.mp4"}]
    task["progress"]["text"] = "正在本机转换为 iPhone 相册格式..."
    context, page, state, requests, errors = open_fixture(browser, task, 390, language="en")
    try:
        stop = page.locator("#stopLocalConversionButton")
        progress = page.locator("#localConversionProgressText")
        stop.wait_for()
        assert progress.inner_text() == "Converting locally for iPhone Photos..."
        state["task"].update(status="failed", error="当前文件不是可转换的视频文件。", message=task["progress"]["text"])
        stop.wait_for(state="hidden")
        assert progress.inner_text() == "This file is not a convertible video."
        assert page.locator("#startLocalConversionButton").is_enabled()
        assert page.locator("#localConversionResult").is_hidden()
        page.locator("#languageToggle").click()
        assert progress.inner_text() == "当前文件不是可转换的视频文件。"

        del state["task"]["error"]
        page.reload()
        progress.wait_for()
        assert progress.inner_text() == "Conversion failed. Try again later."

        state["task"]["message"] = "<b>Fixture failure</b>"
        page.reload()
        progress.wait_for()
        assert progress.inner_text() == "<b>Fixture failure</b>"
        assert progress.locator("b").count() == 0
        assert not errors
    finally:
        context.close()


def test_refresh_restores_local_conversion_stop_button(browser):
    context, page, state, requests, errors = open_fixture(browser, task_fixture("converting", local=True), 390)
    try:
        page.wait_for_selector("#stopLocalConversionButton")
        page.reload()
        page.wait_for_selector("#stopLocalConversionButton")
        page.locator("#stopLocalConversionButton").click()
        page.wait_for_function("localConversionTask?.status === 'cancelled'")
        assert page.locator("#localConversionProgressText").inner_text() == "转换已停止。"
        assert ("POST", "/api/tasks/fixture/cancel") in requests
        assert not any(path == "/fixture-media.mp4" for _, path in requests)
        assert not errors
    finally:
        context.close()


def test_switching_workspace_pauses_preview_without_losing_task(browser):
    context, page, state, requests, errors = open_fixture(browser, task_fixture(), 390)
    try:
        page.wait_for_selector("#previewArea video")
        page.evaluate("""() => {
            const video = document.querySelector('#previewArea video');
            video.dataset.identity = 'original';
            video.pause = () => { video.dataset.pausedByTab = 'true'; };
        }""")
        page.locator("#conversionTab").click()
        assert page.locator("#previewArea video").get_attribute("data-paused-by-tab") == "true"
        assert "has-active-task" in page.locator("#downloadTab").get_attribute("class")
        page.locator("#downloadTab").click()
        assert page.locator("#previewArea video").get_attribute("data-identity") == "original"
        assert page.locator("#stopDownloadButton").is_visible()
        assert not any(path.endswith("/cancel") for _, path in requests)
        assert not errors
    finally:
        context.close()


def test_xhs_browser_reads_only_current_public_note(browser):
    source = ast.parse((ROOT / "video_downloader/browser_session.py").read_text())
    expression = next(node.args[0].value for node in ast.walk(source)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "evaluate" and isinstance(node.args[0], ast.Constant))
    page = browser.new_page()
    try:
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        page.goto("https://www.xiaohongshu.com/discovery/item/abc123?type=normal")
        desired = {"noteId": "abc123", "type": "normal", "imageList": [{"url": "https://cdn.xhscdn.com/one.jpg"}]}
        notes = {"abc456": {"note": {"noteId": "abc456", "type": "video"}}, "abc123": {"note": desired}}
        page.evaluate("notes => window.__INITIAL_STATE__ = {note: {noteDetailMap: notes}}", notes)
        extracted = page.evaluate(expression)["xhsNote"]
        assert {key: extracted[key] for key in desired} == desired
        assert not extracted.get("stream")
        page.set_content('<div role="dialog"><div id="noteContainer">公开笔记</div>登录后评论</div>')
        assert page.evaluate(expression)["xhsNote"]["imageList"] == desired["imageList"]
        page.set_content('<div role="dialog">登录后才能查看笔记</div>')
        assert page.evaluate(expression)["xhsNote"] is None
        page.set_content("<body></body>")
        page.evaluate("""() => {
            const modal = document.createElement('div');
            modal.className = 'login-modal';
            modal.textContent = '登录';
            document.body.appendChild(modal);
        }""")
        assert page.evaluate(expression)["xhsLoginRequired"]
        assert page.evaluate(expression)["xhsNote"] is None
        page.evaluate("document.querySelector('.login-modal').hidden = true")
        assert not page.evaluate(expression)["xhsLoginRequired"]
        page.evaluate("window.__INITIAL_STATE__.note.noteDetailMap.abc123.note.noteId = 'abc456'")
        assert page.evaluate(expression)["xhsNote"] is None
    finally:
        page.close()


@pytest.mark.parametrize("case", ["late", "restricted", "timeout", "guest", "second_gate"])
def test_xhs_isolated_navigation(case, monkeypatch, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    from video_downloader import browser_session, resolver

    url = "https://www.xiaohongshu.com/explore/abc123"
    visits = []
    original = playwright.Browser.new_context

    def route(request):
        if request.request.resource_type != "document":
            request.abort()
            return
        visits.append(request.request.url)
        html = '<!doctype html><meta charset="utf-8"><body>Fixture'
        if case in ("guest", "second_gate"):
            html += """<div id="noteContainer" role="dialog">
                <div class="swiper-slide-active"><img width="50" height="60"></div>登录后评论
            </div>
            <div class="login-modal">登录后推荐更懂你的笔记
                <button class="close-button" onclick="this.parentNode.remove()">关闭</button>
            </div>
            <script>
                window.__INITIAL_STATE__ = {note:{noteDetailMap:{abc123:{
                    note:{noteId:"abc123", type:"normal", imageList:[{url:"https://cdn.xhscdn.com/one.jpg"}]}
                }}}};
            </script>"""
            if case == "second_gate":
                html += """<script>document.querySelector('.close-button').addEventListener('click', () =>
                    setTimeout(() => document.body.insertAdjacentHTML('beforeend',
                    '<div class="captcha-container">安全验证</div>'), 120));</script>"""
        elif case == "late":
            html += """<script>
                setTimeout(() => window.__INITIAL_STATE__ = {note:{noteDetailMap:{abc123:{
                    note:{noteId:"abc123", type:"normal", imageList:[{url:"https://cdn.xhscdn.com/one.jpg"}]}
                }}}}, 3400);
            </script>"""
        elif case == "restricted" and request.request.url == url:
            html += """<script>setTimeout(() => location.replace(
                '/website-login/error?error_code=300031&error_code=300012'), 150)</script>"""
        request.fulfill(content_type="text/html", body=html + "</body>")

    def isolated(browser, **options):
        context = original(browser, **options)
        context.route("**/*", route)
        return context

    monkeypatch.setattr(playwright.Browser, "new_context", isolated)
    monkeypatch.setattr(playwright.BrowserType, "launch_persistent_context", lambda *a, **kw: pytest.fail("persistent profile"))
    monkeypatch.setattr(browser_session, "export_cookies", lambda *a: pytest.fail("cookie export"))
    monkeypatch.setattr(browser_session, "BROWSER_PROFILE_DIR", tmp_path / "profile")
    try:
        result = browser_session.resolve_with_browser(url, timeout_ms=1400 if case == "timeout" else 7000)
    except playwright.Error as error:
        if "Executable doesn't exist" in str(error):
            pytest.skip("Playwright Chromium is not installed")
        raise
    assert visits.count(url) == 1
    assert result.cookie_file is None and not (tmp_path / "profile").exists()
    if case in ("late", "guest"):
        resolved = resolver.resolve_from_browser_result(url, result)
        assert [item.url for item in resolved.info.images] == ["https://cdn.xhscdn.com/one.jpg"]
    else:
        with pytest.raises(resolver.VideoDownloaderError) as error:
            resolver.resolve_from_browser_result(url, result)
        assert error.value.code == {
            "timeout": "network_timeout", "restricted": "platform_network_restricted",
            "second_gate": "platform_verification_required",
        }[case]


def test_xhs_guest_prompt_never_clicks_mandatory_or_unrelated_controls(browser):
    from video_downloader.browser_session import _xhs_guest_view
    url = "https://www.xiaohongshu.com/explore/abc123"
    page = browser.new_page()
    try:
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        page.goto(url)
        optional = "登录后推荐更懂你的笔记"
        for requested, text, extra in [
            (url, "请先登录后查看", ""),
            (url, optional + " 登录后才能查看", ""),
            (url, optional, '<div class="captcha-container">验证</div>'),
            (url + "4", optional, ""),
        ]:
            page.set_content(f"""<div class="login-modal">{text}
                <button class="close-button" onclick="this.remove()">关闭</button></div>{extra}""")
            assert not _xhs_guest_view(page, requested)
            assert page.locator(".close-button").is_visible()
    finally:
        page.close()


def test_xhs_engine_choice_before_navigation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from video_downloader import browser_session
    binary = tmp_path / "webkit"
    engines = SimpleNamespace(webkit=SimpleNamespace(executable_path=str(binary)), chromium=object())
    monkeypatch.setattr(browser_session.sys, "platform", "darwin")
    assert browser_session._xhs_browser(engines) is engines.chromium
    binary.touch()
    assert browser_session._xhs_browser(engines) is engines.webkit
    monkeypatch.setattr(browser_session.sys, "platform", "win32")
    assert browser_session._xhs_browser(engines) is engines.chromium


def test_instagram_structured_post_ignores_recommendations(browser):
    source = ast.parse((ROOT / "video_downloader/browser_session.py").read_text())
    expression = next(node.args[0].value for node in ast.walk(source)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "evaluate" and isinstance(node.args[0], ast.Constant))
    image = lambda name: {"media_type": 1, "image_versions2": {"candidates": [{"url": f"https://example.test/{name}.jpg", "width": 640, "height": 640}]}}
    partial = {"code": "fixture", "media_type": 8, "carousel_media": [image("one")]}
    complete = {"code": "fixture", "media_type": 8, "carousel_media_count": 3,
                "carousel_media": [image("one"), image("two"), image("three")]}
    recommendation = {"code": "unrelated", "media_type": 2, "image_versions2": image("recommendation")["image_versions2"]}
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
    page.goto("https://www.instagram.com/p/fixture/")
    try:
        page.set_content(f'<script type="application/json">{json.dumps(partial)}</script><script type="application/json">{json.dumps([recommendation, complete])}</script>')
        data = page.evaluate(expression)
        assert data["postImageUrls"] == [f"https://example.test/{name}.jpg" for name in ("one", "two", "three")]
        assert data["postMediaType"] == 8
        assert not data["postHasVideo"]
        assert not data["postIncomplete"]
        complete["carousel_media"][1]["media_type"] = 2
        complete["carousel_media_count"] = 4
        page.set_content(f'<script type="application/json">{json.dumps(complete)}</script>')
        mixed = page.evaluate(expression)
        assert mixed["postHasVideo"]
        assert mixed["postIncomplete"]
        assert "https://example.test/two.jpg" not in mixed["postImageUrls"]
    finally:
        page.close()


def test_douyin_gallery_images_are_scoped_to_slides(browser):
    source = ast.parse((ROOT / "video_downloader/browser_session.py").read_text())
    expression = next(node.args[0].value for node in ast.walk(source)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "evaluate" and isinstance(node.args[0], ast.Constant))
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
    page.goto("https://www.douyin.com/note/7676089518466771683")
    try:
        page.set_content('''
            <div class="dySwiperSlide"><img src="https://example.test/one.jpg"></div>
            <div class="dySwiperSlide"><img src="https://example.test/two.jpg"></div>
            <img src="https://example.test/recommended.jpg">
        ''')
        data = page.evaluate(expression)
        assert data["douyinImageUrls"] == [
            "https://example.test/one.jpg", "https://example.test/two.jpg",
        ]
    finally:
        page.close()


def test_tiktok_photo_images_ignore_duplicate_slides_and_recommendations(browser):
    source = ast.parse((ROOT / "video_downloader/browser_session.py").read_text())
    expression = next(node.args[0].value for node in ast.walk(source)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "evaluate" and isinstance(node.args[0], ast.Constant))
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
    page.goto("https://www.tiktok.com/@ryanair/photo/7579672560401452311")
    try:
        page.set_content('''
            <div class="swiper-slide swiper-slide-duplicate"><img class="ImgPhotoSlide" src="https://example.test/one.jpg"></div>
            <div class="swiper-slide"><img class="ImgPhotoSlide" src="https://example.test/one.jpg"></div>
            <div class="swiper-slide"><img class="ImgPhotoSlide" src="https://example.test/two.jpg"></div>
            <img src="https://example.test/recommended.jpg">
        ''')
        data = page.evaluate(expression)
        assert data["tiktokImageUrls"] == [
            "https://example.test/one.jpg", "https://example.test/two.jpg",
        ]
    finally:
        page.close()


@pytest.mark.parametrize("matching", [True, False])
def test_tiktok_structured_data_is_scoped_to_current_post(browser, matching):
    source = ast.parse((ROOT / "video_downloader/browser_session.py").read_text())
    expression = next(node.args[0].value for node in ast.walk(source)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "evaluate" and isinstance(node.args[0], ast.Constant))
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
    page.goto("https://www.tiktok.com/@fixture/video/7665840565958872333")
    item = {"id": "7665840565958872333" if matching else "9999999999999999999",
            "video": {"duration": 47, "PlayAddrStruct": {"UrlList": ["https://cdn.example/same-post.mp4"]}}}
    state = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": 0, "itemInfo": {"itemStruct": item}}}}
    try:
        page.set_content(f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(state)}</script>')
        data = page.evaluate(expression)
        if matching:
            assert data["tiktokItem"]["video"] == item["video"]
        else:
            assert data["tiktokItem"] is None
    finally:
        page.close()
