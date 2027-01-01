// voice-mode — inbound bridge for the voice_mode.py client (mic -> whisper -> here).
// The client drops jobs into <tmp>/oc-voice/inbox; each live plugin instance hears every
// job, and the job's target instance delivers it to the most recently active session in
// its project through ctx.session.prompt.
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ROOT = path.join(os.tmpdir(), "oc-voice");
const INSTANCES = path.join(ROOT, "instances");
const INBOX = path.join(ROOT, "inbox");
const RESULTS = path.join(ROOT, "results");
const ACTIVITY = path.join(ROOT, "activity");

const MAX_TEXT = 20000;
const HEARTBEAT_MS = 1500;
const POLL_MS = 180;
const LIST_REFRESH_MS = 4000;
const STALE_INSTANCE_MS = 60000;
const RESULT_TTL_MS = 10 * 60 * 1000;
const ACTIVITY_TTL_MS = 7 * 24 * 60 * 60 * 1000;

const norm = (p: string) => path.resolve(String(p ?? "")).toLowerCase();

export default {
  id: "voice-mode",
  setup(ctx: any) {
    const dir = ctx.location?.directory ?? process.cwd();
    const myDir = norm(dir);
    const project = path.basename(dir);
    const dirHash = crypto.createHash("sha1").update(myDir).digest("hex").slice(0, 12);
    const instanceId = `${process.pid}-${Math.random().toString(36).slice(2, 8)}`;
    for (const d of [ROOT, INSTANCES, INBOX, RESULTS, ACTIVITY]) {
      try { fs.mkdirSync(d, { recursive: true }); } catch {}
    }

    const regFile = path.join(INSTANCES, `${instanceId}.json`);
    const activityFile = path.join(ACTIVITY, `${dirHash}.json`);
    const activity = new Map<string, number>(); // sessionID -> last activity ms
    const known = new Set<string>(); // top-level sessions belonging to this directory
    const children = new Set<string>();
    const seen = new Set<string>();
    let stopped = false;
    const startedAt = Date.now();
    let lastResultCleanup = 0;
    let lastList = 0;
    let listing = false;

    const log = (msg: string) => {
      try { fs.appendFileSync(path.join(ROOT, "plugin.log"), `${new Date().toISOString()} [${project}] ${msg}\n`); } catch {}
    };

    // durable activity survives plugin reloads and server restarts
    try {
      const saved = JSON.parse(fs.readFileSync(activityFile, "utf8"));
      const cutoff = Date.now() - ACTIVITY_TTL_MS;
      for (const [sid, at] of Object.entries<any>(saved ?? {})) {
        if (typeof at === "number" && at > cutoff) activity.set(sid, at);
      }
    } catch {}

    function saveActivity() {
      try {
        const cutoff = Date.now() - ACTIVITY_TTL_MS;
        const out: Record<string, number> = {};
        for (const [sid, at] of activity) if (at > cutoff && known.has(sid)) out[sid] = at;
        const tmp = `${activityFile}.${instanceId}.tmp`;
        fs.writeFileSync(tmp, JSON.stringify(out));
        fs.renameSync(tmp, activityFile);
      } catch {}
    }

    function writeReg() {
      let top = 0;
      for (const v of activity.values()) if (v > top) top = v;
      const now = Date.now();
      try {
        fs.writeFileSync(`${regFile}.tmp`, JSON.stringify({
          instanceId,
          pid: process.pid,
          dir,
          project,
          startedAt,
          updated: now,
          lastActivityAt: top,
          sessions: known.size,
        }));
        fs.renameSync(`${regFile}.tmp`, regFile);
      } catch {}
      try {
        for (const name of fs.readdirSync(INSTANCES)) {
          if (!name.endsWith(".json") || name === `${instanceId}.json`) continue;
          const full = path.join(INSTANCES, name);
          try {
            const info = JSON.parse(fs.readFileSync(full, "utf8"));
            if (now - Number(info?.updated ?? 0) > STALE_INSTANCE_MS) fs.unlinkSync(full);
          } catch {}
        }
        if (now - lastResultCleanup > 60000) {
          lastResultCleanup = now;
          for (const name of fs.readdirSync(RESULTS)) {
            const full = path.join(RESULTS, name);
            try { if (now - fs.statSync(full).mtimeMs > RESULT_TTL_MS) fs.unlinkSync(full); } catch {}
          }
        }
      } catch {}
      saveActivity();
    }

    async function listSessions() {
      if (listing) return [];
      listing = true;
      try {
        const page = await ctx.session.list({ directory: dir, limit: 100 });
        const arr = Array.isArray(page) ? page : page?.data ?? page?.items ?? page?.sessions ?? [];
        const fresh = new Set<string>();
        for (const s of arr) {
          if (!s?.id || s.parentID) { if (s?.id) children.add(s.id); continue; }
          fresh.add(s.id);
          known.add(s.id);
          // a session we have never seen gets seeded from its last run start
          if (!activity.has(s.id)) {
            const busy = Number(s?.time?.busy ?? 0);
            if (busy > 0) activity.set(s.id, busy);
          }
        }
        // drop sessions that no longer exist in this directory
        for (const sid of [...activity.keys()]) if (!fresh.has(sid)) activity.delete(sid);
        lastList = Date.now();
        return arr;
      } catch {
        return [];
      } finally {
        listing = false;
      }
    }

    function score(s: any) {
      return Math.max(
        Number(activity.get(s?.id) ?? 0),
        Number(s?.time?.busy ?? 0),
      );
    }

    const touch = (sid: string) => {
      if (!sid || children.has(sid)) return;
      const prev = activity.get(sid) ?? 0;
      const now = Date.now();
      if (now > prev) activity.set(sid, now);
    };

    // live events keep the activity map fresh: prompts, runs, and tab views all count.
    // Events without a location are only trusted for sessions already known to this directory.
    const ac = new AbortController();
    void (async () => {
      try {
        for await (const e of ctx.event.subscribe({ signal: ac.signal })) {
          if (stopped) return;
          const evtDir = e?.location?.directory ?? e?.location?.path;
          const hasDir = !!evtDir;
          if (hasDir && norm(evtDir) !== myDir) continue;
          const d: any = e?.data ?? e?.properties ?? {};
          const sid = String(d.sessionID ?? d.sessionId ?? d.item?.sessionID ?? d.session?.id ?? "");
          if (!sid) continue;
          if (d.parentID) { children.add(sid); continue; }
          if (children.has(sid)) continue;
          if (!hasDir && !known.has(sid)) continue;
          const type = String(e?.type ?? "");
          if (type === "session.deleted" || type === "session.archived") {
            known.delete(sid);
            activity.delete(sid);
            continue;
          }
          if (type === "session.created" || hasDir) known.add(sid);
          if (/^(session\.|message\.|tui\.session\.select|form\.|permission\.)/.test(type)) touch(sid);
        }
      } catch (err: any) {
        if (!stopped) log(`event stream ended: ${String(err?.message ?? err).slice(0, 200)}`);
      }
    })();

    async function isBestUnaddressed(): Promise<boolean> {
      try {
        const now = Date.now();
        let best: any, bestAt = -1, bestUpd = -1;
        for (const name of fs.readdirSync(INSTANCES)) {
          if (!name.endsWith(".json")) continue;
          let info: any;
          try { info = JSON.parse(fs.readFileSync(path.join(INSTANCES, name), "utf8")); } catch { continue; }
          if (now - Number(info?.updated ?? 0) > 15000) continue;
          const at = Number(info?.lastActivityAt ?? 0), upd = Number(info?.updated ?? 0);
          if (at > bestAt || (at === bestAt && upd > bestUpd)) { best = info; bestAt = at; bestUpd = upd; }
        }
        return best?.instanceId === instanceId;
      } catch {
        return false;
      }
    }

    async function deliver(job: any, claimPath: string) {
      const text = String(job.text).slice(0, MAX_TEXT);
      const attempts: string[] = [];
      if (job.sessionID) {
        attempts.push(String(job.sessionID));
      } else {
        if (Date.now() - lastList > LIST_REFRESH_MS) await listSessions();
        const arr = await ctx.session.list({ directory: dir, limit: 100 }).then((p: any) => {
          return Array.isArray(p) ? p : p?.data ?? p?.items ?? p?.sessions ?? [];
        }).catch(() => []);
        const ranked = arr
          .filter((s: any) => s?.id && !s.parentID && !children.has(s.id))
          .sort((a: any, b: any) => score(b) - score(a))
          .map((s: any) => String(s.id));
        attempts.push(...ranked);
      }
      let result: any = { ok: false, error: "no session available in this project" };
      for (const sid of attempts) {
        try {
          await ctx.session.prompt({ sessionID: sid, text });
          known.add(sid);
          touch(sid);
          result = { ok: true, sessionID: sid };
          break;
        } catch (err: any) {
          result = { ok: false, sessionID: sid, error: String(err?.message ?? err).slice(0, 400) };
        }
      }
      const jobId = String(job.id ?? path.basename(claimPath));
      try {
        fs.writeFileSync(path.join(RESULTS, `${jobId}.json`), JSON.stringify({
          ...result,
          jobId,
          project,
          chars: text.length,
          at: Date.now(),
        }));
        log(`${result.ok ? "sent" : "failed"} job=${jobId} session=${result.sessionID ?? "-"} ${result.error ?? ""}`.trim());
      } catch {}
      try { fs.unlinkSync(claimPath); } catch {}
    }

    async function pollInbox() {
      let names: string[] = [];
      try { names = fs.readdirSync(INBOX); } catch { return; }
      for (const name of names) {
        if (!name.endsWith(".json")) continue;
        const full = path.join(INBOX, name);
        let job: any;
        try { job = JSON.parse(fs.readFileSync(full, "utf8")); } catch { continue; }
        if (!job || typeof job.text !== "string" || !job.text.trim()) {
          try { fs.unlinkSync(full); } catch {}
          continue;
        }
        if (job.instanceId && job.instanceId !== instanceId) continue;
        if (!job.instanceId && !(await isBestUnaddressed())) continue;
        if (seen.has(name)) continue;
        seen.add(name);
        const claim = path.join(INBOX, `${name}.claim-${instanceId}`);
        try {
          fs.renameSync(full, claim);
        } catch {
          seen.delete(name);
          continue;
        }
        void deliver(job, claim);
      }
    }

    writeReg();
    const beat = setInterval(() => {
      if (stopped) return;
      if (Date.now() - lastList > LIST_REFRESH_MS) void listSessions().then(() => writeReg());
      else writeReg();
    }, HEARTBEAT_MS);
    const poll = setInterval(() => { if (!stopped) void pollInbox(); }, POLL_MS);
    void listSessions().then(() => writeReg());
    log(`instance up id=${instanceId} dir=${dir}`);

    return () => {
      stopped = true;
      ac.abort();
      clearInterval(beat);
      clearInterval(poll);
      try { fs.unlinkSync(regFile); } catch {}
      saveActivity();
      log(`instance down id=${instanceId}`);
    };
  },
};
