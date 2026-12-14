import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .rent_room_product import MEMBERSHIPS, valid_price


def read_catalog(settings, *, initialize=False):
    identity = {"appId": settings.app_id, "offerId": settings.offer_id, "env": 0}
    if not settings.membership_catalog_path:
        raise ValueError("Missing WeChat catalog path")
    path = Path(settings.membership_catalog_path)
    if initialize and not path.exists():
        return {**identity, "uploads": {}, "publications": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or type(data.get("env")) is not int
            or any(data.get(key) != value for key, value in identity.items())
            or any(not isinstance(data.get(key), dict) for key in ("uploads", "publications"))):
        raise ValueError("Unexpected WeChat catalog")
    return data


def task_items(task, kind):
    if (not isinstance(task, dict) or type(task.get("errcode")) is not int or task["errcode"] != 0
            or task.get("status") != 3):
        raise ValueError("WeChat goods task not complete")
    items = task.get(kind + "_item")
    if not isinstance(items, list) or not items:
        raise ValueError("Missing WeChat goods")
    result = {}
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                or item["id"] in result or item.get(kind + "_status") != 2
                or (kind == "upload" and not valid_price(item.get("price")))):
            raise ValueError("Invalid WeChat goods")
        result[item["id"]] = item
    return result


def confirmed_prices(data, upload, publish):
    latest = task_items(upload, "upload")
    task_items(publish, "publish")
    prices = {}
    for sku in MEMBERSHIPS:
        if sku not in data["uploads"] or sku not in data["publications"]:
            continue
        uploaded = task_items(data["uploads"][sku], "upload")
        published = task_items(data["publications"][sku], "publish")
        if sku not in uploaded or sku not in published:
            continue
        price = uploaded[sku]["price"]
        if sku in latest:
            if latest[sku]["price"] != price:
                continue
            price = latest[sku]["price"]
        prices[sku] = price
    return prices


async def capture_task(provider, kind, skus):
    settings = provider.settings
    data = read_catalog(settings, initialize=kind == "upload")
    task = await provider.goods_task(kind)
    items = task_items(task, kind)
    if not skus or any(sku not in MEMBERSHIPS or sku not in items for sku in skus):
        raise ValueError("Requested membership missing from latest WeChat task")
    for sku in skus:
        if kind == "upload":
            data["uploads"][sku] = task
            data["publications"].pop(sku, None)
        elif sku in task_items(data["uploads"].get(sku), "upload"):
            data["publications"][sku] = task
        else:
            raise ValueError("Missing matching upload receipt")
    path = Path(settings.membership_catalog_path)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as output:
        json.dump(data, output, ensure_ascii=False, indent=2)
    os.replace(output.name, path)
    return sorted(skus)


async def main():
    from .rent_room_settings import RentRoomSettings
    from .rent_room_wechat import WeChatUnavailable, WeChatVirtualPay

    parser = argparse.ArgumentParser(description="Capture a completed WeChat goods task without publishing.")
    parser.add_argument("task", choices=("upload", "publish"))
    parser.add_argument("products", nargs="+", choices=tuple(MEMBERSHIPS))
    args = parser.parse_args()
    provider = WeChatVirtualPay(RentRoomSettings())
    try:
        print(await capture_task(provider, args.task, args.products))
    except (OSError, ValueError, WeChatUnavailable) as error:
        raise SystemExit("Cannot verify the latest WeChat goods task") from error
    finally:
        await provider.close()


if __name__ == "__main__":
    asyncio.run(main())
