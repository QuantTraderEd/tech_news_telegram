import os
import site
import datetime as dt
from types import SimpleNamespace

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import album_merge  # noqa: E402

# 단위테스트 실행 커멘드 (텔레그램 접속 없음)
# pytest -vs tests/test_album_merge.py

UTC = dt.timezone.utc
CHANNEL = 'aethersemiconductor'


def make_message(msg_id, *, date='2026-12-03T23:35:43', text='', views=100, forwards=1,
                 grouped_id=None, kind=None, action=None):
    """
    Telethon 메시지 대역. kind 는 'photo', 'video', 'document', 'web link', 'other media', None 중 하나.
    Telethon 처럼 링크 미리보기 메시지는 photo 도 채워질 수 있어, web_preview 와 photo 를 함께 둡니다.
    """
    flags = {
        'photo': {'photo': object()},
        'video': {'video': object(), 'document': object()},
        'document': {'document': object()},
        'web link': {'web_preview': object(), 'photo': object()},
        'other media': {},
        None: {},
    }[kind]
    return SimpleNamespace(
        id=msg_id,
        date=dt.datetime.fromisoformat(date).replace(tzinfo=UTC),
        message=text,
        views=views,
        forwards=forwards,
        grouped_id=grouped_id,
        action=action,
        media=object() if kind else None,
        web_preview=flags.get('web_preview'),
        photo=flags.get('photo'),
        video=flags.get('video'),
        document=flags.get('document'),
    )


def album_27423():
    """2026-12-03 aethersemiconductor 27423 앨범 (6장, 본문은 첫 메시지, 수집 파일의 조회수·전달수)"""
    views = [3452, 3674, 3817, 3793, 4116, 3892]
    forwards = [21, 20, 20, 20, 20, 20]
    return [
        make_message(27423 + i, text='내년에도 곧 공개한다' if i == 0 else '', views=views[i],
                     forwards=forwards[i], grouped_id=14370727549419973, kind='photo',
                     date='2026-12-03T23:35:44' if i >= 4 else '2026-12-03T23:35:43')
        for i in range(6)
    ]


# --- classify_media ---

@pytest.mark.parametrize('kind, expected', [
    (None, (False, None)),
    ('photo', (True, 'photo')),
    ('video', (True, 'video')),
    ('document', (True, 'document')),
    ('web link', (True, 'web link')),
    ('other media', (True, 'other media')),
])
def test_classify_media(kind, expected):
    assert album_merge.classify_media(make_message(1, kind=kind)) == expected


def test_classify_media_empty_link_preview_is_web_link():
    """링크 미리보기가 비면(WebPageEmpty) Telethon web_preview 는 None 이지만 링크 글로 분류합니다.
    실제 사례: growth_semi 1630, 1647, 1771"""
    message = make_message(1630, kind='other media')
    message.media = SimpleNamespace(webpage=SimpleNamespace(id=0))  # MessageMediaWebPage(webpage=WebPageEmpty)

    assert message.web_preview is None
    assert album_merge.classify_media(message) == (True, 'web link')


def test_classify_media_other_media_without_webpage():
    message = make_message(1, kind='other media')
    message.media = SimpleNamespace(poll=object())  # 예: MessageMediaPoll

    assert album_merge.classify_media(message) == (True, 'other media')


# --- group_messages ---

def test_group_album_and_single_messages_newest_first():
    album = album_27423()
    single_new = make_message(27430, text='새 글')
    single_old = make_message(27422, text='이전 글')
    # 수집 순서(최신 먼저)로 섞어서 넣습니다.
    messages = [single_new] + list(reversed(album)) + [single_old]

    groups = album_merge.group_messages(messages)

    assert [[m.id for m in g] for g in groups] == [
        [27430],
        [27423, 27424, 27425, 27426, 27427, 27428],
        [27422],
    ]


def test_group_two_albums_kept_apart():
    messages = [make_message(10, grouped_id=1), make_message(12, grouped_id=2),
                make_message(11, grouped_id=1), make_message(13, grouped_id=2)]

    groups = album_merge.group_messages(messages)

    assert [[m.id for m in g] for g in groups] == [[12, 13], [10, 11]]


def test_group_empty():
    assert album_merge.group_messages([]) == []


# --- filter_groups_by_date ---

def test_filter_album_crossing_midnight_belongs_to_first_message_date():
    album = [make_message(1, date='2026-12-03T23:59:59', grouped_id=7),
             make_message(2, date='2026-12-04T00:00:01', grouped_id=7)]
    next_day_album = [make_message(3, date='2026-12-04T00:00:01', grouped_id=8),
                      make_message(4, date='2026-12-04T00:00:02', grouped_id=8)]
    groups = album_merge.group_messages(album + next_day_album)

    day3 = album_merge.filter_groups_by_date(groups, dt.date(2026, 12, 3))
    day4 = album_merge.filter_groups_by_date(groups, dt.date(2026, 12, 4))

    assert [[m.id for m in g] for g in day3] == [[1, 2]]
    assert [[m.id for m in g] for g in day4] == [[3, 4]]


# --- photo_message_ids ---

def test_photo_message_ids_only_photos():
    group = [make_message(1, kind='photo'), make_message(2, kind='video'),
             make_message(3, kind='photo'), make_message(4, kind='web link')]

    assert album_merge.photo_message_ids(group) == [1, 3]


# --- build_entry ---

def test_build_entry_album_27423():
    photo_urls = [f'https://cdn5.telesco.pe/file/{i}.jpg' for i in range(6)]
    group = album_merge.group_messages(album_27423())[0]

    entry = album_merge.build_entry(group, CHANNEL, photo_urls)

    assert entry == {
        'id': 27423,
        'date': '2026-12-03T23:35:43+00:00',
        'text': '내년에도 곧 공개한다',
        'views': 4116,
        'forwards': 21,
        'url': 'https://t.me/aethersemiconductor/27423',
        'has_media': True,
        'media_type': 'photo',
        'message_ids': [27423, 27424, 27425, 27426, 27427, 27428],
        'photo_urls': photo_urls,
    }


def test_build_entry_keeps_existing_field_order():
    entry = album_merge.build_entry([make_message(1)], CHANNEL)

    assert list(entry) == ['id', 'date', 'text', 'views', 'forwards', 'url', 'has_media', 'media_type',
                           'message_ids', 'photo_urls']


@pytest.mark.parametrize('kind', [None, 'photo', 'video', 'document', 'web link', 'other media'])
def test_build_entry_single_message_matches_previous_output(kind):
    """앨범이 아닌 메시지는 기존 수집 스크립트가 만들던 값에 새 필드 2개만 더해집니다."""
    message = make_message(26700, date='2026-11-10T01:02:03', text='본문', views=1234, forwards=5, kind=kind)
    has_media, media_type = album_merge.classify_media(message)
    previous = {  # 변경 전 수집 스크립트(당시 telegram_scrap_test.py, 현 telegram_scrap_run.py)의 msg_dict
        'id': message.id,
        'date': message.date.isoformat(),
        'text': message.message or "",
        'views': message.views,
        'forwards': message.forwards,
        'url': f"https://t.me/{CHANNEL}/{message.id}",
        'has_media': has_media,
        'media_type': media_type,
    }

    entry = album_merge.build_entry([message], CHANNEL)

    assert entry == {**previous, 'message_ids': [26700], 'photo_urls': []}


def test_build_entry_text_on_second_message():
    """본문이 첫 메시지가 아닌 곳에 있는 앨범 (실제 사례: aethersemiconductor 26854~26855)"""
    group = [make_message(26854, text='', grouped_id=1, kind='photo'),
             make_message(26855, text='본문입니다', grouped_id=1, kind='photo')]

    entry = album_merge.build_entry(group, CHANNEL)

    assert entry['id'] == 26854
    assert entry['url'] == 'https://t.me/aethersemiconductor/26854'
    assert entry['text'] == '본문입니다'


def test_build_entry_without_text():
    group = [make_message(1, text='', grouped_id=1, kind='photo'),
             make_message(2, text=None, grouped_id=1, kind='photo')]

    assert album_merge.build_entry(group, CHANNEL)['text'] == ''


def test_build_entry_joins_several_texts_in_id_order():
    group = [make_message(1, text='첫째', grouped_id=1, kind='photo'),
             make_message(2, text='  ', grouped_id=1, kind='photo'),
             make_message(3, text='셋째', grouped_id=1, kind='photo')]

    assert album_merge.build_entry(group, CHANNEL)['text'] == '첫째\n\n셋째'


def test_build_entry_views_forwards_none_handling():
    partial = [make_message(1, views=None, forwards=None, grouped_id=1),
               make_message(2, views=7, forwards=None, grouped_id=1)]
    all_none = [make_message(3, views=None, forwards=None)]

    assert album_merge.build_entry(partial, CHANNEL)['views'] == 7
    assert album_merge.build_entry(partial, CHANNEL)['forwards'] is None
    assert album_merge.build_entry(all_none, CHANNEL)['views'] is None


def test_build_entry_mixed_album_uses_first_message_media_type():
    group = [make_message(1, grouped_id=1, kind='video'), make_message(2, grouped_id=1, kind='photo')]

    entry = album_merge.build_entry(group, CHANNEL, ['https://cdn5.telesco.pe/file/2.jpg'])

    assert entry['media_type'] == 'video'
    assert entry['photo_urls'] == ['https://cdn5.telesco.pe/file/2.jpg']


def test_build_entry_copies_photo_urls():
    photo_urls = ['u']
    entry = album_merge.build_entry([make_message(1, kind='photo')], CHANNEL, photo_urls)
    photo_urls.append('x')

    assert entry['photo_urls'] == ['u']


# --- build_entries ---

def test_build_entries_fetches_only_photo_groups():
    calls = []

    def fake_fetch(channel_url, first_id, photo_ids):
        calls.append((channel_url, first_id, photo_ids))
        return [f'u{i}' for i in photo_ids]

    groups = album_merge.group_messages(
        album_27423() + [make_message(27430, text='텍스트'), make_message(27431, kind='web link')]
    )

    entries, stats = album_merge.build_entries(groups, CHANNEL, fake_fetch)

    assert calls == [(CHANNEL, 27423, [27423, 27424, 27425, 27426, 27427, 27428])]
    assert [e['id'] for e in entries] == [27431, 27430, 27423]
    assert entries[2]['photo_urls'] == [f'u{i}' for i in range(27423, 27429)]
    assert entries[0]['photo_urls'] == [] and entries[1]['photo_urls'] == []
    assert stats == {'photo_posts': 1, 'photo_url_missing': 0}


def test_build_entries_counts_missing_urls():
    groups = album_merge.group_messages([
        make_message(1, kind='photo'),                                                   # 실패: 0/1
        make_message(2, kind='photo', grouped_id=9), make_message(3, kind='photo', grouped_id=9),  # 일부: 1/2
        make_message(4, kind='photo'),                                                   # 성공: 1/1
    ])
    results = {1: [], 2: ['u2'], 4: ['u4']}

    entries, stats = album_merge.build_entries(groups, CHANNEL, lambda ch, first_id, ids: results[first_id])

    assert {e['id']: e['photo_urls'] for e in entries} == {4: ['u4'], 2: ['u2'], 1: []}
    assert stats == {'photo_posts': 3, 'photo_url_missing': 2}


def test_build_entries_without_fetcher_keeps_photo_urls_empty():
    groups = album_merge.group_messages(album_27423())

    entries, stats = album_merge.build_entries(groups, CHANNEL, None)

    assert entries[0]['photo_urls'] == []
    assert entries[0]['message_ids'] == [27423, 27424, 27425, 27426, 27427, 27428]
    assert stats == {'photo_posts': 1, 'photo_url_missing': 0}
