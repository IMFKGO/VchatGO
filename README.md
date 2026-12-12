<h1 align="center">VchatGO</h1>

<p align="center">
  <img src="logo.png" width="200" alt="VchatGO 图标：DeepSeek 鲸鱼与微信气泡">
</p>

<p align="center"><strong>把本机微信接进 AstrBot 的 Windows 适配器</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/platform-Windows-0078D4" alt="platform Windows">
  <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.16%2C%3C5-6A5ACD" alt="AstrBot >=4.16,<5">
  <img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="license AGPL-3.0">
</p>

VchatGO 是基于 [AstrWeChat](https://github.com/CMKH1337/Astrwechat) 二次开发的 AstrBot 微信平台适配器。它在 Windows 上读取微信 4.x 本地库，把私聊和群聊送进 AstrBot；回复再通过 Windows UI Automation 发回微信。**不碰微信协议，不额外跑 OneBot Bridge，不需要 Electron 配置端。**

![设置页概览](docs/assets/settings-overview.png)

## 目录

- [能力矩阵](#能力矩阵)
- [必装 / 选装](#必装--选装)
- [5 分钟开始](#5-分钟开始)
- [配置地图](#配置地图)
- [语音链路](#语音链路)
- [全屏守门](#全屏守门)
- [和上游有什么不同](#和上游有什么不同)
- [常见问题](#常见问题)
- [项目结构](#项目结构)
- [数据与安全](#数据与安全)

## 它解决什么问题

- 你已经有 AstrBot，但微信还停留在“手动复制粘贴”的阶段。
- 你不想为了接微信再部署一套 OneBot、反向 WebSocket 或独立 Bridge 进程。
- 你需要的不只是收发文字，还包括图片、文件、语音、引用、拍一拍、撤回和全屏游戏时的延迟发送。
- 你要能看见“为什么没发出去”，而不是只有一个失败提示。

**它不解决的问题**：朋友圈、视频号、公众号、微信支付、红包、小程序、批量加好友。VchatGO 只做本机微信的消息进出，不模拟微信协议，也不提供营销群发能力。

## 能力矩阵

| 能力 | 状态 | 说明 |
|---|---|---|
| WCDB 直读入站 | 默认 | 轮询微信 4.x 本地库；支持私聊、群聊、@、引用、引用图、图片、视频、文件、语音转写、拍一拍、撤回 |
| WeFlow SSE 回退 | 选装 | WCDB 连续失败时切到本机 WeFlow 5031 推送；不装也能只用 WCDB |
| 文本发送 | 默认 | `single` 单窗无焦点后端，每会话独立窗口，窗口停屏外 |
| 图片 / 文件发送 | 默认 | 需要时短暂回退 legacy，使用剪贴板并在发送后还原 |
| 多发送后端 | 默认 | `single` / `postmsg` / `legacy`，按现场兼容性切换 |
| 语音气泡 | 选装 | 火山 TTS 合成 mp3，Soundpad APO 或 VB-Cable 播进麦克风 |
| 全屏守门 | 默认 | 全屏游戏时媒体/语音落盘暂存，退出全屏后按原顺序续发；可发 QQ 确认 |
| 观测与死信 | 默认 | trace 贯穿入站、媒体、出站；指标、死信和回放 CLI 可供外部看板读取 |
| 设置页 | 默认 | 8 个分区：概览、连接、会话、发送、语音、全屏守门、高级、日志 |
| 管理命令 | 默认 | `/wxgate list` / `send` / `drop` 管理全屏暂存队列 |

## 必装 / 选装

### 必装：缺一不可

| 组件 | 作用 | 缺失后的结果 |
|---|---|---|
| Windows 10 / 11 | UIA 和 WCDB helper 的运行环境 | 插件无法运行 |
| AstrBot `>=4.16,<5` | 宿主、事件总线和 Agent 运行时 | 插件不加载 |
| 微信 PC 4.x，机器人账号已登录 | 本地库和发送窗口 | 无消息可读，也无法发送 |
| `vendor/wcdb_api.dll`、`vendor/wcdb/` | WCDB 原生库 | 无法开库；仓库不随附，需从上游 AstrWeChat 发布包准备 |
| Python 3.12（系统已安装） | 启动时自动复制为 `vendor/AstrWeChat.exe`（WCDB DLL 只认这个进程名），无需手动准备 | 找不到 Python312 时无法生成 helper |
| `requirements.txt` 中的 Python 依赖 | `pywin32`、`uiautomation`、`Pillow` 等 | 插件导入或发送失败 |
| 至少一个 `sessions` 白名单会话 | 告诉插件要接哪些私聊/群 | 入站为空，设置页显示 0 个会话 |

### 选装：按需接入

| 组件 | 什么时候需要 | 不装会怎样 |
|---|---|---|
| WeFlow 5031 | 想要 SSE 回退或图片下载 | 只用 WCDB 也能跑；WCDB 故障时没有第二路 |
| Soundpad（Steam） | 想发语音，默认后端 | 语音气泡不可用；文字不受影响 |
| VB-Cable | Soundpad 不可用时的备选语音后端 | 语音气泡不可用；文字不受影响 |
| `sounddevice`（`pip install sounddevice`） | 用 Soundpad / VB-Cable 播放语音时的 Python 音频接口 | 语音气泡不可用；文字/图片/文件不受影响 |
| ffmpeg | 语音合成/转码 | 语音链路可能在转码阶段失败 |
| 火山 TTS 凭据 | 想把文字合成语音 | 只能发文字，或回落到 AstrBot 的 `volc-tts` provider |
| SenseVoice STT 端点 | 语音发送失败后想补发文字 | 失败就保持沉默，不会补文字 |
| NapCat / QQ 适配器 | 全屏暂存时想收 QQ 确认 | 暂存和自动续发仍然可用，只是没有 QQ 提示 |
| 外部看板 / `status_file` / `message_dir` | 想做外部状态监控和流水 | 插件照常收发，只是没有外部观测 |

> `vendor/` 里的运行资产不随仓库分发。公开或分发前必须重新审计上游 AGPL-3.0 和相关组件许可，并确认没有个人标识。

## 5 分钟开始

### 1. 安装插件

目录名必须是 `astrbot_plugin_vchatgo`：

```powershell
git clone https://github.com/IMFKGO/VchatGO.git `
  <AstrBot>\data\plugins\astrbot_plugin_vchatgo
```

### 2. 放运行资产

把上游 AstrWeChat 发布包中的以下文件放进插件目录：

```text
vendor/
  AstrWeChat.exe
  wcdb_api.dll
  wcdb/
```

### 3. 装 Python 依赖

```powershell
python -m pip install -r requirements.txt
```

### 4. 在设置页填最小配置

重启 AstrBot，打开 VchatGO 设置页，按顺序填：

1. **连接**：`db_root`、`my_wxid`、`bot_wxid`。先用 `source_mode=wcdb`，确认能开库。
2. **会话**：点“从库里拉取会话”，勾选主人私聊和一个测试群。
3. **发送**：保持 `send_backend=single`，先发一条测试文本。
4. **语音 / 全屏守门 / 高级**：先不填，等文字链路稳定后再逐项打开。

### 5. 验证顺序

先私聊文本 → 再群聊文本 → 再图片 → 最后语音。不要一上来就开群发或语音；出问题时会分不清是入站、出站还是语音链路。

## 配置地图

| 页面 | 主要配置 | 首次必填 |
|---|---|---|
| 概览 | 状态、收发计数、功能开关摘要、诊断 JSON | — |
| 连接 | `source_mode`、`poll_sec`、`poll_sec_max`、`db_root`、`my_wxid`、`bot_wxid`、WeFlow | 是 |
| 会话 | `sessions`、`bot_nicknames`、`owner_names` | 是 |
| 发送 | `send_backend`、媒体回退、屏外看门狗、附件目录、测试发送 | 是 |
| 语音 | `voice_enabled`、`voice_backend`、`voice_marker`、TTS、Soundpad、VB-Cable、STT | 否 |
| 全屏守门 | `fullscreen_defer_enabled`、最长暂存、QQ 确认、游戏识别 | 否 |
| 高级 | 图片等待、头像刷新、断线补投、状态/流水文件、详细日志 | 否 |
| 日志 | 最近 500 行 `[wcdb]` / `[adapter]` / `[weflow]` / `[status]` 日志 | — |

完整字段和默认值见 `_conf_schema.json`；设置页保存后会热应用，不需要重启 AstrBot。

## 语音链路

语音不是“打开就能用”，它由四段组成：

1. AstrBot 回复里出现语音段，或文本命中 `voice_marker`（默认 `[[voice]]`）。
2. VchatGO 调火山 TTS，把文字合成 mp3。
3. Soundpad 或 VB-Cable 把 mp3 播进微信正在使用的麦克风。
4. 微信 Record 组件把这段录音作为语音气泡发出。

默认 `voice_enabled=false`。第一次配置建议：

1. 在 **语音** 页打开总开关。
2. 选 `soundpad`，填 `soundpad_exe`、`soundpad_voice_file`、`soundpad_title`。
3. 填火山 TTS 的 `voice_tts_appid`、`voice_tts_token`、`voice_tts_voice`、`voice_tts_resource`。
4. 先发一条测试语音；失败时看 **日志** 里的 `[adapter]` 和 `[UIA]` 行。

![语音设置](docs/assets/settings-voice.png)

已知边界：微信语音气泡依赖微信窗口在前台，发送期间不要抢焦点；失败会按 `voice_stt_url` 降级为文字（如果配置了 SenseVoice）。

## 全屏守门

前台是全屏游戏时，媒体和语音不硬发，整条消息落盘暂存；退出全屏后按原顺序续发。默认覆盖 CS2 的 `SDL_app` 无边框全屏，也支持按进程名识别窗口化游戏。

```text
/wxgate list          查看暂存队列
/wxgate send <ID|all> 确认并立即发送
/wxgate drop <ID|all> 取消暂存
```

QQ 确认是选装：不装 NapCat 也能暂存和自动续发，只是收不到确认提示。

## 和上游有什么不同

上游 AstrWeChat 是 Electron 桌面程序 + 独立 Python Bridge + OneBot v11 反向 WebSocket。VchatGO 保留本地数据读取、SSE 推送和 UIA 发送能力，但改成 AstrBot 原生插件：

- 直接注册 `weixin_vchatgo`，通过 `commit_event` 进入 AstrBot 事件总线，不再额外跑 OneBot Bridge。
- 入站以 WCDB 直读为主源，WeFlow SSE 为回退。
- 出站提供 `single`、`postmsg`、`legacy` 三种后端。
- 补了 trace、死信、指标、回放 CLI 和离线 golden case。
- 补了 Soundpad APO、VB-Cable 语音后端和 8 分区设置页。

没有搬过来的部分：Electron 配置界面、OneBot Bridge 进程、安装器和上游自带的回复策略层。

## 常见问题

### WCDB helper 不加载

确认 `vendor/AstrWeChat.exe` 没有被改名，`wcdb_api.dll` 和 `vendor/wcdb/` 完整存在。`wcdb_api.dll` 会校验宿主映像名，直接用普通 `python.exe` 跑 helper 会失败。

### 入站没有消息

检查 `source_mode`、`db_root`、`my_wxid`、`sessions` 和微信登录状态。日志里只有 `lifecycle.plugin_loaded` 不代表采集坏了，先发一条测试消息看是否有新的入站。

### 发送失败

看 `state/wechat-send-failures.json` 的 `errorCode`、`stage`、`trace` 和 `detail`；也可以用设置页 **日志** 里的 `[UIA]` 行定位。先确认微信客户端在运行、机器人窗口存在、会话 wxid 正确。

### 图片只出占位

检查 `image_wait_sec`、媒体缓存权限和 WCDB helper 版本；引用图还需要 `packed_info_data` 能回查到真实 md5。`image_wait_sec=0` 表示跟随内部默认 60 秒。

### 语音没发出来

按顺序检查：`voice_enabled` 是否为 true → TTS 是否配置 → mp3 是否生成 → Soundpad/VB-Cable 是否播放 → 微信窗口是否在前台。TTS 报 `403 resource not granted` 时，通常是 appid 与 `voice_tts_resource` 不匹配；当前可用组合是 `seed-icl-2.0` 配对应复刻音色。

### 全屏时消息没发

先看 `/wxgate list` 是否有暂存；没有的话检查 `fullscreen_defer_enabled` 和游戏类名/进程名是否命中。退出全屏后会自动续发。

## 项目结构

```text
main.py                    插件生命周期、/wxgate 和 AstrBot 入口
metadata.yaml              插件元数据
_conf_schema.json          配置 schema 与默认值
vchatgo/                   实现包
  adapter.py               AstrBot 平台适配器
  source_wcdb.py           WCDB 入站主源
  source_wcdb_helper.py    WCDB helper
  source_weflow.py         WeFlow SSE 回退源
  sender/                  single / postmsg / legacy 发送后端
  obs.py / debug_replay.py trace、死信、指标与回放
  voice_tts.py / voice_device.py 语音合成与设备借用
pages/settings/            8 分区设置页
docs/assets/               设置页截图
tests/                     golden case
vendor/                    运行资产与兼容层（部分不随仓库分发）
NOTICE.md                  上游署名与修改声明
```

## 数据与安全

- 不提交 `data/`、`state/`、`cmd_config.json`、媒体缓存、头像缓存和日志。
- 微信数据库、登录态和密钥只留在运行机器上。
- `vendor/AstrWeChat.exe`、`wcdb_api.dll`、`vendor/wcdb/` 不随仓库分发，公开或分发前必须重新审计许可证和个人标识。
- 微信个人号自动化可能违反平台条款，存在账号受限风险；不要在没有备份的情况下做批量发送测试。

## 版本

| 版本 | 文件 | 使用方式 |
|---|---|---|
| 0.1.4 | 本仓库源码 | 克隆到 AstrBot 的 `data/plugins`，按“必装 / 选装”准备运行资产 |

### v0.1.4 发布公告（2026-12-06）

这次更新围绕一件事：**让微信侧「收到的东西拿得到、发出去的东西送得准」**。
如果你只用文字聊天，多数改动在后台；如果你收发文件、语音、图片，或者往多个会话发消息，请重点看下面标 ⚠️ 的两条。

**你会直接注意到的**

- **文件消息不再只显示一个文件名。** 以前群里有人发文件，进到 AstrBot 里基本只有「[文件] xxx」这串字，文件内容拿不到。现在会按微信的 `msg/file/月份/` 目录回扫到本地文件，真正挂上文件组件、把路径写进正文——鱼能看到、也能引用它。
- **文字 + 文件一起发不会再丢一半。** 以前一条消息里既有文字又有文件，两半会被同一个消息 ID 误判成重复，只剩一份。现在按内容区分。
- **找联系人不用再「翻不到就说没有」。** 会话列表滚动从 13 步加到 41 步，还加了「连续 3 步没新行就停」的刹车。以前第 17 步才出现的联系人会被判「列表里没有」，现在能翻到。
- **机器人列表图标统一了。** 现在和 napcat-dsh 用同一个 OneBot 图标，插件管理列表里不再混着两种样子。

**⚠️ 需要你知道的行为变化**

- **语音发送失败，不会再拿本地转写的文字补发。** 以前发语音失败会退化成一段 STT 转写文本发出去——转写经常是错的，等于把乱码当正常回复。现在直接抛 `WC_VOICE_SEND_FAIL`，把原文交回上层决定怎么补。**如果你依赖那条「转写兜底」，升级后要改用上层补原文的流程。**
- **主人号发图失败时会短暂动一下鼠标。** PostMessage 贴不进输入框时，若屏幕没在打游戏/全屏，会真实点一下输入框解除 Windows 前台锁，点完还原光标、窗口位置和层级。**游戏或全屏时绝对不会点。**

**修好的小毛病**

- 原生炸弹表情返回的是「已发出」这种执行状态，不再带「单发彩蛋」等词——配合桥侧硬闸，模型不会再把「彩蛋触发，不配字」这类机制说明当正文发给你。
- 首轮发送就失败（比如打不开会话）会立刻给你一条 QQ 提示，不再闷头重试到第三次才说。

**升级方式**：克隆本仓库源码到 `data/plugins/astrbot_plugin_vchatgo`，按「必装 / 选装」准备运行资产；不需要迁移配置，`metadata.yaml` 仍是 `0.1.4`。

> 逐条实现细节见 [`CHANGELOG.md`](CHANGELOG.md) 的 0.1.4 段；那部分是给改代码的人看的。

## 维护者与鸣谢

维护者：[@IMFKGO](https://github.com/IMFKGO)。

感谢以下项目提供的技术支持：

- [CMKH1337/Astrwechat](https://github.com/CMKH1337/Astrwechat)：本项目上游，本地微信消息连接器、OneBot v11 Bridge 和 Windows UIA 发送思路。
- [hicccc77/WeFlow](https://github.com/hicccc77/WeFlow)：微信本地数据读取、WCDB 及相关桌面能力。
- [alingalingling/Akasha-WeChat](https://github.com/alingalingling/Akasha-WeChat)：微信机器人接入、OneBot v11、反向 WebSocket 和发送实现思路。
- [AstrBot](https://github.com/AstrBotDevs/AstrBot)：平台、事件总线和 Agent 运行时。

## 许可证与署名

上游 [AstrWeChat](https://github.com/CMKH1337/Astrwechat) 以 **GNU Affero General Public License v3.0（AGPL-3.0）** 发布。本项目作为二次开发，同样按 AGPL-3.0 发布；完整许可证见 [`LICENSE`](LICENSE)，上游署名、修改日期和改动摘要见 [`NOTICE.md`](NOTICE.md)。

- 上游版权归 CMKH1337 及 AstrWeChat 贡献者所有。
- 本版修改由 IMFKGO 从 2026-12-03 起实施。
- 分发本插件，或把它作为网络服务的一部分提供给他人使用时，需要按 AGPL-3.0 提供对应源码、保留署名，并说明修改过哪些部分。
- `vendor/` 中不随仓库分发的运行资产遵循各自许可证。

> AGPL-3.0 的义务不会因为仓库暂时私有而消失。对外提供网络服务前，请先确认源码提供方式和上游署名要求。
