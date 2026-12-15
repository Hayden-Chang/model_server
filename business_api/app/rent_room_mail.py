"""Durable rental alerts. Only the background worker contacts WeChat and SMTP."""
import asyncio
import hashlib
import json
import logging
import smtplib
import ssl
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate


MAILBOX = "haichao_em@163.com"
TITLES = {"paid": "新增付款用户", "unpaid": "下单满 5 分钟仍未付款", "feedback": "新的用户反馈"}
PRODUCTS = {
    "room_member_week": "周会员", "room_member_year": "年会员", "room_member_lifetime": "永久会员",
    "room_capacity_10": "房源包", "house-capacity-10": "房源包",
}
POLL_SECONDS = 5
UNPAID_SECONDS = 5 * 60
LEASE_SECONDS = 5 * 60
logger = logging.getLogger(__name__)


def local_time(timestamp):
    return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def build_message(job, record):
    kind = job["kind"]
    message = EmailMessage()
    message["From"] = message["To"] = MAILBOX
    message["Subject"] = "[看房搭子] " + TITLES[kind]
    message["Date"] = formatdate()
    digest = hashlib.sha256(f"{kind}:{job['event_key']}".encode()).hexdigest()
    message["Message-ID"] = f"<rent-room-{digest}@163.com>"
    if kind == "feedback":
        data = json.loads(record["body"])
        lines = [f"提交时间（北京时间）  {local_time(record['created'])}"]
        for key, label in (("ease", "使用体验"), ("checklist", "清单设计"), ("functionality", "功能状态")):
            if data.get(key):
                lines.append(f"{label}  {data[key]}")
        lines.extend(["", data["message"].strip()])
    else:
        product = PRODUCTS.get(record["product_id"], record["product_id"])
        price = record["price"]
        lines = [f"用户  {record['account'][:12]}", f"商品  {product}",
                 f"金额  ¥{price // 100}.{price % 100:02d}", f"订单尾号  {record['id'][-8:]}",
                 f"下单时间（北京时间）  {local_time(record['created'])}"]
        if kind == "paid":
            lines.append(f"确认付款时间（北京时间）  {local_time(job['created'])}")
    message.set_content("\n".join(lines))
    return message


def send_message(message, auth_code, before_send=None):
    smtp = smtplib.SMTP_SSL("smtp.163.com", 465, timeout=10, context=ssl.create_default_context())
    try:
        smtp.login(MAILBOX, auth_code.get_secret_value())
        if before_send:
            before_send()
        smtp.send_message(message, from_addr=MAILBOX, to_addrs=[MAILBOX])
    finally:
        # A failure closing the connection after DATA acceptance must not cause a retry.
        with suppress(OSError):
            smtp.close()


class MailOutbox:
    def __init__(self, ledger):
        self.db, self.lock = ledger.db, ledger.lock
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS rr_mail_outbox (
                    kind TEXT NOT NULL, event_key TEXT NOT NULL, source_id TEXT NOT NULL,
                    created INTEGER NOT NULL, due INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(kind, event_key)
                );
                CREATE INDEX IF NOT EXISTS rr_mail_due ON rr_mail_outbox(due) WHERE due IS NOT NULL;
            """)

    def enqueue(self, kind, key, source, created, *, body=None):
        """Called inside the originating ledger transaction. Keep only references."""
        if kind == "feedback":
            if not json.loads(body).get("message", "").strip():
                return
        elif self.db.execute("""
            SELECT 1 FROM rr_orders WHERE account=? AND id!=?
              AND (state IN ('paid','refunded') OR wx_id IS NOT NULL) LIMIT 1
        """, (key, source)).fetchone():
            # Returning customers, including those who paid before alerts were enabled.
            return
        due = created + UNPAID_SECONDS if kind == "unpaid" else created
        self.db.execute("""
            INSERT OR IGNORE INTO rr_mail_outbox(kind,event_key,source_id,created,due)
            VALUES (?,?,?,?,?)
        """, (kind, key, source, created, due))

    def claim(self, now):
        # Lease one job atomically across processes. Never keep a transaction open over I/O.
        with self.lock, self.db:
            if not self.db.execute("SELECT 1 FROM rr_mail_outbox WHERE due<=? LIMIT 1", (now,)).fetchone():
                return None
            return self.db.execute("""
                UPDATE rr_mail_outbox SET due=?, attempts=attempts+1
                WHERE rowid=(SELECT rowid FROM rr_mail_outbox WHERE due<=? ORDER BY due,rowid LIMIT 1)
                RETURNING *
            """, (now + LEASE_SECONDS, now)).fetchone()

    def finish(self, job, due=None):
        # NULL due retains the deduplication key across restarts and repeat purchases.
        with self.lock, self.db:
            self.db.execute("""
                UPDATE rr_mail_outbox SET due=?
                WHERE kind=? AND event_key=? AND due=? AND attempts=?
            """, (due, job["kind"], job["event_key"], job["due"], job["attempts"]))

    def open_orders(self, job):
        with self.lock:
            rows = self.db.execute("""
                SELECT id,account,openid,state,wx_id,created,product_id,price
                FROM rr_orders WHERE account=? AND state!='closed'
                  AND (created>=? OR state IN ('paid','refunded') OR wx_id IS NOT NULL)
                ORDER BY created,rowid
            """, (job["event_key"], job["created"])).fetchall()
        if any(row["state"] != "unpaid" or row["wx_id"] for row in rows):
            return []
        return rows

    async def send_unpaid(self, job, settings, wechat, now):
        """Return the next due time if a newer checkout replaced a closed one."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            orders = self.open_orders(job)
            if not orders:
                # No notice went out. A later checkout after a closed order can qualify.
                self.db.execute("DELETE FROM rr_mail_outbox WHERE kind='unpaid' AND event_key=? AND due=?",
                                (job["event_key"], job["due"]))
                return
        due = orders[0]["created"] + UNPAID_SECONDS
        if due > now:
            return due
        if not settings.payment_configured:
            raise ValueError("Cannot check payment")
        # A new row and a failed query can both look unpaid locally. Recheck all
        # attempts without delivering goods or taking an interactive checkout lock.
        async with asyncio.timeout(15):
            for order in orders:
                result = await wechat.query(order)
                if (result.get("order_id") != order["id"] or type(result.get("order_type")) is not int
                        or result["order_type"] not in (0, 7) or type(result.get("status")) is not int
                        or result["status"] not in (0, 1)):
                    raise ValueError("Unconfirmed payment state")

        def still_unpaid():
            if self.open_orders(job) != orders:
                raise ValueError("Order state changed")

        # A payment can complete while we are querying WeChat or logging in to SMTP.
        still_unpaid()
        message = build_message(job, orders[0])
        await asyncio.to_thread(send_message, message, settings.smtp_auth_code, still_unpaid)

    async def process_one(self, settings, wechat):
        now = int(time.time())
        job = self.claim(now)
        if not job:
            return False
        due = None
        try:
            if job["kind"] == "unpaid":
                due = await self.send_unpaid(job, settings, wechat, now)
            else:
                with self.lock:
                    query = ("SELECT * FROM rr_feedback WHERE request_id=?" if job["kind"] == "feedback"
                             else "SELECT * FROM rr_orders WHERE id=?")
                    record = self.db.execute(query, (job["source_id"],)).fetchone()
                if record:
                    message = build_message(job, record)
                    await asyncio.to_thread(send_message, message, settings.smtp_auth_code)
        except Exception:
            # Never log SMTP errors, credentials, upstream responses or feedback.
            logger.warning("Rent-room %s email deferred, attempt %d", job["kind"], job["attempts"])
            delay = min(3600, 30 * 2 ** min(job["attempts"] - 1, 7))
            due = int(time.time()) + delay
        self.finish(job, due)
        return True

    async def run(self, settings, wechat, stop):
        while not stop.is_set():
            try:
                if await self.process_one(settings, wechat):
                    # Discarding a backlog of already-paid reminders may involve no I/O awaits.
                    await asyncio.sleep(0)
                    continue
            except Exception:
                logger.warning("Rent-room email queue unavailable, will retry")
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
