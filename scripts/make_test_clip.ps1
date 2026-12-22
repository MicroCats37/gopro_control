<#
.SYNOPSIS
    Baja la calidad de un clip a 720p (MP4) y lo envia al directorio de clips de la AGX.

.DESCRIPTION
    El stream de prueba del pantografo (pagina "RTSP test") publica siempre a
    1280x720. Este script recorta un tramo del clip local, lo transcodifica a
    720p en MP4 y lo sube por SCP al directorio que lee el controlador del
    stream de prueba (PANTOGRAPH_TEST_CLIPS_DIR).

.EXAMPLE
    .\make_test_clip.ps1
    .\make_test_clip.ps1 -Source D:\clips\GX030235.MP4 -Start 180 -Duration 60
    .\make_test_clip.ps1 -Start 0 -Duration 0     # clip completo, sin recorte
    .\make_test_clip.ps1 -SkipUpload             # solo transcodificar
#>
[CmdletBinding()]
param(
    [string]$Source = "C:\Users\Usuario\Desktop\Aplicaciones\CST\HITACHI\GX030235.MP4",
    [int]$Start = 0,
    [int]$Duration = 60,
    [int]$Crf = 18,
    [string]$Preset = "slow",
    [string]$Destination,
    [string]$RemoteUser = "jetson",
    [string]$RemoteHost = "100.105.57.2",
    [string]$RemoteDir = "/home/jetson/gopro_media/test_clips",
    [string]$Ffmpeg,
    [switch]$SkipUpload
)

$ErrorActionPreference = "Stop"

function Resolve-Ffmpeg {
    param([string]$Explicit)

    if ($Explicit) { return $Explicit }
    if ($env:FFMPEG_BINARY) { return $env:FFMPEG_BINARY }

    $command = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }

    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($python) {
        $bundled = & $python.Source -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())" 2>$null
        if ($LASTEXITCODE -eq 0 -and $bundled) { return "$bundled".Trim() }
    }

    throw "No se encontro ffmpeg. Instalalo (winget install --id Gyan.FFmpeg -e) o pasalo con -Ffmpeg <ruta>."
}

if (-not (Test-Path -LiteralPath $Source)) {
    throw "No existe el archivo de entrada: $Source"
}

$ffmpeg = Resolve-Ffmpeg -Explicit $Ffmpeg
$baseName = [System.IO.Path]::GetFileNameWithoutExtension($Source)

if (-not $Destination) {
    $Destination = Join-Path (Split-Path -Parent $Source) "$baseName.720p.mp4"
}

$ffArgs = @("-hide_banner", "-y")

if ($Start -gt 0) {
    $ffArgs += @("-ss", "$Start")
}

if ($Duration -gt 0) {
    $ffArgs += @("-t", "$Duration")
}

$ffArgs += @(
    "-i", $Source,
    "-vf", "scale=1280:720",
    "-c:v", "libx264",
    "-preset", $Preset,
    "-crf", "$Crf",
    "-pix_fmt", "yuv420p",
    "-g", "30",
    "-an",
    "-movflags", "+faststart",
    $Destination
)

Write-Host "ffmpeg: $ffmpeg"
Write-Host "Tramo: inicio ${Start}s, duracion ${Duration}s (0 = completo)"
Write-Host "Transcodificando a 1280x720 -> $Destination"

& $ffmpeg @ffArgs
if ($LASTEXITCODE -ne 0) {
    throw "ffmpeg fallo con codigo $LASTEXITCODE"
}

$sizeMb = [math]::Round((Get-Item -LiteralPath $Destination).Length / 1MB, 1)
Write-Host "Listo: $Destination ($sizeMb MB)"

if ($SkipUpload) {
    Write-Host "Sin subida (-SkipUpload)."
    return
}

$target = "{0}@{1}:{2}/" -f $RemoteUser, $RemoteHost, $RemoteDir
Write-Host "Subiendo por SCP a $target"

& scp $Destination $target
if ($LASTEXITCODE -ne 0) {
    throw "scp fallo con codigo $LASTEXITCODE"
}

Write-Host "Subido. El selector de la pagina RTSP test lo listara como $([System.IO.Path]::GetFileName($Destination))."
