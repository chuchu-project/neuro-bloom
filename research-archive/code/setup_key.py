"""书生 API 开通向导：粘贴一次密钥，自动完成配置 + 验证。

用法
----
    cd output/neurobloom

    python3 setup_key.py            # 交互式：粘贴密钥 → 写入 .env → 自动验证（推荐）
    python3 setup_key.py --check    # 只验证当前配置，不修改任何文件
    python3 setup_key.py --show     # 看当前配置了什么（密钥自动打码）
    python3 setup_key.py --quick    # 只测连通性，跳过工具调用与时序核实

它做了三件事
-----------
    ① 把密钥写进 .env 并把文件权限设成 600（仅本人可读）
    ② 自己加载 .env，所以你不必再记得 source 那一步
    ③ 立刻验证连通性，并顺手把"三项核实"做完（工具调用 / 时序输入 / 模型字段）

安全约定
-------
    · 密钥不回显、不进 shell 历史
    · 只写进 .env，而 .env 已被 .gitignore 覆盖，永远不会提交
    · 只写进本机文件，不上传任何地方
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import stat
from pathlib import Path

import config
import smoke_test

ENV_PATH = config.ROOT / ".env"


# ---------------------------------------------------------------- .env 读写

def load_env(path: Path) -> dict[str, str]:
    """把 .env 读进环境变量（不覆盖已存在的，命令行 export 优先）。"""
    if not path.exists():
        return {}
    loaded: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v:
            loaded[k] = v
            os.environ.setdefault(k, v)
    return loaded


def write_env(path: Path, key: str) -> None:
    """更新 .env 里的 INTERN_API_KEY（其余行原样保留），并把权限收紧到 600。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out: list[str] = []
    replaced = False
    for line in lines:
        if re.match(r"^\s*INTERN_API_KEY\s*=", line):
            out.append(f"INTERN_API_KEY={key}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append("# 书生·浦语 API Token（由 setup_key.py 写入，本文件永不提交）")
        out.append(f"INTERN_API_KEY={key}")
    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)   # 600：只有你自己能读
    except OSError:
        pass


def clean_key(raw: str) -> str:
    """粘贴时很容易带上零宽字符、引号、Bearer 前缀，这里统一清掉。"""
    s = raw.strip()
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"^bearer\s+", "", s, flags=re.IGNORECASE)
    return s.strip().strip('"').strip("'").strip()


def mask(key: str) -> str:
    if len(key) <= 12:
        return "*" * len(key)
    return f"{key[:6]}……{key[-4:]}（共 {len(key)} 字符）"


# ---------------------------------------------------------------- 验证

def verify(deep: bool = True) -> bool:
    p = config.PROVIDERS[config.ACTIVE_PROVIDER]
    key = os.getenv(p["api_key_env"], "").strip()

    print(f"供应商   ：{p['label']}")
    print(f"接口     ：{p['base_url']}")
    print(f"模型     ：{p['model']}")
    print(f"凭据     ：{mask(key) if key else '❌ 没找到'}")
    print("-" * 74)

    if not key:
        print(f"[未通过] 凭据缺失：环境变量 {p['api_key_env']} 是空的。")
        print(f"         重新运行 python3 setup_key.py 粘贴一次即可。")
        return False

    results: dict[str, str] = {}

    # ① 最小连通性 —— 这是"指定基座模型"门槛的判定线
    data, err, ms = smoke_test.post_json(
        [{"role": "user", "content": "请只回答四个字：连接成功"}], max_tokens=32
    )
    if err:
        print(f"[未通过] ① 最小连通性：{err}（{ms} ms）")
        print()
        _explain_failure(err)
        return False

    content = (data or {}).get("choices", [{}])[0].get("message", {}).get("content", "")
    actual_model = (data or {}).get("model")
    usage = (data or {}).get("usage", {})
    print(f"[通过]   ① 最小连通性｜{ms} ms")
    print(f"         模型回答：{content!r}")
    print(f"         实际模型字段：{actual_model}｜用量：{usage}")
    print("         → 结论：指定基座模型这条路走得通，方案里可以放心写。")
    results["连通性"] = f"通过（{ms} ms，实际模型 {actual_model}）"
    print()

    if not deep:
        _tail(results)
        return True

    # ② tool_calls —— 决定方案写"智能体编排"还是"固定顺序调用"
    tools = [{
        "type": "function",
        "function": {
            "name": "get_state",
            "description": "查询使用者当前的功能状态",
            "parameters": {"type": "object", "properties": {"label": {"type": "string"}}, "required": []},
        },
    }]
    d2, e2, ms2 = smoke_test.post_json(
        [{"role": "user", "content": "请调用 get_state 工具查询当前状态，不要直接用文字回答。"}],
        tools=tools, max_tokens=128,
    )
    if e2:
        print(f"[未通过] ② 工具调用：{e2}")
        results["工具调用"] = f"未通过（{e2[:80]}）"
    else:
        msg = (d2 or {}).get("choices", [{}])[0].get("message", {})
        calls = msg.get("tool_calls") or []
        if calls:
            print(f"[通过]   ② 工具调用｜{ms2} ms")
            print(f"         模型主动发起：{calls[0].get('function', {}).get('name')}"
                  f"（参数 {calls[0].get('function', {}).get('arguments')}）")
            print("         → 结论：可以写“模型自主编排工具”，比固定顺序调用高一档。")
            results["工具调用"] = "支持（可写智能体编排）"
        else:
            print(f"[未通过] ② 工具调用｜模型没有发起工具调用，只回了文字：{msg.get('content')!r}")
            print("         → 结论：方案先按“固定顺序调用 + 严格提示词”写，别承诺自主编排。")
            results["工具调用"] = f"不支持（回文字：{str(msg.get('content'))[:40]}）"
    print()

    # ③ 时序数值输入 —— 能否主张"EEG 直接喂模型"
    seq = [round(12 + 3 * ((i % 7) - 3) / 3, 2) for i in range(60)]
    q = (
        "下面是一段脑电 α 功率的 60 个采样点（每秒一个，相对值）：\n"
        f"{seq}\n"
        "请判断这段信号整体是上升、下降还是平稳，只回答一个词。"
    )
    d3, e3, ms3 = smoke_test.post_json([{"role": "user", "content": q}], max_tokens=64)
    if e3:
        print(f"[未通过] ③ 时序数值输入：{e3}")
        results["时序输入"] = f"未通过（{e3[:80]}）"
    else:
        ans = (d3 or {}).get("choices", [{}])[0].get("message", {}).get("content", "")
        print(f"[完成]   ③ 时序数值输入｜{ms3} ms｜模型回答：{ans!r}")
        print("         注意：能读懂数值序列 ≠ 原生时序模态。方案里仍按")
        print("         “本地判状态 → 文本传结果”写，除非拿到官方时序输入格式说明。")
        results["时序输入"] = f"能读懂数值序列（回答 {ans!r}）"
    print()

    _tail(results)
    return True


def _explain_failure(err: str) -> None:
    low = err.lower()
    if "token expired" in low or "a0211" in low:
        print("可能原因：这个 Token 已过期或被撤销（书生的错误码 A0211）。")
        print("         到 chat.intern-ai.org.cn 的「API 管理」删掉旧的，重新创建一个。")
    elif "401" in err or "unauthor" in low or "invalid" in low:
        print("可能原因：密钥不正确，或复制时多带了空格/换行。")
        print("         重新运行 python3 setup_key.py 粘贴一次；先删掉旧 Token 再新建一个更稳。")
    elif "429" in err:
        print("可能原因：撞到免费档限流（10 RPM / 5000 TPM）。")
        print("         这不是 bug —— 等 1 分钟再试即可；也正说明冷却时间必须保留。")
    elif "404" in err:
        print("可能原因：模型名不对。改 config.py 里 intern 的 model 字段即可。")
    elif "timeout" in low or "timed out" in low:
        print("可能原因：请求超时，多数是本地网络到公网不通或太慢。")
        print("         先看：浏览器能不能打开 https://chat.intern-ai.org.cn")
        print("         能打开 → 网络没问题，等几秒重试；打不开 → 换手机热点再试。")
    elif ("env" in low or "urlopen" in low or "unreachable" in low
          or "getaddrinfo" in low or "nodename" in low):
        print("可能原因：网络层不可达，本机连不上 chat.intern-ai.org.cn。")
        print("         注意：这跟校园网没有关系 —— 书生是公网服务，")
        print("         家里宽带、手机热点、任何能上外网的网络都可以。")
        print("         校园网/办公网反而经常因为代理或防火墙把请求挡住，")
        print("         最快的排查办法是：关掉 WiFi 用手机热点跑一次。")
    else:
        print("把上面这行完整报错发给队友一起看；或者先跑 --check 再看一次。")


def _tail(results: dict[str, str]) -> None:
    print("=" * 74)
    print("验证结论（可直接回填执行计划的 A2 一行）")
    print("=" * 74)
    for k, v in results.items():
        print(f"  {k:8s}：{v}")
    print("-" * 74)
    print("下一步：")
    print("  ① 用真模型跑一次闭环   python3 app_loop.py --minutes 2 --tick 15")
    print("  ② 确认降级档位变成 0   python3 init_db.py --sql "
          "\"SELECT degrade_level, COUNT(*) FROM intervention GROUP BY degrade_level\"")
    print("     （0 = 大模型直出，2 = 模板兜底。档位从 2 变 0，就是降级链能自动切换的铁证）")
    print("  ③ 把上面的结论发一份给队友 —— 第②项决定方案第 3 章怎么写")


# ---------------------------------------------------------------- 入口

def show_config() -> None:
    cfg = load_env(ENV_PATH)
    p = config.PROVIDERS[config.ACTIVE_PROVIDER]
    print("=" * 74)
    print(f"配置文件：{ENV_PATH}    {'存在' if ENV_PATH.exists() else '不存在'}")
    if ENV_PATH.exists():
        mode = ENV_PATH.stat().st_mode & 0o777
        print(f"文件权限：{oct(mode)}    {'✅ 仅本人可读' if mode == 0o600 else '⚠️ 建议收紧到 600'}")
    print("-" * 74)
    for name, prov in config.PROVIDERS.items():
        val = os.getenv(prov["api_key_env"], "").strip()
        mark = "✅ 已配置" if val else ("（不需要）" if prov.get("optional_key") else "❌ 未配置")
        shown = f"  {mask(val)}" if val else ""
        print(f"  {name:8s} {prov['api_key_env']:18s} {mark}{shown}")
    print(f"  当前生效供应商：{config.ACTIVE_PROVIDER}（{config.PROVIDERS[config.ACTIVE_PROVIDER]['model']}）")
    print(f"  身份标识：{config.CLIENT_ID}    强制离线：{config.FORCE_OFFLINE}")
    print("=" * 74)


def main() -> None:
    ap = argparse.ArgumentParser(description="书生 API 开通向导")
    ap.add_argument("--check", action="store_true", help="只验证，不修改任何文件")
    ap.add_argument("--show", action="store_true", help="查看当前配置（密钥打码）")
    ap.add_argument("--quick", action="store_true", help="只做最小连通性测试")
    args = ap.parse_args()

    load_env(ENV_PATH)

    if args.show:
        show_config()
        return

    if args.check:
        print("=" * 74)
        print("检查当前配置（不修改任何文件）")
        print("=" * 74)
        verify(deep=not args.quick)
        return

    # ---- 交互式配置
    print("=" * 74)
    print("书生·浦语 API 开通向导")
    print("=" * 74)
    print("密钥从哪来：chat.intern-ai.org.cn → 登录 → 「API 管理」→ 创建 API Token")
    print("会存到哪  ：" + str(ENV_PATH) + "（权限设 600，仅本人可读）")
    print("不会去哪  ：不进代码、不进 git（.env 已被 .gitignore 覆盖）、不上传任何地方")
    print("-" * 74)

    current = os.getenv("INTERN_API_KEY", "").strip()
    if current:
        print(f"检测到已有配置：{mask(current)}")
        try:
            answer = input("要换一个新的吗？[y/N] ").strip().lower()
        except EOFError:
            answer = "n"
        if answer != "y":
            print("保持原配置，直接验证。\n")
            verify(deep=not args.quick)
            return
        print()

    preset = os.getenv("NB_SETUP_KEY", "").strip()
    if preset:
        raw = preset
        print("（检测到 NB_SETUP_KEY，跳过交互输入）")
    else:
        try:
            raw = getpass.getpass("请粘贴你的 API Token，然后回车（输入时不回显）：")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消，未做任何修改。")
            return

    key = clean_key(raw)
    if not key:
        print("❌ 没读到内容，已取消。")
        return
    if len(key) < 20:
        print(f"⚠️  这串只有 {len(key)} 个字符，通常密钥会更长。按你粘贴的存下去了，"
              "如果验证失败就重来一次。")

    print(f"\n将写入：{mask(key)}")
    if not preset:
        try:
            if input("确认？[Y/n] ").strip().lower() == "n":
                print("已取消，未做任何修改。")
                return
        except EOFError:
            pass

    write_env(ENV_PATH, key)
    # 同步进当前进程，否则这次验证会读不到刚写的值
    os.environ["INTERN_API_KEY"] = key
    print(f"✅ 已写入 {ENV_PATH}（权限 600）\n")
    print("=" * 74)
    print("立即验证")
    print("=" * 74)
    verify(deep=not args.quick)


if __name__ == "__main__":
    main()
