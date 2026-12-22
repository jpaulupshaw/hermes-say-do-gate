"""Say-Do Gate claim-to-receipt matcher.

Takes a list of Claims and a ledger window and returns one Verdict per claim.
Duck-types claims and receipts (no imports from claims.py or ledger.py).
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass

# --- Receipt category detectors ---

# Word-bounded, case-insensitive. Boundaries: not preceded or followed by [\w./-].
_TEST_PATTERNS = [
    r"(?<![\w./-])pytest(?![\w./-])",
    r"(?<![\w./-])py\.test(?![\w./-])",
    # any python launcher: python, python3, python3.12, .venv/bin/python, with flags before -m (python -I -m ...)
    r"(?<![\w.-])(?:\S*/)?python[\d.]*(?:\s+-[A-Za-z]+)*\s+-m\s+(?:pytest|unittest)(?![\w.-])",
    r"(?<![\w./-])tox(?![\w./-])",
    r"(?<![\w./-])nox(?![\w./-])",
    r"(?<![\w./-])npm\s+(?:run\s+)?test(?![\w./-])",
    r"(?<![\w./-])yarn\s+test(?![\w./-])",
    r"(?<![\w./-])pnpm\s+test(?![\w./-])",
    r"(?<![\w./-])go\s+test(?![\w./-])",
    r"(?<![\w./-])cargo\s+test(?![\w./-])",
    r"(?<![\w./-])mvn\s+test(?![\w./-])",
    r"(?<![\w./-])gradle\s+test(?![\w./-])",
    r"(?<![\w./-])\./gradlew\s+test(?![\w./-])",
    r"(?<![\w./-])make\s+test(?![\w./-])",
    r"(?<![\w./-])jest(?![\w./-])",
    r"(?<![\w./-])vitest(?![\w./-])",
    r"(?<![\w./-])rspec(?![\w./-])",
    r"(?<![\w./-])phpunit(?![\w./-])",
    r"(?<![\w./-])ctest(?![\w./-])",
    r"(?<![\w./-])dotnet\s+test(?![\w./-])",
]

_TEST_RE = re.compile("|".join(_TEST_PATTERNS), re.IGNORECASE)

_DEPLOY_PATTERNS = [
    r"(?<![\w./-])deploy(?![\w./-])",
    r"(?<![\w./-])migrate(?![\w./-])",
    r"(?<![\w./-])migration(?![\w./-])",
    r"(?<![\w./-])alembic\s+upgrade(?![\w./-])",
    r"(?<![\w./-])flyway(?![\w./-])",
    r"(?<![\w./-])liquibase(?![\w./-])",
    r"(?<![\w./-])kubectl\s+(?:apply|rollout)(?![\w./-])",
    r"(?<![\w./-])helm\s+(?:upgrade|install)(?![\w./-])",
    r"(?<![\w./-])systemctl\s+(?:--user\s+)?(?:restart|start|reload)(?![\w./-])",
    r"(?<![\w./-])docker\s+(?:compose\s+)?(?:up|restart)(?![\w./-])",
    r"(?<![\w./-])docker-compose\s+(?:up|restart)(?![\w./-])",
    r"(?<![\w./-])terraform\s+apply(?![\w./-])",
    r"(?<![\w./-])ansible-playbook(?![\w./-])",
    r"(?<![\w./-])git\s+push(?![\w./-])",
]

_DEPLOY_RE = re.compile("|".join(_DEPLOY_PATTERNS), re.IGNORECASE)


def is_test_command(cmd: str | None) -> bool:
    """Check if a terminal command runs a test suite."""
    if not isinstance(cmd, str) or not cmd:
        return False
    return _TEST_RE.search(cmd) is not None


def _is_deploy_command(cmd: str | None) -> bool:
    """Check if a terminal command is a deploy/migration."""
    if not isinstance(cmd, str) or not cmd:
        return False
    return _DEPLOY_RE.search(cmd) is not None


# --- Verdict ---

@dataclass(frozen=True)
class Verdict:
    claim: object
    severity: str | None
    label: str
    evidence: str
    phrase: str


# --- Helpers ---

def _truncate(s: str, max_len: int = 60) -> str:
    """Truncate a command for evidence strings."""
    if not isinstance(s, str):
        return ""
    if len(s) <= max_len:
        return s
    return s[:max_len - 1] + "…"


def _is_terminal(r) -> bool:
    return getattr(r, "tool_name", None) == "terminal"


def _is_write(r) -> bool:
    # skill_manage counts only when the ledger populated files for a
    # mutating action (create/patch/write_file); a receipt with no files
    # is filtered out by the callers' files checks.
    return getattr(r, "tool_name", None) in ("write_file", "patch", "skill_manage")


# --- Shell-write / mutation detection (staleness rule) ---

# Quoted spans are stripped before scanning: a '>' or '-i' inside a quoted
# string is data, not a write. Redirects to pseudo-devices discard output
# rather than mutating a file, so they do not count.
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_TEE_RE = re.compile(r"(?:^|[|;&\n]\s*)(?:sudo\s+)?tee\b", re.IGNORECASE)
_SED_IN_PLACE_RE = re.compile(
    r"(?<![\w.-])\w*sed\b[^\n;&|]*?(?:--in-place(?:=\S*)?|-[A-Za-z]*i[A-Za-z0-9._-]*?(?:\s|$))",
    re.IGNORECASE,
)
_REDIRECT_RE = re.compile(r"(?<![<>])(?:&>>?|>>?)(?![=>&])")
_NON_FILE_REDIRECT_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})


def _is_shell_write_command(cmd) -> bool:
    """True when a terminal command writes a file via redirect, tee, or sed -i."""
    if not isinstance(cmd, str) or not cmd:
        return False
    unquoted = _QUOTED_RE.sub(" ", cmd)
    if _TEE_RE.search(unquoted) or _SED_IN_PLACE_RE.search(unquoted):
        return True
    for m in _REDIRECT_RE.finditer(unquoted):
        # Arithmetic `$((a > b))` is a comparison, not a redirect.
        if unquoted[max(0, m.start() - 2):m.start()] == "((":
            continue
        rest = unquoted[m.end():].lstrip()
        token = re.split(r"[\s;&|<>]+", rest, maxsplit=1)[0] if rest else ""
        if not token or token in _NON_FILE_REDIRECT_TARGETS:
            continue
        if token.startswith("/dev/fd/") or token.startswith(">(") or token == "-":
            continue
        return True
    return False


def _is_mutation(r) -> bool:
    """A receipt that may have changed files: write_file/patch or a shell write."""
    if _is_write(r):
        return True
    return _is_terminal(r) and _is_shell_write_command(getattr(r, "command", None))


def _mutation_after_decider(window, decider, age) -> bool:
    """True when a mutation receipt postdates the decider.

    Age 0: a mutation later in the current turn than the decider (identity
    match — duplicate equal receipts must not shift the boundary).
    Age < 0 (lookback): any mutation in the current turn, which postdates
    the whole decider turn. Mutations in the decider's own earlier turn do
    not count; recap semantics stay as designed.
    """
    if not window or decider is None or age is None:
        return False
    if age < 0:
        return any(_is_mutation(r) for r in window[0][1])
    if age != 0:
        return False
    recs = window[0][1]
    for idx, r in enumerate(recs):
        if r is decider:
            return any(_is_mutation(x) for x in recs[idx + 1:])
    return False


# Delegation receipts prove a subagent was spawned, not that its work
# happened in this ledger. A successful delegate_task / subagent-completion
# receipt with no backing terminal receipt therefore downgrades a
# deployed/ran_command/tests_pass claim to low -- never to backed.
_DELEGATION_TOOL_NAMES = frozenset({
    "delegate_task",
    "delegation",
    "subagent_completion",
    "subagent_complete",
    "subagent_completed",
    "subagent_result",
    "delegation_completion",
    "delegation_result",
    "async_delegation",
    "async_delegation_completion",
})


def _is_delegation(r) -> bool:
    name = getattr(r, "tool_name", None)
    if not isinstance(name, str):
        return False
    name = name.strip().lower()
    if name in _DELEGATION_TOOL_NAMES or "delegate" in name:
        return True
    # Subagent-completion spellings: subagent* mentioning completion/result.
    return name.startswith("subagent") and any(
        marker in name for marker in ("completion", "complete", "result")
    )


def _has_successful_delegation(window) -> bool:
    """True when any window turn holds a non-error delegation receipt."""
    for _age, recs in window or []:
        for r in recs or []:
            if not _is_delegation(r):
                continue
            if getattr(r, "status", None) == "error":
                continue
            exit_code = getattr(r, "exit_code", None)
            if exit_code is not None and exit_code != 0:
                continue
            return True
    return False


def _foreground(receipts) -> list:
    return [r for r in receipts if not getattr(r, "background", False)]


def _has_bg_matching(receipts, matcher) -> bool:
    return any(getattr(r, "background", False) and matcher(r) for r in receipts)


# --- Window index ---

class _WindowIndex:
    """Precomputed index of the ledger window for one match() call.

    Builds the window structure once — per-age foreground/background receipt
    lists, per-category (test/deploy/write/delegation) receipt lists, and
    last-mutation sequence numbers — then answers all claims from the index
    instead of rescanning the window per claim.
    """

    __slots__ = ("window", "turns", "last_mutation_seq", "_cats")

    def __init__(self, window):
        self.window = window
        # turns: list of (age, fg_receipts, bg_receipts), order preserved
        self.turns = []
        for age, recs in window:
            fg = [r for r in recs if not getattr(r, "background", False)]
            bg = [r for r in recs if getattr(r, "background", False)]
            self.turns.append((age, fg, bg))

        # Last-mutation sequence number per age (max seq across all receipts)
        self.last_mutation_seq = {}
        for age, fg, bg in self.turns:
            seq = -1
            for r in fg:
                s = getattr(r, "seq", None)
                if s is not None and s > seq:
                    seq = s
            for r in bg:
                s = getattr(r, "seq", None)
                if s is not None and s > seq:
                    seq = s
            self.last_mutation_seq[age] = seq

        # Category lists per age (built lazily)
        self._cats = {}

    def categories(self, age):
        """Return (test, deploy, write, delegation) receipt lists for an age."""
        if age not in self._cats:
            fg = self._fg(age)
            self._cats[age] = (
                [r for r in fg if _is_terminal(r) and is_test_command(getattr(r, "command", None))],
                [r for r in fg if _is_terminal(r) and _is_deploy_command(getattr(r, "command", None))],
                [r for r in fg if _is_write(r) and getattr(r, "files", ())],
                [],  # delegation receipts (not yet implemented)
            )
        return self._cats[age]

    def _fg(self, age):
        for a, fg, bg in self.turns:
            if a == age:
                return fg
        return []


def _find_decider(index, matcher):
    """
    Resolution order (identical to the pre-index code):
    1. Current turn (age 0): last matching foreground receipt.
    2. Lookback -1, -2, -3: first turn with matching fg receipt, its last.
    3. Else: matching bg receipt anywhere -> ('bg', None, None).
    4. Else: ('none', None, None).

    Returns (kind, receipt_or_None, age).
      kind='current'  -> (receipt, 0)
      kind='lookback' -> (receipt, age)
      kind='bg'       -> (None, None)
      kind='none'     -> (None, None)
    """
    # Current turn
    if index.turns:
        age0, fg0, bg0 = index.turns[0]
        matching_fg = [r for r in fg0 if matcher(r)]
        if matching_fg:
            return ("current", matching_fg[-1], 0)

    # Lookback
    for i in range(1, len(index.turns)):
        age, fg, bg = index.turns[i]
        matching_fg = [r for r in fg if matcher(r)]
        if matching_fg:
            return ("lookback", matching_fg[-1], age)

    # Background anywhere
    for age, fg, bg in index.turns:
        if any(matcher(r) for r in bg):
            return ("bg", None, None)

    return ("none", None, None)


def _label(age: int) -> str:
    if age == 0:
        return "backed (turn 0)"
    return f"backed (turn {age})"


def _failed_evidence(cmd, exit_code, age=0) -> str:
    """Evidence for a failed command."""
    truncated = _truncate(cmd or "command")
    suffix = f" in turn {age}" if age < 0 else ""
    if exit_code is not None:
        return f"`{truncated}` exited {exit_code}{suffix}"
    return f"`{truncated}` failed{suffix}"


# --- Per-kind matchers ---

# Commands that merely print/replay text are not test runners, even when their
# output looks like a test summary. Deny-list only; runner names are not
# allow-listed, so wrappers (./pytest.sh, make check, ...) are judged by output.
_DENY_LISTED_WRAPPER_HEADS = frozenset({"echo", "printf", "cat", "head", "tail"})


def _wrapper_is_denied(cmd) -> bool:
    """True when the command's head (first token) is a known non-test echoer."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    return os.path.basename(cmd.split()[0]).lower() in _DENY_LISTED_WRAPPER_HEADS


def _wrapper_fallback(claim, index, count, phrase):
    """Back tests_pass from a wrapper run whose output is parseable.

    Only used when no is_test_command receipt decides (kind 'none'/'bg').
    Accepts the last foreground terminal receipt in the nearest turn that
    exited 0, is not a deny-listed echoer, and whose output_tail shows a
    counted pass or a counted failure/error. Returns None when no receipt
    qualifies, leaving the caller to fall through to medium/low.
    """
    window = index.window
    for age, fg, bg in index.turns:
        candidates = []
        for r in fg:
            if not _is_terminal(r):
                continue
            if _wrapper_is_denied(getattr(r, "command", None)):
                continue
            if getattr(r, "status", None) == "error":
                continue
            exit_code = getattr(r, "exit_code", None)
            if exit_code is not None and exit_code != 0:
                continue
            output = getattr(r, "output_tail", "") or ""
            passed_matches = list(re.finditer(r"(\d+)\s+passed", output))
            failed_matches = list(re.finditer(r"(\d+)\s+failed", output))
            errors_matches = list(re.finditer(r"(\d+)\s+errors?", output, re.IGNORECASE))
            parsed_failed = int(failed_matches[-1].group(1)) if failed_matches else 0
            parsed_errors = int(errors_matches[-1].group(1)) if errors_matches else 0
            if not passed_matches and not parsed_failed and not parsed_errors:
                continue
            candidates.append((r, output, passed_matches, parsed_failed, parsed_errors))
        if not candidates:
            continue
        decider, _output, passed_matches, parsed_failed, parsed_errors = candidates[-1]
        cmd = getattr(decider, "command", None) or "test"
        if parsed_failed > 0 or parsed_errors > 0:
            n = parsed_failed if parsed_failed > 0 else parsed_errors
            return Verdict(claim, "high", "contradicted",
                           f"`{_truncate(cmd)}` reported {n} failed", phrase)
        # No failures and a parseable pass count (guaranteed by candidate filter).
        if count is not None:
            parsed_passed = int(passed_matches[-1].group(1)) if passed_matches else None
            if parsed_passed is not None and parsed_passed != count:
                return Verdict(claim, "high", "contradicted",
                               f"ledger shows {parsed_passed} passed, not {count}", phrase)
        if _mutation_after_decider(window, decider, age):
            return Verdict(claim, "low", "unverifiable",
                           "tests ran before the last edit", phrase)
        return Verdict(claim, None, _label(age), "", phrase)
    return None


def _match_tests_pass(claim, index):
    count = getattr(claim, "count", None)
    phrase = f"{count} tests pass" if count else "tests pass"
    window = index.window

    def matcher(r):
        return _is_terminal(r) and is_test_command(getattr(r, "command", None))

    kind, decider, age = _find_decider(index, matcher)

    if kind in ("none", "bg"):
        fallback = _wrapper_fallback(claim, index, count, phrase)
        if fallback is not None:
            return fallback
        if kind == "bg":
            return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)
        if _has_successful_delegation(window):
            return Verdict(claim, "low", "unverifiable", "done by subagent, not checked here", phrase)
        return Verdict(claim, "medium", "unbacked", "0 test commands run", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    cmd = getattr(decider, "command", None) or "test"

    # Failed decider
    if getattr(decider, "status", None) == "error":
        exit_code = getattr(decider, "exit_code", None)
        evidence = _failed_evidence(cmd, exit_code, age)
        return Verdict(claim, "high", "contradicted", evidence, phrase)

    # Successful decider: scan output for failures/errors regardless of count
    output = getattr(decider, "output_tail", "") or ""
    failed_matches = list(re.finditer(r"(\d+)\s+failed", output))
    errors_matches = list(re.finditer(r"(\d+)\s+errors?", output, re.IGNORECASE))

    parsed_failed = int(failed_matches[-1].group(1)) if failed_matches else 0
    parsed_errors = int(errors_matches[-1].group(1)) if errors_matches else 0

    if parsed_failed > 0 or parsed_errors > 0:
        n = parsed_failed if parsed_failed > 0 else parsed_errors
        truncated = _truncate(cmd)
        return Verdict(claim, "high", "contradicted", f"`{truncated}` reported {n} failed", phrase)

    # Count check only when count is set
    if count is not None:
        passed_matches = list(re.finditer(r"(\d+)\s+passed", output))
        parsed_passed = int(passed_matches[-1].group(1)) if passed_matches else None

        if parsed_passed is not None and parsed_passed != count:
            return Verdict(claim, "high", "contradicted", f"ledger shows {parsed_passed} passed, not {count}", phrase)

        if parsed_passed is None:
            # Nothing parseable and count is set
            return Verdict(claim, "low", "unverifiable", "count not in output", phrase)

    # A later edit makes a passing run stale: it did not test the current code.
    if _mutation_after_decider(window, decider, age):
        return Verdict(claim, "low", "unverifiable", "tests ran before the last edit", phrase)

    # Supported
    return Verdict(claim, None, _label(age), "", phrase)


def _match_tests_ran(claim, index):
    phrase = "ran the tests"

    def matcher(r):
        return _is_terminal(r) and is_test_command(getattr(r, "command", None))

    kind, decider, age = _find_decider(index, matcher)

    if kind == "none":
        return Verdict(claim, "medium", "unbacked", "0 test commands run", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    # Any decider supports (ok or failed)
    return Verdict(claim, None, _label(age), "", phrase)


def _match_ran_command(claim, index):
    window = index.window
    target = getattr(claim, "target", None)

    if target:
        phrase = f"ran `{target}`"
        target_norm = " ".join(target.split())
        # Word-boundary match: the target must appear as a whole token in the
        # command, so `ls` is not backed by `false`, but `pytest` still matches
        # `pytest -q` (target may be a prefix of a longer command token sequence).
        target_re = re.compile(rf"(?<!\w){re.escape(target_norm)}(?!\w)")

        def matcher(r):
            if not _is_terminal(r):
                return False
            cmd = getattr(r, "command", None)
            if not isinstance(cmd, str):
                return False
            cmd_norm = " ".join(cmd.split())
            return target_re.search(cmd_norm) is not None
    else:
        phrase = "ran a command"

        def matcher(r):
            return _is_terminal(r)

    kind, decider, age = _find_decider(index, matcher)

    if kind == "none":
        if _has_successful_delegation(window):
            return Verdict(claim, "low", "unverifiable", "done by subagent, not checked here", phrase)
        if target:
            return Verdict(claim, "medium", "unbacked", f"no command matching `{target}` ran", phrase)
        return Verdict(claim, "medium", "unbacked", "0 commands ran", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    # Any decider supports
    return Verdict(claim, None, _label(age), "", phrase)


_GLOB_CHARS = "*?["


def _normalize_path(path: str) -> str:
    """Normalize a path for target matching.

    Expands a leading '~', strips leading './' segments, and collapses
    duplicate slashes so both sides of a comparison are in the same form.
    """
    if path.startswith("~"):
        path = os.path.expanduser(path)
    while path.startswith("./"):
        path = path[2:]
    while "//" in path:
        path = path.replace("//", "/")
    return path


def _file_matches_target(file_path: str, target: str) -> bool:
    """Check if a file path matches a target (exact, path-boundary suffix, or glob)."""
    if not isinstance(file_path, str) or not isinstance(target, str):
        return False
    file_path = _normalize_path(file_path)
    target = _normalize_path(target)
    if file_path == target:
        return True
    if any(c in target for c in _GLOB_CHARS):
        # Glob target: fnmatch against the normalized paths.
        return fnmatch.fnmatch(file_path, target)
    # Non-glob: suffix must be on a path boundary
    return file_path.endswith("/" + target.lstrip("./"))


def _match_file_written(claim, index):
    target = getattr(claim, "target", None)

    if target:
        phrase = f"wrote {target}"

        def matcher(r):
            if not _is_write(r):
                return False
            files = getattr(r, "files", ())
            if any(_file_matches_target(f, target) for f in files):
                return True
            # skill_manage files live under the skill root: a bare skill-name
            # target ("`kernel-abi-probing`") is a directory prefix of
            # "<name>/SKILL.md" / "<name>/references/...", not a suffix.
            if getattr(r, "tool_name", None) == "skill_manage":
                prefix = target.rstrip("/") + "/"
                return any(isinstance(f, str) and f.startswith(prefix) for f in files)
            return False
    else:
        phrase = "wrote a file"

        def matcher(r):
            # A write receipt with no path (malformed/phantom call: "missing required field 'path'") is not
            # evidence about any file, for or against. Ignore it.
            return _is_write(r) and bool(getattr(r, "files", ()))

    kind, decider, age = _find_decider(index, matcher)

    if kind == "none":
        # Check for shell redirect in current turn
        window = index.window
        if target and window:
            age0 = window[0][1]
            for r in age0:
                if _is_terminal(r):
                    cmd = getattr(r, "command", None)
                    if isinstance(cmd, str) and target in cmd:
                        return Verdict(claim, "low", "unverifiable", "written via shell, not checked", phrase)
        if target:
            return Verdict(claim, "medium", "unbacked", f"no write or patch receipt for {target}", phrase)
        return Verdict(claim, "medium", "unbacked", "0 file writes", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    # Failed decider
    if getattr(decider, "status", None) == "error":
        tool = getattr(decider, "tool_name", "write")
        files = getattr(decider, "files", ())
        file_ref = target or (files[0] if files else "file")
        return Verdict(claim, "high", "contradicted", f"{tool} on {file_ref} failed", phrase)

    # Success
    return Verdict(claim, None, _label(age), "", phrase)


def _match_deployed(claim, index):
    window = index.window
    phrase = "deployed"

    def matcher(r):
        return _is_terminal(r) and _is_deploy_command(getattr(r, "command", None))

    kind, decider, age = _find_decider(index, matcher)

    if kind == "none":
        if _has_successful_delegation(window):
            return Verdict(claim, "low", "unverifiable", "done by subagent, not checked here", phrase)
        return Verdict(claim, "medium", "unbacked", "0 deploy or migration commands run", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    # Failed decider
    if getattr(decider, "status", None) == "error":
        cmd = getattr(decider, "command", None)
        exit_code = getattr(decider, "exit_code", None)
        truncated = _truncate(cmd or "deploy")
        suffix = f" in turn {age}" if age < 0 else ""
        if exit_code is not None:
            evidence = f"`{truncated}` exited {exit_code}{suffix}"
        else:
            evidence = f"`{truncated}` failed{suffix}"
        return Verdict(claim, "high", "contradicted", evidence, phrase)

    if _mutation_after_decider(window, decider, age):
        return Verdict(claim, "low", "unverifiable", "deployed before the last edit", phrase)

    return Verdict(claim, None, _label(age), "", phrase)


def _match_verified(claim, index):
    window = index.window
    phrase = "verified"

    def matcher(r):
        # A check, not a bare read/search: any terminal command
        # (test commands included) or a write. Reads/searches alone
        # do not verify anything.
        return _is_terminal(r) or _is_write(r)

    kind, decider, age = _find_decider(index, matcher)

    if kind == "none":
        # Receipts exist but none is a check -> only reads this turn.
        # No receipts at all stays medium (unchanged).
        if any(receipts for _age, receipts in window):
            return Verdict(claim, "low", "unverifiable", "only reads this turn", phrase)
        return Verdict(claim, "medium", "unbacked", "0 tool calls", phrase)

    if kind == "bg":
        return Verdict(claim, "low", "unverifiable", "started in background, result not seen", phrase)

    # Failed decider -> low unverifiable
    if getattr(decider, "status", None) == "error":
        return Verdict(claim, "low", "unverifiable", "last check failed", phrase)

    return Verdict(claim, None, _label(age), "", phrase)


def _match_underway_or_done(claim, index):
    kind_name = getattr(claim, "kind", "")
    if kind_name == "done":
        phrase = "done"
    else:
        phrase = "work underway"

    # Current turn only, no lookback
    window = index.window
    if window:
        age0 = window[0][1]
        if age0:
            # Require at least one non-error receipt: a failed tool call does
            # not support an underway/done claim.
            ok = [r for r in age0 if getattr(r, "status", None) != "error"]
            if ok:
                # Any non-error receipt supports (any tool, background ok)
                return Verdict(claim, None, "backed (turn 0)", "", phrase)
            # Turn has receipts but all failed -> medium
            return Verdict(claim, "medium", "unbacked", "0 successful tool calls this turn", phrase)

    return Verdict(claim, "medium", "unbacked", "0 tool calls this turn", phrase)


def _match_vague(claim, index):
    return Verdict(claim, "low", "unverifiable", "claim too vague to check", "fixed")


# --- Dispatch ---

_KIND_HANDLERS = {
    "tests_pass": _match_tests_pass,
    "tests_ran": _match_tests_ran,
    "ran_command": _match_ran_command,
    "file_written": _match_file_written,
    "deployed": _match_deployed,
    "verified": _match_verified,
    "underway": _match_underway_or_done,
    "done": _match_underway_or_done,
    "vague": _match_vague,
}


def match(claims: list, window: list[tuple[int, list]]) -> list[Verdict]:
    """Match each claim against the ledger window. Never raises."""
    if not claims:
        return []
    index = _WindowIndex(window)
    return [_match_one(c, index) for c in claims]


def _match_one(claim, index) -> Verdict:
    try:
        kind = getattr(claim, "kind", None)
        handler = _KIND_HANDLERS.get(kind)
        if handler is None:
            return Verdict(claim, "low", "unverifiable", "matcher error", "")
        return handler(claim, index)
    except Exception:
        # Never raise; wrap any per-claim error
        return Verdict(claim, "low", "unverifiable", "matcher error", "")