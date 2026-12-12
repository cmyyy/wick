# agent 无关的 always-on 运行时（#142 设计）

**状态：提案，未实施。** 本次派活只允许改 `.md`，所以这里没有代码改动。按 #50 / #52 的
先例，[spec] 票先把现状核清、把接口和验收定死，人确认后再按 §8 拆成实现 ticket。
文中每个 `path:line` 都是对当前 HEAD 逐条核过的（命令见文末），不是凭印象写的。

---

## 0. 一句话

把「宿主 agent 是什么」收进 `src/adapters/<name>.py` 的三个函数加一个常量（`run` /
`context` / `gate` / `SEND_CMD`），密钥只留在主进程；inbox 只保留消息、webhook、timer
三类来源；worker 的消费循环只做「领事件 → adapter.run → 审批 → outbox」，批量领取按
「同一个任务」合并。**这是接线，不是搬家**：目录不动，不加抽象基类，不补 auto mode。

---

## 1. 先核实现状

### 1.1 五原语逐项

| 原语 | issue 的判断 | 代码现状 | 结论 |
|---|---|---|---|
| 事件收件箱 | 无 webhook、无 batch | `do_POST` 只认 `POST /approvals/<id>/(approve\|reject)`（`src/server.py:673-688`）；领取是单条 `LIMIT 1`（`src/db.py:259-289`，`src/worker.py:789`） | 对 |
| 定时器 | 已有 | `claim_next` 的 WHERE 是 `status='pending' AND (due_at IS NULL OR due_at <= ?)`（`src/db.py:272`）；`cli.py schedule`（`src/cli.py:580-593`） | 对 |
| 记忆 | 缺 past messages 主动加载 | 现有记忆是 `progress.load(task)` 注入的两段文本（`src/progress.py:250`；调用点 `src/agent.py:571`、`src/agent.py:644-645`）；`hermes -z` 是一次性进程（`src/agent.py:252`），没有会话可续 | 对 |
| 权限 | 缺 credential proxy、auto mode | 跑 agent 的 `subprocess.run` 没有传 `env=`（`src/agent.py:249-260`），子进程拿到整份 `os.environ`；自检子进程同样继承（`src/agent.py:366-367`）；审批只有「提 PR」一类（`src/agent.py:712`） | 对 |
| 投递 | 已有 | `outbox.drain` + 租约 + 退避（`src/outbox.py:177` 起）；发送在 `src/outbox.py:107-128` | 对 |

**但 issue 只点了 `src/agent.py`。** 实际 `grep -ri hermes src/ --include=*.py` 有 **46 处、
分布在 5 个文件**：`src/agent.py` 19、`src/worker.py` 16、`src/outbox.py` 7、`src/cli.py` 3、
`src/server.py` 1。其中真正可执行的硬编码有两处：

- 启动宿主：`HERMES_BIN = os.environ.get("WICK_HERMES_BIN", "hermes")` 与
  `HERMES_PROFILE`（`src/agent.py:33`、`src/agent.py:37`），拼在
  `[HERMES_BIN, "-p", HERMES_PROFILE, ...]`（`src/agent.py:252`）。
- 投递命令：`DEFAULT_SEND = "hermes send -t {channel}"`（`src/outbox.py:40`）。

其余是注释、日志文案和自检里的替身名。验收 1 要求字面零命中，所以它们都要处理，不能只搬
`run_prompt`。

### 1.2 六个必须修正的前提

**A. 三个函数覆盖不了投递。** issue 的协议只有 `run` / `context` / `gate`，但
`outbox.send` 也是宿主命令（`src/outbox.py:40`）。把 `hermes send` 留在 `outbox.py`，
验收 1 会红；为它加第四个函数，又违背「3 个函数就是协议」。建议把投递命令降级成 adapter
模块里的一个常量 `SEND_CMD`，`outbox` 读它，`WICK_SEND_CMD` 仍可覆盖。协议仍是 3 个
函数，核心代码里不再出现宿主名字（§2）。

**B. 一刀切剥 `TOKEN|KEY|SECRET|PASSWORD` 会连宿主的模型鉴权一起剥掉。** adapter 拉起的
子进程是宿主 agent 本体；如果它靠 `*_API_KEY` 调模型，按 issue 字面实现会让所有 run 直接
起不来。必须先探针确认宿主的鉴权来自 profile 配置还是环境变量（§3）。另外两处 issue 没提：

- 自检子进程同样能把密钥读走（`src/agent.py:366-367` 只覆盖了 `PYTHONIOENCODING`），
  改了代码的 agent 可以改一个自检脚本来打印环境。
- 环境变量不是文件系统边界。agent 与主进程同用户，仍可以读 `~/.wick/`、profile 配置和
  主树里的 `.env`。env 剥离降低的是「顺手拿到」，不是「拿不到」。真隔离要换用户或容器，
  本票不做（§3.4）。

**C. 「砍掉 poll_github」与「保留 discover 的 ci-failure / dep」互相打架。**
`serve()` 现在在同一个 tick 里做三件事：poll GitHub（`src/worker.py:870-875`）、
`discover.run_scan`（`src/worker.py:877-886`）、消费队列（`src/worker.py:891`）。如果
worker 不再 poll / scan，CI 失败和依赖更新就没有生产者了。可行的拆法是：**消费者只认
`events`，生产者另起一个 `sources.tick()`**（仍可挂在 `serve()` 的同一进程里，只是不再
放进 `run_once`）。issue 第四节说「worker 只做一件事」应读作「消费循环只做一件事」，不是
「整个进程只剩一个动作」。

**D. 砍 poll 会改掉自检清单，验收 2 的「13 项」就保不住。** `CHECKS` 现在 13 项
（`src/agent.py:46-60`），其中一项是 `src/sources/github.py`（`src/agent.py:49`）；
README 也写 13/13（`README.md:104`）。把 poll 删了，这一项要么变成空壳，要么删掉变 12。
建议用一个 adapter 自检换掉它，保持 13 项——否则验收 2 自相矛盾。顺带：
`AGENTS.md:28` 的「12 项」过期了，实际是 13（本文不改 AGENTS.md，避免混入无关改动）。

**E. `context(files)` 没有调用点，也补不上「past messages」。** 协议里定义了它，但方案
正文没有说谁调用、`files` 是什么、返回值注入哪一段。更关键的是：`hermes -z` 没有会话
历史（`src/agent.py:252`），adapter 再包一层也变不出 past messages。这个函数今天能做的
只是把 `progress` 的两段文本换个地方渲染；它的价值是把「以后接宿主会话」的缝留出来，
不是已经补上记忆缺口。本文按这个口径定义（§2.2）。

**F. webhook 复用 `server.py` 有三个具体障碍。** `PanelServer` 只由 `cli.py panel` 启动
（`src/cli.py:655-658`），不是常驻的；绑定地址是 `127.0.0.1`（`src/server.py:693`），公网
投递要隧道；`do_POST` 会先过 `_post_refusal`（`src/server.py:619-638`），要求
`X-Wick-Panel` + `Sec-Fetch-Site`，webhook 不可能满足。另外 `_drain_body` 读完即丢
（`src/server.py:605-613`），而 HMAC 必须对**原始字节**验签。`/hook` 必须是独立于审批
POST 的鉴权路径，不能为了省事把 `_post_refusal` 放宽。

### 1.3 一个与 #124 有关的事实

`dedupe_key = sha256(source_type + ":" + source_id)`（`src/db.py:143-145`）。同一条
GitHub issue 如果从 poll（`source_type="github_issue"`，`src/sources/github.py:159-161`）
和手动派活（`source_type="manual"`，`src/cli.py:624`，payload 带 `number`）各来一次，
是两行，不是一行。所以「同一条 issue 被多条路派」在 batch 之前确实存在；#124 只统一了
免批与 poll 之间的身份，覆盖不了 manual / 未来 webhook 这些入口。这是 §6 的批处理要
按「任务身份」而不是「去重键」分组的理由。

---

## 2. 适配层（决定一）

### 2.1 协议

`src/adapters/<name>.py` 导出：

```python
def run(prompt: str, cwd, timeout: int, usage: dict | None = None) -> str: ...
def context(files: list[Path]) -> str: ...
def gate(action: str) -> str: ...          # "allow" | "deny" | "ask"
SEND_CMD = "..."                          # 投递命令模板，{channel} 占位
```

`src/adapter.py` 只做加载：

```python
def load(name: str | None = None):
    name = name or os.environ.get("WICK_ADAPTER", "hermes")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise RuntimeError(f"非法 adapter 名：{name!r}")
    return importlib.import_module(f"adapters.{name}")
```

理由与 #50 的「清单就是标记」同构：三个函数名就是协议，`ABC` 除了多一层导入和一份
文档没有任何约束力。非法名要拒绝，因为这个名字直接进 `importlib`。

### 2.2 各函数的契约

| 函数 | 契约 | 谁调用 |
|---|---|---|
| `run` | 在 `cwd` 里启动宿主 agent，返回最终文本；空输出/非零退出/超时都抛 `RuntimeError`；`usage` 非空时把宿主账本合并进这个 dict（读不到就不写，不补零）；**不 commit / push / 开 PR** | `src/agent.py:644`（fix）、`src/agent.py:571`（analyze） |
| `context` | 读 `files`（`progress` 的 index 与任务日志），返回要注入 prompt 的记忆块；读失败返回空串；只读，不写 DB | `src/agent.py:571`、`src/agent.py:644-645` 的 `progress.load` 调用点 |
| `gate` | 只判断「这个动作允不允许、要不要问人」：`"提 PR"` → `"ask"`；未知动作 → `"deny"`；`"allow"` 留给将来 auto mode，现在不产生 | `src/agent.py:712` 之前；`actions.execute_approval` 入口再校验一次 |
| `SEND_CMD` | 投递命令模板；`outbox.send` 优先用 `WICK_SEND_CMD`，否则用它 | `src/outbox.py:107-118` |

**`context` 的细化**：`files` 固定为两个路径（index 与 `<task>.md`），由
新增的 `progress.files_for(task)` 给出；adapter 的实现可以调用新增的 `progress.render_files(files)`
拿到「索引 + 最近 6 个 `##` 块」的现有裁剪（`src/progress.py:192-198`），不要自己再写一份。
今天 hermes 的实现就是这一句；将来某个宿主有真会话 API，才在这里接 past messages。因此
「Memory 3/4」在本票之后仍是 3/4，不虚报。

**`gate` 的边界**：它是分类器，不是执行器。`"ask"` 仍然落 `approvals` 表
（`src/agent.py:712` → `db.request_approval`），`"deny"` 直接抛错让 run 失败并在报告里
写明，`"allow"` 也不绕过审批表——真做 auto mode 时再讨论。这样不引入 issue 明确不做的
分类器，又把「宿主换了以后危险动作怎么判断」收回协议里。

### 2.3 为什么投递是常量不是函数

`outbox.send` 需要的是「怎么拼一条命令」，不是「跑一次 agent」。把它做成 `send()` 会
逼所有 adapter 实现一个和 `run` 形状不同的函数，还会让 `outbox` 依赖 adapter 的运行时；
一个常量足够，且验收 1 的 `grep` 能通过。`WICK_SEND_CMD` 保留原名，现有自定义发送命令
不受影响（`src/outbox.py:112-114`）。

### 2.4 迁移面（实现时按这个顺序）

1. 新建 `src/adapters/hermes.py`，搬 `HERMES_BIN` / `HERMES_PROFILE` /
   `run_prompt` / `_read_usage_file` / `DEFAULT_SEND`；`WICK_HERMES_BIN` 环境变量保留，
   自检里的替身（`src/worker.py:1660-1678`）继续可用。
2. `src/adapter.py` 做加载；`src/agent.py` 的 `run_prompt` 变成薄包装或直接删掉调用点。
3. `src/outbox.py` 用 `adapter.load().SEND_CMD`；`src/cli.py` 的三处注释、`src/worker.py`
   的日志文案和自检替身名改写成「宿主 / host」，不动逻辑。
4. `CHECKS` 把 `["src/sources/github.py"]`（`src/agent.py:49`）换成
   `["src/adapters/hermes.py"]`，保持 13 项。

---

## 3. credential proxy（决定二）

### 3.1 模型

主进程（worker / cli）持有密钥，负责所有需要钥匙的动作：

- `git push` / `gh pr create`：`actions.py` 本来就在主进程跑，`_child_env` 继承当前环境
  （`src/actions.py:48-69`、`src/actions.py:72-79`）。
- `hermes send`：`outbox` 在主进程调用（`src/outbox.py:117`）。
- webhook 验签：`WICK_HOOK_SECRET` 只在 server 进程读。

被宿主 agent 拉起的子进程（`adapter.run`）和自检子进程（`run_checks`，`src/agent.py:366-367`）
拿到的是**裁剪过的环境**。

### 3.2 裁剪规则

实现按「允许列表」构造，只放行下面这些；其余一律不传（issue 字面的单条正则不作为主规则）：

- 保留：`PATH`、`HOME` / `USERPROFILE`、`TMP` / `TEMP` / `TMPDIR`、`SystemRoot`、
  `COMSPEC`、`PATHEXT`、`PYTHON*`、`LANG` / `LC_*`，以及本进程明确需要的 `WICK_*`
  非敏感项（`WICK_ADAPTER`、`WICK_WORKTREES`、`WICK_PROGRESS_DIR`、`WICK_HERMES_BIN`
  给 hermes adapter 自己）。
- 明确剥离（即使以后误加进允许列表也要再筛一遍）：名字匹配
  `(?i)(^|_)(TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIALS?)($|_)` 的，再加平台前缀
  `GH_`、`GITHUB_`、`AWS_`、`AZURE_`、`GCP_`、`GOOGLE_`、`SLACK_`、`FEISHU_`、
  `DINGTALK_`，以及 `WICK_SEND_*`、`WICK_HOOK_SECRET`。
- **宿主自己的鉴权变量单独处理**：实现前用一次真实 run 做探针（§8.4）。如果 hermes 依赖
  环境里的 provider key，正确修法是把该凭据挪进 profile 配置或 credential store，而不是
  给它开白名单——否则「agent 没有钥匙」这句话不成立。这一步是 merge 前的 gate，不是
  可选项。

### 3.3 落地位置

新建一个无依赖的小模块（例如 `src/envguard.py`），暴露 `child_env(extra=None)`；由
`agent.run_checks` 和 `adapters/hermes.py` 共用。放在 `adapter.py` 里会形成
`adapter.load() -> adapters.hermes -> adapter.child_env` 的循环导入，能避就避。

### 3.4 明确不承诺的事

env 剥离不是沙箱：

- 同一 OS 用户仍可读 `~/.wick/`、宿主 profile 配置、主树里的 `.env`；`git worktree` 不
  复制未跟踪文件，但 agent 可以 `cd` 出去（prompt 禁止，不是强制）。
- 因此验收 4 只证明**子进程环境**里没有 `GITHUB_TOKEN`，不证明 agent 读不到磁盘上的密钥。
- 真隔离（不同用户 / 容器 / 只读挂载）是另一个票。本文只把「顺手泄漏」和「误用」挡住。

---

## 4. inbox 的三类来源（决定三）

### 4.1 webhook：`POST /hook/<source>`

- **复用面板 HTTP 服务**（`src/server.py:691-696`），不新起进程；但 `/hook` 必须在
  `_post_refusal` 之前分流，走自己的鉴权，不能放宽审批 POST（`src/server.py:619-638`）。
- **鉴权**：`X-Wick-Hook-Signature: sha256=<hex>`，HMAC-SHA256 对**原始请求体**计算，
  密钥 `WICK_HOOK_SECRET`。未配置密钥时一律 401（fail closed）。GitHub 原生头
  `X-Hub-Signature-256` 接受同名格式。为此需要一个返回 `bytes` 的 `_read_body()`，
  不能再用读完即丢的 `_drain_body`（`src/server.py:605-613`）。
- **限制**：`Content-Length` 上限 1 MiB；非 JSON 400；方法非 POST 405。
- **Host 检查**：现有 `_host_ok` 要求 `Host` 等于绑定地址（`src/server.py:614-617`），
  隧道转发会带来外部 Host。`/hook` 改为「HMAC 正确即可」，或额外配置
  `WICK_HOOK_HOST` 允许列表；审批 POST 的 Host 检查保持不变。
- **响应**：`202 {"event_id": <id>, "created": true}`；重复投递
  `200 {"event_id": <id>, "created": false}`（`db.enqueue` 已经幂等，`src/db.py:192-213`）。
- **映射**：
  - `/hook/github`：只处理 `issues` 事件，`action` 为 `opened` / `reopened` / `edited`；
    `source_type="github_issue"`，`source_id="<repo>#<number>"`，payload 复用
    `sources/github.py` 的 `summarize` 形状并带 `allow_code=True`（和免批路径一致，
    `src/discover.py:459`）。签名通过即视为可信来源，直接入队，不再走
    `WICK_TRUSTED_AUTHORS`。
  - `/hook/test`：`source_type="manual"`，`source_id` 取 body 的 `id`（缺省用 body 的
    sha256），`title` / `text` 取自 body。验收 3 用它。
  - 其它 source：404。
- **可用性**：面板进程只在 `cli.py panel` 时启动（`src/cli.py:655-658`）。v1 要么把面板
  当常驻服务（README 写清），要么给 worker 加 `--panel-port` 在同进程起一个线程。这是
  §10 留给人拍的决定之一；不选而假装 webhook 一直在线是不诚实的。

### 4.2 timer

不变：`due_at`（`src/db.py:272`）+ `cli.py schedule`（`src/cli.py:580-593`）。

### 4.3 你的消息

issue 写的是「飞书 → 网关 → 我判断这是派活还是聊天 → 派活落 events」。这条链里「谁判断」
不在 wick 仓库：它可以由宿主 agent 在网关侧完成，然后调用 `cli.py enqueue` 或 POST
`/hook/message`。本文只定义后者与 `/hook/test` 同形（`source=message`），不实现分类器。
这是 issue 没写清的一段，实施时不要假装它已经在代码里。

### 4.4 砍掉的生产者

- `worker.poll_github`（`src/worker.py:798-803`）及其在 `serve` 的调用
  （`src/worker.py:870-875`）：删掉。`sources/github.py` 只留 `summarize`（给 webhook 用），
  `poll` / `fetch_issues` / token 解析随票删除。
- `discover` 的 `issue` / `todo` 两类信号：删掉 `signals_issues`、`signals_todos` 和
  `DAILY_SIGNALS` 里的对应项（`src/discover.py:55-56`、`src/discover.py:196`、
  `src/discover.py:310`）。`WICK_TRUSTED_AUTHORS` 的免批分支随之删除
  （`src/discover.py:443-460`），因为 issue 不再从扫描进入。
- 保留 `ci-failure`（每 tick，`src/discover.py:55`）和 `dep`（每天，
  `src/discover.py:235`）。它们仍然是提议，不是任务（决策 21）。

---

## 5. worker 的消费循环（决定四）

`run_once` 的职责收敛为：

```
领一批到期事件（§6）
  → 一个 handler 线程：adapter.run(prompt) → run_checks → gate("提 PR")
  → 写 approvals / deliveries（现有 fence 不变）
```

`run_once` 里不再出现 poll / scan；它们挪到 `serve()` 的 `sources.tick()`：一个只写
`events` / `approvals`、从不跑任务的函数。`--once` 仍然只消费队列，方便端到端测试。
现有可靠性语义一律不动：`attempts` 只在 `claim_next` 增加（`src/db.py:281`）、
`requeue_stale`、心跳与租约、预算闸门（`src/worker.py:762-768`）。

---

## 6. batch（决定五）

### 6.1 合并单位

`batch_key(event)` = `(repo_dir, number 或 event-<id>, mode)`：

- `repo_dir` 取 payload（缺省 `PROJECT_ROOT`），和 `_handle_issue_fix` 的解析一致
  （`src/agent.py:630`）；分组前两边都 `Path(...).resolve()`，否则 github_issue 的缺省路径
  和 manual 的绝对路径会因为写法不同被当成两个键。
- `number` 取 payload 的 issue 号；没有号的手派任务用 `event-<id>`，即不与其他任务合并。
- `mode` 取 `WICK_MODE`（`src/worker.py:50`）。

这样 §1.3 里「poll + manual 各来一条同一个 issue」会进同一批；两个不同的 issue 即使同
仓库也不会合并。**不按 `dedupe_key` 分组**，因为它把 source_type 算进去了
（`src/db.py:143-145`）；也不按 `progress.task_id` 分组，因为它对 manual 返回
`event-<id>`（`src/progress.py:98-100`）。

### 6.2 领取

`db.claim_batch(conn, worker_id, max_n, group_key, exclude_sources=None)`：

1. 在锁内读候选 `(id, source_type, payload, due_at)`，按 `claim_next` 的 WHERE 过滤
   （`status='pending' AND (due_at IS NULL OR due_at <= now)`，`src/db.py:272`），按
   `COALESCE(due_at,''), id` 排序，最多读 32 条；
2. 在 Python 里按 `batch_key` 分组，取第一组；
3. `UPDATE events SET status='running', worker_id=?, heartbeat_at=?, attempts=attempts+1,
   updated_at=? WHERE id IN (...) AND status='pending' RETURNING *`。

第 3 步的 `status='pending'` 是幂等保护：读和写之间被别的 worker 抢走的行会被自动排除。
`claim_next` 的 `RETURNING` 已经要求 SQLite ≥ 3.35（`src/db.py:285`、`README.md:90`），
不新增依赖。
行数 ≥ 2 才走 batch，否则退化成现在的单条领取。

### 6.3 一次 run 的归属

- 工作树 / 分支用**代表行**（组内最旧）的 id 与 attempt 建，沿用
  `sandbox.create`（`src/agent.py:635`）。
- prompt 把 N 个 payload 各渲染成一个任务块；`gate` / `run_checks` / 审批只做一次。
- `progress` 的键：有 `number` 时统一用 `issue-<number>`（把 `src/progress.py:98` 的
  `source_type == "github_issue"` 条件放宽为「有 number」）。代价：旧的手动带号任务
  原本写在 `event-<id>.md`，升级后不再被读到；数量可数，接受，必要时手工改名。
- 审批 detail 增加 `event_ids`（全部成员）与代表行的 `attempts`；`deliveries` 只写一条
  （代表行），避免同一次结果刷 N 条消息。
- 结束：逐行 `db.finish_event(..., attempts=row["attempts"])`，各自 fence。**任一行在
  run 结束时已不归本 worker**（租约被抢）→ 整批丢弃，不写状态 / 审批 / 投递，让
  `requeue_stale` 收回。代价最多是重复跑一次，和今天的崩溃恢复同量级；好处是不会出现
  「一半 done、一半 pending」和重复 PR。
- 默认 `WICK_BATCH_MAX=4`，上限 8。预算检查仍在领取前（`src/worker.py:762-768`）；
  一批比一条贵，超预算可能发生在 run 中途，按现值继续记账，不中断。

### 6.4 验收 5 的精确形式

测试里用 `db.enqueue` 直接写一条 `github_issue`（`source_id="<repo>#N"`），再用
`cli.py enqueue` 写两条 `manual`（不同 `--id`、同一个 `--number N`），worker 跑一轮 →
`adapter.run` 只调用 1 次，三行都 `done`，`deliveries` 只多 1 行。三条**不同 issue** 的任务必须仍是 3 次 run；
把不同任务塞进一个 diff 会让「这个 PR 修了哪条 issue」无法回答。

---

## 7. 明确不做

- 不搬目录、不建 `src/core/`、不引入抽象基类。
- 不补 auto mode 分类器；`gate` 只做 ask/deny，危险动作照样过审批表。
- 不补 dreaming / 记忆索引 / past messages；`context` 只留缝。
- 不动 #68、#65、#67 三条待批准。
- 不做 OS 级沙箱（不同用户 / 容器）；credential proxy 只到 env 层。
- 不新起 webhook 进程；不自动配置 GitHub webhook / 隧道。
- 不改 `events` / `deliveries` / `approvals` 表结构（batch 靠 `payload` 与 `RETURNING`，
  不新增列）。

---

## 8. 实现轮验收

> 这一节是**下一轮（有 `--allow-code`）**的验收；本轮只落文档。所有端到端都必须真起
> 进程 + 临时 DB，只跑 `--selftest` 不算（`src/prompts/issue_fix.md` 的同一口径）。

1. **零命中**：
   `grep -rn "hermes" src/ --include=*.py | grep -v adapters/ | grep -v test` → 空。
   注意 `grep -v test` 在本仓库是空操作（没有独立测试文件，自检都在 `src/*.py` 里），
   所以 `agent.py` / `worker.py` / `outbox.py` 自检里的替身名也要改；别用「反正被 test
   过滤掉了」自我安慰。
2. **自检**：`WICK_ADAPTER=hermes python src/agent.py --checks` → 13/13。当前基线是
   13/13（本次已跑，见文末）；按 §2.4 用 adapter 自检替换 `src/sources/github.py` 那一项，
   数量不变。
3. **webhook 端到端**：临时 DB + `WICK_HOOK_SECRET`，
   `python src/cli.py panel --db <临时库>`；用 `curl` 带 HMAC 打 `POST /hook/test` → `events` 多一行；`WICK_HERMES_BIN` 指替身，
   起 `python src/worker.py --db <临时库> --once` → 事件 `done`，
   `WICK_SEND_CMD` 指向一个会写标记文件的替身，证明 `send` 真被调用（不是只看状态）。
4. **env 探针**：用一个 `--print-env` 替身作为 `WICK_HERMES_BIN`，`adapter.run` 之后
   断言 `GITHUB_TOKEN` / `GH_TOKEN` / `*_SECRET` 不存在、`PATH` 存在；再用同样的探针跑
   `run_checks`。对照：主进程的 `os.environ` 里这些变量仍在（证明是「子进程剥离」，不是
   环境本来就没有）。**并且**跑一次真实 `hermes -z`，确认剥完之后宿主还能调模型；
   若不能，按 §3.2 的结论把宿主的鉴权挪进 profile 配置，不开白名单。
5. **batch**：按 §6.4 灌 3 条同任务身份的事件 + 一个统计调用次数的 adapter 替身 →
   `run_once` 后调用次数 == 1、三行 `done`、`deliveries` 只多 1 行；再灌 3 条不同 issue
   → 3 次调用。补一条 fence 用例：批内任一行被另一个 worker 抢走 → 整批无写入。
6. **生产者拆分**：`worker --repo owner/name --once` 不再触发 GitHub 网络调用（用会抛错
   的 fetch 替身证明它没被调用）；`ci-failure` / `dep` 仍能被 `sources.tick()` 写入。
7. **无回归**：`--checks` 13/13；README 的快速开始仍能跑通一条手派任务
   （`cli.py enqueue` → worker → 审批 → 投递）。

---

## 9. 被否决的候选

| 候选 | 否决理由 |
|---|---|
| 抽象基类 / `ABC` / 插件注册表 | 3 个函数名就是协议；多一层只增加导入和文档负担 |
| 给 adapter 加第 4 个 `send()` | 投递只需要一个命令模板；常量足够，且不改 `outbox` 的运行形态 |
| 按 issue 字面剥 `TOKEN\|KEY\|SECRET\|PASSWORD` 全部环境变量 | 会剥掉宿主自己的模型鉴权；必须先探针，再决定把宿主凭据挪进 profile |
| 把 `.env` 移出主树 / 禁止 agent 读文件 | 同用户下无法强制；真隔离是容器/换用户的票，不在本票 |
| worker 里继续 `poll_github` / `run_scan` | 文章说的反模式；且与「消费循环只做一件事」冲突 |
| 用 `dedupe_key` 合并多条路 | 含 `source_type`，manual 与 github_issue 天然不同键 |
| 把一个 issue 的三条事件在 `enqueue` 时合成一条 | 丢失逐事件状态、尝试次数和投递追溯；batch 保留行，只在 run 层合并 |
| 把不同 issue 的任务合成一批 | 一个 diff / branch / PR 无法归因到哪条 issue |
| 新起一个 webhook 进程 | issue 明确复用 `server.py`；多一个进程多一份运维 |
| 直接放宽 `_post_refusal` 给 webhook 让路 | 审批 POST 是唯一的人门；应新增独立鉴权路径，而不是削弱旧路径 |

---

## 10. 留给人拍的五个决定

1. **webhook 的常驻形态**：把 `cli.py panel` 当常驻服务，还是让 worker 同进程起
   `PanelServer` 线程？（前者改动小，后者才是「装上就能收」）
2. **batch 默认上限**：`WICK_BATCH_MAX=4` 是否合适；是否只允许「同一个 issue」合并，
   手派任务永远单跑。
3. **宿主鉴权**：探针若发现 hermes 依赖环境变量里的 provider key，是否接受把凭据迁进
   profile 配置（安全优先），还是暂时给宿主命名空间开白名单（可用优先）。
4. **砍 poll 的过渡**：是否保留 `cli.py poll` 一个版本作为手动兜底，还是直接删、由
   webhook 全权接管。
5. **「你的消息」的入口**：由网关侧分类后调用 `cli.py enqueue`，还是统一走
   `/hook/message`（wick 不做分类器）。

---

## 附：本文引用的核验命令

```bash
grep -ric "hermes" src/*.py src/sources/*.py | sort -t: -k2 -nr
grep -rn "hermes" src/ --include=*.py | grep -v adapters/ | grep -v test | wc -l
python -c "import sys; sys.path.insert(0,'src'); import agent; print(len(agent.CHECKS), agent.CHECKS)"
sed -n '228,280p' src/agent.py          # run_prompt 与 env
sed -n '341,382p' src/agent.py          # run_checks 的 child_env
sed -n '259,289p' src/db.py             # claim_next 单条领取
sed -n '143,145p' src/db.py             # dedupe_key
sed -n '605,638p' src/server.py         # _drain_body / _host_ok / _post_refusal
sed -n '673,696p' src/server.py         # do_POST 与 make_server
sed -n '107,128p' src/outbox.py         # send 的子进程
sed -n '38,41p' src/outbox.py           # DEFAULT_SEND
sed -n '47,56p' src/worker.py           # 间隔与 MAX_HANDLERS
sed -n '798,803p' src/worker.py         # poll_github
sed -n '864,891p' src/worker.py         # serve 的 poll / discover / run_once
sed -n '55,60p' src/discover.py         # 信号与频率
sed -n '81,100p' src/progress.py        # task_id
sed -n '192,198p' src/progress.py       # _tail 的 6 块上限
sed -n '48,79p' src/actions.py          # _child_env / _run
python src/agent.py --checks            # 当前基线：13/13 通过
```
