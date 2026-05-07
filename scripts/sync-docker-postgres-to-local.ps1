#Requires -Version 5.1
# UTF-8: use ASCII-only user messages so Windows PowerShell 5.1 does not misparse the file without BOM.
# If CMD opens .ps1 in Notepad, run: scripts\sync-docker-postgres-to-local.cmd
# Or: powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\sync-docker-postgres-to-local.ps1
# Synopsis: dump genimg from docker-compose postgres -> pg_restore to local PostgreSQL (127.0.0.1:5432).
# -SkipRestore: export only. -SkipDump: restore from existing -DumpFile only.
# Avoid host 5432 conflict: docker compose up -d postgres -> run -> docker compose stop postgres -> local PG -> restore.
# -NoWipePublic: skip DROP SCHEMA public CASCADE (only if public is already empty; else pg_restore --clean can break enums).
# -PostgresSuperUser / -PostgresSuperPassword: if app cannot own public (Windows install), wipe runs as postgres then ALTER DATABASE OWNER TO app.
param(
  [string]$ProjectRoot = "",
  [string]$DumpFile = (Join-Path $env:TEMP "genimg-from-docker.dump"),
  [string]$LocalHost = "127.0.0.1",
  [int]$LocalPort = 5432,
  [string]$LocalUser = "app",
  [string]$LocalPassword = "app",
  [string]$LocalDatabase = "genimg",
  [string]$PgRestoreExe = "C:\Program Files\PostgreSQL\18\bin\pg_restore.exe",
  [string]$PostgresSuperUser = "",
  [string]$PostgresSuperPassword = "",
  [switch]$SkipRestore,
  [switch]$SkipDump,
  [switch]$NoWipePublic
)

$ErrorActionPreference = "Stop"
# $PSScriptRoot is empty while param() defaults are evaluated under powershell -File in some hosts; resolve after parse.
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
  $scriptDir = $null
  foreach ($p in @($PSCommandPath, $PSScriptRoot, $MyInvocation.MyCommand.Path)) {
    if ([string]::IsNullOrWhiteSpace($p)) { continue }
    $dir = [System.IO.Path]::GetDirectoryName($p.Trim())
    if (-not [string]::IsNullOrWhiteSpace($dir) -and (Test-Path -LiteralPath $dir)) {
      $scriptDir = $dir
      break
    }
  }
  if ([string]::IsNullOrWhiteSpace($scriptDir)) {
    throw "Cannot resolve repo root. Pass -ProjectRoot 'G:\Nano-banana-PRO-Mid journey' (your path)."
  }
  $ProjectRoot = (Resolve-Path (Join-Path $scriptDir "..")).Path
}

Push-Location $ProjectRoot
try {

  function Test-Cmd($name) {
    $null -ne (Get-Command $name -ErrorAction SilentlyContinue)
  }

  if (-not (Test-Cmd "docker")) {
    throw "docker not found in PATH. Install Docker Desktop."
  }

  if (-not $SkipDump) {
    Write-Host "== Export genimg from Docker (postgres container must be running) ==" -ForegroundColor Cyan
    # Docker Compose writes progress to stderr; with $ErrorActionPreference=Stop that becomes a terminating error in PS 5.1.
    $dockerEa = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
      docker compose exec -T postgres sh -c "pg_dump -U app -d genimg -Fc -f /tmp/genimg-sync.dump"
      if ($LASTEXITCODE -ne 0) { throw "docker compose exec pg_dump failed exit $LASTEXITCODE" }
      docker compose cp "postgres:/tmp/genimg-sync.dump" "$DumpFile"
      if ($LASTEXITCODE -ne 0) { throw "docker compose cp failed exit $LASTEXITCODE" }
      docker compose exec -T postgres sh -c "rm -f /tmp/genimg-sync.dump"
    }
    finally {
      $ErrorActionPreference = $dockerEa
    }
    if (-not (Test-Path $DumpFile)) { throw "Export failed: file not found: $DumpFile" }
    $mb = [math]::Round((Get-Item $DumpFile).Length / 1MB, 2)
    Write-Host ("Saved: {0} ({1} MB)" -f $DumpFile, $mb) -ForegroundColor Green
  }

  if ($SkipRestore) {
    Write-Host "Skipped restore (-SkipRestore). Example (wipe public + restore, no --clean):" -ForegroundColor Yellow
    Write-Host ('  $env:PGPASSWORD=' + "'$LocalPassword'")
    $psql0 = Join-Path (Split-Path $PgRestoreExe) "psql.exe"
    Write-Host ('  & "' + $psql0 + '" -h ' + $LocalHost + ' -p ' + $LocalPort + ' -U ' + $LocalUser + ' -d ' + $LocalDatabase + ' -v ON_ERROR_STOP=1 -c "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; GRANT ALL ON SCHEMA public TO public; ALTER SCHEMA public OWNER TO ' + $LocalUser + ';"')
    Write-Host ('  & "' + $PgRestoreExe + '" -h ' + $LocalHost + ' -p ' + $LocalPort + ' -U ' + $LocalUser + ' -d ' + $LocalDatabase + ' --no-owner --no-acl -v "' + $DumpFile + '"')
    exit 0
  }

  if (-not (Test-Path $PgRestoreExe)) {
    throw "pg_restore not found: $PgRestoreExe  Use -PgRestoreExe to set path."
  }

  $psqlExe = Join-Path (Split-Path $PgRestoreExe) "psql.exe"
  if (-not (Test-Path $psqlExe)) {
    throw "psql not found next to pg_restore: $psqlExe"
  }

  Write-Host ("== Restore to {0}:{1} database {2} (user {3}) ==" -f $LocalHost, $LocalPort, $LocalDatabase, $LocalUser) -ForegroundColor Cyan
  Write-Host "If port 5432 is still used by Docker postgres, run: docker compose stop postgres" -ForegroundColor Yellow

  function Invoke-PsqlWipe([string]$Role, [string]$Pwd, [string]$Sql) {
    $env:PGPASSWORD = $Pwd
    try {
      # psql prints NOTICE lines to stdout; if we let them flow, PowerShell merges them with "return" and callers get an array, not exit code 0.
      $null = & $psqlExe -h $LocalHost -p $LocalPort -U $Role -d $LocalDatabase -v ON_ERROR_STOP=1 -c $Sql 2>&1
      return [int]$LASTEXITCODE
    }
    finally {
      $env:PGPASSWORD = $null
    }
  }

  $restoreExit = 0
  if (-not $NoWipePublic) {
    Write-Host "Wiping schema public (DROP CASCADE) so restore does not hit --clean / enum order bugs..." -ForegroundColor Yellow
    $wipeApp = "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; GRANT ALL ON SCHEMA public TO public; ALTER SCHEMA public OWNER TO " + $LocalUser + ";"
    $wipeSuper = $wipeApp + " ALTER DATABASE " + $LocalDatabase + " OWNER TO " + $LocalUser + ";"
    $wipeExit = [int](Invoke-PsqlWipe $LocalUser $LocalPassword $wipeApp)
    if ($wipeExit -ne 0) {
      if (-not [string]::IsNullOrWhiteSpace($PostgresSuperUser)) {
        Write-Host ("Wipe as {0} (superuser)..." -f $PostgresSuperUser) -ForegroundColor Yellow
        $wipeExit = [int](Invoke-PsqlWipe $PostgresSuperUser $PostgresSuperPassword $wipeSuper)
      }
    }
    if ($wipeExit -ne 0) {
      Write-Host "psql wipe failed: role 'app' is often not owner of schema public on Windows PostgreSQL." -ForegroundColor Red
      Write-Host "Option A — pass superuser (install default is often postgres):" -ForegroundColor Yellow
      Write-Host '  -PostgresSuperUser postgres -PostgresSuperPassword YOUR_POSTGRES_PASSWORD' -ForegroundColor Gray
      Write-Host "Option B — run psql once as postgres, then re-run with -SkipDump:" -ForegroundColor Yellow
      Write-Host ('  & "' + $psqlExe + '" -h ' + $LocalHost + ' -p ' + $LocalPort + ' -U postgres -d ' + $LocalDatabase + ' -v ON_ERROR_STOP=1')
      Write-Host ('  -c "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; GRANT ALL ON SCHEMA public TO public; ALTER SCHEMA public OWNER TO ' + $LocalUser + '; ALTER DATABASE ' + $LocalDatabase + ' OWNER TO ' + $LocalUser + ';"' ) -ForegroundColor Gray
      throw "psql wipe failed exit $wipeExit"
    }
    $env:PGPASSWORD = $LocalPassword
    try {
      & $PgRestoreExe -h $LocalHost -p $LocalPort -U $LocalUser -d $LocalDatabase --no-owner --no-acl -v $DumpFile
      $restoreExit = $LASTEXITCODE
    }
    finally {
      $env:PGPASSWORD = $null
    }
  }
  else {
    Write-Host "NoWipePublic: using pg_restore --clean (target must be compatible / empty)." -ForegroundColor Yellow
    $env:PGPASSWORD = $LocalPassword
    try {
      & $PgRestoreExe -h $LocalHost -p $LocalPort -U $LocalUser -d $LocalDatabase --clean --if-exists --no-owner --no-acl -v $DumpFile
      $restoreExit = $LASTEXITCODE
    }
    finally {
      $env:PGPASSWORD = $null
    }
  }
  if ($restoreExit -ne 0) {
    throw "pg_restore exit code $restoreExit . If enum/table errors, wipe public with postgres (see messages above) then retry."
  }

  Write-Host "== Done. Set backend/.env DATABASE_URL to local DB and restart uvicorn (--port 8001). ==" -ForegroundColor Green

  if (Test-Path $psqlExe) {
    $env:PGPASSWORD = $LocalPassword
    try {
      $cnt = & $psqlExe -h $LocalHost -p $LocalPort -U $LocalUser -d $LocalDatabase -t -A -c "SELECT count(*) FROM users;"
      if ($cnt) { Write-Host ("users row count: {0}" -f $cnt.Trim()) -ForegroundColor Green }
    } finally {
      $env:PGPASSWORD = $null
    }
  }
}
finally {
  Pop-Location
}
