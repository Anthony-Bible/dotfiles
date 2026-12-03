#!/usr/bin/env bats

SCRIPT="$BATS_TEST_DIRNAME/../claude-deeplink.sh"

setup() {
	FAKE_BIN="$BATS_TEST_TMPDIR/bin"
	mkdir -p "$FAKE_BIN"
	export CLAUDE_ARGS_LOG="$BATS_TEST_TMPDIR/claude-args"
	export CLAUDE_STDIN_LOG="$BATS_TEST_TMPDIR/claude-stdin"
	export PATH="$FAKE_BIN:$PATH"
}

fake_claude() { # body of the fake claude's stdout logic
	cat >"$FAKE_BIN/claude" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$@" >"\$CLAUDE_ARGS_LOG"
cat >"\$CLAUDE_STDIN_LOG"
$1
EOF
	chmod +x "$FAKE_BIN/claude"
}

@test "prompt is rewritten by claude before being encoded" {
	fake_claude 'printf "better prompt\n"'
	run "$SCRIPT" -p "fix it"
	[ "$status" -eq 0 ]
	[ "${lines[-1]}" = "claude-cli://open?q=better%20prompt" ]
}

@test "original prompt is sent to claude on stdin using haiku in print mode" {
	fake_claude 'printf "x"'
	run "$SCRIPT" -p "fix the deploy"
	[ "$(cat "$CLAUDE_STDIN_LOG")" = "fix the deploy" ]
	grep -qx -- "-p" "$CLAUDE_ARGS_LOG"
	grep -qx -- "--model" "$CLAUDE_ARGS_LOG"
	grep -qx -- "haiku" "$CLAUDE_ARGS_LOG"
}

@test "--raw skips claude and encodes the prompt as given" {
	fake_claude 'printf "should not be used"'
	run "$SCRIPT" -p --raw "fix it"
	[ "$status" -eq 0 ]
	[ "${lines[-1]}" = "claude-cli://open?q=fix%20it" ]
	[ ! -e "$CLAUDE_ARGS_LOG" ]
}

@test "empty prompt never calls claude" {
	fake_claude 'printf "x"'
	run "$SCRIPT" -p
	[ "${lines[-1]}" = "claude-cli://open" ]
	[ ! -e "$CLAUDE_ARGS_LOG" ]
}

@test "falls back to the original prompt when claude fails" {
	fake_claude 'exit 1'
	run "$SCRIPT" -p "fix it"
	[ "$status" -eq 0 ]
	[ "${lines[-1]}" = "claude-cli://open?q=fix%20it" ]
}

@test "falls back to the original prompt when claude prints nothing" {
	fake_claude 'printf "   \n"'
	run "$SCRIPT" -p "fix it"
	[ "${lines[-1]}" = "claude-cli://open?q=fix%20it" ]
}

@test "falls back when the rewrite exceeds the 5000 char limit" {
	fake_claude 'head -c 5001 /dev/zero | tr "\0" a'
	run "$SCRIPT" -p "fix it"
	[ "$status" -eq 0 ]
	[ "${lines[-1]}" = "claude-cli://open?q=fix%20it" ]
}

@test "falls back when claude is not installed" {
	PATH="/usr/bin:/bin" run "$SCRIPT" -p "fix it"
	[ "$status" -eq 0 ]
	[ "${lines[-1]}" = "claude-cli://open?q=fix%20it" ]
}

@test "multi-line rewrite keeps its newlines encoded" {
	fake_claude 'printf "line one\nline two\n"'
	run "$SCRIPT" -p "fix it"
	[ "${lines[-1]}" = "claude-cli://open?q=line%20one%0Aline%20two" ]
}

@test "claude runs outside the caller's directory with no settings loaded" {
	fake_claude 'printf "%s" "$PWD" >"$CLAUDE_STDIN_LOG.pwd"; printf "x"'
	cd "$BATS_TEST_TMPDIR"
	run "$SCRIPT" -p "fix it"
	[ "$(cat "$CLAUDE_STDIN_LOG.pwd")" != "$BATS_TEST_TMPDIR" ]
	grep -qx -- "--setting-sources" "$CLAUDE_ARGS_LOG"
}
