# Git 工作规范：worktree / 分支 / PR

> **何时读**：要在本仓改文件、开 PR、或收尾同步时（**必读**）

（来源：原 `git-flow.md`）

## 0. 分支模型


| 分支 | 是什么 | 谁往里写 |
|---|---|---|
| 默认分支（`main`） | **集成分支**。仓库里所有会话看到的"最新"就是它 | **只**通过 PR 合并写入（这是约定，不是服务端闸；见下条） |
| `<type>/<name>` | 功能分支，如 `chore/publish`、`fix/scan-resync-log`；名字随便起，别用主干名 | 本次任务的 worktree |

- **默认分支没有服务端分支保护**：私有仓 + 免费计划下 GitHub 直接拒绝——
  `gh api repos/<owner>/<repo>/branches/main/protection` 与 `.../rulesets` 都返回
  **403 "Upgrade to GitHub Pro or make this repository public"**。仓库设置里的
  `allow_auto_merge` / `delete_branch_on_merge` 是合并方式开关，**不是闸**：没有 required check，
  也没有任何机制禁止直推或强推。
- **所以「闸」只有两条，且都由人执行**：① 合并前在 worktree 里跑 `bin/selfcheck.py`，必须
  实际跑过且全绿；② 合并后立刻回核 `gh pr view <n> --json mergedAt` 与
  `gh pr checks <n> --json name,state,completedAt`，红了就补修或 `git revert` 那个 squash。
  **约定 ≠ 闸**：把「必须走 PR、CI 绿了才合」当机制写进记录，等于把"我记得"当成"有人拦"。
- **绝不直接向主干提交或 push**（`bin/guard.py` 与 `bin/approvals.py` 的拒绝清单都会拦），
  要进去必须走 PR 合并。
- **绝不 `--force` / `--force-with-lease`。**
- 本仓的具体远端名、默认分支名与保护规则参数写在 `.future/memory/instance.md`（不进 git）。





## 1. 修改与工作区：先建 worktree，且必须在 `.worktrees/` 下


```bash
cd <本仓主 checkout>                 # 主 checkout：只做同步与收尾，不在里面改文件
git fetch origin
git worktree add --no-track .worktrees/<name> -b <type>/<name> origin/main
cd .worktrees/<name>
```

- `.worktrees/` 已进 `.gitignore`（嵌套工作树不得被提交），`git worktree add` 时会自动创建父目录。
- `<type>` 用 Conventional Commits 类型（`feat` `fix` `chore` `docs` `refactor` `test` `ci` `perf`），
  `<name>` 是短 slug，与目录同名——与 `future-os` 同一口径，便于跨仓一致。
- **`--no-track` 必须写**：否则新分支会跟踪 `origin/main`，一条裸 `git push` 就打到集成分支上。
- **一切文件读写用绝对路径**（`<本仓绝对路径>/.worktrees/<name>/...`）。
  `write` / `edit` 的相对路径解析到主 checkout（CWD），会把改动写进 `main`——`future-os` 已踩多次。
  每个 `write`/`edit` 之后顺手 `git -C <本仓> status --short`，主 checkout 必须是空的
  （运行态文件 `state/*.json` 例外，见 [privacy-and-state.md](privacy-and-state.md) §3）。
- **建树与进目录必须串在同一个 `&&` 上；换行串联的命令里前一步失败不会中止后面。**
  `git worktree add` 会因分支正被另一个 worktree 占着而失败，紧跟着的 `cd <worktree>` 于是也失败、
  静默停在主 checkout，后面的 `git merge` / `git commit` 就在**主 checkout** 里执行，
  合并提交因此落到 `main`（或集成分支）上。所以写 `git worktree add … && cd …`，
  或者 `test -d <worktree> && cd <worktree>`，并且在任何 `merge` / `commit` 之前
  `git rev-parse --abbrev-ref HEAD` 确认自己真在任务分支上。真落错了：主 checkout 干净时
  `git reset --hard origin/main` 即可复原，改动仍在任务分支上，**不要** 用它对脏树。



## 2. 建分支之前先 pull，保持最新


```bash
git fetch origin && git merge --ff-only origin/main        # 在 worktree 里，让分支跟上集成分支
```

- 基线永远取自 `origin/main`，不用本地可能过期的 `main`。
- 长任务期间 `origin/main` 前进了：**再 fetch + merge 一次**（冲突就在自己的 worktree 里解），
  不要靠"合并前再补"。



## 3. 完成后：push 自己的工作分支 → 开 PR → 等检查**跑完**再合


```bash
python3 bin/selfcheck.py                 # 本地检查必须实际跑过且全绿（AGENTS.md §4）
git push -u origin <type>/<name>
gh pr create --base main --fill
gh pr checks <n> --json name,state,completedAt   # 等到每条 state=pass 且 completedAt 非空
gh pr merge <n> --squash                 # §3.1 的判据满足后再合（没有闸，`--auto` 会一可合就合）
```

- 合入目标永远是 `main`。
- 仓库已开 `allow_auto_merge` + `delete_branch_on_merge`；合并方式只允许 **squash**
  （`allow_merge_commit` / `allow_rebase_merge` 已关）。
- **`--auto` 在本仓不提供"等 CI"能力**（§0：没有 required check）：它只等 mergeable，可合就合，
  检查还在跑也照合。要等就照上面那条自己判 `completedAt`，别把"开了 auto merge"当成闸。
  **首次 PR 必踩**：结果对了不等于流程对。
- **空输出不算通过**：`gh pr checks` 返回空或 `no checks reported on the … branch` 意味着这次 push
  **没触发** CI，不是"没有问题"；先按下面那条 `close`/`reopen` 重新触发，再判 `completedAt`。
- `auto merge` 有时**不自己触发**（checks 全绿、`mergeStateStatus=CLEAN`，但 PR 仍 OPEN、
  `autoMergeRequest` 为空）：改用 `--auto` 的仓，`--watch` 返回后若仍 OPEN 就直接 `gh pr merge <n> --squash`。
- **PR 与主干冲突时 auto merge 会静默卡住**：它"在等一个永远不会出现的 check"，而不会提示真正原因是冲突。
  **判别**：`gh pr view <n> --json state,mergeable,mergeStateStatus,autoMergeRequest`——`DIRTY` 就是冲突；
  处置是在最新主干上重建分支，别干等。所以新分支**先 push 再立刻开 PR**，别只推分支不开 PR
  （workflow 只监听 `pull_request` / `push: main`，只推分支时根本没有事件）。
- **GitHub 偶尔不给新 PR 建 workflow run**：`gh pr checks <n>` 报
  `no checks reported on the '<branch>' branch`，按 `head_sha` 查 API 也是 `total_count=0`，
  而同一分钟内别人的 PR 都正常触发 → PR 停在 `mergeStateStatus=BLOCKED`（required check `selfcheck` 缺失）。
  **判别**：先按 `head_sha` 查 API 确认不是"跑过了但没关联"；确实是 0 再处理。
  **处置**：`gh pr close <n> && sleep 3 && gh pr reopen <n>`（重新触发 `pull_request` 事件），检查随即正常跑起来。
  **红线**：`BLOCKED`／缺 required check 时**不要**合并——没有服务端闸，"能合"不等于"该合"。



### 3.1 合并判据：check 必须**跑完**且为 pass，不是"看着是绿的"

唯一可机械核验的判据：

```bash
gh pr checks <n> --json name,state,completedAt    # 要求 state=pass 且 completedAt 非空
```

`completedAt` 为空 = 检查还在跑 = **不许合并**。合并时把「check 完成时刻 / 合并时刻」两个时间戳
一起记进 `journal/`，事后才分得清是"没跑"还是"跑了红但先合了"。

- **为什么写死这一条**：实测有 PR 是在 CI 跑完**之前**被合并的——`mergedAt` 比 `completedAt`
  早几十秒到几分钟，合并后 CI 才报红。当事人的说法是"合并时 CI 没抓住"，实际是**抢跑**。
  这类 PR 进主干后，**任何基于主干的新分支跑本地检查都会红**，下一个人的 PR 被无端判红、
  还要额外花一个 PR 去修格式。
- **业务仓可能根本没有分支保护**：先查
  `gh api repos/<owner>/<repo>/branches/main/protection`（404 = 未保护）与
  `gh api repos/<owner>/<repo>/rulesets`（`[]` = 无规则集）。没有保护就意味着**没有任何机制会拦住抢跑**，
  只能靠这一条自己卡；"能合并"绝不等于"该合并"（本仓自己也没有这道闸，§0）。
- **代表用户给别的会话下指令时**，把这条判据原文写进指令里。只说"CI 绿了再合"，对方会用
  "我推完看了一眼是绿的"来替代 `completedAt`，等于没约束。
- **squash 合并会掩盖分支历史里的问题**：分支上曾经提交过的凭据形状串、格式违规，
  在 squash 后的主干历史里不会出现。所以"分支历史有脏东西"不必靠强推重写（强推另需用户点头），
  合并后在一份**新 clone** 上复核即可。

## 4. 合并后：清 worktree + 清分支 + 把 `main` 同步到最新


```bash
cd <本仓>
git fetch origin --prune
git merge --ff-only origin/main                      # main 同步到最新（主 checkout 里执行）
git worktree remove .worktrees/<name>              # 先确认 git -C <path> status --short 干净
git branch -d <type>/<name>                        # squash 合并后 -d 会拒：先按下面判据确认再 -D
git worktree prune && git fetch --prune
```

- squash 合并后 `git branch -d` **必然拒绝**（上游是另一个 SHA）。判据：
  `git diff --stat <branch> <PR 的 squash sha>` 为空 **且** `git merge-base --is-ancestor <squash sha> origin/main`
  成功 ⇒ 内容确已合入，可 `-D`。别跳过判据直接强删。
- 远端分支由 `delete_branch_on_merge` 收掉；没删干净再 `git push origin --delete <type>/<name>`。
- **只清自己的** worktree / 分支；别人正在用的原样保留。
- 收尾核对：`git worktree list` 只剩主 checkout、`git status --short` 干净、
  `git log --oneline -1 origin/main` = 刚合并的结果。

### 4.1 判「这条分支 / 工作树已落地」只有一种判据：内容

清理之前最容易问错的是「它落地了吗」。在 squash 合并 + 集成分支反复重置成主干 的流程下，
下面三条**看着能回答它、实际不能**：

- `git merge-base --is-ancestor <br> <main>`：squash 换了 SHA，已落地的分支**仍**不是祖先
  （rc=1 从不证明没落地）。
- `git diff --quiet <main> <br>`（两杠）：比的是两棵完整树，分支从旧集成点切出，
  就必然带着主干之后的全部差异。
- `git diff --quiet <main>...<br>`（三杠）：量的是分支自身增量，只要有提交就非空，
  **与是否落地无关**。

能回答的只有两条：

```bash
# ① 廉价正向信号：delete_branch_on_merge 会把远端 ref 收掉
git rev-parse --verify -q "refs/remotes/origin/<br>" || echo "远端 ref 已消失（落地过的常见痕迹）"
# ② 硬判据：分支动过的文件，内容是否已在主干（逐文件比 blob；再不行用 git log -S 找落地提交）
git diff --name-only "<main>...<br>" | while read -r f; do
  [ "$(git rev-parse "<br>:$f" 2>/dev/null)" = "$(git rev-parse "<main>:$f" 2>/dev/null)" ] \
    || echo "not identical: $f"
done
```

一个恒为假（或恒为真）的判据比没有更糟——这与 `branch-empty` 探针被明确判为「不判」同源
（见 [architecture.md](architecture.md)）；核会话自述「我合进去了」也是同一条（§8）。

### 4.2 开 PR 之前也先核一遍内容，而且要对**所有**集成分支核

给一条「推上去了但没有 PR」的分支补开 PR 之前，先按 §4.1 的逐文件 blob 比对，比对对象是
**所有可能承载同一份内容的集成分支**，而不只是 `main`：

```bash
for base in origin/main origin/dev-huichen; do
  echo "== $base"
  git diff --name-only "$base...origin/<br>" | while read -r f; do
    [ "$(git rev-parse "origin/<br>:$f" 2>/dev/null)" = "$(git rev-parse "$base:$f" 2>/dev/null)" ] \
      || echo "not identical: $f"
  done
done
```

实测教训：一条 ad-hoc 分支上「没有 PR、也没有 CI 跑过」时，给这条分支补开 PR 看似是唯一出路；
但那条分支上的提交很可能早已被另一个会话 rebase 到集成分支（SHA 不同、内容在），
于是开出来的 PR 只是重复，很快被关成 duplicate。
**「没有 PR」只证明没有 PR，不证明内容没落地**；ad-hoc 分支在 `dev-huichen` 这类模式下，
多半正是绕开某个推送限制推的。



## 7. 无 CI 的仓也要有闸门


本仓没有 `Makefile`，PR 的 CI 就是 `.github/workflows/ci.yml` → `python3 bin/selfcheck.py`
（等价于 `future-os` 的 `make fmt-check && make lint` 这一步）。**push 之前本地先跑一遍**，
PR 上再跑一遍；两处都绿才允许合并。

### 7.1 合并这件事**不问用户**

push 自己的功能分支 → `gh pr create` → CI 全绿 → **squash 合并** → 清理，**整条链自动**，
不要停下来问"要不要开 PR / 要不要合并"，也不要设"等用户看过再合"的闸（`POLICY.md` §A.8）。

- 用户**偶尔**说"先不要提交 PR / 等我 review"是**一次性**的：只对那次改动有效，**不要**总结成默认口径。
- 真正需要停下来的是另一类：发版/部署/`make install`、改远端保护规则、强推、直推主干、删数据、付费、对外发送
  （`POLICY.md` §B），以及 **CI 红**（先重跑；仍红就查是既有还是本 PR 引入，**不许削断言或顺手改无关代码**）。
## 8. 核对一个会话说「我合进去了」：按**标题与文件**核，不要按 sha 核

**为什么写这一条**：核对会话自述时已经遇到两次——sha 对不上，但文件与标题都在。

一个会话说「已合并进 `dev-huichen`，提交 `9b99c30e8`」。你去核：

```
git merge-base --is-ancestor 9b99c30e8 origin/dev-huichen   # → rc=1，不是祖先
git branch -a --contains 9b99c30e8                          # → 只有本地 test/cases-content
```

看起来像"活丢了"。**但内容其实在**：同一批文件在 `origin/dev-huichen` 上都有，只是提交号不同
（`b3b6702e3 test(harness): cover workspace lifecycle…`）。另一次：它报
`f16d23922` / `dd477a0b2` / `45aeca921`，dev 上对应的是 `86e8cabe9` / `3bffbd844` / `c83d963d3`
——**标题一模一样，sha 全不一样**。

原因是这类工作流里，`dev-<user>` 上的提交在落地前会被 rebase 或被 squash 重写（多会话共用一条
集成分支，或由巡检/冻结分支重放时所致）。于是会话自己记下的 sha，在它推送之后就不再存在。

### 核「合入」要核三样，不核 sha

1. **改了哪些文件、在不在目标分支上**（最硬）：
   `git cat-file -e origin/<branch>:<path>`，或 `git show origin/<branch>:<path> | grep <关键串>`。
2. **改动所声称的行为/标题在不在历史里**：`git log --oneline origin/<branch> -- <path>`，
   看**标题**是否与自述一致。
3. **只在需要追责时才用 sha**：`git log --grep '<原文>' --all` 找出改写后的那一条，再
   `git show <sha> --stat` 确认是同一份改动。

结论要写成这样才算"核过"：

> 内容已在 `origin/dev-huichen`：`harness/README.md` 的「What the evidence cannot prove」小节存在；
> 历史里对应标题是 `86e8cabe9 fix(harness): judge findings against the fixture, not just the screen`。
> **会话报的 `f16d23922` 已不在 dev 上**（被 rebase 重写），不等于活丢了。

### 反面：什么时候 sha 对不上**就是**问题

- 文件不存在、标题也搜不到 → 真的没落地（再查它是否推到了别的分支、或 push 失败）。
- 文件在、但内容与自述不符（说改三处只看到一处）→ 部分落地，按缺口处理。

**不要**因为 sha 核不过就说"它说错了"——那会把"被 rebase 重写"误判成"没交付"，
接下来很可能重复派一遍同样的活。
