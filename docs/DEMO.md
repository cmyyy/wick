# 三分钟演示：一条 issue 进来，一次批准出去

这是一份**拍摄清单**，不是宣传稿。三分钟只证明三件事：

1. **业务闭环**：GitHub issue → `events` → 一次 run → `approvals` 停下来 → 人批准 → PR 链接进 `deliveries`。
2. **可靠性**：run 到一半杀掉 worker → 重启 → 同一条事件按租约重跑，只投递一次。
3. **自我进化**：这个仓库近期的 PR 是 wick 在自己的 `events` 表上派活、自己开的；但改什么、审 diff、合并 PR 仍由人决定。

录屏文件不入库。这份文档是可复现的拍摄脚本；末尾是 2026-12-07 的排练记录，命令和输出都是真的（模型调用用替身替换的部分单独标注）。

---

## 1. 录制前（不占三分钟）

### 1.1 环境

- 仓库 clone 在本地，`cd` 到仓库根目录。
- `python src/agent.py --checks` 全绿（当前 13 项，本机约 31 秒）。
- `gh auth status` 是 `✓ Logged in`；`hermes` 在 PATH 上。
- 投递目标已配好（`FEISHU_HOME_CHANNEL` 或 `WICK_SEND_TARGET`），否则最后一段没有 PR 链接可指。
- 录屏：1920×1080，终端字号 ≥ 16，深色主题。浏览器和终端各占一半；终端里不要留无关历史。

### 1.2 准备一条 issue

**不要现场开 issue。** 提前在 `cmyyy/wick` 开一条只改 `.md` 的小 issue（例如「把 README 里某个过时的数字改掉」），并在彩排里跑一遍，确认本机能在一分钟内出审批。模型速度不可控；如果这条 issue 超过 60 秒还没到 `approvals`，换一条更小的，不要在现场等。

记下 issue 编号，下面用 `<N>` 表示。

### 1.3 三个窗口

| 窗口 | 内容 |
|---|---|
| 终端 A | 常驻 worker：`python src/worker.py --repo cmyyy/wick --github-interval 10` |
| 终端 B | `python src/cli.py status` / `approvals` / `approve`，以及 `eval/reliability.py` |
| 浏览器 | `python src/cli.py panel` 打开的面板 |

`--github-interval 10` 只是为了让演示不用等默认的 5 分钟轮询；真实常驻用默认值。

### 1.4 时间轴

| 时间 | 内容 |
|---|---|
| 0:00–0:15 | 开头 + 面板现状 |
| 0:15–1:20 | 第一段：业务闭环 |
| 1:20–2:10 | 第二段：可靠性（现场 90 秒，或 4× 快放） |
| 2:10–2:50 | 第三段：自我进化 |
| 2:50–3:00 | 收尾 |

---

## 2. 分镜

### 0:00–0:15 开头

画面：面板首页，最好已经有一条 `done` 的事件，让它看起来不是空壳。

台词（一句就够）：

> wick 是一个常驻的个人 agent：你不在时它自己领任务、自己改、自己跑自检；不可逆的动作停下来等你点头。

命令（可选，用来给一个“现在是活的”的锚点）：

```bash
python src/cli.py status
```

### 0:15–1:20 第一段：业务闭环

**准备**：worker 已经在终端 A 跑着，issue `<N>` 已开好。

1. 在浏览器里打开 issue `<N>`，念标题和一句正文。回到面板，指这条事件（`pending` 或 `running`）。
2. worker 每 10 秒轮询一次；事件出现后，面板的 `phase` 会从 `claim` → `prompt` → `checks` → `approval`。
3. 终端 B：

   ```bash
   python src/cli.py status
   # events       done=1（或 running=1，如果 phase 还停在 approval）
   # approvals    waiting=1        ← 跑到这里就停下来等你
   ```

4. 终端 B：

   ```bash
   python src/cli.py approvals
   # 待批准（批准后 worker 会执行）：
   #   #1   [waiting ] 提 PR   cmyyy/wick#<N> ...
   ```

   指一下面板上的审批行，说明：**自检绿只说明改动没弄红现有检查，不等于可以直接开 PR；所以这里停住。**

5. 点面板上的「批准」（或终端 `python src/cli.py approve <id>`）。worker 下一轮执行 `process_approvals`：commit → push → `gh pr create`。
6. 终端 B：

   ```bash
   python src/cli.py approvals --all
   # #1   [approved] 提 PR   ...（已执行 <时间>）

   python src/cli.py status
   # deliveries   sent=1
   ```

7. 面板的投递记录里出现 PR 链接。点开链接，停在 PR 页面两秒。第一段结束。

**如果模型很慢**：不要剪掉等待，切到面板指 `phase` 和 `STALLED` 的阈值；如果超过 90 秒还没出审批，直接说「这条比彩排慢，我们跳到已经跑完的审批」，用预跑的第二条 issue 继续。不要现场改代码救场。

### 1:20–2:10 第二段：可靠性

这一段有两个版本，按录制条件选一个。

**版本 A（现场，90 秒）**：worker 正在跑一条事件时，`taskkill` 掉它，重启，等租约回收。

```bash
# 终端 B 先确认事件在 running
python src/cli.py status

# 终端 A 拿到 worker_id 里的 pid，然后杀掉它（Windows）
taskkill /F /PID <pid>
# macOS / Linux: kill -9 <pid>

# 杀掉后事件还挂在 running，心跳停在最后一拍
python src/cli.py status
# events       running=1

# 重启同一个 worker
python src/worker.py --repo cmyyy/wick --github-interval 10

# LEASE_SECONDS=90，所以最多等 90 秒；到点后 requeue_stale 把事件放回 pending，
# 新 attempt 重跑。最终：
python src/cli.py status
# events       done=1
# deliveries   sent=1        ← 只有一条
```

**版本 B（快放，推荐）**：直接跑本仓库的可靠性脚本，它会把“杀之前 / 杀之后 / 最终”三行 SQL 都打出来；录屏时 4× 快放，只保留关键帧。

```bash
python eval/reliability.py --crash
```

关键帧（排练时的真实输出）：

```text
证据 · kill 之前那一行
  -> {"id": 1, "status": "running", "worker_id": "...", "attempts": 1, ...}
证据 · kill 之后（行还挂在 running，心跳停在最后一拍）
  -> {"id": 1, "status": "running", "worker_id": "...", "attempts": 1, ...}
证据 · 最终事件行
  -> {"id": 1, "status": "done", "worker_id": "...", "attempts": 2, "error": null}
证据 · 投递条数（不重复投递 = 1）
  -> {"id": 1, "event_id": 1, "status": "sent", "attempts": 1}
判定：通过 — 最终 status=done，attempts=2（1 次被 kill + 1 次重跑），deliveries=1 条，实际发出=1 次
```

台词：

> 杀掉进程不会丢任务，也不会重复投递：租约 90 秒到期后事件被放回队列，新 attempt 接着跑；旧 attempt 晚到的写会被 fence 挡掉。

如果想再加一个 5 秒的证据，跑：

```bash
python eval/reliability.py --dup
# 三次 enqueue 只产生一行；events=1，deliveries=1，实际发出=1 次
```

### 2:10–2:50 第三段：自我进化

画面：终端 B 跑下面两条，浏览器停在 GitHub 的 PR 列表。

```bash
gh pr list --repo cmyyy/wick --state merged --limit 5
git log --oneline --grep="Automated by wick" -5
```

排练时的真实输出（数字会变，录前重跑）：

```text
122  fix: 实现 #120：PR body 只写「为什么改」，删掉逐文件说明和 diff 统计  wick/issue-manual-run-50-attempt-1  MERGED
117  fix: 实现 #116：给 scan_once 喂真实信号                                  wick/issue-manual-run-47-attempt-1  MERGED
115  fix: 实现 #113：新建 src/discover.py，只做纯逻辑层，不接线不碰 DB 不发 HTTP  wick/issue-manual-run-46-attempt-1  MERGED
```

```text
0e4252f fix: 实现 #116：给 scan_once 喂真实信号 (#117)
01b4b89 fix: 实现 #113：新建 src/discover.py，只做纯逻辑层，不接线不碰 DB 不发 HTTP (#115)
c5af466 fix: 实现 #93：面板创建时间显示 UTC，用户在北京看到差 8 小时 (#111)
```

台词（照 README 的「边界」说，不要说过头）：

> 这些 PR 是 wick 在自己的 `events` 表上派活、自己开的。但它不是“自己开发自己”：改什么由人拆任务，diff 由人审，PR 由人合并。接上不等于自我改进。

可选的数字：`git log --oneline --grep="Automated by wick" | wc -l`，排练时是 39。说「截至今天 39 条带 `Automated by wick` trailer 的提交」即可，不要把它说成成功率。

### 2:50–3:00 收尾

> 五个原语、可靠性数字和安装步骤都在 README；三分钟只能给你看一条事件。要不要跑，按「快速开始」走一遍。

---

## 3. 排练记录（2026-12-07）

环境：Windows 11 + Git Bash，Python 3.14.9，SQLite 3.53.1，Hermes Agent v0.23.3；`gh` 2.105.0 不在 PATH 上，用 `~/AppData/Local/gh-cli/bin/gh.exe`。

### 3.1 自检

```bash
python src/agent.py --checks
# ...
# 13/13 通过
# real 0m31.114s
```

### 3.2 从空库到一条审批（模型调用用假 hermes 替身）

用临时 DB / 临时 worktree 根，不碰 `~/.wick/wick.db`。`WICK_HERMES_BIN` 指向一个假 hermes：它在 worktree 里追加一行 README，并按模板打印 `判定：已修复` / `PR 标题：...`。`WICK_SEND_CMD` 指向一个记录器，确认发送路径真的走到。

```bash
export WICK_DB=<临时目录>/demo.db
export WICK_WORKTREES=<临时目录>/worktrees
export WICK_PROGRESS_DIR=<临时目录>/progress
export WICK_HERMES_BIN=<临时目录>/fake_hermes.cmd
export WICK_SEND_CMD='python <临时目录>/send_recorder.py'

python src/cli.py --db "$WICK_DB" enqueue --title "数一下 README.md 里有多少个二级标题，把结果追加到最后一行"
# 已派活 #1（manual:...）：...（未加 --allow-code：只允许改 .md）

python src/worker.py --db "$WICK_DB" --once
# done #1 ...
# 处理了 1 条事件
# 投递: {'sent': 1, 'failed': 0, 'retrying': 0}

python src/cli.py --db "$WICK_DB" status
# events       done=1
# deliveries   sent=1
# approvals    waiting=1

python src/cli.py --db "$WICK_DB" approvals
# 待批准（批准后 worker 会执行）：
#   #1   [waiting ] 提 PR   cmyyy/wick#None ...
```

发送记录器收到的正文（证明 `send` 真的被调用，不是只看状态变了）：

```text
["#1 完成 · 1 个文件 +2/-0 · 自检 13/13\n根因：演示排练用假模型...\n待批准 #1"]
```

> 这段用 `--once` 是为了排练快；真正录第一段要用常驻 worker（不带 `--once`），否则批准之后没有下一轮去执行 `process_approvals`。另外，真录时把 `WICK_HERMES_BIN` 去掉，用真实 `hermes`。

### 3.3 可靠性

```bash
python eval/reliability.py --crash
# ...
# 判定：通过 — 最终 status=done，attempts=2（1 次被 kill + 1 次重跑），deliveries=1 条，实际发出=1 次
# real 1m33.270s
```

```bash
python eval/reliability.py --dup
# ...
# 判定：通过 — events=1 行（status=done，attempts=1），deliveries=1 条，实际发出=1 次
```

### 3.4 面板和心跳

```bash
python src/cli.py panel --db "$WICK_DB" --port 9319
# wick 面板: http://127.0.0.1:9319   库: ...

curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:9319/
# 200
```

```bash
python src/worker.py --db "$WICK_DB" --interval 1
python src/cli.py --db "$WICK_DB" status
# worker       alive  心跳 0.5s 前（<hostname>#<pid>, fix）
```

### 3.5 投递目标未配置

```bash
env -u WICK_SEND_CMD -u WICK_SEND_TARGET -u FEISHU_HOME_CHANNEL \
  WICK_DB="$WICK_DB" python src/outbox.py --drain
# INFO 投递 2 第 1 次失败，60s 后重试：投递目标不完整：'feishu' 缺 chat_id。三种修法任选一种——...
# 投递: {'sent': 0, 'failed': 0, 'retrying': 1}
```

## 4. 录完检查

录完先别关库，按下面四条对一遍；对不上就重录，不要靠剪辑补：

```bash
python src/cli.py status
# events 里这条是 done=1（不是 failed）
# approvals 里这一行 executed_at 非空
# deliveries 里只有一条 sent，body 带 PR URL

python src/cli.py approvals --all
# #1 [approved] 提 PR ...（已执行 <时间>）

python eval/reliability.py --dup
# 判定：通过 — events=1 行，deliveries=1 条，实际发出=1 次

gh pr view <PR 号> --repo cmyyy/wick --json state --jq .state
# MERGED（第三段展示的那条 PR）
```

如果 `deliveries` 多于一条，说明第二段的重跑出了重复投递，不能发；如果 `approvals` 没有 `executed_at`，说明第一段只录到了「待批准」，没有录到「落地」。

---

## 5. 这次排练没有做的事

- **没有录视频**：这个环境没有录屏设备，视频本身也不该进 git。上面是可复现的脚本和真实输出；录屏由人按第 2 节执行。
- **第一段的模型调用是替身**：它证明了 sandbox → 13 项自检 → 审批 → 投递这条链真的走通，但没有证明某个真实 issue 的修复质量。真录时必须用真实 `hermes`，并且提前彩排。
- **没有在干净 VM 里重装系统**：第 3 节的命令是在本机用临时 DB 走的；“干净环境”的最后一公里（新机器、新 `~/.wick`、新 Hermes profile）仍需要一次人工验证。
