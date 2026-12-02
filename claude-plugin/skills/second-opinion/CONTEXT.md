# second-opinion

A second model family independently reviews the Author's work, and the Author reconciles what it finds, so the
user never sees an unverified or unanswered claim.

## Language

### Roles

**Reviewer**:
The second-opinion model that inspects a Review Target and never changes it: Muse Code (Meta), Gemini through agy (Google), GLM on Synthetic through octo (octofriend) or Claude Opus through claude (Anthropic) — never the Author's own model family.
_Avoid_: second model, checker, auditor

**Pick**:
The choice of Reviewer for one Review: a random order of the Reviewers outside the Author's own family unless the user forces one. The Rebuttal always goes to the Reviewer that made the Review.
_Avoid_: rotation, selection

**Fallback**:
Handing a randomly picked Review to the next Reviewer in the Pick's order when the current one is unavailable, errors or runs out of its half of the budget left. A forced Reviewer has no Fallback.
_Avoid_: retry, failover

**Author**:
The coding agent session (Claude Code, agy, Muse Code, etc.) whose work is under review and which reconciles every Finding.
_Avoid_: orchestrator, primary

### The review

**Review**:
One Reviewer session over one Review Target, from the first prompt through at most one Rebuttal.
_Avoid_: run, pass, check

**Follow-up**:
A Review of only what changed since an earlier Review's snapshot (usually the Author's fixes), told the earlier Findings and asked only for defects the change introduces or fixes that fail. It chains onto the earlier Review in the Ledger.
_Avoid_: re-review, second pass

**Review Target**:
The thing reviewed, which is either a Diff or a Plan.
_Avoid_: input, subject

**Diff**:
Code changes in the working tree or on a branch relative to its base, reviewed for correctness.
_Avoid_: patch, changeset

**Plan**:
A written design, ticket or plan reviewed before any code exists, for gaps and wrong assumptions.
_Avoid_: spec, proposal

**Finding**:
One claim by the Reviewer that something in the Review Target is wrong, with evidence and a failure scenario.
_Avoid_: issue, comment, bug report

**Severity**:
The Reviewer's label on a Finding: `bug` (wrong behaviour, or the change misses its intent), `risk` (security, data loss, races, broken contracts), `test-gap` (changed behaviour no test would catch breaking), `design` (correct today, built so the next change likely breaks it) or `nit`.
_Avoid_: priority, level

**Nit**:
A Finding about formatting or taste; dropped before reconciliation.
_Avoid_: suggestion, minor

**Advisory**:
A Confirmed `test-gap` or `design` Finding: reported, and never blocks a commit.
_Avoid_: soft finding, warning

### Reconciliation

**Rebuttal**:
The Author's single reply to the Reviewer arguing against the Findings it rejected on verification.
_Avoid_: pushback, challenge, debate

**Confirmed**:
A Finding the Author verified against the code as real.
_Avoid_: accepted, valid

**Disputed**:
A Finding the Author rejected but the Reviewer defended after the Rebuttal, so both sides are shown to the user.
_Avoid_: contested, unresolved

**Rejected**:
A Finding the Author rejected and the Reviewer conceded after the Rebuttal.
_Avoid_: dismissed, false positive

**Waiver**:
The user's explicit decision to commit despite a Confirmed Finding.
_Avoid_: override, skip

**Ledger**:
The append-only record, per repository, of every attempt to Review a Diff, including skipped and unavailable ones.
_Avoid_: log, history, run list

**Covered**:
A Diff is Covered when a chain of Ledger entries from its base accounts for all but fewer than 20 of its changed code lines.
_Avoid_: reviewed (for a whole PR), approved

**PR Gate**:
The check that stops a pull request from being opened while its Diff is not Covered. When the uncovered rest follows a reviewed run, it asks for a Follow-up of that run, not a whole-branch Review.
_Avoid_: review guard, hook

## Relationships

- A **Review** covers exactly one **Review Target** and produces zero or more **Findings**
- Every **Finding** that is not a **Nit** ends as exactly one of **Confirmed**, **Disputed** or **Rejected**
- A **Review** contains at most one **Rebuttal**, covering every Finding the **Author** rejected
- A **Review** has exactly one **Reviewer**; a **Fallback** changes which one before any Finding exists, never after
- A **Follow-up** reviews only the delta after one earlier **Review**; code outside that delta is never re-reviewed
- A **Confirmed** `bug` or `risk` Finding on a **Diff** blocks the commit until it is fixed or given a **Waiver**; an **Advisory** or **Disputed** one never blocks

## Example dialogue

> **Dev:** "The **Reviewer** said the nil check is missing. Do we block the commit?"
> **Domain expert:** "Only if the **Author** verifies it. Here the guard is two lines up, so the Author rejected it and sent it back in the **Rebuttal**."
> **Dev:** "And the Reviewer?"
> **Domain expert:** "It conceded, so the Finding is **Rejected** and gets one line in the report. If it had defended the claim, it would be **Disputed**: shown with both sides, but not blocking."

## Flagged ambiguities

- "second set of eyes" was used for both the model and the whole process. Resolved: the model is the **Reviewer** and the process is a **Review**.
