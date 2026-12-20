"""Agent Relay: share this student's fragment in the P2 group, collect the teammates' fragments, submit the trio.

No AI is used. Each check (see handle_relay):
  1. If no open relay question is in the bot chat, click an "Open Agent Relay" button on a recent
     bot message (e.g. the /games reply), so the bot sends the question with this student's fragment.
  2. Parse the open question: fragment number + value, deadline, relay ID (if shown anywhere).
  3. Post once in the group: "Agent Relay (relay-...) - my fragment N: XXXX".
  4. Read the group, pick up the other fragments for the same relay, and when all are known,
     reply to the question in the private chat with "/answer relay-... A-B-C" (or just "A-B-C"
     if no relay ID was found), as the question says: "submit all three fragments ... here".

It only ever sends the student's own fragment and the final answer, each at most once per relay.
"""
import asyncio
import os
import re
from datetime import datetime, timedelta, timezone

GROUP = os.environ.get("TG_GROUP", "Tds P2")
RELAY_ID = re.compile(r"\b(relay-[0-9a-f]{6,})\b", re.I)
QUESTION = re.compile(r"Your fragment\s*(\d)\s*[:=\-]\s*([0-9A-F]{6,40})\b", re.I)
FRAG = re.compile(r"fragment\s*#?\s*(\d)\s*(?:is\s*)?[:=\-]?\s*([0-9A-F]{6,40})\b", re.I)
COUNT = re.compile(r"all\s+(two|three|four|five|\d)\s+fragments", re.I)
WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}


def is_relay_question(text):
    return bool(QUESTION.search(text or "")) and "fragment" in (text or "").lower()


def _count(text):
    m = COUNT.search(text or "")
    if not m:
        return 3
    w = m.group(1).lower()
    return WORDS.get(w) or int(w)


def _buttons(msg):
    rows = getattr(msg, "buttons", None) or []
    return [b for row in rows for b in row]


async def _group(client, log):
    async for d in client.iter_dialogs(limit=200):
        if (d.name or "").strip().lower() == GROUP.lower():
            return d.entity
    log(f"relay: group {GROUP!r} not found in your chats")
    return None


def collect(group_msgs, rid, since, until, own_frag):
    """Return {n: value} from group messages for this relay. Messages tagged with this relay's ID win;
    untagged messages only fill gaps; messages tagged with another relay ID are ignored."""
    tagged, untagged = {}, {}
    for g in sorted(group_msgs, key=lambda x: x.date):  # oldest first, so later corrections win
        text = g.message or ""
        if not (since <= g.date <= until):
            continue
        ids = {x.lower() for x in RELAY_ID.findall(text)}
        if ids and (not rid or rid.lower() not in ids):
            if rid:
                continue
        target = tagged if (rid and rid.lower() in ids) else untagged
        for n, val in FRAG.findall(text):
            target[int(n)] = val.upper()
    return {**untagged, **tagged}


async def handle_relay(client, bot, msgs, mine, state, log, deadline_of, dry_run=False):
    now = datetime.now(timezone.utc)
    questions = [m for m in msgs if is_relay_question(m.message)]
    open_qs = []
    for q in questions:
        dl = deadline_of(q)
        if dl and dl > now:
            open_qs.append((q, dl))

    # 1. Ask the bot for the question if a relay is open but we do not have its question yet.
    if not open_qs:
        for m in msgs:  # newest first
            if m.date < now - timedelta(hours=12):
                break
            for b in _buttons(m):
                label = (getattr(b, "text", "") or "")
                if label.lower().startswith("open") and "relay" in label.lower():
                    log(f"relay: clicking {label!r} on msg {m.id}")
                    if dry_run:
                        return
                    try:
                        await b.click()
                    except Exception as e:
                        log("relay: click failed:", type(e).__name__)
                        return
                    await asyncio.sleep(6)
                    new = [x async for x in client.iter_messages(bot, limit=5) if not x.out]
                    for q in new:
                        dl = deadline_of(q)
                        if is_relay_question(q.message) and dl and dl > now:
                            open_qs.append((q, dl))
                            break
                    break
            if open_qs:
                break
    if not open_qs:
        return

    group = None
    relays = state.setdefault("relay", {})
    for q, dl in open_qs:
        text = q.message or ""
        n, frag = QUESTION.search(text).groups()
        n, frag = int(n), frag.upper()
        need = _count(text)
        rec = relays.setdefault(f"msg{q.id}", {"fragment": n, "value": frag})
        if rec.get("submitted"):
            continue
        # The student may have submitted by hand: a "X-Y-Z" style message after the question.
        trio = re.compile(r"[0-9A-F]{6,}(?:-[0-9A-F]{6,}){%d}" % (need - 1), re.I)
        if any(x.id > q.id and trio.search(x.message or "") for x in mine):
            rec["submitted"] = "by the student"
            log(f"relay msg{q.id}: already submitted by you, nothing to do")
            continue
        if group is None:
            group = await _group(client, log)
            if group is None:
                return
        since = q.date - timedelta(hours=6)
        group_msgs = [g async for g in client.iter_messages(group, limit=150) if g.date >= since]
        rid = rec.get("rid")
        if not rid:
            m = RELAY_ID.search(text) or next(
                (RELAY_ID.search(g.message or "") for g in group_msgs
                 if RELAY_ID.search(g.message or "") and FRAG.search(g.message or "")), None)
            rid = m.group(1).lower() if m else None
            if rid:
                rec["rid"] = rid
        label = rid or f"msg{q.id}"
        if any(g.out and g.date >= q.date and trio.search(g.message or "") and "/answer" in (g.message or "")
               for g in group_msgs):
            rec["submitted"] = "by the student (in the group)"
            log(f"relay {label}: you already submitted in the group, nothing to do")
            continue

        # 2. Share our fragment once (unless it is already in the group, e.g. posted by the student).
        if not rec.get("posted") and not any(frag in (g.message or "").upper() for g in group_msgs):
            share = f"Agent Relay{f' ({rid})' if rid else ''} - my fragment {n}: {frag}"
            log(f"relay {label}: posting in {GROUP!r}: {share}")
            if dry_run:
                continue
            await client.send_message(group, share)
            rec["posted"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        elif not rec.get("posted"):
            rec["posted"] = "already in group"

        # 3. Collect the trio and submit.
        found = collect(group_msgs, rid, since, dl, frag)
        found[n] = frag
        missing = [i for i in range(1, need + 1) if i not in found]
        if missing:
            log(f"relay {label}: have fragments {sorted(found)}, waiting for {missing} (deadline {dl:%d %b %H:%M})")
            continue
        combo = "-".join(found[i] for i in range(1, need + 1))
        answer = f"/answer {rid} {combo}" if rid else combo
        log(f"relay {label}: submitting {answer}")
        if dry_run:
            continue
        sent = await client.send_message(bot, answer, reply_to=q.id)
        rec.update(submitted=datetime.now(timezone.utc).isoformat(timespec="seconds"), answer=answer)
        await asyncio.sleep(6)
        resp = [x async for x in client.iter_messages(bot, limit=5, min_id=sent.id) if not x.out]
        if resp:
            rec["bot_response"] = (resp[0].message or "")[:300]
            log(f"relay {label}: bot said: {rec['bot_response']}")
