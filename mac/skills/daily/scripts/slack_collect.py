#!/usr/bin/env python3
"""Collect a complete daily Slack snapshot through the `slack` CLI (read-only Web API)."""
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.json"
KST = datetime.timezone(datetime.timedelta(hours=9))


def profile():
    with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as stream:
        return json.load(stream)


def slk_api(method, *args):
    """Call one read method. `args` are curl-style `-d`/`--data-urlencode` `key=value` pairs."""
    try:
        params = dict(pair.split("=", 1) for pair in args if pair not in ("-d", "--data-urlencode"))
        out = subprocess.run(["slack", "api", profile()["slack_team"], method, json.dumps(params)], capture_output=True,
                             text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(f"exit {out.returncode}: {out.stderr[:200]}")
        result = json.loads(out.stdout)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError(result.get("error", "invalid response")
                               if isinstance(result, dict) else "invalid response")
        return result
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        raise RuntimeError(f"slack api {method}: {exc}") from exc


def checked_api(method, *args):
    result = slk_api(method, *args)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError(f"{method}: {result.get('error', 'invalid response')}"
                           if isinstance(result, dict) else f"{method}: invalid response")
    return result


def cursor_messages(method, *args):
    messages, cursor, seen = [], "", set()
    while True:
        page_args = list(args)
        if cursor:
            page_args += ["--data-urlencode", f"cursor={cursor}"]
        result = checked_api(method, *page_args)
        batch = result.get("messages")
        if not isinstance(batch, list):
            raise RuntimeError(f"{method}: missing messages")
        messages.extend(batch)
        cursor = (result.get("response_metadata") or {}).get("next_cursor", "").strip()
        if not cursor:
            if result.get("has_more"):
                raise RuntimeError(f"{method}: incomplete pagination without cursor")
            return messages
        if cursor in seen:
            raise RuntimeError(f"{method}: repeated pagination cursor")
        seen.add(cursor)


def unique_messages(messages, channel=None):
    unique = {}
    for message in messages:
        cid = channel or (message.get("channel") or {}).get("id")
        ts = message.get("ts")
        if not cid or not ts:
            raise RuntimeError("Message has no stable channel/timestamp identity")
        unique.setdefault((cid, ts), message)
    return list(unique.values())


MESSAGE_LIMIT = 60


def clip(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def excluded(channel, exclusions):
    return channel.get("id") in exclusions or channel.get("name", "").lstrip("#") in exclusions


def collect(target_date):  # YYMMDD, retained import API
    result = {"messages_sent": 0, "approximate": False, "threads": [], "decisions": [],
              "channels": {}, "my_messages": [], "telegram_bridge": {"status": "done", "tags": {}}, "status": "done"}
    stage = "config"
    pagination_complete = True
    try:
        date = datetime.datetime.strptime("20" + target_date, "%Y%m%d")
        if date.strftime("%y%m%d") != target_date:
            raise ValueError("Date must be YYMMDD")
        with CONFIG_PATH.open(encoding="utf-8") as config_file:
            config = json.load(config_file)["slack"]
        user_id = profile()["slack_user_id"]
        bridge_ch = profile()["slack_bridge_channel_id"]
        raw_exclusions = config["channels_exclude"]
        if not isinstance(user_id, str) or not user_id or not isinstance(raw_exclusions, list):
            raise ValueError("Invalid slack user_id/channels_exclude")
        if any(not isinstance(value, str) for value in raw_exclusions):
            raise ValueError("channels_exclude must contain strings")
        exclusions = {value.lstrip("#") for value in raw_exclusions}

        stage = "search"
        pagination_complete = False
        messages, page = [], 1
        while True:
            response = checked_api("search.messages", "--data-urlencode",
                                   f"query=from:<@{user_id}> on:{date:%Y-%m-%d}",
                                   "-d", "sort=timestamp", "-d", "sort_dir=asc",
                                   "-d", "count=100", "-d", f"page={page}")
            found = response.get("messages", {})
            matches = found.get("matches")
            paging = found.get("paging", {})
            pages = paging.get("pages")
            if not isinstance(matches, list) or type(pages) is not int or pages < 0:
                raise RuntimeError("search.messages: missing pagination metadata")
            if paging.get("page", page) != page or (page < pages and not matches):
                raise RuntimeError("search.messages: incomplete pagination")
            messages.extend(matches)
            if page >= pages:
                break
            page += 1
        messages = unique_messages(messages)
        total = found.get("total", paging.get("total"))
        if total is not None and (type(total) is not int or total != len(messages)):
            raise RuntimeError("search.messages: pagination total does not match unique messages")
        pagination_complete = True
        messages = [message for message in messages
                    if not excluded(message["channel"], exclusions)]
        result["messages_sent"] = len(messages)
        # The text itself, not only per-channel counts, is what says what was discussed.
        for message in sorted(messages, key=lambda m: float(m["ts"]))[:MESSAGE_LIMIT]:
            when = datetime.datetime.fromtimestamp(float(message["ts"]), KST)
            result["my_messages"].append({
                "channel": "#" + (message["channel"].get("name") or message["channel"]["id"]),
                "time": when.strftime("%H:%M"), "text": clip(message.get("text") or "", 400)})
        threads = {}
        for message in messages:
            channel = message["channel"]
            name = "#" + (channel.get("name") or channel["id"])
            result["channels"][name] = result["channels"].get(name, 0) + 1
            match = re.search(r"thread_ts=(\d+\.\d+)", message.get("permalink", ""))
            thread_ts = message.get("thread_ts") or (match.group(1) if match else None)
            if thread_ts or message.get("reply_count", 0):
                threads.setdefault((channel["id"], thread_ts or message["ts"]), name)

        stage = "threads"
        decision_pattern = re.compile(r"let's go with|agreed|decided|shipping|we'll do|going with|approved|confirmed|하기로|확정|승인", re.I)
        for (cid, thread_ts), name in threads.items():
            pagination_complete = False
            thread = unique_messages(cursor_messages("conversations.replies", "-d", f"channel={cid}",
                                                     "-d", f"ts={thread_ts}", "-d", "limit=100"), cid)
            if not thread:
                raise RuntimeError("conversations.replies: empty response for a known thread")
            pagination_complete = True
            mine = [message for message in thread if message.get("user") == user_id]
            others = list(dict.fromkeys(message["user"] for message in thread
                                        if message.get("user") and message["user"] != user_id))
            if len(mine) >= 2 and len(thread) >= 3:
                result["threads"].append({"channel": name, "topic": clip(thread[0].get("text") or "", 160),
                                          "total_msgs": len(thread), "my_msgs": len(mine),
                                          "participants": others, "my_contribution": " / ".join(
                                              clip(message.get("text") or "", 160) for message in mine[:2])})
            if len(thread) >= 5 and mine:
                for message in thread:
                    text = message.get("text") or ""
                    if decision_pattern.search(text) and len(result["decisions"]) < 5:
                        result["decisions"].append({"text": text[:160], "channel": name, "participants": others})

        stage = "bridge"
        bridge_excluded = bridge_ch in exclusions
        if exclusions and not bridge_excluded:
            channel = checked_api("conversations.info", "-d", f"channel={bridge_ch}").get("channel")
            if not isinstance(channel, dict) or not channel.get("id") or not channel.get("name"):
                raise RuntimeError("conversations.info: missing bridge channel identity")
            bridge_excluded = excluded(channel, exclusions)
        if not bridge_excluded:
            start = int(date.replace(tzinfo=KST).timestamp())
            pagination_complete = False
            bridge = unique_messages(cursor_messages("conversations.history", "-d", f"channel={bridge_ch}",
                                                      "-d", f"oldest={start}", "-d", f"latest={start + 86400}",
                                                      "-d", "limit=100", "-d", "inclusive=true"), bridge_ch)
            pagination_complete = True
            tags = {}
            for message in bridge:
                if not start <= float(message["ts"]) < start + 86400:
                    continue
                text = message.get("text") or ""
                tag_match = re.search(r"\*\[([^\]]+)\]\*", text)
                tag = tag_match.group(1) if tag_match else "_untagged"
                body, sender = text, ""
                if tag_match:
                    body = text[tag_match.end():].lstrip()
                    sender_match = re.match(r"([^:\n]+):", body)
                    if sender_match:
                        sender = sender_match.group(1).strip()
                        body = body[sender_match.end():]
                body = re.sub(r"\[\d{4}-\d{2}-\d{2}[^\]]*\]\s*$", "", body).strip()
                entry = tags.setdefault(tag, {"count": 0, "senders": [], "topics": []})
                entry["count"] += 1
                if sender and sender not in entry["senders"]:
                    entry["senders"].append(sender)
                if body and len(entry["topics"]) < 3 and body[:60] not in entry["topics"]:
                    entry["topics"].append(body[:60])
            result["telegram_bridge"]["tags"] = tags
    except Exception as exc:
        result["status"] = "error"
        result["error"] = f"Slack {stage} failed: {exc}"
        result["approximate"] = not pagination_complete
        result["telegram_bridge"]["status"] = "error"
    return result


def main(argv=None):
    dates = list(sys.argv[1:] if argv is None else argv)
    if not dates:
        print("Usage: slack_collect.py YYMMDD [YYMMDD ...]", file=sys.stderr)
        return 2
    results = {date: collect(date) for date in dates}
    output = results[dates[0]] if len(dates) == 1 else results
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return int(any(result["status"] == "error" for result in results.values()))


if __name__ == "__main__":
    sys.exit(main())
