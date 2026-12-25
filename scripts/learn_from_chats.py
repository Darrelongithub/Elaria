#!/usr/bin/env python3
"""Let her search what you wrote to ChatGPT and Claude. Everything stays here.

    .venv/bin/python scripts/learn_from_chats.py ~/Downloads/<export>.zip ...

Give it the zip files those services sent you. Running it again starts afresh.
"""
import json
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path

from assistant.config import load_config
from assistant.knows import build


def _chatgpt(chat: dict):
    tree, at, turns = chat["mapping"], chat.get("current_node"), []
    while at in tree:
        message = tree[at].get("message") or {}
        content, role = message.get("content") or {}, (message.get("author") or {}).get("role")
        text = " ".join(p for p in content.get("parts") or [] if isinstance(p, str)).strip()
        if role in ("user", "assistant") and text and content.get("content_type") == "text":
            turns.append((role, message.get("create_time") or chat.get("create_time") or 0, text))
        at = tree[at].get("parent")
    return chat.get("title") or "", turns[::-1]


def _claude(chat: dict):
    return chat.get("name") or "", [
        ("user" if m["sender"] == "human" else "assistant",
         datetime.fromisoformat(m["created_at"].replace("Z", "+00:00")).timestamp(), m["text"].strip())
        for m in chat["chat_messages"] if (m.get("text") or "").strip()]


def chats(files: list[Path]):
    for file in files:
        with zipfile.ZipFile(file) as zipped:
            for name in sorted(zipped.namelist()):
                if re.fullmatch(r"(?:.*/)?conversations(?:-\d+)?\.json", name):
                    for chat in json.loads(zipped.read(name)):
                        yield _chatgpt(chat) if "mapping" in chat else _claude(chat)


if __name__ == "__main__":
    if not sys.argv[1:]:
        sys.exit(__doc__)
    made = build(load_config().data_dir / "knows", chats([Path(f).expanduser() for f in sys.argv[1:]]))
    print(f"Read {made['chats']} chats. She can search {made['kept']} of your {made['messages']} messages; "
          f"{made['held']} more are private: she only ever shows you those, here.")
