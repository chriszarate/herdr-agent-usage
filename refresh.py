#!/usr/bin/env python3
"""Report each agent pane's model and subscription usage to herdr.

For every Claude, Codex, and Pi pane this sets two pane tokens, which the
sidebar renders as $model and $quota (see ui.sidebar.agents in config.toml):

    claude · fable · 15% 1d

The model comes from the agent's own session file. The quota is the weekly
limit that applies to that model: percent used and time until it resets.

Usage responses are cached in $TMPDIR/claude-quota.json and codex-quota.json
for a minute, so frequent runs make one request.
"""

import glob
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime

SOURCE = "chriszarate.agent-usage"
HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
HOME = os.path.expanduser("~")
TMP = os.environ.get("TMPDIR", "/tmp").rstrip("/")
STATE_DIR = os.environ.get("HERDR_PLUGIN_STATE_DIR") or tempfile.gettempdir()
CONFIG_DIR = os.environ.get("HERDR_PLUGIN_CONFIG_DIR", "")
QUOTA_MAX_AGE = 60
CODEX_LOOKBACK_DAYS = 30


# Session files -------------------------------------------------------------


def reversed_json_lines(path, needle):
    """Yield parsed lines containing needle, newest first.

    Transcripts grow to many megabytes and the model is near the end, so read
    a growing tail rather than the whole file. A later pass repeats the lines
    of an earlier one; callers stop at the first line they can use.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    for window in (256 * 1024, 8 * 1024 * 1024, size):
        window = min(window, size)
        try:
            with open(path, "rb") as handle:
                handle.seek(size - window)
                lines = handle.read().split(b"\n")
        except OSError:
            return
        # A partial read starts in the middle of a record.
        if window < size:
            lines = lines[1:]
        for line in reversed(lines):
            if needle not in line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue
        if window >= size:
            return


def newest(paths):
    best, best_mtime = None, -1.0
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def session_value(agent):
    session = agent.get("agent_session") or {}
    return session.get("kind"), session.get("value")


def claude_model(agent):
    """Return (provider, model id) for a Claude Code pane."""
    kind, value = session_value(agent)
    path = None
    if value and kind == "path":
        path = value
    elif value:
        path = newest(glob.glob(f"{HOME}/.claude/projects/*/{glob.escape(value)}.jsonl"))
    if not path:
        # Sessions that started before herdr's hook was installed carry no
        # ID. Fall back to the newest transcript for the directory.
        slug = re.sub(r"[^A-Za-z0-9]", "-", agent.get("cwd") or "")
        path = newest(glob.glob(f"{HOME}/.claude/projects/{glob.escape(slug)}/*.jsonl"))
    if not path:
        return None
    for record in reversed_json_lines(path, b'"model"'):
        if record.get("type") != "assistant":
            continue
        model = (record.get("message") or {}).get("model")
        if model and not model.startswith("<"):
            return "anthropic", model
    return None


def codex_session_cwds(paths):
    """Map rollout files to their working directory, cached between runs."""
    cache_path = os.path.join(STATE_DIR, "codex-cwds.json")
    try:
        with open(cache_path, encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError):
        cache = {}
    result, dirty = {}, False
    for path in paths:
        if path not in cache:
            try:
                with open(path, encoding="utf-8") as handle:
                    meta = json.loads(handle.readline())
                cache[path] = (meta.get("payload") or {}).get("cwd") or ""
            except (OSError, ValueError):
                cache[path] = ""
            dirty = True
        result[path] = cache[path]
    if dirty or len(cache) != len(result):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(cache_path + f".{os.getpid()}", "w", encoding="utf-8") as handle:
                json.dump(result, handle)
            os.replace(cache_path + f".{os.getpid()}", cache_path)
        except OSError:
            pass
    return result


_codex_recent = None


def codex_recent():
    global _codex_recent
    if _codex_recent is None:
        cutoff = time.time() - CODEX_LOOKBACK_DAYS * 86400
        paths = []
        for path in glob.glob(f"{HOME}/.codex/sessions/*/*/*/rollout-*.jsonl"):
            try:
                if os.path.getmtime(path) >= cutoff:
                    paths.append(path)
            except OSError:
                pass
        _codex_recent = codex_session_cwds(paths)
    return _codex_recent


def codex_model(agent):
    kind, value = session_value(agent)
    path = None
    if value and kind == "path":
        path = value
    elif value:
        path = newest(
            glob.glob(f"{HOME}/.codex/sessions/*/*/*/rollout-*{glob.escape(value)}.jsonl")
        )
    if not path:
        cwd = agent.get("cwd")
        path = newest(p for p, session_cwd in codex_recent().items() if session_cwd == cwd)
    if not path:
        return None
    for record in reversed_json_lines(path, b'"turn_context"'):
        if record.get("type") != "turn_context":
            continue
        model = (record.get("payload") or {}).get("model")
        if model:
            return "openai-codex", model
    return None


def pi_agent_dirs():
    dirs = [os.environ.get("PI_CODING_AGENT_DIR"), f"{HOME}/.pi/agent"]
    # Pi keeps sessions under whatever PI_CODING_AGENT_DIR the process was
    # started with, which this hook cannot see. List extra directories, one
    # per line, in the plugin config directory.
    try:
        with open(os.path.join(CONFIG_DIR, "pi-agent-dirs"), encoding="utf-8") as handle:
            dirs += [os.path.expanduser(line.strip()) for line in handle]
    except OSError:
        pass
    return [d for d in dirs if d]


def pi_session_model(agent):
    kind, value = session_value(agent)
    path = None
    if value and kind == "path":
        path = value
    else:
        cwd = agent.get("cwd") or ""
        slug = "--" + re.sub(r"[/\\:]", "-", cwd.strip("/")) + "--"
        pattern = f"*_{glob.escape(value)}.jsonl" if value else "*.jsonl"
        path = newest(
            match
            for root in pi_agent_dirs()
            for match in glob.glob(f"{glob.escape(root)}/sessions/{glob.escape(slug)}/{pattern}")
        )
    if not path:
        return None
    for record in reversed_json_lines(path, b'"model'):
        if record.get("type") == "model_change" and record.get("modelId"):
            return record.get("provider"), record["modelId"]
        message = record.get("message") or {}
        if record.get("type") == "message" and message.get("model"):
            return message.get("provider"), message["model"]
    return None


def pi_footer_model(agent):
    """Read the model from the right end of Pi's footer, the last screen line.

    Pi writes no session file until the first reply, and it keeps sessions
    under a PI_CODING_AGENT_DIR this hook cannot see. The footer is always
    there:

        0.0%/128k (auto)                    (anthropic) claude-fable-5-2 • high
    """
    screen = subprocess.run(
        [HERDR, "pane", "read", agent["pane_id"]], capture_output=True, text=True, timeout=10
    ).stdout
    lines = [line for line in screen.splitlines() if line.strip()]
    if not lines or "%/" not in lines[-1]:
        return None
    parts = re.split(r"\s{2,}", lines[-1].strip())
    if len(parts) < 2:
        return None
    match = re.match(r"(?:\(([^)]+)\)\s+)?(\S+)", parts[-1])
    if not match:
        return None
    return match.group(1), match.group(2)


def pi_model(agent):
    footer = pi_footer_model(agent)
    session = pi_session_model(agent)
    if not footer:
        return session
    provider, model = footer
    # The footer names the provider only when two providers offer the model.
    if not provider and session and session[1] == model:
        provider = session[0]
    if not provider:
        provider = (
            "anthropic" if model.startswith("claude")
            else "openai-codex" if model.startswith("gpt")
            else None
        )
    return provider, model


MODEL_READERS = {"claude": claude_model, "codex": codex_model, "pi": pi_model}


def short_model(model):
    """claude-fable-5-2 -> fable, gpt-6-astra -> 6-astra."""
    name = model.rsplit("/", 1)[-1]
    name = re.sub(r"\[.*\]$", "", name)
    if name.startswith("claude-"):
        name = re.sub(r"(-\d+)+$", "", name[len("claude-"):])
        name = re.sub(r"^(\d+-)+", "", name)
    elif name.startswith("gpt-"):
        name = name[len("gpt-"):]
    return name[:24]


# Quota ---------------------------------------------------------------------


def fresh(path):
    try:
        return time.time() - os.path.getmtime(path) <= QUOTA_MAX_AGE
    except OSError:
        return False


def write_cache(path, payload):
    scratch = f"{path}.{os.getpid()}"
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(scratch, path)


def read_cache(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def fetch_claude(path):
    # The token goes from the keychain to the request header and nowhere else.
    secret = subprocess.run(
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        capture_output=True, text=True, timeout=4,
    ).stdout
    token = (json.loads(secret).get("claudeAiOauth") or {}).get("accessToken")
    if not token:
        return
    request = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"},
    )
    with urllib.request.urlopen(request, timeout=4) as response:
        payload = json.load(response)
    if "limits" in payload:
        write_cache(path, payload)


def fetch_codex(path):
    # `codex app-server` is the JSON-RPC interface the Codex CLI itself uses.
    server = subprocess.Popen(
        ["codex", "app-server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True,
    )

    def send(message):
        server.stdin.write(json.dumps(message) + "\n")
        server.stdin.flush()

    def give_up(*_):
        raise TimeoutError

    signal.signal(signal.SIGALRM, give_up)
    signal.alarm(4)
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "agent-usage", "title": "agent-usage",
                                        "version": "1.0.0"}}})
        for line in server.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == 1:
                send({"jsonrpc": "2.0", "method": "initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read",
                      "params": {}})
            elif message.get("id") == 2:
                result = message.get("result") or {}
                if "rateLimits" in result:
                    write_cache(path, result)
                return
    finally:
        signal.alarm(0)
        server.kill()


def usage(name, fetch):
    """Return the cached usage response, refreshing it when it is stale.

    A failed request leaves the last good response in place.
    """
    path = f"{TMP}/{name}-quota.json"
    if not fresh(path):
        try:
            fetch(path)
        except Exception:
            pass
    return read_cache(path)


def until(epoch):
    if epoch is None:
        return ""
    seconds = epoch - time.time()
    if seconds <= 0:
        return " now"
    if seconds < 3600:
        return f" {int(seconds // 60)}m"
    if seconds < 86400:
        return f" {int(seconds // 3600)}h"
    return f" {int(seconds // 86400)}d"


def claude_quota(data, model):
    """The weekly limit scoped to this model, else the weekly limit for all."""
    limits = (data or {}).get("limits") or []

    def scoped_name(limit):
        return ((((limit.get("scope") or {}).get("model")) or {}).get("display_name") or "").lower()

    limit = next((l for l in limits if scoped_name(l) and scoped_name(l) in model.lower()), None)
    limit = limit or next((l for l in limits if l.get("kind") == "weekly_all"), None)
    if not limit or limit.get("percent") is None:
        return None
    reset = limit.get("resets_at")
    epoch = datetime.fromisoformat(reset).timestamp() if reset else None
    return f"{round(limit['percent'])}%{until(epoch)}"


def codex_quota(data):
    """The longest window, which is the weekly one."""
    limits = (data or {}).get("rateLimits") or {}
    windows = [w for w in (limits.get("primary"), limits.get("secondary")) if w]
    if not windows:
        return None
    window = max(windows, key=lambda w: w.get("windowDurationMins") or 0)
    if window.get("usedPercent") is None:
        return None
    return f"{round(window['usedPercent'])}%{until(window.get('resetsAt'))}"


_usage = {}


def quota(provider, model):
    # Pi can run on either subscription, so the provider picks the quota, not
    # the agent.
    if provider == "anthropic":
        if "claude" not in _usage:
            _usage["claude"] = usage("claude", fetch_claude)
        return claude_quota(_usage["claude"], model)
    if provider == "openai-codex":
        if "codex" not in _usage:
            _usage["codex"] = usage("codex", fetch_codex)
        return codex_quota(_usage["codex"])
    return None


# herdr -----------------------------------------------------------------------


def main():
    listing = subprocess.run([HERDR, "agent", "list"], capture_output=True, text=True, timeout=10)
    agents = json.loads(listing.stdout)["result"]["agents"]

    for agent in agents:
        reader = MODEL_READERS.get(agent.get("agent"))
        if not reader:
            continue
        try:
            found = reader(agent)
        except Exception:
            found = None
        wanted = {"model": None, "quota": None}
        if found:
            provider, model = found
            wanted["model"] = short_model(model)
            try:
                wanted["quota"] = quota(provider, model)
            except Exception:
                pass

        current = agent.get("tokens") or {}
        command = [HERDR, "pane", "report-metadata", agent["pane_id"], "--source", SOURCE]
        for name, value in wanted.items():
            if value and current.get(name) != value:
                command += ["--token", f"{name}={value}"]
            elif not value and name in current:
                command += ["--clear-token", name]
        if len(command) > 6:
            subprocess.run(command, capture_output=True, timeout=10)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"agent-usage: {error}", file=sys.stderr)
        sys.exit(1)
