"""Tests for agent_engine.context_manager.

Covers the three design goals:
1. The prompt never exceeds the budget (window minus reply reserve).
2. Trimming preserves the leading prefix byte-for-byte (KV-cache
   contiguity) and never edits/reorders surviving messages.
3. Eviction is deterministic and lowest-value first, with no
   summarisation or synthetic replacement messages.
"""

import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_engine import context_manager as cm


def _assistant(tool, **params):
    call = {"tool": tool, **params}
    return {"role": "assistant", "content": json.dumps(call, indent=2)}


def _result(content, success=True, error=""):
    payload = {"success": success, "content": content, "error": error}
    return {
        "role": "user",
        "content": f"[TOOL_RESULT]\n{json.dumps(payload, indent=2)}\n[TOOL_RESULT]",
    }


def _resume_result(tool, display):
    return {
        "role": "user",
        "content": f"[TOOL RESULT for {tool}]\n{display}\n[END TOOL RESULT]\n\nNow continue with your next action.",
    }


def _history(n_pairs=12, filler="x" * 300):
    msgs = [
        {"role": "system", "content": "You are an expert code engineer."},
        {"role": "user", "content": "TASK INSTRUCTIONS:\nDo the thing."},
    ]
    for i in range(n_pairs):
        msgs.append(_assistant("list_directory", path=f"dir{i}"))
        msgs.append(_result(f"listing {i} " + filler))
    msgs.append(_assistant("edit_file", path="a.py"))
    msgs.append(_result("edited ok"))
    return msgs


def test_prompt_budget_reserves_reply_and_margin():
    assert cm.prompt_budget(32768) == 32768 - 8192 - 1024
    assert cm.prompt_budget(32768, output_reserve=8192) == 23552
    assert cm.prompt_budget(0) == 0
    assert cm.prompt_budget(4096) == 0  # window smaller than reserve


def test_under_budget_is_noop_and_input_not_mutated():
    msgs = _history(3)
    snapshot = copy.deepcopy(msgs)
    out = cm.trim_messages_to_context(msgs, 10_000_000)
    assert out == msgs
    assert msgs == snapshot


def test_unlimited_returns_copy():
    msgs = _history(3)
    out = cm.trim_messages_to_context(msgs, 0)
    assert out == msgs and out is not msgs


def test_trims_to_budget_and_never_exceeds():
    msgs = _history(20)
    out = cm.trim_messages_to_context(msgs, 800, keep_last=6)
    assert cm.total_context_tokens(out) <= 800
    assert len(out) < len(msgs)


def test_prefix_and_tail_preserved_verbatim():
    msgs = _history(20)
    out = cm.trim_messages_to_context(msgs, 800, keep_last=6)
    # System + first user instruction survive byte-identical.
    assert out[0] == msgs[0]
    assert out[1] == msgs[1]
    # Tail (last 6) survives byte-identical, in order.
    assert out[-6:] == msgs[-6:]
    # No surviving message was edited: every kept message is one of
    # the original dicts, in original relative order.
    original_ids = [id(m) for m in msgs]
    kept_ids = [id(m) for m in out]
    assert kept_ids == [i for i in original_ids if i in set(kept_ids)]
    assert all(any(m is orig for orig in msgs) for m in out)


def test_no_synthetic_summary_messages():
    msgs = _history(20)
    out = cm.trim_messages_to_context(msgs, 800, keep_last=6)
    assert not any("[TRIMMED" in m.get("content", "") for m in out)
    assert not any("was removed to save context" in m.get("content", "")
                   for m in out)


def test_deterministic():
    msgs = _history(20)
    a = cm.trim_messages_to_context(msgs, 800, keep_last=6)
    b = cm.trim_messages_to_context(copy.deepcopy(msgs), 800, keep_last=6)
    assert a == b


def test_pairs_evicted_together():
    msgs = _history(20)
    out = cm.trim_messages_to_context(msgs, 800, keep_last=6)
    # Every surviving [TOOL_RESULT] still has its assistant call
    # immediately before it.
    for i, m in enumerate(out):
        if cm._is_tool_result_message(m):
            assert i > 0 and out[i - 1]["role"] == "assistant", \
                f"orphaned tool result at {i}"


def test_low_value_evicted_before_high_value():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "TASK INSTRUCTIONS:\nfix it"},
        _assistant("list_directory", path="."), _result("dir " + "x" * 900),
        _assistant("edit_file", path="a.py"), _result("edit failed", success=False, error="boom"),
        _assistant("list_directory", path="sub"), _result("dir " + "x" * 900),
        _assistant("read_full_file", path="big.py"), _result("file " + "y" * 900),
        _assistant("check_syntax", path="a.py"), _result("ok"),
    ]
    out = cm.trim_messages_to_context(msgs, 450, keep_last=2)
    contents = [m.get("content", "") for m in out]
    # The failed edit_file result (high value) survives; the bulk
    # listings do not.
    assert any("edit failed" in c for c in contents)
    assert not any(c.startswith("[TOOL_RESULT]") and "dir " in c for c in contents)


def test_resume_format_tool_name_resolved():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "TASK INSTRUCTIONS:\nfix it"},
        _assistant("list_directory", path="."), _resume_result("list_directory", "dir " + "x" * 900),
        _assistant("read_full_file", path="big.py"), _resume_result("read_full_file", "file " + "y" * 900),
        _assistant("check_syntax", path="a.py"), _resume_result("check_syntax", "ok"),
    ]
    out = cm.trim_messages_to_context(msgs, 400, keep_last=2)
    assert cm.total_context_tokens(out) <= 400
    assert any("check_syntax" in m.get("content", "") for m in out)


def test_single_huge_tail_message_truncated_not_overflow():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "TASK INSTRUCTIONS:\nfix it"},
        _assistant("read_full_file", path="huge.py"),
        _result("z" * 50_000),
    ]
    out = cm.trim_messages_to_context(msgs, 1000, keep_last=2)
    assert cm.total_context_tokens(out) <= 1000
    assert out[0] == msgs[0]  # system prompt untouched
    assert "z" * 50 in out[-1]["content"]  # head of the payload preserved
    assert out[-1]["content"].endswith("[truncated to fit context window]")


def test_estimate_context_usage_threshold():
    msgs = _history(2)
    total = cm.total_context_tokens(msgs)
    assert cm.estimate_context_usage(msgs, total)["needs_trimming"] is True
    assert cm.estimate_context_usage(msgs, total * 2)["needs_trimming"] is False
    assert cm.estimate_context_usage(msgs, 0)["needs_trimming"] is False


def test_trim_excess_context_alias():
    msgs = _history(20)
    out = cm.trim_excess_context(msgs, 800)
    assert cm.total_context_tokens(out) <= 800
    assert out[0] == msgs[0]


def test_config_default_window_and_reserve():
    from agent_engine import config as cfg
    cfg.set_global_settings({})
    assert cfg.EngineConfig.get_max_context_tokens() == 32768
    assert cfg.EngineConfig.get_context_output_reserve() == 8192
    cfg.set_global_settings({"max_context_tokens": 0})
    assert cfg.EngineConfig.get_max_context_tokens() == 0
    cfg.set_global_settings({})
