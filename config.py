"""Configuração do bot carregada de variáveis de ambiente / arquivo .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """Carrega um .env simples sem sobrescrever variáveis já definidas."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _parse_ids(value: str) -> set[int]:
    ids: set[int] = set()
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError as exc:
            raise ValueError(f"ADMIN_IDS inválido: {part!r} não é um número") from exc
    return ids


@dataclass
class Config:
    bot_token: str
    admin_ids: set[int]
    channel_id: int
    bot_name: str = "Canal de Vídeos"
    plan_name: str = "Acesso aos vídeos"
    description: str = ""
    price_brl_cents: int = 2990
    price_stars: int = 100
    subscription_days: int = 30
    invite_ttl_hours: int = 24
    payment_methods: tuple[str, ...] = ("stars", "pix")
    pix_key: str = ""
    # Nome/cidade do titular não são enviados no BR Code; o bot usa PIX/BRASIL.
    pix_name: str = "PIX"
    pix_city: str = "BRASIL"
    pix_mode: str = "manual"  # "manual" (Pix copia-e-cola + admin confirma) ou "auto" (gateway)
    pix_provider: str = ""  # "", "pushinpay" ou "mercadopago"; vazio detecta automaticamente
    mercadopago_access_token: str = ""
    pushinpay_token: str = ""
    pushinpay_base_url: str = "https://api.pushinpay.com.br"
    pix_poll_seconds: int = 5
    pix_expiration_minutes: int = 30
    db_path: str = field(default_factory=lambda: str(BASE_DIR / "data" / "bot.db"))
    api_base: str = "https://api.telegram.org"
    expiry_check_seconds: int = 300
    support_contact: str = ""

    @property
    def auto_pix_provider(self) -> str:
        """Gateway usado no Pix automático: 'pushinpay', 'mercadopago' ou ''."""
        if "pix" not in self.payment_methods or self.pix_mode != "auto":
            return ""
        explicit = (self.pix_provider or "").strip().lower()
        if explicit == "pushinpay":
            return "pushinpay" if self.pushinpay_token.strip() else ""
        if explicit == "mercadopago":
            return "mercadopago" if self.mercadopago_access_token.strip() else ""
        if explicit:
            return ""
        # Sem PIX_PROVIDER: PushinPay tem prioridade (não expõe os dados do titular).
        if self.pushinpay_token.strip():
            return "pushinpay"
        if self.mercadopago_access_token.strip():
            return "mercadopago"
        return ""

    @property
    def pix_auto(self) -> bool:
        return bool(self.auto_pix_provider)

    @property
    def pix_manual(self) -> bool:
        return (
            "pix" in self.payment_methods
            and self.pix_mode == "manual"
            and bool(self.pix_key.strip())
        )

    @property
    def pix_enabled(self) -> bool:
        return self.pix_auto or self.pix_manual

    @property
    def stars_enabled(self) -> bool:
        return "stars" in self.payment_methods and self.price_stars > 0

    def validate(self) -> None:
        problems: list[str] = []
        if not self.bot_token:
            problems.append("BOT_TOKEN é obrigatório")
        if not self.admin_ids:
            problems.append("ADMIN_IDS é obrigatório (ex.: 123456789)")
        if not self.channel_id:
            problems.append("CHANNEL_ID é obrigatório (ex.: -1001234567890)")
        if self.price_brl_cents <= 0:
            problems.append("PRICE_BRL deve ser maior que zero")
        if self.subscription_days < 0:
            problems.append("SUBSCRIPTION_DAYS não pode ser negativo (0 = vitalício)")
        if self.invite_ttl_hours <= 0:
            problems.append("INVITE_TTL_HOURS deve ser maior que zero")
        if self.pix_mode not in ("auto", "manual"):
            problems.append("PIX_MODE deve ser 'auto' ou 'manual'")
        provider_explicit = (self.pix_provider or "").strip().lower()
        if provider_explicit not in ("", "pushinpay", "mercadopago"):
            problems.append("PIX_PROVIDER deve ser 'pushinpay', 'mercadopago' ou vazio")
        if "pix" in self.payment_methods and self.pix_mode == "auto":
            if provider_explicit == "pushinpay" and not self.pushinpay_token.strip():
                problems.append("PIX_PROVIDER=pushinpay exige PUSHINPAY_TOKEN")
            elif provider_explicit == "mercadopago" and not self.mercadopago_access_token.strip():
                problems.append("PIX_PROVIDER=mercadopago exige MERCADOPAGO_ACCESS_TOKEN")
            elif not provider_explicit and not (
                self.pushinpay_token.strip() or self.mercadopago_access_token.strip()
            ):
                problems.append(
                    "PIX_MODE=auto exige PUSHINPAY_TOKEN (recomendado) ou MERCADOPAGO_ACCESS_TOKEN"
                )
        if self.pix_poll_seconds < 1:
            problems.append("PIX_POLL_SECONDS deve ser pelo menos 1")
        if self.pix_expiration_minutes < 5:
            problems.append("PIX_EXPIRATION_MINUTES deve ser pelo menos 5")
        unknown = set(self.payment_methods) - {"stars", "pix"}
        if unknown:
            problems.append(f"PAYMENT_METHODS inválido: {sorted(unknown)}")
        if not self.stars_enabled and not self.pix_enabled:
            problems.append(
                "Nenhum meio de pagamento ativo: configure PRICE_STARS>0 para Stars "
                "ou PIX_KEY + PAYMENT_METHODS=pix"
            )
        if problems:
            raise ValueError("Configuração inválida:\n- " + "\n- ".join(problems))


def load_config(env_path: Path | None = None) -> Config:
    load_dotenv(env_path or (BASE_DIR / ".env"))

    def env(name: str, default: str = "") -> str:
        return os.environ.get(name, default).strip()

    def env_int(name: str, default: int) -> int:
        raw = env(name, "")
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} deve ser um número inteiro, recebido: {raw!r}") from exc

    methods_raw = env("PAYMENT_METHODS", "stars,pix").lower()
    methods = tuple(m.strip() for m in methods_raw.split(",") if m.strip())

    mercadopago_token = env("MERCADOPAGO_ACCESS_TOKEN")
    pushinpay_token = env("PUSHINPAY_TOKEN")
    pix_mode = env("PIX_MODE").lower()
    if not pix_mode:
        # Com token de gateway, o Pix automático é ativado por padrão.
        pix_mode = "auto" if (pushinpay_token or mercadopago_token) else "manual"

    channel_raw = env("CHANNEL_ID", "")
    channel_id = 0
    if channel_raw:
        try:
            channel_id = int(channel_raw)
        except ValueError as exc:
            raise ValueError(f"CHANNEL_ID deve ser numérico (ex.: -1001234567890), recebido: {channel_raw!r}") from exc

    db_path = env("DB_PATH", str(BASE_DIR / "data" / "bot.db"))
    if not Path(db_path).is_absolute():
        db_path = str(BASE_DIR / db_path)

    config = Config(
        bot_token=env("BOT_TOKEN"),
        admin_ids=_parse_ids(env("ADMIN_IDS")),
        channel_id=channel_id,
        bot_name=env("BOT_NAME", "Canal de Vídeos"),
        plan_name=env("PLAN_NAME", "Acesso aos vídeos"),
        description=env("DESCRIPTION", "").replace("\\n", "\n"),
        price_brl_cents=env_int("PRICE_BRL_CENTS", 2990),
        price_stars=env_int("PRICE_STARS", 100),
        subscription_days=env_int("SUBSCRIPTION_DAYS", 30),
        invite_ttl_hours=env_int("INVITE_TTL_HOURS", 24),
        payment_methods=methods,
        pix_key=env("PIX_KEY"),
        pix_name=env("PIX_NAME", "PIX"),
        pix_city=env("PIX_CITY", "BRASIL"),
        pix_mode=pix_mode,
        pix_provider=env("PIX_PROVIDER").lower(),
        mercadopago_access_token=mercadopago_token,
        pushinpay_token=pushinpay_token,
        pushinpay_base_url=env("PUSHINPAY_BASE_URL", "https://api.pushinpay.com.br").rstrip("/")
        or "https://api.pushinpay.com.br",
        pix_poll_seconds=env_int("PIX_POLL_SECONDS", 5),
        pix_expiration_minutes=env_int("PIX_EXPIRATION_MINUTES", 30),
        db_path=db_path,
        api_base=env("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
        expiry_check_seconds=env_int("EXPIRY_CHECK_SECONDS", 300),
        support_contact=env("SUPPORT_CONTACT"),
    )
    config.validate()
    return config
