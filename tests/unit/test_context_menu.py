"""setup mode's verb logic against a stand-in registry (docs/tyler-spec.md §16).

Nothing here touches the real registry: the collision rule, the verb layout, the
placeholders and --remove are all exercised in memory, and the SendTo shortcut
writer is stood in for the same way, so no case spawns powershell or writes to
the real SendTo folder.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

import src.mode_setup as mode_setup
from src.mode_setup import (MENU_LABEL, MENU_NAME, Registry, TARGETS, entry_command,
                            icon_path, interpreter, setup, tyler_script)


class FakeRegistry(Registry):
    """{key: default value}; subkeys are derived from the keys present."""

    def __init__(self, seed=None):
        super().__init__()
        self.values = dict(seed or {})
        self.named = {}

    def read(self, path):
        return self.values.get(path)

    def write(self, path, data, name=""):
        (self.values if name == "" else self.named)[path] = data

    def subkeys(self, path):
        prefix = path + "\\"
        return sorted({k[len(prefix):].split("\\")[0]
                       for k in self.values if k.startswith(prefix)})

    def delete(self, path):
        if path not in self.values:
            return False
        for key in [k for k in self.values if k == path or k.startswith(path + "\\")]:
            del self.values[key]
        return True


class DenyingRegistry(FakeRegistry):
    """A registry whose writes fail like a permission error (winerror 5)."""

    def write(self, path, data, name=""):
        raise OSError(5, "access denied")


class DeniedReadRegistry(FakeRegistry):
    """A registry whose reads of `denied` (a key-path prefix) fail like an
    access-denied error (winerror 5), as an ACL-deny would."""

    def __init__(self, seed=None, denied=""):
        super().__init__(seed)
        self.denied = denied

    def read(self, path):
        if self.denied and path.startswith(self.denied):
            raise OSError(5, "access denied")
        return super().read(path)

    def subkeys(self, path):
        if self.denied and path.startswith(self.denied):
            raise OSError(5, "access denied")
        return super().subkeys(path)


class FakeSendTo:
    """Stands in for the SendTo shortcut writer; `files` is its store."""

    def __init__(self):
        self.files = {}
        self.created = []
        self.deleted = []
        self.deny = False

    def create(self, path, target, arguments, workdir, description, icon):
        self.created.append(path)
        if self.deny:
            raise OSError(5, "access denied")
        self.files[path] = (target, arguments, workdir, description, icon)

    def delete(self, path):
        self.deleted.append(path)
        return self.files.pop(path, None) is not None


SENDTO = FakeSendTo()
_REAL_CREATE = mode_setup.create_sendto_shortcut
_REAL_DELETE = mode_setup.delete_sendto_shortcut


def setUpModule():
    mode_setup.create_sendto_shortcut = SENDTO.create
    mode_setup.delete_sendto_shortcut = SENDTO.delete


def tearDownModule():
    mode_setup.create_sendto_shortcut = _REAL_CREATE
    mode_setup.delete_sendto_shortcut = _REAL_DELETE


def verb(reg, path):
    """(label, command) of the verb at `path`, or (None, None) when absent."""
    entry = f"{path}\\{MENU_NAME}"
    return reg.read(entry), reg.read(f"{entry}\\command")


class TestRegister(unittest.TestCase):
    def test_both_targets_get_a_label_and_a_run_command(self):
        reg = FakeRegistry()
        self.assertEqual(setup(reg), 0)
        for path, placeholder in TARGETS:
            label, command = verb(reg, path)
            self.assertEqual(label, MENU_LABEL)
            self.assertIn('" run "', command)
            self.assertEqual(command.split(" run ")[1], f'"{placeholder}\\."')

    def test_paths_are_quoted_and_absolute(self):
        reg = FakeRegistry()
        setup(reg)
        _, command = verb(reg, TARGETS[0][0])
        self.assertTrue(command.startswith(f'"{interpreter()}" '))
        self.assertTrue(f'"{tyler_script()}" run ' in command)
        self.assertTrue(command.endswith(r'run "%1\."'))

    def test_rerunning_on_its_own_verb_is_idempotent(self):
        reg = FakeRegistry()
        setup(reg)
        before = verb(reg, "Directory\\Background\\shell")
        self.assertEqual(setup(reg), 0)
        self.assertEqual(verb(reg, "Directory\\Background\\shell"), before)
        self.assertEqual(len(reg.subkeys("Directory\\Background\\shell")), 1)

    def test_both_targets_carry_the_checkout_icon(self):
        reg = FakeRegistry()
        setup(reg)
        for path, _ in TARGETS:
            self.assertEqual(reg.named[f"{path}\\{MENU_NAME}"], icon_path())

    def test_a_tyler_verb_from_an_old_path_is_refreshed(self):
        reg = FakeRegistry({
            "Directory\\shell\\tyler": "Tile with tyler",
            "Directory\\shell\\tyler\\command":
                '"C:\\Old\\python.exe" "C:\\Old\\tyler.py" run "%1"',
        })
        self.assertEqual(setup(reg), 0)
        _, command = verb(reg, "Directory\\shell")
        self.assertNotIn("C:\\Old\\", command)
        self.assertIn('" run "', command)


class TestCollision(unittest.TestCase):
    def test_a_foreign_verb_named_tyler_is_not_overwritten(self):
        reg = FakeRegistry({
            "Directory\\shell\\tyler": "Open cmd here",
            "Directory\\shell\\tyler\\command": "cmd.exe /c cd /d %1",
        })
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        self.assertEqual(verb(reg, "Directory\\shell"),
                         ("Open cmd here", "cmd.exe /c cd /d %1"))
        # the other target, which is free, is still untouched by the refused run
        self.assertEqual(verb(reg, "Directory\\Background\\shell"), (None, None))

    def test_a_tyler_key_with_no_command_subkey_is_foreign(self):
        reg = FakeRegistry({"Directory\\Background\\shell\\tyler": "Some verb"})
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        self.assertEqual(verb(reg, "Directory\\Background\\shell"), ("Some verb", None))

    def test_tyler_label_without_command_is_a_half_written_registration(self):
        # tyler's exact label with no command subkey: setup completes it rather
        # than refusing (§16c)
        reg = FakeRegistry({"Directory\\Background\\shell\\tyler": MENU_LABEL})
        self.assertEqual(setup(reg), 0)
        label, command = verb(reg, "Directory\\Background\\shell")
        self.assertEqual(label, MENU_LABEL)
        self.assertIn(f'"{tyler_script()}" run ', command)
        self.assertTrue(command.endswith(r'run "%V\."'))

    def test_tyler_label_with_a_foreign_command_is_still_foreign(self):
        # the label rule only covers a *missing* command: tyler's label paired
        # with someone else's command is a renamed third-party verb
        reg = FakeRegistry({
            "Directory\\shell\\tyler": MENU_LABEL,
            "Directory\\shell\\tyler\\command": "cmd.exe /c cd /d %1",
        })
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        _, command = verb(reg, "Directory\\shell")
        self.assertEqual(command, "cmd.exe /c cd /d %1")

    def test_a_tyler_verb_pointing_at_scan_mode_is_foreign(self):
        reg = FakeRegistry({
            "Directory\\shell\\tyler": "Tile with tyler",
            "Directory\\shell\\tyler\\command":
                f'"{interpreter()}" "{tyler_script()}" scan "%1"',
        })
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)

    def test_a_non_string_command_default_is_refused_as_foreign(self):
        # a foreign REG_DWORD default: QueryValueEx hands back an int, which
        # must be refused with exit 3 - not crash the ownership check with a
        # TypeError, and not count as a missing command (the label alone would
        # otherwise look like a half-written registration)
        reg = FakeRegistry({
            "Directory\\shell\\tyler": MENU_LABEL,
            "Directory\\shell\\tyler\\command": 7,
        })
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        self.assertEqual(reg.read("Directory\\shell\\tyler\\command"), 7)
        # the free target is still untouched by the refused run
        self.assertEqual(verb(reg, "Directory\\Background\\shell"), (None, None))

    def test_a_multi_sz_command_default_is_not_mistaken_for_tyler_own(self):
        # REG_MULTI_SZ elements 'tyler.py' and ' run ' satisfy the ownership
        # check as element membership if the type is not required first; the
        # default is a list, so the verb is foreign and must be refused
        reg = FakeRegistry({
            "Directory\\shell\\tyler": "Open with something",
            "Directory\\shell\\tyler\\command": ["tyler.py", " run "],
        })
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        self.assertEqual(reg.read("Directory\\shell\\tyler\\command"),
                         ["tyler.py", " run "])

    def test_a_command_subkey_without_a_default_value_is_not_half_written(self):
        # read() returning None does not prove the command subkey is absent:
        # a foreign verb wearing tyler's exact label whose command subkey
        # carries only named values (DelegateExecute & co.) must be refused,
        # not completed (§16c)
        reg = FakeRegistry({"Directory\\shell\\tyler": MENU_LABEL})
        reg.values["Directory\\shell\\tyler\\command"] = None  # subkey present, no default
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 3)
        self.assertEqual(reg.read("Directory\\shell\\tyler"), MENU_LABEL)
        self.assertIsNone(reg.read("Directory\\shell\\tyler\\command"))
        # the free target is still untouched by the refused run
        self.assertEqual(verb(reg, "Directory\\Background\\shell"), (None, None))

    def test_a_sibling_verb_survives(self):
        reg = FakeRegistry({"Directory\\shell\\Other": "Other verb"})
        setup(reg)
        self.assertEqual(reg.read("Directory\\shell\\Other"), "Other verb")
        self.assertEqual(set(reg.subkeys("Directory\\shell")), {MENU_NAME, "Other"})


class TestScanFailure(unittest.TestCase):
    def test_an_unreadable_key_during_the_scan_is_exit_5_not_a_traceback(self):
        # an ACL-denied key under a shell subtree must be a controlled runtime
        # failure naming the scanned subtree, like the write/delete paths -
        # not an OSError traceback with exit 1
        reg = DeniedReadRegistry({"Directory\\shell\\Locked\\command": "cmd.exe"},
                                 "Directory\\shell\\Locked")
        with self.assertRaises(SystemExit) as exit_:
            setup(reg)
        self.assertEqual(exit_.exception.code, 5)
        # the errored run wrote nothing
        self.assertNotIn("Directory\\shell\\tyler", reg.values)


class TestRemove(unittest.TestCase):
    def test_remove_deletes_only_tyler_verbs(self):
        reg = FakeRegistry({"Directory\\shell\\Other": "Other verb"})
        setup(reg)
        self.assertEqual(setup(reg, remove=True), 0)
        for path, _ in TARGETS:
            self.assertEqual(verb(reg, path), (None, None))
        self.assertEqual(reg.subkeys("Directory\\shell"), ["Other"])

    def test_remove_of_absent_verbs_is_not_an_error(self):
        self.assertEqual(setup(FakeRegistry(), remove=True), 0)

    def test_a_write_failure_is_exit_5(self):
        with self.assertRaises(SystemExit) as exit_:
            setup(DenyingRegistry())
        self.assertEqual(exit_.exception.code, 5)


class TestCommandShape(unittest.TestCase):
    def test_entry_command_quotes_both_paths(self):
        command = entry_command(r"C:\Program Files\Python\python.exe",
                                r"C:\My Tyler\tyler.py", "%1")
        self.assertEqual(command,
                         f'"C:\\Program Files\\Python\\python.exe" '
                         f'"C:\\My Tyler\\tyler.py" run "%1\\."')

    def test_a_drive_root_substitution_terminates_inside_the_quotes(self):
        # %V on a drive root substitutes "C:\"; a trailing backslash would
        # escape the closing quote, so the placeholder gets a "\." terminator
        command = entry_command(r"C:\Python\python.exe", r"C:\t\tyler.py", "%V")
        self.assertTrue(command.endswith(r'run "%V\."'))
        substituted = command.replace("%V", "C:\\")  # simulate Explorer
        self.assertEqual(substituted.split(" run ")[1], '"C:\\\\."')

    def test_the_two_targets_use_the_placeholders_explorer_documents(self):
        self.assertEqual({p for _, p in TARGETS}, {"%1", "%V"})


class TestSendTo(unittest.TestCase):
    def setUp(self):
        SENDTO.files.clear()
        SENDTO.created.clear()
        SENDTO.deleted.clear()
        SENDTO.deny = False

    def test_setup_registers_a_sendto_shortcut_for_the_selection(self):
        reg = FakeRegistry()
        self.assertEqual(setup(reg), 0)
        path = mode_setup.sendto_shortcut_path()
        self.assertEqual(SENDTO.created, [path])
        target, arguments, workdir, _, icon = SENDTO.files[path]
        self.assertEqual(target, interpreter())
        self.assertEqual(arguments, f'"{tyler_script()}" run')
        self.assertEqual(workdir, os.path.dirname(tyler_script()))
        self.assertEqual(icon, icon_path())

    def test_a_second_run_refreshes_the_shortcut(self):
        reg = FakeRegistry()
        setup(reg)
        setup(reg)
        self.assertEqual(len(SENDTO.created), 2)
        self.assertEqual(len(SENDTO.files), 1)  # the same path, overwritten

    def test_remove_deletes_the_sendto_shortcut(self):
        reg = FakeRegistry()
        setup(reg)
        self.assertEqual(setup(reg, remove=True), 0)
        self.assertEqual(SENDTO.files, {})
        self.assertEqual(SENDTO.deleted, [mode_setup.sendto_shortcut_path()])

    def test_remove_without_a_shortcut_is_not_an_error(self):
        self.assertEqual(setup(FakeRegistry(), remove=True), 0)
        self.assertEqual(SENDTO.files, {})

    def test_a_denied_shortcut_write_is_exit_5(self):
        SENDTO.deny = True
        with self.assertRaises(SystemExit) as exit_:
            setup(FakeRegistry())
        self.assertEqual(exit_.exception.code, 5)
