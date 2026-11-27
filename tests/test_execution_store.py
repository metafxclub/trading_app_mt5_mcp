import concurrent.futures
from pathlib import Path
import tempfile
import unittest

from execution_store import ExecutionStore, IntentConflict


class ExecutionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "execution.sqlite3"
        self.store = ExecutionStore(self.path)

    def test_crash_after_reservation_survives_restart_and_blocks_new_intent(self):
        first, fresh = self.store.reserve("intent-1", "account-a", "digest", {"tool": "market"})
        self.assertTrue(fresh)
        restarted = ExecutionStore(self.path)
        replay, fresh = restarted.reserve("intent-1", "account-a", "digest", {})
        self.assertFalse(fresh)
        self.assertEqual(replay["receipt"]["execution_state"], "submitting")
        with self.assertRaises(IntentConflict):
            restarted.reserve("intent-2", "account-a", "different", {})
        self.assertTrue(restarted.reserve("intent-2", "account-b", "different", {})[1])

    def test_same_request_id_cannot_change_account_or_payload(self):
        self.store.reserve("intent-1", "account-a", "digest", {})
        for account, digest in (("account-b", "digest"), ("account-a", "changed")):
            with self.assertRaises(IntentConflict):
                self.store.reserve("intent-1", account, digest, {})

    def test_concurrent_reservations_have_only_one_dispatch_owner(self):
        def reserve(_):
            return ExecutionStore(self.path).reserve("intent-1", "account-a", "digest", {})[1]
        # Initialize schema before the workers; normal process bootstrap does this too.
        self.store.get("missing")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(reserve, range(16))), 1)

    def test_unknown_is_durable_and_verified_evidence_cannot_be_overwritten(self):
        record, _ = self.store.reserve("intent-1", "account-a", "digest", {})
        unknown = {**record["receipt"], "execution_state": "unknown"}
        self.store.save("intent-1", unknown)
        self.assertEqual(len(self.store.pending("account-a")), 1)
        verified = {**unknown, "execution_state": "completed", "verified": True, "ticket": "500000000001"}
        self.store.save("intent-1", verified)
        self.store.save("intent-1", unknown)
        self.assertEqual(self.store.pending("account-a"), [])
        self.assertTrue(self.store.get("intent-1")["receipt"]["verified"])
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 3)

    def test_unverified_ack_and_partial_do_not_unlock_account(self):
        record, _ = self.store.reserve("intent-1", "account-a", "digest", {})
        for state in ("filled", "placed", "partial", "unknown"):
            self.store.save("intent-1", {**record["receipt"], "execution_state": state})
            self.assertEqual(len(self.store.pending("account-a")), 1)
        self.store.save("intent-1", {**record["receipt"], "execution_state": "rejected", "verified": True})
        self.assertEqual(self.store.pending("account-a"), [])


if __name__ == "__main__":
    unittest.main()
