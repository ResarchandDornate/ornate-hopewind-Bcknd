"""Sun position, for telling night from day without a fixed clock window.

Sunset in Delhi moves from about 17:25 (December) to 19:20 (June), so a fixed
"night = 18:00-06:00" would hide real evening faults in summer and show dusk
shutdown faults in winter. Solar elevation from the site's coordinates and the
reading's own timestamp is right in every season. NOAA's simplified equations;
accurate to well under a degree, far tighter than this needs.
"""
import math
from datetime import datetime, timezone as dt_timezone

from django.conf import settings


def sun_elevation_deg(when: datetime, lat: float, lon: float) -> float:
    """Degrees above the horizon (negative = below) at `when` (tz-aware)."""
    t = when.astimezone(dt_timezone.utc)
    day = t.timetuple().tm_yday
    hours = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * math.pi / 365 * (day - 1 + (hours - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    solar_minutes = hours * 60 + eqtime + 4 * lon
    hour_angle = math.radians(solar_minutes / 4 - 180)
    phi = math.radians(lat)
    cos_zenith = (math.sin(phi) * math.sin(decl)
                  + math.cos(phi) * math.cos(decl) * math.cos(hour_angle))
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))


def site_coords(device):
    """The device's own GPS when set, else the configured default site."""
    lat = getattr(device, "latitude", None)
    lon = getattr(device, "longitude", None)
    if lat is not None and lon is not None:
        return float(lat), float(lon)
    return (float(getattr(settings, "SITE_DEFAULT_LATITUDE", 28.53)),
            float(getattr(settings, "SITE_DEFAULT_LONGITUDE", 77.27)))


ZERO_MASK = "0x00000000"


def is_night_fault(reading, device=None) -> bool:
    """True when this reading's faults should be hidden as night-time noise.

    At dusk and before dawn the PV voltage sags and inverters log shutdown /
    wake-up faults (e.g. Fronius FT5) while producing nothing. Those are not
    actionable. A reading qualifies only if BOTH hold:
      * generation is zero (power missing or <= 0), and
      * the sun is below NIGHT_SUN_ELEVATION_DEG (default 0 = below horizon)
        at the site, at the reading's own timestamp.
    A fault while the sun is up is always shown, even at 0 W - that is a real
    daytime problem. Display-only: the reading itself is never altered.
    """
    if not getattr(settings, "HIDE_NIGHT_FAULTS", True):
        return False
    power = getattr(reading, "power", None)
    try:
        if power is not None and float(power) > 0:
            return False
    except (TypeError, ValueError):
        pass
    ts = getattr(reading, "timestamp", None)
    if ts is None:
        return False
    if device is None:
        device = getattr(reading, "device", None)
    lat, lon = site_coords(device)
    limit = float(getattr(settings, "NIGHT_SUN_ELEVATION_DEG", 0.0))
    return sun_elevation_deg(ts, lat, lon) < limit


def strip_fault_fields(data: dict) -> dict:
    """Blank the fault fields of a serialized reading (in place) and flag it."""
    if "hw_fault" in data:
        data["hw_fault"] = False
    if "fault_bitmask" in data:
        data["fault_bitmask"] = ZERO_MASK
    if "active_faults" in data:
        data["active_faults"] = []
    if "fault_words" in data:
        data["fault_words"] = None
    data["night_faults_hidden"] = True
    return data
