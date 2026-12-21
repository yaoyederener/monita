"""
🏆 OTC 手续费周榜发奖（站长 2026-11-15 定，规则在网站 lib/weekly.js）

只做两件事：
  ① 叫网站结算刚结束的那一周、核对谁烧了创世名：GET /api/weekly?pay=1&key=BACKUP_KEY
  ② 把网站说「可以发」的奖发出去。站长定「发 AiLGNS」：每个人分到的是一个 DAI 金额，
     发的时候用【周榜专用钱包】里的 DAI 在本站 OTC 吃最便宜的卖单买成 AiLGNS，买到多少转给他多少，然后告诉网站记为已发。
     这样不管币价怎么动，钱包都不会不够发（每个人花的就是自己那份 DAI）。

钥匙：WEEKLY_KEY = 周榜专用钱包的私钥（这个钱包只放周榜的钱；站长自己建、自己放进 GitHub Secret）。
      BACKUP_KEY = 读写网站发奖记录用的口令。
没有 WEEKLY_KEY：只做 ①，不发钱。这个脚本碰不到别的钱包，也不改任何合约。

绝不重复发（三道）：
  1. 动钱之前先到网站把这一笔「锁住」（action=lock）。锁不上（已发 / 已锁 / 没烧）就跳过。
  2. 锁上以后才买币、转账；转完马上把交易哈希写进 data/weekly_prize.json，再告诉网站记为已发。
  3. 网站记账没成：下一轮只补记账，不再发。锁了以后一枚币都没买到（卖单被别人抢了）：钱没动，解锁下轮再来。
     买到了但没转成（中途断了）：这一笔就一直锁着，网站会提醒站长人工核对，脚本不会自己重发。
     网站上卡在「发放中」、本机却记着已经发出（有交易哈希）的：多半是网站那边「已发」被几乎同时的另一次写入盖掉了，
     每轮把交易哈希再报一次（网站认得已记过的，不会重复记，更不会重发钱）。
"""
import argparse
import json
import os
import calendar
import hashlib
import time
import urllib.request

from eth_account import Account

from chains import rpc, send_tx as _send_tx

SITE = "https://ailgnsotc.com/api/weekly"  # 直连源站，不走 ailgns.dev 的香港转发（见 oracle_prize.py 的 SITE）
BOOK = "https://ailgnsotc.com/api/book?m=ailgns&fresh=1"
DAI = "0x83fd06f0846d9d90b3016bf670efe2e0b11cde14"  # Anubis 的 DAI：原生币的 ERC20 外壳
AIL = "0x256edb652db43e721ec6a12b6b51b6967d3bb8cb"
AIL_PAIR = "0x0a1cce65d995c6c5100e6f5ba3c388ef34cecaf0"  # token0 = AiLGNS，token1 = DAI
OTC = "0x4e730be6d46be71223ded5a32dc45799f6d4bc15"  # AiLGNS/DAI OTC 合约
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "weekly_prize.json")
TX = "https://anubisscan.io/tx/"
GAS_KEEP = 5 * 10**17  # 发完以后钱包里至少还剩 0.5 DAI 付 Gas
BUY_CAP = 1.5  # 买入限价：单价不高于 DEX 现价 × 1.5（和每日奖池、网站预言机封顶一致）
COVER = 0.95  # 盘口上限价内的卖单至少够花掉这笔奖金的 95% 才动手，不然等下一轮（免得只买到一点点就发）
ONE = 10**18
MAX_U = (1 << 256) - 1


def pad(a):
    return a.lower().replace("0x", "").rjust(64, "0")


XFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"  # ERC20 Transfer
LOOKBACK = 5 * 86400  # 发奖前上链核对最多往回查 5 天（和 oracle_prize.py 一样；更早的看本机的 sent / ok 记录）


NONCE = {}  # 钱包（小写地址）→ 这一轮下一笔交易用哪个编号。发奖前核对过链上以后才有（见 paid_before）；None = 这一轮这个钱包有一笔交易结果不确定


def send_tx(chain, acct, to, data, label, nonce=None):
    """和 chains.send_tx 一样，只多一条（复查 2026-11-30）：这个钱包核对过链上以后，交易编号由这里按顺序排——
    核对到的那个块为止上链的笔数，加上这一轮自己发出、已经上链的笔数（成交、没成交都算）。
    之前发出去、晚到的那笔（比如等不到回执就退出的那一轮发的奖）和这一轮的交易用的是同一个编号，链上只会有一笔，不会两笔都到账。
    结果不确定的（等回执超时、发送时节点报错）：这一轮这个钱包不再发任何交易，下一轮核对清楚再说"""
    k = acct.address.lower()
    if nonce is None and k in NONCE:
        if NONCE[k] is None:
            raise RuntimeError(f"{label}没发：这一轮这个钱包有一笔交易结果不确定，先不发了")
        nonce = NONCE[k]
    try:
        h = _send_tx(chain, acct, to, data, label, nonce)
    except Exception as e:
        if NONCE.get(k) is not None:
            m = str(e)
            if m.startswith(label + "失败: 0x"):
                NONCE[k] += 1  # 上链了、没成交（比如单子被人抢先吃了）：编号也用掉了
            elif not m.startswith(("RPC eth_estimateGas", "RPC eth_gasPrice")):  # 这两种是还没发出去就报错，编号没用
                NONCE[k] = None
        raise
    if NONCE.get(k) is not None:
        NONCE[k] += 1
    return h


def tag(pid):
    """每笔周奖专属的「暗号」：转账数量在小数点后第 7 位以后的零头（和 oracle_prize.py 同一个办法）。链上看到就知道是哪一笔奖"""
    return int(hashlib.sha256(str(pid).encode()).hexdigest(), 16) % (10**12 - 1) + 1


def cyc_end(pid):
    """这一周结束（北京时间下周一 0 点）的时间戳；pid 形如 wk:2026-11-23:0x…"""
    return calendar.timegm(time.strptime(str(pid).split(":")[1], "%Y-%m-%d")) - 8 * 3600 + 7 * 86400


def paid_before(items, pool):
    """🛡 防重复发（站长 2026-11-30，和 oracle_prize.py 同一个办法）：网站名单上的「锁 / 已发」可能被几乎同时的另一次写入盖掉，
    本机状态文件要等整个任务跑完才提交、下一轮未必看得到，所以动钱之前只信链上。
    返回 ({奖项编号: (交易哈希, 枚数)}, 截至查到的那个块周榜钱包上链的交易笔数——这一轮的交易编号从它往后排，见 send_tx)：
    ① 新发的每笔都带这笔奖的暗号（tag），零头对上就是这笔；
    ② 以前发的没有暗号：这一周结束后 10 天内、给同一个收款人的转账算这笔发过——但零头是这个人别的周的暗号的不算（那是别的周发的）。
    一笔转账只认一笔奖。最多往回查 5 天（LOOKBACK）。周榜钱包还有已发出、没上链的交易，或者节点落后两分钟以上，直接报错、这轮不发（复查 2026-11-30，见 oracle_prize.py）。
    「已发出、没上链」只看得到应答的那台节点自己的交易池（几台节点的池不一定互通），是尽力而为；真正兜底的是交易编号（见 send_tx）"""
    want = {}
    for p in items:
        want.setdefault(p["a"].lower(), []).append({"id": p["id"], "tag": tag(p["id"]), "t": cyc_end(p["id"])})
    if not want:
        return {}, None
    first = calendar.timegm(time.strptime("2026-11-09", "%Y-%m-%d")) - 8 * 3600  # 周榜开始前一周的周一
    def other_tags(addr):  # 这个人每一周（周榜开始到下周）的暗号
        out, t = set(), first
        while t < time.time() + 14 * 86400:
            out.add(tag("wk:" + time.strftime("%Y-%m-%d", time.gmtime(t + 8 * 3600)) + ":" + addr))
            t += 7 * 86400
        return out
    latest = int(rpc("anubis", "eth_blockNumber", []), 16)
    ts = lambda b: int(rpc("anubis", "eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
    t_now, back = ts(latest), min(200000, latest - 1)
    if time.time() - t_now > 120:  # 节点落后（最新的块是两分钟以前的）：可能还看不到刚发出去的那笔，这轮不发
        raise RuntimeError(f"节点落后 {int(time.time() - t_now)} 秒")
    # 截至「下面要查到的这个块」上链了几笔（不用 latest：几次查询可能落到不同的节点上，要和查的范围对得上）；发出去的（含还在排队的）一共几笔
    n_on = int(rpc("anubis", "eth_getTransactionCount", [pool, hex(latest)]), 16)
    n_out = int(rpc("anubis", "eth_getTransactionCount", [pool, "pending"]), 16)
    if n_out != n_on:
        raise RuntimeError(f"周榜钱包还有交易已发出、没上链（发出 {n_out} 笔，截至块 {latest} 上链 {n_on} 笔），等它上链再核对")
    rate = back / max(1, t_now - ts(latest - back))
    blk = lambda t: latest - int((t_now - t) * rate)
    for addr, L in want.items():
        tags = other_tags(addr)
        for w in L:
            w["b0"], w["b1"], w["others"] = blk(w["t"]) - 600, blk(w["t"] + 10 * 86400), tags - {w["tag"]}
    x, found = max(0, latest - int(LOOKBACK * rate), blk(min(w["t"] for L in want.values() for w in L)) - 5000), {}
    tos = ["0x" + pad(a) for a in want]
    while x <= latest:
        y = min(latest, x + 4999)
        for l in rpc("anubis", "eth_getLogs", [{"address": AIL, "fromBlock": hex(x), "toBlock": hex(y), "topics": [XFER, "0x" + pad(pool), tos]}]):
            to, v, b = ("0x" + l["topics"][2][-40:]).lower(), int(l["data"], 16), int(l["blockNumber"], 16)
            ws = [w for w in want.get(to, []) if w["id"] not in found]
            hit = next((w for w in ws if v % 10**12 == w["tag"]), None)  # ① 暗号对上
            if not hit:  # ② 老转账：这一周结束后 10 天内，零头不是这个人别的周的暗号
                hit = next((w for w in ws if w["b0"] <= b <= w["b1"] and v % 10**12 not in w["others"]), None)
            if hit:
                found[hit["id"]] = (l["transactionHash"], round(v / 1e18, 6))
        x = y + 1
    return found, n_on


def http(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers={"content-type": "application/json", "user-agent": "ailgns-keeper"})
    return json.load(urllib.request.urlopen(req, timeout=60))


def bought(h, me):
    """这张吃单实际买到多少 AiLGNS（最小单位）：读这笔交易自己的回执，把 OTC 转给周榜钱包的 AiLGNS 加起来（1% 手续费转给了别人，不算在内）。
    复查 2026-11-30：不再用「买之前、买之后各读一次余额相减」——rpc() 只有出错才换节点，换到的那台落后多少都照收，两次读可能落到块高不同的节点上：
    上一轮晚到账的吃单会被算到这个人头上、多发给他；明明买到了也可能读成 0，于是解锁、下一轮再花一次钱。回执只管这一笔交易，别的交易什么时候到账都不影响。
    回答的节点还没有这个块（比交易确认时回答的那台慢）、读不到回执：每 2 秒再读，最多等两分半（发奖前核对过节点落后不到两分钟）；还读不到返回 None（买到多少说不准）"""
    me_t, otc_t = "0x" + pad(me), "0x" + pad(OTC)
    end = time.time() + 150
    while True:
        try:
            r = rpc("anubis", "eth_getTransactionReceipt", [h])
        except Exception:  # 几台节点都报错：等一会儿再读
            r = None
        if r:
            return sum(int(l["data"], 16) for l in r.get("logs") or []
                       if l["address"].lower() == AIL and len(l["topics"]) == 3 and l["topics"][0] == XFER
                       and l["topics"][1].lower() == otc_t and l["topics"][2].lower() == me_t)
        if time.time() >= end:
            return None
        time.sleep(2)


def num(to, data):
    return int(rpc("anubis", "eth_call", [{"to": to, "data": data}, "latest"]), 16)


def wei(amt):
    return int(round(float(amt) * 100)) * 10**16  # 网站给的是两位小数的 DAI


def sells_under_cap(now_ts):
    """本站 OTC 上限价以内、还开着的 AiLGNS 卖单，从便宜到贵：[(单价, 单号, give_t, want_t, give_l)]"""
    w = rpc("anubis", "eth_call", [{"to": AIL_PAIR, "data": "0x0902f1ac"}, "latest"])[2:]
    r_ail, r_dai = int(w[:64], 16), int(w[64:128], 16)
    if r_ail <= 0 or r_dai <= 0:
        raise RuntimeError("AIL_PAIR 储备异常，暂停吃单")
    cap = r_dai * BUY_CAP / r_ail
    bk = http(BOOK)
    ws, frm = bk["orders"][2:], int(bk.get("from", 0))
    ws = [ws[k:k + 64] for k in range(0, len(ws), 64)]
    n_ord = int(ws[1], 16) if len(ws) > 1 else 0
    out = []
    for k in range(n_ord):
        o = ws[2 + k * 7: 9 + k * 7]
        if len(o) < 7:
            break
        sell, is_open, expiry = int(o[1], 16) == 1, int(o[2], 16) == 1, int(o[3], 16)
        give_t, want_t, give_l = int(o[4], 16), int(o[5], 16), int(o[6], 16)
        if sell and is_open and give_l > 0 and expiry > now_ts + 60 and give_t > 0 and want_t > 0 and want_t / give_t <= cap:
            out.append((want_t / give_t, frm + k, give_t, want_t, give_l))
    out.sort()
    return out, cap


def plan(sells, budget):
    """用 budget（DAI）从便宜到贵吃单：[(单号, 买多少枚, 付多少 DAI, 单价)]。每张单至少付 1 DAI（合约的最小吃单额）"""
    fills, spent = [], 0
    for px, oid, give_t, want_t, give_l in sells:
        if budget - spent < ONE:
            break
        amount = min(give_l, (budget - spent) * give_t // want_t)
        pay = -(-amount * want_t // give_t)  # 向上取整
        while pay > budget - spent and amount > 0:
            amount -= 10**12
            pay = -(-amount * want_t // give_t)
        if pay < ONE or amount <= 0:
            continue
        fills.append((oid, amount, pay, px))
        spent += pay
    return fills, spent


def main():
    print("周榜奖金已于 2026-12-21 停办并合并升级为统一奖池「幸运随机空投」，本脚本已停用")
    return
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    dry = ap.parse_args().dry_run
    NONCE.clear()  # 交易编号每一轮重新从链上核对（见 send_tx）
    key = os.environ.get("BACKUP_KEY")
    if not key:
        print("没有 BACKUP_KEY，周榜这一轮不跑")
        return
    st = json.load(open(STATE)) if os.path.exists(STATE) else {"sent": {}}

    def save():
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w") as f:
            json.dump(st, f)

    def mark_paid(pid, rec):
        http(SITE, {"action": "paid", "id": pid, "tx": rec["tx"], "ail": rec["ail"], "key": key})
        st.setdefault("ok", {})[pid] = rec  # 网站记上了：挪到「办完的」里，下轮不用再报
        st["sent"].pop(pid, None)
        save()

    try:
        r = http(SITE + "?pay=1&key=" + key)
    except Exception as e:
        print(f"周榜接口没通（还没上线或网络问题），这一轮不跑：{e}")
        return
    if r.get("error"):
        print("网站说：" + str(r["error"]))
    if r.get("settled"):
        print(f"周榜：{r['settled']} 这一周已结算")
    # 网站上卡在「发放中」的：本机记着已经发出（有交易哈希）的，是网站那边「已发」被别的写入盖掉了——网站把整份名单存成一个值，
    # 几乎同时写两次会丢一次（站长 2026-11-30 工单 #575：1314520.ailgns 8.95 DAI 02:03 已转出、本机记着已报，网站上却还是「发放中」）。
    # 再报一次已发就行：网站认得已记过的，不会重复记，更不会重发钱。本机没有发出记录的，才真要人工到链上核对
    for x in r.get("stuck") or []:
        if (st["sent"].get(x["id"]) or {}).get("tx"):
            continue  # 本机记着转出了、还没报成：下面「补记账」那一步会报
        s0 = st["sent"].get(x["id"]) or {}
        if s0.get("before"):
            why = f"奖金转账（{int(s0['amt']) / 1e18:.6f} AiLGNS，带这笔奖的暗号）没成或结果不确定" if s0.get("amt") else "买币时有一笔交易结果不确定，本机没转账"
            print(f"⚠️ 有一笔卡在「发放中」：{x['a']} {x['amt']} DAI（{x['id']}）——{why}；要人工到链上核对（买到的 AiLGNS 在周榜钱包里）")
            continue
        rec = st.get("ok", {}).get(x["id"])
        if rec and rec.get("tx"):
            if dry:
                print(f"（dry-run）会给卡住的 {x['id']} 补报已发：{TX}{rec['tx']}")
                continue
            try:
                http(SITE, {"action": "paid", "id": x["id"], "tx": rec["tx"], "ail": rec["ail"], "key": key})
                print(f"补记账：{x['id']} 本机记着已发 {TX}{rec['tx']}，网站上还卡在「发放中」，已重新报给网站")
            except Exception as e:
                print(f"⚠️ 补记账没成（下轮再试）：{x['id']} {e}")
            continue
        print(f"⚠️ 有一笔卡在「发放中」：{x['a']} {x['amt']} DAI（{x['id']}）——本机没有发出记录，不会自动重发，要人工到链上核对")
    # 钥匙自检（不发任何交易）：WEEKLY_KEY 对应的钱包是不是网站登记的周榜钱包，结果记进状态文件，方便核对
    try:
        k_acct = Account.from_key(os.environ["WEEKLY_KEY"]) if os.environ.get("WEEKLY_KEY") else None
        chk = "没配" if not k_acct else ("对得上" if k_acct.address.lower() == (r.get("pool") or "").lower() else "对不上")
    except Exception:
        chk = "格式不对"
    print(f"周榜钱包钥匙：{chk}")
    if st.get("key") != chk and not dry:
        st["key"] = chk
        save()
    # 上一轮发出去了、但网站没记上的：只补记账
    for pid, rec in list(st["sent"].items()):
        if rec and rec.get("tx") and not dry:
            try:
                mark_paid(pid, rec)
            except Exception as e:
                print(f"⚠️ 补记账没成（下轮再试）：{pid} {e}")
    todo = r.get("pay") or []
    pool = (r.get("pool") or "").lower()
    if not todo:
        print("周榜：现在没有要发的奖")
        return
    acct = Account.from_key(os.environ["WEEKLY_KEY"]) if os.environ.get("WEEKLY_KEY") else None
    if not acct and not dry:
        print(f"周榜：有 {len(todo)} 笔可以发，但没有 WEEKLY_KEY（周榜钱包还没配好），这一轮不发")
        return
    me = acct.address.lower() if acct else pool
    if not pool or me != pool:
        print(f"⚠️ WEEKLY_KEY 对应的钱包 {me} 和网站登记的周榜钱包 {pool or '（没填）'} 不是同一个，不发")
        return
    ail_bal = lambda: num(AIL, "0x70a08231" + pad(me))
    try:  # 动钱之前先上链核对（核对不了就这轮不发：宁可晚几分钟，不能重复发）
        # 本机记着锁过 / 发过的不用查（下面按本机记录办）。别的不管钱包的钱够不够都查（复查 2026-11-30）：按网站的账，「可以发」的奖钱包一定够发，
        # 不够多半是这笔已经发过、网站和本机都没记上——正要靠链上认出来、补记已发；不查的话，过了 5 天链上就查不到了，钱包一补钱就会再发一遍
        scan = [p for p in todo if p["id"] not in st["sent"] and p["id"] not in st.get("ok", {})]
        onchain, n0 = paid_before(scan, me)
        if n0 is not None and acct:
            NONCE[me] = n0  # 这一轮周榜钱包的交易编号从这里往后排（见 send_tx）
    except Exception as e:
        print(f"⚠️ 发奖前上链核对没成（这轮先不发，下轮再试）：{str(e)[:160]}")
        return
    for p in todo:
        pid, to, budget = p["id"], p["a"].lower(), wei(p["amt"])
        if pid in onchain:  # 链上已经发过、网站上却还是「可以发」：只补记已发，不再买币、不再转钱
            h0, a0 = onchain[pid]
            print(f"⚠️ {pid} 链上已经发过 {TX}{h0}（{a0} AiLGNS），网站上却还是「可以发」：只补记已发，不再转钱")
            if not dry:
                st.setdefault("ok", {})[pid] = {"tx": h0, "ail": a0}  # 先记在本机（和每日奖一样）：报网站没成、过了 5 天链上查不到了，也还记得发过
                save()
                try:
                    mark_paid(pid, {"tx": h0, "ail": a0})
                except Exception as e:
                    print(f"⚠️ 补记已发没成（下轮再试，也不会再转钱）：{e}")
            continue
        rec0 = st.get("ok", {}).get(pid)
        if rec0 and rec0.get("tx"):  # 本机记着发过、网站上却还是「可以发」（网站那边的「已发」被盖掉了）：只补记已发，不再转钱
            print(f"⚠️ {pid} 本机记着已经发过 {TX}{rec0['tx']}，网站上却还是「可以发」：只补记已发，不再转钱")
            if not dry:
                try:
                    mark_paid(pid, rec0)
                except Exception as e:
                    print(f"⚠️ 补记已发没成（下轮再试，也不会再转钱）：{e}")
            continue
        if pid in st["sent"] or pid in st.get("ok", {}):
            print(f"{pid} 本机记着已经锁过 / 发过，跳过（锁了没发成的等人工核对）")
            continue
        bal = int(rpc("anubis", "eth_getBalance", [me, "latest"]), 16)
        if budget < ONE or bal < budget + GAS_KEEP:
            why = "（按网站的账钱包应该够：多半是有一笔奖已经花了钱、网站上没记成已发，要人工核对）" if budget >= ONE else ""
            print(f"⚠️ 周榜钱包有 {bal / 1e18:.4f} DAI，不够拿 {p['amt']} DAI 给 {to} 买币，这笔先不发{why}")
            continue
        sells, cap = sells_under_cap(int(time.time()))
        fills, spend = plan(sells, budget)
        if spend < budget * COVER:
            print(f"OTC 上 ≤ {cap:.3f} DAI/枚 的卖单只够花 {spend / 1e18:.2f} DAI，不到 {p['amt']} DAI 的 95%，{pid} 这轮先不发")
            continue
        if dry:
            print(f"（dry-run）会用 {spend / 1e18:.2f} DAI 吃 {len(fills)} 张卖单，买约 {sum(f[1] for f in fills) * 99 / 100 / 1e18:.6f} AiLGNS 转给 {to}（{pid}）")
            continue
        lk = http(SITE, {"action": "lock", "id": pid, "key": key})
        if not lk.get("ok") or str(lk.get("a", "")).lower() != to or wei(lk.get("amt", 0)) != budget:
            print(f"{pid} 网站没给锁（{lk}），跳过")
            continue
        st["sent"][pid] = {}  # 锁上了、正要买币
        save()
        before = ail_bal()  # 只留给人工核对时参考；买到多少看每张吃单自己的回执（见 bought）
        if num(DAI, "0xdd62ed3e" + pad(me) + pad(OTC)) < budget:
            send_tx("anubis", acct, DAI, "0x095ea7b3" + pad(OTC) + f"{MAX_U:064x}", "周榜钱包授权 OTC 用 DAI")
        got, n_ok, unsure = 0, 0, False  # 买到多少枚、几张吃单成交了、有没有成交了却读不到回执的
        for oid, amount, pay, px in fills:
            try:
                h = send_tx("anubis", acct, OTC, "0x6fe4a448" + f"{oid:064x}" + f"{amount:064x}" + f"{pay:064x}", f"周榜买入 AiLGNS #{oid}")  # fill(id, amount, pay)
                print(f"吃单 #{oid}：花 {pay / 1e18:.2f} DAI（{px:.3f} DAI/枚） {TX}{h}")
            except Exception as e:  # 被人抢先吃了等情况：跳过这张
                print(f"吃单 #{oid} 失败，跳过：{str(e)[:120]}")
                continue
            n_ok += 1
            g = bought(h, me)
            if g is None:
                unsure = True
                print(f"⚠️ 吃单 #{oid} 成交了，但一直读不到它的回执，买到多少说不准")
                break
            got += g
        if NONCE.get(me, 0) is None or unsure or (n_ok and got <= 0):  # 有吃单结果不确定（等不到回执 / 节点报错 / 成交了却看不到买到的币）：买到多少说不准
            st["sent"][pid] = {"before": str(before), "a": to, "at": int(time.time())}  # 锁着：不解锁、不转账，等人工核对
            save()
            print(f"⚠️ {pid} 买币时有一笔交易结果不确定，买到多少说不准：这笔先锁着（不解锁、不转账），这一轮周榜不再往下发。等交易上链后要人工核对（买到的 AiLGNS 在周榜钱包里）")
            return
        if got <= 0:  # 一张都没成交（卖单都被别人抢先吃了）
            st["sent"].pop(pid, None)  # 一枚都没买到：钱没动，解锁，下轮再来
            save()
            try:
                http(SITE, {"action": "unlock", "id": pid, "key": key})
            except Exception as e:
                print(f"⚠️ 解锁没成：{e}")
            print(f"{pid} 这轮一枚都没买到（卖单被抢了），已解锁，下轮再发")
            continue
        amt = (got // 10**12 - 1) * 10**12 + tag(pid) if got > 2 * 10**12 else got  # 带这笔奖的暗号（见 tag）：比买到的少不到 0.000002 枚，零头留在周榜钱包
        try:
            h = send_tx("anubis", acct, AIL, "0xa9059cbb" + pad(to) + f"{amt:064x}", "周榜奖金")
        except Exception as e:  # 没发成 / 结果不确定：锁着、不解锁，这一轮不再往下发，人工到链上核对（转出去的带这笔奖的暗号，一查就知道）
            st["sent"][pid] = {"before": str(before), "a": to, "at": int(time.time()), "amt": str(amt)}
            save()
            print(f"⚠️ {pid} 奖金转账没成或结果不确定：这笔先锁着，这一轮周榜不再往下发，要人工到链上核对：{str(e)[:160]}")
            return
        rec = {"tx": h, "ail": round(amt / 1e18, 6)}
        st["sent"][pid] = rec
        save()  # 币一转出去马上存，后面出错也不会忘
        print(f"周榜奖金：{rec['ail']} AiLGNS（{p['amt']} DAI 买的）→ {to} {TX}{h}")
        try:
            mark_paid(pid, rec)
        except Exception as e:
            print(f"⚠️ 网站记账没成（下轮补记，不会重发）：{e}")


if __name__ == "__main__":
    main()
