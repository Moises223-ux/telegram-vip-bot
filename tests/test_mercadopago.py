import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from mercadopago import MercadoPagoClient, MercadoPagoError, extract_pix_data


class FakeMPHandler(BaseHTTPRequestHandler):
    requests_seen: list[dict] = []
    next_status = 201
    next_response: dict = {}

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

    def do_PUT(self):
        self._handle("PUT")


class MercadoPagoClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), FakeMPHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        FakeMPHandler.requests_seen = []
        FakeMPHandler.next_status = 201
        FakeMPHandler.next_response = {}
        self.client = MercadoPagoClient("APP_USR-token", base_url=self.base_url, timeout=5)

    def test_create_pix_payment_request(self) -> None:
        FakeMPHandler.next_response = {
            "id": 123456,
            "status": "pending",
            "point_of_interaction": {
                "transaction_data": {
                    "qr_code": "000201PIX",
                    "qr_code_base64": "AAAA",
                    "ticket_url": "https://mp/ticket",
                }
            },
        }
        result = self.client.create_pix_payment(
            amount_cents=2990,
            description="Acesso aos vídeos",
            external_reference="PIX-ABCD1234",
            payer_email="user10@telegram.org",
            expiration_minutes=30,
            idempotency_key="PIX-ABCD1234",
        )
        self.assertEqual(result["id"], 123456)
        req = FakeMPHandler.requests_seen[-1]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/v1/payments")
        self.assertEqual(req["headers"]["authorization"], "Bearer APP_USR-token")
        self.assertEqual(req["headers"]["x-idempotency-key"], "PIX-ABCD1234")
        self.assertEqual(req["headers"]["content-type"], "application/json")
        body = req["body"]
        self.assertEqual(body["transaction_amount"], 29.9)
        self.assertEqual(body["payment_method_id"], "pix")
        self.assertEqual(body["external_reference"], "PIX-ABCD1234")
        self.assertEqual(body["payer"], {"email": "user10@telegram.org"})
        self.assertEqual(body["description"], "Acesso aos vídeos")
        self.assertRegex(body["date_of_expiration"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.000-03:00$")

        code, base64_qr, ticket_url = extract_pix_data(result)
        self.assertEqual(code, "000201PIX")
        self.assertEqual(base64_qr, "AAAA")
        self.assertEqual(ticket_url, "https://mp/ticket")

    def test_get_and_cancel_payment(self) -> None:
        FakeMPHandler.next_status = 200
        FakeMPHandler.next_response = {"id": 777, "status": "approved"}
        payment = self.client.get_payment("777")
        self.assertEqual(payment["status"], "approved")
        req = FakeMPHandler.requests_seen[-1]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["path"], "/v1/payments/777")
        self.assertEqual(req["headers"]["authorization"], "Bearer APP_USR-token")

        FakeMPHandler.next_response = {"id": 777, "status": "cancelled"}
        cancelled = self.client.cancel_payment(777)
        self.assertEqual(cancelled["status"], "cancelled")
        req = FakeMPHandler.requests_seen[-1]
        self.assertEqual(req["method"], "PUT")
        self.assertEqual(req["path"], "/v1/payments/777")
        self.assertEqual(req["body"], {"status": "cancelled"})

    def test_error_message_and_causes(self) -> None:
        FakeMPHandler.next_status = 400
        FakeMPHandler.next_response = {
            "message": "Invalid payment",
            "error": "bad_request",
            "cause": [{"description": "payer.email is required"}],
        }
        with self.assertRaises(MercadoPagoError) as ctx:
            self.client.create_pix_payment(
                amount_cents=100,
                description="x",
                external_reference="PIX-1",
                payer_email="a@b.com",
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("Invalid payment", ctx.exception.message)
        self.assertIn("payer.email is required", ctx.exception.message)

    def test_extract_pix_data_empty(self) -> None:
        self.assertEqual(extract_pix_data({}), (None, None, None))


if __name__ == "__main__":
    unittest.main()
