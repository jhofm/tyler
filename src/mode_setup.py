r"""setup mode: register / unregister `tyler run` in Explorer's folder menus
(docs/tyler-spec.md §16).

Two shell verbs are written, both under HKEY_CURRENT_USER\Software\Classes, so
no elevation is needed:

    Directory\shell\tyler              right-click a folder icon
    Directory\Background\shell\tyler   right-click the empty space inside a folder

The command is built from absolute paths (the interpreter tyler was launched with
and tyler.py next to this package), so the menu entry keeps working no matter which
directory Explorer is looking at.
"""
from __future__ import annotations

import os
import sys
import winreg

from src.config import EXIT_NOTHING, EXIT_OK, EXIT_RUNTIME, fail

# winreg exports no ERROR_* constants on this CPython; 2 is ERROR_FILE_NOT_FOUND.
FILE_NOT_FOUND = 2

MENU_NAME = "tyler"
MENU_LABEL = "Tile with tyler"
CLASSES_ROOT = r"Software\Classes"

# (shell subtree relative to HKCU\Software\Classes, the placeholder Explorer
# substitutes with the directory that was right-clicked) - spec §16a
TARGETS = (
    ("Directory\\shell", "%1"),
    ("Directory\\Background\\shell", "%V"),
)


def _is_missing(exc: OSError) -> bool:
    """True when a registry lookup failed because the key simply is not there."""
    return getattr(exc, "winerror", None) == FILE_NOT_FOUND


class Registry:
    """HKCU access rooted at HKEY_CURRENT_USER\\Software\\Classes.

    Every path passed here is relative to that root, which keeps every write
    inside the two `shell` subtrees (§16a). `__init__` accepts a different root
    so the unit suite can drive a stand-in without touching the real registry.
    """

    def __init__(self, root: int = winreg.HKEY_CURRENT_USER, base: str = CLASSES_ROOT):
        self.root = root
        self.base = base

    def full_path(self, path: str) -> str:
        """`path` as a registry key under this registry's root."""
        return f"{self.base}\\{path}" if path else self.base

    def open(self, path: str, access: int):
        return winreg.OpenKey(self.root, self.full_path(path), 0, access)

    def read(self, path: str) -> str | None:
        """The default value of key `path`; None when the key or value is absent."""
        try:
            with self.open(path, winreg.KEY_READ) as key:
                data, _ = winreg.QueryValueEx(key, "")
        except OSError as exc:
            if _is_missing(exc):
                return None
            raise
        return data

    def write(self, path: str, data: str) -> None:
        """Create key `path` if absent and set its default value."""
        with winreg.CreateKey(self.root, self.full_path(path)) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, data)

    def subkeys(self, path: str) -> list[str]:
        names = []
        try:
            with self.open(path, winreg.KEY_READ) as key:
                index = 0
                while True:
                    try:
                        names.append(winreg.EnumKey(key, index))
                    except OSError:
                        break
                    index += 1
        except OSError as exc:
            if _is_missing(exc):
                return []
            raise
        return names

    def delete(self, path: str) -> bool:
        """Delete `path` and its whole subtree; False when it was not there.

        Children are removed first: on this machine `RegDeleteKey` answers
        ERROR_ACCESS_DENIED for a key that still has subkeys (measured).
        """
        for child in self.subkeys(path):
            self.delete(f"{path}\\{child}")
        try:
            winreg.DeleteKey(self.root, self.full_path(path))
        except OSError as exc:
            if _is_missing(exc):
                return False
            raise
        return True


def tyler_script() -> str:
    """Absolute path of tyler.py, resolved from this module, not from the cwd."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(root, "tyler.py")
    if not os.path.isfile(script):
        fail(EXIT_RUNTIME, f"tyler.py is not at {script} — cannot register a menu "
                           "entry for a program that is not there")
    return script


def interpreter() -> str:
    """The interpreter running tyler, as an absolute path.

    `py` is not guaranteed to be on PATH for a process Explorer starts, so the
    entry names the interpreter this invocation is actually using.
    """
    exe = sys.executable
    if not exe:
        fail(EXIT_RUNTIME, "cannot determine the Python interpreter to register")
    return os.path.abspath(exe)


def entry_command(exe: str, script: str, placeholder: str) -> str:
    """The command Explorer runs; both paths are quoted so spaces survive.

    The placeholder is terminated with ``\\.`` inside the quotes: a drive-root
    substitution (`%V` = ``C:\\``) would otherwise end the quoted run argument
    with a backslash that escapes the closing quote under Windows' quoting
    rules, and the process would receive a malformed path (``C:" run "``).
    ``C:\\.`` normalises to the drive root itself.
    """
    return f'"{exe}" "{script}" run "{placeholder}\\."'


def _subtree(registry: Registry, path: str):
    """Every key under `path`, deepest first; a verb's command sits below it."""
    for child in registry.subkeys(path):
        child_path = f"{path}\\{child}"
        yield from _subtree(registry, child_path)
        yield child_path


def _runs_tyler(command: str | None) -> bool:
    """True only for a command that is tyler's own: this script, in run mode."""
    return bool(command) and "tyler.py" in command and " run " in command


def _occupied_by_other(registry: Registry, path: str):
    """Keys under `path` named tyler that are not tyler's (spec §16c).

    The whole subtree is scanned, so a verb is found wherever it lives - not only
    where tyler would have written it. A `tyler` key counts as tyler's own when
    its command runs this checkout, or when it carries tyler's exact label with
    no command subkey: a half-written registration, which setup completes rather
    than refuses. Anything else is foreign, including tyler's label paired with
    a command that is not tyler's run command.
    """
    for key in _subtree(registry, path):
        if key.rsplit("\\", 1)[-1].casefold() != MENU_NAME.casefold():
            continue
        command = registry.read(f"{key}\\command")
        if _runs_tyler(command):
            continue
        if command is None and registry.read(key) == MENU_LABEL:
            continue  # half-written tyler registration: refreshed by the write below
        yield key, command


def setup(registry: Registry | None = None, remove: bool = False, verbose: bool = False) -> int:
    """Register the two verbs, or unregister them with --remove (§16d)."""
    registry = registry or Registry()
    if remove:
        removed, absent = [], []
        for path, _ in TARGETS:
            entry = f"{path}\\{MENU_NAME}"
            try:
                (removed if registry.delete(entry) else absent).append(
                    registry.full_path(entry))
            except OSError as exc:
                fail(EXIT_RUNTIME, f"could not delete {registry.full_path(entry)}: {exc}")
        for entry in removed:
            print(f"removed {entry}")
        for entry in absent:
            print(f"nothing registered at {entry}")
        return EXIT_OK

    for path, _ in TARGETS:
        for key, command in _occupied_by_other(registry, path):
            fail(EXIT_NOTHING, f"{registry.full_path(key)} already exists "
                f"(command: {command or 'no command subkey'}) — tyler will not "
                "overwrite a menu entry it did not create; delete it or pick "
                "another name")

    commands = []
    for path, placeholder in TARGETS:
        entry = f"{path}\\{MENU_NAME}"
        command = entry_command(interpreter(), tyler_script(), placeholder)
        try:
            registry.write(entry, MENU_LABEL)
            registry.write(f"{entry}\\command", command)
        except OSError as exc:
            fail(EXIT_RUNTIME, f"could not write {registry.full_path(entry)}: {exc}")
        commands.append(command)

    print(f"registered {MENU_LABEL!r} for folder right-clicks:")
    for (path, _), command in zip(TARGETS, commands):
        print(f"  {registry.full_path(path)}\\{MENU_NAME} -> {command}")
    if verbose:
        print(f"  interpreter: {interpreter()}")
        print(f"  script: {tyler_script()}")
    print("Windows 11 lists registry verbs under the menu's \"Show more options\".")
    return EXIT_OK
