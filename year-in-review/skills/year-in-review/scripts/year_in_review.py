#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Collect a Review Year of activity into one Stats File (JSON) for the year-in-review skill.

Sources (each reports its own status and Coverage; a missing Source is skipped, never fatal):
  claude_code   ~/.claude/projects/**/*.jsonl (CLI, desktop Code tab, mobile; subagents count toward usage)
  cowork        ~/Library/Application Support/Claude/local-agent-mode-sessions/**/audit.jsonl
  claude_ai     a claude.ai data-export zip or folder (conversations.json), only with --claude-export
  github        `gh api graphql` contributionsCollection (needs `gh auth login`)
  gitlab        GitLab REST Events API with GITLAB_TOKEN (GITLAB_HOST, default https://gitlab.com)
  shell         timestamped shell history: zsh EXTENDED_HISTORY, bash HISTTIMEFORMAT, atuin (program names only)
  live:<name>   counts Claude gathered from the session's connectors (Slack, Gmail, ...), via --connectors
Claude's own Bash commands (program names and a few CLI subcommands) and its connector/MCP tool use come from
the Claude Code and Cowork transcripts.

Usage:
  year_in_review.py collect [--year 2026 | --since 2026-01-01 --until 2026-12-31]
                            [--out stats.json] [--claude-export PATH] [--skip SOURCE ...]
                            [--connectors connectors.json]
  year_in_review.py retention [--target-days 400] [--set-days N]
      how long Claude Code keeps transcripts (cleanupPeriodDays) and the projected disk cost of keeping them
      longer; --set-days writes the setting to ~/.claude/settings.json, keeping every other key

Privacy: no prompt or reply text leaves this script except Highlights (short, scrubbed excerpts of human
prompts) and top words. Everything else is counts and project/repo names.
"""
import argparse
import datetime as dt
import glob
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict

SCHEMA = 1
IDLE_GAP_S = 30 * 60  # a gap between events longer than this is idle and adds nothing to active time
HIGHLIGHT_MAX = 140
TYPED_MAX = 600  # prompts longer than this are treated as pastes: no top words, no Highlights
HOME = os.path.expanduser("~")

# ----------------------------------------------------------------------------------------------------------
# Normalised records. Parsers emit these; aggregate() is a pure function over them.
#   prompt:    {"kind":"prompt", "id", "ts", "source", "session", "text", "command"}
#   assistant: {"kind":"assistant", "id", "ts", "source", "session", "model", "usage":{...}, "tools":[...]}
#   session:   {"kind":"session", "id", "source", "surface", "project", "interactive", "subagent"}
# ts is an aware datetime. ids are globally unique per record type; duplicates are dropped by aggregate().
# ----------------------------------------------------------------------------------------------------------


def parse_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:  # one absurd epoch value skips its line, never the whole Source
            return dt.datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def local_date(ts):
    return ts.astimezone().date()


# --- scrubbing -------------------------------------------------------------------------------------------

_SECRET_PATTERNS = [
    r"-----BEGIN [A-Z ]+-----[\s\S]*?(-----END [A-Z ]+-----|$)",
    r"\b(sk|pk|rk)-[A-Za-z0-9_\-]{12,}",
    r"\bsk-ant-[A-Za-z0-9_\-]+",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bglpat-[A-Za-z0-9_\-]{16,}",
    r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_\-]{30,}",
    r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",
    r"(?i:\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+)",
    r"\b[A-Fa-f0-9]{24,}\b",
    r"\b(?=[A-Za-z0-9+_\-]*\d)[A-Za-z0-9+_\-]{32,}={0,2}",
]
_SECRET_RE = re.compile("|".join("(?:%s)" % p for p in _SECRET_PATTERNS))
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://([^/\s?#]+)[^\s]*")
_HOME_RE = re.compile(re.escape(HOME) + r"(?=/|\b)")
_USERS_RE = re.compile(r"/(Users|home)/[^/\s]+")


def scrub(text, limit=HIGHLIGHT_MAX):
    """Make prompt text safe to publish: redact secrets, emails, URL paths and home dirs, then truncate."""
    t = _SECRET_RE.sub("[redacted]", text)
    t = _EMAIL_RE.sub("[email]", t)
    t = _URL_RE.sub(lambda m: m.group(1), t)
    t = _HOME_RE.sub("~", t)
    t = _USERS_RE.sub("~", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        t = t[: limit - 1].rstrip() + "…"
    return t


# --- bash commands and connectors -------------------------------------------------------------------------
# Only program names (and a subcommand for a few CLIs) are kept from a command line, never its arguments: they
# carry paths, hosts and sometimes secrets.

BASH_TOOLS = {"Bash", "mcp__workspace__bash"}
_WRAPPERS = {"sudo", "time", "env", "nohup", "exec", "command", "builtin", "nice", "caffeinate"}
_KEYWORDS = {"do", "done", "then", "else", "elif", "fi", "while", "until", "if", "!", "{", "}", "esac", "(", ")"}
_NOT_COMMANDS = {"for", "case", "select", "function", "in", "return", "local", "declare", "set", "shift",
                 "true", "false", "break", "continue", "[", "[[", "]]", "]", "exit", "wait",
                 "cd", "export", "source", ".", "alias", "unset", "pushd", "popd", "trap", "read", "eval"}
_SUBCOMMANDS = {"git", "gh", "glab", "go", "npm", "pnpm", "yarn", "podman", "docker", "kubectl", "uv", "cargo",
                "brew", "nix", "cf", "wrangler", "terraform", "gcloud", "aws", "make"}
_PROG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")


def _strip_heredocs(cmd):
    """Drop heredoc bodies (they are data, not commands): keep lines up to each <<TAG, skip to TAG."""
    out, end = [], None
    for line in cmd.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m:
            end = m.group(1)
    return "\n".join(out)


def _segments(cmd):
    """Split a command line into simple commands at && || ; | newline $( and backticks, outside quotes."""
    segs, cur, quote, i = [], [], None, 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"':
                cur.append(ch)
                i += 1
                ch = cmd[i] if i < len(cmd) else ""
            cur.append(ch)
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch == "\\":
            cur.append(cmd[i:i + 2])
            i += 1
        elif cmd.startswith(("&&", "||", "$("), i):
            segs.append("".join(cur))
            cur = []
            i += 1
        elif ch in ";|\n`":
            segs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    segs.append("".join(cur))
    return segs


def bash_programs(cmd):
    """Programs a shell command line runs, as (program, subcommand-or-None) pairs, in order."""
    out = []
    for seg in _segments(_strip_heredocs(cmd or "")):
        toks = seg.replace("(", " ").replace(")", " ").split()
        i = 0
        while i < len(toks):
            if toks[i] in _KEYWORDS or toks[i] in _WRAPPERS or re.match(r"^\w+=", toks[i]):
                i += 1
            elif toks[i] in ("timeout", "gtimeout"):  # timeout [OPTIONS] DURATION COMMAND
                i += 1
                while i < len(toks) and toks[i].startswith("-"):
                    i += 2 if toks[i] in ("-s", "-k", "--signal", "--kill-after") else 1
                i += 1
            else:
                break
        if i >= len(toks) or toks[i] in _NOT_COMMANDS:
            continue
        prog = os.path.basename(toks[i].strip("'\""))
        if not _PROG_RE.match(prog) or re.match(r"^[\d.]+[smhd]?$", prog):
            continue
        sub = None
        if prog in _SUBCOMMANDS:
            j = i + 1
            while j < len(toks) and toks[j].startswith("-"):
                j += 2 if toks[j] in ("-C", "-c", "-R", "--repo", "-f") else 1
            if j < len(toks) and _PROG_RE.match(toks[j]):
                sub = toks[j]
        out.append((prog, sub))
    return out


def tool_uses(content):
    """(tool names, bash programs) of one assistant content list."""
    tools, bash = [], []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            tools.append(b.get("name"))
            if b.get("name") in BASH_TOOLS:
                bash.extend(bash_programs((b.get("input") or {}).get("command")))
    return tools, bash


_INTERNAL_SERVERS = {"workspace", "session-info", "cowork", "cowork-onboarding", "dispatch", "plugins", "skills",
                     "mcp-registry", "claude-code-remote", "visualize", "scheduled-tasks", "terminal"}


def connector_name(tool):
    """mcp__<server>__<tool> -> (display name, internal?) or None for a built-in tool."""
    if not tool or not tool.startswith("mcp__"):
        return None
    server = tool.split("__")[1]
    m = re.match(r"^claude_ai_(.+?)(?:_[0-9a-f]{6,})?$", server)
    if m:
        server = m.group(1)
    m = re.match(r"^plugin_[^_]+_(.+)$", server)
    if m:
        server = m.group(1)
    key = server.replace("_", "-").lower()
    if key == "claude-in-chrome":
        return "Claude in Chrome", False
    internal = key.startswith("ccd-") or key in _INTERNAL_SERVERS  # a UUID-named server is a claude.ai connector
    name = server.replace("_", " ") if not re.match(r"^[0-9a-f-]{20,}$", key) else "connector " + key[:8]
    return name, internal


# --- Claude Code ------------------------------------------------------------------------------------------

_COMMAND_RE = re.compile(r"<command-name>\s*/?([^<\s]+)\s*</command-name>")


def project_from_cwd(cwd):
    if not cwd:
        return "unknown"
    root = re.split(r"/\.claude/worktrees/|/\.worktrees/|/\.git/", cwd)[0].rstrip("/")
    if root in (HOME, ""):
        return "~"
    if "/Library/Application Support/Claude/" in root:
        return "Claude app"
    return os.path.basename(root) or root


def _text_of(content):
    """Plain human text of a user message, or None if it is tool output / not human-typed."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(parts) if parts else None
    return None


# Text the harness writes into the user turn; a backstop for lines that carry no machine flag.
_MACHINE_PREFIXES = ("<", "Caveat:", "[Request interrupted", "Base directory for this skill:",
                     "Another Claude session sent a message", "This session is being continued from a previous")
_TASK_NOTICE_RE = re.compile(r'^Task "[^"\n]{1,200}" (completed|failed|was stopped)')


def _machine(d):
    """True when the user line was written by the harness (skill launch, peer message, notice), not a person."""
    origin = (d.get("origin") or {}).get("kind")
    return bool(d.get("isMeta") or d.get("isSynthetic") or d.get("isCompactSummary")
                or d.get("isVisibleInTranscriptOnly") or d.get("promptSource") == "system"
                or (origin and origin != "human"))


def _classify_prompt(text):
    """Returns (is_prompt, command, clean_text). A slash command is returned as a command, never as text."""
    m = _COMMAND_RE.search(text)
    if m:
        return True, m.group(1).lstrip("/"), None
    s = text.lstrip()
    if not s or s.startswith(_MACHINE_PREFIXES) or _TASK_NOTICE_RE.match(s):
        return False, None, None
    return True, None, text


def parse_claude_code_file(path):
    """Yield records from one Claude Code transcript."""
    subagent = "/subagents/" in path
    sessions = {}
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            typ = d.get("type")
            if typ not in ("user", "assistant"):
                continue
            ts = parse_ts(d.get("timestamp"))
            sid = d.get("sessionId") or os.path.basename(path)
            if ts is None:
                continue
            is_side = subagent or bool(d.get("isSidechain"))
            key = sid + (":sub:" + os.path.basename(path) if is_side else "")
            s = sessions.setdefault(key, {"kind": "session", "id": key, "source": "claude_code",
                                          "surface": None, "entrypoint": None, "project": None,
                                          "human": False, "subagent": is_side})
            s["surface"] = s["surface"] or d.get("clientPlatform")
            s["entrypoint"] = s["entrypoint"] or d.get("entrypoint")
            s["project"] = s["project"] or project_from_cwd(d.get("cwd"))
            msg = d.get("message") or {}
            if typ == "assistant":
                usage = msg.get("usage") or {}
                tools, bash = tool_uses(msg.get("content"))
                yield {"kind": "assistant", "id": msg.get("id") or d.get("uuid"), "ts": ts,
                       "source": "claude_code", "session": key, "model": msg.get("model"),
                       "usage": usage, "tools": tools, "bash": bash, "block": d.get("uuid")}
                continue
            origin = (d.get("origin") or {}).get("kind")
            if origin == "human" or d.get("promptSource") == "typed":
                s["human"] = True
            if is_side or _machine(d):
                continue
            text = _text_of(msg.get("content"))
            if text is None:
                continue
            ok, command, clean = _classify_prompt(text)
            if ok:
                yield {"kind": "prompt", "id": d.get("uuid") or "%s:%s" % (key, ts.isoformat()), "ts": ts,
                       "source": "claude_code", "session": key, "text": clean, "command": command}
    for s in sessions.values():
        if s["surface"]:
            surface = s["surface"]
        elif s["entrypoint"] == "sdk-cli" and not s["human"]:
            surface = "automation"
        else:
            surface = "terminal"
        yield {"kind": "session", "id": s["id"], "source": "claude_code", "surface": surface,
               "project": s["project"] or "unknown", "interactive": surface != "automation",
               "subagent": s["subagent"]}


def iter_claude_code(root):
    for path in glob.iglob(os.path.join(root, "**", "*.jsonl"), recursive=True):
        yield from parse_claude_code_file(path)


# --- Cowork -----------------------------------------------------------------------------------------------

def parse_cowork_audit(path):
    sess_dir = os.path.dirname(path)
    sid = os.path.basename(sess_dir)
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            typ = d.get("type")
            ts = parse_ts(d.get("_audit_timestamp") or d.get("timestamp"))
            if ts is None or typ not in ("user", "assistant", "result"):
                continue
            msg = d.get("message") or {}
            if typ == "result":
                # Cowork's per-message usage is a streaming stub; the per-turn result event has the real totals.
                mu = d.get("modelUsage") or {}
                model = max(mu, key=lambda k: (mu[k] or {}).get("outputTokens") or 0) if mu else None
                yield {"kind": "assistant", "id": d.get("uuid") or "%s:result:%s" % (sid, ts.isoformat()),
                       "ts": ts, "source": "cowork", "session": sid,
                       "model": re.sub(r"\[.*\]$", "", model) if model else None,
                       "usage": d.get("usage") or {}, "tools": [], "block": None, "usage_only": True}
                continue
            if typ == "assistant":
                tools, bash = tool_uses(msg.get("content"))
                yield {"kind": "assistant", "id": msg.get("id") or d.get("uuid"), "ts": ts, "source": "cowork",
                       "session": sid, "model": msg.get("model"), "usage": {},
                       "tools": tools, "bash": bash, "block": d.get("uuid")}
            elif d.get("parent_tool_use_id") is None and not _machine(d):
                text = _text_of(msg.get("content"))
                if text is None:
                    continue
                ok, command, clean = _classify_prompt(text)
                if ok:
                    yield {"kind": "prompt", "id": d.get("uuid") or "%s:%s" % (sid, ts.isoformat()), "ts": ts,
                           "source": "cowork", "session": sid, "text": clean, "command": command}
    yield {"kind": "session", "id": sid, "source": "cowork", "surface": "cowork", "project": "Cowork",
           "interactive": True, "subagent": False}


def iter_cowork(root):
    for path in glob.iglob(os.path.join(root, "**", "audit.jsonl"), recursive=True):
        if "/.claude/" in path:  # nested Claude Code copy of the same session
            continue
        yield from parse_cowork_audit(path)


# --- Claude.ai Export (built from the documented conversations.json shape; unproven on a real export) ----

def _load_export(path):
    if os.path.isdir(path):
        with open(os.path.join(path, "conversations.json"), encoding="utf-8") as fh:
            return json.load(fh)
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.endswith("conversations.json"))
        return json.load(io.TextIOWrapper(z.open(name), encoding="utf-8"))


def iter_claude_ai(path):
    for conv in _load_export(path):
        cid = conv.get("uuid") or conv.get("id")
        for i, m in enumerate(conv.get("chat_messages") or []):
            ts = parse_ts(m.get("created_at"))
            if ts is None:
                continue
            text = m.get("text")
            if not text:
                text = "\n".join(b.get("text", "") for b in m.get("content") or [] if isinstance(b, dict))
            mid = m.get("uuid") or "%s:%d" % (cid, i)
            if m.get("sender") == "human":
                yield {"kind": "prompt", "id": mid, "ts": ts, "source": "claude_ai", "session": cid,
                       "text": text, "command": None}
            else:
                yield {"kind": "assistant", "id": mid, "ts": ts, "source": "claude_ai", "session": cid,
                       "model": conv.get("model"), "usage": {}, "tools": [], "block": mid}
        yield {"kind": "session", "id": cid, "source": "claude_ai", "surface": "claude_ai", "project": "Claude.ai",
               "interactive": True, "subagent": False}


# --- aggregation (pure) -----------------------------------------------------------------------------------

_STOP = set("""
the and for that this with you are have not but can what all was from your just about would there their they
will them then than when make like into some more also want need does should could please lets let's it's its
here how use using used get got see one any each other which been were has had did doing done out over only
very really sure okay ok thanks thank yes now new still into onto these those where why who whom our ours
file files code thing things way also again same well work working tell look take give keep run running set
dont don't can't cant isn't doesn't i'm im i've ive youre you're it'd that's thats what's whats there's
""".split())


def _streak(dates):
    best = cur = 0
    prev = None
    for d in sorted(dates):
        cur = cur + 1 if prev is not None and (d - prev).days == 1 else 1
        best = max(best, cur)
        prev = d
    return best


def _coverage(ts_list):
    if not ts_list:
        return None
    days = {local_date(t) for t in ts_list}
    return {"first": min(days).isoformat(), "last": max(days).isoformat(), "active_days": len(days)}


def aggregate(records, since, until):
    """Pure: records -> the "claude" section plus highlights. since/until are local dates, inclusive."""
    prompts, assistants, sessions = {}, {}, {}
    for r in records:
        if r["kind"] == "session":
            prev = sessions.get(r["id"])
            if prev is None or (prev["surface"] == "automation" and r["surface"] != "automation"):
                sessions[r["id"]] = r
            continue
        if not (since <= local_date(r["ts"]) <= until):
            continue
        bucket = prompts if r["kind"] == "prompt" else assistants
        key = (r["source"], r["id"])
        if key in bucket and (r["ts"], r["session"]) < (bucket[key]["ts"], bucket[key]["session"]):
            # replayed history (resume/fork): the earliest copy is the real one, whatever the input order
            bucket[key]["ts"], bucket[key]["session"] = r["ts"], r["session"]
        if r["kind"] == "assistant" and key in bucket:
            # same message streamed as several lines: usage is repeated (or grows), so keep the max of each
            # field once; tool calls are per content block, so union them by block id
            held = bucket[key]["usage"]
            for k, v in (r["usage"] or {}).items():
                if isinstance(v, (int, float)) and v > (held.get(k) or 0):
                    held[k] = v
            if r.get("block") not in bucket[key]["_blocks"]:
                bucket[key]["_blocks"].add(r.get("block"))
                bucket[key]["tools"] = bucket[key]["tools"] + list(r["tools"])
                bucket[key]["bash"] = bucket[key]["bash"] + list(r.get("bash") or [])
            continue
        if key in bucket:
            continue
        item = dict(r)
        if r["kind"] == "assistant":
            item["_blocks"] = {r.get("block")}
            item["usage"] = dict(r["usage"] or {})
            item["tools"] = list(r["tools"])
            item["bash"] = list(r.get("bash") or [])
        bucket[key] = item

    def sess(rec):
        return sessions.get(rec["session"]) or {"surface": "unknown", "project": "unknown",
                                                 "interactive": True, "subagent": False}

    typed = [p for p in prompts.values() if sess(p)["interactive"] and not sess(p)["subagent"]]
    automation_prompts = len(prompts) - len(typed)
    commands = Counter(p["command"] for p in typed if p["command"])
    human = [p for p in typed if not p["command"]]  # prompts are what you asked; slash commands count apart

    daily = defaultdict(lambda: {"prompts": 0, "output_tokens": 0, "sessions": 0})
    monthly = defaultdict(lambda: {"prompts": 0, "output_tokens": 0, "sessions": 0})
    hours, weekdays = [0] * 24, [0] * 7
    for p in human:
        lt = p["ts"].astimezone()
        daily[lt.date().isoformat()]["prompts"] += 1
        monthly[lt.strftime("%Y-%m")]["prompts"] += 1
        hours[lt.hour] += 1
        weekdays[lt.weekday()] += 1

    tokens = Counter()
    models, tools = defaultdict(lambda: {"messages": 0, "output_tokens": 0}), Counter()
    programs, subs = Counter(), defaultdict(Counter)
    by_source = defaultdict(lambda: Counter())
    for a in assistants.values():
        u = a["usage"] or {}
        out = int(u.get("output_tokens") or 0)
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            tokens[k] += int(u.get(k) or 0)
        d = a["ts"].astimezone()
        daily[d.date().isoformat()]["output_tokens"] += out
        monthly[d.strftime("%Y-%m")]["output_tokens"] += out
        m = a.get("model") or "unknown"
        message = not a.get("usage_only")
        if not m.startswith("<") and (message or out):
            models[m]["messages"] += int(message)
            models[m]["output_tokens"] += out
        tools.update(t for t in a["tools"] if t)
        for prog, sub in a.get("bash") or []:
            programs[prog] += 1
            if sub:
                subs[prog][sub] += 1
        by_source[a["source"]]["assistant_messages"] += int(message)
        by_source[a["source"]]["output_tokens"] += out
        by_source[a["source"]]["tool_calls"] += len(a["tools"])

    # sessions: span + active minutes, from every in-window event
    events = defaultdict(list)
    for r in list(prompts.values()) + list(assistants.values()):
        events[r["session"]].append(r["ts"])
    surfaces, projects = Counter(), defaultdict(lambda: {"sessions": 0, "prompts": 0, "output_tokens": 0})
    session_stats = []
    for sid, ts_list in events.items():
        s = sess({"session": sid})
        if s["subagent"]:
            continue
        ts_list.sort()
        gaps = ((b - a).total_seconds() for a, b in zip(ts_list, ts_list[1:]))
        active = sum(g for g in gaps if g <= IDLE_GAP_S)
        start = ts_list[0].astimezone()
        surfaces[s["surface"]] += 1
        if s["interactive"]:
            projects[s["project"]]["sessions"] += 1
            daily[start.date().isoformat()]["sessions"] += 1
            monthly[start.strftime("%Y-%m")]["sessions"] += 1
        session_stats.append({"id": sid, "source": s.get("source"), "project": s["project"], "start": start,
                              "active_min": active / 60, "interactive": s["interactive"]})
        by_source[s.get("source") or "unknown"]["sessions"] += 1
    for p in human:
        projects[sess(p)["project"]]["prompts"] += 1
        by_source[p["source"]]["prompts"] += 1
    for a in assistants.values():
        s = sess(a)
        if s["interactive"]:
            projects[s["project"]]["output_tokens"] += int((a["usage"] or {}).get("output_tokens") or 0)

    interactive_sessions = [s for s in session_stats if s["interactive"]]
    active_dates = {dt.date.fromisoformat(k) for k, v in daily.items() if v["prompts"] or v["sessions"]}
    busiest = max(daily.items(), key=lambda kv: kv[1]["prompts"], default=None)
    longest = max(interactive_sessions, key=lambda s: s["active_min"], default=None)

    words = Counter()
    for p in human:
        # typed prompts only (long ones are mostly pastes); each word counts once per prompt
        if p["text"] and len(p["text"]) <= TYPED_MAX:
            found = re.findall(r"[A-Za-z][A-Za-z'\-]{3,}", scrub(p["text"], limit=TYPED_MAX).lower())
            words.update({w for w in found if w not in _STOP and w not in ("redacted", "email")})

    claude = {
        "totals": {
            "sessions": len(interactive_sessions),
            "automation_sessions": len(session_stats) - len(interactive_sessions),
            "prompts": len(human),
            "slash_commands": sum(commands.values()),
            "automation_prompts": automation_prompts,
            "assistant_messages": sum(1 for a in assistants.values() if not a.get("usage_only")),
            "tool_calls": sum(tools.values()),
            "tokens": dict(tokens),
            "active_days": len(active_dates),
            "longest_streak_days": _streak(active_dates),
            "active_hours": round(sum(s["active_min"] for s in interactive_sessions) / 60, 1),
        },
        "by_source": {k: dict(v) for k, v in sorted(by_source.items())},
        "daily": dict(sorted(daily.items())),
        "monthly": dict(sorted(monthly.items())),
        "hour_of_day": hours,
        "weekday": weekdays,
        "surfaces": dict(surfaces.most_common()),
        "models": dict(sorted(models.items(), key=lambda kv: -kv[1]["messages"])),
        "tools": dict(tools.most_common(25)),
        "bash": {
            "calls": sum(n for t, n in tools.items() if t in BASH_TOOLS),
            "commands": sum(programs.values()),
            "programs": dict(programs.most_common(25)),
            "subcommands": {p: dict(c.most_common(10)) for p, c in
                            sorted(subs.items(), key=lambda kv: -sum(kv[1].values()))[:8]},
        },
        "connectors": _connectors(tools),
        "slash_commands": dict(commands.most_common(15)),
        "projects": [dict(name=k, **v) for k, v in
                     sorted(projects.items(), key=lambda kv: (-kv[1]["prompts"], -kv[1]["sessions"]))[:20]],
        "busiest_day": {"date": busiest[0], **busiest[1]} if busiest else None,
        "longest_session": {"project": longest["project"], "date": longest["start"].date().isoformat(),
                            "active_minutes": round(longest["active_min"])} if longest else None,
        "top_words": dict(words.most_common(30)),
    }
    return claude, pick_highlights(human, interactive_sessions, longest, busiest)


def _connectors(tools):
    per = defaultdict(lambda: {"calls": 0, "internal": False, "tools": Counter()})
    for t, n in tools.items():
        c = connector_name(t)
        if c:
            per[c[0]]["calls"] += n
            per[c[0]]["internal"] = c[1]
            per[c[0]]["tools"][t.split("__", 2)[-1]] += n
    return [{"name": k, "calls": v["calls"], "internal": v["internal"], "top_tools": dict(v["tools"].most_common(5))}
            for k, v in sorted(per.items(), key=lambda kv: -kv[1]["calls"])]


def pick_highlights(human, sessions, longest, busiest):
    texts = sorted((p for p in human if p["text"] and 8 <= len(p["text"].strip()) <= TYPED_MAX),
                   key=lambda p: p["ts"])
    out, seen = [], set()

    def add(kind, p):
        if p is None or p["id"] in seen:
            return
        seen.add(p["id"])
        out.append({"kind": kind, "source": p["source"], "date": p["ts"].astimezone().date().isoformat(),
                    "text": scrub(p["text"])})

    if texts:
        add("first_prompt", texts[0])
        add("last_prompt", texts[-1])
    if longest:
        add("longest_session_opener", next((p for p in texts if p["session"] == longest["id"]), None))
    if busiest:
        add("busiest_day_opener", next((p for p in texts if p["ts"].astimezone().date().isoformat() == busiest[0]),
                                       None))
    if texts:
        add("shortest_prompt", min(texts, key=lambda p: (len(p["text"].strip()), p["ts"])))
    return out


# --- shell history (only timestamped entries: untimed lines can't be placed in the Review Year) -----------

HISTORY_FILES = ("~/.zsh_history", "~/.bash_history")
ATUIN_DB = "~/.local/share/atuin/history.db"
_ZSH_EXT_RE = re.compile(r"^: (\d{9,11}):\d+;(.*)$")


def parse_history_text(text):
    """(timestamped (ts, command) pairs, count of untimed lines) from zsh EXTENDED_HISTORY or bash #epoch text."""
    timed, untimed, pending = [], 0, None
    for line in text.splitlines():
        m = _ZSH_EXT_RE.match(line)
        if m:
            timed.append((dt.datetime.fromtimestamp(int(m.group(1)), tz=dt.timezone.utc), m.group(2)))
            pending = None
        elif re.match(r"^#\d{9,11}$", line):
            pending = dt.datetime.fromtimestamp(int(line[1:]), tz=dt.timezone.utc)
        elif pending is not None:
            timed.append((pending, line))
            pending = None
        elif line.strip() and not (timed and timed[-1][1].endswith("\\")):
            untimed += 1
    return timed, untimed


def _atuin(path):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % os.path.expanduser(path), uri=True)
    try:
        return [(dt.datetime.fromtimestamp(ts / 1e9, tz=dt.timezone.utc), cmd)
                for ts, cmd in con.execute("select timestamp, command from history")]
    finally:
        con.close()


def _second_key(ts, cmd):
    return int(ts.timestamp()), cmd.strip()


def merge_history(atuin_entries, file_entries):
    """atuin records (and imports) the same commands the history files hold, at sub-second precision: a file entry
    is dropped only when atuin has the same command in the same second, as many times as atuin has it."""
    left = Counter(_second_key(ts, c) for ts, c in atuin_entries)
    out = []
    for ts, c in file_entries:
        k = _second_key(ts, c)
        if left[k]:
            left[k] -= 1
        else:
            out.append((ts, c))
    return out


def collect_shell(since, until, files=HISTORY_FILES, atuin=ATUIN_DB):
    def in_window(es):
        return any(since <= ts.astimezone().date() <= until for ts, _ in es)

    entries, untimed, used = [], 0, []
    if os.path.exists(os.path.expanduser(atuin)):
        try:
            entries = _atuin(atuin)
        except Exception as e:  # noqa: BLE001
            log("shell: atuin unreadable: %s" % e)
        if in_window(entries):
            used.append("atuin")
    atuin_entries = list(entries)
    for f in files:
        try:
            with open(os.path.expanduser(f), "rb") as fh:
                t, u = parse_history_text(fh.read().decode("utf-8", errors="replace"))
        except OSError:
            continue
        t = merge_history(atuin_entries, t)
        entries += t
        untimed += u
        if in_window(t):
            used.append(os.path.basename(f))
    return shell_from_entries(entries, untimed, used, since, until)


def shell_from_entries(entries, untimed, used, since, until):
    """Pure: timestamped history entries -> the shell section (program counts only, never command text)."""
    count, daily, hours, programs, subs = 0, Counter(), [0] * 24, Counter(), defaultdict(Counter)
    for ts, cmd in entries:
        lt = ts.astimezone()
        if not (since <= lt.date() <= until):  # every entry counts: two runs in one second are two commands
            continue
        count += 1
        daily[lt.date().isoformat()] += 1
        hours[lt.hour] += 1
        for prog, sub in bash_programs(cmd):
            programs[prog] += 1
            if sub:
                subs[prog][sub] += 1
    if not count:
        note = ("history has %d lines but no timestamps; turn them on (zsh: `setopt EXTENDED_HISTORY`; bash: "
                "`HISTTIMEFORMAT='%%F %%T '`; or use atuin) so next year's review can count it" % untimed
                if untimed else "no timestamped shell history in the Review Year")
        return {"status": "skipped", "note": note}
    active = sorted(daily)
    return {"status": "ok", "from": used,
            "coverage": {"first": active[0], "last": active[-1], "active_days": len(active)},
            "totals": {"commands": count, "active_days": len(active),
                       "longest_streak_days": _streak([dt.date.fromisoformat(d) for d in active])},
            "untimed_lines_ignored": untimed,
            "daily": dict(sorted(daily.items())), "hour_of_day": hours,
            "programs": dict(programs.most_common(25)),
            "subcommands": {p: dict(c.most_common(10)) for p, c in
                            sorted(subs.items(), key=lambda kv: -sum(kv[1].values()))[:8]}}


# --- live connectors (counts Claude gathered from the session's connectors; see SKILL.md) -------------------

def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


_METRIC_RE = re.compile(r"[a-z0-9][a-z0-9_ -]{0,39}")


def _key(k, pattern=_METRIC_RE):
    """A safe lowercased metric, list or connector name, or None: short, plain, and nothing the secret scrubber
    would touch (checked before lowercasing: some secret patterns are case-sensitive)."""
    if not isinstance(k, str) or _SECRET_RE.search(k):
        return None
    k = k.lower()
    return k if pattern.fullmatch(k) and not _SECRET_RE.search(k) else None


_CONNECTOR_RE = re.compile(r"[a-z0-9_-]{1,40}")


def _counts(d):
    return {_key(k): n for k, n in d.items() if _key(k) and _num(n)} if isinstance(d, dict) else {}


def clean_connectors(raw, since, until):
    """Keep only the documented, count-only shape of connectors.json; drop anything else (text, ids, junk)."""
    out = {}
    if not isinstance(raw, dict):
        return out
    lo, hi = since.isoformat()[:7], until.isoformat()[:7]
    for key, v in raw.items():
        key = _key(key, _CONNECTOR_RE)
        if key is None or not isinstance(v, dict):
            continue
        if key in out:
            log("live connectors: duplicate entry %r ignored (names are case-insensitive)" % key)
            continue
        status = v.get("status") if v.get("status") in ("ok", "skipped", "error") else "ok"
        e = {"label": scrub(str(v.get("label") or key), 40), "status": status}
        if isinstance(v.get("note"), str):
            e["note"] = scrub(v["note"], 200)
        e["lower_bound"] = bool(v.get("lower_bound"))
        e["totals"] = _counts(v.get("totals"))
        monthly = {}
        months_in = v.get("monthly") if isinstance(v.get("monthly"), dict) else {}
        for m, row in months_in.items():
            if isinstance(m, str) and re.fullmatch(r"\d{4}-\d{2}", m) and lo <= m <= hi and _counts(row):
                monthly[m] = _counts(row)
        e["monthly"] = dict(sorted(monthly.items()))
        top = {}
        top_in = v.get("top") if isinstance(v.get("top"), dict) else {}
        for list_name, items in top_in.items():
            if _key(list_name) and isinstance(items, list):
                top[_key(list_name)] = [{"name": scrub(str(i["name"]), 60), "count": i["count"]} for i in items[:15]
                                            if isinstance(i, dict) and "name" in i and _num(i.get("count"))]
        e["top"] = top
        if status == "ok" and not e["totals"]:
            e["status"], e["note"] = "error", "no counts given"
        out[key] = e
    return out


# --- forges -----------------------------------------------------------------------------------------------

_GH_QUERY = """
query($from: DateTime!, $to: DateTime!) {
  viewer {
    login
    contributionsCollection(from: $from, to: $to) {
      totalCommitContributions totalPullRequestContributions totalIssueContributions
      totalPullRequestReviewContributions totalRepositoryContributions restrictedContributionsCount
      contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } }
      commitContributionsByRepository(maxRepositories: 25) {
        repository { nameWithOwner isPrivate primaryLanguage { name } } contributions { totalCount }
      }
      pullRequestContributionsByRepository(maxRepositories: 25) {
        repository { nameWithOwner } contributions { totalCount }
      }
    }
  }
}"""


def collect_github(since, until):
    """GitHub contributions for the Review Year (GraphQL; the REST Events API only reaches back ~90 days)."""
    frm = dt.datetime.combine(since, dt.time.min).astimezone().isoformat()
    to = dt.datetime.combine(until, dt.time.max).astimezone().isoformat()
    try:
        res = subprocess.run(["gh", "api", "graphql", "-f", "query=" + _GH_QUERY, "-F", "from=" + frm,
                              "-F", "to=" + to], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"status": "skipped", "note": "gh unavailable: %s" % e}
    if res.returncode != 0:
        return {"status": "error", "note": res.stderr.strip()[:300]}
    try:
        return github_from_graphql(json.loads(res.stdout))
    except (ValueError, KeyError, TypeError, AttributeError) as e:  # rate limit or error payload: skip the Source, not the run
        return {"status": "error", "note": "unexpected GraphQL reply (%s: %s)" % (type(e).__name__, str(e)[:120])}


def github_from_graphql(payload):
    v = payload["data"]["viewer"]
    c = v["contributionsCollection"]
    daily = {d["date"]: d["contributionCount"] for w in c["contributionCalendar"]["weeks"]
             for d in w["contributionDays"]}
    prs = {r["repository"]["nameWithOwner"]: r["contributions"]["totalCount"]
           for r in c["pullRequestContributionsByRepository"]}
    repos, langs = [], Counter()
    for r in c["commitContributionsByRepository"]:
        repo, n = r["repository"], r["contributions"]["totalCount"]
        lang = (repo.get("primaryLanguage") or {}).get("name")
        repos.append({"name": repo["nameWithOwner"], "private": repo["isPrivate"], "language": lang,
                      "commits": n, "pull_requests": prs.get(repo["nameWithOwner"], 0)})
        if lang:
            langs[lang] += n
    active = sorted(dt.date.fromisoformat(d) for d, n in daily.items() if n)
    busiest = max(daily.items(), key=lambda kv: kv[1], default=None)
    return {
        "status": "ok",
        "login": v["login"],
        "coverage": {"first": active[0].isoformat(), "last": active[-1].isoformat(),
                     "active_days": len(active)} if active else None,
        "totals": {
            "contributions": c["contributionCalendar"]["totalContributions"],
            "commits": c["totalCommitContributions"],
            "pull_requests": c["totalPullRequestContributions"],
            "issues": c["totalIssueContributions"],
            "reviews": c["totalPullRequestReviewContributions"],
            "new_repos": c["totalRepositoryContributions"],
            "private_contributions": c["restrictedContributionsCount"],
            "active_days": len(active),
            "longest_streak_days": _streak(active),
        },
        "daily": daily,
        "top_repos": repos,
        "languages": dict(langs.most_common()),
        "busiest_day": {"date": busiest[0], "contributions": busiest[1]} if busiest else None,
    }


def _gitlab_get(host, token, path, params=None):
    url = host.rstrip("/") + "/api/v4" + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read()), r.headers.get("X-Next-Page")


def collect_gitlab(since, until, get=_gitlab_get):
    token = os.environ.get("GITLAB_TOKEN")
    host = os.environ.get("GITLAB_HOST", "https://gitlab.com")
    if not token:
        return {"status": "skipped", "note": "GITLAB_TOKEN not set"}
    try:
        user, _ = get(host, token, "/user")
        events, page = [], "1"
        params = {"after": (since - dt.timedelta(days=1)).isoformat(),
                  "before": (until + dt.timedelta(days=1)).isoformat(), "per_page": 100}
        while page:
            batch, page = get(host, token, "/users/%d/events" % user["id"], dict(params, page=page))
            events.extend(batch)
            if not batch:
                break
        names = {}
        for pid in Counter(e.get("project_id") for e in events if e.get("project_id")).keys():
            if len(names) >= 25:
                break
            try:
                proj, _ = get(host, token, "/projects/%d" % pid)
                names[pid] = proj.get("path_with_namespace") or str(pid)
            except Exception:  # noqa: BLE001 - a project we can no longer see keeps its id
                names[pid] = "project-%d" % pid
    except Exception as e:  # noqa: BLE001 - any API failure skips the Source, never the run
        return {"status": "error", "note": "%s: %s" % (type(e).__name__, str(e)[:200])}
    return gitlab_from_events(user, events, names, host, since, until)


def gitlab_from_events(user, events, names, host, since, until):
    daily, actions, projects, pushes = Counter(), Counter(), Counter(), 0
    for e in events:
        ts = parse_ts(e.get("created_at"))
        if ts is None or not (since <= local_date(ts) <= until):  # the fetch has a day of margin either side
            continue
        daily[local_date(ts).isoformat()] += 1
        actions[e.get("action_name") or "unknown"] += 1
        if e.get("project_id"):
            projects[names.get(e["project_id"], "project-%d" % e["project_id"])] += 1
        pushes += int(((e.get("push_data") or {}).get("commit_count")) or 0)
    active = sorted(dt.date.fromisoformat(d) for d in daily)
    return {
        "status": "ok",
        "host": urllib.parse.urlparse(host).netloc or host,
        "login": user.get("username"),
        "coverage": {"first": active[0].isoformat(), "last": active[-1].isoformat(),
                     "active_days": len(active)} if active else None,
        "totals": {"events": sum(daily.values()), "commits_pushed": pushes, "active_days": len(active),
                   "longest_streak_days": _streak(active)},
        "actions": dict(actions.most_common()),
        "daily": dict(sorted(daily.items())),
        "top_projects": [{"name": k, "events": v} for k, v in projects.most_common(15)],
    }


# --- driver -----------------------------------------------------------------------------------------------

def _source_status(records, name):
    ts = [r["ts"] for r in records if r["kind"] != "session" and r["source"] == name]
    return {"status": "ok" if ts else "empty", "coverage": _coverage(ts)}


def collect(args):
    today = dt.date.today()
    year = args.year or today.year
    since = dt.date.fromisoformat(args.since) if args.since else dt.date(year, 1, 1)
    until = dt.date.fromisoformat(args.until) if args.until else dt.date(year, 12, 31)
    skip = set(args.skip or [])
    sources, records = {}, []

    def take(name, it, note=None):
        if name in skip:
            sources[name] = {"status": "skipped", "note": "--skip"}
            return
        try:
            got = [r for r in it]
        except Exception as e:  # noqa: BLE001
            sources[name] = {"status": "error", "note": "%s: %s" % (type(e).__name__, str(e)[:200])}
            return
        in_window = [r for r in got if r["kind"] == "session" or since <= local_date(r["ts"]) <= until]
        records.extend(in_window)
        sources[name] = _source_status(in_window, name)
        if note:
            sources[name]["note"] = note
        log("%s: %d records" % (name, len(in_window)))

    take("claude_code", iter_claude_code(os.path.expanduser(args.claude_dir)),
         "local transcripts are pruned after cleanupPeriodDays; Coverage may be far shorter than the Review Year")
    take("cowork", iter_cowork(os.path.expanduser(args.cowork_dir)))
    if args.claude_export:
        take("claude_ai", iter_claude_ai(os.path.expanduser(args.claude_export)))
    else:
        sources["claude_ai"] = {"status": "skipped", "note": "pass --claude-export <zip> for claude.ai chats"}

    claude, highlights = aggregate(records, since, until)
    shell = {"status": "skipped", "note": "--skip"} if "shell" in skip else collect_shell(since, until)
    sources["shell"] = {k: shell[k] for k in ("status", "coverage", "note") if k in shell}
    log("shell: %s" % shell["status"])
    live = {}
    if args.connectors:
        try:
            with open(os.path.expanduser(args.connectors), encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raise ValueError("connectors file must be a JSON object keyed by connector")
            live = clean_connectors(raw, since, until)
            if raw and not live:
                raise ValueError("no entry matched the connectors.json shape (lowercase keys, objects of counts)")
        except OSError as e:  # the path stays out of the Stats File
            sources["live"] = {"status": "error", "note": "%s: %s (connectors file)" % (type(e).__name__, e.strerror)}
            log("live connectors: %s" % e)  # the console may name the path; the Stats File does not
        except ValueError as e:
            sources["live"] = {"status": "error", "note": "%s: %s" % (type(e).__name__, str(e)[:160])}
            log("live connectors: %s" % sources["live"]["note"])
        for k, v in live.items():
            sources["live:" + k] = {kk: v[kk] for kk in ("status", "note") if kk in v}
        log("live connectors: %s" % (", ".join("%s=%s" % (k, v["status"]) for k, v in live.items()) or "none"))
    forges = {}
    for name, fn in (("github", collect_github), ("gitlab", collect_gitlab)):
        try:  # a forge that misbehaves becomes an error Source; it never costs the run
            forges[name] = {"status": "skipped", "note": "--skip"} if name in skip else fn(since, until)
        except Exception as e:  # noqa: BLE001
            forges[name] = {"status": "error", "note": "%s: %s" % (type(e).__name__, str(e)[:160])}
    for name, f in forges.items():
        sources[name] = {k: f[k] for k in ("status", "coverage", "note") if k in f}
        log("%s: %s" % (name, f["status"]))

    for d in list(sources.values()) + list(forges.values()):  # notes reach the shared Coverage footer: scrub them
        if isinstance(d.get("note"), str):
            d["note"] = scrub(d["note"], 300)

    combined = defaultdict(lambda: {"claude_prompts": 0, "forge_contributions": 0})
    for d, v in claude["daily"].items():
        combined[d]["claude_prompts"] = v["prompts"]
    for f in forges.values():
        for d, n in (f.get("daily") or {}).items():
            if since.isoformat() <= d <= until.isoformat():
                combined[d]["forge_contributions"] += n

    return {
        "schema": SCHEMA,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "review_year": {"since": since.isoformat(), "until": until.isoformat(),
                        "label": str(year) if not (args.since or args.until) else "%s – %s" % (since, until),
                        "timezone": dt.datetime.now().astimezone().tzname(),
                        "partial": until > today},
        "sources": sources,
        "claude": claude,
        "highlights": highlights,
        "forges": forges,
        "combined_daily": dict(sorted(combined.items())),
        "shell": shell,
        "connectors_live": live,
        "retention": retention_info(args.claude_dir),
    }


# --- transcript retention ---------------------------------------------------------------------------------
# Claude Code deletes local transcripts older than cleanupPeriodDays (default 30). A Review Year needs a year of
# them, so the skill asks whether to raise it, quoting what that would cost in disk space at the current pace.

DEFAULT_CLEANUP_DAYS = 30
SUGGESTED_DAYS = 400  # a full calendar year plus slack to run the review into January
USER_SETTINGS = "~/.claude/settings.json"
MANAGED_SETTINGS = ("/Library/Application Support/ClaudeCode/managed-settings.json",
                    "/etc/claude-code/managed-settings.json")
RECENT_DAYS = 14


def fmt_bytes(n):
    for unit, size in (("TB", 1 << 40), ("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return "%.1f %s" % (n / size, unit)
    return "%d B" % n


def project_storage(day_bytes, today, horizon_days, recent_days=RECENT_DAYS, max_window=None):
    """Pure: bytes written per local day (by file mtime) -> rates and projected size for horizon_days kept.

    avg uses every day since the oldest file, but never more than max_window days (the retention period: a
    straggler older than that can't stretch the window and dilute the rate); recent uses the last recent_days
    only. Usage tends to grow, so the two together give an honest range."""
    later = Counter()
    for d, b in day_bytes.items():  # a future day (restored mtime, clock skew) is bytes on disk today
        later[min(d, today)] += b
    day_bytes = later
    if max_window is not None:  # 0 keeps nothing
        day_bytes = {d: b for d, b in day_bytes.items() if (today - d).days < max_window}
    total = sum(day_bytes.values())
    if not day_bytes or total == 0:
        return {"bytes_on_disk": 0, "days_on_disk": 0, "avg_bytes_per_day": 0, "recent_bytes_per_day": 0,
                "projected_bytes": {"avg": 0, "recent": 0}, "horizon_days": horizon_days}
    oldest = min(day_bytes)
    days = max(1, (today - oldest).days + 1)
    window = min(recent_days, days)
    recent = sum(b for d, b in day_bytes.items() if (today - d).days < window)
    avg_rate, recent_rate = total / days, recent / window
    return {"bytes_on_disk": total, "days_on_disk": days, "oldest_day": oldest.isoformat(),
            "avg_bytes_per_day": round(avg_rate), "recent_bytes_per_day": round(recent_rate),
            "projected_bytes": {"avg": round(avg_rate * horizon_days), "recent": round(recent_rate * horizon_days)},
            "horizon_days": horizon_days}


def _read_cleanup_days(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            v = json.load(fh).get("cleanupPeriodDays")
    except (OSError, ValueError, AttributeError):
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def _summary(proj, target_days, free):
    lo, hi = sorted(proj["projected_bytes"].values())
    cost = fmt_bytes(lo) if fmt_bytes(lo) == fmt_bytes(hi) else "%s–%s" % (fmt_bytes(lo), fmt_bytes(hi))
    window = min(RECENT_DAYS, max(proj["days_on_disk"], 1))
    return ("%s of transcripts cover %s (about %s/day on average, %s/day over the last %s). "
            "Keeping %s would take about %s%s." % (
                fmt_bytes(proj["bytes_on_disk"]), _plural(proj["days_on_disk"], "day"),
                fmt_bytes(proj["avg_bytes_per_day"]), fmt_bytes(proj["recent_bytes_per_day"]),
                _plural(window, "day"), _plural(target_days, "day"), cost,
                "; %s free on this disk" % fmt_bytes(free) if free is not None else ""))


def retention_info(claude_dir, today=None, target_days=SUGGESTED_DAYS, user_settings=USER_SETTINGS,
                   managed=MANAGED_SETTINGS):
    today = today or dt.date.today()
    root = os.path.expanduser(claude_dir)
    day_bytes, oldest_transcript = Counter(), None
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "memory"]  # auto-memory files are never pruned: not part of the rate
        for f in files:
            try:
                st = os.stat(os.path.join(dirpath, f))
            except OSError:
                continue
            day = min(dt.date.fromtimestamp(st.st_mtime), today)  # future mtimes: see project_storage
            day_bytes[day] += st.st_size
            if f.endswith(".jsonl"):
                oldest_transcript = min(day, oldest_transcript or day)
    managed_days = next((d for d in (_read_cleanup_days(p) for p in managed) if d is not None), None)
    user_days = _read_cleanup_days(user_settings)
    effective = managed_days if managed_days is not None else user_days
    window = effective if effective is not None else DEFAULT_CLEANUP_DAYS
    # the rate is measured over the span transcripts actually cover: small files that outlive pruning (aliases,
    # notes) would otherwise stretch it to the retention period, which may just have been raised
    span = min(window, (today - oldest_transcript).days + 1) if oldest_transcript else 0  # no transcripts: no rate
    proj = project_storage(day_bytes, today, target_days, max_window=span)
    year = project_storage(day_bytes, today, 365, max_window=span)
    try:
        free = shutil.disk_usage(root if os.path.isdir(root) else os.path.expanduser("~")).free
    except OSError:
        free = None
    eff = window
    return {
        "claude_dir": claude_dir,
        "settings_file": user_settings,
        "cleanup_period_days": effective,  # None means unset: Claude Code's default applies
        "effective_days": eff,
        "set_by": "managed" if managed_days is not None else "user" if user_days is not None else "default",
        "below_year": eff < 365,
        "suggested_days": target_days,
        "on_disk": {k: proj[k] for k in ("bytes_on_disk", "days_on_disk", "oldest_day") if k in proj},
        "avg_bytes_per_day": proj["avg_bytes_per_day"],
        "recent_bytes_per_day": proj["recent_bytes_per_day"],
        "projected_year_bytes": year["projected_bytes"],
        "projected_suggested_bytes": proj["projected_bytes"],
        "disk_free_bytes": free,
        "summary": _summary(proj, target_days, free),
    }


def set_cleanup_days(days, path=USER_SETTINGS):
    """Set cleanupPeriodDays in the user settings file, keeping every other key; written atomically."""
    if days < 1:
        raise ValueError("cleanupPeriodDays must be at least 1 (0 would stop keeping transcripts)")
    p = os.path.expanduser(path)
    data = {}
    if os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)  # refuse (raise) rather than overwrite a file we can't parse
        if not isinstance(data, dict):
            raise ValueError("%s is not a JSON object" % path)
    data["cleanupPeriodDays"] = days
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".year-in-review.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, p)
    return data


def log(msg):
    print("year-in-review: " + msg, file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="write the Stats File")
    c.add_argument("--year", type=int)
    c.add_argument("--since", help="YYYY-MM-DD (inclusive, local)")
    c.add_argument("--until", help="YYYY-MM-DD (inclusive, local)")
    c.add_argument("--out", default="-", help="output path, - for stdout (default)")
    c.add_argument("--claude-export", help="claude.ai data-export zip or unzipped folder")
    c.add_argument("--claude-dir", default="~/.claude/projects")
    c.add_argument("--cowork-dir", default="~/Library/Application Support/Claude/local-agent-mode-sessions")
    c.add_argument("--skip", action="append", choices=["claude_code", "cowork", "github", "gitlab", "shell"])
    c.add_argument("--connectors", help="connectors.json of counts Claude gathered from live connectors")
    r = sub.add_parser("retention", help="how long transcripts are kept, and the disk cost of keeping more")
    r.add_argument("--claude-dir", default="~/.claude/projects")
    r.add_argument("--target-days", type=int, default=SUGGESTED_DAYS, help="days to project storage for")
    r.add_argument("--set-days", type=int, help="write cleanupPeriodDays to ~/.claude/settings.json (ask first)")
    args = ap.parse_args(argv)
    if args.cmd == "retention":
        if args.set_days is not None:
            set_cleanup_days(args.set_days)
            log("set cleanupPeriodDays=%d in %s" % (args.set_days, USER_SETTINGS))
        print(json.dumps(retention_info(args.claude_dir, target_days=args.set_days or args.target_days), indent=1))
        return
    stats = collect(args)
    text = json.dumps(stats, indent=1, default=str)
    if args.out == "-":
        print(text)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        log("wrote %s" % args.out)


if __name__ == "__main__":
    main()
