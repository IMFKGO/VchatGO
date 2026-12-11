# -*- coding: utf-8 -*-
"""语音出站入口的统一适配层（2026-11-26 审计 WF-01）。

为什么需要这一层：
适配器 adapter.py 的出站语音只认一个名字 ——
`sender.send_voice(contact, mp3, channel, borrow, device_key)`，
但三个发送器里只有 single_window 实现了这个名字，postmsg 与 legacy(uia)
只有签名不同的 `send_voice_file`。send_backend 一旦切到那两个，
适配器就会调到不存在的属性上抛 AttributeError，被宽异常接住记成「发送失败」，
语音静默降级成文字（没配 STT 就直接丢掉），排障时看起来像后端故障。

这里补一层共用适配：两个后端各自的 send_voice 委托到自己的 send_voice_file，
借设备 / 还原的次序与 single_window 保持一致。

single_window 那份已实测的实现不动 —— 语音链路有主人红线「宁可发文字，
也不发一段录到环境音的垃圾」，跑通的路径不为了消除重复去重构。

并发说明：这里不取发送器外层锁。uia 后端的 send_voice_file 内部自己进
_uia_context，外面再套一把同名锁会有重入风险；适配器本身按消息串行发语音。
"""

try:
    from astrbot.api import logger as log
except Exception:  # noqa: BLE001 - 脱离 AstrBot 单测时兜底
    import logging
    log = logging.getLogger("vchatgo.voice")


def send_voice_via(sender, contact: str, mp3_path: str, channel=None, borrow=None,
                   device_key: str = "", can_send=None, tag: str = "VOICE"):
    """把统一语音入口翻译成 send_voice_file 调用。

    返回 True 成功；"voice_too_long" 超长需改走文件；False 失败。
    任何一步不成立都不发语音，由上层退化成文字。
    """
    if channel is None:
        log.warning("[%s] 语音链路未就绪（播放通道缺）", tag)
        return False
    # borrow 为 None 表示该后端不需要借默认录音端（Soundpad 走 APO 注入，
    # 动默认设备反而会抢游戏麦）。
    state = borrow.borrow() if borrow is not None else None
    if borrow is not None and not state:
        log.warning("[%s] 借用录音端失败，放弃发语音", tag)
        return False
    try:
        return sender.send_voice_file(
            contact, mp3_path, device_key or "VB-Audio",
            can_send=can_send,
            prepare_audio=channel.prepare,
            start_audio=channel.start,
            wait_audio=channel.wait,
            cancel_audio=channel.cancel,
        )
    except Exception:  # noqa: BLE001
        log.exception("[%s] 语音发送异常", tag)
        return False
    finally:
        if borrow is not None and not borrow.restore(state):
            log.error("[%s] 录音端还原失败，请在系统声音设置里手动切回", tag)