# wick

> 烛芯。火从这里开始，一直烧到你回来。

一个**常驻的个人 Agent**：你不在时它自己醒来、自己干活、自己把结果放回你手上；遇到不可逆的动作，它停下来等你点头。

跑在 [Hermes](https://github.com/NousResearch/hermes-agent) 之上，**一行 Hermes 源码都不改**。

---

## 为什么要做这个

GitHub 上至少有 5 个同赛道项目（都叫 nightshift 或含这个词：`Shaurya-Sethi/nightshift`、`openslop/nightshift`、`t4n15hq/agent-nightshift`、`marcus/nightshift`、`matteogiaquinto/AI-Nightshift`）。它们解决的是"让 agent 多干活"；具体实现各有差异，下表是这类项目的共同形态：

| 它们的共同形态 | wick |
|---|---|
| CLI 脚本直调 agent，一条命令跑一次 | **事件队列**：去重、状态机、崩溃后重跑 |
| 跑一晚的一次性长任务 | **持续常驻**：事件驱动 + `due_at` 定时器，随时可进入 |
| 不可逆动作没有前置闸门：直接推分支 / 开 PR，人事后看 | **审批闸门 + 待批准面板**：commit / push / 开 PR 之前停下来，人批准后 worker 才执行 |
| 跑到一半卡住看不出来 | **phase 进度心跳**：run 内分段报进度，超过阈值标 `STALLED`——区分「在忙」和「卡住」 |
| 花费没有闸门 | **日预算闸门**：按美元或常见币种设上限，领取新任务前检查；已经开跑的任务不打断 |
| 结果直接刷屏或散落 | **投递队列**：`deliveries` + outbox 退避重投；结果同时能在面板里查 |
| 只消费别人派的任务 | **自举**：这个仓库的开发也走自己的 `events` 表（`cli.py enqueue`）。但决定改什么、审 diff、合并 PR 仍由人做 |

一句话：它们让 agent 干得更多，wick 让 agent **在你不管的时候不出错**。

---

## 边界：wick 是产品，接上不等于自我改进

容易混淆的一点，先说清楚：

| | 是什么 |
|---|---|
| **wick（这个仓库）** | 一个常驻 agent：事件进 `events` 表，worker 消费，结果进 `deliveries`，不可逆动作停下等人批准 |
| **wick 的开发过程** | 同一个 worker 消费派给这个仓库自己的任务：在一次性 worktree 里改、跑自检、停下来等人批准，批准后自动开 PR |

**这两件事已经接上了。** 从 2026 年 12 月起，这个仓库的开发走的就是 wick 自己的 `events` 表：`python src/cli.py enqueue` 派活，常驻 worker 领走，在一次性 sandbox worktree 里改，自检通过后写一条「提 PR」审批等人批准，批准后由 worker 自己 commit / push / 开 PR，结果进 `deliveries`。可验证的现象：这个仓库近期的每一条 PR 都是 worker 在批准后开的；`events` 表里能查到每条任务的派活、run、审批、投递记录。

**接上不等于自我改进。** wick 改的是自己的代码，但决定改什么、diff 能不能过、PR 合不合，仍然由人做——拆任务是人的，审 diff 是人的，合并 PR 是人的。所以这个说法仍然是**错的**：

- ❌ "wick 在自己开发自己"（指它自主决定改什么并自己合并）
- ✅ "wick 用自己的事件队列给自己派活，但决策仍由人做"

**术语**：`worker` 在本文档里只指产品的常驻进程 `src/worker.py`——它既消费别人交给 wick 的任务，也消费派给这个仓库自己的任务。「派活」指往 `events` 表写一行（`cli.py enqueue`），不是另起一个 bot 会话。

接上之前的取舍（为什么等到可靠性验收通过才接）记在 `DECISIONS.md` 决策 13；那一条描述的是接上之前的状态。

---

## 五个原语

常驻 agent 不是"一直在跑"，而是**大部分时间在睡，周期性醒来干一段活**（一次 run），干完存状态继续睡。

| 原语 | 作用 | wick 的实现 |
|---|---|---|
| **事件收件箱** | 所有触发统一进入口 | `events` 表 + 唯一索引去重 + 单 worker 串行消费 |
| **定时器** | 到点叫醒 | `events.due_at`（ISO 时间）做一次性 followup；`timers` 表做**周期** timer：worker 每轮 tick 把到期的变成一条普通事件，错过整轮不补跑。`claim_next` 只领 `due_at IS NULL OR due_at <= now` 的行。agent 用「下次跟进」槽自排，人用 `cli.py schedule` / `cli.py timer add`。**只产生事件，不直接执行** |
| **记忆** | 跨 run 的连续性 | `~/.wick/progress/<task>.md` + `index.md`（**在仓库之外**，见决策 14）；长期结论在 `~/.wick/memory/notes/*.md`（prompt 只带每文件首行摘要）；每天一次 `dreaming` 整理笔记并归档旧 progress；注入最近几轮 + 一行索引（只列在途任务）+ 最近 20 条已投递消息的首行（别重复报）；恢复点是上一轮**已完成**的记录 |
| **权限** | 无人值守的风险边界 | `approvals` 表：不可逆动作 → run 结束 → 等你批准 → 起新 run |
| **投递队列** | 结果怎么到你手上 | `deliveries` 表 + 节流 + 失败重投 |

---

## 快速开始

这一节只做一件事：从空环境走到「一条事件跑完、审批出现过」。命令在 Git Bash / macOS / Linux 下可直接复制，PowerShell 里把 `export X=Y` 换成 `$env:X="Y"`。每段命令后面写了预期输出——对不上，就是卡在这一步。

**没有 Hermes 插件要装。** wick 只起普通进程：worker 是 `worker.py`。看状态用 `python src/cli.py status`；只读看板（两栏监控：待批准条 + 进度 + 花费/最近决定/最近失败/告警）用 `python src/board/__main__.py` 起，浏览器打开 `http://127.0.0.1:8765/`。

### 0. 安装

```bash
pipx install .            # 从 clone 装；发到 PyPI 之后就是 pipx install wick
wick init                 # 只问三件事：repo / GitHub token / 投递目标
```

`wick init` 把三个答案写进 `~/.wick/config.json`（`WICK_CONFIG` 指到别处也行），**其余 12 个 `WICK_*` 变量走代码里的默认值**，不用再手工 export。真实的 `export` 仍然优先于这个文件，所以要临时改某一项还是 `export WICK_DAILY_BUDGET=5 wick-worker`。

装完就有两个入口点：`wick`（CLI，对应 `src/cli.py`）和 `wick-worker`（常驻进程，对应 `src/worker.py`）。**下面各节里的 `python src/cli.py xxx` / `python src/worker.py xxx`，装过之后就是 `wick xxx` / `wick-worker xxx`，两者等价**；没有装、直接在 clone 里开发时用前一种写法。`wick init --help` 能看到同样的三个答案也可以当参数给（`--repo` / `--token` / `--target`），非交互环境必须这么给。

### 1. 前置依赖

```bash
python --version
# Python 3.10.x 及以上
python -c "import sqlite3; print(sqlite3.sqlite_version)"
# 3.35.0 及以上
git --version
# git version 2.x
gh --version
# gh version 2.x（没装：Windows `winget install --id GitHub.cli`，macOS `brew install gh`，Linux 见 https://github.com/cli/cli#installation）
gh auth status
# github.com
#   ✓ Logged in to github.com account <你>
hermes --version
# Hermes Agent v...
```

- wick 零第三方依赖（`pyproject.toml` 里 `dependencies = []`，是刻意的）：`pipx install .` 装进去的就是这一个包，不是一棵依赖树。直接在 clone 里开发连装都不用——`python src/agent.py --checks` 就能跑。
- Python 3.10 是语法底线（代码用了 `str | None`）；SQLite 3.35 是 `UPDATE ... RETURNING` 的底线（`db.py:285`、`outbox.py:181`）。CI 只在 3.12 上验证，见 `.github/workflows/checks.yml`。
- `gh` 不在 PATH 上时，wick 会再找 `~/AppData/Local/gh-cli/bin/gh.exe`（`actions.py:17-21`）；装在别处就设 `WICK_GH_BIN`。Windows 上没进 PATH 的话，可以直接用这个路径检查：
  ```bash
  "$HOME/AppData/Local/gh-cli/bin/gh.exe" auth status
  ```
- `gh auth status` 不是 `✓ Logged in` 的话，最后一步「批准 → 提 PR」一定失败。
- `hermes` 也必须在 PATH 上；worker 默认用 `wick-dev` profile（`src/adapters/hermes.py`），可用 `WICK_HERMES_PROFILE` 换。**没有 `wick-dev` 这个 profile 的话，先 `export WICK_HERMES_PROFILE=default`**（或你已有的 profile 名）；否则 worker 一起来就会因为 profile 不存在而失败。

装完先跑一次全量自检（约 30 秒，无网络）：

```bash
python src/agent.py --checks
# OK   src/db.py
# ...
# 13/13 通过
```

### 2. 配投递目标

```bash
export FEISHU_HOME_CHANNEL=oc_xxxxxxxxxxxxxxxx   # 你的飞书 chat_id
# 或者给完整目标（优先级更高）：
export WICK_SEND_TARGET=feishu:oc_xxxxxxxxxxxxxxxx
```

不配会怎样：run 照常完成、审批照常出现，但结果发不出去——`deliveries` 行停在 `queued`，按 60/120/240 秒退避重试，4 次后变 `failed`。`python src/cli.py status` 的 `deliveries` 行会显示 `queued=N`。

**配过 `wick init` 的话这一步已经完成了**：投递目标存在 `~/.wick/config.json` 的 `WICK_SEND_TARGET`，`wick` / `wick-worker` / `src/outbox.py` 起来时都会读它。下面的 export 是没走向导、或想临时换一个目标时的写法。

现在队列还是空的，`--drain` 只会打印 0；等第 5 步事件跑完、结果进队列后，同一条命令才会真正发消息：

```bash
python src/outbox.py --drain
# 投递: {'sent': 0, 'failed': 0, 'retrying': 0}
# 目标没配时，行会留在队列里，并打印：
# INFO 投递 1 第 1 次失败，60s 后重试：投递目标不完整：'feishu' 缺 chat_id...
```

`--drain` 读写 `WICK_DB` 或 `~/.wick/wick.db`（`outbox.py` 没有 `--db` 参数；要换库用 `WICK_DB=<path> python src/outbox.py --drain`）。

### 3. 起常驻 worker

前台（能看见每条日志，Ctrl+C 停）：

```bash
python src/worker.py --interval 5
# 22:27:22 INFO wick.worker worker 启动 worker=<hostname>#<pid>，轮询间隔 5s，库=...，仓库=(不轮询)
```

装过的话这一条就是 `wick-worker --interval 5`，而且 `--repo` 可以省：`wick init` 答的仓库会成为默认（日志里的「仓库=」就是它），显式给 `--repo` 才覆盖。

后台（关掉终端也继续跑）：

```powershell
Start-Process python -ArgumentList "src/worker.py","--interval","5" -WindowStyle Hidden
```

或在 Git Bash 里：

```bash
nohup python src/worker.py --interval 5 > ~/.wick/worker.log 2>&1 &
```

起来之后另开一个终端确认（`<pid>` 就是 worker 进程号，后面重启要用）：

```bash
python src/cli.py status
# worker       alive  心跳 3.3s 前（<hostname>#<pid>, fix）
```

`--repo owner/name` 才会轮询 GitHub issue；只派手动任务时不用带。要接 GitHub issue 就用：

```bash
python src/worker.py --repo cmyyy/wick --github-interval 60
# 默认 1 分钟轮询一次；演示或调试可以 --github-interval 10
```

worker 会把新 issue 的编号、标题、正文、标签写进 `events.payload`，后续和手派任务走同一条 fix / analyze 路径。

两种模式由 `WICK_MODE` 决定，**worker 启动时读一次**：

| 值 | 行为 |
|---|---|
| `fix`（默认） | 在一次性 worktree 里改文件、跑全量自检，有改动就问「提 PR」 |
| `analyze` | 只读分析，不建 worktree、不改文件、不产生审批，只投递报告 |

```bash
WICK_MODE=analyze python src/worker.py --interval 5   # status 心跳里的 mode 会显示 analyze
```

外部看门狗（`python src/cli.py watchdog`）是单次健康检查，正常静默退出 0，worker 心跳或 GitHub 轮询断了就发飞书（去抖状态在 `~/.wick/watchdog.state.json`）。Windows 上装成每 10 分钟跑一次的计划任务：

```powershell
schtasks /Create /SC MINUTE /MO 10 /TN WickWatchdog /TR "\"<python.exe>\" D:\AI\wick\src\cli.py watchdog"
```

### 4. 派第一条任务

```bash
python src/cli.py enqueue --title "数一下 README.md 里有多少个二级标题（以 ## 开头的行），把结果追加到 README.md 最后一行"
# 已派活 #1（manual:2026-12-02T14:27:18+00:00-40a50b）：数一下 ...（未加 --allow-code：只允许改 .md）
```

`enqueue` 默认只允许改 `*.md`；任务确实要改代码时才加 `--allow-code`（见坑 2）。重复派同一条要显式给 `--id`，否则每次都是新事件。

不手派也行：在 `cmyyy/wick` 开一条 issue，让带 `--repo cmyyy/wick` 的 worker 轮询进来，后续步骤完全一样。演示时用 `--github-interval 10` 就不用等 1 分钟。

### 5. 等它跑完

```bash
python src/cli.py status
# events       pending=1        ← 刚派完
# events       running=1        ← worker 领走了；phase 行会写 prompt / checks / approval
# events       done=1           ← 跑完了
# approvals    waiting=1        ← 有一个「提 PR」等你点头
# deliveries   queued=1         ← 结果已进投递队列
```

第一次 run 要起一个模型进程再跑全量自检，本机实测 85 秒；期间 `phase` 行会变，出现 `STALLED` 才说明卡住。失败会是 `events failed=1`，用 `python src/cli.py retry <id>` 重排——系统没有自动重试。

### 6. 看审批、批准

```bash
python src/cli.py approvals
# 待批准（批准后 worker 会执行）：
#   #1   [waiting ] 提 PR   cmyyy/wick#None 数一下 README.md ...
#
# 批准: python src/cli.py approve <id>   |   拒绝: python src/cli.py reject <id>

python src/cli.py approve 1
# 已批准 #1：提 PR
# worker 下一轮会执行它（若 worker 没在跑，启动 `python src/worker.py --repo cmyyy/wick`）
```

手派任务没有 GitHub issue 号，所以审批行会显示 `cmyyy/wick#None`；从 `github_issue` 事件来的审批会显示 `cmyyy/wick#<N>`。

批准只把行改成 `approved`；真正 commit / push / 开 PR 的是 worker 的下一轮（`worker.process_approvals`，`worker.py:431`），前提是 `gh auth` 和投递目标都已配好。执行完再跑 `python src/cli.py approvals --all`，会看到 `(已执行 <时间>)`。

只读看板（两栏监控：待批准条 + 进度 + 花费/最近决定/最近失败/告警）用 `python src/board/__main__.py` 起，浏览器打开 `http://127.0.0.1:8765/`；换端口用 `--port`，指库用 `--db`（默认 `WICK_DB` 或 `~/.wick/wick.db`）。它只绑 `127.0.0.1`，页面上没有审批按钮，批准仍走上面的 CLI。

> **这一节按 README 走过一遍（2026-12-07）**：Windows 11 + Git Bash + Python 3.14.9 / SQLite 3.53.1，用临时 DB（不碰 `~/.wick/wick.db`）。`python src/agent.py --checks` 是 13/13、31 秒；`status` / `enqueue` / `outbox.py --drain` / worker 心跳 / `panel` 的 HTTP 200 都和上面的预期一致。唯一被替身替换的是模型调用（`WICK_HERMES_BIN` 指向假 hermes），完整命令和输出记在 [`docs/DEMO.md`](./docs/DEMO.md) 的「排练记录」。真机上把假 hermes 换回 `hermes` 就是第一段演示。

### 三个最容易踩的坑

1. **改了 worker 的代码并合进 main，常驻 worker 还在跑旧逻辑。** Python 启动时把模块读进内存，merge 只改磁盘文件。症状：`status` 里看不到新字段、审批走的还是旧分支。修法是重启进程：从 `status` 的 `worker ... (<hostname>#<pid>, fix)` 拿到 pid，`taskkill /F /PID <pid>`（macOS/Linux 用 `kill <pid>`），再按第 3 步起回来；`status` 里的 pid 变了才算真的换了进程。

2. **没加 `--allow-code` 时只允许改 `*.md`。** 这是硬闸门，不是提示：run 结束时 `agent.py` 会检查 diff，出现任何非 `.md` 文件（`.py`、`.yml`、`.sh`、`sql` 都算）就让这次 run 失败，报告里点名改了哪些文件，改动留在 worktree 里不投递。要改代码就在派活时加：

   ```bash
   python src/cli.py enqueue --allow-code --title "..."
   ```

3. **`FEISHU_HOME_CHANNEL` 改了，已经在跑的进程读不到。** 环境变量在进程启动时读入；`setx FEISHU_HOME_CHANNEL oc_xxx` 只影响之后新开的终端，当前终端和已经启动的 worker 都看不见。所以：`setx` 之后新开一个终端，或者在当前终端 `export FEISHU_HOME_CHANNEL=oc_xxx`，然后**重启 worker**。只 export 不重启，旧 worker 仍会报「投递目标不完整」。

---

## 架构

```
                   ┌──────────────┐
  GitHub issue ────▶│              │
  定时器 ──────────▶│  events 表   │  唯一索引去重
  手动投喂 ────────▶│  (inbox)     │  pending→running→done
                   └──────┬───────┘
                          │ 单 worker 串行取
                          ▼
                   ┌──────────────┐
                   │    worker    │  独立进程，开机自启
                   │  (独立进程)  │  起一次 run = `hermes -z` 子进程
                   └──────┬───────┘
                          │
          ┌───────────────┼───────────────┐
          ▼               ▼               ▼
   ┌────────────┐  ┌────────────┐  ┌────────────┐
   │progress/*.md│  │approvals 表│  │deliveries 表│
   │  记忆/进度  │  │  等你批准  │  │  退避/重投  │
   └────────────┘  └─────┬──────┘  └──────┬─────┘
                         │ 你点批准       │
                         ▼               ▼
                    起新 run 执行     飞书 / 浏览器面板
```

---

## 验收标准（三条硬指标）

| 指标 | 定义 | 目标 |
|---|---|---|
| **闭环成功率** | 一条 issue 进来，不人工干预能否产出「可批准的结果」——定义见下 | 先报 n/N，样本够之前不写百分比 |
| **重复处理率** | 同一条 issue 被处理两次的比例 | **0**（硬红线） |
| **投递误报率** | 「wick 提议、你认为不该做」占**全部提议**的比例；分母是提议总数，不是「你看过并决定」的数量（决策 20） | ≤ 20%（前 20 条人工标注） |

**「可批准的结果」的定义**（2026-11-24 定，见 issue #29）：

一次 run 走完**两段**才算一个闭环，两段不会同时发生：

| 段 | 判据 | 谁做 |
|---|---|---|
| **1. 产出** | run 结束、`approvals` 里**多出一行**（判「存在」，不判它的状态）、自检全绿（worker 实跑，非 agent 自报） | wick |
| **2. 落地** | 人批准后 `executed_at` 非空 **且** `detail.execution_error` 为空，**且** `deliveries` 里有一条带 PR URL 的行 | 人 → `process_approvals` |

> 为什么必须分两段：`handle_issue_fix` 的 docstring 写得很清楚——「A green suite is evidence, not permission: this never commits, pushes or opens a PR」。一次 run 只写 `waiting` 行，PR 是批准后 `process_approvals`（`db.py:475-479` 只捞 `status='approved' AND executed_at IS NULL`）才开。所以「PR 已开」和「行还 waiting」在同一时刻不可能同时成立——**两段是串联的，不是互斥的选项**，写成三条同时成立会让自动判据恒为 0。
>
> a 段为什么不能写 `status='waiting'`：b 段成功之后，那一行已经变成 `approved`。照字面写进 SQL，会把成功的那条判成没过 a 段——**又是一次恒为 0**。判「这一行存在」就够了，因为 `agent.py` 的 `if not checks["all_ok"]: raise` 在 `request_approval` 之前，所以**行存在 ≡ 自检没红**（本仓库目标的 run 就是 13/13；目标是别的仓库时没有可用的自检清单，`run_checks` 返回 `skipped` 且 `all_ok` 为真、detail 写「未跑」，见 #56），不必去解析 `checks` 里的 "13/13" 字符串。
>
> b 段为什么不能只看 `executed_at`：`mark_executed` 在**执行失败时也写它**（`db.py:483-502`，同时把错误塞进 `detail.execution_error`）。所以只看非空会把失败算成成功，必须加 `execution_error` 为空。PR URL 只进 `deliveries` 文本（`worker.py:462-466`），没有列可查，所以第三项要查 `deliveries` 的行。

**分子钉死**：**闭环成功率 = a 和 b 都成功的条数 / 总条数**。只到 a（wick 干完、没人批）算失败——按「不人工干预」的口径，等人批不算介入，但如果一直没人批，这条就永远停在 a。

**只读分析不进样本**：它的 `checks` 是「—（只读分析，未改代码）」（`agent.py:296`），永远过不了 a 段。样本必须是走 fix 路径（改代码 + 跑自检）的 issue。

**判定方式**：自动判据筛上面两条，人用面板 approve 按钮触发第二段。

**人工介入的边界**：wick **没有自动重试**——失败即 `failed` 终态，重排要人跑 `cli.py retry`（`src/cli.py:326-327` 自称「The only retry the system has」）。所以按「不人工干预」的口径，**需要人跑 retry 的算失败**；**人手动解冲突也算失败**。

**样本**：4–6 条真实 issue（reviewer 发现的缺陷 + 现有真实缺口），**由 wick 的 worker 自己跑**，不是人工修。具体哪几条等 #30 定。

**空库怎么写**：`COUNT` 都是 0 时比率是 NULL（SQLite 的 0/0），不是 0%。**只能写 `0/0`，写 0% 是假的**。

**样本门槛**：n≥4 就报 n/N。要写百分比至少 n≥36 —— n/n 全通过的 95% 下界在 n=36 时才到 0.9026（n=28 是 0.8766）。写百分比时同时写 n 和下界。

**判定用的查询**（在真库上造 7 种终态验过：停在 a、b 成功、拒执行、执行异常、run 失败、人 reject、只读分析 → 返回 `1/7`）：

```sql
SELECT
  (SELECT COUNT(DISTINCT e.id) FROM events e
     JOIN approvals a ON a.event_id = e.id
    WHERE e.source_id IN (<样本>)        -- 手动列出那 4-6 条
      AND a.decided_at IS NOT NULL       -- a 段：行存在
      AND a.executed_at IS NOT NULL      -- b 段：执行过
      AND json_extract(a.detail,'$.execution_error') IS NULL   -- 且没失败
      AND EXISTS (SELECT 1 FROM deliveries d
                   WHERE d.event_id = e.id AND d.body LIKE '%已提 PR：http%'))
  || '/' ||
  (SELECT COUNT(*) FROM events e WHERE e.source_id IN (<样本>));
```

三个 b 段条件是**冗余的三重保险**，不是三道必需的门。`worker.py:112-131` 的三条路径写不同文案：成功写 `已提 PR：url`、拒执行写 `审批 #N 未执行`、执行异常写 `批准的动作执行失败`。所以任意两个条件都能判对；全写上是因为它们各自能扛住一种文案改动。实测：去掉 `execution_error` 那条，结果仍是 `1/7`（`deliveries` 的 URL 条件已经挡住了两条失败）。

**为什么先报 n/N 而不写 ≥90%**：4/4 全通过的 95% 置信区间约 40%–100%（`awk 'BEGIN{printf "%.4f", exp(log(0.025)/4)}'` → 0.3976，Clopper-Pearson 下界），宣称 ≥90% 是过度解读。样本够了再写百分比。

外加三条可靠性验收：崩溃恢复（kill worker 后同一条事件能重跑、不重复投递）、去重（同一事件灌两次只处理一次）、节流（超限自动压到次日）。

---

## 三分钟演示

完整分镜、命令、预期输出和 2026-12-07 的排练记录在 [`docs/DEMO.md`](./docs/DEMO.md)。三分钟只讲三段：

1. **业务闭环**：GitHub 上开一条 issue → 面板出现事件 → 它读代码、改、跑全量自检 → 停下来问「要不要提 PR」→ 点批准 → 投递记录出现 PR 链接。
2. **可靠性**：run 到一半 `taskkill` 掉 worker → 重启 → 同一条事件按租约重跑，`deliveries` 只有一条。面板上「重复处理率 0」。
3. **自我进化**：这个仓库近期的 PR 是 wick 在自己的 `events` 表上派活、自己开的；但改什么、审 diff、合并 PR 仍由人决定（见上一节「边界」）。

录屏文件不入库；`docs/DEMO.md` 是可复现的拍摄清单，不是宣传稿。

---

## 目录

```
wick/
├── README.md          项目门面（本文件）
├── DECISIONS.md       20 条关键决策 + 理由（防止后面改主意）
├── ROADMAP.md         10 个工作日排期
├── src/
│   ├── db.py          表 schema（events/deliveries/approvals/meta/worker_leases/timers）+ 去重 + due_at 定时
│   ├── worker.py      inbox 消费者（独立进程）+ 租约（崩溃恢复 ≤90s）+ 看门狗 + 发现扫描
│   ├── agent.py       一次 run：起 hermes 子进程、判定、写审批
│   ├── sandbox.py     一次性 worktree 的创建与 diff
│   ├── actions.py     审批通过后的真实动作（commit / push / 提 PR）
│   ├── outbox.py      投递队列（指数退避重投 / 真实发消息，无日条数上限）
│   ├── progress.py    跨 run 记忆（~/.wick/progress/ + ~/.wick/memory/notes/）
│   ├── cli.py         status / approvals / approve / reject / retry / schedule / timer / enqueue
│   ├── sources/       事件源（github.py = since 增量轮询）
│   └── prompts/       起 run 用的提示词
├── eval/
│   ├── cases.md       评测用例
│   ├── run.py         硬指标评分器（已自检通过）
│   ├── reliability.py D9 可靠性验收（crash / zombie / dup）
│   ├── check-report.py 报告自检
│   └── report.md      由 reliability.py --all 生成
└── docs/
    ├── ARCHITECTURE.md            五个原语怎么落到代码
    ├── DEMO.md                    三分钟演示的分镜与排练记录
    └── PROCESS-code-agent-v1.2.md 早期 Code Agent 框架设计（参考资料）
```

---

## 投递队列（outbox）

事件处理的结果分两类：**需要你**（要批准的动作、连续失败、预算用完）立刻写进 `deliveries`（`queued`）并发出；**进展**（完成回执、"PR 已开"）先攒在 `meta['outbox:digest_pending']`，每天第一次 drain（本地跨天后）合成一条摘要再发，也可以手动发：`python src/cli.py digest`。**产生投递和发送是两步**：常驻 worker 每轮循环末尾自动 drain 一次。

```
python src/cli.py digest      # 把攒下的进展立刻合成一条发出
python src/outbox.py --drain  # 只发已排队的投递，打印 {"sent":n,"failed":n,"retrying":n}
python src/outbox.py          # 自检
```

状态机：`queued → sent`（送达）、`queued → queued`（失败，退避后重试）、`→ failed`（重试用尽，终态不再发）。**投递没有每日条数上限**：花钱这一步只由 `WICK_DAILY_BUDGET` 在领任务前卡一次；进展按天合并，所以早上飞书的未读数由「需要你」的条数决定。`throttled` 保留在状态机和 `deliveries.status` 的 CHECK 约束里，只是为了让历史行还能读出，drain 不再产生也不会自动复活它。

并发安全：发送前先用一条 `UPDATE ... WHERE status='queued' AND next_attempt_at <= <now> RETURNING *` **原子占位**，占位后的行 10 分钟内对其他 drain 不可见。所以常驻 worker 和手动 `--drain` 同时跑不会重复发送；万一 drain 发到一半崩了，租约到期后这行会自己回来重发。

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `WICK_MAX_ATTEMPTS` | `4` | 一条投递尝试几次后判 `failed`（终态） |
| `WICK_BACKOFF_BASE` | `60` | 指数退避起始秒数：60、120、240…，单次等待上限 1 小时 |
| `WICK_SEND_TARGET` | 无 | **完整**投递目标，如 `feishu:oc_xxx`。投递行的 `channel` 只有平台名时必须设它 |
| `<PLATFORM>_HOME_CHANNEL` | 无 | 兜底目标，如 `FEISHU_HOME_CHANNEL=oc_xxx`；优先级低于 `WICK_SEND_TARGET` |
| `WICK_SEND_CMD` | `hermes send -t {channel}` | 换掉整条发送命令。**只有默认命令会替换 `{channel}`**，自定义命令原样切分 |
| `WICK_DB` | `~/.wick/wick.db` | 数据库路径；`--drain`、worker、`cli.py` 的 `--db` 缺省都读它 |

**默认命令必须能解析出完整 target**。`hermes send -t feishu` 在没配 home channel 时会打印 `No home channel set`、**什么都不发、退出码仍是 0**——所以 `resolve_target()` 会先按「显式 `platform:chat_id` → `WICK_SEND_TARGET` → `<PLATFORM>_HOME_CHANNEL`」补全，都取不到就直接报错并列出这三种修法，不让它变成静默重试。

单次发送超时固定 120 秒（`src/outbox.py` 里的 `SEND_TIMEOUT`，不读环境变量）。

`WICK_SEND_CMD` 按命令行规则切分：Windows 上反斜杠原样保留，`C:\Tools\send.cmd` 可以直接写；路径含空格要加引号，例如 `WICK_SEND_CMD="C:\Program Files\send.cmd" -t feishu`。正斜杠两边都能用。

---

## 定时器（due_at）

事件可以带一个到期时间：`events.due_at`，与 `db.now()` 同一种 ISO 格式，NULL = 立即到期（老行全是 NULL，行为不变）。`claim_next` 只领 `due_at IS NULL OR due_at <= now` 的行，所以「两小时后回来做」就是一条普通事件——没有 cron、时区处理、优先级。

```
python src/cli.py schedule 2026-11-23T09:00:00+08:00 "复查 outbox 节流"
```

agent 自己也能排：fix / analyze 两个模板的输出槽 `下次跟进：<ISO 时间> <做什么>`，run 结束后解析成 `source_type='followup'` 的事件。同一时间 + 同一说明靠去重只入一条（retry 重跑重复解析挡得住）；时间非法或已过期只记 warning，不会搞挂一次成功的 run。不带时区偏移的输入按本机时区解释，入库前统一成 UTC。

### 周期 timer 与 dreaming

一次性 followup 之外，`timers` 表放周期任务：worker 每轮 tick 把到期的 timer 变成一条普通 inbox 事件（`source_type='timer'`，走通用 handler），并把 `due_at` 推进到下一个**未来**时刻——机器关三天后 daily timer 只触发一次，不补跑。同一 `due` 的 `source_id = timer:{id}:{due}` 确定性去重，崩溃重跑安全。

```
python src/cli.py timer add --every 24h --at 03:00 --title "每日巡检"
python src/cli.py timer list
python src/cli.py timer rm 1
```

`--at HH:MM` 按本机时间取最近一次将来的时刻（也接受 ISO 时间），`--every` 收 `24h` / `3600` / `30m` / `1d`。`--title` 是任务说明。

`--title "dreaming"` 的 timer 产生 `source_type='dreaming'` 事件，走专属 handler：在仓库根（不建 worktree）跑 `src/prompts/dream.md`，只许写 `~/.wick/memory/**` 与 `~/.wick/progress/**`。它把仍然成立的结论整理进 `~/.wick/memory/notes/*.md`（每文件首行是摘要，以后的 prompt 会带上），并把已结束 >30 天的 progress 移进 `progress/archive/`（不删）、index 里 >14 天未动的行删掉。dreaming timer 不自动建，需要就自己排：

```
python src/cli.py timer add --every 24h --at 03:00 --title "dreaming"
```

---

## 故障排查

**`python src/cli.py pause` 之后 GitHub issue 还在被领走。** `pause` 只挡 manual 派活，不是停机开关：`worker.py:160` 的 `pause_exclusions()` 只把 `manual` 排除在 `claim_next` 之外，而 `serve()` 里的 GitHub 轮询（`worker.py:238-243`）根本不看这个开关，`github_issue` 事件照常入队、照常被领走。要全停得停掉 worker 进程本身（前台 `Ctrl+C`，或 `taskkill /F /PID <pid>`）；只想让它继续消费队列、不轮询 GitHub，就别传 `--repo`。`python src/cli.py status` 里 `github_issue` 还在涨，就是这个原因。

**改了 worker 自己的代码、合进 main 之后，常驻 worker 还是跑旧逻辑。** Python 在进程启动时把模块载入内存，之后不会再回去读 `.py` 文件：merge 只改磁盘上的代码，一直活着的那个 `python src/worker.py` 执行的仍是它启动那一刻的那份。典型症状是 `python src/cli.py status` 看不到新加的字段，或者审批执行走的还是旧分支（例如新加的写回字段没出现），而 main 上的代码确实是对的。做法是重启进程：先 `python src/cli.py status`，看 `worker` 那行心跳括号里的 `worker_id`（格式是 `<hostname>#<pid>`，见 `worker.py:62`），记下 `#` 后面的 pid；`taskkill /F /PID <pid>` 杀掉它；再 `python src/worker.py --interval 5` 重新起（需要投递就带上 `FEISHU_HOME_CHANNEL`，要轮询 GitHub 就带上 `--repo`）。重启后再看 `status`，心跳里的 `worker_id` 变了才说明现在跑的是新进程。

---

## 代码约定

- **注释和 docstring 一律英文**，包括行内注释和模块说明。代码是给所有读者看的，中文注释会把非中文读者挡在外面。
- **面向用户的字符串保持中文**：投递内容、错误提示、CLI `--help`、日志消息。这些是产品文案，不是代码注释。
- **一个 inbox 只允许一个活跃 worker**（见 `DECISIONS.md` #5）。要并行就按 `source_type` 分片，不要在 worker 里加线程。
- **每个非平凡模块留一个 `--selftest`**，用 `assert` 断言，不引入测试框架。全部自检用一条命令跑：`python src/agent.py --checks`（清单在 `CHECKS` 里，CI 调的也是这一条）。

## 状态

MVP 已进入自举：从 2026-12-02 起，这个仓库的开发流程走 wick 自己的 `events` / `deliveries`（见上文「边界」与 [#28](https://github.com/cmyyy/wick/issues/28)）。可靠性验收（崩溃恢复 / 重复处理率 / 投递）见 `eval/report.md`，判定方式和样本门槛见上面「验收标准」。排期与各阶段状态见 [ROADMAP.md](./ROADMAP.md)；仍开着的收尾项是 #7（文档与三分钟 demo）。
