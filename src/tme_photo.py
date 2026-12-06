"""
텔레그램 공개 임베드 페이지(t.me/{채널}/{ID}?embed=1)에서 사진 이미지 주소를 수집합니다.

텔레그램 API 는 사진의 웹 주소를 주지 않으므로, 로그인 없이 열리는 공개 임베드 페이지의 HTML 에서
사진 블록(tgme_widget_message_photo_wrap)의 배경 이미지 주소를 꺼냅니다.
앨범은 첫 메시지 페이지 하나에 모든 사진이 메시지 링크와 짝지어져 들어 있어 요청 1회로 충분합니다.

- 이미지 주소는 텔레그램이 발급한 토큰(긴 변 최대 800px)이며, 유효 기간은 공개된 기준이 없습니다.
- 요청·파싱 실패는 예외 대신 빈 리스트로 돌려주어, 수집 전체가 멈추지 않게 합니다.
"""
import sys
import re
import html
import time
import logging
import http.client
import urllib.request

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

EMBED_URL_TEMPLATE = "https://t.me/{channel}/{message_id}?embed=1&mode=tme"
# 사진 한 장만 보여주는 페이지. 앨범의 다른 메시지가 지워져 혼자 남은 사진은 기본 페이지에 빈 앨범 틀만
# 나오고 사진이 없으므로(실제 사례: bumgore/55327), 기본 페이지에서 못 찾은 사진은 이 페이지로 다시 찾습니다.
SINGLE_EMBED_URL_TEMPLATE = "https://t.me/{channel}/{message_id}?embed=1&mode=tme&single=1"
REQUEST_TIMEOUT = 10      # 요청 시간 초과 (초)
RETRY_WAIT = 2.0          # 실패 후 재시도까지 대기 (초)
REQUEST_INTERVAL = 0.5    # 요청 사이 대기 (초)

# 사진 블록 <a class="tgme_widget_message_photo_wrap ..." ...> 의 여는 태그
_PHOTO_TAG_RE = re.compile(r'<a\s[^>]*class="tgme_widget_message_photo_wrap[\s"][^>]*>')
# 속성 순서가 페이지마다 다르므로(앨범: style 뒤 href, 단일 사진: href 뒤 style) 따로 찾습니다.
_HREF_RE = re.compile(r'\shref="([^"]*)"')
_BG_URL_RE = re.compile(r"background-image:url\('([^']+)'\)")
_MSG_ID_RE = re.compile(r'/(\d+)/?(?:\?|#|$)')


def parse_photo_urls(page_html: str) -> list:
    """
    임베드 페이지 HTML 에서 사진 블록마다 (메시지 ID, 이미지 주소) 쌍을 페이지 순서대로 꺼냅니다.

    :param page_html: t.me 임베드 페이지 HTML
    :return: [(message_id 또는 None, image_url), ...]. 사진이 없으면 빈 리스트.
             메시지 링크에서 ID 를 읽지 못한 블록은 message_id 가 None 입니다.
    """
    pairs = []
    for tag in _PHOTO_TAG_RE.findall(page_html or ""):
        url_match = _BG_URL_RE.search(tag)
        if not url_match:
            continue
        image_url = html.unescape(url_match.group(1)).strip()
        if not image_url.startswith("https://"):
            continue

        message_id = None
        href_match = _HREF_RE.search(tag)
        if href_match:
            id_match = _MSG_ID_RE.search(html.unescape(href_match.group(1)))
            if id_match:
                message_id = int(id_match.group(1))
        pairs.append((message_id, image_url))
    return pairs


def select_photo_urls(pairs: list, photo_message_ids: list, page_message_id: int) -> list:
    """
    파싱 결과에서 묶음의 사진 메시지에 해당하는 주소만 메시지 ID 순으로 고릅니다.

    메시지 링크가 없는 블록은 페이지에 사진이 한 장뿐일 때만 요청한 메시지의 사진으로 봅니다.

    :param pairs: parse_photo_urls 결과
    :param photo_message_ids: 묶음 안에서 사진이 든 메시지 ID 목록
    :param page_message_id: 요청한 페이지의 메시지 ID
    :return: 이미지 주소 리스트 (메시지 ID 오름차순, 메시지당 1개)
    """
    by_id = _photo_urls_by_id(pairs, photo_message_ids, page_message_id)
    return [by_id[message_id] for message_id in sorted(by_id)]


def _photo_urls_by_id(pairs: list, photo_message_ids: list, page_message_id: int) -> dict:
    wanted = set(photo_message_ids)
    by_id = {}
    for message_id, image_url in pairs:
        if message_id is None and len(pairs) == 1:
            message_id = page_message_id
        if message_id in wanted and message_id not in by_id:
            by_id[message_id] = image_url
    return by_id


def _download_page(url: str, timeout: float, urlopen) -> str:
    with urlopen(url, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _download_with_retry(url: str, *, timeout: float, retry_wait: float, interval: float, urlopen, sleep):
    """페이지를 받습니다. 실패하면 retry_wait 초 뒤 한 번 더 시도하고, 그래도 실패하면 None. 끝나면 interval 초 쉽니다."""
    page_html = None
    for attempt in (1, 2):
        try:
            page_html = _download_page(url, timeout, urlopen)
            break
        except (OSError, http.client.HTTPException, ValueError) as e:
            # OSError: URLError·HTTPError·시간 초과·연결 오류 포함
            if attempt == 1:
                logger.info(f"사진 주소 페이지 요청 실패, {retry_wait}초 뒤 재시도: {url} => {e}")
                sleep(retry_wait)
            else:
                logger.warning(f"⚠️ 사진 주소 수집 실패(재시도 포함): {url} => {e}")
    sleep(interval)
    return page_html


def fetch_photo_urls(channel: str,
                     message_id: int,
                     photo_message_ids: list = None,
                     *,
                     timeout: float = REQUEST_TIMEOUT,
                     retry_wait: float = RETRY_WAIT,
                     interval: float = REQUEST_INTERVAL,
                     urlopen=urllib.request.urlopen,
                     sleep=time.sleep) -> list:
    """
    메시지(앨범이면 첫 메시지)의 공개 임베드 페이지를 요청해 사진 이미지 주소를 모읍니다.

    실패하면 retry_wait 초 뒤 한 번 더 시도하고, 그래도 실패하면 경고 로그를 남기고 빈 리스트를 돌려줍니다.
    페이지는 받았지만 찾지 못한 사진이 있으면, 그 메시지마다 사진 한 장 페이지(?single=1)로 한 번 더 찾습니다.
    요청이 끝날 때마다 interval 초를 쉬어, 연속 호출 시 요청 간격을 둡니다.

    :param channel: 채널 주소 (예: 'aethersemiconductor')
    :param message_id: 요청할 페이지의 메시지 ID (앨범이면 가장 작은 ID)
    :param photo_message_ids: 묶음 안에서 사진이 든 메시지 ID 목록 (기본값: [message_id])
    :param urlopen: 테스트용 주입 지점 (기본값: urllib.request.urlopen)
    :param sleep: 테스트용 주입 지점 (기본값: time.sleep)
    :return: 이미지 주소 리스트 (메시지 ID 오름차순). 실패 시 빈 리스트.
    """
    if not photo_message_ids:
        photo_message_ids = [message_id]
    url = EMBED_URL_TEMPLATE.format(channel=channel, message_id=message_id)
    download = dict(timeout=timeout, retry_wait=retry_wait, interval=interval, urlopen=urlopen, sleep=sleep)

    page_html = _download_with_retry(url, **download)
    if page_html is None:
        return []

    by_id = _photo_urls_by_id(parse_photo_urls(page_html), photo_message_ids, message_id)

    # 기본 페이지에서 못 찾은 사진은 사진 한 장 페이지로 다시 찾습니다.
    for missing_id in sorted(set(photo_message_ids) - set(by_id)):
        single_url = SINGLE_EMBED_URL_TEMPLATE.format(channel=channel, message_id=missing_id)
        single_html = _download_with_retry(single_url, **download)
        if single_html is not None:
            by_id.update(_photo_urls_by_id(parse_photo_urls(single_html), [missing_id], missing_id))

    photo_urls = [by_id[mid] for mid in sorted(by_id)]
    if len(photo_urls) < len(photo_message_ids):
        logger.warning(f"⚠️ 사진 주소 일부만 수집: {url} => {len(photo_urls)}/{len(photo_message_ids)}장")
    return photo_urls
