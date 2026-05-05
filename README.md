<p align="center">
  <img src="logo.png" width="250" alt="groundhog logo">
</p>

# groundhog

> [!IMPORTANT]
> **Personal project notice**
> This is a personal project built for a specific self-hosted setup and shared as-is for anyone curious about a similar problem. It was developed with AI assistance (Claude). There is no warranty, no guarantee that it will work with your setup, and no active support. Use it as a reference or starting point — but expect to adapt it to your own environment.

Reusable composite action for AI-powered code review on GitHub and Forgejo.
Posts three focused review passes as separate PR reviews with **inline line-level comments**.

## What it does

For each PR it runs up to three independent LLM passes via LiteLLM, each with a focused prompt:

| Review | Focus |
|--------|-------|
| 🔍 Code Review | Bugs, logic errors, performance, maintainability |
| 🔐 Security Review | OWASP Top 10, injection, auth flaws, secrets, data exposure |
| 🧑‍💻 Usability Review | API design, error messages, naming, DX, breaking changes |

Each pass posts a named PR review with an overall summary and inline comments anchored to the exact changed lines.

## Usage

Copy [`examples/ai-review.yml`](examples/ai-review.yml) into `.github/workflows/` (GitHub) or `.forgejo/workflows/` (Forgejo) in any repository:

```yaml
name: AI Code Review

on:
  pull_request:
    types: [opened, synchronize, reopened]

jobs:
  ai-review:
    runs-on: ubuntu-latest
    if: github.event.pull_request.draft == false
    steps:
      - uses: dhanjel/groundhog@main
        with:
          litellm-url: ${{ vars.LITELLM_URL }}
          litellm-token: ${{ secrets.LITELLM_TOKEN }}
          platform-token: ${{ secrets.GITHUB_TOKEN }}
```

### Required configuration

Set these at the organisation or repository level:

| Key | Type | Description |
|-----|------|-------------|
| `LITELLM_URL` | Variable | LiteLLM base URL |
| `LITELLM_TOKEN` | Secret | LiteLLM API token |

`GITHUB_TOKEN` is provided automatically by both GitHub and Forgejo.

### Commands

Groundhog responds to slash commands in PR comments:

- `/review [types]`: Re-run reviews. Optionally specify types (e.g., `/review code,security`).
- `/describe`: Update the PR description with an AI-generated summary.
- `/improve`: Run a focused review for code quality and refactoring suggestions.
- `/ask <question>`: Ask the AI a specific question about the PR changes.

### Configuration File (`.groundhog.yaml` / `.groundhog.json`)

You can customize Groundhog's behavior by adding a `.groundhog.yaml` or `.groundhog.json` file to the root of your repository:

```yaml
# Override the LLM model
model: "gpt-4o"

# Adjust the diff size limit
max_diff_bytes: 80000

# Specify default reviews to run
reviews: ["code", "security"]

# Append instructions to all review prompts
extra_instructions: |
  - Ensure all new functions have docstrings.
  - Follow the Google Python Style Guide.

# Skip files matching these glob patterns (extends the built-in defaults)
ignore_patterns:
  - "*.proto"
  - "docs/**"

# Define custom review angles or override defaults
custom_reviews:
  performance:
    label: "Performance Review"
    emoji: "⚡"
    system_prompt: "You are a performance engineer..."

# Use simpler prompts for local models (e.g. Llama 3 8B)
lite_mode: true
```

### Customizing Prompts

You can fully customize the AI's instructions by placing markdown files in a `.groundhog/prompts/` directory at the root of your repository. Groundhog will look for these files before falling back to its defaults:

- `.groundhog/prompts/code.md`: The main code review prompt.
- `.groundhog/prompts/security.md`: The security review prompt.
- `.groundhog/prompts/usability.md`: The usability review prompt.
- `.groundhog/prompts/improve.md`: The prompt for the `/improve` command.
- `.groundhog/prompts/describe.md`: The prompt for the `/describe` command.
- `.groundhog/prompts/walkthrough.md`: The prompt for the initial PR walkthrough.
- `.groundhog/prompts/ask.md`: The prompt for the `/ask` command.
- `.groundhog/prompts/test.md`: The prompt for the `/test` command.

When overriding a review prompt (code, security, usability, improve, walkthrough), ensure your custom prompt still instructs the LLM to return the exact JSON structure required by Groundhog.

### Local-First Models (Ollama, vLLM, etc.)

Groundhog is designed to work perfectly with locally hosted models via [LiteLLM](https://docs.litellm.ai/).

1. **Start your local provider** (e.g., `ollama serve`).
2. **Run LiteLLM proxy** to provide an OpenAI-compatible API:
   ```bash
   pip install litellm
   litellm --model ollama/llama3
   ```
3. **Configure Groundhog**:
   - `LITELLM_URL`: Your LiteLLM proxy URL (e.g., `http://localhost:4000`).
   - `LITE_MODE`: Set to `true` in your `.groundhog.yaml` or environment to use optimized, shorter prompts for smaller models.
   - Groundhog includes built-in **retry logic** with backoff to handle local model wake-up delays.

#### File exclusion (`ignore_patterns`)

Groundhog automatically skips the following file types (built-in defaults):

| Pattern | Reason |
|---------|--------|
| `*.pb.go`, `*.generated.go` | Generated Go files |
| `vendor/**`, `**/vendor/**` | Vendored dependencies |
| `*.min.js`, `*.min.css` | Minified assets |
| `go.sum`, `package-lock.json`, `yarn.lock` | Dependency lock files |
| `poetry.lock`, `Pipfile.lock`, `*.lock` | Other lock files |

Use `ignore_patterns` in your config file to add project-specific exclusions.

**Go project example** (`.groundhog.json`):
```json
{
  "ignore_patterns": ["*.pb.go", "mock_*.go", "testdata/**"]
}
```

**Python project example**:
```json
{
  "ignore_patterns": ["migrations/**", "*.pyc", "htmlcov/**"]
}
```

**JavaScript project example**:
```json
{
  "ignore_patterns": ["dist/**", "build/**", "*.bundle.js"]
}
```

### Inputs

| Input | Default | Description |
|-------|---------|-------------|
| `model` | `primary` | LiteLLM model identifier |
| `reviews` | `code,security,usability` | Comma-separated list of review types to run |
| `max-diff-bytes` | `60000` | Diff size cap before truncation |
| `delay-seconds` | `0` | Seconds to sleep before starting the review. Use with `concurrency: cancel-in-progress` to collapse rapid-fire pushes into a single review run. |

### Debounce / concurrency pattern

When developers push several commits in quick succession each push triggers a new review run. To avoid noisy, redundant reviews add a `concurrency` block to your workflow and set `delay-seconds` on the action:

```yaml
# Debounce: cancels in-progress reviews when new commits are pushed.
# Combined with delay-seconds, rapid-fire commits collapse into one review.
concurrency:
  group: groundhog-review-${{ github.event.pull_request.number || github.event.issue.number }}
  cancel-in-progress: true

jobs:
  ai-review:
    steps:
      - uses: dhanjel/groundhog@main
        with:
          litellm-url: ${{ vars.LITELLM_URL }}
          litellm-token: ${{ secrets.LITELLM_TOKEN }}
          platform-token: ${{ secrets.GITHUB_TOKEN }}
          delay-seconds: '30'
```

How it works: when a new push arrives the runner cancels the previous (still-waiting) job immediately. The new job then sleeps for `delay-seconds` before doing anything. If yet another push arrives during that window the cycle repeats, so only the final push in a burst actually runs the review.

## Replacing existing per-repo workflows

Remove the old `AI Code Review` job and replace with the single `uses` step above.
The `vars.LITELLM_URL` and `secrets.LITELLM_TOKEN` references are identical — no secret migration needed if they are already set at org level.
