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
pact-relay --db relay.db listen --url ws://127.0.0.1:8787 --token "$ALICE_TOKEN"
pact-relay --db relay.db send   --url ws://127.0.0.1:8787 --token "$BOB_TOKEN" --file m01.json
```

`send` 打印中继返回的 ack，包含是否通过、有效自主度和实际投给了谁；`listen` 每收到一条就输出一行 JSON，
并自动回 ack（`--no-ack` 可以只打印不确认，用来观察补发）。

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
通知失败只记日志，不影响消息投递。`decide` 带 `in_reply_to` 时把对应待决关掉。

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
- **不做到期自动处理**。升级的 `deadline` 只校验存在，到点不会自动关闭；会话超时也只拦新消息，
  不会主动催 owner 回滚。
- **不校验外部系统**。中继只校验协议层，不碰飞书、SLS 等外部系统的鉴权。
- **信任的「原样放行」只能看到中继自己的事件**。主人在别处改了草稿又发一遍，中继看不出来。

## 测试

```bash
pytest relay/tests -q          # 中继：认证、冒充、离线补发、ack、拒收不转发、导出
pytest validator/tests -q      # 校验器原有 38 项，保持通过
```

中继的测试会起真实 WebSocket 服务，用两个客户端跑 `examples/qa-session` 的消息，
不是打桩。
