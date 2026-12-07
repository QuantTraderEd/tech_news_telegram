import os
import sys
import site
import logging
import json
import datetime as dt
import argparse

from telethon.sync import TelegramClient

src_path = os.path.dirname(__file__)
# pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.join(src_path)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.gcs_upload_json import upload_local_file_to_gcs
from src.album_merge import group_messages, filter_groups_by_date, build_entries
from src.tme_photo import fetch_photo_urls

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

def load_config():
    """
    설정 파일 (config.json) 에서 API 정보를 읽습니다. 파일이나 키가 없으면 종료합니다.

    :return: (api_id, api_hash, phone_number)
    """
    try:
        with open(f'{pjt_home_path}/config.json', 'r') as f:
            config = json.load(f)
        return config['tele_api_id'], config['tele_api_hash'], config['tele_pn']
    except FileNotFoundError:
        logger.error("❌ 'config.json' 파일을 찾을 수 없습니다. API 정보를 담은 설정 파일을 생성해주세요.")
        sys.exit(1)
    except KeyError as e:
        logger.error(f"❌ 'config.json' 파일에 필요한 키({e})가 없습니다.")
        sys.exit(1)


# 수집할 채널 주소 및 출력 디렉토리 설정
CHANNEL_URLS = [
    "Samsung_Global_AI_SW",
    "samsungpe",    # 삼성 일본 주식
    "ss_global_aerospace",  # 삼성 우주항공
    "s_esthermobility",    # 삼성 자동차/모빌리티
    "growth_semi",
    # "aetherjapanresearch",    # 채널 종료
    "aethersemiconductor",  # 애테르반도체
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
#     python telegram_scrap_test.py 20261106 --channels aethersemiconductor --include-reposts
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

OUTPUT_DIR = 'data'


def fetch_messages_by_date(api_id, api_hash, phone, channel_url, target_date_str, collect_photo_urls=True,
                           include_reposts=False):
    """
    특정 텔레그램 채널에서 특정 일자의 게시글을 가져와 항목 리스트로 반환합니다.

    앨범(사진 여러 장짜리 게시글)의 메시지들은 한 항목으로 합치고, 첫 메시지 날짜의 일자에 넣습니다.
    collect_photo_urls 가 True 면 사진이 든 항목의 이미지 주소를 photo_urls 에 채웁니다.
    include_reposts 가 True 면 REPOST_MAX_IDS 로 제외하던 일괄 재게시분도 수집합니다.
    """
    # 타겟 일자를 datetime.date 객체로 변환
    try:
        target_date = dt.datetime.strptime(target_date_str, "%Y%m%d").date()
    except ValueError:
        logger.error("❌ 날짜 형식이 잘못되었습니다. YYYYMMDD 형식으로 입력해주세요. (예: 20240315)")
        return []

    # 세션 파일 생성 및 클라이언트 초기화
    client = TelegramClient('my_session', api_id, api_hash)

    # 클라이언트 시작 (처음 실행 시 터미널에서 인증 코드 입력 필요)
    logger.info("⏳ 텔레그램 클라이언트 시작 중...")
    client.start(phone=phone)

    entries = []

    try:
        # 채널 엔티티(정보) 가져오기
        channel = client.get_entity(channel_url)
        logger.info(f"✅ 채널 '{channel.title}'에 성공적으로 연결되었습니다.")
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
            # Message 타입 체크(isinstance)를 제거하고 속성 존재 여부로 확인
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

    except Exception as e:
        logger.error(f"❌ 오류가 발생했습니다: {e}")
        # 일부만 읽은 결과로 기존 파일을 덮어쓰지 않도록 저장하지 않습니다.
        entries = []
    finally:
        # 클라이언트 연결 종료
        client.disconnect()

    return entries


def save_to_json(data, filename):
    """
    수집된 데이터를 JSON 파일로 저장합니다.
    """
    if not data:
        logger.warning("⚠️ 저장할 데이터가 없습니다.")
        return False

    try:
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(filename, 'w', encoding='utf-8') as f:
            # ensure_ascii=False 를 통해 한글 깨짐 방지
            json.dump(data, f, ensure_ascii=False, indent=4)
        logger.info(f"💾 총 {len(data)}개의 게시글이 '{filename}'에 성공적으로 저장되었습니다.")
        return True
    except Exception as e:
        logger.error(f"❌ 파일 저장 중 오류가 발생했습니다: {e}")
        return False


def main(target_date_str: str = None, upload_gcs: bool = True, collect_photo_urls: bool = COLLECT_PHOTO_URLS_DEFAULT,
         channels: list = None, include_reposts: bool = False):
    """
    지정된 일자의 텔레그램 채널 메시지를 수집하고 GCS에 업로드합니다.

    :param target_date_str: 타겟 일자 (YYYYMMDD 형식, 기본값: 오늘 날짜)
    :param upload_gcs: GCS 업로드 수행 여부 (기본값: True)
    :param collect_photo_urls: 사진 이미지 주소 수집 여부 (기본값: COLLECT_PHOTO_URLS_DEFAULT, 현재 임시로 False)
    :param channels: 수집할 채널 목록 (기본값: None → CHANNEL_URLS 전체)
    :param include_reposts: 일회성 옵션. 채널별 수집 시작일(CHANNEL_START_DATES)과 재게시분 제외(REPOST_MAX_IDS)를
                            무시하고 재게시분까지 수집합니다. 실수로 전체 채널에 쓰지 않도록 channels 지정이 필요합니다.
    """
    if target_date_str is None:
        target_date_str = dt.datetime.now().strftime("%Y%m%d")

    # 날짜 유효성 검사
    try:
        dt.datetime.strptime(target_date_str, "%Y%m%d")
    except ValueError:
        logger.error(f"❌ 날짜 형식이 잘못되었습니다: '{target_date_str}'. YYYYMMDD 형식으로 입력해주세요. (예: 20260724)")
        sys.exit(1)

    if channels:
        unknown = [c for c in channels if c not in CHANNEL_URLS]
        if unknown:
            logger.error(f"❌ 수집 대상이 아닌 채널입니다: {unknown}. 가능한 채널: {CHANNEL_URLS}")
            sys.exit(1)
    if include_reposts and not channels:
        logger.error("❌ --include-reposts 는 --channels 로 채널을 지정해야 사용할 수 있습니다.")
        sys.exit(1)
    target_channels = [c for c in CHANNEL_URLS if c in channels] if channels else CHANNEL_URLS

    logger.info(f"📅 대상 수집 일자: {target_date_str} (GCS 업로드: {'활성화' if upload_gcs else '비활성화'}, "
                f"사진 주소 수집: {'활성화' if collect_photo_urls else '비활성화'})")
    if channels:
        logger.info(f"📌 지정 채널만 수집: {target_channels}")
    if include_reposts:
        logger.warning("⚠️ 재게시분 포함 수집: 채널별 수집 시작일과 재게시분 제외(REPOST_MAX_IDS)를 적용하지 않습니다.")

    api_id, api_hash, phone_number = load_config()

    for channel_url in target_channels:
        start_date_str = CHANNEL_START_DATES.get(channel_url)
        if start_date_str and target_date_str < start_date_str and not include_reposts:
            logger.info(f"⏭️ {channel_url} 채널은 {start_date_str} 부터 수집합니다. {target_date_str} 일자는 건너뜁니다.")
            continue

        logger.info(f"\n===== {channel_url} 채널 수집 시작 =====")
        # 메시지 수집
        scraped_messages = fetch_messages_by_date(
            api_id=api_id,
            api_hash=api_hash,
            phone=phone_number,
            channel_url=channel_url,
            target_date_str=target_date_str,
            collect_photo_urls=collect_photo_urls,
            include_reposts=include_reposts,
        )

        # JSON 저장 및 GCS 업로드
        if scraped_messages:
            output_filename = f"telegram_{channel_url}_{target_date_str}.json"
            output_path = os.path.join(OUTPUT_DIR, target_date_str, output_filename)
            result = save_to_json(scraped_messages, output_path)
            if result:
                if upload_gcs:
                    upload_local_file_to_gcs(
                        local_file_path=output_path,
                        bucket_name='gcs-private-pjt-data',
                        gcs_base_path='news_data',
                        date_str=target_date_str
                    )
                else:
                    logger.info("ℹ️ GCS 업로드 옵션이 꺼져 있어 로컬 파일 저장 후 업로드를 건너뜁니다.")
        logger.info(f"===== {channel_url} 채널 수집 종료 =====")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="특정 일자의 텔레그램 채널 메시지를 수집합니다.")
    parser.add_argument(
        "--date", "-d",
        type=str,
        default=None,
        help="추출하고자 하는 타겟 일자 (YYYYMMDD 형식, 기본값: 오늘 날짜)"
    )
    parser.add_argument(
        "positional_date",
        nargs="?",
        type=str,
        default=None,
        help="추출하고자 하는 타겟 일자 (위치 인자, YYYYMMDD 형식)"
    )
    try:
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
    except AttributeError:
        parser.add_argument(
            "--upload-gcs",
            dest="upload_gcs",
            action="store_true",
            default=True,
            help="GCS 업로드 활성화 (기본값: True)"
        )
        parser.add_argument(
            "--no-upload-gcs",
            dest="upload_gcs",
            action="store_false",
            help="GCS 업로드 비활성화"
        )
        parser.add_argument(
            "--photo-urls",
            dest="photo_urls",
            action="store_true",
            default=COLLECT_PHOTO_URLS_DEFAULT,
            help=f"사진 이미지 주소 수집 활성화 (기본값: {COLLECT_PHOTO_URLS_DEFAULT}, 주소가 하루 안에 만료돼 임시로 끔)"
        )
        parser.add_argument(
            "--no-photo-urls",
            dest="photo_urls",
            action="store_false",
            help="사진 이미지 주소 수집 비활성화 (앨범 병합은 수행)"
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
    args = parser.parse_args()

    # 인자 우선순위: --date/-d -> positional_date -> 오늘 날짜
    target_date_str = args.date or args.positional_date or dt.datetime.now().strftime("%Y%m%d")

    main(target_date_str=target_date_str, upload_gcs=args.upload_gcs, collect_photo_urls=args.photo_urls,
         channels=args.channels, include_reposts=args.include_reposts)

