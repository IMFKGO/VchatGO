# -*- coding: utf-8 -*-
"""轻量观测层：trace、结构化事件、死信、指标。

目标不是再造一套日志系统，而是把「图没加载 / 发送失败」变成可定位、可回放
的一条证据链。所有写入都在插件 data/observability 下，默认滚动 5 份、每份
8MB；只存排查需要的字段，正文做截断，密钥/数据库路径不进事件。

约定：
* ``trace_id`` 由微信的 server_id/local_id 派生，贯穿 source → adapter → sender；
* ``event`` 写 events.jsonl，同时用一行人类日志打到 astrbot.log；
* ``failure`` 写 events.jsonl + dead-letter.jsonl，带 error_code/retryable；
* ``flush_metrics`` 把计数器写到 metrics.json，供看板/巡检读取。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
# 离线回放/测试用环境变量隔离，避免把合成 trace 写进生产证据链。
OBS_DIR = Path(os.environ.get("DSH_WECHAT_OBS_DIR") or
               str(_PLUGIN_DIR / "data" / "observability"))
EVENTS_PATH = OBS_DIR / "events.jsonl"
DEAD_PATH = OBS_DIR / "dead-letter.jsonl"
METRICS_PATH = OBS_DIR / "metrics.json"

_MAX_BYTES = 8 * 1024 * 1024
_KEEP_FILES = 5
_MAX_STR = 500
_FLUSH_SEC = 5.0

_lock = threading.RLock()
_metrics: dict[str, Any] = {
    "startedAt": int(time.time()),
    "inbound": 0,
    "inboundPlainOnly": 0,
    "imageQueued": 0,
    "imageResolved": 0,
    "imageMissing": 0,
    "abmBuilt": 0,
    "sendTextOk": 0,
    "sendTextFail": 0,
    "sendMediaOk": 0,
    "sendMediaFail": 0,
    "deadLetter": 0,
    "lastTrace": "",
    "lastStage": "",
    "lastErrorCode": "",
    "lastErrorAt": 0,
    "gauges": {},
}
_last_flush = 0.0

try:  # 插件运行时走 AstrBot logger；离线脚本也能退化到标准 logging
    from astrbot.api import logger as _log  # type: ignore
except Exception:  # noqa: BLE001
    _log = logging.getLogger("astrbot.plugin.astrbot_plugin_vchatgo.obs")


def _now() -> float:
    return time.time()


def _safe(value: Any) -> Any:
    """把事件字段裁到可落盘的大小，避免正文/异常把 JSONL 撑爆。"""
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_safe(v) for v in value[:20]]
    if isinstance(value, dict):
        return {str(k): _safe(v) for k, v in list(value.items())[:30]}
    return _safe(str(value))


def preview(text: Any, limit: int = 160) -> str:
    text = "" if text is None else str(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def trace_id(*, local_id: Any = None, server_id: Any = None,
             message_id: Any = None) -> str:
    base = str(server_id or local_id or message_id or "").strip()
    if base:
        clean = re.sub(r"[^0-9A-Za-z_-]", "", base)
        return "wx-" + (clean[-24:] or uuid.uuid4().hex[:12])
    return "wx-" + uuid.uuid4().hex[:12]


def touch(item: dict) -> str:
    """给 helper 吐出的消息补一个稳定 trace_id（同一条消息复用）。"""
    tid = str(item.get("trace_id") or "").strip()
    if not tid:
        tid = trace_id(local_id=item.get("local_id"),
                       server_id=item.get("server_id"),
                       message_id=item.get("id"))
        item["trace_id"] = tid
    return tid


def _rotate(path: Path) -> None:
    try:
        if not path.exists() or path.stat().st_size < _MAX_BYTES:
            return
    except OSError:
        return
    for idx in range(_KEEP_FILES - 1, 0, -1):
        src = path.with_name(path.name + f".{idx}")
        dst = path.with_name(path.name + f".{idx + 1}")
        try:
            if src.exists():
                os.replace(src, dst)
        except OSError:
            pass
    try:
        os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def _append(path: Path, row: dict) -> None:
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate(path)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:  # noqa: BLE001
        # 观测层绝不能反向打断消息链路。
        pass


def event(stage: str, action: str, *, trace: str = "", level: str = "info",
          **fields: Any) -> None:
    row = {
        "ts": round(_now(), 3),
        "stage": str(stage),
        "action": str(action),
        "trace": str(trace or ""),
        "level": str(level),
    }
    row.update({k: _safe(v) for k, v in fields.items() if v is not None})
    _append(EVENTS_PATH, row)
    with _lock:
        if trace:
            _metrics["lastTrace"] = str(trace)
        _metrics["lastStage"] = f"{stage}.{action}"
    if level in ("warning", "error", "warn"):
        _log.warning("[obs] %s.%s trace=%s %s", stage, action, trace or "-",
                     _fmt(fields))
    else:
        _log.info("[obs] %s.%s trace=%s %s", stage, action, trace or "-",
                  _fmt(fields))
    maybe_flush_metrics()


def _fmt(fields: dict) -> str:
    parts = []
    for key, val in list(fields.items())[:8]:
        if val is None:
            continue
        txt = preview(val, 80)
        parts.append(f"{key}={txt!r}")
    return " ".join(parts)


def inc(name: str, n: int = 1) -> None:
    with _lock:
        _metrics[name] = int(_metrics.get(name) or 0) + int(n)


def set_gauge(name: str, value: Any) -> None:
    with _lock:
        _metrics.setdefault("gauges", {})[str(name)] = _safe(value)


def failure(stage: str, code: str, exc: BaseException | str | None = None, *,
            trace: str = "", retryable: bool = False, **fields: Any) -> None:
    detail = "" if exc is None else f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
    safe_fields = {k: v for k, v in fields.items() if k != "detail"}
    row = {
        "ts": round(_now(), 3),
        "stage": str(stage),
        "code": str(code),
        "trace": str(trace or ""),
        "retryable": bool(retryable),
        "detail": _safe(detail),
    }
    row.update({k: _safe(v) for k, v in safe_fields.items() if v is not None})
    _append(DEAD_PATH, row)
    with _lock:
        _metrics["deadLetter"] = int(_metrics.get("deadLetter") or 0) + 1
        _metrics["lastErrorCode"] = str(code)
        _metrics["lastErrorAt"] = int(_now())
        if trace:
            _metrics["lastTrace"] = str(trace)
    event(stage, "failure", trace=trace, level="warning", error_code=code,
          retryable=bool(retryable), detail=detail, **safe_fields)
    maybe_flush_metrics(force=True)


def last_dead_letters(limit: int = 20) -> list[dict]:
    try:
        lines = DEAD_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-max(1, int(limit)):]:
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    return out


def read_trace(tid: str, limit: int = 200) -> list[dict]:
    tid = str(tid or "").strip()
    if not tid:
        return []
    rows = []
    for path in [EVENTS_PATH, DEAD_PATH] + [
        EVENTS_PATH.with_name(EVENTS_PATH.name + f".{i}") for i in range(1, _KEEP_FILES + 1)
    ]:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if str(row.get("trace") or "") == tid:
                    rows.append(row)
        except OSError:
            continue
    rows.sort(key=lambda x: float(x.get("ts") or 0))
    return rows[-max(1, int(limit)):]


def snapshot() -> dict:
    with _lock:
        data = json.loads(json.dumps(_metrics, ensure_ascii=False))
    data["updatedAt"] = int(_now())
    data["eventsPath"] = str(EVENTS_PATH)
    data["deadPath"] = str(DEAD_PATH)
    return data


def flush_metrics(force: bool = False) -> None:
    global _last_flush
    now = _now()
    if not force and now - _last_flush < _FLUSH_SEC:
        return
    with _lock:
        if not force and now - _last_flush < _FLUSH_SEC:
            return
        _last_flush = now
        data = json.loads(json.dumps(_metrics, ensure_ascii=False))
        data["updatedAt"] = int(now)
        text = json.dumps(data, ensure_ascii=False, indent=1)
    try:
        METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = METRICS_PATH.with_suffix(".json.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, METRICS_PATH)
    except Exception:  # noqa: BLE001
        pass


def maybe_flush_metrics(force: bool = False) -> None:
    if force or _now() - _last_flush >= _FLUSH_SEC:
        flush_metrics(force=force)
