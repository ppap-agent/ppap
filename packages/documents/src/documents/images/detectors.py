"""Detect the visible red stamp signal in original report pictures."""

from io import BytesIO

import cv2
import numpy as np
from PIL import Image

from documents.images import visible_rgb


def detect_seal(data: bytes) -> bool:
    """A decoding failure is an unread picture and must reach the caller."""
    with Image.open(BytesIO(data)) as picture:
        hsv = cv2.cvtColor(np.asarray(visible_rgb(picture)), cv2.COLOR_RGB2HSV)
    lo = cv2.inRange(hsv, np.array([0, 50, 20]), np.array([10, 255, 255]))
    hi = cv2.inRange(hsv, np.array([156, 50, 20]), np.array([179, 255, 255]))
    red = cv2.bitwise_or(lo, hi)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (30, 30))
    closed = cv2.morphologyEx(red, cv2.MORPH_CLOSE, kernel, iterations=3)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        area = cv2.contourArea(contour)
        if area < 5000:
            continue
        _, _, width, height = cv2.boundingRect(contour)
        perimeter = cv2.arcLength(contour, True)
        if not 0.4 < width / height < 2.5 or 4 * np.pi * area / perimeter**2 < 0.25:
            continue
        region = np.zeros(red.shape, dtype="uint8")
        cv2.drawContours(region, [contour], -1, (255,), -1)
        density = cv2.countNonZero(cv2.bitwise_and(red, region)) / cv2.countNonZero(region)
        if 0.15 < density < 0.9:
            return True
    return False
