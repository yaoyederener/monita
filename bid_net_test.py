"""做市买单机器人「每笔卖出进池子的正好是 N 枚」（BID_SELL_NET）的规则测试：不连链、不发交易。

    python3 bid_net_test.py

每种设置另起一个 Python 读 bid_maker（它的参数是启动时从环境变量读的）。
"""
import json
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = "import json, bid_maker as b; print('@@' + json.dumps({'wei': b.CHUNK_WEI, 'chunk': b.CHUNK, 'min': b.SELL_MIN}))"


def probe(env):
    e = {k: v for k, v in os.environ.items() if not k.startswith("BID_")}
    e.update(env)
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=HERE, env=e, capture_output=True, text=True, timeout=60)
    line = [x for x in r.stdout.splitlines() if x.startswith("@@")]
    if not line:
        raise SystemExit("读不到 bid_maker：" + r.stderr[-400:])
    return json.loads(line[0][2:])


def split(amt):  # 链上代币的扣税算法
    tax = amt * 3 // 100
    return amt - tax, tax


fails = []
def check(name, ok, got=""):
    print(("✅ " if ok else "❌ ") + name + ("" if ok else f" → {got}"))
    if not ok:
        fails.append(name)


# 1. 0.01：每笔卖多少、进池子多少、税多少
p = probe({"BID_SELL_CHUNK": "0.1", "BID_SELL_NET": "0.01"})
net, tax = split(p["wei"])
check("BID_SELL_NET=0.01 → 每笔卖 10309278350515463（最小单位）", p["wei"] == 10309278350515463, p)
check("进池子的正好是 0.01 枚", net == 10**16, net)
check("税是 309278350515463（0.000309278350515463 枚）", tax == 309278350515463, tax)
check("手里的币够一笔才去卖（SELL_MIN 跟着变）", p["min"] == p["wei"], p)
# 2. 不设：照 BID_SELL_CHUNK，和以前一样
p = probe({"BID_SELL_CHUNK": "0.1"})
check("不设 BID_SELL_NET → 还是每笔 0.1 枚", p["wei"] == 10**17 and split(p["wei"]) == (97 * 10**15, 3 * 10**15), p)
p = probe({})
check("两个都不设 → 老办法（一笔卖光）", p["wei"] == 0 and p["min"] == 10**15, p)
# 3. 写错了不生效，照 BID_SELL_CHUNK
for bad in ("abc", "0", "-1", "0.0001", "50"):
    p = probe({"BID_SELL_CHUNK": "0.1", "BID_SELL_NET": bad})
    check(f"BID_SELL_NET={bad} 不生效，照 0.1", p["wei"] == 10**17, p)
# 4. 别的数也反推得准
for want in ("0.097", "0.02", "0.05", "0.123456789", "1"):
    p = probe({"BID_SELL_NET": want})
    from decimal import Decimal
    check(f"BID_SELL_NET={want} → 进池子的正好是 {want}", split(p["wei"])[0] == int(Decimal(want) * 10**18), p)
# 5. 反推函数：随机 2 万个数都找得到，而且是最小的那个
sys.path.insert(0, HERE)
for k in list(os.environ):
    if k.startswith("BID_"):
        del os.environ[k]
import bid_maker as b
random.seed(7)
bad = 0
for _ in range(20000):
    n = random.randint(10**12, 10**19)
    a = b.chunk_for_net(n)
    if not a or split(a)[0] != n or (a > 1 and split(a - 1)[0] == n):
        bad += 1
check("随机 2 万个数：反推都对，且取的是最小的卖出数量", bad == 0, bad)

print()
print("全部通过" if not fails else f"没过 {len(fails)} 项：" + "；".join(fails))
sys.exit(1 if fails else 0)
