# Third-party notices

This repository is a derivative of AstrWeChat and also vendors or depends on
the following third-party components. The AGPL-3.0 license of this repository
does not override their licenses.

## AstrWeChat

- Upstream: https://github.com/CMKH1337/Astrwechat
- Author: CMKH1337 and AstrWeChat contributors
- License: GNU Affero General Public License v3.0 (AGPL-3.0)
- Relationship: this repository is an independent AstrBot platform adapter.
  It is not an official AstrWeChat branch and is not maintained by the upstream
  author.
- Modified by: IMFKGO, starting 2026-12-03.
- See `NOTICE.md` for the attribution and change summary.

## vendor/pylibs/zstandard

- Package: `python-zstandard`
- Purpose: decompress zstd frames used by WeChat appmsg payloads
- Upstream license: BSD-3-Clause
- License text: bundled at `vendor/pylibs/zstandard/LICENSE` (BSD-3-Clause,
  Copyright (c) 2016, Gregory Szorc).

## vendor/wechatauto

- Purpose: minimal Windows automation compatibility layer used by
  `vchatgo/source_wcdb.py` and `vchatgo/sender/single_window.py`
- Upstream: https://github.com/fanyuantaier/wechatauto-replica
- Upstream license: Apache License 2.0 (verified 2026-12-11 via GitHub API,
  spdx_id `Apache-2.0`; full text bundled at `vendor/wechatauto/LICENSE`)
- Modifications: pruned to the two modules this plugin actually imports
  (`db.py`, `accessibility.py`). Upstream copyright and license notices retained.

## vendor/AstrWeChat.exe, wcdb_api.dll, vendor/wcdb

- Purpose: WCDB helper host and native database engine
- Status: not included in this repository. The operator must obtain these
  assets separately and comply with their own licenses.

## Optional runtime dependencies

- ffmpeg, Soundpad, VB-Cable, SenseVoice, WeFlow, AstrBot, WeChat PC client
- These are not bundled. Each project has its own license and terms.
