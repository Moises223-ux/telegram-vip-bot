import os
import tempfile
import unittest

from db import Database


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "test.db"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_order(self, user_id: int = 10, method: str = "pix", amount: int = 2990, days: int = 30) -> dict:
        return self.db.create_order(
            user_id=user_id,
            username="ana",
            full_name="Ana",
            method=method,
            amount=amount,
            currency="BRL" if method == "pix" else "XTR",
            days=days,
        )

    def test_order_lifecycle_is_atomic(self) -> None:
        order = self.make_order()
        self.assertEqual(order["status"], "pending")
        self.assertTrue(self.db.mark_order_paid(order["id"], paid_by=1))
        self.assertFalse(self.db.mark_order_paid(order["id"], paid_by=1))
        self.assertEqual(self.db.get_order(order["id"])["status"], "paid")
        self.assertFalse(self.db.cancel_order(order["id"]))
        self.assertTrue(self.db.mark_refunded(order["id"]))
        self.assertEqual(self.db.get_order(order["id"])["status"], "refunded")
        self.assertFalse(self.db.mark_refunded(order["id"]))

    def test_cancel_only_pending(self) -> None:
        order = self.make_order()
        self.assertTrue(self.db.cancel_order(order["id"]))
        self.assertFalse(self.db.mark_order_paid(order["id"]))
        self.assertFalse(self.db.cancel_order(order["id"]))

    def test_grant_and_extend(self) -> None:
        now = 1_700_000_000
        expiry = self.db.grant_entitlement(1, "A", 30, now=now)
        self.assertEqual(expiry, now + 30 * 86400)
        extended = self.db.grant_entitlement(1, "B", 10, now=now + 100)
        self.assertEqual(extended, now + 40 * 86400)
        row = self.db.get_entitlement(1)
        self.assertEqual(row["active"], 1)
        self.assertEqual(row["order_id"], "B")

    def test_lifetime_stays_lifetime(self) -> None:
        self.db.grant_entitlement(2, "A", 30, now=1000)
        self.assertIsNone(self.db.grant_entitlement(2, "B", 0, now=2000))
        self.assertIsNone(self.db.grant_entitlement(2, "C", 30, now=3000))
        self.assertIsNone(self.db.get_entitlement(2)["expires_at"])

    def test_revoke_then_buy_starts_from_now(self) -> None:
        now = 1_700_000_000
        self.db.grant_entitlement(3, "A", 30, now=now)
        self.assertTrue(self.db.revoke_entitlement(3))
        self.assertFalse(self.db.revoke_entitlement(3))
        expiry = self.db.grant_entitlement(3, "B", 5, now=now + 1000)
        self.assertEqual(expiry, now + 1000 + 5 * 86400)

    def test_list_expired(self) -> None:
        now = 1_700_000_000
        self.db.grant_entitlement(4, "A", 1, now=now)
        self.assertEqual(self.db.list_expired(now + 10), [])
        expired = self.db.list_expired(now + 86400)
        self.assertEqual([r["user_id"] for r in expired], [4])

    def test_pending_queries_and_stats(self) -> None:
        p1 = self.make_order(user_id=5, method="pix")
        self.make_order(user_id=5, method="stars", amount=100)
        self.assertTrue(self.db.has_recent_pending(5, "pix", 60))
        self.assertTrue(self.db.has_recent_pending(5, "stars", 60))
        self.assertEqual([o["id"] for o in self.db.pending_pix_for_user(5)], [p1["id"]])
        self.db.mark_order_paid(p1["id"], paid_by=1)
        stats = self.db.stats()
        self.assertEqual(stats["paid_orders"], 1)
        self.assertEqual(stats["brl_cents_total"], 2990)
        self.assertEqual(stats["pending_pix"], 0)


if __name__ == "__main__":
    unittest.main()
