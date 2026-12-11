# -*- coding: utf-8 -*-
"""全屏暂存队列的磁盘存储。

为什么不在内存里等：AstrBot 可能热重载/重启，而主人一局 CS2 可能超过
10 分钟；原来 ``wait_not_fullscreen(600)`` 等不到就把视频丢掉。这里把
待发消息和媒体副本落到插件数据目录，进程重启后仍能续发。

设计约束：
* JSON 原子写（临时文件 + os.replace），不做数据库；
* 媒体复制到队列自己的目录，避免 parser 缓存/TEMP 被其他清理器删掉；
* 单条记录只存发送所需字段，不存 MessageChain 对象（不可序列化）。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import time
import uuid

log = logging.getLogger("astrbot.plugin.astrbot_plugin_vchatgo")


class OutboxStore:
    def __init__(self, path: Path, media_dir: Path):
        self.path = Path(path)
        self.media_dir = Path(media_dir)

    # ── 队列文件 ────────────────────────────────────────────────────────────
    def load(self) -> list[dict]:
        try:
            raw = self.path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except FileNotFoundError:
            return []
        except Exception as exc:  # noqa: BLE001
            # 坏文件不能阻断适配器启动；留一份现场供排查，然后从空队列开始。
            try:
                bad = self.path.with_suffix(self.path.suffix + f".bad-{int(time.time())}")
                self.path.replace(bad)
                log.warning("[fullscreen-outbox] 队列文件损坏，已移到 %s：%s", bad, exc)
            except Exception:  # noqa: BLE001
                log.warning("[fullscreen-outbox] 队列文件损坏且无法备份：%s", exc)
            return []
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        # 进程崩溃时最后一条可能停在 sending；启动后重新排队。
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "") == "sending":
                item["status"] = "pending"
                item["last_error"] = "进程重启时发送中断，已重新排队"
        return [i for i in items if isinstance(i, dict)]

    def save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated": time.time(),
            "items": items,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.path)

    # ── 记录与媒体 ──────────────────────────────────────────────────────────
    @staticmethod
    def new_id() -> str:
        return "wxg-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]

    def _item_dir(self, item_id: str) -> Path:
        # id 由本模块生成；仍做一次白名单，避免外部传入路径片段。
        safe = "".join(c for c in str(item_id) if c.isalnum() or c in "-_")
        return self.media_dir / safe

    def copy_media(self, item_id: str, paths: list[str], kind: str) -> list[str]:
        """把媒体复制到队列目录；返回仍存在的绝对路径列表。"""
        out: list[str] = []
        dest_dir = self._item_dir(item_id)
        for idx, raw in enumerate(paths or []):
            src = Path(str(raw or ""))
            if not src.is_file():
                log.warning("[fullscreen-outbox] 媒体不存在，跳过：%s", src)
                continue
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                # 同目录/同文件直接复用；不同目录同名时加序号防覆盖。
                name = src.name or f"{kind}-{idx}"
                dest = dest_dir / f"{idx:02d}-{kind}-{name}"
                if src.resolve() == dest.resolve():
                    out.append(str(dest))
                    continue
                shutil.copy2(src, dest)
                out.append(str(dest))
            except Exception as exc:  # noqa: BLE001
                log.warning("[fullscreen-outbox] 复制媒体失败 %s：%s", src, exc)
        return out

    def cleanup(self, item_id: str) -> None:
        try:
            shutil.rmtree(self._item_dir(item_id), ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
