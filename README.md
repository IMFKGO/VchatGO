<h1 align="center">VchatGO</h1>

<p align="center">
  <img src="logo.png" width="200" alt="VchatGO 图标：DeepSeek 鲸鱼与微信气泡">
</p>

<p align="center"><strong>把 Windows 微信接入 AstrBot，忙碌时暂存，空闲后续发</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/platform-Windows-0078D4" alt="platform Windows">
  <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.16%2C%3C5-6A5ACD" alt="AstrBot >=4.16,<5">
  <img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="license AGPL-3.0">
</p>

VchatGO 让 AstrBot 通过 Windows 微信收发文字、图片、文件和语音，也支持拍一拍和撤回。发送依赖本机微信窗口与桌面自动化。检测到全屏或键鼠忙碌时，支持暂存的消息会等待合适的发送时机。

**[v0.2.8 更新说明](CHANGELOG.md)** · 修复全屏结束后连续补发文字时跳过会话校验的问题。微信控件反复失效时按需恢复，补发结果可通过微信历史记录核对。已有配置和队列可沿用，详见[升级步骤](#从旧版升级)。

受 NapCat 生态启发。跟随微信 4.x 版本适配。

![设置页概览](docs/assets/settings-overview.png)

## 目录

- [功能概览](#功能概览)
- [开始使用](#开始使用)
- [从旧版升级](#从旧版升级)
- [语音](#语音)
- [全屏暂存](#全屏暂存)
- [技术实现](#技术实现)
- [版本适配](#版本适配)
- [常见问题](#常见问题)
- [安全与隐私](#安全与隐私)
- [版本与致谢](#版本与致谢)

## 功能概览

VchatGO 是 AstrBot 的微信平台适配器，把本机微信的消息收发接进 AstrBot：

- **消息收发**：私聊、群聊、@、引用、图片、文件、语音、拍一拍、撤回，进出的消息类型基本齐备。
- **后台运行**：发送时窗口停在屏幕外，不抢焦点、不占用键鼠，不影响你用电脑。
- **全屏暂存**：游戏全屏时不硬发，消息落盘暂存，退出后按原顺序续发。
- **可观测**：每条消息有 trace，失败有记录和死信，可回放、可接外部看板。

范围限于本机微信的消息收发——不涉及朋友圈、公众号、支付等生态能力，也不做营销群发。

## 开始使用

### 环境要求

| 条件 | 说明 |
|---|---|
| Windows 10 / 11 | 运行环境 |
| AstrBot `>=4.16,<5` | 插件要装在它里面 |
| 微信 PC 4.x，机器人账号已登录 | 机器上得登着那个用来接 AI 的微信 |
| 两个微信组件文件 | `wcdb_api.dll` 和 `wcdb/` 目录，从上游 AstrWeChat 发布包拿；仓库不随附 |
| Python 3.12，装在 `C:\Program Files\Python312\` | 插件启动时从这里复制一份、改名为 `vendor/AstrWeChat.exe` 作为助手宿主；无需手动放置 |
| 依赖包 | 一条命令装（见下面） |

装好之后，还要在设置页里选一下「接哪些会话」——不然插件不知道该读哪些聊天。

### 可选组件

按需选装，不装不影响文字收发：

| 想要的功能 | 需要什么 |
|---|---|
| 网络不稳时多一条路 | WeFlow 5031（本地服务） |
| 发语音 | Soundpad（Steam）或 VB-Cable，火山 TTS 凭据，以及 `sounddevice`、`ffmpeg` |
| 全屏暂存时从 QQ 收个确认 | NapCat / QQ 适配器 |
| 把收发记录导给外部看板 | 配置 `status_file` / `message_dir` |

### 安装步骤

**1. 装插件**

克隆到 AstrBot 的插件目录，**目录名保持 `astrbot_plugin_vchatgo`**（AstrBot 按这个名字加载，暂存消息的目录也用它，改名会加载失败或丢暂存）：

```powershell
git clone https://github.com/IMFKGO/VchatGO.git `
  <AstrBot>\data\plugins\astrbot_plugin_vchatgo
```

**2. 放文件、装依赖**

把 `wcdb_api.dll` 和整个 `wcdb/` 目录放进插件的 `vendor/`：

```text
vendor/
  wcdb_api.dll
  wcdb/
```

装依赖：

```powershell
python -m pip install -r requirements.txt
```

`AstrWeChat.exe` 不用管，插件启动时会自己生成。这两步只需做一次，以后升级插件不用重来。

**3. 填三处配置，发一条测试**

重启 AstrBot，打开 VchatGO 设置页：

1. **连接**：填 `db_root`（微信数据目录）、`my_wxid`（自己的微信 ID）、`bot_wxid`（机器人的微信 ID）。其余保持默认。
2. **会话**：点「从库里拉取会话」，勾上自己的私聊和一个测试群。
3. **发送**：先发一条测试文字，通了再往下开图片、语音。

其他页面先跳过。建议按「私聊文字 → 群聊文字 → 图片 → 语音」的顺序试，一次全开出了问题不好定位。

配置项的完整清单和默认值在 `_conf_schema.json`，设置页改完立即生效，不用重启。

## 从旧版升级

1. 暂停新任务，等正在发送的消息结束。备份插件配置，以及同一时间的 `fullscreen-outbox.json` 和 `fullscreen-outbox-media/`。保留原有的本机依赖和登录环境。
2. 更新整个插件，保留原目录名和平台 ID。已有配置无需迁移。仅重载插件可能留下旧平台实例，建议重启 AstrBot，或在重载后单独刷新微信平台。
3. 检查数据库连接、监听会话和待核对列表。先用文件传输助手测试一条文字，再恢复日常任务。

回滚前先核对未决任务。旧版可能重放发送中的记录，直接覆盖队列快照也可能丢失刚刚完成的进度。详见[离线验证与升级指南](docs/offline-compatibility.md)。

## 语音

语音要四个环节配合，少一个都发不出来：

1. AstrBot 的回复里带语音，或者文字里有 `[[voice]]` 标记。
2. 插件调火山 TTS 把文字转成 mp3。
3. Soundpad 或 VB-Cable 把 mp3 播进微信正在用的麦克风。
4. 微信把这段录音当成语音气泡发出去。

第一次配：在设置页 **语音** 页打开总开关 → 选 `soundpad` 并填好它的路径和标题 → 填火山 TTS 的 `appid`、`token`、`voice`、`resource` → 发一条测试语音。失败时看 **日志** 页里的 `[adapter]` 和 `[UIA]` 行。

两个边界：语音气泡依赖微信窗口在前台，发送期间不要抢占焦点；语音发送失败时插件**不会**自动转写为文字补发（转写质量差，容易把错字当正常回复），而是上报失败，由上层用原文补发。

![语音设置](docs/assets/settings-voice.png)

## 全屏暂存

游戏结束后，先看任务状态，再决定是否需要手动处理。

| 状态 | 插件会怎么做 | 你可以怎么做 |
| --- | --- | --- |
| 待发 | 等全屏结束、键鼠空闲，再检查目标会话与输入框 | 等待自动补发即可 |
| 待核对 | 发送可能已提交，暂停重试 | 打开对应微信会话核对原文，再用下方命令处理 |
| 失败 | 自动重试已停止 | 查看失败原因，检查账号、窗口或附件后再处理 |

微信有时会临时收起界面自动化（UIA）控件树。看到日志提示“操作时按需恢复”，表示后台已减少重复唤醒。插件会在操作前重新检查控件。**判断账号是否在线时，请同时查看最近心跳、客户端登录状态和数据库连接。** 心跳长时间没有更新时，先检查 AstrBot 服务。

默认支持常见全屏游戏，也可以按进程名补充识别规则。暂存任务会把附件复制到本地，按片段记录发送进度。插件重启后跳过已提交的片段。**本地提交成功不代表对方已收到。**

配置 NapCat 等 QQ 适配器后，可用指定的主人账号私聊机器人管理队列。

| 命令 | 作用 |
| --- | --- |
| `/wxgate list` | 查看队列状态，待核对项会显示片段和完整 ID |
| `/wxgate send <序号或all>` | 批准可发送的任务，可能在全屏期间操作窗口 |
| `/wxgate drop <序号或all>` | 取消可操作的任务，不撤回已发消息 |

### 如何处理待核对消息

例如，图片已发，附言按下回车后微信窗口失去响应。请先打开对应会话，核对附言是否已经出现，再根据结果选择一条命令。将 `<完整ID>` 替换为列表里的完整任务 ID，不要使用序号或 `all`。

| 微信中的实际情况 | 命令 | 后续处理 |
| --- | --- | --- |
| 看得到该片段 | `/wxgate resolve <完整ID> sent` | 标记该段已发，继续剩余部分 |
| 确认该片段未发出 | `/wxgate resolve <完整ID> retry` | 允许重新尝试未完成的部分 |
| 不再继续此任务 | `/wxgate resolve <完整ID> discard` | 放弃整条任务剩余内容 |

无法判断时先保留待核对状态。没有 QQ 也能自动暂存和续发，但待核对项不会自动重试。旧记录如果缺少片段编号，先核对整条消息，确认全部已发后再用 `discard` 关闭记录。

## 技术实现

想了解背后怎么运作的，看这里；不看也不影响使用。

上游 AstrWeChat 是 Electron 桌面程序 + 独立 Python Bridge + OneBot v11 反向 WebSocket。VchatGO 受其启发，但做成了 AstrBot 原生插件：

- **收消息**：直接读微信 4.x 的本地数据库（网络不稳时可切 WeFlow），不改客户端、不碰私有协议。私聊群聊、图片文件、语音转写都能拿到。
- **发消息**：通过 Windows 的 UI 自动化操作微信窗口，不往微信进程注入代码。这就是封号风险低的原因。
- **接进 AstrBot**：注册成 `weixin_vchatgo` 平台，走 AstrBot 自己的事件总线，不用额外跑 Bridge。
- **可追溯**：每条消息都有 trace 记录，失败会进死信，还有指标和回放工具，方便排查和做外部看板。

## 版本适配

微信每次更新都可能改内部布局。VchatGO 不靠写死的地址硬撑，而是三层兜底：

- **动态扫描**：启动时扫描微信的 DLL，按特征找需要的入口，不依赖固定地址。
- **验证回滚**：试着写入后检查界面控件是不是真的出现了；不对就回滚、换下一个，不会把微信弄坏。
- **按版本缓存**：验证通过的地址记下来，下次直接用；扫描失败才退回已知版本表。

大部分微信更新后能自动恢复，只有特征本身被改动时才需要人工重新采集。这也是为什么说「跟随微信 4.x 适配」，而不是承诺「永远支持最新版」。

## 常见问题

**Q：插件读不到微信消息？**

确认 Python 3.12 装在 `C:\Program Files\Python312\`、两个组件文件放对了。还不行就发条测试消息看看有没有新的入站——日志里只有 `plugin_loaded` 不代表消息采集中断了。

**Q：收不到消息？**

检查 `source_mode`、`db_root`、`my_wxid`、`sessions` 和微信是不是还登录着。

**Q：消息发不出去？**

看 `state/wechat-send-failures.json` 里的 `errorCode`、`stage`、`trace`、`detail`，或者设置页日志里的 `[UIA]` 行。先确认微信在运行、机器人窗口还在、会话 ID 填对了。

**Q：图片只显示占位符？**

检查 `image_wait_sec` 和媒体缓存目录权限；引用图还需要能查到真实的 md5。`image_wait_sec=0` 表示用内部默认的 60 秒。

**Q：语音没发出来？**

按顺序查：`voice_enabled` 开了没 → TTS 配了没 → mp3 生成了没 → Soundpad / VB-Cable 播放了没 → 微信窗口在前台没。TTS 报 `403 resource not granted` 通常是 appid 和 `voice_tts_resource` 不匹配；当前能用的是 `seed-icl-2.0` 配对应的音色。

**Q：全屏时消息没发？**

先看 `/wxgate list` 有没有暂存；没有就检查 `fullscreen_defer_enabled` 和游戏识别配置。普通暂存任务会在空闲后续发，待核对项请按[核对指南](#如何处理待核对消息)处理。

## 安全与隐私

- 微信数据库、登录态和密钥只留在你自己的机器上，不会上传。
- 仓库不包含 `data/`、`state/`、配置里的密钥、媒体缓存和日志，也不会包含那两个需要你自备的微信组件文件。
- 微信个人号自动化可能违反平台条款，账号有受限风险。别在没有备份的情况下做批量测试。
- 项目按 AGPL-3.0 开源；对外提供网络服务前，请先确认源码提供方式和上游署名要求。

## 版本与致谢

当前版本见 [`metadata.yaml`](metadata.yaml) 的 `version`，逐版本变更见 [`CHANGELOG.md`](CHANGELOG.md)。升级不用迁移配置。

感谢这些项目提供的思路和能力：[AstrWeChat](https://github.com/CMKH1337/Astrwechat)（上游）、[WeFlow](https://github.com/hicccc77/WeFlow)、[Akasha-WeChat](https://github.com/alingalingling/Akasha-WeChat)、[AstrBot](https://github.com/AstrBotDevs/AstrBot)。

### 许可证与署名

上游 AstrWeChat 以 **AGPL-3.0** 发布，本项目作为二次开发同样按 AGPL-3.0 发布。完整许可证见 [`LICENSE`](LICENSE)，上游署名与改动摘要见 [`NOTICE.md`](NOTICE.md)。

- 上游版权归 CMKH1337 及 AstrWeChat 贡献者所有。
- 本版修改由 IMFKGO 从 2026-12-03 起实施。
- 分发本插件，或把它作为网络服务的一部分提供给他人时，需按 AGPL-3.0 提供对应源码、保留署名并说明改动。
- `vendor/` 中不随仓库分发的组件遵循各自许可证。
