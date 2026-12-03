#!/bin/bash
# 给服务器上的做市买单机器人换上「少换单」的程序，并打开 / 关掉 BID_LAG（规矩见 bid_maker.py 里 BID_LAG 那段）。
# 只换 bid_maker.py 一个文件：先核对服务器上是不是预想的那一版，是才换，旧的留一份；别的文件、私钥都不碰、不显示。
# 用法（在本机 monita 目录）：
#   bash server/bidbot-lag.sh root@服务器IP          打开：行情涨了，旧买单比该挂的价低 0.1% 以内不换
#   bash server/bidbot-lag.sh root@服务器IP 0.002    打开，用 0.2%
#   bash server/bidbot-lag.sh root@服务器IP off      关掉：回到老规矩（低 0.15 DAI 就换）
set -euo pipefail
HOST="${1:?用法：bash server/bidbot-lag.sh root@服务器IP [0.001|0.002|off]}"
LAG="${2:-0.001}"
case "$LAG" in off|0.0005|0.001|0.0015|0.002|0.003) ;; *) echo "第二个参数只能是 off / 0.0005 / 0.001 / 0.0015 / 0.002 / 0.003"; exit 1 ;; esac
cd "$(dirname "$0")/.."
# 换之前服务器上应该是这一版（monita main 43ba659 的 bid_maker.py，2026-11-28 拆单那次部署的）。不是这一版就停下，什么都不动
OLD_SHA="847057377d82b7664124c6de48c580bdd41d06592b84ab846356e77732adc805"
NEW_SHA=$(shasum -a 256 bid_maker.py | cut -d" " -f1)
python3 bid_lag_test.py >/dev/null || { echo "❌ 本机规则测试没过，不上传"; exit 1; }
CTL="-o ControlMaster=auto -o ControlPath=/tmp/bidlag-%C -o ControlPersist=120"   # 两步共用一条连接：钥匙口令只问一次
# shellcheck disable=SC2086
ssh $CTL "$HOST" 'umask 077; cat > /opt/bidbot/bid_maker.py.new' < bid_maker.py
# shellcheck disable=SC2086
ssh $CTL "$HOST" "OLD_SHA=$OLD_SHA NEW_SHA=$NEW_SHA LAG=$LAG bash -s" <<'REMOTE'
set -euo pipefail
cd /opt/bidbot
sum() { sha256sum "$1" | cut -d" " -f1; }
CUR=$(sum bid_maker.py)
if [ "$(sum bid_maker.py.new)" != "$NEW_SHA" ]; then rm -f bid_maker.py.new; echo "❌ 传上来的文件不完整，什么都没动"; exit 1; fi
if [ "$CUR" = "$NEW_SHA" ]; then
  rm -f bid_maker.py.new; echo "程序已经是新的，不用换"
elif [ "$CUR" = "$OLD_SHA" ]; then
  venv/bin/python -m py_compile bid_maker.py.new || { rm -f bid_maker.py.new; echo "❌ 新程序在服务器上检查没过，什么都没动"; exit 1; }
  cp -p bid_maker.py bid_maker.py.bak-lag
  chmod --reference=bid_maker.py bid_maker.py.new && mv bid_maker.py.new bid_maker.py
  echo "✅ 程序换好了（旧的留在 /opt/bidbot/bid_maker.py.bak-lag）"
else
  rm -f bid_maker.py.new
  echo "❌ 服务器上的 bid_maker.py 和预想的不是同一版，什么都没动。把下面这一行发给技术人员："
  echo "   服务器上的版本号 $CUR"
  exit 1
fi
# 开关写进 /etc/bidbot.env（里面有私钥：只改 BID_LAG 这一行，不显示、不另存副本）
sed -i '/^BID_LAG=/d' /etc/bidbot.env
if [ "$LAG" = off ]; then echo "已关掉 BID_LAG（回到老规矩）"; else echo "BID_LAG=$LAG" >> /etc/bidbot.env; echo "已打开 BID_LAG=$LAG"; fi
systemctl restart bidbot
sleep 10
echo "—— 机器人现在的状态：$(systemctl is-active bidbot) ——"
journalctl -u bidbot -n 14 -o cat --no-pager
REMOTE
echo
echo "做完了。把上面「机器人现在的状态」往下那几行发给技术人员看一眼。"
