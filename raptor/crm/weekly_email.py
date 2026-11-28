"""
raptor/crm/weekly_email.py: last week's results by email on Monday (db/migrations/2026-12-02_a_weekly_report.sql).

Sent from Raptor's own address by the hourly automation run, only to people who switched it on and may see everything in their
organization. The database decides who is due, counts the figures, writes the words and marks each report as handed out.
"""
import logging

from raptor.crm import booking_mail_router as mail

logger = logging.getLogger("weekly_email")


def run(limit: int = 50) -> int:
    """Number of reports sent. 0 when the server has no sending key (nothing is claimed) or the database part is missing."""
    if not mail.supabase or not mail._key():
        return 0
    try:
        due = mail.supabase.rpc("weekly_report_claim", {"p_limit": limit}).execute().data or []
    except Exception as error:
        logger.info("weekly reports did not run: %s", str(error)[:200])
        return 0
    sent = 0
    for item in due:
        try:
            mail.send_email(item["to"], item["subject"], item["html"], "Raptor")
            sent += 1
        except Exception as error:
            logger.warning("a weekly report was not sent: %s", str(error)[:200])        # never the address or the words
            try:
                mail.supabase.rpc("weekly_report_failed", {"p_user": item["user_id"]}).execute()
            except Exception:
                logger.exception("a failed weekly report could not be put back")
    return sent
