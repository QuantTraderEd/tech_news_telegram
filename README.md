# tech_news_telegram

텔레그램 투자·기술 채널의 게시글을 UTC 일자 단위로 수집해 JSON 파일로 저장하고 GCS에 올린다.
Cloud Run 작업으로 하루 4회(평일은 5회) 자동 실행하며, 수집한 파일은 `tech_news_search`가 GCS에서 읽어 색인한다.

## 동작 개요

1. 텔레그램에 한 번 연결하고, 채널마다 채널 정보를 한 번 조회한다.
2. 채널·일자마다 그 일자(UTC 00:00~24:00)의 글을 전부 읽는다. 자정에 걸친 앨범을 놓치지 않도록 앞뒤 60초를 더 읽는다.
3. 앨범(사진 여러 장짜리 글)은 `grouped_id`로 묶어 항목 하나로 합친다.
4. `data/{YYYYMMDD}/telegram_{채널}_{YYYYMMDD}.json`에 저장하고 수집 버킷의 `news_data/{YYYYMMDD}/` 아래에 올린다.
5. 4번에서 저장하기 전에 같은 파일의 이전 판을 읽어, `id`와 `text`가 같은 글의 요약을 옮겨 붙인다.
6. 모든 수집이 끝나고 텔레그램 연결을 끊은 뒤, 긴 글을 Gemini로 세 줄 요약하고 요약이 생긴 파일만 다시 저장·업로드한다(아래 "긴 게시글 요약").

일자 파일은 매번 그 일자의 글을 전부 다시 읽어 덮어쓴다. 실패한 채널·일자는 저장하지 않으므로 기존 파일이 그대로 남는다. 글이 없는 일자는 파일을 만들지 않는다.

수집 채널 목록은 `telegram_scrap_run.py`의 `CHANNEL_URLS`에 있다.

## 수집 JSON 형식

파일 하나는 항목 리스트이며 최신 글이 먼저 온다.

```json
{
  "id": 9109,
  "date": "2026-12-01T23:30:09+00:00",
  "text": "GPU 렌탈 가격 상승 분석\n\nhttps://blog.naver.com/...",
  "views": 1410,
  "forwards": 37,
  "url": "https://t.me/Badonions/9109",
  "has_media": true,
  "media_type": "web link",
  "message_ids": [9109],
  "photo_urls": [],
  "summary": "* 첫째 요점\n* 둘째 요점\n* 셋째 요점"
}
```

| 필드 | 내용 |
| --- | --- |
| `id`, `date`, `url` | 앨범이면 가장 작은 ID 메시지의 값 |
| `text` | 본문이 있는 메시지의 본문을 ID 순으로 빈 줄을 두고 이은 값. 장문 글은 블록을 푼 값(아래 참고) |
| `views`, `forwards` | 앨범 안의 최댓값 |
| `media_type` | `web link`, `photo`, `video`, `document`, `other media` 중 하나. 미디어가 없으면 `null`. 장문 글은 사진이 있으면 `photo` |
| `message_ids` | 합쳐진 메시지 ID 전체(오름차순) |
| `photo_urls` | 사진 이미지 주소. 지금은 수집을 꺼 두어 항상 빈 리스트 |
| `summary` | 긴 글의 한국어 세 줄 요약(`- `로 시작하는 세 줄을 줄바꿈으로 이은 문자열). 요약이 없으면 `null`(기준 미만, 재게시분, 아직 요약하지 못함). 모든 항목에 있다. 요약 기능 전에 만든 파일에는 키가 없다 |

형식을 바꿀 때는 후속 소비자인 `tech_news_search`도 함께 확인한다.

### 장문 글(rich_message)

텔레그램의 새 장문 글 형식으로 올린 글은 메시지의 본문(`message`)과 미디어(`media`)가 비어 있고, 내용 전체가 `rich_message`에 제목·문단·목록·표·사진 블록으로 들어 있다. t.me 웹 페이지도 이 형식을 보여 주지 못해 "Please open Telegram to view this post"만 나온다(예: `aethersemiconductor/27704`). 수집기는 블록을 위에서부터 풀어 `text`로 쓴다(`src/rich_message.py`).

- 블록 사이는 빈 줄 하나로 띄우고, 글자 꾸밈과 숨은 링크 주소는 버린다.
- 목록은 항목마다 `- ` 또는 `1. `을 붙인 한 줄, 표는 칸을 ` | `로 이은 한 줄이다. 사진은 설명이 있을 때만 그 글을 남긴다.
- 사진은 공개 페이지에 나오지 않아 사진 주소 수집 대상에서 빠진다.

2026-12-15 이전 수집분에서는 이런 글이 본문과 미디어가 모두 빈 항목(`text: ""`, `has_media: false`)으로 저장됐다. 다시 수집해야 채워진다.

## 설치

Python 3.14를 사용한다.

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

GCS 업로드에는 Google Cloud 기본 인증(서버의 서비스 계정 또는 `gcloud auth application-default login`)이 필요하다.

## 접속 설정

실행 방식에 따라 텔레그램 접속 정보를 다르게 읽는다(`src/telegram_session.py`).

| 실행 방식 | API ID·해시 | 세션 |
| --- | --- | --- |
| 서버 수동 실행 | `config.json` | 세션 파일 `my_session.session`. 인증되지 않았으면 터미널에서 인증 코드를 입력받는다 |
| Cloud Run 배치 | 환경 변수 `TELE_API_ID`, `TELE_API_HASH` | 환경 변수 `TELE_SESSION`(세션 문자열). 입력을 기다리지 않는다 |

환경 변수가 있으면 `config.json`보다 우선한다. 서버용 `config.json`은 다음 형식이며 저장소에 올리지 않는다.

```json
{
  "tele_api_id": "12345678",
  "tele_api_hash": "...",
  "tele_pn": "+82...",
  "gemini_api_key": "..."
}
```

`gemini_api_key`는 긴 게시글 요약용 Gemini API 키다(아래 "긴 게시글 요약"). 환경 변수 `GEMINI_API_KEY`가 있으면 그 값을 쓴다.

`config.json`, `*.session`, 세션 문자열은 계정 전체에 접근할 수 있는 값이다. 저장소, 이미지, 로그에 남기지 않는다.

## 수동 실행

```bash
python telegram_scrap_run.py                        # UTC 오늘 하루
python telegram_scrap_run.py --date 20261205        # 지정 일자 (위치 인자 20261205 도 가능)
python telegram_scrap_run.py --recent-days 2        # UTC 어제와 오늘
python telegram_scrap_run.py --date 20261203 --no-upload-gcs
python telegram_scrap_run.py --date 20261205 --channels growth_semi bumgore
```

| 옵션 | 내용 |
| --- | --- |
| `--date`, `-d`, 위치 인자 | 수집할 일자(YYYYMMDD). 기본값은 UTC 오늘 |
| `--recent-days N` | UTC 오늘부터 과거로 N일. `--date`와 함께 쓸 수 없다 |
| `--upload-gcs` / `--no-upload-gcs` | GCS 업로드 여부. 기본값은 업로드 |
| `--photo-urls` / `--no-photo-urls` | 사진 주소 수집 여부. 기본값은 끔 |
| `--channels CHANNEL ...` | 지정한 채널만 수집 |
| `--include-reposts` | 일회성. 채널별 수집 시작일과 재게시분 제외를 무시한다. `--channels` 필수 |
| `--summary` / `--no-summary` | 긴 게시글 Gemini 요약 여부. 기본값은 요약. 꺼도 기존 요약은 이어 붙인다 |
| `--summary-time-limit SECONDS` | 실행당 요약 시간 한도. 기본값은 420초 |

긴 기간은 `run_date_range.sh`로 하루씩 실행한다. 뒤에 붙인 옵션은 그대로 전달된다.

```bash
./run_date_range.sh 20260901 20260905
./run_date_range.sh 2026-09-01 2026-09-05 --no-upload-gcs
```

긴 구간을 다시 받으면 일자마다 요약에 최대 420초를 더 쓸 수 있다. 요약이 필요 없으면 `--no-summary`를 붙인다.

UTC 기준이므로 한국 시간으로는 09:00에 일자가 바뀐다.

### 종료 코드

- `0`: 모든 채널·일자를 처리했다(글 없음, 수집 시작일 전이라 건너뜀 포함). 또는 다른 배치 실행이 수집 중이라 건너뛰었다.
- `1`: 실패한 채널·일자가 있거나, 인자·설정·인증 오류로 수집을 시작하지 못했다.

## 주의: aethersemiconductor 재게시분

`aethersemiconductor` 채널은 2026-11-05~06에 옛 채널의 글 약 2.6만 건(ID 3~26656)이 새 채널로 재게시되어 게시일이 모두 11/5·11/6으로 찍혀 있다. 그래서 다음 두 설정을 둔다.

- `REPOST_MAX_IDS`: ID 26656 이하 메시지는 수집하지 않는다.
- `CHANNEL_START_DATES`: 20261107 전 일자는 건너뛴다.

`20261106` 일자 파일에는 재게시분이 들어 있고 `tech_news_search`가 이 파일에서 원래 게시일을 복원한다. 기본 옵션으로 다시 수집하면 재게시분이 빠진 채 덮어써지므로, 이 파일을 다시 받아야 할 때는 반드시 다음처럼 실행한다.

```bash
python telegram_scrap_run.py --date 20261106 --channels aethersemiconductor --include-reposts
```

## 긴 게시글 요약

URL을 지우고 연속 공백을 한 칸으로 줄인 본문이 700자 이상인 글을 Gemini(`gemini-3.5-flash-lite`)로 한국어 세 줄 요약해 `summary`에 넣는다. `aethersemiconductor` 재게시분(`REPOST_MAX_IDS` 이하 ID)은 요약하지 않는다.

- **이어 붙이기**: 파일을 덮어쓰기 전에 같은 파일의 이전 판을 읽어, `id`와 `text`가 같은 글의 요약을 옮긴다. GCS 업로드가 켜져 있으면 GCS의 이전 판을, 꺼져 있으면 로컬 파일을 읽는다. 그래서 같은 글을 실행마다 다시 요약하지 않고, 글이 수정되면 다시 요약한다. GCS에서 이전 판을 읽지 못하면 그 채널·일자는 실패로 처리하고 저장하지 않는다.
- **요약 단계**: 모든 수집이 끝나고 텔레그램 연결을 끊은 뒤, 요약이 없는 대상 글을 최근 일자, 최신 글부터 실행당 420초 안에서 요약한다. 다 못 한 글은 `null`로 남겨 다음 실행에서 요약한다.
- **실패**: 요약에 실패해도 `null`로 두고 다음 실행에서 다시 시도한다. API 키가 없거나 인증 오류, 한도 소진처럼 Gemini를 쓸 수 없으면 그 실행의 남은 요약을 멈춘다(중단). 요약 결과는 종료 코드에 영향을 주지 않는다.
- **API 키**: 환경 변수 `GEMINI_API_KEY`, 없으면 `config.json`의 `gemini_api_key`. 값은 Secret Manager의 `gemini-api-key`와 같다. Cloud Run 배치는 이 비밀을 환경 변수로 받는다. 요약할 글이 있을 때만 키를 읽는다.
- **실행 로그**: 수집 요약 다음에 `📝 요약 집계: 대상 N건 중 재사용 · 새로 요약 · 보류 · 실패, Gemini 호출 M회`를 남긴다.

로컬 파일에 요약 단계만 시험하려면 다음처럼 실행한다. 텔레그램과 GCS에 접속하지 않고 입력 파일은 바꾸지 않는다.

```bash
python -m src.telegram_post_summary data/2026092*/telegram_*.json --output data/summary_try   # 결과를 출력 폴더에 씀
python -m src.telegram_post_summary data/2026092*/telegram_*.json --dry-run                   # 채널별 요약 대상 수만
```

출력 폴더에 같은 이름의 파일이 있으면 그 파일을, 없으면 입력 파일 자신을 이전 판으로 보고 요약을 이어 붙인다. `--summary-time-limit`으로 시간 한도를 바꿀 수 있다.

### 과거 수집분 요약 보완

배치는 오늘·어제 파일만 다시 쓰므로, 그 전 일자 파일의 요약은 보완 도구로 붙인다. GCS 접근 권한(기본 인증)과 Gemini 키가 있는 곳(GCP VM)에서 실행한다.

```bash
python -m src.summary_backfill --dry-run          # 일자별 요약 대상과 예상 호출 수만 (Gemini 안 부름, GCS에 안 씀)
python -m src.summary_backfill                    # UTC 그저께부터 거꾸로 20일
python -m src.summary_backfill --date 20261201    # 한 일자만 (UTC 그저께 이전만 가능)
```

- 요약 대상인데 요약이 없는 글만 요약하고 `summary` 말고는 바꾸지 않는다. 요약이 생긴 파일만 올린다.
- 읽은 세대일 때만 덮어쓴다. 그사이 다른 곳에서 다시 쓴 파일은 올리지 않는다.
- 올리기 전 원본과 올릴 판을 `data/summary_backfill/{UTC 실행 시각}/before/`, `after/`에 쓴다(`--backup-dir`로 바꿈).
- 실행 전체 시간 한도는 `--time-limit`(기본 3600초)이다. 중단이나 시간 한도로 남은 글은 다시 실행하면 이어서 요약한다.

## Cloud Run 배치

| 항목 | 내용 |
| --- | --- |
| 실행 형태 | Cloud Run 작업. Cloud Scheduler가 정해진 시각에 실행한다 |
| 실행 인자 | `--recent-days 2` (UTC 어제와 오늘) |
| 실행 시각 | 하루 4회, 평일에는 장 시작 전에 1회 더 |
| 실행 계정 | 작업 전용 서비스 계정. 수집 버킷 쓰기와 비밀 읽기 권한만 가진다 |
| 비밀 | API ID·해시, 세션 문자열, Mattermost 웹훅 주소, Gemini API 키를 Secret Manager에 두고 실행할 때 환경 변수로 넣는다 |

환경 변수 `TELE_SESSION`이 있으면 배치 실행으로 보고 다음을 더 한다.

- **실행 잠금**: 수집 전에 수집 버킷의 `batch_state/` 아래 잠금 객체를 얻는다. 같은 세션을 두 곳에서 동시에 쓰면 텔레그램이 세션을 무효로 만들 수 있어서다. 다른 실행이 쥐고 있으면 수집하지 않고 0으로 끝난다. 30분 넘게 남은 잠금은 비정상 종료로 보고 이어받는다(`src/run_lock.py`).
- **Mattermost 알림**: 수집 실패, 복구, 비정상 종료, 10시간 넘는 실행 공백을 알린다. 긴 게시글 요약은 중단될 때와 다시 될 때 한 번씩만 알린다. 성공한 실행은 알리지 않는다. Mattermost 서버는 평일 낮에만 켜져 있으므로, 보내지 못한 알림은 수집 버킷의 `batch_state/` 아래 상태 파일에 보관했다가 다음 실행에서 보낸다(`src/notifier.py`).

서버 수동 실행(세션 파일 사용)은 잠금과 알림을 쓰지 않는다.

## 프로젝트 구조

```
telegram_scrap_run.py      수집 진입점 (수동 실행과 배치 실행)
run_date_range.sh          일자 구간을 하루씩 수집
scripts/create_session.sh  배치 전용 세션 문자열 생성 (일회성)
src/
  telegram_session.py      접속 설정 읽기, 클라이언트 생성·연결
  album_merge.py           앨범 병합과 미디어 분류
  rich_message.py          장문 글(rich_message) 블록을 본문으로 풀기
  tme_photo.py             공개 임베드 페이지(t.me)에서 사진 주소 수집
  gcs_upload_json.py       GCS 업로드
  gcs_download_json.py     GCS 다운로드, 수집 파일 이전 판 읽기
  gemini_summarizer.py     Gemini 세 줄 요약 호출 (재시도, 시간 한도, 중단)
  telegram_post_summary.py 요약 대상 판정, 이전 요약 이어 붙이기, 요약 단계, 로컬 시험 도구
  run_lock.py              GCS 실행 잠금
  notifier.py              Mattermost 알림과 보관
  create_session.py        세션 문자열 생성
tests/                     단위 테스트 (네트워크·GCS·텔레그램 접속 없음)
ruff.toml                  Python 린트 설정 (ruff, py314)
Dockerfile, cloudbuild.yml Cloud Run 이미지와 빌드·배포
```

## 테스트·린트

```bash
.venv/bin/python -m pytest -q
ruff check --no-cache --select E,F,I,W --ignore E501 --line-length 120 --target-version py314 .
```

테스트는 텔레그램, GCS, Gemini, 네트워크에 접속하지 않는다. GCS는 `tests/fake_gcs.py`의 대역을, Gemini는 가짜 클라이언트를, 사진 주소 수집은 `tests/fixtures/`의 HTML을 쓴다. 린트는 `tech_news_search`와 같은 `ruff`(`0.11.11`, `ruff.toml`) 기준을 쓰며, Cloud Build의 `Test` 단계에서 린트와 단위 테스트를 함께 검사한다.

## 사진 주소 수집을 꺼 둔 이유

공개 페이지(t.me)의 사진 주소는 CDN 임시 토큰이라 하루 안에 만료되고, 수집 시간의 대부분을 차지한다. 사진 파일 자체를 GCS에 보관하는 방식으로 바꾸기 전까지 기본값을 꺼 둔다(`COLLECT_PHOTO_URLS_DEFAULT = False`). 꺼 두어도 앨범 병합은 하며 `photo_urls`는 빈 리스트다.

## 문서

계획서와 절차서는 `doc/`에 있으며 저장소에는 올리지 않는다.

- `DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md`: 긴 게시글 3줄 요약
- `DEV_PLAN_PYTHON_314_UPGRADE_20261212.md`: Python 3.14 업그레이드 및 `ruff` 린트 적용
- `DEV_PLAN_CLOUD_RUN_BATCH_20261208.md`: Cloud Run 정기 배치
- `GUIDE_MATTERMOST_ALERT_SETUP_20261208.md`: Mattermost 알림 설정 절차
- `DEV_PLAN_ALBUM_MERGE_PHOTO_URLS_20261206.md`: 앨범 병합과 사진 주소
- `DEV_PLAN_TELEGRAM_PHOTO_FILE_ARCHIVE_20261207.md`: 사진 파일 보관
