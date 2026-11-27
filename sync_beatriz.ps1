# Sync the AudioRecording folder between the PC and Beatriz.
# Run in PowerShell:  .\sync_beatriz.ps1
#
# Opens as FEW SSH connections as possible so the server never throttles/bans them:
#   - all new files go up in ONE scp call (not one per file)
#   - the changed results come down in ONE scp call
#   - one ssh (stat) per pull
# Every ssh/scp has a hard timeout so nothing can freeze the loop.
# Windows PowerShell 5.1 compatible.

$Local     = "C:\GitProjects\vrrrroom\AudioRecording"          # PC folder (adjust)
$Remote    = "inesv@beatriz.tecnico.ulisboa.pt"
$RemoteDir = "/home/inesv/vrrroom/AudioRecording"              # absolute: scp (SFTP) does NOT expand ~
$Port      = "46643"
$PushEvery = 3                                                 # seconds between push scans
$PullEvery = 8                                                 # seconds between result pulls
$sent      = @{}

Write-Host "=== sync_beatriz v6 (batched, few connections) ===" -ForegroundColor Cyan
Write-Host "  PC      : $Local"
Write-Host "  Beatriz : ${Remote}:$RemoteDir"
Write-Host "(Ctrl+C to stop.)"

Set-Location -LiteralPath $Local        # local operands are bare filenames (no "C:")

$SshOpt = @("-o","BatchMode=yes","-o","ConnectTimeout=8")

# external command with a hard wall-clock timeout
function Invoke-Timed([string]$exe, [string[]]$argList, [int]$timeoutSec) {
    $o = [System.IO.Path]::GetTempFileName()
    $e = [System.IO.Path]::GetTempFileName()
    $ok = $false
    try {
        $p = Start-Process -FilePath $exe -ArgumentList $argList -NoNewWindow -PassThru `
             -RedirectStandardOutput $o -RedirectStandardError $e
        if ($p.WaitForExit($timeoutSec * 1000)) { $ok = ($p.ExitCode -eq 0) }
        else { try { $p.Kill() } catch {} ; $ok = $false }
    } catch { $ok = $false }
    $out = (Get-Content -LiteralPath $o -Raw -ErrorAction SilentlyContinue)
    $err = (Get-Content -LiteralPath $e -Raw -ErrorAction SilentlyContinue)
    Remove-Item -LiteralPath $o, $e -ErrorAction SilentlyContinue
    return [pscustomobject]@{ Ok = $ok; Out = $out; Err = ("$err").Trim() }
}

function Stable([string]$name) {
    $prev = -1
    for ($i = 0; $i -lt 25; $i++) {
        $it = Get-Item -LiteralPath $name -ErrorAction SilentlyContinue
        if ($null -eq $it) { return $false }
        if ($it.Length -eq $prev -and $it.Length -gt 0) { return $true }
        $prev = $it.Length
        Start-Sleep -Milliseconds 100
    }
    return $true
}

$lastPull = (Get-Date).AddSeconds(-$PullEvery)

while ($true) {

    # ---------- PUSH: send ALL new files in ONE scp ----------
    $new = @(Get-ChildItem -File -ErrorAction SilentlyContinue |
             Where-Object { ($_.Name -like '*.wav' -or $_.Name -like '*.sync.csv') `
                            -and -not $sent.ContainsKey($_.Name) })
    if ($new.Count -gt 0) {
        $ready = @($new | Where-Object { Stable $_.Name } | ForEach-Object { $_.Name })
        if ($ready.Count -gt 0) {
            $args = @("-P",$Port) + $SshOpt + $ready + @("${Remote}:${RemoteDir}/")
            $r = Invoke-Timed "scp" $args 120
            if ($r.Ok) {
                foreach ($n in $ready) { $sent[$n] = $true }
                Write-Host ("  -> sent {0} file(s): {1}" -f $ready.Count, ($ready -join ', '))
            }
            else {
                Write-Host ("  .. push failed ({0} file(s), retry next cycle) -> {1}" -f $ready.Count, $r.Err)
            }
        }
    }

    # ---------- PULL: every ~PullEvery s, get changed results in ONE scp ----------
    if (((Get-Date) - $lastPull).TotalSeconds -ge $PullEvery) {
        $lastPull = Get-Date
        Write-Host ("[{0}] checking..." -f (Get-Date -Format HH:mm:ss))
        $cmd = "cd '$RemoteDir' 2>/dev/null && stat -c '%s %n' *_words.csv *lesion_mentions.csv 2>/dev/null"
        $r = Invoke-Timed "ssh" (@("-p",$Port) + $SshOpt + @($Remote, $cmd)) 15

        $changed = @()
        foreach ($line in ($r.Out -split "`r?`n")) {
            $line = ("$line").Trim()
            if (-not $line) { continue }
            $sp = $line -split '\s+', 2
            if ($sp.Count -lt 2) { continue }
            $size = [long]($sp[0].Trim())
            $name = (Split-Path $sp[1].Trim() -Leaf).Trim()
            if (-not $name) { continue }
            $localSize = -1
            if (Test-Path -LiteralPath $name) { $localSize = (Get-Item -LiteralPath $name).Length }
            if ($localSize -ne $size) { $changed += "${Remote}:${RemoteDir}/${name}" }
        }

        if ($changed.Count -gt 0) {
            $r2 = Invoke-Timed "scp" (@("-P",$Port) + $SshOpt + $changed + @(".")) 120
            if ($r2.Ok) { Write-Host ("  <- got {0} file(s)" -f $changed.Count) }
            else        { Write-Host ("  .. pull failed -> {0}" -f $r2.Err) }
        }
    }

    Start-Sleep -Seconds $PushEvery
}