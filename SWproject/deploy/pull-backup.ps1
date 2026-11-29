# 서버 Redis 백업을 이 PC로 내려받기(서버 밖 사본). Windows 작업 스케줄러가 매일 실행(설치는 아래 -Install).
#   powershell -ExecutionPolicy Bypass -File deploy\pull-backup.ps1 -Server ubuntu@<서버IP>            # 지금 한 번
#   powershell -ExecutionPolicy Bypass -File deploy\pull-backup.ps1 -Server ubuntu@<서버IP> -Install   # 매일 12:00 자동
# 서버 주소는 저장소에 남기지 않으려고 인자(또는 환경 변수 MARKET_SERVER)로 받습니다(작업 스케줄러에는 등록할 때 함께 저장).
# 받은 파일에는 암호화된 토스 키·비밀번호 해시가 들어 있습니다. 이 폴더를 다른 곳에 공유하지 마세요.
param(
    [string]$Server = $env:MARKET_SERVER,
    [string]$Key = "C:\keys\market.key",
    [string]$Dest = "C:\backups\market-server",
    [int]$KeepDays = 30,
    [switch]$Install
)
$ErrorActionPreference = "Stop"
if (-not $Server) { throw "-Server ubuntu@<서버IP> 를 넣거나 환경 변수 MARKET_SERVER를 정하세요." }

if ($Install) {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Server $Server -Key `"$Key`" -Dest `"$Dest`""
    $trigger = New-ScheduledTaskTrigger -Daily -At 12:00
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "MarketServerBackupPull" -Action $action -Trigger $trigger -Settings $settings -Description "시장 분석 서버 Redis 백업 내려받기" -Force | Out-Null
    Write-Output "작업 스케줄러에 등록했습니다: MarketServerBackupPull (매일 12:00, PC가 꺼져 있었으면 켜진 뒤)"
    return
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$latest = (& ssh -i $Key -o BatchMode=yes -o ConnectTimeout=20 $Server "ls -1t /home/ubuntu/backups/redis/redis-*.rdb | head -1").Trim()
if (-not $latest) { throw "서버에 백업 파일이 없습니다." }
$name = Split-Path $latest -Leaf
$target = Join-Path $Dest $name
if (-not (Test-Path $target)) {
    & scp -i $Key -o BatchMode=yes $("${Server}:$latest") $target
    if ($LASTEXITCODE -ne 0) { throw "내려받기 실패" }
}
# 매일 판단 재료 기록 묶음(archive-날짜.tgz)도 최신 하나를 받음(없으면 건너뜀)
$archive = (& ssh -i $Key -o BatchMode=yes -o ConnectTimeout=20 $Server "ls -1t /home/ubuntu/backups/redis/archive-*.tgz 2>/dev/null | head -1")
if ($archive) {
    $archive = $archive.Trim()
    $archiveTarget = Join-Path $Dest (Split-Path $archive -Leaf)
    if (-not (Test-Path $archiveTarget)) {
        & scp -i $Key -o BatchMode=yes $("${Server}:$archive") $archiveTarget
        if ($LASTEXITCODE -ne 0) { throw "판단 재료 기록 내려받기 실패" }
    }
}
Get-ChildItem $Dest -Include "redis-*.rdb", "archive-*.tgz" -Recurse | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) } | Remove-Item -Force
"$(Get-Date -Format s) pulled $name $((Get-Item $target).Length) bytes$(if ($archive) { ' + ' + (Split-Path $archive -Leaf) })" | Add-Content (Join-Path $Dest "pull.log")
Write-Output "받음: $target$(if ($archive) { ' + ' + (Split-Path $archive -Leaf) })"
