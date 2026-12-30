"""check_syntax tool.

Validates file syntax WITHOUT executing the file's logic.  Everything
here is offline: stdlib parsers first, then locally-installed language
binaries (node, ruby, perl, javac, dotnet, ...) when present, and a
pure-Python structural fallback (balanced delimiters / quotes) when no
real parser is available.  Nothing here touches the network.

Dispatch is by file extension, with a small filename-based pass for
extensionless files (Dockerfile, Makefile, ...).
"""
import configparser
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from typing import Any, Dict, Optional, Set, Tuple

from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.config import EngineConfig
from agent_engine.security import ensure_under_root


# ---------------------------------------------------------------------------
# Extension groups
# ---------------------------------------------------------------------------
_PYTHON_EXTS = {".py", ".pyi", ".pyw"}
_JS_EXTS = {".js", ".jsx", ".mjs", ".cjs"}
_TS_EXTS = {".ts", ".tsx"}
_HTML_EXTS = {".html", ".htm"}
_CSS_EXTS = {".css", ".scss", ".less"}
_XML_EXTS = {".xml", ".xsd", ".xsl", ".xslt", ".svg", ".plist",
             ".rss", ".atom", ".xhtml", ".dtd"}
_JSON_EXTS = {".json", ".webmanifest"}
_SHELL_EXTS = {".sh", ".bash"}
_BATCH_EXTS = {".bat", ".cmd"}
_YAML_EXTS = {".yaml", ".yml"}
_TOML_EXTS = {".toml"}
_INI_EXTS = {".ini", ".cfg", ".conf", ".properties"}
_CSV_EXTS = {".csv", ".tsv"}
_BRACE_EXTS = {  # structural-only languages (no local parser guaranteed)
    ".go", ".rs", ".kt", ".kts", ".swift", ".r", ".jl", ".gradle",
    ".tf", ".hcl", ".lua", ".php", ".ex", ".exs", ".erl", ".hs",
    ".clj", ".cljs", ".dart", ".vue",
}
_SPECIAL_EXTS = {".sql", ".md", ".env", ".jsonc", ".ics", ".bib", ".zsh", ".fish"}

# Filename-based dispatch (extensionless files).
_DOCKERFILE_NAMES = {"dockerfile"}
_MAKEFILE_NAMES = {"makefile", "gnumakefile", "cmakelists.txt"}


def _which(cmd: str) -> Optional[str]:
    """Return the resolved path for *cmd* if it exists on PATH, else None."""
    try:
        return shutil.which(cmd)
    except Exception:
        return None


def _run(cmd: list, timeout: int = 30) -> Optional[subprocess.CompletedProcess]:
    """Run *cmd* capturing output.  Returns None if the binary is missing
    or the call times out / fails to start."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _strip_strings_and_comments(text: str, line_comments: Tuple[str, ...] = ("//",),
                                block_comments: Tuple[Tuple[str, str], ...] = (("/*", "*/"),),
                                string_quotes: Tuple[str, ...] = ('"', "'", "`")) -> str:
    """Blank out string literals and comments, preserving newlines.

    Used by the structural fallback so delimiters inside strings or
    comments don't skew the balance count.  Handles backslash escapes
    inside strings and nested block comments (best-effort).
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        # Line comment
        if line_comments:
            matched = False
            for lc in line_comments:
                if text.startswith(lc, i):
                    end = text.find("\n", i)
                    if end == -1:
                        end = n
                    out.append(" " * (end - i))
                    i = end
                    matched = True
                    break
            if matched:
                continue
        # Block comment
        if block_comments:
            matched = False
            for open_m, close_m in block_comments:
                if text.startswith(open_m, i):
                    end = text.find(close_m, i + len(open_m))
                    if end == -1:
                        end = n - len(close_m)
                    segment = text[i:end + len(close_m)]
                    out.append("".join("\n" if c == "\n" else " " for c in segment))
                    i = end + len(close_m)
                    matched = True
                    break
            if matched:
                continue
        # String literal
        if ch in string_quotes:
            quote = ch
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    j += 1
                    break
                if text[j] == "\n" and quote != "`":
                    break  # unterminated single-line string; stop here
                j += 1
            segment = text[i:j]
            out.append("".join("\n" if c == "\n" else " " for c in segment))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class CheckSyntaxTool(BaseTool):
    name = "check_syntax"
    description = (
        "Check syntax of a file without executing it. "
        "Language detected from file extension: .py (Python), .java (Java), "
        ".cs (C#), .js/.ts/.jsx/.tsx/.mjs/.cjs (JavaScript/TypeScript), "
        ".html (HTML), .css/.scss/.less (CSS), .xml/.svg/.xsd/.xsl (XML), "
        ".json/.jsonc (JSON), .yaml/.yml (YAML), .toml (TOML), "
        ".ini/.cfg/.conf/.properties (INI), .sh/.bash/.zsh/.fish (Shell), "
        ".bat/.cmd (Windows Batch), .rb (Ruby), .pl/.pm (Perl), .php (PHP), "
        ".go (Go), .rs (Rust), .kt/.kts (Kotlin), .swift (Swift), "
        ".lua (Lua), .sql (SQL), .csv/.tsv (CSV), .md (Markdown), "
        ".env (dotenv), .ps1 (PowerShell), .r (R), .jl (Julia), "
        ".tf/.hcl (Terraform/HCL), .gradle (Gradle), .ics (iCalendar), "
        ".bib (BibTeX), plus extensionless Dockerfile and Makefile. "
        "All checks are offline; when no local parser is installed a "
        "structural (balanced-delimiter) check is used instead. "
        "Returns success/failure and any error messages."
    )
    parameters = {"path": "string"}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    @classmethod
    def supported_extensions(cls) -> Set[str]:
        """All extensions this tool can validate (for auto-follow-up gating)."""
        return (
            _PYTHON_EXTS | _JS_EXTS | _TS_EXTS | _HTML_EXTS | _CSS_EXTS
            | _XML_EXTS | _JSON_EXTS | _SHELL_EXTS | _BATCH_EXTS
            | _YAML_EXTS | _TOML_EXTS | _INI_EXTS | _CSV_EXTS | _BRACE_EXTS
            | _SPECIAL_EXTS | {".java", ".cs", ".rb", ".pl", ".pm", ".ps1"}
        )

    @classmethod
    def is_supported(cls, path: str) -> bool:
        """True if *path* has a known extension or a known filename."""
        ext = os.path.splitext(path)[1].lower()
        if ext in cls.supported_extensions():
            return True
        base = os.path.basename(path).lower()
        return base in _DOCKERFILE_NAMES or base.startswith("dockerfile.") \
            or base in _MAKEFILE_NAMES

    def execute(self, params: Dict[str, str]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)

        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        ext = os.path.splitext(path)[1].lower()
        base = os.path.basename(path).lower()

        # Filename-based dispatch first (extensionless files).
        if base in _DOCKERFILE_NAMES or base.startswith("dockerfile."):
            return self._check_dockerfile(path)
        if base in _MAKEFILE_NAMES:
            return self._check_makefile(path)

        if ext in _PYTHON_EXTS:
            return self._check_python(path)
        elif ext == ".java":
            return self._check_java(path)
        elif ext == ".cs":
            return self._check_csharp(path)
        elif ext in _JS_EXTS:
            return self._check_javascript(path)
        elif ext == ".ts":
            return self._check_typescript(path)
        elif ext == ".tsx":
            # JSX is not handled by stripTypeScriptTypes; use the
            # structural fallback (balanced delimiters outside strings).
            return self._check_structural(path, label="TSX")
        elif ext in _HTML_EXTS:
            return self._check_html(path)
        elif ext in _CSS_EXTS:
            return self._check_css(path)
        elif ext in _XML_EXTS:
            return self._check_xml(path)
        elif ext in _JSON_EXTS:
            return self._check_json(path)
        elif ext == ".jsonc":
            return self._check_jsonc(path)
        elif ext in _YAML_EXTS:
            return self._check_yaml(path)
        elif ext in _TOML_EXTS:
            return self._check_toml(path)
        elif ext in _INI_EXTS:
            return self._check_ini(path)
        elif ext in _SHELL_EXTS:
            return self._check_bash(path)
        elif ext == ".zsh":
            return self._check_zsh(path)
        elif ext == ".fish":
            return self._check_fish(path)
        elif ext in _BATCH_EXTS:
            return self._check_batch(path)
        elif ext in (".rb",):
            return self._check_ruby(path)
        elif ext in (".pl", ".pm"):
            return self._check_perl(path)
        elif ext == ".php":
            return self._check_php(path)
        elif ext == ".ps1":
            return self._check_powershell(path)
        elif ext == ".sql":
            return self._check_sql(path)
        elif ext in _CSV_EXTS:
            return self._check_csv(path)
        elif ext == ".md":
            return self._check_markdown(path)
        elif ext == ".env":
            return self._check_env(path)
        elif ext == ".ics":
            return self._check_ical(path)
        elif ext == ".bib":
            return self._check_bibtex(path)
        elif ext in _BRACE_EXTS:
            return self._check_structural(path, label=ext.lstrip("."))
        else:
            return ToolResult(
                False, "",
                error=(f"Unknown file type '{ext}'. Supported: "
                       f"{', '.join(sorted(self.supported_extensions()))}, "
                       f"Dockerfile, Makefile"),
            )

    # ------------------------------------------------------------------
    # Python
    # ------------------------------------------------------------------
    def _check_python(self, path: str) -> ToolResult:
        try:
            source = _read_text(path)
            compile(source, path, "exec", dont_inherit=True)
            return ToolResult(True, f"Python syntax OK ({path})",
                              summary="Syntax check passed")
        except SyntaxError as e:
            line_text = getattr(e, "text", "") or ""
            return ToolResult(False, f"SyntaxError at line {e.lineno}: {e.msg}\n  {line_text or ''}",
                              error=f"SyntaxError line {e.lineno}: {e.msg}")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Java
    # ------------------------------------------------------------------
    def _check_java(self, path: str) -> ToolResult:
        java_home = EngineConfig.get_java_home()
        javac = None
        if java_home:
            javac = os.path.join(java_home, "bin", "javac")
        if not javac or not os.path.isfile(javac):
            candidates = [
                "/usr/bin/javac",
                "/usr/lib/jvm/default/bin/javac",
                "/usr/lib/jvm/java-17/bin/javac",
                "/opt/homebrew/bin/javac",
                "/usr/local/bin/javac",
                "javac",
            ]
            for c in candidates:
                if os.path.isfile(c):
                    javac = c
                    break
                if c == "javac":
                    try:
                        result = subprocess.run(["which", "javac"], capture_output=True, timeout=5)
                        if result.returncode == 0:
                            javac = "javac"
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                if javac:
                    break

        if not javac:
            return self._check_java_braces(path)

        try:
            result = subprocess.run(
                [javac, "-d", "/tmp", "-Xlint:none", path],
                capture_output=True, text=True, timeout=60
            )
            if result.returncode == 0:
                return ToolResult(True, f"Java syntax OK ({path})", summary="Syntax check passed")
            errors = []
            for line in result.stderr.split("\n"):
                if "error:" in line or "Note:" not in line:
                    errors.append(line.strip())
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0] if errors else "Java compilation failed")
            return ToolResult(True, f"Java syntax OK ({path})", summary="Syntax check passed")
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return self._check_java_braces(path)
        except Exception:
            return self._check_java_braces(path)

    def _check_java_braces(self, path: str) -> ToolResult:
        try:
            lines = _read_text(path).splitlines()
            errors = []
            brace_depth = 0
            paren_depth = 0
            for i, line in enumerate(lines, 1):
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
                    continue
                brace_depth += stripped.count("{") - stripped.count("}")
                paren_depth += stripped.count("(") - stripped.count(")")
                if brace_depth < 0:
                    errors.append(f"Line {i}: Unmatched closing brace")
                    break
                if paren_depth < 0:
                    errors.append(f"Line {i}: Unmatched closing parenthesis")
                    break
            if brace_depth != 0:
                errors.append(f"Unmatched braces: {brace_depth} unclosed")
            if paren_depth != 0:
                errors.append(f"Unmatched parentheses: {paren_depth} unclosed")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, f"Java syntax OK ({path}) [braces]", summary="Basic syntax check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # C#
    # ------------------------------------------------------------------
    def _check_csharp(self, path: str) -> ToolResult:
        dotnet = None
        dotnet_cli = EngineConfig.get_dotnet_cli_path()
        if dotnet_cli and os.path.isfile(dotnet_cli):
            dotnet = dotnet_cli
        else:
            candidates = [
                "/usr/share/dotnet/dotnet",
                "/usr/bin/dotnet",
                "/usr/local/bin/dotnet",
                "/opt/homebrew/bin/dotnet",
                "/opt/homebrew/opt/dotnet/libexec/bin/dotnet",
                "dotnet",
            ]
            for c in candidates:
                if os.path.isfile(c) or (c == "dotnet" and subprocess.run(["which", "dotnet"], capture_output=True).returncode == 0):
                    dotnet = c
                    break

        if not dotnet:
            return self._check_csharp_braces(path)

        try:
            csproj_dir = None
            search_dir = os.path.dirname(path)
            for fname in os.listdir(search_dir):
                if fname.endswith(".csproj"):
                    csproj_dir = search_dir
                    break
            if not csproj_dir:
                for _ in range(4):
                    search_dir = os.path.dirname(search_dir)
                    if not search_dir or search_dir == "/":
                        break
                    for fname in os.listdir(search_dir):
                        if fname.endswith(".csproj"):
                            csproj_dir = search_dir
                            break
                    if csproj_dir:
                        break

            if csproj_dir:
                csproj_file = None
                for fname in os.listdir(csproj_dir):
                    if fname.endswith(".csproj"):
                        csproj_file = os.path.join(csproj_dir, fname)
                        break

                if csproj_file:
                    result = subprocess.run(
                        [dotnet, "build", csproj_file, "-v", "q"],
                        capture_output=True, text=True, timeout=120
                    )
                    if result.returncode == 0:
                        return ToolResult(True, f"C# syntax OK ({path})", summary="Syntax check passed")
                    errors = []
                    for line in result.stderr.split("\n"):
                        if "error CS" in line or "Error " in line:
                            errors.append(line.strip())
                    if errors:
                        return ToolResult(False, "\n".join(errors), error=errors[0])
                    return ToolResult(False, result.stderr, error="Error: C# compilation failed")

            with tempfile.TemporaryDirectory() as tmpdir:
                proj_file = os.path.join(tmpdir, "check.csproj")
                with open(proj_file, "w") as f:
                    f.write('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>')

                src_dir = os.path.join(tmpdir, "src")
                os.makedirs(src_dir)
                shutil.copy2(path, os.path.join(src_dir, os.path.basename(path)))

                result = subprocess.run(
                    [dotnet, "build", tmpdir, "-v", "q"],
                    capture_output=True, text=True, timeout=60
                )
                if result.returncode == 0:
                    return ToolResult(True, f"C# syntax OK ({path})", summary="Syntax check passed")
                errors = []
                for line in result.stderr.split("\n"):
                    if "error CS" in line:
                        errors.append(line.strip())
                if errors:
                    return ToolResult(False, "\n".join(errors), error=errors[0])
                return ToolResult(False, result.stderr, error="Error: C# compilation failed")
        except FileNotFoundError:
            return self._check_csharp_braces(path)
        except subprocess.TimeoutExpired:
            return self._check_csharp_braces(path)
        except Exception:
            return self._check_csharp_braces(path)

    def _check_csharp_braces(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            errors = []
            brace_depth = 0
            paren_depth = 0
            for line in content.split("\n"):
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
                    continue
                cleaned = re.sub(r'["\'].*?["\']', "", stripped)
                brace_depth += cleaned.count("{") - cleaned.count("}")
                paren_depth += cleaned.count("(") - cleaned.count(")")
                if brace_depth < 0:
                    errors.append("Unmatched closing brace")
                    break
                if paren_depth < 0:
                    errors.append("Unmatched closing parenthesis")
                    break
            if brace_depth != 0:
                errors.append(f"Unmatched braces: {brace_depth} unclosed")
            if paren_depth != 0:
                errors.append(f"Unmatched parentheses: {paren_depth} unclosed")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, f"C# syntax OK ({path}) [braces]", summary="Basic syntax check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # JavaScript / TypeScript
    # ------------------------------------------------------------------
    def _check_javascript(self, path: str) -> ToolResult:
        result = _run(["node", "--check", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, "JavaScript syntax OK", summary="Syntax check passed")
            return ToolResult(False, result.stderr, error=result.stderr)
        return self._check_structural(path, label="JavaScript")

    def _check_typescript(self, path: str) -> ToolResult:
        # `node --check` does not understand TypeScript type annotations
        # (and --experimental-strip-types is not applied by --check).
        # Instead, drive Node's built-in module.stripTypeScriptTypes
        # (Node 22.13+) to strip types, then parse the result with
        # vm.Script — parse-only, nothing is executed.  When the API is
        # unavailable (older Node), fall back to a structural check.
        driver = (
            "const fs = require('node:fs');\n"
            "const vm = require('node:vm');\n"
            "const m = require('node:module');\n"
            "if (typeof m.stripTypeScriptTypes !== 'function') { process.exit(3); }\n"
            "const src = fs.readFileSync(process.argv[2], 'utf8');\n"
            "let stripped;\n"
            "try { stripped = m.stripTypeScriptTypes(src, { mode: 'strip' }); }\n"
            "catch (e) { console.error('TYPESTRIP: ' + e.message); process.exit(1); }\n"
            "try { new vm.Script(stripped, { filename: process.argv[2] }); }\n"
            "catch (e) { console.error('SYNTAX: ' + e.message); process.exit(1); }\n"
            "process.exit(0);\n"
        )
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", prefix="tscheck_", delete=False, encoding="utf-8"
            ) as f:
                f.write(driver)
                driver_path = f.name
            try:
                result = _run(["node", driver_path, path], timeout=30)
            finally:
                try:
                    os.unlink(driver_path)
                except OSError:
                    pass
        except Exception:
            return self._check_structural(path, label="TypeScript")
        if result is None:
            return self._check_structural(path, label="TypeScript")
        if result.returncode == 0:
            return ToolResult(True, "TypeScript syntax OK", summary="Syntax check passed")
        if result.returncode == 3:
            # stripTypeScriptTypes not available on this Node version
            return self._check_structural(path, label="TypeScript")
        out = (result.stderr or "").strip()
        return ToolResult(False, out, error=out.split("\n")[0] if out else "TypeScript syntax error")

    # ------------------------------------------------------------------
    # HTML
    # ------------------------------------------------------------------
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
    _RAW_TEXT_TAGS = {"script", "style", "textarea", "title"}

    def _check_html(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            errors = []
            stack = []  # (tag, line)
            i, n = 0, len(content)
            line = 1
            while i < n:
                ch = content[i]
                if ch == "\n":
                    line += 1
                    i += 1
                    continue
                if ch != "<":
                    i += 1
                    continue
                # Comment
                if content.startswith("<!--", i):
                    end = content.find("-->", i + 4)
                    if end == -1:
                        errors.append(f"Line {line}: unterminated HTML comment")
                        break
                    line += content.count("\n", i, end + 3)
                    i = end + 3
                    continue
                # Doctype / processing instruction / CDATA
                if content.startswith("<!", i) or content.startswith("<?", i):
                    end = content.find(">", i + 2)
                    if end == -1:
                        errors.append(f"Line {line}: unterminated declaration")
                        break
                    line += content.count("\n", i, end + 1)
                    i = end + 1
                    continue
                m = re.match(r"</?\s*([a-zA-Z][\w-]*)([^>]*)>", content[i:])
                if not m:
                    i += 1  # stray '<' in text — not a tag
                    continue
                tag = m.group(1).lower()
                attrs = m.group(2)
                tag_line = line
                line += content.count("\n", i, i + m.end())
                i += m.end()
                if m.group(0).startswith("</"):
                    if not stack:
                        errors.append(f"Line {tag_line}: closing tag </{tag}> with no matching open tag")
                    elif stack[-1][0] == tag:
                        stack.pop()
                    elif any(t == tag for t, _ in stack):
                        # Mismatched nesting: pop until the matching tag
                        while stack and stack[-1][0] != tag:
                            errors.append(f"Line {tag_line}: <{stack[-1][0]}> (opened line {stack[-1][1]}) not closed before </{tag}>")
                            stack.pop()
                        if stack:
                            stack.pop()
                    else:
                        errors.append(f"Line {tag_line}: closing tag </{tag}> has no matching open tag")
                    continue
                # Opening tag
                if tag in self._VOID_TAGS or attrs.rstrip().endswith("/"):
                    continue
                if tag in self._RAW_TEXT_TAGS:
                    close = re.search(r"</\s*" + re.escape(tag) + r"\s*>", content[i:], re.IGNORECASE)
                    if not close:
                        errors.append(f"Line {tag_line}: <{tag}> never closed")
                        break
                    line += content.count("\n", i, i + close.end())
                    i += close.end()
                    continue
                stack.append((tag, tag_line))
            for tag, open_line in stack:
                errors.append(f"Line {open_line}: <{tag}> never closed")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, "HTML syntax OK", summary="Basic HTML check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # CSS / SCSS / LESS
    # ------------------------------------------------------------------
    def _check_css(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            # Strip comments and string literals, then count braces.
            cleaned = _strip_strings_and_comments(
                content, line_comments=(), block_comments=(("/*", "*/"),),
                string_quotes=('"', "'"),
            )
            depth = 0
            for lineno, line in enumerate(cleaned.split("\n"), 1):
                depth += line.count("{") - line.count("}")
                if depth < 0:
                    return ToolResult(False, f"Line {lineno}: unmatched closing brace",
                                      error=f"Line {lineno}: unmatched closing brace")
            if depth != 0:
                return ToolResult(False, f"Unmatched CSS braces: {depth} unclosed",
                                  error="Unmatched braces")
            return ToolResult(True, "CSS syntax OK", summary="Basic CSS check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # XML
    # ------------------------------------------------------------------
    def _check_xml(self, path: str) -> ToolResult:
        try:
            import xml.etree.ElementTree as ET
            ET.parse(path)
            return ToolResult(True, "XML syntax OK", summary="XML check passed")
        except Exception as e:
            return ToolResult(False, f"XML ParseError: {e}", error=str(e))

    # ------------------------------------------------------------------
    # JSON / JSONC
    # ------------------------------------------------------------------
    def _check_json(self, path: str) -> ToolResult:
        try:
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
            return ToolResult(True, "JSON syntax OK", summary="JSON check passed")
        except json.JSONDecodeError as e:
            return ToolResult(False, f"JSON ParseError at line {e.lineno}: {e.msg}", error=str(e))
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    def _check_jsonc(self, path: str) -> ToolResult:
        """JSON with comments (VS Code settings etc.): strip // and /* */
        comments outside strings, then parse as JSON."""
        try:
            content = _read_text(path)
            # Remove // and /* */ comments outside strings, then parse.
            cleaned = self._remove_json_comments(content)
            json.loads(cleaned)
            return ToolResult(True, "JSONC syntax OK", summary="JSONC check passed")
        except json.JSONDecodeError as e:
            return ToolResult(False, f"JSONC ParseError at line {e.lineno}: {e.msg}", error=str(e))
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    @staticmethod
    def _remove_json_comments(text: str) -> str:
        out = []
        i, n = 0, len(text)
        in_string = False
        while i < n:
            ch = text[i]
            if in_string:
                out.append(ch)
                if ch == "\\" and i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif text.startswith("//", i):
                end = text.find("\n", i)
                i = n if end == -1 else end
            elif text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)

    # ------------------------------------------------------------------
    # YAML
    # ------------------------------------------------------------------
    def _check_yaml(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
        except Exception as e:
            return ToolResult(False, "", error=str(e))
        try:
            import yaml  # PyYAML — optional, offline
            with open(path, "r", encoding="utf-8") as f:
                list(yaml.safe_load_all(f))
            return ToolResult(True, "YAML syntax OK", summary="YAML check passed")
        except ImportError:
            return self._check_yaml_structural(path, content)
        except Exception as e:
            return ToolResult(False, f"YAML ParseError: {e}", error=str(e))

    def _check_yaml_structural(self, path: str, content: str) -> ToolResult:
        """Fallback when PyYAML is unavailable: tabs, duplicate keys at
        the same indent, and unbalanced flow brackets/quotes."""
        errors = []
        seen_keys: Dict[Tuple[int, str], int] = {}
        flow_depth = 0
        for lineno, raw in enumerate(content.split("\n"), 1):
            if "\t" in raw[: len(raw) - len(raw.lstrip())]:
                errors.append(f"Line {lineno}: tab used for indentation (YAML forbids tabs)")
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            m = re.match(r"^([A-Za-z0-9_.\-]+)\s*:", stripped)
            if m:
                key = (indent, m.group(1))
                if key in seen_keys:
                    errors.append(
                        f"Line {lineno}: duplicate key '{m.group(1)}' "
                        f"(first seen on line {seen_keys[key]})"
                    )
                else:
                    seen_keys[key] = lineno
            # Flow-style bracket balance outside quotes (rough)
            in_s = in_d = False
            for ch in stripped:
                if ch == "'" and not in_d:
                    in_s = not in_s
                elif ch == '"' and not in_s:
                    in_d = not in_d
                elif not in_s and not in_d:
                    if ch in "[{":
                        flow_depth += 1
                    elif ch in "]}":
                        flow_depth -= 1
                        if flow_depth < 0:
                            errors.append(f"Line {lineno}: unmatched closing flow bracket")
                            flow_depth = 0
        if flow_depth != 0:
            errors.append(f"Unbalanced flow brackets: {flow_depth} unclosed")
        if errors:
            return ToolResult(False, "\n".join(errors), error=errors[0])
        return ToolResult(True, f"YAML syntax OK ({path}) [structural]",
                          summary="Basic YAML check passed")

    # ------------------------------------------------------------------
    # TOML
    # ------------------------------------------------------------------
    def _check_toml(self, path: str) -> ToolResult:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception as e:
            return ToolResult(False, "", error=str(e))
        try:
            import tomllib  # Python 3.11+
            tomllib.loads(data.decode("utf-8"))
            return ToolResult(True, "TOML syntax OK", summary="TOML check passed")
        except ModuleNotFoundError:
            pass
        except Exception as e:
            return ToolResult(False, f"TOML ParseError: {e}", error=str(e))
        try:
            import tomli  # type: ignore[import-not-found]  # backport for older Pythons
            tomli.loads(data.decode("utf-8"))
            return ToolResult(True, "TOML syntax OK", summary="TOML check passed")
        except ModuleNotFoundError:
            return self._check_toml_structural(path, data.decode("utf-8", errors="replace"))
        except Exception as e:
            return ToolResult(False, f"TOML ParseError: {e}", error=str(e))

    def _check_toml_structural(self, path: str, content: str) -> ToolResult:
        """Fallback when no TOML parser is installed: section headers,
        key = value shape, and balanced brackets/quotes."""
        errors = []
        for lineno, raw in enumerate(content.split("\n"), 1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("["):
                if not stripped.endswith("]") or stripped.count("[") != stripped.count("]"):
                    errors.append(f"Line {lineno}: malformed table header")
                continue
            if "=" not in stripped:
                errors.append(f"Line {lineno}: expected 'key = value'")
                continue
            key, _, value = stripped.partition("=")
            if not key.strip():
                errors.append(f"Line {lineno}: missing key before '='")
            value = value.strip()
            if value.startswith('"') and not value.endswith('"'):
                errors.append(f"Line {lineno}: unterminated string")
            if value.startswith("'") and not value.endswith("'"):
                errors.append(f"Line {lineno}: unterminated literal string")
            if value.count("[") != value.count("]"):
                errors.append(f"Line {lineno}: unbalanced array brackets")
            if value.count("{") != value.count("}"):
                errors.append(f"Line {lineno}: unbalanced inline-table braces")
        if errors:
            return ToolResult(False, "\n".join(errors), error=errors[0])
        return ToolResult(True, f"TOML syntax OK ({path}) [structural]",
                          summary="Basic TOML check passed")

    # ------------------------------------------------------------------
    # INI / CFG / CONF / PROPERTIES
    # ------------------------------------------------------------------
    def _check_ini(self, path: str) -> ToolResult:
        try:
            parser = configparser.ConfigParser(interpolation=None)
            parser.optionxform = str  # type: ignore[assignment]  # preserve case
            with open(path, "r", encoding="utf-8") as f:
                parser.read_file(f)
            return ToolResult(True, "INI syntax OK", summary="INI check passed")
        except configparser.Error as e:
            return ToolResult(False, f"INI ParseError: {e}", error=str(e))
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Shell
    # ------------------------------------------------------------------
    def _check_bash(self, path: str) -> ToolResult:
        """Check bash/shell syntax using bash -n (noexec)."""
        result = _run(["bash", "-n", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"Bash syntax OK ({path})", summary="Bash syntax check passed")
            errors = [e for e in result.stderr.strip().split("\n") if e]
            return ToolResult(False, "\n".join(errors), error=errors[0] if errors else "Bash syntax error")
        return self._check_bash_fallback(path)

    def _check_bash_fallback(self, path: str) -> ToolResult:
        """Fallback bash syntax check using brace/paren counting."""
        try:
            lines = _read_text(path).splitlines()
            errors = []
            brace_depth = 0
            paren_depth = 0
            in_single_quote = False
            in_double_quote = False
            for i, line in enumerate(lines, 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for ch in line:
                    if ch == "'" and not in_double_quote:
                        in_single_quote = not in_single_quote
                    elif ch == '"' and not in_single_quote:
                        in_double_quote = not in_double_quote
                    elif not in_single_quote and not in_double_quote:
                        if ch == "{":
                            brace_depth += 1
                        elif ch == "}":
                            brace_depth -= 1
                            if brace_depth < 0:
                                errors.append(f"Line {i}: Unmatched closing brace")
                                break
                        elif ch == "(":
                            paren_depth += 1
                        elif ch == ")":
                            paren_depth -= 1
                            if paren_depth < 0:
                                errors.append(f"Line {i}: Unmatched closing parenthesis")
                                break
                if errors:
                    break
            if brace_depth != 0:
                errors.append(f"Unmatched braces: {brace_depth} unclosed")
            if paren_depth != 0:
                errors.append(f"Unmatched parentheses: {paren_depth} unclosed")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, f"Bash syntax OK ({path}) [basic check]",
                              summary="Basic bash syntax check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    def _check_zsh(self, path: str) -> ToolResult:
        result = _run(["zsh", "-n", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"Zsh syntax OK ({path})", summary="Zsh syntax check passed")
            errors = [e for e in result.stderr.strip().split("\n") if e]
            return ToolResult(False, "\n".join(errors), error=errors[0] if errors else "Zsh syntax error")
        return self._check_bash_fallback(path)

    def _check_fish(self, path: str) -> ToolResult:
        result = _run(["fish", "-n", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"Fish syntax OK ({path})", summary="Fish syntax check passed")
            errors = [e for e in result.stderr.strip().split("\n") if e]
            return ToolResult(False, "\n".join(errors), error=errors[0] if errors else "Fish syntax error")
        return self._check_structural(path, label="Fish")

    # ------------------------------------------------------------------
    # Windows Batch
    # ------------------------------------------------------------------
    def _check_batch(self, path: str) -> ToolResult:
        """Check batch/cmd syntax using basic structural checks.

        Windows batch files are checked for:
        - Balanced parentheses in if/for/else blocks
        - Balanced percent signs in variable references
        - No unterminated quotes
        """
        try:
            lines = _read_text(path).splitlines()
            errors = []
            paren_depth = 0
            in_quote = False
            for i, line in enumerate(lines, 1):
                stripped = line.strip()
                if stripped.startswith("REM ") or stripped.startswith("::") or stripped.startswith("@REM"):
                    continue
                if not stripped:
                    continue
                for ch in stripped:
                    if ch == '"':
                        in_quote = not in_quote
                    elif ch == "(" and not in_quote:
                        paren_depth += 1
                    elif ch == ")" and not in_quote:
                        paren_depth -= 1
                        if paren_depth < 0:
                            errors.append(f"Line {i}: Unmatched closing parenthesis")
                            break
                if errors:
                    break
            if paren_depth != 0:
                errors.append(f"Unmatched parentheses: {paren_depth} unclosed")
            if in_quote:
                errors.append("Unterminated quote somewhere in the file")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, f"Batch syntax OK ({path}) [basic check]",
                              summary="Basic batch syntax check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Ruby / Perl / PHP / PowerShell
    # ------------------------------------------------------------------
    def _check_ruby(self, path: str) -> ToolResult:
        result = _run(["ruby", "-c", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"Ruby syntax OK ({path})", summary="Ruby syntax check passed")
            out = (result.stderr or result.stdout or "").strip()
            return ToolResult(False, out, error=out.split("\n")[0] if out else "Ruby syntax error")
        return self._check_structural(path, label="Ruby")

    def _check_perl(self, path: str) -> ToolResult:
        result = _run(["perl", "-c", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"Perl syntax OK ({path})", summary="Perl syntax check passed")
            out = (result.stderr or "").strip()
            return ToolResult(False, out, error=out.split("\n")[0] if out else "Perl syntax error")
        return self._check_structural(path, label="Perl")

    def _check_php(self, path: str) -> ToolResult:
        result = _run(["php", "-l", path], timeout=30)
        if result is not None:
            if result.returncode == 0:
                return ToolResult(True, f"PHP syntax OK ({path})", summary="PHP syntax check passed")
            out = (result.stderr or result.stdout or "").strip()
            return ToolResult(False, out, error=out.split("\n")[0] if out else "PHP syntax error")
        return self._check_structural(path, label="PHP")

    def _check_powershell(self, path: str) -> ToolResult:
        pwsh = _which("pwsh") or _which("powershell")
        if pwsh:
            script = (
                "$ErrorActionPreference='Stop'; "
                "$null = [System.Management.Automation.Language.Parser]::ParseFile("
                f"'{path}', [ref]$null, [ref]$null); 'OK'"
            )
            result = _run([pwsh, "-NoProfile", "-NonInteractive", "-Command", script], timeout=30)
            if result is not None:
                if result.returncode == 0 and "OK" in (result.stdout or ""):
                    return ToolResult(True, f"PowerShell syntax OK ({path})",
                                      summary="PowerShell syntax check passed")
                out = (result.stderr or result.stdout or "").strip()
                return ToolResult(False, out, error=out.split("\n")[0] if out else "PowerShell syntax error")
        return self._check_structural(path, label="PowerShell")

    # ------------------------------------------------------------------
    # SQL — prepare-only via stdlib sqlite3 (EXPLAIN never executes)
    # ------------------------------------------------------------------
    def _check_sql(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
        except Exception as e:
            return ToolResult(False, "", error=str(e))
        # Split on semicolons outside quotes/comments (best-effort).
        statements = self._split_sql_statements(content)
        if not statements:
            return ToolResult(True, "SQL syntax OK (no statements)", summary="SQL check passed")
        try:
            conn = sqlite3.connect(":memory:")
            try:
                # EXPLAIN resolves table/column names, so build the schema
                # first by executing DDL in the throwaway in-memory DB.
                # DML/DQL statements are only prepared (EXPLAIN), never run.
                for idx, stmt in enumerate(statements, 1):
                    head = stmt.lstrip().upper()
                    if head.startswith(("CREATE ", "DROP ", "ALTER ", "PRAGMA ")):
                        try:
                            conn.execute(stmt)
                        except sqlite3.Error as e:
                            return ToolResult(
                                False,
                                f"SQL syntax error in statement {idx}: {e}\n{stmt[:200]}",
                                error=f"SQL syntax error in statement {idx}: {e}",
                            )
                    else:
                        try:
                            conn.execute("EXPLAIN " + stmt)
                        except sqlite3.Error as e:
                            return ToolResult(
                                False,
                                f"SQL syntax error in statement {idx}: {e}\n{stmt[:200]}",
                                error=f"SQL syntax error in statement {idx}: {e}",
                            )
            finally:
                conn.close()
            return ToolResult(True, "SQL syntax OK", summary="SQL check passed")
        except sqlite3.Error as e:
            return ToolResult(False, f"SQL check failed: {e}", error=str(e))

    @staticmethod
    def _split_sql_statements(content: str) -> list:
        statements, buf = [], []
        i, n = 0, len(content)
        in_s = in_d = in_backtick = False
        while i < n:
            ch = content[i]
            if in_s:
                buf.append(ch)
                if ch == "'":
                    if i + 1 < n and content[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    in_s = False
                i += 1
                continue
            if in_d:
                buf.append(ch)
                if ch == '"':
                    in_d = False
                i += 1
                continue
            if in_backtick:
                buf.append(ch)
                if ch == "`":
                    in_backtick = False
                i += 1
                continue
            if ch == "'":
                in_s = True
                buf.append(ch)
            elif ch == '"':
                in_d = True
                buf.append(ch)
            elif ch == "`":
                in_backtick = True
                buf.append(ch)
            elif content.startswith("--", i):
                end = content.find("\n", i)
                i = n if end == -1 else end
                continue
            elif content.startswith("/*", i):
                end = content.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            elif ch == ";":
                stmt = "".join(buf).strip()
                if stmt:
                    statements.append(stmt)
                buf = []
            else:
                buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            statements.append(tail)
        return statements

    # ------------------------------------------------------------------
    # CSV / TSV
    # ------------------------------------------------------------------
    def _check_csv(self, path: str) -> ToolResult:
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                dialect = "\t" if path.lower().endswith(".tsv") else ","
                reader = csv.reader(io.StringIO(f.read()), delimiter=dialect)
                rows = list(reader)
            if not rows:
                return ToolResult(True, "CSV syntax OK (empty file)", summary="CSV check passed")
            width = len(rows[0])
            for lineno, row in enumerate(rows, 1):
                if len(row) != width:
                    return ToolResult(
                        False,
                        f"Line {lineno}: expected {width} fields, found {len(row)}",
                        error=f"Line {lineno}: inconsistent field count",
                    )
            return ToolResult(True, "CSV syntax OK", summary="CSV check passed")
        except csv.Error as e:
            return ToolResult(False, f"CSV ParseError: {e}", error=str(e))
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Markdown
    # ------------------------------------------------------------------
    def _check_markdown(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            errors = []
            in_fence = False
            fence_marker = ""
            for lineno, line in enumerate(content.split("\n"), 1):
                m = re.match(r"^\s*(```+|~~~+)", line)
                if m:
                    marker = m.group(1)[:3]
                    if not in_fence:
                        in_fence, fence_marker = True, marker
                    elif marker == fence_marker:
                        in_fence = False
                    continue
                if in_fence:
                    continue
                # Unbalanced inline code backticks (odd count)
                if line.count("`") % 2 != 0:
                    errors.append(f"Line {lineno}: unbalanced inline code backticks")
                # Unclosed link/image brackets
                if line.count("[") != line.count("]"):
                    errors.append(f"Line {lineno}: unbalanced '[' / ']' (link or image)")
            if in_fence:
                errors.append("Unclosed fenced code block")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, "Markdown syntax OK", summary="Markdown check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # dotenv
    # ------------------------------------------------------------------
    def _check_env(self, path: str) -> ToolResult:
        try:
            errors = []
            for lineno, raw in enumerate(_read_text(path).split("\n"), 1):
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("export "):
                    stripped = stripped[len("export "):].strip()
                if "=" not in stripped:
                    errors.append(f"Line {lineno}: expected KEY=value")
                    continue
                key, _, value = stripped.partition("=")
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key.strip()):
                    errors.append(f"Line {lineno}: invalid key '{key.strip()}'")
                value = value.strip()
                if value.startswith('"') and not value.endswith('"'):
                    errors.append(f"Line {lineno}: unterminated double-quoted value")
                if value.startswith("'") and not value.endswith("'"):
                    errors.append(f"Line {lineno}: unterminated single-quoted value")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, ".env syntax OK", summary=".env check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # iCalendar
    # ------------------------------------------------------------------
    def _check_ical(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            # Unfold continuation lines (leading space/tab)
            lines = []
            for raw in content.split("\n"):
                if raw[:1] in (" ", "\t") and lines:
                    lines[-1] += raw[1:]
                else:
                    lines.append(raw)
            errors = []
            stack = []
            for lineno, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                if ":" not in line and ";" not in line:
                    errors.append(f"Line {lineno}: malformed iCalendar line (no ':' or ';')")
                if line.startswith("BEGIN:"):
                    stack.append((line[6:].strip(), lineno))
                elif line.startswith("END:"):
                    comp = line[4:].strip()
                    if not stack or stack[-1][0] != comp:
                        errors.append(f"Line {lineno}: END:{comp} without matching BEGIN")
                    else:
                        stack.pop()
            for comp, open_line in stack:
                errors.append(f"Line {open_line}: BEGIN:{comp} never closed")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, "iCalendar syntax OK", summary="iCalendar check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # BibTeX
    # ------------------------------------------------------------------
    def _check_bibtex(self, path: str) -> ToolResult:
        try:
            content = _read_text(path)
            cleaned = _strip_strings_and_comments(
                content, line_comments=("%",), block_comments=(),
                string_quotes=('"',),
            )
            depth = 0
            for lineno, line in enumerate(cleaned.split("\n"), 1):
                depth += line.count("{") - line.count("}")
                if depth < 0:
                    return ToolResult(False, f"Line {lineno}: unmatched closing brace",
                                      error=f"Line {lineno}: unmatched closing brace")
            if depth != 0:
                return ToolResult(False, f"Unmatched BibTeX braces: {depth} unclosed",
                                  error="Unmatched braces")
            return ToolResult(True, "BibTeX syntax OK", summary="BibTeX check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Dockerfile / Makefile
    # ------------------------------------------------------------------
    _DOCKER_INSTRUCTIONS = {
        "FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV", "ADD",
        "COPY", "ENTRYPOINT", "VOLUME", "USER", "WORKDIR", "ARG", "ONBUILD",
        "STOPSIGNAL", "HEALTHCHECK", "SHELL",
    }

    def _check_dockerfile(self, path: str) -> ToolResult:
        try:
            errors = []
            seen_from = False
            for lineno, raw in enumerate(_read_text(path).split("\n"), 1):
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                word = stripped.split(None, 1)[0].upper()
                if word not in self._DOCKER_INSTRUCTIONS:
                    errors.append(f"Line {lineno}: unknown Dockerfile instruction '{word}'")
                if word == "FROM":
                    seen_from = True
                if stripped.count('"') % 2 != 0:
                    errors.append(f"Line {lineno}: unbalanced double quotes")
            if not seen_from:
                errors.append("No FROM instruction found")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, "Dockerfile syntax OK", summary="Dockerfile check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    def _check_makefile(self, path: str) -> ToolResult:
        try:
            errors = []
            in_recipe = False
            for lineno, raw in enumerate(_read_text(path).split("\n"), 1):
                if raw.startswith("\t"):
                    in_recipe = True
                    continue
                if not raw.strip() or raw.strip().startswith("#"):
                    continue
                in_recipe = False
                if ":" in raw and not raw.lstrip().startswith((".", "$")):
                    # target: prerequisites — fine
                    continue
                if "=" in raw:
                    continue  # variable assignment
                if raw.lstrip().startswith(("-include", "include", "export", "define", "endef", "ifeq", "ifneq", "else", "endif")):
                    continue
                errors.append(f"Line {lineno}: unrecognized Makefile line: {raw.strip()[:60]}")
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            return ToolResult(True, "Makefile syntax OK", summary="Makefile check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))

    # ------------------------------------------------------------------
    # Generic structural fallback (balanced delimiters outside strings)
    # ------------------------------------------------------------------
    def _check_structural(self, path: str, label: str = "") -> ToolResult:
        try:
            content = _read_text(path)
            cleaned = _strip_strings_and_comments(content)
            pairs = {"{": "}", "(": ")", "[": "]"}
            closers = set(pairs.values())
            stack = []  # (char, line)
            errors = []
            for lineno, line in enumerate(cleaned.split("\n"), 1):
                for ch in line:
                    if ch in pairs:
                        stack.append((ch, lineno))
                    elif ch in closers:
                        if not stack or pairs[stack[-1][0]] != ch:
                            errors.append(f"Line {lineno}: unmatched closing '{ch}'")
                            stack.clear()
                            break
                        stack.pop()
                if errors:
                    break
            if not errors and stack:
                errors.append(
                    f"Unclosed delimiter(s): "
                    + ", ".join(f"'{c}' (line {ln})" for c, ln in stack[:5])
                )
            if errors:
                return ToolResult(False, "\n".join(errors), error=errors[0])
            name = label or os.path.splitext(path)[1].lstrip(".")
            return ToolResult(True, f"{name} syntax OK ({path}) [structural]",
                              summary=f"Basic {name} syntax check passed")
        except Exception as e:
            return ToolResult(False, "", error=str(e))
