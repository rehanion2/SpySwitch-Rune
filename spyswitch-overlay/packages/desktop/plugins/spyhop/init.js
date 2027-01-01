// Spyhop: a side panel with usage, running main sessions, and recent session history, plus an
// Agents titlebar button. Everything else is automatic and lives on the plugin's Settings page.

const plugin = require("@opencode/plugin");

let _panel = null;
function getPanel() {
    return _panel || (_panel = require("./panel"));
}

let _settings = null;
function getSettings() {
    return _settings || (_settings = require("./settings"));
}

module.exports = plugin.defineWindow((ctx) => {
    const I18n = ctx.GetService("I18n");
    const Layout = ctx.GetService("Layout");
    const Models = ctx.GetService("Models");
    const Server = ctx.GetService("Server");
    const Sessions = ctx.GetService("Sessions");
    const System = ctx.GetService("System");
    const Tabs = ctx.GetService("Tabs");
    const changed = ctx.CreateSignal();
    const env = {
        I18n,
        Layout,
        Models,
        Server,
        Sessions,
        System,
        Tabs,
        Theme: ctx.GetService("Theme"),
        changed,
        refresh() {
            changed.Fire();
        },
    };

    Sessions.Changed.Connect(() => changed.Fire());
    Server.OnEvent("session.", { server: "*" }).Connect(() => changed.Fire());
    Server.Connected.Connect(() => changed.Fire());

    ctx.AddPanel({
        id: "spyhop",
        title: I18n.T("title"),
        description: I18n.T("description"),
        icon: "eye",
        width: 320,
        render(view, props) {
            return getPanel().render(env, view, props);
        },
        label(view, props) {
            return getPanel().label(env, view, props);
        },
    });

    // Agents button in the titlebar: opens the Spyhop panel (usage, running, and recent sessions).
    ctx.AddSlot({
        id: "agents-tab",
        at: "titlebar.end",
        render(view, props) {
            return getPanel().renderAgentsTab(env, view, props);
        },
    });

    ctx.AddSettingsPage({
        id: "spyhop",
        title: I18n.T("title"),
        description: I18n.T("settingsDescription"),
        icon: "eye",
        render(view) {
            return getSettings().render(env, view);
        },
    });
});
