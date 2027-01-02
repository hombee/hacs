"""Allowlisted Thread diagnostics. Keep network identifiers and credentials local."""

import re

_MAC = ("ifInErrors", "ifOutErrors", "ifInDiscards", "ifOutDiscards")
_MLE = (
    "detachedRoleCount",
    "attachAttemptsCount",
    "partIdChangesCount",
    "newParentCount",
)


def _numbers(source, *keys):
    if not isinstance(source, dict):
        raise ValueError
    return {
        key: source[key]
        for key in keys
        if type(source.get(key)) is int and 0 <= source[key] <= 0xFFFFFFFF
    }


def _rloc(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{4}", value):
        raise ValueError
    return value.lower()


def border_router(entry_id, node):
    """Project OTBR /node without the network name, addresses or agent ID."""
    role = node["state"]
    if role not in ("disabled", "detached", "child", "router", "leader"):
        raise ValueError
    result = {"role": role, "entryId": entry_id}
    if role not in ("disabled", "detached"):
        result["rloc16"] = _rloc(node["rloc16"])
        result.update(_numbers(node, "routerCount"))
        result.update(
            _numbers(node.get("leaderData", {}), "partitionId", "leaderRouterId")
        )
    return result


def _link(raw):
    link = {"rloc16": _rloc(raw["rloc16"]), **_numbers(raw, "linkMargin", "linkAge")}
    for key in ("averageRssi", "lastRssi"):
        # OpenThread uses 127 to signal an unavailable RSSI.
        if type(raw.get(key)) is int and -128 <= raw[key] < 127:
            link[key] = raw[key]
    for key in ("frameErrorRate", "messageErrorRate"):
        if type(raw.get(key)) in (float, int) and 0 <= raw[key] <= 1:
            link[key] = raw[key]
    return link


def _children(raw, target):
    links = {_rloc(item["rloc16"]): _link(item) for item in raw.get("children", [])}
    # The compact child table has quality but only the low bits of the RLOC.
    for item in raw.get("childTable", []):
        child_id = item["childId"]
        if type(child_id) is not int or not 1 <= child_id <= 511:
            raise ValueError
        rloc = f"0x{int(target, 16) | child_id:04x}"
        link = links.setdefault(rloc, {"rloc16": rloc})
        quality = _numbers(item, "linkQuality").get("linkQuality")
        if quality is not None and quality <= 3:
            link["linkQuality"] = quality
    return list(links.values())


def _route(raw):
    row = _numbers(raw, "routeId", "linkQualityIn", "linkQualityOut", "routeCost")
    if (
        len(row) != 4
        or row["routeId"] > 62
        or max(row["linkQualityIn"], row["linkQualityOut"]) > 3
    ):
        raise ValueError
    row["routerId"] = row.pop("routeId")
    return row


def router_diagnostics(target, raw):
    """Retain absent tables as unknown, distinct from a reported empty table."""
    if _rloc(raw["rloc16"]) != target:
        raise ValueError
    router = {
        "rloc16": target,
        **_numbers(raw.get("leaderData", {}), "partitionId"),
        "counters": {
            **_numbers(raw.get("macCounters", {}), *_MAC),
            **_numbers(raw.get("mleCounters", {}), *_MLE),
        },
    }
    if "route" in raw:
        router["routes"] = [_route(row) for row in raw["route"]["routeData"]]
    if "routerNeighbors" in raw:
        router["neighbors"] = [_link(row) for row in raw["routerNeighbors"]]
    if "children" in raw or "childTable" in raw:
        router["children"] = _children(raw, target)
    return router
