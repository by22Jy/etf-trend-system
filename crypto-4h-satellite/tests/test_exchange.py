import unittest
from decimal import Decimal as D
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from exchange.binance_spot import (
    BinanceApiError, BinanceSpotClient, build_client_order_id, floor_to_step,
    format_decimal, round_price_to_tick,
)
from settings import BAR_MS, Settings


def response(data, status=200):
    return Mock(status_code=status, headers={}, json=Mock(return_value=data))


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(requests.Session, "request"))
        self.sleep = self.enterContext(patch("exchange.binance_spot.time.sleep"))
        self.client = BinanceSpotClient(Settings(api_key="test-key", api_secret="test-secret",
                                                 base_url="https://exchange.invalid"))

    def request_paths(self):
        return [(call.args[0], urlsplit(call.args[1]).path) for call in self.http.call_args_list]

    def place_order(self):
        return self.client.place_ioc_limit_order("BTCUSDT", "BUY", D("0.0100"), D("123.450"), "c4h_test_B")

    def test_exact_hmac_and_signed_order_parameter_order(self):
        self.http.side_effect = [response({"serverTime": 1000}), response({"status": "FILLED"})]
        with patch("exchange.binance_spot.time.time_ns", return_value=1_000_000_000):
            self.assertEqual(self.place_order(), {"status": "FILLED"})
        self.assertEqual(self.request_paths(), [("GET", "/api/v3/time"), ("POST", "/api/v3/order")])
        kwargs = self.http.call_args.kwargs
        # Fixed HMAC-SHA256 vector for this ordered query and the literal key test-secret.
        self.assertEqual(kwargs["params"], "symbol=BTCUSDT&side=BUY&type=LIMIT&timeInForce=IOC&"
                         "quantity=0.01&price=123.45&newClientOrderId=c4h_test_B&recvWindow=10000&"
                         "timestamp=1000&signature=1f1fa57bd52720599a78cc65962753174debeae89528a1caed4f3e4836514b2b")
        self.assertEqual(kwargs["headers"], {"X-MBX-APIKEY": "test-key"})
        self.assertFalse(kwargs["allow_redirects"])

    def test_clock_calibration_and_timestamp_error_retry_only_once(self):
        skew = response({"code": -1021}, 400)
        for retry_response in (response({"balances": []}), skew):
            with self.subTest(status=retry_response.status_code):
                self.http.reset_mock()
                client = BinanceSpotClient(self.client.settings)
                self.http.side_effect = [response({"serverTime": 2000}), skew,
                                         response({"serverTime": 3500}), retry_response]
                with patch("exchange.binance_spot.time.time_ns", side_effect=[v * 10**6 for v in
                           (1000, 1020, 1030, 1100, 1140, 1150)]):
                    if retry_response is skew:
                        with self.assertRaises(BinanceApiError) as caught:
                            client.get_account_balances()
                        self.assertEqual(caught.exception.code, -1021)
                    else:
                        self.assertEqual(client.get_account_balances()["USDT"]["total"], 0)
                self.assertEqual(self.request_paths(), [("GET", "/api/v3/time"), ("GET", "/api/v3/account")] * 2)
                first, retry = (parse_qs(self.http.call_args_list[i].kwargs["params"]) for i in (1, 3))
                self.assertEqual((first["timestamp"], retry["timestamp"]), (["2020"], ["3530"]))
                self.assertNotEqual(first["signature"], retry["signature"])
        self.sleep.assert_not_called()

    def test_order_post_never_retries_ambiguous_transport_or_server_failure(self):
        for failure in (requests.Timeout(), requests.ConnectionError(), response({}, 503)):
            with self.subTest(failure=failure):
                self.http.reset_mock()
                self.http.side_effect = [response({"serverTime": 1000}), failure]
                self.client.get_server_time_ms()
                self.http.reset_mock()
                with self.assertRaises(BinanceApiError):
                    self.place_order()
                self.assertEqual(self.request_paths(), [("POST", "/api/v3/order")])
        self.sleep.assert_not_called()

    def test_get_retries_connection_and_server_errors_with_backoff(self):
        self.http.side_effect = [requests.ConnectionError(), response({}, 503), response({})]
        self.assertTrue(self.client.ping())
        self.assertEqual(self.request_paths(), [("GET", "/api/v3/ping")] * 3)
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(0.5,), (1.0,)])

    def test_get_retry_limit(self):
        self.http.return_value = response({}, 503)
        with self.assertRaises(BinanceApiError) as caught:
            self.client.ping()
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_4h_klines_exclude_open_and_close_time_equal_to_sampled_clock(self):
        rows = [[i * BAR_MS, "100", "104", "99", "103", "3.5", (i + 1) * BAR_MS - 1] for i in range(4)]
        self.http.side_effect = [response({"serverTime": 3 * BAR_MS - 1}), response(rows)]
        self.assertEqual(self.client.get_klines_4h("BTCUSDT", limit=2), [
            {"open_time": i * BAR_MS, "close_time": (i + 1) * BAR_MS - 1,
             "open": 100.0, "high": 104.0, "low": 99.0, "close": 103.0, "volume": 3.5}
            for i in range(2)
        ])
        self.assertEqual(self.request_paths(), [("GET", "/api/v3/time"), ("GET", "/api/v3/klines")])
        self.assertEqual(parse_qs(self.http.call_args.kwargs["params"]),
                         {"symbol": ["BTCUSDT"], "interval": ["4h"], "limit": ["4"]})

    def test_lookup_returns_none_only_for_order_not_found(self):
        self.http.side_effect = [response({"serverTime": 1000}), response({"code": -2013}, 400),
                                 response({"code": -2015}, 401)]
        self.assertIsNone(self.client.get_order_by_client_id("BTCUSDT", "c4h_test_B"))
        with self.assertRaises(BinanceApiError) as caught:
            self.client.get_order_by_client_id("BTCUSDT", "c4h_test_B")
        self.assertEqual((caught.exception.status_code, caught.exception.code), (401, -2015))
        params = parse_qs(self.http.call_args.kwargs["params"])
        self.assertEqual((params["symbol"], params["origClientOrderId"]), (["BTCUSDT"], ["c4h_test_B"]))

    def test_simple_earn_probe_handles_unsupported_or_malformed_response(self):
        product = {"asset": "USDT", "canPurchase": True, "productId": "USDT001",
                   "latestAnnualPercentageRate": "0.025"}
        good_products = response({"rows": [product]})
        empty_positions = response({"rows": []})
        cases = {
            "subaccount denied": [response({"code": -2015, "msg": "Subaccount unsupported"}, 403)],
            "missing product rows": [response({}), empty_positions],
            "missing position rows": [good_products, response({})],
            "wrong product ID type": [response({"rows": [{**product, "productId": None}]}), empty_positions],
            "invalid APR": [response({"rows": [{**product, "latestAnnualPercentageRate": "oops"}]}), empty_positions],
            "nonfinite APR": [response({"rows": [{**product, "latestAnnualPercentageRate": "NaN"}]}), empty_positions],
            "nonfinite amount": [good_products, response({"rows": [{"totalAmount": "Infinity"}]})],
            "missing amount": [good_products, response({"rows": [{}]})],
        }
        for name, replies in cases.items():
            with self.subTest(name=name):
                self.http.side_effect = [response({"serverTime": 1000}), *replies]
                earn = BinanceSpotClient(self.client.settings).probe_simple_earn_usdt()
                self.assertFalse(earn["supported"])
                self.assertIsNone(earn["product_id"])
                self.assertEqual(earn["position_usdt"], 0)
                self.assertTrue(earn["reason"])

    def test_simple_earn_probe_uses_purchasable_product_and_sums_positions(self):
        self.http.side_effect = [response({"serverTime": 1000}), response({"rows": [
            {"asset": "USDT", "canPurchase": False, "productId": "old", "latestAnnualPercentageRate": "0.01"},
            {"asset": "USDT", "canPurchase": True, "productId": "active", "latestAnnualPercentageRate": "0.025"},
        ]}), response({"rows": [{"totalAmount": "2.5"}, {"totalAmount": "10"}]})]
        self.assertEqual(self.client.probe_simple_earn_usdt(), {
            "supported": True, "product_id": "active", "apr": 0.025, "position_usdt": 12.5, "reason": "",
        })
        self.assertTrue(all(method == "GET" for method, _ in self.request_paths()))

    def test_floor_and_side_specific_tick_rounding(self):
        self.assertEqual(floor_to_step(D("2.49999999999999999999999999999"), D("0.05")), D("2.45"))
        self.assertEqual(floor_to_step(D("2.50"), D("0.05")), D("2.50"))
        self.assertEqual(round_price_to_tick(D("10.023"), D("0.05"), "BUY"), D("10.05"))
        self.assertEqual(round_price_to_tick(D("10.023"), D("0.05"), "SELL"), D("10.00"))

    def test_decimal_format_plain_and_without_trailing_zeros(self):
        for value, expected in [("1E-8", "0.00000001"), ("1E+5", "100000"), ("-10.0100", "-10.01"), ("-0.00", "0")]:
            with self.subTest(value=value):
                self.assertEqual(format_decimal(D(value)), expected)

    def test_client_order_id_is_deterministic_and_valid(self):
        bar = 1_765_123_200_000
        cid = build_client_order_id(bar, "BTCUSDT", "BUY")
        self.assertRegex(cid, r"\A[A-Za-z0-9_]{1,36}\Z")
        self.assertEqual(cid, "c4h_1765123200000_BTCUSDT_B")
        self.assertEqual(cid, build_client_order_id(bar, "btcusdt", "buy"))
        self.assertEqual(len({cid, build_client_order_id(bar, "BTCUSDT", "SELL"),
                              build_client_order_id(bar + BAR_MS, "BTCUSDT", "BUY"),
                              build_client_order_id(bar, "SOLUSDT", "BUY")}), 4)
