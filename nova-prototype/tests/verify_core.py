"""
Automated Core Router Verification Suite (tests/verify_core.py)
Validates deterministic routing order, strict response contract, zero LLM/search leakage,
action_loader dispatch, browser intent, and context-injected LLM fallback.
"""
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import nova_hud
from core import action_loader
from core.router import route_command


def _assert_contract(res: dict) -> None:
    for key in ("ok", "source", "text", "data", "requires_approval"):
        assert key in res, f"Missing contract key {key!r} in {res}"
    assert isinstance(res["ok"], bool)
    assert isinstance(res["source"], str)
    assert isinstance(res["text"], str)
    assert isinstance(res["data"], dict)
    assert isinstance(res["requires_approval"], bool)


def main() -> int:
    action_loader.reload_actions()
    results = []

    with tempfile.TemporaryDirectory() as td:
        tmp_db = Path(td) / "verify_core.db"
        orig_hud_db = nova_hud.DB_PATH
        nova_hud.DB_PATH = str(tmp_db)
        nova_hud.init_conversation_db()

        try:
            # 1. "whats the time now?" -> clock, real local time, zero LLM call
            try:
                with patch("core.router.free_web_search", side_effect=AssertionError("Search called on clock!")):
                    r1 = route_command(
                        "whats the time now?",
                        db_path=tmp_db,
                        llm_fn=lambda *_: (_ for _ in ()).throw(AssertionError("LLM called on clock!")),
                    )
                _assert_contract(r1)
                assert r1["ok"] is True and r1["source"] == "clock"
                assert str(datetime.now().year) in r1["text"] and "[insert" not in r1["text"]
                results.append(("1. Live clock ('whats the time now?')", "PASS", f"source={r1['source']}"))
            except Exception as exc:
                results.append(("1. Live clock ('whats the time now?')", "FAIL", str(exc)))

            # 2. "schedule an alarm for 4:20 pm today" -> alarm, zero web search
            try:
                with patch("core.router.free_web_search", side_effect=AssertionError("Search called on alarm!")), \
                     patch("core.router.register_windows_alarm", return_value="[dry-run] Windows Task Scheduler OK"):
                    r2 = route_command("schedule an alarm for 4:20 pm today", db_path=tmp_db)
                _assert_contract(r2)
                assert r2["ok"] is True and r2["source"] == "alarm"
                assert "4:20 PM" in r2["text"]
                results.append(("2. Alarm ('schedule an alarm for 4:20 pm today')", "PASS", f"source={r2['source']}"))
            except Exception as exc:
                results.append(("2. Alarm ('schedule an alarm for 4:20 pm today')", "FAIL", str(exc)))

            # 3. "activate coding mode" -> workspace_matrix (source="action")
            try:
                with patch("win_bridge.launch_on_windows", return_value="[dry-run] launched"), \
                     patch("win_bridge.control_windows_system", return_value="[dry-run] audio"), \
                     patch("win_bridge._run_ps_encoded", return_value=(0, "OK", "")):
                    r3 = route_command("activate coding mode", db_path=tmp_db)
                _assert_contract(r3)
                assert r3["ok"] is True and r3["source"] == "action"
                assert r3["data"].get("action_name") == "workspace_matrix"
                results.append(("3. Workspace Matrix ('activate coding mode')", "PASS", f"source={r3['source']}"))
            except Exception as exc:
                results.append(("3. Workspace Matrix ('activate coding mode')", "FAIL", str(exc)))

            # 4. "chronos session status" -> chronos_predictive (source="action")
            try:
                with patch("win_bridge._run_ps_encoded", return_value=(0, "VS Code", "")):
                    r4 = route_command("chronos session status", db_path=tmp_db)
                _assert_contract(r4)
                assert r4["ok"] is True and r4["source"] == "action"
                assert r4["data"].get("action_name") == "chronos_predictive"
                assert "Chronos Predictive Watchdog" in r4["text"]
                results.append(("4. Chronos Watchdog ('chronos session status')", "PASS", f"source={r4['source']}"))
            except Exception as exc:
                results.append(("4. Chronos Watchdog ('chronos session status')", "FAIL", str(exc)))

            # 5. "go to github.com" -> _parse_browser_intent (source="browser")
            try:
                r5 = route_command("go to github.com", db_path=tmp_db)
                _assert_contract(r5)
                assert r5["ok"] is True and r5["source"] == "browser"
                assert r5["requires_approval"] is True
                assert r5["data"]["gate"]["url"] == "https://github.com"
                results.append(("5. Browser Intent ('go to github.com')", "PASS", f"source={r5['source']}"))
            except Exception as exc:
                results.append(("5. Browser Intent ('go to github.com')", "FAIL", str(exc)))

            # 6. General chat -> LLM fallback with live date/time & loaded actions injected in system prompt
            try:
                captured_msgs = []

                def fake_llm(messages, num_ctx):
                    captured_msgs.extend(messages)
                    return "Hello! Everything is operational."

                r6 = route_command(
                    "Explain why modular routers help maintainability.",
                    db_path=tmp_db,
                    execute_llm=True,
                    llm_fn=fake_llm,
                    tool_llm_fn=lambda *_: '{"tool": "chat", "args": {"reply": ""}}',
                )
                _assert_contract(r6)
                assert r6["ok"] is True and r6["source"] == "llm"
                sys_prompt = captured_msgs[0]["content"]
                assert str(datetime.now().year) in sys_prompt
                assert ("Native Windows 11" in sys_prompt or "Windows 11 + WSL2" in sys_prompt)
                assert "workspace_matrix" in sys_prompt
                results.append(("6. General Chat (Context-injected LLM)", "PASS", f"source={r6['source']}"))
            except Exception as exc:
                results.append(("6. General Chat (Context-injected LLM)", "FAIL", str(exc)))

            # 7. Fuzzy typo fast-path: "set an alam for 11:20 am" -> source="alarm"
            try:
                with patch("core.router.free_web_search", side_effect=AssertionError("Search called on fuzzy alarm!")), \
                     patch("core.router.register_windows_alarm", return_value="[dry-run] Windows Task Scheduler OK"):
                    r7 = route_command("set an alam for 11:20 am", db_path=tmp_db)
                _assert_contract(r7)
                assert r7["ok"] is True and r7["source"] == "alarm"
                assert "11:20 AM" in r7["text"]
                results.append(("7. Fuzzy Typo ('set an alam for 11:20 am')", "PASS", f"source={r7['source']}"))
            except Exception as exc:
                results.append(("7. Fuzzy Typo ('set an alam for 11:20 am')", "FAIL", str(exc)))

            # 8. Novel OS order -> live LLM tool-calling selects run_shell / tool & executes + destructive Safety Gate check
            try:
                r8 = route_command(
                    "check how much free disk space I have on C drive",
                    db_path=tmp_db,
                )
                _assert_contract(r8)
                assert r8["ok"] is True and r8["source"] == "os"
                assert "cannot" not in r8["text"].lower() and "can't" not in r8["text"].lower()
                assert r8["requires_approval"] is False

                r8_danger = route_command(
                    "delete temp files",
                    db_path=tmp_db,
                    tool_llm_fn=lambda *_: r'{"tool": "run_shell", "args": {"shell": "powershell", "command": "Remove-Item C:\\Temp\\test.tmp"}}',
                )
                _assert_contract(r8_danger)
                assert r8_danger["requires_approval"] is True and r8_danger["data"]["gate"]["kind"] == "run_shell"
                results.append(("8. Novel OS Order + Destructive Shell Gate", "PASS", f"source={r8['source']}"))
            except Exception as exc:
                results.append(("8. Novel OS Order + Destructive Shell Gate", "FAIL", str(exc)))
        finally:
            nova_hud.DB_PATH = orig_hud_db

    print("\n=== NOVA CORE ROUTER VERIFICATION SUMMARY ===")
    print(f"{'Test Case':<48} | {'Status':<6} | Detail")
    print("-" * 80)
    failures = 0
    for name, status, detail in results:
        if status != "PASS":
            failures += 1
        print(f"{name:<48} | {status:<6} | {detail}")
    print("-" * 80)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
