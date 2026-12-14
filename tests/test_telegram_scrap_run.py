import os
import sys
import copy
import json
import site
import datetime as dt
import subprocess
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import ServiceUnavailable

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

import telegram_scrap_run as scrap  # noqa: E402
from fake_gcs import FakeBucket  # noqa: E402
from src.telegram_session import TelegramConfig, TelegramSetupError  # noqa: E402
from src.gemini_summarizer import SummaryResult, SummaryStatus, SummarizerSetupError  # noqa: E402

# 단위테스트 실행 커멘드 (텔레그램·GCS·t.me 접속 없음, config.json 불필요)
# pytest -vs tests/test_telegram_scrap_run.py

UTC = dt.timezone.utc
KST = dt.timezone(dt.timedelta(hours=9))

FILE_CONFIG = TelegramConfig(api_id=1, api_hash='hash', phone='pn')
STRING_CONFIG = TelegramConfig(api_id=1, api_hash='hash', session_string='SESSION')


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


class FakeClient:
    """TelegramClient 대역: iter_messages 는 서버처럼 offset_date 이전·min_id 초과 메시지를 최신 순으로 돌려줍니다."""

    def __init__(self, messages=(), authorized=True, entity_errors=None):
        self.messages = list(messages)
        self.authorized = authorized
        self.entity_errors = entity_errors or {}
        self.iter_calls = []
        self.entity_calls = []
        self.connected = self.started = self.disconnected = False

    def connect(self):
        self.connected = True

    def is_user_authorized(self):
        return self.authorized

    def start(self, phone=None):
        self.started = True
        return self

    def get_entity(self, channel_url):
        self.entity_calls.append(channel_url)
        if channel_url in self.entity_errors:
            raise self.entity_errors[channel_url]
        return SimpleNamespace(title=channel_url, username=channel_url)

    def iter_messages(self, channel, offset_date=None, min_id=0):
        self.iter_calls.append({'offset_date': offset_date, 'min_id': min_id})
        selected = [m for m in self.messages if m.date < offset_date and m.id > min_id]
        return iter(sorted(selected, key=lambda m: m.id, reverse=True))

    def disconnect(self):
        self.disconnected = True


@pytest.fixture
def fake_photo_fetch(mocker):
    calls = []

    def fake_fetch(channel_url, first_id, photo_ids):
        calls.append((channel_url, first_id, photo_ids))
        return [f'https://cdn5.telesco.pe/file/{i}.jpg' for i in photo_ids]

    mocker.patch.object(scrap, 'fetch_photo_urls', fake_fetch)
    return calls


def fetch(client, channel_url, date_str, **kwargs):
    return scrap.fetch_messages_by_date(client, client.get_entity(channel_url), channel_url, date_str, **kwargs)


# --- fetch_messages_by_date ---

def test_fetch_merges_albums_and_applies_midnight_margin(fake_photo_fetch):
    client = FakeClient([
        make_message(1, '2026-12-02T23:58:00'),                                  # 조회 구간 밖(이전) -> 순회 종료
        make_message(2, '2026-12-02T23:59:59', grouped_id=100, photo=True),      # 전날 시작 앨범 -> 제외
        make_message(3, '2026-12-03T00:00:01', grouped_id=100, photo=True, text=''),
        make_message(4, '2026-12-03T10:00:00', text='일반 글'),
        make_message(5, '2026-12-03T10:05:00', action=object()),                 # 서비스 메시지 -> 제외
        make_message(6, '2026-12-03T23:59:59', grouped_id=200, photo=True),      # 자정에 걸친 앨범 -> 포함
        make_message(7, '2026-12-04T00:00:01', grouped_id=200, photo=True, text=''),
        make_message(8, '2026-12-04T00:00:30', text='다음날 글'),                  # 다음날 -> 제외
        make_message(9, '2026-12-04T00:05:00', text='구간 밖'),                    # offset_date 이후 -> 서버가 안 줌
    ])

    entries = fetch(client, 'growth_semi', '20261203')

    assert [e['id'] for e in entries] == [6, 4]
    assert entries[0]['message_ids'] == [6, 7]
    assert entries[0]['photo_urls'] == ['https://cdn5.telesco.pe/file/6.jpg', 'https://cdn5.telesco.pe/file/7.jpg']
    assert entries[1]['message_ids'] == [4] and entries[1]['photo_urls'] == []
    assert fake_photo_fetch == [('growth_semi', 6, [6, 7])]
    assert client.iter_calls == [
        {'offset_date': dt.datetime(2026, 12, 4, 0, 1, tzinfo=UTC), 'min_id': 0}
    ]


def test_fetch_uses_repost_min_id(fake_photo_fetch):
    client = FakeClient([make_message(26656, '2026-12-03T01:00:00'), make_message(26657, '2026-12-03T02:00:00')])

    entries = fetch(client, 'aethersemiconductor', '20261203')

    assert [e['id'] for e in entries] == [26657]
    assert client.iter_calls[0]['min_id'] == scrap.REPOST_MAX_IDS['aethersemiconductor']


def test_fetch_include_reposts_ignores_repost_min_id(fake_photo_fetch):
    client = FakeClient([make_message(26656, '2026-11-06T01:00:00'), make_message(26657, '2026-11-06T02:00:00')])

    entries = fetch(client, 'aethersemiconductor', '20261106', include_reposts=True)

    assert [e['id'] for e in entries] == [26657, 26656]
    assert client.iter_calls[0]['min_id'] == 0


def test_fetch_without_photo_urls_still_merges(fake_photo_fetch):
    client = FakeClient([make_message(1, '2026-12-03T01:00:00', grouped_id=5, photo=True),
                         make_message(2, '2026-12-03T01:00:01', grouped_id=5, photo=True, text='')])

    entries = fetch(client, 'growth_semi', '20261203', collect_photo_urls=False)

    assert fake_photo_fetch == []
    assert len(entries) == 1
    assert entries[0]['message_ids'] == [1, 2] and entries[0]['photo_urls'] == []


def test_fetch_error_is_raised_not_returned_as_empty(mocker):
    """오류를 빈 결과(글 없음)와 구분할 수 있도록 그대로 올립니다."""
    client = FakeClient([make_message(1, '2026-12-03T01:00:00')])
    mocker.patch.object(scrap, 'build_entries', side_effect=RuntimeError('boom'))

    with pytest.raises(RuntimeError):
        fetch(client, 'growth_semi', '20261203')


# --- 일자 정하기 ---

def test_utc_today_uses_utc_date():
    """UTC 일자는 한국 시간 09:00 에 바뀝니다."""
    assert scrap.utc_today(dt.datetime(2026, 12, 9, 8, 30, tzinfo=KST)) == dt.date(2026, 12, 8)
    assert scrap.utc_today(dt.datetime(2026, 12, 9, 9, 5, tzinfo=KST)) == dt.date(2026, 12, 9)


def test_recent_days_gives_yesterday_and_today():
    assert scrap.resolve_target_dates(recent_days=2, today=dt.date(2026, 12, 8)) == ['20261207', '20261208']


def test_recent_days_crosses_month_and_year():
    assert scrap.resolve_target_dates(recent_days=2, today=dt.date(2027, 1, 1)) == ['20261231', '20270101']


def test_default_date_is_today_and_explicit_date_is_kept():
    assert scrap.resolve_target_dates(today=dt.date(2026, 12, 8)) == ['20261208']
    assert scrap.resolve_target_dates('20261205', today=dt.date(2026, 12, 8)) == ['20261205']


@pytest.mark.parametrize('date_str, recent_days', [
    ('20261205', 2),        # 함께 쓸 수 없음
    (None, 0),              # 1 이상
    ('2026-12-05', None),   # 형식
    ('20261332', None),     # 없는 날짜
    ('2026125', None),      # 자릿수
])
def test_resolve_target_dates_rejects_bad_input(date_str, recent_days):
    with pytest.raises(scrap.UsageError):
        scrap.resolve_target_dates(date_str, recent_days, today=dt.date(2026, 12, 8))


# --- main: 공통 대역 ---

@pytest.fixture(autouse=True)
def no_real_gcs_or_gemini(mocker):
    """실제 GCS 클라이언트와 Gemini 요약기를 만들지 못하게 막습니다. 필요한 테스트는 대역으로 바꿔 씁니다."""
    def forbidden(*args, **kwargs):
        raise AssertionError('단위 테스트에서 실제 GCS 클라이언트나 Gemini 요약기를 만들면 안 됩니다')

    mocker.patch.object(scrap, 'default_bucket', side_effect=forbidden)
    mocker.patch.object(scrap, 'create_summarizer', side_effect=forbidden)


class FakeSummarizer:
    """
    GeminiSummarizer 대역: 정해 둔 결과를 차례로 돌려주고, 없으면 성공합니다.
    부를 때 텔레그램 연결 상태를 기록합니다.
    """

    def __init__(self, client=None, results=()):
        self.client = client
        self.results = list(results)
        self.calls = []

    def clock(self):
        return 0.0

    def summarize(self, text, deadline=None):
        self.calls.append({'text': text, 'deadline': deadline,
                           'disconnected': getattr(self.client, 'disconnected', None)})
        if self.results:
            return self.results.pop(0)
        return SummaryResult(SummaryStatus.OK, summary=f'* 요약 {len(self.calls)}\n* 둘\n* 셋', attempts=1, elapsed=1.0)


@pytest.fixture
def runner(mocker, monkeypatch, tmp_path):
    monkeypatch.delenv('TELE_SESSION', raising=False)   # 수동 실행 경로로 고정
    monkeypatch.setattr(scrap, 'OUTPUT_DIR', str(tmp_path / 'data'))   # 이전 판(로컬)을 저장소 data/ 에서 읽지 않도록
    client = FakeClient()
    load = mocker.patch.object(scrap, 'load_config', return_value=FILE_CONFIG)
    create = mocker.patch.object(scrap, 'create_client', return_value=client)
    fetch_mock = mocker.patch.object(scrap, 'fetch_messages_by_date', return_value=[{'id': 1}])
    save = mocker.patch.object(scrap, 'save_to_json')
    upload = mocker.patch.object(scrap, 'upload_local_file_to_gcs', return_value=0)
    mocker.patch.object(scrap, 'utc_today', return_value=dt.date(2026, 12, 8))
    bucket = FakeBucket()
    default_bucket = mocker.patch.object(scrap, 'default_bucket', return_value=bucket)
    summarizer = FakeSummarizer(client)
    create_summarizer = mocker.patch.object(scrap, 'create_summarizer', return_value=summarizer)
    return SimpleNamespace(client=client, load=load, create=create, fetch=fetch_mock, save=save, upload=upload,
                           bucket=bucket, default_bucket=default_bucket, summarizer=summarizer,
                           create_summarizer=create_summarizer)


def fetched(fetch_mock):
    """fetch_messages_by_date 호출의 (채널, 일자) 목록"""
    return [(c.args[2], c.args[3]) for c in fetch_mock.call_args_list]


def fetched_channels(fetch_mock):
    return [channel for channel, _ in fetched(fetch_mock)]


# --- main: 채널별 수집 시작일 ---

def test_main_skips_channel_before_start_date(runner):
    assert scrap.main(['20261106', '--no-upload-gcs']) == 0

    assert 'aethersemiconductor' not in fetched_channels(runner.fetch)
    assert 'aethersemiconductor' not in runner.client.entity_calls   # 건너뛴 채널은 조회하지 않음
    assert len(fetched_channels(runner.fetch)) == len(scrap.CHANNEL_URLS) - 1
    saved_paths = [c.args[1] for c in runner.save.call_args_list]
    assert not any('aethersemiconductor' in p for p in saved_paths)
    runner.upload.assert_not_called()


def test_main_collects_channel_from_start_date(runner):
    assert scrap.main(['20261107', '--no-upload-gcs', '--no-photo-urls']) == 0

    assert fetched_channels(runner.fetch) == scrap.CHANNEL_URLS
    assert all(c.kwargs['collect_photo_urls'] is False for c in runner.fetch.call_args_list)


def test_aethersemiconductor_start_date_protects_archive_file():
    assert scrap.CHANNEL_START_DATES['aethersemiconductor'] == '20261107'


def test_recent_days_never_reaches_protected_archive_day(runner):
    """배치(--recent-days 2)는 최근 2일만 수집하므로 2026-11-06 파일에 닿지 않습니다."""
    assert scrap.main(['--recent-days', '2']) == 0

    assert {date for _, date in fetched(runner.fetch)} == {'20261207', '20261208'}


# --- main: 채널 지정 · 재게시분 포함(일회성) 옵션 ---

def test_main_skips_photo_urls_by_default(runner):
    """사진 주소는 하루 안에 만료되므로 기본값으로는 수집하지 않습니다(임시)."""
    scrap.main(['20261107', '--no-upload-gcs'])

    assert scrap.COLLECT_PHOTO_URLS_DEFAULT is False
    assert all(c.kwargs['collect_photo_urls'] is False for c in runner.fetch.call_args_list)


def test_main_default_does_not_include_reposts(runner):
    scrap.main(['20261107', '--no-upload-gcs'])

    assert all(c.kwargs['include_reposts'] is False for c in runner.fetch.call_args_list)


def test_main_collects_only_given_channels(runner):
    scrap.main(['20261107', '--no-upload-gcs', '--channels', 'bumgore', 'growth_semi'])

    assert fetched_channels(runner.fetch) == ['growth_semi', 'bumgore']  # CHANNEL_URLS 순서
    assert [os.path.basename(c.args[1]) for c in runner.save.call_args_list] == [
        'telegram_growth_semi_20261107.json', 'telegram_bumgore_20261107.json']


def test_main_given_channel_still_respects_start_date(runner):
    assert scrap.main(['20261106', '--channels', 'aethersemiconductor']) == 0

    runner.fetch.assert_not_called()
    runner.save.assert_not_called()
    runner.upload.assert_not_called()
    assert runner.client.entity_calls == []


def test_main_include_reposts_collects_archive_day(runner):
    assert scrap.main(['--date', '20261106', '--channels', 'aethersemiconductor', '--include-reposts']) == 0

    assert fetched(runner.fetch) == [('aethersemiconductor', '20261106')]
    assert runner.fetch.call_args.kwargs['include_reposts'] is True
    expected_path = os.path.join(scrap.OUTPUT_DIR, '20261106', 'telegram_aethersemiconductor_20261106.json')
    assert runner.save.call_args.args[1] == expected_path
    runner.upload.assert_called_once_with(local_file_path=expected_path, bucket_name='gcs-private-pjt-data',
                                          gcs_base_path='news_data', date_str='20261106')


def test_main_include_reposts_requires_channels(runner):
    assert scrap.main(['20261106', '--include-reposts']) == 1

    runner.create.assert_not_called()
    runner.fetch.assert_not_called()
    runner.save.assert_not_called()


def test_main_rejects_unknown_channel(runner):
    assert scrap.main(['20261107', '--channels', 'aetherjapanresearch']) == 1

    runner.create.assert_not_called()
    runner.fetch.assert_not_called()


@pytest.mark.parametrize('argv', [
    ['--date', '2026-12-08'],
    ['--recent-days', '2', '--date', '20261208'],
    ['20261208', '--recent-days', '2'],
    ['--recent-days', '0'],
])
def test_main_bad_dates_exit_1_without_connecting(runner, argv):
    assert scrap.main(argv) == 1

    runner.load.assert_not_called()
    runner.create.assert_not_called()


def test_main_empty_result_does_not_overwrite_file(runner):
    """그 일자에 글이 없으면 파일을 만들지 않고, 실패로 세지 않습니다."""
    runner.fetch.return_value = []

    assert scrap.main(['20261106', '--channels', 'aethersemiconductor', '--include-reposts']) == 0

    runner.save.assert_not_called()
    runner.upload.assert_not_called()


# --- main: 연결 한 번 ---

def test_main_connects_once_and_resolves_each_channel_once(runner):
    assert scrap.main(['--recent-days', '2']) == 0

    runner.create.assert_called_once()
    assert runner.client.entity_calls == scrap.CHANNEL_URLS
    assert fetched(runner.fetch) == [(c, d) for c in scrap.CHANNEL_URLS for d in ('20261207', '20261208')]
    assert runner.upload.call_count == 2 * len(scrap.CHANNEL_URLS)
    assert runner.client.disconnected


def test_main_with_file_session_uses_start(runner):
    assert scrap.main(['20261208', '--channels', 'bumgore']) == 0

    assert runner.client.started and not runner.client.connected


def test_main_with_session_string_does_not_call_start(runner):
    runner.load.return_value = STRING_CONFIG

    assert scrap.main(['20261208', '--channels', 'bumgore']) == 0

    assert runner.client.connected and not runner.client.started


def test_main_unauthorized_session_exits_1_without_waiting_for_input(runner):
    runner.load.return_value = STRING_CONFIG
    runner.client.authorized = False

    assert scrap.main(['--recent-days', '2']) == 1

    assert not runner.client.started
    runner.fetch.assert_not_called()
    assert runner.client.disconnected


def test_main_config_error_exits_1(runner):
    runner.load.side_effect = TelegramSetupError("설정 파일이 없습니다.")

    assert scrap.main(['--recent-days', '2']) == 1

    runner.create.assert_not_called()


def test_main_connection_error_exits_1(runner, mocker):
    mocker.patch.object(runner.client, 'start', side_effect=ConnectionError('network down'))

    assert scrap.main(['20261208']) == 1

    runner.fetch.assert_not_called()
    assert runner.client.disconnected


# --- main: 실패 처리와 종료 코드 ---

def test_main_one_channel_failure_continues_and_exits_1(runner):
    def fetch_side_effect(client, channel, channel_url, date_str, **kwargs):
        if channel_url == 'bornlupin' and date_str == '20261208':
            raise RuntimeError('FloodWait 3600')
        return [{'id': 1}]

    runner.fetch.side_effect = fetch_side_effect

    assert scrap.main(['--recent-days', '2']) == 1

    assert len(runner.fetch.call_args_list) == 2 * len(scrap.CHANNEL_URLS)  # 나머지는 계속 수집
    saved_names = [os.path.basename(c.args[1]) for c in runner.save.call_args_list]
    assert 'telegram_bornlupin_20261208.json' not in saved_names           # 실패한 일자는 저장하지 않음
    assert 'telegram_bornlupin_20261207.json' in saved_names
    assert len(saved_names) == 2 * len(scrap.CHANNEL_URLS) - 1


def test_main_entity_failure_marks_channel_failed_and_continues(runner):
    runner.client.entity_errors = {'kkkontemp': ValueError('No user has "kkkontemp" as username')}

    assert scrap.main(['--recent-days', '2']) == 1

    assert 'kkkontemp' not in fetched_channels(runner.fetch)
    assert len(fetched(runner.fetch)) == 2 * (len(scrap.CHANNEL_URLS) - 1)


@pytest.mark.parametrize('upload_effect', [
    RuntimeError('503 Service Unavailable'),   # 업로드 예외
    1,                                         # 반환 코드 1: 로컬 파일 없음
])
def test_main_upload_failure_counts_as_failure_and_continues(runner, upload_effect):
    runner.upload.side_effect = [upload_effect] + [0] * len(scrap.CHANNEL_URLS)

    assert scrap.main(['20261208']) == 1

    assert runner.upload.call_count == len(scrap.CHANNEL_URLS)   # 첫 실패 뒤에도 남은 채널을 계속 수집


def test_main_success_exits_0(runner):
    assert scrap.main(['20261208']) == 0


# --- 결과 집계 ---

def test_collect_result_counts_and_summary(mocker):
    client = FakeClient(entity_errors={'kkkontemp': ValueError('없는 채널')})
    mocker.patch.object(scrap, 'save_to_json')

    def fake_fetch(client, channel, channel_url, date_str, **kwargs):
        return [] if channel_url == 'bumgore' else [{'id': 1}, {'id': 2}]

    mocker.patch.object(scrap, 'fetch_messages_by_date', side_effect=fake_fetch)

    result = scrap.collect(client, ['aethersemiconductor', 'bumgore', 'kkkontemp', 'growth_semi'],
                           ['20261106', '20261107'], upload_gcs=False)

    assert result.count(scrap.SKIPPED) == 1       # aethersemiconductor 20261106
    assert result.count(scrap.SAVED) == 3         # aethersemiconductor 20261107, growth_semi 2일
    assert result.count(scrap.EMPTY) == 2         # bumgore 2일
    assert result.count(scrap.FAILED) == 2        # kkkontemp 2일
    assert result.posts == 6
    assert not result.ok
    assert [(f.channel, f.date) for f in result.failures] == [('kkkontemp', '20261106'), ('kkkontemp', '20261107')]
    assert 'ValueError' in result.failures[0].error
    assert result.summary() == ("📊 수집 요약: 일자 2개(20261106, 20261107), "
                                "채널·일자 8건 중 저장 3 · 글 없음 2 · 건너뜀 1 · 실패 2, 게시글 6건")


def test_collect_writes_json_file(tmp_path, mocker, fake_photo_fetch):
    """실제 파일 저장: data/{일자}/telegram_{채널}_{일자}.json"""
    mocker.patch.object(scrap, 'OUTPUT_DIR', str(tmp_path))
    client = FakeClient([make_message(10, '2026-12-08T01:00:00', text='한글 본문')])

    result = scrap.collect(client, ['growth_semi'], ['20261208'], upload_gcs=False)

    assert result.ok and result.posts == 1
    with open(tmp_path / '20261208' / 'telegram_growth_semi_20261208.json', encoding='utf-8') as f:
        data = json.load(f)
    assert [e['id'] for e in data] == [10] and data[0]['text'] == '한글 본문'


# --- 배치 실행: 잠금과 알림 ---

NOW = dt.datetime(2026, 12, 8, 23, 0, 5, tzinfo=UTC)   # 2026-12-09 08:00 KST
BATCH_ENV = {'TELE_SESSION': 'SESSION', 'CLOUD_RUN_EXECUTION': 'tech-news-telegram-x7k2p',
             'CLOUD_RUN_TASK_ATTEMPT': '0'}


@pytest.fixture
def batch(runner):
    runner.load.return_value = STRING_CONFIG
    bucket = FakeBucket(clock=lambda: NOW)
    sent = []

    def run(argv, send=sent.append, env=BATCH_ENV):
        return scrap.run_batch(argv, env=env, bucket=bucket, send=send, clock=lambda: NOW)

    return SimpleNamespace(runner=runner, bucket=bucket, sent=sent, run=run)


def batch_state(bucket):
    return json.loads(bucket.objects[scrap.STATE_BLOB_NAME]['data'])


def put_lock(bucket, run_id, minutes_ago):
    started = NOW - dt.timedelta(minutes=minutes_ago)
    bucket.put(scrap.LOCK_BLOB_NAME, json.dumps({'run_id': run_id, 'started_at': started.isoformat(), 'token': 't'}),
               updated=started)


def test_main_uses_batch_path_only_with_session_string(runner, mocker):
    run_batch = mocker.patch.object(scrap, 'run_batch', return_value=7)

    assert scrap.main(['--recent-days', '2'], env={'TELE_SESSION': 'S'}) == 7
    run_batch.assert_called_once_with(['--recent-days', '2'], env={'TELE_SESSION': 'S'})

    assert scrap.main(['20261208', '--channels', 'bumgore'], env={'TELE_SESSION': ' \n'}) == 0   # 빈 값은 수동 실행
    run_batch.assert_called_once()


def test_batch_success_records_state_releases_lock_and_sends_nothing(batch):
    assert batch.run(['--recent-days', '2']) == 0

    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects
    last_run = batch_state(batch.bucket)['last_run']
    assert last_run['run_id'] == 'tech-news-telegram-x7k2p' and last_run['result'] == 'success'
    assert batch.sent == []


def test_batch_failure_is_notified(batch):
    def fetch_side_effect(client, channel, channel_url, date_str, **kwargs):
        if channel_url == 'bornlupin' and date_str == '20261208':
            raise RuntimeError('FloodWaitError 3600')
        return [{'id': 1}]

    batch.runner.fetch.side_effect = fetch_side_effect

    assert batch.run(['--recent-days', '2']) == 1

    text = batch.sent[0]
    assert text.startswith('#### ❌ 텔레그램 수집 실패 (2026-12-09 08:00 KST)')
    assert '- 실패 1개 채널: `bornlupin` (20261208) RuntimeError: FloodWaitError 3600' in text
    assert f'- 성공 {len(scrap.CHANNEL_URLS) - 1}개 채널, 게시글 {2 * len(scrap.CHANNEL_URLS) - 1}건' in text
    assert text.endswith('- 실행: `tech-news-telegram-x7k2p`')
    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects


def test_batch_skips_when_another_run_holds_lock(batch):
    put_lock(batch.bucket, 'tech-news-telegram-other', minutes_ago=5)
    before = dict(batch.bucket.objects[scrap.LOCK_BLOB_NAME])

    assert batch.run(['--recent-days', '2']) == 0

    batch.runner.create.assert_not_called()
    assert batch.bucket.objects[scrap.LOCK_BLOB_NAME] == before
    assert scrap.STATE_BLOB_NAME not in batch.bucket.objects   # 건너뛴 실행은 상태를 쓰지 않음
    assert batch.sent == []


def test_batch_takes_over_stale_lock_and_notifies(batch):
    put_lock(batch.bucket, 'tech-news-telegram-old', minutes_ago=40)

    assert batch.run(['--recent-days', '2']) == 0

    assert len(batch.sent) == 1 and batch.sent[0].startswith('#### ⚠️ 텔레그램 수집 비정상 종료')
    assert '`tech-news-telegram-old`' in batch.sent[0]
    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects


@pytest.mark.parametrize('argv, reason', [
    (['--date', '2026-12-08'], '실행 인자 오류: 날짜 형식이 잘못되었습니다'),
    (['--bogus'], '실행 인자 오류: unrecognized arguments: --bogus'),
    (['--recent-days', 'two'], "실행 인자 오류: argument --recent-days: invalid int value: 'two'"),
])
def test_batch_argument_errors_are_notified(batch, argv, reason):
    assert batch.run(argv) == 1   # argparse 오류도 종료(SystemExit)하지 않고 알림으로

    batch.runner.create.assert_not_called()
    assert f'- 수집을 시작하지 못했습니다: {reason}' in batch.sent[0]
    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects


def test_batch_unauthorized_session_is_notified(batch):
    batch.runner.client.authorized = False

    assert batch.run(['--recent-days', '2']) == 1

    assert '세션 문자열이 인증되지 않았습니다' in batch.sent[0]


def test_batch_unexpected_error_is_notified_and_lock_released(batch, mocker):
    mocker.patch.object(scrap, 'collect', side_effect=KeyError('bug'))

    assert batch.run(['--recent-days', '2']) == 1

    assert "예상하지 못한 오류: KeyError: 'bug'" in batch.sent[0]
    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects
    assert batch.runner.client.disconnected


def test_batch_send_failure_keeps_exit_code_and_stores_notice(batch):
    def offline(text):
        raise RuntimeError('Mattermost 꺼짐')

    batch.runner.fetch.side_effect = RuntimeError('boom')
    assert batch.run(['--recent-days', '2'], send=offline) == 1
    assert [n['kind'] for n in batch_state(batch.bucket)['pending']] == ['failure']

    batch.runner.fetch.side_effect = None
    assert batch.run(['--recent-days', '2'], send=offline) == 0   # 알림 실패는 종료 코드를 바꾸지 않음
    assert [n['kind'] for n in batch_state(batch.bucket)['pending']] == ['failure', 'recovery']


def test_batch_without_webhook_stores_notices(batch):
    batch.runner.fetch.side_effect = RuntimeError('boom')

    assert scrap.run_batch(['--recent-days', '2'], env=BATCH_ENV, bucket=batch.bucket, send=None,
                           clock=lambda: NOW) == 1

    assert [n['kind'] for n in batch_state(batch.bucket)['pending']] == ['failure']


def test_batch_lock_error_exits_1_without_collecting_and_notifies_directly(batch):
    def gcs_down(op, name):
        raise ServiceUnavailable('gcs down')

    batch.bucket.hooks.append(gcs_down)

    assert batch.run(['--recent-days', '2']) == 1

    batch.runner.create.assert_not_called()
    batch.runner.fetch.assert_not_called()
    assert len(batch.sent) == 1
    assert '- 수집을 시작하지 못했습니다: 실행 잠금을 얻지 못했습니다: ServiceUnavailable: 503 gcs down' in batch.sent[0]
    assert batch.bucket.objects == {}   # 상태 파일은 쓰지 않음


def test_batch_lock_error_send_failure_does_not_raise(batch):
    def gcs_down(op, name):
        raise ServiceUnavailable('gcs down')

    def offline(text):
        raise RuntimeError('Mattermost 꺼짐')

    batch.bucket.hooks.append(gcs_down)

    assert batch.run(['--recent-days', '2'], send=offline) == 1


def test_batch_help_releases_lock(batch):
    with pytest.raises(SystemExit) as exc_info:
        batch.run(['--help'])

    assert exc_info.value.code == 0
    assert scrap.LOCK_BLOB_NAME not in batch.bucket.objects


def test_batch_run_id():
    assert scrap.batch_run_id(BATCH_ENV) == ('tech-news-telegram-x7k2p', 0)
    assert scrap.batch_run_id({**BATCH_ENV, 'CLOUD_RUN_TASK_ATTEMPT': '1'}) == ('tech-news-telegram-x7k2p', 1)
    run_id, attempt = scrap.batch_run_id({'CLOUD_RUN_TASK_ATTEMPT': 'x'})
    assert run_id.startswith('local-') and attempt == 0


# --- 긴 게시글 요약: 이어 붙이기와 요약 단계 ---

SUMMARY = '* 첫째 요점\n* 둘째 요점\n* 셋째 요점'


def long_entry(entry_id, tag='', **extra):
    """URL 을 뺀 본문이 요약 기준(700자) 이상인 요약 대상 항목"""
    entry = {'id': entry_id, 'date': '2026-12-08T01:00:00+00:00', 'text': tag + '가' * 1000}
    entry.update(extra)
    return entry


def fetch_by_channel(posts):
    """채널마다 호출할 때마다 새 항목 리스트를 돌려주는 fetch 대역. 지정하지 않은 채널은 짧은 글 하나입니다."""
    def fake(client, channel, channel_url, date_str, **kwargs):
        return copy.deepcopy(posts.get(channel_url, [{'id': 1, 'text': '짧은 글'}]))
    return fake


def snapshot_saves(runner):
    """save_to_json 호출마다 (파일 이름, 그때의 항목 복사본)을 남깁니다."""
    saves = []
    runner.save.side_effect = lambda data, path: saves.append((os.path.basename(path), copy.deepcopy(data)))
    return saves


def run_execute(argv) -> scrap.RunOutcome:
    return scrap.execute(scrap.parse_args(argv))


def test_summary_runs_after_disconnect_and_only_changed_file_is_saved_again(runner):
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2, 'a'), {'id': 1, 'text': '짧은 글'}]})
    saves = snapshot_saves(runner)

    outcome = run_execute(['20261208', '--channels', 'bornlupin', 'bumgore'])

    assert outcome.exit_code == 0
    assert len(runner.summarizer.calls) == 1 and runner.summarizer.calls[0]['disconnected'] is True
    assert [name for name, _ in saves] == ['telegram_bumgore_20261208.json', 'telegram_bornlupin_20261208.json',
                                           'telegram_bornlupin_20261208.json']
    # 수집 단계 판: 모든 항목에 summary 키가 있고 값은 null
    assert all('summary' in entry and entry['summary'] is None for _, data in saves[:2] for entry in data)
    # 요약 단계 판: 대상 글만 요약
    assert saves[2][1][0]['summary'] == '* 요약 1\n* 둘\n* 셋' and saves[2][1][1]['summary'] is None
    assert [os.path.basename(c.kwargs['local_file_path']) for c in runner.upload.call_args_list] == [
        'telegram_bumgore_20261208.json', 'telegram_bornlupin_20261208.json', 'telegram_bornlupin_20261208.json']
    stats = outcome.result.summary_stats
    assert (stats.targets, stats.reused, stats.summarized, stats.calls) == (1, 0, 1, 1)


def test_gcs_previous_summary_is_carried_over_without_gemini(runner):
    runner.bucket.put('news_data/20261208/telegram_bornlupin_20261208.json',
                      json.dumps([long_entry(2, 'a', summary=SUMMARY, views=1)], ensure_ascii=False))
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2, 'a', views=99)]})
    saves = snapshot_saves(runner)

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    assert outcome.exit_code == 0
    assert len(saves) == 1 and saves[0][1][0]['summary'] == SUMMARY and saves[0][1][0]['views'] == 99
    runner.create_summarizer.assert_not_called()
    assert runner.upload.call_count == 1
    stats = outcome.result.summary_stats
    assert (stats.targets, stats.reused, stats.summarized, stats.calls) == (1, 1, 0, 0)


def test_changed_text_is_summarized_again(runner):
    runner.bucket.put('news_data/20261208/telegram_bornlupin_20261208.json',
                      json.dumps([long_entry(2, 'old', summary=SUMMARY)], ensure_ascii=False))
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2, 'new')]})

    run_execute(['20261208', '--channels', 'bornlupin'])

    assert [call['text'] for call in runner.summarizer.calls] == [long_entry(2, 'new')['text']]


def test_gcs_previous_read_error_fails_channel_date_without_saving(runner):
    def gcs_down(op, name):
        if op == 'download':
            raise ServiceUnavailable('gcs down')

    runner.bucket.hooks.append(gcs_down)
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})

    outcome = run_execute(['20261208', '--channels', 'bornlupin', 'bumgore'])

    assert outcome.exit_code == 1
    assert len(outcome.result.failures) == 2
    assert all('이전 판을 GCS 에서 읽지 못했습니다 (ServiceUnavailable' in item.error
               for item in outcome.result.failures)
    runner.save.assert_not_called()
    runner.upload.assert_not_called()
    runner.create_summarizer.assert_not_called()


def test_no_upload_reads_local_previous_and_creates_no_gcs_client(runner):
    path = scrap.output_path('bornlupin', '20261208')
    os.makedirs(os.path.dirname(path))
    with open(path, 'w', encoding='utf-8') as f:
        json.dump([long_entry(2, 'a', summary=SUMMARY)], f, ensure_ascii=False)
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2, 'a'), long_entry(3, 'b')]})
    saves = snapshot_saves(runner)

    assert scrap.main(['20261208', '--channels', 'bornlupin', '--no-upload-gcs']) == 0

    runner.default_bucket.assert_not_called()
    runner.upload.assert_not_called()
    assert saves[0][1][0]['summary'] == SUMMARY
    assert [call['text'] for call in runner.summarizer.calls] == [long_entry(3, 'b')['text']]


def test_no_summary_carries_over_but_does_not_call_gemini(runner):
    runner.bucket.put('news_data/20261208/telegram_bornlupin_20261208.json',
                      json.dumps([long_entry(2, 'a', summary=SUMMARY)], ensure_ascii=False))
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2, 'a'), long_entry(3, 'b')]})
    saves = snapshot_saves(runner)

    outcome = run_execute(['20261208', '--channels', 'bornlupin', '--no-summary'])

    assert outcome.exit_code == 0
    runner.create_summarizer.assert_not_called()
    assert len(saves) == 1 and [e['summary'] for e in saves[0][1]] == [SUMMARY, None]
    stats = outcome.result.summary_stats
    assert (stats.reused, stats.deferred, stats.calls) == (1, 1, 0) and not stats.stopped


def test_summary_stop_does_not_change_exit_code_or_collected_files(runner):
    runner.summarizer.results = [SummaryResult(SummaryStatus.STOPPED, reason='인증 오류 (403 PERMISSION_DENIED)',
                                               attempts=1, elapsed=1.0)]
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2), long_entry(3)]})
    saves = snapshot_saves(runner)

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    assert outcome.exit_code == 0 and outcome.result.ok
    assert len(saves) == 1 and runner.upload.call_count == 1   # 다시 저장할 파일 없음
    stats = outcome.result.summary_stats
    assert stats.stop_reason == '인증 오류 (403 PERMISSION_DENIED)' and stats.deferred == 2


def test_missing_api_key_skips_summary_and_counts_as_stop(runner):
    runner.create_summarizer.side_effect = SummarizerSetupError('API 키가 없습니다.')
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    assert outcome.exit_code == 0
    stats = outcome.result.summary_stats
    assert stats.stop_reason == '요약을 시작하지 못함: API 키가 없습니다.' and stats.deferred == 1


def test_no_pending_post_needs_no_api_key(runner):
    runner.create_summarizer.side_effect = SummarizerSetupError('API 키가 없습니다.')

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    runner.create_summarizer.assert_not_called()
    assert not outcome.result.summary_stats.stopped


def test_resave_failure_keeps_exit_code(runner):
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})
    runner.upload.side_effect = [0, RuntimeError('503 Service Unavailable')]

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    assert outcome.exit_code == 0 and outcome.result.summary_stats.summarized == 1
    assert runner.upload.call_count == 2


def test_summary_phase_error_does_not_change_exit_code(runner, mocker):
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})
    mocker.patch.object(scrap, 'summarize_pending', side_effect=KeyError('bug'))

    outcome = run_execute(['20261208', '--channels', 'bornlupin'])

    assert outcome.exit_code == 0
    assert outcome.result.summary_stats.stop_reason == "요약 단계 오류: KeyError: 'bug'"


def test_summary_time_limit_option_sets_deadline(runner):
    runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})

    scrap.main(['20261208', '--channels', 'bornlupin', '--summary-time-limit', '30'])

    assert runner.summarizer.calls[0]['deadline'] == 30.0


def test_negative_summary_time_limit_exits_1_without_connecting(runner):
    assert scrap.main(['20261208', '--summary-time-limit', '-1']) == 1

    runner.create.assert_not_called()


def test_reposts_collected_with_include_reposts_are_not_summarized(runner):
    runner.fetch.side_effect = fetch_by_channel({'aethersemiconductor': [long_entry(26657, 'new'),
                                                                         long_entry(26656, 'old')]})

    run_execute(['--date', '20261106', '--channels', 'aethersemiconductor', '--include-reposts'])

    assert [call['text'] for call in runner.summarizer.calls] == [long_entry(26657, 'new')['text']]


def test_import_reads_no_api_key_and_creates_no_gcs_client():
    # 새 프로세스에서 키를 비우고 config.json 을 열지 못하게 한 뒤 import 합니다. (run_date_range.sh --list-channels 등)
    code = (
        "import builtins\n"
        "real_open = builtins.open\n"
        "def guarded_open(file, *args, **kwargs):\n"
        "    assert 'config.json' not in str(file), 'config.json opened on import'\n"
        "    return real_open(file, *args, **kwargs)\n"
        "builtins.open = guarded_open\n"
        "import telegram_scrap_run as scrap\n"
        "assert scrap.default_bucket.cache_info().currsize == 0\n"
    )
    env = {key: value for key, value in os.environ.items() if key != 'GEMINI_API_KEY'}

    completed = subprocess.run([sys.executable, '-c', code], cwd=pjt_home_path, env=env,
                               capture_output=True, text=True, timeout=60)

    assert completed.returncode == 0, completed.stderr


def test_batch_summary_stop_is_notified_once_then_recovery(batch):
    summarizer = batch.runner.summarizer
    batch.runner.fetch.side_effect = fetch_by_channel({'bornlupin': [long_entry(2)]})
    argv = ['20261208', '--channels', 'bornlupin']

    summarizer.results = [SummaryResult(SummaryStatus.STOPPED, reason='인증 오류 (403 PERMISSION_DENIED)', attempts=1)]
    assert batch.run(argv) == 0
    summarizer.results = [SummaryResult(SummaryStatus.STOPPED, reason='인증 오류 (403 PERMISSION_DENIED)', attempts=1)]
    assert batch.run(argv) == 0
    assert batch.run(argv) == 0

    assert len(batch.sent) == 2
    assert batch.sent[0].startswith('#### 🛑 텔레그램 수집 요약 중단 (2026-12-09 08:00 KST)')
    assert '- 사유: 인증 오류 (403 PERMISSION_DENIED)' in batch.sent[0]
    assert batch.sent[1].startswith('#### ✅ 텔레그램 수집 요약 복구')
    assert batch_state(batch.bucket)['summary_state']['status'] == 'ok'
    batch.runner.default_bucket.assert_not_called()   # 배치는 잠금 버킷으로 이전 판을 읽음
