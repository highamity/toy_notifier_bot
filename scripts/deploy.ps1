# 로컬(Windows)에서 NAS 배포 스크립트를 실행한다.
# PowerShell 인용 문제를 피하려고 파일을 ssh의 stdin으로 넘긴다.
#
# 사용 예:
#   .\scripts\deploy.ps1            # 변경이 있을 때만 배포
#   .\scripts\deploy.ps1 -Force     # 같은 커밋이어도 재빌드/재시작
param(
    [switch]$Force,
    [string]$Target = "nas"
)

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "nas_deploy.sh"
if (-not (Test-Path -LiteralPath $script)) {
    throw "스크립트를 찾을 수 없습니다: $script"
}

$full = (Resolve-Path -LiteralPath $script).Path
# stdin으로 넘기면 $0이 스크립트 경로가 아니므로 저장소 위치를 명시한다.
$remote = if ($Force) {
    'REPO_DIR=$HOME/toy_notifier_bot FORCE=1 sh -s'
} else {
    'REPO_DIR=$HOME/toy_notifier_bot sh -s'
}
$inner = 'type "{0}" | ssh {1} {2}' -f $full, $Target, $remote

& cmd.exe /c $inner
exit $LASTEXITCODE
