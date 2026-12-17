"""
NOVA Phase A: Dynamic Action Loader
Auto-discovers and hot-loads Python action modules from `actions/`.
Each action module exposes:
  - TOOL_NAME: str
  - DESCRIPTION: str
  - PATTERNS: list[str | re.Pattern]
  - run(args: str) -> str
"""
import importlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
ACTIONS_DIR = BASE_DIR / "actions"

_LOADED_ACTIONS: Dict[str, ModuleType] = {}


def _compile_patterns(raw_patterns) -> List[re.Pattern]:
    compiled: List[re.Pattern] = []
    for pat in raw_patterns or ():
        if isinstance(pat, re.Pattern):
            compiled.append(pat)
        elif isinstance(pat, str) and pat.strip():
            compiled.append(re.compile(pat, re.IGNORECASE))
    return compiled


def reload_actions(actions_dir: Path = ACTIONS_DIR) -> Dict[str, ModuleType]:
    """Discover and hot-load all valid action modules from `actions/`."""
    global _LOADED_ACTIONS
    discovered: Dict[str, ModuleType] = {}

    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))

    if not actions_dir.exists() or not actions_dir.is_dir():
        _LOADED_ACTIONS = discovered
        return _LOADED_ACTIONS

    if "actions" not in sys.modules:
        try:
            importlib.import_module("actions")
        except Exception:
            pkg = ModuleType("actions")
            pkg.__path__ = [str(actions_dir)]
            sys.modules["actions"] = pkg

    for py_file in sorted(actions_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"actions.{py_file.stem}"
        try:
            if mod_name in sys.modules:
                mod = importlib.reload(sys.modules[mod_name])
            else:
                spec = importlib.util.spec_from_file_location(mod_name, str(py_file))
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)

            tool_name = getattr(mod, "TOOL_NAME", None)
            patterns = getattr(mod, "PATTERNS", None)
            runner = getattr(mod, "run", None)
            if isinstance(tool_name, str) and tool_name.strip() and patterns and callable(runner):
                discovered[tool_name.strip()] = mod
        except Exception as exc:
            print(f"[ActionLoader] Failed to load {py_file.name}: {exc}", flush=True)

    _LOADED_ACTIONS = discovered
    return _LOADED_ACTIONS


def get_loaded_actions() -> Dict[str, ModuleType]:
    if not _LOADED_ACTIONS:
        reload_actions()
    return _LOADED_ACTIONS


def list_actions() -> List[Dict[str, str]]:
    actions = get_loaded_actions()
    return [
        {
            "tool": name,
            "description": str(getattr(mod, "DESCRIPTION", "")),
        }
        for name, mod in actions.items()
    ]


def match_action(user_text: str) -> Optional[Tuple[str, ModuleType]]:
    """Return `(tool_name, module)` if `user_text` matches any loaded action's PATTERNS."""
    text = (user_text or "").strip()
    if not text:
        return None
    for tool_name, mod in get_loaded_actions().items():
        for regex in _compile_patterns(getattr(mod, "PATTERNS", [])):
            if regex.search(text):
                return tool_name, mod
    return None


def match_and_run_action(user_text: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Attempt to match and execute a local action module.
    Returns `(matched, tool_name, output_text)`.
    """
    matched = match_action(user_text)
    if not matched:
        return False, None, None
    tool_name, mod = matched
    try:
        output = mod.run(user_text)
        return True, tool_name, str(output)
    except Exception as exc:
        return True, tool_name, f"[{tool_name} error] {exc}"
