import os
import site
import datetime as dt
from types import SimpleNamespace

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

import telegram_scrap_test as scrap

# 단위테스트 실행 커멘드 (텔레그램·GCS·t.me 접속 없음, config.json 불필요)
# pytest -vs tests/test_telegram_scrap.py

UTC = dt.timezone.utc


def make_message(msg_id, date, *, text='본문', grouped_id=None, photo=False, action=None):
    return SimpleNamespace(
        id=msg_id,
        date=dt.datetime.fromisoformat(date).replace(tzinfo=UTC),
        message=text,
        views=10,
        forwards=1,
        grouped_id=grouped_id,
        action=action,
        media=object() if photo else None,
        web_preview=None,
        photo=object() if photo else None,
        video=None,
        document=None,
    )


class FakeTelegramClient:
    """TelegramClient 대역: iter_messages 는 서버처럼 offset_date 이전·min_id 초과 메시지를 최신 순으로 돌려줍니다."""

    messages = []
    iter_calls = []

    def __init__(self, session, api_id, api_hash):
        self.disconnected = False

    def start(self, phone=None):
        return self

    def get_entity(self, channel_url):
        return SimpleNamespace(title=channel_url)

    def iter_messages(self, channel, offset_date=None, min_id=0):
        FakeTelegramClient.iter_calls.append({'offset_date': offset_date, 'min_id': min_id})
        selected = [m for m in self.messages if m.date < offset_date and m.id > min_id]
        return iter(sorted(selected, key=lambda m: m.id, reverse=True))

    def disconnect(self):
        self.disconnected = True


@pytest.fixture
def fake_client(mocker):
    FakeTelegramClient.messages = []
    FakeTelegramClient.iter_calls = []
    mocker.patch.object(scrap, 'TelegramClient', FakeTelegramClient)
    return FakeTelegramClient


@pytest.fixture
def fake_photo_fetch(mocker):
    calls = []

    def fake_fetch(channel_url, first_id, photo_ids):
        calls.append((channel_url, first_id, photo_ids))
        return [f'https://cdn5.telesco.pe/file/{i}.jpg' for i in photo_ids]

    mocker.patch.object(scrap, 'fetch_photo_urls', fake_fetch)
    return calls


# --- fetch_messages_by_date ---

def test_fetch_merges_albums_and_applies_midnight_margin(fake_client, fake_photo_fetch):
    fake_client.messages = [
        make_message(1, '2026-12-02T23:58:00'),                                  # 조회 구간 밖(이전) -> 순회 종료
        make_message(2, '2026-12-02T23:59:59', grouped_id=100, photo=True),      # 전날 시작 앨범 -> 제외
        make_message(3, '2026-12-03T00:00:01', grouped_id=100, photo=True, text=''),
        make_message(4, '2026-12-03T10:00:00', text='일반 글'),
        make_message(5, '2026-12-03T10:05:00', action=object()),                 # 서비스 메시지 -> 제외
        make_message(6, '2026-12-03T23:59:59', grouped_id=200, photo=True),      # 자정에 걸친 앨범 -> 포함
        make_message(7, '2026-12-04T00:00:01', grouped_id=200, photo=True, text=''),
        make_message(8, '2026-12-04T00:00:30', text='다음날 글'),                  # 다음날 -> 제외
        make_message(9, '2026-12-04T00:05:00', text='구간 밖'),                    # offset_date 이후 -> 서버가 안 줌
    ]

    entries = scrap.fetch_messages_by_date(1, 'hash', 'pn', 'growth_semi', '20261203')

    assert [e['id'] for e in entries] == [6, 4]
    assert entries[0]['message_ids'] == [6, 7]
    assert entries[0]['photo_urls'] == ['https://cdn5.telesco.pe/file/6.jpg', 'https://cdn5.telesco.pe/file/7.jpg']
    assert entries[1]['message_ids'] == [4] and entries[1]['photo_urls'] == []
    assert fake_photo_fetch == [('growth_semi', 6, [6, 7])]
    assert fake_client.iter_calls == [
        {'offset_date': dt.datetime(2026, 12, 4, 0, 1, tzinfo=UTC), 'min_id': 0}
    ]


def test_fetch_uses_repost_min_id(fake_client, fake_photo_fetch):
    fake_client.messages = [make_message(26656, '2026-12-03T01:00:00'), make_message(26657, '2026-12-03T02:00:00')]

    entries = scrap.fetch_messages_by_date(1, 'hash', 'pn', 'aethersemiconductor', '20261203')

    assert [e['id'] for e in entries] == [26657]
    assert fake_client.iter_calls[0]['min_id'] == scrap.REPOST_MAX_IDS['aethersemiconductor']


def test_fetch_include_reposts_ignores_repost_min_id(fake_client, fake_photo_fetch):
    fake_client.messages = [make_message(26656, '2026-11-06T01:00:00'), make_message(26657, '2026-11-06T02:00:00')]

    entries = scrap.fetch_messages_by_date(1, 'hash', 'pn', 'aethersemiconductor', '20261106', include_reposts=True)

    assert [e['id'] for e in entries] == [26657, 26656]
    assert fake_client.iter_calls[0]['min_id'] == 0


def test_fetch_without_photo_urls_still_merges(fake_client, fake_photo_fetch):
    fake_client.messages = [make_message(1, '2026-12-03T01:00:00', grouped_id=5, photo=True),
                            make_message(2, '2026-12-03T01:00:01', grouped_id=5, photo=True, text='')]

    entries = scrap.fetch_messages_by_date(1, 'hash', 'pn', 'growth_semi', '20261203', collect_photo_urls=False)

    assert fake_photo_fetch == []
    assert len(entries) == 1
    assert entries[0]['message_ids'] == [1, 2] and entries[0]['photo_urls'] == []


def test_fetch_error_returns_empty_instead_of_partial(fake_client, mocker):
    fake_client.messages = [make_message(1, '2026-12-03T01:00:00')]
    mocker.patch.object(scrap, 'build_entries', side_effect=RuntimeError('boom'))

    assert scrap.fetch_messages_by_date(1, 'hash', 'pn', 'growth_semi', '20261203') == []


# --- main: 채널별 수집 시작일 ---

@pytest.fixture
def main_mocks(mocker):
    mocker.patch.object(scrap, 'load_config', return_value=(1, 'hash', 'pn'))
    fetch = mocker.patch.object(scrap, 'fetch_messages_by_date', return_value=[{'id': 1}])
    save = mocker.patch.object(scrap, 'save_to_json', return_value=True)
    upload = mocker.patch.object(scrap, 'upload_local_file_to_gcs')
    return fetch, save, upload


def fetched_channels(fetch):
    return [c.kwargs['channel_url'] for c in fetch.call_args_list]


def test_main_skips_channel_before_start_date(main_mocks):
    fetch, save, upload = main_mocks

    scrap.main('20261106', upload_gcs=False)

    assert 'aethersemiconductor' not in fetched_channels(fetch)
    assert len(fetched_channels(fetch)) == len(scrap.CHANNEL_URLS) - 1
    saved_paths = [c.args[1] for c in save.call_args_list]
    assert not any('aethersemiconductor' in p for p in saved_paths)
    upload.assert_not_called()


def test_main_collects_channel_from_start_date(main_mocks):
    fetch, _, _ = main_mocks

    scrap.main('20261107', upload_gcs=False, collect_photo_urls=False)

    assert fetched_channels(fetch) == scrap.CHANNEL_URLS
    assert all(c.kwargs['collect_photo_urls'] is False for c in fetch.call_args_list)


def test_aethersemiconductor_start_date_protects_archive_file():
    assert scrap.CHANNEL_START_DATES['aethersemiconductor'] == '20261107'


# --- main: 채널 지정 · 재게시분 포함(일회성) 옵션 ---

def test_main_skips_photo_urls_by_default(main_mocks):
    """사진 주소는 하루 안에 만료되므로 기본값으로는 수집하지 않습니다(임시)."""
    fetch, _, _ = main_mocks

    scrap.main('20261107', upload_gcs=False)

    assert scrap.COLLECT_PHOTO_URLS_DEFAULT is False
    assert all(c.kwargs['collect_photo_urls'] is False for c in fetch.call_args_list)


def test_main_default_does_not_include_reposts(main_mocks):
    fetch, _, _ = main_mocks

    scrap.main('20261107', upload_gcs=False)

    assert all(c.kwargs['include_reposts'] is False for c in fetch.call_args_list)


def test_main_collects_only_given_channels(main_mocks):
    fetch, save, _ = main_mocks

    scrap.main('20261107', upload_gcs=False, channels=['bumgore', 'growth_semi'])

    assert fetched_channels(fetch) == ['growth_semi', 'bumgore']  # CHANNEL_URLS 순서
    assert [os.path.basename(c.args[1]) for c in save.call_args_list] == [
        'telegram_growth_semi_20261107.json', 'telegram_bumgore_20261107.json']


def test_main_given_channel_still_respects_start_date(main_mocks):
    fetch, save, upload = main_mocks

    scrap.main('20261106', channels=['aethersemiconductor'])

    fetch.assert_not_called()
    save.assert_not_called()
    upload.assert_not_called()


def test_main_include_reposts_collects_archive_day(main_mocks):
    fetch, save, upload = main_mocks

    scrap.main('20261106', upload_gcs=True, channels=['aethersemiconductor'], include_reposts=True)

    assert fetched_channels(fetch) == ['aethersemiconductor']
    assert fetch.call_args.kwargs['include_reposts'] is True
    assert save.call_args.args[1] == os.path.join(
        scrap.OUTPUT_DIR, '20261106', 'telegram_aethersemiconductor_20261106.json')
    upload.assert_called_once()


def test_main_include_reposts_requires_channels(main_mocks):
    fetch, save, _ = main_mocks

    with pytest.raises(SystemExit):
        scrap.main('20261106', include_reposts=True)

    fetch.assert_not_called()
    save.assert_not_called()


def test_main_rejects_unknown_channel(main_mocks):
    fetch, _, _ = main_mocks

    with pytest.raises(SystemExit):
        scrap.main('20261107', channels=['aetherjapanresearch'])

    fetch.assert_not_called()


def test_main_empty_result_does_not_overwrite_file(main_mocks):
    """수집 실패(빈 결과)면 기존 파일을 덮어쓰지 않습니다."""
    fetch, save, upload = main_mocks
    fetch.return_value = []

    scrap.main('20261106', channels=['aethersemiconductor'], include_reposts=True)

    save.assert_not_called()
    upload.assert_not_called()
