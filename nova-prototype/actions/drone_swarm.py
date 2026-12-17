"""
NOVA Phase B Action: Drone Swarm
Lightweight parallel sub-agent worker runner using ThreadPoolExecutor to execute
multi-part research or system tasks concurrently and return a consolidated briefing.
"""
import concurrent.futures
import re
from typing import Callable, List, Tuple

from tools_os import free_web_search

TOOL_NAME = "drone_swarm"
DESCRIPTION = "Execute multi-part research or system tasks concurrently across parallel worker threads."

PATTERNS = [
    re.compile(r"^\s*(?:drone\s+swarm|swarm\s+research|parallel\s+tasks?|dispatch\s+drones)\s*[:\-]?\s*(.+)$", re.IGNORECASE),
]


def _split_subtasks(raw_args: str) -> List[str]:
    stripped = re.sub(
        r"^\s*(?:drone\s+swarm|swarm\s+research|parallel\s+tasks?|dispatch\s+drones)\s*[:\-]?\s*",
        "",
        (raw_args or "").strip(),
        flags=re.IGNORECASE,
    )
    parts = [p.strip() for p in re.split(r"\s*(?:;|\||\band\b)\s*", stripped) if p.strip()]
    return parts[:6] if parts else []


def _execute_single_drone(task: str, search_fn: Callable[[str], str] = free_web_search) -> Tuple[str, str]:
    low = task.lower()
    if any(k in low for k in ("battery", "wifi", "ram", "cpu", "session", "window")):
        from actions import chronos_predictive
        return task, chronos_predictive.get_status()
    result = search_fn(task, max_results=3) if search_fn is free_web_search else search_fn(task)
    return task, result


def run(args: str, worker_fn: Callable[[str], Tuple[str, str]] | None = None) -> str:
    tasks = _split_subtasks(args)
    if not tasks:
        return "[Drone Swarm] Provide 2+ tasks separated by ';', '|', or 'and'."

    runner = worker_fn or _execute_single_drone
    results: List[Tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
        future_map = {pool.submit(runner, t): t for t in tasks}
        for fut in concurrent.futures.as_completed(future_map):
            task_label = future_map[fut]
            try:
                res = fut.result(timeout=20)
                if isinstance(res, tuple) and len(res) == 2:
                    results.append(res)
                else:
                    results.append((task_label, str(res)))
            except Exception as exc:
                results.append((task_label, f"Drone error: {exc}"))

    lines = [f"[Drone Swarm // {len(results)} Parallel Worker(s) Completed]"]
    for idx, (t, out) in enumerate(results, start=1):
        lines.append(f"\n--- Drone {idx}: {t} ---\n{out}")
    return "\n".join(lines)
