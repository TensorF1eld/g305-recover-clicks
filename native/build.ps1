$ErrorActionPreference = "Stop"

$NativeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $NativeDir
$BuildDir = Join-Path $NativeDir "build"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

$VcVars = "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path $VcVars)) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $installs = & $vswhere -all -products * -property installationPath
        foreach ($inst in $installs) {
            $cand = Join-Path $inst "VC\Auxiliary\Build\vcvars64.bat"
            if (Test-Path $cand) {
                $VcVars = $cand
                break
            }
        }
    }
}

if (-not (Test-Path $VcVars)) {
    throw "Could not find vcvars64.bat for MSVC x64 BuildTools."
}

$EngineSrc = Join-Path $NativeDir "g305_native.cpp"
$CliSrc = Join-Path $NativeDir "g305_cli.cpp"
$DllOut = Join-Path $RootDir "g305_native.dll"
$ExeOut = Join-Path $RootDir "g305_native.exe"
$LibOut = Join-Path $BuildDir "g305_native.lib"
$ExpOut = Join-Path $BuildDir "g305_native.exp"
$ObjDll = Join-Path $BuildDir "g305_native.obj"
$ObjCli = Join-Path $BuildDir "g305_cli.obj"

$CommonFlags = "/nologo /O2 /Ob3 /Oi /Ot /GL /MT /W4 /WX /EHsc /std:c++20 /DUNICODE /D_UNICODE /DWIN32_LEAN_AND_MEAN /DNOMINMAX /I`"$NativeDir`""

$CmdLine = @(
    "call `"$VcVars`" >nul",
    "cl.exe $CommonFlags /DG305_NATIVE_EXPORTS /Fo`"$ObjDll`" /LD `"$EngineSrc`" /Fe`"$DllOut`" /link /LTCG /IMPLIB:`"$LibOut`" user32.lib hid.lib setupapi.lib winmm.lib",
    "cl.exe $CommonFlags /Fo`"$ObjCli`" `"$CliSrc`" `"$LibOut`" /Fe`"$ExeOut`" /link /LTCG user32.lib"
) -join " && "

Write-Host "[BUILD] Using $VcVars"
& cmd.exe /d /s /c $CmdLine
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

# Keep clean EXP artifact tidy if generated beside DLL
$RootExp = Join-Path $RootDir "g305_native.exp"
if ((Test-Path $RootExp) -and ($RootExp -ne $ExpOut)) {
    Remove-Item -Force $RootExp -ErrorAction SilentlyContinue
}

Write-Host "[BUILD] OK -> $DllOut"
Write-Host "[BUILD] OK -> $ExeOut"
