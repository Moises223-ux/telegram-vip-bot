import html
import os
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from bot import VideoSalesBot
from config import Config
from pix import build_pix_payload
from pushinpay import PUSHINPAY_STATUS_CHECK_INTERVAL, PushinPayError
from tests.test_bot_flow import FakeAPI


class FakePP:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.statuses: dict[str, str] = {}
        self.queries: list[str] = []
        self.fail_create = False
        self.next_num = 900

    def create_pix_charge(self, **kwargs):
        if self.fail_create:
            raise PushinPayError(422, "Limite máximo por transação excedido")
        self.created.append(kwargs)
        pid = f"pp-{self.next_num}"
        self.next_num += 1
        self.statuses[pid] = "created"
        code = build_pix_payload(
            key="chave-pushinpay@exemplo.com",
            name="Fulano Titular",
            city="Sao Paulo",
            amount_cents=kwargs.get("amount_cents", 2990),
            txid=f"PP{self.next_num}",
        )
        return {
            "id": pid,
            "status": "created",
            "value": kwargs.get("amount_cents", 2990),
            "qr_code": code,
            "qr_code_base64": "ZmFrZS1xci1pbWFnZQ==",
        }

    def get_transaction(self, transaction_id):
        pid = str(transaction_id)
        self.queries.append(pid)
        return {
            "id": pid,
            "status": self.statuses.get(pid, "created"),
            "value": 2990,
        }


class PushinPayFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            bot_token="123:test",
            admin_ids={1},
            channel_id=-100999,
            price_brl_cents=2990,
            price_stars=0,
            subscription_days=30,
            invite_ttl_hours=24,
            payment_methods=("pix",),
            pix_mode="auto",
            pushinpay_token="pp-test-token",
            pix_expiration_minutes=30,
            db_path=os.path.join(self.tmp.name, "bot.db"),
        )
        self.bot = VideoSalesBot(self.cfg)
        self.api = FakeAPI()
        self.pp = FakePP()
        self.bot.api = self.api
        self.bot.pp = self.pp
        self._cb_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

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

    def shown_pix_code(self, message: dict) -> str:
        match = re.search(r"<code>(.*?)</code>", message["text"])
        self.assertIsNotNone(match)
        return html.unescape(match.group(1))

    def create_order(self) -> dict:
        orders = self.bot.db.list_pending_auto_pix()
        self.assertEqual(len(orders), 1)
        return orders[0]

    def open_age_gate_and_confirm(self) -> None:
        self.send_text(10, "/start")
        self.click(10, "pay:pix")
        self.click(10, "age_ok:pix")

    def test_age_gate_blocks_pix_until_confirmation(self) -> None:
        self.send_text(10, "/start")
        start_msg = self.messages_to(10)[-1]
        self.assertIn("liberação automática", start_msg["text"])
        self.assertIn("PushinPay", start_msg["text"])
        self.assertIn("processadora de pagamentos", start_msg["text"])

        self.click(10, "pay:pix")
        self.assertEqual(self.pp.created, [])
        self.assertEqual(self.bot.db.list_pending_auto_pix(), [])
        gate = self.messages_to(10)[-1]
        self.assertIn("18 anos ou mais", gate["text"])
        self.assertIn("PushinPay", gate["text"])
        self.assertIn("age_ok:pix", self.buttons(gate))
        self.assertIn("age_cancel", self.buttons(gate))

        self.click(10, "age_cancel")
        self.assertEqual(self.pp.created, [])
        self.assertEqual(self.bot.db.list_pending_auto_pix(), [])
        self.assertTrue(any("cancelada" in e[2] for e in self.api.edited))

        self.click(10, "pay:pix")
        self.click(10, "age_ok:pix")
        order = self.create_order()
        self.assertEqual(order["provider"], "pushinpay")
        self.assertEqual(order["provider_payment_id"], "pp-900")
        self.assertEqual(order["age_confirmed"], 1)
        self.assertEqual(len(self.pp.created), 1)
        self.assertEqual(self.pp.created[0]["amount_cents"], 2990)
        self.assertIn("Acesso aos vídeos", self.pp.created[0]["description"])

        qr_msg, pix_msg = self.messages_to(10)[-2:]
        self.assertTrue(qr_msg.get("photo"))
        self.assertIn("Liberação automática", qr_msg["text"])
        self.assertIn("R$ 29,90", qr_msg["text"])
        self.assertIn("PushinPay", qr_msg["text"])
        self.assertNotIn("000201", qr_msg["text"])
        self.assertIn("Pix Copia e Cola", pix_msg["text"])
        self.assertIn("Expira em 30 minutos", pix_msg["text"])
        self.assertIn("processadora de pagamentos", pix_msg["text"])
        shown_code = self.shown_pix_code(pix_msg)
        self.assertIn("5903PIX", shown_code)
        self.assertIn("6006BRASIL", shown_code)
        joined = "\n".join(m["text"] for m in self.messages_to(10)).upper()
        self.assertNotIn("FULANO", joined)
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

        self.send_text(1, "/admin")
        self.assertIn("Pix automático (PushinPay)", self.messages_to(1)[-1]["text"])

    def test_never_uses_provider_base64_qr(self) -> None:
        with patch("bot.qr_png", return_value=None):
            self.open_age_gate_and_confirm()
            self.create_order()
        msgs = self.messages_to(10)
        self.assertFalse(any(m.get("photo") for m in msgs))
        code_msg = msgs[-1]
        self.assertIn("Pix Copia e Cola", code_msg["text"])
        self.assertIn("5903PIX", self.shown_pix_code(code_msg))
        joined = "\n".join(m["text"] for m in msgs)
        self.assertNotIn("ZmFrZS1xci1pbWFnZQ==", joined)
        self.assertNotIn("FULANO", joined.upper())

    def test_polling_respects_one_minute_per_transaction_and_releases(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]

        # Logo após a criação ainda não consulta status.
        self.bot.process_auto_pix_orders()
        self.assertEqual(self.pp.queries, [])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        checked = int(order["provider_checked_at"])
        t_ok = checked + PUSHINPAY_STATUS_CHECK_INTERVAL
        self.bot.process_auto_pix_orders(now=t_ok)
        self.assertEqual(self.pp.queries, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        # Consulta imediata depois é bloqueada pela regra de 1x/minuto.
        self.bot.process_auto_pix_orders(now=t_ok + 1)
        self.assertEqual(self.pp.queries, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        self.pp.statuses[pid] = "paid"
        self.bot.process_auto_pix_orders(now=t_ok + 1)
        self.assertEqual(self.pp.queries, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        # Passado o intervalo, a confirmação libera o acesso automaticamente.
        self.bot.process_auto_pix_orders(now=t_ok + PUSHINPAY_STATUS_CHECK_INTERVAL)
        self.assertEqual(self.pp.queries, [pid, pid])
        paid = self.bot.db.get_order(oid)
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["charge_id"], f"pp-{pid}")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 1)
        self.assertEqual(len(self.api.invites), 1)
        self.assertTrue(any("Nova venda confirmada" in m["text"] for m in self.messages_to(1)))
        self.assertTrue(any("Pix automático (PushinPay)" in m["text"] for m in self.messages_to(1)))

        # Polling seguinte não repete consulta nem liberação.
        self.bot.process_auto_pix_orders(now=t_ok + 3 * PUSHINPAY_STATUS_CHECK_INTERVAL)
        self.assertEqual(self.pp.queries, [pid, pid])
        self.assertEqual(len(self.api.invites), 1)

    def test_checkpix_button_is_throttled_and_confirms(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]

        # Clique logo após criar: não consulta a API (janela de 1 minuto).
        self.click(10, f"checkpix:{oid}")
        self.assertEqual(self.pp.queries, [])
        self.assertIn("Ainda não identificamos", self.api.answered[-1][2] or "")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        # Libera a janela manualmente para testar a consulta.
        self.bot.db.update_order_provider(oid, provider_checked_at=int(time.time()) - 120)
        self.click(10, f"checkpix:{oid}")
        self.assertEqual(self.pp.queries, [pid])
        self.assertIn("Ainda não identificamos", self.api.answered[-1][2] or "")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        # Mesmo se já pagou, novo clique dentro da janela não consulta a API.
        self.pp.statuses[pid] = "paid"
        self.click(10, f"checkpix:{oid}")
        self.assertEqual(self.pp.queries, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "pending")

        self.bot.db.update_order_provider(oid, provider_checked_at=int(time.time()) - 120)
        self.click(10, f"checkpix:{oid}")
        self.assertEqual(self.pp.queries, [pid, pid])
        self.assertIn("Pagamento confirmado", self.api.answered[-1][2] or "")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "paid")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 1)
        self.assertEqual(len(self.api.invites), 1)

        self.click(10, f"checkpix:{oid}")
        self.assertIn("já confirmado", self.api.answered[-1][2] or "")
        self.assertEqual(self.pp.queries, [pid, pid])
        self.assertEqual(len(self.api.invites), 1)

    def test_cancel_pushinpay_order_locally(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid = order["id"]
        self.click(10, f"cancel_user:{oid}")
        self.assertEqual(self.bot.db.get_order(oid)["status"], "cancelled")
        self.assertTrue(any("cancelado" in e[2] for e in self.api.edited))
        self.assertEqual(self.pp.queries, [])

    def test_expired_pushinpay_order_checks_then_expires(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]
        now = int(time.time())
        self.bot.db.update_order_provider(
            oid, expires_at=now - 10, provider_checked_at=now - 120
        )
        self.bot.process_auto_pix_orders(now=now)
        self.assertEqual(self.pp.queries, [pid])
        self.assertEqual(self.bot.db.get_order(oid)["status"], "expired")
        self.assertTrue(any("expirou" in m["text"] for m in self.messages_to(10)))

    def test_paid_pushinpay_order_is_released_even_after_local_expiry(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]
        now = int(time.time())
        self.pp.statuses[pid] = "paid"
        self.bot.db.update_order_provider(
            oid, expires_at=now - 10, provider_checked_at=now - 120
        )
        self.bot.process_auto_pix_orders(now=now)
        self.assertEqual(self.bot.db.get_order(oid)["status"], "paid")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 1)
        self.assertEqual(len(self.api.invites), 1)

    def test_canceled_pushinpay_status_marks_expired(self) -> None:
        self.open_age_gate_and_confirm()
        order = self.create_order()
        oid, pid = order["id"], order["provider_payment_id"]
        now = int(time.time())
        self.pp.statuses[pid] = "canceled"
        self.bot.db.update_order_provider(oid, provider_checked_at=now - 120)
        self.bot.process_auto_pix_orders(now=now)
        self.assertEqual(self.bot.db.get_order(oid)["status"], "expired")
        self.assertTrue(any("cancelado ou expirou" in m["text"] for m in self.messages_to(10)))

    def test_create_failure_notifies_user_and_admin(self) -> None:
        self.pp.fail_create = True
        self.open_age_gate_and_confirm()
        self.assertEqual(self.bot.db.list_pending_auto_pix(), [])
        self.assertTrue(any("Não consegui gerar o Pix" in m["text"] for m in self.messages_to(10)))
        admin_msgs = self.messages_to(1)
        self.assertTrue(any("Falha ao criar Pix automático" in m["text"] for m in admin_msgs))
        self.assertTrue(any("PushinPay" in m["text"] and "Limite máximo" in m["text"] for m in admin_msgs))


if __name__ == "__main__":
    unittest.main()
