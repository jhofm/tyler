r"""setup mode: register / unregister `tyler run` in Explorer's folder menus
(docs/tyler-spec.md §16).

Two shell verbs are written, both under HKEY_CURRENT_USER\Software\Classes, so
no elevation is needed:

    Directory\shell\tyler              right-click a folder icon
    Directory\Background\shell\tyler   right-click the empty space inside a folder

Explorer launches a `Directory\shell` verb once per selected item, so a
multi-selection fans out into one tyler process per folder (measured: two
folders, two processes; `MultiSelectModel` = `Player` on the verb key does not
change that for this scope). The Send to menu hands the whole selection to a
single process as arguments instead (files only:
the selected files, never their folders) (measured the same day), so setup also
writes a shortcut into the per-user SendTo folder (§16f).

The command is built from absolute paths (the interpreter tyler was launched with
and tyler.py next to this package), so the menu entry keeps working no matter which
directory Explorer is looking at. Both verbs and the SendTo shortcut carry the
checkout's assets/tyler.ico as their icon (§16g).
"""
from __future__ import annotations

import base64
import os
import subprocess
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

    def write(self, path: str, data: str, name: str = "") -> None:
        """Create key `path` if absent and set value `name`; "" is the default value."""
        with winreg.CreateKey(self.root, self.full_path(path)) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, data)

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


def icon_path() -> str:
    """Absolute path of the menu icon, resolved from this module, not from the cwd.

    A missing icon file is not fatal: Explorer falls back to its own icon, so
    unlike `tyler_script` this never fails over the asset.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "assets", "tyler.ico")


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


def sendto_dir() -> str:
    """The per-user SendTo folder Explorer reads the "Send to" menu from."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        fail(EXIT_RUNTIME, "APPDATA is not set — cannot locate the SendTo folder")
    return os.path.join(appdata, "Microsoft", "Windows", "SendTo")


def sendto_shortcut_path() -> str:
    return os.path.join(sendto_dir(), f"{MENU_LABEL}.lnk")


def _ps_quote(text: str) -> str:
    """A PowerShell single-quoted string literal; '' escapes an apostrophe."""
    return "'" + text.replace("'", "''") + "'"


def _run_powershell(script: str):
    # -EncodedCommand takes the script as base64 UTF-16LE, so neither the
    # command line's quoting rules nor the console code page can mangle a path.
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              r"System32\WindowsPowerShell\v1.0\powershell.exe")
    return subprocess.run([powershell, "-NoProfile", "-NonInteractive",
                           "-EncodedCommand", encoded],
                          capture_output=True, timeout=60)


def create_sendto_shortcut(path: str, target: str, arguments: str,
                           workdir: str, description: str, icon: str) -> None:
    """Write the SendTo shortcut through WScript.Shell; OSError on any failure.

    Save() overwrites an existing shortcut, so re-running setup refreshes the
    entry — the same contract as the verb rewrite (§16f).
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$shell = New-Object -ComObject WScript.Shell\n"
        f"$link = $shell.CreateShortcut({_ps_quote(path)})\n"
        f"$link.TargetPath = {_ps_quote(target)}\n"
        f"$link.Arguments = {_ps_quote(arguments)}\n"
        f"$link.WorkingDirectory = {_ps_quote(workdir)}\n"
        f"$link.Description = {_ps_quote(description)}\n"
        f"$link.IconLocation = {_ps_quote(icon)}\n"
        "$link.Save()\n"
    )
    try:
        proc = _run_powershell(script)
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"powershell timed out after 60s writing {path}") from exc
    except OSError as exc:
        raise OSError(f"powershell could not run for {path}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        raise OSError(f"powershell exited {proc.returncode} writing {path}: {detail}")


def delete_sendto_shortcut(path: str) -> bool:
    """Delete the shortcut; False when it was not there."""
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    return True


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
    its command runs this checkout, or when it carries tyler's exact label and
    no command subkey at all: a half-written registration, which setup completes
    rather than refuses. Anything else is foreign: tyler's label paired with a
    command that is not tyler's run command; a command default of any type but a
    string (a foreign REG_DWORD would raise TypeError in the ownership check and
    a REG_MULTI_SZ would pass its `in` tests as element membership, so only a
    real string is ever tested for ownership); and a command subkey that exists
    but carries no default value - `read` returning None does not prove the
    subkey is absent, so a foreign verb wearing tyler's label must not be
    completed. Each yield is `(key, detail)`: the detail describes the command
    found, or its absence, for the refusal message.
    """
    for key in _subtree(registry, path):
        if key.rsplit("\\", 1)[-1].casefold() != MENU_NAME.casefold():
            continue
        command = registry.read(f"{key}\\command")
        if isinstance(command, str) and _runs_tyler(command):
            continue
        # registry subkey names are case-insensitive, like every lookup here
        has_command = any(name.casefold() == "command"
                          for name in registry.subkeys(key))
        if (command is None and not has_command
                and registry.read(key) == MENU_LABEL):
            continue  # half-written tyler registration: refreshed by the write below
        if command is not None:
            detail = command
        elif has_command:
            detail = "subkey present, no default value"
        else:
            detail = "no command subkey"
        yield key, detail


def setup(registry: Registry | None = None, remove: bool = False, verbose: bool = False) -> int:
    """Register the two verbs and the SendTo shortcut, or unregister them
    with --remove (§16d)."""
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
        lnk = sendto_shortcut_path()
        try:
            gone = delete_sendto_shortcut(lnk)
        except OSError as exc:
            fail(EXIT_RUNTIME, f"could not delete {lnk}: {exc}")
        print(f"removed {lnk}" if gone else f"nothing registered at {lnk}")
        return EXIT_OK

    for path, _ in TARGETS:
        try:
            for key, detail in _occupied_by_other(registry, path):
                fail(EXIT_NOTHING, f"{registry.full_path(key)} already exists "
                    f"(command: {detail}) — tyler will not "
                    "overwrite a menu entry it did not create; delete it or "
                    "pick another name")
        except OSError as exc:
            # an unreadable key under a shell subtree must not escape as a
            # traceback: the write and delete paths below report such errors
            # the same way
            fail(EXIT_RUNTIME, f"could not scan {registry.full_path(path)} for "
                f"existing menu entries: {exc}")

    icon = icon_path()
    commands = []
    for path, placeholder in TARGETS:
        entry = f"{path}\\{MENU_NAME}"
        command = entry_command(interpreter(), tyler_script(), placeholder)
        try:
            registry.write(entry, MENU_LABEL)
            registry.write(entry, icon, name="Icon")
            registry.write(f"{entry}\\command", command)
        except OSError as exc:
            fail(EXIT_RUNTIME, f"could not write {registry.full_path(entry)}: {exc}")
        commands.append(command)

    script = tyler_script()
    lnk = sendto_shortcut_path()
    try:
        create_sendto_shortcut(lnk, interpreter(), f'"{script}" run',
                               os.path.dirname(script),
                               f"{MENU_LABEL} — tiles the selection in one instance",
                               icon)
    except OSError as exc:
        fail(EXIT_RUNTIME, f"could not create the SendTo shortcut {lnk}: {exc}")

    print(f"registered {MENU_LABEL!r} for folder right-clicks:")
    for (path, _), command in zip(TARGETS, commands):
        print(f"  {registry.full_path(path)}\\{MENU_NAME} -> {command}")
    print(f"registered the SendTo entry {lnk!r} — Send to tiles a whole "
          "selection in one process")
    if verbose:
        print(f"  interpreter: {interpreter()}")
        print(f"  script: {tyler_script()}")
    print("Windows 11 lists registry verbs under the menu's \"Show more options\".")
    return EXIT_OK
