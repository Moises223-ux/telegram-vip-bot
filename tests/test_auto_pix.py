import html
import json
import os
import re
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from bot import VideoSalesBot
from config import Config, load_config
from mercadopago import MercadoPagoError
from pix import build_pix_payload


class FakeMP:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.statuses: dict[str, str] = {}
        self.cancelled: list[str] = []
        self.fail_create = False
        self.next_id = 700

    def create_pix_payment(self, **kwargs):
        if self.fail_create:
            raise MercadoPagoError(400, "Invalid access token")
        self.created.append(kwargs)
        pid = str(self.next_id)
        self.next_id += 1
        self.statuses[pid] = "pending"
        code = build_pix_payload(
            key="80c825b7-c1ce-485c-a8c4-58898b5e0583",
            name="Cleide Pereira",
            city="Sao Paulo",
            amount_cents=kwargs.get("amount_cents", 2990),
            txid=f"MPQR{pid}",
        )
        return {
            "id": int(pid),
            "status": "pending",
            "date_of_expiration": "2030-01-01T12:00:00.000-03:00",
            "point_of_interaction": {
                "transaction_data": {
                    "qr_code": code,
                    "qr_code_base64": "ZmFrZS1xci1pbWFnZQ==",
                    "ticket_url": "https://mp.example/ticket/" + pid,
                }
            },
        }

    def get_payment(self, payment_id):
        return {"id": int(payment_id), "status": self.statuses.get(str(payment_id), "pending")}

    def cancel_payment(self, payment_id):
        pid = str(payment_id)
        if self.statuses.get(pid) == "approved":
            raise MercadoPagoError(400, "Payment cannot be cancelled")
        self.statuses[pid] = "cancelled"
        self.cancelled.append(pid)
        return {"id": int(pid), "status": "cancelled"}


class AutoPixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            bot_token="123:test",
            admin_ids={1},
            channel_id=-100999,
            price_brl_cents=2990,
            price_stars=100,
            subscription_days=30,
            invite_ttl_hours=24,
            payment_methods=("stars", "pix"),
            pix_mode="auto",
            mercadopago_access_token="APP_USR-test-token",
            pix_expiration_minutes=30,
            db_path=os.path.join(self.tmp.name, "bot.db"),
        )
        self.bot = VideoSalesBot(self.cfg)
        self.api = self._fake_api()
        self.mp = FakeMP()
        self.bot.api = self.api
        self.bot.mp = self.mp
        self._cb_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _fake_api(self):
        from tests.test_bot_flow import FakeAPI

        return FakeAPI()

    def user(self, uid: int = 10) -> dict:
        return {"id": uid, "first_name": "Ana", "username": "ana"}

    def send_text(self, uid: int, text: str) -> None:
        self.bot.handle_message(
            {"chat": {"id": uid, "type": "private"}, "from": self.user(uid), "text": text}
        )

    def click(self, uid: int, data: str) -> None:
        self._cb_counter += 1
        self.bot.handle_callback(
            {
                "id": f"cb{self._cb_counter}",
                "from": self.user(uid),
                "data": data,
                "message": {"chat": {"id": uid, "type": "private"}, "message_id": 10},
            }
        )

    def messages_to(self, chat_id: int) -> list[dict]:
        return [m for m in self.api.messages if m["chat_id"] == chat_id]

    def buttons(self, message: dict) -> list[str]:
        markup = message.get("markup") or {}
        return [
            btn.get("callback_data") or btn.get("url", "")
            for row in markup.get("inline_keyboard", [])
            for btn in row
        ]

    def create_order(self) -> dict:
        self.send_text(10, "/start")
        self.click(10, "pay:pix")
        orders = self.bot.db.list_pending_auto_pix()
        self.assertEqual(len(orders), 1)
        return orders[0]

    def test_auto_pix_offer_and_payment_message(self) -> None:
        self.send_text(10, "/start")
        start_msg = self.messages_to(10)[-1]
        self.assertIn("liberação automática", start_msg["text"])

        order = self.create_order()
        self.assertEqual(order["provider"], "mercadopago")
        self.assertEqual(order["provider_payment_id"], "700")
        self.assertEqual(len(self.mp.created), 1)
        created = self.mp.created[0]
        self.assertEqual(created["amount_cents"], 2990)
        self.assertEqual(created["external_reference"], order["id"])
        self.assertIn("user10", created["payer_email"])
        self.assertEqual(created["expiration_minutes"], 30)

        qr_msg, pix_msg = self.messages_to(10)[-2:]
        self.assertTrue(qr_msg.get("photo"))
        self.assertIn("Liberação automática", qr_msg["text"])
        self.assertIn("R$ 29,90", qr_msg["text"])
        self.assertNotIn("000201", qr_msg["text"])
        self.assertIn("Pix Copia e Cola", pix_msg["text"])
        self.assertIn("Expira em 30 minutos", pix_msg["text"])
        shown_code = self.shown_pix_code(pix_msg)
        self.assertIn("5903PIX", shown_code)
        self.assertIn("6006BRASIL", shown_code)
        self.assertIn("MPQR700", shown_code)
        joined = "\n".join(m["text"] for m in self.messages_to(10)).upper()
        self.assertNotIn("CLEIDE", joined)
        self.assertNotIn("SAO PAULO", joined)
        self.assertIn(f"checkpix:{order['id']}", self.buttons(pix_msg))
        self.assertIn(f"cancel_user:{order['id']}", self.buttons(pix_msg))
        copy_buttons = [
            btn
            for row in pix_msg["markup"]["inline_keyboard"]
            for btn in row
            if "copy_text" in btn
        ]
        self.assertEqual(len(copy_buttons), 1)
        self.assertEqual(copy_buttons[0]["copy_text"]["text"], shown_code)
        self.assertIsNone(self.bot.db.get_entitlement(10))
        self.assertEqual(self.api.invites, [])

    def shown_pix_code(self, message: dict) -> str:
        match = re.search(r"<code>(.*?)</code>", message["text"])
        self.assertIsNotNone(match)
        return html.unescape(match.group(1))

    def test_auto_pix_never_uses_unsanitized_mp_qr_image(self) -> None:
        with patch("bot.qr_png", return_value=None):
            self.send_text(10, "/start")
            self.click(10, "pay:pix")
        msgs = self.messages_to(10)
        self.assertFalse(any(m.get("photo") for m in msgs))
        code_msg = msgs[-1]
        self.assertIn("Pix Copia e Cola", code_msg["text"])
        self.assertIn("5903PIX", self.shown_pix_code(code_msg))

    def test_auto_pix_hides_holder_name_and_city_from_code(self) -> None:
        from pix import build_pix_payload

        real_code = build_pix_payload(
            key="80c825b7-c1ce-485c-a8c4-58898b5e0583",
            name="Cleide Pereira",
            city="Sao Paulo",
            amount_cents=2990,
            txid="PIX123",
        )
        original_create = self.mp.create_pix_payment

        def create_with_real_code(**kwargs):
            payment = original_create(**kwargs)
            payment["point_of_interaction"]["transaction_data"]["qr_code"] = real_code
            payment["point_of_interaction"]["transaction_data"]["qr_code_base64"] = ""
            return payment

        self.mp.create_pix_payment = create_with_real_code
        self.send_text(10, "/start")
        self.click(10, "pay:pix")
        msgs = self.messages_to(10)
        joined = "\n".join(m["text"] for m in msgs).upper()
        self.assertNotIn("CLEIDE", joined)
        self.assertNotIn("SAO PAULO", joined)
        code_msg = msgs[-1]
        shown_code = self.shown_pix_code(code_msg)
        self.assertIn("5903PIX", shown_code)
        self.assertIn("6006BRASIL", shown_code)
        copy_button = code_msg["markup"]["inline_keyboard"][0][0]
        self.assertEqual(copy_button["copy_text"]["text"], shown_code)

    def test_auto_pix_releases_only_when_mp_says_approved(self) -> None:
        order = self.create_order()
        pid = order["provider_payment_id"]

        # Ainda pendente: polling não libera nada.
        self.bot.process_auto_pix_orders()
        self.assertEqual(self.bot.db.get_order(order["id"])["status"], "pending")
        self.assertIsNone(self.bot.db.get_entitlement(10))
        self.assertEqual(self.api.invites, [])

        # Banco aprovou: polling libera automaticamente, sem ação do admin.
        self.mp.statuses[pid] = "approved"
        self.bot.process_auto_pix_orders()
        paid = self.bot.db.get_order(order["id"])
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["charge_id"], "mp-700")
        ent = self.bot.db.get_entitlement(10)
        self.assertEqual(ent["active"], 1)
        self.assertEqual(len(self.api.invites), 1)
        self.assertTrue(any("Nova venda confirmada" in m["text"] for m in self.messages_to(1)))
        self.assertTrue(
            any("Pix automático (Mercado Pago)" in m["text"] for m in self.messages_to(1))
        )
        link_msgs = [
            m for m in self.messages_to(10)
            if any(url.startswith("https://t.me/+test") for url in self.buttons(m))
        ]
        self.assertEqual(len(link_msgs), 1)

        # Polling seguinte não duplica a liberação.
        self.bot.process_auto_pix_orders()
        self.assertEqual(len(self.api.invites), 1)

    def test_checkpix_button_checks_status(self) -> None:
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]

        self.click(10, f"checkpix:{oid}")
        self.assertIn("Ainda não identificamos", self.api.answered[-1][2] or "")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")
        self.assertIsNone(self.bot.db.get_entitlement(10))

        self.mp.statuses[pid] = "approved"
        self.click(10, f"checkpix:{oid}")
        self.assertIn("Pagamento confirmado", self.api.answered[-1][2] or "")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "paid")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 1)
        self.assertEqual(len(self.api.invites), 1)

        self.click(10, f"checkpix:{oid}")
        self.assertIn("já confirmado", self.api.answered[-1][2] or "")
        self.assertEqual(len(self.api.invites), 1)

    def test_cancel_auto_pix_cancels_at_mercadopago(self) -> None:
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]
        self.click(10, f"cancel_user:{oid}")
        self.assertEqual(self.mp.cancelled, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "cancelled")
        self.assertTrue(any("cancelado" in e[2] for e in self.api.edited))

        # Admin cancela outro pedido: também cancela no MP.
        self.send_text(10, "/pix")
        orders = self.bot.db.list_pending_auto_pix()
        self.assertEqual(len(orders), 1)
        second = orders[0]
        self.send_text(1, f"/cancel {second['id']}")
        self.assertIn(second["provider_payment_id"], self.mp.cancelled)
        self.assertEqual(self.bot.db.get_order(second["id"])["status"], "cancelled")

    def test_expired_auto_pix_is_cancelled_and_notified(self) -> None:
        order = self.create_order()
        oid = order["id"]
        self.bot.db.update_order_provider(oid, expires_at=int(time.time()) - 10)
        self.bot.process_auto_pix_orders()
        self.assertEqual(self.mp.cancelled, [order["provider_payment_id"]])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "expired")
        self.assertTrue(any("expirou" in m["text"] for m in self.messages_to(10)))

    def test_mp_cancelled_status_marks_order_expired(self) -> None:
        order = self.create_order()
        self.mp.statuses[order["provider_payment_id"]] = "cancelled"
        self.bot.process_auto_pix_orders()
        self.assertEqual(self.bot.db.get_order(order["id"])["status"], "expired")
        self.assertTrue(any("cancelado ou expirou" in m["text"] for m in self.messages_to(10)))

    def test_create_failure_notifies_user_and_admin(self) -> None:
        self.mp.fail_create = True
        self.send_text(10, "/start")
        self.click(10, "pay:pix")
        self.assertEqual(self.bot.db.list_pending_auto_pix(), [])
        self.assertTrue(any("Não consegui gerar o Pix" in m["text"] for m in self.messages_to(10)))
        self.assertTrue(any("Falha ao criar Pix automático" in m["text"] for m in self.messages_to(1)))


class ConfigPixModeTests(unittest.TestCase):
    def write_env(self, content: str) -> str:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
        tmp.write(content)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        return tmp.name

    def test_token_auto_enables_auto_pix(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\nMERCADOPAGO_ACCESS_TOKEN=APP_USR-xyz\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(__import__("pathlib").Path(path))
        self.assertEqual(cfg.pix_mode, "auto")
        self.assertTrue(cfg.pix_auto)
        self.assertTrue(cfg.pix_enabled)

    def test_manual_pix_without_token(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\nPIX_KEY=abc@def.com\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(__import__("pathlib").Path(path))
        self.assertEqual(cfg.pix_mode, "manual")
        self.assertTrue(cfg.pix_manual)
        self.assertFalse(cfg.pix_auto)

    def test_explicit_auto_without_token_is_invalid(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\nPIX_MODE=auto\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config(__import__("pathlib").Path(path))
        self.assertIn("MERCADOPAGO_ACCESS_TOKEN", str(ctx.exception))

    def test_manual_mode_ignores_token(self) -> None:
        path = self.write_env(
            "BOT_TOKEN=123:abc\nADMIN_IDS=1\nCHANNEL_ID=-100123\n"
            "MERCADOPAGO_ACCESS_TOKEN=APP_USR-xyz\nPIX_MODE=manual\nPIX_KEY=abc@def.com\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(__import__("pathlib").Path(path))
        self.assertTrue(cfg.pix_manual)
        self.assertFalse(cfg.pix_auto)


if __name__ == "__main__":
    unittest.main()
