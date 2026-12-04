$ErrorActionPreference = "Stop"

$RegistryKeys = @(
    "HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.fluxget.native",
    "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.fluxget.native"
)

foreach ($regPath in $RegistryKeys) {
    if (Test-Path $regPath) {
        Remove-Item -Path $regPath -Recurse -Force
        Write-Host "Removed Native Messaging host registry key: $regPath"
    } else {
        Write-Host "Registry key not present: $regPath"
    }
}
