"""Checks shared by ordinary runs, historical replay and benchmark trials."""
import ast
import os
from pathlib import Path
import re


class InfrastructureError(ValueError):
    """The execution service could not produce an evaluable result."""


def test_environment(home):
    path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    return {
        "PATH": path or os.defpath,
        "HOME": home,
        "TMPDIR": home,
        "TMP": home,
        "TEMP": home,
        "NO_COLOR": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C",
        "PYTHONUTF8": "1",
    }


def codex_failure(log, name, code):
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 16384))
        tail = stream.read().lower()
    reason = f"{name} exited {code}"
    if b"failed to initialize in-process app-server" in tail:
        reason = "Codex could not initialize. Use prepare and verify in an existing session"
    elif any(message in tail for message in (b"not logged in", b"unauthorized", b"invalid api key",
                                              b"authentication failed", b"401 unauthorized")):
        reason = "Codex authentication failed. Check codex login status"
    elif b"rate limit" in tail or b"too many requests" in tail:
        reason = "Codex rate limit reached"
    return InfrastructureError(f"Infrastructure: {reason}. See {log}")


def protected(path):
    parts = Path(path.casefold()).parts
    name = parts[-1]
    return (
        any(p in {"test", "tests", "__tests__", "spec"} for p in parts[:-1])
        or name in {"conftest.py", "pytest.ini", "tox.ini", ".coveragerc"}
        or (name.startswith("test") and name.endswith(".py"))
        or bool(re.search(r"[._](test|spec)s?\.[^.]+$", name))
        or bool(re.search(r"Tests?\.[^.]+$", Path(path).name))
    )


def extra_test(node, names):
    return (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_") and node.name not in names)


def preserves_suite(before, after):
    """Match existing statements in order, allowing extra test methods only."""
    names = {node.name for node in before if hasattr(node, "name")}
    position = 0
    for node in after:
        if extra_test(node, names):
            names.add(node.name)
            continue
        if position >= len(before):
            return False
        old = before[position]
        if isinstance(old, ast.ClassDef) and isinstance(node, ast.ClassDef):
            if not preserves_suite(old.body, node.body):
                return False
            # Compare the class name, bases, keywords and decorators separately.
            node.body = old.body
        if ast.dump(old) != ast.dump(node):
            return False
        position += 1
    return position == len(before)


def check_tests(repo, base, git):
    raw = git(repo, "diff", "--cached", "--no-renames", "--raw", "--no-abbrev", "-z", base)
    changed = []
    records = raw.split(b"\0")
    for header, filename in zip(records[::2], records[1::2]):
        path = os.fsdecode(filename)
        if not protected(path):
            continue
        changed.append(filename)
        old_mode, new_mode, old, new, status = header.split()
        if status == b"A" and new_mode.startswith(b"100"):
            continue
        if (status == b"M" and path.endswith(".py") and old_mode[1:] == new_mode
                and new_mode.startswith(b"100")):
            try:
                before = ast.parse(git(repo, "cat-file", "blob", old.decode()))
                after = ast.parse(git(repo, "cat-file", "blob", new.decode()))
                if preserves_suite(before.body, after.body):
                    continue
            except (SyntaxError, RecursionError, ValueError):
                pass
        raise ValueError(f"Protected test changed: {path}. Preserve existing tests and add new cases separately")
    return changed


def has_original_unittests(repo, base, git):
    paths = git(repo, "ls-tree", "-r", "--name-only", "-z", base).split(b"\0")
    return any(re.fullmatch(rb"test[^/]*\.py", path.rsplit(b"/", 1)[-1]) for path in paths)
