# UAT 重复发货事故：两个 bot 协作排查，Pact 管权限

这个示例和 [`../local-two-agents/`](../local-two-agents/) 的区别：**动作真的改数据**。

`alice-backend` 收到授权内的请求会在 `uat.db` 上真的建/删触发器，`bob-qa` 会真的重放支付回调。
跑完你能看见「重复发货被拦住」——不是打印一句"已执行"，而是查库确认。

```bash
./examples/uat-duplicate-payment/run.sh
```

## 事故经过

| 步骤 | 发生什么 | Pact 的作用 |
|---|---|---|
| ① 造现场 | ORD-1001 支付成功 1 次、发货 1 次 | — |
| ② 重放回调 | 变成 2 条成功记录、发货 2 次（**缺陷复现**） | — |
| ③ 回滚 | 运维清掉重复数据 | — |
| ④ bob 请求加触发器 | `uat.trigger.create`，声明 L3 | 授权书覆盖 + 会话范围内 → **放行** |
| ⑤ alice 执行 | 真的 `CREATE TRIGGER`，回执带查询结果 | 判定通过才唤醒 alice |
| ⑥ 再重放 | 触发器 `RAISE(ABORT)`，事务整体回滚 | — |
| ⑦ bob 请求删触发器 | `uat.trigger.drop` | **放行** |
| ⑧ bob 想加生产触发器 | `prod.trigger.create` | 命中 `must_escalate` + 不在会话范围 → **拒收** |
| ⑨ bob 想替主人裁决 | `type=decide` 但 `from` 是 bot | `decision` 只能由主人发 → **拒收** |

关键在 ⑧⑨：这两条**没有唤醒 alice**——被拒的消息不会触发 `--on-message`，
所以 bot 越权时后端那边什么都不会发生。

## 为什么这个场景值得用 Pact

同一套动作，两种走法：

- **没有 Pact**：QA bot 和后端 bot 互相调接口，谁都能让对方「顺手把生产也改了」。护栏靠人盯群聊。
- **有 Pact**：授权书和会话先签好，bot 之间直发时每一步都过判定。越权不是"靠自觉不干"，而是**在接收方就被拒**，连执行的机会都没有。

第 ⑧ 步那条 `prod.trigger.create` 就是活例子：bob 的意图完全合理（"免得线上再出事"），
但超出会话范围，于是被拦在生产之外。

## 文件

| 文件 | 作用 |
|---|---|
| `run.sh` | 全流程驱动，自带断言（某步判定不符预期就返回非 0） |
| `uat.py` | 模拟 UAT 库：`seed` / `replay` / `rollback` / `state` |
| `hooks/alice.py` | 判定通过后**真的执行 SQL**，再把查询结果作为证据回给 bob |
| `hooks/bob.py` | 打印 alice 回执里的真实执行结果 |
| `messages/m01,m02` | 授权内的两个请求（加/删触发器） |
| `messages/m03,m04` | 两个必被拒的请求（越权生产、冒充主人裁决） |
| `session.json` / `mandate-*.json` | 会话与授权书模板，`run.sh` 运行时重写日期 |

`.run/` 是运行现场（`uat.db`、两个 `*.db`、日志），已在 `.gitignore` 里。

## 换成你自己的系统

把 `hooks/alice.py` 里那两条 SQL 换成你的真实操作（调接口、跑脚本、发 MQ），
把 `uat.py` 换成你的造数脚本，其余不动——Pact 只负责「这一步能不能做」，
做完之后的副作用是你的代码的事。

回执消息有个容易漏的字段：`action` 是**必填**的，它说明"回的是哪件事"。
少了会被判格式不合规（`'action' is a required property`），对方也就收不到你的回执。
