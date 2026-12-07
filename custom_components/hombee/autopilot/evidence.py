"""Durable measured evidence, with explicit unavailable counterfactuals.

Energy comes from cumulative meters. Gaps, resets and missing physical delivery
meters never become zero consumption or fabricated thermal calibration.
"""

import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from .engine import RejectedError

SERVICE_FIELDS = (
    "comfortDegreeHours",
    "comfortViolationHours",
    "deliveredEvKwh",
    "evReadyByDeparture",
    "initialBatteryKwh",
    "initialEvKwh",
    "initialRoomC",
    "terminalBatteryKwh",
    "terminalEvKwh",
    "terminalRoomC",
)


def validate_evidence_config(metadata):
    required = {
        "device_assets",
        "zone_ids",
        "vehicle_ids",
        "has_pv",
        "has_storage",
        "time_zone",
        "currency",
        "complete_scope",
    }
    if not isinstance(metadata, dict) or not required <= metadata.keys():
        raise RejectedError("Invalid authenticated evidence configuration")
    if any(
        type(metadata[key]) is not bool
        for key in ("has_pv", "has_storage", "complete_scope")
    ):
        raise RejectedError("Evidence configuration flags must be booleans")

    def identifier(value):
        return isinstance(value, str) and 0 < len(value) <= 256

    if not isinstance(metadata["device_assets"], dict) or any(
        not identifier(k) or not identifier(v)
        for k, v in metadata["device_assets"].items()
    ):
        raise RejectedError("Invalid evidence asset mappings")
    for field in ("zone_ids", "vehicle_ids"):
        values = metadata[field]
        if (
            not isinstance(values, list)
            or any(not identifier(value) for value in values)
            or len(set(values)) != len(values)
        ):
            raise RejectedError("Invalid evidence asset IDs")
    if not isinstance(metadata["time_zone"], str):
        raise RejectedError("Invalid evidence time zone")
    ZoneInfo(metadata["time_zone"])
    currency = metadata["currency"]
    if currency is not None and (
        not isinstance(currency, str) or not 0 < len(currency) <= 10
    ):
        raise RejectedError("Invalid evidence tariff currency")
    return metadata


def identity(*values):
    return hashlib.sha256(":".join(str(v) for v in values).encode()).hexdigest()


def meter_delta(before, after):
    if before is None or after is None or after < before:
        return None
    return after - before


class EvidenceCollector:
    def __init__(self, state, installation_id):
        self.state = state.setdefault("evidence", {"pending": [], "days": {}})
        self.installation_id = installation_id

    def observe(self, snapshot):
        previous = self.state.get("last")
        self.state["last"] = snapshot
        active = self.state.get("active")
        if (
            previous is None
            or snapshot["at"] <= previous["at"]
            or snapshot["at"] - previous["at"] > 90
        ):
            self.state["active"] = {
                "first": snapshot,
                "outdoor_sum": snapshot.get("outdoor_c", 0) or 0,
                "count": 1,
                "valid_zones": list(snapshot.get("zones", {})),
                "continuous": True,
            }
            return
        self.billing(previous, snapshot)
        if active is None:
            return
        active["count"] += 1
        if snapshot.get("outdoor_c") is not None:
            active["outdoor_sum"] += snapshot["outdoor_c"]
        else:
            active["continuous"] = False
        for zone_id in list(active["valid_zones"]):
            first = active["first"].get("zones", {}).get(zone_id)
            now = snapshot.get("zones", {}).get(zone_id)
            if (
                not now
                or now.get("heat_kwh") is None
                or now.get("mode") != first.get("mode")
                or now.get("heat_meter") != first.get("heat_meter")
            ):
                active["valid_zones"].remove(zone_id)
        # Produce evidence at tariff boundaries. A first partial interval is
        # labelled with its actual timestamp rather than stretched to 15 min.
        if int(snapshot["at"] // 900) == int(active["first"]["at"] // 900):
            return
        start, end = active["first"], snapshot
        if end["at"] - start["at"] > 1800:
            self.state.pop("active", None)
            return
        if active["continuous"] and start.get("outdoor_c") is not None:
            outdoor = active["outdoor_sum"] / active["count"]
            for zone_id in active["valid_zones"]:
                first, last = start["zones"][zone_id], end["zones"][zone_id]
                heat = meter_delta(first.get("heat_kwh"), last.get("heat_kwh"))
                if heat is None or not first.get("heat_meter"):
                    continue
                evidence_id = identity(
                    self.installation_id, zone_id, start["at"], end["at"]
                )
                row = {
                    "evidenceId": evidence_id,
                    "startMs": round(start["at"] * 1000),
                    "endMs": round(end["at"] * 1000),
                    "roomStartC": first["room_c"],
                    "roomEndC": last["room_c"],
                    "outdoorC": outdoor,
                    "deliveredThermalKwh": heat,
                    "mode": first["mode"],
                }
                source = {"kind": "zone-meter", "meterId": first["heat_meter"]}
                electric = meter_delta(
                    first.get("electrical_kwh"), last.get("electrical_kwh")
                )
                if electric is not None and first.get("electrical_meter"):
                    row["electricalKwh"] = electric
                    source["electricalMeterId"] = first["electrical_meter"]
                self.enqueue(
                    "/thermal",
                    {
                        "zoneId": zone_id,
                        "deliverySource": source,
                        "observations": [row],
                    },
                )
        self.state["active"] = {
            "first": snapshot,
            "outdoor_sum": snapshot.get("outdoor_c", 0) or 0,
            "count": 1,
            "valid_zones": list(snapshot.get("zones", {})),
            "continuous": True,
        }

    def billing(self, start, end):
        if start.get("complete_scope") is False or not start.get("currency"):
            return
        imported = meter_delta(start.get("import_kwh"), end.get("import_kwh"))
        exported = meter_delta(start.get("export_kwh"), end.get("export_kwh"))
        if imported is None and exported is None:
            return
        tariff = start.get("tariff")
        # A sample crossing a price boundary must not assign the entire meter
        # delta the old price. The uncertain slice remains explicitly unpriced.
        next_tariff = end.get("tariff")
        same_price = (
            tariff
            and next_tariff
            and end["at"] <= next_tariff["end"]
            and tariff["buy"] == next_tariff["buy"]
            and tariff["sell"] == next_tariff["sell"]
        )
        priced = tariff is not None and (end["at"] <= tariff["end"] or same_price)
        tariff_id = (
            identity(tariff["evidence_id"], next_tariff["evidence_id"])
            if same_price
            else (tariff["evidence_id"] if tariff else "")
        )
        row = {
            "startMs": round(start["at"] * 1000),
            "endMs": round(end["at"] * 1000),
            "actualImportKwh": imported,
            "actualExportKwh": exported,
            "baselineImportKwh": None,
            "baselineExportKwh": None,
            "importPricePerKwh": tariff["buy"] if priced else None,
            "exportPricePerKwh": tariff["sell"] if priced else None,
            "measurementEvidenceId": identity(
                self.installation_id,
                start.get("import_meter"),
                start.get("export_meter"),
                start["at"],
                end["at"],
            ),
            "tariffEvidenceId": tariff_id if priced else "",
        }
        zone = ZoneInfo(start["time_zone"])
        local = datetime.fromtimestamp(start["at"], zone)
        day = local.date().isoformat()
        days = self.state["days"]
        signature = identity(
            start["currency"],
            start["time_zone"],
            start["has_pv"],
            start["has_storage"],
            start.get("zone_ids", []),
        )
        if day not in days or days[day].get("signature") != signature:
            days[day] = {
                "signature": signature,
                "slices": [],
                "initial_rooms": start.get("rooms", {}),
                "initial_vehicles": start.get("vehicles", {}),
                "ev_delivered": {},
                "ev_complete": True,
                "comfort_complete": True,
                "comfort_degree_hours": 0,
                "comfort_violation_hours": 0,
                "readiness": {},
            }
        record = days[day]
        prior = record["slices"][-1] if record["slices"] else None
        merge = (
            prior
            and prior["endMs"] == row["startMs"]
            and row["endMs"] - prior["startMs"] <= 1800000
        )
        merge = merge and all(
            prior[key] == row[key] for key in ("importPricePerKwh", "exportPricePerKwh")
        )
        merge = merge and all(
            (prior[key] is None) == (row[key] is None)
            for key in ("actualImportKwh", "actualExportKwh")
        )
        if merge:
            prior["endMs"] = row["endMs"]
            for key in ("actualImportKwh", "actualExportKwh"):
                if row[key] is not None:
                    prior[key] += row[key]
            prior["measurementEvidenceId"] = identity(
                prior["measurementEvidenceId"], row["measurementEvidenceId"]
            )
            if row["tariffEvidenceId"]:
                prior["tariffEvidenceId"] = identity(
                    prior["tariffEvidenceId"], row["tariffEvidenceId"]
                )
        else:
            record["slices"].append(row)
        record["slices"] = record["slices"][-1000:]
        self._record_comfort(record, start, end)
        self._record_vehicle_delivery(record, start, end)
        self._queue_billing_report(record, start, end, day)
        for key in sorted(days)[:-7]:
            days.pop(key)

    def _record_comfort(self, record, start, end):
        hours = (end["at"] - start["at"]) / 3600
        expected_zones = start.get("zone_ids", list(start.get("rooms", {})))
        for zone_id in expected_zones:
            low_high = start.get("comfort_bounds", {}).get(zone_id)
            before, after = start.get("rooms", {}).get(zone_id), end.get(
                "rooms", {}
            ).get(zone_id)
            if not low_high or before is None or after is None:
                record["comfort_complete"] = False
                continue

            def violation(value, bounds=low_high):
                return max(0, bounds["min_c"] - value, value - bounds["max_c"])

            first_violation, last_violation = violation(before), violation(after)
            record["comfort_degree_hours"] += (
                hours * (first_violation + last_violation) / 2
            )
            if first_violation > 0 or last_violation > 0:
                record["comfort_violation_hours"] += hours

    def _record_vehicle_delivery(self, record, start, end):
        vehicle_ids = start.get("vehicle_ids", [])
        for vehicle_id in vehicle_ids:
            before = start.get("vehicles", {}).get(vehicle_id)
            after = end.get("vehicles", {}).get(vehicle_id)
            if (
                not before
                or not after
                or before.get("connection_id") != after.get("connection_id")
            ):
                record["ev_complete"] = False
                continue
            delivered = meter_delta(before.get("energy_kwh"), after.get("energy_kwh"))
            if delivered is None:
                record["ev_complete"] = False
            else:
                record["ev_delivered"][vehicle_id] = (
                    record["ev_delivered"].get(vehicle_id, 0) + delivered
                )
            departure = before.get("departure_at")
            if departure is not None and start["at"] <= departure <= end["at"]:
                # A fresh physical sample at/just before departure proves a
                # target only when this collector observed the departure edge.
                target_soc, soc = before.get("target_soc_percent"), before.get(
                    "soc_percent"
                )
                target_energy, energy = before.get("target_energy_kwh"), before.get(
                    "energy_kwh"
                )
                if target_soc is not None and soc is not None:
                    record["readiness"][vehicle_id] = soc >= target_soc
                elif target_energy is not None and energy is not None:
                    record["readiness"][vehicle_id] = energy >= target_energy

    def _queue_billing_report(self, record, start, end, day):
        expected_zones = start.get("zone_ids", list(start.get("rooms", {})))
        vehicle_ids = start.get("vehicle_ids", [])
        actual = dict.fromkeys(SERVICE_FIELDS)
        if record["comfort_complete"] and expected_zones:
            actual.update(
                comfortDegreeHours=record["comfort_degree_hours"],
                comfortViolationHours=record["comfort_violation_hours"],
            )
        if vehicle_ids:
            if record["ev_complete"] and set(record["ev_delivered"]) == set(
                vehicle_ids
            ):
                actual["deliveredEvKwh"] = dict(record["ev_delivered"])
            for field, values in (
                ("initialEvKwh", record["initial_vehicles"]),
                ("terminalEvKwh", end.get("vehicles", {})),
            ):
                if all(
                    values.get(vehicle, {}).get("energy_kwh") is not None
                    for vehicle in vehicle_ids
                ):
                    actual[field] = {
                        vehicle: values[vehicle]["energy_kwh"]
                        for vehicle in vehicle_ids
                    }
            if set(record["readiness"]) == set(vehicle_ids):
                actual["evReadyByDeparture"] = dict(record["readiness"])

        expected = set(start.get("zone_ids", start.get("rooms", {}).keys()))
        actual.update(
            initialRoomC=(
                record["initial_rooms"]
                if set(record["initial_rooms"]) == expected
                else None
            ),
            terminalRoomC=(
                end.get("rooms") if set(end.get("rooms", {})) == expected else None
            ),
        )
        # A house without a device has a known empty service, while unknown
        # telemetry for an existing device is null and cannot prove equivalence.
        if not start.get("has_ev"):
            actual.update(
                deliveredEvKwh={},
                evReadyByDeparture={},
                initialEvKwh={},
                terminalEvKwh={},
            )
        if not start.get("has_storage"):
            actual.update(initialBatteryKwh=0, terminalBatteryKwh=0)
        if not start.get("has_climate"):
            actual.update(
                comfortDegreeHours=0,
                comfortViolationHours=0,
                initialRoomC={},
                terminalRoomC={},
            )
        payload = {
            "evidenceId": identity(self.installation_id, day, end["at"]),
            "periodStartMs": round(record["slices"][0]["startMs"]),
            "periodEndMs": round(end["at"] * 1000),
            "currency": start["currency"],
            "timeZone": start["time_zone"],
            "hasPv": start["has_pv"],
            "hasStorage": start["has_storage"],
            "baselineVersion": "unavailable",
            "actualService": actual,
            "baselineService": dict.fromkeys(SERVICE_FIELDS),
            "slices": list(record["slices"]),
        }
        if int(start["at"] // 900) != int(end["at"] // 900):
            self.enqueue("/report", payload)

    def enqueue(self, route, payload):
        if route == "/report":
            self.state["pending"] = [
                item for item in self.state["pending"] if item["route"] != route
            ]
        self.state["pending"].append({"route": route, "payload": payload})
        self.state["pending"] = self.state["pending"][-512:]
