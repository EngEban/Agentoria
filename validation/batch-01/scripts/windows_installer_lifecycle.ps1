# K1: NSIS installer lifecycle test (run on Windows CI after Tauri NSIS build).
# Installs silently to a temp dir, launches installed app, verifies sidecars,
# backend health + unauthenticated rejection, clean shutdown (no orphans),
# silent uninstall and file removal. Logs JSON evidence to $EvidenceDir.
param(
  [Parameter(Mandatory=$true)][string]$Installer,
  [string]$EvidenceDir = "ci-logs/windows/installer-lifecycle"
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $EvidenceDir | Out-Null
$result = [ordered]@{ installer = $Installer; steps = @() }
# Initialized BEFORE try: the finally block must never reference an
# unset $installDir. Previously, a failure before assignment made
# "$installDir*" expand to "*", matching (and killing) every
# agentoria-backend/runner process on the machine.
$installDir = $null
$app = $null
$appDataDir = $null
$canaryFile = $null
$canaryDirCreated = $false
function Step($name, $ok, $detail) {
  $result.steps += [ordered]@{ name=$name; ok=[bool]$ok; detail="$detail" }
  Write-Host ("[{0}] {1}: {2}" -f ($(if($ok){'PASS'}else{'FAIL'})), $name, $detail)
  if (-not $ok) { throw "STEP FAILED: $name - $detail" }
}
try {
if (-not (Test-Path -LiteralPath $Installer)) { throw "Installer not found: $Installer" }
if (-not $env:RUNNER_TEMP) { throw "RUNNER_TEMP is not set; refusing to guess an install dir" }
if (-not $env:APPDATA) { throw "APPDATA is not set; cannot verify user-data policy" }
$installDir = Join-Path $env:RUNNER_TEMP "agentoria-install-test"
# Only ever recursively delete the exact test dir under RUNNER_TEMP.
$resolvedTemp = [IO.Path]::GetFullPath($env:RUNNER_TEMP)
$resolvedInstall = [IO.Path]::GetFullPath($installDir)
if (-not $resolvedInstall.StartsWith($resolvedTemp, [StringComparison]::OrdinalIgnoreCase) -or
    (Split-Path $resolvedInstall -Leaf) -ne 'agentoria-install-test') {
  throw "Refusing unsafe install dir: $resolvedInstall"
}
if (Test-Path -LiteralPath $installDir) { Remove-Item -LiteralPath $installDir -Recurse -Force }
$hash = (Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash
$result.installerSha256 = $hash
# Silent install. NSIS /D must be the LAST argument and its path must
# NOT be quoted, even when it contains spaces (NSIS parses the rest of
# the command line as the path). Start-Process -ArgumentList would
# quote "/D=C:\path with spaces", which NSIS then treats literally,
# so pass a raw Arguments string via ProcessStartInfo instead.
$psi = [Diagnostics.ProcessStartInfo]::new()
$psi.FileName = $Installer
$psi.Arguments = "/S /D=$installDir"
$psi.UseShellExecute = $false
$p = [Diagnostics.Process]::Start($psi)
if (-not $p.WaitForExit(300000)) { $p.Kill(); throw 'installer timed out after 300s' }
Step 'silent-install' ($p.ExitCode -eq 0) "exit=$($p.ExitCode) sha256=$hash"
$appExes = @(Get-ChildItem -LiteralPath $installDir -Filter *.exe | Where-Object { $_.Name -notmatch 'uninstall|backend|runner' })
Step 'app-exe-present' ($appExes.Count -eq 1) "count=$($appExes.Count) $(if ($appExes.Count -eq 1) { $appExes[0].FullName })"
$appExe = $appExes[0]
foreach ($side in @('agentoria-backend.exe','agentoria-runner.exe')) {
  Step "sidecar-$side" (Test-Path -LiteralPath (Join-Path $installDir $side)) $side
}
# Launch installed app, capture stderr supervisor lines
$errLog = Join-Path $EvidenceDir 'app-stderr.log'
$app = Start-Process -FilePath $appExe.FullName -WorkingDirectory $installDir -RedirectStandardError $errLog -PassThru
$ready = $false
for ($i=0; $i -lt 60; $i++) {
  Start-Sleep -Seconds 1
  if ((Test-Path -LiteralPath $errLog) -and (Select-String -LiteralPath $errLog -Pattern 'state=ready' -Quiet)) { $ready = $true; break }
  if ($app.HasExited) { break }
}
Step 'supervisor-ready' $ready 'stderr state=ready (health+authenticated status verified by host)'
# PyInstaller onefile = bootloader parent + child that actually runs.
# Selecting the first same-name process can pick the bootloader (no
# listening socket) and flake. Select by listening socket joined to
# an install-dir backend process instead.
$backendProcs = @(Get-Process -Name 'agentoria-backend' -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($installDir, [StringComparison]::OrdinalIgnoreCase) })
Step 'backend-sidecar-running' ($backendProcs.Count -ge 1) "pids=$($backendProcs.Id -join ',')"
$listener = $null
foreach ($proc in $backendProcs) {
  $conn = Get-NetTCPConnection -State Listen -OwningProcess $proc.Id -ErrorAction SilentlyContinue |
    Where-Object LocalAddress -eq '127.0.0.1' | Select-Object -First 1
  if ($conn) { $listener = $conn; break }
}
$port = if ($listener) { $listener.LocalPort } else { $null }
Step 'backend-loopback-port' ($null -ne $port) "port=$port owningPid=$(if ($listener) { $listener.OwningProcess })"
try {
  Invoke-WebRequest -Uri "http://127.0.0.1:$port/api/status" -UseBasicParsing -TimeoutSec 5 | Out-Null
  Step 'unauthenticated-rejected' $false 'request unexpectedly succeeded'
} catch {
  $code = $_.Exception.Response.StatusCode.value__
  Step 'unauthenticated-rejected' ($code -in 401,403) "status=$code"
}
$health = Invoke-WebRequest -Uri "http://127.0.0.1:$port/health" -UseBasicParsing -TimeoutSec 5
Step 'health-ok' ($health.StatusCode -eq 200) "status=$($health.StatusCode)"
# H1: health must identify the real Control Plane backend
# (app/backend_main.py), not the Batch 01 spike backend.
$healthBody = $health.Content | ConvertFrom-Json
Step 'health-service-control-plane' ($healthBody.service -eq 'agentoria-control-plane') "service=$($healthBody.service)"
# Close app, verify no orphans
$graceful = $false
try { $graceful = $app.CloseMainWindow() } catch {}
for ($i=0; $i -lt 15 -and -not $app.HasExited; $i++) { Start-Sleep -Seconds 1 }
$closedGracefully = $app.HasExited
if (-not $app.HasExited) { Stop-Process -Id $app.Id -Force -ErrorAction SilentlyContinue; $app.WaitForExit(5000) | Out-Null }
Step 'app-closed' $app.HasExited "gracefulCloseRequested=$graceful"
Step 'app-closed-gracefully' $closedGracefully 'app exited on CloseMainWindow without force-kill'
Start-Sleep -Seconds 3
$orphans = @(Get-Process -Name 'agentoria-backend','agentoria-runner' -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($installDir, [StringComparison]::OrdinalIgnoreCase) })
Step 'no-orphan-sidecars' ($orphans.Count -eq 0) "orphans=$($orphans.Count) scopedToInstallDir"
foreach ($o in $orphans) { Stop-Process -Id $o.Id -Force -ErrorAction SilentlyContinue }
# Silent uninstall
$uninst = Get-ChildItem -LiteralPath $installDir -Filter 'uninstall*.exe' | Select-Object -First 1
Step 'uninstaller-present' ($null -ne $uninst) "$(if ($uninst) { $uninst.Name })"
# Tauri app_data_dir on Windows is %APPDATA%\<bundle identifier>
# (dev.agentoria.validation from tauri.conf.json), NOT the product
# name. The old canary used APPDATA\AgentoriaValidation, which the
# app never touches, so "user data preserved" proved nothing -- and
# it then recursively deleted that directory.
$appDataDir = Join-Path $env:APPDATA 'dev.agentoria.validation'
$canaryDirCreated = -not (Test-Path -LiteralPath $appDataDir)
New-Item -ItemType Directory -Force $appDataDir | Out-Null
$canaryFile = Join-Path $appDataDir ("lifecycle-canary-" + [Guid]::NewGuid().ToString('N') + ".txt")
Set-Content -LiteralPath $canaryFile 'preserve-me'
$u = Start-Process -FilePath $uninst.FullName -ArgumentList '/S' -PassThru
if (-not $u.WaitForExit(300000)) { $u.Kill(); throw 'uninstaller timed out after 300s' }
for ($i=0; $i -lt 30 -and (Test-Path -LiteralPath $appExe.FullName); $i++) { Start-Sleep -Seconds 1 }
Step 'silent-uninstall' ($u.ExitCode -eq 0) "exit=$($u.ExitCode)"
$remaining = @('agentoria-backend.exe','agentoria-runner.exe') | Where-Object { Test-Path -LiteralPath (Join-Path $installDir $_) }
Step 'files-removed' ((-not (Test-Path -LiteralPath $appExe.FullName)) -and $remaining.Count -eq 0) "app exe + sidecars removed; remaining=$($remaining -join ',')"
# The real DB the backend created must survive uninstall too, not
# only a canary file placed by this script.
$dbFile = Join-Path $appDataDir 'agentoria.db'
Step 'user-db-preserved' (Test-Path -LiteralPath $dbFile) "db=$dbFile"
Step 'user-data-preserved' ((Test-Path -LiteralPath $canaryFile) -and ((Get-Content -LiteralPath $canaryFile -Raw).Trim() -eq 'preserve-me')) 'app-data canary preserved per policy'
} catch {
  $result.error = "$_"
  throw
} finally {
  # Evidence on failure too; never let evidence/cleanup mask the error.
  try {
    $result | ConvertTo-Json -Depth 5 | Out-File (Join-Path $EvidenceDir 'lifecycle.json') -Encoding utf8
  } catch { Write-Warning "could not write lifecycle evidence: $_" }
  if ($installDir) {
    Get-Process -Name 'agentoria-backend','agentoria-runner' -ErrorAction SilentlyContinue |
      Where-Object { $_.Path -and $_.Path.StartsWith($installDir, [StringComparison]::OrdinalIgnoreCase) } |
      ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
  }
  if ($app -and -not $app.HasExited) {
    Stop-Process -Id $app.Id -Force -ErrorAction SilentlyContinue
  }
  # Remove only our canary file; remove the data dir only if this test
  # created it and it is now empty. Never recursively delete user data.
  if ($canaryFile -and (Test-Path -LiteralPath $canaryFile)) {
    Remove-Item -LiteralPath $canaryFile -Force -ErrorAction SilentlyContinue
  }
  if ($canaryDirCreated -and $appDataDir -and (Test-Path -LiteralPath $appDataDir) -and
      -not (Get-ChildItem -LiteralPath $appDataDir -Force -ErrorAction SilentlyContinue)) {
    Remove-Item -LiteralPath $appDataDir -Force -ErrorAction SilentlyContinue
  }
}
Write-Host 'INSTALLER LIFECYCLE: ALL PASS'
