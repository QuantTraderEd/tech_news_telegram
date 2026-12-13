# 텔레그램 채널 수집 배치 (Cloud Run 작업 tech-news-telegram)
# doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md "컨테이너 이미지" 참고
#
# 실행에 필요한 값은 모두 환경 변수로 받습니다. (Cloud Run 작업이 Secret Manager 에서 넣어 줌)
#   TELE_API_ID, TELE_API_HASH, TELE_SESSION(세션 문자열), MATTERMOST_WEBHOOK_URL, GEMINI_API_KEY(긴 게시글 요약)
# 이미지에는 config.json, 세션 파일, 수집 데이터를 넣지 않습니다. (.dockerignore)

FROM python:3.14-slim

# 로그를 바로 내보내고(Cloud Logging), 읽기 전용 위치에 .pyc 를 쓰려 하지 않습니다.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 패키지를 먼저 설치해, 코드만 바뀐 빌드에서는 이 층을 다시 쓰도록 합니다.
COPY requirements.txt .
RUN pip install -r requirements.txt

# 실행 계정: root 가 아닌 app 사용자로 실행합니다.
RUN groupadd --system app && useradd --system -g app -m app

# 코드는 root 소유(읽기 전용)로 두고, 수집 파일을 임시로 저장하는 data/ 만 app 이 쓸 수 있게 합니다.
COPY telegram_scrap_run.py .
COPY src/ src/
COPY scripts/ scripts/
COPY tests/ tests/
RUN mkdir -p data && chown app:app data

USER app

# 기본은 배치 설정(UTC 오늘과 어제 2일)입니다.
# 다른 인자로 실행하려면 Cloud Run 작업 실행 시 --args 로 CMD 를 바꿉니다. 예: --args=--date,20261205
ENTRYPOINT ["python", "telegram_scrap_run.py"]
CMD ["--recent-days", "2"]
