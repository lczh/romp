#!/usr/bin/env python3
"""The age tint answers its two ends without the formula (kernel/colormap.age_rgb, 2026-12-25): it says what the formula says."""
import math
import os
import random
import tempfile
import unittest

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load, as every module that loads romp's code does
os.environ.pop("ROMP_STATE_DIR", None)
cm = load_source("romp_colormap_ends", os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "kernel", "colormap.py"))


def formula(age, name):
    a = max(cm.FADE_LO, min(cm.FADE_HI, float(age)))
    f = (math.log(a) - math.log(cm.FADE_LO)) / (math.log(cm.FADE_HI) - math.log(cm.FADE_LO))
    return cm.ramp(1.0 - f, cm.stops_for(name))


class AgeTint(unittest.TestCase):
    def test_it_says_what_the_formula_says(self):
        r = random.Random(1)
        ages = [-5, 0, 119, 119.99999, 120, 120.0, 120.00001, 121, 345599, 345599.9999, 345600, 345600.0, 345601, 1e12, float("inf"), float("-inf"), float("nan"), True]
        ages += [r.uniform(0, 400000) for _ in range(4000)] + [r.randrange(400000) for _ in range(4000)]
        for name in (*cm.COLORMAPS, None, "no such map", "AURORA"):
            for age in ages:
                got = cm.age_rgb(age, name)
                self.assertEqual(got, formula(age, name), (age, name)); self.assertIs(type(got), tuple)


if __name__ == "__main__":
    unittest.main()
