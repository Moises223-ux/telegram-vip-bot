#!/usr/bin/env python3
"""Bot de vendas do Telegram: libera o acesso ao canal de vídeos somente após o pagamento.

Pagamentos suportados:
- Telegram Stars (automático, sem gateway externo)
- Pix automático via PushinPay ou Mercado Pago (verificação por polling, sem webhook)
- Pix copia-e-cola manual (confirmação pelo administrador)
"""
from __future__ import annotations

import html
import io
import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import Config, load_config
from db import Database
from mercadopago import MercadoPagoClient, MercadoPagoError, extract_pix_data
from pix import GENERIC_CITY, GENERIC_NAME, anonymize_brcode, build_pix_payload
from pushinpay import (
    PUSHINPAY_STATUS_CHECK_INTERVAL,
    PushinPayClient,
    PushinPayError,
    extract_expiration_timestamp,
    extract_pix_code,
)
from telegram_client import TelegramClient, TelegramError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("video-bot")

try:
    BR_TZ: timezone | ZoneInfo = ZoneInfo("America/Sao_Paulo")
except ZoneInfoNotFoundError:  # sistemas sem base tzdata
    BR_TZ = timezone(timedelta(hours=-3), "BRT")


# ---------------------------------------------------------------------------
# Formatação
# ---------------------------------------------------------------------------

def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def fmt_brl(cents: int) -> str:
    return f"R$ {cents // 100:,}".replace(",", ".") + f",{cents % 100:02d}"


# Botões do menu fixo (teclado inferior)
BTN_START = "🔥 INÍCIO VIP"
BTN_STATUS = "✅ Meu Acesso"
BTN_PIX = "💠 Pagar com Pix"
BTN_STARS = "⭐ Pagar com Stars"
BTN_ID = "🆔 Meu ID"
BTN_SUPPORT = "💬 Suporte"
BTN_ADMIN = "🛠 Painel Admin"
BTN_PENDING = "⏳ Pedidos Pendentes"


def fmt_dt(ts: int | None) -> str:
    if ts is None:
        return "vitalício"
    return datetime.fromtimestamp(ts, BR_TZ).strftime("%d/%m/%Y às %H:%M")


def days_label(days: int) -> str:
    if days == 0:
        return "acesso vitalício"
    return f"{days} dia" if days == 1 else f"{days} dias"


def truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def qr_png(data: str, *, canvas_size: int = 640, target_size: int = 360) -> bytes | None:
    """Gera um QR Code nítido com bastante margem branca (menor no Telegram)."""
    try:
        import qrcode  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]

        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=1,
            border=4,
        )
        qr.add_data(data)
        qr.make(fit=True)
        modules = qr.modules_count + qr.border * 2
        qr.box_size = max(2, target_size // max(1, modules))
        img = qr.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
        canvas = Image.new("RGB", (canvas_size, canvas_size), "white")
        x = (canvas_size - img.width) // 2
        y = (canvas_size - img.height) // 2
        canvas.paste(img, (x, y))
        buf = io.BytesIO()
        canvas.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:  # biblioteca opcional / falha ao gerar
        return None


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

class VideoSalesBot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.api = TelegramClient(cfg.bot_token, cfg.api_base)
        self.mp: MercadoPagoClient | None = (
            MercadoPagoClient(cfg.mercadopago_access_token)
            if cfg.auto_pix_provider == "mercadopago"
            else None
        )
        self.pp: PushinPayClient | None = (
            PushinPayClient(cfg.pushinpay_token, base_url=cfg.pushinpay_base_url)
            if cfg.auto_pix_provider == "pushinpay"
            else None
        )
        self.bot_username = ""
        self.bot_id = 0
        self._stop = threading.Event()

    def auto_pix_provider_label(self) -> str:
        if self.cfg.auto_pix_provider == "pushinpay":
            return "PushinPay"
        if self.cfg.auto_pix_provider == "mercadopago":
            return "Mercado Pago"
        return ""

    # ------------------------- ciclo principal -------------------------

    def run(self) -> None:
        me = self.api.get_me()
        self.bot_username = me.get("username", "")
        self.bot_id = int(me["id"])
        log.info("Bot iniciado como @%s (id %s)", self.bot_username, self.bot_id)
        self._startup_check()

        expiry_thread = threading.Thread(target=self._expiry_loop, name="expiry", daemon=True)
        expiry_thread.start()
        if self.cfg.pix_auto:
            threading.Thread(target=self._pix_loop, name="pix-poller", daemon=True).start()
            log.info(
                "Pix automático ativo (%s), verificação a cada %ss",
                self.auto_pix_provider_label(),
                max(1, self.cfg.pix_poll_seconds),
            )

        try:
            offset = int(self.db.get_meta("update_offset", "0") or "0")
        except (TypeError, ValueError):
            offset = 0
        while not self._stop.is_set():
            try:
                updates = self.api.get_updates(offset, timeout=25)
            except TelegramError as exc:
                log.warning("getUpdates falhou: %s", exc)
                time.sleep(3)
                continue
            except Exception:
                log.exception("Erro inesperado no polling")
                time.sleep(3)
                continue

            for update in updates:
                offset = max(offset, int(update["update_id"]) + 1)
                try:
                    self.handle_update(update)
                except Exception:
                    log.exception("Erro ao processar update %s", update.get("update_id"))
                try:
                    self.db.set_meta("update_offset", str(offset))
                except Exception:
                    log.exception("Falha ao salvar offset de updates")

    def _startup_check(self) -> None:
        try:
            chat = self.api.get_chat(self.cfg.channel_id)
            member = self.api.get_chat_member(self.cfg.channel_id, self.bot_id)
            status = member.get("status")
            problems = []
            if status != "administrator":
                problems.append("o bot não é administrador do canal")
            else:
                if not member.get("can_invite_users"):
                    problems.append("falta a permissão 'Convidar usuários via link'")
                if not member.get("can_restrict_members"):
                    problems.append("falta a permissão 'Banir usuários' (necessária para remover acesso expirado)")
            if problems:
                self.notify_admins(
                    "⚠️ <b>Verifique a configuração do canal</b>\n\n"
                    f"Canal: {esc(chat.get('title', self.cfg.channel_id))} "
                    f"(<code>{self.cfg.channel_id}</code>)\n"
                    + "\n".join(f"• {esc(p)}" for p in problems)
                )
            else:
                log.info("Canal configurado corretamente: %s", chat.get("title"))
        except TelegramError as exc:
            self.notify_admins(
                "⚠️ <b>Não consegui acessar o canal configurado</b>\n\n"
                f"CHANNEL_ID: <code>{self.cfg.channel_id}</code>\nErro: {esc(exc.description)}\n\n"
                "Confira o ID e se o bot foi adicionado como administrador do canal."
            )
        except Exception:
            log.exception("Falha no check inicial do canal")

    def handle_update(self, update: dict[str, Any]) -> None:
        if "message" in update:
            msg = update["message"]
            user = msg.get("from") or {}
            text = msg.get("text") or ""
            log.info("Mensagem recebida de %s: %r", user.get("id"), text[:80])
            self.handle_message(msg)
        elif "callback_query" in update:
            cb = update["callback_query"]
            log.info(
                "Botão clicado por %s: %s",
                (cb.get("from") or {}).get("id"),
                str(cb.get("data") or "")[:80],
            )
            self.handle_callback(cb)
        elif "pre_checkout_query" in update:
            self.handle_pre_checkout(update["pre_checkout_query"])
        elif "my_chat_member" in update:
            self.handle_my_chat_member(update["my_chat_member"])

    # ------------------------- utilidades de envio -------------------------

    def safe_send(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        try:
            self.api.send_message(chat_id, text, reply_markup=reply_markup)
            return True
        except TelegramError as exc:
            log.warning("Falha ao enviar mensagem para %s: %s", chat_id, exc)
            return False

    def notify_admins(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        for admin_id in self.cfg.admin_ids:
            self.safe_send(admin_id, text, reply_markup=reply_markup)

    def support_url(self) -> str | None:
        contact = self.cfg.support_contact.strip()
        if not contact:
            return None
        if contact.startswith(("http://", "https://", "tg://")):
            return contact
        return "https://t.me/" + contact.lstrip("@")

    # ------------------------- textos e teclados -------------------------

    def price_summary(self) -> str:
        parts = []
        if self.cfg.pix_enabled:
            parts.append(fmt_brl(self.cfg.price_brl_cents))
        if self.cfg.stars_enabled:
            parts.append(f"{self.cfg.price_stars} ⭐")
        return " ou ".join(parts)

    def main_keyboard(self, user_id: int) -> dict[str, Any]:
        rows: list[list[dict[str, Any]]] = []
        if self.cfg.stars_enabled:
            rows.append([{
                "text": f"🔥 Quero entrar agora ({self.cfg.price_stars} ⭐)",
                "callback_data": "pay:stars",
            }])
        if self.cfg.pix_enabled:
            rows.append([{
                "text": f"💠 Pagar {fmt_brl(self.cfg.price_brl_cents)} no Pix e entrar 🔥",
                "callback_data": "pay:pix",
            }])
        ent = self.db.get_entitlement(user_id)
        if ent and self._entitlement_active(ent):
            rows.append([{"text": "🔞 ENTRAR NO CANAL AGORA", "callback_data": "access:link"}])
        url = self.support_url()
        if url:
            rows.append([{"text": "💬 Falar com o vendedor", "url": url}])
        return {"inline_keyboard": rows}

    def main_reply_keyboard(self, user_id: int) -> dict[str, Any]:
        """Teclado fixo no rodapé: o cliente compra e navega sem digitar nada."""
        row1 = [{"text": BTN_START}, {"text": BTN_STATUS}]
        rows: list[list[dict[str, str]]] = [row1]
        pay_buttons: list[dict[str, str]] = []
        if self.cfg.pix_enabled:
            pay_buttons.append({"text": BTN_PIX})
        if self.cfg.stars_enabled:
            pay_buttons.append({"text": BTN_STARS})
        if pay_buttons:
            rows.append(pay_buttons)
        row3 = [{"text": BTN_ID}]
        if self.support_url():
            row3.append({"text": BTN_SUPPORT})
        rows.append(row3)
        if user_id in self.cfg.admin_ids:
            rows.append([{"text": BTN_ADMIN}, {"text": BTN_PENDING}])
        return {
            "keyboard": rows,
            "resize_keyboard": True,
            "is_persistent": True,
            "input_field_placeholder": "Toque em um botão abaixo 👇",
        }

    def start_text(self, user_id: int) -> str:
        if self.cfg.description:
            lines = [esc(self.cfg.description), ""]
        else:
            lines = [f"🔞 <b>{esc(self.cfg.bot_name)}</b>", ""]
        lines += [
            "⚠️ <b>CONTEÚDO ADULTO — SOMENTE MAIORES DE 18 ANOS</b>",
            "",
            f"📦 <b>{esc(self.cfg.plan_name)}</b>",
            f"💰 Valor: <b>{esc(self.price_summary())}</b>",
            f"⏳ Duração: <b>{esc(days_label(self.cfg.subscription_days))}</b>",
        ]
        if self.cfg.pix_auto:
            lines.append("⚡ Pix com <b>liberação automática</b> assim que o banco confirmar.")
            if self.cfg.auto_pix_provider == "pushinpay":
                lines.append(
                    "💳 Pagamento processado pela <b>PushinPay</b>, que atua exclusivamente "
                    "como processadora de pagamentos."
                )
        lines += [
            "",
            "🔒 O link do canal privado com os vídeos é liberado "
            "<b>somente depois do pagamento confirmado</b> — e cai na sua mão na hora.",
            "⚡ Pagou, liberou. Sem espera e sem burocracia.",
            "",
        ]
        ent = self.db.get_entitlement(user_id)
        if ent and self._entitlement_active(ent):
            lines += [
                f"✅ <b>Seu acesso está ativo</b> ({esc(self._expiry_text(ent['expires_at']))}).",
                "Toque em “ENTRAR NO CANAL AGORA” abaixo e aproveite o conteúdo 🔥",
                "",
            ]
        lines.append("🔥 <b>Escolha como quer entrar agora e veja tudo de perto:</b>")
        return "\n".join(lines)

    def _entitlement_active(self, ent: dict[str, Any]) -> bool:
        if not ent.get("active"):
            return False
        expires_at = ent.get("expires_at")
        return expires_at is None or int(expires_at) > int(time.time())

    def _expiry_text(self, expires_at: int | None) -> str:
        if expires_at is None:
            return "acesso vitalício"
        return f"válido até {fmt_dt(int(expires_at))}"

    # ------------------------- mensagens recebidas -------------------------

    def send_start(self, chat_id: int, user_id: int) -> None:
        self.safe_send(chat_id, self.start_text(user_id), self.main_reply_keyboard(user_id))

    def _handle_menu_button(
        self, chat_id: int, user_id: int, user: dict[str, Any], text: str
    ) -> bool:
        """Trata os botões do teclado fixo (o cliente não precisa digitar comandos)."""
        if text == BTN_START:
            self.send_start(chat_id, user_id)
            return True
        if text == BTN_STATUS:
            self.cmd_status(chat_id, user_id)
            return True
        if text == BTN_PIX:
            self.request_pix_purchase(user_id, user)
            return True
        if text == BTN_STARS:
            if not self.cfg.stars_enabled:
                self.safe_send(
                    chat_id,
                    "⭐ O pagamento em Stars foi desativado. Agora é só pelo Pix! 💠",
                )
                self.send_start(chat_id, user_id)
                return True
            if user_id not in self.cfg.admin_ids and self.db.has_recent_pending(user_id, "stars", 600):
                self.safe_send(
                    chat_id,
                    "Você já tem um pagamento em Stars em aberto. Use a fatura enviada acima. 👆",
                )
                return True
            self.start_stars_purchase(user_id, user)
            return True
        if text == BTN_ID:
            self.safe_send(chat_id, f"Seu ID: <code>{user_id}</code>\nChat ID: <code>{chat_id}</code>")
            return True
        if text == BTN_SUPPORT:
            url = self.support_url()
            if url:
                self.safe_send(
                    chat_id,
                    "💬 <b>Fale com o vendedor:</b>",
                    {"inline_keyboard": [[{"text": "💬 Abrir suporte", "url": url}]]},
                )
            else:
                self.safe_send(
                    chat_id,
                    "💬 Envie sua mensagem por aqui que o vendedor vai te responder.",
                )
            return True
        if text == BTN_ADMIN:
            if user_id not in self.cfg.admin_ids:
                self.safe_send(chat_id, "⛔ Área restrita a administradores.")
            else:
                self.cmd_admin(chat_id, user_id)
            return True
        if text == BTN_PENDING:
            if user_id not in self.cfg.admin_ids:
                self.safe_send(chat_id, "⛔ Área restrita a administradores.")
            else:
                self.handle_admin_command("/pending", [], chat_id, user_id)
            return True
        return False

    def handle_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        user = msg.get("from") or {}
        if not user or user.get("is_bot"):
            return

        if "successful_payment" in msg:
            self.handle_successful_payment(msg, user)
            return

        text = (msg.get("text") or "").strip()
        if not text:
            return

        user_id = int(user["id"])
        chat_id = int(chat["id"])
        chat_type = chat.get("type")
        self.db.upsert_user(user_id, user.get("username"), user.get("first_name"))

        token = text.split()[0]
        command = token.split("@", 1)[0].lower() if token.startswith("/") else ""
        args = text.split()[1:]

        if chat_type != "private":
            # Em grupos, responde apenas /id para ajudar a descobrir IDs.
            if command == "/id":
                self.safe_send(chat_id, f"Chat ID: <code>{chat_id}</code>\nSeu ID: <code>{user_id}</code>")
            return

        if self._handle_menu_button(chat_id, user_id, user, text):
            return

        if not command:
            plain = text.casefold().strip()
            if plain in ("start", "iniciar", "início", "inicio", "menu", "comprar", "oferta", "quero entrar"):
                self.send_start(chat_id, user_id)
                return
            if plain in ("status", "meu acesso", "acesso"):
                self.cmd_status(chat_id, user_id)
                return
            if plain in ("pix", "pagar com pix"):
                self.request_pix_purchase(user_id, user)
                return
            if plain in ("id", "meu id"):
                self.safe_send(chat_id, f"Seu ID: <code>{user_id}</code>\nChat ID: <code>{chat_id}</code>")
                return

        if command in ("/start", "/comprar", "/planos", "/ajuda", "/help"):
            self.send_start(chat_id, user_id)
        elif command in ("/status", "/acesso"):
            self.cmd_status(chat_id, user_id)
        elif command == "/id":
            self.safe_send(chat_id, f"Seu ID: <code>{user_id}</code>\nChat ID: <code>{chat_id}</code>")
        elif command == "/pix":
            self.request_pix_purchase(user_id, user)
        elif command == "/admin":
            self.cmd_admin(chat_id, user_id)
        elif command in (
            "/confirm", "/cancel", "/pending", "/grant", "/revoke",
            "/link", "/refund", "/stats",
        ):
            if user_id not in self.cfg.admin_ids:
                self.safe_send(chat_id, "⛔ Comando restrito a administradores.")
            else:
                self.handle_admin_command(command, args, chat_id, user_id)
        elif command:
            self.safe_send(chat_id, "Use /start para ver o plano e comprar o acesso.")

    def cmd_status(self, chat_id: int, user_id: int) -> None:
        ent = self.db.get_entitlement(user_id)
        if ent and self._entitlement_active(ent):
            text = (
                "✅ <b>Seu acesso VIP está ativo</b> 🔥\n\n"
                f"Validade: <b>{esc(self._expiry_text(ent['expires_at']))}</b>\n"
                f"Pedido: <code>{esc(ent.get('order_id') or '-')}</code>\n\n"
                "😈 O conteúdo mais quente está te esperando no canal privado. Aproveite!"
            )
            keyboard = {"inline_keyboard": [[
                {"text": "🔞 ENTRAR NO CANAL AGORA", "callback_data": "access:link"}
            ]]}
            self.safe_send(chat_id, text, keyboard)
        else:
            mine = self.db.pending_pix_for_user(user_id)
            extra = ""
            if mine:
                extra = (
                    f"\n\n💠 Você tem um pedido Pix em aberto: "
                    f"<code>{esc(mine[0]['id'])}</code>"
                )
            self.safe_send(
                chat_id,
                "❌ Você ainda não tem acesso ativo." + extra
                + "\n\n😈 O conteúdo mais quente está a um pagamento de distância. "
                "Use /start e libere o seu acesso agora.",
                self.main_keyboard(user_id),
            )

    def cmd_admin(self, chat_id: int, user_id: int) -> None:
        if user_id not in self.cfg.admin_ids:
            self.safe_send(chat_id, "⛔ Comando restrito a administradores.")
            return
        stats = self.db.stats()
        methods = []
        if self.cfg.stars_enabled:
            methods.append(f"Telegram Stars ({self.cfg.price_stars} ⭐)")
        if self.cfg.pix_enabled:
            mode = f"Pix automático ({self.auto_pix_provider_label()})" if self.cfg.pix_auto else "Pix manual (confirmação do admin)"
            methods.append(f"{mode} — {fmt_brl(self.cfg.price_brl_cents)}")
        stars_lines = (
            f"⭐ Total em Stars: <b>{stats['stars_total']}</b>\n"
            if self.cfg.stars_enabled else ""
        )
        refund_cmd = (
            "/refund &lt;pedido&gt; — estornar pagamento em Stars\n"
            if self.cfg.stars_enabled else ""
        )
        text = (
            "🛠 <b>Painel do administrador</b>\n\n"
            f"💰 Vendas pagas: <b>{stats['paid_orders']}</b>\n"
            f"{stars_lines}"
            f"💠 Total em Pix: <b>{fmt_brl(stats['brl_cents_total'])}</b>\n"
            f"👥 Acessos ativos: <b>{stats['active_users']}</b>\n"
            f"⏳ Pix pendentes: <b>{stats['pending_pix']}</b>\n\n"
            f"📦 Plano: {esc(self.cfg.plan_name)}\n"
            f"⏳ Duração: {esc(days_label(self.cfg.subscription_days))}\n"
            f"📡 Canal: <code>{self.cfg.channel_id}</code>\n"
            f"💳 Formas: {esc(', '.join(methods))}\n\n"
            "<b>Comandos:</b>\n"
            "/pending — pedidos Pix aguardando confirmação\n"
            "/confirm &lt;pedido&gt; — confirmar pagamento Pix e liberar acesso\n"
            "/cancel &lt;pedido&gt; — cancelar pedido Pix\n"
            "/grant &lt;user_id&gt; [dias] — liberar acesso manualmente (0 = vitalício)\n"
            "/revoke &lt;user_id&gt; — remover acesso e retirar do canal\n"
            "/link &lt;user_id&gt; — gerar novo link de acesso\n"
            f"{refund_cmd}"
            "/stats — mesmas estatísticas"
        )
        self.safe_send(chat_id, text)

    # ------------------------- comandos de administrador -------------------------

    def handle_admin_command(self, command: str, args: list[str], chat_id: int, admin_id: int) -> None:
        if command == "/pending":
            orders = self.db.list_pending_pix()
            if not orders:
                self.safe_send(chat_id, "Nenhum pedido Pix pendente. 🎉")
                return
            lines = ["⏳ <b>Pedidos Pix pendentes</b>", ""]
            for order in orders[:20]:
                username = f"@{order['username']}" if order.get("username") else "sem @"
                lines.append(
                    f"• <code>{esc(order['id'])}</code> — {esc(order.get('full_name') or 'Cliente')} "
                    f"({esc(username)} · <code>{order['user_id']}</code>) — "
                    f"{fmt_brl(int(order['amount']))} — {fmt_dt(int(order['created_at']))}"
                )
            lines += ["", "Confirme com /confirm &lt;pedido&gt;."]
            self.safe_send(chat_id, "\n".join(lines)[:4000])
        elif command == "/confirm":
            if not args:
                self.safe_send(chat_id, "Uso: /confirm &lt;pedido&gt;")
                return
            ok, message = self.confirm_pix_payment(args[0].upper(), admin_id)
            self.safe_send(chat_id, message)
        elif command == "/cancel":
            if not args:
                self.safe_send(chat_id, "Uso: /cancel &lt;pedido&gt;")
                return
            ok, message = self.cancel_pix_order(args[0].upper(), admin_id)
            self.safe_send(chat_id, message)
        elif command == "/grant":
            if not args:
                self.safe_send(chat_id, "Uso: /grant &lt;user_id&gt; [dias]")
                return
            try:
                target = int(args[0])
                days = int(args[1]) if len(args) > 1 else self.cfg.subscription_days
                if days < 0:
                    raise ValueError
            except ValueError:
                self.safe_send(chat_id, "Uso: /grant &lt;user_id&gt; [dias] (dias >= 0; 0 = vitalício)")
                return
            expiry = self.db.grant_entitlement(target, f"MANUAL-{admin_id}", days)
            self._notify_access_granted_manual(target, expiry)
            self.safe_send(
                chat_id,
                f"✅ Acesso liberado para <code>{target}</code> — {esc(self._expiry_text(expiry))}.",
            )
        elif command == "/revoke":
            target = self._parse_user_id(args, chat_id)
            if target is None:
                return
            self.db.revoke_entitlement(target)
            kicked, detail = self.kick_from_channel(target)
            self.safe_send(
                chat_id,
                f"🚫 Acesso revogado para <code>{target}</code>."
                + ("" if kicked else f"\nObs.: não foi possível retirar do canal ({esc(detail)})."),
            )
            self.safe_send(target, "🚫 Seu acesso ao canal de vídeos foi removido.")
        elif command == "/link":
            target = self._parse_user_id(args, chat_id)
            if target is None:
                return
            ent = self.db.get_entitlement(target)
            if not ent or not self._entitlement_active(ent):
                self.safe_send(chat_id, "Esse usuário não possui acesso ativo. Use /grant primeiro.")
                return
            if self.send_access_link(target, ent.get("order_id") or "manual"):
                self.safe_send(chat_id, f"🔗 Link enviado para <code>{target}</code>.")
            else:
                self.safe_send(chat_id, "❌ Falha ao gerar/enviar o link. Veja os logs.")
        elif command == "/refund":
            if not args:
                self.safe_send(chat_id, "Uso: /refund &lt;pedido&gt;")
                return
            ok, message = self.refund_order(args[0].upper(), admin_id)
            self.safe_send(chat_id, message)
        elif command == "/stats":
            self.cmd_admin(chat_id, admin_id)

    def _parse_user_id(self, args: list[str], chat_id: int) -> int | None:
        if not args:
            self.safe_send(chat_id, "Informe o user_id numérico do cliente.")
            return None
        try:
            return int(args[0])
        except ValueError:
            self.safe_send(chat_id, "user_id inválido. Use apenas números.")
            return None

    # ------------------------- compra: Stars -------------------------

    def start_stars_purchase(self, user_id: int, user: dict[str, Any]) -> None:
        if not self.cfg.stars_enabled:
            self.safe_send(user_id, "Pagamento com Stars indisponível no momento.")
            return
        order = self.db.create_order(
            user_id=user_id,
            username=user.get("username"),
            full_name=self._full_name(user),
            method="stars",
            amount=self.cfg.price_stars,
            currency="XTR",
            days=self.cfg.subscription_days,
            provider="telegram",
        )
        title = truncate(f"{self.cfg.plan_name} — {days_label(self.cfg.subscription_days)}", 32)
        description = truncate(
            self.cfg.description
            or f"Acesso ao canal privado de vídeos ({days_label(self.cfg.subscription_days)}). "
               "O link de entrada é enviado automaticamente após o pagamento.",
            255,
        )
        try:
            self.api.send_invoice({
                "chat_id": user_id,
                "title": title,
                "description": description,
                "payload": order["id"],
                "currency": "XTR",
                "prices": [{"label": truncate(self.cfg.plan_name, 32), "amount": self.cfg.price_stars}],
            })
        except TelegramError as exc:
            log.error("Falha ao enviar fatura Stars: %s", exc)
            self.db.cancel_order(order["id"])
            self.safe_send(user_id, "❌ Não consegui gerar o pagamento em Stars. Tente novamente mais tarde.")
            self.notify_admins(f"⚠️ Falha ao enviar fatura Stars: {esc(exc.description)}")

    # ------------------------- compra: Pix -------------------------

    def _pix_age_gate_required(self) -> bool:
        return self.cfg.auto_pix_provider == "pushinpay"

    def _send_pix_age_gate(self, user_id: int) -> None:
        text = (
            "⚠️ <b>Conteúdo adulto — somente maiores de 18 anos</b>\n\n"
            "Para gerar o Pix, confirme que você tem <b>18 anos ou mais</b>.\n\n"
            "💳 O pagamento é processado pela <b>PushinPay</b>, que atua exclusivamente "
            "como processadora de pagamentos."
        )
        keyboard = {"inline_keyboard": [
            [{"text": "✅ Confirmo que tenho 18 anos ou mais", "callback_data": "age_ok:pix"}],
            [{"text": "❌ Cancelar", "callback_data": "age_cancel"}],
        ]}
        self.safe_send(user_id, text, keyboard)

    def request_pix_purchase(self, user_id: int, user: dict[str, Any]) -> None:
        if not self.cfg.pix_enabled:
            self.safe_send(user_id, "Pagamento via Pix indisponível no momento.")
            return
        if user_id not in self.cfg.admin_ids and self.db.has_recent_pending(user_id, "pix", 60):
            self.safe_send(
                user_id,
                "O código Pix que enviei acima ainda está válido. Use-o para pagar. 👆",
            )
            return
        if self._pix_age_gate_required():
            self._send_pix_age_gate(user_id)
            return
        self.start_pix_purchase(user_id, user)

    def start_pix_purchase(
        self, user_id: int, user: dict[str, Any], *, age_confirmed: bool = False
    ) -> None:
        if not self.cfg.pix_enabled:
            self.safe_send(user_id, "Pagamento via Pix indisponível no momento.")
            return
        if self.cfg.pix_auto:
            self.start_auto_pix_purchase(user_id, user, age_confirmed=age_confirmed)
            return
        order = self.db.create_order(
            user_id=user_id,
            username=user.get("username"),
            full_name=self._full_name(user),
            method="pix",
            amount=self.cfg.price_brl_cents,
            currency="BRL",
            days=self.cfg.subscription_days,
            provider="manual",
        )
        try:
            code = build_pix_payload(
                key=self.cfg.pix_key,
                name=GENERIC_NAME,
                city=GENERIC_CITY,
                amount_cents=self.cfg.price_brl_cents,
                txid=order["id"],
            )
        except ValueError as exc:
            log.error("Erro ao gerar Pix: %s", exc)
            self.db.cancel_order(order["id"])
            self.safe_send(user_id, "❌ Erro ao gerar o Pix. Avise o vendedor.")
            return

        self._send_pix_payment(user_id, order["id"], code, auto=False)

    # ------------------------- compra: Pix automático (PushinPay / Mercado Pago) -------------------------

    def _pix_code_keyboard(
        self, code: str, order_id: str, *, auto: bool
    ) -> dict[str, Any]:
        check_button = (
            {"text": "🔄 Já paguei (verificar agora)", "callback_data": f"checkpix:{order_id}"}
            if auto
            else {"text": "🔥 Já paguei — liberar acesso", "callback_data": f"proof:{order_id}"}
        )
        return {"inline_keyboard": [
            [{"text": "📋 Copiar código Pix", "copy_text": {"text": code}}],
            [check_button],
            [{"text": "❌ Cancelar pedido", "callback_data": f"cancel_user:{order_id}"}],
        ]}

    def _send_pix_payment(
        self,
        user_id: int,
        order_id: str,
        code: str,
        *,
        auto: bool,
    ) -> None:
        # Remove nome/cidade do titular que vêm embutidos no BR Code (campos 59/60).
        try:
            code = anonymize_brcode(code)
        except ValueError:
            log.error("BR Code Pix inválido no pedido %s; não enviado por segurança", order_id)
            self.safe_send(
                user_id,
                "❌ Não consegui gerar o Pix agora. Tente novamente em instantes.",
            )
            return
        order = self.db.get_order(order_id)
        pushinpay_notice = ""
        if order is not None and order.get("provider") == "pushinpay":
            pushinpay_notice = (
                "\n\n💳 Pagamento processado pela <b>PushinPay</b>, que atua exclusivamente "
                "como processadora de pagamentos."
            )
        png = qr_png(code)
        amount = fmt_brl(self.cfg.price_brl_cents)
        caption = (
            f"💠 <b>Pix</b> — <b>{amount}</b>\n"
            f"Pedido: <code>{esc(order_id)}</code>"
        )
        if auto:
            caption += "\n⚡ <i>Liberação automática</i>"
        caption += "\n\nEscaneie o QR Code para pagar." + pushinpay_notice
        if png:
            try:
                self.api.send_photo(user_id, png, caption)
            except TelegramError as exc:
                log.warning("Falha ao enviar QR Pix: %s", exc)
                self.safe_send(user_id, caption)
        else:
            self.safe_send(user_id, caption)

        code_text = f"📋 <b>Pix Copia e Cola</b>\n\n<code>{esc(code)}</code>"
        if auto:
            code_text += f"\n\n⏳ Expira em {self.cfg.pix_expiration_minutes} minutos."
        code_text += pushinpay_notice
        self.safe_send(
            user_id,
            code_text,
            self._pix_code_keyboard(code, order_id, auto=auto),
        )

    def start_auto_pix_purchase(
        self, user_id: int, user: dict[str, Any], *, age_confirmed: bool = False
    ) -> None:
        provider = self.cfg.auto_pix_provider
        if provider == "pushinpay":
            if self.pp is None:
                self.safe_send(user_id, "Pagamento via Pix automático indisponível no momento.")
                return
            if not age_confirmed:
                self._send_pix_age_gate(user_id)
                return
        elif provider == "mercadopago":
            if self.mp is None:
                self.safe_send(user_id, "Pagamento via Pix automático indisponível no momento.")
                return
        else:
            self.safe_send(user_id, "Pagamento via Pix automático indisponível no momento.")
            return

        now = int(time.time())
        expires_at = now + self.cfg.pix_expiration_minutes * 60
        order = self.db.create_order(
            user_id=user_id,
            username=user.get("username"),
            full_name=self._full_name(user),
            method="pix",
            amount=self.cfg.price_brl_cents,
            currency="BRL",
            days=self.cfg.subscription_days,
            provider=provider,
            expires_at=expires_at,
            age_confirmed=age_confirmed if provider == "pushinpay" else False,
        )
        description = truncate(
            f"{self.cfg.plan_name} ({days_label(self.cfg.subscription_days)})", 255
        )

        if provider == "pushinpay":
            assert self.pp is not None
            try:
                charge = self.pp.create_pix_charge(
                    amount_cents=self.cfg.price_brl_cents,
                    description=description,
                )
            except (PushinPayError, ValueError) as exc:
                message = getattr(exc, "message", str(exc))
                log.error("Falha ao criar Pix na PushinPay: %s", exc)
                self.db.cancel_order(order["id"])
                self.safe_send(user_id, "❌ Não consegui gerar o Pix agora. Tente novamente em instantes.")
                self.notify_admins(
                    "⚠️ <b>Falha ao criar Pix automático</b>\n\n"
                    f"Pedido: <code>{esc(order['id'])}</code>\nProvedor: PushinPay\n"
                    f"Erro: {esc(message)}"
                )
                return

            payment_id = str(charge.get("id") or "")
            code = extract_pix_code(charge)
            if not payment_id or not code:
                log.error("Resposta inesperada da PushinPay: %s", charge)
                self.db.cancel_order(order["id"])
                self.safe_send(user_id, "❌ Não consegui gerar o Pix agora. Tente novamente em instantes.")
                self.notify_admins(
                    "⚠️ Resposta inesperada da PushinPay no pedido "
                    f"<code>{esc(order['id'])}</code>."
                )
                return

            parsed_expiry = extract_expiration_timestamp(charge)
            if parsed_expiry and parsed_expiry > now:
                expires_at = parsed_expiry
            self.db.update_order_provider(
                order["id"],
                provider_payment_id=payment_id,
                expires_at=expires_at,
                provider_checked_at=now,
            )
            self._send_pix_payment(user_id, order["id"], code, auto=True)
            return

        assert self.mp is not None
        try:
            payment = self.mp.create_pix_payment(
                amount_cents=self.cfg.price_brl_cents,
                description=description,
                external_reference=order["id"],
                payer_email=f"user{user_id}@telegram.org",
                expiration_minutes=self.cfg.pix_expiration_minutes,
                idempotency_key=order["id"],
            )
        except MercadoPagoError as exc:
            log.error("Falha ao criar Pix no Mercado Pago: %s", exc)
            self.db.cancel_order(order["id"])
            self.safe_send(user_id, "❌ Não consegui gerar o Pix agora. Tente novamente em instantes.")
            self.notify_admins(
                "⚠️ <b>Falha ao criar Pix automático</b>\n\n"
                f"Pedido: <code>{esc(order['id'])}</code>\nErro: {esc(exc.message)}"
            )
            return

        payment_id = str(payment.get("id") or "")
        code, _base64_qr, _ticket_url = extract_pix_data(payment)
        if not payment_id or not code:
            log.error("Resposta inesperada do Mercado Pago: %s", payment)
            self.db.cancel_order(order["id"])
            self.safe_send(user_id, "❌ Não consegui gerar o Pix agora. Tente novamente em instantes.")
            self.notify_admins(
                f"⚠️ Resposta inesperada do Mercado Pago no pedido <code>{esc(order['id'])}</code>."
            )
            return

        date_exp = payment.get("date_of_expiration")
        if date_exp:
            try:
                parsed = datetime.fromisoformat(str(date_exp).replace("Z", "+00:00"))
                expires_at = int(parsed.timestamp())
            except ValueError:
                pass
        self.db.update_order_provider(order["id"], provider_payment_id=payment_id, expires_at=expires_at)
        self._send_pix_payment(user_id, order["id"], code, auto=True)

    # ------------------------- pagamento confirmado -------------------------

    def handle_pre_checkout(self, query: dict[str, Any]) -> None:
        query_id = query["id"]
        try:
            order_id = str(query.get("invoice_payload") or "")
            order = self.db.get_order(order_id)
            user_id = int((query.get("from") or {}).get("id") or 0)
            total = int(query.get("total_amount") or 0)
            currency = query.get("currency")
            valid = (
                order is not None
                and order["method"] == "stars"
                and order["status"] == "pending"
                and int(order["user_id"]) == user_id
                and currency == "XTR"
                and total == int(order["amount"])
            )
            if valid:
                self.api.answer_pre_checkout_query(query_id, True)
            else:
                log.warning("Pre-checkout rejeitado: payload=%s user=%s total=%s", order_id, user_id, total)
                self.api.answer_pre_checkout_query(
                    query_id, False,
                    "Este pedido não está mais disponível. Use /start para iniciar uma nova compra.",
                )
        except TelegramError as exc:
            log.warning("Falha ao responder pre_checkout_query: %s", exc)

    def handle_successful_payment(self, msg: dict[str, Any], user: dict[str, Any]) -> None:
        payment = msg["successful_payment"]
        order_id = str(payment.get("invoice_payload") or "")
        user_id = int(user["id"])
        charge_id = payment.get("telegram_payment_charge_id")
        order = self.db.get_order(order_id)

        if order is None or int(order["user_id"]) != user_id:
            self.notify_admins(
                "⚠️ <b>Pagamento Stars sem pedido correspondente</b>\n\n"
                f"Cliente: <code>{user_id}</code>\nPayload: <code>{esc(order_id)}</code>\n"
                f"Charge: <code>{esc(charge_id)}</code>"
            )
            self.safe_send(user_id, "Recebemos seu pagamento, mas não localizei o pedido. O vendedor foi avisado.")
            return

        if order["status"] == "paid" and order.get("charge_id") == charge_id:
            log.info("Pagamento duplicado ignorado para o pedido %s", order_id)
            return

        if order["method"] != "stars":
            self.notify_admins(f"⚠️ Pagamento Stars recebido para pedido não-Stars <code>{esc(order_id)}</code>.")
            return

        if order["status"] != "pending":
            # Pedido cancelado/estornado mas o pagamento chegou: avisa admin e libera manualmente se preciso.
            self.notify_admins(
                f"⚠️ Pagamento Stars recebido para pedido com status <b>{esc(order['status'])}</b>: "
                f"<code>{esc(order_id)}</code>. Verifique e use /grant se necessário."
            )
            self.safe_send(user_id, "Recebemos seu pagamento, mas o pedido já estava encerrado. O vendedor foi avisado.")
            return

        expected = int(order["amount"])
        if int(payment.get("total_amount") or 0) != expected or payment.get("currency") != "XTR":
            log.warning(
                "Valor divergente no pedido %s: esperado %s XTR, recebido %s %s",
                order_id, expected, payment.get("total_amount"), payment.get("currency"),
            )

        if not self.db.mark_order_paid(order_id, charge_id=charge_id):
            log.info("Pedido %s já processado (corrida)", order_id)
            return

        updated = self.db.get_order(order_id)
        assert updated is not None
        self.fulfill_order(updated, user)

    # ------------------------- liberação de acesso -------------------------

    def fulfill_order(self, order: dict[str, Any], buyer: dict[str, Any] | None = None) -> None:
        user_id = int(order["user_id"])
        expiry = self.db.grant_entitlement(user_id, order["id"], int(order["days"]))
        expiry_text = self._expiry_text(expiry)

        if order["method"] == "stars":
            method_label = "Telegram Stars"
        elif order.get("provider") == "mercadopago":
            method_label = "Pix automático (Mercado Pago)"
        elif order.get("provider") == "pushinpay":
            method_label = "Pix automático (PushinPay)"
        else:
            method_label = "Pix"
        amount_label = (
            f"{order['amount']} ⭐" if order["currency"] == "XTR" else fmt_brl(int(order["amount"]))
        )

        if order["method"] == "stars" and buyer is not None:
            self.db.upsert_user(user_id, buyer.get("username"), buyer.get("first_name"))

        self.safe_send(
            user_id,
            "✅ <b>Pagamento confirmado!</b>\n\n"
            f"Pedido: <code>{esc(order['id'])}</code>\n"
            f"Seu acesso VIP está liberado ({esc(expiry_text)}).\n\n"
            "😈 <b>Agora é com você:</b> o conteúdo mais quente está te esperando. "
            "Entre no canal pelo botão abaixo e aproveite! 👇",
        )
        self.send_access_link(user_id, order["id"])

        username = order.get("username")
        name = order.get("full_name") or "Cliente"
        client_line = (
            f'<a href="tg://user?id={user_id}">{esc(name)}</a>'
            + (f" (@{esc(username)})" if username else "")
            + f" · ID <code>{user_id}</code>"
        )
        self.notify_admins(
            "💰 <b>Nova venda confirmada</b>\n\n"
            f"Pedido: <code>{esc(order['id'])}</code>\n"
            f"Cliente: {client_line}\n"
            f"Pagamento: <b>{esc(amount_label)}</b> via {esc(method_label)}\n"
            f"Acesso: <b>{esc(expiry_text)}</b>"
        )

    def _notify_access_granted_manual(self, user_id: int, expiry: int | None) -> None:
        self.safe_send(
            user_id,
            "🎁 <b>Acesso liberado!</b>\n\n"
            f"Validade: <b>{esc(self._expiry_text(expiry))}</b>",
        )
        self.send_access_link(user_id, "manual")

    def _is_channel_member(self, user_id: int) -> bool:
        try:
            member = self.api.get_chat_member(self.cfg.channel_id, user_id)
            status = member.get("status")
            if status in ("creator", "administrator", "member"):
                return True
            if status == "restricted" and member.get("is_member"):
                return True
            return False
        except TelegramError:
            return False

    def send_access_link(self, user_id: int, order_id: str) -> bool:
        """Cria um convite de uso único para o canal e envia ao cliente."""
        if self._is_channel_member(user_id):
            self.safe_send(
                user_id,
                "📺 Você já está no canal de vídeos. Aproveite!",
            )
            return True

        try:
            invite = self.api.create_chat_invite_link(
                self.cfg.channel_id,
                name=truncate(f"pedido-{order_id}", 32),
                expire_date=int(time.time()) + self.cfg.invite_ttl_hours * 3600,
                member_limit=1,
            )
            link = invite["invite_link"]
        except TelegramError as exc:
            log.error("Falha ao criar link de convite: %s", exc)
            self.safe_send(
                user_id,
                "✅ Seu pagamento foi confirmado, mas estou com dificuldade para gerar o link "
                "agora. O vendedor já foi avisado e vai te enviar o acesso em instantes.",
            )
            self.notify_admins(
                "⚠️ <b>Falha ao criar link do canal</b>\n\n"
                f"Cliente: <code>{user_id}</code> (pedido <code>{esc(order_id)}</code>)\n"
                f"Erro: {esc(exc.description)}\n\n"
                f"Depois de corrigir, use: <code>/link {user_id}</code>"
            )
            return False
        except Exception:
            log.exception("Erro inesperado ao criar convite")
            self.notify_admins(f"⚠️ Erro inesperado ao gerar link para <code>{user_id}</code>. Use /link {user_id}.")
            return False

        keyboard = {"inline_keyboard": [[
            {"text": "🔥 ENTRAR NO CANAL AGORA", "url": link}
        ]]}
        return self.safe_send(
            user_id,
            "🔓 <b>SEU ACESSO VIP ESTÁ LIBERADO!</b> 🔥\n\n"
            "😈 O conteúdo exclusivo está te esperando no canal privado.\n"
            "Toque no botão abaixo e entre agora.\n"
            f"⏰ O link é de <b>uso único</b> e expira em {self.cfg.invite_ttl_hours}h.",
            keyboard,
        )

    # ------------------------- Pix: confirmação manual -------------------------

    def confirm_pix_payment(self, order_id: str, admin_id: int) -> tuple[bool, str]:
        order = self.db.get_order(order_id)
        if order is None:
            return False, "Pedido não encontrado."
        if order["method"] != "pix":
            return False, "Este pedido não é um pagamento Pix."
        if order["status"] == "paid":
            return False, "Este pedido já foi confirmado anteriormente."
        if order["status"] != "pending":
            return False, f"Este pedido está com status “{order['status']}” e não pode ser confirmado."
        if not self.db.mark_order_paid(order_id, paid_by=admin_id):
            return False, "O pedido não está mais pendente."
        updated = self.db.get_order(order_id)
        assert updated is not None
        self.fulfill_order(updated)
        return True, f"✅ Pagamento do pedido <code>{esc(order_id)}</code> confirmado e acesso liberado."

    def _cancel_provider_payment(self, order: dict[str, Any]) -> tuple[bool, str]:
        """Cancela a cobrança no gateway, quando o gateway oferecer essa operação."""
        provider = order.get("provider")
        if provider == "pushinpay":
            # A API da PushinPay não oferece cancelamento de cobrança pendente;
            # o pedido é encerrado localmente e a cobrança deixa de ser consultada.
            return True, ""
        if provider != "mercadopago" or not order.get("provider_payment_id"):
            return True, ""
        if self.mp is None:
            return False, "cliente do Mercado Pago não configurado"
        try:
            self.mp.cancel_payment(str(order["provider_payment_id"]))
        except MercadoPagoError as exc:
            if exc.status_code == 404:
                return True, "pagamento não encontrado"
            return False, exc.message
        return True, ""

    def cancel_pix_order(self, order_id: str, admin_id: int) -> tuple[bool, str]:
        order = self.db.get_order(order_id)
        if order is None:
            return False, "Pedido não encontrado."
        if order["status"] != "pending":
            return False, f"Este pedido já está com status “{order['status']}”."
        cancelled, detail = self._cancel_provider_payment(order)
        if not cancelled:
            return False, f"Não consegui cancelar a cobrança no provedor: {esc(detail)}"
        if not self.db.cancel_order(order_id):
            return False, "O pedido não está mais pendente."
        self.safe_send(
            int(order["user_id"]),
            f"❌ O pedido <code>{esc(order_id)}</code> foi cancelado. "
            "Se você já pagou, fale com o vendedor. Use /start para gerar um novo Pix.",
        )
        return True, f"Pedido <code>{esc(order_id)}</code> cancelado."

    def user_cancel_order(self, order_id: str, user_id: int) -> tuple[bool, str]:
        order = self.db.get_order(order_id)
        if order is None or int(order["user_id"]) != user_id:
            return False, "Pedido não encontrado."
        if order["status"] != "pending":
            return False, "Este pedido já não está pendente."
        if order.get("provider") == "mercadopago" and order.get("provider_payment_id"):
            cancelled, _detail = self._cancel_provider_payment(order)
            if not cancelled:
                payment = self._fetch_provider_payment(order)
                if payment is not None and str(payment.get("status")) == "approved":
                    self._complete_auto_pix(order, payment)
                    return False, "Pagamento identificado! Seu acesso foi liberado."
                return False, "Não consegui cancelar agora. Tente novamente em instantes."
        elif order.get("provider") == "pushinpay" and order.get("provider_payment_id"):
            # Antes de cancelar localmente, tenta uma consulta se a janela de 1 minuto permitir.
            if self.db.try_claim_provider_check(
                order_id, now=int(time.time()), min_interval=PUSHINPAY_STATUS_CHECK_INTERVAL
            ):
                payment = self._fetch_provider_payment(order)
                if payment is not None:
                    status = str(payment.get("status") or "")
                    if status == "paid":
                        self._complete_auto_pix(order, payment)
                        return False, "Pagamento identificado! Seu acesso foi liberado."
                    if status == "canceled":
                        if self.db.expire_order(order_id):
                            self._notify_pix_expired(order, cancelled=True)
                        return (
                            True,
                            f"❌ Pedido <code>{esc(order_id)}</code> cancelado. Use /start para comprar novamente.",
                        )
        if not self.db.cancel_order(order_id):
            return False, "Este pedido já não está pendente."
        return (
            True,
            f"❌ Pedido <code>{esc(order_id)}</code> cancelado. Use /start para comprar novamente.",
        )

    # ------------------------- Pix automático: verificação de pagamento -------------------------

    def _fetch_provider_payment(self, order: dict[str, Any]) -> dict[str, Any] | None:
        provider = order.get("provider")
        pid = order.get("provider_payment_id")
        if not pid:
            return None
        if provider == "mercadopago":
            if self.mp is None:
                return None
            try:
                return self.mp.get_payment(str(pid))
            except MercadoPagoError as exc:
                log.warning(
                    "Falha ao consultar pagamento MP %s (pedido %s): %s",
                    pid, order.get("id"), exc,
                )
                return None
        if provider == "pushinpay":
            if self.pp is None:
                return None
            try:
                return self.pp.get_transaction(str(pid))
            except PushinPayError as exc:
                log.warning(
                    "Falha ao consultar pagamento PushinPay %s (pedido %s): %s",
                    pid, order.get("id"), exc,
                )
                return None
        return None

    def _complete_auto_pix(self, order: dict[str, Any], payment: dict[str, Any]) -> bool:
        order_id = str(order["id"])
        payment_id = str(payment.get("id") or order.get("provider_payment_id") or "")
        prefix = "pp" if order.get("provider") == "pushinpay" else "mp"
        if not self.db.mark_order_paid(order_id, charge_id=f"{prefix}-{payment_id}"):
            return False
        updated = self.db.get_order(order_id)
        if updated is not None:
            self.fulfill_order(updated)
        return True

    def _notify_pix_expired(self, order: dict[str, Any], *, cancelled: bool = False) -> None:
        reason = "cancelado ou expirou" if cancelled else "expirou"
        self.safe_send(
            int(order["user_id"]),
            f"⌛ O Pix do pedido <code>{esc(order['id'])}</code> foi {reason}. "
            "Use /start para gerar um novo código.",
        )

    def _process_pushinpay_order(self, order: dict[str, Any], now: int) -> None:
        order_id = str(order["id"])
        expires_at = order.get("expires_at")
        expired = bool(expires_at and int(expires_at) <= now)
        if not order.get("provider_payment_id"):
            if expired and self.db.expire_order(order_id):
                self._notify_pix_expired(order)
            return
        # A PushinPay limita a 1 consulta por transação a cada minuto. O claim é
        # atômico no banco e também vale para o botão "Já paguei".
        if not self.db.try_claim_provider_check(
            order_id, now=now, min_interval=PUSHINPAY_STATUS_CHECK_INTERVAL
        ):
            return
        payment = self._fetch_provider_payment(order)
        if payment is None:
            # Em falha de rede/404, aguarda até 5 min após a expiração antes de encerrar.
            if expired and now >= int(expires_at) + 300 and self.db.expire_order(order_id):
                self._notify_pix_expired(order)
            return
        status = str(payment.get("status") or "")
        if status == "paid":
            self._complete_auto_pix(order, payment)
        elif status == "canceled":
            if self.db.expire_order(order_id):
                self._notify_pix_expired(order, cancelled=True)
        elif status in ("created", "pending"):
            if expired and self.db.expire_order(order_id):
                self._notify_pix_expired(order)
        else:
            log.warning("Status desconhecido da PushinPay %r no pedido %s", status, order_id)

    def process_auto_pix_orders(self, now: int | None = None) -> None:
        """Consulta os pedidos Pix automáticos pendentes e libera os aprovados."""
        if not self.cfg.pix_auto:
            return
        now = int(time.time()) if now is None else int(now)
        for order in self.db.list_pending_auto_pix():
            provider = order.get("provider")
            if provider == "pushinpay":
                if self.pp is None:
                    continue
                self._process_pushinpay_order(order, now)
                continue
            if provider != "mercadopago" or self.mp is None:
                continue
            if not order.get("provider_payment_id"):
                if order.get("expires_at") and int(order["expires_at"]) <= now:
                    self.db.expire_order(order["id"])
                continue
            payment = self._fetch_provider_payment(order)
            if payment is None:
                continue
            status = str(payment.get("status") or "")
            if status == "approved":
                self._complete_auto_pix(order, payment)
            elif status in ("cancelled", "rejected", "refunded", "charged_back"):
                if self.db.expire_order(order["id"]):
                    self._notify_pix_expired(order, cancelled=True)
            elif order.get("expires_at") and int(order["expires_at"]) <= now:
                try:
                    self.mp.cancel_payment(str(order["provider_payment_id"]))
                except MercadoPagoError as exc:
                    if exc.status_code != 404:
                        log.warning("Falha ao cancelar Pix expirado %s: %s", order["id"], exc)
                        # Em erro de rede, tenta de novo por até 5 min antes de expirar localmente.
                        if now < int(order["expires_at"]) + 300:
                            continue
                if self.db.expire_order(order["id"]):
                    self._notify_pix_expired(order)

    def handle_checkpix_callback(self, cb_id: str, order_id: str, user_id: int) -> None:
        order = self.db.get_order(order_id)
        if order is None or int(order["user_id"]) != user_id:
            self.api.answer_callback_query(cb_id, "Pedido não encontrado.", True)
            return
        if order["status"] == "paid":
            self.api.answer_callback_query(cb_id, "Pagamento já confirmado! Seu acesso foi liberado. ✅", True)
            return
        if order["status"] != "pending":
            self.api.answer_callback_query(
                cb_id, "Este pedido não está mais pendente. Use /start para gerar outro.", True
            )
            return
        if order.get("provider") == "pushinpay":
            if not self.db.try_claim_provider_check(
                order_id, now=int(time.time()), min_interval=PUSHINPAY_STATUS_CHECK_INTERVAL
            ):
                self.api.answer_callback_query(
                    cb_id,
                    "Ainda não identificamos o pagamento. A verificação automática consulta o banco "
                    "a cada minuto; aguarde um instante. ⏳",
                )
                return
        payment = self._fetch_provider_payment(order)
        if payment is None:
            self.api.answer_callback_query(
                cb_id, "Não consegui consultar o pagamento agora. A verificação automática continua ativa. ⏳"
            )
            return
        status = str(payment.get("status") or "")
        if status in ("approved", "paid"):
            self._complete_auto_pix(order, payment)
            self.api.answer_callback_query(cb_id, "Pagamento confirmado! Acesso liberado. ✅", True)
        elif status in ("cancelled", "canceled", "rejected", "refunded", "charged_back"):
            if self.db.expire_order(order_id):
                self._notify_pix_expired(order, cancelled=True)
            self.api.answer_callback_query(cb_id, "Este Pix foi cancelado ou expirou. Gere outro em /start.", True)
        else:
            self.api.answer_callback_query(
                cb_id, "Ainda não identificamos o pagamento. A liberação é automática; aguarde alguns segundos. ⏳"
            )

    def _pix_loop(self) -> None:
        interval = max(1, self.cfg.pix_poll_seconds)
        while not self._stop.wait(interval):
            try:
                self.process_auto_pix_orders()
            except Exception:
                log.exception("Erro ao verificar pagamentos Pix automáticos")

    def refund_order(self, order_id: str, admin_id: int) -> tuple[bool, str]:
        order = self.db.get_order(order_id)
        if order is None:
            return False, "Pedido não encontrado."
        if order["status"] != "paid":
            return False, "Somente pedidos pagos podem ser estornados."
        if order["method"] != "stars" or not order.get("charge_id"):
            return False, "Estorno automático disponível apenas para pagamentos em Telegram Stars."
        try:
            self.api.refund_star_payment(int(order["user_id"]), str(order["charge_id"]))
        except TelegramError as exc:
            return False, f"❌ Telegram recusou o estorno: {esc(exc.description)}"
        self.db.mark_refunded(order_id)
        self.db.revoke_entitlement(int(order["user_id"]))
        self.kick_from_channel(int(order["user_id"]))
        self.safe_send(
            int(order["user_id"]),
            f"↩️ O pagamento do pedido <code>{esc(order_id)}</code> foi estornado e o acesso foi removido.",
        )
        return True, f"↩️ Pedido <code>{esc(order_id)}</code> estornado ({order['amount']} ⭐) e acesso removido."

    # ------------------------- callbacks -------------------------

    def handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = str(cb.get("data") or "")
        user = cb.get("from") or {}
        user_id = int(user["id"])
        msg = cb.get("message") or {}
        chat_id = int((msg.get("chat") or {}).get("id") or user_id)
        message_id = msg.get("message_id")

        try:
            self.db.upsert_user(user_id, user.get("username"), user.get("first_name"))
            if data == "pay:stars":
                self.api.answer_callback_query(cb_id)
                if not self.cfg.stars_enabled:
                    self.safe_send(
                        user_id,
                        "⭐ O pagamento em Stars foi desativado. Agora é só pelo Pix! 💠",
                    )
                    self.send_start(user_id, user_id)
                    return
                if user_id not in self.cfg.admin_ids and self.db.has_recent_pending(user_id, "stars", 600):
                    # Evita várias faturas pendentes criadas por cliques repetidos.
                    self.safe_send(user_id, "Você já tem um pagamento em Stars em aberto. Use a fatura enviada acima. 👆")
                    return
                self.start_stars_purchase(user_id, user)
            elif data == "pay:pix":
                self.api.answer_callback_query(cb_id)
                self.request_pix_purchase(user_id, user)
            elif data == "age_ok:pix":
                self.api.answer_callback_query(cb_id)
                if user_id not in self.cfg.admin_ids and self.db.has_recent_pending(user_id, "pix", 60):
                    self.safe_send(
                        user_id, "O código Pix que enviei acima ainda está válido. Use-o para pagar. 👆"
                    )
                    return
                self.start_pix_purchase(user_id, user, age_confirmed=True)
            elif data == "age_cancel":
                self.api.answer_callback_query(cb_id, "Compra cancelada.")
                if chat_id and message_id:
                    self._edit_message(
                        chat_id, message_id, "❌ Compra cancelada. Use /start quando quiser voltar."
                    )
            elif data == "access:link":
                ent = self.db.get_entitlement(user_id)
                if not ent or not self._entitlement_active(ent):
                    self.api.answer_callback_query(cb_id, "Você ainda não tem acesso ativo. Compre em /start.", True)
                    return
                self.api.answer_callback_query(cb_id, "Gerando seu link…")
                self.send_access_link(user_id, ent.get("order_id") or "manual")
            elif data.startswith("proof:"):
                order_id = data.split(":", 1)[1]
                order = self.db.get_order(order_id)
                if order is not None and order.get("provider") in ("mercadopago", "pushinpay"):
                    self.handle_checkpix_callback(cb_id, order_id, user_id)
                else:
                    self.handle_proof_callback(cb_id, order_id, user_id, chat_id, message_id)
            elif data.startswith("checkpix:"):
                self.handle_checkpix_callback(cb_id, data.split(":", 1)[1], user_id)
            elif data.startswith("confirm:"):
                order_id = data.split(":", 1)[1]
                if user_id not in self.cfg.admin_ids:
                    self.api.answer_callback_query(cb_id, "Apenas administradores.", True)
                    return
                ok, message = self.confirm_pix_payment(order_id, user_id)
                self.api.answer_callback_query(cb_id, "Confirmado!" if ok else "Não foi possível confirmar.", not ok)
                if ok and chat_id and message_id:
                    self._edit_admin_message(chat_id, message_id, f"✅ Pedido <code>{esc(order_id)}</code> confirmado por {esc(user.get('first_name') or user_id)}.\nAcesso liberado.")
            elif data.startswith("cancel:"):
                order_id = data.split(":", 1)[1]
                if user_id not in self.cfg.admin_ids:
                    self.api.answer_callback_query(cb_id, "Apenas administradores.", True)
                    return
                ok, message = self.cancel_pix_order(order_id, user_id)
                self.api.answer_callback_query(cb_id, "Pedido cancelado." if ok else "Não foi possível cancelar.", not ok)
                if ok and chat_id and message_id:
                    self._edit_admin_message(chat_id, message_id, f"❌ Pedido <code>{esc(order_id)}</code> cancelado por {esc(user.get('first_name') or user_id)}.")
            elif data.startswith("cancel_user:"):
                order_id = data.split(":", 1)[1]
                ok, message = self.user_cancel_order(order_id, user_id)
                if ok:
                    self.api.answer_callback_query(cb_id, "Pedido cancelado.")
                    if chat_id and message_id:
                        self._edit_message(chat_id, message_id, message)
                else:
                    self.api.answer_callback_query(cb_id, message[:200], True)
            else:
                self.api.answer_callback_query(cb_id)
        except TelegramError as exc:
            log.warning("Erro em callback: %s", exc)

    def handle_proof_callback(
        self, cb_id: str, order_id: str, user_id: int, chat_id: int, message_id: int | None
    ) -> None:
        order = self.db.get_order(order_id)
        if order is None or int(order["user_id"]) != user_id:
            self.api.answer_callback_query(cb_id, "Pedido não encontrado.", True)
            return
        if order["status"] != "pending":
            self.api.answer_callback_query(cb_id, "Este pedido já foi processado.", True)
            return
        if order.get("proof_at"):
            self.api.answer_callback_query(cb_id, "Já avisamos o vendedor. Aguarde a confirmação. ⏳", True)
            return

        self.db.mark_proof_sent(order_id)
        username = f"@{order['username']}" if order.get("username") else "sem @"
        keyboard = {"inline_keyboard": [[
            {"text": "✅ Confirmar pagamento", "callback_data": f"confirm:{order_id}"},
            {"text": "❌ Cancelar", "callback_data": f"cancel:{order_id}"},
        ]]}
        self.notify_admins(
            "🔔 <b>Cliente avisou que pagou o Pix</b>\n\n"
            f"Pedido: <code>{esc(order_id)}</code>\n"
            f"Cliente: {esc(order.get('full_name') or 'Cliente')} ({esc(username)} · <code>{user_id}</code>)\n"
            f"Valor: <b>{fmt_brl(int(order['amount']))}</b>\n\n"
            "Confira o recebimento no banco. Se caiu, confirme abaixo para liberar o acesso.",
            keyboard,
        )
        self.api.answer_callback_query(cb_id, "Aviso enviado! Aguarde a confirmação do pagamento. ⏳")

    def _edit_admin_message(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self.api.edit_message_text(chat_id, message_id, text)
        except TelegramError as exc:
            log.info("Não foi possível editar mensagem administrativa: %s", exc)

    def _edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        # Usa editMessageText sem parse_mode extra? O texto já contém HTML de pedido.
        try:
            self.api.edit_message_text(chat_id, message_id, text)
        except TelegramError as exc:
            log.info("Não foi possível editar mensagem: %s", exc)

    # ------------------------- my_chat_member -------------------------

    def handle_my_chat_member(self, update: dict[str, Any]) -> None:
        chat = update.get("chat") or {}
        if chat.get("type") != "channel":
            return
        new_member = update.get("new_chat_member") or {}
        status = new_member.get("status")
        title = chat.get("title", "canal")
        chat_id = chat.get("id")
        if status in ("administrator", "member"):
            self.notify_admins(
                "📡 <b>Bot adicionado a um canal</b>\n\n"
                f"Canal: {esc(title)}\n"
                f"ID: <code>{chat_id}</code>\n\n"
                "Se este é o canal dos vídeos, coloque esse ID em <code>CHANNEL_ID</code> no arquivo .env "
                "e reinicie o bot. O bot precisa ser administrador com permissão de convidar e banir usuários."
            )
        elif status in ("left", "kicked"):
            self.notify_admins(
                f"⚠️ O bot foi removido do canal {esc(title)} (<code>{chat_id}</code>)."
            )

    # ------------------------- expiração de acessos -------------------------

    def kick_from_channel(self, user_id: int) -> tuple[bool, str]:
        """Remove o usuário do canal (ban + unban para permitir novo convite depois)."""
        try:
            self.api.ban_chat_member(self.cfg.channel_id, user_id)
        except TelegramError as exc:
            desc_lower = exc.description.lower()
            if any(token in desc_lower for token in ("participant", "owner", "administrator", "user not found")):
                log.info("Não foi necessário remover %s do canal: %s", user_id, exc.description)
                return True, exc.description
            log.warning("Falha ao banir %s do canal: %s", user_id, exc)
            return False, exc.description
        try:
            self.api.unban_chat_member(self.cfg.channel_id, user_id)
        except TelegramError as exc:
            log.warning("Falha ao desbanir %s: %s", user_id, exc)
            return False, exc.description
        return True, "removido"

    def _expiry_loop(self) -> None:
        while not self._stop.wait(5):
            try:
                self.process_expirations()
            except Exception:
                log.exception("Erro ao verificar expirações")
            if self._stop.wait(max(10, self.cfg.expiry_check_seconds - 5)):
                break

    def process_expirations(self) -> None:
        expired = self.db.list_expired()
        for row in expired:
            user_id = int(row["user_id"])
            self.db.revoke_entitlement(user_id)
            kicked, detail = self.kick_from_channel(user_id)
            if not kicked:
                self.notify_admins(
                    f"⚠️ Acesso de <code>{user_id}</code> expirou, mas não consegui removê-lo do canal: "
                    f"{esc(detail)}"
                )
            self.safe_send(
                user_id,
                "⏰ Seu acesso VIP expirou.\n\n"
                "O conteúdo continua quente te esperando. "
                "Envie /start e renove agora.",
            )
            log.info("Acesso expirado e revogado: %s", user_id)

    # ------------------------- helpers -------------------------

    @staticmethod
    def _full_name(user: dict[str, Any]) -> str:
        name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p).strip()
        return name or "Cliente"


def main() -> int:
    try:
        cfg = load_config()
    except ValueError as exc:
        print(f"Erro de configuração: {exc}", file=sys.stderr)
        return 1

    bot = VideoSalesBot(cfg)
    try:
        bot.run()
    except KeyboardInterrupt:
        bot._stop.set()
        log.info("Bot encerrado pelo usuário.")
    except TelegramError as exc:
        if "getMe" in str(exc) or exc.method == "getMe":
            print(f"Não foi possível autenticar o bot: verifique BOT_TOKEN. ({exc})", file=sys.stderr)
            return 1
        log.exception("Erro do Telegram")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
