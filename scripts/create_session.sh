#!/usr/bin/env bash

# ==============================================================================
# Cloud Run 배치 전용 텔레그램 세션 생성 스크립트 (일회성)
# src/create_session.py 를 실행해 세션 문자열을 표준 출력으로 내보냅니다.
#
# 사용법 (계정 주인이 서버 터미널에서 직접 실행, 인증 코드 입력 필요):
#   scripts/create_session.sh | gcloud secrets versions add telegram-session --data-file=-
#
# 표준 출력에는 세션 문자열만 나가야 하므로, 이 스크립트의 안내 문구는 모두 표준 오류로 씁니다.
# 자세한 내용: src/create_session.py, doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md
# ==============================================================================

set -euo pipefail

# 프로젝트 루트로 이동 (python -m src.create_session 이 src 패키지를 찾도록)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

# Python 실행 파일 감지 (가상환경 우선)
if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
    PYTHON_EXEC="$PROJECT_DIR/.venv/bin/python"
elif [ -x "$PROJECT_DIR/venv/bin/python" ]; then
    PYTHON_EXEC="$PROJECT_DIR/venv/bin/python"
elif command -v python3 &>/dev/null; then
    PYTHON_EXEC="python3"
elif command -v python &>/dev/null; then
    PYTHON_EXEC="python"
else
    echo "❌ Python 실행 파일을 찾을 수 없습니다." >&2
    exit 1
fi

exec "$PYTHON_EXEC" -m src.create_session "$@"
