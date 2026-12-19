#!/usr/bin/env python3
"""tgphoto.py: send one image file to the owner's DM with the ops bot.

The gateway's MEDIA: attachment line is not uploaded by the pinned gateway build (2026-11-15 test: text delivered,
no file), so generated images go out through Telegram sendPhoto directly. Owner DM only; the chat is fixed.

  tgphoto.py <path> [caption]   path must be inside ~/.gajaeway/workspace/data/images/; prints the message id
"""
import json
import os
import sys
import urllib.request
import uuid

OWNER_CHAT_ID = str(json.load(open(os.environ["SEOYU_PROFILE"]))["owner_chat_id"])
ROOT = os.path.realpath(os.path.expanduser("~/.gajaeway/workspace/data/images"))
TOKEN = os.path.expanduser("~/.gajaeway/secrets/telegram-token")


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    path = os.path.realpath(sys.argv[1])
    if os.path.dirname(path) != ROOT or not os.path.isfile(path):
        sys.exit(f"refused: {sys.argv[1]} is not a file in {ROOT}")
    caption = sys.argv[2] if len(sys.argv) == 3 else ""
    token = open(TOKEN).read().strip()
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", OWNER_CHAT_ID), ("caption", caption)):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{os.path.basename(path)}\"\r\n"
                 "Content-Type: application/octet-stream\r\n\r\n".encode() + open(path, "rb").read() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"sendPhoto: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")
    if not res.get("ok"):
        sys.exit(f"sendPhoto: {res.get('description')}")
    print("sent", res["result"]["message_id"])


main()
