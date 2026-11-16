"""Coordinate projection shared by map markers and road shapes."""

import math


def map_coordinates(longitude, latitude):
    """Approximate GCJ-02 display coordinates for the local map data.

    Adapted from wandergis/coordtransform. See tools/coordtransform-LICENSE.txt.
    """
    x, y = longitude - 105, latitude - 35
    pi, sin = math.pi, math.sin
    common = (20 * sin(6 * x * pi) + 20 * sin(2 * x * pi)) * 2 / 3
    dlat = -100 + 2 * x + 3 * y + .2 * y * y + .1 * x * y + .2 * math.sqrt(abs(x))
    dlat += common + (20 * sin(y * pi) + 40 * sin(y * pi / 3)) * 2 / 3
    dlat += (160 * sin(y * pi / 12) + 320 * sin(y * pi / 30)) * 2 / 3
    dlng = 300 + x + 2 * y + .1 * x * x + .1 * x * y + .1 * math.sqrt(abs(x))
    dlng += common + (20 * sin(x * pi) + 40 * sin(x * pi / 3)) * 2 / 3
    dlng += (150 * sin(x * pi / 12) + 300 * sin(x * pi / 30)) * 2 / 3
    radians = math.radians(latitude)
    eccentricity = .00669342162296594323
    radius = 6378245.0
    magic = 1 - eccentricity * sin(radians) ** 2
    dlat *= 180 * magic ** 1.5 / (radius * (1 - eccentricity) * pi)
    dlng *= 180 * math.sqrt(magic) / (radius * math.cos(radians) * pi)
    return [round(longitude + dlng, 6), round(latitude + dlat, 6)]
