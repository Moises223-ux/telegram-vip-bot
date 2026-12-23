import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from config import load_config
from pushinpay import (
    PushinPayClient,
    PushinPayError,
    extract_expiration_timestamp,
    extract_pix_code,
)


class FakePushinPayHandler(BaseHTTPRequestHandler):
    requests_seen: list[dict] = []
    next_status = 200
    next_response: object = {}

    def log_message(self, *args):  # silencia log do servidor de teste
        pass

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        type(self).requests_seen.append(
            {
                "method": method,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        payload = json.dumps(type(self).next_response).encode()
        self.send_response(type(self).next_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class PushinPayClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), FakePushinPayHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        FakePushinPayHandler.requests_seen = []
        FakePushinPayHandler.next_status = 200
        FakePushinPayHandler.next_response = {}
        self.client = PushinPayClient("pp-token", base_url=self.base_url, timeout=5)

    def test_create_charge_request_and_response(self) -> None:
        FakePushinPayHandler.next_response = {
            "id": "uuid-charge-1",
            "status": "created",
            "value": 2990,
            "qr_code": "000201PIX",
            "qr_code_base64": "ZmFrZQ==",
        }
        result = self.client.create_pix_charge(
            amount_cents=2990,
            description="Acesso VIP (30 dias)",
        )
        self.assertEqual(result["id"], "uuid-charge-1")
        self.assertEqual(result["qr_code"], "000201PIX")
        req = FakePushinPayHandler.requests_seen[-1]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/api/pix/cashIn")
        self.assertEqual(req["headers"]["authorization"], "Bearer pp-token")
        self.assertEqual(req["headers"]["accept"], "application/json")
        self.assertEqual(req["headers"]["content-type"], "application/json")
        self.assertEqual(req["body"], {"value": 2990, "description": "Acesso VIP (30 dias)"})
        self.assertNotIn("webhook_url", req["body"])
        self.assertNotIn("split_rules", req["body"])

    def test_description_is_truncated_and_optional(self) -> None:
        FakePushinPayHandler.next_response = {"id": "x", "status": "created", "qr_code": "000201"}
        self.client.create_pix_charge(amount_cents=100, description="a" * 300)
        self.assertEqual(len(FakePushinPayHandler.requests_seen[-1]["body"]["description"]), 255)
        self.client.create_pix_charge(amount_cents=100)
        self.assertNotIn("description", FakePushinPayHandler.requests_seen[-1]["body"])

    def test_create_charge_rejects_invalid_amount(self) -> None:
        with self.assertRaises(ValueError):
            self.client.create_pix_charge(amount_cents=49)
        with self.assertRaises(ValueError):
            self.client.create_pix_charge(amount_cents=29.9)  # type: ignore[arg-type]
        self.assertEqual(FakePushinPayHandler.requests_seen, [])

    def test_get_transaction_and_not_found(self) -> None:
        FakePushinPayHandler.next_response = {
            "id": "uuid-charge-1",
            "status": "paid",
            "value": 2990,
            "pix_details": {"emv": "000201EMV", "expiration_date": "2026-12-23T12:00:00-03:00"},
        }
        tx = self.client.get_transaction("uuid-charge-1")
        self.assertEqual(tx["status"], "paid")
        req = FakePushinPayHandler.requests_seen[-1]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["path"], "/api/transactions/uuid-charge-1")
        self.assertEqual(req["headers"]["authorization"], "Bearer pp-token")

        FakePushinPayHandler.next_status = 404
        FakePushinPayHandler.next_response = []
        self.assertIsNone(self.client.get_transaction("nao-existe"))
        self.assertEqual(FakePushinPayHandler.requests_seen[-1]["path"], "/api/transactions/nao-existe")

    def test_unauthorized_error_message(self) -> None:
        FakePushinPayHandler.next_status = 401
        FakePushinPayHandler.next_response = {"message": "IP não configurado"}
        with self.assertRaises(PushinPayError) as ctx:
            self.client.create_pix_charge(amount_cents=1000)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("IP não configurado", ctx.exception.message)

    def test_validation_error_message(self) -> None:
        FakePushinPayHandler.next_status = 422
        FakePushinPayHandler.next_response = {"error": "Limite máximo por transação excedido", "detail": "R$ 150,00"}
        with self.assertRaises(PushinPayError) as ctx:
            self.client.create_pix_charge(amount_cents=100000)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("Limite máximo", ctx.exception.message)
        self.assertIn("R$ 150,00", ctx.exception.message)

    def test_extract_helpers(self) -> None:
        self.assertEqual(extract_pix_code({"qr_code": "ABC"}), "ABC")
        self.assertEqual(extract_pix_code({"pix_details": {"emv": "DEF"}}), "DEF")
        self.assertIsNone(extract_pix_code({}))
        self.assertIsNone(extract_pix_code({"qr_code_base64": "AAAA"}))

        ts = extract_expiration_timestamp({"pix_details": {"expiration_date": "2030-01-01T12:00:00-03:00"}})
        expected = int(datetime(2030, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=-3))).timestamp())
        self.assertEqual(ts, expected)
        self.assertEqual(
            extract_expiration_timestamp({"expiration_date": "2030-01-01T15:00:00Z"}),
            int(datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc).timestamp()),
        )
        self.assertIsNone(extract_expiration_timestamp({"pix_details": {"expiration_date": "invalida"}}))
        self.assertIsNone(extract_expiration_timestamp({}))


class PushinPayConfigTests(unittest.TestCase):
    def write_env(self, content: str) -> Path:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
        tmp.write(content)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        return Path(tmp.name)

    def load(self, content: str):
        path = self.write_env(content)
        with patch.dict(os.environ, {}, clear=True):
            return load_config(path)

    def test_pushinpay_token_enables_auto_pix(self) -> None:
        cfg = self.load(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PUSHINPAY_TOKEN=pp-token\n"
        )
        self.assertEqual(cfg.pix_mode, "auto")
        self.assertEqual(cfg.auto_pix_provider, "pushinpay")
        self.assertTrue(cfg.pix_auto)
        self.assertEqual(cfg.pushinpay_base_url, "https://api.pushinpay.com.br")

    def test_both_tokens_prefer_pushinpay(self) -> None:
        cfg = self.load(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PUSHINPAY_TOKEN=pp-token\nMERCADOPAGO_ACCESS_TOKEN=APP_USR-xyz\n"
        )
        self.assertEqual(cfg.auto_pix_provider, "pushinpay")

    def test_explicit_mercadopago_provider(self) -> None:
        cfg = self.load(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PUSHINPAY_TOKEN=pp-token\nMERCADOPAGO_ACCESS_TOKEN=APP_USR-xyz\n"
            "PIX_PROVIDER=mercadopago\n"
        )
        self.assertEqual(cfg.auto_pix_provider, "mercadopago")

    def test_explicit_pushinpay_requires_token(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PIX_MODE=auto\nPIX_PROVIDER=pushinpay\nMERCADOPAGO_ACCESS_TOKEN=APP_USR-xyz\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config(path)
        self.assertIn("PUSHINPAY_TOKEN", str(ctx.exception))

    def test_auto_without_any_token_mentions_both_providers(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\nPIX_MODE=auto\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config(path)
        msg = str(ctx.exception)
        self.assertIn("PUSHINPAY_TOKEN", msg)
        self.assertIn("MERCADOPAGO_ACCESS_TOKEN", msg)

    def test_invalid_provider_is_rejected(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PIX_PROVIDER=outro\nPUSHINPAY_TOKEN=pp-token\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config(path)
        self.assertIn("PIX_PROVIDER", str(ctx.exception))

    def test_sandbox_base_url(self) -> None:
        cfg = self.load(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "PUSHINPAY_TOKEN=pp-token\n"
            "PUSHINPAY_BASE_URL=https://api-sandbox.pushinpay.com.br/\n"
        )
        self.assertEqual(cfg.pushinpay_base_url, "https://api-sandbox.pushinpay.com.br")


if __name__ == "__main__":
    unittest.main()
