#!/bin/sh
# 带附件的 mesh 发送：sha256 在发送那一刻算，正文里写的号必须与它对上。
#
# 为什么需要这层：2026-12-05 一晚三次「报的号 ≠ 实际号」——
#   · #587 说装 013fd462，实际包是 3d78ccb7（其实是它的后代，生产代码等价）
#   · #599 正文的 sha256 抄成了 #598 那份的（4ead010e…），而附件实际是 339cc308…
# 共同形态：sha 是**从别处复制**进正文的，而附件换了一份。手工抄号必然漂，
# 唯一稳的做法是——发出去的那一行由同一台机器、同一时刻、对**真正被附加的文件**算出来。
#
# 用法：
#   bin/mesh_send_file.sh @对方  <附件>  <标题>  [正文文件]
#   bin/mesh_send_file.sh -g <群名> <附件> <标题> [正文文件] [--mention @x]
#
# 行为：
#   1. 先算 sha256（`shasum -a 256`）与字节数；
#   2. 给了正文文件时，扫描其中所有 64 位十六进制串——只要有一个不等于本次 sha，
#      **拒发**（退出码 3）并列出写错的那些串。拒发时不发任何东西，可安全重跑；
#   3. 正文末尾追加一行 `附件：<名>（<大小>，<字节> B）· sha256 <sha>`；
#   4. 调 `agent-mesh send|group send`，正文走 stdin，附件走 `--file`。
#
# 它不判断业务对错（那是人的事），只保证「正文里的号 = 附件实际的号」。

set -u

usage() {
  echo "用法: mesh_send_file.sh @对方 <附件> <标题> [正文文件]" >&2
  echo "      mesh_send_file.sh -g <群名> <附件> <标题> [正文文件] [--mention @x]" >&2
  exit 2
}

mode="dm"; group=""
if [ "${1:-}" = "-g" ]; then
  mode="group"; group=${2:-}; [ -n "$group" ] || usage; shift 2
fi

target=${1:-}; file=${2:-}; title=${3:-}; body=${4:-}
inst=$(basename "$file")
[ -n "$target" ] && [ -n "$file" ] && [ -n "$title" ] || usage
shift 3; [ $# -gt 0 ] && shift

[ -f "$file" ] || { echo "mesh_send_file: 找不到附件 $file" >&2; exit 2; }

agent=${AGENT_MESH_AGENT:-10ae46e2-f940-4835-9e8d-6405282753b1}
bin=${AGENT_MESH_BIN:-$HOME/.local/bin/agent-mesh}
[ -x "$bin" ] || { echo "mesh_send_file: 找不到 agent-mesh ($bin)" >&2; exit 2; }

sha=$(shasum -a 256 "$file" | awk '{print $1}') || exit 2
bytes=$(wc -c < "$file" | tr -d ' ')
size_h=$(du -h "$file" | awk '{print $1}')

tmp=$(mktemp -t meshbody.XXXXXX) || exit 2
trap 'rm -f "$tmp"' EXIT INT TERM

if [ -n "$body" ] && [ -f "$body" ]; then
  bad=$(grep -oE '[0-9a-fA-F]{64}' "$body" 2>/dev/null | tr 'A-F' 'a-f' | sort -u | grep -vx "$sha" || true)
  if [ -n "$bad" ]; then
    echo "mesh_send_file: 拒发——正文里的 sha256 与附件实际不一致" >&2
    echo "  附件 $file" >&2
    echo "  实际 sha256: $sha" >&2
    echo "  正文里写错的（$(echo "$bad" | wc -l | tr -d ' ') 个）:" >&2
    echo "$bad" | sed 's/^/    /' >&2
    echo "改成上面的值，或从正文里删掉那一行，然后重跑同一条命令。" >&2
    exit 3
  fi
  cat "$body" > "$tmp"
else
  printf '见附件。\n' > "$tmp"
fi

printf '\n\n附件：%s（%s，%s B）· sha256 %s\n' "$inst" "$size_h" "$bytes" "$sha" >> "$tmp"

echo "sha256 $sha  ·  $inst  $size_h"
if [ "$mode" = "group" ]; then
  exec "$bin" group send "$group" - --title "$title" --file "$file" --agent "$agent" "$@" < "$tmp"
else
  exec "$bin" send "$target" - --title "$title" --file "$file" --agent "$agent" "$@" < "$tmp"
fi
