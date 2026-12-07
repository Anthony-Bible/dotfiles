---
name: year-in-review
description: Year in review ("Wrapped") of the user's work with Claude, in the terminal, on code forges and in connected apps. Collects Claude Code transcripts (CLI, desktop Code tab, mobile, including the bash commands and connectors Claude used), Cowork sessions, an optional claude.ai data export, timestamped shell history, GitHub contributions, GitLab events and counts from the session's live connectors (Slack, Gmail, Calendar, Drive and others) into one Stats File, then builds a Wrapped-style dashboard and ends with a short motion-graphics Finale, published as pages and recorded to MP4. Use when the user asks for a "year in review", "wrapped", "my year with Claude", "recap of my year/coding/commits", "what did I do in Slack/email this year", or year-end stats and graphics about their Claude usage or GitHub/GitLab activity.
---

# year-in-review

Terms (Review Year, Source, Coverage, Stats File, Highlight, Wrapped Page, Finale) are defined in `CONTEXT.md`
next to this file. Use them exactly.

Scripts (paths relative to this skill's base directory):

- `scripts/year_in_review.py collect` collects every Source into the Stats File (and `retention` reports how long
  transcripts are kept and the disk cost of keeping more). It uses the stdlib only and runs
  in seconds.
- `scripts/record_finale.py PAGE OUT.mp4` renders a seekable Finale to video frame by frame. It needs `uv`
  (which fetches Playwright), `ffmpeg`, and Chrome or Playwright's Chromium.

Work in one output folder: `$HOME/year-in-review/<label>/` (create it). It holds `connectors.json`,
`stats.json`, `wrapped.html`, `finale.html` and `finale.mp4`.

## 1. Live connectors (before collecting)

The script can't reach the user's connected apps, so you gather their counts and hand them to it. Look for
connectors in this session (ToolSearch for `slack`, `gmail`, `calendar`, `drive`, `docs`, `linear`, `jira`,
`notion`, `github` and any others listed). For each one you find, count the user's **own** activity in the
Review Year:

| Connector | What to count (examples) |
|---|---|
| Slack | messages the user sent (`from:me` searches per month), channels they posted in most, DMs vs channels |
| Gmail | threads sent (`in:sent after:… before:…`), threads received |
| Calendar | events, timed events, events with other attendees, meeting hours |
| Drive / Docs | files created or edited by the user |
| Issue trackers | issues opened, closed, commented |

Rules:

- **Counts only.** Read no message bodies, subjects or titles. Request the leanest view a tool offers (Gmail:
  `THREAD_VIEW_IDS_ONLY`). Count large results with `jq` on the saved output file rather than reading it.
  Channel or project names may go in `top` lists; people's names and addresses never do.
- Page through every result when it's affordable. When a search caps its results or you stop early, record
  what you counted and set `"lower_bound": true`. Never extrapolate.
- Per-month counts (`monthly`) feed charts. When they would take more than about 12 calls per connector, give
  the year total only.
- A connector that isn't in the session gets `"status": "skipped"` with a note, so the report can name it.

Write `connectors.json` (the collector drops anything outside this shape):

```json
{"slack": {"label": "Slack", "status": "ok", "lower_bound": false, "note": "how it was counted",
           "totals": {"messages_sent": 1234},
           "monthly": {"2026-01": {"messages_sent": 90}},
           "top": {"channels": [{"name": "eng", "count": 400}]}},
 "gmail": {"label": "Gmail", "status": "skipped", "note": "no Gmail connector in this session"}}
```

## 2. Collect

```
scripts/year_in_review.py collect --year 2026 --out ~/year-in-review/2026/stats.json \
    [--connectors ~/year-in-review/2026/connectors.json] [--claude-export ~/Downloads/data-….zip] \
    [--skip github|gitlab|claude_code|cowork|shell]
```

- Claude's own terminal and connector use come from the transcripts: `claude.bash` (programs run, plus
  subcommands of git, gh and other CLIs; never full command lines) and `claude.connectors` (MCP server calls;
  `internal: true` marks the app's own plumbing, such as `ccd-*` or `workspace`: leave it out of charts).
- The user's own shell comes from history files, but only from entries with timestamps (zsh
  `EXTENDED_HISTORY`, bash `HISTTIMEFORMAT`, or atuin). Untimed history is skipped with a note on how to turn
  timestamps on. Pass that note on to the user.

- Default is the current calendar year. `--since/--until` (local dates, inclusive) set any other window.
- **Claude.ai chats are not stored locally.** If the user wants them, they request a data export from their
  claude.ai account settings and pass the zip. Mention this once. Never block on it. The export parser follows
  the documented `conversations.json` shape and has not yet been run on a real export: if it errors, report it
  and carry on.
- GitLab runs only when `GITLAB_TOKEN` is set (`GITLAB_HOST` for self-hosted). GitHub uses `gh auth`.
- If a Source returns `error`, report its `note` and carry on with the rest.

## 3. Check Coverage and Highlights with the user (before anything is published)

Read `stats.json`. Tell the user, in one short table, each Source's status and Coverage.

**Transcript retention.** Claude Code deletes local transcripts older than `cleanupPeriodDays` (default 30), so
Claude Code's Coverage is usually weeks, not a year. `stats.json` → `retention` says how long they are kept and
what keeping more would cost. Get the same data on its own, without collecting, from
`scripts/year_in_review.py retention`.

- When `retention.below_year` is true, ask the user (AskUserQuestion when available) whether to keep
  transcripts longer. The question must say, from `retention`:
  - the current setting: `effective_days`, and whether it comes from the default or from the user's settings;
  - today's use: `on_disk.bytes_on_disk` over `on_disk.days_on_disk` days, and both daily rates
    (`avg_bytes_per_day`, and `recent_bytes_per_day` over the last 14 days);
  - the extrapolated storage for each option, as a range from the average rate to the recent rate
    (`projected_suggested_bytes` for 400 days, `projected_year_bytes` per year kept), next to
    `disk_free_bytes`. It is an extrapolation from current use, so say "about".

  Options: **400 days** (recommended: a full calendar year plus room to run the review in January), **keep
  them for years** (use 3650; storage grows by the per-year figure every year, uncapped), **leave it at
  `effective_days`**.
- On a yes, run `scripts/year_in_review.py retention --set-days <N>`. It sets only `cleanupPeriodDays` in
  `~/.claude/settings.json` and keeps every other key. Then tell the user that it applies from now on: it doesn't
  bring back transcripts already deleted, so this year's review stays partial and next year's will be full. If
  their settings file is generated (dotfiles, a setup script), mention that the key belongs there too.
- When `set_by` is `managed`, an administrator's managed settings decide retention. Don't offer to change it;
  say so instead.
- When `below_year` is false but Claude Code's Coverage is still short, retention was raised recently. Say the
  next review will cover more, and don't ask.

Then list every `highlights[].text` verbatim and ask **one** question: keep all, drop some, or drop all. They are
scrubbed prompt excerpts that will be published, so the user decides. Remove the dropped ones from your working
copy of the stats (never edit the collector's output in place: write `stats.public.json`). Also skim
`top_words` and `claude.projects` for anything that looks private (a client name, a person) and ask about it in
the same question.

## 4. Wrapped Page

Build one page from `stats.public.json`. Read the artifact `guide` (intent `other`, then topic `design`) and the
`dataviz` skill first, if this session has them.

Content, in this order (skip a section whose Source is empty):

1. **Headline figures**: Claude prompts, sessions, active hours, output tokens; GitHub contributions, commits,
   PRs; GitLab events. Each with its Source.
2. **Year calendar heatmap** from `combined_daily` (Claude prompts and forge contributions as two rows, or a
   toggle). This is the picture.
3. **Month by month** (`claude.monthly`, GitHub daily rolled up to months).
4. **How you work**: `hour_of_day` and `weekday` (prompts), `surfaces`, `models`, top `tools`, `slash_commands`.
5. **Where**: `claude.projects`, `forges.github.top_repos` (+ `languages`), `forges.gitlab.top_projects`.
6. **In the terminal**: `claude.bash` (top programs, `git` and `gh` subcommands, commands per Bash call) and,
   when its status is ok, `shell` (your own commands), labelled apart: "Claude ran" vs "you ran".
7. **Connectors**: `claude.connectors` (non-internal only) as "what Claude reached for", and
   `connectors_live` as "your year in Slack, email, calendar…", with every `lower_bound` figure shown as "at
   least".
8. **Records**: busiest day, longest session, longest streak (Claude and GitHub separately).
9. **Highlights** (only the ones the user kept) and a small `top_words` cloud.
10. **Coverage footer**: every Source with its status and dates.

Rules:

- **Every Claude chart states its Coverage** in its caption (for example "Claude Code · Nov 4 – Dec 6"). Never
  imply a full year of Claude data when Coverage is shorter. Never pad or invent missing months.
- In the heatmap, show a zero Claude day as **unknown** (hatched) unless every ok Claude Source's Coverage
  includes it. One Source with old data (Cowork) must not make pruned Claude Code days look like zeros.
- `automation_sessions`/`automation_prompts` are headless `claude -p` runs (scripts, other tools). Show them as
  one separate figure, never mixed into the human totals. `totals.prompts` excludes slash commands; their count
  is `totals.slash_commands`.
- Embed the stats in a `<script type="application/json">` block. Write the page with a `__STATS__`
  placeholder and substitute the JSON with `</` escaped as `<\/`. Treat every string from it as text (escape
  it or use `textContent`).
- Axis labels for month and hour bars go in a grid with the same column count as the bars. Spreading a few
  labels with `space-between` puts them under the wrong bars.
- Screenshot it at 1280px and at 390px in dark mode, and look at both before publishing.

Write it to `wrapped.html` and, when the artifact tools exist, publish it as a private artifact with
`publish_files`. Without them, the local file is the deliverable. `publish_files` only attaches files inside the
session's folders, and the output folder usually isn't one of them. Copy each page into the session's scratchpad
(or working folder) as `<name>/index.html` and publish that copy.

## 5. Finale (the closing animation)

A 20–30 second, 9:16 (1080×1920) motion piece in the style of a year-end "wrapped": scene cuts, counters ticking
up, bars growing, the heatmap filling in day by day, ending on a title card with the year. Plan 6–9 scenes from
the most striking numbers in `stats.public.json`, one idea per scene. Write it to `finale.html` as one
self-contained page. Use only inline JS/CSS and Google Fonts; no libraries are needed.

**Contract (required, so the recorder can render it):**

```js
window.finale = {
  duration: 26000,                 // ms
  seek(ms) { /* set every element's state from ms alone */ },
};
```

- `seek` is **pure**: the frame depends only on `ms`, so seeking backwards works. No CSS transitions or
  animations, no `setTimeout`, no state carried between calls. Compute every property (opacity, transform,
  counter text, bar width) from `ms` with easing helpers.
- On load, without `?record=1`, autoplay by calling `seek(performance.now() - t0)` in `requestAnimationFrame`,
  loop at the end, and show a small replay control. With `?record=1`, hide controls and don't autoplay.
- `prefers-reduced-motion`: seek to the final frame and stay there.
- Lay out at a fixed 1080×1920 stage scaled to fit the viewport (`transform: scale()`), so the recording and the
  page match.
- **Cut between scenes; don't crossfade them.** Two overlapping scenes with the same background read as a
  double exposure. Switch the visible scene hard at the boundary, and fade each scene's content out before the
  cut and in after it, using a same-colour cover (`.sc::after{background:inherit;opacity:var(--cover)}`).
- Give the heatmap scene most of the frame. On a 9:16 stage, fold the year into two half-year blocks
  (27 weeks × 7 days each), and stop the sweep at the Review Year's last day.

A minimal timeline helper to start from:

```js
const clamp=(x,a=0,b=1)=>Math.min(b,Math.max(a,x));
const ease=t=>1-Math.pow(1-t,3);
const span=(ms,start,len)=>ease(clamp((ms-start)/len));          // 0→1 over [start,start+len]
const scene=(ms,start,end,fade=300)=>Math.min(span(ms,start,fade),1-span(ms,end-fade,fade));
```

**Check it before recording.** Record a 2 fps draft (`--fps 2`, a few seconds) and look at a contact sheet of
scene midpoints and boundaries:
`ffmpeg -i draft.mp4 -vf "select='eq(n\,3)+eq(n\,11)+eq(n\,25)',scale=270:480,tile=3x1" -frames:v 1 sheet.png`.
Fix overlaps, overflow, orphaned items and blank scenes. The recorder refuses a `seek()` that isn't pure. Fix
the page rather than passing `--no-check`.

Then record:

```
scripts/record_finale.py ~/year-in-review/2026/finale.html ~/year-in-review/2026/finale.mp4 [--fps 30]
```

Pull 3 frames from the MP4 and look at them. Publish `finale.html` as a private artifact too (pages can't carry
the MP4 download, so the video stays a local file). Send the MP4 to the user (SendUserFile if available).

## 6. Report

Lead with 3–4 headline numbers in prose, then the Wrapped Page and Finale links and the MP4 path. Name any Source
that was skipped or errored and what would enable it. Ask before sharing either artifact with anyone else.
