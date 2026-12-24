## 16. Setup mode: the folder context menu

`py tyler.py setup` registers `tyler run` as a shell verb for directories; `py tyler.py setup --remove` unregisters it. Implemented in `src/mode_setup.py`.

### 16a. Where the entries are written

| Right-click | Key (all under `HKEY_CURRENT_USER\Software\Classes`) | Placeholder Explorer substitutes |
|---|---|---|
| a folder icon | `Directory\shell\tyler` | `%1` — the folder clicked |
| the empty space inside a folder | `Directory\Background\shell\tyler` | `%V` — the folder being viewed |

Every key is under **HKCU**, so setup needs no elevation and affects only the current user. Each verb key holds the menu label as its default value and a `command` subkey whose default value is the command line. setup writes nothing outside those two `shell` subtrees.

### 16b. The command line registered

```
"<interpreter>" "<absolute tyler.py>" run "<placeholder>\."
```

- **interpreter** — `sys.executable` of the invocation that ran setup. `py` is not guaranteed to be on PATH for a process Explorer starts, so the entry names the interpreter actually in use.
- **tyler.py** — resolved from `src/mode_setup.py`'s parent directory, never from the working directory, so the entry works whatever folder Explorer is viewing and survives a move of the checkout.
- Both are quoted, so paths containing spaces survive Explorer's command parsing.
- **`\.` terminator** — the substituted folder is terminated with `\.` inside the quotes. Without it a drive-root substitution (`%V` = `C:\`) ends the quoted argument with a backslash that escapes the closing quote under Windows' argument rules, and Python receives `C:"` instead of the path (measured with `CommandLineToArgvW`). `C:\.` normalises to the drive root itself, and `run <path>...` resolves paths with `os.path.abspath`.

### 16c. Name collisions

If a key named `tyler` already exists in either `shell` subtree, setup **refuses** to overwrite it: exit 3 (§5) naming the key and its current command. A verb counts as tyler's when its command contains `tyler.py` and ` run `, **or** when it carries tyler's exact label (`Tile with tyler`) with no `command` subkey — a half-written registration, which setup completes instead of refusing. Anything else is foreign, including tyler's label paired with a command that is not tyler's run command (a renamed third-party verb stays untouched). Re-running setup on an entry that is already tyler's is idempotent — the label and command are refreshed, which is how a moved checkout is fixed.

### 16d. `--remove`

Deletes the `tyler` verb key and its subtree in both targets. A target that was not registered is reported and is not an error (exit 0). No sibling verb is touched.

### 16e. What Windows 11 shows

Registry verbs of this shape are the classic shortcut-menu mechanism; on Windows 11 they surface under the menu's **"Show more options"** rather than the trimmed first-level menu. As with everything else here (§14), correctness is proven by reading the keys back, not by looking at the screen.

---

[← Back to tyler-spec.md](../tyler-spec.md)
