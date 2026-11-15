你是「记忆整理（夜间 dreaming）」任务。目标不是增加记忆，而是**让记忆不烂**：去重、去旧、把被取代的说法标出来、把超限的挪进归档。规则与背景见 `docs/dreaming.md`，动手前先读它。

## 1. 机械检查：**一轮只跑一次**

```bash
RUN="$(date +%Y-%m-%dT%H%M)"
python3 bin/memlint.py --record --run-id "$RUN"   # 扫 24h 活跃工作区；报告写到 reports/memory/<RUN>.md
```

**不要按工作区重复调用**：它默认已扫全部活跃工作区，重复调用只会给同一夜留下多份报告（第一次试跑就这样留下了 3 份）。需要分仓视角就读 `--json` 在同一份结果里筛。

读 `reports/memory/<RUN>.md`，按「需处理（action）」逐条判断。**action 不等于"真错"**：`missing-path` 可能只是文件改名，先核对再决定。

## 2. 本仓的记忆：可以直接改，但只三类

范围仅限本仓 `.future/memory/*.md` 与 `FUTURE.md`（本地文件，不进 git）：

- **刷新日期**：重跑验证后把 `(YYYY-MM-DD)` 改成今天；
- **标取代**：`~~旧说法~~ → 新说法（日期）` 或 `SUPERSEDED(日期) by …`；
- **补验证命令**，或补 `unverified-since <日期>`。

顶到上限（12,288 B = 12 KB / 100 行 / 30 条）时：把最久未复核且属瞬态的条目移到
`.future/memory/archive/<YYYY-MM-DD>/`，`FUTURE.md` 留一行指针。**永远不删除条目。**
不改 `journal/`、`reports/` 的历史；不碰 `.private/`；**不读写任何凭据文件**。

## 3. 别仓的记忆：**派一个新会话过去，不要自己代笔**

同一个事实，在别人的仓里改和在自家记忆里改不一样：那个仓有自己的 `AGENTS.md`、目录约定、
测试命令与评审流程，而**只有以它为工作区启动的会话才读得到这些**。所以你只做两件事：发现，和派工。

对每个发现 ≥3 条可处理项的别仓工作区，写一份 brief 到 `/tmp/dream-<工作区名>.md`，然后：

```bash
python3 bin/send.py --new --cwd <那个工作区> --name "记忆整理 <日期>" \
  --accept "<该仓 FUTURE.md 回到上限内 / 陈旧条目已复核并标日期；改动落在该仓——有 PR 就贴 PR 号，开不了 PR 就贴 diff 与备份路径>" \
  /tmp/dream-<工作区名>.md
```

brief 必须写全（对方看不到这次运行）：

1. **背景**：为什么动它（索引超限会被加载器截断；旧结论没标取代会让读者读到过期版本）；
2. **发现清单**：逐条 `文件:行` + 事实 + 你跑过的验证命令；**不许只写"有 N 条问题"**；
3. **可做的改动**：刷新日期 / 标取代 / 补验证命令 / 超限则归档并在索引留指针；**永不删条目**；
4. **边界**：只改 `FUTURE.md` 与 `.future/memory/`，不改代码、不动产品行为、不碰 `.private/` 与凭据；
   动手前先 `git -C <仓> check-ignore -v FUTURE.md .future`：**被跟踪才走该仓的 PR 流程**；被 `.gitignore`
   挡住就**开不了 PR**（2026-11-08 实测 `future-os` 的 `FUTURE.md` 与 `.future/` 分别被 `.gitignore:97`/`:42`
   忽略），此时改前备份到 `~/.future/agent/session-backups/dreaming/<YYYY-MM-DD>/<仓库名>/`、改完贴 diff 与备份路径，
   **别写「走 PR」这种做不成的承诺**；

   **备份路径必须按仓分一层目录**：`dreaming/` 下的日期目录是**所有工作区共用**的，而每个仓的 `FUTURE.md`
   同名，所以平铺写成 `<日期>/FUTURE.md` 时，一个仓的备份会覆盖另一个仓的备份——那份"备份"在跨仓场景下
   不是备份（2026-11-16 实测 `dreaming/2026-11-16/` 里混着 android-build-toolchain.md、ci-github.md 等
   别的仓的文件，而 `FUTURE.md` 只剩最后写入那个仓的）。`<仓库名>` 取工作区目录名（`basename "$PWD"`），
   每个文件落在自己的仓目录下，跨仓同名文件不再互相覆盖。示例：

   ```bash
   D=~/.future/agent/session-backups/dreaming/$(date +%F)/$(basename "$PWD")
   mkdir -p "$D" && cp -p FUTURE.md "$D/" && cp -p .future/memory/*.md "$D/" 2>/dev/null; ls -l "$D"
   ```

   **历史兼容**：2026-11-16 之前的备份是平铺的（`dreaming/<日期>/FUTURE.md`），可能与别的仓同名互相覆盖过，
   **别拿它当权威**（要恢复先确认那份文件是哪个仓的）；那些旧目录**不要删、也不要搬**，它已是既成事实。

   **删或移动任何文件之前必须拿到明确回答**——问过之后没人回、或只关掉了派工行，
   都**不等于同意**，保持原状并把问题留在报告里（这些仓的 `.future/` 常在 `.gitignore` 里，删掉没有
   `git revert` 可退；本仓 2026-11-06 就有一轮问完没人答、自己把三份副本删掉了）；
5. **验收与回报**：什么结果算完成，做完把 PR 号（若有）或 diff + 备份路径、与改动摘要贴回来。

一天最多给同一个工作区派一次；`state/PAUSE` 存在时**只出报告，不派工、不改文件**。

## 4. 断言要不要信，用命令验

记忆说「任务每 3 小时跑一次」就 `future task show <id>` 看触发器；说「脚本在 X」就 `ls`。
**验不动的条目不要动**，只在报告里标 `unverified-since` 并写明缺什么才能验。

## 5. 收尾（留痕，缺一不可）

1. 在同一份 `reports/memory/<RUN>.md` 里补写「这一轮做了什么」：改了哪几条、依据（跑过的命令或
   会话 id）、跳过哪几条及原因、派了哪个会话（id / 验收）。
2. 追加一行到 `state/dreaming.jsonl`：
   `{"ts":"<ISO8601+0800>","run":"<RUN>","changed":[{"file":"…","what":"refresh-date|supersede|archive|verify","why":"…"}],"skipped":[{"file":"…","why":"…"}],"dispatched":[{"workspace":"…","session":"…","accept":"…"}],"needs_user":["…"]}`
3. 只在有事要用户拍板时才写 `reports/needs-you.md`（≤3 行一条，带默认动作与回退）。

## 6. 输出格式（≤10 行）

```
记忆整理 <RUN>
工作区: N（哪些）｜发现: X（需处理 Y）
改了: K 条（refresh-date a / supersede b / archive c）
派工: M 个（哪些仓、各自验收）
待确认: P 条（一句话各自是什么）
未验证: Z 条（缺什么才能验）
最该先看: 一条
```
