#!/usr/bin/env python3
"""omlx 空闲判据：GPU 忙不忙，不能只看 STT/Embedding。

2026-12-01 的事故（本文件的由来）：给 `d2181880` 铸 device 窗口时，开窗闸只 grep 了
`STT transcribe:` 与 `Embedding:`，于是 22:26 判「空闲 26 分钟」成立并开窗——而同一个
`omlx-server` 正在跑 27B 的 `Chat completion`（22:26:43 起 128 tokens / 2.71 s，窗口期间三次
完整体现在日志里）。窗口整个开在满载的 GPU 上，那份收据的计时列只能标成 shared-GPU，
测量白做一次。结论：**这条日志里表示「卡在干活」的行至少三类**——
`STT transcribe:`、`Embedding:`、`Chat completion:`（含 `tokens in … tok/s`）、`Rerank:`。
只看前两类等于把最重的模型流量当成空闲。

用法：
  python3 bin/omlx_idle.py                 # 每类最后活动时刻 + 总空闲分钟
  python3 bin/omlx_idle.py --min 25        # 空闲 ≥ 25 分钟 → exit 0；否则 exit 1
  python3 bin/omlx_idle.py --log <path>    # 换日志（默认真机 ~/.omlx/logs/server.log）

判据是「最后一条忙行距今多久」，不是「取到的最长静默」；`--min` 与 `--note` 是给
`bin/send.py` 那一侧的窗口铸造用的闸，别在别处再写一份不同的口径。
"""
import argparse
import os
import re
import sys
from datetime import datetime

DEFAULT_LOG = os.path.expanduser("~/.omlx/logs/server.log")

# 任何一类有新行 ⇒ 卡在用。加新类时同时改这里和本文件 docstring 的例子。
PATTERNS = [
    ("stt", re.compile(r"STT transcribe:")),
    ("embedding", re.compile(r"Embedding:")),
    ("chat", re.compile(r"Chat completion:")),
    ("rerank", re.compile(r"Rerank:")),  # 每 30 分钟的 reranker 巡检也吃卡
    ("other", re.compile(r"\d+ tokens in \d")),  # 兜底：措辞再换一种也还能测到
]

TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}")


def scan(path, max_bytes=8 * 1024 * 1024):
    """返回 {类名: 最后活动 datetime}；只读日志尾部 max_bytes，避免整文件读进内存。"""
    last = {}
    if not os.path.exists(path):
        return last, "log not found: %s" % path
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            fh.readline()  # 丢掉被截断的半行
        for raw in fh:
            line = raw.decode("utf-8", "replace")
            m = TS.match(line)
            if not m:
                continue
            for entry in PATTERNS:
                name, rx = entry[0], entry[1]
                if rx.search(line):
                    ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    if name not in last or ts > last[name]:
                        last[name] = ts
                    break  # 一行只算一类，避免 chat 行被 tokens 重复计
    return last, None


def main(argv):
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--log", default=DEFAULT_LOG)
    ap.add_argument("--min", type=float, default=None,
                    help="要求的最小空闲分钟数；给了就按它决定退出码")
    ap.add_argument("--quiet", action="store_true", help="只在失败时打印")
    args = ap.parse_args(argv)

    last, err = scan(args.log)
    if err:
        print(err, file=sys.stderr)
        return 2
    if not last:
        print("no activity lines matched in %s" % args.log, file=sys.stderr)
        return 2

    now = datetime.now()
    busy_at = max(last.values())
    idle_min = (now - busy_at).total_seconds() / 60.0

    ok = True
    if args.min is not None and idle_min < args.min:
        ok = False
    if not ok or not args.quiet:
        for name in ("stt", "embedding", "chat", "rerank", "other"):
            if name in last:
                print("%-9s last %s" % (name, last[name].strftime("%Y-%m-%d %H:%M:%S")))
        print("busy_at %s  idle %.1f min  (now %s)"
              % (busy_at.strftime("%H:%M:%S"), idle_min, now.strftime("%H:%M:%S")))
        if args.min is not None:
            print("gate >=%.0f min: %s" % (args.min, "OPEN" if ok else "CLOSED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
