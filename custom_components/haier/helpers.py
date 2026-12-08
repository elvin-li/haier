_MISSING = object()


def try_read_as_bool(value):
    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        return value == 'true'

    raise ValueError('[{}]无法被转为bool'.format(value))


def diff_attributes(prev: dict, current: dict) -> dict:
    """Return attributes that are new, changed, or type-changed relative to *prev*, updating *prev* in place."""
    if not prev:
        prev.update(current)
        return current
    delta = {}
    for key, val in current.items():
        old = prev.get(key, _MISSING)
        if old is _MISSING or old != val or type(old) is not type(val):
            delta[key] = val
    if delta:
        prev.update(delta)
    return delta


def find_device_by_id(devices, device_id: str, *, ignore_case: bool = False):
    """Return the matching device from *devices*, or ``None``."""
    target = device_id.lower() if ignore_case else device_id
    for device in devices:
        candidate = device.id.lower() if ignore_case else device.id
        if candidate == target:
            return device
    return None