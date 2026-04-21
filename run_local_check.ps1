param(
    [string]$ProjectRoot = ".",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 5001,
    [string]$OpenPath = "/",
    [switch]$NoBrowser,
    [switch]$ForceSqlite,
    [int]$WaitSeconds = 30
)

$ErrorActionPreference = "Stop"

function Write-Step($text) {
    Write-Host ""
    Write-Host "==> $text" -ForegroundColor Cyan
}

function Resolve-Python {
    $candidates = @("python", "py")
    foreach ($cmd in $candidates) {
        try {
            if ($cmd -eq "py") {
                & py -3 --version *> $null
                $resolved = (Get-Command py -ErrorAction Stop).Source
                return @($resolved, "-3")
            } else {
                & python --version *> $null
                $resolved = (Get-Command python -ErrorAction Stop).Source
                return @($resolved)
            }
        } catch {}
    }
    throw "Python не найден в PATH."
}

function Start-Server {
    param(
        [string]$Root,
        [string]$EntryFile,
        [string]$BindHost,
        [int]$Port
    )

    $venvPython = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) {
        $pythonExe = $venvPython
    } else {
        $pythonExe = (Get-Command python -ErrorAction Stop).Source
    }
    $env:PORT = "$Port"
    $env:WAITRESS_PORT = "$Port"
    $env:WAITRESS_HOST = "$BindHost"
    if ($ForceSqlite) {
        $env:DATABASE_ENGINE = "sqlite"
    }

    Write-Step "Запуск сервера через $EntryFile"
    $proc = Start-Process -FilePath $pythonExe -ArgumentList @($EntryFile) -WorkingDirectory $Root -PassThru
    return $proc
}

function Wait-Server {
    param(
        [string]$Url,
        [int]$Seconds
    )

    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 500) {
                return $true
            }
        } catch {}
        Start-Sleep -Seconds 1
    }
    return $false
}

$resolvedRoot = Resolve-Path $ProjectRoot
Set-Location $resolvedRoot

Write-Step "Папка проекта: $resolvedRoot"

$entryCandidates = @(
    "run_waitress.py",
    "wsgi.py",
    "bot.py"
)

$entry = $null
foreach ($candidate in $entryCandidates) {
    if (Test-Path (Join-Path $resolvedRoot $candidate)) {
        $entry = $candidate
        break
    }
}

if (-not $entry) {
    throw "Не найдена точка запуска. Ожидался один из файлов: run_waitress.py, wsgi.py, bot.py"
}

$proc = Start-Server -Root $resolvedRoot -EntryFile $entry -BindHost $BindHost -Port $Port
Start-Sleep -Seconds 2

$baseUrl = "http://$BindHost`:$Port"
$openUrl = "$baseUrl$OpenPath"

Write-Step "Ожидание запуска сервера: $baseUrl"
$ok = Wait-Server -Url $baseUrl -Seconds $WaitSeconds

if (-not $ok) {
    Write-Host ""
    Write-Host "Сервер не ответил за $WaitSeconds сек." -ForegroundColor Yellow
    Write-Host "Проверь окно процесса, .env, зависимости и логи." -ForegroundColor Yellow
    if (-not $ForceSqlite) {
        Write-Host "Если локальный PostgreSQL недоступен, попробуй: run_local_check.ps1 -ForceSqlite" -ForegroundColor Yellow
    }
    Write-Host "PID процесса: $($proc.Id)" -ForegroundColor Yellow
    exit 1
}

Write-Step "Сервер отвечает"
Write-Host "Base URL: $baseUrl" -ForegroundColor Green
Write-Host "Open URL: $openUrl" -ForegroundColor Green

if (-not $NoBrowser) {
    Write-Step "Открытие браузера"
    Start-Process $openUrl | Out-Null
}

Write-Step "Рекомендуемая ручная проверка"
Write-Host "- Главная / основной экран"
Write-Host "- Турниры"
Write-Host "- История"
Write-Host "- Мои игры"
Write-Host "- Ставки / игровой flow"
Write-Host "- Анимации / динамические блоки"

Write-Host ""
Write-Host "Если нужно остановить сервер, заверши процесс PID: $($proc.Id)" -ForegroundColor Cyan
