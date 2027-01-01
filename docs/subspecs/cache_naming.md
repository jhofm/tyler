## 7. Top directory and cache file naming

For each config entry:

1. `top` = the entry itself if it is a directory, otherwise the directory containing it. Absolute. A file entry shares its folder's cache file with every other entry in that folder — only the *selection* differs (file entries tile only themselves, §4a).
2. `normalize(top)`:
   - strip trailing `\` or `/`
   - lower-case
   - drop the drive-letter colon (`C:` → `c`)
   - replace every `\`, `/`, and any character not in `[a-z0-9]` with `_`
   - collapse runs of `_` into one
   - strip leading/trailing `_`
   - cut the result to 205 characters, keeping the head: NTFS allows 255 characters in
     a path component, and a cache name carries the digest (32), the separator (1),
     `__media.cache` (13) leaves 4 characters of headroom — `255 - 32 - 1 - 13 - 4 = 205`
3. Cache file = `<normalize(top)>_<md5 of the path>__media.cache` inside `scan.cache-dir`. Create it if absent.

Worked example: `~\Downloads\` → `c_users_anon_downloads_3c8f9a2b7e1d40c6a5f8b9d0e1f2a3b4__media.cache`.

Cutting the stem never merges two roots: the digest is of the whole resolved path, so
`D:\media\deep\…\one` and `D:\media\deep\…\two`, whose stems are both cut to the same 205
characters, still get separate cache files.

`normalize()` is deliberately lossy and human-readable, so it collides: `D:\a_b` and `D:\a.b` both become `a_b`. The digest ends that — it is md5 of the resolved absolute path (trailing separators stripped, lower-cased by the OS's own case rule — `os.path.normcase`, not Unicode case-folding, which would merge the distinct NTFS names `Straße` and `Strasse` — because Windows paths are case-insensitive), so two different directories never share a cache file and `C:\Media` and `C:\media` still
share one. `tests/functional/test_cache_scan.py` scans `a_b` and `a.b` in one config and
confirms two files and no ownership warning.

The `# root=` header still matters: if a cache file was hand-edited, copied in, or left behind under a name that matches a different directory, a scan whose top does not match the recorded root ignores its entries (their relpaths are relative to the other root) and rewrites the file with its own. A cache that has **no header at all** is the same hazard with no evidence: `scan` warns (`cache file … has no '# root=' header; ignoring existing entries`) and treats it as empty rather than reusing rows whose relpaths could belong to some other root, then writes the file back with the correct header. `run` has nothing to rewrite, so a headerless cache there is still exit 3 (§10.2). Cross-cache matching (§9d) is keyed by absolute path, so a line from a cache with a different recorded root is ever reused only for the file it actually describes.

Cache files written before the digest existed are not wasted: cross-cache matching (§9d) is by absolute path, so a rescan copies their entries into the new digest-named file instead of re-probing them.

---

[← Back to tyler-spec.md](../tyler-spec.md)
