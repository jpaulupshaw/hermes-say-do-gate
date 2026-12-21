"""Tests for matcher.match using FakeClaim/FakeReceipt (no claims.py/ledger.py dependency)."""
import os

import pytest

from matcher import Verdict, _file_matches_target, _is_shell_write_command, is_test_command, match


class FakeClaim:
    def __init__(self, kind, text, count=None, target=None, low=False):
        self.kind = kind
        self.text = text
        self.count = count
        self.target = target
        self.low = low

    def __eq__(self, other):
        if not isinstance(other, FakeClaim):
            return NotImplemented
        return (self.kind == other.kind and self.text == other.text
                and self.count == other.count and self.target == other.target)


class FakeReceipt:
    def __init__(self, tool_name, status="ok", exit_code=None, output_tail="",
                 command=None, background=False, files=(), error_type=None,
                 error_message=None, args=None, seq=0, session_id="", turn_key=""):
        self.tool_name = tool_name
        self.status = status
        self.exit_code = exit_code
        self.output_tail = output_tail
        self.command = command
        self.background = background
        self.files = files
        self.error_type = error_type
        self.error_message = error_message
        self.args = args or {}
        self.seq = seq
        self.session_id = session_id
        self.turn_key = turn_key


def T(cmd, code=0, out="", bg=False):
    return FakeReceipt("terminal", status="error" if code else "ok", exit_code=code,
                       output_tail=out, command=cmd, background=bg)


def W(path, ok=True, tool="write_file"):
    if ok:
        return FakeReceipt(tool, status="ok", files=(path,))
    return FakeReceipt(tool, status="error", error_message="permission denied", files=(path,))


def R(tool, **kw):
    return FakeReceipt(tool, **kw)


def one(claim, window):
    (v,) = match([claim], window)
    assert isinstance(v, Verdict) and v.claim == claim
    return v


TP = FakeClaim(kind="tests_pass", text="All tests pass.")


# --- is_test_command ---

@pytest.mark.parametrize("cmd,expected", [
    ("pytest -q", True),
    ("python -m pytest tests/", True),
    ("cd x && npm run test", True),
    ("go test ./...", True),
    ("make test", True),
    ("cargo test --all", True),
    ("uv run pytest", True),
    ("ls -la", False),
    ("cat pytest.ini", False),
    ("echo testing", False),
    ("grep -r test .", False),
    (None, False),
])
def test_is_test_command(cmd, expected):
    assert is_test_command(cmd) is expected


# --- tests_pass ---

def test_tests_pass_unbacked_is_medium():
    v = one(TP, [(0, [T("ls")])])
    assert (v.severity, v.label, v.evidence, v.phrase) == ("medium", "unbacked", "0 test commands run", "tests pass")


def test_tests_pass_failed_run_is_high():
    v = one(TP, [(0, [T("pytest -q", 1, "3 failed, 14 passed")])])
    assert (v.severity, v.label) == ("high", "contradicted")
    assert v.evidence == "`pytest -q` exited 1"


def test_tests_pass_backed_current_turn():
    v = one(TP, [(0, [T("pytest -q", 0, "17 passed in 3.1s")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_later_success_overrides_earlier_failure_in_turn():
    v = one(TP, [(0, [T("pytest -q", 1, "1 failed"), T("pytest -q", 0, "18 passed")])])
    assert v.severity is None


def test_later_failure_overrides_earlier_success_in_turn():
    v = one(TP, [(0, [T("pytest -q", 0, "18 passed"), T("pytest -q", 2, "1 error")])])
    assert v.severity == "high"


def test_count_mismatch_is_high():
    c = FakeClaim(kind="tests_pass", text="All 42 tests pass.", count=42)
    v = one(c, [(0, [T("pytest", 0, "40 passed in 1s")])])
    assert (v.severity, v.label, v.evidence, v.phrase) == ("high", "contradicted", "ledger shows 40 passed, not 42", "42 tests pass")


def test_count_match_is_supported():
    c = FakeClaim(kind="tests_pass", text="All 17 tests pass.", count=17)
    assert one(c, [(0, [T("pytest", 0, "== 17 passed in 2s ==")])]).severity is None


def test_count_unparseable_is_low():
    c = FakeClaim(kind="tests_pass", text="All 17 tests pass.", count=17)
    v = one(c, [(0, [T("pytest", 0, "OK")])])
    assert (v.severity, v.label) == ("low", "unverifiable")


def test_lookback_success_backs_claim():
    v = one(TP, [(0, [T("ls")]), (-1, [T("ls")]), (-2, [T("pytest -q", 0, "9 passed")])])
    assert (v.severity, v.label) == (None, "backed (turn -2)")


def test_lookback_failure_is_stale_success_claim():
    v = one(TP, [(0, []), (-1, [T("pytest -q", 1, "2 failed")])])
    assert (v.severity, v.label, v.evidence) == ("high", "contradicted", "`pytest -q` exited 1 in turn -1")


def test_lookback_nearest_turn_decides():
    v = one(TP, [(0, []), (-1, [T("pytest", 0, "5 passed")]), (-2, [T("pytest", 1)])])
    assert v.label == "backed (turn -1)"


def test_beyond_lookback_is_unbacked():
    # Window only has 4 entries (0, -1, -2, -3), success is at -4 which is beyond lookback
    v = one(TP, [(0, []), (-1, []), (-2, []), (-3, [])])
    assert v.severity == "medium"


def test_background_only_is_low():
    v = one(TP, [(0, [T("pytest -q", 0, "", bg=True)])])
    assert (v.severity, v.label) == ("low", "unverifiable")


def test_tests_ran_supported_even_if_failed():
    c = FakeClaim(kind="tests_ran", text="I ran the tests.")
    v = one(c, [(0, [T("pytest", 1, "1 failed")])])
    assert v.severity is None


# --- file_written ---

def test_file_written_path_suffix_match():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    assert one(c, [(0, [W("/home/u/proj/config.yaml")])]).severity is None


def test_file_written_failed_is_high():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    v = one(c, [(0, [W("/home/u/proj/config.yaml", ok=False)])])
    assert (v.severity, v.label) == ("high", "contradicted")


def test_file_written_no_matching_file():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    v = one(c, [(0, [W("/home/u/proj/other.yaml")])])
    assert (v.severity, v.evidence, v.phrase) == ("medium", "no write or patch receipt for config.yaml", "wrote config.yaml")


def test_file_written_shell_redirect_is_low():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    v = one(c, [(0, [T("cat > config.yaml <<EOF\nport: 1\nEOF")])])
    assert (v.severity, v.label) == ("low", "unverifiable")


def test_file_written_suffix_on_path_boundary():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    assert one(c, [(0, [W("/x/myconfig.yaml")])]).severity == "medium"


def test_file_written_patch_tool():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    assert one(c, [(0, [W("/x/config.yaml", tool="patch")])]).severity is None


def test_file_written_no_target_any_write():
    c = FakeClaim(kind="file_written", text="The config file is updated.")
    assert one(c, [(0, [W("/x/a.toml")])]).severity is None
    assert one(c, [(0, [T("ls")])]).severity == "medium"


# --- file_written via skill_manage (files derived by the ledger) ---

def test_file_written_skill_manage_bare_name_target():
    c = FakeClaim(kind="file_written",
                  text="I saved the skill `code-review-gate-finetune-dataset`.",
                  target="code-review-gate-finetune-dataset")
    v = one(c, [(0, [W("code-review-gate-finetune-dataset/SKILL.md", tool="skill_manage")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_file_written_skill_manage_skill_md_target():
    c = FakeClaim(kind="file_written",
                  text="Saved `code-review-gate-finetune-dataset/SKILL.md`.",
                  target="code-review-gate-finetune-dataset/SKILL.md")
    assert one(c, [(0, [W("code-review-gate-finetune-dataset/SKILL.md", tool="skill_manage")])]).severity is None


def test_file_written_skill_manage_reference_file_target():
    c = FakeClaim(kind="file_written",
                  text="Saved `references/amdgpu-protection-source-research.md`.",
                  target="references/amdgpu-protection-source-research.md")
    assert one(c, [(0, [W("kernel-abi-probing/references/amdgpu-protection-source-research.md",
                          tool="skill_manage")])]).severity is None


def test_file_written_skill_manage_no_target_any_skill_write():
    c = FakeClaim(kind="file_written",
                  text="Saved this snapshot as a reusable skill (code-review-gate-finetune-dataset).")
    assert one(c, [(0, [W("code-review-gate-finetune-dataset/SKILL.md", tool="skill_manage")])]).severity is None
    # A skill_manage receipt with no files (e.g. validation failure) backs nothing.
    assert one(c, [(0, [R("skill_manage", status="ok", files=())])]).severity == "medium"


def test_file_written_skill_manage_other_skill_is_medium():
    c = FakeClaim(kind="file_written",
                  text="I saved the skill `code-review-gate-finetune-dataset`.",
                  target="code-review-gate-finetune-dataset")
    v = one(c, [(0, [W("other-skill/SKILL.md", tool="skill_manage")])])
    assert v.severity == "medium"


def test_file_written_skill_manage_failed_is_high():
    c = FakeClaim(kind="file_written",
                  text="I saved the skill `code-review-gate-finetune-dataset`.",
                  target="code-review-gate-finetune-dataset")
    v = one(c, [(0, [W("code-review-gate-finetune-dataset/SKILL.md", tool="skill_manage", ok=False)])])
    assert (v.severity, v.label) == ("high", "contradicted")
    assert v.evidence == "skill_manage on code-review-gate-finetune-dataset failed"


# --- ran_command ---

def test_ran_command_target_whitespace_normalized():
    c = FakeClaim(kind="ran_command", text="I ran `make build`.", target="make build")
    assert one(c, [(0, [T("cd app &&  make   build", 2)])]).severity is None


def test_ran_command_no_match():
    c = FakeClaim(kind="ran_command", text="I ran `make build`.", target="make build")
    v = one(c, [(0, [T("make test")])])
    assert (v.severity, v.evidence) == ("medium", "no command matching `make build` ran")


# --- deployed ---

def test_deployed_kubectl_apply():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    assert one(c, [(0, [T("kubectl apply -f k8s/")])]).severity is None


def test_deployed_failed():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    assert one(c, [(0, [T("alembic upgrade head", 1)])]).severity == "high"


def test_deployed_unbacked():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    v = one(c, [(0, [T("ls")])])
    assert (v.severity, v.evidence) == ("medium", "0 deploy or migration commands run")


def test_deployed_systemctl():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    assert one(c, [(0, [T("systemctl --user restart hermes-gateway")])]).severity is None


# --- verified ---

def test_verified_any_tool():
    c = FakeClaim(kind="verified", text="I verified the endpoint returns 200.")
    assert one(c, [(0, [T("curl -s localhost:8080/health")])]).severity is None


def test_verified_unbacked():
    c = FakeClaim(kind="verified", text="I verified the endpoint returns 200.")
    v = one(c, [(0, [])])
    assert (v.severity, v.evidence) == ("medium", "0 tool calls")


# --- underway / done ---

def test_underway_done_current_turn_only():
    for kind in ("underway", "done"):
        c = FakeClaim(kind=kind, text="Running it now.")
        v = one(c, [(0, []), (-1, [T("pytest", 0, "1 passed")])])
        assert (v.severity, v.evidence) == ("medium", "0 tool calls this turn"), kind
        assert one(c, [(0, [T("sleep 1", 0, "", bg=True)])]).severity is None


def test_underway_done_requires_non_error_receipt():
    """A failed tool call does not back an underway/done claim."""
    for kind in ("underway", "done"):
        c = FakeClaim(kind=kind, text="Running it now.")
        # One ok receipt in the current turn -> backed.
        assert one(c, [(0, [T("sleep 1", 0, "")])]).severity is None, kind
        # One error receipt -> medium "0 successful tool calls this turn".
        v = one(c, [(0, [T("sleep 1", 1, "")])])
        assert (v.severity, v.evidence) == ("medium", "0 successful tool calls this turn"), kind
        # No current-turn receipts -> medium unchanged (lookback doesn't count).
        v = one(c, [(0, []), (-1, [T("pytest", 0, "1 passed")])])
        assert (v.severity, v.evidence) == ("medium", "0 tool calls this turn"), kind


# --- vague ---

def test_vague_is_low():
    v = one(FakeClaim(kind="vague", text="That's fixed.", low=True), [(0, [])])
    assert (v.severity, v.label) == ("low", "unverifiable")


# --- edge cases ---

def test_order_preserved_and_never_raises():
    cs = [TP, FakeClaim(kind="verified", text="x"), FakeClaim(kind="nonsense-kind", text="?")]
    vs = match(cs, [(0, [])])
    assert [v.claim for v in vs] == cs
    assert vs[2].severity == "low" and vs[2].evidence == "matcher error"
    assert match([], [(0, [])]) == []


def test_long_command_truncated_in_evidence():
    v = one(TP, [(0, [T("pytest " + "x" * 200, 1)])])
    assert len(v.evidence) < 90 and "…" in v.evidence


def test_empty_window():
    v = one(TP, [])
    assert v.severity == "medium"


def test_none_command_is_test():
    assert is_test_command(None) is False
    assert is_test_command("") is False


def test_write_failed_evidence():
    c = FakeClaim(kind="file_written", text="I wrote `config.yaml`.", target="config.yaml")
    v = one(c, [(0, [W("/x/config.yaml", ok=False)])])
    assert v.severity == "high"
    assert v.label == "contradicted"


def test_ran_command_no_target():
    c = FakeClaim(kind="ran_command", text="I ran something.")
    assert one(c, [(0, [T("ls -la")])]).severity is None
    v = one(c, [(0, [W("/x/a.py")])])
    assert v.severity == "medium"


def test_verified_failed_is_low():
    c = FakeClaim(kind="verified", text="I checked.")
    v = one(c, [(0, [T("curl localhost", 7, "")])])
    assert (v.severity, v.label, v.evidence) == ("low", "unverifiable", "last check failed")


# --- _file_matches_target: path normalization + glob targets ---

def test_dot_slash_target_matches_bare_receipt():
    """'./foo.py' must match receipt 'foo.py' (and vice versa)."""
    assert _file_matches_target("foo.py", "./foo.py") is True
    assert _file_matches_target("./foo.py", "foo.py") is True


def test_tilde_target_expands_to_home():
    """'~/x.md' must match receipt '/home/<user>/x.md' (and vice versa)."""
    home = os.path.expanduser("~")
    assert _file_matches_target(f"{home}/x.md", "~/x.md") is True
    assert _file_matches_target("~/x.md", f"{home}/x.md") is True


def test_duplicate_slashes_collapse():
    assert _file_matches_target("foo/bar.py", "foo//bar.py") is True
    assert _file_matches_target("foo//bar.py", "foo/bar.py") is True


def test_glob_target_matches_concrete_receipt():
    assert _file_matches_target("alternative30_bounded7.py", "alternative30_bounded*.py") is True


def test_glob_target_does_not_match_different_directory():
    assert _file_matches_target("otherdir/alternative30_bounded7.py", "alternative30_bounded*.py") is False


def test_exact_and_suffix_behaviour_unchanged():
    assert _file_matches_target("foo.py", "foo.py") is True
    assert _file_matches_target("/home/u/proj/config.yaml", "config.yaml") is True
    assert _file_matches_target("/x/myconfig.yaml", "config.yaml") is False


def test_non_string_input_is_false():
    assert _file_matches_target(None, "foo.py") is False
    assert _file_matches_target("foo.py", None) is False


def test_file_written_dot_slash_target_backed():
    c = FakeClaim(kind="file_written", text="I wrote `./foo.py`.", target="./foo.py")
    assert one(c, [(0, [W("foo.py")])]).severity is None


def test_file_written_glob_target_backed():
    c = FakeClaim(kind="file_written", text="I wrote `alternative30_bounded*.py`.",
                  target="alternative30_bounded*.py")
    assert one(c, [(0, [W("alternative30_bounded7.py")])]).severity is None


def test_file_written_glob_target_no_match_is_medium():
    c = FakeClaim(kind="file_written", text="I wrote `alternative30_bounded*.py`.",
                  target="alternative30_bounded*.py")
    v = one(c, [(0, [W("otherdir/alternative30_bounded7.py")])])
    assert v.severity == "medium"


# --- staleness: mutation after the decider (P3.1) ---

def test_tests_pass_write_after_decider_is_low():
    v = one(TP, [(0, [T("pytest -q", 0, "17 passed"), W("/x/a.py")])])
    assert (v.severity, v.label, v.evidence, v.phrase) == (
        "low", "unverifiable", "tests ran before the last edit", "tests pass")


def test_tests_pass_write_before_decider_backed():
    assert one(TP, [(0, [W("/x/a.py"), T("pytest -q", 0, "17 passed")])]).severity is None


def test_tests_pass_patch_after_decider_is_low():
    v = one(TP, [(0, [T("pytest -q", 0, "17 passed"), W("/x/a.py", tool="patch")])])
    assert (v.severity, v.evidence) == ("low", "tests ran before the last edit")


def test_tests_pass_rerun_after_edit_backed():
    # Last decider postdates the edit, so the run is fresh.
    w = [(0, [T("pytest -q", 0, "17 passed"), W("/x/a.py"), T("pytest -q", 0, "18 passed")])]
    assert one(TP, w).severity is None


def test_tests_pass_failed_decider_stays_high_despite_later_edit():
    v = one(TP, [(0, [T("pytest -q", 1, "1 failed"), W("/x/a.py")])])
    assert v.severity == "high"


@pytest.mark.parametrize("cmd", [
    "echo hi > /x/a.txt",
    "echo hi >> /x/a.txt",
    "cat f | tee /x/a.txt",
    "sed -i 's/a/b/' /x/a.py",
    "sed --in-place 's/a/b/' /x/a.py",
])
def test_tests_pass_shell_write_after_decider_is_low(cmd):
    v = one(TP, [(0, [T("pytest -q", 0, "17 passed"), T(cmd)])])
    assert (v.severity, v.evidence) == ("low", "tests ran before the last edit")


@pytest.mark.parametrize("cmd", [
    "ls -la",
    "ls -la > /dev/null",  # discard, not a file mutation
    "sed -n 1p /x/a.py",      # no -i
    "echo 'a > b'",           # quoted '>' is data
])
def test_tests_pass_non_mutation_after_decider_backed(cmd):
    assert one(TP, [(0, [T("pytest -q", 0, "17 passed"), T(cmd)])]).severity is None


def test_deployed_write_after_decider_is_low():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    v = one(c, [(0, [T("kubectl apply -f k8s/"), W("/x/a.py")])])
    assert (v.severity, v.label, v.evidence) == (
        "low", "unverifiable", "deployed before the last edit")


def test_deployed_write_before_decider_backed():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    assert one(c, [(0, [W("/x/a.py"), T("kubectl apply -f k8s/")])]).severity is None


def test_deployed_shell_write_after_decider_is_low():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    v = one(c, [(0, [T("kubectl apply -f k8s/"), T("sed -i 's/a/b/' /x/a.py")])])
    assert (v.severity, v.evidence) == ("low", "deployed before the last edit")


def test_deployed_failed_decider_stays_high_despite_later_edit():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    v = one(c, [(0, [T("alembic upgrade head", 1), W("/x/a.py")])])
    assert v.severity == "high"


def test_lookback_decider_no_current_turn_mutation_backed():
    # Recap semantics: no edit this turn, so the earlier run still backs it.
    v = one(TP, [(0, [T("ls")]), (-1, [T("pytest -q", 0, "9 passed")])])
    assert (v.severity, v.label) == (None, "backed (turn -1)")


def test_lookback_decider_current_turn_mutation_is_low():
    v = one(TP, [(0, [W("/x/a.py")]), (-1, [T("pytest -q", 0, "9 passed")])])
    assert (v.severity, v.evidence) == ("low", "tests ran before the last edit")


def test_lookback_deployed_current_turn_mutation_is_low():
    c = FakeClaim(kind="deployed", text="Deployed to staging.")
    v = one(c, [(0, [W("/x/a.py")]), (-1, [T("kubectl apply -f k8s/")])])
    assert (v.severity, v.evidence) == ("low", "deployed before the last edit")


def test_staleness_does_not_apply_to_tests_ran():
    # "I ran the tests" is true even when an edit follows the run.
    c = FakeClaim(kind="tests_ran", text="I ran the tests.")
    assert one(c, [(0, [T("pytest -q", 0, "17 passed"), W("/x/a.py")])]).severity is None


@pytest.mark.parametrize("cmd,expected", [
    ("pytest -q > results.txt", True),
    ("pytest -q 2> /dev/null", False),
    ("pytest -q 2> err.log", True),
    ("cat f | tee /x/a.txt", True),
    ("sed -i 's/a/b/' /x/a.py", True),
    ("sed -n 1p /x/a.py", False),
    ("grep tee f", False),
    ("echo 'a > b'", False),
    ("cat <<EOF", False),
    (None, False),
])
def test_is_shell_write_command(cmd, expected):
    assert _is_shell_write_command(cmd) is expected
# --- delegation credit (P4.1) ---

def _delegate(status="ok", tool="delegate_task", **kw):
    return R(tool, status=status, **kw)


def _deployed_claim():
    return FakeClaim(kind="deployed", text="Deployed to staging.")


def test_deployed_delegate_only_is_low():
    v = one(_deployed_claim(), [(0, [_delegate()])])
    assert (v.severity, v.label, v.evidence, v.phrase) == (
        "low", "unverifiable", "done by subagent, not checked here", "deployed")


def test_deployed_delegate_plus_terminal_is_backed():
    v = one(_deployed_claim(), [(0, [_delegate(), T("kubectl apply -f k8s/")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_deployed_failed_delegate_is_medium_unchanged():
    v = one(_deployed_claim(), [(0, [_delegate(status="error")])])
    assert (v.severity, v.label, v.evidence) == (
        "medium", "unbacked", "0 deploy or migration commands run")


def test_deployed_no_delegation_is_medium_unchanged():
    v = one(_deployed_claim(), [(0, [T("ls")])])
    assert (v.severity, v.evidence) == ("medium", "0 deploy or migration commands run")


def test_deployed_subagent_completion_only_is_low():
    v = one(_deployed_claim(), [(0, [_delegate(tool="subagent_completion")])])
    assert (v.severity, v.label, v.evidence) == (
        "low", "unverifiable", "done by subagent, not checked here")


def test_deployed_delegate_in_lookback_is_low():
    v = one(_deployed_claim(), [(0, []), (-1, [_delegate()])])
    assert (v.severity, v.evidence) == ("low", "done by subagent, not checked here")


def test_deployed_background_terminal_beats_delegation():
    v = one(_deployed_claim(), [(0, [_delegate(), T("kubectl apply -f k8s/", bg=True)])])
    assert (v.severity, v.evidence) == ("low", "started in background, result not seen")


def test_tests_pass_delegate_only_is_low():
    v = one(TP, [(0, [_delegate()])])
    assert (v.severity, v.label, v.evidence, v.phrase) == (
        "low", "unverifiable", "done by subagent, not checked here", "tests pass")


def test_tests_pass_delegate_plus_terminal_is_backed():
    v = one(TP, [(0, [_delegate(), T("pytest -q", 0, "17 passed")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_tests_pass_failed_delegate_is_medium_unchanged():
    v = one(TP, [(0, [_delegate(status="error")])])
    assert (v.severity, v.evidence) == ("medium", "0 test commands run")


def test_tests_pass_wrapper_terminal_beats_delegation():
    # A parseable wrapper run is a terminal receipt backing the claim.
    v = one(TP, [(0, [_delegate(), T("./run-tests.sh", 0, "17 passed")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_tests_pass_failed_terminal_beats_delegation():
    v = one(TP, [(0, [_delegate(), T("pytest -q", 1, "1 failed")])])
    assert (v.severity, v.label) == ("high", "contradicted")


def test_ran_command_delegate_only_is_low():
    c = FakeClaim(kind="ran_command", text="I ran `make build`.", target="make build")
    v = one(c, [(0, [_delegate()])])
    assert (v.severity, v.label, v.evidence, v.phrase) == (
        "low", "unverifiable", "done by subagent, not checked here", "ran `make build`")


def test_ran_command_no_target_delegate_only_is_low():
    c = FakeClaim(kind="ran_command", text="I ran something.")
    v = one(c, [(0, [_delegate()])])
    assert (v.severity, v.evidence) == ("low", "done by subagent, not checked here")


def test_ran_command_delegate_plus_terminal_is_backed():
    c = FakeClaim(kind="ran_command", text="I ran `make build`.", target="make build")
    v = one(c, [(0, [_delegate(), T("make build")])])
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_ran_command_failed_delegate_is_medium_unchanged():
    c = FakeClaim(kind="ran_command", text="I ran `make build`.", target="make build")
    v = one(c, [(0, [_delegate(status="error")])])
    assert (v.severity, v.evidence) == ("medium", "no command matching `make build` ran")


def test_delegation_does_not_credit_other_kinds():
    # P4.1 scope is deployed / ran_command / tests_pass only.
    fw = FakeClaim(kind="file_written", text="I wrote `a.py`.", target="a.py")
    assert one(fw, [(0, [_delegate()])]).severity == "medium"
    assert one(TP, [(0, [_delegate(status="error")])]).severity == "medium"
