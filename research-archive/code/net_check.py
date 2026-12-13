#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
net_check.py —— 一条命令定位"连不上书生 API"的原因

用法：
    python3 net_check.py              # 完整体检
    python3 net_check.py --no-proxy   # 强制绕过代理再试一次（判断是不是代理的锅）

它按"由近到远"的顺序逐层检查，任何一层断掉都能指出是哪一层：
    ① 本机能不能上外网（拿百度做对照）
    ② 环境变量里有没有代理设置
    ③ macOS 系统代理有没有开
    ④ DNS 能不能把域名解析成 IP
    ⑤ TCP 443 端口能不能连上
    ⑥ HTTPS 请求能不能拿到响应
    ⑦ 绕过代理再来一遍（对比结论）

只用标准库，不需要装任何东西。
"""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

TARGET_HOST = "chat.intern-ai.org.cn"
TARGET_URL = "https://chat.intern-ai.org.cn/api/v1/models"
CONTROL_URL = "https://www.baidu.com"          # 对照组：用来区分"全网不通"还是"只有书生不通"

OK, WARN, BAD, INFO = "[ 通过 ]", "[ 注意 ]", "[ 失败 ]", "[ 信息 ]"
line = "=" * 74


def hr(title: str) -> None:
    print()
    print(line)
    print(title)
    print(line)


def try_once(url: str, timeout: int = 15, use_proxy: bool = True) -> tuple[int | None, float, str | None]:
    """返回 (HTTP状态码, 耗时秒, 错误信息)。状态码 None 表示没拿到响应。"""
    handlers = []
    if not use_proxy:
        # 空 ProxyHandler 会覆盖掉环境变量里的代理，强制直连
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "neurobloom-netcheck/1.0"})
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(64)
            return resp.status, time.monotonic() - t0, None
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 也是"网络是通的、服务器回话了"，对我们来说算通过
        return exc.code, time.monotonic() - t0, None
    except Exception as exc:                    # noqa: BLE001
        return None, time.monotonic() - t0, f"{type(exc).__name__}: {exc}"


def env_proxies() -> dict[str, str]:
    keys = ["http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"]
    return {k: os.environ[k] for k in keys if os.environ.get(k)}


def macos_system_proxy() -> dict[str, str]:
    """读 macOS 的系统代理设置（scutil --proxy）。"""
    if sys.platform != "darwin":
        return {}
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=5).stdout
    except Exception:                            # noqa: BLE001
        return {}
    result: dict[str, str] = {}
    for raw in out.splitlines():
        raw = raw.strip()
        if " : " in raw:
            k, v = raw.split(" : ", 1)
            if k in {"HTTPEnable", "HTTPSEnable", "SOCKSEnable", "HTTPProxy", "HTTPSProxy",
                     "SOCKSProxy", "HTTPPort", "HTTPSPort", "SOCKSPort", "ProxyAutoConfigEnable"}:
                result[k] = v.strip()
    return result


def main() -> None:
    force_no_proxy = "--no-proxy" in sys.argv

    hr(f"NeuroBloom · 网络体检    目标：{TARGET_HOST}")

    problems: list[str] = []
    hints: list[str] = []

    # ------------------------------------------------------------------ ① 对照组
    code, cost, err = try_once(CONTROL_URL, timeout=10, use_proxy=not force_no_proxy)
    if code:
        print(f"{OK} ① 外网可达（对照组 baidu.com → HTTP {code}，{cost:.2f}s）")
        internet_ok = True
    else:
        print(f"{BAD} ① 外网不可达（连 baidu.com 都失败：{err}）")
        print("        含义：不是书生的问题，是你这台电脑整体连不上外网。")
        internet_ok = False
        problems.append("整机无法访问外网")

    # ------------------------------------------------------------------ ② 环境变量代理
    envs = env_proxies()
    if envs:
        print(f"{WARN} ② 检测到环境变量代理（脚本的请求会走它）：")
        for k, v in envs.items():
            print(f"        {k} = {v}")
        hints.append("环境变量里有代理，若代理不通，请临时清掉再跑：unset https_proxy http_proxy all_proxy")
    else:
        print(f"{OK} ② 环境变量里没有代理设置（请求会直连）")

    # ------------------------------------------------------------------ ③ 系统代理
    prox = macos_system_proxy()
    if prox:
        enabled = {k: v for k, v in prox.items() if k.endswith("Enable") and v == "1"}
        if enabled:
            print(f"{WARN} ③ macOS 系统代理是开着的：{', '.join(enabled)}")
            for k in ("HTTPProxy", "HTTPSProxy", "SOCKSProxy"):
                if k in prox:
                    print(f"        {k} = {prox[k]}:{prox.get(k + 'Port', '?')}")
            hints.append("如果你在用 Clash / Surge / 小火箭等软件，先把它关掉再跑一次——"
                         "它对国内域名的规则常常是错的")
        else:
            print(f"{OK} ③ macOS 系统代理未启用")
    else:
        print(f"{INFO} ③ 未读到 macOS 系统代理信息（非 macOS 或读取失败，可忽略）")

    # ------------------------------------------------------------------ ④ DNS
    try:
        infos = socket.getaddrinfo(TARGET_HOST, 443, proto=socket.IPPROTO_TCP)
        ips = sorted({i[4][0] for i in infos})
        print(f"{OK} ④ DNS 解析成功：{TARGET_HOST} → {', '.join(ips[:4])}"
              + (f"（共 {len(ips)} 个）" if len(ips) > 4 else ""))
        dns_ok = True
    except Exception as exc:                     # noqa: BLE001
        print(f"{BAD} ④ DNS 解析失败：{exc}")
        print("        含义：域名换不成 IP，通常是被网络劫持或 DNS 服务器故障。")
        dns_ok = False
        problems.append("DNS 解析失败")

    # ------------------------------------------------------------------ ⑤ TCP 443
    tcp_ok = False
    if dns_ok:
        t0 = time.monotonic()
        try:
            with socket.create_connection((TARGET_HOST, 443), timeout=8):
                print(f"{OK} ⑤ TCP 443 端口连接成功（{time.monotonic() - t0:.2f}s）")
            tcp_ok = True
        except Exception as exc:                 # noqa: BLE001
            print(f"{BAD} ⑤ TCP 443 连不上：{exc}")
            problems.append("443 端口被挡住（防火墙 / 代理 / 网络策略）")

    # ------------------------------------------------------------------ ⑥ HTTPS
    https_ok = False
    if tcp_ok:
        code, cost, err = try_once(TARGET_URL, timeout=20, use_proxy=not force_no_proxy)
        if code:
            print(f"{OK} ⑥ HTTPS 请求成功：HTTP {code}（{cost:.2f}s）")
            if code == 401:
                print("        401 = 服务器回话了、只是没带密钥 —— 这正是我们想看到的结果。")
            https_ok = True
        else:
            print(f"{BAD} ⑥ HTTPS 请求失败：{err}")
            print(f"        注意：TCP 通了但 HTTPS 没通，通常是 TLS 被劫持或证书校验被代理打断。")
            problems.append("HTTPS 层失败（TLS/证书环节）")

    # ------------------------------------------------------------------ ⑦ 绕代理对照
    if (not https_ok) and tcp_ok:
        print()
        print("→ 再试一次：强制绕过所有代理（直连）")
        code2, cost2, err2 = try_once(TARGET_URL, timeout=20, use_proxy=False)
        if code2:
            print(f"{OK}    直连成功：HTTP {code2}（{cost2:.2f}s）")
            print("      结论：网络本身没问题，是代理把它挡住了。")
            hints.append("关掉代理软件，或把 chat.intern-ai.org.cn 加入直连（绕过）名单")
        else:
            print(f"{BAD}    直连也失败：{err2}")

    # ------------------------------------------------------------------ 结论
    hr("结论")
    if https_ok:
        print(f"{OK} 网络完全正常，可以放心跑 setup_key.py 了。")
        print()
        print("下一步：")
        print("  cd /Users/fz/WorkBuddy/2026-10-09-19-08-20/output/neurobloom")
        print("  python3 setup_key.py")
    else:
        print(f"{BAD} 到书生的链路没走通，原因按可能性排序：")
        for i, p in enumerate(problems or ["未知"], 1):
            print(f"  {i}. {p}")
        if hints:
            print()
            print("按这个顺序试：")
            for i, h in enumerate(hints, 1):
                print(f"  {i}. {h}")
        print()
        print("最后的兜底办法：关掉电脑上所有代理/VPN 软件，改用手机热点，再跑一次本脚本。")
    print()


if __name__ == "__main__":
    main()
