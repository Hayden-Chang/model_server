import json
import time

import pytest
from fastapi.testclient import TestClient

from app.rent_room_main import create_app
from app.rent_room_store import RentRoomStore
from test_rent_room_capacity import FakeWeChat, checkout, login, query, settings, notify_refund
from test_rent_room_credits import V3, migration, operation
from test_rent_room_membership import payment


BASE = "/api/rent-room"
CHANNEL = "a9" * 16
PREVIEW = BASE + "/preview/" + CHANNEL
WEEK = "room_member_week"


def configure(path, account=None, **overrides):
    path.write_text(json.dumps({"channel": CHANNEL, "starts": int(time.time()) - 5, "expires": int(time.time()) + 900,
                                "account": account, "expected_fen": 600, **overrides}))


def sign_in(client, user="A"):
    result = client.post(PREVIEW + "/session", json={"code": user}, headers=V3)
    assert result.status_code == 200
    return {**V3, "Authorization": "Bearer " + result.json()["token"]}, result.json()["account"]


def order(client, headers, product=WEEK, key="preview-0001"):
    return client.post(PREVIEW + "/orders", headers=headers,
                       json={"requestId": key, "productId": product, "platform": "android"})


@pytest.fixture
def trial(tmp_path, settings):
    path = tmp_path / "preview.json"
    configure(path)
    settings = settings.model_copy(update={"membership_preview_path": str(path)})
    ledger, provider = RentRoomStore(":memory:"), FakeWeChat(settings)
    with TestClient(create_app(settings, store=ledger, provider=provider)) as client:
        normal = {**login(client), **V3}
        migration(client, normal, 0)
        old = checkout(client, normal).json()
        provider.remote[old["orderId"]] = {"status": 2}
        assert query(client, normal).json()["credits"]["remaining"] == 11
        yield client, ledger, provider, path, normal


def test_single_reviewed_account_only_and_no_legacy_wallet_changes(trial):
    client, ledger, provider, path, normal = trial
    before = client.get(BASE + "/catalog", headers=V3).json()
    assert before["product"]["id"] == "room_capacity_10"
    tester, account = sign_in(client)
    other, _ = sign_in(client, "B")
    assert not client.get(PREVIEW + "/catalog", headers=V3).json()["available"]
    assert order(client, tester).status_code == 403
    assert order(client, other).status_code == 403
    assert ledger.db.execute("SELECT count(*) FROM rr_credit_wallets").fetchone()[0] == 1
    configure(path, account)
    assert order(client, other).status_code == 403
    assert client.post(PREVIEW + "/session", headers=V3, json={"code": "B"}).status_code == 403
    assert order(client, normal).status_code == 401
    assert checkout(client, tester).status_code == 401
    assert checkout(client, normal, productId=WEEK).status_code == 409
    assert client.post(PREVIEW + "/credits/migrate", headers=tester, json={"active": 0}).status_code == 404
    assert client.post(PREVIEW + "/credits/operations", headers=tester, json={}).status_code == 404
    assert client.get(PREVIEW + "/wechat/notify").status_code == 404
    for product in ("room_member_lifetime", "room_member_year", "room_capacity_10"):
        assert order(client, tester, product).status_code == 403
    assert [item["price"] for item in client.get(PREVIEW + "/catalog", headers=V3).json()["plans"]] == [600, 2400, 4800]
    assert client.get(BASE + "/catalog", headers=V3).json() == before
    assert ledger.db.execute("SELECT count(*) FROM rr_orders").fetchone()[0] == 1
    assert checkout(client, normal, "old-request-2").status_code == 200
    assert not ledger.membership_enabled()


def test_guard_in_ledger_when_switch_off(trial):
    _, ledger, _, _, _ = trial
    with pytest.raises(ValueError, match="尚未开放"):
        ledger.create_order({"account": "example", "openid": "wx-example"}, "no-general-sale",
                            kind="membership", product_id=WEEK, membership_price=600)


def test_platform_quote_rechecked_and_operator_can_revoke_during_lookup(trial):
    client, ledger, provider, path, _ = trial
    tester, account = sign_in(client)
    configure(path, account)
    provider.prices[WEEK] = 650
    assert order(client, tester).status_code == 503
    configure(path, account, expected_fen=650)
    real = provider.membership_prices

    async def revoked(*, checkout=False):
        assert checkout
        configure(path)
        return await real(checkout=checkout)

    provider.membership_prices = revoked
    assert order(client, tester).status_code == 403
    assert ledger.db.execute("SELECT count(*) FROM rr_orders").fetchone()[0] == 1


def test_verified_week_survives_closing_preview_and_rollout_without_free_lifetime(trial):
    client, ledger, provider, path, normal = trial
    tester, account = sign_in(client)
    configure(path, account, expected_fen=680)
    provider.prices[WEEK] = 680
    paid = order(client, tester).json()
    assert order(client, tester).json()["orderId"] == paid["orderId"]
    assert order(client, tester, key="another-request").status_code == 409
    signed = json.loads(paid["payment"]["signData"])
    assert (signed["env"], signed["goodsPrice"], signed["productId"]) == (0, 680, WEEK)
    assert paid["credits"]["remaining"] == 11
    check = "/orders/request/preview-0001"
    assert client.post(PREVIEW + check + "/diagnostics", headers={"Authorization": tester["Authorization"]},
                       json={"eventId": "preview-start", "stage": "native_start"}).status_code == 200
    assert client.get(PREVIEW + check, headers=tester).json()["status"] == "unpaid"
    paid_at = int(time.time()) - 10
    payment(paid, provider, paid_at)
    credits = client.get(PREVIEW + check, headers=tester).json()["credits"]
    assert credits["unlimited"] and credits["membership"] == {"plan": "week", "expiresAt": paid_at + 604800}
    assert order(client, tester, key="repeat-order").status_code == 409
    assert not ledger.membership_enabled()
    path.unlink()
    assert order(client, tester).status_code == 404
    assert client.get(BASE + "/entitlements", headers=normal).json()["credits"] == credits
    ledger.enable_memberships()
    assert ledger.membership(account) == credits["membership"]
    assert ledger.membership(account)["plan"] == "week"


def test_preview_disabled_invalid_expired_wrong_channel_or_global_activation(trial):
    client, ledger, _, path, _ = trial
    assert client.get(PREVIEW + "/catalog").status_code == 404
    assert client.get(PREVIEW.replace(CHANNEL, "f" * 32) + "/catalog", headers=V3).status_code == 404
    for override in ({"expires": 1}, {"starts": int(time.time()) + 500}, {"expires": int(time.time()) + 90000},
                     {"account": "*"}, {"expected_fen": True}, {"channel": "test"}):
        configure(path, **override)
        assert client.get(PREVIEW + "/catalog", headers=V3).status_code == 404
    path.write_text("{")
    assert client.get(PREVIEW + "/catalog", headers=V3).status_code == 404
    assert client.get(BASE + "/catalog", headers=V3).json()["product"]["price"] == 199
    configure(path)
    ledger.enable_memberships()
    assert client.get(PREVIEW + "/catalog", headers=V3).status_code == 404


def test_default_service_does_not_register_preview(settings):
    with TestClient(create_app(settings, provider=FakeWeChat(settings))) as client:
        assert client.get(PREVIEW + "/catalog", headers=V3).status_code == 404
        assert client.post(PREVIEW + "/session", headers=V3, json={"code": "A"}).status_code == 404


def test_no_preview_migration_or_unknown_device_checkout(trial):
    client, ledger, _, path, _ = trial
    tester, account = sign_in(client, "C")
    configure(path, account)
    assert order(client, tester).status_code == 409
    assert client.post(PREVIEW + "/orders", headers=tester,
                       json={"requestId": "request-123", "productId": WEEK}).status_code == 403
    assert not ledger.db.execute("SELECT 1 FROM rr_credit_wallets WHERE account=?", (account,)).fetchone()


def test_preview_week_never_spends_previously_purchased_points(trial, settings):
    client, ledger, provider, path, normal = trial
    tester, account = sign_in(client)
    configure(path, account)
    paid = order(client, tester).json()
    payment(paid, provider, int(time.time()) - 1)
    assert client.get(PREVIEW + "/orders/request/preview-0001", headers=tester).json()["credits"]["unlimited"]
    for action in ["reserve", "commit"]:
        assert operation(client, normal, action).json()["credits"]["unlimited"]
    assert notify_refund(client, settings, paid["orderId"], RefundFee=600).status_code == 200
    assert client.get(BASE + "/entitlements", headers=normal).json()["credits"]["remaining"] == 11
    assert operation(client, normal, "reserve", "regular-creation-1").json()["credits"]["remaining"] == 10
    assert not ledger.membership_enabled()
