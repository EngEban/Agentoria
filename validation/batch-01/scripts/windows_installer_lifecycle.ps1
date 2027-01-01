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
function Step($name, $ok, $detail) {
  $result.steps += [ordered]@{ name=$name; ok=[bool]$ok; detail="$detail" }
  Write-Host ("[{0}] {1}: {2}" -f ($(if($ok){'PASS'}else{'FAIL'})), $name, $detail)
  if (-not $ok) { throw "STEP FAILED: $name - $detail" }
}
try {
$installDir = Join-Path $env:RUNNER_TEMP "agentoria-install-test"
if (Test-Path $installDir) { Remove-Item -Recurse -Force $installDir }
$hash = (Get-FileHash $Installer -Algorithm SHA256).Hash
$result.installerSha256 = $hash
# Silent install (NSIS: /S, /D must be last and unquoted path without spaces)
$p = Start-Process -FilePath $Installer -ArgumentList @('/S', "/D=$installDir") -Wait -PassThru
Step 'silent-install' ($p.ExitCode -eq 0) "exit=$($p.ExitCode) sha256=$hash"
$appExe = Get-ChildItem $installDir -Filter *.exe | Where-Object { $_.Name -notmatch 'uninstall|backend|runner' } | Select-Object -First 1
Step 'app-exe-present' ($null -ne $appExe) "$($appExe.FullName)"
foreach ($side in @('agentoria-backend.exe','agentoria-runner.exe')) {
  Step "sidecar-$side" (Test-Path (Join-Path $installDir $side)) $side
}
# Launch installed app, capture stderr supervisor lines
$errLog = Join-Path $EvidenceDir 'app-stderr.log'
$app = Start-Process -FilePath $appExe.FullName -WorkingDirectory $installDir -RedirectStandardError $errLog -PassThru
$ready = $false; $backend = $null
for ($i=0; $i -lt 60; $i++) {
  Start-Sleep -Seconds 1
  $backend = Get-Process -Name 'agentoria-backend' -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$installDir*" } | Select-Object -First 1
  if ((Test-Path $errLog) -and (Select-String -Path $errLog -Pattern 'state=ready' -Quiet)) { $ready = $true; break }
  if ($app.HasExited) { break }
}
Step 'backend-sidecar-running' ($null -ne $backend) "pid=$($backend.Id)"
Step 'supervisor-ready' $ready 'stderr state=ready (health+authenticated status verified by host)'
# Unauthenticated request must be rejected on backend listening port
$port = (Get-NetTCPConnection -State Listen -OwningProcess $backend.Id -ErrorAction SilentlyContinue |
  Where-Object LocalAddress -eq '127.0.0.1' | Select-Object -First 1).LocalPort
Step 'backend-loopback-port' ($null -ne $port) "port=$port"
try {
  Invoke-WebRequest -Uri "http://127.0.0.1:$port/api/status" -UseBasicParsing -TimeoutSec 5 | Out-Null
  Step 'unauthenticated-rejected' $false 'request unexpectedly succeeded'
} catch {
  $code = $_.Exception.Response.StatusCode.value__
  Step 'unauthenticated-rejected' ($code -in 401,403) "status=$code"
}
$health = Invoke-WebRequest -Uri "http://127.0.0.1:$port/health" -UseBasicParsing -TimeoutSec 5
Step 'health-ok' ($health.StatusCode -eq 200) "status=$($health.StatusCode)"
# Close app, verify no orphans
$graceful = $false
try { $graceful = $app.CloseMainWindow() } catch {}
for ($i=0; $i -lt 15 -and -not $app.HasExited; $i++) { Start-Sleep -Seconds 1 }
if (-not $app.HasExited) { Stop-Process -Id $app.Id -Force -ErrorAction SilentlyContinue }
Step 'app-closed' $app.HasExited "gracefulCloseRequested=$graceful"
Start-Sleep -Seconds 3
$orphans = @(Get-Process -Name 'agentoria-backend','agentoria-runner' -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$installDir*" })
Step 'no-orphan-sidecars' ($orphans.Count -eq 0) "orphans=$($orphans.Count) scopedToInstallDir"
foreach ($o in $orphans) { Stop-Process -Id $o.Id -Force -ErrorAction SilentlyContinue }
# Silent uninstall
$uninst = Get-ChildItem $installDir -Filter 'uninstall*.exe' | Select-Object -First 1
Step 'uninstaller-present' ($null -ne $uninst) "$($uninst.Name)"
$userData = Join-Path $env:APPDATA 'AgentoriaValidation\canary.txt'
New-Item -ItemType Directory -Force (Split-Path $userData) | Out-Null
Set-Content $userData 'preserve-me'
$u = Start-Process -FilePath $uninst.FullName -ArgumentList '/S' -Wait -PassThru
for ($i=0; $i -lt 30 -and (Test-Path $appExe.FullName); $i++) { Start-Sleep -Seconds 1 }
Step 'silent-uninstall' ($u.ExitCode -eq 0) "exit=$($u.ExitCode)"
Step 'files-removed' (-not (Test-Path $appExe.FullName)) 'app exe removed after poll'
Step 'user-data-preserved' ((Test-Path $userData) -and ((Get-Content $userData) -eq 'preserve-me')) 'APPDATA canary preserved per policy'
Remove-Item -Recurse -Force (Split-Path $userData) -ErrorAction SilentlyContinue
} catch {
  $result.error = "$_"
  throw
} finally {
  $result | ConvertTo-Json -Depth 5 | Out-File (Join-Path $EvidenceDir 'lifecycle.json') -Encoding utf8
  Get-Process -Name 'agentoria-backend','agentoria-runner' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -like "$installDir*" } |
    ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
}
Write-Host 'INSTALLER LIFECYCLE: ALL PASS'
