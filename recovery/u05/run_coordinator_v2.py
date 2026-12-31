#!/usr/bin/env python3
"""Entry point for the reconstructed Coordinator / GateV2 control plane.

Origin: REIMPLEMENTED_FROM_API_CONTRACT (U05).  The original source files were
confirmed unrecoverable; this implementation follows the live 19090 / 19012 /
19000 API contract and the production orchestrator_prod_p2.json layout.
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from control_plane.coordinator import main


if __name__ == "__main__":
    raise SystemExit(main())
