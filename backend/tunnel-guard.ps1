# Uni AI - end-to-end tunnel watchdog.
# Probes the public URL from the server itself. Two consecutive failures means the
# cloudflared process may still be alive while its QUIC connection is dead, so we
# kill and relaunch it. This is what the old process-existence check missed.
$log = 'C:\UniAI\logs\tunnel-guard.log'
$url = 'https://unis.vision/api/health'

function L($m) {
    $line = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '] ' + $m
    Add-Content -Path $log -Value $line -Encoding UTF8
}

function Start-Tunnel {
    if (-not (Get-Process cloudflared -ErrorAction SilentlyContinue)) {
        L 'cloudflared not running -> starting'
    }
    Start-Process -FilePath 'C:\UniAI\start-tunnel.bat' -WindowStyle Hidden
}

L 'guard started'
Start-Tunnel
$fail = 0

while ($true) {
    $code = '000'
    try {
        $raw = & curl.exe -s -o NUL -w '%{http_code}' --max-time 15 $url 2>$null
        if ($raw) { $code = ($raw | Out-String).Trim() }
    } catch {
        $code = '000'
    }

    if ($code -eq '200') {
        if ($fail -gt 0) { L ('recovered after ' + $fail + ' failed probe(s)') }
        $fail = 0
        Start-Sleep -Seconds 60
        continue
    }

    $fail++
    L ('probe failed code=' + $code + ' consecutive=' + $fail)
    if ($fail -ge 2) {
        L 'restarting cloudflared (connection looks dead)'
        & taskkill /f /im cloudflared.exe 2>&1 | Out-Null
        Start-Sleep -Seconds 4
        Start-Tunnel
        $fail = 0
        Start-Sleep -Seconds 45
    } else {
        Start-Sleep -Seconds 60
    }
}
