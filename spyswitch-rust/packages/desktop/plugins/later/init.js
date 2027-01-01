// /later and /schedule for SpySwitch desktop, matching telegram-notify's semantics:
//   /later <text>      queues the prompt until the current run finishes successfully
//   /later <delay> <text>  (same as /schedule <delay> <text>)
//   /schedule ...      delays, "in/after" phrases, clock times, recurring, and list/cancel/pause
//   /at <clock> <text> clock time only
//   /scheduled         lists pending scheduled prompts
// A failed/interrupted run holds the queue through auto-continue; only a successful
// run releases it. Scheduled prompts fire at their due time regardless of run state.
// Prompts are sent with POST /api/session/:id/prompt { text }.

const plugin = require("@opencode/plugin");

const SCHEDULE_USAGE = [
    "Create:",
    "/schedule 1h <text> — delay",
    "/schedule at 18:30 <text> — clock time",
    "/schedule at tomorrow 9am <text>",
    "/schedule at 2026-12-31 23:59 <text>",
    "/schedule every 2h <text> — repeating",
    "/schedule every 30m for 5 <text> — limited repeat",
    "/schedule daily 9am <text>",
    "/schedule weekdays 9:00 <text>",
    "/schedule weekly mon 9am <text>",
    "Manage:",
    "/schedule list — pending schedules",
    "/schedule cancel <#|id|all>",
    "/schedule pause <#|id|all>",
    "/schedule resume <#|id|all>",
    "/schedule clear — cancel everything",
].join("\n");
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MAX_QUEUE = 5;
const MAX_SCHEDULED = 50;
const MIN_REPEAT_MS = 60000;

function formatDelay(ms) {
    const s = Math.max(1, Math.round(ms / 1000));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const parts = [];
    if (d) parts.push(`${d}d`);
    if (h) parts.push(`${h}h`);
    if (m) parts.push(`${m}m`);
    if (sec && !d && !h) parts.push(`${sec}s`);
    return parts.join(" ") || "0s";
}

// "1h", "3h", "90m", "1h30m", "2d", "1.5h", "1 hour and 30 min" — leading amount only.
function parseDurationMs(input) {
    const raw = String(input == null ? "" : input)
        .trim()
        .replace(/^(?:in|after)\s+/i, "");
    const head = raw.match(
        /^((?:\d+(?:\.\d+)?\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|s|m|h|d)\s*(?:,|and)?\s*)+)([\s\S]*)$/i,
    );
    if (!head) return null;
    let ms = 0;
    const re = /(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|s|m|h|d)/gi;
    let part;
    while ((part = re.exec(head[1]))) {
        const n = Number(part[1]);
        const unit = part[2].toLowerCase();
        const mult = unit.startsWith("d")
            ? 86400000
            : unit.startsWith("h")
              ? 3600000
              : unit.startsWith("mi") || unit === "m"
                ? 60000
                : 1000;
        ms += n * mult;
    }
    ms = Math.round(ms);
    if (!ms) return null;
    return { ms, rest: head[2].trim() };
}

function parseDelay(input) {
    const parsed = parseDurationMs(input);
    if (!parsed || !parsed.rest) return null;
    return { ms: parsed.ms, text: parsed.rest, label: formatDelay(parsed.ms) };
}

function civilFromDays(z) {
    const x = z + 719468;
    const era = Math.floor(x / 146097);
    const doe = x - era * 146097;
    const yoe = Math.floor(
        (doe - Math.floor(doe / 1460) + Math.floor(doe / 36524) - Math.floor(doe / 146096)) / 365,
    );
    const y = yoe + era * 400;
    const doy = doe - (365 * yoe + Math.floor(yoe / 4) - Math.floor(yoe / 100));
    const mp = Math.floor((5 * doy + 2) / 153);
    const d = doy - Math.floor((153 * mp + 2) / 5) + 1;
    const m = mp + (mp < 10 ? 3 : -9);
    return { year: y + (m <= 2 ? 1 : 0), month: m, day: d };
}

function daysFromCivil(year, month, day) {
    const y = year - (month <= 2 ? 1 : 0);
    const era = Math.floor(y / 400);
    const yoe = y - era * 400;
    const doy = Math.floor((153 * (month + (month > 2 ? -3 : 9)) + 2) / 5) + day - 1;
    const doe = yoe * 365 + Math.floor(yoe / 4) - Math.floor(yoe / 100) + doy;
    return era * 146097 + doe - 719468;
}

function validCivil(year, month, day) {
    if (year < 1970 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) return false;
    const c = civilFromDays(daysFromCivil(year, month, day));
    return c.year === year && c.month === month && c.day === day;
}

function dayOfWeek(days) {
    return (((days + 4) % 7) + 7) % 7;
}

function parseTimeText(input) {
    const m = String(input == null ? "" : input)
        .trim()
        .match(/^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s+([\s\S]+)$/i);
    if (!m) return null;
    const hasColon = m[2] != null;
    const ap = String(m[3] || "").toLowerCase();
    if (!hasColon && !ap) return null;
    let h = Number(m[1]);
    const min = Number(hasColon ? m[2] : 0);
    if (ap === "pm" && h < 12) h += 12;
    if (ap === "am" && h === 12) h = 0;
    if (h > 23 || min > 59) return null;
    const text = m[4].trim();
    if (!text) return null;
    return { h, min, text, minute: h * 60 + min };
}

function parseDatePrefix(input) {
    const raw = String(input == null ? "" : input).trim();
    let m = raw.match(/^(today|tomorrow)\s+([\s\S]+)$/i);
    if (m) return { dayOffset: /^tomorrow$/i.test(m[1]) ? 1 : 0, rest: m[2] };
    m = raw.match(/^(\d{4})-(\d{1,2})-(\d{1,2})\s+([\s\S]+)$/);
    if (m) {
        const year = Number(m[1]);
        const month = Number(m[2]);
        const day = Number(m[3]);
        if (!validCivil(year, month, day)) return null;
        return { days: daysFromCivil(year, month, day), rest: m[4] };
    }
    return null;
}

function formatMinuteOfDay(minute) {
    const m = ((Math.floor(Number(minute) || 0) % 1440) + 1440) % 1440;
    return `${pad2(Math.floor(m / 60))}:${pad2(m % 60)}`;
}

function formatRepeat(repeat) {
    if (!repeat || typeof repeat !== "object") return "";
    if (repeat.kind === "interval") return `every ${formatDelay(Number(repeat.ms) || 0)}`;
    if (repeat.kind === "daily") return `daily ${formatMinuteOfDay(repeat.minute)}`;
    if (repeat.kind === "weekdays") return `weekdays ${formatMinuteOfDay(repeat.minute)}`;
    if (repeat.kind === "weekly") {
        const day = DAYS[Math.max(0, Math.min(6, Number(repeat.dow) || 0))] || "Mon";
        return `weekly ${day} ${formatMinuteOfDay(repeat.minute)}`;
    }
    return "";
}

function pad2(n) {
    return String(n).padStart(2, "0");
}

function formatLocal(ts, offsetSec) {
    const local = Number(ts) + Number(offsetSec || 0) * 1000;
    const days = Math.floor(local / 86400000);
    const rem = ((local % 86400000) + 86400000) % 86400000;
    const hh = Math.floor(rem / 3600000);
    const mm = Math.floor((rem % 3600000) / 60000);
    const c = civilFromDays(days);
    const mon = MONTHS[Math.max(0, Math.min(11, c.month - 1))];
    return `${pad2(c.day)} ${mon}, ${pad2(hh)}:${pad2(mm)}`;
}

function clip(text, n) {
    const s = String(text == null ? "" : text);
    return s.length > n ? s.slice(0, n) + "…" : s;
}

module.exports = plugin.defineWindow((ctx) => {
    const Server = ctx.GetService("Server");
    const Sessions = ctx.GetService("Sessions");
    const Store = ctx.GetService("Store");
    const System = ctx.GetService("System");
    const Toast = ctx.GetService("Toast");

    const store = Store.Value("state", { queues: {}, scheduled: [] });
    const lease = Store.Value("lease", { owner: "", until: 0 });
    const instanceId = System.RandomId();

    const flushTimers = new Set();
    const flushing = new Set();
    let stopped = false;
    let timer = null;
    let pumping = false;

    function clockLabel(ts) {
        try {
            return formatLocal(ts, System.UtcOffset(Number(ts)));
        } catch (_) {
            return formatLocal(ts, 0);
        }
    }

    function getOffset(ts) {
        try {
            return Number(System.UtcOffset(Number(ts))) || 0;
        } catch (_) {
            return 0;
        }
    }

    function localDay(ts) {
        return Math.floor((Number(ts) + getOffset(ts) * 1000) / 86400000);
    }

    function parseClock(input) {
        const raw = String(input == null ? "" : input).trim();
        const now = System.Now();
        const offset = getOffset(now);
        const prefix = parseDatePrefix(raw);
        let rest = raw;
        let fixedDays = null;
        if (prefix) {
            rest = prefix.rest;
            fixedDays =
                prefix.days != null
                    ? prefix.days
                    : localDay(now) + Number(prefix.dayOffset || 0);
        } else if (/^(?:today|tomorrow)\b/i.test(raw)) {
            return null;
        }
        const time = parseTimeText(rest);
        if (!time) return null;
        let due;
        if (fixedDays != null) {
            due = fixedDays * 86400000 + time.minute * 60000 - offset * 1000;
            if (due <= now) return null;
        } else {
            due = localDay(now) * 86400000 + time.minute * 60000 - offset * 1000;
            if (due <= now) due += 86400000;
        }
        if (due <= now) return null;
        return { ms: due - now, text: time.text, label: `at ${clockLabel(due)}`, minute: time.minute, time: time };
    }

    function nextOccurrence(repeat, fromTs) {
        const from = Number(fromTs) || System.Now();
        if (!repeat || typeof repeat !== "object") return 0;
        if (repeat.kind === "interval") {
            const ms = Math.max(MIN_REPEAT_MS, Number(repeat.ms) || MIN_REPEAT_MS);
            return from + ms;
        }
        const offset = getOffset(from);
        const local = from + offset * 1000;
        const minute = Math.max(0, Math.min(1439, Math.floor(Number(repeat.minute) || 0)));
        let day = Math.floor(local / 86400000);
        let due = day * 86400000 + minute * 60000 - offset * 1000;
        if (repeat.kind === "daily") {
            if (due <= from) due += 86400000;
            return due;
        }
        if (repeat.kind === "weekdays") {
            if (due <= from) {
                day += 1;
                due += 86400000;
            }
            let guard = 0;
            while (guard < 8) {
                const dow = dayOfWeek(day);
                if (dow !== 0 && dow !== 6) break;
                day += 1;
                due += 86400000;
                guard += 1;
            }
            return due;
        }
        if (repeat.kind === "weekly") {
            const target = ((Math.floor(Number(repeat.dow) || 0) % 7) + 7) % 7;
            if (due <= from) {
                day += 1;
                due += 86400000;
            }
            let guard = 0;
            while (guard < 8 && dayOfWeek(day) !== target) {
                day += 1;
                due += 86400000;
                guard += 1;
            }
            return due;
        }
        return 0;
    }

    function scheduleTickNext(item) {
        if (!item.repeat) return 0;
        let next = nextOccurrence(item.repeat, item.due || System.Now());
        const now = System.Now();
        let guard = 0;
        // Skip missed occurrences after sleep/restart; keep the schedule in the future.
        while (next > 0 && next <= now && guard < 10000) {
            next = nextOccurrence(item.repeat, next);
            guard += 1;
        }
        return next;
    }

    function emptyState() {
        return { queues: {}, scheduled: [] };
    }

    function readState() {
        const raw = store.Get();
        const out = emptyState();
        if (!raw || typeof raw !== "object") return out;
        if (raw.queues && typeof raw.queues === "object" && !Array.isArray(raw.queues)) {
            for (const key of Object.keys(raw.queues)) {
                const q = raw.queues[key];
                if (!q || typeof q !== "object") continue;
                const items = [];
                if (Array.isArray(q.items)) {
                    for (const it of q.items) {
                        if (it && typeof it === "object" && typeof it.text === "string" && it.text) {
                            items.push({
                                text: it.text,
                                label: String(it.label || q.label || "Session"),
                                at: Number(it.at || 0),
                            });
                        }
                    }
                }
                out.queues[key] = {
                    items: items.slice(-MAX_QUEUE),
                    awaitingResume: !!q.awaitingResume,
                    lastEventAt: Number(q.lastEventAt || 0),
                    lastAttemptAt: Number(q.lastAttemptAt || 0),
                    sessionId: String(q.sessionId || ""),
                    server: String(q.server || ""),
                    directory: String(q.directory || ""),
                    label: String(q.label || ""),
                };
            }
        }
        if (Array.isArray(raw.scheduled)) {
            for (const it of raw.scheduled) {
                if (!it || typeof it !== "object" || !it.sessionId || typeof it.text !== "string" || !it.text) continue;
                let repeat = null;
                if (it.repeat && typeof it.repeat === "object") {
                    const kind = String(it.repeat.kind || "");
                    if (kind === "interval") {
                        const ms = Math.max(MIN_REPEAT_MS, Number(it.repeat.ms) || 0);
                        repeat = { kind, ms };
                    } else if (kind === "daily" || kind === "weekdays") {
                        const minute = Math.max(0, Math.min(1439, Math.floor(Number(it.repeat.minute) || 0)));
                        repeat = { kind, minute };
                    } else if (kind === "weekly") {
                        const dow = ((Math.floor(Number(it.repeat.dow) || 0) % 7) + 7) % 7;
                        const minute = Math.max(0, Math.min(1439, Math.floor(Number(it.repeat.minute) || 0)));
                        repeat = { kind, dow, minute };
                    }
                }
                out.scheduled.push({
                    id: String(it.id || ""),
                    sessionId: String(it.sessionId || ""),
                    server: String(it.server || ""),
                    directory: String(it.directory || ""),
                    text: it.text,
                    due: Number(it.due || 0),
                    label: String(it.label || "Session"),
                    delay: String(it.delay || ""),
                    createdAt: Number(it.createdAt || 0),
                    repeat,
                    remaining: repeat ? Math.max(0, Math.floor(Number(it.remaining) || 0)) : 0,
                    paused: !!it.paused,
                    remainingMs: Math.max(0, Number(it.remainingMs || 0)),
                    lastFiredAt: Number(it.lastFiredAt || 0),
                });
            }
        }
        return out;
    }

    function pruneState(s) {
        for (const key of Object.keys(s.queues)) {
            const q = s.queues[key];
            if (!q || ((!q.items || !q.items.length) && !q.awaitingResume)) delete s.queues[key];
        }
        const keys = Object.keys(s.queues);
        if (keys.length > 200) {
            keys.sort((a, b) => Number(s.queues[a].lastEventAt || 0) - Number(s.queues[b].lastEventAt || 0));
            for (const key of keys.slice(0, keys.length - 200)) delete s.queues[key];
        }
    }

    function writeState(s) {
        pruneState(s);
        store.Set(s);
    }

    // A reloaded window loses in-flight hold flags; let the idle sweep re-evaluate from session state.
    (function resetStaleHolds() {
        const s = readState();
        let touched = false;
        for (const key of Object.keys(s.queues)) {
            if (s.queues[key].awaitingResume) {
                s.queues[key].awaitingResume = false;
                s.queues[key].lastEventAt = 0;
                touched = true;
            }
        }
        if (touched) writeState(s);
    })();

    function keyFor(server, sid) {
        return String(server || "") + "\u0000" + String(sid || "");
    }

    function findEntryKey(s, server, sid) {
        const exact = keyFor(server, sid);
        if (s.queues[exact]) return exact;
        const suffix = "\u0000" + String(sid || "");
        let looseByAny = "";
        let looseBySid = "";
        for (const key of Object.keys(s.queues)) {
            if (!key.endsWith(suffix)) continue;
            const entry = s.queues[key];
            if (entry.sessionId && entry.sessionId === sid) {
                looseBySid = key;
                if (String(entry.server || "") === String(server || "")) looseByAny = key;
            }
        }
        return looseByAny || looseBySid || "";
    }

    function getSession(sid, server) {
        if (!sid) return null;
        try {
            let sess = null;
            if (server) sess = Sessions.Get(sid, server);
            if (!sess) sess = Sessions.Get(sid);
            return sess || null;
        } catch (_) {
            return null;
        }
    }

    function shortDir(dir) {
        if (!dir) return "";
        const parts = String(dir).split(/[\\/]+/).filter(Boolean);
        return parts.length ? parts[parts.length - 1] : "";
    }

    function labelFor(target, session) {
        const title = session && session.title ? String(session.title).trim() : "";
        if (title) return title;
        const dir = target ? target.directory : session && session.directory;
        return shortDir(dir) || (target && target.sid ? String(target.sid).slice(0, 12) : "Session");
    }

    function currentTarget() {
        let routed = null;
        try {
            routed = Sessions.Routed();
        } catch (_) {}
        if (!routed || !routed.id) return null;
        const sid = String(routed.id);
        const server = String(routed.serverId || "");
        let session = null;
        try {
            session = (server && Sessions.Get(sid, server)) || Sessions.Get(sid) || routed;
        } catch (_) {
            session = routed;
        }
        const src = session || routed;
        const dir = String(src.directory || routed.directory || "");
        return {
            sid,
            server,
            directory: dir,
            label: labelFor({ sid, directory: dir }, src),
            session: src,
        };
    }

    function sendPrompt(entry, text) {
        const opts = { timeout: 30 };
        if (entry.server) opts.server = entry.server;
        if (entry.directory) opts.directory = entry.directory;
        const sid = Server.EncodeUri(String(entry.sessionId || ""));
        return Server.RequestAsync("POST", `/api/session/${sid}/prompt`, { text: text }, opts);
    }

    function describeError(res, err) {
        if (err) return String((err && err.message) || err).slice(0, 250);
        if (!res) return "Send failed";
        const j = res.json && typeof res.json === "object" ? res.json : null;
        const msg =
            (j && (j.message || (j.error && (j.error.message || j.error)))) ||
            res.error ||
            (res.status ? `HTTP ${res.status}` : "Send failed");
        return String(msg).slice(0, 250);
    }

    function queueLater(target, text) {
        const s = readState();
        const key = keyFor(target.server, target.sid);
        let entry = s.queues[key];
        const now = System.Now();
        if (!entry) {
            entry = {
                items: [],
                awaitingResume: false,
                lastEventAt: now,
                lastAttemptAt: 0,
                sessionId: target.sid,
                server: target.server,
                directory: target.directory,
                label: target.label,
            };
            s.queues[key] = entry;
        }
        entry.sessionId = target.sid;
        entry.server = target.server;
        entry.directory = target.directory;
        entry.label = target.label;
        entry.lastEventAt = Math.max(Number(entry.lastEventAt || 0), now);
        entry.items.push({ text, label: target.label, at: now });
        entry.items = entry.items.slice(-MAX_QUEUE);
        writeState(s);
        Toast.Success(
            "Queued",
            `${target.label} · queued for after the current run finishes\n${clip(text, 300)}`,
        );
    }

    function scheduleItem(target, text, ms, opts) {
        const s = readState();
        if (s.scheduled.length >= MAX_SCHEDULED) {
            Toast.Error("Scheduled list full", `Cancel something first (max ${MAX_SCHEDULED} pending).`);
            return null;
        }
        const now = System.Now();
        const o = opts && typeof opts === "object" ? opts : {};
        const repeat = o.repeat || null;
        const remaining = repeat ? Math.max(0, Math.floor(Number(o.remaining) || 0)) : 0;
        let due = o.due != null ? Number(o.due) : 0;
        if (!due) {
            const delayMs = Math.max(repeat ? MIN_REPEAT_MS : 1000, Number(ms) || 0);
            due = now + delayMs;
        }
        if (!(due > now)) {
            Toast.Error("Schedule failed", "That time is in the past.");
            return null;
        }
        const delay = formatDelay(Math.max(1000, due - now));
        const item = {
            id: System.RandomId(),
            sessionId: target.sid,
            server: target.server,
            directory: target.directory,
            text,
            due,
            label: target.label,
            delay,
            createdAt: now,
            repeat,
            remaining,
            paused: false,
            remainingMs: 0,
            lastFiredAt: 0,
        };
        s.scheduled.push(item);
        writeState(s);
        if (repeat) {
            const count = remaining > 0 ? ` · ${remaining}x` : "";
            Toast.Success(
                "Scheduled",
                `${target.label} · ${formatRepeat(repeat)}${count}\nNext: ${clockLabel(due)}\n${clip(text, 300)}`,
            );
        } else {
            Toast.Success(
                "Scheduled",
                `${target.label} · scheduled in ${delay}\n${clockLabel(due)}\n${clip(text, 300)}`,
            );
        }
        return item;
    }

    async function fireScheduled(item) {
        if (stopped) return;
        const sess = getSession(item.sessionId, item.server);
        if (!sess) {
            Toast.Error("Scheduled message failed", `${item.label || "Session"} · session no longer exists`);
            return;
        }
        try {
            const res = await sendPrompt(item, item.text);
            if (res && res.ok) {
                Toast.Success(
                    "Scheduled message sent",
                    `${item.label || "Session"} · ${clip(item.text, 300)}`,
                );
            } else {
                Toast.Error("Scheduled message failed", describeError(res, null));
            }
        } catch (err) {
            Toast.Error("Scheduled message failed", describeError(null, err));
        }
    }

    function runScheduled() {
        if (stopped || pumping) return;
        const s = readState();
        if (!s.scheduled.length) return;
        const now = System.Now();
        const due = s.scheduled
            .filter((it) => !it.paused && Number(it.due || 0) <= now)
            .sort((a, b) => a.due - b.due);
        if (!due.length) return;
        const ids = new Set(due.map((it) => it.id));
        s.scheduled = s.scheduled.filter((it) => !ids.has(it.id));
        for (const item of due) {
            if (!item.repeat) continue;
            const fireAgain = item.remaining === 0 || item.remaining > 1;
            const nextDue = scheduleTickNext(item);
            if (fireAgain && nextDue > 0) {
                s.scheduled.push({
                    ...item,
                    due: nextDue,
                    delay: formatDelay(Math.max(1000, nextDue - now)),
                    remaining: item.remaining > 0 ? item.remaining - 1 : 0,
                    paused: false,
                    remainingMs: 0,
                    lastFiredAt: now,
                });
            }
        }
        // Remove from the store before sending so a second window cannot fire it twice.
        writeState(s);
        pumping = true;
        task.spawn(async () => {
            try {
                for (const item of due) {
                    await fireScheduled(item);
                }
            } finally {
                pumping = false;
            }
        });
    }

    async function doFlush(key, fromSuccess) {
        if (fromSuccess) {
            await task.wait(1.2);
            if (stopped) return;
        }
        const current = readState();
        const entry = current.queues[key];
        if (!entry || !entry.items || !entry.items.length || entry.awaitingResume) return;
        const live = getSession(entry.sessionId, entry.server);
        if (!live || live.busy === true) return;
        const item = entry.items[0];
        const label = item.label || entry.label || "Session";
        try {
            const res = await sendPrompt(entry, item.text);
            const after = readState();
            const e2 = after.queues[key];
            if (res && res.ok) {
                if (e2) {
                    e2.items.shift();
                    e2.lastAttemptAt = 0;
                    e2.lastEventAt = System.Now();
                    writeState(after);
                }
                Toast.Success("Queued message sent", `${label} · ${clip(item.text, 300)}`);
            } else {
                if (e2) {
                    e2.lastAttemptAt = System.Now();
                    writeState(after);
                }
                Toast.Error("Queued message failed", describeError(res, null));
            }
        } catch (err) {
            const after = readState();
            const e2 = after.queues[key];
            if (e2) {
                e2.lastAttemptAt = System.Now();
                writeState(after);
            }
            Toast.Error("Queued message failed", describeError(null, err));
        }
    }

    function flushKey(key, fromSuccess) {
        if (stopped || flushing.has(key)) return;
        const s = readState();
        const entry = s.queues[key];
        if (!entry || !entry.items || !entry.items.length) return;
        if (entry.awaitingResume) return;
        const now = System.Now();
        const sess = getSession(entry.sessionId, entry.server);
        if (!sess || sess.busy === true) return;
        if (!fromSuccess) {
            if (now - Number(entry.lastEventAt || 0) < 3000) return;
            if (now - Number(entry.lastAttemptAt || 0) < 3000) return;
        }
        flushing.add(key);
        task.spawn(async () => {
            try {
                await doFlush(key, fromSuccess);
            } finally {
                flushing.delete(key);
            }
        });
    }

    function flushIdleQueues() {
        const s = readState();
        const now = System.Now();
        for (const key of Object.keys(s.queues)) {
            const entry = s.queues[key];
            if (!entry || !entry.items || !entry.items.length) continue;
            if (entry.awaitingResume) continue;
            if (flushing.has(key)) continue;
            if (now - Number(entry.lastEventAt || 0) < 3000) continue;
            if (now - Number(entry.lastAttemptAt || 0) < 3000) continue;
            const sess = getSession(entry.sessionId, entry.server);
            if (!sess || sess.busy === true) continue;
            flushKey(key, false);
        }
    }

    function ownPump() {
        const now = System.Now();
        const cur = lease.Get();
        if (cur && typeof cur === "object" && cur.owner && cur.owner !== instanceId && Number(cur.until || 0) > now) {
            return false;
        }
        try {
            lease.Set({ owner: instanceId, until: now + 2500 });
        } catch (_) {}
        return true;
    }

    function scheduleFlush(key) {
        const id = setTimeout(() => {
            flushTimers.delete(id);
            if (!stopped && ownPump()) flushKey(key, true);
        }, 1200);
        flushTimers.add(id);
    }

    function readEvent(event) {
        const payload = event && event.data;
        const data =
            payload && typeof payload === "object" && payload.sessionID == null && payload.data != null
                ? payload.data
                : payload;
        const sid =
            data && typeof data === "object" && data.sessionID != null ? String(data.sessionID) : "";
        const server = String((event && (event.serverId || event.server)) || "");
        const directory = String((event && event.directory) || "");
        return { sid, server, directory };
    }

    function onEvent(kind, event) {
        if (stopped) return;
        const info = readEvent(event);
        if (!info.sid) return;
        const now = System.Now();
        const s = readState();
        let key = findEntryKey(s, info.server, info.sid);

        if (kind === "started") {
            if (!key) return;
            s.queues[key].lastEventAt = now;
            writeState(s);
            return;
        }
        if (kind === "succeeded") {
            if (!key) return;
            const entry = s.queues[key];
            entry.awaitingResume = false;
            entry.lastEventAt = now;
            entry.lastAttemptAt = 0;
            const hasItems = entry.items.length > 0;
            writeState(s);
            if (hasItems && ownPump()) scheduleFlush(key);
            return;
        }
        // failed / interrupted: hold the queue through auto-continue until a success.
        if (!key) {
            key = keyFor(info.server, info.sid);
            const sess = getSession(info.sid, info.server);
            const dir = (sess && sess.directory) || info.directory || "";
            s.queues[key] = {
                items: [],
                awaitingResume: true,
                lastEventAt: now,
                lastAttemptAt: 0,
                sessionId: info.sid,
                server: info.server,
                directory: dir,
                label: labelFor({ sid: info.sid, directory: dir }, sess),
            };
        } else {
            s.queues[key].awaitingResume = true;
            s.queues[key].lastEventAt = now;
        }
        writeState(s);
    }

    function tick() {
        if (stopped) return;
        if (!ownPump()) return;
        runScheduled();
        flushIdleQueues();
    }

    function registerEvent(name, kind) {
        try {
            Server.OnEvent(name, { server: "*" }).Connect((event) => onEvent(kind, event));
        } catch (_) {}
    }

    registerEvent("session.execution.started", "started");
    registerEvent("session.execution.succeeded", "succeeded");
    registerEvent("session.execution.failed", "failed");
    registerEvent("session.execution.interrupted", "interrupted");

    // Dormancy pin: host dormancy sleeps window-half VMs whose plugin shows nothing in the
    // window, and timers alone do not keep the VM awake. A titlebar item whose show() returns
    // null renders nothing while marking the plugin as shown so the timer/event pump survives.
    ctx.AddTitlebarItem({
        id: "later-keepalive",
        show() {
            return null;
        },
        run() {},
    });

    timer = setInterval(tick, 500);

    ctx.Disposing.Connect(() => {
        stopped = true;
        if (timer != null) {
            clearInterval(timer);
            timer = null;
        }
        for (const id of Array.from(flushTimers)) {
            clearTimeout(id);
        }
        flushTimers.clear();
    });

    function usage(title, description) {
        Toast.Info(title, description);
        return null;
    }

    function cmdLater(input) {
        const arg = String(input == null ? "" : input).trim();
        if (!arg) return usage("Usage", "/later <text> queues it until the current run finishes");
        const target = currentTarget();
        if (!target) return usage("No session yet", "Open a session and run anything once, then try again.");
        const asDelay = parseDelay(arg);
        if (asDelay) {
            scheduleItem(target, asDelay.text, asDelay.ms);
            return null;
        }
        queueLater(target, arg);
        return null;
    }

    function requireTarget() {
        const target = currentTarget();
        if (!target) {
            usage("No session yet", "Open a session and run anything once, then try again.");
            return null;
        }
        return target;
    }

    function parseRepeatCount(rest) {
        const raw = String(rest == null ? "" : rest).trim();
        let m = raw.match(/^for\s+(\d+)\s*(?:times?|x)?\s+([\s\S]+)$/i);
        if (!m) m = raw.match(/^(\d+)\s*x\s+([\s\S]+)$/i);
        if (!m) return { count: 0, text: raw };
        const count = Math.floor(Number(m[1]));
        const text = m[2].trim();
        if (!count || count < 1 || !text) return null;
        return { count, text };
    }

    function parseWeekdayHead(input) {
        const m = String(input == null ? "" : input)
            .trim()
            .match(/^(sun|mon|tue|wed|thu|fri|sat)[a-z]*\s+([\s\S]+)$/i);
        if (!m) return null;
        const idx = { sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6 }[m[1].toLowerCase()];
        return { dow: idx, rest: m[2] };
    }

    function sortedScheduled(s) {
        return s.scheduled.slice().sort((a, b) => Number(a.due || 0) - Number(b.due || 0));
    }

    function resolveScheduled(s, spec, allowAll) {
        const key = String(spec == null ? "" : spec)
            .trim()
            .toLowerCase()
            .replace(/^#/, "");
        const sorted = sortedScheduled(s);
        if (!key) return { matches: [], all: false, valid: false };
        if (key === "all" || key === "*") {
            if (!allowAll) return { matches: [], all: false, valid: false };
            return { matches: sorted, all: true, valid: true };
        }
        if (/^\d+$/.test(key)) {
            const idx = Number(key) - 1;
            if (idx < 0 || idx >= sorted.length) return { matches: [], all: false, valid: true };
            return { matches: [sorted[idx]], all: false, valid: true };
        }
        const matches = sorted.filter((it) => String(it.id || "").toLowerCase().startsWith(key));
        return { matches, all: false, valid: true };
    }

    function cmdScheduled() {
        const items = sortedScheduled(readState());
        if (!items.length) return usage("Scheduled", "Nothing scheduled.");
        const lines = items.slice(0, 12).map((it, i) => {
            const short = String(it.id || "").slice(0, 6);
            const timing = it.paused
                ? it.repeat
                    ? `paused · ${formatRepeat(it.repeat)}`
                    : `paused · ${formatDelay(Math.max(1000, Number(it.remainingMs) || 1000))} left`
                : `${clockLabel(Number(it.due))}${it.repeat ? ` · ${formatRepeat(it.repeat)}` : ""}${
                      it.remaining > 0 ? ` · ${it.remaining}x left` : ""
                  }`;
            return `#${i + 1} (${short}) ${timing} · ${it.label}\n   ${clip(it.text, 100)}`;
        });
        if (items.length > 12) lines.push(`+${items.length - 12} more`);
        return usage("Scheduled", lines.join("\n\n"));
    }

    function cmdCancel(input) {
        const arg = String(input == null ? "" : input).trim();
        if (!arg) return usage("Cancel schedule", "/schedule cancel <#|id|all>");
        const s = readState();
        const found = resolveScheduled(s, arg, true);
        if (!found.matches.length) return usage("Cancel schedule", `No schedule matches "${arg}".`);
        if (!found.all && found.matches.length > 1) {
            return usage("Cancel schedule", `"${arg}" matches ${found.matches.length} schedules; use # or a longer id.`);
        }
        const ids = new Set(found.matches.map((it) => it.id));
        s.scheduled = s.scheduled.filter((it) => !ids.has(it.id));
        writeState(s);
        Toast.Success("Schedule cancelled", `${ids.size} cancelled${found.all ? " (all)" : ""}.`);
        return null;
    }

    function cmdPause(input) {
        const arg = String(input == null ? "" : input).trim();
        if (!arg) return usage("Pause schedule", "/schedule pause <#|id|all>");
        const s = readState();
        const now = System.Now();
        const found = resolveScheduled(s, arg, true);
        if (!found.matches.length) return usage("Pause schedule", `No schedule matches "${arg}".`);
        if (!found.all && found.matches.length > 1) {
            return usage("Pause schedule", `"${arg}" matches ${found.matches.length} schedules; use # or a longer id.`);
        }
        let changed = 0;
        for (const target of found.matches) {
            const live = s.scheduled.find((it) => it.id === target.id);
            if (!live || live.paused) continue;
            live.paused = true;
            live.remainingMs = Math.max(1000, Number(live.due || now) - now);
            changed += 1;
        }
        if (!changed) return usage("Pause schedule", "Already paused.");
        writeState(s);
        Toast.Success("Schedule paused", `${changed} paused.`);
        return null;
    }

    function cmdResume(input) {
        const arg = String(input == null ? "" : input).trim();
        if (!arg) return usage("Resume schedule", "/schedule resume <#|id|all>");
        const s = readState();
        const now = System.Now();
        const found = resolveScheduled(s, arg, true);
        if (!found.matches.length) return usage("Resume schedule", `No schedule matches "${arg}".`);
        if (!found.all && found.matches.length > 1) {
            return usage("Resume schedule", `"${arg}" matches ${found.matches.length} schedules; use # or a longer id.`);
        }
        let changed = 0;
        for (const target of found.matches) {
            const live = s.scheduled.find((it) => it.id === target.id);
            if (!live || !live.paused) continue;
            if (live.repeat) {
                const next = nextOccurrence(live.repeat, now);
                live.due = next > now ? next : now + MIN_REPEAT_MS;
                live.remainingMs = 0;
            } else {
                live.due = now + Math.max(1000, Number(live.remainingMs) || 1000);
                live.remainingMs = 0;
            }
            live.paused = false;
            changed += 1;
        }
        if (!changed) return usage("Resume schedule", "Nothing paused.");
        writeState(s);
        Toast.Success("Schedule resumed", `${changed} resumed.`);
        return null;
    }

    function scheduleRecurring(target, repeat, text, remaining) {
        const now = System.Now();
        const due = nextOccurrence(repeat, now);
        if (!due || due <= now) return usage("Schedule failed", "Could not compute the next time.");
        scheduleItem(target, text, due - now, { repeat, due, remaining });
        return null;
    }

    function cmdSchedule(input) {
        const arg = String(input == null ? "" : input).trim();
        if (!arg || /^(?:help|options|\?|-h|--help)$/i.test(arg)) return usage("Schedule options", SCHEDULE_USAGE);
        const first = arg.split(/\s+/)[0].toLowerCase();
        const rest = arg.slice(first.length).trim();
        if (first === "list" || first === "ls" || first === "show" || first === "status") return cmdScheduled();
        if (first === "cancel" || first === "remove" || first === "delete" || first === "rm" || first === "unschedule") {
            return cmdCancel(rest);
        }
        if (first === "clear" || first === "cancelall") return cmdCancel("all");
        if (first === "pause") return cmdPause(rest);
        if (first === "resume" || first === "unpause") return cmdResume(rest);

        const target = requireTarget();
        if (!target) return null;

        if (first === "every") {
            const dur = parseDurationMs(rest);
            if (!dur) return usage("Schedule", "Usage: /schedule every <interval> [for <count>] <text>");
            if (dur.ms < MIN_REPEAT_MS) return usage("Schedule", "Repeat interval must be at least 1m.");
            const counted = parseRepeatCount(dur.rest);
            if (!counted || !counted.text) {
                return usage("Schedule", "Usage: /schedule every <interval> [for <count>] <text>");
            }
            return scheduleRecurring(target, { kind: "interval", ms: dur.ms }, counted.text, counted.count);
        }
        if (first === "daily" || first === "weekdays") {
            const time = parseTimeText(rest.replace(/^at\s+/i, ""));
            if (!time) return usage("Schedule", `Usage: /schedule ${first} <HH:MM|H am/pm> <text>`);
            return scheduleRecurring(target, { kind: first, minute: time.minute }, time.text, 0);
        }
        if (first === "weekly") {
            const day = parseWeekdayHead(rest);
            const time = day ? parseTimeText(day.rest.replace(/^at\s+/i, "")) : null;
            if (!day || !time) return usage("Schedule", "Usage: /schedule weekly <mon..sun> <HH:MM|H am/pm> <text>");
            return scheduleRecurring(
                target,
                { kind: "weekly", dow: day.dow, minute: time.minute },
                time.text,
                0,
            );
        }
        if (first === "at") {
            const parsed = parseClock(rest);
            if (!parsed) return usage("Schedule", "Usage: /schedule at [today|tomorrow|YYYY-MM-DD] HH:MM <text>");
            scheduleItem(target, parsed.text, parsed.ms);
            return null;
        }
        if (first === "in" || first === "after") {
            const parsed = parseDelay(arg);
            if (!parsed) return usage("Schedule", "Usage: /schedule in <delay> <text>");
            scheduleItem(target, parsed.text, parsed.ms);
            return null;
        }
        // Bare delay or clock/date form.
        const looksClock =
            /^(?:today|tomorrow|\d{4}-\d{1,2}-\d{1,2})\b/i.test(arg) ||
            /^\d{1,2}:\d{2}\b/.test(arg) ||
            /^\d{1,2}\s*(?:am|pm)\b/i.test(arg);
        const parsed = looksClock ? parseClock(arg) : parseDelay(arg);
        if (!parsed) return usage("Schedule options", SCHEDULE_USAGE);
        scheduleItem(target, parsed.text, parsed.ms);
        return null;
    }

    function cmdAt(input) {
        const arg = String(input == null ? "" : input).trim();
        const target = requireTarget();
        if (!target) return null;
        const parsed = parseClock(arg);
        if (!parsed) return usage("Usage", "/at [today|tomorrow|YYYY-MM-DD] 18:30 <text>");
        scheduleItem(target, parsed.text, parsed.ms);
        return null;
    }

    function addSlash(id, name, title, description, keywords, handler) {
        ctx.AddCommand({
            id,
            title,
            description,
            keywords,
            group: "Session",
            section: "session",
            slash: { name, arguments: true },
            hidden: true,
            requiresSession: true,
            run: handler,
        });
    }

    addSlash(
        "later",
        "later",
        "Later",
        "Queue a prompt until the current run finishes",
        "later queue after done finish",
        cmdLater,
    );
    addSlash(
        "queue",
        "queue",
        "Queue",
        "Alias of /later",
        "queue later after done finish",
        cmdLater,
    );
    addSlash(
        "schedule",
        "schedule",
        "Schedule",
        "Send a prompt after a delay or at a clock time",
        "schedule delay remind timer in",
        cmdSchedule,
    );
    addSlash(
        "sched",
        "sched",
        "Schedule (alias)",
        "Alias of /schedule",
        "sched schedule delay remind timer",
        cmdSchedule,
    );
    addSlash(
        "in",
        "in",
        "In",
        "Alias of /schedule",
        "in schedule delay remind timer",
        cmdSchedule,
    );
    addSlash(
        "remind",
        "remind",
        "Remind",
        "Alias of /schedule",
        "remind schedule delay timer",
        cmdSchedule,
    );
    addSlash(
        "at",
        "at",
        "At",
        "Send a prompt at a clock time",
        "at clock time schedule",
        cmdAt,
    );
    addSlash(
        "scheduled",
        "scheduled",
        "Scheduled",
        "List pending scheduled prompts",
        "scheduled list pending timers",
        cmdScheduled,
    );
});
