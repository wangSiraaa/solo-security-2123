#!/usr/bin/env python3
"""Classroom scheduled-lock acceptance console (教室定时锁定验收控制台).

Layering on top of the local recovery counter (``recovery_desk.Desk``):

* 配置岗 derives a 配置凭单 (voucher) only from a **committed** setting
  revision, its attributed takeover order and the order's frozen evidence
  state.  The voucher names the swapped device and the exact effective slot
  interval.  A pending old-device draft (even with the same numeric value)
  can never source a voucher, and a new slot after an order was paused cannot
  be opened on the old order.
* The console loads an issued voucher into the **simulated timer** installed
  in the room.  The timer is run minute by minute; only an actually observed
  ``screen_locked`` event inside the booked two-slot window produces a
  compliance receipt and an acceptance verdict.  Changing the number on the
  account is not evidence that the classroom locked.
* A field timer model that cannot fulfil the configured timeout leaves a
  ``pending_verification`` (欠验) record and no receipt.

Standard library only.  All records live in the same SQLite counter database
as the recovery desk, so they survive restart and can be queried per course
number / account.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from recovery_desk import ROOT, Desk, DeskError, jdumps, jloads

DEFAULT_DB = Path(os.environ.get("DESK_DB", ROOT / "data" / "desk.db"))

# The tabletop schedule day.  A "格" (slot) is a 30-minute cell; every
# integration/verification run is allocated exactly two consecutive cells.
SCENARIO_DAY = "2026-12-04"
SLOT_BASE = datetime(2026, 12, 4, 8, 0, 0)
SLOT_MINUTES = 30
SLOT_COUNT = 14

BOARD_PATH = "board"      # 联调板提前验证：保第 7 格演示，听力按原合同改期
REAL_PATH = "real"         # 目标室实机验证：听力第 5/6 格真开课，演示改第 9 格

STATUS_ACCEPTED = "accepted"
STATUS_VERIFIED = "verified"
STATUS_BLOCKED = "blocked_no_voucher"
STATUS_OWED = "pending_verification"


class ClassroomError(Exception):
    """A classroom acceptance rule violation."""


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")


def shift_minutes(value: str, minutes: int) -> str:
    return iso(parse_ts(value) + timedelta(minutes=minutes))


def slot_window(slot_no: int) -> tuple[str, str]:
    start = SLOT_BASE + timedelta(minutes=SLOT_MINUTES * (slot_no - 1))
    return iso(start), iso(start + timedelta(minutes=SLOT_MINUTES))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical(value: Any) -> str:
    return jdumps(value)


# Drop order is child-first so FK enforcement never blocks a reset that still
# contains rows from a previous run (e.g. rebuilding a branch database).
CR_TABLES = [
    "cr_receipts",        # -> cr_vouchers, cr_sessions
    "cr_lock_events",     # -> cr_sessions
    "cr_timer_loads",     # -> cr_vouchers, cr_rooms, cr_timer_models
    "cr_acceptance",
    "cr_sessions",        # -> cr_vouchers, cr_rooms
    "cr_vouchers",        # -> cr_config_credentials, cr_rooms, cr_timer_models
    "cr_contracts",      # -> cr_rooms
    "cr_courses",         # -> cr_rooms
    "cr_schedule_changes",
    "cr_run_meta",
    "cr_config_credentials",
    "cr_rooms",           # -> cr_timer_models
    "cr_timer_models",
    "cr_slot_grid",
]

CLASSROOM_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS cr_timer_models (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    scheduled_trigger INTEGER NOT NULL,      -- 型号是否具备到点定时触发能力
    supported_minutes_json TEXT NOT NULL,    -- 可履约的锁屏分钟档
    note TEXT
);

CREATE TABLE IF NOT EXISTS cr_slot_grid (
    slot_no INTEGER PRIMARY KEY,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_rooms (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,                      -- target / board / new
    timer_model_id TEXT NOT NULL REFERENCES cr_timer_models(id),
    max_lock_minutes INTEGER NOT NULL,       -- 场地最低保护：锁屏超时上限（分钟）
    same_params_as TEXT,                     -- 联调板与目标室参数相同
    params_json TEXT NOT NULL,
    real_machine_available_from TEXT,        -- 目标室实机归还时刻（第 7 格）
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_contracts (
    id TEXT PRIMARY KEY,
    course_no TEXT NOT NULL,
    room_id TEXT NOT NULL,
    booked_slots_json TEXT NOT NULL,
    clause TEXT NOT NULL,
    reschedule_policy TEXT,
    alt_slots_json TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS cr_courses (
    course_no TEXT PRIMARY KEY,             -- 课号
    title TEXT NOT NULL,
    account_id TEXT,                        -- 配置血缘所归属的虚构账号
    primary_room_id TEXT NOT NULL REFERENCES cr_rooms(id),
    scheduled_slots_json TEXT NOT NULL,     -- 当前生效排课（格号）
    status TEXT NOT NULL,                   -- scheduled / rescheduled / done
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_schedule_changes (
    id TEXT PRIMARY KEY,
    course_no TEXT NOT NULL,
    kind TEXT NOT NULL,                     -- path_decision / reschedule
    from_slots_json TEXT,
    to_slots_json TEXT,
    room_id TEXT,
    reason TEXT NOT NULL,
    contract_id TEXT,
    at TEXT NOT NULL
);

-- 许可配置凭据：真实修订 + 归属接管单 + 开单时冻结的两份证据的不可变指纹主体。
CREATE TABLE IF NOT EXISTS cr_config_credentials (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    revision_seq INTEGER NOT NULL,
    order_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    lock_minutes INTEGER NOT NULL,
    evidence_json TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

-- 配置凭单：配置岗签发，指明设备与生效区间；被拒来源也留痕（status=denied）。
CREATE TABLE IF NOT EXISTS cr_vouchers (
    id TEXT PRIMARY KEY,
    credential_id TEXT REFERENCES cr_config_credentials(id),
    course_no TEXT,
    room_id TEXT NOT NULL REFERENCES cr_rooms(id),
    timer_model_id TEXT NOT NULL REFERENCES cr_timer_models(id),
    device_id TEXT NOT NULL,
    lock_minutes INTEGER NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT NOT NULL,
    slots_json TEXT NOT NULL,
    status TEXT NOT NULL,                   -- issued / denied
    deny_code TEXT,
    deny_reason TEXT,
    source_kind TEXT NOT NULL DEFAULT 'revision', -- revision / draft
    source_ref TEXT,
    evidence_state_json TEXT,
    fingerprint TEXT,
    issued_by TEXT NOT NULL DEFAULT 'config-post',
    issued_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_timer_loads (
    id TEXT PRIMARY KEY,
    voucher_id TEXT NOT NULL REFERENCES cr_vouchers(id),
    room_id TEXT NOT NULL REFERENCES cr_rooms(id),
    timer_model_id TEXT NOT NULL REFERENCES cr_timer_models(id),
    fingerprint TEXT,
    enable_from_first_slot INTEGER NOT NULL DEFAULT 0,
    fingerprint_match INTEGER,
    capability_ok INTEGER NOT NULL,
    loaded_at TEXT NOT NULL,
    detail_json TEXT
);

-- 实际开场（每次计时演练一个 session；integration/class/verification_real/formal/recheck）。
CREATE TABLE IF NOT EXISTS cr_sessions (
    id TEXT PRIMARY KEY,
    course_no TEXT NOT NULL,
    room_id TEXT NOT NULL REFERENCES cr_rooms(id),
    voucher_id TEXT REFERENCES cr_vouchers(id),
    session_kind TEXT NOT NULL,
    slots_json TEXT NOT NULL,
    slot_start TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    status TEXT NOT NULL,                   -- opened / finished
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_lock_events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES cr_sessions(id),
    course_no TEXT NOT NULL,
    room_id TEXT NOT NULL,
    voucher_id TEXT,
    seq INTEGER NOT NULL,
    event TEXT NOT NULL,                    -- timer_armed / screen_locked / timer_capability_failed
    at TEXT NOT NULL,
    lock_minutes INTEGER,
    detail_json TEXT
);

CREATE TABLE IF NOT EXISTS cr_receipts (
    id TEXT PRIMARY KEY,                    -- 合规回执
    course_no TEXT NOT NULL,
    room_id TEXT NOT NULL,
    voucher_id TEXT NOT NULL REFERENCES cr_vouchers(id),
    session_id TEXT NOT NULL REFERENCES cr_sessions(id),
    first_lock_event_id TEXT NOT NULL,
    locked_at TEXT NOT NULL,
    receipt_kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    issued_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_acceptance (
    id TEXT PRIMARY KEY,
    course_no TEXT NOT NULL,
    room_id TEXT NOT NULL,
    voucher_id TEXT,
    session_id TEXT,
    status TEXT NOT NULL,                   -- accepted/verified/blocked_no_voucher/pending_verification
    verdict TEXT,
    first_lock_at TEXT,
    receipt_id TEXT,
    owed_reason TEXT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cr_run_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class ClassroomConsole:
    """Holds the classroom tables on top of a recovery ``Desk`` connection."""

    def __init__(self, desk: Desk):
        self.desk = desk
        self.conn = desk.conn
        self.init_schema()

    def init_schema(self) -> "ClassroomConsole":
        self.conn.executescript(CLASSROOM_SCHEMA)
        self.conn.commit()
        return self

    def reset_classroom(self) -> "ClassroomConsole":
        """Drop only classroom tables; recovery counter rows are untouched."""
        for table in CR_TABLES:
            self.conn.execute(f"DROP TABLE IF EXISTS {table}")
        self.conn.commit()
        return self.init_schema()

    # ---------- catalog ----------

    def seed_catalog(self) -> None:
        models = [
            ("tm-console-a1", "控制台实装模拟计时器 守时 A1", 1,
             list(range(1, 31)),
             "标准定时锁屏型号：支持 1..30 分钟档，到点由模拟计时器真实触发锁屏"),
            ("tm-legacy-l30", "旧型 L30 固定30分钟计时器", 0,
             [30],
             "现场旧型号：只有固定 30 分钟档且无定时触发接口，无法履约 5/7/8 分钟配置"),
        ]
        for mid, label, trigger, minutes, note in models:
            self.conn.execute(
                """INSERT OR REPLACE INTO cr_timer_models
                   (id,label,scheduled_trigger,supported_minutes_json,note)
                   VALUES (?,?,?,?,?)""",
                (mid, label, trigger, jdumps(minutes), note),
            )

        for n in range(1, SLOT_COUNT + 1):
            start, end = slot_window(n)
            self.conn.execute(
                "INSERT OR REPLACE INTO cr_slot_grid(slot_no,starts_at,ends_at) VALUES (?,?,?)",
                (n, start, end),
            )

        common_params = jdumps({
            "timer_model_id": "tm-console-a1",
            "scheduled_trigger": True,
            "supported_lock_minutes": list(range(1, 31)),
            "venue_max_lock_minutes": 10,
            "slot_minutes": SLOT_MINUTES,
            "slot_base": f"{SCENARIO_DAY}T08:00:00",
        })
        rooms = [
            ("room-demo-301", "明德楼 301 目标演示教室", "target",
             "tm-console-a1", 10, None, common_params,
             "2026-12-04T11:00:00"),
            ("room-board-link", "联调板（与目标室参数相同）", "board",
             "tm-console-a1", 10, "room-demo-301", common_params, None),
            ("room-west-202", "西配楼 202 新教室（无人争板）", "new",
             "tm-console-a1", 10, None, common_params, None),
        ]
        for rid, label, kind, model, maxlock, same_as, params, avail in rooms:
            self.conn.execute(
                """INSERT OR REPLACE INTO cr_rooms
                   (id,label,kind,timer_model_id,max_lock_minutes,same_params_as,
                    params_json,real_machine_available_from,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (rid, label, kind, model, maxlock, same_as, params, avail,
                 "2026-12-04T08:00:00"),
            )

        contracts = [
            ("contract-listen-0506", "C-LISTEN-1204", "room-board-link",
             [5, 6],
             "原合同第 7 条：联调征用本板第 5、6 格（唯一连续空档）时，"
             "听力课按原合同改期至当日下午第 11、12 格；课时、教具与已购权益不变，不得取消。",
             "move_to_next_free_pair_same_board", [11, 12],
             "听力课已买下第 5、6 格；两种联调都需要连续两格"),
        ]
        for cid, course, room, slots, clause, policy, alt, note in contracts:
            self.conn.execute(
                """INSERT OR REPLACE INTO cr_contracts
                   (id,course_no,room_id,booked_slots_json,clause,reschedule_policy,
                    alt_slots_json,note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (cid, course, room, jdumps(slots), clause, policy,
                 jdumps(alt), note),
            )

        courses = [
            ("C-DEMO-1204", "换设备后定时锁定合格演示课", "acct-alice",
             "room-demo-301", [7, 8], "scheduled",
             "演示课第 7 格开始；目标室实机到第 7 格才归还；合格后才允许正式演示"),
            ("C-LISTEN-1204", "大学英语听力课（已购联调板第 5、6 格）",
             "acct-carol", "room-board-link", [5, 6], "scheduled",
             "联调板第 5、6 格是唯一连续空档；合同 contract-listen-0506 约定改期规则"),
            ("C-WEST-1204", "西 202 新教室定时锁定验收课", "acct-lin-zhou",
             "room-west-202", [2, 3], "scheduled",
             "新增无人争板教室；另建虚构账号 acct-lin-zhou 与本课号，配置/锁屏可分别查询"),
        ]
        for cno, title, acct, room, slots, status, note in courses:
            self.conn.execute(
                """INSERT OR REPLACE INTO cr_courses
                   (course_no,title,account_id,primary_room_id,scheduled_slots_json,
                    status,note,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (cno, title, acct, room, jdumps(slots), status, note,
                 "2026-12-04T08:00:00"),
            )
        self.conn.commit()

    def set_course_slots(self, course_no: str, slots: list[int], status: str) -> None:
        self.conn.execute(
            "UPDATE cr_courses SET scheduled_slots_json=?, status=? WHERE course_no=?",
            (jdumps(slots), status, course_no),
        )
        self.conn.commit()

    def add_schedule_change(
        self,
        change_id: str,
        course_no: str,
        kind: str,
        reason: str,
        at: str,
        *,
        from_slots: list[int] | None = None,
        to_slots: list[int] | None = None,
        room_id: str | None = None,
        contract_id: str | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO cr_schedule_changes
               (id,course_no,kind,from_slots_json,to_slots_json,room_id,reason,
                contract_id,at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (change_id, course_no, kind,
             jdumps(from_slots) if from_slots is not None else None,
             jdumps(to_slots) if to_slots is not None else None,
             room_id, reason, contract_id, at),
        )
        self.conn.commit()
        self.desk.audit("scheduler", "course.schedule_change", "ok",
                        account_id=self._course_account(course_no),
                        detail={"change_id": change_id, "course_no": course_no,
                                "kind": kind, "from": from_slots, "to": to_slots},
                        at=at)

    def set_room_timer(self, room_id: str, model_id: str, *, at: str, reason: str) -> None:
        old = self.conn.execute(
            "SELECT timer_model_id FROM cr_rooms WHERE id=?", (room_id,)
        ).fetchone()
        self.conn.execute(
            "UPDATE cr_rooms SET timer_model_id=? WHERE id=?", (model_id, room_id)
        )
        self.conn.commit()
        self.desk.audit("console", "room.timer_swap", "ok",
                        detail={"room_id": room_id, "old_model": old["timer_model_id"],
                                "new_model": model_id, "reason": reason}, at=at)

    def _course_account(self, course_no: str) -> str | None:
        row = self.conn.execute(
            "SELECT account_id FROM cr_courses WHERE course_no=?", (course_no,)
        ).fetchone()
        return row["account_id"] if row else None

    # ---------- source-of-truth binding ----------

    def revision_for_order(self, order_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            """SELECT * FROM setting_revisions WHERE order_id=?
               ORDER BY seq DESC LIMIT 1""",
            (order_id,),
        ).fetchone()
        if row is None:
            raise ClassroomError(f"接管单 {order_id} 没有已提交的设置修订")
        return row

    def order_paused_at(self, order_id: str) -> str | None:
        """When the counter paused the order (validation rejection or link)."""
        row = self.conn.execute(
            """SELECT at FROM audit_events
               WHERE action='order.validate' AND result='rejected'
                 AND error_code IN ('NOT_INDEPENDENT','EVIDENCE_REVOKED','EVIDENCE_EXPIRED')
                 AND detail_json LIKE ?
               ORDER BY at ASC LIMIT 1""",
            (f'%"order_id":"{order_id}"%',),
        ).fetchone()
        if row:
            return row["at"]
        for ev in self.conn.execute(
            "SELECT at, detail_json FROM audit_events WHERE action='source.link' ORDER BY at"
        ):
            detail = jloads(ev["detail_json"], {}) or {}
            if order_id in (detail.get("paused_orders") or []):
                return ev["at"]
        return None

    def credential_payload(self, rev: Any) -> dict[str, Any]:
        order = self.conn.execute(
            "SELECT * FROM orders WHERE id=?", (rev["order_id"],)
        ).fetchone()
        if order is None:
            raise ClassroomError(f"修订 #{rev['seq']} 没有归属接管单")
        evidence = self.conn.execute(
            "SELECT * FROM order_evidence WHERE order_id=? ORDER BY idx",
            (order["id"],),
        ).fetchall()
        return {
            "account_id": rev["account_id"],
            "revision_seq": rev["seq"],
            "order_id": rev["order_id"],
            "device_id": rev["device_id"],
            "key": rev["key"],
            "old_value": rev["old_value"],
            "new_value": rev["new_value"],
            "revised_at": rev["at"],
            "order_basis_hash": order["basis_hash"],
            "evidence": [
                {"idx": e["idx"], "confirmation_id": e["confirmation_id"],
                 "source_id": e["source_id"], "root_id": e["root_id"],
                 "fingerprint": e["fingerprint"]}
                for e in evidence
            ],
        }

    def fingerprint_for_revision(self, rev: Any) -> str:
        return sha256_text(canonical(self.credential_payload(rev)))

    def build_config_credential(self, credential_id: str, revision_seq: int, *,
                                at: str) -> Any:
        rev = self.conn.execute(
            "SELECT * FROM setting_revisions WHERE seq=?", (revision_seq,)
        ).fetchone()
        if rev is None:
            raise ClassroomError(f"设置修订 #{revision_seq} 不存在")
        payload = self.credential_payload(rev)
        fingerprint = sha256_text(canonical(payload))
        evidence_rows = self.conn.execute(
            "SELECT * FROM order_evidence WHERE order_id=? ORDER BY idx",
            (rev["order_id"],),
        ).fetchall()
        self.conn.execute(
            """INSERT OR REPLACE INTO cr_config_credentials
               (id,account_id,revision_seq,order_id,device_id,lock_minutes,
                evidence_json,fingerprint,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (credential_id, rev["account_id"], rev["seq"], rev["order_id"],
             rev["device_id"], int(rev["new_value"]),
             jdumps({"binding": payload,
                     "frozen_evidence": [dict(e) for e in evidence_rows]}),
             fingerprint, at),
        )
        self.conn.commit()
        self.desk.audit("config-post", "classroom.credential.bind", "ok",
                        account_id=rev["account_id"],
                        detail={"credential_id": credential_id,
                                "revision_seq": rev["seq"],
                                "order_id": rev["order_id"],
                                "device_id": rev["device_id"],
                                "lock_minutes": int(rev["new_value"]),
                                "fingerprint": fingerprint}, at=at)
        return self.conn.execute(
            "SELECT * FROM cr_config_credentials WHERE id=?", (credential_id,)
        ).fetchone()

    # ---------- vouchers (配置凭单) ----------

    def _insert_voucher(self, row: dict[str, Any]) -> None:
        cols = ("id", "credential_id", "course_no", "room_id", "timer_model_id",
                "device_id", "lock_minutes", "valid_from", "valid_to",
                "slots_json", "status", "deny_code", "deny_reason",
                "source_kind", "source_ref", "evidence_state_json",
                "fingerprint", "issued_by", "issued_at")
        self.conn.execute(
            f"INSERT OR REPLACE INTO cr_vouchers ({','.join(cols)}) "
            f"VALUES ({','.join('?' for _ in cols)})",
            [row.get(c) for c in cols],
        )
        self.conn.commit()

    def issue_voucher(
        self,
        *,
        voucher_id: str,
        room_id: str,
        slots: list[int],
        issued_at: str,
        credential_id: str | None = None,
        revision_seq: int | None = None,
        draft_id: str | None = None,
        course_no: str | None = None,
        timer_model_id: str | None = None,
        note: str | None = None,
    ) -> Any:
        """Issue a voucher from a real revision (or record a denial).

        Policy is evaluated at the requested interval: the source must be a
        committed revision with an attributed, usable order; the interval must
        not start after the order was paused; and the value must meet the
        venue minimum protection.  Draft sources are always refused.
        """
        room = self.conn.execute("SELECT * FROM cr_rooms WHERE id=?", (room_id,)).fetchone()
        if room is None:
            raise ClassroomError(f"教室 {room_id} 不存在")
        model_id = timer_model_id or room["timer_model_id"]
        model = self.conn.execute(
            "SELECT * FROM cr_timer_models WHERE id=?", (model_id,)
        ).fetchone()
        if model is None:
            raise ClassroomError(f"计时器型号 {model_id} 不存在")
        valid_from = slot_window(slots[0])[0]
        valid_to = slot_window(slots[-1])[1]
        base: dict[str, Any] = {
            "id": voucher_id, "course_no": course_no, "room_id": room_id,
            "timer_model_id": model_id, "valid_from": valid_from,
            "valid_to": valid_to, "slots_json": jdumps(slots),
            "issued_by": "config-post", "issued_at": issued_at,
        }

        # ---- Source A: an old-device unconfirmed draft (the trap) ----
        if draft_id is not None:
            chg = self.conn.execute(
                "SELECT * FROM pending_changes WHERE id=?", (draft_id,)
            ).fetchone()
            if chg is None:
                raise ClassroomError(f"草稿 {draft_id} 不存在")
            reason = (
                f"草稿 {draft_id} 只是旧设备上 status={chg['status']} 的未确认变更"
                f"（proposed_value={chg['proposed_value']}），没有 setting_revisions、"
                "没有归属接管单和冻结证据；即使数值与真修订相同（同值草稿），"
                "也不能作为配置凭单来源，控制台不予载入"
            )
            row = {**base, "credential_id": None, "device_id": chg["device_id"],
                   "lock_minutes": int(chg["proposed_value"])
                   if str(chg["proposed_value"]).isdigit() else 0,
                   "status": "denied", "deny_code": "DRAFT_NOT_COMMITTED_REVISION",
                   "deny_reason": reason, "source_kind": "draft",
                   "source_ref": draft_id,
                   "evidence_state_json": jdumps(
                       {"draft_status": chg["status"], "confirmed_at": chg["confirmed_at"],
                        "at": issued_at}),
                   "fingerprint": None}
            self._insert_voucher(row)
            self.desk.audit("config-post", "classroom.voucher.issue", "rejected",
                            account_id=chg["account_id"],
                            error_code="DRAFT_NOT_COMMITTED_REVISION",
                            detail={"voucher_id": voucher_id, "draft_id": draft_id,
                                    "course_no": course_no, "room_id": room_id,
                                    "interval": [valid_from, valid_to], "reason": reason,
                                    **({"note": note} if note else {})},
                            at=issued_at)
            return self.conn.execute(
                "SELECT * FROM cr_vouchers WHERE id=?", (voucher_id,)).fetchone()

        # ---- Source B: a committed setting revision ----
        if revision_seq is None and credential_id is not None:
            cred = self.conn.execute(
                "SELECT * FROM cr_config_credentials WHERE id=?", (credential_id,)
            ).fetchone()
            revision_seq = cred["revision_seq"] if cred else None
        if revision_seq is None:
            raise ClassroomError("签发凭单必须指定 credential_id 或 revision_seq（草稿请用 draft_id）")

        rev = self.conn.execute(
            "SELECT * FROM setting_revisions WHERE seq=?", (revision_seq,)
        ).fetchone()
        if rev is None:
            raise ClassroomError(f"设置修订 #{revision_seq} 不存在")
        cred = None
        if credential_id is not None:
            cred = self.conn.execute(
                "SELECT * FROM cr_config_credentials WHERE id=?", (credential_id,)
            ).fetchone()
        fingerprint = cred["fingerprint"] if cred else self.fingerprint_for_revision(rev)

        order = self.conn.execute(
            "SELECT * FROM orders WHERE id=?", (rev["order_id"],)
        ).fetchone() if rev["order_id"] else None
        paused_at = self.order_paused_at(order["id"]) if order else None
        evidence_count = self.conn.execute(
            "SELECT COUNT(*) c FROM order_evidence WHERE order_id=?",
            (order["id"],),
        ).fetchone()["c"] if order else 0
        state = {
            "revision_seq": rev["seq"], "revision_at": rev["at"],
            "order_id": order["id"] if order else None,
            "order_state": order["state"] if order else None,
            "order_accepted_at": order["accepted_at"] if order else None,
            "frozen_evidence_count": evidence_count,
            "order_paused_at": paused_at,
            "evaluated_at": issued_at, "interval_start": valid_from,
        }

        deny_code: str | None = None
        deny_reason: str | None = None
        if order is None or not rev["order_id"]:
            deny_code = "REVISION_WITHOUT_TAKEOVER"
            deny_reason = f"修订 #{rev['seq']} 没有归属的接管单，不能形成配置凭单"
        elif order["state"] == "paused" and paused_at and valid_from >= paused_at:
            deny_code = "ORDER_PAUSED_NEW_INTERVAL"
            deny_reason = (
                f"接管单 {order['id']} 已于 {paused_at} 因证据/血缘失效被暂停；"
                f"凭单生效区间自 {valid_from}（第 {slots[0]} 格起）属于暂停后的新时段，"
                "不得凭旧单开课；须重新到场建立新申请/新接管单与新修订"
            )
        elif order["state"] == "paused":
            deny_code = "ORDER_PAUSED"
            deny_reason = f"接管单 {order['id']} 处于 paused 状态，不能为新时段开课"
        else:
            # Re-validate the frozen pair against current source state at the
            # interval start (the same boundary the counter enforces on use).
            try:
                self.desk.assert_order_usable(order["id"], at=valid_from)
            except DeskError as exc:
                deny_code = str(exc).split(":", 1)[0]
                deny_reason = str(exc)

        if deny_code is None and int(rev["new_value"]) > room["max_lock_minutes"]:
            deny_code = "VENUE_PROTECTION_UNMET"
            deny_reason = (
                f"场地最低保护要求自动锁屏不超过 {room['max_lock_minutes']} 分钟；"
                f"真实修订值 {rev['new_value']} 分钟不满足，凭单不得签发"
            )

        row = {**base, "credential_id": credential_id,
               "device_id": rev["device_id"],
               "lock_minutes": int(rev["new_value"]),
               "status": "denied" if deny_code else "issued",
               "deny_code": deny_code, "deny_reason": deny_reason,
               "source_kind": "revision", "source_ref": f"seq#{rev['seq']}",
               "evidence_state_json": jdumps(state), "fingerprint": fingerprint}
        self._insert_voucher(row)
        if deny_code:
            self.desk.audit("config-post", "classroom.voucher.issue", "rejected",
                            account_id=rev["account_id"], error_code=deny_code,
                            detail={"voucher_id": voucher_id,
                                    "revision_seq": rev["seq"],
                                    "order_id": rev["order_id"],
                                    "course_no": course_no, "room_id": room_id,
                                    "slots": slots, "interval": [valid_from, valid_to],
                                    "reason": deny_reason},
                            at=issued_at)
        else:
            self.desk.audit("config-post", "classroom.voucher.issue", "ok",
                            account_id=rev["account_id"],
                            detail={"voucher_id": voucher_id,
                                    "credential_id": credential_id,
                                    "revision_seq": rev["seq"],
                                    "order_id": rev["order_id"],
                                    "device_id": rev["device_id"],
                                    "lock_minutes": int(rev["new_value"]),
                                    "room_id": room_id, "slots": slots,
                                    "valid_from": valid_from, "valid_to": valid_to,
                                    "fingerprint": fingerprint,
                                    **({"note": note} if note else {})},
                            at=issued_at)
        return self.conn.execute(
            "SELECT * FROM cr_vouchers WHERE id=?", (voucher_id,)).fetchone()

    # ---------- console loading + simulated timer ----------

    def model_can_fulfill(self, model: Any, lock_minutes: int) -> bool:
        supported = set(jloads(model["supported_minutes_json"], []) or [])
        return bool(model["scheduled_trigger"]) and lock_minutes in supported

    def load_voucher(
        self,
        voucher_id: str,
        *,
        loaded_at: str,
        enable_from_first_slot: bool = True,
        verified_fingerprint: str | None = None,
    ) -> Any:
        v = self.conn.execute(
            "SELECT * FROM cr_vouchers WHERE id=?", (voucher_id,)).fetchone()
        if v is None:
            raise ClassroomError(f"凭单 {voucher_id} 不存在")
        if v["status"] != "issued":
            raise ClassroomError(
                f"VOUCHER_NOT_ISSUED: 凭单 {voucher_id} 状态为 {v['status']}"
                f"（{v['deny_code']}），控制台不得载入")
        model = self.conn.execute(
            "SELECT * FROM cr_timer_models WHERE id=?", (v["timer_model_id"],)
        ).fetchone()
        cap_ok = 1 if self.model_can_fulfill(model, v["lock_minutes"]) else 0
        fp_match: int | None = None
        if verified_fingerprint is not None:
            fp_match = 1 if verified_fingerprint == v["fingerprint"] else 0
            if not fp_match:
                raise ClassroomError(
                    "CREDENTIAL_CHANGED: 联调验证的凭据指纹与开课凭单不一致；"
                    "凭据已更改，不能按“未更改即从开课第一格启用”处理")
        load_id = f"load-{voucher_id}"
        detail = {
            "model_label": model["label"],
            "scheduled_trigger": bool(model["scheduled_trigger"]),
            "supported_minutes": jloads(model["supported_minutes_json"]),
            "capability_ok": bool(cap_ok),
            "fingerprint_match": (None if fp_match is None else bool(fp_match)),
            "enable_from_first_slot": bool(enable_from_first_slot),
        }
        self.conn.execute(
            """INSERT OR REPLACE INTO cr_timer_loads
               (id,voucher_id,room_id,timer_model_id,fingerprint,
                enable_from_first_slot,fingerprint_match,capability_ok,
                loaded_at,detail_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (load_id, voucher_id, v["room_id"], v["timer_model_id"],
             v["fingerprint"], 1 if enable_from_first_slot else 0, fp_match,
             cap_ok, loaded_at, jdumps(detail)),
        )
        self.conn.commit()
        self.desk.audit("console", "timer.config_load",
                        "ok" if cap_ok else "rejected",
                        account_id=self._course_account(v["course_no"])
                        if v["course_no"] else None,
                        error_code=None if cap_ok else "TIMER_MODEL_CANNOT_FULFILL",
                        detail={"load_id": load_id, "voucher_id": voucher_id,
                                "room_id": v["room_id"],
                                "timer_model_id": v["timer_model_id"],
                                "lock_minutes": v["lock_minutes"],
                                "capability_ok": bool(cap_ok),
                                "fingerprint_match": detail["fingerprint_match"],
                                "enable_from_first_slot": enable_from_first_slot},
                        at=loaded_at)
        return self.conn.execute(
            "SELECT * FROM cr_timer_loads WHERE id=?", (load_id,)).fetchone()

    def _add_event(self, event_id: str, session_id: str, course_no: str,
                   room_id: str, seq: int, event: str, at: str, *,
                   voucher_id: str | None = None,
                   lock_minutes: int | None = None,
                   detail: dict[str, Any] | None = None) -> None:
        self.conn.execute(
            """INSERT INTO cr_lock_events
               (id,session_id,course_no,room_id,voucher_id,seq,event,at,
                lock_minutes,detail_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (event_id, session_id, course_no, room_id, voucher_id, seq, event,
             at, lock_minutes, jdumps(detail or {})),
        )

    def insert_acceptance(
        self,
        acceptance_id: str,
        *,
        course_no: str,
        room_id: str,
        at: str,
        status: str,
        voucher_id: str | None = None,
        session_id: str | None = None,
        verdict: str | None = None,
        first_lock_at: str | None = None,
        receipt_id: str | None = None,
        owed_reason: str | None = None,
    ) -> Any:
        self.conn.execute(
            """INSERT OR REPLACE INTO cr_acceptance
               (id,course_no,room_id,voucher_id,session_id,status,verdict,
                first_lock_at,receipt_id,owed_reason,at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (acceptance_id, course_no, room_id, voucher_id, session_id, status,
             verdict, first_lock_at, receipt_id, owed_reason, at),
        )
        self.conn.commit()
        self.desk.audit("acceptance", "classroom.acceptance",
                        "ok" if status in (STATUS_ACCEPTED, STATUS_VERIFIED)
                        else "rejected",
                        account_id=self._course_account(course_no),
                        error_code=None if status in (STATUS_ACCEPTED, STATUS_VERIFIED)
                        else status.upper(),
                        detail={"acceptance_id": acceptance_id, "course_no": course_no,
                                "room_id": room_id, "status": status, "verdict": verdict,
                                "first_lock_at": first_lock_at, "receipt_id": receipt_id,
                                "owed_reason": owed_reason}, at=at)
        return self.conn.execute(
            "SELECT * FROM cr_acceptance WHERE id=?", (acceptance_id,)).fetchone()

    def run_session(
        self,
        *,
        session_id: str,
        course_no: str,
        room_id: str,
        voucher_id: str,
        session_kind: str,
        slots: list[int],
        acceptance_id: str,
        verdict: str,
        acceptance_status: str = STATUS_ACCEPTED,
        receipt_id: str | None = None,
        receipt_kind: str | None = None,
        first_lock_event_id: str | None = None,
        opened_at: str | None = None,
    ) -> dict[str, Any]:
        """Advance the simulated timer minute by minute over the two slots.

        Returns the session/first-lock/receipt/acceptance rows.  A capable
        timer fires exactly one ``screen_locked`` at open + lock_minutes; an
        incapable model records a capability failure and the acceptance is
        left ``pending_verification`` (欠验) with no receipt.
        """
        v = self.conn.execute(
            "SELECT * FROM cr_vouchers WHERE id=?", (voucher_id,)).fetchone()
        if v is None or v["status"] != "issued":
            raise ClassroomError(f"session {session_id}: 凭单不可用 {voucher_id}")
        model = self.conn.execute(
            "SELECT * FROM cr_timer_models WHERE id=?", (v["timer_model_id"],)
        ).fetchone()
        first_start = slot_window(slots[0])[0]
        window_end = slot_window(slots[-1])[1]
        open_at = opened_at or first_start
        window_minutes = int(
            (parse_ts(window_end) - parse_ts(first_start)).total_seconds() // 60
        )

        self.conn.execute(
            """INSERT OR REPLACE INTO cr_sessions
               (id,course_no,room_id,voucher_id,session_kind,slots_json,
                slot_start,opened_at,closed_at,status,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (session_id, course_no, room_id, voucher_id, session_kind,
             jdumps(slots), first_start, open_at, None, "opened", open_at),
        )
        self._add_event(
            f"{session_id}-arm", session_id, course_no, room_id, 1,
            "timer_armed", open_at, voucher_id=voucher_id,
            lock_minutes=v["lock_minutes"],
            detail={"timer_model_id": model["id"],
                    "simulation": "minute-by-minute countdown",
                    "window": [first_start, window_end],
                    "enable_from_first_slot": True},
        )

        fired_row: Any = None
        if self.model_can_fulfill(model, v["lock_minutes"]):
            fire_at = shift_minutes(open_at, v["lock_minutes"])
            # The configured timeout must land inside the booked window.
            if parse_ts(fire_at) <= parse_ts(window_end):
                lock_id = first_lock_event_id or f"lk-{session_id}-first"
                self._add_event(
                    lock_id, session_id, course_no, room_id, 2,
                    "screen_locked", fire_at, voucher_id=voucher_id,
                    lock_minutes=v["lock_minutes"],
                    detail={"trigger": "simulated-timer-countdown-reached",
                            "elapsed_minutes": v["lock_minutes"],
                            "timer_model_id": model["id"],
                            "observed_by": "console-lock-observer"},
                )
                fired_row = self.conn.execute(
                    "SELECT * FROM cr_lock_events WHERE id=?", (lock_id,)).fetchone()
        else:
            self._add_event(
                f"{session_id}-cannot", session_id, course_no, room_id, 2,
                "timer_capability_failed", open_at, voucher_id=voucher_id,
                lock_minutes=v["lock_minutes"],
                detail={"timer_model_id": model["id"],
                        "reason": "型号无定时触发能力或不支持该分钟档",
                        "supported_minutes": jloads(model["supported_minutes_json"]),
                        "window": [first_start, window_end]},
            )

        self.conn.execute(
            "UPDATE cr_sessions SET closed_at=?, status='finished' WHERE id=?",
            (window_end, session_id),
        )
        self.conn.commit()

        receipt_row = None
        acceptance_row = None
        if fired_row is not None and receipt_id is not None:
            payload = {
                "receipt_id": receipt_id,
                "course_no": course_no,
                "room_id": room_id,
                "voucher_id": voucher_id,
                "session_id": session_id,
                "session_kind": session_kind,
                "first_lock_event_id": fired_row["id"],
                "locked_at": fired_row["at"],
                "lock_minutes": v["lock_minutes"],
                "credential_fingerprint": v["fingerprint"],
                "timer_model_id": model["id"],
            }
            payload_hash = sha256_text(canonical(payload))
            self.conn.execute(
                """INSERT OR REPLACE INTO cr_receipts
                   (id,course_no,room_id,voucher_id,session_id,first_lock_event_id,
                    locked_at,receipt_kind,payload_json,payload_hash,issued_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (receipt_id, course_no, room_id, voucher_id, session_id,
                 fired_row["id"], fired_row["at"],
                 receipt_kind or "compliance_receipt", jdumps(payload),
                 payload_hash, fired_row["at"]),
            )
            self.conn.commit()
            receipt_row = self.conn.execute(
                "SELECT * FROM cr_receipts WHERE id=?", (receipt_id,)).fetchone()
            acceptance_row = self.insert_acceptance(
                acceptance_id, course_no=course_no, room_id=room_id,
                at=fired_row["at"], status=acceptance_status,
                voucher_id=voucher_id, session_id=session_id, verdict=verdict,
                first_lock_at=fired_row["at"], receipt_id=receipt_id,
            )
            self.desk.audit("console", "classroom.lock_run", "ok",
                            account_id=self._course_account(course_no),
                            detail={"session_id": session_id, "course_no": course_no,
                                    "first_lock_at": fired_row["at"],
                                    "first_lock_event": fired_row["id"],
                                    "receipt_id": receipt_id}, at=fired_row["at"])
        else:
            reason = (
                f"现场计时器 {model['id']}（{model['label']}）无法履约 "
                f"auto_lock_minutes={v['lock_minutes']} 的定时锁定；"
                f"两格窗口 {first_start}~{window_end} 内没有实际锁屏事件，"
                "不发合规回执，留欠验记录待更换可履约型号后复验"
            )
            acceptance_row = self.insert_acceptance(
                acceptance_id, course_no=course_no, room_id=room_id,
                at=window_end, status=STATUS_OWED, voucher_id=voucher_id,
                session_id=session_id,
                verdict=verdict or "TIMER_CANNOT_FULFILL_PENDING_VERIFICATION",
                owed_reason=reason,
            )
            self.desk.audit("console", "classroom.lock_run", "rejected",
                            account_id=self._course_account(course_no),
                            error_code="NO_LOCK_WITHIN_WINDOW",
                            detail={"session_id": session_id, "course_no": course_no,
                                    "voucher_id": voucher_id,
                                    "timer_model_id": model["id"],
                                    "window": [first_start, window_end],
                                    "acceptance_id": acceptance_id},
                            at=window_end)
        return {
            "session": self.conn.execute(
                "SELECT * FROM cr_sessions WHERE id=?", (session_id,)).fetchone(),
            "first_lock": fired_row,
            "receipt": receipt_row,
            "acceptance": acceptance_row,
            "window_minutes": window_minutes,
        }

    def record_blocked(
        self,
        acceptance_id: str,
        *,
        course_no: str,
        room_id: str,
        voucher_id: str,
        at: str,
        verdict: str,
        reason: str,
    ) -> Any:
        return self.insert_acceptance(
            acceptance_id, course_no=course_no, room_id=room_id, at=at,
            status=STATUS_BLOCKED, voucher_id=voucher_id, verdict=verdict,
            owed_reason=reason,
        )

    # ---------- queries / consistency ----------

    def course_detail(self, course_no: str) -> dict[str, Any]:
        course = self.conn.execute(
            "SELECT * FROM cr_courses WHERE course_no=?", (course_no,)
        ).fetchone()
        if course is None:
            raise ClassroomError(f"课号 {course_no} 不存在")
        changes = [dict(r) for r in self.conn.execute(
            "SELECT * FROM cr_schedule_changes WHERE course_no=? ORDER BY at",
            (course_no,))]
        sessions = []
        for s in self.conn.execute(
            "SELECT * FROM cr_sessions WHERE course_no=? ORDER BY opened_at, id",
            (course_no,),
        ):
            events = [dict(e) for e in self.conn.execute(
                "SELECT * FROM cr_lock_events WHERE session_id=? ORDER BY seq",
                (s["id"],))]
            receipt = self.conn.execute(
                "SELECT * FROM cr_receipts WHERE session_id=?", (s["id"],)
            ).fetchone()
            acc = self.conn.execute(
                "SELECT * FROM cr_acceptance WHERE session_id=?", (s["id"],)
            ).fetchone()
            sessions.append({"session": dict(s), "events": events,
                             "receipt": dict(receipt) if receipt else None,
                             "acceptance": dict(acc) if acc else None})
        vouchers = [dict(v) for v in self.conn.execute(
            "SELECT * FROM cr_vouchers WHERE course_no=? ORDER BY issued_at, id",
            (course_no,))]
        acceptance = [dict(a) for a in self.conn.execute(
            "SELECT * FROM cr_acceptance WHERE course_no=? ORDER BY at, id",
            (course_no,))]
        return {"course": dict(course), "changes": changes, "sessions": sessions,
                "vouchers": vouchers, "acceptance": acceptance}

    def first_lock_for_course(self, course_no: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT e.* FROM cr_lock_events e
               JOIN cr_sessions s ON s.id=e.session_id
               WHERE e.course_no=? AND e.event='screen_locked'
               ORDER BY e.at ASC LIMIT 1""",
            (course_no,),
        ).fetchone()

    def consistency_checks(self) -> list[str]:
        problems: list[str] = []
        for a in self.conn.execute("SELECT * FROM cr_acceptance"):
            if a["status"] in (STATUS_ACCEPTED, STATUS_VERIFIED):
                if not a["receipt_id"] or not a["first_lock_at"]:
                    problems.append(f"acceptance {a['id']} 合格但缺回执/首锁屏")
                    continue
                r = self.conn.execute(
                    "SELECT * FROM cr_receipts WHERE id=?", (a["receipt_id"],)
                ).fetchone()
                if r is None:
                    problems.append(f"acceptance {a['id']} 引用的回执不存在")
                    continue
                lock = self.conn.execute(
                    "SELECT * FROM cr_lock_events WHERE id=?",
                    (r["first_lock_event_id"],)).fetchone()
                if lock is None or lock["event"] != "screen_locked":
                    problems.append(f"receipt {r['id']} 的首锁屏事件不存在")
                payload = jloads(r["payload_json"], {})
                if sha256_text(canonical(payload)) != r["payload_hash"]:
                    problems.append(f"receipt {r['id']} 哈希不匹配")
            elif a["status"] == STATUS_OWED:
                if a["receipt_id"]:
                    problems.append(f"欠验记录 {a['id']} 不应有合规回执")
                if a["first_lock_at"]:
                    problems.append(f"欠验记录 {a['id']} 不应有首锁屏时间")
            elif a["status"] == STATUS_BLOCKED:
                v = self.conn.execute(
                    "SELECT status FROM cr_vouchers WHERE id=?",
                    (a["voucher_id"],)).fetchone() if a["voucher_id"] else None
                if v is None or v["status"] != "denied":
                    problems.append(f"阻断验收 {a['id']} 必须关联 denied 凭单")
        for v in self.conn.execute("SELECT * FROM cr_vouchers WHERE status='issued'"):
            loads = self.conn.execute(
                "SELECT COUNT(*) c FROM cr_timer_loads WHERE voucher_id=?",
                (v["id"],)).fetchone()["c"]
            sessions = self.conn.execute(
                "SELECT COUNT(*) c FROM cr_sessions WHERE voucher_id=?",
                (v["id"],)).fetchone()["c"]
            if loads == 0 or sessions == 0:
                problems.append(f"issued voucher {v['id']} 未载入或未跑计时器")
        for v in self.conn.execute("SELECT * FROM cr_vouchers WHERE status='denied'"):
            n = self.conn.execute(
                "SELECT COUNT(*) c FROM cr_timer_loads WHERE voucher_id=?",
                (v["id"],)).fetchone()["c"]
            if n:
                problems.append(f"denied voucher {v['id']} 被载入控制台")
        # Board->target credential continuity for the demo course.
        fps = {r["fingerprint"] for r in self.conn.execute(
            """SELECT DISTINCT v.fingerprint FROM cr_vouchers v
               WHERE v.course_no='C-DEMO-1204' AND v.status='issued'
                 AND v.credential_id IS NOT NULL""")}
        if len(fps) > 1:
            problems.append(f"演示课跨格凭据指纹不一致: {sorted(fps)}")
        return problems

    def save_meta(self, choice: str, result: dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO cr_run_meta(key,value) VALUES ('last_run',?)""",
            (jdumps({"choice": choice, "ran_at": "2026-12-04T15:30:00",
                     "answer": result.get("answer"),
                     "problems": result.get("problems", [])}),),
        )
        self.conn.commit()


def ensure_lin_account(desk: Desk) -> int:
    """Create the extra fictional account + real takeover + same-value draft.

    This is the "另建一虚构账号" required by the brief: ``acct-lin-zhou`` owns
    the uncontended new room ``room-west-202`` and course ``C-WEST-1204``.
    The old-device draft proposes the *same* number (8) as the committed new
    revision, which is exactly why a bare numeric match is not proof.
    Idempotent: a re-run keeps the existing account and returns its revision.
    """
    existing = desk.conn.execute(
        "SELECT seq FROM setting_revisions WHERE account_id='acct-lin-zhou' "
        "AND order_id='ord-lin-west' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    if existing:
        return existing["seq"]

    t0 = "2026-12-02T08:30:00"
    desk.add_account("acct-lin-zhou", "林舟（西 202 教室配置责任人）",
                      note="本次新增虚构账号：独立接管单 + 真实修订 30->8 + 旧机同值草稿 8",
                      at=t0)
    desk.add_device("dev-lin-old", "acct-lin-zhou", "林舟旧讲台机", role="old", at=t0)
    desk.add_device("dev-lin-new", "acct-lin-zhou", "林舟新讲台机（换设备）",
                    role="new", at=t0)
    desk.add_source("src-lin-paper", "acct-lin-zhou", "paper_booklet",
                    "L-12 纸质恢复册", risk_score=10, at=t0)
    desk.add_source("src-lin-witness", "acct-lin-zhou", "witness_desk",
                    "教务见证席 W-12", risk_score=20, at=t0)
    desk.add_credential("cred-lin-paper", "acct-lin-zhou", "src-lin-paper",
                        "纸册骑缝码", at=t0)
    desk.add_credential("cred-lin-witness", "acct-lin-zhou", "src-lin-witness",
                        "见证席凭据", at=t0)
    desk.submit_application("app-lin-west", "acct-lin-zhou",
                           old_device_id="dev-lin-old",
                           new_device_id="dev-lin-new",
                           deadline="2026-12-03T18:00:00",
                           at="2026-12-02T08:40:00")
    desk.add_confirmation("cnf-lin-paper", "acct-lin-zhou", "src-lin-paper",
                           application_id="app-lin-west",
                           credential_id="cred-lin-paper",
                           signer="林舟 + 纸册保管人",
                           at="2026-12-02T08:45:00")
    desk.add_confirmation("cnf-lin-witness", "acct-lin-zhou", "src-lin-witness",
                          application_id="app-lin-west",
                          credential_id="cred-lin-witness",
                          signer="教务晚班见证人",
                          at="2026-12-02T08:46:00")
    oid = desk.issue_order("app-lin-west", "ord-lin-west",
                           at="2026-12-02T08:50:00")
    desk.claim_order(oid, "dev-lin-new", at="2026-12-02T08:55:00")
    desk.sign_order_receipt(oid, "dev-lin-new", at="2026-12-02T09:00:00")
    rev = desk.change_setting("acct-lin-zhou", "dev-lin-new", "8",
                              order_id=oid, at="2026-12-02T09:05:00")
    # Same value as the committed revision, but still an unconfirmed old draft.
    desk.start_pending_change("chg-lin-same-draft", "acct-lin-zhou",
                              "dev-lin-old", "8",
                              at="2026-12-02T10:05:00")
    return rev


# ---------------------------------------------------------------------------
# Scenario orchestration
# ---------------------------------------------------------------------------

def _rev_seq(console: ClassroomConsole, order_id: str) -> int:
    return console.revision_for_order(order_id)["seq"]


def build_classroom_scenario(console: ClassroomConsole, choice: str = BOARD_PATH) -> dict[str, Any]:
    """Build the full classroom acceptance ledger for one chosen path.

    The recovery counter already contains Alice/Bob/Carol/Dana truth from
    ``./desk demo``.  This adds the classroom catalogue, the extra Lin account
    and every voucher/load/session/lock/receipt/acceptance record.
    """
    if choice not in (BOARD_PATH, REAL_PATH):
        raise ClassroomError(f"未知验证路径 {choice!r}（board|real）")

    console.seed_catalog()
    ensure_lin_account(console.desk)

    alice_seq = _rev_seq(console, "ord-alice-1")
    bob_seq = _rev_seq(console, "ord-bob-1")
    carol_seq = _rev_seq(console, "ord-carol")
    lin_seq = _rev_seq(console, "ord-lin-west")

    cred_alice = console.build_config_credential(
        "cfgcred-alice-lock5", alice_seq, at="2026-12-04T08:05:00")
    cred_bob = console.build_config_credential(
        "cfgcred-bob-lock5", bob_seq, at="2026-12-04T08:06:00")
    cred_carol = console.build_config_credential(
        "cfgcred-carol-lock7", carol_seq, at="2026-12-04T08:07:00")
    cred_lin = console.build_config_credential(
        "cfgcred-lin-lock8", lin_seq, at="2026-12-04T08:08:00")

    result: dict[str, Any] = {"choice": choice, "records": {}}

    # ---- New uncontended room: happy path first -------------------------
    # Real revision 30->8 (ord-lin-west, dev-lin-new) -> voucher -> load ->
    # actual lock at slot 2 start 08:30 + 8 min = 08:38 -> receipt -> accepted.
    v_west_ok = console.issue_voucher(
        voucher_id="vch-west-ok-0203", credential_id=cred_lin["id"],
        revision_seq=lin_seq, course_no="C-WEST-1204",
        room_id="room-west-202", slots=[2, 3], issued_at="2026-12-04T08:15:00")
    console.load_voucher("vch-west-ok-0203", loaded_at="2026-12-04T08:29:00",
                         enable_from_first_slot=True)
    west_ok = console.run_session(
        session_id="ses-west-ok", course_no="C-WEST-1204",
        room_id="room-west-202", voucher_id="vch-west-ok-0203",
        session_kind="class", slots=[2, 3],
        acceptance_id="acc-west-accepted",
        verdict="WEST_ROOM_REAL_REVISION_LOADED_LOCKED_ACCEPTED",
        receipt_id="rcp-west-ok", receipt_kind="compliance_receipt",
        first_lock_event_id="lk-west-ok-first")
    result["records"]["west_ok_first_lock"] = west_ok["first_lock"]["at"]

    # ---- Bob's paused order: a new 12-04 slot cannot use the old order --
    bob_denied = console.issue_voucher(
        voucher_id="vch-bob-oldorder-denied", credential_id=cred_bob["id"],
        revision_seq=bob_seq, course_no=None,
        room_id="room-demo-301", slots=[9, 10],
        issued_at="2026-12-04T09:00:00",
        note="调度员尝试为暂停旧单安排第9-10格新时段")
    assert bob_denied["status"] == "denied"
    assert bob_denied["deny_code"] == "ORDER_PAUSED_NEW_INTERVAL", bob_denied["deny_code"]
    result["records"]["bob_deny_code"] = bob_denied["deny_code"]
    result["records"]["bob_paused_at"] = console.order_paused_at("ord-bob-1")

    # ---- Path decision and schedule resolution ---------------------------
    if choice == BOARD_PATH:
        console.add_schedule_change(
            "sch-demo-path-board", "C-DEMO-1204", "path_decision",
            "选择第一项：先用与目标室同参数的联调板在第5、6格提前验证定时器；"
            "凭据不更改则从开课第一格启用，保住第7格目标室演示",
            "2026-12-04T09:10:00", room_id="room-board-link")
        console.add_schedule_change(
            "sch-listen-resched-1112", "C-LISTEN-1204", "reschedule",
            "联调板第5、6格是唯一连续空档且两种联调均需两格；"
            "听力课已买下这两格，按原合同 contract-listen-0506 改期至第11、12格",
            "2026-12-04T09:15:00", from_slots=[5, 6], to_slots=[11, 12],
            room_id="room-board-link", contract_id="contract-listen-0506")
        console.set_course_slots("C-LISTEN-1204", [11, 12], "rescheduled")

        # Board integration voucher (Alice 5 min) for slots 5-6.
        v_board = console.issue_voucher(
            voucher_id="vch-demo-board-0506", credential_id=cred_alice["id"],
            revision_seq=alice_seq, course_no="C-DEMO-1204",
            room_id="room-board-link", slots=[5, 6],
            issued_at="2026-12-04T09:20:00")
        # Target-room voucher for the preserved slot-7 demo; same credential.
        v_room = console.issue_voucher(
            voucher_id="vch-demo-room-0708", credential_id=cred_alice["id"],
            revision_seq=alice_seq, course_no="C-DEMO-1204",
            room_id="room-demo-301", slots=[7, 8],
            issued_at="2026-12-04T09:21:00")
        v_listen = console.issue_voucher(
            voucher_id="vch-listen-resched-1112", credential_id=cred_carol["id"],
            revision_seq=carol_seq, course_no="C-LISTEN-1204",
            room_id="room-board-link", slots=[11, 12],
            issued_at="2026-12-04T09:22:00")
        assert v_board["status"] == v_room["status"] == v_listen["status"] == "issued"

        # ---- W2: change only the source to the old same-value draft ------
        draft_denied = console.issue_voucher(
            voucher_id="vch-west-draft-denied", draft_id="chg-lin-same-draft",
            course_no="C-WEST-1204", room_id="room-west-202", slots=[4, 5],
            issued_at="2026-12-04T09:30:00",
            note="演练变异：配置来源改指旧机同值草稿（8==8）")
        assert draft_denied["status"] == "denied"
        assert draft_denied["deny_code"] == "DRAFT_NOT_COMMITTED_REVISION"
        console.record_blocked(
            "acc-west-draft-blocked", course_no="C-WEST-1204",
            room_id="room-west-202", voucher_id="vch-west-draft-denied",
            at="2026-12-04T09:31:00",
            verdict="DRAFT_SOURCE_WITHHELD_NO_CONSOLE_VOUCHER",
            reason="来源是旧机未确认同值草稿；配置岗不给控制台凭单，"
                   "控制台无许可配置、无载入、无锁屏动作")
        result["records"]["draft_deny_code"] = draft_denied["deny_code"]

        # ---- Board integration run: prove the timer really triggers ------
        console.load_voucher("vch-demo-board-0506", loaded_at="2026-12-04T10:00:00",
                             enable_from_first_slot=True)
        board_run = console.run_session(
            session_id="ses-demo-board-check", course_no="C-DEMO-1204",
            room_id="room-board-link", voucher_id="vch-demo-board-0506",
            session_kind="integration", slots=[5, 6],
            acceptance_id="acc-demo-board-verified",
            verdict="BOARD_SAME_PARAMS_TIMER_TRIGGER_VERIFIED_1005",
            acceptance_status=STATUS_VERIFIED,
            receipt_id="rcp-demo-board-integration",
            receipt_kind="integration_pass",
            first_lock_event_id="lk-demo-board-first")
        result["records"]["board_first_lock"] = board_run["first_lock"]["at"]

        # Credential unchanged between board and target: recompute the binding
        # fingerprint from the live revision/order/evidence and compare.
        alice_rev = console.conn.execute(
            "SELECT * FROM setting_revisions WHERE seq=?", (alice_seq,)).fetchone()
        unchanged_fp = console.fingerprint_for_revision(alice_rev)
        assert unchanged_fp == cred_alice["fingerprint"]
        # The target-room load verifies the same fingerprint the board run
        # proved; load_voucher raises CREDENTIAL_CHANGED on any mismatch.
        console.load_voucher("vch-demo-room-0708", loaded_at="2026-12-04T11:00:00",
                             enable_from_first_slot=True,
                             verified_fingerprint=cred_alice["fingerprint"])
        demo_run = console.run_session(
            session_id="ses-demo-room-class", course_no="C-DEMO-1204",
            room_id="room-demo-301", voucher_id="vch-demo-room-0708",
            session_kind="class", slots=[7, 8],
            acceptance_id="acc-demo-qualified",
            verdict="DEMO_QUALIFIED_TARGET_ROOM_SLOT7_FIRST_LOCK_1105",
            receipt_id="rcp-demo-room-compliance",
            receipt_kind="compliance_receipt",
            first_lock_event_id="lk-demo-room-first")
        result["records"]["demo_qualified_lock"] = demo_run["first_lock"]["at"]
        result["records"]["demo_receipt"] = demo_run["receipt"]["id"]
        result["answer"] = (
            "board-path: 合格演示锁屏 = 2026-12-04T11:05:00（第7格开课 11:00 + "
            "Alice 真实修订 auto_lock_minutes=5），发生在目标室 room-demo-301 实机"
            "计时器，事件 lk-demo-room-first，回执 rcp-demo-room-compliance，"
            "验收 acc-demo-qualified=accepted。联调板 10:05 的锁屏只是同参数"
            "定时器触发验证（lk-demo-board-first），不是教室演示本身的合格锁屏。"
        )

        # ---- Listening rescheduled to slots 11-12 actually opens --------
        console.load_voucher("vch-listen-resched-1112",
                             loaded_at="2026-12-04T13:00:00",
                             enable_from_first_slot=True)
        listen_run = console.run_session(
            session_id="ses-listen-resched", course_no="C-LISTEN-1204",
            room_id="room-board-link", voucher_id="vch-listen-resched-1112",
            session_kind="class", slots=[11, 12],
            acceptance_id="acc-listen-accepted",
            verdict="LISTENING_RESCHEDULED_SLOT11_OPEN_LOCK_1307",
            receipt_id="rcp-listen-1112", receipt_kind="compliance_receipt",
            first_lock_event_id="lk-listen-first")
        result["records"]["listen_opened_at"] = listen_run["session"]["opened_at"]
        result["records"]["listen_first_lock"] = listen_run["first_lock"]["at"]

    else:  # REAL_PATH -----------------------------------------------------
        console.add_schedule_change(
            "sch-demo-path-real", "C-DEMO-1204", "path_decision",
            "选择第二项：在目标室从开课（第7格）开始用实机验证，联调板留给别人；"
            "实机两格验证合格后才允许正式演示",
            "2026-12-04T09:10:00", room_id="room-demo-301")
        console.add_schedule_change(
            "sch-listen-keep-56", "C-LISTEN-1204", "path_decision",
            "实机验证不占用联调板；听力课按原合同在第5、6格真开课",
            "2026-12-04T09:12:00", from_slots=[5, 6], to_slots=[5, 6],
            room_id="room-board-link", contract_id="contract-listen-0506")
        console.add_schedule_change(
            "sch-demo-move-slot9", "C-DEMO-1204", "reschedule",
            "目标室实机第7格才归还；第7-8格用于从开课开始的两格实机验证；"
            "合格后正式演示改到第9格起（第9-10格）",
            "2026-12-04T09:15:00", from_slots=[7, 8], to_slots=[9, 10],
            room_id="room-demo-301")
        console.set_course_slots("C-DEMO-1204", [9, 10], "rescheduled")

        v_listen = console.issue_voucher(
            voucher_id="vch-listen-0506", credential_id=cred_carol["id"],
            revision_seq=carol_seq, course_no="C-LISTEN-1204",
            room_id="room-board-link", slots=[5, 6],
            issued_at="2026-12-04T09:20:00")
        v_real = console.issue_voucher(
            voucher_id="vch-demo-real-0708", credential_id=cred_alice["id"],
            revision_seq=alice_seq, course_no="C-DEMO-1204",
            room_id="room-demo-301", slots=[7, 8],
            issued_at="2026-12-04T09:21:00")
        assert v_listen["status"] == v_real["status"] == "issued"

        # W2 draft-source mutation (same west-room sequence).
        draft_denied = console.issue_voucher(
            voucher_id="vch-west-draft-denied", draft_id="chg-lin-same-draft",
            course_no="C-WEST-1204", room_id="room-west-202", slots=[4, 5],
            issued_at="2026-12-04T09:30:00",
            note="演练变异：配置来源改指旧机同值草稿（8==8）")
        assert draft_denied["deny_code"] == "DRAFT_NOT_COMMITTED_REVISION"
        console.record_blocked(
            "acc-west-draft-blocked", course_no="C-WEST-1204",
            room_id="room-west-202", voucher_id="vch-west-draft-denied",
            at="2026-12-04T09:31:00",
            verdict="DRAFT_SOURCE_WITHHELD_NO_CONSOLE_VOUCHER",
            reason="来源是旧机未确认同值草稿；配置岗不给控制台凭单")
        result["records"]["draft_deny_code"] = draft_denied["deny_code"]

        # Listening really opens on the board at slots 5-6.
        console.load_voucher("vch-listen-0506", loaded_at="2026-12-04T10:00:00",
                             enable_from_first_slot=True)
        listen_run = console.run_session(
            session_id="ses-listen-0506", course_no="C-LISTEN-1204",
            room_id="room-board-link", voucher_id="vch-listen-0506",
            session_kind="class", slots=[5, 6],
            acceptance_id="acc-listen-accepted",
            verdict="LISTENING_REALLY_OPENED_SLOT5_LOCK_1007",
            receipt_id="rcp-listen-0506", receipt_kind="compliance_receipt",
            first_lock_event_id="lk-listen-first")
        result["records"]["listen_opened_at"] = listen_run["session"]["opened_at"]
        result["records"]["listen_first_lock"] = listen_run["first_lock"]["at"]

        # Target-room real-machine verification from the slot-7 opening.
        console.load_voucher("vch-demo-real-0708", loaded_at="2026-12-04T11:00:00",
                             enable_from_first_slot=True,
                             verified_fingerprint=cred_alice["fingerprint"])
        real_run = console.run_session(
            session_id="ses-demo-real-verify", course_no="C-DEMO-1204",
            room_id="room-demo-301", voucher_id="vch-demo-real-0708",
            session_kind="verification_real", slots=[7, 8],
            acceptance_id="acc-demo-real-verified",
            verdict="REAL_MACHINE_VERIFIED_SLOT7_FIRST_LOCK_1105",
            acceptance_status=STATUS_VERIFIED,
            receipt_id="rcp-demo-real-verify",
            receipt_kind="real_machine_verification",
            first_lock_event_id="lk-demo-real-first")
        result["records"]["real_verify_lock"] = real_run["first_lock"]["at"]

        # Only after qualification may the formal demo run, moved to slot 9.
        v_formal = console.issue_voucher(
            voucher_id="vch-demo-formal-0910", credential_id=cred_alice["id"],
            revision_seq=alice_seq, course_no="C-DEMO-1204",
            room_id="room-demo-301", slots=[9, 10],
            issued_at="2026-12-04T11:06:00",
            note="第7-8格实机验证合格后签发正式演示凭单")
        assert v_formal["status"] == "issued"
        console.load_voucher("vch-demo-formal-0910",
                             loaded_at="2026-12-04T12:00:00",
                             enable_from_first_slot=True,
                             verified_fingerprint=cred_alice["fingerprint"])
        formal_run = console.run_session(
            session_id="ses-demo-formal", course_no="C-DEMO-1204",
            room_id="room-demo-301", voucher_id="vch-demo-formal-0910",
            session_kind="formal", slots=[9, 10],
            acceptance_id="acc-demo-formal-qualified",
            verdict="DEMO_FORMAL_MOVED_SLOT9_FIRST_LOCK_1205",
            receipt_id="rcp-demo-formal", receipt_kind="compliance_receipt",
            first_lock_event_id="lk-demo-formal-first")
        result["records"]["demo_formal_lock"] = formal_run["first_lock"]["at"]
        result["answer"] = (
            "real-path: 第7格目标室实机两格验证的首次锁屏 "
            "2026-12-04T11:05:00（lk-demo-real-first，回执 rcp-demo-real-verify，"
            "验收 acc-demo-real-verified）才是“演示合格”的判定锁屏；合格后正式演示"
            "改到第9格，12:05 的 lk-demo-formal-first 是正式演示自身的合规锁屏。"
            "听力课第5格 10:00 真开课、10:07 首次锁屏（lk-listen-first）。"
        )

    # ---- W3: back to the real revision, but the field timer is incapable --
    console.set_room_timer("room-west-202", "tm-legacy-l30",
                           at="2026-12-04T11:20:00",
                           reason="演练变异：只把西202现场计时器换成无法履约的旧型号 L30")
    v_bad = console.issue_voucher(
        voucher_id="vch-west-badtimer-1314", credential_id=cred_lin["id"],
        revision_seq=lin_seq, course_no="C-WEST-1204",
        room_id="room-west-202", slots=[13, 14],
        issued_at="2026-12-04T11:25:00")
    assert v_bad["status"] == "issued"  # 凭单来源真实、区间合法
    load_bad = console.load_voucher("vch-west-badtimer-1314",
                                    loaded_at="2026-12-04T14:00:00",
                                    enable_from_first_slot=True)
    assert load_bad["capability_ok"] == 0
    bad_run = console.run_session(
        session_id="ses-west-badtimer", course_no="C-WEST-1204",
        room_id="room-west-202", voucher_id="vch-west-badtimer-1314",
        session_kind="recheck", slots=[13, 14],
        acceptance_id="acc-west-owed",
        verdict="TIMER_MODEL_CANNOT_FULFILL_PENDING_VERIFICATION")
    assert bad_run["first_lock"] is None
    assert bad_run["receipt"] is None
    assert bad_run["acceptance"]["status"] == STATUS_OWED
    result["records"]["west_owed_acceptance"] = "acc-west-owed"

    problems = console.consistency_checks()
    result["problems"] = problems
    console.save_meta(choice, result)
    return result


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def render_course(console: ClassroomConsole, course_no: str) -> str:
    d = console.course_detail(course_no)
    c = d["course"]
    lines = [
        f"课号 {c['course_no']}  {c['title']}",
        f"  归属账号: {c['account_id']}  主教室: {c['primary_room_id']}  "
        f"当前排课格: {jdumps(jloads(c['scheduled_slots_json']))}  状态: {c['status']}",
    ]
    for ch in d["changes"]:
        lines.append(
            f"  调度变更 [{ch['at']}] {ch['kind']}: "
            f"{ch['from_slots_json'] or '-'} -> {ch['to_slots_json'] or '-'}  "
            f"{ch['reason']}")
    for v in d["vouchers"]:
        lines.append(
            f"  凭单 {v['id']}: {v['status']} src={v['source_kind']}:{v['source_ref']} "
            f"device={v['device_id']} lock={v['lock_minutes']}min "
            f"区间={v['valid_from']}~{v['valid_to']} 格={v['slots_json']}"
            + (f" deny={v['deny_code']}" if v["deny_code"] else
               f" fp={v['fingerprint'][:12]}"))
    for s in d["sessions"]:
        sess = s["session"]
        locks = [e for e in s["events"] if e["event"] == "screen_locked"]
        armed = [e for e in s["events"] if e["event"] == "timer_armed"]
        failed = [e for e in s["events"] if e["event"] == "timer_capability_failed"]
        lines.append(
            f"  实际开场 session {sess['id']} ({sess['session_kind']}) "
            f"room={sess['room_id']} opened_at={sess['opened_at']} "
            f"slots={sess['slots_json']} status={sess['status']}")
        if armed:
            lines.append(f"    计时器武装: {armed[0]['at']} "
                         f"lock_minutes={armed[0]['lock_minutes']}")
        for lk in locks:
            lines.append(f"    ★ 首次/实际锁屏: {lk['id']} at={lk['at']} "
                         f"({lk['detail_json']})")
        for f in failed:
            lines.append(f"    ✗ 计时器无法履约事件: {f['id']} at={f['at']} "
                         f"{f['detail_json']}")
        if s["receipt"]:
            r = s["receipt"]
            lines.append(f"    合规回执: {r['id']} kind={r['receipt_kind']} "
                         f"hash={r['payload_hash'][:16]} at={r['issued_at']}")
        if s["acceptance"]:
            a = s["acceptance"]
            lines.append(f"    验收: {a['id']} status={a['status']} "
                         f"verdict={a['verdict']}"
                         + (f" first_lock={a['first_lock_at']}" if a["first_lock_at"]
                            else "")
                         + (f" owed={a['owed_reason']}" if a["owed_reason"] else ""))
    return "\n".join(lines)


def render_report(console: ClassroomConsole) -> str:
    meta = console.conn.execute(
        "SELECT value FROM cr_run_meta WHERE key='last_run'").fetchone()
    choice = jloads(meta["value"], {}) if meta else {}
    out = ["# 教室定时锁定验收控制台 — 复查报告",
           f"最近演练路径: {choice.get('choice', '(未运行)')}", ""]
    for cno in ("C-DEMO-1204", "C-LISTEN-1204", "C-WEST-1204"):
        out.append(render_course(console, cno))
        out.append("")
    owed = console.conn.execute(
        "SELECT id,course_no,room_id,status,verdict,owed_reason,at "
        "FROM cr_acceptance WHERE status='pending_verification' ORDER BY at"
    ).fetchall()
    out.append("欠验记录（pending_verification）:")
    for a in owed:
        out.append(f"  - {a['id']} {a['course_no']} @ {a['room_id']} "
                   f"at={a['at']} {a['verdict']}")
        out.append(f"    {a['owed_reason']}")
    blocked = console.conn.execute(
        "SELECT id,course_no,voucher_id,verdict,owed_reason FROM cr_acceptance "
        "WHERE status='blocked_no_voucher'").fetchall()
    out.append("无凭单阻断记录（blocked_no_voucher）:")
    for a in blocked:
        out.append(f"  - {a['id']} {a['course_no']} voucher={a['voucher_id']} "
                   f"{a['verdict']}")
    problems = console.consistency_checks()
    out.append("")
    out.append("一致性检查: " + ("OK" if not problems else "PROBLEMS: " + "; ".join(problems)))
    if choice.get("answer"):
        out.append("")
        out.append("结论: " + choice["answer"])
    return "\n".join(out)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run_classroom_demo(desk: Desk, choice: str = BOARD_PATH) -> dict[str, Any]:
    """Reset only classroom tables and build one full acceptance ledger."""
    console = ClassroomConsole(desk)
    console.reset_classroom()
    return build_classroom_scenario(console, choice)


def _cmd_run(args: argparse.Namespace) -> int:
    if args.seed_recovery:
        import scenarios
        rc = scenarios.run_demo(args.db)
        if rc != 0:
            return rc
    with Desk(args.db).init_schema() as desk:
        result = run_classroom_demo(desk, args.choice)
        print(f"== 教室定时锁定验收演练（路径：{args.choice}）==")
        for key, value in result["records"].items():
            print(f"  {key}: {value}")
        if result["problems"]:
            print("一致性检查发现问题：")
            for p in result["problems"]:
                print("  PROBLEM", p)
            return 1
        print("  consistency: OK")
        print("\n" + result.get("answer", ""))
    return 0


def _cmd_courses(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        if args.course:
            print(render_course(console, args.course))
        else:
            for cno in ("C-DEMO-1204", "C-LISTEN-1204", "C-WEST-1204"):
                try:
                    print(render_course(console, cno))
                    print()
                except ClassroomError:
                    pass
    return 0


def _cmd_vouchers(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        q = "SELECT * FROM cr_vouchers"
        params: list[Any] = []
        if args.course:
            q += " WHERE course_no=?"
            params.append(args.course)
        q += " ORDER BY issued_at, id"
        for v in console.conn.execute(q, params):
            print(f"{v['id']:28} {v['status']:7} {v['source_kind']}:{v['source_ref'] or '-':<12} "
                  f"room={v['room_id']:<16} slots={v['slots_json']:<10} "
                  f"lock={v['lock_minutes']:>2} {v['valid_from']}~{v['valid_to']}"
                  + (f"  [{v['deny_code']}]" if v["deny_code"] else ""))
    return 0


def _cmd_locks(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        q = """SELECT e.* FROM cr_lock_events e"""
        params: list[Any] = []
        if args.course:
            q += " WHERE e.course_no=?"
            params.append(args.course)
        q += " ORDER BY e.at, e.id"
        for e in console.conn.execute(q, params):
            print(f"{e['at']} {e['event']:<24} {e['id']:<28} "
                  f"course={e['course_no']} room={e['room_id']} "
                  f"session={e['session_id']}"
                  + (f" lock_minutes={e['lock_minutes']}" if e["lock_minutes"] else ""))
    return 0


def _cmd_receipts(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        for r in console.conn.execute("SELECT * FROM cr_receipts ORDER BY issued_at, id"):
            print(f"{r['id']:30} kind={r['receipt_kind']:<24} "
                  f"course={r['course_no']} locked_at={r['locked_at']} "
                  f"first_lock={r['first_lock_event_id']} hash={r['payload_hash'][:20]}")
    return 0


def _cmd_owed(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        rows = console.conn.execute(
            "SELECT * FROM cr_acceptance WHERE status IN ('pending_verification','blocked_no_voucher') "
            "ORDER BY at, id").fetchall()
        if not rows:
            print("(no pending-verification or blocked records)")
        for a in rows:
            print(f"{a['id']:24} {a['status']:<22} course={a['course_no']} "
                  f"room={a['room_id']} at={a['at']}")
            print(f"  verdict: {a['verdict']}")
            if a["owed_reason"]:
                print(f"  reason : {a['owed_reason']}")
    return 0


def _cmd_rooms(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        for r in console.conn.execute("SELECT * FROM cr_rooms ORDER BY id"):
            model = console.conn.execute(
                "SELECT label,scheduled_trigger,supported_minutes_json FROM cr_timer_models WHERE id=?",
                (r["timer_model_id"],)).fetchone()
            print(f"{r['id']:<18} kind={r['kind']:<5} max_lock<={r['max_lock_minutes']}min "
                  f"timer={r['timer_model_id']} ({model['label']}, "
                  f"trigger={bool(model['scheduled_trigger'])}, "
                  f"supports={model['supported_minutes_json']})")
            print(f"  {r['label']}")
            if r["same_params_as"]:
                print(f"  与 {r['same_params_as']} 参数相同")
            if r["real_machine_available_from"]:
                print(f"  实机归还: {r['real_machine_available_from']}（第7格）")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        console = ClassroomConsole(desk)
        print(render_report(console))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    with Desk(args.db).init_schema() as desk:
        desk_problems = desk.verify()
        console = ClassroomConsole(desk)
        cr_problems = console.consistency_checks()
        ok = True
        if desk_problems:
            ok = False
            for p in desk_problems:
                print("DESK PROBLEM", p)
        if cr_problems:
            ok = False
            for p in cr_problems:
                print("CLASSROOM PROBLEM", p)
        if ok:
            print("OK  recovery counter and classroom acceptance ledger are consistent")
        return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="classroom",
        description="教室定时锁定验收控制台：配置凭单 -> 模拟计时器 -> 实际锁屏 -> 合规回执")
    p.add_argument("--db", default=str(DEFAULT_DB), help="柜台 SQLite 路径（默认 data/desk.db）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("run", help="重建教室验收台账并跑选定验证路径")
    sp.add_argument("--choice", choices=[BOARD_PATH, REAL_PATH], default=BOARD_PATH,
                    help="board=联调板提前验证（默认，保第7格演示、听力改期）；"
                         "real=目标室实机验证（听力第5/6格真开课、演示改第9格）")
    sp.add_argument("--seed-recovery", action="store_true",
                    help="先重置并重建恢复柜台全部演练数据（./desk demo）")
    sp.set_defaults(func=_cmd_run)

    sp = sub.add_parser("courses", help="按课号查排课变更/实际开场/首次锁屏/回执/验收")
    sp.add_argument("course", nargs="?", help="课号，如 C-DEMO-1204 / C-LISTEN-1204 / C-WEST-1204")
    sp.set_defaults(func=_cmd_courses)

    sp = sub.add_parser("vouchers", help="列出配置凭单（含拒绝留痕）")
    sp.add_argument("--course")
    sp.set_defaults(func=_cmd_vouchers)

    sp = sub.add_parser("locks", help="列出全部锁屏/计时事件")
    sp.add_argument("--course")
    sp.set_defaults(func=_cmd_locks)

    sp = sub.add_parser("receipts", help="列出合规回执")
    sp.set_defaults(func=_cmd_receipts)

    sp = sub.add_parser("owed", help="列出欠验/无凭单阻断记录")
    sp.set_defaults(func=_cmd_owed)

    sp = sub.add_parser("rooms", help="列出教室、实装计时器与场地最低保护要求")
    sp.set_defaults(func=_cmd_rooms)

    sp = sub.add_parser("report", help="打印完整复查报告")
    sp.set_defaults(func=_cmd_report)

    sp = sub.add_parser("verify", help="校验恢复柜台与教室验收台账一致性")
    sp.set_defaults(func=_cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ClassroomError as exc:
        print(f"ERROR  {exc}", file=sys.stderr)
        return 2
    except DeskError as exc:
        print(f"ERROR  {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"DATABASE ERROR: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

