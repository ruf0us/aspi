# aspi

日本語ドキュメント: [README.ja.md](README.ja.md)

A tiny, dependency-free coding agent for SliTaz Linux on low-end hardware
(e.g. Acer Aspire One, Intel Atom CPU, 1GB RAM). It talks to any
OpenAI-compatible LLM API (OpenAI, OpenRouter, Ollama, LM Studio, ...)
using **only the Python 3.8+ standard library** — no `pip install`, no
build steps, no Rust or Node.js toolchains.

## Quick start

```sh
# 1. Create a sample config and edit it
python3 aspi.py --init
vi ~/.config/aspi/config.json   # set api_base, api_key, model

# 2. (On SliTaz, as root) Set up doas (preferred) or sudo for root commands
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf
# or, if you prefer sudo:
# tazpkg install sudo
# visudo                        # allow your user/group, e.g. %wheel ALL=(ALL) ALL

# 3. Run
python3 aspi.py
```

### Example session

```
build> read the file main.py and add a todo comment at the top
  -> read_file(path='main.py')
  ok /home/shinji/main.py (24 lines)
  -> edit_file(path='main.py', old_string='...', new_string='...')
  ok edited /home/shinji/main.py (1 replacement)
Done.
```

## Features

| Feature | Details |
|---|---|
| OpenAI-compatible API | `/chat/completions` via `urllib`; works with OpenAI, OpenRouter, Ollama, LM Studio, etc. Set `api_base` and `api_key` in `~/.config/aspi/config.json`. |
| Tool calling | `read_file`, `write_file`, `edit_file`, `list_dir`, `run_command`, `web_fetch`, `web_search` (DuckDuckGo, no API key). |
| Build / Plan mode | `/build` allows edits; `/plan` is read-only (write tools hidden, `run_command` limited to read-only commands). Switch anytime. |
| Root via doas/sudo | `root=true` commands run through `doas` when installed, otherwise `sudo`. `doas -n` / `sudo -n` is tried first; if a password is needed, `doas`/`sudo` itself prompts on the terminal (`/dev/tty`). aspi never sees your password. |
| Markdown rendering | Answers are rendered with ANSI colour (headings, lists, tables, code blocks, inline styles). Japanese/Full-width table alignment included. Turn off with `/config markdown false`. |
| Reasoning display | Reasoning models show `  (thinking...)` or dimmed reasoning text with `/config show_reasoning true`. |
| Thinking level | Set provider-specific reasoning controls with `reasoning_effort` (OpenAI), `reasoning` (OpenRouter), or `extra_body` (other endpoints). |
| Lightweight | Single file, standard library only. `max_tokens` default 4096; streaming, context trimming, and history limits keep memory usage low. |

## Slash commands

```
/help              Show this help
/plan              Switch to plan (read-only) mode
/build             Switch to build (editable) mode
/mode              Show current mode
/tools             List available tools in this mode
/model [name]      Show or change the model for this session
/models            List models offered by the endpoint
/config [k v]      Show config, or set one key (saved to ~/.config/aspi/config.json)
/clear             Forget the conversation
/undo              Revert the last write_file / edit_file
/doas              Diagnose doas/sudo (paths, setuid, id, configs, non-interactive tests)
/exit              Quit (also /quit or Ctrl-D)
```

Line continuation: end a line with `\` to continue on the next line.
Ctrl-C aborts the current answer, not the agent.

## Configuration

Config file: `~/.config/aspi/config.json` (created by `--init`)

```json
{
  "api_base": "https://api.openai.com/v1",
  "api_key": "sk-...",
  "model": "gpt-4o-mini",
  "temperature": 0.2,
  "max_tokens": 4096,
  "reasoning_effort": "",
  "reasoning": {},
  "extra_body": {},
  "stream": true,
  "stream_idle_timeout": 120,
  "show_reasoning": false,
  "markdown": true,
  "max_steps": 24,
  "max_context_chars": 60000,
  "history_limit": 20,
  "tool_output_limit": 6000,
  "tls_verify": true,
  "auto_doas": true,
  "restrict_to_workspace": false,
  "web_search_results": 5,
  "web_fetch_chars": 8000,
  "command_timeout": 120,
  "language": ""
}
```

Environment overrides: `ASPI_API_KEY`, `ASPI_API_BASE`, `ASPI_MODEL`,
`ASPI_TLS_VERIFY`, `ASPI_STREAM`.

### OpenRouter example

```json
{
  "api_base": "https://openrouter.ai/api/v1",
  "api_key": "sk-or-v1-...",
  "model": "openai/gpt-4o-mini"
}
```

### Thinking level (reasoning)

The key depends on the provider:

- **OpenAI (GPT-5 / o-series)**: `"reasoning_effort": "low"` (also `minimal`, `medium`, `high`, ...)
- **OpenRouter**: `"reasoning": {"effort": "high"}` (or `{"max_tokens": 1024}`)
- **Ollama / other endpoints**: `"extra_body": {"think": true}` or another provider-specific JSON object

`reasoning` takes precedence over `reasoning_effort`. `extra_body` is merged
into the request body, so it can add or override provider-specific fields.
`show_reasoning` only controls display; it does not change how much the model
thinks.

You can change these at runtime:

```
/config reasoning_effort high
/config reasoning {"effort":"high"}
/config extra_body {"think": true}
```

To omit a value, set it to an empty string or object (`""` / `{}`) in the
config file.

## Requirements

- Python 3.8+
- Standard library only (no external packages)
- For root commands on SliTaz: `doas` (preferred) or `sudo` (install via `tazpkg install doas` or `tazpkg install sudo`)
- For HTTPS: `ca-certificates` recommended (`tazpkg install ca-certificates`) or set `"tls_verify": false`

## Modes

**Plan mode** (`/plan`): read-only investigation. Use it to inspect files and run
read-only commands before making changes. `run_command` only accepts commands on
an allowlist (`ls`, `cat`, `grep`, `find`, ...), and `write_file` /
`edit_file` are hidden from the LLM.

**Build mode** (`/build`): full editing. The agent can create/modify files and
run commands. Prefer surgical edits (`edit_file`) over rewriting whole files.

## Root commands and doas/sudo

aspi never handles your password. When a command needs `root=true`, aspi uses
`doas` if it is installed and falls back to `sudo` only when `doas` is not
found.

1. aspi first tries `doas -n sh -c "<command>"` (or `sudo -n sh -c "<command>"`
   when only `sudo` is available) — the cached/no-password case.
2. If authentication is needed, aspi runs `doas sh -c "<command>"` (or `sudo`)
   with the terminal attached, so the tool itself prompts:
   `doas (user@host) password:` or `[sudo] password for user:`.
   Type your user password directly at that prompt.
3. If stdin is not a terminal (piped input), root commands fail with a clear
   message — run aspi interactively instead.

Run `/doas` inside aspi to diagnose both tools (paths, setuid bit, `id`,
configs, and non-interactive `doas -n true` / `sudo -n true`).

### doas setup (when doas is installed)

```sh
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf
```

Use `:users` instead of `:wheel` if your account is not in the wheel group.

### sudo setup (when doas is not installed)

```sh
tazpkg install sudo
visudo        # as root; add e.g.: %wheel ALL=(ALL) ALL
```

Replace `%wheel` with your user's group, or add a per-user line such as
`user ALL=(ALL) ALL`. Check that sudo is setuid root: `ls -l /usr/bin/sudo`
should show `rws` in the owner permissions.

## Safety notes

- aspi is a local agent: it can read, write, and execute on your machine.
- Plan mode is a soft guardrail, not a security boundary.
- Never put secrets in files the agent can read unless you intend it to see them.
- The LLM may hallucinate paths or command output; always review changes before
  committing anything important.

## License

This is free and unencumbered software released into the public domain.
