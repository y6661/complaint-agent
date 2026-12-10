# Windows installer build

Builds `dist\ComplaintAgent-Setup-<version>-x64.exe` (Python bundled, no code signing). User docs: `docs/INSTALL.md`.

## One-time inputs (outside the repo)

| Input | Source | Check |
|---|---|---|
| `python-3.12.10-embed-amd64.zip` | https://www.python.org/ftp/python/3.12.10/ | SHA-256 `4acbed6d...a3c3` (pinned in `build.ps1`; matches the python.org SPDX file and the MD5 on the release page) |
| Inno Setup 6.7.4 (`innosetup-6.7.4.exe`) | https://jrsoftware.org/isdl.php (GitHub release of jrsoftware/issrc) | Authenticode signature valid, signer "Pyrsys B.V." |

The defaults expect `%USERPROFILE%\ca-build\downloads\python-3.12.10-embed-amd64.zip` and Inno Setup installed per-user at
`%USERPROFILE%\ca-build\inno` (`innosetup-6.7.4.exe /VERYSILENT /CURRENTUSER /DIR=...`). Override with `-PythonZip`, `-Iscc`.

`lang/ChineseSimplified.isl` is the Simplified Chinese message file from the Inno Setup source repository (tag `is-6_7_4`,
`Files/Languages/Unofficial`), saved with a UTF-8 BOM.

## Build

```powershell
powershell -ExecutionPolicy Bypass -File installer\build.ps1
```

Steps: verify the Python zip hash -> unpack -> write `python312._pth` **without** `import site` (so a user's
`pip --user` packages can never shadow the bundled ones) -> `pip install --target ... --platform win_amd64 --only-binary=:all:`
pinned by `server/requirements-core-lock.txt` (optional `-WheelDir` for offline builds) -> copy `server/app`, `admin`,
`knowledge`, `mockdata`, `rules.default.json` (never `.env`, data, tests) -> refuse if any `.env` / `*.db` / `secret.key` /
`config.local.json` / `samples.jsonl` slipped in -> smoke-import the app with the bundled interpreter in a temp data dir ->
precompile -> ISCC. Staging goes to `build\win` and output to `dist\` (both git-ignored).

## Verify

```powershell
server\.venv\Scripts\python -I installer\verify_install.py dist\ComplaintAgent-Setup-2.2.0-x64.exe
```

Runs install -> first-run setup -> upgrade while running -> V2.0 data migration -> downgrade refusal -> uninstall while
running (data kept) -> reinstall in a scrubbed sandbox (no Python on PATH, sandboxed LOCALAPPDATA, port 8795) and
uninstalls at the end. It does not replace a test on a fresh Windows VM, and does not exercise SmartScreen.

## Files

| File | Role |
|---|---|
| `build.ps1` | build script (ASCII) |
| `ComplaintAgent.iss` | Inno Setup script (UTF-8 BOM; Chinese + English UI) |
| `launcher.py` | start / `--stop` / `--status` / `--setup-cli`; data in `%LOCALAPPDATA%\ComplaintAgent\data` |
| `verify_install.py` | end-to-end check |

Unit checks for the script constraints and the launcher live in `server/tests/test_v21_deploy.py` (class `Installer`).
