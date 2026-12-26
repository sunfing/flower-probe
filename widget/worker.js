/**
 * Flower Probe v1.7.0 · Cloudflare Worker + KV 快照中转（方案 A：零内网暴露）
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

const KV_KEY = "latest";
const MAX_BODY_BYTES = 65536;

function makeJsonResponse(payload, status = 200, head = false) {
  return new Response(head ? null : JSON.stringify(payload), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length || ab.length === 0) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i += 1) {
    diff |= ab[i] ^ bb[i];
  }
  return diff === 0;
}

function extractToken(request, url) {
  const auth = request.headers.get("authorization") || "";
  if (auth.toLowerCase().startsWith("bearer ")) {
    return auth.slice(7).trim();
  }
  return (url.searchParams.get("token") || "").trim();
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname || "/";
    const method = request.method.toUpperCase();
    const jsonResponse = (payload, status) => makeJsonResponse(payload, status, method === "HEAD");

    if (path === "/healthz" && (method === "GET" || method === "HEAD")) {
      return jsonResponse({ ok: true, service: "flower-probe-relay" }, 200);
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
        return jsonResponse({ error: "method_not_allowed" }, 405);
      }
      const provided = extractToken(request, url);
      if (!timingSafeEqual(provided, pushToken)) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }

      const contentLength = Number(request.headers.get("content-length") || "0");
      if (Number.isFinite(contentLength) && contentLength > MAX_BODY_BYTES) {
        return jsonResponse({ error: "payload_too_large" }, 413);
      }

      const rawText = await request.text();
      if (new TextEncoder().encode(rawText).length > MAX_BODY_BYTES) {
        return jsonResponse({ error: "payload_too_large" }, 413);
      }

      let parsed;
      try {
        parsed = JSON.parse(rawText);
      } catch (_err) {
        return jsonResponse({ error: "invalid_json" }, 400);
      }

      if (!parsed || parsed.app !== "flower-probe" || !Array.isArray(parsed.targets)) {
        return jsonResponse({ error: "invalid_snapshot_schema" }, 400);
      }

      parsed.received_at = Math.floor(Date.now() / 1000);
      await env.FLOWER_KV.put(KV_KEY, JSON.stringify(parsed));
      return jsonResponse({ ok: true, targets: parsed.targets.length }, 200);
    }

    // 只读接口：供 iOS Scriptable 桌面小组件拉取最新脱敏快照
    if (path === "/" || path === "/api/status") {
      if (method !== "GET" && method !== "HEAD") {
        return jsonResponse({ error: "method_not_allowed" }, 405);
      }
      const provided = extractToken(request, url);
      if (!timingSafeEqual(provided, readToken)) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }

      const latest = await env.FLOWER_KV.get(KV_KEY);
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
