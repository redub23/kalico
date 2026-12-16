#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Judge FIRST_LAYER_CAL's pad photos and pick a first-layer Z offset.

Each pad is five touching lines printed at one Z offset. While the nozzle
is low the pad stays at its widest, the plastic having nowhere else to go;
once the nozzle rises past the right height the pad starts to narrow. The
pick is the first pad after the widest that is 2.5% narrower than it. Fitted
on three runs (PLA, PETG twice), where it matched the user's own pick.

Only Pillow is needed (the K2's python3 has no numpy).

  first_layer_pick.py pick MATERIAL BASE STEPS [DIR]   judge, then prompt
  first_layer_pick.py save MATERIAL VALUE [CONFIG]     write overrides.cfg
"""

import json
import os
import re
import sys
import urllib.request

from PIL import Image

CONFIG = "/mnt/UDISK/printer_data/config"
KNEE = 0.975
PX_PER_MM = 49.0          # toolhead camera at Z 11
CENTER = 820              # pad column the photo is aimed at
ROW_BANDS = ((0, 300), (850, 1150))   # clear of the light's glare


def profiles(path):
    """Per column, the median brightness and median warmth ((R+G)/2 - B)
    over the glare-free rows. A median ignores the plate's bright specks.
    White filament stands out by brightness, coloured filament by warmth."""
    img = Image.open(path).convert("RGB")
    w = img.width
    luma = [[] for _ in range(w)]
    warm = [[] for _ in range(w)]
    for top, bottom in ROW_BANDS:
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


def _median(values):
    values = sorted(values)
    return values[len(values) // 2]


def pad_width(path):
    """Width of the pad the photo is aimed at: from the steepest rise left
    of it to the steepest fall right of it, in whichever signal (brightness
    or warmth) shows the sharper edges for this filament."""
    best = None
    for p in profiles(path):
        d = [0.0] + [(p[x + 1] - p[x - 1]) / 2
                     for x in range(1, len(p) - 1)] + [0.0]
        left = max(range(CENTER - 260, CENTER - 20), key=lambda x: d[x])
        right = min(range(CENTER + 20, CENTER + 220), key=lambda x: d[x])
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
    valid = [w is not None for w in widths]
    if sum(valid) < 5:
        return None, "too few pads measured"
    smoothed = []
    for i in range(len(widths)):
        near = [w for w in widths[max(0, i - 1):i + 2] if w is not None]
        # An end pad has one neighbour: take the lower of the two.
        smoothed.append(sorted(near)[(len(near) - 1) // 2] if widths[i] is not None else None)
    imax = max((i for i in range(len(widths)) if smoothed[i] is not None),
               key=lambda i: smoothed[i])
    limit = KNEE * smoothed[imax]
    for i in range(imax + 1, len(widths)):
        if widths[i] is not None and widths[i] <= limit:
            return i, None
    return None, "no pad narrowed enough: the test range is too low"


def moonraker(script):
    req = urllib.request.Request(
        "http://127.0.0.1:7125/printer/gcode/script",
        data=json.dumps({"script": script}).encode(),
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def respond(lines):
    moonraker("\n".join('RESPOND TYPE=command MSG="%s"' % l for l in lines))


def cmd_pick(material, base, steps, folder):
    material = material.lower()
    steps = [float(s) for s in steps.split(",")]
    widths = []
    for i in range(len(steps)):
        path = os.path.join(folder, "%s_l%d_z11.0.jpg" % (material, i))
        widths.append(pad_width(path) if os.path.isfile(path) else None)
    best, problem = pick(widths)
    report = ", ".join(
        "l%d %s" % (i, "?" if w is None else "%.2f" % w)
        for i, w in enumerate(widths))
    moonraker('RESPOND MSG="First-layer widths (mm): %s"' % report)
    if best is None:
        moonraker('RESPOND TYPE=error MSG="No pick: %s"' % problem)
        return 1
    value = round(base + steps[best], 3)
    respond([
        "action:prompt_begin First-layer result: %s" % material.upper(),
        "action:prompt_text The camera picks pad l%d: Z offset %.3f "
        "(now %.3f)." % (best, value, base),
        "action:prompt_text Save writes variable_offset_%s to overrides.cfg "
        "and restarts Klipper." % material,
        "action:prompt_footer_button Cancel|RESPOND TYPE=command "
        "MSG=action:prompt_end|secondary",
        "action:prompt_footer_button Save|_FLC_SAVE MATERIAL=%s VALUE=%.3f"
        "|primary" % (material, value),
        "action:prompt_show",
    ])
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
    if len(argv) >= 4 and argv[1] == "pick":
        folder = argv[5] if len(argv) > 5 else os.path.join(CONFIG, "first_layer")
        return cmd_pick(argv[2], float(argv[3]), argv[4], folder)
    if len(argv) >= 4 and argv[1] == "save":
        return cmd_save(argv[2], argv[3], *(argv[4:5]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
