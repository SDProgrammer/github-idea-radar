#!/bin/zsh
cd -- "${0:A:h}" || exit 1
report=$(python3 collect.py) || exit 1
print -r -- "榜单已更新：$report"
open -R "$report"
