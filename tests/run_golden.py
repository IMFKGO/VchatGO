# -*- coding: utf-8 -*-
"""跑 golden case：只离线 _build_abm，不读真实数据库，不发消息。

fixture 模式把引用图解析和 packed md5 回查替换成固定测试图，
因此不需要登录微信，也不需要 vendor/AstrWeChat.exe。

返回码：0 全部通过；1 有失败。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
FIXTURE = PLUGIN / "tests" / "fixtures" / "sample.jpg"
sys.path.insert(0, str(PLUGIN.parent))
os.environ.setdefault("DSH_WECHAT_OBS_DIR", str(PLUGIN / "tests" / "_tmp"))

WcdbSource = importlib.import_module(f"{PLUGIN.name}.vchatgo.source_wcdb").WcdbSource


def _load_cfg() -> dict:
    return {
        "db_root": str(PLUGIN / "tests" / "fixtures"),
        "my_wxid": "wxid_bot_example",
        "bot_wxid": "wxid_bot_example",
        "attachments_dir": "",
        "status_file": "",
        "message_dir": "",
    }


async def _fake_resolve_quoted_image(session: str, quote: dict, trace: str = "") -> str:
    return str(FIXTURE)


def _fake_image_md5_from_packed(session: str, local_id=None, server_id=None) -> str:
    return ""


async def _run_one(src: WcdbSource, case: dict) -> bool:
    name = str(case.get("name") or "?")
    item = dict(case["item"])
    media = str(item.get("media_path") or "")
    if media == "tests/fixtures/sample.jpg":
        item["media_path"] = str(FIXTURE)
    abm = await src._build_abm(item)
    if abm is None:
        print(f"FAIL {name}: ABM=None")
        return False
    comps = [type(c).__name__ for c in (abm.message or [])]
    want = list(case.get("expect_components") or [])
    text_want = str(case.get("expect_text_contains") or "")
    ok = comps == want and (not text_want or text_want in str(abm.message_str or ""))
    print(f"{'PASS' if ok else 'FAIL'} {name}: components={comps} text={abm.message_str!r}")
    if not ok:
        print(f"  want={want} text_contains={text_want!r}")
    return ok


async def main() -> int:
    data = json.loads((PLUGIN / "tests" / "golden_cases.json").read_text(encoding="utf-8-sig"))
    src = WcdbSource(_load_cfg(), emit=lambda abm: None)
    src._resolve_quoted_image = _fake_resolve_quoted_image
    src._image_md5_from_packed = _fake_image_md5_from_packed
    results = []
    for case in data.get("cases", []):
        results.append(await _run_one(src, case))
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
