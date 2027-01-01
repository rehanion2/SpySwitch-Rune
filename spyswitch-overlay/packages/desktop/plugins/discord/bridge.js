// Discord bridge: bot tokens in the OS keyring, locked session-to-channel exports, and
// outbound mirroring of session messages to each export's primary channel.
//
// Lock model: as soon as an export record is written for a session, that session is bound
// permanently to the chosen bot, guild, primary channel and extra channels. A pending record
// (some channels not created yet) can only be retried; it cannot be reconfigured, unlinked,
// deleted, or re-exported. Alias/extra channels are create-only and never receive mirrored
// messages.

const api = require("./api.js");
const store = require("./store.js");

const MAX_EXTRA_CHANNELS = 24;
const MAX_POLL_PAGES = 3;
const MAX_MIRROR_MESSAGES = 12;
const MESSAGE_CHUNK_CHARS = 1900;
const MAX_CHANNEL_NAME = 90;

const PERM_ADMINISTRATOR = 3;
const PERM_MANAGE_CHANNELS = 4;
const PERM_MANAGE_ROLES = 28;

function fail(message) {
    return { ok: false, error: String(message || "") };
}

// Discord permission integers can exceed 2^53, so read one bit with decimal string math.
function hasPermission(permissions, bit) {
    if (bit < 0 || bit > 52) {
        return false;
    }
    const digits = String(permissions == null ? "0" : permissions);
    const mod = Math.pow(2, bit + 1);
    let rem = 0;
    for (let i = 0; i < digits.length; i++) {
        const code = digits.charCodeAt(i);
        if (code < 48 || code > 57) {
            continue;
        }
        rem = (rem * 10 + (code - 48)) % mod;
    }
    return Math.floor(rem / Math.pow(2, bit)) % 2 === 1;
}

function guildAllows(guild, bit) {
    if (!guild) {
        return false;
    }
    if (guild.owner === true) {
        return true;
    }
    return hasPermission(guild.permissions, PERM_ADMINISTRATOR) || hasPermission(guild.permissions, bit);
}

function slugify(text, fallback) {
    let s = String(text == null ? "" : text).toLowerCase();
    s = s
        .replace(/[^a-z0-9-_ ]+/g, " ")
        .replace(/[\s_]+/g, "-")
        .replace(/-+/g, "-")
        .replace(/^-+|-+$/g, "");
    if (s.length > MAX_CHANNEL_NAME) {
        s = s.slice(0, MAX_CHANNEL_NAME).replace(/-+$/g, "");
    }
    return s || fallback;
}

function uniqueName(base, used) {
    if (!used.has(base)) {
        used.add(base);
        return base;
    }
    for (let n = 2; n < 500; n++) {
        const suffix = "-" + String(n);
        const trimmed = base.slice(0, MAX_CHANNEL_NAME - suffix.length).replace(/-+$/g, "");
        const candidate = trimmed + suffix;
        if (!used.has(candidate)) {
            used.add(candidate);
            return candidate;
        }
    }
    const fallback = (base.slice(0, MAX_CHANNEL_NAME - 6) + "-" + String(used.size)).replace(/-+$/g, "");
    used.add(fallback);
    return fallback;
}

function messageTime(msg) {
    const raw = msg && msg.time ? msg.time.created : 0;
    if (typeof raw === "number" && isFinite(raw)) {
        return raw;
    }
    const parsed = Date.parse(String(raw || ""));
    return isFinite(parsed) ? parsed : 0;
}

function assistantComplete(msg) {
    if (!msg || msg.type !== "assistant") {
        return true;
    }
    const t = msg.time && typeof msg.time === "object" ? msg.time : {};
    return t.completed != null || typeof msg.finish === "string";
}

function assistantText(msg) {
    if (!msg || !Array.isArray(msg.content)) {
        return "";
    }
    const parts = [];
    for (const block of msg.content) {
        if (block && block.type === "text" && typeof block.text === "string" && block.text.trim().length > 0) {
            parts.push(block.text.trim());
        }
    }
    return parts.join("\n");
}

function formatMessage(msg) {
    if (!msg || typeof msg !== "object" || typeof msg.id !== "string") {
        return null;
    }
    if (msg.type === "user") {
        const text = typeof msg.text === "string" ? msg.text.trim() : "";
        if (!text) {
            return { id: msg.id, text: "", markSeen: true };
        }
        return { id: msg.id, text: "**User:** " + text, markSeen: false };
    }
    if (msg.type === "assistant") {
        if (!assistantComplete(msg)) {
            return null;
        }
        const text = assistantText(msg);
        if (!text) {
            return { id: msg.id, text: "", markSeen: true };
        }
        const agent = typeof msg.agent === "string" && msg.agent.length > 0 ? msg.agent : "Assistant";
        return { id: msg.id, text: "**" + agent + ":** " + text, markSeen: false };
    }
    return null;
}

function splitMessage(text, limit) {
    const chunks = [];
    let rest = String(text || "");
    if (rest.length === 0) {
        return chunks;
    }
    while (rest.length > limit) {
        let cut = rest.lastIndexOf("\n", limit);
        if (cut < Math.floor(limit / 2)) {
            cut = limit;
        }
        chunks.push(rest.slice(0, cut));
        rest = rest.slice(cut).replace(/^\n/, "");
    }
    if (rest.length > 0) {
        chunks.push(rest);
    }
    return chunks;
}

function create(services) {
    const Http = services.Http;
    const Secrets = services.Secrets;
    const Server = services.Server;
    const System = services.System;
    const I18n = services.I18n;
    const stores = services.stores;
    const state = services.state;

    let syncing = false;

    function tr(key) {
        return I18n.T(key);
    }

    async function tokenFor(botId) {
        const key = store.secretKey(botId);
        if (!key) {
            return null;
        }
        try {
            const token = await Secrets.GetAsync(key);
            return typeof token === "string" && token.trim().length > 0 ? token.trim() : null;
        } catch (_) {
            return null;
        }
    }

    async function addBot(rawToken) {
        const token = String(rawToken == null ? "" : rawToken).trim();
        if (token.length === 0) {
            return fail(tr("tokenRequired"));
        }
        if (!Secrets.Available()) {
            return fail(tr("keyringUnavailable"));
        }
        const me = await api.getMe(Http, token);
        if (!me.ok) {
            return fail(me.error || tr("errorUnknown"));
        }
        const user = me.json;
        const key = store.secretKey(user.id);
        if (!key) {
            return fail(tr("errorUnknown"));
        }
        let saved = false;
        try {
            saved = await Secrets.SetAsync(key, token);
        } catch (_) {
            saved = false;
        }
        if (!saved) {
            return fail(tr("keyringUnavailable"));
        }
        const bots = store.listBots(stores).filter(function (b) {
            return b.id !== user.id;
        });
        bots.push({
            id: user.id,
            username: user.username || "",
            globalName: user.globalName || "",
            avatar: user.avatar || "",
            addedAt: System.Now(),
        });
        store.saveBots(stores, bots);
        return { ok: true, bot: user };
    }

    function botInUse(botId) {
        const list = store.listExports(stores);
        for (const rec of list) {
            if (rec && rec.botId === botId) {
                return true;
            }
        }
        return false;
    }

    async function removeBot(botId) {
        const id = String(botId || "");
        if (!id || !store.isSnowflake(id)) {
            return fail(tr("errorUnknown"));
        }
        if (botInUse(id)) {
            return fail(tr("errorBotLocked"));
        }
        try {
            await Secrets.DeleteAsync(store.secretKey(id));
        } catch (_) {
            // The metadata still goes; a stale key cannot be read by any export since none uses it.
        }
        const bots = store.listBots(stores).filter(function (b) {
            return b.id !== id;
        });
        store.saveBots(stores, bots);
        return { ok: true };
    }

    async function loadGuilds(botId) {
        const token = await tokenFor(botId);
        if (!token) {
            return fail(tr("errorTokenMissing"));
        }
        const res = await api.getGuilds(Http, token);
        if (!res.ok) {
            return fail(res.error || tr("errorGuildLoad"));
        }
        return { ok: true, guilds: res.json || [] };
    }

    function buildRecord(spec, guild) {
        const sessionId = String(spec.sessionId);
        const now = System.Now();
        const used = new Set();
        const rawPrimary = String(spec.primaryLabel || "").trim();
        const primaryBase = slugify(rawPrimary || spec.title || "session-" + sessionId.slice(-8), "session");
        const primaryName = uniqueName(primaryBase, used);
        const channels = [];
        const agents = Array.isArray(spec.agents) ? spec.agents : [];
        for (const agent of agents) {
            if (channels.length >= MAX_EXTRA_CHANNELS) {
                break;
            }
            if (!agent || agent.enabled !== true) {
                continue;
            }
            const agentId = String(agent.agentId || agent.agentName || "").trim();
            if (!agentId) {
                continue;
            }
            const label = String(agent.label || agent.agentName || agentId).trim();
            const suffix = slugify(label, "agent");
            channels.push({
                role: "agent",
                key: "agent:" + agentId,
                label: label || "agent",
                agentId: agentId,
                agentName: String(agent.agentName || agentId),
                name: uniqueName(slugify(primaryName + "-" + suffix, "agent"), used),
                private: agent.private === true ? true : spec.private === true,
                channelId: "",
            });
        }
        if (spec.director && spec.director.enabled === true && channels.length < MAX_EXTRA_CHANNELS) {
            const label = String(spec.director.label || "director").trim() || "director";
            channels.push({
                role: "director",
                key: "director",
                label: label,
                name: uniqueName(slugify(primaryName + "-" + slugify(label, "director"), "director"), used),
                private: spec.director.private === true ? true : spec.private === true,
                channelId: "",
            });
        }
        if (spec.botChannel && spec.botChannel.enabled === true && channels.length < MAX_EXTRA_CHANNELS) {
            const label = String(spec.botChannel.label || "bot").trim() || "bot";
            channels.push({
                role: "bot",
                key: "bot",
                label: label,
                name: uniqueName(slugify(primaryName + "-" + slugify(label, "bot"), "bot"), used),
                private: spec.botChannel.private === true ? true : spec.private === true,
                channelId: "",
            });
        }
        return {
            version: 1,
            sessionId: sessionId,
            locked: true,
            pending: true,
            botId: String(spec.botId),
            botUsername: String(spec.botUsername || ""),
            guildId: String(spec.guildId),
            guildName: guild && typeof guild.name === "string" ? guild.name : String(spec.guildName || ""),
            primary: {
                channelId: "",
                name: primaryName,
                label: rawPrimary,
                private: spec.private === true,
            },
            channels: channels,
            createdAt: now,
            completedAt: 0,
            error: "",
        };
    }

    async function createOneChannel(token, guildId, name, isPrivate) {
        const body = { name: name, type: 0 };
        if (isPrivate) {
            // @everyone role id equals the guild id; deny VIEW_CHANNEL (1 << 10 = 1024).
            body.permission_overwrites = [{ id: String(guildId), type: 0, allow: "0", deny: "1024" }];
        }
        const res = await api.createChannel(Http, token, guildId, body);
        if (!res.ok) {
            return fail(res.error || tr("errorUnknown"));
        }
        const data = res.json;
        if (!data || data.id == null || !store.isSnowflake(data.id)) {
            return fail(tr("errorUnknown"));
        }
        return { ok: true, channelId: String(data.id), name: typeof data.name === "string" ? data.name : name };
    }

    async function fetchMessages(sessionId, cursor) {
        const base = "/api/session/" + Server.EncodeUri(String(sessionId)) + "/message";
        const path = cursor
            ? base + "?limit=50&cursor=" + Server.EncodeUri(String(cursor))
            : base + "?limit=50&order=desc";
        let res = null;
        try {
            res = await Server.RequestAsync("GET", path, null, { timeout: 15 });
        } catch (_) {
            return { ok: false, error: "server request failed" };
        }
        if (!res || !res.ok) {
            return { ok: false, error: res && res.error ? String(res.error) : "server request failed" };
        }
        let data = res.json;
        if (data == null && typeof res.text === "string" && res.text.length > 0) {
            try {
                data = JSON.parse(res.text);
            } catch (_) {
                data = null;
            }
        }
        if (!data || typeof data !== "object" || !Array.isArray(data.data)) {
            return { ok: false, error: "unexpected message response" };
        }
        const next = data.cursor && typeof data.cursor.next === "string" ? data.cursor.next : null;
        return { ok: true, messages: data.data, next: next };
    }

    async function seedCursor(record) {
        const page = await fetchMessages(record.sessionId, null);
        if (!page.ok) {
            return;
        }
        const seen = [];
        for (const msg of page.messages) {
            if (!msg || typeof msg.id !== "string" || msg.id.length === 0) {
                continue;
            }
            if (msg.type === "assistant" && !assistantComplete(msg)) {
                continue;
            }
            if (!seen.includes(msg.id)) {
                seen.push(msg.id);
            }
        }
        store.trimSeen(seen);
        store.saveCursor(stores, record.sessionId, { seen: seen, partial: null });
    }

    async function finishExport(record) {
        const token = await tokenFor(record.botId);
        if (!token) {
            record.error = tr("errorTokenMissing");
            store.saveExport(stores, record.sessionId, record);
            return { ok: false, error: record.error, record: record };
        }
        const guildId = record.guildId;
        if (!record.primary.channelId) {
            const created = await createOneChannel(token, guildId, record.primary.name, record.primary.private === true);
            if (!created.ok) {
                record.error = created.error;
                store.saveExport(stores, record.sessionId, record);
                return { ok: false, error: created.error, record: record };
            }
            record.primary.channelId = created.channelId;
            record.primary.name = created.name;
            record.error = "";
            store.saveExport(stores, record.sessionId, record);
        }
        for (let i = 0; i < record.channels.length; i++) {
            const channel = record.channels[i];
            if (channel.channelId) {
                continue;
            }
            const created = await createOneChannel(token, guildId, channel.name, channel.private === true);
            if (!created.ok) {
                record.error = created.error;
                store.saveExport(stores, record.sessionId, record);
                return { ok: false, error: created.error, record: record };
            }
            channel.channelId = created.channelId;
            channel.name = created.name;
            record.error = "";
            store.saveExport(stores, record.sessionId, record);
        }
        record.pending = false;
        record.completedAt = System.Now();
        record.error = "";
        store.saveExport(stores, record.sessionId, record);
        await seedCursor(record);
        return { ok: true, record: record };
    }

    async function exportSession(spec) {
        if (!spec || typeof spec.sessionId !== "string" || spec.sessionId.length === 0) {
            return fail(tr("noSession"));
        }
        const sessionId = String(spec.sessionId);
        const existing = store.getExport(stores, sessionId);
        if (existing) {
            return fail(tr("errorLocked"));
        }
        if (!spec.botId) {
            return fail(tr("errorNoBot"));
        }
        if (!spec.guildId || !store.isSnowflake(spec.guildId)) {
            return fail(tr("errorNoGuild"));
        }
        const bot = store.listBots(stores).find(function (b) {
            return b.id === String(spec.botId);
        });
        if (!bot) {
            return fail(tr("errorNoBot"));
        }
        const token = await tokenFor(bot.id);
        if (!token) {
            return fail(tr("errorTokenMissing"));
        }
        const guildsRes = await api.getGuilds(Http, token);
        if (!guildsRes.ok) {
            return fail(guildsRes.error || tr("errorGuildLoad"));
        }
        const guild = (guildsRes.json || []).find(function (g) {
            return g.id === String(spec.guildId);
        });
        if (!guild) {
            return fail(tr("errorGuildMismatch"));
        }
        if (!guildAllows(guild, PERM_MANAGE_CHANNELS)) {
            return fail(tr("errorNoChannelPerm"));
        }
        const wantsPrivate = spec.private === true || (spec.director && spec.director.enabled === true && spec.director.private === true) || (spec.botChannel && spec.botChannel.enabled === true && spec.botChannel.private === true);
        let wantsAgentPrivate = false;
        if (Array.isArray(spec.agents)) {
            for (const a of spec.agents) {
                if (a && a.enabled === true && a.private === true) {
                    wantsAgentPrivate = true;
                }
            }
        }
        if ((wantsPrivate || wantsAgentPrivate) && !guildAllows(guild, PERM_MANAGE_ROLES)) {
            return fail(tr("errorNoRolePerm"));
        }
        const normalizedSpec = Object.assign({}, spec, {
            sessionId: sessionId,
            botId: bot.id,
            botUsername: bot.username || "",
            guildId: guild.id,
        });
        const record = buildRecord(normalizedSpec, guild);
        store.saveExport(stores, sessionId, record);
        return finishExport(record);
    }

    async function retryExport(sessionId) {
        const record = store.getExport(stores, sessionId);
        if (!record) {
            return fail(tr("errorNoBot"));
        }
        if (!record.pending) {
            return fail(tr("errorLocked"));
        }
        return finishExport(record);
    }

    // Locked exports refuse every mapping change. Kept as explicit guards so no caller can
    // unlink, delete, or mutate a channel mapping once an export exists.
    function refuseLockedChange() {
        return fail(tr("errorLocked"));
    }

    async function mirrorOne(record) {
        if (!record || !record.locked || record.pending || !record.primary || !record.primary.channelId) {
            return { ok: true };
        }
        const sessionId = record.sessionId;
        let cursor = store.getCursor(stores, sessionId);
        if (!cursor) {
            await seedCursor(record);
            return { ok: true, seeded: true };
        }
        cursor = store.normalizeCursor(cursor);
        const seenSet = new Set(cursor.seen);
        const first = await fetchMessages(sessionId, null);
        if (!first.ok) {
            return fail(first.error);
        }
        const collected = first.messages.slice();
        let next = first.next;
        let pages = 1;
        let allUnseen = collected.length >= 20 && collected.every(function (m) { return m && typeof m.id === "string" && !seenSet.has(m.id); });
        while (allUnseen && next && pages < MAX_POLL_PAGES) {
            const more = await fetchMessages(sessionId, next);
            if (!more.ok) {
                break;
            }
            pages += 1;
            for (const m of more.messages) {
                collected.push(m);
            }
            next = more.next;
            allUnseen = more.messages.length >= 20 && more.messages.every(function (m) { return m && typeof m.id === "string" && !seenSet.has(m.id); });
        }
        const fresh = collected.filter(function (m) {
            return m && typeof m.id === "string" && !seenSet.has(m.id);
        });
        fresh.sort(function (a, b) {
            const diff = messageTime(a) - messageTime(b);
            if (diff !== 0) {
                return diff;
            }
            return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
        });
        const token = await tokenFor(record.botId);
        if (!token) {
            return fail(tr("errorTokenMissing"));
        }
        let posted = 0;
        for (const msg of fresh) {
            if (posted >= MAX_MIRROR_MESSAGES) {
                break;
            }
            const item = formatMessage(msg);
            if (!item) {
                continue;
            }
            if (item.markSeen) {
                cursor.seen.push(item.id);
                store.trimSeen(cursor.seen);
                cursor.partial = null;
                store.saveCursor(stores, sessionId, cursor);
                continue;
            }
            const chunks = splitMessage(item.text, MESSAGE_CHUNK_CHARS);
            let start = 0;
            if (cursor.partial && cursor.partial.id === item.id) {
                start = Math.min(cursor.partial.next, chunks.length);
            }
            let failed = null;
            for (let i = start; i < chunks.length; i++) {
                const res = await api.postMessage(Http, token, record.primary.channelId, chunks[i]);
                if (!res.ok) {
                    failed = res.error || tr("errorUnknown");
                    cursor.partial = { id: item.id, next: i };
                    store.saveCursor(stores, sessionId, cursor);
                    break;
                }
                if (i + 1 < chunks.length) {
                    cursor.partial = { id: item.id, next: i + 1 };
                    store.saveCursor(stores, sessionId, cursor);
                }
            }
            if (failed) {
                refreshChanged();
                return fail(failed);
            }
            cursor.partial = null;
            cursor.seen.push(item.id);
            store.trimSeen(cursor.seen);
            store.saveCursor(stores, sessionId, cursor);
            seenSet.add(item.id);
            posted += 1;
        }
        return { ok: true };
    }

    function refreshChanged() {
        if (state && typeof state.onChange === "function") {
            state.onChange();
        }
    }

    async function syncAll() {
        if (syncing) {
            return { ok: true };
        }
        syncing = true;
        let lastError = "";
        let postedAny = false;
        try {
            const list = store.listExports(stores);
            for (const record of list) {
                if (!record || !record.locked || record.pending) {
                    continue;
                }
                const res = await mirrorOne(record);
                if (res && res.ok === false) {
                    lastError = res.error || "";
                } else if (res && res.ok) {
                    postedAny = true;
                }
            }
        } finally {
            syncing = false;
        }
        if (state) {
            if (state.mirrorError !== lastError) {
                state.mirrorError = lastError;
                refreshChanged();
            } else if (postedAny) {
                refreshChanged();
            }
        }
        return { ok: lastError.length === 0, error: lastError };
    }

    return {
        addBot,
        removeBot,
        botInUse,
        loadGuilds,
        exportSession,
        retryExport,
        syncAll,
        refuseLockedChange,
        splitMessage,
    };
}

module.exports = {
    create,
    hasPermission,
    guildAllows,
    slugify,
    splitMessage,
    formatMessage,
};
