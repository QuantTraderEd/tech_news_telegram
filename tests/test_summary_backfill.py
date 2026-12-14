import os
import json
import site
import datetime as dt

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import summary_backfill as sb  # noqa: E402
from fake_gcs import FakeBucket  # noqa: E402
from src.gemini_summarizer import SummaryResult, SummaryStatus, SummarizerSetupError  # noqa: E402

# 단위테스트 실행 커멘드 (Gemini·GCS·텔레그램 접속 없음)
# pytest -vs tests/test_summary_backfill.py

TODAY = dt.date(2026, 12, 15)          # UTC 오늘. 그저께는 20261213
SUMMARY = '* 기존 요약 하나\n* 둘\n* 셋'


def long_text(tag: str = '', length: int = 800) -> str:
    """URL 을 뺀 길이가 length 인 본문 (요약 기준 700자 이상)"""
    return tag + '가' * (length - len(tag))


def make_entry(entry_id, text, date='2026-12-13T01:00:00+00:00', **extra):
    entry = {'id': entry_id, 'date': date, 'text': text, 'views': 10, 'forwards': 1,
             'url': f'https://t.me/x/{entry_id}', 'has_media': False, 'media_type': None,
             'message_ids': [entry_id], 'photo_urls': []}
    entry.update(extra)
    return entry


def dumps(entries) -> str:
    """수집 스크립트(save_to_json)와 같은 형식"""
    return json.dumps(entries, ensure_ascii=False, indent=4)


class FakeClock:
    def __init__(self, now: float = 500.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeSummarizer:
    """GeminiSummarizer 대역: 정해 둔 결과를 차례로 돌려주고, 없으면 성공합니다. 결과의 elapsed 만큼 시계를 돌립니다."""

    def __init__(self, results=(), clock=None):
        self.clock = clock or FakeClock()
        self.results = list(results)
        self.calls = []

    def summarize(self, text, deadline=None):
        self.calls.append({'text': text, 'deadline': deadline})
        if self.results:
            result = self.results.pop(0)
        else:
            result = SummaryResult(SummaryStatus.OK, summary=f'* 새 요약 {len(self.calls)}\n* 둘\n* 셋',
                                   attempts=1, elapsed=1.0)
        self.clock.now += result.elapsed
        return result


def factory_for(summarizer):
    return lambda: summarizer


def no_gemini():
    raise AssertionError('Gemini 를 부르면 안 됩니다')


def put(bucket, channel, date, entries):
    name = sb.blob_name(channel, date)
    bucket.put(name, dumps(entries))
    return name


def stored(bucket, name):
    return json.loads(bucket.objects[name]['data'])


def run(bucket, dates, channels, tmp_path, **kwargs):
    kwargs.setdefault('summarizer_factory', no_gemini)
    kwargs.setdefault('backup_dir', str(tmp_path / 'backup'))
    return sb.run_backfill(bucket, dates, channels, **kwargs)


# --- 일자와 객체 이름 ---

def test_default_range_is_20_days_ending_day_before_yesterday():
    dates = sb.backfill_dates(TODAY)

    assert len(dates) == 20
    assert dates[0] == '20261213' and dates[-1] == '20261124'
    assert dates == sorted(dates, reverse=True)


def test_days_option_changes_range():
    assert sb.backfill_dates(TODAY, days=3) == ['20261213', '20261212', '20261211']


def test_single_date_must_be_day_before_yesterday_or_earlier():
    assert sb.backfill_dates(TODAY, date_str='20261213') == ['20261213']
    assert sb.backfill_dates(TODAY, date_str='20261101') == ['20261101']
    # 어제와 오늘은 배치가 다시 쓰는 파일이라 보완하지 않습니다.
    for value in ('20261214', '20261215', '20261216'):
        with pytest.raises(sb.BackfillUsageError):
            sb.backfill_dates(TODAY, date_str=value)


@pytest.mark.parametrize('kwargs', [{'days': 0}, {'days': -1}, {'date_str': '2026121'}, {'date_str': '20261332'},
                                    {'days': 3, 'date_str': '20261213'}])
def test_bad_range_is_rejected(kwargs):
    with pytest.raises(sb.BackfillUsageError):
        sb.backfill_dates(TODAY, **kwargs)


def test_blob_name_matches_collector():
    import telegram_scrap_run

    assert sb.blob_name('bornlupin', '20261213') == telegram_scrap_run.gcs_blob_name('bornlupin', '20261213')


def test_channels_default_to_collector_list_and_reject_unknown():
    known = ['a', 'b', 'c']

    assert sb.select_channels(None, known) == known
    assert sb.select_channels(['c', 'a'], known) == ['a', 'c']
    with pytest.raises(sb.BackfillUsageError):
        sb.select_channels(['zzz'], known)


# --- 보완 실행 ---

def test_summarizes_missing_targets_and_keeps_everything_else(tmp_path):
    bucket = FakeBucket()
    entries = [
        make_entry(3, long_text('셋'), date='2026-12-13T03:00:00+00:00'),
        make_entry(2, long_text('둘'), summary=SUMMARY),
        make_entry(1, '짧은 글'),
    ]
    name = put(bucket, 'bornlupin', '20261213', entries)
    untouched = put(bucket, 'bornlupin', '20261212', [make_entry(9, '짧은 글만')])
    before_generation = bucket.objects[untouched]['generation']
    summarizer = FakeSummarizer()

    code = run(bucket, ['20261213', '20261212'], ['bornlupin'], tmp_path,
               summarizer_factory=factory_for(summarizer))

    assert code == 0
    assert [call['text'] for call in summarizer.calls] == [long_text('셋')]
    after = stored(bucket, name)
    assert after[0]['summary'] == '* 새 요약 1\n* 둘\n* 셋'
    assert after[1]['summary'] == SUMMARY
    assert after[2]['summary'] is None
    # summary 말고는 한 글자도 바뀌지 않습니다.
    for old, new in zip(entries, after):
        assert {k: v for k, v in new.items() if k != 'summary'} == {k: v for k, v in old.items() if k != 'summary'}
    assert bucket.objects[name]['data'] == dumps(after)
    # 요약이 생기지 않은 파일은 올리지 않습니다.
    assert bucket.objects[untouched]['generation'] == before_generation


def test_upload_is_backed_up_first(tmp_path):
    bucket = FakeBucket()
    entries = [make_entry(1, long_text())]
    name = put(bucket, 'bornlupin', '20261213', entries)
    original = bucket.objects[name]['data']

    run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=factory_for(FakeSummarizer()))

    before = tmp_path / 'backup' / 'before' / name
    after = tmp_path / 'backup' / 'after' / name
    assert before.read_text(encoding='utf-8') == original
    assert after.read_text(encoding='utf-8') == bucket.objects[name]['data']


def test_upload_only_if_file_unchanged_since_read(tmp_path):
    bucket = FakeBucket()
    name = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    newer = dumps([make_entry(1, long_text()), make_entry(2, '다른 곳에서 다시 쓴 판')])

    def rewrite_before_upload(op, blob):
        if op == 'upload' and blob == name:
            bucket.hooks.clear()
            bucket.put(name, newer)

    bucket.hooks.append(rewrite_before_upload)
    code = run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=factory_for(FakeSummarizer()))

    assert code == 1
    assert bucket.objects[name]['data'] == newer


def test_reposts_are_not_summarized(tmp_path):
    bucket = FakeBucket()
    put(bucket, 'aethersemiconductor', '20261213', [make_entry(26656, long_text('재게시'))])
    summarizer = FakeSummarizer()

    code = run(bucket, ['20261213'], ['aethersemiconductor'], tmp_path,
               repost_max_ids={'aethersemiconductor': 26656}, summarizer_factory=factory_for(summarizer))

    assert code == 0 and summarizer.calls == []


def test_missing_files_are_skipped_and_bad_files_reported(tmp_path):
    bucket = FakeBucket()
    good = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    bad = sb.blob_name('d_ticker', '20261213')
    bucket.put(bad, '{깨진 JSON')
    not_list = sb.blob_name('valjuman', '20261213')
    bucket.put(not_list, '{"id": 1}')

    code = run(bucket, ['20261213', '20261212'], ['bornlupin', 'd_ticker', 'valjuman', 'growth_semi'], tmp_path,
               summarizer_factory=factory_for(FakeSummarizer()))

    assert code == 1
    assert stored(bucket, good)[0]['summary']
    assert bucket.objects[bad]['data'] == '{깨진 JSON'
    assert bucket.objects[not_list]['data'] == '{"id": 1}'


def test_read_error_is_reported_and_other_files_continue(tmp_path):
    bucket = FakeBucket()
    good = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    broken = put(bucket, 'd_ticker', '20261213', [make_entry(2, long_text())])

    def fail_download(op, blob):
        if op == 'download' and blob == broken:
            raise RuntimeError('권한 없음')

    bucket.hooks.append(fail_download)
    code = run(bucket, ['20261213'], ['bornlupin', 'd_ticker'], tmp_path,
               summarizer_factory=factory_for(FakeSummarizer()))

    assert code == 1
    assert stored(bucket, good)[0]['summary']
    assert 'summary' not in stored(bucket, broken)[0]


def test_whole_run_shares_one_time_limit(tmp_path):
    bucket = FakeBucket()
    put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    put(bucket, 'bornlupin', '20261212', [make_entry(2, long_text())])
    summarizer = FakeSummarizer(clock=FakeClock(100.0))

    run(bucket, ['20261213', '20261212'], ['bornlupin'], tmp_path, time_limit=600.0,
        summarizer_factory=factory_for(summarizer))

    assert [call['deadline'] for call in summarizer.calls] == [700.0, 700.0]


@pytest.mark.parametrize('status', [SummaryStatus.STOPPED, SummaryStatus.DEFERRED])
def test_stop_or_time_limit_halts_and_keeps_earlier_uploads(tmp_path, status):
    bucket = FakeBucket()
    first = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    second = put(bucket, 'bornlupin', '20261212', [make_entry(2, long_text()), make_entry(3, long_text())])
    summarizer = FakeSummarizer([
        SummaryResult(SummaryStatus.OK, summary='* 가\n* 나\n* 다', attempts=1, elapsed=1.0),
        SummaryResult(status, reason='한도 소진', attempts=1, elapsed=1.0),
    ])

    code = run(bucket, ['20261213', '20261212'], ['bornlupin'], tmp_path,
               summarizer_factory=factory_for(summarizer))

    assert code == 1
    assert len(summarizer.calls) == 2
    assert stored(bucket, first)[0]['summary'] == '* 가\n* 나\n* 다'
    assert all('summary' not in entry for entry in stored(bucket, second))


def test_failed_post_does_not_block_others(tmp_path):
    bucket = FakeBucket()
    name = put(bucket, 'bornlupin', '20261213', [
        make_entry(2, long_text('둘'), date='2026-12-13T02:00:00+00:00'),
        make_entry(1, long_text('하나'), date='2026-12-13T01:00:00+00:00'),
    ])
    summarizer = FakeSummarizer([SummaryResult(SummaryStatus.FAILED, reason='형식 오류', attempts=1, elapsed=1.0)])

    code = run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=factory_for(summarizer))

    assert code == 0
    after = stored(bucket, name)
    assert after[0]['summary'] is None and after[1]['summary']


def test_rerun_continues_where_it_left_off(tmp_path):
    bucket = FakeBucket()
    name = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text('하나')), make_entry(2, long_text('둘'))])
    stopper = FakeSummarizer([
        SummaryResult(SummaryStatus.OK, summary='* 가\n* 나\n* 다', attempts=1, elapsed=1.0),
        SummaryResult(SummaryStatus.STOPPED, reason='한도 소진', attempts=1, elapsed=1.0),
    ])
    assert run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=factory_for(stopper)) == 1
    # 중단으로 이 파일은 요약 하나만 붙은 채 올라갔습니다.
    assert sum(bool(entry['summary']) for entry in stored(bucket, name)) == 1

    again = FakeSummarizer()
    assert run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=factory_for(again)) == 0
    assert len(again.calls) == 1
    assert all(entry['summary'] for entry in stored(bucket, name))


def test_setup_error_uploads_nothing(tmp_path):
    bucket = FakeBucket()
    name = put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text())])
    original = bucket.objects[name]['data']

    def missing_key():
        raise SummarizerSetupError('API 키가 없습니다')

    assert run(bucket, ['20261213'], ['bornlupin'], tmp_path, summarizer_factory=missing_key) == 1
    assert bucket.objects[name]['data'] == original


def test_nothing_to_do_does_not_need_gemini(tmp_path):
    bucket = FakeBucket()
    put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text(), summary=SUMMARY), make_entry(2, '짧은 글')])

    assert run(bucket, ['20261213'], ['bornlupin'], tmp_path) == 0


def test_dry_run_counts_by_date_without_gemini_or_upload(tmp_path, capsys):
    bucket = FakeBucket()
    put(bucket, 'bornlupin', '20261213', [make_entry(1, long_text()), make_entry(2, long_text(), summary=SUMMARY),
                                          make_entry(3, '짧은 글')])
    put(bucket, 'd_ticker', '20261213', [make_entry(4, long_text())])
    put(bucket, 'bornlupin', '20261212', [make_entry(5, '짧은 글')])
    generations = {name: obj['generation'] for name, obj in bucket.objects.items()}

    code = run(bucket, ['20261213', '20261212', '20261211'], ['bornlupin', 'd_ticker'], tmp_path, dry_run=True,
               backup_dir=None)

    assert code == 0
    assert {name: obj['generation'] for name, obj in bucket.objects.items()} == generations
    out = capsys.readouterr().out
    assert '| 20261213 | 2 | 4 | 3 | 1 | 2 |' in out
    assert '| 20261212 | 1 | 1 | 0 | 0 | 0 |' in out
    assert '| 20261211 | 0 | 0 | 0 | 0 | 0 |' in out
    assert '| 합계 | 3 | 5 | 3 | 1 | 2 |' in out
    assert '예상 Gemini 호출 약 2회' in out
    assert not (tmp_path / 'backup').exists()


def test_real_run_needs_backup_dir(tmp_path):
    with pytest.raises(ValueError):
        sb.run_backfill(FakeBucket(), ['20261213'], ['bornlupin'], backup_dir=None, summarizer_factory=no_gemini)


# --- 명령행 ---

def test_main_dry_run_uses_collector_channels_and_reposts(capsys):
    import telegram_scrap_run

    bucket = FakeBucket()
    put(bucket, 'aethersemiconductor', '20261213', [make_entry(26656, long_text()), make_entry(27000, long_text())])

    code = sb.main(['--dry-run', '--days', '2'], bucket=bucket, today=TODAY)

    assert code == 0
    out = capsys.readouterr().out
    assert '| 20261213 | 1 | 2 | 1 | 0 | 1 |' in out
    assert '20261212' in out and '20261211' not in out
    assert sb.select_channels(None, telegram_scrap_run.CHANNEL_URLS) == telegram_scrap_run.CHANNEL_URLS


def test_main_rejects_bad_range(capsys):
    assert sb.main(['--dry-run', '--date', '20261214'], bucket=FakeBucket(), today=TODAY) == 2
    assert sb.main(['--dry-run', '--channels', 'zzz'], bucket=FakeBucket(), today=TODAY) == 2


def test_parse_args_rules():
    args = sb.parse_args([])
    assert args.days is None and args.date is None and not args.dry_run
    assert args.time_limit == sb.BACKFILL_TIME_LIMIT
    with pytest.raises(SystemExit):
        sb.parse_args(['--days', '3', '--date', '20261213'])
    with pytest.raises(SystemExit):
        sb.parse_args(['--time-limit', '-1'])
