# 분리된 한글 자모(NFD)로 저장된 파일명을 조합된 글자(NFC)로 바꿉니다.
# 인자 없이 실행하면 현재 폴더와 그 아래를 모두 고칩니다.
param(
    [Parameter(Position = 0)]
    [string]$Path = (Get-Location).Path
)

$ErrorActionPreference = "Continue"
$FormC = [System.Text.NormalizationForm]::FormC

if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
    Write-Error "폴더가 아닙니다: $Path"
    exit 1
}

$root = (Resolve-Path -LiteralPath $Path).Path
$items = @(Get-ChildItem -LiteralPath $root -Recurse -Force | Sort-Object { $_.FullName.Length } -Descending)

$changed = 0
$skipped = 0
$failed = 0

foreach ($item in $items) {
    $newName = $item.Name.Normalize($FormC)
    if ($newName -eq $item.Name) {
        continue
    }

    $parent = [System.IO.Path]::GetDirectoryName($item.FullName)
    $destination = [System.IO.Path]::Combine($parent, $newName)
    if ([System.IO.File]::Exists($destination) -or [System.IO.Directory]::Exists($destination)) {
        Write-Host "건너뜀 (같은 이름이 이미 있음): $($item.FullName)"
        $skipped++
        continue
    }

    try {
        Rename-Item -LiteralPath $item.FullName -NewName $newName -ErrorAction Stop
        Write-Host "수정: $($item.Name) -> $newName"
        $changed++
    } catch {
        Write-Host "실패: $($item.FullName) ($($_.Exception.Message))"
        $failed++
    }
}

Write-Host "완료: 수정 $($changed)개, 건너뜀 $($skipped)개, 실패 $($failed)개"
if ($failed -gt 0) {
    exit 1
}
