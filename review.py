#!/usr/bin/env python3
"""Groundhog AI Review — multi-angle AI code review with inline PR comments."""

import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
try:
    import yaml
except ImportError:
    yaml = None  # type: ignore
from typing import Dict, List, Optional, Set, Union

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LITELLM_URL = os.environ["LITELLM_URL"].rstrip("/")
LITELLM_TOKEN = os.environ["LITELLM_TOKEN"]
GITEA_TOKEN = os.environ["GITEA_TOKEN"]
REPO = os.environ["REPO"]
PR_NUMBER = os.environ["PR_NUMBER"]
SERVER_URL = os.environ["SERVER_URL"].rstrip("/")
API_BASE = f"{SERVER_URL}/api/v1"

# Mutable config defaults (can be overridden by .groundhog.yaml)
MODEL = os.environ.get("MODEL", "primary")
LITE_MODE = os.environ.get("LITE_MODE", "false").lower() == "true"
REVIEWS = [r.strip() for r in os.environ.get("REVIEWS", "code,security,usability").split(",") if r.strip()]
MAX_DIFF_BYTES = int(os.environ.get("MAX_DIFF_BYTES", "60000"))
BASE_REF = os.environ.get("BASE_REF")
HEAD_SHA = os.environ.get("HEAD_SHA")
COMMENT_BODY = os.environ.get("COMMENT_BODY")
COMMENT_ID = os.environ.get("COMMENT_ID")  # ID of the comment that triggered this run

IGNORE_PATTERNS: List[str] = []
REVIEW_MODELS: Dict[str, str] = {}  # per-review-type model overrides
DRAFT_REVIEWS: List[str] = []  # review types to run on draft PRs; empty = skip drafts

DEFAULT_IGNORE_PATTERNS: List[str] = [
    "*.pb.go", "*.generated.go",
    "vendor/**", "**/vendor/**",
    "*.min.js", "*.min.css",
    "go.sum", "package-lock.json", "yarn.lock",
    "poetry.lock", "Pipfile.lock", "*.lock",
]

DEP_FILE_ECOSYSTEMS = {
    "go.mod": "Go",
    "package.json": "npm",
    "requirements.txt": "PyPI",
    "Cargo.toml": "crates.io",
    "pyproject.toml": "PyPI",
    "Gemfile": "RubyGems",
    "composer.json": "Packagist",
}


def is_ignored(path: str) -> bool:
    """Return True if path matches any default or project-level ignore pattern."""
    all_patterns = DEFAULT_IGNORE_PATTERNS + IGNORE_PATTERNS
    basename = os.path.basename(path)
    return any(
        fnmatch.fnmatch(path, p) or fnmatch.fnmatch(basename, p)
        for p in all_patterns
    )


# ---------------------------------------------------------------------------
# Review type definitions
# ---------------------------------------------------------------------------

REVIEW_CONFIGS = {
    "code": {
        "label": "Code Review",
        "emoji": "🔍",
        "system_prompt": (
            "You are a senior software engineer performing a thorough code review. "
            "Focus on: bugs and logic errors, performance issues, code clarity and maintainability, "
            "missing or incorrect error handling, test coverage gaps, and adherence to best practices.\n\n"
            "You will receive a git diff. Return ONLY valid JSON — no markdown fences, no explanation outside the JSON. "
            "Use this exact structure:\n"
            '{"summary": "<overall review in markdown>", '
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "severity": "<level>", "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
            "- Classify each comment with a severity level: \"critical\" (blocks merge, correctness/security issue), \"important\" (should fix before merge), \"minor\" (nice to have, non-blocking), \"nitpick\" (style or trivial).\n"
            "- Keep each comment concise and actionable — suggest a concrete fix where possible.\n"
            "- Omit files with no issues; omit nit-level style comments.\n"
            "- Maximum 15 inline comments total.\n"
            "- If no issues found, set comments to an empty array and say so in the summary."
        ),
    },
    "security": {
        "label": "Security Review",
        "emoji": "🔐",
        "system_prompt": (
            "You are a security engineer performing a security-focused code review. "
            "Focus on: injection vulnerabilities (SQL, command, XSS, template), "
            "authentication and authorization flaws, sensitive data exposure, "
            "insecure cryptography, path traversal, SSRF, hardcoded secrets, "
            "missing input validation, and other OWASP Top 10 issues.\n\n"
            "You will receive a git diff. Return ONLY valid JSON — no markdown fences, no explanation outside the JSON. "
            "Use this exact structure:\n"
            '{"summary": "<overall security assessment in markdown>", '
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "severity": "<level>", "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only flag genuine security concerns — avoid false positives and theoretical issues.\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
            "- Classify each comment with a severity level: \"critical\" (blocks merge, correctness/security issue), \"important\" (should fix before merge), \"minor\" (nice to have, non-blocking), \"nitpick\" (style or trivial).\n"
            "- Maximum 15 inline comments total.\n"
            "- If no security issues found, state that clearly in the summary and set comments to an empty array."
        ),
    },
    "usability": {
        "label": "Usability Review",
        "emoji": "🧑‍💻",
        "system_prompt": (
            "You are a developer experience engineer reviewing code for usability and ergonomics. "
            "Focus on: API design consistency, error message quality and observability, "
            "naming clarity, documentation gaps, configuration complexity, "
            "potential breaking changes for existing users, and overall developer experience.\n\n"
            "You will receive a git diff. Return ONLY valid JSON — no markdown fences, no explanation outside the JSON. "
            "Use this exact structure:\n"
            '{"summary": "<overall usability assessment in markdown>", '
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "severity": "<level>", "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
            "- Classify each comment with a severity level: \"critical\" (blocks merge, correctness/security issue), \"important\" (should fix before merge), \"minor\" (nice to have, non-blocking), \"nitpick\" (style or trivial).\n"
            "- Keep comments constructive and specific.\n"
            "- Maximum 15 inline comments total.\n"
            "- If no usability concerns found, say so in the summary and set comments to an empty array."
        ),
    },
    "improve": {
        "label": "Improvement Review",
        "emoji": "💡",
        "system_prompt": (
            "You are a senior software engineer focusing on code quality and refactoring. "
            "Focus on: code readability, reducing complexity, DRY principle, "
            "better variable naming, and modern language features.\n\n"
            "You will receive a git diff. Return ONLY valid JSON — no markdown fences, no explanation outside the JSON. "
            "Use this exact structure:\n"
            '{"summary": "<overall improvement suggestions in markdown>", '
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "severity": "<level>", "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only suggest clear improvements that don't change behavior.\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- **Actionable Fixes**: Use Forgejo's suggestion syntax for any refactoring suggestions.\n"
            "- Classify each comment with a severity level: \"critical\" (blocks merge, correctness/security issue), \"important\" (should fix before merge), \"minor\" (nice to have, non-blocking), \"nitpick\" (style or trivial).\n"
            "- Maximum 15 inline comments total."
        ),
    },
}

def load_project_config() -> None:
    """Load project-specific configuration from .groundhog.yaml or .groundhog.json."""
    global MODEL, REVIEWS, MAX_DIFF_BYTES, REVIEW_CONFIGS, LITE_MODE, IGNORE_PATTERNS, REVIEW_MODELS, DRAFT_REVIEWS
    
    cfg = None
    if os.path.exists(".groundhog.json"):
        print("Loading configuration from .groundhog.json...")
        try:
            with open(".groundhog.json", "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as exc:
            print(f"  Warning: Failed to load .groundhog.json: {exc}", file=sys.stderr)
    elif os.path.exists(".groundhog.yaml"):
        if yaml is None:
            print("  Warning: .groundhog.yaml found but PyYAML is not installed. Skipping.", file=sys.stderr)
        else:
            print("Loading configuration from .groundhog.yaml...")
            try:
                with open(".groundhog.yaml", "r", encoding="utf-8") as f:
                    cfg = yaml.safe_load(f)
            except Exception as exc:
                print(f"  Warning: Failed to load .groundhog.yaml: {exc}", file=sys.stderr)

    if not cfg or not isinstance(cfg, dict):
        return

    MODEL = cfg.get("model", MODEL)
    MAX_DIFF_BYTES = cfg.get("max_diff_bytes", MAX_DIFF_BYTES)
    LITE_MODE = cfg.get("lite_mode", LITE_MODE)

    if "reviews" in cfg:

        raw_reviews = cfg["reviews"]
        if isinstance(raw_reviews, str):
            REVIEWS = [r.strip() for r in raw_reviews.split(",") if r.strip()]
        elif isinstance(raw_reviews, list):
            REVIEWS = [str(r).strip() for r in raw_reviews if str(r).strip()]

    # Merge extra instructions into all system prompts
    extra = cfg.get("extra_instructions")
    if extra:
        print(f"  Applying extra instructions to all review prompts")
        for rtype in REVIEW_CONFIGS:
            REVIEW_CONFIGS[rtype]["system_prompt"] += f"\n\nExtra instructions for this project:\n{extra}"

    # Per-review-type model overrides
    if "review_models" in cfg and isinstance(cfg["review_models"], dict):
        REVIEW_MODELS.update({k: str(v) for k, v in cfg["review_models"].items()})
        print(f"  Loaded per-review-type model overrides: {list(REVIEW_MODELS.keys())}")

    # Add or override review configurations
    if "custom_reviews" in cfg and isinstance(cfg["custom_reviews"], dict):
        print(f"  Loading {len(cfg['custom_reviews'])} custom review types")
        REVIEW_CONFIGS.update(cfg["custom_reviews"])
        for rtype, rcfg in cfg["custom_reviews"].items():
            if isinstance(rcfg, dict) and "model" in rcfg:
                REVIEW_MODELS[rtype] = rcfg["model"]

    if "ignore_patterns" in cfg:
        raw = cfg["ignore_patterns"]
        if isinstance(raw, list):
            IGNORE_PATTERNS.extend(str(p) for p in raw)

    if "draft_reviews" in cfg:
        raw = cfg["draft_reviews"]
        if isinstance(raw, list):
            DRAFT_REVIEWS.extend(str(r) for r in raw)
        elif isinstance(raw, str):
            DRAFT_REVIEWS.extend(r.strip() for r in raw.split(",") if r.strip())


# ---------------------------------------------------------------------------
# Command parsing
# ---------------------------------------------------------------------------

def parse_command(body: str) -> Optional[Dict[str, str]]:
    """Parse a slash command or @groundhog mention from a comment body.

    Returns {cmd, args} or None.
    Slash commands (/review, /ask, /test, etc.) take precedence over @-mentions.
    An @groundhog mention with no slash command maps to cmd="reply".
    """
    if not body:
        return None

    # Slash command at the start of a line takes priority
    m = re.search(r"^\s*/(\w+)\s*(.*)", body, re.MULTILINE)
    if m:
        return {"cmd": m.group(1).lower(), "args": m.group(2).strip()}

    # @groundhog mention — treat as a conversational reply
    m = re.search(r"@groundhog\s+(.*)", body, re.IGNORECASE | re.DOTALL)
    if m:
        return {"cmd": "reply", "args": m.group(1).strip()}

    return None


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------

def get_pr_info(repo: str, pr_number: str) -> Optional[dict]:
    """Fetch PR details from Forgejo API."""
    return forgejo_request("GET", f"repos/{repo}/pulls/{pr_number}")


def get_diff(base: str, head: str) -> str:
    # Ensure we have the refs fetched
    subprocess.run(["git", "fetch", "origin", base, head], capture_output=True)

    result = subprocess.run(
        ["git", "diff", f"origin/{base}...{head}"],
        capture_output=True, text=True, check=True,
    )
    return result.stdout


def get_diff_incremental(base_sha: str, head_sha: str) -> str:
    """Diff two SHAs directly — used for incremental reviews after a previous run."""
    result = subprocess.run(
        ["git", "diff", f"{base_sha}..{head_sha}"],
        capture_output=True, text=True, check=True,
    )
    return result.stdout


def get_last_reviewed_sha() -> Optional[str]:
    """Extract the last-reviewed HEAD SHA from the walkthrough comment, if any."""
    comments = list_pr_comments()
    for comment in comments:
        body = comment.get("body", "")
        if "<!-- groundhog:walkthrough -->" in body:
            m = re.search(r"<!-- groundhog:head-sha:([0-9a-f]+) -->", body)
            if m:
                return m.group(1)
    return None


def parse_diff(diff_text: str) -> Dict[str, Set[int]]:
    """Return {filename: set_of_new_file_line_numbers} for lines present in the diff.

    Only lines that exist in the new version of the file (added + context lines)
    are tracked — those are the only valid targets for Forgejo inline comments.
    """
    files: Dict[str, Set[int]] = {}
    current_file: Optional[str] = None
    current_new_line = 0

    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            # New file section — clear current file so header lines (index,
            # --- a/..., new file mode) aren't miscounted as context lines.
            current_file = None
            current_new_line = 0
        elif raw.startswith("+++ b/"):
            current_file = raw[6:]
            files[current_file] = set()
            current_new_line = 0
        elif raw.startswith("@@") and current_file is not None:
            m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            if m:
                current_new_line = int(m.group(1))
        elif current_file is not None:
            if raw.startswith("+") and not raw.startswith("+++"):
                files[current_file].add(current_new_line)
                current_new_line += 1
            elif raw.startswith("-") and not raw.startswith("---"):
                pass  # removed line: no new-file entry, don't advance counter
            elif not raw.startswith("\\"):
                # context line (or other non-special line inside a hunk)
                files[current_file].add(current_new_line)
                current_new_line += 1

    return files


def extract_symbols_from_diff(diff_text: str) -> List[str]:
    """Extract identifiers referenced in the diff for codebase-aware context lookups."""
    symbols: Set[str] = set()
    for line in diff_text.splitlines():
        if not (line.startswith("+") or line.startswith("-")):
            continue
        line = line[1:]
        # Go/Python/JS: func/type/class/const/var/def declarations
        for m in re.finditer(r'\b(?:func|type|const|var|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)', line):
            symbols.add(m.group(1))
        # Exported/PascalCase identifiers (Go exported names, Python classes)
        for m in re.finditer(r'\b([A-Z][A-Za-z0-9]{2,})\b', line):
            symbols.add(m.group(1))
    noise = {"String", "Error", "True", "False", "None", "Type", "Bool", "Int", "Map", "New"}
    return [s for s in symbols if s not in noise]


def grep_symbol_context(symbol: str, max_results: int = 3) -> List[str]:
    """Return up to max_results file:line snippets where a symbol is defined."""
    try:
        result = subprocess.run(
            ["git", "grep", "-n", "--", symbol],
            capture_output=True, text=True, timeout=5,
        )
        lines = [l for l in result.stdout.splitlines() if ":" in l]
        defs = [l for l in lines if re.search(r'\b(?:func|def|class|type|const)\b', l)]
        return (defs or lines)[:max_results]
    except Exception:
        return []


def gather_context(files: List[str], max_bytes: int, diff_text: str = "") -> str:
    """Read full content of modified files and relevant symbol definitions from codebase."""
    context_blocks = []
    included_files: Set[str] = set()
    budget = max_bytes

    for path in files:
        content = get_file_content(path)
        if content:
            encoded = content.encode()
            if len(encoded) < budget:
                context_blocks.append(f"File: {path}\n---\n{content}\n---")
                budget -= len(encoded)
                included_files.add(path)

    # Enrich context with codebase symbol lookups
    if diff_text and budget > 2000:
        symbols = extract_symbols_from_diff(diff_text)
        seen_snippets: Set[str] = set()
        extra_lines = []
        for symbol in symbols[:30]:
            for snippet in grep_symbol_context(symbol):
                file_part = snippet.split(":")[0]
                if file_part in included_files:
                    continue
                if snippet not in seen_snippets:
                    seen_snippets.add(snippet)
                    extra_lines.append(snippet)
        if extra_lines:
            block = "Related definitions from codebase:\n" + "\n".join(extra_lines[:60])
            if len(block.encode()) < budget:
                context_blocks.append(block)

    return "\n\n".join(context_blocks)


def chunk_diff(diff_text: str, max_bytes: int) -> List[str]:
    """Split a large diff into multiple chunks, prioritizing logical changes."""
    # Split by 'diff --git ' but keep the delimiter
    file_diffs = re.split(r"^(?=(?:diff --git ))", diff_text, flags=re.MULTILINE)
    file_diffs = [d for d in file_diffs if d.strip()]
    # Filter out ignored files
    filtered = []
    for d in file_diffs:
        m = re.search(r"^\+\+\+ b/(.*)", d, re.MULTILINE)
        if m and is_ignored(m.group(1)):
            print(f"  Skipping ignored file in diff: {m.group(1)}")
            continue
        filtered.append(d)
    file_diffs = filtered

    def get_priority(d: str) -> int:
        # Lower is higher priority
        m = re.search(r"^\+\+\+ b/(.*)", d, re.MULTILINE)
        if not m: return 100
        path = m.group(1).lower()
        if any(path.endswith(ext) for ext in [".py", ".go", ".js", ".ts", ".c", ".cpp", ".java", ".rs", ".php", ".rb"]): return 0
        if "test" in path: return 50
        if any(path.endswith(ext) for ext in [".md", ".txt", ".json", ".yaml", ".yml", ".png", ".jpg", ".svg"]): return 80
        return 20

    file_diffs.sort(key=get_priority)

    chunks = []
    current_chunk = ""
    for d in file_diffs:
        # Truncate single file if it exceeds limit on its own
        if len(d.encode()) > max_bytes:
            print(f"  Warning: Single file diff is too large ({len(d.encode())} bytes), truncating.")
            d = d.encode()[:max_bytes].decode(errors="replace")

        if len((current_chunk + d).encode()) <= max_bytes:
            current_chunk += d
        else:
            if current_chunk:
                chunks.append(current_chunk)
            current_chunk = d

    if current_chunk:
        chunks.append(current_chunk)
    
    return chunks

def get_file_content(path: str) -> Optional[str]:
    """Read the full content of a file from the current workspace."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as exc:
        print(f"  Failed to read {path}: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# LLM calls
# ---------------------------------------------------------------------------

def call_llm(system_prompt: str, user_content: str, max_tokens: int = 2500, model: Optional[str] = None) -> Optional[str]:
    # Use simpler prompts if LITE_MODE is active
    if LITE_MODE:
        system_prompt += "\nKeep suggestions extremely brief. Focus only on critical bugs."

    payload = json.dumps({
        "model": model or MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }).encode()

    req = urllib.request.Request(
        f"{LITELLM_URL}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {LITELLM_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    max_retries = 3
    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read())
                return data["choices"][0]["message"]["content"]
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            # Retry on 503 or generic connection errors (often model loading)
            is_retryable = isinstance(exc, urllib.error.URLError) or (isinstance(exc, urllib.error.HTTPError) and exc.code in [502, 503, 504, 429])
            if is_retryable and attempt < max_retries - 1:
                wait = (attempt + 1) * 5
                print(f"  LLM call failed ({exc}), retrying in {wait}s... ({attempt + 1}/{max_retries})")
                time.sleep(wait)
                continue
            
            if isinstance(exc, urllib.error.HTTPError):
                print(f"  LLM API error {exc.code}: {exc.read().decode()}", file=sys.stderr)
            else:
                print(f"  LLM call failed: {exc}", file=sys.stderr)
            break
        except Exception as exc:
            print(f"  LLM call failed: {exc}", file=sys.stderr)
            break
    return None


def _normalize_llm_strings(obj: object) -> object:
    """Recursively replace literal \\n sequences with real newlines in parsed LLM output.

    Some models double-escape newlines in JSON (\\n instead of \n), producing
    strings with the two-character sequence backslash+n rather than a newline.
    """
    if isinstance(obj, str):
        return obj.replace("\\n", "\n")
    if isinstance(obj, dict):
        return {k: _normalize_llm_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_llm_strings(item) for item in obj]
    return obj


def parse_llm_json(content: Optional[str]) -> Optional[dict]:
    if content is None:
        return None
    # Strip markdown code fences in case the model ignores instructions
    text = re.sub(r"^```(?:json)?\s*\n?", "", content.strip(), flags=re.MULTILINE)
    text = re.sub(r"\n?```$", "", text.strip(), flags=re.MULTILINE)
    try:
        parsed = json.loads(text.strip())
        return _normalize_llm_strings(parsed)
    except json.JSONDecodeError as exc:
        print(f"  JSON parse failed: {exc}\n  Content: {content[:500]}", file=sys.stderr)
    return None

# ---------------------------------------------------------------------------
# Forgejo API
# ---------------------------------------------------------------------------

def forgejo_request(method: str, path: str, data: Optional[dict] = None) -> Union[dict, list, None]:
    url = f"{API_BASE}/{path}"
    payload = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"token {GITEA_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        print(f"  Forgejo {method} {path} → {exc.code}: {body}", file=sys.stderr)
    except Exception as exc:
        print(f"  Forgejo request failed: {exc}", file=sys.stderr)
    return None


SEVERITY_BADGES = {
    "critical":  "🚨 **Critical**\n\n",
    "important": "⚠️ **Important**\n\n",
    "minor":     "💡 **Minor**\n\n",
    "nitpick":   "🔧 **Nitpick**\n\n",
}


def post_pr_review(review_type: str, summary: str, raw_comments: list, valid_lines: Dict[str, Set[int]]) -> Optional[tuple]:
    """Post an inline PR review. Returns (inline_comments, severity_counts) or None on failure."""
    config = REVIEW_CONFIGS[review_type]
    header = f"## {config['emoji']} {config['label']}\n\n{summary}"

    severity_counts: Dict[str, int] = {"critical": 0, "important": 0, "minor": 0, "nitpick": 0}
    inline = []
    skipped = 0
    for c in raw_comments:
        path = c.get("path", "")
        line = c.get("line")
        start_line = c.get("start_line")
        body = c.get("body", "").strip()
        severity = c.get("severity", "").lower() if c.get("severity") else None
        if not body:
            continue
        if path in valid_lines and isinstance(line, int) and line in valid_lines[path]:
            # Prefix body with severity badge if severity is present
            if severity and severity in SEVERITY_BADGES:
                body = SEVERITY_BADGES[severity] + body
                severity_counts[severity] += 1
            comment_payload = {"path": path, "new_position": line, "body": body}
            if isinstance(start_line, int) and start_line > 0 and start_line < line:
                comment_payload["start_line"] = start_line
                comment_payload["start_side"] = "new"
            inline.append(comment_payload)
        else:
            skipped += 1
            print(f"  Dropped comment: {path}:{line} not in diff")

    if skipped:
        print(f"  Dropped {skipped} comment(s) with invalid file/line references")

    result = forgejo_request(
        "POST",
        f"repos/{REPO}/pulls/{PR_NUMBER}/reviews",
        {
            "body": header,
            "event": "COMMENT",
            "commit_id": HEAD_SHA,
            "comments": inline,
        },
    )
    return (inline, severity_counts) if result is not None else None


def list_pr_comments() -> list:
    """Fetch all PR issue comments, handling pagination."""
    all_comments: list = []
    page = 1
    while True:
        batch = forgejo_request("GET", f"repos/{REPO}/issues/{PR_NUMBER}/comments?limit=50&page={page}")
        if not batch:
            break
        all_comments.extend(batch)
        if len(batch) < 50:
            break
        page += 1
    return all_comments


def upsert_pr_comment(marker: str, body: str) -> bool:
    """Update the existing PR comment that starts with marker, or create a new one."""
    for comment in list_pr_comments():
        if comment.get("body", "").startswith(marker):
            comment_id = comment["id"]
            result = forgejo_request("PATCH", f"repos/{REPO}/issues/comments/{comment_id}", {"body": body})
            if result:
                print(f"  Updated existing overview comment (id={comment_id})")
                return True
            return False

    result = forgejo_request("POST", f"repos/{REPO}/issues/{PR_NUMBER}/comments", {"body": body})
    if result:
        print(f"  Created overview comment")
        return True
    return False


def post_commit_status(state: str, description: str) -> None:
    """Post a commit status to Forgejo (shows in PR checks panel)."""
    if not HEAD_SHA:
        return
    forgejo_request(
        "POST",
        f"repos/{REPO}/statuses/{HEAD_SHA}",
        {
            "state": state,
            "context": "groundhog/review",
            "description": description[:140],  # Forgejo limit
            "target_url": f"{SERVER_URL}/{REPO}/pulls/{PR_NUMBER}",
        },
    )


def ensure_label(name: str, color: str) -> Optional[int]:
    """Get or create a label, returning its ID."""
    labels = forgejo_request("GET", f"repos/{REPO}/labels") or []
    for lbl in labels:
        if lbl.get("name") == name:
            return lbl["id"]
    result = forgejo_request("POST", f"repos/{REPO}/labels", {"name": name, "color": color})
    return result["id"] if result else None


def apply_pr_labels(diff_text: str, changed_files: List[str]) -> None:
    """Auto-label the PR based on diff content and file types."""
    label_ids = []

    # --- Size label ---
    added_lines = sum(1 for line in diff_text.splitlines() if line.startswith("+") and not line.startswith("+++"))
    size_thresholds = [("size/XS", "#ededed", 10), ("size/S", "#d4e8fb", 50),
                       ("size/M", "#fef2c0", 200), ("size/L", "#fbd89d", 500), ("size/XL", "#f9a57e", None)]
    size_name = "size/XL"
    size_color = "#f9a57e"
    for name, color, threshold in size_thresholds:
        if threshold is None or added_lines < threshold:
            size_name, size_color = name, color
            break

    # Remove stale size labels first
    existing = forgejo_request("GET", f"repos/{REPO}/issues/{PR_NUMBER}/labels") or []
    stale_ids = [lbl["id"] for lbl in existing if lbl.get("name", "").startswith("size/")]
    for lid in stale_ids:
        forgejo_request("DELETE", f"repos/{REPO}/issues/{PR_NUMBER}/labels/{lid}")

    size_id = ensure_label(size_name, size_color)
    if size_id:
        label_ids.append(size_id)

    # --- Content labels ---
    total = len(changed_files) or 1
    doc_files = [f for f in changed_files if f.endswith((".md", ".rst", ".txt")) or "/docs/" in f]
    test_files = [f for f in changed_files if "test" in os.path.basename(f).lower()]
    dep_files = [f for f in changed_files if os.path.basename(f) in
                 ("go.mod", "package.json", "requirements.txt", "Cargo.toml",
                  "pyproject.toml", "Gemfile", "composer.json")]

    if dep_files:
        lid = ensure_label("dependencies", "#e4e669")
        if lid: label_ids.append(lid)
    if len(doc_files) / total > 0.5:
        lid = ensure_label("documentation", "#0075ca")
        if lid: label_ids.append(lid)
    if len(test_files) / total > 0.5:
        lid = ensure_label("tests", "#bfd4f2")
        if lid: label_ids.append(lid)

    if label_ids:
        forgejo_request("POST", f"repos/{REPO}/issues/{PR_NUMBER}/labels", {"labels": label_ids})
        print(f"  Applied labels: {size_name}" + (" + content labels" if len(label_ids) > 1 else ""))


def format_overview_comment(review_type: str, summary: str, inline: list, severity_counts: Optional[Dict[str, int]] = None) -> str:
    config = REVIEW_CONFIGS[review_type]
    marker = f"<!-- groundhog:review:{review_type} -->"
    sha_short = HEAD_SHA[:8]

    lines = [
        marker,
        f"## {config['emoji']} {config['label']}",
        f"",
        f"> Reviewed commit `{sha_short}`",
        f"",
    ]

    # Severity breakdown table (Issue #26)
    if severity_counts is not None and any(v > 0 for v in severity_counts.values()):
        severity_rows = [
            ("🚨 Critical",  severity_counts.get("critical", 0)),
            ("⚠️ Important", severity_counts.get("important", 0)),
            ("💡 Minor",     severity_counts.get("minor", 0)),
            ("🔧 Nitpick",   severity_counts.get("nitpick", 0)),
        ]
        lines += [
            "| Severity | Count |",
            "|----------|-------|",
        ]
        for label, count in severity_rows:
            if count > 0:
                lines.append(f"| {label} | {count} |")
        lines.append("")

        # Verdict line
        critical = severity_counts.get("critical", 0)
        important = severity_counts.get("important", 0)
        if critical > 0:
            lines.append(f"> ⚠️ **{critical} critical issue(s) require attention before merging.**")
        elif important > 0:
            lines.append(f"> 💡 **{important} important issue(s) found.**")
        else:
            lines.append("> ✅ **No blocking issues found.**")
        lines.append("")

    lines.append(summary)

    if inline:
        count = len(inline)
        noun = "inline comment" if count == 1 else "inline comments"
        lines += [
            "",
            f"<details>",
            f"<summary>💬 {count} {noun}</summary>",
            "",
        ]
        for c in inline:
            pos = c['new_position']
            if 'start_line' in c:
                pos = f"{c['start_line']}-{pos}"
            lines += [
                "---",
                "",
                f"**`{c['path']}:{pos}`**",
                "",
                c["body"],
                "",
            ]
        lines.append("</details>")
    else:
        lines += ["", "*No inline comments for this review.*"]

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Dependency vulnerability check (OSV API)
# ---------------------------------------------------------------------------

def query_osv(package_name: str, ecosystem: str) -> List[dict]:
    """Query the free OSV API for known vulnerabilities in a package."""
    payload = json.dumps({"package": {"name": package_name, "ecosystem": ecosystem}}).encode()
    req = urllib.request.Request(
        "https://api.osv.dev/v1/query",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            return data.get("vulns", [])
    except Exception as exc:
        print(f"  OSV query failed for {package_name}: {exc}", file=sys.stderr)
        return []


def extract_added_packages(diff_text: str, dep_file: str, ecosystem: str) -> List[str]:
    """Extract newly added package names from a dependency file diff hunk."""
    packages: List[str] = []
    in_file = False
    for line in diff_text.splitlines():
        if line.startswith("+++ b/") and (line.endswith(dep_file) or f"/{dep_file}" in line):
            in_file = True
            continue
        if line.startswith("diff --git") and in_file:
            break
        if not in_file or not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:].strip()
        pkg: Optional[str] = None
        if ecosystem == "Go":
            m = re.match(r'^\s*(\S+)\s+v[\d.]+', added)
            if m and not added.startswith("//") and "require " not in added:
                pkg = m.group(1)
            else:
                m = re.match(r'^require\s+(\S+)\s+v', added)
                if m:
                    pkg = m.group(1)
        elif ecosystem == "npm":
            m = re.match(r'^\s*"([^@"][^"]+)":\s*"', added)
            if m:
                pkg = m.group(1)
        elif ecosystem in ("PyPI", "crates.io", "RubyGems"):
            m = re.match(r'^([A-Za-z0-9_.\-]+)[>=<!~ ]', added)
            if m:
                pkg = m.group(1)
        if pkg and pkg not in packages:
            packages.append(pkg)
    return packages[:20]  # cap to avoid hammering OSV


def check_dependency_vulnerabilities(diff: str, changed_files: List[str]) -> None:
    """Check newly added dependencies against the OSV vulnerability database."""
    dep_files = {
        f: DEP_FILE_ECOSYSTEMS[os.path.basename(f)]
        for f in changed_files
        if os.path.basename(f) in DEP_FILE_ECOSYSTEMS
    }
    if not dep_files:
        return

    print(f"\nChecking dependency files for vulnerabilities: {', '.join(dep_files)}")
    findings: List[str] = []

    for dep_file, ecosystem in dep_files.items():
        packages = extract_added_packages(diff, os.path.basename(dep_file), ecosystem)
        if not packages:
            continue
        print(f"  Checking {len(packages)} added package(s) from {os.path.basename(dep_file)}...")
        for pkg in packages:
            vulns = query_osv(pkg, ecosystem)
            if vulns:
                ids = ", ".join(v.get("id", "?") for v in vulns[:3])
                findings.append(f"| `{pkg}` | {ecosystem} | ⚠️ {ids} |")
            time.sleep(0.1)  # be polite to the free API

    marker = "<!-- groundhog:deps -->"
    sha_short = HEAD_SHA[:8] if HEAD_SHA else "unknown"
    if findings:
        body_lines = [
            marker,
            "## 🔒 Dependency Vulnerability Report",
            "",
            f"> Checked against the [OSV database](https://osv.dev) · commit `{sha_short}`",
            "",
            "| Package | Ecosystem | Known CVEs |",
            "|---------|-----------|------------|",
        ] + findings + [
            "",
            "> ⚠️ Review the linked advisories before merging. Run `govulncheck`, `npm audit`, or `pip-audit` for full analysis.",
        ]
        print(f"  ⚠️  Found {len(findings)} package(s) with known vulnerabilities!")
    else:
        body_lines = [
            marker,
            "## 🔒 Dependency Vulnerability Report",
            "",
            f"> Checked against the [OSV database](https://osv.dev) · commit `{sha_short}`",
            "",
            "✅ No known vulnerabilities found in the added dependencies checked.",
        ]
        print("  ✅ No vulnerabilities found in checked packages.")

    upsert_pr_comment(marker, "\n".join(body_lines))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_reviews(review_types: List[str], diff: str, valid_lines: Dict[str, Set[int]]) -> None:
    chunks = chunk_diff(diff, MAX_DIFF_BYTES)
    if len(chunks) > 1:
        print(f"  Diff is large ({len(diff.encode())} bytes) — split into {len(chunks)} chunks for review.")

    for review_type in review_types:
        if review_type not in REVIEW_CONFIGS:
            print(f"\nUnknown review type '{review_type}' — skipping.")
            continue

        config = REVIEW_CONFIGS[review_type]
        review_model = REVIEW_MODELS.get(review_type) or MODEL
        if review_model != MODEL:
            print(f"\nRunning {config['emoji']} {config['label']} (model: {review_model})...")
        else:
            print(f"\nRunning {config['emoji']} {config['label']}...")

        all_raw_comments = []
        all_summaries = []

        for i, chunk_diff_text in enumerate(chunks):
            if len(chunks) > 1:
                print(f"  Reviewing chunk {i+1}/{len(chunks)}...")
            
            # Identify which files are in this chunk for context gathering
            chunk_files = []
            for line in chunk_diff_text.splitlines():
                if line.startswith("+++ b/"):
                    chunk_files.append(line[6:])
            
            context_str = gather_context(chunk_files, MAX_DIFF_BYTES, diff_text=chunk_diff_text)

            user_message = f"Review this PR diff chunk. I have also provided the full content of the modified files for context.\n\n"
            if context_str:
                user_message += f"FULL FILE CONTEXT:\n\n{context_str}\n\n"
            user_message += f"PR DIFF CHUNK:\n\n```diff\n{chunk_diff_text}\n```"

            content = call_llm(config["system_prompt"], user_message, model=review_model)
            parsed = parse_llm_json(content)

            if parsed:
                summary = parsed.get("summary", "").strip()
                if summary:
                    all_summaries.append(summary)
                all_raw_comments.extend(parsed.get("comments", []))

        if not all_summaries and not all_raw_comments:
            print("  No valid response received from any chunk — skipping.")
            continue

        # Combine results
        combined_summary = "\n\n---\n\n".join(all_summaries) if all_summaries else "*(No summary provided.)*"
        
        print(f"  Received {len(all_raw_comments)} total inline comment(s) from LLM")

        review_result = post_pr_review(review_type, combined_summary, all_raw_comments, valid_lines)
        if review_result is None:
            print(f"  Failed to post inline review", file=sys.stderr)
            continue
        inline, severity_counts = review_result
        print(f"  Posted inline review with {len(inline)} comment(s)")

        marker = f"<!-- groundhog:review:{review_type} -->"
        overview = format_overview_comment(review_type, combined_summary, inline, severity_counts)
        upsert_pr_comment(marker, overview)


def run_walkthrough(diff: str, changed_files: List[str], is_draft: bool = False) -> None:
    """Post/update a high-level PR walkthrough comment with summary, file table, and focus areas."""
    marker = "<!-- groundhog:walkthrough -->"
    sha_short = HEAD_SHA[:8] if HEAD_SHA else "unknown"

    prompt = (
        "You are a technical writer summarizing a pull request for a code reviewer. "
        "Return ONLY valid JSON — no markdown fences, no text outside JSON. "
        'Use this structure: {"summary": "<one paragraph plain-language summary>", '
        '"files": [{"path": "<file>", "description": "<one line what changed>"}], '
        '"risks": ["<risk 1>", "<risk 2>"]}\n\n'
        "Rules:\n"
        "- summary: one paragraph, plain language — what this PR does and why\n"
        "- files: every changed file with a one-line description of the change\n"
        "- risks: up to 5 areas a reviewer should focus on (potential bugs, breaking changes, security concerns)\n"
        "- Keep everything concise."
    )
    user_message = f"PR DIFF:\n\n```diff\n{diff[:MAX_DIFF_BYTES]}\n```"

    print("\nGenerating PR walkthrough...")
    content = call_llm(prompt, user_message, max_tokens=1500)
    parsed = parse_llm_json(content)
    if not parsed:
        print("  Failed to generate walkthrough.", file=sys.stderr)
        return

    summary = parsed.get("summary", "").strip()
    files = parsed.get("files", [])
    risks = parsed.get("risks", [])

    draft_banner = "\n> 🚧 **Draft PR** — preliminary walkthrough. Full review runs when marked ready.\n" if is_draft else ""

    sha_tag = f"<!-- groundhog:head-sha:{HEAD_SHA} -->" if HEAD_SHA else ""
    lines = [
        marker,
        sha_tag,
        "## 🦔 PR Walkthrough",
        "",
        f"> Reviewed commit `{sha_short}`",
        draft_banner,
        summary,
        "",
    ]

    if files:
        lines += ["### Changed Files", "", "| File | Summary |", "|------|---------|"]
        for f in files:
            lines.append(f"| `{f.get('path', '')}` | {f.get('description', '')} |")
        lines.append("")

    if risks:
        lines += ["### Review Focus Areas", ""]
        for r in risks:
            lines.append(f"- {r}")
        lines.append("")

    upsert_pr_comment(marker, "\n".join(lines))
    print("  Posted/updated PR walkthrough comment.")


def run_describe(diff: str, force: bool = False) -> None:
    # 1. Fetch current PR info to check the body
    pr_info = get_pr_info(REPO, PR_NUMBER)
    if not pr_info:
        return
    
    current_body = pr_info.get("body", "").strip()
    marker = "<!-- groundhog:description -->"
    
    # Only overwrite if forced, if it's our marker, or if it's effectively empty
    is_empty = not current_body or current_body.lower() in ["no description", "none", ""]
    if not (force or marker in current_body or is_empty):
        print("  PR description already exists and wasn't generated by Groundhog — skipping.")
        return

    prompt = (
        "You are a technical writer. Summarize the changes in this PR diff. "
        "Return a markdown PR description with:\n"
        "1. **Summary**: High-level overview of the goal.\n"
        "2. **What's Changed**: Bulleted list of key functional and technical changes.\n"
        "3. **How it Works**: Brief technical explanation of the implementation.\n"
        "4. **Impact**: Potential risks, breaking changes, or follow-up tasks.\n\n"
        "Keep it professional and concise. Return ONLY the markdown description."
    )
    user_message = f"PR DIFF:\n\n```diff\n{diff}\n```"
    print("\nGenerating automated PR description...")
    content = call_llm(prompt, user_message, max_tokens=1500)
    if content:
        body = f"{marker}\n\n{content.strip()}"
        result = forgejo_request("PATCH", f"repos/{REPO}/pulls/{PR_NUMBER}", {"body": body})
        if result:
            print("  Successfully updated PR description.")


def run_ask(question: str, diff: str, files: List[str]) -> None:
    if not question:
        print("  No question provided for /ask")
        return

    context = gather_context(files, MAX_DIFF_BYTES, diff_text=diff)

    prompt = "You are a senior developer answering a question about a pull request."
    user_message = (
        f"User question: {question}\n\n"
        f"FULL FILE CONTEXT:\n\n{context}\n\n"
        f"PR DIFF:\n\n```diff\n{diff}\n```"
    )
    # Truncate if diff is too massive for /ask too
    if len(user_message.encode()) > MAX_DIFF_BYTES + 20000:
        diff_trunc = diff.encode()[:MAX_DIFF_BYTES].decode(errors="replace")
        user_message = (
            f"User question: {question}\n\n"
            f"FULL FILE CONTEXT:\n\n{context}\n\n"
            f"PR DIFF (TRUNCATED):\n\n```diff\n{diff_trunc}\n```"
        )

    print(f"\nAnswering question: {question}...")
    answer = call_llm(prompt, user_message, max_tokens=1500)
    if answer:
        forgejo_request("POST", f"repos/{REPO}/issues/{PR_NUMBER}/comments", {"body": answer})
        print("  Posted answer as a comment.")


def get_review_comment(comment_id: str) -> Optional[dict]:
    """Fetch a single PR review comment by ID."""
    return forgejo_request("GET", f"repos/{REPO}/pulls/comments/{comment_id}")


def reply_to_review_comment(comment_id: str, body: str) -> bool:
    """Post a reply to an inline PR review comment thread."""
    result = forgejo_request(
        "POST",
        f"repos/{REPO}/pulls/comments/{comment_id}/replies",
        {"body": body},
    )
    return result is not None


def run_reply(question: str, diff: str, files: List[str]) -> None:
    """Answer an @groundhog mention, optionally threaded to the parent review comment."""
    if not question:
        print("  No question in @groundhog mention.")
        return

    # Gather the parent comment for context if available
    parent_context = ""
    if COMMENT_ID:
        parent = get_review_comment(COMMENT_ID)
        if parent:
            path = parent.get("path", "")
            line = parent.get("line", "")
            parent_body = parent.get("body", "")
            if path:
                parent_context = f"This question is in reply to a review comment on `{path}` line {line}:\n\n> {parent_body}\n\n"

    context = gather_context(files, MAX_DIFF_BYTES // 2, diff_text=diff)

    system_prompt = (
        "You are a helpful code reviewer assistant answering a follow-up question "
        "about a pull request. Be concise and focus on the specific question asked."
    )
    user_message = (
        f"{parent_context}"
        f"Question: {question}\n\n"
        f"PR DIFF:\n\n```diff\n{diff[:MAX_DIFF_BYTES // 2]}\n```"
    )
    if context:
        user_message = f"{parent_context}Question: {question}\n\nFILE CONTEXT:\n\n{context}\n\nPR DIFF:\n\n```diff\n{diff[:MAX_DIFF_BYTES // 2]}\n```"

    print(f"\nAnswering @groundhog mention: {question[:80]}...")
    answer = call_llm(system_prompt, user_message, max_tokens=1000)
    if not answer:
        return

    # Reply inline if we have a comment ID, otherwise post as PR comment
    replied = False
    if COMMENT_ID:
        replied = reply_to_review_comment(COMMENT_ID, answer)
    if not replied:
        forgejo_request("POST", f"repos/{REPO}/issues/{PR_NUMBER}/comments", {"body": answer})
    print("  Posted reply.")


def run_test(focus: str, diff: str, files: List[str]) -> None:
    """Generate test cases for the changed code and post as a PR comment."""
    context = gather_context(files, MAX_DIFF_BYTES)

    system_prompt = (
        "You are a senior developer specializing in test-driven development. "
        "Given a PR diff, generate concrete, runnable test cases for the changed code. "
        "Use the actual testing framework already present in the codebase. "
        "Focus on edge cases, error paths, and any new behaviour introduced by the diff. "
        "Format your response as markdown with a brief explanation followed by fenced code blocks."
    )

    focus_line = f"Focus on: {focus}\n\n" if focus else ""
    user_message = (
        f"{focus_line}"
        f"FULL FILE CONTEXT:\n\n{context}\n\n"
        f"PR DIFF:\n\n```diff\n{diff}\n```"
    )
    if len(user_message.encode()) > MAX_DIFF_BYTES + 20000:
        diff_trunc = diff.encode()[:MAX_DIFF_BYTES].decode(errors="replace")
        user_message = (
            f"{focus_line}"
            f"FULL FILE CONTEXT:\n\n{context}\n\n"
            f"PR DIFF (TRUNCATED):\n\n```diff\n{diff_trunc}\n```"
        )

    print("\nGenerating test cases...")
    result = call_llm(system_prompt, user_message, max_tokens=3000)
    if result:
        body = f"<!-- groundhog:test-suggestions -->\n### 🧪 Test Suggestions\n\n{result}"
        upsert_pr_comment("<!-- groundhog:test-suggestions -->", body)
        print("  Posted test suggestions.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    # 0. Load project-specific configuration
    load_project_config()

    # 1. Handle command if this is a comment trigger
    cmd_info = None
    if COMMENT_BODY:
        cmd_info = parse_command(COMMENT_BODY)
        if not cmd_info:
            print("Comment trigger but no command found (ignoring).")
            return
        print(f"Executing command: /{cmd_info['cmd']}")

    # 2. Ensure we have BASE_REF, HEAD_SHA, and draft status
    global BASE_REF, HEAD_SHA
    is_draft = False
    if not BASE_REF or not HEAD_SHA:
        print(f"Fetching PR #{PR_NUMBER} info from API...")
        pr_info = get_pr_info(REPO, PR_NUMBER)
        if not pr_info:
            print("Failed to fetch PR info. Exiting.")
            sys.exit(1)
        BASE_REF = BASE_REF or pr_info["base"]["ref"]
        HEAD_SHA = HEAD_SHA or pr_info["head"]["sha"]
        is_draft = pr_info.get("draft", False)

    # Skip draft PRs unless draft_reviews is configured
    if is_draft and not DRAFT_REVIEWS and not cmd_info:
        print("Draft PR — skipping review (set draft_reviews in .groundhog.json to enable).")
        return

    # 3. Get diff — incremental if a previous review exists, full otherwise
    incremental = False
    if not cmd_info:
        last_sha = get_last_reviewed_sha()
        if last_sha and last_sha != HEAD_SHA:
            print(f"Incremental review: new commits since last review ({last_sha[:8]}..{HEAD_SHA[:8]})...")
            try:
                diff = get_diff_incremental(last_sha, HEAD_SHA)
                incremental = True
            except Exception as exc:
                print(f"Incremental diff failed ({exc}), falling back to full diff.", file=sys.stderr)

    if not incremental:
        print(f"Fetching PR diff (origin/{BASE_REF}...{HEAD_SHA})...")
        try:
            diff = get_diff(BASE_REF, HEAD_SHA)
        except Exception as exc:
            print(f"Failed to get diff: {exc}", file=sys.stderr)
            sys.exit(1)

    diff_bytes = len(diff.encode())
    if diff_bytes == 0:
        print("Empty diff — nothing to do.")
        return

    valid_lines = parse_diff(diff)
    # Filter out ignored files
    ignored_files = [f for f in valid_lines if is_ignored(f)]
    if ignored_files:
        print(f"  Skipping {len(ignored_files)} ignored file(s): {', '.join(ignored_files)}")
        valid_lines = {k: v for k, v in valid_lines.items() if not is_ignored(k)}
    changed_files = list(valid_lines.keys())
    print(f"Changed files ({len(changed_files)}): {', '.join(changed_files)}")

    # 5. Execute command
    if cmd_info:
        cmd = cmd_info["cmd"]
        if cmd == "review":
            target_reviews = REVIEWS
            if cmd_info["args"]:
                target_reviews = [r.strip() for r in cmd_info["args"].split(",") if r.strip() in REVIEW_CONFIGS]
            run_reviews(target_reviews, diff, valid_lines)
        elif cmd == "describe":
            run_describe(diff, force=True)
        elif cmd == "ask":
            run_ask(cmd_info["args"], diff, changed_files)
        elif cmd == "improve":
            run_reviews(["improve"], diff, valid_lines)
        elif cmd == "test":
            run_test(cmd_info["args"], diff, changed_files)
        elif cmd == "reply":
            run_reply(cmd_info["args"], diff, changed_files)
        else:
            print(f"Unknown command: /{cmd}")
    else:
        # Standard PR event trigger
        post_commit_status("pending", "Review in progress…")
        apply_pr_labels(diff, changed_files)
        try:
            run_walkthrough(diff, changed_files, is_draft=is_draft)
            run_describe(diff)
            check_dependency_vulnerabilities(diff, changed_files)
            reviews_to_run = DRAFT_REVIEWS if is_draft else REVIEWS
            run_reviews(reviews_to_run, diff, valid_lines)
            post_commit_status("success", "Review complete")
        except Exception as exc:
            print(f"Review failed: {exc}", file=sys.stderr)
            post_commit_status("failure", f"Review error: {str(exc)[:100]}")
            raise


if __name__ == "__main__":
    main()
