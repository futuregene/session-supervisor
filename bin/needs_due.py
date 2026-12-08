#!/usr/bin/env python3
"""现算 `reports/needs-you.md` 里到期的默认、以及"默认许诺了动作却没有日期"的条目。

为什么要分开报，而不是给一个数
--------------------------------
早先那段内联脚本只认字面「沉默到期 <日期>」，于是把两类完全不同的东西都算成
NO-DEFAULT（2026-11-24 实读 36 条）：

1. **默认就是不动**（"默认（沉默即如此）：不动"）——它**不需要定时器**，
   不影响任何后续行动，归成"没登记"只是噪声；
2. **默认里许诺了动作却没有日期**（"默认：我下一轮派工单……"）——这才是真问题：
   没有任何人在到期时执行它，等于写了当已办。

所以这里出三段，各回答一个不同的问题：

- `EXPIRED`         ——有日期、已经过点，**必须本轮结清或改期**。
  带时刻的按时刻比；只有日期的算到当日 24:00（只比日期会把当天 08:30 到期的读成没到期）。
- `ACTION-NO-DATE`  ——默认行里有「我 + 动作词」却找不到日期：**要么补日期，要么改成"不动"**。
- `DUPLICATE-NUMBER`——同一个 `### <n>.` 出现两次。编号是别的记录引用它时的锚
  （"用户回 §n"），撞号就让那次引用无法判断指的是哪一条；**空块**（只有标题、没有正文）
  是最坏的一种，因为 `analyse()` 根本看不见它（没有默认行），计数器会永远报"没事可做"。
- `SUMMARY`         ——不动型 / 无默认行各多少条，只作背景，不要求动作。

结清的排除是机械的：`~~…~~` 里的文字不算；含「结清」**声明**的条目按声明上的日期判——
早于声明日期的默认算已处置，晚于它的仍然报出来。

> 2026-12-01 修：以前是「正文含『结清』就整条跳过」，于是**只是引用规则原话**
> （「结清时就地写成 `~~…~~ → 已按默认结清 <日期>`」）的活条目会被整条吞掉：
> 实测喂一个「2026-01-01 到期的默认 + 一句规则原话」的坏输入，脚本报 `expired=0`、退出码 0。
> 现在只认**声明形态**（已…结清 / 我把这条…结清 / 本条结清 / 现查结清 / 按现状结清 / 默认生效…
> 结清，或「结清」旁边就有真实日期），并拿声明日期当分界线；`--selftest` 钉住这个坏输入。

用法：`python3 bin/needs_due.py [文件]`（默认 `reports/needs-you.md`）；
加 `--check` 只回答"有没有需要动作的条目"（有则退出码 1），给脚本/定时任务用。
"""
import datetime
import re
import sys

DUE = re.compile(r"沉默到期\s*[:：]?\s*(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?")
ACTION = re.compile(r"我(下一轮|会|将|来|派|执行|去做|重建|跑|补|做)")
INACTION = re.compile(r"不动|不加|不派|不断|维持|保持现状|不主动|不重建|不介入|不理会|只记录")
REGISTERED_INERT = re.compile(r"沉默即如此|不需要定时器|无到期日")
# 「你若…我就…」是**用户触发**的条件动作，不是靠时间到点的承诺：它不需要定时器，
# 需要的是用户开口。同理「直到你明确说」「当它下次汇报时」是事件触发。
CONDITIONAL = re.compile(r"你若|如果你|直到|当.*时|等你|若是你|若你")
DATE_ANY = re.compile(r"\d{4}-\d{2}-\d{2}")
SETTLE = re.compile(r"结清|按默认执行")
# 结清**声明**（第一人称完成语），与「引用规则原话」相对：「结清时就地写成 …」不是声明。
SETTLE_DECLARATIVE = re.compile(r"(已|我把|本条|本节|现查|按现状|默认生效)")
# 规则原话的形态（模板占位、或讲怎么写的句子）——它只是「提到」结清，不是处置动作。
SETTLE_TEMPLATE = re.compile(r"<日期>|就地写成|~~原默认")
SELF_INERT = re.compile(r"不需要你|不用你管|只是让你知道|只报告|等你定")


def strip_struck(text):
    return re.sub(r"~~.*?~~", "", text, flags=re.S)


NUM = re.compile(r"(\d+)\.")


def blocks(path):
    raw = open(path, encoding="utf-8").read()
    for chunk in re.split(r"(?m)^### ", raw)[1:]:
        title = chunk.split("\n", 1)[0].strip()
        yield title, strip_struck(chunk)


def duplicate_titles(path):
    """`{编号: 次数}` for every `### <n>.` that appears more than once.

    Why this is a check and not a rule: the number is the anchor other records cite
    ("用户回 §n"), so two entries sharing one number make that citation ambiguous —
    the reader cannot tell which one the user meant. Measured 2026-12-08: `§274`
    existed twice (one of them an empty block with no body at all) and `§259`/`§260`
    each twice, so the count from `grep -c` on the heading prefix was the evidence,
    not a guess.

    An *empty* block is the worst case: it looks like a settled entry while holding
    nothing, and `analyse()` never sees it because it has no default line — so the
    counters alone would have reported "nothing to do" forever.
    """
    counts = {}
    for title, _body in blocks(path):
        m = NUM.match(title)
        key = m.group(1) if m else title
        counts[key] = counts.get(key, 0) + 1
    return {k: v for k, v in counts.items() if v > 1}


def due_of(text):
    """这一行里「沉默到期」的到期时刻；没有则 None。"""
    m = DUE.search(text)
    if not m:
        return None
    day = datetime.datetime.strptime(m.group(1), "%Y-%m-%d")
    if m.group(2):
        hh, mm = (int(x) for x in m.group(2).split(":"))
        # `24:00` is how several entries spell "end of that day"; datetime
        # rejects hour=24, and one hand-written time must not take the whole
        # checker down (a crash reads exactly like "nothing is due").
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return day + datetime.timedelta(days=1)
        return day.replace(hour=hh, minute=mm)
    return day + datetime.timedelta(days=1)


def settled_on(body):
    """这条条目里「结清 / 按默认执行」**声明**所落的日期；没有声明则 None。

    返回 None  = 没有结清声明，条目还活着，照常判；
    返回 datetime.max = 有声明但没写日期，整条按已结清处理；
    否则返回声明日期：早于它到期的默认算已处置，晚于它的仍会被报出来
    （半结清的条目借此还能被发现，而不是被一个「结清」字样整条吞掉）。
    """
    latest = None
    for line in body.split("\n"):
        if not SETTLE.search(line):
            continue
        if not (SETTLE_DECLARATIVE.search(line) or DATE_ANY.search(line)):
            continue
        if SETTLE_TEMPLATE.search(line):
            continue
        found = re.findall(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?", line)
        if not found:
            return datetime.datetime.max
        for s in found:
            d = datetime.datetime.strptime(s[:10], "%Y-%m-%d")
            if len(s) > 10:
                hh, mm = s[11:].strip().split(":")
                d = d.replace(hour=int(hh), minute=int(mm))
            if latest is None or d > latest:
                latest = d
    return latest


def analyse(path, now):
    expired = []      # (标题, 到期)
    action_no_date = []  # 标题
    inert = []        # 标题
    no_default = []   # 标题

    for title, body in blocks(path):
        body = strip_struck(body)
        settled = settled_on(body)
        lines = [l for l in body.split("\n") if "沉默到期" in l or "默认" in l]
        joined_body = " ".join(body.split("\n"))
        due = None
        for l in lines:
            d = due_of(l)
            if d and (due is None or d < due):
                due = d
        if due:
            # 逐个到期日判：结清声明之前的不算，之后的仍然要报（半结清 / 声明后又写新默认）
            live = [d for d in (due_of(l) for l in lines) if d]
            if settled is not None:
                live = [d for d in live if d > settled]
            if live and min(live) < now:
                expired.append((title, min(live)))
            continue
        if settled is not None:
            continue              # 有结清声明、又没有活着的到期日 → 已结清
        if not lines:
            # 通篇没有「默认」行的：如果正文自己就说了「不需要你做什么 / 只报告」，
            # 那它本来就没有待拍板的事项，不该计入待补队列。
            if re.search(r"不需要你|不用你管|只是让你知道|只报告|等你定", joined_body):
                inert.append(title)
            else:
                no_default.append(title)
            continue
        joined = " ".join(lines)
        if (REGISTERED_INERT.search(joined) or CONDITIONAL.search(joined)
                or not ACTION.search(joined) or INACTION.search(joined)):
            inert.append(title)
            continue
        if DATE_ANY.search(joined):
            # 有日期但没写成「沉默到期」——不是承诺，只是提到某个日子，按不动型处理
            inert.append(title)
            continue
        action_no_date.append(title)

    return expired, action_no_date, inert, no_default


def report(res, path=None):
    expired, action_no_date, inert, no_default = res
    for title, due in expired:
        print(f"EXPIRED  {due:%Y-%m-%d %H:%M}  {title[:70]}")
    for title in action_no_date:
        print(f"ACTION-NO-DATE  {title[:70]}")
    print(f"SUMMARY  expired={len(expired)} action-no-date={len(action_no_date)} "
          f"inert={len(inert)} no-default={len(no_default)}")
    if path:
        dupes = duplicate_titles(path)
        for key, n in sorted(dupes.items(), key=lambda kv: kv[0]):
            print(f"DUPLICATE-NUMBER  §{key} ×{n}")
        return dupes
    return {}


def selftest(tmpdir):
    """钉住修之前那条假绿，以及两种真结清与两种真到期。"""
    import os
    now = datetime.datetime(2026, 12, 1, 12, 0)
    cases = [
        # (名称, 内容, 期望 expired 条数)
        ("引用规则原话 + 活着的过期默认（修之前这条报 0）",
         "### 1. 危险样例\n\n- **我的默认（沉默到期 2026-01-01 08:30）**：派一轮只出表的工单。\n"
         "- 规则原话：结清时就地写成 `~~原默认…~~ → 已按默认结清 <日期>`。\n", 1),
        ("声明里带日期且晚于默认 → 已结清",
         "### 1. 已结清\n\n- **我的默认（沉默到期 2026-01-01 08:30）**：派工单。\n"
         "- **2026-11-30 22:47 已按默认结清**：载体消失。\n", 0),
        ("声明没日期 → 整条按已结清",
         "### 1. 已结清\n\n- **我的默认（沉默到期 2026-01-01 08:30）**：派工单。\n"
         "- 「维持本地」＝我把这条按默认结清。\n", 0),
        ("半结清：声明之后又有新的过期默认 → 要报",
         "### 1. 半结清\n\n- **我的默认（沉默到期 2026-01-01 08:30）**：派工单。\n"
         "- **2026-11-30 22:47 已按默认结清**：这一半处置完。\n"
         "- **新的默认（沉默到期 2026-12-01 00:30）**：再派一轮。\n", 1),
        ("划掉的默认不算",
         "### 1. 作废\n\n- ~~**默认（沉默到期 2026-01-01 08:30）：A**~~ **作废**。\n", 0),
        ("`24:00`（写当天结束）不许把整个检查器打挂 —— 修之前这里 ValueError",
         "### 1. 当天结束\n\n- **我的默认（沉默到期 2026-11-30 24:00）**：不动。\n", 1),
    ]
    bad = 0
    for i, (name, text, want) in enumerate(cases):
        p = os.path.join(tmpdir, f"selftest-{i}.md")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        got = len(analyse(p, now)[0])
        ok = got == want
        print(f"{'ok  ' if ok else 'FAIL'}  expired={got} want={want}  {name}")
        bad += 0 if ok else 1

    # The duplicate-number guard: it must go red on a shared number and stay green on
    # a unique one. A checker that only ever says "no duplicates" is the same shape as
    # the empty-input false green above — so the bad input is part of the test, not a
    # separate claim.
    dup_cases = [
        ("同号两份（含一个空块）→ 要报", "### 1. 甲\n\n- 正文\n\n### 1. 乙\n\n", {"1": 2}),
        ("唯一号 → 不报", "### 1. 甲\n\n- 正文\n\n### 2. 乙\n\n- 正文\n", {}),
        ("无编号的标题不参与（按标题去重）", "### 甲\n\n- 正文\n\n### 乙\n\n- 正文\n", {}),
    ]
    for i, (name, text, want) in enumerate(dup_cases):
        p = os.path.join(tmpdir, f"selftest-dup-{i}.md")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        got = duplicate_titles(p)
        ok = got == want
        print(f"{'ok  ' if ok else 'FAIL'}  dupes={got} want={want}  {name}")
        bad += 0 if ok else 1
    return 1 if bad else 0


def main(argv):
    if "--selftest" in argv:
        import tempfile
        with tempfile.TemporaryDirectory() as day:
            return selftest(day)
    check = "--check" in argv
    args = [a for a in argv[1:] if not a.startswith("--")]
    path = args[0] if args else "reports/needs-you.md"
    res = analyse(path, datetime.datetime.now())
    expired, action_no_date = res[0], res[1]
    dupes = report(res, path)

    if check:
        return 1 if (expired or action_no_date or dupes) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
