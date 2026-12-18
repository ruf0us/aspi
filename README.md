# aspi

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

# 2. (On SliTaz) Set up doas for root commands
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf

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
| Root via doas | `root=true` commands run through `doas`. `doas -n` is tried first; if a password is needed, `doas` itself prompts on the terminal (`/dev/tty`). aspi never sees your password. |
| Markdown rendering | Answers are rendered with ANSI colour (headings, lists, tables, code blocks, inline styles). Japanese/Full-width table alignment included. Turn off with `/config markdown false`. |
| Reasoning display | Reasoning models show `  (thinking...)` or dimmed reasoning text with `/config show_reasoning true`. |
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
/doas              Diagnose doas (path, setuid, id, doas.conf, doas -n true)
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

## Requirements

- Python 3.8+
- Standard library only (no external packages)
- For root commands on SliTaz: `doas` (install via `tazpkg install doas`)
- For HTTPS: `ca-certificates` recommended (`tazpkg install ca-certificates`) or set `"tls_verify": false`

## Modes

**Plan mode** (`/plan`): read-only investigation. Use it to inspect files and run
read-only commands before making changes. `run_command` only accepts commands on
an allowlist (`ls`, `cat`, `grep`, `find`, ...), and `write_file` /
`edit_file` are hidden from the LLM.

**Build mode** (`/build`): full editing. The agent can create/modify files and
run commands. Prefer surgical edits (`edit_file`) over rewriting whole files.

## Root commands and doas

aspi never handles your password. When a command needs `root=true`:

1. aspi first tries `doas -n sh -c "<command>"` (cached/no-password case).
2. If authentication is needed, aspi runs `doas sh -c "<command>"` with the
   terminal attached, so doas itself prompts: `doas (user@host) password:`.
   Type your user password directly at that prompt.
3. If stdin is not a terminal (piped input), root commands fail with a clear
   message — run aspi interactively instead.

Set up `/etc/doas.conf` once:

```sh
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf
```

Use `:users` instead of `:wheel` if your account is not in the wheel group.

## Safety notes

- aspi is a local agent: it can read, write, and execute on your machine.
- Plan mode is a soft guardrail, not a security boundary.
- Never put secrets in files the agent can read unless you intend it to see them.
- The LLM may hallucinate paths or command output; always review changes before
  committing anything important.

## License

This is free and unencumbered software released into the public domain.
