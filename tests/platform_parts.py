"""The entries of defaultAlerts.alerts as the chart renders them: one with `perPlatformPart` becomes one alert per entry of defaultAlerts.platformParts (0.1.142)."""


def expand(default_alerts):
    """[entry], each with the name it renders under; an entry of its own per part. The tokens in its texts stay as they are written."""
    out = []
    for a in default_alerts["alerts"]:
        if a.get("perPlatformPart"):
            out += [{**{k: v for k, v in a.items() if k != "perPlatformPart"}, "name": f"{a['name']}-{p['name']}"} for p in default_alerts["platformParts"]]
        else:
            out.append(a)
    return out
