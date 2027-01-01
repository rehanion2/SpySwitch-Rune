"""Keep a parent chat from abandoning subagents that paused on a temporary error.

OpenCode reports a failed background subagent to its parent chat with a
``<background-result kind="subagent" ... state="error">`` synthetic message.
When the failure was only the free-usage wall (or the proxy connection reset
during an IP rotation), spyhop sends ``continue`` to the child session. Without
help, the parent sees that error notice, treats the child's task as dead, and
takes over or spawns replacements.

Around every resume dispatch this module:

* cancels still-pending subagent error notices in each parent's inbox;
* when the parent is idle and the history from the earliest unresolved error
  onward holds only temporary failures and subagent error notices, reverts that
  trailing boundary (``files=False``) so the stale notice disappears;
* otherwise, and only after the child resume was actually dispatched, steers
  one corrective synthetic message to the parent telling it those named
  subagents were resumed, must stay assigned, and that the parent should carry
  on with its own main work.

All OpenCode mutations go through its local background-service HTTP API. The
SQLite database is opened read-only. Every error is logged and swallowed:
auto-resume itself must never fail because of this helper.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import spyhop_common as common

_TIMEOUT = 3.0
_OPENER = None
_VERIFY_ATTEMPTS = 4
_VERIFY_DELAY = 0.2
_TITLE_MAX = 100

_TEMPORARY_ERROR_TYPES = frozenset(("provider.free-limit", "provider.transport", "aborted"))
_BG_TAG_RE = re.compile(r"<background-result\b([^>]*)>", re.IGNORECASE)
_BG_ATTR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*\"([^\"]*)\"")


class _ApiError(Exception):
    """OpenCode's local service API could not be reached or gave an unusable reply."""


class _ApiUnavailable(_ApiError):
    """No usable OpenCode service registration exists."""


def _short(value: object, limit: int = 160) -> str:
    text = " ".join(str(value).replace("\r", " ").replace("\n", " ").split())
    return text[:limit]


def _short_id(sid: object) -> str:
    text = str(sid or "")
    return text if len(text) <= 12 else text[:12] + "…"


def _log(message: str) -> None:
    try:
        common.append_log(common.GUARD_LOG_FILE, f"[subagent-guard] {message}")
    except Exception:
        pass


def _db_path():
    return common.opencode_db_path()


def _connect_ro():
    path = _db_path()
    try:
        if not path or not path.is_file():
            return None
        return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=3.0)
    except Exception:
        return None


def _quote(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


# --------------------------------------------------------------------------- local HTTP API
class _HttpApi:
    """Small client for the official OpenCode background-service API (loopback only)."""

    def __init__(self, registration: dict):
        self.base = str(registration.get("url") or "").rstrip("/")
        if not self.base:
            raise _ApiUnavailable("registration has no url")
        self.headers = {"Accept": "application/json"}
        password = registration.get("password")
        if isinstance(password, str) and password:
            token = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
            self.headers["Authorization"] = "Basic " + token

    @staticmethod
    def _opener():
        global _OPENER
        if _OPENER is None:
            _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return _OPENER

    def request(self, method: str, path: str, body: object = None, timeout: float | None = None):
        url = self.base + path
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener().open(req, timeout=max(0.2, float(timeout or _TIMEOUT))) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read(1_048_576)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw = exc.read(131_072)
            except Exception:
                raw = b""
        except Exception as exc:
            raise _ApiError(_short(exc)) from exc
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                parsed = None
        return status, parsed

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, body: object = None):
        return self.request("POST", path, body)

    def delete(self, path: str):
        return self.request("DELETE", path)

    def active_sessions(self) -> set[str]:
        status, body = self.get("/api/session/active")
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), dict):
            raise _ApiError(f"active sessions HTTP {status}")
        return {str(k) for k in body["data"] if k}


def _make_api() -> _HttpApi:
    import opencode_service

    reg, status = opencode_service.read_registration()
    if not reg:
        raise _ApiUnavailable(f"service registration {status}")
    return _HttpApi(reg)


# --------------------------------------------------------------------------- synthetic parsing
def _bg_result_info(text: object) -> dict:
    """Parse the <background-result kind="subagent" ...> tag, when present."""
    if not isinstance(text, str) or "<background-result" not in text[:4096]:
        return {}
    m = _BG_TAG_RE.search(text[:4096])
    if not m:
        return {}
    attrs = {k.lower(): v for k, v in _BG_ATTR_RE.findall(m.group(1))}
    if attrs.get("kind", "").lower() != "subagent":
        return {}
    state = attrs.get("state", "").lower()
    session_id = attrs.get("sessionid", "") or attrs.get("session_id", "")
    if state not in ("error", "completed") or not session_id:
        return {}
    return {"sessionID": session_id, "state": state, "description": attrs.get("description", "")}


def _parse_synthetic(obj: object) -> dict:
    """Classify a synthetic payload/data as error/completed/corrective/other."""
    if not isinstance(obj, dict):
        return {"kind": "other"}
    meta = obj.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    if meta.get("source") == "spyhop" and meta.get("kind") == "subagent-resumed":
        raw_ids = meta.get("childIDs")
        child_ids = [str(x) for x in raw_ids if isinstance(x, str) and x] if isinstance(raw_ids, list) else []
        raw_err = meta.get("errorIDs")
        error_ids = [str(x) for x in raw_err if isinstance(x, str) and x] if isinstance(raw_err, list) else []
        return {"kind": "corrective", "childIDs": child_ids, "errorIDs": error_ids}
    text = obj.get("text") if isinstance(obj.get("text"), str) else ""
    bg = _bg_result_info(text)
    source = meta.get("source")
    if not isinstance(source, str) or not source:
        source = "subagent" if bg else ""
    if source != "subagent":
        return {"kind": "other"}
    child = meta.get("childID")
    if not isinstance(child, str) or not child:
        child = bg.get("sessionID", "")
    state = meta.get("state")
    if not isinstance(state, str) or not state:
        state = bg.get("state", "")
    state = state.lower()
    if not child or state not in ("error", "completed"):
        return {"kind": "other"}
    description = obj.get("description")
    if not isinstance(description, str) or not description:
        description = meta.get("description") or bg.get("description") or ""
    return {"kind": state, "childID": child, "description": str(description)}


def _delivered_notices(conn, parent: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, seq, time_created, data FROM session_message "
        "WHERE session_id = ? AND type = 'synthetic' ORDER BY seq ASC",
        (parent,),
    ).fetchall()
    out: list[dict] = []
    for mid, seq, time_created, raw in rows:
        try:
            obj = json.loads(raw) if raw else None
        except Exception:
            continue
        info = _parse_synthetic(obj)
        if info.get("kind") not in ("error", "completed", "corrective"):
            continue
        info.update({"id": str(mid), "seq": int(seq), "time_created": int(time_created or 0)})
        out.append(info)
    return out


def _unresolved_errors(notices: list[dict], target_children: set[str]) -> list[dict]:
    completed: dict[str, list[int]] = {}
    correctives: list[dict] = []
    errors: list[dict] = []
    for n in notices:
        kind = n.get("kind")
        if kind == "completed" and n.get("childID") in target_children:
            completed.setdefault(str(n["childID"]), []).append(int(n["seq"]))
        elif kind == "corrective":
            correctives.append(n)
        elif kind == "error" and n.get("childID") in target_children:
            errors.append(n)
    unresolved: list[dict] = []
    for err in errors:
        child = str(err["childID"])
        seq = int(err["seq"])
        if any(cseq > seq for cseq in completed.get(child, [])):
            continue
        if any(int(c["seq"]) > seq and child in (c.get("childIDs") or []) for c in correctives):
            continue
        unresolved.append(err)
    unresolved.sort(key=lambda e: (int(e["seq"]), str(e["id"])))
    return unresolved


def _delivered_unresolved(parent: str, target_children: set[str]) -> list[dict] | None:
    conn = _connect_ro()
    if conn is None:
        return None
    try:
        notices = _delivered_notices(conn, parent)
        return _unresolved_errors(notices, target_children)
    except Exception:
        return None
    finally:
        conn.close()


# --------------------------------------------------------------------------- database helpers
def _target_children(session_ids: list[str]) -> list[dict]:
    ids = [str(s) for s in dict.fromkeys(session_ids) if s]
    if not ids:
        return []
    conn = _connect_ro()
    if conn is None:
        return []
    found: dict[str, tuple[str, str]] = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT id, parent_id, title FROM session_v2 WHERE id IN ({marks}) "
                "AND parent_id IS NOT NULL AND parent_id <> ''",
                chunk,
            ).fetchall()
            for cid, parent, title in rows:
                found[str(cid)] = (str(parent), str(title or ""))
    except Exception:
        return []
    finally:
        conn.close()
    return [
        {"childID": cid, "parentID": found[cid][0], "title": found[cid][1]}
        for cid in ids if cid in found
    ]


def _has_staged_revert(value: object) -> bool:
    if value is None:
        return False
    text = str(value).strip().lower()
    return text not in ("", "null", "none")


def _parent_staged(parent: str) -> bool | None:
    """True/False when the parent row is readable, None when it is not."""
    conn = _connect_ro()
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT revert FROM session_v2 WHERE id = ?", (parent,)).fetchone()
        if not row:
            return None
        return _has_staged_revert(row[0])
    except Exception:
        return None
    finally:
        conn.close()


# --------------------------------------------------------------------------- revert safety
def _is_temporary_error_type(error_type: object) -> bool:
    text = str(error_type or "").strip().lower()
    if not text:
        return False
    return text in _TEMPORARY_ERROR_TYPES or "free-limit" in text or "transport" in text


def _tool_has_effect(part: dict) -> bool:
    state = part.get("state")
    status = ""
    if isinstance(state, dict):
        status = str(state.get("status") or "").strip().lower()
    if status in ("completed", "running", "streaming"):
        return True
    if status and status not in ("error", "pending", "cancelled", "canceled"):
        return True
    if not status and part.get("executed") is True:
        return True
    return False


def _content_has_work(content: object) -> bool:
    if content is None:
        return False
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                if part.strip():
                    return True
                continue
            if not isinstance(part, dict):
                return True
            ptype = str(part.get("type") or "").strip().lower()
            if ptype in ("reasoning", "step-start", "step-finish"):
                continue
            if ptype == "text" or "text" in part:
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    return True
                if text is not None and not isinstance(text, str):
                    return True
                continue
            if ptype == "tool":
                if _tool_has_effect(part):
                    return True
                continue
            return True
        return False
    return True


def _parts_have_work(conn, message_id: str) -> bool:
    try:
        rows = conn.execute(
            "SELECT type, data FROM session_part WHERE message_id = ? ORDER BY ordinal ASC",
            (message_id,),
        ).fetchall()
    except Exception:
        return True  # can't inspect parts: don't risk removing work
    for ptype, raw in rows:
        kind = str(ptype or "")
        try:
            obj = json.loads(raw) if raw else {}
        except Exception:
            return True
        if not isinstance(obj, dict):
            return True
        if kind == "text":
            if str(obj.get("text") or "").strip():
                return True
        elif kind == "tool":
            if _tool_has_effect(obj):
                return True
        elif kind in ("reasoning", "step-start", "step-finish"):
            continue
        else:
            return True
    return False


def _assistant_has_work(conn, message_id: str, data: dict) -> bool:
    if _content_has_work(data.get("content")):
        return True
    return _parts_have_work(conn, message_id)


def _row_allowed(conn, message_id: str, msg_type: str, raw: object, target_children: set[str]) -> tuple[bool, str]:
    try:
        obj = json.loads(raw) if raw else {}
    except Exception:
        return False, "unreadable row"
    if not isinstance(obj, dict):
        return False, "malformed row"
    if msg_type == "synthetic":
        info = _parse_synthetic(obj)
        if info.get("kind") == "error" and info.get("childID") in target_children:
            return True, ""
        return False, f"synthetic {info.get('kind') or 'message'}"
    if msg_type == "assistant":
        if obj.get("finish") != "error":
            return False, "assistant produced work"
        err = obj.get("error")
        err = err if isinstance(err, dict) else {}
        if not _is_temporary_error_type(err.get("type")):
            return False, f"assistant error type {err.get('type') or 'unknown'}"
        if _assistant_has_work(conn, message_id, obj):
            return False, "assistant output or tool action"
        return True, ""
    if msg_type == "idle":
        if obj.get("outcome") != "failed":
            return False, "idle succeeded"
        err = obj.get("error")
        if isinstance(err, dict) and err.get("type") and not _is_temporary_error_type(err.get("type")):
            return False, f"idle error type {err.get('type')}"
        return True, ""
    return False, f"{msg_type} row"


def _scan_revertible(conn, parent: str, boundary: dict, target_children: set[str]) -> tuple[bool, str]:
    rows = conn.execute(
        "SELECT id, type, seq, data FROM session_message "
        "WHERE session_id = ? AND seq >= ? ORDER BY seq ASC",
        (parent, int(boundary["seq"])),
    ).fetchall()
    if not rows:
        return False, "boundary row missing"
    if not any(str(r[0]) == str(boundary["id"]) for r in rows):
        return False, "boundary row missing"
    for mid, typ, _seq, raw in rows:
        ok, reason = _row_allowed(conn, str(mid), str(typ), raw, target_children)
        if not ok:
            return False, reason
    return True, ""


def _boundary_removed(parent: str, boundary_id: str, wait: bool = False) -> bool:
    deadline = time.time() + (_VERIFY_DELAY * max(0, _VERIFY_ATTEMPTS - 1))
    while True:
        conn = _connect_ro()
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT 1 FROM session_message WHERE session_id = ? AND id = ? LIMIT 1",
                    (parent, boundary_id),
                ).fetchone()
                rev = conn.execute("SELECT revert FROM session_v2 WHERE id = ?", (parent,)).fetchone()
                if row is None and rev is not None and not _has_staged_revert(rev[0]):
                    return True
            except Exception:
                pass
            finally:
                conn.close()
        if not wait or time.time() >= deadline:
            return False
        time.sleep(max(0.0, float(_VERIFY_DELAY)))


def _clear_revert(api, parent: str) -> tuple[bool, str]:
    try:
        status, _ = api.delete(f"/api/session/{_quote(parent)}/revert")
    except Exception as exc:
        return False, f"DELETE revert failed: {_short(exc)}"
    if 200 <= status < 300:
        return True, ""
    return False, f"DELETE revert HTTP {status}"


def _clear_revert_tracked(api, parent: str, plan: dict) -> bool:
    ok, reason = _clear_revert(api, parent)
    if ok:
        plan.setdefault("staged_clear_needed", {}).pop(parent, None)
        return True
    plan.setdefault("staged_clear_needed", {})[parent] = reason
    _log(f"couldn't clear staged revert on parent {_short_id(parent)}: {reason}")
    return False


def _attempt_revert(api, parent: str, boundary: dict, target_children: set[str], plan: dict) -> tuple[bool, str]:
    conn = _connect_ro()
    if conn is None:
        return False, "database unreadable"
    try:
        row = conn.execute("SELECT revert FROM session_v2 WHERE id = ?", (parent,)).fetchone()
        if not row:
            return False, "parent session missing"
        if _has_staged_revert(row[0]):
            return False, "parent has a staged revert"
        latest = conn.execute(
            "SELECT type, data FROM session_message WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
            (parent,),
        ).fetchone()
        if not latest or str(latest[0]) != "idle":
            return False, "parent isn't idle"
        try:
            latest_obj = json.loads(latest[1] or "{}")
        except Exception:
            latest_obj = {}
        if not isinstance(latest_obj, dict) or latest_obj.get("outcome") != "failed":
            return False, "last turn didn't fail"
        ok, reason = _scan_revertible(conn, parent, boundary, target_children)
        if not ok:
            return False, reason
    except Exception as exc:
        return False, f"couldn't verify history: {_short(exc)}"
    finally:
        conn.close()

    stage_url = f"/api/session/{_quote(parent)}/revert/stage"
    try:
        status, _ = api.post(stage_url, {"messageID": boundary["id"], "files": False})
    except Exception as exc:
        _clear_revert_tracked(api, parent, plan)
        return False, f"stage failed: {_short(exc)}"
    if status == 409:
        return False, "parent became busy (HTTP 409)"
    if not (200 <= status < 300):
        if status >= 500:
            _clear_revert_tracked(api, parent, plan)
        return False, f"stage HTTP {status}"

    commit_url = f"/api/session/{_quote(parent)}/revert/commit"
    try:
        status, _ = api.post(commit_url, None)
    except Exception as exc:
        if _boundary_removed(parent, boundary["id"], wait=True):
            return True, ""
        _clear_revert_tracked(api, parent, plan)
        return False, f"commit failed: {_short(exc)}"
    if not (200 <= status < 300):
        _clear_revert_tracked(api, parent, plan)
        return False, f"commit HTTP {status}"
    if _boundary_removed(parent, boundary["id"], wait=True):
        return True, ""
    _clear_revert_tracked(api, parent, plan)
    return False, "commit didn't remove boundary"


# --------------------------------------------------------------------------- inbox + corrective
def _read_inbox(api, parent: str) -> list[dict]:
    status, body = api.get(f"/api/session/{_quote(parent)}/inbox")
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise _ApiError(f"inbox HTTP {status}")
    return [item for item in body["data"] if isinstance(item, dict)]


def _inbox_item_id(item: dict) -> str:
    value = item.get("id")
    return value if isinstance(value, str) else ""


def _inbox_error_child(item: dict) -> str:
    if str(item.get("type") or "").lower() != "synthetic":
        return ""
    payload = item.get("payload")
    info = _parse_synthetic(payload if isinstance(payload, dict) else {})
    if info.get("kind") != "error":
        return ""
    return str(info.get("childID") or "")


def _cancel_inbox_errors(api, parent: str, items: list[dict], target_children: set[str]) -> int:
    canceled = 0
    for item in items:
        iid = _inbox_item_id(item)
        child = _inbox_error_child(item)
        if not iid or child not in target_children:
            continue
        try:
            status, _ = api.delete(f"/api/session/{_quote(parent)}/inbox/{_quote(iid)}")
            if 200 <= status < 300:
                canceled += 1
            else:
                _log(f"couldn't cancel inbox notice {_short_id(iid)} on parent {_short_id(parent)}: HTTP {status}")
        except Exception as exc:
            _log(f"couldn't cancel inbox notice {_short_id(iid)} on parent {_short_id(parent)}: {_short(exc)}")
    return canceled


def _clean_title(title: object, child_id: str) -> str:
    text = " ".join(str(title or "").replace("\r", " ").replace("\n", " ").split())
    text = text.replace('"', "'")
    if len(text) > _TITLE_MAX:
        text = text[:_TITLE_MAX - 1].rstrip() + "…"
    return text or child_id


def _corrective_text(children: list[dict]) -> str:
    names = ", ".join(
        f'"{_clean_title(c.get("title"), str(c["childID"]))}" ({c["childID"]})' for c in children
    )
    return (
        "[Spyhop] Temporary usage-limit notice — not a failed task.\n"
        f"The subagent(s) {names} hit a temporary usage limit or connection error and paused. "
        "The earlier error notice was only a temporary provider limit, not a failed or cancelled task. "
        "Spyhop reset the connection and has resumed the same subagent session(s) on their existing tasks.\n"
        "Do not mark those subagents as failed, do not redo or duplicate their work, and do not spawn "
        "replacement subagents for them. Keep them assigned to their existing tasks. Continue your own "
        "main work now; when their completed results arrive, integrate them.\n"
    )


# --------------------------------------------------------------------------- public entry points
def prepare_resume(session_ids: list[str] | None) -> dict:
    """Prepare parent chats before resuming the given (possibly child) sessions.

    Returns a plan dict handed to ``finalize_resume``. Never raises.
    """
    plan: dict = {
        "parents": {},
        "children": {},
        "order": [],
        "reverted": [],
        "staged_clear_needed": {},
        "skipped": {},
        "revert_attempts": {},
        "canceled": 0,
        "reverted_notices": 0,
    }
    try:
        targets = _target_children(list(session_ids or []))
        if not targets:
            return plan
        for child in targets:
            cid = child["childID"]
            parent = child["parentID"]
            if cid in plan["children"]:
                continue
            plan["children"][cid] = {"parentID": parent, "title": child["title"]}
            plan["order"].append(cid)
            entry = plan["parents"].setdefault(parent, {"children": []})
            entry["children"].append({"childID": cid, "title": child["title"]})

        try:
            api = _make_api()
        except Exception as exc:
            _log(f"OpenCode service API unavailable; leaving subagent notices unchanged for "
                 f"{len(plan['order'])} resumed child session(s): {_short(exc)}")
            return plan

        try:
            active = api.active_sessions()
        except Exception as exc:
            active = None
            active_error = _short(exc)
        else:
            active_error = ""

        conn = _connect_ro()
        if conn is None:
            return plan
        try:
            parent_rows = {}
            parents = list(plan["parents"])
            marks = ",".join("?" * len(parents))
            try:
                for pid, rev in conn.execute(f"SELECT id, revert FROM session_v2 WHERE id IN ({marks})", parents).fetchall():
                    parent_rows[str(pid)] = rev
            except Exception:
                parent_rows = {}
        finally:
            conn.close()

        for parent, entry in plan["parents"].items():
            if parent in parent_rows and _has_staged_revert(parent_rows[parent]):
                plan["skipped"][parent] = "staged revert"
                _log(f"parent {_short_id(parent)} has a staged revert; leaving its subagent notices untouched")
                continue
            child_ids = [str(c["childID"]) for c in entry["children"]]
            target_set = set(child_ids)

            try:
                items = _read_inbox(api, parent)
            except Exception as exc:
                _log(f"couldn't read inbox of parent {_short_id(parent)}: {_short(exc)}")
                continue
            canceled = _cancel_inbox_errors(api, parent, items, target_set)
            if canceled:
                plan["canceled"] += canceled
                _log(f"canceled {canceled} pending subagent error notice(s) in parent "
                     f"{_short_id(parent)}'s inbox before resume")

            unresolved = _delivered_unresolved(parent, target_set)
            if unresolved is None:
                _log(f"couldn't check delivered subagent notices for parent {_short_id(parent)}")
                continue
            if not unresolved:
                continue

            if active is None:
                reason = f"couldn't verify the parent is idle ({active_error or 'active sessions unavailable'})"
            elif parent in active:
                reason = "parent is active"
            elif parent not in parent_rows:
                reason = "parent session missing"
            else:
                boundary = unresolved[0]
                ok, detail = _attempt_revert(api, parent, boundary, target_set, plan)
                if ok:
                    plan["reverted"].append(parent)
                    plan["revert_attempts"][parent] = {"ok": True, "reason": ""}
                    plan["reverted_notices"] += len(unresolved)
                    _log(f"reverted trailing failed turn in parent {_short_id(parent)} "
                         f"({len(unresolved)} stale subagent error notice(s) removed)")
                    continue
                reason = detail
            plan["revert_attempts"][parent] = {"ok": False, "reason": reason}
            _log(f"parent {_short_id(parent)}: not reverting failed notice ({reason}); "
                 f"will steer a corrective notice after resume")
    except Exception as exc:
        _log(f"prepare skipped after error: {_short(exc)}")
    return plan


def finalize_resume(plan: dict | None, dispatched: object) -> dict:
    """After resume dispatch: re-cancel stale inbox errors and steer corrections.

    ``dispatched`` is the list/set of session IDs whose 'continue' was actually
    launched (or a bool for callers that only know overall success). Only
    children that were really dispatched are named in a corrective message.
    Never raises.
    """
    summary = {"corrected": 0, "parents": [], "canceled": 0, "errors": []}
    try:
        if not isinstance(plan, dict) or not plan.get("children"):
            return summary
        if isinstance(dispatched, bool):
            dispatched_set = set(plan.get("children", {})) if dispatched else set()
        elif isinstance(dispatched, str):
            dispatched_set = {dispatched} if dispatched else set()
        else:
            try:
                dispatched_set = {str(s) for s in (dispatched or []) if s}
            except Exception:
                dispatched_set = set()
        if not dispatched_set:
            return summary

        by_parent: dict[str, list[dict]] = {}
        for cid in plan.get("order") or list(plan.get("children", {})):
            if cid not in dispatched_set or cid not in plan["children"]:
                continue
            info = plan["children"][cid]
            parent = info["parentID"]
            if parent in (plan.get("skipped") or {}):
                continue
            by_parent.setdefault(parent, []).append({"childID": cid, "title": info.get("title", "")})
        if not by_parent:
            return summary

        try:
            api = _make_api()
        except Exception as exc:
            _log(f"OpenCode service API unavailable; no subagent corrective notice sent: {_short(exc)}")
            summary["errors"].append(_short(exc))
            return summary

        for parent, kids in by_parent.items():
            if parent in (plan.get("staged_clear_needed") or {}):
                ok, why = _clear_revert(api, parent)
                if ok:
                    plan["staged_clear_needed"].pop(parent, None)
                else:
                    _log(f"couldn't clear staged revert on parent {_short_id(parent)} before corrective: {why}")
            staged = _parent_staged(parent)
            if staged is None:
                _log(f"couldn't read parent {_short_id(parent)} before corrective notice")
                continue
            if staged:
                _log(f"parent {_short_id(parent)} has a staged revert; not sending corrective notice")
                continue

            target_set = {str(k["childID"]) for k in kids}
            try:
                items = _read_inbox(api, parent)
            except Exception as exc:
                _log(f"couldn't re-read inbox of parent {_short_id(parent)} before corrective: {_short(exc)}")
                summary["errors"].append(_short(exc))
                continue
            canceled = _cancel_inbox_errors(api, parent, items, target_set)
            if canceled:
                summary["canceled"] += canceled

            unresolved = _delivered_unresolved(parent, target_set)
            if unresolved is None:
                _log(f"couldn't re-check delivered subagent notices for parent {_short_id(parent)}")
                continue
            if not unresolved:
                continue

            by_child: dict[str, list[dict]] = {}
            for err in unresolved:
                cid = str(err.get("childID") or "")
                if cid in target_set:
                    by_child.setdefault(cid, []).append(err)
            children = [k for k in kids if str(k["childID"]) in by_child]
            if not children:
                continue
            child_ids = [str(k["childID"]) for k in children]
            error_ids = [
                str(e["id"]) for k in children
                for e in sorted(by_child[str(k["childID"])], key=lambda x: (int(x["seq"]), str(x["id"])))
            ]

            staged = _parent_staged(parent)
            if staged is None or staged:
                _log(f"parent {_short_id(parent)} changed before corrective notice; skipping")
                continue

            digest = hashlib.sha256((parent + "|" + ",".join(sorted(error_ids))).encode("utf-8")).hexdigest()[:24]
            message_id = "msg_spyhop_" + digest
            metadata = {
                "source": "spyhop",
                "kind": "subagent-resumed",
                "childIDs": child_ids,
                "errorIDs": error_ids,
            }
            payload = {
                "id": message_id,
                "text": _corrective_text(children),
                "description": "Spyhop resumed subagent(s) after a temporary limit",
                "metadata": metadata,
                "delivery": "steer",
                "resume": False,
            }
            try:
                status, _ = api.post(f"/api/session/{_quote(parent)}/synthetic", payload)
            except Exception as exc:
                _log(f"couldn't send corrective notice to parent {_short_id(parent)}: {_short(exc)}")
                summary["errors"].append(_short(exc))
                continue
            if 200 <= status < 300:
                summary["corrected"] += 1
                summary["parents"].append(parent)
                names = ", ".join(_clean_title(k.get("title"), str(k["childID"])) for k in children)[:140]
                _log(f"steered corrective notice to parent {_short_id(parent)} for "
                     f"{len(children)} resumed subagent(s): {names}")
            elif status == 409:
                _log(f"parent {_short_id(parent)} refused corrective notice (HTTP 409: staged revert or duplicate id)")
            else:
                _log(f"couldn't send corrective notice to parent {_short_id(parent)}: HTTP {status}")
    except Exception as exc:
        _log(f"finalize skipped after error: {_short(exc)}")
    return summary
