#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aspi.py -- a tiny coding agent for SliTaz on an Acer Aspire One.

Python 3.8+ / standard library only / single file / no pip, no build.

    python3 aspi.py                  interactive
    python3 aspi.py -p "ls /etc"     one shot
    python3 aspi.py --init           write a sample config
    python3 aspi.py --plan           start in plan (read-only) mode

Config file: ~/.config/aspi/config.json
    {
      "api_base": "https://api.openai.com/v1",
      "api_key":  "sk-...",
      "model":    "gpt-4o-mini"
    }
Environment overrides:
    ASPI_API_KEY, ASPI_API_BASE, ASPI_MODEL, ASPI_TLS_VERIFY, ASPI_STREAM

Slash commands inside the agent:
    /help /plan /build /mode /clear /model /models /config /tools /undo /doas /exit

SliTaz notes
------------
* Nothing outside the Python standard library is used, so a plain
  "python3 aspi.py" is enough even on 1GB of RAM.
* Root commands go through doas when it is installed, otherwise sudo.
  One time setup (either one):

      tazpkg install doas
      echo 'permit persist :wheel' > /etc/doas.conf

  or:

      tazpkg install sudo
      visudo        # allow your user/group, e.g. %wheel ALL=(ALL) ALL

  (use :users instead of :wheel if your account is not in wheel).
  The agent first tries "doas -n" (or "sudo -n").  When a password is
  needed, doas/sudo is run with the terminal attached so it asks for the
  user's password itself (the password is never handled by aspi).  Because
  it reads the password from /dev/tty, the child keeps the controlling
  terminal; aspi must therefore be started interactively for root commands.
* If HTTPS fails with a certificate error:

      tazpkg install ca-certificates

  or put "tls_verify": false in the config (not recommended).
"""

import argparse
import html
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

try:
    import readline  # noqa: F401  (history + line editing)
    HAVE_READLINE = True
except Exception:                                    # pragma: no cover
    HAVE_READLINE = False

# GNU readline uses \001/\002 to mark non-printing prompt characters.
# libedit (used by some Python builds) does not reliably support them.
_RL_GNU = False
if HAVE_READLINE:
    _RL_GNU = (
        "GNU readline" in (getattr(readline, "__doc__", "") or "")
        or hasattr(readline, "_READLINE_VERSION")
    )

VERSION = "0.1.0"
APP = "aspi"

HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(HOME, ".config", APP)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
HISTORY_PATH = os.path.join(CONFIG_DIR, "history")

DEFAULT_CONFIG = {
    "api_base": "https://api.openai.com/v1",
    "api_key": "",
    "model": "gpt-4o-mini",
    "temperature": 0.2,
    "max_tokens": 4096,
    "reasoning_effort": "",
    "reasoning": {},
    "extra_body": {},
    "show_reasoning": False,
    "markdown": True,
    "stream": True,
    "timeout": 180,
    "stream_idle_timeout": 120,
    "max_steps": 24,
    "max_context_chars": 60000,
    "history_limit": 20,
    "tool_output_limit": 6000,
    "tls_verify": True,
    "auto_doas": True,
    "restrict_to_workspace": False,
    "web_search_results": 5,
    "web_fetch_chars": 8000,
    "command_timeout": 120,
    "language": "",
    "extra_headers": {},
}

# --------------------------------------------------------------------------
# tiny terminal helpers
# --------------------------------------------------------------------------

_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def _c(code, text):
    if not _COLOR:
        return text
    return "\x1b[%sm%s\x1b[0m" % (code, text)


def dim(s):
    return _c("2", s)


def bold(s):
    return _c("1", s)


def cyan(s):
    return _c("36", s)


def green(s):
    return _c("32", s)


def yellow(s):
    return _c("33", s)


def red(s):
    return _c("31", s)


def blue(s):
    return _c("34", s)


def magenta(s):
    return _c("35", s)


# --------------------------------------------------------------------------
# markdown -> terminal rendering (no dependencies)
# --------------------------------------------------------------------------

try:
    import unicodedata
except ImportError:                                 # pragma: no cover
    unicodedata = None

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_MD_INLINE_RE = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*|\*[^*\n]+\*|__[^_]+__|~~[^~]+~~|\[[^\]]+\]\([^)]+\))")
_MD_LINK_RE = re.compile(r"^\[([^\]]+)\]\(([^)]*)\)$")
_MD_TABLE_SPLIT_RE = re.compile(r"\s*\|\s*")


def _term_width(default=80):
    try:
        return int(os.environ.get("COLUMNS") or 0) or default
    except ValueError:
        return default


def _can_encode(ch):
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        ch.encode(enc)
        return True
    except Exception:
        return False


_BULLET = "•" if _can_encode("•") else "-"
_VBAR = "│" if _can_encode("│") else "|"
_TOPLEFT = "┌─ " if _can_encode("┌") else "-- "


def _char_width(ch):
    """Terminal column width of one character (CJK etc. count as 2)."""
    if unicodedata is None:
        return 1
    if unicodedata.combining(ch):
        return 0
    east = unicodedata.east_asian_width(ch)
    if east in ("W", "F"):
        return 2
    return 1


def _visible_len(text):
    """Length on screen, ignoring ANSI escape sequences."""
    return sum(_char_width(ch) for ch in _ANSI_RE.sub("", text))


def _pad(text, width):
    """Pad with spaces to a screen width (CJK aware)."""
    fill = width - _visible_len(text)
    return text + (" " * fill if fill > 0 else "")


class MarkdownTerm(object):
    """Render markdown to ANSI-coloured terminal output, line by line.

    Feeding text chunk by chunk (streaming) is supported: lines are rendered
    as soon as their trailing newline arrives.  Tables are buffered until a
    non-table line ends the block; fenced code blocks pass through raw.
    """

    def __init__(self, write, width=0):
        self.write = write
        self.width = width or _term_width()
        self.enabled = True
        self._buf = ""
        self._code = None            # info string of the open ``` fence
        self._table = []             # buffered table rows (plain lists of cells)
        self._table_widths = None
        self._in_quote = False

    # -- public ------------------------------------------------------------

    def feed(self, text):
        if not self.enabled:
            self.write(text)
            return
        # Never let model output inject terminal control sequences.
        text = _ANSI_RE.sub("", text)
        self._buf += text
        while True:
            nl = self._buf.find("\n")
            if nl < 0:
                break
            line, self._buf = self._buf[:nl], self._buf[nl + 1:]
            self._line(line)

    def close(self):
        if not self.enabled:
            if self._buf:
                self.write(self._buf)
                self._buf = ""
            return
        if self._buf:
            line, self._buf = self._buf, ""
            self._line(line)
        if self._table:                      # table at end of stream
            self._flush_table()
        if self._in_quote:
            self._in_quote = False

    # -- internals ----------------------------------------------------------

    def _out(self, text=""):
        self.write(text + "\n")

    @staticmethod
    def _cells(line):
        stripped = line.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|"):
            stripped = stripped[:-1]
        cells = []
        for cell in _MD_TABLE_SPLIT_RE.split(stripped):
            cells.append(cell.strip())
        return cells

    @staticmethod
    def _is_table(line):
        s = line.strip()
        return s.startswith("|") and s.count("|") >= 2

    @staticmethod
    def _is_table_rule(line):
        s = line.strip()
        if not (s.startswith("|") and s.endswith("|")):
            return False
        return bool(re.fullmatch(r"\|[\s:|-]+\|", s))

    def _line(self, line):
        # Inside a fenced code block: raw output until the closing fence.
        if self._code is not None:
            if line.strip().startswith("```"):
                self._code = None
            else:
                self._out(cyan(_VBAR + " ") + line if _COLOR else line)
            return
        # Tables: buffer rows until a non-table line ends the block.
        if self._is_table(line):
            if not self._is_table_rule(line):
                self._table.append(self._cells(line))
            return
        if self._table:
            self._flush_table()
        if line.strip().startswith("```"):
            self._code = line.strip()[3:].strip()
            if self._code:
                self._out(dim(_TOPLEFT + self._code))
            return
        self._render_line(line)

    def _flush_table(self):
        if not self._table:
            return
        rows = self._table
        self._table = []
        ncols = max(len(r) for r in rows)
        widths = [1] * ncols
        for row in rows:
            for i in range(ncols):
                cell = row[i] if i < len(row) else ""
                widths[i] = max(widths[i], _visible_len(self._inline(cell)))
        total = sum(widths) + 3 * (ncols - 1)
        # Row width is 2 ("| ") + sum(widths) + 3*(ncols-1) + 2 (" |"),
        # i.e. total + 4, so the border needs total + 2 dashes between its '+'.
        self._out(dim("+" + "-" * (total + 2) + "+"))
        for n, row in enumerate(rows):
            styled = []
            for i in range(ncols):
                cell = row[i] if i < len(row) else ""
                text = self._inline(cell)
                if n == 0:
                    text = bold(text)
                styled.append(_pad(text, widths[i]))
            self._out("| " + " | ".join(styled) + " |")
            if n == 0:
                self._out(dim("|" + "|".join("-" * (w + 2) for w in widths) + "|"))
        self._out(dim("+" + "-" * (total + 2) + "+"))

    def _render_line(self, line):
        s = line.strip()
        if not s:
            self._out()
            return
        if s in ("---", "***", "___") or re.fullmatch(r"-{3,}", s):
            self._out(dim("-" * min(self.width, 72)))
            return
        if s.startswith("#"):
            m = re.match(r"^(#{1,6})\s+(.*)$", s)
            if m:
                level = len(m.group(1))
                text = self._inline(m.group(2))
                if level == 1:
                    self._out(bold(cyan(text)))
                    self._out(dim("=" * min(max(_visible_len(s) - level - 1, 3), 72)))
                elif level == 2:
                    self._out(bold(green(text)))
                    self._out(dim("-" * min(max(_visible_len(s) - level - 1, 3), 72)))
                else:
                    self._out(bold(yellow(text)))
                return
        if s.startswith(">"):
            text = self._inline(re.sub(r"^>\s?", "", line))
            if not self._in_quote:
                self._in_quote = True
            self._out(dim(_VBAR + " ") + dim(text))
            return
        if self._in_quote:
            self._in_quote = False
        m = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if m:
            indent, marker, rest = m.group(1), m.group(2), m.group(3)
            if marker in ("-", "*", "+"):
                bullet = cyan(_BULLET)
            else:
                bullet = cyan(marker)
            if rest.startswith("[ ] ") or rest == "[ ]":
                body = self._inline(rest[4:] if rest.startswith("[ ] ") else "")
                self._out("%s%s %s" % (indent, bullet, "[ ] " + body))
                return
            if re.match(r"^\[[xX]\]\s", rest):
                body = self._inline(rest[4:])
                self._out("%s%s %s" % (indent, bullet, green("[x] ") + body))
                return
            self._out("%s%s %s" % (indent, bullet, self._inline(rest)))
            return
        self._out(self._inline(line.rstrip()))

    def _inline(self, text):
        """Style inline markdown: `code`, **bold**, *italic*, ~~strike~~, links."""
        if not text:
            return ""
        out = []
        pos = 0
        for m in _MD_INLINE_RE.finditer(text):
            out.append(text[pos:m.start()])
            tok = m.group(0)
            lm = _MD_LINK_RE.match(tok)
            if lm:
                out.append(_c("34", self._inline(lm.group(1))))
            elif tok.startswith("`"):
                out.append(_c("33", tok[1:-1]))
            elif tok.startswith("**") or tok.startswith("__"):
                out.append(_c("1", self._inline(tok[2:-2])))
            elif tok.startswith("~~"):
                out.append(_c("9", self._inline(tok[2:-2])))
            else:
                out.append(_c("3", self._inline(tok[1:-1])))
            pos = m.end()
        out.append(text[pos:])
        return "".join(out)


def warn(msg):
    sys.stderr.write(yellow("! ") + msg + "\n")
    sys.stderr.flush()


def info(msg):
    sys.stderr.write(dim(msg) + "\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_config(path=None):
    path = path or CONFIG_PATH
    cfg = dict(DEFAULT_CONFIG)
    cfg["extra_headers"] = {}
    cfg["reasoning"] = {}
    cfg["extra_body"] = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                user = json.load(fh)
            if isinstance(user, dict):
                for key, value in user.items():
                    if key in DEFAULT_CONFIG:
                        cfg[key] = value
        except Exception as exc:
            warn("config %s: %s" % (path, exc))
    env = {
        "ASPI_API_KEY": ("api_key", str),
        "ASPI_API_BASE": ("api_base", str),
        "ASPI_MODEL": ("model", str),
        "ASPI_TLS_VERIFY": ("tls_verify", _as_bool),
        "ASPI_STREAM": ("stream", _as_bool),
    }
    for name, (key, conv) in env.items():
        raw = os.environ.get(name)
        if raw:
            cfg[key] = conv(raw)
    cfg["_path"] = path
    return cfg


def save_config(cfg):
    path = cfg.get("_path") or CONFIG_PATH
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    data = {}
    for key in DEFAULT_CONFIG:
        data[key] = cfg.get(key, DEFAULT_CONFIG[key])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def _tty_available():
    """True when a controlling terminal (/dev/tty) can be opened."""
    if os.name != "posix":
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        return False
    os.close(fd)
    return True


def find_priv_tool():
    """Return (name, path) of the privilege tool: doas first, then sudo."""
    for name in ("doas", "sudo"):
        path = shutil.which(name)
        if path:
            return name, path
    return None, None


def is_local_endpoint(base):
    base = (base or "").lower()
    for host in ("localhost", "127.0.0.1", "0.0.0.0", "[::1]", "::1"):
        if host in base:
            return True
    return False


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class LLMError(Exception):
    pass


def _ssl_context(verify):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_open(url, data=None, headers=None, timeout=60, verify=True, method=None):
    hdrs = {"User-Agent": "aspi/%s (SliTaz; python-%s)" % (VERSION, platform.python_version())}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=data,
        headers=hdrs,
        method=method or ("POST" if data is not None else "GET"),
    )
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(verify))


def _http_error_text(exc):
    try:
        raw = exc.read()
    except Exception:
        return ""
    text = raw.decode("utf-8", "replace").strip()
    return text[:4000]


# --------------------------------------------------------------------------
# LLM (OpenAI compatible /chat/completions)
# --------------------------------------------------------------------------


def _try_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _iter_sse(resp):
    """Yield JSON objects from an SSE stream.

    Comment lines (": OPENROUTER PROCESSING"), blank lines, "event:"/"id:"
    fields and "[DONE]" are skipped.  A data payload that is not valid JSON on
    its own (a multi-line event) is accumulated until it parses.
    """
    pending = None
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            if pending is not None:
                obj = _try_json(pending)
                pending = None
                if obj is not None:
                    yield obj
            continue
        if not line.startswith("data:"):
            continue                                  # comment / event / id / retry
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        if pending is not None:
            pending += "\n" + payload
            obj = _try_json(pending)
            if obj is not None:
                pending = None
                yield obj
            continue
        obj = _try_json(payload)
        if obj is not None:
            yield obj
        else:
            pending = payload
    if pending is not None:
        obj = _try_json(pending)
        if obj is not None:
            yield obj


def _load_json(text):
    try:
        return json.loads(text)
    except ValueError as exc:
        snippet = " ".join(text.split())[:200]
        raise LLMError("invalid JSON from provider (%s): %s" % (exc, snippet or "<empty body>"))


def _peek_body(resp):
    """Look at the start of a streaming response to tell SSE from plain JSON.

    OpenRouter (and others) send SSE comment lines such as
    ': OPENROUTER PROCESSING' while a model is queued.  Those must be skipped,
    not mistaken for a plain JSON body.

    Returns ("sse", [data lines to replay]) or ("json", [body text]).
    """
    replay = []
    while True:
        raw = resp.readline()
        if not raw:
            return "eof", replay
        line = raw.decode("utf-8", "replace").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith(("event:", "id:", "retry:")):
            replay.append(line)
            continue
        if line.startswith("data:"):
            replay.append(line)
            return "sse", replay
        # Not SSE: a provider that ignored stream=true sent a plain JSON body.
        text = (raw + resp.read()).decode("utf-8", "replace")
        return "json", [text]


def _set_read_timeout(resp, seconds):
    """Best effort: use a shorter socket timeout while waiting for stream data."""
    try:
        resp.fp.raw._sock.settimeout(seconds)
    except Exception:
        pass


def _normalize_message(msg):
    out = {"role": "assistant", "content": msg.get("content") or ""}
    if not isinstance(out["content"], str):
        out["content"] = json.dumps(out["content"], ensure_ascii=False)
    calls = msg.get("tool_calls") or []
    clean = []
    for idx, call in enumerate(calls):
        fn = call.get("function") or {}
        clean.append({
            "id": call.get("id") or "call_%d" % idx,
            "type": "function",
            "function": {
                "name": fn.get("name") or "",
                "arguments": fn.get("arguments") or "{}",
            },
        })
    if clean:
        out["tool_calls"] = clean
    return out


def _with_meta(msg, finish=None, reasoning_chars=0):
    """Attach non-API diagnostics (keys starting with '_') to a message."""
    if finish:
        msg["_finish_reason"] = finish
    if reasoning_chars:
        msg["_reasoning_chars"] = reasoning_chars
    return msg


def _consume_plain(obj, sink, on_reasoning=None):
    if not isinstance(obj, dict):
        raise LLMError("unexpected response: %r" % (obj,))
    if obj.get("error"):
        raise LLMError("provider error: %s" % json.dumps(obj["error"], ensure_ascii=False))
    choices = obj.get("choices") or []
    if not choices:
        raise LLMError("response has no choices: %s" % json.dumps(obj, ensure_ascii=False)[:600])
    choice = choices[0]
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
    if not isinstance(reasoning, str):
        reasoning = json.dumps(reasoning, ensure_ascii=False)
    if reasoning and on_reasoning:
        on_reasoning(reasoning)
    if text and sink:
        sink(text)
    return _with_meta(_normalize_message(msg), choice.get("finish_reason"), len(reasoning))


def _consume_stream(resp, sink, on_reasoning=None):
    content = []
    calls = {}
    finish = None
    reasoning_chars = 0
    for chunk in _iter_sse(resp):
        if chunk.get("error"):
            raise LLMError("provider error: %s" % json.dumps(chunk["error"], ensure_ascii=False))
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                content.append(piece)
                if sink:
                    sink(piece)
            # OpenRouter uses "reasoning"; some providers use "reasoning_content".
            for key in ("reasoning", "reasoning_content"):
                thought = delta.get(key)
                if not thought:
                    continue
                if isinstance(thought, str):
                    reasoning_chars += len(thought)
                    if on_reasoning:
                        on_reasoning(thought)
                else:
                    reasoning_chars += len(json.dumps(thought, ensure_ascii=False))
            for call in delta.get("tool_calls") or []:
                idx = call.get("index", 0)
                slot = calls.setdefault(idx, {
                    "id": None,
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
    msg = {"role": "assistant", "content": "".join(content)}
    ordered = [calls[k] for k in sorted(calls)]
    if ordered:
        msg["tool_calls"] = ordered
    return _with_meta(_normalize_message(msg), finish, reasoning_chars)


def chat_completion(cfg, messages, tools, on_text=None, on_reasoning=None):
    """Call /chat/completions and return an assistant message dict."""
    base = (cfg.get("api_base") or "").rstrip("/")
    if not base:
        raise LLMError("api_base is empty")
    url = base + "/chat/completions"

    body = {
        "model": cfg.get("model"),
        "messages": messages,
        "temperature": cfg.get("temperature", 0.2),
        "max_tokens": int(cfg.get("max_tokens") or 4096),
    }
    # Provider-specific thinking controls.  reasoning (OpenRouter style)
    # takes precedence over reasoning_effort (OpenAI style).
    reasoning = cfg.get("reasoning")
    if isinstance(reasoning, dict) and reasoning:
        body["reasoning"] = reasoning
    else:
        effort = str(cfg.get("reasoning_effort") or "").strip()
        if effort:
            body["reasoning_effort"] = effort
    extra = cfg.get("extra_body")
    if isinstance(extra, dict):
        for key, value in extra.items():
            body[str(key)] = value
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if cfg.get("stream"):
        body["stream"] = True

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    key = (cfg.get("api_key") or "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key
    for name, value in (cfg.get("extra_headers") or {}).items():
        headers[name] = str(value)

    printed = [0]

    def sink(piece):
        printed[0] += len(piece)
        if on_text:
            on_text(piece)

    attempt = 0
    while True:
        attempt += 1
        try:
            resp = http_open(
                url,
                data=data,
                headers=headers,
                timeout=float(cfg.get("timeout") or 180),
                verify=_as_bool(cfg.get("tls_verify", True)),
            )
            try:
                if not cfg.get("stream"):
                    return _consume_plain(_load_json(resp.read().decode("utf-8", "replace")),
                                          sink, on_reasoning)
                idle = float(cfg.get("stream_idle_timeout") or 0)
                if idle > 0:
                    _set_read_timeout(resp, idle)
                # Streaming: a few providers ignore stream=true and send plain JSON,
                # and some send SSE comment keep-alives before the first event.
                kind, lines = _peek_body(resp)
                if kind == "sse":
                    return _consume_stream(_chain_lines(lines, resp), sink, on_reasoning)
                if kind == "json":
                    return _consume_plain(_load_json(lines[0]), sink, on_reasoning)
                raise LLMError("empty response body (only SSE keep-alive comments arrived)")
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        except (socket.timeout, TimeoutError) as exc:
            idle = float(cfg.get("stream_idle_timeout") or 0)
            if attempt < 2 and printed[0] == 0:
                info("no data for %ss, retrying (%d/2)..." % (idle or "?", attempt))
                continue
            raise LLMError(
                "no data from the provider for %s seconds (%s).\n"
                "The model may be overloaded or queued; try again, raise "
                "\"stream_idle_timeout\" in the config, or pick another model." % (idle or "?", exc)
            )
        except urllib.error.HTTPError as exc:
            detail = _http_error_text(exc)
            if exc.code in (429, 500, 502, 503, 504) and attempt < 3 and printed[0] == 0:
                info("HTTP %d, retrying (%d/3)..." % (exc.code, attempt))
                time.sleep(1.5 * attempt)
                continue
            raise LLMError(_explain_http(exc.code, detail, url))
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if attempt < 3 and printed[0] == 0:
                info("connection error (%s), retrying (%d/3)..." % (reason, attempt))
                time.sleep(1.5 * attempt)
                continue
            raise LLMError(
                "cannot reach %s: %s\n"
                "Hint: check api_base, the network, and 'tazpkg install ca-certificates'." % (url, reason)
            )
        except ssl.SSLError as exc:
            raise LLMError(
                "TLS error: %s\nHint: tazpkg install ca-certificates, or set \"tls_verify\": false." % exc
            )
        except ValueError as exc:
            raise LLMError("invalid JSON from provider: %s" % exc)


def _chain_lines(lines, resp):
    """Re-inject the peeked SSE line(s) in front of the remaining stream."""
    for line in lines:
        yield _FakeLine(line)
    for raw in resp:
        yield raw


class _FakeLine(object):
    def __init__(self, text):
        self._text = text

    def decode(self, encoding="utf-8", errors="replace"):
        return self._text


def _explain_http(code, detail, url):
    hints = {
        401: "API key rejected. Set api_key in ~/.config/aspi/config.json or ASPI_API_KEY.",
        403: "Access forbidden. Check the key's permissions / the model name.",
        404: "Not found. api_base should end in /v1 and the model must exist.",
        429: "Rate limit or quota exceeded. Wait a little or use another model.",
    }
    text = "HTTP %d from %s" % (code, url)
    if code in hints:
        text += "\n" + hints[code]
    if detail:
        text += "\n" + detail
    return text


# --------------------------------------------------------------------------
# HTML helpers (web_fetch / web_search)
# --------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    SKIP = ("script", "style", "noscript", "svg", "head", "template")
    BLOCK = ("p", "br", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4",
             "h5", "h6", "section", "article", "pre", "blockquote", "ul", "ol",
             "table", "form", "header", "footer", "nav")

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.parts = []
        self.title = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title.append(data)
            return
        self.parts.append(data)

    def text(self):
        raw = "".join(self.parts)
        lines = []
        for line in raw.splitlines():
            line = re.sub(r"[ \t\u00a0]+", " ", line).strip()
            lines.append(line)
        out = []
        blank = 0
        for line in lines:
            if not line:
                blank += 1
                if blank > 1:
                    continue
            else:
                blank = 0
            out.append(line)
        return "\n".join(out).strip()


def html_to_text(markup):
    parser = _TextExtractor()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", markup)
    return parser.text()


def _clean_ddg_url(href):
    href = html.unescape(href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "uddg=" in href:
        query = urllib.parse.urlsplit(href).query
        values = urllib.parse.parse_qs(query).get("uddg")
        if values:
            return values[0]
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return ""


class _DuckParser(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.results = []
        self._cur = None
        self._field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "a" and ("result__a" in classes or "result-link" in classes):
            url = _clean_ddg_url(attrs.get("href") or "")
            if "duckduckgo.com" in url:
                url = ""
            self._cur = {"title": [], "url": url, "snippet": []}
            self.results.append(self._cur)
            self._field = "title"
        elif "result__snippet" in classes or "result-snippet" in classes:
            self._field = "snippet"
            if self._cur is None:
                self._cur = {"title": [], "url": "", "snippet": []}
                self.results.append(self._cur)

    def handle_endtag(self, tag):
        if tag in ("a", "td", "div", "span", "p"):
            self._field = None

    def handle_data(self, data):
        if self._cur is None or self._field is None:
            return
        self._cur[self._field].append(data)

    def clean(self):
        out = []
        seen = set()
        for item in self.results:
            title = re.sub(r"\s+", " ", "".join(item["title"])).strip()
            snippet = re.sub(r"\s+", " ", "".join(item["snippet"])).strip()
            url = item["url"]
            if not title or not url or url in seen:
                continue
            seen.add(url)
            out.append({"title": title, "url": url, "snippet": snippet})
        return out


def _duckduckgo(query, limit, timeout, verify):
    payload = urllib.parse.urlencode({"q": query, "kl": "wt-wt"}).encode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.8,ja;q=0.6",
        "Referer": "https://html.duckduckgo.com/",
    }
    bodies = []
    for endpoint in ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/"):
        try:
            resp = http_open(endpoint, data=payload, headers=headers, timeout=timeout, verify=verify)
            try:
                bodies.append(resp.read(1500000).decode("utf-8", "replace"))
            finally:
                resp.close()
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429, 503) and endpoint.endswith("html/"):
                continue
            raise
    if not bodies:
        return []
    parser = _DuckParser()
    try:
        parser.feed(bodies[0])
        parser.close()
    except Exception:
        return []
    return parser.clean()[:limit]


# --------------------------------------------------------------------------
# tool registry
# --------------------------------------------------------------------------

TOOLS = {}


def tool(name, description, parameters, plan_safe=False):
    def register(func):
        TOOLS[name] = {
            "name": name,
            "description": description,
            "parameters": parameters,
            "plan_safe": plan_safe,
            "handler": func,
        }
        return func
    return register


def _schema(props, required=None):
    return {"type": "object", "properties": props, "required": required or []}


PERM_RE = re.compile(
    r"(?i)(permission denied|operation not permitted|must be root|must be run as root|"
    r"are you root|only root|read-only file system|not permitted|access denied)"
)
DOAS_AUTH_RE = re.compile(
    r"(?i)(authentication required|password required|a password is required|"
    r"a terminal is required|no password was provided|no tty present)"
)


def explain_priv(rc, text, tool=None):
    """Add an actionable hint when doas/sudo (not the command) failed."""
    if rc == 0:
        return text
    out = text.rstrip()
    if tool is None:
        tool = "sudo" if re.search(r"(?i)\bsudo\b", out) else "doas"
    if re.search(r"(?i)(incorrect password|authentication failed|sorry, try again)", out):
        out += "\n\n[hint] %s rejected the password (wrong password, or a typo)." % tool
    elif re.search(r"(?i)(not in the sudoers file|not allowed to execute|no valid sudoers|"
                   r"sudo: .*sudoers)", out):
        out += (
            "\n\n[hint] sudo does not permit this user or command. Configure /etc/sudoers\n"
            "[hint] as root (use visudo), for example:\n"
            "[hint]   %wheel ALL=(ALL) ALL\n"
            "[hint]   (or add a line for your user: <user> ALL=(ALL) ALL)\n"
            "[hint]   id                       (the user must be in that group)\n"
            "[hint] The password itself was not the problem."
        )
    elif re.search(r"(?i)(operation not permitted|not permitted)", out):
        if tool == "sudo":
            out += (
                "\n\n[hint] sudo or the command was refused (not permitted). If sudo refused it,\n"
                "[hint] /etc/sudoers does not allow this user or command. Configure it as root\n"
                "[hint] with visudo, for example: %wheel ALL=(ALL) ALL\n"
                "[hint]   id                       (the user must be in that group)\n"
                "[hint] The password itself was not the problem."
            )
        else:
            out += (
                "\n\n[hint] doas or the command was refused (not permitted). If doas refused it,\n"
                "[hint] /etc/doas.conf does not allow this user or command. Check:\n"
                "[hint]   cat /etc/doas.conf        (e.g. 'permit persist :wheel')\n"
                "[hint]   id                       (the user must be in that group)\n"
                "[hint] The password itself was not the problem."
            )
    elif re.search(r"(?i)(a tty is required|a terminal is required|readpassphrase|"
                   r"not a tty|no tty present|must have a tty)", out):
        out += (
            "\n\n[hint] %s needs a terminal to ask for the password, but it had none.\n"
            "[hint] Run aspi interactively (python3 aspi.py) from a terminal." % tool
        )
    elif re.search(r"(?i)(must be owned by uid 0|setuid bit is set|not installed setuid|"
                   r"doas is not enabled|effective uid is not 0|with the 'nosuid' option)", out):
        if tool == "sudo":
            out += (
                "\n\n[hint] sudo is not working as setuid root. Check and reinstall it:\n"
                "[hint]   ls -l /usr/bin/sudo    (expect rws...)\n"
                "[hint]   tazpkg install sudo   (or: chmod u+s /usr/bin/sudo)"
            )
        else:
            out += (
                "\n\n[hint] doas is not working as setuid root. Reinstall it:\n"
                "[hint]   tazpkg install doas   (or: chmod u+s /usr/bin/doas)"
            )
    return out


def explain_doas(rc, text):
    """Backward-compatible wrapper for explain_priv()."""
    return explain_priv(rc, text)

PLAN_SAFE_CMDS = set("""
ls cat head tail grep egrep fgrep find wc file stat du df uname whoami id pwd date
free ps top sort uniq cut tr echo printf which type tazpkg apk python python2
python3 git diff md5sum sha1sum sha256sum lsblk lspci lsusb dmesg mount ifconfig
netstat ss tree less more env tazpkg-info ldd readlink realpath basename dirname
""".split())

BLOCK_META = (";", "&&", "||", "`", "$(", ">", "<", "\n")
ALLOWED_REDIRECTS = ("2>&1", "2>/dev/null", "1>/dev/null", ">/dev/null")


def clip(text, limit):
    limit = int(limit or 6000)
    if len(text) <= limit:
        return text
    head = int(limit * 0.65)
    tail = limit - head
    return "%s\n... [%d chars truncated] ...\n%s" % (text[:head], len(text) - limit, text[-tail:])


# --------------------------------------------------------------------------
# the agent
# --------------------------------------------------------------------------


class Agent(object):
    def __init__(self, cfg, mode="build"):
        self.cfg = cfg
        self.mode = mode
        self.workspace = os.getcwd()
        self.undo = []
        self.messages = [{"role": "system", "content": self.system_prompt()}]

    # -- prompt ------------------------------------------------------------

    def system_prompt(self):
        lines = [
            "You are aspi, a small command line coding agent.",
            "Host: %s (%s), Python %s." % (platform.platform(), platform.machine(), platform.python_version()),
            "Working directory: %s" % self.workspace,
            "Mode: %s" % self.mode.upper(),
            "",
            "Rules:",
            "- Inspect before you change: read files with read_file, list folders with list_dir.",
            "- Paths are relative to the working directory unless absolute. Prefer small, surgical edits.",
            "- run_command runs through /bin/sh. Set root=true only when the command really needs root",
            "  (installing packages, writing under /etc, starting services). It runs via doas when",
            "  installed, otherwise sudo; doas/sudo asks the user for a password when needed.",
            "  Never write doas or sudo inside command when root=true (aspi adds it itself), and",
            "  never guess or fabricate a password.",
            "- If a root command fails with a doas/sudo message such as 'Operation not permitted'",
            "  or 'not in the sudoers file', that tool's config does not permit it: report that",
            "  cause instead of saying there is no admin right, and do not retry the same command.",
            "- Keep output small: read ranges of big files, use grep/head/tail instead of dumping them.",
            "- Never invent file contents or command output. If you do not know, look.",
            "- After using tools, summarise briefly what changed.",
        ]
        if self.mode == "plan":
            lines += [
                "",
                "You are in PLAN mode: read-only. You can inspect the system, but you cannot write",
                "files and run_command only accepts simple read-only commands (ls, cat, grep, find...).",
                "Investigate, then present a concrete plan: files to touch, commands to run, risks.",
                "Do not pretend to have changed anything. The user switches to build mode with /build.",
            ]
        else:
            lines += [
                "",
                "You are in BUILD mode: you may modify files and run commands. Make the smallest",
                "change that solves the problem, then verify it cheaply (a quick command or a re-read).",
            ]
        language = (self.cfg.get("language") or "").strip()
        if language:
            lines.append("Answer in %s." % language)
        else:
            lines.append("Answer in the language the user writes in.")
        return "\n".join(lines)

    def refresh_prompt(self):
        self.messages[0] = {"role": "system", "content": self.system_prompt()}

    # -- tool plumbing -----------------------------------------------------

    def tool_specs(self):
        specs = []
        for name in TOOLS:
            item = TOOLS[name]
            if self.mode == "plan" and not item["plan_safe"]:
                continue
            specs.append({
                "type": "function",
                "function": {
                    "name": item["name"],
                    "description": item["description"],
                    "parameters": item["parameters"],
                },
            })
        return specs

    def resolve_path(self, path):
        path = os.path.expanduser(str(path or "").strip())
        if not path:
            raise ValueError("path is empty")
        if not os.path.isabs(path):
            path = os.path.join(self.workspace, path)
        path = os.path.abspath(path)
        if self.cfg.get("restrict_to_workspace"):
            root = os.path.abspath(self.workspace)
            if path != root and not path.startswith(root + os.sep):
                raise ValueError("path outside the workspace is blocked: %s" % path)
        return path

    def _remember(self, path):
        try:
            if os.path.isfile(path) and os.path.getsize(path) <= 256 * 1024:
                with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                    self.undo.append((path, fh.read()))
            else:
                self.undo.append((path, None))
            del self.undo[:-5]
        except Exception:
            pass

    def undo_last(self):
        if not self.undo:
            return "nothing to undo"
        path, content = self.undo.pop()
        if content is None:
            if os.path.exists(path):
                os.remove(path)
            return "removed %s" % path
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(content)
        return "restored %s" % path

    # -- tools -------------------------------------------------------------

    @tool(
        "read_file",
        "Read a text file. Returns numbered lines. Use offset/limit for big files.",
        _schema({
            "path": {"type": "string", "description": "file path"},
            "offset": {"type": "integer", "description": "first line (1-based), default 1"},
            "limit": {"type": "integer", "description": "max lines, default 400"},
        }, ["path"]),
        plan_safe=True,
    )
    def t_read_file(self, args):
        path = self.resolve_path(args.get("path"))
        offset = max(1, int(args.get("offset") or 1))
        limit = int(args.get("limit") or 400)
        limit = max(1, min(limit, 2000))
        if not os.path.exists(path):
            return "ERROR: no such file: %s" % path
        if os.path.isdir(path):
            return "ERROR: %s is a directory (use list_dir)" % path
        size = os.path.getsize(path)
        if size > 8 * 1024 * 1024:
            return "ERROR: %s is %d bytes; too large to read. Use run_command with head/tail/grep." % (path, size)
        out = []
        truncated = False
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            for number, line in enumerate(fh, 1):
                if number < offset:
                    continue
                if number >= offset + limit:
                    truncated = True
                    break
                out.append("%6d\t%s" % (number, line.rstrip("\r\n")))
        header = "%s (%d bytes)" % (path, size)
        if truncated:
            header += " [showing lines %d-%d]" % (offset, offset + len(out) - 1)
        if not out:
            return header + "\n(no lines in that range)"
        return header + "\n" + "\n".join(out)

    @tool(
        "write_file",
        "Create or overwrite a text file. Parent directories are created.",
        _schema({
            "path": {"type": "string", "description": "file path"},
            "content": {"type": "string", "description": "full new file content"},
        }, ["path", "content"]),
    )
    def t_write_file(self, args):
        path = self.resolve_path(args.get("path"))
        content = args.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        self._remember(path)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        return "wrote %s (%d bytes, %d lines)" % (path, len(content.encode("utf-8")), content.count("\n") + (0 if content.endswith("\n") else 1))

    @tool(
        "edit_file",
        "Replace an exact text block inside a file. old_string must match exactly once "
        "unless replace_all is true.",
        _schema({
            "path": {"type": "string", "description": "file path"},
            "old_string": {"type": "string", "description": "exact text to find"},
            "new_string": {"type": "string", "description": "replacement text"},
            "replace_all": {"type": "boolean", "description": "replace every occurrence"},
        }, ["path", "old_string", "new_string"]),
    )
    def t_edit_file(self, args):
        path = self.resolve_path(args.get("path"))
        old = args.get("old_string")
        new = args.get("new_string")
        replace_all = _as_bool(args.get("replace_all"))
        if old is None or new is None:
            return "ERROR: old_string and new_string are required"
        if old == "":
            return "ERROR: old_string must not be empty"
        if not os.path.isfile(path):
            return "ERROR: no such file: %s" % path
        with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            original = fh.read()
        count = original.count(old)
        if count == 0 and "\r\n" in original:
            # tolerate a model that sent LF-only text for a CRLF file
            lf = original.replace("\r\n", "\n")
            lf_old = old.replace("\r\n", "\n")
            lf_new = new.replace("\r\n", "\n")
            if lf.count(lf_old) > 0:
                replaced = lf.replace(lf_old, lf_new) if replace_all else lf.replace(lf_old, lf_new, 1)
                self._remember(path)
                with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                    fh.write(replaced.replace("\n", "\r\n"))
                return "edited %s (line endings normalised to CRLF)" % path
        if count == 0:
            return "ERROR: old_string not found in %s. Read the file again and copy the text exactly." % path
        if count > 1 and not replace_all:
            return ("ERROR: old_string matches %d places in %s. Add more context or set replace_all=true."
                    % (count, path))
        self._remember(path)
        replaced = original.replace(old, new) if replace_all else original.replace(old, new, 1)
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.write(replaced)
        return "edited %s (%d replacement%s)" % (path, count if replace_all else 1, "s" if replace_all and count > 1 else "")

    @tool(
        "list_dir",
        "List the entries of a directory (folders first, with sizes).",
        _schema({
            "path": {"type": "string", "description": "directory path, default '.'"},
        }),
        plan_safe=True,
    )
    def t_list_dir(self, args):
        path = self.resolve_path(args.get("path") or ".")
        if not os.path.isdir(path):
            return "ERROR: not a directory: %s" % path
        entries = []
        try:
            with os.scandir(path) as scan:
                for item in scan:
                    try:
                        is_dir = item.is_dir()
                        size = 0 if is_dir else item.stat().st_size
                    except OSError:
                        is_dir, size = False, 0
                    entries.append((is_dir, item.name, size))
        except OSError as exc:
            return "ERROR: %s" % exc
        entries.sort(key=lambda e: (not e[0], e[1].lower()))
        lines = [path if path.endswith(os.sep) else path + os.sep]
        for is_dir, name, size in entries[:300]:
            if is_dir:
                lines.append("  d          %s/" % name)
            else:
                lines.append("  f %8d  %s" % (size, name))
        if len(entries) > 300:
            lines.append("  ... %d more entries" % (len(entries) - 300))
        if len(entries) == 0:
            lines.append("  (empty)")
        return "\n".join(lines)

    @tool(
        "run_command",
        "Run a shell command (/bin/sh -c). Returns exit code and combined output. "
        "Use root=true for commands that need root: they run through doas if "
        "available (otherwise sudo) and the user is asked for a password if needed.",
        _schema({
            "command": {"type": "string", "description": "shell command line"},
            "root": {"type": "boolean", "description": "run through doas/sudo (default false)"},
            "timeout": {"type": "integer", "description": "seconds, default 120"},
        }, ["command"]),
        plan_safe=True,
    )
    def t_run_command(self, args):
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return "ERROR: empty command"
        root = _as_bool(args.get("root"))
        timeout = int(args.get("timeout") or self.cfg.get("command_timeout") or 120)
        timeout = max(5, min(timeout, 1800))
        if self.mode == "plan":
            problem = self._plan_guard(cmd)
            if problem:
                return problem
            root = False
        rc, output = self._exec(cmd, root, timeout)
        body = clip(output.strip(), self.cfg.get("tool_output_limit"))
        prefix = ""
        if root:
            tool, _ = find_priv_tool()
            if tool:
                prefix = tool + " "
        header = "$ %s%s\n" % (prefix, cmd)
        return header + "(exit %d)\n%s" % (rc, body or "(no output)")

    def _plan_guard(self, cmd):
        probe = cmd
        for allowed in ALLOWED_REDIRECTS:
            probe = probe.replace(allowed, "")
        for meta in BLOCK_META:
            if meta in probe:
                return ("ERROR: plan mode allows only simple read-only commands "
                        "(found %r). Switch to build mode with /build." % meta)
        for stage in cmd.split("|"):
            stage = stage.strip()
            if not stage:
                continue
            name = os.path.basename(stage.split()[0])
            if name not in PLAN_SAFE_CMDS:
                return ("ERROR: '%s' is not on the plan-mode allowlist (%s). "
                        "Switch to build mode with /build." % (name, " ".join(sorted(PLAN_SAFE_CMDS))))
        return None

    def _exec(self, cmd, root, timeout):
        if root:
            return self._exec_root(cmd, timeout)
        rc, text = self._spawn(cmd, timeout, shell=True)
        if (self.cfg.get("auto_doas") and os.name == "posix" and rc != 0
                and PERM_RE.search(text)):
            tool, _ = find_priv_tool()
            label = tool or "doas/sudo"
            rc2, text2 = self._exec_root(cmd, timeout)
            if rc2 == 0 or not PERM_RE.search(text2):
                return rc2, "[retried with %s]\n%s" % (label, text2)
            # doas/sudo did not get it done either: show both sides so the real
            # cause (doas.conf/sudoers rule, password, tty) reaches the model.
            return rc, ("[without root, exit %d]\n%s\n[retried with %s, exit %d]\n%s"
                        % (rc, text, label, rc2, text2))
        return rc, text

    def _exec_root(self, cmd, timeout):
        if os.name != "posix":
            return 127, ("ERROR: root execution needs doas or sudo and a POSIX system.\n"
                         "(you are running on %s)" % platform.system())
        tool, path = find_priv_tool()
        if not tool:
            return 127, (
                "ERROR: neither doas nor sudo was found.\n"
                "  SliTaz setup (either one):\n"
                "    tazpkg install doas   # then: echo 'permit persist :wheel' > /etc/doas.conf\n"
                "    tazpkg install sudo   # then configure /etc/sudoers with visudo\n"
                "(use :users instead of :wheel if your account is not in the wheel group)"
            )
        rc, text = self._spawn([path, "-n", "sh", "-c", cmd], timeout)
        if rc == 0 or not DOAS_AUTH_RE.search(text):
            return rc, explain_priv(rc, text, tool)
        # A password is needed.  Neither doas nor sudo reads it from our
        # stdin pipe; they open /dev/tty themselves, so the child must keep
        # the controlling terminal and stay in the foreground process group
        # (no setsid).  This also means aspi never sees or stores the password.
        if not _tty_available():
            return 126, (
                "ERROR: %s needs a password, but aspi has no terminal on stdin.\n"
                "Run aspi interactively (python3 aspi.py) from a terminal so %s can ask you.\n"
                "(%s reads the password from /dev/tty and requires a terminal.)"
                % (tool, tool, tool)
            )
        rc, text = self._spawn([path, "sh", "-c", cmd], timeout,
                               inherit_stdin=True, new_session=False)
        return rc, explain_priv(rc, text, tool)

    def doas_check(self):
        """Diagnostics for the /doas command (doas and sudo)."""
        if os.name != "posix":
            return "doas/sudo diagnostics need a POSIX system (this is %s)." % platform.system()
        script = (
            "echo '--- privilege tools'\n"
            "for t in doas sudo; do\n"
            "  p=$(command -v \"$t\" 2>/dev/null || true)\n"
            "  if [ -n \"$p\" ]; then echo \"$t: $p\"; ls -l \"$p\"; else echo \"$t: NOT FOUND\"; fi\n"
            "done\n"
            "echo \"user: $(id)\"\n"
            "echo '--- doas -n true'\n"
            "if command -v doas >/dev/null 2>&1; then doas -n true 2>&1; echo \"exit=$?\"; else echo 'not installed'; fi\n"
            "echo '--- /etc/doas.conf'\n"
            "cat /etc/doas.conf 2>&1\n"
            "echo '--- sudo -n true'\n"
            "if command -v sudo >/dev/null 2>&1; then sudo -n true 2>&1; echo \"exit=$?\"; else echo 'not installed'; fi\n"
            "echo '--- sudo -n -l'\n"
            "if command -v sudo >/dev/null 2>&1; then sudo -n -l 2>&1; echo \"exit=$?\"; else echo 'not installed'; fi\n"
            "echo '--- /etc/sudoers'\n"
            "ls -l /etc/sudoers 2>&1\n"
        )
        rc, text = self._spawn(script, 15, shell=True, new_session=False)
        return text.rstrip()

    def _spawn(self, argv, timeout, shell=False, stdin_data=None,
               inherit_stdin=False, new_session=True):
        """Run a command and return (returncode, combined output).

        new_session=True detaches the child from the controlling terminal
        (setsid on POSIX) so a timeout can kill the whole process group.
        Pass new_session=False when the child has to talk to /dev/tty,
        such as the interactive doas/sudo password prompt.
        """
        kwargs = {}
        if new_session and os.name == "posix":
            kwargs["start_new_session"] = True
        stdin = None if inherit_stdin else subprocess.PIPE
        try:
            proc = subprocess.Popen(
                argv,
                shell=shell,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **kwargs
            )
        except OSError as exc:
            return 127, "ERROR: cannot start command: %s" % exc
        timed_out = False
        try:
            raw, _ = proc.communicate(stdin_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill(proc, group=new_session)
            try:
                raw, _ = proc.communicate(timeout=5)
            except Exception:
                raw = b""
        except KeyboardInterrupt:
            self._kill(proc, group=new_session)
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            raise
        text = (raw or b"").decode("utf-8", "replace")
        if timed_out:
            return 124, text + "\n[timeout after %ss]" % timeout
        return proc.returncode, text

    @staticmethod
    def _kill(proc, group=True):
        try:
            if group and os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    @tool(
        "web_fetch",
        "Download a web page and return it as plain text.",
        _schema({
            "url": {"type": "string", "description": "http(s) URL"},
            "max_chars": {"type": "integer", "description": "default 8000"},
        }, ["url"]),
        plan_safe=True,
    )
    def t_web_fetch(self, args):
        url = str(args.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return "ERROR: url must start with http:// or https://"
        limit = int(args.get("max_chars") or self.cfg.get("web_fetch_chars") or 8000)
        limit = max(500, min(limit, 40000))
        try:
            resp = http_open(url, headers={"Accept": "text/html,text/plain,*/*"}, timeout=30,
                             verify=_as_bool(self.cfg.get("tls_verify", True)))
            try:
                charset = resp.headers.get_content_charset() or "utf-8"
                raw = resp.read(1200000)
                status = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", "")
            finally:
                resp.close()
        except urllib.error.HTTPError as exc:
            return "ERROR: HTTP %d for %s" % (exc.code, url)
        except Exception as exc:
            return "ERROR: %s: %s" % (type(exc).__name__, exc)
        body = raw.decode(charset, "replace")
        if "html" in ctype.lower() or body.lstrip().lower().startswith(("<!doctype", "<html")):
            body = html_to_text(body)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        header = "GET %s -> HTTP %s\n" % (url, status)
        if not body:
            return header + "(no text content)"
        return header + clip(body, limit)

    @tool(
        "web_search",
        "Search the web with DuckDuckGo and return titles, URLs and snippets.",
        _schema({
            "query": {"type": "string", "description": "search query"},
            "max_results": {"type": "integer", "description": "default 5"},
        }, ["query"]),
        plan_safe=True,
    )
    def t_web_search(self, args):
        query = str(args.get("query") or "").strip()
        if not query:
            return "ERROR: empty query"
        limit = int(args.get("max_results") or self.cfg.get("web_search_results") or 5)
        limit = max(1, min(limit, 15))
        try:
            results = _duckduckgo(query, limit, 30, _as_bool(self.cfg.get("tls_verify", True)))
        except Exception as exc:
            return "ERROR: search failed: %s: %s" % (type(exc).__name__, exc)
        if not results:
            return ("No results for %r. DuckDuckGo may be rate limiting; try again "
                    "or use web_fetch on a known URL." % query)
        lines = ["DuckDuckGo: %s" % query]
        for idx, item in enumerate(results, 1):
            lines.append("")
            lines.append("%d. %s" % (idx, item["title"]))
            lines.append("   %s" % item["url"])
            if item["snippet"]:
                lines.append("   %s" % item["snippet"])
        return "\n".join(lines)

    # -- execution ---------------------------------------------------------

    def execute(self, call):
        name = (call.get("function") or {}).get("name") or ""
        raw = (call.get("function") or {}).get("arguments") or "{}"
        try:
            args = json.loads(raw) if raw.strip() else {}
        except ValueError as exc:
            return "ERROR: arguments are not valid JSON (%s): %s" % (exc, raw[:400])
        if not isinstance(args, dict):
            return "ERROR: arguments must be a JSON object"
        item = TOOLS.get(name)
        if item is None:
            return "ERROR: unknown tool %r. Available: %s" % (name, ", ".join(self.allowed_names()))
        if self.mode == "plan" and not item["plan_safe"]:
            return ("ERROR: %r is disabled in plan mode. Switch to build mode (/build) first." % name)
        try:
            return item["handler"](self, args)
        except KeyboardInterrupt:
            return "ERROR: interrupted by the user"
        except Exception as exc:
            return "ERROR: %s: %s" % (type(exc).__name__, exc)

    def allowed_names(self):
        names = []
        for name, item in TOOLS.items():
            if self.mode == "plan" and not item["plan_safe"]:
                continue
            names.append(name)
        return names

    # -- conversation ------------------------------------------------------

    def trim(self):
        msgs = self.messages
        if len(msgs) <= 2:
            return
        limit = int(self.cfg.get("history_limit") or 20)
        users = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
        if len(users) > limit:
            del msgs[1:users[len(users) - limit]]
        budget = int(self.cfg.get("max_context_chars") or 60000)

        def size():
            total = 0
            for m in msgs:
                total += len(m.get("content") or "")
                for call in m.get("tool_calls") or []:
                    total += len((call.get("function") or {}).get("arguments") or "")
            return total

        while size() > budget:
            users = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
            if len(users) < 2:
                break
            del msgs[1:users[1]]

    def run_turn(self, text):
        self.messages.append({"role": "user", "content": text})
        self.trim()
        # Everything from this index on belongs to the current turn and is
        # rolled back together if an LLM call fails or is interrupted, so
        # the history never keeps an assistant tool_call without its result.
        mark = len(self.messages) - 1
        max_steps = int(self.cfg.get("max_steps") or 24)
        show_reasoning = _as_bool(self.cfg.get("show_reasoning"))
        markdown = _as_bool(self.cfg.get("markdown", True))
        for step in range(1, max_steps + 1):
            printed = [False]
            inline_reasoning = [False]
            noticed = [False]

            def raw_write(s):
                sys.stdout.write(s)
                sys.stdout.flush()

            md = MarkdownTerm(raw_write)
            md.enabled = markdown

            def on_reasoning(piece):
                if printed[0]:
                    return
                if show_reasoning and piece:
                    raw_write(dim(piece))
                    inline_reasoning[0] = True
                elif not noticed[0]:
                    raw_write(dim("  (thinking...)\n"))
                noticed[0] = True

            def on_text(piece):
                if inline_reasoning[0] and not printed[0]:
                    raw_write("\n")
                printed[0] = True
                md.feed(piece)

            def end_line():
                md.close()
                if printed[0] or inline_reasoning[0]:
                    raw_write("\n")

            try:
                reply = chat_completion(self.cfg, self.messages, self.tool_specs(),
                                        on_text, on_reasoning)
            except KeyboardInterrupt:
                end_line()
                warn("interrupted; the partial answer was dropped")
                del self.messages[mark:]
                return
            except LLMError as exc:
                end_line()
                warn(str(exc))
                del self.messages[mark:]
                return
            end_line()

            calls = reply.get("tool_calls") or []
            message = {"role": "assistant", "content": reply.get("content") or ""}
            if calls:
                message["tool_calls"] = calls
            self.messages.append(message)

            if not calls:
                self._report_finish(reply)
                return

            for call in calls:
                self._show_call(call)
                result = self.execute(call)
                self._show_result(result)
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or "call_0",
                    "content": clip(result, self.cfg.get("tool_output_limit")),
                })
        warn("stopped after %d steps (raise max_steps in the config if needed)" % max_steps)

    def _report_finish(self, reply):
        """Explain an empty or cut-off final answer instead of ending silently."""
        finish = reply.get("_finish_reason") or "?"
        reasons = int(reply.get("_reasoning_chars") or 0)
        content = (reply.get("content") or "").strip()
        max_tokens = self.cfg.get("max_tokens")
        if content:
            if finish == "length":
                warn("the answer was cut off at max_tokens=%s. "
                     "Raise it with: /config max_tokens 8192" % max_tokens)
            return
        if finish == "length":
            warn("the model used the whole output budget (max_tokens=%s) before writing an answer%s.\n"
                 "  Raise it, e.g. /config max_tokens 8192 (a reasoning model thinks inside this budget)."
                 % (max_tokens, " [reasoning %d chars]" % reasons if reasons else ""))
        elif finish == "error":
            warn("the provider ended the stream with an error before an answer arrived.\n"
                 "  Try again, or switch models (/model ...).")
        elif reasons:
            warn("the model returned only thinking (%d chars) and no answer.\n"
                 "  Raise max_tokens (/config max_tokens 8192) or switch models." % reasons)
        else:
            warn("the model returned an empty answer (finish_reason=%s).\n"
                 "  Try again, or switch models (/model ...)." % finish)

    @staticmethod
    def _show_call(call):
        fn = call.get("function") or {}
        name = fn.get("name") or "?"
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {}
        if isinstance(args, dict):
            bits = []
            for key, value in args.items():
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                text = text.replace("\n", "\\n")
                if len(text) > 60:
                    text = text[:57] + "..."
                bits.append("%s=%r" % (key, text))
            pretty = ", ".join(bits)
        else:
            pretty = str(args)
        sys.stdout.write(cyan("  -> %s(%s)\n" % (name, pretty)))
        sys.stdout.flush()

    @staticmethod
    def _show_result(result):
        first = result.strip().splitlines()
        head = first[0] if first else ""
        bad = head.startswith("ERROR")
        mark = red("  !  ") if bad else green("  ok ")
        if len(head) > 160:
            head = head[:157] + "..."
        extra = ""
        if len(first) > 1 and not bad:
            extra = dim(" (%d lines)" % len(first))
        sys.stdout.write(mark + dim(head) + extra + "\n")
        sys.stdout.flush()


# --------------------------------------------------------------------------
# interactive shell
# --------------------------------------------------------------------------

HELP = """\
commands
  /help              this text
  /plan  /build      switch mode (plan = read-only, build = can edit)
  /mode              show the current mode
  /tools             list the tools available in this mode
  /model [name]      show or change the model for this session
  /models            list models offered by the endpoint
  /config [k v]      show the config, or set one key (saved to disk)
  /clear             forget the conversation
  /undo              revert the last write_file / edit_file
  /doas              diagnose doas/sudo (paths, setuid, id, configs, non-interactive tests)
  /exit              quit (also /quit or Ctrl-D)

tips
  * a line ending with \\ continues on the next line
  * Ctrl-C aborts the running answer, not the agent
  * plan mode blocks writes; run_command only allows read-only tools
  * answers are rendered as markdown with colour; /config markdown false shows raw text
"""


def setup_readline():
    if not HAVE_READLINE:
        return
    try:
        if os.path.exists(HISTORY_PATH):
            readline.read_history_file(HISTORY_PATH)
        readline.set_history_length(500)
        readline.parse_and_bind("set editing-mode emacs")
    except Exception:
        pass


def save_history():
    if not HAVE_READLINE:
        return
    try:
        folder = os.path.dirname(HISTORY_PATH)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        readline.write_history_file(HISTORY_PATH)
    except Exception:
        pass


def _readline_prompt(text):
    """Make ANSI colour codes invisible to readline's width calculation."""
    if _RL_GNU:
        return _ANSI_RE.sub(lambda m: "\001" + m.group(0) + "\002", text)
    # Without GNU-style markers, coloured prompts can confuse line editing.
    return _ANSI_RE.sub("", text)


def read_input(prompt):
    if not HAVE_READLINE and sys.stdout.isatty():
        sys.stdout.write(prompt)
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise EOFError()
        return line.rstrip("\n")
    if HAVE_READLINE:
        prompt = _readline_prompt(prompt)
    return input(prompt)


def read_multiline(prompt):
    line = read_input(prompt)
    while line.endswith("\\"):
        more = read_input("... ")
        line = line[:-1] + "\n" + more
    return line


def print_config(cfg):
    print(dim("config: %s" % cfg.get("_path")))
    for key in DEFAULT_CONFIG:
        value = cfg.get(key)
        if key == "api_key" and value:
            value = value[:6] + "..." + value[-4:] if len(value) > 12 else "***"
        print("  %-20s %s" % (key, value))


def cmd_models(cfg):
    base = (cfg.get("api_base") or "").rstrip("/")
    headers = {"Accept": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    try:
        resp = http_open(base + "/models", headers=headers, timeout=30,
                         verify=_as_bool(cfg.get("tls_verify", True)))
        try:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        finally:
            resp.close()
    except Exception as exc:
        warn("cannot list models: %s" % exc)
        return
    items = data.get("data") if isinstance(data, dict) else None
    if not items:
        warn("endpoint returned no model list")
        return
    names = sorted(str(item.get("id")) for item in items if item.get("id"))
    for name in names:
        print("  " + name)
    print(dim("%d models" % len(names)))


def interactive(cfg, mode):
    agent = Agent(cfg, mode)
    setup_readline()
    print(bold("aspi %s" % VERSION) + dim("  python %s  %s" % (platform.python_version(), platform.system())))
    print(dim("model: %s  endpoint: %s" % (cfg.get("model"), cfg.get("api_base"))))
    print(dim("mode: %s   cwd: %s" % (agent.mode, agent.workspace)))
    print(dim("type /help for commands"))
    try:
        while True:
            prompt = (green("build> ") if agent.mode == "build" else yellow("plan > "))
            try:
                line = read_multiline(prompt)
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue
            text = line.strip()
            if not text:
                continue
            if text.startswith("/"):
                parts = text.split(None, 1)
                command = parts[0].lower()
                argument = parts[1].strip() if len(parts) > 1 else ""
                if command in ("/exit", "/quit", "/q"):
                    break
                elif command == "/help":
                    print(HELP)
                elif command == "/plan":
                    agent.mode = "plan"
                    agent.refresh_prompt()
                    print(yellow("plan mode: read-only"))
                elif command == "/build":
                    agent.mode = "build"
                    agent.refresh_prompt()
                    print(green("build mode: edits allowed"))
                elif command == "/mode":
                    print(agent.mode)
                elif command == "/tools":
                    for name in agent.allowed_names():
                        item = TOOLS[name]
                        print("  %-12s %s" % (name, dim(item["description"].split(".")[0])))
                elif command == "/model":
                    if argument:
                        cfg["model"] = argument
                        print(dim("model -> %s (this session only)" % argument))
                    else:
                        print(cfg.get("model"))
                elif command == "/models":
                    cmd_models(cfg)
                elif command == "/config":
                    if not argument:
                        print_config(cfg)
                    else:
                        bits = argument.split(None, 1)
                        if len(bits) < 2:
                            key = bits[0]
                            if key in cfg:
                                print("%s = %s" % (key, cfg.get(key)))
                            else:
                                warn("unknown key %r" % key)
                        else:
                            key, value = bits[0], bits[1]
                            if key not in DEFAULT_CONFIG:
                                warn("unknown key %r (known: %s)" % (key, ", ".join(DEFAULT_CONFIG)))
                            else:
                                default = DEFAULT_CONFIG[key]
                                if isinstance(default, bool):
                                    cfg[key] = _as_bool(value)
                                elif isinstance(default, int):
                                    cfg[key] = int(value)
                                elif isinstance(default, float):
                                    cfg[key] = float(value)
                                elif isinstance(default, dict):
                                    try:
                                        cfg[key] = json.loads(value)
                                    except ValueError as exc:
                                        warn("not valid JSON: %s" % exc)
                                        continue
                                else:
                                    cfg[key] = value
                                try:
                                    path = save_config(cfg)
                                    print(dim("saved %s to %s" % (key, path)))
                                except Exception as exc:
                                    warn("could not save: %s" % exc)
                elif command == "/clear":
                    agent.messages = [{"role": "system", "content": agent.system_prompt()}]
                    agent.undo = []
                    print(dim("conversation cleared"))
                elif command == "/undo":
                    print(agent.undo_last())
                elif command == "/doas":
                    print(agent.doas_check())
                else:
                    warn("unknown command %r (try /help)" % command)
                continue
            try:
                agent.run_turn(text)
            except KeyboardInterrupt:
                print()
            except Exception as exc:
                warn("unexpected error: %s: %s" % (type(exc).__name__, exc))
    except KeyboardInterrupt:
        print()
    finally:
        save_history()
    print(dim("bye"))


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def write_sample_config(path):
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    sample = {
        "api_base": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "temperature": 0.2,
        "max_tokens": 4096,
        "reasoning_effort": "",
        "reasoning": {},
        "extra_body": {},
        "show_reasoning": False,
        "markdown": True,
        "stream": True,
        "stream_idle_timeout": 120,
        "max_steps": 24,
        "max_context_chars": 60000,
        "history_limit": 20,
        "tool_output_limit": 6000,
        "tls_verify": True,
        "auto_doas": True,
        "restrict_to_workspace": False,
        "web_search_results": 5,
        "web_fetch_chars": 8000,
        "command_timeout": 120,
        "language": ""
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(sample, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="aspi",
        description="small stdlib-only coding agent for SliTaz",
    )
    parser.add_argument("-p", "--prompt", help="run one prompt and exit")
    parser.add_argument("-m", "--model", help="model name")
    parser.add_argument("--base", help="api base url, e.g. https://api.openai.com/v1")
    parser.add_argument("--plan", action="store_true", help="start in plan (read-only) mode")
    parser.add_argument("--no-stream", action="store_true", help="disable streaming")
    parser.add_argument("--config", help="config file path (default ~/.config/aspi/config.json)")
    parser.add_argument("--init", action="store_true", help="write a sample config and exit")
    parser.add_argument("--version", action="version", version="aspi " + VERSION)
    args = parser.parse_args(argv)

    if args.init:
        path = write_sample_config(args.config or CONFIG_PATH)
        print("wrote %s" % path)
        print("edit it and put your api_key in, then run: python3 aspi.py")
        return 0

    cfg = load_config(args.config)
    if args.model:
        cfg["model"] = args.model
    if args.base:
        cfg["api_base"] = args.base
    if args.no_stream:
        cfg["stream"] = False

    if not cfg.get("model"):
        warn("no model configured; run --init and edit %s" % cfg.get("_path"))
        return 2
    if not (cfg.get("api_key") or "").strip() and not is_local_endpoint(cfg.get("api_base")):
        warn("no api_key configured.")
        warn("  run: python3 aspi.py --init")
        warn("  then edit %s" % cfg.get("_path"))
        warn("  or export ASPI_API_KEY=sk-...")
        return 2

    mode = "plan" if args.plan else "build"

    if args.prompt:
        agent = Agent(cfg, mode)
        agent.run_turn(args.prompt)
        return 0

    if not sys.stdin.isatty():
        text = sys.stdin.read().strip()
        if not text:
            warn("no input on stdin")
            return 2
        agent = Agent(cfg, mode)
        agent.run_turn(text)
        return 0

    interactive(cfg, mode)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        sys.exit(130)
