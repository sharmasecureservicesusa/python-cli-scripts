<#
.SYNOPSIS
    PowerShell wrapper for Tencent Cloud COS Image Uploader and Scheduled Collage Harvester.

.DESCRIPTION
    Dot-source this script into your PowerShell profile ($PROFILE) to make the
    'Invoke-Tencosup' (and aliases 'tencosup', 'upload-images', 'Receive-TencoCollages')
    functions available in any PowerShell session.

    Validates local images with blank & black image protection before uploading to
    Tencent Cloud COS under the 'photos/' prefix. Automatically registers a one-time
    Windows Scheduled Task configured for 6 hours after the very first image is uploaded
    to download finished stitched collages and delete them from the cloud storage bucket.

.PARAMETER UploadDir
    Directory path containing images to scan, validate, and upload to COS.

.PARAMETER DownloadDir
    Directory path where completed collages will be downloaded.
    Defaults to: $env:USERPROFILE\Downloads\collages

.PARAMETER DelayHours
    Number of hours after the first upload before the collage harvest scheduled task runs.
    Defaults to 6.0 hours.

.PARAMETER TaskName
    Name of the one-time Windows Scheduled Task to create.
    Defaults to 'Tencosup-DownloadCollages'.

.PARAMETER DownloadNow
    Switch flag to immediately harvest finished collages and delete them from COS
    without uploading any new images.

.PARAMETER KeepRemote
    Switch flag to retain collages in cloud storage after downloading (disables deletion).

.PARAMETER NoSchedule
    Switch flag to upload images without creating the one-time scheduled harvest task.

.PARAMETER Bucket
    Tencent Cloud COS bucket name.
    Defaults to 'pics4stitchdev-1457646262'.

.PARAMETER Region
    Tencent Cloud COS region.
    Defaults to 'na-siliconvalley'.

.PARAMETER Prefix
    COS upload prefix for source photos.
    Defaults to 'photos/'.

.PARAMETER CollagePrefix
    COS prefix where finished stitched collages reside.
    Defaults to 'stitched_collage/'.

.PARAMETER DryRun
    Switch flag to inspect files and simulate actions without modifying cloud objects or scheduling tasks.

.PARAMETER Test
    Switch flag to execute automated self-tests on Pillow image validation rules.

.EXAMPLE
    # Dot-source into your current session or $PROFILE:
    . C:\LSPATH\pyscripts\tencosup\Invoke-Tencosup.ps1

.EXAMPLE
    # Upload images from directory and schedule download for 6 hours later:
    Invoke-Tencosup -UploadDir "C:\Photos\ToStitch"

.EXAMPLE
    # Custom output directory and delay:
    Invoke-Tencosup -UploadDir "C:\Photos\Batch1" -DownloadDir "D:\Collages" -DelayHours 6

.EXAMPLE
    # Harvest finished collages immediately:
    Invoke-Tencosup -DownloadNow -DownloadDir "C:\Collages"
#>

[CmdletBinding(DefaultParameterSetName = 'Upload')]
param(
    [Parameter(ParameterSetName = 'Upload', Position = 0, Mandatory = $false, ValueFromPipeline = $true)]
    [Alias('Dir', 'Path', 'SourceDir', 'Directory', 'u')]
    [string]$UploadDir,

    [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
    [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
    [Alias('o', 'OutputDir', 'Destination', 'DestDir')]
    [string]$DownloadDir,

    [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
    [Alias('Delay')]
    [double]$DelayHours = 6.0,

    [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
    [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
    [string]$TaskName = "Tencosup-DownloadCollages",

    [Parameter(ParameterSetName = 'Download', Mandatory = $true)]
    [Alias('Download', 'Harvest')]
    [switch]$DownloadNow,

    [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
    [switch]$NoSchedule,

    [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
    [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
    [switch]$KeepRemote,

    [Parameter(Mandatory = $false)]
    [string]$Bucket = "pics4stitchdev-1457646262",

    [Parameter(Mandatory = $false)]
    [string]$Region = "na-siliconvalley",

    [Parameter(Mandatory = $false)]
    [string]$Prefix = "photos/",

    [Parameter(Mandatory = $false)]
    [string]$CollagePrefix = "stitched_collage/",

    [Parameter(Mandatory = $false)]
    [switch]$DryRun,

    [Parameter(Mandatory = $false)]
    [switch]$Test,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

# Capture directory of this script when loaded/dot-sourced
$script:ThisScriptPath = if ($PSScriptRoot) {
    Join-Path $PSScriptRoot "Invoke-Tencosup.ps1"
} elseif ($MyInvocation.MyCommand.Path) {
    $MyInvocation.MyCommand.Path
} else {
    "C:\LSPATH\pyscripts\tencosup\Invoke-Tencosup.ps1"
}

$script:TencosupDir = if ($PSScriptRoot) {
    $PSScriptRoot
} else {
    Split-Path -Parent $script:ThisScriptPath
}

$script:PythonScriptPath = Join-Path $script:TencosupDir "upload_images.py"

function Invoke-Tencosup {
    [CmdletBinding(DefaultParameterSetName = 'Upload')]
    param(
        [Parameter(ParameterSetName = 'Upload', Position = 0, Mandatory = $false, ValueFromPipeline = $true)]
        [Alias('Dir', 'Path', 'SourceDir', 'Directory', 'u')]
        [string]$UploadDir,

        [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
        [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
        [Alias('o', 'OutputDir', 'Destination', 'DestDir')]
        [string]$DownloadDir,

        [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
        [Alias('Delay')]
        [double]$DelayHours = 6.0,

        [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
        [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
        [string]$TaskName = "Tencosup-DownloadCollages",

        [Parameter(ParameterSetName = 'Download', Mandatory = $true)]
        [Alias('Download', 'Harvest')]
        [switch]$DownloadNow,

        [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
        [switch]$NoSchedule,

        [Parameter(ParameterSetName = 'Upload', Mandatory = $false)]
        [Parameter(ParameterSetName = 'Download', Mandatory = $false)]
        [switch]$KeepRemote,

        [Parameter(Mandatory = $false)]
        [string]$Bucket = "pics4stitchdev-1457646262",

        [Parameter(Mandatory = $false)]
        [string]$Region = "na-siliconvalley",

        [Parameter(Mandatory = $false)]
        [string]$Prefix = "photos/",

        [Parameter(Mandatory = $false)]
        [string]$CollagePrefix = "stitched_collage/",

        [Parameter(Mandatory = $false)]
        [switch]$DryRun,

        [Parameter(Mandatory = $false)]
        [switch]$Test,

        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$ExtraArgs
    )

    process {
        # Ensure python script path is resolved
        $pyPath = $script:PythonScriptPath
        if (-not (Test-Path -LiteralPath $pyPath)) {
            $fallback = "C:\LSPATH\pyscripts\tencosup\upload_images.py"
            if (Test-Path -LiteralPath $fallback) {
                $pyPath = $fallback
            } else {
                Write-Error "[!] Could not locate upload_images.py at: $pyPath"
                return
            }
        }

        # Resolve python executable
        $pythonCmd = (Get-Command python.exe, python, py.exe, py -ErrorAction SilentlyContinue |
            Select-Object -First 1 -ExpandProperty Source)
        if (-not $pythonCmd) {
            $pythonCmd = "python"
        }

        # Self-test mode
        if ($Test) {
            & $pythonCmd $pyPath --test
            return
        }

        # Resolve default Download directory if not provided
        if ([string]::IsNullOrWhiteSpace($DownloadDir)) {
            $DownloadDir = Join-Path $env:USERPROFILE "Downloads\collages"
        }
        if (-not (Test-Path -LiteralPath $DownloadDir)) {
            try {
                New-Item -ItemType Directory -Path $DownloadDir -Force | Out-Null
            } catch {
                Write-Warning "[*] Could not pre-create directory '$DownloadDir': $_"
            }
        }
        $resolvedDownloadDir = (Resolve-Path -LiteralPath $DownloadDir).Path

        # Case 1: Immediate Download / Collage Harvest mode
        if ($DownloadNow) {
            Write-Host "============================================================" -ForegroundColor Cyan
            Write-Host "  Tencosup: Harvesting Finished Collages" -ForegroundColor Green
            Write-Host "  Bucket:       cos://$Bucket/$CollagePrefix" -ForegroundColor Yellow
            Write-Host "  Destination:  $resolvedDownloadDir" -ForegroundColor Yellow
            Write-Host "  Delete Remote: $(-not $KeepRemote)" -ForegroundColor Yellow
            Write-Host "============================================================" -ForegroundColor Cyan

            $pyDownloadArgs = @(
                $pyPath,
                "--download",
                "--dest-dir", $resolvedDownloadDir,
                "--bucket", $Bucket,
                "--region", $Region,
                "--collage-prefix", $CollagePrefix
            )
            if ($KeepRemote) {
                $pyDownloadArgs += "--keep-remote"
            } else {
                $pyDownloadArgs += "--delete-after"
            }
            if ($DryRun) {
                $pyDownloadArgs += "--dry-run"
            }
            if ($ExtraArgs) {
                $pyDownloadArgs += $ExtraArgs
            }

            & $pythonCmd $pyDownloadArgs

            # If task exists in Windows Task Scheduler, clean it up since download is complete
            if ($TaskName) {
                try {
                    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
                    if ($existingTask) {
                        schtasks.exe /Delete /TN $TaskName /F 2>$null | Out-Null
                        Write-Host "[*] Cleaned up one-time scheduled task '$TaskName'." -ForegroundColor DarkCyan
                    }
                } catch {}
            }
            return
        }

        # Case 2: Upload mode with automated one-time scheduled task
        if ([string]::IsNullOrWhiteSpace($UploadDir)) {
            Write-Warning "No UploadDir specified. Please provide a path containing images to upload."
            Write-Host "Usage: Invoke-Tencosup -UploadDir 'C:\Path\To\Images'" -ForegroundColor Yellow
            return
        }

        if (-not (Test-Path -LiteralPath $UploadDir)) {
            Write-Error "[!] Upload directory not found: $UploadDir"
            return
        }
        $resolvedUploadDir = (Resolve-Path -LiteralPath $UploadDir).Path

        # Temporary file to capture timestamp of the first upload
        $firstUploadFile = Join-Path ([System.IO.Path]::GetTempPath()) ("tencosup_first_upload_" + [guid]::NewGuid().ToString("N") + ".txt")

        Write-Host "============================================================" -ForegroundColor Cyan
        Write-Host "  Invoke-Tencosup: Image Upload & Scheduled Harvest" -ForegroundColor Green
        Write-Host "  Upload Dir:   $resolvedUploadDir" -ForegroundColor Yellow
        Write-Host "  Target:       cos://$Bucket/$Prefix" -ForegroundColor Yellow
        Write-Host "  Download Dir: $resolvedDownloadDir" -ForegroundColor Yellow
        Write-Host "  Task Delay:   $DelayHours hours from first upload" -ForegroundColor Yellow
        Write-Host "============================================================" -ForegroundColor Cyan

        $pyUploadArgs = @(
            $pyPath,
            "--dir", $resolvedUploadDir,
            "--bucket", $Bucket,
            "--region", $Region,
            "--prefix", $Prefix,
            "--first-upload-file", $firstUploadFile
        )
        if ($DryRun) {
            $pyUploadArgs += "--dry-run"
        }
        if ($ExtraArgs) {
            $pyUploadArgs += $ExtraArgs
        }

        # Run python upload
        & $pythonCmd $pyUploadArgs

        # Read first upload timestamp if any images were uploaded
        $firstUploadTime = $null
        if (Test-Path -LiteralPath $firstUploadFile) {
            $rawTimestamp = (Get-Content -LiteralPath $firstUploadFile -ErrorAction SilentlyContinue | Select-Object -First 1)
            if (-not [string]::IsNullOrWhiteSpace($rawTimestamp)) {
                try {
                    $firstUploadTime = [DateTime]::Parse($rawTimestamp).ToLocalTime()
                } catch {
                    $firstUploadTime = (Get-Date)
                }
            }
            Remove-Item -LiteralPath $firstUploadFile -Force -ErrorAction SilentlyContinue
        }

        # Schedule download task if photos were uploaded and scheduling not disabled
        if ($firstUploadTime -and (-not $NoSchedule) -and (-not $DryRun)) {
            $triggerTime = $firstUploadTime.AddHours($DelayHours)

            Write-Host "`n------------------------------------------------------------" -ForegroundColor Cyan
            Write-Host "  Configuring One-Time Collage Harvest Scheduled Task" -ForegroundColor Green
            Write-Host "  First Upload:  $($firstUploadTime.ToString('yyyy-MM-dd HH:mm:ss'))" -ForegroundColor Yellow
            Write-Host "  Scheduled At:  $($triggerTime.ToString('yyyy-MM-dd HH:mm:ss')) ($DelayHours hours later)" -ForegroundColor Green
            Write-Host "------------------------------------------------------------" -ForegroundColor Cyan

            try {
                $scriptFile = $script:ThisScriptPath
                $taskCommand = "-NoProfile -ExecutionPolicy Bypass -Command `". '$scriptFile'; Invoke-Tencosup -DownloadNow -DownloadDir '$resolvedDownloadDir' -Bucket '$Bucket' -Region '$Region' -CollagePrefix '$CollagePrefix' $(if ($KeepRemote) { '-KeepRemote' }) -TaskName '$TaskName'`""

                $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskCommand
                $trigger = New-ScheduledTaskTrigger -Once -At $triggerTime
                $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
                $taskDesc = "One-time download of finished collages from cos://$Bucket/$CollagePrefix and deletion after harvest"

                Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description $taskDesc -Force | Out-Null

                Write-Host "  [SUCCESS] Scheduled task '$TaskName' successfully registered!" -ForegroundColor Green
                Write-Host "  The task will trigger automatically at $($triggerTime.ToString('yyyy-MM-dd HH:mm:ss')) to download collages" -ForegroundColor Green
                Write-Host "  and delete them from the cloud storage bucket." -ForegroundColor Green
                Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
            } catch {
                Write-Warning "[!] Failed to register scheduled task: $_"
            }
        } elseif ($DryRun) {
            Write-Host "`n[*] Dry run active: Skipped scheduled task registration." -ForegroundColor DarkGray
        } elseif (-not $firstUploadTime) {
            Write-Host "`n[*] No new photos were uploaded to $Prefix; skipped scheduled task registration." -ForegroundColor DarkGray
        }
    }
}

function Receive-TencoCollages {
    [CmdletBinding()]
    param(
        [Parameter(Position = 0, Mandatory = $false)]
        [Alias('o', 'OutputDir', 'Destination')]
        [string]$DownloadDir,

        [Parameter(Mandatory = $false)]
        [switch]$KeepRemote,

        [Parameter(Mandatory = $false)]
        [string]$Bucket = "pics4stitchdev-1457646262",

        [Parameter(Mandatory = $false)]
        [string]$Region = "na-siliconvalley",

        [Parameter(Mandatory = $false)]
        [string]$CollagePrefix = "stitched_collage/",

        [Parameter(Mandatory = $false)]
        [switch]$DryRun
    )
    Invoke-Tencosup -DownloadNow -DownloadDir $DownloadDir -KeepRemote:$KeepRemote -Bucket $Bucket -Region $Region -CollagePrefix $CollagePrefix -DryRun:$DryRun
}

# Export helpful global aliases for interactive profile usage
Set-Alias -Name tencosup -Value Invoke-Tencosup -Scope Global -ErrorAction SilentlyContinue
Set-Alias -Name upload-images -Value Invoke-Tencosup -Scope Global -ErrorAction SilentlyContinue
Set-Alias -Name harvest-collages -Value Receive-TencoCollages -Scope Global -ErrorAction SilentlyContinue

# If invoked directly as a script with arguments (rather than dot-sourced into profile)
if ($MyInvocation.InvocationName -ne '.' -and -not ($MyInvocation.Line -and $MyInvocation.Line.Trim().StartsWith('.'))) {
    if ($PSBoundParameters.Count -gt 0) {
        Invoke-Tencosup @PSBoundParameters
    }
}
