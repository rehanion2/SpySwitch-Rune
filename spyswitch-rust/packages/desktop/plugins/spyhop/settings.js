// Spyhop Settings page: the status of everything that runs automatically, and a shortcut to
// open the panel.

const ui = require("@opencode/ui");

const settings = {};

function statusRow(env, id, titleKey, valueKey) {
    return ui.settingsRow(
        { id, title: env.I18n.T(titleKey) },
        ui.text(env.I18n.T(valueKey), {
            key: `spyhop-set-value-${id}`,
            size: 13,
            weight: "regular",
            lineHeight: 18,
            color: "text-muted",
        })
    );
}

settings.render = function (env, view) {
    const version = `${env.Theme.Current().id}:${env.Theme.IsDark()}:${env.I18n.Locale().id}`;
    return view.Memo("spyhop-settings", version, () => {
        return ui.col({ key: "spyhop-settings-page", w: "full", gap: 12 }, [
            ui.text(env.I18n.T("settingsNote"), {
                size: 13,
                weight: "regular",
                lineHeight: 20,
                color: "text-muted",
                wrap: true,
                w: "full",
            }),
            ui.settingsList({ key: "spyhop-status-list", w: "full", title: env.I18n.T("statusTitle") }, [
                statusRow(env, "spyhop-stage", "stage", "autoValue"),
                statusRow(env, "spyhop-route", "route", "autoValue"),
                statusRow(env, "spyhop-rotate", "ipRotation", "autoValue"),
                statusRow(env, "spyhop-continue", "autoContinue", "autoValue"),
                statusRow(env, "spyhop-panel", "panel", "panelValue"),
            ]),
            ui.row({ key: "spyhop-settings-actions", w: "full", gap: 8 }, [
                ui.button({
                    key: "spyhop-open-panel",
                    text: env.I18n.T("openPanel"),
                    icon: "eye",
                    variant: "neutral",
                    size: "small",
                    onPress: () => env.Layout.OpenPanel("spyhop"),
                }),
            ]),
        ]);
    });
};

module.exports = settings;
