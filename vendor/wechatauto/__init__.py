r"""wechatauto —— 只保留 DSH 活跃链路真正用到的子模块（审计 WF-12）。

活跃代码只有两处 import：

  * ``source_wcdb.py``   -> ``from wechatauto.db import WeChatDB``
  * ``single_window.py`` -> ``from wechatauto import accessibility``

其余 47 个模块、5 个子包与 27 个 demo 脚本已移出插件包，备份在
外部备份目录。

注意：不要把重模块重新 import 回这里。空 __init__ 是刻意的——单窗口发送器每次
进程启动都会 import wechatauto.accessibility，如果这里再拉起整套 UIA/媒体栈，
启动会明显变慢。
"""

from __future__ import annotations

__version__ = "1.2.10-pruned"
