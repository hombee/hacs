"""Finite PTZ commands over the existing local Protect session."""

from .cameras import AccessDeniedError, UnavailableError

# Omit the optional scale for native motor steps. Protect 7 rejects numeric
# scales, and "normalized" would change the distance of each move.
_PAN_TILT = {"left": (-500, 0), "right": (500, 0), "up": (0, 500), "down": (0, -500)}
_ZOOM = {"zoomIn": 1, "zoomOut": -1}
DIRECTIONS = _PAN_TILT.keys() | _ZOOM.keys()


async def zoom_range(camera):
    # The current uiprotect model drops the lens-specific motor limits.
    data = await camera.api.api_request_obj(f"cameras/{camera.device.id}")
    steps = data["featureFlags"].get("zoom", {}).get("steps", {})
    low, high, step = steps.get("min"), steps.get("max"), steps.get("step")
    if not all(type(n) is int for n in (low, high, step)):
        return None
    if not 0 < step <= high - low:
        return None
    return low, high, step


async def _zoom(camera, direction):
    limits = await zoom_range(camera)
    if limits is None:
        raise UnavailableError
    low, high, step = limits
    position = await camera.api.api_request_obj(
        f"cameras/{camera.device.id}/ptz/position"
    )
    current = position["steps"]["zoom"]
    if type(current) is not int or not low <= current <= high:
        raise UnavailableError
    delta = max(1, round((high - low) / (10 * step))) * step
    target = min(high, max(low, current + _ZOOM[direction] * delta))
    return {"type": "zoom", "payload": {"zoomPos": target, "zoomSpeed": 50}}


async def move(hass, user, camera, direction):
    if not camera.manual_ptz or direction not in DIRECTIONS:
        raise AccessDeniedError
    if direction in _ZOOM:
        body = await _zoom(camera, direction)
        camera = camera.refresh(hass, user)
    else:
        pan, tilt = _PAN_TILT[direction]
        body = {
            "type": "relative",
            "payload": {
                "panPos": pan,
                "tiltPos": tilt,
                "panSpeed": 50,
                "tiltSpeed": 50,
            },
        }
    await _send(camera, body)


async def center(camera, x, y):
    """Move the point in the current frame to the center of the image."""
    await _send(camera, {"type": "center", "payload": {"x": x, "y": y}})


async def _send(camera, body):
    if not camera.manual_ptz:
        raise AccessDeniedError
    await camera.api.api_request_raw(
        f"cameras/{camera.device.id}/move", method="post", json=body
    )
