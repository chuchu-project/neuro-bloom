"""NeuroBloom 本地大模型网关（团队共用一个 Key 时用）。

解决的问题
----------
书生免费档是 10 RPM / 5000 TPM，且额度按月重置在一份账号上。
两个人如果各自直接打 API，会有三个麻烦：
    ① 凭据要互相传递（截图发微信 = 留痕，误提交 git = 泄露）
    ② 同时跑脚本必然撞 429，还分不清是谁撞的
    ③ 每人各自记一套调用日志，出问题没法对齐时间线

这个网关把上面三件事一次收掉：
    ① Key 只留在持网关上那台机器，另一台机器上不需要任何凭据
    ② 所有上游调用经一个滑动窗口排队，从根上不撞 429
    ③ 谁在什么时候调了什么，集中记到一个 jsonl 里

它就是一个 OpenAI 兼容接口，所以队友那边只需要把
NB_PROVIDER 设成 local、NB_GATEWAY_URL 指向本机即可，代码零改动。

用法
----
    # 持 Key 的一方（你要先配好 INTERN_API_KEY）
    python3 gateway.py                       # 默认只监听本机
    python3 gateway.py --host 0.0.0.0        # 要让队友连，必须改成 0.0.0.0
    python3 gateway.py --port 8787 --max-rpm 8 --token 我们宿舍的口令

    # 队友那边（在 .env 里）
    NB_PROVIDER=local
    NB_GATEWAY_URL=http://192.168.1.23:8787/v1
    NB_GATEWAY_TOKEN=我们宿舍的口令

    # 验证
    curl http://127.0.0.1:8787/healthz
    curl http://127.0.0.1:8787/stats

隐私说明：日志只记"谁、什么时候、多大、多快、成功没"，不记提示词与生成正文。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config


# ------------------------------------------------------------------ 限流

class RateLimiter:
    """滑动窗口限流 + 串行放行。

    为什么不只限流还要串行：10 RPM 保证的是"每分钟次数"，挡不住两个人
    在同一毫秒各发一个请求造成的瞬时并发，而免费档对瞬时并发更敏感。
    串行放行（默认同时只允许 1 个上游请求在飞）能把这个风险消掉。
    """

    def __init__(self, max_rpm: int, max_concurrent: int = 1):
        self.max_rpm = max_rpm
        self._times: deque[float] = deque()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self.queued_total = 0
        self.rejected_total = 0

    def acquire(self, max_wait: float) -> tuple[float, float]:
        """返回 (限流等待秒数, 排队等待秒数)。超时抛 TimeoutError。"""
        deadline = time.monotonic() + max_wait

        # 第一关：每分钟次数
        t0 = time.monotonic()
        with self._cond:
            while True:
                now = time.monotonic()
                while self._times and now - self._times[0] >= 60.0:
                    self._times.popleft()
                if len(self._times) < self.max_rpm:
                    self._times.append(now)
                    break
                wait_for = 60.0 - (now - self._times[0]) + 0.05
                if now + wait_for > deadline:
                    self.rejected_total += 1
                    raise TimeoutError(f"分钟额度已满（{self.max_rpm} RPM），排队超时")
                self.queued_total += 1
                self._cond.wait(timeout=min(wait_for, 1.0))
        rate_wait = time.monotonic() - t0

        # 第二关：同时只放行 1 个（避免瞬时并发）
        remain = max(0.1, deadline - time.monotonic())
        if not self._slots.acquire(timeout=remain):
            self.rejected_total += 1
            raise TimeoutError("上游忙碌，排队超时")
        return rate_wait, time.monotonic() - t0 - rate_wait

    def release(self) -> None:
        try:
            self._slots.release()
        except ValueError:
            pass


# ------------------------------------------------------------------ 统计

class Stats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total = 0
        self.by_client: dict[str, int] = defaultdict(int)
        self.by_status: dict[str, int] = defaultdict(int)
        self.latency_ms: deque[float] = deque(maxlen=300)
        self.started_at = datetime.now()

    def record(self, client: str, status: int, latency_ms: float) -> None:
        with self._lock:
            self.total += 1
            self.by_client[client] += 1
            self.by_status[str(status)] += 1
            self.latency_ms.append(latency_ms)

    def snapshot(self, limiter: RateLimiter) -> dict:
        with self._lock:
            lat = list(self.latency_ms)
            return {
                "uptime_seconds": int((datetime.now() - self.started_at).total_seconds()),
                "total_calls": self.total,
                "by_client": dict(self.by_client),
                "by_status": dict(self.by_status),
                "avg_latency_ms": round(sum(lat) / len(lat)) if lat else None,
                "limiter": {
                    "max_rpm": limiter.max_rpm,
                    "queued_total": limiter.queued_total,
                    "rejected_total": limiter.rejected_total,
                },
            }


def append_log(entry: dict) -> None:
    """写一行 jsonl。故意不记 prompt / 正文 —— 隐私口径要跟方案一致。"""
    try:
        config.GATEWAY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(config.GATEWAY_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ HTTP

LIMITER = RateLimiter(config.GATEWAY_MAX_RPM)
STATS = Stats()
ARGS = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "NeuroBloomGateway/1.1"

    # 用自己的日志，不要 BaseHTTPRequestHandler 那套往 stderr 打
    def log_message(self, fmt: str, *args) -> None:
        pass

    # ---- 工具
    def _client_id(self) -> str:
        return (self.headers.get("X-Client") or self.client_address[0] or "unknown").strip()[:40]

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self) -> bool:
        if not ARGS.token:
            return True
        got = self.headers.get("Authorization", "")
        return got.startswith("Bearer ") and got[7:].strip() == ARGS.token

    # ---- GET
    def do_GET(self) -> None:
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/healthz":
            p = config.PROVIDERS[ARGS.upstream]
            has_key = bool(os.getenv(p["api_key_env"], "").strip())
            self._json(200, {
                "ok": True,
                "upstream": ARGS.upstream,
                "model": p["model"],
                "upstream_key_configured": has_key,
                "max_rpm": LIMITER.max_rpm,
                "auth_required": bool(ARGS.token),
                "note": "本服务仅转发已配置的上游模型，不存储提示词与生成内容",
            })
        elif path == "/stats":
            self._json(200, STATS.snapshot(LIMITER))
        elif path == "/v1/models":
            self._json(200, {
                "object": "list",
                "data": [{"id": ARGS.upstream, "object": "model", "owned_by": "neurobloom-gateway"}],
            })
        else:
            self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    # ---- POST
    def do_POST(self) -> None:
        if self.path.split("?")[0].rstrip("/") != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        if not self._auth_ok():
            self._json(401, {"error": {"message": "网关口令不正确", "type": "invalid_request_error"}})
            return

        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": {"message": "请求体不是合法 JSON"}})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": {"message": "请求体必须是 JSON 对象"}})
            return

        up = config.PROVIDERS[ARGS.upstream]
        key = os.getenv(up["api_key_env"], "").strip()
        if not key:
            self._json(503, {"error": {
                "message": f"网关未配置上游凭据：请在本机设置 {up['api_key_env']}",
                "type": "configuration_error",
            }})
            return

        # 统一模型口径：默认用上游模型的正式名，避免队友写错模型名
        payload.setdefault("model", up["model"])
        payload.setdefault("stream", True)
        stream = bool(payload.get("stream"))

        client = self._client_id()
        t0 = time.monotonic()
        rate_wait = queue_wait = 0.0
        try:
            rate_wait, queue_wait = LIMITER.acquire(ARGS.max_wait)
        except TimeoutError as exc:
            latency = (time.monotonic() - t0) * 1000
            STATS.record(client, 429, latency)
            append_log({
                "ts": datetime.now().isoformat(timespec="seconds"), "client": client,
                "status": 429, "error": str(exc), "latency_ms": round(latency),
            })
            self._json(429, {"error": {"message": str(exc), "type": "rate_limit_error",
                                       "hint": "这是网关在保护免费额度；稍后重试即可，不是 bug"}})
            return

        try:
            self._proxy(payload, stream, client, rate_wait, queue_wait, t0)
        finally:
            LIMITER.release()

    # ---- 转发
    def _proxy(self, payload: dict, stream: bool, client: str, rate_wait: float,
               queue_wait: float, t0: float) -> None:
        up = config.PROVIDERS[ARGS.upstream]
        url = up["base_url"].rstrip("/") + "/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.getenv(up['api_key_env'], '').strip()}",
                "Accept": "text/event-stream" if stream else "application/json",
                "X-Client": client,
            },
        )

        n_bytes = 0
        try:
            with urllib.request.urlopen(req, timeout=ARGS.timeout) as resp:
                ctype = resp.headers.get("Content-Type", "application/json")
                if stream:
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    while True:
                        chunk = resp.readline()
                        if not chunk:
                            break
                        n_bytes += len(chunk)
                        self._chunk(chunk)
                    self._chunk(b"")          # 结束块
                else:
                    body = resp.read()
                    n_bytes = len(body)
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            status = 200

        except urllib.error.HTTPError as exc:                  # 上游自己报的错，原样透传
            detail = exc.read()
            status = exc.code
            try:
                self.send_response(exc.code)
                self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(detail)))
                self.end_headers()
                self.wfile.write(detail)
            except (BrokenPipeError, ConnectionResetError):
                pass

        except (TimeoutError, socket.timeout) as exc:
            status = 504
            self._safe_json(504, {"error": {"message": f"上游超时：{exc}", "type": "timeout_error"}})

        except urllib.error.URLError as exc:
            status = 502
            self._safe_json(502, {"error": {"message": f"连不上上游：{exc.reason}", "type": "upstream_error"}})

        except (BrokenPipeError, ConnectionResetError):
            # 客户端（队友的脚本）中途断开：不算错误，安静收尾
            STATS.record(client, 499, (time.monotonic() - t0) * 1000)
            return

        latency = (time.monotonic() - t0) * 1000
        STATS.record(client, status, latency)
        append_log({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "client": client,
            "model": payload.get("model"),
            "stream": stream,
            "status": status,
            "latency_ms": round(latency),
            "rate_wait_ms": round(rate_wait * 1000),
            "queue_wait_ms": round(queue_wait * 1000),
            "resp_bytes": n_bytes,
            "prompt_chars": sum(len(str(m.get("content", ""))) for m in payload.get("messages", [])),
        })

    def _safe_json(self, code: int, obj: dict) -> None:
        try:
            self._json(code, obj)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _chunk(self, data: bytes) -> None:
        try:
            self.wfile.write(b"%X\r\n" % len(data))
            if data:
                self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            raise


# ------------------------------------------------------------------ 入口

def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main() -> None:
    global ARGS
    ap = argparse.ArgumentParser(description="NeuroBloom 本地大模型网关")
    ap.add_argument("--host", default=config.GATEWAY_HOST, help="监听地址；要让队友连必须用 0.0.0.0")
    ap.add_argument("--port", type=int, default=config.GATEWAY_PORT)
    ap.add_argument("--upstream", default=config.GATEWAY_UPSTREAM, choices=list(config.PROVIDERS),
                    help="网关背后真正调哪个上游")
    ap.add_argument("--max-rpm", type=int, default=config.GATEWAY_MAX_RPM)
    ap.add_argument("--max-concurrent", type=int, default=1)
    ap.add_argument("--max-wait", type=float, default=config.GATEWAY_MAX_WAIT)
    ap.add_argument("--timeout", type=float, default=config.TIMEOUT_SECONDS)
    ap.add_argument("--token", default=config.GATEWAY_TOKEN, help="访问口令；留空则不校验（仅限可信局域网）")
    ARGS = ap.parse_args()

    global LIMITER
    LIMITER = RateLimiter(ARGS.max_rpm, ARGS.max_concurrent)

    up = config.PROVIDERS[ARGS.upstream]
    has_key = bool(os.getenv(up["api_key_env"], "").strip())
    ip = lan_ip()

    print("=" * 74)
    print("NeuroBloom 本地大模型网关")
    print("=" * 74)
    print(f"上游供应商 : {up['label']}")
    print(f"上游模型   : {up['model']}")
    print(f"上游凭据   : {up['api_key_env']}  {'✅ 已配置' if has_key else '❌ 未配置 —— 现在转发会返回 503'}")
    print(f"限流       : {ARGS.max_rpm} RPM，同时 {ARGS.max_concurrent} 个并发，排队上限 {ARGS.max_wait:.0f} 秒")
    print(f"访问口令   : {'已设置' if ARGS.token else '未设置（仅限可信局域网）'}")
    print(f"调用日志   : {config.GATEWAY_LOG}")
    print("-" * 74)
    print(f"你自己用   : NB_PROVIDER=local  NB_GATEWAY_URL=http://127.0.0.1:{ARGS.port}/v1")
    if ARGS.host in ("0.0.0.0", "::"):
        print(f"队友用     : NB_PROVIDER=local  NB_GATEWAY_URL=http://{ip}:{ARGS.port}/v1"
              + (f"  NB_GATEWAY_TOKEN={ARGS.token}" if ARGS.token else ""))
    else:
        print("队友用     : 需要重启并加 --host 0.0.0.0，且两人在同一局域网")
    print(f"健康检查   : curl http://127.0.0.1:{ARGS.port}/healthz")
    print(f"调用统计   : curl http://127.0.0.1:{ARGS.port}/stats")
    print("=" * 74)

    if not has_key:
        print("⚠️  提醒：还没配上游凭据，此网关目前只会返回 503。")
        print(f"   先执行： export {up['api_key_env']}=sk-你的Token")

    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n网关已停止。累计调用统计：")
        print(json.dumps(STATS.snapshot(LIMITER), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
