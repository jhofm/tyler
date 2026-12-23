r"""Functional suite: setup mode against the real HKCU registry (§16).

Only `HKCU\Software\Classes\Directory\shell\tyler` and
`HKCU\Software\Classes\Directory\Background\shell\tyler` are written, and every
case restores whatever it found there, so the suite is safe to re-run and leaves
the user's own registration (or absence of one) exactly as it was.
"""
import os
import unittest

from .support import MEDIA, TCT, rel, run_cli, write_config

from src.mode_setup import MENU_NAME, Registry, TARGETS, tyler_script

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


class RegistryCase(unittest.TestCase):
    """Every case starts from a clean `tyler` verb and restores what it found."""

    def setUp(self):
        self.saved = {path: verb(path) for path in PATHS}
        for path in PATHS:
            registry.delete(f"{path}\\{MENU_NAME}")

    def tearDown(self):
        for path, (label, command) in self.saved.items():
            registry.delete(f"{path}\\{MENU_NAME}")
            if label is not None:
                registry.write(f"{path}\\{MENU_NAME}", label)
            if command is not None:
                registry.write(f"{path}\\{MENU_NAME}\\command", command)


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
