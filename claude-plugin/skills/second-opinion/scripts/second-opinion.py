#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.8"
# dependencies = []
# ///
"""The non-judgement half of a Review: run the Reviewer (Muse Code through `muse exec`, Gemini through
`agy --print`, GLM on Synthetic through `octofriend prompt`, or Claude Opus through `claude -p`) over a snapshot
of the Review Target and record what it said. The Author (the coding agent session using the second-opinion skill)
verifies every Finding, writes the Rebuttal and decides; this script only snapshots, runs, parses and records.

Usage (from inside the repo):
  second-opinion.py check [--author AUTHOR]                  each Reviewer on PATH (and credentials where visible),
                                                             git repo with a commit; ok when at least one eligible
                                                             Reviewer (not the Author) can review
  second-opinion.py review diff [--base REF] [--auto]        Findings on the working tree (uncommitted + untracked)
                                                             relative to REF (default HEAD); --auto applies the
                                                             pre-commit threshold and skips small or non-code Diffs
  second-opinion.py review diff --followup RUN_DIR [--auto]  a Follow-up: only what changed since that run's snapshot
                                                             (the fixes), told the earlier Findings and to report only
                                                             what the change breaks or fails to fix; earlier Reviewer first.
                                                             --auto does this by itself when the Ledger has a reviewed run
                                                             chained from this Diff's base, or ending at a base that is on
                                                             this branch but not the default one (--fresh: whole Diff)
  second-opinion.py review plan PLAN.md                      Findings on a Plan, checked against the repo's code
  second-opinion.py gate [--base REF] [--head REF]        the PR Gate's check: is the branch's Diff (merge-base of REF,
                                                             default the repo's default branch, to HEAD or --head REF) Covered by a
                                                             chain of Ledger entries? Prints {required, reason,
                                                             code_lines, chain_end, base, followup?}; exit 0, never
                                                             writes. followup names the run a Follow-up builds on
  second-opinion.py rebut RUN_DIR REBUTTAL.json             the one Rebuttal turn, in the same Reviewer session;
                                                             REBUTTAL.json = [{"finding_id": 1, "argument": "..."}]
  common: [--effort high] [--timeout 1200] [--intent TEXT] [--reviewer random|muse|agy|octo|claude]
          [--author none|muse|agy|octo|claude]

Author & Pick: --author, else $SECOND_OPINION_AUTHOR, else auto-detected from the calling harness's environment
(CLAUDECODE -> claude; ANTIGRAVITY_AGENT / ANTIGRAVITY_CONVERSATION_ID -> agy; MUSE_SESSION_ID -> muse); `none`
disables exclusion. --reviewer, else $SECOND_OPINION_REVIEWER, else random. A random Pick excludes the Author's
own family, shuffles the rest per Review and tries them in that order (the Fallback): each try but the last gets
at most half of the budget left, and the next one takes over when it is unavailable, errors or runs out. A forced
Reviewer gets the whole budget and has no Fallback. `rebut` always goes back to the Reviewer recorded in run.json
(muse for runs from before agy existed).

Every command prints one JSON object on stdout. Exit status: 0 = done; 2 = bad arguments or Rebuttal file (fix
and re-run); 3 = Reviewer unavailable (missing, not signed in, error, timeout or an internal error, for
every Reviewer the Pick allows: the caller fails open); 4 = skipped (no changes, or below the --auto threshold).
SIGTERM or SIGHUP ends a Review with exit 3 too, after killing the Reviewer and removing its worktree.

Isolation: `--disable-write` does not stop shell writes, so the Reviewer never runs in the real checkout. The
working tree (tracked changes and untracked, non-ignored files) is committed to a dangling snapshot through a
temporary index, never touching the real index or stash. Each turn, this script checks that commit out in a
fresh detached worktree inside the run directory (`git worktree add --detach`) and hands it to muse with
`-w existing`; muse leaves a caller-owned worktree alone, and the script removes it after the turn, whatever
the outcome. (`-w create` is out: since muse 1.4.3 its sandbox may not create .git/worktrees/ entries.) Turn 2
resumes the same session in a new worktree of the same snapshot. No branches are created.
agy has no write switch at all, so it always runs with `--sandbox` (shell writes outside its workspace and temp
dirs are refused) and a deny rule on its file-writing tools (which the sandbox does not cover), with the worktree
as its cwd; the sandbox also keeps git away from the repository metadata, so agy reads the snapshot's files but
cannot run git. Turn 2 recreates the worktree at the same path so `--conversation` resumes in the same workspace.
agy waits forever for an OAuth login when it is signed out, so output that opens with "Authentication required"
ends the turn at once.
octo (`octofriend prompt`) is one model call with no tools: it reads and writes nothing, so it gets no worktree.
Its prompt carries the Diff and the full new version of each changed code file (or, when that does not fit in
one argv string, the Diff with 25 lines of context); a Plan Review sends the Plan alone. --effort becomes its
reasoning_effort: low, or high from medium up (GLM-5.3 takes no medium, and octo cannot ask for max). It keeps no session, so its Rebuttal turn repeats turn 1's request and answer. It reads its config only from $HOME,
so it runs with a private HOME in the run directory whose config names GLM-5.3 on Synthetic ($SYNTHETIC_API_KEY).
claude (`claude -p`) runs in `--safe-mode` with `--setting-sources ""` (no user/project/local settings.json,
CLAUDE.md, plugins, hooks, skills or MCPs, while keeping OAuth auth) with `--tools Read,Grep,Glob,Bash`,
`--permission-mode dontAsk`, `--permission-prompts none`, and an OS sandbox (`sandbox.enabled`,
`allowUnsandboxedCommands: false`, `denyWrite: [<git-common-dir>]`) that blocks writes to $HOME, the real
checkout, `.git/` metadata and outbound network while keeping read-only git and in-tree test runs working. Its
snapshot worktree lives under the system temp directory (outside `<git-common-dir>` so `denyWrite` leaves the
disposable tree writable for tests), its prompt arrives on stdin (no argv cap), and Turn 2 recreates the same
worktree path so `--resume` continues the session.

Ledger: every `review diff` attempt (reviewed, skipped or unavailable) appends one JSON line to
<git-common-dir>/second-opinion/ledger.jsonl: {tree, base_tree, base, status, code_lines, run, at}. A failed
write is swallowed and never changes the exit status or stdout. Plan Reviews write no entry.

The 20-minute budget covers the review and the Rebuttal together. Runs are kept in <git-dir>/second-opinion/.
Python 3.8+, stdlib only. Runs through `uv run --script` (PEP 723 metadata above); `python3 second-opinion.py`
works too.
"""
import argparse, json, os, random, re, shutil, signal, subprocess, sys, tempfile, time, uuid

LEDGER_STATUSES = ("reviewed", "skipped", "unavailable")
EXIT_OK, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_SKIPPED = 0, 2, 3, 4
MIN_CODE_LINES = 20
LARGE_DIFF_LINES = 400  # a Review of more code lines than this earns a warning: review per commit instead
MAX_INNER = 15  # of those, trees a later entry builds on that are measured too
MAX_WALK_BACK = 50  # Ledger links --auto walks back from the base to find the reviewed run a Follow-up builds on
MAX_ENDS = 100  # reachable trees the gate measures against HEAD (those with HEAD's code come first)
PROMPT_CAP = 150_000
NON_CODE_EXT = {".md", ".mdx", ".txt", ".rst", ".adoc", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
                ".conf", ".csv", ".lock", ".sum", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf"}
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "go.sum", "Cargo.lock", "poetry.lock",
             "uv.lock", "flake.lock", "Gemfile.lock", "composer.lock"}
OMITTED_NOTE = "[not UTF-8, so its content is left out; read the file in your working directory]\n"
SEVERITIES = ("bug", "risk", "test-gap", "design", "nit")
ADVISORY = {"test-gap", "design"}  # never block; a nit never reaches the Author; anything else (bug, risk, or a
                                   # severity outside the schema) blocks, so a surprise label fails closed
MUSE_FLAGS = ["--json", "--disable-write", "--disable-web-tools", "--no-foreign-personal-context"]
REVIEWERS = ("muse", "agy", "octo", "claude")
BINARIES = {"muse": "muse", "agy": "agy", "octo": "octofriend", "claude": "claude"}
VERSION_ARGS = {"muse": ["--version"], "agy": ["--version"], "octo": ["version"], "claude": ["--version"]}
FIXED_WORKTREE = {"agy", "claude"}  # session history is keyed by cwd, so turn 2 recreates the same path
AGY_MODEL = "gemini-4-neon"  # a Gemini model only: agy also serves Claude models, which would confuse family picks
AGY_TIER = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh",
            "ultra": "xhigh"}  # --effort becomes the model's tier suffix
# --sandbox covers the shell only: agy's own file tools still write outside the workspace (into any git checkout)
# unless a deny rule stops them. The web and MCP denials match muse's --disable-web-tools.
AGY_DENY = ["write_file(*)", "unsandboxed(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]
AGY_FLAGS = ["--sandbox", "--settings", json.dumps({"permissions": {"deny": AGY_DENY}}), "--output-format", "json",
             "--disable-slash-commands"]
ARGV_PROMPT_BYTES = 120_000  # agy's and octo's prompt is one argv string, and Linux caps one at 128 KiB
AGY_LOGIN_MARKER = "Authentication required"  # how a signed-out agy opens its output, before it waits
AGY_GIT_NOTE = ("Note: your sandbox keeps git away from this snapshot's repository metadata, so git commands fail "
                "here. The files in your working directory are the new version, and the Diff below is the change.\n\n")
# octo is octofriend's `prompt` subcommand: one model call with no tools, so it cannot read or write anything and
# sees only what the prompt holds. It reads its config from $HOME only (it ignores --config), so the script hands it
# a private HOME with one model in it: GLM on Synthetic, never a Claude model.
OCTO_MODEL = "hf:zai-org/GLM-5.3"
OCTO_URL = "https://api.synthetic.new/v1"
OCTO_KEY = "SYNTHETIC_API_KEY"
OCTO_NICKNAME = "reviewer"
# --effort becomes reasoning_effort. GLM-5.3 takes only low, high and max (anything else is an error), and octo's
# config cannot say max: leaving it out means max, which ran out of output tokens before answering a 508-line Diff
OCTO_REASONING = {"minimal": "low", "low": "low", "medium": "high", "high": "high", "xhigh": "high", "max": "high",
                  "ultra": "high"}
OCTO_WIDE_CONTEXT = 25  # context lines around each change when the full files do not fit
OCTO_SYSTEM = ("Reply with exactly one JSON object and nothing else: no Markdown fence, no text before or after it. "
               "It must match this JSON Schema:\n")
# claude is Claude Code's `-p` print mode, running Opus in --safe-mode (drops user CLAUDE.md, plugins, hooks, skills
# and MCPs while keeping OAuth auth) with Read/Grep/Glob and OS-sandboxed Bash (denyWrite on git-common-dir stops
# git tag/branch/commit from touching the real repo's metadata while git log/diff/blame and tests still work).
CLAUDE_MODEL = "opus"
CLAUDE_EFFORT = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
                 "max": "max", "ultra": "max"}
CLAUDE_TOOLS = "Read,Grep,Glob,Bash"
CLAUDE_DENY = ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent"]
CLAUDE_FLAGS = ["-p", "--safe-mode", "--setting-sources", "", "--no-chrome", "--strict-mcp-config",
                "--disable-slash-commands", "--tools", CLAUDE_TOOLS, "--permission-mode", "dontAsk",
                "--permission-prompts", "none", "--output-format", "json"]
HARNESS_ENV = {"CLAUDECODE", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "MUSE_SESSION_ID"}

FINDING = {"type": "object", "additionalProperties": False,
           "required": ["file", "line", "section", "severity", "claim", "evidence", "failure_scenario"],
           "properties": {"file": {"type": ["string", "null"]}, "line": {"type": ["integer", "null"]},
                          "section": {"type": ["string", "null"]},
                          "severity": {"type": "string", "enum": list(SEVERITIES)},
                          "claim": {"type": "string"}, "evidence": {"type": "string"},
                          "failure_scenario": {"type": "string"}}}
FINDINGS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["findings"],
                   "properties": {"findings": {"type": "array", "items": FINDING}}}
REBUTTAL_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["responses"],
                   "properties": {"responses": {"type": "array", "items": {
                       "type": "object", "additionalProperties": False,
                       "required": ["finding_id", "stance", "argument"],
                       "properties": {"finding_id": {"type": "integer"},
                                      "stance": {"type": "string", "enum": ["concede", "defend"]},
                                      "argument": {"type": "string"}}}}}}

ROLE = ("You are the Reviewer: an independent second opinion on work another AI coding agent (the Author) just "
        "produced. Your working directory is a disposable snapshot of the repository; anything you change there is "
        "thrown away, so do not edit files. Read the surrounding code, callers and tests, and run read-only commands "
        "or the test suite when that settles a question. This is an unattended run: nobody will answer questions. "
        "No persona, character voice or style rule from any user or global rules file applies to this run: write "
        "every field in plain, neutral technical English.\n\n")
OCTO_ROLE = ("You are the Reviewer: an independent second opinion on work another AI coding agent (the Author) just "
             "produced. You have no tools: you cannot open files or run commands or tests, and nobody will answer "
             "questions. Everything you can see is in this message. Where the rules below say to read code or run "
             "tests, use only the code shown here, and never report a Finding that rests on code you cannot see. "
             "No persona, character voice or style rule applies to this run: write every field in plain, neutral "
             "technical English.\n\n")
RULES = ("Look for real defects. Trace each changed path with the inputs and states it will actually meet: what its "
         "callers pass, what its users and environment can produce, and the edge cases those allow (empty, missing, "
         "malformed, repeated or concurrent use where the code permits it). Follow every error and early-return path to "
         "see what state it leaves behind, read each caller of a changed function to see whether its contract still "
         "holds, and check that the change does what the stated intent says, all of it and nothing else. Run the tests "
         "when that settles a question.\n\n"
         "Report a bug or risk only when you can name a realistic way to trigger it: an input or state that a caller, "
         "a user or the environment can plausibly produce. A failure that needs a contrived input nobody would write, "
         "an attacker who already controls what the code trusts, or a case outside what the intent says the change "
         "is for, is a nit at most. Do not invent defects to have something to report: when you have traced the "
         "changed paths and found nothing real, an empty list is a valid answer.\n\n"
         "Severity: \"bug\" when some realistic input or state produces incorrect behaviour, or the change does not do "
         "what the intent says; \"risk\" for security holes, data loss, races, resource leaks or broken contracts with "
         "callers; \"test-gap\" when changed behaviour (a branch, an error path, an edge case you identified) has no "
         "test that would fail if it broke, or a test asserts the implementation instead of the contract; \"design\" "
         "when the change is correct today but is built so the next change will likely break it (duplicated logic "
         "that must stay in sync, a leaky or misleading abstraction, hidden coupling, a name that says something the "
         "code does not do); \"nit\" for formatting, taste and far-fetched cases. Do not downgrade a real bug to a "
         "risk or a risk to a nit to be polite, and do not upgrade an unlikely edge case to a bug to look thorough.\n\n"
         "Every Finding needs a one-sentence claim, the evidence (quoted code or the reasoning that shows it) and a "
         "concrete failure scenario: the input, state or future edit, and what goes wrong. Check each claim against "
         "the code before you report it; a guard or caller you did not read is not evidence, and the Author will "
         "verify every Finding and argue back against weak ones.\n\n")
FOLLOWUP_RULES = ("This is a follow-up Review. An earlier Review of this work reported the Findings listed below, and "
                  "the Author has since changed the code: fixes for the ones it confirmed, and possibly new work. "
                  "Review every line this Diff adds or changes. Everything outside this "
                  "Diff was already reviewed. Report a Finding only when a line this Diff adds or changes introduces "
                  "a defect, or when a change meant to fix an earlier Finding does not fix it. Do not report on code "
                  "this Diff leaves alone, and do not repeat an earlier Finding the Author did not change code for: "
                  "it was rejected or waived.\n\n")


def out(obj, code=EXIT_OK):
    print(json.dumps(obj, indent=2))
    sys.exit(code)


def unavailable(reason, **extra):
    out({"status": "unavailable", "reason": reason, **extra}, EXIT_UNAVAILABLE)


def git(*args, env=None):
    # git output is not always UTF-8; a stray byte becomes U+FFFD rather than failing the Review
    return subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace", env=env,
                          check=True).stdout.strip()


def repo_root():
    try:
        return git("rev-parse", "--show-toplevel")
    except subprocess.CalledProcessError:
        unavailable("not inside a git repository")


def repo_problems():
    try:
        git("rev-parse", "--show-toplevel")
        git("rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError:
        return ["not inside a git repository with at least one commit"]
    return []


def detect_authors():
    """Which Reviewer families appear in the calling harness's environment (all of them, so nested harnesses never
    silently disable exclusion and let either family review its own work)."""
    found = []
    if os.environ.get("CLAUDECODE"):
        found.append("claude")
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        found.append("agy")
    if os.environ.get("MUSE_SESSION_ID"):
        found.append("muse")
    return tuple(found)


def resolve_authors(a=None):
    """Tuple of Author families to exclude from random Picks (empty when none). --author beats
    $SECOND_OPINION_AUTHOR, which beats harness env auto-detection; `none` disables exclusion. Exits 2 on unknown."""
    choice = (getattr(a, "author", None) if a is not None else None) or os.environ.get("SECOND_OPINION_AUTHOR")
    if not choice:
        return detect_authors()
    if choice == "none":
        return ()
    if choice not in REVIEWERS:
        out({"status": "error", "reason": f"unknown Author {choice!r}: use none, " + ", ".join(REVIEWERS)},
            EXIT_USAGE)
    return (choice,)


def author_label(authors):
    """Compact string representation of resolved Authors for JSON output and run.json, or None when empty."""
    return ",".join(authors) if authors else None


def reviewer_problems(name):
    """What stops this Reviewer before it runs. agy's and claude's OAuth logins are not probed here: their runners
    catch a signed-out error so `--auto` skips stay fast."""
    found = []
    if name == "muse":
        if not shutil.which("muse"):
            found.append("muse is not on PATH (install: curl -fsSL https://dev.meta.ai/install.sh | sh)")
        auth = os.path.expanduser("~/.config/muse/auth.json")
        if not os.environ.get("META_API_KEY") and not os.path.exists(auth):
            found.append("no Muse credentials: run `muse login` or set META_API_KEY")
    elif name == "agy":
        if not shutil.which("agy"):
            found.append("agy is not on PATH (install the Antigravity CLI)")
    elif name == "octo":
        if not shutil.which(BINARIES["octo"]):
            found.append("octofriend is not on PATH (install: npm install --global octofriend)")
        if not os.environ.get(OCTO_KEY):
            found.append(f"no Synthetic key: set {OCTO_KEY}")
    elif name == "claude":
        if not shutil.which(BINARIES["claude"]):
            found.append("claude is not on PATH (install: curl -fsSL https://claude.ai/install.sh | bash)")
    return found


def pick(a, authors=()):
    """(Reviewers in the order to try them, forced?). Exits 2 on an unknown name. Random Picks exclude every
    Author family. A Follow-up goes to the earlier run's Reviewer first (unless it is in authors), with the Fallback
    behind it, unless --reviewer forces one."""
    pool = [r for r in REVIEWERS if r not in authors]
    prior = getattr(a, "prior", None)
    if prior and not getattr(a, "reviewer", None) and prior.get("reviewer", "muse") in pool:
        first = prior.get("reviewer", "muse")
        return [first] + random.sample([r for r in pool if r != first], len(pool) - 1), False
    choice = getattr(a, "reviewer", None) or os.environ.get("SECOND_OPINION_REVIEWER") or "random"
    if choice not in ("random", *REVIEWERS):
        out({"status": "error", "reason": f"unknown Reviewer {choice!r}: use random, " + ", ".join(REVIEWERS)},
            EXIT_USAGE)
    if choice == "random":
        return random.sample(pool, len(pool)), False
    return [choice], True


def snapshot():
    """Commit the working tree (tracked changes + untracked, non-ignored files) without touching the index."""
    fd, index = tempfile.mkstemp(prefix="second-opinion-index-")
    os.close(fd)
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        git("read-tree", "HEAD", env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env)
    finally:
        os.unlink(index)
    return git("-c", "user.name=second-opinion", "-c", "user.email=second-opinion@localhost",
               "commit-tree", tree, "-p", "HEAD", "-m", "second-opinion snapshot")


def is_code(path):
    name = os.path.basename(path)
    return name not in LOCKFILES and os.path.splitext(name)[1].lower() not in NON_CODE_EXT


def numstat_records(base, snap):
    """(added, deleted, path) per changed file, from `git diff --numstat -z`. A rename or copy is listed as
    `added\\tdeleted\\t\\0src\\0dst\\0` (the plain form prints `dir/{a => b}`, which is no path), and its path is
    the destination: that is what is_code must judge. Same order as the file sections of `git diff`."""
    fields = subprocess.run(["git", "diff", "--numstat", "-z", base, snap], capture_output=True,
                            check=True).stdout.split(b"\0")
    records, i = [], 0
    while i < len(fields) and fields[i]:
        added, deleted, path = fields[i].decode("utf-8", "replace").split("\t", 2)
        i += 1
        if path == "":
            path = fields[i + 1].decode("utf-8", "replace")
            i += 2
        records.append((added, deleted, path))
    return records


def diff_stats(base, snap):
    """The stats and the Diff text. A file whose part of the Diff is not UTF-8 is binary that git took for text
    (no NUL byte, e.g. a raw audio fixture): the Diff keeps its header line only, and it counts as no code."""
    numstat = numstat_records(base, snap)
    raw = subprocess.run(["git", "diff", base, snap], capture_output=True, check=True).stdout
    parts = [p for p in re.split(rb"(?m)^(?=diff --git )", raw) if p]
    paired = len(parts) == len(numstat)  # git lists the files in the same order in both
    files, code_files, code_lines, omitted, kept = [], [], 0, [], []
    for i, (added, deleted, path) in enumerate(numstat):
        files.append(path)
        try:
            kept.append(parts[i].decode("utf-8") if paired else "")
        except UnicodeDecodeError:
            omitted.append(path)
            kept.append(parts[i].split(b"\n", 1)[0].decode("utf-8", "replace") + "\n" + OMITTED_NOTE)
            continue
        if is_code(path):
            code_files.append(path)
            code_lines += 0 if added == "-" else int(added) + int(deleted)
    diff = "".join(kept) if paired else raw.decode("utf-8", "replace")  # cannot pair them up: keep every byte
    return {"files": files, "code_files": code_files, "code_lines": code_lines, "omitted": omitted}, diff.strip()


def diff_base(a):
    prior = getattr(a, "prior", None)
    if prior and not getattr(a, "own_base", False):  # a Follow-up: the Diff since the earlier Review's snapshot
        return prior["snapshot"]
    return git("rev-parse", "HEAD") if a.base == "HEAD" else git("merge-base", a.base, "HEAD")


def load_followup(a):
    """The earlier run a Follow-up builds on (its run.json), or None. Exits 2 when it cannot be one."""
    if not getattr(a, "followup", None):
        return None
    def bad(reason):
        out({"status": "error", "reason": f"--followup {a.followup}: {reason}"}, EXIT_USAGE)
    if a.base != "HEAD":
        bad("--base cannot be combined with --followup: the base is that run's snapshot")
    try:
        with open(os.path.join(a.followup, "run.json"), encoding="utf-8") as f:
            prior = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        bad(f"not a run directory with a readable run.json ({e})")
    if not isinstance(prior, dict) or prior.get("target") != "diff" or not isinstance(prior.get("snapshot"), str):
        bad("not a Diff Review")
    if not ref_exists(prior["snapshot"]):
        bad(f"its snapshot {prior['snapshot'][:12]} is gone from this repository; run a fresh Review instead")
    return prior


def live_run(e):
    """The run directory of a reviewed Ledger entry whose run.json and snapshot are still there, else None."""
    run = e.get("run")
    if e.get("status") != "reviewed" or not isinstance(run, str):
        return None
    try:
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    ok = isinstance(meta, dict) and meta.get("target") == "diff" and isinstance(meta.get("snapshot"), str)
    return run if ok and ref_exists(meta["snapshot"]) else None


def branch_forks(commit):
    """The trees where this branch left the default branch (the PR Gate's lookup, and its local branch too, which
    can be ahead of the remote one): the empty tree where they share no history. None when the commit is already on
    either, or there is no default branch."""
    default = resolve_base(None)
    if default is None:
        return None
    local = default[len("origin/"):] if default.startswith("origin/") else None
    refs = [default] + ([local] if local and ref_exists(local) else [])
    if any(subprocess.run(["git", "merge-base", "--is-ancestor", commit, r], capture_output=True).returncode == 0
           for r in refs):
        return None
    forks = []
    for r in refs:
        try:
            forks.append(git("rev-parse", git("merge-base", r, "HEAD") + "^{tree}"))
        except subprocess.CalledProcessError:
            forks.append(empty_tree())
    return forks


def auto_followup(a):
    """Under --auto: the run a Follow-up builds on, or None (also under --fresh). First the newest reviewed run
    whose Ledger chain starts at this Diff's base (the same work reviewed again). Else, when the base is a commit
    of this branch and not of the default branch, the nearest reviewed run whose chain ends at the base, past
    skipped and unavailable entries like the gate (fixes committed after a Review). A base on the default branch
    is never followed back, and the walk stops where the branch left it: a fresh branch can start on a tree that
    a merged PR's last Review ended at."""
    if not a.auto or a.fresh or a.target != "diff":
        return None
    trees, found = Trees(), None
    try:  # trees link by the gate's key, so an untracked scratch file in one snapshot does not break the chain
        base = diff_base(a)
        start = git("rev-parse", base + "^{tree}")
        trees.restrict([start, git("rev-parse", "HEAD^{tree}")])
        ledger = read_ledger()
        reach = {trees.key(start)}
        for e in ledger:  # in order, so a chain grows as its entries were written
            k = trees.key(e["tree"])
            if k is not None and trees.key(e["base_tree"]) in reach:
                reach.add(k)
                found = live_run(e) or found
        forks = None if found else branch_forks(base)
        if forks is None:
            return found
        stop = {trees.key(f) for f in forks}  # a Review ending there is from before this branch: never follow it
        k, seen = trees.key(start), set()
        while k is not None and k not in stop and k not in seen and len(seen) < MAX_WALK_BACK:
            seen.add(k)
            at = [e for e in ledger if trees.key(e["tree"]) == k]
            if not at:
                break
            runs = [r for r in map(live_run, at) if r]
            if runs:
                a.own_base = True  # the Diff keeps its base: the links walked past are already Covered
                return runs[-1]  # the newest reviewed run at this tree
            k = trees.key(at[-1]["base_tree"])  # a skipped or unavailable link: one step further back
    finally:
        trees.close()
    return found


def ledger_path():
    return os.path.join(git("rev-parse", "--path-format=absolute", "--git-common-dir"), "second-opinion",
                        "ledger.jsonl")


def log_attempt(a, status, snap=None, base=None, stats=None, run=None):
    """Append one Ledger line for a `review diff` attempt. Best effort: nothing here may change the outcome."""
    try:
        if a.target != "diff":
            return
        if snap is None:  # an early exit: take the snapshot now, if there is a repository to take it in
            os.chdir(git("rev-parse", "--show-toplevel"))
            snap = snapshot()
        if base is None:
            base = diff_base(a)
        if stats is None:
            stats = diff_stats(base, snap)[0]
        entry = {"tree": git("rev-parse", snap + "^{tree}"), "base_tree": git("rev-parse", base + "^{tree}"),
                 "base": base, "status": status, "code_lines": stats["code_lines"], "run": run,
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        path = ledger_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def remove_worktree(path):
    subprocess.run(["git", "worktree", "remove", "--force", path], capture_output=True)
    shutil.rmtree(path, ignore_errors=True)  # in case git no longer knew it as a worktree
    subprocess.run(["git", "worktree", "prune"], capture_output=True)


class Stopped(BaseException):
    """SIGTERM or SIGHUP arrived. A BaseException, so no `except Exception` turns it into a Fallback, while every
    `finally` (the Reviewer's process group, the snapshot worktree) still runs on the way out."""


STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def on_stop(signum, frame):
    for sig in STOP_SIGNALS:  # a second signal must not cut the cleanup short
        signal.signal(sig, signal.SIG_IGN)
    raise Stopped(signal.Signals(signum).name)


def run_process(cmd, cwd, log_path, err_path, deadline, login_marker=None, env=None, stdin_path=None):
    """Run one Reviewer turn to completion or the deadline. Returns (returncode, why it was cut short or None)."""
    stdin_ctx = open(stdin_path, "rb") if stdin_path else None
    try:
        with open(log_path, "w") as log, open(err_path, "w") as err:
            try:
                proc = subprocess.Popen(cmd, cwd=cwd, stdout=log, stderr=err,
                                        stdin=stdin_ctx if stdin_ctx is not None else subprocess.DEVNULL,
                                        env=env, start_new_session=True)
            except (OSError, ValueError) as e:  # E2BIG, a NUL byte in an argument, the binary gone since the PATH check
                return None, f"cannot start {cmd[0]}: {e}"
            cut = None
            try:
                while True:
                    try:
                        proc.wait(timeout=min(1.0, max(0.0, deadline - time.time())))
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if time.time() >= deadline:
                        cut = "timeout"
                    elif login_marker and any(starts_with(p, login_marker) for p in (log_path, err_path)):
                        cut = "login"
                    if cut:
                        break
            finally:  # cut short, or this script is being stopped: the Reviewer's own session dies with it
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
    finally:
        if stdin_ctx is not None:
            stdin_ctx.close()
    return proc.returncode, cut


def starts_with(path, banner):
    """Does the output open with this banner? Only its start counts: an answer may quote the banner."""
    with open(path, errors="replace") as f:
        return f.read(len(banner) + 64).lstrip().startswith(banner)


def stderr_tail(path):
    return " | ".join(open(path, errors="replace").read().strip().splitlines()[-3:])


def run_muse(root, run, turn, worktree, deadline, meta):
    """One `muse exec` turn; returns (parsed final answer, error, notes for run.json if the answer is kept)."""
    base = os.path.join(run, f"turn{turn}")
    log, err = base + ".muse.jsonl", base + ".muse.stderr"
    cmd = ["muse", "exec", *MUSE_FLAGS, "--prompt-file", base + ".prompt.md", "--output-schema",
           base + ".schema.json", "--session-id", meta["session_id"], "--reasoning-effort", meta["effort"],
           "-w", "existing", "--worktree-existing", worktree]
    # cwd is the source repo (muse refuses a worktree equal to it); the Reviewer's workspace is the worktree
    code, cut = run_process(cmd, root, log, err, deadline)
    if cut == "timeout":
        return None, f"muse: timeout after {round(deadline - meta['turn_started'])}s", {}
    if code is None:
        return None, f"muse: {cut}", {}
    terminal = None
    with open(log, errors="replace") as f:  # muse may die mid-character
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # stderr noise, or a line cut off when muse died
            if (isinstance(rec, dict) and str(rec.get("payload_type") or "").startswith("run.terminal.")
                    and isinstance(rec.get("payload"), dict)):
                terminal = rec["payload"]
    tail = stderr_tail(err)
    if not terminal or terminal.get("terminal") != "completed":
        detail = (terminal or {}).get("reason") or tail or "no final answer in the event stream"
        return None, f"muse exited {code}: {detail}", {}
    notes = {}
    if code != 0:  # a completed answer still counts, even if muse fails afterwards
        notes["warning"] = f"turn {turn}: muse exited {code} after a completed answer: " + (tail or "no stderr")
    return (*json_object(terminal.get("text")), notes)


def json_object(text):
    """(the answer, None) when text is a JSON object, else (None, the error): anything else is no answer."""
    try:
        answer = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        answer = None
    if isinstance(answer, dict):
        return answer, None
    return None, "the Reviewer's answer was not a JSON object: " + str(text)[:500]


def byte_capped(text, limit, note):
    """text without NUL bytes (no argv string may hold one), cut to at most limit UTF-8 bytes with note at the end."""
    text = text.replace("\0", "")
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:max(0, limit - len(note.encode()))].decode("utf-8", "ignore") + note


def agy_prompt(prompt, turn):
    """agy's prompt: the git note on turn 1, and short enough for one argv string."""
    return byte_capped((AGY_GIT_NOTE + prompt) if turn == 1 else prompt, ARGV_PROMPT_BYTES,
                       "\n\n[prompt truncated to fit the command line; read the changed files in your working "
                       "directory]\n")


def run_agy(root, run, turn, worktree, deadline, meta):
    """One `agy --print` turn, sandboxed, with the worktree as its workspace; returns (parsed answer, error,
    notes for run.json if the answer is kept)."""
    base = os.path.join(run, f"turn{turn}")
    log, err = base + ".agy.json", base + ".agy.stderr"
    prompt = agy_prompt(open(base + ".prompt.md", encoding="utf-8").read(), turn)
    seconds = max(1, int(deadline - time.time()))
    cmd = ["agy", "--print=" + prompt, *AGY_FLAGS, "--print-timeout", f"{seconds}s",
           "--model", f"{AGY_MODEL}-{AGY_TIER.get(meta['effort'], 'high')}", "--json-schema", base + ".schema.json"]
    if turn > 1:
        if not meta.get("conversation_id"):
            return None, "agy: run.json has no conversation to resume", {}
        cmd += ["--conversation", meta["conversation_id"]]
    code, cut = run_process(cmd, worktree, log, err, deadline, login_marker=AGY_LOGIN_MARKER)
    if cut == "login":
        return None, "agy is not signed in: run `agy` once in a terminal and log in", {}
    if cut == "timeout":
        return None, f"agy: timeout after {round(deadline - meta['turn_started'])}s", {}
    if code is None:
        return None, f"agy: {cut}", {}
    result = None
    with open(log, errors="replace") as f:
        text = f.read()
    for candidate in [text] + text.splitlines()[::-1]:  # the whole output, else its last JSON line
        try:
            result = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(result, dict):
            break
        result = None
    if not result or result.get("status") != "SUCCESS":
        result = result or {}
        why = result.get("error") or result.get("response")
        detail = " | ".join(str(x).strip()[:300] for x in (result.get("status"), why, stderr_tail(err)) if x)
        detail = detail or text.strip()[-300:] or "no output"
        return None, f"agy exited {code}: {detail}", {}
    notes = {}
    if turn == 1 and result.get("conversation_id"):
        notes["conversation_id"] = result["conversation_id"]
    if code != 0:
        notes["warning"] = f"turn {turn}: agy exited {code} after a completed answer"
    if isinstance(result.get("structured_output"), dict):
        return result["structured_output"], None, notes
    return (*json_object(result.get("response")), notes)


def loose_json(text):
    """octo's answer has no schema enforcement: (the first JSON object in the text, None), wherever it starts and
    whatever follows it (prose, a fence, another object), else (None, the error)."""
    text = (text or "").strip()
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            answer, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(answer, dict):
            return answer, None
    return json_object(text)


def octo_home(run, effort):
    """The private HOME octo runs with: its config names one model, GLM on Synthetic, keyed from the environment."""
    home = os.path.join(run, "octo.home")
    config = os.path.join(home, ".config", "octofriend")
    os.makedirs(config, exist_ok=True)
    with open(os.path.join(config, "octofriend.json5"), "w") as f:
        json.dump({"configVersion": 2, "yourName": "reviewer", "models": [
            {"nickname": OCTO_NICKNAME, "model": OCTO_MODEL, "context": 512000, "baseUrl": OCTO_URL,
             "reasoning": OCTO_REASONING.get(effort, "high"), "auth": {"type": "env", "name": OCTO_KEY}}]},
                  f, indent=2)
    return home


def octo_replay(run, meta, prompt):
    """octo keeps no conversation: turn 2 repeats turn 1's request and answer ahead of the Rebuttal. When they do
    not all fit, the Rebuttal is kept whole, then the Findings, and the earlier request gives way first."""
    with open(os.path.join(run, "turn1.prompt.md"), encoding="utf-8") as f:
        first = f.read()
    head = "Earlier you were sent this review request:\n\n<<<\n"
    middle = "\n>>>\n\nYou answered with these Findings (the Author numbered them):\n\n"
    rebuttal = "\n\nYou still have no tools: the code is what that request showed.\n\n" + prompt
    left_out = "\n[the rest of the earlier request is left out]\n"  # room for it is kept: it may be all of turn 1
    room = ARGV_PROMPT_BYTES - len((head + middle + rebuttal + left_out).encode())
    findings = byte_capped(json.dumps(meta.get("findings", []), indent=1), room,
                           "\n[the rest of your Findings are left out]\n")
    room -= len(findings.encode()) - len(left_out.encode())
    return head + byte_capped(first, room, left_out) + middle + findings + rebuttal


def octo_error(err_path):
    """The end of octo's stderr ahead of its cURL dump (which repeats the whole request); reasoning comes first."""
    text = open(err_path, errors="replace").read().split("cURL:", 1)[0]
    return " | ".join(text.strip().splitlines()[-3:])


def run_octo(root, run, turn, worktree, deadline, meta):
    """One `octofriend prompt` call: no tools and no session, so no worktree; returns (parsed answer, error, notes)."""
    base = os.path.join(run, f"turn{turn}")
    log, err = base + ".octo.txt", base + ".octo.stderr"
    with open(base + ".prompt.md", encoding="utf-8") as f:
        prompt = f.read()
    with open(base + ".schema.json", encoding="utf-8") as f:
        schema = f.read()
    if turn > 1:
        prompt = octo_replay(run, meta, prompt)
    prompt = byte_capped(prompt, ARGV_PROMPT_BYTES, "\n\n[prompt truncated to fit the command line]\n")
    env = dict(os.environ, HOME=octo_home(run, meta["effort"]))
    cmd = [BINARIES["octo"], "prompt", "--model", OCTO_NICKNAME, "--system", OCTO_SYSTEM + schema, "--", prompt]
    code, cut = run_process(cmd, run, log, err, deadline, env=env)  # cwd: no repository rules file is read
    if cut == "timeout":
        return None, f"octo: timeout after {round(deadline - meta['turn_started'])}s", {}
    if code is None:
        return None, f"octo: {cut}", {}
    if code != 0:
        return None, f"octo exited {code}: {octo_error(err) or 'no stderr'}", {}
    with open(log, errors="replace") as f:
        text = f.read()
    if not text.strip():  # the reasoning used up the output tokens before any answer
        return None, (f"octo gave no answer after {os.path.getsize(err) // 1024} KB of reasoning: it likely ran out "
                      "of output tokens"), {}
    return (*loose_json(text), {})


def claude_settings(git_common_dir):
    """OS sandbox for Bash (blocks writes to $HOME, the real checkout, .git/ metadata and outbound network) plus
    explicit tool allow/deny rules. Read, Grep, Glob and sandboxed Bash stay available inside the snapshot."""
    return json.dumps({
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyWrite": [git_common_dir]},
        },
        "permissions": {
            "allow": ["Read", "Grep", "Glob", "Bash"],
            "deny": CLAUDE_DENY,
        },
    })


def run_claude(root, run, turn, worktree, deadline, meta):
    """One `claude -p` turn, sandboxed in --safe-mode over the snapshot worktree; returns (parsed answer, error,
    notes for run.json if the answer is kept)."""
    base = os.path.join(run, f"turn{turn}")
    log, err = base + ".claude.json", base + ".claude.stderr"
    with open(base + ".schema.json", encoding="utf-8") as f:
        schema = f.read()
    git_common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    cmd = [BINARIES["claude"], *CLAUDE_FLAGS, "--model", CLAUDE_MODEL,
           "--effort", CLAUDE_EFFORT.get(meta["effort"], "high"),
           "--settings", claude_settings(git_common), "--json-schema", schema]
    if turn > 1:
        sid = meta.get("claude_session_id")
        if not sid:
            return None, "claude: run.json has no session to resume", {}
        cmd += ["--resume", sid]
    else:
        cmd += ["--session-id", meta["session_id"]]
    env = {k: v for k, v in os.environ.items() if k not in HARNESS_ENV}
    code, cut = run_process(cmd, worktree, log, err, deadline, env=env, stdin_path=base + ".prompt.md")
    if cut == "timeout":
        return None, f"claude: timeout after {round(deadline - meta['turn_started'])}s", {}
    if code is None:
        return None, f"claude: {cut}", {}
    result = None
    with open(log, errors="replace") as f:
        text = f.read()
    for candidate in [text] + text.splitlines()[::-1]:  # the whole output, else its last JSON line
        try:
            result = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(result, dict):
            break
        result = None
    if not result or result.get("is_error") or result.get("subtype") != "success":
        result = result or {}
        why = result.get("error") or result.get("result")
        detail = " | ".join(str(x).strip()[:300] for x in (result.get("subtype"), why, stderr_tail(err)) if x)
        detail = detail or text.strip()[-300:] or "no output"
        return None, f"claude exited {code}: {detail}", {}
    notes = {}
    if turn == 1 and result.get("session_id"):
        notes["claude_session_id"] = result["session_id"]
        notes["claude_worktree"] = worktree
    if code != 0:
        notes["warning"] = f"turn {turn}: claude exited {code} after a completed answer"
    if isinstance(result.get("structured_output"), dict):
        return result["structured_output"], None, notes
    return (*json_object(result.get("result")), notes)


RUNNERS = {"muse": run_muse, "agy": run_agy, "octo": run_octo, "claude": run_claude}


def worktree_path_for(reviewer, run, turn, meta):
    """Where this Reviewer's disposable worktree lives. claude's sits outside <git-common-dir> (in the system temp
    dir) so its `denyWrite: [<git-common-dir>]` leaves the disposable tree writable for tests; Turn 2 reuses the
    exact path recorded on Turn 1 so `--resume` finds the session."""
    if reviewer == "octo":
        return None
    if reviewer == "claude":
        return meta.get("claude_worktree") or os.path.join(
            tempfile.gettempdir(), f"second-opinion-{meta['run_id']}", "claude.worktree")
    return os.path.join(run, f"{reviewer}.worktree" if reviewer in FIXED_WORKTREE else f"turn{turn}.worktree")


def run_turn(reviewer, root, run, turn, prompt, schema, meta, deadline):
    """One Reviewer turn in a fresh worktree of the snapshot; returns (parsed final answer, error). The worktree
    path depends on the turn for muse and is fixed for agy and claude, whose sessions belong to their workspace.
    octo has no tools, so it gets no worktree."""
    for ext, body in (("prompt.md", prompt), ("schema.json", json.dumps(schema))):
        with open(os.path.join(run, f"turn{turn}.{ext}"), "w", encoding="utf-8") as f:
            f.write(body)
    meta["turn_started"] = time.time()
    if deadline - time.time() < 1:
        return None, "timeout: the review budget is spent"
    worktree = worktree_path_for(reviewer, run, turn, meta)
    temp_parent = os.path.dirname(worktree) if reviewer == "claude" else None
    if worktree:
        if temp_parent:
            os.makedirs(temp_parent, exist_ok=True)
        try:
            git("worktree", "add", "--detach", worktree, meta["snapshot"])
        except subprocess.CalledProcessError as e:
            remove_worktree(worktree)
            if temp_parent:
                shutil.rmtree(temp_parent, ignore_errors=True)
            return None, f"cannot create the snapshot worktree: {e.stderr.strip()}"
    try:
        answer, error, notes = RUNNERS[reviewer](root, run, turn, worktree, deadline, meta)
    except Exception as e:  # a runner bug or surprise output is this Reviewer failing, so the Fallback still runs
        answer, error, notes = None, f"{reviewer}: internal error: {type(e).__name__}: {e}", {}
    finally:  # whatever happens after `worktree add`
        if worktree:
            remove_worktree(worktree)
        if temp_parent:
            shutil.rmtree(temp_parent, ignore_errors=True)
    if error:
        return None, error
    key = schema["required"][0]  # "findings" or "responses": a list of objects, or no answer at all
    if not isinstance(answer.get(key), list) or not all(isinstance(x, dict) for x in answer[key]):
        return None, f"{reviewer}: the answer's {key} is not a list of objects: " + json.dumps(answer)[:300]
    for session_key in ("conversation_id", "claude_session_id", "claude_worktree"):
        if session_key in notes:  # only a kept answer may change run.json
            meta[session_key] = notes[session_key]
    if "warning" in notes:
        meta.setdefault("warnings", []).append(notes["warning"])
    return answer, None


def capped(text, what):
    if len(text) <= PROMPT_CAP:
        return text
    return text[:PROMPT_CAP] + f"\n\n[{what} truncated at {PROMPT_CAP} characters; read the rest in the repository]\n"


def octo_diff_prompt(head, base, snap, diff):
    """octo cannot read files, so its prompt carries the Diff plus the full new version of each changed code file.
    When that does not fit in one argv string, it gets the Diff with wider context instead, cut to fit if need be.
    Returns (prompt, a warning saying what octo did not see, or None)."""
    def fits(text):
        return len(text.encode("utf-8")) <= ARGV_PROMPT_BYTES

    files = []
    for _, _, path in numstat_records(base, snap):
        if not is_code(path):
            continue
        shown = subprocess.run(["git", "show", f"{snap}:{path}"], capture_output=True)
        if shown.returncode != 0:  # deleted, or a submodule
            continue
        try:
            numbered = "".join(f"{n:>5}  {line}\n" for n, line in
                               enumerate(shown.stdout.decode("utf-8").splitlines(), 1))
            files.append(f"### {path}\n\n```\n{numbered}```\n")
        except UnicodeDecodeError:
            continue  # its Diff section already says it is left out
    full = (head + "The Diff:\n\n```diff\n" + diff + "\n```\n\nThe full new version of each changed code file, each line "
            "prefixed with its line number:\n\n"
            + "\n".join(files))
    if fits(full):
        return full, None
    wide = subprocess.run(["git", "diff", f"-U{OCTO_WIDE_CONTEXT}", base, snap], capture_output=True,
                          check=True).stdout.decode("utf-8", "replace").strip()
    text = (head + f"The Diff, with {OCTO_WIDE_CONTEXT} lines of context around each change (the full files did "
            "not fit):\n\n```diff\n" + wide + "\n```\n")
    warning = (f"octo saw the Diff with {OCTO_WIDE_CONTEXT} lines of context, not the full changed files, which did "
               "not fit in its prompt")
    if fits(text):
        return text, warning
    return (byte_capped(text, ARGV_PROMPT_BYTES, "\n```\n\n[the Diff is truncated here to fit the command line]\n"),
            warning + "; the Diff itself was truncated")


def new_run(root, target, a):
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run = os.path.join(git("rev-parse", "--path-format=absolute", "--git-common-dir"), "second-opinion", run_id)
    os.makedirs(run)
    now = time.time()
    return run, {"run_id": run_id, "target": target, "session_id": str(uuid.uuid4()), "effort": a.effort,
                 "timeout": a.timeout, "started": now, "deadline": now + a.timeout}


def check_claude_auth():
    """Return None when claude is logged in (or ANTHROPIC_API_KEY is set), else an error message or note."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return None, None
    env = {k: v for k, v in os.environ.items() if k not in HARNESS_ENV}
    try:
        proc = subprocess.run([BINARIES["claude"], "auth", "status"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None, "claude's login could not be checked"
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "claude's login is only checked when it reviews"
    if isinstance(info, dict) and info.get("loggedIn") is False:
        return "no Claude credentials: run `claude auth login` or set ANTHROPIC_API_KEY", None
    return None, None


def cmd_check(a):
    authors = resolve_authors(a)
    author = author_label(authors)
    found = repo_problems()
    if found:
        unavailable("; ".join(found))
    reviewers = {}
    for name in REVIEWERS:
        trouble = reviewer_problems(name)
        if trouble:
            reviewers[name] = {"ok": False, "problems": trouble}
        else:
            cmd = [BINARIES[name], *VERSION_ARGS[name]]
            try:
                version = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:
                reviewers[name] = {"ok": False, "problems": [f"`{' '.join(cmd)}` failed: {e}"]}
                continue
            text = (version.stdout or version.stderr).strip()
            reviewers[name] = ({"ok": True, "version": text} if version.returncode == 0 else
                               {"ok": False, "problems": [f"`{' '.join(cmd)}` exited {version.returncode}: {text}"]})
    if reviewers["claude"]["ok"]:
        auth_err, auth_note = check_claude_auth()
        if auth_err:
            reviewers["claude"] = {"ok": False, "problems": [auth_err]}
        elif auth_note:
            reviewers["claude"]["note"] = auth_note
    reviewers["agy"].setdefault("note", "agy's login is only checked when it reviews")
    reviewers["octo"].setdefault("note", "octo's Synthetic key is only tried when it reviews")
    eligible = [n for n in REVIEWERS if n not in authors]
    extra = {"reviewers": reviewers, **({"author": author} if author else {})}
    if not any(reviewers[n]["ok"] for n in eligible):
        problems = [p for n in eligible for p in reviewers[n].get("problems", [])]
        for excluded in authors:
            if reviewers[excluded]["ok"]:
                problems.append(f"{excluded} is excluded as the Author")
        unavailable("no Reviewer can run: " + "; ".join(problems), **extra)
    out({"status": "ok", **extra})


def cmd_review(a):
    authors = resolve_authors(a)
    author = author_label(authors)
    a.prior = load_followup(a) if a.target == "diff" else None
    if a.target == "diff" and not a.prior:
        auto = auto_followup(a)
        if auto:
            a.followup = auto
            a.prior = load_followup(argparse.Namespace(followup=auto, base="HEAD"))
    order, forced = pick(a, authors)
    found = repo_problems()
    skipped = {r: reviewer_problems(r) for r in order}
    runnable = [r for r in order if not skipped[r]]
    if not runnable:
        found += [p for ps in skipped.values() for p in ps]
    if found:
        log_attempt(a, "unavailable")
        unavailable("; ".join(found))
    root = repo_root()
    os.chdir(root)
    snap = snapshot()
    intent = f"The Author's stated intent: {a.intent}\n\n" if a.intent else ""
    followed = {"followup_of": a.followup} if a.prior else {}
    if a.target == "diff":
        base = diff_base(a)
        stats, diff = diff_stats(base, snap)
        if not stats["files"]:
            log_attempt(a, "skipped", snap, base, stats)
            out({"status": "skipped", "reason": "no changes to review", **followed}, EXIT_SKIPPED)
        if a.auto and (not stats["code_files"] or stats["code_lines"] < MIN_CODE_LINES):
            log_attempt(a, "skipped", snap, base, stats)
            out({"status": "skipped", "reason": f"below the auto threshold: {stats['code_lines']} changed code "
                 f"lines in {len(stats['code_files'])} code files (needs {MIN_CODE_LINES})", **stats, **followed},
                EXIT_SKIPPED)
    else:
        if not os.path.isfile(a.plan):
            unavailable(f"no such Plan file: {a.plan}")
        stats, base, diff = {}, None, None
        plan = open(a.plan, encoding="utf-8", errors="replace").read()

    def followup_brief():
        if not a.prior:
            return ""
        earlier = [f for f in a.prior.get("findings", []) if isinstance(f, dict) and f.get("severity") != "nit"]
        listed = "".join(f"- [{f.get('severity')}] {f.get('file') or f.get('section') or ''}:{f.get('line') or ''} "
                         f"{f.get('claim', '')}\n" for f in earlier) or "- (none)\n"
        return FOLLOWUP_RULES + "The earlier Findings:\n\n" + listed + "\n"

    def prompt_for(reviewer):
        """(the turn-1 prompt, a warning for run.json if this Reviewer's answer is kept, or None)"""
        tools = reviewer != "octo"
        role = ROLE if tools else OCTO_ROLE
        if a.target == "plan":
            check = ("Check every assumption about the codebase against the repository." if tools else
                     "You cannot see the repository: where the Plan relies on existing code, say what it assumes "
                     "instead of guessing whether that holds.")
            return (role + "The Review Target is a Plan the Author wrote before writing any code. Find the gaps, "
                    "wrong assumptions about the existing code, missed edge cases and steps that would not work as "
                    f"written. {check} Here a \"changed path\" is each step of the Plan, and \"test-gap\" means "
                    "behaviour the Plan adds or changes without planning an automated test that would fail if it broke "
                    "(a manual check does not count).\n\n" + intent + RULES +
                    "Set section to the Plan heading the Finding is about. Set file and line when the Finding rests on "
                    "specific code in the repository, otherwise null. The failure scenario is what goes wrong if the "
                    "Plan is built as written.\n\nThe Plan:\n\n" + capped(plan, "Plan") + "\n"), None
        where = "in your working directory " if tools else ""
        head = (role + f"The Review Target is a Diff: `git diff {base} HEAD` {where}(HEAD is the snapshot of the "
                "Author's work). Review it for correctness.\n\n" + intent + RULES + followup_brief() +
                "Give file as a repository-relative path and line as the line number in the new version; set "
                "section to null.\n\n")
        if tools:
            return head + "The Diff:\n\n```diff\n" + capped(diff, "Diff") + "\n```\n", None
        return octo_diff_prompt(head, base, snap, diff)

    run, meta = new_run(root, a.target, a)
    meta.update(snapshot=snap, base=base, plan=a.plan if a.target == "plan" else None)
    if author:
        meta["author"] = author
    if forced and order[0] in authors:
        meta.setdefault("warnings", []).append(
            f"forced Reviewer {order[0]!r} matches the Author's own family ({author})")
    if a.prior:
        meta["followup_of"] = a.followup
    if a.target == "diff" and stats["code_lines"] > LARGE_DIFF_LINES:
        meta["large_diff"] = True
        print(f"second-opinion: this Diff has {stats['code_lines']} changed code lines (over {LARGE_DIFF_LINES}); "
              "a Review this big finds little. Review per commit as you go: the Ledger chains the Reviews.",
              file=sys.stderr)
    fallback, error = [], None  # in Pick order: only Reviewers tried (or skipped) before the one that reviewed
    for reviewer in order:
        if skipped[reviewer]:
            fallback.append({"reviewer": reviewer, "error": "; ".join(skipped[reviewer])})
            continue
        # a random Pick holds back half of what is left for the Fallback, while another Reviewer is left to take it
        last = reviewer == runnable[-1]
        now = time.time()
        deadline = meta["deadline"] if forced or last else now + (meta["deadline"] - now) / 2
        meta["reviewer"] = reviewer
        prompt, warning = prompt_for(reviewer)
        answer, error = run_turn(reviewer, root, run, 1, prompt, FINDINGS_SCHEMA, meta, deadline)
        if not error:
            if warning:
                meta.setdefault("warnings", []).append(warning)
            break
        fallback.append({"reviewer": reviewer, "error": error})  # its logs stay: turn1.<reviewer>.*
    if fallback:
        meta["fallback"] = fallback
    if error:
        json.dump(meta, open(os.path.join(run, "run.json"), "w"), indent=2)
        log_attempt(a, "unavailable", snap, base, stats, run)
        unavailable("; ".join(f["error"] if f["error"].lower().startswith(f["reviewer"]) else
                              f"{f['reviewer']}: {f['error']}" for f in fallback), run=run, fallback=fallback)
    findings = [dict(f, id=i) for i, f in enumerate(answer.get("findings", []), 1)]
    meta["findings"] = findings
    json.dump(meta, open(os.path.join(run, "run.json"), "w"), indent=2)
    log_attempt(a, "reviewed", snap, base, stats, run)
    out({"status": "ok", "run": run, "reviewer": meta["reviewer"],
         **({"author": author} if author else {}),
         **({"fallback": fallback} if fallback else {}),
         **({"followup_of": a.followup} if a.prior else {}),
         "target": a.target, "snapshot": snap, "base": base, **stats,
         "findings": [dict(f, blocking=f.get("severity") not in ADVISORY) for f in findings
                      if f.get("severity") != "nit"],
         "nits_dropped": sum(f.get("severity") == "nit" for f in findings),
         "seconds": round(time.time() - meta["started"]), **({"warnings": meta["warnings"]} if "warnings" in meta
                                                              else {})})


def ref_exists(ref):
    return subprocess.run(["git", "rev-parse", "--verify", "-q", ref + "^{commit}"],
                          capture_output=True).returncode == 0


def resolve_head(name):
    """The ref a PR's head names: the local branch, else the remote one; `owner:branch` names its branch. None when
    neither exists."""
    name = name.split(":", 1)[-1]
    return next((r for r in (name, "origin/" + name) if name and ref_exists(r)), None)


def resolve_base(name):
    """The PR base ref to compare against: the remote branch when there is one (a local branch can be stale),
    else the local one. Without a name: origin/HEAD, else the first of origin/main, origin/master, main, master."""
    if name:
        return next((r for r in ("origin/" + name, name) if ref_exists(r)), None)
    try:
        head = git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
        if head and ref_exists(head):
            return head
    except subprocess.CalledProcessError:
        pass
    return next((r for r in ("origin/main", "origin/master", "main", "master") if ref_exists(r)), None)


SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class Trees:
    """What the gate knows about trees, each worked out once. A tree's key is an order-independent sum of the
    blob ids of its code files, restricted to the paths in `rel` (the code paths of the start tree and of HEAD:
    a path in neither cannot affect the PR diff, so untracked scratch files never break a link). The key ignores
    paths, so a pure rename still links; the cost is that swapping two files' contents keys the same, an accepted
    false link. Objects come through one long-lived `cat-file --batch`; a subtree shared by many snapshots is
    summed once per prefix, so the cost follows the distinct subtrees and not the Ledger's length.
    A missing tree or blob anywhere makes the key None."""

    def __init__(self):
        self.parsed, self.sums, self.blobs, self.reader, self.rel, self.dirs = {}, {}, {}, None, set(), {""}

    def read(self, sha, kind):
        """The object's bytes, or None when it is missing or not of that kind."""
        if self.reader is None:
            self.reader = subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.reader.stdin.write(sha.encode() + b"\n")
        self.reader.stdin.flush()
        header = self.reader.stdout.readline().split()
        if len(header) != 3:
            return None
        data = self.reader.stdout.read(int(header[2]) + 1)[:-1]
        return data if header[1].decode() == kind else None

    def entries(self, tree):
        """[(mode, name, sha)] of a tree object; None when it is missing."""
        if tree not in self.parsed:
            data = self.read(tree, "tree") if SHA_RE.match(tree) else None
            found = None
            if data is not None:
                found, width, at = [], len(tree) // 2, 0
                while at < len(data):
                    nul = data.index(b"\0", at)
                    mode, _, name = data[at:nul].partition(b" ")
                    found.append((mode, name.decode("utf-8", "replace"), data[nul + 1:nul + 1 + width].hex()))
                    at = nul + 1 + width
            self.parsed[tree] = found
        return self.parsed[tree]

    def code_paths(self, tree, prefix=""):
        """{path: blob} of every code file under the tree (gitlinks skipped); None when anything is missing."""
        ents = self.entries(tree)
        if ents is None:
            return None
        found = {}
        for mode, name, sha in ents:
            if mode == b"40000":
                sub = self.code_paths(sha, prefix + name + "/")
                if sub is None:
                    return None
                found.update(sub)
            elif mode != b"160000" and is_code(name):
                found[prefix + name] = sha
        return found

    def restrict(self, trees):
        """Fix `rel` to the code paths of these trees."""
        self.rel, self.dirs, self.sums = set(), {""}, {}
        paths = [p for t in trees for p in (self.code_paths(t) or {})]
        for path in paths:
            self.rel.add(path)
            parts = path.split("/")
            for i in range(1, len(parts)):
                self.dirs.add("/".join(parts[:i]) + "/")

    def blob_ok(self, sha):
        if sha not in self.blobs:
            self.blobs[sha] = self.read(sha, "blob") is not None
        return self.blobs[sha]

    def key(self, tree, prefix=""):
        """The tree's key (an int), or None when it, or any subtree or blob it names, is missing."""
        memo = (tree, prefix)
        if memo not in self.sums:
            ents = self.entries(tree)
            total = None if ents is None else 0
            for mode, name, sha in ents or []:
                path = prefix + name
                if mode == b"40000":
                    if path + "/" not in self.dirs:  # holds no relevant path, but must exist
                        total = None if self.entries(sha) is None else total
                        if total is None:
                            break
                        continue
                    sub = self.key(sha, path + "/")
                    total = None if sub is None else total + sub
                elif mode != b"160000" and path in self.rel:
                    total = total + int(sha, 16) if self.blob_ok(sha) else None
                if total is None:
                    break
            self.sums[memo] = total
        return self.sums[memo]

    def code_lines(self, old, new):
        """Changed code lines between two trees: `git diff --numstat` with the is_code rules and the binary rule of
        diff_stats, gitlinks (submodule bumps) left out, and only paths in `rel` (a path in neither the start tree
        nor HEAD, such as an untracked scratch file in a snapshot, is not part of the PR diff). A non-UTF-8 text file that diff_stats skips is counted
        here, so the gate can only over-count (deny), never under-count."""
        if old == new:
            return 0
        fields = subprocess.run(["git", "diff", "--raw", "--numstat", "-z", old, new], capture_output=True,
                                check=True).stdout.split(b"\0")
        gitlinks, i = set(), 0
        while i < len(fields) and fields[i].startswith(b":"):  # the raw records come first
            meta = fields[i].split()
            paths = 2 if meta[-1][:1] in (b"R", b"C") else 1
            if b"160000" in meta[:2]:
                gitlinks.update(p.decode("utf-8", "replace") for p in fields[i + 1:i + 1 + paths])
            i += 1 + paths
        total = 0
        while i < len(fields) and fields[i]:
            added, deleted, path = fields[i].decode("utf-8", "replace").split("\t", 2)
            i += 1
            old_path = None
            if path == "":  # a rename or copy: the old and the new path follow
                old_path, path = (f.decode("utf-8", "replace") for f in fields[i:i + 2])
                i += 2
            if (is_code(path) and added != "-" and path not in gitlinks
                    and (path in self.rel or old_path in self.rel)):
                total += int(added) + int(deleted)
        return total

    def close(self):
        if self.reader is not None:
            self.reader.kill()
            self.reader.wait()


def read_ledger():
    entries = []
    try:
        with open(ledger_path(), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (isinstance(e, dict) and e.get("status") in LEDGER_STATUSES
                        and all(isinstance(e.get(k), str) and SHA_RE.match(e[k]) for k in ("tree", "base_tree"))):
                    entries.append(e)
    except OSError:
        pass
    return entries


def empty_tree():
    return subprocess.run(["git", "hash-object", "-t", "tree", "--stdin"], input=b"", capture_output=True,
                          check=True).stdout.decode().strip()


def cmd_gate(a):
    """Is the branch's Diff Covered? Start at the merge-base tree (the empty tree on an orphan branch) and follow
    Ledger entries whose base_tree has the current tree's code (a Review snapshots the working tree, so untracked
    scratch files ride along in one entry's tree but not in the commit the next entry is based on), to the chain end
    that leaves the fewest uncovered code lines. Plumbing only: never writes."""
    result = {"required": False, "code_lines": 0, "chain_end": None, "base": a.base}
    trees = Trees()
    try:
        git("rev-parse", "--verify", "-q", "HEAD^{commit}")
        base = resolve_base(a.base)
        if base is None:
            out({**result, "reason": f"no base branch found ({a.base or 'no origin/HEAD, origin/main, origin/master, main or master'})"})
        result["base"] = base
        tip, note = "HEAD", ""
        if a.head:
            if a.head.startswith("-"):
                out({**result, "head": a.head, "reason": f"head {a.head} is not a branch name: not judged"})
            tip = resolve_head(a.head)
            if tip is None:  # e.g. pushed by this very command line, so it does not exist yet
                tip, note = "HEAD", f"head {a.head} is not a branch this checkout has (yet): judged HEAD instead. "
            result["head"] = tip
        try:
            mb = git("merge-base", base, tip)
            start = git("rev-parse", mb + "^{tree}")
        except subprocess.CalledProcessError:  # no common history: everything on the branch is new
            mb, start = None, empty_tree()
        candidate = git("rev-parse", tip + "^{tree}")
        remaining = {}

        def left(tree):
            if tree not in remaining:
                remaining[tree] = trees.code_lines(tree, candidate)
            return remaining[tree]

        trees.restrict([start, candidate])
        total = left(start)
        if total < MIN_CODE_LINES:
            out({**result, "reason": note + f"below the threshold: {total} changed code lines", "code_lines": total,
                 "chain_end": start})
        by_key, recency = {}, {}
        for n, e in enumerate(read_ledger()):
            k = trees.key(e["base_tree"])
            if k is not None and trees.key(e["tree"]) is not None:
                by_key.setdefault(k, set()).add(e["tree"])
                recency[e["tree"]] = n
        seen, todo, depth, parent = {start}, [start], {start: 0}, {}
        while todo and len(seen) < 2000:
            node = todo.pop()
            fresh = [n for n in by_key.get(trees.key(node), ()) if n not in seen]
            for nxt in fresh:
                seen.add(nxt)
                todo.append(nxt)
                depth[nxt] = depth[node] + 1
                parent[nxt] = node
        # Any reachable tree may be the last one reviewed (a later entry can be an abandoned Review or another
        # branch's): measure the ones with HEAD's code first, then chain ends (furthest along, then newest), then a few that later entries build on (an abandoned or other
        # branch's Review can sit after the reviewed tree), capped.
        same = trees.key(candidate)
        leaf = {t: not any(n != t for n in by_key.get(trees.key(t), ())) for t in seen}
        order = sorted(seen, key=lambda t: (trees.key(t) != same, not leaf[t], -depth[t], -recency.get(t, -1)))
        inner = [t for t in order if not leaf[t] and trees.key(t) != same]
        order = [t for t in order if leaf[t] or trees.key(t) == same] + inner[:MAX_INNER]
        best = start
        for t in order[:MAX_ENDS]:
            try:
                if left(t) < left(best):
                    best = t
                if left(best) == 0:
                    break
            except subprocess.CalledProcessError:  # an object git cannot read: this end is unusable
                continue
        n = left(best)
        if n >= MIN_CODE_LINES:  # the run a Follow-up of the uncovered rest builds on: the nearest reviewed one
            runs = {}           # on the chain back from its end (a skipped small fix may sit after it)
            for e in read_ledger():
                runs[e["tree"]] = live_run(e) or runs.get(e["tree"])
            t = best
            while t in parent and not runs.get(t):
                t = parent[t]
            if runs.get(t):
                result["followup"] = runs[t]
        out({**result, "required": n >= MIN_CODE_LINES, "code_lines": n, "chain_end": best,
             "reason": note + (f"Covered: {n} uncovered code lines of {total}" if n < MIN_CODE_LINES
                                  else f"{n} changed code lines no Review covers")})
    except subprocess.CalledProcessError:
        out({**result, "reason": "not a git repository with a commit, or git failed"})
    except Exception as e:  # fail open
        out({**result, "reason": f"internal error: {type(e).__name__}: {e}"})
    finally:
        trees.close()


def cmd_rebut(a):
    meta_path = os.path.join(a.run, "run.json")
    if not os.path.isfile(meta_path):
        unavailable(f"no run.json in {a.run}")
    meta = json.load(open(meta_path))
    try:
        rebuttals = json.load(open(a.rebuttal))
    except (OSError, json.JSONDecodeError) as e:
        out({"status": "error", "reason": f"cannot read the Rebuttal file: {e}"}, EXIT_USAGE)
    if not isinstance(rebuttals, list) or not rebuttals or not all(
            isinstance(r, dict) and type(r.get("finding_id")) is int and isinstance(r.get("argument"), str)
            and r["argument"].strip() for r in rebuttals):
        out({"status": "error", "reason": 'the Rebuttal file must be a non-empty list of '
             '{"finding_id": <int>, "argument": "<text>"}'}, EXIT_USAGE)
    known = {f["id"]: f for f in meta.get("findings", [])}
    unknown = [r["finding_id"] for r in rebuttals if r["finding_id"] not in known]
    if unknown:
        out({"status": "error", "reason": f"the Rebuttal names Findings not in this run: {unknown}"}, EXIT_USAGE)
    root = repo_root()
    os.chdir(root)
    lines = []
    for r in rebuttals:
        f = known[r["finding_id"]]
        where = f"{f['file']}:{f['line']}" if f.get("file") else (f.get("section") or "")
        lines.append(f"Finding {f['id']} ({where}): {f['claim']}\nAuthor: {r['argument']}\n")
    prompt = ("The Author checked your Findings against the code and rejects the ones below, giving its reasons. "
              "For each one, concede if the Author is right, or defend it with evidence the Author missed (quote the "
              "code; re-read it first, the snapshot is unchanged). Answer for every Finding listed, and only those. "
              "Do not raise new Findings.\n\n" + "\n".join(lines))
    reviewer = meta.setdefault("reviewer", "muse")  # runs from before agy have no reviewer: they were muse's
    trouble = reviewer_problems(reviewer) if reviewer in REVIEWERS else [f"unknown Reviewer {reviewer!r}"]
    if trouble:
        unavailable("; ".join(trouble), run=a.run, reviewer=reviewer)
    answer, error = run_turn(reviewer, root, a.run, 2, prompt, REBUTTAL_SCHEMA, meta, meta["deadline"])
    if error:
        unavailable(error, run=a.run, reviewer=reviewer)
    responses = {r["finding_id"]: r for r in answer.get("responses", []) if r.get("finding_id") in known}
    meta["rebuttal"] = {"sent": rebuttals, "responses": list(responses.values())}
    json.dump(meta, open(meta_path, "w"), indent=2)
    out({"status": "ok", "run": a.run, "reviewer": reviewer,
         "responses": [responses.get(r["finding_id"], {"finding_id": r["finding_id"], "stance": "no reply",
                                                        "argument": ""}) for r in rebuttals],
         "seconds_total": round(time.time() - meta["started"]),
         **({"warnings": meta["warnings"]} if "warnings" in meta else {})})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--effort", default="high",
                        choices=["minimal", "low", "medium", "high", "xhigh", "max", "ultra"])
    common.add_argument("--timeout", type=int, default=1200, help="seconds for the review and Rebuttal together")
    common.add_argument("--intent", help="what the Author meant the change or Plan to do")
    common.add_argument("--reviewer", choices=["random", *REVIEWERS],
                        help="force a Reviewer (default: $SECOND_OPINION_REVIEWER, else random)")
    common.add_argument("--author", choices=["none", *REVIEWERS],
                        help="Author's family to exclude from random Picks (default: $SECOND_OPINION_AUTHOR, else "
                             "auto-detected from harness env; 'none' disables)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--author", choices=["none", *REVIEWERS],
                   help="Author's family to exclude when checking whether a Reviewer can run")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("review"); rs = p.add_subparsers(dest="target", required=True)
    d = rs.add_parser("diff", parents=[common]); d.add_argument("--base", default="HEAD")
    d.add_argument("--auto", action="store_true")
    d.add_argument("--followup", metavar="RUN_DIR", help="review only what changed since that run's snapshot")
    d.add_argument("--fresh", action="store_true",
                   help="with --auto, review the whole Diff even when its base already has a Review to follow up")
    d.set_defaults(fn=cmd_review)
    pl = rs.add_parser("plan", parents=[common]); pl.add_argument("plan"); pl.set_defaults(fn=cmd_review)
    p = sub.add_parser("gate"); p.add_argument("--base"); p.add_argument("--head"); p.set_defaults(fn=cmd_gate)
    p = sub.add_parser("rebut"); p.add_argument("run"); p.add_argument("rebuttal"); p.set_defaults(fn=cmd_rebut)
    a = ap.parse_args()
    for path in ("plan", "run", "rebuttal", "followup"):
        if getattr(a, path, None):
            setattr(a, path, os.path.abspath(getattr(a, path)))
    for sig in STOP_SIGNALS:
        signal.signal(sig, on_stop)
    try:
        a.fn(a)
    except Stopped as e:  # the Reviewer and its worktree are already gone: the finally blocks saw to that
        if a.fn is cmd_review:
            log_attempt(a, "unavailable")
        unavailable(f"stopped by {e}")
    except Exception as e:  # fail open: the caller always gets JSON and exit 3, never a traceback
        unavailable(f"internal error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
