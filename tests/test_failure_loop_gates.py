#!/usr/bin/env python3
"""Regression tests for the failure-loop / completion-gate fixes.

Drives AgentEngine.run() with a stubbed LLMClient.call returning scripted
responses. Verifies:
  1. no_tool_call feedback escalates in specificity (1st/2nd/3rd+ tiers)
  2. a successful tool call resets the no_tool_call streak
  3. the same failing edit_file twice triggers a STUCK nudge
  4. task_completed is blocked while a tool failure is unresolved
  5. task_completed succeeds after the failure is resolved
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_engine.engine import AgentEngine, LLMClient  # noqa: E402

ROOT = tempfile.mkdtemp(prefix="aib_gate_test_")
OUT = os.path.join(ROOT, "output")
os.makedirs(OUT, exist_ok=True)
with open(os.path.join(ROOT, "app.py"), "w") as f:
    f.write("def greet(name):\n    return 'Hello, ' + name\n")

# --- Scripted LLM responses (one per LLM call) ---
SCRIPT = [
    # 1-3: narration, no tool call -> escalation tiers 1, 2, 3
    "I will now analyze the codebase and plan the redesign. " * 3,
    "Let me think about the architecture first. " * 3,
    "Still analyzing. The greet function needs work. " * 3,
    # 4: real tool call -> resets streak
    json.dumps({"tool": "list_directory", "path": "."}),
    # 5-6: same failing edit twice (stale old_text) -> STUCK nudge on 2nd
    json.dumps({"tool": "edit_file", "path": "app.py",
                "old_text": "def greet(name):\n    return 'Hi'\n",
                "new_text": "def greet(name):\n    return 'Hello, ' + name\n"}),
    json.dumps({"tool": "edit_file", "path": "app.py",
                "old_text": "def greet(name):\n    return 'Hi'\n",
                "new_text": "def greet(name):\n    return 'Hello, ' + name\n"}),
    # 7: task_completed while failure unresolved -> completion gate blocks
    json.dumps({"tool": "task_completed", "summary": "done"}),
    # 8: correct edit (auto check_syntax verifies it)
    json.dumps({"tool": "edit_file", "path": "app.py",
                "old_text": "def greet(name):\n    return 'Hello, ' + name\n",
                "new_text": "def greet(name):\n    return 'Hello, ' + name + '!'\n"}),
    # 9: task_completed now -> KB gate will block (no kb calls), so use
    #    kb_write + kb_update_map first via scripted calls below.
    json.dumps({"tool": "kb_write", "domain": "test", "type": "lesson",
                "title": "t", "content": "c"}),
    json.dumps({"tool": "kb_update_map", "domain": "test", "content": "# map"}),
    json.dumps({"tool": "task_completed", "summary": "done"}),
]

calls = {"n": 0}


def fake_call(self, messages, response_file, system_prompt=None, step=0):
    idx = calls["n"]
    calls["n"] += 1
    content = SCRIPT[idx] if idx < len(SCRIPT) else json.dumps(
        {"tool": "task_completed", "summary": "fallback"})
    return {"content": content, "raw_request": "", "raw_response": content}


LLMClient.call = fake_call

engine = AgentEngine(
    {"rootDirectory": ROOT, "instructions": "Fix greet.", "job_id": "gate-test"},
    output_dir=OUT,
)
engine.max_steps = 30
result = engine.run()

history = result["step_history"]
tools = [(h["step"], h["tool"], h["result"].get("success")) for h in history]
print("status:", result["status"], "| steps:", result["steps"])
for t in tools:
    print(" ", t)

# --- Assertions ---
msgs = [m["content"] for m in engine.messages if m["role"] == "user"]
assert any("did not include a tool call" in m for m in msgs), "tier-1 reminder missing"
assert any("twice in a row" in m for m in msgs), "tier-2 reminder missing"
assert any("consecutive responses without a tool call" in m for m in msgs), "tier-3 reminder missing"
assert any("STUCK" in m and "failed 2 times" in m for m in msgs), "stuck-loop nudge missing"
gate_blocked = any(
    h["tool"] == "task_completed" and not h["result"].get("success")
    and "Completion gate" in str(h["result"].get("error", ""))
    for h in history)
assert gate_blocked, "completion gate did not block task_completed"
assert result["status"] == "completed", f"run did not complete: {result['status']}"
assert engine._consecutive_no_tool_call == 0, "streak not reset after success"
print("ALL ASSERTIONS PASSED")
shutil.rmtree(ROOT, ignore_errors=True)
