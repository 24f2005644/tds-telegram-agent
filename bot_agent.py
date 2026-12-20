"""Telegram task agent for @tdsiitmbot (TDS Project 2).

Runs in GitHub Actions every 15 minutes, logged in as the student's own Telegram account
(Telethon StringSession). Each run:
  1. optionally sends /test_agent (TEST_AGENT=true) and always sends /games;
  2. reads recent messages from the bot;
  3. for every task message not yet answered and not past its deadline, runs agent.py
     (Groq free models first, then AI Pipe, with shell/git/browser tools) to produce the reply text;
  4. replies to that exact task message, records the task in state.json, logs the bot's response.
  Agent Relay questions are handled separately, without AI, by relay.py (shares the fragment in the
  P2 group, collects the teammates' fragments, submits the trio).

Secrets (env): TG_API_ID, TG_API_HASH, TG_SESSION, GROQ_API_KEY, AIPIPE_TOKEN.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, functions
from telethon.sessions import StringSession

from relay import handle_relay, is_relay_question

BOT = os.environ.get("TG_BOT", "tdsiitmbot")
ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, "work")
STATE = os.path.join(ROOT, "state.json")
IST = timezone(timedelta(hours=5, minutes=30))
LOOKBACK = int(os.environ.get("LOOKBACK", "40"))  # bot messages to scan each run
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "1200"))
DRY_RUN = os.environ.get("DRY_RUN", "") == "true"  # solve but do not send
LAST_NO_BUDGET = False  # set by run_agent when agent.py exits with code 3

TASK_MARKERS = re.compile(r"Reply to this message to submit|/answer\s+\S+|Send /test_agent|Deadline:", re.I)
SUBMIT_ID = re.compile(r"submit to ([\w.-]+)", re.I)
ANSWER_ID = re.compile(r"/answer\s+([\w.-]+)", re.I)
DEADLINE = re.compile(r"Deadline:\s*(\d{1,2})\s+([A-Za-z]{3})\w*,?\s+(\d{1,2}):(\d{2})\s*([ap]m)?\s*IST", re.I)
WITHIN = re.compile(r"within\s+(\d+)\s+minutes", re.I)
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def log(*a):
    print(datetime.now(IST).strftime("%H:%M:%S IST"), *a, flush=True)


def load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except Exception:
        return {"answered": {}}


def save_state(st):
    json.dump(st, open(STATE, "w", encoding="utf-8"), indent=1, sort_keys=True)


def task_key(msg):
    t = msg.message or ""
    m = ANSWER_ID.search(t) or SUBMIT_ID.search(t)
    return m.group(1).rstrip(".") if m else f"msg{msg.id}"


def deadline_of(msg):
    t = msg.message or ""
    m = DEADLINE.search(t)
    if m:
        day, mon, hh, mm, ap = m.groups()
        h = int(hh) % 12 + (12 if (ap or "").lower() == "pm" else 0) if ap else int(hh)
        year = msg.date.astimezone(IST).year
        try:
            d = datetime(year, MONTHS[mon.lower()[:3]], int(day), h, int(mm), tzinfo=IST)
            if d < msg.date.astimezone(IST) - timedelta(days=200):
                d = d.replace(year=year + 1)
            return d
        except (KeyError, ValueError):
            return None
    m = WITHIN.search(t)
    if m:
        return msg.date.astimezone(IST) + timedelta(minutes=int(m.group(1)))
    return None


async def button_links(client, bot, msg):
    """Return [(label, url)] for URL / web-app buttons; web-app URLs are signed for this user."""
    out = []
    markup = getattr(msg, "reply_markup", None)
    for row in getattr(markup, "rows", []) or []:
        for b in row.buttons:
            label = getattr(b, "text", "")
            kind = getattr(b, "type", b)  # new layer: KeyboardButton(text, type=...); old: the button itself
            url = getattr(kind, "url", None)
            if not url:
                continue
            name = type(kind).__name__
            if "WebView" in name:
                try:
                    res = await client(functions.messages.RequestWebViewRequest(
                        peer=bot, bot=bot, platform="android", url=url))
                    url = res.url
                except Exception as e:
                    log("web view request failed:", type(e).__name__)
            out.append((label, url))
    return out


def run_agent(task_text, links, deadline):
    os.makedirs(WORK, exist_ok=True)
    reply_path = os.path.join(WORK, "reply.txt")
    if os.path.exists(reply_path):
        os.remove(reply_path)
    base = open(os.path.join(ROOT, "task_prompt.md"), encoding="utf-8").read()
    env = dict(os.environ)
    link_lines = []
    for i, (label, url) in enumerate(links, 1):
        env[f"TASK_LINK_{i}"] = url
        link_lines.append(f"- button \"{label}\": URL in env var TASK_LINK_{i}")
    prompt = (base
              + "\n\n## The task message from the bot (verbatim)\n```\n" + task_text + "\n```\n"
              + ("\n## Buttons on the message\n" + "\n".join(link_lines) + "\n" if link_lines else "")
              + f"\nCurrent time: {datetime.now(IST):%d %b %H:%M} IST."
              + (f" Deadline: {deadline:%d %b %H:%M} IST." if deadline else ""))
    pfile = os.path.join(WORK, "task_prompt_full.md")
    open(pfile, "w", encoding="utf-8").write(prompt)
    t = time.time()
    global LAST_NO_BUDGET
    LAST_NO_BUDGET = False
    try:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "agent.py"), pfile], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=AGENT_TIMEOUT)
        print((r.stdout or "")[-5000:], (r.stderr or "")[-1500:], flush=True)
        LAST_NO_BUDGET = r.returncode == 3
    except subprocess.TimeoutExpired:
        log("agent timed out")
    log(f"agent took {time.time()-t:.0f}s")
    if not os.path.exists(reply_path):
        return None
    reply = open(reply_path, encoding="utf-8").read().strip()
    return reply or None


async def main():
    client = TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        sys.exit("Telegram session is not authorised - run login.py again and update TG_SESSION")
    bot = await client.get_input_entity(BOT)
    state = load_state()
    if os.environ.get("TEST_AGENT") == "true":
        await client.send_message(bot, "/test_agent")
        log("sent /test_agent")
    if os.environ.get("SEND_GAMES", "true") == "true":
        await client.send_message(bot, "/games")
        await asyncio.sleep(8)

    everything = [m async for m in client.iter_messages(bot, limit=LOOKBACK)]
    msgs = [m for m in everything if not m.out]
    mine = [m for m in everything if m.out]  # what the student (or this agent) already sent
    now = datetime.now(IST)
    games = [m for m in msgs if m.date > datetime.now(timezone.utc) - timedelta(seconds=30) and not TASK_MARKERS.search(m.message or "")]
    if games:
        log("/games reply:", (games[-1].message or "")[:600].replace("\n", " | "))
    try:
        await handle_relay(client, bot, msgs, mine, state, log, deadline_of, dry_run=DRY_RUN)
    except Exception as e:
        log("relay step failed:", type(e).__name__, str(e)[:200])
    save_state(state)
    tasks = [m for m in reversed(msgs) if TASK_MARKERS.search(m.message or "") and not is_relay_question(m.message)]
    log(f"{len(msgs)} bot messages scanned, {len(tasks)} look like tasks")
    for m in tasks:
        text = m.message or ""
        key = task_key(m)
        rec = state["answered"].get(key)
        if rec and (rec.get("sent") or rec.get("skipped")):
            continue
        recent = m.date > datetime.now(timezone.utc) - timedelta(hours=24)
        title = (text.strip().splitlines() or [""])[0][:70]
        dl = deadline_of(m)
        if key.startswith("msg") and "Send /test_agent" not in text and not (recent and dl and dl > now):
            if recent:
                log(f"skip msg {m.id} ({title!r}): no task ID and no open deadline")
            continue  # no task ID and not open: a reminder, result or listing, not something to answer
        if dl is None or dl < now:
            if recent:
                log(f"skip {key} ({title!r}): " + ("no deadline found" if dl is None else f"deadline {dl:%d %b %H:%M} passed"))
            continue  # only act on tasks with a clear deadline that has not passed
        # Never override the student's own answer: skip if anything was already sent for this task.
        def answered_by_student(x):
            if x.id <= m.id:
                return False
            body = x.message or ""
            if getattr(x, "reply_to_msg_id", None) == m.id or f"/answer {key}" in body:
                return True
            # a task without an ID is answered with a plain message, so any non-command message after it counts
            return key.startswith("msg") and "Send /test_agent" not in text and bool(body) and not body.startswith("/")
        if any(answered_by_student(x) for x in mine):
            state["answered"][key] = {"skipped": "already answered by the student"}
            save_state(state)
            log(f"task {key}: already answered, skipping")
            continue
        if rec and rec.get("tries", 0) >= 2:
            continue
        log(f"task {key} (msg {m.id}), deadline {dl:%d %b %H:%M} IST" if dl else f"task {key} (msg {m.id}), no deadline found")
        links = await button_links(client, bot, m)
        reply = run_agent(m.message or "", links, dl)
        if not reply and LAST_NO_BUDGET:
            # no model could be reached (budgets/daily limits used up): not the task's fault, so don't use up a try
            log(f"task {key}: no AI budget left right now, will try again next check")
            continue
        rec = state["answered"].setdefault(key, {"tries": 0})
        rec["tries"] = rec.get("tries", 0) + 1
        if not reply:
            log(f"task {key}: agent produced no reply")
            save_state(state)
            continue
        if reply.strip().upper().startswith("SKIP"):
            rec["skipped"] = reply[:300]
            save_state(state)
            log(f"task {key}: agent chose to skip ({reply[:200]})")
            continue
        if DRY_RUN:
            log(f"DRY RUN, would reply to {key}: {reply[:300]}")
            continue
        sent = await client.send_message(bot, reply, reply_to=m.id)
        rec.update(sent=True, at=datetime.now(IST).isoformat(timespec="seconds"), reply=reply[:500])
        save_state(state)
        log(f"replied to {key}: {reply[:200]}")
        await asyncio.sleep(6)
        resp = [x async for x in client.iter_messages(bot, limit=5, min_id=sent.id) if not x.out]
        if resp:
            rec["bot_response"] = (resp[0].message or "")[:500]
            log(f"bot said: {rec['bot_response'][:300]}")
        save_state(state)
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
