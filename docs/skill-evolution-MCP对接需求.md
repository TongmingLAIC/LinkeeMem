# skill-evolution MCP 化对接需求

这份说明给 skill-evolution 开发团队。LinKeeMem 已经把共享记忆和经验生成放在同一个 MCP 里。skill-evolution 做成 MCP 时，按下面的合同实现，避免和现有 OpenClaw 插件的思路分叉。

现有插件依赖回合结束钩子、单独的模型配置和技能审批。MCP 版本改为：智能体主动调用工具，模型默认用智能体自己的。生成结果称为经验，写入同一份记忆，评测通过后才成为可直接使用的技能。

## 1. 理想用法

智能体只配一次 MCP，并加载一份技能约定。服务不监听智能体内部会话。智能体在该记的时候自己调用工具。

记忆读写不需要模型。经验生成需要模型时，服务把提示词交回当前智能体，用它正在用的那个模型作答，再把 JSON 交回服务。不为这个 MCP 再配一套 API Key 和模型名。

一个人的多个智能体、多个人的多个智能体，接入的是同一份库。个人原始记录带 `person`。需要时再收成一份 `layer=team` 的团队记忆。召回团队记忆时不过滤是哪个智能体写的。

## 2. 流程

```text
用户提问
    │
    ▼
memory_recall                 回答前。团队问题带 layer=team
    │
    ▼
回答
    │
    ▼
memory_save                   可长期保留的事实、偏好、决定
    │                         person=本人，layer 默认 member
    ▼
evolution_ingest              多步骤任务结束，带 sessionKey 和本轮 messages
    │
    ├─ 未满 3 轮、也未到 16000 字
    │     只记下用户原话，返回 triggered=false
    │
    └─ 条件满足，或调用的是 evolution_run
           │
           ▼
       返回 needsModel + prompt
           │
           ▼
       智能体用自己的模型只输出 JSON
           │
           ▼
       evolution_continue        sessionKey 不变，output=模型输出
           │
           ├─ 还要下一步 → 再次 needsModel，重复「作答 → continue」
           └─ 结束 → outcome 为 experience、shortcut 或 skip
```

多人要收成团队记忆时，另走一条同样的回路：

```text
memory_rollup(query)
    │
    ▼
智能体按 prompt 输出 JSON
    │
    ▼
memory_rollup_commit(output)
    │
    ▼
写入 layer=team，个人原始记录保留
```

生成开始后的四步固定为：

1. 摘要。
2. 用摘要去共享记忆检索。检索由服务完成，不占用模型。
3. 决定写成经验、常用语，或跳过。
4. 写出正文。经验写入同一份记忆。

摘要、决策、写正文最多三次模型调用。`action` 为 skip，或 `confidence` 低于 0.5，就结束，不写入。

## 3. 工具合同

| 工具 | 调用方要给的 | 服务返回的 |
| --- | --- | --- |
| `memory_save` | `content`，建议带 `person`。`kind` 为 fact、preference、decision、workflow、summary、experience、skill | 记录 id。默认 `layer=member` |
| `memory_recall` | `query`。团队记忆加 `layer=team`。某人的原始记录加 `layer=member` 和 `person` | 命中列表。不传 `layer` 时两类都返回 |
| `memory_forget` | `id` | 删除结果 |
| `memory_rollup` | `query` | 有个人记录时返回 `needsModel`、`prompt`、涉及的 `people` |
| `memory_rollup_commit` | `output`，形状见下 | 写入的团队记忆条数 |
| `evolution_ingest` | `sessionKey`，`messages` | 未满轮次时 `triggered=false`。满了则 `needsModel` 和第一段 `prompt` |
| `evolution_run` | 同上 | 不等轮次，直接进入生成 |
| `evolution_continue` | 同一个 `sessionKey`，`output` 为模型输出的 JSON 字符串 | 下一步 `prompt`，或最终的 experience、shortcut、skip |

`memory_save` 示例：

```json
{
  "content": "发布前必须先在测试环境验证数据库迁移",
  "kind": "decision",
  "person": "张三"
}
```

`evolution_ingest` 示例：

```json
{
  "sessionKey": "WorkBuddy:conv-18f3",
  "messages": [
    { "role": "user", "content": "用户原话" },
    { "role": "assistant", "content": "已经完成的步骤" }
  ]
}
```

`evolution_continue` 示例：

```json
{
  "sessionKey": "WorkBuddy:conv-18f3",
  "output": "{\"summary\":\"部署服务\",\"userGoal\":\"部署服务\",\"keyContext\":\"\",\"toolUsage\":[]}"
}
```

`memory_rollup_commit` 的 `output`：

```json
{
  "items": [
    {
      "content": "发布前先跑迁移，窗口定在周二",
      "kind": "decision",
      "people": ["张三", "李四"]
    }
  ]
}
```

## 4. 输入约定

`sessionKey` 使用「智能体名:会话 id」，例如 `WorkBuddy:conv-18f3`。同一次生成的 `evolution_ingest` 和后续 `evolution_continue` 用同一个键。不同对话不要共用 `default`、`session` 这种值，否则轮次和未完成的生成会算到一起。

`messages` 是数组。每条要有 `role` 和 `content`。`role` 只接受 `user`、`assistant`、`tool`、`toolResult`。空内容丢掉。工具消息可以带 `toolName`。

累积条件满足任一即可：

| 条件 | 默认 |
| --- | --- |
| 同一 `sessionKey` 累计轮数 | 3 |
| 累计正文字符 | 16000 |

轮次记在当前进程内存里。进程重启后，未凑满的轮次会丢，已经写入的用户原话还在。

下面两类对话不写入，也不生成：

- 用户消息里含 `[OpenClaw heartbeat poll]` 或 `HEARTBEAT_OK`。
- 用户正在创建或修改技能，或调用了名为 `skill_workshop`、`co-skill-creator`、`skill-evolution` 的工具。

## 5. 需要对齐的行为

- 触发方式是智能体调用工具，加上技能约定文件。不依赖 `agent_end` 钩子。
- 数据集固定一份，名字默认 `shared`。智能体名字和人名只写在记录上。召回团队记忆时不过滤智能体。
- 模型默认用调用方智能体自己的模型，通过 `needsModel` 把提示词交回去。服务只有在显式配置了模型地址、密钥和模型名时，才自己请求模型。
- 生成结果称为经验，正文仍是 SKILL.md，写入同一份共享记忆，`kind` 为 `experience`，`status` 为 `pending`。它还不是可直接使用的技能，后续评测通过才转正。同名经验按记忆 id 更新。
- 常用语进同一份索引，按 id 更新。完全相同的描述不要再插一条。
- 待评测经验不会进入 WorkBuddy、OpenClaw 的技能列表。返回记忆 id 和 SKILL.md 正文。评测通过后，才由后续流程把它变成可直接使用的技能。
- 一个团队一份部署、一个令牌。不同团队不要共用，否则会汇总进同一份团队记忆。

经验还是常用语，沿用现有提示词里的判断：

- 经验：有前后依赖的多步骤，并且历史里有相似内容，或本段相似原话不少于 2 条。生成后状态是 pending。
- 常用语：不是流程，但跨会话次数加本会话重复次数达到阈值。默认阈值是 3。
- 探索性的第一次任务跳过。
