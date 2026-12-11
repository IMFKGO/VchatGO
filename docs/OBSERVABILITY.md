# 微信平台观测层

该适配器在不改发送骨架、不减自动化的前提下，补了一层可定位、可回放、可告警的观测：

```text
source.inbound_raw -> media.image_* -> abm.built -> adapter.inbound
   -> adapter.send_begin -> sender.text/media_result -> outbox.deliver_done
```

所有阶段共享一个 `trace_id`，格式为 `wx-<server_id/local_id>`。失败写死信，不再只有一句 `False`。

## 文件位置

- `data/observability/events.jsonl`：结构化事件，8 MB × 5 份滚动。
- `data/observability/dead-letter.jsonl`：不可恢复或重试失败的 DLQ。
- `data/observability/metrics.json`：5 秒刷盘的计数器，供看板或巡检读取。
- `state/wechat-status.json` 的 `obs` 字段：插件心跳里带一份快照。
- 看板微信卡：收、发和死信数，悬停显示 `lastStage`、`lastTrace`、`errorCode`。

## 事件字段

公共字段：`ts`、`stage`、`action`、`trace`、`level`。

关键阶段：

| stage.action | 含义 | 关键字段 |
|---|---|---|
| `source.inbound_raw` | helper 吐出的原始入站 | `session`、`sender`、`ltype`、`quote_type`、`quote_image_svrid`、`text` |
| `media.image_queue` | 图片或引用图进入流水线 | `queueDepth`、`reason` |
| `media.quote_image_*` | 引用图按 svrid 回查 packed md5、扫盘、解密 | `svrid`、`xml_md5`、`packed_md5`、`file`、`lowRes` |
| `abm.built` | 消息链构造完成 | `components`、`text`、`quote_type`、`image_count` |
| `adapter.inbound` | 进入 AstrBot 事件流 | `components`、`text`、`backfill` |
| `adapter.send_begin` | 出站解析完成 | `images`、`files`、`voices`、`components` |
| `sender.*_result` | 单段真实发送结果 | `ok`、`file`、`text` |
| `outbox.deliver_*` | 全屏暂存续发 | `outbox_id`、`parts` |

失败字段：`code`、`detail`、`retryable`、`error_type`、`session`、`target`、`outbox_id`。

## 查一条消息

```powershell
# 生产事件和死信按 trace 回放
<AstrBot>\data\plugins\astrbot_plugin_vchatgo\vendor\AstrWeChat.exe `
  <AstrBot>\data\plugins\astrbot_plugin_vchatgo\vchatgo\debug_replay.py `
  --trace wx-1000000000000000000 --limit 200

# 最近死信
... vchatgo\debug_replay.py --dead 20
```

需要完整 AstrBot site-packages 和 win32 子目录在 `PYTHONPATH`，与 `AstrWeChat.exe` 宿主一致，否则 WCDB helper 的库加载会失败。

## 回放一条 helper item

```powershell
... vchatgo\debug_replay.py --item-file <tmp>\item.json
```

只调用 `WcdbSource._build_abm`，打印 `components`、`text`、`image`，不发送微信。用于复现引用图没进 Image、图片没落盘、普通文本被误包成图片。

## Golden case

```powershell
... vendor\AstrWeChat.exe `
  <AstrBot>\data\plugins\astrbot_plugin_vchatgo\tests\run_golden.py
```

覆盖：

1. 引用图片：`[Image, Plain]`
2. 普通文本：`[Plain]`
3. 直接图片：`[Image]`

离线测试写入 `tests/_tmp`，不会污染生产证据链。

## 主动告警

发送失败由 adapter 写入 `state/wechat-send-failures.json`，外部消费者可转成 critical 告警，优先走私聊：

```text
微信鱼图片发送失败
错误代码=WC_IMAGE_SEND_FAIL；目标=123456789@chatroom；连续失败=2 次；
阶段=sender；trace=wx-1000000000000000000；异常=RuntimeError；可重试=是；
文件=example.jpg
日志=<DSH>/ops/logs/astrbot.log；RuntimeError: 输入框未聚焦
```

- 旧记录缺少 `trace`、`stage`、`errorType` 时，消费者可显示 `trace=- / 未捕获类型`。
- `retryable=true` 只表示下一轮还可能成功，不代表已经自动重试。
- 成功发送同一个 `kind + 目标` 后，adapter 自动清除该条状态，告警下一轮消失。

## 已知边界

- 没有真实新消息时，`events.jsonl` 只有 `lifecycle.plugin_loaded`，这不等于采集坏了。
- `QUOTE_IMAGE_NOT_FOUND` 会进 DLQ，`retryable=true`；微信一直不落盘时可能重复出现。
- 事件正文默认截断 160 字符，不写密钥和数据库路径。
- 发送失败 critical 可主动私聊；消息停更、心跳异常这类仍只留看板或文件。
