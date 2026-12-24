r"""Functional suite: setup mode against the real HKCU registry (§16).

Only `HKCU\Software\Classes\Directory\shell\tyler`,
`HKCU\Software\Classes\Directory\Background\shell\tyler` and a SendTo shortcut
under a scratch APPDATA are written. Every case snapshots the whole `tyler`
subtree before deleting it — every value with its exact type, the default value
included, plus all subkeys recursively — and recreates it verbatim afterwards,
so the user's own registration (or absence of one) survives the suite exactly
as it was.
"""
import base64
import os
import shutil
import subprocess
import tempfile
import unittest
import winreg

from .support import MEDIA, TCT, rel, run_cli, write_config

from src.mode_setup import (FILE_NOT_FOUND, MENU_LABEL, MENU_NAME, Registry,
                            TARGETS, icon_path, interpreter, sendto_shortcut_path,
                            tyler_script)

registry = Registry()
PATHS = [path for path, _ in TARGETS]
FULL = {path: registry.full_path(f"{path}\\{MENU_NAME}") for path in PATHS}
MINIMAL = (f"media-paths:\n  - {rel(MEDIA)}\n"
           "renderers:\n  - type: mpv-video\n    file-extensions: [png]\n"
           "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
           f"scan:\n  cache-dir: {rel(os.path.join(TCT, 'menu_cache'))}\n"
           "  max-depth: 50\n  file-extensions: [png]\n")


def verb(path):
    """(label, command) of the verb at `path`, (None, None) when it is absent."""
    entry = f"{path}\\{MENU_NAME}"
    return registry.read(entry), registry.read(f"{entry}\\command")


def seed(path, label, command):
    registry.write(path, label)
    registry.write(f"{path}\\command", command)


def snapshot(path):
    """The whole subtree under `path`, or None when it is absent.

    {key: (values, subkeys)} where values is [(name, data, type)] — EnumValue
    reports the default value under the empty name — and subkeys lists the
    immediate subkey names. Named values (Icon, MUIVerb, …), their exact types
    and any nested subkeys are all captured, so restoring never loses a
    customization the suite did not create.
    """
    try:
        with registry.open(path, winreg.KEY_READ) as key:
            values, subs = [], []
            i = 0
            while True:
                try:
                    values.append(winreg.EnumValue(key, i))
                except OSError:
                    break
                i += 1
            i = 0
            while True:
                try:
                    subs.append(winreg.EnumKey(key, i))
                except OSError:
                    break
                i += 1
    except OSError as exc:
        if exc.winerror == FILE_NOT_FOUND:
            return None
        raise
    tree = {path: (values, subs)}
    for sub in subs:
        tree.update(snapshot(f"{path}\\{sub}"))
    return tree


def restore(path, tree):
    """Delete whatever is under `path` now and recreate `tree` verbatim."""
    registry.delete(path)
    if tree is None:
        return
    values, subs = tree[path]
    with winreg.CreateKey(registry.root, registry.full_path(path)) as key:
        for name, data, typ in values:
            winreg.SetValueEx(key, name, 0, typ, data)
    for sub in subs:
        restore(f"{path}\\{sub}", tree)


def read_shortcut(path):
    """(TargetPath, Arguments, IconLocation) of a .lnk, read back through
    WScript.Shell.

    Deliberately independent of mode_setup's writer: this proves the file on
    disk is a real shortcut with the right target, not just that the writer
    reported success.
    """
    quoted = path.replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$shell = New-Object -ComObject WScript.Shell\n"
        f"$link = $shell.CreateShortcut('{quoted}')\n"
        "Write-Output $link.TargetPath\n"
        "Write-Output $link.Arguments\n"
        "Write-Output $link.IconLocation\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              r"System32\WindowsPowerShell\v1.0\powershell.exe")
    proc = subprocess.run([powershell, "-NoProfile", "-NonInteractive",
                           "-EncodedCommand", encoded],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode != 0:
        raise AssertionError(f"could not read back {path}: {proc.stderr.strip()}")
    lines = proc.stdout.strip().splitlines()
    return lines[0], lines[1], lines[2]


class RegistryCase(unittest.TestCase):
    """Every case starts from a clean `tyler` verb and restores the whole subtree.

    APPDATA points at a scratch directory for the duration of a case, so the
    SendTo shortcut setup writes (§16f) lands there instead of the real SendTo
    folder; run_cli children inherit os.environ at spawn, so they see it too.
    """

    def setUp(self):
        self.saved = {path: snapshot(f"{path}\\{MENU_NAME}") for path in PATHS}
        for path in PATHS:
            registry.delete(f"{path}\\{MENU_NAME}")
        self._appdata = os.environ.get("APPDATA")
        self._sendto = tempfile.mkdtemp(prefix="tyler-sendto-")
        os.environ["APPDATA"] = self._sendto

    def tearDown(self):
        for path, tree in self.saved.items():
            restore(f"{path}\\{MENU_NAME}", tree)
        shutil.rmtree(self._sendto, ignore_errors=True)
        if self._appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._appdata


class TestRegister(RegistryCase):
    def test_registered_keys_read_back_as_tyler_verbs(self):
        code, out = run_cli(["setup", "--verbose"])
        self.assertEqual(code, 0, out)
        for path in PATHS:
            self.assertIn(FULL[path], out)
            label, command = verb(path)
            self.assertEqual(label, "Tile with tyler")
            self.assertTrue(command, f"{FULL[path]} has no command subkey")
            self.assertIn(f'"{tyler_script()}" run ', command)

    def test_each_target_points_its_icon_at_the_checkout_ico(self):
        run_cli(["setup"])
        for path in PATHS:
            with registry.open(f"{path}\\{MENU_NAME}", winreg.KEY_READ) as key:
                self.assertEqual(winreg.QueryValueEx(key, "Icon"),
                                 (icon_path(), winreg.REG_SZ))

    def test_each_target_carries_its_own_placeholder(self):
        run_cli(["setup"])
        for path, placeholder in TARGETS:
            _, command = verb(path)
            self.assertEqual(command.split(" run ")[1], f'"{placeholder}\\."')

    def test_a_second_run_does_not_duplicate_or_blank_the_verb(self):
        run_cli(["setup"])
        first = verb(PATHS[0])
        code, out = run_cli(["setup"])
        self.assertEqual(code, 0, out)
        self.assertEqual(verb(PATHS[0]), first)
        self.assertEqual(registry.subkeys("Directory\\Background\\shell").count(MENU_NAME), 1)

    def test_remove_deletes_both_verbs(self):
        run_cli(["setup"])
        code, out = run_cli(["setup", "--remove"])
        self.assertEqual(code, 0, out)
        for path in PATHS:
            self.assertEqual(verb(path), (None, None))
            self.assertIn("removed", out)

    def test_removing_what_was_never_registered_is_not_an_error(self):
        code, out = run_cli(["setup", "--remove"])
        self.assertEqual(code, 0, out)
        self.assertIn("nothing registered", out)

    def test_siblings_in_the_shell_subtree_survive(self):
        from uuid import uuid4
        name = f"tyler-sibling-{uuid4().hex}"
        self.assertNotIn(name.casefold(),
                         [key.casefold() for key in registry.subkeys("Directory\\shell")])
        sibling = f"Directory\\shell\\{name}"
        try:
            seed(sibling, "Sibling verb", "echo %1")
            run_cli(["setup"])
            run_cli(["setup", "--remove"])
            self.assertEqual(registry.read(sibling), "Sibling verb")
        finally:
            registry.delete(sibling)


class TestCollision(RegistryCase):
    def test_a_foreign_tyler_verb_is_refused_and_left_alone(self):
        seed("Directory\\shell\\tyler", "Open cmd here", "cmd.exe /c cd /d %1")
        code, out = run_cli(["setup"])
        self.assertEqual(code, 3, out)
        self.assertIn("Directory\\shell\\tyler", out)
        self.assertEqual(verb("Directory\\shell"),
                         ("Open cmd here", "cmd.exe /c cd /d %1"))
        # the free target is not written either: the run refuses before writing
        self.assertEqual(verb("Directory\\Background\\shell"), (None, None))

    def test_a_tyler_verb_from_a_moved_checkout_is_refreshed(self):
        seed("Directory\\Background\\shell\\tyler", "Tile with tyler",
            '"C:\\Old\\python.exe" "C:\\Old\\tyler.py" run "%V"')
        code, out = run_cli(["setup"])
        self.assertEqual(code, 0, out)
        _, command = verb("Directory\\Background\\shell")
        self.assertIn(tyler_script(), command)

    def test_a_half_written_tyler_verb_is_completed_not_refused(self):
        # tyler's exact label with no command subkey: setup completes the
        # registration instead of refusing it (§16c)
        registry.write("Directory\\shell\\tyler", MENU_LABEL)
        code, out = run_cli(["setup"])
        self.assertEqual(code, 0, out)
        label, command = verb("Directory\\shell")
        self.assertEqual(label, MENU_LABEL)
        self.assertIn(tyler_script(), command)
        self.assertIn('" run "', command)
        # both targets end up registered, the other one from scratch
        self.assertEqual(verb("Directory\\Background\\shell")[0], MENU_LABEL)


class TestRestoreCompleteness(unittest.TestCase):
    """snapshot/restore round-trips a customised verb without losing anything."""

    def test_round_trip_keeps_values_types_and_subkeys(self):
        from uuid import uuid4
        path = f"Directory\\shell\\tyler-probe-{uuid4().hex}"
        try:
            with winreg.CreateKey(registry.root, registry.full_path(path)) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "My verb")
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, "C:\\icons\\t.ico")
                winreg.SetValueEx(key, "Position", 0, winreg.REG_DWORD, 3)
                winreg.SetValueEx(key, "Flags", 0, winreg.REG_MULTI_SZ, ["a", "b"])
                winreg.SetValueEx(key, "Cmd", 0, winreg.REG_EXPAND_SZ, "%SystemRoot%\\x")
            with winreg.CreateKey(registry.root,
                                  registry.full_path(f"{path}\\command")) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "run %1")
                winreg.SetValueEx(key, "Slot", 0, winreg.REG_DWORD, 9)
            tree = snapshot(path)
            self.assertIsNotNone(tree)
            registry.delete(path)
            self.assertIsNone(snapshot(path))
            restore(path, tree)
            self.assertEqual(snapshot(path), tree)
            with registry.open(path, winreg.KEY_READ) as key:
                self.assertEqual(winreg.QueryValueEx(key, "Position"),
                                 (3, winreg.REG_DWORD))
                self.assertEqual(winreg.QueryValueEx(key, "Flags"),
                                 (["a", "b"], winreg.REG_MULTI_SZ))
                self.assertEqual(winreg.QueryValueEx(key, "Cmd"),
                                 ("%SystemRoot%\\x", winreg.REG_EXPAND_SZ))
            with registry.open(f"{path}\\command", winreg.KEY_READ) as key:
                self.assertEqual(winreg.QueryValueEx(key, "Slot"),
                                 (9, winreg.REG_DWORD))
        finally:
            restore(path, None)

    def test_absent_key_snapshots_as_none_and_restores_as_absent(self):
        from uuid import uuid4
        path = f"Directory\\shell\\tyler-probe-{uuid4().hex}"
        self.assertIsNone(snapshot(path))
        restore(path, None)  # deleting what was never there must not raise
        self.assertIsNone(snapshot(path))


class TestRefusedRunLeavesCustomisation(RegistryCase):
    """A refused setup writes nothing, so a user's customised verb survives whole."""

    def test_named_values_types_and_subkeys_survive_a_refused_run(self):
        seed("Directory\\shell\\tyler", "Open cmd here", "cmd.exe /c cd /d %1")
        with winreg.CreateKey(registry.root,
                              registry.full_path("Directory\\shell\\tyler")) as key:
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, "C:\\icons\\cmd.ico")
            winreg.SetValueEx(key, "Position", 0, winreg.REG_DWORD, 5)
        with winreg.CreateKey(registry.root,
                              registry.full_path("Directory\\shell\\tyler\\extra")) as key:
            winreg.SetValueEx(key, "Note", 0, winreg.REG_SZ, "keep me")
        code, out = run_cli(["setup"])
        self.assertEqual(code, 3, out)
        with registry.open("Directory\\shell\\tyler", winreg.KEY_READ) as key:
            self.assertEqual(winreg.QueryValueEx(key, ""),
                             ("Open cmd here", winreg.REG_SZ))
            self.assertEqual(winreg.QueryValueEx(key, "Icon"),
                             ("C:\\icons\\cmd.ico", winreg.REG_SZ))
            self.assertEqual(winreg.QueryValueEx(key, "Position"),
                             (5, winreg.REG_DWORD))
        with registry.open("Directory\\shell\\tyler\\extra", winreg.KEY_READ) as key:
            self.assertEqual(winreg.QueryValueEx(key, "Note"),
                             ("keep me", winreg.REG_SZ))


class TestFlagHandling(RegistryCase):
    def test_ignored_config_and_paths_are_reported_not_fatal(self):
        code, out = run_cli(["setup", "--config", "does-not-exist.yml", "C:\\Nope"])
        self.assertEqual(code, 0, out)
        self.assertIn("setup needs no config or media paths", out)

    def test_remove_outside_setup_mode_warns(self):
        code, out = run_cli(["run", "--dry-run", "--remove",
                            "--config", write_config("removewarn.yml", MINIMAL)])
        self.assertIn("--remove is a setup-mode flag", out)
        self.assertEqual(code, 3, out)  # run mode has no cache for this scratch config

    def test_an_unknown_mode_still_exits_1(self):
        self.assertEqual(run_cli(["setups"])[0], 1)


class TestSendToShortcut(RegistryCase):
    def test_setup_creates_a_sendto_shortcut_that_reads_back(self):
        code, out = run_cli(["setup"])
        self.assertEqual(code, 0, out)
        lnk = sendto_shortcut_path()
        self.assertTrue(os.path.isfile(lnk), f"{lnk} was not created")
        target, arguments, icon = read_shortcut(lnk)
        self.assertEqual(target, interpreter())
        self.assertEqual(arguments, f'"{tyler_script()}" run')
        # WScript.Shell normalises IconLocation to "path,index" on read-back
        self.assertEqual(icon, f"{icon_path()},0")

    def test_a_second_run_refreshes_the_shortcut(self):
        run_cli(["setup"])
        code, out = run_cli(["setup"])
        self.assertEqual(code, 0, out)
        self.assertEqual(os.listdir(os.path.dirname(sendto_shortcut_path())),
                         [os.path.basename(sendto_shortcut_path())])
        _, arguments, _ = read_shortcut(sendto_shortcut_path())
        self.assertEqual(arguments, f'"{tyler_script()}" run')

    def test_remove_deletes_the_sendto_shortcut(self):
        run_cli(["setup"])
        code, out = run_cli(["setup", "--remove"])
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(sendto_shortcut_path()))
        code, out = run_cli(["setup", "--remove"])
        self.assertEqual(code, 0, out)
        self.assertIn("nothing registered", out)
