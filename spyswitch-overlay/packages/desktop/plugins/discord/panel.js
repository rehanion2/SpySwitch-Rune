// Discord session panel: export an unlocked session to a Discord server, or show the locked
// channel mapping once exported. Destructive/unlink controls do not exist: after export the
// mapping is permanent and the UI only shows its channels.

const ui = require("@opencode/ui");

const panel = {};

const MAX_AGENT_OPTIONS = 12;

function sectionTitle(env, key, textKey) {
    return ui.text(env.I18n.T(textKey), {
        size: 12,
        weight: "medium",
        lineHeight: 16,
        tracking: 0.03,
        color: "text-muted",
        key: key,
    });
}

function card(key, children, extra) {
    const props = {
        key: key,
        w: "full",
        gap: 8,
        pad: 12,
        fill: "surface-1",
        border: "border-weak",
        borderWidth: 1,
        radius: 8,
    };
    if (extra) {
        for (const k of Object.keys(extra)) {
            props[k] = extra[k];
        }
    }
    return ui.col(props, children);
}

function privacyBadge(env, isPrivate) {
    return ui.badge({
        key: isPrivate ? "discord-privacy-private" : "discord-privacy-public",
        text: env.I18n.T(isPrivate ? "privateBadge" : "publicBadge"),
        variant: isPrivate ? "warning" : "subtle",
    });
}

function sessionAgents(env, sessionId) {
    if (!sessionId) {
        return [];
    }
    let sessions = [];
    try {
        sessions = env.Sessions.List({ server: "*" });
    } catch (_) {
        sessions = [];
    }
    const out = [];
    const seen = new Set();
    for (const s of sessions) {
        if (!s || s.parentId !== sessionId) {
            continue;
        }
        const agent = typeof s.agent === "string" ? s.agent.trim() : "";
        if (!agent || seen.has(agent)) {
            continue;
        }
        seen.add(agent);
        out.push(agent);
        if (out.length >= MAX_AGENT_OPTIONS) {
            break;
        }
    }
    out.sort();
    return out;
}

function channelRow(env, key, roleKey, label, channel) {
    const name = channel.channelId ? "#" + String(channel.name || "") : String(channel.name || "");
    const children = [
        ui.text(env.I18n.T(roleKey), {
            size: 11,
            weight: "medium",
            lineHeight: 16,
            color: "text-faint",
        }),
        ui.row({ w: "full", align: "center", gap: 6 }, [
            ui.text(name, {
                size: 13,
                weight: "regular",
                lineHeight: 18,
                color: "text-chrome",
                mono: true,
                truncate: true,
                grow: 1,
                minW: 0,
            }),
            privacyBadge(env, channel.private === true),
        ]),
    ];
    if (label && label !== channel.name) {
        children.push(
            ui.text(label, {
                size: 11,
                weight: "regular",
                lineHeight: 15,
                color: "text-faint",
                truncate: true,
                w: "full",
                minW: 0,
            })
        );
    }
    return ui.col({ key: key, w: "full", gap: 2 }, children);
}

function lockedView(env, record, sessionId) {
    const rows = [];
    rows.push(
        ui.row({ w: "full", align: "center", gap: 6 }, [
            ui.icon("lock", { size: 14, color: "text-muted" }),
            ui.text(env.I18n.T("lockedPermanently"), {
                size: 13,
                weight: "medium",
                lineHeight: 18,
                color: "text-chrome",
                grow: 1,
                minW: 0,
            }),
            ui.badge({
                key: "discord-locked-badge",
                text: env.I18n.T("lockedBadge"),
                variant: "accent",
            }),
        ])
    );
    rows.push(
        ui.text(env.I18n.T("lockedNote"), {
            size: 12,
            weight: "regular",
            lineHeight: 18,
            color: "text-muted",
            wrap: true,
            w: "full",
        })
    );
    if (record.guildName || record.guildId) {
        rows.push(
            ui.row({ w: "full", align: "center", justify: "between", gap: 8 }, [
                ui.text(env.I18n.T("guildLabel"), {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "text-faint",
                }),
                ui.text(String(record.guildName || record.guildId), {
                    size: 12,
                    weight: "medium",
                    lineHeight: 16,
                    color: "text-muted",
                    truncate: true,
                    grow: 1,
                    minW: 0,
                    textAlign: "end",
                }),
            ])
        );
    }
    if (record.pending === true) {
        rows.push(
            ui.col(
                {
                    key: "discord-pending",
                    w: "full",
                    gap: 4,
                    pad: 8,
                    fill: "surface-2",
                    border: "border-weak",
                    borderWidth: 1,
                    radius: 6,
                },
                [
                    ui.text(env.I18n.T("pendingTitle"), {
                        size: 12,
                        weight: "medium",
                        lineHeight: 16,
                        color: "text-chrome",
                    }),
                    ui.text(env.I18n.T("pendingNote"), {
                        size: 11,
                        weight: "regular",
                        lineHeight: 16,
                        color: "text-muted",
                        wrap: true,
                        w: "full",
                    }),
                ]
            )
        );
        if (record.error) {
            rows.push(
                ui.text(String(record.error), {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "status-danger",
                    wrap: true,
                    w: "full",
                })
            );
        }
        rows.push(
            ui.button({
                key: "discord-retry-export",
                text: env.I18n.T(env.ui.busyAction === "retry" ? "exporting" : "retryButton"),
                icon: "refresh",
                variant: "primary",
                size: "normal",
                disabled: env.ui.busyAction !== "",
                loading: env.ui.busyAction === "retry",
                onPress: () => {
                    env.retryExport(sessionId);
                },
            })
        );
    }
    rows.push(
        ui.button({
            key: "discord-locked-disabled",
            text: env.I18n.T("lockedPermanently"),
            icon: "lock",
            variant: "neutral",
            size: "small",
            disabled: true,
        })
    );
    const list = [];
    list.push(
        card(
            "discord-primary-card",
            [
                sectionTitle(env, "discord-primary-title", "primaryChannel"),
                channelRow(env, "discord-primary-row", "primaryChannel", record.primary ? record.primary.label : "", record.primary || {}),
            ],
            {}
        )
    );
    const channels = Array.isArray(record.channels) ? record.channels : [];
    if (channels.length > 0) {
        const channelNodes = [];
        for (let i = 0; i < channels.length; i++) {
            const ch = channels[i];
            const roleKey = ch.role === "agent" ? "agentChannels" : ch.role === "director" ? "directorChannel" : "botChannel";
            const label = ch.role === "agent" && ch.agentName ? ch.agentName + " / " + ch.label : ch.label || "";
            channelNodes.push(channelRow(env, "discord-extra-" + String(ch.key || i), roleKey, label, ch));
        }
        list.push(
            card(
                "discord-extra-card",
                [sectionTitle(env, "discord-extra-title", "channelsTitle"), ui.col({ key: "discord-extra-list", w: "full", gap: 6 }, channelNodes)],
                {}
            )
        );
    }
    const mirrorNodes = [
        ui.row({ w: "full", align: "center", gap: 6 }, [
            ui.icon("discord", { size: 14, color: "text-muted" }),
            ui.text(env.I18n.T("mirroringNote"), {
                size: 11,
                weight: "regular",
                lineHeight: 16,
                color: "text-muted",
                grow: 1,
                minW: 0,
                wrap: true,
            }),
        ]),
    ];
    if (env.ui.mirrorError) {
        mirrorNodes.push(
            ui.text(String(env.ui.mirrorError), {
                size: 11,
                weight: "regular",
                lineHeight: 15,
                color: "status-danger",
                wrap: true,
                w: "full",
            })
        );
    }
    list.push(card("discord-mirror-card", mirrorNodes, {}));
    const blocks = [card("discord-lock-card", rows, {})];
    for (const node of list) {
        blocks.push(node);
    }
    return ui.col({ key: "discord-locked", w: "full", gap: 10 }, blocks);
}

function exportForm(env, view, sessionId, session, bots, record) {
    const t = (k) => env.I18n.T(k);
    const children = [];
    if (bots.length === 0) {
        children.push(
            card("discord-no-bots", [
                ui.text(t("connectEmpty"), {
                    size: 12,
                    weight: "regular",
                    lineHeight: 18,
                    color: "text-muted",
                    wrap: true,
                    w: "full",
                }),
                ui.button({
                    key: "discord-open-settings",
                    text: t("openSettings"),
                    icon: "discord",
                    variant: "neutral",
                    size: "small",
                    onPress: () => env.Layout.OpenSettings("discord"),
                }),
            ])
        );
        return ui.col({ key: "discord-form", w: "full", gap: 10 }, children);
    }

    const uiState = env.ui;
    if (uiState.botId && !bots.some((b) => b.id === uiState.botId)) {
        uiState.botId = "";
        uiState.guildId = "";
        uiState.guilds = [];
        uiState.guildsFor = "";
    }
    const botOptions = [{ value: "", label: t("botPlaceholder") }];
    for (const bot of bots) {
        const name = bot.globalName || bot.username || bot.id;
        const desc = bot.globalName && bot.username ? bot.globalName + " (@" + bot.username + ")" : name;
        botOptions.push({ value: bot.id, label: desc });
    }
    const guildOptions = [{ value: "", label: uiState.guildsLoading ? t("guildLoading") : t("guildPlaceholder") }];
    if (uiState.guildsFor === uiState.botId) {
        for (const guild of uiState.guilds) {
            guildOptions.push({ value: guild.id, label: guild.name || guild.id });
        }
    }
    const privacyValue = uiState.privacy || (env.stores.prefs.Get().defaultPrivate === true ? "private" : "public");
    const privacyOptions = [
        { value: "public", label: t("privacyPublic") },
        { value: "private", label: t("privacyPrivate") },
    ];

    const connectRows = [
        ui.settingsRow(
            { id: "discord-bot-row", title: t("botLabel") },
            ui.select({
                key: "discord-bot-select",
                value: uiState.botId,
                options: botOptions,
                disabled: uiState.busyAction !== "",
                minW: 0,
                onChange: (ev) => {
                    const value = ev && ev.value ? String(ev.value) : "";
                    env.selectBot(value);
                },
            })
        ),
    ];
    if (uiState.botId) {
        connectRows.push(
            ui.settingsRow(
                { id: "discord-guild-row", title: t("guildLabel") },
                ui.select({
                    key: "discord-guild-select",
                    value: uiState.guildId,
                    options: guildOptions,
                    disabled: uiState.busyAction !== "" || uiState.guildsLoading,
                    minW: 0,
                    onChange: (ev) => {
                        env.setGuild(ev && ev.value ? String(ev.value) : "");
                    },
                })
            )
        );
        if (!uiState.guildsLoading && uiState.guildsFor === uiState.botId && uiState.guilds.length === 0) {
            connectRows.push(
                ui.text(t("guildEmpty"), {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "text-faint",
                    wrap: true,
                    w: "full",
                })
            );
        }
    }
    connectRows.push(
        ui.settingsRow(
            { id: "discord-privacy-row", title: t("privacyLabel"), description: t("exportWarning") },
            ui.select({
                key: "discord-privacy-select",
                value: privacyValue,
                options: privacyOptions,
                disabled: uiState.busyAction !== "",
                minW: 0,
                onChange: (ev) => {
                    env.setPrivacy(ev && ev.value ? String(ev.value) : "public");
                },
            })
        )
    );
    if (uiState.error) {
        connectRows.push(
            ui.text(String(uiState.error), {
                size: 11,
                weight: "regular",
                lineHeight: 16,
                color: "status-danger",
                wrap: true,
                w: "full",
            })
        );
    }
    children.push(card("discord-connect-card", [sectionTitle(env, "discord-connect-title", "connectTitle"), ...connectRows], {}));

    if (uiState.botId) {
        const primaryChildren = [
            sectionTitle(env, "discord-primary-title", "primaryLabel"),
            ui.field({
                key: "discord-primary-label",
                editor: env.primaryEditor,
                placeholder: (session && session.title) || t("primaryPlaceholder"),
                size: "normal",
                disabled: uiState.busyAction !== "",
                w: "full",
                minW: 0,
            }),
        ];
        children.push(card("discord-name-card", primaryChildren, {}));

        const channelRows = [];
        const agents = sessionAgents(env, sessionId);
        for (const agent of agents) {
            const checked = uiState.agents[agent] === true;
            channelRows.push(
                ui.checkbox({
                    key: "discord-agent-toggle-" + agent,
                    text: agent,
                    checked: checked,
                    surface: "layer-1",
                    disabled: uiState.busyAction !== "",
                    onChange: (ev) => {
                        env.toggleAgent(agent, ev != null && ev.checked === true);
                    },
                })
            );
        }
        channelRows.push(
            ui.row({ w: "full", align: "center", gap: 8 }, [
                ui.checkbox({
                    key: "discord-director-toggle",
                    text: t("directorToggle"),
                    checked: uiState.directorOn === true,
                    surface: "layer-1",
                    disabled: uiState.busyAction !== "",
                    onChange: (ev) => {
                        env.toggleExtra("directorOn", ev != null && ev.checked === true);
                    },
                }),
                ui.field({
                    key: "discord-director-label",
                    editor: env.directorEditor,
                    placeholder: t("directorLabelPlaceholder"),
                    size: "small",
                    disabled: uiState.busyAction !== "" || uiState.directorOn !== true,
                    grow: 1,
                    minW: 0,
                }),
            ])
        );
        channelRows.push(
            ui.row({ w: "full", align: "center", gap: 8 }, [
                ui.checkbox({
                    key: "discord-bot-toggle",
                    text: t("botChannelToggle"),
                    checked: uiState.botOn === true,
                    surface: "layer-1",
                    disabled: uiState.busyAction !== "",
                    onChange: (ev) => {
                        env.toggleExtra("botOn", ev != null && ev.checked === true);
                    },
                }),
                ui.field({
                    key: "discord-bot-label",
                    editor: env.botEditor,
                    placeholder: t("botLabelPlaceholder"),
                    size: "small",
                    disabled: uiState.busyAction !== "" || uiState.botOn !== true,
                    grow: 1,
                    minW: 0,
                }),
            ])
        );
        children.push(card("discord-extras-card", [sectionTitle(env, "discord-extras-title", "channelsTitle"), ...channelRows], {}));

        const busy = uiState.busyAction !== "";
        const canExport = !busy && uiState.botId && uiState.guildId && uiState.guildsFor === uiState.botId;
        children.push(
            ui.button({
                key: "discord-export-button",
                text: t(busy ? "exporting" : "exportButton"),
                icon: "discord",
                variant: "primary",
                size: "normal",
                disabled: !canExport,
                loading: uiState.busyAction === "export",
                w: "full",
                onPress: () => {
                    env.startExport(sessionId, session);
                },
            })
        );
        children.push(
            ui.text(t("exportWarning"), {
                size: 11,
                weight: "regular",
                lineHeight: 16,
                color: "text-faint",
                wrap: true,
                w: "full",
            })
        );
    }
    return ui.col({ key: "discord-form", w: "full", gap: 10 }, children);
}

panel.label = function (env, view, props) {
    const sid = String((props && props.sessionId) || "");
    const rec = sid ? env.getExport(sid) : null;
    const lockMark = rec ? "1" : "0";
    return view.Memo(
        "discord-label-" + sid,
        env.changed.Version() + ":" + env.stores.exports.Version() + ":" + lockMark + ":" + env.I18n.Locale().id,
        () => {
            const children = [
                ui.icon("discord", { size: 16, color: "text-muted" }),
                ui.text(env.I18n.T("title"), {
                    size: 13,
                    weight: "regular",
                    lineHeight: 20,
                    color: "text-muted",
                    truncate: true,
                    shrink: true,
                    minW: 0,
                }),
            ];
            if (rec) {
                children.push(ui.icon("lock", { size: 12, color: "text-faint" }));
            }
            return ui.row({ shrink: true, minW: 0, gap: 6, align: "center" }, children);
        }
    );
};

panel.render = function (env, view, props) {
    const sessionId = props && props.sessionId ? String(props.sessionId) : "";
    let session = null;
    if (sessionId) {
        try {
            session = env.Sessions.Get(sessionId);
        } catch (_) {
            session = null;
        }
    }
    const bots = env.listBots();
    const record = sessionId ? env.getExport(sessionId) : null;
    const version = [
        env.changed.Version(),
        env.stores.bots.Version(),
        env.stores.exports.Version(),
        env.stores.cursors.Version(),
        env.stores.prefs.Version(),
        env.primaryEditor.Version(),
        env.directorEditor.Version(),
        env.botEditor.Version(),
        sessionId,
        session ? session.version || 0 : 0,
        session ? session.title || "" : "",
        bots.length,
        env.ui.botId,
        env.ui.guildId,
        env.ui.guildsFor,
        env.ui.guildsLoading ? 1 : 0,
        (env.ui.guilds || []).map((g) => g.id + ":" + g.name).join(","),
        env.ui.privacy || "",
        env.ui.busyAction,
        env.ui.error || "",
        env.ui.mirrorError || "",
        JSON.stringify(env.ui.agents || {}),
        env.ui.directorOn ? 1 : 0,
        env.ui.botOn ? 1 : 0,
        record ? "locked" : "open",
        env.Theme.Current().id,
        env.Theme.IsDark(),
        env.I18n.Locale().id,
        Math.floor(env.System.Now() / 60000),
    ].join(":");
    return view.Memo("discord-panel-" + sessionId, version, () => {
        let body = null;
        if (!sessionId) {
            body = ui.text(env.I18n.T("noSession"), {
                size: 12,
                weight: "regular",
                lineHeight: 18,
                color: "text-faint",
                wrap: true,
                w: "full",
            });
        } else if (record) {
            body = lockedView(env, record, sessionId);
        } else {
            body = exportForm(env, view, sessionId, session, bots, record);
        }
        return ui.col({ key: "session-discord-panel", w: "full", h: "full", fill: "bg-base" }, [
            ui.col({ key: "discord-scroll", w: "full", grow: 1, minH: 0, scrollY: true }, [
                ui.col({ key: "discord-body", w: "full", gap: 10, pad: 10 }, [body].filter(Boolean)),
            ]),
        ]);
    });
};

module.exports = panel;
