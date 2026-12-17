# Changelog

面向使用者的版本变更。内部调试记录、测试编号与部署环境信息不属于本文件范围。

## 0.2.4 - 2026-12-17

### 移除对系统「屏幕阅读器」标志的修改

0.2.3 会在发送和巡检时打开 `SPI_SETSCREENREADER`，理由是「延长 gate 租约」。
**那个理由不成立**（租约理论已在 0.2.3 证伪），而这个标志是全局的：

- PowerShell 会因此禁用 PSReadLine，启动时弹「检测到你正在使用屏幕阅读器」的警告
- 其他程序也会开始建无障碍树，多花内存和 CPU

实测（把 gate 写回 0 制造真实塌陷，**不带标志**直接唤醒）：
第 1 轮就恢复，161 节点 / 51 AutomationId / 5 会话行，**0.51 秒**。

现在只保留 `screen_reader_flag()` 做只读查询（诊断用），**任何路径都不再修改它**。
如果你之前被这个标志影响过，它会保持关闭状态，PSReadLine 也会恢复正常。

### 移除开始菜单里的「微信鱼」快捷方式

0.2.3 为了给 Toast 通知注册 AUMID，在开始菜单建了一个 `微信鱼.lnk`，
但它的 TargetPath 指向 `powershell.exe`——点一下就弹出一个 PowerShell 窗口，
纯属副作用。

对照实验证明快捷方式**不是送达的必要条件**：

| 条件 | 事件日志 |
|---|---|
| 快捷方式在开始菜单 | `delivered to DSH.WechatFish` ✅ |
| 快捷方式移走 | `delivered to DSH.WechatFish` ✅ |
| 还原 | `delivered to DSH.WechatFish` ✅ |

只写注册表 `DisplayName` 就够了。快捷方式已删除，`win_toast.register()`
也不再创建它（原来那段 IPropertyStore 内联 C# 一并去掉）。

### 修复

- `tree_healer.ensure_screen_reader_flag()` → 改为 `screen_reader_flag()`（只读）
- `uia_native` 里的同名函数同样改为只读，避免两份实现行为不一致

## 0.2.3 - 2026-12-16

### UIA 树自愈（新增 `vchatgo/sender/tree_healer.py`）

微信的控件树在**冷启动**时是空壳（根为 `mmui` 但没有会话行/输入框），需要往
accessibility gate 写一个字节才会物化。以前这件事只在发送时碰运气做，现在独立成模块：

- **后台巡检**：默认 10 秒一次，发现树不健康就自动唤醒恢复。**健康时纯读不打扰**，
  实测巡检 2 轮 wake 调用 0 次。
- **发送前兜底** `ensure_tree()`：不依赖巡检是否刚好覆盖到这一刻。
- **判据用真实控件**（`session_item_*` / `session_list` / `chat_input_field`），
  不用 `wechatauto._mmui_present` 那个只看根 ClassName 的假判据（空树也报「已物化」）。
- 真实场景实测：把 gate 写回 0（等同冷启动）→ 树塌成 2 节点 → `ensure_tree()`
  0.66 秒恢复到 167 节点 / 50 AutomationId / 5 会话行。

### 微信鱼掉线通知（新增）

- 掉线/恢复时通过 **QQ 私聊**告知主人，附掉线原因与树自愈统计。
  状态机只在**翻转时**发一次，重复掉线不刷屏（实测：在线→掉线→掉线→恢复，只发 2 条）。
- QQ 通道不通时降级到 **Windows 系统通知**（Toast），不依赖任何 IM 平台。
- 新增 `/wxgate notify-test`：自检命令，发一条样本通知确认链路通畅。
- 只通知**不自启**进程：agent 派生的进程会随会话结束被回收
  （`Popen` / `os.startfile` / `ShellExecute` 全都是 Python 父进程，必被回收），
  自启只会制造「起了又死」的假象。请让微信由资源管理器启动。

### Windows 通知必须注册 AUMID（重要）

`CreateToastNotifier('任意名字')` 的 API **永远返回成功**，但 Windows 只给
**已注册的 AppUserModelID** 投递通知，未注册的直接静默丢弃——表现为「代码说发了，
但收不到」。新增 `vchatgo/win_toast.py` 自动注册 `DSH.WechatFish`：

1. 注册表 `HKCU\Software\Classes\AppUserModelId\DSH.WechatFish` 写 DisplayName
2. 开始菜单放带该 AUMID 的快捷方式（用 `IPropertyStore` 写 `System.AppUserModel.ID`，
   `WScript.Shell` 不支持这一步）

实测对照：未注册时事件日志无任何记录；注册后事件日志出现
`Toast ... is delivered to DSH.WechatFish on session 1`。

### 修正 0.2.2 里一个错误结论

0.2.2 的说明写着「gate 是限时租约，wake 后 12~16 秒就塌」，**这个结论是错的**。
重测（纯读采样 90 秒、全程不 wake）：树稳定在 167 节点 / 50 AutomationId，一次没塌；
历史进程也稳定运行过一天多。那组「12~16 秒塌」的数据是在反复 wake + 反复
`SetWindowPos` 的异常环境里测出来的，本身被测试手段干扰了。
正确认知：**树正常运行时稳定，只在冷启动 / 反复搬窗口 / 远程桌面接管 / 进程异常时塌**。
所以巡检是兜底而非续租，间隔从 5 秒放宽到 10 秒。

### 其他修复

- `wake_uia_gate` 的 vendor 路径少一层 `dirname`，AstrBot 进程内一直报
  `No module named 'wechatauto'`，gate 从未被唤醒过。
- `SoundpadChannel._running()` 的 `tasklist` 输出是 GBK，`text=True` 用 utf-8 解码抛
  `UnicodeDecodeError` → 误判 Soundpad 没在跑、重复拉起。改收 bytes 手动解码。
- 统一版本号：`metadata.yaml` 与 `status.py` 之前不一致（0.2.2 / 0.1.3），现在都是 0.2.3。

## 0.2.2 - 2026-12-13

- 新增 `ensure_screen_reader_flag()`：发送前开系统读屏标志（Windows 官方辅助功能开关）。
- 新增 `wake_uia_gate()`：按真实控件（session_item_/chat_input_field/session_list）校验，不用 wechatauto 的假判据。
- `_controls_retry()`：树塌后现场唤醒 + 重取，不依赖只看时间的 5 秒缓存。
- 停窗算式全仓统一 `x_virtual + 8`（贴虚拟屏左边缘）：原来推到虚拟桌面外，DWM 停止渲染导致 PostMessage 被 Qt 丢弃。

- 复发修复（8fix169 回归）：uia_native 三处停靠算式又变回 x_virtual-width-24，把机器人窗口停到虚拟桌面之外，DWM 不渲染 → UIA 树只剩空壳、所有发送永久失败。改回 x_virtual+8（虚拟屏内最左）。

- 修复退出全屏后暂存消息被丢弃：发送器内部判全屏时抛 ScreenBusy 而非 return False，原因不丢失，outbox 继续等而不是重试 3 次标 failed。

- 开放任意微信内置表情码：`[任意名字]` 原样透传给微信，不再受 1~6 字限制和别名白名单约束；裸名字（漏写括号）也认，上限对齐入站正则的 8 字。

- 修复炸弹表情发不出去：微信 4.2.1 起「点表情面板」全线失效（面板能开但点不中，输入框 Value 恒空）。改走文本通道：输入「[炸弹]」回车，微信自动转原生表情，不碰坐标。旧面板路径保留为兜底。

- 修复连发多图重复：草稿判定改为「正好比基线多 1 个」，多粘了清空重来；多图间 0.8s 间隔；已回车但列表没刷新时不再重发（这才是最后一张发两遍的真因）。
- 修复没全屏却进暂存：键鼠空闲阈值 1.2s/3.0s 收紧到 0.4s/2.5s，切窗口不再误判为忙。

- 修复合并转发消息（Nodes/Node）被整条丢弃导致回复变空：展开成多条文本发出，不再静默忽略。

- helper 新增 `history` 只读命令：按会话拉最近 N 条（上限 200），带 req_id 防串包，非文本只给占位。宿主侧 `WcdbSource.fetch_history()` 已接通并实测（并发不串包、轮询不受影响）。协议与验收见 `docs/HANDOFF-VCHATGO-HISTORY.md`。

- 微信暂存队列支持自然语言操作：注册 LLM 工具，主人说「发吧」「第 3 条别发了」「看看还压着几条」都能直接执行；同时放宽「发吧」等口语别名作快速通道。
- 暂存清单改为人看的格式：序号、状态、目标、内容摘要（不写入队时间，它不代表发送时刻）；不再显示 wxg- 内部 ID、文件名哈希与 quns/game-class 参数。
- 暂存条目含图片/文件时随通知直接发出图片，不再显示一串文件名。

- 修复视频抢答：指定要看视频时先扣住原消息，等 9 帧拼图补投进上下文再放行，不再先答「看不见」后答「看见了」；点击失败或 90 秒超时自动放行。
- 修复横屏视频点不中下载按钮：箭头位置按气泡宽高比自适应，并在点击前用实时窗口坐标校正 UIA 缓存漂移、多候选点重试、点完留下载时间。
- 修复引用视频时补错画面：按需补投按 refermsg svrid 精确回查落盘标识，不再取「最近一条视频」。
- 按需看视频：只有有人明确指定要看某个视频（引用视频或文字点名）时，才点击视频气泡让微信下载本体，落盘后自动补投 9 帧拼图给模型。平时视频消息静默，不再自报「没看到 / 没落盘」。
- 点击复用拍一拍那套真实鼠标输入队列与副屏窗口准备，点完还原光标；对准视频缩略图上的下载箭头（气泡左侧约 1/5、垂直中间），实机验证点后 3 秒内 mp4 落盘。
- 修复补投去重键不一致导致补投被吞掉的问题（语音补投同修）。
- 修复视频消息不可见：微信已下载的视频此前一律被判成「没下载」，AI 拿不到画面。根因是视频 hardlink 接口返回的是文件名而非完整路径，且调用参数传错；现已能正确定位本地视频并抽取 9 帧拼图交给模型。
- 补充视频链路的诊断日志，便于定位后续落盘问题。

## 0.2.1 - 2026-12-12

- 修复图片发送：无焦点后端下，控件级粘贴失败时缺少兜底发送器，导致图片一律发送失败；现已补齐。
- 修复暂存确认：QQ 确认后的消息若首次发送失败，不再丢失授权；重试间隔缩短，避免长时间无反馈。
- 修复窗口行为：主人把微信最小化后不再被自动恢复到前台。
- 文档：移除指向未公开文档的引用。

## 0.2.0 - 2026-12-08

- 撤回能力：最近一条、指定消息、图片、连续撤回与跨会话撤回。
- 发送稳定性：忙时暂存与续发、失败重试与回执、游戏全屏时暂缓。
- 窗口行为：机器人微信窗口可停在两块屏之外，不占用主屏、不抢占前台。
- 语音：新增 Edge TTS 回退，未配置火山凭据时也能合成并发送语音。
- 新增设置页、运行概览与离线 golden case 回归。
- 发布流程整理：独立版本分支与发布说明生成工具。

## 0.1.4 - 2026-12-06

- 入站文件消息补齐本体：支持 `[文件] 文件名`、appmsg XML 和 CDATA 裸文件名，按微信 `msg/file/YYYY-MM/` 回扫本地路径，挂 `File` 组件并把路径写入正文，文字+文件组合消息不再被同一 `server_id` 误去重。
- 语音发送失败不再用本地 STT 转写补发，改为抛 `WC_VOICE_SEND_FAIL`，由上层用手里已有的原文补发，避免转写乱码冒充正常回复。
- 用户号图片发送补屏外激活兜底；控件级粘贴失败时先等键鼠空闲，再真实点击输入框解除 Windows 前台锁，点完还原光标、Z 序和窗口位置；游戏全屏仍禁止点击。
- 会话列表滚动上限 13→41 步，并加连续 3 步无新行即停止，修复第 17 步才出现的联系人被判“列表里没有”。
- 原生炸弹工具返回改为“已发出”，成功时打 `dsh_bomb_sent` 标记。
- 首轮非全屏发送失败立即发一次提示，不再静默等到第 3 次重试。
- 机器人列表图标改用 `logo-onebot.png`，与 napcat-dsh 显示一致。

## 0.1.3 - 2026-12-03

- 项目更名为 VchatGO；WeFlow 仅作为第三方依赖与致谢保留，不再作为本项目名称。
- AstrBot 插件 ID 从 `astrbot_plugin_wechat_weflow` 改为 `astrbot_plugin_vchatgo`，部署目录同步改名。
- Python 实现包从 `wechat_weflow/` 改为 `vchatgo/`；平台类型从 `weixin_weflow` 改为 `weixin_vchatgo`，平台实例 ID 改为 `vchatgo`。
- 适配器类名改为 `VchatGOAdapter`，插件类名改为 `VchatGOPlugin`，Web API 命名空间跟随新插件 ID。
- 迁移插件配置、插件数据、附件目录和 AstrBot 平台条目；旧配置保留备份，不删除历史数据。

## 0.1.2 - 2026-12-03

- 目录结构收口：Python 实现移入独立子包（0.1.3 起为 `vchatgo/`），根目录只保留 `main.py`、`metadata.yaml`、`_conf_schema.json`、`requirements.txt`、`logo.png`、文档、`pages/`、`tests/`、`vendor/`、`docs/`。
- 同步修正所有 `Path(__file__)`、相对导入和 `vendor`/`data`/`state` 路径；AstrBot 入口仍是根 `main.py`，部署目录不变。
- README 项目结构、版本表和 `CHANGELOG` 同步更新。

## 0.1.1 - 2026-12-03

- README 按上游 AstrWeChat（CMKH1337/Astrwechat）重编，补充上游介绍、致谢、版本差异和安装边界。
- 新增 `NOTICE.md`，保留上游署名、AGPL-3.0 许可和修改声明。
- `LICENSE` 从私有许可改为 AGPL-3.0。

## 0.1.0 - 2026-12-03

- 独立仓库快照，来源为 AstrBot 微信适配器。
- 入站支持 WCDB 4.x 本地库直读和 WeFlow 5031 SSE 回退。
- 出站支持 `single`、`postmsg`、`legacy` 三种 Windows UI 自动化后端。
- 引用图片按 `image_svrid` 回查真实落盘 md5，修复引用图只出 Plain 的问题。
- 新增 trace、结构化事件、死信、指标、回放 CLI 和三条 golden case。
- 发送失败记录补充 trace、阶段、异常类型、可重试和 detail 字段。
- 新增全屏暂存、语音气泡、媒体清理和设置页。

## Earlier milestones

- 2026-11-13: 作为 AstrBot 平台适配器接入微信，替换独立 bridge 进程。
- 2026-11-27: 裁剪 `vendor/wechatauto`，只保留活跃链路需要的模块。
- 2026-12-03: 观测层和发送失败告警落地。
