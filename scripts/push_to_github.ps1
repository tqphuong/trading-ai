$ErrorActionPreference = "Stop"
Set-Location "D:\trading-ai"

$git = "C:\Program Files\Git\cmd\git.exe"
$gh  = "C:\Program Files\GitHub CLI\gh.exe"

Write-Host "=== 1. Kiem tra dang nhap GitHub CLI ===" -ForegroundColor Cyan
& $gh auth status 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Chua dang nhap GitHub -> mo trinh duyet dang nhap..." -ForegroundColor Yellow
    & $gh auth login --hostname github.com --git-protocol https --web
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Dang nhap GitHub that bai. Hay thu lai!" -ForegroundColor Red
        exit 1
    }
}

$u = (& $gh api user | ConvertFrom-Json)
$uname  = if ($u.name) { $u.name } else { $u.login }
$uemail = if ($u.email) { $u.email } else { "$($u.id)+$($u.login)@users.noreply.github.com" }
Write-Host "Da xac nhan tai khoan GitHub: $($u.login) ($uname)" -ForegroundColor Green

Write-Host "=== 2. Cau hinh Git & Commit ===" -ForegroundColor Cyan
& $git config user.name "$uname"
& $git config user.email "$uemail"
& $git add -A

$envStaged = & $git diff --cached --name-only | Select-String -Pattern "^\.env$"
if ($envStaged) {
    Write-Host "FAIL-CLOSED: Phat hien .env trong danh sach commit! Huy bo." -ForegroundColor Red
    exit 1
}

$hasChanges = & $git status --porcelain
if ($hasChanges) {
    & $git commit -m "feat: Zero-Trust 7-Agent MT5 Demo Trading & Cross-Audit Council"
}

Write-Host "=== 3. Tao repo Public 'trading-ai' & Push len GitHub ===" -ForegroundColor Cyan
$hasOrigin = & $git remote
if ($hasOrigin -contains "origin") {
    & $git push -u origin main
} else {
    & $gh repo create trading-ai --public --description "Zero-Trust 7-Agent Trading & Cross-Audit Council for MT5 Demo (Trade Lab empirical architecture)" --source=. --remote=origin --push
}

Write-Host "=== HOAN TAT! LINK REPO CUA BAN: ===" -ForegroundColor Green
& $gh repo view --json url -q .url
