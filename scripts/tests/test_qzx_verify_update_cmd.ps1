# Run with Windows PowerShell 5.1. Exercise the unmodified BAT under native CMD.
param([string]$Verifier = (Join-Path $PSScriptRoot '..\qzx_verify_update.bat'))
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Native Windows CMD is required' }
$work = Join-Path ([IO.Path]::GetTempPath()) ('qzx fixture ' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
$originalPath = $env:Path
$originalTemp = $env:TEMP
$originalTmp = $env:TMP
$source = (Resolve-Path -LiteralPath $Verifier).Path
Push-Location -LiteralPath $work
try {
    Copy-Item -LiteralPath $source -Destination 'verify.bat'
    New-Item -ItemType File fixture.apk | Out-Null
    # Bare .cmd shims would transfer control out of the caller BAT. Use an EXE
    # in a private PATH, record each snapshot, and never resolve an SDK tool.
    Add-Type -OutputType ConsoleApplication -OutputAssembly (Join-Path $work 'adb.exe') -TypeDefinition @'
using System;
using System.IO;
public static class Fixture {
    public static int Main(string[] args) {
        string command = String.Join(" ", args);
        if (command == "dump badging fixture.apk") {
            Console.WriteLine("package: name='com.jieoz.lanmediawall.player' versionCode='43' versionName='x'");
        } else if (command == "devices") {
            Console.WriteLine("List of devices attached\r\nfixture\tdevice");
        } else if (command == "-n 4 127.0.0.1") {
            return 0;
        } else if (!command.StartsWith("-s fixture ")) {
            return 2;
        } else if (command.Contains("dumpsys package")) {
            string phase = File.Exists("installed") ? "after" : "before";
            File.AppendAllText("snapshots", phase + " ");
            Console.Write(File.ReadAllText(phase + ".txt"));
        } else if (command.Contains("/proc/uptime")) {
            Console.WriteLine(File.Exists("installed") ? "104.50 2.00" : "100.50 1.00");
        } else if (command.Contains("pm install -r")) {
            File.WriteAllText("installed", "yes");
            Console.WriteLine("Success");
        } else if (command.Contains(" push ")) {
            File.WriteAllText("pushed", "yes");
        } else if (!command.Contains("chmod ") && !command.Contains("rm -f ")) {
            return 2;
        }
        return 0;
    }
}
'@
    Copy-Item adb.exe aapt.exe
    Copy-Item adb.exe ping.exe
    $env:Path = "$work;$env:SystemRoot\System32;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
    $env:TEMP = $env:TMP = $work
    $old = "    versionCode=42 targetSdk=34`r`n    versionName=old`r`n"
    $new = "    versionCode=43 minSdk=19 targetSdk=34`r`n    versionName=x`r`n"
    $cases = @(
        @{ Name='valid' },
        @{ Name='code-conflict-final-target'; After="    versionCode=41`r`n$new" },
        @{ Name='name-conflict-final-target'; After="    versionName=old`r`n$new" },
        @{ Name='code-repeat'; After="    versionCode=43`r`n$new" },
        @{ Name='name-repeat'; After="    versionName=x`r`n$new" },
        @{ Name='same-line-code'; After=$new.Replace('minSdk=19', 'versionCode=43') },
        @{ Name='same-line-name'; After=$new.Replace('versionName=x', 'versionName=x versionName=x') },
        @{ Name='malformed-code'; After=$new.Replace('=43 ', '=43bad ') },
        @{ Name='truncated-name'; After=$new.Replace('versionName=x', 'versionName=x suffix') },
        @{ Name='empty-name'; After=$new.Replace('versionName=x', 'versionName=') },
        @{ Name='before-code-repeat'; Before="    versionCode=42`r`n$old" },
        @{ Name='before-name-conflict'; Before="    versionName=other`r`n$old" }
    )
    foreach ($case in $cases) {
        Remove-Item -LiteralPath 'installed','pushed','snapshots' -ErrorAction SilentlyContinue
        $before = if ($case.Before) { $case.Before } else { $old }
        $after = if ($case.After) { $case.After } else { $new }
        Set-Content -LiteralPath before.txt -Value $before -Encoding ASCII -NoNewline
        Set-Content -LiteralPath after.txt -Value $after -Encoding ASCII -NoNewline
        $log = & "$env:SystemRoot\System32\cmd.exe" /d /c 'verify.bat fixture.apk' | Out-String
        $code = $LASTEXITCODE
        $snapshots = (Get-Content -LiteralPath snapshots -Raw).Trim()
        if ($case.Before) {
            if ($snapshots -ne 'before' -or (Test-Path pushed)) { throw "Ambiguous preflight allowed staging: $log" }
        } elseif ($snapshots -ne 'before after' -or !(Test-Path installed)) {
            throw "Missing full install and readback: $log"
        }
        if ($case.Name -eq 'valid') {
            if ($code -ne 0 -or $log -notmatch 'RESULT: OK') { throw "Valid control failed: $log" }
        } else {
            $phase = if ($case.Before) { 'BEFORE' } else { 'AFTER' }
            if ($code -ne 1 -or $log -match 'RESULT: OK' -or $log -notmatch "FAIL: $phase invalid or ambiguous package version") {
                throw "$($case.Name) expected a version rejection, got exit $code with $log"
            }
        }
        Write-Host "PASS $($case.Name) exit=$code snapshots=$snapshots"
    }
} finally {
    Pop-Location
    $env:Path = $originalPath
    $env:TEMP = $originalTemp
    $env:TMP = $originalTmp
    Remove-Item -LiteralPath $work -Recurse -Force
}
exit 0
