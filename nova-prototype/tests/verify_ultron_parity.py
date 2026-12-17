"""
Ultron-Parity Full Verification Suite (tests/verify_ultron_parity.py)
Validates:
  1. core.action_loader discovers all 10 actions.
  2. cerebro_memory store + fuzzy recall roundtrip passes.
  3. Optional hardware modules (gesture_control, iot_overlord, voice_matrix, sentry_protocol)
     degrade gracefully without crashing.
  4. Existing tests/verify_core.py still passes 8/8.
"""
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core import action_loader, tts
from core.router import route_command
from memory.cerebro_graph import CerebroGraph
from actions import cerebro_memory, gesture_control, iot_overlord, sentry_protocol, voice_matrix
from tests import verify_core


def main() -> int:
    # 1. Discover all 10 actions
    actions = action_loader.reload_actions()
    expected_10 = {
        "chronos_predictive",
        "workspace_matrix",
        "cerebro_memory",
        "self_evolution",
        "web_autopilot",
        "drone_swarm",
        "gesture_control",
        "voice_matrix",
        "sentry_protocol",
        "iot_overlord",
    }
    missing = expected_10 - set(actions.keys())
    assert not missing, f"Missing actions in action_loader: {missing} (found: {sorted(actions.keys())})"
    print(f"1. action_loader discovered all {len(actions)} actions: {sorted(actions.keys())}")

    # 2. Cerebro store + fuzzy recall roundtrip
    with tempfile.TemporaryDirectory() as td:
        g = CerebroGraph(Path(td) / "ultron_cerebro_test.db")
        s1 = cerebro_memory.run("remember Anurag built NOVA on WSL2 with RapidOCR", graph=g)
        assert "Stored" in s1 or "Memorized" in s1, s1
        rec = cerebro_memory.run("recall WSL2 RapidOCR", graph=g)
        assert "Anurag" in rec and "RapidOCR" in rec, rec
        print("2. cerebro_memory store + fuzzy recall roundtrip: PASS")

    # 3. Graceful degradation of optional hardware / IoT / Vocal / Sentry modules
    g_out = gesture_control.run("gesture control status")
    assert "[Gesture Control]" in g_out, g_out

    orig_url = os.environ.pop("NOVA_HA_URL", None)
    orig_tok = os.environ.pop("NOVA_HA_TOKEN", None)
    try:
        iot_out = iot_overlord.run("set lights to crimson")
        assert "Unconfigured" in iot_out and "crimson" in iot_out, iot_out
        # Also verify routing through core/router.py hits iot_overlord
        r_iot = route_command("set room lights to cyan")
        assert r_iot["ok"] and r_iot["source"] == "action" and r_iot["data"]["action_name"] == "iot_overlord", r_iot
    finally:
        if orig_url is not None:
            os.environ["NOVA_HA_URL"] = orig_url
        if orig_tok is not None:
            os.environ["NOVA_HA_TOKEN"] = orig_tok

    v_out = voice_matrix.run("voice matrix ultron")
    assert "ultron" in v_out and "0.85" in v_out, v_out
    sine = np.sin(2 * np.pi * 220 * np.linspace(0, 0.05, 1102, dtype=np.float32))
    warped = tts.apply_vocal_dsp(sine, sample_rate=22050, intensity=0.85)
    assert warped.shape == sine.shape and np.isfinite(warped).all()

    s_out = sentry_protocol.run("sentry status")
    assert "[Sentry Protocol" in s_out, s_out
    print("3. Optional hardware/IoT/DSP/Sentry graceful degradation: PASS")

    # 4. Existing tests/verify_core.py still passes 8/8
    rc = verify_core.main()
    assert rc == 0, f"verify_core.py failed with exit code {rc}"
    print("4. Existing tests/verify_core.py (8/8): PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
