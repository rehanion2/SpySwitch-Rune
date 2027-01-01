// Per-session mic pill for the local voice mode daemon (127.0.0.1:47322).
// Polls /status, toggles manual recording targeted at the composer pill's session, and
// mirrors the daemon's draft transcripts into the editable composer as an owned slice.
// Manual recordings never auto-send: edit the draft, then press Send.

const plugin = require("@opencode/plugin");

const PORT = 47322;
const BASE = "http://127.0.0.1:" + PORT;
const POLL_MS = 300;
const FETCH_TIMEOUT_S = 1.5;
const ACTION_TIMEOUT_S = 10;
const SENT_VISIBLE_MS = 3500;
const DONE_VISIBLE_MS = 4000;
const PROBLEM_VISIBLE_MS = 5000;

const EMPTY_STATE = {
    online: false,
    checked: false,
    recording: null,
    jobs: [],
    last: {},
    drafts: [],
};
const OFFLINE_STATE = {
    online: false,
    checked: true,
    recording: null,
    jobs: [],
    last: {},
    drafts: [],
};

function normalizeState(data) {
    return {
        online: true,
        checked: true,
        recording: data && data.recording && typeof data.recording === "object" ? data.recording : null,
        jobs: data && Array.isArray(data.jobs) ? data.jobs : [],
        last: data && data.last && typeof data.last === "object" ? data.last : {},
        drafts: data && Array.isArray(data.drafts) ? data.drafts : [],
    };
}

function sameSession(recording, sid) {
    return !!recording && !!sid && String(recording.session_id || "") === sid;
}

function freshLast(state, sid) {
    const entry = state.last && state.last[sid || "default"];
    if (!entry || typeof entry !== "object") return null;
    const at = Number(entry.at || 0);
    if (!at) return null;
    const age = Date.now() / 1000 - at;
    if (age < -1) return null;
    if (entry.status === "sent") return age <= SENT_VISIBLE_MS / 1000 ? entry : null;
    return age <= PROBLEM_VISIBLE_MS / 1000 ? entry : null;
}

function draftAge(draft) {
    const at = Number((draft && draft.updated_at) || 0);
    if (!at) return Infinity;
    return Math.max(0, Date.now() / 1000 - at);
}

function latestDraftFor(state, sid) {
    const list = Array.isArray(state.drafts) ? state.drafts : [];
    let best = null;
    for (const draft of list) {
        if (!draft || typeof draft !== "object" || !draft.id) continue;
        const dsid = String(draft.session_id || "");
        if (dsid && dsid !== sid) continue;
        if (!best || Number(draft.updated_at || 0) >= Number(best.updated_at || 0)) best = draft;
    }
    return best;
}

function needSpaceBefore(existing, text) {
    return existing.length > 0 && !/\s$/.test(existing) && !/^\s/.test(text);
}

function fullText(entry) {
    return entry.before + entry.pre + entry.lastText + entry.after;
}

function sliceStart(entry) {
    return entry.before.length + entry.pre.length;
}

// Finds the owned slice in the current composer text. Mirrors the DOM reference:
// same-node edits mark the slice taken over; if the surrounding text changed but the
// slice text survives intact, the slice is re-adopted where it now sits.
function locate(entry, current) {
    if (!entry.lastText) return { ok: false, missing: true };
    if (current === fullText(entry)) {
        const start = sliceStart(entry);
        return { ok: true, start, end: start + entry.lastText.length };
    }
    if (
        current.length >= entry.before.length + entry.after.length &&
        current.startsWith(entry.before) &&
        current.endsWith(entry.after)
    ) {
        const mid = current.slice(entry.before.length, current.length - entry.after.length);
        const expMid = entry.pre + entry.lastText;
        if (mid === expMid) {
            const start = entry.before.length + entry.pre.length;
            return { ok: true, start, end: start + entry.lastText.length };
        }
        if (mid.startsWith(expMid) || mid.endsWith(expMid)) return { ok: false, edited: true };
    }
    const idx = current.indexOf(entry.lastText);
    if (idx >= 0) return { ok: true, adopt: true, start: idx, end: idx + entry.lastText.length };
    return { ok: false, missing: true };
}

// Word-aligned suffix of existing that matches the start of target; used when a live
// draft predates this plugin instance and its old partial is still in the composer.
function adoptLiveTail(existing, target) {
    if (!existing || !target) return null;
    let bestStart = -1;
    let bestLen = 0;
    const limit = Math.min(existing.length, 4000);
    for (let start = 0; start <= limit - 3; start++) {
        if (start > 0 && !/\s/.test(existing[start - 1])) continue;
        if (existing.length - start > target.length) continue;
        const maxLen = Math.min(target.length, existing.length - start);
        let len = 0;
        while (len < maxLen && existing[start + len] === target[len]) len++;
        if (len > bestLen) {
            bestLen = len;
            bestStart = start;
        }
    }
    if (bestLen < 3 || bestStart < 0) return null;
    return { before: existing.slice(0, bestStart), after: "" };
}

function newEntry(id, preBoot) {
    return {
        id: String(id || ""),
        before: "",
        pre: "",
        after: "",
        lastText: "",
        takenOver: false,
        doneApplied: false,
        preBoot: !!preBoot,
    };
}

module.exports = plugin.defineWindow((ctx) => {
    const Http = ctx.GetService("Http");
    const Composer = ctx.GetService("Composer");
    const Sessions = ctx.GetService("Sessions");
    const changed = ctx.CreateSignal();

    let stopped = false;
    let timer = null;
    let inFlight = false;
    let current = EMPTY_STATE;
    let currentSig = "";
    let pendingKey = "";
    const pluginStartedAt = Date.now() / 1000;
    const draftRuntime = new Map();

    function setState(next) {
        const sig = JSON.stringify(next);
        if (sig === currentSig) return;
        currentSig = sig;
        current = next;
        if (!stopped) changed.Fire();
    }

    function markOffline() {
        if (!stopped) setState(OFFLINE_STATE);
    }

    function composerActive() {
        try {
            return !!Composer.Active();
        } catch (_) {
            return false;
        }
    }

    function composerText() {
        try {
            return String(Composer.Text() || "");
        } catch (_) {
            return "";
        }
    }

    function setComposerText(text) {
        if (!composerActive()) return false;
        try {
            if (String(Composer.Text() || "") !== text) Composer.SetText(text);
            return true;
        } catch (_) {
            return false;
        }
    }

    function canTouchForDraft(draft) {
        if (!composerActive()) return false;
        let activeSid = "";
        try {
            const routed = Sessions.Routed();
            if (routed && routed.id) activeSid = String(routed.id);
        } catch (_) {}
        const draftSid = String((draft && draft.session_id) || "");
        if (activeSid && draftSid && activeSid !== draftSid) return false;
        return true;
    }

    function syncLiveText(draft, entry) {
        const target = String(draft.text || "");
        if (entry.takenOver) return true;
        if (!target) return true;
        if (!canTouchForDraft(draft)) return false;
        const text = composerText();

        if (!entry.lastText) {
            if (entry.preBoot) {
                const idx = text.indexOf(target);
                if (idx >= 0) {
                    entry.before = text.slice(0, idx);
                    entry.pre = "";
                    entry.after = text.slice(idx + target.length);
                    entry.lastText = target;
                    return true;
                }
                const tail = adoptLiveTail(text, target);
                if (tail) {
                    entry.before = tail.before;
                    entry.pre = "";
                    entry.after = tail.after;
                    entry.lastText = target;
                    setComposerText(fullText(entry));
                    return true;
                }
            }
            const pre = needSpaceBefore(text, target) ? " " : "";
            entry.before = text;
            entry.pre = pre;
            entry.after = "";
            entry.lastText = target;
            setComposerText(fullText(entry));
            return true;
        }

        const loc = locate(entry, text);
        if (loc.ok) {
            if (loc.adopt) {
                entry.before = text.slice(0, loc.start);
                entry.pre = "";
                entry.after = text.slice(loc.end);
            }
            const slice = text.slice(loc.start, loc.end);
            if (slice !== entry.lastText) {
                entry.takenOver = true;
                return true;
            }
            if (slice !== target) {
                entry.lastText = target;
                const next = fullText(entry);
                if (next !== text) setComposerText(next);
            }
            return true;
        }
        if (loc.edited) {
            entry.takenOver = true;
            return true;
        }
        if (!entry.preBoot && text.trim().length > 0) {
            entry.takenOver = true;
            return true;
        }
        const pre2 = needSpaceBefore(text, target) ? " " : "";
        entry.before = text;
        entry.pre = pre2;
        entry.after = "";
        entry.lastText = target;
        setComposerText(fullText(entry));
        return true;
    }

    function syncFinalText(draft, entry) {
        const finalText = String(draft.text || "");
        if (entry.takenOver) {
            entry.doneApplied = true;
            return true;
        }
        if (!canTouchForDraft(draft)) return false;
        const text = composerText();

        if (entry.lastText) {
            const loc = locate(entry, text);
            if (loc.ok) {
                if (loc.adopt) {
                    entry.before = text.slice(0, loc.start);
                    entry.pre = "";
                    entry.after = text.slice(loc.end);
                }
                if (text.slice(loc.start, loc.end) !== entry.lastText) {
                    entry.takenOver = true;
                    entry.doneApplied = true;
                    return true;
                }
                if (finalText) {
                    entry.lastText = finalText;
                    const next = fullText(entry);
                    if (next !== text) setComposerText(next);
                } else {
                    entry.lastText = "";
                    const next = entry.before + entry.after;
                    if (next !== text) setComposerText(next);
                }
                entry.doneApplied = true;
                return true;
            }
            if (loc.edited) {
                entry.takenOver = true;
                entry.doneApplied = true;
                return true;
            }
            if (finalText) {
                const idx = text.indexOf(finalText);
                if (idx >= 0) {
                    entry.before = text.slice(0, idx);
                    entry.pre = "";
                    entry.after = text.slice(idx + finalText.length);
                    entry.lastText = finalText;
                    entry.doneApplied = true;
                    return true;
                }
            }
            if (text.trim().length === 0) {
                if (finalText) {
                    entry.before = text;
                    entry.pre = "";
                    entry.after = "";
                    entry.lastText = finalText;
                    setComposerText(fullText(entry));
                }
                entry.doneApplied = true;
                return true;
            }
            entry.takenOver = true;
            entry.doneApplied = true;
            return true;
        }

        if (finalText) {
            if (entry.preBoot && text.includes(finalText)) {
                entry.lastText = finalText;
                entry.doneApplied = true;
                return true;
            }
            const pre = needSpaceBefore(text, finalText) ? " " : "";
            entry.before = text;
            entry.pre = pre;
            entry.after = "";
            entry.lastText = finalText;
            setComposerText(fullText(entry));
        }
        entry.doneApplied = true;
        return true;
    }

    function discardDraftText(draft, entry) {
        if (entry.takenOver) {
            entry.lastText = "";
            return true;
        }
        if (!canTouchForDraft(draft)) {
            entry.lastText = "";
            return true;
        }
        const text = composerText();
        if (entry.lastText) {
            const loc = locate(entry, text);
            if (loc.ok) {
                if (loc.adopt) {
                    entry.before = text.slice(0, loc.start);
                    entry.pre = "";
                    entry.after = text.slice(loc.end);
                }
                if (text.slice(loc.start, loc.end) !== entry.lastText) {
                    entry.takenOver = true;
                    return true;
                }
                entry.lastText = "";
                const next = entry.before + entry.after;
                if (next !== text) setComposerText(next);
                return true;
            }
            if (loc.edited) {
                entry.takenOver = true;
                return true;
            }
        }
        entry.lastText = "";
        return true;
    }

    function syncDrafts(drafts) {
        try {
            const list = Array.isArray(drafts) ? drafts : [];
            const seen = new Set();
            const ordered = list
                .filter((d) => d && typeof d === "object" && d.id)
                .slice()
                .sort((a, b) => Number(a.created_at || 0) - Number(b.created_at || 0));
            for (const draft of ordered) {
                const id = String(draft.id);
                seen.add(id);
                const phase = String(draft.phase || "recording");
                let entry = draftRuntime.get(id);
                if (!entry) {
                    const created = Number(draft.created_at || 0);
                    const terminal = phase !== "recording" && phase !== "transcribing";
                    if (terminal && created && created < pluginStartedAt - 0.5) {
                        draftRuntime.set(id, { skipped: true, doneApplied: true });
                        continue;
                    }
                    entry = newEntry(id, created > 0 && created < pluginStartedAt);
                    draftRuntime.set(id, entry);
                }
                if (entry.skipped) continue;
                if (phase === "recording" || phase === "transcribing") {
                    if (String(draft.text || "")) syncLiveText(draft, entry);
                } else if (phase === "done") {
                    if (!entry.doneApplied) syncFinalText(draft, entry);
                } else if (phase === "cancelled" || phase === "empty") {
                    discardDraftText(draft, entry);
                    entry.doneApplied = true;
                } else if (phase === "error") {
                    entry.doneApplied = true;
                }
            }
            for (const id of Array.from(draftRuntime.keys())) {
                if (!seen.has(id)) draftRuntime.delete(id);
            }
        } catch (_) {
            // Never let composer mirroring break status polling.
        }
    }

    function parseBody(res) {
        if (!res) return null;
        let data = res.json;
        if (data == null && res.text) {
            try {
                data = JSON.parse(res.text);
            } catch (_) {}
        }
        return data && typeof data === "object" ? data : null;
    }

    async function pollOnce() {
        if (stopped || inFlight) return false;
        inFlight = true;
        try {
            const res = await Http.FetchAsync({
                url: BASE + "/status",
                method: "GET",
                timeout: FETCH_TIMEOUT_S,
            });
            if (stopped) return false;
            if (!res || !res.ok) {
                markOffline();
                return false;
            }
            const data = parseBody(res);
            if (!data) {
                markOffline();
                return false;
            }
            const next = normalizeState(data);
            if (stopped) return false;
            syncDrafts(next.drafts);
            setState(next);
            return true;
        } catch (_) {
            markOffline();
            return false;
        } finally {
            inFlight = false;
        }
    }

    async function loop() {
        if (stopped) return;
        await pollOnce();
        if (!stopped) timer = setTimeout(loop, POLL_MS);
    }

    ctx.Disposing.Connect(() => {
        stopped = true;
        if (timer != null) {
            clearTimeout(timer);
            timer = null;
        }
    });

    if (Sessions && Sessions.RoutedChanged) {
        Sessions.RoutedChanged.Connect(() => {
            if (!stopped) pollOnce();
        });
    }

    function resolveTarget(sid, propsDir) {
        let session = null;
        try {
            const routed = Sessions.Routed();
            if (sid && routed && routed.id === sid) session = routed;
            if (sid && !session) session = Sessions.Get(sid);
        } catch (_) {}
        let dir = (session && session.directory) || propsDir || "";
        if (!dir) {
            try {
                const routed = Sessions.Routed();
                if (routed && routed.directory) dir = routed.directory;
            } catch (_) {}
        }
        return { sid: sid || "", dir: String(dir || "") };
    }

    async function toggle(sid, propsDir) {
        const key = sid || "default";
        if (stopped || pendingKey !== "") return;
        pendingKey = key;
        changed.Fire();
        const target = resolveTarget(sid, propsDir);
        try {
            const res = await Http.FetchAsync({
                url: BASE + "/action",
                method: "POST",
                json: {
                    action: "toggle",
                    session_id: target.sid,
                    project_dir: target.dir,
                    directory: target.dir,
                },
                timeout: ACTION_TIMEOUT_S,
            });
            if (stopped) return;
            if (!res || !res.ok) {
                if (!res || res.status === 0) markOffline();
                else pollOnce();
                return;
            }
            const data = parseBody(res);
            if (data && data.state) {
                const next = normalizeState(data.state);
                syncDrafts(next.drafts);
                setState(next);
            } else {
                pollOnce();
            }
        } catch (_) {
            markOffline();
        } finally {
            if (pendingKey === key) {
                pendingKey = "";
                if (!stopped) changed.Fire();
            }
        }
    }

    function decide(sid, propsDir) {
        const cur = current;
        const busy = pendingKey !== "";
        const recording = sameSession(cur.recording, sid);
        const job = !!sid && cur.jobs.some((j) => String(j.session_id || "") === sid);
        const draft = latestDraftFor(cur, sid);
        const draftPhase = draft ? String(draft.phase || "") : "";
        const last = freshLast(cur, sid);

        let label = "Voice";
        let icon = "waveform";
        let tone;
        let title = "Record a voice draft for this session";
        let click = "toggle";

        if (!cur.checked) {
            title = "Connecting to voice mode...";
        } else if (!cur.online) {
            icon = "outline-audio";
            tone = "warning";
            title =
                "Voice mode daemon is not reachable on 127.0.0.1:" +
                PORT +
                ". Run start-voice-mode.cmd, then click to retry.";
            click = "retry";
        } else if (recording) {
            label = busy ? "Stopping..." : "Recording...";
            icon = "stop";
            tone = "danger";
            title =
                "Recording for this session. Click to stop and drop the final transcript into the composer.";
        } else if (
            (draft && draftPhase === "transcribing" && draftAge(draft) <= 30) ||
            job
        ) {
            label = "Transcribing...";
            icon = "waveform";
            tone = "warning";
            title = "Transcribing your recording. The final transcript will replace the draft in the composer.";
            click = "none";
        } else if (cur.recording) {
            label = "Mic busy";
            icon = "outline-audio";
            tone = "warning";
            title = "Another session is recording. Click to stop that and record here.";
        } else if (draft && draftPhase === "done" && draftAge(draft) <= DONE_VISIBLE_MS / 1000) {
            label = "Draft ready";
            icon = "circle-check";
            tone = "success";
            title = "Transcript inserted into the composer as an editable draft. Edit it, then press Send.";
        } else if (draft && draftPhase === "cancelled" && draftAge(draft) <= PROBLEM_VISIBLE_MS / 1000) {
            label = "Cancelled";
            icon = "circle-x";
            tone = "warning";
            title = "Recording cancelled; the voice draft was removed. Click to record again.";
        } else if (draft && draftPhase === "empty" && draftAge(draft) <= PROBLEM_VISIBLE_MS / 1000) {
            label = "No speech";
            icon = "circle-x";
            tone = "warning";
            title = "No speech captured; nothing was inserted. Click to record again.";
        } else if (draft && draftPhase === "error" && draftAge(draft) <= PROBLEM_VISIBLE_MS / 1000) {
            label = "Voice error";
            icon = "circle-exclamation";
            tone = "danger";
            title =
                (draft.error ? String(draft.error).slice(0, 200) : "Voice request failed") +
                ". Click to try again.";
        } else if (last && last.status === "sent") {
            label = "Sent";
            icon = "circle-check";
            tone = "success";
            title =
                "Transcript sent to this session" +
                (last.text ? ': "' + String(last.text).slice(0, 140) + '"' : "");
        } else if (last && last.status === "empty") {
            label = "No speech";
            icon = "circle-x";
            tone = "warning";
            title = "No speech captured; nothing was sent. Click to record again.";
        } else if (last && (last.status === "failed" || last.status === "error")) {
            label = last.status === "failed" ? "Send failed" : "Voice error";
            icon = "circle-exclamation";
            tone = "danger";
            title =
                (last.error ? String(last.error).slice(0, 200) : "Voice request failed") +
                ". Click to try again.";
        }

        return { label, icon, tone, title, click, busy, sid, propsDir };
    }

    ctx.AddComposerPill({
        id: "mic",
        order: 50,
        show(props) {
            const sid = String((props && props.sessionId) || "");
            const d = decide(sid, String((props && props.directory) || ""));
            const view = { label: d.label, icon: d.icon, title: d.title };
            if (d.tone) view.tone = d.tone;
            return view;
        },
        run(props) {
            const sid = String((props && props.sessionId) || "");
            const propsDir = String((props && props.directory) || "");
            const d = decide(sid, propsDir);
            if (d.click === "none" || d.busy) return;
            if (d.click === "retry") {
                task.spawn(async () => {
                    const ok = await pollOnce();
                    if (ok && !stopped && current.online) await toggle(sid, propsDir);
                });
                return;
            }
            task.spawn(async () => {
                await toggle(sid, propsDir);
            });
        },
    });

    loop();
});
