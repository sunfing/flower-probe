# Flower Probe · 项目级 Agent 规范（AGENTS.md）

> 本文件记录项目长期稳定的目录结构、核心设计约定、单一纯净镜像与 GHCR 自动发布规范、双 Agent 协作边界与接口契约。
> 本机私有运维备忘（宿主机信息、本地归档路径等）存放于未入库的 `AGENTS.local.md`（若存在则按需读取，严禁写入本文件或提交入库）。

---

## 1. 项目概览与目录结构

**Flower Probe** 是基于 **Python 3.13（纯标准库、零第三方依赖）** 的轻量 Docker 容器 + Telegram Bot + iOS Scriptable 桌面小组件套件。

```text
flower-probe/
├── .dockerignore               # 白名单策略，仅放行 probe.py 与 flower_probe/ 运行代码
├── .gitignore                  # 忽略 targets.json、AGENTS.local.md、运行态 state.json 与缓存
├── .github/workflows/
│   └── release.yml             # 打 v* 标签自动验证、构建 amd64/arm64 推送 GHCR 与发 Release
├── AGENTS.md                   # 本规范文件（公开、零私有信息）
├── README.md                   # 公开部署与使用说明
├── probe.py                    # 兼容启动入口，运行 python probe.py
├── flower_probe/               # Python 3.13 标准库应用包
│   ├── __init__.py
│   ├── app.py                  # 组装 Service 与 Bot，处理 SIGTERM/SIGINT
│   ├── config.py               # 版本、配置及环境变量解析
│   ├── state.py                # 状态兼容、原子保存、设置与排序
│   ├── administration.py       # 权限、入口与域名变更
│   ├── network.py              # AliDNS DoH、TCP 测量与并发
│   ├── discovery.py            # 入口发现和恢复
│   ├── health.py               # 滞回、非对称 EMA、IP 排序
│   ├── probing.py              # 探测编排、复核及通知事件
│   ├── stats.py                # 每日统计和热力环
│   ├── weekly.py               # 周报数据聚合
│   ├── scheduler.py            # 定时探测、发现及周报
│   ├── widget.py               # 快照脱敏、推送与只读 HTTP API
│   ├── telegram.py             # Telegram API 通信和消息分段
│   └── bot/                    # Telegram 展示与交互
│       ├── __init__.py         # Bot 装配及交互状态
│       ├── formatting.py       # 共享格式和按钮
│       ├── panels.py           # 面板、状态、设置及管理页面
│       ├── interactions.py     # 回调路由、命令及输入
│       ├── management.py       # 权限、发现和入口管理流程
│       ├── results.py          # 探测进度、结果及告警
│       └── weekly.py           # 周报排版
├── tests/                      # 标准库 unittest 离线回归测试
├── Dockerfile                  # python:3.13-slim，非 root 10001:10001，/data 持久化
├── compose.yaml                # 通用 Docker Compose 远程拉取部署模板
└── widget/
    ├── worker.js               # 方案 A：Cloudflare Worker + KV 脱敏快照中转（单文件）
    └── FlowerProbeWidget.js    # iOS Scriptable 三尺寸桌面小组件（方案 A/B 通用）
```

---

## 2. 核心设计约定（不得随意破坏）

1. **零第三方依赖**：`probe.py` 及 `flower_probe/` 仅使用 Python 3.13 标准库；容器必须保持 `python:3.13-slim`、非 root `10001:10001`、`read_only: true`、`cap_drop: [ALL]`、`security_opt: [no-new-privileges:true]`。
2. **域名发现必须走 DoH**：避免宿主机 UDP/53 透明代理劫持，始终走 AliDNS DoH + 多运营商 ECS。
3. **平等 IP 池与全端排序一致（口径 A）**：
   - IP 展示取消“主/备”，按 D 段升序固定排列，延迟最低标 `⚡ 最优`，支持 `📌 在用` 钉选；
   - `state.json["targets"]` 字典键序为唯一自定义顺序真源（支持 Bot `⚙️ 入口管理 -> ↕️ 排序` 原地 `⬆️/⬇️` 调整）；
   - 入口管理、`/status`、探测结果与小组件快照统一遵循 **状态分组优先 + 同状态组内按自定义顺序**。
4. **小组件脱敏与双通道（默认关闭）**：
   - 快照 JSON 与小组件 UI **严禁包含任何 IP、D 段、CIDR、端口、域名或用户 ID**；
   - 方案 A（Push）：`WIDGET_PUSH_URL` + `WIDGET_PUSH_TOKEN`（请求必须带自定义 `User-Agent: FlowerProbe/<version>`，避免 Cloudflare Error 1010 拦截默认 `Python-urllib` UA）；
   - 方案 B（Pull）：`WIDGET_API_LISTEN` + `WIDGET_API_TOKEN`（启用监听时强制要求非空 Token，恒定时间比对）；
   - Scriptable 避坑：
     - `req.headers` 必须先组装普通对象再**一次性整体赋值**（不能先赋值再追加属性）；
     - 界面颜色必须使用 `Color.dynamic(light, dark)` 实现 iOS 实时深浅色切换；热力条空格用中性半透明灰 `new Color("#8E8E93", 0.22)`；
     - 多行列表入口名（Small / Medium）**禁止设置 `minimumScaleFactor`**，防止 SwiftUI `VStack` 产生自上而下渐进字号压缩。
5. **Compose 键位排版顺序**：`image` → `pull_policy` → `container_name` → `restart` → `init` → `network_mode` → `volumes` → `environment` → `cap_drop` → `read_only` → `security_opt`。

---

## 3. 单一纯净镜像与 GHCR 自动发布规范

- **单一纯净多架构镜像**：项目不再区分“自用镜像”与“公开镜像”，统一使用 `ghcr.io/sunfing/flower-probe:<ver>`（同时包含 `linux/amd64` 与 `linux/arm64`）。
- **零私有文件入镜像**：`Dockerfile` 仅复制 `probe.py` 与 `flower_probe/`，`.dockerignore` 采取默认全拒白名单策略；当 `/app/targets.json` 不存在时自动初始化空入口 `{}`。新增 `flower_probe/` 下的 `.py` 文件时，须同步将其加入 `.dockerignore` 白名单。
- **配置外置与 Bot 热管理**：
  - 仅当 `state.json` 的 `settings` 缺少 `candidate_ports` 时，才读取 `PROBE_CANDIDATE_PORTS` 初始化并落盘（默认 `[443]`）；部署后可通过 Bot `🌐 域名与发现管理 -> 🔌 候选端口` 调用 `Service.update_candidate_ports(raw_or_ports)` 热改并原子保存（1–16 个端口，1–65535，按首次出现顺序去重）。
  - `PROBE_DEFAULT_DOMAINS` 缺省为空，仅在状态缺少 `domains` 字段时初始化；`PROBE_SOURCE_IP` 缺省为 `0.0.0.0`。示例文案统一使用 `entry.example.com` / `NODE1` / `203.0.113.0/24` / `443` / `节点一`。严禁将私有值写回源码、模板或文档。
- **自动发布流水线（`.github/workflows/release.yml`）**：
  - 发版前同步更新 `flower_probe/config.py`（`APP_VERSION`）、`compose.yaml`（`image` 标签）、`widget/worker.js` 与 `widget/FlowerProbeWidget.js` 头部版本注释；
  - 推送 `v<ver>` 标签触发 CI：校验版本一致 → Python 3.13 编译与 `unittest` → Node 校验 `worker.js`（含 GET/HEAD）与 `FlowerProbeWidget.js` → 校验真实 Docker 构建上下文与零私有残留 → 推送 `amd64/arm64` 多架构镜像至 GHCR → 自动创建 GitHub Release 并附带 `widget/worker.js` 与 `widget/FlowerProbeWidget.js`。

---

## 4. 本地最小充分验证命令

- **Python 语法检查**：PowerShell 下执行 `python -m py_compile probe.py (Get-ChildItem flower_probe,tests -Recurse -Filter *.py -File).FullName`。
- **后端单测**：使用 Python 3.13 执行 `python -m unittest discover -s tests`，覆盖配置、状态兼容与写盘失败、无 `targets.json` 首次启动、探测和 EMA、排序、日统计及周报、热力环（保留 36h，输出 24h）、快照脱敏、HTTP API 和停机。
- **JS 与 Worker 校验（Node）**：校验 `widget/worker.js` 模块语法及 GET/HEAD 响应（所有 HEAD 均不得返回正文），以及 `widget/FlowerProbeWidget.js` 异步语法解析。
- 测试须使用合成数据、临时状态路径和本机随机端口，不访问外部服务或生产状态。

---

## 5. 双 Agent 协作边界与接口契约

本项目采用 **Codex（GPT 系列，负责后端与工程底座）+ Antigravity（负责前端小组件与交互体验）** 的串行分工模式。

### 5.1 文件所有权与协作纪律

| 角色 | 默认所有权范围 | 典型职责 |
| --- | --- | --- |
| **后端（Codex）** | `probe.py`、`flower_probe/*.py`、`tests/`、`widget/worker.js`、`Dockerfile`、`compose.yaml`、`.dockerignore`、`.github/workflows/` | 模块化拆分、探测/EMA/滞回算法、并发与优雅停机、配置外置化、纯标准库 `unittest`、接口与 CI 发布流水线 |
| **前端与交互（Antigravity）** | `widget/FlowerProbeWidget.js`、`flower_probe/bot/*.py`（UI 文案、信息层级与按钮动线）、后续 Web 预览/面板 UI | iOS Scriptable 三尺寸视觉与动效打磨、Telegram 交互观感优化、跨端视觉体验一致性与浏览器联调 |

- **串行交接，绝不并发写入同一文件**：每次跨 Agent 交接前须保持 `git status` 干净或明确说明未提交范围；按完整任务单元提交 commit，便于另一端用 `git diff` 核查与交叉 review。
- **模块边界**：`app.py` 组装后端与 Bot。前端通过 `self.core` 读取当前状态并调用后端操作，禁止缓存可能被整体替换的状态字典。保持历史按钮的 `callback_data` 兼容。后端通过 `self.bot` 交付展示数据，算法和状态模块不导入 Bot。
- **契约变更须同步**：修改下方 Snapshot Schema 或排序口径前，必须先更新本节契约并明确通知另一端同步适配。

### 5.2 Snapshot JSON 契约（`schema: 1`，冻结基线）

容器 `build_widget_snapshot()` 输出、Worker 中转存储与 Scriptable 小组件消费严格共用以下脱敏结构：

```json
{
  "schema": 1,
  "app": "flower-probe",
  "version": "1.7.0",
  "updated_at": 1766700000,
  "updated_at_iso": "2026-12-26T00:00:00+08:00",
  "fast_interval": 300,
  "full_interval": 1800,
  "next_fast_at": 1766700300,
  "received_at": 1766700001,
  "summary": {
    "online": 3,
    "degraded": 1,
    "offline": 0,
    "disabled": 0,
    "total": 4
  },
  "targets": [
    {
      "label": "NODE1",
      "name": "节点一",
      "display_name": "节点一",
      "status": "online",
      "best_ms": 18.5,
      "baseline_ms": 17.8,
      "delta_pct": 3.9,
      "online_ips": 4,
      "incident_sec": 0,
      "reason": "",
      "ring24h": "----gggggggggggggggggggg",
      "probed_at": 1766700000
    }
  ]
}
```

- **字段与枚举约束**：
  - `received_at` 仅由方案 A 的 `widget/worker.js` 在写入 KV 时补充，方案 B 直连可能不含该字段；前端须将其视为可选字段。
  - `targets` 仅包含 `enabled != false` 的入口；`status` 允许值：`online` / `degraded` / `unstable` / `pending` / `error` / `offline`。
  - `best_ms`、`baseline_ms`、`delta_pct`、`next_fast_at` 允许为 `null`；`ring24h` 固定 24 字符，每小时取最差状态，字符集为 `g`（正常）/ `y`（波动）/ `r`（离线）/ `-`（无样本）。
- **排序口径 A（后端排好、前端直出）**：
  - 按状态优先级 `online (0) → degraded (1) → unstable (2) → pending (3) → error (4) → offline (5)` 分组；同组内严格按 `state.json["targets"]` 字典键序排列（兜底按 `label` 升序）。
  - 前端（Scriptable）除“连续离线 ≥ 阈值折叠到底部”外，**不得重新打乱同组顺序**。
- **HTTP 通道契约（方案 A / B 通用）**：
  - `GET / HEAD /healthz`：无需鉴权，返回健康 JSON（`HEAD` 不返回响应体）。
  - `GET / HEAD /api/status`（及 `/`）：通过 `Authorization: Bearer <token>` 或 `?token=<token>` 恒定时间鉴权，返回快照 JSON，`Cache-Control: no-store`。
  - `POST / PUT /api/push`（仅方案 A Worker）：`PUSH_TOKEN` 恒定时间鉴权，body ≤ 65536 bytes，校验 `app === "flower-probe"` 与 `Array.isArray(targets)`，容器请求须带 `User-Agent: FlowerProbe/<version>`。
- **绝对脱敏红线**：快照 JSON（含 `reason`、`display_name`）与小组件 UI **严禁出现任何 IP、D 段、CIDR、端口、域名、Token 或 Telegram 用户/群组 ID**；后端单测与发版扫描均须对此持续断言。
