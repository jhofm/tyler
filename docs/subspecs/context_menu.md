## 16. Setup mode: the folder context menu

`py tyler.py setup` registers `tyler run` as a shell verb for directories and as a SendTo shortcut; `py tyler.py setup --remove` unregisters both. Implemented in `src/mode_setup.py`.

### 16a. Where the entries are written

| Right-click | Key (all under `HKEY_CURRENT_USER\Software\Classes`) | Placeholder Explorer substitutes |
|---|---|---|
| a folder icon | `Directory\shell\tyler` | `%1` — the folder clicked |
| the empty space inside a folder | `Directory\Background\shell\tyler` | `%V` — the folder being viewed |

Every key is under **HKCU**, so setup needs no elevation and affects only the current user. Each verb key holds the menu label as its default value, an `Icon` value naming the checkout's icon file (§16g), and a `command` subkey whose default value is the command line. setup writes nothing outside those two `shell` subtrees and the SendTo shortcut (§16f).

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

### 16f. The SendTo entry (multi-selections)

Explorer launches a `Directory\shell` verb **once per selected item**: selecting two folders and picking the verb starts two tyler processes, each tiling one folder (measured on Windows 11 build 26300, 2026-12-24; adding `MultiSelectModel` = `Player` to the verb key does not change this for this scope — measured the same day). The **Send to** menu is the opposite: it hands the whole selection to a **single** process as arguments (measured: two folders → one invocation, both paths quoted). setup therefore also writes

```
%APPDATA%\Microsoft\Windows\SendTo\Tile with tyler.lnk
```

- **target / arguments** — the interpreter and `"<tyler.py>" run`: the verb's command minus the placeholder. Explorer appends every selected path itself, quoted, so no `\.` terminator is needed — and tyler.py's own path is a file, never a drive root.
- **file selection** — when the selection is media *files* (one or several, from one or more folders), the run tiles only those files: the implicit scan probes exactly them and the pool is restricted to them, so the rest of their folders never appear (§4a). Sending a folder still tiles the whole folder, as before.
- **working directory** — the checkout root, so a relative `media-paths` entry resolves as it would when tyler is launched from the checkout (§6).
- **creation** — `WScript.Shell.CreateShortcut` through PowerShell's `-EncodedCommand` (base64 UTF-16LE), so no path can be mangled by command-line quoting or the console code page. A failed write is exit 5 (§5); the verbs stay written and re-running setup retries.
- **ownership** — setup owns `Tile with tyler.lnk` in SendTo and re-running refreshes it, the same contract as the verb rewrite in §16c.
- **`--remove`** (§16d) deletes the shortcut; an absent one is reported and is not an error.
- **`IconLocation`** — the same `assets/tyler.ico` as the verbs' `Icon` (§16g), so the Send to entry wears tyler's icon too.

The verbs remain for single-folder right-clicks under "Show more options" (§16e); the SendTo entry covers every selection size, one folder and many alike.

### 16g. The menu icon

Both verb keys carry an `Icon` value (REG_SZ): the absolute path of `assets/tyler.ico`, resolved from `src/mode_setup.py`'s parent directory like tyler.py (§16b), so re-running setup after a move (§16c) repoints it. The file is a 32-bit RGBA `.ico` ladder (16, 24, 32, 48, 64, 128, 256 px); Explorer picks the entry matching the menu's DPI scale — 16 px at 100% — which is what the classic folder menu draws. A missing icon file is not an error: Explorer falls back to its own icon, so setup never fails over the asset.

---

[← Back to tyler-spec.md](../tyler-spec.md)
