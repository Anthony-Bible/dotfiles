# Pick the Reviewer at random between muse and agy, with a Fallback

The Reviewer used to be Muse Code alone. Now each Review flips a coin between muse (Meta) and Gemini 4 Neon
through agy, Google's Antigravity CLI, so the code meets two other model families over time instead of one. When
the coin's pick is unavailable, the other Reviewer takes the Review. A forced Reviewer (`--reviewer`,
`SECOND_OPINION_REVIEWER`) has no Fallback, because forcing one means wanting that model's opinion. A random
pick's first try gets half the budget, so that a hung Reviewer still leaves time for the Fallback. The Rebuttal
always goes back to the run's Reviewer, since it continues that session.

The default budget went from 10 to 20 minutes. agy at `high` effort took 552s on a 613-line Diff and ran past
600s on a 650-line one, so with 10 minutes a random pick's 5-minute first try would almost always time out
before it reached the Fallback.

agy drives like `muse exec`: `--print` with `--output-format json` and `--json-schema` returns
`structured_output`, and `--conversation <id>` resumes with memory. It differs in four ways that shape the
script:

- **No write switch.** Headless agy runs shell commands without asking, including writes outside its cwd. It
  always runs with `--sandbox`, which refuses shell writes outside the workspace except in temp directories
  (`/tmp` stayed writable). We tested the refusal against `$HOME` and against the real checkout from a snapshot
  worktree. The sandbox covers the shell only: from that same
  worktree, agy's own `write_file` tool created a file in the main `~/dotfiles` checkout, because agy lets its file
  tools edit inside any version-controlled repository without asking. So `--settings` also passes deny rules for
  `write_file(*)` (which covers `edit_file`), `unsandboxed(*)`, the URL tools and MCP; we tested that both file
  tools are refused everywhere and the shell still runs. The snapshot worktree remains the boundary for anything
  those rules miss, as in ADR 0001. `--mode plan` is no substitute: the model refuses there because it is told
  to, not because anything stops it, and it also refuses to run tests.
- **No git in the sandbox.** The sandbox also keeps git away from the repository metadata, so agy reads the
  snapshot's files and runs tests, but cannot run `git log`, `git blame` or `git diff`. The prompt says so, and the
  Diff is embedded. muse keeps git.
- **No personal-context switch.** agy loads the user's global `~/.gemini/GEMINI.md`, which may set a persona, and
  it has no counterpart to muse's `--no-foreign-personal-context`. A line in the prompt overrides it; with the
  schema enforced, the tested answers came back in plain English. A temporary HOME would drop the file but
  also the login, which starts an interactive OAuth flow.
- **A login wait instead of an error.** Signed out, agy prints "Authentication required" and waits for a
  browser login. Its credentials can't be checked from outside, so the script watches for output that opens
  with that banner and ends the turn at once, which lets the Fallback start. Only the opening counts: a finished
  answer can quote the banner, which is how the first real Review of this change got cut short.

agy takes the prompt only as an argument value, not on stdin, so its prompt is capped at 120 KB (Linux limits
one argument to 128 KiB). The model is pinned to Gemini: agy also serves Claude models, and a Claude Reviewer
would share the Author's blind spots.

## Considered Options

- **Alternate strictly:** an exact 50/50 split, but it needs shared state across sessions and worktrees, for
  little gain over a coin flip.
- **Pin one Reviewer per Claude session:** a stable voice within a session, but no reliable session id
  reaches the script.
- **No Fallback on timeout:** keeps the full budget for the first try, but a hung Reviewer would then cost the
  whole Review.
