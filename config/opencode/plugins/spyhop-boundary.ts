// SpySwitch write boundary — an OpenCode plugin loaded from ~/.config/opencode/plugins/.
//
// Agents, the Director and direct chats started from SpySwitch may read anything
// on this computer, but may only create, save or modify files inside their own
// project room folder. The room folders come from Switch Console's
// %APPDATA%/switchdash/spyhop/boundaries.json, read fresh on every call. A
// session whose working directory is not a registered room folder is left alone.
//
// The check covers the write/edit/patch tools and the shell tool. Shell commands
// are inspected for redirections, file-writing commands and cd/Set-Location into
// outside folders; git push is refused for room agents outright.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

type BoundaryEntry = { roomId?: string; folder?: string };
type BoundaryMap = Record<string, BoundaryEntry>;

const IS_WIN = process.platform === "win32";
const SPECIAL_NULL_TARGETS = new Set(["/dev/null", "nul", "$null", "nul:", "con"]);

function boundariesFile(): string {
  const env = process.env.SPYHOP_BOUNDARIES_FILE;
  if (env && env.trim()) return env.trim();
  const appData = process.env.APPDATA || path.join(os.homedir(), "AppData", "Roaming");
  return path.join(appData, "switchdash", "spyhop", "boundaries.json");
}

function norm(p: string): string {
  const resolved = path.resolve(p);
  return IS_WIN ? resolved.toLowerCase() : resolved;
}

/** `child` is `parent` itself or inside it. */
function isInside(parent: string, child: string): boolean {
  const p = norm(parent);
  const c = norm(child);
  if (p === c) return true;
  const rel = path.relative(p, c);
  return rel !== "" && !rel.startsWith("..") && !path.isAbsolute(rel);
}

function readRooms(): string[] {
  try {
    const raw = fs.readFileSync(boundariesFile(), "utf8");
    if (!raw.trim()) return [];
    const parsed = JSON.parse(raw) as BoundaryMap;
    const folders: string[] = [];
    if (parsed && typeof parsed === "object") {
      for (const entry of Object.values(parsed)) {
        if (entry && typeof entry === "object" && typeof entry.folder === "string" && entry.folder.trim()) {
          folders.push(path.resolve(entry.folder.trim()));
        }
      }
    }
    return folders;
  } catch {
    return [];
  }
}

/** The deepest registered room folder containing (or equal to) the working directory. */
function roomFolderFor(cwd: string, folders: string[]): string | null {
  let best: string | null = null;
  for (const folder of folders) {
    if (!isInside(folder, cwd)) continue;
    if (!best || norm(folder).length > norm(best).length) best = folder;
  }
  return best;
}

/** Resolve symlinks in the nearest existing ancestor so links cannot escape the room. */
function realTarget(target: string): string {
  let current = target;
  const tail: string[] = [];
  for (let i = 0; i < 60; i += 1) {
    try {
      const real = fs.realpathSync(current);
      return tail.length ? path.join(real, ...tail.reverse()) : real;
    } catch {
      const parent = path.dirname(current);
      if (parent === current) break;
      tail.push(path.basename(current));
      current = parent;
    }
  }
  return target;
}

function realRoom(room: string): string {
  try {
    return fs.realpathSync(room);
  } catch {
    return room;
  }
}

function insideRoom(room: string, target: string): boolean {
  if (!isInside(room, target)) return false;
  return isInside(realRoom(room), realTarget(target));
}

function deny(message: string): string {
  return `SpySwitch write boundary: ${message}`;
}

function outsideMessage(room: string, what: string): string {
  return deny(
    `${what} is outside this room's folder (${room}). You may read outside it, but you may only create, save, move or modify files inside ${room} and its subfolders.`
  );
}

// ---------- path expansion ----------

type VarMap = Record<string, string>;

function envValue(name: string, vars: VarMap): string | undefined {
  if (Object.prototype.hasOwnProperty.call(vars, name)) return vars[name];
  if (IS_WIN) {
    const key = Object.keys(process.env).find((candidate) => candidate.toLowerCase() === name.toLowerCase());
    if (key && process.env[key] !== undefined) return process.env[key];
  } else if (process.env[name] !== undefined) {
    return process.env[name];
  }
  return undefined;
}

/** Expand ~, %VAR%, $env:VAR, $VAR and ${VAR}. Null when part of it cannot be resolved. */
function expandValue(raw: string, vars: VarMap): string | null {
  let value = String(raw ?? "").trim();
  if (
    (value.startsWith('"') && value.endsWith('"') && value.length >= 2) ||
    (value.startsWith("'") && value.endsWith("'") && value.length >= 2)
  ) {
    value = value.slice(1, -1);
  }
  if (!value) return value;
  let unresolved = false;
  value = value.replace(/\$env:([A-Za-z_][A-Za-z0-9_]*)/gi, (_all, name: string) => {
    const found = envValue(name, vars);
    if (found === undefined) {
      unresolved = true;
      return "";
    }
    return found;
  });
  value = value.replace(/%([A-Za-z_][A-Za-z0-9_]*)%/g, (_all, name: string) => {
    const found = envValue(name, vars);
    if (found === undefined) {
      unresolved = true;
      return "";
    }
    return found;
  });
  value = value.replace(/\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)/g, (_all, a?: string, b?: string) => {
    const name = a || b || "";
    const found = envValue(name, vars);
    if (found === undefined) {
      unresolved = true;
      return "";
    }
    return found;
  });
  if (value.startsWith("~")) value = os.homedir() + value.slice(1);
  if (/\$env:/i.test(value) || /%[A-Za-z_][A-Za-z0-9_]*%/.test(value)) unresolved = true;
  return unresolved ? null : value;
}

type ResolvedPath = { raw: string; abs: string | null };

function resolvePathToken(raw: string, base: string, vars: VarMap): ResolvedPath {
  const expanded = expandValue(raw, vars);
  if (expanded === null || !expanded.trim()) return { raw, abs: null };
  let candidate = expanded;
  if (candidate.length >= 2 && candidate.startsWith('"') && candidate.endsWith('"')) candidate = candidate.slice(1, -1);
  if (candidate.length >= 2 && candidate.startsWith("'") && candidate.endsWith("'")) candidate = candidate.slice(1, -1);
  const abs = path.isAbsolute(candidate) ? path.normalize(candidate) : path.resolve(base, candidate);
  return { raw, abs };
}

function isSpecialNull(raw: string): boolean {
  const lower = raw.trim().replace(/^["']|["']$/g, "").toLowerCase();
  return SPECIAL_NULL_TARGETS.has(lower);
}

// ---------- shell analysis ----------

const PATH_PATTERNS: RegExp[] = [
  /^[A-Za-z]:[\\/]/,
  /^\\\\/,
  /^~(?=$|[\\/])/,
  /^%[A-Za-z_][A-Za-z0-9_]*%/,
  /^\$env:[A-Za-z_]/i,
  /^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?:[\\/]|$)/,
  /^\.\.?([\\/]|$)/,
  /^\/(?!\/)/,
];

function looksLikePathToken(token: string): boolean {
  const value = token.trim();
  if (!value) return false;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) return false;
  if (value.startsWith("-") && !value.includes("=")) return false;
  const eq = value.indexOf("=");
  const candidate = eq > 0 && !/^[A-Za-z]:[\\/]/.test(value) ? value.slice(eq + 1) : value;
  if (!candidate) return false;
  if (isSpecialNull(candidate)) return false;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(candidate)) return false;
  return PATH_PATTERNS.some((pattern) => pattern.test(candidate));
}

/** Split a command into words, keeping quoted text together (quotes stripped). */
function tokenize(segment: string): string[] {
  const tokens: string[] = [];
  let current = "";
  let quote: '"' | "'" | null = null;
  let has = false;
  for (let i = 0; i < segment.length; i += 1) {
    const ch = segment[i];
    if (quote) {
      if (ch === quote) {
        if (quote === "'" && segment[i + 1] === "'") {
          current += "'";
          i += 1;
        } else {
          quote = null;
        }
      } else if (quote === '"' && ch === "\\" && i + 1 < segment.length && ['"', "\\", "$"].includes(segment[i + 1])) {
        current += segment[i + 1];
        i += 1;
      } else {
        current += ch;
      }
      has = true;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      has = true;
      continue;
    }
    if (/\s/.test(ch)) {
      if (has) {
        tokens.push(current);
        current = "";
        has = false;
      }
      continue;
    }
    current += ch;
    has = true;
  }
  if (has) tokens.push(current);
  return tokens;
}

/** Split a shell command into simple commands on top-level ; && || | & and newlines. */
function splitSegments(command: string): string[] {
  const segments: string[] = [];
  let current = "";
  let quote: '"' | "'" | null = null;
  for (let i = 0; i < command.length; i += 1) {
    const ch = command[i];
    if (quote) {
      current += ch;
      if (ch === quote) {
        if (quote === "'" && command[i + 1] === "'") {
          current += command[i + 1];
          i += 1;
        } else {
          quote = null;
        }
      } else if (quote === '"' && ch === "\\" && i + 1 < command.length) {
        current += command[i + 1];
        i += 1;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      current += ch;
      continue;
    }
    const next = command[i + 1] ?? "";
    const prev = command[i - 1] ?? "";
    if (ch === ";" || ch === "\n" || ch === "\r") {
      segments.push(current);
      current = "";
      continue;
    }
    if (ch === "|" ) {
      segments.push(current);
      current = "";
      if (next === "|") i += 1;
      continue;
    }
    if (ch === "&") {
      // `2>&1`, `>&2`, `&>` are redirections, not command separators.
      if (prev === ">" || next === ">") {
        current += ch;
        continue;
      }
      if (commandsEndHere(current)) {
        // A trailing & backgrounds the command; a leading & calls a program.
        if (current.trim()) segments.push(current);
        current = "";
        continue;
      }
    }
    current += ch;
  }
  if (current.trim()) segments.push(current);
  return segments.filter((segment) => segment.trim().length > 0);
}

function commandsEndHere(current: string): boolean {
  return current.trim().length > 0;
}

function collectAssignments(text: string, vars: VarMap): void {
  // $x = 'literal'   $x='literal'   set "x=literal"   set x=literal   x=literal
  const ps = /\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s;|&]+))/g;
  let match: RegExpExecArray | null;
  while ((match = ps.exec(text))) {
    const quoted = match[2] !== undefined || match[3] !== undefined;
    const value = match[2] ?? match[3] ?? match[4] ?? "";
    // An unquoted PowerShell right-hand side is a command (Join-Path, Get-Item…),
    // never a literal path, so only remember it when it plainly looks like one.
    const literalEnough =
      quoted || /[\\/]/.test(value) || /^[A-Za-z]:/.test(value) || /^[~%.]/.test(value) || /^\$env:/i.test(value);
    if (value && literalEnough && !/^\$/.test(value)) vars[match[1]] = value;
  }
  const cmdSet = /\bset\s+(?:"([A-Za-z_][A-Za-z0-9_]*)=([^"]*)"|([A-Za-z_][A-Za-z0-9_]*)=([^\s&|]+))/gi;
  while ((match = cmdSet.exec(text))) {
    const name = match[1] ?? match[3] ?? "";
    const value = match[2] ?? match[4] ?? "";
    if (name && value) vars[name] = value;
  }
  const posix = /(?:^|[;&|\n]\s*)([A-Za-z_][A-Za-z0-9_]*)=(?:"([^"]*)"|'([^']*)'|([^\s;&|]+))/g;
  while ((match = posix.exec(text))) {
    const name = match[1];
    const value = match[2] ?? match[3] ?? match[4] ?? "";
    if (name && value && !/^(if|while|for|then|do)$/.test(name)) vars[name] = value;
  }
}

/** Redirection targets written outside quotes. */
function redirectTargets(command: string): string[] {
  const targets: string[] = [];
  let quote: '"' | "'" | null = null;
  let i = 0;
  while (i < command.length) {
    const ch = command[i];
    if (quote) {
      if (ch === quote) quote = null;
      else if (quote === '"' && ch === "`" && i + 1 < command.length) i += 1;
      i += 1;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      i += 1;
      continue;
    }
    if (ch === ">") {
      // Skip 2>&1 / >&2.
      let j = i + 1;
      if (command[j] === ">") j += 1;
      if (command[j] === "|") j += 1;
      if (command[j] === "&") {
        i = j + 1;
        continue;
      }
      while (j < command.length && /\s/.test(command[j])) j += 1;
      if (j >= command.length) break;
      let target = "";
      const ch2 = command[j];
      if (ch2 === '"' || ch2 === "'") {
        const close = command.indexOf(ch2, j + 1);
        if (close === -1) break;
        target = command.slice(j + 1, close);
        j = close + 1;
      } else {
        while (j < command.length && !/[\s;&|<>()]/.test(command[j])) {
          target += command[j];
          j += 1;
        }
      }
      if (target) targets.push(target);
      i = j;
      continue;
    }
    i += 1;
  }
  return targets;
}

/** Every path-looking token in a segment, with `--flag=path` / `Name=path` handled. */
function pathTokensIn(tokens: string[]): string[] {
  const found: string[] = [];
  for (const token of tokens) {
    if (!token) continue;
    if (token.startsWith("-")) {
      const eq = token.indexOf("=");
      if (eq > 0) {
        const value = token.slice(eq + 1);
        if (looksLikePathToken(value)) found.push(value);
      }
      continue;
    }
    if (looksLikePathToken(token)) {
      const eq = token.indexOf("=");
      if (eq > 0 && !/^[A-Za-z]:[\\/]/.test(token) && looksLikePathToken(token.slice(eq + 1))) {
        found.push(token.slice(eq + 1));
      } else {
        found.push(token);
      }
    }
  }
  return found;
}

/** Raw scan for absolute paths embedded anywhere in the command text. */
function embeddedPathsIn(text: string): string[] {
  const found: string[] = [];
  const patterns = [
    /[A-Za-z]:[\\/][^\s"'`;|&<>()]*/g,
    /\\\\[^\s"'`;|&<>()]+/g,
    /(?:%[A-Za-z_][A-Za-z0-9_]*%|\$env:[A-Za-z_][A-Za-z0-9_]*|\$\{?HOME\}?|\$\{?USERPROFILE\}?)[\\/][^\s"'`;|&<>)]*/gi,
    /~[\\/][^\s"'`;|&<>)]*/g,
    /\/(?:tmp|etc|usr|var|home|root|opt|dev)\/[^\s"'`;|&<>)]*/g,
  ];
  for (const pattern of patterns) {
    const matches = text.match(pattern);
    if (matches) found.push(...matches);
  }
  return found;
}

function pathIsOutside(room: string, raw: string, base: string, vars: VarMap): { outside: boolean; unresolved: boolean } {
  if (isSpecialNull(raw)) return { outside: false, unresolved: false };
  const resolved = resolvePathToken(raw, base, vars);
  if (resolved.abs === null) return { outside: false, unresolved: true };
  return { outside: !insideRoom(room, resolved.abs), unresolved: false };
}

const CD_COMMANDS = new Set(["cd", "set-location", "sl", "chdir", "pushd", "push-location"]);
const COPY_COMMANDS = new Set(["copy-item", "cp", "copy", "xcopy", "robocopy", "cpi"]);
const MOVE_COMMANDS = new Set(["move-item", "mv", "move", "rename-item", "ren", "mi", "rni"]);
const REMOVE_COMMANDS = new Set(["remove-item", "rm", "del", "erase", "rd", "rmdir", "ri"]);
const CREATE_COMMANDS = new Set([
  "new-item",
  "ni",
  "mkdir",
  "md",
  "touch",
  "tee",
  "tee-object",
  "ln",
  "mklink",
  "set-content",
  "add-content",
  "ac",
  "sc",
  "clear-content",
  "clc",
  "out-file",
  "set-item",
  "si",
  "truncate",
  "chmod",
  "chown",
  "chgrp",
  "icacls",
  "takeown",
  "attrib",
  "expand-archive",
  "compress-archive",
]);
const READ_COMMANDS = new Set([
  "get-content",
  "gc",
  "cat",
  "type",
  "get-childitem",
  "gci",
  "ls",
  "dir",
  "get-item",
  "gi",
  "get-itemproperty",
  "gp",
  "test-path",
  "resolve-path",
  "rvpa",
  "select-string",
  "sls",
  "findstr",
  "where",
  "where.exe",
  "which",
  "get-location",
  "gl",
  "pwd",
  "get-filehash",
  "get-acl",
  "stat",
  "file",
  "head",
  "tail",
  "grep",
  "rg",
  "egrep",
  "fgrep",
  "diff",
  "cmp",
  "wc",
  "sort",
  "uniq",
  "cut",
  "awk",
  "jq",
  "tree",
  "find",
  "echo",
  "write-output",
  "write-host",
  "printf",
  "basename",
  "dirname",
  "realpath",
  "readlink",
  "du",
  "df",
  "ps",
  "tasklist",
  "node",
  "python",
  "python3",
  "py",
  "deno",
  "bun",
  "tsc",
  "eslint",
  "prettier",
]);
const WRITE_WORDS = new Set([
  ...COPY_COMMANDS,
  ...MOVE_COMMANDS,
  ...REMOVE_COMMANDS,
  ...CREATE_COMMANDS,
  "rm",
  "sed",
  "perl",
  "dd",
  "patch",
  "git",
  "npm",
  "pnpm",
  "yarn",
  "bun",
  "npx",
  "pip",
  "pip3",
  "pipx",
  "uv",
  "conda",
  "mamba",
  "winget",
  "choco",
  "scoop",
  "msiexec",
  "reg",
  "schtasks",
  "sc.exe",
  "setx",
  "cargo",
  "rustup",
  "go",
  "dotnet",
  "nuget",
  "gem",
  "composer",
  "apt",
  "apt-get",
  "brew",
  "snap",
  "systemctl",
  "service",
  "invoke-webrequest",
  "iwr",
  "invoke-restmethod",
  "irm",
  "curl",
  "wget",
  "start-bitstransfer",
  "tar",
  "unzip",
  "zip",
  "7z",
  "robocopy",
]);

// Values of these flags are data, never paths.
const NON_PATH_VALUE_FLAGS = new Set([
  "value",
  "values",
  "encoding",
  "inputobject",
  "filter",
  "include",
  "exclude",
  "itemtype",
  "name",
  "newname",
  "erroraction",
  "warningaction",
  "informationaction",
  "errorvariable",
  "verbose",
  "stream",
  "delimiter",
  "message",
  "m",
  "comment",
  "description",
  "body",
  "title",
  "subject",
  "content",
  "pattern",
  "regex",
  "replace",
  "format",
  "separator",
  "width",
  "first",
  "last",
  "skip",
  "totalcount",
  "tail",
  "head",
  "max-count",
  "regexp",
  "e",
  "expression",
]);

function flagName(token: string): { name: string; inlineValue: string | null } | null {
  if (!token.startsWith("-")) return null;
  const withoutDashes = token.replace(/^-+/, "");
  if (!withoutDashes) return null;
  if (/^[A-Za-z]:[\\/]/.test(token)) return null;
  const eq = withoutDashes.indexOf("=");
  const colon = IS_WIN ? withoutDashes.indexOf(":") : -1;
  const cut = eq > 0 ? eq : colon > 0 ? colon : -1;
  if (cut > 0) {
    return { name: withoutDashes.slice(0, cut).toLowerCase(), inlineValue: withoutDashes.slice(cut + 1) };
  }
  return { name: withoutDashes.toLowerCase(), inlineValue: null };
}

/** Operands and flag values for one simple command, skipping non-path flag values. */
function operandsOf(tokens: string[]): Array<{ value: string; flag: string | null }> {
  const result: Array<{ value: string; flag: string | null }> = [];
  for (let i = 1; i < tokens.length; i += 1) {
    const token = tokens[i];
    if (token === undefined) continue;
    const flag = flagName(token);
    if (flag) {
      if (flag.inlineValue !== null) {
        result.push({ value: flag.inlineValue, flag: flag.name });
        continue;
      }
      if (NON_PATH_VALUE_FLAGS.has(flag.name)) {
        // The next token is this flag's data, not a path operand.
        if (i + 1 < tokens.length && !tokens[i + 1].startsWith("-")) i += 1;
        continue;
      }
      // Flags that commonly take a path value: keep the next bare token as a flagged operand too.
      if (i + 1 < tokens.length && !tokens[i + 1].startsWith("-") && !looksLikePathToken(tokens[i + 1])) {
        // A bare relative value after a flag (e.g. -Destination out.txt) is still a path operand.
        result.push({ value: tokens[i + 1], flag: flag.name });
        i += 1;
      }
      continue;
    }
    if (/^-[A-Za-z]$/.test(token)) continue;
    result.push({ value: token, flag: null });
  }
  return result;
}

function commandName(token: string): string {
  const base = token.replace(/^["']|["']$/g, "").split(/[\\/]/).pop() || token;
  return base.toLowerCase().replace(/\.(exe|cmd|bat|com|ps1)$/, "");
}

function checkOperandsInside(
  room: string,
  base: string,
  vars: VarMap,
  operands: Array<{ value: string; flag: string | null }>,
  what: string
): string | null {
  for (const operand of operands) {
    const value = operand.value;
    if (!value || isSpecialNull(value)) continue;
    // Only path-like operands can be outside; bare relative names stay in the folder.
    const pathLike =
      looksLikePathToken(value) ||
      operand.flag === "path" ||
      operand.flag === "literalpath" ||
      operand.flag === "filepath" ||
      operand.flag === "destination" ||
      operand.flag === "file";
    if (!pathLike) continue;
    const check = pathIsOutside(room, value, base, vars);
    if (check.outside) return outsideMessage(room, `${what} target "${value}"`);
    if (check.unresolved) {
      return deny(
        `${what} target "${value}" uses a value this boundary cannot verify. Write the path out in full, inside ${room}.`
      );
    }
  }
  return null;
}

function checkCd(room: string, base: string, vars: VarMap, tokens: string[]): string | null {
  const operands = operandsOf(tokens).filter((operand) => !flagName(operand.value));
  if (operands.length === 0) {
    return deny(
      `changing directory without an explicit folder inside ${room} is not allowed (it goes to the home folder). Stay inside ${room}.`
    );
  }
  const target = operands[0].value;
  if (target === "-") {
    return deny(`changing to the previous directory is not allowed. Stay inside ${room}.`);
  }
  const resolved = resolvePathToken(target, base, vars);
  if (resolved.abs === null) {
    return deny(`cannot verify where "cd ${target}" goes. Stay inside ${room}.`);
  }
  if (!insideRoom(room, resolved.abs)) {
    return outsideMessage(room, `changing directory to "${target}"`);
  }
  return null;
}

function checkCopy(room: string, base: string, vars: VarMap, tokens: string[], cmd: string): string | null {
  const positionals: string[] = [];
  let destination: string | null = null;
  for (let i = 1; i < tokens.length; i += 1) {
    const token = tokens[i];
    const flag = flagName(token);
    if (flag) {
      const names = ["destination", "t", "target-directory"];
      if (names.includes(flag.name)) {
        if (flag.inlineValue !== null) destination = flag.inlineValue;
        else {
          destination = tokens[i + 1] ?? null;
          i += 1;
        }
        continue;
      }
      if (["path", "literalpath", "filepath"].includes(flag.name)) {
        if (flag.inlineValue !== null) positionals.push(flag.inlineValue);
        else if (tokens[i + 1] !== undefined && !tokens[i + 1].startsWith("-")) {
          positionals.push(tokens[i + 1]);
          i += 1;
        }
        continue;
      }
      if (flag.inlineValue === null && NON_PATH_VALUE_FLAGS.has(flag.name)) {
        if (tokens[i + 1] !== undefined && !tokens[i + 1].startsWith("-")) i += 1;
        continue;
      }
      // Any other flag (-r, -f, -Recurse, -Force…) is a switch.
      continue;
    }
    positionals.push(token);
  }
  if (!destination && positionals.length >= 2) {
    destination = positionals[positionals.length - 1];
  }
  if (!destination) {
    // Nothing identifiable as a destination: check every path-looking token strictly.
    for (const operand of tokens.slice(1)) {
      if (!looksLikePathToken(operand)) continue;
      const check = pathIsOutside(room, operand, base, vars);
      if (check.outside) return outsideMessage(room, `copy target "${operand}"`);
      if (check.unresolved) return deny(`cannot verify "${operand}" stays inside ${room}.`);
    }
    return null;
  }
  if (isSpecialNull(destination)) return null;
  const check = pathIsOutside(room, destination, base, vars);
  if (check.outside) return outsideMessage(room, `copy destination "${destination}"`);
  if (check.unresolved) {
    return deny(
      `copy destination "${destination}" cannot be verified. Write the destination out in full, inside ${room}.`
    );
  }
  return null;
}

function checkGit(room: string, base: string, vars: VarMap, tokens: string[]): string | null {
  const args = tokens.slice(1);
  let subcommand: string | null = null;
  let subIndex = -1;
  const explicitDirs: string[] = [];
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (subcommand === null) {
      if (token === "-C" || token === "--git-dir" || token === "--work-tree") {
        const value = args[i + 1];
        if (value === undefined) break;
        explicitDirs.push(value);
        i += 1;
        continue;
      }
      if (token.startsWith("-C") && token.length > 2) {
        explicitDirs.push(token.slice(2));
        continue;
      }
      if (token === "-c" || token === "--namespace" || token === "--super-prefix" || token === "--config-env") {
        i += 1;
        continue;
      }
      if (token.startsWith("-")) continue;
      subcommand = token.toLowerCase();
      subIndex = i;
      continue;
    }
  }
  if (!subcommand || subIndex < 0) {
    for (const operand of operandsOf(tokens)) {
      if (!operand.value || !looksLikePathToken(operand.value)) continue;
      const check = pathIsOutside(room, operand.value, base, vars);
      if (check.outside) return outsideMessage(room, `git path "${operand.value}"`);
    }
    return null;
  }
  if (subcommand === "push") {
    return deny('"git push" is not allowed for room agents. Never push to a remote.');
  }
  // `--output=<path>` / `-o <path>` on any git command writes that file.
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (token === "--output" || token === "-o") {
      const value = args[i + 1];
      if (value !== undefined) {
        const check = pathIsOutside(room, value, base, vars);
        if (check.outside) return outsideMessage(room, `git output "${value}"`);
        if (check.unresolved) return deny(`cannot verify git output "${value}" stays inside ${room}.`);
      }
    } else if (token.startsWith("--output=")) {
      const value = token.slice("--output=".length);
      const check = pathIsOutside(room, value, base, vars);
      if (check.outside) return outsideMessage(room, `git output "${value}"`);
      if (check.unresolved) return deny(`cannot verify git output "${value}" stays inside ${room}.`);
    }
  }
  const writeSubcommands = new Set([
    "add",
    "am",
    "apply",
    "branch",
    "checkout",
    "cherry-pick",
    "clean",
    "commit",
    "config",
    "init",
    "merge",
    "mv",
    "pull",
    "rebase",
    "remote",
    "reset",
    "restore",
    "revert",
    "rm",
    "stash",
    "switch",
    "tag",
    "clone",
    "gc",
    "prune",
    "repack",
    "notes",
    "submodule",
    "worktree",
  ]);
  if (!writeSubcommands.has(subcommand)) return null;
  for (const dir of explicitDirs) {
    const resolved = resolvePathToken(dir, base, vars);
    if (resolved.abs === null || !insideRoom(room, resolved.abs)) {
      return outsideMessage(room, `git repository "${dir}"`);
    }
  }
  const rest = args.slice(subIndex + 1);
  if (subcommand === "clone") {
    const positionals = rest.filter((token) => !token.startsWith("-"));
    const dest = positionals[1];
    if (dest) {
      const resolved = resolvePathToken(dest, base, vars);
      if (resolved.abs === null || !insideRoom(room, resolved.abs)) {
        return outsideMessage(room, `git clone destination "${dest}"`);
      }
    } else if (positionals.length > 0) {
      // Clone without a destination writes a new folder into the current directory, which is inside the room.
      return null;
    }
    return null;
  }
  if (subcommand === "config") {
    if (rest.some((token) => /^--(global|system|file)$/i.test(token))) {
      return deny("git config --global / --system / --file would modify files outside the room folder.");
    }
    if (rest.length === 0 || /^--(get|get-all|get-regexp|list)$/i.test(rest[0])) return null;
    if (rest.some((token) => /^--(get|get-all|get-regexp|list)$/i.test(token))) return null;
    // plain `git config name value` writes the repository's own config inside the room.
    return null;
  }
  if (subcommand === "mv" || subcommand === "rm") {
    return checkOperandsInside(room, base, vars, operandsOf(tokens), `git ${subcommand}`);
  }
  if (subcommand === "apply" || subcommand === "am") {
    return null;
  }
  if (subcommand === "add" || subcommand === "restore" || subcommand === "checkout") {
    return checkOperandsInside(room, base, vars, operandsOf(tokens), `git ${subcommand}`);
  }
  return null;
}

/** Check one simple command. Returns a refusal message or null. */
function checkSegment(room: string, base: string, vars: VarMap, tokens: string[]): string | null {
  let index = 0;
  while (index < tokens.length) {
    const token = tokens[index];
    if (token === "&" || token === ".") {
      index += 1;
      continue;
    }
    if (/^\$?[A-Za-z_][A-Za-z0-9_]*=/.test(token) && !cmdExists(token)) {
      index += 1;
      continue;
    }
    break;
  }
  if (index >= tokens.length) return null;
  const cmd = commandName(tokens[index]);
  const simple = tokens.slice(index);

  if (CD_COMMANDS.has(cmd)) return checkCd(room, base, vars, simple);
  if (cmd === "git") return checkGit(room, base, vars, simple);
  if (COPY_COMMANDS.has(cmd)) return checkCopy(room, base, vars, simple, cmd);
  if (MOVE_COMMANDS.has(cmd) || REMOVE_COMMANDS.has(cmd)) {
    return checkOperandsInside(room, base, vars, operandsOf(simple), cmd);
  }
  if (CREATE_COMMANDS.has(cmd)) {
    const operands = operandsOf(simple);
    const direct = checkOperandsInside(room, base, vars, operands, cmd);
    if (direct) return direct;
    return null;
  }
  if (cmd === "sed" || cmd === "perl") {
    const inPlace = simple.some((token) => /^-[A-Za-z]*i/.test(token) || token === "--in-place" || token.startsWith("--in-place="));
    if (inPlace) return checkOperandsInside(room, base, vars, operandsOf(simple), cmd);
    return null;
  }
  if (cmd === "find") {
    if (simple.some((token) => token === "-delete" || token === "-exec" || token === "-execdir" || token === "-ok")) {
      return checkOperandsInside(room, base, vars, operandsOf(simple), "find -delete/-exec");
    }
    return null;
  }
  if (cmd === "xargs") {
    // The xargs command itself decides; check its arguments' outside paths when writing.
    const operands = operandsOf(simple);
    const direct = checkOperandsInside(room, base, vars, operands.filter((o) => o.flag === null), "xargs");
    return direct;
  }
  const codeExecution =
    (["powershell", "pwsh", "cmd", "bash", "sh", "zsh", "wsl"].includes(cmd) && simple.some((t) => /^[-/](c|command|e|encodedcommand)$/i.test(t) || /^[-/][ce]$/i.test(t))) ||
    (["python", "python3", "py", "node", "deno", "bun", "ruby", "php"].includes(cmd) && simple.some((t) => /^-(c|e|p|-eval|-print)$/.test(t) || t === "--eval" || t === "-e" || t === "-c")) ||
    ["invoke-expression", "iex", "eval", "start-process", "saps", "start", "cmdkey", "call"].includes(cmd);
  if (codeExecution) {
    for (const raw of embeddedPathsIn(simple.join(" "))) {
      if (isSpecialNull(raw)) continue;
      const check = pathIsOutside(room, raw, base, vars);
      if (check.outside) {
        return outsideMessage(room, `inline code path "${raw}"`);
      }
    }
    // Inline code without explicit outside paths is usually working in the room.
    return null;
  }
  if (["ssh", "scp", "sftp", "ftp", "rsync", "aws", "gcloud", "az", "kubectl", "helm", "docker", "podman", "terraform", "gh", "wsl"].includes(cmd)) {
    return deny(`"${cmd}" is not allowed in a room session because it can change files outside ${room}.`);
  }
  if (["curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm"].includes(cmd)) {
    // Reading from the web is fine; a download written to an outside path is not.
    for (const raw of pathTokensIn(simple)) {
      const check = pathIsOutside(room, raw, base, vars);
      if (check.outside) return outsideMessage(room, `"${cmd}" path "${raw}"`);
      if (check.unresolved) return deny(`cannot verify "${cmd}" destination "${raw}" stays inside ${room}.`);
    }
    const operands = operandsOf(simple);
    for (const operand of operands) {
      if (!["o", "output", "outfile", "destination", "p", "directory-prefix", "O"].includes(operand.flag ?? "")) continue;
      const check = pathIsOutside(room, operand.value, base, vars);
      if (check.outside) return outsideMessage(room, `download destination "${operand.value}"`);
      if (check.unresolved) return deny(`cannot verify download destination "${operand.value}" stays inside ${room}.`);
    }
    return null;
  }
  if (["pip", "pip3", "pipx", "winget", "choco", "scoop", "msiexec"].includes(cmd)) {
    const verbs = simple.slice(1).filter((token) => !token.startsWith("-")).map((token) => token.toLowerCase());
    if (cmd === "msiexec" || verbs.some((verb) => ["install", "uninstall", "upgrade", "update", "add", "remove"].includes(verb))) {
      return deny(`"${cmd}" installs software outside ${room}. It is not allowed in a room session.`);
    }
    for (const raw of pathTokensIn(simple)) {
      const check = pathIsOutside(room, raw, base, vars);
      if (check.outside) return outsideMessage(room, `"${cmd}" path "${raw}"`);
    }
    return null;
  }
  if (["npm", "pnpm", "yarn", "bun"].includes(cmd)) {
    const lower = simple.map((token) => token.toLowerCase());
    if (lower.some((token) => token === "-g" || token === "--global")) {
      return deny(`"${cmd} --global" installs outside ${room}. It is not allowed in a room session.`);
    }
    if (lower.some((token) => ["publish", "login", "logout", "adduser", "link", "unlink", "cache", "config"].includes(token))) {
      return deny(`"${cmd}" with that command can write outside ${room}. It is not allowed in a room session.`);
    }
    for (const raw of pathTokensIn(simple)) {
      const check = pathIsOutside(room, raw, base, vars);
      if (check.outside) return outsideMessage(room, `"${cmd}" path "${raw}"`);
    }
    const operands = operandsOf(simple);
    for (const operand of operands) {
      if (!["prefix", "cache", "cache-dir", "store-dir", "dir", "global-dir"].includes(operand.flag ?? "")) continue;
      const check = pathIsOutside(room, operand.value, base, vars);
      if (check.outside) return outsideMessage(room, `"${cmd}" location "${operand.value}"`);
    }
    return null;
  }
  if (["reg", "schtasks"].includes(cmd)) {
    const lower = simple.map((token) => token.toLowerCase());
    const writeWords = ["add", "delete", "import", "load", "unload", "restore", "copy", "/create", "/delete", "/change", "/run", "/end", "/add"];
    if (lower.some((token) => writeWords.includes(token)) || (cmd === "reg" && lower.includes("add"))) {
      return deny(`"${cmd}" changes system settings outside ${room}. It is not allowed in a room session.`);
    }
    return null;
  }
  // Any remaining command: if it names an output-like flag with an outside path, block.
  const outputFlags = new Set(["o", "output", "out", "output-dir", "outdir", "dest", "destination", "target-dir", "target-directory", "prefix", "cache-dir", "save-path"]);
  for (const operand of operandsOf(simple)) {
    if (operand.flag && outputFlags.has(operand.flag)) {
      const check = pathIsOutside(room, operand.value, base, vars);
      if (check.outside) return outsideMessage(room, `output path "${operand.value}"`);
    }
  }
  // A command we do not recognise with explicit outside path tokens is treated as reading;
  // if it is also a known writing word somewhere in the segment, refuse.
  const writes = WRITE_WORDS.has(cmd);
  if (writes) {
    for (const raw of pathTokensIn(simple)) {
      const check = pathIsOutside(room, raw, base, vars);
      if (check.outside) return outsideMessage(room, `"${cmd}" path "${raw}"`);
    }
  }
  return null;
}

function cmdExists(token: string): boolean {
  return token.includes("\\") || token.includes("/");
}

/** Check a shell command string against the room boundary. Null when allowed. */
function checkShell(commandRaw: unknown, room: string, cwd: string): string | null {
  const command = typeof commandRaw === "string" ? commandRaw : String(commandRaw ?? "");
  if (!command.trim()) return null;
  const vars: VarMap = {};
  collectAssignments(command, vars);
  const base = cwd || room;

  // Redirections write their target wherever it points.
  for (const target of redirectTargets(command)) {
    if (!target || isSpecialNull(target)) continue;
    const check = pathIsOutside(room, target, base, vars);
    if (check.outside) return outsideMessage(room, `redirection target "${target}"`);
    if (check.unresolved) {
      return deny(`cannot verify the redirection target "${target}" stays inside ${room}. Write the path out in full.`);
    }
  }

  for (const segment of splitSegments(command)) {
    const tokens = tokenize(segment);
    if (tokens.length === 0) continue;
    const refusal = checkSegment(room, base, vars, tokens);
    if (refusal) return refusal;
  }
  return null;
}

// ---------- tool argument checks ----------

function checkFilePathTool(input: unknown, room: string, cwd: string, what: string): string | null {
  let target = "";
  if (typeof input === "string") target = input;
  else if (input && typeof input === "object") {
    const args = input as Record<string, unknown>;
    for (const key of ["path", "filePath", "file_path", "file"]) {
      if (typeof args[key] === "string" && args[key]) {
        target = args[key] as string;
        break;
      }
    }
  }
  if (!target) return deny(`${what} needs an explicit file path.`);
  const vars: VarMap = {};
  const resolved = resolvePathToken(target, cwd, vars);
  if (resolved.abs === null) {
    return deny(`${what} path "${target}" could not be resolved. Write the path out in full, inside ${room}.`);
  }
  if (!insideRoom(room, resolved.abs)) return outsideMessage(room, `${what} path "${target}"`);
  return null;
}

function patchTargetsFrom(input: unknown): string[] {
  let text = "";
  if (typeof input === "string") text = input;
  else if (input && typeof input === "object") {
    const args = input as Record<string, unknown>;
    for (const key of ["patchText", "patch", "input", "text", "diff", "content", "patch_text"]) {
      if (typeof args[key] === "string") text += `\n${args[key] as string}`;
    }
  }
  const targets: string[] = [];
  for (const line of text.split(/\r?\n/)) {
    const match = /^\s*\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$/.exec(line);
    if (match) {
      let target = match[1].trim();
      // Strip a unified-diff style tab + timestamp suffix if present.
      target = target.replace(/\t.*$/, "").trim();
      if (target) targets.push(target);
    }
  }
  if (targets.length === 0) {
    for (const line of text.split(/\r?\n/)) {
      const match = /^\+\+\+\s+(?:b\/)?(.+?)\s*$/.exec(line);
      if (match && match[1] !== "/dev/null") targets.push(match[1].trim());
    }
  }
  return targets;
}

function checkPatchTool(input: unknown, room: string, cwd: string): string | null {
  const targets = patchTargetsFrom(input);
  if (targets.length === 0) {
    return deny("a patch must name the files it adds, updates, deletes or moves.");
  }
  const vars: VarMap = {};
  for (const target of targets) {
    const resolved = resolvePathToken(target, cwd, vars);
    if (resolved.abs === null || !insideRoom(room, resolved.abs)) {
      return outsideMessage(room, `patch target "${target}"`);
    }
  }
  return null;
}

// ---------- plugin entry ----------

function logSetupError(message: string): void {
  try {
    // Only the plugin's own diagnostics; never touches project folders.
    process.stderr.write(`[spyhop-boundary] ${message}\n`);
  } catch {
    // ignore
  }
}

export default {
  id: "spyhop-boundary",
  setup(ctx: any) {
    const fallbackDir = (() => {
      try {
        return path.resolve(String(ctx?.location?.directory ?? process.cwd()));
      } catch {
        return process.cwd();
      }
    })();

    const activeRoom = (context: any): { room: string; cwd: string } | null => {
      const folders = readRooms();
      if (folders.length === 0) return null;
      const cwd = path.resolve(String(context?.directory ?? fallbackDir));
      const room = roomFolderFor(cwd, folders);
      // A session whose working directory is not a room folder is not restricted.
      if (!room) return null;
      return { room, cwd };
    };

    const wrap = (toolName: string, refusal: (args: any) => string | null) => {
      try {
        ctx.tool.transform((editor: any) => {
          try {
            let found: any = null;
            if (typeof editor?.get === "function") found = editor.get(toolName);
            if (!found && typeof editor?.list === "function") {
              try {
                found = editor.list().includes(toolName) ? toolName : null;
              } catch {
                found = null;
              }
            }
            if (!found) return;
            editor.update(toolName, (tool: any) => {
              const original = tool?.execute;
              if (typeof original !== "function") return;
              tool.execute = async (args: any, context: any) => {
                const active = activeRoom(context);
                if (active) {
                  const message = refusal.call(active, args, active);
                  if (message) throw new Error(message);
                }
                return await original(args, context);
              };
            });
          } catch (error) {
            logSetupError(`could not wrap ${toolName}: ${String(error)}`);
          }
        });
      } catch (error) {
        logSetupError(`tool transform unavailable: ${String(error)}`);
      }
    };

    const pathRefusal = (what: string) => (args: any, active: { room: string; cwd: string }) =>
      checkFilePathTool(args, active.room, active.cwd, what);

    wrap("write", pathRefusal("write"));
    wrap("edit", pathRefusal("edit"));
    wrap("multiedit", pathRefusal("edit"));
    wrap("patch", (args: any, active: { room: string; cwd: string }) =>
      checkPatchTool(args, active.room, active.cwd)
    );
    const shellRefusal = (args: any, active: { room: string; cwd: string }) => {
      const command =
        typeof args === "string"
          ? args
          : args && typeof args === "object"
            ? (args.command ?? args.cmd ?? args.script ?? "")
            : "";
      return checkShell(command, active.room, active.cwd);
    };
    wrap("shell", shellRefusal);
    wrap("bash", shellRefusal);
  },
};
