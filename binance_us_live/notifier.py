"""
消息推送通知模块 — 自动识别飞书 / 企业微信 / Telegram Bot / 通用 Webhook
"""

from __future__ import annotations

from typing import Dict, Optional
import requests


def send_webhook(
    webhook_url: str,
    title: str,
    body: str,
    proxies: Optional[Dict[str, str]] = None,
    timeout: int = 10,
) -> bool:
    """
    发送执行摘要或风控告警。
    - 若 webhook_url 为空，安全跳过并返回 False（不阻塞主流程）；
    - 自动适配飞书、企业微信、Telegram Bot API。
    """
    if not webhook_url:
        return False

    full_text = f"【{title}】\n{body}"
    try:
        if "feishu.cn" in webhook_url or "larksuite.com" in webhook_url:
            payload = {"msg_type": "text", "content": {"text": full_text}}
            resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        elif "qyapi.weixin.qq.com" in webhook_url:
            payload = {"msgtype": "text", "text": {"content": full_text}}
            resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        elif "api.telegram.org" in webhook_url:
            payload = {"text": full_text}
            resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        else:
            payload = {"title": title, "text": full_text}
            resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)

        if 200 <= resp.status_code < 300:
            return True
        print(f"[Webhook 推送失败] HTTP {resp.status_code}: {resp.text[:200]}")
        return False
    except Exception as exc:
        print(f"[Webhook 推送异常] {exc}")
        return False
