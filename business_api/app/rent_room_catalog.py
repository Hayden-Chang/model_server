import argparse
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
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
            or any(not isinstance(data.get(key), dict) for key in ("uploads", "publications"))
            or not isinstance(data.get("onlineListings", {}), dict)):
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


def matches_listing(item, uploaded):
    if (not isinstance(item, dict) or not isinstance(item.get("publishedOn"), str)
            or item.get("id") != uploaded["id"] or not isinstance(item.get("name"), str)
            or not item["name"].strip() or item["name"] != uploaded.get("name")
            or not valid_price(item.get("priceFen")) or item["priceFen"] != uploaded["price"]):
        return False
    try:
        published = date.fromisoformat(item["publishedOn"])
    except ValueError:
        return False
    today = datetime.now(timezone(timedelta(hours=8))).date()
    return published.isoformat() == item["publishedOn"] and published <= today


def confirmed_prices(data, upload, publish):
    latest = task_items(upload, "upload")
    # A console publication can leave the batch job idle. An idle job alone proves nothing.
    idle = (isinstance(publish, dict) and type(publish.get("errcode")) is int and publish["errcode"] == 0
            and type(publish.get("status")) is int and publish["status"] == 0 and publish.get("publish_item") == [])
    if not idle:
        task_items(publish, "publish")
    prices = {}
    for sku in MEMBERSHIPS:
        has_receipt = not idle and sku in data["publications"]
        listing = data.get("onlineListings", {}).get(sku)
        if sku not in data["uploads"] or not (has_receipt or listing):
            continue
        uploaded = task_items(data["uploads"][sku], "upload")
        if sku not in uploaded:
            continue
        if has_receipt:
            if sku not in task_items(data["publications"][sku], "publish"):
                continue
        elif not matches_listing(listing, uploaded[sku]):
            continue
        price = uploaded[sku]["price"]
        if sku in latest:
            if latest[sku]["price"] != price:
                continue
            if not has_receipt and not matches_listing(listing, latest[sku]):
                continue
            price = latest[sku]["price"]
        prices[sku] = price
    return prices


def save_catalog(settings, data):
    path = Path(settings.membership_catalog_path)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as output:
        json.dump(data, output, ensure_ascii=False, indent=2)
    os.replace(output.name, path)


def capture_online(settings, report):
    """Import a trusted operator's production listing, never a client quotation."""
    data = read_catalog(settings)
    if (not isinstance(report, dict) or report.get("source") != "线上版本"
            or type(report.get("env")) is not int
            or any(report.get(key) != data[key] for key in ("appId", "offerId", "env"))
            or not isinstance(report.get("items"), list) or not report["items"]):
        raise ValueError("Unexpected WeChat online listing")
    listings = {}
    for item in report["items"]:
        sku = item.get("id") if isinstance(item, dict) else None
        if not isinstance(sku, str) or sku not in MEMBERSHIPS or sku in listings:
            raise ValueError("Unexpected or duplicate membership")
        uploads = task_items(data["uploads"].get(sku), "upload")
        if sku not in uploads or not matches_listing(item, uploads[sku]):
            raise ValueError("Online listing does not match uploaded membership")
        listings[sku] = {key: item[key] for key in ("id", "name", "priceFen", "publishedOn")}
    data["onlineListings"] = listings
    save_catalog(settings, data)
    return sorted(listings)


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
            data.get("onlineListings", {}).pop(sku, None)
        elif sku in task_items(data["uploads"].get(sku), "upload"):
            data["publications"][sku] = task
        else:
            raise ValueError("Missing matching upload receipt")
    save_catalog(settings, data)
    return sorted(skus)


async def main():
    from .rent_room_settings import RentRoomSettings
    from .rent_room_wechat import WeChatUnavailable, WeChatVirtualPay

    parser = argparse.ArgumentParser(description="Record WeChat goods evidence without publishing.")
    commands = parser.add_subparsers(dest="task", required=True)
    for task in ("upload", "publish"):
        commands.add_parser(task).add_argument("products", nargs="+", choices=tuple(MEMBERSHIPS))
    commands.add_parser("online", help="Read verified production listings as JSON from stdin")
    args = parser.parse_args()
    settings = RentRoomSettings()
    if args.task == "online":
        try:
            print(capture_online(settings, json.load(sys.stdin)))
        except (OSError, ValueError) as error:
            raise SystemExit("Cannot verify WeChat online listings") from error
        return
    provider = WeChatVirtualPay(settings)
    try:
        print(await capture_task(provider, args.task, args.products))
    except (OSError, ValueError, WeChatUnavailable) as error:
        raise SystemExit("Cannot verify the latest WeChat goods task") from error
    finally:
        await provider.close()


if __name__ == "__main__":
    asyncio.run(main())
