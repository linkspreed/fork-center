<#
.SYNOPSIS
  Start a Fork Center request from your terminal.

.EXAMPLE
  .\tools\fork-center.ps1 add https://github.com/owner/repo
  .\tools\fork-center.ps1 add owner/app owner/api -Target my-monorepo
  .\tools\fork-center.ps1 add owner/app#develop=frontend -Target my-monorepo -AutoMergeSafe
  .\tools\fork-center.ps1 sync -Target my-monorepo
  .\tools\fork-center.ps1 remove owner/api -Target my-monorepo
  .\tools\fork-center.ps1 unregister -Target my-monorepo
  .\tools\fork-center.ps1 add owner/secret-project -Stealth   # request is passed via a secret
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("add", "sync", "remove", "unregister")]
    [string]$Operation,

    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$Source = @(),

    [string]$Target = "",
    [ValidateSet("auto", "mirror", "monorepo")]
    [string]$Layout = "auto",
    [switch]$AutoMergeSafe,
    [switch]$KeepActions,
    [switch]$Stealth,
    [string]$Hub = $env:FORK_CENTER_REPO
)

$ErrorActionPreference = "Continue"
if (-not $Hub) {
    $login = (gh api user --jq .login).Trim()
    if ($LASTEXITCODE -ne 0) { Write-Host "Run 'gh auth login' first." -ForegroundColor Red; exit 1 }
    $Hub = "$login/fork-center"
}

$sources = ($Source -join " ").Trim()
$auto = $AutoMergeSafe.IsPresent.ToString().ToLower()
$disable = (-not $KeepActions.IsPresent).ToString().ToLower()

if ($Stealth) {
    $request = @{
        operation = $Operation; sources = $sources; target = $Target; layout = $Layout
        auto_merge_safe = $auto; disable_actions = $disable
    } | ConvertTo-Json -Compress
    # piped via stdin: Windows PowerShell 5.1 would mangle the quotes of a JSON argument
    $request | gh secret set FC_REQUEST --repo $Hub
    if ($LASTEXITCODE -ne 0) { exit 1 }
    gh workflow run fork-center-manage.yml --repo $Hub -f operation=$Operation
} else {
    $ghArgs = @("workflow", "run", "fork-center-manage.yml", "--repo", $Hub,
        "-f", "operation=$Operation", "-f", "layout=$Layout",
        "-f", "auto_merge_safe=$auto", "-f", "disable_actions=$disable")
    if ($sources) { $ghArgs += @("-f", "sources=$sources") }
    if ($Target)  { $ghArgs += @("-f", "target=$Target") }
    gh @ghArgs
}
if ($LASTEXITCODE -ne 0) { exit 1 }

Write-Host "Started. Follow the run here: https://github.com/$Hub/actions/workflows/fork-center-manage.yml"
