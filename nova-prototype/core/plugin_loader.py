"""
NOVA Phase A: Drop-In Plugin Loader
Auto-discovers and hot-loads optional user plugins from `plugins/`.
"""
import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, List

BASE_DIR = Path(__file__).resolve().parent.parent
PLUGINS_DIR = BASE_DIR / "plugins"

_LOADED_PLUGINS: Dict[str, ModuleType] = {}


def reload_plugins(plugins_dir: Path = PLUGINS_DIR) -> Dict[str, ModuleType]:
    """Discover and hot-load Python plugin modules from `plugins/`."""
    global _LOADED_PLUGINS
    discovered: Dict[str, ModuleType] = {}

    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))

    if not plugins_dir.exists() or not plugins_dir.is_dir():
        _LOADED_PLUGINS = discovered
        return _LOADED_PLUGINS

    if "plugins" not in sys.modules:
        try:
            importlib.import_module("plugins")
        except Exception:
            pkg = ModuleType("plugins")
            pkg.__path__ = [str(plugins_dir)]
            sys.modules["plugins"] = pkg

    for py_file in sorted(plugins_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"plugins.{py_file.stem}"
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

            plugin_name = str(getattr(mod, "PLUGIN_NAME", py_file.stem))
            discovered[plugin_name] = mod
        except Exception as exc:
            print(f"[PluginLoader] Failed to load {py_file.name}: {exc}", flush=True)

    _LOADED_PLUGINS = discovered
    return _LOADED_PLUGINS


def get_loaded_plugins() -> Dict[str, ModuleType]:
    if not _LOADED_PLUGINS:
        reload_plugins()
    return _LOADED_PLUGINS


def list_plugins() -> List[Dict[str, str]]:
    plugins = get_loaded_plugins()
    return [
        {
            "plugin": name,
            "description": str(getattr(mod, "DESCRIPTION", "")),
        }
        for name, mod in plugins.items()
    ]
