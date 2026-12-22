"""Cliente mínimo da Bot API do Telegram usando requests."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    def __init__(self, method: str, description: str, error_code: int | None = None):
        super().__init__(f"{method}: {description} (código {error_code})")
        self.method = method
        self.description = description
        self.error_code = error_code


class TelegramClient:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org") -> None:
        self.base_url = f"{api_base}/bot{token}"
        self.session = requests.Session()
        self._local = threading.local()

    def _thread_session(self) -> requests.Session:
        # Cada thread usa sua própria sessão; evita disputa entre o polling e
        # as threads de expiração/Pix e conexões keep-alive presas.
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session

    def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        files: dict[str, Any] | None = None,
        timeout: int = 60,
    ) -> Any:
        data = {k: v for k, v in (payload or {}).items() if v is not None}
        # Campos aninhados (ex.: reply_markup, prices) precisam ir como JSON;
        # booleanos precisam ir em minúsculas para a Bot API.
        for key, value in list(data.items()):
            if isinstance(value, bool):
                data[key] = "true" if value else "false"
            elif isinstance(value, (dict, list)):
                import json

                data[key] = json.dumps(value, ensure_ascii=False)

        attempts = 0
        while True:
            attempts += 1
            try:
                session = self._thread_session()
                resp = session.post(
                    f"{self.base_url}/{method}",
                    data=data,
                    files=files,
                    headers={"Connection": "close"},
                    timeout=(10, timeout),
                )
            except requests.RequestException as exc:
                if attempts >= 3:
                    raise TelegramError(method, f"falha de rede: {exc}") from exc
                time.sleep(min(2 * attempts, 5))
                continue

            try:
                body = resp.json()
            except ValueError as exc:
                raise TelegramError(method, f"resposta inválida HTTP {resp.status_code}") from exc

            if body.get("ok"):
                return body.get("result")

            error_code = body.get("error_code")
            description = str(body.get("description", "erro desconhecido"))
            retry_after = (body.get("parameters") or {}).get("retry_after")
            if error_code == 429 and retry_after and attempts <= 3:
                time.sleep(min(int(retry_after) + 1, 30))
                continue
            raise TelegramError(method, description, error_code)

    # ----- métodos usados pelo bot -----

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")

    def get_chat(self, chat_id: int) -> dict[str, Any]:
        return self.call("getChat", {"chat_id": chat_id})

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query", "my_chat_member", "pre_checkout_query"],
        }
        if offset:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15)

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        return self.call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
                "disable_web_page_preview": disable_web_page_preview,
            },
        )

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        return self.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            },
        )

    def send_photo(
        self,
        chat_id: int,
        photo: bytes,
        caption: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "sendPhoto",
            {
                "chat_id": chat_id,
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            },
            files={"photo": ("pix.png", photo, "image/png")},
        )

    def send_invoice(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("sendInvoice", payload)

    def answer_pre_checkout_query(self, query_id: str, ok: bool, error_message: str | None = None) -> Any:
        return self.call(
            "answerPreCheckoutQuery",
            {"pre_checkout_query_id": query_id, "ok": ok, "error_message": error_message},
        )

    def answer_callback_query(self, callback_id: str, text: str | None = None, show_alert: bool = False) -> Any:
        return self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text, "show_alert": show_alert},
        )

    def create_chat_invite_link(
        self, chat_id: int, *, name: str, expire_date: int, member_limit: int = 1
    ) -> dict[str, Any]:
        return self.call(
            "createChatInviteLink",
            {
                "chat_id": chat_id,
                "name": name,
                "expire_date": expire_date,
                "member_limit": member_limit,
            },
        )

    def get_chat_member(self, chat_id: int, user_id: int) -> dict[str, Any]:
        return self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def ban_chat_member(self, chat_id: int, user_id: int) -> Any:
        return self.call(
            "banChatMember", {"chat_id": chat_id, "user_id": user_id, "revoke_messages": False}
        )

    def unban_chat_member(self, chat_id: int, user_id: int) -> Any:
        return self.call("unbanChatMember", {"chat_id": chat_id, "user_id": user_id, "only_if_banned": True})

    def refund_star_payment(self, user_id: int, charge_id: str) -> Any:
        return self.call(
            "refundStarPayment", {"user_id": user_id, "telegram_payment_charge_id": charge_id}
        )
