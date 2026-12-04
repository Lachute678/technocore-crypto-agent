# Đặt lịch Windows Task Scheduler: mỗi 5 phút chạy tools/send_presigned_claim.py (xin faucet testnet bằng chữ ký
# đã ký sẵn — KHÔNG cần seed). Script tự bỏ qua khi chưa tới giờ, nên chạy dày cũng không gửi thừa yêu cầu.
#
# Chạy một lần trong PowerShell (không cần quyền admin), từ thư mục repo:
#   powershell -ExecutionPolicy Bypass -File tools\install_faucet_task.ps1
# Gỡ lịch:
#   Unregister-ScheduledTask -TaskName "FLOP testnet faucet claim" -Confirm:$false
# Nhật ký: %LOCALAPPDATA%\flop-faucet\claim.log

$ErrorActionPreference = "Stop"
$TaskName = "FLOP testnet faucet claim"
$Repo = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $Repo "tools\send_presigned_claim.py"
# Python thật có `requests` — bỏ qua lối tắt Microsoft Store (WindowsApps\python.exe chỉ in "Python was not found").
# Ưu tiên venv đang kích hoạt; đặt $env:FAUCET_PYTHON để chỉ định thẳng.
$Candidates = @($env:FAUCET_PYTHON, $(if ($env:VIRTUAL_ENV) { Join-Path $env:VIRTUAL_ENV "Scripts\python.exe" })) +
    @(Get-Command python -All -ErrorAction SilentlyContinue | ForEach-Object Source)
$Python = $Candidates | Where-Object { $_ -and (Test-Path $_) -and $_ -notlike "*\WindowsApps\*" } |
    Where-Object { & $_ -c "import requests" 2>$null; $LASTEXITCODE -eq 0 } | Select-Object -First 1
if (-not $Python) { throw "Không tìm thấy Python có gói requests. Đặt `$env:FAUCET_PYTHON = <đường dẫn python.exe> rồi chạy lại." }
$LogDir = Join-Path $env:LOCALAPPDATA "flop-faucet"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "claim.log"

if (-not (Test-Path (Join-Path $env:USERPROFILE ".flop-faucet\faucet_presigned.json"))) {
    Write-Warning "Chưa có file chữ ký ký sẵn. Chạy trước: python tools\presign_faucet.py --expect <địa chỉ ví agent>"
}

# cmd /c để ghi nhật ký (stdout + stderr) nối vào claim.log; PYTHONIOENCODING để tiếng Việt không vỡ.
# -u: ghi nhật ký ngay từng dòng — không có nó, lượt bị ngắt giữa chừng (0xC000013A) mất sạch nhật ký đang đệm.
$Arg = "/c set PYTHONIOENCODING=utf-8 && `"$Python`" -u `"$Script`" >> `"$Log`" 2>&1"
# conhost --headless: chạy cmd KHÔNG mở cửa sổ (không thì lịch 5 phút bật cửa sổ cmd đen lên màn hình mỗi lượt).
$Action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless cmd.exe $Arg" -WorkingDirectory $Repo
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$Settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 25) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "Gửi yêu cầu xin faucet FLOP testnet đã ký sẵn khi tới giờ (không lưu seed)." -Force | Out-Null

Write-Host "Đã đặt lịch '$TaskName': mỗi 5 phút, đánh thức máy nếu đang ngủ, chạy bù nếu lỡ giờ."
Write-Host "Nhật ký: $Log"
