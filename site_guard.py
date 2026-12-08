"""网站防篡改监控：每 5 分钟读一遍 ailgns.dev 线上的首页和全部脚本，
1. 首页加载了外站脚本 → 报警（本站只该加载自己的脚本）
2. 脚本里出现了白名单（data/site_guard_allow.json）以外的合约 / 钱包地址 → 报警
   黑客拿到 GitHub 或 Cloudflare 后，最可能做的就是把网页里的合约地址换成自己的，骗用户授权
白名单放在 monita 仓库，和网站仓库分开：网站被改了，白名单不会跟着变。
站长自己往网站里加了新地址（比如手动开通会员），把新地址加进白名单就不会再报。
同一批可疑地址只报一次（记在 data/site_guard.json）。

2026-12-08 站长：「把这个提示去掉，好像没啥用，真正有风险的时候提示我」——每上一个新功能就报一封，他也分不出好坏。
现在白名单以外的新地址分三种：
  a. 线上有、GitHub 源码里没有 → 线上被改了，马上报（不变）
  b. GitHub 源码里有，但网站的地址登记表（lib/addresses.js）里没登记 → 报（正常加功能都会登记，没登记的要人看一眼）
  c. GitHub 源码和地址登记表里都有 → 正常发布加进来的，只写进运行日志，不发邮件
放掉的是 c：有人拿到网站仓库的推送权限、把自己的地址连同登记表一起改掉，这里不会报（这种人本来也能绕过本脚本）。
需要的环境变量：SMTP_USER / SMTP_PASS / NOTIFY_EMAIL
"""
import json
import os
import re
import urllib.error
import urllib.request

from notify_mail import send as send_mail

SITE = "https://ailgns.dev/"
RAW = "https://raw.githubusercontent.com/yaoyederener/ailgns-data/main/"
REG = RAW + "lib/addresses.js"  # 网站的地址登记表：每个合约 / 钱包都要在这里登记一行
HERE = os.path.dirname(os.path.abspath(__file__))
ALLOW = os.path.join(HERE, "data", "site_guard_allow.json")
STATE = os.path.join(HERE, "data", "site_guard.json")
TRUSTED = ("https://static.cloudflareinsights.com/",)  # Cloudflare 网站统计自动插入的脚本
ADDR = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "monita-site-guard", "Cache-Control": "no-cache"})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")


def main():
    html = get(SITE + "?guard")
    srcs = re.findall(r'<script[^>]*\bsrc="([^"]+)"', html)
    problems = [f"首页加载了外站脚本：{s}" for s in srcs if re.match(r"(https?:)?//", s) and not s.startswith(TRUSTED)]
    allow = set(json.load(open(ALLOW)))
    found = {}
    for s in srcs:
        if re.match(r"(https?:)?//", s):
            continue
        for a in ADDR.findall(get(SITE + s)):
            found.setdefault(a.lower(), set()).add(s.split("?")[0])
    for a in ADDR.findall(html):
        found.setdefault(a.lower(), set()).add("index.html")
    new = sorted(a for a in found if a not in allow)
    quiet = []  # 正常发布加进来的新地址：不报警，只写日志
    if new:
        # 对照一下 GitHub 上的源码：GitHub 里也有，多半是站长自己改的；GitHub 里没有，说明是在 Cloudflare 上被改的，非常危险
        try:
            repo = "".join(_github(RAW + f) for f in {f for a in new for f in found[a]}).lower()
            reg = _github(REG).lower()
        except Exception as e:
            # GitHub 一时读不到（网络 / 5xx）：这一轮没法对照，先不判断也不动上次的记录，5 分钟后下一轮再看。
            # 不能像以前那样当成「源码里没有」：白名单以外常年有正常的新地址，GitHub 抖一下就会误报「网站被篡改」
            print(f"GitHub 源码这一轮读不到（{e}），新地址先不判断：" + " ".join(new))
            if problems:
                print("网站检查发现问题：\n" + "\n".join(problems))
                _alert(problems)
            return
        for a in new:
            where = "，".join(sorted(found[a]))
            if a not in repo:
                problems.append(f"{a}（在 {where}）　⚠️ GitHub 源码里没有：线上网站可能被篡改！")
            elif a not in reg:
                problems.append(f"{a}（在 {where}）　GitHub 源码里有，但地址登记表里没登记：请核对是不是自己人加的")
            else:
                quiet.append(a)
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    if not problems:
        print(f"网站检查正常：{len(srcs)} 个脚本，{len(found)} 个地址" + (f"；其中 {len(quiet)} 个是白名单以外、正常发布加进来的（源码和登记表里都有），不报警：" + " ".join(quiet) if quiet else "都在白名单里"))
        if state.get("alerted"):
            _save({})
        return
    print("网站检查发现问题：\n" + "\n".join(problems))
    _alert(problems)


def _github(url):
    """读 GitHub 上的源码。文件在 GitHub 上根本没有（404）= 源码里没有，返回空；别的错误往上抛，由调用的人决定这一轮不判断"""
    try:
        return get(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return ""
        raise


def _alert(problems):
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    key = "|".join(problems)
    if state.get("alerted") == key:
        return
    send_mail("⚠️ AiLGNS 网站防篡改报警", "线上 ailgns.dev 发现以下问题：\n\n" + "\n".join(problems)
              + "\n\n如果不是你自己改的：立刻检查 GitHub 和 Cloudflare 的登录记录，并在群里提醒用户暂停授权和交易。\n\n—— AiLGNS 服务站")
    _save({"alerted": key})


def _save(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(state, f)


if __name__ == "__main__":
    main()
