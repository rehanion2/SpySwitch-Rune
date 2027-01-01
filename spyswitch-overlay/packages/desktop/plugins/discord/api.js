// Discord REST helpers over Http.FetchAsync. Tokens only ever travel in the Authorization header;
// errors passed back to the UI are redacted so a token can never reach a toast, store, or log.

const API_BASE = "https://discord.com/api/v10";
const REQUEST_TIMEOUT_S = 20;
const MAX_RETRY_AFTER_S = 10;
const MAX_ERROR_LENGTH = 240;
const MAX_GUILDS = 200;

function safeJson(text) {
    if (typeof text !== "string" || text.length === 0) {
        return null;
    }
    try {
        return JSON.parse(text);
    } catch (_) {
        return null;
    }
}

function redact(value, token) {
    let text = String(value == null ? "" : value);
    if (token) {
        const secret = String(token);
        if (secret.length > 0) {
            text = text.split(secret).join("[redacted]");
        }
    }
    if (text.length > MAX_ERROR_LENGTH) {
        text = text.slice(0, MAX_ERROR_LENGTH) + "...";
    }
    return text;
}

function statusError(status, data, token) {
    if (status === 401) {
        return "Invalid bot token (401)";
    }
    if (status === 403) {
        const extra = data && typeof data.message === "string" ? " " + redact(data.message, token) : "";
        return "Missing permission (403)" + extra;
    }
    if (status === 404) {
        return "Discord resource not found (404)";
    }
    if (data && typeof data.message === "string" && data.message.length > 0) {
        return redact(data.message, token);
    }
    if (status === 0) {
        return "Could not reach Discord";
    }
    return "Discord request failed (" + String(status) + ")";
}

async function request(Http, method, path, token, body, retriesLeft) {
    const headers = {
        Authorization: "Bot " + String(token || ""),
        Accept: "application/json",
    };
    const req = {
        url: API_BASE + path,
        method,
        headers,
        timeout: REQUEST_TIMEOUT_S,
    };
    if (body !== undefined && body !== null) {
        headers["Content-Type"] = "application/json";
        req.json = body;
    }
    let res = null;
    try {
        res = await Http.FetchAsync(req);
    } catch (_) {
        return { ok: false, status: 0, error: "Could not reach Discord" };
    }
    if (!res || typeof res !== "object") {
        return { ok: false, status: 0, error: "Could not reach Discord" };
    }
    const data = res.json != null ? res.json : safeJson(res.text);
    if (res.status === 429 && retriesLeft > 0) {
        let wait = 1;
        if (data && typeof data.retry_after === "number" && isFinite(data.retry_after)) {
            wait = data.retry_after;
        } else if (res.headers && res.headers["retry-after"]) {
            const headerWait = Number(res.headers["retry-after"]);
            if (isFinite(headerWait)) {
                wait = headerWait;
            }
        }
        if (wait < 0.2) {
            wait = 0.2;
        }
        if (wait > MAX_RETRY_AFTER_S) {
            wait = MAX_RETRY_AFTER_S;
        }
        await task.wait(wait);
        return request(Http, method, path, token, body, retriesLeft - 1);
    }
    if (res.ok) {
        return { ok: true, status: res.status, json: data == null ? null : data };
    }
    return { ok: false, status: res.status, error: statusError(res.status, data, token) };
}

async function getMe(Http, token) {
    const res = await request(Http, "GET", "/users/@me", token, null, 1);
    if (!res.ok) {
        return res;
    }
    const user = res.json && typeof res.json === "object" ? res.json : null;
    if (!user || user.id == null || user.bot !== true) {
        return { ok: false, status: res.status || 0, error: "That token is not a Discord bot token" };
    }
    return {
        ok: true,
        status: res.status,
        json: {
            id: String(user.id),
            username: typeof user.username === "string" ? user.username : "",
            globalName: typeof user.global_name === "string" ? user.global_name : "",
            avatar: typeof user.avatar === "string" ? user.avatar : "",
        },
    };
}

async function getGuilds(Http, token) {
    const res = await request(Http, "GET", "/users/@me/guilds?limit=" + String(MAX_GUILDS), token, null, 1);
    if (!res.ok) {
        return res;
    }
    if (!Array.isArray(res.json)) {
        return { ok: false, status: res.status || 0, error: "Discord returned an unexpected response" };
    }
    const guilds = [];
    for (const raw of res.json) {
        if (!raw || typeof raw !== "object" || raw.id == null || guilds.length >= MAX_GUILDS) {
            continue;
        }
        guilds.push({
            id: String(raw.id),
            name: typeof raw.name === "string" && raw.name.length > 0 ? raw.name : "Server",
            owner: raw.owner === true,
            permissions: raw.permissions != null ? String(raw.permissions) : "0",
        });
    }
    return { ok: true, status: res.status, json: guilds };
}

async function createChannel(Http, token, guildId, body) {
    return request(Http, "POST", "/guilds/" + encodeURIComponent(String(guildId)) + "/channels", token, body, 1);
}

async function postMessage(Http, token, channelId, content) {
    return request(
        Http,
        "POST",
        "/channels/" + encodeURIComponent(String(channelId)) + "/messages",
        token,
        { content, allowed_mentions: { parse: [] } },
        1
    );
}

module.exports = {
    getMe,
    getGuilds,
    createChannel,
    postMessage,
};
