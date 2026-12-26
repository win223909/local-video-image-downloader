# Changelog

This file follows a small Keep a Changelog-style format. It intentionally does not reconstruct historical releases that cannot be verified from the repository history.

## [Unreleased]

## [0.1.59] - 2026-12-26

### Fixed

- Match public Xiaohongshu galleries and video streams to the requested note, preserve image order and reject incomplete galleries. Distinguish optional recommendations from required sign-in or verification.
- Recognize shared links with an escaped colon in the HTTP or HTTPS scheme.
- Improve Douyin video selection and report the downloaded resolution. Tighten media validation and handling of incomplete downloads.
- Keep the original files available after interrupted iPhone conversions and prevent conflicting conversions from overwriting files.

### Changed

- On macOS, prefer isolated Playwright WebKit for Xiaohongshu notes when available. The macOS installer and updater now try to install WebKit separately from Chromium. Older updaters may need the new installer to add WebKit.

## [0.1.58] - 2026-11-10

### Fixed

- Recognize Bilibili legacy muxed MP4 formats with omitted codec metadata; do not substitute player pages or thumbnails for failed video extraction.
- Use verified, unmodified public TikTok media URLs from the matching post when its preferred CDN address fails. Continue rejecting incomplete playback fragments.
- Recover TikTok photo posts through the same post's public document route, validate post identity, and preserve the complete structured gallery instead of recommendations or visible slides alone.
- Isolate simultaneous direct downloads and reserve output filenames without overwriting existing files.
- Refresh expired browser-assisted download URLs, keep LAN console links on the connected Agent, and show empty-input errors next to the input.

### Changed

- Separate link downloads and local conversion into accessible workspace tabs, with a compact toolbar and responsive Chinese/English layouts.
- Serve a small set of Lucide toolbar icons locally with their license notices.

### Notes

- Public sample downloads were verified across Douyin, Bilibili, TikTok, Instagram, YouTube, Xiaohongshu, and X. This does not guarantee every post or network environment; platform restrictions may still prevent downloads.
- Media processing remains on the Local Agent device. No login, CAPTCHA, DRM, paywall, or watermark-removal bypass is added.
- Windows installer validation is static; no clean Windows installation was performed for this release.

## [0.1.57] - 2026-10-22

### Fixed

- Prune expired temporary cookie exports created by older timestamp-based versions without touching fresh exports or unrelated files.

## [0.1.56] - 2026-10-22

### Fixed

- Try alternate URLs for the same Douyin video when a media host rejects the preferred address, and detect clearly incomplete direct-video downloads.
- Report unreachable TikTok video media instead of treating a short playback fragment as a complete file.
- Remove temporary browser cookie exports after failed parsing, refreshed downloads, or history clearing; prune stale exports on startup.
- Clarify unavailable-format errors and generic Instagram/TikTok gallery titles.

### Notes

- TikTok video downloads can still fail when its media hosts deny direct requests. No login, CAPTCHA, DRM, or paywall bypass is included.

## [0.1.55] - 2026-10-22

### Fixed

- Resolve Douyin videos from the matching post's browser detail response when the mobile share page omits media data.
- Keep unrelated network media and placeholder videos out of the result; retain existing gallery checks.

## [0.1.54] - 2026-10-04

### Fixed

- Keep Douyin notes and TikTok photo posts as image galleries, using images scoped to the requested post instead of unrelated recommendations or video responses.
- Preserve longer confirmed galleries and report an incomplete gallery rather than substituting an unverified video.
- Expand public Xiaohongshu share short links to their confirmed note URL before parsing; reject redirects outside HTTPS Xiaohongshu note pages.
- Show a clear unsupported-media error for X image-only posts when their images cannot be reliably confirmed.

### Notes

- Public sample links were rechecked across the main supported platforms. Login, regional restrictions, and platform changes may still prevent individual links from working.

## [0.1.53] - 2026-09-07

### Added

- Manual update checks and build identity reporting in the local control page.
- Regression coverage for update lifecycle, task cancellation, browser polling, and local media processing.

### Fixed

- YouTube thumbnail fallback, Douyin image-post classification, and Instagram carousel post matching.
- Download output tracking and validation of empty or non-media responses.
- Download and conversion cancellation, child-process cleanup, concurrent task limits, and conversion output locking.
- Preview and format-selection resets during polling, task recovery after refresh, and mobile control layout.
- Update restart verification, stale update status handling, and code rollback after failed restart.
- Local-client verification, DELETE preflight handling, token file permissions, and Windows JSON encoding.

### Notes

- Media processing remains on the Local Agent device; production still serves static web assets and update packages.
- Update manifests are not digitally signed. Dependency installation is not transactionally rolled back with application code.
- Platform compatibility can change. Installers remain unsigned; Windows validation for this release is static rather than a clean-machine installation test.

## [0.1.52] - 2026-08-11

### Added

- OSS community documentation and templates.
- CI and focused automated tests.
- Repository architecture documentation.
- GitHub security reporting guidance.

### Security

- Safer ZIP extraction and managed-path validation.
- Basic updater rollback handling.
- Pairing-code rate limiting.
- SHA256 release consistency checks.

### Changed

- Improved repository presentation and local-first architecture documentation.

### Compliance

- Removed active watermark-URL rewriting.
- Removed the browser automation-hiding flag.
- Clarified public-content and trusted-LAN boundaries.

## Existing repository history

The repository history can be reviewed directly with `git log`. Verified recent work includes the Local Agent, local iPhone-compatible conversion, download cancellation, Instagram parsing fixes, English documentation, and local Agent version display.
