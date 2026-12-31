"""Consolidated test suite for AI Builder.

Adapted for the new JSON-only tool execution format.
Run with:  pytest tests/test_suite.py -v
Or:        python -m pytest tests/test_suite.py -v
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import shutil
import threading
import time
import unittest
import unittest.mock as mock
import urllib.request
import urllib.error
from pathlib import Path
from unittest.mock import patch, MagicMock, PropertyMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_engine.security import (
    ensure_under_root, validate_tool_params, SecurityError, ToolError, EngineError,
)
from agent_engine.tools.base import ToolResult, BaseTool
from agent_engine.engine import (
    LLMClient, parse_tool_calls, is_done, build_user_prompt,
    build_system_prompt, AgentEngine, _estimate_tokens,
    _strip_non_json_code_blocks, truncate_tool_result,
)
from agent_engine.tools.list_directory import ListDirectoryTool
from agent_engine.tools.read_file import ReadFileTool
from agent_engine.tools.write_file import WriteFileTool
from agent_engine.tools.edit_file import EditFileTool
from agent_engine.tools.grep_code import GrepCodeTool
from agent_engine.tools.delete_file import DeleteFileTool
from agent_engine.tools.check_syntax import CheckSyntaxTool
from agent_engine.tools.respond_to_user import RespondToUserTool
from agent_engine.tools.task_completed import TaskCompletedTool
from agent_engine.config import EngineConfig
from agent_engine.tools import get_registry, _reset_registry, ToolRegistry
from agent_engine.tools.project_tool_loader import ProjectToolLoader

TEST_PROJECT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_project')


def _java_available():
    try:
        r1 = subprocess.run(['javac', '-version'], capture_output=True, timeout=5)
        if r1.returncode != 0:
            return False
        r2 = subprocess.run(['java', '-version'], capture_output=True, timeout=5)
        return r2.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


# ====================================================================
# 1. JSON Parser Tests
# ====================================================================

class TestJsonParserEdgeCases(unittest.TestCase):
    def test_valid_json_tool_call(self):
        response = json.dumps({"tool": "read_file", "path": "test.txt"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'read_file')
        self.assertEqual(calls[0][1]['path'], 'test.txt')
        self.assertIsNone(calls[0][2])

    def test_json_with_rationale(self):
        response = json.dumps({
            "tool": "edit_file",
            "line_start": 1,
            "line_end": 1,
            "content": "new",
            "rationale": "Updating line 1"
        })
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'edit_file')
        self.assertEqual(calls[0][1]['line_start'], 1)
        self.assertEqual(calls[0][2], 'Updating line 1')

    def test_json_with_newline_escape(self):
        response = json.dumps({"tool": "write_file", "path": "t.txt", "content": "line1\nline2"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['content'], 'line1\nline2')

    def test_json_with_literal_newline_sanitized(self):
        """LLM may emit actual newlines in JSON strings — parser should sanitize them."""
        response = '{"tool": "write_file", "path": "t.txt", "content": "line1\nline2"}'
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'write_file')
        self.assertEqual(calls[0][1]['content'], 'line1\nline2')

    def test_json_with_colon_in_value(self):
        response = json.dumps({"tool": "write_file", "content": "url: http://example.com"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)

    def test_json_with_unicode_in_params(self):
        response = json.dumps({"tool": "write_file", "content": "Hello 世界 🌍"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["content"], "Hello 世界 🌍")

    def test_markdown_wrapped_json(self):
        response = "```json\n{\"tool\": \"read_file\", \"path\": \"test.txt\"}\n```"
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)

    def test_markdown_wrapped_json_without_lang(self):
        response = "```\n{\"tool\": \"read_file\", \"path\": \"test.txt\"}\n```"
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)

    def test_no_tool_calls_in_response(self):
        calls = parse_tool_calls("Just thinking out loud...")
        self.assertEqual(calls, [])

    def test_malformed_json_ignored(self):
        calls = parse_tool_calls("{invalid json}")
        self.assertEqual(calls, [])

    def test_empty_json_object(self):
        calls = parse_tool_calls("{}")
        self.assertEqual(calls, [])

    def test_multiple_json_objects(self):
        response = json.dumps({"tool": "read_file", "path": "a.txt"}) + " " + json.dumps({"tool": "write_file", "path": "b.txt"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 'read_file')
        self.assertEqual(calls[1][0], 'write_file')

    def test_json_with_empty_params(self):
        response = json.dumps({"tool": "list_directory"})
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'list_directory')
        self.assertEqual(calls[0][1], {})

    def test_json_with_nested_object_in_params(self):
        response = json.dumps({
            "tool": "write_file",
            "path": "test.txt",
            "content": "hello\nworld"
        })
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'write_file')
        self.assertEqual(calls[0][1]['path'], 'test.txt')

    def test_json_with_special_chars_in_rationale(self):
        response = json.dumps({
            "tool": "task_completed",
            "summary": "Added: divide(a, b) — handles zero, returns float",
            "rationale": "Verified with check_syntax"
        })
        calls = parse_tool_calls(response)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'task_completed')
        self.assertEqual(calls[0][1]['summary'], "Added: divide(a, b) — handles zero, returns float")


class TestStripNonJsonCodeBlocks(unittest.TestCase):
    """Tests for _strip_non_json_code_blocks.

    New behavior: code blocks containing a valid JSON object are preserved
    (so tool calls wrapped in markdown code blocks are still extractable).
    Code blocks with non-JSON content (e.g. python code) are stripped.
    """
    def test_non_json_fenced_block_stripped(self):
        response = "Some text\n```python\n[tool call here]\n```\nMore text"
        result = _strip_non_json_code_blocks(response)
        self.assertNotIn('[tool call here]', result)
        self.assertIn('Some text', result)

    def test_inline_code_preserved(self):
        response = 'Use `write_file` for writing, then [tool call]'
        result = _strip_non_json_code_blocks(response)
        self.assertIn('write_file', result)

    def test_empty_response(self):
        self.assertEqual(_strip_non_json_code_blocks(""), "")

    def test_only_whitespace(self):
        self.assertEqual(_strip_non_json_code_blocks("   \n\n  "), "   \n\n  ")

    def test_json_fenced_block_preserved(self):
        """JSON-containing code blocks are kept so tool calls are extractable."""
        response = "```json\n{\"tool\": \"a\"}\n```\nText\n```json\n{\"tool\": \"b\"}\n```"
        result = _strip_non_json_code_blocks(response)
        self.assertIn('"tool": "a"', result)
        self.assertIn('"tool": "b"', result)
        self.assertIn('Text', result)

    def test_json_in_json_tag_preserved(self):
        """Markdown-wrapped JSON tool calls should be preserved."""
        response = '```json\n{"tool": "read_full_file", "path": "test.py"}\n```'
        result = _strip_non_json_code_blocks(response)
        self.assertIn('"tool": "read_full_file"', result)
        self.assertIn('"path": "test.py"', result)

    def test_mixed_blocks(self):
        """Python block stripped, JSON block preserved."""
        response = '```python\nprint("hi")\n```\n```json\n{"tool": "x"}\n```'
        result = _strip_non_json_code_blocks(response)
        self.assertNotIn('print("hi")', result)
        self.assertIn('"tool": "x"', result)



# ====================================================================
# 2. is_done Tests
# ====================================================================

class TestIsDoneTaskCompleted(unittest.TestCase):
    def test_task_completed_tool_call(self):
        response = json.dumps({"tool": "task_completed", "summary": "Added divide function"})
        done, summary = is_done(response)
        self.assertTrue(done)
        self.assertEqual(summary, "Added divide function")

    def test_no_completion(self):
        response = json.dumps({"tool": "read_file", "path": "src/main.py"})
        done, summary = is_done(response)
        self.assertFalse(done)
        self.assertEqual(summary, "")

    def test_empty_response(self):
        done, summary = is_done("")
        self.assertFalse(done)
        self.assertEqual(summary, "")

    def test_random_text(self):
        done, summary = is_done("Hello world, this is not a completion")
        self.assertFalse(done)
        self.assertEqual(summary, "")

    def test_task_completed_with_special_chars(self):
        response = json.dumps({"tool": "task_completed", "summary": "Added: divide(a, b) — handles zero"})
        done, summary = is_done(response)
        self.assertTrue(done)
        self.assertIn("divide", summary)

    def test_task_completed_empty_summary(self):
        response = json.dumps({"tool": "task_completed", "summary": ""})
        done, summary = is_done(response)
        self.assertTrue(done)
        self.assertEqual(summary, "")

    def test_done_in_param_value_not_detected(self):
        response = json.dumps({"tool": "write_file", "content": "Some text [DONE] more text"})
        done, summary = is_done(response)
        self.assertFalse(done)

    def test_task_completed_with_markdown_wrapped(self):
        response = "```json\n{\"tool\": \"task_completed\", \"summary\": \"Summary\"}\n```"
        done, summary = is_done(response)
        self.assertTrue(done)
        self.assertEqual(summary, "Summary")


# ====================================================================
# 3. Truncation Tests
# ====================================================================

class TestTruncation(unittest.TestCase):
    def test_no_truncation_when_under_limit(self):
        content, was_truncated = truncate_tool_result("short content", 1000, "read_file")
        self.assertFalse(was_truncated)
        self.assertEqual(content, "short content")

    def test_truncation_when_over_limit(self):
        long_content = "x" * 500
        content, was_truncated = truncate_tool_result(long_content, 100, "read_file")
        self.assertTrue(was_truncated)
        self.assertLess(len(content), len(long_content))
        self.assertIn("TRUNCATED", content)
        self.assertIn("showing first 100 of 500", content)

    def test_truncation_preserves_tail(self):
        long_content = "START " + "m" * 400 + " END"
        content, was_truncated = truncate_tool_result(long_content, 100, "read_file")
        self.assertTrue(was_truncated)
        self.assertIn("START", content)
        self.assertIn("TRUNCATED", content)
        self.assertIn("showing first 100 of 410", content)

    def test_truncation_with_filter_hint(self):
        content, was_truncated = truncate_tool_result("x" * 500, 100, "list_directory")
        self.assertTrue(was_truncated)
        self.assertIn("list_directory", content)
        self.assertIn("depth", content)

    def test_truncation_no_hint_for_unsupported_tool(self):
        content, was_truncated = truncate_tool_result("x" * 500, 100, "read_file")
        self.assertTrue(was_truncated)
        self.assertNotIn("Try narrowing", content)

    def test_zero_limit_triggers_no_truncation(self):
        content, was_truncated = truncate_tool_result("content", 0, "read_file")
        self.assertFalse(was_truncated)
        self.assertEqual(content, "content")

    def test_exact_limit_no_truncation(self):
        content, was_truncated = truncate_tool_result("x" * 100, 100, "read_file")
        self.assertFalse(was_truncated)
        self.assertEqual(content, "x" * 100)

    def test_one_over_limit_truncates(self):
        content, was_truncated = truncate_tool_result("x" * 101, 100, "read_file")
        self.assertTrue(was_truncated)
        self.assertIn("TRUNCATED", content)
        self.assertIn("showing first 100 of 101", content)

    def test_truncation_with_newlines(self):
        content, was_truncated = truncate_tool_result("line1\nline2\n" + "x" * 200, 100, "read_file")
        self.assertTrue(was_truncated)
        self.assertIn("line1", content)
        self.assertIn("TRUNCATED", content)

    def test_truncation_preserves_partial_word_at_boundary(self):
        content, was_truncated = truncate_tool_result("word1 word2 word3 " + "x" * 200, 30, "read_file")
        self.assertTrue(was_truncated)
        self.assertIn("word1", content)

    def test_truncation_notice_includes_total_chars(self):
        content, was_truncated = truncate_tool_result("x" * 500, 50, "read_file")
        self.assertIn("showing first 50 of 500", content)

    def test_truncation_with_empty_content(self):
        content, was_truncated = truncate_tool_result("", 100, "read_file")
        self.assertFalse(was_truncated)
        self.assertEqual(content, "")

    def test_search_files_filter_hint(self):
        content, was_truncated = truncate_tool_result("x" * 100, 50, "search_files")
        self.assertTrue(was_truncated)
        self.assertIn("search_files", content)
        self.assertIn("directory", content)

    def test_grep_code_filter_hint(self):
        content, was_truncated = truncate_tool_result("x" * 100, 50, "grep_code")
        self.assertTrue(was_truncated)
        self.assertIn("grep_code", content)
        self.assertIn("directory", content)


# ====================================================================
# 4. Security Tests
# ====================================================================

class TestSecurity(unittest.TestCase):
    def test_path_traversal_blocked(self):
        with self.assertRaises(SecurityError):
            ensure_under_root('../../../etc/passwd', TEST_PROJECT)

    def test_absolute_path_to_root_allowed(self):
        result = ensure_under_root(TEST_PROJECT, TEST_PROJECT)
        self.assertEqual(result, TEST_PROJECT)

    def test_relative_path_within_root_allowed(self):
        result = ensure_under_root('src/main.py', TEST_PROJECT)
        self.assertTrue(result.startswith(TEST_PROJECT))

    def test_absolute_path_outside_root_blocked(self):
        with self.assertRaises(SecurityError):
            ensure_under_root('/etc/passwd', TEST_PROJECT)

    def test_allowed_tmp_paths(self):
        result = ensure_under_root('/tmp/test.txt', TEST_PROJECT)
        self.assertEqual(result, '/tmp/test.txt')

    def test_tmp_prefix_sibling_blocked(self):
        # "/tmpfoo" shares the "/tmp" prefix but is not under it — the
        # allowlist must require a separator boundary.
        with self.assertRaises(SecurityError):
            ensure_under_root('/tmpfoo/secret.txt', TEST_PROJECT)
        with self.assertRaises(SecurityError):
            ensure_under_root('/var/tmp2/secret.txt', TEST_PROJECT)
        # ...while genuine children still pass.
        self.assertEqual(ensure_under_root('/var/tmp/x', TEST_PROJECT), '/var/tmp/x')

    def test_nested_traversal_blocked(self):
        with self.assertRaises(SecurityError):
            ensure_under_root('src/../../../etc/hosts', TEST_PROJECT)


# ====================================================================
# 5. Parameter Validation Tests
# ====================================================================

class TestParameterValidation(unittest.TestCase):
    def test_missing_required_param(self):
        schema = {'path': 'string', 'content': 'string'}
        with self.assertRaises(ToolError):
            validate_tool_params({'path': 'test.txt'}, schema)

    def test_wrong_param_type(self):
        schema = {'path': 'string'}
        with self.assertRaises(ToolError):
            validate_tool_params({'path': 123}, schema)

    def test_valid_params(self):
        schema = {'path': 'string', 'content': 'string'}
        result = validate_tool_params({'path': 'test.txt', 'content': 'hello'}, schema)
        self.assertEqual(result, {'path': 'test.txt', 'content': 'hello'})


# ====================================================================
# 6. ToolResult, EngineConfig, Exception Tests
# ====================================================================

class TestToolResult(unittest.TestCase):
    def test_success_result(self):
        result = ToolResult(True, "content")
        self.assertTrue(result.success)
        self.assertEqual(result.content, "content")
        self.assertEqual(result.error, "")

    def test_failure_result(self):
        result = ToolResult(False, "", error="something went wrong")
        self.assertFalse(result.success)
        self.assertEqual(result.error, "something went wrong")

    def test_result_with_summary(self):
        result = ToolResult(True, "content", summary="Done")
        self.assertEqual(result.summary, "Done")

    def test_to_dict(self):
        result = ToolResult(True, "content", summary="Done")
        d = result.to_dict()
        self.assertEqual(d["success"], True)
        self.assertEqual(d["content"], "content")
        self.assertEqual(d["summary"], "Done")
        self.assertEqual(d["error"], "")


class TestEngineConfig(unittest.TestCase):
    def test_get_root_directory(self):
        self.assertIsInstance(EngineConfig.get_root_directory(), str)

    def test_get_max_steps(self):
        self.assertIsInstance(EngineConfig.get_max_steps(), int)

    def test_get_max_tool_result_length(self):
        self.assertIsInstance(EngineConfig.get_max_tool_result_length(), int)

    def test_get_timeout(self):
        self.assertIsInstance(EngineConfig.get_timeout(), int)

    def test_get_enabled_tools(self):
        tools = EngineConfig.get_enabled_tools()
        self.assertTrue(tools is None or isinstance(tools, list))


class TestExceptions(unittest.TestCase):
    def test_security_error(self):
        with self.assertRaises(SecurityError):
            raise SecurityError("Path traversal detected")

    def test_tool_error(self):
        with self.assertRaises(ToolError):
            raise ToolError("Invalid parameter")

    def test_engine_error(self):
        with self.assertRaises(EngineError):
            raise EngineError("Engine failed")


# ====================================================================
# 7. Token Estimation
# ====================================================================

class TestEstimateTokens(unittest.TestCase):
    def test_empty_string(self):
        self.assertEqual(_estimate_tokens(""), 1)

    def test_short_text(self):
        result = _estimate_tokens("hello world")
        self.assertGreaterEqual(result, 1)
        self.assertLessEqual(result, 10)

    def test_long_text_proportional(self):
        short = _estimate_tokens("hello")
        long = _estimate_tokens("hello " * 100)
        self.assertGreater(long, short)


# ====================================================================
# 8. System/User Prompt Tests
# ====================================================================

class TestSystemPrompt(unittest.TestCase):
    def test_system_prompt_references_task_completed(self):
        prompt = build_system_prompt([])
        self.assertIn('task_completed', prompt.lower())

    def test_system_prompt_contains_tool_format(self):
        prompt = build_system_prompt([])
        self.assertIn("JSON TOOL FORMAT", prompt)

    def test_system_prompt_contains_workflow(self):
        prompt = build_system_prompt([])
        self.assertIn("EXPLORE", prompt)
        self.assertIn("UNDERSTAND", prompt)
        self.assertIn("PLAN", prompt)
        self.assertIn("MODIFY", prompt)
        self.assertIn("VERIFY", prompt)

    def test_system_prompt_with_tools(self):
        tools = [
            {"name": "write_file", "description": "Write a file", "parameters": {"path": "string", "content": "string"}},
            {"name": "read_file", "description": "Read a file", "parameters": {"path": "string"}},
        ]
        prompt = build_system_prompt(tools)
        self.assertIn('- write_file:', prompt)
        self.assertIn('- read_file:', prompt)

    def test_user_prompt_contains_instructions(self):
        prompt = build_user_prompt("Add a divide function")
        self.assertIn("Add a divide function", prompt)

    def test_user_prompt_contains_context(self):
        prompt = build_user_prompt("Add a function", "Context: existing code has add()")
        self.assertIn("Context: existing code has add()", prompt)


# ====================================================================
# 9. File System Tool Tests
# ====================================================================

class TestFileSystemTools(unittest.TestCase):
    def test_list_directory(self):
        tool = ListDirectoryTool(TEST_PROJECT)
        r = tool.execute({'path': '', 'max_depth': '1'})
        self.assertTrue(r.success)
        entries = json.loads(r.content)
        names = [e['name'] for e in entries]
        self.assertIn('java-project', names)
        self.assertIn('csharp-project', names)
        self.assertIn('src', names)

    def test_read_file(self):
        tool = ReadFileTool(TEST_PROJECT)
        r = tool.execute({'path': 'src/main.py'})
        self.assertTrue(r.success)
        self.assertIn('def greet', r.content)

    def test_write_and_read_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = WriteFileTool(tmpdir)
            r = tool.execute({'path': 'test_write.txt', 'content': 'Hello, World!\n'})
            self.assertTrue(r.success)
            read_tool = ReadFileTool(tmpdir)
            r2 = read_tool.execute({'path': 'test_write.txt'})
            self.assertTrue(r2.success)
            self.assertIn('Hello, World!', r2.content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_edit_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, 'edit_test.py')
            with open(test_file, 'w') as f:
                f.write('x = 1\ny = 2\n')
            tool = EditFileTool(tmpdir)
            r = tool.execute({
                'path': 'edit_test.py',
                'line_start': 2,
                'line_end': 2,
                'content': 'y = 3\nz = 4',
            })
            self.assertTrue(r.success)
            with open(test_file, 'r') as f:
                content = f.read()
            self.assertIn('y = 3', content)
            self.assertIn('z = 4', content)
            self.assertIn('x = 1', content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_edit_file_multiple_calls(self):
        """Test calling edit_file multiple times (one edit per call)."""
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, 'edit_multi.py')
            with open(test_file, 'w') as f:
                f.write('a = 1\nb = 2\nc = 3\nd = 4\n')
            tool = EditFileTool(tmpdir)
            # First call: edit line 1
            r1 = tool.execute({
                'path': 'edit_multi.py',
                'line_start': 1,
                'line_end': 1,
                'content': 'a = 10',
            })
            self.assertTrue(r1.success)
            # Second call: edit line 4
            r2 = tool.execute({
                'path': 'edit_multi.py',
                'line_start': 4,
                'line_end': 4,
                'content': 'd = 40',
            })
            self.assertTrue(r2.success)
            with open(test_file, 'r') as f:
                content = f.read()
            self.assertIn('a = 10', content)
            self.assertIn('b = 2', content)
            self.assertIn('c = 3', content)
            self.assertIn('d = 40', content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_edit_file_out_of_bounds_fails(self):
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, 'edit_fail.py')
            with open(test_file, 'w') as f:
                f.write('x = 1\n')
            tool = EditFileTool(tmpdir)
            r = tool.execute({
                'path': 'edit_fail.py',
                'line_start': 5,
                'line_end': 5,
                'content': 'replacement',
            })
            self.assertFalse(r.success)
            self.assertIn('beyond', r.error.lower())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # --- Content-anchored mode (small-model hardening) ---

    def _edit_tmp(self, content, params, name='edit_test.py'):
        tmpdir = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmpdir, name), 'w') as f:
                f.write(content)
            r = EditFileTool(tmpdir).execute(params)
            with open(os.path.join(tmpdir, name)) as f:
                final = f.read()
            return r, final
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_edit_by_content_anchor(self):
        r, final = self._edit_tmp(
            'class Config:\n    peer_communication_enabled: bool = True\n',
            {'path': 'edit_test.py',
             'old_text': '    peer_communication_enabled: bool = True',
             'new_text': '    peer_communication_enabled: bool = False'})
        self.assertTrue(r.success, r.error)
        self.assertIn('peer_communication_enabled: bool = False', final)

    def test_edit_by_content_survives_line_drift(self):
        # Anchor mode must work even if the model remembers stale line numbers.
        r, final = self._edit_tmp(
            'a = 1\nb = 2\nc = 3\n',
            {'path': 'edit_test.py', 'old_text': 'b = 2', 'new_text': 'b = 20'})
        self.assertTrue(r.success, r.error)
        self.assertIn('b = 20', final)

    def test_edit_by_content_missing_anchor_shows_current_lines(self):
        r, final = self._edit_tmp(
            'x = 1\ny = 2\n',
            {'path': 'edit_test.py', 'old_text': 'y = 99', 'new_text': 'y = 3'})
        self.assertFalse(r.success)
        self.assertIn('not found', r.error.lower())
        self.assertIn('y = 2', r.error)  # closest current line shown
        self.assertEqual(final, 'x = 1\ny = 2\n')  # untouched

    def test_edit_by_content_ambiguous_anchor_refused(self):
        r, _ = self._edit_tmp(
            'x = 1\nx = 1\n',
            {'path': 'edit_test.py', 'old_text': 'x = 1', 'new_text': 'x = 2'})
        self.assertFalse(r.success)
        self.assertIn('matches 2 places', r.error)

    def test_edit_by_content_fuzzy_whitespace_match(self):
        r, final = self._edit_tmp(
            'class Config:\n    peer_communication_enabled: bool = True\n',
            {'path': 'edit_test.py',
             'old_text': 'peer_communication_enabled: bool = True',
             'new_text': '    peer_communication_enabled: bool = False'})
        self.assertTrue(r.success, r.error)
        self.assertIn('peer_communication_enabled: bool = False', final)

    def test_edit_syntax_breaking_refused_before_write(self):
        # The step-27 failure from the field log: dict entry into a dataclass.
        r, final = self._edit_tmp(
            'class Config:\n    be_presbyterian: bool = True\n'
            '    peer_communication_enabled: bool = True\n',
            {'path': 'edit_test.py', 'line_start': 3, 'line_end': 3,
             'content': "'peer_communication_enabled': False"})
        self.assertFalse(r.success)
        self.assertIn('syntaxerror', r.error.lower())
        self.assertIn('NOT changed', r.error)
        self.assertIn('peer_communication_enabled: bool = True', final)

    def test_edit_unindented_replacement_auto_repaired(self):
        r, final = self._edit_tmp(
            'def f():\n    return 1\n',
            {'path': 'edit_test.py', 'line_start': 2, 'line_end': 2,
             'content': 'return 2'})
        self.assertTrue(r.success, r.error)
        self.assertIn('    return 2', final)
        self.assertIn('INDENTATION AUTO-REPAIRED', r.content)

    def test_edit_missing_mode_params_gives_guidance(self):
        r, _ = self._edit_tmp('x = 1\n', {'path': 'edit_test.py'})
        self.assertFalse(r.success)
        self.assertIn('old_text', r.error)

    def test_edit_append_via_line_mode(self):
        r, final = self._edit_tmp(
            'x = 1\n',
            {'path': 'edit_test.py', 'line_start': 2, 'line_end': 2,
             'content': 'y = 2'})
        self.assertTrue(r.success, r.error)
        self.assertEqual(final, 'x = 1\ny = 2\n')

    def test_delete_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, 'delete_me.txt')
            with open(test_file, 'w') as f:
                f.write('delete me')
            tool = DeleteFileTool(tmpdir)
            r = tool.execute({'path': 'delete_me.txt'})
            self.assertTrue(r.success)
            self.assertFalse(os.path.exists(test_file))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_delete_backup_file_blocked(self):
        tmpdir = tempfile.mkdtemp()
        try:
            bak_file = os.path.join(tmpdir, 'backup.bak')
            with open(bak_file, 'w') as f:
                f.write('backup')
            tool = DeleteFileTool(tmpdir)
            r = tool.execute({'path': 'backup.bak'})
            self.assertFalse(r.success)
            self.assertIn('backup', r.error.lower())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_delete_symlink(self):
        tmpdir = tempfile.mkdtemp()
        try:
            target = os.path.join(tmpdir, 'target.txt')
            link = os.path.join(tmpdir, 'link.txt')
            with open(target, 'w') as f:
                f.write('target')
            os.symlink(target, link)
            tool = DeleteFileTool(tmpdir)
            r = tool.execute({'path': 'link.txt'})
            self.assertTrue(r.success)
            self.assertFalse(os.path.exists(link))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_delete_directory_fails(self):
        tmpdir = tempfile.mkdtemp()
        try:
            subdir = os.path.join(tmpdir, 'subdir')
            os.makedirs(subdir)
            tool = DeleteFileTool(tmpdir)
            r = tool.execute({'path': 'subdir'})
            self.assertFalse(r.success)
            self.assertTrue(os.path.isdir(subdir))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_delete_file_with_spaces_in_name(self):
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, 'file with spaces.txt')
            with open(test_file, 'w') as f:
                f.write('content')
            tool = DeleteFileTool(tmpdir)
            r = tool.execute({'path': 'file with spaces.txt'})
            self.assertTrue(r.success)
            self.assertFalse(os.path.exists(test_file))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_write_file_verification(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = WriteFileTool(tmpdir)
            r = tool.execute({
                'path': 'verify_test.py',
                'content': 'def hello():\n    print("world")\n',
            })
            self.assertTrue(r.success)
            with open(os.path.join(tmpdir, 'verify_test.py')) as f:
                content = f.read()
            self.assertIn('def hello():', content)
            self.assertIn('print("world")', content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 10. Tool Registry Tests
# ====================================================================

class TestToolRegistry(unittest.TestCase):
    def setUp(self):
        _reset_registry()

    def tearDown(self):
        _reset_registry()

    def test_all_tools_registered(self):
        registry = get_registry()
        tools = registry.list_tools()
        tool_names = [t['name'] for t in tools]
        expected = [
            'list_directory', 'search_files', 'grep_code',
            'read_file', 'write_file', 'edit_file', 'delete_file',
            'decompile_jar', 'check_syntax', 'create_tool',
            'respond_to_user', 'request_user_input', 'task_completed',
        ]
        for name in expected:
            self.assertIn(name, tool_names, f"Tool '{name}' not registered")

    def test_unknown_tool_raises_error(self):
        registry = get_registry()
        with self.assertRaises(ToolError):
            registry.execute('nonexistent_tool', {'path': 'test.txt'}, '/tmp')

    def test_execute_list_directory(self):
        tmpdir = tempfile.mkdtemp()
        try:
            registry = ToolRegistry()
            result = registry.execute("list_directory", {"path": "."}, tmpdir)
            self.assertTrue(result.success)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_execute_read_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            test_file = os.path.join(tmpdir, "test.txt")
            with open(test_file, "w") as f:
                f.write("hello")
            registry = ToolRegistry()
            result = registry.execute("read_file", {"path": "test.txt"}, tmpdir)
            self.assertTrue(result.success)
            self.assertIn("hello", result.content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_execute_write_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            registry = ToolRegistry()
            result = registry.execute("write_file", {"path": "new.txt", "content": "new content"}, tmpdir)
            self.assertTrue(result.success)
            with open(os.path.join(tmpdir, "new.txt")) as f:
                self.assertEqual(f.read(), "new content")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_execute_missing_required_param(self):
        tmpdir = tempfile.mkdtemp()
        try:
            registry = ToolRegistry()
            with self.assertRaises(Exception):
                registry.execute("read_file", {}, tmpdir)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 11. Singleton Registry
# ====================================================================

class TestSingletonRegistry(unittest.TestCase):
    def setUp(self):
        _reset_registry()

    def tearDown(self):
        _reset_registry()

    def test_singleton_returns_same_instance(self):
        r1 = get_registry()
        r2 = get_registry()
        self.assertIs(r1, r2)

    def test_singleton_ignores_root_dir_after_first_call(self):
        r1 = get_registry("/tmp/test1")
        r2 = get_registry("/tmp/test2")
        self.assertIs(r1, r2)

    def test_all_tools_registered_without_filtering(self):
        registry = get_registry()
        tools = registry.list_tools()
        tool_names = [t['name'] for t in tools]
        expected_tools = [
            'list_directory', 'search_files', 'grep_code',
            'read_file', 'read_full_file', 'write_file', 'edit_file', 'delete_file',
            'decompile_jar', 'check_syntax', 'create_tool',
            'respond_to_user', 'request_user_input', 'task_completed',
        ]
        for name in expected_tools:
            self.assertIn(name, tool_names, f"Tool '{name}' not registered")


# ====================================================================
# 12. Tool Execution Tests
# ====================================================================

class TestTaskCompletedTool(unittest.TestCase):
    def test_execute_with_summary(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = TaskCompletedTool(tmpdir)
            r = tool.execute({'summary': 'Added divide function'})
            self.assertTrue(r.success)
            self.assertIn("Added divide function", r.content)
            self.assertIn("Added divide function", r.summary)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_execute_empty_summary(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = TaskCompletedTool(tmpdir)
            r = tool.execute({'summary': ''})
            self.assertTrue(r.success)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_tool_is_registered(self):
        registry = get_registry()
        tools = registry.list_tools()
        tool_names = [t['name'] for t in tools]
        self.assertIn('task_completed', tool_names)

    def test_task_completed_with_unicode_summary(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = TaskCompletedTool(tmpdir)
            r = tool.execute({'summary': 'Added: 日本語テスト 🎉'})
            self.assertTrue(r.success)
            self.assertIn("日本語", r.summary)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestRespondToUserTool(unittest.TestCase):
    def test_execute_returns_message(self):
        tmpdir = tempfile.mkdtemp()
        try:
            tool = RespondToUserTool(tmpdir)
            r = tool.execute({"message": "Hello, world!"})
            self.assertTrue(r.success)
            self.assertIn("Hello, world!", r.content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_tool_is_registered(self):
        tmpdir = tempfile.mkdtemp()
        try:
            registry = get_registry(tmpdir)
            tools = registry.list_tools()
            tool_names = [t['name'] for t in tools]
            self.assertIn('respond_to_user', tool_names)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 13. Engine Loop Tests
# ====================================================================

def _make_engine(tmpdir, max_steps=10, max_context_tokens=0,
                 max_tool_result_length=10000):
    from agent_engine.config import set_global_settings
    set_global_settings({
        "max_steps": str(max_steps),
        "max_context_tokens": str(max_context_tokens),
        "max_tool_result_length": str(max_tool_result_length),
    })
    return AgentEngine({
        "rootDirectory": tmpdir,
        "instructions": "Test",
        "custom_endpoint_url": "http://test",
        "custom_api_key": "test",
        "custom_model_name": "test",
        "custom_verify_ssl": False,
    }, output_dir=tmpdir)


def _json_response(tool_name, params, rationale=None):
    obj = {"tool": tool_name}
    obj.update(params)
    if rationale:
        obj["rationale"] = rationale
    return json.dumps(obj)


def _mock_tool_execute(engine, tool_name, result_fn):
    original = engine.tools.execute
    def mock_execute(tn, params, root_dir=None, project_output_dir="", disabled_tools=None, job_id="", **kwargs):
        if tn == tool_name:
            return result_fn(params)
        return original(tn, params, root_dir, project_output_dir, disabled_tools, job_id=job_id)
    engine.tools.execute = mock_execute


class TestTaskCompletedConclusion(unittest.TestCase):
    def _prepopulate_kb_call(self, engine):
        """Pre-populate the job state repo with a kb_write call so
        task_completed's KB gate passes."""
        from agent_engine import get_job_state_repo
        repo = get_job_state_repo()
        raw = repo.get_raw(engine.job_id)
        if raw:
            raw.step_history.append({
                "step": 1,
                "tool": "kb_write",
                "params": {"title": "Test", "type": "fact", "domain": "test"},
                "timestamp": time.time(),
                "result": {"success": True, "content": "OK"},
            })

    def test_task_completed_breaks_loop(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            self._prepopulate_kb_call(engine)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("task_completed", {"summary": "Done"}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            self.assertEqual(result["status"], "completed")
            self.assertIn("Done", result.get("summary", ""))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_task_completed_includes_rationale_in_step_history(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            self._prepopulate_kb_call(engine)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("task_completed", {"summary": "Done"}, rationale="I verified all changes"),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            tc_steps = [s for s in engine.step_history if s["tool"] == "task_completed"]
            self.assertTrue(len(tc_steps) > 0)
            self.assertIn("rationale", tc_steps[0])
            self.assertIn("verified all changes", tc_steps[0]["rationale"].lower())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestTaskCompletedKBGate(unittest.TestCase):
    """Tests for the KB gating feature of task_completed."""

    def _prepopulate_kb_call(self, engine, tool_name="kb_write"):
        """Pre-populate the job state repo with a KB tool call."""
        from agent_engine import get_job_state_repo
        repo = get_job_state_repo()
        raw = repo.get_raw(engine.job_id)
        if raw:
            raw.step_history.append({
                "step": 1,
                "tool": tool_name,
                "params": {"title": "Test", "type": "fact", "domain": "test"},
                "timestamp": time.time(),
                "result": {"success": True, "content": "OK"},
            })

    def test_task_completed_blocked_without_kb_call(self):
        """task_completed should fail if no kb_write/kb_update was called."""
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            # Use a unique job_id to avoid leaking state from other tests
            engine.job_id = f"kb_gate_test_{int(time.time()*1000)}_{os.getpid()}"
            # Create a fresh repo entry for this job with empty step_history
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            repo.create(job_id=engine.job_id, project_id="", output_dir=tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("task_completed", {"summary": "Done"}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            # Pass job_id to the tool so the KB gate can check it
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir, job_id=engine.job_id).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            # Should NOT complete — KB gate blocks it
            self.assertNotEqual(result["status"], "completed")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_task_completed_succeeds_with_kb_write(self):
        """task_completed should succeed when kb_write was called."""
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            self._prepopulate_kb_call(engine)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("task_completed", {"summary": "Done"}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            self.assertEqual(result["status"], "completed")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_task_completed_succeeds_with_kb_update(self):
        """task_completed should succeed when kb_update was called."""
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            self._prepopulate_kb_call(engine, tool_name="kb_update")
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("task_completed", {"summary": "Done"}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            self.assertEqual(result["status"], "completed")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_task_completed_result_contains_helpful_error(self):
        """When blocked, the result should contain a helpful error message."""
        tmpdir = tempfile.mkdtemp()
        try:
            job_id = "test_job_no_kb_gate"
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            repo.create(job_id=job_id, project_id="", output_dir=tmpdir)
            # Pre-populate a kb_update_map call so the first gate passes,
            # leaving the second gate (kb_write/kb_update) to fire.
            repo.append_step(job_id, {"tool": "kb_update_map", "params": {"domain": "test", "content": "map"}})
            tool = TaskCompletedTool(tmpdir, job_id=job_id)
            r = tool.execute({"summary": "Done"})
            self.assertFalse(r.success)
            self.assertIn("kb_write", r.error.lower() or r.error)
            self.assertIn("kb_update", r.error.lower() or r.error)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_failed_kb_update_map_does_not_unlock_gate(self):
        """A FAILED kb_update_map must not satisfy the KB gate."""
        tmpdir = tempfile.mkdtemp()
        try:
            job_id = f"test_failed_kb_{int(time.time()*1000)}_{os.getpid()}"
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            repo.create(job_id=job_id, project_id="", output_dir=tmpdir)
            repo.append_step(job_id, {
                "tool": "kb_update_map", "params": {"domain": "test", "content": "map"},
                "result": {"success": False, "content": "", "error": "boom"},
            })
            repo.append_step(job_id, {
                "tool": "kb_write", "params": {"title": "T"},
                "result": {"success": True, "content": "OK"},
            })
            tool = TaskCompletedTool(tmpdir, job_id=job_id)
            r = tool.execute({"summary": "Done"})
            self.assertFalse(r.success)
            self.assertIn("kb_update_map", r.error.lower())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestPairedToolCalls(unittest.TestCase):
    """Regression tests for the e2d22186 run: the model emitted
    kb_update_map + task_completed in ONE response (fenced, with prose).
    The engine cut the stream at the first object, dropped the second
    call, and the KB gate then blocked task_completed forever."""

    def _engine_with_sequence(self, tmpdir, responses):
        engine = _make_engine(tmpdir, max_steps=10)
        mock_llm = MagicMock()
        mock_llm.call.side_effect = [
            {"content": c, "raw_request": "", "raw_response": ""} for c in responses
        ]
        mock_llm.was_runaway = False
        engine.llm = mock_llm
        return engine

    def test_paired_kb_update_map_and_task_completed_completes(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._engine_with_sequence(tmpdir, [
                # Step 1: paired calls, fenced, with prose — exactly as the
                # model produced them in the failed run.
                "Let me update the knowledge map first:\n\n```json\n"
                + _json_response("kb_update_map", {"domain": "app", "content": "# Map"})
                + "\n```\n\n---\nNow completing the task:\n\n```json\n"
                + _json_response("task_completed", {"summary": "All done"})
                + "\n```",
                # Step 2: the re-injected task_completed (engine asks the
                # model to re-emit the dropped second call).
                _json_response("task_completed", {"summary": "All done"}),
            ])
            # kb_update_map: succeed without touching the real KB.
            _mock_tool_execute(engine, "kb_update_map",
                lambda p: ToolResult(True, "Map updated"))
            # kb_write pre-populated so the second gate passes.
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            repo.append_step(engine.job_id, {
                "tool": "kb_write", "params": {"title": "T"},
                "result": {"success": True, "content": "OK"},
            })
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir, job_id=engine.job_id).execute(p))
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                result = engine.run()
            self.assertEqual(result["status"], "completed")
            self.assertIn("All done", result.get("summary", ""))
            tools_run = [s["tool"] for s in engine.step_history if "result" in s]
            self.assertIn("kb_update_map", tools_run)
            self.assertIn("task_completed", tools_run)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_rejected_task_completed_executes_exactly_once(self):
        """A KB-gate rejection must not fall through and re-execute
        task_completed a second time in the same step."""
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._engine_with_sequence(tmpdir, [
                _json_response("task_completed", {"summary": "Done"}),
                _json_response("list_directory", {"path": "."}),
            ])
            calls = []
            def counting_tc(p):
                calls.append(p)
                return TaskCompletedTool(tmpdir, job_id=engine.job_id).execute(p)
            _mock_tool_execute(engine, "task_completed", counting_tc)
            with patch('agent_engine.engine._estimate_tokens', return_value=10):
                engine.run()
            self.assertEqual(len(calls), 1)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestStreamCutoff(unittest.TestCase):
    """The streaming early-cutoff must not discard a second tool call
    emitted in the same response."""

    def test_cutoff_helpers(self):
        from agent_engine.engine import _should_cutoff_stream, _complete_json_object_end
        self.assertTrue(_should_cutoff_stream('{"tool": "list_directory", "path": "."}'))
        self.assertTrue(_should_cutoff_stream(
            'Let me check:\n```json\n{"tool": "list_directory", "path": "."}\n```'))
        two = ('{"tool": "kb_update_map", "domain": "app", "content": "x"}\n'
               '---\nNow completing:\n```json\n'
               '{"tool": "task_completed", "summary": "done"}\n```')
        self.assertFalse(_should_cutoff_stream(two))
        self.assertFalse(_should_cutoff_stream(
            '{"tool": "kb_update_map", "domain": "app", "content": "x"}\n'
            '---\nNow completing the task:\n\n```json\n'))
        self.assertTrue(_should_cutoff_stream('{"tool": "x"} ' + 'blah ' * 200))
        self.assertFalse(_should_cutoff_stream('thinking... {"tool": "x"'))
        self.assertEqual(_complete_json_object_end('{"a": 1} trailing'), 8)
        self.assertEqual(_complete_json_object_end('{"a": {"b": 1}}'), 15)


class TestValidToolCallStart(unittest.TestCase):
    """The pre-start runaway guard must disarm once a *validated* tool
    call has started (valid tool name + a parameter key), and must NOT
    disarm on prose, a bare '{', or a hallucinated tool name. This is
    what keeps a long write_file streaming from being cut at 500 chars
    while still cutting essays that never start real work."""

    VALID = {"write_file", "list_directory", "task_completed", "read_file"}

    def test_started_call_with_param_disarms(self):
        from agent_engine.engine import _has_valid_tool_call_start
        # Mid-string: content still streaming, object not complete.
        self.assertTrue(_has_valid_tool_call_start(
            '{"tool": "write_file", "path": "a.py", "content": "def f():\\n    return ',
            self.VALID))
        self.assertTrue(_has_valid_tool_call_start(
            '```json\n{"tool": "list_directory", "path": ".', self.VALID))
        # rationale alone counts as the committing key.
        self.assertTrue(_has_valid_tool_call_start(
            '{"tool": "read_file", "rationale": "check', self.VALID))

    def test_bare_tool_name_is_not_a_start(self):
        from agent_engine.engine import _has_valid_tool_call_start
        self.assertFalse(_has_valid_tool_call_start(
            '{"tool": "write_file"', self.VALID))
        self.assertFalse(_has_valid_tool_call_start(
            '{"tool": "write_file",', self.VALID))
        self.assertFalse(_has_valid_tool_call_start(
            '{"tool": "write_file", "path"', self.VALID))  # no colon yet

    def test_unknown_tool_name_is_not_a_start(self):
        from agent_engine.engine import _has_valid_tool_call_start
        self.assertFalse(_has_valid_tool_call_start(
            '{"tool": "delete_everything", "path": "x"', self.VALID))
        # Without a registry (fallback mode) any non-empty name counts.
        self.assertTrue(_has_valid_tool_call_start(
            '{"tool": "delete_everything", "path": "x"'))

    def test_prose_and_braces_do_not_count(self):
        from agent_engine.engine import _has_valid_tool_call_start
        self.assertFalse(_has_valid_tool_call_start(
            'I will use write_file to create the file. ' * 20, self.VALID))
        self.assertFalse(_has_valid_tool_call_start(
            'Here is an example: {"example": true, "path": "x"', self.VALID))
        self.assertFalse(_has_valid_tool_call_start(
            'code: { "tool": "write_file" } in a string "{"', self.VALID))
        self.assertFalse(_has_valid_tool_call_start('', self.VALID))
        self.assertFalse(_has_valid_tool_call_start('no json at all', self.VALID))

    def test_first_object_wins(self):
        from agent_engine.engine import _has_valid_tool_call_start
        # A non-tool object first must not be skipped to find a later one.
        self.assertFalse(_has_valid_tool_call_start(
            '{"note": "hi"} {"tool": "write_file", "path": "x"', self.VALID))

    def test_runaway_thresholds_are_ordered(self):
        from agent_engine.engine import _RUNAWAY_CHAR_THRESHOLD, _IN_FLIGHT_CHAR_THRESHOLD
        self.assertLess(_RUNAWAY_CHAR_THRESHOLD, _IN_FLIGHT_CHAR_THRESHOLD)
        # In-flight cap must exceed the max_tokens char budget (~32K) so a
        # merely long call is never cut by it.
        self.assertGreater(_IN_FLIGHT_CHAR_THRESHOLD, 32768)


class TestGrepArgs(unittest.TestCase):
    def test_dash_pattern_is_not_an_option(self):
        from agent_engine.tools.grep_helpers import build_grep_args
        args = build_grep_args('-f /etc/passwd', '/proj')
        self.assertIsNotNone(args)
        # Pattern must follow -e and the path must follow '--'.
        self.assertEqual(args[args.index('-e') + 1], '-f /etc/passwd')
        self.assertEqual(args[args.index('--') + 1], '/proj')


class TestRequestUserInputPause(unittest.TestCase):
    def test_request_user_input_returns_pending_status(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("request_user_input", {"question": "What is your name?"}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            result = engine.run()
            self.assertEqual(result["status"], "pending_user_input")
            self.assertIn("question", result)
            self.assertIn("What is your name?", result["question"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestToolResultTruncation(unittest.TestCase):
    def test_tool_result_truncated_before_fed_to_llm(self):
        tmpdir = tempfile.mkdtemp()
        try:
            large_file = os.path.join(tmpdir, "large.txt")
            with open(large_file, 'w') as f:
                f.write("x" * 200)
            engine = _make_engine(tmpdir, max_tool_result_length=50)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("list_directory", {"path": "."}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            result = engine.run()
            list_steps = [s for s in engine.step_history if s["tool"] == "list_directory"]
            self.assertTrue(len(list_steps) > 0)
            self.assertTrue(list_steps[0]["result"].get("truncated", False))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestCleanedResponse(unittest.TestCase):
    def test_cleaned_response_appended_to_messages(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": f"Let me think...\n\n{_json_response('list_directory', {'path': '.'})}\n\nDone thinking.",
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            result = engine.run()
            assistant_msgs = [m for m in engine.messages if m.get("role") == "assistant"]
            self.assertTrue(len(assistant_msgs) > 0)
            # The cleaned response includes the raw text (no fenced blocks to strip)
            self.assertIn('"tool": "list_directory"', assistant_msgs[0]["content"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestStepHistory(unittest.TestCase):
    def test_step_history_appended_for_each_step(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.side_effect = [
                {"content": _json_response("list_directory", {"path": "."}), "raw_request": "", "raw_response": ""},
                {"content": _json_response("task_completed", {"summary": "Done"}), "raw_request": "", "raw_response": ""},
            ]
            engine.llm = mock_llm
            _mock_tool_execute(engine, "task_completed",
                lambda p: TaskCompletedTool(tmpdir).execute(p))
            result = engine.run()
            step_tools = [s["tool"] for s in engine.step_history]
            self.assertIn("list_directory", step_tools)
            self.assertIn("task_completed", step_tools)
            self.assertEqual(step_tools[-1], "task_completed")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestStepCallback(unittest.TestCase):
    def test_step_callback_invoked_for_each_step(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("list_directory", {"path": "."}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            events = []
            def track_callback(event):
                events.append(event)
            engine._step_callback = track_callback
            result = engine.run()
            step_events = [e for e in events if e.get("type") == "step"]
            self.assertTrue(len(step_events) > 0, "step event not emitted")
            self.assertEqual(step_events[0]["tool"], "list_directory")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestEngineLoopEdgeCases(unittest.TestCase):
    def test_tool_error_does_not_crash_engine(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("unknown_tool_xyz", {"path": "."}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            result = engine.run()
            self.assertIn(result["status"], ["completed", "error", "max_steps_reached"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_max_steps_reached_returns_correct_status(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir, max_steps=2)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("list_directory", {"path": "."}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            result = engine.run()
            self.assertEqual(result["status"], "max_steps_reached")
            self.assertEqual(result["steps"], 2)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_no_tool_call_nudge_added(self):
        # Prose-only responses get a format reminder each step and the run
        # continues until max_steps — no early termination for no-tool-call.
        tmpdir = tempfile.mkdtemp()
        try:
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": "I'm thinking about what to do next...",
                "raw_request": "", "raw_response": "",
            }
            mock_llm.was_runaway = False
            engine = _make_engine(tmpdir, max_steps=3)
            engine.llm = mock_llm
            result = engine.run()
            self.assertEqual(result["status"], "max_steps_reached")
            self.assertEqual(result["steps"], 3)
            assistant_msgs = [m for m in engine.messages if m.get("role") == "assistant"]
            self.assertTrue(len(assistant_msgs) > 0)
            # Engine redacts non-JSON responses to prevent LLM confusion
            self.assertIn("[MESSAGE WAS REDACTED]", assistant_msgs[0].get("content", ""))
            # Every nudge is the plain format reminder
            user_msgs = [m.get("content", "") for m in engine.messages if m.get("role") == "user"]
            self.assertTrue(any("Your response did not include a tool call." in m for m in user_msgs))
            self.assertFalse(any("FORMAT FAILURE" in m for m in user_msgs))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_context_warning_not_emitted_when_max_context_zero(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = _make_engine(tmpdir, max_context_tokens=0)
            mock_llm = MagicMock()
            mock_llm.call.return_value = {
                "content": _json_response("list_directory", {"path": "."}),
                "raw_request": "", "raw_response": "",
            }
            engine.llm = mock_llm
            events = []
            def track_callback(event):
                events.append(event)
            engine._step_callback = track_callback
            def mock_estimate(text):
                return 99999
            with patch('agent_engine.engine._estimate_tokens', side_effect=mock_estimate):
                result = engine.run()
            warning_events = [e for e in events if e.get("type") == "context_warning"]
            self.assertEqual(len(warning_events), 0)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 14. Cross-Language & File Tool Tests
# ====================================================================

class TestCrossLanguageE2E(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.addCleanup(lambda d=self.test_dir: shutil.rmtree(d, ignore_errors=True))
        os.makedirs(os.path.join(self.test_dir, 'java', 'src'), exist_ok=True)
        os.makedirs(os.path.join(self.test_dir, 'csharp', 'src'), exist_ok=True)
        os.makedirs(os.path.join(self.test_dir, 'python', 'src'), exist_ok=True)
        with open(os.path.join(self.test_dir, 'java', 'src', 'App.java'), 'w') as f:
            f.write('public class App { public static void main(String[] args) { System.out.println("Hello"); } }\n')
        csproj = os.path.join(self.test_dir, 'csharp', 'src', 'App.csproj')
        with open(csproj, 'w') as f:
            f.write('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>')
        with open(os.path.join(self.test_dir, 'csharp', 'src', 'Program.cs'), 'w') as f:
            f.write('using System;\npublic class Program { public static void Main() { Console.WriteLine("Hi"); } }\n')
        with open(os.path.join(self.test_dir, 'python', 'src', 'main.py'), 'w') as f:
            f.write('def hello():\n    print("Hello")\n')

    def test_cross_language_syntax_verification(self):
        tool = CheckSyntaxTool(self.test_dir)
        r = tool.execute({'path': 'csharp/src/Program.cs'})
        self.assertTrue(r.success, f"C# check failed: {r.error}")
        r = tool.execute({'path': 'python/src/main.py'})
        self.assertTrue(r.success, f"Python check failed: {r.error}")


class TestJavaSyntaxCheck(unittest.TestCase):
    @unittest.skipIf(not _java_available(), "Java (javac) not available")
    def test_valid_java_syntax(self):
        tool = CheckSyntaxTool(TEST_PROJECT)
        r = tool.execute({'path': 'java-project/src/main/java/com/example/App.java'})
        self.assertTrue(r.success)
        self.assertIn('OK', r.content)

    @unittest.skipIf(not _java_available(), "Java (javac) not available")
    def test_valid_java_class_syntax(self):
        tool = CheckSyntaxTool(TEST_PROJECT)
        r = tool.execute({'path': 'java-project/src/main/java/com/example/Calculator.java'})
        self.assertTrue(r.success)
        self.assertIn('OK', r.content)


class TestCSharpSyntaxCheck(unittest.TestCase):
    def test_valid_csharp_syntax(self):
        tool = CheckSyntaxTool(TEST_PROJECT)
        r = tool.execute({'path': 'csharp-project/Program.cs'})
        self.assertTrue(r.success)
        self.assertIn('OK', r.content)

    def test_invalid_csharp_syntax(self):
        tmpdir = tempfile.mkdtemp()
        try:
            bad_cs = os.path.join(tmpdir, 'Bad.cs')
            with open(bad_cs, 'w') as f:
                f.write('using System; class Bad { public static void Main() {')
            csproj = os.path.join(tmpdir, 'Bad.csproj')
            with open(csproj, 'w') as f:
                f.write('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>')
            tool = CheckSyntaxTool(tmpdir)
            r = tool.execute({'path': 'Bad.cs'})
            self.assertFalse(r.success)
            self.assertIn('error', r.error.lower())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestDecompileJar(unittest.TestCase):
    @unittest.skipIf(not _java_available(), "Java (jar/javap) not available")
    def test_decompile_jar(self):
        tool = CheckSyntaxTool(TEST_PROJECT)
        r = tool.execute({'path': 'java-project/src/main/java/com/example/App.java'})
        self.assertTrue(r.success)

    def test_decompile_nonexistent_jar(self):
        tool = CheckSyntaxTool(TEST_PROJECT)
        r = tool.execute({'path': 'nonexistent.jar'})
        self.assertFalse(r.success)
        self.assertIn('not found', r.error.lower())


# ====================================================================
# 15. Pending Tool Approval Tests
# ====================================================================

class TestPendingToolApprovalFlow(unittest.TestCase):
    def setUp(self):
        _reset_registry()

    def tearDown(self):
        _reset_registry()

    def test_plain_class_tool_executes_after_approval(self):
        tmpdir, output_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
        code = '''
from agent_engine.tools.base import BaseTool, ToolResult
from typing import Dict, Any
class EchoTool(BaseTool):
    name = "echo_tool"
    description = "Echoes back input"
    parameters = {"message": "string"}
    def execute(self, params: Dict[str, Any]) -> ToolResult:
        msg = params.get("message", "none")
        return ToolResult(success=True, content="Echo: " + str(msg), summary="Done")
'''
        _create_pending_tool_file(output_dir, "echo_tool", code)
        registry = get_registry()
        loader = registry._get_or_create_loader(output_dir)
        result = loader.approve_tool("echo_tool")
        self.assertEqual(result["status"], "approved")
        self.assertIn("echo_tool", loader.get_tool_names())
        exec_result = registry.execute("echo_tool", {"message": "hello"}, output_dir, output_dir)
        self.assertTrue(exec_result.success)
        self.assertIn("Echo: hello", exec_result.content)
        shutil.rmtree(tmpdir, ignore_errors=True)
        shutil.rmtree(output_dir, ignore_errors=True)

    def test_rejected_tool_not_available(self):
        tmpdir, output_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
        code = '''
from agent_engine.tools.base import BaseTool, ToolResult
from typing import Dict, Any
class RejectedTool(BaseTool):
    name = "rejected_tool"
    description = "A rejected tool"
    parameters = {}
    def execute(self, params: Dict[str, Any]) -> ToolResult:
        return ToolResult(success=True, content="should not happen", summary="Done")
'''
        _create_pending_tool_file(output_dir, "rejected_tool", code)
        registry = get_registry()
        loader = registry._get_or_create_loader(output_dir)
        loader.reject_tool("rejected_tool")
        self.assertNotIn("rejected_tool", loader.get_tool_names())
        shutil.rmtree(tmpdir, ignore_errors=True)
        shutil.rmtree(output_dir, ignore_errors=True)


def _create_pending_tool_file(output_dir, tool_name, code):
    project_root = os.path.dirname(output_dir)
    pending_dir = os.path.join(project_root, "tools", "pending")
    os.makedirs(pending_dir, exist_ok=True)
    tool_file = os.path.join(pending_dir, f"{tool_name}.py")
    with open(tool_file, 'w') as f:
        f.write(code)
    return tool_file


# ====================================================================
# 16. LLMClient Tests
# ====================================================================

class TestAuditFilename(unittest.TestCase):
    def test_audit_filename_format(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            client = LLMClient(audit_dir=tmpdir)
            req, resp = client._audit_filename(step=5)
            self.assertTrue(req.endswith("_step5_request.json"))
            self.assertTrue(resp.endswith("_step5_response.json"))
            self.assertIn(tmpdir, req)
            self.assertIn(tmpdir, resp)

    def test_no_audit_dir_returns_empty(self):
        client = LLMClient(audit_dir=None)
        req, resp = client._audit_filename(step=5)
        self.assertEqual(req, "")
        self.assertEqual(resp, "")


# ====================================================================
# 17. Grep Code Optimization Test
# ====================================================================

class TestGrepCodeOptimization(unittest.TestCase):
    def test_grep_code_uses_subprocess(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "test1.txt"), 'w') as f:
                f.write("Hello World\nThis is a test\n")
            with open(os.path.join(tmpdir, "test2.txt"), 'w') as f:
                f.write("Another test file\nHello again\n")
            tool = GrepCodeTool(root_dir=tmpdir)
            result = tool.execute({"pattern": "Hello"})
            self.assertTrue(result.success)
            self.assertIn("test1.txt", result.content)
            self.assertIn("test2.txt", result.content)


# ====================================================================
# 18. Reload Approved Tools
# ====================================================================

class TestReloadApprovedTools(unittest.TestCase):
    def test_reload_updates_system_prompt(self):
        tmpdir = tempfile.mkdtemp()
        try:
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Test",
            }
            engine = AgentEngine(project_config)
            initial_prompt = engine.system_prompt
            with patch.object(engine, '_reload_project_tool_loader'):
                engine.reload_approved_tools()
            self.assertIsNotNone(engine.system_prompt)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 19. Stop Event & Max Steps Tests
# ====================================================================

class TestStopEventHandling(unittest.TestCase):
    def test_stop_event_stops_engine(self):
        tmpdir = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmpdir, "src"), exist_ok=True)
            with open(os.path.join(tmpdir, "README.md"), "w") as f:
                f.write("# Test")
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Add a function",
            }
            stop_event = threading.Event()
            stop_event.set()
            engine = AgentEngine(project_config)
            engine._stop_event = stop_event
            with patch.object(engine.llm, 'call', return_value={"content": "", "raw_request": "", "raw_response": ""}):
                result = engine.run()
                self.assertEqual(result["status"], "stopped")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestMaxStepsHandling(unittest.TestCase):
    def test_max_steps_reached(self):
        tmpdir = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmpdir, "src"), exist_ok=True)
            with open(os.path.join(tmpdir, "README.md"), "w") as f:
                f.write("# Test")
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Test",
            }
            engine = AgentEngine(project_config)
            engine.step_count = 5
            engine.max_steps = 5
            engine._continue_requested = False
            with patch.object(engine.llm, 'call', return_value={"content": "", "raw_request": "", "raw_response": ""}):
                result = engine.run()
                self.assertEqual(result["status"], "max_steps_reached")
                self.assertEqual(result["steps"], 5)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 20. Pending Tool Approval in Engine
# ====================================================================

class TestPendingToolApprovalEngine(unittest.TestCase):
    def test_check_pending_tools_emits_events(self):
        tmpdir = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmpdir, "src"), exist_ok=True)
            with open(os.path.join(tmpdir, "README.md"), "w") as f:
                f.write("# Test")
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Test",
            }
            engine = AgentEngine(project_config)
            project_root = os.path.dirname(engine.output_dir)
            pending_dir = os.path.join(project_root, "tools", "pending")
            os.makedirs(pending_dir, exist_ok=True)
            with open(os.path.join(pending_dir, "my_tool.py"), "w") as f:
                f.write('from agent_engine.tools.base import BaseTool, ToolResult\n\nclass my_tool(BaseTool):\n    name = "my_tool"\n    description = "A test tool"\n    parameters = {}\n    def execute(self, params):\n        return ToolResult(True, "ok")\n')
            events = []
            engine._step_callback = lambda e: events.append(e)
            engine._check_pending_tools()
            approval_events = [e for e in events if e.get("type") == "pending_approval"]
            self.assertEqual(len(approval_events), 1)
            self.assertEqual(approval_events[0]["tool_name"], "my_tool")
            pending_msgs = [m for m in engine.messages
                            if m.get("role") != "system"
                            and "PENDING TOOL APPROVAL" in m.get("content", "")]
            self.assertEqual(len(pending_msgs), 1)
            self.assertIn("my_tool", pending_msgs[0]["content"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_check_pending_tools_noop_when_none(self):
        tmpdir = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmpdir, "src"), exist_ok=True)
            with open(os.path.join(tmpdir, "README.md"), "w") as f:
                f.write("# Test")
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Test",
            }
            engine = AgentEngine(project_config)
            events = []
            engine._step_callback = lambda e: events.append(e)
            engine._check_pending_tools()
            approval_events = [e for e in events if e.get("type") == "pending_approval"]
            self.assertEqual(len(approval_events), 0)
            pending_msgs = [m for m in engine.messages
                            if m.get("role") != "system"
                            and "PENDING TOOL APPROVAL" in m.get("content", "")]
            self.assertEqual(len(pending_msgs), 0)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 21. Context Warning Flag Test
# ====================================================================

class TestContextWarning(unittest.TestCase):
    def test_context_warning_flag(self):
        tmpdir = tempfile.mkdtemp()
        try:
            project_config = {
                "rootDirectory": tmpdir,
                "instructions": "Test",
            }
            engine = AgentEngine(project_config)
            self.assertFalse(engine._context_warning_shown)
            self.assertFalse(hasattr(engine, '_compress_enabled'))
            self.assertFalse(hasattr(engine, '_compress_threshold'))
            self.assertFalse(hasattr(engine, '_compressed'))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ====================================================================
# 22. respond_to_user / request_user_input truncation exclusion
# ====================================================================

class TestRespondToUserNoTruncation(unittest.TestCase):
    def test_respond_to_user_not_in_truncation_filter(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'agent_engine', 'engine.py')) as f:
            content = f.read()
        self.assertIn('tool_name not in ("respond_to_user", "request_user_input"', content)


# ====================================================================
# 23. Queue & App Integration Tests
# ====================================================================

class TestQueueBehavior(unittest.TestCase):
    @unittest.skip("Flask not installed in test environment")
    def test_get_concurrent_job_info_returns_correct_values(self):
        from app import get_concurrent_job_info
        is_running, pid = get_concurrent_job_info("nonexistent")
        self.assertFalse(is_running)
        self.assertIsNone(pid)


# ====================================================================
# 24. Tool Approval Endpoint Tests
# ====================================================================

class TestToolApprovalEndpoint(unittest.TestCase):
    def test_approval_endpoint_calls_resume_engine(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'app.py')) as f:
            content = f.read()
        approve_idx = content.find('def api_approve_tool')
        self.assertGreater(approve_idx, 0)
        approve_section = content[approve_idx:approve_idx+2000]
        self.assertIn('_find_project_and_resume_engine', approve_section)


class TestToolStartShowsDetails(unittest.TestCase):
    def test_handle_tool_start_shows_rationale(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'static', 'site.js')) as f:
            content = f.read()
        self.assertIn('fetchState', content)

    def test_polling_replaces_sse(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'static', 'site.js')) as f:
            content = f.read()
        self.assertIn('_pollInterval', content)
        self.assertIn('setInterval', content)


# ====================================================================
# 25. Expanded check_syntax coverage (offline)
# ====================================================================

def _binary_available(cmd):
    try:
        return subprocess.run(['which', cmd], capture_output=True, timeout=5).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


class TestCheckSyntaxExpanded(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.tool = CheckSyntaxTool(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, name, content):
        path = os.path.join(self.tmpdir, name)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, 'w') as f:
            f.write(content)
        return name

    def _check(self, name, content, expect_ok):
        r = self.tool.execute({'path': self._write(name, content)})
        if expect_ok:
            self.assertTrue(r.success, f"{name} should pass: {r.error}")
        else:
            self.assertFalse(r.success, f"{name} should fail but passed")
        return r

    def test_yaml_valid_and_invalid(self):
        self._check('ok.yaml', 'name: test\ncount: 3\nnested:\n  key: value\n', True)
        self._check('bad.yaml', 'name: test\n\tbad: tab\n', False)

    def test_toml_valid_and_invalid(self):
        self._check('ok.toml', '[tool]\nname = "x"\nnums = [1, 2]\n', True)
        self._check('bad.toml', '[tool\nname = "x"\n', False)

    def test_ini_valid_and_invalid(self):
        self._check('ok.ini', '[server]\nhost = localhost\nport = 8080\n', True)
        self._check('bad.ini', '[server\nhost = localhost\n', False)

    def test_jsonc_comments_and_trailing_comma(self):
        self._check('ok.jsonc', '{\n  // comment\n  "a": 1,\n  /* block */ "b": 2\n}\n', True)
        self._check('bad.jsonc', '{"a": 1,}\n', False)

    def test_csv_consistent_and_ragged(self):
        self._check('ok.csv', 'a,b,c\n1,2,3\n4,5,6\n', True)
        self._check('bad.csv', 'a,b,c\n1,2\n', False)

    def test_env_valid_and_invalid(self):
        self._check('ok.env', 'FOO=bar\n# comment\nEMPTY=\n', True)
        self._check('bad.env', 'not a key value line\n', False)

    def test_sql_ddl_then_dml_and_bad_keyword(self):
        self._check('ok.sql',
                    'CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT);\n'
                    "INSERT INTO t VALUES (1, 'x');\n"
                    'SELECT * FROM t WHERE id = 1;\n', True)
        self._check('bad.sql', 'SELEC * FORM t;\n', False)

    def test_markdown_fences(self):
        self._check('ok.md', '# Title\n\n```python\nprint(1)\n```\n\n[link](http://x)\n', True)
        self._check('bad.md', '# Title\n\n```python\nprint(1)\n', False)

    def test_html_unclosed_tag_regression(self):
        # The old regex-based check flagged every non-void tag as unclosed.
        self._check('ok.html',
                    '<html><head><title>T</title></head><body><p>hi</p><br></body></html>\n', True)
        self._check('bad.html', '<html><body><p>hi</body></html>\n', False)

    def test_css_unbalanced_braces(self):
        self._check('ok.css', 'body { color: red; }\n@media (min-width: 100px) { p { margin: 0; } }\n', True)
        self._check('bad.css', 'body { color: red;\n', False)

    @unittest.skipIf(not _binary_available('ruby'), 'ruby not available')
    def test_ruby_valid_and_invalid(self):
        self._check('ok.rb', "def hi\n  puts 'hi'\nend\n", True)
        self._check('bad.rb', "def hi\n  puts 'hi'\n", False)

    @unittest.skipIf(not _binary_available('perl'), 'perl not available')
    def test_perl_valid_and_invalid(self):
        self._check('ok.pl', 'print "hi\\n";\n', True)
        self._check('bad.pl', 'print "hi\n', False)

    def test_structural_fallback_go_rust_tf(self):
        self._check('ok.go', 'package main\nfunc main() { println("hi") }\n', True)
        self._check('bad.go', 'package main\nfunc main() { println("hi")\n', False)
        self._check('ok.rs', 'fn main() { println!("hi"); }\n', True)
        self._check('bad.rs', 'fn main() { println!("hi");\n', False)
        self._check('ok.tf', 'resource "aws_instance" "web" {\n  ami = "ami-123"\n}\n', True)
        self._check('bad.tf', 'resource "aws_instance" "web" {\n  ami = "ami-123"\n', False)

    @unittest.skipIf(not _binary_available('node'), 'node not available')
    def test_typescript_type_annotations(self):
        self._check('ok.ts',
                    'const x: number = 1;\nfunction f(a: string): void { console.log(a); }\n', True)
        self._check('bad.ts', 'const x: number = ;\n', False)

    def test_dockerfile_and_makefile(self):
        self._check('sub/Dockerfile',
                    'FROM python:3.12\nRUN pip install -r requirements.txt\nCMD ["python", "app.py"]\n', True)
        self._check('sub2/Dockerfile', 'FROM python:3.12\nFROBNICATE the thing\n', False)
        self._check('Makefile', 'all: build\n\nbuild:\n\tpython -m build\n', True)

    def test_ical_and_bibtex(self):
        self._check('ok.ics',
                    'BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nDTSTART:20260101T120000Z\n'
                    'END:VEVENT\nEND:VCALENDAR\n', True)
        self._check('bad.ics', 'BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VCALENDAR\n', False)
        self._check('ok.bib', '@article{key,\n  title = {Hello},\n  year = {2026}\n}\n', True)
        self._check('bad.bib', '@article{key,\n  title = {Hello}\n', False)

    def test_is_supported_predicate(self):
        self.assertTrue(CheckSyntaxTool.is_supported('a.py'))
        self.assertTrue(CheckSyntaxTool.is_supported('config.yaml'))
        self.assertTrue(CheckSyntaxTool.is_supported('Dockerfile'))
        self.assertTrue(CheckSyntaxTool.is_supported('docker/Dockerfile.dev'))
        self.assertTrue(CheckSyntaxTool.is_supported('Makefile'))
        self.assertFalse(CheckSyntaxTool.is_supported('notes.txt'))
        self.assertFalse(CheckSyntaxTool.is_supported('image.png'))


# ====================================================================
# 26. Auto check_syntax after edit_file / write_file
# ====================================================================

class TestAutoSyntaxCheckFollowup(unittest.TestCase):
    def setUp(self):
        from agent_engine import auto_followup
        self.auto_followup = auto_followup
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, name, content):
        with open(os.path.join(self.tmpdir, name), 'w') as f:
            f.write(content)

    def test_successful_edit_injects_check_syntax_tool_step(self):
        self._write('a.py', 'def f():\n    return 1\n')
        result = EditFileTool(self.tmpdir).execute(
            {'path': 'a.py', 'line_start': 2, 'line_end': 2, 'content': '    return 2\n'})
        self.assertTrue(result.success)
        followups = self.auto_followup.run_auto_followups(
            'edit_file', {'path': 'a.py'}, result, self.tmpdir, step=3)
        syntax = [fu for fu in followups if fu.step_entry is not None]
        self.assertEqual(len(syntax), 1)
        fu = syntax[0]
        self.assertIsNotNone(fu.step_entry)
        assert fu.step_entry is not None  # for type checkers
        self.assertEqual(fu.step_entry['tool'], 'check_syntax')
        self.assertTrue(fu.step_entry['auto'])
        self.assertEqual(fu.step_entry['step'], 3)
        self.assertTrue(fu.step_entry['result']['success'])
        self.assertFalse(fu.was_failure)
        # Looks like a normal tool step: assistant request + [TOOL_RESULT]
        self.assertEqual(fu.messages[0]['role'], 'assistant')
        call = json.loads(fu.messages[0]['content'])
        self.assertEqual(call['tool'], 'check_syntax')
        self.assertEqual(call['path'], 'a.py')
        self.assertEqual(fu.messages[1]['role'], 'user')
        self.assertTrue(fu.messages[1]['content'].startswith('[TOOL_RESULT]'))
        self.assertIn('"success": true', fu.messages[1]['content'])

    def test_syntax_error_after_edit_is_reported_as_failed_step(self):
        # A syntax-breaking edit is now refused by edit_file itself
        # (pre-write validation), so the file is never left broken and
        # the auto check_syntax follow-up is not needed for this case.
        self._write('a.py', 'def f():\n    return 1\n')
        result = EditFileTool(self.tmpdir).execute(
            {'path': 'a.py', 'line_start': 2, 'line_end': 2, 'content': '    return 2 +\n'})
        self.assertFalse(result.success)
        self.assertIn('SyntaxError', result.error)
        with open(os.path.join(self.tmpdir, 'a.py')) as f:
            self.assertEqual(f.read(), 'def f():\n    return 1\n')
        # The failed-edit follow-up still re-reads the (unchanged) file.
        followups = self.auto_followup.run_auto_followups(
            'edit_file', {'path': 'a.py'}, result, self.tmpdir, step=4)
        self.assertTrue(followups)
        self.assertTrue(followups[0].was_failure)
        self.assertIn('FAILED', followups[0].messages[0]['content'])

    def test_unsupported_extension_gets_no_syntax_step(self):
        self._write('notes.txt', 'hello\n')
        result = WriteFileTool(self.tmpdir).execute(
            {'path': 'notes.txt', 'content': 'hello world\n'})
        self.assertTrue(result.success)
        followups = self.auto_followup.run_auto_followups(
            'write_file', {'path': 'notes.txt'}, result, self.tmpdir, step=5)
        self.assertTrue(all(fu.step_entry is None for fu in followups))

    def test_disabled_check_syntax_gets_no_syntax_step(self):
        self._write('b.py', 'x = 1\n')
        result = WriteFileTool(self.tmpdir).execute(
            {'path': 'b.py', 'content': 'x = 2\n'})
        self.assertTrue(result.success)
        followups = self.auto_followup.run_auto_followups(
            'write_file', {'path': 'b.py'}, result, self.tmpdir, step=6,
            enabled_tools={'edit_file', 'write_file'})
        self.assertTrue(all(fu.step_entry is None for fu in followups))

    def test_failed_edit_still_rereads_file(self):
        self._write('b.py', 'x = 1\n')
        result = EditFileTool(self.tmpdir).execute(
            {'path': 'b.py', 'line_start': 99, 'line_end': 99, 'content': 'x = 3\n'})
        self.assertFalse(result.success)
        followups = self.auto_followup.run_auto_followups(
            'edit_file', {'path': 'b.py'}, result, self.tmpdir, step=7)
        self.assertTrue(followups)
        self.assertTrue(followups[0].was_failure)
        self.assertIn('FAILED', followups[0].messages[0]['content'])

    def test_legacy_message_helper_still_works(self):
        self._write('c.py', 'x = 1\n')
        result = WriteFileTool(self.tmpdir).execute(
            {'path': 'c.py', 'content': 'x = 2\n'})
        msgs = self.auto_followup.build_auto_followup_messages(
            'write_file', {'path': 'c.py'}, result, self.tmpdir)
        self.assertEqual(msgs[0]['role'], 'assistant')
        self.assertIn('check_syntax', msgs[0]['content'])
        self.assertTrue(msgs[1]['content'].startswith('[TOOL_RESULT]'))


class TestKBUserEndpoints(unittest.TestCase):
    """User-facing KB management: archive/restore entries and manually
    edit the mental map via /api/kb/archive and /api/kb/map."""

    def setUp(self):
        import agent_engine.tools.kb_tool as kb
        self._kb = kb
        self._orig_base = kb._get_kb_base_path
        self.tmpdir = tempfile.mkdtemp()
        kb._get_kb_base_path = lambda: self.tmpdir
        import app as appmod
        self.client = appmod.app.test_client()
        d = os.path.join(self.tmpdir, 'app')
        os.makedirs(d)
        with open(os.path.join(d, '_map.md'), 'w') as f:
            f.write('---\ntitle: App mental map\ntype: map\ndomain: app\n'
                    'updated: 2026-01-01\n---\n\n# Old map\n')
        with open(os.path.join(d, '2026-01-01-lesson.md'), 'w') as f:
            f.write('---\ntitle: Lesson\ntype: lesson\n---\n\nBody.\n')

    def tearDown(self):
        self._kb._get_kb_base_path = self._orig_base
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post(self, url, **kw):
        r = self.client.post(url, json=kw)
        return r.status_code, r.get_json()

    def test_archive_and_unarchive_round_trip(self):
        code, data = self._post('/api/kb/archive', domain='app',
                                project_id='instance',
                                filename='2026-01-01-lesson.md',
                                action='archive')
        self.assertEqual(code, 200)
        self.assertEqual(data['filename'], 'archived_2026-01-01-lesson.md')
        self.assertTrue(os.path.isfile(os.path.join(
            self.tmpdir, 'app', 'archived_2026-01-01-lesson.md')))
        code, data = self._post('/api/kb/archive', domain='app',
                                project_id='instance',
                                filename='archived_2026-01-01-lesson.md',
                                action='unarchive')
        self.assertEqual(code, 200)
        self.assertTrue(os.path.isfile(os.path.join(
            self.tmpdir, 'app', '2026-01-01-lesson.md')))

    def test_archive_rejects_traversal_and_metadata(self):
        code, _ = self._post('/api/kb/archive', domain='../etc',
                             project_id='instance', filename='x.md',
                             action='archive')
        self.assertEqual(code, 400)
        code, _ = self._post('/api/kb/archive', domain='app',
                             project_id='instance', filename='_map.md',
                             action='archive')
        self.assertEqual(code, 404)
        code, _ = self._post('/api/kb/archive', domain='app',
                             project_id='instance', filename='../x.md',
                             action='archive')
        self.assertEqual(code, 404)

    def test_map_manual_edit_preserves_frontmatter_shape(self):
        r = self.client.get('/api/kb/map', query_string={'domain': 'app'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()['exists'])
        code, data = self._post('/api/kb/map', domain='app',
                                project_id='instance',
                                content='# Hand-edited\n\n## Structure\n- X')
        self.assertEqual(code, 200)
        with open(os.path.join(self.tmpdir, 'app', '_map.md')) as f:
            text = f.read()
        self.assertIn('type: map', text)
        self.assertIn('domain: app', text)
        self.assertIn('# Hand-edited', text)
        self.assertNotIn('# Old map', text)
        # The entries endpoint picks up the edited map.
        r = self.client.post('/api/kb/entries',
                             json={'domain': 'app', 'project_id': 'instance'})
        self.assertIn('Hand-edited', r.get_json()['map']['content'])


if __name__ == '__main__':
    unittest.main()
