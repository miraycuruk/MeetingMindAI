[CmdletBinding()]
param(
    [string]$Python = ".\.venv\Scripts\python.exe",
    [switch]$KeepPreviousBuild
)

$ErrorActionPreference = "Stop"
$ProjectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
if (-not [System.IO.Path]::IsPathRooted($Python)) {
    $Python = Join-Path $ProjectRoot $Python
}
$Python = [System.IO.Path]::GetFullPath($Python)
$SpecPath = Join-Path $ProjectRoot "MeetingMindAI.spec"
$DistRoot = Join-Path $ProjectRoot "dist"
$BuildRoot = Join-Path $ProjectRoot "build"
$AppDist = Join-Path $DistRoot "MeetingMindAI"
$AppBuild = Join-Path $BuildRoot "MeetingMindAI"

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python yorumlayıcısı bulunamadı: $Python"
}
if (-not (Test-Path -LiteralPath $SpecPath -PathType Leaf)) {
    throw "PyInstaller spec dosyası bulunamadı: $SpecPath"
}

$Runtime = & $Python -c "import platform,sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}|{platform.architecture()[0]}')"
if ($LASTEXITCODE -ne 0 -or $Runtime.Trim() -ne "3.14.10|64bit") {
    throw "Build için Python 3.14.10 64-bit gerekli. Bulunan: $($Runtime.Trim())"
}
& $Python -c "import PyInstaller; print(PyInstaller.__version__)" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller kurulu değil. Önce requirements-build.txt dosyasını build ortamına kurun."
}

if (-not $KeepPreviousBuild) {
    $AllowedParent = $ProjectRoot.TrimEnd('\') + '\'
    foreach ($Target in @($AppDist, $AppBuild)) {
        $Resolved = [System.IO.Path]::GetFullPath($Target)
        if (-not $Resolved.StartsWith($AllowedParent, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Temizleme hedefi proje dizini dışında: $Resolved"
        }
        if (Test-Path -LiteralPath $Resolved) {
            Remove-Item -LiteralPath $Resolved -Recurse -Force
        }
    }
}

Push-Location $ProjectRoot
try {
    & $Python -m PyInstaller --noconfirm --clean --distpath $DistRoot --workpath $BuildRoot $SpecPath
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller başarısız oldu (exit code $LASTEXITCODE)."
    }
} finally {
    Pop-Location
}

$Executable = Join-Path $AppDist "MeetingMindAI.exe"
if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
    throw "Build tamamlandı ancak EXE bulunamadı: $Executable"
}
$BundleFiles = Get-ChildItem -LiteralPath $AppDist -Recurse -Force -File
foreach ($RequiredPattern in @('qwindows\.dll$', '_portaudiowpatch.*\.pyd$', 'soxr_ext.*\.pyd$')) {
    if (-not ($BundleFiles | Where-Object { $_.Name -match $RequiredPattern })) {
        throw "Paket içinde gerekli native/Qt dosyası bulunamadı: $RequiredPattern"
    }
}

$Forbidden = $BundleFiles | Where-Object {
    $_.Name -match '^(\.env($|\.)|.*\.db($|\..*|-wal|-shm)$|.*\.wav$|meeting_.*\.json$|meeting_analysis\.json$)' -or
    $_.FullName -match '[\\/](\.git|\.venv)([\\/]|$)'
}
if ($Forbidden) {
    $Names = ($Forbidden | ForEach-Object { $_.FullName }) -join "`n"
    throw "Yasak dağıtım girdileri build çıktısında bulundu:`n$Names"
}

Write-Host "Build başarılı: $Executable"
Write-Host "Dağıtım klasörü: $AppDist"
