"""Contract tests for second-opinion.py, run against a throwaway repo and a fake `muse` on PATH.

  python3 -m unittest discover -s claude-plugin/skills/second-opinion/scripts
"""
import json, os, random, re, shutil, signal, subprocess, sys, tempfile, time, unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "second-opinion.py")

# Answers like `muse exec --json`: one terminal record whose text is the Findings answer in $FAKE_MUSE_ANSWER
# (a file holding the whole terminal record), or an empty Findings list.
FAKE_MUSE = """#!/bin/sh
[ "$1" = "--version" ] && { echo "muse 0.0.0-fake"; exit 0; }
[ -n "$FAKE_MUSE_ANSWER" ] && { cat "$FAKE_MUSE_ANSWER"; exit 0; }
echo '{"payload_type": "run.terminal.completed", "payload": {"terminal": "completed", "text": "{\\"findings\\": []}"}}'
"""


class ReviewDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "repo")
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        muse = os.path.join(bin_dir, "muse")
        with open(muse, "w") as f:
            f.write(FAKE_MUSE)
        os.chmod(muse, 0o755)
        self.env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], META_API_KEY="fake",
                        SECOND_OPINION_REVIEWER="muse",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def write(self, path, data):
        with open(os.path.join(self.repo, path), "wb") as f:
            f.write(data)

    def review_of(self, lines):
        """(stdout JSON, stderr, run.json) of a Review of a Diff adding `lines` code lines."""
        self.write("big.go", "".join(f"line {n}\n" for n in range(lines)).encode())
        proc = subprocess.run([sys.executable, SCRIPT, "review", "diff", "--intent", "test"], cwd=self.repo,
                              env=self.env, capture_output=True, text=True)
        result = json.loads(proc.stdout)
        return result, proc.stderr, json.load(open(os.path.join(result["run"], "run.json")))

    def test_a_diff_over_the_large_limit_warns_on_stderr_and_is_flagged_in_run_json(self):
        result, err, meta = self.review_of(401)
        self.assertIn("per commit", err)
        self.assertIs(meta.get("large_diff"), True)
        self.assertEqual(result["status"], "ok")

    def test_a_diff_at_the_large_limit_does_not(self):
        result, err, meta = self.review_of(400)
        self.assertNotIn("per commit", err)
        self.assertNotIn("large_diff", meta)
        self.assertEqual(result["status"], "ok")

    def review(self, *args):
        proc = subprocess.run([sys.executable, SCRIPT, "review", "diff", "--intent", "test", *args], cwd=self.repo,
                              env=self.env, capture_output=True, text=True)
        return proc.returncode, json.loads(proc.stdout)

    def write_fixtures(self, count):
        # No NUL byte, so git treats them as text and puts the raw bytes in the Diff (issue #28)
        rng = random.Random(28)
        names = []
        for i in range(count):
            blob = bytes(rng.choice(range(1, 256)) for _ in range(rng.randint(1, 400))) + b"\xff\xfe\n"
            names.append(f"fixture{i}.ulaw")
            self.write(names[-1], blob)
        return names

    def prompt(self, result):
        with open(os.path.join(result["run"], "turn1.prompt.md"), encoding="utf-8") as f:
            return f.read()

    def test_non_utf8_files_are_named_but_their_bytes_stay_out_of_the_diff(self):
        fixtures = self.write_fixtures(20)
        self.write("main.go", b"package main\n" + b"".join(b"var v%d = %d\n" % (n, n) for n in range(30)))
        self.write("notes.go", "package main\n\n// héllo ✓ — UTF-8 that is not ASCII\n".encode())
        code, result = self.review("--auto")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(sorted(result["omitted"]), sorted(fixtures))
        self.assertEqual(sorted(result["code_files"]), ["main.go", "notes.go"])
        prompt = self.prompt(result)
        for name in fixtures:
            self.assertIn(name, prompt)
        self.assertNotIn("�", prompt)
        self.assertIn("var v29 = 29", prompt)
        self.assertIn("héllo ✓", prompt)

    def test_a_utf8_diff_reaches_the_reviewer_unchanged(self):
        # every kind of file pair git can list, so the per-file split lines up with --numstat
        body = b"".join(b"line %d\n" % n for n in range(40))
        for name in ("moved.go", "gone.go", "mode.sh", "edited.go"):
            self.write(name, body)
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
        self.git("mv", "moved.go", "renamed.go")
        os.remove(os.path.join(self.repo, "gone.go"))
        os.chmod(os.path.join(self.repo, "mode.sh"), 0o755)
        self.write("edited.go", body + "// diff --git a/x b/x — looks like a header, is not one\n".encode())
        self.write("with space.go", b"package main\n")
        self.write("real.bin", b"\x00\x01\xff")
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["omitted"], [])
        expected = subprocess.run(["git", "diff", result["base"], result["snapshot"]], cwd=self.repo, env=self.env,
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.assertIn("```diff\n" + expected + "\n```", self.prompt(result))

    def commit_bodies(self, names, lines=60):
        for name in names:
            os.makedirs(os.path.dirname(os.path.join(self.repo, name)) or self.repo, exist_ok=True)
            self.write(name, b"".join(b"%s line %d\n" % (name.encode(), n) for n in range(lines)))
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")

    def rename_and_edit(self, src, dst):
        os.makedirs(os.path.dirname(os.path.join(self.repo, dst)) or self.repo, exist_ok=True)
        self.git("mv", src, dst)
        with open(os.path.join(self.repo, dst), "ab") as f:
            f.write(b"added one\nadded two\n")

    def test_a_renamed_and_edited_doc_counts_no_code_lines(self):
        self.commit_bodies(["docs/a.md"])
        self.rename_and_edit("docs/a.md", "docs/b.md")
        self.write("main.go", b"package main\n")
        code, result = self.review("--auto")
        self.assertEqual(result["code_lines"], 1, result)
        self.assertEqual(result["code_files"], ["main.go"])

    def test_a_renamed_and_edited_code_file_still_counts_its_changed_lines(self):
        self.commit_bodies(["pkg/a.go"])
        self.rename_and_edit("pkg/a.go", "pkg/b.go")
        code, result = self.review()
        self.assertEqual(result["code_lines"], 2, result)
        self.assertEqual(result["code_files"], ["pkg/b.go"])

    def test_a_rename_across_kinds_is_judged_by_its_destination(self):
        self.commit_bodies(["a.go", "b.md"])
        self.rename_and_edit("a.go", "a.md")  # code -> doc: no code
        self.rename_and_edit("b.md", "b.go")  # doc -> code: counts
        code, result = self.review()
        self.assertEqual(result["code_files"], ["b.go"])
        self.assertEqual(result["code_lines"], 2, result)

    def test_paths_with_spaces_and_arrows_are_judged_by_their_extension(self):
        names = ["my docs/a => b.md", "my docs/x {y => z}.go", "tab\there.md"]
        self.commit_bodies(names)
        self.rename_and_edit("my docs/a => b.md", "my docs/c => d.md")
        self.rename_and_edit("my docs/x {y => z}.go", "my docs/p {q => r}.go")
        code, result = self.review()
        self.assertEqual(result["code_files"], ["my docs/p {q => r}.go"])
        self.assertEqual(result["code_lines"], 2, result)

    def test_code_lines_equal_the_sum_over_code_destinations(self):
        rng = random.Random(39)
        exts = [".go", ".py", ".sh", ".md", ".txt", ".json", ".yaml"]
        for trial in range(6):
            with self.subTest(trial=trial):
                self.setUp()
                try:
                    stems = rng.sample(["a", "b c", "d => e", "{f}", "g-h", "i_j", "k"], 4)
                    pairs = [(f"d/{s}{rng.choice(exts)}", f"d/{s}2{rng.choice(exts)}") for s in stems]
                    self.commit_bodies([src for src, _ in pairs])
                    expected = 0
                    for src, dst in pairs:
                        self.rename_and_edit(src, dst)
                        if os.path.splitext(dst)[1] not in (".md", ".txt", ".json", ".yaml"):
                            expected += 2
                    code, result = self.review()
                    self.assertEqual(result["code_lines"], expected, (pairs, result))
                finally:
                    self.tearDown()

    def test_non_utf8_lines_do_not_count_toward_the_auto_threshold(self):
        self.write_fixtures(20)  # hundreds of "lines" between them
        self.write("main.go", b"package main\n")
        code, result = self.review("--auto")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["code_files"], ["main.go"])
        self.assertEqual(result["code_lines"], 1)

    def test_invalid_utf8_in_a_plan_still_reaches_the_reviewer(self):
        self.write("PLAN.md", b"# Plan\n\nStore the \xff\xfe marker, then ship.\n")
        proc = subprocess.run([sys.executable, SCRIPT, "review", "plan", "PLAN.md"], cwd=self.repo, env=self.env,
                              capture_output=True, text=True)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0, result)
        with open(os.path.join(result["run"], "turn1.prompt.md"), encoding="utf-8") as f:
            self.assertIn("then ship.", f.read())

    def answer_with(self, findings):
        path = os.path.join(self.tmp.name, "answer.jsonl")
        record = {"payload_type": "run.terminal.completed",
                  "payload": {"terminal": "completed", "text": json.dumps({"findings": findings})}}
        with open(path, "w") as f:
            f.write(json.dumps(record) + "\n")
        self.env["FAKE_MUSE_ANSWER"] = path

    def test_every_non_nit_severity_reaches_the_author_and_only_bugs_and_risks_block(self):
        severities = ["bug", "risk", "test-gap", "design", "nit", "nit"]
        self.answer_with([{"file": "main.go", "line": i, "section": None, "severity": sev, "claim": f"claim {i}",
                           "evidence": "e", "failure_scenario": "f"} for i, sev in enumerate(severities, 1)])
        self.write("main.go", b"package main\n")
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["nits_dropped"], 2)
        self.assertEqual({f["severity"]: f["blocking"] for f in result["findings"]},
                         {"bug": True, "risk": True, "test-gap": False, "design": False})
        self.assertEqual([f["id"] for f in result["findings"]], [1, 2, 3, 4])  # ids stay rebuttable

    def test_a_severity_outside_the_schema_blocks_and_a_missing_one_does_not_crash(self):
        self.answer_with([{"file": "main.go", "line": 1, "section": None, "severity": "critical", "claim": "c",
                           "evidence": "e", "failure_scenario": "f"},
                          {"file": "main.go", "line": 2, "section": None, "claim": "no severity",
                           "evidence": "e", "failure_scenario": "f"}])
        self.write("main.go", b"package main\n")
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertEqual([f["blocking"] for f in result["findings"]], [True, True])

    def test_the_reviewer_is_told_every_severity_and_the_intent(self):
        self.write("main.go", b"package main\n")
        code, result = self.review()
        self.assertEqual(code, 0, result)
        prompt = self.prompt(result)
        self.assertIn("The Author's stated intent: test", prompt)
        with open(os.path.join(result["run"], "turn1.schema.json")) as f:
            schema = json.load(f)
        enum = schema["properties"]["findings"]["items"]["properties"]["severity"]["enum"]
        for sev in enum:
            self.assertIn(f'"{sev}"', prompt)
        self.assertNotIn("An empty list is the right answer", prompt)

    def test_the_reviewer_is_held_to_realistic_triggers_and_may_find_nothing(self):
        self.write("main.go", b"package main\n")
        _, result = self.review()
        prompt = self.prompt(result)
        self.assertIn("realistic way to trigger it", prompt)
        self.assertIn("an empty list is a valid answer", prompt)
        self.assertNotIn("Assume there is at least one defect", prompt)
        self.assertNotIn("follow-up Review", prompt)


def run_script(repo, env, *args):
    proc = subprocess.run([sys.executable, SCRIPT, *args], cwd=repo, env=env, capture_output=True, text=True)
    return proc.returncode, json.loads(proc.stdout)


class Repo(unittest.TestCase):
    """A throwaway repo on `main` with a feature branch checked out, and helpers to write Ledger lines."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "repo")
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t", HOME=self.tmp.name)
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "init")
        self.git("checkout", "-q", "-b", "feat")
        self.serial = 0

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def tree(self, rev="HEAD"):
        return self.git("rev-parse", rev + "^{tree}")

    def commit(self, lines, name="code.go"):
        """A commit that adds `lines` code lines in a fresh file; returns (tree before, tree after)."""
        before = self.tree()
        self.serial += 1
        with open(os.path.join(self.repo, f"{self.serial}-{name}"), "w") as f:
            f.write("".join(f"line {self.serial} {n}\n" for n in range(lines)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"c{self.serial}")
        return before, self.tree()

    def ledger_file(self):
        return os.path.join(self.repo, ".git", "second-opinion", "ledger.jsonl")

    def ledger(self, base_tree, tree, status="reviewed"):
        os.makedirs(os.path.dirname(self.ledger_file()), exist_ok=True)
        with open(self.ledger_file(), "a") as f:
            entry = {"tree": tree, "base_tree": base_tree, "base": "x", "status": status, "code_lines": 0,
                     "run": None, "at": "2026-01-01T00:00:00Z"}
            if status is None:
                del entry["status"]
            f.write(json.dumps(entry) + "\n")

    def gate(self, *args):
        code, result = run_script(self.repo, self.env, "gate", "--base", "main", *args)
        self.assertEqual(code, 0, result)
        return result


class Gate(Repo):
    def test_a_diff_below_the_threshold_is_never_required(self):
        self.commit(19)
        result = self.gate()
        self.assertFalse(result["required"])
        self.assertEqual(result["code_lines"], 19)

    def test_non_code_files_never_count(self):
        self.commit(500, "notes.md")
        self.assertFalse(self.gate()["required"])

    def test_an_unreviewed_diff_is_required(self):
        self.commit(25)
        result = self.gate()
        self.assertTrue(result["required"])
        self.assertEqual(result["code_lines"], 25)

    def test_a_whole_branch_review_covers_it(self):
        self.commit(15)
        self.commit(15)
        self.assertTrue(self.gate()["required"])
        self.ledger(self.tree("main"), self.tree())
        self.assertFalse(self.gate()["required"])

    def test_three_per_commit_reviews_chain_to_cover_the_branch(self):
        for _ in range(3):
            self.ledger(*self.commit(15))
        self.assertFalse(self.gate()["required"])

    def test_a_last_commit_without_an_entry_is_required(self):
        self.ledger(*self.commit(15))
        self.commit(25)
        result = self.gate()
        self.assertTrue(result["required"])
        self.assertEqual(result["code_lines"], 25)

    def test_a_small_fix_after_a_review_passes_and_a_large_one_does_not(self):
        self.ledger(*self.commit(30))
        self.commit(5)
        self.assertFalse(self.gate()["required"])
        self.commit(20)
        self.assertTrue(self.gate()["required"])

    def test_skipped_and_unavailable_entries_chain_like_reviewed_ones(self):
        self.ledger(*self.commit(10), status="skipped")
        self.ledger(*self.commit(15), status="unavailable")
        self.ledger(*self.commit(18), status="reviewed")
        self.assertFalse(self.gate()["required"])

    def test_an_entry_whose_tree_is_gone_is_ignored(self):
        self.commit(30)
        self.ledger(self.tree("main"), "0" * 40)
        self.assertTrue(self.gate()["required"])

    def test_garbage_ledger_lines_and_cycles_do_not_matter(self):
        before, after = self.commit(30)
        self.ledger(after, before)  # a cycle back to the start
        self.ledger(before, before)
        with open(self.ledger_file(), "a") as f:
            f.write("not json\n[1]\n{}\n")
        self.assertTrue(self.gate()["required"])

    def test_a_busy_shared_ledger_stays_fast_and_still_chains(self):
        import time
        trees = []
        for k in range(320):  # other branches' snapshots in the shared Ledger: real trees, none on this branch
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, env=self.env, check=True,
                                  input=f"package p{k}\n" * 30, capture_output=True, text=True).stdout.strip()
            trees.append(subprocess.run(["git", "mktree"], cwd=self.repo, env=self.env, check=True,
                                        input=f"100644 blob {blob}\tother{k}.go\n", capture_output=True,
                                        text=True).stdout.strip())
        for a, b in zip(trees, trees[1:]):
            self.ledger(a, b)
        for _ in range(5):
            self.ledger(*self.commit(5))
        started = time.monotonic()
        result = self.gate()
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual((result["required"], result["code_lines"]), (False, 0), result)

    def test_a_non_utf8_code_file_is_counted_never_exempted(self):
        # diff_stats skips it; the gate over-counts it, which can only deny
        with open(os.path.join(self.repo, "audio.go"), "wb") as f:
            f.write(b"\xff\xfe\n" + b"sample\n" * 40)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fixture")
        self.assertTrue(self.gate()["required"])

    def test_a_pure_rename_between_node_and_base_tree_still_links(self):
        first = self.commit(30)
        self.git("mv", "1-code.go", "moved.go")
        self.git("commit", "-q", "-m", "mv")
        self.ledger(*first)
        self.ledger(first[1], self.tree())  # reviewed through the rename
        self.assertEqual(self.gate()["required"], False)

    def test_an_entry_naming_a_missing_subtree_is_ignored_not_fatal(self):
        before, after = self.commit(30)
        fake = "0" * 40
        self.ledger(before, fake)
        self.assertTrue(self.gate()["required"])

    def test_an_entry_whose_snapshot_lost_an_irrelevant_subtree_is_ignored(self):
        before, after = self.commit(30)
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, env=self.env, check=True,
                              input="package g\n", capture_output=True, text=True).stdout.strip()
        sub = subprocess.run(["git", "mktree"], cwd=self.repo, env=self.env, check=True,
                             input=f"100644 blob {blob}\tx.go\n", capture_output=True, text=True).stdout.strip()
        snap = subprocess.run(["git", "mktree"], cwd=self.repo, env=self.env, check=True, capture_output=True,
                              text=True, input=(self.git("ls-tree", before) + f"\n040000 tree {sub}\tgone\n").lstrip()
                              ).stdout.strip()
        os.remove(os.path.join(self.repo, ".git", "objects", sub[:2], sub[2:]))
        self.ledger(before, snap)
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (True, 30), result)

    def test_ledger_entries_with_non_hex_or_abbreviated_trees_are_ignored(self):
        before, after = self.commit(30)
        for bad in ("main", "HEAD^{tree}", after[:10], "deadbeef\nHEAD^{tree}"):
            self.ledger(before, bad)
            self.ledger(bad, after)
        self.assertTrue(self.gate()["required"])

    def test_a_submodule_bump_adds_no_code_lines(self):
        self.commit(5)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},vendor.go")
        self.git("commit", "-q", "-m", "bump")
        self.assertEqual(self.gate()["code_lines"], 5)

    def test_non_ascii_code_paths_are_counted(self):
        with open(os.path.join(self.repo, "\u00e9t\u00e9.go"), "w") as f:
            f.write("".join(f"x{i}\n" for i in range(30)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "na")
        self.assertEqual(self.gate()["code_lines"], 30)

    def test_an_orphan_branch_starts_from_the_empty_tree(self):
        self.git("checkout", "-q", "--orphan", "lonely")
        with open(os.path.join(self.repo, "a.go"), "w") as f:
            f.write("".join(f"x{i}\n" for i in range(30)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "orphan")
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (True, 30), result)

    def test_untracked_valid_scratch_code_never_breaks_a_chain(self):
        # every snapshot carries scratch.go, no commit does
        base = self.tree()
        prev = base
        scratch = os.path.join(self.repo, "scratch.go")
        with open(scratch, "w") as f:
            f.write("".join(f"s{i}\n" for i in range(30)))
        for n in range(3):
            name = os.path.join(self.repo, f"f{n}.go")
            with open(name, "w") as f:
                f.write("".join(f"v{i}\n" for i in range(15)))
            self.git("add", "-A")
            snap_tree = self.git("write-tree")
            self.git("reset", "-q", "scratch.go")
            self.ledger(prev, snap_tree)
            self.git("commit", "-q", "-m", f"f{n}")
            prev = self.tree()
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (False, 0), result)

    def test_a_large_tree_and_long_chain_stay_fast(self):
        import time
        for d in range(40):
            os.makedirs(os.path.join(self.repo, f"p{d}"))
            for f in range(50):
                with open(os.path.join(self.repo, f"p{d}", f"f{f}.go"), "w") as fh:
                    fh.write(f"package p\n// {d} {f}\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "tree")
        self.git("branch", "-f", "main")
        for k in range(120):
            before = self.tree()
            with open(os.path.join(self.repo, f"p{k % 40}", f"f{k % 50}.go"), "a") as fh:
                fh.write("x\n")
            self.git("commit", "-qam", f"c{k}")
            self.ledger(before, self.tree(), "skipped")
        self.commit(25)
        started = time.monotonic()
        result = self.gate()
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual((result["required"], result["code_lines"]), (True, 25), result)

    def test_a_rename_chain_over_an_unreviewed_edit_is_an_accepted_gap(self):
        self.commit(30, "a.go")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat")
        self.git("checkout", "-q", "feat")
        a = [n for n in os.listdir(self.repo) if n.endswith("a.go")][0]
        before = self.tree()
        self.git("mv", a, "b.go")
        self.git("commit", "-q", "-m", "rename")
        self.ledger(before, self.tree())
        with open(os.path.join(self.repo, "b.go"), "a") as f:
            f.write("".join(f"edit {i}\n" for i in range(30)))
        self.git("commit", "-qam", "unreviewed edit")
        before = self.tree()
        self.git("mv", "b.go", "c.go")
        self.git("commit", "-q", "-m", "rename again")
        self.ledger(before, self.tree())
        result = self.gate()
        # Accepted gap, like swapped contents: the key sums blobs over the code paths of the merge-base and HEAD only,
        # so the middle path b.go is invisible and the two reviewed renames link. Tracking every path a commit
        # touched would instead block real work (see the debug-file test below).
        self.assertFalse(result["required"], result)

    def test_a_scratch_file_added_and_removed_by_a_reviewed_commit_stays_covered(self):
        self.ledger(*self.commit(30, "real1.go"))
        self.commit(30, "dbg.go")  # unreviewed, later removed again
        before = self.tree()
        for n in os.listdir(self.repo):
            if n.endswith("dbg.go"):
                self.git("rm", "-q", n)
        with open(os.path.join(self.repo, "real2.go"), "w") as f:
            f.write("".join(f"r {n}\n" for n in range(30)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "swap debug for real")
        self.ledger(before, self.tree())
        self.assertFalse(self.gate()["required"])

    def test_untracked_scratch_never_committed_still_covers(self):
        t = self.commit(30)
        self.ledger(*t)
        with open(os.path.join(self.repo, "scratch.go"), "w") as f:
            f.write("".join(f"s {i}\n" for i in range(40)))
        self.assertFalse(self.gate()["required"])

    def test_head_names_the_branch_to_judge_from_another_checkout(self):
        self.commit(30)
        self.git("checkout", "-q", "main")
        self.assertFalse(self.gate()["required"])  # main itself has no Diff
        result = self.gate("--head", "feat")
        self.assertTrue(result["required"], result)
        self.assertEqual(result["head"], "feat")

    def test_head_falls_back_to_the_remote_ref(self):
        self.commit(30)
        self.git("update-ref", "refs/remotes/origin/only", "feat")
        self.git("checkout", "-q", "main")
        self.assertTrue(self.gate("--head", "only")["required"])

    def test_an_owner_qualified_head_names_its_branch(self):
        self.commit(30)
        self.git("checkout", "-q", "main")
        result = self.gate("--head", "someone:feat")
        self.assertTrue(result["required"], result)
        self.assertEqual(result["head"], "feat")

    def test_an_unresolvable_head_judges_HEAD_and_says_so(self):
        self.commit(30)
        result = self.gate("--head", "not-pushed-yet")
        self.assertTrue(result["required"], result)
        self.assertIn("not-pushed-yet", result["reason"])
        self.assertIn("judged HEAD", result["reason"])

    def test_a_head_that_looks_like_a_flag_fails_open(self):
        self.commit(30)
        result = self.gate("--head=--weird")
        self.assertFalse(result["required"])
        self.assertIn("head", result["reason"])

    def test_a_reviewed_tree_stays_covered_after_an_abandoned_follow_up_review(self):
        t1 = self.commit(30)
        self.ledger(*t1)
        os.makedirs(os.path.join(self.repo, "tmp"), exist_ok=True)
        with open(os.path.join(self.repo, "1-code.go"), "a") as f:
            f.write("".join(f"more {i}\n" for i in range(40)))
        self.git("add", "-A")
        snap = self.git("write-tree")
        self.git("reset", "-q", "--hard")
        self.ledger(t1[1], snap)  # a pre-commit Review of work then thrown away
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (False, 0), result)

    def test_a_stacked_branchs_review_does_not_uncover_the_base_branch(self):
        t1 = self.commit(30)
        self.ledger(*t1)
        self.git("checkout", "-q", "-b", "stacked")
        self.commit(40)
        self.ledger(t1[1], self.tree())
        self.git("checkout", "-q", "feat")
        self.assertFalse(self.gate()["required"])

    def test_a_waiver_line_in_a_commit_message_does_not_bypass(self):
        self.commit(30)
        self.git("commit", "-q", "--allow-empty", "-m", "fix\n\nsecond-opinion waiver: the user accepted it")
        self.assertTrue(self.gate()["required"])

    def test_an_entry_ending_at_head_but_based_on_a_foreign_tree_does_not_count(self):
        # a foreign tree that differs from the start tree in a code path that matters (the start tree's own file)
        self.git("checkout", "-q", "main")
        with open(os.path.join(self.repo, "base.go"), "w") as f:
            f.write("".join(f"b{i}\n" for i in range(10)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("checkout", "-q", "-b", "feat2")
        self.commit(30)
        self.git("checkout", "-q", "-b", "side", "main")
        with open(os.path.join(self.repo, "base.go"), "w") as f:
            f.write("".join(f"other{i}\n" for i in range(40)))
        self.git("commit", "-qam", "foreign")
        foreign = self.tree()
        self.git("checkout", "-q", "feat2")
        self.ledger(foreign, self.tree())
        self.assertTrue(self.gate()["required"])

    def test_entries_without_a_known_status_are_ignored(self):
        self.ledger(*self.commit(30), status=None)
        self.assertTrue(self.gate()["required"])
        self.ledger(self.tree("main"), self.tree(), status="bogus")
        self.assertTrue(self.gate()["required"])

    def test_the_best_chain_end_is_reported_not_the_first_good_enough_one(self):
        self.commit(15)
        near = self.commit(15)[1]  # 10 lines short of the end
        far = self.commit(10)[1]
        start = self.tree("main")
        self.ledger(start, near)
        self.ledger(start, far)
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"], result["chain_end"]), (False, 0, far))

    def test_a_local_base_is_used_when_there_is_no_origin_and_master_is_found_without_a_name(self):
        self.git("branch", "-m", "main", "master")
        self.commit(30)
        code, result = run_script(self.repo, self.env, "gate")
        self.assertEqual((code, result["required"], result["base"]), (0, True, "master"))

    def test_the_remote_branch_beats_a_stale_local_one(self):
        self.commit(30)
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "main"))
        self.git("branch", "-f", "main", "HEAD")  # a local main that already holds the work
        result = self.gate()
        self.assertEqual((result["required"], result["base"]), (True, "origin/main"))

    def test_origin_head_names_the_default_base(self):
        self.git("branch", "-m", "main", "trunk")
        self.commit(30)
        self.git("update-ref", "refs/remotes/origin/trunk", self.git("rev-parse", "trunk"))
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        code, result = run_script(self.repo, self.env, "gate")
        self.assertEqual((code, result["required"], result["base"]), (0, True, "origin/trunk"))

    def test_no_base_branch_at_all_fails_open_and_says_so(self):
        self.git("branch", "-m", "main", "trunk")
        self.commit(30)
        code, result = run_script(self.repo, self.env, "gate")
        self.assertEqual((code, result["required"]), (0, False))
        self.assertIn("no base branch", result["reason"])

    def test_the_gate_writes_nothing(self):
        self.ledger(*self.commit(30))
        with open(self.ledger_file()) as f:
            ledger = f.read()
        refs, status = self.git("for-each-ref"), self.git("status", "--porcelain")
        self.gate()
        with open(self.ledger_file()) as f:
            self.assertEqual(f.read(), ledger)
        self.assertEqual((self.git("for-each-ref"), self.git("status", "--porcelain")), (refs, status))

    def test_an_unknown_base_or_a_non_repo_fails_open_with_json(self):
        self.commit(30)
        code, result = run_script(self.repo, self.env, "gate", "--base", "no-such-branch")
        self.assertEqual((code, result["required"]), (0, False))
        outside = os.path.join(self.tmp.name, "plain")
        os.makedirs(outside)
        env = dict(self.env, GIT_CEILING_DIRECTORIES=self.tmp.name)
        code, result = run_script(outside, env, "gate")
        self.assertEqual((code, result["required"]), (0, False))

    def test_property_commits_each_under_the_threshold_with_an_entry_always_pass(self):
        rng = random.Random(37)
        for _ in range(6):
            self.tearDown()
            self.setUp()
            try:
                for _ in range(rng.randint(1, 6)):
                    self.ledger(*self.commit(rng.randint(1, 19)))
                self.assertFalse(self.gate()["required"])
            finally:
                self.tearDown()

    def test_property_a_last_unreviewed_commit_of_the_threshold_or_more_is_required(self):
        rng = random.Random(38)
        for _ in range(6):
            self.tearDown()
            self.setUp()
            try:
                for _ in range(rng.randint(0, 4)):
                    self.ledger(*self.commit(rng.randint(1, 19)))
                size = rng.randint(20, 60)
                self.commit(size)
                result = self.gate()
                self.assertTrue(result["required"])
                self.assertEqual(result["code_lines"], size)
            finally:
                self.tearDown()


class Ledger(Repo):
    def setUp(self):
        super().setUp()
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        muse = os.path.join(bin_dir, "muse")
        with open(muse, "w") as f:
            f.write(FAKE_MUSE)
        os.chmod(muse, 0o755)
        self.env.update(PATH=bin_dir + os.pathsep + os.environ["PATH"], META_API_KEY="fake",
                        SECOND_OPINION_REVIEWER="muse")

    def entries(self):
        if not os.path.exists(self.ledger_file()):
            return []
        with open(self.ledger_file()) as f:
            return [json.loads(line) for line in f]

    def review(self, *args, env=None):
        return run_script(self.repo, env or self.env, "review", "diff", "--intent", "t", *args)

    def write_code(self, lines):
        with open(os.path.join(self.repo, "new.go"), "w") as f:
            f.write("".join(f"v{n}\n" for n in range(lines)))

    def check_entry(self, entry, status, code_lines):
        self.assertEqual(set(entry), {"tree", "base_tree", "base", "status", "code_lines", "run", "at"})
        self.assertEqual(entry["status"], status)
        self.assertEqual(entry["code_lines"], code_lines)
        self.assertEqual(entry["base_tree"], self.tree())
        self.assertEqual(entry["base"], self.git("rev-parse", "HEAD"))

    def test_a_skip_writes_exactly_one_well_formed_line(self):
        self.write_code(3)
        code, result = self.review("--auto")
        self.assertEqual((code, result["status"]), (4, "skipped"))
        [entry] = self.entries()
        self.check_entry(entry, "skipped", 3)
        self.assertNotEqual(entry["tree"], entry["base_tree"])

    def test_no_changes_is_a_skip_entry_too(self):
        code, _ = self.review()
        self.assertEqual(code, 4)
        [entry] = self.entries()
        self.check_entry(entry, "skipped", 0)

    def test_a_review_writes_one_reviewed_line_and_the_gate_then_passes(self):
        self.write_code(30)
        code, result = self.review("--auto")
        self.assertEqual((code, result["status"]), (0, "ok"))
        [entry] = self.entries()
        self.check_entry(entry, "reviewed", 30)
        self.assertEqual(entry["run"], result["run"])
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        self.assertFalse(self.gate()["required"])

    def test_a_reviewer_error_writes_one_unavailable_line(self):
        failed = os.path.join(self.tmp.name, "failed.jsonl")
        with open(failed, "w") as f:
            f.write(json.dumps({"payload_type": "run.terminal.failed",
                                "payload": {"terminal": "failed", "reason": "boom"}}) + "\n")
        self.env["FAKE_MUSE_ANSWER"] = failed
        self.write_code(30)
        code, result = self.review()
        self.assertEqual((code, result["status"]), (3, "unavailable"))
        [entry] = self.entries()
        self.check_entry(entry, "unavailable", 30)
        self.assertEqual(entry["run"], result["run"])

    def test_an_early_unavailable_writes_one_line_and_outside_a_repo_none(self):
        self.write_code(30)
        env = {k: v for k, v in self.env.items() if k != "META_API_KEY"}
        code, result = self.review(env=env)  # HOME is empty: no Muse credentials
        self.assertEqual((code, result["status"]), (3, "unavailable"))
        [entry] = self.entries()
        self.check_entry(entry, "unavailable", 30)
        outside = os.path.join(self.tmp.name, "plain")
        os.makedirs(outside)
        code, result = run_script(outside, dict(env, GIT_CEILING_DIRECTORIES=self.tmp.name), "review", "diff")
        self.assertEqual((code, result["status"]), (3, "unavailable"))
        self.assertEqual(len(self.entries()), 1)

    def test_per_commit_reviews_chain_through_untracked_scratch_files(self):
        with open(os.path.join(self.repo, "notes.txt"), "w") as f:
            f.write("scratch\n")  # untracked: every snapshot holds it, no commit does
        for n in range(3):
            name = f"file{n}.go"
            with open(os.path.join(self.repo, name), "w") as f:
                f.write("".join(f"v{i}\n" for i in range(15)))
            code, _ = self.review("--auto")
            self.assertEqual(code, 4)
            self.git("add", name)
            self.git("commit", "-q", "-m", name)
        self.assertEqual(len(self.entries()), 3)
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (False, 0), result)

    def test_per_commit_reviews_chain_through_an_untracked_valid_scratch_file(self):
        with open(os.path.join(self.repo, "scratch.go"), "w") as f:
            f.write("".join(f"s{i}\n" for i in range(30)))  # untracked, valid code, in every snapshot
        for n in range(3):
            name = f"file{n}.go"
            with open(os.path.join(self.repo, name), "w") as f:
                f.write("".join(f"v{i}\n" for i in range(15)))
            code, _ = self.review("--auto")
            self.assertEqual(code, 0)  # 45 snapshot lines: a real (fake-Muse) Review, not an auto-skip
            self.git("add", name)
            self.git("commit", "-q", "-m", name)
        result = self.gate()
        self.assertEqual((result["required"], result["code_lines"]), (False, 0), result)

    def first_review_then_fix(self, fix_lines, finding="the parser drops the last line"):
        """A Review with one Finding over 30 lines, committed, then `fix_lines` more lines in another file."""
        answer = os.path.join(self.tmp.name, "answer.jsonl")
        with open(answer, "w") as f:
            f.write(json.dumps({"payload_type": "run.terminal.completed", "payload": {"terminal": "completed", "text":
                    json.dumps({"findings": [{"file": "new.go", "line": 3, "section": None, "severity": "bug",
                                              "claim": finding, "evidence": "e", "failure_scenario": "f"}]})}}) + "\n")
        self.write_code(30)
        code, first = self.review("--auto", env=dict(self.env, FAKE_MUSE_ANSWER=answer))
        self.assertEqual(code, 0, first)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        with open(os.path.join(self.repo, "fix.go"), "w") as f:
            f.write("".join(f"fix{n}\n" for n in range(fix_lines)))
        return first

    def test_a_follow_up_reviews_only_the_fix_and_is_told_the_earlier_findings(self):
        first = self.first_review_then_fix(25)
        code, result = self.review("--auto", "--followup", first["run"])
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        self.assertEqual(result["files"], ["fix.go"])
        self.assertEqual(result["code_lines"], 25)
        self.assertEqual(result["followup_of"], first["run"])
        self.assertEqual(result["base"], first["snapshot"])
        with open(os.path.join(result["run"], "turn1.prompt.md")) as f:
            prompt = f.read()
        self.assertIn("follow-up Review", prompt)
        self.assertIn("the parser drops the last line", prompt)
        self.assertIn("+fix0", prompt)
        self.assertNotIn("+v0", prompt)  # the reviewed code is not shown again as part of the Diff
        entries = self.entries()
        self.assertEqual(entries[-1]["base_tree"], entries[0]["tree"])  # it chains onto the earlier Review

    def test_the_gate_names_the_run_to_follow_up_and_passes_after_the_follow_up(self):
        first = self.first_review_then_fix(25)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fix")
        verdict = self.gate()
        self.assertTrue(verdict["required"], verdict)
        self.assertEqual(verdict["followup"], first["run"])
        code, result = self.review("--auto", "--followup", verdict["followup"])
        self.assertEqual(code, 0, result)
        verdict = self.gate()
        self.assertFalse(verdict["required"], verdict)
        self.assertNotIn("followup", verdict)

    def test_a_small_fix_skips_its_follow_up_and_still_chains(self):
        first = self.first_review_then_fix(5)
        code, result = self.review("--auto", "--followup", first["run"])
        self.assertEqual((code, result["status"]), (4, "skipped"), result)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fix")
        self.assertFalse(self.gate()["required"])

    def test_reviewing_the_same_work_again_under_auto_becomes_a_follow_up_unless_fresh(self):
        self.write_code(30)
        code, first = self.review("--auto")
        self.assertEqual(code, 0, first)
        with open(os.path.join(self.repo, "fix.go"), "w") as f:  # more uncommitted work on the same base
            f.write("".join(f"fix{n}\n" for n in range(25)))
        code, again = self.review("--auto")
        self.assertEqual(code, 0, again)
        self.assertEqual((again["followup_of"], again["files"], again["code_lines"]), (first["run"], ["fix.go"], 25))
        with open(os.path.join(self.repo, "fix.go"), "a") as f:
            f.write("".join(f"more{n}\n" for n in range(25)))
        code, third = self.review("--auto")  # follows the newest Review on the chain, not the first
        self.assertEqual((code, third["followup_of"], third["code_lines"]), (0, again["run"], 25), third)
        code, fresh = self.review("--auto", "--fresh")
        self.assertEqual(code, 0, fresh)
        self.assertNotIn("followup_of", fresh)
        self.assertEqual(fresh["code_lines"], 80)
        code, plain = self.review()  # asked for by name, not --auto: the whole Diff
        self.assertNotIn("followup_of", plain)

    def test_a_pr_time_review_after_per_commit_reviews_only_sees_what_they_missed(self):
        self.write_code(30)
        self.assertEqual(self.review("--auto")[0], 0)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        code, result = self.review("--auto", "--base", "main")
        self.assertEqual((code, result["status"]), (4, "skipped"), result)

    def test_a_pr_time_review_follows_the_newest_per_commit_review_past_untracked_scratch(self):
        with open(os.path.join(self.repo, "scratch.go"), "w") as f:  # untracked, never committed
            f.write("".join(f"s{n}\n" for n in range(40)))
        for name in ("a.go", "b.go"):
            with open(os.path.join(self.repo, name), "w") as f:
                f.write("".join(f"{name}{n}\n" for n in range(30)))
            self.git("add", name)
            code, last = self.review("--auto")
            self.assertEqual(code, 0, last)
            self.git("commit", "-q", "-m", name)
        code, result = self.review("--auto", "--base", "main")
        self.assertEqual(code, 4, result)  # nothing since the last per-commit Review: not a.go or b.go again
        self.assertEqual(result.get("followup_of"), last["run"], result)

    def test_the_gate_names_the_reviewed_run_behind_a_skipped_small_fix(self):
        first = self.first_review_then_fix(5)
        self.assertEqual(self.review("--auto", "--followup", first["run"])[0], 4)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "small fix")
        with open(os.path.join(self.repo, "fix2.go"), "w") as f:
            f.write("".join(f"g{n}\n" for n in range(25)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "big fix")
        verdict = self.gate()
        self.assertTrue(verdict["required"], verdict)
        self.assertEqual(verdict["followup"], first["run"])

    def test_a_committed_fix_reviewed_against_its_parent_is_a_follow_up(self):
        first = self.first_review_then_fix(25)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fix")
        code, result = self.review("--auto", "--base", "HEAD~1")
        self.assertEqual(code, 0, result)
        self.assertEqual((result.get("followup_of"), result["files"]), (first["run"], ["fix.go"]), result)
        self.assertIn("the parser drops the last line", self.prompt_of(result))

    def test_an_uncommitted_fix_on_top_of_committed_reviewed_work_is_a_follow_up(self):
        first = self.first_review_then_fix(25)  # the reviewed work is committed, the fix is not
        code, result = self.review("--auto")
        self.assertEqual(code, 0, result)
        self.assertEqual((result.get("followup_of"), result["code_lines"]), (first["run"], 25), result)

    def test_a_committed_fix_follows_the_reviewed_run_behind_a_skipped_small_fix_like_the_gate(self):
        first = self.first_review_then_fix(5)
        self.assertEqual(self.review("--auto")[0], 4)  # the small fix: skipped, still a Ledger link
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "small fix")
        with open(os.path.join(self.repo, "fix2.go"), "w") as f:
            f.write("".join(f"g{n}\n" for n in range(25)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "big fix")
        self.assertEqual(self.gate()["followup"], first["run"])
        code, result = self.review("--auto", "--base", "HEAD~1")
        self.assertEqual(code, 0, result)
        self.assertEqual(result.get("followup_of"), first["run"], result)
        self.assertEqual((result["files"], result["code_lines"]), (["fix2.go"], 25), result)  # not the small fix
        self.assertFalse(self.gate()["required"])

    def test_two_small_commits_after_a_review_stay_skipped(self):
        self.first_review_then_fix(0)
        os.remove(os.path.join(self.repo, "fix.go"))
        for name in ("a.go", "b.go"):
            with open(os.path.join(self.repo, name), "w") as f:
                f.write("".join(f"{name}{n}\n" for n in range(15)))
            code, result = self.review("--auto")
            self.assertEqual((code, result["code_lines"]), (4, 15), result)  # each commit's own 15, never 30
            self.git("add", "-A")
            self.git("commit", "-q", "-m", name)
        self.assertFalse(self.gate()["required"])

    def test_a_committed_fix_follows_back_past_an_unavailable_link(self):
        first = self.first_review_then_fix(0)
        os.remove(os.path.join(self.repo, "fix.go"))
        self.git("commit", "-q", "--allow-empty", "-m", "between")
        self.ledger(self.tree("HEAD~1"), self.tree(), "unavailable")  # same tree: a link with no Review
        with open(os.path.join(self.repo, "fix2.go"), "w") as f:
            f.write("".join(f"g{n}\n" for n in range(25)))
        code, result = self.review("--auto")
        self.assertEqual((code, result.get("followup_of"), result["code_lines"]), (0, first["run"], 25), result)

    def test_a_branch_merged_into_local_main_but_not_pushed_is_not_followed_back(self):
        self.first_review_then_fix(0)
        os.remove(os.path.join(self.repo, "fix.go"))
        self.git("update-ref", "refs/remotes/origin/main", "main")  # origin/main stops at the old main
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat")  # local main is ahead of origin/main
        self.git("checkout", "-q", "-b", "feat2")
        with open(os.path.join(self.repo, "other.go"), "w") as f:
            f.write("".join(f"o{n}\n" for n in range(25)))
        code, result = self.review("--auto")
        self.assertEqual(code, 0, result)
        self.assertNotIn("followup_of", result)

    def test_new_work_on_a_branch_cut_from_the_default_branch_is_not_a_follow_up_of_its_last_review(self):
        self.first_review_then_fix(0)  # reviewed with a Finding, committed, then merged as is
        os.remove(os.path.join(self.repo, "fix.go"))
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat")
        self.git("checkout", "-q", "-b", "feat2")  # main's tree is the reviewed snapshot's tree
        with open(os.path.join(self.repo, "other.go"), "w") as f:
            f.write("".join(f"o{n}\n" for n in range(25)))
        code, result = self.review("--auto")
        self.assertEqual(code, 0, result)
        self.assertNotIn("followup_of", result)
        self.assertNotIn("follow-up Review", self.prompt_of(result))

    def test_the_walk_back_stops_where_the_branch_left_the_default_branch(self):
        self.first_review_then_fix(0)  # reviewed with a Finding, committed, then merged as is
        os.remove(os.path.join(self.repo, "fix.go"))
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feat")
        self.git("checkout", "-q", "-b", "feat2")
        with open(os.path.join(self.repo, "small.go"), "w") as f:
            f.write("".join(f"s{n}\n" for n in range(5)))
        self.assertEqual(self.review("--auto")[0], 4)  # skipped: a link back to main's (the old Review's) tree
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "small")
        with open(os.path.join(self.repo, "other.go"), "w") as f:
            f.write("".join(f"o{n}\n" for n in range(25)))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "other")
        code, result = self.review("--auto", "--base", "HEAD~1")
        self.assertEqual(code, 0, result)
        self.assertNotIn("followup_of", result)

    def test_a_newer_review_chained_from_the_base_wins_over_one_ending_at_it(self):
        first = self.first_review_then_fix(25)
        code, second = self.review("--auto")  # ends at the base: a Follow-up of the committed Review
        self.assertEqual((code, second.get("followup_of")), (0, first["run"]), second)
        with open(os.path.join(self.repo, "fix.go"), "a") as f:
            f.write("".join(f"more{n}\n" for n in range(25)))
        code, third = self.review("--auto")
        self.assertEqual((code, third.get("followup_of"), third["code_lines"]), (0, second["run"], 25), third)

    def prompt_of(self, result):
        with open(os.path.join(result["run"], "turn1.prompt.md")) as f:
            return f.read()

    def test_a_gate_with_nothing_reviewed_names_no_follow_up(self):
        self.write_code(30)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        verdict = self.gate()
        self.assertTrue(verdict["required"])
        self.assertNotIn("followup", verdict)

    def test_a_follow_up_that_cannot_be_one_is_a_usage_error_with_no_entry(self):
        first = self.first_review_then_fix(25)
        before = len(self.entries())
        with open(os.path.join(self.repo, "PLAN.md"), "w") as f:
            f.write("# Plan\n")
        _, plan = run_script(self.repo, self.env, "review", "plan", "PLAN.md")
        for args in (("--followup", first["run"], "--base", "main"),
                     ("--followup", os.path.join(self.tmp.name, "nowhere")),
                     ("--followup", plan["run"])):
            code, result = self.review(*args)
            self.assertEqual((code, result["status"]), (2, "error"), (args, result))
            self.assertIn("--followup", result["reason"])
        self.assertEqual(len(self.entries()), before)

    def test_a_plan_review_writes_no_entry(self):
        with open(os.path.join(self.repo, "PLAN.md"), "w") as f:
            f.write("# Plan\n")
        code, _ = run_script(self.repo, self.env, "review", "plan", "PLAN.md")
        self.assertEqual(code, 0)
        self.assertEqual(self.entries(), [])

    def test_a_ledger_write_failure_changes_neither_exit_code_nor_output(self):
        self.write_code(3)
        os.makedirs(self.ledger_file())  # the ledger path is a directory: every append fails
        code, result = self.review("--auto")
        self.assertEqual((code, result["status"]), (4, "skipped"))



# Fakes for the Pick tests. Each logs {argv, cwd} per call to $FAKE_<NAME>_LOG, and $FAKE_<NAME>_MODE makes it
# fail ("fail"), hang ("hang") or, for agy, wait on a login the way a signed-out agy does ("login").
FAKE_AGY_PY = r"""#!/usr/bin/env python3
import json, os, sys, time
if os.environ.get("FAKE_AGY_LOG"):
    with open(os.environ["FAKE_AGY_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid()}) + "\n")
mode = os.environ.get("FAKE_AGY_MODE", "ok")
if sys.argv[1:2] == ["--version"]:
    print("agy 0.0.0-fake"); sys.exit(1 if mode == "badversion" else 0)
if os.environ.get("FAKE_AGY_RAW"):  # a whole result record, as is
    print(open(os.environ["FAKE_AGY_RAW"]).read()); sys.exit(int(os.environ.get("FAKE_AGY_EXIT", "0")))
if mode == "login":
    print("Authentication required. Please visit the URL to log in:", flush=True); time.sleep(60)
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print(json.dumps({"status": "ERROR", "response": "boom"})); sys.exit(1)
schema = json.load(open(sys.argv[sys.argv.index("--json-schema") + 1]))
if "responses" in schema["properties"]:
    answer = {"responses": [{"finding_id": 1, "stance": "defend", "argument": "agy defends"}]}
else:
    answer = json.load(open(os.environ["FAKE_ANSWER"])) if os.environ.get("FAKE_ANSWER") else {"findings": []}
record = {"conversation_id": "conv-123", "status": "SUCCESS", "response": json.dumps(answer),
          "structured_output": answer}
if os.environ.get("FAKE_AGY_NO_STRUCTURED"):
    del record["structured_output"]
print(json.dumps(record), flush=True)
time.sleep(float(os.environ.get("FAKE_AGY_DELAY", "0")))
"""
FAKE_MUSE_PY = r"""#!/usr/bin/env python3
import json, os, sys, time
if os.environ.get("FAKE_MUSE_LOG"):
    with open(os.environ["FAKE_MUSE_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
if sys.argv[1:2] == ["--version"]:
    print("muse 0.0.0-fake"); sys.exit(0)
mode = os.environ.get("FAKE_MUSE_MODE", "ok")
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print(json.dumps({"payload_type": "run.terminal.failed", "payload": {"terminal": "failed", "reason": "boom"}}))
    sys.exit(1)
schema = json.load(open(sys.argv[sys.argv.index("--output-schema") + 1]))
if "responses" in schema["properties"]:
    answer = {"responses": [{"finding_id": 1, "stance": "concede", "argument": "muse concedes"}]}
else:
    answer = json.load(open(os.environ["FAKE_ANSWER"])) if os.environ.get("FAKE_ANSWER") else {"findings": []}
print(json.dumps({"payload_type": "run.terminal.completed",
                  "payload": {"terminal": "completed", "text": json.dumps(answer)}}))
"""
FAKE_OCTO_PY = r"""#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
if os.environ.get("FAKE_OCTO_LOG"):
    config = os.path.join(os.environ.get("HOME", ""), ".config", "octofriend", "octofriend.json5")
    with open(os.environ["FAKE_OCTO_LOG"], "a") as f:
        f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "home": os.environ.get("HOME"),
                            "config": json.load(open(config)) if os.path.exists(config) else None}) + "\n")
if argv[:1] == ["version"]:
    print("0.0.53"); sys.exit(0)
mode = os.environ.get("FAKE_OCTO_MODE", "ok")
print("Let me think about this diff...", file=sys.stderr)  # the reasoning stream goes to stderr
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print("Error: 429 Too Many Requests", file=sys.stderr)
    print("cURL: curl -X POST 'https://api.synthetic.new/v1/chat/completions' -d SECRET-PROMPT-BODY", file=sys.stderr)
    sys.exit(1)
if os.environ.get("FAKE_OCTO_RAW"):
    print(open(os.environ["FAKE_OCTO_RAW"]).read()); sys.exit(0)
system = argv[argv.index("--system") + 1]
if '"responses"' in system:
    answer = {"responses": [{"finding_id": 1, "stance": "concede", "argument": "octo concedes"}]}
else:
    answer = json.load(open(os.environ["FAKE_ANSWER"])) if os.environ.get("FAKE_ANSWER") else {"findings": []}
print(json.dumps(answer))
"""
FAKE_CLAUDE_PY = r"""#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if argv[:1] == ["--version"]:
    print("2.1.333 (Claude Code)"); sys.exit(1 if mode == "badversion" else 0)
if argv[:2] == ["auth", "status"]:
    if mode == "auth_nonjson":
        print("unknown subcommand: auth"); sys.exit(1)
    logged_in = mode != "loggedout"
    print(json.dumps({"loggedIn": logged_in, "authMethod": "claude.ai" if logged_in else "none"}))
    sys.exit(0 if logged_in else 1)
stdin_text = sys.stdin.read()
if os.environ.get("FAKE_CLAUDE_LOG"):
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
        f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "stdin": stdin_text,
                            "harness_env": {k: os.environ[k] for k in
                                            ("CLAUDECODE", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID",
                                             "MUSE_SESSION_ID") if k in os.environ}}) + "\n")
if os.environ.get("FAKE_CLAUDE_RAW"):
    print(open(os.environ["FAKE_CLAUDE_RAW"]).read()); sys.exit(int(os.environ.get("FAKE_CLAUDE_EXIT", "0")))
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "result": "claude boom"}))
    sys.exit(1)
schema = json.loads(argv[argv.index("--json-schema") + 1])
if "responses" in schema["properties"]:
    answer = {"responses": [{"finding_id": 1, "stance": "defend", "argument": "claude defends"}]}
else:
    answer = json.load(open(os.environ["FAKE_ANSWER"])) if os.environ.get("FAKE_ANSWER") else {"findings": []}
sid = (argv[argv.index("--resume") + 1] if "--resume" in argv else
       argv[argv.index("--session-id") + 1] if "--session-id" in argv else "claude-sid-123")
record = {"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
          "result": json.dumps(answer), "structured_output": answer}
if os.environ.get("FAKE_CLAUDE_NO_STRUCTURED"):
    del record["structured_output"]
print(json.dumps(record), flush=True)
"""


class Pick(unittest.TestCase):
    """Which Reviewer reviews: a random pick (excluding the Author) with a Fallback, or a forced one without."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "repo")
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        for name, body in (("agy", FAKE_AGY_PY), ("muse", FAKE_MUSE_PY), ("octofriend", FAKE_OCTO_PY),
                           ("claude", FAKE_CLAUDE_PY)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        # PATH holds only the fakes and the system tools; strip harness env vars so tests do not inherit the caller
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("SECOND_OPINION_", "FAKE_", "ANTIGRAVITY_", "MUSE_"))
                    and k not in ("CLAUDECODE", "ANTHROPIC_API_KEY")}
        self.env.update(PATH=os.pathsep.join([self.bin, os.path.dirname(sys.executable), "/usr/bin", "/bin"]),
                        HOME=self.tmp.name, META_API_KEY="fake", SYNTHETIC_API_KEY="fake",
                        GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_SYSTEM=os.devnull, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                        FAKE_AGY_LOG=os.path.join(self.tmp.name, "agy.log"),
                        FAKE_MUSE_LOG=os.path.join(self.tmp.name, "muse.log"),
                        FAKE_OCTO_LOG=os.path.join(self.tmp.name, "octo.log"),
                        FAKE_CLAUDE_LOG=os.path.join(self.tmp.name, "claude.log"))
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=self.repo, env=self.env, check=True)
        with open(os.path.join(self.repo, "main.go"), "w") as f:
            f.write("package main\n")

    def tearDown(self):
        self.tmp.cleanup()

    def calls(self, name):
        path = self.env[f"FAKE_{name.upper()}_LOG"]
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def run_cmd(self, *args, **env):
        return run_script(self.repo, dict(self.env, **env), *args)

    def review(self, *args, **env):
        return self.run_cmd("review", "diff", "--intent", "t", *args, **env)

    def answer_with_one_bug(self):
        path = os.path.join(self.tmp.name, "answer.json")
        with open(path, "w") as f:
            json.dump({"findings": [{"file": "main.go", "line": 1, "section": None, "severity": "bug",
                                     "claim": "c", "evidence": "e", "failure_scenario": "f"}]}, f)
        self.env["FAKE_ANSWER"] = path

    def run_json(self, result):
        with open(os.path.join(result["run"], "run.json")) as f:
            return json.load(f)

    def flag(self, argv, name):
        return argv[argv.index(name) + 1]

    def test_a_forced_agy_review_runs_sandboxed_on_gemini_in_the_snapshot(self):
        self.answer_with_one_bug()
        code, result = self.review("--reviewer", "agy")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "agy"), result)
        self.assertEqual([f["claim"] for f in result["findings"]], ["c"])
        self.assertEqual(self.calls("muse"), [])
        [call] = self.calls("agy")
        self.assertIn("--sandbox", call["argv"])
        model = self.flag(call["argv"], "--model")
        self.assertTrue(model.startswith("gemini-"), model)
        self.assertNotIn("claude", model)
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.repo))
        self.assertTrue(os.path.realpath(call["cwd"]).startswith(os.path.realpath(result["run"])))
        prompt = next(x for x in call["argv"] if x.startswith("--print="))
        self.assertIn("git commands fail", prompt)
        self.assertIn("plain, neutral technical English", prompt)
        self.assertEqual(self.run_json(result)["conversation_id"], "conv-123")
        self.assertFalse(os.path.exists(call["cwd"]), "the snapshot worktree is removed after the turn")

    def test_the_env_var_forces_a_reviewer_and_the_flag_beats_it(self):
        code, result = self.review(SECOND_OPINION_REVIEWER="agy")
        self.assertEqual((code, result["reviewer"]), (0, "agy"), result)
        code, result = self.review("--reviewer", "muse", SECOND_OPINION_REVIEWER="agy")
        self.assertEqual((code, result["reviewer"]), (0, "muse"), result)
        self.assertEqual(len(self.calls("agy")), 1)

    def test_a_follow_up_goes_back_to_the_earlier_reviewer_unless_one_is_forced(self):
        self.answer_with_one_bug()
        _, first = self.review("--reviewer", "agy")
        with open(os.path.join(self.repo, "fix.go"), "w") as f:
            f.write("package main\n")
        code, result = self.review("--followup", first["run"], SECOND_OPINION_REVIEWER="muse")
        self.assertEqual((code, result["reviewer"]), (0, "agy"), result)
        code, result = self.review("--followup", first["run"], "--reviewer", "octo")
        self.assertEqual((code, result["reviewer"]), (0, "octo"), result)

    def test_a_follow_up_whose_earlier_reviewer_is_down_falls_back(self):
        self.answer_with_one_bug()
        _, first = self.review("--reviewer", "agy")
        with open(os.path.join(self.repo, "fix.go"), "w") as f:
            f.write("package main\n")
        os.remove(os.path.join(self.bin, "agy"))
        code, result = self.review("--followup", first["run"])
        self.assertEqual(code, 0, result)
        self.assertIn(result["reviewer"], ("muse", "octo", "claude"))
        self.assertEqual(result["fallback"][0]["reviewer"], "agy")

    def test_an_unknown_reviewer_name_is_a_usage_error(self):
        code, result = self.review(SECOND_OPINION_REVIEWER="gpt")
        self.assertEqual((code, result["status"]), (2, "error"), result)
        self.assertEqual(self.calls("agy") + self.calls("muse"), [])

    def test_a_forced_reviewer_that_is_down_has_no_fallback(self):
        os.remove(os.path.join(self.bin, "agy"))
        code, result = self.review("--reviewer", "agy")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("agy", result["reason"])
        code, result = self.review("--reviewer", "agy", FAKE_AGY_MODE="fail")  # binary gone either way
        self.assertEqual(code, 3)
        self.assertEqual(self.calls("muse"), [])

    def test_a_forced_reviewer_that_fails_at_run_time_has_no_fallback(self):
        code, result = self.review("--reviewer", "agy", FAKE_AGY_MODE="fail")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertEqual(self.calls("muse"), [])

    def until_broken_goes_first(self, broken, tries=60, args=(), **env):
        """Random Reviews until one tried the broken Reviewer first; every one must still succeed with another."""
        for _ in range(tries):  # first 1 time in 4, so never in 60 shuffles is about 1 in 30 million
            code, result = self.review(*args, **env)
            self.assertEqual((code, result["status"]), (0, "ok"), (env, result))
            self.assertNotEqual(result["reviewer"], broken, result)
            if "fallback" in result:
                self.assertEqual([f["reviewer"] for f in result["fallback"]], [broken])
                return result
        self.fail(f"{broken} never went first")

    def only(self, *names):
        """A PATH holding just these fakes (a binary name each), plus the system tools."""
        path = os.path.join(self.tmp.name, "only-" + "-".join(names))
        os.makedirs(path, exist_ok=True)
        for name in names:
            shutil.copy(os.path.join(self.bin, name), path)
        return self.env["PATH"].replace(self.bin, path)

    def test_property_a_random_pick_always_reaches_the_reviewer_that_works(self):
        result = self.until_broken_goes_first("agy", PATH=self.only("muse", "octofriend", "claude"))
        self.assertIn("not on PATH", result["fallback"][0]["error"])
        self.until_broken_goes_first("agy", FAKE_AGY_MODE="fail")
        result = self.until_broken_goes_first("agy", FAKE_AGY_MODE="login")
        self.assertIn("not signed in", result["fallback"][0]["error"])
        self.assertLess(result["seconds"], 30, "a login wait is cut short, not timed out")

    def test_property_a_broken_muse_falls_back_to_agy(self):
        self.until_broken_goes_first("muse", FAKE_MUSE_MODE="fail")
        result = self.until_broken_goes_first("muse", META_API_KEY="")  # HOME is empty: no Muse credentials
        self.assertIn("Muse credentials", result["fallback"][0]["error"])

    def test_property_a_broken_octo_falls_back(self):
        result = self.until_broken_goes_first("octo", FAKE_OCTO_MODE="fail")
        self.assertIn("429", result["fallback"][0]["error"])
        result = self.until_broken_goes_first("octo", SYNTHETIC_API_KEY="")
        self.assertIn("SYNTHETIC_API_KEY", result["fallback"][0]["error"])

    def test_a_reviewer_skipped_after_the_one_that_reviewed_is_no_fallback(self):
        muse_only = self.only("muse")
        for _ in range(40):
            code, result = self.review(PATH=muse_only)
            self.assertEqual(code, 0, result)
            if "fallback" not in result:
                return  # muse went first and reviewed: agy being absent is nobody's Fallback
        self.fail("muse never went first")

    def test_an_answer_that_quotes_the_login_banner_is_still_an_answer(self):
        path = os.path.join(self.tmp.name, "answer.json")
        with open(path, "w") as f:
            json.dump({"findings": [{"file": "main.go", "line": 1, "section": None, "severity": "bug",
                                     "claim": "Authentication required. Please visit the URL to log in:",
                                     "evidence": "e", "failure_scenario": "f"}]}, f)
        # agy lingers after printing its answer, so the login watcher reads the whole answer while agy still runs
        code, result = self.review("--reviewer", "agy", FAKE_ANSWER=path, FAKE_AGY_DELAY="2")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "agy"), result)
        self.assertEqual(len(result["findings"]), 1)

    def test_random_picks_use_every_reviewer(self):
        seen = {self.review()[1]["reviewer"] for _ in range(80)}  # one never picked: about 1 in 2 billion
        self.assertEqual(seen, {"muse", "agy", "octo", "claude"})

    def test_a_hung_first_pick_leaves_the_fallback_the_rest_of_the_budget(self):
        result = self.until_broken_goes_first("agy", args=("--timeout", "12"), FAKE_AGY_MODE="hang")
        self.assertLessEqual(result["seconds"], 10)  # the hang got half of 12s, the next one the rest
        self.assertIn("timeout", result["fallback"][0]["error"])

    def test_an_answer_that_is_not_a_json_object_is_no_answer(self):
        path = os.path.join(self.tmp.name, "list.json")
        with open(path, "w") as f:
            json.dump([], f)
        code, result = self.review("--reviewer", "agy", FAKE_ANSWER=path)
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("not a JSON object", result["reason"])
        self.assertTrue(os.path.exists(os.path.join(result["run"], "run.json")))

    def test_a_nul_byte_in_a_plan_reaches_agy_without_it(self):
        with open(os.path.join(self.repo, "PLAN.md"), "w") as f:
            f.write("# Plan\nstep one\0step two\n")
        code, result = self.run_cmd("review", "plan", "PLAN.md", "--reviewer", "agy")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        [call] = self.calls("agy")
        self.assertIn("step onestep two", next(x for x in call["argv"] if x.startswith("--print=")))

    def test_agys_file_tools_are_denied_and_its_shell_sandboxed(self):
        self.review("--reviewer", "agy")
        [call] = self.calls("agy")
        self.assertIn("--sandbox", call["argv"])
        deny = json.loads(self.flag(call["argv"], "--settings"))["permissions"]["deny"]
        for rule in ("write_file(*)", "unsandboxed(*)"):
            self.assertIn(rule, deny)
        self.assertNotIn("--dangerously-skip-permissions", call["argv"])

    def test_an_answer_only_in_the_response_text_is_parsed(self):
        self.answer_with_one_bug()
        code, result = self.review("--reviewer", "agy", FAKE_AGY_NO_STRUCTURED="1")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        self.assertEqual([f["claim"] for f in result["findings"]], ["c"])

    def test_a_malformed_answer_falls_back_and_leaves_no_trace_in_run_json(self):
        raw = os.path.join(self.tmp.name, "raw.json")
        with open(raw, "w") as f:
            json.dump({"conversation_id": "conv-stale", "status": "SUCCESS", "response": "x",
                       "structured_output": {"findings": None}}, f)
        result = self.until_broken_goes_first("agy", FAKE_AGY_RAW=raw, FAKE_AGY_EXIT="1")
        self.assertIn("not a list of objects", result["fallback"][0]["error"])
        self.assertNotIn("warnings", result)
        meta = self.run_json(result)
        self.assertNotIn("conversation_id", meta)
        self.assertNotIn("warnings", meta)

    def test_a_lone_reviewer_gets_the_whole_budget(self):
        os.remove(os.path.join(self.bin, "muse"))
        os.remove(os.path.join(self.bin, "octofriend"))
        os.remove(os.path.join(self.bin, "claude"))
        code, result = self.review("--timeout", "12", FAKE_AGY_MODE="hang")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        seconds = int(re.search(r"timeout after (\d+)s", result["reason"]).group(1))
        self.assertGreaterEqual(seconds, 10, result["reason"])  # not half of 12

    def test_check_rejects_a_reviewer_whose_version_fails(self):
        os.remove(os.path.join(self.bin, "muse"))
        os.remove(os.path.join(self.bin, "octofriend"))
        os.remove(os.path.join(self.bin, "claude"))
        code, result = self.run_cmd("check", FAKE_AGY_MODE="badversion")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)

    def test_a_rebuttal_never_falls_back(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "agy")
        os.remove(os.path.join(self.bin, "agy"))
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file())
        self.assertEqual((code, reply["status"], reply["reviewer"]), (3, "unavailable", "agy"), reply)
        self.assertEqual(self.calls("muse"), [])

    def test_an_agy_run_without_a_conversation_cannot_be_rebutted(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "agy")
        meta = self.run_json(result)
        del meta["conversation_id"]
        with open(os.path.join(result["run"], "run.json"), "w") as f:
            json.dump(meta, f)
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file())
        self.assertEqual((code, reply["status"]), (3, "unavailable"), reply)
        self.assertIn("no conversation", reply["reason"])

    def test_agy_runs_neon_medium_whatever_the_effort_and_the_default_budget_is_twenty_minutes(self):
        for effort in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            code, result = self.review("--reviewer", "agy", "--effort", effort)
            self.assertEqual(code, 0, result)
            self.assertEqual(self.flag(self.calls("agy")[-1]["argv"], "--model"), "gemini-4-neon-medium")
        self.assertEqual(self.run_json(result)["timeout"], 1200)

    def test_muse_runs_ember_with_the_requested_effort(self):
        for effort in ("low", "high", "max"):
            code, result = self.review("--reviewer", "muse", "--effort", effort)
            self.assertEqual(code, 0, result)
            argv = self.calls("muse")[-1]["argv"]
            self.assertEqual(self.flag(argv, "--model"), "muse-ember-1.1")
            self.assertEqual(self.flag(argv, "--reasoning-effort"), effort)

    def test_agys_failure_text_reaches_the_reason(self):
        code, result = self.review("--reviewer", "agy", FAKE_AGY_MODE="fail")
        self.assertEqual(code, 3, result)
        self.assertIn("ERROR", result["reason"])
        self.assertIn("boom", result["reason"])

    def test_an_answer_after_noise_and_a_nonzero_exit_counts_with_a_warning(self):
        raw = os.path.join(self.tmp.name, "raw.txt")
        with open(raw, "w") as f:
            f.write("starting up...\n" + json.dumps({"conversation_id": "conv-9", "status": "SUCCESS",
                                                     "structured_output": {"findings": []}}))
        code, result = self.review("--reviewer", "agy", FAKE_AGY_RAW=raw, FAKE_AGY_EXIT="1")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(self.run_json(result)["conversation_id"], "conv-9")

    def test_muse_output_that_is_not_utf8_falls_back(self):
        fake = os.path.join(self.tmp.name, "bad-muse")
        os.makedirs(fake)
        with open(os.path.join(fake, "muse"), "w") as f:
            f.write("#!/bin/sh\nprintf '\\377\\376 not utf-8\\n{\"payload_type\": null}\\n'\n")
        os.chmod(os.path.join(fake, "muse"), 0o755)
        shutil.copy(os.path.join(self.bin, "agy"), fake)
        shutil.copy(os.path.join(self.bin, "octofriend"), fake)
        shutil.copy(os.path.join(self.bin, "claude"), fake)
        result = self.until_broken_goes_first("muse", PATH=self.env["PATH"].replace(self.bin, fake))
        self.assertIn("no final answer", result["fallback"][0]["error"])

    def test_a_small_budget_still_tries_the_first_pick(self):
        result = self.until_broken_goes_first("agy", args=("--timeout", "8"), FAKE_AGY_MODE="hang")
        self.assertIn("timeout after", result["fallback"][0]["error"])  # it ran, and was not skipped as spent
        self.assertEqual(len(self.calls("agy")), 1)

    def test_a_stopped_review_leaves_no_worktree_or_reviewer_behind(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with open(self.env["FAKE_AGY_LOG"], "w"):
                pass
            proc = subprocess.Popen([sys.executable, SCRIPT, "review", "diff", "--intent", "t", "--reviewer", "agy"],
                                    cwd=self.repo, env=dict(self.env, FAKE_AGY_MODE="hang"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            give_up = time.time() + 20
            while not self.calls("agy") and time.time() < give_up:
                time.sleep(0.1)
            [call] = self.calls("agy")  # agy is mid-turn in its worktree
            proc.send_signal(sig)
            stdout, _ = proc.communicate(timeout=20)
            result = json.loads(stdout)
            self.assertEqual((proc.returncode, result["status"]), (3, "unavailable"), result)
            self.assertIn(f"stopped by {sig.name}", result["reason"])
            self.assertFalse(os.path.exists(call["cwd"]))
            listed = subprocess.run(["git", "worktree", "list"], cwd=self.repo, env=self.env, capture_output=True,
                                    text=True, check=True).stdout
            self.assertNotIn("second-opinion", listed)
            give_up = time.time() + 5
            while time.time() < give_up:
                try:
                    os.kill(call["pid"], 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail("the Reviewer outlived the stopped Review")
        with open(os.path.join(self.repo, ".git", "second-opinion", "ledger.jsonl")) as f:
            self.assertEqual([json.loads(line)["status"] for line in f], ["unavailable", "unavailable"])

    def test_all_down_is_unavailable_with_every_reason(self):
        code, result = self.review(FAKE_AGY_MODE="fail", FAKE_MUSE_MODE="fail", FAKE_OCTO_MODE="fail",
                                   FAKE_CLAUDE_MODE="fail")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertEqual(sorted(f["reviewer"] for f in result["fallback"]), ["agy", "claude", "muse", "octo"])
        for name in ("agy", "claude", "muse", "octo"):
            self.assertIn(name, result["reason"])

    def rebuttal_file(self):
        path = os.path.join(self.tmp.name, "rebuttal.json")
        with open(path, "w") as f:
            json.dump([{"finding_id": 1, "argument": "the guard is two lines up"}], f)
        return path

    def test_the_rebuttal_resumes_the_agy_conversation_in_the_same_workspace(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "agy")
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file(), SECOND_OPINION_REVIEWER="muse")
        self.assertEqual((code, reply["reviewer"]), (0, "agy"), reply)
        self.assertEqual(reply["responses"][0]["stance"], "defend")
        first, second = self.calls("agy")
        self.assertEqual(self.flag(second["argv"], "--conversation"), "conv-123")
        self.assertEqual(first["cwd"], second["cwd"])
        self.assertEqual(self.calls("muse"), [])

    def test_a_run_from_before_agy_rebuts_with_muse(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "muse")
        meta = self.run_json(result)
        del meta["reviewer"]
        with open(os.path.join(result["run"], "run.json"), "w") as f:
            json.dump(meta, f)
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file(), SECOND_OPINION_REVIEWER="agy")
        self.assertEqual((code, reply["reviewer"]), (0, "muse"), reply)
        self.assertEqual(self.calls("agy"), [])
        self.assertEqual(len(self.calls("muse")), 2)

    def test_agys_prompt_fits_in_one_argument(self):
        with open(os.path.join(self.repo, "big.go"), "w") as f:
            f.write("".join(f"var v{n} = \"{'x' * 60}\"\n" for n in range(4000)))  # ~290k characters
        code, result = self.review("--reviewer", "agy")
        self.assertEqual(code, 0, result)
        [call] = self.calls("agy")
        prompt = next(x for x in call["argv"] if x.startswith("--print="))
        self.assertLessEqual(len(prompt.encode()), 120_000 + len("--print="))
        self.assertIn("truncated", prompt)

    def test_check_is_ok_while_any_reviewer_can_run(self):
        names = {"muse": "muse", "agy": "agy", "octo": "octofriend", "claude": "claude"}
        for alone, binary in names.items():
            code, result = self.run_cmd("check", PATH=self.only(binary))
            self.assertEqual(code, 0, result)
            self.assertEqual({n: r["ok"] for n, r in result["reviewers"].items()},
                             {n: n == alone for n in names}, result)
        code, result = self.run_cmd("check", PATH=self.only("muse"), META_API_KEY="")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        code, result = self.run_cmd("check", SYNTHETIC_API_KEY="")
        self.assertEqual(code, 0, result)
        self.assertIn("SYNTHETIC_API_KEY", " ".join(result["reviewers"]["octo"]["problems"]))


    def octo_prompt(self, call):
        return call["argv"][call["argv"].index("--") + 1]

    def test_a_forced_octo_review_sends_the_diff_and_full_files_to_glm_on_synthetic(self):
        with open(os.path.join(self.repo, "main.go"), "w") as f:
            f.write("package main\n\n// UNCHANGED-MARKER\nfunc main() {}\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, env=self.env, check=True)
        with open(os.path.join(self.repo, "main.go"), "a") as f:
            f.write("".join(f"var v{n} = {n}\n" for n in range(20)))
        self.answer_with_one_bug()
        code, result = self.review("--reviewer", "octo")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "octo"), result)
        self.assertEqual([f["claim"] for f in result["findings"]], ["c"])
        self.assertNotIn("warnings", result)
        [call] = self.calls("octo")
        self.assertEqual(call["argv"][:3], ["prompt", "--model", "reviewer"])
        self.assertIn('"findings"', self.flag(call["argv"], "--system"))  # the schema rides in the system prompt
        [model] = call["config"]["models"]
        self.assertEqual((model["nickname"], model["model"], model["baseUrl"], model["auth"]),
                         ("reviewer", "hf:zai-org/GLM-5.3", "https://api.synthetic.new/v1",
                          {"type": "env", "name": "SYNTHETIC_API_KEY"}))
        self.assertNotIn("claude", json.dumps(call["config"]).lower())
        self.assertEqual(os.path.realpath(call["home"]), os.path.realpath(os.path.join(result["run"], "octo.home")))
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(result["run"]))
        prompt = self.octo_prompt(call)
        self.assertIn("You have no tools", prompt)
        self.assertIn("+var v19 = 19", prompt)  # the Diff
        self.assertIn("    3  // UNCHANGED-MARKER", prompt)  # far from any change: only the numbered full file has it
        self.assertEqual(self.calls("muse") + self.calls("agy"), [])
        listed = subprocess.run(["git", "worktree", "list"], cwd=self.repo, env=self.env, capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual(len(listed.strip().splitlines()), 1, "octo needs no worktree")

    def test_octo_gets_a_wider_diff_when_the_full_files_do_not_fit(self):
        with open(os.path.join(self.repo, "big.go"), "w") as f:
            f.write("".join(f"var v{n} = \"{'x' * 60}\"\n" for n in range(1000)))  # ~75k: Diff + file is ~150k
        code, result = self.review("--reviewer", "octo")
        self.assertEqual(code, 0, result)
        prompt = self.octo_prompt(self.calls("octo")[0])
        self.assertLessEqual(len(prompt.encode()), 120_000)
        self.assertIn("full files did not fit", prompt)
        self.assertNotIn("truncated", prompt)
        [warning] = result["warnings"]
        self.assertIn("25 lines of context", warning)

    def test_octos_prompt_is_cut_to_one_argument_and_says_so(self):
        with open(os.path.join(self.repo, "big.go"), "w") as f:
            f.write("".join(f"var v{n} = \"{'x' * 60}\"\n" for n in range(4000)))  # ~290k characters
        code, result = self.review("--reviewer", "octo")
        self.assertEqual(code, 0, result)
        prompt = self.octo_prompt(self.calls("octo")[0])
        self.assertLessEqual(len(prompt.encode()), 120_000)
        self.assertIn("truncated", prompt)
        self.assertIn("truncated", result["warnings"][0])

    def test_octo_answers_wrapped_in_prose_or_a_fence_are_parsed(self):
        answer = {"findings": [{"file": "main.go", "line": 1, "section": None, "severity": "risk", "claim": "c",
                                "evidence": "e {braces}", "failure_scenario": "f"}]}
        raw = os.path.join(self.tmp.name, "raw.txt")
        for text in ("```json\n" + json.dumps(answer, indent=2) + "\n```",
                     "Here is my review:\n" + json.dumps(answer) + "\nThat is all.",
                     json.dumps(answer) + "\nSee section {4.2.1}.",  # a later brace pair
                     "Plan: {draft}\n" + json.dumps(answer) + "\n" + json.dumps({"x": 1})):
            with open(raw, "w") as f:
                f.write(text)
            code, result = self.review("--reviewer", "octo", FAKE_OCTO_RAW=raw)
            self.assertEqual((code, result["status"]), (0, "ok"), (text, result))
            self.assertEqual([f["severity"] for f in result["findings"]], ["risk"])

    def test_effort_becomes_octos_reasoning_effort(self):
        for effort, level in {"minimal": "low", "low": "low", "medium": "high", "high": "high", "ultra": "high"}.items():
            code, result = self.review("--reviewer", "octo", "--effort", effort)
            self.assertEqual(code, 0, result)
            self.assertEqual(self.calls("octo")[-1]["config"]["models"][0]["reasoning"], level)

    def test_an_empty_octo_answer_says_the_reasoning_ran_out(self):
        raw = os.path.join(self.tmp.name, "raw.txt")
        with open(raw, "w") as f:
            f.write("")
        code, result = self.review("--reviewer", "octo", FAKE_OCTO_RAW=raw)
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("no answer after", result["reason"])

    def test_an_octo_answer_without_json_is_no_answer(self):
        raw = os.path.join(self.tmp.name, "raw.txt")
        with open(raw, "w") as f:
            f.write("I could not find any problems.")
        code, result = self.review("--reviewer", "octo", FAKE_OCTO_RAW=raw)
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("not a JSON object", result["reason"])

    def test_octos_failure_reaches_the_reason_without_its_request_dump(self):
        code, result = self.review("--reviewer", "octo", FAKE_OCTO_MODE="fail")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("429", result["reason"])
        self.assertNotIn("SECRET-PROMPT-BODY", result["reason"])

    def test_octo_without_a_key_is_unavailable_before_it_runs(self):
        code, result = self.review("--reviewer", "octo", SYNTHETIC_API_KEY="")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("SYNTHETIC_API_KEY", result["reason"])
        self.assertEqual(self.calls("octo"), [])

    def test_an_octo_rebuttal_replays_the_first_turn(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "octo")
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file(), SECOND_OPINION_REVIEWER="muse")
        self.assertEqual((code, reply["reviewer"]), (0, "octo"), reply)
        self.assertEqual(reply["responses"][0]["stance"], "concede")
        first, second = self.calls("octo")
        prompt = self.octo_prompt(second)
        self.assertIn(self.octo_prompt(first), prompt)  # the earlier request, whole
        self.assertIn('"claim": "c"', prompt)  # its answer
        self.assertIn("the guard is two lines up", prompt)  # the Rebuttal
        self.assertIn('"responses"', self.flag(second["argv"], "--system"))
        self.assertEqual(self.calls("muse") + self.calls("agy"), [])

    def test_an_octo_rebuttal_of_a_huge_first_turn_still_fits(self):
        with open(os.path.join(self.repo, "big.go"), "w") as f:
            f.write("".join(f"var v{n} = \"{'x' * 60}\"\n" for n in range(4000)))
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "octo")
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file())
        self.assertEqual(code, 0, reply)
        prompt = self.octo_prompt(self.calls("octo")[1])
        self.assertLessEqual(len(prompt.encode()), 120_000)
        self.assertIn("the guard is two lines up", prompt)

    def test_an_octo_rebuttal_with_huge_findings_keeps_the_rebuttal_whole(self):
        path = os.path.join(self.tmp.name, "answer.json")
        with open(path, "w") as f:
            json.dump({"findings": [{"file": "main.go", "line": n, "section": None, "severity": "bug",
                                     "claim": "c" * 400, "evidence": "e" * 400, "failure_scenario": "f"}
                                    for n in range(1, 400)]}, f)  # ~330k of Findings
        _, result = self.review("--reviewer", "octo", FAKE_ANSWER=path)
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file())
        self.assertEqual(code, 0, reply)
        prompt = self.octo_prompt(self.calls("octo")[1])
        self.assertLessEqual(len(prompt.encode()), 120_000)
        self.assertTrue(prompt.rstrip().endswith("Author: the guard is two lines up"), prompt[-300:])
        self.assertIn("the rest of your Findings are left out", prompt)

    def test_octo_skips_deleted_and_non_utf8_files_in_the_full_file_section(self):
        with open(os.path.join(self.repo, "old.go"), "w") as f:
            f.write("package main\n")
        with open(os.path.join(self.repo, "latin1.go"), "wb") as f:
            f.write(b"// caf\xe9\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, env=self.env, check=True)
        os.remove(os.path.join(self.repo, "old.go"))
        with open(os.path.join(self.repo, "latin1.go"), "ab") as f:
            f.write(b"// na\xefve\n")
        with open(os.path.join(self.repo, "new.go"), "w") as f:
            f.write("package main // NEW-FILE\n")
        code, result = self.review("--reviewer", "octo")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        prompt = self.octo_prompt(self.calls("octo")[0])
        self.assertIn("### new.go", prompt)
        self.assertNotIn("### old.go", prompt)
        self.assertNotIn("### latin1.go", prompt)

    def test_an_octo_plan_over_the_cap_is_cut_to_one_argument(self):
        with open(os.path.join(self.repo, "PLAN.md"), "w") as f:
            f.write("# Plan\n" + "".join(f"step {n}: {'y' * 70}\n" for n in range(2500)))  # ~200k
        code, result = self.run_cmd("review", "plan", "PLAN.md", "--reviewer", "octo")
        self.assertEqual(code, 0, result)
        prompt = self.octo_prompt(self.calls("octo")[0])
        self.assertLessEqual(len(prompt.encode()), 120_000)
        self.assertIn("truncated", prompt)

    def test_an_octo_plan_review_says_it_cannot_see_the_repository(self):
        with open(os.path.join(self.repo, "PLAN.md"), "w") as f:
            f.write("# Plan\nstep one\n")
        code, result = self.run_cmd("review", "plan", "PLAN.md", "--reviewer", "octo")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        prompt = self.octo_prompt(self.calls("octo")[0])
        self.assertIn("step one", prompt)
        self.assertIn("cannot see the repository", prompt)

    def test_each_fallback_gets_half_of_what_is_left(self):
        for _ in range(30):  # muse last: 1 shuffle in 3 (claude excluded as Author)
            code, result = self.review("--timeout", "12", "--author", "claude",
                                       FAKE_AGY_MODE="hang", FAKE_OCTO_MODE="hang")
            self.assertEqual((code, result["reviewer"]), (0, "muse"), result)
            if len(result.get("fallback", [])) == 2:
                first, second = (int(re.search(r"timeout after (\d+)s", f["error"]).group(1))
                                 for f in result["fallback"])
                self.assertEqual((first, second), (6, 3), result)  # half of 12, then half of the 6 left
                return
        self.fail("muse never went last")

    def test_a_forced_claude_review_runs_sandboxed_in_safe_mode_over_the_snapshot(self):
        self.answer_with_one_bug()
        code, result = self.review("--reviewer", "claude", CLAUDECODE="1", ANTIGRAVITY_AGENT="1")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "claude"), result)
        self.assertEqual([f["claim"] for f in result["findings"]], ["c"])
        self.assertEqual(self.calls("muse") + self.calls("agy") + self.calls("octo"), [])
        [call] = self.calls("claude")
        for flag in ("-p", "--safe-mode", "--no-chrome", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, call["argv"])
        self.assertEqual(self.flag(call["argv"], "--setting-sources"), "")
        self.assertEqual(self.flag(call["argv"], "--model"), "opus")
        self.assertEqual(self.flag(call["argv"], "--tools"), "Read,Grep,Glob,Bash")
        self.assertEqual(self.flag(call["argv"], "--permission-mode"), "dontAsk")
        self.assertEqual(self.flag(call["argv"], "--permission-prompts"), "none")
        self.assertNotIn("--dangerously-skip-permissions", call["argv"])
        settings = json.loads(self.flag(call["argv"], "--settings"))
        self.assertIs(settings["sandbox"]["enabled"], True)
        self.assertIs(settings["sandbox"]["autoAllowBashIfSandboxed"], True)
        self.assertIs(settings["sandbox"]["allowUnsandboxedCommands"], False)
        git_common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                    cwd=self.repo, env=self.env, capture_output=True, text=True, check=True).stdout.strip()
        self.assertIn(git_common, settings["sandbox"]["filesystem"]["denyWrite"])
        for denied in ("Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent"):
            self.assertIn(denied, settings["permissions"]["deny"])
        self.assertEqual(call["harness_env"], {}, "harness markers must be stripped from the Reviewer env")
        self.assertIn("plain, neutral technical English", call["stdin"])
        self.assertIn("+package main", call["stdin"])
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.repo))
        self.assertFalse(os.path.realpath(call["cwd"]).startswith(os.path.realpath(git_common)),
                         "claude.worktree must sit outside git-common-dir so denyWrite leaves tests writable")
        self.assertFalse(os.path.exists(call["cwd"]), "the snapshot worktree is removed after the turn")
        self.assertFalse(os.path.exists(os.path.dirname(call["cwd"])), "the temp parent dir is removed too")
        meta = self.run_json(result)
        self.assertEqual(meta["claude_session_id"], meta["session_id"])
        self.assertTrue(meta["claude_worktree"].endswith("claude.worktree"))

    def test_effort_maps_to_claudes_effort_flag(self):
        levels = {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
                  "xhigh": "xhigh", "max": "max", "ultra": "max"}
        for effort, expected in levels.items():
            code, result = self.review("--reviewer", "claude", "--effort", effort)
            self.assertEqual(code, 0, result)
            self.assertEqual(self.flag(self.calls("claude")[-1]["argv"], "--effort"), expected)

    def test_a_large_prompt_reaches_claude_on_stdin_without_argv_truncation(self):
        with open(os.path.join(self.repo, "big.go"), "w") as f:
            f.write("".join(f"var v{n} = \"{'x' * 60}\"\n" for n in range(1900)))  # ~138k: >120k argv cap, <150k PROMPT_CAP
        code, result = self.review("--reviewer", "claude")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        [call] = self.calls("claude")
        self.assertGreater(len(call["stdin"].encode()), 120_000)
        self.assertIn("var v1899", call["stdin"])
        self.assertNotIn("truncated", call["stdin"])

    def test_the_rebuttal_resumes_the_claude_session_in_the_same_workspace(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "claude")
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file(), SECOND_OPINION_REVIEWER="muse")
        self.assertEqual((code, reply["reviewer"]), (0, "claude"), reply)
        self.assertEqual(reply["responses"][0]["stance"], "defend")
        first, second = self.calls("claude")
        self.assertEqual(self.flag(second["argv"], "--resume"), self.run_json(result)["claude_session_id"])
        self.assertNotIn("--session-id", second["argv"])
        self.assertEqual(first["cwd"], second["cwd"])
        self.assertIn("the guard is two lines up", second["stdin"])
        self.assertEqual(self.calls("muse") + self.calls("agy") + self.calls("octo"), [])

    def test_a_claude_run_without_a_session_cannot_be_rebutted(self):
        self.answer_with_one_bug()
        _, result = self.review("--reviewer", "claude")
        meta = self.run_json(result)
        del meta["claude_session_id"]
        with open(os.path.join(result["run"], "run.json"), "w") as f:
            json.dump(meta, f)
        code, reply = self.run_cmd("rebut", result["run"], self.rebuttal_file())
        self.assertEqual((code, reply["status"]), (3, "unavailable"), reply)
        self.assertIn("no session", reply["reason"])

    def test_a_claude_answer_only_in_result_text_is_parsed(self):
        self.answer_with_one_bug()
        code, result = self.review("--reviewer", "claude", FAKE_CLAUDE_NO_STRUCTURED="1")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        self.assertEqual([f["claim"] for f in result["findings"]], ["c"])

    def test_property_a_broken_claude_falls_back_and_leaves_no_session_trace(self):
        result = self.until_broken_goes_first("claude", FAKE_CLAUDE_MODE="fail")
        self.assertIn("claude boom", result["fallback"][0]["error"])
        raw = os.path.join(self.tmp.name, "bad-claude.json")
        with open(raw, "w") as f:
            json.dump({"type": "result", "subtype": "success", "is_error": False, "session_id": "stale-sid",
                       "result": "x", "structured_output": {"findings": None}}, f)
        result = self.until_broken_goes_first("claude", FAKE_CLAUDE_RAW=raw, FAKE_CLAUDE_EXIT="1")
        self.assertIn("not a list of objects", result["fallback"][0]["error"])
        self.assertNotIn("claude_session_id", self.run_json(result))
        self.assertNotIn("warnings", self.run_json(result))

    def test_property_author_exclusion_never_picks_the_authors_own_family(self):
        all_reviewers = {"muse", "agy", "octo", "claude"}
        for author in sorted(all_reviewers):
            with self.subTest(via="flag", author=author):
                seen = set()
                for _ in range(30):  # 3 choices: missing one in 30 is ~5 in a million
                    code, result = self.review("--author", author)
                    self.assertEqual((code, result["status"], result["author"]), (0, "ok", author), result)
                    self.assertNotEqual(result["reviewer"], author)
                    seen.add(result["reviewer"])
                self.assertEqual(seen, all_reviewers - {author})
            with self.subTest(via="env", author=author):
                for _ in range(6):
                    code, result = self.review(SECOND_OPINION_AUTHOR=author)
                    self.assertEqual((code, result["author"]), (0, author), result)
                    self.assertNotEqual(result["reviewer"], author)
        harness_envs = [
            ({"CLAUDECODE": "1"}, "claude"),
            ({"ANTIGRAVITY_AGENT": "1"}, "agy"),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-abc"}, "agy"),
            ({"MUSE_SESSION_ID": "muse-123"}, "muse"),
        ]
        for extra_env, expected_author in harness_envs:
            with self.subTest(via="harness", env=extra_env):
                for _ in range(6):
                    code, result = self.review(**extra_env)
                    self.assertEqual((code, result["author"]), (0, expected_author), result)
                    self.assertNotEqual(result["reviewer"], expected_author)
        # --author none overrides both SECOND_OPINION_AUTHOR and harness env vars
        seen = {self.review("--author", "none", CLAUDECODE="1", SECOND_OPINION_AUTHOR="agy")[1]["reviewer"]
                for _ in range(45)}
        self.assertEqual(seen, all_reviewers)
        # nested harness env vars exclude EVERY detected family so neither can review its own work
        seen = set()
        for _ in range(20):
            code, result = self.review(CLAUDECODE="1", ANTIGRAVITY_AGENT="1")
            self.assertEqual((code, result["author"]), (0, "claude,agy"), result)
            self.assertNotIn(result["reviewer"], ("claude", "agy"))
            seen.add(result["reviewer"])
        self.assertEqual(seen, {"muse", "octo"})
        # unknown Author name is a usage error
        code, result = self.review(SECOND_OPINION_AUTHOR="gpt")
        self.assertEqual((code, result["status"]), (2, "error"), result)

    def test_forcing_the_authors_own_family_still_runs_but_warns(self):
        code, result = self.review(SECOND_OPINION_REVIEWER="claude", CLAUDECODE="1")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "claude"), result)
        self.assertTrue(any("matches the Author's own family" in w for w in result.get("warnings", [])), result)
        code, result = self.review("--reviewer", "agy", "--author", "agy")
        self.assertEqual((code, result["status"], result["reviewer"]), (0, "ok", "agy"), result)
        self.assertTrue(any("matches the Author's own family" in w for w in result.get("warnings", [])), result)

    def test_a_hung_claude_times_out_and_falls_back_and_non_json_reaches_reason(self):
        result = self.until_broken_goes_first("claude", args=("--timeout", "10"), FAKE_CLAUDE_MODE="hang")
        self.assertIn("timeout after", result["fallback"][0]["error"])
        raw = os.path.join(self.tmp.name, "nonjson.txt")
        with open(raw, "w") as f:
            f.write("not json at all\n")
        code, res = self.review("--reviewer", "claude", FAKE_CLAUDE_RAW=raw, FAKE_CLAUDE_EXIT="1")
        self.assertEqual((code, res["status"]), (3, "unavailable"), res)
        self.assertIn("not json at all", res["reason"])

    def test_a_follow_up_never_reuses_a_prior_reviewer_matching_the_author(self):
        self.answer_with_one_bug()
        _, first = self.review("--reviewer", "claude", "--author", "agy")
        with open(os.path.join(self.repo, "fix.go"), "w") as f:
            f.write("package main\n")
        for _ in range(10):
            code, result = self.review("--followup", first["run"], "--author", "claude")
            self.assertEqual(code, 0, result)
            self.assertNotEqual(result["reviewer"], "claude")

    def test_check_reports_claude_auth_and_author_exclusion(self):
        code, result = self.run_cmd("check", PATH=self.only("claude"), FAKE_CLAUDE_MODE="badversion")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        code, result = self.run_cmd("check", PATH=self.only("claude"), FAKE_CLAUDE_MODE="auth_nonjson")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        self.assertIn("only checked when it reviews", result["reviewers"]["claude"].get("note", ""))
        code, result = self.run_cmd("check", PATH=self.only("claude"), FAKE_CLAUDE_MODE="loggedout")
        self.assertEqual((code, result["status"]), (3, "unavailable"), result)
        self.assertIn("claude auth login", result["reason"])
        code, result = self.run_cmd("check", PATH=self.only("claude"), FAKE_CLAUDE_MODE="loggedout",
                                    ANTHROPIC_API_KEY="sk-fake")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        # when the only working Reviewer is the Author, check reports unavailable
        code, result = self.run_cmd("check", PATH=self.only("claude"), CLAUDECODE="1")
        self.assertEqual((code, result["status"], result["author"]), (3, "unavailable", "claude"), result)
        self.assertIn("excluded as the Author", result["reason"])
        code, result = self.run_cmd("check", "--author", "none", PATH=self.only("claude"), CLAUDECODE="1")
        self.assertEqual((code, result["status"]), (0, "ok"), result)

if __name__ == "__main__":
    unittest.main()
