# NOTICE

## AstrWeChat

This project is a derivative work of **AstrWeChat**:

- Upstream: https://github.com/CMKH1337/Astrwechat
- Upstream author: CMKH1337 and AstrWeChat contributors
- Upstream license: GNU Affero General Public License v3.0 (AGPL-3.0)
- Relationship: independent AstrBot platform adapter. It is **not** an official AstrWeChat branch and is **not** maintained by the upstream author.
- Modified by: IMFKGO, starting 2026-12-03.

### Summary of changes

The upstream project is an Electron desktop application with a separate Python Bridge and OneBot v11 reverse WebSocket integration. This repository rewrites the integration as a native AstrBot platform plugin:

- Registers the `weixin_vchatgo` platform and feeds events directly into AstrBot's event bus instead of running a separate OneBot Bridge.
- Uses WCDB direct reads as the primary inbound source and WeFlow SSE as fallback.
- Adds `single`, `postmsg` and `legacy` Windows UI Automation senders, off-screen single-window sending and a full-screen outbox.
- Moves reply policy to AstrBot `scope`; the plugin keeps transport, deduplication and session routing.
- Adds trace-based observability, structured events, dead letters, metrics, replay tooling and offline golden cases.
- Adds Soundpad APO and VB-Cable voice backends and an AstrBot settings page.

The upstream copyright and license notices are retained. This project is distributed under AGPL-3.0; see `LICENSE`.

## Other third-party components

`vendor/pylibs/zstandard`, `vendor/wechatauto`, AstrBot, WeFlow, NapCat, ffmpeg, Soundpad, VB-Cable, SenseVoice and the WeChat PC client are separate components with their own licenses and terms. See `THIRD-PARTY-NOTICES.md`.
