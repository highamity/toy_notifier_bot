#!/bin/sh
# QNAP NAS용 변경 감지 배포 스크립트 (docker compose 불필요).
# origin/<branch> 커밋이 바뀐 경우에만 이미지를 다시 빌드하고 컨테이너를 교체한다.
#
# 사용:
#   sh scripts/nas_deploy.sh
#   FORCE=1 sh scripts/nas_deploy.sh      # 커밋이 같아도 재빌드/재시작
set -eu

# ---- 프로젝트 설정 ----------------------------------------------------------
# 스크립트 경로 기준 저장소 루트. stdin(`sh -s`) 실행이면 REPO_DIR을 넘겨주세요.
if [ -z "${REPO_DIR:-}" ]; then
    SCRIPT_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd) || SCRIPT_DIR=""
    if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/../Dockerfile" ]; then
        REPO_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
    else
        REPO_DIR=$(pwd)
    fi
fi
BRANCH=${BRANCH:-main}

IMAGE=${IMAGE:-toy-notifier-bot}
CONTAINER=${CONTAINER:-toy-notifier-bot}

# 기존 컨테이너와 반드시 동일한 호스트 데이터 디렉터리 (DB 유지)
DATA_DIR=${DATA_DIR:-/share/Container/toy_bot_data}
DATA_MOUNT=${DATA_MOUNT:-/data}

ENV_FILE=${ENV_FILE:-$REPO_DIR/.env}
LOG_FILE=${LOG_FILE:-$REPO_DIR/deploy.log}

# 이미지에 들어가는 파일 목록 (Dockerfile의 COPY 대상과 일치)
IMAGE_PATHS=${IMAGE_PATHS:-Dockerfile requirements.txt bot.py crawler.py storage.py}

EXTRA_RUN_ARGS=${EXTRA_RUN_ARGS:-}
# ----------------------------------------------------------------------------

cd "$REPO_DIR"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

# QNAP Container Station의 docker는 비대화형 셸의 PATH에 없는 경우가 많다.
if ! command -v docker >/dev/null 2>&1; then
    for bin_dir in /share/*/.qpkg/container-station/bin; do
        if [ -x "$bin_dir/docker" ]; then
            PATH="$bin_dir:$PATH"
            export PATH
            break
        fi
    done
fi
if ! command -v docker >/dev/null 2>&1; then
    log "ERROR: docker 실행 파일을 찾을 수 없습니다."
    exit 1
fi

# QNAP에서 기본 docker 설정 경로가 읽기 불가한 경우가 있어 경고를 피한다.
if [ -z "${DOCKER_CONFIG:-}" ]; then
    DOCKER_CONFIG=${TMPDIR:-/tmp}/docker-config-${USER:-user}
    export DOCKER_CONFIG
    mkdir -p "$DOCKER_CONFIG"
fi

# cron과 수동 실행이 겹치지 않게 막는다. (flock이 없는 환경이면 그냥 진행)
if command -v flock >/dev/null 2>&1; then
    exec 9>"$REPO_DIR/.deploy.lock"
    if ! flock -n 9; then
        log "다른 배포가 실행 중입니다. 건너뜁니다."
        exit 0
    fi
fi

if ! command -v git >/dev/null 2>&1; then
    log "ERROR: git을 찾을 수 없습니다."
    exit 1
fi

REMOTE=$(git ls-remote origin "$BRANCH" | awk 'NR==1 {print $1}')
if [ -z "$REMOTE" ]; then
    log "ERROR: origin/$BRANCH 커밋을 가져오지 못했습니다."
    exit 1
fi

LOCAL=$(git rev-parse HEAD)

# 변경이 없으면 네트워크 조회 1회로 종료 (부하 최소화)
if [ "$REMOTE" = "$LOCAL" ] && [ "${FORCE:-0}" != "1" ]; then
    exit 0
fi

log "업데이트 발견: $(echo "$LOCAL" | cut -c1-7) -> $(echo "$REMOTE" | cut -c1-7)"

if ! git fetch --quiet origin "$BRANCH"; then
    log "ERROR: git fetch 실패"
    exit 1
fi

if ! git merge --ff-only "origin/$BRANCH"; then
    log "ERROR: git merge 실패 (NAS 저장소에 로컬 변경이 있는지 확인하세요)"
    exit 1
fi

# 이미지에 들어가는 파일이 안 바뀌었다면(문서만 변경 등) 재빌드/재시작을 생략한다.
if [ "${FORCE:-0}" != "1" ] && \
    git diff --quiet "$LOCAL" HEAD -- $IMAGE_PATHS; then
    log "코드 변경 없음: $(git rev-parse --short HEAD) (재빌드 생략)"
    exit 0
fi

if [ ! -f "$ENV_FILE" ]; then
    log "ERROR: $ENV_FILE 이 없습니다. 비밀값을 담은 .env를 먼저 만들어 주세요."
    exit 1
fi
if [ -n "$DATA_DIR" ]; then
    mkdir -p "$DATA_DIR"
fi

log "이미지 빌드 시작"
if ! docker build -t "$IMAGE" .; then
    log "ERROR: 이미지 빌드 실패 (기존 컨테이너는 그대로 동작 중)"
    exit 1
fi

# 기존 컨테이너를 내리고 같은 이름/볼륨으로 다시 올린다. 데이터는 볼륨에 있어 유지된다.
if docker inspect "$CONTAINER" >/dev/null 2>&1; then
    if ! docker rm -f "$CONTAINER" >/dev/null; then
        log "ERROR: 기존 컨테이너 제거 실패"
        exit 1
    fi
fi

# EXTRA_RUN_ARGS는 의도적으로 단어 분할한다("-p 8080:8080" 같은 여러 인자).
set -- -d --name "$CONTAINER" --restart unless-stopped --env-file "$ENV_FILE"
if [ -n "$DATA_DIR" ]; then
    set -- "$@" -v "$DATA_DIR:$DATA_MOUNT"
fi
if [ -n "$EXTRA_RUN_ARGS" ]; then
    # shellcheck disable=SC2086
    set -- "$@" $EXTRA_RUN_ARGS
fi
set -- "$@" "$IMAGE"

if ! docker run "$@" >/dev/null; then
    log "ERROR: 컨테이너 시작 실패"
    exit 1
fi

sleep 5
if [ -z "$(docker ps -q -f "name=^${CONTAINER}$")" ]; then
    log "ERROR: 컨테이너가 실행 중이 아닙니다. docker logs $CONTAINER 를 확인하세요."
    exit 1
fi

log "배포 완료: $(git rev-parse --short HEAD)"
