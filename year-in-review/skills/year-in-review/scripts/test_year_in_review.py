"""Contract and property tests for year_in_review.py.

  python3 -m unittest discover -s year-in-review/skills/year-in-review/scripts
"""
import datetime as dt
import importlib.util
import json
import os
import random
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("yir", os.path.join(HERE, "year_in_review.py"))
yir = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(yir)

SINCE, UNTIL = dt.date(2026, 1, 1), dt.date(2026, 12, 31)
SEEDS = range(40)


def _ts(rng, year=2026):
    start = dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc)
    return start + dt.timedelta(seconds=rng.randrange(0, 366 * 86400))


def gen_records(rng, n_sessions=6, n_events=60, spill=False):
    """Random normalised records. spill=True puts some events outside the Review Year."""
    recs = []
    sids = ["s%d" % i for i in range(n_sessions)]
    for sid in sids:
        surface = rng.choice(["terminal", "desktop_app", "automation", "cowork"])
        recs.append({"kind": "session", "id": sid, "source": rng.choice(["claude_code", "cowork"]),
                     "surface": surface, "project": rng.choice(["alpha", "beta", "~"]),
                     "interactive": surface != "automation", "subagent": rng.random() < 0.15})
    for i in range(n_events):
        ts = _ts(rng, rng.choice([2025, 2026, 2027]) if spill else 2026)
        sid = rng.choice(sids)
        if rng.random() < 0.4:
            recs.append({"kind": "prompt", "id": "p%d" % i, "ts": ts, "source": "claude_code", "session": sid,
                         "text": rng.choice(["fix the build please", "ship it", None]),
                         "command": rng.choice([None, None, "clear"])})
        else:
            recs.append({"kind": "assistant", "id": "m%d" % rng.randrange(n_events), "ts": ts,
                         "source": "claude_code", "session": sid, "model": rng.choice(["opus", "haiku"]),
                         "usage": {"output_tokens": rng.randrange(1, 500), "input_tokens": rng.randrange(1, 9)},
                         "tools": rng.sample(["Bash", "Read", "Edit"], rng.randrange(0, 3)),
                         "block": "b%d" % i})
    return recs


def flatten(claude):
    return json.loads(json.dumps(claude, default=str))


class AggregateProperties(unittest.TestCase):
    def test_duplicated_input_changes_nothing(self):
        for seed in SEEDS:
            recs = gen_records(random.Random(seed))
            once, _ = yir.aggregate(recs, SINCE, UNTIL)
            twice, _ = yir.aggregate(recs + [dict(r) for r in recs], SINCE, UNTIL)
            self.assertEqual(flatten(once), flatten(twice), "seed %d" % seed)

    def test_input_order_does_not_matter(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            recs = gen_records(rng)
            shuffled = list(recs)
            rng.shuffle(shuffled)
            a, _ = yir.aggregate(recs, SINCE, UNTIL)
            b, _ = yir.aggregate(shuffled, SINCE, UNTIL)
            self.assertEqual(flatten(a)["totals"], flatten(b)["totals"], "seed %d" % seed)

    def test_daily_and_monthly_sum_to_totals(self):
        for seed in SEEDS:
            c, _ = yir.aggregate(gen_records(random.Random(seed)), SINCE, UNTIL)
            t = c["totals"]
            self.assertEqual(sum(v["prompts"] for v in c["daily"].values()), t["prompts"])
            self.assertEqual(sum(v["prompts"] for v in c["monthly"].values()), t["prompts"])
            self.assertEqual(sum(v["sessions"] for v in c["daily"].values()), t["sessions"])
            self.assertEqual(sum(v["output_tokens"] for v in c["daily"].values()), t["tokens"]["output_tokens"])
            self.assertEqual(sum(c["hour_of_day"]), t["prompts"])
            self.assertEqual(sum(c["weekday"]), t["prompts"])

    def test_nothing_outside_the_review_year(self):
        for seed in SEEDS:
            c, hl = yir.aggregate(gen_records(random.Random(seed), spill=True), SINCE, UNTIL)
            for d in c["daily"]:
                self.assertTrue(SINCE <= dt.date.fromisoformat(d) <= UNTIL, d)
            for h in hl:
                self.assertTrue(SINCE <= dt.date.fromisoformat(h["date"]) <= UNTIL, h)

    def test_streak_never_exceeds_active_days(self):
        for seed in SEEDS:
            t = yir.aggregate(gen_records(random.Random(seed)), SINCE, UNTIL)[0]["totals"]
            self.assertLessEqual(t["longest_streak_days"], t["active_days"])

    def test_repeated_message_counts_usage_once_and_tools_per_block(self):
        base = {"kind": "assistant", "id": "msg_1", "source": "claude_code", "session": "s",
                "ts": dt.datetime(2026, 5, 1, 12, tzinfo=dt.timezone.utc), "model": "opus"}
        recs = [dict(base, usage={"output_tokens": 100}, tools=["Bash"], block="b1"),
                dict(base, usage={"output_tokens": 100}, tools=["Read"], block="b2"),
                dict(base, usage={"output_tokens": 100}, tools=["Bash"], block="b1")]
        c, _ = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["totals"]["assistant_messages"], 1)
        self.assertEqual(c["totals"]["tokens"]["output_tokens"], 100)
        self.assertEqual(c["tools"], {"Bash": 1, "Read": 1})

    def test_streamed_usage_keeps_the_largest(self):
        base = {"kind": "assistant", "id": "msg_1", "source": "cowork", "session": "s", "tools": [],
                "ts": dt.datetime(2026, 5, 1, 12, tzinfo=dt.timezone.utc), "model": "opus"}
        recs = [dict(base, usage={"output_tokens": 8}, block="b1"), dict(base, usage={"output_tokens": 900},
                                                                          block="b2")]
        c, _ = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["totals"]["tokens"]["output_tokens"], 900)

    def test_idle_gaps_add_no_active_time(self):
        base = dt.datetime(2026, 4, 1, 9, tzinfo=dt.timezone.utc)
        recs = [{"kind": "session", "id": "s", "source": "claude_code", "surface": "terminal", "project": "x",
                 "interactive": True, "subagent": False}]
        # 10 min of work, a 5-hour gap, 20 min of work: 30 active minutes, never more
        for i, m in enumerate([0, 10, 310, 320, 330]):
            recs.append({"kind": "prompt", "id": "p%d" % i, "ts": base + dt.timedelta(minutes=m),
                         "source": "claude_code", "session": "s", "text": "go on", "command": None})
        c, _ = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["longest_session"]["active_minutes"], 30)

    def test_active_time_never_exceeds_wall_span(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            recs = gen_records(rng)
            c, _ = yir.aggregate(recs, SINCE, UNTIL)
            spans = {}
            for r in recs:
                if r["kind"] != "session":
                    a, b = spans.get(r["session"], (r["ts"], r["ts"]))
                    spans[r["session"]] = (min(a, r["ts"]), max(b, r["ts"]))
            longest = max(((b - a).total_seconds() / 60 for a, b in spans.values()), default=0)
            if c["longest_session"]:
                self.assertLessEqual(c["longest_session"]["active_minutes"], round(longest) + 1)

    def test_automation_prompts_are_not_human_prompts(self):
        ts = dt.datetime(2026, 3, 1, 9, tzinfo=dt.timezone.utc)
        recs = [{"kind": "session", "id": "a", "source": "claude_code", "surface": "automation", "project": "x",
                 "interactive": False, "subagent": False},
                {"kind": "prompt", "id": "p", "ts": ts, "source": "claude_code", "session": "a",
                 "text": "rewrite this prompt", "command": None}]
        c, hl = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["totals"]["prompts"], 0)
        self.assertEqual(c["totals"]["automation_prompts"], 1)
        self.assertEqual(c["totals"]["automation_sessions"], 1)
        self.assertEqual(hl, [])


class Scrub(unittest.TestCase):
    SECRETS = ["sk-ant-api03-" + "A1b2" * 10, "ghp_" + "x9" * 18, "AKIAABCDEFGHIJKLMNOP", "glpat-abcdEFGH1234ijkl",
               "xoxb-1234567890-abcdefghij", "eyJhbGciOi.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4",
               "deadbeef" * 5, "password=hunter2hunter2", "someone@example.com"]

    def test_no_secret_survives_in_any_context(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            secret = rng.choice(self.SECRETS)
            words = ["please", "fix", "the", "deploy", "with", "key", secret, "now"]
            rng.shuffle(words)
            out = yir.scrub(" ".join(words), limit=10_000)
            self.assertNotIn(secret, out)
            core = secret.split("=")[-1].split("@")[0]
            self.assertNotIn(core, out)

    def test_paths_urls_and_length(self):
        out = yir.scrub(yir.HOME + "/src/app see https://example.com/a?token=zzz " + "x" * 500)
        self.assertNotIn(yir.HOME, out)
        self.assertIn("example.com", out)
        self.assertNotIn("token=zzz", out)
        self.assertLessEqual(len(out), yir.HIGHLIGHT_MAX)

    def test_ordinary_paths_survive(self):
        self.assertIn("year-in-review/skills/year-in-review/scripts", yir.scrub("edit year-in-review/skills/year-in-review/scripts"))


class ClaudeCodeParser(unittest.TestCase):
    def _write(self, lines):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.jsonl")
        with open(p, "w") as fh:
            fh.write("\n".join(json.dumps(x) for x in lines))
        return p

    def test_fixture(self):
        common = {"sessionId": "S", "cwd": yir.HOME + "/proj/.claude/worktrees/feat-x", "entrypoint": "cli"}
        lines = [
            dict(common, type="user", uuid="u1", timestamp="2026-06-01T10:00:00Z", origin={"kind": "human"},
                 message={"role": "user", "content": "build the thing"}),
            dict(common, type="user", uuid="u2", timestamp="2026-06-01T10:00:01Z",
                 message={"role": "user", "content": "<command-name>/clear</command-name>"}),
            dict(common, type="user", uuid="u3", timestamp="2026-06-01T10:00:02Z", isCompactSummary=True,
                 message={"role": "user", "content": "This session is being continued..."}),
            dict(common, type="user", uuid="u4", timestamp="2026-06-01T10:00:03Z",
                 message={"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}),
            dict(common, type="assistant", uuid="a1", timestamp="2026-06-01T10:00:04Z",
                 message={"id": "m1", "model": "claude-opus-5-5", "usage": {"output_tokens": 50},
                          "content": [{"type": "tool_use", "name": "Bash"}]}),
            dict(common, type="assistant", uuid="a2", timestamp="2026-06-01T10:00:05Z",
                 message={"id": "m1", "model": "claude-opus-5-5", "usage": {"output_tokens": 50},
                          "content": [{"type": "text", "text": "done"}]}),
        ]
        recs = list(yir.parse_claude_code_file(self._write(lines)))
        sess = [r for r in recs if r["kind"] == "session"]
        self.assertEqual(len(sess), 1)
        self.assertEqual(sess[0]["project"], "proj")
        self.assertEqual(sess[0]["surface"], "terminal")
        c, _ = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["totals"]["prompts"], 1)  # the typed prompt only: /clear, summary, tool result excluded
        self.assertEqual(c["totals"]["slash_commands"], 1)
        self.assertEqual(c["slash_commands"], {"clear": 1})
        self.assertEqual(c["totals"]["tokens"]["output_tokens"], 50)
        self.assertEqual(c["tools"], {"Bash": 1})

    def test_harness_written_lines_are_not_prompts(self):
        common = {"sessionId": "M", "cwd": "/tmp/x", "entrypoint": "cli", "type": "user"}
        lines = [
            dict(common, uuid="1", timestamp="2026-06-01T10:00:00Z", isMeta=True,
                 message={"role": "user", "content": "Base directory for this skill: /x"}),
            dict(common, uuid="2", timestamp="2026-06-01T10:00:01Z", promptSource="system",
                 origin={"kind": "peer"}, message={"role": "user", "content": "Another Claude session sent a message"}),
            dict(common, uuid="3", timestamp="2026-06-01T10:00:02Z",
                 message={"role": "user", "content": 'Task "Build it" completed. Use read_transcript'}),
            dict(common, uuid="4", timestamp="2026-06-01T10:00:03Z", isSynthetic=True,
                 message={"role": "user", "content": "anything"}),
            dict(common, uuid="5", timestamp="2026-06-01T10:00:04Z", origin={"kind": "human"},
                 message={"role": "user", "content": "the only real one"}),
        ]
        c, _ = yir.aggregate(list(yir.parse_claude_code_file(self._write(lines))), SINCE, UNTIL)
        self.assertEqual(c["totals"]["prompts"], 1)

    def test_headless_sdk_session_is_automation(self):
        lines = [{"type": "user", "uuid": "u", "sessionId": "H", "entrypoint": "sdk-cli", "cwd": "/tmp",
                  "timestamp": "2026-06-01T10:00:00Z", "message": {"role": "user", "content": "rewrite"}}]
        sess = [r for r in yir.parse_claude_code_file(self._write(lines)) if r["kind"] == "session"]
        self.assertEqual(sess[0]["surface"], "automation")


class Forges(unittest.TestCase):
    def test_github_graphql_shape(self):
        payload = {"data": {"viewer": {"login": "me", "contributionsCollection": {
            "totalCommitContributions": 3, "totalPullRequestContributions": 1, "totalIssueContributions": 0,
            "totalPullRequestReviewContributions": 0, "totalRepositoryContributions": 0,
            "restrictedContributionsCount": 2,
            "contributionCalendar": {"totalContributions": 5, "weeks": [{"contributionDays": [
                {"date": "2026-01-01", "contributionCount": 2}, {"date": "2026-01-02", "contributionCount": 3},
                {"date": "2026-01-04", "contributionCount": 0}]}]},
            "commitContributionsByRepository": [{"repository": {"nameWithOwner": "me/a", "isPrivate": True,
                                                                "primaryLanguage": {"name": "Go"}},
                                                 "contributions": {"totalCount": 3}}],
            "pullRequestContributionsByRepository": [{"repository": {"nameWithOwner": "me/a"},
                                                      "contributions": {"totalCount": 1}}]}}}}
        g = yir.github_from_graphql(payload)
        self.assertEqual(g["totals"]["active_days"], 2)
        self.assertEqual(g["totals"]["longest_streak_days"], 2)
        self.assertEqual(g["languages"], {"Go": 3})
        self.assertEqual(g["top_repos"][0]["pull_requests"], 1)

    def test_gitlab_paging_and_skip(self):
        old = os.environ.pop("GITLAB_TOKEN", None)
        try:
            self.assertEqual(yir.collect_gitlab(SINCE, UNTIL)["status"], "skipped")
            os.environ["GITLAB_TOKEN"] = "t"
            pages = {"1": ([{"created_at": "2026-02-01T10:00:00Z", "action_name": "pushed to", "project_id": 7,
                             "push_data": {"commit_count": 4}}], "2"),
                     "2": ([{"created_at": "2026-02-02T10:00:00Z", "action_name": "opened", "project_id": 7}], "")}

            def fake_get(host, token, path, params=None):
                if path == "/user":
                    return {"id": 1, "username": "me"}, None
                if path.startswith("/projects/"):
                    return {"path_with_namespace": "grp/app"}, None
                return pages[str(params["page"])]

            g = yir.collect_gitlab(SINCE, UNTIL, get=fake_get)
            self.assertEqual(g["status"], "ok")
            self.assertEqual(g["totals"], {"events": 2, "commits_pushed": 4, "active_days": 2,
                                           "longest_streak_days": 2})
            self.assertEqual(g["top_projects"], [{"name": "grp/app", "events": 2}])
        finally:
            os.environ.pop("GITLAB_TOKEN", None)
            if old is not None:
                os.environ["GITLAB_TOKEN"] = old


class ClaudeAiExport(unittest.TestCase):
    def test_conversations_json_folder(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "conversations.json"), "w") as fh:
            json.dump([{"uuid": "c1", "chat_messages": [
                {"uuid": "1", "sender": "human", "text": "plan my trip", "created_at": "2026-07-01T08:00:00Z"},
                {"uuid": "2", "sender": "assistant", "text": "sure", "created_at": "2026-07-01T08:00:05Z"}]}], fh)
        c, _ = yir.aggregate(list(yir.iter_claude_ai(d)), SINCE, UNTIL)
        self.assertEqual(c["totals"]["prompts"], 1)
        self.assertEqual(c["surfaces"], {"claude_ai": 1})


class Retention(unittest.TestCase):
    TODAY = dt.date(2026, 12, 6)

    def gen_days(self, rng):
        return {self.TODAY - dt.timedelta(days=rng.randrange(0, 60)): rng.randrange(1, 10**8)
                for _ in range(rng.randrange(1, 40))}

    def test_projection_is_linear_in_horizon_and_never_negative(self):
        for seed in SEEDS:
            days = self.gen_days(random.Random(seed))
            a = yir.project_storage(days, self.TODAY, 100)
            b = yir.project_storage(days, self.TODAY, 400)
            for k in ("avg", "recent"):
                self.assertGreaterEqual(a["projected_bytes"][k], 0)
                self.assertAlmostEqual(b["projected_bytes"][k], 4 * a["projected_bytes"][k], delta=4)

    def test_rates_account_for_every_byte_in_the_window(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            days, window = self.gen_days(rng), rng.randrange(5, 70)
            p = yir.project_storage(days, self.TODAY, 365, max_window=window)
            kept = sum(b for d, b in days.items() if (self.TODAY - d).days < window)
            self.assertEqual(p["bytes_on_disk"], kept)
            self.assertLessEqual(p["days_on_disk"], window)
            if kept:
                self.assertAlmostEqual(p["avg_bytes_per_day"] * p["days_on_disk"], kept, delta=p["days_on_disk"])

    def test_a_straggler_cannot_dilute_the_rate(self):
        days = {self.TODAY - dt.timedelta(days=i): 1000 for i in range(30)}
        days[self.TODAY - dt.timedelta(days=200)] = 5  # an old memory file that cleanup never removes
        p = yir.project_storage(days, self.TODAY, 365, max_window=30)
        self.assertEqual(p["avg_bytes_per_day"], 1000)

    def test_empty_dir_projects_zero(self):
        p = yir.project_storage({}, self.TODAY, 365)
        self.assertEqual(p["projected_bytes"], {"avg": 0, "recent": 0})

    def _tmp_settings(self, content):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "settings.json")
        if content is not None:
            with open(path, "w") as fh:
                fh.write(content)
        return path

    def test_set_days_keeps_every_other_key(self):
        path = self._tmp_settings(json.dumps({"model": "opus", "permissions": {"defaultMode": "auto"}}))
        yir.set_cleanup_days(400, path)
        with open(path) as fh:
            self.assertEqual(json.load(fh), {"model": "opus", "permissions": {"defaultMode": "auto"},
                                             "cleanupPeriodDays": 400})

    def test_set_days_creates_missing_file_and_refuses_bad_input(self):
        path = self._tmp_settings(None)
        yir.set_cleanup_days(400, path)
        with open(path) as fh:
            self.assertEqual(json.load(fh), {"cleanupPeriodDays": 400})
        with self.assertRaises(ValueError):
            yir.set_cleanup_days(0, path)
        broken = self._tmp_settings("{not json")
        with self.assertRaises(ValueError):
            yir.set_cleanup_days(400, broken)
        with open(broken) as fh:
            self.assertEqual(fh.read(), "{not json")  # left untouched

    def test_info_reports_default_user_and_managed(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "s.jsonl"), "w") as fh:
            fh.write("x" * 1000)
        user = self._tmp_settings(json.dumps({}))
        info = yir.retention_info(d, user_settings=user, managed=())
        self.assertEqual((info["set_by"], info["effective_days"], info["below_year"]), ("default", 30, True))
        self.assertEqual(info["on_disk"]["bytes_on_disk"], 1000)
        yir.set_cleanup_days(400, user)
        info = yir.retention_info(d, user_settings=user, managed=())
        self.assertEqual((info["set_by"], info["effective_days"], info["below_year"]), ("user", 400, False))
        managed = self._tmp_settings(json.dumps({"cleanupPeriodDays": 14}))
        info = yir.retention_info(d, user_settings=user, managed=(managed,))
        self.assertEqual((info["set_by"], info["effective_days"]), ("managed", 14))


class BashAndConnectors(unittest.TestCase):
    PROGS = ["git", "grep", "ls", "python3", "gh", "make", "jq"]
    JUNK = ["-n", "'a; b | c && d'", '"x || y"', "$HOME/f", "file.txt", "--flag=1"]

    def test_programs_come_only_from_command_positions(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            progs = [rng.choice(self.PROGS) for _ in range(rng.randrange(1, 6))]
            parts = [" ".join([p] + rng.sample(self.JUNK, rng.randrange(0, 4))) for p in progs]
            line = parts[0]
            for part in parts[1:]:
                line += rng.choice([" && ", " || ", "; ", " | ", "\n"]) + part
            got = [p for p, _ in yir.bash_programs(line)]
            self.assertEqual(got, progs, line)  # quoted separators never split, args never become programs

    def test_heredoc_bodies_and_builtins_are_not_commands(self):
        cmd = "cd /x && cat > f <<'EOF'\nrm -rf /\nimport os\nEOF\nexport A=1; for f in *; do wc -l $f; done"
        self.assertEqual(yir.bash_programs(cmd), [("cat", None), ("wc", None)])

    def test_subcommands_and_wrappers(self):
        self.assertEqual(yir.bash_programs("sudo FOO=1 timeout 30 git -C repo commit -m x"), [("git", "commit")])
        self.assertEqual(yir.bash_programs("gh pr view 3 --json title"), [("gh", "pr")])

    def test_repeated_message_counts_bash_once_per_block(self):
        base = {"kind": "assistant", "id": "m", "source": "claude_code", "session": "s", "model": "opus",
                "ts": dt.datetime(2026, 5, 1, tzinfo=dt.timezone.utc), "usage": {}, "tools": ["Bash"]}
        recs = [dict(base, block="b1", bash=[("git", "push")]), dict(base, block="b1", bash=[("git", "push")])]
        c, _ = yir.aggregate(recs, SINCE, UNTIL)
        self.assertEqual(c["bash"]["programs"], {"git": 1})
        self.assertEqual(c["bash"]["subcommands"], {"git": {"push": 1}})

    def test_connector_names(self):
        self.assertEqual(yir.connector_name("mcp__claude_ai_Slack_0a1b2c3d__send_message"), ("Slack", False))
        self.assertEqual(yir.connector_name("mcp__plugin_task-status_task-status__x"), ("task-status", False))
        self.assertEqual(yir.connector_name("mcp__ccd_turn__update_plan")[1], True)
        self.assertIsNone(yir.connector_name("Bash"))
        c, _ = yir.aggregate([{"kind": "assistant", "id": "m", "source": "claude_code", "session": "s",
                               "ts": dt.datetime(2026, 5, 1, tzinfo=dt.timezone.utc), "usage": {}, "model": "x",
                               "tools": ["mcp__claude_ai_Slack_0a1b2c3d__send_message"] * 2, "block": "b"}],
                             SINCE, UNTIL)
        self.assertEqual(c["connectors"], [{"name": "Slack", "calls": 2, "internal": False,
                                            "top_tools": {"send_message": 2}}])


class ShellHistory(unittest.TestCase):
    def test_zsh_extended_and_bash_epoch_lines(self):
        jan = int(dt.datetime(2026, 1, 5, 12, tzinfo=dt.timezone.utc).timestamp())
        text = ": %d:0;git status\nplain untimed line\n#%d\nls -la\n" % (jan, jan + 60)
        timed, untimed = yir.parse_history_text(text)
        self.assertEqual([c for _, c in timed], ["git status", "ls -la"])
        self.assertEqual(untimed, 1)

    def test_window_and_no_command_text(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            entries = [(_ts(rng, rng.choice([2025, 2026, 2027])), rng.choice(["git push secret123", "ls x"]))
                       for _ in range(rng.randrange(1, 30))]
            entries += entries[: rng.randrange(0, 3)]  # repeated (ts, cmd) pairs are separate runs
            sh = yir.shell_from_entries(entries, 0, ["zsh"], SINCE, UNTIL)
            inside = [e for e in entries if SINCE <= e[0].astimezone().date() <= UNTIL]
            if not inside:
                self.assertEqual(sh["status"], "skipped")
                continue
            self.assertEqual(sh["totals"]["commands"], len(inside))
            self.assertEqual(sum(sh["daily"].values()), len(inside))
            self.assertNotIn("secret123", json.dumps(sh))

    def test_untimed_history_is_skipped_with_a_how_to(self):
        sh = yir.shell_from_entries([], 1179, [], SINCE, UNTIL)
        self.assertEqual(sh["status"], "skipped")
        self.assertIn("EXTENDED_HISTORY", sh["note"])


class LiveConnectors(unittest.TestCase):
    def test_only_counts_survive(self):
        raw = {"slack": {"label": "Slack", "totals": {"messages_sent": 10, "bad": "text", "neg": -1},
                         "monthly": {"2026-02": {"messages_sent": 4}, "2025-12": {"messages_sent": 9}, "x": {}},
                         "top": {"channels": [{"name": "eng", "count": 7}, {"name": "x"}, "junk"]},
                         "messages": ["private text"], "lower_bound": True},
               "Bad Key!": {"totals": {"a": 1}}, "empty": {"status": "ok"}}
        out = yir.clean_connectors(raw, SINCE, UNTIL)
        self.assertEqual(set(out), {"slack", "empty"})
        self.assertEqual(out["slack"]["totals"], {"messages_sent": 10})
        self.assertEqual(out["slack"]["monthly"], {"2026-02": {"messages_sent": 4}})
        self.assertEqual(out["slack"]["top"], {"channels": [{"name": "eng", "count": 7}]})
        self.assertTrue(out["slack"]["lower_bound"])
        self.assertNotIn("private text", json.dumps(out))
        self.assertEqual(out["empty"]["status"], "error")


class ReviewRegressions(unittest.TestCase):
    """One test per Finding from the second-opinion review of the first commit."""

    def test_gitlab_margin_events_outside_the_year_are_dropped(self):
        evs = [{"created_at": "2025-12-30T12:00:00Z", "action_name": "opened"},
               {"created_at": "2026-06-01T12:00:00Z", "action_name": "opened"},
               {"created_at": "2027-01-02T12:00:00Z", "action_name": "opened"}]
        g = yir.gitlab_from_events({"username": "me"}, evs, {}, "https://gitlab.com", SINCE, UNTIL)
        self.assertEqual(g["totals"]["events"], 1)
        self.assertEqual(list(g["daily"]), ["2026-06-01"])

    def test_github_error_payload_is_an_error_source_not_a_crash(self):
        class R:
            returncode, stdout, stderr = 0, '{"errors":[{"message":"rate limited"}]}', ""
        real = yir.subprocess.run
        yir.subprocess.run = lambda *a, **k: R()
        try:
            g = yir.collect_github(SINCE, UNTIL)
        finally:
            yir.subprocess.run = real
        self.assertEqual(g["status"], "error")

    def _collect(self, *extra):
        empty = tempfile.mkdtemp()
        out = os.path.join(tempfile.mkdtemp(), "stats.json")
        yir.main(["collect", "--year", "2026", "--out", out, "--claude-dir", empty, "--cowork-dir", empty,
                  "--skip", "github", "--skip", "gitlab", "--skip", "shell"] + list(extra))
        with open(out) as fh:
            return json.load(fh)

    def test_bad_connectors_file_still_writes_stats(self):
        st = self._collect("--connectors", "/nonexistent/connectors.json")
        self.assertEqual(st["sources"]["live"]["status"], "error")
        bad = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(bad, "w") as fh:
            fh.write("{nope")
        self.assertEqual(self._collect("--connectors", bad)["sources"]["live"]["status"], "error")

    def test_absurd_timestamp_skips_one_line_not_the_source(self):
        self.assertIsNone(yir.parse_ts(9999999999999999999))
        self.assertIsNone(yir.parse_ts(-1e20))
        self.assertIsNotNone(yir.parse_ts(1780000000000))

    def test_same_second_repeats_both_count(self):
        ts = dt.datetime(2026, 3, 3, 12, tzinfo=dt.timezone.utc)
        sh = yir.shell_from_entries([(ts, "ls"), (ts, "ls")], 0, ["zsh"], SINCE, UNTIL)
        self.assertEqual(sh["totals"]["commands"], 2)
        self.assertEqual(sh["programs"], {"ls": 2})

    def test_timeout_with_options_finds_the_real_program(self):
        for cmd in ("timeout --signal=KILL 10 git push", "timeout -s KILL 5m git push",
                    "timeout -k 5 --preserve-status 30 git push", "timeout 30 git push"):
            self.assertEqual(yir.bash_programs(cmd), [("git", "push")], cmd)
        self.assertEqual(yir.bash_programs("10"), [])

    def test_connector_text_is_scrubbed(self):
        out = yir.clean_connectors({"gmail": {"label": "Gmail", "totals": {"sent": 1},
                                              "note": "counted for someone@example.com ghp_" + "x9" * 18,
                                              "top": {"labels": [{"name": "boss@corp.com", "count": 3}]}}},
                                   SINCE, UNTIL)
        text = json.dumps(out)
        self.assertNotIn("example.com", text)
        self.assertNotIn("corp.com", text)
        self.assertNotIn("ghp_", text)


class ReviewRegressionsRound2(unittest.TestCase):
    def test_wrongly_typed_connectors_never_crash_and_keys_are_safe(self):
        raw = {"x": {"totals": [1, 2], "monthly": ["2026-01"], "top": ["a"]},
               "y": {"totals": {"boss@corp.com": 3, "sent": 2}, "top": {"me@x.io": [{"name": "a", "count": 1}]}}}
        out = yir.clean_connectors(raw, SINCE, UNTIL)
        self.assertEqual(out["x"]["status"], "error")
        self.assertEqual(out["y"]["totals"], {"sent": 2})
        self.assertEqual(out["y"]["top"], {})
        self.assertNotIn("@", json.dumps(out))

    def test_atuin_without_in_window_rows_falls_back_to_history_files(self):
        d = tempfile.mkdtemp()
        import sqlite3
        db = os.path.join(d, "history.db")
        con = sqlite3.connect(db)
        con.execute("create table history (timestamp integer, command text)")
        con.execute("insert into history values (?, 'ls')", (int(dt.datetime(2025, 6, 1).timestamp() * 1e9),))
        con.commit()
        con.close()
        hist = os.path.join(d, "zsh_history")
        with open(hist, "w") as fh:
            fh.write(": %d:0;git push\n" % int(dt.datetime(2026, 6, 1, 12).timestamp()))
        sh = yir.collect_shell(SINCE, UNTIL, files=(hist,), atuin=db)
        self.assertEqual(sh["programs"], {"git": 1})

    def test_recorder_frame_schedule(self):
        spec = importlib.util.spec_from_file_location("rf", os.path.join(HERE, "record_finale.py"))
        rf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rf)
        for seed in SEEDS:
            rng = random.Random(seed)
            dur, fps = rng.choice([0, 10, 999, 26000, 28000, rng.randrange(1, 60000)]), rng.choice([1, 2, 24, 30, 60])
            t = rf.frame_times(dur, fps)
            self.assertEqual(len(t), max(1, round(dur / 1000 * fps)))
            self.assertEqual(t[-1], dur)
            self.assertEqual(t, sorted(t))
            self.assertTrue(all(0 <= x <= dur for x in t))


class ReviewRegressionsRound3(unittest.TestCase):
    def test_misbehaving_forge_is_an_error_source(self):
        real = yir.collect_gitlab
        yir.collect_gitlab = lambda since, until: int("many")
        empty, out = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "stats.json")
        try:
            yir.main(["collect", "--year", "2026", "--out", out, "--claude-dir", empty, "--cowork-dir", empty,
                      "--skip", "github", "--skip", "shell"])
            with open(out) as fh:
                st = json.load(fh)
        finally:
            yir.collect_gitlab = real
        self.assertEqual(st["sources"]["gitlab"]["status"], "error")

    _collect = ReviewRegressions._collect

    def test_history_older_than_atuin_still_counts(self):
        import sqlite3
        d = tempfile.mkdtemp()
        db = os.path.join(d, "history.db")
        con = sqlite3.connect(db)
        con.execute("create table history (timestamp integer, command text)")
        con.execute("insert into history values (?, 'ls')", (int(dt.datetime(2026, 6, 1, 12).timestamp() * 1e9),))
        con.commit()
        con.close()
        hist = os.path.join(d, "zsh_history")
        with open(hist, "w") as fh:  # one entry before atuin (counts), one after (atuin already has it)
            fh.write(": %d:0;git push\n: %d:0;ls\n" % (int(dt.datetime(2026, 1, 10, 12).timestamp()),
                                                     int(dt.datetime(2026, 6, 1, 12).timestamp())))
        sh = yir.collect_shell(SINCE, UNTIL, files=(hist,), atuin=db)
        self.assertEqual(sh["programs"], {"ls": 1, "git": 1})

    def test_connectors_shape_edges(self):
        bad = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(bad, "w") as fh:
            fh.write("[]")
        self.assertEqual(self._collect("--connectors", bad)["sources"]["live"]["status"], "error")
        out = yir.clean_connectors({"s": {"totals": {"MessagesSent": 5}, "top": {"Channels": [{"name": "a", "count": 1}]},
                                          "monthly": {"2026-01": ["x"], "2026-02": {"MessagesSent": 2}}}}, SINCE, UNTIL)
        self.assertEqual(out["s"]["totals"], {"messagessent": 5})
        self.assertEqual(list(out["s"]["top"]), ["channels"])
        self.assertEqual(out["s"]["monthly"], {"2026-02": {"messagessent": 2}})



class ReviewRegressionsRound4(unittest.TestCase):
    def _atuin_db(self, d, rows):
        import sqlite3
        db = os.path.join(d, "history.db")
        con = sqlite3.connect(db)
        con.execute("create table history (timestamp integer, command text)")
        con.executemany("insert into history values (?, ?)", rows)
        con.commit()
        con.close()
        return db

    def _hist(self, d, lines):
        hist = os.path.join(d, "zsh_history")
        with open(hist, "w") as fh:
            fh.write("".join(lines))
        return hist

    def test_atuin_bracketing_the_year_keeps_file_entries(self):
        d = tempfile.mkdtemp()
        db = self._atuin_db(d, [(int(dt.datetime(2025, 6, 1).timestamp() * 1e9), "ls"),
                                (int(dt.datetime(2027, 1, 20).timestamp() * 1e9), "ls")])
        hist = self._hist(d, [": %d:0;git push\n" % int(dt.datetime(2026, 6, 1, 12).timestamp())])
        sh = yir.collect_shell(SINCE, UNTIL, files=(hist,), atuin=db)
        self.assertEqual(sh["programs"], {"git": 1})
        self.assertEqual(sh["from"], ["zsh_history"])  # atuin added nothing to the Review Year

    def test_sub_second_atuin_copy_is_not_double_counted(self):
        d = tempfile.mkdtemp()
        sec = int(dt.datetime(2026, 6, 1, 12).timestamp())
        db = self._atuin_db(d, [(sec * 10**9 + 500_000_000, "ls")])
        hist = self._hist(d, [": %d:0;ls\n" % sec])
        sh = yir.collect_shell(SINCE, UNTIL, files=(hist,), atuin=db)
        self.assertEqual(sh["totals"]["commands"], 1)
        self.assertEqual(sh["from"], ["atuin"])

    def test_untimed_how_to_survives_an_out_of_window_atuin(self):
        d = tempfile.mkdtemp()
        db = self._atuin_db(d, [(int(dt.datetime(2025, 6, 1).timestamp() * 1e9), "ls")])
        hist = self._hist(d, ["ls\n", "git status\n"])
        sh = yir.collect_shell(SINCE, UNTIL, files=(hist,), atuin=db)
        self.assertEqual(sh["status"], "skipped")
        self.assertIn("EXTENDED_HISTORY", sh["note"])

    def test_connector_keys_are_whole_safe_names(self):
        raw = {"slack\n": {"totals": {"sent": 1}},
               "Gmail": {"totals": {"Sent\n": 2, "ghp_" + "a" * 36: 3, "xoxb-1234567890-abcdefghij": 4,
                                    "huge": 1e309, "nan": float("nan"), "Threads": 5},
                         "monthly": {"2026-01\n": {"sent": 1}, "2026-02": {"sent": float("inf")}},
                         "top": {"labels\n": [{"name": "x", "count": 1}], "xoxb-1234567890-abcdefghij":
                                 [{"name": "y", "count": 1}]}}}
        out = yir.clean_connectors(raw, SINCE, UNTIL)
        self.assertEqual(list(out), ["gmail"])
        self.assertEqual(out["gmail"]["totals"], {"threads": 5})
        self.assertEqual(out["gmail"]["monthly"], {})
        self.assertEqual(out["gmail"]["top"], {})
        json.loads(json.dumps(out, allow_nan=False))

    def test_secret_and_duplicate_connector_names(self):
        raw = {"ghp_" + "a" * 36: {"totals": {"sent": 1}}, "Slack": {"totals": {"a": 1}}, "slack": {"totals": {"b": 2}},
               "gmail": {"totals": {"AKIAIOSFODNN7EXAMPLE": 1, "sent": 2}}}
        out = yir.clean_connectors(raw, SINCE, UNTIL)
        self.assertEqual(sorted(out), ["gmail", "slack"])
        self.assertEqual(out["slack"]["totals"], {"a": 1})
        self.assertEqual(out["gmail"]["totals"], {"sent": 2})

    def test_missing_connectors_path_stays_out_of_the_stats_file(self):
        empty, tmp = tempfile.mkdtemp(), tempfile.mkdtemp()
        out, path = os.path.join(tmp, "stats.json"), os.path.join(tmp, "xyz-private", "c.json")
        yir.main(["collect", "--year", "2026", "--out", out, "--claude-dir", empty, "--cowork-dir", empty,
                  "--skip", "github", "--skip", "gitlab", "--skip", "shell", "--connectors", path])
        with open(out) as fh:
            st = json.load(fh)
        self.assertEqual(st["sources"]["live"]["status"], "error")
        self.assertNotIn("xyz-private", json.dumps(st))

    def test_error_notes_are_scrubbed_and_junk_files_are_errors(self):
        empty, tmp = tempfile.mkdtemp(), tempfile.mkdtemp()
        out = os.path.join(tmp, "stats.json")
        junk = os.path.join(tmp, "connectors.json")
        with open(junk, "w") as fh:
            json.dump({"slack": [1, 2]}, fh)
        for path, want in ((os.path.join(os.path.expanduser("~"), "no-such-dir", "c.json"), "connectors file"),
                           (junk, "shape")):
            yir.main(["collect", "--year", "2026", "--out", out, "--claude-dir", empty, "--cowork-dir", empty,
                      "--skip", "github", "--skip", "gitlab", "--skip", "shell", "--connectors", path])
            with open(out) as fh:
                st = json.load(fh)
            self.assertEqual(st["sources"]["live"]["status"], "error")
            self.assertIn(want, st["sources"]["live"]["note"])
            self.assertNotIn(os.path.expanduser("~"), json.dumps(st["sources"]))

    def test_purity_check_handles_zero_duration_and_flags_impure_seek(self):
        spec = importlib.util.spec_from_file_location("rf", os.path.join(HERE, "record_finale.py"))
        rf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rf)

        class Page:
            def __init__(self, pure):
                self.pure, self.ms, self.calls = pure, 0, 0

            def evaluate(self, _js, ms):
                self.ms, self.calls = ms, self.calls + 1

            def screenshot(self, type):
                return ("%d" % (self.ms if self.pure else self.ms + self.calls)).encode()

        self.assertEqual(rf.check_purity(Page(True), 0), [])
        self.assertEqual(rf.check_purity(Page(True), 28000), [])
        self.assertTrue(rf.check_purity(Page(False), 28000))



class RetentionSpan(unittest.TestCase):
    def test_stragglers_do_not_stretch_the_rate_after_retention_is_raised(self):
        root, cfg = tempfile.mkdtemp(), tempfile.mkdtemp()
        settings = os.path.join(cfg, "settings.json")
        with open(settings, "w") as fh:
            json.dump({"cleanupPeriodDays": 400}, fh)
        today = dt.date(2026, 12, 7)

        def put(name, size, day):
            path = os.path.join(root, "p", name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(b"x" * size)
            t = dt.datetime.combine(day, dt.time(12)).timestamp()
            os.utime(path, (t, t))

        put(".session-aliases", 10, dt.date(2026, 5, 6))  # survives pruning, months older than any transcript
        for i in range(30):
            put("s%d.jsonl" % i, 1000, today - dt.timedelta(days=i))
        info = yir.retention_info(root, today=today, target_days=400, user_settings=settings, managed=())
        self.assertEqual(info["on_disk"]["days_on_disk"], 30)
        self.assertEqual(info["avg_bytes_per_day"], 1000)
        self.assertEqual(info["projected_suggested_bytes"]["avg"], 400 * 1000)

    def test_no_transcripts_and_future_mtimes_do_not_break_the_report(self):
        root, cfg = tempfile.mkdtemp(), tempfile.mkdtemp()
        settings = os.path.join(cfg, "settings.json")
        today = dt.date(2026, 12, 7)
        notes = os.path.join(root, "p", ".session-aliases")
        os.makedirs(os.path.dirname(notes))
        with open(notes, "wb") as fh:
            fh.write(b"x" * 50)
        t = dt.datetime.combine(today, dt.time(12)).timestamp()
        os.utime(notes, (t, t))
        info = yir.retention_info(root, today=today, user_settings=settings, managed=())  # no transcripts yet
        self.assertEqual(info["on_disk"]["bytes_on_disk"], 0)
        self.assertEqual(info["projected_suggested_bytes"], {"avg": 0, "recent": 0})
        path = os.path.join(root, "p", "s.jsonl")
        with open(path, "wb") as fh:
            fh.write(b"x" * 500)
        t = dt.datetime(2027, 1, 1, 12).timestamp()  # restored with a future mtime
        os.utime(path, (t, t))
        info = yir.retention_info(root, today=today, user_settings=settings, managed=())
        self.assertEqual(info["on_disk"]["days_on_disk"], 1)  # counted as today's bytes, nothing invented
        self.assertEqual(info["on_disk"]["bytes_on_disk"], 550)

    def test_project_storage_folds_future_days_into_today(self):
        today = dt.date(2026, 12, 7)
        p = yir.project_storage({dt.date(2027, 1, 1): 500, today: 500}, today, 400)
        self.assertEqual((p["days_on_disk"], p["bytes_on_disk"], p["avg_bytes_per_day"]), (1, 1000, 1000))

    def test_zero_retention_projects_nothing(self):
        root, cfg = tempfile.mkdtemp(), tempfile.mkdtemp()
        settings = os.path.join(cfg, "settings.json")
        with open(settings, "w") as fh:
            json.dump({"cleanupPeriodDays": 0}, fh)
        path = os.path.join(root, "p", "s.jsonl")
        os.makedirs(os.path.dirname(path))
        with open(path, "wb") as fh:
            fh.write(b"x" * 500)
        t = dt.datetime(2026, 9, 1, 12).timestamp()
        os.utime(path, (t, t))
        info = yir.retention_info(root, today=dt.date(2026, 12, 7), user_settings=settings, managed=())
        self.assertEqual(info["projected_suggested_bytes"], {"avg": 0, "recent": 0})


if __name__ == "__main__":
    unittest.main()
