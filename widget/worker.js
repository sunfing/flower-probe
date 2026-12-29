/**
 * Flower Probe v1.7.1 · Cloudflare Worker + KV 快照中转（方案 A：零内网暴露）
 *
 * 部署步骤（约 3 分钟）：
 * 1. 登录 Cloudflare Dashboard -> Storage & Databases -> KV，新建命名空间（例如 flower-probe-kv）。
 * 2. 进入 Workers & Pages -> Create Worker，将本文件全部内容粘贴进去并部署。
 * 3. 在 Worker 的 Settings -> Bindings 中添加 KV Namespace 绑定：
 *      - Variable name: FLOWER_KV（必须严格一致）
 *      - KV namespace: 选择第 1 步创建的命名空间
 * 4. 在 Worker 的 Settings -> Variables and Secrets 中添加 Secret：
 *      - PUSH_TOKEN : 必填，填一串随机强密钥（与容器环境变量 WIDGET_PUSH_TOKEN 一致）
 *      - READ_TOKEN : 选填，给 Scriptable 小组件专用的只读密钥（留空则默认复用 PUSH_TOKEN）
 * 5. 容器 compose.yaml 填写：
 *      - WIDGET_PUSH_URL=https://你的worker域名/api/push
 *      - WIDGET_PUSH_TOKEN=<你的 PUSH_TOKEN>
 *    Scriptable 小组件顶部填写：
 *      - apiUrl = "https://你的worker域名/api/status"
 *      - token  = "<你的 READ_TOKEN（或 PUSH_TOKEN）>"
 */

const VERSION = "1.7.1";
const KV_KEY = "latest";
const MAX_BODY_BYTES = 65536;

const TEXT_ENCODER = new TextEncoder();
const TEXT_DECODER_FATAL = new TextDecoder("utf-8", { fatal: true });

const TOP_LEVEL_FIELDS = [
  "schema",
  "app",
  "version",
  "updated_at",
  "updated_at_iso",
  "fast_interval",
  "full_interval",
  "next_fast_at",
];

const SUMMARY_FIELDS = ["online", "degraded", "offline", "disabled", "total"];

const TARGET_FIELDS = [
  "label",
  "name",
  "display_name",
  "status",
  "best_ms",
  "baseline_ms",
  "delta_pct",
  "online_ips",
  "incident_sec",
  "reason",
  "ring24h",
  "probed_at",
];

const SENSITIVE_TARGET_FIELDS = ["label", "name", "display_name", "reason"];

const PRIVATE_DATA_PATTERNS = [
  // IPv4 / CIDR
  /\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\/(?:3[0-2]|[12]?\d))?\b/,
  // IPv6 / CIDR
  /(?:^|[^0-9a-fA-F:])(?:(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{0,4}|::[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*|(?:[0-9a-fA-F]{1,4}:){1,6}:)(?:\/\d{1,3})?(?:$|[^0-9a-fA-F:])/,
  // Domain name
  /(?:^|[^a-zA-Z0-9-])(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,24}(?:$|[^a-zA-Z0-9-])/,
  // Port forms: :443, 443端口, 端口 443, port 443
  /(?:^|[^\d]):\d{1,5}(?:$|[^\d])/,
  /(?:^|[^\d])\d{1,5}\s*端口/,
  /端口\s*[:：]?\s*\d{1,5}(?:$|[^\d])/,
  /\bport\s*[:=]?\s*\d{1,5}\b/i,
  // 6+ consecutive digits (e.g. Telegram user/chat IDs)
  /\d{6,}/,
  // 20+ continuous token-like characters
  /[A-Za-z0-9_-]{20,}/,
];

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function makeJsonResponse(payload, status = 200, head = false, extraHeaders = null) {
  const headers = {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  };
  if (extraHeaders) {
    Object.assign(headers, extraHeaders);
  }
  return new Response(head ? null : JSON.stringify(payload), {
    status,
    headers,
  });
}

async function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  if (a.length === 0 || b.length === 0) return false;
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest("SHA-256", TEXT_ENCODER.encode(a)),
    crypto.subtle.digest("SHA-256", TEXT_ENCODER.encode(b)),
  ]);
  const ab = new Uint8Array(digestA);
  const bb = new Uint8Array(digestB);
  let diff = 0;
  for (let i = 0; i < ab.length; i += 1) {
    diff |= ab[i] ^ bb[i];
  }
  return diff === 0;
}

function extractToken(request, url) {
  const auth = request.headers.get("authorization");
  if (typeof auth === "string") {
    const trimmed = auth.trim();
    if (/^bearer(?:\s+|$)/i.test(trimmed)) {
      return trimmed.slice(6).trim();
    }
  }
  return (url.searchParams.get("token") || "").trim();
}

async function readBoundedBodyText(request, maxBytes) {
  if (request.body && typeof request.body.getReader === "function") {
    const reader = request.body.getReader();
    const chunks = [];
    let total = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        const chunk =
          value instanceof Uint8Array
            ? value
            : new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
        total += chunk.byteLength;
        if (total > maxBytes) {
          try {
            await reader.cancel();
          } catch (_err) {}
          return { error: "payload_too_large", status: 413 };
        }
        chunks.push(chunk);
      }
    } finally {
      try {
        reader.releaseLock();
      } catch (_err) {}
    }

    const merged = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.byteLength;
    }

    try {
      return { text: TEXT_DECODER_FATAL.decode(merged) };
    } catch (_err) {
      return { error: "invalid_json", status: 400 };
    }
  }

  const rawText = await request.text();
  if (TEXT_ENCODER.encode(rawText).byteLength > maxBytes) {
    return { error: "payload_too_large", status: 413 };
  }
  return { text: rawText };
}

function containsPrivateData(value) {
  if (typeof value !== "string" || value.length === 0) return false;
  for (const pattern of PRIVATE_DATA_PATTERNS) {
    if (pattern.test(value)) return true;
  }
  return false;
}

function projectSnapshot(parsed, receivedAt) {
  const projected = {};
  for (const key of TOP_LEVEL_FIELDS) {
    if (Object.prototype.hasOwnProperty.call(parsed, key) && parsed[key] !== undefined) {
      projected[key] = parsed[key];
    }
  }
  projected.received_at = receivedAt;

  if (isPlainObject(parsed.summary)) {
    const summary = {};
    for (const key of SUMMARY_FIELDS) {
      if (
        Object.prototype.hasOwnProperty.call(parsed.summary, key) &&
        parsed.summary[key] !== undefined
      ) {
        summary[key] = parsed.summary[key];
      }
    }
    projected.summary = summary;
  }

  const targets = [];
  for (const item of parsed.targets) {
    const projectedItem = {};
    for (const key of TARGET_FIELDS) {
      if (Object.prototype.hasOwnProperty.call(item, key) && item[key] !== undefined) {
        projectedItem[key] = item[key];
      }
    }
    for (const key of SENSITIVE_TARGET_FIELDS) {
      if (containsPrivateData(projectedItem[key])) {
        return { error: "private_data_rejected" };
      }
    }
    targets.push(projectedItem);
  }
  projected.targets = targets;

  return { snapshot: projected };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname || "/";
    const method = request.method.toUpperCase();
    const jsonResponse = (payload, status, extraHeaders = null) =>
      makeJsonResponse(payload, status, method === "HEAD", extraHeaders);

    if (path === "/healthz") {
      if (method !== "GET" && method !== "HEAD") {
        return jsonResponse({ error: "method_not_allowed" }, 405, { allow: "GET, HEAD" });
      }
      return jsonResponse({ ok: true, service: "flower-probe-relay", version: VERSION }, 200);
    }

    if (!env.FLOWER_KV) {
      return jsonResponse({ error: "kv_not_bound", hint: "Bind KV namespace as FLOWER_KV" }, 500);
    }

    const pushToken = String(env.PUSH_TOKEN || "").trim();
    const readToken = String(env.READ_TOKEN || "").trim() || pushToken;
    if (!pushToken) {
      return jsonResponse({ error: "push_token_not_configured" }, 500);
    }

    // 写入接口：供 Flower Probe 容器主动推送脱敏快照
    if (path === "/api/push") {
      if (method !== "POST" && method !== "PUT") {
        return jsonResponse({ error: "method_not_allowed" }, 405, { allow: "POST, PUT" });
      }
      const provided = extractToken(request, url);
      if (!(await timingSafeEqual(provided, pushToken))) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }

      const contentLengthHeader = request.headers.get("content-length");
      if (contentLengthHeader !== null && contentLengthHeader !== "") {
        const contentLength = Number(contentLengthHeader);
        if (Number.isFinite(contentLength) && contentLength > MAX_BODY_BYTES) {
          return jsonResponse({ error: "payload_too_large" }, 413);
        }
      }

      const bodyResult = await readBoundedBodyText(request, MAX_BODY_BYTES);
      if (bodyResult.error) {
        return jsonResponse({ error: bodyResult.error }, bodyResult.status);
      }

      let parsed;
      try {
        parsed = JSON.parse(bodyResult.text);
      } catch (_err) {
        return jsonResponse({ error: "invalid_json" }, 400);
      }

      if (
        !isPlainObject(parsed) ||
        parsed.app !== "flower-probe" ||
        (parsed.schema !== undefined && parsed.schema !== 1) ||
        !Array.isArray(parsed.targets) ||
        !parsed.targets.every(isPlainObject)
      ) {
        return jsonResponse({ error: "invalid_snapshot_schema" }, 400);
      }

      const projectedResult = projectSnapshot(parsed, Math.floor(Date.now() / 1000));
      if (projectedResult.error) {
        return jsonResponse({ error: projectedResult.error }, 400);
      }

      try {
        await env.FLOWER_KV.put(KV_KEY, JSON.stringify(projectedResult.snapshot));
      } catch (_err) {
        return jsonResponse({ error: "kv_unavailable" }, 503);
      }
      return jsonResponse({ ok: true, targets: projectedResult.snapshot.targets.length }, 200);
    }

    // 只读接口：供 iOS Scriptable 桌面小组件拉取最新脱敏快照
    if (path === "/" || path === "/api/status") {
      if (method !== "GET" && method !== "HEAD") {
        return jsonResponse({ error: "method_not_allowed" }, 405, { allow: "GET, HEAD" });
      }
      const provided = extractToken(request, url);
      if (!(await timingSafeEqual(provided, readToken))) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }

      let latest;
      try {
        latest = await env.FLOWER_KV.get(KV_KEY);
      } catch (_err) {
        return jsonResponse({ error: "kv_unavailable" }, 503);
      }
      if (!latest) {
        return jsonResponse({ error: "no_snapshot_yet" }, 503);
      }

      return new Response(method === "HEAD" ? null : latest, {
        status: 200,
        headers: {
          "content-type": "application/json; charset=utf-8",
          "cache-control": "no-store",
        },
      });
    }

    return jsonResponse({ error: "not_found" }, 404);
  },
};
