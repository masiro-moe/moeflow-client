# Download the optional model weights used by MoeFlow Client and verify SHA-256.
#
# Usage (from the repository root):
#   .\scripts\download_models.ps1              # download missing files + verify all
#   .\scripts\download_models.ps1 -CheckOnly   # verify existing files only (no network)
#   .\scripts\download_models.ps1 -Force       # re-download everything
#
# The weights are NOT part of this repository. Each model keeps its own upstream
# license; see docs/models/README.md and docs/models/THIRD_PARTY_MODEL_NOTICES.md.
param(
    [switch]$Force,
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$files = @(
    @{ Url = "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector.onnx"; Path = "models\rtdetr\detector.onnx"; Sha256 = "065744e91c0594ad8663aa8b870ce3fb27222942eded5a3cc388ce23421bd195" },
    @{ Url = "https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx/resolve/main/inference.onnx"; Path = "models\ppocr\medium\det\inference.onnx"; Sha256 = "eb13b44b25bb36f89528b68720af8a61d9cf381176107f465db1757b65d086e1" },
    @{ Url = "https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx/resolve/main/inference.onnx"; Path = "models\ppocr\medium\rec\inference.onnx"; Sha256 = "9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba" },
    @{ Url = "https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx/resolve/main/inference.yml"; Path = "models\ppocr\medium\rec\inference.yml"; Sha256 = "991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129" },
    @{ Url = "https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.onnx"; Path = "models\ppocr\medium\v5\korean-mobile-rec\inference.onnx"; Sha256 = "92f0b7785e64fc9090106a241cf4c1eb97472824558272751b88a2a4476d3a08" },
    @{ Url = "https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.yml"; Path = "models\ppocr\medium\v5\korean-mobile-rec\inference.yml"; Sha256 = "f757fa1c40e99edcf27e9cce879b93eb2a51fa46f5ef39095689b8c37dd75998" },
    @{ Url = "https://huggingface.co/Liiesl/lama-manga-onnx-quant/resolve/main/lama-manga_fp16.onnx"; Path = "models\lama-manga\lama-manga_fp16.onnx"; Sha256 = "043946afd8c66db5680a76266a4fd5269149a7a91f6d45357b63fb429e340e1e" }
)

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

$failed = @()
foreach ($f in $files) {
    $dest = Join-Path $root $f.Path
    $actual = $null
    if (Test-Path -LiteralPath $dest -PathType Leaf) {
        $actual = Get-Sha256 $dest
    }

    if ($actual -eq $f.Sha256) {
        Write-Host "[OK]      $($f.Path)"
        continue
    }

    if ($CheckOnly) {
        if ($null -eq $actual) {
            Write-Host "[MISSING] $($f.Path)"
        } else {
            Write-Host "[BAD]     $($f.Path)  (SHA-256 mismatch)"
        }
        $failed += $f.Path
        continue
    }

    if ($null -ne $actual -and -not $Force) {
        Write-Host "[BAD]     $($f.Path)  (SHA-256 mismatch; use -Force to download again)"
        $failed += $f.Path
        continue
    }

    $dir = Split-Path -Parent $dest
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }

    Write-Host "[GET]     $($f.Path)"
    $part = "$dest.part"
    & curl.exe -L --fail --retry 3 --silent --show-error -o $part $f.Url
    if ($LASTEXITCODE -ne 0) {
        if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
        Write-Host "[FAIL]    download failed: $($f.Path)"
        $failed += $f.Path
        continue
    }
    Move-Item -LiteralPath $part -Destination $dest -Force

    $actual = Get-Sha256 $dest
    if ($actual -ne $f.Sha256) {
        Write-Host "[BAD]     $($f.Path)  (SHA-256 mismatch after download)"
        $failed += $f.Path
        continue
    }
    Write-Host "[OK]      $($f.Path)"
}

if ($failed.Count -gt 0) {
    Write-Host ""
    Write-Host "Incomplete: $($failed.Count) file(s). See docs/models/README.md for URLs and hashes."
    exit 1
}

Write-Host ""
Write-Host "All 7 model files are present and verified. Total: 429,553,341 bytes (~410 MiB)."
exit 0
