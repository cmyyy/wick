# Looping 检测设计（提案，待确认）

状态：这是 [#52](https://github.com/cmyyy/wick/issues/52) 剩下的 **Looping** 一半。phase 那一半已经由 #80（`2e2fb46`）合入，`worker:phase`、`cli.py status` 的 `STALLED` 行都在跑。按 issue 的完成标准，这份文档只出设计，人确认之后再动代码。

---

## 0. 结论

1. **wick 的租约心跳不携带进度。** `_renew_lease` 是无条件每 30 秒续一次（`src/worker.py:475-492`），只要 handler 线程还活着，`events.heartbeat_at` 就永远新鲜。所以「心跳新鲜」在 wick 里不是「在干活」的证据，而是「线程还没退出」的同义词。
2. **一次 run 内部的循环，用现有信号测不出来。** phase 只有五个阶段（`src/worker.py:79`），`prompt` 占了几乎全部墙钟时间；agent 在 `prompt` 里反复调同一个工具，和它正常读代码、改文件，从外面看完全同形。已有的 `warn_if_stalled`（`src/worker.py:331-357`）只能报「这个阶段很久没变」，不能报「在转圈」。
3. **能测的是 run 之间的重复。** 崩溃后的自动回收、超时重试、同一事件反复投递、agent 自己排 followup 形成的链——这些都有时间戳或计数器。建议把 Looping 拆成「跨 run 重复率」，先做只读计数和告警；另加一条**不依赖阈值分布**的硬上限，堵住 `requeue_stale` 的无界重试。

---

## 1. 先校正 issue 里的两个前提

### 1.1 `attempts` 不会在同一个 attempt 里增长

issue 列了一个候选判据：「同一个 attempt 里 `attempts` 涨得异常快」。这个说法在数据模型上不成立。

`attempts` 只在 `claim_next` 里 `attempts=attempts+1`（`src/db.py:279-287`），一次 attempt 一旦被领走，它的 `attempts` 就是常量；要涨只能等这次 attempt 结束、事件回到 pending、下一次 claim。所以能观察的不是「同一个 attempt 内的增速」，而是**跨 attempt 的频率**。`cli.py retry` 也明确保留 `attempts`（`src/cli.py:326-363`），它不会因为人手动重排而清零。

### 1.2 `MAX_ATTEMPTS=2` 没有堵住所有跨 run 重试

issue 的评论里写「`MAX_ATTEMPTS=2` already stops the cross-run case from running away」。这半句只对**超时**成立。

- `_settle_timeout` 在 `attempts >= MAX_ATTEMPTS` 时判 failed（`src/worker.py:569-591`），`MAX_ATTEMPTS = 2`（`src/worker.py:55`）。
- 但 `requeue_stale`（`src/db.py:379-402`）**不看 attempts**，只要租约过期就无条件放回 pending。它被调用的地方有三处：启动时（`src/worker.py:799`）、有 handler 在飞时（`src/worker.py:762`）、空闲时（`src/worker.py:874-878`）。

所以一个「每次被领走就崩溃 / 挂起」的事件可以无限循环：claim → 心跳停 → 租约超过 `LEASE_SECONDS=90`（`src/db.py:70`）→ 下一次 `requeue_stale` 把它放回 pending → attempts+1 → 再 claim。`MAX_ATTEMPTS=2` 管不到这条路径。这是真正会「跑飞」的 looping，也是本设计里唯一建议**自动停**的地方。

---

## 2. 现有信号能回答什么

| 信号 | 存在哪 / 谁写 | 有进度含义吗 | 能否判 Looping |
|---|---|---|---|
| 租约心跳 `events.heartbeat_at` | `_renew_lease` 每 30s 写（`src/worker.py:475-492`） | 没有，无条件续租 | 不能。它只证明 handler 线程没退出 |
| 进程心跳 `worker:heartbeat` | `write_heartbeat` 每个常驻循环写（`src/worker.py:241-248`） | 没有 | 不能。它只证明 worker 进程没死 |
| phase `worker:phase` | `set_phase` 在阶段切换时写（`src/worker.py:275-287`） | 有，但只有五次 | 只能报「这个阶段很久没变」，分不出循环和正常长跑；而且它是**单个 meta 键**，`MAX_HANDLERS=3` 时三个 handler 会互相覆盖，只反映最后一个写者（`src/worker.py:54`、`src/worker.py:78`） |
| `events.attempts` | `claim_next` 每次领取 +1（`src/db.py:279-287`） | 是重试次数，不是进度 | 能看总数，不能看「每小时几次」——没有每次 claim 的时间戳 |
| `deliveries` 行 | `add_delivery` 写入，带 `created_at` 和 `event_id`（`src/db.py:103-115`、`src/db.py:408`） | 是输出，不是进度 | 能判「同一事件反复产出结果」，不能判 run 内部循环 |
| `events` 的 `source_type='followup'` | `_queue_followup` → `schedule_followup`，带 `created_at`（`src/agent.py:490-506`、`src/db.py:236-255`） | 是下一轮任务，不是当前进度 | 能判「agent 自己排自己的链」是否过快 |
| usage（`api_calls` / `total_tokens` / `cost_usd`） | `run_prompt` 在 run 结束后读账本（`src/agent.py:201-248`），`_record_usage` 在结束时写（`src/agent.py:185-198`、`src/agent.py:622`） | 有，但只在结束时 | 不能。run 进行中看不到 |
| progress 文件 | `progress.append` 在 run 结束时写（`src/agent.py:650-653`） | 有，但只在结束时 | 不能 |

**直接回答 issue 的第一个候选判据**：「同一 `source_id` 在 1 小时内被处理超过 N 次」现在算不出来。`dedupe_key = sha256(source_type:source_id)` 是 UNIQUE（`src/db.py:78`、`src/db.py:143-145`），同一个 `(source_type, source_id)` 只有一个事件；而 `attempts` 是终身累计，没有每次 claim 的时间。要算「每小时领取几次」，必须新增一条 claim 时间记录。

---

## 3. 判据与阈值

### 3.1 L1：run 内部的循环——不假装能测

在现在的架构里，wick 拿不到 agent 的 tool-call 流：`run_prompt` 用 `subprocess.run`，stdout 在进程结束时才一次性拿回（`src/agent.py:222`）；phase 只在五个边界上写。硬要测就得让 agent 每走一步上报一次（例如每 N 个工具调用写一次 `wick step`），那是给 prompt 和 CLI 加新契约，属于另一条 ticket，不该混进 #52。

所以 L1 的结论是：**没有判据**。`warn_if_stalled` 已经是这个方向上最便宜的近似，继续保留它的语义（只展示、不杀），不要把它改名叫 Looping。

### 3.2 L2：跨 run 的重试——推荐主判据

新增一张很小的 append-only 表，记录每次领取：

```sql
CREATE TABLE event_claims (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   INTEGER NOT NULL REFERENCES events(id),
    attempt    INTEGER NOT NULL,
    claimed_at TEXT NOT NULL,
    outcome    TEXT NOT NULL DEFAULT 'running',  -- running / done / failed / timeout / stale
    UNIQUE(event_id, attempt)
);
CREATE INDEX idx_claims_event_time ON event_claims(event_id, claimed_at);
```

- `claim_next` 插入一行 `running`（`src/db.py:279-287`）。
- `finish_event` 把这次 claim 改成 `done` / `failed`（`src/db.py:308-325`）。
- `_requeue_attempt` 改成 `timeout`（`src/worker.py:549-566`）。
- `requeue_stale` 改成 `stale`（`src/db.py:379-402`）。

这样「同一事件 / 同一 `source_id` 一小时内领取几次」就是一条按 `event_id` 分组的 `COUNT(*)`，不需要扫 `events.updated_at` 猜。

**阈值（暂定，先只告警）**：

| 条件（60 分钟窗口） | 数值 | 依据 |
|---|---|---|
| 同一 `event_id` 的 claim 次数 | `>= 3` | 正常自动路径最多 2 次：第一次 + 超时重试一次（`MAX_ATTEMPTS=2`）。第 3 次意味着至少有一次人工 retry 或 stale 回收 |
| 同一 `event_id` 的 `stale` 次数 | `>= 2` | 一次 stale 是正常崩溃恢复（`LEASE_SECONDS=90`，`src/db.py:70`）；一小时内两次说明它在反复死 |
| 同一 `event_id` 的 claim 次数 | `>= 5` 或 `stale >= 3` | **这一条是自动停，不是告警**。见 §4.2 |

「`5 次`」不是从数据里算出来的，是从代码上界推的：1 次正常 + 1 次超时重试 + 1 次人工 retry + 1 次崩溃恢复 = 4 次；第 5 次仍在同一条事件上，已经没有新的成功路径，只有成本。等有真实分布后再调。

> 为什么现在就能定这条硬上限：它堵的是**无界重试**，不是「agent 看起来很慢」。`MAX_ATTEMPTS=2` 已经在超时路径上做了同一件事（第一次重排、第二次终止，`src/worker.py:569-591`）；`requeue_stale` 缺的正是这条对称的边界。它不需要等 Looping 的分布数据。

### 3.3 L3：跨事件的输出重复——次要判据，只告警

这两条不需要新表，现有字段就够：

| 条件（60 分钟窗口） | 数值 | 依据 |
|---|---|---|
| 同一 `event_id` 的 `deliveries` 行数 | `>= 4` | 一次正常事件最多 2 条投递：完成通知（`src/worker.py:649`）+ PR 链接（`src/worker.py:467-469`）；超时重试那条不投递（`src/worker.py:576`）。4 条意味着至少多跑了一轮 |
| 新建的 `source_type='followup'` 事件数 | `>= 12` | 一次 run 最多排一个 followup（`src/agent.py:490-506`）。12 条/小时 = 每 5 分钟一条，和 GitHub 轮询间隔 `GITHUB_INTERVAL=300`（`src/worker.py:48`）同速；比源变化还快的自排链值得看一眼 |

L3 只告警，不自动停。理由：投递多和 followup 多都可能是人手动操作或正常的长任务，不足以证明循环。

---

## 4. 检测到之后做什么

三种动作分开，默认只有第一种：

| 动作 | 触发 | 范围 |
|---|---|---|
| **报警** | L2 / L3 的阈值命中 | 所有判据，默认行为；只写日志和 `status` 行，不改事件状态 |
| **停** | `requeue_stale` 的硬上限（累计 5 次 claim 或 60 分钟 3 次 stale） | 只停自动回收，不杀正在跑的 handler；人可 retry |
| **降级** | 可选，`WICK_LOOP_GUARD=quarantine` 且连续两个窗口超阈值 | 只停该来源的新领取；默认关 |

### 4.1 默认：只告警，不改状态

- 把窗口计数挂在 `serve()` 的 `_tick` / `on_tick` 上，每个 drain pass 读一次（和 `_deliver` 同一层，`src/worker.py:824-831`）。不要挂在 `serve()` 的外层循环：handler 在飞时 `run_once` 不返回，外层检查会被长 run 挡住。
- 同一条 `(判据, event_id, 窗口)` 只打一条 warning，和 `_stall_announced` 的做法一致（`src/worker.py:324-328`）——每轮重复同一行是噪音。
- `cli.py status` 加一行 `loop`，只在有命中时出现，例如：
  `loop  事件 #25 60 分钟内领取 3 次（阈值 3），stale 回收 2 次`
- 不 kill、不 requeue、不改 `events.status`。和 phase 的 `STALLED` 保持同一个立场：**疑似循环是观察结果，不是判决**。除了 §4.2 的硬上限，`_handler_budget()`（5160s，`src/worker.py:506-525`）和 `MAX_ATTEMPTS` 仍是原有的终止路径。

### 4.2 唯一自动停：自动 stale 回收的硬上限

在 `requeue_stale` 里加一条分支：当这次 reclaim 会让该事件的累计 claim 次数达到 `MAX_CLAIMS=5`，或 60 分钟内 stale 次数达到 3，**不再放回 pending**，而是 `failed` + 一条投递，文案说明「自动回收达到上限，可能是崩溃循环；确认要再试请 `cli.py retry`」。

- 只作用于**自动**路径。`cli.py retry` 不经过 `requeue_stale`，人仍然可以把 failed 事件放回 pending（`src/cli.py:326-363`）。
- 不杀正在跑的 handler。停在「下一次回收」这个边界上，正在跑的子进程按 agent 自己的超时结束，晚到的写会被 fence 挡掉（`src/db.py:319-323`）。
- `requeue_stale` 在 `db.py` 里，只负责改状态和写 `error`；投递由调用它的 worker 统一做，保持 `db.py` 不发消息的边界。
- 为什么只停这一种：它是唯一有「无界」证据的 looping，且停下来的代价是可逆的（人可 retry）。L2 的 3 次阈值、L3 的投递/followup 阈值都只是告警，不自动停。
- `event_claims` 一行一次领取，量很小；超过 30 天的行可以在空闲时清掉，第一版不清理也可以接受（按当前事件量，一年也到不了几千行）。

### 4.3 降级（可选，默认关）

如果后续数据表明某个 `source_type` / `source_id` 在连续两个窗口都超阈值，可以加一个可选的隔离：

- 环境变量 `WICK_LOOP_GUARD=quarantine` 才启用，默认关。
- 只停止**新领取**该来源，不动正在跑的 handler，不动其他来源。
- 隔离写成 meta 键，带过期时间（例如 1 小时），到期自动恢复；人也可以手动清。
- 这和预算闸门（只停新领取，`src/worker.py:764-769`）是同一个动作模型，不新增「杀」的语义。

---

## 5. 为什么阈值先标「暂定」

issue 的讨论里已经说过：现在没有数据，拍一个阈值和当初拍日预算是同一个错误。所以这份设计把两件事分开：

- **不需要数据的**：`requeue_stale` 的硬上限。它堵的是无界重试，边界从 `MAX_ATTEMPTS=2` 对称推出来，可以随代码一起上。
- **需要数据的**：3 次/60 分钟、2 次 stale、4 条投递、12 条 followup。这些先只用于日志和 `status` 文案，不触发任何自动动作。建议先积累 7 天或至少 20 条完成事件，再看分布决定是否真的告警、是否启用隔离。
- 阈值放在 `worker.py` 的常量里，允许环境变量覆盖（例如 `WICK_LOOP_CLAIMS_PER_HOUR`），改数值不需要改逻辑。数值本身不进 `DECISIONS.md`，除非人确认。

---

## 6. 分阶段

| 阶段 | 做什么 | 是否依赖数据 | 验收 |
|---|---|---|---|
| 1 | `event_claims` 表 + `claim_next` / `finish_event` / `_requeue_attempt` / `requeue_stale` 写 outcome；`requeue_stale` 的硬上限 | 否 | 自检：同一事件连续 stale 3 次后变 failed，且投递一条；人工 retry 仍能放回 |
| 2 | 60 分钟窗口查询 + `serve()` 告警（每窗口一次）+ `cli.py status` 的 `loop` 行 | 否，阈值暂定 | 真 DB 插入 3 次 claim / 4 条 delivery，`status` 出现 `loop` 行；事件状态不变 |
| 3 | 7 天后按分布调阈值；确认后才考虑 `WICK_LOOP_GUARD=quarantine` | 是 | 人确认 |
| 单独 ticket | run 内 step 信号（agent 每 N 步上报），才能真正区分「在干活」和「在转圈」 | — | 不属于 #52 |

---

## 7. 不做什么

- 不把 `warn_if_stalled` 改名成 Looping。phase 不变可以是循环，也可以是 #25 那种 22 分钟的真实编辑。
- 不 kill 子进程。worker 拿不到 pid（`run_prompt` 用 `subprocess.run`，`src/agent.py:222`），看门狗也只放弃等待（`src/worker.py:665-696`）。
- 不全局暂停。循环是单事件 / 单来源的问题；全局停会把无关任务一起饿死。预算闸门已经管全局花费。
- 不扫 hermes 的 transcript 或工具日志。那是 Hermes 内部格式，不是 wick 的稳定接口。

---

## 8. 待确认

1. 接受「run 内循环现在测不出来，先不假装测」这个边界？
2. 接受主判据用 `event_claims`（每次领取一行）+ 60 分钟窗口，而不是从 `attempts` 猜？
3. 接受唯一自动停只作用于 `requeue_stale`（累计 5 次或 1 小时 3 次 stale），人工 retry 仍可复活？
4. 3 次 claim / 2 次 stale / 4 条 delivery / 12 条 followup 这四个暂定阈值，是先只告警，还是现在就要其中某一条自动降级？
5. 是否同意先积累 7 天 / 20 条完成事件的数据，再决定是否启用 `WICK_LOOP_GUARD=quarantine`？
