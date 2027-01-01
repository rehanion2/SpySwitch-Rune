// Spyhop panel: usage totals, running main sessions, and the full recent session history.
// Sub-agent sessions and shell output are deliberately left out.

const ui = require("@opencode/ui");

const panel = {};

const ACTIVE = new Set(["busy", "waiting-permission", "waiting-question"]);

function shortDir(dir) {
    if (!dir) {
        return "";
    }
    const parts = String(dir).split(/[\\/]+/).filter(Boolean);
    return parts.length > 0 ? parts[parts.length - 1] : "";
}

function fmtTok(n) {
    const abs = Math.abs(n || 0);
    const sign = n < 0 ? "-" : "";
    if (abs >= 1000000) {
        const v = abs / 1000000;
        if (v >= 10 || Math.abs(v - Math.round(v)) < 0.004) {
            return `${sign}${Math.round(v)}M`;
        }
        return `${sign}${v.toFixed(1)}M`;
    }
    if (abs >= 1000) {
        const v = abs / 1000;
        if (v >= 10 || Math.abs(v - Math.round(v)) < 0.004) {
            return `${sign}${Math.round(v)}k`;
        }
        return `${sign}${v.toFixed(1)}k`;
    }
    return `${sign}${Math.round(abs)}`;
}

function fmtCost(n) {
    const v = Number(n) || 0;
    return v === 0 ? "$0.00" : `$${v.toFixed(2)}`;
}

function isRunning(s) {
    return ACTIVE.has(s.status) || (s.busy === true && s.status !== "error");
}

function usageTotal(u) {
    if (!u) {
        return 0;
    }
    return (u.input || 0) + (u.output || 0) + (u.reasoning || 0) + (u.cacheRead || 0) + (u.cacheWrite || 0);
}

function recency(s) {
    return Number(s.updated) || Number(s.created) || 0;
}

function byRecent(a, b) {
    const diff = recency(b) - recency(a);
    if (diff !== 0) {
        return diff;
    }
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

function ageLabel(env, now, at) {
    if (!at || !Number.isFinite(at)) {
        return "";
    }
    const minutes = Math.floor((now - at) / 60000);
    if (minutes < 1) {
        return env.I18n.T("ageNow");
    }
    if (minutes < 60) {
        return `${minutes}m`;
    }
    const hours = Math.floor(minutes / 60);
    if (hours < 24) {
        return `${hours}h`;
    }
    const days = Math.floor(hours / 24);
    if (days < 7) {
        return `${days}d`;
    }
    if (days < 35) {
        return `${Math.floor(days / 7)}w`;
    }
    const months = Math.floor(days / 30);
    if (months < 12) {
        return `${months}mo`;
    }
    return `${Math.max(1, Math.floor(days / 365))}y`;
}

function sessionIndicator(s) {
    if (isRunning(s)) {
        return { icon: "status-active", color: "status-success" };
    }
    if (s.status === "error") {
        return { icon: "circle-x", color: "status-danger" };
    }
    return { icon: "comment", color: "text-faint" };
}

function contextInfo(env, s) {
    const u = s.usage;
    const total = usageTotal(u);
    const providerId = s.usageProviderId || s.providerId;
    const modelId = s.usageModelId || s.modelId;
    let limit = 0;
    if (providerId && modelId) {
        try {
            const info = env.Models.Get(providerId, modelId);
            if (info && typeof info.contextLimit === "number" && info.contextLimit > 0) {
                limit = info.contextLimit;
            }
        } catch (_) {
            limit = 0;
        }
    }
    const pct = limit > 0 ? Math.max(0, Math.min(100, Math.round((total / limit) * 100))) : 0;
    return { total, limit, pct };
}

function sectionTitle(env, key, text) {
    return ui.text(env.I18n.T(key), {
        size: 12,
        weight: "medium",
        lineHeight: 16,
        tracking: 0.03,
        color: "text-muted",
        key,
    });
}

function statRow(env, key, labelKey, value) {
    return ui.row({ key, w: "full", align: "center", justify: "between", gap: 8 }, [
        ui.text(env.I18n.T(labelKey), {
            size: 12,
            weight: "regular",
            lineHeight: 18,
            color: "text-muted",
        }),
        ui.text(value, {
            size: 12,
            weight: "medium",
            lineHeight: 18,
            tabular: true,
            color: "text-chrome",
        }),
    ]);
}

function usageCard(env, sessions) {
    let input = 0;
    let output = 0;
    let reasoning = 0;
    let cacheRead = 0;
    let cost = 0;
    let counted = 0;
    for (const s of sessions) {
        if (s.usage) {
            counted += 1;
            input += s.usage.input || 0;
            output += s.usage.output || 0;
            reasoning += s.usage.reasoning || 0;
            cacheRead += s.usage.cacheRead || 0;
        }
        cost += Number(s.cost) || 0;
    }
    return ui.col(
        {
            key: "spyhop-usage",
            w: "full",
            gap: 8,
            pad: 12,
            fill: "surface-1",
            border: "border-weak",
            borderWidth: 1,
            radius: 8,
        },
        [
            sectionTitle(env, "usage", "Usage"),
            statRow(env, "u-input", "input", fmtTok(input)),
            statRow(env, "u-output", "output", fmtTok(output)),
            statRow(env, "u-reasoning", "reasoning", fmtTok(reasoning)),
            statRow(env, "u-cache", "cacheRead", fmtTok(cacheRead)),
            statRow(env, "u-cost", "cost", fmtCost(cost)),
            statRow(env, "u-sessions", "sessionsCounted", String(counted)),
        ]
    );
}

function runningRow(env, s) {
    const info = contextInfo(env, s);
    const title = (s.title || "").trim() || env.I18n.T("untitled");
    const metaParts = [];
    const dir = shortDir(s.directory);
    if (dir) {
        metaParts.push(dir);
    }
    if (s.agent) {
        metaParts.push(`@${s.agent}`);
    }
    const meta = metaParts.join(" \u00b7 ");
    const usageLine =
        info.total > 0
            ? info.limit > 0
                ? `${info.pct}% \u00b7 ${fmtTok(info.total)} / ${fmtTok(info.limit)}`
                : fmtTok(info.total)
            : env.I18n.T("usageUnavailable");
    const tone = info.pct >= 90 ? "danger" : info.pct >= 70 ? "warning" : "accent";
    return ui.col(
        {
            key: `spyhop-run-${s.id}`,
            w: "full",
            gap: 5,
            pad: 8,
            radius: 6,
            role: "button",
            hover: "surface-hover",
            onPress: () => {
                env.Tabs.Open({ server: s.serverId, sessionId: s.id, focus: true });
            },
        },
        [
            ui.row({ w: "full", align: "center", gap: 6 }, [
                ui.icon("status-active", { size: 14, color: "status-success" }),
                ui.text(title, {
                    size: 13,
                    weight: "medium",
                    lineHeight: 18,
                    color: "text-chrome",
                    truncate: true,
                    grow: 1,
                    minW: 0,
                }),
            ]),
            ui.row({ w: "full", align: "center", justify: "between", gap: 8 }, [
                ui.text(meta, {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    color: "text-faint",
                    truncate: true,
                    grow: 1,
                    minW: 0,
                }),
                ui.text(usageLine, {
                    size: 11,
                    weight: "regular",
                    lineHeight: 16,
                    tabular: true,
                    color: "text-muted",
                }),
            ]),
            info.limit > 0
                ? ui.progressBar({
                      value: info.pct,
                      max: 100,
                      tone,
                      height: 4,
                      w: "full",
                      label: title,
                  })
                : null,
        ].filter(Boolean)
    );
}

function runningCard(env, running) {
    const rows = [];
    if (running.length === 0) {
        rows.push(
            ui.text(env.I18n.T("noRunning"), {
                key: "spyhop-none",
                size: 12,
                weight: "regular",
                lineHeight: 18,
                color: "text-faint",
                w: "full",
            })
        );
    } else {
        for (const s of running) {
            rows.push(runningRow(env, s));
        }
    }
    return ui.col(
        {
            key: "spyhop-running",
            w: "full",
            gap: 6,
            pad: 12,
            fill: "surface-1",
            border: "border-weak",
            borderWidth: 1,
            radius: 8,
        },
        [sectionTitle(env, "running", "Running"), ui.col({ w: "full", gap: 2 }, rows)]
    );
}

function recentRow(env, s, now, selectedId) {
    const indicator = sessionIndicator(s);
    const title = (s.title || "").trim() || env.I18n.T("untitled");
    const age = ageLabel(env, now, recency(s));
    const dir = shortDir(s.directory);
    const children = [
        ui.row({ w: "full", align: "center", gap: 6 }, [
            ui.icon(indicator.icon, { size: 14, color: indicator.color }),
            ui.text(title, {
                size: 13,
                weight: "regular",
                lineHeight: 18,
                color: "text-chrome",
                truncate: true,
                grow: 1,
                minW: 0,
            }),
            age
                ? ui.text(age, {
                      size: 11,
                      weight: "regular",
                      lineHeight: 18,
                      tabular: true,
                      color: "text-faint",
                      shrink: false,
                  })
                : null,
        ].filter(Boolean)),
    ];
    if (dir) {
        children.push(
            ui.text(dir, {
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
    return ui.col(
        {
            key: `spyhop-recent-${s.id}`,
            w: "full",
            gap: 2,
            px: 8,
            py: 6,
            radius: 6,
            role: "button",
            hover: "surface-hover",
            selected: selectedId != null && s.id === selectedId,
            onPress: () => {
                env.Tabs.Open({ server: s.serverId, sessionId: s.id, focus: true });
            },
        },
        children
    );
}

function recentCard(env, recent, selectedId) {
    const now = env.System.Now();
    const rows = [];
    if (recent.length === 0) {
        rows.push(
            ui.text(env.I18n.T("noSessions"), {
                key: "spyhop-no-sessions",
                size: 12,
                weight: "regular",
                lineHeight: 18,
                color: "text-faint",
                w: "full",
            })
        );
    } else {
        for (const s of recent) {
            rows.push(recentRow(env, s, now, selectedId));
        }
    }
    return ui.col(
        {
            key: "spyhop-recent",
            w: "full",
            gap: 6,
            pad: 12,
            fill: "surface-1",
            border: "border-weak",
            borderWidth: 1,
            radius: 8,
        },
        [sectionTitle(env, "recent", "Recent"), ui.col({ w: "full", gap: 2 }, rows)]
    );
}

function snapshot(env) {
    let sessions = [];
    try {
        sessions = env.Sessions.List({ server: "*" });
    } catch (_) {
        sessions = [];
    }
    const main = sessions.filter((s) => s && !s.parentId).sort(byRecent);
    const running = main.filter(isRunning);
    return { sessions: main, running };
}

panel.label = function (env, view, props) {
    const snap = snapshot(env);
    const count = snap.running.length;
    return view.Memo(`spyhop-label-${env.changed.Version()}:${count}`, `${count}:${env.I18n.Locale().id}`, () => {
        const children = [
            ui.icon("eye", { size: 16, color: "text-muted" }),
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
        if (count > 0) {
            children.push(ui.text("\u00b7", { size: 13, weight: "regular", lineHeight: 20, color: "text-faint" }));
            children.push(
                ui.text(String(count), {
                    size: 13,
                    weight: "regular",
                    lineHeight: 20,
                    tabular: true,
                    color: "text-faint",
                })
            );
        }
        return ui.row({ shrink: true, minW: 0, gap: 6, align: "center" }, children);
    });
};

panel.renderAgentsTab = function (env, view, props) {
    if (!props || !props.sessionId) {
        return null;
    }
    const sessionId = props.sessionId;
    const open = env.Layout.PanelState("spyhop", sessionId) !== "closed";
    return ui.button({
        key: `spyhop-agents-tab-${sessionId}`,
        text: env.I18n.T("agents"),
        icon: "eye",
        size: "small",
        variant: "ghost",
        pressed: open,
        onPress: () => {
            env.Layout.OpenPanel("spyhop", { sessionId });
        },
    });
};

panel.render = function (env, view, props) {
    const snap = snapshot(env);
    const version = [
        env.changed.Version(),
        snap.sessions.length,
        snap.running.length,
        snap.sessions
            .map(
                (s) =>
                    `${s.id}:${s.serverId || ""}:${s.status || ""}:${s.busy ? 1 : 0}:${s.messagesVersion || 0}:${s.usageMessageId || ""}:${s.updated || 0}:${s.created || 0}:${s.title || ""}:${s.directory || ""}:${s.lastErrorStatus || 0}`
            )
            .join(","),
        Math.floor(env.System.Now() / 60000),
        env.Theme.Current().id,
        env.Theme.IsDark(),
        env.I18n.Locale().id,
    ].join(":");
    return view.Memo(`spyhop-${props.sessionId}`, version, () => {
        return ui.col({ key: "session-spyhop-panel", w: "full", h: "full", fill: "bg-base" }, [
            ui.col({ key: "spyhop-scroll", w: "full", grow: 1, minH: 0, scrollY: true }, [
                ui.col({ key: "spyhop-body", w: "full", gap: 10, pad: 10 }, [
                    usageCard(env, snap.sessions),
                    runningCard(env, snap.running),
                    recentCard(env, snap.sessions, props.sessionId),
                ]),
            ]),
        ]);
    });
};

module.exports = panel;
