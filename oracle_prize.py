"""🔮 AiLGNS 每日预言家：域名收入的 70% 留作奖金（进奖池钱包买 AiLGNS），30% 退回收款钱包；奖金只以 AiLGNS 发放。2026-11-14 起客户用 LGNS 付的域名费不算进奖池（站长手动加）。2026-11-07 之前的欠款一笔勾销。

钱怎么走（不改任何合约，奖池钱包和 keeper 都只以普通用户身份操作）：
  域名注册 / 续费的钱直接进回购分账合约 BUYBACK（0x99f4）。
  ① 每次运行先读域名合约的 Paid 事件，累计「应留奖金」= 域名收入（costDai）× 70%（站长自己付的不算）。
  ② BUYBACK 里有 DAI / AiLGNS 时，用合约自带的 refund() 退回收款钱包 SOURCE；「应留奖金」那部分立刻用
     SOURCE 给触发钱包的授权额度 transferFrom 到【奖池钱包 POOL】；其余照常回购分账。
  ③ 奖池钱包里闲置 DAI 满 100，就在本站 OTC 挂一张买单（买一上面一点点，≤ 卖一、≤ DEX × 1.02）等人来卖；发奖急用币时才撤单吃卖单（限价 ≤ DEX × 1.5）。
  ④ 读 ailgns.dev/api/oracle?pay=1 的待发奖金，按网站算好的 AiLGNS 数量从奖池钱包直接 transfer 给中奖人；
     奖池 AiLGNS 不够就先买，还不够就这轮不发、下轮再试（永远不发 DAI）。
必须在 otc_buyback.py 之前运行（工作流里排在它前面）。
需要：OTC_KEEPER_KEY（触发钱包）、POOL_KEY（奖池钱包 0xd69f…dba4）、BACKUP_KEY（读写网站发奖记录）。
    python oracle_prize.py --dry-run   # 只算，不发交易
"""
import argparse
import calendar
import hashlib
import json
import os
import time
import urllib.request

from eth_account import Account
from eth_utils import keccak

from chains import rpc, send_tx as _send_tx
from otc_buyback import orders as read_orders
from notify_mail import send as send_mail
from fast_oracle import FAST_START, V2_START, PAIR_BLOCKS, FLOW_START, JP_GATE, ticket_regs, fast_paid_in, claim_paid_in

BUYBACK = "0x99f47ca8e7ed873e01a337aefc5b75f5328d2da3"
SOURCE = "0xedb9c6900a11d2dd37da6b59f3604c35a39db1e6"
DAI = "0x83fd06f0846d9d90b3016bf670efe2e0b11cde14"
AIL = "0x256edb652db43e721ec6a12b6b51b6967d3bb8cb"
LGNS = "0x4d1d808a081fdac440703b3765fc61f8028c06b8"  # 9 位小数；客户用 LGNS 付的域名费会停在回购合约里
AIL_PAIR = "0x0a1cce65d995c6c5100e6f5ba3c388ef34cecaf0"  # token0 = AiLGNS，token1 = DAI
NAMES = ["0xbc408e9d7350967e7247c917a086cb4ece0ed988", "0x93af23fe74e5180f54f0996fa6bb6c157775f7f3"]
PAID = "0x26c4308021cef5cdbc618fee8b61faf9de6b8f7e4e49fac43869dc1a26756408"  # Paid(payer, token, amount, costDai)
REG = "0xa15b66031269f1c32be8db1e4353108dc76c84574a7c6697527e431ad921462a"  # NameRegistered：data 里有 label（和 Paid 同一笔交易）
# ⚡ 极速预言家资金池（站长 2026-11-12 定稿）：上线区块（fast_oracle.FAST_START）之后【新注册的纯数字 .ailgns 域名】的收入，
#   10% 留运营收入、90% 进这个专用钱包，和每日奖池分开；其它域名收入（含纯数字域名的续费）照旧 70/30。
#   FAST_START 没填 = 还没上线，全部照旧。哪些算「纯数字新注册」用 fast_oracle.numeric_regs 判断，和发票是同一个函数。
FAST_POOL = "0x8610bf581b1c10cb7d372f93b8cdcde382a7c1d1"
FAST_BPS = 9000
OWN = {SOURCE, "0x89dd06754bb239b6c4c92bc47c8fa72889084e27"}  # 站长自己付的不算收入
START = 18161697  # 域名合约（第 3 版）部署区块
START_TS = 1793721600  # 2026-11-04 00:00 北京时间：从这一刻起的域名收入留 20% 奖金（11 月 4 日的 20% = 开局奖池，第一期 11 月 6 日开奖）
SHARE_BPS = 7000  # 70%（站长 2026-11-07 定稿：OTC 1% 和域名 30% 进收款钱包，域名 70% 进奖池买 AiLGNS；2026-11-07 之前的欠款一笔勾销，见 owed_cleared）
SITE = "https://ailgnsotc.com/api/oracle"  # 机器人直连源站 ailgnsotc.com（同一个 Cloudflare Pages 项目）。不走 ailgns.dev：它前面的香港转发会把 GET 接口缓存住，超过 60 秒还给旧结果（2026-11-30：成交通知停了 3 小时，发奖名单总是晚一轮）
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "oracle_prize.json")
BUY_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "buyback.json")
TX = "https://anubisscan.io/tx/"
POOL_ADDR = "0xd69fd045e23c8a45c6b3f6b9a4ef66592d51dba4"  # 奖池钱包（只放奖池的钱，私钥在 GitHub Secret POOL_KEY）
OTC = "0x4e730be6d46be71223ded5a32dc45799f6d4bc15"  # AiLGNS/DAI OTC 合约
BOOK = "https://ailgnsotc.com/api/book?m=ailgns&fresh=1"
REFUND_MIN = 10 * 10**18  # 回购合约里攒到 10 DAI 才退一次，省 Gas
LGNS_REFUND_MIN = 100 * 10**9  # LGNS 攒到 100 个才退一次
BUY_MIN = 100 * 10**18  # 奖池 DAI 满 100 就去 OTC 买 AiLGNS
TAKE_FROM_SOURCE = False  # 站长 2026-11-15：「不要再自动扣我的钱了」。False = 机器人不再从谷歌社交账号钱包转任何钱去每日奖池 / 极速资金池，奖池由站长自己手动转。想恢复改回 True 前要先把 fast_owed / to_pool_* 的旧账清零，不然会一口气把欠的全拿走
# 💧 站长 2026-11-20：「极速预言的奖池只减少，不增加吗？能不能把 5% 给我，其它的自动累计到奖池，这样就不用我频繁的手动转账了」→「恢复自动转」。
#   只恢复极速奖池这一条：FLOW2_START 这个区块起买的极速票，票款的 95% 自动从谷歌社交账号钱包转进极速奖池，5% 留在钱包
#   （猜中一张发 9.5、十个数字中一个 → 平均每收 1 块票款发出去 0.95，所以 95% 进池奖池长期能自己转起来）。
#   只算这个区块之后的票款和这之后转进奖池的钱（站长自己手动转的也算「已转」）；之前留在钱包里的票款、老账本上的 fast_owed 一概不追。
#   每日预言家奖池不变：TAKE_FROM_SOURCE 仍是 False，站长手动转。想停这一条：把 TAKE_FAST 改成 False。
TAKE_FAST = True
FLOW2_START = 19590901  # 2026-11-20 约 12:56 北京时间（站长点「恢复自动转」之后）
FAST_BPS2 = 9500
# 🏆 站长 2026-11-22 晚：「神算子批量销毁的域名奖池进入每日大奖，不进入极速预言」。
#   中了神算子大奖的钱包在领奖期里注册的名字（fast_oracle.claim_skip 认的那些，JP_GATE 开闸后才有）不算极速票，
#   注册费的 95%（原来进极速奖池的那一份）改成自动转进每日大奖奖池钱包，5% 照旧留在收款钱包。用 LGNS 付的照旧不算（站长手动加）。
#   应转 = 开闸后这类注册费 × 95%；已转 = 开闸后链上「收款钱包 → 每日奖池」并且不是站长自己发的那些转账（站长手动往奖池里加的钱不算进来，不会顶掉这一份）。
#   这是单独的一条：TAKE_FROM_SOURCE 仍是 False（普通域名费的 70% 还是不自动转）。想停这一条：把 TAKE_JP 改成 False。
TAKE_JP = True
JP_BPS = 9500
# 🌐 站长 2026-12-03：「按 30% 恢复」。每日奖池几乎不涨：自动进池的只剩每日入口 / 神算子领奖那点注册费（11 天约 204 DAI），每晚前三却要发 60。
#   REG_GATE 这个区块起，【域名页普通注册 / 续费里用 DAI 付的】域名费（不是极速票、不是每日入口或神算子领奖的注册），
#   30% 自动从收款钱包转进每日奖池钱包，70% 留在收款钱包。用 AiLGNS / LGNS 付的不算（不拿站长的 DAI 去垫别的币）。
#   这之前留在钱包里的（not_moved_*）一概不追。
#   和上面神算子那条进的是同一个钱包，所以合成一本账、一起转：该转 = jp_income × 95% + reg_income × 30% − 开闸后链上已转（jp_moved）。
#   TAKE_FROM_SOURCE 仍是 False（老的 70% 那条没恢复）；给站长看的「按老规矩还该转多少」里，这部分只再记 40%（70% − 已自动转的 30%）。
#   想停这一条：把 TAKE_REG 改成 False（之后的注册费不再记进 reg_income；已经记下的照旧算在「该转」里，不会倒扣神算子那条）。
TAKE_REG = True
REG_GATE = 20702331  # 2026-12-03 16:18 BJ
REG_BPS = 3000
GAS_KEEP = 2 * 10**18  # 站长 2026-11-13：从谷歌社交账号钱包转 DAI 时给它留 2 DAI 当 Gas（DAI 就是 Anubis 的 Gas 币）。之前欠款没补齐时会把它拿到 0，站长自己发不出交易
BUY_CAP = 1.5  # 买入限价：单价不高于 DEX 现价 × 1.5（和网站预言机封顶一致）
# 🪧 站长 2026-11-07 定：奖池换币不再吃卖单，改成在 OTC 挂买单（挂在买一上面一点点），等人来卖：不付 1% 手续费、不吃别人的价，盘口还多一层真实买方深度。
#    只挂一张，奖池所有闲置 DAI 都挂上（留 2 DAI 当 Gas）；价格偏离目标 1% 以上或 1 天内到期就撤了重挂；发奖急需币时先撤单再吃单。
BID_TTL = 7 * 86400
BID_DRIFT = 0.01
BID_MIN = BUY_MIN  # 挂单起步 100 DAI
MAX_U = (1 << 256) - 1


def sel(sig):
    return "0x" + keccak(text=sig).hex()[:8]


def pad(a):
    return a.lower().replace("0x", "").rjust(64, "0")


def num(to, data):
    return int(rpc("anubis", "eth_call", [{"to": to, "data": data}, "latest"]), 16)


XFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"  # ERC20 Transfer
LOOKBACK = 5 * 86400  # 发奖前上链核对最多往回查 5 天（约 42 万个块、80 多次查询，1 分钟左右），免得名单里有很早的奖时一轮跑太久被掐掉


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
    """每笔奖专属的「暗号」：转账数量在小数点后第 7 位以后的零头（1 ~ 999999999999 wei，不到 0.000001 枚，约 0.001 DAI）。
    链上看到这个零头就知道是哪一笔奖发的，不会和同一个人别的日子、同样数量的奖认错（站长 2026-11-30）"""
    return int(hashlib.sha256(str(pid).encode()).hexdigest(), 16) % (10**12 - 1) + 1


def amount_of(p, px_otc):
    ail = float(p.get("ail") or 0) or p["amt"] / px_otc
    return int(round(ail * 10**6)) * 10**12 + tag(p["id"])


def paid_before(items, pool_addr):
    """🛡 防重复发（站长 2026-11-30）：发奖前先上链看，奖金钱包是不是已经给这个人转过这笔奖。
    返回 ({奖项编号: 已转的交易哈希}, 截至查到的那个块奖金钱包上链的交易笔数——这一轮发奖的交易编号从它往后排，见 send_tx)。
    网站把整份中奖名单存成一个值，几乎同时的另一次写入会把「已发」盖掉，这笔又变回「可以发」，下一轮就会再发一次
    （11-25 0x45f0056c…、11-30 qyzjxdyh131419.ailgns 各多发过一笔，都是 5～7 分钟后的下一轮）。本机的已发记录也靠不住：
    状态文件要等整个任务跑完才提交，下一轮（5 分钟后）可能还没看到。所以只信链上：
    ① 新发的每笔都带这笔奖的暗号（tag），零头对上就是这笔，不会认错；
    ② 以前发的没有暗号（零头是 0）：只在这一期开奖以后（这天北京 20 点起）找同一个收款人、同样数量的，算这笔发过。
    一笔转账只认一笔奖。查的范围：名单里最早那一期的北京 20 点起到现在，最多往回 5 天（LOOKBACK；更早的发奖记录看本机的 st["paid"]）。
    这两种情况直接报错、这轮不发（复查 2026-11-30）：
    · 奖金钱包还有已发出、没上链的交易——11-30 那次就是：节点落后，等了 3 分钟没等到回执就退出了，其实那笔已经上链，下一轮又发了一遍
      （「已发出」只看得到应答的那台节点自己的交易池，几台节点的池不一定互通，是尽力而为；真正兜底的是交易编号，见 send_tx）；
    · 节点落后两分钟以上（可能还看不到刚发的那笔）。最新区块在这里现取：这一轮前面的步骤可能已经跑了几分钟"""
    want = {}
    for p in items:
        ail = float(p.get("ail") or 0)
        t_rev = calendar.timegm(time.strptime(p["day"], "%Y-%m-%d")) + 12 * 3600  # 这一期开奖之前（北京 20 点；开奖在 21～22 点）
        want.setdefault(p["a"].lower(), []).append({"id": p["id"], "tag": tag(p["id"]), "old": int(round(ail * 10**6)) * 10**12 if ail > 0 else None, "t": t_rev})
    if not want:
        return {}, None
    latest = int(rpc("anubis", "eth_blockNumber", []), 16)
    ts = lambda b: int(rpc("anubis", "eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
    t_now, back = ts(latest), min(200000, latest - 1)
    if time.time() - t_now > 120:  # 节点落后（最新的块是两分钟以前的）：可能还看不到刚发出去的那笔，这轮不发
        raise RuntimeError(f"节点落后 {int(time.time() - t_now)} 秒")
    # 截至「下面要查到的这个块」上链了几笔（不用 latest：几次查询可能落到不同的节点上，要和查的范围对得上）；发出去的（含还在排队的）一共几笔
    n_on = int(rpc("anubis", "eth_getTransactionCount", [pool_addr, hex(latest)]), 16)
    n_out = int(rpc("anubis", "eth_getTransactionCount", [pool_addr, "pending"]), 16)
    if n_out != n_on:
        raise RuntimeError(f"奖金钱包还有交易已发出、没上链（发出 {n_out} 笔，截至块 {latest} 上链 {n_on} 笔），等它上链再核对")
    rate = back / max(1, t_now - ts(latest - back))  # 每秒几个块（按最近一段算）
    blk = lambda t: latest - int((t_now - t) * rate)  # 某个时刻大约是哪个块
    for L in want.values():
        for w in L:
            w["b"] = blk(w["t"]) + 600  # 老转账按数量认时只认开奖以后的（多留 10 分钟余量，宁可不认也不认错）
    x = max(0, latest - int(LOOKBACK * rate), blk(min(w["t"] for L in want.values() for w in L)) - 5000)
    found, tos = {}, ["0x" + pad(a) for a in want]
    while x <= latest:
        y = min(latest, x + 4999)
        for l in rpc("anubis", "eth_getLogs", [{"address": AIL, "fromBlock": hex(x), "toBlock": hex(y), "topics": [XFER, "0x" + pad(pool_addr), tos]}]):
            to, v, b = ("0x" + l["topics"][2][-40:]).lower(), int(l["data"], 16), int(l["blockNumber"], 16)
            ws = [w for w in want.get(to, []) if w["id"] not in found]
            hit = next((w for w in ws if v % 10**12 == w["tag"]), None)  # ① 暗号对上
            if not hit and v % 10**12 == 0:  # ② 没暗号的老转账：同样数量、开奖以后
                hit = next((w for w in ws if w["old"] == v and b >= w["b"]), None)
            if hit:
                found[hit["id"]] = l["transactionHash"]
        x = y + 1
    return found, n_on


def http(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers={"content-type": "application/json", "user-agent": "ailgns-keeper"})
    return json.load(urllib.request.urlopen(req, timeout=30))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    dry = ap.parse_args().dry_run
    NONCE.clear()  # 交易编号每一轮重新从链上核对（见 send_tx）
    st = json.load(open(STATE)) if os.path.exists(STATE) else {"scanned_to": START - 1, "income": "0", "owed": "0", "held": "0", "held_ail": "0", "paid": []}
    latest = int(rpc("anubis", "eth_blockNumber", []), 16)
    if not st.get("start_ok") and int(rpc("anubis", "eth_getBlockByNumber", [hex(latest), False])["timestamp"], 16) < START_TS:
        st["scanned_to"] = latest  # 还没到开始时间：之前的收入都不算，直接跳过

    # ⚡ 极速资金池的账以链上为准（站长 2026-11-14 发现账本多记了约 480 DAI 欠款）：
    #   原来「转了多少」是程序自己记的。转账发出去以后，程序要是在存账本之前出错 / 超时，下一轮就不知道已经转过，会再转一次；
    #   同样原因「扫到哪个区块」没存上，同一批域名费会被算两遍。现在两个数都从链上日志里数：
    #   应转 = 上线后新注册的纯数字域名费 × 90%；已转 = 链上 DAI 从收款钱包转进极速资金池的合计；欠 = 应转 − 已转。
    #   账本没存上也不要紧，下一轮从同一个区块重新数，数出来是一样的。
    TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

    def fast_moved_in(a, b):  # 这段区块里，收款钱包 → 极速资金池转了多少 DAI（链上日志）
        tot = 0
        for x in range(a, b + 1, 5000):
            y = min(b, x + 4999)
            for l in rpc("anubis", "eth_getLogs", [{"address": DAI, "fromBlock": hex(x), "toBlock": hex(y), "topics": [TRANSFER, "0x" + pad(SOURCE), "0x" + pad(FAST_POOL)]}]):
                tot += int(l["data"], 16)
        return tot

    if FAST_START and st.get("fast_chain") != 2 and st["scanned_to"] >= FAST_START:  # 一次性：从上线那块到上次扫到的地方，按链上重数一遍
        real = 0
        for x in range(FAST_START, st["scanned_to"] + 1, 5000):
            y = min(st["scanned_to"], x + 4999)
            ls = rpc("anubis", "eth_getLogs", [{"address": NAMES[0], "fromBlock": hex(x), "toBlock": hex(y), "topics": [[PAID, REG]]}])
            real += sum(r[3] for r in ticket_regs(ls) if r[7] >= FAST_START)  # 2026-11-14：代注册机器人付款的不算票（fast_chain = 2 表示按这个口径重数过）
        moved = fast_moved_in(FAST_START, st["scanned_to"])
        print(f"极速资金池对账（按链上重数）：票款 {real / 1e18:.2f} DAI（账本原来记 {int(st.get('fast_income', '0')) / 1e18:.2f}），已转 {moved / 1e18:.2f} DAI，"
              f"实际还欠 {max(0, real * FAST_BPS // 10000 - moved) / 1e18:.2f}（账本原来记 {int(st.get('fast_owed', '0')) / 1e18:.2f}）")
        st["fast_income"], st["fast_moved"], st["fast_chain"] = str(real), str(moved), 2

    # ① 新的域名收入 → 应留奖金
    new_cost = 0
    fast_moved_new = 0  # 这一轮新扫到的「收款钱包 → 极速资金池」转账（链上）
    fast_cost = 0  # 极速预言家的票款（上线后新注册的纯数字 .ailgns 域名），单独算
    flow_cost = 0  # 其中 FLOW_START 区块之后的票款：这部分每一笔都要转 90% 进极速奖池（站长 2026-11-14「让奖池跟着涨」）
    flow_moved_new = 0  # FLOW_START 之后「收款钱包 → 极速奖池」的转账（链上）
    flow2_cost = 0  # FLOW2_START（2026-11-20 恢复自动转）之后的票款：95% 进极速奖池
    jp_cost = 0  # 神算子领奖用的注册费（JP_GATE 之后）：95% 进每日大奖奖池
    reg_cost = 0  # 普通域名费里用 DAI 付的（REG_GATE 之后）：30% 进每日奖池
    lgns_cost = 0  # 用 LGNS 付的域名费（按 DAI 标价）：只统计，不留奖金
    # 极速新规则（V2_START 生效后）：一个注册算不算票，要看同一个钱包后面 600 个区块里有没有再注册一个。
    # 所以域名收入的账晚 600 个区块（约 10 分钟）再记，等能看清了再分「进极速池」还是「进每日奖池」。
    scan_to = latest - PAIR_BLOCKS - 1 if (V2_START and latest >= V2_START) else latest
    # 一次最多扫几个区块：节点一次只给查 5000 个区块的日志。新规则下每段还要前面多看 1200、后面多看 600，所以一段只扫 3000（3000 + 1800 < 5000）。
    # （2026-11-14 发现：原来固定 5000，机器人要是停了 50 分钟以上，补扫时这一步会一直报错卡住）
    step = 3000 if (V2_START and latest >= V2_START) else 5000
    for b in range(st["scanned_to"] + 1, scan_to + 1, step):
        end = min(scan_to, b + step - 1)
        for c in NAMES:
            fast_on = bool(FAST_START) and c == NAMES[0] and end >= FAST_START
            ls = rpc("anubis", "eth_getLogs", [{"address": c, "fromBlock": hex(b), "toBlock": hex(end), "topics": [[PAID, REG]] if fast_on else [PAID]}])
            if fast_on and V2_START and end >= V2_START:  # 前面多看 1200 块、后面多看 600 块，才分得清哪些是一批
                wide = rpc("anubis", "eth_getLogs", [{"address": c, "fromBlock": hex(max(FAST_START, b - 2 * PAIR_BLOCKS)), "toBlock": hex(min(latest, end + PAIR_BLOCKS)), "topics": [[PAID, REG]]}])
                fast_paid = fast_paid_in(wide, b, end)
                jp_paid = claim_paid_in(wide, b, end) if JP_GATE and end >= JP_GATE else set()  # 神算子领奖用的注册
            else:
                fast_paid = fast_paid_in(ls, b, end) if fast_on else set()  # (交易, Paid 日志序号)
                jp_paid = set()
            for l in ls:
                if l["topics"][0] != PAID:
                    continue
                if "0x" + l["topics"][1][26:] in OWN:
                    continue
                if not st.get("start_ok"):  # 开始时间前的收入不算
                    bt = int(rpc("anubis", "eth_getBlockByNumber", [l["blockNumber"], False])["timestamp"], 16)
                    if bt < START_TS:
                        continue
                cost = int(l["data"][2 + 64:2 + 128], 16)
                if (l["transactionHash"], int(l["logIndex"], 16)) in fast_paid:
                    fast_cost += cost  # 极速预言家的票：不管用什么币付都要兑付，照旧 90% 进极速池
                    if int(l["blockNumber"], 16) >= FLOW_START:
                        flow_cost += cost
                    if int(l["blockNumber"], 16) >= FLOW2_START:
                        flow2_cost += cost
                elif "0x" + l["topics"][2][26:] == LGNS:
                    lgns_cost += cost  # 站长 2026-11-14：客户用 LGNS 付的域名费不算进每日奖池（LGNS 整笔退回收款钱包，站长手动往奖池里加）
                elif (l["transactionHash"], int(l["logIndex"], 16)) in jp_paid:
                    jp_cost += cost  # 神算子领奖用的注册费：95% 进每日大奖奖池（不再算进下面「应留 70%」那本账）
                else:
                    new_cost += cost
                    if TAKE_REG and REG_GATE and int(l["blockNumber"], 16) >= REG_GATE and "0x" + l["topics"][2][26:] == DAI:
                        reg_cost += cost  # 普通注册 / 续费、用 DAI 付的：30% 自动进每日奖池（见 REG_GATE）
        if FAST_START and st.get("fast_chain") and end >= FAST_START:
            fast_moved_new += fast_moved_in(max(b, FAST_START), end)
        st["scanned_to"] = end
        if not st.get("start_ok") and int(rpc("anubis", "eth_getBlockByNumber", [hex(end), False])["timestamp"], 16) >= START_TS:
            st["start_ok"] = True
    st["income"] = str(int(st["income"]) + new_cost)
    st["fast_income"] = str(int(st.get("fast_income", "0")) + fast_cost)
    st["flow_income"] = str(int(st.get("flow_income", "0")) + flow_cost)
    st["flow2_income"] = str(int(st.get("flow2_income", "0")) + flow2_cost)
    # 「已转多少」每一轮都数到最新区块，不跟着上面晚 600 块的扫描走。
    # （2026-11-14 上线当天的错：它原来跟着晚 600 块，机器人刚转的那笔接下来 10 分钟里数不到，下一轮又照「应转 − 已转」重转了一遍。）
    if latest >= FLOW_START:
        mv_from = max(FLOW_START, int(st.get("flow_moved_to", FLOW_START - 1)) + 1)
        if "flow_moved_to" not in st:
            st["flow_moved"] = "0"  # 第一次用新数法：从开闸区块重数一遍，免得和老数法的数叠在一起
        if mv_from <= latest:
            flow_moved_new = fast_moved_in(mv_from, latest)
            st["flow_moved"] = str(int(st.get("flow_moved", "0")) + flow_moved_new)
            st["flow_moved_to"] = latest
    # 💧 2026-11-20 恢复自动转（只极速奖池，95%）：应转 = FLOW2_START 之后的票款 × 95%；已转 = 这之后链上「收款钱包 → 极速奖池」的 DAI（数到最新区块）；
    #    该转 = 应转 − 已转。票款的账晚 600 个区块才记（要等看清是不是一批），所以扫描还没过 FLOW2_START 之前一分钱都不转。
    fast2_owe = 0
    if latest >= FLOW2_START:
        mv2_from = max(FLOW2_START, int(st.get("flow2_moved_to", FLOW2_START - 1)) + 1)
        if mv2_from <= latest:
            st["flow2_moved"] = str(int(st.get("flow2_moved", "0")) + fast_moved_in(mv2_from, latest))
            st["flow2_moved_to"] = latest
        if st["scanned_to"] >= FLOW2_START:
            fast2_owe = max(0, int(st.get("flow2_income", "0")) * FAST_BPS2 // 10000 - int(st.get("flow2_moved", "0")))
        if flow2_cost or fast2_owe:
            print(f"极速奖池（恢复自动转 95%）：恢复后票款累计 {int(st.get('flow2_income', '0')) / 1e18:.2f} DAI，应转 {int(st.get('flow2_income', '0')) * FAST_BPS2 / 10000 / 1e18:.2f}，已转 {int(st.get('flow2_moved', '0')) / 1e18:.2f}，这一轮该转 {fast2_owe / 1e18:.2f}")
    st["fast2_owed"] = str(fast2_owe)
    # 🏆 神算子领奖注册费的 95% → 每日大奖奖池。数法和上面极速那条一样：「已转」每一轮数到最新区块，免得刚转的那笔下一轮又转一遍。
    st["jp_income"] = str(int(st.get("jp_income", "0")) + jp_cost)
    st["reg_income"] = str(int(st.get("reg_income", "0")) + reg_cost)
    jp_owe = 0
    if JP_GATE and latest >= JP_GATE:
        mj_from = max(JP_GATE, int(st.get("jp_moved_to", JP_GATE - 1)) + 1)
        if mj_from <= latest:
            got = 0
            for x in range(mj_from, latest + 1, 5000):
                for l in rpc("anubis", "eth_getLogs", [{"address": DAI, "fromBlock": hex(x), "toBlock": hex(min(latest, x + 4999)), "topics": [TRANSFER, "0x" + pad(SOURCE), "0x" + pad(POOL_ADDR)]}]):
                    tx = rpc("anubis", "eth_getTransactionByHash", [l["transactionHash"]])
                    if not tx:
                        raise RuntimeError("读不到转账交易，这一轮先不动钱")  # 少数一笔「已转」就会多转一笔，宁可停
                    if tx["from"].lower() != SOURCE:  # 站长自己从钱包发的（手动加奖池）不算
                        got += int(l["data"], 16)
            st["jp_moved"] = str(int(st.get("jp_moved", "0")) + got)
            st["jp_moved_to"] = latest
        if st["scanned_to"] >= JP_GATE:
            jp_should = int(st["jp_income"]) * JP_BPS // 10000 + int(st["reg_income"]) * REG_BPS // 10000
            jp_owe = max(0, jp_should - int(st.get("jp_moved", "0")))
        if jp_cost or reg_cost or jp_owe:
            print(f"每日奖池自动进账：神算子领奖 / 每日入口注册费累计 {int(st['jp_income']) / 1e18:.2f} DAI × 95% + 普通注册费（DAI 付）累计 {int(st['reg_income']) / 1e18:.2f} DAI × 30% = 应转 {(int(st['jp_income']) * JP_BPS // 10000 + int(st['reg_income']) * REG_BPS // 10000) / 1e18:.2f}，已转 {int(st.get('jp_moved', '0')) / 1e18:.2f}，这一轮该转 {jp_owe / 1e18:.2f}")
    st["jp_owed"] = str(jp_owe)
    if st.get("fast_chain") and st["scanned_to"] >= FLOW_START:
        # 💰 FLOW_START 之后：每一笔票款都转 90%，只看这之后的票款和这之后已转的；之前多转进奖池的钱不再抵账，留在池里当储备
        st["fast_moved"] = str(int(st.get("fast_moved", "0")) + fast_moved_new)
        st["fast_owed"] = str(max(0, int(st["flow_income"]) * FAST_BPS // 10000 - int(st["flow_moved"])))
        if flow_cost or flow_moved_new:
            print(f"极速奖池（跟着买票涨）：开闸后票款累计 {int(st['flow_income']) / 1e18:.2f} DAI，应转 {int(st['flow_income']) * FAST_BPS / 10000 / 1e18:.2f}，已转 {int(st['flow_moved']) / 1e18:.2f}，还欠 {int(st['fast_owed']) / 1e18:.2f}")
    elif st.get("fast_chain"):  # 欠极速资金池的 = 应转（票款 × 90%）− 链上已转
        st["fast_moved"] = str(int(st.get("fast_moved", "0")) + fast_moved_new)
        st["fast_owed"] = str(max(0, int(st["fast_income"]) * FAST_BPS // 10000 - int(st["fast_moved"])))
    else:
        st["fast_owed"] = str(int(st.get("fast_owed", "0")) + fast_cost * FAST_BPS // 10000)
    if fast_cost:
        print(f"极速预言家票款 {fast_cost / 1e18:.2f} DAI → 90% 应转极速资金池 {fast_cost * FAST_BPS / 10000 / 1e18:.2f}")
    owed = int(st["owed"]) + new_cost * SHARE_BPS // 10000 - reg_cost * REG_BPS // 10000  # reg_cost 那部分的 30% 已经走自动转了
    if not st.get("owed_cleared"):  # 站长 2026-11-07：之前欠奖池的一笔勾销，只留从现在起每笔域名收入的 70%
        owed = new_cost * SHARE_BPS // 10000
        st["to_pool_dai"] = st["to_pool_ail"] = "0"
        st["owed_cleared"] = True
    if not st.get("lgns_out"):  # 站长 2026-11-14：LGNS 付的不算进奖池。之前因为 LGNS 域名费记下的欠款一笔勾销，不再从收款钱包的 DAI 里补
        print(f"LGNS 付的域名费不再计入奖池：之前记的欠款 {int(st['owed']) / 1e18:.2f} DAI 勾销，从这一轮起只算 DAI / AiLGNS 付的")
        owed = new_cost * SHARE_BPS // 10000
        st["lgns_out"] = True
    st["lgns_income"] = str(int(st.get("lgns_income", "0")) + lgns_cost)
    held, held_ail = int(st["held"]), int(st.get("held_ail", "0"))
    w = rpc("anubis", "eth_call", [{"to": AIL_PAIR, "data": "0x0902f1ac"}, "latest"])[2:]
    r_ail, r_dai = int(w[:64], 16), int(w[64:128], 16)  # AiLGNS 现价 = r_dai / r_ail
    if lgns_cost:
        print(f"用 LGNS 付的域名费 {lgns_cost / 1e18:.2f} DAI 等值：不计入奖池")
    print(f"新域名收入 {new_cost / 1e18:.2f} DAI；应留奖金 {owed / 1e18:.2f}，已留 {held / 1e18:.2f} DAI + {held_ail / 1e18:.6f} AiLGNS")

    def save():
        st["owed"], st["held"], st["held_ail"] = str(owed), str(held), str(held_ail)
        with open(STATE, "w") as f:
            json.dump(st, f)

    if not dry:
        save()  # 先把「扫到哪、收入多少、欠多少」存下来，再动钱
    keeper = Account.from_key(os.environ["OTC_KEEPER_KEY"]) if os.environ.get("OTC_KEEPER_KEY") else None
    pool = Account.from_key(os.environ["POOL_KEY"]) if os.environ.get("POOL_KEY") else None
    pool_addr = pool.address.lower() if pool else POOL_ADDR
    bal = lambda tok, who: num(tok, "0x70a08231" + pad(who))
    now_ts = int(time.time())

    # 欠奖池但还没转过去的（授权不够等原因），每次先补转
    def move_to_pool(tok, amount, why):
        key = "to_pool_dai" if tok == DAI else "to_pool_ail"
        if amount <= 0 or not keeper or dry:
            return
        if not TAKE_FROM_SOURCE:  # 不从站长钱包拿钱：只记个数给站长看，不算欠款
            nk = "not_moved_dai" if tok == DAI else "not_moved_ail"
            st[nk] = str(int(st.get(nk, "0")) + amount)
            save()
            print(f"{why}：{amount / 1e18:.6f} {'DAI' if tok == DAI else 'AiLGNS'} 没转（站长关了自动转奖池），留在收款钱包")
            return
        allow = num(tok, "0xdd62ed3e" + pad(SOURCE) + pad(keeper.address))
        have = max(0, bal(tok, SOURCE) - (GAS_KEEP if tok == DAI else 0))  # DAI 留 2 个当 Gas，不够的记账下次再转
        n = min(amount, allow, have)
        if n <= 0:
            st[key] = str(int(st.get(key, "0")) + amount)
            print(f"⚠️ 欠奖池 {amount / 1e18:.6f} {'DAI' if tok == DAI else 'AiLGNS'} 没转成（授权 {allow / 1e18:.4f}，留 Gas 后能转 {have / 1e18:.4f}），记账下次再转")
            return
        h = send_tx("anubis", keeper, tok, "0x23b872dd" + pad(SOURCE) + pad(pool_addr) + f"{n:064x}", "奖金转入奖池钱包")
        st[key] = str(int(st.get(key, "0")) + amount - n)
        save()  # 钱一转出去马上存账本，后面的步骤出错也不会忘了这笔
        print(f"{why}：{n / 1e18:.6f} {'DAI' if tok == DAI else 'AiLGNS'} 转入奖池钱包 {TX}{h}")
    # ⚡ 欠极速资金池的 DAI：从谷歌社交账号钱包用周转授权转到 FAST_POOL（专用钱包，和每日奖池分开）
    fast_owe = int(st.get("fast_owed", "0"))
    if fast_owe > 0 and not TAKE_FROM_SOURCE:
        print(f"极速资金池：按老规则该转 {fast_owe / 1e18:.2f} DAI，站长关了自动转，没转")
    elif fast_owe > 0 and keeper and not dry:
        allow = num(DAI, "0xdd62ed3e" + pad(SOURCE) + pad(keeper.address)); have = max(0, bal(DAI, SOURCE) - GAS_KEEP)  # 留 2 DAI 当 Gas
        n = min(fast_owe, allow, have)
        if n > 10**17:
            h = send_tx("anubis", keeper, DAI, "0x23b872dd" + pad(SOURCE) + pad(FAST_POOL) + f"{n:064x}", "极速预言家票款 90% 转入极速资金池")
            st["fast_owed"] = str(fast_owe - n)
            save()  # 钱一转出去马上存账本
            print(f"极速资金池：{n / 1e18:.2f} DAI 已转入 {FAST_POOL} {TX}{h}")
        else:
            print(f"⚠️ 欠极速资金池 {fast_owe / 1e18:.2f} DAI 没转成（授权 {allow / 1e18:.2f}，留 Gas 后能转 {have / 1e18:.2f}），下轮再转")
    # 💧 极速票款的 95%（2026-11-20 恢复的那一条，和上面按老账本算的互不相干）
    if fast2_owe > 0 and not TAKE_FAST:
        print(f"极速奖池：该转 {fast2_owe / 1e18:.2f} DAI，TAKE_FAST 关着，没转")
    elif fast2_owe > 0 and keeper and not dry:
        # 上一轮刚转过、链上还没数到那一笔（节点慢）：这一轮先不转，免得同一笔票款转两次（2026-11-14 重复转过 153 DAI 的教训）
        last = st.get("flow2_last") or {}
        if last and int(st.get("flow2_moved", "0")) < int(last.get("base", "0")) + int(last.get("n", "0")) and now_ts - int(last.get("t", 0)) < 1800:
            print(f"极速奖池：上一轮转的 {int(last.get('n', '0')) / 1e18:.2f} DAI 链上还没数到，这一轮先不转")
        else:
            allow = num(DAI, "0xdd62ed3e" + pad(SOURCE) + pad(keeper.address)); have = max(0, bal(DAI, SOURCE) - GAS_KEEP)  # 留 2 DAI 当 Gas
            n = min(fast2_owe, allow, have)
            if n > 10**17:
                st["flow2_last"] = {"n": str(n), "base": st.get("flow2_moved", "0"), "t": now_ts}
                save()  # 先记下「要转这一笔」，再发交易：发出去以后程序就算马上断了，下一轮也知道
                h = send_tx("anubis", keeper, DAI, "0x23b872dd" + pad(SOURCE) + pad(FAST_POOL) + f"{n:064x}", "极速预言家票款 95% 转入极速奖池")
                print(f"极速奖池：{n / 1e18:.2f} DAI 已转入 {FAST_POOL}（票款的 95%）{TX}{h}")
            else:
                print(f"⚠️ 极速奖池该转 {fast2_owe / 1e18:.2f} DAI 没转成（授权 {allow / 1e18:.2f}，留 Gas 后钱包能转 {have / 1e18:.2f}），等钱包里有 DAI 下轮再转")
    # 🏆 神算子领奖注册费的 95% → 每日大奖奖池钱包（和上面极速那条同一套防重复的办法）
    if jp_owe > 0 and not TAKE_JP:
        print(f"每日大奖奖池：该转 {jp_owe / 1e18:.2f} DAI，TAKE_JP 关着，没转")
    elif jp_owe > 0 and keeper and not dry:
        last = st.get("jp_last") or {}
        if last and int(st.get("jp_moved", "0")) < int(last.get("base", "0")) + int(last.get("n", "0")) and now_ts - int(last.get("t", 0)) < 1800:
            print(f"每日大奖奖池：上一轮转的 {int(last.get('n', '0')) / 1e18:.2f} DAI 链上还没数到，这一轮先不转")
        else:
            allow = num(DAI, "0xdd62ed3e" + pad(SOURCE) + pad(keeper.address)); have = max(0, bal(DAI, SOURCE) - GAS_KEEP)  # 留 2 DAI 当 Gas
            n = min(jp_owe, allow, have)
            if n > 10**17:
                st["jp_last"] = {"n": str(n), "base": st.get("jp_moved", "0"), "t": now_ts}
                save()  # 先记下「要转这一笔」，再发交易
                h = send_tx("anubis", keeper, DAI, "0x23b872dd" + pad(SOURCE) + pad(POOL_ADDR) + f"{n:064x}", "每日奖池自动进账（神算子领奖 / 每日入口注册费 95% + 普通注册费 30%）")
                print(f"每日大奖奖池：{n / 1e18:.2f} DAI 已转入 {POOL_ADDR}（神算子领奖 / 每日入口注册费的 95% + 普通注册费的 30%）{TX}{h}")
            else:
                print(f"⚠️ 每日大奖奖池该转 {jp_owe / 1e18:.2f} DAI 没转成（授权 {allow / 1e18:.2f}，留 Gas 后钱包能转 {have / 1e18:.2f}），等钱包里有 DAI 下轮再转")
    for tok, key in ((DAI, "to_pool_dai"), (AIL, "to_pool_ail")):
        owe_pool = int(st.get(key, "0"))
        if owe_pool > 0 and TAKE_FROM_SOURCE:
            st[key] = "0"
            move_to_pool(tok, owe_pool, "补转欠款")

    # ② 从 BUYBACK 里留出奖金：refund 回 SOURCE，应留的那份马上转进奖池钱包；多退的记回 otc_buyback 的待处理收入
    for tok, name in ((DAI, "DAI"), (AIL, "AiLGNS")):
        carry = bal(tok, BUYBACK)
        if carry <= 0 or not keeper or dry:
            continue
        if carry < REFUND_MIN and tok == DAI:
            print(f"回购合约里只有 {carry / 1e18:.4f} {name}，不到 {REFUND_MIN / 1e18:.0f} 先不退（省 Gas）")
            continue
        want = owed if tok == DAI else owed * r_ail // r_dai  # AiLGNS 按现价折算
        keep = min(carry, want)
        h = send_tx("anubis", keeper, BUYBACK, sel("refund(address)") + pad(tok), f"退回 {name} 到收款钱包")
        # 退回收款钱包的 30% 不再记成「待回购收入」（站长 2026-11-07：这部分留在收款钱包；以后恢复分账也只从恢复那天起算）
        owed = owed - keep if tok == DAI else max(0, owed - keep * r_dai // r_ail)
        save()
        print(f"退回 {carry / 1e18:.6f} {name} 到收款钱包：留 {keep / 1e18:.6f} 当奖金 {TX}{h}")
        move_to_pool(tok, keep, "留出的奖金")

    # ②b LGNS 域名费：整笔退回收款钱包，不留奖金、不换币（站长 2026-11-10：自动退回钱包）
    try:
        lg = bal(LGNS, BUYBACK)
        if lg >= LGNS_REFUND_MIN:
            if keeper and not dry:
                h = send_tx("anubis", keeper, BUYBACK, sel("refund(address)") + pad(LGNS), "退回 LGNS 到收款钱包")
                print(f"退回 {lg / 1e9:.2f} LGNS 到收款钱包 {TX}{h}")
            else:
                print(f"回购合约里有 {lg / 1e9:.2f} LGNS，正式运行时会整笔退回收款钱包")
    except Exception as e:
        print(f"⚠️ 退回 LGNS 没成：{e}")

    # ③ 奖池 DAI 满 100 → 在本站 OTC 吃最便宜的卖单买 AiLGNS（限价 ≤ DEX × 1.5）
    def buy_ailgns(budget, why):
        if not pool or dry or budget < 10**18:
            return 0, 0
        cap = r_dai * BUY_CAP / r_ail  # 每枚最多付多少 DAI（两种币都是 18 位小数）
        bk = http(BOOK)
        w, frm = bk["orders"][2:], int(bk.get("from", 0))
        ws = [w[k:k + 64] for k in range(0, len(w), 64)]
        n_ord = int(ws[1], 16) if len(ws) > 1 else 0
        sells = []
        for k in range(n_ord):
            o = ws[2 + k * 7: 9 + k * 7]
            if len(o) < 7:
                break
            sell, is_open, expiry = int(o[1], 16) == 1, int(o[2], 16) == 1, int(o[3], 16)
            give_t, want_t, give_l = int(o[4], 16), int(o[5], 16), int(o[6], 16)
            if not (sell and is_open and give_l > 0 and expiry > now_ts and give_t > 0):
                continue
            px = want_t / give_t
            if px <= cap:
                sells.append((px, frm + k, give_t, want_t, give_l))
        sells.sort()
        if not sells:
            print(f"OTC 没有 ≤ {cap:.3f} DAI/枚 的卖单，先不买")
            return 0, 0
        if num(DAI, "0xdd62ed3e" + pad(pool_addr) + pad(OTC)) < budget:
            send_tx("anubis", pool, DAI, "0x095ea7b3" + pad(OTC) + f"{MAX_U:064x}", "奖池钱包授权 OTC 用 DAI")
        spent = got = 0
        for px, oid, give_t, want_t, give_l in sells:
            if budget - spent < 10**18:
                break
            amount = min(give_l, (budget - spent) * give_t // want_t)
            pay = -(-amount * want_t // give_t)  # 向上取整
            while pay > budget - spent and amount > 0:
                amount -= 10**12
                pay = -(-amount * want_t // give_t)
            if pay < 10**18 or amount <= 0:
                continue
            data = "0x6fe4a448" + f"{oid:064x}" + f"{amount:064x}" + f"{pay:064x}"  # fill(id, amount, pay)
            try:
                h = send_tx("anubis", pool, OTC, data, f"奖池买入 AiLGNS #{oid}")
            except Exception as e:  # 被人抢先吃了等情况：跳过这张
                print(f"吃单 #{oid} 失败，跳过：{str(e)[:120]}")
                continue
            spent += pay
            got += amount * 99 // 100  # 吃单方手续费 1%，从收到的币里扣
            print(f"{why}：吃单 #{oid} 花 {pay / 1e18:.2f} DAI 买到约 {amount * 99 / 100 / 1e18:.6f} AiLGNS（{px:.3f} DAI/枚） {TX}{h}")
        return spent, got
    # 奖池自己挂在 OTC 的买单（maker = 奖池钱包、买币、还开着）
    def pool_bids():
        return [o for o in read_orders(OTC) if o[1] == pool_addr and not o[2] and o[3] and o[7] > 0]

    def cancel_bids(why):
        for o in pool_bids():
            if dry:
                print(f"（dry-run）会撤买单 #{o[0]}：{why}")
                continue
            h = send_tx("anubis", pool, OTC, "0x40e58ee5" + f"{o[0]:064x}", f"奖池撤买单 #{o[0]}")
            print(f"撤买单 #{o[0]}（{why}），{o[7] / 1e18:.2f} DAI 退回奖池 {TX}{h}")

    def maintain_bid():
        """奖池换币：维持一张挂在买一上面一点点的买单（≤ 卖一、≤ DEX × 1.02、≤ DEX × BUY_CAP）"""
        book = [o for o in read_orders(OTC) if o[3] and o[4] > now_ts + 60 and o[7] > 0 and o[1] != pool_addr]
        bids = [o[5] / o[6] for o in book if not o[2]]
        asks = [o[6] / o[5] for o in book if o[2]]
        dex = r_dai / r_ail
        target = max(bids) * 1.001 if bids else dex * 0.98
        target = min(target, dex * 1.02, dex * BUY_CAP, (min(asks) * 0.999) if asks else target)
        mine = pool_bids()
        free = bal(DAI, pool_addr) - 2 * 10**18
        stale = [o for o in mine if abs(o[5] / o[6] - target) > target * BID_DRIFT or o[4] < now_ts + 86400]
        if len(mine) > 1 or stale or (mine and free >= BID_MIN):
            cancel_bids("价格偏了 / 快到期 / 有新 DAI 要并进来" if mine else "")
            free = (bal(DAI, pool_addr) - 2 * 10**18) if not dry else free + sum(o[7] for o in mine)
            mine = []
        if mine:
            o = mine[0]
            print(f"奖池买单 #{o[0]} 在挂：{o[5] / o[6]:.3f} DAI/枚，剩 {o[7] / 1e18:.2f} DAI（目标 {target:.3f}，买一 {max(bids) if bids else 0:.3f} / 卖一 {min(asks) if asks else 0:.3f} / DEX {dex:.3f}）")
            return
        if free < BID_MIN:
            print(f"奖池闲置 DAI {max(free, 0) / 1e18:.2f}，不到 {BID_MIN / 1e18:.0f}，先不挂")
            return
        want = free * 10**18 // int(target * 1e18)
        if dry:
            print(f"（dry-run）会挂买单：{free / 1e18:.2f} DAI 买 {want / 1e18:.6f} AiLGNS（{target:.3f} DAI/枚；买一 {max(bids) if bids else 0:.3f} / 卖一 {min(asks) if asks else 0:.3f} / DEX {dex:.3f}）")
            return
        if num(DAI, "0xdd62ed3e" + pad(pool_addr) + pad(OTC)) < free:
            send_tx("anubis", pool, DAI, "0x095ea7b3" + pad(OTC) + f"{MAX_U:064x}", "奖池钱包授权 OTC 用 DAI")
        h = send_tx("anubis", pool, OTC, "0x9128a740" + f"{0:064x}" + f"{free:064x}" + f"{want:064x}" + f"{BID_TTL:064x}", "奖池挂买单")
        st["bid"] = {"t": now_ts, "dai": round(free / 1e18, 2), "px": round(target, 3), "tx": h}
        print(f"奖池挂买单：{free / 1e18:.2f} DAI 买 {want / 1e18:.6f} AiLGNS（{target:.3f} DAI/枚，7 天） {TX}{h}")

    # ④ 发奖：只发 AiLGNS，按网站算好的数量，从奖池钱包直接转给中奖人
    key = os.environ.get("BACKUP_KEY")
    sent, short = [], []
    px_otc = 0.0
    try:
        px_otc = float(((http(SITE).get("funds") or {}).get("otc") or {}).get("px") or 0)
    except Exception:
        pass
    if not px_otc:
        px_otc = r_dai / r_ail
    if key:
        todo = http(SITE + "?pay=1&key=" + key).get("pay", [])
        mine = {r["id"]: r for r in st.get("paid") or [] if r.get("id") and r.get("tx")}  # 本机发过的（链上只往回查 5 天，更早的靠这份）

        def local(p):  # 本机记录里发过这笔奖的那一条。记录里的收款地址和网站上的不一样（站长改了地址、重新开的奖）就不算，要发给新地址
            r = mine.get(p["id"])
            return r if r and (not r.get("a") or r["a"] == p["a"].lower()) else None
        already = {}
        if todo:
            try:
                already, n0 = paid_before([p for p in todo if not local(p)], pool_addr)  # 本机记过的不用再上链查
                if n0 is not None and pool:
                    NONCE[pool_addr] = n0  # 这一轮奖池钱包的交易编号从这里往后排（见 send_tx）
            except Exception as e:  # 核对不了就这轮不发：宁可晚几分钟，不能重复发
                print(f"⚠️ 发奖前上链核对没成（这轮先不发，下轮再试）：{str(e)[:160]}")
                todo = []
        for p in todo:
            r0 = local(p)
            h0 = already.get(p["id"]) or (r0 or {}).get("tx")
            if h0:  # 链上 / 本机记录里已经发过、网站上却还是「可以发」：只补记已发，不再转钱
                print(f"⚠️ {p['name']}（{p['id']}）{'链上' if p['id'] in already else '本机发奖记录里'}已经发过 {TX}{h0}，网站上却还是「可以发」：只补记已发，不再转钱")
                if not dry:
                    if not r0:  # 链上认出来、本机没记的：补进本机记录（过了 5 天链上就不查了，靠这一条）
                        st["paid"] = (st.get("paid") or [])[-200:] + [{"id": p["id"], "amt": p["amt"], "ail": round(float(p.get("ail") or 0), 6), "tx": h0, "a": p["a"].lower()}]
                        save()
                    try:
                        http(SITE, {"action": "paid", "id": p["id"], "tx": h0, "key": key, "ail": round(float(p.get("ail") or 0), 6)})
                    except Exception as e:
                        print(f"⚠️ 补记已发没成（下轮再试，也不会再转钱）：{e}")
                continue
            ail = float(p.get("ail") or 0) or p["amt"] / px_otc
            n = amount_of(p, px_otc)  # 带这笔奖的暗号（见 tag）
            if not pool or dry:
                short.append(f"{p['name']} {ail:.6f} AiLGNS（dry-run）")
                continue
            if NONCE.get(pool_addr, 0) is None:  # 前面（比如补币买单）有一笔交易结果不确定：这一轮奖池钱包不再发交易
                short.append(f"{p['name']} {ail:.6f} AiLGNS（这一轮奖池钱包有交易结果不确定，下轮核对清楚再发）")
                continue
            have = bal(AIL, pool_addr)
            if have < n:  # 不够就先买：钱挂在买单里的话先撤回来
                need_dai = int((n - have) * px_otc * 1.03)
                if bal(DAI, pool_addr) - 2 * 10**18 < need_dai:
                    cancel_bids("发奖要用钱")
                buy_ailgns(min(need_dai, bal(DAI, pool_addr) - 2 * 10**18), "发奖补币")
                have = bal(AIL, pool_addr)
            if have < n:
                short.append(f"{p['name']} {ail:.6f} AiLGNS（奖池只有 {have / 1e18:.6f}，下轮再发）")
                continue
            try:
                h = send_tx("anubis", pool, AIL, "0xa9059cbb" + pad(p["a"]) + f"{n:064x}", "发预言家奖金")
            except Exception as e:
                if NONCE.get(pool_addr, 0) is None:  # 发没发出去、上没上链说不准：这一轮不再往下发，下一轮先上链核对
                    print(f"⚠️ {p['name']} 的奖金交易结果不确定，这一轮不再往下发（下一轮先上链核对，不会重复发）：{str(e)[:160]}")
                    break
                short.append(f"{p['name']} {ail:.6f} AiLGNS（交易没发出去，下轮再发：{str(e)[:80]}）")
                continue
            ail6 = (n // 10**12) / 10**6  # 不带暗号零头的枚数
            st["paid"] = (st.get("paid") or [])[-200:] + [{"id": p["id"], "amt": p["amt"], "ail": ail6, "tx": h, "a": p["a"].lower()}]
            save()  # 币一转出去马上记下（以前要等报完网站、整轮跑完才存，中间出错就忘了这笔）
            try:
                http(SITE, {"action": "paid", "id": p["id"], "tx": h, "key": key, "ail": ail6})
            except Exception as e:  # 报网站没成：下一轮链上核对会认出这笔、补记已发，不会重发
                print(f"⚠️ {p['name']} 的奖已转出 {TX}{h}，报网站「已发」没成（下轮补记，不会重发）：{str(e)[:160]}")
            sent.append(f"{p['day']} { {'jackpot': '🔮 神算子', 'closest': '👁 天眼通', 'second': '🌿 地灵通', 'king': '💰 贡献王', 'daily': '🎯 每日前三'}.get(p['kind'], p['kind']) } {p['name']}：{ail6:.6f} AiLGNS（≈ {p['amt']} DAI） {TX}{h}")
    # ⑤ 发完奖，剩下的闲置 DAI 挂成买单（奖池换币）
    if pool:
        try:
            maintain_bid()
        except Exception as e:
            print(f"奖池挂买单出错（下轮再试）：{str(e)[:160]}")
    # 记账：奖池钱包链上实际余额（网站也直接读链，这里只是留个记录）
    held, held_ail = bal(DAI, pool_addr), bal(AIL, pool_addr)
    if not dry:
        save()
    print(f"奖池钱包 {pool_addr}：{held / 1e18:.2f} DAI + {held_ail / 1e18:.6f} AiLGNS")
    if sent:
        print("\n".join(sent))
        ops = [e.strip() for e in (os.environ.get("OPS_EMAILS") or "").split(",") if e.strip()]
        send_mail("AiLGNS 预言家奖金已发（AiLGNS）", "\n".join(sent) + "\n\n—— AiLGNS 服务站", ops or None)
    if short:
        print("还没发：" + "；".join(short))


if __name__ == "__main__":
    main()
