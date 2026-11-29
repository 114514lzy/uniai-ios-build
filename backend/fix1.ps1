# Uni AI - restore out-of-band channel (server side)
# Downloads the fixed backend from jsdelivr, enables /api/x/exec, restarts the service.
$ErrorActionPreference = 'Continue'
$sha    = '1ae00eb5ad7dcdfa6203ff13f7aaef250edb3535'
$base   = 'https://cdn.jsdelivr.net/gh/114514lzy/uniai-ios-build@' + $sha + '/backend'
$dst    = 'C:\UniAI\app'
$python = 'C:\UniAI\python\python.exe'

Write-Output '================================================'
Write-Output ' Uni AI channel repair'
Write-Output '================================================'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Output ('admin: ' + $isAdmin)
Write-Output ('user : ' + [Environment]::UserName)
if (-not (Test-Path 'C:\UniAI')) { Write-Output 'ABORT: C:\UniAI not found - wrong machine'; exit 1 }
if (-not (Test-Path $python)) { Write-Output ('ABORT: python missing at ' + $python); exit 1 }

Write-Output ''
Write-Output '--- step 1/5 download backend ---'
New-Item -ItemType Directory -Force -Path $dst | Out-Null
foreach ($f in @('server.py', 'provider.py')) {
    $out = Join-Path $dst $f
    $bak = Join-Path $dst ($f + '.bak')
    if (Test-Path $out) { Copy-Item $out $bak -Force -ErrorAction SilentlyContinue }
    & curl.exe -sSL --max-time 240 -o $out ($base + '/' + $f)
    if (Test-Path $out) {
        $len = (Get-Item $out).Length
        Write-Output ('  ' + $f + ' = ' + $len + ' bytes')
        if ($len -lt 5000) { Write-Output '  ABORT: too small, download blocked'; exit 1 }
    } else {
        Write-Output ('  ABORT: ' + $f + ' not written'); exit 1
    }
}

Write-Output ''
Write-Output '--- step 2/5 enable exec key ---'
$envFile = Join-Path $dst '.env'
$keyLine = 'UNI_AI_EXEC_KEY=ux9Kq2mZ7rT4vB1nW8sJ'
$txt = ''
if (Test-Path $envFile) { $txt = Get-Content $envFile -Raw }
if ($null -eq $txt) { $txt = '' }
if ($txt -match 'UNI_AI_EXEC_KEY') {
    Write-Output '  key already present'
} else {
    if ($txt.Length -gt 0 -and -not $txt.EndsWith("`n")) { $txt = $txt + "`r`n" }
    $txt = $txt + $keyLine + "`r`n"
    try {
        [IO.File]::WriteAllText($envFile, $txt, (New-Object System.Text.UTF8Encoding($false)))
        Write-Output '  key appended'
    } catch {
        Write-Output ('  WRITE FAILED: ' + $_.Exception.Message)
    }
}
$verify = ''
if (Test-Path $envFile) { $verify = Get-Content $envFile -Raw }
if ($verify -match 'UNI_AI_EXEC_KEY=ux9Kq2mZ7rT4vB1nW8sJ') {
    Write-Output '  verified: key is in .env'
} else {
    Write-Output '  ABORT: .env still has no key (need admin rights)'
    exit 1
}

Write-Output ''
Write-Output '--- step 3/5 syntax check ---'
$chk = & $python -c "import ast; [ast.parse(open(f,encoding='utf-8').read(),f) for f in (r'C:\UniAI\app\server.py', r'C:\UniAI\app\provider.py')]; print('syntax ok')" 2>&1
$chkText = ($chk | Out-String).Trim()
Write-Output ('  ' + $chkText)
if ($chkText -notmatch 'syntax ok') {
    Write-Output '  ABORT: syntax failed, service NOT restarted (.bak kept)'
    exit 1
}

Write-Output ''
Write-Output '--- step 4/5 restart service ---'
Set-Content -Path 'C:\UniAI\reload.flag' -Value (Get-Date -Format o) -Encoding ascii
& schtasks /run /tn UniAI-Autostart 2>&1 | Out-Null
Write-Output '  restart triggered, waiting 25s...'
Start-Sleep -Seconds 25

Write-Output ''
Write-Output '--- step 5/5 verify channel ---'
$ok = $false
for ($i = 1; $i -le 12; $i++) {
    try {
        $r = Invoke-WebRequest -Uri ('https://unis.vision/api/x/exec?k=ux9Kq2mZ7rT4vB1nW8sJ&c=hostname') -UseBasicParsing -TimeoutSec 15
        Write-Output ('  CHANNEL OK: ' + ($r.Content -replace "\s+", ' '))
        $ok = $true
        break
    } catch {
        $code = ''
        if ($_.Exception.Message -match '\((\d{3})\)') { $code = $Matches[1] }
        Write-Output ('  waiting ' + $i + '/12 (http ' + $code + ')')
        Start-Sleep -Seconds 10
    }
}
if (-not $ok) {
    Write-Output '  CHANNEL STILL DOWN'
    Write-Output '  check: Get-Content C:\UniAI\logs\server.out -Tail 30'
}
Write-Output ''
Write-Output 'DONE'
