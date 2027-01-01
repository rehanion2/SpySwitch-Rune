// Discord: export OpenCode sessions to locked Discord server channels and mirror new session
// messages to each export's primary channel. Bots, tokens and export records live here; panels
// and settings render from the modules beside this file.

const plugin = require("@opencode/plugin");
const store = require("./store.js");

let _bridge = null;
function getBridge() {
    return _bridge || (_bridge = require("./bridge.js"));
}

let _panel = null;
function getPanel() {
    return _panel || (_panel = require("./panel.js"));
}

let _settings = null;
function getSettings() {
    return _settings || (_settings = require("./settings.js"));
}

const MIRROR_POLL_MS = 3000;

module.exports = plugin.defineWindow((ctx) => {
    const Dialog = ctx.GetService("Dialog");
    const Http = ctx.GetService("Http");
    const I18n = ctx.GetService("I18n");
    const Layout = ctx.GetService("Layout");
    const Secrets = ctx.GetService("Secrets");
    const Server = ctx.GetService("Server");
    const Sessions = ctx.GetService("Sessions");
    const Store = ctx.GetService("Store");
    const System = ctx.GetService("System");
    const Theme = ctx.GetService("Theme");
    const Toast = ctx.GetService("Toast");

    // Editors are allocated in fixed setup order so handles stay stable across hot reloads.
    const primaryEditor = ctx.CreateEditor("");
    const directorEditor = ctx.CreateEditor("");
    const botEditor = ctx.CreateEditor("");
    const tokenEditor = ctx.CreateEditor("");

    const changed = ctx.CreateSignal();
    const stores = store.createStores(Store);

    const ui = {
        botId: "",
        guildId: "",
        guildsFor: "",
        guilds: [],
        guildsLoading: false,
        privacy: "",
        agents: {},
        directorOn: false,
        botOn: false,
        busyAction: "",
        error: "",
        mirrorError: "",
    };

    function fire() {
        changed.Fire();
    }

    let stopped = false;
    let timer = null;

    function resetForm() {
        primaryEditor.SetText("");
        directorEditor.SetText("");
        botEditor.SetText("");
        ui.botId = "";
        ui.guildId = "";
        ui.guildsFor = "";
        ui.guilds = [];
        ui.guildsLoading = false;
        ui.privacy = "";
        ui.agents = {};
        ui.directorOn = false;
        ui.botOn = false;
        ui.error = "";
    }

    function requestGuilds(botId) {
        if (!botId) {
            return;
        }
        ui.guildsLoading = true;
        ui.guildsFor = botId;
        ui.guilds = [];
        fire();
        const requested = botId;
        task.spawn(async () => {
            const res = await getBridge().loadGuilds(requested);
            ui.guildsLoading = false;
            if (ui.botId === requested) {
                if (res.ok) {
                    ui.guilds = res.guilds || [];
                    ui.guildsFor = requested;
                } else {
                    ui.guilds = [];
                    ui.error = res.error || I18n.T("errorGuildLoad");
                }
            }
            fire();
        });
    }

    const env = {
        I18n,
        Layout,
        Sessions,
        System,
        Theme,
        stores,
        ui,
        primaryEditor,
        directorEditor,
        botEditor,
        tokenEditor,
        changed,
        fire,
        listBots() {
            return store.listBots(stores);
        },
        listExports() {
            return store.listExports(stores);
        },
        getExport(sessionId) {
            return store.getExport(stores, sessionId);
        },
        getPrefs() {
            return store.getPrefs(stores);
        },
        botInUse(botId) {
            return getBridge().botInUse(botId);
        },
        routedSessionId() {
            try {
                const routed = Sessions.Routed();
                return routed && routed.id ? String(routed.id) : "";
            } catch (_) {
                return "";
            }
        },
        sessionTitle(sessionId) {
            try {
                const session = Sessions.Get(sessionId);
                return session && session.title ? String(session.title) : "";
            } catch (_) {
                return "";
            }
        },
        selectBot(value) {
            const next = String(value || "");
            ui.botId = next;
            ui.guildId = "";
            ui.guildsFor = "";
            ui.guilds = [];
            ui.guildsLoading = false;
            ui.error = "";
            fire();
            if (next) {
                requestGuilds(next);
            }
        },
        setGuild(value) {
            ui.guildId = String(value || "");
            ui.error = "";
            fire();
        },
        setPrivacy(value) {
            ui.privacy = value === "private" ? "private" : "public";
            fire();
        },
        toggleAgent(agent, on) {
            const key = String(agent || "");
            if (!key) {
                return;
            }
            const next = {};
            for (const k of Object.keys(ui.agents)) {
                next[k] = ui.agents[k];
            }
            next[key] = on === true;
            ui.agents = next;
            fire();
        },
        toggleExtra(field, on) {
            if (field === "directorOn") {
                ui.directorOn = on === true;
            } else if (field === "botOn") {
                ui.botOn = on === true;
            }
            fire();
        },
        setDefaultPrivate(value) {
            store.savePrefs(stores, { defaultPrivate: value === true });
            fire();
        },
        startExport(sessionId, session) {
            if (!sessionId || ui.busyAction !== "") {
                return;
            }
            task.spawn(async () => {
                const confirmed = await Dialog.ConfirmAsync({
                    title: I18n.T("confirmTitle"),
                    body: I18n.T("confirmBody"),
                    confirmLabel: I18n.T("confirmButton"),
                    cancelLabel: I18n.T("cancelButton"),
                    destructive: true,
                });
                if (!confirmed) {
                    return;
                }
                const prefs = store.getPrefs(stores);
                const privacy = ui.privacy === "private" || (ui.privacy === "" && prefs.defaultPrivate === true);
                const agents = [];
                for (const name of Object.keys(ui.agents)) {
                    if (ui.agents[name] === true) {
                        agents.push({ agentId: name, agentName: name, label: name, enabled: true, private: privacy });
                    }
                }
                const spec = {
                    sessionId: sessionId,
                    title: session && session.title ? String(session.title) : "",
                    botId: ui.botId,
                    guildId: ui.guildId,
                    primaryLabel: primaryEditor.Text(),
                    private: privacy,
                    agents: agents,
                    director: {
                        enabled: ui.directorOn === true,
                        label: directorEditor.Text().trim(),
                        private: privacy,
                    },
                    botChannel: {
                        enabled: ui.botOn === true,
                        label: botEditor.Text().trim(),
                        private: privacy,
                    },
                };
                ui.busyAction = "export";
                ui.error = "";
                fire();
                const res = await getBridge().exportSession(spec);
                ui.busyAction = "";
                if (!res.ok) {
                    ui.error = res.error || I18n.T("exportFailed");
                    Toast.Error(I18n.T("exportFailed"), ui.error);
                } else {
                    Toast.Success(I18n.T("exportSuccess"));
                    resetForm();
                }
                fire();
            });
        },
        retryExport(sessionId) {
            if (!sessionId || ui.busyAction !== "") {
                return;
            }
            task.spawn(async () => {
                ui.busyAction = "retry";
                ui.error = "";
                fire();
                const res = await getBridge().retryExport(sessionId);
                ui.busyAction = "";
                if (!res.ok) {
                    ui.error = res.error || I18n.T("exportFailed");
                    Toast.Error(I18n.T("exportFailed"), res.error || ui.error);
                } else {
                    Toast.Success(I18n.T("exportSuccess"));
                }
                fire();
            });
        },
        addBot() {
            if (ui.busyAction !== "") {
                return;
            }
            const token = tokenEditor.Text();
            if (token.trim().length === 0) {
                ui.error = I18n.T("tokenRequired");
                fire();
                return;
            }
            ui.busyAction = "addBot";
            ui.error = "";
            fire();
            task.spawn(async () => {
                const res = await getBridge().addBot(token);
                ui.busyAction = "";
                if (!res.ok) {
                    ui.error = res.error || I18n.T("botAddFailed");
                    Toast.Error(I18n.T("botAddFailed"), ui.error);
                } else {
                    tokenEditor.SetText("");
                    const name = res.bot && res.bot.username ? "@" + res.bot.username : "";
                    Toast.Success(I18n.T("botAdded"), name);
                }
                fire();
            });
        },
        removeBot(botId) {
            if (ui.busyAction !== "") {
                return;
            }
            task.spawn(async () => {
                const confirmed = await Dialog.ConfirmAsync({
                    title: I18n.T("removeBotTitle"),
                    body: I18n.T("removeBotBody"),
                    confirmLabel: I18n.T("removeBot"),
                    cancelLabel: I18n.T("cancelButton"),
                    destructive: true,
                });
                if (!confirmed) {
                    return;
                }
                ui.busyAction = "removeBot";
                ui.error = "";
                fire();
                const res = await getBridge().removeBot(botId);
                ui.busyAction = "";
                if (!res.ok) {
                    ui.error = res.error || I18n.T("errorUnknown");
                    Toast.Error(I18n.T("errorUnknown"), ui.error);
                }
                fire();
            });
        },
    };

    const bridge = getBridge().create({
        Http,
        Secrets,
        Server,
        System,
        I18n,
        stores,
        state: {
            mirrorError: "",
            onChange: fire,
        },
    });
    Sessions.Changed.Connect(() => fire());
    Server.OnEvent("session.", { server: "*" }).Connect(() => fire());
    Server.Connected.Connect(() => fire());

    primaryEditor.Changed.Connect(() => fire());
    directorEditor.Changed.Connect(() => fire());
    botEditor.Changed.Connect(() => fire());
    tokenEditor.Changed.Connect(() => fire());
    tokenEditor.Submitted.Connect(() => env.addBot());

    stores.bots.Changed.Connect(() => fire());
    stores.exports.Changed.Connect(() => fire());
    stores.cursors.Changed.Connect(() => fire());
    stores.prefs.Changed.Connect(() => fire());

    ctx.AddPanel({
        id: "discord",
        title: I18n.T("title"),
        description: I18n.T("description"),
        icon: "discord",
        width: 320,
        render(view, props) {
            return getPanel().render(env, view, props);
        },
        label(view, props) {
            return getPanel().label(env, view, props);
        },
    });

    ctx.AddSettingsPage({
        id: "discord",
        title: I18n.T("title"),
        description: I18n.T("settingsDescription"),
        icon: "discord",
        entries: [
            { id: "discord", title: I18n.T("title"), keywords: "discord bot token connect" },
            { id: "discord-bots", title: I18n.T("botSection"), keywords: "discord bot token keyring" },
            { id: "discord-exports", title: I18n.T("exportsSection"), keywords: "discord export channel locked mirror" },
        ],
        render(view) {
            return getSettings().render(env, view);
        },
    });

    ctx.AddCommand({
        id: "open",
        title: I18n.T("commandTitle"),
        group: I18n.T("commandGroup"),
        slash: { name: "discord" },
        run: () => {
            const sid = env.routedSessionId();
            if (sid) {
                Layout.OpenPanel("discord", { sessionId: sid });
            } else {
                Layout.OpenSettings("discord");
            }
        },
    });

    async function mirrorLoop() {
        if (stopped) {
            return;
        }
        try {
            await bridge.syncAll();
        } catch (_) {
            // Keep the poll alive; the next tick retries.
        }
        if (!stopped) {
            timer = setTimeout(mirrorLoop, MIRROR_POLL_MS);
        }
    }

    ctx.Disposing.Connect(() => {
        stopped = true;
        if (timer != null) {
            clearTimeout(timer);
            timer = null;
        }
    });

    // The loop stays warm at an idle cadence so a fresh export starts mirroring immediately.
    timer = setTimeout(mirrorLoop, MIRROR_POLL_MS);
});
