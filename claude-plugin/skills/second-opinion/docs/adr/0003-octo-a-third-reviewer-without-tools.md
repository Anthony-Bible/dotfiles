# Add GLM on Synthetic through `octofriend prompt` as a third Reviewer, without tools

A third Reviewer joins muse and agy: GLM-5.3 on Synthetic, called through octofriend's `prompt` subcommand and
named `octo`. The Pick now shuffles all three per Review. Each try except the last gets half of the budget left
(10, 5 and 5 minutes of the default 20), so two hung Reviewers still leave the third some time.

octofriend's agent, the part with file and shell tools, only runs in its interactive app. Scripting it would mean
`--unchained` (every tool runs without asking), Docker for isolation and terminal automation to drive the
interface. `octofriend prompt` is the only headless entry point, and it is one model call with no tools. That
shapes everything else:

- **The Reviewer sees only the prompt.** It cannot open a caller, run a test or read git history, so its
  Findings are weaker than muse's or agy's, which can read the snapshot. The prompt carries the Diff plus the full
  new version of each changed code file. When that does not fit in one argv string (120 KB, the same cap as agy's),
  it falls back to the Diff with 25 lines of context, cut to fit if need be, and a warning in the output says what
  the Reviewer did not see. A Plan Review sends the Plan alone, and the prompt says the Reviewer cannot check it
  against the repository.
- **Read-only by construction.** With no tools there is nothing to sandbox and no worktree to create. That is
  the upside of the same limit.
- **No schema enforcement.** The JSON Schema rides in the system prompt, and the script takes the first JSON
  object it finds in the answer: the whole text, a fenced block, or the outermost braces.
- **No session.** The Rebuttal turn repeats the turn-1 request (cut to fit) and the numbered Findings ahead of
  the Author's arguments.
- **Config only from `$HOME`.** `prompt` ignores `--config` and reads `$HOME/.config/octofriend/octofriend.json5`.
  The script writes a config naming one model (GLM-5.3 at `api.synthetic.new`, keyed from `SYNTHETIC_API_KEY`)
  into the run directory and runs octofriend with `HOME` pointed there. The model is pinned, the user's own octo
  config and rules files never reach the Review, and no Claude model can be configured by accident.
- **Effort through the config.** The model entry's `reasoning` setting becomes `reasoning_effort`. GLM-5.3 takes
  only `low`, `high` and `max` (anything else is an error) and defaults to `max`, while octo's config takes only
  low, medium or high. So `--effort` maps to `low` or, from medium up, `high`. The first real Review sent no
  setting, so it ran at `max` (about 75K output tokens per task on Z.ai's Code Bench, against about 50K for `high`).
  On a 508-line Diff it reasoned for 19 minutes, much of it counting line numbers by hand, and ran out of output
  tokens with no answer. So the full files go in with
  their lines numbered, and an empty answer is reported as reasoning that ran out.

octofriend opens an interactive auth screen when the model's key is missing. With stdin on `/dev/null`, as the
script always runs it, that screen crashes at once with exit 1 instead of waiting. The script also checks
`SYNTHETIC_API_KEY` before it picks octo. On a request error octofriend prints a cURL dump of the whole request,
with the key already redacted, so the error the Author sees is cut off where that dump starts.

## Considered options

- **Call Synthetic's API directly from Python.** A real second turn, and no argv cap or hidden auth screen, but
  an HTTP client in a stdlib-only script for little gain. The user chose `octofriend prompt`.
- **Drive octofriend's interactive agent.** It would read files, but it needs `--unchained`, Docker and terminal
  automation. Too fragile, and too much risk to the real checkout.
- **Keep octo as a last resort only.** Rejected: an even three-way Pick gives the code a third model family as
  often as the other two.
