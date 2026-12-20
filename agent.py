"""Small tool-using agent for OpenAI-compatible APIs: Groq (free tier, tried first) and AI Pipe
(OpenAI, Gemini, OpenRouter routes, used when Groq is unavailable).

Usage: python agent.py <prompt-file> [extra feedback text]
Env: GROQ_API_KEY and/or AIPIPE_TOKEN (at least one), AGENT_MODELS (comma list of provider:model,
     tried in order), QUIZ_SIGN / EXAM_EMAIL (masked out of anything sent back to the model).

Exit codes: 0 = finished (reply may or may not exist), 3 = no model could be reached because every
provider's budget or daily limit is used up (the caller should not count this as a try).

Tools given to the model: run_shell, write_file, read_file. The loop ends when the model
answers without calling a tool, or after MAX_TURNS.
"""
import json
import os
import re
import subprocess
import sys
import time

import requests

ROUTES = {
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openai": "https://aipipe.org/openai/v1/chat/completions",
    "gemini": "https://aipipe.org/geminiv1beta/openai/chat/completions",
    "openrouter": "https://aipipe.org/openrouter/v1/chat/completions",
}
# Free Groq models first (each has its own free limits: 8K tokens/min, 10 requests/min, 100/day),
# then cheap AI Pipe models. gpt-4.1 (expensive) is no longer in the list.
DEFAULT_MODELS = ("groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,groq:qwen/qwen3.8-27b,"
                  "openai:gpt-4.1-mini,gemini:gemini-2.5-flash")
MAX_TURNS = int(os.environ.get("AGENT_MAX_TURNS", "15"))
MAX_TOKENS = int(os.environ.get("AGENT_MAX_TOKENS", "3000"))
TOKEN = os.environ.get("AIPIPE_TOKEN", "")
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
KEYS = {"groq": GROQ_KEY, "openai": TOKEN, "gemini": TOKEN, "openrouter": TOKEN}
# rough $ per 1M tokens (input, output), only for the cost line in the log
PRICES = {"gpt-4.1-mini": (0.4, 1.6), "gemini-2.5-flash": (0.3, 2.5), "gpt-4.1": (2, 8), "gpt-4o-mini": (0.15, 0.6)}
SECRETS = [s for s in (os.environ.get("QUIZ_SIGN"), os.environ.get("EXAM_EMAIL"), TOKEN, GROQ_KEY, os.environ.get("TG_SESSION"), os.environ.get("TG_API_HASH")) if s] + [v for k, v in os.environ.items() if k.startswith("TASK_LINK_") and v]

TOOLS = [
    {"type": "function", "function": {
        "name": "run_shell",
        "description": "Run a bash command in the repo directory (Python 3 with playwright, requests, pandas, numpy is available; "
                       "Chromium is installed for Playwright). Returns exit code, stdout and stderr (truncated).",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "description": "seconds, default 180"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a text file (path relative to the repo directory).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a text file. Use offset/limit (characters) for large files.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
            "required": ["path"]}}},
]


def mask(text):
    for s in SECRETS:
        text = text.replace(s, "***")
    return text


def clip(text, n=3000):
    return text if len(text) <= n else text[:n // 2] + f"\n...[{len(text) - n} chars cut]...\n" + text[-n // 2:]


def run_tool(name, args):
    try:
        if name == "run_shell":
            r = subprocess.run(["bash", "-lc", args["command"]], capture_output=True, text=True,
                               timeout=int(args.get("timeout") or 180))
            return f"exit {r.returncode}\nSTDOUT:\n{clip(r.stdout)}\nSTDERR:\n{clip(r.stderr, 1500)}"
        if name == "write_file":
            p = args["path"]
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(args["content"])
            return f"wrote {len(args['content'])} chars to {p}"
        if name == "read_file":
            text = open(args["path"], encoding="utf-8", errors="replace").read()
            off = int(args.get("offset") or 0)
            lim = min(int(args.get("limit") or 3000), 6000)
            return f"[{len(text)} chars total]\n" + text[off:off + lim]
        return f"unknown tool {name}"
    except subprocess.TimeoutExpired:
        return "command timed out"
    except Exception as e:
        return f"error: {e}"


class ModelError(Exception):
    """kind: 'wait' (retry this model after `wait` seconds), 'budget' (provider spent), 'skip' (try next model)."""

    def __init__(self, kind, text, wait=0):
        super().__init__(text)
        self.kind, self.wait = kind, wait


def call(provider, model, messages):
    body = {"model": model, "messages": messages, "tools": TOOLS, "max_tokens": MAX_TOKENS}
    if provider == "groq" and "gpt-oss" in model:
        body["reasoning_effort"] = "medium"
    try:
        r = requests.post(ROUTES[provider], timeout=300, json=body,
                          headers={"Authorization": f"Bearer {KEYS[provider]}", "Content-Type": "application/json"})
    except requests.RequestException as e:
        raise ModelError("skip", f"{provider}:{model} {type(e).__name__}")
    if r.status_code == 200:
        return r.json()
    text = f"{provider}:{model} HTTP {r.status_code}: {r.text[:300]}"
    low = r.text.lower()
    if r.status_code == 429:
        if provider != "groq" and "usage" in low:                    # AI Pipe weekly $ budget used up
            raise ModelError("budget", text)
        if "per day" in low or "tokens per day" in low or "(rpd)" in low or "(tpd)" in low:
            raise ModelError("budget", text)                       # this model's daily limit
        try:
            wait = float(r.headers.get("retry-after") or 20)
        except ValueError:
            wait = 20
        m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", r.text)
        if m:
            wait = int(m.group(1) or 0) * 60 + float(m.group(2))
        raise ModelError("wait", text, min(wait + 1, 90))
    if r.status_code in (401, 402, 403) and provider != "groq" and "usage" in low:
        raise ModelError("budget", text)
    raise ModelError("skip", text)                                  # 413 too large, 400, 5xx, unknown model...


def shrink_history(messages, keep=2, n=400):
    """Keep only the last `keep` tool outputs in full; older ones are cut to `n` chars (saves tokens)."""
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    for i in tool_idx[:-keep]:
        c = messages[i]["content"]
        if len(c) > n:
            messages[i]["content"] = c[:n] + f"\n...[older output cut, {len(c) - n} chars]"


def main():
    if not (TOKEN or GROQ_KEY):
        sys.exit("Neither GROQ_API_KEY nor AIPIPE_TOKEN is set")
    prompt = open(sys.argv[1], encoding="utf-8").read()
    if len(sys.argv) > 2 and sys.argv[2]:
        prompt += "\n\n## Feedback from the previous attempt\n" + sys.argv[2]
    prompt += ("\n\nYou act only through the tools run_shell, write_file and read_file. "
               "Write Python scripts to files and run them with run_shell. Keep tool output short (print summaries). "
               "Be economical: use as few tool calls as you need.")
    messages = [{"role": "user", "content": prompt}]
    models = [m.split(":", 1) for m in os.environ.get("AGENT_MODELS", DEFAULT_MODELS).split(",") if ":" in m]
    models = [(p, m) for p, m in models if p in ROUTES and KEYS.get(p)]
    if not models:
        sys.exit("No usable model: check AGENT_MODELS and the API keys")
    dead = set()            # indexes of models we must not use again in this task
    budget_dead = set()     # providers whose budget is used up
    mi = 0
    usage = {}
    waits = 0
    turn = 0
    while turn < MAX_TURNS:
        live = [i for i in range(len(models)) if i not in dead and models[i][0] not in budget_dead]
        if not live:
            break
        if mi not in live:
            mi = live[0]
            print(f"using {models[mi][0]}:{models[mi][1]}", flush=True)
        provider, model = models[mi]
        shrink_history(messages)
        try:
            resp = call(provider, model, messages)
        except ModelError as e:
            print(mask(str(e)), flush=True)
            if e.kind == "wait" and waits < 12:
                waits += 1
                print(f"rate limited, waiting {e.wait:.0f}s", flush=True)
                time.sleep(e.wait)
            elif e.kind == "budget" and provider != "groq":
                budget_dead.update({"openai", "gemini", "openrouter"})   # all AI Pipe routes share one budget
            else:
                dead.add(mi)
            continue
        waits = 0
        turn += 1
        u = resp.get("usage") or {}
        tot = usage.setdefault(f"{provider}:{model}", [0, 0])
        tot[0] += u.get("prompt_tokens", 0)
        tot[1] += u.get("completion_tokens", 0)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        keep = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            keep["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                "name": c["function"]["name"], "arguments": c["function"].get("arguments") or "{}"}} for c in calls]
        messages.append(keep)
        if msg.get("content"):
            print(f"[{turn}] {model}: {mask(msg['content'])[:500]}", flush=True)
        if not calls:
            break
        for c in calls:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
                out = "error: arguments were not valid JSON; call the tool again"
            else:
                out = run_tool(c["function"]["name"], args)
            out = mask(out)
            print(f"[{turn}] {c['function']['name']} {mask(json.dumps(args))[:200]} -> {out[:200]!r}", flush=True)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": out})
    cost = 0.0
    for name, (i, o) in usage.items():
        pin, pout = PRICES.get(name.split(":", 1)[1], (0, 0)) if not name.startswith("groq:") else (0, 0)
        cost += i / 1e6 * pin + o / 1e6 * pout
        print(f"model {name}: tokens in {i}, out {o}", flush=True)
    print(f"turns {turn}, estimated AI Pipe cost ${cost:.4f}", flush=True)
    if not usage and not [i for i in range(len(models)) if models[i][0] not in budget_dead and i not in dead]:
        print("NO_BUDGET: every model is out of budget or unavailable", flush=True)
        sys.exit(3)


if __name__ == "__main__":
    main()
