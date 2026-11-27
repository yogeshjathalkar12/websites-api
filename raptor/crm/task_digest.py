"""
raptor/crm/task_digest.py: the daily email of a person's own overdue and due-today tasks (db/migrations/2026-11-29_b_task_digest.sql).

Sent from Raptor's own address by the hourly automation run, only to people who switched it on. The database decides who is due,
writes the words and marks each summary as handed out, so nobody gets two.
"""
import logging

from raptor.crm import booking_mail_router as mail

logger = logging.getLogger("task_digest")


def run(limit: int = 100) -> int:
    """Number of summaries sent. 0 when the server has no sending key (nothing is claimed) or the database part is missing."""
    if not mail.supabase or not mail._key():
        return 0
    try:
        due = mail.supabase.rpc("task_digest_claim", {"p_limit": limit}).execute().data or []
    except Exception as error:
        logger.info("task summaries did not run: %s", error)
        return 0
    sent = 0
    for item in due:
        try:
            mail.send_email(item["to"], item["subject"], item["html"], "Raptor")
            sent += 1
        except Exception as error:
            logger.warning("a task summary was not sent: %s", str(error)[:300])        # never the address or the words
            try:
                mail.supabase.rpc("task_digest_failed", {"p_user": item["user_id"]}).execute()
            except Exception:
                logger.exception("a failed task summary could not be put back")
    return sent
