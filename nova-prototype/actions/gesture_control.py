"""
NOVA Phase C Action: Project Minority (Gesture Control)
Optional OpenCV YCrCb webcam hand-tracking:
  - open_palm -> wake HUD
  - fist      -> lock workstation
  - swipe     -> previous / next media track
  - peace     -> play / pause media
  - hand height -> volume control
Gracefully degrades if OpenCV (`cv2`) or a webcam is unavailable.
"""
import os
import re
import threading
import time
from typing import Optional, Tuple

import win_bridge

TOOL_NAME = "gesture_control"
DESCRIPTION = "Optional OpenCV YCrCb webcam hand-tracking (palm wake, fist lock, swipe tracks, peace play/pause, height volume)."

PATTERNS = [
    re.compile(
        r"^\s*(?:start|enable|stop|disable|check|status)?\s*(?:gesture\s+control|hand\s+tracking|gestures|minority\s+report)\b",
        re.IGNORECASE,
    ),
]

_GESTURE_THREAD: Optional[threading.Thread] = None
_GESTURE_STOP = threading.Event()
_GESTURE_LOCK = threading.Lock()
_LAST_GESTURE = "none"


def probe_camera(camera_index: int = 0) -> Tuple[bool, str]:
    """Check whether OpenCV and a working webcam are available without crashing."""
    try:
        import cv2  # type: ignore
    except ImportError:
        return False, "OpenCV (cv2) not installed in .venv — gesture control unavailable (graceful standby)."

    cap = None
    try:
        if hasattr(cv2, "utils") and hasattr(cv2.utils, "logging"):
            cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_SILENT)
        cap = cv2.VideoCapture(camera_index)
        if not cap or not cap.isOpened():
            return False, f"No accessible webcam detected at index {camera_index} (graceful standby)."
        ok, _ = cap.read()
        if not ok:
            return False, f"Webcam index {camera_index} opened but returned no frames."
        return True, f"Webcam index {camera_index} ready with OpenCV {cv2.__version__}."
    except Exception as exc:
        return False, f"Webcam probe error: {exc}"
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def _send_media_key(vk_code: int) -> None:
    if not os.path.exists(win_bridge.POWERSHELL_EXE):
        return
    ps_cmd = (
        "$w = New-Object -ComObject WScript.Shell; "
        f"$w.SendKeys([char]{vk_code})"
    )
    try:
        win_bridge._run_ps_encoded(ps_cmd, timeout=4)
    except Exception:
        pass


def _dispatch_gesture_event(gesture: str, norm_y: float) -> None:
    global _LAST_GESTURE
    _LAST_GESTURE = gesture
    if gesture == "fist":
        if os.path.exists(win_bridge.POWERSHELL_EXE):
            try:
                win_bridge._run_ps_encoded("rundll32.exe user32.dll,LockWorkStation", timeout=4)
            except Exception:
                pass
    elif gesture == "peace":
        _send_media_key(179)  # VK_MEDIA_PLAY_PAUSE
    elif gesture == "swipe_left":
        _send_media_key(177)  # VK_MEDIA_PREV_TRACK
    elif gesture == "swipe_right":
        _send_media_key(176)  # VK_MEDIA_NEXT_TRACK
    elif gesture == "open_palm":
        if norm_y < 0.30:
            win_bridge.control_windows_system("volume_up")
        elif norm_y > 0.72:
            win_bridge.control_windows_system("volume_down")


def _gesture_loop(camera_index: int = 0) -> None:
    try:
        import cv2  # type: ignore
        import numpy as np
    except ImportError:
        return

    cap = cv2.VideoCapture(camera_index)
    if not cap or not cap.isOpened():
        return

    prev_x: Optional[float] = None
    last_trigger = 0.0
    try:
        while not _GESTURE_STOP.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                time.sleep(0.05)
                continue

            h, w = frame.shape[:2]
            ycrcb = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb)
            mask = cv2.inRange(
                ycrcb,
                np.array([0, 133, 77], dtype=np.uint8),
                np.array([255, 173, 127], dtype=np.uint8),
            )
            mask = cv2.GaussianBlur(mask, (5, 5), 0)
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not contours:
                time.sleep(0.04)
                continue

            largest = max(contours, key=cv2.contourArea)
            area = cv2.contourArea(largest)
            if area < 4500:
                time.sleep(0.04)
                continue

            M = cv2.moments(largest)
            if M["m00"] <= 0:
                continue
            cx = M["m10"] / M["m00"]
            cy = M["m01"] / M["m00"]
            norm_y = cy / max(1, h)

            now = time.time()
            if prev_x is not None and (now - last_trigger) > 1.2:
                dx = (cx - prev_x) / max(1, w)
                if dx > 0.22:
                    _dispatch_gesture_event("swipe_right", norm_y)
                    last_trigger = now
                elif dx < -0.22:
                    _dispatch_gesture_event("swipe_left", norm_y)
                    last_trigger = now
            prev_x = cx

            hull_idx = cv2.convexHull(largest, returnPoints=False)
            finger_gaps = 0
            if hull_idx is not None and len(hull_idx) > 3:
                defects = cv2.convexityDefects(largest, hull_idx)
                if defects is not None:
                    for i in range(defects.shape[0]):
                        _, _, _, depth = defects[i, 0]
                        if depth > 9000:
                            finger_gaps += 1

            if (now - last_trigger) > 1.5:
                if finger_gaps >= 4:
                    _dispatch_gesture_event("open_palm", norm_y)
                    last_trigger = now
                elif finger_gaps == 1:
                    _dispatch_gesture_event("peace", norm_y)
                    last_trigger = now
                elif finger_gaps == 0 and area > 7000:
                    _dispatch_gesture_event("fist", norm_y)
                    last_trigger = now
            time.sleep(0.03)
    finally:
        cap.release()


def start_gesture_tracking(camera_index: int = 0) -> str:
    global _GESTURE_THREAD
    with _GESTURE_LOCK:
        if _GESTURE_THREAD and _GESTURE_THREAD.is_alive():
            return f"[Gesture Control] Already active (last={_LAST_GESTURE})."
        ok, msg = probe_camera(camera_index)
        if not ok:
            return f"[Gesture Control] {msg}"
        _GESTURE_STOP.clear()
        _GESTURE_THREAD = threading.Thread(target=_gesture_loop, args=(camera_index,), daemon=True)
        _GESTURE_THREAD.start()
        return f"[Gesture Control] Started YCrCb hand-tracking ({msg})."


def stop_gesture_tracking() -> str:
    _GESTURE_STOP.set()
    return "[Gesture Control] Stopped hand-tracking loop."


def run(args: str) -> str:
    low = (args or "").lower()
    if any(k in low for k in ("stop", "disable", "off")):
        return stop_gesture_tracking()
    if any(k in low for k in ("status", "check", "probe")):
        ok, msg = probe_camera()
        running = bool(_GESTURE_THREAD and _GESTURE_THREAD.is_alive())
        return f"[Gesture Control] Running={running} | {msg} | Last={_LAST_GESTURE}"
    return start_gesture_tracking()
