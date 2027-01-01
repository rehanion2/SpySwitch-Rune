// Renders the session's latest todo list: a progress header and status rows.

const ui = require("@opencode/ui");

const panel = {};

// Frozen styles decode once in the host and copy their node after that.
const LABEL_ROW = Object.freeze({ shrink: true, minW: 0, gap: 6, align: "center" });
const LABEL_ICON = Object.freeze({ size: 16, color: "text-muted" });
const LABEL_TEXT = Object.freeze({
    size: 13,
    weight: "regular",
    lineHeight: 20,
    color: "text-muted",
    truncate: true,
    shrink: true,
    minW: 0,
});
const LABEL_DOT = Object.freeze({ size: 13, weight: "regular", lineHeight: 20, color: "text-faint" });
const LABEL_COUNT = Object.freeze({
    size: 13,
    weight: "regular",
    lineHeight: 20,
    tabular: true,
    color: "text-faint",
});

const PANEL = Object.freeze({ w: "full", h: "full", fill: "bg-base" });
const SCROLL = Object.freeze({ w: "full", grow: 1, minH: 0, scrollY: true });
const INNER = Object.freeze({ w: "full" });
const HEAD = Object.freeze({ w: "full", gap: 8, pad: 12 });
const HEAD_ROW = Object.freeze({ w: "full", align: "center", justify: "between", gap: 8 });
const HEAD_TITLE_ROW = Object.freeze({ minW: 0, shrink: true, align: "center", gap: 6 });
const HEAD_ICON = Object.freeze({ size: 14, color: "text-muted" });
const HEAD_TITLE = Object.freeze({ size: 13, weight: "medium", lineHeight: 18, color: "text-chrome" });
const DIVIDER = Object.freeze({ w: "full", color: "border-weak" });
const PROGRESS = Object.freeze({ height: 4, w: "full" });

const LOADING = Object.freeze({ w: "full", gap: 8, pad: 12 });
const LOADING_ROW = Object.freeze({ w: "full", align: "center", gap: 8 });
const LOADING_TEXT = Object.freeze({ size: 12, weight: "regular", lineHeight: 18, color: "text-faint" });

const EMPTY = Object.freeze({ w: "full", align: "center", gap: 8, px: 20, py: 24 });
const EMPTY_ICON = Object.freeze({ size: 24, color: "icon-weaker" });
const EMPTY_TEXT = Object.freeze({
    size: 12,
    weight: "regular",
    lineHeight: 18,
    color: "text-faint",
    wrap: true,
    textAlign: "center",
});

const ROWS = Object.freeze({ w: "full", gap: 2, px: 6, py: 6 });
const ROW_BASE = { w: "full", align: "start", gap: 8, px: 8, py: 6, radius: 6 };
const ROW = Object.freeze(ROW_BASE);
const ROW_ACTIVE = Object.freeze({ ...ROW_BASE, fill: "surface-1" });
const NUMBER = Object.freeze({
    size: 11,
    weight: "medium",
    lineHeight: 18,
    tabular: true,
    color: "text-faint",
    w: 20,
    shrink: false,
    textAlign: "right",
});
const GLYPH_DONE = Object.freeze({ size: 15, color: "status-success" });
const GLYPH_ACTIVE = Object.freeze({ size: 15, color: "status-info" });
const GLYPH_CANCELLED = Object.freeze({ size: 15, color: "text-faint" });
const GLYPH_PENDING = Object.freeze({ size: 15, color: "icon-weaker" });
const TEXT_BASE = { size: 13, lineHeight: 18, wrap: true, grow: 1, minW: 0 };
const TEXT_PENDING = Object.freeze({ ...TEXT_BASE, weight: "regular", color: "text-chrome" });
const TEXT_ACTIVE = Object.freeze({ ...TEXT_BASE, weight: "medium", color: "text-chrome" });
const TEXT_DONE = Object.freeze({ ...TEXT_BASE, weight: "regular", color: "text-faint" });

const EMPTY_LIST = Object.freeze([]);
const NO_TODOS = Object.freeze({
    todos: EMPTY_LIST,
    loading: false,
    generation: "none",
    total: 0,
    done: 0,
});
const EMPTY_STATE = Object.freeze({
    todos: EMPTY_LIST,
    loading: false,
    generation: "empty",
    total: 0,
    done: 0,
});
const LOADING_STATE = Object.freeze({
    todos: EMPTY_LIST,
    loading: true,
    generation: "loading",
    total: 0,
    done: 0,
});

function latest(env, sessionId) {
    if (!sessionId) {
        return NO_TODOS;
    }
    const todos = env.Sessions.Todos(sessionId);
    if (todos === null || todos === undefined) {
        return LOADING_STATE;
    }
    const list = Array.isArray(todos) ? todos : EMPTY_LIST;
    const total = list.length;
    if (total === 0) {
        return EMPTY_STATE;
    }
    let done = 0;
    let key = "";
    for (let i = 0; i < total; i++) {
        const todo = list[i];
        const status = todo && typeof todo.status === "string" ? todo.status : "pending";
        const content = todo && typeof todo.content === "string" ? todo.content : "";
        if (status === "completed") {
            done++;
        }
        key += `${status.length}:${status}${content.length}:${content};`;
    }
    return { todos: list, loading: false, generation: key, total, done };
}

function glyph(status) {
    if (status === "completed") {
        return ui.icon("circle-check", GLYPH_DONE);
    }
    if (status === "in_progress") {
        return ui.icon("clock", GLYPH_ACTIVE);
    }
    if (status === "cancelled") {
        return ui.icon("circle-ban-sign", GLYPH_CANCELLED);
    }
    return ui.icon("dash", GLYPH_PENDING);
}

function row(todo, index) {
    const status = todo && typeof todo.status === "string" ? todo.status : "pending";
    const content = todo && typeof todo.content === "string" ? todo.content : "";
    const active = status === "in_progress";
    const struck = status === "completed" || status === "cancelled";
    const children = [
        ui.text(`${index + 1}.`, NUMBER),
        glyph(status),
        struck
            ? ui.rich([{ text: content, strike: true }], TEXT_DONE)
            : ui.text(content, active ? TEXT_ACTIVE : TEXT_PENDING),
    ];
    return ui.row(active ? ROW_ACTIVE : ROW, { key: `task-${index}` }, children);
}

panel.label = function (env, view, props) {
    const sessionId = props.sessionId;
    const data = latest(env, sessionId);
    const count = data.done > 0 ? `${data.done}/${data.total}` : "";
    const version = `${data.generation}:${count}:${env.Theme.Current().id}:${env.Theme.IsDark()}:${env.I18n.Locale().id}`;
    return view.Memo(`tasklist-label-${sessionId}`, version, () => {
        const children = [
            ui.icon("checklist", LABEL_ICON),
            ui.text(env.I18n.T("title"), LABEL_TEXT),
        ];
        if (count) {
            children.push(ui.text("\u00b7", LABEL_DOT));
            children.push(ui.text(count, LABEL_COUNT));
        }
        return ui.row(LABEL_ROW, children);
    });
};

panel.render = function (env, view, props) {
    const sessionId = props.sessionId;
    const data = latest(env, sessionId);
    const version = `${data.generation}:${data.loading ? 1 : 0}:${data.total}:${data.done}:${env.Theme.Current().id}:${env.Theme.IsDark()}:${env.I18n.Locale().id}`;
    return view.Memo(`tasklist-${sessionId}`, version, () => {
        const todos = data.todos;
        const total = data.total;
        const done = data.done;
        const allDone = total > 0 && done === total;
        const title = env.I18n.T("title");

        const headerRow = [
            ui.row(HEAD_TITLE_ROW, [
                ui.icon("checklist", HEAD_ICON),
                ui.text(title, HEAD_TITLE),
            ]),
        ];
        if (total > 0) {
            headerRow.push(
                ui.badge({
                    key: "tasklist-count",
                    text: `${done}/${total}`,
                    variant: allDone ? "success" : "neutral",
                })
            );
        }
        const head = [ui.row(HEAD_ROW, headerRow)];
        if (data.loading) {
            head.push(
                ui.progressBar({
                    ...PROGRESS,
                    key: "tasklist-progress",
                    indeterminate: true,
                    tone: "accent",
                    label: title,
                })
            );
        } else if (total > 0) {
            head.push(
                ui.progressBar({
                    ...PROGRESS,
                    key: "tasklist-progress",
                    value: done,
                    max: total,
                    tone: allDone ? "success" : "accent",
                    label: title,
                })
            );
        }

        const body = [];
        body.push(ui.col(HEAD, { key: "tasklist-head" }, head));
        body.push(ui.divider({ ...DIVIDER, key: "tasklist-divider" }));
        if (data.loading) {
            body.push(
                ui.col(LOADING, { key: "tasklist-loading" }, [
                    ui.row(LOADING_ROW, [
                        ui.loader({ size: 14 }),
                        ui.shimmer(env.I18n.T("loading"), LOADING_TEXT),
                    ]),
                ])
            );
        } else if (total === 0) {
            body.push(
                ui.col(EMPTY, { key: "tasklist-empty" }, [
                    ui.icon("checklist", EMPTY_ICON),
                    ui.text(env.I18n.T("empty"), EMPTY_TEXT),
                ])
            );
        } else {
            const rows = new Array(total);
            for (let i = 0; i < total; i++) {
                rows[i] = row(todos[i], i);
            }
            body.push(ui.col(ROWS, { key: "tasklist-rows" }, rows));
        }
        return ui.col(PANEL, { key: "session-tasklist-panel" }, [
            ui.col(SCROLL, { key: "tasklist-scroll" }, [
                ui.col(INNER, body),
            ]),
        ]);
    });
};

module.exports = panel;
