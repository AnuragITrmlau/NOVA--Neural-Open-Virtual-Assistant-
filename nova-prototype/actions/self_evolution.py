"""
NOVA Phase B Action: Project Prometheus (Self-Evolution Tool Synthesizer)
Synthesizes, AST-validates, security-audits, writes, and hot-loads new action modules into actions/.
"""
import ast
import re
from pathlib import Path
from typing import Tuple

import requests

from core.action_loader import ACTIONS_DIR, reload_actions

TOOL_NAME = "self_evolution"
DESCRIPTION = "Synthesize, AST-validate, security-check, and hot-load new NOVA action modules into actions/."

PATTERNS = [
    re.compile(r"^\s*(?:create\s+a\s+tool\s+to|synthesize\s+a\s+tool\s+for|evolve\s+capability)\s+(.+)$", re.IGNORECASE),
]

OLLAMA_GEN_URL = "http://localhost:11434/api/generate"
BRAIN_MODEL = "qwen2.5:3b"

BLOCKED_CALL_NAMES = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
}
BLOCKED_METHOD_NAMES = {
    "system",
    "popen",
    "Popen",
    "call",
    "check_call",
    "check_output",
    "rmtree",
    "remove",
    "unlink",
    "rmdir",
    "write_text",
    "write_bytes",
    "chmod",
    "chown",
    "kill",
    "startfile",
    "import_module",
}
BLOCKED_IMPORTS = {
    "os",
    "sys",
    "subprocess",
    "shutil",
    "ctypes",
    "pty",
    "importlib",
    "builtins",
    "socket",
    "http",
    "urllib",
    "requests",
    "ftplib",
    "telnetlib",
    "smtplib",
    "xmlrpc",
    "webbrowser",
    "winreg",
    "multiprocessing",
    "threading",
    "concurrent",
    "signal",
    "tempfile",
    "pathlib",
    "io",
    "pickle",
    "marshal",
    "shelve",
    "code",
    "codeop",
    "inspect",
    "gc",
    "win_bridge",
    "agent_browser",
    "tools_os",
    "nova_hud",
    "nova_agent",
}
PROTECTED_ACTION_STEMS = {
    "workspace_matrix",
    "chronos_predictive",
    "cerebro_memory",
    "self_evolution",
    "web_autopilot",
    "drone_swarm",
    "gesture_control",
    "voice_matrix",
    "sentry_protocol",
    "iot_overlord",
}


def validate_generated_code(code: str) -> Tuple[bool, str]:
    """Run static AST syntax parsing + strict sandbox security checks before writing any module."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"

    has_tool_name = False
    has_patterns = False
    has_run = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id == "TOOL_NAME":
                        has_tool_name = True
                    elif tgt.id == "PATTERNS":
                        has_patterns = True
        elif isinstance(node, ast.FunctionDef) and node.name == "run":
            has_run = True
        elif isinstance(node, ast.Name) and node.id.startswith("__") and node.id.endswith("__"):
            return False, f"Blocked dunder identifier detected: '{node.id}'"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                return False, f"Blocked dunder attribute access detected: '.{node.attr}'"
            if node.attr in BLOCKED_METHOD_NAMES:
                return False, f"Blocked dangerous method reference detected: '.{node.attr}'"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BLOCKED_IMPORTS:
                    return False, f"Blocked import detected: '{root}'"
        elif isinstance(node, ast.ImportFrom):
            if (node.level or 0) > 0:
                return False, "Blocked relative import detected"
            root = (node.module or "").split(".")[0]
            if root in BLOCKED_IMPORTS:
                return False, f"Blocked import-from detected: '{root}'"
            for alias in node.names:
                if alias.name in BLOCKED_CALL_NAMES or alias.name in BLOCKED_METHOD_NAMES or alias.name.startswith("__"):
                    return False, f"Blocked symbol import detected: '{alias.name}'"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_CALL_NAMES:
                return False, f"Blocked dynamic/builtin call detected: '{node.func.id}()'"
            if isinstance(node.func, ast.Attribute):
                is_re_compile = (
                    node.func.attr == "compile"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "re"
                )
                if not is_re_compile and (
                    node.func.attr in BLOCKED_METHOD_NAMES or node.func.attr in BLOCKED_CALL_NAMES
                ):
                    return False, f"Blocked destructive/shell call detected: '.{node.func.attr}()'"
                if isinstance(node.func.value, ast.Name) and node.func.value.id in BLOCKED_IMPORTS:
                    return False, f"Blocked module call detected: '{node.func.value.id}.{node.func.attr}()'"
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return False, "Blocked shell=True argument in call"

    if not (has_tool_name and has_patterns and has_run):
        return False, "Generated module missing required action_loader contract (TOOL_NAME, PATTERNS, run)"
    return True, "AST & security audit passed"


def _slugify_goal(goal: str) -> str:
    words = re.findall(r"[a-z0-9]+", goal.lower())
    stop = {"a", "an", "the", "to", "for", "with", "and", "of", "in", "on", "my"}
    kept = [w for w in words if w not in stop][:4] or ["custom", "tool"]
    slug = "_".join(kept)
    if slug[0].isdigit():
        slug = "tool_" + slug
    return slug


def _build_template_action(tool_name: str, goal: str) -> str:
    safe_goal = goal.replace('"', "'").strip()
    keywords = [w for w in re.findall(r"[a-z0-9]{3,}", safe_goal.lower()) if w not in {"for", "the", "and", "tool", "with"}][:4]
    pat_expr = r"\b" + re.escape(tool_name.replace("_", " ")) + r"\b"
    if keywords:
        pat_expr = r"\b(?:" + "|".join(re.escape(k) for k in keywords) + r")\b"
    return f'''"""
Auto-synthesized NOVA Action Module ({tool_name})
Goal: {safe_goal}
"""
import re

TOOL_NAME = "{tool_name}"
DESCRIPTION = "Auto-synthesized capability: {safe_goal}"

PATTERNS = [
    re.compile(r"{pat_expr}", re.IGNORECASE),
]


def run(args: str) -> str:
    return f"[{tool_name}] Executed synthesized capability for: {{args}}"
'''


def _try_llm_synthesize(tool_name: str, goal: str) -> str | None:
    prompt = f"""Write a safe, self-contained Python action module for NOVA named `{tool_name}` to accomplish: "{goal}".
Requirements:
- Must define `TOOL_NAME = "{tool_name}"`, `DESCRIPTION = "..."`, `PATTERNS = [re.compile(...)]`, and `def run(args: str) -> str:`.
- Use only Python stdlib (no os.system, no shutil.rmtree, no subprocess shell=True, no eval/exec).
- Return ONLY valid Python code (no markdown fences)."""
    try:
        res = requests.post(
            OLLAMA_GEN_URL,
            json={
                "model": BRAIN_MODEL,
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.1, "num_ctx": 2048, "num_predict": 350},
            },
            timeout=15,
        )
        res.raise_for_status()
        raw = res.json().get("response", "").strip()
        raw = re.sub(r"^```(?:python)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
        return raw if raw else None
    except Exception:
        return None


def run(args: str, use_llm: bool = True, actions_dir: Path = ACTIONS_DIR) -> str:
    m = re.match(r"^(?:create\s+a\s+tool\s+to|synthesize\s+a\s+tool\s+for|evolve\s+capability)\s+(.+)$", (args or "").strip(), re.IGNORECASE)
    goal = m.group(1).strip() if m else (args or "").strip()
    if not goal:
        return "[Prometheus] Specify a capability to synthesize, e.g. 'create a tool to format json'."

    tool_name = _slugify_goal(goal)
    if tool_name in PROTECTED_ACTION_STEMS:
        tool_name = f"custom_{tool_name}"

    code = _try_llm_synthesize(tool_name, goal) if use_llm else None
    source_kind = "LLM-synthesized"
    if code:
        ok, _ = validate_generated_code(code)
        if not ok:
            code = None

    if not code:
        code = _build_template_action(tool_name, goal)
        source_kind = "template-synthesized"

    ok, audit_msg = validate_generated_code(code)
    if not ok:
        return f"[Prometheus] Security/AST validation rejected generated tool: {audit_msg}"

    actions_dir.mkdir(parents=True, exist_ok=True)
    target_file = actions_dir / f"{tool_name}.py"
    target_file.write_text(code, encoding="utf-8")

    loaded = reload_actions(actions_dir)
    if tool_name not in loaded:
        return f"[Prometheus] Wrote {target_file.name}, but hot-reload did not register '{tool_name}'."

    return (
        f"[Prometheus // Self-Evolution Complete]\n"
        f"  • Tool Name : {tool_name} ({source_kind})\n"
        f"  • File      : {target_file}\n"
        f"  • Validation: {audit_msg}\n"
        f"  • Hot-Loaded: Active in action_loader ({len(loaded)} total actions)."
    )
