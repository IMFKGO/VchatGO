# Changelog

面向使用者的版本变更。内部调试记录、测试编号与部署环境信息不属于本文件范围。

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
