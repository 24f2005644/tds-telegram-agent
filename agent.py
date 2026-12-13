"""Small tool-using agent for AI Pipe's OpenAI-compatible routes (OpenAI, Gemini, OpenRouter).

Usage: python agent.py <prompt-file> [extra feedback text]
Env: AIPIPE_TOKEN (required), AGENT_MODELS (comma list of provider:model, tried in order),
     QUIZ_SIGN / EXAM_EMAIL (masked out of anything sent back to the model).

Tools given to the model: run_shell, write_file, read_file. The loop ends when the model
answers without calling a tool, or after MAX_TURNS.
"""
import json
import os
import subprocess
import sys
import time

import requests

ROUTES = {
    "openai": "https://aipipe.org/openai/v1/chat/completions",
    "gemini": "https://aipipe.org/geminiv1beta/openai/chat/completions",
    "openrouter": "https://aipipe.org/openrouter/v1/chat/completions",
}
DEFAULT_MODELS = "openai:gpt-4.1,openai:gpt-4.1-mini,gemini:gemini-2.5-flash,openai:gpt-4o-mini"
MAX_TURNS = int(os.environ.get("AGENT_MAX_TURNS", "45"))
TOKEN = os.environ.get("AIPIPE_TOKEN", "")
SECRETS = [s for s in (os.environ.get("QUIZ_SIGN"), os.environ.get("EXAM_EMAIL"), TOKEN, os.environ.get("TG_SESSION"), os.environ.get("TG_API_HASH")) if s] + [v for k, v in os.environ.items() if k.startswith("TASK_LINK_") and v]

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


def clip(text, n=12000):
    return text if len(text) <= n else text[:n // 2] + f"\n...[{len(text) - n} chars cut]...\n" + text[-n // 2:]


def run_tool(name, args):
    try:
        if name == "run_shell":
            r = subprocess.run(["bash", "-lc", args["command"]], capture_output=True, text=True,
                               timeout=int(args.get("timeout") or 180))
            return f"exit {r.returncode}\nSTDOUT:\n{clip(r.stdout)}\nSTDERR:\n{clip(r.stderr, 4000)}"
        if name == "write_file":
            p = args["path"]
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(args["content"])
            return f"wrote {len(args['content'])} chars to {p}"
        if name == "read_file":
            text = open(args["path"], encoding="utf-8", errors="replace").read()
            off = int(args.get("offset") or 0)
            lim = int(args.get("limit") or 12000)
            return f"[{len(text)} chars total]\n" + text[off:off + lim]
        return f"unknown tool {name}"
    except subprocess.TimeoutExpired:
        return "command timed out"
    except Exception as e:
        return f"error: {e}"


def call(provider, model, messages):
    r = requests.post(ROUTES[provider], timeout=300,
                      headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
                      json={"model": model, "messages": messages, "tools": TOOLS})
    if r.status_code != 200:
        raise RuntimeError(f"{provider}:{model} HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def main():
    if not TOKEN:
        sys.exit("AIPIPE_TOKEN is not set")
    prompt = open(sys.argv[1], encoding="utf-8").read()
    if len(sys.argv) > 2 and sys.argv[2]:
        prompt += "\n\n## Feedback from the previous attempt\n" + sys.argv[2]
    prompt += ("\n\nYou act only through the tools run_shell, write_file and read_file. "
               "Write Python scripts to files and run them with run_shell. Keep tool output short (print summaries).")
    messages = [{"role": "user", "content": prompt}]
    models = [m.split(":", 1) for m in os.environ.get("AGENT_MODELS", DEFAULT_MODELS).split(",") if ":" in m]
    mi = 0
    usage = {"prompt": 0, "completion": 0}
    for turn in range(MAX_TURNS):
        provider, model = models[mi]
        try:
            resp = call(provider, model, messages)
        except Exception as e:
            print(mask(str(e)), flush=True)
            if mi + 1 < len(models):
                mi += 1
                print(f"switching to {models[mi][0]}:{models[mi][1]}", flush=True)
                continue
            time.sleep(5)
            continue
        u = resp.get("usage") or {}
        usage["prompt"] += u.get("prompt_tokens", 0)
        usage["completion"] += u.get("completion_tokens", 0)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        keep = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            keep["tool_calls"] = calls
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
    print(f"model {models[mi][0]}:{models[mi][1]}, tokens in {usage['prompt']}, out {usage['completion']}", flush=True)


if __name__ == "__main__":
    main()
