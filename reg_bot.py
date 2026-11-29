"""🤖 AiLGNS 代注册机器人（站长 2026-11-08 定：批量注册第 2 步「授权机器人批量点击」）
客户在网页上：授权 DAI 给本钱包（只授权这次的总额）+ 签名委托 → 网站存成待办。
本脚本每 5 分钟：取待办 → 每个名字：先查还能不能注册 → 用客户的授权 transferFrom 收这个名字的钱 → 本钱包 register(名字, 归客户)
→ 注册失败就把钱原路退回 → 全部做完回报网站（网站发站内信）→ 打「批量注册」标记（收入 10% 运营 / 90% 极速资金池）。
本钱包只放 Gas，不碰任何合约管理权限。需要：REG_KEY（本钱包私钥）、BACKUP_KEY（读写网站待办）。
    python reg_bot.py --dry-run
2026-11-29 起常驻在新加坡服务器上（reg_daemon.py 反复调 run()；网站下单时直接通知委托编号，run(ids=[…]) 按编号取这一张，不等清单同步）。
"""
import argparse
import json
import os
import time
import urllib.parse
import urllib.request
from eth_account import Account
from eth_utils import keccak
from chains import rpc, send_tx

DAI = "0x83fd06f0846d9d90b3016bf670efe2e0b11cde14"
NAMES = "0xbc408e9d7350967e7247c917a086cb4ece0ed988"
# 服务器常驻版设 SITE_HOST=ailgnsotc.com：直接走 Cloudflare（同一个网站、同一份数据），不绕香港中转，口令也不进香港机的访问日志（独立审查 2026-11-29）
HOST = os.environ.get("SITE_HOST") or "ailgns.dev"
SITE = f"https://{HOST}/api/reg-order"
MARK = f"https://{HOST}/api/batch-mark"
MAX_U = (1 << 256) - 1
T_XFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"  # ERC20 Transfer(from, to, value)
# 「收了钱、还没注册完」这一段的记录（独立审查 2026-11-29 查出的大问题）：常驻版收款前把这一批写进这个文件，做完、报给网站以后才删。
# 中途被掐断（重启、断电、内存爆）或收款交易等不到确认时，下一轮开头先按链上记录把这一批对清楚（钱收没收、哪个名字到了客户手里），
# 再接新活——不会同一批收两次钱，也不会收了钱却跟客户说「没扣钱」。GitHub 上不设（不记），和以前一样
INFLIGHT = os.environ.get("REG_INFLIGHT") or ""
STOP = [False]  # 常驻版收到停机信号时置 True：做完手上这一小批就停，不停在「收了钱、还没注册」中间（reg_daemon.py 设）
# 进度回调（常驻版设）：每注册好一个、每报一次网站、整张委托做完都告诉 reg_daemon，客户页面直接问它（站长 2026-11-29「还有点慢呀」：
# 机器人 5 秒做完，页面却要 55 秒才看到——网站数据库各机房同步慢，香港机房那份一直是旧的「还在做」）
HOOK = [None]


def hook(*a):
    try:
        if HOOK[0]:
            HOOK[0](*a)
    except Exception:
        pass  # 进度只是给页面看的，出错不影响注册
NODE_OK = "/run/anubis-rpc-ok"  # 服务器上的体检程序每 20 秒刷一次：本机节点最新块不超过 90 秒才有这个文件


def pad(a):
    return a.lower().replace("0x", "").rjust(64, "0")


def u256(v):
    return f"{v:064x}"


def abistr(s):  # ABI string 尾部：长度 + 内容补齐 32 字节
    h = s.encode("utf-8").hex()
    return u256(len(h) // 2) + h + "0" * ((64 - len(h) % 64) % 64)


def call(to, data):
    return rpc("anubis", "eth_call", [{"to": to, "data": data}, "latest"])


def num(to, data):
    return int(call(to, data), 16)


def http(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers={"content-type": "application/json", "user-agent": "ailgns-keeper"})
    return json.load(urllib.request.urlopen(req, timeout=30))


def chars(s):
    return len(s)


def cn(s):
    return any("一" <= c <= "鿿" for c in s)


def year_price(s):  # 和网站 names.js 的 yearPrice 一样
    n = chars(s)
    if cn(s):
        return 50 if n == 2 else 5
    return 640 if n == 3 else 160 if n == 4 else 5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    run(dry=ap.parse_args().dry_run)


def ifl_load():
    if not INFLIGHT:
        return None
    try:
        with open(INFLIGHT) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def ifl_save(rec):
    if not INFLIGHT:
        return
    tmp = INFLIGHT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, INFLIGHT)


def ifl_clear():
    if INFLIGHT:
        try:
            os.remove(INFLIGHT)
        except FileNotFoundError:
            pass


def node_ok():
    """常驻版只连本机节点：节点落后（体检文件没了或超过 2 分钟没刷新）就先不干，免得读到旧余额、交易卡在节点里（独立审查 2026-11-29）"""
    if not os.environ.get("ANUBIS_RPC"):
        return True  # GitHub 上用公共节点，不看这个
    try:
        return time.time() - os.path.getmtime(NODE_OK) < 120
    except OSError:
        return False


def paid_state(rec, me):
    """这一批的钱到底收没收：看链上 DAI 的转账记录（客户 → 本钱包、金额正好），不看「等确认」等没等到。
    True 收到了 / False 确定没收（这笔交易的编号已经用掉、却没有这笔转账 = 交易失败了）/ None 还说不准（交易可能还在路上）"""
    try:
        head = int(rpc("anubis", "eth_blockNumber", []), 16)
        if head > rec["blk"]:
            logs = rpc("anubis", "eth_getLogs", [{"address": DAI, "fromBlock": hex(rec["blk"] + 1), "toBlock": hex(head),
                                                   "topics": [T_XFER, "0x" + pad(rec["a"]), "0x" + pad(me)]}])
            if any(int(x["data"], 16) == rec["total"] for x in logs):
                return True
        if int(rpc("anubis", "eth_getTransactionCount", [me, "latest"]), 16) > rec["nonce"]:
            return False
    except Exception as e:
        print(f"  ⚠️ 查收款记录出错：{e}")
    return None


def owner_of(n):
    """名字现在归谁：还没人注册 → None；否则主人地址（小写）。读不到会抛错"""
    if num(NAMES, "0xaeb8ce9b" + u256(0x20) + abistr(n)) != 0:
        return None
    tid = call(NAMES, "0x5fd846f2" + u256(0x20) + abistr(n))[2:]  # idOf(名字) → 编号
    return "0x" + call(NAMES, "0x6352211e" + tid)[-40:].lower()   # ownerOf(编号)


def approve_names(me, need):
    try:
        if num(DAI, "0xdd62ed3e" + pad(me) + pad(NAMES)) < need:
            send_tx("anubis", ACCT[0], DAI, "0x095ea7b3" + pad(NAMES) + u256(MAX_U), "授权域名合约")
    except Exception as e:
        print(f"  ⚠️ 授权域名合约出错（照样往下注册，注册不成会逐个退款）：{e}")


def register_or_refund(a, n, cost):
    """替客户注册一个已经收了钱的名字；不成就把这个名字的钱退回去。返回 done / refunded / stuck（退款也失败，要人工）"""
    try:
        # register(label, owner, years, token, maxAmount)
        h = send_tx("anubis", ACCT[0], NAMES, "0xd868a84f" + u256(0xa0) + pad(a) + u256(1) + pad(DAI) + u256(cost) + abistr(n), f"注册 {n}")
        print(f"  ✅ {n} → {a} {h}")
        return "done"
    except Exception as e:
        print(f"  ❌ {n} 注册失败，退款：{e}")
        return refund(a, n, cost)


def refund(a, n, cost):
    try:
        send_tx("anubis", ACCT[0], DAI, "0xa9059cbb" + pad(a) + u256(cost), f"退 {n} 的款")
        return "refunded"
    except Exception as e2:
        print(f"  ⚠️ 退款也失败：{e2}")
        return "stuck"


WHY = {"refunded": "注册失败，已退款", "taken": "被人抢先了，已退款", "stuck": "注册失败，退款待人工"}
ACCT = [None]


def report(key, oid, a, done, fail, failn):
    """报给网站（成功的名字也打「批量注册」标记）。成功返回 True"""
    try:
        http(SITE, {"action": "progress", "key": key, "id": oid, "done": done, "fail": fail, "failn": failn})
        if done:
            http(MARK, {"a": a, "names": done})
        return True
    except Exception as e:
        print(f"回报网站失败：{redact(e)}")
        return False


def redact(e):
    import re
    return re.sub(r"key=[^&\s'\"]+", "key=***", str(e))


def settle(me, key):
    """上一批没走完（被掐断 / 收款没等到确认 / 回报网站失败）：按链上记录对清楚再接新活。True = 对清楚了（或本来就没有）"""
    rec = ifl_load()
    if not rec:
        return True
    a, oid = rec["a"], rec["id"]
    print(f"上次没走完的一批：委托 {oid} {a} {len(rec['take'])} 个名字 {rec['total'] / 1e18:g} DAI")
    if not rec.get("paid"):
        st = paid_state(rec, me)
        if st is None:
            print("  ⏸ 这一批的收款交易还没定（可能还在路上），先不接新活，等它上链或作废")
            return False
        if st is False:
            print("  这一批的钱没收到（收款交易没成），清掉记录，名字留在待办里照常做")
            ifl_clear()
            return True
        rec["paid"] = True
        ifl_save(rec)
        print("  钱已经收了，接着把这一批做完")
    for n, cost in rec["take"]:
        if n in rec["res"]:
            continue
        try:
            own = owner_of(n)
        except Exception as e:
            print(f"  ⚠️ 读 {n} 归谁出错，这轮先不做：{e}")
            return False
        if own == a:
            r = "done"
        elif own is None:
            approve_names(me, cost)
            r = register_or_refund(a, n, cost)
        else:
            r = refund(a, n, cost)
            r = "taken" if r == "refunded" else r
        rec["res"][n] = r
        ifl_save(rec)
    done = [n for n, _ in rec["take"] if rec["res"][n] == "done"]
    failn = [n for n, _ in rec["take"] if rec["res"][n] != "done"]
    fail = [f"{n}（{WHY[rec['res'][n]]}）" for n in failn]
    if not report(key, oid, a, done, fail, failn):
        return False
    hook("flush", oid, done, fail)
    ifl_clear()
    print(f"  ✅ 对清楚了：成功 {len(done)} 个，没成功 {len(failn)} 个（钱都已退回或待人工）")
    return True


def run(dry=False, ids=None):
    """做一轮：取待办 → 逐个注册 → 回报网站。ids 给了就只按编号取这几张（网站下单时直接通知的，见 reg_daemon.py）；不给就取整张待办清单。
    返回这一轮拿到了几张委托（0 = 没有待办，或者这轮没法干活）"""
    key = os.environ.get("BACKUP_KEY") or os.environ.get("FEEDBACK_KEY")  # 服务器常驻版用后台口令 FEEDBACK_KEY（2026-11-29，站长手上没有 BACKUP_KEY 原值；网站两个都认）
    acct = Account.from_key(os.environ["REG_KEY"]) if os.environ.get("REG_KEY") else None
    if not key or not acct:
        print("缺 REG_KEY / 口令（BACKUP_KEY 或 FEEDBACK_KEY），跳过")
        return 0
    ACCT[0] = acct
    if not node_ok():
        print("⏸ 本机链节点没跟上（体检文件不在或太旧），这轮不做")
        return 0
    me = acct.address.lower()
    qk = urllib.parse.quote(key, safe="")  # 口令放进网址前要编码：带 + & # 空格这些字符的口令也不会被网站认错（独立审查 2026-11-29）
    if not dry and not settle(me, key):
        return 0
    gas = int(rpc("anubis", "eth_getBalance", [acct.address, "latest"]), 16) / 1e18
    print(f"机器人钱包 {me} Gas {gas:.4f}")
    if ids:  # 网站刚通知的委托：按编号直接取（只读这一张，不受待办清单各机房同步慢的影响）
        orders = []
        for i in ids:
            orders += http(f"{SITE}?key={qk}&id={urllib.parse.quote(i, safe='')}").get("list") or []
    else:
        orders = http(f"{SITE}?key={qk}").get("list") or []
    if not orders:
        print("没有待办")
        return 0
    if gas < 0.01:
        print("⚠️ Gas 快没了，这轮不做")
        return 0
    # 站长 2026-11-17「买票不设上限」：一张委托可以有上千个名字，而这个任务一轮只有几分钟（超时会被直接掐掉）。
    # 所以：每做完 CHUNK 个就向网站报一次进度（票也跟着记上），一次运行最多干 BUDGET 秒；没做完的网站记着，下一轮接着做。
    # 以前是整张委托做完才报一次：大单做到一半被掐，成功的名字没报上去，客户的票就记不上
    os.environ.setdefault("TX_POLL", "0.5")  # 站长 2026-11-28「这个过程有点慢」：等确认每 0.5 秒查一次（链约 1 秒一个块，原来 2 秒查一次）
    # 常驻版（服务器）把 REG_BUDGET 设小一点（60 秒）：大单分几轮做，中间能先接新下的小单，不让新客户干等
    t0, BUDGET, CHUNK = time.time(), float(os.environ.get("REG_BUDGET") or 150), 5
    hold = False  # 钱的状态说不准了（收款交易还在路上 / 回报没成功）：这一轮不再往下做，下一轮开头 settle 对清楚
    for o in orders[:20]:
        if time.time() - t0 > BUDGET or STOP[0] or hold:
            break
        a, done, fail, failn = o["a"].lower(), [], [], []
        tot = [0, 0]
        print(f"委托 {o['id']} {a} 还剩 {len(o['names'])} 个")
        hook("start", o["id"], len(o["names"]))
        whole = True  # 这一轮把这张委托剩下的都做完了（中途因为时间到 / 停机 / 钱没对清停下就是 False）

        def flush(o=o, a=a, done=done, fail=fail, failn=failn, tot=tot):
            if dry or not (done or fail):
                return True
            ok = report(key, o["id"], a, list(done), list(fail), list(failn))
            hook("flush", o["id"], list(done), list(fail))
            tot[0] += len(done); tot[1] += len(fail)
            done.clear(); fail.clear(); failn.clear()
            return ok

        names = list(o["names"])
        for k in range(0, len(names), CHUNK):
            if time.time() - t0 > BUDGET or STOP[0]:  # 只在两批之间看时间 / 停机信号：一批收了款就一定把这批做完，不会收了钱没注册就被停下
                print("  这一轮先做到这里，剩下的下一轮接着做")
                whole = False
                break
            go = []  # 这一批里还能注册的：(名字, 价钱)
            for n in names[k:k + CHUNK]:
                failn.append(n)  # 先当它没成功；下面注册成了再拿掉
                try:
                    if num(NAMES, "0xaeb8ce9b" + u256(0x20) + abistr(n)) == 0:
                        fail.append(f"{n}（被人抢先了）"); continue
                except Exception as e:
                    print(f"  ❌ {n} 出错：{e}"); fail.append(f"{n}（出错，没扣钱）"); continue
                go.append((n, year_price(n) * 10**18))
            if not go:
                continue
            try:
                allow = num(DAI, "0xdd62ed3e" + pad(a) + pad(me)); have = num(DAI, "0x70a08231" + pad(a))
            except Exception as e:
                print(f"  ❌ 读客户授权 / 余额出错：{e}")
                fail.extend(f"{n}（出错，没扣钱）" for n, _ in go); continue
            room, take = min(allow, have), []
            for n, cost in go:  # 授权 / 余额只够前几个：够的照做，不够的记失败（和以前一个一个扣到不够为止一样）
                if cost <= room:
                    take.append((n, cost)); room -= cost
                else:
                    fail.append(f"{n}（{'授权' if allow <= have else 'DAI'}不够）")
            if not take:
                continue
            if dry:
                for n, cost in take:
                    print(f"  dry {n} {cost / 1e18} DAI"); done.append(n); failn.remove(n)
                continue
            total = sum(c for _, c in take)
            rec = {"id": o["id"], "a": a, "take": [[n, c] for n, c in take], "total": total, "res": {}}
            try:  # 收款前先记下：这笔收款交易用哪个编号、从哪个块之后算（被掐断后靠它对账）
                rec["blk"] = int(rpc("anubis", "eth_blockNumber", []), 16)
                rec["nonce"] = int(rpc("anubis", "eth_getTransactionCount", [acct.address, "pending"]), 16)
                ifl_save(rec)
            except Exception as e:
                print(f"  ❌ 读链 / 记账出错，这一批先不做（名字留在待办里）：{e}")
                for n, _ in take:
                    failn.remove(n)
                hold = True
                whole = False
                break
            try:  # 站长 2026-11-28「这个过程有点慢」：这一批的钱一笔收齐（以前每个名字单收一笔，交易数是现在的两倍）
                send_tx("anubis", acct, DAI, "0x23b872dd" + pad(a) + pad(me) + u256(total), f"收 {len(take)} 个名字的款 {total / 1e18:g} DAI", nonce=rec["nonce"])
            except Exception as e:
                print(f"  ⚠️ 收款交易没等到确认：{e}")
                st = paid_state(rec, me)  # 别急着说「没扣钱」：交易可能晚一点还会上链（独立审查 2026-11-29）
                if st is False:
                    ifl_clear()
                    fail.extend(f"{n}（出错，没扣钱）" for n, _ in take); continue
                if st is None:
                    print("  ⏸ 收款交易还没定，这一批先停在这儿（名字留在待办里，不报失败），等它上链或作废再对账")
                    for n, _ in take:
                        failn.remove(n)
                    hold = True
                    whole = False
                    break
                print("  收款其实已经上链，接着注册")
            rec["paid"] = True
            ifl_save(rec)
            approve_names(me, total)
            for n, cost in take:
                r = register_or_refund(a, n, cost)
                rec["res"][n] = r
                ifl_save(rec)
                if r == "done":
                    done.append(n); failn.remove(n)
                    hook("name", o["id"], n)
                else:
                    fail.append(f"{n}（{WHY[r]}）")
            if flush():  # 每一批做完马上报给网站（票跟着记上），页面上的进度一批一批往前走
                ifl_clear()
            else:
                print("  ⏸ 这一批做完了但没报上去：记录留着，下一轮先补报（不会重复注册、重复退款）")
                hold = True
                whole = False
                break
        if dry:
            continue
        if not hold:
            if flush() and whole:
                hook("end", o["id"])  # 整张委托做完了：页面马上显示完成
        print(f"委托 {o['id']} 这一轮：成功 {tot[0]} 失败 {tot[1]}")
    return len(orders)


if __name__ == "__main__":
    main()
