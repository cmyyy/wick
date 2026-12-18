# wick 可靠性验收（D9 / issue #6）

实测生成：2026-12-18 08:52（本机实跑，非 agent 自报）。每条数字都能用第三列的复现命令重新跑出来。

| 验收项 | 实测值 | 判定 | 复现命令 |
| --- | --- | --- | --- |
| 重复处理率 0（同一事件灌 3 次） | events=1 行（status=done，attempts=1），deliveries=0 条，digest 待发=1 条，实际发出=0 次（投递口径：deliveries 行 或 meta outbox:digest_pending 里该 event 的条目（progress 先攒着，digest drain 后才计实际发出）） | ✅ 通过 | `python eval/reliability.py --dup` |
| 崩溃恢复（kill /F 后重跑、不重复投递） | 最终 status=done，attempts=2（1 次被 kill + 1 次重跑），deliveries=0 条，digest 待发=1 条，实际发出=0 次（投递口径：deliveries 行 或 meta outbox:digest_pending 里该 event 的条目（progress 先攒着，digest drain 后才计实际发出）） | ✅ 通过 | `python eval/reliability.py --crash` |
| 假死恢复（不重启，3 分钟内放回 pending） | observed latency ≥200s（灌入后 200s 窗口用满，状态一直是 running，本窗口没观察到回收/完成）；心跳年龄在 2.2–22.3s 之间反复归零（每 30s 续一次，租约 90s），从未被回收，事件没回到 pending | ⚠️ **已知上限** | `python eval/reliability.py --zombie` |
| 闭环成功率 | 72/84 ｜a 段 = 该事件有过 approval 行（decided_at IS NOT NULL）；b 段 = 批准后 executed_at 非空且 detail.execution_error 为空，且 PR 已开（主判据 approvals.detail.url 非空，mark_executed 写入；无 url 时回退看meta outbox:digest_pending 里的「已提 PR：http」；不再依赖 deliveries 表）；分子 = a 且 b 都成功；分母 = 有过 approval 的 fix 事件数；只读分析不进样本；无自动重试（定义见 README，issue #29） | 已测 | — |
| 投递误报率 ≤20% | 9/88 = 10.2%（口径：按 approvals 驳回率（rejected / approvals 总行数），不是前 20 条人工标注） | ✅ 达标 | — |

## 假死恢复：为什么 3 分钟做不到（计算过程）

这条已按 DECISIONS 17 降级为**已知上限**（不在 wick 内部解决）。不是「预算比 3 分钟长一点」，是这条路径根本不存在。算一遍：

1. 续租没有上限：`worker._renew_lease` 是 `while not stop.wait(HEARTBEAT_INTERVAL)`，`HEARTBEAT_INTERVAL=30s`，只要进程活着就一直续。心跳年龄因此永远落在 [0,30)s 内。
2. 回收条件是心跳 **< now-90s**（`db.requeue_stale`）。年龄永远 < 30s，所以 `requeue_stale` 对卡死的事件永远命中 0 条 —— 实测区间见上表（由 check_zombie 采样算出，不是常量），一次都没逼近 90s。
3. `requeue_stale` 现在确实有人调（#26 第一步：handler 跑在主线程之外的线程上，主线程在等它的时候每个 tick 都调一次，`worker.run_once`）。但没人能收：那个 attempt 的心跳线程跟着它一起活着，心跳一直新鲜，回收条件永远不满足。
4. 兜底是子进程超时：analyze 路径 `DEFAULT_TIMEOUT=900s`，fix 路径 `FIX_TIMEOUT=1500s`（外加 12 × `CHECK_TIMEOUT=300s` 的自检）。#26 之后超时的终点按 `attempts` 决定（`worker._settle_timeout`）：第一次回 `pending` 重试，第二次才 `failed`。所以卡死的事件会自己回来 —— 但要 15/25 分钟，不是 3 分钟。

结论：**3 分钟回收 = 0 次**。这条口径要成立需要两件事，成本差一个量级：一是**进度信号**（心跳带 phase，才能区分「慢」和「死」）—— 贵；二是**机制**（handler 跑独立线程、主线程继续消费、超时按 attempts 决定终点）—— 便宜，且顺带解决队头阻塞。两者都在 #26：**第一步已落地，第二步没有**。所以上表这条仍是已知上限，但它现在只意味着「卡死的那条自己要 15/25 分钟才回来」，不再意味着「整条队列陪它停摆」—— 后者由 `worker.py --selftest` 的「卡死不再堵队列」挡住。

另外记一笔：编排者 ticket 里写的「预算 = `FIX_TIMEOUT + 4×CHECK_TIMEOUT`」在代码里不存在，证据：

```bash
$ grep -rn "FIX_TIMEOUT + 4" src/
（无输出）
```

#26 第一步之后 `src/worker.py` 里确实有了一个预算，但公式不是那个：`FIX_TIMEOUT + len(CHECKS)×CHECK_TIMEOUT + 60`（`worker._handler_budget`，12 条自检 = 5160s）。它量的是「合法 run 的最坏情况」，用来判断一个 attempt 是不是卡死了，**不是** 3 分钟口径的预算 —— 拿它当 3 分钟的依据是另一回事。

## 口径与计算（供复核）

- 租约：`db.LEASE_SECONDS = 90`s，worker 每 30s 续租一次（`worker.HEARTBEAT_INTERVAL`）。
  崩溃后的回收延迟上界 = 最后一拍 + 租约 = **≤120s**（心跳每 30s 一拍），不是 kill 的瞬间，且前提是有人把 worker 再起来。
- 崩溃恢复：假 hermes 卡住 → `taskkill /F /T` → 心跳停在最后一拍 → 重启的 worker 在
  `serve()` 启动和每次空闲时调用 `db.requeue_stale()`，租约过期后把行放回 `pending`，
  第二次尝试用会立刻返回的假 hermes 跑完 → `done`。
  投递口径（#147 之后）：一次结果的投递 = `deliveries` 行 **或** meta `outbox:digest_pending`
  里该 event 的条目（progress 先攒着）；`sent_count` 只算真正发出去的，digest drain 后才计。
  注意「投递仍 1 条」有一半是**结构性保证**：`add_delivery` 在 `handle()` 返回之后才调用，
被 kill 的 attempt 根本没机会写投递。fence 本身（旧 attempt 晚到被拒）由 `db.py` 的 selftest 覆盖，
**本演练没有覆盖它**。
- 假死恢复：见 `--zombie` 输出；仍然没有「续租预算」，卡死的 attempt 会一直持有租约，直到 `worker._handler_budget`（5160s）到期后主线程放弃等待、按 attempts 放回 pending，或者子进程自己超时（900s/1500s）。两种情况都远在 3 分钟之外。
- 重复灌入：`events.dedupe_key` 是 `UNIQUE` + `INSERT OR IGNORE`，三次 enqueue 只有第一次落行。
  投递口径同崩溃恢复：`deliveries` 行 或 meta `outbox:digest_pending` 里该 event 的条目；
  analyze 演练的结果是 progress，停在 digest 待发，所以实际发出 0 次（drain 后才计）。

```sql
-- 任意时刻自查（把 wick.db 换成你的库）
SELECT id, source_type, source_id, status, attempts, heartbeat_at FROM events ORDER BY id;
SELECT event_id, COUNT(*) FROM deliveries GROUP BY event_id HAVING COUNT(*) > 1;  -- 空 = 没有重复投递
SELECT key, value FROM meta WHERE key='stats:stale_requeued';
```
