#!/usr/bin/env python3
"""Salva/restaura o banco SQLite criptografado usado pelo bot no GitHub Actions.

O banco é copiado de forma consistente com a API de backup do SQLite, cifrado
com OpenSSL (AES-256-CBC + PBKDF2) e autenticado com HMAC-SHA256. A chave é
derivada do BOT_TOKEN, que só existe no secret do repositório e no runner.

Uso:
    github_state.py snapshot data/bot.db /tmp/state.enc
    github_state.py restore /tmp/state.enc data/bot.db
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

PBKDF2_ITERATIONS = 200_000


def load_token() -> str:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:
        return token
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("BOT_TOKEN não encontrado (secret/.env ausente).")


def derive_keys(token: str) -> tuple[str, bytes]:
    enc_key = hashlib.sha256(f"vip-bot-state-enc-v1:{token}".encode("utf-8")).hexdigest()
    mac_key = hashlib.sha256(f"vip-bot-state-mac-v1:{token}".encode("utf-8")).digest()
    return enc_key, mac_key


def run_openssl(args: list[str], passphrase: str) -> None:
    env = {**os.environ, "VIP_BOT_STATE_PASSPHRASE": passphrase}
    try:
        proc = subprocess.run(
            ["openssl", *args, "-pass", "env:VIP_BOT_STATE_PASSPHRASE"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("openssl não encontrado no sistema") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError("openssl falhou: " + (detail[-1] if detail else f"código {proc.returncode}"))


def logical_hash(db_path: Path) -> str:
    """Hash apenas do estado relevante (ignora last_seen/offset que mudam sempre)."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        queries = [
            ("users", "SELECT user_id, username, first_name, created_at FROM users ORDER BY user_id"),
            ("orders", "SELECT * FROM orders ORDER BY id"),
            ("entitlements", "SELECT * FROM entitlements ORDER BY user_id"),
        ]
        digest = hashlib.sha256()
        for name, sql in queries:
            if name not in tables:
                digest.update(f"{name}:absent\n".encode("utf-8"))
                continue
            rows = [tuple(row) for row in conn.execute(sql).fetchall()]
            digest.update(f"{name}:{rows!r}\n".encode("utf-8"))
        return digest.hexdigest()
    finally:
        conn.close()


def check_database(db_path: Path, require_tables: bool = True) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"banco SQLite inválido: {result[0] if result else 'sem resposta'}")
        if require_tables:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            missing = {"users", "orders", "entitlements"} - tables
            if missing:
                raise RuntimeError("estado restaurado não contém tabelas esperadas: " + ", ".join(sorted(missing)))
    finally:
        conn.close()


def snapshot(src: str, out: str) -> str:
    src_path = Path(src)
    out_path = Path(out)
    if not src_path.exists():
        raise RuntimeError(f"banco não encontrado: {src_path}")

    enc_key, mac_key = derive_keys(load_token())
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vip-bot-snapshot-") as tmp:
        tmp_dir = Path(tmp)
        backup_path = tmp_dir / "bot.db"
        enc_path = tmp_dir / "bot.db.enc"

        # Backup consistente mesmo com o bot gravando em modo WAL.
        src_conn = sqlite3.connect(str(src_path), timeout=30)
        dst_conn = sqlite3.connect(str(backup_path))
        try:
            src_conn.backup(dst_conn)
            try:
                dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst_conn.execute("PRAGMA journal_mode = DELETE")
            except sqlite3.DatabaseError:
                pass
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()

        check_database(backup_path, require_tables=True)
        state_hash = logical_hash(backup_path)

        run_openssl(
            [
                "enc",
                "-aes-256-cbc",
                "-pbkdf2",
                "-iter",
                str(PBKDF2_ITERATIONS),
                "-md",
                "sha256",
                "-salt",
                "-in",
                str(backup_path),
                "-out",
                str(enc_path),
            ],
            enc_key,
        )
        ciphertext = enc_path.read_bytes()
        tag = hmac.new(mac_key, ciphertext, hashlib.sha256).digest()

        atomic = out_path.with_name(out_path.name + ".tmp")
        atomic.write_bytes(tag + ciphertext)
        os.replace(atomic, out_path)
        return state_hash


def restore(src: str, dst: str) -> None:
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.exists():
        raise RuntimeError(f"arquivo de estado não encontrado: {src_path}")

    enc_key, mac_key = derive_keys(load_token())
    raw = src_path.read_bytes()
    if len(raw) <= 32:
        raise RuntimeError("arquivo de estado criptografado inválido (muito curto)")
    tag, ciphertext = raw[:32], raw[32:]
    expected = hmac.new(mac_key, ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise RuntimeError(
            "não foi possível validar o estado criptografado (chave/BOT_TOKEN diferente ou arquivo corrompido)"
        )

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vip-bot-restore-") as tmp:
        tmp_dir = Path(tmp)
        enc_path = tmp_dir / "bot.db.enc"
        db_path = tmp_dir / "bot.db"
        enc_path.write_bytes(ciphertext)
        run_openssl(
            [
                "enc",
                "-d",
                "-aes-256-cbc",
                "-pbkdf2",
                "-iter",
                str(PBKDF2_ITERATIONS),
                "-md",
                "sha256",
                "-in",
                str(enc_path),
                "-out",
                str(db_path),
            ],
            enc_key,
        )
        check_database(db_path, require_tables=True)
        for suffix in ("-wal", "-shm"):
            stale = Path(str(dst_path) + suffix)
            if stale.exists():
                stale.unlink()
        _copy_atomic(db_path, dst_path)


def _copy_atomic(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(src.read_bytes())
    os.replace(tmp, dst)


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "snapshot":
        state_hash = snapshot(argv[2], argv[3])
        print(state_hash)
        return 0
    if len(argv) == 4 and argv[1] == "restore":
        restore(argv[2], argv[3])
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except RuntimeError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        raise SystemExit(1)
