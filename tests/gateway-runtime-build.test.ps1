# Run the actual builder against synthetic Docker output; no daemon is needed.
$ErrorActionPreference = 'Stop'
$Root = Split-Path $PSScriptRoot -Parent
$Builder = Join-Path $Root 'build-gateway-runtime.ps1'
$Hash = (Get-FileHash -LiteralPath (Join-Path $Root 'Dockerfile.gateway')).Hash
$Digest = 'sha256:' + ('a' * 64)
$Tag = 'dockerlocal-gateway:node-26.15.0-r3'
if (-not (Select-String -LiteralPath (Join-Path $Root 'compose.public.yaml') -SimpleMatch "image: $Tag" -Quiet) -or
    -not (Select-String -LiteralPath (Join-Path $Root 'rust/gateway_check.py') -SimpleMatch "GATEWAY_IMAGE = `"$Tag`"" -Quiet)) {
    throw 'Gateway build, Compose, and runtime checks must use the same local-only tag.'
}
# A shared mutable fixture avoids script-scope shadowing when the real builder
# runs in a child script scope. Mimic native exit status in the caller's scope.
$SourceRevision = 'e' * 40
$GatewayFixture = @{Exists=$false;RejectScan=$false;WrongHash=$false;WrongRevision=$false;Dirty=$false;Builds=0;Scans=0;Tags=0;Releases=0}
function git {
    Set-Variable -Name LASTEXITCODE -Value 0 -Scope 1
    if ($args -contains 'status') { if ($GatewayFixture.Dirty) { return ' M Dockerfile.gateway' }; return }
    if ($args -contains 'rev-parse') { return $SourceRevision }
    throw 'Unexpected Git command.'
}
function docker {
    Set-Variable -Name LASTEXITCODE -Value 0 -Scope 1
    if ($args[0] -eq 'image' -and $args[1] -eq 'ls') {
        if ($GatewayFixture.Exists) { return $Tag }
        return
    }
    if ($args[0] -eq 'build') {
        $GatewayFixture.Builds++
        $Files = @(Get-ChildItem -LiteralPath $args[-1] -Force)
        if ($Files.Count -ne 1 -or $Files[0].Name -cne 'Dockerfile' -or
            ($args -notcontains "GATEWAY_DOCKERFILE_SHA256=$Hash") -or
            ($args -notcontains "org.opencontainers.image.revision=$SourceRevision")) {
            throw 'Unexpected build context or identity.'
        }
        return
    }
    if ($args[0] -eq 'image' -and $args[1] -eq 'inspect') {
        if ($args[3] -ceq '{{.Id}}') { return $Digest }
        if ($args[3] -ceq '{{index .Config.Labels "org.opencontainers.image.revision"}}') {
            if ($GatewayFixture.WrongRevision) { return 'unknown' }
            return $SourceRevision
        }
        if ($GatewayFixture.WrongHash) { return ('b' * 64) }
        return $Hash
    }
    if ($args[0] -eq 'scout') {
        if ($args[-1] -cne ('local://' + $Digest) -or $args -notcontains '--only-fixed' -or
            $args -notcontains '--exit-code' -or $args -notcontains 'critical,high' -or
            $args -notcontains (Join-Path $Root 'security\vex\gateway.openvex.json')) {
            throw 'Scan was not bound to the reviewed candidate.'
        }
        $GatewayFixture.Scans++
        if ($GatewayFixture.RejectScan) { Set-Variable -Name LASTEXITCODE -Value 2 -Scope 1 }
        return
    }
    if ($args[0] -eq 'tag') {
        if ($args[1] -cne $Digest -or $args[2] -cne $Tag -or $GatewayFixture.Exists) { throw 'Unexpected tag mutation.' }
        $GatewayFixture.Tags++
        $GatewayFixture.Exists = $true
        return
    }
    if ($args[0] -ceq 'image' -and $args[1] -ceq 'rm') {
        if (-not $GatewayFixture.Exists -or $args.Count -ne 4 -or $args[2] -cne '--no-prune' -or $args[3] -cnotmatch '^dockerlocal-gateway:reviewed-[a-f0-9]{32}$') { throw 'Unsafe temporary gateway tag cleanup.' }
        $GatewayFixture.Releases++; return
    }
    throw 'Unexpected Docker command.'
}
function Assert-Blocked([string]$Expected) {
    $Before = $GatewayFixture.Tags
    $Blocked = $false
    try { & $Builder | Out-Null }
    catch {
        if ($_.Exception.Message -notlike $Expected) { throw }
        $Blocked = $true
    }
    if (-not $Blocked) { throw "Gateway build did not reject fixture: $Expected" }
    if ($GatewayFixture.Tags -ne $Before) { throw 'Rejected gateway candidate mutated the live tag.' }
}
$GatewayFixture.Dirty=$true
Assert-Blocked '*requires a clean source checkout*'
$GatewayFixture.Dirty=$false
$GatewayFixture.WrongRevision=$true
Assert-Blocked '*source revision missing or invalid*'
$GatewayFixture.WrongRevision=$false
$GatewayFixture.RejectScan = $true
Assert-Blocked '*did not pass Scout*'
$GatewayFixture.RejectScan = $false
& $Builder | Out-Null
if (-not $GatewayFixture.Exists -or $GatewayFixture.Tags -ne 1 -or $GatewayFixture.Builds -ne 3 -or $GatewayFixture.Scans -ne 2 -or $GatewayFixture.Releases -ne 1) { throw 'Reviewed gateway build failed fixture.' }
& $Builder | Out-Null
if ($GatewayFixture.Tags -ne 1 -or $GatewayFixture.Builds -ne 3 -or $GatewayFixture.Scans -ne 3 -or $GatewayFixture.Releases -ne 1) { throw 'Existing versioned tag was replaced.' }
$GatewayFixture.WrongHash = $true
Assert-Blocked '*advance the revision tag*'
# Test the production readiness function without Docker or actual sleeping.
$Ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'promote-mcp-runtime.ps1'), [ref]$null, [ref]$null)
$Definition = $Ast.Find({param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq 'Wait-DockerLocalGatewayReady'}, $true)
if ($null -eq $Definition) { throw 'Expected gateway readiness function missing.' }
. ([scriptblock]::Create($Definition.Extent.Text))
$Readiness = @{Attempts=0;Failures=2;Sleeps=0}
function docker {
    if (($args[0..3] -join '|') -cne 'exec|dockerlocal-gateway|node|-e' -or
        $args[4] -notlike '*127.0.0.1:8080/healthz*') { throw 'Unexpected readiness command.' }
    $Readiness.Attempts++
    $Code = if ($Readiness.Attempts -le $Readiness.Failures) { 1 } else { 0 }
    Set-Variable -Name LASTEXITCODE -Value $Code -Scope 1
}
function Start-Sleep {
    param([int]$Seconds)
    if ($Seconds -ne 2) { throw 'Unexpected readiness retry delay.' }
    $Readiness.Sleeps++
}
Wait-DockerLocalGatewayReady
if ($Readiness.Attempts -ne 3 -or $Readiness.Sleeps -ne 2) { throw 'Transient readiness failure was not retried.' }
$Readiness.Attempts=0; $Readiness.Failures=100; $Readiness.Sleeps=0
$Blocked = $false
try { Wait-DockerLocalGatewayReady } catch {
    if ($_.Exception.Message -notlike '*HTTP readiness failed after bounded retries*') { throw }
    $Blocked=$true
}
if (-not $Blocked -or $Readiness.Attempts -ne 30) { throw 'Persistent readiness failure was not bounded.' }

# Exercise the exact local promotion guard without touching Docker or the real runtime.
$Promotion = Join-Path $Root 'promote-mcp-runtime.ps1'
$LocalAppDataBefore = $env:LOCALAPPDATA
$FixtureAppData = Join-Path ([IO.Path]::GetTempPath()) ('gateway-promotion-' + [guid]::NewGuid().ToString('N'))
try {
    $env:LOCALAPPDATA = $FixtureAppData
    $FixtureRuntime = Join-Path $FixtureAppData 'DockerLocalMCP/containerized'
    $FixturePublic = Join-Path $FixtureRuntime 'public'
    $FixtureGateway = Join-Path $FixturePublic 'gateway'
    New-Item -ItemType Directory -Path $FixtureGateway -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $Root 'compose.public.yaml') -Destination $FixtureRuntime
    Copy-Item -LiteralPath (Join-Path $Root 'public/gateway/gateway.mjs') -Destination $FixtureGateway
    Set-Content -LiteralPath (Join-Path $FixturePublic 'gateway.env') -Value '# Synthetic fixture'

    function git {
        Set-Variable -Name LASTEXITCODE -Value 0 -Scope 1
        switch ($args[2]) {
            'rev-parse' { return $Root }
            'remote' { return 'https://github.com/LurigeLars/Docker-MCP.git' }
            'branch' { return 'main' }
            'status' { return }
            default { throw 'Unexpected Git command during gateway promotion.' }
        }
    }
    function docker {
        Set-Variable -Name LASTEXITCODE -Value 0 -Scope 1
        if (($args -join '|') -ceq "image|inspect|--format|{{.Id}}|$Tag") { return $Digest }
        if (($args -join '|') -ceq 'inspect|--format|{{.Config.Image}}|{{.State.Running}}|{{.Image}}|dockerlocal-gateway') {
            return "$Tag|true|$Digest"
        }
        throw 'Unexpected Docker command during gateway-only fixture.'
    }
    foreach ($Case in @(
        @{Target='Edge'; Id=$Digest; Error='*requires DockerLocal*'},
        @{Target='DockerLocal'; Id='invalid'; Error='*exact reviewed image ID*'},
        @{Target='DockerLocal'; Id=('sha256:' + ('b' * 64)); Error='*does not match the approved gateway image*'}
    )) {
        $Blocked = $false
        try { & $Promotion -Target $Case.Target -GatewayOnly -ExpectedGatewayImageId $Case.Id | Out-Null }
        catch {
            if ($_.Exception.Message -notlike $Case.Error) { throw }
            $Blocked = $true
        }
        if (-not $Blocked) { throw 'Unapproved gateway promotion accepted.' }
    }
    $Current = @(& $Promotion -Target DockerLocal -GatewayOnly -ExpectedGatewayImageId $Digest)
    if ($Current.Count -ne 1 -or $Current[0] -cne "DOCKERLOCAL_GATEWAY_ALREADY_CURRENT $Tag") {
        throw 'Gateway-only promotion must report only gateway status.'
    }
} finally {
    $env:LOCALAPPDATA = $LocalAppDataBefore
    $ResolvedFixture = Resolve-Path -LiteralPath $FixtureAppData -ErrorAction SilentlyContinue
    if ($ResolvedFixture -and $ResolvedFixture.Path -ceq $FixtureAppData) {
        Remove-Item -LiteralPath $ResolvedFixture.Path -Recurse -Force
    }
}
Write-Output 'GATEWAY_RUNTIME_BUILD_FIXTURES_OK'
