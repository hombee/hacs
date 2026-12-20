"""Map explicitly commissioned auxiliary inputs to physical observations."""

from ..air_panel import input_channel
from ..registers import REGISTERS_BY_KEY
from .installation import PROBE_ROLES, PROBE_SLOTS
from .model import valid


def _read_slot(raw, slot, unit):
    number = slot[-1]
    if slot.startswith("aux"):
        if raw.get(f"panel_AIN_Aux{number}_Prb.Enabled") != 1:
            return None
        # The PLC does not expose a unit for AUX. The assignment declares it.
        key = f"ain_aux{number}_prb_val"
        value = raw.get(key)
        register = REGISTERS_BY_KEY[key]
        if value in (None, -32768, register.unavailable_raw_value):
            return None
        return register.decode_numeric(value)
    if raw.get(f"panel_FreeSensorUnit[{number}]") != unit:
        return None
    channel = input_channel(raw.get(f"panel_AIN_FreeSensor{number}.Index"))
    if channel and raw.get(f"panel_{channel}.Enable") == 1:
        return raw.get(f"panel_{channel}.RealVal")
    return None


def read_roles(raw, options):
    """Read each assigned input only with a live enable and matching units."""
    result = {}
    for slot, role in options.get("probe_roles", {}).items():
        if slot not in PROBE_SLOTS or role not in PROBE_ROLES:
            continue
        unit, low, high = PROBE_ROLES[role]
        value = _read_slot(raw, slot, unit)
        if valid(value, low, high):
            result[role] = value
    return result
