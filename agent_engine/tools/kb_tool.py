"""kb_tool — Knowledge Base tool for the agent.

Provides tools for knowledge-base operations:
  kb_list_domains  — list all available KB domains (use this first)
  kb_query         — read the mental map and search entries within a domain
  kb_list          — list entries in a domain without full content
  kb_write         — create new entries
  kb_update        — modify existing entries
  kb_archive       — archive an entry (hides from searches and exports)
  kb_unarchive     — restore an archived entry

The KB is stored as Markdown files under:
  <project_root>/kb/<domain>/<YYYY-MM-DD>-<slug>.md

Each entry has YAML frontmatter:
  ---
  title: "..."
  type: strategy|observation|fact|lesson|raw|map
  domain: "..."
  parent_domain: "..." (optional, the parent KB domain for hierarchical organization)
  tags: [tag1, tag2]
  created: "2026-12-15"
  updated: "2026-12-15"
  archived: true|false  (optional, set to true when archived)
  ---

  <body>

WORKFLOW:
  1. Call kb_list_domains to see all available KB domains.
  2. Call kb_query with domain=<chosen_domain> to read entries.
  3. Call kb_list with domain=<chosen_domain> to browse entries.
  4. Call kb_archive or kb_unarchive to manage entry visibility.

The agent auto-initializes a domain on first interaction.
"""

import os
import re
import json
import logging
import zipfile
import time as _time
from datetime import datetime
from typing import Any, Dict, List, Optional

from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine._paths import get_exe_dir


# --- KB storage helpers ---

def _get_kb_base_path():
    """Return the KB base directory.

    If a shared_kb_path is configured in settings, use that as the
    root for all KB data (enabling shared knowledge across projects).
    Otherwise, KB data is stored at the instance level under
    <exe_dir>/aib_instance/kb/ so it is shared across all projects.
    """
    from agent_engine.config import get_global_settings
    from agent_engine._paths import get_exe_dir
    settings = get_global_settings()
    shared_path = settings.get('shared_kb_path', '')
    if shared_path:
        return shared_path
    # Default: instance-level KB directory
    return os.path.join(get_exe_dir(), "aib_instance", "kb")


def _kb_dir(root_dir: str) -> str:
    """Return the KB directory path.

    When a shared_kb_path is configured, all domains live under it
    regardless of project root. Otherwise: <exe_dir>/aib_instance/kb/.
    """
    base = _get_kb_base_path()
    # base is always a valid path now (never None)
    return base


def _domain_dir(root_dir: str, domain: str) -> str:
    """Return the domain directory."""
    return os.path.join(_kb_dir(root_dir), domain)


def _entry_path(root_dir: str, domain: str, slug: str) -> str:
    """Return the full path for an entry file."""
    return os.path.join(_domain_dir(root_dir, domain), f"{slug}.md")


def _persist_step_history_as_artifact(domain: str) -> str:
    """Archive the current step history as a zip artifact.

    Reads steps.jsonl from the active output directory (the last project's
    output_dir under aib_instance/<pid>/output/), zips it with a timestamp,
    and saves it under aib_instance/kb/artifacts/.

    Returns the artifact file path, or empty string on failure.
    """
    try:
        from agent_engine._paths import get_kb_artifacts_dir
        artifacts_dir = get_kb_artifacts_dir()
        os.makedirs(artifacts_dir, exist_ok=True)

        # Walk all project output dirs to find steps.jsonl files
        aib_instance = os.path.join(get_exe_dir(), "aib_instance")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        artifact_name = f"kb_artifact_{domain}_{ts}.zip"
        artifact_path = os.path.join(artifacts_dir, artifact_name)

        with zipfile.ZipFile(artifact_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for pid in sorted(os.listdir(aib_instance)):
                output_dir = os.path.join(aib_instance, pid, "output")
                step_log = os.path.join(output_dir, "steps.jsonl")
                if os.path.isfile(step_log):
                    try:
                        # Include only up to the last 200 lines to keep it manageable
                        with open(step_log, 'r', encoding='utf-8') as sl:
                            lines = sl.readlines()
                        if len(lines) > 200:
                            lines = lines[-200:]
                        zf.writestr(os.path.basename(step_log), ''.join(lines))
                    except Exception:
                        pass
            # Also include the domain's KB entries as context
            kb_domain_dir = os.path.join(_domain_dir("", domain))
            if os.path.isdir(kb_domain_dir):
                for fname in os.listdir(kb_domain_dir):
                    fpath = os.path.join(kb_domain_dir, fname)
                    if os.path.isfile(fpath):
                        zf.write(fpath, f"kb/{os.path.basename(kb_domain_dir)}/{fname}")

        return artifact_path
    except Exception as e:
        logging.warning(f"Failed to persist step history artifact: {e}")
        return ""


def _list_entries(root_dir: str, domain: str) -> List[str]:
    """List all entry file paths for a domain, sorted by name (date-sorted).
    
    Skips files starting with '_' (metadata) and files with 'archived_' prefix.
    """
    d = _domain_dir(root_dir, domain)
    if not os.path.isdir(d):
        return []
    return sorted(
        f for f in os.listdir(d)
        if f.endswith(".md") and not f.startswith("_") and not f.startswith("archived_")
    )


def _list_all_entries(root_dir: str, domain: str) -> List[str]:
    """List ALL entry file paths including archived ones."""
    d = _domain_dir(root_dir, domain)
    if not os.path.isdir(d):
        return []
    return sorted(
        f for f in os.listdir(d)
        if f.endswith(".md") and not f.startswith("_")
    )


def _is_archived_entry(fname: str) -> bool:
    """Check if an entry file is archived (has 'archived_' prefix in name)."""
    return fname.startswith("archived_") or fname.startswith("_archived_")


def _get_entry_status(fname: str) -> str:
    """Return 'archived' if the file has the archived prefix, else 'active'."""
    if fname.startswith("archived_") or fname.startswith("_archived_"):
        return "archived"
    return "active"


def _parse_frontmatter(text: str) -> tuple:
    """Parse YAML-like frontmatter from a Markdown string.

    Returns (frontmatter_dict, body_string).
    """
    body = text
    fm = {}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            body = parts[2].strip()
            for line in parts[1].strip().split("\n"):
                line = line.strip()
                if ":" in line:
                    key, _, val = line.partition(":")
                    key = key.strip()
                    val = val.strip()
                    # Handle inline list: [tag1, tag2]
                    if val.startswith("[") and val.endswith("]"):
                        val = [
                            x.strip().strip('"').strip("'")
                            for x in val[1:-1].split(",")
                            if x.strip()
                        ]
                    else:
                        val = val.strip('"').strip("'")
                    fm[key] = val
    return fm, body


def _build_frontmatter(entry: dict) -> str:
    """Build frontmatter string from an entry dict."""
    lines = ["---"]
    for k in ("title", "type", "domain", "parent_domain", "tags", "created", "updated"):
        v = entry.get(k, "")
        if v == "":
            continue
        if isinstance(v, list):
            lines.append(f"{k}: [{', '.join(str(x) for x in v)}]")
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines)


def _generate_slug(domain: str, title: str) -> str:
    """Generate a date-prefixed slug from a title."""
    date = datetime.now().strftime("%Y-%m-%d")
    # Slugify: lowercase, replace spaces with hyphens, remove non-alphanumeric
    slug = title.lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = slug.strip("-")
    if not slug:
        slug = "untitled"
    return f"{date}-{slug}"


# --- Domain auto-detection ---

def _detect_domain(root_dir: str) -> Optional[str]:
    """Try to infer a domain name from the project structure.

    Checks README, package.json, setup.py, project.json, etc.
    Falls back to the project directory name.
    """
    # Try README.md
    for candidate in ["README.md", "readme.md", "README"]:
        p = os.path.join(root_dir, candidate)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    first_lines = "".join(f.readlines()[:10])
                # Look for project name in first lines
                m = re.search(r"(?i)(?:project|name|title)\s*[:=]\s*[\"']?([a-zA-Z0-9_-]+)", first_lines)
                if m:
                    return m.group(1).lower()
            except Exception:
                pass

    # Try package.json
    p = os.path.join(root_dir, "package.json")
    if os.path.isfile(p):
        try:
            with open(p, "r") as f:
                data = json.load(f)
            return data.get("name", "").lower() or None
        except Exception:
            pass

    # Try setup.py / pyproject.toml for Python
    for candidate in ["setup.py", "pyproject.toml"]:
        p = os.path.join(root_dir, candidate)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    content = f.read()
                m = re.search(r"(?i)(?:name|project_name)\s*=\s*[\"']([^\"']+)", content)
                if m:
                    return m.group(1).lower()
            except Exception:
                pass

    # Fallback: use the project directory name
    return os.path.basename(root_dir).lower() or "unknown"


def _ensure_domain(root_dir: str, domain: str) -> str:
    """Ensure the domain exists (create if needed), return domain name.

    If domain is None or empty, auto-detect and create.
    Creates the mental map entry if it doesn't exist.
    """
    # Auto-detect if needed
    if not domain or domain.strip() == "":
        domain = _detect_domain(root_dir) or "unknown"

    d = _domain_dir(root_dir, domain)
    os.makedirs(d, exist_ok=True)

    # Check if mental map exists; create if not
    map_path = os.path.join(d, "_map.md")
    if not os.path.isfile(map_path):
        now = datetime.now().strftime("%Y-%m-%d")
        map_entry = {
            "title": f"{domain.title()} mental map",
            "type": "map",
            "domain": domain,
            "tags": [],
            "created": now,
            "updated": now,
        }
        content = _build_frontmatter(map_entry)
        content += f"\n# {domain.title()} Mental Map\n\n## Structure\n\n## Known patterns\n\n## Known gotchas\n\n## Active issues\n"
        with open(map_path, "w", encoding="utf-8") as f:
            f.write(content)

    return domain


# --- Tool base class ---

class KBToolBase(BaseTool):
    """Base class for KB tools."""

    def _get_domain(self, params: Dict[str, Any]) -> str:
        """Get or auto-detect the domain from params or project context."""
        domain = params.get("domain", "")
        if not domain or domain.strip() == "":
            domain = _detect_domain(self.root_dir) or "unknown"
        return domain

    def _ensure_kb_initialized(self, domain: str) -> str:
        """Ensure domain is initialized, return domain name."""
        return _ensure_domain(self.root_dir, domain)


# --- kb_query tool ---

class KBQueryTool(KBToolBase):
    """Query the knowledge base for entries and the mental map.

    Usage:
      - To LIST ALL AVAILABLE DOMAINS: call with no domain parameter
        → returns a list of all KB domains with entry counts
      - To read the mental map: domain=<domain>
      - To search entries: domain=<domain> query=<search_term>
      - To filter by type: domain=<domain> query=<term> type=<type>
      - To list all entries in a domain: domain=<domain> list=true
      - To show archived entries: domain=<domain> show_archived=true

    Types: strategy, observation, fact, lesson, raw, map
    """

    name = "kb_query"
    description = (
        "Query the knowledge base for entries and the mental map. "
        "Call with NO domain parameter to list all available KB domains. "
        "Then use domain=<chosen_domain> to query within a specific domain. "
        "Parameters: domain (optional — omit to list all domains; provide to query), "
        "query (optional, search term), type (optional, filter by type: "
        "strategy|observation|fact|lesson|raw|map), list (optional, true to list all entries), "
        "show_archived (optional, true to include archived entries). "
        "Returns the mental map first, then matching entries with their content."
    )
    parameters = {
        "domain": "string (optional — omit to list all domains; provide to query within a domain)",
        "query": "string (optional, search term to filter entries)",
        "type": "string (optional, filter by type: strategy|observation|fact|lesson|raw|map)",
        "list": "string (optional, 'true' to list all entries without content)",
        "show_archived": "string (optional, 'true' to include archived entries)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = params.get("domain", "")
        show_archived = params.get("show_archived", "").lower() == "true"

        query = params.get("query", "").lower()
        entry_type = params.get("type", "")
        do_list = params.get("list", "").lower() == "true"

        # --- No domain specified: list all available domains ---
        if not domain or domain.strip() == "":
            kb_base = _get_kb_base_path()
            if not os.path.isdir(kb_base):
                return ToolResult(True, "No KB domains found.", summary="No KB domains available.")
            domain_names = sorted(
                d for d in os.listdir(kb_base)
                if os.path.isdir(os.path.join(kb_base, d))
            )
            if not domain_names:
                return ToolResult(True, "No KB domains found. The agent creates domains on first interaction.", summary="No domains found.")
            lines = [f"Available KB Domains ({len(domain_names)}):"]
            for dn in domain_names:
                dpath = os.path.join(kb_base, dn)
                entry_count = len([f for f in os.listdir(dpath) if f.endswith(".md") and not f.startswith("_")])
                lines.append(f"  • {dn} — {entry_count} entry/entries")
            return ToolResult(
                True,
                "\n".join(lines),
                summary=f"Found {len(domain_names)} domain(s). Use kb_query with domain=<name> to query.",
            )

        # --- Domain specified: proceed with normal query ---
        domain = self._ensure_kb_initialized(domain)
        results = []
        map_found = False

        # Always include the mental map
        map_path = os.path.join(_domain_dir(self.root_dir, domain), "_map.md")
        if os.path.isfile(map_path):
            try:
                with open(map_path, "r", encoding="utf-8") as f:
                    map_text = f.read()
                fm, body = _parse_frontmatter(map_text)
                if not query or any(query in k.lower() or query in v.lower()
                                   for k, v in fm.items()) or query in body.lower():
                    results.append({
                        "title": fm.get("title", "Mental Map"),
                        "type": "map",
                        "content": body[:2000] if not do_list else "[content omitted — use query without list=true]",
                        "is_map": True,
                    })
                    map_found = True
            except Exception:
                pass

        # Search entries
        entries = _list_entries(self.root_dir, domain)
        for fname in entries:
            fpath = os.path.join(_domain_dir(self.root_dir, domain), fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    text = f.read()
                fm, body = _parse_frontmatter(text)

                # Filter by type
                if entry_type and fm.get("type", "") != entry_type:
                    continue

                # Filter by query
                searchable = f"{fm.get('title', '')} {fm.get('tags', '')} {body}".lower()
                if query and query not in searchable:
                    continue

                results.append({
                    "title": fm.get("title", fname),
                    "type": fm.get("type", "fact"),
                    "tags": fm.get("tags", []),
                    "content": body[:2000] if not do_list else "[content omitted]",
                    "filename": fname,
                    "status": "active",
                })
            except Exception:
                continue

        # Also include archived entries if requested
        if show_archived:
            all_entries = _list_all_entries(self.root_dir, domain)
            for fname in all_entries:
                if fname in entries:
                    continue  # already processed
                try:
                    with open(fname := os.path.join(_domain_dir(self.root_dir, domain), fname), "r", encoding="utf-8") as f:
                        text = f.read()
                    fm, body = _parse_frontmatter(text)
                    if entry_type and fm.get("type", "") != entry_type:
                        continue
                    searchable = f"{fm.get('title', '')} {fm.get('tags', '')} {body}".lower()
                    if query and query not in searchable:
                        continue
                    results.append({
                        "title": fm.get("title", fname),
                        "type": fm.get("type", "fact"),
                        "tags": fm.get("tags", []),
                        "content": body[:2000] if not do_list else "[content omitted]",
                        "filename": os.path.basename(os.path.join(_domain_dir(self.root_dir, domain), fname)),
                        "status": "archived",
                    })
                except Exception:
                    continue

        if not results:
            return ToolResult(
                True,
                f"No entries found in domain '{domain}'."
                + (f" (query: '{query}')" if query else ""),
                summary=f"No entries found for domain '{domain}'.",
            )

        # Format results
        lines = [f"Knowledge Base — Domain: {domain.title()}"]
        lines.append(f"Entries found: {len(results)}\n")

        for i, r in enumerate(results, 1):
            icon = "🗺️" if r.get("is_map") else "📄"
            status_label = " [ARCHIVED]" if r.get("status") == "archived" else ""
            lines.append(f"---")
            lines.append(f"{icon} {r.get('title', 'Untitled')}{status_label}")
            lines.append(f"Type: {r.get('type', 'unknown')}")
            if r.get("tags"):
                lines.append(f"Tags: {', '.join(r['tags'])}")
            lines.append(f"Content:\n{r.get('content', '')}")
            lines.append("")

        return ToolResult(
            True,
            "\n".join(lines),
            summary=f"Found {len(results)} entry/entries in domain '{domain}'.",
        )


# --- kb_write tool ---

class KBWriteTool(KBToolBase):
    """Write a new entry to the knowledge base.

    Creates a new entry file in the specified domain.
    The entry is auto-categorized and date-stamped.

    Parameters:
      domain: the project/domain name (auto-detected if omitted)
      type: the entry type (strategy|observation|fact|lesson|raw|map)
      title: a descriptive title for the entry
      tags: comma-separated tags (optional)
      content: the body text of the entry
    """

    name = "kb_write"
    description = (
        "Write a new entry to the knowledge base. "
        "Parameters: domain (the project/domain, auto-detected if omitted), "
        "type (strategy|observation|fact|lesson|raw|map), "
        "title (descriptive title), "
        "tags (comma-separated, optional), "
        "content (the entry body text). "
        "Creates a date-stamped file in the domain directory."
    )
    parameters = {
        "domain": "string (optional, auto-detected if omitted)",
        "type": "string (strategy|observation|fact|lesson|raw|map)",
        "title": "string (descriptive title)",
        "tags": "string (comma-separated, optional)",
        "content": "string (the entry body)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._get_domain(params)
        domain = self._ensure_kb_initialized(domain)

        entry_type = params.get("type", "fact")
        title = params.get("title", "Untitled")
        tags_str = params.get("tags", "")
        content = params.get("content", "")

        # Parse tags
        tags = [t.strip() for t in tags_str.split(",") if t.strip()] if tags_str else []

        # Generate slug
        slug = _generate_slug(domain, title)

        # Check for collision — append counter if needed
        fpath = _entry_path(self.root_dir, domain, slug)
        counter = 1
        while os.path.exists(fpath):
            slug = f"{slug}-{counter}"
            fpath = _entry_path(self.root_dir, domain, slug)
            counter += 1

        now = datetime.now().strftime("%Y-%m-%d")
        entry = {
            "title": title,
            "type": entry_type,
            "domain": domain,
            "tags": tags,
            "created": now,
            "updated": now,
        }

        frontmatter = _build_frontmatter(entry)
        with open(fpath, "w", encoding='utf-8') as f:
            f.write(f"{frontmatter}\n\n{content}")

        # Persist step history as artifact for traceability
        artifact_path = _persist_step_history_as_artifact(domain)
        artifact_ref = f"\n\n[Step History Artifact: {os.path.basename(artifact_path)}]" if artifact_path else ""

        return ToolResult(
            True,
            f"Entry written: {title}\n"
            f"Domain: {domain}\n"
            f"Type: {entry_type}\n"
            f"File: kb/{domain}/{slug}.md"
            f"{artifact_ref}",
            summary=f"Written entry '{title}' to domain '{domain}'.",
        )


# --- kb_update tool ---

class KBUpdateTool(KBToolBase):
    """Update an existing knowledge base entry.

    Modifies an existing entry by filename or title in the specified domain.
    Supports updating the body, tags, or both.

    Parameters:
      domain: the project/domain name
      filename: the entry filename (from kb_query results)
      title: new title (optional)
      content: new body content (optional)
      tags: new comma-separated tags (optional)
    """

    name = "kb_update"
    description = (
        "Update an existing knowledge base entry. "
        "Parameters: domain (required), filename (the entry file from kb_query), "
        "title (new title, optional), content (new body, optional), "
        "tags (new comma-separated tags, optional). "
        "Updates the entry in place, preserving the file path."
    )
    parameters = {
        "domain": "string (required, the project/domain name)",
        "filename": "string (the entry filename from kb_query results)",
        "title": "string (new title, optional)",
        "content": "string (new body content, optional)",
        "tags": "string (new comma-separated tags, optional)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))
        filename = params.get("filename", "")
        new_title = params.get("title", "")
        new_content = params.get("content", "")
        new_tags = params.get("tags", "")

        fpath = os.path.join(_domain_dir(self.root_dir, domain), filename)
        if not os.path.isfile(fpath):
            return ToolResult(
                False, "",
                error=f"Entry not found: {filename}",
            )

        with open(fpath, "r", encoding="utf-8") as f:
            text = f.read()

        fm, body = _parse_frontmatter(text)

        if new_title:
            fm["title"] = new_title
        if new_tags:
            fm["tags"] = [t.strip() for t in new_tags.split(",") if t.strip()]
        if new_content:
            body = new_content
        fm["updated"] = datetime.now().strftime("%Y-%m-%d")

        new_text = _build_frontmatter(fm) + f"\n\n{body}"
        with open(fpath, "w", encoding='utf-8') as f:
            f.write(new_text)

        # Persist step history as artifact for traceability
        artifact_path = _persist_step_history_as_artifact(domain)
        artifact_ref = f"\n\n[Step History Artifact: {os.path.basename(artifact_path)}]" if artifact_path else ""

        return ToolResult(
            True,
            f"Updated entry: {fm.get('title', filename)}\n"
            f"File: kb/{domain}/{filename}"
            f"{artifact_ref}",
            summary=f"Updated entry '{filename}' in domain '{domain}'.",
        )

# --- kb_list tool ---

class KBListTool(KBToolBase):
    """List entries in the knowledge base without full content.
    
    This provides an abstracted view for browsing.
    
    Parameters:
      domain: the project/domain name
      type: (optional) filter by type
    """

    name = "kb_list"
    description = (
        "List entries in the knowledge base without their full content. "
        "Provides an abstracted view of titles, types, and tags. "
        "Parameters: domain (required), type (optional, filter by type), "
        "show_archived (optional, 'true' to include archived entries)."
    )
    parameters = {
        "domain": "string (required, the project/domain name)",
        "type": "string (optional, filter by type: strategy|observation|fact|lesson|raw|map)",
        "show_archived": "string (optional, 'true' to include archived entries)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))
        entry_type = params.get("type", "")
        show_archived = params.get("show_archived", "").lower() == "true"

        entries = _list_entries(self.root_dir, domain)
        if show_archived:
            all_entries = _list_all_entries(self.root_dir, domain)
            entries = [f for f in all_entries if f not in entries] + entries
        summary_list = []
        
        for fname in entries:
            fpath = os.path.join(_domain_dir(self.root_dir, domain), fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    text = f.read()
                fm, _ = _parse_frontmatter(text)

                if entry_type and fm.get("type", "") != entry_type:
                    continue

                summary_list.append({
                    "title": fm.get("title", fname),
                    "type": fm.get("type", "fact"),
                    "tags": fm.get("tags", []),
                    "updated": fm.get("updated", "")
                })
            except Exception:
                continue

        if not summary_list:
            return ToolResult(True, f"No entries found in domain '{domain}'.", summary=f"No entries in {domain}.")

        output = f"Knowledge Base Summary — Domain: {domain.title()}\n"
        output += f"Total entries: {len(summary_list)}\n\n"
        for i, e in enumerate(summary_list, 1):
            status = e.get("status", "active")
            status_prefix = "[ARCHIVED] " if status == "archived" else ""
            output += f"{i}. [{e['type'].upper()}] {status_prefix}{e['title']} (Tags: {', '.join(e['tags']) if e['tags'] else 'none'}) | Updated: {e['updated']}\n"

        return ToolResult(
            True,
            output,
            summary=f"Found {len(summary_list)} entries in domain '{domain}'."
        )


# --- kb_update_map tool ---

class KBUpdateMapTool(KBToolBase):
    """Update the mental map for a knowledge base domain.

    The mental map is a living document the agent maintains to track
    its understanding of the project. Use this to update the map
    sections (Structure, Known patterns, Known gotchas, Active issues).

    Parameters:
      domain: the project/domain name
      content: the new full mental map body text (everything after the frontmatter)
    """

    name = "kb_update_map"
    description = (
        "Update the mental map for a knowledge base domain. "
        "The mental map is a living document that tracks the agent's "
        "understanding of the project. Use this to update sections "
        "like Structure, Known patterns, Known gotchas, and Active issues. "
        "Parameters: domain (required), content (the new full body text)."
    )
    parameters = {
        "domain": "string (required, the project/domain name)",
        "content": "string (the new full mental map body text)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))

        new_content = params.get("content", "")
        map_path = os.path.join(_domain_dir(self.root_dir, domain), "_map.md")

        existing_text = ""
        if os.path.isfile(map_path):
            with open(map_path, "r", encoding="utf-8") as f:
                existing_text = f.read()

        if existing_text:
            fm, _ = _parse_frontmatter(existing_text)
        else:
            fm = {}

        fm["title"] = f"{domain.title()} mental map"
        fm["type"] = "map"
        fm["domain"] = domain
        fm["updated"] = datetime.now().strftime("%Y-%m-%d")

        new_text = _build_frontmatter(fm) + f"\n\n{new_content}"
        with open(map_path, "w", encoding='utf-8') as f:
            f.write(new_text)

        return ToolResult(
            True,
            f"Updated mental map for domain '{domain}'.",
            summary=f"Updated mental map in domain '{domain}'.",
        )


# --- kb_associate_domain tool ---

class KBAssociateDomainTool(KBToolBase):
    """Associate a KB domain with a parent domain to create a hierarchy.

    This allows the agent to reassociate a domain so it becomes a branch
    of another KB domain. The parent_domain is stored in the domain's
    metadata file. Defaults to 'root' or 'none' if not specified.

    Parameters:
      domain: the domain to reassociate
      parent_domain: the parent domain name (default: 'none')
    """

    name = "kb_associate_domain"
    description = (
        "Associate a KB domain with a parent domain to create a hierarchy. "
        "The agent can use this to reassociate a domain so it becomes a "
        "branch of another KB domain. Defaults to 'root' or 'none' if not "
        "specified. Parameters: domain (required), parent_domain (default: 'none')."
    )
    parameters = {
        "domain": "string (required, the domain to reassociate)",
        "parent_domain": "string (optional, parent domain name; default: 'none')",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))
        parent_domain = params.get("parent_domain", "none") or "none"

        # Write metadata file for the domain
        meta_path = os.path.join(_domain_dir(self.root_dir, domain), "_domain_meta.json")
        meta = {"parent_domain": parent_domain, "updated": datetime.now().strftime("%Y-%m-%d")}
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

        return ToolResult(
            True,
            f"Domain '{domain}' is now associated with parent domain '{parent_domain}'.",
            summary=f"Associated domain '{domain}' with parent '{parent_domain}'.",
        )


# --- kb_archive tool ---

class KBArchiveTool(KBToolBase):
    """Archive a KB entry so it no longer appears in searches or exports.
    
    Renames the file with an 'archived_' prefix. The entry can be restored
    with kb_unarchive.

    Parameters:
      domain: the project/domain name
      filename: the entry filename (from kb_query or kb_list results)
    """

    name = "kb_archive"
    description = (
        "Archive a KB entry so it no longer appears in searches or exports. "
        "Renames the file with an 'archived_' prefix. "
        "Parameters: domain (required), filename (the entry file from kb_query/kb_list)."
    )
    parameters = {
        "domain": "string (required, the project/domain name)",
        "filename": "string (the entry filename from kb_query or kb_list)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))
        filename = params.get("filename", "")
        fpath = os.path.join(_domain_dir(self.root_dir, domain), filename)
        if not os.path.isfile(fpath):
            return ToolResult(False, "", error=f"Entry not found: {filename}")
        new_name = "archived_" + filename
        new_path = os.path.join(_domain_dir(self.root_dir, domain), new_name)
        os.rename(fpath, new_path)
        return ToolResult(
            True,
            f"Archived entry: {filename} → {new_name}",
            summary=f"Archived '{filename}' in domain '{domain}'.",
        )


# --- kb_unarchive tool ---

class KBUnarchiveTool(KBToolBase):
    """Unarchive a KB entry so it reappears in searches and exports.
    
    Removes the 'archived_' prefix from the filename.

    Parameters:
      domain: the project/domain name
      filename: the archived entry filename (from kb_query with show_archived=true)
    """

    name = "kb_unarchive"
    description = (
        "Unarchive a KB entry so it reappears in searches and exports. "
        "Removes the 'archived_' prefix from the filename. "
        "Parameters: domain (required), filename (the archived entry file)."
    )
    parameters = {
        "domain": "string (required, the project/domain name)",
        "filename": "string (the archived entry filename)",
    }

    def execute(self, params: Dict[str, str]) -> ToolResult:
        domain = self._ensure_kb_initialized(params.get("domain", ""))
        filename = params.get("filename", "")
        fpath = os.path.join(_domain_dir(self.root_dir, domain), filename)
        if not os.path.isfile(fpath):
            return ToolResult(False, "", error=f"Entry not found: {filename}")
        new_name = filename.replace("archived_", "", 1).replace("_archived_", "", 1)
        if new_name == filename:
            return ToolResult(False, "", error=f"File is not archived: {filename}")
        new_path = os.path.join(_domain_dir(self.root_dir, domain), new_name)
        os.rename(fpath, new_path)
        return ToolResult(
            True,
            f"Unarchived entry: {filename} → {new_name}",
            summary=f"Unarchived '{filename}' in domain '{domain}'.",
        )

