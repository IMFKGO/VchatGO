# -*- coding: utf-8 -*-
"""插件 Web API：给 pages/settings 的设置页读写用（AstrBot 插件页 bridge）。

全部路由带 /astrbot_plugin_vchatgo/ 命名空间（register_web_api 约定），
最终 URL 由平台挂到 /api/plug/...；响应统一 {"success": bool, "data": ...}，
避免父级 SPA 把裸对象当错误解包。
"""
from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger as log

from . import obs
from .adapter import get_current_adapter
from .config import (
    PLUGIN_NAME,
    effective_config,
    mask_config,
    normalize_patch,
    read_plugin_config,
)
from .status import PLUGIN_VERSION, _wechat_client_running


def _ok(data: Any = None, **extra: Any) -> dict:
    out: dict[str, Any] = {"success": True}
    if data is not None:
        out["data"] = data
    out.update(extra)
    return out


def _err(message: str, **extra: Any) -> dict:
    return {"success": False, "error": str(message), **extra}


class VchatGOWebAPI:
    def __init__(self, plugin) -> None:
        self.plugin = plugin

    def _adapter(self):
        """优先模块登记，热重载后模块全局被重置则从平台管理器找活实例。"""
        ad = get_current_adapter()
        if ad is not None:
            return ad
        try:
            for inst in getattr(self.plugin.context.platform_manager, "platform_insts", []) or []:
                if type(inst).__name__ == "VchatGOAdapter":
                    return inst
        except Exception:  # noqa: BLE001
            pass
        return None

    def register(self) -> None:
        prefix = f"/{PLUGIN_NAME}"
        routes = [
            (f"{prefix}/state", self.api_state, ["GET"], "生效配置 + 运行状态"),
            (f"{prefix}/config", self.api_config, ["POST"], "保存配置并热应用"),
            (f"{prefix}/action", self.api_action, ["POST"], "重启源/测试开库/测试发送"),
            (f"{prefix}/sessions", self.api_sessions, ["GET"], "WCDB 会话列表"),
            (f"{prefix}/logs", self.api_logs, ["GET"], "最近插件日志"),
            (f"{prefix}/observability", self.api_observability, ["GET"],
             "指标 + 死信 + 按 trace 取证（?trace=...&limit=...）"),
        ]
        for route, handler, methods, desc in routes:
            try:
                self.plugin.context.register_web_api(route, handler, methods, desc)
            except Exception:  # noqa: BLE001 单条失败不影响插件
                log.exception("[vchatgo] Web API 注册失败：%s", route)

    # ── 读 ──────────────────────────────────────────────────────────────────
    async def api_state(self, **kwargs: Any) -> dict:
        try:
            eff = effective_config()
            adapter = self._adapter()
            bus = adapter.bus if adapter else None
            status = bus.snapshot() if bus else {
                "ts": 0, "state": "down", "adapter": "weixin_vchatgo",
                "version": PLUGIN_VERSION, "source": "", "dbOpen": None,
                "lastError": "适配器未实例化（平台未启用或加载失败）",
            }
            return _ok({
                "config": mask_config(eff),
                "status": status,
                "platform": {"id": eff.get("id"), "enable": eff.get("enable")},
                "seeded": bool(read_plugin_config().get("_seeded")),
            })
        except Exception as e:  # noqa: BLE001
            log.exception("[vchatgo] state 失败")
            return _err(e)

    async def api_sessions(self, **kwargs: Any) -> dict:
        adapter = self._adapter()
        if not adapter:
            return _err("适配器未实例化")
        try:
            items = await adapter.list_sessions()
            return _ok({"items": items, "count": len(items)})
        except Exception as e:  # noqa: BLE001
            return _err(e)

    async def api_logs(self, **kwargs: Any) -> dict:
        try:
            from quart import request

            n = int(request.args.get("lines", "200"))
        except Exception:  # noqa: BLE001
            n = 200
        n = max(20, min(500, n))
        ring = getattr(self.plugin, "log_ring", None)
        lines = list(ring)[-n:] if ring is not None else []
        return _ok({"lines": lines, "count": len(lines)})

    async def api_observability(self, **kwargs: Any) -> dict:
        """观测层查询：指标、最近死信、可选按 trace 拉完整证据链。"""
        try:
            from quart import request

            limit = int(request.args.get("limit", "30"))
            trace = str(request.args.get("trace", "") or "").strip()
        except Exception:  # noqa: BLE001
            limit, trace = 30, ""
        limit = max(1, min(200, limit))
        data = {
            "metrics": obs.snapshot(),
            "dead": obs.last_dead_letters(limit),
        }
        if trace:
            data["trace"] = trace
            data["events"] = obs.read_trace(trace, limit=limit)
        return _ok(data)

    # ── 写 ──────────────────────────────────────────────────────────────────
    async def api_config(self, **kwargs: Any) -> dict:
        try:
            from quart import request

            body = await request.json
        except Exception:  # noqa: BLE001
            return _err("请求体必须是 JSON")
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        patch = body.get("config") if isinstance(body.get("config"), dict) else body
        clean, errors = normalize_patch(patch, read_plugin_config())
        if errors:
            return _err("；".join(errors), errors=errors)
        try:
            self.plugin.config.update(clean)
            self.plugin.config["_seeded"] = True
            save = getattr(self.plugin.config, "save_config_async", None)
            if save:
                await save()
            else:  # 没有 AstrBotConfig 时退化为直接写文件（极少见）
                import json

                from .config import PLUGIN_CONFIG_PATH

                PLUGIN_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
                PLUGIN_CONFIG_PATH.write_text(
                    json.dumps(dict(self.plugin.config), ensure_ascii=False, indent=2),
                    encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.exception("[vchatgo] 保存配置失败")
            return _err(f"保存失败：{e}")

        eff = effective_config()
        adapter = self._adapter()
        applied = {}
        if adapter:
            try:
                applied = adapter.apply_settings(eff)
            except Exception as e:  # noqa: BLE001
                log.exception("[vchatgo] 热应用失败")
                applied = {"changed": [], "error": str(e)}
        log.info("[vchatgo] 设置已保存并热应用：keys=%s changed=%s",
                 sorted(clean.keys()), applied.get("changed"))
        return _ok({"config": mask_config(eff), "applied": applied,
                    "status": adapter.bus.snapshot() if adapter else None})

    async def api_action(self, **kwargs: Any) -> dict:
        try:
            from quart import request

            body = await request.json
        except Exception:  # noqa: BLE001
            return _err("请求体必须是 JSON")
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        action = str(body.get("action") or "")
        adapter = self._adapter()

        if action == "probe_client":
            running = await asyncio.to_thread(_wechat_client_running)
            if adapter:
                adapter.bus.client_running = running
            return _ok({"clientRunning": running})

        if not adapter:
            return _err("适配器未实例化（平台未启用或加载失败）")

        if action == "restart_source":
            adapter.restart_source()
            return _ok({"state": adapter.bus.snapshot()})

        if action == "test_open":
            try:
                items = await adapter.list_sessions()
                return _ok({"ok": True, "sessions": len(items), "items": items[:20]})
            except Exception as e:  # noqa: BLE001
                return _ok({"ok": False, "error": str(e)})

        if action == "test_send":
            contact = str(body.get("contact") or "").strip()
            text = str(body.get("text") or "").strip()
            if not contact or not text:
                return _err("contact / text 不能为空")
            result = await adapter.test_send(contact, text)
            return _ok({**result, "status": adapter.bus.snapshot()})

        if action == "test_recall":
            # 2026-12-08：撤回自检入口。直连生产 adapter（与真实消息同实例），
            # 独立进程另建 sender 的窗口/UIA 状态和它不一样，验不出真实行为。
            contact = str(body.get("contact") or "").strip()
            text = str(body.get("text") or "").strip()
            try:
                count = max(1, min(3, int(body.get("count") or 1)))
            except (TypeError, ValueError):
                count = 1
            target = str(body.get("target") or "").strip()
            cross = bool(body.get("cross"))
            hint = str(body.get("hint") or "").strip()
            if not contact:
                return _err("contact 不能为空")
            if cross and hasattr(adapter, "recall_cross_session"):
                ok, msg = await adapter.recall_cross_session(
                    contact, target_hint=hint or target,
                    text=text, count=count)
            else:
                ok, msg = await adapter.recall_last(
                    contact, text=text, count=count, target=target)
            return _ok({"ok": bool(ok), "error": str(msg or ""),
                        "status": adapter.bus.snapshot()})

        if action == "test_send_pipeline":
            contact = str(body.get("contact") or "").strip()
            text = str(body.get("text") or "").strip()
            if not contact or not text:
                return _err("contact / text 不能为空")
            result = await adapter.test_send_pipeline(contact, text)
            return _ok({**result, "status": adapter.bus.snapshot()})

        if action == "test_poke":
            # 2026-11-29 拍一拍实机自检：走和生产完全相同的 adapter.poke。
            contact = str(body.get("contact") or "").strip()
            text = str(body.get("text") or "").strip()
            side = str(body.get("side") or "left").strip()
            if not contact:
                return _err("contact 不能为空")
            ok, msg = await adapter.poke(contact, text, side)
            return _ok({"ok": ok, "message": msg, "status": adapter.bus.snapshot()})

        if action == "send_media":
            # 2026-11-25 主人：定时消息（早上 8 点发张图给某人）。
            # 调度在 ops/wechat_schedule.py，真正发送仍复用本适配器的 sender。
            contact = str(body.get("contact") or "").strip()
            image = str(body.get("image") or body.get("path") or "").strip()
            text = str(body.get("text") or "")
            if not contact:
                return _err("contact 不能为空")
            if not image and not text.strip():
                return _err("image / text 至少要有一个")
            result = await adapter.send_media(
                contact, image=image, text=text, dry=bool(body.get("dry")),
                account=str(body.get("account") or "bot"),
                owner_wxid=str(body.get("owner_wxid") or ""))
            return _ok({**result, "status": adapter.bus.snapshot()})

        return _err(f"未知 action：{action}")
