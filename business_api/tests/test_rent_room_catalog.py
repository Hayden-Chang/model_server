import asyncio
import json

import httpx
import pytest

from app.rent_room_catalog import capture_online, capture_task, confirmed_prices, read_catalog, task_items
from app.rent_room_wechat import WeChatVirtualPay
from test_rent_room_capacity import settings


def upload(sku, price):
    return {"errcode": 0, "status": 3, "upload_item": [{"id": sku, "upload_status": 2, "price": price}]}


def publish(*skus):
    return {"errcode": 0, "status": 3, "publish_item": [{"id": sku, "publish_status": 2} for sku in skus]}


def test_only_uploaded_and_published_prices_reach_checkout(settings, tmp_path):
    path = tmp_path / "prices.json"
    config = settings.model_copy(update={"membership_catalog_path": str(path)})
    week, year, lifetime = "room_member_week", "room_member_year", "room_member_lifetime"
    tasks = {}
    calls = []

    def handler(request):
        if request.url.path == "/cgi-bin/token":
            return httpx.Response(200, json={"access_token": "access", "expires_in": 3600})
        assert request.url.params["access_token"] == "access"
        assert request.content == b'{"env":0}'
        assert request.url.params["pay_sig"] == provider.signature(request.url.path + "&" + request.content.decode())
        assert request.url.path in ("/xpay/query_upload_goods", "/xpay/query_publish_goods")
        calls.append(request.url.path)
        return httpx.Response(200, json=tasks[request.url.path.split("_")[1]])

    provider = WeChatVirtualPay(config, transport=httpx.MockTransport(handler))

    async def run():
        assert not await provider.membership_prices()
        for sku, price in [(week, 781), (year, 3177), (lifetime, 5410)]:
            tasks["upload"] = upload(sku, price)
            assert await capture_task(provider, "upload", [sku]) == [sku]
        tasks["publish"] = {"status": 0, "errcode": 0, "publish_item": []}
        assert not await provider.membership_prices(checkout=True)
        with pytest.raises(ValueError):
            await capture_task(provider, "publish", [week])
        tasks["publish"] = publish(week, year)
        await capture_task(provider, "publish", [week, year])
        assert await provider.membership_prices(checkout=True) == {week: 781, year: 3177}
        tasks["publish"] = publish(lifetime)
        await capture_task(provider, "publish", [lifetime])
        assert await provider.membership_prices(checkout=True) == {week: 781, year: 3177, lifetime: 5410}
        prior = len(calls)
        tasks["upload"] = upload(week, 811)
        assert (await provider.membership_prices())[week] == 781
        assert len(calls) == prior
        assert week not in await provider.membership_prices(checkout=True)
        assert len(calls) == prior + 2
        await capture_task(provider, "upload", [week])
        assert week not in await provider.membership_prices(checkout=True)
        with pytest.raises(ValueError):
            await capture_task(provider, "publish", [week])
        tasks["publish"] = publish(week)
        await capture_task(provider, "publish", [week])
        assert (await provider.membership_prices(checkout=True))[week] == 811
        tasks["upload"] = {"errcode": 268490015}
        assert await provider.membership_prices(checkout=True) == {}
        assert not await provider.membership_prices()
        tasks["upload"] = upload(week, 811)
        data = read_catalog(config)
        assert confirmed_prices(data, tasks["upload"], tasks["publish"])[year] == 3177
        for field, value in (("appId", "different"), ("offerId", "foreign"), ("env", 1)):
            path.write_text(json.dumps({**data, field: value}))
            assert not await provider.membership_prices(checkout=True)
        path.write_text("{")
        assert not await provider.membership_prices(checkout=True)
        await provider.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"status": 2}, {"errcode": 1}, {"upload_item": None}, {"upload_item": []},
    {"upload_item": [{"id": "a", "price": 123, "upload_status": 1}]},
    {"upload_item": [{"id": "a", "price": 123, "upload_status": 2}] * 2},
    {"upload_item": [{"id": "a", "price": True, "upload_status": 2}]},
])
def test_reject_invalid_goods_receipts(change):
    with pytest.raises(ValueError):
        task_items({**upload("a", 151), **change}, "upload")


def test_online_listing_needs_matching_upload_when_no_publish_job():
    sku = "room_member_week"
    receipt = upload(sku, 763)
    receipt["upload_item"][0]["name"] = "Test week"
    data = {"uploads": {sku: receipt}, "publications": {}}
    idle = {"errcode": 0, "status": 0, "publish_item": []}
    item = {"id": sku, "name": "Test week", "priceFen": 763, "publishedOn": "2026-01-01"}
    data["onlineListings"] = {sku: item}
    assert confirmed_prices(data, receipt, idle) == {sku: 763}
    assert confirmed_prices(data, receipt, publish("room_member_year")) == {sku: 763}
    assert confirmed_prices(data, upload("room_member_year", 2911), idle) == {sku: 763}
    renamed = upload(sku, 763)
    renamed["upload_item"][0]["name"] = "New offer"
    assert not confirmed_prices(data, renamed, idle)
    assert not confirmed_prices(data, upload(sku, 764), idle)
    assert not confirmed_prices({**data, "uploads": {}}, receipt, idle)
    for stale in ({"id": "other"}, {"priceFen": 762}, {"name": "Other"}, {"publishedOn": ""},
                  {"priceFen": True}, {"publishedOn": "2099-12-24"}):
        data["onlineListings"] = {sku: {**item, **stale}}
        assert not confirmed_prices(data, receipt, idle)
    data["onlineListings"] = {}
    assert not confirmed_prices(data, receipt, idle)
    data["publications"] = {sku: publish(sku)}
    assert not confirmed_prices(data, receipt, idle)
    assert confirmed_prices(data, receipt, publish(sku)) == {sku: 763}


def test_online_listing_never_overrides_a_failed_or_malformed_job():
    sku = "room_member_year"
    receipt = upload(sku, 2811)
    receipt["upload_item"][0]["name"] = "Year"
    item = {"id": sku, "name": "Year", "priceFen": 2811, "publishedOn": "2026-01-01"}
    data = {"uploads": {sku: receipt}, "publications": {}, "onlineListings": {sku: item}}
    idle = {"errcode": 0, "status": 0, "publish_item": []}
    for invalid in ({"status": 1}, {"status": 2}, {"status": 3}, {"status": False},
                    {"errcode": 1}, {"errcode": False}, {"publish_item": None},
                    {"publish_item": [{"id": sku, "publish_status": 3}]}):
        with pytest.raises(ValueError):
            confirmed_prices(data, receipt, {**idle, **invalid})
    with pytest.raises(ValueError):
        confirmed_prices(data, {**receipt, "status": 2}, idle)
    with pytest.raises(ValueError):
        task_items(idle, "publish")


def test_console_import_matches_identity_and_reupload_retires_listing(settings, tmp_path):
    path = tmp_path / "prices.json"
    config = settings.model_copy(update={"membership_catalog_path": str(path)})
    sku = "room_member_lifetime"
    receipt = upload(sku, 5146)
    receipt["upload_item"][0]["name"] = "Lifetime"
    data = read_catalog(config, initialize=True)
    data["uploads"][sku] = receipt
    path.write_text(json.dumps(data))
    item = {"id": sku, "name": "Lifetime", "priceFen": 5146, "publishedOn": "2026-01-01"}
    report = {"appId": config.app_id, "offerId": config.offer_id, "env": 0,
              "source": "线上版本", "items": [item]}
    for change in ({"appId": "wrong"}, {"offerId": "wrong"}, {"env": 1}, {"env": False},
                   {"source": "开发版本"}, {"items": [item, item]}, {"items": []},
                   {"items": [{**item, "priceFen": 5145}]}, {"items": [{**item, "id": "room_capacity_10"}]}):
        with pytest.raises(ValueError):
            capture_online(config, {**report, **change})
        assert read_catalog(config) == data
    assert capture_online(config, report) == [sku]
    saved = read_catalog(config)
    assert saved["onlineListings"] == {sku: item}
    assert not saved["publications"]
    idle = {"errcode": 0, "status": 0, "publish_item": []}

    class Provider:
        settings = config

        async def goods_task(self, kind):
            return receipt if kind == "upload" else idle

    with pytest.raises(ValueError):
        asyncio.run(capture_task(Provider(), "publish", [sku]))
    assert read_catalog(config) == saved
    asyncio.run(capture_task(Provider(), "upload", [sku]))
    assert not confirmed_prices(read_catalog(config), receipt, idle)


def test_console_checkout_rechecks_wechat_before_signing(settings, tmp_path):
    from fastapi.testclient import TestClient

    from app.rent_room_main import create_app
    from app.rent_room_store import RentRoomStore
    from test_rent_room_capacity import checkout, login
    from test_rent_room_credits import V3, migration

    path = tmp_path / "prices.json"
    config = settings.model_copy(update={"membership_enabled": True, "membership_catalog_path": str(path)})
    week, year = "room_member_week", "room_member_year"
    data = read_catalog(config, initialize=True)
    for sku, name, price in [(week, "Week", 781), (year, "Year", 3184)]:
        data["uploads"][sku] = upload(sku, price)
        data["uploads"][sku]["upload_item"][0]["name"] = name
    path.write_text(json.dumps(data))
    capture_online(config, {"appId": config.app_id, "offerId": config.offer_id, "env": 0,
                            "source": "线上版本", "items": [
                                {"id": week, "name": "Week", "priceFen": 781, "publishedOn": "2026-01-01"},
                                {"id": year, "name": "Year", "priceFen": 3184, "publishedOn": "2026-01-01"},
                            ]})
    jobs = {"upload": data["uploads"][week], "publish": {"errcode": 0, "status": 0, "publish_item": []}}

    def handler(request):
        if request.url.path == "/sns/jscode2session":
            return httpx.Response(200, json={"openid": "test", "session_key": "test"})
        if request.url.path == "/cgi-bin/token":
            return httpx.Response(200, json={"access_token": "test", "expires_in": 3600})
        assert request.url.path in ("/xpay/query_upload_goods", "/xpay/query_publish_goods")
        return httpx.Response(200, json=jobs[request.url.path.split("_")[1]])

    provider = WeChatVirtualPay(config, transport=httpx.MockTransport(handler))
    ledger = RentRoomStore(":memory:")
    with TestClient(create_app(config, store=ledger, provider=provider)) as client:
        headers = {**login(client), **V3}
        migration(client, headers, 0)
        plans = client.get("/api/rent-room/catalog", headers=V3).json()["plans"]
        assert {plan["id"]: plan["price"] for plan in plans} == {week: 781, year: 3184}
        jobs["upload"]["upload_item"][0]["price"] += 1
        assert checkout(client, headers, productId=week).status_code == 503
        assert not ledger.orders()
        order = checkout(client, headers, productId=year).json()
        signed = json.loads(order["payment"]["signData"])
        assert (signed["productId"], signed["goodsPrice"]) == (year, 3184)
