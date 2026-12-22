"""Cliente mínimo da API de pagamentos do Mercado Pago (Pix automático)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import requests

MP_BASE_URL = "https://api.mercadopago.com"
BRT = timezone(timedelta(hours=-3))


class MercadoPagoError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Mercado Pago HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class MercadoPagoClient:
    def __init__(self, access_token: str, base_url: str = MP_BASE_URL, timeout: int = 20) -> None:
        self.access_token = access_token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        try:
            resp = self.session.request(
                method, f"{self.base_url}{path}", json=body, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise MercadoPagoError(0, f"falha de rede: {exc}") from exc
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            message = str(data.get("message") or data.get("error") or f"HTTP {resp.status_code}")
            causes = data.get("cause") or data.get("causes") or []
            if isinstance(causes, list) and causes:
                details = []
                for cause in causes:
                    if isinstance(cause, dict):
                        details.append(str(cause.get("description") or cause.get("code") or cause))
                    else:
                        details.append(str(cause))
                message = f"{message} ({'; '.join(details)})"
            raise MercadoPagoError(resp.status_code, message)
        return data if isinstance(data, dict) else {"data": data}

    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/users/me")

    def create_pix_payment(
        self,
        *,
        amount_cents: int,
        description: str,
        external_reference: str,
        payer_email: str,
        expiration_minutes: int = 30,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        expiration = datetime.now(BRT) + timedelta(minutes=expiration_minutes)
        body = {
            "transaction_amount": round(amount_cents / 100, 2),
            "description": description,
            "payment_method_id": "pix",
            "external_reference": external_reference,
            "payer": {"email": payer_email},
            "date_of_expiration": expiration.strftime("%Y-%m-%dT%H:%M:%S.000-03:00"),
        }
        return self._request(
            "POST",
            "/v1/payments",
            body=body,
            idempotency_key=idempotency_key or external_reference,
        )

    def get_payment(self, payment_id: str | int) -> dict[str, Any]:
        return self._request("GET", f"/v1/payments/{payment_id}")

    def cancel_payment(self, payment_id: str | int) -> dict[str, Any]:
        return self._request("PUT", f"/v1/payments/{payment_id}", body={"status": "cancelled"})


def extract_pix_data(payment: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Retorna (qr_code copia-e-cola, qr_code_base64, ticket_url)."""
    transaction_data = (payment.get("point_of_interaction") or {}).get("transaction_data") or {}
    return (
        transaction_data.get("qr_code"),
        transaction_data.get("qr_code_base64"),
        transaction_data.get("ticket_url"),
    )
