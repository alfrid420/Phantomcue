# PhantomCue Build Script
# Prerequisites (run once):
#   npm install --save-dev electron-builder
#   pip install pyinstaller

$ErrorActionPreference = "Continue"

Write-Host "=== PhantomCue Packaging Build ===" -ForegroundColor Cyan
Write-Host ""

# Step 1: Bundle Python Backend with PyInstaller
Write-Host "[1/3] Bundling Python backend with PyInstaller..." -ForegroundColor Cyan
Set-Location backend
if (-not (Test-Path "dist")) {
    pyinstaller --noconfirm pyinstaller.spec
} else {
    Write-Host "  dist/ already exists, skipping PyInstaller (delete dist/ to rebuild)" -ForegroundColor Yellow
}
Set-Location ..

# Verify backend exe exists
$backendExe = Join-Path -Path "backend" -ChildPath "dist/phantomcue-backend.exe"
if (-not (Test-Path $backendExe)) {
    Write-Error "Backend exe not found at $backendExe. Run pyinstaller first."
    exit 1
}
Write-Host "  Backend ready: $backendExe" -ForegroundColor Green

Write-Host ""
Write-Host "[2/3] Packaging Electron app with electron-builder..." -ForegroundColor Cyan

# Check electron-builder
$eb = npx electron-builder --version 2>$null
if (-not $eb) {
    Write-Error "electron-builder not found. Run: npm install --save-dev electron-builder"
    exit 1
}
Write-Host "  electron-builder v$eb"

# Build Windows installer
npx electron-builder --win

Write-Host ""
Write-Host "[3/3] Build complete!" -ForegroundColor Green
Write-Host ""
Write-Host "Installer location:" -ForegroundColor Cyan
Get-ChildItem -Path "dist" -Filter "*.exe" | ForEach-Object { Write-Host "  $($_.FullName)" -ForegroundColor Green }
Write-Host ""
Write-Host "=== Next Steps ===" -ForegroundColor Cyan
Write-Host "1. Go to your GitHub repo"
Write-Host "2. Releases > Create a new release"
Write-Host "3. Upload the .exe from dist/"
Write-Host "4. Publish the release"
Write-Host "5. Share the release download link"
Write-Host ""
Write-Host "Users download the .exe, install, enter their own Groq API key, and start interviewing."
