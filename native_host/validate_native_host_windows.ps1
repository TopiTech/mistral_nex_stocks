[CmdletBinding()]
param(
  [string]$ManifestPath = '',
  [switch]$RequireLauncher
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$explicitManifestPath = $PSBoundParameters.ContainsKey('ManifestPath')
if (-not $ManifestPath) {
  $baseDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
  $ManifestPath = Join-Path $baseDir 'com.mistral_nex_stocks.host.json'
}

# Read-only validation. This intentionally does not access or modify the registry.
$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$templatePath = Join-Path $scriptDir 'com.mistral_nex_stocks.host.json.template'
if (-not (Test-Path -LiteralPath $templatePath -PathType Leaf)) {
  throw "Manifest template not found: $templatePath"
}
$templatePath = (Resolve-Path -LiteralPath $templatePath).Path
if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
  if ($explicitManifestPath) {
    throw "Manifest file not found: $ManifestPath"
  }
  $ManifestPath = $templatePath
  Write-Host "[INFO] Generated manifest not found; validating template." -ForegroundColor Yellow
}

$resolvedManifestPath = (Resolve-Path -LiteralPath $ManifestPath).Path
$isTemplate = [string]::Equals(
  $resolvedManifestPath,
  $templatePath,
  [System.StringComparison]::OrdinalIgnoreCase
)
function Get-OptionalProp {
  param($Obj, [string]$PropName)
  if ($null -eq $Obj) { return $null }
  $prop = $Obj.PSObject.Properties[$PropName]
  if ($null -eq $prop) { return $null }
  if ($prop.Value -is [System.Array] -or $prop.Value -is [System.Collections.IList]) {
    return ,$prop.Value
  }
  return $prop.Value
}

$manifest = Get-Content -LiteralPath $resolvedManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($null -eq $manifest) { throw 'Native host manifest JSON parsed to null.' }
$manifestName = Get-OptionalProp $manifest 'name'
$manifestType = Get-OptionalProp $manifest 'type'
$manifestExecPath = Get-OptionalProp $manifest 'path'
$manifestOrigins = Get-OptionalProp $manifest 'allowed_origins'

if (-not ($manifestName -is [string]) -or $manifestName -ne 'com.mistral_nex_stocks.host') { throw 'Invalid native host name.' }
if (-not ($manifestType -is [string]) -or $manifestType -ne 'stdio') { throw 'Native host type must be stdio.' }
if (-not ($manifestExecPath -is [string]) -or [string]::IsNullOrWhiteSpace($manifestExecPath)) { throw 'Native host launcher path is missing.' }
if ($null -ne $manifestOrigins -and -not ($manifestOrigins -is [System.Array])) {
  throw 'Manifest allowed_origins must be a JSON array.'
}
$origins = if ($null -ne $manifestOrigins) { @($manifestOrigins) } else { @() }
$originCount = ($origins | Measure-Object).Count
if (-not $isTemplate -and $originCount -eq 0) {
  throw 'Manifest must contain at least one allowed origin.'
}
foreach ($origin in $origins) {
  if ($null -eq $origin -or -not ($origin -is [string]) -or [string]::IsNullOrWhiteSpace($origin)) {
    throw 'Invalid allowed origin: empty or non-string value.'
  }
  if ($origin -cnotmatch '^chrome-extension://[a-z0-9]{32}/$') {
    throw "Invalid allowed origin: $origin"
  }
}

$resolvedLauncher = if ([IO.Path]::IsPathRooted($manifestExecPath)) { $manifestExecPath } else { Join-Path (Split-Path -Parent $resolvedManifestPath) $manifestExecPath }
if (Test-Path -LiteralPath $resolvedLauncher -PathType Leaf) {
  Write-Host "[ OK ] Launcher exists: $resolvedLauncher" -ForegroundColor Green
} elseif ($RequireLauncher) {
  throw "Launcher does not exist: $resolvedLauncher"
} else {
  Write-Host "[WARN] Machine-specific launcher is missing: $resolvedLauncher" -ForegroundColor Yellow
}
foreach ($required in @('native_host.py', 'start_backend.py')) {
  if (-not (Test-Path -LiteralPath (Join-Path $scriptDir $required) -PathType Leaf)) { throw "Required source file missing: $required" }
}
Write-Host "[ OK ] Native host manifest is structurally valid (read-only check)." -ForegroundColor Green
