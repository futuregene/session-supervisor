#!/usr/bin/env python3
"""`fix_needs_you_dupes.py` 的坏输入探针：证明它对"撞号又回来了"的输入会改号，
而不是对任何东西都报 `changed=0`。

按 `AGENTS.md` §3 的口径——任何"检查全绿"都要附一次"喂坏输入它会红"。
本脚本的绿是 `needs_due.py` 不再报 `DUPLICATE-NUMBER`，所以必须钉住三件事：

1. `find_nth_head(lines, n, k)` 的 `k` 真的是**第几份**（1-based），不是"第一个命中"；
2. 越界（`k` 大于实际份数）返回 `None`，不回绕；
3. `MOVES` 里 (150, 2, 279) 这一条的 `nth=2` 不能被改成 `nth=1`——
   改了就会把 §150 改到 `:1337`（future-inference 的 27B 权重）那条上去，
   于是旧记录里"27B 权重"的引用指到快照价那条，正是撞号要消的那种歧义。

用法：`python3 bin/probe_needs_you_dupes.py`（退出码 0 = 三条判据都成立）。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import fix_needs_you_dupes as f  # noqa: E402


def resolve(target):
    """`reports/needs-you.md` 不进 git ⇒ worktree 里没有。

    找不到就沿父目录往上找同名仓（`.worktrees/<x>` 的上一级就是主 checkout），
    因为并号的对象是**工作区里那份**，不是分支快照；而 `bin/` 下的脚本要能在
    worktree 里跑（CI 与 selfcheck 都在 worktree 里执行）。
    """
    p = os.path.join(ROOT, target)
    if os.path.exists(p):
        return p
    cur = ROOT
    while True:
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cand = os.path.join(parent, os.path.basename(cur), target)
        if os.path.exists(cand):
            return cand
        cur = parent
    return p


lines = open(resolve(f.PATH)).read().split("\n")
fails = []

# --- 判据 1/2：nth 语义与越界 ---
dup = list(lines)
first150 = f.find_nth_head(dup, 150, 1)
dup.insert(first150 + 1, "### 150. 假想第二份")
got2 = f.find_nth_head(dup, 150, 2)
if got2 is None or "假想第二份" not in dup[got2]:
    fails.append("nth=2 没命中第二份")
if f.find_nth_head(dup, 150, 3) is not None:
    fails.append("nth=3 越界却返回了行号")
if f.find_nth_head(lines, 283, 2) is not None:
    fails.append("§283 只有一份，nth=2 却返回了行号")

# --- 判据 3：MOVES 的 nth 列没被写死成 1 ---
src = open(os.path.join(ROOT, "bin", "fix_needs_you_dupes.py")).read()
m = re.search(r"\(\s*150,\s*(\d+),\s*279,", src)
if not m:
    fails.append("MOVES 里找不到 (150, ?, 279)")
elif m.group(1) != "2":
    fails.append("§150→279 的 nth 是 %s，应为 2（否则改错到 future-inference 那条）" % m.group(1))

# --- 反证：两份都在时，nth=1 与 nth=2 必须命中**不同**的行 ---
# （现文件里 §150 只剩一份，所以这里自己造出撞号形态再判；
#   判据不是"nth=1 是哪条主题"，而是"两个 nth 不指向同一行"——
#   写死成同一个值就会让改号落到错的那一份上。）
two = list(lines)
hits = [i for i, l in enumerate(two) if l.startswith("### 150.")]
two.insert(hits[0] + 1, "### 150. 假想第二份")
a, b = f.find_nth_head(two, 150, 1), f.find_nth_head(two, 150, 2)
if a is None or b is None or a == b:
    fails.append("nth=1/nth=2 未命中两行（%r, %r）" % (a, b))
else:
    print("ok nth=1@%d vs nth=2@%d" % (a + 1, b + 1))

for x in fails:
    print("FAIL", x)
print("probe fails=%d" % len(fails))
sys.exit(1 if fails else 0)