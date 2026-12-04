param(
    [Parameter(Mandatory = $false)]
    [string]$ExtensionId = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$NativeDir = Join-Path $RootDir "native_host"
$BatPath = Join-Path $NativeDir "fluxget_native_host.bat"
$ManifestPath = Join-Path $NativeDir "com.fluxget.native.json"

if (-not (Test-Path $BatPath)) {
    throw "Native host launcher not found: $BatPath"
}

if (Test-Path $ManifestPath) {
    $manifest = Get-Content -Path $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
} else {
    $manifest = [pscustomobject]@{
        name = "com.fluxget.native"
        description = "FluxGet Download Accelerator Native Messaging Host"
        path = $BatPath
        type = "stdio"
        allowed_origins = @("chrome-extension://EXTENSION_ID_PLACEHOLDER/")
    }
}

$manifest.path = $BatPath

if (-not [string]::IsNullOrWhiteSpace($ExtensionId)) {
    $cleanId = $ExtensionId.Trim()
    $cleanId = $cleanId -replace '^chrome-extension://', ''
    $cleanId = $cleanId.TrimEnd('/')
    $origin = "chrome-extension://$cleanId/"

    $existing = @()
    if ($manifest.allowed_origins) {
        $existing = @($manifest.allowed_origins | Where-Object { $_ -and $_ -notmatch 'EXTENSION_ID_PLACEHOLDER' })
    }
    if ($existing -notcontains $origin) {
        $existing += $origin
    }
    $manifest.allowed_origins = $existing
}

$jsonText = $manifest | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText($ManifestPath, $jsonText + "`n", [System.Text.UTF8Encoding]::new($false))

$RegistryKeys = @(
    "HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.fluxget.native",
    "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.fluxget.native"
)

foreach ($regPath in $RegistryKeys) {
    if (-not (Test-Path $regPath)) {
        New-Item -Path $regPath -Force | Out-Null
    }
    Set-ItemProperty -Path $regPath -Name "(Default)" -Value $ManifestPath
    Write-Host "Registered Native Messaging host at $regPath -> $ManifestPath"
}

if ([string]::IsNullOrWhiteSpace($ExtensionId)) {
    Write-Warning "No -ExtensionId was provided. Update allowed_origins in $ManifestPath or re-run with -ExtensionId <your-extension-id>."
}
