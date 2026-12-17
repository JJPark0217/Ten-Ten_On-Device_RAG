# 서버 설치 파일(Windows x64)의 본체. install.cmd, download.cmd, start.cmd, show-connection.cmd가 이 파일을 부른다.
# 안내: deploy\server\INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
#
# 하는 일: Python 3.11~3.14(venv 포함)를 찾고(3.10 이하·3.15 이상은 쓰지 않음: 패키지 잠금 파일이 판마다 따로 있고
# 설치 도우미가 .venv의 판에 맞는 deploy\server\locks\windows-amd64-py3XX.txt를 고른다), 없으면 멈추지 않고 [R] 다시 확인 / [D] 내려받기 / [Q] 끝내기를 고르게 한다.
# 찾으면 python -m ondevice_rag.install server-<모드>로 넘긴다(나머지는 모두 Python 쪽: ondevice_rag/install/server.py).
# [D]로 받는 Python은 python-build-standalone 3.11.18이다. 주소·SHA-256·크기는 deploy/install-manifest.json의
# python.assets.windows-amd64와 같아야 한다(dev/tests/install/test_install_scripts.py가 맞춰 본다).
# 이 파일은 UTF-8(BOM 있음)로 둔다. Windows PowerShell 5.1은 BOM이 없으면 한글을 깨뜨린다.
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('install', 'download', 'start', 'show-connection')]
    [string]$Mode,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
Set-Location -LiteralPath $Root
$env:PYTHONUTF8 = '1'
$AutoYes = $Rest -contains '--yes'
$OriginalPath = $env:Path

$PyUrl = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz'
$PySha = 'd43c7fd5ee3382cc92cdc4f7de18d075f9d8354565a7d47b2ca8d83ae0750e0d'
$PyDownload = 49086960
$PyUnpacked = 156979200

function ConvertFrom-Utf8Hex([string]$Hex) {
    # Python이 경로를 UTF-8 바이트의 16진수로 넘긴다. 파이프의 문자 인코딩(한국어 Windows는 CP949)과 상관없이
    # 한글이 들어간 경로(바탕 화면, 한글 사용자 이름 등)가 깨지지 않게 하려는 것이다.
    $bytes = New-Object byte[] ($Hex.Length / 2)
    for ($i = 0; $i -lt $bytes.Length; $i++) { $bytes[$i] = [Convert]::ToByte($Hex.Substring($i * 2, 2), 16) }
    return [Text.Encoding]::UTF8.GetString($bytes)
}

function Resolve-Python([string]$Exe, [string[]]$Pre) {
    try {
        $code = "import sys, venv, ensurepip; print(sys.executable.encode('utf-8').hex()) if (3, 11) <= sys.version_info[:2] <= (3, 14) else sys.exit(1)"
        $out = & $Exe @Pre -c $code 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) {
            $hex = ([string]($out | Select-Object -Last 1)).Trim()
            if ($hex -match '^([0-9a-f]{2})+$') { return (ConvertFrom-Utf8Hex $hex) }
        }
    } catch { }
    return $null
}

function Find-Python {
    # 설치 직후에도 찾도록 레지스트리의 PATH를 뒤에 덧붙인다(이 창은 설치 전에 열렸을 수 있음).
    # 처음 PATH가 앞에 남으므로 이 창에서 켜 둔 가상 환경·conda의 python을 먼저 찾는다.
    $env:Path = $OriginalPath + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    $bundled = Join-Path $Root '.prereq\python\python.exe'
    if (Test-Path -LiteralPath $bundled) {
        $found = Resolve-Python $bundled @()
        if ($found) { return $found }
    }
    foreach ($name in 'python', 'python3') {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command) {
            $found = Resolve-Python $command.Source @()
            if ($found) { return $found }
        }
    }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($version in '-3.11', '-3.12', '-3.13', '-3.14') {
            $found = Resolve-Python 'py' @($version)
            if ($found) { return $found }
        }
    }
    return $null
}

# 크기 표시는 설치 도우미(ondevice_rag/install/common.py의 fmt_bytes)와 같은 모양이다: GB·MB·KB는 10의 거듭제곱,
# 괄호 안은 쉼표를 넣은 정확한 바이트 수. Windows 언어 설정과 상관없이 같게 찍는다.
function Format-Bytes([long]$Bytes) {
    $inv = [Globalization.CultureInfo]::InvariantCulture
    $exact = $Bytes.ToString('#,0', $inv)
    if ($Bytes -ge 1000000000) { $div = 1e9; $places = 2; $unit = 'GB' }
    elseif ($Bytes -ge 1000000) { $div = 1e6; $places = 1; $unit = 'MB' }
    elseif ($Bytes -ge 1000) { $div = 1e3; $places = 1; $unit = 'KB' }
    else { return ('{0}B ({1}바이트)' -f $Bytes.ToString($inv), $exact) }
    return ('{0}{1} ({2}바이트)' -f (Format-Fixed ([double]$Bytes / $div) $places), $unit, $exact)
}

# 0 이상의 double을 소수 $Places자리 글자로 바꾼다. Python의 '%.2f'처럼 double의 이진값을 정확히 계산해 반올림하고
# 정확히 가운데면 짝수 쪽으로 간다. (.NET Framework의 ToString('0.00')은 15자리로 줄인 뒤 0에서 먼 쪽으로 반올림해
# 1,250,000바이트를 1.3MB로 찍는 등 Python과 다르다.) Format-Bytes에서만 부르며 $Places는 1 이상, $Value는 유한한 0 이상 값이다.
function Format-Fixed([double]$Value, [int]$Places) {
    $big = [System.Numerics.BigInteger]
    $bits = [BitConverter]::DoubleToInt64Bits($Value)
    $exponent = [int](($bits -shr 52) -band 0x7FF)
    $mantissa = $bits -band 0xFFFFFFFFFFFFF
    if ($exponent -eq 0) { $exponent = 1 } else { $mantissa = $mantissa -bor 0x10000000000000 }
    $exponent -= 1075                                               # 값 = mantissa × 2^exponent
    $num = $big::Multiply($big::op_Implicit([long]$mantissa), $big::Pow(10, $Places))
    $den = $big::One
    if ($exponent -ge 0) { $num = $big::Multiply($num, $big::Pow(2, $exponent)) } else { $den = $big::Pow(2, -$exponent) }
    $rem = $big::Zero
    $q = $big::DivRem($num, $den, [ref]$rem)
    $cmp = $big::Multiply($rem, 2).CompareTo($den)
    if ($cmp -gt 0 -or ($cmp -eq 0 -and -not $q.IsEven)) { $q = $big::Add($q, 1) }
    $text = $q.ToString().PadLeft($Places + 1, '0')
    return $text.Substring(0, $text.Length - $Places) + '.' + $text.Substring($text.Length - $Places)
}

function Get-StandalonePython {
    $free = $null
    try { $free = (Get-Item -LiteralPath $Root).PSDrive.Free } catch { }
    if ($null -eq $free) {                                      # 네트워크 경로(\\서버\공유)는 PSDrive가 없다
        try { $free = [long](New-Object -ComObject Scripting.FileSystemObject).GetDrive([IO.Path]::GetPathRoot($Root)).FreeSpace } catch { }
    }
    Write-Host '  받을 항목: Python 3.11.18 (python-build-standalone, 이 폴더의 .prereq\python에 설치)'
    Write-Host ('    받는 크기(압축 파일): ' + (Format-Bytes $PyDownload))
    Write-Host ('    필요한 공간(압축 파일 + 압축 해제): ' + (Format-Bytes ($PyDownload + $PyUnpacked)))
    if ($null -eq $free) { $freeText = '알 수 없음' } else { $freeText = Format-Bytes $free }
    Write-Host ('    남은 공간: ' + $freeText)
    if ($AutoYes) {
        Write-Host '내려받을까요? [y/N] 예 (자동)'
        $answer = 'y'
    } else {
        $answer = Read-Host '내려받을까요? [y/N]'
    }
    if ($answer -notmatch '^(y|yes|예)$') { Write-Host '  받지 않았습니다.'; return }
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $downloads = Join-Path $Root '.prereq\downloads'
    New-Item -ItemType Directory -Force -Path $downloads | Out-Null
    $file = Join-Path $downloads 'python-3.11.18-windows.tar.gz'
    $ProgressPreference = 'SilentlyContinue'
    if (-not (Test-Path -LiteralPath $file) -or (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $PySha.ToUpper()) {
        Write-Host '  받는 중...'
        Invoke-WebRequest -Uri $PyUrl -OutFile $file -UseBasicParsing -UserAgent 'ondevice-rag-installer/1.0'
    }
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $PySha.ToUpper()) {
        Remove-Item -LiteralPath $file -Force
        throw '받은 파일의 해시가 목록과 다릅니다. 지웠습니다. 다시 실행해 보세요.'
    }
    $prereq = Join-Path $Root '.prereq'
    $target = Join-Path $prereq 'python'
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
    & tar.exe -xzf $file -C $prereq
    if ($LASTEXITCODE -ne 0) { throw 'Python 압축을 풀지 못했습니다(tar.exe는 Windows 10 1803 이상에 들어 있음).' }
    Remove-Item -LiteralPath $file -Force
    Write-Host "  [확인] Python 3.11.18을 $target 에 설치했습니다."
}

$python = $null
$triedDownload = $false
while (-not $python) {
    $python = Find-Python
    if ($python) { break }
    Write-Host 'Python 3.11~3.14를 찾지 못했습니다. 3.10 이하와 3.15 이상은 쓰지 않습니다(패키지 잠금 파일이 3.11~3.14용).'
    Write-Host '  설치 방법: python.org에서 Python 3.11~3.14 중 Windows 설치 파일이 있는 판(예: 3.14.x)을 설치하거나(설치 화면에서 "Add python.exe to PATH" 선택),'
    Write-Host '            아래 [D]로 이 폴더 안에 Python 3.11을 받습니다.'
    Write-Host '  [R] 다시 확인 (설치한 뒤 누르면 그대로 이어서 진행)'
    Write-Host '  [D] 지금 내려받기 (인터넷 필요, 받기 전에 용량을 보여 주고 다시 묻습니다)'
    Write-Host '  [Q] 끝내기'
    if ($AutoYes) {
        if ($triedDownload) { exit 1 }
        $triedDownload = $true
        $choice = 'D'
    } else {
        $choice = Read-Host '고르세요 (R/D/Q)'
    }
    if ($choice -match '^[dD]') {
        try { Get-StandalonePython } catch { Write-Host "  [주의] $_" }
    } elseif ($choice -match '^[qQ]') {
        exit 2
    }
}

& $python -m ondevice_rag.install "server-$Mode" @Rest
exit $LASTEXITCODE
