"""Shared reporting vocabulary for required and supplementary observations."""

STATES = {
    "passed": "通过", "failed": "失败", "skipped": "跳过",
    "uncovered": "未覆盖", "manual": "待人工确认",
}
# These are separate from the controlled synthetic and openly licensed vectors.
LIMITS = {
    "device_pairs": ("uncovered", "No original paired device capture or Apple Photos import test"),
    "device_motion": ("uncovered", "No original Android OEM Motion Photo in the public set"),
    "dolby": ("uncovered", "No licensed Dolby Vision reference stream or reference display"),
    "physical_display": ("manual", "Review HDR brightness, color and orientation on a calibrated display"),
}


def counts(rows):
    result = dict.fromkeys(STATES, 0)
    for row in rows:
        result[row["status"]] += 1
    return result


def limitations():
    return [dict(id=name, scope="coverage", status=state, reason=reason)
            for name, (state, reason) in LIMITS.items()]
