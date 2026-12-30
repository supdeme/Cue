from __future__ import annotations

import os
import sys
from pathlib import Path

STAGING_ROOT = str(Path(__file__).resolve().parents[1])

if sys.path[:1] != [STAGING_ROOT]:
    while STAGING_ROOT in sys.path:
        sys.path.remove(STAGING_ROOT)
    sys.path.insert(0, STAGING_ROOT)

existing_pp = os.environ.get("PYTHONPATH", "")
pp_parts = [p for p in existing_pp.split(os.pathsep) if p and p != STAGING_ROOT]
os.environ["PYTHONPATH"] = os.pathsep.join([STAGING_ROOT, *pp_parts])

for _mod_name in [k for k in sys.modules if k == "cinebridge" or k.startswith("cinebridge.")]:
    _mod = sys.modules.get(_mod_name)
    _mod_file = getattr(_mod, "__file__", "") or ""
    if _mod_file and not os.path.abspath(_mod_file).startswith(STAGING_ROOT + os.sep):
        sys.modules.pop(_mod_name, None)
