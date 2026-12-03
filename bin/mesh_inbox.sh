#!/bin/sh
# 本工作区的 life-mesh 收件箱。
#
# 为什么需要这层包装：收件箱的旗标是 --agent <agent id>，不是会话 id。
# 直接从唤醒流程里猜 id 只会拿到 "unknown flag: --session" 而静默跳过——
# 于是跨设备消息永远没人读，发送方却以为送到了。
# 这里按“本工作区的注册记录”解析 agent id（life-mesh list --json 的 workspace 字段）。
#
# 用法：bin/mesh_inbox.sh [--ack] [--all] [--limit N] [--json]
# 未注册 / 服务端取不到：打印一行并退出 0（不要为此重试、也不要让唤醒回合失败）。
set -u

ws=$(pwd)
agent=$(life-mesh list --json 2>/dev/null | WS="$ws" python3 -c '
import json, os, sys
ws = os.environ.get("WS", "")
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
items = d if isinstance(d, list) else d.get("agents", [])
best = None
for a in items:
    if not isinstance(a, dict) or a.get("left"):
        continue
    if a.get("workspace") == ws:
        # 同一工作区可能有多个身份：优先 @supervisor，其次取最近一次上线
        if a.get("alias") == "supervisor":
            print(a.get("agent_id") or "")
            sys.exit(0)
        if best is None or (a.get("seen_ms") or 0) > (best.get("seen_ms") or 0):
            best = a
if best:
    print(best.get("agent_id") or "")
')

if [ -z "${agent:-}" ]; then
  echo "mesh: 本工作区未注册（${ws}）——跳过收件，不回退重试" >&2
  exit 0
fi

exec life-mesh inbox --agent "$agent" "$@"
