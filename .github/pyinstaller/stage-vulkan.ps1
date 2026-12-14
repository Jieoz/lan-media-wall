# mpv imports the Vulkan loader even when another video output is selected.
# Use the MSYS2 UCRT64 x64 distribution of Khronos Vulkan-Loader (Apache-2.0).
# https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-vulkan-loader
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$runtime = (Resolve-Path 'mpv_runtime').Path
$name = 'mingw-w64-ucrt-x86_64-vulkan-loader-1~1.4.363.0-1-any.pkg.tar.zst'
$packageHash = '065076fe13d39ab97eea4740596426d5ae741b5044e48e1c9495d04835c92dbe'
$dllHash = '31862137c4179dcdbba782760f3e401f9fb526477947079d7f63987864f9b0eb'
$stage = New-Item -ItemType Directory -Path (Join-Path $env:RUNNER_TEMP ([guid]::NewGuid().ToString()))
try {
    $package = Join-Path $stage.FullName $name
    Invoke-WebRequest -Uri "https://repo.msys2.org/mingw/ucrt64/$name" -OutFile $package -TimeoutSec 45 -MaximumRetryCount 2
    if ((Get-FileHash $package -Algorithm SHA256).Hash -ne $packageHash) { throw 'Vulkan loader archive checksum mismatch' }
    & 7z x $package "-o$($stage.FullName)" -y
    if ($LASTEXITCODE -ne 0) { throw 'Vulkan loader decompression failed' }
    $tar = Join-Path $stage.FullName ([System.IO.Path]::GetFileNameWithoutExtension($name))
    & 7z x $tar 'ucrt64/bin/vulkan-1.dll' 'ucrt64/share/licenses/vulkan-loader/LICENSE' "-o$($stage.FullName)" -y
    if ($LASTEXITCODE -ne 0) { throw 'Vulkan loader extraction failed' }
    $dll = Join-Path $stage.FullName 'ucrt64/bin/vulkan-1.dll'
    if ((Get-FileHash $dll -Algorithm SHA256).Hash -ne $dllHash) { throw 'Vulkan loader DLL checksum mismatch' }
    Copy-Item $dll (Join-Path $runtime 'vulkan-1.dll')
    Copy-Item (Join-Path $stage.FullName 'ucrt64/share/licenses/vulkan-loader/LICENSE') (Join-Path $runtime 'Vulkan-Loader-LICENSE.txt')
} finally {
    Remove-Item -LiteralPath $stage.FullName -Recurse -Force
}
