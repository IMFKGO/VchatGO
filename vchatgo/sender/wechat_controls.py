"""微信桌面控件查询。只读、按窗口即时查询，不缓存 COM 代理或执行点击。"""
from __future__ import annotations

import logging
import time

from .uia_lock import uia_guard

SESSION_ROW = "session_item_"
SESSION_LIST = "session_list"
INPUT = "chat_input_field"
MESSAGES = "chat_message_list"
LABEL = "current_chat_name_label"
SEARCH = "search_list"
RESULT = "search_item_"


def _nodes(auto, root):
    if root is None:
        return
    for node, _ in auto.WalkControl(root, maxDepth=40):
        try:
            aid = node.AutomationId or ""
        except Exception:
            # 窗口重绘时单个节点可能已被销毁。
            continue
        if isinstance(aid, str):
            yield node, aid


def first_by_id(auto, root, expected):
    return next((n for n, aid in _nodes(auto, root) if aid == expected), None)


def readiness(auto, hwnd):
    """分别报告聊天控件和搜索浮层。只有前者能证明聊天界面已展开。"""
    overlay = False
    for _, aid in _nodes(auto, auto.ControlFromHandle(hwnd)):
        if aid.startswith(SESSION_ROW) or aid == INPUT:
            return True, overlay
        if aid == SEARCH:
            overlay = True
    return False, overlay


def any_ready(auto, candidates):
    for hwnd in candidates:
        if hwnd:
            try:
                if readiness(auto, hwnd)[0]:
                    return True
            except Exception:
                continue
    return False


def search_result(auto, hwnd, query):
    for node, aid in _nodes(auto, auto.ControlFromHandle(hwnd)):
        if aid.startswith(RESULT) and query in (node.Name or ""):
            return node
    return None


def chat_label(auto, hwnd):
    with uia_guard("chat_label"):
        for node, aid in _nodes(auto, auto.ControlFromHandle(hwnd)):
            if LABEL in aid:
                try:
                    return node.Name or ""
                except Exception:
                    continue
    return None


def chat_pair(auto, hwnd):
    # 调用方在获取 UIA 对象前已经持有进程锁。保留旧版的最后匹配规则。
    inp = messages = None
    for node, aid in _nodes(auto, auto.ControlFromHandle(hwnd)):
        if aid == INPUT:
            inp = node
        elif aid == MESSAGES:
            messages = node
    return inp, messages


def session_rows(auto, hwnd):
    with uia_guard("session_rows"):
        return [(n, aid[len(SESSION_ROW):]) for n, aid in _nodes(auto, auto.ControlFromHandle(hwnd))
                if aid.startswith(SESSION_ROW)]


def session_names(auto, hwnd, normalize):
    names = []
    try:
        with uia_guard("session_names"):
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return names
            deadline = time.monotonic() + 6.0
            for count, (node, _) in enumerate(auto.WalkControl(root, maxDepth=40), 1):
                if count > 4000 or time.monotonic() > deadline:
                    logging.getLogger(__name__).warning("微信会话枚举达到上限，已访问 %d 个节点", count)
                    break
                try:
                    aid = node.AutomationId or ""
                    if aid.startswith(SESSION_ROW):
                        names.append(normalize(aid[len(SESSION_ROW):]))
                except Exception:
                    continue
    except Exception:
        pass
    return names


def message_root(auto, hwnd):
    """消息操作依赖列表的可访问名称，不能用输入框或会话列表替代。"""
    with uia_guard("message_root"):
        root = auto.ControlFromHandle(hwnd)
        if root is not None:
            for node, _ in auto.WalkControl(root, maxDepth=30):
                try:
                    if node.ControlTypeName == "ListControl" and node.Name == "消息":
                        return root, node
                except Exception:
                    continue
        return root, None
