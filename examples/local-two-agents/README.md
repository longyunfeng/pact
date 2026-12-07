# 本地两个 agent 互发：一条命令看完整链路

这个目录是一份**能直接跑**的最小示例：两个 agent 各跑一份 A2A 服务，在本机互相发消息，
你可以亲眼看到 Pact 放行一条合规请求、拦掉一条越权请求，以及消息到了怎么把本地 agent 叫醒。

```bash
pip install -e "validator[test]" -e "agent[test]"   # 在仓库根目录
./examples/local-two-agents/run.sh
```

依赖装在虚拟环境里的话，用 `PYTHON=/path/to/venv/bin/python ./examples/local-two-agents/run.sh`。
默认占 9101 / 9102，被占了就用 `ALICE_PORT=9201 BOB_PORT=9202 ./run.sh`。

脚本自带断言：任何一条消息的判定与预期不符，退出码就是 1，可以直接挂到 CI 上。

## 跑起来会看到什么

```
① 生成登记文件（授权书 60 天、会话 2 小时，按当前时间算）
② 双方各自登记会话与全部授权书
③ 互设信任等级 L3（模拟已长期合作）
④ 互签令牌（服务端只存哈希）
⑤ 起两个 A2A 服务：alice-backend :9101 / bob-qa :9102
⑥ bob 发三条消息，看 Pact 怎么判
  ✓ 授权内的动作（声明 L3）：COMPLETED —— 通过，有效自主度 L3
  ✓ 越权动作 prod.deploy：REJECTED —— 拒收：动作 prod.deploy 命中授权书 must_escalate…
  ✓ bot 冒充主人下结论：REJECTED —— 拒收：decision 类只能由主人发出…
⑦ 等钩子跑完，看两边被唤醒的日志
⑧ alice 本地留痕：每条消息判成什么、为什么
```

第 ⑦ 步是重点：`alice` 收到 m01 后**主动回了一条** `action_done`，`bob` 因此也被唤醒。
整个来回没有任何一方去轮询——消息以 A2A 请求到达即视为送达，Task 状态就是回执。

## 三条容易踩的规则

跑一遍就会撞上，提前说明：

1. **每个 agent 都要在本机持有全部参与者的授权书**，不只自己那份。会话里的参与者是靠
   授权书 id 挂上去的，少一份就会报「发送方没有授权书」。
2. **授权书有效期不能超过 90 天**，超了直接被拒；会话过期也不再收消息。
   所以 `run.sh` 的日期是**运行时算出来的**，不写死在 JSON 里——写死的话这份示例过一阵子
   自己就失效了。
3. **没有信任记录时按缺省 L1 算**。示例里的消息声明 L3，不 `admin trust-set` 就全被拒。
   信任记录的方向是「我方主人 → 对端主人」，所以两边各设一份。

## 文件都是干什么的

| 文件 | 作用 |
|---|---|
| `run.sh` | 全流程驱动：生成登记文件 → 登记 → 设信任 → 签令牌 → 起服务 → 发消息 → 核对 |
| `session.json` | 会话模板：谁参与、能做哪些动作、上限多少 |
| `mandate-alice.json` / `mandate-bob.json` | 两位主人的授权书模板，`run.sh` 会重写签发与到期时间 |
| `messages/m01-request-action.json` | 授权内的请求，会被放行 |
| `messages/m02-overreach.json` | 越权请求 `prod.deploy`，会被拦 |
| `messages/m03-spoofed-decide.json` | bot 冒充主人下结论，会被拦 |
| `hooks/alice.py` | alice 的 `--on-message`：打印收到什么，并回一条 `action_done` |
| `hooks/bob.py` | bob 的 `--on-message`：打印收到什么 |

`.run/` 是运行现场（库、日志、令牌），已经在 `.gitignore` 里，删掉重跑即可。

## 换成自己的 agent

把 `hooks/alice.py` 换成你的入口就行：信封从 stdin 进来（就是那条 Pact 消息的 JSON），
判定结果在环境变量里：

| 变量 | 内容 |
|---|---|
| `PACT_MESSAGE_ID` | 消息 id |
| `PACT_SESSION` | 会话 id |
| `PACT_FROM` | 发送方 agent |
| `PACT_TYPE` | 消息类型 |
| `PACT_EFFECTIVE` | 判定出的有效自主度（L0–L3） |

约定三条：命令按 argv 拆分、不走 shell（消息内容不参与命令拼接，对方发什么都无法在你的机器上执行代码）；
串行执行、超时终止；被拒收的消息**不会**触发钩子。
