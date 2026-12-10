# Build the Complaint Agent Windows installer (V2.1 P8).
#
#   powershell -ExecutionPolicy Bypass -File installer\build.ps1
#
# Inputs (downloaded once by the maintainer, outside the repo):
#   - Official Python embeddable package, checked against its published SHA-256 below.
#   - Inno Setup 6 (ISCC.exe).
# Wheels come from PyPI (or -WheelDir for offline builds), pinned by server\requirements-core-lock.txt.
# Output: dist\ComplaintAgent-Setup-<version>-x64.exe and a .sha256 file. Not code-signed.
# V2.4: -Edition b builds the B edition (dist\ComplaintAgent-B-Setup-<version>-x64.exe): same program, separate product
# that installs side by side; the B investigation agent decides cases by default (see installer\launcher.py).
param(
    [string]$PythonZip = "$env:USERPROFILE\ca-build\downloads\python-3.12.10-embed-amd64.zip",
    [string]$PythonSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3",
    [string]$Iscc = "$env:USERPROFILE\ca-build\inno\ISCC.exe",
    [string]$BuildPython = "",
    [string]$WheelDir = "",
    [string]$Version = "",
    [ValidateSet('standard', 'b')][string]$Edition = 'standard'
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Server = Join-Path $Root 'server'
$B = Join-Path $Root 'build\win'
$App = Join-Path $B 'app'
$Py = Join-Path $App 'python'
if (-not $BuildPython) { $BuildPython = Join-Path $Server '.venv\Scripts\python.exe' }
if (-not $Version) {
    $m = Select-String -Path (Join-Path $Server 'app\version.py') -Pattern '^VERSION = "([^"]+)"'
    $Version = $m.Matches[0].Groups[1].Value
}
Write-Host "== Complaint Agent $Version ($Edition edition)"

# 1. verify inputs
foreach ($f in @($PythonZip, $Iscc, $BuildPython)) { if (-not (Test-Path $f)) { throw "missing: $f" } }
$h = (Get-FileHash $PythonZip -Algorithm SHA256).Hash.ToLower()
if ($h -ne $PythonSha256) { throw "Python embeddable SHA-256 mismatch: $h" }

# 2. clean staging dir (build\win is git-ignored)
if (Test-Path $B) { Remove-Item $B -Recurse -Force }
New-Item -ItemType Directory -Force $App | Out-Null

# 3. Python embeddable. sys.path is exactly what the ._pth lists. "import site" stays OFF so the user's own
#    %APPDATA%\Python\Python312\site-packages (pip --user) can never shadow the bundled packages.
Expand-Archive -Path $PythonZip -DestinationPath $Py
$pth = Get-ChildItem $Py -Filter 'python*._pth' | Select-Object -First 1
$zipName = (Get-ChildItem $Py -Filter 'python3*.zip' | Select-Object -First 1).Name
[IO.File]::WriteAllText($pth.FullName, "$zipName`r`n.`r`nLib\site-packages`r`n", [Text.Encoding]::ASCII)

# 4. wheels for win_amd64 / CPython 3.12, binary only, pinned by the core lock
$site = Join-Path $Py 'Lib\site-packages'
$pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-cache-dir', '--no-compile', '--target', $site,
    '--platform', 'win_amd64', '--python-version', '3.12', '--implementation', 'cp', '--only-binary=:all:',
    '-r', (Join-Path $Server 'requirements.txt'), '-c', (Join-Path $Server 'requirements-core-lock.txt'))
if ($WheelDir) { $pipArgs += @('--no-index', '--find-links', $WheelDir) }
& $BuildPython @pipArgs
if ($LASTEXITCODE) { throw "pip failed ($LASTEXITCODE)" }
Get-ChildItem $site -Directory -Filter 'bin' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
if (Get-ChildItem $site -Filter '*.pth') { throw "a bundled package needs .pth processing (site is disabled)" }

# 5. server code (same set as the Docker image; never .env, data, tests or tools)
$dst = Join-Path $App 'server'
foreach ($d in @('app', 'admin', 'knowledge', 'mockdata')) {
    robocopy (Join-Path $Server $d) (Join-Path $dst $d) /E /XD __pycache__ /XF *.pyc .env /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy $d failed" }
}
foreach ($f in @('rules.default.json', 'requirements.txt', 'requirements-core-lock.txt')) { Copy-Item (Join-Path $Server $f) $dst }
Copy-Item (Join-Path $PSScriptRoot 'launcher.py') $App
# B investigation engine (server\app\agent_b.py imports research.plan_b from the install root). Engine code only:
# no tests, notes or __pycache__.
$pb = Join-Path $App 'research\plan_b'
New-Item -ItemType Directory -Force $pb | Out-Null
Get-ChildItem (Join-Path $Root 'research\plan_b') -Filter '*.py' | Where-Object { $_.Name -notlike 'test_*' } |
    ForEach-Object { Copy-Item $_.FullName $pb }
# B investigation kernel (b_core, imported by server\app\agent_b.py from the install root).
$bc = Join-Path $App 'b_core'
New-Item -ItemType Directory -Force $bc | Out-Null
Get-ChildItem (Join-Path $Root 'b_core') -Filter '*.py' | ForEach-Object { Copy-Item $_.FullName $bc }
if ($Edition -eq 'b') {
    '{"edition": "b", "data": "ComplaintAgentB", "port": 8796}' | Set-Content -Encoding ascii (Join-Path $App 'edition.json')
}
Copy-Item (Join-Path $Root 'LICENSE') $App
$leak = Get-ChildItem $App -Recurse -Force -Include '.env', '*.db', 'secret.key', 'config.local.json', 'samples.jsonl'
if ($leak) { throw "refusing to package: $($leak.FullName -join ', ')" }

# 6. smoke test with the bundled interpreter, isolated from any system Python
$pyexe = Join-Path $Py 'python.exe'
$smoke = Join-Path $env:TEMP ("ca-build-smoke-" + [guid]::NewGuid().ToString('N'))
$saved = @{}
foreach ($k in @('PYTHONHOME', 'PYTHONPATH', 'DATA_DIR', 'CA_PACKAGED', 'APP_ENV', 'ADMIN_TOKEN', 'STAFF_TOKENS', 'LLM_API_KEY', 'DEEPSEEK_API_KEY', 'DEMO_MODE')) {
    $saved[$k] = [Environment]::GetEnvironmentVariable($k, 'Process'); [Environment]::SetEnvironmentVariable($k, $null, 'Process')
}
try {
    $env:DATA_DIR = $smoke; $env:CA_PACKAGED = '1'; $env:SCHEDULER_ENABLED = '0'
    & $pyexe -c "import sys; sys.path.insert(0, r'$dst'); import app.main as m; from app import agent_b; import research.plan_b.cognition; import b_core; b_core.engine.Tool; from app.version import VERSION; assert VERSION == '$Version', VERSION; print('smoke ok', sys.version.split()[0], VERSION, len(m.app.routes), 'routes')"
    if ($LASTEXITCODE) { throw "smoke test failed" }
} finally {
    foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k], 'Process') }
    Remove-Item Env:SCHEDULER_ENABLED -ErrorAction SilentlyContinue
    if (Test-Path $smoke) { Remove-Item $smoke -Recurse -Force }
}

# 7. precompile (program dir is read-only at runtime; PYTHONDONTWRITEBYTECODE is set by the launcher)
& $pyexe -m compileall -q -j 0 $dst $site | Out-Null
Get-ChildItem $App -Recurse -Force -Include '*.db', 'secret.key' | ForEach-Object { throw "smoke left data in program dir: $_" }

# 8. compile installer
$out = Join-Path $Root 'dist'
& $Iscc /Q "/DAppVersion=$Version" "/DBuildDir=$App" "/DOutDir=$out" "/DEdition=$Edition" (Join-Path $PSScriptRoot 'ComplaintAgent.iss')
if ($LASTEXITCODE) { throw "ISCC failed ($LASTEXITCODE)" }
$exe = Join-Path $out ($(if ($Edition -eq 'b') { "ComplaintAgent-B-Setup-$Version-x64.exe" } else { "ComplaintAgent-Setup-$Version-x64.exe" }))
$sha = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower()
"$sha  $(Split-Path -Leaf $exe)" | Set-Content -Encoding ascii "$exe.sha256"
Write-Host "== built $exe ($([math]::Round((Get-Item $exe).Length / 1MB, 1)) MB) sha256 $sha"
