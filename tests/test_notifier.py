"""Webhook 卡片通知与可配置 @ 提醒单元测试。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))

import notifier  # noqa: E402
import settings as st  # noqa: E402


class TestWebhookMentions(unittest.TestCase):
    def test_format_feishu_mentions_variants(self):
        md = notifier.format_feishu_mentions([
            "wangjiayi.35@bytedance.com",
            "ou_123456",
            "all",
            "email:foo@bar.com",
            "id:u_999",
            "wangjiayi.35@bytedance.com",  # duplicate ignored
            "  ",
        ])
        self.assertEqual(
            md,
            "<at email=wangjiayi.35@bytedance.com></at> <at id=ou_123456></at> "
            "<at id=all></at> <at email=foo@bar.com></at> <at id=u_999></at>",
        )

    def test_feishu_card_appends_mentions_when_enabled(self):
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"code": 0, "msg": "success"}
        with patch("requests.post", return_value=ok_resp) as mpost:
            ok = notifier.send_webhook(
                "https://open.larkoffice.com/open-apis/bot/v2/hook/test",
                title="🚀 美股ETF 实盘执行报告",
                body="买入 SCHD 成功",
                mentions=("wangjiayi.35@bytedance.com",),
                mention_level="all",
            )
        self.assertTrue(ok)
        payload = mpost.call_args.kwargs["json"]
        self.assertEqual(payload["msg_type"], "interactive")
        elements = payload["card"]["elements"]
        self.assertEqual(elements[-2], {"tag": "hr"})
        self.assertEqual(
            elements[-1]["text"]["content"],
            "🔔 提醒：<at email=wangjiayi.35@bytedance.com></at>",
        )

    def test_mention_level_filtering(self):
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"code": 0}
        url = "https://open.larkoffice.com/open-apis/bot/v2/hook/test"

        # alert 级别下：blue 卡片不 @，red 卡片 @
        with patch("requests.post", return_value=ok_resp) as mpost:
            notifier.send_webhook(url, "日常报告", "ok", template="blue", mentions=("ou_1",), mention_level="alert")
            blue_els = mpost.call_args.kwargs["json"]["card"]["elements"]
            self.assertNotIn("<at ", str(blue_els))

            notifier.send_webhook(url, "异常告警", "err", template="red", mentions=("ou_1",), mention_level="alert")
            red_els = mpost.call_args.kwargs["json"]["card"]["elements"]
            self.assertIn("<at id=ou_1></at>", red_els[-1]["text"]["content"])

        # important 级别下：green 卡片 @，blue 卡片不 @
        with patch("requests.post", return_value=ok_resp) as mpost:
            notifier.send_webhook(url, "实盘", "ok", template="green", mentions=("ou_1",), mention_level="important")
            green_els = mpost.call_args.kwargs["json"]["card"]["elements"]
            self.assertIn("<at id=ou_1></at>", green_els[-1]["text"]["content"])

        # none 级别下：red 卡片也不 @
        with patch("requests.post", return_value=ok_resp) as mpost:
            notifier.send_webhook(url, "异常", "err", template="red", mentions=("ou_1",), mention_level="none")
            none_els = mpost.call_args.kwargs["json"]["card"]["elements"]
            self.assertNotIn("<at ", str(none_els))

    def test_settings_loads_webhook_mentions_and_validates_level(self):
        with patch.dict(
            os.environ,
            {
                "BINANCE_WALLET_TYPE": "MAIN",
                "WEBHOOK_MENTIONS": "wangjiayi.35@bytedance.com, ou_abc ",
                "WEBHOOK_MENTION_LEVEL": "important",
            },
        ):
            cfg = st.load_runtime_settings()
            self.assertEqual(cfg.webhook_mentions, ("wangjiayi.35@bytedance.com", "ou_abc"))
            self.assertEqual(cfg.webhook_mention_level, "important")

        with patch.dict(os.environ, {"BINANCE_WALLET_TYPE": "MAIN", "WEBHOOK_MENTION_LEVEL": "bogus"}):
            with self.assertRaises(ValueError):
                st.load_runtime_settings()


if __name__ == "__main__":
    unittest.main()
