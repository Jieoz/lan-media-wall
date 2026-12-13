@echo off
setlocal enabledelayedexpansion
REM ==========================================================================
REM  qzx_verify_update.bat - REAL-DEVICE acceptance for the v1.14.2 update path:
REM  activate a new APK via `pm install -r` WITHOUT a whole-device reboot.
REM  See scripts/qzx_verify_update.sh for the full story.
REM
REM  It measures the two things that define the contract:
REM    (1) versionCode CHANGED  -> new code activated, PM reports the new version
REM    (2) uptime did NOT reset -> no whole-device reboot happened
REM  by driving the EXACT command the daemon runs (`pm install -r <staged>`) as
REM  root over adb. It does NOT reboot / uninstall / touch media or config; the
REM  staged file under /data/local/tmp is removed at the end.
REM
REM  Usage: plug in ONE box via adb, then:
REM         qzx_verify_update.bat  path\to\new-or-same-signer.apk
REM ==========================================================================

set "PKG=com.jieoz.lanmediawall.player"
set "STAGE=/data/local/tmp/lmw_update_staged.apk"

set "APK=%~1"
if "%APK%"=="" (
  echo usage: %~nx0 ^<apk-path^>
  exit /b 2
)
if not exist "%APK%" (
  echo apk not found: %APK%
  exit /b 2
)

REM Require exactly one attached device (this bat targets a single box).
REM Read actual target APK metadata. aapt is required; never infer target version.
set "TARGET_PKG="
set "TARGET_VC="
set "TARGET_VN="
for /f "tokens=2,4,6 delims='" %%P in ('aapt dump badging "%APK%" 2^>nul ^| findstr /B /C:"package:"') do (
  set "TARGET_PKG=%%P"
  set "TARGET_VC=%%Q"
  set "TARGET_VN=%%R"
)
if not "%TARGET_PKG%"=="%PKG%" exit /b 2
if not defined TARGET_VC exit /b 2
if not defined TARGET_VN exit /b 2
echo(%TARGET_VC%| findstr /R /X "[0-9][0-9]*" >nul || exit /b 2
set "SERIAL="
for /f "skip=1 tokens=1,2" %%A in ('adb devices') do (
  if "%%B"=="device" (
    if defined SERIAL (
      echo More than one device attached; run the .sh with an explicit serial.
      adb devices
      exit /b 2
    )
    set "SERIAL=%%A"
  )
)
if not defined SERIAL (
  echo No attached 'device' found.
  adb devices
  exit /b 2
)

echo ==============================================================
echo device %SERIAL% - verifying pm-install-r update of %PKG% (no reboot)
echo ==============================================================

REM --- before: versionCode + uptime ---
call :read_pm_version BEFORE
if errorlevel 1 exit /b 1
set "BEFORE_UP="
for /f "tokens=1" %%U in ('adb -s %SERIAL% shell cat /proc/uptime 2^>nul') do if not defined BEFORE_UP set "BEFORE_UP=%%U"
echo   before: versionCode=%BEFORE_VC% uptime=%BEFORE_UP%s

echo   pushing APK to %STAGE% ...
adb -s %SERIAL% push "%APK%" "%STAGE%" >nul 2>&1
if errorlevel 1 (
  echo   FAIL: adb push failed
  exit /b 1
)
adb -s %SERIAL% shell "chmod 644 %STAGE%" >nul 2>&1

echo   running: pm install -r %STAGE% (as root) ...
set "PMLOG=%TEMP%\lmw_pm_%RANDOM%.txt"
adb -s %SERIAL% shell "su 0 pm install -r %STAGE% 2>&1 || pm install -r %STAGE% 2>&1" > "%PMLOG%" 2>&1
type "%PMLOG%"
adb -s %SERIAL% shell "rm -f %STAGE%" >nul 2>&1

REM let PM settle
ping -n 4 127.0.0.1 >nul

call :read_pm_version AFTER
if errorlevel 1 (
  del "%PMLOG%" >nul 2>&1
  exit /b 1
)
set "AFTER_UP="
for /f "tokens=1" %%U in ('adb -s %SERIAL% shell cat /proc/uptime 2^>nul') do if not defined AFTER_UP set "AFTER_UP=%%U"
echo   after:  versionCode=%AFTER_VC% uptime=%AFTER_UP%s

set "OK=1"
findstr /X /C:"Success" "%PMLOG%" >nul 2>&1
if errorlevel 1 (
  echo   FAIL: pm did not report Success
  set "OK=0"
)
del "%PMLOG%" >nul 2>&1

if "%BEFORE_VC%"=="%AFTER_VC%" (
  echo   INCONCLUSIVE: unchanged version - reinstall is not new-code activation.
  set "OK=0"
)
if not "%AFTER_VC%"=="%TARGET_VC%" set "OK=0"
if not "%AFTER_VN%"=="%TARGET_VN%" set "OK=0"
if not defined BEFORE_VC set "OK=0"
if not defined AFTER_VC set "OK=0"
if not defined BEFORE_UP set "OK=0"
if not defined AFTER_UP set "OK=0"
REM Validate numeric input before CMD arithmetic (empty input is not zero).
powershell -NoProfile -Command "if ($env:BEFORE_VC -notmatch '^[0-9]+$' -or $env:AFTER_VC -notmatch '^[0-9]+$' -or $env:BEFORE_UP -notmatch '^[0-9]+([.][0-9]+)?$' -or $env:AFTER_UP -notmatch '^[0-9]+([.][0-9]+)?$') { exit 1 }"
if errorlevel 1 exit /b 1

REM Uptime is a float; compare the integer seconds. A reboot resets it toward 0.
for /f "tokens=1 delims=." %%A in ("%BEFORE_UP%") do set "B=%%A"
for /f "tokens=1 delims=." %%A in ("%AFTER_UP%") do set "A=%%A"
if defined A if defined B (
  if !A! LEQ !B! (
    echo   FAIL: uptime did not advance ^(%B% -^> %A%^)
    set "OK=0"
  ) else (
    echo   PASS: no reboot ^(uptime advanced %B% -^> %A%^)
  )
)

if "%OK%"=="1" (
  echo   RESULT: OK - new APK activated via pm install -r, device did NOT reboot.
) else (
  echo   RESULT: NOT OK - see FAIL lines above.
  exit /b 1
)
exit /b 0

:read_pm_version
REM Take one snapshot. Count fields BEFORE parsing so even identical repeats,
REM malformed earlier values and a second assignment on one line are fatal.
set "%~1_VC="
set "%~1_VN="
set "PMVERSION=%TEMP%\lmw_version_%RANDOM%_%RANDOM%.txt"
powershell -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop'; $rows = & adb -s $env:SERIAL shell dumpsys package $env:PKG; if ($LASTEXITCODE -ne 0) { exit 1 };" ^
  "$dump = $rows -join [Environment]::NewLine; if ([regex]::Matches($dump,'\bversionCode\b').Count -ne 1 -or [regex]::Matches($dump,'\bversionName\b').Count -ne 1) { exit 1 };" ^
  "$code = [regex]::Match($dump,'(?m)^[ \t]*versionCode=([0-9]+)(?:[ \t]+\w+=[^ \t\r\n]+)*[ \t]*\r?$');" ^
  "$name = [regex]::Match($dump,'(?m)^[ \t]*versionName=([A-Za-z0-9._+-]+)\r?$');" ^
  "if (-not $code.Success -or -not $name.Success) { exit 1 }; Write-Output ($code.Groups[1].Value + ' ' + $name.Groups[1].Value)" > "%PMVERSION%"
if errorlevel 1 goto invalid_version
for /f "usebackq tokens=1,2" %%V in ("%PMVERSION%") do (
  set "%~1_VC=%%V"
  set "%~1_VN=%%W"
)
if not defined %~1_VC goto invalid_version
if not defined %~1_VN goto invalid_version
del "%PMVERSION%" >nul 2>&1
exit /b 0

:invalid_version
del "%PMVERSION%" >nul 2>&1
echo   FAIL: %~1 invalid or ambiguous package version
exit /b 1
