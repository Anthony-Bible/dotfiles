# Review fixes with a Follow-up of the delta, and hold Findings to a realistic trigger

Fixing a Review's Findings kept leading to another full Review. The Ledger shows it: on one branch, four Reviews
against the same base grew from 658 to 903, 1087 and 1437 code lines, and each found three to six new "bugs", most
of them further-out edge cases in code the earlier Reviews had already seen (a `gh pr new` alias, then `--attach`
flags, then trailing `--help`, then `~otheruser` paths). Two things fed the loop:

- **Scope.** Once a fix pushed the uncovered lines past 20, the PR Gate refused and told the Author to run a
  whole-branch Review. Each one re-read everything, often with a different Reviewer from the random Pick, and found
  something new.
- **The bar.** The prompt told the Reviewer to assume there is at least one defect and to return an empty list
  only after trying to break every path with hostile inputs. A Reviewer told that will always find something.

Decisions:

- **Follow-up.** `review diff --followup <run>` takes that run's snapshot as the base, so the Diff is only what
  changed since (the fixes). The prompt lists the earlier Findings and asks only for defects the change
  introduces or fixes that do not fix; code outside the delta and Findings the Author left alone (rejected or
  waived) are out of scope. It goes to the earlier run's Reviewer first so the same model judges its own Findings'
  fixes, with the Fallback behind it. The Ledger entry's base_tree is the earlier snapshot's tree, so the gate's
  chain needs no change.
- **`--auto` follows up by itself.** Most of the looping Reviews were the pre-commit `review diff --auto` run again
  on the same base. When the Ledger has a reviewed run chained from the Diff's base, `--auto` becomes a Follow-up
  of the newest one; `--fresh` opts out, and a Review the user asks for by name (no `--auto`) is always whole.
- **The gate points at it.** When the uncovered rest follows a reviewed run (the nearest one back along the chain,
  past any skipped small fix), its output names that run as `followup`, and the hook's refusal asks for a Follow-up instead of a whole-branch Review.
- **A realistic bar.** A `bug` or `risk` needs a trigger a caller, user or environment can plausibly produce;
  contrived inputs, attackers who already control trusted input, and cases outside the stated intent are nits at
  most, and an empty list is a valid answer.

Termination comes from scope, not tone: each Follow-up sees only the newest delta, which shrinks as fixes get
smaller, and one under 20 code lines is skipped by `--auto` and still chains. Rejected: exempting fixes from review
(the fix is never checked) and a hard cap on Follow-ups (the shrinking delta already bounds it).

## Amended 2026-12-08: follow up a Review that ends at the base

`--auto` only followed runs chained *from* the Diff's base, so the commonest fix loop missed it: commit the fixes,
then `review diff --auto --base HEAD~1` (or commit the reviewed work and review the uncommitted fix with base
HEAD). There the earlier Review's snapshot *is* the base. The Diff was already only the fix, but the Reviewer got
no earlier Findings, no Follow-up rules and a random Pick, so each fix round read like a fresh Review.

- `--auto` now also follows the nearest reviewed run whose chain ends at the base, walking back past skipped and
  unavailable entries as the gate's `followup` does, so both name the same run. A run chained from the base still
  wins: it is newer. Such a Follow-up takes only the earlier run's Findings and Reviewer; its Diff keeps its own
  base, so the small skipped fixes walked past are not reviewed again.
- It cannot tell a fix from new work on the same branch, so every per-commit `--auto` Review on a feature branch
  after the first is now a Follow-up of the one before: told its Findings, sent to its Reviewer first. The
  Follow-up prompt already asks for every changed line to be reviewed, so new work still gets a full read; the
  cost is less Reviewer variety from commit to commit (`--fresh` restores the random Pick).
- **Branch guard.** It does so only when the base commit is not on the default branch (the gate's lookup; no
  default branch found means no walk back), and the walk stops at the tree where the branch left the default
  branch, so a skipped first commit cannot step it onto an older Review. The Ledger links trees by content, so a fresh branch cut from `main`
  after a merge starts on the very tree the merged PR's last Review ended at; without the guard, new work would
  become a Follow-up of that PR's Findings. Rejected: requiring blocking Findings on the run (a merged PR whose
  last Findings were waived still traps the next branch), a time window (arbitrary) and the same session (fixes
  often land in a new one). Cost: work committed straight to the default branch never follows back.
