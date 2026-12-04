$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    Write-Host "==> Stopping any running FluxGet processes..."
    Get-Process -Name "FluxGet", "FluxGetNativeHost" -ErrorAction SilentlyContinue | Stop-Process -Force

    if (-not (Test-Path "assets\fluxget.ico")) {
        Write-Host "==> Generating application icons..."
        python scripts\generate_icons.py
        if ($LASTEXITCODE -ne 0) {
            throw "Icon generation failed with exit code $LASTEXITCODE"
        }
    }

    Write-Host "==> Cleaning previous dist artifacts..."
    $targetsToClean = @(
        "dist\FluxGet",
        "dist\FluxGetNativeHost.exe",
        "dist\FluxGet-Portable-win64.zip",
        "dist\FluxGet-Chrome-Extension.zip"
    )
    foreach ($t in $targetsToClean) {
        if (Test-Path $t) {
            Remove-Item -Path $t -Recurse -Force
        }
    }
    Get-ChildItem -Path "dist" -Filter "FluxGet-Setup-*.exe" -ErrorAction SilentlyContinue | Remove-Item -Force
    New-Item -ItemType Directory -Path "dist" -Force | Out-Null

    Write-Host "==> Building FluxGetNativeHost.exe..."
    python -m PyInstaller --noconfirm --clean --onefile --console `
        --name FluxGetNativeHost `
        --icon assets/fluxget.ico `
        native_host/fluxget_native_host.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed for FluxGetNativeHost with exit code $LASTEXITCODE"
    }

    Write-Host "==> Building FluxGet.exe..."
    python -m PyInstaller --noconfirm --clean --onedir --windowed `
        --name FluxGet `
        --icon assets/fluxget.ico `
        --add-data "ui;ui" `
        --add-data "assets;assets" `
        --hidden-import uvicorn.logging `
        --hidden-import uvicorn.loops.auto `
        --hidden-import uvicorn.protocols.http.auto `
        --hidden-import uvicorn.protocols.websockets.auto `
        --hidden-import uvicorn.lifespan.on `
        --hidden-import pystray._win32 `
        --hidden-import webview.platforms.edgechromium `
        --hidden-import tkinter `
        --hidden-import tkinter.filedialog `
        run_fluxget.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed for FluxGet with exit code $LASTEXITCODE"
    }

    Write-Host "==> Bundling runtime companion files into dist\FluxGet..."
    Copy-Item -Path "dist\FluxGetNativeHost.exe" -Destination "dist\FluxGet\FluxGetNativeHost.exe" -Force
    Copy-Item -Path "extension" -Destination "dist\FluxGet\extension" -Recurse -Force
    Copy-Item -Path "LICENSE" -Destination "dist\FluxGet\LICENSE.txt" -Force
    Copy-Item -Path "native_host\com.fluxget.native.json" -Destination "dist\FluxGet\com.fluxget.native.json" -Force

    Write-Host "==> Packaging portable & Chrome extension archives..."
    Compress-Archive -Path "dist\FluxGet\*" -DestinationPath "dist\FluxGet-Portable-win64.zip" -Force
    Compress-Archive -Path "extension\*" -DestinationPath "dist\FluxGet-Chrome-Extension.zip" -Force

    Write-Host "==> Locating Inno Setup Compiler (ISCC.exe)..."
    $isccCandidates = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    )
    $iscc = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $iscc) {
        $cmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
        if ($cmd) {
            $iscc = $cmd.Source
        }
    }
    if (-not $iscc) {
        throw "Inno Setup 6 (ISCC.exe) not found. Install Inno Setup 6 and retry."
    }

    Write-Host "==> Building Windows installer via $iscc..."
    & $iscc "installer\FluxGet.iss"
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC.exe failed with exit code $LASTEXITCODE"
    }

    Write-Host "==> Build complete:"
    Get-ChildItem -Path "dist" | Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize
}
finally {
    Pop-Location
}
