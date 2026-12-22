"""Geração de BR Code Pix (EMV) no padrão do Banco Central."""
from __future__ import annotations

import re
import unicodedata


def crc16_ccitt(payload: str) -> str:
    """CRC16-CCITT (poly 0x1021, init 0xFFFF), conforme manual do Pix."""
    crc = 0xFFFF
    for byte in payload.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _field(field_id: str, value: str) -> str:
    return f"{field_id}{len(value):02d}{value}"


def _ascii_upper(value: str, max_len: int) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9 ]", " ", ascii_text).strip().upper()
    return cleaned[:max_len].strip() or "NA"


def sanitize_txid(value: str) -> str:
    """O txid do Pix aceita somente letras, números e até 25 caracteres."""
    cleaned = re.sub(r"[^A-Za-z0-9]", "", value).upper()
    return cleaned[:25] or "***"


def build_pix_payload(
    *,
    key: str,
    name: str,
    city: str,
    amount_cents: int | None = None,
    txid: str = "***",
) -> str:
    """Monta o Pix copia-e-cola (BR Code) estático."""
    key = key.strip()
    if not key:
        raise ValueError("Chave Pix vazia")

    merchant_account = _field("00", "br.gov.bcb.pix") + _field("01", key)
    payload = (
        _field("00", "01")
        + _field("26", merchant_account)
        + _field("52", "0000")
        + _field("53", "986")
    )
    if amount_cents is not None:
        if amount_cents <= 0:
            raise ValueError("Valor Pix deve ser maior que zero")
        payload += _field("54", f"{amount_cents / 100:.2f}")
    payload += (
        _field("58", "BR")
        + _field("59", _ascii_upper(name, 25))
        + _field("60", _ascii_upper(city, 15))
        + _field("62", _field("05", sanitize_txid(txid)))
    )
    payload += "6304"
    return payload + crc16_ccitt(payload)
