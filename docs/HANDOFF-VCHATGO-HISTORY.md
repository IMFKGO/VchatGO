# 交接：给 wcdb helper 加 `history` 命令

状态：待实现。本文只描述 vchatgo 侧（`vchatgo/source_wcdb_helper.py`）的改动，
不改 DLL、不改 AstrBot 主程序、不碰其它插件。

## 为什么要它

助手（AstrBot 里的鱼）现在只能看见「新进来的」消息。一旦会话里连发几条、
或者需要回头确认「刚才那句原话是什么」「上一条是谁发的」，它没有任何入口——
只能靠宿主上下文里残留的文本猜。`history` 给它一个按会话拉取最近 N 条的只读通道。

## 现有协议（不要重新设计）

helper 是插件用改名的 python 拉起的子进程，走行分隔 JSON：

```
宿主 → helper (stdin)   每行一个 JSON 命令
helper → 宿主 (stdout)  每行一个 JSON 事件
```

目前**只有一条命令**：

```json
{"cmd":"sessions"}
```

对应的回包：

```json
{"type":"sessions","items":[{"username":"...","nickname":"...","last":1797167594}],"rc":0}
```

其它既有回包类型（别动）：`status` / `messages` / `sessions` / `contacts` /
`media` / `recall` / `pollerr`。

特殊行：`stop`（裸字符串，非 JSON）表示退出。

## 要加的东西

### 1. 请求

```json
{"cmd":"history","session":"123456789@chatroom","limit":30,"req_id":"h-1797167594-1"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `cmd` | 是 | 固定 `"history"` |
| `session` | 是 | 会话 username（私聊 wxid / 群 `@chatroom`） |
| `limit` | 否 | 条数，默认 30，**上限 200**，超出按 200 处理 |
| `req_id` | 是 | 宿主生成的唯一串，原样回带 |

### 2. 响应

```json
{"type":"history","req_id":"h-1797167594-1","session":"123456789@chatroom",
 "items":[{"server_id":"...","local_id":1144,"sender":"wxid_xxx","ts":1797167594,
           "ltype":"1","content":"原话","kind":"text"}],"rc":0}
```

字段直接对应 `wcdb_get_messages` 返回的行（**已核实，不要改名**）：
`server_id` / `local_id` / `create_time` → `ts` / `sender_username` → `sender` /
`local_type` → `ltype`（字符串化）/ `message_content` → `content`（已提取）。

- `items` 按 `ts` **升序**（旧→新），方便直接读成对话。
- `kind` 取值：`text` / `image` / `voice` / `video` / `file` / `quote` / `system` / `other`，
  由 `ltype` 映射（1=text、3=image、34=voice、43=video、49=quote/链接/文件）。
- `content` 对非文本给简短占位（`[图片]` / `[语音 4s]` / `[视频 13s]` / `[文件 名字]`），
  不要把整段 XML 丢出来。`message_content` 可能是 zstd 压缩的十六进制串，
  复用已有的 `decompress_appmsg()` 还原后再提取。
- 失败时 `rc != 0`，`items` 为 `[]`，可带 `error` 字符串说明。

### 3. 为什么要 `req_id`

helper 的 stdout 是**所有事件共用一条流**（轮询消息、media、recall 都在上面），
而且 `watch_stdin` 是独立线程、命令在 `cmds` 队列里可能延迟处理。
没有 `req_id` 时，宿主只能靠「等下一条 type==history」来配对——一旦同时有两条
history 在飞，或者中间插进一条别的事件，就会串包。

宿主侧必须校验 `req_id` 与等待中的一致，不一致就丢弃并记一次
`obs.failure("helper", "HISTORY_REQ_MISMATCH", ...)`。

## 实现位置（只有一处）

`vchatgo/source_wcdb_helper.py`：

1. 在 `list_sessions()` 旁边加 `read_history(session, limit, req_id)`，
   复用已有的 `lib.wcdb_get_messages(handle, session_bytes, limit, 0, &out)`
   ——**签名已经存在**，不需要新增 DLL 导出，也不需要改 `argtypes`。
2. 在 `while not cmds.empty():` 那条分发链里加一个分支：

```python
elif isinstance(cmd, dict) and cmd.get("cmd") == "history":
    read_history(str(cmd.get("session") or ""),
                 int(cmd.get("limit") or 30),
                 str(cmd.get("req_id") or ""))
```

3. 文件头的协议注释同步加一行命令说明（现在写的是「只有一个命令」，会过期）。

## 验收标准（7 条，逐条给证据）

1. `{"cmd":"history","session":"<私聊>","limit":10,"req_id":"t1"}` 返回
   `type=history`、`req_id=t1`、`items` 长度 ≤ 10 且按 ts 升序。
2. 群会话（`@chatroom`）同样能取到，`sender` 是成员 wxid 而非群 id。
3. `limit=999` 时实际返回 ≤ 200，且不报错。
4. `session` 不存在时返回 `rc == 0`、`items == []`（**已实测：DLL 把不存在的表
   当空结果，不报错**），进程不退出。调用方按「空列表」处理即可，不要依赖错误码
   判断会话是否存在——要判存在性用 `sessions` 命令。
5. 连续两条 history（`req_id` 不同）都能各自配对正确，不串包。
6. 命令处理期间轮询照常工作：`history` 之后仍能收到新的 `messages` 事件。
7. 缺 `req_id` 时返回 `rc != 0` 并提示缺字段，不静默当成功。

## 禁改（5 条）

1. **不要动 `wcdb_get_messages` 的调用参数顺序**——`(handle, session, limit, offset, &out)`
   是 DLL 定死的，offset 现在恒传 0。
2. **不要改 stdout 的写协议**：仍然是一行一个 JSON、`ensure_ascii=False`、写完 flush。
   往 stdout 打调试文本会污染整条流。
3. **不要碰 `seen` / `baseline` / `mirror` / `recalled` 这几个轮询状态**。
   history 是只读查询，一旦写进这些集合，会把正常轮询的去重逻辑打乱——
   典型症状是「查过一次历史后，新消息不推了」。
4. **不要在这里做解密/落盘**：`content` 里非文本只给占位。图片/视频的解密与
   抽帧是宿主 `source_wcdb.py` 的事，helper 只管把消息行原样读出来。
5. **不要改 `stop` 语义**，也不要在 history 分支里 `return` 掉主循环。

## 宿主侧配套（已实现）

`vchatgo/source_wcdb.py`：

- `_history_fut` / `_history_req_id` / `_history_lock`，仿照 `_sessions_fut`；
- `_read_loop` 里 `elif kind == "history":` 分支，**校验 req_id**，不匹配则丢弃并记
  `obs.failure("helper", "HISTORY_REQ_MISMATCH", ...)`；
- 对外 `async def fetch_history(session, limit=30, timeout=8.0) -> list[dict]`，
  失败抛 `SourceUnavailable`。

实测（真 helper + 真库，2026-12-13）：

| 项 | 结果 |
|---|---|
| 正常返回 8 条 | 0.44s，ts 升序，req_id 用完即清 |
| `limit=999` | 返回 200 条 |
| 空 session | `[]`，不报错 |
| 不存在的 session | `rc=0` + `[]`（DLL 行为，非错误） |
| 并发两条（3 条 / 6 条） | 各自配对正确，不串包 |
| history 后轮询 | helper 存活，读循环未受影响 |

## 怎么自测（不依赖 AstrBot 跑起来）

```bash
# 直接喂命令给 helper，看回包
echo '{"cmd":"history","session":"<wxid>","limit":5,"req_id":"t1"}' | \
  <改名的 python> vchatgo/source_wcdb_helper.py
```

前置：环境变量里的密钥与账号由插件正常注入时才有意义；离线只验证
「命令能被识别、回包结构对、进程不崩」这三件事。
