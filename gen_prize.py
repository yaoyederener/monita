"""
🎁 创世域名分红 · 开奖 + 发奖（站长 2026-12-01 定「方案 2」，规则在网站 lib/bonusdraw.js）

只做两件事：
  ① 叫网站把开奖往前推一步：GET /api/bonus?draw=1&key=BACKUP_KEY
     （奖池满 500 DAI 封榜 → 拍快照、定种子区块 → 种子区块出来后开奖；过期没领的算放弃；AI 上次没看成的截图再看一次）
  ② 把网站说「审核通过、可以发」的奖发出去：每个人分到的是一个 DAI 金额（份数 × 10），用【分红奖池钱包】里的 DAI
     在本站 OTC 吃最便宜的卖单买成 AiLGNS，买到多少转给他多少（转账数量带这笔奖的暗号），再告诉网站记为已发。
     和周榜发奖（weekly_prize.py）同一套办法：买币、算暗号、读回执这些函数直接用那边的。

钥匙：GEN_POOL_KEY = 分红奖池钱包（0xf1a8…6c2，网站 lib/addresses.js「创世分红奖池」）的私钥。站长自己放进 GitHub Secret，不经过任何对话。
      对应的地址和网站登记的奖池钱包对不上，一分钱都不发。
      BACKUP_KEY = 读写网站发奖记录用的口令。
没有 GEN_POOL_KEY：只做 ①（开奖照常），不发钱。这个脚本碰不到别的钱包，也不改任何合约。

绝不重复发（和周榜一样）：
  1. 动钱之前先上链核对：分红奖池钱包转出的 AiLGNS 里，零头对上这笔奖暗号的，算已经发过，只补记账、不再转。
  2. 先到网站把这一笔「锁住」（action=lock），锁不上就跳过；锁上才买币、转账；转完马上把交易哈希写进 data/gen_prize.json，再告诉网站记为已发。
  3. 网站记账没成：下一轮只补记账，不再发。一枚币都没买到（卖单被别人抢了）：钱没动，解锁下轮再来。
     买到了但没转成 / 有交易结果不确定：这一笔一直锁着，网站会提醒站长人工核对，脚本不会自己重发。
"""
import argparse
import json
import os
import time

from eth_account import Account

from chains import rpc
from weekly_prize import (send_tx, NONCE, tag, http, bought, num, wei, sells_under_cap, plan, pad,
                          ONE, MAX_U, TX, GAS_KEEP, COVER, AIL, DAI, OTC, XFER)

SITE = "https://ailgnsotc.com/api/bonus"  # 直连源站，不走 ailgns.dev 的香港转发
POOL = "0xf1a871f4f732fb2217cda4e4224d2b2d3b4aa6c2"  # 分红奖池钱包（和网站 lib/bonusdraw.js 的 POOL 同一个）
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gen_prize.json")
LOOKBACK = 10 * 86400  # 网站没给开奖区块时，上链核对最多往回查 10 天（领奖期 7 天 + 余量）


def paid_before(items, pool, seeds):
    """🛡 动钱之前只信链上：分红奖池钱包转出的 AiLGNS 里，零头对上这笔奖暗号（tag）的，算这笔已经发过。
    分红是新做的，每一笔都带暗号，所以不用像周榜那样认「没暗号的老转账」。只从这几轮开奖的那一块往后查（发奖只会发生在开奖以后），
    网站没给就往回查 10 天。返回 ({奖项编号: (交易哈希, 枚数)}, 截至查到的那个块奖池钱包上链的交易笔数——这一轮的交易编号从它往后排，见 send_tx)。
    奖池钱包还有已发出、没上链的交易，或者节点落后两分钟以上：报错，这轮不发（和周榜一样）"""
    want = {}
    for p in items:
        want.setdefault(p["a"].lower(), []).append({"id": p["id"], "tag": tag(p["id"])})
    if not want:
        return {}, None
    latest = int(rpc("anubis", "eth_blockNumber", []), 16)
    ts = lambda b: int(rpc("anubis", "eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
    t_now, back = ts(latest), min(200000, latest - 1)
    if time.time() - t_now > 120:
        raise RuntimeError(f"节点落后 {int(time.time() - t_now)} 秒")
    n_on = int(rpc("anubis", "eth_getTransactionCount", [pool, hex(latest)]), 16)
    n_out = int(rpc("anubis", "eth_getTransactionCount", [pool, "pending"]), 16)
    if n_out != n_on:
        raise RuntimeError(f"分红奖池钱包还有交易已发出、没上链（发出 {n_out} 笔，截至块 {latest} 上链 {n_on} 笔），等它上链再核对")
    rounds = {str(p["id"]).split(":")[1] for p in items}
    if seeds and all(str(r) in seeds for r in rounds):
        x = max(0, min(int(seeds[str(r)]) for r in rounds) - 10)
    else:
        rate = back / max(1, t_now - ts(latest - back))
        x = max(0, latest - int(LOOKBACK * rate))
    found, tos = {}, ["0x" + pad(a) for a in want]
    while x <= latest:
        y = min(latest, x + 4999)
        for l in rpc("anubis", "eth_getLogs", [{"address": AIL, "fromBlock": hex(x), "toBlock": hex(y), "topics": [XFER, "0x" + pad(pool), tos]}]):
            to, v = ("0x" + l["topics"][2][-40:]).lower(), int(l["data"], 16)
            hit = next((w for w in want.get(to, []) if w["id"] not in found and v % 10**12 == w["tag"]), None)
            if hit:
                found[hit["id"]] = (l["transactionHash"], round(v / 1e18, 6))
        x = y + 1
    return found, n_on


def main():
    print("创世域名签到分红已于 2026-12-21 停办，资金回收后将由统一奖池「幸运随机空投」接管")
    return
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    dry = ap.parse_args().dry_run
    NONCE.clear()  # 交易编号每一轮重新从链上核对（见 weekly_prize.send_tx）
    key = os.environ.get("BACKUP_KEY")
    if not key:
        print("没有 BACKUP_KEY，创世分红这一轮不跑")
        return
    st = json.load(open(STATE)) if os.path.exists(STATE) else {"sent": {}}

    def save():
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w") as f:
            json.dump(st, f)

    def mark_paid(pid, rec):
        http(SITE, {"action": "paid", "id": pid, "tx": rec["tx"], "ail": rec["ail"], "key": key})
        st.setdefault("ok", {})[pid] = rec  # 网站记上了：挪到「办完的」里
        st["sent"].pop(pid, None)
        save()

    try:
        r = http(SITE + "?draw=1&key=" + key)
    except Exception as e:
        print(f"创世分红接口没通（还没上线或网络问题），这一轮不跑：{e}")
        return
    for line in r.get("log") or []:
        print("创世分红：" + line)
    if r.get("avail") is not None:
        print(f"创世分红：奖池钱包 {r.get('bal')} DAI，已抽中没发 {r.get('owed')} DAI，下一次开奖已攒 {r.get('avail')} DAI")
    for x in r.get("stuck") or []:  # 卡在「发放中」：本机记着发出了的补记账；没有发出记录的要人工核对，绝不自动重发
        rec = st.get("ok", {}).get(x["id"]) or st["sent"].get(x["id"]) or {}
        if rec.get("tx") and not dry:
            try:
                mark_paid(x["id"], rec)
                print(f"补记账：{x['id']} 本机记着已发 {TX}{rec['tx']}，网站上还卡在「发放中」，已重新报给网站")
            except Exception as e:
                print(f"⚠️ 补记账没成（下轮再试）：{x['id']} {e}")
            continue
        print(f"⚠️ 有一笔卡在「发放中」：{x['a']} {x['amt']} DAI（{x['id']}）——本机没有发出记录，不会自动重发，要人工到链上核对（买到的 AiLGNS 在分红奖池钱包里）")
    # 钥匙自检（不发任何交易）：GEN_POOL_KEY 对应的钱包是不是网站登记的分红奖池钱包
    try:
        acct = Account.from_key(os.environ["GEN_POOL_KEY"]) if os.environ.get("GEN_POOL_KEY") else None
        chk = "没配" if not acct else ("对得上" if acct.address.lower() == POOL == (r.get("pool") or "").lower() else "对不上")
    except Exception:
        acct, chk = None, "格式不对"
    print(f"分红奖池钱包钥匙：{chk}")
    if st.get("key") != chk and not dry:
        st["key"] = chk
        save()
    for pid, rec in list(st["sent"].items()):  # 上一轮发出去了、网站没记上的：只补记账
        if rec and rec.get("tx") and not dry:
            try:
                mark_paid(pid, rec)
            except Exception as e:
                print(f"⚠️ 补记账没成（下轮再试）：{pid} {e}")
    todo = r.get("pay") or []
    if not todo:
        print("创世分红：现在没有要发的奖")
        return
    if chk != "对得上" and not dry:
        print(f"创世分红：有 {len(todo)} 笔审核通过、可以发，但分红奖池钱包钥匙{chk}（GitHub Secret GEN_POOL_KEY），这一轮不发")
        return
    me = POOL
    try:  # 动钱之前先上链核对（核对不了就这轮不发：宁可晚几分钟，不能重复发）
        scan = [p for p in todo if p["id"] not in st["sent"] and p["id"] not in st.get("ok", {})]
        onchain, n0 = paid_before(scan, me, r.get("seeds") or {})
        if n0 is not None and acct:
            NONCE[me] = n0
    except Exception as e:
        print(f"⚠️ 发奖前上链核对没成（这轮先不发，下轮再试）：{str(e)[:160]}")
        return
    for p in todo:
        pid, to, budget = p["id"], p["a"].lower(), wei(p["amt"])
        if pid in onchain:  # 链上已经发过、网站上却还是「可以发」：只补记已发
            h0, a0 = onchain[pid]
            print(f"⚠️ {pid} 链上已经发过 {TX}{h0}（{a0} AiLGNS），网站上却还是「可以发」：只补记已发，不再转钱")
            if not dry:
                st.setdefault("ok", {})[pid] = {"tx": h0, "ail": a0}
                save()
                try:
                    mark_paid(pid, {"tx": h0, "ail": a0})
                except Exception as e:
                    print(f"⚠️ 补记已发没成（下轮再试，也不会再转钱）：{e}")
            continue
        rec0 = st.get("ok", {}).get(pid)
        if rec0 and rec0.get("tx"):  # 本机记着发过：只补记已发
            print(f"⚠️ {pid} 本机记着已经发过 {TX}{rec0['tx']}，网站上却还是「可以发」：只补记已发，不再转钱")
            if not dry:
                try:
                    mark_paid(pid, rec0)
                except Exception as e:
                    print(f"⚠️ 补记已发没成（下轮再试，也不会再转钱）：{e}")
            continue
        if pid in st["sent"]:
            print(f"{pid} 本机记着已经锁过 / 发过，跳过（锁了没发成的等人工核对）")
            continue
        bal = int(rpc("anubis", "eth_getBalance", [me, "latest"]), 16)
        if budget < ONE or bal < budget + GAS_KEEP:
            print(f"⚠️ 分红奖池钱包有 {bal / 1e18:.4f} DAI，不够拿 {p['amt']} DAI 给 {to} 买币，这笔先不发（按网站的账应该够：多半有一笔已经花了钱、网站没记上，要人工核对）")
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
        if num(DAI, "0xdd62ed3e" + pad(me) + pad(OTC)) < budget:
            send_tx("anubis", acct, DAI, "0x095ea7b3" + pad(OTC) + f"{MAX_U:064x}", "分红奖池钱包授权 OTC 用 DAI")
        got, n_ok, unsure = 0, 0, False
        for oid, amount, pay, px in fills:
            try:
                h = send_tx("anubis", acct, OTC, "0x6fe4a448" + f"{oid:064x}" + f"{amount:064x}" + f"{pay:064x}", f"创世分红买入 AiLGNS #{oid}")  # fill(id, amount, pay)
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
        if NONCE.get(me, 0) is None or unsure or (n_ok and got <= 0):  # 买到多少说不准：锁着，不转账，等人工核对
            st["sent"][pid] = {"a": to, "at": int(time.time()), "unsure": 1}
            save()
            print(f"⚠️ {pid} 买币时有一笔交易结果不确定：这笔先锁着（不解锁、不转账），这一轮不再往下发，等人工核对（买到的 AiLGNS 在分红奖池钱包里）")
            return
        if got <= 0:  # 一枚都没买到：钱没动，解锁，下轮再来
            st["sent"].pop(pid, None)
            save()
            try:
                http(SITE, {"action": "unlock", "id": pid, "key": key})
            except Exception as e:
                print(f"⚠️ 解锁没成：{e}")
            print(f"{pid} 这轮一枚都没买到（卖单被抢了），已解锁，下轮再发")
            continue
        amt = (got // 10**12 - 1) * 10**12 + tag(pid) if got > 2 * 10**12 else got  # 带这笔奖的暗号：比买到的少不到 0.000002 枚，零头留在奖池钱包
        try:
            h = send_tx("anubis", acct, AIL, "0xa9059cbb" + pad(to) + f"{amt:064x}", "创世分红奖金")
        except Exception as e:  # 没发成 / 结果不确定：锁着，这一轮不再往下发，人工到链上核对（转出去的带这笔奖的暗号，一查就知道）
            st["sent"][pid] = {"a": to, "at": int(time.time()), "amt": str(amt)}
            save()
            print(f"⚠️ {pid} 奖金转账没成或结果不确定：这笔先锁着，这一轮不再往下发，要人工到链上核对：{str(e)[:160]}")
            return
        rec = {"tx": h, "ail": round(amt / 1e18, 6)}
        st["sent"][pid] = rec
        save()  # 币一转出去马上存，后面出错也不会忘
        print(f"创世分红奖金：{rec['ail']} AiLGNS（{p['amt']} DAI 买的）→ {to} {TX}{h}")
        try:
            mark_paid(pid, rec)
        except Exception as e:
            print(f"⚠️ 网站记账没成（下轮补记，不会重发）：{e}")


if __name__ == "__main__":
    main()
