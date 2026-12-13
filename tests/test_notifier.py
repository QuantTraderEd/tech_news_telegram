import os
import json
import site
import datetime as dt
import threading
from types import SimpleNamespace
from http.server import HTTPServer, BaseHTTPRequestHandler

import pytest
from google.api_core.exceptions import ServiceUnavailable

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src import notifier  # noqa: E402
from fake_gcs import FakeBucket  # noqa: E402
from src.run_lock import LockInfo  # noqa: E402
from src.telegram_post_summary import SummaryStats  # noqa: E402

# 단위테스트 실행 커멘드 (GCS·Mattermost 접속 없음, 웹훅은 로컬 HTTP 서버로 확인)
# pytest -vs tests/test_notifier.py

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 8, 23, 0, 5, tzinfo=UTC)   # 2026-12-09 08:00 KST
STATE = 'batch_state/tech_news_telegram.json'


def item(channel, date, status='saved', posts=0, error=''):
    return SimpleNamespace(channel=channel, date=date, status=status, posts=posts, error=error)


def make_result(items):
    failures = [i for i in items if i.status == 'failed']
    return SimpleNamespace(items=items, failures=failures, posts=sum(i.posts for i in items if i.status == 'saved'))


def ok_report(run_id='exec-2', started_at=NOW, **kwargs):
    result = make_result([item('bumgore', '20261208', posts=5), item('growth_semi', '20261208', posts=3)])
    return notifier.RunReport(run_id=run_id, started_at=started_at, ok=True, result=result, **kwargs)


def failed_report(run_id='exec-2', started_at=NOW, channels=('kkkontemp',), **kwargs):
    items = [item('bumgore', '20261208', posts=5), item('bumgore', '20261209', posts=2)]
    for channel in channels:
        items += [item(channel, d, 'failed', error=f'ValueError: No user has "{channel}" as username')
                  for d in ('20261208', '20261209')]
    return notifier.RunReport(run_id=run_id, started_at=started_at, ok=False, result=make_result(items), **kwargs)


def setup_failed_report(error='실행 인자 오류: 날짜 형식이 잘못되었습니다', **kwargs):
    return notifier.RunReport(run_id='exec-2', started_at=NOW, ok=False, error=error, **kwargs)


def state_after(*reports, taken_over=None):
    state = notifier.empty_state()
    for report in reports:
        notifier.record_run(state, report, taken_over=taken_over, now=report.started_at)
    return state


def kinds(notices):
    return [n['kind'] for n in notices]


# --- 알림 문구 ---

def test_failure_text_single_channel_matches_plan_format():
    text = notifier.failure_text(failed_report(run_id='tech-news-telegram-x7k2p'))

    assert text == ('#### ❌ 텔레그램 수집 실패 (2026-12-09 08:00 KST)\n'
                    '- 실패 1개 채널: `kkkontemp` (20261208, 20261209) ValueError: No user has "kkkontemp" as username\n'
                    '- 성공 1개 채널, 게시글 7건\n'
                    '- 실행: `tech-news-telegram-x7k2p`')


def test_failure_text_multiple_channels_and_retry_number():
    text = notifier.failure_text(failed_report(channels=('kkkontemp', 'valjuman'), attempt=1))

    assert '- 실패 2개 채널\n  - `kkkontemp` (20261208, 20261209)' in text
    assert '\n  - `valjuman` (20261208, 20261209)' in text
    assert text.endswith('- 실행: `exec-2` (시도 2)')


def test_failure_text_before_collection_shows_reason():
    text = notifier.failure_text(setup_failed_report())

    assert '- 수집을 시작하지 못했습니다: 실행 인자 오류: 날짜 형식이 잘못되었습니다' in text
    assert '성공' not in text


def test_error_text_is_flattened_and_truncated():
    report = setup_failed_report(error='줄\n바꿈 `코드` ' + 'x' * 500)

    line = notifier.failure_text(report).splitlines()[1]

    assert '\n' not in line and '`' not in line.split(': ', 1)[1]
    assert len(line) < 260 and line.endswith('…')


# --- 알림 만들기 ---

def test_success_creates_no_notice_and_failure_creates_one():
    state = notifier.empty_state()

    assert notifier.record_run(state, ok_report(), now=NOW) == []
    assert kinds(notifier.record_run(state, failed_report(run_id='exec-3'), now=NOW)) == ['failure']
    assert state['last_run']['result'] == 'failure'
    assert state['last_run']['failure_signature'] == [['kkkontemp', '20261208'], ['kkkontemp', '20261209']]


def test_first_success_after_failure_creates_recovery():
    state = state_after(failed_report(run_id='exec-1'))

    notices = notifier.record_run(state, ok_report(run_id='exec-2'), now=NOW)

    assert kinds(notices) == ['recovery']
    assert notices[0]['text'].startswith('#### ✅ 텔레그램 수집 복구 (2026-12-09 08:00 KST)')
    assert notifier.record_run(state, ok_report(run_id='exec-3'), now=NOW) == []   # 두 번째 성공은 조용히


def test_setup_failure_creates_notice():
    state = notifier.empty_state()

    assert kinds(notifier.record_run(state, setup_failed_report(), now=NOW)) == ['failure']


def test_retry_with_same_failure_is_not_notified_twice():
    state = state_after(failed_report(run_id='exec-2'))

    assert notifier.record_run(state, failed_report(run_id='exec-2', attempt=1), now=NOW) == []
    assert len(state['pending']) == 1


def test_retry_with_different_failure_is_notified():
    state = state_after(failed_report(run_id='exec-2'))

    notices = notifier.record_run(state, failed_report(run_id='exec-2', channels=('valjuman',), attempt=1), now=NOW)

    assert kinds(notices) == ['failure']


def test_each_failed_execution_is_notified():
    state = state_after(failed_report(run_id='exec-1'))

    assert kinds(notifier.record_run(state, failed_report(run_id='exec-2'), now=NOW)) == ['failure']


def test_taken_over_lock_creates_abnormal_end_notice():
    previous = LockInfo(run_id='exec-1', started_at=(NOW - dt.timedelta(hours=5)).isoformat(), generation=1,
                        updated=NOW - dt.timedelta(hours=5))
    state = state_after(ok_report(run_id='exec-0', started_at=NOW - dt.timedelta(hours=10)))

    notices = notifier.record_run(state, ok_report(), taken_over=previous, now=NOW)

    assert kinds(notices) == ['abnormal_end']   # 비정상 종료한 실행도 실행으로 보므로 실행 공백은 아님
    assert '이전 실행 `exec-1`이 2026-12-09 03:00 KST에 시작한 뒤 잠금을 남기고 끝났습니다' in notices[0]['text']


def test_abnormal_end_of_same_execution_says_previous_attempt():
    previous = LockInfo(run_id='exec-2', started_at=(NOW - dt.timedelta(minutes=16)).isoformat(), generation=1,
                        updated=NOW - dt.timedelta(minutes=16))

    notices = notifier.record_run(notifier.empty_state(), ok_report(attempt=1), taken_over=previous, now=NOW)

    assert '이 실행의 이전 시도가' in notices[0]['text']


@pytest.mark.parametrize('hours_ago, expected', [(9, []), (10.5, ['gap'])])
def test_gap_since_last_run(hours_ago, expected):
    state = state_after(ok_report(run_id='exec-1', started_at=NOW - dt.timedelta(hours=hours_ago)))

    notices = notifier.record_run(state, ok_report(), now=NOW)

    assert kinds(notices) == expected
    if expected:
        assert '2026-12-08 21:30 KST에 시작한 뒤 10시간 동안 실행이 없었습니다' in notices[0]['text']


def test_no_gap_notice_on_first_run():
    assert notifier.record_run(notifier.empty_state(), ok_report(), now=NOW) == []


# --- 보관 한도와 전달 ---

def notice(text, created_at):
    return {'id': text, 'kind': 'failure', 'created_at': created_at.isoformat(), 'text': text}


def test_prune_drops_old_and_excess_notices():
    no_text = {'id': 'x', 'kind': 'failure', 'created_at': NOW.isoformat()}
    state = {'pending': [notice('old', NOW - dt.timedelta(days=8)), {'text': 'broken'}, no_text]
             + [notice(f'n{i}', NOW - dt.timedelta(minutes=60 - i)) for i in range(55)]}

    dropped = notifier.prune(state, NOW)

    assert dropped == 3 + 5
    assert [n['text'] for n in state['pending']] == [f'n{i}' for i in range(5, 55)]   # 최근 50개


def test_deliver_sends_oldest_first_and_stops_at_first_failure():
    state = {'pending': [notice('a', NOW), notice('b', NOW), notice('c', NOW)]}
    sent = []

    def send(text):
        if text == 'b':
            raise notifier.NotifyError('연결 실패: timed out')
        sent.append(text)

    assert notifier.deliver(state, send) == 1
    assert sent == ['a']
    assert [n['text'] for n in state['pending']] == ['b', 'c']


# --- 상태 파일과 실행 마무리 ---

@pytest.fixture
def bucket():
    return FakeBucket(clock=lambda: NOW)


@pytest.fixture
def store(bucket):
    return notifier.BatchStateStore(bucket, STATE)


def saved_state(bucket):
    return json.loads(bucket.objects[STATE]['data'])


def test_finish_stores_unsent_notices_and_delivers_them_next_run(bucket, store):
    def offline(text):
        raise notifier.NotifyError('연결 실패: timed out')

    notifier.finish_batch_run(store, failed_report(run_id='exec-1'), send=offline, clock=lambda: NOW)
    assert kinds(saved_state(bucket)['pending']) == ['failure']

    sent = []
    later = NOW + dt.timedelta(hours=5)
    notifier.finish_batch_run(store, ok_report(run_id='exec-2', started_at=later), send=sent.append,
                              clock=lambda: later)

    assert [t.splitlines()[0] for t in sent] == ['#### ❌ 텔레그램 수집 실패 (2026-12-09 08:00 KST)',
                                                 '#### ✅ 텔레그램 수집 복구 (2026-12-09 13:00 KST)']
    assert saved_state(bucket)['pending'] == []
    assert saved_state(bucket)['last_run']['run_id'] == 'exec-2'


def test_finish_without_webhook_only_stores(bucket, store):
    notifier.finish_batch_run(store, failed_report(), send=None, clock=lambda: NOW)

    assert kinds(saved_state(bucket)['pending']) == ['failure']


def test_finish_with_unreadable_state_sends_directly_and_does_not_save(bucket, store):
    bucket.put(STATE, json.dumps({'last_run': None, 'pending': [notice('keep-me', NOW)]}))

    def fail_download(op, name):
        if op == 'download':
            raise ServiceUnavailable('gcs down')

    bucket.hooks.append(fail_download)
    sent = []

    notifier.finish_batch_run(store, failed_report(), send=sent.append, clock=lambda: NOW)

    assert len(sent) == 1 and sent[0].startswith('#### ❌')
    bucket.hooks.clear()
    assert [n['text'] for n in saved_state(bucket)['pending']] == ['keep-me']   # 보관 목록을 덮어쓰지 않음


def test_finish_with_corrupt_state_starts_fresh(bucket, store):
    bucket.put(STATE, '{not json')

    notifier.finish_batch_run(store, failed_report(), send=None, clock=lambda: NOW)

    assert kinds(saved_state(bucket)['pending']) == ['failure']


def test_finish_never_raises(bucket, store):
    def fail_everything(op, name):
        raise ServiceUnavailable('gcs down')

    bucket.hooks.append(fail_everything)

    def send(text):
        raise RuntimeError('boom')

    notifier.finish_batch_run(store, failed_report(), send=send, clock=lambda: NOW)


# --- Mattermost 전송 ---

class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.requests.append({'path': self.path, 'type': self.headers['Content-Type'], 'body': body})
        self.send_response(self.server.status)
        self.end_headers()
        self.wfile.write(b'ok')

    def log_message(self, *args):
        pass


@pytest.fixture
def webhook_server():
    server = HTTPServer(('127.0.0.1', 0), _Handler)
    server.requests, server.status = [], 200
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def hook_url(server, key='abcd1234secretkey'):
    return f'http://127.0.0.1:{server.server_port}/hooks/{key}'


def test_send_posts_json_text(webhook_server):
    notifier.send_to_mattermost(hook_url(webhook_server), '#### ✅ 한글 알림')

    request = webhook_server.requests[0]
    assert request['path'] == '/hooks/abcd1234secretkey'
    assert request['type'] == 'application/json'
    assert json.loads(request['body']) == {'text': '#### ✅ 한글 알림'}


def test_send_http_error(webhook_server):
    webhook_server.status = 500

    with pytest.raises(notifier.NotifyError, match='HTTP 500'):
        notifier.send_to_mattermost(hook_url(webhook_server), 'x')


@pytest.mark.parametrize('url', [
    'http://127.0.0.1:9/hooks/abcd1234secretkey',   # 닫힌 포트
    'hooks/abcd1234secretkey',                      # 형식 오류 (urllib 은 주소를 오류 문구에 넣음)
    'http://[::1/hooks/abcd1234secretkey',          # 해석 오류
])
def test_send_errors_never_contain_webhook_key(url):
    with pytest.raises(notifier.NotifyError) as exc_info:
        notifier.send_to_mattermost(url, 'x', timeout=2)

    error = exc_info.value
    assert 'abcd1234secretkey' not in str(error)
    # 원래 예외(주소가 들어 있을 수 있음)가 연쇄 예외로 따라붙지 않아야 합니다.
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


def test_scrub_hides_url_and_key():
    url = 'https://mm.example.com/hooks/abcd1234secretkey'

    assert notifier._scrub(f'bad url {url} or key abcd1234secretkey', url) == 'bad url *** or key ***'


def test_make_sender_uses_env(webhook_server):
    assert notifier.make_sender({}) is None
    assert notifier.make_sender({'MATTERMOST_WEBHOOK_URL': '  '}) is None

    notifier.make_sender({'MATTERMOST_WEBHOOK_URL': hook_url(webhook_server)})('hello')

    assert json.loads(webhook_server.requests[0]['body']) == {'text': 'hello'}


# --- 요약 중단·복구 알림 ---

def summary_report(stats, started_at=NOW, ok=True, run_id='exec-2'):
    report = ok_report(run_id=run_id, started_at=started_at) if ok else failed_report(run_id=run_id,
                                                                                     started_at=started_at)
    report.result.summary_stats = stats
    return report


def stopped_stats(reason='인증 오류 (403 PERMISSION_DENIED)'):
    return SummaryStats(targets=3, deferred=3, calls=1, stop_reason=reason)


def summarized_stats(count=2):
    return SummaryStats(targets=count, summarized=count, calls=count)


def hours_later(hours):
    return NOW + dt.timedelta(hours=hours)


def test_summary_stop_is_notified_once_until_recovery():
    state = notifier.empty_state()

    first = notifier.record_run(state, summary_report(stopped_stats()), now=NOW)
    again = notifier.record_run(state, summary_report(stopped_stats('일일 한도 소진'), started_at=hours_later(5)),
                                now=hours_later(5))
    idle = notifier.record_run(state, summary_report(SummaryStats(targets=1, deferred=0, reused=1),
                                                     started_at=hours_later(9)), now=hours_later(9))
    recovered = notifier.record_run(state, summary_report(summarized_stats(), started_at=hours_later(14)),
                                    now=hours_later(14))

    assert kinds(first) == ['summary_stopped']
    assert again == [] and idle == []   # 중단이 이어지거나 Gemini 를 부르지 않은 실행은 알리지 않음
    assert kinds(recovered) == ['summary_recovered']
    assert state['summary_state']['status'] == 'ok'


def test_summary_stop_text():
    text = notifier.summary_stopped_text(summary_report(stopped_stats()), stopped_stats())

    assert text == ('#### 🛑 텔레그램 수집 요약 중단 (2026-12-09 08:00 KST)\n'
                    '- 사유: 인증 오류 (403 PERMISSION_DENIED)\n'
                    '- 요약하지 못한 글 3건은 요약 없이(null) 저장했고 '
                    '다음 실행에서 다시 시도합니다. 수집은 영향을 받지 않습니다.\n'
                    '- 중단이 이어지는 동안에는 다시 알리지 않습니다.\n'
                    '- 실행: `exec-2`')


def test_summary_recovered_text_says_since_when():
    state = notifier.empty_state()
    notifier.record_run(state, summary_report(stopped_stats()), now=NOW)

    notices = notifier.record_run(state, summary_report(summarized_stats(4), started_at=hours_later(5)),
                                  now=hours_later(5))

    assert notices[0]['text'] == ('#### ✅ 텔레그램 수집 요약 복구 (2026-12-09 13:00 KST)\n'
                                  '- 2026-12-09 08:00 KST부터 중단됐던 요약이 다시 됩니다. '
                                  '이번 실행에서 4건을 요약했습니다.\n'
                                  '- 실행: `exec-2`')


@pytest.mark.parametrize('summary_state', [None, 'stopped', {'status': 'unknown'}, ['x']])
def test_missing_or_unknown_summary_state_is_treated_as_ok(summary_state):
    state = notifier.empty_state()
    if summary_state is not None:
        state['summary_state'] = summary_state

    assert notifier.record_run(state, summary_report(summarized_stats()), now=NOW) == []
    assert kinds(notifier.record_run(state, summary_report(stopped_stats(), started_at=hours_later(1)),
                                     now=hours_later(1))) == ['summary_stopped']


def test_run_without_summary_phase_keeps_summary_state():
    state = notifier.empty_state()
    notifier.record_run(state, summary_report(stopped_stats()), now=NOW)
    before = dict(state['summary_state'])

    report = notifier.RunReport(run_id='exec-3', started_at=hours_later(1), ok=False,
                                error='텔레그램에 연결하지 못했습니다')
    notices = notifier.record_run(state, report, now=hours_later(1))

    assert kinds(notices) == ['failure']
    assert state['summary_state'] == before


def test_collection_failure_and_summary_stop_are_both_notified():
    notices = notifier.record_run(notifier.empty_state(), summary_report(stopped_stats(), ok=False), now=NOW)

    assert kinds(notices) == ['failure', 'summary_stopped']


def test_summary_state_is_saved_in_state_file(bucket, store):
    notifier.finish_batch_run(store, summary_report(stopped_stats()), send=None, clock=lambda: NOW)

    saved = saved_state(bucket)
    assert saved['summary_state'] == {'status': 'stopped', 'since': NOW.isoformat(),
                                      'reason': '인증 오류 (403 PERMISSION_DENIED)'}
    assert kinds(saved['pending']) == ['summary_stopped']
    assert store.load()['summary_state']['status'] == 'stopped'
