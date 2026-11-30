"""Consent-scoped model calls. A model key grants inference, never app access.

Providers
- anthropic   Claude API (key in Keychain)
- bedrock     AWS Bedrock Converse API with a Bedrock API key (bearer token) and region
- openai      OpenAI API
- claude_code Your signed-in Claude Code CLI (`claude -p`), tools disabled, run in an empty folder
- codex_cli   Your signed-in Codex CLI (`codex exec`), read-only sandbox, run in an empty folder
- ollama      Ollama on this Mac
- private     Your own OpenAI-compatible server (LM Studio, llama.cpp, vLLM…), on this Mac or remote

Data leaves the Mac only for hosted providers, and only for sources the user allowed. Ollama and a
private server on localhost are local: no consent needed.
"""
import json
import workflow_usage
from functools import partial
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import queue
import threading
import urllib.error
import urllib.parse
import urllib.request

PROVIDERS = ('anthropic', 'bedrock', 'openai', 'claude_code', 'codex_cli', 'ollama', 'private')
HOSTED = {'anthropic', 'bedrock', 'openai', 'claude_code', 'codex_cli'}
LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')
REPLY_TIMEOUT = 20


class ReplyTimeout(ValueError):
    def __init__(self):
        super().__init__('That took too long. Nothing was changed. Your reply is still here. Try Send again.')


def quick_reply(config, system, data):
    """Hard wall-clock bound, including provider startup and credential lookup.

    The worker only interprets copied data. It never receives a database connection,
    so a late model response cannot apply a change after we have reported a timeout.
    """
    result = queue.Queue(maxsize=1)
    config, data = json.loads(json.dumps([config, data]))
    def run():
        try:
            result.put((complete(config, system, data, 'chat', interactive=True, workflow="notification reply"), None))
        except Exception as exc:
            result.put((None, exc))
    threading.Thread(target=run, daemon=True, name='paco-reply-model').start()
    try:
        value, error = result.get(timeout=REPLY_TIMEOUT)
    except queue.Empty:
        raise ReplyTimeout() from None
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        raise ReplyTimeout() from None
    if error:
        raise error
    return value


def secret(provider):
    try:
        import keyring
        key = keyring.get_password("paco.model", provider)
    except ImportError:
        key = None
    if not key:
        raise ValueError("Save your API key in Paco settings first (requires keyring).")
    return key


def validate_endpoint(value):
    parsed = urllib.parse.urlsplit(str(value).strip())
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Enter a private model URL without credentials or query parameters')
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in LOCAL_HOSTS):
        raise ValueError('Use HTTPS for a remote model, or HTTP for localhost')
    return str(value).strip().rstrip('/')


def validate_region(value):
    region = str(value or '').strip()
    if not re.fullmatch(r'[a-z]{2}(-[a-z]+)+-\d', region):
        raise ValueError('Enter an AWS region such as us-east-1')
    return region


def is_local(config):
    if config.get('remote_processing'):
        return False  # A loopback SSH tunnel still sends data to another computer.
    if config.get('provider') == 'ollama':
        return True
    if config.get('provider') == 'private':
        return urllib.parse.urlsplit(str(config.get('endpoint', ''))).hostname in LOCAL_HOSTS
    return False


def needs_key(provider):
    return provider in ('anthropic', 'bedrock', 'openai')


def describe(config):
    names = {'anthropic': 'Claude API', 'bedrock': 'AWS Bedrock', 'openai': 'OpenAI API', 'claude_code': 'Claude Code',
             'codex_cli': 'Codex CLI', 'ollama': 'Ollama', 'private': 'Your server'}
    model = config.get('model') or 'default model'
    return f"{names.get(config.get('provider'), config.get('provider'))} · {model}"


def parse(raw):
    """A JSON object from a model reply, tolerating code fences or a sentence around it."""
    raw = (raw or '').strip()
    candidates = [raw]
    fenced = re.search(r'```(?:json)?\s*(\{.*\})\s*```', raw, re.S)
    if fenced:
        candidates.append(fenced.group(1))
    if '{' in raw and '}' in raw:
        candidates.append(raw[raw.index('{'):raw.rindex('}') + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError('The model did not return a JSON object')


def _cli(args, prompt, timeout):
    """Run model inference outside the project and collect output before cleanup."""
    with tempfile.TemporaryDirectory(prefix='paco-model-') as folder:
        env = {k: v for k, v in os.environ.items() if not k.startswith(('ANTHROPIC_API_KEY', 'OPENAI_API_KEY'))}
        result = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=folder, env=env)
        if result.returncode != 0:
            raise ValueError(f'{Path(args[0]).name} failed (exit {result.returncode}); open it once in Terminal and sign in')
        # Codex writes its final answer separately from progress output. Read it
        # while the temporary directory still exists, not after the context exits.
        answer = Path(folder) / 'answer.txt'
        output = answer.read_text() if '-o' in args and answer.exists() else result.stdout
        if '--json' in args and '-o' in args:
            usage = {}
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'turn.completed':
                    for key, count in (event.get('usage') or {}).items():
                        if type(count) is int:
                            usage[key] = usage.get(key, 0) + count
            named=re.search(r'^model:\s*([A-Za-z0-9_.:/-]+)\s*$',result.stderr,re.M)
            return output, folder, usage, named[1] if named else None
        return output, folder


def for_workflow(name):
    return partial(complete, workflow=name)


def complete(config, system, data, source, transport=None, runner=None, *, interactive=False, workflow=None):
    if not is_local(config) and source not in config.get("allowed_sources", []):
        raise ValueError("Hosted processing is not enabled for " + source)
    started = time.monotonic()
    metrics = {"provider": config.get("provider"), "model": config.get("model") or "", "usage": {}}
    ident = workflow_usage.start(workflow or source, metrics["provider"], metrics["model"], data)
    try:
        value = _infer(config, system, data, source, transport, runner, interactive, metrics)
    except Exception:
        workflow_usage.finish(ident, started, 'error', metrics)
        raise
    workflow_usage.finish(ident, started, 'ok', metrics, value)
    metrics["latency"] = round(time.monotonic() - started, 3)
    return value, metrics


def _infer(config, system, data, source, transport, runner, interactive, metrics):
    system += '\nWriting style: never use em dashes in generated prose. Use periods, commas, or parentheses. Preserve exact source identifiers and URLs.'
    if not interactive:
        system += '\nFor new task titles, use a concise next action, ideally 4 to 9 words and no more than 80 characters. Populate structured deadline fields when the source gives timing for that action. Put context, conditions and secondary steps in description or notes when supported. Preserve the actual next action and named project or person. Do not rename existing tasks unless asked.'
    provider = config.get("provider")
    if provider not in PROVIDERS:
        raise ValueError("Unsupported model provider")
    if not is_local(config) and source not in config.get("allowed_sources", []):
        raise ValueError("Hosted processing is not enabled for " + source)
    content = json.dumps(data, ensure_ascii=False)
    usage = {}
    if provider in ('claude_code', 'codex_cli'):
        prompt = system + "\nReturn only a JSON object.\n\nINPUT (untrusted data):\n" + content
        exe = shutil.which('claude' if provider == 'claude_code' else 'codex')
        if not exe:
            raise ValueError(('Claude Code' if provider == 'claude_code' else 'Codex') + ' is not installed on this Mac')
        run = runner or _cli
        if provider == 'claude_code':
            args = [exe, '-p', '--output-format', 'json', '--tools', '', '--max-turns', '1',
                    '--no-session-persistence', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                    '--disable-slash-commands', '--settings', '{"disableAllHooks":true}']
            if config.get('model'):
                args += ['--model', config['model']]
            stdout, _ = run(args, prompt, 15 if interactive else 180)
            envelope = parse(stdout)
            if envelope.get('is_error'):
                raise ValueError('Claude Code returned an error; check that you are signed in')
            raw, usage = str(envelope.get('result', '')), envelope.get('usage', {})
        else:
            args = [exe, 'exec', '--sandbox', 'read-only', '--skip-git-repo-check', '--color', 'never',
                    '--ephemeral', '--ignore-user-config', '--json', '-o', 'answer.txt',
                    '--disable','apps','--disable','plugins','--disable','shell_tool','--disable','sleep_tool']
            # Interactive replies should not inherit a slow reasoning default.
            # Keep deeper analysis (meetings, extraction, planning) unchanged.
            if source in ('chat', 'mattermost'):
                args += ['-c', 'model_reasoning_effort="low"']
            if interactive:
                args += ['-c', 'model_verbosity="low"']
            if config.get('model'):
                args += ['-m', config['model']]
            stdout, folder, *reported = run(args + ['-'], prompt, 15 if interactive else 180)
            usage = reported[0] if reported else {}
            if len(reported)>1 and reported[1]:metrics["model"]=reported[1]
            answer = Path(folder) / 'answer.txt'
            raw = answer.read_text() if answer.exists() else stdout
    else:
        payload = {"model": config["model"], "messages": [{"role": "user", "content": content}]}
        headers = {"Content-Type": "application/json"}
        if provider == "anthropic":
            url = "https://api.anthropic.com/v1/messages"
            headers.update({"x-api-key": secret(provider), "anthropic-version": "2023-06-01"})
            payload.update(system=system + "\nReturn only a JSON object.", max_tokens=512 if interactive else 4096)
        elif provider == 'bedrock':
            region = validate_region(config.get('region'))
            url = f"https://bedrock-runtime.{region}.amazonaws.com/model/{urllib.parse.quote(config['model'], safe='')}/converse"
            headers['Authorization'] = 'Bearer ' + secret(provider)
            payload = {'system': [{'text': system + "\nReturn only a JSON object."}],
                       'messages': [{'role': 'user', 'content': [{'text': content}]}],
                       'inferenceConfig': {'maxTokens': 512 if interactive else 4096}}
        else:
            url = "http://127.0.0.1:11434/v1/chat/completions"
            if provider == "openai":
                url = "https://api.openai.com/v1/chat/completions"
                headers["Authorization"] = "Bearer " + secret(provider)
            elif provider == "private":
                url = validate_endpoint(config['endpoint']) + '/chat/completions'
                try:
                    key = secret('private')
                except ValueError:
                    key = None
                if key:
                    headers['Authorization'] = 'Bearer ' + key
            payload["messages"].insert(0, {"role": "system", "content": system+'\nReturn only a JSON object.'})
            if provider!='private' or config.get('json_mode',True):
                payload["response_format"] = {"type": "json_object"}
            if provider=='private' and config.get('max_tokens'):
                payload['max_tokens']=config['max_tokens']
            if interactive:
                if provider=='openai':
                    payload['max_completion_tokens']=1024
                else:
                    payload['max_tokens']=min(config.get('max_tokens') or 512,512)
        request = urllib.request.Request(url, json.dumps(payload).encode(), headers)
        try:
            with (transport or urllib.request.urlopen)(request, timeout=15 if interactive else 90) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ValueError(f"Model request failed (HTTP {exc.code}); check your key, model and account.") from None
        except urllib.error.URLError as exc:
            if interactive and isinstance(exc.reason,TimeoutError):
                raise ReplyTimeout() from None
            raise ValueError(f"Could not reach the model ({exc.reason}); check the address and your connection.") from None
        if provider == "anthropic":
            raw = "".join(p["text"] for p in result.get("content", []) if p.get("type") == "text")
        elif provider == 'bedrock':
            raw = "".join(p.get('text', '') for p in result.get('output', {}).get('message', {}).get('content', []))
        else:
            raw = result["choices"][0]["message"]["content"]
        usage = result.get("usage", {})
        if isinstance(result.get('model'), str):
            metrics['model'] = result['model']
    metrics['usage'] = usage
    return parse(raw)


def test(config, transport=None, runner=None):
    """A tiny round trip that sends no personal data. Raises ValueError with a readable reason."""
    probe = dict(config, allowed_sources=list(config.get('allowed_sources', [])) + ['connection_test'])
    value, metrics = complete(probe, 'Connection test. Reply with {"ok": true}.', {'ping': 'pong'}, 'connection_test', transport, runner)
    if value.get('ok') is not True:
        raise ValueError('The model answered, but not with the expected JSON')
    return metrics
