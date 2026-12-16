"""The shipped SVG owns geometry. Only these six fill tokens can bind actions."""
from functools import lru_cache
from pathlib import Path
import xml.etree.ElementTree as ET

ACTIONS = {
    "FULL_BUTTON_BG": ("Fan", "full"),
    "HIGH_BUTTON_BG": ("Fan", "high"),
    "LOW_BUTTON_BG": ("Fan", "low"),
    "RGB_BREATHE_BG": ("Rgb", "breathe"),
    "RGB_STEADY_BG": ("Rgb", "steady"),
    "RGB_OFF_BUTTON_BG": ("Rgb", "off"),
}


def parse_controls(root):
    if root.get("viewBox") != "0 0 376 960":
        raise ValueError("unexpected control coordinate system")
    boxes = {}
    for node in root.iter():
        if node.get("transform") and len(node):
            raise ValueError("transformed groups cannot define hit areas")
        fill = node.get("fill", "")
        if not (fill.startswith("{{") and fill.endswith("}}")):
            continue
        token = fill[2:-2]
        if token not in ACTIONS:
            continue
        if node.tag != "{http://www.w3.org/2000/svg}rect" or node.get("transform") or token in boxes:
            raise ValueError("ambiguous control")
        x, y, w, h = (int(node.attrib[k]) for k in ("x", "y", "width", "height"))
        if not (0 <= x < x+w <= 376 and 0 <= y < y+h <= 960):
            raise ValueError("invalid control bounds")
        if any(x < a+c and a < x+w and y < b+d and b < y+h for a, b, c, d in boxes.values()):
            raise ValueError("overlapping controls")
        boxes[token] = (x, y, w, h)
    if boxes.keys() != ACTIONS.keys():
        raise ValueError("missing control")
    return {ACTIONS[k]: box for k, box in boxes.items()}


@lru_cache(maxsize=1)
def touch_controls():
    try:
        return parse_controls(ET.parse(Path(__file__).with_name("r1_web_fans_web.svg")).getroot())
    except (ET.ParseError, OSError, KeyError, ValueError):
        return {}  # Fail closed until the installed template is repaired and reloaded.


def hit(group, point):
    x, y = point
    for (kind, action), (left, top, width, height) in touch_controls().items():
        if kind == group and left <= x < left+width and top <= y < top+height:
            return action
    return None
