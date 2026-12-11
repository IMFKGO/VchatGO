# -*- coding: utf-8 -*-
"""离线回放/排查入口，不发送微信、不碰发送器。

用法（在 AstrWeChat.exe 宿主里跑，才能复用 WCDB helper 的库环境）：
    python debug_replay.py --trace wx-1000000000000000000
    python debug_replay.py --dead 20
    python debug_replay.py --item-file D:/tmp/item.json

``--item-file`` 的 JSON 是 source_wcdb helper 吐出的一条 item（至少含
session/content/ltype/quote/媒体字段）；脚本只调用 ``_build_abm``，打印组件
和文本，用来复现「引用图没进 Image」「图片没落到本地」这类问题。
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN.parent))
os.environ.setdefault("DSH_WECHAT_OBS_DIR", str(PLUGIN / "data" / "observability-replay"))

obs = importlib.import_module(f"{PLUGIN.name}.vchatgo.obs")


def _load_cfg() -> dict:
    cfg_path = Path(
        os.environ.get("DSH_WECHAT_CONFIG")
        or (PLUGIN.parent.parent / "cmd_config.json")
    )
    all_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    p = next(x for x in all_cfg.get("platform", []) if x.get("id") == "vchatgo")
    return {
        "db_root": p["db_root"],
        "my_wxid": p["my_wxid"],
        "bot_wxid": p["bot_wxid"],
        "attachments_dir": p.get("attachments_dir", ""),
        "status_file": p.get("status_file", ""),
        "message_dir": p.get("message_dir", ""),
    }


async def _replay_item(path: Path) -> int:
    WcdbSource = importlib.import_module(f"{PLUGIN.name}.vchatgo.source_wcdb").WcdbSource

    item = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(item, dict):
        print("item-file 必须是单条 item JSON 对象")
        return 2
    src = WcdbSource(_load_cfg(), emit=lambda abm: None)
    abm = await src._build_abm(item)
    if abm is None:
        print("ABM=None（去重/图片缺失/消息被丢弃）")
        return 1
    comps = [type(c).__name__ for c in (abm.message or [])]
    print("trace:", getattr(abm, "dsh_trace_id", "") or item.get("trace_id") or "-")
    print("components:", comps)
    print("text:", abm.message_str)
    for c in (abm.message or []):
        if type(c).__name__ == "Image":
            print("image:", getattr(c, "file", ""))
    return 0


def _show_trace(tid: str, limit: int) -> int:
    rows = obs.read_trace(tid, limit=limit)
    if not rows:
        print("没有找到 trace:", tid)
        return 1
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", default="", help="按 trace_id 打印完整证据链")
    ap.add_argument("--dead", type=int, default=0, help="打印最近 N 条死信")
    ap.add_argument("--item-file", default="", help="回放一条 helper item JSON")
    ap.add_argument("--limit", type=int, default=200, help="trace 最多打印多少行")
    args = ap.parse_args()

    if args.item_file:
        return asyncio.run(_replay_item(Path(args.item_file)))
    if args.trace:
        return _show_trace(args.trace, args.limit)
    if args.dead:
        rows = obs.last_dead_letters(args.dead)
        if not rows:
            print("死信为空")
            return 0
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
