<#
.SYNOPSIS
  One-time setup of the Fork Center hub repository on GitHub.

.DESCRIPTION
  Run this from the unzipped fork-center folder in PowerShell:
      powershell -ExecutionPolicy Bypass -File .\tools\setup.ps1
  It will:
    1. check that git and the GitHub CLI (gh) are installed and logged in
    2. push this folder as a PUBLIC repository (public = free Actions minutes)
    3. create the secret FC_SALT (random, only if it does not exist yet)
    4. ask for your access token and store it as secret FC_TOKEN (hidden input)
    5. optionally store FC_NOTIFY_USER and a webhook for notifications
#>
param(
    [string]$RepoName = "fork-center"
)

$ErrorActionPreference = "Continue"   # native commands report errors through $LASTEXITCODE

function Assert-Command($name, $hint) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        Write-Host "ERROR: '$name' was not found. $hint" -ForegroundColor Red
        exit 1
    }
}

function Assert-Ok($what) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: $what failed (exit code $LASTEXITCODE)." -ForegroundColor Red
        exit 1
    }
}

Write-Host "== Fork Center setup ==" -ForegroundColor Cyan
Assert-Command git "Install it with:  winget install --id Git.Git -e"
Assert-Command gh  "Install it with:  winget install --id GitHub.cli -e   (then open a new terminal)"

if (-not (Test-Path ".\forkcenter\__main__.py")) {
    Write-Host "ERROR: run this script from the fork-center folder (the one that contains 'forkcenter')." -ForegroundColor Red
    exit 1
}

# 1) GitHub login -------------------------------------------------------------
gh auth status *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "You are not logged in to the GitHub CLI. A browser window will open."
    gh auth login --web --git-protocol https
    Assert-Ok "gh auth login"
}
$login = (gh api user --jq .login).Trim()
Assert-Ok "Reading your GitHub user"
$repo = "$login/$RepoName"
Write-Host "Hub repository: $repo"

# 2) Push this folder as a PUBLIC repository ---------------------------------
if (-not (Test-Path ".git")) {
    git init -b main | Out-Null
    git add -A
    git commit -m "Fork Center setup" | Out-Null
    Assert-Ok "git commit"
}
gh repo view $repo --json name *> $null
if ($LASTEXITCODE -ne 0) {
    gh repo create $repo --public --source . --remote origin --push --description "Fork Center - automation hub"
    Assert-Ok "Creating the public repository"
} else {
    Write-Host "Repository already exists - pushing the current state."
    git remote get-url origin *> $null
    if ($LASTEXITCODE -ne 0) { git remote add origin "https://github.com/$repo.git" }
    git push -u origin main
    Assert-Ok "git push"
}

# 3) Secrets ------------------------------------------------------------------
$existing = (gh secret list --repo $repo --json name --jq ".[].name") -split "`n"

if ($existing -contains "FC_SALT") {
    Write-Host "FC_SALT exists already - keeping it (changing it would orphan your registered forks)."
} else {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $salt = -join ($bytes | ForEach-Object { $_.ToString("x2") })
    gh secret set FC_SALT --repo $repo --body $salt
    Assert-Ok "Setting FC_SALT"
    Write-Host "FC_SALT created."
}

$setToken = $true
if ($existing -contains "FC_TOKEN") {
    $answer = Read-Host "FC_TOKEN exists already. Replace it? (y/N)"
    $setToken = $answer -match '^(y|yes|j|ja)$'
}
if ($setToken) {
    Write-Host ""
    Write-Host "Paste your Personal Access Token now (see docs/SETUP.md, step 2). The input stays hidden." -ForegroundColor Yellow
    gh secret set FC_TOKEN --repo $repo
    Assert-Ok "Setting FC_TOKEN"
}

$notify = Read-Host "GitHub username to @mention in update pull requests (Enter = skip, uses the token owner)"
if ($notify.Trim()) {
    gh secret set FC_NOTIFY_USER --repo $repo --body $notify.Trim()
    Assert-Ok "Setting FC_NOTIFY_USER"
}

$hook = Read-Host "Optional webhook URL for notifications (Teams/Slack/Discord, Enter = skip)"
if ($hook.Trim()) {
    $kind = Read-Host "Webhook type: teams, slack, discord or generic"
    gh secret set FC_WEBHOOK_URL --repo $repo --body $hook.Trim()
    gh secret set FC_WEBHOOK_KIND --repo $repo --body $kind.Trim().ToLower()
    Assert-Ok "Setting webhook secrets"
}

# 4) Next steps ---------------------------------------------------------------
Write-Host ""
Write-Host "== Done ==" -ForegroundColor Green
Write-Host "Please finish these settings in the browser (one time):"
Write-Host "  1. https://github.com/$repo/settings/actions"
Write-Host "     - Fork pull request workflows: 'Require approval for all external contributors'"
Write-Host "     - Workflow permissions: 'Read repository contents and packages permissions'"
Write-Host "  2. https://github.com/$repo/actions  -> check that both Fork Center workflows are listed"
Write-Host ""
Write-Host "Create your first shadow fork:"
Write-Host "  .\tools\fork-center.ps1 add https://github.com/OWNER/REPO"
