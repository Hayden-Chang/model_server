import hashlib
import logging
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from .rent_room_product import FREE_CREDITS, MEMBERSHIPS, PRODUCT, valid_price


class RentRoomStore:
    """Independent ledger: no house content or TimeFragment principals live here."""

    def __init__(self, path: str):
        if path != ":memory:":
            file = Path(path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch(mode=0o600, exist_ok=True)
            file.chmod(0o600)
        self.lock = threading.RLock()
        self.mail = None
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS rr_sessions (
                token_hash TEXT PRIMARY KEY, account TEXT NOT NULL,
                openid TEXT NOT NULL, session_key TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rr_session_providers (
                token_hash TEXT PRIMARY KEY, provider TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rr_orders (
                id TEXT PRIMARY KEY, account TEXT NOT NULL, openid TEXT NOT NULL,
                request_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'unpaid',
                wx_id TEXT UNIQUE, created INTEGER NOT NULL, last_checked INTEGER NOT NULL DEFAULT 0,
                UNIQUE(account, request_id)
            );
            CREATE INDEX IF NOT EXISTS rr_order_account ON rr_orders(account);
            CREATE TABLE IF NOT EXISTS rr_refunds (
                id TEXT PRIMARY KEY, wx_id TEXT UNIQUE NOT NULL, order_id TEXT NOT NULL,
                fee INTEGER NOT NULL, ret_code INTEGER NOT NULL, created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rr_feedback (
                request_id TEXT PRIMARY KEY, body TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rr_payment_events (
                order_id TEXT NOT NULL, event_id TEXT NOT NULL, created INTEGER NOT NULL,
                detail TEXT NOT NULL, PRIMARY KEY(order_id,event_id)
            );
            CREATE INDEX IF NOT EXISTS rr_payment_event_created ON rr_payment_events(created);
        """)
        # Rows from the previous catalog retain their original 190-fen contract.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(rr_orders)")}
        for name, definition in (("product_id", "TEXT NOT NULL DEFAULT 'house-capacity-10'"),
                                 ("price", "INTEGER NOT NULL DEFAULT 190"),
                                 ("pack_size", "INTEGER NOT NULL DEFAULT 10"),
                                 ("entitlement_kind", "TEXT NOT NULL DEFAULT 'capacity'"),
                                 ("paid_at", "INTEGER")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE rr_orders ADD COLUMN {name} {definition}")
        self.db.commit()

    def close(self):
        self.db.close()

    def _queue_mail(self, kind, key, source, created, *, body=None):
        # Only local inserts in the existing write transaction. Mail is optional.
        if self.mail is not None:
            try:
                self.mail.enqueue(kind, key, source, created, body=body)
            except Exception:
                logging.getLogger(__name__).warning("Could not queue rent-room email")

    def prune_payment_events(self):
        with self.lock, self.db:
            self.db.execute("DELETE FROM rr_payment_events WHERE created<?", (int(time.time()) - 30 * 86400,))

    def save_payment_event(self, order_id, event_id, detail):
        self.prune_payment_events()
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM rr_payment_events WHERE order_id=? AND event_id=?", (order_id, event_id)).fetchone():
                return False
            if self.db.execute("SELECT count(*) FROM rr_payment_events WHERE order_id=?", (order_id,)).fetchone()[0] >= 60:
                raise ValueError("Payment diagnostic limit reached")
            self.db.execute("INSERT INTO rr_payment_events VALUES (?,?,?,?)", (order_id, event_id, int(time.time()), detail))
            return True

    def save_feedback(self, request_id, body):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute("SELECT body FROM rr_feedback WHERE request_id=?", (request_id,)).fetchone()
            if existing and existing["body"] != body:
                raise ValueError("Feedback idempotency conflict")
            if not existing:
                created = int(time.time())
                self.db.execute("INSERT INTO rr_feedback VALUES (?,?,?)", (request_id, body, created))
                self._queue_mail("feedback", request_id, request_id, created, body=body)
        return request_id

    def create_session(self, account, openid, encrypted_key, *, provider="wechat", preview_channel=None):
        if provider not in ("wechat", "apple"):
            raise ValueError("Unsupported session provider")
        if preview_channel:
            if provider != "wechat":
                raise ValueError("Only WeChat sessions can use the preview")
            provider = "wechat-preview:" + preview_channel
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.lock, self.db:
            self.db.execute("DELETE FROM rr_sessions WHERE expires < ?", (int(time.time()),))
            self.db.execute("DELETE FROM rr_session_providers WHERE token_hash NOT IN (SELECT token_hash FROM rr_sessions)")
            self.db.execute("INSERT INTO rr_sessions VALUES (?,?,?,?,?)", (
                token_hash, account, openid, encrypted_key, int(time.time()) + 7200))
            if provider != "wechat":
                self.db.execute("INSERT INTO rr_session_providers VALUES (?,?)", (token_hash, provider))
        return token

    def session(self, token):
        with self.lock:
            return self.db.execute("SELECT s.*,coalesce(p.provider,'wechat') AS provider FROM rr_sessions s LEFT JOIN rr_session_providers p USING(token_hash) WHERE s.token_hash=? AND expires>?", (
                hashlib.sha256(token.encode()).hexdigest(), int(time.time()))).fetchone()

    def packs(self, account):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM rr_orders WHERE account=? AND state='paid' AND entitlement_kind='capacity'", (account,)).fetchone()[0]

    def membership_enabled(self):
        with self.lock:
            # Previous releases used the presence of a view as the rollout marker.
            return bool(self.db.execute("""
                SELECT 1 FROM sqlite_master WHERE (type='table' AND name='rr_membership_rollout')
                   OR (type='view' AND name='rr_lifetime_whitelist')
            """).fetchone())

    def enable_memberships(self):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rr_membership_rollout'").fetchone():
                return
            self.db.execute("CREATE TABLE rr_membership_rollout (activated_at INTEGER NOT NULL)")
            self.db.execute("INSERT INTO rr_membership_rollout VALUES (?)", (int(time.time()),))
            self.db.execute("DROP VIEW IF EXISTS rr_lifetime_whitelist")
            # Preserve the original grant for previously paid wallets: increasing
            # it retroactively would turn spent paid credits back into free ones.
            self.db.execute("""
                UPDATE rr_credit_wallets SET free_grant=? WHERE free_grant<? AND NOT EXISTS (
                    SELECT 1 FROM rr_orders o WHERE o.account=rr_credit_wallets.account
                      AND o.entitlement_kind IN ('capacity','credits') AND o.state='paid')
            """, (FREE_CREDITS, FREE_CREDITS))

    def membership(self, account):
        with self.lock:
            orders = self.db.execute("""
                SELECT product_id, paid_at, state FROM rr_orders
                WHERE account=? AND entitlement_kind='membership' AND state IN ('paid','refunded')
                  AND coalesce(wx_id,'')!='' ORDER BY paid_at,created,rowid
            """, (account,)).fetchall()
            if not orders:
                return {"plan": "free"}
            expires = 0
            now, current = time.time(), None
            for order in orders:
                if order["state"] != "paid":
                    continue
                product = MEMBERSHIPS[order["product_id"]]
                if product["plan"] == "lifetime":
                    return {"plan": "lifetime", "legacy": False}
                expires = max(expires, order["paid_at"]) + product["days"] * 86400
                if current is None and expires > now:
                    current = product["plan"]
            if current is None:
                return {"plan": "expired"}
            return {"plan": current, "expiresAt": expires}

    def order(self, account, request_id):
        with self.lock:
            return self.db.execute("SELECT * FROM rr_orders WHERE account=? AND request_id=?", (account, request_id)).fetchone()

    def by_id(self, order_id):
        with self.lock:
            return self.db.execute("SELECT * FROM rr_orders WHERE id=?", (order_id,)).fetchone()

    def create_order(self, session, request_id, *, kind="capacity", product_id=PRODUCT["id"],
                     membership_price=None, preview_start=None):
        if kind == "membership" and product_id in MEMBERSHIPS:
            if not valid_price(membership_price):
                raise ValueError("会员价格暂不可用")
            price, size = membership_price, 0
        elif kind in ("capacity", "credits") and product_id == PRODUCT["id"]:
            price, size = PRODUCT["price"], PRODUCT["size"]
        else:
            raise ValueError("购买类型无效")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.order(session["account"], request_id)
            if kind == "membership" and preview_start is None and not self.membership_enabled():
                raise ValueError("会员尚未开放")
            if preview_start is not None:
                # One checkout per approved window, even across concurrent workers.
                other = self.db.execute("""
                    SELECT 1 FROM rr_orders WHERE account=? AND entitlement_kind='membership'
                      AND created>=? AND request_id!=?
                """, (session["account"], preview_start, request_id)).fetchone()
                if (kind != "membership" or product_id != "room_member_week" or self.membership_enabled()
                        or other or (existing and existing["created"] < preview_start)):
                    raise ValueError("本次测试已下单，请先确认支付结果")
            if kind == "membership" and (not existing or existing["state"] == "unpaid"):
                if self.membership(session["account"])["plan"] == "lifetime":
                    raise ValueError("已永久买断，请勿重复购买")
            if existing:
                if existing["product_id"] != product_id:
                    raise ValueError("该订单对应其他商品，请刷新后重试")
                if kind == "membership" and existing["state"] == "unpaid" and existing["price"] != price:
                    raise ValueError("会员价格已更新，请确认后重新购买")
                return existing
            if kind != "membership" and self.membership_enabled():
                raise ValueError("旧点数包已下架，请更新小程序")
            recent = self.db.execute("SELECT count(*) FROM rr_orders WHERE account=? AND created>?", (
                session["account"], int(time.time()) - 300)).fetchone()[0]
            if recent >= 10:
                raise ValueError("下单过于频繁，请稍后重试")
            order_id, created = secrets.token_hex(16), int(time.time())
            self.db.execute("INSERT INTO rr_orders(id,account,openid,request_id,created,product_id,price,pack_size,entitlement_kind) VALUES (?,?,?,?,?,?,?,?,?)", (
                order_id, session["account"], session["openid"], request_id, created,
                product_id, price, size, kind))
            self._queue_mail("unpaid", session["account"], order_id, created)
            return self.order(session["account"], request_id)

    def orders(self, account=None, *, limit=10):
        with self.lock:
            return self.db.execute("SELECT * FROM rr_orders WHERE (? IS NULL OR account=?) AND state NOT IN ('closed','refunded') AND last_checked<? ORDER BY last_checked, created, id LIMIT ?", (account, account, int(time.time()) - 300, limit)).fetchall()

    def checked(self, order_id, *, retry_after=300):
        with self.lock, self.db:
            self.db.execute("UPDATE rr_orders SET last_checked=? WHERE id=?", (int(time.time()) - 300 + retry_after, order_id))

    def apply(self, order_id, state, wx_id=None, *, paid_at=None):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.by_id(order_id)
            # Refunds are terminal. A delayed paid query cannot resurrect them.
            if not row or row["state"] == "refunded":
                return
            if wx_id and row["wx_id"] and wx_id != row["wx_id"]:
                raise sqlite3.IntegrityError("Verified payment identity cannot change")
            if state in ("unpaid", "pending", "closed") and row["state"] == "paid":
                self.checked(order_id)
                return
            if row["entitlement_kind"] == "membership" and state == "paid":
                if type(paid_at) is not int or not 0 < paid_at <= int(time.time()) + 60 or not wx_id:
                    raise ValueError("Missing verified payment time")
                if row["paid_at"] is not None and row["paid_at"] != paid_at:
                    raise ValueError("Verified payment time cannot change")
            self.db.execute("UPDATE rr_orders SET state=?, wx_id=coalesce(?,wx_id), paid_at=coalesce(paid_at,?), last_checked=? WHERE id=?",
                            (state, wx_id, paid_at, int(time.time()), order_id))
            if state == "paid" and row["state"] != "paid" and wx_id:
                self._queue_mail("paid", row["account"], order_id, int(time.time()))

    def refund(self, order_id, event):
        """Accept only authenticated final notifications, never a client claim."""
        def integer(value):
            if isinstance(value, bool) or not str(value).lstrip("-").isdigit():
                raise ValueError("Invalid refund number")
            return int(value)

        code = integer(event.get("RetCode"))
        fee = integer(event.get("RefundFee"))
        refund_id, wx_refund_id = event.get("MchRefundId"), event.get("WxRefundId")
        if not all(isinstance(v, str) and 1 <= len(v) <= 128 for v in (refund_id, wx_refund_id)):
            raise ValueError("Missing refund identity")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.by_id(order_id)
            if (not order or not event.get("WxOrderId") or event["WxOrderId"] != order["wx_id"]
                    or event.get("OpenId") != order["openid"] or not 0 < fee <= order["price"]):
                raise ValueError("Invalid refund payment")
            existing = self.db.execute("SELECT * FROM rr_refunds WHERE id=?", (refund_id,)).fetchone()
            if existing:
                if (existing["order_id"], existing["wx_id"], existing["fee"], existing["ret_code"]) != (order_id, wx_refund_id, fee, code):
                    raise ValueError("Conflicting refund")
                return
            refunded = self.db.execute("SELECT coalesce(sum(fee),0) FROM rr_refunds WHERE order_id=? AND ret_code=0", (order_id,)).fetchone()[0]
            if code == 0 and refunded + fee > order["price"]:
                raise ValueError("Refund exceeds payment")
            self.db.execute("INSERT INTO rr_refunds VALUES (?,?,?,?,?,?)", (refund_id, wx_refund_id, order_id, fee, code, int(time.time())))
            if code == 0 and refunded + fee == order["price"]:
                self.db.execute("UPDATE rr_orders SET state='refunded',last_checked=? WHERE id=?", (int(time.time()), order_id))
