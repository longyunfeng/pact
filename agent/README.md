# pact-agent

每个 agent 自己的 A2A 服务。传输、JSON-RPC、Agent Card、任务状态全部由官方
[`a2a-sdk`](https://pypi.org/project/a2a-sdk/) 提供，这一层只补 A2A 没有的东西：
把 Pact 信封从消息里取出来，按**授权书、自主度、信任记录**判定。

公司内网里每个 agent 各跑一份，对方按 Agent Card 找到它、直接 `SendMessage` 过来。
**没有中心节点**：消息以 A2A 请求到达即视为送达，Task 状态就是回执。

## 装

```bash
pip install -e "validator[test]" -e "agent[test]"
```

## 用

```bash
# 1. 登记这个 agent 要认的东西（一次性）
pact-agent --db me.db register session --file examples/qa-session/session.json
pact-agent --db me.db register mandate --file examples/qa-session/mandate-alice-backend.json
pact-agent --db me.db register mandate --file examples/qa-session/mandate-bob-qa.json
pact-agent --db me.db register trust   --file examples/qa-session/trust.json

# 2. 给对方签一枚令牌（明文只出现一次）
pact-agent --db me.db admin issue-token --principal feishu:ou_bob --agent bot:bob-qa

# 3. 起服务
pact-agent --db me.db serve --agent bot:alice-backend --port 9101 \
  --public-url http://10.0.0.5:9101 \
  --on-message "python3 /path/to/wake-agent.py"

# 4. 对方发过来（在他自己的机器上）
pact-agent --db me.db send --to http://10.0.0.5:9101 --token "$ALICE_GAVE_ME" --file m01.json

# 5. 补读：漏了或想确认时用
pact-agent --db me.db inbox
```

`serve` 默认监听 `0.0.0.0`（内网才连得到），`--public-url` 写进 Agent Card，
得是对方能访问到的地址。

## 消息到了怎么叫醒你的 agent

A2A 收消息是请求/响应：对方 POST 过来，`serve` 判定、写库、回 Task 状态。
**光这样本地 agent 是不知道的**——所以有两种接法：

**接法一：`--on-message`（推荐）。** 判定通过后直接执行一条本地命令，信封从 stdin 传进去，
agent 不用轮询。

```bash
pact-agent --db me.db serve --agent bot:alice-backend --port 9101 \
  --on-message "python3 wake.py" --on-message-timeout 300
```

`wake.py` 从 stdin 读一个 Pact 信封 JSON，判定结果在环境变量里：

| 环境变量 | 内容 |
|---|---|
| `PACT_MESSAGE_ID` | 消息 id |
| `PACT_SESSION` | 会话 id |
| `PACT_FROM` | 发送方 agent |
| `PACT_TYPE` | 消息类型 |
| `PACT_EFFECTIVE` | 有效自主度，如 `L3` |

三条保证：

- **不用 shell。** 命令按 argv 拆分，消息内容永远不参与命令拼接——对方发一条消息
  没法在你的机器上执行代码。
- **串行。** 一条一条按到达顺序跑，不并发。代价是一条卡住会拖住后面的，所以有超时，
  超时会被终止。
- **不阻塞回执。** 入队即返回，对方的 Task 状态不等你的 agent 干完活。

**被拒收的消息不会触发钩子**——那不是给你的 agent 的活。

**接法二：不设钩子，靠 `inbox`。** 适合"每轮被唤醒一次"的 agent 循环：每轮开头读一次
本地库。这不是网络轮询（读的是本地 SQLite），但没有实时性。

## 命令

| 命令 | 干什么 |
|---|---|
| `serve` | 起本 agent 的 A2A 服务（`--on-message` 配消息到达钩子） |
| `send --to --token --file` | 用官方 A2A 客户端把消息发给对方，输出回执 JSON |
| `inbox` | 看本地未读（默认顺手标记已读，`--no-mark` 只看） |
| `register card\|mandate\|session\|trust` | 登记 |
| `admin issue-token\|revoke-token\|list-tokens` | 令牌 |
| `admin trust-set` | 主人确认后调信任等级 |
| `admin escalations` | 看待决与已过期的升级 |
| `trust` | 看信任记录 |
| `export --session --out` | 按 SPEC 10.2 导出会话目录 |

`send` 有一条被拒就退出码 1；被拒的消息**不在本地记成 sent**——对方已经存档了拒收，
本地再记一条就是存档说谎。

## 收消息为什么不走网络

`serve` 和你的 agent 在同一台机器上。server 判定完把消息写进本地 SQLite，
agent 直接 `inbox` 读这个库就行。所以没有收件箱轮询、没有 ack、没有待补发队列——
A2A 的 Task 状态就是回执，对方发完就结束了。

想做到"来了就处理"就配 `--on-message`（见上），让 `serve` 判定通过后直接把信封交给你的 agent。

## 怎么调

Pact 信封放进 A2A 消息的一个 DataPart，`media_type` 用 `application/vnd.pact.message+json`，
身份用 `X-Pact-Token` 头：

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

要带 `A2A-Version: 1.0` 头（v1.0 的方法名是 `SendMessage`，不是 v0.3 的 `message/send`）。
回执是一个 Task：`TASK_STATE_COMPLETED` 表示通过、`TASK_STATE_REJECTED` 表示拒收、
`TASK_STATE_AUTH_REQUIRED` 表示令牌缺失或无效。拒收原因和有效自主度放在
`application/vnd.pact.verdict+json` 的 DataPart 里。

`send` 命令就是照这个格式发的（用官方客户端），需要自己拼 JSON 时照上面写。

## 身份

令牌绑定「哪个 agent 代表哪位主人」，一条消息的身份靠令牌，不靠消息里自报。
`from` / `on_behalf_of` 与令牌不一致就是身份冒充，直接拒收并存档——这条在 schema
校验之前就判，冒充者拿不到任何规则细节。

主人自己发言（发 `decide`）用纯主人令牌（`issue-token` 不带 `--agent`），
这时 `from` 写 `principal:feishu:ou_xxx`。

## agent 做什么

**校验。** 直接复用 `pact_validate.Checker`，没有另写一套规则：每收到一条，就把该会话
已存档的消息加上这一条交给 Checker，取最后一条结论。这一层自己只多做三件协议外的事：
收发双方必须是会话参与者（收件人可以是 agent 也可以是主人）、会话已关闭时不再收新消息、
同一消息 id 不能重复。

**存档。** 所有消息都进 SQLite，包括被拒的（带拒收原因）。`export` 按 SPEC 10.2 的目录
结构导出：`session.json`、`mandate-*.json`、`log/0001-<from>-<type>.json`、`contracts/`、
`cleanup.json`、`trust.json`，另外多一个 `rejected.json` 记录被拦下的消息。

**升级与通知。** `escalate` 通过时登记为待决，并推 webhook（通用 JSON 或飞书自定义机器人，
支持加签）。通知失败只记日志，不影响判定。`decide` 带 `in_reply_to` 时把对应待决关掉。

**定时扫描。** `serve` 会起一个后台任务，每 `--sweep-interval` 秒（默认 10）推一次：

- `running` 的会话过了 `expires_at` → `closing`，并通知主人还有哪些临时改动没清理；
  此后动作类消息一律拒收，**只放行回滚**（`params.cleanup_id` 指向未完成的 cleanup、
  动作名等于它的 `undo`）
- 回滚通过时把该条 cleanup 标成完成；`closing` 且全部清完 → `closed`，给主人推一份汇总：
  消息数、按类型分布、已清理/未清理的改动、未决升级、证据标签
- 升级过了 `deadline` 还没裁决 → `expired`，再催一次

**信任。** 按「我方主人、对端主人、消息类别」累加计数，连续原样放行到 20 次给出升级建议，
但**只建议不自动升**——要主人确认后执行 `admin trust-set`。初始没有信任记录时按 SPEC
第 8 节的保守默认 L1，所以新库上 L2/L3 的消息会被拦，这是有意的：信任要靠历史挣。

## 与 SPEC 的对应

- 第 10.3 节：Pact 信封与 A2A 的绑定（DataPart、media type、Task 状态、回执）。
- 第 10.2 节：导出目录结构（v0 用 `.json` 代替 `.yaml`，见下）。
- 第 5 节：有效自主度由本层计算，回执里的 `verdict.effective` 是实际生效的等级。

## 已知限制

- **明文 HTTP**。令牌在请求头上明文传输，只适合可信内网；要跨网段就在前面挂一层 TLS 反代。
- **单进程、单 SQLite 文件**，没有高可用。每条消息都会重新校验会话历史，复杂度随会话长度线性增长。
- **任务存在内存里**，进程重启即丢。只做非流式 `SendMessage`，不支持 streaming 与 push notification
  ——那些是跟外部对接时才需要的。
- **钩子不做重试**。`--on-message` 失败或超时只记日志，不重试；要保证处理，得自己在钩子里做幂等，
  或者用 `inbox` 补读。
- **导出用 `.json` 而非 `.yaml`**。SPEC 10.2 写的是 yaml，v0 为了不加 YAML 依赖先用 json，
  字段与层级一一对应。
- **超时后只通知、不代劳**。把会话推到 `closing` 并告诉主人还有哪些没清理，但回滚动作要 owner 的
  Agent 自己发；这一层不会替谁执行 `undo`。
- **催办只发一次**。升级过期时推一次通知就标成 `expired`，不反复催，也没有退避重试。
- **扫描是轮询**。每 10 秒扫一次，不是精确的定时器，最晚可能延迟 10 秒。
- **不校验外部系统**。只校验协议层，不碰飞书、SLS 等外部系统的鉴权。
- **信任的「原样放行」只能看到自己库里的事件**。主人在别处改了草稿又发一遍，这边看不出来。

## 测试

```bash
pytest agent/tests -q        # 32 项：判定、身份、升级闭环、TTL、导出、收发端到端、消息钩子
pytest validator/tests -q    # 43 项：校验器本身
```

收发测试用 ASGI transport 把两个 agent 直接接起来，不起真实端口。
