import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";

// ───────────────────────── SETTINGS ─────────────────────────
// You can also set env vars TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID / TELEGRAM_CHAT_IDS.
// Switch Console bundled plugin: telegram-notify
// Only project-room Directors report here. Credentials come from the environment
// or ~/.config/opencode/telegram-bot.json; no secret is stored in this file.
const CREDENTIALS_FILE = path.join(os.homedir(), ".config", "opencode", "telegram-bot.json");
const savedCredentials = (() => {
  try {
    const saved = JSON.parse(fs.readFileSync(CREDENTIALS_FILE, "utf8"));
    return saved && typeof saved === "object" ? saved : {};
  } catch {
    return {};
  }
})();
const TOKEN = String(process.env.TELEGRAM_BOT_TOKEN || savedCredentials.token || "").trim();
const DEFAULT_CHAT_ID = String(process.env.TELEGRAM_CHAT_ID || savedCredentials.chatId || "").trim();
const SAVED_EXTRA_CHAT_IDS = Array.isArray(savedCredentials.chatIds)
  ? savedCredentials.chatIds.join(",")
  : String(savedCredentials.chatIds || "");
const EXTRA_CHAT_IDS = String(process.env.TELEGRAM_CHAT_IDS || SAVED_EXTRA_CHAT_IDS)
  .split(",")
  .map((id) => id.trim())
  .filter(Boolean);
const MIN_SECONDS = 10;   // no "finished" ping for runs shorter than this
const REMIND_MINUTES = 5; // re-ping while OpenCode is still waiting for you
const AUTO_SHOT_DEFAULT = process.env.OC_TELEGRAM_AUTOSHOT === "1";
const SHOT_WIDTH = 1440;
const SHOT_HEIGHT = 900;
// ────────────────────────────────────────────────────────────

const runFile = (file: string, args: string[], options: any = {}) =>
  new Promise<{ stdout: string; stderr: string }>((resolve, reject) => {
    execFile(file, args, options, (err, stdout, stderr) => {
      if (err) reject(err);
      else resolve({ stdout: String(stdout ?? ""), stderr: String(stderr ?? "") });
    });
  });

/** Human-readable error detail that never collapses to an empty string. */
function describeError(err: any, depth = 0): string {
  if (err === null || err === undefined) return String(err);
  if (typeof err === "string") return err.trim() || "(empty error message)";
  const parts: string[] = [];
  if (depth < 3) {
    const name = typeof err.name === "string" ? err.name : "";
    const message = typeof err.message === "string" ? err.message.trim() : "";
    if (message) parts.push(name && name !== "Error" ? `${name}: ${message}` : message);
    else if (name) parts.push(name);
    for (const key of ["code", "errno", "syscall"]) {
      const value = err[key];
      if (value !== undefined && value !== null && value !== "") parts.push(`${key}=${String(value)}`);
    }
    for (const key of ["stderr", "stdout"]) {
      const value = typeof err[key] === "string" ? err[key].trim() : "";
      if (value) parts.push(`${key}=${value.slice(0, 200)}`);
    }
    if (err.cause && err.cause !== err) parts.push(`cause=${describeError(err.cause, depth + 1)}`);
  }
  if (!parts.length && typeof err.stack === "string" && err.stack.trim()) parts.push(err.stack.trim());
  if (!parts.length) {
    try {
      const json = JSON.stringify(err);
      if (json && json !== "{}") parts.push(json);
    } catch {}
  }
  return parts.join(" | ").slice(0, 600) || "(unknown error)";
}

// Multipart upload as a fixed-length Buffer so Bun's proxied fetch does not
// stall while streaming FormData/Blob bodies (which made sendPhoto time out).
async function postMultipart(urlString: string, fields: Record<string, string>, filePart: any, timeoutMs = 60000): Promise<any> {
  const target = new URL(urlString);
  const boundary = `----ocn${randomBytes(12).toString("hex")}`;
  const chunks: Buffer[] = [];
  for (const [name, value] of Object.entries(fields)) {
    chunks.push(Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${name}"\r\n\r\n${value}\r\n`));
  }
  const filename = String(filePart.filename).replace(/["\r\n]/g, "_");
  chunks.push(Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${filePart.name}"; filename="${filename}"\r\nContent-Type: ${filePart.type}\r\n\r\n`));
  chunks.push(filePart.data);
  chunks.push(Buffer.from(`\r\n--${boundary}--\r\n`));
  const body = Buffer.concat(chunks);
  try {
    const res = await fetch(urlString, {
      method: "POST",
      headers: {
        "Content-Type": `multipart/form-data; boundary=${boundary}`,
        "Content-Length": String(body.length),
        "Accept": "application/json",
      },
      body,
      signal: AbortSignal.timeout(timeoutMs),
    });
    const text = await res.text();
    let json: any = null;
    try { json = JSON.parse(text); } catch {}
    if (json && typeof json === "object") return json;
    throw new Error(`HTTP ${res.status} without JSON`);
  } catch (err: any) {
    throw new Error(`upload to ${target.hostname} failed: ${describeError(err)}`);
  }
}

const API = `https://api.telegram.org/bot${TOKEN}`;
const TMP = os.tmpdir();
const LOCK = path.join(TMP, "ocn-lock.json");
const AUTOSHOT = path.join(TMP, "ocn-autoshot.json");
const CHATS_FILE = path.join(os.homedir(), ".config", "opencode", "telegram-chats.json");
const NEW_CHATS_FILE = path.join(os.homedir(), ".config", "opencode", "telegram-newchats.json");
const ONLINE_FILE = path.join(TMP, "ocn-online.json");
const RULE = "━━━━━━━━━━━━━━━━━━━━";
const FORM_FILE = (token: string) => path.join(TMP, `ocn-form-${token}.json`);
const SEND_FILE = (token: string) => path.join(TMP, `ocn-send-${token}.json`);
const SCHED_FILE = (token: string) => path.join(TMP, `ocn-sched-${token}.json`);

function formatDelay(ms: number) {
  const s = Math.max(1, Math.round(ms / 1000));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const parts: string[] = [];
  if (d) parts.push(`${d}d`);
  if (h) parts.push(`${h}h`);
  if (m) parts.push(`${m}m`);
  if (sec && !d && !h) parts.push(`${sec}s`);
  return parts.join(" ") || "0s";
}

// "1h", "3h", "90m", "1h30m", "2d", "1.5h", "1 hour and 30 min"
function parseDelay(input: string): { ms: number; text: string; label: string } | null {
  const raw = String(input ?? "").trim().replace(/^(?:in|after)\s+/i, "");
  const head = raw.match(
    /^((?:\d+(?:\.\d+)?\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|s|m|h|d)\s*(?:,|and)?\s*)+)([\s\S]*)$/i,
  );
  if (!head) return null;
  let ms = 0;
  const re = /(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|s|m|h|d)/gi;
  let part: RegExpExecArray | null;
  while ((part = re.exec(head[1]))) {
    const n = Number(part[1]);
    const unit = part[2].toLowerCase();
    const mult = unit.startsWith("d") ? 86400000 : unit.startsWith("h") ? 3600000 : unit.startsWith("mi") || unit === "m" ? 60000 : 1000;
    ms += n * mult;
  }
  ms = Math.round(ms);
  if (!ms) return null;
  const text = head[2].trim();
  if (!text) return null;
  return { ms, text, label: formatDelay(ms) };
}

// "18:30", "6:30pm", "7am"
function parseClock(input: string): { ms: number; text: string; label: string } | null {
  const m = String(input ?? "").trim().match(/^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s+([\s\S]+)$/i);
  if (!m) return null;
  let h = Number(m[1]);
  const min = Number(m[2] ?? 0);
  const ap = (m[3] ?? "").toLowerCase();
  if (ap === "pm" && h < 12) h += 12;
  if (ap === "am" && h === 12) h = 0;
  if (h > 23 || min > 59) return null;
  const text = m[4].trim();
  if (!text) return null;
  const when = new Date();
  when.setHours(h, min, 0, 0);
  if (when.getTime() <= Date.now()) when.setDate(when.getDate() + 1);
  const ms = when.getTime() - Date.now();
  return { ms, text, label: `at ${clockLabel(when.getTime())}` };
}

function clockLabel(ts: number) {
  try {
    return new Date(ts).toLocaleString("en-GB", {
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch {
    return new Date(ts).toISOString().slice(0, 16).replace("T", " ");
  }
}

// Folders that must never send notifications (app probes, test harnesses).
// Add more with OC_TELEGRAM_IGNORE, comma-separated path prefixes.
const IGNORE_ROOTS = [
  path.join(process.env.LOCALAPPDATA ?? "", "spyhop", "guard"),
  ...String(process.env.OC_TELEGRAM_IGNORE || "").split(","),
]
  .map((p) => p.trim().toLowerCase())
  .filter(Boolean);

function loadSavedChats(): string[] {
  try {
    const saved = JSON.parse(fs.readFileSync(CHATS_FILE, "utf8"));
    return Array.isArray(saved?.ids) ? saved.ids.map(String) : [];
  } catch {
    return [];
  }
}

const CHAT_IDS = new Set<string>([DEFAULT_CHAT_ID, ...EXTRA_CHAT_IDS, ...loadSavedChats()].filter(Boolean));
let chatsAt = 0;

function refreshChats() {
  if (Date.now() - chatsAt < 3000) return;
  chatsAt = Date.now();
  const next = new Set<string>([DEFAULT_CHAT_ID, ...EXTRA_CHAT_IDS, ...loadSavedChats()]);
  CHAT_IDS.clear();
  for (const id of next) CHAT_IDS.add(id);
}

const isAllowed = (id: any) => {
  refreshChats();
  return CHAT_IDS.has(String(id ?? ""));
};

function saveChats() {
  try {
    fs.mkdirSync(path.dirname(CHATS_FILE), { recursive: true });
    const tmp = `${CHATS_FILE}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify({ ids: [...CHAT_IDS] }));
    fs.renameSync(tmp, CHATS_FILE);
    chatsAt = Date.now();
  } catch {}
}

function targetList(targets?: any) {
  if (!targets) refreshChats();
  const list = Array.isArray(targets) ? targets : targets ? [targets] : [...CHAT_IDS];
  return [...new Set(list.map((id) => String(id ?? "")).filter(Boolean))];
}
const DONE = /^session\.(idle|execution\.(succeeded|completed|finished))$/;
const FAIL = /^session\.(error|execution\.(failed|errored|error|cancelled|aborted))$/;
const ACTIVITY = /^(message\.|session\.(execution\.started|step\.|tool\.|text\.|reasoning\.|inbox\.|instructions\.))/;
const NOISY = /\.(text|reasoning|tool)\.(delta|progress)$/;
const BLOCK = /^(permission\.asked|question\.asked)$/;
const UNBLOCK = /^(permission\.replied|form\.replied|form\.cancelled|question\.replied|question\.rejected)$/;

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const readJson = (f: string) => { try { return JSON.parse(fs.readFileSync(f, "utf8")); } catch { return null; } };
const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };

// Telegram-created chats are explicitly trusted only for the folder they were created in.
type TrustedNewChat = { dir: string; at: number };
function readNewChatFile(): Record<string, TrustedNewChat> {
  const raw = readJson(NEW_CHATS_FILE);
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const out: Record<string, TrustedNewChat> = {};
  for (const [sid, value] of Object.entries<any>(raw)) {
    if (!/^ses_/i.test(sid) || !value || typeof value !== "object") continue;
    const dir = String(value.dir ?? "");
    if (!dir) continue;
    out[sid] = { dir, at: Number(value.at ?? 0) || 0 };
  }
  return out;
}
function writeNewChatFile(entries: Record<string, TrustedNewChat>) {
  try {
    fs.mkdirSync(path.dirname(NEW_CHATS_FILE), { recursive: true });
    const kept = Object.entries(entries)
      .sort((a, b) => Number(b[1].at ?? 0) - Number(a[1].at ?? 0))
      .slice(0, 500);
    const tmp = `${NEW_CHATS_FILE}.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2, 6)}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(Object.fromEntries(kept)));
    try { fs.renameSync(tmp, NEW_CHATS_FILE); }
    catch {
      try { fs.unlinkSync(NEW_CHATS_FILE); } catch {}
      fs.renameSync(tmp, NEW_CHATS_FILE);
    }
  } catch {}
}
function loadNewChats(dir: string): Map<string, number> {
  const out = new Map<string, number>();
  const want = path.resolve(dir).toLowerCase();
  for (const [sid, value] of Object.entries(readNewChatFile())) {
    if (path.resolve(value.dir).toLowerCase() !== want) continue;
    out.set(sid, Number(value.at ?? 0) || Date.now());
  }
  return out;
}
function rememberNewChat(sid: string, dir: string) {
  const entries = readNewChatFile();
  entries[sid] = { dir, at: Date.now() };
  writeNewChatFile(entries);
}
function forgetNewChat(sid: string) {
  const entries = readNewChatFile();
  if (!entries[sid]) return;
  delete entries[sid];
  writeNewChatFile(entries);
}

// ───────────── Directors: only project/room leads report to Telegram ─────────────
// A prompt or reply is noise when it is an auto-resume prompt or a provider limit/error notice.
const NOISE_ONLY = /^(?:continue|trying that message again\b[\s\S]*|(?:the )?turn ended with an error\b[\s\S]*|(?:context |session |background )?compaction failed\b[\s\S]*|(?:free |workspace )?usage[- ]limit(?:\s+(?:reached|hit|exceeded)\b[\s\S]*|\s*$)|you(?:'ve| have) reached\b[^\n]*(?:spend|usage|free|rate)[- ]limit\b[\s\S]*|rate[- ]limit(?:\s+(?:exceeded|reached|hit)\b[\s\S]*|\s*$)|provider error(?:\s*[:—–-][\s\S]*|\s*$)|temporary usage[- ]limit notice\b[\s\S]*|(?:the )?subagent\(s\)\b[^\n]*(?:temporary usage[- ]limit|connection error|paused)\b[\s\S]*|\[spyhop\][^\n]*(?:usage[- ]limit|rate[- ]limit|free limit|connection error|paused|continues|work continues)[\s\S]*|spyhop:\s+(?:this chat|the previous chat)\b[\s\S]*|(?:the work continues in|the previous chat reached opencode's free limit|this chat hit opencode's free limit)\b[\s\S]*)$/i;
const DIRECTOR_PROMPT = /^\s*You are the Director\b/;
const WORKER_PROMPT = /^\s*You are\b[^\n]{0,240}?(?:\ba (?:SpySwitch|Spyhop) worker\b|\bworker agent\b|\bsubagent\b)/i;
const ROOM_MESSAGE = /^\s*\[(?:From Director|Switch)\]/i;
const SILENT_EVENT = /^(?:session|message)\.(?:compaction|system)(?:\.|$)|^session\.step\.failed$/i;

const idleFailed = (type: string, d: any) =>
  type === "session.idle" &&
  (d?.outcome === "failed" || d?.outcome === "error" || !!d?.error || d?.finish === "error" || d?.status === "error");
const isNoisePrompt = (text: string) => {
  const t = String(text ?? "").trim();
  return t.toLowerCase() === "continue" || NOISE_ONLY.test(t);
};
const isNoiseAssistant = (text: string) => {
  const t = String(text ?? "").trim();
  return !!t && (t.toLowerCase() === "continue" || NOISE_ONLY.test(t));
};
// Director instruction/prompt markers separate a room's lead from its workers.
function directorMarker(text: string): boolean | undefined {
  const t = String(text ?? "").trimStart();
  if (DIRECTOR_PROMPT.test(t)) return true;
  if (WORKER_PROMPT.test(t)) return false;
  return undefined;
}
function cleanAnswer(text: string) {
  const t = String(text ?? "").trim();
  if (!t) return "";
  const out: string[] = [];
  let sep = "";
  for (const part of t.split(/(\n{2,})/)) {
    if (/^\n{2,}$/.test(part)) { if (out.length) sep = part; continue; }
    if (!part.trim() || isNoiseAssistant(part)) continue;
    if (out.length && sep) out.push(sep);
    out.push(part);
    sep = "";
  }
  return out.join("").trim();
}

// Known Directors and workers from Switch's live room + watcher state.
// Only explicit Director mappings are allowed; workers are always denied.
function switchRoles(): { directors: Set<string>; workers: Set<string> } {
  const directors = new Set<string>();
  const workers = new Set<string>();
  const roomLeads = new Set<string>();
  const dash = path.join(process.env.APPDATA || path.join(os.homedir(), "AppData", "Roaming"), "switchdash");
  const rooms = readJson(path.join(dash, "spyhop", "rooms.json"));
  for (const room of Array.isArray(rooms?.rooms) ? rooms.rooms : []) {
    if (room?.sessionId) directors.add(String(room.sessionId));
    if (room?.directorAgentId) roomLeads.add(String(room.directorAgentId).toLowerCase());
  }
  const servers = path.join(dash, "agent-controller", "servers");
  try {
    for (const server of fs.readdirSync(servers)) {
      let watchers: string[] = [];
      try { watchers = fs.readdirSync(path.join(servers, server, "watchers")); } catch { continue; }
      for (const w of watchers) {
        const cfg = readJson(path.join(servers, server, "watchers", w, "config.json"));
        const sid = cfg?.start?.input?.resume?.nativeSessionId;
        if (!sid) continue;
        const instructions = [cfg?.execution?.instructions, cfg?.execution?.context]
          .filter((v): v is string => typeof v === "string")
          .join("\n");
        const verdict = directorMarker(instructions);
        // A watcher only counts as a Director when it is a room's own Director agent.
        // Standalone agents and imported CLI sessions with a Director-style prompt are not rooms.
        if (verdict === true && roomLeads.has(String(w).toLowerCase())) directors.add(String(sid));
        else if (verdict === false) workers.add(String(sid));
      }
    }
  } catch {}
  for (const sid of workers) directors.delete(sid);
  return { directors, workers };
}

// GET JSON from the local OpenCode service (node:http avoids the Spyhop proxy env).
function localApiJson(url: string, headers: Record<string, string>, timeoutMs = 8000): Promise<any> {
  return new Promise((resolve) => {
    try {
      const req = http.get(url, { headers }, (res) => {
        let body = "";
        let done = false;
        const finish = (value: any) => { if (!done) { done = true; resolve(value); } };
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          body += chunk;
          if (body.length > 4 * 1024 * 1024) req.destroy();
        });
        res.on("end", () => {
          if ((res.statusCode ?? 0) < 200 || (res.statusCode ?? 0) >= 300) return finish(null);
          try { finish(JSON.parse(body)); } catch { finish(null); }
        });
      });
      req.setTimeout(timeoutMs, () => req.destroy());
      req.on("error", () => resolve(null));
    } catch {
      resolve(null);
    }
  });
}

type DirectorRole = "director" | "worker" | "unknown";

// Classify by the session's FIRST meaningful user message. Director history
// must start with the Director prompt; worker/relayed prompts are rejected;
// anything else stays unknown, which means denied.
async function historyRole(sid: string): Promise<DirectorRole> {
  try {
    const svc = readJson(path.join(os.homedir(), ".local", "state", "opencode", "service.json"));
    if (!svc?.url || !svc?.password) return "unknown";
    const auth = `Basic ${Buffer.from(`opencode:${svc.password}`).toString("base64")}`;
    const base = String(svc.url).replace(/\/+$/, "");
    const json = await localApiJson(
      `${base}/api/session/${encodeURIComponent(sid)}/message?type=user&order=asc&limit=200`,
      { Authorization: auth },
      3000,
    );
    for (const m of Array.isArray(json?.data) ? json.data : []) {
      const text = String(m?.text ?? "").trim();
      if (!text) continue;
      const verdict = directorMarker(text);
      if (verdict === true) return "director";
      if (verdict === false) return "worker";
      // Relay messages such as `[From Director] ...` never start a Director session.
      if (ROOM_MESSAGE.test(text)) return "worker";
      return "unknown";
    }
  } catch {}
  return "unknown";
}

function debugLog(msg: string) {
  try {
    const file = path.join(TMP, "ocn-debug.log");
    try { if (fs.statSync(file).size > 200000) fs.unlinkSync(file); } catch {}
    fs.appendFileSync(file, `${new Date().toISOString()} ${msg}\n`);
  } catch {}
}

function hash(text: string) {
  let h = 0;
  for (let i = 0; i < text.length; i++) h = (h * 31 + text.charCodeAt(i)) | 0;
  return Math.abs(h).toString(36);
}

// One owner per lock file, even when several plugin instances share one process.
function claim(file: string, id: string, staleMs = 45000): "new" | "yes" | "no" {
  const now = Date.now();
  const cur = readJson(file);
  if (cur?.id === id) {
    try { fs.writeFileSync(file, JSON.stringify({ id, pid: process.pid, ts: now })); } catch {}
    return "yes";
  }
  if (cur?.id && alive(cur.pid) && now - (cur.ts ?? 0) <= staleMs) return "no";

  const acquire = `${file}.acq`;
  try {
    try {
      const st = fs.statSync(acquire);
      if (now - st.mtimeMs > 10000) fs.unlinkSync(acquire);
    } catch {}
    const fd = fs.openSync(acquire, "wx");
    try {
      const again = readJson(file);
      if (again?.id && again.id !== id && alive(again.pid) && now - (again.ts ?? 0) <= staleMs) return "no";
      fs.writeFileSync(file, JSON.stringify({ id, pid: process.pid, ts: now }));
      return "new";
    } finally {
      try { fs.closeSync(fd); } catch {}
      try { fs.unlinkSync(acquire); } catch {}
    }
  } catch {
    return "no";
  }
}
// ───── forms: OpenCode asks selectable questions, answered from Telegram ─────
function shortToken(text: string) {
  return hash(`${text}-${Date.now()}-${Math.random()}`).slice(0, 8);
}
const readForm = (token: string) => readJson(FORM_FILE(token));
function writeForm(st: any) {
  try {
    st.updated = Date.now();
    const tmp = `${FORM_FILE(st.token)}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(st));
    fs.renameSync(tmp, FORM_FILE(st.token));
  } catch {}
}

function formToken(formID: string, sessionID: string) {
  return hash(`${formID}:${sessionID}`).slice(0, 10);
}

function fieldLabel(f: any) {
  return String(f?.title || f?.description || f?.key || "Question");
}
function optionsOf(f: any) {
  return Array.isArray(f?.options) ? f.options.filter((o: any) => o && o.value !== undefined) : [];
}
const isMulti = (f: any) => f?.type === "multiselect";
const isBool = (f: any) => f?.type === "boolean";
const isNum = (f: any) => f?.type === "number" || f?.type === "integer";

function opencodeBin() {
  return process.env.OPENCODE_BIN || process.execPath;
}
async function apiCall(method: "post" | "delete", route: string, body?: any) {
  const args = ["api", method, route];
  if (body !== undefined) args.push("--data", JSON.stringify(body));
  await runFile(opencodeBin(), args, { timeout: 20000, windowsHide: true });
}

// one screen for the current form field, with tappable options
function formView(st: any) {
  const f = st.fields[st.index] ?? {};
  const visible = st.fields.filter((x: any) => !x.hidden);
  const total = visible.length || 1;
  const pos = Math.max(1, visible.findIndex((x: any) => x.key === f.key) + 1);
  const opts = optionsOf(f);
  const chosen = st.answers[f.key];
  const selected = isMulti(f)
    ? new Set<any>(Array.isArray(chosen) ? chosen : [])
    : new Set<any>(chosen !== undefined ? [chosen] : []);
  const rows: any[][] = [];
  let hint = "";

  if (opts.length) {
    opts.slice(0, 8).forEach((o: any, i: number) => {
      const mark = isMulti(f) ? (selected.has(o.value) ? "☑" : "☐") : selected.has(o.value) ? "✅" : "•";
      rows.push([{ text: `${mark} ${String(o.label ?? o.value).slice(0, 40)}`, callback_data: `${isMulti(f) ? "m" : "f"}:${st.token}:${st.index}:${i}` }]);
    });
    if (isMulti(f)) rows.push([{ text: "✅ Done", callback_data: `m:${st.token}:${st.index}:done` }]);
    if (f.custom !== false) rows.push([{ text: "✏️ Type my own", callback_data: `f:${st.token}:${st.index}:custom` }]);
    hint = isMulti(f) ? "\nTap options, then Done. Or type your own answer." : "\nTap one, or type your own answer.";
  } else if (isBool(f)) {
    rows.push([{ text: "✅ Yes", callback_data: `f:${st.token}:${st.index}:yes` }, { text: "❌ No", callback_data: `f:${st.token}:${st.index}:no` }]);
    hint = "\nTap Yes or No, or type yes/no.";
  } else if (isNum(f)) {
    hint = "\nType a number.";
  } else {
    hint = "\nType your answer.";
  }
  if (f.required === false) rows.push([{ text: "⏭ Skip", callback_data: `f:${st.token}:${st.index}:skip` }]);
  const nav: any[] = [];
  if (st.index > 0) nav.push({ text: "↩️ Back", callback_data: `f:${st.token}:${st.index}:back` });
  nav.push({ text: "✖ Cancel", callback_data: `f:${st.token}:${st.index}:cancel` });
  rows.push(nav);

  const labels = new Map(st.fields.map((x: any) => [x.key, fieldLabel(x)]));
  const done = Object.entries(st.answers)
    .filter(([, v]) => v !== undefined && v !== "")
    .map(([k, v]) => `${labels.get(k) ?? k}: ${Array.isArray(v) ? v.join(", ") : v}`)
    .join(" · ");
  const head = `<b>❓ ${esc(st.project)}</b> · ${esc(st.title || "question")} (${pos}/${total})`;
  const desc = f.description && f.description !== f.title ? `\n<i>${esc(f.description)}</i>` : "";
  const html = `${head}\n\n<b>${esc(fieldLabel(f))}</b>${desc}${hint}` + (done ? `\n\n<i>${esc(clip(done, 200))}</i>` : "");
  return { html, extra: rows.length ? { reply_markup: { inline_keyboard: rows } } : {} };
}

async function editFormMessages(st: any, html: string, extra: any = {}) {
  const entries = Object.entries<any>(st.msgs ?? {});
  const results = await Promise.all(entries.map(([chatId, mid]) => editRich(chatId, Number(mid), html, extra).catch(() => null)));
  for (const r of results) if (r && r.ok === false) debugLog(`edit failed: ${String(r.description ?? JSON.stringify(r)).slice(0, 200)}`);
  if (!entries.length && st.chatId) await sendRich(html, extra, [st.chatId]).catch(() => null);
}

async function showFormStep(st: any) {
  const view = formView(st);
  writeForm(st);
  await editFormMessages(st, view.html, view.extra);
}

function nextField(st: any) {
  let i = st.index + 1;
  while (i < st.fields.length && st.fields[i]?.hidden) i++;
  return i;
}

function prevField(st: any, from: number) {
  let i = from - 1;
  while (i >= 0 && st.fields[i]?.hidden) i--;
  return Math.max(0, i);
}

function reviewView(st: any) {
  const lines = st.fields
    .filter((f: any) => !f.hidden)
    .map((f: any) => {
      const v = st.answers[f.key];
      const shown = v === undefined ? "—" : Array.isArray(v) ? v.join(", ") : String(v);
      return `• <b>${esc(fieldLabel(f))}</b>: ${esc(shown)}`;
    });
  const html =
    `<b>📋 ${esc(st.project)}</b> · review\n<i>${esc(st.title || "question")}</i>\n\n` +
    lines.join("\n") +
    "\n\nCheck the answers, then submit.";
  const extra = {
    reply_markup: {
      inline_keyboard: [
        [{ text: "✅ Submit", callback_data: `f:${st.token}:review:submit` }],
        [{ text: "↩️ Back", callback_data: `f:${st.token}:review:back` }, { text: "✖ Cancel", callback_data: `f:${st.token}:review:cancel` }],
      ],
    },
  };
  return { html, extra };
}

async function showFormReview(st: any) {
  const view = reviewView(st);
  writeForm(st);
  await editFormMessages(st, view.html, view.extra);
}

async function cancelForm(st: any) {
  try { await apiCall("delete", `/api/session/${st.sessionID}/form/${st.id}`); } catch {}
  st.done = true;
  writeForm(st);
  await editFormMessages(st, `<b>✖ ${esc(st.project)}</b> · cancelled`);
  try { fs.unlinkSync(FORM_FILE(st.token)); } catch {}
}

async function submitForm(st: any) {
  try {
    await apiCall("post", `/api/session/${st.sessionID}/form/${st.id}/reply`, { answer: st.answers });
    st.done = true;
    writeForm(st);
    await editFormMessages(st, `<b>✅ ${esc(st.project)}</b> · answered\n<i>${esc(st.title || "question")}</i>`);
    try { fs.unlinkSync(FORM_FILE(st.token)); } catch {}
  } catch (err: any) {
    await editFormMessages(
      st,
      `<b>⚠️ ${esc(st.project)}</b> · could not answer\n${esc(String(err?.message ?? err).slice(0, 250))}`,
    );
  }
}

async function applyFormAnswer(st: any, value: any) {
  const f = st.fields[st.index] ?? {};
  st.answers[f.key] = value;
  st.awaitText = undefined;
  st.index = nextField(st);
  if (st.index >= st.fields.length) return showFormReview(st);
  return showFormStep(st);
}

async function createForm(form: any, project: string) {
  const token = formToken(String(form.id ?? ""), String(form.sessionID ?? ""));
  const fields = Array.isArray(form.fields) ? form.fields : [];
  if (!fields.length) return;
  const st: any = {
    token,
    id: String(form.id ?? ""),
    sessionID: String(form.sessionID ?? ""),
    project,
    title: String(form.title ?? ""),
    fields,
    answers: {},
    index: 0,
    msgs: {},
    at: Date.now(),
  };
  const existing = readForm(token);
  if (existing && !existing.done && Object.keys(existing.msgs ?? {}).length) return;
  while (st.index < fields.length && fields[st.index]?.hidden) st.index++;
  if (st.index >= fields.length) return;
  writeForm(st);
  const view = formView(st);
  const list = targetList();
  const results = await sendRich(view.html, view.extra, list);
  results.forEach((res: any, i: number) => {
    const mid = res?.result?.message_id;
    if (mid) st.msgs[list[i]] = mid;
  });
  writeForm(st);
}

function activeFormForChat(chatId: string) {
  let best: any;
  try {
    for (const name of fs.readdirSync(TMP)) {
      if (!/^ocn-form-[a-z0-9]+\.json$/i.test(name)) continue;
      const st = readJson(path.join(TMP, name));
      if (!st || st.done || !st.msgs?.[chatId]) continue;
      if (Date.now() - (st.updated ?? st.at ?? 0) > 30 * 60000) continue;
      if (!best || (st.updated ?? 0) > (best.updated ?? 0)) best = st;
    }
  } catch {}
  return best;
}

function optionValue(f: any, text: string): { ok: boolean; value?: any } {
  const t = String(text ?? "").trim();
  if (isBool(f)) {
    if (/^(y|yes|true|1|ok|allow)$/i.test(t)) return { ok: true, value: true };
    if (/^(n|no|false|0|deny)$/i.test(t)) return { ok: true, value: false };
    return { ok: false };
  }
  if (isNum(f)) {
    const n = Number(t.replace(/,/g, ""));
    if (!Number.isFinite(n)) return { ok: false };
    return { ok: true, value: f.type === "integer" ? Math.trunc(n) : n };
  }
  const opts = optionsOf(f);
  if (isMulti(f)) {
    const picked = t.split(",").map((x) => x.trim()).filter(Boolean);
    const values = picked.map((p) => {
      const hit = opts.find((o: any) => String(o.value).toLowerCase() === p.toLowerCase() || String(o.label ?? "").toLowerCase() === p.toLowerCase());
      return hit ? hit.value : p;
    });
    return { ok: true, value: values };
  }
  if (opts.length) {
    const hit = opts.find((o: any) => String(o.value).toLowerCase() === t.toLowerCase() || String(o.label ?? "").toLowerCase() === t.toLowerCase());
    if (hit) return { ok: true, value: hit.value };
    if (f.custom) return { ok: true, value: t };
    return { ok: false };
  }
  return { ok: true, value: t };
}

const readAutoShot = () => {
  const v = readJson(AUTOSHOT);
  return typeof v?.on === "boolean" ? v.on : AUTO_SHOT_DEFAULT;
};
const writeAutoShot = (on: boolean) => {
  try { fs.writeFileSync(AUTOSHOT, JSON.stringify({ on })); } catch {}
};

async function tg(method: string, body: any, ms = 10000) {
  for (let attempt = 0; ; attempt++) {
    let res: any = null;
    try {
      const r = await fetch(`${API}/${method}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(ms),
      });
      res = await r.json().catch(() => null);
    } catch (err) {
      if (attempt < 1) { await sleep(1000); continue; }
      throw err;
    }
    if (res?.ok) return res;
    const retryAfter = Number(res?.parameters?.retry_after ?? 0);
    if (attempt < 2 && (res?.error_code === 429 || Number(res?.error_code) >= 500)) {
      await sleep(retryAfter ? retryAfter * 1000 : 1200 * (attempt + 1));
      continue;
    }
    return res;
  }
}
const clip = (text: string, n: number) => {
  const s = String(text ?? "");
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
};

function splitText(text: string, max: number) {
  const parts: string[] = [];
  let rest = String(text ?? "").trim();
  while (rest.length > max) {
    let cut = rest.lastIndexOf("\n\n", max);
    if (cut < max * 0.5) cut = rest.lastIndexOf("\n", max);
    if (cut < max * 0.5) cut = rest.lastIndexOf(" ", max);
    if (cut < max * 0.5) cut = max;
    parts.push(rest.slice(0, cut).trim());
    rest = rest.slice(cut).trim();
  }
  if (rest) parts.push(rest);
  return parts.length ? parts : [""];
}

const esc = (text: string) =>
  String(text ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function mdToHtml(text: string) {
  const stash: string[] = [];
  const keep = (html: string) => `\u0000${stash.push(html) - 1}\u0000`;
  let s = esc(text);
  s = s.replace(/```[^\n]*\n([\s\S]*?)```/g, (_m, code) => keep(`<pre>${String(code).replace(/\n$/, "")}</pre>`));
  s = s.replace(/`([^`\n]+)`/g, (_m, code) => keep(`<code>${code}</code>`));
  s = s.replace(/^#{1,6}\s+(.+)$/gm, (_m, h) => `<b>${String(h).replace(/\*\*/g, "")}</b>`);
  s = s.replace(/^\s*[-*]\s+\[ \]\s+/gm, "☐ ");
  s = s.replace(/^\s*[-*]\s+\[[xX]\]\s+/gm, "☑ ");
  s = s.replace(/^\s*[-*]\s+/gm, "• ");
  s = s.replace(/^&gt;\s?/gm, "▎ ");
  s = s.replace(/^---+$/gm, "────────");
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2">$1</a>');
  s = s.replace(/\u0000(\d+)\u0000/g, (_m, i) => stash[Number(i)] ?? "");
  return s;
}

const plainOf = (html: string) =>
  String(html ?? "")
    .replace(/<[^>]*>/g, "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");

async function sendOne(chatId: string, html: string, extra: any = {}) {
  const body = `${RULE}\n${String(html ?? "")}`;
  const res = await tg("sendMessage", {
    chat_id: chatId,
    text: body.slice(0, 4000),
    parse_mode: "HTML",
    disable_notification: false,
    ...extra,
  }).catch(() => null);
  if (res?.ok) return res;
  if (!res || res.ok !== false) return res;
  const fallback = await tg("sendMessage", {
    chat_id: chatId,
    text: plainOf(body).slice(0, 4000),
    disable_notification: false,
    ...extra,
  }).catch(() => null);
  if (fallback?.ok) return fallback;
  const why = String(res?.description ?? fallback?.description ?? "Telegram rejected the message").slice(0, 200);
  debugLog(`send failed chat=${chatId}: ${why}`);
  if (String(chatId) !== DEFAULT_CHAT_ID) {
    await tg("sendMessage", {
      chat_id: DEFAULT_CHAT_ID,
      text: `⚠️ Could not send to ${chatId}: ${why}`.slice(0, 400),
    }).catch(() => {});
  }
  return fallback;
}

async function sendRich(html: string, extra: any = {}, targets?: any) {
  const list = targetList(targets);
  const results = await Promise.allSettled(list.map((chatId) => sendOne(chatId, html, extra)));
  return results.map((r) => (r.status === "fulfilled" ? r.value : null));
}

async function sendRichLong(title: string, body: string, extra: any = {}, targets?: any) {
  const list = targetList(targets);
  const ids: Record<string, number> = {};
  await Promise.all(list.map(async (chatId) => {
    const parts = splitText(body, 3000);
    const n = parts.length;
    for (let i = 0; i < n; i++) {
      const head = n > 1 ? `${title} (${i + 1}/${n})` : title;
      const html = `<b>${esc(head)}</b>` + (parts[i] ? `\n\n${mdToHtml(parts[i])}` : "");
      const res = await sendOne(chatId, html, i === n - 1 ? extra : {});
      const mid = res?.result?.message_id;
      if (mid) ids[chatId] = mid;
      if (i < n - 1) await sleep(350);
    }
  }));
  return ids;
}

async function editRich(chatId: string, messageId: number, html: string, extra: any = {}) {
  const body = `${RULE}\n${String(html ?? "")}`;
  const res = await tg("editMessageText", {
    chat_id: chatId,
    message_id: messageId,
    text: body.slice(0, 4000),
    parse_mode: "HTML",
    ...extra,
  }).catch(() => null);
  if (res?.ok) return res;
  if (String(res?.description ?? "").toLowerCase().includes("not modified")) return { ok: true };
  if (!res || res.ok !== false) return res;
  return tg("editMessageText", {
    chat_id: chatId,
    message_id: messageId,
    text: plainOf(body).slice(0, 4000),
    ...extra,
  }).catch(() => {});
}

async function deleteRich(chatId: string, messageId: number) {
  await tg("deleteMessage", { chat_id: chatId, message_id: messageId }).catch(() => {});
}

async function sendPhoto(file: string, caption = "", targets?: any) {
  const buffer = fs.readFileSync(file);
  const ext = path.extname(file).toLowerCase();
  const mime = ext === ".jpg" || ext === ".jpeg" ? "image/jpeg" : "image/png";
  const asDoc = buffer.length > 9 * 1024 * 1024;
  const list = targetList(targets);
  const post = async (chatId: string, doc: boolean) => {
    for (let attempt = 0; ; attempt++) {
      const fields: Record<string, string> = { chat_id: chatId, disable_notification: "false" };
      if (caption) fields.caption = caption.slice(0, 1024);
      const json: any = await postMultipart(
        `${API}/${doc ? "sendDocument" : "sendPhoto"}`,
        fields,
        { name: doc ? "document" : "photo", filename: path.basename(file), type: mime, data: buffer },
        60000,
      );
      if (json?.ok) return json;
      const after = Number(json?.parameters?.retry_after ?? 0);
      if (attempt < 2 && json?.error_code === 429) {
        await sleep((after || 1) * 1000);
        continue;
      }
      return json;
    }
  };
  const results = await Promise.allSettled(list.map(async (chatId) => {
    const res = await post(chatId, asDoc);
    if (res?.ok) return res;
    if (!asDoc) {
      const doc = await post(chatId, true);
      if (doc?.ok) return doc;
      throw new Error(String(doc?.description || "Telegram rejected the screenshot"));
    }
    throw new Error(String(res?.description || "Telegram rejected the screenshot"));
  }));
  const failed = results.find((r): r is PromiseRejectedResult => r.status === "rejected");
  if (failed) throw failed.reason;
  return results;
}

function findLocalUrl(text: string): string | undefined {
  const m = String(text ?? "").match(/(?:https?:\/\/)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0)(?::\d{2,5})?(?:\/[^\s<>"'`)\]]*)?/i);
  if (!m) return;
  let url = m[0].replace(/[.,;:]+$/, "");
  if (!/^https?:\/\//i.test(url)) url = `http://${url}`;
  return url;
}

function normalizeUrl(raw: string) {
  const url = String(raw ?? "").trim();
  if (/^\d{2,5}$/.test(url)) return `http://localhost:${url}`;
  return /^https?:\/\//i.test(url) ? url : `http://${url}`;
}

function findBrowser(): string | undefined {
  const candidates = [
    process.env.OC_BROWSER_PATH,
    path.join(process.env.ProgramFiles ?? "", "Microsoft/Edge/Application/msedge.exe"),
    path.join(process.env["ProgramFiles(x86)"] ?? "", "Microsoft/Edge/Application/msedge.exe"),
    path.join(process.env.LOCALAPPDATA ?? "", "Microsoft/Edge/Application/msedge.exe"),
    path.join(process.env.ProgramFiles ?? "", "Google/Chrome/Application/chrome.exe"),
    path.join(process.env["ProgramFiles(x86)"] ?? "", "Google/Chrome/Application/chrome.exe"),
    path.join(process.env.LOCALAPPDATA ?? "", "Google/Chrome/Application/chrome.exe"),
  ].filter(Boolean) as string[];
  return candidates.find((file) => { try { return fs.existsSync(file); } catch { return false; } });
}

function cleanupShot(shot: { dir?: string }) {
  try { if (shot.dir) fs.rmSync(shot.dir, { recursive: true, force: true }); } catch {}
}

async function sendShot(shot: { file: string; dir: string; label?: string }, caption: string, targets?: any) {
  try { await sendPhoto(shot.file, caption, targets); } finally { cleanupShot(shot); }
}

async function sendShots(shots: Array<{ file: string; dir: string; label?: string }>, caption: string, targets?: any) {
  if (!shots.length) return;
  const dir = shots[0].dir;
  try {
    await Promise.all(shots.map((shot, i) =>
      sendPhoto(shot.file, i === 0 ? caption : `${caption} · ${shot.label ?? `monitor ${i + 1}`}`, targets),
    ));
  } finally {
    cleanupShot({ dir });
  }
}

function pngSize(file: string) {
  let fd = -1;
  try {
    fd = fs.openSync(file, "r");
    const b = Buffer.alloc(24);
    fs.readSync(fd, b, 0, 24, 0);
    return { w: b.readUInt32BE(16), h: b.readUInt32BE(20) };
  } catch {
    return { w: 0, h: 0 };
  } finally {
    if (fd >= 0) { try { fs.closeSync(fd); } catch {} }
  }
}

// capture every monitor as its own image, in one PowerShell run
async function screenShots() {
  const dir = fs.mkdtempSync(path.join(TMP, "ocn-shot-"));
  const dirEsc = dir.replace(/'/g, "''");
  const ps = [
    "$ErrorActionPreference='Stop'",
    "Add-Type @'",
    "using System;",
    "using System.Runtime.InteropServices;",
    "public class OcnDpi {",
    "  [DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware();",
    "  [DllImport(\"user32.dll\")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr ctx);",
    "}",
    "'@",
    "try { [OcnDpi]::SetThreadDpiAwarenessContext([IntPtr]-4) | Out-Null } catch {}",
    "try { [OcnDpi]::SetProcessDPIAware() | Out-Null } catch {}",
    "Add-Type -AssemblyName System.Windows.Forms",
    "Add-Type -AssemblyName System.Drawing",
    "$i=0",
    "foreach ($s in [System.Windows.Forms.Screen]::AllScreens) {",
    "  $b=$s.Bounds",
    "  $bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height",
    "  $g=$null",
    "  try {",
    "    $g=[System.Drawing.Graphics]::FromImage($bmp)",
    "    $g.CopyFromScreen($b.Left,$b.Top,0,0,$b.Size)",
    `    $bmp.Save('${dirEsc}\\monitor-' + $i + '.png',[System.Drawing.Imaging.ImageFormat]::Png)`,
    "  } finally {",
    "    if ($g) { $g.Dispose() }",
    "    $bmp.Dispose()",
    "  }",
    "  $i++",
    "}",
  ].join("\n");
  try {
    await runFile("powershell.exe", ["-NoProfile", "-NonInteractive", "-STA", "-Command", ps], {
      timeout: 30000,
      windowsHide: true,
      maxBuffer: 1024 * 1024,
    });
  } catch (err: any) {
    cleanupShot({ dir });
    throw new Error(`screen capture failed: ${describeError(err).slice(0, 300)}`);
  }
  const files = fs.readdirSync(dir)
    .filter((f) => /^monitor-\d+\.png$/i.test(f))
    .sort((a, b) => Number((a.match(/(\d+)/) ?? [])[1] ?? 0) - Number((b.match(/(\d+)/) ?? [])[1] ?? 0));
  if (!files.length) {
    cleanupShot({ dir });
    throw new Error("screen capture produced no files");
  }
  return files.map((f, i) => {
    const size = pngSize(path.join(dir, f));
    const label = size.w ? `monitor ${i + 1} · ${size.w}×${size.h}` : `monitor ${i + 1}`;
    return { file: path.join(dir, f), dir, label };
  });
}

async function webShot(url: string) {
  const browser = findBrowser();
  if (!browser) throw new Error("no Edge or Chrome found (set OC_BROWSER_PATH)");
  const dir = fs.mkdtempSync(path.join(TMP, "ocn-shot-"));
  const file = path.join(dir, "web.png");
  const profile = path.join(dir, "profile");
  const args = [
    "--headless=new",
    "--disable-gpu",
    "--hide-scrollbars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    `--window-size=${SHOT_WIDTH},${SHOT_HEIGHT}`,
    "--virtual-time-budget=5000",
    `--user-data-dir=${profile}`,
    `--screenshot=${file}`,
    url,
  ];
  try {
    try {
      await runFile(browser, args, { timeout: 45000, windowsHide: true, maxBuffer: 4 * 1024 * 1024 });
    } catch (err) {
      if (!fs.existsSync(file)) throw err;
    }
  } catch (err: any) {
    cleanupShot({ dir });
    throw new Error(`website screenshot failed: ${String(err?.message ?? err).slice(0, 200)}`);
  }
  if (!fs.existsSync(file)) {
    cleanupShot({ dir });
    throw new Error("website screenshot produced no file");
  }
  return { file, dir, label: url };
}

const dur = (ms: number) => {
  const s = Math.max(0, Math.round(ms / 1000)), m = Math.floor(s / 60), h = Math.floor(m / 60);
  if (s < 1) return "<1s";
  return h ? `${h}h ${m % 60}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
};

function todoInfo(todos?: any[]) {
  if (!todos?.length) return "";
  const done = todos.filter((t) => t.status === "completed").length;
  const pct = Math.round((done / todos.length) * 100);
  const bar = "▓".repeat(Math.round(pct / 10)) + "░".repeat(10 - Math.round(pct / 10));
  const cur = todos.find((t) => t.status === "in_progress");
  const now = cur ? `\n   ➜ ${cur.content ?? cur.title ?? ""}` : "";
  return `\n   ${bar} ${done}/${todos.length} (${pct}%)${now}`;
}

function askText(type: string, d: any): string {
  if (type === "permission.asked") {
    const res = Array.isArray(d.resources) ? d.resources.slice(0, 2) : [];
    const what = [d.action ?? d.permission, ...res].filter(Boolean).join(" ");
    return what ? `wants permission: ${what}` : "wants permission to do something";
  }
  const q = d.form?.title ?? d.form?.description ?? d.form?.questions?.[0]?.question
    ?? d.questions?.[0]?.question ?? d.question ?? d.title;
  return q ? `asks: ${String(q)}` : "";
}

// all live OpenCode plugin instances (each writes its own state file)
function live(): any[] {
  const out: any[] = [];
  for (const f of fs.readdirSync(TMP)) {
    if (!/^ocn-\d+-[a-z0-9]+-[a-z0-9]+\.json$/i.test(f)) continue;
    const full = path.join(TMP, f);
    const st = readJson(full);
    if (!st?.id || !alive(st.pid) || Date.now() - (st.updated ?? 0) > 45000) {
      try { fs.unlinkSync(full); } catch {}
      continue;
    }
    out.push(st);
  }
  return out;
}

// send a job to the exact plugin instance that owns the session
function queue(id: string, job: any) {
  const name = `ocn-in-${id}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}.json`;
  fs.writeFileSync(path.join(TMP, name), JSON.stringify(job));
}

function tabTag(sid: string) {
  const body = String(sid).replace(/^ses_/i, "");
  return (body.slice(-4) || "????").toLowerCase();
}

// the API's busy/idle timestamps are authoritative; local events can miss a finish
function liveStatus(s: any): string {
  const st = String(s?.status ?? "idle");
  const seen = Number(s?.apiSeen ?? 0);
  if (!seen || Date.now() - seen >= 90000) return st;
  if (s.apiBusy === false && (st === "running" || st === "waiting") && Date.now() - Number(s?.last ?? 0) > 60000) {
    return "idle";
  }
  // a run marked busy for over 45 minutes with no update for 10 minutes is orphaned
  if (
    s.apiBusy === true &&
    (st === "running" || st === "waiting") &&
    Date.now() - Number(s.apiBusyAt ?? 0) > 45 * 60000 &&
    Date.now() - Number(s.apiUpdated ?? 0) > 10 * 60000
  ) {
    return "idle";
  }
  return st;
}

// one button per session, so several tabs in the same folder are all reachable
function targetOptions() {
  const out: any[] = [];
  const cutoff = Date.now() - 6 * 3600 * 1000;
  for (const st of live()) {
    let count = 0;
    for (const [sid, s] of Object.entries<any>(st.sessions)) {
      if (sid === "main" || s.child || s.worker || !s.director) continue;
      const status = liveStatus(s);
      const last = Number(s.last ?? st.updated ?? 0);
      const active = status === "running" || status === "waiting" || status === "done" || status === "error";
      if (!active && last < cutoff) continue;
      out.push({
        id: st.id,
        pid: st.pid,
        project: st.project,
        sessionID: sid,
        last,
        status,
        startedAt: s.startedAt ?? last,
        waitingSince: s.waitingSince,
        todos: s.todos,
      });
      count++;
    }
  }
  // the same session can appear in two state files; keep the freshest copy
  const seen = new Map<string, any>();
  for (const t of out) {
    const key = String(t.sessionID);
    const cur = seen.get(key);
    if (!cur || t.last > cur.last) seen.set(key, t);
  }
  const rank = (t: any) => (t.status === "running" ? 0 : t.status === "waiting" ? 1 : t.status === "error" ? 2 : 3);
  return [...seen.values()].sort((a, b) => rank(a) - rank(b) || b.last - a.last).slice(0, 10);
}

function targetLabel(t: any, dup = false) {
  const icon = t.status === "running" ? "🔄" : t.status === "waiting" ? "❓" : t.status === "error" ? "❌" : t.status === "done" ? "✅" : "⚪";
  const elapsed = t.status === "running" ? ` · ${dur(Date.now() - (t.startedAt ?? Date.now()))}` : "";
  const tag = dup ? ` #${tabTag(t.sessionID)}` : "";
  return `${icon} ${t.project}${tag}${elapsed}`.slice(0, 48);
}

// labels for a list, tagging duplicates so same-folder tabs are distinguishable
function targetLabels(targets: any[]) {
  const counts = new Map<string, number>();
  for (const t of targets) counts.set(String(t.project), (counts.get(String(t.project)) ?? 0) + 1);
  return targets.map((t) => targetLabel(t, (counts.get(String(t.project)) ?? 0) > 1));
}

// one entry per folder, for creating a new chat
function projectOptions() {
  const byDir = new Map<string, any>();
  for (const st of live()) {
    const dir = String(st.dir ?? "");
    if (!dir) continue;
    const key = dir.toLowerCase();
    const last = Number(st.updated ?? 0);
    const cur = byDir.get(key);
    if (cur && last <= cur.last) continue;
    byDir.set(key, {
      id: st.id,
      project: st.project,
      dir,
      last,
      sessions: Object.keys(st.sessions ?? {}).filter((sid) => {
        const s: any = st.sessions?.[sid];
        return sid !== "main" && s?.director && !s?.child && !s?.worker;
      }).length,
    });
  }
  return [...byDir.values()].sort((a, b) => b.last - a.last).slice(0, 10);
}

function projectLabels(list: any[]) {
  const counts = new Map<string, number>();
  for (const t of list) counts.set(String(t.project), (counts.get(String(t.project)) ?? 0) + 1);
  return list.map((t) => {
    const dup = (counts.get(String(t.project)) ?? 0) > 1;
    const tag = dup ? ` #${hash(String(t.dir)).slice(0, 4)}` : "";
    const chats = t.sessions ? ` · ${t.sessions} chat${t.sessions === 1 ? "" : "s"}` : "";
    return `${t.project}${tag}${chats}`.slice(0, 48);
  });
}

// which session should a Telegram prompt go to?
function pickTarget(pinned?: string) {
  const match = (st: any) => !pinned || String(st.project).toLowerCase() === pinned.toLowerCase();
  let best: any;
  for (const st of live()) {
    if (!match(st)) continue;
    for (const [sid, s] of Object.entries<any>(st.sessions)) {
      if (sid === "main" || s.child || s.worker || !s.director) continue;
      const busy = liveStatus(s) === "running" || liveStatus(s) === "waiting";
      const score = busy ? 1 : 0;
      if (!best || score > best.score || (score === best.score && s.last > best.last)) {
        best = { id: st.id, pid: st.pid, project: st.project, sessionID: sid, last: s.last, score };
      }
    }
  }
  if (best) return best;
  return undefined;
}

function pendingPermissions() {
  const list: any[] = [];
  for (const st of live())
    for (const s of Object.values<any>(st.sessions))
      if (s.director && !s.child && !s.worker && s.pending?.requestID) list.push({ id: st.id, pid: st.pid, project: st.project, since: s.waitingSince ?? 0, ...s.pending });
  return list.sort((a, b) => b.since - a.since);
}

function report(detail: boolean) {
  const rows: Array<{ st: any; sid: string; s: any }> = [];
  for (const st of live()) {
    for (const [sid, s] of Object.entries<any>(st.sessions)) {
      if (sid === "main" || s.child || s.worker || !s.director) continue;
      const status = liveStatus(s);
      const idleFor = Date.now() - (s.last ?? s.endedAt ?? 0);
      if (status === "idle" && idleFor > 300000) continue;
      if (s.endedAt && Date.now() - s.endedAt > 3600000) continue;
      rows.push({ st, sid, s });
    }
  }
  const counts = new Map<string, number>();
  for (const r of rows) counts.set(String(r.st.project), (counts.get(String(r.st.project)) ?? 0) + 1);
  const lines: string[] = [];
  for (const { st, sid, s } of rows) {
    const name = (counts.get(String(st.project)) ?? 0) > 1 ? `${st.project} #${tabTag(sid)}` : String(st.project);
    const idleFor = Date.now() - (s.last ?? s.endedAt ?? 0);
    const status = liveStatus(s);
    const icon = status === "running" ? "🔄" : status === "done" ? "✅" : status === "error" ? "❌" : status === "waiting" ? "❓" : "⚪";
    let line: string;
    if (status === "waiting") {
      line = `${icon} ${name}: waiting for you · ${dur(Date.now() - s.waitingSince)}\n   ${s.waitMsg ?? ""}`;
    } else if (status === "idle") {
      line = `${icon} ${name}: idle · last active ${dur(idleFor)}`;
    } else {
      const elapsed = dur((s.endedAt ?? Date.now()) - s.startedAt);
      const quiet = status === "running" && Date.now() - s.last > 120000 ? ` (quiet ${dur(Date.now() - s.last)})` : "";
      line = `${icon} ${name}: ${status} · ${elapsed}${quiet}${todoInfo(s.todos)}`;
      if (detail && status === "running" && !s.todos?.length) line += "\n   (no todo list, so no % available)";
    }
    lines.push(line);
  }
  return lines.length ? lines.join("\n\n") : "💤 Nothing running right now.";
}

export default {
  id: "telegram-notify",
  setup(ctx: any) {
    const dir = ctx.location?.directory ?? "opencode";
    const project = path.basename(dir);
    const lowerDir = path.resolve(dir).toLowerCase();
    if (IGNORE_ROOTS.some((root) => lowerDir === root || lowerDir.startsWith(`${root}${path.sep}`))) {
      return () => {};
    }
    const instanceId = `${process.pid}-${hash(dir)}-${Math.random().toString(36).slice(2, 6)}`;
    const mine = path.join(TMP, `ocn-${instanceId}.json`);
    const notifyFile = path.join(TMP, `ocn-notify-${hash(dir)}.json`);
    const ac = new AbortController();
    const startedAt = Date.now();
    const sessions: Record<string, any> = {};
    const recent: string[] = [];
    const unknownAt = new Map<string, number>();
    let pinned: string | undefined;
    let autoShot = readAutoShot();
    let notifyUntil = 0;
    let notifyOwner = false;

    // Director classification is deny-by-default: only sessions proven to be a
    // room/project Director are tracked. Children and workers are denied for good.
    const verifiedDirectors = new Set<string>();
    const deniedSessions = new Map<string, "child" | "worker">();
    const newChats = loadNewChats(dir);
    let roleMap = { directors: new Set<string>(), workers: new Set<string>(), at: 0 };

    function mappedRoles() {
      if (Date.now() - roleMap.at > 5000) {
        const roles = switchRoles();
        roleMap = { ...roles, at: Date.now() };
      }
      return roleMap;
    }

    function markDenied(sid: string, reason: "child" | "worker") {
      if (!sid || sid === "main") return;
      const prev = deniedSessions.get(sid);
      deniedSessions.set(sid, reason);
      verifiedDirectors.delete(sid);
      if (newChats.delete(sid)) forgetNewChat(sid);
      if (sessions[sid]) delete sessions[sid];
      if (prev !== reason) debugLog(`director deny session=${sid} reason=${reason}`);
    }

    function markVerified(sid: string, source: string) {
      if (!sid || sid === "main" || deniedSessions.has(sid)) return false;
      if (!verifiedDirectors.has(sid)) debugLog(`director verified session=${sid} source=${source}`);
      verifiedDirectors.add(sid);
      return true;
    }

    // Persisted/displayed sessions must be verified, un-denied Directors.
    function trackedDirector(sid: string, s?: any) {
      return !!sid && verifiedDirectors.has(sid) && !deniedSessions.has(sid) &&
        s?.director === true && s?.sessionID === sid && !s?.child && !s?.worker;
    }

    // A verified session must also live in this instance's project folder.
    async function gateDirector(sid: string, s?: any): Promise<boolean> {
      if (!sid || sid === "main" || deniedSessions.has(sid)) return false;
      if (!(await ownsSession(sid))) return false;
      return isDirector(sid, s ?? sessions[sid], "gate", {});
    }

    // Only sessions explicitly mapped to a Switch room Director are accepted.
    // Assistant/CLI sessions and standalone agents are never Telegram targets.
    async function isDirector(sid: string, s?: any, _type?: string, d?: any): Promise<boolean> {
      if (!sid || sid === "main") return false;
      if (deniedSessions.has(sid)) return false;
      if (d?.parentID) { markDenied(sid, "child"); return false; }
      if (s?.child) { markDenied(sid, "child"); return false; }
      if (s?.worker) { markDenied(sid, "worker"); return false; }
      const roles = mappedRoles();
      if (roles.workers.has(sid)) { markDenied(sid, "worker"); return false; }
      if (roles.directors.has(sid)) return markVerified(sid, "switch-mapping");
      if (newChats.has(sid) && (owned.has(sid) || (await ownsSession(sid)))) {
        return markVerified(sid, "telegram-newchat");
      }
      if (verifiedDirectors.delete(sid)) {
        debugLog(`director revoked session=${sid} reason=unmapped`);
        if (sessions[sid]) delete sessions[sid];
      }
      return false;
    }

    async function registerNewChat(sid: string): Promise<boolean> {
      if (!sid || sid === "main" || deniedSessions.has(sid)) return false;
      if (!(await ownsSession(sid))) return false;
      try {
        const res = await ctx.session.get({ sessionID: sid });
        const info = res?.data ?? res;
        if (info?.parentID) { markDenied(sid, "child"); return false; }
      } catch {}
      const roles = mappedRoles();
      if (roles.workers.has(sid)) { markDenied(sid, "worker"); return false; }
      const mapped = roles.directors.has(sid);
      if (!mapped) {
        newChats.set(sid, Date.now());
        rememberNewChat(sid, dir);
      }
      if (!markVerified(sid, mapped ? "switch-mapping" : "telegram-newchat")) {
        newChats.delete(sid);
        forgetNewChat(sid);
        return false;
      }
      const st = (sessions[sid] ??= { status: "idle", startedAt: Date.now(), last: Date.now() });
      st.sessionID = sid;
      st.director = true;
      st.worker = false;
      st.child = false;
      st.status = "idle";
      st.last = Date.now();
      save();
      return true;
    }

    const canNotify = () => {
      const now = Date.now();
      if (now < notifyUntil) return notifyOwner;
      notifyOwner = claim(notifyFile, instanceId, 45000) !== "no";
      notifyUntil = now + 5000;
      return notifyOwner;
    };

    const owned = new Set<string>();
    const foreign = new Set<string>();
    let ownedAt = 0;

    function adoptDirector(item: any) {
      const sid = String(item?.id ?? "");
      if (!sid || item?.parentID || deniedSessions.has(sid) || !verifiedDirectors.has(sid)) return;
      const t = item.time ?? {};
      const now = Date.now();
      const busy = Number(t.busy ?? 0) > Number(t.idle ?? 0);
      const local = (sessions[sid] ??= {
        status: busy ? "running" : "idle",
        startedAt: Number(t.busy ?? t.updated ?? now) || now,
        last: Number(t.updated ?? now) || now,
      });
      local.sessionID = sid;
      local.director = true;
      local.worker = false;
      local.child = false;
      local.apiBusy = busy;
      local.apiBusyAt = Number(t.busy ?? 0);
      local.apiUpdated = Number(t.updated ?? 0);
      local.apiSeen = now;
    }

    async function refreshOwned() {
      try {
        const page = await ctx.session.list({ directory: dir, limit: 100 });
        const arr = Array.isArray(page) ? page : page?.data ?? page?.items ?? page?.sessions ?? [];
        const now = Date.now();
        const ids = new Set<string>();
        const roles = mappedRoles();
        for (const item of arr) {
          if (!item?.id) continue;
          const sid = String(item.id);
          ids.add(sid);
          owned.add(sid);
          foreign.delete(sid);
          // Children and mapped workers are permanently ignored, never adopted.
          if (item.parentID) { markDenied(sid, "child"); continue; }
          if (roles.workers.has(sid)) { markDenied(sid, "worker"); continue; }
          // Only room-mapped Directors and chats created from Telegram can enter/persist here.
          const mapped = roles.directors.has(sid);
          const trustedNew = newChats.has(sid);
          if (!mapped && !trustedNew) continue;
          if (!markVerified(sid, mapped ? "switch-mapping" : "telegram-newchat")) continue;
          adoptDirector(item);
        }
        // A session that is no longer a room's mapped Director is dropped at once.
        for (const sid of [...verifiedDirectors]) {
          if (roles.directors.has(sid) || newChats.has(sid)) continue;
          verifiedDirectors.delete(sid);
          if (sessions[sid]) delete sessions[sid];
          debugLog(`director revoked session=${sid} reason=unmapped`);
        }
        // Forget Telegram-created chats that no longer exist.
        for (const [sid, at] of [...newChats]) {
          if (ids.has(sid) || now - Number(at ?? 0) < 60000) continue;
          newChats.delete(sid);
          forgetNewChat(sid);
          verifiedDirectors.delete(sid);
          if (sessions[sid]) delete sessions[sid];
          debugLog(`new chat dropped session=${sid} reason=missing`);
        }
        // sessions deleted, closed or never eligible as Director must disappear here too
        for (const sid of Object.keys(sessions)) {
          if (sid === "main") continue;
          const local = sessions[sid];
          if (!local?.director || local.child || local.worker || deniedSessions.has(sid)) {
            delete sessions[sid];
            continue;
          }
          if (now - Number(local.startedAt ?? 0) < 60000) continue; // brand new, list may lag
          if (!ids.has(sid)) delete sessions[sid];
        }
        ownedAt = now;
        return arr;
      } catch {
        return [];
      }
    }

    async function ownsSession(sid: string) {
      if (sid === "main" || owned.has(sid)) return true;
      if (foreign.has(sid)) return false;
      if (Date.now() - ownedAt > 5000) await refreshOwned();
      if (owned.has(sid)) return true;
      let known = false;
      try {
        const res = await ctx.session.get({ sessionID: sid });
        const info = res?.data ?? res;
        const sdir = info?.directory ?? info?.location?.directory;
        if (sdir) {
          known = true;
          if (path.resolve(sdir).toLowerCase() === path.resolve(dir).toLowerCase()) {
            owned.add(sid);
            foreign.delete(sid);
            return true;
          }
        }
      } catch {}
      if (known) foreign.add(sid);
      return false;
    }

    const save = () => {
      try {
        const clean: Record<string, any> = {};
        for (const [sid, s] of Object.entries<any>(sessions)) {
          if (!trackedDirector(sid, s)) continue;
          const { answer, answerKeys, ...rest } = s;
          clean[sid] = rest;
        }
        const tmp = `${mine}.tmp`;
        fs.writeFileSync(tmp, JSON.stringify({ id: instanceId, pid: process.pid, dir, project, updated: Date.now(), sessions: clean, recent }));
        fs.renameSync(tmp, mine);
      } catch {}
    };

    // keep memory and state files small: drop old, inactive sessions
    function pruneSessions() {
      const cutoff = Date.now() - 24 * 3600 * 1000;
      for (const [sid, s] of Object.entries<any>(sessions)) {
        if (sid === "main" || !trackedDirector(sid, s)) { delete sessions[sid]; continue; }
        const status = liveStatus(s);
        if (status === "running" || status === "waiting") continue;
        if ((s.last ?? 0) <= cutoff) delete sessions[sid];
      }
    }

    const heartbeat = setInterval(() => {
      void (async () => {
        await refreshOwned();
        pruneSessions();
        save();
        await flushIdleQueues();
      })();
    }, 15000);
    void (async () => {
      const arr = await refreshOwned();
      const active = arr.filter((x: any) =>
        x?.id && !x.parentID && Number(x?.time?.busy ?? 0) > Number(x?.time?.idle ?? 0));
      for (const item of active.slice(0, 20)) {
        if (await isDirector(String(item.id), sessions[item.id], "refresh", { parentID: item.parentID })) adoptDirector(item);
      }
      pruneSessions();
      save();
    })();

    // invisible typing indicator while a Director run is active
    const typing = setInterval(() => {
      if (!canNotify()) return;
      const running = Object.entries<any>(sessions).some(
        ([sid, s]) => trackedDirector(sid, s) && liveStatus(s) === "running" && Date.now() - (s.last ?? 0) <= 60000,
      );
      if (!running) return;
      for (const chatId of targetList()) void tg("sendChatAction", { chat_id: chatId, action: "typing" }).catch(() => {});
    }, 5000);

    function answerOf(s: any) {
      const rows = Array.isArray(s.answer) ? [...s.answer] : [];
      rows.sort((a, b) => (a.msg === b.msg ? a.ord - b.ord : (a.at ?? 0) - (b.at ?? 0)));
      return rows.map((r) => r.text).filter(Boolean).join("\n\n").trim();
    }

    // Fallback for cases where the answer event arrives after the finish event.
    async function fetchAnswer(sessionID: string) {
      try {
        const api: any = ctx.session as any;
        const fn = api.context ?? api.messages;
        if (typeof fn !== "function") return "";
        const res = await fn.call(ctx.session, { sessionID });
        const arr = Array.isArray(res) ? res : res?.data ?? res?.items ?? res?.messages ?? [];
        for (let i = arr.length - 1; i >= 0; i--) {
          const m = arr[i];
          if (m?.type !== "assistant" || !Array.isArray(m.content)) continue;
          const text = m.content
            .filter((p: any) => p?.type === "text" && typeof p.text === "string")
            .map((p: any) => p.text)
            .join("\n\n")
            .trim();
          if (text) return text;
        }
      } catch {}
      return "";
    }

    // name used in messages, tagged when several tabs share this folder
    function tabName(sid?: string) {
      let n = 0;
      for (const st of live()) {
        if (String(st.project) !== String(project)) continue;
        for (const [id, x] of Object.entries<any>(st.sessions)) if (id !== "main" && !x.child && !x.worker && x.director) n++;
      }
      return n > 1 && sid ? `${project} #${tabTag(sid)}` : project;
    }

    async function sendAnswer(s: any, title: string, answer: string, name = project) {
      const list = targetList();
      await Promise.all(list.map(async (chatId) => {
        const mid = s.promptMsg?.[chatId];
        if (mid && s.lastPrompt && String(s.lastPrompt).length <= 3000) {
          const full = `<b>🧑 ${esc(name)} · prompt</b>\n\n${mdToHtml(s.lastPrompt)}` +
            `\n\n<b>${esc(title)}</b>\n\n${mdToHtml(answer)}`;
          if (full.length + RULE.length + 1 <= 4000) {
            // send as a new message so Telegram notifies, then drop the old prompt card
            const res = await sendOne(chatId, full);
            if (res?.ok) {
              await deleteRich(chatId, mid);
              return;
            }
          }
        }
        const ids = await sendRichLong(title, answer, {}, [chatId]);
        if (mid && ids?.[chatId]) await deleteRich(chatId, mid);
      }));
    }

    const flushing = new Set<string>();
    async function flushAfterDone(s: any) {
      const next = Array.isArray(s.afterDone) ? s.afterDone[0] : undefined;
      if (!next?.text) return;
      const sid = String(s.sessionID ?? "");
      if (!trackedDirector(sid, s)) return;
      if (s.awaitingResume || s.status === "error") return;
      if (!(await ownsSession(sid)) || !(await isDirector(sid, s, "later-gate", {}))) return;
      await sleep(1200);
      if (!trackedDirector(sid, s) || deniedSessions.has(sid) || !verifiedDirectors.has(sid)) return;
      if (s.awaitingResume || s.status === "error") return;
      try {
        s.expectTelegram = { text: next.text, at: Date.now() };
        await ctx.session.prompt({ sessionID: s.sessionID, text: next.text });
        s.afterDone.shift();
        save();
        debugLog(`later sent session=${s.sessionID} left=${s.afterDone.length}`);
        sendRich(`<b>⏳ ${esc(next.label ?? project)}</b> · queued message sent\n<i>${esc(clip(next.text, 300))}</i>`);
      } catch (err: any) {
        debugLog(`later failed session=${s.sessionID}: ${String(err?.message ?? err).slice(0, 200)}`);
        sendRich(`<b>⚠️ ${esc(project)}</b> · queued message failed\n${esc(String(err?.message ?? err).slice(0, 250))}`);
      }
    }

    // if a run ended without a finish event, send queued /later messages anyway
    async function flushIdleQueues() {
      for (const [sid, s] of Object.entries<any>(sessions)) {
        if (!trackedDirector(sid, s)) continue;
        if (!Array.isArray(s.afterDone) || !s.afterDone.length) continue;
        if (flushing.has(sid)) continue;
        if (!s.sessionID) s.sessionID = sid;
        if (s.awaitingResume || s.status === "error") continue;
        const status = liveStatus(s);
        if (status === "error" || s.status === "waiting" || status === "waiting") continue;
        const apiIdle = Number(s.apiSeen ?? 0) && Date.now() - Number(s.apiSeen) < 90000 && s.apiBusy === false;
        if ((status === "running" || status === "waiting") && !apiIdle) continue;
        if (Date.now() - Number(s.last ?? 0) < 3000) continue;
        flushing.add(sid);
        try { await flushAfterDone(s); } finally { flushing.delete(sid); }
      }
    }

    function finish(s: any, status: "done" | "error", msg?: string) {
      // Only a verified, owned Director run may send a completion report.
      if (!trackedDirector(String(s?.sessionID ?? ""), s)) return;
      const runKey = s.startedAt ?? 0;
      if (s.notifiedRun === runKey) return; // one completion message per run
      if (s.endedAt && Date.now() - s.endedAt < 30000) return; // dedupe idle + succeeded
      s.notifiedRun = runKey;
      s.status = status;
      s.endedAt = Date.now();
      if (status === "done") {
        s.awaitingResume = undefined;
        s.awaitingResumeAt = undefined;
      }
      const took = s.endedAt - s.startedAt;
      const localAnswer = answerOf(s);
      const sid = s.sessionID;
      const name = tabName(sid);
      const viaTelegram = !!s.fromTelegram;
      s.fromTelegram = undefined;
      s.answer = [];
      s.answerKeys = [];
      if (status === "error") {
        // provider limits, errors and compaction failures are handled by Spyhop/auto-resume: never notify Telegram
        // and never flush /later here: wait for the successful final answer after auto-continue.
        s.promptMsg = undefined;
        s.noiseSeen = undefined;
        s.awaitingResume = true;
        s.awaitingResumeAt = Date.now();
        s.notifiedRun = undefined;
        s.endedAt = undefined;
        save();
        return;
      }
      void (async () => {
        const rawLocal = localAnswer;
        let answer = cleanAnswer(rawLocal);
        const localNoise = !!s.noiseSeen;
        s.noiseSeen = undefined;
        // if the local answer existed but was pure noise, do not fall back to an older message
        let noiseOnly = (!!rawLocal.trim() || localNoise) && !answer;
        if (!answer && !noiseOnly && sid) {
          const raw = await fetchAnswer(sid);
          answer = cleanAnswer(raw);
          noiseOnly = !!raw.trim() && !answer;
        }
        if (answer) {
          if (viaTelegram) await sendRichLong(`🤖 ${name} · answer · ${dur(took)}`, answer);
          else await sendAnswer(s, `🤖 ${name} · answer · ${dur(took)}`, answer, name);
        } else if (!noiseOnly && (viaTelegram || took >= MIN_SECONDS * 1000)) {
          await sendRich(`<b>✅ ${esc(name)}</b> · finished in ${dur(took)}${esc(todoInfo(s.todos))}`);
        }
        s.promptMsg = undefined;
        save();
        const freshUrl = !!s.lastUrl &&
          (s.lastShotUrl !== s.lastUrl || Date.now() - (s.lastShotAt ?? 0) > 120000);
        if (readAutoShot() && status === "done" && freshUrl) {
          s.lastShotUrl = s.lastUrl;
          s.lastShotAt = Date.now();
          save();
          try {
            const shot = await webShot(s.lastUrl);
            await sendShot(shot, `📸 ${project} · ${s.lastUrl}`);
          } catch (err) {
            console.error("telegram-notify: auto screenshot failed", err);
          }
        }
        await flushAfterDone(s);
      })();
    }

    async function onEvent(e: any) {
      const evtDir = e?.location?.directory ?? e?.location?.path;
      if (evtDir) {
        const mineDir = path.resolve(dir).toLowerCase();
        const thatDir = path.resolve(evtDir).toLowerCase();
        if (thatDir !== mineDir && !thatDir.startsWith(`${mineDir}${path.sep}`)) return;
      }
      const type: string = e?.type ?? "";
      const d = e?.data ?? e?.properties ?? {};
      let sid = String(d.sessionID ?? d.sessionId ?? "");
      // Child/subagent evidence is permanent and recorded before anything else.
      if (d.parentID && sid) markDenied(sid, "child");
      // Re-read Switch room/watcher mappings as soon as sessions are created.
      if (/^session\.(created|forked|updated)$/.test(type)) roleMap.at = 0;
      if (!canNotify()) return;
      if (!sid) {
        // Missing-session events may only fall back to a verified Director here.
        const real = Object.entries<any>(sessions).filter(([k, v]) => trackedDirector(k, v));
        real.sort((a, b) => (b[1].last ?? 0) - (a[1].last ?? 0));
        sid = real[0]?.[0] ?? "";
      }
      if (!sid || sid === "main") return;
      if (!(await ownsSession(sid))) return;
      // Only project/room Directors report to Telegram; workers and subagents stay silent.
      const probe = sessions[sid];
      if (!(await isDirector(sid, probe, type, d))) return;
      recent.push(type);
      if (recent.length > 12) recent.shift();
      const s = (sessions[sid] ??= { status: "idle", startedAt: Date.now(), last: Date.now(), sessionID: sid });
      s.last = Date.now();
      s.sessionID = sid;
      s.director = true;
      s.worker = false;
      s.child = false;
      if (d.parentID) { markDenied(sid, "child"); return; }
      if (SILENT_EVENT.test(type)) return;

      // show every Director prompt in Telegram, whether it came from here or from the OpenCode UI
      if (type === "session.inbox.enqueued" && s.director && !s.child && !s.worker && d.item?.type === "user" && d.item.payload?.text) {
        const text = String(d.item.payload.text);
        if (isNoisePrompt(text)) {
          s.expectTelegram = undefined;
          save();
          return;
        }
        const iid = String(d.inboxID ?? "");
        const exp = s.expectTelegram;
        const viaTelegram = !!exp && Date.now() - (exp.at ?? 0) < 120000 &&
          String(exp.text ?? "").trim() === text.trim();
        s.expectTelegram = undefined;
        if (viaTelegram) {
          // you already see this text in Telegram, so do not echo it back
          if (iid) s.echoedInbox = [...(s.echoedInbox ?? []), iid].slice(-20);
          s.lastPrompt = text;
          s.lastPromptAt = Date.now();
          s.fromTelegram = true;
          s.promptMsg = undefined;
        } else if (!iid || !s.echoedInbox?.includes(iid)) {
          if (iid) s.echoedInbox = [...(s.echoedInbox ?? []), iid].slice(-20);
          s.lastPrompt = text;
          s.lastPromptAt = Date.now();
          s.fromTelegram = false;
          const ids = await sendRichLong(`🧑 ${tabName(sid)} · prompt`, s.lastPrompt);
          s.promptMsg = s.lastPrompt.length <= 3000 ? ids : undefined;
        }
        save();
        return;
      }

      // OpenCode asked a selectable question: send it as tappable buttons
      if (type === "form.created" && d.form) {
        s.status = "waiting";
        s.waitingSince = Date.now();
        s.waitMsg = String(d.form.title ?? "question").slice(0, 300);
        save();
        await createForm(d.form, tabName(sid));
        return;
      }
      if (type === "form.replied" || type === "form.cancelled") {
        if (s.status === "waiting") s.status = "running";
        s.waitMsg = undefined;
        const token = formToken(String(d.id ?? ""), String(d.sessionID ?? ""));
        const fst = readForm(token);
        if (fst && !fst.done) {
          fst.done = true;
          writeForm(fst);
          const label = type === "form.replied" ? "✅ answered in OpenCode" : "✖ cancelled in OpenCode";
          void editFormMessages(fst, `<b>${esc(fst.project)}</b> · ${label}`);
          try { fs.unlinkSync(FORM_FILE(token)); } catch {}
        } else {
          try { fs.unlinkSync(FORM_FILE(token)); } catch {}
        }
        save();
        return;
      }

      // OpenCode is waiting for you on a Director run
      if (BLOCK.test(type)) {
        const ask = askText(type, d);
        if (type !== "permission.asked" && !ask) { save(); return; } // silent form, nothing to ask
        if (!(s.status === "waiting" && Date.now() - s.waitingSince < 3000)) {
          s.status = "waiting";
          s.waitingSince = Date.now();
          s.remindedAt = undefined;
          s.waitMsg = ask.slice(0, 300);
          const rid = type === "permission.asked" ? (d.id ?? d.requestID ?? d.requestId) : undefined;
          s.pending = rid ? { requestID: String(rid), sessionID: sid } : undefined;
          const canTap = rid && `y:${rid}`.length <= 64;
          const token = `${s.waitingSince}-${Math.random().toString(36).slice(2, 6)}`;
          s.waitToken = token;
          // wait a moment: auto-approved prompts resolve instantly and need no message
          setTimeout(() => {
            if (s.waitToken !== token || s.status !== "waiting") return;
            void sendRich(
              `<b>❓ ${esc(tabName(sid))}</b> ${esc(s.waitMsg)}\n\n` +
                (rid ? "Tap a button to allow or deny." : "Answer in OpenCode to continue."),
              canTap
                ? { reply_markup: { inline_keyboard: [[
                    { text: "✅ Allow once", callback_data: `y:${rid}` },
                    { text: "❌ Deny", callback_data: `n:${rid}` },
                  ]] } }
                : {},
            );
          }, 900);
        }
        save();
        return;
      }
      if (UNBLOCK.test(type)) {
        if (s.status === "waiting") s.status = "running";
        s.pending = undefined;
        s.waitToken = undefined;
        save();
        return;
      }

      if (d.parentID || s.child) return; // skip subagents for everything else
      if (type === "todo.updated" && Array.isArray(d.todos)) s.todos = d.todos;
      if (type === "session.text.ended" && typeof d.text === "string") {
        if (isNoiseAssistant(d.text)) {
          s.noiseSeen = true;
          save();
          return;
        }
        const url = findLocalUrl(d.text);
        if (url) s.lastUrl = url;
        const key = `${d.assistantMessageID ?? "?"}:${d.ordinal ?? 0}`;
        s.answerKeys ??= [];
        if (!s.answerKeys.includes(key)) {
          s.answerKeys.push(key);
          s.answer ??= [];
          s.answer.push({ msg: String(d.assistantMessageID ?? ""), ord: Number(d.ordinal ?? 0), at: Date.now(), text: d.text });
        }
        save();
        return;
      }
      if (type === "session.execution.started") {
        s.status = "running"; s.startedAt = Date.now(); s.endedAt = undefined; s.answer = []; s.answerKeys = []; s.noiseSeen = undefined;
        s.awaitingResume = undefined; s.awaitingResumeAt = undefined; s.notifiedRun = undefined;
      } else if (DONE.test(type)) {
        if (idleFailed(type, d)) finish(s, "error", d.error?.message ?? d.message);
        else finish(s, "done");
      } else if (FAIL.test(type)) finish(s, "error", d.error?.message ?? d.message);
      else if (s.status === "idle" && ACTIVITY.test(type)) {
        s.status = "running"; s.startedAt = Date.now();
      } else if (s.status === "done" && ACTIVITY.test(type) && Date.now() - (s.endedAt ?? 0) < 15000) {
        // work continued right after an early idle; show it as running again
        s.status = "running";
        s.endedAt = undefined;
        s.notifiedRun = undefined;
      }
      if (!NOISY.test(type)) save();
    }

    // reminder while stuck waiting for you
    const reminder = setInterval(() => {
      if (!canNotify()) return;
      for (const [sid, s] of Object.entries<any>(sessions)) {
        if (s.status !== "waiting" || !trackedDirector(sid, s)) continue;
        const since = s.remindedAt ?? s.waitingSince;
        if (Date.now() - since > REMIND_MINUTES * 60000) {
          s.remindedAt = Date.now();
          void sendRich(`<b>⏰ ${esc(tabName(sid))}</b> · waiting ${dur(Date.now() - s.waitingSince)}\n${esc(s.waitMsg ?? "")}`).catch(() => {});
          save();
        }
      }
    }, 30000);

    // jobs sent from Telegram (prompts, permission answers) arrive as small files
    const inbox = setInterval(() => {
      let files: string[] = [];
      try { files = fs.readdirSync(TMP).filter((f) => f.startsWith(`ocn-in-${instanceId}-`)); } catch {}
      for (const f of files) {
        const full = path.join(TMP, f);
        const job = readJson(full);
        try { fs.unlinkSync(full); } catch {}
        if (!job) continue;
        void (async () => {
          try {
            const jobSid = String(job.sessionID ?? "");
            if (job.t === "new") {
              if (!jobSid || !(await registerNewChat(jobSid))) {
                debugLog(`job denied type=new session=${jobSid}`);
                return;
              }
              debugLog(`new chat registered session=${jobSid}`);
              return;
            }
            if (!jobSid || !(await gateDirector(jobSid, sessions[jobSid]))) {
              debugLog(`job denied type=${String(job.t)} session=${jobSid}`);
              return;
            }
            const tracked = (sessions[jobSid] ??= { status: "idle", startedAt: Date.now(), last: Date.now() });
            tracked.sessionID = jobSid;
            tracked.director = true;
            tracked.worker = false;
            tracked.child = false;
            if (job.t === "prompt") {
              const st = (sessions[job.sessionID] ??= { status: "idle", startedAt: Date.now(), last: Date.now() });
              st.director = true;
              st.sessionID = String(job.sessionID);
              st.expectTelegram = { text: String(job.text ?? ""), at: Date.now() };
              save();
              await ctx.session.prompt({ sessionID: job.sessionID, text: job.text });
            }
            else if (job.t === "shot") {
              const startedAt = Date.now();
              const shots = await screenShots();
              await sendShots(shots, `📸 ${project}`, job.chatId ? [job.chatId] : undefined);
              debugLog(`shot sent monitors=${shots.length} ms=${Date.now() - startedAt}`);
            } else if (job.t === "later") {
              const st = (sessions[job.sessionID] ??= { status: "idle", startedAt: Date.now(), last: Date.now() });
              st.sessionID = job.sessionID;
              st.director = true;
              st.afterDone = Array.isArray(st.afterDone) ? st.afterDone : [];
              st.afterDone.push({ text: String(job.text ?? ""), label: job.label, at: Date.now() });
              st.afterDone = st.afterDone.slice(-5);
              save();
              debugLog(`later stored session=${job.sessionID} count=${st.afterDone.length} status=${st.status}`);
            } else if (job.t === "perm") {
              await ctx.permission.reply({ sessionID: job.sessionID, requestID: job.requestID, decision: job.decision });
              sendRich(
                job.decision === "once"
                  ? `<b>✅ Allowed</b> · ${esc(project)}`
                  : `<b>🚫 Denied</b> · ${esc(project)}`,
              );
            }
          } catch (err: any) {
            debugLog(`job ${job.t} failed: ${describeError(err)}`);
            const what = job.t === "prompt" ? "send the prompt" : job.t === "shot" ? "take the screenshot" : "answer the permission";
            sendRich(`<b>⚠️ ${esc(project)}</b> · couldn't ${esc(what)}\n${esc(describeError(err).slice(0, 250))}`);
          }
        })();
      }
    }, 1500);

    // ───── Telegram commands (only handled by the one instance holding the lock) ─────
    function answerPermission(p: any, decision: "once" | "reject") {
      queue(p.id, { t: "perm", sessionID: p.sessionID, requestID: p.requestID, decision });
    }

    function isDirectorTarget(target: any) {
      const sid = String(target?.sessionID ?? "");
      if (!target?.id || !sid) return false;
      if (target.id === instanceId) return trackedDirector(sid, sessions[sid]);
      const host = live().find((x) => x.id === target.id);
      const s = host?.sessions?.[sid];
      return !!s && s.director === true && s.sessionID === sid && !s.child && !s.worker;
    }

    async function requestShot(chatId: string) {
      const target = pickTarget(pinned);
      if (target && isDirectorTarget(target)) {
        queue(target.id, { t: "shot", sessionID: target.sessionID, chatId });
        await sendRich(`<b>📸 ${esc(target.project)}</b> · taking screenshots…`, {}, [chatId]);
        return;
      }
      try {
        const shots = await screenShots();
        await sendShots(shots, "📸 Screen", [chatId]);
      } catch (err: any) {
        await sendRich(`<b>⚠️ Screenshot failed</b>\n${esc(describeError(err).slice(0, 250))}`, {}, [chatId]);
      }
    }

    async function sendToTarget(target: any, text: string, chatId: string, messageId?: number, label?: string) {
      if (!isDirectorTarget(target)) {
        debugLog(`target denied session=${String(target?.sessionID ?? "")}`);
        const html = "<b>⚠️ Not sent</b> · only an active project-room Director can receive messages.";
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, {}, [chatId]);
        return;
      }
      void tg("sendChatAction", { chat_id: chatId, action: "typing" }).catch(() => {});
      queue(target.id, { t: "prompt", sessionID: target.sessionID, text });
      const html = `<b>📨 ${esc(label ?? target.project)}</b> · sent\n<i>${esc(clip(text, 300))}</i>`;
      if (messageId) await editRich(chatId, messageId, html);
      else await sendRich(html, {}, [chatId]);
    }

    async function chooseTarget(text: string, chatId: string, mode: "send" | "later" | "schedule" = "send", delayMs = 0) {
      const targets = targetOptions();
      if (!targets.length) {
        return sendRich("<b>🤷 No session yet</b>\nOpen OpenCode and run anything once, then try again.", {}, [chatId]);
      }
      const due = mode === "schedule" ? Date.now() + Math.max(1000, delayMs) : undefined;
      const delay = mode === "schedule" ? formatDelay(Math.max(1000, delayMs)) : "";
      debugLog(`picker mode=${mode} targets=${targets.length} delay=${delay}`);
      const token = shortToken(`${chatId}-${text}-${mode}`);
      try {
        fs.writeFileSync(SEND_FILE(token), JSON.stringify({ token, text, chatId, mode, due, delay, at: Date.now(), targets }));
      } catch {}
      const labels = targetLabels(targets);
      const rows = targets.map((t, i) => [{ text: labels[i], callback_data: `s:${token}:${i}` }]);
      rows.push([{ text: "✖ Cancel", callback_data: `s:${token}:cancel` }]);
      const head =
        mode === "later"
          ? "<b>⏳ Send after it finishes?</b>"
          : mode === "schedule"
            ? `<b>⏰ Send at ${esc(clockLabel(due as number))}?</b>`
            : "<b>📨 Send to which session?</b>";
      return sendRich(
        `${head}\n\n${mdToHtml(clip(text, 300))}`,
        { reply_markup: { inline_keyboard: rows } },
        [chatId],
      );
    }

    async function answerFormText(st: any, text: string, chatId: string) {
      const f = st.fields[st.index] ?? {};
      const res = optionValue(f, text);
      if (!res.ok) {
        await sendRich(
          `<b>❓ ${esc(st.project)}</b> · ${esc(fieldLabel(f))}\n` +
            "That is not one of the options. Tap a button, or type a valid value.",
          {},
          [chatId],
        );
        return;
      }
      await applyFormAnswer(st, res.value);
    }

    function menuView() {
      return {
        html:
          "<b>🤖 OpenCode bot</b>\n" +
          "Type a message and pick where it goes, or tap a button.",
        extra: {
          reply_markup: {
            inline_keyboard: [
              [{ text: "📊 Status", callback_data: "c:status" }, { text: "📈 Progress", callback_data: "c:progress" }],
              [{ text: "🆕 New chat", callback_data: "c:newchat" }, { text: "📸 Screenshot", callback_data: "c:shot" }],
              [{ text: "🛑 Stop", callback_data: "c:stop" }, { text: "🆔 Chat ID", callback_data: "c:id" }],
              [{ text: "❓ Help", callback_data: "c:help" }],
            ],
          },
        },
      };
    }

    async function handleMenuCallback(action: string, chatId: string, messageId: number | undefined, q: any) {
      await tg("answerCallbackQuery", { callback_query_id: q.id }).catch(() => {});
      const edit = async (html: string, extra: any = {}) => {
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, extra, [chatId]);
      };
      if (action === "status") return edit(`<b>OpenCode status</b>\n\n${mdToHtml(report(false))}`);
      if (action === "progress") return edit(`<b>OpenCode progress</b>\n\n${mdToHtml(report(true))}`);
      if (action === "id") {
        return edit(`<b>This chat</b> · <code>${esc(chatId)}</code>\n<b>Linked</b> · ${[...CHAT_IDS].map((id) => `<code>${esc(id)}</code>`).join(", ")}`);
      }
      if (action === "help") return edit(`<b>OpenCode bot</b>\nType a message and pick a session. Commands: <code>/send</code>, <code>/later</code>, <code>/schedule</code>, <code>/newchat</code>, <code>/stop</code>, <code>/status</code>, <code>/progress</code>, <code>/ss</code>, <code>/use</code>, <code>/log</code>.`);
      if (action === "stop") {
        return beginStop(chatId, edit);
      }
      if (action === "shot" || action === "screen") {
        await edit("<b>📸 Screenshot</b> · requested");
        await requestShot(chatId);
        return;
      }
      if (action === "newchat") {
        await chooseNewChat(chatId);
        return;
      }
      const menu = menuView();
      return edit(menu.html, menu.extra);
    }

    // stop the chosen tab and every process under it (subagents included)
    async function stopOne(target: any, label: string) {
      const state = live().find((x) => x.id === target.id);
      const map: Record<string, any> = {
        ...(state?.sessions ?? {}),
        ...(target.id === instanceId ? sessions : {}),
      };
      try {
        const page = await ctx.session.list({ directory: dir, limit: 100 });
        const arr = Array.isArray(page) ? page : page?.data ?? page?.items ?? page?.sessions ?? [];
        for (const x of arr) if (x?.id) map[x.id] = { ...(map[x.id] ?? {}), parentID: x.parentID };
      } catch {}
      const kids = new Map<string, string[]>();
      for (const [sid, s] of Object.entries<any>(map)) {
        if (!s?.parentID) continue;
        const arr = kids.get(String(s.parentID)) ?? [];
        arr.push(sid);
        kids.set(String(s.parentID), arr);
      }
      const ids: string[] = [];
      const walk = (sid: string) => {
        for (const k of kids.get(sid) ?? []) walk(k);
        ids.push(sid);
      };
      walk(String(target.sessionID));
      const unique = [...new Set(ids)];
      let ok = 0;
      let fail = 0;
      for (const sid of unique) {
        try {
          await ctx.session.interrupt({ sessionID: sid });
          ok++;
        } catch {
          fail++;
        }
      }
      if (!ok) {
        return `<b>⚠️ Could not stop ${esc(label)}</b>\nNo process was interrupted.`;
      }
      const count = unique.length > 1 ? ` · ${unique.length} processes` : "";
      const warn = fail ? ` (${fail} failed)` : "";
      debugLog(`stop label=${label} ids=${unique.length} ok=${ok} fail=${fail}`);
      return `<b>🛑 ${esc(label)}</b> · stopped${count}${warn}`;
    }

    // stop the only active run, or let you pick when several tabs are busy
    async function beginStop(chatId: string, send: (html: string, extra?: any) => Promise<any>) {
      const active = targetOptions().filter((t) => t.status === "running" || t.status === "waiting");
      if (!active.length) return send("<b>Nothing to stop</b> · no run is active.");
      if (active.length === 1) return send(await stopOne(active[0], active[0].project));
      const token = shortToken(`${chatId}-stop`);
      try {
        fs.writeFileSync(SEND_FILE(token), JSON.stringify({ token, mode: "stop", chatId, at: Date.now(), targets: active }));
      } catch {}
      const labels = targetLabels(active);
      const rows = active.map((t, i) => [{ text: labels[i], callback_data: `x:${token}:${i}` }]);
      rows.push([{ text: "✖ Cancel", callback_data: `x:${token}:cancel` }]);
      return send("<b>🛑 Stop which session?</b>", { reply_markup: { inline_keyboard: rows } });
    }

    async function handleStopCallback(token: string, choice: string, chatId: string, messageId: number | undefined, q: any) {
      const st = readJson(SEND_FILE(token));
      if (!st || Date.now() - (st.at ?? 0) > 10 * 60000) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Expired" }).catch(() => {});
        return;
      }
      if (choice === "cancel") {
        try { fs.unlinkSync(SEND_FILE(token)); } catch {}
        if (messageId) await editRich(chatId, messageId, "<b>✖ Cancelled</b>");
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Cancelled" }).catch(() => {});
        return;
      }
      const idx = Number(choice);
      const target = st.targets?.[idx];
      if (!target) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Unknown option" }).catch(() => {});
        return;
      }
      try { fs.unlinkSync(SEND_FILE(token)); } catch {}
      const label = targetLabels(st.targets)[idx] ?? target.project;
      const html = await stopOne(target, label);
      if (messageId) await editRich(chatId, messageId, html);
      else await sendRich(html, {}, [chatId]);
      await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Stopped" }).catch(() => {});
    }

    function scheduledItems(chatId?: string) {
      const items: any[] = [];
      try {
        for (const name of fs.readdirSync(TMP)) {
          if (!/^ocn-sched-[a-z0-9]+\.json$/i.test(name)) continue;
          const it = readJson(path.join(TMP, name));
          if (!it?.due || !it.token) continue;
          if (chatId && String(it.chatId) !== String(chatId)) continue;
          items.push(it);
        }
      } catch {}
      return items.sort((a, b) => Number(a.due) - Number(b.due));
    }

    async function listScheduled(chatId: string) {
      const items = scheduledItems(chatId);
      if (!items.length) return sendRich("<b>⏰ Scheduled</b>\nNothing scheduled.", {}, [chatId]);
      const lines = items.slice(0, 10).map(
        (it) => `• <b>${esc(clockLabel(Number(it.due)))}</b> · ${esc(it.label ?? "")}\n   ${esc(clip(it.text, 100))}`,
      );
      const rows = items.slice(0, 10).map((it) => [
        { text: `✖ ${String(it.label ?? "").slice(0, 20)} · ${clockLabel(Number(it.due))}`.slice(0, 48), callback_data: `z:${it.token}` },
      ]);
      return sendRich(
        `<b>⏰ Scheduled</b>\n\n${lines.join("\n\n")}`,
        { reply_markup: { inline_keyboard: rows } },
        [chatId],
      );
    }

    async function handleSchedCancel(token: string, chatId: string, messageId: number | undefined, q: any) {
      let ok = false;
      try { fs.unlinkSync(SCHED_FILE(token)); ok = true; } catch {}
      if (messageId) await editRich(chatId, messageId, ok ? "<b>✖ Scheduled message cancelled</b>" : "<b>Already sent or cancelled</b>");
      await tg("answerCallbackQuery", { callback_query_id: q.id, text: ok ? "Cancelled" : "Not found" }).catch(() => {});
    }

    async function chooseNewChat(chatId: string, only?: string) {
      let list = projectOptions();
      if (only) list = list.filter((p) => String(p.project).toLowerCase() === only.toLowerCase());
      if (!list.length) {
        return sendRich(
          only
            ? `<b>🤷 No folder named ${esc(only)}</b>`
            : "<b>🤷 No OpenCode folder is active</b>\nOpen OpenCode in a folder and try again.",
          {},
          [chatId],
        );
      }
      const token = shortToken(`${chatId}-new-${Date.now()}`);
      try {
        fs.writeFileSync(SEND_FILE(token), JSON.stringify({ token, mode: "newchat", chatId, at: Date.now(), targets: list }));
      } catch {}
      const labels = projectLabels(list);
      const rows = list.map((t, i) => [{ text: labels[i], callback_data: `w:${token}:${i}` }]);
      rows.push([{ text: "✖ Cancel", callback_data: `w:${token}:cancel` }]);
      return sendRich(
        "<b>🆕 New chat</b>\nPick the folder for the new chat.",
        { reply_markup: { inline_keyboard: rows } },
        [chatId],
      );
    }

    async function handleNewChatCallback(token: string, choice: string, chatId: string, messageId: number | undefined, q: any) {
      const st = readJson(SEND_FILE(token));
      if (!st || Date.now() - (st.at ?? 0) > 10 * 60000) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Expired" }).catch(() => {});
        return;
      }
      if (choice === "cancel") {
        try { fs.unlinkSync(SEND_FILE(token)); } catch {}
        if (messageId) await editRich(chatId, messageId, "<b>✖ Cancelled</b>");
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Cancelled" }).catch(() => {});
        return;
      }
      const idx = Number(choice);
      const target = st.targets?.[idx];
      if (!target) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Unknown option" }).catch(() => {});
        return;
      }
      try { fs.unlinkSync(SEND_FILE(token)); } catch {}
      try {
        const res = await ctx.session.create({ location: { directory: target.dir } });
        const info = res?.data ?? res;
        const sid = String(info?.id ?? "");
        if (!sid) throw new Error("OpenCode returned no session id");
        queue(target.id, { t: "new", sessionID: sid });
        // Let the project instance register the new chat before confirming, so the
        // next message's picker shows it even if typed immediately.
        for (let i = 0; i < 30; i++) {
          const host = live().find((x) => x.id === target.id);
          const tracked = host?.sessions?.[sid];
          if (tracked?.director && !tracked.child && !tracked.worker) break;
          await sleep(100);
        }
        debugLog(`newchat project=${target.project} session=${sid}`);
        const html =
          `<b>🆕 ${esc(target.project)}</b> · new chat <code>#${esc(tabTag(sid))}</code>\n` +
          `Send a message and pick it, or <code>/send &lt;text&gt;</code>.`;
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, {}, [chatId]);
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Chat created" }).catch(() => {});
      } catch (err: any) {
        debugLog(`newchat failed: ${String(err?.message ?? err).slice(0, 200)}`);
        const html = `<b>⚠️ Could not create a chat</b>\n${esc(String(err?.message ?? err).slice(0, 250))}`;
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, {}, [chatId]);
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Failed" }).catch(() => {});
      }
    }

    async function handleText(raw: string, chatId: string) {
      const t = raw.trim();
      if (!t) return;
      const reply = (html: string, extra: any = {}) => sendRich(html, extra, [chatId]);
      if (!t.startsWith("/")) {
        const st = activeFormForChat(chatId);
        if (st) return answerFormText(st, t, chatId);
        return chooseTarget(t, chatId);
      }
      const [first, ...rest] = t.split(/\s+/);
      const cmd = first.split("@")[0].toLowerCase();
      const arg = rest.join(" ");
      if (cmd.startsWith("/")) debugLog(`cmd=${cmd} argLen=${arg.length}`);
      if (cmd === "/start" || cmd === "/menu") {
        const menu = menuView();
        return sendRich(menu.html, menu.extra, [chatId]);
      }
      if (cmd === "/newchat" || cmd === "/new") {
        return chooseNewChat(chatId, arg || undefined);
      }
      if (cmd === "/stop" || cmd === "/interrupt") {
        if (arg) {
          const want = arg.replace(/^#/, "").toLowerCase();
          const direct = targetOptions().find(
            (t) =>
              tabTag(t.sessionID) === want ||
              String(t.sessionID).toLowerCase() === want ||
              String(t.sessionID).toLowerCase().endsWith(want),
          );
          if (direct) return reply(await stopOne(direct, targetLabel(direct)));
          const hits = targetOptions().filter((t) => String(t.project).toLowerCase() === arg.toLowerCase());
          if (hits.length > 1) {
            const results: string[] = [];
            for (const t of hits) results.push(await stopOne(t, targetLabel(t)));
            return reply(`<b>🛑 ${esc(arg)}</b> · stopped ${hits.length} sessions\n${results.join("\n")}`);
          }
          const target = hits[0] ?? pickTarget(arg);
          if (!target) return reply("<b>Nothing to stop</b> · no session found.");
          return reply(await stopOne(target, target.project));
        }
        return beginStop(chatId, reply);
      }
      if (cmd === "/send" || cmd === "/ask") {
        return arg
          ? chooseTarget(arg, chatId)
          : reply("<b>Usage</b> · <code>/send &lt;text&gt;</code> or just type without a slash");
      }
      if (cmd === "/later" || cmd === "/queue") {
        if (!arg) return reply("<b>Usage</b> · <code>/later &lt;text&gt;</code> queues it until the current run finishes");
        const asDelay = parseDelay(arg);
        if (asDelay) return chooseTarget(asDelay.text, chatId, "schedule", asDelay.ms);
        return chooseTarget(arg, chatId, "later");
      }
      if (cmd === "/schedule" || cmd === "/sched" || cmd === "/in" || cmd === "/remind") {
        const clockArg = arg.replace(/^at\s+/i, "");
        const parsed = /^at\s+/i.test(arg) || /^\d{1,2}:\d{2}/.test(arg) || /^\d{1,2}\s*(?:am|pm)\b/i.test(arg)
          ? parseClock(clockArg)
          : parseDelay(arg);
        if (!parsed) {
          return reply(
            "<b>Usage</b> · <code>/schedule 1h &lt;text&gt;</code>\n" +
              "Delays: <code>30m</code>, <code>1.5h</code>, <code>3h</code>, <code>1h30m</code>, <code>2d</code>\n" +
              "Clock: <code>/schedule at 18:30 &lt;text&gt;</code>",
          );
        }
        return chooseTarget(parsed.text, chatId, "schedule", parsed.ms);
      }
      if (cmd === "/at") {
        const parsed = parseClock(arg);
        if (!parsed) return reply("<b>Usage</b> · <code>/at 18:30 &lt;text&gt;</code>");
        return chooseTarget(parsed.text, chatId, "schedule", parsed.ms);
      }
      if (cmd === "/scheduled") return listScheduled(chatId);
      if (cmd === "/status") return reply(`<b>OpenCode status</b>\n\n${mdToHtml(report(false))}`);
      if (cmd === "/ping") {
        const [res] = await sendRich(
          "<b>🔔 Ping</b>\nIf this arrived silently, this chat is muted in Telegram.",
          {},
          [chatId],
        );
        if (!res?.ok) return reply("<b>⚠️ Ping failed</b> · Telegram rejected the message.");
        return;
      }
      if (cmd === "/progress") return reply(`<b>OpenCode progress</b>\n\n${mdToHtml(report(true))}`);
      if (cmd === "/ss" || cmd === "/screenshot" || cmd === "/screen") return requestShot(chatId);
      if (cmd === "/autoshot") {
        autoShot = arg ? !/^(off|0|no|false)$/i.test(arg) : !readAutoShot();
        writeAutoShot(autoShot);
        return reply(
          autoShot
            ? "<b>📸 Auto screenshot</b> · on\nWhen a run ends with a localhost URL, I will send a screenshot."
            : "<b>📸 Auto screenshot</b> · off",
        );
      }
      if (cmd === "/log") return reply(`<b>Recent events</b>\n<pre>${esc(recent.join("\n") || "(none yet)")}</pre>`);
      if (cmd === "/use") {
        pinned = arg || undefined;
        const names = live().map((s) => s.project).join(", ") || "(none)";
        return reply(
          pinned
            ? `<b>🎯 Pinned</b> · screenshots go to <b>${esc(pinned)}</b>`
            : `<b>🎯 Auto mode</b> · most recently active session\nOpen projects: ${esc(names)}`,
        );
      }
      if (cmd === "/id") {
        return reply(`<b>This chat</b> · <code>${esc(chatId)}</code>\n<b>Linked</b> · ${[...CHAT_IDS].map((id) => `<code>${esc(id)}</code>`).join(", ")}`);
      }
      if (cmd === "/chats") {
        return reply(`<b>Linked chats</b>\n${[...CHAT_IDS].map((id) => `<code>${esc(id)}</code>`).join("\n")}`);
      }
      if (cmd === "/allow") {
        const id = arg.trim();
        if (!id) return reply("<b>Usage</b> · <code>/allow &lt;chat_id&gt;</code>");
        if (!/^-?\d+$/.test(id)) return reply("<b>Usage</b> · <code>/allow &lt;chat_id&gt;</code>");
        CHAT_IDS.add(id);
        saveChats();
        return reply(`<b>✅ Linked</b> · <code>${esc(id)}</code>`);
      }
      if (cmd === "/deny") {
        const id = arg.trim();
        if (!id) return reply("<b>Usage</b> · <code>/deny &lt;chat_id&gt;</code>");
        if (id === DEFAULT_CHAT_ID) return reply("<b>Cannot remove the primary chat.</b>");
        CHAT_IDS.delete(id);
        saveChats();
        return reply(`<b>🚫 Removed</b> · <code>${esc(id)}</code>`);
      }
      return reply(
        "<b>OpenCode bridge</b>\n" +
        "Type anything, then pick a session.\n\n" +
        "<b>Sessions</b>\n" +
        "<code>/status</code> · all sessions\n" +
        "<code>/progress</code> · detailed progress\n" +
        "<code>/use &lt;project&gt;</code> · pin screenshots to a project\n\n" +
        "<b>Screenshots</b>\n" +
        "<code>/ss</code> · every monitor as its own image\n" +
        "<code>/autoshot on|off</code> · website shot after each run\n\n" +
        "<b>Chats</b>\n" +
        "<code>/id</code> · this chat ID\n" +
        "<code>/allow &lt;id&gt;</code> · link another chat\n" +
        "<code>/chats</code> · linked chats\n\n" +
        "<b>Other</b>\n" +
        "<code>/start</code> · bot menu\n" +
        "<code>/newchat</code> · start a new chat in a folder\n" +
        "<code>/ping</code> · notification test\n" +
        "<code>/stop</code> · stop a tab and all its processes\n" +
        "<code>/send &lt;text&gt;</code> · choose which session gets it\n" +
        "<code>/later &lt;text&gt;</code> · send it after the current run finishes\n" +
        "<code>/schedule 1h &lt;text&gt;</code> · send it later\n" +
        "<code>/at 18:30 &lt;text&gt;</code> · send it at a clock time\n" +
        "<code>/scheduled</code> · list or cancel scheduled messages\n" +
        "<code>/log</code> · recent events",
      );
    }

    async function handleSendCallback(token: string, choice: string, chatId: string, messageId: number | undefined, q: any) {
      const st = readJson(SEND_FILE(token));
      debugLog(`send cb token=${token} found=${!!st} mode=${st?.mode} choice=${choice}`);
      if (!st || Date.now() - (st.at ?? 0) > 10 * 60000) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Expired" }).catch(() => {});
        return;
      }
      if (choice === "cancel") {
        try { fs.unlinkSync(SEND_FILE(token)); } catch {}
        if (messageId) await editRich(chatId, messageId, "<b>✖ Cancelled</b>");
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Cancelled" }).catch(() => {});
        return;
      }
      const idx = Number(choice);
      const target = st.targets?.[idx];
      if (!target) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Unknown option" }).catch(() => {});
        return;
      }
      if (st.mode !== "newchat" && !isDirectorTarget(target)) {
        try { fs.unlinkSync(SEND_FILE(token)); } catch {}
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Not an active Director" }).catch(() => {});
        return;
      }
      try { fs.unlinkSync(SEND_FILE(token)); } catch {}
      const label = targetLabels(st.targets)[idx] ?? target.project;
      const text = String(st.text ?? "");
      if (st.mode === "schedule" && st.due) {
        const due = Number(st.due);
        const delay = String(st.delay ?? formatDelay(Math.max(0, due - Date.now())));
        const schedLabel = label.replace(/\s·\s(?:<1s|(?:\d+[hms]\s?)+)$/, "");
        try {
          fs.writeFileSync(
            SCHED_FILE(token),
            JSON.stringify({ token, text, chatId, due, delay, label: schedLabel, target, at: Date.now() }),
          );
        } catch (err: any) {
          if (messageId) await editRich(chatId, messageId, `<b>⚠️ Could not schedule</b>\n${esc(String(err?.message ?? err).slice(0, 200))}`);
          await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Failed" }).catch(() => {});
          return;
        }
        const html = `<b>⏰ ${esc(schedLabel)}</b> · scheduled in ${esc(delay)}\n<i>${esc(clockLabel(due))}</i>\n${esc(clip(text, 300))}`;
        debugLog(`scheduled token=${token} due=${due} target=${target.id} session=${target.sessionID}`);
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, {}, [chatId]);
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: `Scheduled in ${delay}` }).catch(() => {});
        return;
      }
      if (st.mode === "later") {
        queue(target.id, { t: "later", sessionID: target.sessionID, text, chatId, label });
        debugLog(`later queued token=${token} target=${target.id} session=${target.sessionID}`);
        const html = `<b>⏳ ${esc(label)}</b> · queued for after the Director's final answer\n<i>${esc(clip(text, 300))}</i>`;
        if (messageId) await editRich(chatId, messageId, html);
        else await sendRich(html, {}, [chatId]);
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Queued" }).catch(() => {});
        return;
      }
      await sendToTarget(target, text, chatId, messageId, label);
      await tg("answerCallbackQuery", { callback_query_id: q.id, text: `Sent to ${label}` }).catch(() => {});
    }

    async function handleFormCallback(kind: string, token: string, fieldRaw: string, choice: string, q: any) {
      // stop the button spinner immediately, so taps never look dead
      await tg("answerCallbackQuery", { callback_query_id: q.id }).catch(() => {});
      const st = readForm(token);
      debugLog(`form token=${token} found=${!!st} done=${st?.done} index=${st?.index} choice=${choice}`);
      if (!st || st.done) return;

      try {
        if (fieldRaw === "review") {
          if (choice === "submit") await submitForm(st);
          else if (choice === "back") {
            st.index = prevField(st, st.fields.length);
            await showFormStep(st);
          } else if (choice === "cancel") {
            await cancelForm(st);
          }
          return;
        }

        const fi = Number(fieldRaw);
        if (fi !== st.index) return;
        const f = st.fields[fi] ?? {};

        if (choice === "cancel") {
          await cancelForm(st);
          return;
        }

        if (choice === "back") {
          st.index = prevField(st, st.index);
          await showFormStep(st);
          return;
        }

        if (choice === "custom") {
          st.awaitText = fi;
          writeForm(st);
          await editFormMessages(
            st,
            `<b>✏️ ${esc(st.project)}</b> · ${esc(fieldLabel(f))}\nType your answer in this chat.`,
            { reply_markup: { inline_keyboard: [[{ text: "✖ Cancel", callback_data: `f:${st.token}:${st.index}:cancel` }]] } },
          );
          return;
        }

        if (choice === "skip") {
          st.index = nextField(st);
          if (st.index >= st.fields.length) await showFormReview(st);
          else await showFormStep(st);
          return;
        }

        if (kind === "m") {
          const arr = Array.isArray(st.answers[f.key]) ? [...st.answers[f.key]] : [];
          if (choice === "done") {
            st.answers[f.key] = arr;
            st.index = nextField(st);
            if (st.index >= st.fields.length) await showFormReview(st);
            else await showFormStep(st);
            return;
          }
          const opt = optionsOf(f)[Number(choice)];
          if (!opt) return;
          const at = arr.indexOf(opt.value);
          if (at >= 0) arr.splice(at, 1);
          else arr.push(opt.value);
          st.answers[f.key] = arr;
          writeForm(st);
          const view = formView(st);
          await editFormMessages(st, view.html, view.extra);
          return;
        }

        let value: any;
        if (isBool(f)) value = choice === "yes";
        else {
          const opt = optionsOf(f)[Number(choice)];
          if (!opt) return;
          value = opt.value;
        }
        await applyFormAnswer(st, value);
      } catch (err: any) {
        await editFormMessages(
          st,
          `<b>⚠️ ${esc(st.project)}</b> · could not save\n${esc(String(err?.message ?? err).slice(0, 250))}`,
        );
      }
    }

    async function handleCallback(q: any) {
      const chatId = String(q?.message?.chat?.id ?? q?.from?.id ?? "");
      if (!isAllowed(chatId)) return;
      const parts = String(q.data ?? "").split(":");
      const kind = parts[0] ?? "";
      debugLog(`cb kind=${kind} chat=${chatId} data=${String(q.data ?? "")}`);
      if (kind === "c") {
        await handleMenuCallback(parts[1] ?? "", chatId, q.message?.message_id, q);
        return;
      }
      if (kind === "s") {
        await handleSendCallback(parts[1] ?? "", parts[2] ?? "", chatId, q.message?.message_id, q);
        return;
      }
      if (kind === "x") {
        await handleStopCallback(parts[1] ?? "", parts[2] ?? "", chatId, q.message?.message_id, q);
        return;
      }
      if (kind === "z") {
        await handleSchedCancel(parts[1] ?? "", chatId, q.message?.message_id, q);
        return;
      }
      if (kind === "w") {
        await handleNewChatCallback(parts[1] ?? "", parts[2] ?? "", chatId, q.message?.message_id, q);
        return;
      }
      if (kind === "f" || kind === "m") {
        await handleFormCallback(kind, parts[1] ?? "", parts[2] ?? "", parts[3] ?? "", q);
        return;
      }
      const rid = parts.slice(1).join(":");
      const p = pendingPermissions().find((x) => x.requestID === rid);
      if (!p) {
        await tg("answerCallbackQuery", { callback_query_id: q.id, text: "Already handled or expired" }).catch(() => {});
        return;
      }
      answerPermission(p, kind === "y" ? "once" : "reject");
      await tg("answerCallbackQuery", { callback_query_id: q.id, text: kind === "y" ? "Allowing…" : "Denying…" }).catch(() => {});
    }

    // only one plugin instance polls Telegram at a time
    const holdLock = () => claim(LOCK, instanceId, 45000);

    // scheduled prompts: only the poller instance fires them, so they never double-send
    async function runScheduled() {
      if (holdLock() === "no") return;
      for (const it of scheduledItems()) {
        if (Date.now() < Number(it.due)) continue;
        const src = SCHED_FILE(it.token);
        const work = `${src}.firing`;
        try { fs.renameSync(src, work); } catch { continue; } // another tick already took it
        const target = it.target ?? {};
        const to = it.chatId ? [it.chatId] : undefined;
        if (!isDirectorTarget(target)) {
          debugLog(`scheduled skipped token=${it.token} session=${target.sessionID} reason=not-director`);
          try { fs.unlinkSync(work); } catch {}
          continue;
        }
        const hostId = target.id as string;
        if (!hostId) {
          debugLog(`scheduled skipped token=${it.token} session=${target.sessionID}`);
          try { fs.unlinkSync(work); } catch {}
          continue;
        }
        try {
          queue(hostId, { t: "prompt", sessionID: target.sessionID, text: String(it.text ?? "") });
          debugLog(`scheduled fired token=${it.token} host=${hostId} session=${target.sessionID}`);
          await sendRich(
            `<b>⏰ ${esc(it.label ?? "")}</b> · sending scheduled message\n<i>${esc(clip(it.text, 300))}</i>`,
            {},
            to,
          ).catch(() => {});
        } catch (err: any) {
          debugLog(`scheduled failed token=${it.token}: ${String(err?.message ?? err).slice(0, 200)}`);
          await sendRich(
            `<b>⚠️ Scheduled message failed</b>\n${esc(String(err?.message ?? err).slice(0, 200))}`,
            {},
            to,
          ).catch(() => {});
        }
        try { fs.unlinkSync(work); } catch {}
      }
    }

    const scheduler = setInterval(() => { void runScheduled(); }, 10000);
    void runScheduled();

    void (async () => {
      let offset = 0;
      while (!ac.signal.aborted) {
        const lock = holdLock();
        if (lock === "no") { await sleep(15000); continue; }
        if (lock === "new") {
          // hot reloads should not spam "Bot online"
          const last = Number(readJson(ONLINE_FILE)?.ts ?? 0);
          if (Date.now() - last > 180000) {
            try { fs.writeFileSync(ONLINE_FILE, JSON.stringify({ ts: Date.now() })); } catch {}
            await sendRich("<b>🟢 Bot online</b>\nType a message to send it to OpenCode, or /help");
          }
        }
        try {
          const r = await tg("getUpdates", { offset, timeout: 25 }, 35000);
          for (const u of r.result ?? []) {
            offset = u.update_id + 1;
            if (u.callback_query) { await handleCallback(u.callback_query); continue; }
            const m = u.message;
            if (!m?.text) continue;
            if (m.date * 1000 < startedAt - 5000) continue; // ignore old messages from before startup
            const chatId = String(m.chat?.id ?? "");
            const senderId = String(m.from?.id ?? "");
            if (!isAllowed(chatId)) {
              if (senderId === DEFAULT_CHAT_ID && /^\/allow(?:@\w+)?(?:\s|$)/i.test(m.text.trim())) {
                CHAT_IDS.add(chatId);
                saveChats();
                await sendRich(`<b>✅ Linked</b> · <code>${esc(chatId)}</code>`, {}, [chatId]);
                continue;
              }
              const last = unknownAt.get(chatId) ?? 0;
              if (Date.now() - last > 60000) {
                unknownAt.set(chatId, Date.now());
                await sendRich(
                  `<b>🔒 Not linked</b>\nChat ID: <code>${esc(chatId)}</code>\n` +
                    `Send <code>/allow</code> here, or send <code>/allow ${esc(chatId)}</code> from your main chat.`,
                  {},
                  [chatId],
                );
              }
              continue;
            }
            await handleText(m.text, chatId);
          }
        } catch (err: any) { debugLog(`poll error: ${String(err?.message ?? err).slice(0, 200)}`); await sleep(3000); }
      }
    })();

    // let the model send screenshots when the user asks for one in plain language
    void (async () => {
      try {
        if (!ctx.tool?.transform) return;
        await ctx.tool.transform((editor: any) => {
          editor.add({
            name: "telegram_screenshot",
            description:
              "Capture and send screenshots to the user's Telegram chat. Use only when the user explicitly asks for a screenshot. " +
              "Sends one image per monitor, or a website screenshot when a URL is given.",
            input: {
              type: "object",
              properties: {
                url: { type: "string", description: "Website URL to capture. Omit to capture every monitor." },
              },
              additionalProperties: false,
            },
            execute: async (input: any, context: any) => {
              const sid = String(context?.sessionID ?? "");
              const s = sid ? sessions[sid] : undefined;
              // Workers/subagents and unknown sessions must never trigger Telegram output.
              if (!sid || !(await gateDirector(sid, s))) {
                debugLog(`tool denied tool=telegram_screenshot session=${sid}`);
                return { content: "Screenshot not sent to Telegram (only a verified project-room Director can send)." };
              }
              if (input?.url) {
                const shot = await webShot(normalizeUrl(String(input.url)));
                await sendShot(shot, `📸 ${project} · ${shot.label ?? input.url}`);
                return { content: `Screenshot sent to Telegram (${shot.label ?? input.url}).` };
              }
              if (s?.lastUrl) {
                const shot = await webShot(s.lastUrl);
                await sendShot(shot, `📸 ${project} · ${s.lastUrl}`);
                return { content: `Screenshot sent to Telegram (${s.lastUrl}).` };
              }
              const shots = await screenShots();
              await sendShots(shots, `📸 ${project}`);
              return { content: `Sent ${shots.length} monitor screenshot${shots.length === 1 ? "" : "s"} to Telegram.` };
            },
          });
        });
      } catch (e) {
        console.error("telegram-notify: could not register screenshot tool", e);
      }
    })();

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: ac.signal })) await onEvent(event);
      } catch (e) { console.error("telegram-notify:", e); }
    })();

    return () => {
      ac.abort();
      clearInterval(heartbeat);
      clearInterval(typing);
      clearInterval(reminder);
      clearInterval(inbox);
      clearInterval(scheduler);
      try { fs.unlinkSync(mine); } catch {}
      try { fs.unlinkSync(`${mine}.tmp`); } catch {}
      if (readJson(LOCK)?.id === instanceId) try { fs.unlinkSync(LOCK); } catch {}
      if (readJson(notifyFile)?.id === instanceId) try { fs.unlinkSync(notifyFile); } catch {}
    };
  },
};
