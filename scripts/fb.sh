#!/bin/sh
# 运行 feishu_backup.py。优先用 feishu-docx 自带的 Python（装了 feishu-docx 就一定有），否则用系统的 python3。
# 脚本只用 Python 标准库，所以 python3（3.8 及以上）也可以。
DIR="$(cd "$(dirname "$0")" && pwd)"
PY=""
UV="$(command -v uv 2>/dev/null)"
if [ -z "$UV" ]; then  # PATH 里没有 uv 时，再去常见安装位置找
  for c in "$HOME/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
    [ -x "$c" ] && { UV="$c"; break; }
  done
fi
if [ -n "$UV" ]; then
  P="$("$UV" tool dir 2>/dev/null)/feishu-docx/bin/python"
  [ -x "$P" ] && PY="$P"
fi
if [ -z "$PY" ]; then
  BIN="$(command -v feishu-docx 2>/dev/null)"
  if [ -z "$BIN" ]; then
    for c in "$HOME/.local/bin/feishu-docx" /opt/homebrew/bin/feishu-docx /usr/local/bin/feishu-docx; do
      [ -x "$c" ] && { BIN="$c"; break; }
    done
  fi
  if [ -n "$BIN" ]; then
    while [ -L "$BIN" ]; do  # 顺着符号链接找到真正的安装位置，python 就在旁边
      T="$(readlink "$BIN")"
      case "$T" in /*) BIN="$T" ;; *) BIN="$(dirname "$BIN")/$T" ;; esac
    done
    P="$(dirname "$BIN")/python"
    [ -x "$P" ] && PY="$P"
  fi
fi
[ -n "$PY" ] || PY="python3"
exec "$PY" -I "$DIR/feishu_backup.py" "$@"
