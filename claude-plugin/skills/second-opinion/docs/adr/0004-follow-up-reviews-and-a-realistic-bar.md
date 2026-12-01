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
