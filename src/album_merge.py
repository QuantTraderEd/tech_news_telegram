"""
텔레그램 앨범(사진 여러 장짜리 게시글)을 JSON 항목 하나로 합칩니다.

텔레그램은 앨범을 사진 한 장당 메시지 하나로 저장하고, 같은 앨범의 메시지는 같은 grouped_id 를 가집니다.
이 모듈은 Telethon 메시지 객체를 grouped_id 로 묶고, 묶음마다 수집 JSON 항목 하나를 만듭니다.
앨범이 아닌 메시지는 1건짜리 묶음이 되어 기존과 같은 값의 항목이 됩니다.

병합 규칙 (doc/DEV_PLAN_ALBUM_MERGE_PHOTO_URLS_20261206.md)
- id, date, url, has_media, media_type: 묶음에서 가장 작은 ID 메시지의 값
- text: 본문이 있는 메시지의 본문을 ID 순으로 빈 줄을 두고 잇는다 (없으면 빈 문자열)
- views, forwards: 묶음 안의 최댓값 (모두 None 이면 None)
- message_ids: 합쳐진 메시지 ID 전체 (오름차순)
- photo_urls: 사진 이미지 주소 (메시지 ID 순, 없으면 빈 리스트)

Telethon 에 의존하지 않고 속성(getattr)만 읽으므로, 테스트에서는 단순한 대역 객체를 쓸 수 있습니다.
"""
import datetime as dt

TEXT_SEPARATOR = "\n\n"


def classify_media(message) -> tuple:
    """
    메시지의 미디어 유무와 유형을 분류합니다. (기존 telegram_scrap_test.py 분류 규칙과 동일)

    :return: (has_media, media_type). media_type 은 'web link', 'photo', 'video', 'document',
             'other media' 중 하나이며, 미디어가 없으면 (False, None).
    """
    if not getattr(message, 'media', None):
        return False, None
    # 1. 가장 먼저 웹페이지 링크(미리보기)인지 확인
    #    미리보기 내용이 비어 있어도(WebPageEmpty·WebPagePending, 예: growth_semi/1630) 링크 미리보기
    #    미디어(MessageMediaWebPage, webpage 속성 보유)이면 링크 글로 분류합니다.
    if getattr(message, 'web_preview', None) or getattr(message.media, 'webpage', None) is not None:
        return True, 'web link'
    # 2. 실제 업로드된 사진인 경우
    if getattr(message, 'photo', None):
        return True, 'photo'
    # 3. 동영상인 경우
    if getattr(message, 'video', None):
        return True, 'video'
    # 4. 일반 파일/문서인 경우
    if getattr(message, 'document', None):
        return True, 'document'
    # 5. 기타 미디어
    return True, 'other media'


def group_messages(messages) -> list:
    """
    grouped_id 가 같은 메시지를 한 묶음으로 만듭니다. grouped_id 가 없는 메시지는 1건짜리 묶음입니다.

    :param messages: Telethon 메시지 목록 (순서 무관)
    :return: 묶음 리스트. 각 묶음은 ID 오름차순, 묶음끼리는 첫 메시지 ID 내림차순(최신 글 먼저, 기존 파일 순서와 같음).
    """
    albums = {}
    groups = []
    for message in messages:
        grouped_id = getattr(message, 'grouped_id', None)
        if grouped_id is None:
            groups.append([message])
        elif grouped_id in albums:
            albums[grouped_id].append(message)
        else:
            albums[grouped_id] = [message]
            groups.append(albums[grouped_id])

    for group in groups:
        group.sort(key=lambda m: m.id)
    groups.sort(key=lambda g: g[0].id, reverse=True)
    return groups


def filter_groups_by_date(groups, target_date: dt.date) -> list:
    """
    첫 메시지(가장 작은 ID)의 게시 날짜(UTC)가 대상 일자인 묶음만 남깁니다.

    자정(UTC)에 걸친 앨범은 첫 메시지 날짜의 파일에만 들어가고, 다음 날 파일에는 들어가지 않습니다.
    """
    return [group for group in groups if group[0].date.date() == target_date]


def photo_message_ids(group) -> list:
    """묶음 안에서 사진이 든 메시지의 ID 목록 (오름차순)을 돌려줍니다."""
    return [message.id for message in group if classify_media(message)[1] == 'photo']


def _max_or_none(values):
    present = [value for value in values if value is not None]
    return max(present) if present else None


def build_entry(group, channel_url: str, photo_urls: list = None) -> dict:
    """
    묶음 하나를 수집 JSON 항목 하나로 만듭니다.

    :param group: group_messages 가 만든 묶음 (ID 오름차순)
    :param channel_url: 채널 주소 (예: 'aethersemiconductor')
    :param photo_urls: 사진 이미지 주소 리스트 (기본값: 빈 리스트)
    :return: 기존 필드(id, date, text, views, forwards, url, has_media, media_type) + message_ids, photo_urls
    """
    first = group[0]
    has_media, media_type = classify_media(first)
    texts = [message.message for message in group if message.message and message.message.strip()]

    return {
        'id': first.id,
        'date': first.date.isoformat(),
        'text': TEXT_SEPARATOR.join(texts),
        'views': _max_or_none(message.views for message in group),
        'forwards': _max_or_none(message.forwards for message in group),
        'url': f"https://t.me/{channel_url}/{first.id}",
        'has_media': has_media,
        'media_type': media_type,
        'message_ids': [message.id for message in group],
        'photo_urls': list(photo_urls or []),
    }


def build_entries(groups, channel_url: str, fetch_photo_urls=None) -> tuple:
    """
    묶음마다 항목을 만들고, 사진이 든 묶음은 fetch_photo_urls 로 사진 주소를 채웁니다.

    :param groups: group_messages (+ filter_groups_by_date) 결과
    :param channel_url: 채널 주소
    :param fetch_photo_urls: callable(channel_url, first_message_id, photo_message_ids) -> list.
                             None 이면 사진 주소를 수집하지 않고 photo_urls 는 빈 리스트입니다.
    :return: (entries, stats). stats = {'photo_posts': 사진 게시글 수,
                                        'photo_url_missing': 주소를 사진 수만큼 얻지 못한 게시글 수}
    """
    entries = []
    stats = {'photo_posts': 0, 'photo_url_missing': 0}
    for group in groups:
        photo_ids = photo_message_ids(group)
        photo_urls = []
        if photo_ids:
            stats['photo_posts'] += 1
            if fetch_photo_urls is not None:
                photo_urls = fetch_photo_urls(channel_url, group[0].id, photo_ids)
                if len(photo_urls) < len(photo_ids):
                    stats['photo_url_missing'] += 1
        entries.append(build_entry(group, channel_url, photo_urls))
    return entries, stats
