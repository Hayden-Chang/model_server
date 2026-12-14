import asyncio
import json

import httpx
import pytest

from app.rent_room_catalog import capture_task, confirmed_prices, read_catalog, task_items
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
