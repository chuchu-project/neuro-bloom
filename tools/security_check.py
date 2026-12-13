#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NeuroBloom 网安边界自检（零第三方依赖，只读，不改任何文件）。

分两部分：
  静态  读源码与配置，确认默认收窄、CORS 不再 '*'、数据目录不入库；
  运行时 若桥接在跑，实际发请求核对 /privacy、来源校验、CORS、目录权限。

用法：
    python3 tools/security_check.py
    python3 tools/security_check.py --bridge http://127.0.0.1:8765
退出码：0 = 无 FAIL（允许 SKIP/WARN），1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "bridge" / "server.py"
GITIGNORE = ROOT / ".gitignore"

RESULTS: list[tuple[str, str, str]] = []


def add(level: str, title: str, detail: str = "") -> None:
    RESULTS.append((level, title, detail))


def get(url: str, headers: dict | None = None, timeout: float = 3.0):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:  # noqa: BLE001
        return 0, {}, str(e).encode()


def static_checks() -> None:
    src = SERVER.read_text(encoding="utf-8")

    m = re.search(r'^HOST\s*=\s*os\.getenv\("BRIDGE_HOST",\s*"([^"]+)"\)', src, re.M)
    host = m.group(1) if m else "?"
    if host in ("127.0.0.1", "localhost", "::1"):
        add("PASS", "默认只监听回环", f"BRIDGE_HOST 默认 {host}，跨机须显式 BRIDGE_HOST=0.0.0.0")
    else:
        add("FAIL", "默认只监听回环", f"默认值是 {host}，等于默认对局域网开放")

    if '("Access-Control-Allow-Origin", "*")' in src:
        add("FAIL", "CORS 不再通配", "源码里仍有 Access-Control-Allow-Origin: *")
    elif "def _cors(" in src and src.count("*_cors(request)") >= 10:
        add("PASS", "CORS 不再通配", f"{src.count('*_cors(request)')} 处改为回显合法来源")
    else:
        add("FAIL", "CORS 不再通配", "_cors 未统一接管响应头")

    if "def _firewall(" in src and "_firewall(connection, request)" in src:
        add("PASS", "统一入口防火墙", "process_request 首个动作即 _firewall，覆盖 HTTP 与 WS 握手")
    else:
        add("FAIL", "统一入口防火墙", "找不到 _firewall 或未接在 process_request 开头")

    need = {"/follow.csv", "/control/start", "/control/stop", "/control/restart",
            "/device/connect", "/users", "/users/active"}
    block = re.search(r"TOKEN_PATHS\s*=\s*\{(.*?)\}", src, re.S)
    found = set(re.findall(r'"(/[^"]+)"', block.group(1))) if block else set()
    if need <= found:
        add("PASS", "导出与管理接口可上口令", f"BRIDGE_TOKEN 覆盖 {len(found)} 个接口")
    else:
        add("FAIL", "导出与管理接口可上口令", f"缺 {sorted(need - found)}")

    if "def _harden_data_dirs(" in src and "0o700" in src and "0o600" in src:
        add("PASS", "数据目录权限加固", "启动时 700/600，量表写入再置 600")
    else:
        add("FAIL", "数据目录权限加固", "找不到 _harden_data_dirs 或 700/600")

    if "def privacy_snapshot(" in src:
        add("PASS", "防护自查接口", "/privacy 只回配置、不含个人数据")
    else:
        add("FAIL", "防护自查接口", "找不到 privacy_snapshot")

    gi = GITIGNORE.read_text(encoding="utf-8") if GITIGNORE.exists() else ""
    missing = [x for x in (".env", "sessions/", ".data/", "*.jsonl") if x not in gi]
    if missing:
        add("FAIL", "数据不入库", f".gitignore 缺 {missing}")
    else:
        add("PASS", "数据不入库", ".env / sessions / .data / *.jsonl 均已排除")


def perm_checks() -> None:
    for rel in ("sessions", ".data"):
        d = ROOT / rel
        if not d.exists():
            add("SKIP", f"目录权限 {rel}", "目录不存在（尚未产生数据，正常）")
            continue
        mode = stat.S_IMODE(d.stat().st_mode)
        if mode & 0o077:
            add("WARN", f"目录权限 {rel}", f"当前 {oct(mode)}，同机其他账号可读；启动桥接后会自动收紧为 700")
        else:
            add("PASS", f"目录权限 {rel}", f"{oct(mode)}，仅当前用户可访问")
    f = ROOT / "sessions" / "scales.jsonl"
    if f.exists():
        mode = stat.S_IMODE(f.stat().st_mode)
        if mode & 0o077:
            add("WARN", "量表文件权限", f"当前 {oct(mode)}；启动桥接后自动收紧为 600")
        else:
            add("PASS", "量表文件权限", f"{oct(mode)}")


def runtime_checks(bridge: str) -> None:
    status, _, body = get(f"{bridge}/privacy")
    if status == 0:
        add("SKIP", "运行时检查", f"桥接未启动（{bridge}），只完成静态检查")
        return
    if status != 200:
        add("FAIL", "/privacy 可达", f"HTTP {status}")
        return
    try:
        cfg = json.loads(body)
    except Exception as e:  # noqa: BLE001
        add("FAIL", "/privacy 返回 JSON", str(e))
        return
    add("PASS", "/privacy 可达", f"监听 {cfg.get('listen')}，白名单 {cfg.get('allow_from') or '仅本机'}")
    if cfg.get("loopback_only"):
        add("PASS", "当前监听边界", "仅回环，局域网无法连上")
    else:
        add("WARN", "当前监听边界", f"监听 {cfg.get('listen')}，依赖 BRIDGE_ALLOW_FROM 白名单")
    # 按「键名」判而不是子串：token_paths 里有 "/users" 这个字符串，
    # 但它只是接口名，不是使用者名单，子串匹配会误报。
    def keys_of(obj) -> set:
        if isinstance(obj, dict):
            out = set(obj.keys())
            for v in obj.values():
                out |= keys_of(v)
            return out
        if isinstance(obj, list):
            out: set = set()
            for v in obj:
                out |= keys_of(v)
            return out
        return set()

    forbidden = {"scores", "phq2", "phq9", "gad7", "record", "history",
                 "pid", "answers", "items", "users"}
    leaked = sorted(keys_of(cfg) & forbidden)
    if leaked:
        add("FAIL", "/privacy 不含个人数据", f"响应里出现数据键 {leaked}")
    else:
        add("PASS", "/privacy 不含个人数据", "只有防护配置，无任何数据键")

    for path in ("/status", "/scales", "/trend", "/risk"):
        s2, _, _ = get(f"{bridge}{path}")
        if s2 == 200:
            add("PASS", f"本机 {path} 正常", "正常运营未受影响")
        elif s2 in (401, 403):
            add("FAIL", f"本机 {path} 正常", f"HTTP {s2}：本机被自己拦了")
        else:
            add("WARN", f"本机 {path}", f"HTTP {s2}")

    s3, h3, _ = get(f"{bridge}/scales", {"Origin": "https://evil.example.com"})
    if h3.get("Access-Control-Allow-Origin"):
        add("FAIL", "非法来源无 CORS", f"仍返回 {h3.get('Access-Control-Allow-Origin')}")
    else:
        add("PASS", "非法来源无 CORS", "evil.example.com 不下发跨源头，浏览器会拦住读取")

    s4, h4, _ = get(f"{bridge}/scales", {"Origin": "http://127.0.0.1:8877"})
    if s4 == 200 and h4.get("Access-Control-Allow-Origin") == "http://127.0.0.1:8877":
        add("PASS", "合法来源 CORS 回显", "本机控制台跨源读取仍可用")
    else:
        add("FAIL", "合法来源 CORS 回显", f"HTTP {s4}, 头 {h4.get('Access-Control-Allow-Origin')}")

    # 只有当服务确实监听外部网卡时，才测"局域网 IP 被防火墙拦"
    ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
    except Exception:  # noqa: BLE001
        pass
    if ip and not cfg.get("loopback_only"):
        s5, _, b5 = get(f"http://{ip}:{bridge.rsplit(':', 1)[-1]}/follow.csv")
        if s5 in (401, 403):
            add("PASS", "局域网来源被拦", f"本机内网 IP {ip} 访问导出 → HTTP {s5}")
        else:
            add("FAIL", "局域网来源被拦", f"HTTP {s5}：{b5[:120]!r}")
    else:
        add("SKIP", "局域网来源被拦", "服务只听回环，外部网卡本来就连不上（第一层已生效）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bridge", default=os.getenv("NB_BRIDGE", "http://127.0.0.1:8765"))
    args = ap.parse_args()
    static_checks()
    perm_checks()
    runtime_checks(args.bridge.rstrip("/"))

    icon = {"PASS": "✅", "FAIL": "❌", "WARN": "⚠️ ", "SKIP": "⏭ "}
    print("=" * 66)
    print("NeuroBloom 网安边界自检")
    print("=" * 66)
    for lv, title, detail in RESULTS:
        print(f"{icon.get(lv, '?')} [{lv:<4}] {title}" + (f" — {detail}" if detail else ""))
    cnt = {lv: sum(1 for r in RESULTS if r[0] == lv) for lv in icon}
    print("-" * 66)
    print(f"PASS {cnt['PASS']} · WARN {cnt['WARN']} · SKIP {cnt['SKIP']} · FAIL {cnt['FAIL']}")
    return 1 if cnt["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
