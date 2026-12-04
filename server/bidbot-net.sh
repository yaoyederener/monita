#!/bin/bash
# 给服务器上的做市买单机器人换上「每笔卖出进池子的正好是 N 枚」的程序，并打开 / 关掉 BID_SELL_NET（规矩见 bid_maker.py 里 BID_SELL_NET 那段）。
# 只换 bid_maker.py 一个文件：先核对服务器上是不是预想的那一版，是才换，旧的留一份；别的文件、私钥都不碰、不显示。
# 用法（在本机 monita 目录）：
#   bash server/bidbot-net.sh root@服务器IP          打开：每笔卖 0.010309278350515463 枚 → 进池子正好 0.01、税 0.000309278350515463
#   bash server/bidbot-net.sh root@服务器IP off      关掉：回到每笔 0.1 枚（BID_SELL_CHUNK）
set -euo pipefail
HOST="${1:?用法：bash server/bidbot-net.sh root@服务器IP [0.01|off]}"
NET="${2:-0.01}"
case "$NET" in off|0.01) ;; *) echo "第二个参数只能是 off / 0.01"; exit 1 ;; esac
cd "$(dirname "$0")/.."
# 换之前服务器上应该是这一版（monita main 647b90e 的 bid_maker.py，2026-12-03 少换单那次部署的）。不是这一版就停下，什么都不动
OLD_SHA="f7eb836d8ba47c67343eb6e28371241b8581259832a1a7f481ee24c13a68c5d9"
NEW_SHA=$(shasum -a 256 bid_maker.py | cut -d" " -f1)
python3 bid_net_test.py >/dev/null || { echo "❌ 本机规则测试没过，不上传"; exit 1; }
python3 bid_lag_test.py >/dev/null || { echo "❌ 本机规则测试（少换单）没过，不上传"; exit 1; }
CTL="-o ControlMaster=auto -o ControlPath=/tmp/bidnet-%C -o ControlPersist=120"   # 两步共用一条连接：钥匙口令只问一次
# shellcheck disable=SC2086
ssh $CTL "$HOST" 'umask 077; cat > /opt/bidbot/bid_maker.py.new' < bid_maker.py
# shellcheck disable=SC2086
ssh $CTL "$HOST" "OLD_SHA=$OLD_SHA NEW_SHA=$NEW_SHA NET=$NET bash -s" <<'REMOTE'
set -euo pipefail
cd /opt/bidbot
sum() { sha256sum "$1" | cut -d" " -f1; }
CUR=$(sum bid_maker.py)
if [ "$(sum bid_maker.py.new)" != "$NEW_SHA" ]; then rm -f bid_maker.py.new; echo "❌ 传上来的文件不完整，什么都没动"; exit 1; fi
if [ "$CUR" = "$NEW_SHA" ]; then
  rm -f bid_maker.py.new; echo "程序已经是新的，不用换"
elif [ "$CUR" = "$OLD_SHA" ]; then
  venv/bin/python -m py_compile bid_maker.py.new || { rm -f bid_maker.py.new; echo "❌ 新程序在服务器上检查没过，什么都没动"; exit 1; }
  cp -p bid_maker.py bid_maker.py.bak-net
  chmod --reference=bid_maker.py bid_maker.py.new && mv bid_maker.py.new bid_maker.py
  echo "✅ 程序换好了（旧的留在 /opt/bidbot/bid_maker.py.bak-net）"
else
  rm -f bid_maker.py.new
  echo "❌ 服务器上的 bid_maker.py 和预想的不是同一版，什么都没动。把下面这一行发给技术人员："
  echo "   服务器上的版本号 $CUR"
  exit 1
fi
# 开关写进 /etc/bidbot.env（里面有私钥：只改 BID_SELL_NET 这一行，不显示、不另存副本）
sed -i '/^BID_SELL_NET=/d' /etc/bidbot.env
if [ "$NET" = off ]; then echo "已关掉 BID_SELL_NET（回到每笔 0.1 枚）"; else echo "BID_SELL_NET=$NET" >> /etc/bidbot.env; echo "已打开 BID_SELL_NET=$NET（进池子的正好 $NET 枚）"; fi
systemctl restart bidbot
sleep 10
echo "—— 机器人现在的状态：$(systemctl is-active bidbot) ——"
journalctl -u bidbot -n 14 -o cat --no-pager
REMOTE
echo
echo "做完了。把上面「机器人现在的状态」往下那几行发给技术人员看一眼。"
