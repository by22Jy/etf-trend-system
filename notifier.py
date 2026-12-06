"""
消息推送通知模块 — 飞书交互卡片（含 larkoffice / larksuite / feishu）/ 企业微信 / Telegram Bot
"""

from __future__ import annotations

from typing import Dict, Optional, Sequence
import requests

MAX_BODY_CHARS = 8000  # 防止极端长异常文本超出飞书/企微单条消息体上限被拒


def _is_feishu_webhook(url: str) -> bool:
    u = url.lower()
    return (
        "feishu.cn" in u
        or "larksuite.com" in u
        or "larkoffice.com" in u
        or "/open-apis/bot/v2/hook/" in u
    )


def _pick_card_template(title: str, body: str) -> str:
    text = f"{title}\n{body}"
    if any(k in text for k in ("异常", "中止", "失败", "报错", "阻断")):
        return "red"
    if "护栏" in text and "拦截" in text:
        return "orange"
    if "实盘" in title and "DRY_RUN" not in title and "模拟" not in title:
        return "green"
    return "blue"


def _should_mention(color: str, mention_level: str) -> bool:
    lvl = (mention_level or "all").strip().lower()
    if lvl in {"none", "off", "false", "0"}:
        return False
    if lvl == "alert":
        return color in {"red", "orange"}
    if lvl == "important":
        return color in {"green", "orange", "red"}
    return True


def format_feishu_mentions(mentions: Optional[Sequence[str]]) -> str:
    """将配置的提醒名单格式化为飞书 lark_md `<at ...></at>` 标签（支持 email / open_id / user_id / all）。"""
    if not mentions:
        return ""
    tags = []
    seen = set()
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


def send_webhook(
    webhook_url: str,
    title: str,
    body: str,
    proxies: Optional[Dict[str, str]] = None,
    timeout: int = 10,
    template: Optional[str] = None,
    mentions: Optional[Sequence[str]] = None,
    mention_level: str = "all",
) -> bool:
    """
    发送结构化执行报告或风控告警。
    - 飞书：发送彩色顶栏 + Markdown + 原生分割线的交互卡片（支持按配置 @ 提醒，超长自动安全截断）；
    - 企业微信 / Telegram：发送清晰纯文本；
    - 严格校验返回 JSON 业务状态码；已知 JSON 渠道若返回非 JSON 判定为失败。
    """
    if not webhook_url:
        return False

    safe_body = body if len(body) <= MAX_BODY_CHARS else (body[:MAX_BODY_CHARS] + "\n...（内容过长已截断，详见服务器日志）")

    try:
        is_feishu = _is_feishu_webhook(webhook_url)
        is_wecom = "qyapi.weixin.qq.com" in webhook_url.lower()
        is_tg = "api.telegram.org" in webhook_url.lower()
        color = template or _pick_card_template(title, safe_body)
        do_mention = bool(mentions) and _should_mention(color, mention_level)

        if is_feishu:
            elements = []
            # 飞书交互卡片 div/lark_md 不解析行内反引号 `...`，发送前清理以避免出现原始反引号
            feishu_body = safe_body.replace("`", "")
            sections = feishu_body.split("\n---\n")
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
            if do_mention:
                mention_md = format_feishu_mentions(mentions)
                if mention_md:
                    if elements:
                        elements.append({"tag": "hr"})
                    elements.append(
                        {
                            "tag": "div",
                            "text": {"tag": "lark_md", "content": f"🔔 提醒：{mention_md}"},
                        }
                    )
            payload = {
                "msg_type": "interactive",
                "card": {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {"tag": "plain_text", "content": title[:120]},
                        "template": color,
                    },
                    "elements": elements,
                },
            }
        elif is_wecom:
            text_obj: Dict[str, object] = {"content": f"【{title}】\n{safe_body}"}
            if do_mention:
                mentioned_list = [
                    "@all" if str(x).strip().lower() == "all" else str(x).strip()
                    for x in (mentions or ())
                    if str(x).strip()
                ]
                if mentioned_list:
                    text_obj["mentioned_list"] = mentioned_list
            payload = {"msgtype": "text", "text": text_obj}
        elif is_tg:
            payload = {"text": f"【{title}】\n{safe_body}"}
        else:
            payload = {"title": title, "text": f"【{title}】\n{safe_body}"}

        resp = requests.post(webhook_url, json=payload, proxies=proxies, timeout=timeout)
        if not (200 <= resp.status_code < 300):
            print(f"[Webhook 推送失败] HTTP {resp.status_code}: {resp.text[:300]}")
            return False

        known_json_channel = is_feishu or is_wecom or is_tg
        try:
            data = resp.json()
        except Exception:
            if known_json_channel:
                print(f"[Webhook 推送失败] 预期 JSON 响应却收到非 JSON 内容: {resp.text[:200]}")
                return False
            return True

        if not isinstance(data, dict):
            if known_json_channel:
                print(f"[Webhook 推送失败] 响应 JSON 非对象: {str(data)[:200]}")
                return False
            return True

        if is_feishu:
            code = data.get("code", data.get("StatusCode"))
            if code != 0:
                print(f"[飞书推送被拒] code={code}, msg={data.get('msg') or data.get('StatusMessage') or data}")
                return False
        elif is_wecom:
            if data.get("errcode") != 0:
                print(f"[企微推送被拒] errcode={data.get('errcode')}, errmsg={data.get('errmsg')}")
                return False
        elif is_tg:
            if data.get("ok") is not True:
                print(f"[Telegram 推送被拒] {data}")
                return False

        return True
    except Exception as exc:
        print(f"[Webhook 推送异常] {exc}")
        return False
