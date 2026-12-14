import json
import time

import pytest
from fastapi.testclient import TestClient

from app.rent_room_credits import CreditWallets
from app.rent_room_main import create_app
from app.rent_room_product import MEMBERSHIPS
from app.rent_room_store import RentRoomStore
from test_rent_room_capacity import FakeWeChat, checkout, login, notify_refund, query, settings
from test_rent_room_credits import V3, migration, operation


@pytest.fixture
def sale(settings):
    enabled = settings.model_copy(update={"membership_enabled": True})
    ledger = RentRoomStore(":memory:")
    provider = FakeWeChat(enabled)
    with TestClient(create_app(enabled, store=ledger, provider=provider)) as client:
        headers = {**login(client), **V3}
        yield client, headers, ledger, provider


def payment(order, provider, paid_at):
    signed = json.loads(order["payment"]["signData"])
    provider.remote[order["orderId"]] = {
        "status": 2, "paid_fee": signed["goodsPrice"], "order_fee": signed["goodsPrice"], "paid_time": paid_at}


def test_membership_catalog_and_free_credits(sale):
    client, headers, ledger, provider = sale
    catalog = client.get("/api/rent-room/catalog", headers=V3).json()
    assert "product" not in catalog
    assert [plan["price"] for plan in catalog["plans"]] == [600, 2400, 4800]
    assert catalog["capacity"]["freeLimit"] == 2
    assert not client.get("/api/rent-room/catalog").json()["available"]
    assert checkout(client, headers, productId="room_member_week").status_code == 409
    assert migration(client, headers, 0).json()["credits"]["remaining"] == 2
    assert checkout(client, headers).status_code == 409
    assert checkout(client, headers, productId="room_member_week", price=1).status_code == 422
    assert checkout(client, headers, productId="room_member_week", platform="ios").status_code == 503
    for index in range(2):
        key = f"free-reservation-{index}"
        assert operation(client, headers, "reserve", key).json()["credits"]["remaining"] == 1 - index
        assert operation(client, headers, "commit", key).status_code == 200
    assert operation(client, headers, "reserve").status_code == 409
    assert migration(client, headers, 0).json()["credits"]["remaining"] == 0
    assert not provider.queries
    assert not ledger.orders()


@pytest.mark.parametrize("product_id", MEMBERSHIPS)
def test_verified_purchase_unlimited_expiry_and_refund(sale, product_id, settings):
    client, headers, ledger, provider = sale
    assert migration(client, headers, 0).json()["credits"]["remaining"] == 2
    product = {**MEMBERSHIPS[product_id], "price": provider.prices[product_id]}
    order = checkout(client, headers, productId=product_id).json()
    assert order["credits"]["remaining"] == 2
    assert checkout(client, headers, productId=product_id).json()["orderId"] == order["orderId"]
    other = next(key for key in MEMBERSHIPS if key != product_id)
    assert checkout(client, headers, productId=other).status_code == 409
    signed = json.loads(order["payment"]["signData"])
    assert signed["productId"] == product_id and signed["goodsPrice"] == product["price"]
    paid_at = int(time.time()) - 60
    payment(order, provider, paid_at)
    credits = query(client, headers).json()["credits"]
    assert credits["unlimited"] and credits["freeRemaining"] == credits["remaining"] == 0
    assert credits["membership"]["plan"] == product["plan"]
    assert query(client, headers).json()["credits"] == credits
    assert checkout(client, headers, "another-order", productId=product_id).status_code == 409
    for index in range(12):
        key = f"membership-create-{index}"
        assert operation(client, headers, "reserve", key).json()["credits"] == credits
        assert operation(client, headers, "commit", key).json()["credits"] == credits
    if product["days"]:
        assert credits["membership"]["expiresAt"] == paid_at + product["days"] * 86400
    else:
        assert "expiresAt" not in credits["membership"]
    assert ledger.packs(ledger.by_id(order["orderId"])["account"]) == 0
    assert notify_refund(client, settings, order["orderId"], RefundFee=product["price"]).status_code == 200
    after = query(client, headers).json()["credits"]
    assert not after["unlimited"] and after["remaining"] == 0
    assert operation(client, headers, "reserve").status_code == 409
    assert migration(client, login(client, "B"), 0).json()["credits"]["remaining"] == 2


def test_checkout_rechecks_platform_price_and_keeps_existing_payment_receipt(sale):
    client, headers, ledger, provider = sale
    migration(client, headers, 0)
    sku = "room_member_year"
    provider.prices = {sku: 1923}
    catalog = client.get("/api/rent-room/catalog", headers=V3).json()
    assert catalog["plans"] == [{"id": sku, "price": 1923, "days": 365, "plan": "year"}]
    assert checkout(client, headers, productId="room_member_week").status_code == 503
    provider.prices[sku] = 2014
    order = checkout(client, headers, productId=sku).json()
    assert json.loads(order["payment"]["signData"])["goodsPrice"] == 2014
    provider.prices[sku] = 2801
    assert checkout(client, headers, productId=sku).status_code == 409
    assert ledger.by_id(order["orderId"])["price"] == 2014
    provider.prices.clear()
    assert not client.get("/api/rent-room/catalog", headers=V3).json()["available"]
    assert checkout(client, headers, "other-request", productId=sku).status_code == 503
    payment(order, provider, int(time.time()))
    assert query(client, headers).json()["credits"]["unlimited"]


@pytest.mark.parametrize("invalid", [None, 0, -1, True, 0.5, "900", 2 ** 31])
def test_invalid_price_cannot_create_a_payment(sale, invalid):
    client, headers, ledger, provider = sale
    migration(client, headers, 0)
    provider.prices = {"room_member_week": invalid}
    catalog = client.get("/api/rent-room/catalog", headers=V3).json()
    assert not catalog["available"] and catalog["plans"] == []
    assert checkout(client, headers, productId="room_member_week").status_code == 503
    assert not ledger.orders()


def test_expiry_without_any_usage_retires_unused_grant_and_allows_repurchase(sale, monkeypatch):
    client, headers, ledger, provider = sale
    migration(client, headers, 0)
    order = checkout(client, headers, productId="room_member_week").json()
    paid_at = int(time.time()) - 7 * 86400 + 60
    payment(order, provider, paid_at)
    assert query(client, headers).json()["credits"]["unlimited"]
    account = ledger.by_id(order["orderId"])["account"]
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: paid_at + 7 * 86400)
        denied = operation(client, headers, "reserve")
        assert denied.status_code == 409
        assert denied.json()["detail"] == {"code": "HOUSE_CAPACITY", "message": "房源点数不足，请先开通会员"}
        expired = migration(client, headers, 0).json()["credits"]
        assert expired == {"version": 1, "migrated": True, "remaining": 0, "freeRemaining": 0,
                           "membership": {"plan": "expired"}, "unlimited": False}
        assert CreditWallets(ledger).snapshot(account) == expired
        assert checkout(client, headers, "renew-order", productId="room_member_year").status_code == 200


@pytest.mark.parametrize("bad", [{"paid_time": None}, {"paid_time": True}, {"paid_time": 0},
                                  {"paid_fee": 199}, {"env_type": 2}, {"wx_order_id": ""}])
def test_invalid_confirmation_never_removes_free_points(sale, bad):
    client, headers, ledger, provider = sale
    migration(client, headers, 0)
    order = checkout(client, headers, productId="room_member_week").json()
    payment(order, provider, int(time.time()))
    provider.remote[order["orderId"]].update(bad)
    assert query(client, headers).status_code == 503
    assert ledger.by_id(order["orderId"])["state"] == "unpaid"
    assert migration(client, headers, 0).json()["credits"]["remaining"] == 2


def test_grandfathering_uses_verified_orders_not_unused_balance_and_survives_restart(tmp_path):
    path = str(tmp_path / "members.sqlite3")
    ledger = RentRoomStore(path)
    wallets = CreditWallets(ledger)
    for account in ("capacity", "credits", "unpaid", "refunded", "closed"):
        session = {"account": account, "openid": "wx-" + account}
        order = ledger.create_order(session, "order-legacy", kind="credits" if account == "credits" else "capacity")
        if account not in ("unpaid", "closed"):
            ledger.apply(order["id"], "paid", "wx-id-" + account)
        if account in ("refunded", "closed"):
            ledger.apply(order["id"], account)
        wallets.migrate(account, 0, 2)
    for index in range(12):
        wallets.operate("credits", f"spent-before-switch-{index}", "reserve")
        wallets.operate("credits", f"spent-before-switch-{index}", "commit")
    assert wallets.snapshot("credits")["remaining"] == 0
    ledger.enable_memberships()
    ledger.enable_memberships()
    ledger.close()
    ledger = RentRoomStore(path)
    try:
        wallets = CreditWallets(ledger)
        for account in ("capacity", "credits"):
            assert wallets.snapshot(account)["membership"] == {"plan": "lifetime", "legacy": True}
            assert wallets.operate(account, "new-unlimited-home", "reserve")["credits"]["unlimited"]
        for account in ("unpaid", "refunded", "closed"):
            assert wallets.snapshot(account)["remaining"] == 2
        with pytest.raises(ValueError):
            ledger.create_order({"account": "free", "openid": "wx-free"}, "cheap-after-switch")
        delayed = ledger.order("unpaid", "order-legacy")
        ledger.apply(delayed["id"], "paid", "wx-delayed")
        assert wallets.snapshot("unpaid")["unlimited"]
        ledger.apply(delayed["id"], "refunded")
        assert not wallets.snapshot("unpaid").get("unlimited")
    finally:
        ledger.close()


def test_rechecking_cannot_shift_expiry_or_resell_packs_after_switch_off(settings, tmp_path):
    path = str(tmp_path / "persisted.sqlite3")
    provider = FakeWeChat(settings)
    enabled = settings.model_copy(update={"membership_enabled": True})
    with TestClient(create_app(enabled, store=RentRoomStore(path), provider=provider)) as client:
        headers = {**login(client), **V3}
        migration(client, headers, 0)
        order = checkout(client, headers, productId="room_member_year").json()
        paid_at = int(time.time()) - 10
        payment(order, provider, paid_at)
        confirmed = query(client, headers).json()["credits"]
        payment(order, provider, paid_at + 1)
        assert query(client, headers).status_code == 503
    with TestClient(create_app(settings, store=RentRoomStore(path), provider=FakeWeChat(settings))) as client:
        headers = {**login(client), **V3}
        assert not client.get("/api/rent-room/catalog", headers=V3).json()["available"]
        assert client.get("/api/rent-room/entitlements", headers=headers).json()["credits"] == confirmed
        assert checkout(client, headers).status_code == 409
        assert checkout(client, headers, productId="room_member_week").status_code == 409
