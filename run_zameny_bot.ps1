# Запуск бота замен в фоне с автоперезапуском и логом.
# Использование: правый клик -> "Выполнить с помощью PowerShell"
# Для автозапуска: Планировщик заданий Windows -> при входе в систему ->
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Users\Artem\Documents\Проект по умолчанию\run_zameny_bot.ps1"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = $root

$logDir = Join-Path $root 'logs'
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$log = Join-Path $logDir 'zameny_bot.log'
$python = Join-Path $root '.venv\Scripts\python.exe'

# Чтобы отчёты шли в нужный чат, задай REPORT_CHAT_ID (id или @username) в .env
# или раскомментируй строку ниже:
# $env:REPORT_CHAT_ID = 'me'

while ($true) {
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -Path $log -Encoding UTF8 -Value "[$stamp] START zameny_bot.py --listen"
    & $python (Join-Path $root 'zameny_bot.py') --listen *>> $log
    $code = $LASTEXITCODE
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -Path $log -Encoding UTF8 -Value "[$stamp] EXIT code=$code, перезапуск через 5 сек"
    Start-Sleep -Seconds 5
}
