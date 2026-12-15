import asyncio
import json
import smtplib
import ssl
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from fastapi.testclient import TestClient

from app import rent_room_mail as mail
from app.rent_room_main import create_app
from app.rent_room_settings import RentRoomSettings
from app.rent_room_store import RentRoomStore
from app.rent_room_wechat import WeChatUnavailable
from test_rent_room_capacity import FakeWeChat, checkout, login, query, settings


ADDRESS = "haichao_em@163.com"
SESSION = {"account": "a" * 64, "openid": "sensitive-openid"}
FEEDBACK = {"requestId": "feedback-request-0001", "message": "  建议改进\nBcc: nobody@example.org  ", "ease": "一般"}


@pytest.fixture
def smtp(monkeypatch):
    client = Mock()
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=client))
    monkeypatch.setattr(mail, "POLL_SECONDS", 0.01)
    return client


@pytest.fixture
def configured(settings, smtp):
    return RentRoomSettings(**settings.model_dump(exclude={"smtp_auth_code"}), smtp_auth_code="fake-auth-code")


@pytest.fixture
def clock(monkeypatch):
    now = [int(time.time())]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def with_mail(path=":memory:"):
    ledger = RentRoomStore(path)
    ledger.mail = mail.MailOutbox(ledger)
    return ledger


def drain(ledger, settings, provider):
    async def process():
        while await ledger.mail.process_one(settings, provider):
            pass
    asyncio.run(process())


def messages(smtp):
    return [call.args[0] for call in smtp.send_message.call_args_list]


def test_mail_off_without_credentials_and_scoped_to_rental_service(monkeypatch, smtp):
    monkeypatch.setenv("RENT_ROOM_SMTP_AUTH_CODE", "")
    config = RentRoomSettings(_env_file=None)
    assert config.smtp_auth_code is None
    ledger = RentRoomStore(":memory:")
    with TestClient(create_app(config, store=ledger)) as client:
        assert client.post("/api/rent-room/feedback", json=FEEDBACK).status_code == 201
        assert ledger.mail is None
    smtplib.SMTP_SSL.assert_not_called()
    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
    key = "RENT_ROOM_SMTP_AUTH_CODE"
    assert [name for name, service in services.items() if key in service.get("environment", {})] == ["rent-room-api"]
    assert services["rent-room-api"]["environment"][key] == "${RENT_ROOM_SMTP_AUTH_CODE:-}"


def test_text_feedback_only_once_even_without_payment_and_no_header_injection(smtp):
    config = RentRoomSettings(_env_file=None, smtp_auth_code="fake-auth-code")
    assert "fake-auth-code" not in str(config)
    accepted = threading.Event()
    smtp.send_message.side_effect = lambda *args, **kwargs: accepted.set()
    with TestClient(create_app(config)) as client:
        for message in ("", " \n　", FEEDBACK["message"], FEEDBACK["message"]):
            key = FEEDBACK["requestId"] if message.strip() else "feedback-blank-" + str(len(message))
            response = client.post("/api/rent-room/feedback", json={**FEEDBACK, "requestId": key, "message": message})
            assert response.status_code == 201
        assert client.post("/api/rent-room/feedback", json={**FEEDBACK, "message": "冲突"}).status_code == 409
        assert accepted.wait(2)
    smtplib.SMTP_SSL.assert_called_once()
    connection = smtplib.SMTP_SSL.call_args
    assert connection.args == ("smtp.163.com", 465) and connection.kwargs["timeout"] == 10
    context = connection.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    smtp.login.assert_called_once_with(ADDRESS, "fake-auth-code")
    message, = messages(smtp)
    assert message["From"] == message["To"] == ADDRESS
    assert smtp.send_message.call_args.kwargs == {"from_addr": ADDRESS, "to_addrs": [ADDRESS]}
    assert not message["Bcc"] and message.get_content_type() == "text/plain"
    assert message["Subject"] == "[看房搭子] 新的用户反馈"
    assert FEEDBACK["message"].strip() in message.get_content() and "一般" in message.get_content()
    smtp.close.assert_called_once()


def test_blocked_smtp_does_not_block_requests_or_delivery_and_first_payment_only(configured, smtp):
    started, release, timed_out, done = [threading.Event() for _ in range(4)]

    def slow_smtp(message, **kwargs):
        started.set()
        if not release.wait(3):
            timed_out.set()
        if smtp.send_message.call_count == 3:
            done.set()

    smtp.send_message.side_effect = slow_smtp
    provider = FakeWeChat(configured)
    with TestClient(create_app(configured, provider=provider)) as client:
        assert client.post("/api/rent-room/feedback", json=FEEDBACK).status_code == 201
        try:
            assert started.wait(2)
            headers = login(client)
            for index in (1, 2):
                key = f"request-000{index}"
                order = checkout(client, headers, key).json()
                provider.remote[order["orderId"]] = {"status": 2}
                for _ in range(2):
                    assert query(client, headers, key).json()["packs"] == index
                assert order["orderId"] in provider.deliveries
            assert client.post("/api/rent-room/feedback", json={**FEEDBACK, "requestId": "feedback-request-0002"}).status_code == 201
            assert client.get("/health/live").status_code == 200
            assert not timed_out.is_set()
        finally:
            release.set()
        assert done.wait(2)
    first, paid, last = messages(smtp)
    assert first["Subject"] == last["Subject"] and first["Message-ID"] != last["Message-ID"]
    assert paid["Subject"] == "[看房搭子] 新增付款用户"
    assert "¥1.99" in paid.get_content() and "wx-A" not in paid.get_content()


def test_only_verified_payments_enqueue_even_if_delivery_ack_fails(configured, smtp):
    ledger, provider = RentRoomStore(":memory:"), FakeWeChat(configured)
    sent = threading.Event()
    smtp.send_message.side_effect = lambda *args, **kwargs: sent.set()

    async def fail_ack(order):
        raise WeChatUnavailable("retry delivery")

    provider.delivered = fail_ack
    with TestClient(create_app(configured, store=ledger, provider=provider)) as client:
        headers = login(client)
        order_id = checkout(client, headers).json()["orderId"]
        provider.remote[order_id] = {"status": 2, "paid_fee": 1}
        assert query(client, headers).status_code == 503
        assert not ledger.db.execute("SELECT 1 FROM rr_mail_outbox WHERE kind='paid'").fetchone()
        provider.remote[order_id] = {"status": 2}
        assert query(client, headers).status_code == 503
        assert ledger.by_id(order_id)["state"] == "paid"
        assert sent.wait(2)
        provider.remote[order_id] = {"status": 4}
        assert query(client, headers).json()["packs"] == 1
    paid, = messages(smtp)
    assert "新增付款用户" in paid["Subject"]


def test_unpaid_after_five_minutes_once_per_user_then_first_payment(clock, configured, smtp):
    ledger = with_mail()
    provider = FakeWeChat(configured)
    first = ledger.create_order(SESSION, "attempt1")
    second = ledger.create_order(SESSION, "attempt2")
    provider.remote[second["id"]] = {"status": 0, "order_type": 7}
    clock[0] += 299
    drain(ledger, configured, provider)
    assert not messages(smtp) and not provider.queries
    clock[0] += 1
    drain(ledger, configured, provider)
    assert provider.queries == [first["id"], second["id"]] and not provider.deliveries
    unpaid, = messages(smtp)
    assert "5 分钟" in unpaid["Subject"] and first["id"][-8:] in unpaid.get_content()
    assert SESSION["openid"] not in unpaid.get_content() and SESSION["account"] not in unpaid.get_content()
    assert not ledger.by_id(first["id"])["last_checked"]
    ledger.create_order(SESSION, "attempt3")
    clock[0] += 300
    drain(ledger, configured, provider)
    assert len(messages(smtp)) == 1
    ledger.apply(second["id"], "paid", "unique-platform-id")
    drain(ledger, configured, provider)
    assert "新增付款用户" in messages(smtp)[1]["Subject"]
    ledger.close()


@pytest.mark.parametrize("remote", [
    WeChatUnavailable("unverified"), {"status": 2}, {"status": 6}, {"status": 999},
    {"status": False}, {"status": 1, "order_id": "wrong"}, {"status": 1, "order_type": 9},
])
def test_unconfirmed_or_non_unpaid_checkout_does_not_trigger_mail(remote, clock, configured, smtp):
    ledger, provider = with_mail(), FakeWeChat(configured)
    ledger.create_order(SESSION, "first")
    other = ledger.create_order(SESSION, "second")
    provider.remote[other["id"]] = remote
    clock[0] += 300
    drain(ledger, configured, provider)
    assert not messages(smtp) and not provider.deliveries and not ledger.packs(SESSION["account"])
    ledger.close()


@pytest.mark.parametrize("when", ["before_due", "during_query", "during_login", "during_backoff"])
def test_payment_on_another_order_suppresses_stale_reminder(when, clock, configured, smtp):
    ledger, provider = with_mail(), FakeWeChat(configured)
    ledger.create_order(SESSION, "stale")
    purchase = ledger.create_order(SESSION, "paid")

    def pay(*args):
        ledger.apply(purchase["id"], "paid", "verified")

    if when == "before_due":
        pay()
    elif when == "during_query":
        original = provider.query

        async def competing_query(order):
            pay()
            return await original(order)

        provider.query = competing_query
    elif when == "during_login":
        smtp.login.side_effect = pay
    else:
        smtp.login.side_effect = [TimeoutError("network"), None]

    clock[0] += 300
    drain(ledger, configured, provider)
    if when == "during_backoff":
        assert not messages(smtp)
        pay()
    clock[0] += 3600
    drain(ledger, configured, provider)
    paid, = messages(smtp)
    assert "新增付款用户" in paid["Subject"] and ledger.packs(SESSION["account"]) == 1
    ledger.close()


def test_closed_order_does_not_prevent_a_later_unpaid_reminder(clock, configured, smtp):
    ledger, provider = with_mail(), FakeWeChat(configured)
    closed = ledger.create_order(SESSION, "closed")
    ledger.apply(closed["id"], "closed")
    clock[0] += 300
    drain(ledger, configured, provider)
    assert not provider.queries and not messages(smtp)
    retry = ledger.create_order(SESSION, "new")
    clock[0] += 300
    provider.remote[retry["id"]] = WeChatUnavailable("try later")
    drain(ledger, configured, provider)
    assert not messages(smtp)
    clock[0] += 30
    provider.remote[retry["id"]] = {"status": 1}
    drain(ledger, configured, provider)
    reminder, = messages(smtp)
    assert retry["id"][-8:] in reminder.get_content()
    ledger.close()


def test_newer_order_gets_its_full_five_minutes_after_first_closes(tmp_path, clock, configured, smtp):
    path = str(tmp_path / "rental.sqlite")
    ledger, provider = with_mail(path), FakeWeChat(configured)
    first = ledger.create_order(SESSION, "closed")
    clock[0] += 61
    second = ledger.create_order(SESSION, "active")
    ledger.apply(first["id"], "closed")
    ledger.close()
    ledger = with_mail(path)
    clock[0] += 239
    drain(ledger, configured, provider)
    assert not provider.queries and not messages(smtp)
    clock[0] += 61
    drain(ledger, configured, provider)
    assert provider.queries == [second["id"]]
    reminder, = messages(smtp)
    assert second["id"][-8:] in reminder.get_content()
    ledger.close()


def test_no_backfill_or_renewal_alerts_but_new_membership_notified(clock, configured, smtp):
    ledger = RentRoomStore(":memory:")
    historical = ledger.create_order(SESSION, "historical")
    ledger.apply(historical["id"], "paid", "wx-original")
    ledger.apply(historical["id"], "refunded")
    ledger.create_order({"account": "old", "openid": "old"}, "old-unpaid")
    ledger.save_feedback("old-feedback", json.dumps(FEEDBACK))
    ledger.mail = mail.MailOutbox(ledger)
    renewal = ledger.create_order(SESSION, "returning")
    ledger.apply(renewal["id"], "paid", "wx-return")
    clock[0] += 300
    drain(ledger, configured, None)
    assert not messages(smtp) and not ledger.db.execute("SELECT 1 FROM rr_mail_outbox").fetchone()
    other = {"account": "b" * 64, "openid": "new-openid"}
    order = ledger.create_order(other, "first-week", kind="membership", product_id="room_member_week",
                                membership_price=600, preview_start=clock[0])
    with pytest.raises(ValueError):
        ledger.apply(order["id"], "paid", "wx-new")
    assert ledger.mail.claim(clock[0]) is None
    ledger.apply(order["id"], "paid", "wx-new", paid_at=clock[0])
    drain(ledger, configured, None)
    paid, = messages(smtp)
    assert "周会员" in paid.get_content() and "¥6.00" in paid.get_content()
    ledger.close()


def test_backoff_survives_restart_does_not_starve_other_mail_or_log_secrets(tmp_path, clock, configured, smtp, caplog):
    path = str(tmp_path / "rental.sqlite")
    ledger = with_mail(path)
    ledger.save_feedback("first", json.dumps({"message": "private comment"}))
    ledger.save_feedback("second", json.dumps({"message": "next comment"}))
    smtp.send_message.side_effect = [smtplib.SMTPDataError(451, b"fake-auth-code"), {}, {}]
    smtp.close.side_effect = OSError("connection closed")
    drain(ledger, configured, None)
    assert len(messages(smtp)) == 2 and "next comment" in messages(smtp)[1].get_content()
    assert "deferred" in caplog.text and "private comment" not in caplog.text and "fake-auth-code" not in caplog.text
    ledger.close()
    ledger = with_mail(path)
    clock[0] += 29
    drain(ledger, configured, None)
    assert len(messages(smtp)) == 2
    clock[0] += 1
    drain(ledger, configured, None)
    first, second, retry = messages(smtp)
    assert first["Message-ID"] == retry["Message-ID"] != second["Message-ID"]
    assert "private comment" in retry.get_content()
    clock[0] += 86400
    drain(ledger, configured, None)
    assert len(messages(smtp)) == 3
    ledger.close()


def test_competing_connections_lease_and_recover_a_job_after_a_crash(tmp_path, clock):
    path = str(tmp_path / "rental.sqlite")
    first, second = with_mail(path), with_mail(path)
    first.save_feedback("one", json.dumps(FEEDBACK))
    original = first.mail.claim(clock[0])
    assert original["event_key"] == "one"
    assert second.mail.claim(clock[0] + 299) is None
    recovered = second.mail.claim(clock[0] + 300)
    assert recovered["event_key"] == "one" and recovered["attempts"] == 2
    first.mail.finish(original, clock[0])
    assert first.mail.claim(clock[0] + 301) is None
    second.mail.finish(recovered)
    assert first.mail.claim(clock[0] + 900) is None
    first.close()
    second.close()


@pytest.mark.parametrize("failure", ["startup", "enqueue", "claim"])
def test_mail_storage_failures_do_not_fail_feedback_or_payment(failure, configured, smtp, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("private exception")

    monkeypatch.setattr(mail.MailOutbox, "__init__" if failure == "startup" else failure, fail)
    provider, ledger = FakeWeChat(configured), RentRoomStore(":memory:")
    with TestClient(create_app(configured, store=ledger, provider=provider)) as client:
        assert client.post("/api/rent-room/feedback", json=FEEDBACK).status_code == 201
        assert ledger.db.execute("SELECT count(*) FROM rr_feedback").fetchone()[0] == 1
        headers = login(client)
        order_id = checkout(client, headers).json()["orderId"]
        provider.remote[order_id] = {"status": 2}
        assert query(client, headers).json()["packs"] == 1
        assert provider.deliveries == [order_id]
    assert not messages(smtp) and "private exception" not in caplog.text
