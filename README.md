# Flower Probe

Flower Probe 用 Telegram Bot 管理网络入口，定时检查 TCP 连通性，并把脱敏状态发送到 iOS 桌面小组件。仅用于你拥有或获准监测的网络。

- 支持已知 IP 快检、全段复检、AliDNS DoH 域名发现和多运营商 ECS 查询。
- 使用非对称 EMA 和滞回判定识别延迟波动，提供故障恢复通知、周报和 24 小时热力条。
- 支持入口排序、在用 IP 钉选、只读授权和群组通知。
- Python 3.13 纯标准库，使用同一个多架构镜像运行于 Linux amd64 和 arm64。镜像不带预置入口。

## 用 Docker Compose 部署

在装有 Docker Engine 和 Compose 插件的 Linux 主机上，将 [compose.yaml](compose.yaml) 保存到独立目录。在同一目录新建 `.env`，填入下列三个必填项。先向 BotFather 创建的机器人发送 `/start`，再把自己的 Telegram 数字用户 ID 填入后两项即可接收私聊通知。

```dotenv
TG_BOT_TOKEN=替换为机器人令牌
TG_ADMIN_ID=替换为管理员数字用户ID
TG_CHAT_ID=替换为通知会话ID
```

`TG_CHAT_ID` 支持多个逗号分隔的会话 ID。通知到群组时先将机器人加入群组，管理员仍填写个人用户 ID。

```sh
chmod 600 .env
sudo install -d -m 700 -o 10001 -g 10001 ./data
docker compose up -d --pull always
docker compose logs --tail 30 app
```

模板拉取 `ghcr.io/sunfing/flower-probe:1.7.0`，使用宿主机网络。容器以 `10001:10001` 运行，状态持久化到 `./data/state.json`。升级前备份数据，已有部署请沿用原数据目录挂载到 `/data`，避免误用空目录。不要公开 `.env` 或状态文件。

## 首次配置

启动后向机器人再次发送 `/start`。新部署默认没有入口，可任选一种方式添加。

1. **手动添加**。打开「入口管理 → 新增入口」，按提示提交代号、IPv4 网段、端口和可选名称，例如 `NODE1 203.0.113.0/24 443 节点一`。示例使用文档保留网段，请换成获准监测的真实网段。
2. **域名发现**。打开「域名发现 → 候选端口 → 修改候选端口」，按优先级填写 1–16 个端口，以逗号或空格分隔。返回「新增域名」，输入域名后选择「立即发现」。修改候选端口即时保存，只影响后续发现和恢复，已有入口保留自身端口。

回到控制面板选择「立即探测」，通过 `/status` 查看结果。日常可在「系统设置」中修改间隔和告警策略。

## 可选配置

以下变量可在 `.env` 中设置。更改后执行 `docker compose up -d`。Bot 中已保存的域名、候选端口及系统设置优先于初始化值。

| 变量 | 默认值及用途 |
| --- | --- |
| `PROBE_SOURCE_IP` | `0.0.0.0`，系统选择出口。多网卡时可指定本机 IPv4 地址 |
| `PROBE_CANDIDATE_PORTS` | `443`，仅在状态缺少候选端口时初始化 |
| `PROBE_DEFAULT_DOMAINS` | 空，仅在状态缺少域名列表时初始化，多个域名用逗号分隔 |
| `WIDGET_PUSH_URL`、`WIDGET_PUSH_TOKEN` | 默认关闭，方案 A 的推送地址和密钥 |
| `WIDGET_API_LISTEN`、`WIDGET_API_TOKEN` | 默认关闭，方案 B 的监听地址和只读密钥 |

如需调整容器启动参数，在 Compose 的 `environment` 中显式添加相应变量。

| 变量 | 默认值 |
| --- | --- |
| `PROBE_CONCURRENCY` | `64`，并发范围 8–128 |
| `PROBE_FAST_INTERVAL_SECONDS` | `300`，设为 `0` 关闭快检 |
| `PROBE_INTERVAL_SECONDS` | `1800`，全段探测间隔 |
| `PROBE_DISCOVER_INTERVAL_SECONDS` | `3600`，域名发现间隔 |
| `PROBE_LATENCY_PROFILE` | `balanced`，另可选 `sensitive`、`conservative`、`off` |
| `PROBE_LOSS_ALERT`、`PROBE_WEEKLY_REPORT` | 默认开启，可分别设为 `false` |
| `PROBE_IP_CHANGE_MODE` | `all`，另可选 `offline_only`、`off` |

## iOS Scriptable 小组件

从对应版本的 GitHub Release 下载脚本，或直接使用 [widget](widget/) 中的文件。任选一种通道，使用独立的随机密钥。入口名称会用于展示，请勿填写敏感内容。

### 方案 A · Cloudflare Worker + KV

1. 将 [worker.js](widget/worker.js) 部署到 Cloudflare Workers，绑定 KV 命名空间，变量名为 `FLOWER_KV`。
2. 设置 Worker Secret `PUSH_TOKEN` 和独立的 `READ_TOKEN`。容器设置 `WIDGET_PUSH_URL=https://你的域名/api/push`，将 `WIDGET_PUSH_TOKEN` 设为相同的推送密钥。
3. 更新容器并执行一次探测。小组件使用 `https://你的域名/api/status` 和 `READ_TOKEN`。此方案无需开放宿主机入站端口。

### 方案 B · 内置只读 API

1. 设置 `WIDGET_API_LISTEN=127.0.0.1:18080` 和非空的 `WIDGET_API_TOKEN`，更新容器。
2. 通过同机 HTTPS 反向代理将 `/api/status` 转发至该监听地址，保留 `Authorization` 请求头。手机使用可访问的 HTTPS 地址和相同的只读密钥。

在 Scriptable 中新建脚本，粘贴 [FlowerProbeWidget.js](widget/FlowerProbeWidget.js)，填写顶部的 `CONFIG.apiUrl` 与 `CONFIG.token`。运行预览成功后，在 iOS 桌面添加 Scriptable 小组件并选择该脚本。
