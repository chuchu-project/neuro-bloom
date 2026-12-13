# 网安边界与基础隐私保护设计

> 适用范围：单机版 NeuroBloom（桥接 + 控制台 + Unity 在同一台 Mac）。
> 定位：**最基础的一层**——把"默认裸奔"改成"默认只在本机、跨机要显式授权"。
> 它不是医疗数据合规方案，不能替代伦理批件、加密存储或访问控制体系。

## 1. 为什么要加这一层

改造前的事实（2026-12-14 查证）：

- `bridge/server.py` 的 `HOST` 默认 `0.0.0.0`，即**所有网卡都接**；实测进程为 `TCP *:8765 (LISTEN)`。
- 响应头统一带 `Access-Control-Allow-Origin: *`，任何网页都能跨源读取。
- 只有 3 组写/管理接口（`/control/*`、`/device/connect`、`/users*`）校验来源必须是 `127.0.0.1`；**所有读接口一个都没挡**。
- 后果：同一 WiFi 里知道这台机器 IP 的人，浏览器打开就能拿到 `/follow.csv`（最多 500 条随访记录）、`/scales`、`/risk`、`/trend`、`/report`、`/status`，以及实时画面与 16 路波形。

代码里原本的注释写的是"只读、不含密钥，放开无风险"——**这个判断对随访量表不成立**：量表分数不是密钥，但是个人健康信息。本次把它纠正过来。

同时不能一刀切只听 `127.0.0.1`：`UnityVR/Assets/Scripts/BrainBridge.cs` 明确支持 "Quest / 另一台电脑改成 Mac 的内网 IP"，演示与后续联调有跨机需求。所以采用**两道门**：监听范围 + 应用层防火墙，只开一道不算放行。

## 2. 四层设计

| 层 | 措施 | 默认 | 解决什么 |
| --- | --- | --- | --- |
| L0 监听 | `BRIDGE_HOST` 默认 `127.0.0.1` | 开 | 局域网根本连不上 |
| L1 来源 | `_firewall()` 统一入口校验；`BRIDGE_ALLOW_FROM` 白名单（IP 或 CIDR） | 仅回环 | 跨机时不至于全网可读 |
| L2 权限 | `BRIDGE_TOKEN` 保护导出与管理接口 | 未启用 | 导出 CSV / 改状态 / 切档案需口令 |
| L3 隐私 | 数据目录 700 / 文件 600、CORS 回显合法来源、`/privacy` 自查 | 开 | 本机其他账号读不到；任意网页读不到 |

**统一入口是关键**：`websockets` 的 `process_request` 在握手前调用，返回值非 `None` 就拦下。把 `_firewall` 放在它的第一行，就同时覆盖所有 HTTP 接口**和** `/ws/video/sub`、`/ws/wave/sub` 等 WebSocket 握手，不必在二十多个路由里各写一遍，新加接口也不会漏。

CORS 从 `*` 改成 `_cors(request)` 回显：只有 `Origin` 的 host 是回环、命中 `BRIDGE_ALLOW_FROM`、或列在 `BRIDGE_ALLOW_ORIGIN` 时才下发 `Access-Control-Allow-Origin`，并附 `Vary: Origin`。控制台可能开在 8877 / 8899 等不同端口，所以按 host 判而不是写死端口。

## 3. 正常运营：零配置可用

同机部署（Unity、控制台、BDF 回放、EEG 服务都在一台 Mac）**什么都不用改**：

```bash
bash start.sh          # 或直接 python3 bridge/server.py
```

- 所有前端与 Unity 写死的地址都是 `127.0.0.1:8765`，与新的默认监听一致。
- 日常只读接口（`/scales`、`/trend`、`/risk`、`/status`、`/report`）**刻意不设口令**——配了口令却没同步改前端，随访页会直接坏掉，这是"为了安全把软件弄坏"，不做。
- 采集板 `DEVICE_CFG["ip"]` 是桥接**主动连出去**的探测，不受监听收窄影响。

启动时终端会打印边界状态，便于现场确认：

```
[bridge] 数据目录已加固 700/600：<...>
[bridge] 网安边界：监听 127.0.0.1:8765，来源白名单 （仅本机），导出/管理口令 未启用
```

## 4. 跨机接入：必须同时开两道门

Unity 在 Quest 或另一台电脑时（把 `BrainBridge.url` 改成 Mac 的内网 IP）：

```bash
BRIDGE_HOST=0.0.0.0 \
BRIDGE_ALLOW_FROM=192.168.1.20 \
BRIDGE_ALLOW_ORIGIN=http://192.168.1.20:8899 \
python3 bridge/server.py
```

- `BRIDGE_ALLOW_FROM` 支持单个 IP 与 CIDR，逗号分隔，例 `192.168.1.20,10.20.0.0/16`。
- 回环永远在白名单内，不需要写。
- 只有 `0.0.0.0` 而没有白名单：外部能连上 TCP，但 `_firewall` 一律回 `403`，数据不出去——**安全但跨机不通**，属于配置没做完。
- 若那台机器也要打开控制台网页，把它的 origin 加进 `BRIDGE_ALLOW_ORIGIN`。

## 5. 导出与管理口令（可选加固）

```bash
BRIDGE_TOKEN=换成一段随机串 python3 bridge/server.py
```

受保护的接口：`/follow.csv`、`/control/demo`、`/control/start|stop|restart`、`/device/connect`、`/users`、`/users/active`。口令走 `?token=` 或 `X-NB-Token` 请求头，用 `secrets.compare_digest` 比较（避免时序侧信道）。

未通过时返回 `401`；来源不在白名单时返回 `403`。两者都是 JSON `{"ok":false,"error":"..."}`，不泄露数据。口令只放 `.env`（已被 `.gitignore` 排除），不写进代码或提交。

## 6. 隐私设计（最基础）

- **数据落盘**：`sessions/scales.jsonl`（量表）、`sessions/<uid>/`（按人分目录）、`.data/users.json`（使用者名单）、`.data/memory.jsonl`（长周期记忆）、控制台浏览器缓存。全部是本机文件，**无云数据库、无账号体系、无云同步**（`analysis/user_store.py` 与 PRD 明确排除登录鉴权）。
- **权限**：桥接启动时对 `SESSION_DIR` 与 `.data/` 递归收紧为目录 700、文件 600；量表每次追加写后再置 600。只解决"本机其他账号读不到"。
- **不入库**：`.env`、`sessions/`、`recordings/`、`.data/`、`*.jsonl` 已被 `.gitignore` 排除，仓库公开也不带数据。AGENTS.md 隐私条款为硬约束。
- **日志**：桥接的 print 只报进程与通道状态，不打印编号、量表分数或作答内容。
- **`/privacy` 自查**：只返回防护配置（监听地址、白名单、口令是否启用、数据目录、CORS 策略），**不含使用者名单、量表作答或任何会话记录**，允许任何来源访问，便于运维排障与现场核对。
- **出网边界未变**：`agent_service` 仍按 `.env` 里有没有 `SHUSHENG_API_KEY` 决定是否出网；发出的是判定标签与 α/β 等派生指标，不是原始波形、不是量表分数、不带编号姓名。本次没有扩大也没有新增出网通道。
- **语音**：`/tts` 与 A4 语音包是本地 piper 模型 / 预合成 wav，不拿现场文本去云端合成。

## 7. 验证

```bash
python3 tools/security_check.py
```

零第三方依赖，只读不改文件。检查静态配置（默认回环、CORS 非 `*`、`_firewall` 挂载、口令覆盖、`.gitignore`）、目录权限，并在桥接运行时实测 `/privacy`、本机各接口、非法来源无 CORS、合法来源可回显、局域网来源被拦。退出码 0 = 无 FAIL。

手工复核：

```bash
curl -s http://127.0.0.1:8765/privacy
curl -s -H 'Origin: https://evil.example.com' -D - -o /dev/null http://127.0.0.1:8765/scales
```

## 8. 明确局限（不要对外说成"已合规"）

- 多使用者**只是分目录，不是权限隔离**：`user_store.py` 自述"无账号、无权限"，谁坐到这台机器前都能切换档案看记录。
- 无传输加密（本机 HTTP/WS 明文）、无静态加密、无审计日志、无知情同意流程、无数据保留与删除策略。
- 口令是单串共享口令，不是逐人鉴权；配了口令的跨机调用需要把口令放进 URL，注意别写进截图或录屏。
- 系统防火墙（macOS 应用防火墙）属于操作系统层运维动作，本设计不替代它；连公共 WiFi 时建议同时开启。
- 按 PRD，本阶段**未入组、仅有健康成人自测与合成信号**，不做诊断/治疗/处方；当前不具备给真实患者使用的合规条件。这些防护是"别把演示数据随手漏出去"，不是临床数据保护方案。

## 9. 答辩口径

被问"数据会不会泄露"时的三句话：

1. 数据全在本机文件里，没有云库、没有账号同步，仓库公开也不带数据；
2. 默认只听 `127.0.0.1`，局域网连不上；需要跨机时由来源白名单 + 导出口令两道门控制，CORS 不再对任意网页放行；
3. 这是最基础的单机防护，不是医疗合规——真要给患者用还需要加密、逐人鉴权、审计与伦理流程，当前明确不做。
