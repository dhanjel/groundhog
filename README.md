<p align="center">
  <img src="logo.png" width="250" alt="groundhog logo">
</p>


# groundhog

Reusable Forgejo composite action for AI-powered code review.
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

Copy [`examples/ai-review.yml`](examples/ai-review.yml) into `.forgejo/workflows/` in any repository:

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
      - uses: https://git.pixbit.se/pixbit/groundhog@main
        with:
          litellm-url: ${{ vars.LITELLM_URL }}
          litellm-token: ${{ secrets.LITELLM_TOKEN }}
          gitea-token: ${{ secrets.GITHUB_TOKEN }}
```

### Required configuration

Set these at the organisation or repository level:

| Key | Type | Description |
|-----|------|-------------|
| `LITELLM_URL` | Variable | LiteLLM base URL |
| `LITELLM_TOKEN` | Secret | LiteLLM API token |

`GITHUB_TOKEN` is provided automatically by Forgejo.

### Commands

Groundhog responds to slash commands in PR comments:

- `/review [types]`: Re-run reviews. Optionally specify types (e.g., `/review code,security`).
- `/describe`: Update the PR description with an AI-generated summary.
- `/improve`: Run a focused review for code quality and refactoring suggestions.
- `/ask <question>`: Ask the AI a specific question about the PR changes.

### Configuration File (`.groundhog.yaml`)

You can customize Groundhog's behavior by adding a `.groundhog.yaml` file to the root of your repository:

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

# Define custom review angles or override defaults
custom_reviews:
  performance:
    label: "Performance Review"
    emoji: "⚡"
    system_prompt: "You are a performance engineer..."

# Use simpler prompts for local models (e.g. Llama 3 8B)
lite_mode: true
```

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

### Inputs

| Input | Default | Description |
|-------|---------|-------------|
| `model` | `primary` | LiteLLM model identifier |
| `reviews` | `code,security,usability` | Comma-separated list of review types to run |
| `max-diff-bytes` | `60000` | Diff size cap before truncation |

## Replacing existing per-repo workflows

Remove the old `AI Code Review` job and replace with the single `uses` step above.
The `vars.LITELLM_URL` and `secrets.LITELLM_TOKEN` references are identical — no secret migration needed if they are already set at org level.
