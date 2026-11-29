"""
消息推送通知模块 — 自动识别飞书(含 larkoffice / larksuite / feishu) / 企业微信 / Telegram Bot
"""

from __future__ import annotations

from typing import Dict, Optional
import requests


def _is_feishu_webhook(url: str) -> bool:
    u = url.lower()
    return (
        "feishu.cn" in u
        or "larksuite.com" in u
        or "larkoffice.com" in u
        or "/open-apis/bot/v2/hook/" in u
    )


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
    - 自动适配飞书（feishu.cn / larkoffice.com / larksuite.com）、企业微信、Telegram Bot API；
    - 严格校验返回 JSON 业务状态码（避免飞书 HTTP 200 但业务码非 0 的“假成功”）。
    """
    if not webhook_url:
        return False

    full_text = f"【{title}】\n{body}"
    try:
        is_feishu = _is_feishu_webhook(webhook_url)
        is_wecom = "qyapi.weixin.qq.com" in webhook_url.lower()
        is_tg = "api.telegram.org" in webhook_url.lower()

        if is_feishu:
            payload = {"msg_type": "text", "content": {"text": full_text}}
        elif is_wecom:
            payload = {"msgtype": "text", "text": {"content": full_text}}
        elif is_tg:
            payload = {"text": full_text}
        else:
            payload = {"title": title, "text": full_text}

        resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        if not (200 <= resp.status_code < 300):
            print(f"[Webhook 推送失败] HTTP {resp.status_code}: {resp.text[:300]}")
            return False

        # 严格校验业务返回码（飞书/企微在签名错误、关键词不匹配、格式错误时仍会返回 HTTP 200）
        try:
            data = resp.json()
        except Exception:
            return True

        if is_feishu and isinstance(data, dict):
            code = data.get("code", data.get("StatusCode", 0))
            if code != 0:
                print(f"[飞书推送被拒] code={code}, msg={data.get('msg') or data.get('StatusMessage') or data}")
                return False
        elif is_wecom and isinstance(data, dict):
            if data.get("errcode", 0) != 0:
                print(f"[企微推送被拒] errcode={data.get('errcode')}, errmsg={data.get('errmsg')}")
                return False
        elif is_tg and isinstance(data, dict):
            if data.get("ok") is False:
                print(f"[Telegram 推送被拒] {data}")
                return False

        return True
    except Exception as exc:
        print(f"[Webhook 推送异常] {exc}")
        return False
