#!/bin/bash
# 在新加坡服务器（5.223.53.54）上装「代注册 + 代烧」常驻机器人（reg_daemon.py）。站长 2026-11-29「开始做」。
# 只装程序、加 nginx 通知口，不放私钥、不启动；启动用 regbot-setkey（会先确认 GitHub 上的旧机器人已经停了）。
# 用法（在自己电脑的终端里一行；<提交号> 是要装的 monita 提交，40 位）：
#   ssh root@5.223.53.54 'curl -fsSL https://raw.githubusercontent.com/yaoyederener/monita/<提交号>/server/regbot-install.sh | bash -s <提交号>'
# 整个脚本包在 main 里、最后一行才执行：下载到一半断了不会只跑半截
set -euo pipefail

main() {
  local REV="${1:-}"
  [[ "$REV" =~ ^[0-9a-f]{40}$ ]] || { echo "[regbot] ❌ 要给 40 位的提交号（不能用 main，免得各文件拿到不同版本）"; exit 1; }
  local RAW="https://raw.githubusercontent.com/yaoyederener/monita/$REV"
  local D=/opt/regbot
  local FILES="reg_daemon.py reg_bot.py burn_bot.py chains.py ailgns_lp_monitor.py server/regbot-setkey"
  say() { echo "[regbot] $*"; }

  mkdir -p "$D" /var/lib/regbot && chmod 700 /var/lib/regbot
  for f in $FILES; do curl -fsSL "$RAW/$f" -o "$D/$(basename "$f").new"; done   # 先全部下载好，有一个下不来就整体不动
  for f in $FILES; do mv "$D/$(basename "$f").new" "$D/$(basename "$f")"; done
  chmod 700 "$D/regbot-setkey" && ln -sf "$D/regbot-setkey" /usr/local/bin/regbot-setkey
  echo "$REV" > "$D/VERSION"
  [ -x "$D/venv/bin/python" ] || { apt-get install -y -q python3-venv >/dev/null; python3 -m venv "$D/venv"; }
  "$D/venv/bin/pip" install -q "eth-account==0.13.4"
  (cd "$D" && venv/bin/python -c 'import reg_daemon, reg_bot, burn_bot; assert callable(reg_bot.run) and callable(reg_bot.settle) and callable(burn_bot.run)')
  say "程序已放到 $D（版本 ${REV:0:9}），能正常载入"

  cat > /etc/systemd/system/regbot.service <<'UNIT'
[Unit]
Description=AiLGNS reg + burn bot (resident)
After=network-online.target anubis-geth.service
Wants=network-online.target

[Service]
WorkingDirectory=/opt/regbot
EnvironmentFile=/etc/regbot.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/regbot/venv/bin/python -u reg_daemon.py
Restart=always
RestartSec=5
# 停机 / 重启时先让手上这一小批做完（收了钱就一定注册完或退款），最多等 15 分钟
TimeoutStopSec=900
MemoryMax=300M
CPUQuota=50%

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  say "systemd 单元 regbot 已写好"

  # nginx：rpc.ailgns.dev 上加一个通知口 /regbot/kick → 本机 127.0.0.1:8790（网站下单后敲一下，机器人马上来取）
  local C=/etc/nginx/conf.d/anubis-rpc.conf SN=/etc/nginx/snippets/regbot-kick.conf ZN=/etc/nginx/conf.d/regbot-kick-zone.conf
  local BK; BK="/etc/nginx/anubis-rpc.conf.bak-$(date +%Y%m%d%H%M%S)"
  mkdir -p /etc/nginx/snippets
  cp "$C" "$BK"                                   # 每次都备份这一次改之前的样子；出错只退这一次的改动
  [ -f "$SN" ] && cp "$SN" "$SN.prev" || rm -f "$SN.prev"
  [ -f "$ZN" ] && cp "$ZN" "$ZN.prev" || rm -f "$ZN.prev"
  # 全站一个总闸：每秒最多 5 次通知（按 IP 限的话，慢慢乱敲拦不住）
  echo 'limit_req_zone $server_name zone=regkick:1m rate=5r/s;' > "$ZN"
  cat > "$SN" <<'NG'
# 网站下单后通知代注册机器人马上开工（只带委托编号；机器人自己拿口令去网站按编号取，乱敲占不住它，见 reg_daemon.py）
location = /regbot/kick {
    limit_req zone=regkick burst=10 nodelay;
    proxy_pass http://127.0.0.1:8790/kick$is_args$args;
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_connect_timeout 2s;
    proxy_read_timeout 5s;
    access_log off;
}
# 客户页面问进度（只读，经网站 /api/reg-status 转过来）：机器人自己记的，实时，不等网站数据库同步（站长 2026-11-29「还有点慢呀」）
location = /regbot/status {
    limit_req zone=rpc_ip burst=50 nodelay;
    proxy_pass http://127.0.0.1:8790/status$is_args$args;
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_connect_timeout 2s;
    proxy_read_timeout 5s;
    access_log off;
}
NG
  if ! grep -q "regbot-kick.conf" "$C"; then
    sed -i 's#^    location / { return 404; }#    include /etc/nginx/snippets/regbot-kick.conf;\n    location / { return 404; }#' "$C"
    [ "$(grep -c 'regbot-kick.conf' "$C")" = 1 ] || { say "❌ 没找到 rpc.ailgns.dev 的插入位置（或插了不止一处），nginx 没改"; cp "$BK" "$C"; exit 1; }
  fi
  local T; T=$(nginx -t 2>&1) || {
    say "❌ nginx 检查没过，只退这一次的改动："; echo "$T" | tail -5
    cp "$BK" "$C"
    if [ -f "$SN.prev" ]; then mv "$SN.prev" "$SN"; else rm -f "$SN"; fi
    if [ -f "$ZN.prev" ]; then mv "$ZN.prev" "$ZN"; else rm -f "$ZN"; fi
    nginx -t && systemctl reload nginx; exit 1
  }
  systemctl reload nginx && say "nginx 通知口已加好（改之前的备份：$BK）"

  if systemctl is-active -q regbot; then
    say "⚠️ 机器人正在跑旧版本：要换成新版跑 systemctl restart regbot（它会先把手上这一小批做完再换）"
  else
    say "✅ 装好了（还没启动）。下一步在自己电脑上：ssh -t root@5.223.53.54 regbot-setkey"
  fi
}

main "$@"
