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
import math
import os
from pathlib import Path
import shutil
import time
import uuid


def recover(item: dict) -> None:
    # 未结清的预写记录优先于普通批准状态，避免旧工具覆盖状态后误发。
    if item.get("inflight_part") or item.get("status") == "unknown":
        item["status"] = "unknown"
        if item.get("approved"):
            item["approved"] = False
        item.setdefault("last_error", "请核对微信发送结果")
        return
    if item.get("status") != "sending":
        return
    item["approved"] = False
    # 旧队列没有预写标记，无法证明未曾调用微信。不能自动重发。
    if item.get("inflight_part") == "":
        item.update(status="pending", last_error="已恢复分段进度")
    else:
        item.update(status="unknown", last_error="发送中断，请核对微信记录")
        item.setdefault("inflight_part", "legacy")


class MediaCopyError(RuntimeError):
    """附件准备失败，不能把残缺消息交给 worker。"""


class OutboxStore:
    def __init__(self, path: Path, media_dir: Path):
        self.path = Path(path)
        self.media_dir = Path(media_dir)
        self.interrupted = False

    # ── 队列文件 ────────────────────────────────────────────────────────────
    def load(self) -> list[dict]:
        self.interrupted = False
        try:
            raw = self.path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except FileNotFoundError:
            return []
        # 读取失败时保留原件；调用方暂停队列，不能用空列表覆盖待核对记录。
        if isinstance(data, dict) and data.get("version", 1) != 1:
            raise ValueError("未知队列版本，请先检查备份")
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
            raise ValueError("暂存队列格式错误")
        seen = set()
        for item in items:
            key = item.get("id")
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("队列任务 ID 缺失或重复")
            seen.add(key)
            self._item_dir(key)
            for field in ("created", "resumed_at", "retry_after"):
                if not math.isfinite(float(item.get(field) or 0)):
                    raise ValueError(f"无效队列时间 {field}")
            if int(item.get("attempts") or 0) < 0:
                raise ValueError("无效重试次数")
            for field in ("images", "files", "voices", "sent_parts"):
                if not isinstance(item.get(field, []), list):
                    raise ValueError(f"无效队列字段 {field}")
            if not all(isinstance(part, str) for part in item.get("sent_parts", [])):
                raise ValueError("无效分段记录")
            previous = item.get("status")
            recover(item)
            if previous != "unknown" and item.get("status") == "unknown":
                self.interrupted = True
        return items

    def save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated": time.time(),
            "items": items,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.path)

    # ── 记录与媒体 ──────────────────────────────────────────────────────────
    @staticmethod
    def new_id() -> str:
        return "wxg-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]

    def _item_dir(self, item_id: str) -> Path:
        # id 由本模块生成；仍做一次白名单，避免外部传入路径片段。
        safe = "".join(c for c in str(item_id) if c.isalnum() or c in "-_")
        if not safe or safe != str(item_id):
            raise ValueError("invalid outbox item id")
        return self.media_dir / safe

    def copy_media(self, item_id: str, paths: list[str], kind: str) -> list[str]:
        """完整复制本批附件，任一失败则清理本次任务的全部副本。"""
        out: list[str] = []
        dest_dir = self._item_dir(item_id)
        for idx, raw in enumerate(paths or []):
            src = Path(str(raw or ""))
            try:
                if not src.is_file():
                    raise FileNotFoundError(src)
                expected_size = src.stat().st_size
                dest_dir.mkdir(parents=True, exist_ok=True)
                # 微信展示原文件名。仅当前任务内重名时追加后缀。
                name = src.name or f"{kind}-{idx}"
                dest = dest_dir / name
                if src.resolve() == dest.resolve():
                    out.append(str(dest))
                    continue
                if dest.exists():
                    stem, ext = os.path.splitext(name)
                    dest = dest_dir / f"{stem}-{idx}{ext}"
                    n = 2
                    while dest.exists():
                        dest = dest_dir / f"{stem}-{idx}-{n}{ext}"
                        n += 1
                shutil.copy2(src, dest)
                if dest.stat().st_size != expected_size or src.stat().st_size != expected_size:
                    raise OSError("复制前后文件长度不一致")
                out.append(str(dest))
            except (OSError, ValueError) as exc:
                self.cleanup(item_id)
                raise MediaCopyError(
                    f"MEDIA_COPY_FAILED {kind}:{idx} {src.name} ({type(exc).__name__})"
                ) from exc
        return out

    @staticmethod
    def same_media(left: dict, right: dict) -> bool:
        """源路径相同也可能已被复用。仅对疑似重试的任务比较队列副本。"""
        def media_path(entry):
            return Path(entry["path"] if isinstance(entry, dict) else entry)

        try:
            for field in ("voices", "images", "files"):
                a, b = left.get(field) or [], right.get(field) or []
                if len(a) != len(b):
                    return False
                for old, new in zip(a, b):
                    src, dst = media_path(old), media_path(new)
                    if src.stat().st_size != dst.stat().st_size:
                        return False
                    with src.open("rb") as first, dst.open("rb") as second:
                        while chunk := first.read(256 * 1024):
                            if chunk != second.read(len(chunk)):
                                return False
                        if second.read(1):
                            return False
        except (OSError, KeyError, TypeError, ValueError):
            # 旧副本缺失或不可读时，不得丢弃新副本。
            return False
        return True

    def cleanup(self, item_id: str) -> None:
        try:
            shutil.rmtree(self._item_dir(item_id), ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
