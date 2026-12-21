"""
🎲 幸运随机空投 · 统一奖池自动开奖 + 自动发奖（由 gen_prize.py 委托调用，otc-refund-keeper.yml 已配 job 级串行 concurrency）
五道安全防线：
  1. 本机 fcntl.flock + 网站 D1 lockId 原子 CAS + GitHub Actions concurrency 串行，杜绝并发双发。
  2. 动钱前先扫链并在拿到 lockId 后立刻紧贴复扫；seeds 不全时 fail-closed 不动钱；DAI 余额统一查 ERC-20 balanceOf。
  3. 严防部分成交误记全额已付：通过回执实算买到 got 与净流出 DAI（out - in），无法核实立即置 unsure 停跑；整数 95% 阈值（spent*100 >= budget*95），补单严格限 remain=budget-spent_ok，不足 95% 或 got<3e12 严禁转账并锁死告警。
  4. 任何未动钱异常统一走 safe_unlock（必须先链上复扫无转出再携同一 lockId 解锁并校验 ok==True）；unlock/paid 返回异常或非 ok 均保持锁单。
  5. 原子落盘到 data/gen_prize.json["lucky"]（已纳入 workflow 自动提交列表，保留旧顶层键）。
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import time
import urllib.request

from eth_account import Account

from chains import rpc
from weekly_prize import (
    send_tx, NONCE, num, wei, sells_under_cap, plan, pad,
    ONE, MAX_U, TX, GAS_KEEP, AIL, DAI, OTC, XFER,
)

SITE = "https://ailgnsotc.com/api/lucky"  # 直连源站（与 ailgns.dev 同部署共享 TEAM_KV 与 D1 CNH_DB）
POOL = "0xf1a871f4f732fb2217cda4e4224d2b2d3b4aa6c2"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
STATE = os.path.join(DATA_DIR, "gen_prize.json")
LOCK_FILE = os.path.join(DATA_DIR, ".lucky_prize.lock")
MAX_TOPUP_ROUNDS = 2
COVER_PCT = 95
MIN_GOT_FOR_TAG = 3 * 10**12  # 确保 amt=(got//1e12-1)*1e12+tag 严格 > 2e12，与 paid_before 扫描门槛完全对齐
BAD_7702_IMPLS = {"0xdd849b61783dec0c669c4448b5ae23546f7763c3"}
SAFE_7702_HASHES = {"0xd3135d98a7036605c1dd0117524f22d689b6852a": "388dc2827addb17bf3a38b99f182d75086391605cb72b2c440f2f6857e4961d0"}
ADDR_RE = re.compile(r"^0x[0-9a-f]{40}$")


def lucky_tag(pid):
    """与 JS lib/lucky.js luckyTag 逐比特一致的转账零头暗号（1..10^12-1）"""
    return int(hashlib.sha256(str(pid).encode("utf-8")).hexdigest(), 16) % (10**12 - 1) + 1


def api_post(body, key):
    req = urllib.request.Request(
        SITE,
        data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json", "user-agent": "ailgns-keeper", "x-backup-key": key},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def dai_balance(addr):
    """Anubis 链 DAI（0x83fd…e14）既是 ERC-20 也是原生 Gas 镜像，统一调用 ERC-20 balanceOf"""
    return num(DAI, "0x70a08231" + pad(addr))


def recipient_safe_onchain(to_addr):
    a = str(to_addr or "").lower()
    if not ADDR_RE.match(a):
        return False, "地址格式非法"
    if a in (POOL, "0x" + "0" * 40, "0x000000000000000000000000000000000000dead"):
        return False, "禁止向奖池或黑洞发奖"
    code = str(rpc("anubis", "eth_getCode", [a, "latest"]) or "0x").lower()
    if code.startswith("0xef0100") and len(code) >= 48:
        impl = "0x" + code[8:48]
        if impl in BAD_7702_IMPLS:
            return False, f"检测到恶意 EIP-7702 扫币委托 {impl}"
        want_hash = SAFE_7702_HASHES.get(impl)
        if not want_hash:
            return False, f"未知 EIP-7702 委托 {impl}，拦截自动发奖"
        impl_code = str(rpc("anubis", "eth_getCode", [impl, "latest"]) or "0x").lower()
        if hashlib.sha256(impl_code.encode("utf-8")).hexdigest() != want_hash:
            return False, f"7702 委托字节码哈希不匹配 {impl}"
    return True, ""


def paid_before(items, pool, seeds):
    """动钱前只信链上：要求全部待发期次均提供 seedBlock（fail-closed，不回退截断窗口）"""
    want = {}
    for p in items:
        want.setdefault(p["a"].lower(), []).append({"id": p["id"], "tag": lucky_tag(p["id"])})
    if not want:
        return {}, None
    rounds = {str(p["id"]).split(":")[1] for p in items}
    if not seeds or not all(str(r) in seeds and int(seeds[str(r)]) > 0 for r in rounds):
        raise RuntimeError(f"缺少期次种子区块（{sorted(rounds)}），为防漏扫已发记录本轮不动钱")
    latest = int(rpc("anubis", "eth_blockNumber", []), 16)
    t_now = int(rpc("anubis", "eth_getBlockByNumber", [hex(latest), False])["timestamp"], 16)
    if time.time() - t_now > 120:
        raise RuntimeError(f"节点落后 {int(time.time() - t_now)} 秒")
    n_on = int(rpc("anubis", "eth_getTransactionCount", [pool, hex(latest)]), 16)
    n_out = int(rpc("anubis", "eth_getTransactionCount", [pool, "pending"]), 16)
    if n_out != n_on:
        raise RuntimeError(f"统一奖池有在途交易（发出 {n_out}，上链 {n_on}），下轮再核")
    x = max(0, min(int(seeds[str(r)]) for r in rounds) - 10)
    found, tos = {}, ["0x" + pad(a) for a in want]
    while x <= latest:
        y = min(latest, x + 4999)
        logs = rpc("anubis", "eth_getLogs", [{"address": AIL, "fromBlock": hex(x), "toBlock": hex(y), "topics": [XFER, "0x" + pad(pool), tos]}])
        for l in logs:
            to, v = ("0x" + l["topics"][2][-40:]).lower(), int(l["data"], 16)
            if v <= 2 * 10**12:
                continue
            hit = next((w for w in want.get(to, []) if w["id"] not in found and v % 10**12 == w["tag"]), None)
            if hit:
                found[hit["id"]] = (l["transactionHash"], round(v / 1e18, 6))
        x = y + 1
    return found, n_on


def bought_and_spent(h, me):
    """读取单笔吃单回执，分别实算买到的 AiLGNS（otc->me）与净流出 DAI（from=me 减去 to=me），绝不凭估算替代"""
    me_t, otc_t = "0x" + pad(me), "0x" + pad(OTC)
    end = time.time() + 150
    while True:
        try:
            r = rpc("anubis", "eth_getTransactionReceipt", [h])
        except Exception:
            r = None
        if r:
            if str(r.get("status", "")).lower() != "0x1":
                return 0, 0
            logs = r.get("logs") or []
            got_ail = sum(
                int(l["data"], 16) for l in logs
                if l["address"].lower() == AIL and len(l.get("topics") or []) == 3
                and l["topics"][0] == XFER and l["topics"][1].lower() == otc_t and l["topics"][2].lower() == me_t
            )
            dai_out = sum(
                int(l["data"], 16) for l in logs
                if l["address"].lower() == DAI and len(l.get("topics") or []) == 3
                and l["topics"][0] == XFER and l["topics"][1].lower() == me_t
            )
            dai_in = sum(
                int(l["data"], 16) for l in logs
                if l["address"].lower() == DAI and len(l.get("topics") or []) == 3
                and l["topics"][0] == XFER and l["topics"][2].lower() == me_t
            )
            return got_ail, max(0, dai_out - dai_in)
        if time.time() >= end:
            return None, None
        time.sleep(2)


def execute_fills(acct, me, fill_list, acc, budget):
    for oid, amount, pay_dai, px in fill_list:
        if acc["spent_ok"] + pay_dai > budget:
            print(f"跳过 #{oid}：累计花费将超单笔预算")
            continue
        try:
            h = send_tx("anubis", acct, OTC, "0x6fe4a448" + f"{oid:064x}" + f"{amount:064x}" + f"{pay_dai:064x}", f"随机空投买入 AiLGNS #{oid}")
            print(f"吃单 #{oid}：花 {pay_dai / 1e18:.2f} DAI（{px:.3f}） {TX}{h}")
        except Exception as e:
            print(f"吃单 #{oid} 失败，跳过：{str(e)[:120]}")
            if NONCE.get(me, 0) is None:
                acc["unsure"] = True
                break
            continue
        acc["n_ok"] += 1
        g, s = bought_and_spent(h, me)
        # 任一已成交回执无法读到或未核实到双边日志（g<=0 或 s<=0），一律转 unsure 停止继续吃单
        if g is None or s is None or g <= 0 or s <= 0:
            acc["unsure"] = True
            print(f"⚠️ 吃单 #{oid} 回执实核异常（got={g}, spent={s}），标记不确定并停单")
            break
        acc["got"] += g
        acc["spent_ok"] += s


def load_root_state():
    """仅在状态文件不存在时初始化空字典；已有文件读取/解析失败必须 fail-closed 中止，严禁覆写历史账本"""
    if not os.path.exists(STATE):
        return {}
    with open(STATE, "r", encoding="utf-8") as f:
        root = json.load(f)
    if not isinstance(root, dict):
        raise RuntimeError("状态文件根节点非 JSON 对象，禁止覆盖")
    return root


def save_root_state(root):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    dry = ap.parse_args().dry_run
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_fd = open(LOCK_FILE, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("幸运随机空投：已有另一个发奖实例运行中，本轮跳过")
        lock_fd.close()
        return
    try:
        _run(dry)
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def _run(dry):
    NONCE.clear()
    key = os.environ.get("BACKUP_KEY")
    if not key:
        print("没有 BACKUP_KEY，本轮不跑")
        return
    try:
        root = load_root_state()
    except Exception as e:
        print(f"🚫 读取状态文件失败，为保护历史账本禁止覆盖并中止本轮：{e}")
        return
    st = root.setdefault("lucky", {"sent": {}, "ok": {}})
    st.setdefault("sent", {})
    st.setdefault("ok", {})
    save = lambda: save_root_state(root)

    def mark_paid(pid, rec, reconcile=False):
        payload = {"action": "paid", "id": pid, "tx": rec["tx"], "ail": rec["ail"]}
        if rec.get("lockId"):
            payload["lockId"] = rec["lockId"]
        if reconcile or not rec.get("lockId"):
            payload["reconcile"] = True
        res = api_post(payload, key)
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError(f"paid 响应非 ok：{res}")
        st["ok"][pid] = {"tx": rec["tx"], "ail": rec["ail"]}
        st["sent"].pop(pid, None)
        save()

    def safe_unlock(pid, item, lock_id, me_addr, seeds_map, why_label):
        """统一安全解锁：先复扫链上确认无在途且无带暗号转出 → 携同一 lockId 解锁并校验 ok==True"""
        try:
            chk_un, _ = paid_before([item], me_addr, seeds_map)
        except Exception as e:
            print(f"⚠️ {pid}（{why_label}）解锁前链上复核失败，保持锁单：{str(e)[:120]}")
            return False
        if pid in chk_un:
            h0, a0 = chk_un[pid]
            st["sent"][pid] = {"tx": h0, "ail": a0, "lockId": lock_id}
            save()
            try:
                mark_paid(pid, {"tx": h0, "ail": a0, "lockId": lock_id}, reconcile=True)
            except Exception as e:
                print(f"⚠️ {pid} 链上已发但补记失败（保持锁单下轮重试）：{e}")
            return True
        try:
            res = api_post({"action": "unlock", "id": pid, "lockId": lock_id}, key)
            if not isinstance(res, dict) or not res.get("ok"):
                print(f"⚠️ {pid}（{why_label}）解锁响应非 ok（保持锁单）：{res}")
                return False
            st["sent"].pop(pid, None)
            save()
            print(f"{pid}（{why_label}）已通过链上复核并携 lockId 安全解锁")
            return True
        except Exception as e:
            print(f"⚠️ {pid}（{why_label}）解锁请求异常（保持锁单）：{e}")
            return False

    try:
        r = api_post({"action": "draw_tick"}, key)
    except Exception as e:
        print(f"幸运随机空投接口暂未通：{e}")
        return
    for line in r.get("log") or []:
        print("幸运随机空投：" + line)
    if r.get("avail") is not None:
        print(f"幸运随机空投：奖池 {r.get('bal')} DAI，未发 {r.get('owed')} DAI，可用 {r.get('avail')} DAI")

    me, seeds = POOL, r.get("seeds") or {}

    for x in r.get("stuck") or []:
        rec = st["ok"].get(x["id"]) or st["sent"].get(x["id"]) or {}
        if rec.get("tx") and not dry:
            try:
                mark_paid(x["id"], rec, reconcile=True)
                print(f"补记账：{x['id']} {TX}{rec['tx']}")
            except Exception as e:
                print(f"⚠️ 补记账失败（下轮再试）：{x['id']} {e}")
            continue
        # 若上次是在未动钱阶段（locked_no_tx）遇瞬时 RPC 异常退出，本轮自动走链上复核后携原 lockId 解锁自愈
        if rec.get("stage") == "locked_no_tx" and rec.get("lockId") and not dry:
            safe_unlock(x["id"], x, rec["lockId"], me, seeds, "未动钱锁单自愈")
            continue
        extra = f"（部分成交已花 {int(rec['spent']) / 1e18:.2f} DAI）" if rec.get("partial") else ""
        print(f"⚠️ 卡单 {x['id']}（{x['a']} {x['amt']} DAI）{extra}，不自动重发，请人工核对")

    try:
        acct = Account.from_key(os.environ["GEN_POOL_KEY"]) if os.environ.get("GEN_POOL_KEY") else None
        chk = "没配" if not acct else ("对得上" if acct.address.lower() == POOL == (r.get("pool") or "").lower() else "对不上")
    except Exception:
        acct, chk = None, "格式不对"
    print(f"统一奖池钱包钥匙：{chk}")
    if st.get("key") != chk and not dry:
        st["key"] = chk
        save()

    for pid, rec in list(st["sent"].items()):
        if rec and rec.get("tx") and not dry:
            try:
                mark_paid(pid, rec, reconcile=not rec.get("lockId"))
            except Exception as e:
                print(f"⚠️ 补记账失败（下轮再试）：{pid} {e}")

    todo = r.get("pay") or []
    if not todo:
        print("幸运随机空投：当前没有待发奖金")
        return
    if chk != "对得上" and not dry:
        print(f"幸运随机空投：有 {len(todo)} 笔待发，但奖池钥匙{chk}，本轮不发")
        return

    try:
        scan = [
            p for p in todo
            if ADDR_RE.match(str(p.get("a", "")).lower())
            and p["id"] not in st["ok"]
            and (p["id"] not in st["sent"] or (st["sent"].get(p["id"]) or {}).get("stage") == "locked_no_tx")
        ]
        onchain, n0 = paid_before(scan, me, seeds)
        if n0 is not None and acct:
            NONCE[me] = n0
    except Exception as e:
        print(f"⚠️ 发奖前链上核对失败（本轮不发）：{str(e)[:160]}")
        return

    for p in todo:
        pid, to, budget = p["id"], str(p.get("a", "")).lower(), wei(p["amt"])
        if not ADDR_RE.match(to):
            print(f"🚫 跳过格式非法地址 {to}（{pid}）")
            continue
        if pid in onchain:
            h0, a0 = onchain[pid]
            print(f"⚠️ {pid} 链上已发 {TX}{h0}，仅补记已发")
            if not dry:
                st["ok"][pid] = {"tx": h0, "ail": a0}
                save()
                try:
                    mark_paid(pid, {"tx": h0, "ail": a0}, reconcile=True)
                except Exception as e:
                    print(f"⚠️ 补记已发失败（下轮再试）：{e}")
            continue
        rec0 = st["ok"].get(pid)
        if rec0 and rec0.get("tx"):
            if not dry:
                try:
                    mark_paid(pid, rec0, reconcile=True)
                except Exception as e:
                    print(f"⚠️ 补记已发失败：{e}")
            continue
        if pid in st["sent"]:
            prev_s = st["sent"].get(pid) or {}
            # 服务端已将该笔重新放回 pay（说明原锁已解除）且本机仅残留未动钱 locked_no_tx 记录：二次复扫确认链上无转出后清理自愈
            if prev_s.get("stage") == "locked_no_tx" and not prev_s.get("tx") and not prev_s.get("partial") and not prev_s.get("unsure"):
                if not dry:
                    try:
                        chk_clr, _ = paid_before([p], me, seeds)
                    except Exception as e:
                        print(f"⚠️ {pid} 未动钱残留记录复扫失败，本轮跳过：{str(e)[:120]}")
                        continue
                    if pid in chk_clr:
                        h0, a0 = chk_clr[pid]
                        st["sent"][pid] = {"tx": h0, "ail": a0, "lockId": prev_s.get("lockId", "")}
                        save()
                        try:
                            mark_paid(pid, st["sent"][pid], reconcile=True)
                        except Exception as e:
                            print(f"⚠️ {pid} 补记失败：{e}")
                        continue
                    st["sent"].pop(pid, None)
                    save()
                    print(f"🔄 {pid} 原未动钱锁单在服务端已解除且链上无转出，已自动清理本机残留记录")
                else:
                    print(f"（dry-run）{pid} 存在未动钱残留记录，实跑时复扫后可自愈")
            else:
                print(f"{pid} 本机已记录锁单/处理中，跳过等人工核对")
                continue

        try:
            ok_to, why_to = recipient_safe_onchain(to)
        except Exception as e:
            print(f"⚠️ {pid} 链上安全核验瞬时异常（未锁单，跳过）：{str(e)[:120]}")
            continue
        if not ok_to:
            print(f"🚫 拦截高危收款地址 {to}（{pid}）：{why_to}")
            continue

        try:
            bal = dai_balance(me)
        except Exception as e:
            print(f"⚠️ {pid} 查询奖池 DAI 余额瞬时异常（未锁单，跳过）：{str(e)[:120]}")
            continue
        if budget < ONE or bal < budget + GAS_KEEP:
            print(f"⚠️ 统一奖池 DAI 余额 {bal / 1e18:.4f} 不足支付 {p['amt']} DAI（{pid}），跳过")
            continue

        try:
            sells, cap = sells_under_cap(int(time.time()))
            fills, spend = plan(sells, budget)
        except Exception as e:
            print(f"⚠️ {pid} 拉取 OTC 卖单瞬时异常（未锁单，跳过）：{str(e)[:120]}")
            continue
        if spend * 100 < budget * COVER_PCT:
            print(f"OTC ≤ {cap:.3f} 卖单仅够花 {spend / 1e18:.2f} DAI（不足 {COVER_PCT}%），{pid} 下轮再发")
            continue
        if dry:
            print(f"（dry-run）用 {spend / 1e18:.2f} DAI 吃 {len(fills)} 单 → {to}（{pid}）")
            continue

        try:
            lk = api_post({"action": "lock", "id": pid}, key)
        except Exception as e:
            print(f"⚠️ {pid} 申请锁单异常（本轮停止防扩大锁单）：{str(e)[:120]}")
            return
        lock_id = str(lk.get("lockId") or "")
        if not lk.get("ok") or not lock_id:
            print(f"{pid} 网站未给有效原子锁（{lk}），跳过")
            continue
        if str(lk.get("a", "")).lower() != to or wei(lk.get("amt", 0)) != budget:
            print(f"⚠️ {pid} 锁单参数与待发不一致，立即走安全解锁")
            st["sent"][pid] = {"lockId": lock_id, "a": to, "at": int(time.time()), "stage": "locked_no_tx"}
            save()
            safe_unlock(pid, p, lock_id, me, seeds, "锁单参数不符")
            continue

        st["sent"][pid] = {"lockId": lock_id, "a": to, "at": int(time.time()), "stage": "locked_no_tx"}
        save()

        # 拿到 lockId 后立刻紧贴复扫链上，关闭扫链到拿锁的窗口
        try:
            recheck, n_cur = paid_before([p], me, seeds)
            if n_cur is not None and acct and me not in NONCE:
                NONCE[me] = n_cur
            if pid in recheck:
                h0, a0 = recheck[pid]
                st["sent"][pid] = {"tx": h0, "ail": a0, "lockId": lock_id}
                save()
                mark_paid(pid, {"tx": h0, "ail": a0, "lockId": lock_id}, reconcile=True)
                continue
        except Exception as e:
            print(f"⚠️ 锁后链上复扫异常（保留 locked_no_tx 下轮自愈解锁）：{str(e)[:140]}")
            return

        # 授权额度查询包进 try/except：未提交交易前遇 RPC 异常统一走安全解锁，杜绝进程崩溃卡死
        try:
            allow = num(DAI, "0xdd62ed3e" + pad(me) + pad(OTC))
        except Exception as e:
            print(f"⚠️ {pid} 查询 DAI 授权额度异常（尚未动钱）：{str(e)[:140]}")
            safe_unlock(pid, p, lock_id, me, seeds, "查授权额度失败")
            return

        if allow < budget:
            try:
                send_tx("anubis", acct, DAI, "0x095ea7b3" + pad(OTC) + f"{MAX_U:064x}", "统一奖池授权 OTC 用 DAI")
            except Exception as e:
                print(f"⚠️ 授权 OTC 用 DAI 失败：{str(e)[:140]}")
                if NONCE.get(me, 0) is not None:
                    safe_unlock(pid, p, lock_id, me, seeds, "授权未发出")
                return

        st["sent"][pid] = {"lockId": lock_id, "a": to, "at": int(time.time()), "stage": "buying"}
        save()

        acc = {"got": 0, "spent_ok": 0, "n_ok": 0, "unsure": False}
        execute_fills(acct, me, fills, acc, budget)

        for topup_round in range(MAX_TOPUP_ROUNDS):
            if acc["unsure"] or NONCE.get(me, 0) is None or acc["got"] <= 0 or acc["spent_ok"] * 100 >= budget * COVER_PCT:
                break
            remain = budget - acc["spent_ok"]
            if remain < ONE:
                break
            try:
                sells2, cap2 = sells_under_cap(int(time.time()))
                fills2, spend2 = plan(sells2, remain)
                if not fills2 or spend2 < ONE:
                    break
                print(f"🔄 {pid} 部分成交补单第 {topup_round + 1} 轮（剩余 {remain / 1e18:.2f} DAI，补 {spend2 / 1e18:.2f} DAI）")
                execute_fills(acct, me, fills2, acc, budget)
            except Exception as e:
                print(f"⚠️ {pid} 补单异常：{str(e)[:120]}")
                break

        got, spent_ok, n_ok, unsure = acc["got"], acc["spent_ok"], acc["n_ok"], acc["unsure"]
        if NONCE.get(me, 0) is None or unsure or (n_ok and got <= 0):
            st["sent"][pid] = {"a": to, "at": int(time.time()), "unsure": 1, "lockId": lock_id, "got": str(got), "spent": str(spent_ok)}
            save()
            print(f"⚠️ {pid} 买币不确定，保持锁单停跑等人工核对")
            return

        if got <= 0:
            # 确认 n_ok==0、unsure==False 且 NONCE 确定（100% 未动钱），先回写 stage=locked_no_tx 再走 safe_unlock，确保瞬时异常下轮可自动恢复
            st["sent"][pid] = {"lockId": lock_id, "a": to, "at": int(time.time()), "stage": "locked_no_tx"}
            save()
            if not safe_unlock(pid, p, lock_id, me, seeds, "卖单被抢未买到币"):
                return
            continue

        if spent_ok * 100 < budget * COVER_PCT or got < MIN_GOT_FOR_TAG:
            st["sent"][pid] = {"a": to, "at": int(time.time()), "partial": 1, "got": str(got), "spent": str(spent_ok), "budget": str(budget), "lockId": lock_id}
            save()
            print(f"🚫 {pid} 实际成交仅 {spent_ok / 1e18:.2f}/{p['amt']} DAI（{got / 1e18:.6f} AiLGNS），不足 {COVER_PCT}% 或低于暗号门槛，严禁残缺转账！已锁单告警")
            return

        amt = (got // 10**12 - 1) * 10**12 + lucky_tag(pid)
        try:
            h = send_tx("anubis", acct, AIL, "0xa9059cbb" + pad(to) + f"{amt:064x}", "幸运随机空投奖金")
        except Exception as e:
            st["sent"][pid] = {"a": to, "at": int(time.time()), "amt": str(amt), "lockId": lock_id}
            save()
            print(f"⚠️ {pid} 转账不确定，保持锁单等人工核对：{str(e)[:160]}")
            return

        rec = {"tx": h, "ail": round(amt / 1e18, 6), "lockId": lock_id}
        st["sent"][pid] = rec
        save()
        print(f"🎲 到账：{rec['ail']} AiLGNS（实花 {spent_ok / 1e18:.2f}/{p['amt']} DAI）→ {to} {TX}{h}")
        try:
            mark_paid(pid, rec, reconcile=False)
        except Exception as e:
            print(f"⚠️ 网站记账失败（下轮仅对账补记不重发）：{e}")


if __name__ == "__main__":
    main()
