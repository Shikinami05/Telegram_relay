import sqlite3
import time
from pathlib import Path

from tg_bot import database


def check_rate_limit(
    db_path: Path,
    chat_id: int,
    limit_count: int,
    window_seconds: int,
    cooldown_seconds: int,
    now: int | None = None,
) -> tuple[bool, bool, int]:
    current_time = int(time.time()) if now is None else now
    with database.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT window_started_at, message_count, blocked_until
            FROM user_rate_limits
            WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()

        if not row:
            conn.execute(
                """
                INSERT INTO user_rate_limits (
                    chat_id, window_started_at, message_count, blocked_until
                ) VALUES (?, ?, 1, 0)
                """,
                (chat_id, current_time),
            )
            conn.commit()
            return True, False, 0

        blocked_until = int(row["blocked_until"])
        if blocked_until > current_time:
            conn.commit()
            return False, False, blocked_until - current_time

        window_started_at = int(row["window_started_at"])
        if current_time - window_started_at >= window_seconds:
            conn.execute(
                """
                UPDATE user_rate_limits
                SET window_started_at = ?, message_count = 1, blocked_until = 0
                WHERE chat_id = ?
                """,
                (current_time, chat_id),
            )
            conn.commit()
            return True, False, 0

        message_count = int(row["message_count"]) + 1
        if message_count > limit_count:
            blocked_until = current_time + cooldown_seconds
            conn.execute(
                """
                UPDATE user_rate_limits
                SET message_count = ?, blocked_until = ?, last_notified_at = ?
                WHERE chat_id = ?
                """,
                (message_count, blocked_until, current_time, chat_id),
            )
            conn.commit()
            return False, True, cooldown_seconds

        conn.execute(
            "UPDATE user_rate_limits SET message_count = ? WHERE chat_id = ?",
            (message_count, chat_id),
        )
        conn.commit()
        return True, False, 0


def is_blacklisted(db_path: Path, chat_id: int) -> bool:
    return database.fetchone(
        db_path,
        "SELECT chat_id FROM blacklists WHERE chat_id = ?",
        (chat_id,),
    ) is not None


def stop_contact_in_connection(conn: sqlite3.Connection, chat_id: int, admin_id: int) -> None:
    conn.execute("UPDATE admin_deliveries SET status='canceled', updated_at=CURRENT_TIMESTAMP "
                 "WHERE user_chat_id=? AND status IN ('pending','failed','unknown','sending')", (chat_id,))
    conn.execute("UPDATE moderation_jobs SET status='blocked',decided_by=?,updated_at=CURRENT_TIMESTAMP "
                 "WHERE chat_id=? AND status IN ('held','queued','running')", (admin_id, chat_id))
    conn.execute("UPDATE conversations SET last_read_seq=last_inbound_seq, unread_count=0 WHERE chat_id=?",
                 (chat_id,))
    conn.execute("DELETE FROM admin_states WHERE target_chat_id=?", (chat_id,))


def blacklist(
    db_path: Path,
    chat_id: int,
    admin_id: int,
    reason: str = "",
) -> bool:
    with database.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        inserted = conn.execute(
            """
            INSERT INTO blacklists (chat_id, reason, created_by)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO NOTHING
            """,
            (chat_id, reason, admin_id),
        )
        if not inserted.rowcount:
            return False
        stop_contact_in_connection(conn, chat_id, admin_id)
        conn.execute("INSERT INTO admin_audit_logs(admin_id,action,target_chat_id) VALUES(?,'blacklist_add',?)",
                     (admin_id, chat_id))
        conn.commit()
        return True


def unblacklist(db_path: Path, chat_id: int, admin_id: int | None = None) -> bool:
    with database.connect(db_path) as conn:
        removed = conn.execute("DELETE FROM blacklists WHERE chat_id = ?", (chat_id,)).rowcount
        if removed and admin_id is not None:
            conn.execute("INSERT INTO admin_audit_logs(admin_id,action,target_chat_id) VALUES(?,'blacklist_remove',?)",
                         (admin_id, chat_id))
        conn.commit()
        return bool(removed)


def list_managed_contacts(
    db_path: Path, *, blocked_only: bool, search: str, limit: int, offset: int,
) -> list[sqlite3.Row]:
    if blocked_only:
        source = ("FROM blacklists b LEFT JOIN users u ON u.chat_id=b.chat_id "
                  "LEFT JOIN conversations c ON c.chat_id=b.chat_id")
        chat_id = "b.chat_id"
        condition = "1=1"
        order = "b.created_at DESC,b.chat_id DESC"
    else:
        source = ("FROM conversations c LEFT JOIN users u ON u.chat_id=c.chat_id "
                  "LEFT JOIN blacklists b ON b.chat_id=c.chat_id")
        chat_id = "c.chat_id"
        condition = "c.archived_at IS NULL"
        order = "c.updated_at DESC,c.chat_id DESC"
    return database.fetchall(
        db_path,
        f"""SELECT {chat_id} AS chat_id, u.username, u.first_name, u.last_name,
                   COALESCE(c.unread_count, 0) AS unread_count,
                   b.chat_id IS NOT NULL AS blocked, b.created_at AS blocked_at
            {source}
            WHERE {condition} AND (?='' OR
                instr(lower(COALESCE(u.first_name,'') || ' ' || COALESCE(u.last_name,'')), lower(?))>0 OR
                instr(lower(COALESCE(u.username,'')), lower(?))>0 OR
                CAST({chat_id} AS TEXT)=?)
            ORDER BY {order} LIMIT ? OFFSET ?""",
        (search, search, search, search, limit, offset),
    )


def list_blacklist(db_path: Path, limit: int = 20) -> list[sqlite3.Row]:
    return database.fetchall(
        db_path,
        """
        SELECT chat_id, reason, created_at
        FROM blacklists
        ORDER BY created_at DESC
        LIMIT ?
        """,
        (limit,),
    )
