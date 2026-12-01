param(
    [Parameter(Mandatory = $true)] [string] $SourceArtifactPath,
    [Parameter(Mandatory = $true)] [ValidateSet('language-understanding', 'embeddings')] [string] $Family,
    [Parameter(Mandatory = $true)] [ValidatePattern('^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')] [string] $ModelId,
    [Parameter(Mandatory = $true)] [ValidatePattern('^[0-9a-f]{40}$')] [string] $Revision,
    [string] $DestinationRoot = 'C:\CineSense-Backups\models'
)

$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath $SourceArtifactPath).Path
$manifestPath = Join-Path $source 'manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw 'Artifact manifest is missing.' }
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.status -ne 'COMPLETE' -or $manifest.schema_version -ne 'cinesense-artifact-v1') { throw 'Artifact is not a complete supported release.' }
if ($manifest.artifact_id -ne $Revision -or $manifest.metadata.model_revision -ne $Revision -or $manifest.metadata.model_id -ne $ModelId) {
    throw 'Manifest model identity or immutable revision does not match the requested backup.'
}

$sourceRoot = [IO.Path]::GetFullPath($source).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
$totalBytes = [int64] 0
$listed = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
foreach ($entry in $manifest.files) {
    $relative = [string]$entry.path
    if ([string]::IsNullOrWhiteSpace($relative) -or $relative.Contains('\') -or [IO.Path]::IsPathRooted($relative) -or $relative.Split('/') -contains '..') {
        throw 'Manifest contains an unsafe file path.'
    }
    $full = [IO.Path]::GetFullPath((Join-Path $source ($relative -replace '/', [IO.Path]::DirectorySeparatorChar)))
    if (-not $full.StartsWith($sourceRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Manifest file resolves outside the artifact.' }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { throw "Artifact file is missing: $relative" }
    if (((Get-Item -LiteralPath $full).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "Artifact file cannot be a reparse point: $relative" }
    if ((Get-Item -LiteralPath $full).Length -ne [int64]$entry.size_bytes) { throw "Artifact size mismatch: $relative" }
    $hash = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($hash -ne ([string]$entry.sha256).ToLowerInvariant()) { throw "Artifact SHA-256 mismatch: $relative" }
    if (-not $listed.Add($relative)) { throw "Duplicate manifest path: $relative" }
    $totalBytes += [int64]$entry.size_bytes
}
if ($listed.Count -eq 0) { throw 'Artifact manifest contains no payload files.' }
$actual = @(Get-ChildItem -LiteralPath $source -File -Recurse | ForEach-Object { $_.FullName.Substring($sourceRoot.Length).Replace('\', '/') } | Where-Object { $_ -ne 'manifest.json' })
if ($actual.Count -ne $listed.Count -or @($actual | Where-Object { -not $listed.Contains($_) }).Count -gt 0) { throw 'Artifact contents do not match the manifest inventory.' }

$driveName = ([IO.Path]::GetPathRoot([IO.Path]::GetFullPath($DestinationRoot))).TrimEnd(':\')
$drive = Get-PSDrive -Name $driveName
if ($drive.Free -lt ($totalBytes + 1GB)) { throw "Insufficient free space on $driveName`: expected at least $([math]::Ceiling($totalBytes / 1GB)) GB plus 1 GB safety margin." }

$modelSlug = ($ModelId.Split('/')[-1]).ToLowerInvariant()
$target = Join-Path (Join-Path (Join-Path $DestinationRoot $Family) $modelSlug) $Revision
if (Test-Path -LiteralPath $target) { throw 'Immutable destination already exists; previous backup was preserved.' }
$parent = Split-Path -Parent $target
New-Item -ItemType Directory -Path $parent -Force | Out-Null
$stage = Join-Path $parent ('.staging-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    foreach ($entry in $manifest.files) {
        $relative = [string]$entry.path
        $destination = Join-Path $stage ($relative -replace '/', [IO.Path]::DirectorySeparatorChar)
        $destinationParent = Split-Path -Parent $destination
        New-Item -ItemType Directory -Path $destinationParent -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $source ($relative -replace '/', [IO.Path]::DirectorySeparatorChar)) -Destination $destination
    }
    Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $stage 'manifest.json')
    foreach ($entry in $manifest.files) {
        $copied = Join-Path $stage ($entry.path -replace '/', [IO.Path]::DirectorySeparatorChar)
        if ((Get-FileHash -LiteralPath $copied -Algorithm SHA256).Hash.ToLowerInvariant() -ne ([string]$entry.sha256).ToLowerInvariant()) {
            throw "Staged copy verification failed: $($entry.path)"
        }
    }
    Move-Item -LiteralPath $stage -Destination $target
    [pscustomobject]@{ Status = 'VERIFIED'; Model = $ModelId; Revision = $Revision; Files = $listed.Count; Bytes = $totalBytes; Destination = $target }
} catch {
    Write-Error "Backup was not published. Staging is preserved at '$stage' for inspection. $($_.Exception.Message)"
    throw
}
