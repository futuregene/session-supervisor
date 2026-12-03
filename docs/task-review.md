# docs/task-review.md — 定时任务的运行与复盘

> **何时读**：收到 `task_review` / `task_run_failed` / `task_run_starved` / `task_run_empty` 事件时；或想改某个定时任务的提示词、怀疑它白跑；或要新增定时任务并决定"跑完留不留会话"时。

## 1. 为什么需要这条通道

定时任务若是 `session retention = delete`，**跑完就把会话删了**。扫描器读的是
`future session list`，看不见它；它也不产生任何事件，于是：

- 结果其实**没丢**——台账（`task_runs`：状态、错误、提示词版本、这一轮的答复）还在；
- 但**没人会去看**。这就是"反思要靠记性"的那一半缺口。

`bin/taskruns.py` 把台账变成事件，交给已有的唤醒路径；所以复盘是**被触发的**，不是被想起的。
实测本部署：多数任务删会话，而台账里 `feedback` 一栏**从未被填过**——不要假设有人验收过任何一轮。

## 2. 事件与处置

| kind | 优先级 | 含义 | 处置 |
|---|---|---|---|
| `task_run_failed` | high | 新一轮运行非成功结束 | 读错误；能靠改提示词/参数避免就改，属平台侧（网关 5xx、磁盘）则只记录。**例外**：短间隔任务（`every` 秒数 ≤ `task_transient_failure_max_interval_seconds`）的失败若后面那条 run 已 `completed`，就不产事件（仍进 `digest` 与复盘计数）——下一条 fire 已证伪，不是消息 |
| `task_run_starved` | medium | 触发时上一轮还在跑，这一轮被排队后又丢掉（台账写作 `failed` + `[RUN_QUEUED]`） | **不是失败**：一次是噪声，连续 `task_starved_after`（默认 3）次说明 `--every` 比一轮的实际耗时还短 → 把间隔调大 |
| `task_run_empty` | medium | 状态 `completed` 但输出为空 | 静默空跑，最值得查：通常是指令让它"无需动作就不输出" |
| `task_review` | medium | 距上次复盘已积累 N 轮（默认 6，且距上次复盘已过 `task_review_min_hours`；或连续两次失败） | 见 §4，做完 `taskruns.py reviewed <id>` |

三条都**按 run id 去重**，同一轮不会被报两次；任务第一次被看见时是**基线**
（历史全部标记为已见、不计数），避免上线瞬间对着一堆旧运行喊复盘。

**只认已结束的运行**：台账在运行**开始时**就写入一行（`status = running`），而 `future task runs`
并不过滤它。所以在飞行的运行既不计入复盘轮数、也不记为“已见”——否则几分钟后它失败了，
就永远不会被报告，而“失败了要告诉我”正是这条通道存在的理由。

`cancelled` 不算事件（用户自己停的，与 `scan.py` 对会话的处理一致）。

## 3. 命令

```bash
python3 bin/taskruns.py list                 # 每个任务：未复盘轮数 / 连续失败 / 是否待复盘
python3 bin/taskruns.py collect --force      # 立刻轮询一次（默认 120s 节流，scan.py 每次调用）
python3 bin/taskruns.py digest <任务id|事件id|名称>  # 写一份复盘摘录，打印路径
python3 bin/taskruns.py reviewed <任务id|事件id|名称>  # 关掉这一轮：计数归零、reviewPending 清除
```

`reviewed` **只认真实的任务 id 或名称**，找不到就报错并列出已知任务（退出码 1，不写任何状态）。
它以前会把参数原样当成 id 落一条记录：传错一个 id 时屏幕照样打印 "counter reset"，
真任务的计数却还停在 6 轮、一小时后再次要求复盘。记账命令对"没找到的目标"报成功，
比拒绝更贵——拒绝只花一次重试，假成功要付一整轮复盘。

**事件 id 本身就是可用参数**（曾经不是）：`inbox.py list` 与唤醒卡给出的都是事件 id
（`evt_task_review_tsk_<32位>_<轮数>_<小时>`），`digest` / `reviewed` 先按原文精确匹配，
再剥掉事件前缀、下划线与尾部计数后按前缀唯一匹配，所以**照抄卡片上的 id 就能用**；
事件 `detail.task_id` 里也带着真 id。旧事件（`evt_task_review_tsk<32位><计数>`，分隔符被剥掉、
计数粘在 id 尾巴上）仍然解析得了。前缀不唯一时报歧义而不是猜。
（在修好之前，按文档从卡片抄 id 永远得到 `no task matching`，有一个任务因此积累了
27 轮未复盘——不是因为没人复盘，而是因为复盘命令按文档就一定失败。）
`list` 会标出**已删除但台账还在**的任务（`已删除（台账保留）`；读不到活任务名单时打印原因，而不是假装都在）。`list` 打印**完整** id，且 `digest` / `reviewed` 接受**唯一前缀**；前缀不唯一时报歧义而不是挑一个。
以前 `list` 把 id 截到 20 字符，照抄去 `digest` / `reviewed` 得到的是 `no task matching`，
而真任务的计数照旧停在原地——记账命令对"没找到的目标"报错还算好的，更贵的是它看起来像 id 抄错了。

`digest` 落在 `state/task-digests/<task-id>.md`，只读、覆盖同一文件。它替你做的是**机械筛选**：

- 运行表（状态 / 提示词版本 / 用时 / 输出字数）与异常块；
- **每轮都出现的行**（在多数轮次里逐字重复 ⇒ 要么该写进提示词，要么提示词在让它反复推导）；
- **反复自报的不确定 / 待办**、**反复出现的跳过与风险**（⇒ 交替失败，或规则该改）；
- 各轮自述的截断摘录 + 三个必须回答的问题。

先读 digest，再决定要不要展开某一轮：`future task output <run-id> --tail 40`。

**事件里的 digest 一定是新的**：`collect()` 在发出 `task_review` 时就用它这一轮已经取到的台账与
state 重写一份（`digest(..., task=, runs=, state=)`，不必再联网），事件 `detail.digest` 指向的就是它。
在此之前，事件只指向**上一次复盘**留下的文件——实测六个陈旧事件分发的摘录是 24 小时前的，
也就是"已经复盘过的那批运行"，照它复盘等于把旧数据再判一遍。**自己读文件前先看 mtime**：
比 `collect` 那次轮询老的摘录，先 `taskruns.py digest <id>` 重生成。

**摘要会说清"为什么到期"**（`detail.dueReason`）：轮数到阈值 → `已有 N 次运行未复盘`；
连续两次失败 → `连续 N 次运行失败`；24 小时没复盘 → `已 N 小时未复盘（期间 M 次运行）`。
以前只有轮数一种措辞，于是 `task_review_max_hours` 触发时也写"已有 1 次运行未复盘"——
看起来像计数坏了，实际是同一天六个任务一起到期（它们上次复盘在同一批，`lastReviewMs` 相同）。

## 4. 复盘怎么做（一次只改一处）

1. **判断有没有白跑**：空输出、失败、或结论与上一轮逐字相同。
2. **按证据归类**：重复行 → 提示词；反复不确定 → 缺步骤或需要工具（派工单）；平台 5xx / 磁盘 → 记录即可，不改提示词。
3. **核对提示词里"会随时间失效"的事实**（digest 看不见这一轴）：digest 的"重复行 / 反复不确定"
   只能说明它在反复推导什么，**看不见"每轮都照做、但依据早已过期"**——同一句错事实在几十轮里
   逐字一致，看起来最稳定。每次复盘逐条核这四类，每条给出一行"现值 = X（命令）"或"已过期，改成 Y"：
   - **时长与节拍**（"N 分钟能跑完"、"每轮隔 M 秒"）：下限常由"粒度数 × 每请求间隔"这类常量决定，
     代码改过就失效；
   - **时区与日期边界**（交易时段、日界线、"某时之前算当日"）：必须按**被观察系统的时区**写；
     凡 `at time zone 'UTC' = '<固定偏移>'` 一类写法，至少拿一个跨冬夏令时的日期验一次；
   - **上一轮/上周的读数**（磁盘余量、覆盖率、条数）：只能是当时的基线，不能当本轮参照；
   - **外部默认值**（许可上限、数据源可用性、账户档位）：会变，且一变就让"跳过/重试"分支走错。
   **没有"现值 = X"那一行就不算核过**；只通读一遍提示词不算。
4. **改提示词时要**：
   - **先取库里当前版本**：`future task show <id> --json | jq -r .prompt > /tmp/task.md`
     （本地副本一定过期；`task edit --prompt-file` 是整份覆盖、没有合并）；
   - 改完 `future task edit <id> --prompt-file /tmp/task.md`，并用
     `future task show <id> --json | grep -c '<关键规则特征串>'` 确认没把既有规则挤掉；
   - **不要顺手传空字符串**：`--model ""` / `--thinking ""` 是**写入空值**，不是"保持不变"。
     不需要改的字段就别传；传了就回读核对。而这类任务多半 `session retention = delete`，
     台账里已经没有 `session_id` 可回溯，**原来是什么值查不回来**，只能按同机其它任务的一致取值补。
   - **改触发时间/周期会改变用户看到的节奏**，先记 `reports/decisions/` 再动。
5. **"请示"必须有一个能落地的地方**：任务的会话跑完就删，它写进报告的"请用户决定"**只有总管读得到**
   （经 `bin/taskruns.py digest`）。所以提示词里凡是让任务"请示"的规则，都要配一个**让决定生效的持久入口**，
   否则同一件事会被反复请示、每轮都重跑一遍判定。本部署实测的次数与事故经过记在 `.future/memory/`。
   做法：由总管维护一份状态（本部署是 `~/.future/pr-sweep/state.json` 的 `holds` 键：
   `{ref, tip, until, why}`），提示词规定"命中就只写一行、不再升级"。**判据落在状态里，不靠每轮重新推导。**
   > **只写进 `journal/` 的决定等于没写。** 任务读不到你的日志，它只读 `state`：对某个 `ref` 无论作出
   > "留着"还是"放弃"的决定，都必须同时落进 `holds`——"留着"= 加一条，"放弃"= 自己执行掉删除、
   > 再删掉那条 hold。只在一份人类可读的记录里表态，任务下一轮照样把它标成"请示挂起"，
   > 直到有人重新决定一次；本部署的实测经过见 `journal/`。
6. **留痕**：`reports/decisions/<日期>.md` 一条（做了什么 / 依据 / 回退 =
   `future task prompt revert <id>`），有必要的用 `future task feedback <run-id> good|bad --note "…"`
   给这一轮打分——台账里那一列空着，复盘就没有历史可用。
7. **收尾**：`python3 bin/taskruns.py reviewed <id>`。不做这步，下一轮不会重新提醒（这是有意的：
   提醒本身要花一次唤醒）。

## 5. 参数（`bin/config.json`）

| 键 | 默认 | 作用 |
|---|---|---|
| `task_watch_enabled` | true | 总开关；关掉就不再轮询台账 |
| `task_watch` | `[]` | 只盯列出的任务 id；空 = 所有启用的任务（新增任务不必改配置） |
| `task_poll_seconds` | 120 | 轮询节流；扫描每 30s 一次，但台账不必那么勤 |
| `task_review_every_runs` | 6 | 攒够几轮要求复盘（按**轮数**算，所以每小时任务 ≈ 6 小时一次；受下表的地板限制） |
| `task_review_min_hours` | 12 | **地板**：同一任务两次复盘之间至少隔多久（只限轮数触发；连续两次失败不被它拦）。为什么需要：轮数阈值的墙钟含义随触发频率变，而任务的提示词不会在几小时内变——没有地板时，每小时跑的任务会被一天复盘四次，四次看的是同一份台账。0 = 不设地板（测试用的就是这个默认） |
| `task_review_max_hours` | 24 | 兜底：有未复盘轮次时，最久多久必须复盘一次 |
| `task_run_seen_cap` | 40 | 每个任务记住多少个已见 run id（去重窗口） |
| `task_anomaly_cooldown_minutes` | 0（代码默认）/ 本部署 30 | 同一任务、同一类异常（`task_run_failed` / `task_run_empty`）**合并上报的冷却窗口**。第一次立即报；窗口内的重复只累加计数，不计事件、不唤醒；窗口过后的那条会写明“此前同类的 N 次已合并”。为什么需要：一个 5 秒触发的命令任务，在依赖服务宕机两分钟里会产出十几条 `task_run_failed`，每条 high 各唤醒一次总管（本部署的实测经过记在 `journal/`）。0 = 关闭合并（自测用这个默认） |
| `task_transient_failure_max_interval_seconds` | 60 | **瞬时失败**：只有触发间隔 ≤ 这个值的任务才适用。同一个任务的某个失败 run 之后还有更晚的 run（按 `startedAt` 判）且它 `completed`，则这个失败**不产事件、不唤醒**——仍是一轮运行、仍算失败（计入复盘与 `digest` 的运行表与「异常」段），只是不再逐次敲醒总管。为什么需要：一个 5 秒触发的命令任务（本部署的 `mesh-deliver`）在依赖服务每次重启时记一条 `Connection refused`，而 5 秒后那条就是 `completed`，于是一天几次重启 = 几次 high 唤醒、每次一整个 run（实测经过记在 `journal/`）。**保守边界**：连续失败（后面那条也失败）、后续 run 仍在跑、`startedAt` 缺失、触发间隔读不出来（`daily 08:00` / `once …` / cron）一律照旧上报；0 = 关闭 |

## 6. 拿不到的东西（别假装有）

- **花费**：`task_runs` 没有 token 列，所以"这次跑了多少钱"查不到；只能按运行时长与提示词长度粗估。
- **过程**：会话已删 ⇒ 工具调用序列、被拒权限、试错轮次都不可得，只有它在答复里的自述。
  ⇒ 想让某任务的过程可复盘，就把它的 `sessionRetention` 改成 `keep`（代价是每轮留一个会话）。

## 7. 重跑之前先看它是否还在跑

定时任务的一轮**可以跑很久**——限流冷却重试会让同一条提示词的运行时长相差一个数量级。
所以"早上看到它还在跑"是正常的，不是卡死。

要命的地方在于**台账只在运行结束时写**：

- 一轮被后来发起的运行打断时，台账里是 `failed / interrupted`、**输出 0 字**，
  与"任务本身崩了"在摘录里长得一模一样；
- 它当时写过的东西只剩自己在临时目录里的日志（有的任务写、有的不写）。

所以复盘见到 `failed/interrupted` + 0 输出时，**先问一句"是不是有人（包括我自己）
在它还没结束时就起了新一轮"**，再谈改提示词。判存活看上一次 run 的 `finished_at`
是否已存在；会话跑完就删的任务只能靠台账。并发起两轮还会让它们抢同一个限流口，
第二轮在里面等，时长因此再翻倍。

### 7.1 第三种成因：agent 自己重启了（和上面两种别混）

台账同样是 `failed / interrupted`、输出 0 字，但**会话没有结束**：宿主（桌面应用）被重新拉起后，
在跑的 run 被丢弃，run ledger 里那条的原因写着 `Agent restarted before completion`；
而会话本身通常自动续跑（`future session status <id>` 仍是 `isStreaming: true`，
`bin/peek.py <id>` 能看到它在重启后接着干）。所以这条与"任务崩了"和"有人起了新一轮"都不同：
**它既不是逻辑错，也不一定白跑**。

见到 interrupted 先按顺序做三件事，**别急着改提示词、也别补派一轮**：

1. **是不是重启**：看宿主进程的启动时刻（`ps -eo pid,lstart,command | grep futureos`）是否落在该 run 的
   started/finished 之间。落进去就是重启，与任务逻辑无关。
2. **仓库有没有被留成半截**（run 在合并中途被杀会留下冻结分支 / armed auto-merge / 锁文件）：
   `git status --short` · `git ls-remote origin 'refs/heads/pr/*'` · `gh pr list --state open` ·
   `ls .git/index.lock .git/rebase-merge .git/rebase-apply`。一次核对比重新派单便宜得多。
3. **那个会话还在不在跑**：还在跑就**不发消息、不补派**——它自己会做完（`bin/send.py` 也会以退出码 3 拒发）；
   已经停了且仓库干净，才考虑要不要重起一轮。

顺带一个会误导人的东西：`~/Library/Logs/DiagnosticReports/future_host-*.ips` 里的
`SIGABRT` / `abort() called` 常常是**测试自己**——`future_host::tasks::tests::claims_a_run_and_dies_child`
故意 abort 一个子进程来验崩溃恢复。看 faulting frame 里的符号名再下结论，别把测试当事故。

### 7.2 第四种成因：常驻会话被历史撑满（压缩腾不出空间）

症状与前三种都不同：状态 `failed`、输出 0 字，但**用时只有几百毫秒**——不是跑坏了，是根本没开始。
error 全文形如：

```
context compaction budget exceeded: protected text and recent history need at least N tokens,
but compacted history can use M
```

判据（两条一起看）：

1. `future session status <id> --json` 的 `contextTokens / contextWindow` 已经很高、`queryCount` 有几十轮；
2. 这个任务的 `sessionPolicy=existing` 且 `sessionRetention=keep`——**每轮共用一条会话**。

于是任何一个"高频 interval + 共用会话"的任务，跑够几小时后都会累积到这个点，此后**一轮接一轮全部瞬败**，
而且每一轮都会让扫描器报一条 high。

**为什么改提示词没用**：压缩会把老历史摘要掉，但"保护文本 + 最近历史"本身就已经超过压缩能用的上限，
空间腾不出来；此时加规则、删几行提示词都不会救，只会让触发更早。

处置：

```sh
future session reset <id> --keep-last 2 --drop thinking,tool-calls,tool-results,attachments --yes
future task run <id> --wait          # 真跑一轮验证，别只看下个周期是否成功
```

`reset` 会打印一条**无损备份**路径（整段历史可写回），先记下来再执行；重跑能把"诊断"和"补一轮产出"一起完成。

长期只有两种稳态：让会话不跨轮累积（`--session-retention delete`，代价是过程不可复盘，见 §6），
或者接受"撞了再重置"。**这属于用户对可见性的取舍，别自己替他改**——把实况、代价、
默认动作写进 `reports/needs-you.md`，并按默认执行。
