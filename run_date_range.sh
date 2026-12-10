#!/usr/bin/env bash

# ==============================================================================
# Telegram Scraping Date Range Runner Script
# 특정 일자 구간(시작일 ~ 종료일) 동안 telegram_scrap_run.py를 순차 실행하는 스크립트
# ==============================================================================

# 스크립트 파일이 위치한 디렉토리로 이동
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Python 실행 파일 감지 (가상환경 우선)
if [ -f "$SCRIPT_DIR/.venv/bin/python" ]; then
    PYTHON_EXEC="$SCRIPT_DIR/.venv/bin/python"
elif [ -f "$SCRIPT_DIR/venv/bin/python" ]; then
    PYTHON_EXEC="$SCRIPT_DIR/venv/bin/python"
elif command -v python3 &>/dev/null; then
    PYTHON_EXEC="python3"
elif command -v python &>/dev/null; then
    PYTHON_EXEC="python"
else
    echo "❌ Python 실행 파일을 찾을 수 없습니다." >&2
    exit 1
fi

# 사용법 안내 함수
usage() {
    echo "사용법: $0 <시작일자> <종료일자> [-c 채널...] [추가옵션...]"
    echo "       $0 --list-channels"
    echo ""
    echo "설명:"
    echo "  지정한 시작일자부터 종료일자까지 1일씩 증가시키며 telegram_scrap_run.py를 실행합니다."
    echo ""
    echo "인자:"
    echo "  시작일자        수집 시작 일자 (형식: YYYYMMDD 또는 YYYY-MM-DD, 예: 20260901)"
    echo "  종료일자        수집 종료 일자 (형식: YYYYMMDD 또는 YYYY-MM-DD, 예: 20260918)"
    echo ""
    echo "옵션:"
    echo "  -c, --channel, --channels 채널..."
    echo "                  지정한 채널만 수집 (기본값: 전체 채널)"
    echo "                  공백 또는 쉼표로 여러 개 지정, 옵션을 반복해도 됩니다."
    echo "  -l, --list-channels"
    echo "                  수집 가능한 채널 목록을 출력하고 종료"
    echo "  추가옵션        telegram_scrap_run.py에 그대로 전달할 옵션 (예: --no-upload-gcs)"
    echo ""
    echo "예시:"
    echo "  $0 20260901 20260905"
    echo "  $0 2026-09-01 2026-09-05 --no-upload-gcs"
    echo "  $0 20260901 20260905 -c growth_semi"
    echo "  $0 20260901 20260905 -c growth_semi ahnttena --no-upload-gcs"
    echo "  $0 20260901 20260905 --channels=growth_semi,ahnttena"
}

# 수집 가능한 채널 목록 (telegram_scrap_run.py 의 CHANNEL_URLS)
list_channels() {
    "$PYTHON_EXEC" -c "import telegram_scrap_run as t; print('\n'.join(t.CHANNEL_URLS))"
}

# 도움말 출력
if [ "$1" == "-h" ] || [ "$1" == "--help" ]; then
    usage
    exit 0
fi

# 채널 목록 출력
if [ "$1" == "-l" ] || [ "$1" == "--list-channels" ]; then
    list_channels
    exit $?
fi

# 인자 개수 확인
if [ "$#" -lt 2 ]; then
    echo "❌ 오류: 시작일자와 종료일자를 입력해야 합니다." >&2
    echo ""
    usage
    exit 1
fi

START_INPUT="$1"
END_INPUT="$2"
shift 2 # 앞의 2개 인자 제거, 나머지는 채널 옵션과 python 스크립트에 전달할 옵션

# 채널 옵션(-c/--channel/--channels)은 모아서 --channels 로 한 번에 넘기고, 나머지 옵션은 그대로 전달
CHANNELS=()
EXTRA_ARGS=()
add_channels() {
    local value item
    for value in "$@"; do
        IFS=',' read -ra items <<< "$value"
        for item in "${items[@]}"; do
            [ -n "$item" ] && CHANNELS+=("$item")
        done
    done
}
while [ "$#" -gt 0 ]; do
    case "$1" in
        -c|--channel|--channels)
            shift
            if [ "$#" -eq 0 ] || [[ "$1" == -* ]]; then
                echo "❌ 오류: 채널 옵션 뒤에 채널 이름을 입력해야 합니다." >&2
                exit 1
            fi
            # 다음 옵션(-로 시작)이 나올 때까지 채널 이름으로 간주
            while [ "$#" -gt 0 ] && [[ "$1" != -* ]]; do
                add_channels "$1"
                shift
            done
            ;;
        --channel=*|--channels=*)
            add_channels "${1#*=}"
            shift
            ;;
        *)
            EXTRA_ARGS+=("$1")
            shift
            ;;
    esac
done

# 지정 채널 유효성 검사 (일자마다 같은 오류로 실패하지 않도록 미리 확인)
if [ "${#CHANNELS[@]}" -gt 0 ]; then
    if ! AVAILABLE_CHANNELS=$(list_channels); then
        echo "❌ 채널 목록을 읽지 못했습니다." >&2
        exit 1
    fi
    for ch in "${CHANNELS[@]}"; do
        if ! grep -qxF -- "$ch" <<< "$AVAILABLE_CHANNELS"; then
            echo "❌ 수집 대상이 아닌 채널입니다: $ch" >&2
            echo "   가능한 채널: $(echo $AVAILABLE_CHANNELS)" >&2
            exit 1
        fi
    done
    EXTRA_ARGS=(--channels "${CHANNELS[@]}" "${EXTRA_ARGS[@]}")
fi
set -- "${EXTRA_ARGS[@]}"

# 날짜 포맷 정리 (하이픈 제거: 2026-09-01 -> 20260901)
START_DATE=$(echo "$START_INPUT" | tr -d '-')
END_DATE=$(echo "$END_INPUT" | tr -d '-')

# 날짜 유효성 검사 (8자리 숫자 확인 및 date 명령어로 유효성 검증)
if ! [[ "$START_DATE" =~ ^[0-9]{8}$ ]] || ! date -d "$START_DATE" +%Y%m%d &>/dev/null; then
    echo "❌ 유효하지 않은 시작일자입니다: $START_INPUT (YYYYMMDD 형식 필요)" >&2
    exit 1
fi

if ! [[ "$END_DATE" =~ ^[0-9]{8}$ ]] || ! date -d "$END_DATE" +%Y%m%d &>/dev/null; then
    echo "❌ 유효하지 않은 종료일자입니다: $END_INPUT (YYYYMMDD 형식 필요)" >&2
    exit 1
fi

if [ "$START_DATE" -gt "$END_DATE" ]; then
    echo "❌ 시작일자($START_DATE)가 종료일자($END_DATE)보다 미래일 수 없습니다." >&2
    exit 1
fi

echo "=========================================================="
echo "🚀 텔레그램 스크랩 일자 구간 실행 시작"
echo "  - 시작일자 : $START_DATE"
echo "  - 종료일자 : $END_DATE"
echo "  - Python   : $PYTHON_EXEC"
if [ "${#CHANNELS[@]}" -gt 0 ]; then
    echo "  - 채널     : ${CHANNELS[*]}"
else
    echo "  - 채널     : 전체"
fi
if [ -n "$*" ]; then
    echo "  - 추가옵션 : $*"
fi
echo "=========================================================="

CURRENT_DATE="$START_DATE"
SUCCESS_COUNT=0
FAIL_COUNT=0

# 일자별 반복 실행
while [ "$CURRENT_DATE" -le "$END_DATE" ]; do
    echo ""
    echo "----------------------------------------------------------"
    echo "📅 [일자: $CURRENT_DATE] 스크랩 작업 시작..."
    echo "----------------------------------------------------------"

    # Python 스크립트 실행
    if "$PYTHON_EXEC" "$SCRIPT_DIR/telegram_scrap_run.py" --date "$CURRENT_DATE" "$@"; then
        echo "✅ [일자: $CURRENT_DATE] 작업 완료"
        ((SUCCESS_COUNT++))
    else
        echo "⚠️ [일자: $CURRENT_DATE] 작업 실패" >&2
        ((FAIL_COUNT++))
    fi

    # 다음 날짜로 이동 (GNU date)
    CURRENT_DATE=$(date -d "$CURRENT_DATE + 1 day" +%Y%m%d)

    # 연속 실행 간 1초 대기 (종료일 이후에는 대기 생략)
    if [ "$CURRENT_DATE" -le "$END_DATE" ]; then
        sleep 1
    fi
done

echo ""
echo "=========================================================="
echo "🎉 전체 일자 구간 작업이 완료되었습니다."
echo "  - 성공 일수: $SUCCESS_COUNT"
echo "  - 실패 일수: $FAIL_COUNT"
echo "=========================================================="
