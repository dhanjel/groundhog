"""Unit tests for review.py — pure functions and mocked API calls."""

import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch, call

# Stub required env vars before importing the module so the module-level
# constant assignments don't KeyError.
_STUBS = {
    "LITELLM_URL": "http://litellm.stub",
    "LITELLM_TOKEN": "tok-stub",
    "PLATFORM_TOKEN": "plat-stub",
    "REPO": "owner/repo",
    "PR_NUMBER": "7",
    "BASE_REF": "main",
    "HEAD_SHA": "abcdef1234567890",
    "SERVER_URL": "https://git.stub",
}
for k, v in _STUBS.items():
    os.environ[k] = v

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import review  # noqa: E402  (import after env setup is intentional)


# ---------------------------------------------------------------------------
# parse_diff
# ---------------------------------------------------------------------------

class TestParseDiff(unittest.TestCase):

    def _diff(self, *hunks, filename="main.go"):
        header = f"diff --git a/{filename} b/{filename}\n--- a/{filename}\n+++ b/{filename}\n"
        return header + "\n".join(hunks)

    def test_added_and_context_lines_tracked(self):
        # Hunk starts at new-file line 10
        diff = self._diff(
            "@@ -10,4 +10,6 @@",
            " context",     # line 10
            "+added1",      # line 11
            "+added2",      # line 12
            " context2",    # line 13
            "-removed",     # not in new file
            " last",        # line 14
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["main.go"], {10, 11, 12, 13, 14})

    def test_removed_lines_not_tracked(self):
        diff = self._diff(
            "@@ -1,3 +1,2 @@",
            " keep",    # line 1
            "-remove",  # removed — no entry
            " keep2",   # line 2
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["main.go"], {1, 2})

    def test_multiple_files(self):
        diff = (
            "diff --git a/a.go b/a.go\n--- a/a.go\n+++ b/a.go\n"
            "@@ -1,1 +1,2 @@\n line1\n+line2\n"
            "diff --git a/b.go b/b.go\n--- a/b.go\n+++ b/b.go\n"
            "@@ -5,1 +5,1 @@\n+replaced\n"
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["a.go"], {1, 2})
        self.assertEqual(result["b.go"], {5})

    def test_multiple_hunks_in_one_file(self):
        diff = self._diff(
            "@@ -1,2 +1,3 @@",
            " line1",   # 1
            "+added",   # 2
            " line2",   # 3
            "@@ -10,2 +11,3 @@",
            " line10",  # 11
            "+added2",  # 12
            " line11",  # 13
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["main.go"], {1, 2, 3, 11, 12, 13})

    def test_no_newline_marker_skipped(self):
        # "\ No newline at end of file" must not advance the line counter
        diff = self._diff(
            "@@ -1,1 +1,1 @@",
            "+only line",
            "\\ No newline at end of file",
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["main.go"], {1})

    def test_empty_diff_returns_empty(self):
        self.assertEqual(review.parse_diff(""), {})

    def test_deleted_file_not_tracked(self):
        # When a file is deleted, +++ points to /dev/null, not +++ b/...
        # parse_diff only tracks lines starting with "+++ b/" so this is a no-op.
        diff = (
            "diff --git a/gone.go b/gone.go\n"
            "--- a/gone.go\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-line1\n"
            "-line2\n"
        )
        result = review.parse_diff(diff)
        self.assertNotIn("gone.go", result)
        self.assertNotIn("/dev/null", result)

    def test_new_file_all_added(self):
        diff = (
            "diff --git a/new.go b/new.go\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new.go\n"
            "@@ -0,0 +1,3 @@\n"
            "+package main\n"
            "+\n"
            "+func main() {}\n"
        )
        result = review.parse_diff(diff)
        self.assertEqual(result["new.go"], {1, 2, 3})


# ---------------------------------------------------------------------------
# parse_llm_json
# ---------------------------------------------------------------------------

class TestParseLlmJson(unittest.TestCase):

    def test_valid_json(self):
        result = review.parse_llm_json('{"summary": "ok", "comments": []}')
        self.assertEqual(result, {"summary": "ok", "comments": []})

    def test_strips_json_fence(self):
        content = '```json\n{"summary": "ok", "comments": []}\n```'
        self.assertEqual(review.parse_llm_json(content), {"summary": "ok", "comments": []})

    def test_strips_plain_fence(self):
        content = '```\n{"summary": "ok", "comments": []}\n```'
        self.assertEqual(review.parse_llm_json(content), {"summary": "ok", "comments": []})

    def test_invalid_json_returns_none(self):
        self.assertIsNone(review.parse_llm_json("this is not json"))

    def test_none_input_returns_none(self):
        self.assertIsNone(review.parse_llm_json(None))

    def test_inline_comments_structure(self):
        payload = {
            "summary": "Looks fine",
            "comments": [
                {"path": "main.go", "line": 42, "body": "Use errors.As here"}
            ],
        }
        import json
        result = review.parse_llm_json(json.dumps(payload))
        self.assertEqual(len(result["comments"]), 1)

    def test_normalizes_double_escaped_newlines_in_summary(self):
        # LLMs sometimes emit \\n instead of \n inside JSON strings
        raw = '{"summary": "Line one.\\\\nLine two.", "comments": []}'
        result = review.parse_llm_json(raw)
        self.assertIn("\n", result["summary"])
        self.assertNotIn("\\n", result["summary"])

    def test_normalizes_double_escaped_newlines_in_comment_body(self):
        raw = '{"summary": "ok", "comments": [{"path": "a.go", "line": 1, "body": "Fix this.\\\\nUse X instead."}]}'
        result = review.parse_llm_json(raw)
        self.assertIn("\n", result["comments"][0]["body"])

    def test_real_newlines_pass_through_unchanged(self):
        payload = {"summary": "Line one.\nLine two.", "comments": []}
        raw = json.dumps(payload)  # json.dumps encodes \n as \\n in the JSON string
        result = review.parse_llm_json(raw)
        self.assertIn("\n", result["summary"])


# ---------------------------------------------------------------------------
# call_llm
# ---------------------------------------------------------------------------

class TestCallLlm(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_retries_on_503(self, mock_urlopen):
        # 1st call fails with 503, 2nd call succeeds
        m2 = unittest.mock.MagicMock()
        m2.read.return_value = b'{"choices": [{"message": {"content": "ok"}}]}'
        m2.__enter__.return_value = m2
        
        mock_urlopen.side_effect = [urllib.error.HTTPError("url", 503, "msg", {}, None), m2]
        
        # Patch sleep to avoid waiting during tests
        with patch("time.sleep"):
            res = review.call_llm("sys", "user")
        
        self.assertEqual(res, "ok")
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_adds_lite_instruction(self, mock_urlopen):
        m = unittest.mock.MagicMock()
        m.read.return_value = b'{"choices": [{"message": {"content": "ok"}}]}'
        m.__enter__.return_value = m
        mock_urlopen.return_value = m
        
        with patch("review.LITE_MODE", True):
            review.call_llm("Original system prompt", "user content")
        
        # Check that the system prompt was extended
        args, _ = mock_urlopen.call_args
        payload = json.loads(args[0].data.decode())
        sys_msg = payload["messages"][0]["content"]
        self.assertIn("extremely brief", sys_msg.lower())
        self.assertIn("critical bugs", sys_msg.lower())


# ---------------------------------------------------------------------------
# format_overview_comment
# ---------------------------------------------------------------------------

class TestFormatOverviewComment(unittest.TestCase):

    def test_marker_is_first_line(self):
        out = review.format_overview_comment("code", "summary", [])
        self.assertEqual(out.splitlines()[0], "<!-- groundhog:review:code -->")

    def test_marker_is_type_specific(self):
        for rtype in ("code", "security", "usability"):
            out = review.format_overview_comment(rtype, "s", [])
            self.assertIn(f"<!-- groundhog:review:{rtype} -->", out)

    def test_no_inline_shows_fallback_text(self):
        out = review.format_overview_comment("code", "All good.", [])
        self.assertIn("No inline comments", out)

    def test_no_inline_omits_details_block(self):
        out = review.format_overview_comment("code", "All good.", [])
        self.assertNotIn("<details>", out)

    def test_with_inline_includes_details_block(self):
        inline = [{"path": "foo.go", "new_position": 5, "body": "Fix this."}]
        out = review.format_overview_comment("code", "summary", inline)
        self.assertIn("<details>", out)
        self.assertIn("</details>", out)

    def test_inline_file_and_line_shown(self):
        inline = [{"path": "foo.go", "new_position": 5, "body": "Fix this."}]
        out = review.format_overview_comment("code", "summary", inline)
        self.assertIn("foo.go:5", out)
        self.assertIn("Fix this.", out)

    def test_summary_appears_before_details(self):
        inline = [{"path": "a.go", "new_position": 1, "body": "note"}]
        out = review.format_overview_comment("code", "My summary.", inline)
        summary_pos = out.index("My summary.")
        details_pos = out.index("<details>")
        self.assertLess(summary_pos, details_pos)

    def test_commit_sha_shown(self):
        out = review.format_overview_comment("code", "s", [])
        # HEAD_SHA stub is "abcdef1234567890"; first 8 chars shown
        self.assertIn("abcdef12", out)

    def test_singular_comment_noun(self):
        inline = [{"path": "a.go", "new_position": 1, "body": "b"}]
        out = review.format_overview_comment("code", "s", inline)
        self.assertIn("1 inline comment", out)
        self.assertNotIn("1 inline comments", out)

    def test_plural_comment_noun(self):
        inline = [
            {"path": "a.go", "new_position": 1, "body": "b1"},
            {"path": "b.go", "new_position": 2, "body": "b2"},
        ]
        out = review.format_overview_comment("code", "s", inline)
        self.assertIn("2 inline comments", out)

    def test_correct_emoji_per_type(self):
        for rtype, emoji in [("code", "🔍"), ("security", "🔐"), ("usability", "🧑‍💻")]:
            out = review.format_overview_comment(rtype, "s", [])
            self.assertIn(emoji, out)

    def test_range_shown_if_present(self):
        inline = [{"path": "a.go", "start_line": 10, "new_position": 15, "body": "fix"}]
        out = review.format_overview_comment("code", "s", inline)
        self.assertIn("a.go:10-15", out)


# ---------------------------------------------------------------------------
# format_overview_comment — severity stats (Issue #26)
# ---------------------------------------------------------------------------

class TestFormatOverviewCommentSeverity(unittest.TestCase):

    def test_no_severity_counts_shows_no_table(self):
        out = review.format_overview_comment("code", "summary", [])
        self.assertNotIn("| Severity |", out)

    def test_all_zero_severity_counts_shows_no_table(self):
        counts = {"critical": 0, "important": 0, "minor": 0, "nitpick": 0}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertNotIn("| Severity |", out)

    def test_severity_table_shown_when_counts_nonzero(self):
        counts = {"critical": 1, "important": 0, "minor": 2, "nitpick": 0}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertIn("| Severity |", out)
        self.assertIn("| 🚨 Critical |", out)
        self.assertIn("| 💡 Minor |", out)

    def test_zero_count_rows_omitted(self):
        counts = {"critical": 0, "important": 3, "minor": 0, "nitpick": 0}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertNotIn("🚨 Critical", out)
        self.assertNotIn("💡 Minor", out)
        self.assertIn("⚠️ Important", out)

    def test_verdict_critical(self):
        counts = {"critical": 2, "important": 1, "minor": 0, "nitpick": 0}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertIn("2 critical issue(s) require attention before merging", out)

    def test_verdict_important(self):
        counts = {"critical": 0, "important": 3, "minor": 1, "nitpick": 0}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertIn("3 important issue(s) found", out)

    def test_verdict_no_blocking(self):
        counts = {"critical": 0, "important": 0, "minor": 2, "nitpick": 1}
        out = review.format_overview_comment("code", "summary", [], severity_counts=counts)
        self.assertIn("No blocking issues found", out)

    def test_severity_table_appears_before_summary(self):
        counts = {"critical": 1, "important": 0, "minor": 0, "nitpick": 0}
        out = review.format_overview_comment("code", "My summary.", [], severity_counts=counts)
        table_pos = out.index("| Severity |")
        summary_pos = out.index("My summary.")
        self.assertLess(table_pos, summary_pos)


# ---------------------------------------------------------------------------
# Command parsing
# ---------------------------------------------------------------------------

class TestParseCommand(unittest.TestCase):

    def test_simple_command(self):
        self.assertEqual(review.parse_command("/review")["cmd"], "review")
        self.assertEqual(review.parse_command("  /describe  ")["cmd"], "describe")

    def test_command_with_args(self):
        res = review.parse_command("/ask How does this work?")
        self.assertEqual(res["cmd"], "ask")
        self.assertEqual(res["args"], "How does this work?")

    def test_multiline_command(self):
        res = review.parse_command("Some chatter\n/review code\nMore chatter")
        self.assertEqual(res["cmd"], "review")
        self.assertEqual(res["args"], "code")

    def test_no_command_returns_none(self):
        self.assertIsNone(review.parse_command("Just a comment"))
        self.assertIsNone(review.parse_command(""))


# ---------------------------------------------------------------------------
# get_pr_info
# ---------------------------------------------------------------------------

class TestGetPrInfo(unittest.TestCase):

    @patch("review.platform_request")
    def test_fetches_correct_endpoint(self, mock_req):
        mock_req.return_value = {"number": 7}
        res = review.get_pr_info("owner/repo", "7")
        self.assertEqual(res["number"], 7)
        mock_req.assert_called_once_with("GET", "repos/owner/repo/pulls/7")


# ---------------------------------------------------------------------------
# get_file_content
# ---------------------------------------------------------------------------

class TestGetFileContent(unittest.TestCase):

    def test_reads_existing_file(self):
        with open("test_file.txt", "w") as f:
            f.write("hello world")
        try:
            content = review.get_file_content("test_file.txt")
            self.assertEqual(content, "hello world")
        finally:
            import os
            if os.path.exists("test_file.txt"):
                os.remove("test_file.txt")

    def test_returns_none_on_missing_file(self):
        self.assertIsNone(review.get_file_content("non_existent_file.txt"))


# ---------------------------------------------------------------------------
# gather_context
# ---------------------------------------------------------------------------

class TestGatherContext(unittest.TestCase):

    @patch("review.get_file_content")
    def test_gathers_multiple_files(self, mock_get):
        mock_get.side_effect = lambda p: f"content of {p}"
        res = review.gather_context(["a.py", "b.py"], 1000)
        self.assertIn("File: a.py", res)
        self.assertIn("content of a.py", res)
        self.assertIn("File: b.py", res)

    @patch("review.get_file_content")
    def test_skips_massive_files(self, mock_get):
        mock_get.return_value = "a" * 2000
        res = review.gather_context(["big.py"], 1000)
        self.assertEqual(res, "")


# ---------------------------------------------------------------------------
# chunk_diff
# ---------------------------------------------------------------------------

class TestChunkDiff(unittest.TestCase):

    def test_splits_by_size(self):
        diff = (
            "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n+a\n"
            "diff --git b/b.py b/b.py\n+++ b/b.py\n@@ -1,1 +1,1 @@\n+b\n"
        )
        # Each file diff is ~50 bytes. If we set limit to 60, they should split.
        chunks = review.chunk_diff(diff, 60)
        self.assertEqual(len(chunks), 2)
        self.assertIn("a.py", chunks[0])
        self.assertIn("b.py", chunks[1])

    def test_prioritizes_logic_files(self):
        diff = (
            "diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1,1 +1,1 @@\n+doc\n"
            "diff --git a/main.py b/main.py\n+++ b/main.py\n@@ -1,1 +1,1 @@\n+code\n"
        )
        # Set limit high so they COULD fit together, but check sorting
        # (chunk_diff sorts then groups)
        chunks = review.chunk_diff(diff, 1000)
        self.assertEqual(len(chunks), 1)
        # main.py should come before README.md in the chunk
        self.assertLess(chunks[0].index("main.py"), chunks[0].index("README.md"))

    def test_truncates_single_massive_file(self):
        diff = "diff --git a/big.py b/big.py\n+++ b/big.py\n" + ("+line\n" * 100)
        limit = 100
        chunks = review.chunk_diff(diff, limit)
        self.assertEqual(len(chunks), 1)
        self.assertLessEqual(len(chunks[0].encode()), limit)


# ---------------------------------------------------------------------------
# main (Integration-ish test for context awareness)
# ---------------------------------------------------------------------------

class TestMainContextAwareness(unittest.TestCase):

    @patch("review.get_diff")
    @patch("review.call_llm")
    @patch("review.post_pr_review")
    @patch("review.upsert_pr_comment")
    @patch("review.get_file_content")
    def test_main_includes_context_in_llm_call(self, mock_get_content, mock_upsert, mock_post, mock_llm, mock_get_diff):
        mock_get_diff.return_value = (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n+print('hi')\n"
        )
        mock_get_content.return_value = "print('original')"
        mock_llm.return_value = '{"summary": "ok", "comments": []}'
        mock_post.return_value = ([], {"critical": 0, "important": 0, "minor": 0, "nitpick": 0})
        
        # We need to mock REVIEWS to avoid multiple calls if default is set
        with patch.dict(os.environ, {"REVIEWS": "code"}):
            # Re-initialize REVIEWS since it's a module level constant
            with patch("review.REVIEWS", ["code"]):
                review.main()
        
        # Check if call_llm was called with user_message containing the context
        args, _ = mock_llm.call_args
        user_message = args[1]
        self.assertIn("FULL FILE CONTEXT:", user_message)
        self.assertIn("File: a.py", user_message)
        self.assertIn("print('original')", user_message)
        self.assertIn("PR DIFF CHUNK:", user_message)


# ---------------------------------------------------------------------------
# post_pr_review (mocked forgejo_request)
# ---------------------------------------------------------------------------

class TestPostPrReview(unittest.TestCase):

    @patch("review.platform_request")
    def test_filters_out_invalid_line(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"main.go": {10, 11}}
        raw = [
            {"path": "main.go", "line": 10, "body": "valid"},
            {"path": "main.go", "line": 99, "body": "bad line"},
            {"path": "other.go", "line": 5, "body": "bad file"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        self.assertIsNotNone(result)
        inline, severity_counts = result
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0]["new_position"], 10)

    @patch("review.platform_request")
    def test_github_formatting(self, mock_req):
        mock_req.return_value = {"id": 1}
        original_url = review.SERVER_URL
        original_is_github = review.IS_GITHUB
        try:
            review.SERVER_URL = "https://github.com"
            review.IS_GITHUB = True
            valid = {"main.go": {10}}
            raw = [{"path": "main.go", "line": 10, "body": "fix this"}]
            result = review.post_pr_review("code", "summary", raw, valid)
            self.assertIsNotNone(result)
            inline, _ = result
            self.assertEqual(len(inline), 1)
            self.assertEqual(inline[0]["line"], 10)
            self.assertEqual(inline[0]["side"], "RIGHT")
            self.assertNotIn("new_position", inline[0])
        finally:
            review.SERVER_URL = original_url
            review.IS_GITHUB = original_is_github

    @patch("review.platform_request")
    def test_returns_none_on_api_failure(self, mock_req):
        mock_req.return_value = None
        result = review.post_pr_review("code", "summary", [], {})
        self.assertIsNone(result)

    @patch("review.platform_request")
    def test_skips_blank_body_comments(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"a.go": {5}}
        raw = [
            {"path": "a.go", "line": 5, "body": "   "},
            {"path": "a.go", "line": 5, "body": "real comment"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        inline, _ = result
        self.assertEqual(len(inline), 1)
        self.assertIn("real comment", inline[0]["body"])

    @patch("review.platform_request")
    def test_passes_head_sha_as_commit_id(self, mock_req):
        mock_req.return_value = {"id": 1}
        review.post_pr_review("code", "summary", [], {})
        _, kwargs = mock_req.call_args if mock_req.call_args.kwargs else (mock_req.call_args.args, {})
        posted_body = mock_req.call_args[0][2]  # third positional arg is data dict
        self.assertEqual(posted_body["commit_id"], review.HEAD_SHA)

    @patch("review.platform_request")
    def test_empty_raw_comments_posts_zero_inline(self, mock_req):
        mock_req.return_value = {"id": 1}
        result = review.post_pr_review("code", "summary", [], {"a.go": {1}})
        inline, severity_counts = result
        self.assertEqual(inline, [])

    @patch("review.platform_request")
    def test_supports_multi_line_range(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"main.go": {10, 11, 12}}
        raw = [
            {"path": "main.go", "line": 12, "start_line": 10, "body": "range comment"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        inline, _ = result
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0]["start_line"], 10)
        self.assertEqual(inline[0]["start_side"], "new")

        # Verify the payload sent to forgejo_request
        posted_body = mock_req.call_args[0][2]
        self.assertEqual(posted_body["comments"][0]["start_line"], 10)

    @patch("review.platform_request")
    def test_severity_badge_prefixed_to_body(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"a.go": {5}}
        raw = [
            {"path": "a.go", "line": 5, "severity": "critical", "body": "Null pointer risk"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        inline, severity_counts = result
        self.assertEqual(len(inline), 1)
        self.assertIn("🚨 **Critical**", inline[0]["body"])
        self.assertIn("Null pointer risk", inline[0]["body"])
        self.assertEqual(severity_counts["critical"], 1)

    @patch("review.platform_request")
    def test_severity_counts_all_levels(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"a.go": {1, 2, 3, 4}}
        raw = [
            {"path": "a.go", "line": 1, "severity": "critical",  "body": "c"},
            {"path": "a.go", "line": 2, "severity": "important", "body": "i"},
            {"path": "a.go", "line": 3, "severity": "minor",     "body": "m"},
            {"path": "a.go", "line": 4, "severity": "nitpick",   "body": "n"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        _, severity_counts = result
        self.assertEqual(severity_counts["critical"],  1)
        self.assertEqual(severity_counts["important"], 1)
        self.assertEqual(severity_counts["minor"],     1)
        self.assertEqual(severity_counts["nitpick"],   1)

    @patch("review.platform_request")
    def test_no_severity_field_is_backward_compatible(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"a.go": {5}}
        raw = [
            {"path": "a.go", "line": 5, "body": "old-style comment without severity"},
        ]
        result = review.post_pr_review("code", "summary", raw, valid)
        inline, severity_counts = result
        self.assertEqual(len(inline), 1)
        # Body should not be prefixed with any badge
        self.assertEqual(inline[0]["body"], "old-style comment without severity")
        # All counts remain zero
        self.assertEqual(sum(severity_counts.values()), 0)

    @patch("review.platform_request")
    def test_severity_badges_for_all_levels(self, mock_req):
        mock_req.return_value = {"id": 1}
        valid = {"a.go": {1, 2, 3, 4}}
        cases = [
            (1, "important", "⚠️ **Important**"),
            (2, "minor",     "💡 **Minor**"),
            (3, "nitpick",   "🔧 **Nitpick**"),
        ]
        for line, severity, badge in cases:
            raw = [{"path": "a.go", "line": line, "severity": severity, "body": "msg"}]
            result = review.post_pr_review("code", "summary", raw, valid)
            inline, _ = result
            self.assertIn(badge, inline[0]["body"], f"Expected badge for severity={severity}")


# ---------------------------------------------------------------------------
# load_project_config
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# is_ignored
# ---------------------------------------------------------------------------

class TestIsIgnored(unittest.TestCase):

    def setUp(self):
        # Save and clear project-level patterns before each test
        self.orig_patterns = list(review.IGNORE_PATTERNS)
        review.IGNORE_PATTERNS.clear()

    def tearDown(self):
        review.IGNORE_PATTERNS.clear()
        review.IGNORE_PATTERNS.extend(self.orig_patterns)

    def test_go_sum_is_ignored(self):
        self.assertTrue(review.is_ignored("go.sum"))

    def test_main_go_not_ignored(self):
        self.assertFalse(review.is_ignored("main.go"))

    def test_vendor_path_is_ignored(self):
        self.assertTrue(review.is_ignored("vendor/github.com/foo/bar.go"))

    def test_generated_go_extension_is_ignored(self):
        self.assertTrue(review.is_ignored("api/types.generated.go"))

    def test_project_level_pattern_extends_ignore(self):
        review.IGNORE_PATTERNS.append("*.pb.go")
        self.assertTrue(review.is_ignored("service.pb.go"))

    def test_project_level_pattern_does_not_affect_other_files(self):
        review.IGNORE_PATTERNS.append("special_file.go")
        self.assertFalse(review.is_ignored("main.go"))


# ---------------------------------------------------------------------------
# load_project_config (ignore_patterns)
# ---------------------------------------------------------------------------

class TestLoadProjectConfig(unittest.TestCase):

    def setUp(self):
        # Save original values to restore after each test
        self.orig_model = review.MODEL
        self.orig_reviews = list(review.REVIEWS)
        self.orig_max_diff = review.MAX_DIFF_BYTES
        self.orig_configs = {k: v.copy() for k, v in review.REVIEW_CONFIGS.items()}
        self.orig_ignore_patterns = list(review.IGNORE_PATTERNS)
        review.IGNORE_PATTERNS.clear()

    def tearDown(self):
        review.MODEL = self.orig_model
        review.REVIEWS = self.orig_reviews
        review.MAX_DIFF_BYTES = self.orig_max_diff
        review.REVIEW_CONFIGS = self.orig_configs
        review.IGNORE_PATTERNS.clear()
        review.IGNORE_PATTERNS.extend(self.orig_ignore_patterns)

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open, read_data='{"model": "gpt-4", "max_diff_bytes": 123}')
    def test_overrides_basic_settings(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.json"
        review.load_project_config()
        self.assertEqual(review.MODEL, "gpt-4")
        self.assertEqual(review.MAX_DIFF_BYTES, 123)

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open, read_data='{"extra_instructions": "Be nice"}')
    def test_applies_extra_instructions(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.json"
        # Ensure 'code' config exists
        review.REVIEW_CONFIGS["code"] = {"system_prompt": "Prompt"}
        review.load_project_config()
        self.assertIn("Be nice", review.REVIEW_CONFIGS["code"]["system_prompt"])

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open, read_data='{"custom_reviews": {"new": {"label": "L", "emoji": "E", "system_prompt": "P"}}}')
    def test_adds_custom_reviews(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.json"
        review.load_project_config()
        self.assertIn("new", review.REVIEW_CONFIGS)
        self.assertEqual(review.REVIEW_CONFIGS["new"]["label"], "L")

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open, read_data='{"model": "gpt-json"}')
    def test_overrides_via_json(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.json"
        review.load_project_config()
        self.assertEqual(review.MODEL, "gpt-json")

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open, read_data="model: 'gpt-yaml'")
    def test_skips_yaml_if_no_lib(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.yaml"
        with patch("review.yaml", None):
            review.load_project_config()
            self.assertNotEqual(review.MODEL, "gpt-yaml")

    @patch("os.path.exists")
    @patch("builtins.open", new_callable=unittest.mock.mock_open,
           read_data='{"ignore_patterns": ["*.proto", "docs/**"]}')
    def test_loads_ignore_patterns_from_config(self, mock_open, mock_exists):
        mock_exists.side_effect = lambda p: p == ".groundhog.json"
        review.load_project_config()
        self.assertIn("*.proto", review.IGNORE_PATTERNS)
        self.assertIn("docs/**", review.IGNORE_PATTERNS)


# ---------------------------------------------------------------------------
# run_describe
# ---------------------------------------------------------------------------

class TestRunDescribe(unittest.TestCase):

    @patch("review.get_pr_info")
    @patch("review.call_llm")
    @patch("review.platform_request")
    def test_overwrites_if_marker_present(self, mock_req, mock_llm, mock_get_info):
        mock_get_info.return_value = {"body": "<!-- groundhog:description -->\nold"}
        mock_llm.return_value = "new description"
        review.run_describe("diff")
        self.assertTrue(mock_llm.called)
        self.assertEqual(mock_req.call_args[0][0], "PATCH")

    @patch("review.get_pr_info")
    @patch("review.call_llm")
    @patch("review.platform_request")
    def test_skips_if_manual_description_exists(self, mock_req, mock_llm, mock_get_info):
        mock_get_info.return_value = {"body": "Manual description"}
        review.run_describe("diff")
        self.assertFalse(mock_llm.called)

    @patch("review.get_pr_info")
    @patch("review.call_llm")
    @patch("review.platform_request")
    def test_overwrites_if_empty(self, mock_req, mock_llm, mock_get_info):
        mock_get_info.return_value = {"body": ""}
        mock_llm.return_value = "new description"
        review.run_describe("diff")
        self.assertTrue(mock_llm.called)

    @patch("review.get_pr_info")
    @patch("review.call_llm")
    @patch("review.platform_request")
    def test_forces_overwrite(self, mock_req, mock_llm, mock_get_info):
        mock_get_info.return_value = {"body": "Manual description"}
        mock_llm.return_value = "new"
        review.run_describe("diff", force=True)
        self.assertTrue(mock_llm.called)


# ---------------------------------------------------------------------------
# upsert_pr_comment (mocked list_pr_comments + forgejo_request)
# ---------------------------------------------------------------------------

class TestUpsertPrComment(unittest.TestCase):

    @patch("review.platform_request")
    @patch("review.list_pr_comments")
    def test_creates_when_no_existing_comment(self, mock_list, mock_req):
        mock_list.return_value = []
        mock_req.return_value = {"id": 55}
        marker = "<!-- groundhog:review:code -->"

        result = review.upsert_pr_comment(marker, "body text")

        self.assertTrue(result)
        mock_req.assert_called_once_with(
            "POST",
            f"repos/{review.REPO}/issues/{review.PR_NUMBER}/comments",
            {"body": "body text"},
        )

    @patch("review.platform_request")
    @patch("review.list_pr_comments")
    def test_patches_existing_comment(self, mock_list, mock_req):
        marker = "<!-- groundhog:review:code -->"
        mock_list.return_value = [
            {"id": 42, "body": marker + "\n## old content"},
            {"id": 43, "body": "some other comment"},
        ]
        mock_req.return_value = {"id": 42}

        result = review.upsert_pr_comment(marker, "new body")

        self.assertTrue(result)
        mock_req.assert_called_once_with(
            "PATCH",
            "repos/owner/repo/issues/comments/42",
            {"body": "new body"},
        )

    @patch("review.platform_request")
    @patch("review.list_pr_comments")
    def test_ignores_different_review_type_marker(self, mock_list, mock_req):
        # Security review comment exists, but we're upserting the code review
        mock_list.return_value = [
            {"id": 99, "body": "<!-- groundhog:review:security -->\n## Security"},
        ]
        mock_req.return_value = {"id": 100}

        review.upsert_pr_comment("<!-- groundhog:review:code -->", "body")

        # Must POST (not PATCH) since no code-review comment exists
        self.assertEqual(mock_req.call_args[0][0], "POST")

    @patch("review.platform_request")
    @patch("review.list_pr_comments")
    def test_returns_false_on_api_failure(self, mock_list, mock_req):
        mock_list.return_value = []
        mock_req.return_value = None

        result = review.upsert_pr_comment("<!-- groundhog:review:code -->", "body")

        self.assertFalse(result)


# ---------------------------------------------------------------------------
# post_commit_status
# ---------------------------------------------------------------------------

class TestPostCommitStatus(unittest.TestCase):

    @patch("review.platform_request")
    def test_posts_to_correct_endpoint(self, mock_req):
        mock_req.return_value = {"id": 1}
        review.post_commit_status("pending", "Review in progress")
        mock_req.assert_called_once()
        args = mock_req.call_args[0]
        self.assertEqual(args[0], "POST")
        self.assertEqual(args[1], f"repos/{review.REPO}/statuses/{review.HEAD_SHA}")

    @patch("review.platform_request")
    def test_correct_fields_in_payload(self, mock_req):
        mock_req.return_value = {"id": 1}
        review.post_commit_status("success", "Review complete")
        data = mock_req.call_args[0][2]
        self.assertEqual(data["state"], "success")
        self.assertEqual(data["context"], "groundhog/review")
        self.assertEqual(data["description"], "Review complete")
        self.assertIn(review.PR_NUMBER, data["target_url"])

    @patch("review.platform_request")
    def test_truncates_description_to_140(self, mock_req):
        mock_req.return_value = {"id": 1}
        long_desc = "x" * 200
        review.post_commit_status("failure", long_desc)
        data = mock_req.call_args[0][2]
        self.assertEqual(len(data["description"]), 140)

    @patch("review.platform_request")
    def test_no_op_when_head_sha_missing(self, mock_req):
        original_sha = review.HEAD_SHA
        try:
            review.HEAD_SHA = None
            review.post_commit_status("pending", "desc")
            mock_req.assert_not_called()
        finally:
            review.HEAD_SHA = original_sha


# ---------------------------------------------------------------------------
# apply_pr_labels
# ---------------------------------------------------------------------------

class TestApplyPrLabels(unittest.TestCase):

    def _make_diff(self, added_lines: int) -> str:
        """Build a minimal diff with the given number of added lines."""
        lines = ["+added line\n"] * added_lines
        return "".join(lines)

    @patch("review.platform_request")
    def test_size_xs_below_10(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(5)
        review.apply_pr_labels(diff, ["main.py"])
        self._assert_label_applied(mock_req, "size/XS")

    @patch("review.platform_request")
    def test_size_s_below_50(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(25)
        review.apply_pr_labels(diff, ["main.py"])
        self._assert_label_applied(mock_req, "size/S")

    @patch("review.platform_request")
    def test_size_m_below_200(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(100)
        review.apply_pr_labels(diff, ["main.py"])
        self._assert_label_applied(mock_req, "size/M")

    @patch("review.platform_request")
    def test_size_l_below_500(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(300)
        review.apply_pr_labels(diff, ["main.py"])
        self._assert_label_applied(mock_req, "size/L")

    @patch("review.platform_request")
    def test_size_xl_at_500_or_above(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(600)
        review.apply_pr_labels(diff, ["main.py"])
        self._assert_label_applied(mock_req, "size/XL")

    @patch("review.platform_request")
    def test_dep_files_trigger_dependencies_label(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(5)
        review.apply_pr_labels(diff, ["go.mod"])
        self._assert_label_applied(mock_req, "dependencies")

    @patch("review.platform_request")
    def test_package_json_triggers_dependencies_label(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(5)
        review.apply_pr_labels(diff, ["package.json"])
        self._assert_label_applied(mock_req, "dependencies")

    @patch("review.platform_request")
    def test_doc_majority_triggers_documentation_label(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(5)
        # 3 doc files out of 4 = 75% > 50%
        review.apply_pr_labels(diff, ["README.md", "guide.rst", "notes.txt", "main.py"])
        self._assert_label_applied(mock_req, "documentation")

    @patch("review.platform_request")
    def test_test_majority_triggers_tests_label(self, mock_req):
        mock_req.side_effect = self._mock_forgejo_side_effect
        diff = self._make_diff(5)
        # 3 test files out of 4 = 75% > 50%
        review.apply_pr_labels(diff, ["test_a.py", "test_b.py", "test_c.py", "main.py"])
        self._assert_label_applied(mock_req, "tests")

    @patch("review.platform_request")
    def test_stale_size_labels_removed(self, mock_req):
        """Existing size/* labels on the PR should be deleted before new ones are applied."""
        def side_effect(method, path, data=None):
            if method == "GET" and "issues" in path and "labels" in path:
                return [{"id": 99, "name": "size/L"}]
            return self._mock_forgejo_side_effect(method, path, data)

        mock_req.side_effect = side_effect
        diff = self._make_diff(5)
        review.apply_pr_labels(diff, ["main.py"])
        delete_calls = [c for c in mock_req.call_args_list if c[0][0] == "DELETE"]
        self.assertTrue(any("99" in c[0][1] for c in delete_calls))

    # Helpers

    def _mock_forgejo_side_effect(self, method, path, data=None):
        """Return sensible defaults for forgejo_request calls in label tests."""
        if method == "GET" and path.endswith("/labels") and "issues" not in path:
            return []  # no existing repo labels
        if method == "GET" and "issues" in path and "labels" in path:
            return []  # no existing PR labels
        if method == "POST" and path.endswith("/labels") and "issues" not in path:
            # repo label creation — return a fake label with id
            name = (data or {}).get("name", "unknown")
            return {"id": abs(hash(name)) % 10000, "name": name}
        if method == "POST" and "issues" in path and "labels" in path:
            return {"id": 1}
        if method == "DELETE":
            return None
        return None

    def _assert_label_applied(self, mock_req, label_name: str):
        """Check that ensure_label was called for label_name (POST to /labels)."""
        label_create_calls = [
            c for c in mock_req.call_args_list
            if c[0][0] == "POST"
            and c[0][1] == f"repos/{review.REPO}/labels"
        ]
        applied_names = [c[0][2].get("name") for c in label_create_calls]
        self.assertIn(label_name, applied_names,
                      f"Expected label '{label_name}' to be created. Got: {applied_names}")


class TestExtractAddedPackages(unittest.TestCase):
    def test_go_mod_require(self):
        diff = (
            "diff --git a/go.mod b/go.mod\n"
            "+++ b/go.mod\n"
            "+require github.com/foo/bar v1.2.3\n"
        )
        pkgs = review.extract_added_packages(diff, "go.mod", "Go")
        self.assertIn("github.com/foo/bar", pkgs)

    def test_go_mod_inline(self):
        diff = (
            "diff --git a/go.mod b/go.mod\n"
            "+++ b/go.mod\n"
            "+\tgithub.com/baz/qux v2.0.0\n"
        )
        pkgs = review.extract_added_packages(diff, "go.mod", "Go")
        self.assertIn("github.com/baz/qux", pkgs)

    def test_npm_package_json(self):
        diff = (
            "diff --git a/package.json b/package.json\n"
            "+++ b/package.json\n"
            '+    "express": "^4.18.0",\n'
        )
        pkgs = review.extract_added_packages(diff, "package.json", "npm")
        self.assertIn("express", pkgs)

    def test_requirements_txt(self):
        diff = (
            "diff --git a/requirements.txt b/requirements.txt\n"
            "+++ b/requirements.txt\n"
            "+requests>=2.28.0\n"
        )
        pkgs = review.extract_added_packages(diff, "requirements.txt", "PyPI")
        self.assertIn("requests", pkgs)

    def test_no_dep_file_in_diff_returns_empty(self):
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+fmt.Println()\n"
        pkgs = review.extract_added_packages(diff, "go.mod", "Go")
        self.assertEqual(pkgs, [])


class TestCheckDependencyVulnerabilities(unittest.TestCase):
    def test_skips_when_no_dep_files(self):
        with patch.object(review, "query_osv") as mock_osv, \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.check_dependency_vulnerabilities("diff text", ["main.go", "handler.go"])
            mock_osv.assert_not_called()
            mock_upsert.assert_not_called()

    def test_posts_vuln_report_when_found(self):
        diff = (
            "diff --git a/go.mod b/go.mod\n"
            "+++ b/go.mod\n"
            "+require github.com/vulnerable/pkg v1.0.0\n"
        )
        with patch.object(review, "query_osv", return_value=[{"id": "GHSA-xxxx-yyyy-zzzz"}]), \
             patch.object(review, "upsert_pr_comment") as mock_upsert, \
             patch("time.sleep"):
            review.check_dependency_vulnerabilities(diff, ["go.mod"])
            mock_upsert.assert_called_once()
            body = mock_upsert.call_args[0][1]
            self.assertIn("GHSA-xxxx-yyyy-zzzz", body)

    def test_posts_clean_report_when_no_vulns(self):
        diff = (
            "diff --git a/go.mod b/go.mod\n"
            "+++ b/go.mod\n"
            "+require github.com/safe/pkg v1.0.0\n"
        )
        with patch.object(review, "query_osv", return_value=[]), \
             patch.object(review, "upsert_pr_comment") as mock_upsert, \
             patch("time.sleep"):
            review.check_dependency_vulnerabilities(diff, ["go.mod"])
            mock_upsert.assert_called_once()
            body = mock_upsert.call_args[0][1]
            self.assertIn("No known vulnerabilities", body)


class TestRunWalkthrough(unittest.TestCase):
    def setUp(self):
        review.HEAD_SHA = "abcdef1234567890"

    def _fake_llm(self, *args, **kwargs):
        return json.dumps({
            "summary": "This PR adds a new feature.",
            "files": [{"path": "main.go", "description": "Adds main logic"}],
            "risks": ["Potential nil pointer", "Missing tests"],
        })

    def test_walkthrough_posts_comment(self):
        with patch.object(review, "call_llm", side_effect=self._fake_llm), \
             patch.object(review, "parse_llm_json", wraps=review.parse_llm_json), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_walkthrough("diff text", ["main.go"])
            mock_upsert.assert_called_once()
            body = mock_upsert.call_args[0][1]
            self.assertIn("<!-- groundhog:walkthrough -->", body)
            self.assertIn("PR Walkthrough", body)
            self.assertIn("main.go", body)
            self.assertIn("Potential nil pointer", body)

    def test_walkthrough_includes_draft_banner(self):
        with patch.object(review, "call_llm", side_effect=self._fake_llm), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_walkthrough("diff text", ["main.go"], is_draft=True)
            body = mock_upsert.call_args[0][1]
            self.assertIn("Draft PR", body)

    def test_walkthrough_no_draft_banner_when_not_draft(self):
        with patch.object(review, "call_llm", side_effect=self._fake_llm), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_walkthrough("diff text", ["main.go"], is_draft=False)
            body = mock_upsert.call_args[0][1]
            self.assertNotIn("Draft PR", body)

    def test_walkthrough_skips_on_llm_failure(self):
        with patch.object(review, "call_llm", return_value=None), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_walkthrough("diff text", ["main.go"])
            mock_upsert.assert_not_called()


class TestDraftPRSupport(unittest.TestCase):
    def setUp(self):
        review.DRAFT_REVIEWS.clear()

    def tearDown(self):
        review.DRAFT_REVIEWS.clear()

    def test_draft_reviews_loaded_from_config(self):
        cfg = {"draft_reviews": ["code"]}
        with patch("builtins.open", unittest.mock.mock_open(read_data=json.dumps(cfg))):
            with patch("os.path.exists", return_value=True):
                review.load_project_config()
        self.assertIn("code", review.DRAFT_REVIEWS)

    def test_draft_reviews_csv_string(self):
        cfg = {"draft_reviews": "code,security"}
        with patch("builtins.open", unittest.mock.mock_open(read_data=json.dumps(cfg))):
            with patch("os.path.exists", return_value=True):
                review.load_project_config()
        self.assertIn("code", review.DRAFT_REVIEWS)
        self.assertIn("security", review.DRAFT_REVIEWS)


class TestRunTest(unittest.TestCase):
    def test_posts_test_suggestions(self):
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+func Add(a, b int) int { return a + b }\n"
        with patch.object(review, "call_llm", return_value="```go\nfunc TestAdd(t *testing.T) {}\n```"), \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_test("", diff, ["main.go"])
            mock_upsert.assert_called_once()
            body = mock_upsert.call_args[0][1]
            self.assertIn("<!-- groundhog:test-suggestions -->", body)
            self.assertIn("Test Suggestions", body)

    def test_includes_focus_when_provided(self):
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+func Foo() {}\n"
        with patch.object(review, "call_llm", return_value="some tests") as mock_llm, \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "upsert_pr_comment"):
            review.run_test("error handling", diff, ["main.go"])
            user_msg = mock_llm.call_args[0][1]
            self.assertIn("error handling", user_msg)

    def test_skips_on_llm_failure(self):
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+func Bar() {}\n"
        with patch.object(review, "call_llm", return_value=None), \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_test("", diff, ["main.go"])
            mock_upsert.assert_not_called()

    def test_parse_command_recognizes_test(self):
        result = review.parse_command("/test error handling")
        self.assertIsNotNone(result)
        self.assertEqual(result["cmd"], "test")
        self.assertEqual(result["args"], "error handling")

    def test_parse_command_test_no_args(self):
        result = review.parse_command("/test")
        self.assertIsNotNone(result)
        self.assertEqual(result["cmd"], "test")
        self.assertEqual(result["args"], "")


class TestExtractSymbolsFromDiff(unittest.TestCase):
    def test_extracts_go_func_name(self):
        diff = "+func HandleRequest(w http.ResponseWriter, r *http.Request) {\n"
        syms = review.extract_symbols_from_diff(diff)
        self.assertIn("HandleRequest", syms)

    def test_extracts_python_class(self):
        diff = "+class MyService:\n"
        syms = review.extract_symbols_from_diff(diff)
        self.assertIn("MyService", syms)

    def test_ignores_context_lines(self):
        diff = " func NotChanged() {}\n"
        syms = review.extract_symbols_from_diff(diff)
        self.assertNotIn("NotChanged", syms)

    def test_filters_noise_words(self):
        diff = "+func NewError() error {\n"
        syms = review.extract_symbols_from_diff(diff)
        self.assertNotIn("Error", syms)
        self.assertNotIn("New", syms)

    def test_empty_diff_returns_empty(self):
        syms = review.extract_symbols_from_diff("")
        self.assertEqual(syms, [])


class TestGatherContextWithSymbols(unittest.TestCase):
    def test_includes_codebase_symbols_when_diff_provided(self):
        diff = "+func HandleFoo() {}\n"
        with patch.object(review, "get_file_content", return_value=None), \
             patch.object(review, "grep_symbol_context", return_value=["pkg/foo.go:10:func HandleFoo() {"]) as mock_grep:
            result = review.gather_context([], 60000, diff_text=diff)
            mock_grep.assert_called()
            self.assertIn("Related definitions", result)

    def test_no_symbol_context_when_no_diff(self):
        with patch.object(review, "get_file_content", return_value=None), \
             patch.object(review, "grep_symbol_context") as mock_grep:
            review.gather_context([], 60000, diff_text="")
            mock_grep.assert_not_called()

    def test_skips_snippets_from_included_files(self):
        diff = "+func HandleFoo() {}\n"
        with patch.object(review, "get_file_content", return_value="content"), \
             patch.object(review, "grep_symbol_context", return_value=["main.go:5:func HandleFoo() {"]):
            result = review.gather_context(["main.go"], 60000, diff_text=diff)
            # The snippet from main.go (already included) should not appear as a duplicate
            self.assertEqual(result.count("File: main.go"), 1)


class TestGetLastReviewedSha(unittest.TestCase):
    def test_returns_sha_from_walkthrough_comment(self):
        comments = [{"body": "<!-- groundhog:walkthrough -->\n<!-- groundhog:head-sha:abc1234567890abc -->"}]
        with patch.object(review, "list_pr_comments", return_value=comments):
            sha = review.get_last_reviewed_sha()
        self.assertEqual(sha, "abc1234567890abc")

    def test_returns_none_when_no_walkthrough_comment(self):
        comments = [{"body": "some other comment"}]
        with patch.object(review, "list_pr_comments", return_value=comments):
            sha = review.get_last_reviewed_sha()
        self.assertIsNone(sha)

    def test_returns_none_when_walkthrough_has_no_sha(self):
        comments = [{"body": "<!-- groundhog:walkthrough -->\n## PR Walkthrough"}]
        with patch.object(review, "list_pr_comments", return_value=comments):
            sha = review.get_last_reviewed_sha()
        self.assertIsNone(sha)

    def test_returns_none_on_empty_comments(self):
        with patch.object(review, "list_pr_comments", return_value=[]):
            sha = review.get_last_reviewed_sha()
        self.assertIsNone(sha)


class TestRunWalkthroughShaEmbedding(unittest.TestCase):
    def setUp(self):
        self._orig_sha = review.HEAD_SHA
        review.HEAD_SHA = "deadbeef12345678"

    def tearDown(self):
        review.HEAD_SHA = self._orig_sha

    def test_walkthrough_embeds_head_sha(self):
        def fake_llm(*args, **kwargs):
            return json.dumps({"summary": "test", "files": [], "risks": []})

        with patch.object(review, "call_llm", side_effect=fake_llm), \
             patch.object(review, "upsert_pr_comment") as mock_upsert:
            review.run_walkthrough("diff text", [])
            body = mock_upsert.call_args[0][1]
            self.assertIn("<!-- groundhog:head-sha:deadbeef12345678 -->", body)


class TestParseCommandMentions(unittest.TestCase):
    def test_slash_command_takes_priority_over_mention(self):
        body = "@groundhog what's this?\n/ask explain the logic"
        result = review.parse_command(body)
        self.assertEqual(result["cmd"], "ask")

    def test_groundhog_mention_parsed_as_reply(self):
        result = review.parse_command("@groundhog why is this nullable?")
        self.assertIsNotNone(result)
        self.assertEqual(result["cmd"], "reply")
        self.assertEqual(result["args"], "why is this nullable?")

    def test_groundhog_mention_multiline(self):
        result = review.parse_command("@groundhog\ncan you explain this further?")
        self.assertIsNotNone(result)
        self.assertEqual(result["cmd"], "reply")

    def test_no_command_no_mention_returns_none(self):
        result = review.parse_command("just a regular comment with no command")
        self.assertIsNone(result)

    def test_empty_body_returns_none(self):
        self.assertIsNone(review.parse_command(""))


class TestRunReply(unittest.TestCase):
    def setUp(self):
        self._orig_comment_id = review.COMMENT_ID

    def tearDown(self):
        review.COMMENT_ID = self._orig_comment_id

    def test_posts_answer_as_pr_comment_without_comment_id(self):
        review.COMMENT_ID = None
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+func Foo() {}\n"
        with patch.object(review, "call_llm", return_value="Here is my answer."), \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "platform_request") as mock_req:
            review.run_reply("why is this here?", diff, ["main.go"])
            mock_req.assert_called()
            call_args = mock_req.call_args_list[-1]
            self.assertEqual(call_args[0][0], "POST")
            self.assertIn("comments", call_args[0][1])

    def test_replies_inline_when_comment_id_available(self):
        review.COMMENT_ID = "42"
        diff = "diff --git a/main.go b/main.go\n+++ b/main.go\n+func Foo() {}\n"
        parent = {"path": "main.go", "line": 5, "body": "This looks odd"}
        with patch.object(review, "call_llm", return_value="Because of X."), \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "get_review_comment", return_value=parent), \
             patch.object(review, "reply_to_review_comment", return_value=True) as mock_reply:
            review.run_reply("why?", diff, ["main.go"])
            mock_reply.assert_called_once_with("42", "Because of X.")

    def test_skips_when_no_question(self):
        with patch.object(review, "call_llm") as mock_llm:
            review.run_reply("", "diff text", [])
            mock_llm.assert_not_called()

    def test_skips_on_llm_failure(self):
        review.COMMENT_ID = None
        with patch.object(review, "call_llm", return_value=None), \
             patch.object(review, "gather_context", return_value=""), \
             patch.object(review, "platform_request") as mock_req:
            review.run_reply("question", "diff", [])
            mock_req.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
