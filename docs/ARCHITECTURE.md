# wick 架构：五个原语在代码里的位置

这份文档回答两个问题：**东西在哪儿**，以及**为什么这么分**。它不教你安装（那是
`README.md` 的「快速开始」），不记录决策历史（那是 `DECISIONS.md`），也不写可靠性
验收怎么跑（那是 `CONTRIBUTING.md`）。

文中的 `path:line` 是写这份文档时对当前 HEAD 逐条 `grep` / `sed` 核过的。行号会随
代码改动漂移，函数名和表名是更稳的锚点：真要找，先 `grep -n "def 函数名"`。

---

## 0. 一张地图

wick 是一个常驻进程加一个 SQLite 库。五张表（`events`、`deliveries`、`approvals`、
`meta`、`worker_leases`）加几个模块各自负责一段，边界由「谁能写什么状态」划开，而不是由目录划开。

| 文件 | 负责什么 | 不负责什么 |
|---|---|---|
| `src/db.py` | 表结构、去重、状态跃迁、租约、审批行 | 不跑模型、不发消息 |
| `src/worker.py` | 常驻循环、领事件、起 handler 线程、执行已批准动作 | 不改代码、不决定 PR 内容 |
| `src/agent.py` | 一次 run：拼 prompt、起 `hermes -z`、跑自检、写审批行 | 不提交、不 push、不开 PR |
| `src/sandbox.py` | 每条 attempt 的独立 worktree 与 diff | 不判断改动好坏 |
| `src/actions.py` | 批准之后的不可逆动作：commit / push / `gh pr create` | 不判断该不该做，调用者负责闸门 |
| `src/outbox.py` | 把 `deliveries` 行真正发出去：原子占位、退避、终态 | 不生产内容 |
| `src/cli.py` | 人这一侧：status / approvals / approve / reject / retry / enqueue | 不替 worker 干活 |
| `src/discover.py` | 扫四类信号（CI / issue / dep / TODO）、排序去重、把提议写进 `approvals` | 不执行动作；免批作者的 issue 例外，直接 `enqueue` 成 `github_issue` 事件（和 poll 同一身份） |
| `src/sources/github.py` | 轮询 GitHub issue，转成事件 | 不处理事件 |
| `src/server.py` + `src/panel.html` | 面板与 HTTP API：读状态，以及 approve/reject（只写 `approvals` 行，不执行动作） | 不执行不可逆动作 |

一句话：**`db.py` 定义状态，`worker.py` 推进状态，`agent.py` 产生结果，`actions.py`
执行不可逆动作，`outbox.py` 把结果送出去。**

### 0.1 五个原语 → 代码

README 里的「五个原语」在这份文档里的落点：

| 原语 | 代码入口 | 落盘 | 本文 |
|---|---|---|---|
| **事件收件箱** | `db.enqueue` / `db.claim_next` / `db.claim_batch` / `worker.run_once` | `events` 表 | §1、§2 |
| **定时器** | `events.due_at` + `db.claim_next`；`cli.cmd_schedule` / `agent._queue_followup` | `events.due_at` | §1.1、§1.2、§8.1 |
| **记忆** | `progress.load` / `progress.append`（`WICK_PROGRESS_DIR`） | `~/.wick/progress/index.md` + `<task>.md` | §8.2 |
| **权限** | `db.request_approval` / `worker.process_approvals` / `actions.execute_approval` | `approvals` 表 | §4 |
| **投递队列** | `db.add_delivery` / `outbox.drain` | `deliveries` 表 | §5 |

```
GitHub / 手动 / 定时器
          │ db.enqueue
          ▼
   events（事件收件箱） ──claim_next──▶ worker ──▶ sandbox + agent（一次 run）
          ▲                              │
   progress（记忆） ◀────────────────────┤
                                         ├──▶ approvals（权限）──人批准──▶ actions → PR
                                         └──▶ deliveries（投递）──▶ outbox → 飞书 / 面板
```

`src/sandbox.py` 和 `src/worker.py` 不是第六、第七个原语：sandbox 是「一次 run 在哪个
目录里改」，worker 是把前四个原语串起来的循环。`src/server.py` + `src/panel.html` 是
权限原语的人机界面，不是独立状态机。

---

## 1. 事件队列：`events` 表

### 1.1 字段

表定义在 `src/db.py:76-100`。按职责分组：

| 组 | 字段 | 说明 |
|---|---|---|
| 身份 | `id`、`dedupe_key`、`source_type`、`source_id` | `dedupe_key` 是 `sha256(source_type:source_id)`，有 UNIQUE 约束（`src/db.py:78`、`src/db.py:143-145`）；手工派的活点明了是哪个 issue（`--number`，或标题开头点名，`实现 #161`）时，键按 `github_issue:<repo>#<number>` 算，行本身仍是 `manual`（`src/db.py` 的 `enqueue(dedupe_as=...)`，#165） |
| 内容 | `payload` | JSON 文本；issue 的标题、正文、仓库、编号都在里面 |
| 调度 | `due_at` | `NULL` = 立刻可领；非空 = 到点才可领。写入时统一成 UTC、秒精度、固定偏移（`src/db.py:82-85`、`src/db.py:220-233`） |
| 状态 | `status`、`worker_id`、`heartbeat_at`、`attempts`、`error` | `status` 只有四个值，由 CHECK 约束钉死（`src/db.py:99`） |
| 时间 | `created_at`、`updated_at` | 全部是 `db.now()` 的 UTC 布局（`src/db.py:139-140`） |
| 成本 | `cost_usd`、`api_calls`、`total_tokens` | 一次 attempt 的账；`cost_usd IS NULL` 表示「没定价」，不是「免费」（`src/db.py:94-98`） |

### 1.2 状态机

```
                 db.enqueue
                    │
                    ▼
              ┌──────────┐
              │ pending  │◀──────────────┐
              └────┬─────┘               │
                   │ claim_next          │ requeue_stale
                   ▼                     │ / 超时重排
              ┌──────────┐               │
              │ running  │───────────────┘
              └────┬─────┘
                   │ finish_event
          ┌────────┴────────┐
          ▼                 ▼
      ┌───────┐         ┌────────┐
      │ done  │         │ failed │
      └───────┘         └────────┘
```

- **pending**：默认状态。`claim_next` 只领 `status='pending'` 且
  `due_at IS NULL OR due_at <= now` 的行（`src/db.py:272`）。
- **running**：`claim_next` 一条 `UPDATE ... RETURNING` 同时写入
  `status='running'`、`worker_id`、`heartbeat_at`，并把 `attempts` 加一
  （`src/db.py:279-287`）。`worker_id` + `heartbeat_at` 是租约，`attempts` 是 fence
  的一半：租约决定谁还能处理，fence 决定谁还能写结果，见 1.4。
- **done / failed**：只有 `finish_event` 能写，且只接受这两个值
  （`src/db.py:308-325`）。写入时还要匹配 `worker_id` 和 `attempts`，见 1.4。
- **running → pending**：两条路径。`requeue_stale` 回收心跳过期的租约（心跳早于
  `now - LEASE_SECONDS`，或为 NULL 的老行；`src/db.py:379-402`）；`_requeue_attempt`
  在第一次运行超时后主动把事件放回（`src/worker.py:546-563`）；后者带 claim fence，
  前者只按过期租约判断。
  `LEASE_SECONDS = 90`（`src/db.py:70`），所以崩溃后最多约 90 秒，下一次
  `serve()` / `run_once` 经过时会把这条事件放回 pending。`attempts` 不清零；下一次
  `claim_next` 会再加一。

`done` / `failed` 是 worker 处理链的终点，但不是绝对终点：`cli.py retry` 是唯一能把
它们放回 `pending` 的命令（`src/cli.py:326-363`，docstring 自称
「The only retry the system has」）。dedupe 保证同一个 `source_type:source_id`
不会被 `enqueue` 第二次插进来，所以没有 retry 就没有第二次 run。

### 1.3 五个关键入口

| 入口 | 位置 | 做什么 |
|---|---|---|
| `db.enqueue` | `src/db.py:192-217` | 计算 `dedupe_key`，`INSERT OR IGNORE`；重复时返回已有的 `(id, False)`，不抛异常 |
| `db.claim_next` | `src/db.py:259-289` | 原子领一条 due 的 pending 行，标记 running、记录 owner 和租约、`attempts+1` |
| `db.finish_event` | `src/db.py:308-325` | 把 running 行改成 done/failed，带 fence |
| `db.heartbeat` | `src/db.py:293-304` | 续租：只更新仍属于本 worker 的 running 行 |
| `db.requeue_stale` | `src/db.py:379-402` | 把心跳过期的 running 行放回 pending，并累加 `stats:stale_requeued` 计数 |

`enqueue` 的去重不是「先查再插」：那是应用层竞态。表上的 UNIQUE 索引
（`src/db.py:78`）加 `INSERT OR IGNORE`（`src/db.py:206-212`）让数据库自己裁决，
两个 poller 同时看到同一个 issue 也只会有一行。

`claim_next` 也是一条语句完成「选行 + 改状态」。如果先 `SELECT` 再 `UPDATE`，两个
worker 会同时选中同一行；`UPDATE ... WHERE id = (SELECT ... LIMIT 1) ... RETURNING *`
（`src/db.py:279-287`）在 SQLite 的写锁下只有一个能成功。`exclude_sources` 参数
（`src/db.py:259-278`）让 `cli.py pause` 把 `manual` 事件留在队列里但不被领走
（`src/worker.py:492-500`）。

### 1.4 租约与 fence：为什么晚到的结果不会覆盖新结果

租约管的是「谁还有权处理」。fence 管的是「谁还有权写结果」。两者缺一不可：

- `claim_next` 每次领活都 `attempts+1`，并记下新的 `worker_id`。
- `finish_event` 的 WHERE 是
  `id=? AND worker_id=? AND attempts=? AND status='running'`（`src/db.py:319-323`）。
- `db.heartbeat` 的 WHERE 是 `id=? AND worker_id=? AND status='running'`
  （`src/db.py:299-301`）。
- `request_approval` 带 worker 时，插入条件是事件仍由
  `(worker_id, attempts)` 持有且 `status='running'`（`src/db.py:443-448`）。

所以一个被回收的旧 attempt 即使后来跑完，它的 `finish_event`、`heartbeat`、
`request_approval` 都会命中 0 行，成为 no-op。worker 看到这类 0 行会丢弃结果而不是
重试（`src/worker.py:642-645`、`src/worker.py:653-655`）。没有这层，崩溃恢复会把同一条
事件投递两次、让旧 attempt 覆盖新 attempt 的状态，甚至从旧 worktree 开出一个 PR。

---

## 2. worker：常驻循环、槽位、预算、看门狗

### 2.1 `serve()` 主循环

入口在 `src/worker.py:787-880`。启动时先 `requeue_stale` 一次
（`src/worker.py:799-801`），然后每一轮按固定顺序做这几件事：

1. **写心跳**：`write_heartbeat(conn)`（`src/worker.py:839`，函数在
   `src/worker.py:241-248`）。只证明「进程还在转」，不证明「事件在动」。这一拍
   只覆盖「两轮之间」：`run_once` 在 handler 结束前不返回，长跑期间的补拍由第 6
   项的 `_tick` 负责（见 7.2）。
2. **检查 phase 是否超时**：`warn_if_stalled(conn)`（`src/worker.py:846-849`）。只记日志，
   不杀任何东西（`src/worker.py:331-357`）。
3. **轮询事件源**：到了 `github_interval` 就 `poll_github`（`src/worker.py:851-856`），
   网络失败只记日志，不终止消费。
4. **发现扫描**：`discover.run_scan(conn, repo)`（`src/worker.py:862-868`），失败只记日志，
   不影响消费。
5. **执行已批准动作**：`process_approvals(conn)`（`src/worker.py:870-871`）。有动作执行过
   就 `continue`，让下一轮马上继续；这条路径单独于事件消费。
6. **消费队列**：`run_once(conn, on_tick=_tick)`（`src/worker.py:872`），然后
   `_deliver()` 再 drain 一次 outbox（`src/worker.py:873`）。空闲（`n == 0`）时先
   `requeue_stale`，没有可回收的才 `sleep(interval)`（`src/worker.py:874-879`）。

`run_once`（`src/worker.py:715-776`）是 `--once` 和常驻循环共用的核心。它每一小圈做：

```
_collect(已完成的 handler)        # src/worker.py:754
_watchdog(超预算的 handler)       # src/worker.py:756
on_tick()                         # src/worker.py:757-758，drain outbox + 补心跳
if 有在飞: requeue_stale; 等 0.5s  # src/worker.py:759-763
读 budget_state; 超预算就停止新领取  # src/worker.py:764-769
还有槽位就 claim_next; 起 handler   # src/worker.py:770-776
```

`on_tick` 每一圈都触发，不是只在有 handler 结束时触发（`src/worker.py:728-736`）。
原因是：卡住的 handler 永远不会「结束」，若把 drain 挂在「有结果」上，outbox 会陪它
一起卡住——这正是队头阻塞换了一层。`HANDLER_SETTLE = 0.5`
（`src/worker.py:56`）限制这一圈最多等多久。常驻循环挂上去的不只是 drain：
`_tick`（`src/worker.py:824-831`）顺手补心跳，理由和 outbox 一样——长跑期间
`serve()` 的循环体根本转不到，见 7.2。

### 2.2 `MAX_HANDLERS`：三个槽位，不是线程池

`MAX_HANDLERS = 3`（`src/worker.py:53`）。一个槽位的成本是「一个 worktree + 一个
hermes 子进程 + 最多 13 项自检」，所以上限是资源闸门，不是吞吐旋钮。队列再长，
worker 同时跟踪（`inflight`）的 attempt 也不会超过三个（`src/worker.py:767-768`）；
被看门狗放弃的僵尸线程不占槽位，但仍会短暂存在，见 2.4。

handler 线程只调用 `handle()`；把事件判成 done/failed、写终态的是主线程的 `_collect`
（`src/worker.py:591-624` 只存结果，`src/worker.py:627-659` 统一结算）。运行期间 agent
自己会写成本列和 `waiting` 审批行，但那些写也带同一个 claim fence（1.4），不是终态。
这样做的好处是「一个线程抛异常」不会自己看起来像成功：`_start_handler` 的 `run()`
捕获 `BaseException` 并存进 `entry["error"]`（`src/worker.py:612-621`），主线程再决定
done/failed。

`_renew_lease` 是每条 attempt 自己的心跳线程（`src/worker.py:472-489`），每
`HEARTBEAT_INTERVAL = 30` 秒（`src/worker.py:48`）续一次 `events.heartbeat_at`，
远小于 90 秒租约。它和 2.1 的进程心跳不是同一个东西，详见 7.2。

### 2.3 `_handler_budget()`：多久算「不该再等」

`_handler_budget()` 在 `src/worker.py:503-522`。它不猜「正常一次要多久」，而是取
**合法运行的最坏上界**：

```
agent.FIX_TIMEOUT + len(agent.CHECKS) * agent.CHECK_TIMEOUT + WATCHDOG_SLACK
= 1500s + 12 * 300s + 60s
= 5160s（约 86 分钟）
```

`FIX_TIMEOUT` / `CHECK_TIMEOUT` 在 `src/agent.py:39-40`，`CHECKS` 的 13 项在
`src/agent.py:46-59`。数字从 agent 的常量推导而不是抄一份，所以改超时会同步改预算
（`src/worker.py:520-521`）。超过这个时间还在跑，不可能用「它只是慢」解释。

### 2.4 `_watchdog`：放弃等待，不是杀进程

`_watchdog` 在 `src/worker.py:662-694`。每个 handler 启动时记下
`deadline = monotonic() + _handler_budget()`（`src/worker.py:609`）；每圈检查一次，
超了就：

1. `_settle_timeout` 按 `attempts` 结算（`src/worker.py:566-588`）：第一次超时放回
   pending，第二次（`MAX_ATTEMPTS = 2`，`src/worker.py:54`）标记 failed 并投递失败报告。
2. `entry["stop"].set()`，停止续租（`src/worker.py:692`）。
3. 从 `inflight` 删除，释放槽位（`src/worker.py:693`）。

它**不 kill 子进程**。原因不是不想，而是 worker 手上没有 pid：`agent.run_prompt`
用的是 `subprocess.run`（`src/agent.py:221-224`），Popen 由标准库持有，只会在超时时
抛 `TimeoutExpired`。worker 能做的是不再续租、把事件交回队列；子进程仍会按 agent 自己
的超时结束（fix 是 `FIX_TIMEOUT`，analyze 是 `DEFAULT_TIMEOUT`，见
`src/agent.py:38-40`）。旧线程晚到的写会被 1.4 的 fence 挡掉。看门狗的真正收益是
**释放槽位**：否则三个僵尸 attempt 就能把队列重新堵死（`src/worker.py:681-683`）。

---

## 3. sandbox worktree：一次 attempt 一个工作树

### 3.1 `sandbox.create`

`src/sandbox.py:63-80`。三件事：

1. **算分支名**：`branch_name(event_id, issue_number, attempt)` 产出
   `wick/issue-{issue}-run-{event_id}-attempt-{attempt}`（`src/sandbox.py:48-60`）。
   `?`、`..`、空格等 git 不接受的输入会被 `_ref_token` 清洗：非法字符换成 `-`，
   连续点折叠成一个，首尾的点和横线去掉，清空则用 `manual`（`src/sandbox.py:34-45`）。
2. **算路径**：`WORKTREE_ROOT / repo.name / branch.replace("/", "-")`
   （`src/sandbox.py:69`）。默认 `WORKTREE_ROOT` 是 `~/.wick/worktrees`，可用
   `WICK_WORKTREES` 覆盖（`src/sandbox.py:19-21`）。所以布局是
   `根目录/仓库名/分支名`（分支名里的 `/` 在目录名里换成 `-`），例如
   `~/.wick/worktrees/wick/wick-issue-7-run-42-attempt-1`。
3. **建树**：如果同一 attempt 的旧路径还在，先删（`src/sandbox.py:72-75`），再
   `git worktree add -b <branch> <path> <base>`（`src/sandbox.py:77`）。

`attempt` 同时进分支名和路径，不是装饰：git 不允许同一个分支同时 checkout 在两个
worktree，且重试不能落在卡住的那次还在编辑的目录里（`src/sandbox.py:49-54`）。
不同 attempt 的路径不同，所以「清理本次残留」不可能删掉别人的工作树。

### 3.2 `sandbox.diff`

`src/sandbox.py:92-100`。先 `git add -A`，再 `git diff --cached <base>`。先 stage
是为了让**未跟踪的新文件**也出现在 patch 里；只跑 `git diff` 会漏掉它们。
文件数/行数统计复用 `eval/run.py` 的 `diff_stats`（`src/sandbox.py:23-25`），避免两套
diff 逻辑算出两个答案。这份 patch 会进 progress 记录，也会成为审批人看到的改动摘要。

### 3.3 `sandbox.prune`

`src/sandbox.py:110-136`。它只删「wick 自己的」worktree：路径必须是
`<root>/<name>`（旧的平铺布局）或 `<root>/<repo>/<name>`（当前布局）两层以内
（`src/sandbox.py:120-123`）。目录名匹配
`wick-issue-<x>-run-<n>[-attempt-<m>]` 时，顺带删掉对应分支
（`src/sandbox.py:127-133`），否则目录没了、分支还在，下次 `worktree add -b` 会撞名。
`remove` 做 `worktree remove --force`、`worktree prune`、`branch -D`
（`src/sandbox.py:83-89`）。命令入口是 `python src/sandbox.py --prune`
（`src/sandbox.py:228-230`）。

### 3.4 为什么是 worktree，不是 stash

这个仓库没有 stash 路径，`sandbox.create` 只调用 `git worktree add`
（`src/sandbox.py:77`）。原因是 worktree 提供了四样 stash 给不了的东西：

1. **独立的 HEAD / index / 工作目录**。`git stash` 只是把未提交改动存起来、把同一个
   工作树还原到 HEAD；它不会产生第二个目录。一次 run 的 hermes 子进程若在主树里跑，
   它编辑的就是你正在开发的那棵树。worktree 让 run 在另一个目录、另一条分支上改，
   主树保持干净（模块开头 `src/sandbox.py:1-8`；自检也在
   `src/sandbox.py:181-184` 断言主树文件没被改动）。
2. **每条 attempt 可以同时存在**。stash 是一个栈，同一时刻只有一个工作树状态；
   attempt 1 卡住时 attempt 2 要接手，需要自己的分支和目录
   （`src/sandbox.py:49-54`、`src/sandbox.py:195-200` 的自检）。
3. **产出是可 review 的目录，而不是一次 pop**。worktree 跑完保留，`diff` 能随时重算，
   人可以进去看文件；清理是显式的 `prune`（`src/sandbox.py:7-8`）。stash 没有分支，
   也没有一个「这次 attempt 的完整树」可以交给审批人。
4. **不碰主树的 index**。`git add -A` 在 worktree 里执行（`src/sandbox.py:95`），
   不会把 run 的临时文件 stage 到主树。

代价是磁盘和 `git worktree` 的簿记：每个 attempt 一份 checkout，且必须显式清理。这个
代价换的是「一次坏 run 不会弄脏主树」和「每次尝试都能单独审」。

---

## 4. 审批闸门：不可逆动作之前的唯一门

### 4.1 `approvals` 表

定义在 `src/db.py:117-128`：

| 字段 | 作用 |
|---|---|
| `event_id` | 这条审批属于哪次事件 |
| `action` | 动作名；生产代码写两种：「提 PR」（`src/agent.py:68`）和发现层的「发现可做」（`src/discover.py:52`） |
| `detail` | JSON：仓库、分支、base、worktree、文件列表、自检结果、attempt 号等 |
| `status` | `waiting`（默认）/ `approved` / `rejected` / `expired`，CHECK 钉死（`src/db.py:126`） |
| `created_at` / `decided_at` / `executed_at` | 何时排队、人何时决定、动作何时执行（成功或失败都写） |

状态机是单向的：`waiting → approved | rejected | expired`。`decide_approval` 只改
`status='waiting'` 的行，改不到就抛错（`src/db.py:463-471`）。`approved` 之后是否
执行过，由 `executed_at` 区分，而不是再加一个状态。

### 4.2 `request_approval`

`src/db.py:421-459`。它做两件容易被忽略的事：

1. **带 claim 的 fence**。worker 调用时传 `worker_id` / `attempts`，插入条件包含
   「事件仍由这次 attempt 持有且仍在 running」（`src/db.py:443-448`）。租约被回收的
   旧 attempt 插不进去，返回 `None`；`agent.py` 收到 `None` 会作废整个结果
   （`src/agent.py:682-685`）。
2. **作废旧审批**。同一条事件来了新的 `waiting` 审批，旧的 `waiting` 会被改成
   `expired`（`src/db.py:453-457`）。attempt N 的分支不是 attempt N-1 的分支；两条都
   能批准就会为同一个修复开两个 PR，这是无人值守下最危险的重复。

### 4.3 `_refusal_reason`：执行前的三道拒绝

`src/worker.py:398-425`。`process_approvals` 只捞 `approved AND executed_at IS NULL`
的行（`src/db.py:475-479`），但「人点过批准」不等于「现在执行还成立」。三个窗口：

| # | 检查 | 代码 | 拒绝理由 |
|---|---|---|---|
| 1 | 事件必须已结束（done/failed；事件不存在也算） | `src/worker.py:409-414` | 审批可能来自一个已被回收的 attempt，而新 attempt 还在跑；此时执行会从旧 worktree 开 PR |
| 2 | 若 `detail.attempts` 存在，必须等于事件当前的 `attempts` | `src/worker.py:416-418` | 批准的是第 N 次尝试的分支，事件却已经到第 N+1 次 |
| 3 | 同一事件不能有更早且已执行的审批 | `src/worker.py:420-424` | 两个 attempt 各批准一次会有两个 PR |

拒绝不是静默跳过：`process_approvals` 会 `mark_executed(error=...)` 并投递一条
「审批 #N 未执行：原因」的消息（`src/worker.py:443-450`）。这样它不会被无限重试，
人也知道为什么没动静。

### 4.4 `process_approvals` → `actions.execute_approval`

`src/worker.py:428-469`。对每一条通过的审批：

1. `actions.execute_approval(detail, worktree)`（`src/worker.py:455`）。
2. `actions` 里先 `commit_and_push`（`src/actions.py:121-147`，调用点
   `src/actions.py:299-304`），再 `open_pr`（`src/actions.py:149-160`，调用点
   `src/actions.py:305-311`）。
3. 成功后 `db.mark_executed(extra={"url": ..., "commit": ...})`
   （`src/worker.py:462-463`，函数在 `src/db.py:483-502`），并把 PR 链接写成一条
   新的 delivery（`src/worker.py:464-466`）。
4. 失败则 `mark_executed(error=str(exc))` 并投递失败消息（`src/worker.py:456-460`）。

`actions.py` 自己不做权限判断，模块开头就写明「The gate is the caller's job」
（`src/actions.py:1-5`）。生产代码里唯一的调用点是 `src/worker.py:455`，而它只遍历
人批准过的行——这条链是单向的。

### 4.5 为什么「自检绿」不等于「直接开 PR」

`run_checks` 全绿（`src/agent.py:283-324`，`all_ok` 在
`src/agent.py:322-324`）只说明「这次改动没把现有 13 项自检弄红」。它**不**说明：

- 改动方向对不对（自检只测已有行为，不测需求）；
- 这个分支该不该进 main（那是人的判断）；
- 失败重试/租约竞态下，这个 worktree 还是不是当前 attempt 的。

所以 `_handle_issue_fix` 的顺序是：自检不绿就 `raise`（`src/agent.py:628-631`）；
绿了且确实有改动，才走到 `request_approval` 写一行 `waiting`（`src/agent.py:650-681`），
然后返回一条「待批准」通知（`src/agent.py:686-689`）；没有改动时只返回「没有改动可以
提 PR」的报告，不写审批（`src/agent.py:638-641`）。整个 `agent.py` 没有 commit / push /
开 PR 的调用；`actions.execute_approval` 只在 `process_approvals` 里被调用
（`src/worker.py:455`），而 `process_approvals` 只处理
`status='approved'`（`src/db.py:475-479`）。把自检绿直接接到 `actions` 上，等于把
「测试通过」当成「人同意」，两个判断被合成一个，闸门就没了。

第 7.1 节把这条再展开一次，因为它是 review 里最常被问混的。

---

## 5. outbox：投递状态机

### 5.1 `deliveries` 表与四个状态

表定义在 `src/db.py:103-115`：

| 字段 | 作用 |
|---|---|
| `event_id` | 哪条事件产生的结果（可为空） |
| `channel` | 目标，默认 `feishu`；完整形式 `平台:chat_id` |
| `body` | 要发的文本 |
| `status` | `queued` / `sent` / `throttled` / `failed`，CHECK 钉死（`src/db.py:113`） |
| `attempts` | 已尝试发送次数 |
| `next_attempt_at` | 下次可尝试时间；`NULL` = 立即可发 |
| `created_at` / `sent_at` | 入队时间 / 成功时间 |

状态机在 `src/outbox.py:51-56` 的 `ALLOWED` 里：

```
queued ──► sent        发送成功
   ├────► failed       重试次数用完，放弃（终态）
   └────► queued       本次失败，安排退避后重试（自环）
throttled ──► queued / failed   仅手改历史行用；drain 不产生、不复活 throttled
sent / failed          没有出边
```

`transition` 会先读当前状态、查 `ALLOWED`，再用 `WHERE id=? AND status=<刚读到的状态>`
更新（`src/outbox.py:132-155`）。如果另一个进程中途改了这行，UPDATE 命中 0 行就抛
「已被其他进程改动」，而不是覆盖。

### 5.2 `drain` 一轮做什么

`src/outbox.py:177-223`：

1. **选出所有 due 的 queued 行**（`src/outbox.py:193-196`）。
2. **先占位再发送**：`claim` 把 `next_attempt_at` 推到 600 秒后，但**不改 status**
   （`src/outbox.py:159-174`、`CLAIM_LEASE = 600` 在 `src/outbox.py:48`）。这样两个
   drain（常驻 worker + 手动 `--drain`）只有一个能拿到这行；另一个看到 0 行就跳过。
   占位者若在发送中崩溃，600 秒后这行自然重新可领，不需要额外的 `sending` 状态。
   代价是投递语义为 at-least-once：`send` 已成功、但 `transition` 写 `sent` 前崩溃，
   600 秒后会再发一次。状态机选择用租约换恢复，不假装 exactly-once。
3. **发送**：`send(body, channel)`（`src/outbox.py:107-128`）。成功就
   `sent` 并写 `sent_at`（`src/outbox.py:221`）。
4. **失败**：`attempts+1`；不到 `MAX_ATTEMPTS` 就转回 `queued` 并设退避时间；到了就
   `failed`（`src/outbox.py:205-220`）。

没有「查当天配额」这一步：投递条数不设日上限（见 5.4）。

### 5.3 重试与退避

- `MAX_ATTEMPTS = 4`（`src/outbox.py:34`）：第 1、2、3 次失败后重试，第 4 次失败转
  `failed`。
- `backoff_delay(n) = min(60 * 2^(n-1), 3600)`（`src/outbox.py:65-67`）：60s、120s、
  240s……上限一小时。`BACKOFF_BASE` / `MAX_ATTEMPTS` 都可被环境变量覆盖
  （`src/outbox.py:34-35`）。
- 失败重试只改 `attempts` 和 `next_attempt_at`，状态仍是 `queued`，所以「queued 但
  还没到点」和「queued 立刻可发」用同一个字段区分，不需要第五个状态。
- 仓库里没有单独的 delivery 重试命令：`cli.py retry` 只作用于 `events`
  （`src/cli.py:326-363`），`deliveries` 没有对应的命令行入口。

### 5.4 没有日条数上限与 `failed` 终态

投递没有每日条数上限（#104）。防刷屏靠事件数：投递由事件结果产生，一个事件最多
两三行（完成通知、已开 PR 等），而事件本身由 `WICK_DAILY_BUDGET` 在领取前卡住。
早先的 `DAILY_LIMIT`（默认 20 条/天）和预算作用在不同东西上，用户看到的症状却都是
「通知没送到」，所以删掉了。`throttled` 仍保留在 `ALLOWED`（`src/outbox.py:51-56`）
和 `deliveries.status` 的 CHECK 约束（`src/db.py:113`）里：库里已有的历史行还能读出，
要处理也能手改；只是 drain 不再产生它，也不再把它自动放回队列。

`failed` 是终态，原因在 `ALLOWED`（`src/outbox.py:51-56`）：

- `drain` 只 `SELECT ... WHERE status='queued'`（`src/outbox.py:193-196`），`failed`
  不会进入候选；
- `ALLOWED["failed"]` 是空集合（`src/outbox.py:55`），`transition` 拒绝任何从
  `failed` 出发的跃迁（`src/outbox.py:144-145`）。

所以状态语义没有歧义：**`queued` 永远意味着「还会再试」，`failed` 永远意味着
「已经放弃」**。如果 `failed` 也能自动重试，一个坏掉的 chat_id 会让 drain 每轮都重试
同一行，既掩盖了配置错误，又永远占着配额。要重发，得由人处理那一行——这正是终态的
意思。

`send` 本身还会把「目标不完整」变成显式错误：裸 `feishu` 在 `hermes send` 下会以 0
退出但什么都不发，所以 `resolve_target` 在缺 `chat_id` 时直接抛错，并说明三种修法
（`src/outbox.py:84-104`）。这条和状态机无关，但少了它，outbox 会以为自己在成功，
实际在黑洞里重试。

---

## 6. 一条事件从入队到投递

实线是自动路径，虚线是人或时间的介入点。每个节点标了状态落在哪张表/哪个函数。

```mermaid
flowchart TD
    SRC["GitHub 轮询 / 手动 enqueue / followup"] -->|"db.enqueue<br/>src/db.py:192"| Q["events<br/>status=pending<br/>dedupe_key UNIQUE"]
    Q -->|"claim_next<br/>src/db.py:259"| R["events<br/>status=running<br/>worker_id · heartbeat_at · attempts+1"]
    R -->|"_start_handler<br/>src/worker.py:591"| W["handler 线程<br/>handle() → agent.run_prompt"]
    W -->|"sandbox.create<br/>src/sandbox.py:63"| WT["worktree<br/>~/.wick/worktrees/repo/branch"]
    WT --> C{"run_checks 全绿？<br/>src/agent.py:283"}
    C -->|"否"| F["finish_event(failed)<br/>src/worker.py:653"]
    C -->|"是，且有改动"| A["approvals<br/>status=waiting<br/>request_approval<br/>src/agent.py:651"]
    C -->|"是，但没有改动"| D["finish_event(done)<br/>+ add_delivery<br/>src/worker.py:642-646"]
    A --> D
    D --> O["deliveries<br/>status=queued"]
    A -.->|"人：cli / 面板 approve / reject<br/>src/cli.py:318"| H{{"人"}}
    H -->|"approve"| P["approvals<br/>status=approved"]
    H -->|"reject"| RJ["approvals<br/>status=rejected<br/>不执行"]
    P -->|"process_approvals<br/>每轮扫描<br/>src/worker.py:428"| X["actions.execute_approval<br/>commit + push + gh pr create<br/>src/actions.py:278"]
    X -->|"mark_executed + add_delivery"| O
    F --> O
    O -->|"outbox.drain<br/>src/outbox.py:177"| DR{"发送成功？"}
    DR -->|"是"| SENT["deliveries<br/>status=sent"]
    DR -->|"否，未满 4 次"| O
    DR -->|"否，第 4 次"| FAIL["deliveries<br/>status=failed"]
```

目标是别的 checkout 时，`run_checks` 返回 `skipped`、`all_ok` 仍为真（`src/agent.py:294-297`），
所以走「是」分支；但审批 detail 会写「未跑」而不是 13/13（`src/agent.py:327-337`）。
`run_prompt` 自己抛错时，`_handle_issue_fix` 会记 `run_error`、仍跑 checks/diff 落 progress，
然后 `raise`（`src/agent.py:587-627`）；`_collect` 对非超时的 `run_error` 标 failed 并投递
失败报告，超时则交给 `_settle_timeout`（第一次重排，第二次 failed；`src/worker.py:650-658`）。

### 6.1 状态落在哪儿

| 步骤 | 落盘 | 代码 |
|---|---|---|
| 入队 | `events` 新增一行，`pending` | `src/db.py:192-217` |
| 领取 | `events.status=running`、`worker_id`、`heartbeat_at`、`attempts+1` | `src/db.py:279-287` |
| 运行中续租 | 每 30s 更新 `events.heartbeat_at` | `src/worker.py:472-489` |
| 跑完（有改动、自检绿） | `approvals` 新增 `waiting` 行 | `src/agent.py:651-681`，`src/db.py:421-459` |
| 事件结束 | `events.status=done`，`deliveries` 新增 `queued` | `src/worker.py:642-646` |
| 人批准 | `approvals.status=approved`、`decided_at` | `src/cli.py:298-315`，`src/db.py:463-471` |
| 执行批准动作 | `approvals.executed_at`、`detail.url/commit` | `src/worker.py:462-463`，`src/db.py:483-502` |
| 发送 | `deliveries.status=sent`、`attempts`、`sent_at` | `src/outbox.py:221` |

### 6.2 人在哪一步进来

主路径上只有两个人工入口：

1. **派活**（可选）：`python src/cli.py enqueue --title ...` 写一条 `manual` 事件
   （`src/cli.py:380-419`）。不派活时，事件来自 GitHub 轮询或 followup。
2. **批准/拒绝**（不可省，且只对要开 PR 的修复）：`python src/cli.py approve <id>` /
   `reject <id>`（`src/cli.py:318-323`），或面板的 `POST /approvals/<id>/approve|reject`
   （`src/server.py:173-185`、`src/server.py:292-298`）。两条路都只调
   `db.decide_approval`，不改别的东西。`reject` 只是让行变成 `rejected`，
   `approved_undone` 不会捞它；`approve` 之后 worker 下一轮
   `process_approvals` 才执行。

另外两条人工支路不在主路径上：`cli.py retry` 把 `done/failed` 的事件放回 `pending`
（`src/cli.py:326-363`），`sandbox.py --prune` 清理保留的 worktree
（`src/sandbox.py:228-230`）。它们不改变上面这张图的含义。

---

## 7. 两个最容易在 review 里问混的问题

### 7.1 「自检绿」和「能否开 PR」是两件事

把它们画成一条链，正确的读法是：

```
run_checks 全绿 ──► 可以写 waiting 审批（有改动时）──► 人 approve ──► process_approvals ──► PR
                    （src/agent.py:628-681）        （src/cli.py:318） （src/worker.py:428）
```

四个检查点，缺一不可：

1. **自检是前置条件，不是授权**。`_handle_issue_fix` 在 `not checks["all_ok"]` 时
   直接 `raise`（`src/agent.py:628-631`），全绿才继续；继续后仍只写
   `request_approval(..., "提 PR", ...)`（`src/agent.py:650-681`）。
2. **`agent.py` 没有开 PR 的代码路径**。`commit_and_push` / `open_pr` 定义在
   `src/actions.py:121-160`，生产调用点只有 `src/worker.py:455` 的
   `actions.execute_approval`。
3. **`process_approvals` 只处理人批准过的行**。它遍历
   `db.approved_undone(conn)`（`src/worker.py:439`），SQL 是
   `status='approved' AND executed_at IS NULL`（`src/db.py:477-479`）。`approved` 只
   能由 `decide_approval` 写入（`src/db.py:463-471`），而 CLI 的 `_decide` 只在行仍是
   `waiting` 时调用它（`src/cli.py:298-315`）。
4. **即使批准了，执行前还要过 `_refusal_reason`**（`src/worker.py:398-425`），防止
   旧 attempt 的审批在新 attempt 上执行。

所以「13/13」只说明第 1 步通过。把第 1 步直接接到 `actions`，等于让人工批准这一步
消失；这不是效率优化，是拆掉闸门。另一个容易忽略的点：13 项自检是**本仓库**的清单
（`src/agent.py:46-59`）；如果 run 的目标是别的 checkout，`run_checks` 会返回
`skipped` 并在审批 detail 里写「未跑」，而不是假装 0/0 通过
（`src/agent.py:294-297`、`src/agent.py:327-337`）。

### 7.2 心跳、phase、预算：三个不同的问题

它们都跟「健康」有关，但回答的是三个不同的问题，写在不同地方，也有不同的后果。

| 问题 | 信号 | 谁写 / 存在哪 | 谁读 / 阈值 | 超时/异常意味着什么 |
|---|---|---|---|---|
| **进程活着吗** | `worker:heartbeat` | `write_heartbeat()`，常驻循环每轮开头写一次，长跑期间由 `_tick` 补拍（`HEARTBEAT_INTERVAL / 2` = 15s 一拍），`meta` 表；值是 `worker_id\|mode\|时间`（`src/worker.py:241-248`、`src/worker.py:67`、`src/worker.py:824-831`） | `cli.py status` 的 `_worker_line`（`src/cli.py:108-125`）；`HEARTBEAT_STALE = 60`s（`src/worker.py:71`） | 超过 60s 没更新显示 `STALE`，措辞是「可能已死」——没有进程检查，挂起的机器和被杀进程看起来一样 |
| **它在动吗** | `worker:phase` | `set_phase()`；fix 路径按 claim/prompt/checks/approval/done 依次写（跳过的阶段不写），analyze 路径只有 claim/prompt/done；`meta` 表（`src/worker.py:274-287`、`src/worker.py:78`、`src/db.py:131`） | `cli.py` 的 `_phase_line`（`src/cli.py:128-151`）；`warn_if_stalled`（`src/worker.py:330-356`）；阈值 `PHASE_TIMEOUT`（`src/worker.py:86`），prompt 取 `FIX_TIMEOUT/2`（`src/worker.py:359-369`） | 只记一条 warning，**不杀、不降级**；代码注释记录过 22 分钟仍在编辑的真实 run，半自动判死会误杀 |
| **今天还能不能干** | `budget_state()` | 不新增键，按需从 `events.cost_usd` 汇总（只算 done/failed 行）；`db.spend_since` + `db.day_cutoff`（`src/worker.py:205-219`、`src/db.py:348-375`） | `run_once` 在 `claim_next` 前读（`src/worker.py:761-768`）；默认上限 2 USD（`src/worker.py:93`），可用 `WICK_DAILY_BUDGET` 改 | 只停止**新领取**；已开始的 run 继续跑完并记账，所以当天总额可能超过上限；本地零点自动恢复 |

还有一个最容易被「心跳」这个词带偏的东西：**`events.heartbeat_at` 是租约，不是进程
心跳**。它由 `_renew_lease` 每 30 秒续一次（`src/worker.py:472-489`），超过
`LEASE_SECONDS = 90` 没续就被 `requeue_stale` 收回（`src/db.py:379-402`）。进程心跳
回答「worker 还在吗」，租约回答「这条事件还归这个 attempt 吗」；两者写在不同地方
（`meta` vs `events`），失败后果也不同：前者只是显示 stale，后者会让事件被另一个
worker 接手。

一个实现细节：`write_heartbeat()` 在 `serve()` 外层每轮开头调用（`src/worker.py:839`），
而 `run_once()` 在还有 handler 时不会返回（`src/worker.py:753-776`）。所以长跑期间的
补拍不能靠外层循环：`_tick` 挂在 `on_tick` 上（`src/worker.py:824-831`、`src/worker.py:872`），
按 `HEARTBEAT_INTERVAL / 2`（15s）节流，所以 handler 跑多久都不影响心跳的新鲜度——年龄
停在 `0..15s` 内，远小于 `HEARTBEAT_STALE`。`worker:phase` 的 `since` 不跟着更新，它的
年龄照常增长——「进程活着」和「事件在动」因此是两个能分开读的信号（#83）。

---

## 8. 定时器与记忆：另外两个原语

前五节按运行顺序讲了事件、worker、sandbox、审批、投递。定时器和记忆没有单独的模块，
它们是 `events` 表和 `progress.py` 上的两小块；这里补上，五原语才算都落到代码。

### 8.1 定时器：`due_at`，不是 cron

- **字段**：`events.due_at`（`src/db.py:82-86`），与 `db.now()` 同一种 UTC、秒精度、
  `+00:00` 布局；`NULL` = 立即到期（老行全是 NULL，行为不变）。
- **领取**：`claim_next` 的 WHERE 是
  `status='pending' AND (due_at IS NULL OR due_at <= ?)`（`src/db.py:272`）。到点前
  这条事件对 worker 不可见，所以「两小时后回来」就是一条普通事件，不是另一个调度器。
- **人**：`python src/cli.py schedule <ISO 时间> <做什么>`（`src/cli.py:365-372`），
  写一条 `source_type='followup'` 的事件；同一时间 + 同一说明靠去重只入一条。
- **agent**：fix / analyze 模板的输出槽 `下次跟进：<ISO 时间> <做什么>`，run 结束后
  `agent._queue_followup` 解析并调用 `db.schedule_followup`（`src/agent.py:490-506`）。
  时间非法或已过期只记 warning，不会让一次成功的 run 失败。
- **边界**：没有 cron、时区表、优先级。要周期任务，就在每次执行时再排下一次。

### 8.2 记忆：`progress.py` 把上一轮带到下一轮

- **目录**：`WICK_PROGRESS_DIR` 或 `~/.wick/progress`（`src/progress.py:78`），在仓库
  和 worktree 之外。原因是 worktree 是一次性的，写进去的记忆会随 attempt 一起消失
  （`DECISIONS.md` #14）。
- **两个文件**：`index.md` 一行一个在途任务；`<task_id>.md` 是 append-only 的轮次
  记录（verdict / files / checks / leftover / patch / report）。任务结束后它从索引里
  消失，文件保留。
- **注入**：`progress.load(task)` 返回索引和本任务最近 `TASK_BLOCKS = 6` 轮
  （`src/progress.py:250`、`src/progress.py:67`）；fix 路径在
  `src/agent.py:615-616` 把它交给 prompt。
- **已经告诉过用户什么**：`progress.past_deliveries(conn)` 从 `deliveries` 表取最近
  `PAST_DELIVERIES = 20` 条 `sent` 投递的**首行**（按 `sent_at` 倒序，渲染成本地
  `MM-DD HH:MM`），两条路径都把它作为 prompt 的「最近已经告诉过用户的事」一段注入
  （#148）。排队中和失败的投递不算——用户没收到，就不算说过。
- **落盘**：run 结束时 `progress.append(...)`（`src/progress.py:201`，调用点
  `src/agent.py:650`）。写带 claim fence：租约换了就拒绝写，旧 attempt 的结论不会
  覆盖新 attempt 的。
- **恢复点**：上一轮**已完成**的记录。`kill -9` 丢掉的是那一轮还没 append 的部分，
  不是整个任务历史。

---

## 附：行号怎么维护

本文的行号是快照：写的时候逐条用 `grep -n` 定位函数、用 `sed -n` 读上下文核对过。
行号会随代码漂移；引用对不上时以函数名和表名为准，重新 `grep`，不要相信本文的行号。
