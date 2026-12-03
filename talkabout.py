"""Motorola Talkabout analog Interference Eliminator codes (1–38).

Source: Motorola MU Series User Guide, page 1, "INTERFERENCE ELIMINATOR
TONE / CODE VALUES":
https://www.motorolasolutions.com/content/dam/msi/docs/business/products/consumertwo-wayradios/mu350r/_static_files/mu350_series_user_guide.pdf

Codes 39–121 in that guide are DCS, not additional CTCSS tones.
"""


CODE_TO_HZ = dict(enumerate((
    67.0, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8,
    97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3, 131.8,
    136.5, 141.3, 146.2, 151.4, 156.7, 162.2, 167.9, 173.8, 179.9, 186.2,
    192.8, 203.5, 210.7, 218.1, 225.7, 233.6, 241.8, 250.3,
), start=1))
HZ_TO_CODE = {hz: code for code, hz in CODE_TO_HZ.items()}


def detected_code(ctcss):
    """Return a code only for one measured, unambiguous mapped tone."""
    if ctcss.get("status") != "detected":
        return None
    tone = ctcss.get("tone_hz")
    if isinstance(tone, bool) or not isinstance(tone, (int, float)):
        return None
    if "tones_hz" in ctcss and ctcss["tones_hz"] != [tone]:
        return None
    return HZ_TO_CODE.get(tone)
