import unittest
from unittest.mock import Mock, patch
from io import BytesIO
from urllib.error import HTTPError
from alfred.integration_smoke import check_openai, check_alpaca, SmokeError, CI_MODEL

from alfred.alpaca import http_transport

class IntegrationSmokeTests(unittest.TestCase):
    def test_openai_request_is_fixed_and_bounded(self):
        transport=Mock(return_value={"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}]})
        check_openai({"OPENAI_API_KEY":"fake"},transport)
        transport.assert_called_once()
        method,url,headers,body=transport.call_args.args
        self.assertEqual((method,url),("POST","https://api.openai.com/v1/responses"))
        self.assertEqual(headers["Authorization"],"Bearer fake")
        self.assertEqual(body["model"],"gpt-6-luna")
        self.assertEqual(CI_MODEL,"gpt-6-luna")
        self.assertEqual(body["reasoning"],{"effort":"none"})
        self.assertLessEqual(body["max_output_tokens"],32)
        self.assertFalse(body["store"])
        self.assertNotIn("tools",body)
        self.assertLess(len(body["input"]),100)

    def test_openai_no_fallback_or_retry(self):
        transport=Mock(side_effect=RuntimeError("sensitive-value"))
        with self.assertRaises(SmokeError) as ctx:
            check_openai({"OPENAI_API_KEY":"fake"},transport)
        self.assertNotIn("sensitive-value",str(ctx.exception))
        transport.assert_called_once()

    def test_openai_http_errors_have_safe_diagnostics(self):
        for status, code, expected in (
            (401, "invalid_api_key", "HTTP 401"),
            (404, "model_not_found", "model_not_found"),
            (429, "insufficient_quota", "insufficient_quota"),
            (429, "credit_balance_exhausted", "credit_balance_exhausted"),
            (429, "rate_limit_exceeded", "rate_limit_exceeded"),
            (400, "secret-untrusted-code", "HTTP 400"),
        ):
            with self.subTest(status=status, code=code):
                payload = ('{"error":{"code":"' + code + '","message":"secret-body"}}').encode()
                error = HTTPError("https://api.openai.com/v1/responses", status,
                                  "secret-reason", {}, BytesIO(payload))
                with patch("alfred.alpaca.build_opener") as opener:
                    opener.return_value.open.side_effect = error
                    with self.assertRaises(SmokeError) as ctx:
                        check_openai({"OPENAI_API_KEY":"fake-key"}, http_transport)
                    opener.return_value.open.assert_called_once()
                message = str(ctx.exception)
                self.assertIn(expected, message)
                self.assertNotIn("secret", message)
                self.assertNotIn("fake-key", message)

    def test_openai_accepts_nonempty_text_for_connectivity(self):
        transport = Mock(return_value={"status":"completed","output":[
            {"type":"message","content":[{"type":"output_text","text":"OK."}]}]})
        check_openai({"OPENAI_API_KEY":"fake"}, transport)
        transport.assert_called_once()

    def test_openai_empty_or_refusal_still_fails(self):
        for part in ({"type":"output_text","text":" "},
                     {"type":"refusal","refusal":"not available"}):
            transport = Mock(return_value={"status":"completed","output":[
                {"type":"message","content":[part]}]})
            with self.assertRaisesRegex(SmokeError, "no usable text"):
                check_openai({"OPENAI_API_KEY":"fake"}, transport)
            transport.assert_called_once()

    def test_openai_rejects_incomplete_response(self):
        transport=Mock(return_value={"status":"incomplete","output":[]})
        with self.assertRaises(SmokeError):
            check_openai({"OPENAI_API_KEY":"fake"},transport)

    def test_openai_missing_key_never_calls_api(self):
        transport=Mock()
        with self.assertRaises(SmokeError):
            check_openai({},transport)
        transport.assert_not_called()

    def test_alpaca_only_reads_paper_account(self):
        transport=Mock(return_value={"id":"account","status":"ACTIVE"})
        check_alpaca({"ALPACA_PAPER_KEY":"paper","ALPACA_PAPER_SECRET":"secret",
                      "ALPACA_LIVE_KEY":"live","TRADING_MODE":"live"},transport)
        transport.assert_called_once()
        method,url,headers,body=transport.call_args.args
        self.assertEqual((method,url),("GET","https://paper-api.alpaca.markets/v2/account"))
        self.assertEqual(headers["APCA-API-KEY-ID"],"paper")
        self.assertIsNone(body)

    def test_alpaca_missing_secret_fails_closed(self):
        transport=Mock()
        with self.assertRaises(SmokeError):
            check_alpaca({"ALPACA_PAPER_KEY":"fake"},transport)
        transport.assert_not_called()
