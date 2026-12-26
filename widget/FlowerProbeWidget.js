// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: teal; icon-glyph: broadcast-tower;

/**
 * Flower Probe v1.7.0 · iOS Scriptable 桌面小组件
 *
 * 兼容两种数据通道（同一份脱敏 JSON 格式，不展示任何 IP）：
 *   - 方案 A（推荐）：Cloudflare Worker + KV 推送（apiUrl 填 https://你的worker域名/api/status）
 *   - 方案 B：容器内置只读 HTTP API（apiUrl 填 https://你的反代或内网地址/api/status）
 *
 * 推荐桌面交互配置（长按桌面小组件 -> 编辑小组件）：
 *   - When Interacting : 选 Open URL
 *   - URL              : swiftgram://resolve?domain=你的Bot用户名
 *                        （官方 Telegram 客户端用 tg://resolve?domain=你的Bot用户名）
 *   - Parameter（可选）: 自定义标题，或 "标题|NODE1,NODE2" 仅关注指定入口，或 "|NODE1,NODE2"
 */

// ==================== 配置区（只需修改 apiUrl 与 token） ====================
const CONFIG = {
  apiUrl: "https://your-worker.workers.dev/api/status",
  token: "YOUR_READ_TOKEN",
  title: "Flower Probe",
  // 连续离线超过该小时数（默认 24h）自动折叠到底部摘要行，把格子留给在线/波动入口
  collapseOfflineHours: 24,
  // 探针超时判定下限（分钟）；实际阈值会自动取 max(staleMinutes, fast_interval * 3)
  staleMinutes: 15,
  // 建议刷新间隔（分钟，最终调度由 iOS 系统决定）
  refreshMinutes: 5,
  // 网格展示上限
  maxMediumCards: 6,
  maxLargeRows: 7,
  // 在 Scriptable App 内直接运行时的预览尺寸："small" | "medium" | "large"
  previewFamily: "medium",
};
// ===========================================================================

const fm = FileManager.local();
const cacheDir = fm.joinPath(fm.documentsDirectory(), "flower_probe_cache");
if (!fm.fileExists(cacheDir)) fm.createDirectory(cacheDir);
const cacheFile = fm.joinPath(cacheDir, "latest_snapshot.json");

function palette() {
  return {
    bg: Color.dynamic(new Color("#F5F7FB"), new Color("#121418")),
    card: Color.dynamic(new Color("#FFFFFF"), new Color("#1C2028")),
    cardWarn: Color.dynamic(new Color("#FFF8EB"), new Color("#292115")),
    cardErr: Color.dynamic(new Color("#FFF1F1"), new Color("#2A181A")),
    pillBg: Color.dynamic(new Color("#EBF0F7"), new Color("#222731")),
    text: Color.dynamic(new Color("#111827"), new Color("#F3F4F6")),
    sub: Color.dynamic(new Color("#6B7280"), new Color("#9CA3AF")),
    muted: Color.dynamic(new Color("#9CA3AF"), new Color("#6B7280")),
    green: new Color("#34C759"),
    amber: new Color("#FF9500"),
    red: new Color("#FF3B30"),
    // 中性半透明灰：同一张热力条在浅色白卡和深色暗卡上都能自然融合
    ringEmpty: new Color("#8E8E93", 0.22),
  };
}

function parseWidgetParam() {
  const raw =
    typeof args !== "undefined" && args && args.widgetParameter
      ? String(args.widgetParameter).trim()
      : "";
  if (!raw) {
    return { title: CONFIG.title, filters: [] };
  }
  const parts = raw.split("|");
  const customTitle = parts[0].trim() || CONFIG.title;
  const filters =
    parts.length > 1
      ? parts[1]
          .split(/[,，\s]+/)
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean)
      : [];
  return { title: customTitle, filters };
}

function pad2(n) {
  return String(n).padStart(2, "0");
}

function formatClock(unixSec) {
  if (!unixSec) return "--:--";
  const d = new Date(unixSec * 1000);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function formatCompactDuration(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  if (s < 60) return `${s}s`;
  const mins = Math.floor(s / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  return `${days}d`;
}

function formatMs(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms)) return "--";
  return ms >= 100 ? `${Math.round(ms)}ms` : `${ms.toFixed(1)}ms`;
}

function normalizeStatus(st) {
  if (st === "online") return "online";
  if (st === "degraded" || st === "unstable") return "degraded";
  if (st === "pending") return "pending";
  return "offline";
}

function statusColor(status, pal) {
  const norm = normalizeStatus(status);
  if (norm === "online") return pal.green;
  if (norm === "degraded") return pal.amber;
  if (norm === "pending") return pal.muted;
  return pal.red;
}

function isLongOffline(item) {
  const norm = normalizeStatus(item.status);
  const thresholdSec = Math.max(1, Number(CONFIG.collapseOfflineHours) || 24) * 3600;
  return norm === "offline" && Number(item.incident_sec || 0) >= thresholdSec;
}

function drawHeatmapImage(ringStr, width, height, pal) {
  const raw = typeof ringStr === "string" ? ringStr : "";
  const chars = raw.padStart(24, "-").slice(-24);
  const ctx = new DrawContext();
  ctx.size = new Size(width, height);
  ctx.opaque = false;
  ctx.respectScreenScale = true;

  const count = 24;
  const gap = width >= 200 ? 2.5 : 1.5;
  const barW = Math.max(1.5, (width - gap * (count - 1)) / count);
  const radius = Math.min(barW / 2, 2);

  for (let i = 0; i < count; i += 1) {
    const ch = chars[i];
    let color = pal.ringEmpty;
    if (ch === "g") color = pal.green;
    else if (ch === "y") color = pal.amber;
    else if (ch === "r") color = pal.red;

    const x = i * (barW + gap);
    const rect = new Rect(x, 0, barW, height);
    const path = new Path();
    path.addRoundedRect(rect, radius, radius);
    ctx.setFillColor(color);
    ctx.addPath(path);
    ctx.fillPath();
  }
  return ctx.getImage();
}

async function fetchSnapshot() {
  const apiUrl = String(CONFIG.apiUrl || "").trim();
  const token = String(CONFIG.token || "").trim();
  if (!apiUrl || apiUrl.includes("your-worker.workers.dev")) {
    throw new Error("请先在脚本顶部填写 apiUrl 和 token");
  }
  const req = new Request(apiUrl);
  req.method = "GET";
  req.timeoutInterval = 10;
  // Scriptable 原生 req.headers 必须一次性整体赋值，不能先赋值后再点属性追加
  const headers = {
    Accept: "application/json",
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  req.headers = headers;
  const json = await req.loadJSON();
  const statusCode = req.response ? req.response.statusCode : 200;
  if (statusCode === 401) {
    throw new Error("鉴权失败（401），请检查 token");
  }
  if (statusCode === 503 && json && json.error === "no_snapshot_yet") {
    throw new Error("尚未收到容器首次推送，请等待一轮探测完成");
  }
  if (statusCode >= 400) {
    throw new Error((json && json.error) || `HTTP ${statusCode}`);
  }
  if (!json || !Array.isArray(json.targets)) {
    throw new Error("返回数据格式异常");
  }
  json._fromCache = false;
  try {
    fm.writeString(cacheFile, JSON.stringify(json));
  } catch (_err) {}
  return json;
}

function loadCache() {
  if (!fm.fileExists(cacheFile)) return null;
  try {
    const data = JSON.parse(fm.readString(cacheFile));
    data._fromCache = true;
    return data;
  } catch (_err) {
    return null;
  }
}

function computeMeta(snapshot, filters) {
  let targets = Array.isArray(snapshot.targets) ? snapshot.targets.slice() : [];
  if (filters.length > 0) {
    const filtered = targets.filter((t) => {
      const lbl = String(t.label || "").toUpperCase();
      const name = String(t.display_name || t.name || "").toUpperCase();
      return filters.some((f) => lbl === f || name.includes(f));
    });
    if (filtered.length > 0) targets = filtered;
  }

  let online = 0;
  let degraded = 0;
  let offline = 0;
  for (const t of targets) {
    const st = normalizeStatus(t.status);
    if (st === "online") online += 1;
    else if (st === "degraded") degraded += 1;
    else if (st === "offline") offline += 1;
  }

  const active = [];
  const collapsed = [];
  for (const t of targets) {
    if (isLongOffline(t)) collapsed.push(t);
    else active.push(t);
  }

  const nowSec = Math.floor(Date.now() / 1000);
  const updatedAt = Number(snapshot.updated_at || 0);
  const fastInterval = Number(snapshot.fast_interval || 0);
  const minStaleSec = Math.max(60, Number(CONFIG.staleMinutes || 15) * 60);
  const staleLimitSec = fastInterval > 0 ? Math.max(minStaleSec, fastInterval * 3) : Math.max(minStaleSec, 3600);
  const ageSec = updatedAt > 0 ? Math.max(0, nowSec - updatedAt) : 0;
  const probeStale = updatedAt > 0 && ageSec > staleLimitSec;

  return {
    targets,
    active,
    collapsed,
    counts: { online, degraded, offline, total: targets.length },
    updatedAt,
    ageSec,
    probeStale,
    fromCache: Boolean(snapshot._fromCache),
  };
}

function createErrorWidget(errMsg, titleText) {
  const pal = palette();
  const w = new ListWidget();
  w.backgroundColor = pal.bg;
  w.setPadding(14, 14, 14, 14);
  w.refreshAfterDate = new Date(Date.now() + 5 * 60 * 1000);

  const head = w.addText(`📡 ${titleText}`);
  head.font = Font.boldSystemFont(13);
  head.textColor = pal.red;
  w.addSpacer(6);

  const body = w.addText(String(errMsg));
  body.font = Font.systemFont(11);
  body.textColor = pal.sub;
  body.minimumScaleFactor = 0.85;
  return w;
}

function addCountBadge(parent, dotColor, count, pal) {
  const dot = parent.addText("●");
  dot.font = Font.boldSystemFont(9);
  dot.textColor = dotColor;
  parent.addSpacer(2);
  const num = parent.addText(String(count));
  num.font = Font.semiboldRoundedSystemFont(11);
  num.textColor = pal.text;
}

function resolveOverallColor(meta, pal) {
  if (meta.probeStale) return pal.red;
  if (meta.targets.length === 0) return pal.muted;
  const hasActiveOffline = meta.active.some((t) => normalizeStatus(t.status) === "offline");
  const allCollapsedOffline = meta.active.length === 0 && meta.collapsed.length > 0;
  if (hasActiveOffline || allCollapsedOffline) return pal.red;
  if (meta.counts.degraded > 0) return pal.amber;
  if (meta.counts.online === 0) return pal.muted;
  return pal.green;
}

function addHeader(w, titleText, meta, pal, compact) {
  const top = w.addStack();
  top.layoutHorizontally();
  top.centerAlignContent();

  const overallColor = resolveOverallColor(meta, pal);

  const dot = top.addText("●");
  dot.font = Font.boldSystemFont(compact ? 9 : 10);
  dot.textColor = overallColor;
  top.addSpacer(4);

  const title = top.addText(titleText);
  title.font = Font.boldSystemFont(compact ? 12 : 13);
  title.textColor = pal.text;
  title.lineLimit = 1;

  top.addSpacer();

  if (!compact) {
    addCountBadge(top, pal.green, meta.counts.online, pal);
    top.addSpacer(7);
    addCountBadge(top, pal.amber, meta.counts.degraded, pal);
    top.addSpacer(7);
    addCountBadge(top, pal.red, meta.counts.offline, pal);
    top.addSpacer(8);
  }

  let statusLabel = formatClock(meta.updatedAt);
  let statusTint = pal.muted;
  if (meta.fromCache && meta.probeStale) {
    statusLabel = compact ? "缓存·失联" : `缓存·失联 ${formatCompactDuration(meta.ageSec)}`;
    statusTint = pal.red;
  } else if (meta.fromCache) {
    statusLabel = `缓存 ${statusLabel}`;
    statusTint = pal.amber;
  } else if (meta.probeStale) {
    statusLabel = `失联 ${formatCompactDuration(meta.ageSec)}`;
    statusTint = pal.red;
  }

  const tag = top.addText(statusLabel);
  tag.font = Font.mediumSystemFont(10);
  tag.textColor = statusTint;
  tag.lineLimit = 1;
}

function addFooter(w, collapsed, overflowCount, pal, compact) {
  if (!collapsed.length && overflowCount <= 0) return;
  const row = w.addStack();
  row.layoutHorizontally();
  row.centerAlignContent();

  const dot = row.addText("●");
  dot.font = Font.boldSystemFont(8);
  dot.textColor = collapsed.length > 0 ? pal.red : pal.muted;
  row.addSpacer(4);

  const parts = [];
  if (overflowCount > 0) {
    parts.push(compact ? `另有 ${overflowCount} 项` : `另有 ${overflowCount} 项未展开`);
  }
  if (collapsed.length > 0) {
    parts.push(
      compact
        ? `长期离线 ${collapsed.length} 项`
        : `持续离线：${collapsed
            .map((t) => `${t.display_name || t.label}(${formatCompactDuration(t.incident_sec)})`)
            .join(" · ")}`
    );
  }

  const txt = row.addText(parts.join(" · "));
  txt.font = Font.systemFont(10);
  txt.textColor = pal.sub;
  txt.lineLimit = 1;
  txt.minimumScaleFactor = 0.8;
}

function buildSmallWidget(w, titleText, meta, pal) {
  w.setPadding(10, 12, 10, 12);
  addHeader(w, titleText, meta, pal, true);
  w.addSpacer(6);

  // 状态计数胶囊条
  const bar = w.addStack();
  bar.layoutHorizontally();
  bar.centerAlignContent();
  bar.backgroundColor = pal.pillBg;
  bar.cornerRadius = 8;
  bar.setPadding(4, 8, 4, 8);

  addCountBadge(bar, pal.green, meta.counts.online, pal);
  bar.addSpacer();
  addCountBadge(bar, pal.amber, meta.counts.degraded, pal);
  bar.addSpacer();
  addCountBadge(bar, pal.red, meta.counts.offline, pal);

  w.addSpacer(6);

  // 严格沿用后端（与 Telegram /status 一致）的顺序：状态分组优先 + 同组按自定义顺序，最多展示 4 条
  const shown = meta.active.slice(0, 4);
  const overflowCount = Math.max(0, meta.active.length - shown.length);

  if (shown.length === 0) {
    w.addSpacer();
    const empty = w.addText(
      meta.collapsed.length ? `全部 ${meta.collapsed.length} 项长期离线` : "暂无启用入口"
    );
    empty.font = Font.mediumSystemFont(11);
    empty.textColor = meta.collapsed.length ? pal.red : pal.sub;
    empty.centerAlignText();
    w.addSpacer();
    return;
  }

  for (let i = 0; i < shown.length; i += 1) {
    const item = shown[i];
    const norm = normalizeStatus(item.status);
    const row = w.addStack();
    row.layoutHorizontally();
    row.centerAlignContent();

    const d = row.addText("●");
    d.font = Font.boldSystemFont(8);
    d.textColor = statusColor(item.status, pal);
    row.addSpacer(4);

    const nm = row.addText(item.display_name || item.label);
    nm.font = Font.mediumSystemFont(11);
    nm.textColor = pal.text;
    nm.lineLimit = 1;

    row.addSpacer();

    let metric = formatMs(item.best_ms);
    if (norm === "offline") {
      metric = item.incident_sec ? `离线 ${formatCompactDuration(item.incident_sec)}` : "离线";
    } else if (norm === "pending") {
      metric = "待测";
    }
    const val = row.addText(metric);
    val.font = Font.semiboldRoundedSystemFont(11);
    val.textColor = norm === "online" ? pal.sub : statusColor(item.status, pal);
    val.lineLimit = 1;

    if (i < shown.length - 1) w.addSpacer(3);
  }

  w.addSpacer();
  addFooter(w, meta.collapsed, overflowCount, pal, true);
}

function buildMediumCard(parent, item, pal, compactCard) {
  const norm = normalizeStatus(item.status);
  const card = parent.addStack();
  card.layoutVertically();
  card.cornerRadius = 9;
  card.setPadding(compactCard ? 5 : 7, 8, compactCard ? 5 : 7, 8);
  card.backgroundColor =
    norm === "degraded" ? pal.cardWarn : norm === "offline" ? pal.cardErr : pal.card;

  // 第一行：状态点 + 中文名 + 右侧核心延迟/离线时长
  const row1 = card.addStack();
  row1.layoutHorizontally();
  row1.centerAlignContent();

  const dot = row1.addText("●");
  dot.font = Font.boldSystemFont(8);
  dot.textColor = statusColor(item.status, pal);
  row1.addSpacer(4);

  const nm = row1.addText(item.display_name || item.label);
  nm.font = Font.semiboldSystemFont(11);
  nm.textColor = pal.text;
  nm.lineLimit = 1;

  row1.addSpacer();

  let rightText = formatMs(item.best_ms);
  let rightColor = pal.green;
  if (norm === "degraded") {
    rightText = typeof item.best_ms === "number" ? formatMs(item.best_ms) : "波动";
    rightColor = pal.amber;
  } else if (norm === "offline") {
    rightText = item.incident_sec ? `离 ${formatCompactDuration(item.incident_sec)}` : "离线";
    rightColor = pal.red;
  } else if (norm === "pending") {
    rightText = "待测";
    rightColor = pal.muted;
  }

  const val = row1.addText(rightText);
  val.font = Font.boldRoundedSystemFont(11);
  val.textColor = rightColor;
  val.lineLimit = 1;

  card.addSpacer(compactCard ? 2 : 3);

  // 第二行：精简副信息（在线 IP 数 / 波动倍率与持续时长）
  const row2 = card.addStack();
  row2.layoutHorizontally();
  row2.centerAlignContent();

  let subLeft = "";
  let subRight = "";
  if (norm === "online") {
    subLeft = `${Number(item.online_ips || 0)} IP`;
    if (typeof item.delta_pct === "number" && Number.isFinite(item.delta_pct)) {
      const sign = item.delta_pct > 0 ? "+" : "";
      subRight = Math.abs(item.delta_pct) < 0.5 ? "持平" : `${sign}${item.delta_pct.toFixed(0)}%`;
    }
  } else if (norm === "degraded") {
    subLeft = item.reason || "波动";
    subRight = item.incident_sec ? formatCompactDuration(item.incident_sec) : `${Number(item.online_ips || 0)} IP`;
  } else if (norm === "offline") {
    subLeft = item.reason || "全段未连通";
    subRight = "0 IP";
  } else {
    subLeft = "等待首轮探测";
  }

  const sl = row2.addText(subLeft);
  sl.font = Font.systemFont(9);
  sl.textColor = norm === "online" ? pal.sub : statusColor(item.status, pal);
  sl.lineLimit = 1;

  if (subRight) {
    row2.addSpacer();
    const sr = row2.addText(subRight);
    sr.font = Font.mediumSystemFont(9);
    sr.textColor = pal.muted;
    sr.lineLimit = 1;
  }

  card.addSpacer(compactCard ? 3 : 4);

  // 第三行：24h 质量热力条
  const img = drawHeatmapImage(item.ring24h, 138, compactCard ? 5 : 6, pal);
  const imgEl = card.addImage(img);
  imgEl.imageSize = new Size(138, compactCard ? 5 : 6);
  imgEl.resizable = true;
}

function buildMediumWidget(w, titleText, meta, pal) {
  w.setPadding(10, 12, 10, 12);
  addHeader(w, titleText, meta, pal, false);
  w.addSpacer(6);

  const visible = meta.active.slice(0, CONFIG.maxMediumCards);
  const overflowCount = Math.max(0, meta.active.length - visible.length);
  if (visible.length === 0) {
    w.addSpacer();
    const empty = w.addText(
      meta.collapsed.length > 0 ? "当前无在线/波动入口，全部处于长期离线状态" : "暂无启用的监控入口"
    );
    empty.font = Font.mediumSystemFont(12);
    empty.textColor = pal.sub;
    empty.centerAlignText();
    w.addSpacer();
    addFooter(w, meta.collapsed, 0, pal, false);
    return;
  }

  const hasFooter = meta.collapsed.length > 0 || overflowCount > 0;
  const rowsCount = Math.ceil(visible.length / 2);
  const compactCard = rowsCount >= 3 || (rowsCount === 2 && hasFooter);

  for (let r = 0; r < rowsCount; r += 1) {
    const row = w.addStack();
    row.layoutHorizontally();
    const leftItem = visible[r * 2];
    const rightItem = visible[r * 2 + 1];

    buildMediumCard(row, leftItem, pal, compactCard);
    row.addSpacer(7);
    if (rightItem) {
      buildMediumCard(row, rightItem, pal, compactCard);
    } else {
      // 奇数项时保持两列视觉对称
      const placeholder = row.addStack();
      placeholder.layoutVertically();
      placeholder.setPadding(compactCard ? 5 : 7, 8, compactCard ? 5 : 7, 8);
      placeholder.addSpacer();
    }

    if (r < rowsCount - 1) w.addSpacer(6);
  }

  if (hasFooter) {
    w.addSpacer(6);
    addFooter(w, meta.collapsed, overflowCount, pal, false);
  }
}

function buildLargeWidget(w, titleText, meta, pal) {
  w.setPadding(12, 14, 12, 14);
  addHeader(w, titleText, meta, pal, false);
  w.addSpacer(8);

  const visible = meta.active.slice(0, CONFIG.maxLargeRows);
  const overflowCount = Math.max(0, meta.active.length - visible.length);
  if (visible.length === 0) {
    w.addSpacer();
    const empty = w.addText(
      meta.collapsed.length > 0 ? "所有入口均处于长期离线状态" : "暂无启用的监控入口"
    );
    empty.font = Font.mediumSystemFont(13);
    empty.textColor = pal.sub;
    empty.centerAlignText();
    w.addSpacer();
    addFooter(w, meta.collapsed, 0, pal, false);
    return;
  }

  const tight = visible.length >= 6;
  for (let i = 0; i < visible.length; i += 1) {
    const item = visible[i];
    const norm = normalizeStatus(item.status);

    const card = w.addStack();
    card.layoutVertically();
    card.cornerRadius = 9;
    card.setPadding(tight ? 6 : 8, 10, tight ? 6 : 8, 10);
    card.backgroundColor =
      norm === "degraded" ? pal.cardWarn : norm === "offline" ? pal.cardErr : pal.card;

    const line = card.addStack();
    line.layoutHorizontally();
    line.centerAlignContent();

    const dot = line.addText("●");
    dot.font = Font.boldSystemFont(9);
    dot.textColor = statusColor(item.status, pal);
    line.addSpacer(5);

    const nm = line.addText(item.display_name || item.label);
    nm.font = Font.semiboldSystemFont(12);
    nm.textColor = pal.text;
    nm.lineLimit = 1;

    line.addSpacer(6);

    const ipBadge = line.addText(`${Number(item.online_ips || 0)} IP`);
    ipBadge.font = Font.mediumSystemFont(10);
    ipBadge.textColor = pal.muted;
    ipBadge.lineLimit = 1;

    line.addSpacer();

    let detail = "";
    if (norm === "online") {
      if (typeof item.delta_pct === "number" && Number.isFinite(item.delta_pct)) {
        const sign = item.delta_pct > 0 ? "+" : "";
        detail = Math.abs(item.delta_pct) < 0.5 ? "持平" : `${sign}${item.delta_pct.toFixed(1)}%`;
      }
    } else if (norm === "degraded") {
      const dur = item.incident_sec ? ` · ${formatCompactDuration(item.incident_sec)}` : "";
      detail = `${item.reason || "波动"}${dur}`;
    } else if (norm === "offline") {
      detail = item.incident_sec ? `离线 ${formatCompactDuration(item.incident_sec)}` : "离线";
    } else {
      detail = "待探测";
    }

    if (detail) {
      const det = line.addText(detail);
      det.font = Font.systemFont(10);
      det.textColor = norm === "online" ? pal.sub : statusColor(item.status, pal);
      det.lineLimit = 1;
      line.addSpacer(7);
    }

    const msText = norm === "online" || norm === "degraded" ? formatMs(item.best_ms) : "--";
    const msEl = line.addText(msText);
    msEl.font = Font.boldRoundedSystemFont(12);
    msEl.textColor = statusColor(item.status, pal);
    msEl.lineLimit = 1;

    card.addSpacer(tight ? 4 : 5);

    const img = drawHeatmapImage(item.ring24h, 286, tight ? 6 : 8, pal);
    const imgEl = card.addImage(img);
    imgEl.imageSize = new Size(286, tight ? 6 : 8);
    imgEl.resizable = true;

    if (i < visible.length - 1) w.addSpacer(tight ? 5 : 6);
  }

  w.addSpacer();
  addFooter(w, meta.collapsed, overflowCount, pal, false);
}

function createWidget(snapshot, family, param) {
  const pal = palette();
  const meta = computeMeta(snapshot, param.filters);
  const w = new ListWidget();
  w.backgroundColor = pal.bg;
  w.refreshAfterDate = new Date(Date.now() + Math.max(1, CONFIG.refreshMinutes) * 60 * 1000);

  if (family === "small") {
    buildSmallWidget(w, param.title, meta, pal);
  } else if (family === "large") {
    buildLargeWidget(w, param.title, meta, pal);
  } else {
    buildMediumWidget(w, param.title, meta, pal);
  }
  return w;
}

// ==================== 主入口 ====================
const param = parseWidgetParam();
let widget;
try {
  let snapshot;
  try {
    snapshot = await fetchSnapshot();
  } catch (err) {
    const cached = loadCache();
    if (cached) {
      snapshot = cached;
    } else {
      throw err;
    }
  }
  const family = config.widgetFamily || CONFIG.previewFamily || "medium";
  widget = createWidget(snapshot, family, param);
} catch (err) {
  widget = createErrorWidget(err && err.message ? err.message : String(err), param.title);
}

if (config.runsInWidget) {
  Script.setWidget(widget);
} else if (CONFIG.previewFamily === "small") {
  await widget.presentSmall();
} else if (CONFIG.previewFamily === "large") {
  await widget.presentLarge();
} else {
  await widget.presentMedium();
}
Script.complete();
