"""
GPS extraction for Novatek-chipset dashcams (freeGPS blocks embedded in the MP4).
Block layout (relative to the "freeGPS" marker), little-endian:
  0x24 : 'A'/'V'  fix status (A = valid)
  0x25 : 'N'/'S'  latitude hemisphere
  0x26 : 'E'/'W'  longitude hemisphere
  0x28 : float32  latitude  in NMEA ddmm.mmmm
  0x2C : float32  longitude in NMEA ddmm.mmmm
  0x30 : float32  speed
  0x34 : float32  bearing
"""
import struct, math

MARKER = b"freeGPS"


def _nmea_to_deg(raw):
    a = abs(raw)
    d = int(a // 100)
    return d + (a - d * 100) / 60.0


def parse_block(b):
    if len(b) < 0x38 or b[0x24:0x25] != b"A":
        return None
    try:
        lat = _nmea_to_deg(struct.unpack("<f", b[0x28:0x2C])[0])
        lon = _nmea_to_deg(struct.unpack("<f", b[0x2C:0x30])[0])
    except struct.error:
        return None
    if b[0x25:0x26] == b"S":
        lat = -lat
    if b[0x26:0x27] == b"W":
        lon = -lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return (round(lat, 6), round(lon, 6))


def extract_points(path, want=8, max_bytes=50_000_000, chunk=4_000_000):
    """Return up to `want` (lat, lon) fixes found in the first `max_bytes` of the file."""
    pts, overlap, read = [], b"", 0
    with open(path, "rb") as f:
        while read < max_bytes:
            data = f.read(chunk)
            if not data:
                break
            read += len(data)
            buf = overlap + data
            i = 0
            while True:
                j = buf.find(MARKER, i)
                if j < 0:
                    break
                p = parse_block(buf[j:j + 0x38])
                if p:
                    pts.append(p)
                    if len(pts) >= want:
                        return pts
                i = j + 1
            overlap = buf[-0x40:]
    return pts


def clip_location(path):
    """A single representative (lat, lon) for a clip (median of the first fixes), or None."""
    pts = extract_points(path, want=8)
    if not pts:
        return None
    lats = sorted(p[0] for p in pts)
    lons = sorted(p[1] for p in pts)
    m = len(pts) // 2
    return (lats[m], lons[m])


def haversine_m(a, b):
    R = 6371000.0
    (la1, lo1), (la2, lo2) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    dp = math.radians(la2 - la1)
    dl = math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def match_location(coord, locations):
    """Return the name of the nearest saved location within its radius, or ''."""
    if not coord:
        return ""
    best, bestd = "", None
    for L in locations:
        try:
            d = haversine_m(coord, (float(L["lat"]), float(L["lon"])))
        except Exception:
            continue
        if d <= float(L.get("radius") or 150) and (bestd is None or d < bestd):
            best, bestd = L.get("name", ""), d
    return best


if __name__ == "__main__":
    import sys
    for p in sys.argv[1:]:
        pts = extract_points(p)
        loc = clip_location(p)
        print(f"{p}\n  fixes: {pts[:5]}\n  location: {loc}")
