"""run_script / run_script_unsafe: execute agent Python against the `phoenix` and `loki` library.

Each script runs in its own child process so a timeout can stop it. The safe mode
checks the script before running it: imports are limited to a few pure modules,
private and introspection attributes are refused, and open/exec/eval and similar
builtins are missing. The library calls themselves can still read and write media
through Phoenix and Loki. This is a guard against accidents, not a security
boundary against hostile code; the AI client still asks before each script runs.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import io
import json
import os
import subprocess
import sys
import traceback
import types
from pathlib import Path
from typing import Any

SAFE_MODULES = frozenset({
    "math", "json", "re", "datetime", "time", "collections", "itertools", "functools", "statistics",
    "fractions", "decimal", "string", "textwrap", "copy", "pprint", "random", "typing", "operator", "bisect",
    "heapq",
})

BANNED_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars", "getattr", "setattr",
    "delattr", "breakpoint", "input", "help", "memoryview", "exit", "quit", "dir", "object", "super",
    "classmethod", "staticmethod", "property",
})

BANNED_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code",
    "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "tb_frame", "tb_next", "format", "format_map",
    "mro",
})

SAFE_BUILTINS = (
    "abs", "all", "any", "bool", "bytes", "callable", "chr", "dict", "divmod", "enumerate", "filter", "float",
    "frozenset", "hash", "hex", "int", "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min",
    "next", "oct", "ord", "pow", "print", "range", "repr", "reversed", "round", "set", "slice", "sorted", "str",
    "sum", "tuple", "type", "zip", "bin", "ascii", "NotImplemented", "Ellipsis", "True", "False", "None",
    "Exception", "ValueError", "KeyError", "IndexError", "TypeError", "RuntimeError", "ZeroDivisionError",
    "StopIteration", "ArithmeticError", "LookupError", "AssertionError", "NotImplementedError", "TimeoutError",
    "__build_class__",
)

MCP_TOOLS_FROM_SCRIPT = frozenset({
    "get_status", "get_whats_new", "get_api", "search_api", "get_docs", "describe_project", "describe_effects",
    "verify_output", "list_presets", "read_preset",
})

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 7200
MAX_OUTPUT = 60000


class ScriptRejected(ValueError):
    pass


def check_safe(script: str) -> None:
    """Refuse scripts that reach outside the library in safe mode."""
    try:
        tree = ast.parse(script, mode="exec")
    except SyntaxError as exc:
        raise ScriptRejected(f"SyntaxError line {exc.lineno}: {exc.msg}") from None
    problems: list[str] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in SAFE_MODULES:
                    problems.append(f"line {line}: import {alias.name} is not available in run_script")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in SAFE_MODULES or node.level:
                problems.append(f"line {line}: from {node.module} import ... is not available in run_script")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in BANNED_ATTRS:
                problems.append(f"line {line}: attribute .{node.attr} is not available in run_script")
        elif isinstance(node, ast.Name):
            if node.id in BANNED_NAMES or node.id.startswith("__"):
                problems.append(f"line {line}: {node.id} is not available in run_script")
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and any(n.startswith("__") for n in node.names):
            problems.append(f"line {line}: private names are not available in run_script")
    if problems:
        raise ScriptRejected(
            "run_script refused the script: " + "; ".join(problems[:8])
            + ". Use f-strings instead of str.format. If the task truly needs files, network or other "
            "modules, use run_script_unsafe."
        )


def _module_view(name: str) -> types.SimpleNamespace:
    mod = __import__(name)
    public = {k: getattr(mod, k) for k in dir(mod)
              if not k.startswith("_") and not isinstance(getattr(mod, k, None), types.ModuleType)}
    return types.SimpleNamespace(**public)


def _safe_import(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
    root = name.split(".")[0]
    if root not in SAFE_MODULES or level:
        raise ImportError(f"import {name} is not available in run_script")
    return _module_view(root)


def _safe_builtins() -> dict[str, Any]:
    out = {k: getattr(builtins, k) for k in SAFE_BUILTINS if hasattr(builtins, k)}
    out["__import__"] = _safe_import
    return out


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def execute(script: str, *, safe: bool, config_path: str | None = None) -> dict[str, Any]:
    """Run inside the child process."""
    from .config import TargetRegistry
    from .library import Loki, Phoenix
    from .tools import ToolDispatcher, call_tool

    dispatcher = ToolDispatcher(TargetRegistry(Path(config_path) if config_path else None))

    def mcp_tool(tool: str, /, **arguments: Any) -> Any:
        if tool not in MCP_TOOLS_FROM_SCRIPT:
            raise RuntimeError(f"mcp_tool({tool!r}) is not available from a script; "
                               f"available: {sorted(MCP_TOOLS_FROM_SCRIPT)}")
        res = call_tool(dispatcher, tool, arguments)
        if isinstance(res, dict) and res.get("ok") is False and "status" not in res:
            raise RuntimeError(res.get("error") or f"{tool} failed")
        return res

    env: dict[str, Any] = {
        "__name__": "__script__",
        "phoenix": Phoenix(dispatcher),
        "loki": Loki(dispatcher),
        "mcp_tool": mcp_tool,
        "result": None,
    }
    if safe:
        check_safe(script)
        env["__builtins__"] = _safe_builtins()
    buf = io.StringIO()
    error = None
    try:
        code = compile(script, "<script>", "exec")
        with contextlib.redirect_stdout(buf):
            exec(code, env)
    except ScriptRejected:
        raise
    except BaseException as exc:  # report every failure to the agent
        tb = traceback.extract_tb(exc.__traceback__)
        frames = [f for f in tb if f.filename == "<script>"]
        where = f" (script line {frames[-1].lineno})" if frames else ""
        error = f"{type(exc).__name__}: {exc}{where}"
    out = buf.getvalue()
    return {
        "ok": error is None,
        "error": error,
        "result": _jsonable(env.get("result")),
        "output": out[-MAX_OUTPUT:],
        "output_truncated": len(out) > MAX_OUTPUT,
    }


def run_in_child(script: str, *, safe: bool, timeout: int | None, config_path: str | None) -> dict[str, Any]:
    """Start a child Python for one script and stop it at the timeout."""
    if safe:
        try:
            check_safe(script)  # refuse early, before starting a process
        except ScriptRejected as exc:
            return {"ok": False, "refused": True, "error": str(exc)}
    limit = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    payload = json.dumps({"script": script, "safe": safe, "config_path": config_path})
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "phoenix_loki_mcp.script_runner"],
            input=payload.encode("utf-8"), capture_output=True, timeout=limit, env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"script stopped after {limit} s (raise `timeout`, max {MAX_TIMEOUT})",
                "timed_out": True}
    text = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    for line in reversed(text):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                break
    err = proc.stderr.decode("utf-8", errors="replace")[-4000:]
    return {"ok": False, "error": f"script process exited with {proc.returncode}", "stderr": err}


def _main() -> int:
    req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    real_stdout = sys.stdout
    try:
        res = execute(req["script"], safe=bool(req.get("safe", True)), config_path=req.get("config_path"))
    except ScriptRejected as exc:
        res = {"ok": False, "error": str(exc)}
    real_stdout.write(json.dumps(res, ensure_ascii=False, default=str) + "\n")
    real_stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
