# Herdr agent usage

Show the model and weekly subscription usage for each Claude Code, Codex, or Pi agent in the Herdr sidebar.

```text
agents

○ my-project
  claude:fable-5.2 · 40%
● my-project
  pi:sonnet-4.6 · 86% 3h
○ my-other-project
  codex:astra-6.2 · 81% 1d
```

The plugin rounds usage to a whole percent before it applies either threshold.

| Displayed usage | Sidebar token | What the example configuration shows      |
| --------------- | ------------- | ----------------------------------------- |
| 0–50%           | `$quota`      | Percent used                              |
| 51–85%          | `$quota`      | Percent used and time until reset         |
| 86–100%         | `$quota_high` | Percent used and time until reset, in red |

The time appears only when the provider supplies a reset time. Pi uses the subscription for its active model provider.

## Install

On macOS, use Herdr 0.9.5 or later and Python 3. For Claude usage, sign in to Claude Code so the plugin can read its credential from Keychain, or from `~/.claude/.credentials.json` when Herdr runs over SSH and Keychain is locked. For Codex usage, sign in to the Codex CLI.

```sh
herdr plugin install chriszarate/herdr-agent-usage
```

In Herdr’s `config.toml`, include both quota tokens in the agent row. For example:

```toml
[ui.sidebar.agents]
rows = [
  ["state_icon", "workspace", "tab"],
  ["agent", "$quota", { token = "$quota_high", fg = "#fb4934" }],
]
```
