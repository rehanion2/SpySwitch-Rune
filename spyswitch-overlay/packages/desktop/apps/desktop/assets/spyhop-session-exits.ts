// SpySwitch shared Spyhop exits — an OpenCode server plugin.
//
// Every model request for a Session leaves through a bounded Spyhop exit pool.
// Sub-agents and forks inherit their root Session's pool slot via the
// `x-session-affinity` header. Default pool size is 1 so SpySwitch keeps one
// wireproxy backend instead of one per historical session. Set
// SPYHOP_EXITS_POOL_SIZE to widen the pool when per-session-style isolation is
// wanted. On load, stale legacy `session:*` agents older than
// SPYHOP_EXITS_STALE_MINUTES (default 10) are released through the daemon API.
// When upstream answers 429 FreeUsageLimitError, the slot's exit is rotated and
// the same request is retried.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const CONTROL_PORT = String(process.env.SPYHOP_EXITS_CONTROL_PORT || "41990").trim() || "41990";
const DAEMON = `http://127.0.0.1:${CONTROL_PORT}`;
const DISABLED =
  ["1", "true", "on", "yes"].includes(String(process.env.SPYHOP_EXITS_DISABLE || "").trim().toLowerCase()) ||
  ["0", "false", "off", "no"].includes(String(process.env.SPYHOP_EXITS || "").trim().toLowerCase());
const POOL_SIZE = (() => {
  const parsed = Number.parseInt(String(process.env.SPYHOP_EXITS_POOL_SIZE || "1").trim(), 10);
  return Number.isFinite(parsed) ? Math.min(64, Math.max(1, parsed)) : 1;
})();
const STALE_MINUTES = (() => {
  const parsed = Number.parseFloat(String(process.env.SPYHOP_EXITS_STALE_MINUTES || "10").trim());
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 10;
})();
const KEY_PREFIX = "agent:spyswitch:";
const ACTIVE_KEYS = new Set(Array.from({ length: POOL_SIZE }, (_, slot) => `${KEY_PREFIX}${slot}`));

const MAX_LIMIT_RETRIES = 2;
const SETTLE_MS = 900;
const FETCH_TRIES = 3;
const FETCH_RETRY_MS = 350;
const ENSURE_TIMEOUT_MS = 45_000;
const ROTATE_TIMEOUT_MS = 90_000;
const LOG_MAX_BYTES = 512 * 1024;

const LOOPBACK = /^https?:\/\/(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::\d+)?(?:\/|$)/i;
const LOG_FILE = path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local"),
  "spyhop",
  "logs",
  "session-exits.log",
);

function log(line: string): void {
  try {
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true });
    try {
      if (fs.statSync(LOG_FILE).size > LOG_MAX_BYTES) fs.truncateSync(LOG_FILE, 0);
    } catch {}
    fs.appendFileSync(LOG_FILE, `${new Date().toISOString()} pid=${process.pid} ${line}\n`);
  } catch {}
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

async function postJson(endpoint: string, body: Record<string, unknown>, timeoutMs: number): Promise<any> {
  const res = await fetch(DAEMON + endpoint, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!res.ok) throw new Error(`${endpoint} http ${res.status}`);
  return res.json();
}

function poolKey(root: string): string {
  if (POOL_SIZE <= 1) return `${KEY_PREFIX}0`;
  let hash = 2166136261;
  for (let i = 0; i < root.length; i++) {
    hash ^= root.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${KEY_PREFIX}${(hash >>> 0) % POOL_SIZE}`;
}

async function pruneStaleAgents(): Promise<void> {
  if (STALE_MINUTES <= 0) return;
  try {
    const res = await fetch(DAEMON + "/status", { signal: AbortSignal.timeout(5_000) });
    if (!res.ok) return;
    const status: any = await res.json();
    const cutoff = Date.now() / 1000 - STALE_MINUTES * 60;
    const agents: any[] = Array.isArray(status?.agents) ? status.agents : [];
    for (const agent of agents) {
      const key = String(agent?.key || "");
      if (!key.startsWith("session:") && !key.startsWith(KEY_PREFIX)) continue;
      if (ACTIVE_KEYS.has(key)) continue;
      if (Number(agent?.last_used || 0) > cutoff) continue;
      try {
        const reply = await postJson("/release", { key }, 15_000);
        log(`prune key=${key} ok=${reply.ok ? "yes" : "no"}`);
      } catch (err: any) {
        log(`prune failed key=${key}: ${err?.message || err}`);
      }
    }
  } catch (err: any) {
    log(`prune skipped: ${err?.message || err}`);
  }
}

export default {
  id: "spyhop-session-exits",
  setup(ctx: any) {
    if (DISABLED) return;
    log(`plugin loaded pool=${POOL_SIZE} stale_minutes=${STALE_MINUTES}`);
    void pruneStaleAgents();

    const exits = new Map<string, Promise<number>>();
    const rotating = new Map<string, Promise<any>>();
    const roots = new Map<string, string>();

    async function resolveRoot(sessionID: string, fallback: string): Promise<string> {
      if (!sessionID) return fallback || "";
      const seen: string[] = [];
      let current = sessionID;
      for (let depth = 0; depth < 8; depth++) {
        if (!current) break;
        const known = roots.get(current);
        if (known) return known;
        if (seen.includes(current)) break;
        seen.push(current);
        let info: any;
        try {
          info = await ctx.session.get({ sessionID: current });
        } catch {
          break;
        }
        const next = info?.parentID || info?.fork?.sessionID;
        if (!next || next === current) {
          for (const id of seen) roots.set(id, current);
          return current;
        }
        current = String(next);
      }
      return fallback || sessionID;
    }

    function exitPort(key: string, root: string): Promise<number> {
      let pending = exits.get(key);
      if (!pending) {
        pending = postJson(
          "/ensure",
          { key, name: key.slice(0, 40), session_id: root, pid: process.pid },
          ENSURE_TIMEOUT_MS,
        )
          .then((reply) => {
            if (!reply.ok || !reply.port) throw new Error(String(reply.error || "ensure failed"));
            log(`ensure key=${key} port=${reply.port} ip=${reply.ip || "?"} rotations=${reply.rotations ?? 0}`);
            return Number(reply.port);
          })
          .catch((err) => {
            exits.delete(key);
            throw err;
          });
        exits.set(key, pending);
      }
      return pending;
    }

    function rotateKey(key: string, root: string): Promise<any> {
      let pending = rotating.get(key);
      if (!pending) {
        pending = postJson("/rotate", { key, reason: "free-limit" }, ROTATE_TIMEOUT_MS)
          .then(async (reply) => {
            if (reply.ok) {
              log(`rotate key=${key} ip=${reply.ip || "?"} rotations=${reply.rotations ?? 0}`);
              await sleep(SETTLE_MS);
            } else {
              log(`rotate failed key=${key}: ${reply.error || "unknown"}`);
            }
            return reply;
          })
          .finally(() => rotating.delete(key));
        rotating.set(key, pending);
      }
      return pending;
    }

    ctx.session.hook("http.request", async (event: any) => {
      let key = "";
      try {
        const request = event.request as Request;
        if (!request || typeof request.url !== "string") return;
        if (!/^https?:\/\//i.test(request.url) || LOOPBACK.test(request.url)) return;

        const sessionID = String(event.sessionID || "");
        const affinity = String(request.headers.get("x-session-affinity") || sessionID || "");
        if (!affinity) return;
        const root = await resolveRoot(affinity, sessionID);
        if (!root) return;
        key = poolKey(root);

        let port: number;
        try {
          port = await exitPort(key, root);
        } catch (err: any) {
          log(`ensure unavailable key=${key}: ${err?.message || err}; passing through`);
          return;
        }

        const method = request.method.toUpperCase();
        let body: ArrayBuffer | undefined;
        if (method !== "GET" && method !== "HEAD" && request.body) {
          try {
            body = await request.clone().arrayBuffer();
          } catch (err: any) {
            log(`body buffer failed sid=${sessionID}: ${err?.message || err}`);
          }
        }

        const makeRequest = () => {
          const headers = new Headers(request.headers);
          // New gateway connection per request so a pooled one cannot stay pinned
          // to a retired backend after a rotation.
          headers.set("connection", "close");
          return new Request(request.url, {
            method,
            headers,
            body: method === "GET" || method === "HEAD" ? undefined : body,
            redirect: "follow",
          });
        };

        const send = async (): Promise<Response> => {
          let lastError: any;
          for (let attempt = 0; attempt < FETCH_TRIES; attempt++) {
            try {
              return await fetch(makeRequest(), { proxy: `http://127.0.0.1:${port}` } as any);
            } catch (err: any) {
              lastError = err;
              await sleep(FETCH_RETRY_MS * (attempt + 1));
            }
          }
          throw lastError;
        };

        const freeLimit = async (res: Response): Promise<boolean> => {
          if (res.status !== 429) return false;
          let text = "";
          try {
            text = (await res.clone().text()).slice(0, 2048);
          } catch {}
          return /FreeUsageLimitError|Free usage limit|free-limit/i.test(text) || res.url.includes("opencode.ai");
        };

        let res = await send();
        for (let attempt = 0; attempt < MAX_LIMIT_RETRIES && (await freeLimit(res)); attempt++) {
          log(`limit sid=${sessionID} key=${key} status=${res.status} attempt=${attempt + 1}`);
          let reply: any;
          try {
            reply = await rotateKey(key, root);
          } catch (err: any) {
            log(`rotate error key=${key}: ${err?.message || err}`);
            break;
          }
          if (!reply.ok) break;
          res = await send();
        }

        log(`proxied sid=${sessionID} key=${key} status=${res.status}`);
        event.response = res;
      } catch (err: any) {
        log(`proxy error key=${key}: ${err?.message || err}; passing through`);
        if (key) exits.delete(key);
      }
    });
  },
};
