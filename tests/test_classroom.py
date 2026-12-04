import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scenarios  # noqa: E402
import classroom  # noqa: E402
from recovery_desk import Desk  # noqa: E402
from classroom import (  # noqa: E402
    ClassroomConsole,
    run_classroom_demo,
)


def seed_recovery(d: Desk) -> None:
    """The real counter state the classroom layer builds on."""
    scenarios.seed_alice(d)
    scenarios.seed_bob_sync_copy(d)   # ord-bob-1 ends paused at 21:10
    scenarios.seed_carol_unsigned(d)  # real rev 30->7 + pending old draft 1


class ClassroomBoardPathTest(unittest.TestCase):
    """Choice one: same-parameter board first; slot-7 demo preserved."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "desk.db"
        self.desk = Desk(self.db).reset()
        seed_recovery(self.desk)

    def tearDown(self) -> None:
        self.desk.close()
        self.tmp.cleanup()

    def test_board_path_records_every_required_chain(self) -> None:
        res = run_classroom_demo(self.desk, "board")
        self.assertEqual(res["problems"], [])
        rec = res["records"]

        # Deterministic clock outcomes.
        self.assertEqual(rec["west_ok_first_lock"], "2026-12-04T08:38:00")
        self.assertEqual(rec["board_first_lock"], "2026-12-04T10:05:00")
        self.assertEqual(rec["demo_qualified_lock"], "2026-12-04T11:05:00")
        self.assertEqual(rec["listen_opened_at"], "2026-12-04T13:00:00")
        self.assertEqual(rec["listen_first_lock"], "2026-12-04T13:07:00")
        self.assertEqual(rec["bob_deny_code"], "ORDER_PAUSED_NEW_INTERVAL")
        self.assertEqual(rec["draft_deny_code"], "DRAFT_NOT_COMMITTED_REVISION")

        conn = self.desk.conn

        # The qualifying demo lock is the TARGET ROOM slot-7 lock, not the
        # board integration lock.
        acc = conn.execute(
            "SELECT * FROM cr_acceptance WHERE id='acc-demo-qualified'").fetchone()
        self.assertEqual(acc["status"], "accepted")
        self.assertEqual(acc["first_lock_at"], "2026-12-04T11:05:00")
        self.assertEqual(acc["receipt_id"], "rcp-demo-room-compliance")
        lock = conn.execute(
            "SELECT * FROM cr_lock_events WHERE id='lk-demo-room-first'").fetchone()
        self.assertEqual(lock["event"], "screen_locked")
        self.assertEqual(lock["room_id"], "room-demo-301")
        self.assertEqual(lock["at"], "2026-12-04T11:05:00")

        board_lock = conn.execute(
            "SELECT * FROM cr_lock_events WHERE id='lk-demo-board-first'").fetchone()
        self.assertEqual(board_lock["event"], "screen_locked")
        self.assertEqual(board_lock["room_id"], "room-board-link")
        self.assertEqual(board_lock["at"], "2026-12-04T10:05:00")
        board_acc = conn.execute(
            "SELECT status FROM cr_acceptance WHERE id='acc-demo-board-verified'").fetchone()
        self.assertEqual(board_acc["status"], "verified")

        # One unchanged credential fingerprint binds board verification and
        # the slot-7 target voucher.
        fps = {r["fingerprint"] for r in conn.execute(
            """SELECT DISTINCT fingerprint FROM cr_vouchers
               WHERE course_no='C-DEMO-1204' AND status='issued'""")}
        self.assertEqual(len(fps), 1)

        # Bob's paused order: denied for a new 12-04 slot, never loaded.
        bob_v = conn.execute(
            "SELECT * FROM cr_vouchers WHERE id='vch-bob-oldorder-denied'").fetchone()
        self.assertEqual(bob_v["status"], "denied")
        self.assertEqual(bob_v["deny_code"], "ORDER_PAUSED_NEW_INTERVAL")
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM cr_timer_loads WHERE voucher_id='vch-bob-oldorder-denied'").fetchone())
        self.assertEqual(
            ClassroomConsole(self.desk).order_paused_at("ord-bob-1"),
            "2026-11-26T21:10:00")

        # Listening was rescheduled per the original contract to slots 11-12
        # and has its own real opening + first lock.
        change = conn.execute(
            "SELECT * FROM cr_schedule_changes WHERE id='sch-listen-resched-1112'").fetchone()
        self.assertEqual(change["from_slots_json"], "[5,6]")
        self.assertEqual(change["to_slots_json"], "[11,12]")
        listen = ClassroomConsole(self.desk).first_lock_for_course("C-LISTEN-1204")
        self.assertEqual(listen["id"], "lk-listen-first")
        self.assertEqual(listen["at"], "2026-12-04T13:07:00")
        self.assertEqual(listen["room_id"], "room-board-link")
        listen_acc = conn.execute(
            "SELECT status,receipt_id FROM cr_acceptance WHERE id='acc-listen-accepted'").fetchone()
        self.assertEqual(listen_acc["status"], "accepted")
        self.assertEqual(listen_acc["receipt_id"], "rcp-listen-1112")

        # New uncontended room: real revision accepted ...
        west_ok = conn.execute(
            "SELECT status,first_lock_at,receipt_id FROM cr_acceptance "
            "WHERE id='acc-west-accepted'").fetchone()
        self.assertEqual(tuple(west_ok), ("accepted", "2026-12-04T08:38:00", "rcp-west-ok"))
        # ... draft source withheld with no console load ...
        draft_v = conn.execute(
            "SELECT status,deny_code FROM cr_vouchers WHERE id='vch-west-draft-denied'").fetchone()
        self.assertEqual(tuple(draft_v), ("denied", "DRAFT_NOT_COMMITTED_REVISION"))
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM cr_timer_loads WHERE voucher_id='vch-west-draft-denied'").fetchone())
        blocked = conn.execute(
            "SELECT status FROM cr_acceptance WHERE id='acc-west-draft-blocked'").fetchone()
        self.assertEqual(blocked["status"], "blocked_no_voucher")
        # ... and the incapable field timer leaves an owed record, no receipt.
        owed = conn.execute(
            "SELECT status,receipt_id,first_lock_at FROM cr_acceptance "
            "WHERE id='acc-west-owed'").fetchone()
        self.assertEqual(owed["status"], "pending_verification")
        self.assertIsNone(owed["receipt_id"])
        self.assertIsNone(owed["first_lock_at"])
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM cr_receipts WHERE voucher_id='vch-west-badtimer-1314'").fetchone())
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM cr_lock_events WHERE event='timer_capability_failed' "
            "AND session_id='ses-west-badtimer'").fetchone())
        load_bad = conn.execute(
            "SELECT capability_ok FROM cr_timer_loads WHERE voucher_id='vch-west-badtimer-1314'").fetchone()
        self.assertEqual(load_bad["capability_ok"], 0)

        # The extra fictional account and course are independently queryable.
        self.assertIsNotNone(self.desk.account("acct-lin-zhou"))
        self.assertEqual(self.desk.get_setting("acct-lin-zhou"), "8")
        detail = ClassroomConsole(self.desk).course_detail("C-WEST-1204")
        self.assertEqual(len(detail["sessions"]), 2)  # happy run + bad-timer recheck

    def test_ledger_persists_across_restart(self) -> None:
        run_classroom_demo(self.desk, "board")
        self.desk.close()
        with Desk(self.db) as reopened:
            console = ClassroomConsole(reopened)
            self.assertEqual(console.consistency_checks(), [])
            lock = console.first_lock_for_course("C-DEMO-1204")
            # Earliest demo-course lock is the board integration at 10:05;
            # the qualified target lock is separately addressable by id.
            self.assertEqual(lock["at"], "2026-12-04T10:05:00")
            qualified = reopened.conn.execute(
                "SELECT at FROM cr_lock_events WHERE id='lk-demo-room-first'").fetchone()
            self.assertEqual(qualified["at"], "2026-12-04T11:05:00")
            self.assertEqual(reopened.verify(), [])


class ClassroomRealPathTest(unittest.TestCase):
    """Choice two: real-machine verification from slot 7; demo moves to 9."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "desk.db"
        self.desk = Desk(self.db).reset()
        seed_recovery(self.desk)

    def tearDown(self) -> None:
        self.desk.close()
        self.tmp.cleanup()

    def test_real_path_opens_listening_at_56_and_demo_at_9(self) -> None:
        res = run_classroom_demo(self.desk, "real")
        self.assertEqual(res["problems"], [])
        rec = res["records"]
        self.assertEqual(rec["listen_opened_at"], "2026-12-04T10:00:00")
        self.assertEqual(rec["listen_first_lock"], "2026-12-04T10:07:00")
        self.assertEqual(rec["real_verify_lock"], "2026-12-04T11:05:00")
        self.assertEqual(rec["demo_formal_lock"], "2026-12-04T12:05:00")

        conn = self.desk.conn
        listen_sess = conn.execute(
            "SELECT room_id,slots_json,opened_at FROM cr_sessions WHERE id='ses-listen-0506'").fetchone()
        self.assertEqual(tuple(listen_sess),
                         ("room-board-link", "[5,6]", "2026-12-04T10:00:00"))
        verify_acc = conn.execute(
            "SELECT status,first_lock_at FROM cr_acceptance WHERE id='acc-demo-real-verified'").fetchone()
        self.assertEqual(tuple(verify_acc), ("verified", "2026-12-04T11:05:00"))
        formal_acc = conn.execute(
            "SELECT status,first_lock_at,receipt_id FROM cr_acceptance "
            "WHERE id='acc-demo-formal-qualified'").fetchone()
        self.assertEqual(tuple(formal_acc),
                         ("accepted", "2026-12-04T12:05:00", "rcp-demo-formal"))
        move = conn.execute(
            "SELECT from_slots_json,to_slots_json FROM cr_schedule_changes "
            "WHERE id='sch-demo-move-slot9'").fetchone()
        self.assertEqual(tuple(move), ("[7,8]", "[9,10]"))
        # No board integration session exists on the real path.
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM cr_sessions WHERE id='ses-demo-board-check'").fetchone())
        # The universal west-room mutations still leave the owed record.
        self.assertEqual(conn.execute(
            "SELECT status FROM cr_acceptance WHERE id='acc-west-owed'").fetchone()["status"],
            "pending_verification")


class ClassroomPolicyUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "desk.db"
        self.desk = Desk(self.db).reset()
        scenarios.seed_alice(self.desk)
        self.console = ClassroomConsole(self.desk)
        self.console.seed_catalog()
        self.alice_seq = self.console.revision_for_order("ord-alice-1")["seq"]
        self.cred = self.console.build_config_credential(
            "cfgcred-alice", self.alice_seq, at="2026-12-04T08:05:00")

    def tearDown(self) -> None:
        self.desk.close()
        self.tmp.cleanup()

    def test_venue_minimum_protection_blocks_too_long_timeout(self) -> None:
        # A room whose venue rule demands lock within 3 minutes cannot take
        # Alice's 5-minute revision.
        self.desk.conn.execute(
            """INSERT INTO cr_rooms(id,label,kind,timer_model_id,max_lock_minutes,
                                   params_json,created_at)
               VALUES ('room-tiny','三汽教室','target','tm-console-a1',3,'{}',
                       '2026-12-04T08:00:00')""")
        self.desk.conn.commit()
        v = self.console.issue_voucher(
            voucher_id="vch-tiny-denied", credential_id=self.cred["id"],
            revision_seq=self.alice_seq, room_id="room-tiny", slots=[1, 2],
            issued_at="2026-12-04T08:10:00")
        self.assertEqual(v["status"], "denied")
        self.assertEqual(v["deny_code"], "VENUE_PROTECTION_UNMET")

    def test_load_rejects_denied_voucher_and_changed_credential(self) -> None:
        v = self.console.issue_voucher(
            voucher_id="vch-ok-12", credential_id=self.cred["id"],
            revision_seq=self.alice_seq, room_id="room-demo-301", slots=[1, 2],
            issued_at="2026-12-04T08:10:00")
        self.assertEqual(v["status"], "issued")
        load = self.console.load_voucher("vch-ok-12", loaded_at="2026-12-04T08:29:00",
                                         verified_fingerprint=self.cred["fingerprint"])
        self.assertEqual(load["fingerprint_match"], 1)
        with self.assertRaises(classroom.ClassroomError) as ctx:
            self.console.load_voucher("vch-ok-12", loaded_at="2026-12-04T08:30:00",
                                       verified_fingerprint="deadbeef")
        self.assertIn("CREDENTIAL_CHANGED", str(ctx.exception))


class ClassroomCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "desk.db"
        self.desk = Desk(self.db).reset()
        seed_recovery(self.desk)
        run_classroom_demo(self.desk, "board")
        self.desk.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_classroom_cli_queries_and_verify(self) -> None:
        self.assertEqual(classroom.main(["--db", str(self.db), "verify"]), 0)
        self.assertEqual(
            classroom.main(["--db", str(self.db), "courses", "C-LISTEN-1204"]), 0)
        self.assertEqual(
            classroom.main(["--db", str(self.db), "owed"]), 0)
        # The desk launcher delegates `./desk classroom ...` too.
        import recovery_desk
        self.assertEqual(
            recovery_desk.main(["classroom", "--db", str(self.db), "vouchers",
                                "--course", "C-WEST-1204"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
