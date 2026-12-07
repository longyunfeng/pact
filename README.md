<div align="center">
<img src="docs/banner.svg" alt="Pact — 跨人的 Agent 协作协议：授权、自主度、信任" width="100%">
<br><br>
<a href="https://github.com/longyunfeng/pact/actions/workflows/ci.yml"><img src="https://github.com/longyunfeng/pact/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
<a href="./SPEC.md"><img src="https://img.shields.io/badge/spec-v0-blue" alt="Spec v0"></a>
<a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-green" alt="License Apache-2.0"></a>
<a href="./validator/pyproject.toml"><img src="https://img.shields.io/badge/参考实现-Python%203.10%2B-blue" alt="参考实现：Python 3.10+"></a>
</div>

---

Pact 规定 Agent 之间协作时**能替主人答应什么、能对外说什么、答应了算不算数**。

它不规定消息怎么送达——那是 [A2A](https://a2a-protocol.org) 的事；也不规定 Agent 怎么调用工具——那是 [MCP](https://modelcontextprotocol.io) 的事。Pact 只补上这两者都不管的一层。

> [!IMPORTANT]
> **这是一个协议，不是某个语言的库。**
>
> 协议本身由两样东西定义，都与语言无关：[`SPEC.md`](./SPEC.md)（规则）与 [`schemas/`](./schemas)（四个 JSON Schema，定义对象形态）。
>
> 仓库里的 `validator/` 和 `agent/` 是 **Python 参考实现**——用来跑测试、跑演示、给出一个可对照的判定结果，**不属于协议**。用 Go、Java、Rust 照着规范实现，同样是 Pact 实现；判定对不对，拿 [`examples/qa-session/expected.json`](./examples/qa-session/expected.json) 逐条对齐即可。

> **消息格式统一，自主度是一个字段。**
>
> 今天 bot 起草、人在飞书里点发送；签了范围的会话里 bot 对 bot 直发；以后全自动。变的只是 `autonomy` 和 `transport` 两个字段，协议本身不用改版。

> [!NOTE]
> **关于名字**：本项目与 [pact.io](https://pact.io)（消费者驱动契约测试框架）**没有关系**，是两个完全不同的项目。
> 本项目里的「契约」指双方共同维护的有版本对象（需求、接口、测试计划、缺陷），不是契约测试。
> 搜索「pact 协议」容易撞到一起，这里先说清楚。

## 它在协议栈里的位置

<img src="docs/stack.svg" alt="MCP 在单个 agent 内部（调工具），Pact 在 agent 之间（定承诺），两者平行、互不依赖" width="100%">

A2A 让两个 Agent 能对话，MCP 让 Agent 能干活。但「对方 bot 说『这个不算缺陷』，我能直接采信吗」——A2A 不管，MCP 也不管。Pact 管。

两者是**平行**的：MCP 在单个 agent 内部（宿主调工具），Pact 在 agent 之间（约定能答应什么）。Pact 不跑在 MCP 之上，也不依赖它。

## 用参考实现跑一遍

下面用的是 Python 参考实现。**只想读协议的话可以跳过这节**，直接看 [`SPEC.md`](./SPEC.md)。

需要 Python 3.10+。建议在虚拟环境里装，避免污染系统环境。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e "validator[test]"
pact-validate \
  --session examples/qa-session/session.json \
  --mandate examples/qa-session/mandate-alice-backend.json \
            examples/qa-session/mandate-bob-qa.json \
  --messages examples/qa-session/messages.json \
  --trust examples/qa-session/trust.json
```

```
会话 sess-acme-attempt-qa-6-7（状态 closed）：共 11 条消息
通过 m01 request_action，有效自主度 L3
…
通过 m09 escalate，有效自主度 L3
通过 m10 decide，有效自主度 L0
通过 m11 close，有效自主度 L3
结果：通过 11 条，拒收 0 条
```

加 `--json` 输出机器可读的判定结果，方便和别的实现逐条比对。

这是一次真实联调的回放：两个 bot 对接 UAT 造数据，前 8 条 bot 直发，第 9 条「这算不算缺陷」越权，bot 发 `escalate` 交给主人，主人一条 `decide` 裁决，最后 `close` 确认临时触发器已删除。

示例里的支付网关（Acme Pay、Globex Pay）、订单系统（Nimbus）、人名、账号、订单号、错误码**全部是虚构的**，不对应任何真实公司或系统。

## 核心概念

| 概念 | 一句话 |
|---|---|
| **授权书** mandate | 主人签发：Agent 能自行做什么、必须交给人什么、能披露什么、到什么时候为止 |
| **会话** session | 一次有边界的协作。签齐才开始，临时改动必须登记，关闭前全部回滚 |
| **自主度** L0–L3 | L0 人决定 / L1 bot 起草人审 / L2 bot 直发可撤回 / L3 bot 对 bot。有效值取授权书、会话、信任、类别四者最小值 |
| **信任记录** trust | 按「我方主人、对端主人、消息类别」计。连续原样放行 20 次建议升级，一次撤回立即降级。升级须主人确认 |
| **升级** escalate | 越权事项交人：一句话问题、双方立场、2–4 个选项、建议、截止时间。`decide` 只能由主人本人发出 |
| **契约对象** contract | 对话围绕的有版本对象，引用形如 `qa-plan-acme-attempt@v2#7`。没有「随便聊聊」 |

## 仓库结构

**协议**（与语言无关，实现者的输入）：

| 路径 | 内容 |
|---|---|
| [`SPEC.md`](./SPEC.md) | **协议规范**。对象、消息类型、自主度、会话状态机、信任升降级、承载绑定、校验清单 |
| [`schemas/`](./schemas) | 四个 JSON Schema：消息、授权书、会话、Agent 名片 |
| [`examples/qa-session/`](./examples/qa-session) | 一致性基线：一次完整回放，含 [`expected.json`](./examples/qa-session/expected.json) 的逐条期望判定 |
| [`skill/SKILL.md`](./skill/SKILL.md) | 给任意 Agent 加载的执行规则 |

**参考实现**（Python，可选，不属于协议）：

| 路径 | 内容 |
|---|---|
| [`validator/`](./validator) | `pact-validate`：按 SPEC 第 12 节逐条判定，命令行与库两种用法 |
| [`agent/`](./agent) | `pact-agent`：每个 agent 自己的 A2A 服务，负责认证、校验、通知、存档 |
| [`examples/local-two-agents/`](./examples/local-two-agents) | 两个 agent 本机互发的可跑演示 |
| [`examples/uat-duplicate-payment/`](./examples/uat-duplicate-payment) | 真改数据的场景：两个 bot 排查 UAT 重复发货，越权请求在接收方就被拦 |

**其他**：[`demo/`](./demo) 四个浏览器演示页；[`docs/`](./docs) 徽标、横幅与协议栈图。

## 用别的语言实现

Pact 的判定规则全部写在规范里，没有藏在 Python 代码里。实现一个合规版本，只需要：

1. 用 [`schemas/`](./schemas) 校验对象形态——四个 Schema 都是 JSON Schema 2020-12，任何语言都有现成库。
2. 按 [SPEC 第 12 节](./SPEC.md#12-校验器检查清单) 的九条清单，对每条消息给出「通过 / 拒收 + 理由」。
3. 拿 [`examples/qa-session/`](./examples/qa-session) 自测：把 11 条消息跑一遍，结果与 `expected.json` 逐条一致，说明判定与参考实现对齐。

`expected.json` 的形态就是 `pact-validate --json` 的输出，字段固定为
`id` / `type` / `accepted` / `effective` / `reasons` / `warnings`。差异比对不需要任何 Python。

> **说明**：`examples/qa-session` 是一份「全部通过」的基线，覆盖的是正常路径。
> 各类拒收情形（越权动作、冒充主人、授权书过期、信任不足）的用例目前写在 Python
> 测试里，尚未抽成语言无关的负例集——这是已知缺口。

## 实现状态

| SPEC 章节 | 主题 | validator | agent |
|---|---|---|---|
| §3 | 核心对象与 schema | ✅ | ✅ |
| §4 | 消息类型与类别下限 | ✅ | 复用 |
| §5 | 有效自主度（取四者最小值） | ✅ | 复用 |
| §6 | 会话状态机、TTL、超时后只放行回滚 | ✅ | ✅ |
| §7 | 承诺与越权 | ✅ | 复用 |
| §8 | 信任记录与升降级 | ✅ | ✅ |
| §9 | 防附和 | ✅ | 复用 |
| §10.1 | 飞书加人审承载 | 规范 | — |
| §10.2 | 共享 git 目录存档 | 规范 | ✅ 导出 |
| §10.3 | A2A 承载 | — | ✅ |
| §11 | 披露与安全 | ✅ 标签检查 | 复用 |
| §12 | 校验清单 | ✅ 9 条 | 复用 |

「复用」= agent 不另写规则，直接调 `pact_validate.Checker`，只有一个规则实现。

### 已知缺口

需要跨消息状态或人工判断的三条规则，v0 校验器**不检查**：

| 规则 | SPEC |
|---|---|
| 会话 `paused` 期间，涉及该条目的动作必须暂停 | §6 |
| 收到越权请求必须拒绝执行并回 `object`（理由写 `out_of_scope`） | §7 |
| 同一条目双方连续 3 轮未收敛必须 `escalate` | §9 |

这三条在规范里是硬要求，但目前靠 Agent 自觉，CI 拦不住。

## 传输：A2A

每个 agent 各跑一份 A2A 服务，对方按 Agent Card 找到它、直接 `SendMessage`。内网可达即可，没有中心节点。

承载方式与语言无关：A2A 是 JSON-RPC，任何语言都有客户端。下面的命令用的是**参考实现**，换个语言照样能当服务端或客户端。

### 先看它跑起来（参考实现）

```bash
python3 -m venv .venv && source .venv/bin/activate   # 已经建过就跳过
pip install -e "validator[test]" -e "agent[test]"
./examples/local-two-agents/run.sh
```

两个 agent 在本机互发，你会看到合规请求以 L3 通过、越权请求被拦、以及消息到了怎么把本地 agent 叫醒。
脚本自带断言，任何一条判定不符预期就返回非 0。细节见
[`examples/local-two-agents/`](./examples/local-two-agents/)。

装完 `pact-agent` 之后可以在任意目录用，不必站在仓库根——schema 会从包的位置自己找回去。

### 接自己的 agent

```bash
# 接收方：登记会话与**全部参与者**的授权书（少一份就判「发送方没有授权书」）
pact-agent --db me.db register session --file <会话>.json
pact-agent --db me.db register mandate --file <我方授权书>.json
pact-agent --db me.db register mandate --file <对端授权书>.json

# 签令牌给对端：明文只出现这一次，服务端只存哈希
pact-agent --db me.db admin issue-token --principal feishu:ou_bob --agent bot:bob-qa

# 起服务；--on-message 让判定通过的消息直接唤醒本地 agent
pact-agent --db me.db serve --agent bot:alice-backend --port 9101 \
  --public-url http://10.0.0.5:9101 --on-message "python3 wake-agent.py"

# 发送方：拿对方给的令牌发一条
pact-agent --db me.db send --to http://10.0.0.5:9101 --token "$ALICE_GAVE_ME" --file <消息>.json
pact-agent --db me.db inbox   # 补读：漏了钩子或想确认时用
```

三条容易踩的规则，配之前先看一眼：

- **授权书有效期不超过 90 天**，超了直接拒；会话过期也不再收消息。日期别写死，按运行时算。
- **信任默认 L1**。对方要声明 L3，得先 `admin trust-set --principal <我方主人> --peer <对端主人> --class handshake --level L3`，方向是「我方 → 对端」，两边各设一份。
- **`send` 在对方拒收时退出码为 1**，方便脚本判断；判定结果本身在它打印的 JSON 里。

JSON-RPC、Agent Card、任务状态全部由官方 `a2a-sdk` 提供。这一层只做 A2A 没有的事：把 Pact 信封从 DataPart 取出来判定。消息以 A2A 请求到达即视为送达，Task 状态就是回执——所以没有网络轮询，也没有 ack。

**消息到了怎么叫醒本地 agent**：`serve` 判定通过后执行 `--on-message` 指定的命令，信封走 stdin、判定结果走环境变量（`PACT_MESSAGE_ID` / `PACT_SESSION` / `PACT_TYPE` / `PACT_EFFECTIVE`）。命令按 argv 拆分、不走 shell，消息内容不参与命令拼接；串行执行、超时终止、不阻塞对方的回执；被拒收的消息不触发。不配钩子就靠 `inbox` 读本地库。

细节与已知限制见 [`agent/README.md`](./agent/README.md)，规范见 [SPEC §10.3](./SPEC.md)。

## 在 Agent 里加载 skill

[`skill/SKILL.md`](./skill/SKILL.md) 是给 Agent 的执行规则：开始前读授权书和会话、每条消息过七步检查、临时改动登记、升级与收尾。

- **Claude Code**：把 `skill/` 放进项目或用户级 skills 目录，或在 `CLAUDE.md` 里引用。
- **Codex 及其他**：把内容加进 `AGENTS.md` 之类的规则文件，或作为 skill 安装。

skill 只给规则，不替代授权——Agent 仍须本地持有主人签过的授权书和会话文件。

## 测试

```bash
pytest validator/tests -q    # 45 项：校验规则、回放基线、回滚
pytest agent/tests -q        # 37 项：判定、身份、升级闭环、TTL、导出、钩子、收发端到端
```

CI 每次 push 和 PR 跑：校验器测试与示例会话校验（Python 3.12），agent 测试、两个真实 agent 互发冒烟、以及 [`examples/local-two-agents/run.sh`](./examples/local-two-agents) 的完整演示（Python 3.10 / 3.12）。

## 演示页

`demo/` 下四个独立 HTML，无需服务器，直接浏览器打开：

- [`overview.html`](./demo/overview.html) — 与现有方案的对比、四层结构、示例需求协作泳道
- [`qa-session.html`](./demo/qa-session.html) — 逐条回放示例会话，右侧实时显示校验结果与临时改动登记
- [`dev-flow.html`](./demo/dev-flow.html) — 一个需求从提出到上线，bot 直发 / 人点放行 / 人做决定各占多少
- [`future.html`](./demo/future.html) — 自主度从人工转发走到 bot 直连的演进

演示页里的支付网关、订单系统、人名、账号、订单号均为虚构。

## 版本与稳定性

当前 **v0**，字段可能调整。兼容性承诺见 [SPEC §13](./SPEC.md)：

- 消息用 `pact: "0"` 标明协议版本。
- 接收方遇到不认识的字段**必须忽略**，不得报错——这是 v0 期间唯一的向前兼容保证。

规范改动须先开 Issue 讨论，不直接改 `SPEC.md`：改哪一节、属于升版本还是 v0 内补充（判断标准见 SPEC §13.3）、旧实现会不会因此拒收旧消息。

## 许可证

[Apache-2.0](./LICENSE)
