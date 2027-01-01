"use strict";

// Per-session mic button for OpenCode Desktop.
// Polls the local voice_mode daemon (127.0.0.1:47322) and toggles a manual
// recording targeted at the session that owns the composer pill. While the
// recording runs the daemon tracks the draft; once you stop, the final
// transcript is published in /status drafts and this plugin inserts it into
// the visible composer editor as an editable draft. Manual recordings never
// auto-send: the user edits the draft and submits it with the normal Send
// button. Continuous hands-free mode keeps its own auto-send bridge and is
// untouched here.

const { Plugin, ComposerPill } = require("@opencode/plugin/gui");

const PORT = 47322;
const BASE = "http://127.0.0.1:" + PORT;
const POLL_MS = 300;
const FETCH_TIMEOUT_MS = 1500;
const ACTION_TIMEOUT_MS = 10000;
const SENT_VISIBLE_MS = 3500;
const DONE_VISIBLE_MS = 4000;
const PROBLEM_VISIBLE_MS = 5000;
const EDITOR_SELECTOR = '[data-component="composer-editor"]';
const RUNTIME_MEM_KEY = "oc-voice-draft-runtime-v1";
const RUNTIME_MEM_MAX = 48;
const OWNED_MARK = "__ocVoiceDraftMark";

// Survives a plugin remount within the same window so a live draft that was
// already mirrored into the composer is adopted, never inserted twice.
function loadRuntimeMemory() {
  try {
    const raw = window.sessionStorage.getItem(RUNTIME_MEM_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return parsed;
  } catch (_) {
    return {};
  }
}

function saveRuntimeMemory(memory) {
  try {
    const keys = Object.keys(memory).sort();
    while (keys.length > RUNTIME_MEM_MAX) delete memory[keys.shift()];
    window.sessionStorage.setItem(RUNTIME_MEM_KEY, JSON.stringify(memory));
  } catch (_) {}
}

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

function sessionIdOf(input) {
  try {
    return String((input && input.session && input.session.id) || "");
  } catch (_) {
    return "";
  }
}

function projectDirOf(session) {
  try {
    if (session && session.project && session.project.worktree) return String(session.project.worktree);
    if (session && session.listedProject && session.listedProject.worktree) return String(session.listedProject.worktree);
    if (session && session.directory) return String(session.directory);
  } catch (_) {}
  return "";
}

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

function currentRouteSessionId() {
  try {
    const loc = window.location;
    for (const value of [loc.pathname, loc.hash, loc.search, loc.href]) {
      const match = extractSessionFromText(value);
      if (match) return match;
    }
  } catch (_) {}
  return "";
}

function extractSessionFromText(value) {
  if (!value) return "";
  const match = /\/session\/([^/?#]+)/.exec(String(value));
  if (!match) return "";
  try {
    return decodeURIComponent(match[1]);
  } catch (_) {
    return match[1];
  }
}

// ---------- composer DOM mirroring ----------

function editorVisible(el) {
  if (!(el instanceof HTMLElement) || !el.isConnected) return false;
  if (el.getAttribute("contenteditable") === "false") return false;
  if (el.disabled) return false;
  const rects = typeof el.getClientRects === "function" ? el.getClientRects() : [];
  if (rects && rects.length > 0) return true;
  return (el.offsetWidth || 0) > 0 && (el.offsetHeight || 0) > 0;
}

function visibleEditors() {
  let nodes;
  try {
    nodes = Array.from(document.querySelectorAll(EDITOR_SELECTOR));
  } catch (_) {
    return [];
  }
  return nodes.filter(editorVisible);
}

function pickEditor(draft) {
  const list = visibleEditors();
  if (!list.length) return null;
  const routeSid = currentRouteSessionId();
  const sid = String((draft && draft.session_id) || "");
  // Only hold a draft back when the visible route proves we are on a
  // different session. Memory/hash routed windows may expose no session id
  // in location; then the single visible composer is the active one.
  if (routeSid && sid && routeSid !== sid) return null;
  const active = document.activeElement;
  const focused = list.find((el) => el === active || (active && el.contains(active)));
  if (focused) return focused;
  const docked = list.filter((el) => el.closest('[data-component="session-composer-dock"]'));
  if (docked.length) return docked[docked.length - 1];
  const fresh = list.filter((el) => el.closest('[data-slot="new-session-composer"]'));
  if (fresh.length) return fresh[fresh.length - 1];
  return list[list.length - 1];
}

function dispatchEditorInput(editor, data) {
  let ev;
  try {
    ev = new InputEvent("input", {
      bubbles: true,
      inputType: "insertText",
      data: data || null,
    });
  } catch (_) {
    ev = new Event("input", { bubbles: true });
  }
  editor.dispatchEvent(ev);
}

// Snapshot the caret/selection only when it lives inside the composer. The
// plugin never moves focus or creates a selection; this just lets a DOM write
// put the user's own caret back exactly where it was.
function snapshotSelection(editor) {
  if (document.activeElement !== editor) return null;
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount) return null;
  const ranges = [];
  for (let i = 0; i < sel.rangeCount; i++) {
    const range = sel.getRangeAt(i);
    if (!editor.contains(range.startContainer) || !editor.contains(range.endContainer)) return null;
    ranges.push(range.cloneRange());
  }
  return { ranges };
}

function restoreSelection(editor, snap) {
  if (!snap || document.activeElement !== editor) return;
  const sel = window.getSelection();
  if (!sel) return;
  for (const range of snap.ranges) {
    if (!range.startContainer.isConnected || !range.endContainer.isConnected) return;
    if (!editor.contains(range.startContainer) || !editor.contains(range.endContainer)) return;
  }
  try {
    sel.removeAllRanges();
    for (const range of snap.ranges) sel.addRange(range);
  } catch (_) {}
}

function withPreservedSelection(editor, mutate) {
  const snap = snapshotSelection(editor);
  const result = mutate();
  restoreSelection(editor, snap);
  return result;
}

function appendOwnedText(editor, text, entry) {
  const existing = editor.textContent || "";
  const needBefore = existing.length > 0 && !/\s$/.test(existing) && !/^\s/.test(text);
  const pre = needBefore ? document.createTextNode(" ") : null;
  const node = document.createTextNode(text);
  const post = null;
  entry.pre = pre;
  entry.node = node;
  entry.post = post;
  entry.lastText = text;
  if (entry.id) markOwnedNode(node, entry, text);
  if (pre) editor.appendChild(pre);
  editor.appendChild(node);
  return true;
}

function collectTextNodes(editor) {
  const nodes = [];
  try {
    const walker = document.createTreeWalker(editor, NodeFilter.SHOW_TEXT);
    let cur;
    while ((cur = walker.nextNode())) nodes.push(cur);
  } catch (_) {}
  return nodes;
}

function globalRangeFor(editor, start, end) {
  const nodes = collectTextNodes(editor);
  let pos = 0;
  let startNode = null;
  let startOffset = 0;
  let endNode = null;
  let endOffset = 0;
  for (const node of nodes) {
    const len = (node.nodeValue || "").length;
    const next = pos + len;
    if (!startNode && start >= pos && start < next) {
      startNode = node;
      startOffset = start - pos;
    }
    if (end > pos && end <= next) {
      endNode = node;
      endOffset = end - pos;
      break;
    }
    pos = next;
  }
  if (!startNode || !endNode) return null;
  if (startNode === endNode && startOffset === endOffset) return null;
  try {
    const range = document.createRange();
    range.setStart(startNode, startOffset);
    range.setEnd(endNode, endOffset);
    return range;
  } catch (_) {
    return null;
  }
}

// Replaces text spanning one or more text nodes with a single owned node.
// Refuses ranges that contain element nodes (mentions, line breaks) so the
// composer structure is never flattened.
function replaceGlobalRange(editor, start, end, replacement) {
  const range = globalRangeFor(editor, start, end);
  if (!range) return null;
  try {
    const probe = range.cloneContents();
    if (probe.querySelector && probe.querySelector("*")) return null;
    range.deleteContents();
    const node = document.createTextNode(replacement);
    range.insertNode(node);
    for (const leftover of collectTextNodes(editor)) {
      if (!leftover.nodeValue && leftover.parentNode) leftover.parentNode.removeChild(leftover);
    }
    return { pre: null, node, post: null };
  } catch (_) {
    return null;
  }
}

// Finds the previous plugin instance's live partial at the end of the
// composer after a plugin remount. Partial transcripts only grow or revise
// their tail, so the word-aligned suffix that best matches the start of the
// new target is taken as the old slice and replaced wholesale.
function adoptLiveTail(editor, existing, target) {
  if (!existing || !target) return null;
  let bestStart = -1;
  let bestLen = 0;
  const limit = Math.min(existing.length, 4000);
  for (let start = 0; start <= limit - 3; start++) {
    if (start > 0 && !/[\s\u200b\n]/.test(existing[start - 1])) continue;
    // An old partial is never longer than the revised target; a longer suffix
    // means the user typed after it, so leave the composer alone.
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
  return replaceGlobalRange(editor, bestStart, existing.length, target);
}

function adoptOwnedText(editor, oldText) {
  if (!oldText) return null;
  const nodes = collectTextNodes(editor);
  for (const current of nodes) {
    const value = current.nodeValue || "";
    if (value === oldText) return { pre: null, node: current, post: null };
    const idx = value.indexOf(oldText);
    if (idx < 0) continue;
    try {
      delete current[OWNED_MARK];
    } catch (_) {}
    const tail = current.splitText(idx);
    if (current.nodeValue) {
      // Keep the prefix text and its node intact.
    } else if (current.parentNode) {
      current.parentNode.removeChild(current);
    }
    const rest = tail.splitText(oldText.length);
    let post = null;
    if (rest.nodeValue) {
      post = rest;
    } else if (rest.parentNode) {
      rest.parentNode.removeChild(rest);
    }
    return { pre: null, node: tail, post };
  }
  let joined = "";
  for (const node of nodes) joined += node.nodeValue || "";
  const idx = joined.indexOf(oldText);
  if (idx < 0) return null;
  return replaceGlobalRange(editor, idx, idx + oldText.length, oldText);
}

function removeOwnedText(editor, entry, dispatch) {
  const snap = snapshotSelection(editor);
  let changed = false;
  for (const key of ["pre", "node", "post"]) {
    const node = entry[key];
    if (node && node.parentNode) {
      node.parentNode.removeChild(node);
      changed = true;
    }
  }
  entry.pre = null;
  entry.node = null;
  entry.post = null;
  if (changed && dispatch) dispatchEditorInput(editor, "");
  restoreSelection(editor, snap);
  return changed;
}

function markOwnedNode(node, entry, text) {
  if (!node || !entry || !entry.id) return;
  try {
    node[OWNED_MARK] = { id: entry.id, text: String(text || "") };
  } catch (_) {}
  // Only the active slice may carry this draft's mark; clear stale markers
  // left on split prefixes or earlier adopted nodes.
  let editor = node.parentNode;
  while (editor && !(editor.nodeType === 1 && editor.getAttribute && editor.getAttribute("data-component") === "composer-editor")) {
    editor = editor.parentNode;
  }
  if (!editor) return;
  for (const other of collectTextNodes(editor)) {
    if (other === node) continue;
    try {
      const mark = other[OWNED_MARK];
      if (mark && mark.id === entry.id) delete other[OWNED_MARK];
    } catch (_) {}
  }
}

function adoptMarkedNode(editor, entry) {
  if (!entry || !entry.id) return null;
  for (const node of collectTextNodes(editor)) {
    let mark;
    try {
      mark = node[OWNED_MARK];
    } catch (_) {
      continue;
    }
    if (!mark || mark.id !== entry.id) continue;
    const current = node.nodeValue || "";
    if (current !== String(mark.text || "")) return { edited: true };
    return { node, text: current };
  }
  return null;
}

function resolveEditor(draft, entry) {
  const current = entry.editor;
  if (current && current.isConnected && editorVisible(current)) return current;
  const picked = pickEditor(draft);
  if (picked) entry.editor = picked;
  return picked;
}

function hasLiveOwnedNode(entry, editor) {
  return !!(entry.node && entry.node.isConnected && editor.contains(entry.node));
}

function syncLiveText(draft, entry) {
  const target = String(draft.text || "");
  if (entry.takenOver) return true;
  if (!target) return true;
  const editor = resolveEditor(draft, entry);
  if (!editor) return false;

  if (!hasLiveOwnedNode(entry, editor)) {
    const marked = adoptMarkedNode(editor, entry);
    if (marked && marked.edited) {
      entry.takenOver = true;
      return true;
    }
    if (marked && marked.node) {
      entry.pre = null;
      entry.node = marked.node;
      entry.post = null;
      if (!entry.lastText) entry.lastText = marked.text;
    }
  }

  if (hasLiveOwnedNode(entry, editor)) {
    const current = entry.node.nodeValue || "";
    if (current !== entry.lastText) {
      // The user edited inside the owned slice; hand it over to them.
      entry.takenOver = true;
      return true;
    }
    if (current !== target) {
      withPreservedSelection(editor, () => {
        entry.node.nodeValue = target;
        entry.lastText = target;
        dispatchEditorInput(editor, target);
      });
    }
    markOwnedNode(entry.node, entry, target);
    return true;
  }

  const existing = editor.textContent || "";
  const hadText = String(entry.lastText || "");

  // After an app re-render or a plugin remount the owned node is gone while
  // the text is still in the composer. Re-acquire that slice instead of
  // appending a second copy. A brand-new draft never re-acquires: text that
  // was already in the composer belongs to the user.
  let adopted = null;
  if (hadText || entry.preBoot) {
    if (hadText) adopted = adoptOwnedText(editor, hadText);
    if (!adopted && target && existing.includes(target)) adopted = adoptOwnedText(editor, target);
    if (!adopted && !hadText && target) adopted = adoptLiveTail(editor, existing, target);
  }
  if (adopted && adopted.node) {
    entry.pre = adopted.pre;
    entry.node = adopted.node;
    entry.post = adopted.post;
    if (adopted.node.nodeValue !== target) {
      withPreservedSelection(editor, () => {
        adopted.node.nodeValue = target;
        dispatchEditorInput(editor, target);
      });
    }
    markOwnedNode(entry.node, entry, target);
    entry.lastText = target;
    return true;
  }

  if (hadText) {
    if (entry.trustedEdit || existing.trim().length > 0) {
      // Our slice vanished because the user changed, replaced or removed it.
      entry.takenOver = true;
      return true;
    }
    // Editor is empty; the app dropped the slice, so re-insert below.
  }

  withPreservedSelection(editor, () => {
    appendOwnedText(editor, target, entry);
    dispatchEditorInput(editor, target);
  });
  return true;
}

function syncFinalText(draft, entry) {
  const finalText = String(draft.text || "");
  if (entry.takenOver) {
    entry.doneApplied = true;
    return true;
  }
  const editor = resolveEditor(draft, entry);
  if (!editor) return false;

  if (!hasLiveOwnedNode(entry, editor)) {
    const marked = adoptMarkedNode(editor, entry);
    if (marked && marked.edited) {
      entry.takenOver = true;
      entry.doneApplied = true;
      return true;
    }
    if (marked && marked.node) {
      entry.pre = null;
      entry.node = marked.node;
      entry.post = null;
      if (!entry.lastText) entry.lastText = marked.text;
    }
  }

  if (hasLiveOwnedNode(entry, editor)) {
    const current = entry.node.nodeValue || "";
    if (current !== entry.lastText) {
      entry.takenOver = true;
      entry.doneApplied = true;
      return true;
    }
    if (finalText) {
      if (current !== finalText) {
        withPreservedSelection(editor, () => {
          entry.node.nodeValue = finalText;
          entry.lastText = finalText;
          dispatchEditorInput(editor, finalText);
        });
      }
      markOwnedNode(entry.node, entry, finalText);
    } else {
      removeOwnedText(editor, entry, true);
      entry.lastText = "";
    }
    entry.doneApplied = true;
    return true;
  }

  if (entry.lastText) {
    let adopted = adoptOwnedText(editor, entry.lastText);
    if (!adopted && finalText) adopted = adoptOwnedText(editor, finalText);
    if (adopted) {
      entry.pre = adopted.pre;
      entry.node = adopted.node;
      entry.post = adopted.post;
      if (finalText) {
        if (adopted.node.nodeValue !== finalText) {
          withPreservedSelection(editor, () => {
            adopted.node.nodeValue = finalText;
            dispatchEditorInput(editor, finalText);
          });
        }
        entry.lastText = finalText;
        markOwnedNode(entry.node, entry, finalText);
      } else {
        removeOwnedText(editor, entry, true);
        entry.lastText = "";
      }
      entry.doneApplied = true;
      return true;
    }
    const existing = editor.textContent || "";
    if (finalText && !entry.trustedEdit && existing.trim().length === 0) {
      withPreservedSelection(editor, () => {
        appendOwnedText(editor, finalText, entry);
        dispatchEditorInput(editor, finalText);
      });
      entry.doneApplied = true;
      return true;
    }
    // User edited/removed the partial (or submitted it); never resurrect.
    entry.takenOver = true;
    entry.doneApplied = true;
    return true;
  }

  if (finalText) {
    const existing = editor.textContent || "";
    if (entry.preBoot && existing.includes(finalText)) {
      entry.lastText = finalText;
      entry.doneApplied = true;
      return true;
    }
    withPreservedSelection(editor, () => {
      appendOwnedText(editor, finalText, entry);
      dispatchEditorInput(editor, finalText);
    });
  }
  entry.doneApplied = true;
  return true;
}

function discardDraftText(draft, entry) {
  if (entry.takenOver) {
    entry.lastText = "";
    return true;
  }
  const editor = resolveEditor(draft, entry);
  if (!editor) {
    entry.lastText = "";
    return true;
  }
  if (!hasLiveOwnedNode(entry, editor)) {
    const marked = adoptMarkedNode(editor, entry);
    if (marked && marked.edited) {
      entry.takenOver = true;
      entry.lastText = "";
      return true;
    }
    if (marked && marked.node) {
      entry.pre = null;
      entry.node = marked.node;
      entry.post = null;
      if (!entry.lastText) entry.lastText = marked.text;
    }
  }
  if (hasLiveOwnedNode(entry, editor)) {
    if ((entry.node.nodeValue || "") !== entry.lastText) {
      entry.takenOver = true;
      return true;
    }
    removeOwnedText(editor, entry, true);
    entry.lastText = "";
    return true;
  }
  const hadText = String(entry.lastText || "");
  if (hadText) {
    const adopted = adoptOwnedText(editor, hadText);
    if (adopted && adopted.node) {
      entry.pre = adopted.pre;
      entry.node = adopted.node;
      entry.post = adopted.post;
      if (adopted.node.nodeValue === hadText) {
        removeOwnedText(editor, entry, true);
      } else {
        entry.takenOver = true;
      }
    }
  }
  entry.lastText = "";
  return true;
}

function newEntry(id, preBoot) {
  return {
    id: String(id || ""),
    editor: null,
    pre: null,
    node: null,
    post: null,
    lastText: "",
    takenOver: false,
    doneApplied: false,
    trustedEdit: false,
    preBoot: !!preBoot,
  };
}

module.exports = Plugin.define({
  setup(ctx) {
    // solid-js is a window-only shared module; require it inside setup so the
    // main-process evaluation of this bundle never touches it.
    const { createSignal, onCleanup } = require("solid-js");
    const [state, setState] = createSignal(EMPTY_STATE);
    const [pending, setPending] = createSignal("");

    let stopped = false;
    let timer = null;
    let pollAbort = null;
    const pluginStartedAt = Date.now() / 1000;
    const draftRuntime = new Map();
    const runtimeMemory = loadRuntimeMemory();
    let runtimeMemorySaved = "";
    const persistRuntimeMemory = () => {
      try {
        const serialized = JSON.stringify(runtimeMemory);
        if (serialized === runtimeMemorySaved) return;
        runtimeMemorySaved = serialized;
        saveRuntimeMemory(runtimeMemory);
      } catch (_) {}
    };

    // Track real user edits inside the owned slice so we hand it over instead
    // of fighting the user. Our own programmatic input events are untrusted.
    const onTrustedInput = (ev) => {
      if (!ev || !ev.isTrusted) return;
      const target = ev.target;
      Promise.resolve().then(() => {
        for (const entry of draftRuntime.values()) {
          if (!entry || entry.skipped || entry.takenOver || !entry.lastText) continue;
          const editor = entry.editor;
          if (!editor || !target || !(editor === target || (target instanceof Node && editor.contains(target)))) continue;
          if (!(editor.textContent || "").includes(entry.lastText)) entry.trustedEdit = true;
        }
      });
    };
    document.addEventListener("input", onTrustedInput, true);

    const syncDrafts = (drafts) => {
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
            const stored = runtimeMemory[id];
            if (terminal && !stored && created && created < pluginStartedAt - 0.5) {
              draftRuntime.set(id, { skipped: true, doneApplied: true });
              continue;
            }
            // Drafts that predate this instance may already have a partial in
            // the composer left behind by the previous plugin instance.
            entry = newEntry(id, !stored && created > 0 && created < pluginStartedAt);
            if (stored && typeof stored === "object") {
              entry.lastText = String(stored.t || "");
              entry.takenOver = !!stored.o;
              entry.doneApplied = !!stored.d;
            }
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
          if (!seen.has(id)) {
            draftRuntime.delete(id);
            delete runtimeMemory[id];
          }
        }
        for (const [id, entry] of draftRuntime) {
          if (!seen.has(id) || entry.skipped) continue;
          const prev = runtimeMemory[id];
          const next = {
            t: String(entry.lastText || ""),
            o: entry.takenOver ? 1 : 0,
            d: entry.doneApplied ? 1 : 0,
          };
          if (!prev || prev.t !== next.t || prev.o !== next.o || prev.d !== next.d) {
            runtimeMemory[id] = next;
          }
        }
        for (const id of Object.keys(runtimeMemory)) {
          if (!seen.has(id) && !draftRuntime.has(id)) delete runtimeMemory[id];
        }
        persistRuntimeMemory();
      } catch (_) {
        // Never let DOM mirroring break status polling.
      }
    };

    const markOffline = () => {
      if (!stopped) setState(OFFLINE_STATE);
    };

    const poll = async () => {
      const ctrl = new AbortController();
      pollAbort = ctrl;
      const timeout = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
      try {
        const res = await fetch(BASE + "/status", { cache: "no-store", signal: ctrl.signal });
        if (!res.ok) throw new Error("status " + res.status);
        const data = await res.json();
        if (stopped) return;
        const next = normalizeState(data);
        syncDrafts(next.drafts);
        setState(next);
        return true;
      } catch (_) {
        markOffline();
        return false;
      } finally {
        clearTimeout(timeout);
        if (pollAbort === ctrl) pollAbort = null;
      }
    };

    const loop = () => {
      if (stopped) return;
      void poll().finally(() => {
        if (!stopped) timer = setTimeout(loop, POLL_MS);
      });
    };
    loop();

    onCleanup(() => {
      stopped = true;
      if (timer) clearTimeout(timer);
      if (pollAbort) pollAbort.abort();
      document.removeEventListener("input", onTrustedInput, true);
    });

    const toggle = async (sid, session) => {
      if (stopped || pending()) return;
      setPending(sid || "default");
      const ctrl = new AbortController();
      const timeout = setTimeout(() => ctrl.abort(), ACTION_TIMEOUT_MS);
      try {
        // text/plain keeps this a CORS "simple request" so the browser skips
        // the preflight round trip on every click.
        const res = await fetch(BASE + "/action", {
          method: "POST",
          headers: { "Content-Type": "text/plain;charset=UTF-8" },
          cache: "no-store",
          body: JSON.stringify({
            action: "toggle",
            session_id: sid,
            project_dir: projectDirOf(session),
            directory: (session && session.directory) || "",
          }),
          signal: ctrl.signal,
        });
        const data = await res.json();
        if (stopped) return;
        if (data && data.state) {
          const next = normalizeState(data.state);
          syncDrafts(next.drafts);
          setState(next);
        } else {
          void poll();
        }
      } catch (_) {
        markOffline();
      } finally {
        clearTimeout(timeout);
        if (!stopped) setPending("");
      }
    };

    ctx.add(ComposerPill, {
      id: "mic",
      order: 50,
      show(input) {
        const current = state();
        const sid = sessionIdOf(input);
        const session = input && input.session;
        const busy = pending() !== "";
        const recording = sameSession(current.recording, sid);
        const job = !!sid && current.jobs.some((j) => String(j.session_id || "") === sid);
        const draft = latestDraftFor(current, sid);
        const draftPhase = draft ? String(draft.phase || "") : "";
        const last = freshLast(current, sid);

        let label = "Voice";
        let icon = "waveform";
        let tone;
        let title = "Record a voice draft for this session";
        let click = "toggle";

        if (!current.checked) {
          title = "Connecting to voice mode...";
        } else if (!current.online) {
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
        } else if (current.recording) {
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

        return {
          label,
          icon,
          tone,
          title,
          run() {
            if (click === "none" || busy) return;
            if (click === "retry") {
              void (async () => {
                const ok = await poll();
                if (ok && !stopped && state().online) await toggle(sid, session);
              })();
              return;
            }
            void toggle(sid, session);
          },
        };
      },
    });
  },
});
