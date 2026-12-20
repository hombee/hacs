"""Combine independent service counters, pressure switches and differential sensors."""

from .filter_switch import SwitchTrack, switch_evidence


def _exposure(row, prior, history, config, flow, *, elapsed):
    """Integrate observed running intervals only, including after an HA restart."""
    if row["running"] and flow.value is not None:
        row["path_flow_m3h"] = flow.value
        row["flow_source"] = flow.source
        if prior.get("running") and prior.get("path_flow_m3h") is not None:
            volume = (flow.value + prior["path_flow_m3h"]) / 2 * elapsed / 3600
            history["volume"] = history.get("volume", 0) + volume
            history["covered"] = history.get("covered", 0) + elapsed
    if row["runtime_h"] is not None and history.get("covered"):
        row["volume_m3"] = round(history["volume"], 1)
        seconds = history.get("seconds", 0)
        if seconds:
            row["coverage_pct"] = round(min(100, 100 * history["covered"] / seconds), 1)
        if budget := config.get("service_volume_m3"):
            row["volume_used_pct"] = round(100 * history["volume"] / budget, 1)
            if history["volume"] >= budget and row["status"] != "alarm":
                row["status"] = "service_due"
                row["remaining_days"] = 0


def _method(row):
    if row.get("switch_fault"):
        return "suspect"
    if row["at_reference_flow"]:
        return "differential"
    if row["switch"] is None:
        if row["enabled"]:
            return "missing_contact"
        return "exposure" if row["runtime_h"] is not None else "inactive"
    if row["switch"]:
        return "tripped"
    return "bracket" if row.get("trip_low_m3h") else "below_threshold"


class FilterCondition:
    """Transient confirmations never survive communication gaps or source changes."""

    def __init__(self):
        self.track = SwitchTrack()
        self.stopped = None

    def _check_stopped(self, stopped, row, stamp, elapsed):
        if stopped and row["switch"] and stamp is not None:
            if self.stopped is None or not elapsed:
                self.stopped = stamp
            if stamp - self.stopped >= 120:
                row["switch_fault"] = True
        else:
            self.stopped = None

    def observe(
        self,
        row,
        prior,
        history,
        config,
        *,
        stream,
        flow,
        basis,
        now,
        stamp,
        elapsed,
        day,
        safe,
        stopped,
    ):
        row["stream"] = stream
        identity = [stream, config.get("type"), config.get("class")]
        if history.get("path", identity) != identity:
            for field in ("volume", "covered", "days"):
                history.pop(field, None)
            prior = {}
        history["path"] = identity
        if not history.get("switch_basis"):
            prior = {}
        if history.get("volume") is None:
            history.pop("covered", None)
        _exposure(row, prior, history, config, flow, elapsed=elapsed)
        identity = [
            *identity,
            config.get("switch_pa"),
            config.get("pressure_exponent", 2),
            config.get("reference_flow_m3h"),
            config.get("flow_entity"),
            *basis,
        ]
        if row.get("flow_source") and flow.value:
            history["evidence_source"] = flow.source
        identity.append(history.get("evidence_source"))
        if history.get("switch_basis") != identity:
            history["switch_basis"] = identity
            for field in ("trip", "clear", "release", "trips", "baseline"):
                history.pop(field, None)
            self.track.reset()
            self.stopped = None
        self._check_stopped(stopped, row, stamp, elapsed)
        if row.get("flow_source") != prior.get("flow_source"):
            self.track.reset()
        if not safe or not row["running"] or not elapsed:
            self.track.reset()
        pair = (
            self.track.observe(now, stamp, flow.value, row["switch"])
            if safe and row["running"]
            else None
        )
        if row["switch"] is not None and not row.get("switch_fault") and safe:
            row.update(switch_evidence(history, config, day, pair))
        row["method"] = _method(row)
        row["level"] = (
            3
            if row["at_reference_flow"]
            else (
                2
                if row["switch"] is not None
                else 1 if row["runtime_h"] is not None else None
            )
        )
        if row["level"] == 2 and (days := row.get("switch_forecast_days")):
            row["remaining_days"] = min(
                days,
                row["remaining_days"] if row["remaining_days"] is not None else days,
            )
