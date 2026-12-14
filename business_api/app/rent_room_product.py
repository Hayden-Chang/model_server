PRODUCT = {"id": "room_capacity_10", "price": 199, "size": 10}
MEMBERSHIPS = {
    "room_member_week": {"plan": "week", "days": 7},
    "room_member_year": {"plan": "year", "days": 365},
    "room_member_lifetime": {"plan": "lifetime", "days": None},
}
FREE_CREDITS = 2


def valid_price(price):
    return type(price) is int and 0 < price <= 2147483647
