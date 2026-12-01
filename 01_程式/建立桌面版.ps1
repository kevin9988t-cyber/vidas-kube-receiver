$ErrorActionPreference = 'Stop'

$sourceDir = $PSScriptRoot
$projectDir = Split-Path -Parent $sourceDir
$outputDir = Join-Path $projectDir '04_應用程式'
$buildDir = Join-Path $projectDir '05_打包設定\build'
$specDir = Join-Path $projectDir '05_打包設定'
$envDir = Join-Path $projectDir '05_打包設定\env'
$envPython = Join-Path $envDir 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $envPython)) {
    & python -m venv $envDir
    if ($LASTEXITCODE -ne 0) { throw '建立打包環境失敗。請先安裝 Python 3.10 或更新版本。' }
}
$hasPyInstaller = & $envPython -c 'import PyInstaller' 2>$null
if ($LASTEXITCODE -ne 0) {
    & $envPython -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw '安裝打包工具失敗。請確認電腦可連上 Python 套件來源。' }
}
$pyinstaller = Join-Path $envDir 'Scripts\pyinstaller.exe'
New-Item -ItemType Directory -Force -Path $outputDir, $buildDir, $specDir | Out-Null

$catalog = Join-Path $sourceDir 'assay_catalog.json'
$source = Join-Path $sourceDir 'vidas_kube_receiver.pyw'
$dataArgument = "$catalog;."
& $pyinstaller --noconfirm --clean --onefile --windowed `
    --name 'VIDAS KUBE 檢體報告' `
    --add-data $dataArgument `
    --distpath $outputDir `
    --workpath $buildDir `
    --specpath $specDir `
    $source

if ($LASTEXITCODE -ne 0) { throw '應用程式打包失敗。' }
Write-Host "完成：$(Join-Path $outputDir 'VIDAS KUBE 檢體報告.exe')"

