"""Feishu/Lark custom bot cards without logging webhook credentials."""
import base64
import hashlib
import hmac
import time
from urllib.parse import urlsplit

import requests

HOSTS = {"open.feishu.cn", "open.larksuite.com", "open.larkoffice.com"}


def format_mentions(mentions):
    if not mentions:
        return ""
    tags, seen = [], set()
    for raw in mentions:
        item = str(raw or "").strip()
        if not item or item in seen:
            continue
        seen.add(item)
        low = item.lower()
        if low.startswith("email:"):
            val = item.split(":", 1)[1].strip()
            if val:
                tags.append(f"<at email={val}></at>")
        elif low.startswith("id:"):
            val = item.split(":", 1)[1].strip()
            if val:
                tags.append(f"<at id={val}></at>")
        elif low == "all":
            tags.append("<at id=all></at>")
        elif "@" in item:
            tags.append(f"<at email={item}></at>")
        else:
            tags.append(f"<at id={item}></at>")
    return " ".join(tags)


def _should_mention(color, level):
    lvl = (level or "all").strip().lower()
    if lvl in {"none", "off", "false", "0"}:
        return False
    if lvl == "alert":
        return color in {"red", "orange"}
    if lvl == "important":
        return color in {"green", "orange", "red"}
    return True


def send_card(url, secret, title, text, color="blue", mentions=(), mention_level="all"):
    if not url:
        return False
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc not in HOSTS
            or not parsed.path.startswith("/open-apis/bot/v2/hook/") or parsed.query or parsed.fragment):
        print("Feishu webhook URL is invalid")
        return False
    body = text[:8000]
    if mentions and _should_mention(color, mention_level):
        tag_str = format_mentions(mentions)
        if tag_str:
            body = f"{tag_str}\n{body}"
    sections = [s.strip() for s in body.split("\n---\n") if s.strip()]
    elements = []
    for idx, sec in enumerate(sections):
        if idx > 0:
            elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": sec}})
    payload = {"msg_type": "interactive", "card": {
        "header": {"template": color, "title": {"tag": "plain_text", "content": title[:120]}},
        "elements": elements or [{"tag": "div", "text": {"tag": "lark_md", "content": body}}],
    }}
    if secret:
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{secret}".encode()
        sign = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
        payload.update(timestamp=timestamp, sign=sign)
    try:
        response = requests.post(url, json=payload, timeout=(3, 8), allow_redirects=False)
        if 200 <= response.status_code < 300:
            data = response.json()
            if isinstance(data, dict) and data.get("code", data.get("StatusCode")) in (0, "0"):
                return True
    except (requests.RequestException, ValueError):
        pass
    print("Feishu webhook notification failed")
    return False
