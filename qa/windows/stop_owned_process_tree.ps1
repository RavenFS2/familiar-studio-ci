#Requires -Version 5.1
function Stop-OwnedProcessTree([string]$RootDirectory) {
    $root = [IO.Path]::GetFullPath($RootDirectory).TrimEnd('\')
    if ($root -eq [IO.Path]::GetPathRoot($root).TrimEnd('\')) {
        throw 'A process ownership directory must not be a drive root.'
    }
    # Capture descendants before terminating parents: helpers can execute from
    # system directories and retain the application's working-directory handle.
    $snapshot = @(Get-CimInstance Win32_Process)
    $owned = @{}
    foreach ($process in $snapshot) {
        if ($process.ExecutablePath -and $process.ExecutablePath.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
            $owned[[int]$process.ProcessId] = $process
        }
    }
    do {
        $added = $false
        foreach ($process in $snapshot) {
            $parent = $owned[[int]$process.ParentProcessId]
            if ($parent -and $process.CreationDate -ge $parent.CreationDate -and -not $owned.ContainsKey([int]$process.ProcessId)) {
                $owned[[int]$process.ProcessId] = $process
                $added = $true
            }
        }
    } while ($added)
    foreach ($process in $owned.Values) {
        $current = Get-CimInstance Win32_Process -Filter "ProcessId=$($process.ProcessId)"
        if ($current -and $current.CreationDate -eq $process.CreationDate) {
            Stop-Process -Id $process.ProcessId -ErrorAction SilentlyContinue
        }
    }
    $deadline = (Get-Date).AddSeconds(20)
    do {
        $active = @(Get-CimInstance Win32_Process | Where-Object {
            $captured = $owned[[int]$_.ProcessId]
            $captured -and $captured.CreationDate -eq $_.CreationDate
        })
        if ($active.Count -eq 0) { return }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    throw 'Owned application process tree did not stop.'
}
