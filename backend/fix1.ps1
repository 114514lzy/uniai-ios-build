# Uni AI - one-shot repair: stop the harmful watchdog, restore out-of-band channel
# Run as Administrator ON THE SERVER. Does NOT touch network adapters.
$ErrorActionPreference = 'SilentlyContinue'
$sha    = '75e9c2e9e02d7058e275e0385b9d937a2c041170'
$base   = 'https://cdn.jsdelivr.net/gh/114514lzy/uniai-ios-build@' + $sha + '/backend'
$dst    = 'C:\UniAI\app'
$python = 'C:\UniAI\python\python.exe'
$key    = 'ux9Kq2mZ7rT4vB1nW8sJ'

Write-Output '================================================'
Write-Output ' Uni AI repair'
Write-Output '================================================'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Output ('admin: ' + $isAdmin)
if (-not $isAdmin) { Write-Output 'ABORT: need admin. Right-click -> Run as administrator.'; Read-Host; exit 1 }
if (-not (Test-Path 'C:\UniAI')) { Write-Output 'ABORT: C:\UniAI not found - wrong machine'; Read-Host; exit 1 }
if (-not (Test-Path $python)) { Write-Output ('ABORT: python missing at ' + $python); Read-Host; exit 1 }

# ---- 1. stop network watchdog (root cause of the repeated outages) -------
Write-Output ''
Write-Output '--- step 1: stop network watchdog ---'
$found = @()
foreach ($n in @('UniAI-NetWatchdog','UniAI-TunnelGuard','UniAI-Watchdog')) {
    $q = & schtasks /query /tn $n 2>&1
    if ($LASTEXITCODE -eq 0) {
        $found += $n
        & schtasks /change /tn $n /disable 2>&1 | Out-Null
        & schtasks /end /tn $n 2>&1 | Out-Null
        Write-Output ('  disabled ' + $n)
    }
}
if ($found.Count -eq 0) { Write-Output '  no watchdog task present (ok)' }
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'net-watchdog|tunnel-guard' } | ForEach-Object {
    Write-Output ('  kill pid ' + $_.ProcessId)
    Stop-Process -Id $_.ProcessId -Force
}
if (Test-Path 'C:\UniAI\net-watchdog.ps1') {
    Move-Item 'C:\UniAI\net-watchdog.ps1' 'C:\UniAI\net-watchdog.ps1.disabled' -Force
    Write-Output '  net-watchdog.ps1 -> .disabled'
}

# ---- 2. download fixed backend (retry: network may be flaky) ------------
Write-Output ''
Write-Output '--- step 2: download fixed backend ---'
$tmp = 'C:\UniAI\_fix'
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
$want = @{ 'server.py' = 39714; 'provider.py' = 11125 }
$allOk = $true
foreach ($f in @('server.py','provider.py')) {
    $out = Join-Path $tmp $f
    $got = $false
    for ($i = 1; $i -le 6; $i++) {
        Remove-Item $out -Force
        try {
            Invoke-WebRequest -Uri ($base + '/' + $f) -OutFile $out -TimeoutSec 40 -UseBasicParsing
            if ((Get-Item $out).Length -eq $want[$f]) { $got = $true; break }
        } catch { }
        $sz = 0
        if (Test-Path $out) { $sz = (Get-Item $out).Length }
        Write-Output ('  retry ' + $i + ' for ' + $f + ' (got ' + $sz + ' want ' + $want[$f] + ')')
        Start-Sleep -Seconds 3
    }
    if ($got) { Write-Output ('  OK ' + $f + ' = ' + (Get-Item $out).Length + ' bytes') }
    else { Write-Output ('  FAILED: ' + $f); $allOk = $false }
}
if (-not $allOk) {
    Write-Output 'ABORT: download failed (network unstable). NOTHING was changed. Run again later.'
    Read-Host
    exit 2
}

# ---- 3. backup + install ------------------------------------------------
Write-Output ''
Write-Output '--- step 3: backup + install ---'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$bk = 'C:\UniAI\backup\' + $stamp
New-Item -ItemType Directory -Force -Path $bk | Out-Null
foreach ($f in @('server.py','provider.py','.env')) {
    $p = Join-Path $dst $f
    if (Test-Path $p) { Copy-Item $p (Join-Path $bk $f) -Force }
}
Write-Output ('  backup -> ' + $bk)
Copy-Item (Join-Path $tmp 'server.py')  (Join-Path $dst 'server.py')  -Force
Copy-Item (Join-Path $tmp 'provider.py') (Join-Path $dst 'provider.py') -Force
Write-Output '  files installed'

# ---- 4. exec key --------------------------------------------------------
Write-Output ''
Write-Output '--- step 4: exec key ---'
$envFile = Join-Path $dst '.env'
if (-not (Test-Path $envFile)) { New-Item -ItemType File -Force -Path $envFile | Out-Null }
$raw = Get-Content $envFile -Raw
if ($raw -notmatch 'UNI_AI_EXEC_KEY') {
    Add-Content -Path $envFile -Value ('UNI_AI_EXEC_KEY=' + $key) -Encoding ascii
    Write-Output '  key appended'
} else {
    Write-Output '  key already present'
}

# ---- 5. syntax check (rollback if broken) -------------------------------
Write-Output ''
Write-Output '--- step 5: syntax check ---'
& $python -c "import ast;ast.parse(open(r'C:\UniAI\app\server.py',encoding='utf-8').read());ast.parse(open(r'C:\UniAI\app\provider.py',encoding='utf-8').read());print('SYNTAX OK')"
if ($LASTEXITCODE -ne 0) {
    Write-Output 'ABORT: syntax error -> rolling back'
    Copy-Item (Join-Path $bk 'server.py')  (Join-Path $dst 'server.py')  -Force
    Copy-Item (Join-Path $bk 'provider.py') (Join-Path $dst 'provider.py') -Force
    Read-Host
    exit 3
}

# ---- 6. restart service -------------------------------------------------
Write-Output ''
Write-Output '--- step 6: restart service ---'
Set-Content 'C:\UniAI\reload.flag' (Get-Date -Format o) -Encoding ascii
& schtasks /run /tn UniAI-Autostart 2>&1 | Out-Null
Write-Output '  restart issued'
Start-Sleep -Seconds 30

# ---- 7. verify ----------------------------------------------------------
Write-Output ''
Write-Output '--- step 7: verify channel ---'
$ok = $false
for ($i = 1; $i -le 14; $i++) {
    try {
        $r = Invoke-RestMethod -Uri ('https://unis.vision/api/x/exec?k=' + $key + '&c=hostname') -TimeoutSec 12
        Write-Output ('  CHANNEL OK: ' + $r.out.Trim())
        $ok = $true
        break
    } catch { Write-Output ('  waiting ' + $i) }
    Start-Sleep -Seconds 8
}
Write-Output ''
if ($ok) {
    Write-Output '========================================'
    Write-Output ' DONE - remote channel is back.'
    Write-Output '========================================'
} else {
    Write-Output 'WARNING: service restarted but channel not confirmed.'
    Write-Output 'Wait 2 more minutes, then check the website.'
}
Write-Output ''
Write-Output 'Press Enter to close...'
Read-Host
