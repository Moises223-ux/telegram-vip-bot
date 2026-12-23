"""Cliente mínimo da API Pix da PushinPay (Pix automático)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import requests

PUSHINPAY_BASE_URL = "https://api.pushinpay.com.br"
PUSHINPAY_SANDBOX_URL = "https://api-sandbox.pushinpay.com.br"
# A PushinPay permite no máximo 1 consulta de status por transação a cada minuto.
# Usamos uma folga para nunca ficar abaixo desse intervalo por arredondamento.
PUSHINPAY_STATUS_CHECK_INTERVAL = 62
BRT = timezone(timedelta(hours=-3))


class PushinPayError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"PushinPay HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class PushinPayClient:
    def __init__(
        self,
        token: str,
        base_url: str = PUSHINPAY_BASE_URL,
        timeout: int = 20,
    ) -> None:
        self.token = token
        self.base_url = (base_url or PUSHINPAY_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            resp = self.session.request(
                method, f"{self.base_url}{path}", json=body, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise PushinPayError(0, f"falha de rede: {exc}") from exc

        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None

        if resp.status_code == 404 and allow_404:
            return data

        if resp.status_code >= 400:
            message = _extract_error_message(data, resp.text, resp.status_code)
            raise PushinPayError(resp.status_code, message)

        return data

    def create_pix_charge(
        self,
        *,
        amount_cents: int,
        description: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents < 50:
            raise ValueError("O valor da cobrança PushinPay deve ser um inteiro de pelo menos 50 centavos")
        body: dict[str, Any] = {"value": amount_cents}
        if description:
            body["description"] = str(description)[:255]
        # Não enviamos webhook_url: o bot roda por polling e não tem servidor público.
        data = self._request("POST", "/api/pix/cashIn", body=body)
        return data if isinstance(data, dict) else {}

    def get_transaction(self, transaction_id: str | int) -> dict[str, Any] | None:
        path = f"/api/transactions/{quote(str(transaction_id), safe='')}"
        data = self._request("GET", path, allow_404=True)
        if not data:
            return None
        if isinstance(data, list):
            return data[0] if data and isinstance(data[0], dict) else None
        return data if isinstance(data, dict) else None


def _extract_error_message(data: Any, raw_text: str, status_code: int) -> str:
    parts: list[str] = []
    if isinstance(data, dict):
        for key in ("message", "error", "detail", "details"):
            value = data.get(key)
            if value:
                text = str(value)
                if text not in parts:
                    parts.append(text)
    elif isinstance(data, list) and data:
        parts.append(str(data[0]))
    if parts:
        return " - ".join(parts)
    text = (raw_text or "").strip()
    if text:
        return text[:300]
    return f"HTTP {status_code}"


def extract_pix_code(charge: dict[str, Any]) -> str | None:
    """Retorna o EMV copia-e-cola da cobrança (sem usar imagem base64 do provedor)."""
    if not isinstance(charge, dict):
        return None
    code = charge.get("qr_code")
    if not code:
        details = charge.get("pix_details")
        if isinstance(details, dict):
            code = details.get("emv")
    return str(code) if code else None


def extract_expiration_timestamp(charge: dict[str, Any]) -> int | None:
    """Extrai a expiração (ISO 8601) da resposta da PushinPay, se existir."""
    if not isinstance(charge, dict):
        return None
    raw = charge.get("expiration_date")
    if not raw:
        details = charge.get("pix_details")
        if isinstance(details, dict):
            raw = details.get("expiration_date")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BRT)
    return int(parsed.timestamp())
