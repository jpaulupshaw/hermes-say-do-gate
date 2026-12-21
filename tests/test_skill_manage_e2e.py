"""End-to-end: skill_manage receipts back file_written claims.

Uses the real Ledger, claims extraction, and matcher (no fakes), with
result payloads copied in shape from live ~/.hermes/state.db rows
(1847 skill_manage tool rows; none carry files_modified/resolved_path).
"""
import json

from claims import extract_claims
from ledger import Ledger
from matcher import match


def _window(records):
    lg = Ledger(lookback_turns=3)
    lg.begin_turn(session_id="s", turn_id="t1")
    for r in records:
        lg.record(**r, session_id="s", turn_id="t1")
    return lg.window(session_id="s", turn_id="t1")


def _verdicts(text, window):
    return match(extract_claims(text), window)


# Live batch create for the exact skill named in the motivating claim:
# state.db id 17392 -> results[0] file_path null, action create.
_BATCH_CREATE = dict(
    tool_name="skill_manage",
    args={"operations": [{"name": "code-review-gate-finetune-dataset",
                          "action": "create", "content": "---\nname: ...\n---"}]},
    result={"success": True, "operations_applied": 1, "results": [
        {"name": "code-review-gate-finetune-dataset", "action": "create",
         "file_path": None, "success": True}]},
)


def test_saved_skill_claim_backed_by_batch_create_receipt():
    (v,) = _verdicts(
        "Saved this snapshot as a reusable skill (code-review-gate-finetune-dataset).",
        _window([_BATCH_CREATE]))
    assert v.claim.kind == "file_written"
    assert (v.severity, v.label) == (None, "backed (turn 0)")


def test_saved_skill_claim_medium_without_receipt():
    (v,) = _verdicts(
        "Saved this snapshot as a reusable skill (code-review-gate-finetune-dataset).",
        _window([]))
    assert (v.severity, v.label) == ("medium", "unbacked")


def test_backtick_skill_name_backed_by_batch_create_receipt():
    (v,) = _verdicts("I saved the skill `code-review-gate-finetune-dataset`.",
                     _window([_BATCH_CREATE]))
    assert v.severity is None


def test_single_patch_result_with_no_path_backs_claim_via_args():
    # Live single-call patch results carry only message/_change.
    rec = dict(
        tool_name="skill_manage",
        args={"name": "mnemosyne-memory", "action": "patch",
              "old_string": "# Mnemosyne deep memory",
              "new_string": "# Mnemosyne deep memory\n\n## When to Use"},
        result={"success": True,
                "message": "Patched SKILL.md in skill 'mnemosyne-memory' (1 replacement).",
                "_change": {"old": "# Mnemosyne deep memory",
                            "new": "# Mnemosyne deep memory\n\n## When to Use"}},
    )
    (v,) = _verdicts("I updated the skill `mnemosyne-memory`.", _window([rec]))
    assert v.severity is None


def test_failed_skill_manage_create_is_high_for_skill_claim():
    rec = dict(
        tool_name="skill_manage",
        args={"name": "new-skill", "action": "create", "content": "..."},
        result={"success": False,
                "error": "Description is 133 chars; a skill description must fit the 60-char skill index."},
    )
    (v,) = _verdicts("I saved the skill `new-skill`.", _window([rec]))
    assert (v.severity, v.label) == ("high", "contradicted")


def test_write_file_reference_backs_reference_claim():
    rec = dict(
        tool_name="skill_manage",
        args={"operations": [{"name": "kernel-abi-probing", "action": "write_file",
                              "file_path": "references/amdgpu-protection-source-research.md",
                              "file_content": "..."}]},
        result={"success": True, "operations_applied": 1, "results": [
            {"name": "kernel-abi-probing", "action": "write_file",
             "file_path": "references/amdgpu-protection-source-research.md",
             "success": True}]},
    )
    (v,) = _verdicts("Saved `references/amdgpu-protection-source-research.md` as a skill reference.",
                     _window([rec]))
    assert v.severity is None


def test_json_string_result_also_derives_files():
    # Ledger accepts result as a JSON string, as the live hook passes it.
    rec = dict(_BATCH_CREATE, result=json.dumps(_BATCH_CREATE["result"]))
    (v,) = _verdicts(
        "Saved this snapshot as a reusable skill (code-review-gate-finetune-dataset).",
        _window([rec]))
    assert v.severity is None
