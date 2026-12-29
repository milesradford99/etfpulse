#!/bin/bash
# 更新并重启 etfpulse 服务：拉代码 → 跑测试 → 重启 → 检查网页。失败时退回原来的版本。
# 用法：deploy/update.sh [分支名]，不写则留在当前分支。
# etfpulse 不是由 systemd 单元 etfpulse.service 运行时（例如由 Team Harness 托管），只更新代码，不重启。
set -Eeuo pipefail

by_systemd() { systemctl --user is-active -q etfpulse; }

install_unit() {
  install -m 644 deploy/etfpulse.service ~/.config/systemd/user/etfpulse.service
  systemctl --user daemon-reload
}

healthy() {
  for _ in $(seq 20); do
    sleep 1
    if curl -fs -m 3 http://127.0.0.1:8765/api/state >/dev/null; then return 0; fi
  done
  echo "重启后网页打不开，日志："
  journalctl --user -u etfpulse -n 20 --no-pager
  return 1
}

rollback() {
  trap - ERR
  echo "更新失败，退回 ${old:0:7}。"
  git switch -q "$old_branch"
  git reset -q --hard "$old"
  if $restart; then
    install_unit
    systemctl --user restart etfpulse
  fi
  exit 1
}

# 放在函数里整段读入，更新过程中脚本自己被替换也不受影响
main() {
  cd "$(dirname "$(readlink -f "$0")")/.."
  if [ -n "$(git status --porcelain)" ]; then
    echo "目录里有没提交的改动，先处理掉再更新。"
    exit 1
  fi
  old_branch=$(git symbolic-ref --short HEAD)
  old=$(git rev-parse HEAD)
  if by_systemd; then restart=true; else restart=false; fi
  git fetch -q origin
  trap rollback ERR
  git switch -q "${1:-$old_branch}"
  git merge -q --ff-only "origin/$(git symbolic-ref --short HEAD)"
  python3 -m unittest discover -s tests -t tests 2>&1 | tail -3
  if $restart; then
    install_unit
    systemctl --user restart etfpulse
    healthy
  else
    echo "代码已更新，但 etfpulse.service 没在运行，请到托管它的地方重启才会生效。"
  fi
  echo "已更新：${old:0:7} → $(git rev-parse --short HEAD)（$(git symbolic-ref --short HEAD)）"
  exit 0
}
main "$@"
