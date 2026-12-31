"""暂存分段计划和恢复规则。此模块不依赖 AstrBot 或 Windows。"""
from __future__ import annotations

import re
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


# 列表和指令使用同一序号。发送中、待核对任务可见，但不能用普通指令改变状态。
EDITABLE = ("pending", "approved", "failed")
VISIBLE = (*EDITABLE, "sending", "unknown")


def select(items: list[dict], spec: str) -> list[dict]:
    """解析普通批准/取消指令，保留列表中的原始序号和对象身份。"""
    spec = str(spec or "").strip()
    if spec.casefold() in ("all", "全部", "*"):
        return [item for item in items if item.get("status") in EDITABLE]
    match = re.fullmatch(r"(?:第)?\s*(\d+)\s*(?:条|个)?", spec)
    if match:
        visible = [item for item in items if item.get("status") in VISIBLE]
        index = int(match.group(1)) - 1
        candidates = [visible[index]] if 0 <= index < len(visible) else []
    else:
        candidates = [item for item in items if str(item.get("id")) == spec]
    return [item for item in candidates if item.get("status") in EDITABLE]


def pick(items: list[dict], *, busy: bool, now: float) -> dict | None:
    for item in items:
        status = item.get("status") or "pending"
        if status not in ("pending", "approved") or (busy and status != "approved"):
            continue
        try:
            after = float(item.get("retry_after") or 0)
        except (TypeError, ValueError):
            after = 0
        if after <= now:
            return item
    return None


def expired(item: dict, *, now: float, ttl: float) -> bool:
    if item.get("status") not in EDITABLE:
        return False
    started = item.get("resumed_at") or item.get("created") or now
    return now - float(started) > ttl


@dataclass(frozen=True)
class RetryPlan:
    approved: bool
    attempts: int
    delay: int
    notify: bool


def retry_plan(item: dict, error: str) -> RetryPlan | None:
    """只处理已确认失败的提交。未知结果由 resolve 处理，不能转回自动重试。"""
    if item.get("status") == "unknown" or item.get("inflight_part"):
        raise ValueError("不能重试未核对的发送")
    busy = error.startswith("SCREEN_BUSY ")
    attempts = max(0, int(item.get("attempts") or 0) - int(busy))
    if error.startswith("MEDIA_MISSING ") or (not busy and attempts >= 3):
        return None
    approved = bool(item.get("approved")) or item.get("status") == "approved"
    delay = 30 if attempts >= 3 else (2 if approved else 5)
    return RetryPlan(approved, attempts, delay, not busy and attempts <= 1)
