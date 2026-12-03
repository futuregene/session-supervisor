#!/bin/sh
# 本工作区的 life-mesh 收件箱。
#
# 为什么需要这层包装：收件箱的旗标是 --agent <agent id>——不是会话 id，也不是工作区路径。
# `life-mesh register` 的文档写明「工作区路径、模型名、自述标题一律不上行」，所以
# `life-mesh list --json` 里**没有** workspace 字段（2026-12-03 实测：14 个 agent 全为 null）。
# 任何按 pwd 解析的写法都会永远解析失败，而且打印"未注册"会让人以为本机根本没注册。
#
# 解析顺序：
#   1. $LIFE_MESH_AGENT 显式覆盖
#   2. config.json 的 mesh_agent_alias（缺省 supervisor）——总管身份跨会话稳定，
#      轮换（bin/monitor_roll.py）不会改它
#   3. 服务端若将来真的返回 workspace，再按 pwd 精确匹配（同工作区多身份时优先上面的别名）
#   4. 同设备上最近一次上线的、未离开（left=false）的 agent
#
# **读完不会自动标记已读**（life-mesh inbox 的语义）：要标记只能显式传 --ack，
# 所以本步骤是只读的，不会把消息从另一个会话嘴里抢走。
# 投递（mesh-deliver 定时任务，`life-mesh deliver`）走 agent → 会话绑定：@supervisor 绑在
# 哪个会话，消息就先送去哪个会话并标记已读，这里只看得到漏投的。绑定归谁见
# .future/memory/mesh-identity.md。
#
# 用法：bin/mesh_inbox.sh [--ack] [--all] [--limit N] [--json]
# 解析不到：打印一行并退出 0（不要让唤醒回合失败），但把原因写清楚——不许静默。
set -u

alias_pref=$(python3 -c 'import json
try:
    print(json.load(open("bin/config.json")).get("mesh_agent_alias") or "supervisor")
except Exception:
    print("supervisor")' 2>/dev/null)
[ -n "${alias_pref:-}" ] || alias_pref=supervisor

agent=${LIFE_MESH_AGENT:-}
if [ -z "$agent" ]; then
  agent=$(life-mesh list --json 2>/dev/null | WS="$(pwd)" ALIAS="$alias_pref" python3 -c '
import json, os, sys
ws = os.environ.get("WS", "")
alias = os.environ.get("ALIAS", "supervisor")
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
items = d if isinstance(d, list) else d.get("agents", [])
live = [a for a in items if isinstance(a, dict) and not a.get("left")]
for a in live:
    if a.get("alias") == alias and a.get("agent_id"):
        print(a["agent_id"])
        sys.exit(0)
same = [a for a in live if a.get("workspace") == ws and a.get("agent_id")]
if same:
    same.sort(key=lambda a: a.get("seen_ms") or 0, reverse=True)
    print(same[0]["agent_id"])
')
fi

if [ -z "${agent:-}" ]; then
  echo "mesh: 解析不到 agent id（alias=${alias_pref}，workspace=$(pwd)，LIFE_MESH_AGENT 未设）——life-mesh 不上行 workspace，所以按 pwd 匹配永远落空；按别名也没找到说明该身份没注册或已 leave。跳过收件，不重试" >&2
  exit 0
fi

exec life-mesh inbox --agent "$agent" "$@"
