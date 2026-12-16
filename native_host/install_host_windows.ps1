[CmdletBinding(SupportsShouldProcess=$true)]
param(
  [Parameter(Mandatory=$true)]
  [string[]]$ExtensionIds,
  [ValidateSet('Chrome','Edge','Both')][string]$Browser = 'Chrome',
  [ValidateSet('CurrentUser','LocalMachine')][string]$Scope = 'CurrentUser',
  [string]$PythonPath,
  [switch]$Force,
  [switch]$NoUnblock
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# セキュリティ強化関数
function Test-ExtensionId {
  param([string]$Id)
  if (-not $Id) { return $false }
  $trimmed = $Id.Trim()
  # 拡張機能IDの形式検証（32文字の小文字英数字）
  if ($trimmed -cnotmatch '^[a-z0-9]{32}$') {
    Write-Host "[ERROR] Invalid extension ID format: $trimmed" -ForegroundColor Red
    return $false
  }
  return $true
}

function Test-SafePath {
  param([string]$Path)
  if (-not $Path) { return $false }
  # パストラバーサル攻撃およびシェルメタ文字の検出
  if ($Path -match '\.\.|[|><&;`"!\r\n\0]') {
    Write-Host "[ERROR] Unsafe path detected: $Path" -ForegroundColor Red
    return $false
  }
  return $true
}

function Test-WritablePathHierarchy {
  param(
    [string]$Path,
    [switch]$IncludeLeaf
  )
  if (-not $Path) { return $true }
  $cur = if ($IncludeLeaf) { $Path } else { Split-Path -Parent $Path }
  while ($cur) {
    # Skip drive roots such as 'C:\' where default Windows ACLs may grant Users/Authenticated Users AppendData.
    if ($cur -match '^[A-Za-z]:\\?$') { break }
    if (Test-DirectoryUserWritable -Dir $cur) { return $true }
    $parent = Split-Path -Parent $cur
    if (-not $parent -or $parent -eq $cur) { break }
    $cur = $parent
  }
  return $false
}

function Test-Admin {
  $id=[Security.Principal.WindowsIdentity]::GetCurrent();
  $p=New-Object Security.Principal.WindowsPrincipal($id);
  return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Protect-FilePermissions {
  param([string]$Path)
  if (-not (Test-Path -LiteralPath $Path)) { return }
  try {
    $sidSystem = New-Object System.Security.Principal.SecurityIdentifier("S-1-5-18")
    $sidAdmins = New-Object System.Security.Principal.SecurityIdentifier("S-1-5-32-544")
    $sidUsers = New-Object System.Security.Principal.SecurityIdentifier("S-1-5-32-545")

    $identitySystem = $sidSystem.Translate([System.Security.Principal.NTAccount])
    $identityAdmins = $sidAdmins.Translate([System.Security.Principal.NTAccount])
    $identityUsers = $sidUsers.Translate([System.Security.Principal.NTAccount])

    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)

    $arSystem = New-Object System.Security.AccessControl.FileSystemAccessRule($identitySystem, "FullControl", "Allow")
    $acl.AddAccessRule($arSystem)

    $arAdmins = New-Object System.Security.AccessControl.FileSystemAccessRule($identityAdmins, "FullControl", "Allow")
    $acl.AddAccessRule($arAdmins)

    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $identityCurrentUser = $currentUser.Translate([System.Security.Principal.NTAccount])

    if ($Scope -eq 'CurrentUser') {
      $arUser = New-Object System.Security.AccessControl.FileSystemAccessRule($identityCurrentUser, "Modify", "Allow")
      $acl.AddAccessRule($arUser)
    } else {
      $arUser = New-Object System.Security.AccessControl.FileSystemAccessRule($identityCurrentUser, "ReadAndExecute", "Allow")
      $acl.AddAccessRule($arUser)
      $arUsersGroup = New-Object System.Security.AccessControl.FileSystemAccessRule($identityUsers, "ReadAndExecute", "Allow")
      $acl.AddAccessRule($arUsersGroup)
    }

    Set-Acl -LiteralPath $Path -AclObject $acl
    Write-Host "[ OK ] Hardened file permissions (NTFS ACL): $Path" -ForegroundColor Green
  } catch {
    if ($Scope -eq 'LocalMachine') {
      throw "Failed to harden file permissions for ${Path} under -Scope LocalMachine: $($_.Exception.Message)"
    }
    Write-Host "[WARN] Failed to harden permissions for ${Path}: $($_.Exception.Message)" -ForegroundColor Yellow
  }
}
function Test-DirectoryUserWritable {
  param([string]$Dir)
  # True when *any* user (Users / Everyone / Authenticated Users) has
  # write-data access to the directory (not just this account): a LocalMachine install whose generated
  # launcher/manifest live in such a directory is replaceable by any local user.
  try {
    $acl = Get-Acl -LiteralPath $Dir
    if ($null -eq $acl) { return $true }
    $sidUsers = New-Object System.Security.Principal.SecurityIdentifier("S-1-5-32-545")
    $sidEveryone = New-Object System.Security.Principal.SecurityIdentifier("S-1-1-0")
    $sidAuthenticatedUsers = New-Object System.Security.Principal.SecurityIdentifier("S-1-5-11")
    foreach ($rule in $acl.Access) {
      try {
        $ruleSid = $rule.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier])
        if (
          $ruleSid -eq $sidUsers -or
          $ruleSid -eq $sidEveryone -or
          $ruleSid -eq $sidAuthenticatedUsers
        ) {
          if ($rule.AccessControlType -eq 'Allow') {
            $mask = [int]$rule.FileSystemRights
            # WriteData(0x2), AppendData(0x4), DeleteSubdirectoriesAndFiles(0x40),
            # Delete(0x10000), ChangePermissions(0x40000), TakeOwnership(0x80000),
            # GenericAll(0x10000000), GenericWrite(0x40000000)
            if (($mask -band 0x500D0046) -ne 0) {
              return $true
            }
          }
        }
      } catch {
        continue
      }
    }
    return $false
  } catch {
    # Fail closed if the directory ACL itself cannot be inspected.
    return $true
  }
}
function Resolve-PythonPath {
  param([string]$Requested,[string]$RootDir)
  if ($Requested) {
    try {
      $resolvedRequested = (Resolve-Path -LiteralPath $Requested -ErrorAction Stop).Path
    } catch {
      throw "Specified PythonPath could not be resolved: $Requested"
    }
    if (-not (Test-Path -LiteralPath $resolvedRequested -PathType Leaf)) {
      throw "Specified PythonPath is not an existing file: $Requested"
    }
    return $resolvedRequested
  }
  $candidates = New-Object System.Collections.Generic.List[string]
  foreach ($p in @((Join-Path $RootDir '.venv\Scripts\python.exe'),(Join-Path $RootDir '.venv\Scripts\pythonw.exe'),(Join-Path $RootDir 'venv\Scripts\python.exe'),(Join-Path $RootDir 'venv\Scripts\pythonw.exe'),(Join-Path $RootDir 'Scripts\python.exe'),(Join-Path $RootDir 'Scripts\pythonw.exe'))) { if ($p) { [void]$candidates.Add($p) } }
  foreach ($cmd in @('python.exe','python3.exe','py.exe','pythonw.exe','pyw.exe')) { try { $g = Get-Command $cmd -ErrorAction Stop; if ($g.Source) { [void]$candidates.Add($g.Source) } } catch {} }

  $windowsAppsDir = if ($env:LOCALAPPDATA) { (Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps').ToLowerInvariant() } else { '' }
  foreach ($candidate in ($candidates | Select-Object -Unique)) {
    try {
      $resolved = (Resolve-Path -LiteralPath $candidate -ErrorAction Stop).Path
      if ($windowsAppsDir -and $resolved.ToLowerInvariant().StartsWith($windowsAppsDir)) { continue }
      if (Test-Path -LiteralPath $resolved -PathType Leaf) { return $resolved }
    } catch {}
  }
  throw 'Python executable not found. Use -PythonPath C:\Path\To\python.exe'
}

function Write-FileNoBom {
  param([string]$Path, [string]$Content)
  $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
  [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}
function Open-RegistryRoot { param([string]$InstallScope) if ($InstallScope -eq 'LocalMachine') { return [Microsoft.Win32.Registry]::LocalMachine } return [Microsoft.Win32.Registry]::CurrentUser }
function Get-SubKeys { param([string]$BrowserName) $keys=New-Object System.Collections.Generic.List[string]; if ($BrowserName -in @('Chrome','Both')) { [void]$keys.Add('SOFTWARE\Google\Chrome\NativeMessagingHosts\com.mistral_nex_stocks.host') }; if ($BrowserName -in @('Edge','Both')) { [void]$keys.Add('SOFTWARE\Microsoft\Edge\NativeMessagingHosts\com.mistral_nex_stocks.host') }; return $keys }
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$TemplateLauncher = Join-Path $ScriptDir 'host_launcher.cmd.template'
$LauncherCmd = Join-Path $ScriptDir 'native_host.cmd'
$ManifestJson = Join-Path $ScriptDir 'com.mistral_nex_stocks.host.json'
foreach ($required in @($TemplateLauncher,(Join-Path $ScriptDir 'native_host.py'),(Join-Path $ScriptDir 'start_backend.py'))) { if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Required file not found: $required" } }
if (($Scope -eq 'LocalMachine') -and (-not (Test-Admin))) { throw 'Run PowerShell as Administrator when using -Scope LocalMachine.' }
# R29: LocalMachine installs write the generated launcher/manifest into this
# script's directory and point HKLM registration at them. If that directory is
# writable by any user (project clone dirs usually are), any local user could
# replace native_host.cmd / the manifest and get their code launched by other
# users' browsers. Refuse instead of installing with a weak target.
if (($Scope -eq 'LocalMachine') -and ((Test-DirectoryUserWritable -Dir $ScriptDir) -or (Test-DirectoryUserWritable -Dir $RootDir) -or (Test-WritablePathHierarchy -Path $ScriptDir -IncludeLeaf) -or (Test-WritablePathHierarchy -Path $RootDir -IncludeLeaf))) {
  throw 'Cannot install with -Scope LocalMachine: the project directory or an ancestor directory is writable by Users, Everyone, or Authenticated Users, so the generated launcher/manifest would be replaceable by any local user. Re-run with -Scope CurrentUser, or move the project to a protected location (e.g. under "%ProgramFiles%") before using -Scope LocalMachine.'
}
$cleanIds = @()
foreach ($rawEntry in $ExtensionIds) {
  if (-not $rawEntry) { continue }
  foreach ($id in ($rawEntry -split ',')) {
    if (-not $id) { continue }
    $trim = $id.Trim()
    if (-not $trim) { continue }
    if (-not (Test-ExtensionId -Id $trim)) {
      Write-Host "[ERROR] Skipping invalid extension ID: $trim" -ForegroundColor Red
      continue
    }
    $cleanIds += $trim
  }
}
$cleanIds = @($cleanIds | Select-Object -Unique)
if ($cleanIds.Count -eq 0) { throw 'At least one valid extension id is required.' }
$pythonExe = Resolve-PythonPath -Requested $PythonPath -RootDir $RootDir
# R26: the resolved path is substituted into the .cmd template, so (a) run the
# previously-dead safe-path validation, (b) strip a trailing backslash that
# would escape the closing quote in `"__PYTHON_EXE__" -u ...`, and (c) escape
# '%' as '%%' because cmd expands % even inside quotes.
if (-not (Test-SafePath -Path $pythonExe)) { throw "Unsafe Python path: $pythonExe" }
if (($Scope -eq 'LocalMachine') -and (Test-WritablePathHierarchy -Path $pythonExe -IncludeLeaf)) {
  throw "Cannot install with -Scope LocalMachine: the Python executable or its parent directory hierarchy is writable by Users, Everyone, or Authenticated Users: $pythonExe"
}
if ($pythonExe -match '[\\/]$' -and -not $pythonExe.EndsWith(':\') -and -not $pythonExe.EndsWith(':/')) {
  $pythonExe = $pythonExe.TrimEnd('\','/')
}
# Replace '%' as '%%' because cmd expands % even inside quotes. Caret escaping
# is not applied because the Python path is enclosed in double quotes in the template.
$pythonExeEscaped = $pythonExe.Replace('%','%%')

# Every mutation below (unblocking files, generating launcher/manifest, ACL
# hardening, and registry registration) belongs to one installation operation.
# Gate it before the first write so -WhatIf is a true side-effect-free preview.
if (-not $PSCmdlet.ShouldProcess(
  $ScriptDir,
  "Generate native-host files and register the $Browser native messaging host"
)) {
  return
}

if (-not $NoUnblock) { Get-ChildItem -LiteralPath $ScriptDir -File | Unblock-File -ErrorAction SilentlyContinue }
Write-Host "[INFO] Python: $pythonExe" -ForegroundColor Cyan
$launcher = Get-Content -LiteralPath $TemplateLauncher -Raw -Encoding UTF8
$launcher = $launcher.Replace('__PYTHON_EXE__', $pythonExeEscaped)
Write-FileNoBom -Path $LauncherCmd -Content $launcher
Protect-FilePermissions -Path $LauncherCmd
Write-Host "[ OK ] Launcher: $LauncherCmd" -ForegroundColor Green
$launcherAbsPath = (Resolve-Path -LiteralPath $LauncherCmd).Path
$allowedOrigins = @(); foreach ($id in $cleanIds) { $allowedOrigins += "chrome-extension://$id/" }
$manifestTemplate = Get-Content -LiteralPath (Join-Path $ScriptDir 'com.mistral_nex_stocks.host.json.template') -Raw -Encoding UTF8
$manifestContent = $manifestTemplate.Replace('__LAUNCHER_PATH__', $launcherAbsPath.Replace('\', '\\'))
$manifestObject = $manifestContent | ConvertFrom-Json
$manifestObject.allowed_origins = $allowedOrigins
$manifestContent = $manifestObject | ConvertTo-Json -Depth 4
Write-FileNoBom -Path $ManifestJson -Content $manifestContent
Protect-FilePermissions -Path $ManifestJson
# Manifest integrity checks (encoding/path/required keys)
try {
  $manifestCheck = Get-Content -LiteralPath $ManifestJson -Raw -Encoding UTF8 | ConvertFrom-Json
  if (-not $manifestCheck.name -or -not $manifestCheck.path -or -not $manifestCheck.allowed_origins) {
    throw "Manifest validation failed: required fields are missing"
  }
  if (-not (Test-Path -LiteralPath $manifestCheck.path -PathType Leaf)) {
    throw "Manifest validation failed: launcher path does not exist -> $($manifestCheck.path)"
  }
} catch {
  throw "Failed to validate generated manifest: $($_.Exception.Message)"
}
Write-Host "[ OK ] Manifest: $ManifestJson" -ForegroundColor Green
$rootKey = Open-RegistryRoot -InstallScope $Scope
foreach ($subKey in (Get-SubKeys -BrowserName $Browser)) {
  if ($PSCmdlet.ShouldProcess($subKey, 'Register native messaging host')) {
    $key = $rootKey.CreateSubKey($subKey)
    if (-not $key) { throw "Failed to create registry key: $subKey" }
    $manifestAbsPath = (Resolve-Path -LiteralPath $ManifestJson).Path
    try { $key.SetValue('', $manifestAbsPath, [Microsoft.Win32.RegistryValueKind]::String); $actual = $key.GetValue('', $null); if (($actual -ne $manifestAbsPath) -and (-not $Force)) { throw "Registry verification failed: $subKey" } }
    finally { $key.Close() }
    Write-Host "[ OK ] Registry: $Scope\\$subKey" -ForegroundColor Green
  }
}
# Keep the checked-in uninstaller parameterized instead of rewriting it with
# this invocation's browser/scope values. This prevents normal installs and
# -WhatIf previews from dirtying the source checkout.
Write-Host "[INFO] Uninstall script: $ScriptDir\uninstall_host_windows.ps1 -Browser $Browser -Scope $Scope" -ForegroundColor Cyan
Write-Host ''
Write-Host '==== DONE ====' -ForegroundColor Green
Write-Host "Extension IDs : $($cleanIds -join ', ')"
Write-Host "Browser       : $Browser"
Write-Host "Scope         : $Scope"
Write-Host "Manifest      : $ManifestJson"
Write-Host "Launcher      : $LauncherCmd"
Write-Host ''
Write-Host 'Reload the browser extension, then click Start Backend in the popup.' -ForegroundColor Cyan
