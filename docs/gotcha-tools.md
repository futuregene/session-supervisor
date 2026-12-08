# 坑 · D · 脚本与工具

> **何时读**：用 `future` CLI / shell / git 之前

（分类 D；来由与真实经过见 `.future/memory/`，本文件只留机制与判据；goal/worker 类的坑已拆到 [gotcha-goal.md](gotcha-goal.md)。
编号有断档——条目被合并或移走时**不重排**，否则脚本与记录里的引用会指向别处。）

## 已由探针钉住，不再展开

| 坑 | 钉在哪 |
|---|---|
| 判据读 `$HOME` → 本机绿、CI 红 | `check_no_local_identity`（判据刻意与运行者无关；用 `HOME=<CI home>` 复跑一遍） |
| 用了却没 import 的模块静默走 fallback | `check_imports_complete`（`ast` 解析，不信 grep；`except Exception` 包住的调用从不报错就先怀疑它没跑） |

两条的共同点：**一个能自己检查的规矩，就不要靠人记得。**

### D1 shell 工具的每次调用都是**新进程**
- **表现**：用 PID 归属的锁在 `release` 时判定"不是持有者"，锁残留。
- **对策**：锁归属于"回合"而非进程；`release` 直接删文件。任何跨调用的状态都要落盘，不能靠变量。

### D2 `lock.py release` 打印 `not holder; nothing to do` 不等于失败
- **对策**：它 exit 0，且这正是预期（每个 shell 调用是新进程）。判锁是否残留用 `lock.py status`。
- **锁的真实语义**：`acquire` 记录的 pid 是 `python3 bin/lock.py acquire` **自己**，打印完就退出，
  所以后续 `acquire` 看到"pid 已死"不能据此抢占——**超过 `lock_ttl_seconds`（config，默认 900s）
  才可接管**。取舍：宁可偶发重叠，也不要一个崩掉的回合永久阻塞唤醒。
- **连带口径**：**给"已归档"的监督会话发消息 = 起第二个监督回合**；要用当前那条，看
  `state/monitor_session.txt`（它不跟踪，见 [privacy-and-state.md](privacy-and-state.md) §3）。

### D3 `-m "..."` 里嵌套引号会被 shell 截断
- **对策**：多行或含引号的提交信息写进文件，用 `git commit -F <file>`，提交后删掉该文件。

### D4 `future` CLI 的几个易错签名
- `future session status <id>`：**位置参数**，没有 `--session`（`future run` 才有）。
- `future run --help` 里 `--cwd` 写 "default: current directory"：对**既有会话**是误导（见 `gotcha-send.md` A1）。
- `future session set <id> --cwd <dir>`：改 cwd 的正当入口，会连带改 workspace 归属。
- `future session reset` 与 `compact` 都需要 agent 侧支持（CLI 与 agent 是两个独立升级的层）。

### D5 `rg` 的 `--glob`/`-g` 要放在模式之后
- **对策**：`rg -n 'pattern' -g '*.rs' -g '!target'`。

### D6 桌面端 workspace 列表只能新增、不能删
- **对策**：CLI 无法删除条目；要清理指向旧目录的 workspace 得请用户在桌面端侧栏删。

### D11 绝不在 worktree 里跑安装类目标（`make install` / `make install-skills`）
- **表现**：在 `.worktrees/<x>/` 里跑安装，本机技能目录下的内置技能全部变成**指向该 worktree 的悬空软链**，
  worktree 一删就成批断链——agent 每轮加载的技能当场失效。
- **成因**：链接用 `ln -s "$(cd "$skill_dir" && pwd)"`，**绝对路径**取的是"当前 checkout"。
- **对策**：安装类目标**只在主仓 checkout 里跑**；要在 worktree 里验证安装器行为，必须用**临时 `HOME`**
  （`HOME=$(mktemp -d)`），绝不用真实 `HOME`。收工前复查悬空链接数应为 0。

### D12 定时任务的 `add/edit` 不校验 `--model` 与 `--thinking`
- **表现**：不带这两个 flag 时照样打印 `Created task …` 且 exit 0，但库里存的是空 `modelId` / 空 `thinkingLevel`。
  运行期后果：**静默落到"当时的全局默认模型"**（换默认就换模型），思考预算可能是 **0**；
  写错的模型 id 也不报错，而是被替换成 replacement model，而会话、账本、日志里**全都显示你敲的那个 id**。
- **对策**：任何 `task add/edit` 都显式给 `--model <provider>/<id>`（先 `future models --json` 核对存在）
  与 `--thinking off|minimal|low|medium|high|xhigh`；建完**回读核对**（create 的输出不算证据）：
  ```bash
  future task show <id> --json | python3 -c "import json,sys; t=json.load(sys.stdin); \
    t=t.get('task',t); assert t['modelId'] and t['thinkingLevel'], 'flag 没落库'; print(t['modelId'], t['thinkingLevel'])"
  ```

### D12b `task list --json` **不返回** `modelId` / `thinkingLevel`，空值 ≠ 没有模型

- **表现**：`future task list --all --json` 的每条都**没有** `modelId`、`thinkingLevel` 这两个键，
  用 `.get()` 读只会得到 `None`——于是"所有任务都没指定模型"这个结论是**假的**，它只是字段不存在。
  真实值只在 `future task show <id> --json` 里。要给一批任务改模型/思考档位，必须逐个 `show`（40 行约 0.5 秒），
  或直接读任务库 `~/.future/tasks/tasks.db` 的 `tasks` 表（**不是** `~/.future/agent/agent.db`，那个库里没有 tasks 表）。
  读这个库有个坑：`sqlite3 -readonly <该文件>` 会报 `unable to open database file (14)`，同样参数对**副本**却正常，
  根因没核到（怀疑与应用持有的锁/目录权限有关）；可用的读法是
  `sqlite3 "file:$HOME/.future/tasks/tasks.db?immutable=1" "select ..."` 或 Python 的
  `sqlite3.connect(..., uri=True)` + `?mode=ro`。**别用 `immutable=1` 去写**——它会让 SQLite 无视锁。
- **另一半**：`show` 里 `modelId` 为**空串**的任务并不是"没有模型"，而是**运行期吃 `settings.json` 的
  `defaultModel`**（读 `~/.future/agent/settings.json`）。所以"哪些任务在用 deepseek"这个问题，
  答案是 `modelId` 含 `deepseek` **加上** `modelId` 为空的那些——漏掉后者会漏掉真正在跑的任务。
  同理 `thinkingLevel` 为空 ⇒ 不发思考参数（预算 0），不是"默认档"。
- **对策**：筛"用了某模型的任务"时，先用 `show` 取全量，再按
  `is_ds = ('deepseek' in (m or '').lower()) or (m == '')` 判；改完**逐条 `show` 回读**，
  并核对 `trigger` / `enabled` / `nextDueAt` 与改动前快照一致（`edit --thinking` 不该动调度）。
- **别忘夹具**：任务库里有一批"档位/字段本身就是被测对象"的探针（`ZZ-probe-badthinking` → `ultra`、
  `ZZ-probe-nothink` → 空、`PROBE-*-medium` → `medium`、`PROBE-默认参数` → 两字段全空）。
  批量改档位时把它们一起改掉，等于把这些校验悄悄废掉。
- **软删除**：`task remove` 之后 `task show <id>` **仍能读到**，`task list --all` 也会多出一行；
  所以"删干净了没有"不能只看 `show` 有没有输出，要看 `task list`（默认列表不含已删）。
  反过来，**`--all` 的行数不是任务数**：本机 40 行里只有 15 个活跃（`deleted_at IS NULL`），
  剩下 25 行是历史探针与已删任务。"给所有定时任务改设置"这类批量操作，先按 `deleted_at IS NULL` 分清
  活跃与残留——把已删的行一起改是浪费，而把行数当任务数写进报告会得出错结论。
  ```sql
  select count(*) from tasks where deleted_at is null;              -- 活跃
  select count(*) from tasks where deleted_at is null and enabled=1; -- 真会跑
  ```

### D16 `git checkout -- <file>` 会**丢掉整个文件**的未提交改动
- **场景**：为验证一条探针"能不能被证伪"而临时改坏常量，想改回去时用了 `git checkout -- <file>`——
  那一轮对它的**全部**改动一起没了，而自检仍全绿，因为改坏与丢失正好互相抵消，最容易误读成"探针被证伪了"。
- **正确做法**：撤销**一次实验性修改**用**反向 edit**，然后用 `git diff --stat` 确认改动**还在**。
  `git checkout --` 只适合整文件**丢弃**（`state/` 的运行态文件是例外：它们本就该被丢弃）。
- **判别**：验证实验做完后看 `git status --short`——你**预期**改动的文件如果不见了，就是踩了这个坑。

### D17 `future session compact` 可能把会话**打死**
- **表现**：压缩**成功完成**，但此后该会话的**每一次**请求都失败：
  `session persistence is unavailable: … cannot append to a compacted settled run`。
- **成因**：事件存储拒绝对**已有 run 快照**的 run 追加事件；压缩后历史里的 run 都成了快照，
  于是收不下新事件；随后每次请求都在 flush 栅栏处失败。
- **假象**：`session status` 一切正常，`contextPercent` 还变成 **0%**——按"上下文超阈值"的触发器永远不会响，
  卡死只能靠**失败日志**识别。
- **对策**：① 对长期会话别用 `future session compact`（`config.monitor_compact_first: false`）；
  ② 若要用，压缩后**马上**发一句话验证；③ `monitor_roll.py` 的卡死触发器已认这条报错。

### D19 证明"某个修复真的在产物里"：符号检查 + 旧包对照
- **做法（双层证据）**：① 构建侧 `gh run view <run> --json headSha` 必须是目标提交；
  ② 产物侧解开 bundle，`strings -a … | grep -c <新引入的符号>`。
- **关键**：**旧包要一起测**——只有"新包有"不知道是不是巧合；"旧包 0 / 新包 1"才证明这个检查能区分。
- **判据必须来自 `git show <fix>^` 与 `git show <fix>` 的差集**，不能凭"这词看着像这次加的"去猜。
- **不可用作判据**：函数参数名、局部变量名、类型名（会被压缩器改名）；已有符号（两边都有）。
- **判据不可用时的诚实做法**：改用能证明的链条并写明——headSha = 目标提交、下载 sha256 与源一致、
  bundle 哈希与上一版不同。**符号层缺失就说明缺失**，别拿别的数字冒充。

### D20 `future session reset` **不重置** token 与成本统计，但会删掉被丢弃轮次的 per-run 明细
- **累计值**（`session_info` 里的 `tokens_in/out/cache_*`、`total_cost`、`cost_split`）**从原值继续往上加**，
  不会归零——`cost_split` 是逐请求按当时模型价累加，不是用当前模型回头重算。
- **会真的少的是 `runs` 表**：reset 时整表按会话删除，随后只从**保留下来的**条目的 `run_terminal` 标记重建。
  ⇒ 被丢掉的轮次没有 runs 行了。
- **推论**：**任何"对 runs 求和"的用量视图，在 reset 后会比 `session_info` 的累计值小**。两个数不一致不是丢数据，
  而是口径不同（会话累计 vs 可重建的 per-run 明细）。**报数字时必须说明用的是哪个。**
- **恢复**：per-run 明细可从 agent 的 session 备份里重建。

### D20b `session reset` 报"失败"时先别判它卡住：`content_operations` 是**租约表**，空表是常态
- **表现**：对一个大会话跑 `future session reset <id> --keep-last <n> --yes`，CLI 可能被调用方超时掐断，
  或返回 `Timeout expired`；之后每次再试只回 `session history reset is in progress`。
  这时很容易写成"标志位粘住了，只有重启 agent 服务能清"。**这个推论是错的**：按它去让用户重启应用，
  而那次重置其实已经落地——`contextTokens` 从 80 万级降到 16 万级，`isStreaming=false`、`journalFailure=null`。
- **成因**：写入在 **agent 服务进程里**完成，不在那条被你掐掉的 CLI 里；历史备份也由它写，
  几十 MB 的备份要写到小时量级。所以"CLI 已经死了"不证明"操作已经停了"。
- **为什么当时那三条观测是空的**：`content_operations` 只有
  `operation_id / session_id / owner_prefix / expected_revision / kind` 五列、**没有时间戳**，
  且空闲时整表 `select count(*)` 就是 0——它是"进行中的租约"，完成即删。
  于是"没有 `kind='reset'` 的行"在**成功之后**同样成立：这个观测对"没开始/进行中/已完成"给同一个答案，
  本来就不能当判据。`pgrep future` 同理看不见它（真正的写在服务进程里）。
- **正确做法**：① 发起前给足超时（`timeout 540`），别用会让它被掐断的短超时；
  ② 掐断后**不要重发**，用条件等待读会话自己的读数：
  `timeout 540 sh -c 'until [ "$(future session status <id> --json | jq -r .contextTokens)" -lt <阈值> ]; do sleep 10; done'`；
  ③ 要判"真卡住"必须给一个**成功之后不会同时成立**的观测（例如远超预期时长仍回 `reset in progress`，
  且备份文件大小不再增长）；④ 在拿到这种观测之前，写给用户的只能到"还在跑、未判定"——
  "卡住了 / 需要你重启"是另一个结论，代价完全不同（重启会打断所有在跑的会话）。

### D25 屏幕锁着时 `git push` / `gh` 会**无限期挂住**（不是慢，是在等一个不会出现的钥匙串弹窗）
- **判别**：网络正常（`curl https://github.com` 秒回），但 git/gh 无输出直到超时；
  `security show-keychain-info` 回 `User interaction is not allowed` ⇒ **不是仓库问题**。
- **`gh` 会误导**：同一状态下 `gh auth status` 说 token invalid——**不是过期，是读不到**。别照着它去 `gh auth login`
  （同样会挂，还会覆盖掉能用的凭据）。
- **处置**：① 所有网络 git/gh 调用都套 `timeout`；② 挂住时把工作留在**本地已提交**的分支，在 `journal/` 写明
  "待解锁后推送"，下次唤醒再试；③ **不要**把 token 塞进 remote URL 或环境变量（属凭据，禁止）。
- **为什么值得记**：只有**需要凭据的操作**会被它打到，本地命令全都照常——表现很像"偶发网络故障"。

### D26 「0 个测试」不等于「夹具不运行」——模块可能根本没编译进来
- **判据（照做即可）**：看到 `0 tests` 先分三件事——
  1. **模块在那个 flavour 里编译进来了吗**（`#[cfg(feature = …)]`、`cfg(not(test))`、`cfg(target_os)`）；
  2. **测试名过滤器**是否写错（命中 0 个也会静默通过）；
  3. 以上都排除后，才谈"夹具没触发"。
- **为什么贵**：把"没编译"当成"覆盖不到"会多写豁免；当成"已覆盖"则给一个**根本没跑过**的夹具挂上"已验证"。

### D27 Windows 上这套设施的五个静默坑（第一次在 Windows 装时逐条踩到）
- **CRLF shebang**：`core.autocrlf=true` 下 checkout 出来的 `bin/*.sh` 是 CRLF，Git Bash 对每一行都回
  `$'\r': command not found`，`watchd.sh` 起不来，唯一症状是 `state/health.json` 一直旧。
  药方是仓里的 `.gitattributes`（`*.sh text eol=lf`）+ `check_shell_syntax` 对 CRLF 直接判红。
  **老 checkout 要 renormalize**（`git rm --cached -r . && git reset --hard`），否则属性文件改不动盘上已有的字节。
- **`subprocess(..., text=True)` 用 locale 解码**：Windows 简体中文机器上是 gbk，而 `future` 输出 UTF-8，
  于是**只要哪个会话标题带中文，解析就抛 `UnicodeDecodeError`**（`session list` 一挂，扫描器就瞎）。
  药方：所有 `text=True` 一律带上 `encoding="utf-8", errors="replace"`。
- **bash 不在 PATH 上**：`bin/watchd.sh`、`wake.sh`、`send.py` 的中继、`liveness --ensure` 都要真 bash。
  Git Bash 在 `C:\Program Files\Git\bin`，默认不进 PATH；**而且已启动的进程看不到之后改的 PATH**（改完不重启不生效）。
  药方：`toolpath.bash_exe()`（`$BASH` → PATH → Git Bash 前缀 → `/bin/bash`），脚本里别再写 `"bash"`。
- **`watchd.sh` / `wake.sh` 的"干净 PATH"在 Windows 上把解释器也清掉了**：那串
  `/opt/homebrew/bin /usr/local/bin …` 在 Windows 上一个都不存在，`command -v python3` 落空后回退到
  `/usr/bin/python3`（也不存在）——守夜进程起得来，但什么都不跑。药方：`uname` 判 MINGW/MSYS/CYGWIN 时
  **追加继承来的 PATH**（Git Bash 里它已经是转换过的 Windows PATH；只按冒号切，Windows 路径带空格）。
- **同一个目录有两种写法**：`session new` 回 `D:/repo`，`session list` 回 `D:\repo`。
  `exclude_cwd_prefix` 原来是裸 `startswith`，于是**总管会扫到自己的会话**（自我唤醒的死循环）。
  药方：`scan.cmp_path()`（两侧都过 `normcase`+`normpath`），比较还要求分隔符边界，
  免得 `D:\repo` 顺手把 `D:\repo2` 也排掉。
- **推论**：`.sh` 不能直接当 `argv[0]` 起（Windows 上不是可执行文件），`wake.sh` 必须由 bash 拉起来。
- **pid 有两套编号**：Git Bash 的 `$$` 是 MSYS pid（这台机器上是 311 这种小数），Windows 进程表里
  是 23452——`liveness.py` 拿文件里的数去 `OpenProcess`，必然说"没在运行"，而扫描器明明每 30 秒在写日志。
  药方：`watchd.sh` 写 `/proc/$$/winpid`（没有就退回 `$$`），重复启动的判断也用 `ps -W` 的第 4 列
  （WINPID）而不是 `kill -0`；升级时用 `_any_alive` 同时按两套编号查，免得旧 pid 文件让新进程误判后起第二份。

### D28 管道里的 stdout 是**本机代码页**，不是 UTF-8（唤醒卡因此整卡乱码）
- **症状**：手机端唤醒卡是一整片乱码（`# 一次唤醒回合` 变成 `# һ´λ½ÐѻغÏ`），而回复本身正常。
  模型那边收到的也是乱码——坏在**生成与传递之间**，不在模型。
- **成因**：Windows 上 Python 的 stdout 若不是终端而是管道，编码取**本机 ANSI 代码页**（简体中文即 cp936），
  与 `sys.getfilesystemencoding()` 无关、与 `PYTHONUTF8` 无关（只是没设）。实测
  `b'# \xd2\xbb\xb4\xce...'` —— 这就是 "一次唤醒" 的 GBK 字节。
  `wake.sh` 用 `"$("$PY" .../turn_prompt.py")"` 把这些字节捕获成参数，Git Bash 的 msys 运行时按 **UTF-8**
  转 UTF-16 交给 `future.exe`，非法字节被就地毁掉，于是整段中文成了乱码。
- **药方（两层，缺一不可）**：
  1. 打印中文的脚本自己在 `main()` 开头调 `toolpath.utf8_stdout()`（`stdout.reconfigure(encoding="utf-8",
     newline="\n")`，stderr 用 `backslashreplace` 免得诊断自己崩）；
  2. `wake.sh` 里 `export PYTHONIOENCODING=utf-8` + `PYTHONUTF8=1`，覆盖这条链路上被它拉起的其它脚本。
  只做第 2 层不够：脚本还会被 shell、定时任务、自测各自以不同环境启动，"谁打印谁负责"才闭合。
- **别只看字面**：`print()` 成功不代表对。判据是**字节**——`python3 bin/turn_prompt.py | xxd` 或
  子进程 `capture_output=True` 后 `.decode("utf-8")`。`bin/selftest_prompt.py` 现在按这条判据锁住它
  （剥掉 `PYTHONIOENCODING` 起子进程，断言字节可 UTF-8 解码且等于 `compose()`）。
- **同一根源的另一个表现**：`bin/peek.py` 在没设 `PYTHONIOENCODING` 时，打印中文标签直接
  `UnicodeEncodeError` 崩掉（cp936 编不出 `\ufffd`），看到的是"脚本坏了"而不是"编码错了"。

### D29 Windows 上「守护进程静默死掉」：控制台一关，整棵树收到 CTRL_CLOSE_EVENT
- **症状**：总管**完全不醒**，也不报错。用户问"你怎么没被唤醒"。`liveness.py` 说
  `watchd pid N is not running`、`state/health.json` 老了几百秒，而 `logs/watchd.log` 最后一行只是
  正常启动记录，没有 `stop`、没有异常。
- **两条判据，分开看**：
  1. 任务计划程序的 `LastTaskResult` = `3221225786`（`0xC000013A`）⇒ 这是 `STATUS_CONTROL_C_EXIT`，
     即**控制台被关掉/Ctrl-C**，不是脚本逻辑错。正常退出是 `0`。
  2. 进程是**从 agent 的 shell 里**被拉起来的（`liveness.py --ensure` 在场），而不是由调度器直接拉起
     —— 那条链上它继承了那个控制台。
- **成因**：`subprocess.Popen(..., start_new_session=True)` 在 Windows 上是**静默忽略**的
  （POSIX 参数），所以 `--ensure` 拉起的 watchd 与调用者同一个控制台；那个控制台消失时，
  Windows 给整棵树发 `CTRL_CLOSE_EVENT`，bash 直接死，**不执行任何 trap**。
  同一台机器上同一天连起的三个实例都是这么没的。
- **药方 1（代码，已修）**：Windows 上用 `creationflags=CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS`，
  子进程根本没有控制台可丢；POSIX 仍用 `start_new_session=True`。
- **药方 2（调度器，必须做）**：`RestartOnFailure` **兜不住这种死法**——任务被判为已结束，
  停在 `Ready`、`NextRunTime` 为空，999 次重启一次都没触发。让**调度器判活**：登录触发器加
  `PT5M` 重复间隔 + `MultipleInstancesPolicy=IgnoreNew`（活着的那次被直接跳过）。
  这是唯一一个**不依赖本进程自己**的兜底；`liveness.py --ensure` 只能在有人唤醒时救场，
  而"没人醒"恰好就是它死掉的后果（死锁）。
- **判据用退出码，不要用"日志没有报错"**：`Get-ScheduledTaskInfo` 的 `LastTaskResult` 是唯一能区分
  "被杀"与"自己退"的字段。`0xC000013A` 基本等于"控制台没了"。

### D30 同一份任务可能在多台机器上跑：**别用远端分支当租约**，用本机锁 + 让 push 撞车
- **场景**：一个定时任务在多台桌面端各自触发，操作同一个远端分支 / 同一个 PR。
- **先纠正一个曾经写在这里的错误药方**：本文件早先推荐"远端分支 `<prefix>-lease-<user>`，tip 一个空
  commit 记持有者，TTL 到期可接管"。**这条已废弃**，业务仓 `AGENTS.md` 现在明确不要跨机租约，
  原因是它自己引入了新的失败模式：
  - 持有者死掉后，别的机器要空等一个 TTL；TTL 又必须小于触发间隔，于是**跑得久的合法一轮会在自己
    还活着时租约过期**，别人接管、两边同时动同一个分支；
  - 租约的"认自己"依赖机器名/标记的编码一致性，机器名经过 PowerShell → git 参数编码后可能变形，
    认错就把自己的租约当成别人的，每轮都自锁跳过；
  - 它是个**额外的分布式状态**，要自己实现原子性与过期，而 git 已经有一个：push 本身。
- **现在按业务仓 `AGENTS.md` 的做法**：
  1. **本机串行化用文件锁**，且只锁必须串行的那一段：`$(git rev-parse --git-dir)/finish.lock`，
     用 `set -o noclobber`（PowerShell 用 `[System.IO.File]::Open(..., 'CreateNew', 'Write', 'None')`）
     覆盖"合并进 `dev-<user>` + push"这一个临界区。实测：两个会话同时 `git merge --no-ff`，
     六轮里零轮干净（`index.lock` 冲突）。锁等 10 分钟就放弃并报告，超过 10 分钟的锁视为死掉的
     会话，删掉并说明。
  2. **跨机器靠 push 撞车来解决**：`git push origin dev-<user>` 被拒 ⇒ `git fetch origin`、
     rebase 到 `origin/dev-<user>`、重跑受影响的检查、再 push。**永远不 force**（合并后的 post-merge
     reset 除外，且必须 `--force-with-lease`）。这条不需要任何共享状态：远端 ref 本身就是 CAS。
- **所以本设施派出的这类任务（如巡检）判定"要不要动手"仍然只需要看本地事实**：`git worktree list`、
  分支与 `origin` 的差异、有没有 open PR。**不要**再去读 `pr-sweep-lease-*` 之类的东西——
  `origin` 上不该有它。
- **PowerShell 5.1 的两个必踩点**（写这类脚本时真踩到）：
  - **`$HOST` 是保留变量**（自动变量 `$Host`），赋值直接报 `Cannot overwrite variable Host`；
    同一族还有 `$HOME`、`$PID`、`$?`。用 `$SWEEP_HOST` 这类带前缀的名字。
  - **原生命令的 stderr 会被 PS 当成错误记录**（`To <remote>`、`Everything up-to-date` 都会红屏），
    用 `$null = git … 2>&1` 收掉，判据只看 `$LASTEXITCODE`——不要靠输出里有没有 "error" 来判胜负。

### D31 改定时任务提示词前**先读库里那份**，不要从 `.private/` 的旧副本改

**症状**：把另一个会话刚改进的规则整段抹掉，而且没有任何报错——任务照常跑，只是少了那几条规则。

**实测（我自己踩的）**：要给「dev 分支 PR 合并」加一条租约规则，
我从 `.private/pr-sweep-prompt-v13.md`（我上午自己存的副本）改出新文本再 `future task edit --prompt-file`。
而**另一个会话在同一小时把任务库里的版本升到了 v15**（加了「`cancelled` 不是红」等一整段，还把
"每 3 小时值班"改成"由触发器决定"）。我的写入按"整份替换"生效 ⇒ v15 的内容被 v13 基线覆盖，
版本号跳到 16，**只有从 v15 才开始存在的段落消失**。

**为什么这是个通用坑，不只是粗心**：
- `future task edit --prompt-file` 是**整份覆盖**，没有合并、没有"基于最新版本"的前提检查；
- 任务库是**多会话共享的可变状态**（另一个会话/桌面面板/手机都能改），而 `.private/` 的副本是**快照**；
- 失败完全静默：语法合法、长度合理、任务照常运行。

**规定**：
1. 改任何定时任务提示词，**源文本先用 `future task show <id> --json | jq -r .prompt` 取库里当前的**，
   改完再写回；`.private/` 里只留**改完后**的版本，别拿旧副本当基线。
2. 写回后立刻**逐条核对**你想要的规则与**你不该丢的规则**都在：
   `future task show <id> --json | grep -c '<每条关键规则的特征串>'`。
3. 发现版本号跳了不止 1（例如你以为会变 14、结果变 16），**立即怀疑有人插进来改过**：
   ```bash
   sqlite3 ~/.future/tasks/tasks.db \
     "select version,status,length(prompt) from task_prompt_revisions
      where task_id='<id>' order by version desc limit 8;"
   sqlite3 ~/.future/tasks/tasks.db \
     "select prompt from task_prompt_revisions where task_id='<id>' and version=<丢失的版本>;" > /tmp/recovered.md
   ```
   **每一次写入都会留一个 revision 行**，所以被覆盖的版本能从库里原样取回——这是补救的唯一依靠，
   也是这条规定值得写成流程的原因。

### D32 相邻字符串字面量会**静默拼接**：`"--note" "…"` 是一条参数，不是两条
- **表现**：`future session approve <sid> <rid>` 永远返回 `unknown option: --noteauto-approved …`（rc=1），
  而调用方照旧把这条请求记成「已批准」——于是**自动批准从上线起一次也没成功过**，账本却全是「→ approve」。
  同一行里 `approved += 1` 写在 `if not dry:` 里、与 `rc2` 无关，失败因此没有出口。
- **判据**：凡把参数列表写成多行、又在中间漏掉逗号的地方，`python3 -c "print([...])"` 打一次就看得见；
  **更可靠的是给 argv 单独一个函数**（`approvals.py: approve_argv`）让自测钉住形状，
  而不是靠读代码时眼睛不滑。
- **配套规矩**：外部命令失败（`rc != 0`）时不要计作成功，也不要只写进「已批准」那种单面账本——
  要么写 `failed` 并算进预算，要么重试，二者都不能悄悄吞掉。
- 探针：`bin/selftest_deny.py` 的 `approve argv` 一条（19 个用例里的最后一个）。
- **同一处的下一层**：修好 `--note` 之后，让 approve 失败的换成了**请求 id 的键名**——agent 给的 payload 是
  `approval_request_id`（snake_case），而脚本读的是 `requestId`/`id`，于是 argv 里送下去的是字符串 `None`，
  CLI 回 `approval request `None` is not pending`，账本记 `failed`。判据同上：**拿一次真实的 payload 核键名**，
  不要按命名习惯猜；`bin/selftest_approvals.py` 现在同时钉住三种拼写与“payload 用哪一种”。
- **成本一层**（同一轮发现的）：`auto` 原来对**每个会话**跑一次 `future session approvals`，几百个会话就是几百个
  CLI 子进程/轮，每个都留一对 `~/.future/cli/logs/cli.<pid>.log`。取数已收窄到“可能变过的会话”
  （`approvals.py: candidates()`）；两条信号必须**实测**而不是推理得出：停在权限请求上的会话 `isStreaming` 仍为 true，
  请求出现时该会话的 `updatedAtMs` 会跳变。取数方式可以省，决策规则一条都不能省。

### D34 `cd` 只改 `$PWD`；`.NET` 的 `[System.IO.File]` 仍按**进程启动目录**解析相对路径

本机的 shell 工具每次调用都是新进程，且**进程 cwd 固定为调用方的会话目录**，`cd` 改的只是 PowerShell
自己的 `$PWD`。于是同一条命令里会出现两套解析规则：

```
cd $env:TEMP
$PWD                                  → C:\Users\me\AppData\Local\Temp
[System.IO.Directory]::GetCurrentDirectory()
                                      → D:\<会话 cwd>        ← 没跟着 cd 变
[System.IO.File]::WriteAllText('rel.txt', 'x')      → 落在 D:\<会话 cwd>\rel.txt
Select-String -Path 'rel.txt'                      → 读的是 $PWD 下的那个
```

**两边都"成功"**，所以脚本不会报错——它写进了 A 仓、读的却是 B 仓的文件。

- **表现**：批量改文件"全都改成功了"，但目标目录里没有改动，另一个仓（常是主 checkout）多出未提交修改；
  别人的会话随后看到脏工作树，还以为是自己的。
- **实测**（Windows + PowerShell 5.1，可复现）：`cd $env:TEMP` 后 `[System.IO.File]::WriteAllText('rel-probe.txt','x')`，
  文件出现在**会话 cwd** 而 `$PWD` 指向 TEMP；`Test-Path 'rel-probe.txt'` 返回 `False`——PS cmdlet 找不到它。
- **对策**：**凡是 `.NET` 静态方法 / `[IO.*]` / 某些库的 API，一律传绝对路径**。
  要在脚本里批量改文件，先 `Push-Location` 并按 `$PWD` 拼绝对路径，或直接用 `Join-Path` 得到绝对路径再传。
- **连带**：`cd <不存在的路径>` 只打印错误、**不终止脚本**，后续相对路径继续落到旧目录上——
  这类失败不会让退出码变红，所以"命令没报错"不能证明它跑在你以为的目录里。
- **自检**：收尾时 `git -C <目标仓> status --short` 与主 checkout 各看一次；
  批量写之后**必须**回读目标文件（例如 `grep` 新内容），不能只看命令没报错。

### D33 用户**正在现场驱动**的会话不要替他批准
- **表现**：用户在某个会话里逐条试「哪些请求不该通过自动审批」，而总管那层的 yolo 自动批准
  会把请求放行——既覆盖他刚点下的拒绝，又让被测对象失去意义。
- **做法**：`state/approval-exclude.jsonl` 一行一条 `{"session": "…", "until": "<本地时间>"}`，
  `approvals.py` 读到就跳过该会话（到期自动失效）。放 `state/` 而不放 `bin/config.json`：
  它点名的是一台机器上的某次会话，不该进 git。
- **反例**：`bin/config.json: exclude_sessions` 只放**长期**排除（例如总管自己）。

### D-假红 报"仓库里有个既有的红"之前，先用 CI 用的工具链复现一次

- **现象**：有人（或两个会话各一次）报告某文件在主干上 clippy 报错、说会让下一个 PR 的 lint job 变红，
  其中一个准备开修复分支。用**仓库 pin 的那一版**工具链跑同一条命令，却是零告警。
- **机制**：`cargo`/`clippy-driver` 会被包管理器装的版本遮蔽。更新的一版**不一定**报得更多——
  旧的 Homebrew 版可能报新版不报的 finding，而 CI 用的是 pin 的版本，于是"主干是红的"在 CI 里根本不成立。
  这类误报的代价不是白干一次：**会有人为不存在的问题改主干**；反过来，真红若被当成"上次也报了"的噪音就会被忽略。
  两侧都贵。
- **判据**：任何"xx 在主干上是红的"的结论，必须在 **CI 用同一个工具链**下复现过才成立。
  ```bash
  # 版本号以仓库的 rust-toolchain / CI 配置为准，别凭记忆写
  export PATH="$HOME/.rustup/toolchains/<pin>-$ARCH-apple-darwin/bin:$PATH"
  which cargo clippy-driver            # 确认没落到 /opt/homebrew 或 /usr/local
  cargo clippy -p <crate> --all-targets --no-deps -- -D warnings
  ```
  `--no-deps` 只编这一个 crate，几秒到几十秒；`--all-targets` 必须带上，CI 跑的就是它。
- **附**：报红时把命令、工具链版本、`Finished`／告警原文一起贴出来；只说"我这边 clippy 报错"，
  接收方无法判断是真红还是版本差。

### D-app 探活 别用 System Events：它把 TCC 弹窗记到终端头上，而且"点了不允许"不会停

- **症状**：用户的终端应用（Ghostty/iTerm/…）反复弹「"'X' 想要控制 'System Events'"」。点"不允许"，
  下一轮换个会话还会再弹。用户以为是终端有问题。
- **机制**：`osascript … tell application "System Events" …` 发的是 Apple Event，而 TCC 把**调用者**归因到
  承载 shell 的终端应用，于是弹窗写的是终端名。拒绝只对**那一次**请求生效，调用方（agent 会话）并不知道自己被拒，
  下次照样再问；而它要的答案（某个 app 是否在可见应用列表里）本来不需要 Apple Events。
- **判据**：探活/枚举窗口用不需要授权的接口——`lsappinfo info -only bundleid <name>`、`CGWindowListCopyWindowInfo`、
  或直接看进程表与 `open -Ra <app>` 的退出码。**只有确实要驱动 UI（点击/敲键/读控件）时才用 System Events**，
  那时应当由用户当场授权，而不是让它在后台反复弹。
- **别用 PATH 遮蔽去修**：把 `~/.local/bin/osascript` 放前面只会让"你自己那个工具 shell"里不弹；
  用户的登录 shell 里 `which -a osascript` 仍先命中 `/usr/bin`（`~/.zshrc` 后面还会有若干行继续 prepend，
  把先前的目录挤到后面）。**判据要写成 `zsh -lc 'which -a osascript'` 的第一行**，不是"我这边跑通了"。
  往 PATH 里插一个遮蔽系统工具的 shim，还会影响所有脚本和用户自己的手动调用——代价大于收益。
- **真正的修法在指令侧**：写给会话的话里不要出现"用 System Events 看可见应用列表"；改成 `lsappinfo` 或进程表。
  一条会反复触发的弹窗，根因通常是**我们自己的措辞**，而不是用户机器上的某个开关。

### D-cli 换掉 `~/.future/bin/future` 不会换掉正在跑的 `future host`：全部 CLI 报 "Incompatible Future Agent"

- **症状**：所有 `future …` 子命令（`session list`、`status`、`send`、`peek`、`task`、`life-docs`）
  一起失败，错误是同一条：
  `Incompatible Future Agent: Agent version <A> does not match client <B>; local startup is forbidden`。
  会话本身**还在正常跑**（它们的 run 由已在运行的 Agent 提供），所以看起来"一切正常、只是我看不见东西"。
- **机制**：`~/.future/bin/future` 被替换（重新构建/安装，例如本地开发装了个 `+local` 构建）时，
  已经在跑的 `future host` 进程仍是**旧镜像**——`/proc/<pid>/exe` 会显示 `… (deleted)`。
  新 CLI 与旧 Agent 的协议版本对不上，于是拒绝连接，并且因为已有 Agent 在跑，也不肯另起一个本地 Agent。
  实测：host 起于 08:41（旧构建），磁盘上的二进制 09:10 被换 → 09:08 起 `session list` 全红。
- **判据**：`tr '\0' ' ' < /proc/$(cat ~/.future/agent/agent-instance.json | python3 -c 'import json,sys;print(json.load(sys.stdin)["pid"])')/cmdline` 与
  `stat -c '%y' ~/.future/bin/future` 一比：进程启动时间**早于**二进制 mtime，就是它。
  `ls -l /proc/<pid>/exe` 显示 `(deleted)` 是决定性证据。
- **修法**：重启 host（停掉那个 `future host` 再起 / 重开 FutureOS 应用），让 Agent 与 CLI 用同一个二进制。
  **没有环境变量能绕过版本握手**，也不要绕过：Agent 与 CLI 协议可能真变了，硬连有写坏 `agent.db` 的风险。
  重启会杀掉**所有在跑的 run**（含正在答用户的那一条），所以要么让用户动手，要么先回一句再等下一轮。
- **对总管的后果：静默变瞎**。唤醒链是 `scan.py → decide.py → wake`，scan 全红 → 事件扫不进来 → 不唤醒，
  而 `liveness_minutes`（180）即使到点也要靠 CLI 才能醒。所以 `bin/blind.py` 在 `watchd.sh` 里紧跟 `scan.py`：
  连续 2 次同错误就 `notice.py add` + 重写 `reports/blind.md`，恢复时只打一行。
  **排查入口顺序**：`reports/blind.md` → `state/health.json`(带 stderr 原文) → `grep -i blind logs/scan.log`。

## `taskruns.py digest` 的输出是**快照**，不是实时状态

`bin/taskruns.py digest <task-id>` 只把摘要**写进** `state/task-digests/<task-id>.md` 就返回路径，
之后文件不会自己更新。隔一段时间再 `cat` / `sed` 那个文件，看到的是**它上次被生成时**的台账，
里面那条 `running` 可能早已完成——实测因此把一轮 16 分钟就跑完的任务误判成"卡了 54 分钟"，差点为它派工单。

- 要现在的状态：**重新跑一遍 `bin/taskruns.py digest <task-id>`**，或直接问权威来源
  `future task runs <task-id> --limit 2 --json`（字段含 `status` / `startedAt` / `finishedAt` /
  `resultSummary` / `errorMessage` / `finishReason`）。
- 判断"卡住"的门槛要用**同一任务的历史用时**做基线（本例 12–40 分钟都出现过），
  别用"我这个模型觉得久"。
- 凡是"我在某个文件里读到它还没结束"这类结论，先问一句：**这个文件是谁在什么时候写的**。

## 符号链接的 `node_modules` 会让 expo 原生模块解析不到——mobile/desktop 测试要么 `cp -R`，要么别测

实测（一次 mobile 测试准备时）：为了让一个 worktree 跑手机测试，用**符号链接**把主仓的
`node_modules` 链进来，结果 `TimelineCardChoice`、`AppearanceSettings` 等 **6 个套件**报
`Cannot find native module 'ExpoClipboard' / 'ExpoLocalization' / 'FileSystem'`。
换成 `cp -R` 真实副本后**立刻全绿**；同样的套件在主仓一直是绿的。所以报错是**链接造成的**，不是代码问题。

机制：expo 的原生模块解析会沿真实路径找 `node_modules/expo-*`，符号链接让解析停在链接目标之外，
于是它看不见自己的原生包。**它不是"有时能用"的坑——所有 expo 原生模块都会一起消失**，
而报错文字（"Cannot find native module"）又很像缺依赖，最容易让人去 `npm install` 一圈。

**做法**：
- 需要在一个 worktree 里跑 mobile/desktop 测试，就用 `cp -R` 建真实 `node_modules`（慢，但只有这一步能给你真信号）。
- 收尾时**先 `rm -rf node_modules` 再 `git worktree remove`**：否则删掉工作树会留下指向已删路径的悬空链接，
  而 `node_modules/@future-os/*` 这类链接是**主检出共享**的——一个人删了临时工作树，这台机器上**所有人**
  的 mobile/desktop 测试都会 `Cannot find module '@future-os/git-graph'`（修法是把链接重新指向
  本仓 `packages/`，并清掉已不存在包的残留链接）。
- 收尾顺手扫一遍：`find node_modules -maxdepth 1 -type l ! -exec test -e {} \; -print`，有输出就说明留下了悬空链接。

## 等待要用条件，不要用固定 `sleep`：一次调用内的等待粒度与跨调用的轮询是两件事

- **症状（两类，代价差一个数量级）**：
  1. **固定等满**：`sleep N; <探测一次>`。N 按"预计耗时"写死，所以每次都在等满，任务提前完成也照样睡到 N。
     实测某日 253 次这种写法里 **242 次是无条件等满**，共 12.03 h，占工具时间 **44%**；其中 17 次直接把调用顶到 600 s 上限被中断。
  2. **撞上限**：单条 `shell` 调用被钳在 600 s（传更大的 `timeout` 会被截到 600），命令被中断、输出截断，
     会话随后往往重发同一条——**同一段工作被付两遍**，被中断那半的副作用（半截写入、半截采集）还不回滚。
- **一次调用之内：条件等待，粒度可以很细**（完成即返回，**不新增模型回合**）：
  ```sh
  timeout 540 sh -c 'until <完成判据>; do sleep 5; done'   # pgrep / 产物出现 / DB 行数 / 日志尾行
  ```
  完成判据要能取到（`pgrep -f`、`test -s <产物>`、`sqlite3 … select count(*)`、`tail -1 <log> | grep`）；
  必须带 `timeout`（略小于 600），否则条件永不成立时会撞上限被中断。
- **跨调用之间：轮询间隔取 2–5 分钟**。只有"任务真的超过 ~9 分钟、必须跨调用"时才起后台：
  `nohup <cmd> >log 2>&1 &`，然后每次调用读一次日志尾部。**这一步才新增模型回合**（每回合重新 prefill 上下文），
  所以别每 30 秒来一次——那会把省下的等待时间换成 token。
- **怎么量化**：按 run 内相邻事件切分（`→assistant` 的间隔归模型输出、`→tool` 归工具执行），统计工具耗时分布、
  `sleep` 声明值与实际耗时之比、撞 600 s 上限的次数与占比。**分布集中在长尾**时，改"怎么等"比换模型更有效。

## `transcript --grep` / `peek.py --grep` 是**子串匹配**，不是正则——写错的模式静默返回 0 命中

- **症状**：想一次找几个词，写成 `--grep "要我\|下一步"` 或 `--grep "25\.2"`，输出 `entries=0`，
  看起来**和"这段文本里没有这句话"完全一样**。而真值可能是有的。
- **实测（同一会话同一段文本，四次只差写法）**：`--grep "25.2"` → `entries=1`；`--grep "25\.2"` → `entries=0`；
  `--grep "成片|final_film"` → `entries=0`；`--grep "成片"` → `entries=1`。**转义与 `|` 交替都不生效，也不报错。**
- **为什么贵**：它被用在两个"判据"位置上，两处都会把"查过了"读成"没有"——
  ① `docs/gotcha-send.md` 用 `peek.py --grep "<特征串>"` 确认消息送到（那是纯子串，最好别在里面写正则元字符）；
  ② 复盘别人的收尾时用 `--grep` 找"还要不要我做什么 / 未实现 / TODO"，0 命中就写成"无遗留动作"。
  第二处尤其危险：**结论是对的场合也看不出来它是蒙对的**。
- **怎么办**：
  - 一次只查**一个字面串**，要多个词就分别查（一条 shell 里循环，别用 `|`）。
  - 真要组合判断，用 `grep -E` 接在管道上，别指望 `--grep`。
  - 报告"0 命中"时同时写出**你查的那个字面串**，让下一个人能复核它是不是写错了。
  - 想确认"末条消息有没有提问"，子串查完再看位置：`… --grep "？" --limit 20` 打出的位置号
    若都小于末条记录的位置号，才算"末条没问"；只看 `entries=0/1` 说明不了在哪一条。

## A22. 换了 `/opt/homebrew/bin` 下的二进制再重启时，**重启脚本自己会把服务打成瞎的**：run 全部 28s `interrupted`，扫描器同时 `transport error`

**两个症状，一个动作**：

- 台账里 `task_runs` 每条都是 `status=failed`、`errorMessage=interrupted`、**用时恰好 28s**、
  `resultSummary` 为空；`finishNote` 写「the tasks loop started and found this run still marked
  `running`: the process that claimed it is gone, so its conversation is the only record left」。
  没有 crash report（`~/Library/Logs/DiagnosticReports` 里没有 `futureos`），日志里也没有 panic——
  所以它看起来**不像崩溃**，容易被当成"这几个任务的提示词坏了"，于是去改提示词（改了也没用）。
- 同一段时间里 `logs/scan.log` 一轮一轮地报
  `session list failed rc=1: unable to connect to Future Agent (…/run/agent.sock: transport error)`，
  `logs/decide.log` 只剩 `agent unreachable (rc=1); deferring … wake`：**事件扫不进来、心跳也唤醒不了**，
  整段时间没有任何一次唤醒。`reports/blind.md` 会写下来，但**要等你先能跑起一个 run 才读得到**——
  也就是说这段时间里没有人会知道，除了事后。

**判据是 onset，不是错误文本**：把每个任务的 `future task runs <id> --json` 按时间排开，
某次之后全部失败、之前全部 completed，且**多个互不相关的任务在同一分钟附近一起变红**
→ 结构性原因，不是任务自身。再对一下 `ls -l /opt/homebrew/bin/future*` 的 mtime：
若失败起点紧跟一次 `make install`，就是它（安装后的第一轮开始全灭，安装前最后一轮还是 completed）。

**根因不是"旧进程还在跑"，而是手写的重启脚本。** 那种"等 N 秒 → `SIGTERM` 旧 pid → 起新的"脚本
若以**旧 pid** 判活（`kill -0 $OLD`），旧进程一死它每轮都判定"该再起一次"，于是每 20–30 秒起一个
新 app，`agent.sock` 被反复换掉：CLI 哪一次连上都算运气（→ 扫描器与心跳 rc=1），认领 run 的进程
在 28 秒内被换掉（→ 每个 run `interrupted`）。`make install` 只是让版本对不齐**成为可能**；
把症状拉长成几个小时的，是这个循环——`launchctl submit` 起的脚本不会自己退出。

**怎么查（两条命令）**：`grep -c "restarted, pid" <重启脚本的日志>`——**不等于 1 就是它**；
`ls -l ~/.future/run/agent.sock` 的 mtime 每半分钟在动是旁证。日志里成百上千行 `starting …`
说明脚本还在循环，先 `launchctl remove <label>` + `pkill -f <脚本>` 再谈其它。

**怎么修**：停掉循环，然后**只起一次** app。重启脚本的判活对象必须是"新的那个进程"
（`ps -o command= -p <新pid>` 看着是 `/opt/homebrew/bin/futureos`），不是"旧 pid 还在不在"；
它也不许自己重试——起一次、判一次、不对就退出，把日志留给下一个人。

**怎么验**（"进程起来了"不算证据，三句都要有）：
1. `grep -c "restarted, pid" <日志>` == 1；
2. `future session list --json | jq '.sessions|length'` 间隔一个扫描周期**连跑两次**，都返回同一个非零数
   （rc≠0 或数量在动，就说明 socket 还在被换）；
3. `future task runs <task> --limit 1 --json`：**28 秒是死亡线**，跑过 28s 还没 `failed` 才叫活，
   等它 `completed` 再算修好。

## A23. 重装二进制后重启 app，会把正在跑的长任务整轮打死：台账写 `interrupted`，没有崩溃报告

**症状**：某个定时任务某轮 `status=failed`、`errorMessage=interrupted`、`resultSummary` 为空，
`finishNote` 写「the tasks loop started and found this run still marked `running`: the process that
claimed it is gone」。**与 A22 的区别**：只有**那一个任务**变红，扫描器全程 ok、其它任务照常
`completed`，耗时也**不是 28s**——长跑类任务（采集、批量抓取）平时本来就要跑几小时。它那轮的
会话末尾会明说「the Agent was interrupted after this shell call was issued and before its result
was recorded」。

**根因**：换掉二进制后重启 app，旧进程被杀 = 它持有的回合与其中的后台作业一起没了。台账里
`running` 的那一行没有人再去收尾，于是下一轮 tasks loop 把它标成 `interrupted`。

**怎么判（三条，缺一不要下结论）**：
1. `ps -axo pid,lstart,command | grep -x -e '.*futureos'` 的 `lstart` 与失败时刻对得上；
2. 那个二进制的 `ls -l` **mtime 就在同一分钟**（重装留下的痕迹）；
3. shell 历史里能看到 `git pull` / `make install` / 启动 app 的**时间戳**落在这几分钟内，
   而 `ls -t ~/Library/Logs/DiagnosticReports | grep -i future` **为空**（不是崩溃，是被杀）。

**怎么处置**：不要改提示词（它不是任务的问题）。先看数据侧落了多少（按日期数条数、数备份文件），
再 `future task run <task>` 重跑——采集类步骤本身**可续跑**（会话里会打印
`resume: N symbol(s) already hold intraday` 之类）。台账里的计数要清：`state/taskruns.json` 里
该任务的 `failureStreak` 若被这轮 `interrupted` 加了 1，手工归零。

**怎么预防**：长跑类任务一轮动辄几小时，**重启前先看** `future task runs <task> --limit 1`；
真要重启，挑它不在跑的时候，或先 `future task disable <task>`、重启后 `enable`。

## `life-docs list --q <doc-id>` 匹配的是**标题/描述/正文/标签**，不是 id——用它验"推送有没有落地"会得到假阴性

`--q` 只搜标题、短描述、正文、标签（`life-docs list --help` 原话），**doc id 不在搜索字段里**。
于是对一个确实存在的文档跑 `list --q <doc-id>` 会返回"没有匹配的文档"，而同一时刻
`life-docs get <doc-id>` 返回正文与附件清单：一个说"没有"、一个说"有"，差别只在查了哪一列。

- **核"库里有这一篇"**：`life-docs get <doc-id>`——退出码 0 且正文/附件清单到手才算证据。
  语义检索（"某天有没有日报"）才用 `list --q <日期或标题片段>`；它能命中，是因为标题里带那个词。
- **对去重的影响更大**：`POLICY.md` §A.14 的"先 `life-docs list --q <主题>` 查重"里，若把 doc id
  填成 `<主题>`，会**静默漏掉**同一 id 的既有文档，于是每轮都新建一份近似副本。
  查重用标题/关键词，确认"就是这一篇、该原地更新"用 `get <doc-id>`。
- **判据反过来看**：一个返回"空结果"的检查器，先问它到底在搜什么字段——空结果既可能是
  "确实没有"，也可能是"搜错了地方"，这两者在输出上长得一模一样。

## 跨 worktree 共享 `CARGO_TARGET_DIR` 会让 cargo 复用**另一棵树**编出来的 test 二进制

我为了省编译时间，在一次性验证 worktree 里用 `CARGO_TARGET_DIR=<主仓>/target` 跑测试（只建 test profile、
不碰 release）。第二次回到**主仓**跑同一条测试时，cargo 一行 `Compiling` 都没打、0.4 s 就 `FAILED`——
它复用了我在 worktree 里**故意改坏的那份源码**编出的二进制。换句话说：

- **假红**：以为合入的代码没修好，其实测的是别人的源码；
- 反过来同样会**假绿**：worktree 里那份是好的，主仓那份坏了，也会照样绿。

**判据（不用猜）**：跑完看两件事——有没有 `Compiling` 行、用时多少。`cargo test` 0.0–0.5 s 完成
且没有任何编译行 ⇒ 它没在编，你测的是旧产物。改用 `touch <被改的文件>` 强制重编再跑，
或干脆换一个独立的 `CARGO_TARGET_DIR`（cargo 按包元数据而不是按源码路径判"这份 unit 是新的"）。

**为什么要记**：这类假红会让我把一个**已经修好并合入**的东西判成没修好（或反之），
而两次输出看上去都像正常测试结果。验证"别人改的代码对不对"时尤其危险——被验证的恰恰不是那份代码。

## 改完 `.py` 又改回去：红/绿都可能是在对**上一版的字节码**说话

`.pyc` 的失效判据只有两样：源文件的 **mtime（整秒）+ 字节数**。所以「同尺寸、同一秒」的写回会让旧字节码
继续有效——`cp` 还原备份、等长的 `git checkout`、写了再 `os.utime` 把 mtime 还原，都可能正好落进这一秒。

最小复现（Python 3.14）：模块里 `VALUE = 1`，导入一次；把它改成 `VALUE = 2`（等长）并把 mtime 还原后再导入，
打印的仍是 `1`；`rm -rf __pycache__` 之后才是 `2`。

- **只影响被 `import` 的模块**：`python3 bin/foo.py` 作为 `__main__` 运行**不读**自己的 `.pyc`（同样改法实测立刻生效）。
  中招的是自测与校验器那条路——`importlib.util.spec_from_file_location` 加载 `bin/` 里的模块、`from guard import …`、
  以及任何「改一版 → 跑一次 → 改回去」的负控。
- **`python3 -B` 不管用**（它只禁止写、不禁止读）：实测 `-B` 下照样读到旧值。要换缓存位置得用
  `PYTHONPYCACHEPREFIX=<一次性目录>`（实测有效）；最省事仍是 `rm -rf <目录>/__pycache__` 再跑。
- **做法**：凡是「改回去应该变红／改回来应该变绿」的两次输出，只要中间隔着一次**同秒等长**的写回，
  先清 `__pycache__`。看到的结果不合预期时，先怀疑缓存，再怀疑修复。

**为什么值得记**：它与上面那条 `CARGO_TARGET_DIR` 是同一个病——被验证的产物不是你以为的那份，而两次输出
看上去都像正常测试结果。曾经把「还原了仍报红」读成「修复没生效」，多绕一轮才查到这里。

### `session transcript` 用错 id 时退出码仍是 0 ——「0 条记录」不等于会话不存在

- 事实：`future session transcript --session <id>` 只认**完整 uuid**；给前缀或失效 id 时打印
  `session not found — pass a valid session_id` 并 **exit 0**。而 `future session status <前缀>` 接受前缀——
  两个子命令对 id 的要求不一致，所以「status 查得到」推不出「transcript 查得到」。
- 后果：`bin/peek.py <短 id>` 会把它当空输出、`--counts` 里取不到 `nextCursor`，于是打印 `of 0 total`。
  曾有会话因此被判成「已删除」并据此重复开了一场同样的调研——那场 run 是白付的。来由见 `.future/memory/`。
- 判据：看到 `of 0 total` 先跑 `future session status <id>`；status 有而 transcript 空 ⇒ 是 id 形态问题，不是会话没了。
- 已加固（`bin/peek.py`）：非 uuid 先用 `session list --json` 前缀解析（0 条 / 多条都非零退出）；
  任何 transcript 输出含 `session not found` 就直接 `exit 1`，不再把它读成 `0`。

## A24. 本机 shell 里 `curl http://127.0.0.1:<port>` 一律失败，**这不代表服务挂了**——核本地服务走进程/库/日志

**症状**：对一个明明在 `LISTEN` 的服务（`lsof -nP -iTCP -sTCP:LISTEN` 有它、`ps` 有它）发请求，
`curl` 返回 `000`，加 `-v` 只得到 `Received HTTP/0.9 when not allowed`；裸 socket 反而 `connect()`
成功，`sendall` 一条合法 `GET` 之后只收回 **7 字节二进制垃圾**。`--noproxy '*'` 与
`env | grep -i proxy` 都为空，所以**不是代理变量**。而同一 shell 里访问外网正常
（`curl https://api.github.com/zen` → 200）。实测对 life-journal 的 9527 端口。

**为什么会误判**：`000` 读起来像"连不上 / 服务没起"，于是会去重启一个健康的生产服务——那才是真事故。

**判据（核本地服务的三处，都不用 HTTP）**：
1. 进程：`ps -o pid,lstart,etime,command -p <pid>` 的启动时刻与你要核的重启时刻对得上；
2. 端口：`lsof -nP -iTCP:<port> -sTCP:LISTEN`；
3. 数据：直接读它写的库（`psql -d <db> -tAc "…"`）或它自己的日志。
需要读 HTTP 响应体时用 `future-browser`（真浏览器在沙箱外），不要用本 shell 的 curl。

*顺带**：`python3 - <<'EOF' … EOF` 这个 heredoc 形态在本 shell 里会**静默无输出、rc=1**；
把同样的脚本写到 `/tmp/x.py` 再 `python3 /tmp/x.py` 就正常。要跑多行脚本，**先落文件**。

## A25. 「撞号」并号时取的是**第几份**，不是第一个命中——写死 `nth=1` 会改错对象，而且红不了

> **何时读**：`reports/needs-you.md` 里同一个 `### <n>.` 出现两次、要并号的时候。

`needs_due.py` 的 `DUPLICATE-NUMBER` 只是计数闸（`§150 ×2`），它**不说哪一份该走**。
实测：三组撞号里，§150 该改号的是**第二份**（`:2089` 11-27 半日缺价 → §279），
而 §259／§260 该改号的是**第一份**（网关只监听 127.0.0.1 → §280；`@mesh-a/b/c` → §282）。
也就是说"第一份/第二份"不是一条能背的规律，**每条得单独判**——判据是
"哪一份的旧引用更多、哪一份的主题与另一条更像"。

**为什么它容易错而不自知**：并号脚本的绿是 `changed=0`（幂等）与 `needs_due.py` 不再报撞号，
而这两条对"改错了对象"都是**绿的**——改错只是把号换到另一条上，文件照样没有撞号。
所以必须另立一条判据：`find_nth_head(lines, n, k)` 的 `k` 是 1-based 第几份，
越界返回 `None`（`bin/probe_needs_you_dupes.py` 钉这两条 + "两个 nth 不得指向同一行"）。

**反证跑过两次**：把 `MOVES` 的 `nth` 写死成 1 → `probe fails=1`；
把 `find_nth_head` 退化成"返回 `hits[0]`" → `probe fails=4`。两次都红，还原后 `fails=0`。

**落地**：`bin/fix_needs_you_dupes.py`（改号 + 在块首插一行映射说明，说明里点名
"哪些旧引用指哪一条"，因为 `journal/`／`reports/` 不进 git、读者只会看到 `§259`）；
`reports/needs-you.md` 现况 `§150/§259/§260` 已无撞号，新增 §279–§283。
