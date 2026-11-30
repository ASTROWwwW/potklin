param([int]$Samples = 6, [int]$EverySeconds = 3, [string]$Process = "llama-server")
$ErrorActionPreference = "Stop"
$smi = (Get-Command nvidia-smi).Source
for ($i = 0; $i -lt $Samples; $i++) {
    $row = [ordered]@{ t = (Get-Date).ToString("o") }
    $q = & $smi --query-gpu=memory.used,memory.free,utilization.gpu,utilization.memory,clocks.sm,clocks.mem,power.draw,temperature.gpu,pcie.link.gen.current,pcie.link.width.current --format=csv,noheader,nounits
    $v = ($q -split ",") | ForEach-Object { $_.Trim() }
    $row.vram_used_mb = [int]$v[0]; $row.vram_free_mb = [int]$v[1]; $row.gpu_util_pct = [int]$v[2]; $row.mem_ctrl_util_pct = [int]$v[3]
    $row.sm_mhz = [int]$v[4]; $row.mem_mhz = [int]$v[5]; $row.power_w = [double]$v[6]; $row.temp_c = [int]$v[7]
    $row.pcie_gen = [int]$v[8]; $row.pcie_width = [int]$v[9]
    $dmon = & $smi dmon -s t -c 1 | Where-Object { $_ -notmatch "^\s*#" } | Select-Object -First 1
    if ($dmon) { $d = -split $dmon.Trim(); $row.pcie_rx_mb_s = $d[1]; $row.pcie_tx_mb_s = $d[2] }
    $adapter = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory
    $row.adapter_dedicated_mb = [int](($adapter | Measure-Object DedicatedUsage -Maximum).Maximum / 1MB)
    $row.adapter_shared_mb = [int](($adapter | Measure-Object SharedUsage -Sum).Sum / 1MB)
    $byPid = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory
    $names = @{}; Get-Process | ForEach-Object { $names[$_.Id] = $_.ProcessName }
    $holders = $byPid | ForEach-Object {
        if ($_.Name -match "^pid_(\d+)_") { [pscustomobject]@{ name = $names[[int]$Matches[1]]; dedicated = [long]$_.DedicatedUsage; shared = [long]$_.SharedUsage } }
    } | Group-Object name | ForEach-Object {
        [pscustomobject]@{ name = $_.Name; dedicated_mb = [int](($_.Group | Measure-Object dedicated -Sum).Sum / 1MB); shared_mb = [int](($_.Group | Measure-Object shared -Sum).Sum / 1MB) }
    } | Sort-Object dedicated_mb -Descending
    $row.gpu_memory_by_process = @($holders | Select-Object -First 8)
    $mem = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
    $row.available_mb = [long]$mem.AvailableMBytes
    $row.committed_gb = [math]::Round($mem.CommittedBytes / 1GB, 1); $row.commit_limit_gb = [math]::Round($mem.CommitLimit / 1GB, 1)
    $row.page_faults_s = [long]$mem.PageFaultsPersec; $row.pages_input_s = [long]$mem.PagesInputPersec
    $row.pages_output_s = [long]$mem.PagesOutputPersec; $row.page_reads_s = [long]$mem.PageReadsPersec
    $p = Get-CimInstance Win32_PerfFormattedData_PerfProc_Process -Filter "Name='$Process'" | Select-Object -First 1
    if ($p) {
        $row.proc_cpu_cores = [math]::Round($p.PercentProcessorTime / 100, 1); $row.proc_page_faults_s = [long]$p.PageFaultsPersec
        $row.proc_private_gb = [math]::Round($p.PrivateBytes / 1GB, 1); $row.proc_working_set_gb = [math]::Round($p.WorkingSet / 1GB, 1)
        $row.proc_read_mb_s = [math]::Round($p.IOReadBytesPersec / 1MB, 1)
    }
    $disk = Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'"
    $row.disk_read_mb_s = [math]::Round($disk.DiskReadBytesPersec / 1MB, 1); $row.disk_write_mb_s = [math]::Round($disk.DiskWriteBytesPersec / 1MB, 1)
    $row | ConvertTo-Json -Compress -Depth 4
    if ($i -lt $Samples - 1) { Start-Sleep -Seconds $EverySeconds }
}

exit 0
