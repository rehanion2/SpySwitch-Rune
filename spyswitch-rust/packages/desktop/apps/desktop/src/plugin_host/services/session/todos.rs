//! `Sessions.Todos`: the latest completed `todowrite` plan for a session, read from the loaded
//! transcript (or a peer window's snapshot) instead of fetching and decoding message pages.
//!
//! The active path keeps a bounded MRU cache of parsed plans per `(app, session)` and refreshes
//! incrementally from `TranscriptEdits` versions so streaming text deltas never rescan a long
//! transcript or re-decompress the latest `todowrite` input.

use std::cell::RefCell;
use std::collections::HashSet;
use std::hash::{Hash, Hasher};
use std::rc::Rc;

use opencode_kit::model::{Message, Part, SessionInfo, ToolPart, ToolStatus, Transcript};
use opencode_plugin_runtime::bindings::Encoded;
use opencode_plugin_spec as spec;
use serde_json::Value;

use super::SessionsHost;
use crate::App;
use crate::plugin_host::cx::{self, Dep};
use crate::plugin_host::services::{HostCtx, JsResult, with_app};

/// Tool name whose latest completed input is the session plan.
const TODO_TOOL: &str = "todowrite";
/// Maximum sessions retained in the per-window MRU todo-plan cache.
const TODOS_CACHE_CAP: usize = 16;
/// Maximum approximate heap bytes retained across all cached todo plans.
const TODOS_MAX_BYTES: usize = 256 * 1024;

/// Identity of the cold-chunk vector: any pack, unpack, prepend, or clear changes it.
type ColdStamp = (usize, usize, u64, usize, u64);

fn cold_stamp(t: &Transcript) -> ColdStamp {
    let chunks = t.cold_chunks();
    match (chunks.first(), chunks.last()) {
        (Some(first), Some(last)) => {
            (chunks.len(), first.ptr_id(), first.raw_hash(), last.ptr_id(), last.raw_hash())
        }
        _ => (0, 0, 0, 0, 0),
    }
}

struct CachedTodos {
    app_addr: usize,
    cell: u64,
    session: String,
    summary_ver: u64,
    all_ver: u64,
    visible_len: usize,
    revert: Option<String>,
    todos: Rc<[spec::SessionTodo]>,
    /// Hot message index of the latest completed `todowrite` call when the plan comes from the
    /// hot tail; `None` when it comes from cold chunks or no plan exists.
    at: Option<usize>,
    /// Cold-chunk stamp when `todos` was last resolved against cold history.
    cold_stamp: ColdStamp,
    /// `(tool_call_id, input_hash)` of the cached `todowrite` call so unrelated edits never
    /// re-decompress or re-parse `tool.payload.input()`.
    tool_key: Option<(Box<str>, u64)>,
}

impl CachedTodos {
    fn apply_tool(&mut self, at: Option<usize>, tool: Option<&ToolPart>) {
        match tool {
            Some(tool) => {
                let input_hash = tool.payload.summary().input.input_hash;
                let same_tool = self
                    .tool_key
                    .as_ref()
                    .is_some_and(|(cid, ch)| *cid == tool.id && *ch == input_hash);
                self.at = at;
                if !same_tool {
                    let parsed = parse(&tool.payload.input());
                    self.todos = if parsed.is_empty() {
                        empty_todos()
                    } else {
                        Rc::from(parsed)
                    };
                    self.tool_key = Some((tool.id.clone(), input_hash));
                }
            }
            None => {
                self.todos = empty_todos();
                self.at = None;
                self.tool_key = None;
            }
        }
    }

    /// Resolves the plan from cold history when the hot tail has no completed `todowrite`.
    fn apply_cold(&mut self, t: &Transcript) {
        let tool = t.latest_cold_tool(TODO_TOOL);
        self.apply_tool(None, tool.as_ref());
    }

    /// Full lookup: latest hot `todowrite`, else latest cold one (metadata-skipped to one decode).
    /// `cold_changed` forces cold resolution; when cold history is unchanged and the cached plan
    /// already came from it (or there was none), only a new hot plan can supersede it.
    fn rescan(&mut self, t: &Transcript, visible: &[Message], cold_changed: bool) {
        if let Some((pos, tool)) = latest_plan_tool(visible, 0) {
            self.apply_tool(Some(pos), Some(tool));
        } else if cold_changed || self.at.is_some() || self.tool_key.is_none() {
            self.apply_cold(t);
        }
    }

    fn heap_bytes(&self) -> usize {
        let todos = self
            .todos
            .len()
            .saturating_mul(std::mem::size_of::<spec::SessionTodo>());
        let strings = self
            .todos
            .iter()
            .fold(0usize, |a, t| a.saturating_add(t.content.capacity()));
        self.session
            .capacity()
            .saturating_add(self.revert.as_ref().map_or(0, String::capacity))
            .saturating_add(self.tool_key.as_ref().map_or(0, |(id, _)| id.len()))
            .saturating_add(todos)
            .saturating_add(strings)
    }
}

thread_local! {
    /// Bounded MRU cache of parsed todo plans, keyed by `(app_addr, transcript cell, session)`.
    static TODOS: RefCell<Vec<CachedTodos>> = const { RefCell::new(Vec::new()) };
    /// Shared empty plan for sessions with no completed `todowrite` call.
    static EMPTY_TODOS: Rc<[spec::SessionTodo]> = Rc::from([]);
}

fn empty_todos() -> Rc<[spec::SessionTodo]> {
    EMPTY_TODOS.with(Rc::clone)
}

fn trim_todos_budget(entries: &mut Vec<CachedTodos>) {
    let mut total = entries.iter().fold(0usize, |a, e| a.saturating_add(e.heap_bytes()));
    while entries.len() > TODOS_CACHE_CAP || (total > TODOS_MAX_BYTES && !entries.is_empty()) {
        let Some(evicted) = entries.pop() else { break };
        total = total.saturating_sub(evicted.heap_bytes());
    }
}

/// The latest completed `todowrite` call among `messages[from..]`: its message index and tool
/// part, without decompressing or materializing `tool.payload.input()`.
fn latest_plan_tool(messages: &[Message], from: usize) -> Option<(usize, &ToolPart)> {
    let slice = messages.get(from..)?;
    for (offset, m) in slice.iter().enumerate().rev() {
        let Message::Assistant(a) = m else { continue };
        for p in a.parts.iter().rev() {
            if let Part::Tool(t) = p
                && t.status == ToolStatus::Completed
                && t.name == "todowrite"
            {
                return Some((from + offset, t.as_ref()));
            }
        }
    }
    None
}

fn parse(input: &Value) -> Vec<spec::SessionTodo> {
    let Some(items) = input["todos"].as_array() else { return Vec::new() };
    items
        .iter()
        .filter_map(|item| {
            let content = item["content"].as_str().filter(|c| !c.is_empty())?;
            let status = match item["status"].as_str() {
                Some("in_progress") => spec::SessionTodoStatus::InProgress,
                Some("completed") => spec::SessionTodoStatus::Completed,
                Some("cancelled") => spec::SessionTodoStatus::Cancelled,
                _ => spec::SessionTodoStatus::Pending,
            };
            Some(spec::SessionTodo { content: content.to_owned(), status })
        })
        .collect()
}

/// Active-path plan lookup: `None` while the session or its transcript is not loaded, `Some`
/// (possibly empty) otherwise.
fn cached_plan(app: &App, sid: &str) -> Option<Vec<spec::SessionTodo>> {
    let info = app.session_untracked(sid)?;
    let revert = info.revert();
    let t = rune::Tracked::untracked(&app.transcripts).get(sid)?;
    let app_addr = std::ptr::from_ref(app).cast::<()>().addr();
    let cell = rune::Tracked::id(&app.transcripts);
    let s_ver = app.own_transcript_summary_version(sid);
    let cs = cold_stamp(t);
    TODOS.with_borrow_mut(|entries| {
        if let Some(idx) = entries
            .iter()
            .position(|c| c.app_addr == app_addr && c.cell == cell && c.session == sid)
        {
            if idx > 0 {
                entries[..=idx].rotate_right(1);
            }
            let cached = &mut entries[0];
            if cached.revert.as_deref() == revert {
                if cached.summary_ver == s_ver && cached.cold_stamp == cs {
                    return Some(cached.todos.to_vec());
                }
                let (prev_summary_ver, prev_all_ver, prev_vis) =
                    (cached.summary_ver, cached.all_ver, cached.visible_len);
                let cold_changed = cached.cold_stamp != cs;
                let all_ver = app.own_transcript_version(sid);
                let vis = t.visible_len(revert);
                let visible = &t.messages[..vis];
                cached.summary_ver = s_ver;
                cached.all_ver = all_ver;
                cached.visible_len = vis;
                cached.cold_stamp = cs;
                if cold_changed {
                    cached.rescan(t, visible, true);
                } else {
                    let changed_from = app
                        .transcript_summary_changed_from(sid, prev_summary_ver)
                        .or_else(|| app.transcript_changed_from(sid, prev_all_ver));
                    match changed_from {
                        Some(low) => {
                            let from = low.min(prev_vis).min(vis);
                            if let Some((pos, tool)) = latest_plan_tool(visible, from) {
                                cached.apply_tool(Some(pos), Some(tool));
                            } else if cached.at.is_some_and(|pos| pos >= from) {
                                match latest_plan_tool(&visible[..from], 0) {
                                    Some((pos, tool)) => {
                                        cached.apply_tool(Some(pos), Some(tool));
                                    }
                                    None => cached.apply_cold(t),
                                }
                            }
                        }
                        None => cached.rescan(t, visible, false),
                    }
                }
                let out = cached.todos.to_vec();
                trim_todos_budget(entries);
                return Some(out);
            }
            let all_ver = app.own_transcript_version(sid);
            let vis = t.visible_len(revert);
            cached.summary_ver = s_ver;
            cached.all_ver = all_ver;
            cached.visible_len = vis;
            cached.cold_stamp = cs;
            cached.revert = revert.map(str::to_owned);
            cached.rescan(t, &t.messages[..vis], true);
            let out = cached.todos.to_vec();
            trim_todos_budget(entries);
            return Some(out);
        }
        let all_ver = app.own_transcript_version(sid);
        let vis = t.visible_len(revert);
        let mut entry = CachedTodos {
            app_addr,
            cell,
            session: sid.to_owned(),
            summary_ver: s_ver,
            all_ver,
            visible_len: vis,
            revert: revert.map(str::to_owned),
            todos: empty_todos(),
            at: None,
            cold_stamp: cs,
            tool_key: None,
        };
        entry.rescan(t, &t.messages[..vis], true);
        let out = entry.todos.to_vec();
        entries.insert(0, entry);
        trim_todos_budget(entries);
        Some(out)
    })
}

pub(super) fn todos(host: &SessionsHost, _ctx: &mut HostCtx<'_>, session_id: String) -> JsResult<Encoded<Option<Vec<spec::SessionTodo>>>> {
    let Some(target) = crate::plugin_host::services::session_peer::scoped_server_key(host.vmx.half.server.as_deref(), None) else {
        return Ok(Encoded::Value(None));
    };
    with_app("Sessions.Todos", |app| {
        let active = crate::servers::runtime::active(app);
        if let Some(key) = target.filter(|k| !crate::plugin_host::services::session_peer::is_active_server(k, active)) {
            cx::read(Dep::Servers);
            cx::read(Dep::PeerSessions(key.clone()));
            let out = (!crate::servers::runtime::signed_out(&key))
                .then(|| crate::servers::runtime::peer(&key))
                .flatten()
                .and_then(|peer| peer.with_data(|sessions, _, transcripts| {
                    let info = sessions.iter().find(|s| s.id == session_id)?;
                    let t = transcripts.get(session_id.as_str())?;
                    Some(todo_values(crate::todos::session_todos(t, info.revert())))
                }))
                .flatten();
            return Ok(Encoded::Value(out));
        }
        cx::read(Dep::SessionTodos(session_id.clone()));
        let out = cached_plan(app, &session_id);
        Ok(Encoded::Value(out))
    })
}

fn todo_values(todos: Vec<crate::todos::Todo>) -> Vec<spec::SessionTodo> {
    todos
        .into_iter()
        .map(|t| spec::SessionTodo {
            content: t.content,
            status: match t.status {
                crate::todos::Status::Pending => spec::SessionTodoStatus::Pending,
                crate::todos::Status::InProgress => spec::SessionTodoStatus::InProgress,
                crate::todos::Status::Completed => spec::SessionTodoStatus::Completed,
                crate::todos::Status::Cancelled => spec::SessionTodoStatus::Cancelled,
            },
        })
        .collect()
}

/// O(1) version hash for `Dep::SessionTodos(sid)`.
pub(crate) fn todos_version_for(app: &App, sid: &str) -> u64 {
    let mut h = std::hash::DefaultHasher::new();
    sid.hash(&mut h);
    if !sid.is_empty() {
        let info = app.session_untracked(sid);
        let has_transcript = rune::Tracked::untracked(&app.transcripts).contains_key(sid);
        (
            rune::Tracked::id(&app.transcripts),
            app.own_transcript_summary_version(sid),
        )
            .hash(&mut h);
        (info.is_some(), has_transcript).hash(&mut h);
        info.and_then(SessionInfo::revert).hash(&mut h);
    }
    h.finish()
}

/// Inserts session IDs currently retained in the todo-plan cache into `out` without subscribing.
pub(crate) fn collect_cache_session_ids(_app: &App, out: &mut HashSet<String>) {
    TODOS.with_borrow(|entries| {
        for entry in entries {
            if !entry.session.is_empty() && !out.contains(entry.session.as_str()) {
                out.insert(entry.session.clone());
            }
        }
    });
}

/// Prunes this window's cached plans: clears them on full idle rest, otherwise retains only
/// sessions accepted by `keep` whose transcript is still loaded, then enforces the size budget.
/// Returns `true` when any entry was dropped.
pub(crate) fn prune_todos_cache(app: &App, keep: &dyn Fn(&str) -> bool, clear_all: bool) -> bool {
    let app_addr = std::ptr::from_ref(app).cast::<()>().addr();
    let transcripts = rune::Tracked::untracked(&app.transcripts);
    TODOS.with_borrow_mut(|entries| {
        let before = entries.len();
        if clear_all {
            entries.retain(|e| e.app_addr != app_addr);
        } else {
            entries.retain(|e| {
                e.app_addr != app_addr
                    || (keep(e.session.as_str()) && transcripts.contains_key(e.session.as_str()))
            });
        }
        if entries.is_empty() && entries.capacity() > 0 {
            entries.shrink_to_fit();
        } else {
            trim_todos_budget(entries);
        }
        entries.len() != before
    })
}

/// Approximate heap bytes retained by this window's todo-plan cache.
#[cfg(feature = "perf-monitor")]
pub(crate) fn cache_bytes() -> usize {
    TODOS.with_borrow(|entries| {
        let base = entries.capacity().saturating_mul(std::mem::size_of::<CachedTodos>());
        entries.iter().fold(base, |a, e| a.saturating_add(e.heap_bytes()))
    })
}
