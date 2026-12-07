# year-in-review

A yearly look back at one person's work with Claude and on code forges, ending in a shareable dashboard and a short animation.

## Language

**Review Year**:
The window being reviewed: a calendar year by default, or explicit `since`/`until` dates.
_Avoid_: period, range

**Source**:
One place activity is read from: Claude Code, Cowork, Claude.ai Export, Shell History, GitHub, GitLab, or a Live Connector.
_Avoid_: provider, integration

**Coverage**:
The dates a Source actually has data for inside the Review Year. It is often shorter than the Review Year because of Retention, and every chart built from that Source states it.
_Avoid_: range, history

**Retention**:
How long Claude Code keeps local transcripts before deleting them. It caps Claude Code's Coverage, and raising it costs disk space in proportion to how much the user works with Claude.
_Avoid_: cleanup, pruning (those are what happens when Retention runs out)

**Claude Code**:
Coding-agent sessions recorded locally, whether started from the terminal (CLI) or from the desktop or mobile app (Surface).

**Cowork**:
Desktop agent-mode sessions, recorded separately from Claude Code.

**Claude.ai Export**:
The data-export archive a user requests from claude.ai. It is the only Source for plain chat history, and it is optional.

**Shell History**:
The user's own terminal commands, from history files that carry timestamps. Untimed history can't be placed in a Review Year and is never counted.

**Live Connector**:
A connected app (Slack, Gmail, Calendar, Drive…) that Claude queries at review time for counts of the user's own activity. It is distinct from a connector Claude merely *used* in a transcript, which is part of Claude Code or Cowork.
_Avoid_: integration

**Stats File**:
The single aggregated JSON the collector writes. It is the only thing the dashboard and the Finale are built from.

**Highlight**:
A short, scrubbed excerpt of a prompt chosen for flavour (first prompt of the year, opening line of the longest session). It is the only prompt text allowed into the Stats File.

**Wrapped Page**:
The dashboard artifact built from the Stats File.

**Finale**:
The closing animation built from the Stats File, published as a page and optionally recorded to video.
_Avoid_: outro, video (the video is one rendering of the Finale)

## Relationships

- A **Review Year** has one **Coverage** per **Source**
- **Retention** limits how far back **Claude Code** Coverage can reach; it never brings back deleted transcripts
- A **Stats File** feeds exactly one **Wrapped Page** and one **Finale**
- A **Highlight** comes only from **Claude Code**, **Cowork** or a **Claude.ai Export**

## Flagged ambiguities

- "transcripts for Claude desktop" covered two things: the desktop Code tab (part of **Claude Code**) and **Cowork**. Plain desktop chats exist only in a **Claude.ai Export**.
