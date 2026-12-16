import ast
import asyncio
import os
import sys
import logging
import traceback
import frontmatter
import re

logger = logging.getLogger(__name__)

# Hard cap on a single skill's execution. Prevents a runaway skill (infinite
# loop, blocking sleep, awaited hang) from stalling the graph turn indefinitely.
_SKILL_TIMEOUT_S = 10.0

# ── Skill Sandbox: allowlist execution model ──────────────────────────────────

# Skills are UNTRUSTED code loaded from .md files and run via exec(). A denylist
# of "dangerous" imports/calls is trivially bypassable (os/urllib were never
# blocked; attribute string-matching is defeated by getattr/dunder tricks).
# Instead we enforce an ALLOWLIST in two layers:
#   1. Static AST validation — only allowlisted imports; no dunder attribute
#      access; no blocked builtin/internal names.
#   2. Restricted runtime — exec runs with __builtins__ stripped to a safe
#      subset plus a guarded __import__ that admits only allowlisted modules.
# A skill must do its work with (state, args) and pure data manipulation.

import builtins as _builtins

# Stdlib modules a skill may import. Mostly pure data/text manipulation.
# (Deliberately excludes os, sys, subprocess, socket, shutil, importlib,
# ctypes, pickle, urllib, requests, http, ...)
# NOTE: pathlib grants filesystem read/traverse (and technically write/delete)
# capability — it is admitted because vault_summary needs it. Skills are
# author-trusted plugins (see _ALLOWED_PROJECT_IMPORTS), not web-untrusted code.
_ALLOWED_IMPORTS = {
    "json", "re", "math", "datetime", "time", "random",
    "string", "textwrap", "collections", "itertools", "statistics",
    "pathlib",
}

# First-party project modules a skill may import. These are trusted: the Obsidian
# write gate blocks the agent from ever creating a file under Skills/, so skill
# files only arrive by manual filesystem drop — author-trusted, not web-untrusted.
# Keep this list NARROW — add a module only when a real skill needs it.
_ALLOWED_PROJECT_IMPORTS = {
    "tools.vision_tools",
}


def _import_allowed(module_name: str) -> bool:
    """True if `module_name` may be imported by a skill (stdlib root or trusted project module)."""
    if not module_name:
        return False
    root = module_name.split(".")[0]
    return root in _ALLOWED_IMPORTS or module_name in _ALLOWED_PROJECT_IMPORTS

# Builtin names reachable at runtime. Anything not listed is absent from the
# skill's __builtins__. Notably absent: eval, exec, compile, open, getattr,
# setattr, delattr, globals, locals, vars, input, breakpoint, __import__
# (replaced by a guarded hook below).
_SAFE_BUILTIN_NAMES = {
    "abs", "all", "any", "ascii", "bin", "bool", "bytes", "callable",
    "chr", "dict", "divmod", "enumerate", "filter", "float", "format",
    "frozenset", "hex", "int", "isinstance", "issubclass", "iter", "len",
    "list", "map", "max", "min", "next", "oct", "ord", "pow", "print",
    "range", "repr", "reversed", "round", "set", "slice", "sorted", "str",
    "sum", "tuple", "zip",
    # Exceptions a skill may raise or catch
    "Exception", "ValueError", "KeyError", "TypeError", "IndexError",
    "RuntimeError", "StopIteration", "ZeroDivisionError", "AttributeError",
}

# Interpreter-internal / capability names rejected during static analysis.
# Defense in depth — these are also absent from the runtime namespace.
_BLOCKED_NAMES = {
    "eval", "exec", "compile", "__import__", "__builtins__", "open",
    "getattr", "setattr", "delattr", "globals", "locals", "vars",
    "input", "breakpoint", "exit", "quit", "help", "memoryview",
    "__loader__", "__spec__", "__class__", "__subclasses__",
}


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    """Replacement __import__ exposed to skills — allowlisted modules only."""
    if level != 0 or not _import_allowed(name):
        raise ImportError(f"Import of '{name}' is not permitted in skills.")
    return _builtins.__import__(name, globals, locals, fromlist, level)


def _build_safe_builtins() -> dict:
    """Construct the restricted __builtins__ mapping for the skill namespace."""
    safe = {n: getattr(_builtins, n) for n in _SAFE_BUILTIN_NAMES if hasattr(_builtins, n)}
    safe["__import__"] = _guarded_import
    return safe


def _validate_skill_code(code_str: str, skill_name: str) -> bool:
    """
    Statically validate skill code against the allowlist policy before exec().
    Returns True only if every construct is permitted, False otherwise.
    Never raises — all rejections are logged as warnings.
    """
    try:
        tree = ast.parse(code_str)
    except SyntaxError as e:
        logger.warning(f"[Skills] {skill_name} rejected — syntax error: {e}")
        return False

    for node in ast.walk(tree):
        # Imports: allowlist only.
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _import_allowed(alias.name):
                    logger.warning(f"[Skills] {skill_name} rejected — import not allowed: {alias.name}")
                    return False
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not _import_allowed(node.module):
                logger.warning(f"[Skills] {skill_name} rejected — import not allowed: {node.module}")
                return False
        # No dunder attribute access — blocks __class__/__globals__/__subclasses__ escapes.
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                logger.warning(f"[Skills] {skill_name} rejected — dunder attribute access: .{node.attr}")
                return False
        # No blocked builtin / interpreter-internal names.
        elif isinstance(node, ast.Name):
            if node.id in _BLOCKED_NAMES:
                logger.warning(f"[Skills] {skill_name} rejected — blocked name: {node.id}")
                return False

    # Must define a top-level execute function (sync or async).
    top_level_funcs = {
        n.name
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if "execute" not in top_level_funcs:
        logger.warning(f"[Skills] {skill_name} rejected — no top-level execute() function found")
        return False

    return True

class SkillRegistry:
    def __init__(self):
        self._skills = {}

    def scan_skills(self, skills_dir: str):
        """Scans the skills directory and loads all valid .md skill files."""
        if not os.path.exists(skills_dir):
            logger.warning(f"[Skills] Directory not found: {skills_dir}")
            return
            
        for filename in os.listdir(skills_dir):
            if filename.endswith(".md") and not filename.startswith("__"):
                filepath = os.path.join(skills_dir, filename)
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        post = frontmatter.load(f)
                        
                    # Validate frontmatter
                    name = post.metadata.get("name")
                    desc = post.metadata.get("description")
                    triggers = post.metadata.get("triggers")
                    
                    if not (name and desc and triggers):
                        logger.warning(f"[Skills] Invalid skill file {filename}: missing required frontmatter attributes.")
                        continue
                        
                    # Extract python code block
                    code_match = re.search(r'```python\n(.*?)\n```', post.content, re.DOTALL)
                    if not code_match:
                        logger.warning(f"[Skills] Invalid skill file {filename}: missing python code block.")
                        continue
                        
                    code_str = code_match.group(1)

                    # AST security scan — must pass before exec()
                    skill_label = name or filename
                    if not _validate_skill_code(code_str, skill_label):
                        logger.warning(f"[Skills] Skipping {filename} — failed AST validation.")
                        continue

                    # Exec in a restricted namespace — __builtins__ is stripped
                    # to the safe allowlist plus a guarded __import__.
                    namespace = {"__builtins__": _build_safe_builtins()}
                    exec(code_str, namespace)
                    
                    if "execute" not in namespace:
                        logger.warning(f"[Skills] Invalid skill file {filename}: no 'execute' function defined after exec.")
                        continue
                        
                    # Store as a dict wrapper
                    self._skills[name] = {
                        "SKILL_NAME": name,
                        "SKILL_DESCRIPTION": desc,
                        "SKILL_TRIGGERS": triggers,
                        "execute": namespace["execute"]
                    }
                        
                except Exception as e:
                    logger.warning(f"[Skills] Failed to load skill {filename}: {e}")
                    traceback.print_exc()

    def get_skill_manifest(self) -> list[dict]:
        """Returns a list of metadata for all loaded skills."""
        manifest = []
        for name, skill_dict in self._skills.items():
            manifest.append({
                "name": skill_dict["SKILL_NAME"],
                "description": skill_dict["SKILL_DESCRIPTION"],
                "triggers": skill_dict["SKILL_TRIGGERS"]
            })
        return manifest

    def get_skill(self, name: str):
        """Returns the dictionary for a given skill name, or None if not found."""
        return self._skills.get(name)

    async def execute_skill(self, name: str, state, args: dict) -> str:
        """Executes a skill and returns the result string. Catches exceptions."""
        skill = self.get_skill(name)
        if not skill:
            return f"Error: Skill '{name}' not found."
            
        try:
            result = await asyncio.wait_for(
                skill["execute"](state, args), timeout=_SKILL_TIMEOUT_S
            )
            return str(result)
        except asyncio.TimeoutError:
            logger.warning(f"[Skills] {name} timed out after {int(_SKILL_TIMEOUT_S)}s")
            return f"[Skills] {name} timed out after {int(_SKILL_TIMEOUT_S)}s"
        except Exception as e:
            logger.warning(f"[Skills] Error executing skill {name}: {e}")
            return f"Error executing skill {name}: {e}"

# Global singleton
registry = SkillRegistry()
