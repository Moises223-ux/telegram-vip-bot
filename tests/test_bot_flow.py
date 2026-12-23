import json
import os
import tempfile
import time
import unittest

from bot import (
    BTN_ADMIN,
    BTN_ID,
    BTN_PENDING,
    BTN_PIX,
    BTN_STARS,
    BTN_START,
    BTN_STATUS,
    VideoSalesBot,
)
from config import Config


class FakeAPI:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.invoices: list[dict] = []
        self.edited: list[tuple] = []
        self.invites: list[dict] = []
        self.answered: list[tuple] = []
        self.kicked: list[int] = []
        self.refunded: list[tuple] = []
        self.members: dict[int, str] = {}
        self._msg_id = 100

    def send_message(self, chat_id, text, reply_markup=None, disable_web_page_preview=True):
        self._msg_id += 1
        self.messages.append(
            {"chat_id": chat_id, "text": text, "markup": reply_markup, "message_id": self._msg_id}
        )
        return {"message_id": self._msg_id}

    def send_photo(self, chat_id, photo, caption, reply_markup=None):
        self._msg_id += 1
        self.messages.append(
            {"chat_id": chat_id, "text": caption, "markup": reply_markup, "message_id": self._msg_id, "photo": photo}
        )
        return {"message_id": self._msg_id}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))
        return {}

    def send_invoice(self, payload):
        self.invoices.append(payload)
        return {"message_id": 900 + len(self.invoices)}

    def answer_pre_checkout_query(self, query_id, ok, error_message=None):
        self.answered.append(("pre", query_id, ok, error_message))
        return True

    def answer_callback_query(self, callback_id, text=None, show_alert=False):
        self.answered.append(("cb", callback_id, text, show_alert))
        return True

    def create_chat_invite_link(self, chat_id, *, name, expire_date, member_limit=1):
        link = f"https://t.me/+test{len(self.invites) + 1}"
        self.invites.append(
            {"chat_id": chat_id, "name": name, "expire_date": expire_date, "member_limit": member_limit, "link": link}
        )
        return {"invite_link": link}

    def get_chat_member(self, chat_id, user_id):
        return {"status": self.members.get(user_id, "left")}

    def ban_chat_member(self, chat_id, user_id, revoke_messages=False):
        self.kicked.append(user_id)
        return True

    def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
        return True

    def refund_star_payment(self, user_id, charge_id):
        self.refunded.append((user_id, charge_id))
        return True


class BotFlowTests(unittest.TestCase):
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
            pix_key="loja@exemplo.com",
            pix_name="Loja Teste",
            pix_city="Sao Paulo",
            db_path=os.path.join(self.tmp.name, "bot.db"),
            expiry_check_seconds=60,
        )
        self.bot = VideoSalesBot(self.cfg)
        self.api = FakeAPI()
        self.bot.api = self.api
        self._cb_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ---------- helpers ----------

    def user(self, uid: int, name: str = "Ana", username: str = "ana") -> dict:
        return {"id": uid, "first_name": name, "username": username}

    def send_text(self, uid: int, text: str, name: str = "Ana") -> None:
        self.bot.handle_message(
            {"chat": {"id": uid, "type": "private"}, "from": self.user(uid, name), "text": text}
        )

    def click(self, uid: int, data: str, chat_id: int | None = None, message_id: int = 10) -> None:
        self._cb_counter += 1
        self.bot.handle_callback(
            {
                "id": f"cb{self._cb_counter}",
                "from": self.user(uid),
                "data": data,
                "message": {"chat": {"id": chat_id or uid, "type": "private"}, "message_id": message_id},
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

    def reply_buttons(self, message: dict) -> list[str]:
        markup = message.get("markup") or {}
        return [btn["text"] for row in markup.get("keyboard", []) for btn in row]

    # ---------- testes ----------

    def test_start_shows_offer_and_payment_options(self) -> None:
        self.send_text(10, "/start")
        msg = self.messages_to(10)[-1]
        self.assertIn("Acesso aos vídeos", msg["text"])
        self.assertIn("R$ 29,90", msg["text"])
        self.assertIn("100 ⭐", msg["text"])
        self.assertIn("somente depois do pagamento", msg["text"])
        self.assertEqual(
            set(self.reply_buttons(msg)),
            {BTN_START, BTN_STATUS, BTN_PIX, BTN_STARS, BTN_ID},
        )
        self.assertTrue(msg["markup"].get("is_persistent"))
        self.assertNotIn(BTN_ADMIN, self.reply_buttons(msg))

    def test_pix_only_mode_hides_stars_and_redirects_old_buttons(self) -> None:
        cfg = Config(
            bot_token="123:test",
            admin_ids={1},
            channel_id=-100999,
            plan_name="Acesso aos vídeos",
            price_brl_cents=1500,
            price_stars=100,
            subscription_days=30,
            invite_ttl_hours=24,
            payment_methods=("pix",),
            pix_key="loja@exemplo.com",
            pix_name="Loja Teste",
            pix_city="Sao Paulo",
            db_path=os.path.join(self.tmp.name, "pixonly.db"),
            expiry_check_seconds=60,
        )
        bot = VideoSalesBot(cfg)
        api = FakeAPI()
        bot.api = api

        def send(uid: int, text: str) -> None:
            bot.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": self.user(uid), "text": text}
            )

        send(1, "/start")
        msg = api.messages[-1]
        reply = [btn["text"] for row in msg["markup"]["keyboard"] for btn in row]
        self.assertIn(BTN_PIX, reply)
        self.assertNotIn(BTN_STARS, reply)
        self.assertNotIn("⭐", msg["text"])

        # Teclados antigos com botão de Stars são redirecionados para o Pix.
        send(1, BTN_STARS)
        self.assertTrue(
            any("Stars foi desativado" in m["text"] for m in api.messages if m["chat_id"] == 1)
        )
        self.assertNotIn(
            BTN_STARS,
            [btn["text"] for row in api.messages[-1]["markup"]["keyboard"] for btn in row],
        )

        bot.handle_callback({
            "id": "cb-old-stars",
            "from": self.user(10),
            "data": "pay:stars",
            "message": {"chat": {"id": 10, "type": "private"}, "message_id": 1},
        })
        self.assertTrue(
            any("Stars foi desativado" in m["text"] for m in api.messages if m["chat_id"] == 10)
        )
        self.assertEqual(api.invoices, [])

        send(1, BTN_ADMIN)
        panel = api.messages[-1]["text"]
        self.assertIn("Total em Pix", panel)
        self.assertNotIn("Total em Stars", panel)
        self.assertNotIn("/refund", panel)

    def test_reply_keyboard_buttons_work_without_typing(self) -> None:
        self.send_text(10, "/start")
        self.send_text(10, BTN_START)
        self.assertIn("Acesso aos vídeos", self.messages_to(10)[-1]["text"])

        self.send_text(10, BTN_STATUS)
        self.assertIn("ainda não tem acesso ativo", self.messages_to(10)[-1]["text"])

        self.send_text(10, BTN_ID)
        self.assertIn("Seu ID", self.messages_to(10)[-1]["text"])

        self.send_text(10, BTN_PIX)
        self.assertEqual(len(self.bot.db.list_pending_pix()), 1)
        # Tocar de novo no mesmo Pix reaproveita o código recente.
        self.send_text(10, BTN_PIX)
        self.assertEqual(len(self.bot.db.list_pending_pix()), 1)
        self.assertIn("ainda está válido", self.messages_to(10)[-1]["text"])

        self.send_text(10, BTN_STARS)
        self.assertEqual(len(self.api.invoices), 1)
        invoice = self.api.invoices[0]
        self.assertEqual(invoice["prices"][0]["amount"], 100)
        self.assertEqual(invoice["currency"], "XTR")
        self.assertIn("Acesso aos vídeos", invoice["title"])

    def test_admin_reply_keyboard_has_admin_shortcuts(self) -> None:
        self.send_text(1, "/start")
        msg = self.messages_to(1)[-1]
        self.assertIn(BTN_ADMIN, self.reply_buttons(msg))
        self.assertIn(BTN_PENDING, self.reply_buttons(msg))

        self.send_text(1, BTN_ADMIN)
        self.assertIn("Painel do administrador", self.messages_to(1)[-1]["text"])

        self.send_text(1, BTN_PENDING)
        self.assertIn("Nenhum pedido Pix pendente", self.messages_to(1)[-1]["text"])

        # Cliente comum não consegue usar atalhos administrativos.
        self.send_text(10, BTN_ADMIN)
        self.assertIn("restrita", self.messages_to(10)[-1]["text"])

    def test_pix_only_releases_after_admin_confirmation(self) -> None:
        self.send_text(10, "/start")
        self.click(10, "pay:pix")

        orders = self.bot.db.list_pending_pix()
        self.assertEqual(len(orders), 1)
        order_id = orders[0]["id"]
        qr_msg, pix_msg = self.messages_to(10)[-2:]
        self.assertTrue(qr_msg.get("photo"))
        self.assertIn(order_id, qr_msg["text"])
        self.assertIn("R$ 29,90", qr_msg["text"])
        self.assertNotIn("000201", qr_msg["text"])

        self.assertIn("000201", pix_msg["text"])
        self.assertIn("5903PIX", pix_msg["text"])
        self.assertIn("6006BRASIL", pix_msg["text"])
        self.assertNotIn("Loja Teste", pix_msg["text"])
        self.assertNotIn("SAO PAULO", pix_msg["text"])
        self.assertIn(f"proof:{order_id}", self.buttons(pix_msg))
        copy_buttons = [
            btn
            for row in pix_msg["markup"]["inline_keyboard"]
            for btn in row
            if "copy_text" in btn
        ]
        self.assertEqual(len(copy_buttons), 1)
        self.assertIn("000201", copy_buttons[0]["copy_text"]["text"])
        # Ainda não pagou: nenhum acesso e nenhum convite.
        self.assertIsNone(self.bot.db.get_entitlement(10))
        self.assertEqual(self.api.invites, [])

        # Cliente avisa que pagou: apenas notifica o admin, não libera.
        self.click(10, f"proof:{order_id}")
        admin_msgs = self.messages_to(1)
        self.assertTrue(any("Cliente avisou que pagou o Pix" in m["text"] for m in admin_msgs))
        proof_msg = [m for m in admin_msgs if "Cliente avisou" in m["text"]][-1]
        self.assertIn(f"confirm:{order_id}", self.buttons(proof_msg))
        self.assertIsNone(self.bot.db.get_entitlement(10))
        self.assertEqual(self.bot.db.get_order(order_id)["status"], "pending")
        self.assertEqual(self.api.invites, [])

        # Outro usuário não pode confirmar.
        self.click(20, f"confirm:{order_id}", chat_id=20)
        self.assertEqual(self.bot.db.get_order(order_id)["status"], "pending")
        self.assertIsNone(self.bot.db.get_entitlement(10))

        # Admin confirma: agora sim libera o acesso e envia o link.
        self.click(1, f"confirm:{order_id}", chat_id=1)
        self.assertEqual(self.bot.db.get_order(order_id)["status"], "paid")
        ent = self.bot.db.get_entitlement(10)
        self.assertIsNotNone(ent)
        self.assertEqual(ent["active"], 1)
        self.assertGreater(ent["expires_at"], int(time.time()) + 29 * 86400)
        self.assertEqual(len(self.api.invites), 1)
        self.assertEqual(self.api.invites[0]["member_limit"], 1)
        link_msgs = [
            m for m in self.messages_to(10)
            if any(url.startswith("https://t.me/+test") for url in self.buttons(m))
        ]
        self.assertEqual(len(link_msgs), 1)
        self.assertTrue(any("Nova venda confirmada" in m["text"] for m in self.messages_to(1)))

        # Confirmação duplicada não gera novo convite.
        self.click(1, f"confirm:{order_id}", chat_id=1)
        self.assertEqual(len(self.api.invites), 1)

    def test_stars_flow_precheckout_unlock_and_refund(self) -> None:
        self.send_text(10, "/start")
        self.click(10, "pay:stars")
        self.assertEqual(len(self.api.invoices), 1)
        invoice = self.api.invoices[0]
        order_id = invoice["payload"]
        self.assertEqual(invoice["currency"], "XTR")
        self.assertEqual(invoice["prices"][0]["amount"], 100)
        self.assertEqual(invoice["chat_id"], 10)

        # Pre-checkout de outro usuário é recusado.
        self.bot.handle_pre_checkout(
            {"id": "q1", "from": {"id": 99}, "currency": "XTR", "total_amount": 100, "invoice_payload": order_id}
        )
        self.assertEqual(self.api.answered[-1][:3], ("pre", "q1", False))

        # Pre-checkout válido é aceito.
        self.bot.handle_pre_checkout(
            {"id": "q2", "from": {"id": 10}, "currency": "XTR", "total_amount": 100, "invoice_payload": order_id}
        )
        self.assertEqual(self.api.answered[-1][:3], ("pre", "q2", True))

        # Antes do successful_payment continua sem acesso.
        self.assertIsNone(self.bot.db.get_entitlement(10))

        payment_msg = {
            "chat": {"id": 10, "type": "private"},
            "from": self.user(10),
            "successful_payment": {
                "currency": "XTR",
                "total_amount": 100,
                "invoice_payload": order_id,
                "telegram_payment_charge_id": "chg-1",
                "provider_payment_charge_id": "",
            },
        }
        self.bot.handle_message(payment_msg)
        order = self.bot.db.get_order(order_id)
        self.assertEqual(order["status"], "paid")
        self.assertEqual(order["charge_id"], "chg-1")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 1)
        self.assertEqual(len(self.api.invites), 1)

        # Pagamento duplicado é ignorado.
        self.bot.handle_message(payment_msg)
        self.assertEqual(len(self.api.invites), 1)

        # Estorno pelo admin revoga acesso e retira do canal.
        self.send_text(1, f"/refund {order_id}", name="Admin")
        self.assertEqual(self.bot.db.get_order(order_id)["status"], "refunded")
        self.assertEqual(self.bot.db.get_entitlement(10)["active"], 0)
        self.assertIn((10, "chg-1"), self.api.refunded)
        self.assertIn(10, self.api.kicked)

    def test_expired_access_is_revoked_and_removed_from_channel(self) -> None:
        self.bot.db.grant_entitlement(30, "X", 1, now=int(time.time()) - 2 * 86400)
        self.bot.process_expirations()
        self.assertEqual(self.bot.db.get_entitlement(30)["active"], 0)
        self.assertIn(30, self.api.kicked)
        self.assertTrue(any("expirou" in m["text"] for m in self.messages_to(30)))

    def test_admin_can_grant_manually(self) -> None:
        self.send_text(1, "/grant 77 5", name="Admin")
        ent = self.bot.db.get_entitlement(77)
        self.assertEqual(ent["active"], 1)
        self.assertGreater(ent["expires_at"], int(time.time()) + 4 * 86400)
        self.assertEqual(len(self.api.invites), 1)
        self.assertTrue(self.messages_to(77))

    def test_main_keyboard_does_not_offer_access_before_payment(self) -> None:
        self.send_text(10, "/start")
        msg = self.messages_to(10)[-1]
        self.assertNotIn("access:link", self.buttons(msg))
        self.send_text(10, "/status")
        status_msg = self.messages_to(10)[-1]
        self.assertIn("ainda não tem acesso ativo", status_msg["text"])
        self.assertEqual(json.dumps(self.api.invites), "[]")


if __name__ == "__main__":
    unittest.main()
