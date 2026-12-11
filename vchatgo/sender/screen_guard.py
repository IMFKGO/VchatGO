# -*- coding: utf-8 -*-
"""全屏/游戏前台判定（纯逻辑，方便离线测试）。

2026-12-02 事故：CS2 是 ``SDL_app`` 无边框全屏，Windows 的
``SHQueryUserNotificationState`` 只报 ``QUNS_BUSY=2``，而旧版守门只认
``QUNS_RUNNING_D3D_FULL_SCREEN=3`` / ``QUNS_PRESENTATION_MODE=4``，于是
16:46 的微信视频发送直接放行，``ShowWindow(SW_SHOW)`` 把前台从 CS2 抢走。

这里把判定拆成纯函数：Win32 查询在 ``uia_native.py``，规则在这里，
测试可以直接覆盖 CS2、豆包跨屏最大化、普通窗口三种情况。
"""
from __future__ import annotations

from typing import Iterable, Mapping, Sequence

QUNS_BUSY = 2
QUNS_D3D = 3
QUNS_PRESENTATION = 4

# 这些窗口类在 Windows 上基本只出现在游戏/渲染器；仍要求窗口覆盖整块显示器，
# 避免把同类的普通小窗误判成全屏。
DEFAULT_GAME_CLASSES: tuple[str, ...] = (
    "SDL_app",
    "UnityWndClass",
    "UnrealWindow",
    "CryENGINE",
    "D3D Window",
)

# 进程名兜底：前台是这些进程时，即使游戏是窗口化/无边框也先暂存。
# 默认只放已知会抢键鼠的 CS2；其他游戏可按需在配置里追加。
DEFAULT_GAME_PROCESSES: tuple[str, ...] = (
    "cs2.exe",
    "csgo.exe",
)


def _norm_items(items: Iterable[str] | None) -> tuple[str, ...]:
    out: list[str] = []
    for item in items or ():
        text = str(item or "").strip()
        if text:
            out.append(text.casefold())
    return tuple(out)


def _covers_monitor(rect: Sequence[int] | None,
                    monitor_rect: Sequence[int] | None,
                    tolerance: int = 4) -> bool:
    """窗口矩形是否覆盖整块显示器（允许 few px 的边框误差）。"""
    if not rect or not monitor_rect or len(rect) < 4 or len(monitor_rect) < 4:
        return False
    try:
        left, top, right, bottom = (int(v) for v in rect[:4])
        ml, mt, mr, mb = (int(v) for v in monitor_rect[:4])
    except (TypeError, ValueError):
        return False
    if right <= left or bottom <= top:
        return False
    return (
        left <= ml + tolerance
        and top <= mt + tolerance
        and right >= mr - tolerance
        and bottom >= mb - tolerance
    )


def classify_screen_state(*,
                          quns: int,
                          foreground: Mapping[str, object] | None,
                          monitor_rect: Sequence[int] | None,
                          game_classes: Iterable[str] | None = None,
                          game_processes: Iterable[str] | None = None,
                          game_process_running: bool = False) -> dict:
    """返回 ``{busy, reason, quns, foreground}``。

    ``foreground`` 至少提供 ``class``、``process``、``rect``、``title``。
    规则顺序：
    1. QUNS 3/4 = Windows 明确的 D3D/演示全屏，直接忙；
    2. 前台进程命中游戏列表 = 忙（窗口化也算，用户还在游戏里）；
    3. QUNS=2 且类是游戏类且覆盖整块显示器 = 忙（CS2 这条）；
    4. 其余不忙——豆包跨双屏最大化虽然常报 QUNS=2，但类是
       ``Chrome_WidgetWin_1``，不会被第 3 条误伤。
    """
    fg = dict(foreground or {})
    classes = _norm_items(game_classes if game_classes is not None else DEFAULT_GAME_CLASSES)
    processes = _norm_items(game_processes if game_processes is not None else DEFAULT_GAME_PROCESSES)

    try:
        quns_i = int(quns)
    except (TypeError, ValueError):
        quns_i = 0
    fg_class = str(fg.get("class") or "").strip()
    fg_process = str(fg.get("process") or "").strip()
    process_base = fg_process.replace("/", "\\").rsplit("\\", 1)[-1].casefold()
    fg_rect = fg.get("rect")

    if quns_i in (QUNS_D3D, QUNS_PRESENTATION):
        return {
            "busy": True,
            "reason": f"quns={quns_i}",
            "quns": quns_i,
            "foreground": fg,
        }
    # QUNS=2 还可能是 Steam 覆盖层暂时抢了前台；只要配置里的游戏进程
    # 仍在跑，就不能当成“空闲”。这条比只看前台进程更保守。
    if quns_i == QUNS_BUSY and game_process_running:
        return {
            "busy": True,
            "reason": f"quns={quns_i}+game-process-running",
            "quns": quns_i,
            "foreground": fg,
        }
    if process_base and process_base in processes:
        return {
            "busy": True,
            "reason": f"game-process={process_base}",
            "quns": quns_i,
            "foreground": fg,
        }
    if (
        quns_i == QUNS_BUSY
        and fg_class
        and fg_class.casefold() in classes
        and _covers_monitor(fg_rect, monitor_rect)
    ):
        return {
            "busy": True,
            "reason": f"quns={quns_i}+game-class={fg_class}",
            "quns": quns_i,
            "foreground": fg,
        }
    return {
        "busy": False,
        "reason": f"quns={quns_i}",
        "quns": quns_i,
        "foreground": fg,
    }
