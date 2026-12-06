# pact-relay：内网中继

Pact 目前只是一份规范加一个校验器，**没有把消息真正送到对方手里**。这个目录补上这一层：
让不同人的 Agent 在内网里实时互发 Pact 消息，不需要谁暴露公网地址。

设计取向是**Agent 主动连出**。中继跑在内网某台机器上，每个 Agent 用一枚令牌连上去，
收件方不在线就排队，连上再补发。这样运维只需要开一个端口，不用给每个 Agent 做反向代理。

## 快速开始

在仓库根目录执行（Python 3.10+）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e "validator[test]" -e "relay[test]"

# 1. 起中继（内网机器，监听 0.0.0.0 才能被别的机器连到）
pact-relay --db relay.db serve --host 0.0.0.0 --port 8787

# 2. 给两个 Agent 各签一枚令牌（明文只出现这一次）
pact-relay --db relay.db admin issue-token --principal feishu:ou_alice --agent bot:alice-backend
pact-relay --db relay.db admin issue-token --principal feishu:ou_bob   --agent bot:bob-qa

# 3. 登记会话、授权书、信任基线
pact-relay --db relay.db register session --file examples/qa-session/session.json
pact-relay --db relay.db register mandate --file examples/qa-session/mandate-alice-backend.json
pact-relay --db relay.db register mandate --file examples/qa-session/mandate-bob-qa.json
pact-relay --db relay.db register trust   --file examples/qa-session/trust.json

# 4. 一方收，一方发
pact-relay --db relay.db pull   --url ws://127.0.0.1:8787 --token "$ALICE_TOKEN" --wait 0.5
pact-relay --db relay.db send   --url ws://127.0.0.1:8787 --token "$BOB_TOKEN" --file m01.json
```

`send` 打印中继返回的 ack，包含是否通过、有效自主度和实际投给了谁。
收消息有两个命令：`pull` 拉一轮就退出，适合"被唤醒一次干一轮"的 agent；`listen` 常驻，
每收到一条就输出一行 JSON。两者都自动回 ack（`--no-ack` 只打印不确认，用来观察补发）。

## 客户端命令

| 命令 | 用途 |
|---|---|
| `send --file <信封.json>` | 发一条或一批，打印 ack；有一条被拒就退出码 1 |
| `pull [--wait 0.5]` | 拉一轮未读就退出，输出 `{"count":N,"messages":[...]}` |
| `listen` | 常驻收，断线自动重连，逐行输出 JSON |
| `trust` | 看信任记录 |

以 `#` 开头的行是给人看的状态（连接身份、待补发条数），走 stderr，不混进 stdout 的 JSON。
连不上中继或令牌无效时直接给一行错误并退出，不甩栈——agent 每轮都调它，栈太吵。

## 运维命令

| 命令 | 用途 |
|---|---|
| `admin issue-token --principal --agent` | 签发令牌，明文只出现一次 |
| `admin list-tokens` | 看已签发的令牌，只显示哈希前缀 |
| `admin revoke-token --token` | 吊销一枚令牌 |
| `admin trust-set --principal --peer --class --level` | 主人确认后调整信任等级 |
| `admin escalations [--state open\|expired\|decided]` | 看待决、已过期、已裁决的升级 |
| `register card\|mandate\|session\|trust --file` | 登记名片、授权书、会话、信任基线 |
| `export --session --out` | 按 SPEC 10.2 导出会话目录 |

## A2A 入口（内部接口）

除了 WebSocket，中继还有一个 A2A 入口：用标准 A2A 的消息与任务语义对外提供**同一套**校验与路由。
传输、JSON-RPC、Agent Card、任务状态全部由官方 `a2a-sdk` 提供，我们只加三块：取信封、身份、判定回执。

```bash
pip install -e "relay[a2a]"
pact-relay --db relay.db a2a --host 127.0.0.1 --port 8788 --public-url http://10.0.0.5:8788

curl http://127.0.0.1:8788/.well-known/agent-card.json   # Agent Card，带 x-pact 扩展
```

调用时把 Pact 信封放进 DataPart，`media_type` 用 `application/vnd.pact.message+json`，
身份用 `X-Pact-Token` 头（与 WebSocket 入口是同一批令牌）：

```json
{
  "jsonrpc": "2.0", "id": "1", "method": "SendMessage",
  "params": {"message": {
    "messageId": "a1", "role": "ROLE_USER",
    "parts": [{"data": { "pact": "0", "id": "m01", "...": "..." },
               "mediaType": "application/vnd.pact.message+json"}]
  }}
}
```

需要带 `A2A-Version: 1.0` 头（v1.0 的方法名是 `SendMessage`，不是 v0.3 的 `message/send`）。
回执是一个 Task：`TASK_STATE_COMPLETED` 表示通过、`TASK_STATE_REJECTED` 表示拒收，
拒收原因和有效自主度放在 `application/vnd.pact.verdict+json` 的 DataPart 里。

**定位**：这是内部 agent 接中继的一种方式，不是对外互操作面。v0 只做非流式 `SendMessage`，
不支持 streaming、push notification 和跨版本兼容——那些是跟外部对接时才需要的东西。

## 连接协议

一条 WebSocket 长连接，逐行 JSON。

| 方向 | 消息 | 说明 |
|---|---|---|
| 客户端 → 中继 | `{"op":"hello","token":"..."}` | 认证，绑定 Agent 与主人 |
| 客户端 → 中继 | `{"op":"send","message":{...}}` | 发一条 Pact 消息 |
| 客户端 → 中继 | `{"op":"ack","id":"<消息 id>"}` | 收件方确认收到 |
| 客户端 → 中继 | `{"op":"pull"}` | 主动要一次离线补发 |
| 中继 → 客户端 | `{"op":"hello_ok","principal":..,"agent":..,"pending":N}` | 认证结果与待补发条数 |
| 中继 → 客户端 | `{"op":"message","message":{...}}` | 推来的消息 |
| 中继 → 客户端 | `{"op":"ack","id":..,"accepted":bool,"reasons":[..],"delivered_to":[..]}` | 发送结果 |
| 中继 → 客户端 | `{"op":"ack_ok","id":..}` | 确认已被记录，可能带 `trust_suggestion` |
| 中继 → 客户端 | `{"op":"error","reason":"..."}` | 协议层错误 |

`message` 字段就是 SPEC 第 3.5 节的消息信封，中继不新增字段，也不改写正文。

## 中继做什么

**认证与身份。** 令牌由中继签发，库里只有 SHA-256 哈希。令牌绑定 Agent ID 与主人 ID，
也有只绑主人的纯主人令牌。消息的 `from` 与 `on_behalf_of` 必须与令牌一致，否则按
「身份冒充」拒收、不转发——这条在 schema 校验之前就判，冒充者拿不到任何规则细节。

**校验。** 直接复用 `pact_validate.Checker`，没有另写一套规则：每收到一条，就把该会话已存档的
消息加上这一条交给 Checker，取最后一条结论。中继自己只多做三件协议外的事：收发双方必须是会话
参与者、会话已关闭时不再收新消息、同一消息 id 不能重复投递。

**投递。** 通过的消息按 `to` 推给在线连接；不在线的排队，连上后按序补发。**收件方 ack 才算送达**，
没 ack 的下次连接还会补发——所以同一条消息被推两次是正常的，收件方按 `id` 去重即可。

**存档。** 所有消息都进 SQLite，包括被拒的（带拒收原因）。`export` 按 SPEC 10.2 的目录结构导出：
`session.json`、`mandate-*.json`、`log/0001-<from>-<type>.json`、`contracts/`、`cleanup.json`、`trust.json`，
另外多一个 `rejected.json` 记录被拦下的消息。

**升级与通知。** `escalate` 通过时登记为待决，并推 webhook（通用 JSON 或飞书自定义机器人，支持加签）。
通知失败只记日志，不影响消息投递。`decide` 带 `in_reply_to` 时把对应待决关掉；到了 `deadline` 仍未裁决，
中继把待决标成 `expired` 并再催一次。

**会话状态。** 中继每 10 秒扫一次：`running` 的会话过了 `expires_at` 就推到 `closing`，并通知主人还有哪些
临时改动没清理；此后动作类消息一律拒收，**只放行回滚**（`params.cleanup_id` 指向未完成的 cleanup、动作名等于
它的 `undo`）。回滚通过时中继把该条 cleanup 标成完成；全部清完会话自动进 `closed`，并给主人推一份汇总：
消息数、按类型分布、已清理/未清理的改动、未决升级、证据标签。

**信任。** 收件方 ack 时按「我方主人、对端主人、消息类别」累加计数，连续原样放行到 20 次就给出升级建议，
但**只建议不自动升**——升级要主人确认后执行 `admin trust-set`。中继初始没有信任记录时按 SPEC 第 8 节的
保守默认 L1，所以新中继上 L2/L3 的消息会被拦，这是有意的：信任要靠历史挣。

## 与 SPEC 的对应

- 第 10.4 节：中继的连接、认证、登记、校验位置、路由与补发、通知、存档、信任。
- 第 10.2 节：导出目录结构（v0 用 `.json` 代替 `.yaml`，见下）。
- 第 5 节：有效自主度由中继计算，`ack.effective` 返回实际生效的等级。

## 已知限制

- **明文 `ws://`**。令牌在连接上明文传输，只适合可信内网，或者前面挂一层 TLS 反向代理（`wss://`）。
- **单进程、单 SQLite 文件**，没有高可用。每条消息都会重新校验会话历史，复杂度随会话长度线性增长。
- **导出用 `.json` 而非 `.yaml`**。SPEC 10.2 写的是 yaml，v0 为了不加 YAML 依赖先用 json，
  字段与层级一一对应。
- **超时后只通知、不代劳**。中继把会话推到 `closing` 并告诉主人还有哪些没清理，但回滚动作要 owner 的
  Agent 自己发；中继不会替谁执行 `undo`。
- **催办只发一次**。升级过期时推一次通知就标成 `expired`，不反复催，也没有退避重试。
- **扫描是轮询**。每 10 秒扫一次会话与升级的时间状态，不是精确的定时器，最晚可能延迟 10 秒。
- **A2A 入口只做非流式**。任务存在内存里，进程重启即丢；不支持 streaming 与 push notification。
- **不校验外部系统**。中继只校验协议层，不碰飞书、SLS 等外部系统的鉴权。
- **信任的「原样放行」只能看到中继自己的事件**。主人在别处改了草稿又发一遍，中继看不出来。

## 测试

```bash
pytest relay/tests -q          # 中继 25 项：认证、冒充、离线补发、ack、拒收不转发、TTL、导出、CLI 拉取
pytest validator/tests -q      # 校验器 43 项：原有 38 项 + 超时后回滚豁免 5 项
```

中继的测试会起真实 WebSocket 服务，用两个客户端跑 `examples/qa-session` 的消息，
不是打桩。
