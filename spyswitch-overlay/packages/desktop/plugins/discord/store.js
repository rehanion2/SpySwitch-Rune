// Discord plugin stores and secret helpers. Every persisted value is plain data; bot tokens live
// only in the OS keyring under `bot.<botId>` in this plugin's namespace.

const SECRET_PREFIX = "bot.";
const MAX_SEEN_IDS = 600;

function isObject(value) {
    return value != null && typeof value === "object" && !Array.isArray(value);
}

function isSnowflake(value) {
    const s = String(value == null ? "" : value);
    return s.length >= 5 && s.length <= 25 && /^[0-9]+$/.test(s);
}

function secretKey(botId) {
    const clean = String(botId == null ? "" : botId).replace(/[^A-Za-z0-9_-]/g, "");
    if (clean.length === 0 || clean.length > 110) {
        return "";
    }
    return SECRET_PREFIX + clean;
}

function copyMap(value) {
    const out = {};
    if (!isObject(value)) {
        return out;
    }
    for (const key of Object.keys(value)) {
        out[key] = value[key];
    }
    return out;
}

function createStores(Store) {
    return {
        bots: Store.Value("bots", []),
        exports: Store.Value("exports", {}),
        cursors: Store.Value("cursors", {}),
        prefs: Store.Value("prefs", { defaultPrivate: false }),
    };
}

function listBots(stores) {
    const raw = stores.bots.Get();
    if (!Array.isArray(raw)) {
        return [];
    }
    const bots = [];
    const seen = new Set();
    for (const item of raw) {
        if (!isObject(item) || !isSnowflake(item.id) || seen.has(String(item.id))) {
            continue;
        }
        seen.add(String(item.id));
        bots.push({
            id: String(item.id),
            username: typeof item.username === "string" ? item.username : "",
            globalName: typeof item.globalName === "string" ? item.globalName : "",
            avatar: typeof item.avatar === "string" ? item.avatar : "",
            addedAt: Number(item.addedAt) || 0,
        });
    }
    return bots;
}

function saveBots(stores, bots) {
    const sorted = bots.slice().sort(function (a, b) {
        if (a.addedAt !== b.addedAt) {
            return a.addedAt - b.addedAt;
        }
        const an = String(a.username || "").toLowerCase();
        const bn = String(b.username || "").toLowerCase();
        return an < bn ? -1 : an > bn ? 1 : 0;
    });
    stores.bots.Set(sorted);
}

function getExport(stores, sessionId) {
    if (!sessionId) {
        return null;
    }
    const all = stores.exports.Get();
    if (!isObject(all)) {
        return null;
    }
    const rec = all[String(sessionId)];
    return isObject(rec) ? rec : null;
}

function saveExport(stores, sessionId, record) {
    const all = copyMap(stores.exports.Get());
    if (record == null) {
        delete all[String(sessionId)];
    } else {
        all[String(sessionId)] = record;
    }
    stores.exports.Set(all);
}

function listExports(stores) {
    const all = stores.exports.Get();
    if (!isObject(all)) {
        return [];
    }
    const out = [];
    for (const key of Object.keys(all)) {
        const rec = all[key];
        if (isObject(rec) && typeof rec.sessionId === "string" && rec.sessionId.length > 0) {
            out.push(rec);
        }
    }
    out.sort(function (a, b) {
        return (Number(b.exportedAt) || Number(b.createdAt) || 0) - (Number(a.exportedAt) || Number(a.createdAt) || 0);
    });
    return out;
}

function getCursor(stores, sessionId) {
    const all = stores.cursors.Get();
    if (!isObject(all)) {
        return null;
    }
    const entry = all[String(sessionId)];
    return isObject(entry) ? entry : null;
}

function saveCursor(stores, sessionId, entry) {
    const all = copyMap(stores.cursors.Get());
    all[String(sessionId)] = entry;
    stores.cursors.Set(all);
}

function normalizeCursor(entry) {
    if (!isObject(entry)) {
        return { seen: [], partial: null };
    }
    const seen = [];
    if (Array.isArray(entry.seen)) {
        for (const id of entry.seen) {
            if (typeof id === "string" && id.length > 0) {
                seen.push(id);
            }
        }
    }
    if (seen.length > MAX_SEEN_IDS) {
        seen.splice(0, seen.length - MAX_SEEN_IDS);
    }
    let partial = null;
    if (isObject(entry.partial) && typeof entry.partial.id === "string" && entry.partial.id.length > 0) {
        partial = { id: entry.partial.id, next: Math.max(0, Math.floor(Number(entry.partial.next) || 0)) };
    }
    return { seen, partial };
}

function trimSeen(seen) {
    if (seen.length > MAX_SEEN_IDS) {
        seen.splice(0, seen.length - MAX_SEEN_IDS);
    }
    return seen;
}

function getPrefs(stores) {
    const raw = stores.prefs.Get();
    return { defaultPrivate: isObject(raw) && raw.defaultPrivate === true };
}

function savePrefs(stores, prefs) {
    stores.prefs.Set({ defaultPrivate: prefs.defaultPrivate === true });
}

module.exports = {
    MAX_SEEN_IDS,
    isObject,
    isSnowflake,
    secretKey,
    createStores,
    listBots,
    saveBots,
    getExport,
    saveExport,
    listExports,
    getCursor,
    saveCursor,
    normalizeCursor,
    trimSeen,
    getPrefs,
    savePrefs,
};
