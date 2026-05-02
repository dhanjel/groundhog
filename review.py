#!/usr/bin/env python3
"""Groundhog AI Review — multi-angle AI code review with inline PR comments."""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Set, Union

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

LITELLM_URL = os.environ["LITELLM_URL"].rstrip("/")
LITELLM_TOKEN = os.environ["LITELLM_TOKEN"]
GITEA_TOKEN = os.environ["GITEA_TOKEN"]
MODEL = os.environ.get("MODEL", "primary")
REVIEWS = [r.strip() for r in os.environ.get("REVIEWS", "code,security,usability").split(",") if r.strip()]
MAX_DIFF_BYTES = int(os.environ.get("MAX_DIFF_BYTES", "60000"))
REPO = os.environ["REPO"]
PR_NUMBER = os.environ["PR_NUMBER"]
BASE_REF = os.environ["BASE_REF"]
HEAD_SHA = os.environ["HEAD_SHA"]
SERVER_URL = os.environ["SERVER_URL"].rstrip("/")

API_BASE = f"{SERVER_URL}/api/v1"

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
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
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
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only flag genuine security concerns — avoid false positives and theoretical issues.\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
            "- Assign a severity (Critical / High / Medium / Low) at the start of each comment body.\n"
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
            '"comments": [{"path": "<relative file path>", "line": <end line number>, "start_line": <optional start line number>, "body": "<markdown comment>"}]}\n\n'
            "Rules:\n"
            "- Only reference lines present in the diff (added or context lines, never deleted lines).\n"
            "- `line` must be the exact new-file line number shown in the diff hunk.\n"
            "- For multi-line suggestions, provide `start_line` (the first line of the range) and `line` (the last line of the range).\n"
            "- **Actionable Fixes**: If you suggest a code change, use Forgejo's suggestion syntax in the `body` field:\n"
            "  ```suggestion\n"
            "  <new code>\n"
            "  ```\n"
            "- Keep comments constructive and specific.\n"
            "- Maximum 15 inline comments total.\n"
            "- If no usability concerns found, say so in the summary and set comments to an empty array."
        ),
    },
}

# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------

def get_diff() -> str:
    result = subprocess.run(
        ["git", "diff", f"origin/{BASE_REF}...HEAD"],
        capture_output=True, text=True, check=True,
    )
    return result.stdout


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

def call_llm(system_prompt: str, user_content: str, max_tokens: int = 2500) -> Optional[str]:
    payload = json.dumps({
        "model": MODEL,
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
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
            return data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        print(f"  LLM API error {exc.code}: {exc.read().decode()}", file=sys.stderr)
    except Exception as exc:
        print(f"  LLM call failed: {exc}", file=sys.stderr)
    return None


def parse_llm_json(content: Optional[str]) -> Optional[dict]:
    if content is None:
        return None
    # Strip markdown code fences in case the model ignores instructions
    text = re.sub(r"^```(?:json)?\s*\n?", "", content.strip(), flags=re.MULTILINE)
    text = re.sub(r"\n?```$", "", text.strip(), flags=re.MULTILINE)
    try:
        return json.loads(text.strip())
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


def post_pr_review(review_type: str, summary: str, raw_comments: list, valid_lines: Dict[str, Set[int]]) -> Optional[list]:
    """Post an inline PR review. Returns the list of validated inline comments, or None on failure."""
    config = REVIEW_CONFIGS[review_type]
    header = f"## {config['emoji']} {config['label']}\n\n{summary}"

    inline = []
    skipped = 0
    for c in raw_comments:
        path = c.get("path", "")
        line = c.get("line")
        start_line = c.get("start_line")
        body = c.get("body", "").strip()
        if not body:
            continue
        if path in valid_lines and isinstance(line, int) and line in valid_lines[path]:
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
    return inline if result is not None else None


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


def format_overview_comment(review_type: str, summary: str, inline: list) -> str:
    config = REVIEW_CONFIGS[review_type]
    marker = f"<!-- groundhog:review:{review_type} -->"
    sha_short = HEAD_SHA[:8]

    lines = [
        marker,
        f"## {config['emoji']} {config['label']}",
        f"",
        f"> Reviewed commit `{sha_short}`",
        f"",
        summary,
    ]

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
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    print("Fetching PR diff...")
    diff = get_diff()
    diff_bytes = len(diff.encode())
    print(f"Diff size: {diff_bytes} bytes")

    if diff_bytes == 0:
        print("Empty diff — nothing to review.")
        return

    valid_lines = parse_diff(diff)
    changed_files = list(valid_lines.keys())
    print(f"Changed files ({len(changed_files)}): {', '.join(changed_files)}")

    if diff_bytes > MAX_DIFF_BYTES:
        diff = diff.encode()[:MAX_DIFF_BYTES].decode(errors="replace")
        print(f"Diff truncated to {MAX_DIFF_BYTES} bytes for LLM")

    # Gather full file contents for context (Issue #1)
    context_blocks = []
    for path in changed_files:
        content = get_file_content(path)
        if content:
            # Simple heuristic: only include if the file isn't massive
            if len(content.encode()) < MAX_DIFF_BYTES:
                context_blocks.append(f"File: {path}\n---\n{content}\n---")
    
    context_str = "\n\n".join(context_blocks)
    user_message = f"Review this PR diff. I have also provided the full content of the modified files for context.\n\n"
    if context_str:
        user_message += f"FULL FILE CONTEXT:\n\n{context_str}\n\n"
    
    user_message += f"PR DIFF:\n\n```diff\n{diff}\n```"

    for review_type in REVIEWS:
        if review_type not in REVIEW_CONFIGS:
            print(f"\nUnknown review type '{review_type}' — skipping.")
            continue

        config = REVIEW_CONFIGS[review_type]
        print(f"\nRunning {config['emoji']} {config['label']}...")

        content = call_llm(config["system_prompt"], user_message)
        parsed = parse_llm_json(content)

        if not parsed:
            print("  No valid response received — skipping.")
            continue

        summary = parsed.get("summary", "*(No summary provided.)*")
        raw_comments = parsed.get("comments", [])
        print(f"  Received {len(raw_comments)} inline comment(s) from LLM")

        inline = post_pr_review(review_type, summary, raw_comments, valid_lines)
        if inline is None:
            print(f"  Failed to post inline review", file=sys.stderr)
            continue
        print(f"  Posted inline review with {len(inline)} comment(s)")

        marker = f"<!-- groundhog:review:{review_type} -->"
        overview = format_overview_comment(review_type, summary, inline)
        upsert_pr_comment(marker, overview)


if __name__ == "__main__":
    main()
