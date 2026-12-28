param(
    [Parameter(Mandatory = $true)]
    [string]$VersionName,
    [Parameter(Mandatory = $true)]
    [int]$VersionCode,
    [string]$Notes = "Yeni sürüm iyileştirmeleri ve hata düzeltmeleri.",
    [string]$ApkPath = "C:\Users\CANKURT\Desktop\masaüstü\enes\build\app\outputs\flutter-apk\app-release.apk"
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path $ApkPath)) {
    throw "APK bulunamadı: $ApkPath"
}

$repoRoot = "C:\Users\CANKURT\Desktop\masaüstü\talk"
$tag = "app-v$VersionName-b$VersionCode"
$assetName = "borsa-ozeti-v$VersionName-b$VersionCode.apk"
$tmpAsset = Join-Path $env:TEMP $assetName
Copy-Item -Force $ApkPath $tmpAsset

$sha256 = (Get-FileHash -Path $tmpAsset -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Host "Tag: $tag | SHA256: $sha256"

Push-Location $repoRoot
try {
    $exists = $false
    try {
        gh release view $tag --repo borsa-ozeti-app/feed | Out-Null
        if ($LASTEXITCODE -eq 0) { $exists = $true }
    } catch {}

    if ($exists) {
        gh release upload $tag $tmpAsset --clobber --repo borsa-ozeti-app/feed
    } else {
        gh release create $tag $tmpAsset --repo borsa-ozeti-app/feed --title "Borsa Özeti v$VersionName ($VersionCode)" --notes $Notes
    }
    if ($LASTEXITCODE -ne 0) { throw "GitHub Release oluşturulamadı." }

    $apkUrl = "https://github.com/borsa-ozeti-app/feed/releases/download/$tag/$assetName"
    $manifest = [ordered]@{
        versionCode = $VersionCode
        versionName = $VersionName
        apkUrl      = $apkUrl
        sha256      = $sha256
        notes       = $Notes
        publishedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    }
    $outPath = Join-Path $repoRoot "piyasa_sade_engine\output\app_version.json"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($outPath, ($manifest | ConvertTo-Json -Depth 4), $utf8NoBom)

    git add piyasa_sade_engine/output/app_version.json .github/workflows/economy_feed_cron.yml scripts/publish_apk_release.ps1
    git commit -m "chore(release): publish Borsa Ozeti v$VersionName ($VersionCode) OTA manifest"
    git pull --rebase -X ours origin main
    git push origin main
    Write-Host "PUBLISHED OK: $apkUrl"
} finally {
    Remove-Item -Force $tmpAsset -ErrorAction SilentlyContinue
    Pop-Location
}
