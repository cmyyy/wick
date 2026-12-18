# 关键决策记录

两轮 grilling 的产出。**每条都写了理由和否决掉的选项**——目的是三个月后回头看，能知道当时为什么这么定，而不是重新纠结一遍。

改动任何一条，请在这里追加一条新记录，不要直接覆盖。

---

## 决策总表

| # | 决策 | 内容 |
|---|---|---|
| 1 | **项目身份** | Personal Agent 主线；GitHub issue 处理是它接的第一个任务域 |
| 2 | **侵入方式** | 纯插件，一行 Hermes 源码不改 |
| 3 | **演示场景** | GitHub issue 自动处理（求职场景已废弃） |
| 4 | **issue 来源** | 自己仓库，开发中真实积累 ≥10 条；Hermes 上游二期 |
| 5 | **worker 形态** | 独立 Python 进程，开机自启 |
| 6 | **数据模型** | 五张表：events / deliveries / approvals / meta / worker_leases |
| 7 | **deferred 实现** | 土办法：写 approvals → run 结束 → 批准后起新 run |
| 8 | **MVP 范围** | 砍掉薄 Router |
| 9 | **UI** | Hermes 桌面插件面板，能批准 / 拒绝 |
| 10 | **评测** | 三条硬指标（闭环成功率 / 重复处理率 / 投递误报率） |
| 11 | **工期** | 10 个工作日 |
| 12 | **开发流程** | 所有改动走 issue → branch → PR；agent 可开 PR，不可 merge |
| 13 | **产品 vs 开发流程** | wick 是产品（五原语）；当前开发是人工编排 + bot 分工，两者未接上。自举等 D9 通过（已完成：开发已走 events/deliveries 与自动 PR，见决策 19 与 README §边界） |
| 14 | **进度文件位置** | `~/.wick/progress/`，在仓库之外。写在 worktree 里会随 attempt 一起被销毁 |
| 15 | **定时器只做一次性绝对时间** | 不做 cron / 时区 / 优先级；要周期就每次执行时再排一次 |
| 16 | **派活走固定 Bot Chat** | 不用 `-z`（无记忆）、不用 `--continue`（接最近会话会错）；issue 是唯一事实源 |
| 17 | **降级的是「3 分钟」，不是整个机制** | 「3 分钟」区分不了「慢」和「死」（要进度信号），口径降级为已知上限；但「独立线程 + 超时 kill + attempts 上限」很便宜，作为 #26 第一步。phase 现状与 #32 收尾见决策 20 |
| 18 | **闭环 = 两段串联，不是一次 run** | a 段：run 产出 `waiting` approval + 自检绿；b 段：人批准后 `executed_at` 非空 **且 `detail.execution_error` 为空** 且 `deliveries` 有 PR URL 行。两段在同一时刻不可能同时成立（互斥），所以必须串联判，写成一次 run 会恒为 0。无自动重试，人跑 `retry` 或解冲突都算失败 |
| 19 | **成本计量分两步，第一步只记账不拦** | 出口是 `hermes -z --usage-file` 写的 JSON（失败也写，失败的 run 也花钱）；`cost_usd` / `api_calls` / `total_tokens` 落 `events` 三个新列，`cli.py status` 显示今日与近 7 天；`cost_status=unknown` 存 NULL、不渲染成美元。日预算 + 超限拒收留到有真实分布之后 |
| 20 | **可靠性收尾的顺序是依赖关系，不是排期** | 队头阻塞先做且已做完（#26 第一步）；进度心跳不是可选项，是 #52 判据的前置，也已做完，但只显示不动作，所以「3 分钟」降级不撤回 |
| 21 | **主动找活 = 提议，不是任务** | 四类信号（`ci-failure` / `issue` / `dep` / `todo`）先进 `approvals`（`event_id` NULL、`action=发现可做`），人批准才转 `discovered` 事件；`WICK_TRUSTED_AUTHORS`（默认 repo owner）的 issue 免批；CI 每 tick、其余每天；一次最多 3 条，按 `ci-failure > issue > dep > todo`；按 `detail.key` 去重；误报率分母 = 提议总数 |

---

## 展开说明

### 2. 为什么是纯插件

Hermes 是活跃维护的上游仓库。fork 之后 `hermes update` 永久失效，项目变成"维护一个过时的 Hermes"。纯插件能跟随上游升级，还能作为独立第三方插件发布。

唯一代价：有些钩子要绕（比如 cron 硬编码了执行路径）。所以先探边界，**只在证明插件做不到时才动源码**。

### 3. 为什么放弃求职场景

数据源确实不存在可用的：

- **JobSpy**（4k stars）：只覆盖 LinkedIn / Indeed / Glassdoor 等海外平台，**中国岗位一条都拿不到**
- **boss-zhipin-scraper**（1.5k stars，CDP 方案）：靠模拟真人，翻页等 12-22s、详情间隔 10-25s，做 demo 就是自找翻车
- **V2EX 酷工作有 RSS**：能订阅，但岗位量少、方向匹配度低

GitHub REST API 是当时评估的所有选项里最好的：免费、稳定、无限量、`since` 参数天然支持增量、`issue.id` 天然去重。

### 4. 为什么 issue 来自自己仓库

- **真实**：开发中遇到的 bug / TODO 就是真任务，不用造数据
- **可控**：自己的代码最懂，演示成功讲得清、翻车不丢人
- **dogfooding**：处理完项目真的变好了

Hermes 上游 issue 放到二期——处理大仓库要先满足它的 AGENTS.md 约束，是独立工作量。

### 5. 为什么 worker 是独立进程

| 选项 | 否决理由 |
|---|---|
| 插件后端线程 | 桌面端一关就死，不是 always-on |
| 靠 cron 每分钟触发 | 浪费 LLM 调用，延迟最多 1 分钟，且不是事件驱动 |
| **独立进程** ✅ | 只有一个进程要管，日志独立，崩了重启即可，和网关同样的开机自启方式 |

### 6. 为什么五张表而不是一张

状态机不同，塞一张表会得到一堆互斥的空字段：

- `events`：pending → running → done / failed
- `deliveries`：queued → sent / throttled / failed
- `approvals`：waiting → approved / rejected / expired

另外两张表不参与状态机，各有独立职责：`meta` 存键值元数据（轮询水位、心跳、统计计数、每日摘要暂存），`worker_leases` 是单行进程锁（`id=1`，持锁者续 `beat_at`，进程死了租约过期）。塞进上面任何一张表都会多出与那些行无关的列。

去重键统一：`sha256(source_type + source_id)` 建唯一索引。

### 7. 为什么 deferred 用土办法

真正的实现是"中断正在跑的 turn、保存 session、等答复再恢复"——要深挖 Hermes 的 turn 中断语义，风险高。

土办法效果对用户体验一致（真要动手前一定停下来问），但不用碰 turn 语义：

1. skill 层约束：任何不可逆动作（提 PR、push、合并）必须先往 `approvals` 写一条，然后 run 结束
2. 结果投递到 outbox：「我要给 X 提 PR，批准吗？」
3. 你批准 → 状态变 approved → worker 收到事件 → **起一个新 run 执行**

代价：批准后是新会话，上下文靠记忆文件接上，不是同一条 transcript。这个代价可以接受。

### 8. 为什么砍掉薄 Router

原计划里"薄 Router"（三分类：续任务 / 单 Worker / 拆多 Worker）挪到二期。

理由：正在投递中，**先有能演示的东西比架构完整重要**；没有 Router 时 worker 是单任务串行，正好符合上游建议"一个 inbox 一个活跃 worker"。Router 一周内能补回来。

面试被问 Super-agent 时答："做了一版薄 Router 在分支里，但没合入主线——我的负载还没到需要它。"比硬塞一个用不上的架构更有说服力。

### 10. 为什么只保留三条硬指标

早期的四层 grader（硬门槛 + 质量 rubric + 轨迹指标 + 描述一致性）来自 Code Agent 框架设计，对 MVP 太重。

**前 20 条人工标注**撑不起一个总分制，但能撑起"3/20 误报"这种可核实的事实——符合项目红线"引用数字必可核实原文"。rubric 和 judge 校准全部挪到二期。

---

### 12. 为什么所有改动都要走 issue → branch → PR

D1-D5 是直接提交到 `main` 的：没有 issue 当 ticket、没有分支、没有 PR review。这是错的，而且错得很难看——**项目本身在做「危险动作要人批准」，开发流程却一路直达 main**。

从 D6 起强制：

- 每个改动先有 issue（issue 就是 ticket，验收标准写在里面）
- 每个改动走 `<type>/<issue>-<slug>` 分支
- PR body 写 `Closes #N`，七个自检全绿
- **agent 可以开 PR，不可以 merge**——merge 是人的动作，和 approvals 表同一个道理

细节见 `CONTRIBUTING.md`。D1-D5 的历史提交不追溯改写。

---

### 13. 产品形态 ≠ 当前开发流程（别混着讲）

**wick 是产品**：一个 agent 盯事件队列，无人值守干活（五原语）。
**我们现在做的事**：多个 bot 分工开发 wick 本身，人在环上拍板。

这两件事**今天还没接上**，差在这里：

| 五原语 | wick 的目标形态 | 当前开发流程 |
|---|---|---|
| 事件驱动 | 触发写进 `events` 表，worker 自己取 | orchestrator 直接 `hermes -p <bot> -z` 起子进程派活 |
| 投递 | 结果进 `deliveries`，dispatcher 投出去 | 结果通过 subprocess stdout 回到 orchestrator |
| 审批 | `approvals` 表 + deferred | 一致（人和 orchestrator 都走这张表） |
| reviewer | 无此角色（Anthropic 对应的是轻量分类器） | 独立的 `wick-reviewer` 完整会话 |

截至写下这条时，四个 bot 协作产生的 `deliveries` 记录是 **0 条**——这就是"没接上"的实证。

**为什么现在这样**：wick 还没通过 D9 可靠性验收（重复投递 0、崩溃恢复可用）。拿一个连"不重复投递"都保证不了的半成品当开发工具，是在沼泽地上盖房子。人在环上才抓得出并发 bug——D6 那两个 bug 就是这么抓到的。

**禁止的表述**（这是防三个月后自己骗自己，也防面试被问穿）：

- ❌ "wick 在自己开发自己"
- ❌ "我们用 wick 的方式开发 wick"
- ✅ "wick 是产品形态；当前开发流程是人工编排 + bot 分工"

**收敛时机**：**D9（可靠性验收）通过之后**，把派活从 subprocess 改成写 `events` 表、结果进 `deliveries`。到那时才算自举。在那之前不许提前接。

---

### 14. 为什么进度文件放在仓库之外

`~/.wick/progress/`，不是 `<repo>/progress/`。

#10 给每次 attempt 一块独立的 worktree，失败时整棵树连同半成品一起销毁——这正是我们要的隔离。但进度文件的作用恰好相反：它必须在 attempt 之间活下来，否则"下一轮接着上一轮"无从谈起。写进树里，它就是第一批被销毁的东西。

自检里有一条断言 `PROJECT_ROOT not in path_for("x").parents`，专门盯着这件事别退化。

### 15. 为什么定时器只做一次性绝对时间

`due_at` 是一个具体时刻，不是规则。要周期任务，就在每次执行时再排下一次。

理由：cron 表达式要引入语法、时区、"这次算不算错过"的补算语义，而 MVP 只需要"过一会儿回来做这件事"。等真出现"每小时扫一次"这种稳定需求再加，那时也知道该用哪种语义，不用此刻猜。

时区一律本地时间。`due_at` 与 `db.now()` 用同一种 ISO 格式，所以字符串比较等价于时间比较——省掉一个解析器，代价是两边格式必须永远同步，代码注释里写明了。

### 16. 为什么派活走固定 Bot Chat

第一版是 `hermes -p <bot> -z "<超长 prompt>"`——一次性的，而且把 issue 正文、ticket、补充说明全抄进 prompt。

三个后果，都实际发生过：

1. **bot 没有记忆**。它不记得上一个任务的判断，只能靠 issue；而 issue 里没写的东西（比如"不要用 cron 表达式"）就永久丢了。#14 的六条设计约束当初只在 prompt 里，事后才补进 issue。
2. **同一份事实存两处**。issue 更新后，prompt 里的旧副本成了错误信息来源。x.ai 在 Grok Bot 的设计文章里点名这是反模式：「Do not copy shared context into each Bot. That is the drift mechanism, and it fails silently.」
3. prompt 大半是 bot 自己一条 `curl` 就能拿到的东西。

改成 Hermes 原生 bot mode 的固定会话名 `Bot Chat`（见 `apps/desktop/src/plugins/hermes-bots/soul.ts`），prompt 只说三件事：issue 地址、worktree、分支。记忆跟着 bot，事实跟着 issue。

`--continue` 也不用：它解析"最近一次会话"，并发或换目录会接错；`Bot Chat` 按名字定位。

### 17. 为什么降级的是「3 分钟」，不是整个机制

D9 的验收原本有一条「制造卡死的 handler，看门狗 3 分钟内放回队列」。实测做不到，而且不是差一点。

**这条路径当前不存在**（两项叠加）：

1. `_renew_lease` 是 `while not stop.wait(30)`，没有预算 —— 心跳年龄永远落在 [0,30)s，`LEASE_SECONDS=90` 的门槛永远碰不到。
2. `requeue_stale` 只在 `serve()` 启动时和每次空闲时调用 —— handler 卡住时主线程正阻塞在 `handle()` 里，走不到那一行。

**「3 分钟」这个数字本身站不住**：合法的 fix run 要 25 分钟（`FIX_TIMEOUT=1500s`），卡死的 run 也是 25 分钟，从外部看完全一样。心跳证明 liveness，证明不了 progress。要区分「慢」和「死」，必须有进度信号 —— 这半省不掉。

**但「3 分钟做不到」不等于「整个机制不做」。** 两件事曾被一起否决，分开看：

| 要什么 | 成本 |
|---|---|
| 区分「慢」和「死」 | 进度信号（心跳带 `phase`）—— 贵，要 agent 每个阶段报到 |
| 别让一条卡死拖垮整条队列 | handler 跑独立线程 + 主线程按预算 kill 子进程树、继续 `requeue_stale`、继续消费下一个 —— **便宜**：worker 一个循环加一个线程，`finish_event` 的 fence 和 attempt 级 worktree 隔离都是现成的 |

第二件事跟「3 分钟」无关，它解决的是**队头阻塞**：串行架构下一条卡死，整条队列停摆最长 15/25 分钟。这是真实的可用性代价，不该因为「3 分钟做不到」被一起否掉。

还有一条更便宜的：子进程超时后终点是 `failed` 而不是 `pending`，因为无脑 requeue 会无限重跑。但 `attempts` 是现成计数器 —— `attempts >= 2 就 failed，否则 requeue` 是一条 if，能把恢复终点从 `failed` 变成 `pending`。

**现在的边界**：

| 故障 | 表现 | 恢复 |
|---|---|---|
| 进程死了（kill / 断电） | 心跳停 | **≤120s 自动回收**（= 最后一拍 + `LEASE_SECONDS` 90s；已验证） |
| 进程活着，handler 卡死 | 心跳照跳（只证明 liveness，不证明 progress） | **已解决 —— #26 第一步已合并**。机制三条：一，handler 跑独立线程，`MAX_HANDLERS=3` 的槽位里卡死一个只占一个槽，后两条事件仍会被领走（`worker.py:52`、`worker.py:484`），队列不再停摆；二，超时不再直接判 `failed`，`attempts < MAX_ATTEMPTS`（=2）时回到 `pending` 重试一次，第二次超时才 `failed`（`worker.py:296` `_settle_timeout`）；三，`_watchdog` 等到预算后停止续租、按 `attempts` 结账、立刻把槽位还回来（`worker.py:392`），不必干等子进程自己超时。**残留限制**：(a) 三个槽位全卡死时第四条起仍要等 watchdog，队头阻塞只是上移了一层；(b) watchdog 放弃的只是「等待」，子进程照样烧完 agent 自己的 `DEFAULT_TIMEOUT`/`FIX_TIMEOUT`，机器上仍是三个 hermes 进程，只是它的迟到结果会被 fence 丢掉；(c) 所有 handler 共用同一个 profile（`agent.py:149` 的 `-p wick-dev`），并发 attempt 之间只有 worktree 隔离，模型判断力没有隔离；(d) 没有 `phase` 进度信号（#26 第二步），「慢」和「死」仍分不出，watchdog 只能取最慢的合法 run 当上界（`_handler_budget()` = 1500 + 12×300 + 60 = 5160s ≈ 86 分钟，`worker.py:233`） |

**`≤120s` 而不是 `≤90s`**：上界是「最后一拍 + 租约」，而心跳每 30s 一拍，所以从崩溃到被回收最多 120s，且前提是有人把 worker 再起来。

### 18. 为什么闭环要拆成两段

「闭环成功率」原来的判据是「PR 开出来 + 自检全绿 + 有待批 approval」，听着合理，但和状态机矛盾：

- `handle_issue_fix` 的 docstring：*A green suite is evidence, not permission: this never commits, pushes or opens a PR.* 一次 run 成功时写的是 `status='waiting'` 的 approval 行。
- PR 由 `execute_approval` 里的 `open_pr` 开，入口是 `process_approvals`，它只捞 `status='approved' AND executed_at IS NULL`（`db.py:366`）。

所以「PR 已开」和「行还 waiting」在同一时刻不可能同时成立。三条一起当判据，自动判定恒为 0，指标永远测不出来。

拆成两段之后各自可判：

| 段 | 判据 | 谁做 |
|---|---|---|
| a 产出 | run 结束 + `waiting` approval + 自检全绿 | wick |
| b 落地 | `executed_at` 非空 + PR 真开出来 | 人批准 → `process_approvals` |

**顺带修正两处过强的话**：

- **没有自动重试**。失败是 `failed` 终态，重排要人跑 `cli.py retry`（它自己注释写着 "The only retry the system has"）。所以「允许自动重试一次」是假的，按不人工干预的口径，需要 retry 就算失败。
- **n=4 不能支撑 ≥90%**。4/4 的 95% 置信区间约 40%–100%（Clopper-Pearson 下界 `exp(log(0.025)/4)` ≈ 0.398）。所以 README 与 ROADMAP 都改成报 n/N。

### 19. 为什么成本计量分两步，第一步不拦

**一，账本由 hermes 写，wick 只读。** `hermes -z` 的 `--usage-file <path>` 在 run 结束时落一个 JSON，字段定义在上游 `hermes_cli/oneshot.py` 的 `_USAGE_KEYS`：`estimated_cost_usd`、`cost_status`、`api_calls`、`total_tokens`，另有按类别拆开的 `total_including_auxiliary`（vision / compression / title 这些辅助调用也计费）。wick 侧是 `agent.py:142` 的 `_read_usage_file`：读不到、读不懂就返回空 dict，**不补零** —— 解析失败不是「花了 0 美元」的证据。`_usage_columns`（`agent.py:156`）优先取 `total_including_auxiliary`，缺了再回落到主循环的键。

**失败也写。** 账本在 `run_prompt` 的 `finally` 里读（`agent.py:245`），退出码非零、超时、输出为空都照读。理由很直白：失败的 run 也发过请求、也烧过 token。「没成功就不算钱」是记账上的谎。

**二，第一步只做计量，不做拦截。** 用量写回 `events` 的三个新列 `cost_usd` / `api_calls` / `total_tokens`（`db.py:94`），入口是 `db.record_usage`（`db.py:329`），和 `finish_event` 用同一把 claim fence（`WHERE worker_id=? AND attempts=? AND status='running'`），过期 attempt 写不进去；老库由 `_migrate` 补列（`db.py:181`），旧行保持 NULL。`cli.py status` 因此多一行 `_spend_line`（`cli.py:148`）：今日与近 7 天，按 `updated_at` 切窗，只统计 `done` / `failed`。

**为什么这步不拦。** 日预算的数值必须先有真实分布再定。现在连「一条 fix run 大概多少钱」都没有样本，这时候拍一个阈值，等于把经验值当架构参数 —— 之后每一次拒收都站在一个没有证据的数字上，而拒收的代价是任务被直接吞掉。先记账，跑出几周分布，再谈拦。

**三，未定价不等于免费。** 模型没有价格表时 hermes 给的是 `cost_status: "unknown"`，此时 `cost_usd` 存 NULL 而不是 0.0（`agent.py:174`）；`status` 在没有任何已定价行时渲染 `0`，不是 `$0.00`（`cli.py:143`）。`$0.00` 是一句「这个窗口花了零元」的断言，而实际只是不知道 —— 把「不知道」画成「$0.00」是谎报。

**四，第二步留到有数据之后。** 日预算 + 超限拒收（入队或领取时按当日 spend 拒）不在这一步。等 `status` 的今日数字能稳定读出来、积累出真实分布，再定阈值和拒绝的位置（拒新任务，还是拒重试）—— 那时才知道该定多少。

### 20. 为什么可靠性收尾的顺序是依赖关系，不是排期

#32 问的时候，三件事都还没做：队头阻塞、进度心跳、假死口径。今天回看，顺序不是讨论出来的，是被依赖关系和成本推出来的。

**一，队头阻塞先做，而且「等自举之后」是错的。** #26 第一步（PR #47）落了三样：handler 跑独立线程，`MAX_HANDLERS=3`（`worker.py:54`）；超时第一次回 `pending`、第二次才 `failed`，判据是 `MAX_ATTEMPTS=2`（`worker.py:55`）和 `_settle_timeout`（`worker.py:569`）；`_watchdog` 到预算后停续租、释放槽位（`worker.py:665`）。一条卡死只占一个槽位，后两条事件仍会被领走。

否决「等自举之后」的理由是具体的：自举意味着 worker 连续消费真实任务，一条卡死就把整条队列停住 —— 等不起。而这一步的成本只是 worker 循环里加一个线程，`finish_event` 的 fence 和 attempt 级 worktree 隔离都是现成的。

**二，进度心跳不能永远不做，但它解决的是「看得见」，不是「自动杀」。** #52 落了 `phase` / `since`（存 `meta['worker:phase']`；`set_phase` `worker.py:275`、`read_phase` `worker.py:290`），五个阶段 `claim → prompt → checks → approval → done`（`PHASES` `worker.py:79`），阈值按阶段取（`phase_timeout` `worker.py:360`，`prompt` 是 `agent.FIX_TIMEOUT / 2`）。`cli.py status` 因此能同时说两件事：心跳证明进程活着，phase 证明事件在动。

但它是**只显示、不动作**：`warn_if_stalled` 的 docstring 写死「Display only: never kills」（`worker.py:332`），终止仍然只由 `_handler_budget()`（`worker.py:506`，当前 5460s = 1500 + 13×300 + 60）和 `MAX_ATTEMPTS` 决定。这是刻意的 —— #25 那次 run 跑了 22 分钟，第 21 分钟还在改 `cli.py`；半自动判死会误杀真实工作。

外部 supervisor 不能替代它：#26 的「不做」已经把外部 supervisor（计划任务 / systemd）划成部署问题，不是 wick 能提供的信号。要 24×7 无人值守，phase 是前置件，不是可选项。

**三，`#26` 拆成第一步 / 第二步是对的，而且已经拆完。** 第一步（槽位、attempts、watchdog）便宜，且有自己的断言：卡死那条还在跑时，后两条必须已经完成（`worker.py:1509-1510`），并发峰值不得超过 `MAX_HANDLERS`（`worker.py:1507`）；第二步（`phase` 进度信号，落成 `meta['worker:phase']` 的 `since`，不是 `events` 新列）贵，并进了 #52 一起做，因为 `phase` 同时是 Looping 和 Stalled 两个判据的同一份信号。两张票都已关闭（#52 于 2026-12-02，#26 于 2026-12-05）。

**依赖链，不是优先级表：**

```
队头阻塞（已完成，#26 第一步 / PR #47）
    └─→ phase 进度信号（已完成，#52 / PR #80）←── 同时是 Looping 判据的前置
            └─→ 「3 分钟」口径才可能重新成立（未做，且刻意不做）
假死口径（仍是已知上限，DECISIONS 17）
```

**决策 17 的残留限制 (d) 要按这句读。** 原文写「没有 `phase` 进度信号（#26 第二步）」—— 那是 #52 合入前的状态。现在 phase 有了（`worker.py:275`），但它是只读信号，不驱动终止。所以准确的说法是：**「慢」和「死」现在能被人看见（`status` 标 `STALLED`），但仍不能由 wick 自动区分并处置**；watchdog 的预算仍是 `_handler_budget()` 的 5460s。降级不撤回。

**一句话：顺序问题已经不存在。** 能便宜做完的（队头阻塞）先做完了；剩下的（phase）被别人依赖着，所以它不是排序问题，是前置条件问题。而 phase 做完也没有把「3 分钟」变回来 —— 让进度信号去杀进程会误杀真实的长 run，代价比重启一条卡死的事件大。

### 21. 为什么「主动找活」是提议，不是任务

**问题不是样本不够，是被测对象不存在。** D9 第六条的误报率（「wick 认为该做、我认为不该做」）一直测不出来：库里 82 条投递全是人先想清楚再 `enqueue` 的任务，被派的任务本来就该做，所以误报率**结构性等于 0**，补到 200 条也是 0。分母里没有「wick 的自主判断」，这个数字就不是测量。发现层要补的正是这个输入：四类信号扫到东西，先以**提议**的形式摆到人面前（#33 的评论里记了当时的 8 条有效样本和 `github_issue` 源未开）。

**一，提议落在 `approvals`，不进 `events`。** `events.pending` 会被 worker 直接领走（`claim_next` 只领 pending，`src/db.py:259-289`），一条提议写成 pending 等于「不用批准直接干」，而且会占住一个 handler 槽（`MAX_HANDLERS = 3`，`src/worker.py:54`）几天。`approvals` 本来就是「等人点头」的地方：`event_id` 可为 NULL、`action` 是自由文本、`status` 有 `waiting`（`src/db.py:117-128`），**表结构零改动**。行的形状是 `action="发现可做"`、`event_id=NULL`、`status="waiting"`，`detail` 六个字段 `signal` / `key` / `title` / `why` / `repo` / `ref`（`src/discover.py:52`、`src/discover.py:431-443`）。批准后把 `detail` 转成一条 `events` 行（`source_type='discovered'`），走现有 claim / run 流程（#114 / PR #119，已合入 `main`，见下面「落地状态」）。

否决的方案：给 `events` 加 `status='proposed'` 或一个 `needs_approval` 列。那要动 `status` 的 CHECK 约束和 `claim_next` 的领取语义，而「等人点头」在 `approvals` 里已经有现成的状态机——两套表述迟早不一致。

**二，免批名单 `WICK_TRUSTED_AUTHORS`，默认取 `WICK_REPO` 的 owner。** 判据是 **issue 是谁开的**，不是内容。名单内作者开的 issue 直接 `enqueue`（`source_type='github_issue'`、`source_id='<repo>#<number>'`、`allow_code=True`）——身份和 `sources/github.py` 的 poll 同一条，否则同一个 issue 会有两套 `dedupe_key`、被两条路径各派一次（`src/discover.py` 的 `run_scan`，#124）。名单外作者的 issue 和所有扫出来的信号都先提议（`src/discover.py:335-347`、`src/discover.py:410-428`）。默认 owner 的理由很直接：已经拥有这个仓库的人开 issue，就是在说「做这个」，再问一次是多余。否决「按 label / 正文关键词判免批」——两者都能被伪造或误判，作者登录名是 API 给的客观字段。

**手工派活是同一套身份（#165）。** `cli.py enqueue` 的标题点名了 issue（`实现 #161`，编号在标题开头）或给了 `--number` 时，`dedupe_key` 也按 `github_issue:<repo>#<number>` 算（`db.enqueue` 的 `dedupe_as`），即使行本身仍是 `manual`（这样 `claim_batch` 还是一条一跑、`pause` 还停得住它）。两条路径共用一把钥匙，谁先谁后都只留一条事件；否则同一条 issue 被手工和 poll 各派一次，worker 白跑两遍。只是中间提到编号的标题（`按 #158 的评审意见改`）不算点名——它讲的是另一条 issue，按它去重会把不相干的活吞掉。

**三，频率拆两个独立节奏。** `ci-failure` 每 tick 扫（一次 API 调用，时效强）；`issue` / `dep` / `todo` 每天一次，用 `meta` 表记 watermark `discover:<repo>:last_scan`（`src/discover.py:55-56`、`src/discover.py:401-406`）。watermark 写的是本轮**开始**时间，和 `github.py` 的 poll 同一个口径：一个源失败也成本天一次，崩在中间则下一 tick 重来。另三类按人的尺度变，每 tick 扫只是烧网络和额度。整段发现层挂在 `serve()` 的 `if repo:` 下（`src/worker.py:858-868`）：worker 不带 `--repo owner/name` 就不扫。

**四，一次最多 3 条，按 signal 优先级排。** `ci-failure > issue > dep > todo`（`src/discover.py:60-62`），超出的直接丢弃、不排队等下次（`src/discover.py:88-118`）。上限**直接决定误报率的分母**：放宽上限就是把分母变成噪音垃圾桶。同级用稳定排序保留输入顺序，调用方的「新 → 旧」不被改写。否决「按分数混排」——没有可校准的权重，先验排序只是不带数字的猜测。

**五，去重用 `detail.key`，不动表结构。** key 形如 `ci-failure:<repo>:<run id>`、`issue:<repo>:<number>`、`dep:<pkg>:<old>-<new>`、`todo:<path>:<line>`（`src/discover.py:147-308`）。批内先在 `scan_once` 去重，跨轮用 `detail LIKE '%"key":"<key>"%'` 查 `waiting` / `approved` / `rejected`（`src/discover.py:361-377`）。**rejected 也算见过**——被拒的提议不能每 tick 回来重问一遍。为什么不上索引列：`approvals` 现在几百行，LIKE 够用；真到万级再加列，不在没有数据时猜。

**六，误报率的分母 = 提议总数。** 不是「我看过并且决定要不要做」的数量。后一种口径把「懒得看」排除在分母之外，噪音多的系统反而显得准。这与决策 10 的三条硬指标是一条线：数字必须能测，而且不能挑分母。

**七，不单独存 tier。** 严重度从 `signal` 派生——`SIGNALS` 元组的顺序就是排序本身（`src/discover.py:60-62`）。多存一个 `tier` 字段就是同一信息写两处，迟早不一致。

**落地状态（2026-12-08）：**

- **已合入**：`scan_once` 纯逻辑（#113 / PR #115）、四类信号源 + `run_scan` + worker tick + 免批名单 + 跨轮去重（#116 / PR #117）。`src/discover.py` 已进 `--checks`（`src/agent.py:59`），13/13 通过。
- **已合入**：批准「发现可做」后转 `events`、面板显示 `signal` / `why`（#114 / PR #119，merge commit `5699f1d`；`git merge-base --is-ancestor 5699f1d main` 通过）。CLI 的 `_decide`（`src/cli.py:315`）和面板 `POST /decide`（`src/server.py:557`）在批准时调用 `discover.enqueue_approved`（`src/discover.py:513`），`db.enqueue` 按 `(source_type, source_id)` 去重；worker 的 `process_approvals`（`src/worker.py:448`）只在两条 decide 路径都没入队时兜底，不会再落到 `_refusal_reason`。2026-12-08 用真实信号 + 临时库实测：批准一条 `issue:cmyyy/wick:140` 提议后，`events` 出现 `source_type='discovered'`、`source_id='issue:cmyyy/wick:140'` 的行，面板卡片显示「没人认领的 issue · cmyyy 开的 issue 还没关」。
- **口径已定、数字未标**：误报率本身还没有样本（原票第六条）。得先让发现层真跑几天攒出提议，再按「提议总数」这个分母标。**不写「0% 达成」**——分母是 0 时它是恒真值，不是测量。
- **与 spec 的已知差距**：信号表里 `issue` 写的是「open issue 里没人认领的」，`signals_issues` 现在取的是所有 open issue（`src/discover.py:171-196`），没有按 assignee 过滤；`dep` 只认 `requirements.txt` 里的 `pkg==version`（`src/discover.py:199-238`），而这个仓库还没有 `requirements.txt`，所以这一路当前产出为空。

**不在本范围**：不做「wick 自己 merge」——开 PR 仍要人批；不改 `events.status` 的 CHECK 约束；不给 `approvals` 加列；不碰 #78 的三件事（能看见 / 能停下 / 能回滚）。

## 被否决的候选（避免重复讨论）

| 候选 | 否决理由 |
|---|---|
| 求职自动化场景 | 国内岗位无可用数据源（见决策 3） |
| fork Hermes | `hermes update` 永久失效 |
| 事件收件箱用 cron 顶替 | cron 是"定时即执行"，没有队列语义，无法去重 / 恢复 |
| 语义去重（MVP） | `source_id` 硬去重覆盖 90% 场景；语义去重二期 |
| 200-agent 组织门禁 | 需要规模才有意义，单 agent 做出来是空壳，且无法证伪 |
| Web UI（独立） | 桌面插件用官方 UI kit，视觉一致且零构建 |

---

## 项目命名

**wick** = 烛芯。火从这里开始，一直烧到你回来；灯芯吸油对应"事件被吸进来"，是 inbox 的准确隐喻。

撞名检查（GitHub search API）：无纯名 `wick` 占用，只有 WickedEngine / wicked_pdf / wicked 等 `wicked*` 变体，不构成混淆。

否决过的：`nightshift`（5 个同赛道项目占用）、`amber` / `ember`（ember.js 22k 星）、`glow`（charmbracelet/glow 28k 星）、`spark`（Apache Spark）、`lantern` / `firefly` / `lumen` / `cinder` / `flick`（均有 3k+ 同名项目）。
