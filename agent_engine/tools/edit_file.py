"""edit_file tool — targeted edits, content-anchored first, line-range fallback.

Small models fail at line-number-only edits in three repeatable ways:

1. They replace a line with content that belongs in a different syntactic
   context (e.g. a dict entry ``'key': value`` inside a dataclass, or an
   unindented statement inside a method body) and the file breaks.
2. After one edit changes the line count, the next edit uses stale line
   numbers and hits the wrong lines.
3. They never verify the lines they are replacing actually contain what
   they think they contain.

This tool defends against all three:

* **Content-anchored mode (preferred):** pass ``old_text`` (the exact
  text to find, copied from a recent read) and ``new_text`` (its
  replacement). The tool locates ``old_text`` in the *current* file, so
  line-number drift is irrelevant. If the anchor is not found exactly,
  a whitespace-tolerant fuzzy match is tried; if it matches more than
  once, the edit is refused and the candidate locations are shown.
  ``line_start``/``line_end`` are optional hints in this mode and are
  only used to disambiguate multiple matches.
* **Line-range mode (legacy):** pass ``line_start``/``line_end`` and
  ``content``. The lines actually being replaced are echoed back in the
  result, and the edit is refused if the replacement would break the
  file's syntax (Python files are parsed with ``ast`` before writing).
* **Pre-write validation:** for Python files the candidate result is
  parsed before anything is written. A syntax-breaking edit is refused
  with the error and the surrounding lines, so the file is never left
  broken for a follow-up ``check_syntax`` to discover. For other
  languages a cheap indentation sanity check catches the common
  "unindented line inside an indented block" failure.
* **Indentation repair:** when the replacement's first non-blank line
  is at column 0 but the replaced lines were indented (or the line
  above is indented), the replacement is re-indented to match the
  replaced block's base indent — the single most common small-model
  mistake. The repair is reported in the result so the model can see
  what happened.
* **Recovery guidance:** every refusal includes the current file
  content around the target (numbered), so the model can retry from
  ground truth instead of guessing.

Contract:
  - Content mode: ``path``, ``old_text``, ``new_text`` (all required).
    ``line_start``/``line_end`` optional disambiguation hints.
  - Line mode: ``path``, ``line_start`` (int), ``line_end`` (int),
    ``content`` (string). 1-indexed, inclusive.
  - The replacement may have MORE or FEWER lines than the original.
  - After a successful edit the tool returns a revision context showing
    the NEW content with updated line numbers, plus a content hash.
"""
import ast
import difflib
import hashlib
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


def _to_int(val: Any) -> Optional[int]:
    """Convert a value to int, returning None on failure."""
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _split_lines(text: str) -> List[str]:
    """Split text into lines, keeping line endings (like readlines())."""
    return text.splitlines(keepends=True)


def _normalize_newlines(lines: List[str]) -> List[str]:
    """Ensure every non-empty line ends with '\\n'."""
    out = []
    for line in lines:
        if line and not line.endswith("\n"):
            line += "\n"
        out.append(line)
    return out


def _indent_of(line: str) -> int:
    """Number of leading whitespace characters (tabs count as 4)."""
    n = 0
    for ch in line:
        if ch == " ":
            n += 1
        elif ch == "\t":
            n += 4
        else:
            break
    return n


def _is_blank(line: str) -> bool:
    return line.strip() == ""


def _first_nonblank_indent(lines: List[str]) -> Optional[int]:
    for line in lines:
        if not _is_blank(line):
            return _indent_of(line)
    return None


def _python_syntax_error(text: str) -> Optional[str]:
    """Return a human-readable SyntaxError description, or None if OK."""
    try:
        ast.parse(text)
        return None
    except SyntaxError as e:
        snippet = ""
        if e.text:
            snippet = f"\n  {e.text.rstrip()}"
        return f"SyntaxError at line {e.lineno}: {e.msg}{snippet}"
    except (ValueError, MemoryError) as e:
        return f"Parse error: {e}"


def _indent_sanity_error(original_lines: List[str], new_lines: List[str],
                         start_idx: int, end_idx: int) -> Optional[str]:
    """Cheap indentation check for non-Python files.

    Catches the classic small-model failure: a replacement whose first
    non-blank line sits at column 0 while the replaced block (or the
    line above it) was indented. Returns an error string or None.
    """
    if not new_lines:
        return None
    new_indent = _first_nonblank_indent(new_lines)
    if new_indent is None or new_indent > 0:
        return None
    # What indent did the replaced block have?
    replaced_indent = _first_nonblank_indent(original_lines[start_idx:end_idx])
    above_indent = None
    for i in range(start_idx - 1, -1, -1):
        if not _is_blank(original_lines[i]):
            above_indent = _indent_of(original_lines[i])
            break
    if replaced_indent and replaced_indent > 0:
        return (f"Replacement starts at column 0 but the lines it replaces "
                f"were indented {replaced_indent} spaces. Re-indent the "
                f"replacement to match the surrounding block.")
    if above_indent and above_indent > 0:
        return (f"Replacement starts at column 0 but the line above is "
                f"indented {above_indent} spaces. Re-indent the replacement "
                f"to match the surrounding block.")
    return None


def _reindent_to(lines: List[str], target_indent: int) -> List[str]:
    """Shift a block so its first non-blank line sits at target_indent.

    Relative indentation inside the block is preserved. Blank lines are
    left untouched. If the block is already at/above the target indent,
    it is returned unchanged.
    """
    base = _first_nonblank_indent(lines)
    if base is None or base >= target_indent:
        return list(lines)
    delta = target_indent - base
    out = []
    for line in lines:
        if _is_blank(line):
            out.append(line)
        else:
            out.append(" " * delta + line)
    return out


def _find_exact(lines: List[str], old_lines: List[str]) -> List[Tuple[int, int]]:
    """All (start_idx, end_idx) 0-indexed ranges matching old_lines exactly."""
    n, m = len(lines), len(old_lines)
    if m == 0 or m > n:
        return []
    hits = []
    for i in range(n - m + 1):
        if lines[i:i + m] == old_lines:
            hits.append((i, i + m))
    return hits


def _find_fuzzy(lines: List[str], old_lines: List[str]) -> List[Tuple[int, int]]:
    """Whitespace-tolerant match: compare stripped lines, same line count.

    Used when the model copied an anchor but mangled indentation or
    trailing whitespace. Returns ranges whose stripped content matches
    exactly, line for line.
    """
    n, m = len(lines), len(old_lines)
    if m == 0 or m > n:
        return []
    target = [l.rstrip("\n").strip() for l in old_lines]
    hits = []
    for i in range(n - m + 1):
        if [l.rstrip("\n").strip() for l in lines[i:i + m]] == target:
            hits.append((i, i + m))
    return hits


def _context_snippet(lines: List[str], start_idx: int, end_idx: int,
                     radius: int = 3) -> str:
    """Numbered (1-indexed) window around [start_idx, end_idx)."""
    lo = max(0, start_idx - radius)
    hi = min(len(lines), end_idx + radius)
    width = len(str(hi))
    parts = []
    for i in range(lo, hi):
        marker = ">>" if start_idx <= i < end_idx else "  "
        parts.append(f"{marker} {i + 1:>{width}}| {lines[i]}")
    return "".join(parts).rstrip("\n")


class EditFileTool(BaseTool):
    name = "edit_file"
    description = (
        "Make a targeted edit to an existing file. "
        "PREFERRED: pass old_text (exact text to replace, copied from a "
        "recent read_file/read_full_file) and new_text (the replacement). "
        "The tool finds old_text in the current file, so line numbers "
        "cannot drift. old_text must appear exactly once (or use "
        "line_start/line_end to disambiguate). "
        "ALTERNATIVE: pass line_start, line_end (1-indexed, inclusive) "
        "and content to replace those lines. "
        "The replacement may have MORE or FEWER lines than the original. "
        "The edit is validated before writing: a replacement that would "
        "break Python syntax is refused, and unindented replacements "
        "inside indented blocks are re-indented automatically. "
        "Read the file first, then edit."
    )
    parameters = {
        "path": "string",
        "old_text": "string?",
        "new_text": "string?",
        "line_start": "int?",
        "line_end": "int?",
        "content": "string?",
    }

    def execute(self, params: Dict[str, Any]) -> ToolResult:
        if not params.get("path"):
            return ToolResult(False, "", error="Missing required parameter: path")
        try:
            path = ensure_under_root(params["path"], self.root_dir)
        except Exception as e:
            return ToolResult(False, "", error=str(e))

        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        try:
            with open(path, "r", encoding="utf-8") as f:
                original_lines = f.readlines()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        old_text = params.get("old_text")
        new_text = params.get("new_text")
        if old_text is not None or new_text is not None:
            if old_text is None or new_text is None:
                return ToolResult(
                    False, "",
                    error="Content mode needs BOTH old_text and new_text. "
                          "Copy old_text exactly from a recent read, then "
                          "give new_text as its replacement.")
            if old_text == "":
                return ToolResult(
                    False, "",
                    error="old_text is empty. To append, use line mode with "
                          "line_start = line_end = (total lines + 1), or "
                          "anchor on the last line of the file.")
            return self._edit_by_content(path, params["path"], original_lines,
                                         str(old_text), str(new_text), params)

        # --- Line-range mode ---
        ls_raw, le_raw = params.get("line_start"), params.get("line_end")
        if ls_raw is None or le_raw is None or "content" not in params:
            return ToolResult(
                False, "",
                error="Missing parameters. Use content mode (old_text + "
                      "new_text, preferred) or line mode (line_start, "
                      "line_end, content). Read the file first to see "
                      "line numbers.")
        ls, le = _to_int(ls_raw), _to_int(le_raw)
        if ls is None or le is None:
            return ToolResult(False, "", error="line_start and line_end must be integers.")
        if ls < 1:
            return ToolResult(False, "", error="line_start must be >= 1.")
        if le < ls:
            return ToolResult(False, "", error=f"line_end ({le}) must be >= line_start ({ls}).")
        return self._edit_by_lines(path, params["path"], original_lines,
                                   ls, le, str(params.get("content", "")))

    # ------------------------------------------------------------------
    # Content-anchored mode
    # ------------------------------------------------------------------
    def _edit_by_content(self, path: str, display_path: str,
                         original_lines: List[str], old_text: str,
                         new_text: str, params: Dict[str, Any]) -> ToolResult:
        old_lines = _split_lines(old_text)
        # old_text from a JSON string usually lacks a trailing newline on
        # the last line; normalize both sides for comparison.
        old_lines_norm = _normalize_newlines(old_lines)
        file_lines_norm = _normalize_newlines(original_lines)

        hits = _find_exact(file_lines_norm, old_lines_norm)
        fuzzy = False
        if not hits:
            hits = _find_fuzzy(file_lines_norm, old_lines_norm)
            fuzzy = bool(hits)
        if not hits:
            return self._no_match_error(display_path, original_lines,
                                        old_text, old_lines_norm)

        if len(hits) > 1:
            # Try to disambiguate with line hints.
            ls, le = _to_int(params.get("line_start")), _to_int(params.get("line_end"))
            if ls is not None and le is not None:
                narrowed = [h for h in hits if h[0] == ls - 1 and h[1] == le]
                if len(narrowed) == 1:
                    hits = narrowed
            if len(hits) > 1:
                locations = ", ".join(
                    f"lines {h[0] + 1}-{h[1]}" for h in hits)
                return ToolResult(
                    False, "",
                    error=(f"old_text matches {len(hits)} places in "
                           f"{display_path} ({locations}). Include more "
                           f"context in old_text so it is unique, or pass "
                           f"line_start/line_end for the exact occurrence."))
        start_idx, end_idx = hits[0]
        new_lines = _normalize_newlines(_split_lines(new_text))
        return self._apply(path, display_path, original_lines, start_idx,
                           end_idx, new_lines,
                           note=("matched by fuzzy (whitespace-tolerant) "
                                 "comparison" if fuzzy else None))

    def _no_match_error(self, display_path: str, original_lines: List[str],
                        old_text: str, old_lines: List[str]) -> ToolResult:
        """Refuse with a diff hint + the closest region, so the model can retry."""
        # Find the single line in the file most similar to the first
        # non-blank line of old_text, and show context around it.
        probe = next((l.strip() for l in old_lines if l.strip()), "")
        best_idx, best_ratio = -1, 0.0
        for i, line in enumerate(original_lines):
            ratio = difflib.SequenceMatcher(None, probe, line.strip()).ratio()
            if ratio > best_ratio:
                best_idx, best_ratio = i, ratio
        hint = ""
        if best_idx >= 0 and best_ratio > 0.3:
            hint = (f"\nClosest line in the file (line {best_idx + 1}, "
                    f"similarity {best_ratio:.0%}):\n"
                    f"{_context_snippet(original_lines, best_idx, best_idx + 1)}")
        return ToolResult(
            False, "",
            error=(f"old_text not found in {display_path}. The file may "
                   f"have changed since you read it — re-read it and copy "
                   f"old_text exactly from the current content.{hint}"))

    # ------------------------------------------------------------------
    # Line-range mode
    # ------------------------------------------------------------------
    def _edit_by_lines(self, path: str, display_path: str,
                       original_lines: List[str], ls: int, le: int,
                       content: str) -> ToolResult:
        total_lines = len(original_lines)
        if ls > total_lines + 1:
            return ToolResult(
                False, "",
                error=f"line_start={ls} is beyond the file's {total_lines} "
                      f"lines. Re-read the file to see current line numbers.")
        if ls == total_lines + 1:
            if le > total_lines + 1:
                return ToolResult(
                    False, "",
                    error=f"line_end={le} is beyond the file's {total_lines} "
                          f"lines. Use line_start={total_lines + 1}, "
                          f"line_end={total_lines + 1} to append.")
            start_idx = end_idx = total_lines
        else:
            if le > total_lines:
                return ToolResult(
                    False, "",
                    error=f"line_end={le} is beyond the file's {total_lines} "
                          f"lines. Use line_start={total_lines + 1} to append "
                          f"after the last line.")
            start_idx, end_idx = ls - 1, le
        new_lines = _normalize_newlines(_split_lines(content))
        return self._apply(path, display_path, original_lines, start_idx,
                           end_idx, new_lines)

    # ------------------------------------------------------------------
    # Shared apply: validate -> write atomically -> verify -> context
    # ------------------------------------------------------------------
    def _apply(self, path: str, display_path: str,
               original_lines: List[str], start_idx: int, end_idx: int,
               new_lines: List[str], note: Optional[str] = None) -> ToolResult:
        is_python = os.path.splitext(path)[1].lower() in {".py", ".pyi", ".pyw"}

        # --- Indentation repair (Python + others) ---
        repaired = False
        if new_lines and end_idx > start_idx:
            replaced_indent = _first_nonblank_indent(original_lines[start_idx:end_idx])
            new_indent = _first_nonblank_indent(new_lines)
            if (replaced_indent and replaced_indent > 0
                    and new_indent is not None and new_indent == 0):
                new_lines = _reindent_to(new_lines, replaced_indent)
                repaired = True

        candidate = list(original_lines)
        candidate[start_idx:end_idx] = new_lines
        new_content = "".join(candidate)
        original_content = "".join(original_lines)

        if new_content == original_content:
            return ToolResult(
                False, "",
                error="The proposed edit would not change the file. "
                      "Adjust the replacement or target different lines.")

        # --- Pre-write validation: never leave the file broken ---
        if is_python:
            err = _python_syntax_error(new_content)
            if err:
                return ToolResult(
                    False, "",
                    error=(f"Refused: this edit would break {display_path} "
                           f"({err}). The file was NOT changed. Fix the "
                           f"replacement and retry — check indentation and "
                           f"that the replacement belongs in this syntactic "
                           f"context.\n\nCurrent lines around the target:\n"
                           f"{_context_snippet(original_lines, start_idx, end_idx)}"))
        else:
            err = _indent_sanity_error(original_lines, new_lines,
                                       start_idx, end_idx)
            if err:
                return ToolResult(
                    False, "",
                    error=f"Refused: {err} The file was NOT changed.\n\n"
                          f"Current lines around the target:\n"
                          f"{_context_snippet(original_lines, start_idx, end_idx)}")

        # --- Write atomically ---
        tmp_path = path + ".tmp_edit"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(new_content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except OSError as e:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return ToolResult(False, "", error=f"Cannot write file: {e}")

        with open(path, "r", encoding="utf-8") as f:
            if f.read() != new_content:
                return ToolResult(False, "", error="File verification failed: written content does not match")

        # --- Revision context (NEW line numbers) ---
        revision_context = self._build_revision_context(
            original_lines, new_lines, start_idx + 1, end_idx, len(original_lines))
        content_hash = hashlib.sha256(new_content.encode()).hexdigest()[:12]
        new_total = len(original_lines) - (end_idx - start_idx) + len(new_lines)
        flags = []
        if repaired:
            flags.append("INDENTATION AUTO-REPAIRED: the replacement was "
                         "re-indented to match the replaced block")
        if note:
            flags.append(note.upper())
        flag_text = ("\n" + " | ".join(flags)) if flags else ""
        return ToolResult(
            True,
            f"Edited {display_path}\n\n"
            f"--- REVISION CONTEXT ---\n{revision_context}\n"
            f"--- END CONTEXT ---\n"
            f"Lines: {len(original_lines)} -> {new_total}  |  "
            f"Content hash: {content_hash}{flag_text}",
            summary=f"Applied edit to: {display_path}",
        )

    def _build_revision_context(self, original_lines: List[str],
                                new_lines: List[str], ls: int, le: int,
                                total_lines: int) -> str:
        """NEW-file numbered window around the edit (3 lines of context).

        ``ls`` is the 1-indexed first replaced line; ``le`` is the
        1-indexed last replaced line (== ls-1 for pure insertions).
        Below-section lines are numbered in the NEW file, not the old.
        """
        context_lines = 3
        parts: List[str] = []
        above_end = ls - 1
        if above_end >= 1:
            for i in range(max(1, ls - context_lines) - 1, above_end):
                parts.append(f"  {i + 1:4d}| {original_lines[i]}")
        for idx, line in enumerate(new_lines):
            parts.append(f"  {ls + idx:4d}| {line}")
        new_total = total_lines - (le - ls + 1 if le >= ls else 0) + len(new_lines)
        first_after = ls + len(new_lines)
        below_end = min(first_after + context_lines - 1, new_total)
        if below_end >= first_after:
            below_orig_start = le  # 0-indexed first line after replaced range
            below_orig_end = min(below_orig_start + (below_end - first_after + 1),
                                 total_lines)
            for i in range(below_orig_start, below_orig_end):
                new_line_num = ls + len(new_lines) + (i - le)
                parts.append(f"  {new_line_num:4d}| {original_lines[i]}")
        return "\n".join(parts)
