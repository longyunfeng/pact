# 归档示例：一次已经结束的协作

这里的四个文件是**一次真实协作的存档**，会话状态是 `closed`（临时改动都已回滚），
用来给校验器和 CI 做固定输入——`pact-validate` 拿它当回归样例，跑一遍确认判定规则没被改坏。

```bash
pact-validate \
  --session examples/qa-session/session.json \
  --mandate examples/qa-session/mandate-alice-backend.json \
            examples/qa-session/mandate-bob-qa.json \
  --messages examples/qa-session/messages.json \
  --trust examples/qa-session/trust.json
```

| 文件 | 内容 |
|---|---|
| `session.json` | 会话：两位主人、两个 agent、5 个动作、2 个待回滚的临时改动（已 done） |
| `mandate-*.json` | 两位主人各自给 agent 的授权书 |
| `messages.json` | 11 条消息，覆盖请求、回执、事实、升级、主人决策、收尾 |
| `trust.json` | 双方四个组合的信任记录 |

## 想「跑起来看」不要用这里

这份数据是**档案**，不是上手素材：会话已关闭、消息时间已经过去，直接拿它发消息会被判
「会话已关闭」。要看两个 agent 真的互发、真的被拦，去
[`../local-two-agents/`](../local-two-agents/)——那里一条命令就能跑完。

两者分工不同：这边是**固定输入**（内容不变，才能当回归基线），那边是**可执行演示**
（时间戳运行时生成，永远跑得起来）。
