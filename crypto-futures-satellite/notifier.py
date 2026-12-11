"""Feishu/Lark custom bot cards without logging webhook credentials."""
import base64
import hashlib
import hmac
import time
from urllib.parse import urlsplit

import requests

HOSTS = {"open.feishu.cn", "open.larksuite.com", "open.larkoffice.com"}


def send_card(url, secret, title, text, color="blue"):
    if not url:
        return False
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc not in HOSTS
            or not parsed.path.startswith("/open-apis/bot/v2/hook/") or parsed.query or parsed.fragment):
        print("Feishu webhook URL is invalid")
        return False
    payload = {"msg_type": "interactive", "card": {
        "header": {"template": color, "title": {"tag": "plain_text", "content": title[:120]}},
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text[:8000]}}],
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
