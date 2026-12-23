"""Persistência em SQLite: usuários, pedidos e liberações de acesso."""
from __future__ import annotations

import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any


class Database:
    def __init__(self, path: str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    created_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    full_name TEXT,
                    method TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    days INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at INTEGER NOT NULL,
                    paid_at INTEGER,
                    charge_id TEXT UNIQUE,
                    paid_by INTEGER,
                    proof_at INTEGER,
                    provider TEXT NOT NULL DEFAULT 'manual',
                    provider_payment_id TEXT,
                    expires_at INTEGER,
                    age_confirmed INTEGER NOT NULL DEFAULT 0,
                    provider_checked_at INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
                CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

                CREATE TABLE IF NOT EXISTS entitlements (
                    user_id INTEGER PRIMARY KEY,
                    expires_at INTEGER,
                    active INTEGER NOT NULL DEFAULT 0,
                    order_id TEXT,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Migração simples para bancos criados antes das colunas do Pix automático.
            columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
            migrations = {
                "provider": "TEXT NOT NULL DEFAULT 'manual'",
                "provider_payment_id": "TEXT",
                "expires_at": "INTEGER",
                "age_confirmed": "INTEGER NOT NULL DEFAULT 0",
                "provider_checked_at": "INTEGER",
            }
            for column, ddl in migrations.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {ddl}")
            conn.commit()

    # ---------- usuários ----------

    def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        now = int(time.time())
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    last_seen_at = excluded.last_seen_at
                """,
                (user_id, username, first_name, now, now),
            )
            conn.commit()

    # ---------- pedidos ----------

    def create_order(
        self,
        *,
        user_id: int,
        username: str | None,
        full_name: str | None,
        method: str,
        amount: int,
        currency: str,
        days: int,
        provider: str = "manual",
        expires_at: int | None = None,
        age_confirmed: bool = False,
    ) -> dict[str, Any]:
        prefix = "STARS" if method == "stars" else "PIX"
        with closing(self._connect()) as conn:
            for _ in range(10):
                order_id = f"{prefix}-{secrets.token_hex(4).upper()}"
                try:
                    conn.execute(
                        """
                        INSERT INTO orders (id, user_id, username, full_name, method, amount,
                                            currency, days, status, created_at, provider, expires_at,
                                            age_confirmed)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                        """,
                        (
                            order_id,
                            user_id,
                            username,
                            full_name,
                            method,
                            amount,
                            currency,
                            days,
                            int(time.time()),
                            provider,
                            expires_at,
                            1 if age_confirmed else 0,
                        ),
                    )
                    conn.commit()
                    return self.get_order(order_id)  # type: ignore[return-value]
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("Não foi possível gerar um pedido único")

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def list_pending_pix(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE method = 'pix' AND status = 'pending' ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def pending_pix_for_user(self, user_id: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE method = 'pix' AND status = 'pending' AND user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_recent_pending(self, user_id: int, method: str, seconds: int) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE user_id = ? AND method = ? AND status = 'pending' AND created_at > ?
                LIMIT 1
                """,
                (user_id, method, int(time.time()) - seconds),
            ).fetchone()
            return row is not None

    def update_order_provider(
        self,
        order_id: str,
        *,
        provider_payment_id: str | None = None,
        expires_at: int | None = None,
        provider_checked_at: int | None = None,
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE orders
                SET provider_payment_id = COALESCE(?, provider_payment_id),
                    expires_at = COALESCE(?, expires_at),
                    provider_checked_at = COALESCE(?, provider_checked_at)
                WHERE id = ?
                """,
                (provider_payment_id, expires_at, provider_checked_at, order_id),
            )
            conn.commit()

    def list_pending_auto_pix(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE method = 'pix' AND provider IN ('mercadopago', 'pushinpay')
                  AND status = 'pending'
                ORDER BY created_at
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def try_claim_provider_check(
        self, order_id: str, *, now: int | None = None, min_interval: int = 60
    ) -> bool:
        """Reserva uma consulta de status do gateway, respeitando o intervalo mínimo."""
        now = int(time.time()) if now is None else int(now)
        cutoff = now - int(min_interval)
        with closing(self._connect()) as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET provider_checked_at = ?
                WHERE id = ? AND status = 'pending'
                  AND (provider_checked_at IS NULL OR provider_checked_at <= ?)
                """,
                (now, order_id, cutoff),
            )
            conn.commit()
            return cur.rowcount == 1

    def expire_order(self, order_id: str) -> bool:
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE orders SET status = 'expired' WHERE id = ? AND status = 'pending'",
                (order_id,),
            )
            conn.commit()
            return cur.rowcount == 1

    def mark_order_paid(
        self, order_id: str, *, charge_id: str | None = None, paid_by: int | None = None
    ) -> bool:
        """Marca o pedido como pago uma única vez (atômico)."""
        now = int(time.time())
        with closing(self._connect()) as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'paid', paid_at = ?, charge_id = ?, paid_by = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now, charge_id, paid_by, order_id),
            )
            conn.commit()
            return cur.rowcount == 1

    def mark_proof_sent(self, order_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE orders SET proof_at = ? WHERE id = ? AND proof_at IS NULL",
                (int(time.time()), order_id),
            )
            conn.commit()

    def cancel_order(self, order_id: str) -> bool:
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE orders SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                (order_id,),
            )
            conn.commit()
            return cur.rowcount == 1

    def mark_refunded(self, order_id: str) -> bool:
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE orders SET status = 'refunded' WHERE id = ? AND status = 'paid'",
                (order_id,),
            )
            conn.commit()
            return cur.rowcount == 1

    def user_paid_orders(self, user_id: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE user_id = ? AND status = 'paid' ORDER BY paid_at DESC LIMIT 10",
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- acesso / entitlement ----------

    def grant_entitlement(self, user_id: int, order_id: str, days: int, now: int | None = None) -> int | None:
        """Libera o acesso. days=0 significa vitalício. Retorna o novo vencimento (None = vitalício)."""
        now = now or int(time.time())
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT expires_at, active FROM entitlements WHERE user_id = ?", (user_id,)
            ).fetchone()
            new_expiry: int | None
            if days == 0:
                new_expiry = None
            else:
                base = now
                if row is not None:
                    if row["expires_at"] is None:
                        # Já possui acesso vitalício: permanece vitalício.
                        new_expiry = None
                        conn.execute(
                            """
                            INSERT INTO entitlements (user_id, expires_at, active, order_id, updated_at)
                            VALUES (?, NULL, 1, ?, ?)
                            ON CONFLICT(user_id) DO UPDATE SET
                                expires_at = NULL, active = 1, order_id = excluded.order_id,
                                updated_at = excluded.updated_at
                            """,
                            (user_id, order_id, now),
                        )
                        conn.commit()
                        return None
                    if row["active"] and row["expires_at"] > now:
                        base = row["expires_at"]
                new_expiry = base + days * 86400
            conn.execute(
                """
                INSERT INTO entitlements (user_id, expires_at, active, order_id, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    expires_at = excluded.expires_at,
                    active = 1,
                    order_id = excluded.order_id,
                    updated_at = excluded.updated_at
                """,
                (user_id, new_expiry, order_id, now),
            )
            conn.commit()
            return new_expiry

    def get_entitlement(self, user_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM entitlements WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def revoke_entitlement(self, user_id: int) -> bool:
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE entitlements SET active = 0, updated_at = ? WHERE user_id = ? AND active = 1",
                (int(time.time()), user_id),
            )
            conn.commit()
            return cur.rowcount == 1

    def list_expired(self, now: int | None = None) -> list[dict[str, Any]]:
        now = now or int(time.time())
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM entitlements
                WHERE active = 1 AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- metadados internos ----------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            conn.commit()

    def stats(self) -> dict[str, int]:
        now = int(time.time())
        with closing(self._connect()) as conn:
            paid = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'paid'").fetchone()[0]
            stars = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status = 'paid' AND currency = 'XTR'"
            ).fetchone()[0]
            brl_cents = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status = 'paid' AND currency = 'BRL'"
            ).fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = 'pending' AND method = 'pix'"
            ).fetchone()[0]
            active = conn.execute(
                "SELECT COUNT(*) FROM entitlements WHERE active = 1 AND (expires_at IS NULL OR expires_at > ?)",
                (now,),
            ).fetchone()[0]
            return {
                "paid_orders": int(paid),
                "stars_total": int(stars),
                "brl_cents_total": int(brl_cents),
                "pending_pix": int(pending),
                "active_users": int(active),
            }
