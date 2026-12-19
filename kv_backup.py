"""备份 ailgns.dev 的 KV 数据到本地目录（.json.gz）。
2026-12-19 站长指令：全面停用邮箱附件备份，改由 Mac mini 本地定时备份。
用法（Mac mini 本地）：
    BACKUP_KEY=... python3 kv_backup.py --out-dir ~/ailgns-kv-backups [--keep-days 90] [--force]
不传 --out-dir 时直接跳过（不再通过 SMTP 发送邮件）。
恢复：解压 .json.gz 得到 [[key, value], …]，逐条写回 Cloudflare KV（TEAM_KV）即可。
"""
import argparse
import glob
import gzip
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request

URL = "https://ailgnsotc.com/api/kv-backup"  # 直连源站，不走 ailgns.dev 的香港转发（见 oracle_prize.py 的 SITE）


def dump(key):
    items, cursor = [], ""
    while cursor is not None:
        req = urllib.request.Request(
            URL + "?cursor=" + urllib.parse.quote(cursor),
            headers={"Authorization": "Bearer " + key, "User-Agent": "monita-kv-backup"},
        )
        j = json.load(urllib.request.urlopen(req, timeout=60))
        items += j["items"]
        cursor = j["cursor"]
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--out-dir", default=os.environ.get("BACKUP_LOCAL_DIR", ""), help="本地备份目录（不填则跳过，不再发邮件）")
    ap.add_argument("--keep-days", type=int, default=90, help="本地最多保留天数，默认 90 天")
    args = ap.parse_args()
    out_dir = os.path.expanduser((args.out_dir or "").strip())
    if not out_dir:
        print("（KV 邮件备份已停用，已迁移至 Mac mini 本地备份；如需本地落盘请传 --out-dir）")
        return
    key = os.environ.get("BACKUP_KEY")
    if not key:
        print("错误：已指定本地备份目录但未设置 BACKUP_KEY", flush=True)
        raise SystemExit(2)
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))  # 北京时间的日期
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, f"ailgns-kv-{day}.json.gz")
    if os.path.exists(target) and not args.force:
        print(f"今日（{day}）本地备份已存在：{target}")
        return
    items = dump(key)
    count = {}
    for k, _ in items:
        p = k.split(":")[0]
        count[p] = count.get(p, 0) + 1
    blob = gzip.compress(json.dumps(items, ensure_ascii=False).encode("utf-8"))
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=out_dir, prefix=".ailgns-kv-", suffix=".tmp", delete=False) as tf:
            tmp_path = tf.name
            tf.write(blob)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    summary = "，".join(f"{p} {n} 条" for p, n in sorted(count.items()))
    print(f"KV 本地备份完成：{target}（共 {len(items)} 条，{len(blob) / 1024:.1f} KB；{summary}）")
    # 清理超过 keep-days 的旧备份
    if args.keep_days > 0:
        cutoff = time.time() - args.keep_days * 86400
        for old in glob.glob(os.path.join(out_dir, "ailgns-kv-*.json.gz")):
            try:
                if os.path.getmtime(old) < cutoff:
                    os.remove(old)
            except OSError:
                pass


if __name__ == "__main__":
    main()
