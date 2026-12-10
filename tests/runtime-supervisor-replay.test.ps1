$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# Load the real decision functions without starting the supervisor or Docker.
$Source = Join-Path (Split-Path $PSScriptRoot -Parent) 'runtime-supervisor.ps1'
$Ast = [System.Management.Automation.Language.Parser]::ParseFile($Source, [ref]$null, [ref]$null)
foreach ($Name in @('Wait-Docker','Test-ContainerFile','Test-RuntimeHealthy','Invoke-RuntimeRecovery','Reconcile-All','Reconcile-Container')) {
    $Definition = $Ast.Find({
        param($Node)
        $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq $Name
    }, $true)
    if ($null -eq $Definition) { throw "Missing runtime supervisor function: $Name" }
    . ([scriptblock]::Create($Definition.Extent.Text))
}

$Docker = 'Invoke-FixtureDocker'
$Pwsh = 'synthetic-recovery'
$Control = $PSScriptRoot
$LastRecovery = @{}
$Fixture = @{
    Engine = $true; Running = $true; Health = 'healthy'; Secret = $true
    RecoveryExit = 0; Recoveries = 0; HealthInspects = 0; Waits = 0
    State = @(); Log = @()
}
$Runtime = [pscustomobject]@{
    name = 'example-runtime'
    enabled = $true
    event_containers = @('example-gateway')
    health = [pscustomobject]@{ checks = @([pscustomobject]@{
        container = 'example-gateway'; require_healthy = $true; required_files = @('/run/synthetic/token')
    }) }
    recovery = [pscustomobject]@{ script = $PSCommandPath; working_directory = $PSScriptRoot; arguments = @('replay') }
    cooldown_seconds = 30
    recovery_wait_seconds = 1
}

function Get-RuntimeConfig { return $Runtime }
function Test-DockerReady { return $Fixture.Engine }
function Write-State([string]$Status) { $Fixture.State += $Status }
function Write-SupervisorLog([string]$Message) { $Fixture.Log += $Message }
function Start-Sleep([int]$Seconds, [int]$Milliseconds) {
    $Fixture.Waits++
    if ($Seconds -eq 3) { $Fixture.Engine = $true }
}
function Invoke-FixtureDocker {
    Set-Variable -Name LASTEXITCODE -Value 0 -Scope 1
    if (($args -join '|') -ceq 'inspect|--format|{{json .State}}|example-gateway') {
        $Fixture.HealthInspects++
        return @{ Running = $Fixture.Running; Health = @{ Status = $Fixture.Health } } | ConvertTo-Json -Compress
    }
    if (($args -join '|') -ceq 'inspect|--format|{{json .Config.Entrypoint}}|example-gateway') {
        return '["/dockerlocal-rs"]'
    }
    if (($args -join '|') -ceq 'exec|example-gateway|/dockerlocal-rs|--secret-present|/run/synthetic/token') {
        if (-not $Fixture.Secret) { Set-Variable -Name LASTEXITCODE -Value 1 -Scope 1 }
        return
    }
    throw 'Unexpected Docker operation during offline replay.'
}
function Start-Process {
    param([string]$FilePath, [string[]]$ArgumentList, [string]$WorkingDirectory,
          [string]$WindowStyle, [string]$RedirectStandardOutput, [string]$RedirectStandardError,
          [switch]$Wait, [switch]$PassThru)
    if ($FilePath -cne $Pwsh -or $WindowStyle -cne 'Hidden' -or -not $PassThru) {
        throw 'Unexpected recovery process during offline replay.'
    }
    $Fixture.Recoveries++
    if ($Fixture.RecoveryExit -eq 0) {
        $Fixture.Running = $true
        $Fixture.Health = 'healthy'
        $Fixture.Secret = $true
    }
    return [pscustomobject]@{ ExitCode = $Fixture.RecoveryExit }
}

Reconcile-All -Reason docker-connected
if ($Fixture.Recoveries -ne 0) { throw 'Healthy startup must stay idle.' }

$Fixture.Secret = $false
Reconcile-Container -Container example-gateway -Action restart
if ($Fixture.Recoveries -ne 1 -or -not $Fixture.Secret) {
    throw 'Restart with a missing temporary file must recover once.'
}

$Fixture.Health = 'unhealthy'
Reconcile-Container -Container example-gateway -Action 'health_status: unhealthy'
if ($Fixture.Recoveries -ne 1) { throw 'Cooldown must suppress duplicate recovery.' }

$LastRecovery.Clear()
$Fixture.RecoveryExit = 7
Reconcile-Container -Container example-gateway -Action 'health_status: unhealthy'
if ($Fixture.Recoveries -ne 2 -or -not ($Fixture.Log -like '*recovery failed exit_code=7*')) {
    throw 'Failed recovery must be recorded.'
}

# An intentional stop is represented in config, which survives reconnect.
$LastRecovery.Clear()
$Fixture.Running = $false
$Fixture.Engine = $false
$Fixture.RecoveryExit = 0
$Runtime.enabled = $false
$ChecksBefore = $Fixture.HealthInspects
Wait-Docker
Reconcile-All -Reason docker-connected
if ($Fixture.State[-1] -cne 'waiting_for_docker' -or
    $Fixture.HealthInspects -ne $ChecksBefore -or $Fixture.Recoveries -ne 2) {
    throw 'Reconnect must leave an explicitly disabled profile alone.'
}

# The same stop on an enabled profile is an outage and must be reconciled.
$Runtime.enabled = $true
Reconcile-All -Reason docker-connected
if ($Fixture.Recoveries -ne 3 -or -not $Fixture.Running) {
    throw 'Reconnect must recover an enabled stopped profile.'
}
Write-Output 'RUNTIME_SUPERVISOR_REPLAY_OK'
