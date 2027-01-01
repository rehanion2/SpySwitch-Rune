//! Scoped teardown of service process trees spawned or adopted by this app.
//!
//! Windows only tracks `(pid, creation_time)` roots; quit walks live descendants via a Toolhelp
//! snapshot and force-terminates only processes that pass creation-time validation and descend
//! from a tracked root. Unrelated OpenCode, Spyhop, or OS processes are never touched.

/// Records a service PID this app spawned or adopted so quit teardown can walk its descendants.
#[allow(unsafe_code, unused_variables)]
pub(super) fn track_root(pid: u32) {
    #[cfg(windows)]
    win::track_root(pid);
}

/// Force-terminates every remaining process in the descendant tree of each tracked service root.
#[allow(unsafe_code)]
pub(super) fn terminate_tracked_trees() {
    #[cfg(windows)]
    win::terminate_tracked_trees();
}

#[cfg(windows)]
#[allow(unsafe_code)]
mod win {
    use std::collections::BTreeSet;
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use std::sync::Mutex;

    use windows_sys::Win32::Foundation::{FILETIME, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW, TH32CS_SNAPPROCESS,
    };
    use windows_sys::Win32::System::Threading::{
        GetCurrentProcessId, GetExitCodeProcess, GetProcessTimes, OpenProcess,
        PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE, TerminateProcess,
    };

    static TRACKED_ROOTS: Mutex<Vec<(u32, (u32, u32))>> = Mutex::new(Vec::new());
    const MAX_TRACKED_ROOTS: usize = 64;
    const MAX_DESCENDANTS: usize = 4096;

    fn open_process_handle(pid: u32, access: u32) -> Option<OwnedHandle> {
        // SAFETY: opens a non-inheritable handle to `pid` with `access`.
        let raw = unsafe { OpenProcess(access, 0, pid) };
        if raw.is_null() {
            return None;
        }
        // SAFETY: `raw` is a fresh, owned Win32 process handle returned by `OpenProcess`.
        Some(unsafe { OwnedHandle::from_raw_handle(raw) })
    }

    fn process_creation_time(pid: u32) -> Option<(u32, u32)> {
        let handle = open_process_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION)?;
        let mut creation = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        let mut exit = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        let mut kernel = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        let mut user = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        // SAFETY: all four out-pointers are valid stack `FILETIME` values.
        let ok = unsafe {
            GetProcessTimes(
                handle.as_raw_handle(),
                &raw mut creation,
                &raw mut exit,
                &raw mut kernel,
                &raw mut user,
            )
        };
        (ok != 0).then_some((creation.dwHighDateTime, creation.dwLowDateTime))
    }

    fn is_alive(pid: u32) -> bool {
        let Some(handle) = open_process_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION) else {
            return false;
        };
        // WaitForSingleObject needs SYNCHRONIZE, not just query rights; check via GetExitCodeProcess.
        let mut code: u32 = 0;
        // SAFETY: `handle` is a live process handle opened with query rights.
        if unsafe { GetExitCodeProcess(handle.as_raw_handle(), &raw mut code) } == 0 {
            return false;
        }
        code == 259 // STILL_ACTIVE
    }

    fn terminate_force(pid: u32) {
        // SAFETY: `GetCurrentProcessId` has no preconditions.
        if pid == 0 || pid == unsafe { GetCurrentProcessId() } {
            return;
        }
        let Some(handle) = open_process_handle(pid, PROCESS_TERMINATE) else { return };
        // SAFETY: `handle` is a live process handle opened with `PROCESS_TERMINATE`.
        let _ = unsafe { TerminateProcess(handle.as_raw_handle(), 1) };
    }

    pub(super) fn track_root(pid: u32) {
        if pid == 0 {
            return;
        }
        let Some(created) = process_creation_time(pid) else { return };
        let mut roots = TRACKED_ROOTS.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        if roots.iter().any(|&(p, c)| p == pid && c == created) {
            return;
        }
        if roots.len() >= MAX_TRACKED_ROOTS {
            roots.remove(0);
        }
        roots.push((pid, created));
    }

    /// All live descendants of `root` from one Toolhelp snapshot, filtered by creation time so
    /// a recycled parent PID never drags in an unrelated process.
    fn collect_descendants(root: u32, root_created: (u32, u32)) -> Vec<u32> {
        // SAFETY: `CreateToolhelp32Snapshot` takes no pointers and returns an owned handle.
        let raw = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
        if raw.is_null() || raw == INVALID_HANDLE_VALUE {
            return Vec::new();
        }
        // SAFETY: `raw` is a fresh snapshot handle returned by `CreateToolhelp32Snapshot`.
        let snapshot = unsafe { OwnedHandle::from_raw_handle(raw) };
        let mut pairs: Vec<(u32, u32)> = Vec::new();
        // SAFETY: `PROCESSENTRY32W` is a plain C struct valid when zero-initialized.
        let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        // SAFETY: `entry` is a valid `PROCESSENTRY32W` with `dwSize` initialized.
        let mut ok = unsafe { Process32FirstW(snapshot.as_raw_handle(), &raw mut entry) };
        while ok != 0 {
            if entry.th32ProcessID != 0 && entry.th32ProcessID != 4 && entry.th32ProcessID != entry.th32ParentProcessID {
                pairs.push((entry.th32ProcessID, entry.th32ParentProcessID));
            }
            entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
            // SAFETY: snapshot handle is live and `entry` stays a valid out-buffer.
            ok = unsafe { Process32NextW(snapshot.as_raw_handle(), &raw mut entry) };
        }
        // SAFETY: `GetCurrentProcessId` has no preconditions.
        let me = unsafe { GetCurrentProcessId() };
        let mut seen = BTreeSet::from([root]);
        let mut out = Vec::new();
        // Fixed-point walk over the parent relation. A dead intermediate process is absent from
        // the snapshot, but its children still carry its PID as their parent PID; treating seen
        // PIDs as possible ghosts links orphaned descendants back to the root.
        loop {
            let mut grew = false;
            for &(pid, ppid) in &pairs {
                if !seen.contains(&ppid) || seen.contains(&pid) || pid == me {
                    continue;
                }
                seen.insert(pid);
                grew = true;
                // A real descendant cannot predate the root; a mismatch means PID reuse.
                if process_creation_time(pid).is_none_or(|created| created < root_created) {
                    continue;
                }
                if out.len() >= MAX_DESCENDANTS {
                    return out;
                }
                out.push(pid);
            }
            if !grew {
                break;
            }
        }
        out
    }

    pub(super) fn terminate_tracked_trees() {
        // SAFETY: `GetCurrentProcessId` has no preconditions.
        let me = unsafe { GetCurrentProcessId() };
        let roots = TRACKED_ROOTS.lock().unwrap_or_else(std::sync::PoisonError::into_inner).clone();
        let mut terminated = BTreeSet::new();
        for (root, recorded_created) in roots {
            if root == 0 || root == me {
                continue;
            }
            // Skip if the root PID now names a different process (PID reuse after exit).
            if process_creation_time(root).is_some_and(|created| created != recorded_created) {
                continue;
            }
            for pid in collect_descendants(root, recorded_created) {
                if is_alive(pid) && pid != me && terminated.insert(pid) {
                    terminate_force(pid);
                }
            }
            if is_alive(root) && terminated.insert(root) {
                terminate_force(root);
            }
        }
    }
}
