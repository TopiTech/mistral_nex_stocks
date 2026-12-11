param([ValidateSet('Chrome','Edge','Both')][string]$Browser = 'Both',[ValidateSet('CurrentUser','LocalMachine')][string]$Scope = 'CurrentUser',[string]$HostName = 'com.mistral_nex_stocks.host')
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Open-RegistryRoot { param([string]$InstallScope) if ($InstallScope -eq 'LocalMachine') { return [Microsoft.Win32.Registry]::LocalMachine } return [Microsoft.Win32.Registry]::CurrentUser }
function Get-SubKeys { param([string]$BrowserName,[string]$Name) $keys=@(); if ($BrowserName -in @('Chrome','Both')) { $keys += 'SOFTWARE\Google\Chrome\NativeMessagingHosts\' + $Name }; if ($BrowserName -in @('Edge','Both')) { $keys += 'SOFTWARE\Microsoft\Edge\NativeMessagingHosts\' + $Name }; return $keys }
$root = Open-RegistryRoot -InstallScope $Scope
foreach ($subKey in (Get-SubKeys -BrowserName $Browser -Name $HostName)) {
  Write-Host "===== $Scope\$subKey =====" -ForegroundColor Cyan
  $key = $null
  try {
    $key = $root.OpenSubKey($subKey)
    if (-not $key) { Write-Host 'Registry key: MISSING' -ForegroundColor Yellow; continue }
    $manifestPath = $key.GetValue('', $null)
    Write-Host "Manifest path : $manifestPath"
    if (-not $manifestPath -or -not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { Write-Host 'Manifest file : MISSING' -ForegroundColor Yellow; continue }
    $raw = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8
  } finally {
    if ($null -ne $key) { $key.Close() }
  }
  try {
    $manifest = $raw | ConvertFrom-Json
    $getManifestProp = {
      param($Obj, [string]$PropName)
      if ($null -eq $Obj) { return $null }
      $prop = $Obj.PSObject.Properties[$PropName]
      if ($null -ne $prop) { return $prop.Value }
      return $null
    }
    $manifestName = & $getManifestProp $manifest 'name'
    $manifestType = & $getManifestProp $manifest 'type'
    $manifestExecPath = & $getManifestProp $manifest 'path'
    $manifestOrigins = & $getManifestProp $manifest 'allowed_origins'
    Write-Host "Name          : $manifestName"
    Write-Host "Type          : $manifestType"
    Write-Host "Path          : $manifestExecPath"
    Write-Host "Origins       : $(@($manifestOrigins) -join ', ')"
    if ($manifestExecPath) {
      $resolvedPath = if ([System.IO.Path]::IsPathRooted([string]$manifestExecPath)) { [string]$manifestExecPath } else { Join-Path (Split-Path $manifestPath -Parent) ([string]$manifestExecPath) }
      Write-Host "Resolved path : $resolvedPath"
      Write-Host "Path exists   : $(Test-Path -LiteralPath $resolvedPath -PathType Leaf)"
    } else {
      Write-Host "Resolved path : (missing 'path' field)" -ForegroundColor Yellow
      Write-Host "Path exists   : False"
    }
  } catch {
    Write-Host "JSON parse    : FAILED ($($_.Exception.Message))" -ForegroundColor Red
  }
  Write-Host ''
}
