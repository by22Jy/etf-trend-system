"""Offline regression tests for the composed exchange client."""

from __future__ import annotations

import hashlib
import hmac
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))

import binance_client as bc
from exchange import BinanceHttpBase, EarnSpotApiMixin, EquityApiMixin
from exchange import equity_api, http_base
from settings import RuntimeSettings


def _settings(**overrides):
    values = dict(
        api_key="test-key", api_secret="test-secret", base_url="https://example.invalid",
        proxy_url="", webhook_url="", wallet_type="MAIN", max_order_usd=1000.0,
        max_total_order_usd=4000.0, sim_init_cash_usd=5000.0,
    )
    values.update(overrides)
    return RuntimeSettings(**values)


class HttpBaseTests(unittest.TestCase):
    def setUp(self):
        self.client = BinanceHttpBase(_settings(proxy_url="http://localhost:7890"))
        self.addCleanup(self.client.session.close)
        patcher = patch.object(self.client.session, "request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        self.response = Mock(status_code=200, text='{"ok": true}')
        self.response.json.return_value = {"ok": True}
        self.request.return_value = self.response

    def test_session_configuration_and_headers(self):
        self.assertEqual(self.client.session.proxies, {
            "http": "http://localhost:7890", "https": "http://localhost:7890",
        })
        self.assertEqual(self.client.timeout, 15)
        self.assertEqual(self.client.recv_window, 5000)
        self.assertEqual(self.client._headers(), {
            "Accept": "application/json", "X-MBX-APIKEY": "test-key",
        })
        self.assertEqual(self.client._headers(False), {"Accept": "application/json"})

    def test_sign_omits_none_and_urlencodes_values(self):
        query = "symbol=SPY&label=a+b&zero=0"
        signature = hmac.new(b"test-secret", query.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(
            self.client._sign({"symbol": "SPY", "label": "a b", "zero": 0, "missing": None}),
            f"{query}&signature={signature}",
        )

    def test_signed_request_and_explicit_recv_window(self):
        params = {"symbol": "SPY", "recvWindow": 9000}
        with patch.object(bc.time, "time", return_value=1234.5):
            self.assertEqual(self.client._request("post", "/orders", params, signed=True), {"ok": True})
        query = self.client._sign({**params, "timestamp": 1234500})
        self.request.assert_called_once_with(
            method="POST", url=f"https://example.invalid/orders?{query}",
            headers=self.client._headers(), timeout=15,
        )
        self.assertEqual(params, {"symbol": "SPY", "recvWindow": 9000})

    def test_unsigned_request_and_server_time(self):
        self.client._request("get", "/public", {"zero": 0, "missing": None}, require_api_key=False)
        self.request.assert_called_once_with(
            method="GET", url="https://example.invalid/public", params={"zero": 0},
            headers={"Accept": "application/json"}, timeout=15,
        )
        self.response.json.return_value = {"serverTime": "12345"}
        self.assertEqual(self.client.get_server_time(), 12345)
        self.assertEqual(self.request.call_args.kwargs["url"], "https://example.invalid/api/v3/time")

    def test_missing_credentials_never_send_signed_request(self):
        self.client.settings = _settings(api_key="", api_secret="")
        with self.assertRaisesRegex(RuntimeError, "BINANCE_API_KEY"):
            self.client._request("POST", "/orders", signed=True)
        self.request.assert_not_called()

    def test_http_error_codes_and_no_retry(self):
        for status, code, definitive in [(400, 486410, True), (400, -1021, True),
                                         (400, -1007, False), (500, -1000, False)]:
            with self.subTest(status=status, code=code):
                self.request.reset_mock()
                self.response.status_code = status
                self.response.json.return_value = {"code": code, "msg": "rejected"}
                with self.assertRaises(bc.BinanceAPIError) as raised:
                    self.client._request("POST", "/orders", signed=True)
                error = raised.exception
                self.assertEqual((error.status_code, error.code, error.msg, error.path),
                                 (status, code, "rejected", "/orders"))
                self.assertEqual(error.is_definitive_rejection, definitive)
                self.request.assert_called_once()

    def test_non_json_error_and_empty_success(self):
        self.response.status_code = 502
        self.response.text = "x" * 400
        self.response.json.side_effect = ValueError("not JSON")
        with self.assertRaises(bc.BinanceAPIError) as raised:
            self.client._request("GET", "/public")
        self.assertIsNone(raised.exception.code)
        self.assertEqual(raised.exception.msg, "x" * 300)
        self.response.status_code = 200
        self.response.text = " \n"
        self.assertIsNone(self.client._request("GET", "/public"))


class ComposedClientTests(unittest.TestCase):
    def setUp(self):
        self.client = bc.BinanceStocksClient(_settings())
        self.addCleanup(self.client.session.close)
        patcher = patch.object(self.client, "_request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_mro_exports_and_instance_patching(self):
        self.assertEqual(bc.BinanceStocksClient.__mro__, (
            bc.BinanceStocksClient, EquityApiMixin, EarnSpotApiMixin, BinanceHttpBase, object,
        ))
        for name in ("OFFICIAL_ENDPOINTS", "BinanceAPIError", "decimal_to_plain_str",
                     "format_limit_price", "align_quantity_to_step"):
            self.assertIs(getattr(bc, name), getattr(http_base, name))
        for name in ("HoldingsReconstructionError", "ET_TZ", "_first_present", "_extract_list_rows"):
            self.assertIs(getattr(bc, name), getattr(equity_api, name))
        with patch.object(self.client, "get_exchange_info", return_value={"symbols": [{"symbol": "spy"}]}):
            self.assertEqual(self.client.get_symbol_rules_map(), {"SPY": {"symbol": "spy"}})

    def test_decimal_price_and_quantity_helpers(self):
        for value, expected in [("1E-8", "0.00000001"), ("100.00", "100"), ("0", "0")]:
            self.assertEqual(bc.decimal_to_plain_str(Decimal(value)), expected)
        self.assertEqual(bc.format_limit_price(Decimal("12.345"), "buy"), "12.34")
        self.assertEqual(bc.format_limit_price(Decimal("12.345"), "sell"), "12.35")
        self.assertEqual(bc.align_quantity_to_step(Decimal("1.234"), "0.05"), Decimal("1.20"))
        self.assertEqual(bc.align_quantity_to_step(-1, "0.05"), Decimal("0"))
        self.assertEqual(bc.align_quantity_to_step(1, "0"), Decimal("0"))

    def test_trading_usdc_balance_dispatch(self):
        with patch.object(self.client, "get_spot_usdc_balance") as spot, \
             patch.object(self.client, "get_funding_usdc_balance") as funding:
            self.assertIs(self.client.get_trading_usdc_balance(), spot.return_value)
            self.assertIs(self.client.get_trading_usdc_balance("main"), spot.return_value)
            self.assertIs(self.client.get_trading_usdc_balance("CARD"), funding.return_value)
            self.assertIs(self.client.get_trading_usdc_balance("other"), funding.return_value)

    def test_wallet_balances_preserve_locked_and_freeze(self):
        self.request.return_value = [{"asset": "usdc", "free": "10", "locked": "2", "freeze": "3"}]
        for method, endpoint, total in [
            (self.client.get_spot_usdc_balance, "spot_wallet", "12"),
            (self.client.get_funding_usdc_balance, "funding_wallet", "15"),
        ]:
            with self.subTest(method=method.__name__):
                self.assertEqual(method()["total"], Decimal(total))
                self.request.assert_called_with("POST", bc.OFFICIAL_ENDPOINTS[endpoint],
                                                params={"asset": "USDC"}, signed=True)
        self.assertEqual(self.client.get_spot_asset_balances(["usdc"])["USDC"]["total"], Decimal("12"))
        self.assertEqual(self.client.get_funding_asset_balances(["usdc"])["USDC"]["freeze"], Decimal("3"))

    def test_earn_subscribe_and_redeem_keep_spot_defaults(self):
        for method in (self.client.subscribe_simple_earn_flexible, self.client.subscribe_simple_earn_usdc):
            method(Decimal("12.349"), "USDC001")
            self.assertEqual(self.request.call_args.kwargs["params"], {
                "productId": "USDC001", "amount": "12.34", "autoSubscribe": "false", "sourceAccount": "SPOT",
            })
        for method in (self.client.redeem_simple_earn_flexible, self.client.redeem_simple_earn_usdc):
            method(Decimal("12.349"), "USDC001")
            self.assertEqual(self.request.call_args.kwargs["params"], {
                "productId": "USDC001", "amount": "12.34", "destAccount": "SPOT",
            })
        self.client.redeem_simple_earn_usdc(redeem_all=True)
        self.assertEqual(self.request.call_args.kwargs["params"], {
            "productId": "USDC001", "destAccount": "SPOT", "redeemAll": "true",
        })
        with self.assertRaises(ValueError):
            self.client.subscribe_simple_earn_flexible(Decimal("0.009"), "USDC001")
        with self.assertRaises(ValueError):
            self.client.redeem_simple_earn_flexible(None, "USDC001")

    def test_earn_products_and_positions(self):
        self.request.return_value = {"rows": [{
            "asset": "USDC", "productId": "USDC001", "latestAnnualPercentageRate": "0.02",
            "tierAnnualPercentageRate": {"0-500USDC": "0.03"}, "totalAmount": "25.5", "canRedeem": False,
        }]}
        self.assertEqual(self.client.get_simple_earn_usdc_product()["total_top_apr"], 0.05)
        self.assertEqual(self.client.get_simple_earn_product("usdc")["product_id"], "USDC001")
        expected = {"total_amount": Decimal("25.5"), "product_id": "USDC001", "can_redeem": False}
        self.assertEqual(self.client.get_simple_earn_usdc_position(), expected)
        self.assertEqual(self.client.get_simple_earn_positions(["usdc"]), {"USDC": expected})

    def test_spot_filters_book_and_ioc_order(self):
        self.request.return_value = {"symbols": [{"symbol": "USDCUSDT", "filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.1"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
            {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
        ]}]}
        self.assertEqual(self.client.get_spot_exchange_filters(["usdcusdt"])["USDCUSDT"]["step_size"], "0.1")
        self.request.return_value = {"bidPrice": "0.999", "askPrice": "1.001"}
        self.assertEqual(self.client.get_spot_book_ticker("usdcusdt")["spread"], 0.002)
        self.client.place_spot_limit_ioc("usdcusdt", "buy", "20", "1.001", "test-spot")
        self.request.assert_called_with("POST", bc.OFFICIAL_ENDPOINTS["spot_order"], params={
            "symbol": "USDCUSDT", "side": "BUY", "type": "LIMIT", "timeInForce": "IOC",
            "quantity": "20", "price": "1.001", "newClientOrderId": "test-spot", "newOrderRespType": "FULL",
        }, signed=True)
        self.client.get_spot_order("usdcusdt", order_id=42, orig_client_order_id="ignored")
        self.assertEqual(self.request.call_args.kwargs["params"], {"symbol": "USDCUSDT", "orderId": 42})

    def test_equity_quote_and_order_contract(self):
        self.client.get_quote("spy")
        self.request.assert_called_with("GET", bc.OFFICIAL_ENDPOINTS["quote"],
                                        params={"symbol": "SPY"}, signed=False, require_api_key=True)
        self.client.place_limit_order("spy", "buy", "100.00", "2", wallet_type="main", client_order_id="test-equity")
        self.request.assert_called_with("POST", bc.OFFICIAL_ENDPOINTS["order_place"], params={
            "symbol": "SPY", "side": "BUY", "orderType": "LIMIT", "price": "100.00", "quantity": "2",
            "tradingSession": "RTH", "timeInForce": "DAY", "quoteAsset": "USDC",
            "clientOrderId": "test-equity", "walletType": "MAIN",
        }, signed=True)
        self.client.get_order_detail("42", "ignored")
        self.assertEqual(self.request.call_args.kwargs["params"], {"orderId": "42"})
        self.client.cancel_order("42")
        self.request.assert_called_with("POST", bc.OFFICIAL_ENDPOINTS["order_cancel"],
                                        params={"orderId": "42"}, signed=True)

    def test_cursor_pagination_items_and_full_page_rejection(self):
        first = {"id": "1", "createTime": 100}
        self.request.side_effect = [{"items": [first]}, {"items": []}]
        self.assertEqual(self.client.get_all_corp_actions(limit=1), [first])
        self.assertEqual(self.request.call_args.kwargs["params"], {"limit": 1, "lastTime": 100, "lastId": "1"})
        self.request.side_effect = None
        self.request.return_value = {"items": [first]}
        with self.assertRaises(bc.HoldingsReconstructionError):
            self.client.get_all_corp_actions(limit=1, max_pages=1)
        self.request.return_value = {"rows": []}
        self.assertEqual(self.client.get_all_tokenized_history(), [])

    def test_reconstruction_calls_patched_instance_methods(self):
        row = {"executionId": "1", "symbol": "SPY", "side": "BUY", "qty": "2",
               "price": "100", "executionAt": 1735736400000}
        with patch.object(self.client, "get_trade_history_page", return_value={"total": 1, "rows": [row]}), \
             patch.object(self.client, "get_all_corp_actions", return_value=[]), \
             patch.object(self.client, "get_all_tokenized_history", return_value=[]):
            positions = self.client.reconstruct_equity_positions_detailed(target_symbols=["SPY"])
            self.assertEqual(positions["SPY"], {"shares": Decimal("2"), "avg_cost": 100.0, "buy_date_et": "2025-01-01"})
            self.assertEqual(self.client.reconstruct_equity_holdings(target_symbols=["SPY"]), {"SPY": Decimal("2")})
        self.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
