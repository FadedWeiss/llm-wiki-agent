"""
Shared utilities for LLM Wiki tools.

Centralizes functions that were previously copy-pasted across tool files:
read_file, write_file, call_llm, sha256, extract_wikilinks, all_wiki_pages, append_log.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote

# ── Paths ──────────────────────────────────────────────────────────────

# Keep the invocation path. An experimental wiki may link only its tools/ here.
REPO_ROOT = Path(__file__).parent.parent
WIKI_DIR = REPO_ROOT / "wiki"
RAW_DIR = REPO_ROOT / "raw"
INDEX_FILE = WIKI_DIR / "index.md"
LOG_FILE = WIKI_DIR / "log.md"
OVERVIEW_FILE = WIKI_DIR / "overview.md"
GRAPH_DIR = REPO_ROOT / "graph"
SCHEMA_FILE = REPO_ROOT / "CLAUDE.md"

# Default metadata files to exclude from wiki page listings.
_META_EXCLUDE = {"index.md", "log.md", "lint-report.md", "health-report.md"}


# ── File I/O ───────────────────────────────────────────────────────────

def read_file(path: Path) -> str:
    """Read file contents as UTF-8. Returns empty string if file doesn't exist."""
    return path.read_text(encoding="utf-8") if path.exists() else ""


def is_protected(content: str) -> bool:
    """Keep reviewed pages and explicitly marked manual edits intact."""
    header = re.match(r"\A\ufeff?---\n(.*?)\n---(?:\n|$)", content, re.S)
    return "<!-- manual -->" in content or bool(
        header and re.search(r"^reviewed:\s*true\s*(?:#.*)?$", header[1], re.M | re.I)
    )


def require_editable(path: Path):
    if not path.resolve().is_relative_to(WIKI_DIR.resolve()):
        raise ValueError(f"Page outside wiki: {path}")
    if is_protected(read_file(path)):
        raise PermissionError(f"受保护的页面 {path.name}，请另写修订提案")


def write_file(path: Path, content: str):
    """Write UTF-8 content to file, creating parent directories as needed."""
    require_editable(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    print(f"  wrote: {path.relative_to(REPO_ROOT)}")


# ── LLM ────────────────────────────────────────────────────────────────

def call_llm(
    prompt: str,
    model_env: str = "LLM_MODEL",
    default_model: str = "claude-3-5-sonnet-latest",
    max_tokens: int = 4096,
) -> str:
    """Call an LLM via litellm.

    Args:
        prompt: The user prompt.
        model_env: Environment variable name for model selection.
        default_model: Fallback model if env var is unset.
        max_tokens: Maximum response tokens.  0 or None to omit the limit.
    """
    try:
        from litellm import completion
    except ImportError:
        print("Error: litellm not installed. Run: pip install litellm")
        sys.exit(1)

    model = os.getenv(model_env, default_model)

    kwargs: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    if max_tokens:
        kwargs["max_tokens"] = max_tokens

    response = completion(**kwargs)
    return response.choices[0].message.content


# ── Hashing ────────────────────────────────────────────────────────────

def sha256(text: str, truncate: int = 0) -> str:
    """SHA-256 hex digest of *text*, optionally truncated to *truncate* chars.

    Default is the full 64-char hash. Pass truncate=16 for a display prefix.
    """
    h = hashlib.sha256(text.encode()).hexdigest()
    return h[:truncate] if truncate else h


# ── Wiki helpers ───────────────────────────────────────────────────────

def wikilink_refs(content: str):
    """Yield (page, heading) including local anchors and escaped table aliases."""
    for target in re.findall(r"\[\[([^\]\n]+)\]\]", content):
        page, _, heading = target.partition("|")[0].rstrip("\\").partition("#")
        yield page.strip().removesuffix(".md"), heading.strip()


def extract_wikilinks(content: str, unique: bool = False) -> list[str]:
    """Resolve page names for graph, lint and ingest; headings aren't nodes."""
    links = [Path(page).name for page, _ in wikilink_refs(content) if page]
    return list(dict.fromkeys(links)) if unique else links


def index_entries(content: str, pages: list[Path]):
    """Share relative Markdown and Obsidian index targets across health and query."""
    for title, href in re.findall(r"\[([^\]\n]+)\]\(([^)\n]+\.md)\)", content):
        yield title, unquote(href)
    by_name = {p.stem: p.relative_to(WIKI_DIR).as_posix() for p in pages}
    for page, _ in wikilink_refs(content):
        if page and f"{page}.md" not in _META_EXCLUDE:
            yield Path(page).name, by_name.get(page, f"{page}.md")


def known_names(pages: list[Path]) -> set[str]:
    """Control pages can be link targets without becoming content nodes."""
    return {p.stem.casefold() for p in pages} | {
        Path(name).stem for name in _META_EXCLUDE if (WIKI_DIR / name).is_file()
    }


def all_wiki_pages(extra_exclude: set[str] | None = None) -> list[Path]:
    """Return all .md files in wiki/, excluding metadata files.

    Args:
        extra_exclude: Additional filenames to skip (e.g. {"health-report.md"}).
    """
    exclude = _META_EXCLUDE | (extra_exclude or set())
    return [p for p in WIKI_DIR.rglob("*.md")
            if p.name not in exclude and p.is_file() and p.resolve().is_relative_to(WIKI_DIR.resolve())]


def append_log(entry: str):
    """Append a log entry, preserving previous records."""
    require_editable(LOG_FILE)
    entry_text = entry.strip()

    if not LOG_FILE.exists():
        LOG_FILE.write_text(
            "# Wiki Log\n\n"
            "> Records important additions, revisions, and clarifications in the "
            "project knowledge layer. Maintained in append-only mode for agent and "
            "human traceability.\n\n"
            f"{entry_text}\n",
            encoding="utf-8",
        )
        return

    existing = read_file(LOG_FILE).rstrip()
    if not existing:
        existing = (
            "# Wiki Log\n\n"
            "> Records important additions, revisions, and clarifications in the "
            "project knowledge layer. Maintained in append-only mode for agent and "
            "human traceability."
        )
    LOG_FILE.write_text(existing + "\n\n" + entry_text + "\n", encoding="utf-8")
