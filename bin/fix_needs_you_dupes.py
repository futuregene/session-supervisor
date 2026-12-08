#!/usr/bin/env python3
"""把 `reports/needs-you.md` 里三组撞号消歧（§150 / §259 / §260 各 ×2）。

为什么留成脚本、而不是敲一次就丢
--------------------------------
`needs_due.py` 的 `DUPLICATE-NUMBER` 是**每轮重报**的闸，而 12-08 那次只做了"留下不动"
（理由：各自正文不同、被 `journal/` 引用过，重编号会断旧引用）。本轮才真正并号，于是
"重编号"需要一次可复核的产出，而不是六次 sed：

1. **原地改号**——只改 `### <n>.` 那一行，正文一字不动；
2. **块首插一行映射说明**——写清"哪些旧引用指哪一条"（带 `文件:行`），因为
   `journal/` 与 `reports/` 都不进 git、也不被唤醒卡渲染，读者只会看到 `§259`
   而不知道它曾经指两件事。说明里**同时**点名保持原号的那一份，避免"旧引用被新号吃掉"；
3. **幂等**——再跑一次全部 `已不在`、`changed=0`，不会二次改号。

改号映射（撞号的两份里，**一份走新号、另一份留原号或另立新号**）：

| 旧号 | 第一份（文件里靠前的那条） | 第二份 | 结果 |
|---|---|---|---|
| §150 | `:1337` future-inference 27B 权重／开工 | `:2089` 11-27 半日缺价 | **两份都改**：第一份 → **150 保持**（无需动），第二份 → **279** |
| §259 | 网关只监听 127.0.0.1 | 语音输入法"只差你说一句话" | 第一份 → **280**；第二份 → **281** |
| §260 | `@mesh-a/b/c` 三个联调测试会话 | 语音输入法丢帧／协议 ws/no-ws | 第一份 → **282**；第二份留 **260** |

> **为什么必须按"第几份"取，而不是按"第一个命中"取**：§150 走 279 的是**第二份**
> （`:2089`），而 §259／§260 走新号的是**第一份**。`MOVES` 里那列 `nth` 就是这件事的
> 唯一权威；写死"取第一个命中"会把 §150 改到 future-inference 那条上去，
> 于是旧记录里"27B 权重"的引用指到快照价那条——正是撞号要消的那种歧义。
> 探针：把任一新号临时改回旧号，本脚本应当**再改一次**（`changed=1`）；
> 报 `changed=0` 就说明 `find_nth_head` 没在看。

用法：`python3 bin/fix_needs_you_dupes.py`（仓库根）。
探针（"喂一个已知是坏的输入它会不会红"）：把任一新号临时改回旧号，本脚本应当**再改一次**
而不是报 `changed=0`；若报 0，说明 `find_head` 的 `after` 逻辑没在看。
"""
import re
import sys

PATH = "reports/needs-you.md"

# (旧号, 取第几份 1-based, 新号, 块首映射说明或空)
MOVES = [
    (
        150,
        2,
        279,
        "> **12-08 19:4x 重编号 §150 → §279**（撞号消歧）：另一条 `§150` 是 `future-inference` 的 "
        "27B 权重／开工那条（本文件里仍是 §150）。旧记录引用 `§150` 且**带主题短语的，看短语即可**："
        "`journal/2026-11-28.md:214`、`:223`、`:380`、`journal/2026-11-29.md:6`、"
        "`journal/2026-11-30.md:39`（快照价／盘中价／nasdaq）指本条；`journal/2026-11-23.md:23`、"
        "`journal/2026-11-30.md:287`（27B 权重／规划）指 §150 那条。今后引用一律带主题短语。",
    ),
    (
        259,
        1,
        280,
        "> **12-08 19:4x 重编号 §259 → §280**（撞号消歧）：另一条 `§259` 是"
        "「语音输入法手机端已装好、只差你说一句话」（现 §281）。旧记录里指本条"
        "（网关只监听 127.0.0.1、`bind-lan`／`proxy` 二选一）的是 `journal/2026-12-04.md:338`、"
        "`reports/reflection/2026-12-05.md:15`、`reports/reflection/2026-12-06.md:25`。",
    ),
    (
        259,
        2,
        281,
        "",
    ),
    (
        260,
        1,
        282,
        "> **12-08 19:4x 重编号 §260 → §282**（撞号消歧）：另一条 `§260` 是"
        "「语音输入法丢帧／JNI 修复＋协议改动 ws/no-ws」（仍是 §260，未动）。旧记录里指本条"
        "（`@mesh-a`／`@mesh-b`／`@mesh-c` 三个联调测试会话要不要清）的是 `journal/2026-12-04.md:342`、"
        "`:348`、`:464`；而 `journal/2026-12-04.md:370`、本文件 §261 的关联段、"
        "`reflection/2026-12-05.md:15` 指的是那条语音的（原号就是 §260，保持不变）。",
    ),
]


def find_nth_head(lines, num, n):
    """第 `n` 个 `### <num>.` 标题的行号（1-based n）；不足则 None。"""
    prefix = "### %s." % num
    hits = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    return hits[n - 1] if n <= len(hits) else None


def rename(lines, idx, new, note):
    rest = lines[idx][len("### "):]
    m = re.match(r"(~*)(\d+)(\..*)", rest)
    if not m:
        raise SystemExit("unexpected heading: %r" % rest[:60])
    lines[idx] = "### {0}{1}{2}".format(m.group(1), new, m.group(3))
    if note:
        lines.insert(idx + 1, "")
        lines.insert(idx + 2, note)


def main():
    lines = open(PATH).read().split("\n")
    changed = 0
    for old, nth, new, note in MOVES:
        i = find_nth_head(lines, old, nth)
        if i is None:
            print("§%s 第 %d 份已不在（幂等）" % (old, nth))
            continue
        rename(lines, i, new, note)
        changed += 1
        print("§%s 第 %d 份 @%d → §%s" % (old, nth, i + 1, new))
    open(PATH, "w").write("\n".join(lines))
    print("changed=%d" % changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())