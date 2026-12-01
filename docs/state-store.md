# state-store.md — 热状态与台账的 SQLite 存储

> **何时读**：怀疑 `state/` 的文件与数据库不一致、要调 `state/store-mode.json` 的开关、
> 或要改 `bin/scan.py` 等写状态的路径时。要跑保留策略 / VACUUM 读 [state-store-retention.md](state-store-retention.md)。

## 为什么有它

`state/state.json` 之前整份读、整份写（扫描每 30 秒一轮，实测 640 KB / 2738 会话，
约 1.8 GB/天），而每轮真正变化的会话只有个位数；`approval-cache.json` 同一形状。
数据库把热状态与台账收进来，让**写入量正比于"变化的那几行"**。

分界只有一条：**机器记账 → 数据库；人读的记录 → 纯文本**。
`journal/` `reports/` `.future/memory/` `logs/` 永远不进库——要能 `grep`、能当证据、能被推翻。

进库：`sessions` + `event_keys`（每会话热状态与 25 键去重窗口）、`meta`（`lastScanTs`/`deferred`/
`peakSessions` 等小键）、`events`（pending 与 handled 合一张，`state` 区分）、`approvals` +
`approval_ledger`、`dispatch`、`sent`、`wakes`、`task_review`、`health`（最近 288 轮）。

## 三步，各自可回退

**步 1** 只新增 `bin/store.py`（建库、`--from-json`、`--export-json`），没人调用它；
**步 2** 逐模块 dual-write（先写库、再写旧文件），回退是 `--disable <模块>`；
**步 3** 停旧写入并把读路径改走库，回退是 `--enable` 或 `--export-json`。
步 1、2 **不改变读取路径**，所以出问题只需关开关，不必回滚代码。

## 写路径的不变式

1. **先写库、再写旧文件**：于是"文件有、库没有"只可能是镜写失败（缺陷），
   "库有、文件没有"只是两次写之间的一瞬（正常）。一致性检查按这个不对称判据判定。
2. **镜写失败只记 `logs/store.log`，不改调用方结果**：旧文件仍是权威，扫描不会因
   数据库问题停下（同"扫描在跑但一轮也没跑完"那一类事故）。
3. **临时路径不写库**（`store.is_live`）：selftest 用临时目录时天然不碰线上库。
4. **首次运行自动播种**：第一次镜写在一个事务里导入旧文件并写 `seeded_at`，
   两个进程同时启动也只有一个播种成功——部署不需要停机步骤。
5. **一致性检查先拍文件快照、再读库**，否则"刚写完库、还没写文件"会被误判成丢写。
6. **每个写文件的模块都必须调用对应的镜写**：`selftest_store.py` 第 8 节直接读源码
   核对清单（删掉一条镜写，那个检查就红）。运行时看不出来的断线只能这样钉。

## 合并之后立刻核两个输出

主检出的 `bin/` 就是线上代码——watchd 每 30 秒 exec 一次，没有暂存区，也没有"部署"这一步。
所以每次合入后**当场**贴这两样，别等下一次汇报：

```bash
tail -2 logs/scan.log                      # 要看到本轮的 `[scan] sessions=… events=…`
python3 bin/store.py --check-consistency    # 要看到 "agrees with … on all 10 legacy files"
```

代码合法、退出码 0、日志还在写，但什么都没干——这是已经发生过一次的事故形态
（`docs/gotcha-scan.md`）。

## 开关与观测

```bash
python3 bin/store.py modules                  # 每个模块现在是否在镜写
python3 bin/store.py --disable inbox | --enable inbox
python3 bin/store.py stat                     # 行数、逻辑字节、页数、freelist、auto_vacuum
python3 bin/store.py --check-consistency [--no-lost] | --export-json <dir>
python3 bin/store.py --probe approval_ledger
python3 bin/selftest_store.py                 # 去重/崩溃/并发/写放大/保留/接线
```

**一致性检查问的是「每一行文件行有没有一行库行能对上」，不是「两张表是否一样长」。**
判定按每条日志自己的**身份**（`bin/store.py` 的 `IDENTITY`）：`pending`/`handled` 用
`id+kind+handledAtMs`，`dispatch` 用 `session+ts+title+closed`（`closed` 必须在内：墓碑是同一
`session/ts/title` 的第二行，只翻 `closed`），`sent` 用 `ts+sessionId`，`wakes` 用 `ts+reason`。
没有身份的形态一律退化成「整行就是身份」（严，只会多报不会漏报）。三种结果分开报：

| 结果 | 含义 | `--no-lost` 下是否失败 |
|---|---|---|
| `missing`（**逐行点名**） | 文件有、库里连同一身份的都没有——写到文件没写进库，或文件被就地改过 | **是** |
| `drifted`（逐行点名，带字段名与字数） | 库里有同一身份的行，但正文不同——有一边被单独改过 | 否，但要看见 |
| `extra`（计数） | 库里有、文件没有——库是历史、文件是投影：写库在先的那一毫秒、被新版本取代的旧行、保留策略的瘦身副本、`prune` 丢掉的会话 | 否 |

判据的来历值得记住：这三个文件（`dispatch`/`sent`/`wakes`）的行里没有 `id`/`kind`/`handledAtMs`，
旧版只用一个身份元组，于是整份文件挤进 `(None,None,None)` 一个桶，`missing`/`extra` 退化成了
「还剩几行」的减法，红了也点不出是哪一行——一份全在一个桶里的台账，两个方向都只剩计数。

`state/store-mode.json` 是开关本体（缺省=全开），运行态，不进 git。

**空表怎么判**：`approval_ledger` 曾长期 0 行。"从没决策过"与"镜写断了"在表上长得一样，
所以有 `--probe`：走 `bin/approvals.py` 用的同一处调用写一行、读回、删掉，`rows_seen: 1` 才算接上。
零行是正确的条件：`state/approvals.jsonl` 与 `reports/approvals.md` 都不存在（两者都在首次决策时创建）。

## 断言索引

| 断言 | 节 |
|---|---|
| 去重：`emitted` 窗口与库逐键同序；录得的事件流重放后发出集合相同 | 1、11 |
| 崩溃：`kill -9` 中途 ×20，九项不变量逐项计数 | 2 |
| 并发：三个合成写者；三个**真实**模块（scan / 唤醒 / taskruns） | 3、3b |
| 写放大：一轮扫描的写入字节与耗时，对比整份文档重写 | 4 |
| 每个模块的镜写动作导出回自己的文件 | 5 |
| 一致性判据单向（库领先=正常，文件领先=丢写） | 6 |
| 丢一行能被点名、且另一行的存在抵不掉（`dispatch` 的分桶退化回来了就红） | 6b |
| 每个写文件的模块都调了镜写（读源码核对） | 8 |
| 瘦身不弄瞎卡片：`TRIAGE_FIELDS` 逐字段相等，只丢正文 | 9 |
| `approvals.py` 一次决策同时进文件与库 | 10 |
| selfcheck 挂 `store selftest` / `store consistency` 两条 | `bin/selfcheck.py` |

## 步 3 之前必须想清楚的事

步 3 把库变成**权威**，读路径也要换（`scan.py` 自己、`blind.py`、`state_snapshot.py`、
`inbox.py`）。它要求**连续若干轮一致**作为前提，因为"写了一半、看着在写其实没落盘"
只在多次运行后才显形，一次性验证看不见。没有那个观察窗口，就不要动读路径。
