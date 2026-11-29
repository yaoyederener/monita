"""🤖 代注册 + 代烧机器人常驻版（站长 2026-11-29「开始做」：从 GitHub Actions 搬到新加坡服务器 5.223.53.54）

为什么搬：GitHub 上的机器人每 5 分钟才被叫起来一次、还要等网站的待办清单在各机房同步（30–60 秒），客户下了单要干等。
现在：
  · 常驻不停，用服务器本机的链节点发交易、查结果（ANUBIS_RPC=http://127.0.0.1:8545，TX_POLL=0.5）；节点落后就先停手（reg_bot.node_ok）
  · 网站一收到委托就通知这里（https://rpc.ailgns.dev/regbot/kick?id=委托编号 → nginx → 本机 127.0.0.1:8790），
    马上按编号去网站取这一张（reg_bot.run(ids=[…])），1–2 秒开工，不等清单同步
  · 通知只带编号，钱怎么收、名字归谁全按网站上存的委托来（要口令才读得到）。编号要像刚下的单（编号开头就是下单时间，10 分钟以内），
    同一个编号只认一次、最多同时记 20 个，每个最多按编号取 2 次——乱敲这个口子占不住机器人（独立审查 2026-11-29）
  · 兜底：每 REG_POLL 秒（默认 5）照旧看一遍整张待办清单；代烧每 BURN_EVERY 秒（默认 60）看一次，网站有新代烧委托时也会马上看（最多 15 秒一次）
  · 代注册和代烧用同一个钱包（REG_KEY），在这一个程序里一前一后做，绝不同时发交易
  · 停机（systemctl stop / restart）：收到信号先把手上这一小批做完再退（systemd 最多等 15 分钟）；真被硬掐断，下次启动 reg_bot.settle 先按链上记录对账
需要的环境变量（/etc/regbot.env，root 600，用 regbot-setkey 写）：REG_KEY、FEEDBACK_KEY、ANUBIS_RPC、TX_POLL、TX_FAILFAST
GitHub 上的 reg 任务必须关掉（otc-refund-keeper.yml 里 reg 任务那行 `if: false  # REG_ON_SERVER`），两边不能同时跑。
"""
import os

os.environ.setdefault("REG_INFLIGHT", "/var/lib/regbot/inflight.json")  # 「收了钱还没做完」的那一批记在这里（见 reg_bot.py）
os.environ.setdefault("SITE_HOST", "ailgnsotc.com")  # 直接走 Cloudflare，不绕香港中转，口令也不进香港机日志

import contextlib
import json
import queue
import re
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import burn_bot
import reg_bot

KICK_PORT = int(os.environ.get("REG_KICK_PORT") or 8790)
POLL = float(os.environ.get("REG_POLL") or 5)          # 没有通知时，多久看一遍整张待办清单（兜底）
BURN_EVERY = float(os.environ.get("BURN_EVERY") or 60)  # 代烧多久看一次
ALIVE = os.environ.get("REG_ALIVE") or "/var/lib/regbot/alive"  # 每轮写一次时间，外面查它就知道机器人还活着
ID_RE = re.compile(r"[0-9a-z]{10,16}")  # 网站的委托编号 = 下单时间（毫秒，36 进制）+ 4 位随机
MAX_IDS, TRIES, BURN_GAP = 20, 2, 15
kicks = queue.Queue(maxsize=200)
seen = {}  # 收到过的编号 → 时间（10 分钟内同一个编号只认一次）
# 每张委托现在做到哪了（reg_bot.hook 报进来）：客户页面经网站 /api/reg-status → /regbot/status?id= 直接问这里，做完那一刻就能显示完成
# （站长 2026-11-29「还有点慢呀」：机器人 5 秒做完，页面靠网站数据库要 55 秒才看到）。只记在内存里，重启就没了——页面会退回问网站
STATUS, SLOCK = {}, threading.Lock()


def on_progress(kind, oid, *a):
    with SLOCK:
        st = STATUS.setdefault(oid, {"s": "working", "n": 0, "done": [], "fail": [], "t": 0})
        st["t"] = time.time()
        if kind == "start":
            st["s"] = "working"
            st["n"] = max(st["n"], len(st["done"]) + len(st["fail"]) + int(a[0]))
        elif kind == "name" and a[0] not in st["done"]:
            st["done"].append(a[0])
        elif kind == "flush":
            st["done"] += [x for x in a[0] if x not in st["done"]]
            st["fail"] += [x for x in a[1] if x not in st["fail"]]
        elif kind == "end":
            st["s"] = "done"
        for k in [k for k, v in STATUS.items() if time.time() - v["t"] > 1800]:  # 半小时前的不留
            STATUS.pop(k, None)
last_burn_kick = [0.0]
stopping = [False]


def fresh_id(i, now):
    """编号像不像刚下的单：开头的下单时间在 10 分钟以内（也不能比现在还晚 2 分钟以上）"""
    if not ID_RE.fullmatch(i):
        return False
    try:
        t = int(i[:-4], 36) / 1000
    except ValueError:
        return False
    return now - 600 <= t <= now + 120


class Kick(BaseHTTPRequestHandler):
    """网站下单后敲一下：/kick?id=委托编号（代注册）或 /kick?burn=1（代烧）。只收编号，立刻回 204"""

    def _go(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        i, now = (q.get("id") or [""])[0], time.time()
        if u.path == "/status":  # 页面问进度（只读）：{ s: working / done / unknown, n, done: [名字], fail: [没成功的 + 原因] }
            with SLOCK:
                st = STATUS.get(i) if ID_RE.fullmatch(i or "") else None
                body = json.dumps({"s": st["s"], "n": st["n"], "done": st["done"], "fail": st["fail"]} if st else {"s": "unknown"}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            if i and fresh_id(i, now) and i not in seen:
                seen[i] = now
                kicks.put_nowait(("reg", i))
            elif q.get("burn") and now - last_burn_kick[0] >= BURN_GAP:
                last_burn_kick[0] = now
                kicks.put_nowait(("burn", ""))
        except queue.Full:
            pass
        self.send_response(204)
        self.end_headers()

    do_GET = do_POST = _go

    def log_message(self, *a):
        pass


class Live:
    """一轮的输出：只有「钱包 Gas」和「没有待办」这种空转的话就先攒着、最后扔掉；一出现别的（干活了、出错了）马上原样写进日志，
    不等这一轮跑完——被掐断时日志里也看得到收了谁的钱、发了哪些交易（独立审查 2026-11-29）。口令一律打码"""
    IDLE = re.compile(r"^(机器人钱包 0x[0-9a-f]+ Gas [\d.]+|没有待办|没有代烧待办)$")

    def __init__(self, tag):
        self.tag, self.buf, self.live, self.part = tag, [], False, ""

    def write(self, s):
        self.part += s
        while "\n" in self.part:
            line, self.part = self.part.split("\n", 1)
            self.line(line)
        return len(s)

    def line(self, line):
        line = re.sub(r"key=[^&\s'\"]+", "key=***", line)
        if self.live:
            sys.__stdout__.write(line + "\n")
            sys.__stdout__.flush()
        elif self.IDLE.match(line.strip()) or not line.strip():
            self.buf.append(line)
        else:
            self.live = True
            sys.__stdout__.write(f"== {time.strftime('%H:%M:%S')} {self.tag}\n" + "".join(x + "\n" for x in self.buf) + line + "\n")
            sys.__stdout__.flush()

    def flush(self):
        pass

    def close(self):
        if self.part:
            self.line(self.part)
            self.part = ""


def quiet(fn, tag, **kw):
    out = Live(tag)
    try:
        with contextlib.redirect_stdout(out):
            r = fn(**kw)
    except Exception as e:
        out.close()
        print(re.sub(r"key=[^&\s'\"]+", "key=***", f"❌ {tag} 出错：{e}"), flush=True)
        time.sleep(3)  # 网站或节点出问题时别连环猛试
        return None
    out.close()
    return r


def alive():
    try:
        os.makedirs(os.path.dirname(ALIVE), exist_ok=True)
        with open(ALIVE, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


def on_stop(sig, frame):
    """systemctl stop / restart：不马上退，先让手上这一小批做完（reg_bot / burn_bot 在两批之间看这个标记）"""
    stopping[0] = True
    reg_bot.STOP[0] = True
    burn_bot.STOP[0] = True
    print("[常驻] 收到停机信号：做完手上这一小批就退出", flush=True)


def main():
    reg_bot.HOOK[0] = on_progress
    try:
        signal.signal(signal.SIGTERM, on_stop)
        signal.signal(signal.SIGINT, on_stop)
    except ValueError:
        pass  # 只有测试里会从别的线程启动；真跑（systemd）一定在主线程
    srv = ThreadingHTTPServer(("127.0.0.1", KICK_PORT), Kick)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[常驻] 代注册 + 代烧机器人启动：通知口 127.0.0.1:{KICK_PORT} · 每 {POLL:g}s 看一遍待办 · 代烧每 {BURN_EVERY:g}s · "
          f"节点 {os.environ.get('ANUBIS_RPC') or '公共节点'} · 网站 {reg_bot.HOST} · 查确认每 {os.environ.get('TX_POLL') or 2}s", flush=True)
    last_list = last_burn = 0.0
    retry = {}  # 编号 → [还能试几次, 下次什么时候试]：通知到了、网站那边这一张却还没读到（各机房同步），过几秒再按编号取一次
    while not stopping[0]:
        alive()
        now = time.time()
        for i, t in list(seen.items()):  # 通知线程也在往里写：先整份拷出来再清旧的
            if now - t > 600:
                seen.pop(i, None)
        wait = max(0.2, min([POLL - (now - last_list), BURN_EVERY - (now - last_burn)] + [t - now for _, t in retry.values()]))
        got = []
        try:
            got.append(kicks.get(timeout=wait))
            time.sleep(0.3)  # 同一时刻的几个通知攒一下一起做
        except queue.Empty:
            pass
        while True:
            try:
                got.append(kicks.get_nowait())
            except queue.Empty:
                break
        for k, i in got:
            if k == "reg" and i not in retry and len(retry) < MAX_IDS:
                retry[i] = [TRIES, 0]
        if stopping[0]:
            break
        if time.time() - last_list >= POLL:  # 整张清单到点了先看（不让按编号重试的把它挤掉）
            quiet(reg_bot.run, "代注册")
            last_list = time.time()
        now = time.time()
        for i in sorted(retry, key=lambda x: retry[x][1]):
            if stopping[0] or retry[i][1] > now:
                continue
            n = quiet(reg_bot.run, f"代注册 {i}", ids=[i])
            retry[i][0] -= 1
            if n or retry[i][0] <= 0:  # 取到了、做了（没做完的大单留在待办里，整张清单那一步接着做）；或者试够了（整张清单兜底）
                retry.pop(i, None)
            else:
                retry[i][1] = time.time() + 3
        if not stopping[0] and (any(k == "burn" for k, _ in got) or time.time() - last_burn >= BURN_EVERY):
            quiet(burn_bot.run, "代烧")
            last_burn = time.time()
    print("[常驻] 已停止（手上的活都做完了）", flush=True)


if __name__ == "__main__":
    main()
