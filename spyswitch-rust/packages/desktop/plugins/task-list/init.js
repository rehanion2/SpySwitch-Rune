// The session's task list: the latest `todowrite` tool call's todos, drawn as a progress
// header and numbered rows in a side panel. Opens itself once per session when it has a list.

const plugin = require("@opencode/plugin");

let _panel = null;
function getPanel() {
    return _panel || (_panel = require("./panel"));
}

module.exports = plugin.defineWindow((ctx) => {
    const I18n = ctx.GetService("I18n");
    const Layout = ctx.GetService("Layout");
    const Sessions = ctx.GetService("Sessions");
    const env = {
        I18n,
        Layout,
        Sessions,
        Theme: ctx.GetService("Theme"),
    };

    const autoOpened = new Set();
    let routedId = "";

    function maybeOpen(sessionId) {
        if (!sessionId || autoOpened.has(sessionId)) {
            return;
        }
        const todos = Sessions.Todos(sessionId);
        if (!Array.isArray(todos) || todos.length === 0) {
            return;
        }
        if (Layout.PanelState("tasks", sessionId) !== "closed") {
            autoOpened.add(sessionId);
            return;
        }
        autoOpened.add(sessionId);
        Layout.OpenPanel("tasks", { sessionId });
    }

    function onRouted(session) {
        routedId = session && !session.parentId ? session.id : "";
        if (routedId) {
            maybeOpen(routedId);
        }
    }

    Sessions.RoutedChanged.Connect(onRouted);
    const routed = Sessions.Routed();
    if (routed && !routed.parentId) {
        routedId = routed.id;
    }
    Sessions.Changed.Connect((session) => {
        if (routedId && session && session.id === routedId) {
            maybeOpen(routedId);
        }
    });

    // Zero-draw slot on the session header: the host wakes built-ins whose record contributes a
    // slot on the routed screen, which keeps this plugin running so it can open its panel.
    ctx.AddSlot({
        id: "wake",
        at: "session.header",
        render: () => null,
    });

    ctx.AddPanel({
        id: "tasks",
        title: I18n.T("title"),
        description: I18n.T("description"),
        icon: "checklist",
        first: true,
        fallback: true,
        width: 300,
        render(view, props) {
            return getPanel().render(env, view, props);
        },
        label(view, props) {
            return getPanel().label(env, view, props);
        },
    });
});
