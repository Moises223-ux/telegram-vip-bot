#!/usr/bin/env python3
"""Assistente de configuração do bot: valida token, detecta admin/canal e inicia o bot."""
from __future__ import annotations

import getpass
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PID_PATH = BASE_DIR / "bot.pid"
LOG_PATH = BASE_DIR / "bot.log"
VENV_PYTHON = BASE_DIR / ".venv" / "bin" / "python"
TG_API = "https://api.telegram.org"
MP_API = "https://api.mercadopago.com"
PP_API = "https://api.pushinpay.com.br"

ENV_ORDER = [
    "BOT_TOKEN",
    "ADMIN_IDS",
    "CHANNEL_ID",
    "BOT_NAME",
    "PLAN_NAME",
    "DESCRIPTION",
    "PRICE_BRL_CENTS",
    "PRICE_STARS",
    "PAYMENT_METHODS",
    "SUBSCRIPTION_DAYS",
    "INVITE_TTL_HOURS",
    "SUPPORT_CONTACT",
    "PIX_MODE",
    "PIX_PROVIDER",
    "PUSHINPAY_TOKEN",
    "PUSHINPAY_BASE_URL",
    "MERCADOPAGO_ACCESS_TOKEN",
    "PIX_POLL_SECONDS",
    "PIX_EXPIRATION_MINUTES",
    "PIX_KEY",
    "PIX_NAME",
    "PIX_CITY",
    "DB_PATH",
    "EXPIRY_CHECK_SECONDS",
]


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def write_env_file(path: Path, values: dict[str, str]) -> None:
    lines = ["# Gerado pelo setup.py — não compartilhe este arquivo."]
    written = set()
    for key in ENV_ORDER:
        if key in values:
            lines.append(f"{key}={str(values[key]).replace(chr(10), ' ')}")
            written.add(key)
    for key, value in values.items():
        if key not in written:
            lines.append(f"{key}={str(value).replace(chr(10), ' ')}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ask(prompt: str, default: str = "", required: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            value = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelado.")
            raise SystemExit(1)
        if not value:
            value = default
        if value or not required:
            return value
        print("  ⚠️  Campo obrigatório.")


def ask_secret(prompt: str, current: str = "") -> str:
    hint = " (Enter para manter o atual)" if current else ""
    while True:
        try:
            value = getpass.getpass(f"{prompt}{hint}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelado.")
            raise SystemExit(1)
        if not value:
            value = current
        if value:
            return value
        print("  ⚠️  Campo obrigatório.")


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "S/n" if default else "s/N"
    while True:
        value = ask(f"{prompt} [{hint}]").lower()
        if not value:
            return default
        if value in ("s", "sim", "y", "yes"):
            return True
        if value in ("n", "nao", "não", "no"):
            return False
        print("  Responda com s ou n.")


def parse_price_to_cents(text: str) -> int | None:
    cleaned = text.strip().replace("R$", "").replace(" ", "")
    if not cleaned:
        return None
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    cents = round(value * 100)
    return cents if cents > 0 else None


def fmt_brl(cents: int) -> str:
    return f"R$ {cents // 100:,}".replace(",", ".") + f",{cents % 100:02d}"


def parse_ids(text: str) -> list[int]:
    ids: list[int] = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        uid = int(part)
        if uid not in ids:
            ids.append(uid)
    return ids


def pid_running() -> int | None:
    if not PID_PATH.exists():
        return None
    try:
        pid = int(PID_PATH.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, ProcessLookupError, PermissionError, OSError):
        return None


def stop_bot() -> None:
    pid = pid_running()
    if pid is None:
        PID_PATH.unlink(missing_ok=True)
        return
    print(f"Parando o bot atual (PID {pid})...")
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.25)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    PID_PATH.unlink(missing_ok=True)


def start_bot() -> bool:
    python_bin = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    log_file = open(LOG_PATH, "ab")
    proc = subprocess.Popen(
        [python_bin, "bot.py"],
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_file.close()
    PID_PATH.write_text(str(proc.pid))
    time.sleep(3)
    if proc.poll() is not None:
        PID_PATH.unlink(missing_ok=True)
        print("\n❌ O bot encerrou logo após iniciar. Últimas linhas do log:")
        try:
            lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines[-15:]:
                print("   " + line)
        except OSError:
            pass
        return False
    print(f"\n✅ Bot iniciado em segundo plano (PID {proc.pid}).")
    print(f"   Logs: {LOG_PATH}")
    return True


# ---------------------------------------------------------------------------
# Telegram / Mercado Pago
# ---------------------------------------------------------------------------

def tg_call(token: str, method: str, payload: dict | None = None, timeout: int = 20):
    data = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in (payload or {}).items()}
    try:
        resp = requests.post(f"{TG_API}/bot{token}/{method}", data=data, timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(f"falha de rede: {exc}") from exc
    try:
        body = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"resposta inválida HTTP {resp.status_code}") from exc
    if not body.get("ok"):
        raise RuntimeError(str(body.get("description") or body))
    return body.get("result")


def validate_mp_token(token: str) -> tuple[dict | None, str | None]:
    try:
        resp = requests.get(
            f"{MP_API}/users/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
    except requests.RequestException as exc:
        return None, f"falha de rede: {exc}"
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 200:
        return data, None
    message = data.get("message") or data.get("error") or f"HTTP {resp.status_code}"
    return None, f"HTTP {resp.status_code}: {message}"


def validate_pushinpay_token(token: str, base_url: str = PP_API) -> tuple[dict | None, str | None]:
    try:
        resp = requests.get(
            f"{base_url.rstrip('/')}/api/balance",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=20,
        )
    except requests.RequestException as exc:
        return None, f"falha de rede: {exc}"
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 200:
        return data if isinstance(data, dict) else {"ok": True}, None
    message = ""
    if isinstance(data, dict):
        message = data.get("message") or data.get("error") or data.get("detail") or ""
    return None, f"HTTP {resp.status_code}: {message or 'token recusado'}"


def validate_channel(token: str, bot_id: int, raw: str) -> tuple[int, dict] | None:
    raw = raw.strip()
    try:
        if raw.startswith("@"):
            chat = tg_call(token, "getChat", {"chat_id": raw})
            chat_id = int(chat["id"])
        else:
            chat_id = int(raw)
            chat = tg_call(token, "getChat", {"chat_id": chat_id})
    except (ValueError, RuntimeError, KeyError) as exc:
        print(f"  ⚠️  Não consegui acessar esse canal: {exc}")
        return None
    if chat.get("type") != "channel":
        print("  ⚠️  Esse chat não é um canal.")
        return None
    try:
        member = tg_call(token, "getChatMember", {"chat_id": chat_id, "user_id": bot_id})
    except RuntimeError as exc:
        print(f"  ⚠️  Não consegui verificar o bot no canal: {exc}")
        return None
    if member.get("status") != "administrator" or not member.get("can_invite_users"):
        print(
            "  ⚠️  O bot precisa ser ADMINISTRADOR do canal com a permissão "
            "'Convidar usuários via link'."
        )
        return None
    if not member.get("can_restrict_members"):
        print(
            "  ℹ️  O bot não tem a permissão 'Banir usuários' no canal. O acesso será "
            "liberado normalmente, mas não será possível remover quem expirar."
        )
    return chat_id, chat


def discover_updates(token: str, timeout_seconds: int = 90) -> tuple[dict[int, str], dict[int, dict]]:
    admins: dict[int, str] = {}
    channels: dict[int, dict] = {}
    offset = 0
    deadline = time.time() + timeout_seconds
    last_hint = 0.0
    print(
        "\nAgora, no Telegram:\n"
        "  1) Envie /start para o seu bot no privado.\n"
        "  2) Adicione o bot como ADMINISTRADOR do canal privado dos vídeos\n"
        "     (com as permissões 'Convidar usuários via link' e 'Banir usuários').\n"
    )
    try:
        input("Pressione Enter quando terminar (vou detectar tudo automaticamente)...")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelado.")
        raise SystemExit(1)

    while time.time() < deadline:
        try:
            updates = tg_call(
                token,
                "getUpdates",
                {"offset": offset, "timeout": 4, "allowed_updates": ["message", "my_chat_member"]},
                timeout=15,
            )
        except RuntimeError as exc:
            print(f"  ⚠️  Erro consultando o Telegram: {exc}")
            time.sleep(2)
            continue
        for update in updates:
            offset = max(offset, int(update["update_id"]) + 1)
            if "message" in update:
                msg = update["message"]
                chat = msg.get("chat") or {}
                frm = msg.get("from") or {}
                if frm and not frm.get("is_bot") and chat.get("type") == "private":
                    uid = int(frm["id"])
                    if uid not in admins:
                        name = frm.get("first_name") or "Usuário"
                        if frm.get("username"):
                            name += f" (@{frm['username']})"
                        admins[uid] = name
                        print(f"  ✓ Usuário detectado: {name} — ID {uid}")
            if "my_chat_member" in update:
                mcm = update["my_chat_member"]
                chat = mcm.get("chat") or {}
                status = (mcm.get("new_chat_member") or {}).get("status")
                if chat.get("type") == "channel" and status in ("administrator", "member"):
                    cid = int(chat["id"])
                    if cid not in channels:
                        channels[cid] = chat
                        print(f"  ✓ Canal detectado: {chat.get('title', 'sem nome')} — ID {cid}")
        if admins and channels:
            break
        if time.time() - last_hint > 20:
            missing = []
            if not admins:
                missing.append("enviar /start para o bot no privado")
            if not channels:
                missing.append("adicionar o bot como administrador no canal")
            print("  ⏳ Aguardando: " + " e ".join(missing) + "...")
            last_hint = time.time()
    return admins, channels


# ---------------------------------------------------------------------------
# Fluxo principal
# ---------------------------------------------------------------------------

def main() -> int:
    print("=" * 60)
    print("  Assistente de configuração — Bot de Vídeos no Telegram")
    print("=" * 60)

    existing = read_env_file(ENV_PATH)
    if existing.get("PIX_KEY") == "chave-pix@exemplo.com":
        existing["PIX_KEY"] = ""
    if existing.get("PIX_NAME") in ("SEU NOME", "VENDEDOR"):
        existing["PIX_NAME"] = "PIX"
    if existing.get("PIX_CITY") == "SAO PAULO":
        existing["PIX_CITY"] = "BRASIL"
    if ENV_PATH.exists():
        print(f"Encontrei um .env existente; os valores atuais serão as sugestões padrão.\n")

    running_pid = pid_running()
    if running_pid:
        print(f"O bot está rodando (PID {running_pid}); vou parar para reconfigurar.")
        stop_bot()

    # 1) Token do bot
    print("\n[1/5] Token do bot (@BotFather -> /newbot)")
    while True:
        token = ask_secret("Cole o BOT_TOKEN", existing.get("BOT_TOKEN", ""))
        try:
            tg_call(token, "deleteWebhook")
        except RuntimeError:
            pass
        try:
            me = tg_call(token, "getMe")
            break
        except RuntimeError as exc:
            print(f"  ❌ Token inválido ou sem conexão: {exc}")
            if existing.get("BOT_TOKEN"):
                existing["BOT_TOKEN"] = ""
    bot_id = int(me["id"])
    bot_username = me.get("username", "")
    print(f"  ✓ Conectado como @{bot_username} (ID {bot_id})")

    # 2) Administradores e canal
    print("\n[2/5] Seu ID de administrador e o canal de vídeos")
    detected_admins, detected_channels = discover_updates(token)

    default_admins = ",".join(str(uid) for uid in detected_admins) or existing.get("ADMIN_IDS", "")
    while True:
        raw_admins = ask(
            "IDs dos administradores (separe por vírgula; use o ID detectado acima)",
            default_admins,
            required=True,
        )
        try:
            admin_ids = parse_ids(raw_admins)
            if admin_ids:
                break
        except ValueError:
            pass
        print("  ⚠️  Digite apenas números separados por vírgula.")
    print(f"  ✓ Administradores: {', '.join(str(i) for i in admin_ids)}")

    if len(detected_channels) == 1:
        cid, chat = next(iter(detected_channels.items()))
        print(f"  ✓ Usando o canal detectado: {chat.get('title', 'canal')} ({cid})")
        validated = validate_channel(token, bot_id, str(cid))
        if validated is None:
            detected_channels = {}
    elif len(detected_channels) > 1:
        print("  Vários canais detectados:")
        items = list(detected_channels.items())
        for idx, (cid, chat) in enumerate(items, start=1):
            print(f"    {idx}) {chat.get('title', 'canal')} — {cid}")
        while True:
            choice = ask("Escolha o número do canal dos vídeos (0 = digitar manualmente)", "1")
            if choice == "0":
                validated = None
                break
            try:
                cid = int(items[int(choice) - 1][0])
                validated = validate_channel(token, bot_id, str(cid))
                if validated:
                    break
            except (ValueError, IndexError):
                pass
            print("  ⚠️  Escolha inválida.")
        if validated is None:
            detected_channels = {}
    else:
        validated = None
        print("  ℹ️  Não detectei o canal automaticamente.")
        print("     Dica: remova e adicione o bot novamente como administrador do canal,")
        print("     ou informe o ID numérico (-100...) / @username de um canal público.")

    if not detected_channels:
        default_channel = existing.get("CHANNEL_ID", "")
        while True:
            raw_channel = ask("CHANNEL_ID (ID numérico ou @username do canal)", default_channel, required=True)
            validated = validate_channel(token, bot_id, raw_channel)
            if validated:
                break
            if ask_yes_no("Tentar outro valor?", True):
                continue
            print("  ❌ Sem um canal válido não é possível continuar.")
            return 1
    channel_id, channel_chat = validated
    print(f"  ✓ Canal: {channel_chat.get('title', 'canal')} — ID {channel_id}")

    # 3) Oferta
    print("\n[3/5] Oferta e preços")
    bot_name = ask("Nome exibido no bot", existing.get("BOT_NAME", "Canal de Vídeos"))
    plan_name = ask("Nome do plano", existing.get("PLAN_NAME", "Acesso aos vídeos"))
    description = ask(
        "Descrição (opcional)",
        existing.get(
            "DESCRIPTION",
            "Todos os vídeos organizados em um canal privado. Acesso liberado após o pagamento.",
        ),
    )
    current_brl = int(existing.get("PRICE_BRL_CENTS", "2990") or 2990)
    while True:
        raw_price = ask("Preço em reais para Pix", f"{current_brl / 100:.2f}".replace(".", ","), required=True)
        price_brl_cents = parse_price_to_cents(raw_price)
        if price_brl_cents:
            break
        print("  ⚠️  Preço inválido. Exemplo: 29,90")
    while True:
        raw_stars = ask("Preço em Telegram Stars (0 = desativar Stars)", existing.get("PRICE_STARS", "100"))
        try:
            price_stars = int(raw_stars)
            if price_stars >= 0:
                break
        except ValueError:
            pass
        print("  ⚠️  Digite um número inteiro (ex.: 100).")
    raw_days = ask("Duração do acesso em dias (0 = vitalício)", existing.get("SUBSCRIPTION_DAYS", "30"))
    try:
        subscription_days = max(0, int(raw_days))
    except ValueError:
        subscription_days = 30
    support_contact = ask("Contato de suporte opcional (@usuario ou link)", existing.get("SUPPORT_CONTACT", ""))

    # 4) Pagamento
    print("\n[4/5] Forma de pagamento")
    existing_methods = existing.get("PAYMENT_METHODS", "stars").strip()
    if existing_methods == "stars":
        default_choice = "4"
    elif existing.get("PIX_MODE") == "manual":
        default_choice = "3"
    elif existing.get("PUSHINPAY_TOKEN"):
        default_choice = "1"
    elif existing.get("MERCADOPAGO_ACCESS_TOKEN"):
        default_choice = "2"
    else:
        default_choice = "1"
    print("  1) Pix automático via PushinPay + Telegram Stars (recomendado)")
    print("  2) Pix automático via Mercado Pago + Telegram Stars")
    print("  3) Pix manual (você confirma cada Pix no bot) + Telegram Stars")
    print("  4) Somente Telegram Stars (100% automático, sem cadastro extra)")
    payment_choice = ask("Escolha uma opção", default_choice)
    while payment_choice not in ("1", "2", "3", "4"):
        payment_choice = ask("Escolha 1, 2, 3 ou 4", default_choice)

    env_updates: dict[str, str] = {
        "BOT_TOKEN": token,
        "ADMIN_IDS": ",".join(str(i) for i in admin_ids),
        "CHANNEL_ID": str(channel_id),
        "BOT_NAME": bot_name,
        "PLAN_NAME": plan_name,
        "DESCRIPTION": description,
        "PRICE_BRL_CENTS": str(price_brl_cents),
        "PRICE_STARS": str(price_stars),
        "SUBSCRIPTION_DAYS": str(subscription_days),
        "INVITE_TTL_HOURS": existing.get("INVITE_TTL_HOURS", "24"),
        "SUPPORT_CONTACT": support_contact,
        "PIX_POLL_SECONDS": existing.get("PIX_POLL_SECONDS", "5"),
        "PIX_EXPIRATION_MINUTES": existing.get("PIX_EXPIRATION_MINUTES", "30"),
        "DB_PATH": existing.get("DB_PATH", "data/bot.db"),
        "EXPIRY_CHECK_SECONDS": existing.get("EXPIRY_CHECK_SECONDS", "300"),
        "PIX_NAME": "PIX",
        "PIX_CITY": "BRASIL",
        "PIX_KEY": existing.get("PIX_KEY", ""),
        "PIX_PROVIDER": existing.get("PIX_PROVIDER", ""),
        "PUSHINPAY_TOKEN": existing.get("PUSHINPAY_TOKEN", ""),
        "PUSHINPAY_BASE_URL": existing.get("PUSHINPAY_BASE_URL", PP_API),
        "MERCADOPAGO_ACCESS_TOKEN": existing.get("MERCADOPAGO_ACCESS_TOKEN", ""),
    }

    if payment_choice == "1":
        if price_stars <= 0:
            print("  ⚠️  Stars está com preço 0; o bot ficará somente com Pix.")
        print("\n  PushinPay -> app.pushinpay.com.br -> API/Token da conta:")
        while True:
            pp_token = ask_secret("PUSHINPAY_TOKEN", existing.get("PUSHINPAY_TOKEN", ""))
            if pp_token.lower() in ("pular", "manual"):
                payment_choice = "3"
                break
            data, error = validate_pushinpay_token(pp_token, env_updates["PUSHINPAY_BASE_URL"])
            if data is not None:
                print("  ✓ PushinPay conectado.")
                env_updates["PUSHINPAY_TOKEN"] = pp_token
                env_updates["PIX_PROVIDER"] = "pushinpay"
                env_updates["PIX_MODE"] = "auto"
                env_updates["MERCADOPAGO_ACCESS_TOKEN"] = ""
                break
            print(f"  ❌ Token da PushinPay recusado: {error}")
            if not ask_yes_no("Tentar outro token? (n = usar Mercado Pago)", True):
                payment_choice = "2"
                break

    if payment_choice == "2":
        if price_stars <= 0:
            print("  ⚠️  Stars está com preço 0; o bot ficará somente com Pix.")
        print("\n  Mercado Pago -> Developers -> Credenciais -> Access Token de produção:")
        while True:
            mp_token = ask_secret("MERCADOPAGO_ACCESS_TOKEN", existing.get("MERCADOPAGO_ACCESS_TOKEN", ""))
            if mp_token.lower() in ("pular", "manual"):
                payment_choice = "3"
                break
            data, error = validate_mp_token(mp_token)
            if data is not None:
                label = data.get("nickname") or data.get("email") or str(data.get("id", "conta"))
                print(f"  ✓ Mercado Pago conectado: {label}")
                if mp_token.startswith("TEST-"):
                    print("  ⚠️  Atenção: este é um token de TESTE (não recebe pagamentos reais).")
                    if not ask_yes_no("Continuar mesmo assim?", False):
                        continue
                env_updates["MERCADOPAGO_ACCESS_TOKEN"] = mp_token
                env_updates["PUSHINPAY_TOKEN"] = ""
                env_updates["PIX_PROVIDER"] = "mercadopago"
                env_updates["PIX_MODE"] = "auto"
                break
            print(f"  ❌ Token do Mercado Pago recusado: {error}")
            if not ask_yes_no("Tentar outro token? (n = usar Pix manual)", True):
                payment_choice = "3"
                break

    if payment_choice == "3":
        env_updates["PIX_MODE"] = "manual"
        env_updates["PIX_PROVIDER"] = ""
        env_updates["PUSHINPAY_TOKEN"] = ""
        env_updates["MERCADOPAGO_ACCESS_TOKEN"] = ""
        env_updates["PIX_KEY"] = ask("Chave Pix (aleatória, e-mail, CPF/CNPJ ou telefone)", env_updates["PIX_KEY"], required=True)
        env_updates["PIX_NAME"] = "PIX"
        env_updates["PIX_CITY"] = "BRASIL"
        if price_stars > 0:
            env_updates["PAYMENT_METHODS"] = "stars,pix"
        else:
            env_updates["PAYMENT_METHODS"] = "pix"
    elif payment_choice in ("1", "2"):
        if price_stars > 0:
            env_updates["PAYMENT_METHODS"] = "stars,pix"
        else:
            env_updates["PAYMENT_METHODS"] = "pix"
    else:
        if price_stars <= 0:
            print("  ❌ Com 'Somente Telegram Stars' o preço em Stars precisa ser maior que 0.")
            return 1
        env_updates["PAYMENT_METHODS"] = "stars"
        env_updates["MERCADOPAGO_ACCESS_TOKEN"] = ""
        env_updates["PUSHINPAY_TOKEN"] = ""
        env_updates["PIX_PROVIDER"] = ""
        env_updates["PIX_MODE"] = "manual"

    # 5) Salvar e iniciar
    merged = dict(existing)
    merged.update(env_updates)
    write_env_file(ENV_PATH, merged)
    print(f"\n[5/5] Configuração salva em {ENV_PATH} (permissão 600).")

    os.environ.update(merged)
    try:
        sys.path.insert(0, str(BASE_DIR))
        from config import load_config

        load_config(ENV_PATH)
    except ValueError as exc:
        print(f"\n❌ Configuração inválida: {exc}")
        return 1

    print("\nResumo:")
    print(f"  Bot: @{bot_username}")
    print(f"  Canal: {channel_chat.get('title', 'canal')} ({channel_id})")
    print(f"  Plano: {plan_name} — {fmt_brl(price_brl_cents)}" + (f" ou {price_stars} ⭐" if price_stars else ""))
    print(
        "  Pagamento: "
        + ("Telegram Stars" if price_stars > 0 else "")
        + (" + " if price_stars > 0 and payment_choice in ("1", "2", "3") else "")
        + (
            "Pix automático (PushinPay)"
            if payment_choice == "1"
            else (
                "Pix automático (Mercado Pago)"
                if payment_choice == "2"
                else ("Pix manual" if payment_choice == "3" else "")
            )
        )
    )
    print(f"  Duração do acesso: {'vitalício' if subscription_days == 0 else str(subscription_days) + ' dias'}")

    if ask_yes_no("\nIniciar o bot agora em segundo plano?", True):
        if start_bot():
            print(
                "\nPronto! Envie /start para o bot no Telegram para ver a loja.\n"
                "Comandos úteis: /admin (painel), ./status.sh, ./stop.sh, ./start.sh\n"
                "Logs: bot.log"
            )
        else:
            print(
                "\nVerifique as mensagens acima. Dicas: confira se o bot é administrador do canal "
                "com as permissões necessárias e rode ./start.sh para tentar de novo."
            )
            return 1
    else:
        print("Quando quiser iniciar, rode: ./start.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
