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
- `SUMMARY`         ——不动型 / 无默认行各多少条，只作背景，不要求动作。

结清的排除是机械的：`~~…~~` 里的文字不算，正文含「沉默到期」或「结清」也算已登记/已结清。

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


def strip_struck(text):
    return re.sub(r"~~.*?~~", "", text, flags=re.S)


def blocks(path):
    raw = open(path, encoding="utf-8").read()
    for chunk in re.split(r"(?m)^### ", raw)[1:]:
        title = chunk.split("\n", 1)[0].strip()
        yield title, strip_struck(chunk)


def due_of(text):
    """这一行里「沉默到期」的到期时刻；没有则 None。"""
    m = DUE.search(text)
    if not m:
        return None
    day = datetime.datetime.strptime(m.group(1), "%Y-%m-%d")
    if m.group(2):
        hh, mm = m.group(2).split(":")
        return day.replace(hour=int(hh), minute=int(mm))
    return day + datetime.timedelta(days=1)


def main(argv):
    check = "--check" in argv
    args = [a for a in argv[1:] if not a.startswith("--")]
    path = args[0] if args else "reports/needs-you.md"
    now = datetime.datetime.now()

    expired = []      # (标题, 到期)
    action_no_date = []  # 标题
    inert = []        # 标题
    no_default = []   # 标题

    for title, body in blocks(path):
        body = strip_struck(body)
        if "结清" in body:
            continue
        lines = [l for l in body.split("\n") if "沉默到期" in l or "默认" in l]
        joined_body = " ".join(body.split("\n"))
        due = None
        for l in lines:
            d = due_of(l)
            if d and (due is None or d < due):
                due = d
        if due:
            if due < now:
                expired.append((title, due))
            continue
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

    for title, due in expired:
        print(f"EXPIRED  {due:%Y-%m-%d %H:%M}  {title[:70]}")
    for title in action_no_date:
        print(f"ACTION-NO-DATE  {title[:70]}")
    print(f"SUMMARY  expired={len(expired)} action-no-date={len(action_no_date)} "
          f"inert={len(inert)} no-default={len(no_default)}")

    if check:
        return 1 if (expired or action_no_date) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
