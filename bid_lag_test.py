"""做市买单机器人「少换单」（BID_LAG）的规则测试：不连链、不发交易。

    python3 bid_lag_test.py

每种设置另起一个 Python 读 bid_maker（它的参数是启动时从环境变量读的）。
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = r"""
import json, sys, time
import bid_maker as b
now = time.time()
bid = 865.00
far, near = now + 1500, now + 500           # 有效期还长 / 快过期（不到 10 分钟）
out = {"lag": b.LAG, "band": list(b.keep_band(bid))}
# 旧单的价比该挂的价 高(+) / 低(-) 多少 → 还留不留
out["keep"] = {str(d): b.is_ok((1, round(bid + d, 2), 10**20, far), bid, bid, now) for d in json.loads(sys.argv[1])}
out["near_expiry"] = b.is_ok((1, bid, 10**20, near), bid, bid, now)
print("RESULT" + json.dumps(out))
"""
DIFFS = [0.5, 0.06, 0.05, 0.0, -0.10, -0.15, -0.16, -0.80, -0.86, -0.87, -1.72, -1.74, -4.32, -4.33, -10.0]


def probe(env):
    e = dict(os.environ)
    for k in ("BID_LAG", "BID_LINE", "BID_ON", "ARB_KEY"):
        e.pop(k, None)
    e.update(env)
    r = subprocess.run([sys.executable, "-c", PROBE, json.dumps(DIFFS)], cwd=HERE, env=e, capture_output=True, text=True, timeout=60)
    line = [x for x in r.stdout.splitlines() if x.startswith("RESULT")]
    if not line:
        raise SystemExit("读不到结果：\n" + r.stdout[-400:] + r.stderr[-800:])
    return json.loads(line[0][6:]), r.stdout


bad = []


def check(name, cond):
    print(("ok   " if cond else "BAD  ") + name)
    if not cond:
        bad.append(name)


old_rule = lambda d: -0.15 <= d <= 0.05

# 1) 不设 BID_LAG：和老规矩一模一样
r, txt = probe({"BID_LINE": "0.967"})
check("不设 BID_LAG：带子是 高 0.05 / 低 0.15", r["band"] == [0.05, 0.15] and r["lag"] == 0)
check("不设 BID_LAG：每一档都和老规矩一样", all(r["keep"][str(d)] == old_rule(d) for d in DIFFS))
check("不设 BID_LAG：启动时不写「少换单」那行", "少换单" not in txt)
r0, _ = probe({"BID_LINE": "0.967", "BID_LAG": "0"})
check("BID_LAG=0：和不设一样", r0["keep"] == r["keep"])

# 2) BID_LAG=0.001（0.1%，865 的单 = 低 0.865 以内留着）
r, txt = probe({"BID_LINE": "0.967", "BID_LAG": "0.001"})
k = r["keep"]
check("0.1%：低 0.86 还留着", k["-0.86"] is True and k["-0.8"] is True and k["-0.16"] is True)
check("0.1%：低 0.87 就换", k["-0.87"] is False and k["-1.72"] is False)
check("0.1%：跌的方向没放——高 0.05 留着、高 0.06 就换", k["0.05"] is True and k["0.06"] is False and k["0.5"] is False)
check("0.1%：快过期的照样换", r["near_expiry"] is False)
check("0.1%：启动时写了「少换单」那行", "少换单" in txt and "0.10%" in txt)

# 3) BID_LAG=0.002（0.2% = 1.73）
r, _ = probe({"BID_LINE": "0.967", "BID_LAG": "0.002"})
k = r["keep"]
check("0.2%：低 1.72 留着、低 1.74 就换；高 0.06 照样换", k["-1.72"] is True and k["-1.74"] is False and k["0.06"] is False)

# 4) 写错成很大的数：最多按 0.5% 算
r, _ = probe({"BID_LINE": "0.967", "BID_LAG": "0.1"})
k = r["keep"]
check("写成 0.1（10%）：只按 0.5% 算——低 4.32 留着、低 4.33 就换、低 10 就换", r["lag"] == 0.005 and k["-4.32"] is True and k["-4.33"] is False and k["-10.0"] is False)
r, _ = probe({"BID_LINE": "0.967", "BID_LAG": "-1"})
check("写成负数：当 0，老规矩", r["lag"] == 0 and r["keep"]["-0.16"] is False)

# 5) 不是「挂在线上」的挂法（没设 BID_LINE）：不受影响
ra, _ = probe({})
rb, txt = probe({"BID_LAG": "0.002"})
check("没设 BID_LINE：设不设 BID_LAG 结果一样，也不写那行", ra["keep"] == rb["keep"] and "少换单" not in txt)

print("全部通过" if not bad else "没通过 %d 项" % len(bad))
sys.exit(1 if bad else 0)
