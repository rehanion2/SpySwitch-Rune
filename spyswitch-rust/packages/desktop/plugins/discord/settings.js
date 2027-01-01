// Discord Settings page: connect or remove bots (tokens stay in the OS keyring), set export
// defaults, and jump to exported sessions or the current session's Discord panel.

const ui = require("@opencode/ui");

const settings = {};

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

function card(key, children) {
    return ui.col(
        {
            key: key,
            w: "full",
            gap: 8,
            pad: 12,
            fill: "surface-1",
            border: "border-weak",
            borderWidth: 1,
            radius: 8,
        },
        children
    );
}

function botRow(env, bot) {
    const used = env.botInUse(bot.id);
    const name = bot.globalName || bot.username || bot.id;
    const desc = "@" + (bot.username || bot.id) + " \u00b7 " + bot.id + (used ? " \u00b7 " + env.I18n.T("botLockedHint") : "");
    const control = ui.row({ gap: 6, align: "center" }, [
        ui.badge({
            key: "discord-bot-status-" + bot.id,
            text: env.I18n.T("botConnected"),
            variant: "success",
        }),
        ui.button({
            key: "discord-remove-bot-" + bot.id,
            text: env.I18n.T("removeBot"),
            icon: "trash",
            variant: "neutral",
            size: "small",
            disabled: used || env.ui.busyAction !== "",
            onPress: () => env.removeBot(bot.id),
        }),
    ]);
    return ui.settingsRow(
        { id: "discord-bot-" + bot.id, title: name, description: desc },
        control
    );
}

settings.render = function (env, view) {
    const bots = env.listBots();
    const exports = env.listExports();
    const prefs = env.getPrefs();
    const routed = env.routedSessionId();
    const version = [
        env.changed.Version(),
        env.stores.bots.Version(),
        env.stores.exports.Version(),
        env.stores.prefs.Version(),
        env.stores.cursors.Version(),
        env.tokenEditor.Version(),
        env.tokenEditor.Text().length,
        env.ui.busyAction,
        env.ui.error || "",
        routed,
        env.Theme.Current().id,
        env.Theme.IsDark(),
        env.I18n.Locale().id,
        Math.floor(env.System.Now() / 60000),
    ].join(":");
    return view.Memo("discord-settings", version, () => {
        const t = (k) => env.I18n.T(k);
        const blocks = [];
        blocks.push(
            ui.text(t("settingsDescription"), {
                size: 13,
                weight: "regular",
                lineHeight: 20,
                color: "text-muted",
                wrap: true,
                w: "full",
            })
        );

        const botRows = [];
        for (const bot of bots) {
            botRows.push(botRow(env, bot));
        }
        if (bots.length === 0) {
            botRows.push(
                ui.text(t("botsEmpty"), {
                    key: "discord-bots-empty",
                    size: 12,
                    weight: "regular",
                    lineHeight: 18,
                    color: "text-faint",
                    w: "full",
                })
            );
        }
        blocks.push(
            ui.settingsList({ key: "discord-bot-list", w: "full", title: t("botSection") }, botRows)
        );

        const tokenText = env.tokenEditor.Text();
        const addDisabled = env.ui.busyAction !== "" || tokenText.trim().length === 0;
        blocks.push(
            card("discord-add-bot-card", [
                sectionTitle(env, "discord-add-bot-title", "tokenLabel"),
                ui.field({
                    key: "discord-token-field",
                    editor: env.tokenEditor,
                    placeholder: t("tokenPlaceholder"),
                    size: "normal",
                    secure: true,
                    disabled: env.ui.busyAction !== "",
                    w: "full",
                    minW: 0,
                    onSubmit: () => {
                        if (!addDisabled) {
                            env.addBot();
                        }
                    },
                }),
                ui.text(t("botSectionNote"), {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "text-faint",
                    wrap: true,
                    w: "full",
                }),
                env.ui.error
                    ? ui.text(String(env.ui.error), {
                          size: 11,
                          weight: "regular",
                          lineHeight: 16,
                          color: "status-danger",
                          wrap: true,
                          w: "full",
                      })
                    : null,
                ui.row({ w: "full", gap: 8 }, [
                    ui.button({
                        key: "discord-add-bot-button",
                        text: t(env.ui.busyAction === "addBot" ? "addingBot" : "addBot"),
                        icon: "plus",
                        variant: "primary",
                        size: "normal",
                        disabled: addDisabled,
                        loading: env.ui.busyAction === "addBot",
                        onPress: () => env.addBot(),
                    }),
                ]),
            ].filter(Boolean))
        );

        blocks.push(
            ui.settingsList({ key: "discord-prefs-list", w: "full", title: t("prefsSection") }, [
                ui.settingsRow(
                    {
                        id: "discord-default-private",
                        title: t("defaultPrivateTitle"),
                        description: t("defaultPrivateDesc"),
                    },
                    ui.switch({
                        key: "discord-default-private-switch",
                        checked: prefs.defaultPrivate === true,
                        disabled: env.ui.busyAction === "prefs",
                        onChange: (ev) => {
                            env.setDefaultPrivate(ev != null && ev.checked === true);
                        },
                    })
                ),
            ])
        );

        const exportRows = [];
        for (const rec of exports) {
            const title = env.sessionTitle(rec.sessionId) || t("unknownSession");
            const status = rec.pending === true ? t("exportInProgress") : t("lockedBadge");
            const desc = (rec.guildName || rec.guildId || "") + " \u00b7 #" + (rec.primary ? rec.primary.name : "");
            exportRows.push(
                ui.settingsRow(
                    { id: "discord-export-" + rec.sessionId, title: title, description: desc },
                    ui.row({ gap: 6, align: "center" }, [
                        ui.badge({
                            key: "discord-export-status-" + rec.sessionId,
                            text: status,
                            variant: rec.pending === true ? "warning" : "accent",
                        }),
                        ui.button({
                            key: "discord-open-export-panel-" + rec.sessionId,
                            text: t("openPanel"),
                            icon: "discord",
                            variant: "neutral",
                            size: "small",
                            onPress: () => env.Layout.OpenPanel("discord", { sessionId: rec.sessionId }),
                        }),
                    ])
                )
            );
        }
        if (exportRows.length === 0) {
            exportRows.push(
                ui.text(t("exportsEmpty"), {
                    key: "discord-exports-empty",
                    size: 12,
                    weight: "regular",
                    lineHeight: 18,
                    color: "text-faint",
                    w: "full",
                })
            );
        }
        blocks.push(
            ui.settingsList({ key: "discord-exports-list", w: "full", title: t("exportsSection") }, exportRows)
        );

        blocks.push(
            card("discord-open-panel-card", [
                sectionTitle(env, "discord-panel-title", "panelTitle"),
                ui.text(t("panelDesc"), {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "text-faint",
                    wrap: true,
                    w: "full",
                }),
                ui.row({ w: "full", gap: 8 }, [
                    ui.button({
                        key: "discord-open-panel-button",
                        text: t("openPanel"),
                        icon: "discord",
                        variant: "neutral",
                        size: "small",
                        disabled: !routed,
                        onPress: () => {
                            if (routed) {
                                env.Layout.OpenPanel("discord", { sessionId: routed });
                            }
                        },
                    }),
                ]),
            ])
        );

        return ui.col({ key: "discord-settings-page", w: "full", gap: 12 }, blocks);
    });
};

module.exports = settings;
