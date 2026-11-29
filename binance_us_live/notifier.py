"""
消息推送通知模块 — 飞书交互卡片（含 larkoffice / larksuite / feishu）/ 企业微信 / Telegram Bot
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


def _pick_card_template(title: str, body: str) -> str:
    """根据标题/内容自动选择飞书卡片顶栏颜色：red(异常/拦截) / green(实盘成功) / orange(提示) / blue(常规报告)。"""
    text = f"{title}\n{body}"
    if any(k in text for k in ("异常", "中止", "失败", "报错")):
        return "red"
    if "护栏" in text and "拦截" in text:
        return "orange"
    if "实盘" in title and "DRY_RUN" not in title:
        return "green"
    return "blue"


def send_webhook(
    webhook_url: str,
    title: str,
    body: str,
    proxies: Optional[Dict[str, str]] = None,
    timeout: int = 10,
    template: Optional[str] = None,
) -> bool:
    """
    发送结构化执行报告或风控告警。
    - 飞书：自动发送带彩色顶栏与 Markdown 排版的交互卡片（手机端阅读体验清晰丰富）；
    - 企业微信 / Telegram：发送清晰纯文本；
    - 严格校验返回 JSON 业务状态码（杜绝 HTTP 200 假成功）。
    """
    if not webhook_url:
        return False

    try:
        is_feishu = _is_feishu_webhook(webhook_url)
        is_wecom = "qyapi.weixin.qq.com" in webhook_url.lower()
        is_tg = "api.telegram.org" in webhook_url.lower()

        if is_feishu:
            color = template or _pick_card_template(title, body)
            elements = []
            sections = body.split("\n---\n")
            for idx, sec in enumerate(sections):
                sec_clean = sec.strip()
                if sec_clean:
                    elements.append(
                        {
                            "tag": "div",
                            "text": {"tag": "lark_md", "content": sec_clean},
                        }
                    )
                if idx < len(sections) - 1:
                    elements.append({"tag": "hr"})
            payload = {
                "msg_type": "interactive",
                "card": {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {"tag": "plain_text", "content": title},
                        "template": color,
                    },
                    "elements": elements,
                },
            }
        elif is_wecom:
            payload = {"msgtype": "text", "text": {"content": f"【{title}】\n{body}"}}
        elif is_tg:
            payload = {"text": f"【{title}】\n{body}"}
        else:
            payload = {"title": title, "text": f"【{title}】\n{body}"}

        resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        if not (200 <= resp.status_code < 300):
            print(f"[Webhook 推送失败] HTTP {resp.status_code}: {resp.text[:300]}")
            return False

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
