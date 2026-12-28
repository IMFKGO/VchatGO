"""暂存分段计划和恢复规则。此模块不依赖 AstrBot 或 Windows。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Part:
    key: str
    kind: str
    value: str
    options: dict

    def missing(self) -> bool:
        return self.kind != "text" and not Path(self.value).is_file()


def remaining(item: dict) -> list[Part]:
    """已完成的段不再检查源文件。聊天语音与直发一样不重复附送文稿。"""
    sent = set(item.get("sent_parts") or [])
    parts = []
    for kind in ("image", "file", "voice"):
        for idx, entry in enumerate(item.get(kind + "s") or []):
            key = f"{kind}:{idx}"
            if key not in sent:
                opts = entry if isinstance(entry, dict) else {}
                path = opts.get("path") if isinstance(entry, dict) else entry
                parts.append(Part(key, kind, str(path or ""), opts))
    text = item.get("text")
    if text and "text" not in sent and not (item.get("source") == "chat" and item.get("voices")):
        parts.insert(len(parts) if item.get("text_after_media") else 0,
                     Part("text", "text", str(text), {}))
    return parts


def resolve(item: dict, decision: str, now: float) -> bool:
    """返回是否可以删除任务。调用方负责校验用户、加锁和持久化。"""
    if item.get("status") != "unknown" or decision not in ("sent", "retry", "discard"):
        raise ValueError("仅支持对待核对任务执行 sent、retry 或 discard")
    if decision == "discard":
        return True
    part = item.get("inflight_part")
    if decision == "sent":
        if part not in {p.key for p in remaining(item)}:
            raise ValueError("旧记录不含段号。确认整条已发请用 discard，否则核对后再 retry。")
        item.setdefault("sent_parts", []).append(part)
    if not remaining(item):
        return True
    item.update(status="pending", inflight_part="", approved=False, retry_after=0,
                attempts=0, last_error="", resumed_at=now)
    return False


def submit(sender, kind: str, *args):
    """新后端可返回 None 表示结果不明；兼容原有 send_* 接口。"""
    if callable(getattr(type(sender), "send_queued", None)):
        return sender.send_queued(kind, *args)
    return getattr(sender, "send_" + kind)(*args)
