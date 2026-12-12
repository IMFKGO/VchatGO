# -*- coding: utf-8 -*-
"""发送器工厂（从 AstrWeChat bridge/senders.py 收编，send_backend 配置驱动）。"""
from __future__ import annotations

import logging

from astrbot.api import logger as log


def build_sender(cfg: dict):
    """按 send_backend 构建发送器；均基于 UiaSender（窗口定位/屏外管理共用）。"""
    from .uia_sender import UiaSender

    uia = UiaSender(
        detailed_logging=bool(cfg.get("uia_detailed_logging", False)),
        direct_window=False,
        bot_wxid=str(cfg.get("bot_wxid") or ""),
        offscreen_send=cfg.get("uia_offscreen_send", False) is not False,
        restore_clipboard=cfg.get("uia_restore_clipboard", True) is not False,
        keep_offscreen=cfg.get("uia_keep_offscreen", False) is not False,
    )
    backend = str(cfg.get("send_backend") or "single").strip().lower()
    if backend in ("single", "single_window", "uia_single"):
        from .single_window import SingleWindowSender

        # 媒体走「会话独立窗口」直连：窗口标题就是会话名，省掉主窗口
        # Ctrl+F 搜索切会话那 5 秒（实测 52.939→58.160 全耗在这里）。
        media = UiaSender(
            detailed_logging=bool(cfg.get("uia_detailed_logging", False)),
            direct_window=True,
            bot_wxid=str(cfg.get("bot_wxid") or ""),
            offscreen_send=cfg.get("uia_offscreen_send", False) is not False,
            restore_clipboard=cfg.get("uia_restore_clipboard", True) is not False,
            keep_offscreen=cfg.get("uia_keep_offscreen", False) is not False,
        )
        log.info("发送后端：single（每会话独立聊天窗 + 无焦点键盘投递；媒体直连会话窗口）")
        return SingleWindowSender(
            bot_wxid=str(cfg.get("bot_wxid") or ""),
            detailed_logging=bool(cfg.get("uia_detailed_logging", False)),
            media_sender=media,
            # 语音气泡必须能切换群聊会话（direct_window=True 只认标题==会话名的
            # 窗口），所以复用上面这个主窗 UiaSender，而不是 media。
            voice_sender=uia,
            # 桌面可能同时开着主人自己的微信（两个实例都叫「微信」）：
            # owner_names 是机器人会话列表里该有的那条私聊，bot_names 是主人
            # 那个实例里会出现的机器人昵称，靠这两个信号锁定机器人实例。
            owner_names=cfg.get("owner_names") or ["主人"],
            bot_names=cfg.get("bot_nicknames") or [],
            # 机器人账号的数据目录名（wxid_xxx_<hash>）——锁实例的硬证据
            account_hint=cfg.get("my_wxid") or "",
        )
    if backend == "postmsg":
        from .postmsg_sender import PostMsgSender
        from .single_window import SingleWindowSender

        # 2026-11-28：文本仍走无焦点 PostMessage；媒体不再交给 legacy 的
        # Ctrl+F 搜索切群（微信 4.x 空标题会误贴当前会话）。单窗发送器按
        # session_item_* 行 PostMessage 点击，alpha 层化，发送前后校验标题；
        # keep_window=True 表示不搬窗、不 park、不碰光标，前台保持原样。
        media = SingleWindowSender(
            bot_wxid=str(cfg.get("bot_wxid") or ""),
            detailed_logging=bool(cfg.get("uia_detailed_logging", False)),
            keep_window=True,
            account_hint=str(cfg.get("my_wxid") or ""),
            owner_names=cfg.get("owner_names") or ["主人"],
            bot_names=cfg.get("bot_nicknames") or [],
            screen_classes=cfg.get("fullscreen_game_classes"),
            screen_processes=cfg.get("fullscreen_game_processes"),
            # 2026-12-12：补上 voice_sender。send_image 的兜底路径是
            #   v = getattr(self, "_voice", None); if v is None: return False
            # postmsg 分支原先没传，_voice 恒为 None → 控件级 Ctrl+V 一旦
            # 出不了草稿（窗口被压后台、或键鼠闸拦住真实点击那一步），
            # 图片必然失败，且失败文案只有兜底句「图片未落地」，看不出真因。
            # single 分支一直有这行，这里是对齐。
            voice_sender=uia,
        )
        # 2026-11-29：拍一拍要右键头像、点「拍一拍」菜单，窗口必须在屏内。
        # 单独一个 keep_window=False 的发送器：拍之前进屏，finally 里 park，
        # 不影响文本/媒体那条 keep-window 路径。
        poke = SingleWindowSender(
            bot_wxid=str(cfg.get("bot_wxid") or ""),
            detailed_logging=bool(cfg.get("uia_detailed_logging", False)),
            keep_window=False,
            account_hint=str(cfg.get("my_wxid") or ""),
            owner_names=cfg.get("owner_names") or ["主人"],
            bot_names=cfg.get("bot_nicknames") or [],
            screen_classes=cfg.get("fullscreen_game_classes"),
            screen_processes=cfg.get("fullscreen_game_processes"),
        )
        log.info("发送后端：postmsg（无焦点 PostMessage；媒体走 single keep-window，fallback=%s）",
                 cfg.get("media_clipboard_fallback", True))
        return PostMsgSender(
            uia,
            media_clipboard_fallback=bool(cfg.get("media_clipboard_fallback", True)),
            media_sender=media,
            poke_sender=poke,
            screen_classes=cfg.get("fullscreen_game_classes"),
            screen_processes=cfg.get("fullscreen_game_processes"),
            text_uia_fallback=cfg.get("text_uia_fallback", True) is not False,
            # 2026-12-08 10:30：发送后回读微信消息库 WAL，确认消息真落地，
            # 不再让「投递即报 ok」骗过上层（会把没说过的话记成 self 历史）。
            wcdb_root=str(cfg.get("db_root") or ""),
            wcdb_account=str(cfg.get("my_wxid") or ""),
        )
    log.info("发送后端：legacy（屏外激活 + 键盘模拟 + 剪贴板快照还原）")
    return uia
