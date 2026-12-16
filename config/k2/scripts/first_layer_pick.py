#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Judge the first-layer test pads in the toolhead camera's photos.

Each pad is five touching lines printed at one Z offset. While the nozzle
is low the pad stays at its widest, the plastic having nowhere else to go;
once the nozzle rises past the right height the pad starts to narrow. The
pick is the first pad after the widest that is 2.5% narrower than it. Fitted
on three runs (PLA, PETG twice), where it matched the user's own pick.

Only Pillow is needed (the K2's python3 has no numpy). Klipper's
first_layer module runs `judge` and reads the JSON line it prints.

  first_layer_pick.py judge MATERIAL BASE STEPS [--layout row|column] [--dir D]
  first_layer_pick.py save MATERIAL VALUE [CONFIG]   write overrides.cfg
"""

import json
import os
import re
import sys

from PIL import Image

CONFIG = "/mnt/UDISK/printer_data/config"
KNEE = 0.975
PX_PER_MM = 49.0          # toolhead camera at Z 11


def _profiles(img, bands):
    """Per column, the median brightness and median warmth ((R+G)/2 - B)
    over the given row bands. A median ignores the plate's bright specks.
    White filament stands out by brightness, coloured filament by warmth."""
    w = img.width
    luma = [[] for _ in range(w)]
    warm = [[] for _ in range(w)]
    for top, bottom in bands:
        band = img.crop((0, top, w, bottom)).resize((w, 20), Image.BOX)
        data = band.load()
        for x in range(w):
            for y in range(20):
                r, g, b = data[x, y]
                luma[x].append((r * 299 + g * 587 + b * 114) // 1000)
                warm[x].append((r + g) / 2 - b)
    out = []
    for cols in (luma, warm):
        prof = [sorted(c)[len(c) // 2] for c in cols]
        smooth = []
        for x in range(w):
            lo, hi = max(0, x - 3), min(w, x + 4)
            smooth.append(sum(prof[lo:hi]) / (hi - lo))
        out.append(smooth)
    return out


def pad_width(path, layout="row"):
    """Width of the pad in the photo, across its lines: from the steepest
    rise to the steepest fall around it, in whichever signal (brightness or
    warmth) shows the sharper edges for this filament.

    column: pads run front to back; the photo is aimed at the pad, which
            stands near column 820, with neighbours left and right.
    row:    pads run left to right along the front of the bed; the pad is a
            horizontal band whose height in the frame depends on the
            camera's exact offset, so it is found rather than assumed. The
            photo is turned a quarter turn so the same column code applies,
            sampling along the pad clear of the light's glare at its middle.
    """
    img = Image.open(path).convert("RGB")
    if layout == "row":
        img = img.transpose(Image.Transpose.ROTATE_90)
        bands = ((340, 620), (980, 1260))   # along the 20 mm pad
    else:
        bands = ((0, 300), (850, 1150))
    best = None
    for p in _profiles(img, bands):
        if layout == "row":
            center = max(range(200, len(p) - 200), key=lambda x: p[x])
        else:
            center = 820
        d = [0.0] + [(p[x + 1] - p[x - 1]) / 2
                     for x in range(1, len(p) - 1)] + [0.0]
        left = max(range(max(1, center - 220), center - 15), key=lambda x: d[x])
        right = min(range(center + 15, min(len(p) - 1, center + 220)),
                    key=lambda x: d[x])
        span = max(p) - min(p) or 1
        strength = min(d[left], -d[right]) / span
        if best is None or strength > best[0]:
            best = (strength, (right - left) / PX_PER_MM)
    width = best[1]
    return width if 1.5 <= width <= 4.0 else None


def pick(widths):
    """First pad after the widest that is KNEE narrower than it. The widest
    is judged on each pad's median with its neighbours, so one pad spoiled by
    a blob or a skip cannot set the reference."""
    if sum(w is not None for w in widths) < 5:
        return None, "too few pads measured"
    smoothed = []
    for i in range(len(widths)):
        near = [w for w in widths[max(0, i - 1):i + 2] if w is not None]
        # An end pad has one neighbour: take the lower of the two.
        smoothed.append(sorted(near)[(len(near) - 1) // 2]
                        if widths[i] is not None else None)
    imax = max((i for i in range(len(widths)) if smoothed[i] is not None),
               key=lambda i: smoothed[i])
    limit = KNEE * smoothed[imax]
    for i in range(imax + 1, len(widths)):
        if widths[i] is not None and widths[i] <= limit:
            return i, None
    return None, "no pad narrowed enough: the test range is too low"


def cmd_judge(material, base, steps, layout, folder):
    material = material.lower()
    steps = [float(s) for s in steps.split(",")]
    widths = []
    for i in range(len(steps)):
        path = os.path.join(folder, "%s_l%d_z11.0.jpg" % (material, i))
        try:
            widths.append(pad_width(path, layout) if os.path.isfile(path) else None)
        except Exception:
            widths.append(None)
    best, problem = pick(widths)
    result = {"widths": [None if w is None else round(w, 3) for w in widths],
              "pick": best, "problem": problem}
    if best is not None:
        result["value"] = round(base + steps[best], 3)
    print(json.dumps(result))
    return 0


def cmd_save(material, value, config=CONFIG):
    material = material.lower()
    value = float(value)
    path = os.path.join(config, "overrides.cfg")
    with open(path, encoding="utf-8") as f:
        lines = f.read().split("\n")
    key = re.compile(r"^variable_offset_%s\s*:" % re.escape(material), re.I)
    section = None
    insert_at = None
    for i, line in enumerate(lines):
        if line.startswith("["):
            section = line.strip()
            continue
        if section != "[gcode_macro _START_PRINT_VARS]":
            continue
        if key.match(line):
            lines[i] = "variable_offset_%s: %.3f" % (material, value)
            break
        if line.lower().startswith("variable_offset_") or insert_at is None:
            insert_at = i + 1
    else:
        if insert_at is None:
            lines += ["", "[gcode_macro _START_PRINT_VARS]", "gcode:"]
            insert_at = len(lines) - 1
        lines.insert(insert_at, "variable_offset_%s: %.3f" % (material, value))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("variable_offset_%s: %.3f" % (material, value))
    return 0


def main(argv):
    args = argv[1:]
    if len(args) >= 4 and args[0] == "judge":
        layout, folder = "row", os.path.join(CONFIG, "first_layer")
        rest = args[4:]
        while rest:
            flag = rest.pop(0)
            if flag == "--layout" and rest:
                layout = rest.pop(0)
            elif flag == "--dir" and rest:
                folder = rest.pop(0)
        return cmd_judge(args[1], float(args[2]), args[3], layout, folder)
    if len(args) >= 3 and args[0] == "save":
        return cmd_save(args[1], args[2], *(args[3:4]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
