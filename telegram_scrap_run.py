"""
텔레그램 채널의 게시글을 UTC 일자 단위로 수집해 JSON 파일로 저장하고 GCS 에 올립니다.

사용 예
    python telegram_scrap_run.py                        # UTC 오늘 하루
    python telegram_scrap_run.py --date 20261205        # 지정 일자 (위치 인자 20261205 도 가능)
    python telegram_scrap_run.py --recent-days 2        # UTC 오늘과 어제 (Cloud Run 정기 배치)
    python telegram_scrap_run.py --date 20261203 --no-upload-gcs
    python telegram_scrap_run.py --date 20261106 --channels aethersemiconductor --include-reposts

텔레그램에는 실행 한 번에 한 번 연결하고, 채널 정보는 채널마다 한 번 조회해 모든 일자에 씁니다.
일자 파일은 그 일자의 글을 전부 다시 읽어 덮어씁니다. 실패한 채널·일자는 저장하지 않으므로 기존 파일이 남습니다.
접속 설정(config.json 또는 환경 변수)은 src/telegram_session.py 를 참고하세요.

배치 실행 (환경 변수 TELE_SESSION 에 세션 문자열이 있을 때, 즉 Cloud Run)
    - 수집 전에 GCS 잠금(batch_state/tech_news_telegram.lock)을 얻습니다. 다른 실행이 쥐고 있으면 수집하지 않고 0 으로 끝냅니다.
    - 끝나면 결과를 Mattermost(MATTERMOST_WEBHOOK_URL)로 알립니다. 보내지 못한 알림은
      batch_state/tech_news_telegram.json 에 보관했다가 다음 실행에서 보냅니다. (src/run_lock.py, src/notifier.py)
    서버의 수동 실행(세션 파일 사용)은 잠금과 알림을 쓰지 않습니다.

종료 코드
    0: 모든 채널·일자를 처리함 (글 없음, 채널별 수집 시작일 전이라 건너뜀 포함), 또는 다른 배치 실행이 수집 중이라 건너뜀
    1: 실패한 채널·일자가 있거나, 인자·설정·인증 오류로 수집을 시작하지 못함
"""
import os
import sys
import json
import socket
import logging
import argparse
import datetime as dt
from dataclasses import dataclass, field

from src.gcs_upload_json import upload_local_file_to_gcs
from src.album_merge import group_messages, filter_groups_by_date, build_entries
from src.tme_photo import fetch_photo_urls
from src.telegram_session import ENV_SESSION, TelegramSetupError, load_config, create_client, connect_client
from src.run_lock import GcsRunLock
from src import notifier

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)


# 수집할 채널 주소
CHANNEL_URLS = [
    "Samsung_Global_AI_SW",
    "samsungpe",    # 삼성 일본 주식
    "ss_global_aerospace",  # 삼성 우주항공
    "s_esthermobility",    # 삼성 자동차/모빌리티
    "merITz_tech",    # 메리츠 Tech
    "growth_semi",
    # "aetherjapanresearch",    # 채널 종료
    "aethersemiconductor",  # 애테르반도체
    "ahnttena",    # 안테나 (안석현테크나들이)
    "bumgore",     # 시장이야기 by 제이슨
    "bornlupin",   # 루팡
    "d_ticker",    # 딘스티커
    "cahier_de_market",    # 카이에 de market
    "kkkontemp",   # KK Kontemporaries
    "one_going",   # 요약하는 고잉
    "Badonions",   # 나쁜양파
    "valjuman",    # 지엘리서치    
]

# 과거 글이 일괄 재게시된 채널: 해당 ID 이하 메시지는 수집에서 제외합니다.
# - aethersemiconductor: 2026-11-05 ~ 11-06 에 (구)채널의 2023.05 ~ 2026.11 글 약 2.6만 건이
#   새 채널로 재업로드되어(ID 3 ~ 26656), 텔레그램 상 게시일이 전부 11/5 · 11/6 으로 찍혀 있습니다.
#   (원래 작성일은 본문 첫 줄의 "🗓 YYYY.MM.DD 원문" / "↪️ ... 에서 전달 · YYYY.MM.DD" 로만 남아 있음)
#   새 채널의 실제 첫 게시글은 ID 26657(채널 이전 공지) 입니다.
REPOST_MAX_IDS = {
    "aethersemiconductor": 26656,
}

# 채널별 수집 시작일(YYYYMMDD): 이 날짜 이전 일자는 해당 채널 수집을 건너뛰어 기존 파일을 보존합니다.
# - aethersemiconductor: 20261106 파일에는 재게시분 8,174건이 들어 있고, tech_news_search 가 이 파일에서
#   원래 게시일을 복원해 색인합니다. 현재 코드(REPOST_MAX_IDS)로 다시 수집하면 재게시분이 빠진 채
#   덮어써지므로, 20261107 부터만 수집합니다.
#   재게시분까지 새 형식(앨범 병합)으로 다시 받으려면 일회성 옵션을 씁니다:
#     python telegram_scrap_run.py --date 20261106 --channels aethersemiconductor --include-reposts
#   (2026-12-07 확인: 이렇게 받은 파일로도 tech_news_search 날짜 복원 결과 6,404건이 기존과 같음)
CHANNEL_START_DATES = {
    "aethersemiconductor": "20261107",
}

# 자정(UTC)에 걸친 앨범을 놓치지 않도록 조회 구간을 앞뒤로 넓히는 여유 시간
QUERY_MARGIN = dt.timedelta(seconds=60)

# 사진 주소(photo_urls) 수집 기본값: 임시로 끕니다. (--photo-urls 로 켤 수 있음)
# - 공개 페이지(t.me)의 사진 주소는 CDN 임시 토큰이라 하루 안에 만료됩니다. (2026-12-07 확인: 12~13시간 지난 주소 56개 중 16개 404)
# - 수집 시간의 대부분을 차지하므로, 사진 파일을 GCS 에 보관하는 방식(doc/DEV_PLAN_TELEGRAM_PHOTO_FILE_ARCHIVE_20261207.md)으로
#   바꾸기 전까지 건너뜁니다. 끈 상태에서도 앨범 병합은 수행하며 photo_urls 는 빈 리스트입니다.
COLLECT_PHOTO_URLS_DEFAULT = False

# 로컬 저장 위치: data/{YYYYMMDD}/telegram_{채널}_{YYYYMMDD}.json
OUTPUT_DIR = os.path.join(PROJECT_DIR, 'data')

# GCS 업로드 위치: gs://{버킷}/{경로}/{YYYYMMDD}/telegram_{채널}_{YYYYMMDD}.json
GCS_BUCKET_NAME = 'gcs-private-pjt-data'
GCS_BASE_PATH = 'news_data'

# 배치 실행의 잠금과 상태 파일 (같은 버킷. 검색 동기화는 news_data/ 만 읽으므로 영향 없음)
LOCK_BLOB_NAME = 'batch_state/tech_news_telegram.lock'
STATE_BLOB_NAME = 'batch_state/tech_news_telegram.json'

# Cloud Run 작업이 넣어 주는 실행 이름과 재시도 번호
ENV_EXECUTION = 'CLOUD_RUN_EXECUTION'
ENV_TASK_ATTEMPT = 'CLOUD_RUN_TASK_ATTEMPT'

DATE_FORMAT = '%Y%m%d'


class UsageError(Exception):
    """잘못된 실행 인자"""


# --- 수집 결과 ---

SAVED = 'saved'      # 저장(업로드 옵션이 켜져 있으면 업로드까지) 성공
EMPTY = 'empty'      # 그 일자에 글이 없음: 파일을 만들지 않음
SKIPPED = 'skipped'  # 채널별 수집 시작일 전이라 건너뜀
FAILED = 'failed'    # 오류: 저장하지 않아 기존 파일이 남음

STATUS_LABELS = {SAVED: '저장', EMPTY: '글 없음', SKIPPED: '건너뜀', FAILED: '실패'}


@dataclass
class ItemResult:
    """채널 하나, 일자 하나의 수집 결과"""
    channel: str
    date: str
    status: str
    posts: int = 0
    error: str = ''


@dataclass
class RunResult:
    """실행 한 번의 수집 결과"""
    dates: list
    items: list = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for item in self.items if item.status == status)

    @property
    def failures(self) -> list:
        return [item for item in self.items if item.status == FAILED]

    @property
    def posts(self) -> int:
        return sum(item.posts for item in self.items if item.status == SAVED)

    @property
    def ok(self) -> bool:
        return not self.failures

    def summary(self) -> str:
        counts = ' · '.join(f"{STATUS_LABELS[status]} {self.count(status)}" for status in STATUS_LABELS)
        return (f"📊 수집 요약: 일자 {len(self.dates)}개({', '.join(self.dates)}), "
                f"채널·일자 {len(self.items)}건 중 {counts}, 게시글 {self.posts}건")


@dataclass
class RunOutcome:
    """실행 한 번의 종료 코드와 내용. 수집을 시작하지 못했으면 result 는 None 이고 error 에 이유가 있습니다."""
    exit_code: int
    result: RunResult = None
    error: str = ''


# --- 일자와 채널 ---

def utc_today(now: dt.datetime = None) -> dt.date:
    """UTC 기준 오늘. 수집 파일은 UTC 일자 단위이고, 한국 시간으로는 09:00 에 일자가 바뀝니다."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.astimezone(dt.timezone.utc).date()


def parse_date(value: str) -> dt.date:
    """YYYYMMDD 문자열을 날짜로 바꿉니다."""
    message = f"날짜 형식이 잘못되었습니다: '{value}'. YYYYMMDD 형식으로 입력해주세요. (예: 20261205)"
    if not (isinstance(value, str) and len(value) == 8 and value.isdigit()):
        raise UsageError(message)
    try:
        return dt.datetime.strptime(value, DATE_FORMAT).date()
    except ValueError:
        raise UsageError(message) from None


def resolve_target_dates(date_str: str = None, recent_days: int = None, today: dt.date = None) -> list:
    """
    수집할 일자 목록(YYYYMMDD, 오래된 일자 먼저)을 정합니다.

    - recent_days: UTC 오늘부터 과거로 N일 (예: 2 → 어제, 오늘)
    - date_str: 그 일자 하나
    - 둘 다 없으면 UTC 오늘 하루
    """
    today = today or utc_today()
    if recent_days is not None:
        if date_str:
            raise UsageError("--recent-days 는 --date(또는 위치 인자 일자)와 함께 쓸 수 없습니다.")
        if recent_days < 1:
            raise UsageError(f"--recent-days 는 1 이상이어야 합니다: {recent_days}")
        days = [today - dt.timedelta(days=n) for n in range(recent_days - 1, -1, -1)]
    elif date_str:
        days = [parse_date(date_str)]
    else:
        days = [today]
    return [day.strftime(DATE_FORMAT) for day in days]


def resolve_channels(channels: list = None) -> list:
    """수집할 채널 목록을 CHANNEL_URLS 순서로 정합니다. 지정하지 않으면 전체 채널입니다."""
    if not channels:
        return list(CHANNEL_URLS)
    unknown = [c for c in channels if c not in CHANNEL_URLS]
    if unknown:
        raise UsageError(f"수집 대상이 아닌 채널입니다: {unknown}. 가능한 채널: {CHANNEL_URLS}")
    return [c for c in CHANNEL_URLS if c in channels]


def is_before_start_date(channel_url: str, date_str: str, include_reposts: bool = False) -> bool:
    """채널별 수집 시작일(CHANNEL_START_DATES) 전의 일자인지 확인합니다. include_reposts 면 무시합니다."""
    start_date_str = CHANNEL_START_DATES.get(channel_url)
    return bool(start_date_str) and date_str < start_date_str and not include_reposts


def output_path(channel_url: str, date_str: str) -> str:
    return os.path.join(OUTPUT_DIR, date_str, f"telegram_{channel_url}_{date_str}.json")


# --- 수집 ---

def fetch_messages_by_date(client, channel, channel_url: str, target_date_str: str, collect_photo_urls: bool = True,
                           include_reposts: bool = False) -> list:
    """
    연결된 클라이언트로 채널의 특정 일자(UTC) 게시글을 읽어 항목 리스트로 돌려줍니다.

    앨범(사진 여러 장짜리 게시글)의 메시지들은 한 항목으로 합치고, 첫 메시지 날짜의 일자에 넣습니다.
    collect_photo_urls 가 True 면 사진이 든 항목의 이미지 주소를 photo_urls 에 채웁니다.
    include_reposts 가 True 면 REPOST_MAX_IDS 로 제외하던 일괄 재게시분도 수집합니다.
    오류는 잡지 않고 호출한 쪽으로 올립니다. 빈 리스트는 그 일자에 글이 없다는 뜻입니다.

    :param channel: client.get_entity 로 조회한 채널 정보
    """
    target_date = dt.datetime.strptime(target_date_str, DATE_FORMAT).date()
    logger.info(f"🔍 {target_date_str} 일자의 메시지를 검색합니다...")

    # 조회 구간: [타겟 일자 00:00 - 여유, 다음날 00:00 + 여유) (UTC)
    # 다음날 00:00(+여유)을 offset_date 로 지정하면 서버가 그 시각 이전 메시지부터 반환하므로,
    # 최신 메시지부터 타겟 일자까지 전부 순회하지 않고 타겟 일자로 바로 이동합니다.
    day_start = dt.datetime.combine(target_date, dt.time.min, tzinfo=dt.timezone.utc)
    next_day_start = day_start + dt.timedelta(days=1)
    # 일괄 재게시된 과거 글(해당 ID 이하)은 제외합니다. (min_id 이하에 도달하면 순회 종료)
    min_id = 0 if include_reposts else REPOST_MAX_IDS.get(channel_url, 0)

    messages = []
    for message in client.iter_messages(channel, offset_date=next_day_start + QUERY_MARGIN, min_id=min_id):
        # Message 타입 체크(isinstance) 대신 속성 존재 여부로 확인하고, 서비스 메시지는 제외합니다.
        if not (hasattr(message, 'date') and message.date) or getattr(message, 'action', None):
            continue
        # 순회 중인 메시지가 조회 구간보다 과거로 넘어가면 탐색 종료 (최적화)
        if message.date < day_start - QUERY_MARGIN:
            logger.info("🏁 타겟 날짜 이전의 메시지에 도달하여 탐색을 종료합니다.")
            break
        messages.append(message)

    # 앨범 메시지를 묶고, 첫 메시지 날짜가 타겟 일자인 묶음만 남긴 뒤 항목으로 만듭니다.
    groups = filter_groups_by_date(group_messages(messages), target_date)
    entries, stats = build_entries(
        groups, channel_url, fetch_photo_urls=fetch_photo_urls if collect_photo_urls else None
    )

    for entry in entries:
        extra = f" (메시지 {len(entry['message_ids'])}건 병합)" if len(entry['message_ids']) > 1 else ""
        photos = f" 사진 {len(entry['photo_urls'])}장" if entry['photo_urls'] else ""
        logger.info(f"  -> 게시글 발견: [ID: {entry['id']}] {entry['date'][11:19]}{extra}{photos}")

    if stats['photo_posts']:
        if collect_photo_urls:
            logger.info(f"🖼️ 사진 게시글 {stats['photo_posts']}건 중 주소 미수집 {stats['photo_url_missing']}건")
        else:
            logger.info(f"🖼️ 사진 게시글 {stats['photo_posts']}건 (사진 주소 수집 꺼짐)")

    return entries


def save_to_json(data: list, filename: str) -> None:
    """수집된 항목을 JSON 파일로 저장합니다. 오류는 호출한 쪽으로 올립니다."""
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, 'w', encoding='utf-8') as f:
        # ensure_ascii=False 를 통해 한글 깨짐 방지
        json.dump(data, f, ensure_ascii=False, indent=4)
    logger.info(f"💾 총 {len(data)}개의 게시글이 '{filename}'에 성공적으로 저장되었습니다.")


def collect_channel_date(client, channel, channel_url: str, date_str: str, *, upload_gcs: bool,
                         collect_photo_urls: bool, include_reposts: bool) -> ItemResult:
    """채널 하나의 일자 하나를 수집해 저장·업로드합니다. 오류는 실패 결과로 돌려주고 올리지 않습니다."""
    try:
        entries = fetch_messages_by_date(client, channel, channel_url, date_str,
                                         collect_photo_urls=collect_photo_urls, include_reposts=include_reposts)
        if not entries:
            logger.warning(f"⚠️ {date_str} 일자에 저장할 게시글이 없습니다.")
            return ItemResult(channel_url, date_str, EMPTY)

        path = output_path(channel_url, date_str)
        save_to_json(entries, path)
        if upload_gcs:
            code = upload_local_file_to_gcs(local_file_path=path, bucket_name=GCS_BUCKET_NAME,
                                            gcs_base_path=GCS_BASE_PATH, date_str=date_str)
            if code != 0:
                raise RuntimeError(f"GCS 업로드에 실패했습니다 (반환 코드 {code}).")
        else:
            logger.info("ℹ️ GCS 업로드 옵션이 꺼져 있어 로컬 파일 저장 후 업로드를 건너뜁니다.")
        return ItemResult(channel_url, date_str, SAVED, posts=len(entries))
    except Exception as e:
        logger.error(f"❌ {channel_url} 채널 {date_str} 일자 수집에 실패했습니다: {type(e).__name__}: {e}", exc_info=True)
        return ItemResult(channel_url, date_str, FAILED, error=f"{type(e).__name__}: {e}")


def collect(client, channels: list, dates: list, *, upload_gcs: bool = True,
            collect_photo_urls: bool = COLLECT_PHOTO_URLS_DEFAULT, include_reposts: bool = False) -> RunResult:
    """
    연결된 클라이언트로 채널·일자별 수집을 수행합니다.

    채널 정보는 채널마다 한 번 조회해 모든 일자에 씁니다. (채널 이름 조회 요청은 텔레그램이 횟수를 제한합니다)
    채널·일자 하나의 실패는 그것만 실패로 기록하고 나머지를 계속 수집합니다.
    """
    result = RunResult(dates=list(dates))
    for channel_url in channels:
        logger.info(f"\n===== {channel_url} 채널 수집 시작 =====")
        channel_dates = []
        for date_str in dates:
            if is_before_start_date(channel_url, date_str, include_reposts):
                logger.info(f"⏭️ {channel_url} 채널은 {CHANNEL_START_DATES[channel_url]} 부터 수집합니다. "
                            f"{date_str} 일자는 건너뜁니다.")
                result.items.append(ItemResult(channel_url, date_str, SKIPPED))
            else:
                channel_dates.append(date_str)

        if channel_dates:
            try:
                channel = client.get_entity(channel_url)
                logger.info(f"✅ 채널 '{channel.title}'에 성공적으로 연결되었습니다.")
            except Exception as e:
                logger.error(f"❌ {channel_url} 채널 정보를 가져오지 못했습니다: {type(e).__name__}: {e}", exc_info=True)
                error = f"채널 조회 실패 {type(e).__name__}: {e}"
                result.items.extend(ItemResult(channel_url, d, FAILED, error=error) for d in channel_dates)
                channel_dates = []

            for date_str in channel_dates:
                result.items.append(collect_channel_date(
                    client, channel, channel_url, date_str, upload_gcs=upload_gcs,
                    collect_photo_urls=collect_photo_urls, include_reposts=include_reposts))
        logger.info(f"===== {channel_url} 채널 수집 종료 =====")
    return result


# --- 실행 ---

class _ArgumentParser(argparse.ArgumentParser):
    """raise_on_error 면 인자 오류에서 종료하지 않고 UsageError 를 올립니다. (배치 실행이 알림을 만들 수 있도록)"""
    raise_on_error = False

    def error(self, message):
        if self.raise_on_error:
            raise UsageError(message)
        super().error(message)


def parse_args(argv: list = None, raise_on_error: bool = False) -> argparse.Namespace:
    parser = _ArgumentParser(description="텔레그램 채널 메시지를 UTC 일자 단위로 수집합니다.")
    parser.raise_on_error = raise_on_error
    parser.add_argument(
        "--date", "-d",
        default=None,
        help="수집할 일자 (YYYYMMDD 형식, 기본값: UTC 오늘)"
    )
    parser.add_argument(
        "positional_date",
        nargs="?",
        default=None,
        help="수집할 일자 (위치 인자, YYYYMMDD 형식)"
    )
    parser.add_argument(
        "--recent-days",
        type=int,
        default=None,
        metavar="N",
        help="UTC 오늘부터 과거로 N일을 수집 (예: 2 = 어제와 오늘, --date 와 함께 쓸 수 없음)"
    )
    parser.add_argument(
        "--upload-gcs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="GCS 업로드 여부 (--upload-gcs / --no-upload-gcs, 기본값: True)"
    )
    parser.add_argument(
        "--photo-urls",
        action=argparse.BooleanOptionalAction,
        default=COLLECT_PHOTO_URLS_DEFAULT,
        help=f"사진 이미지 주소 수집 여부 (--photo-urls / --no-photo-urls, "
             f"기본값: {COLLECT_PHOTO_URLS_DEFAULT}, 주소가 하루 안에 만료돼 임시로 끔)"
    )
    parser.add_argument(
        "--channels",
        nargs="+",
        default=None,
        metavar="CHANNEL",
        help="지정한 채널만 수집 (예: --channels aethersemiconductor, 기본값: 전체 채널)"
    )
    parser.add_argument(
        "--include-reposts",
        action="store_true",
        default=False,
        help="[일회성] 채널별 수집 시작일과 재게시분 제외를 무시하고 재게시분까지 수집 (--channels 필수)"
    )
    return parser.parse_args(argv)


def _failed(message: str) -> RunOutcome:
    logger.error(f"❌ {message}")
    return RunOutcome(exit_code=1, error=message)


def execute(args: argparse.Namespace) -> RunOutcome:
    """인자를 검사하고 텔레그램에 한 번 연결해 수집합니다."""
    try:
        # 인자 우선순위: --date/-d -> 위치 인자 -> UTC 오늘
        dates = resolve_target_dates(args.date or args.positional_date, args.recent_days)
        channels = resolve_channels(args.channels)
        if args.include_reposts and not args.channels:
            raise UsageError("--include-reposts 는 --channels 로 채널을 지정해야 사용할 수 있습니다.")
    except UsageError as e:
        return _failed(f"실행 인자 오류: {e}")

    logger.info(f"📅 대상 수집 일자: {', '.join(dates)} (GCS 업로드: {'활성화' if args.upload_gcs else '비활성화'}, "
                f"사진 주소 수집: {'활성화' if args.photo_urls else '비활성화'})")
    if args.channels:
        logger.info(f"📌 지정 채널만 수집: {channels}")
    if args.include_reposts:
        logger.warning("⚠️ 재게시분 포함 수집: 채널별 수집 시작일과 재게시분 제외(REPOST_MAX_IDS)를 적용하지 않습니다.")

    try:
        config = load_config()
        client = create_client(config)
    except TelegramSetupError as e:
        return _failed(str(e))

    try:
        logger.info(f"⏳ 텔레그램 클라이언트 시작 중... "
                    f"({'세션 문자열' if config.uses_session_string else '세션 파일'})")
        try:
            connect_client(client, config)
        except TelegramSetupError as e:
            return _failed(str(e))
        except Exception as e:
            logger.error(f"❌ 텔레그램에 연결하지 못했습니다: {type(e).__name__}: {e}", exc_info=True)
            return RunOutcome(exit_code=1, error=f"텔레그램에 연결하지 못했습니다: {type(e).__name__}: {e}")

        result = collect(client, channels, dates, upload_gcs=args.upload_gcs,
                         collect_photo_urls=args.photo_urls, include_reposts=args.include_reposts)
    finally:
        client.disconnect()

    logger.info(result.summary())
    for item in result.failures:
        logger.error(f"❌ 실패: {item.channel} {item.date} - {item.error}")
    return RunOutcome(exit_code=0 if result.ok else 1, result=result)


def run(args: argparse.Namespace) -> int:
    """수동 실행: 수집하고 종료 코드를 돌려줍니다."""
    return execute(args).exit_code


# --- 배치 실행 (Cloud Run) ---

def is_batch_run(env) -> bool:
    """세션 문자열로 실행하면 배치 실행입니다. (서버의 수동 실행은 세션 파일을 씁니다)"""
    return bool((env.get(ENV_SESSION) or '').strip())


def batch_run_id(env) -> tuple:
    """(실행 ID, 재시도 번호). Cloud Run 의 실행 이름을 쓰고, 없으면(로컬 시험) 호스트와 프로세스로 만듭니다."""
    run_id = (env.get(ENV_EXECUTION) or '').strip() or f"local-{socket.gethostname()}-{os.getpid()}"
    try:
        attempt = int(env.get(ENV_TASK_ATTEMPT) or 0)
    except ValueError:
        attempt = 0
    return run_id, attempt


def execute_batch(argv: list = None) -> RunOutcome:
    """배치 실행의 수집 부분. 인자 오류와 예상하지 못한 오류도 실패 결과로 돌려줍니다. (알림을 만들기 위해)"""
    try:
        args = parse_args(argv, raise_on_error=True)
    except UsageError as e:
        return _failed(f"실행 인자 오류: {e}")
    try:
        return execute(args)
    except Exception as e:
        logger.error(f"❌ 예상하지 못한 오류로 수집을 마치지 못했습니다: {type(e).__name__}: {e}", exc_info=True)
        return RunOutcome(exit_code=1, error=f"예상하지 못한 오류: {type(e).__name__}: {e}")


def run_batch(argv: list = None, *, env=None, bucket=None, send=None, clock=notifier.utcnow) -> int:
    """
    배치 실행: 잠금을 가장 먼저 얻고, 수집한 뒤, 결과를 알리고, 잠금을 놓습니다.

    :param bucket: GCS 버킷 (기본값: GCS_BUCKET_NAME). 잠금과 상태 파일을 둡니다
    :param send: 알림을 보내는 callable(text) (기본값: MATTERMOST_WEBHOOK_URL 로 보냄, 없으면 보관만)
    """
    env = os.environ if env is None else env
    send = send if send is not None else notifier.make_sender(env)
    started_at = clock()
    run_id, attempt = batch_run_id(env)
    logger.info(f"🤖 배치 실행 {run_id} (시도 {attempt + 1}) 시작")

    try:
        if bucket is None:
            from google.cloud import storage
            bucket = storage.Client().bucket(GCS_BUCKET_NAME)
        lock = GcsRunLock(bucket, LOCK_BLOB_NAME, run_id, started_at, clock=clock)
        acquired = lock.acquire()
    except Exception as e:
        # 잠금 없이는 상태 파일을 쓸 수 없으므로 보관 없이 바로 알리기만 합니다.
        message = f"실행 잠금을 얻지 못했습니다: {type(e).__name__}: {e}"
        logger.error(f"❌ {message} 수집하지 않습니다.")
        notifier.send_now(notifier.RunReport(run_id=run_id, attempt=attempt, started_at=started_at, ok=False,
                                             error=message), send)
        return 1

    if not acquired.acquired:
        holder = acquired.holder
        detail = f" (잠금: 실행 {holder.run_id}, {holder.started_at} 시작)" if holder else ""
        logger.warning(f"⏭️ 다른 실행이 수집 중이어서 이번 실행은 수집하지 않고 끝냅니다.{detail}")
        return 0

    try:
        outcome = execute_batch(argv)
        report = notifier.RunReport(run_id=run_id, attempt=attempt, started_at=started_at,
                                    ok=outcome.exit_code == 0, result=outcome.result, error=outcome.error)
        notifier.finish_batch_run(notifier.BatchStateStore(bucket, STATE_BLOB_NAME), report,
                                  taken_over=acquired.taken_over, send=send, clock=clock)
        return outcome.exit_code
    finally:
        lock.release()


def main(argv: list = None, env=None) -> int:
    env = os.environ if env is None else env
    if is_batch_run(env):
        return run_batch(argv, env=env)
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
