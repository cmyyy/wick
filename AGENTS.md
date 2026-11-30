# wick

构在 Hermes 上的 always-on personal agent（纯插件，不改 Hermes 源码）。五个原语：事件队列 → worker → sandbox worktree → 审批闸门 → outbox 投递。产品形态见 `README.md`。

## 这份文件给谁

**给开发 wick 的 agent**：编排者、实现者、评审者 —— 也就是有人手打 `hermes -p <profile> -z` 且 cwd 是这个仓库的时候。

**不适用于 wick 自己派出去的 subprocess。** 那些的任务约定在 `src/prompts/issue_fix.md`，它们只在 sandbox worktree 里改代码、跑自检，从不 commit、push 或开 PR —— 那是 worker 在人工批准之后做的。下面的 PR 流程对它们没有意义。

（`sandbox.create` 从主树拉 worktree，所以这份文件会被带进每个 sandbox。上面这句就是为此写的。）

## 导航

| 你要做的事 | 去读 |
|---|---|
| 改代码 / 开 PR | `CONTRIBUTING.md` §验证纪律、§提 PR 前跑什么、§PR 要求 |
| 判断一条结论对不对 | `CONTRIBUTING.md` §验证纪律 里那张审稿清单（同章开头） |
| 改 worker / db / outbox / 可靠性 | `CONTRIBUTING.md` §可靠性验收 + `DECISIONS.md` 决策 17、18 |
| 不知道为什么某个决定这么做 | `DECISIONS.md` §决策总表 |
| 分支怎么命名、commit 怎么写 | `CONTRIBUTING.md` §分支命名、§Commit 格式 |

## 四条铁律

1. **结论必须能指认证据**：命令 + 原始输出 + 作用域。跑不出的句子不要写。
2. **引用代码之前先确认它存在**：写「`agent.py:78` 的 `payload.get("number", "?")`」之前，当场 `grep` / `sed` 一遍。**不跑就不写。** 编造的行号和表达式比写错更坏 —— 读的人会以为已经核过。
3. **生成物不手改**：`eval/report.md` 只能由 `python eval/reliability.py --all` 生成。
4. **自检是唯一事实源**：`python src/agent.py --checks`（12 项，约 14 秒，无依赖无网络）。

## 谁写代码

改这个仓库的代码走 `cli.py enqueue --allow-code`，由常驻 worker 领、在 sandbox worktree 里改：

```
python src/cli.py enqueue --allow-code --title "<要做什么>"
```

不要手打 `hermes -p wick-dev -z`。那条路没有 `attempts` 计数、租约、fence、去重、`requeue_stale` —— `events` 表有，而 `enqueue` 就是往它里面写一行的唯一入口。

编排者的活是：写 ticket、验结果、派 reviewer、合 PR。**开发交给 wick，把关不交。** 今天的教训是具体的：`#26` 那条 PR 声称解决了队头阻塞，实际 `on_tick` 只在 `settled` 时触发，卡死期间 outbox 全程无 drain —— 没有 reviewer 那一环，它就进 main 了。

唯一的例外是**能改变所有 agent 行为的文件**（这份 `AGENTS.md`、`SOUL.md`、profile 配置）—— 那是人的决定，不是 agent 的实现。写这些文件时 Hermes 会要求人工确认，那道护栏不该被绕过。
