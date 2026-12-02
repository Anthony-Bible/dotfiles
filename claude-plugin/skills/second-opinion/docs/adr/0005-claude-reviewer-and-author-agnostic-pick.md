# Add Claude Code (`claude -p`) as a fourth Reviewer and make the Pick Author-agnostic

`second-opinion` used to assume Claude Code was always the Author, so Claude models were banned everywhere. Now
the skill is also exposed to Antigravity (`agy`), and other coding agents may run it too. A fourth Reviewer joins
`muse`, `agy` and `octo`: Claude Opus through `claude -p`, named `claude`. To preserve the cross-family guarantee,
each random Pick excludes the Author's own family.

## Author detection and Pick

The Author is resolved in order: `--author`, else `$SECOND_OPINION_AUTHOR`, else harness environment variables
(`CLAUDECODE` -> `claude`, `ANTIGRAVITY_AGENT` or `ANTIGRAVITY_CONVERSATION_ID` -> `agy`, `MUSE_SESSION_ID` ->
`muse`). When multiple harness markers are present (e.g., nested sessions), **every** detected family is excluded
so neither parent nor child can review its own work. `--author none` disables exclusion.

- Random Picks shuffle only the Reviewers outside the Author's family (so Claude Code still draws from
  `muse`/`agy`/`octo`, `agy` draws from `muse`/`claude`/`octo`, and a plain shell draws from all four).
- A Follow-up goes back to the earlier run's Reviewer first only when it is not the Author's own family.
- An explicit `--reviewer` (or `SECOND_OPINION_REVIEWER`) still forces that Reviewer with no Fallback, emitting a
  warning in `warnings` when it matches the detected Author's own family.
- `check` reports every Reviewer's health and fails (exit 3) when no eligible Reviewer outside the Author's family
  can run.

## Driving `claude -p` safely

Empirical testing against `claude` 2.1.333 in a detached snapshot worktree shaped every flag:

- **`--safe-mode` plus `--setting-sources ""` instead of `--bare`.** `--safe-mode` disables user `CLAUDE.md`,
  installed plugins, hooks, skills, custom agents and MCP servers while keeping `claude.ai` OAuth authentication
  intact (`--bare` drops keychain/OAuth auth and requires `ANTHROPIC_API_KEY`). Adding `--setting-sources ""`
  prevents user, project (`.claude/settings.json` in the reviewed repo) and local settings files from merging
  `sandbox.excludedCommands` (such as `["git"]`) into `--settings`. `--no-chrome`, `--strict-mcp-config` and
  `--disable-slash-commands` reinforce it.
- **Explicit read-only tools plus OS-sandboxed Bash.** `--tools Read,Grep,Glob,Bash` removes `Edit`, `Write`,
  `NotebookEdit`, `WebFetch`, `WebSearch` and `Agent` from the session, backed by `permissions.deny` and
  `--permission-mode dontAsk --permission-prompts none`. `--settings` turns on Claude Code's OS sandbox with
  `autoAllowBashIfSandboxed: true`, `allowUnsandboxedCommands: false` and
  `filesystem.denyWrite: [<git-common-dir>]`.
  - Without `denyWrite: [<git-common-dir>]`, testing showed the sandbox blocked writes to `$HOME`, the real main
    checkout, direct writes to `.git/` and outbound network (`curl` returned HTTP 403), **but `git tag` still
    created a tag in the real repository's `.git/refs/tags`**.
  - Adding `<git-common-dir>` to `denyWrite` plus `--setting-sources ""` blocked `git tag` with `Operation not
    permitted` even when the worktree contained a `.claude/settings.json` with `sandbox.excludedCommands: ["git"]`.
- **Disposable worktree outside `<git-common-dir>`.** Because `run` directories live under
  `<git-common-dir>/second-opinion/<run_id>`, placing `claude.worktree` inside `run` caused `denyWrite:
  [<git-common-dir>]` to make the disposable worktree itself read-only, breaking tests that write in-tree
  (`.pytest_cache`, `target/`, build artifacts). `claude.worktree` therefore lives in the system temp directory
  (`<tmpdir>/second-opinion-<run_id>/claude.worktree`), recorded in `run.json` (`claude_worktree`) so Turn 2
  `--resume` recreates the exact same `cwd` and cleans up both the worktree and its temp parent after each turn.
- **Prompt on stdin, schema on argv.** `claude -p` reads the prompt from stdin (avoiding `agy` and `octo`'s
  120 KiB argv cap) and accepts `--json-schema` as a JSON string, returning `structured_output` and `session_id`
  with `--output-format json`.
- **Harness env stripped on launch.** `run_claude` and `check_claude_auth` strip `CLAUDECODE`,
  `ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID` and `MUSE_SESSION_ID` so Claude Code's nested-session guard
  does not refuse forced runs and parent Author markers do not leak into the Reviewer.
- **Auth check only in `check`.** `claude auth status` exits 1 with `{"loggedIn": false}` when signed out, but
  spawning the CLI on every `review diff --auto` would slow down small-diff skips. `reviewer_problems("claude")`
  checks only `PATH`; `check` runs `claude auth status` when `ANTHROPIC_API_KEY` is unset, and a signed-out
  `review` fails immediately and falls back.

## Exposing the skill to `agy`

Antigravity discovers global skills in `~/.gemini/config/skills/<name>/SKILL.md`. `setup-claude.sh` symlinks
`claude-plugin/skills/second-opinion` there so edits and pulls apply immediately without copying or disturbing
other skills.

## Considered options

- **Drop `Bash` (`--tools Read,Grep,Glob` only).** Simpler, but the Reviewer loses `git log`/`blame` and test
  runs. Because `denyWrite: [<git-common-dir>]` closed the `.git` ref-write gap empirically, keeping sandboxed
  `Bash` is strictly better.
- **Refuse `--reviewer <author>` as a usage error.** Prevents accidental self-review, but blocks intentional
  testing or explicit user requests; keeping Author exclusion on random Picks and Follow-ups (plus the playbook
  rule) covers normal use without fighting explicit overrides.
- **Keep `second-opinion` Claude-only and copy it for `agy`.** Duplicated scripts and diverging playbooks; one
  shared skill directory symlinked into `~/.gemini/config/skills/` stays single-source-of-truth.
