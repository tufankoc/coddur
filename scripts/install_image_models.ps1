$ErrorActionPreference = "Stop"

# Repo kokunu bu betigin konumundan bul (scripts\..); sabit C:\Projects yolu kullanma.
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Root -or -not (Test-Path (Join-Path $Root "pyproject.toml"))) {
    if (Test-Path "C:\Projects\coddur\pyproject.toml") { $Root = "C:\Projects\coddur" }
    elseif (Test-Path "$env:USERPROFILE\Projects\coddur\pyproject.toml") { $Root = "$env:USERPROFILE\Projects\coddur" }
}

$ToolsDir = "$Root\tools\sdcpp"
$ModelsDir = "$Root\models\image"
$LogFile = "$Root\data\image_install.log"

New-Item -ItemType Directory -Force -Path $ToolsDir, $ModelsDir, "$Root\data" | Out-Null

function Log($msg) {
    $line = "$(Get-Date -Format 'HH:mm:ss') $msg"
    $line | Out-File -FilePath $LogFile -Append -Encoding utf8
    Write-Output $line
}

Log "=== Coddur Text-to-Image Kurulumu Basladi ==="
Log "Repo: $Root"

# 1. stable-diffusion.cpp CUDA 12 Windows binary
$SdZip = "$ToolsDir\sd-cuda12.zip"
$CudartZip = "$ToolsDir\cudart-cu12.zip"

if (-not (Test-Path "$ToolsDir\sd-cli.exe") -and -not (Test-Path "$ToolsDir\sd.exe")) {
    Log "[1] stable-diffusion.cpp CUDA12 binary indiriliyor..."
    curl.exe -L -sS -o $SdZip "https://github.com/leejet/stable-diffusion.cpp/releases/download/master-1204-682da3a/sd-master-682da3a-bin-win-cuda12-x64.zip"
    Expand-Archive -Path $SdZip -DestinationPath $ToolsDir -Force
    Remove-Item $SdZip -Force -ErrorAction SilentlyContinue

    Log "[2] CUDA 12 runtime DLL paketi indiriliyor..."
    curl.exe -L -sS -o $CudartZip "https://github.com/leejet/stable-diffusion.cpp/releases/download/master-1204-682da3a/cudart-sd-bin-win-cu12-x64.zip"
    Expand-Archive -Path $CudartZip -DestinationPath $ToolsDir -Force
    Remove-Item $CudartZip -Force -ErrorAction SilentlyContinue
    Log "    sd.cpp kuruldu."
} else {
    Log "[1-2] stable-diffusion.cpp zaten kurulu."
}

# Kendi sansursuz gorsel modellerini buraya ekle: Name = dosya adi, Url = dogrudan indirme linki.
$ExtraModels = @(
    # @{ Name = "Sansursuz-XL.safetensors"; Url = "https://huggingface.co/KULLANICI/MODEL/resolve/main/MODEL.safetensors" },
)

$Files = @(
    @{ Name = "ae.safetensors"; Url = "https://huggingface.co/ffxvs/vae-flux/resolve/main/ae.safetensors" },
    @{ Name = "clip_l.safetensors"; Url = "https://huggingface.co/comfyanonymous/flux_text_encoders/resolve/main/clip_l.safetensors" },
    @{ Name = "t5-v1_1-xxl-encoder-Q4_K_M.gguf"; Url = "https://huggingface.co/city96/t5-v1_1-xxl-encoder-gguf/resolve/main/t5-v1_1-xxl-encoder-Q4_K_M.gguf" },
    @{ Name = "flux1-schnell-Q4_K_S.gguf"; Url = "https://huggingface.co/city96/FLUX.1-schnell-gguf/resolve/main/flux1-schnell-Q4_K_S.gguf" },
    @{ Name = "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"; Url = "https://huggingface.co/RunDiffusion/Juggernaut-XL-v9/resolve/main/Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors" },
    # Qwen-Image 2.1 Turbo + Qwen3-VL metin kodlayıcı + VAE (~9.8 GB).
    # Temel (Turbo olmayan) diffusion modeli istenirse:
    #   https://huggingface.co/off-grid-ai/Qwen-Image-2.1-GGUF/resolve/main/Qwen-Image-2.1-Q4_K_S.gguf
    @{ Name = "Qwen-Image-2.1-Turbo-Q4_K_S.gguf"; Url = "https://huggingface.co/off-grid-ai/Qwen-Image-2.1-Turbo-GGUF/resolve/main/Qwen-Image-2.1-Turbo-Q4_K_S.gguf" },
    @{ Name = "Qwen3VL-8B-Instruct-Q4_K_M.gguf"; Url = "https://huggingface.co/off-grid-ai/Qwen-Image-2.1-Companions-GGUF/resolve/main/Qwen3VL-8B-Instruct-Q4_K_M.gguf" },
    @{ Name = "qwen_image_2.1_vae_bf16.safetensors"; Url = "https://huggingface.co/off-grid-ai/Qwen-Image-2.1-Companions-GGUF/resolve/main/qwen_image_2.1_vae_bf16.safetensors" }
) + $ExtraModels

$total = $Files.Count + 2
$idx = 2
foreach ($f in $Files) {
    $idx++
    $dest = Join-Path $ModelsDir $f.Name
    if (Test-Path $dest) {
        $gb = [math]::Round((Get-Item $dest).Length / 1GB, 2)
        if ($gb -gt 0.05) {
            Log "[$idx/$total] Zaten mevcut ($gb GB): $($f.Name)"
            continue
        }
    }
    Log "[$idx/$total] Indiriliyor: $($f.Name) ..."
    curl.exe -L -C - -sS -o $dest $f.Url
    $gb = [math]::Round((Get-Item $dest).Length / 1GB, 2)
    Log "    Tamamlandi ($gb GB): $($f.Name)"
}

Log "=== TUM GORSEL MODELLERI HAZIR ==="
