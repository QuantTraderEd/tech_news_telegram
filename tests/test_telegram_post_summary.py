import os
import json
import site
import logging

import pytest
from google.api_core.exceptions import ServiceUnavailable

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import gemini_summarizer as gs  # noqa: E402
from src import telegram_post_summary as tps  # noqa: E402
from fake_gcs import FakeBucket  # noqa: E402
from src.gemini_summarizer import SummaryResult, SummaryStatus  # noqa: E402

# 단위테스트 실행 커멘드 (Gemini·GCS·텔레그램 접속 없음)
# pytest -vs tests/test_telegram_post_summary.py

BLOB = 'news_data/20261201/telegram_bornlupin_20261201.json'
SUMMARY = '* 첫째 요점\n* 둘째 요점\n* 셋째 요점'


def long_text(tag: str = '', length: int = 1000) -> str:
    """URL 을 뺀 길이가 length 인 본문"""
    return tag + '가' * (length - len(tag))


def make_entry(entry_id, text, date='2026-12-01T01:00:00+00:00', **extra):
    entry = {'id': entry_id, 'date': date, 'text': text, 'views': 10}
    entry.update(extra)
    return entry


class FakeClock:
    def __init__(self, now: float = 500.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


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
            result = SummaryResult(SummaryStatus.OK, summary=f'* 요약 {len(self.calls)}\n* 둘\n* 셋',
                                   attempts=1, elapsed=1.0)
        self.clock.now += result.elapsed
        return result


def summary_file(entries, channel='bornlupin', date='20261201', repost_max_id=0):
    return tps.SummaryFile(channel, date, f'/tmp/{channel}_{date}.json', entries, repost_max_id)


# --- 요약 대상 ---

def test_content_length_ignores_urls_and_collapses_spaces():
    text = '가나다  \n\n 라마 https://t.me/x/1?a=b 바\thttp://naver.me/abc'

    assert tps.content_length(text) == len('가나다 라마 바')
    assert tps.content_length(None) == 0 and tps.content_length(123) == 0


def test_target_needs_700_chars_without_urls():
    assert tps.SUMMARY_MIN_CHARS == 700
    assert tps.is_summary_target(make_entry(1, long_text(length=700)))
    assert not tps.is_summary_target(make_entry(1, long_text(length=699)))
    # URL 때문에 길어 보이는 글은 대상이 아닙니다.
    assert not tps.is_summary_target(make_entry(1, long_text(length=690) + ' https://example.com/' + 'a' * 100))
    assert not tps.is_summary_target(make_entry(1, None))
    assert not tps.is_summary_target({'id': 1})


def test_reposts_are_not_targets():
    text = long_text(length=1500)

    assert not tps.is_summary_target(make_entry(26656, text), repost_max_id=26656)
    assert tps.is_summary_target(make_entry(26657, text), repost_max_id=26656)
    assert tps.is_summary_target(make_entry(100, text), repost_max_id=0)


def test_has_summary_needs_nonempty_string():
    assert tps.has_summary({'summary': SUMMARY})
    for value in (None, '', '   ', 0, ['- 가'], {'a': 1}):
        assert not tps.has_summary({'summary': value})
    assert not tps.has_summary({})


# --- 이어 붙이기 ---

def test_carry_over_copies_summary_when_id_and_text_match():
    previous = [make_entry(1, long_text('a'), summary=SUMMARY, views=5)]
    entries = [make_entry(1, long_text('a'), views=99)]

    carried = tps.carry_over_summaries(entries, previous)

    assert carried == 1
    assert entries[0]['summary'] == SUMMARY and entries[0]['views'] == 99


@pytest.mark.parametrize('old_summary', [None, '', '  ', 123, ['- 가']])
def test_carry_over_skips_missing_or_invalid_summary(old_summary):
    entries = [make_entry(1, long_text('a'))]

    assert tps.carry_over_summaries(entries, [make_entry(1, long_text('a'), summary=old_summary)]) == 0
    assert entries[0]['summary'] is None


def test_carry_over_skips_changed_text_and_unknown_ids():
    previous = [make_entry(1, long_text('a'), summary=SUMMARY), make_entry(2, long_text('b'), summary=SUMMARY)]
    entries = [make_entry(1, long_text('a') + ' '), make_entry(3, long_text('c'))]

    assert tps.carry_over_summaries(entries, previous) == 0
    assert [entry['summary'] for entry in entries] == [None, None]


def test_carry_over_copies_regardless_of_target_and_marks_every_entry():
    previous = [make_entry(1, '짧은 글', summary=SUMMARY), 'not a dict', {'text': 'no id', 'summary': SUMMARY}]
    entries = [make_entry(1, '짧은 글'), make_entry(2, '다른 글')]

    assert tps.carry_over_summaries(entries, previous) == 1
    assert entries[0]['summary'] == SUMMARY and entries[1]['summary'] is None


def test_carry_over_without_previous_sets_null():
    entries = [make_entry(1, long_text('a')), make_entry(2, '짧은 글')]

    assert tps.carry_over_summaries(entries, None) == 0
    assert all('summary' in entry and entry['summary'] is None for entry in entries)


def test_carry_over_from_same_list_keeps_valid_summaries():
    entries = [make_entry(1, 'a', summary=SUMMARY), make_entry(2, 'b', summary='  ')]

    assert tps.carry_over_summaries(entries, entries) == 1
    assert entries[0]['summary'] == SUMMARY and entries[1]['summary'] is None


# --- 이전 판 읽기 ---

def test_previous_local_file(tmp_path):
    path = tmp_path / 'telegram_bornlupin_20261201.json'
    path.write_text(json.dumps([make_entry(1, 'a', summary=SUMMARY)], ensure_ascii=False), encoding='utf-8')

    assert tps.load_previous_entries(str(path)) == [make_entry(1, 'a', summary=SUMMARY)]


def test_previous_local_file_missing(tmp_path):
    assert tps.load_previous_entries(str(tmp_path / 'missing.json')) is None


@pytest.mark.parametrize('content', ['[{"id": 1,}]', '{"id": 1}', b'\xff\xfe'])
def test_previous_local_file_bad_format_warns_and_continues(tmp_path, caplog, content):
    path = tmp_path / 'telegram_bornlupin_20261201.json'
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding='utf-8')

    with caplog.at_level(logging.WARNING, logger=tps.logger.name):
        assert tps.load_previous_entries(str(path)) is None
    assert '이어 붙이지 않습니다' in caplog.text


def test_previous_gcs_object():
    bucket = FakeBucket()
    bucket.put(BLOB, json.dumps([make_entry(1, 'a', summary=SUMMARY)], ensure_ascii=False))

    assert tps.load_previous_entries(bucket=bucket, blob_name=BLOB) == [make_entry(1, 'a', summary=SUMMARY)]


def test_previous_gcs_object_missing():
    assert tps.load_previous_entries(bucket=FakeBucket(), blob_name=BLOB) is None


@pytest.mark.parametrize('content', ['not json', '{"id": 1}'])
def test_previous_gcs_bad_format_warns_and_continues(caplog, content):
    bucket = FakeBucket()
    bucket.put(BLOB, content)

    with caplog.at_level(logging.WARNING, logger=tps.logger.name):
        assert tps.load_previous_entries(bucket=bucket, blob_name=BLOB) is None
    assert '이어 붙이지 않습니다' in caplog.text


def test_previous_gcs_error_is_raised():
    bucket = FakeBucket()
    bucket.put(BLOB, '[]')

    def unavailable(op, name):
        raise ServiceUnavailable('try later')

    bucket.hooks.append(unavailable)

    with pytest.raises(ServiceUnavailable):
        tps.load_previous_entries(bucket=bucket, blob_name=BLOB)


# --- 요약 단계 ---

def test_summarizes_only_pending_targets_and_marks_changed_files():
    done = summary_file([make_entry(1, long_text('a'), summary=SUMMARY), make_entry(2, '짧은 글')], date='20261130')
    todo = summary_file([make_entry(10, long_text('b')), make_entry(11, '짧은 글', summary=None)], channel='bumgore')
    summarizer = FakeSummarizer()

    stats = tps.summarize_pending([done, todo], summarizer, time_limit=420)

    assert [call['text'] for call in summarizer.calls] == [long_text('b')]
    assert todo.entries[0]['summary'] == '* 요약 1\n* 둘\n* 셋'
    assert todo.changed and not done.changed
    assert (stats.targets, stats.reused, stats.summarized, stats.deferred, stats.failed) == (2, 1, 1, 0, 0)
    assert stats.calls == 1 and stats.durations == [1.0]
    # 모든 항목에 summary 키가 있습니다.
    assert all('summary' in entry for file in (done, todo) for entry in file.entries)


def test_reposts_are_not_summarized():
    file = summary_file([make_entry(26656, long_text('old')), make_entry(26657, long_text('new'))],
                        channel='aethersemiconductor', repost_max_id=26656)
    summarizer = FakeSummarizer()

    stats = tps.summarize_pending([file], summarizer)

    assert [call['text'] for call in summarizer.calls] == [long_text('new')]
    assert stats.targets == 1 and file.entries[0]['summary'] is None


def test_recent_dates_and_newest_posts_first():
    older = summary_file([make_entry(1, long_text('d1-early'), date='2026-11-30T01:00:00+00:00'),
                          make_entry(2, long_text('d1-late'), date='2026-11-30T09:00:00+00:00')], date='20261130')
    newer = summary_file([make_entry(5, long_text('d2-early'), date='2026-12-01T01:00:00+00:00'),
                          make_entry(6, long_text('d2-late'), date='2026-12-01T09:00:00+00:00')], date='20261201')
    other = summary_file([make_entry(7, long_text('d2-other'), date='2026-12-01T05:00:00+00:00')],
                         channel='bumgore', date='20261201')
    summarizer = FakeSummarizer()

    tps.summarize_pending([older, newer, other], summarizer)

    assert [call['text'][:8].rstrip('가') for call in summarizer.calls] == \
        ['d2-late', 'd2-other', 'd2-early', 'd1-late', 'd1-early']


def test_deadline_is_time_limit_from_start():
    summarizer = FakeSummarizer()
    file = summary_file([make_entry(1, long_text('a')), make_entry(2, long_text('b'))])

    tps.summarize_pending([file], summarizer, time_limit=300)

    assert [call['deadline'] for call in summarizer.calls] == [800.0, 800.0]


def test_failure_counts_and_continues():
    summarizer = FakeSummarizer([SummaryResult(SummaryStatus.FAILED, reason='형식 오류', attempts=1, elapsed=2.0)])
    file = summary_file([make_entry(1, long_text('a')), make_entry(2, long_text('b'))])

    stats = tps.summarize_pending([file], summarizer)

    assert len(summarizer.calls) == 2
    assert (stats.summarized, stats.failed, stats.deferred) == (1, 1, 0)
    assert stats.calls == 2 and stats.seconds == 3.0 and not stats.stopped


@pytest.mark.parametrize('status, stop_reason', [
    (SummaryStatus.STOPPED, '인증 오류 (403 PERMISSION_DENIED)'),
    (SummaryStatus.DEFERRED, ''),
])
def test_stop_or_time_limit_defers_the_rest(status, stop_reason):
    summarizer = FakeSummarizer([
        SummaryResult(SummaryStatus.OK, summary=SUMMARY, attempts=1, elapsed=1.0),
        SummaryResult(status, reason=stop_reason or '실행당 요약 시간 한도에 닿음', attempts=1, elapsed=1.0),
    ])
    file = summary_file([make_entry(i, long_text(str(i)), date=f'2026-12-01T0{i}:00:00+00:00') for i in range(1, 5)])

    stats = tps.summarize_pending([file], summarizer)

    assert len(summarizer.calls) == 2
    assert (stats.targets, stats.summarized, stats.deferred, stats.failed) == (4, 1, 3, 0)
    assert stats.stop_reason == stop_reason
    assert file.changed
    assert sum(entry['summary'] is None for entry in file.entries) == 3


def test_no_summarizer_defers_all_pending():
    file = summary_file([make_entry(1, long_text('a'), summary=SUMMARY), make_entry(2, long_text('b')),
                         make_entry(3, '짧은 글')])

    stats = tps.summarize_pending([file], None, stop_reason='API 키 없음')

    assert (stats.targets, stats.reused, stats.deferred, stats.calls) == (2, 1, 1, 0)
    assert stats.stop_reason == 'API 키 없음' and not file.changed
    assert tps.summarize_pending([file], None).stop_reason == ''


def test_time_limit_with_real_summarizer():
    # 실제 GeminiSummarizer 와 가짜 클라이언트: 호출마다 10초 걸리고, 남은 시간이 10초 미만이면 호출하지 않습니다.
    clock = FakeClock()

    class Models:
        calls = 0

        def generate_content(self, model, contents, config):
            Models.calls += 1
            clock.now += 10.0
            return type('Response', (), {'text': json.dumps(['가', '나', '다'])})()

    summarizer = gs.GeminiSummarizer(type('Client', (), {'models': Models()})(), clock=clock, sleep=clock.sleep)
    file = summary_file([make_entry(i, long_text(str(i))) for i in range(1, 6)])

    stats = tps.summarize_pending([file], summarizer, time_limit=25)

    assert Models.calls == 2
    assert (stats.summarized, stats.deferred, stats.calls) == (2, 3, 2)
    assert not stats.stopped and not summarizer.stopped


def test_stats_lines():
    stats = tps.SummaryStats(targets=32, reused=27, summarized=4, deferred=0, failed=1, calls=5, seconds=14.2,
                             durations=[1.0, 3.0])

    assert stats.line() == ('📝 요약 집계: 대상 32건 중 재사용 27 · 새로 요약 4 · 보류 0 · 실패 1, '
                            'Gemini 호출 5회 (14초)')
    assert stats.duration_line() == '⏱️ 글당 요약 시간: 평균 2.00초, 최대 3.00초 (2건)'
    stats.stop_reason = 'API 키 없음'
    assert stats.line().endswith(', 중단: API 키 없음')
    assert tps.SummaryStats().duration_line() == '⏱️ 글당 요약 시간: Gemini 를 부르지 않음'


# --- 시험 도구 ---

def write_input(directory, channel, date, entries):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'telegram_{channel}_{date}.json'
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=4), encoding='utf-8')
    return str(path)


def read_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


@pytest.fixture
def inputs(tmp_path):
    data = tmp_path / 'data'
    first = write_input(data / '20261130', 'bornlupin', '20261130',
                        [make_entry(1, long_text('a')), make_entry(2, '짧은 글')])
    second = write_input(data / '20261201', 'aethersemiconductor', '20261201',
                         [make_entry(26656, long_text('repost')), make_entry(26700, long_text('b'))])
    return [first, second]


def factory_for(summarizer):
    return lambda: summarizer


def test_tool_writes_summaries_to_output_and_keeps_inputs(tmp_path, inputs):
    before = [open(path, 'rb').read() for path in inputs]
    out = tmp_path / 'out'
    summarizer = FakeSummarizer()

    code = tps.run_tool(inputs, output_dir=str(out), repost_max_ids={'aethersemiconductor': 26656},
                        summarizer_factory=factory_for(summarizer))

    assert code == 0
    assert [open(path, 'rb').read() for path in inputs] == before
    first = read_json(out / 'telegram_bornlupin_20261130.json')
    second = read_json(out / 'telegram_aethersemiconductor_20261201.json')
    assert first[0]['summary'].startswith('* 요약') and first[1]['summary'] is None
    assert second[0]['summary'] is None and second[1]['summary'].startswith('* 요약')
    assert len(summarizer.calls) == 2


def test_tool_rerun_reuses_output_summaries(tmp_path, inputs):
    out = str(tmp_path / 'out')
    tps.run_tool(inputs, output_dir=out, summarizer_factory=factory_for(FakeSummarizer()))
    again = FakeSummarizer()

    assert tps.run_tool(inputs, output_dir=out, summarizer_factory=factory_for(again)) == 0
    assert again.calls == []


def test_tool_resummarizes_only_entry_changed_in_output(tmp_path, inputs):
    out = tmp_path / 'out'
    tps.run_tool(inputs, output_dir=str(out), repost_max_ids={'aethersemiconductor': 26656},
                 summarizer_factory=factory_for(FakeSummarizer()))
    output_file = out / 'telegram_bornlupin_20261130.json'
    entries = read_json(output_file)
    entries[0]['text'] = long_text('edited')
    output_file.write_text(json.dumps(entries, ensure_ascii=False), encoding='utf-8')
    again = FakeSummarizer()

    tps.run_tool(inputs, output_dir=str(out), repost_max_ids={'aethersemiconductor': 26656},
                 summarizer_factory=factory_for(again))

    # 입력 파일의 본문(원래 본문)으로 다시 요약합니다.
    assert [call['text'] for call in again.calls] == [long_text('a')]
    assert read_json(output_file)[0]['text'] == long_text('a')


def test_tool_uses_input_summaries_when_no_output_yet(tmp_path):
    path = write_input(tmp_path / 'data', 'bornlupin', '20261201',
                       [make_entry(1, long_text('a'), summary=SUMMARY), make_entry(2, long_text('b'))])
    summarizer = FakeSummarizer()

    tps.run_tool([path], output_dir=str(tmp_path / 'out'), summarizer_factory=factory_for(summarizer))

    assert [call['text'] for call in summarizer.calls] == [long_text('b')]
    assert read_json(tmp_path / 'out' / 'telegram_bornlupin_20261201.json')[0]['summary'] == SUMMARY


def test_tool_dry_run_counts_without_gemini(tmp_path, inputs, capsys):
    def factory():
        raise AssertionError('Gemini 를 부르면 안 됩니다')

    code = tps.run_tool(inputs, dry_run=True, repost_max_ids={'aethersemiconductor': 26656},
                        summarizer_factory=factory)

    output = capsys.readouterr().out
    assert code == 0
    assert '| `aethersemiconductor` | 1 | 2 | 1 | 0 | 1 |' in output
    assert '| `bornlupin` | 1 | 2 | 1 | 0 | 1 |' in output
    assert '| 합계 | 2 | 4 | 2 | 0 | 2 |' in output
    assert '일자 2개, 하루 평균 요약 대상 1.0건' in output
    assert not (tmp_path / 'out').exists()


def test_tool_setup_error_writes_nothing(tmp_path, inputs):
    def factory():
        raise gs.SummarizerSetupError('API 키가 없습니다.')

    assert tps.run_tool(inputs, output_dir=str(tmp_path / 'out'), summarizer_factory=factory) == 1
    assert not (tmp_path / 'out').exists()


def test_tool_returns_1_when_stopped(tmp_path, inputs):
    summarizer = FakeSummarizer([SummaryResult(SummaryStatus.STOPPED, reason='인증 오류', attempts=1)])

    assert tps.run_tool(inputs, output_dir=str(tmp_path / 'out'), summarizer_factory=factory_for(summarizer)) == 1
    # 중단돼도 결과 파일은 씁니다.
    assert (tmp_path / 'out' / 'telegram_bornlupin_20261130.json').exists()


def test_tool_rejects_bad_input(tmp_path, inputs):
    bad_name = tmp_path / 'posts.json'
    bad_name.write_text('[]', encoding='utf-8')
    not_list = write_input(tmp_path / 'x', 'bumgore', '20261201', {'id': 1})
    duplicate = write_input(tmp_path / 'other', 'bornlupin', '20261130', [])
    factory = factory_for(FakeSummarizer())

    assert tps.run_tool([str(bad_name)], output_dir=str(tmp_path / 'out'), summarizer_factory=factory) == 2
    assert tps.run_tool([not_list], output_dir=str(tmp_path / 'out'), summarizer_factory=factory) == 2
    assert tps.run_tool([inputs[0], duplicate], output_dir=str(tmp_path / 'out'), summarizer_factory=factory) == 2
    assert tps.run_tool(inputs, summarizer_factory=factory) == 2   # --output 없음


def test_tool_refuses_to_overwrite_input(tmp_path, inputs):
    before = open(inputs[0], 'rb').read()

    code = tps.run_tool([inputs[0]], output_dir=os.path.dirname(inputs[0]),
                        summarizer_factory=factory_for(FakeSummarizer()))

    assert code == 2 and open(inputs[0], 'rb').read() == before


def test_main_uses_collector_repost_ids(inputs, capsys):
    assert tps.main([*inputs, '--dry-run']) == 0
    # telegram_scrap_run.REPOST_MAX_IDS 의 aethersemiconductor 26656 이 적용됩니다.
    assert '| `aethersemiconductor` | 1 | 2 | 1 | 0 | 1 |' in capsys.readouterr().out


def test_parse_args_rejects_negative_time_limit():
    with pytest.raises(SystemExit):
        tps.parse_args(['a.json', '--summary-time-limit', '-1'])
