# Tests use the actual runner functions, not a duplicate implementation.
$ErrorActionPreference = 'Stop'
$Root = Split-Path $PSScriptRoot -Parent
$Ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'maintenance-runner.ps1'), [ref]$null, [ref]$null)
foreach ($Name in @('Get-ReviewedStageReceipt','ConvertFrom-ScoutGitLabReport','Get-ReviewedRuntimeScan','Assert-ReviewedRuntimeSecurity','Invoke-ReviewedRuntimeRefresh')) {
    $Definition = $Ast.Find({param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq $Name},$true)
    if ($null -eq $Definition) { throw 'Expected runtime gate function missing.' }
    . ([scriptblock]::Create($Definition.Extent.Text))
}
$Old = 'sha256:' + ('a' * 64)
$New = 'sha256:' + ('b' * 64)
$Revision = 'c' * 40
$script:OldHigh = @('CVE-2026-10001','CVE-2026-10002')
$script:NewHigh = @('CVE-2026-10001')
$script:NewCritical = @()
$script:Incomplete = $false
$script:WrongId = $false
$script:StageFail = $false
$script:ApplyCount = 0
$script:ScanCount = 0
$script:SameImage = $false
$script:ApplyExit = 0
function Invoke-ScriptHandler {
    param($JobId,$Project,$Script,$WorkingDirectory,$Arguments)
    if ($Arguments[0] -cne '-Target' -or $Arguments[1] -cne 'Backend') { throw 'Unexpected target.' }
    if ($Arguments[2] -cne '-Mode') { throw 'Unexpected maintenance argument.' }
    if ($Arguments[3] -ceq 'Stage') {
        if ($Arguments.Count -ne 4) { throw 'Unexpected stage arguments.' }
        if ($script:StageFail) { return @{exit_code=1;output='failed'} }
        $Staged = if ($script:SameImage) { $Old } else { $New }
        $Receipt = "REVIEWED_RUNTIME_STAGE baseline=$Old candidate=$Staged revision=$Revision"
        return @{exit_code=0;output=('x' * 16000);stage_receipt=(Get-ReviewedStageReceipt -StdOut $Receipt)}
    }
    if ($Arguments[3] -cne 'Apply' -or ($Arguments[4..9] -join '|') -cne "-ReviewedDigest|$New|-BaselineDigest|$Old|-Revision|$Revision") {
        throw 'Apply did not receive independently staged identities.'
    }
    $script:ApplyCount++
    return @{exit_code=$script:ApplyExit;output='REVIEWED_RUNTIME_APPLY_OK'}
}
function Invoke-ScoutFullScan {
    param($JobId,$Job)
    $script:ScanCount++
    if ($Job.action -cne 'scout_full_scan' -or -not $Job.only_fixed -or $Job.cisa_kev -or ($Job.severity -join '|') -cne 'critical|high') { throw 'Unexpected scan scope.' }
    $High = @(if ($Job.image -ceq $Old) { $script:OldHigh } elseif ($Job.image -ceq $New) { $script:NewHigh } else { throw 'Unexpected image.' })
    $Critical = @(if ($Job.image -ceq $New) { $script:NewCritical })
    $Identity = if ($script:WrongId) { $Old } else { $Job.image }
    return @{
        status='succeeded'; scan_complete=(-not $script:Incomplete); cleanup_complete=$true
        image_id=$Identity; only_fixed=$true; cisa_kev=$false; severity=@('critical','high')
        vulnerability_counts=@{critical=@($Critical).Count; high=@($High).Count; medium=0; low=0; unspecified=0}
        cve_ids=@{critical=@($Critical);high=@($High);medium=@();low=@();unspecified=@()}
    }
}
function Invoke-Fixture {
    Invoke-ReviewedRuntimeRefresh -JobId ('f' * 32) -Project 'dockerlocal-backend-refresh' -Script 'fixture.ps1' -WorkingDirectory 'fixture' -Target Backend
}
function Expect-Blocked([string]$Expected) {
    $Before=$script:ApplyCount
    $Blocked=Invoke-Fixture
    if ($Blocked.exit_code -ne 1 -or $Blocked.output -notlike 'REVIEWED_RUNTIME_BLOCKED*' -or
        $Blocked.output -notlike $Expected -or $script:ApplyCount -ne $Before) {
        throw 'Security gate did not fail closed with a sanitized receipt.'
    }
}
$Receipt = "REVIEWED_RUNTIME_STAGE baseline=$Old candidate=$New revision=$Revision"
if ((Get-ReviewedStageReceipt -StdOut ("build output" + [Environment]::NewLine + $Receipt + [Environment]::NewLine)) -cne $Receipt) { throw 'Valid stage receipt rejected.' }
if ($null -ne (Get-ReviewedStageReceipt -StdOut ($Receipt + [Environment]::NewLine + $Receipt))) { throw 'Duplicate stage receipt accepted.' }
if ($null -ne (Get-ReviewedStageReceipt -StdOut 'build output only')) { throw 'Missing stage receipt accepted.' }
$script:ScoutSeverities = @('critical','high','medium','low','unspecified')
$Rejected = $false
try { $null=ConvertFrom-ScoutGitLabReport '{}' } catch { $Rejected=$true }
if (-not $Rejected) { throw 'Empty report treated as clean.' }
if ((ConvertFrom-ScoutGitLabReport '{"vulnerabilities":[]}').vulnerability_counts.high -ne 0) { throw 'Valid empty report rejected.' }
$Result = Invoke-Fixture
if ($Result.exit_code -ne 0 -or $script:ApplyCount -ne 1 -or $script:ScanCount -ne 2 -or $Result.output -notlike '*remaining=CVE-2026-10001*') { throw 'Non-regression fixture failed.' }
$script:NewHigh = @('CVE-2026-10003')
Expect-Blocked '*introduces or increases*'
$script:NewHigh = @('CVE-2026-10001','CVE-2026-10002','CVE-2026-10003')
Expect-Blocked '*introduces or increases*'
$script:NewHigh = @()
$script:NewCritical = @('CVE-2026-10004')
Expect-Blocked '*Critical findings*'
$script:NewCritical = @()
$script:Incomplete = $true
Expect-Blocked '*scan incomplete*'
$script:Incomplete = $false
$script:WrongId = $true
Expect-Blocked '*scan incomplete*'
$script:WrongId = $false
$Before = $script:ScanCount
$Result = Invoke-Fixture
if ($Result.exit_code -ne 0 -or $script:ScanCount -ne ($Before+1)) { throw 'Clean candidate should require only one scan.' }
$script:StageFail = $true
$Before=$script:ApplyCount
if ((Invoke-Fixture).exit_code -eq 0 -or $script:ApplyCount -ne $Before) { throw 'Failed stage reached apply.' }
$script:StageFail = $false
$script:SameImage = $true
if ((Invoke-Fixture).output -cne 'REVIEWED_RUNTIME_ALREADY_CURRENT' -or $script:ApplyCount -ne $Before) { throw 'Already current target was recreated.' }
$script:SameImage = $false
$script:ApplyExit = 124
if ((Invoke-Fixture).exit_code -ne 124) { throw 'Apply timeout was not preserved.' }
# In-container checks: both images, and never "absent" without an explicit answer.
$Ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'maintain-reviewed-runtime.ps1'), [ref]$null, [ref]$null)
foreach ($Name in @('Assert-ShelllessScripts','Test-RustBackend','Test-RuntimeSecret','Test-BackendProxy','Release-CompletedDockerLocalImage','Release-PromotedDockerLocalAlias')) {
    $Definition = $Ast.Find({param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq $Name},$true)
    if ($null -eq $Definition) { throw 'Expected in-container check missing.' }
    . ([scriptblock]::Create($Definition.Extent.Text))
}
# The switch is refused while an installed host script predates the shell-less image.
$Fixture = Join-Path ([IO.Path]::GetTempPath()) ('shellless-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $Fixture
try {
    Assert-ShelllessScripts $Fixture
    foreach ($Name in @('dockerlocal-scout-runtime.ps1','runtime-supervisor.ps1')) {
        Copy-Item -LiteralPath (Join-Path $Root $Name) -Destination (Join-Path $Fixture $Name)
    }
    Assert-ShelllessScripts $Fixture
    foreach ($Name in @('dockerlocal-scout-runtime.ps1','runtime-supervisor.ps1')) {
        Set-Content -LiteralPath (Join-Path $Fixture $Name) -Value '# old copy'
        $Refused = $false
        try { Assert-ShelllessScripts $Fixture } catch { $Refused = $_.Exception.Message -like "*$Name*" }
        if (-not $Refused) { throw 'Outdated installed script accepted.' }
        Copy-Item -LiteralPath (Join-Path $Root $Name) -Destination (Join-Path $Fixture $Name) -Force
    }
} finally { Remove-Item -LiteralPath $Fixture -Recurse -Force }
$script:Entrypoint = ''; $script:ExecExit = 0; $script:ExecArgs = ''
function docker {
    if ($args[0] -ceq 'inspect') { $global:LASTEXITCODE = 0; return $script:Entrypoint }
    if ($args[0] -cne 'exec') { throw 'Unexpected docker call.' }
    $script:ExecArgs = $args -join ' '
    $global:LASTEXITCODE = $script:ExecExit
}
foreach ($Case in @(
    @{Entry='["python","/app/server.py"]'; Secret='exec c sh -c *test -s*exit 10*sh /p'; Proxy='exec dockerlocal-mcp-http python -c *'},
    @{Entry='["/dockerlocal-rs"]'; Secret='exec c /dockerlocal-rs --secret-present /p'; Proxy='exec dockerlocal-mcp-http /dockerlocal-rs --check-proxy'})) {
    $script:Entrypoint = $Case.Entry
    $script:ExecExit = 0
    if ((Test-RuntimeSecret 'c' '/p') -ne $true -or $script:ExecArgs -cnotlike $Case.Secret) { throw 'Present secret not detected.' }
    if ((Test-BackendProxy) -ne $true -or $script:ExecArgs -cnotlike $Case.Proxy) { throw 'Proxy check used the wrong command.' }
    $script:ExecExit = 10
    if ((Test-RuntimeSecret 'c' '/p') -ne $false) { throw 'Absent secret not detected.' }
    $script:ExecExit = 1
    if ((Test-BackendProxy) -ne $false) { throw 'Failed proxy check accepted.' }
    foreach ($Code in @(1,2,4,11,125,126,127)) {
        $script:ExecExit = $Code; $Refused = $false
        try { $null = Test-RuntimeSecret 'c' '/p' } catch { $Refused = $true }
        if (-not $Refused) { throw "Unknown secret state (exit $Code) was read as an answer." }
    }
}
Remove-Item Function:\docker
# Completed promotion cleanup must be exact and refuse used/unknown/changed images.
$script:OldImage = 'sha256:' + ('a' * 64)
$script:RollbackTag = 'dockerlocal-mcp:rollback-' + ('a' * 12)
$script:OldReviewTag = 'dockerlocal-mcp:reviewed-' + ('b' * 12)
$script:Refs = @($script:RollbackTag,$script:OldReviewTag,'unrelated:keep')
$script:Removed = @()
$script:InUse = $false
$script:InventoryFails = $false
$script:Changed = $false
function docker {
    $global:LASTEXITCODE = 0
    if ($args[0] -ceq 'image' -and $args[1] -ceq 'inspect') {
        if ($args -contains '{{json .RepoTags}}') { return (ConvertTo-Json -InputObject $script:Refs -Compress) }
        if ($script:Changed) { return ('sha256:' + ('c' * 64)) }
        return $script:OldImage
    }
    if ($args[0] -ceq 'ps') {
        if ($script:InventoryFails) { $global:LASTEXITCODE=1; return }
        if ($script:InUse) { return 'fixture-container' }
        return
    }
    if ($args[0] -ceq 'image' -and $args[1] -ceq 'rm') {
        if ($args.Count -ne 4 -or $args[2] -cne '--no-prune' -or $args[-1] -cnotin @($script:RollbackTag,$script:OldReviewTag)) { throw 'Unexpected cleanup target or flags.' }
        $script:Removed += $args[-1]
        return
    }
    throw 'Unexpected cleanup command.'
}
$script:InUse=$true
Release-CompletedDockerLocalImage -Image dockerlocal-mcp -Baseline $script:OldImage -Rollback $script:RollbackTag
$script:InUse=$false
$script:InventoryFails=$true
Release-CompletedDockerLocalImage -Image dockerlocal-mcp -Baseline $script:OldImage -Rollback $script:RollbackTag
$script:InventoryFails=$false
$script:Changed=$true
Release-CompletedDockerLocalImage -Image dockerlocal-mcp -Baseline $script:OldImage -Rollback $script:RollbackTag
$script:Changed=$false
$script:Refs += 'dockerlocal-mcp:local'
Release-CompletedDockerLocalImage -Image dockerlocal-mcp -Baseline $script:OldImage -Rollback $script:RollbackTag
$script:Refs = @($script:RollbackTag,$script:OldReviewTag,'unrelated:keep')
if ($script:Removed.Count -ne 0) { throw 'Protected or unverified image was deleted.' }
Release-CompletedDockerLocalImage -Image dockerlocal-mcp -Baseline $script:OldImage -Rollback $script:RollbackTag
if ($script:Removed.Count -ne 2 -or $script:RollbackTag -cnotin $script:Removed -or $script:OldReviewTag -cnotin $script:Removed) { throw 'Completed rollback and retired review aliases were not released.' }
Remove-Item Function:\docker
$script:Promoted='sha256:'+('c'*64)
$script:Review='dockerlocal-mcp:reviewed-'+('d'*12)
$script:ReviewId=$script:Promoted
$script:Users=@()
$script:Released=0
function Get-LocalImageId([string]$Ref) {
    if ($Ref -ceq 'dockerlocal-mcp:local') { return $script:Promoted }
    if ($Ref -ceq $script:Review) { return $script:ReviewId }
    throw 'Unexpected image ref.'
}
function docker {
    $global:LASTEXITCODE=0
    if ($args[0] -ceq 'ps') { return $script:Users }
    if (($args -join ' ') -cne "image rm --no-prune $script:Review") { throw 'Unexpected alias removal.' }
    $script:Released++
}
$script:ReviewId='sha256:'+('e'*64)
Release-PromotedDockerLocalAlias dockerlocal-mcp $script:Review $script:Promoted
$script:ReviewId=$script:Promoted
$script:Users=@($script:Review)
Release-PromotedDockerLocalAlias dockerlocal-mcp $script:Review $script:Promoted
if ($script:Released -ne 0) { throw 'Changed or referenced alias removed.' }
$script:Users=@('dockerlocal-mcp:local')
Release-PromotedDockerLocalAlias dockerlocal-mcp $script:Review $script:Promoted
if ($script:Released -ne 1) { throw 'Promoted alias not released.' }
Remove-Item Function:\docker
# The mock's last exit code would otherwise become this script's own.
$global:LASTEXITCODE = 0
Write-Output 'REVIEWED_RUNTIME_GATE_FIXTURES_OK'

# Retired queue policy: test the actual helper without a Docker installation.
& {
    $PromotionAst = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'promote-mcp-runtime.ps1'), [ref]$null, [ref]$null)
    $Definition = $PromotionAst.Find({param($Node) $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq 'Remove-RetiredFirecrawlQueueAliases'},$true)
    if ($null -eq $Definition) { throw 'Retired queue policy helper missing.' }
    . ([scriptblock]::Create($Definition.Extent.Text))
    $FixtureRoot = Join-Path ([IO.Path]::GetTempPath()) 'example-firecrawl'
    $script:LegacyPresent = $false
    $script:BadMarker = $false
    function Test-Path { return $true }
    function Get-Content { if ($script:BadMarker) { return 'legacy' }; return 'rust-active-v1' }
    function docker {
        $global:LASTEXITCODE = 0
        if ($args[0] -eq 'inspect') { return 'firecrawl-rust-api:local|firecrawl|api|true|firecrawl_rust-jobs:true' }
        if ($args[0] -eq 'ps') {
            if ($script:LegacyPresent) { return @('api','rabbitmq') }
            return @('api','mcp')
        }
        throw 'Unexpected Docker command in retired queue policy test.'
    }
    function New-QueuePolicyFixture {
        $Cfg = [pscustomobject]@{ unrelated = [pscustomobject]@{ keep=$true } }
        foreach ($Service in @('redis','rabbitmq')) {
            $Cfg | Add-Member -NotePropertyName "firecrawl-$Service-refresh" -NotePropertyValue ([pscustomobject]@{
                working_dir=$FixtureRoot; files=@(); services=@($Service)
                handler=[pscustomobject]@{script=(Join-Path $FixtureRoot 'fc.ps1');operations=[pscustomobject]@{redeploy_current=@('-Action',"refresh-$Service")}}
            })
        }
        return $Cfg
    }
    $Cfg = New-QueuePolicyFixture
    $script:LegacyPresent = $true
    $Blocked = $false
    try { [void](Remove-RetiredFirecrawlQueueAliases -Config $Cfg -Root $FixtureRoot) } catch { $Blocked = $true }
    if (-not $Blocked -or @($Cfg.PSObject.Properties.Name).Count -ne 3) { throw 'Legacy queue presence must prevent removal.' }
    $script:LegacyPresent = $false
    $script:BadMarker = $true
    $Blocked = $false
    try { [void](Remove-RetiredFirecrawlQueueAliases -Config $Cfg -Root $FixtureRoot) } catch { $Blocked = $true }
    if (-not $Blocked -or $null -eq $Cfg.PSObject.Properties['firecrawl-redis-refresh']) { throw 'Unverified Rust marker must prevent removal.' }
    $script:BadMarker = $false
    $Cfg.'firecrawl-rabbitmq-refresh'.handler.operations.redeploy_current = @('-Action','unexpected')
    $Blocked = $false
    try { [void](Remove-RetiredFirecrawlQueueAliases -Config $Cfg -Root $FixtureRoot) } catch { $Blocked = $true }
    if (-not $Blocked -or $null -eq $Cfg.PSObject.Properties['firecrawl-redis-refresh']) { throw 'Unexpected binding must prevent all removal.' }
    $Cfg = New-QueuePolicyFixture
    if (-not (Remove-RetiredFirecrawlQueueAliases -Config $Cfg -Root $FixtureRoot) -or
        @($Cfg.PSObject.Properties.Name).Count -ne 1 -or -not $Cfg.unrelated.keep) {
        throw 'Exact retired queue cleanup did not preserve unrelated policy.'
    }
    if (Remove-RetiredFirecrawlQueueAliases -Config $Cfg -Root $FixtureRoot) { throw 'Retired queue cleanup was not idempotent.' }
}
