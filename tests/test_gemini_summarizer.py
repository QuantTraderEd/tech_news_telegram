import os
import sys
import json
import site
import logging
import subprocess

import httpx2
import pytest
from google.genai import types, errors

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import gemini_summarizer as gs  # noqa: E402
from src.gemini_summarizer import SummaryStatus  # noqa: E402

# 단위테스트 실행 커멘드 (Gemini 접속 없음)
# pytest -vs tests/test_gemini_summarizer.py

SECRET = 'AIza-test-secret-value'
LONG_TEXT = '반도체 업황 점검. ' * 80


class FakeClock:
    """단조 시계와 대기 함수. sleep 은 시간을 앞으로 돌리고 대기 기록을 남깁니다."""

    def __init__(self, now: float = 1000.0):
        self.now = now
        self.sleeps = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeResponse:
    def __init__(self, text, prompt_feedback=None, candidates=None):
        self.text = text
        self.prompt_feedback = prompt_feedback
        self.candidates = candidates or []


class FakeModels:
    """generate_content 가 차례대로 돌려줄 결과(응답 또는 예외)와 호출 기록. took 초만큼 시계를 돌립니다."""

    def __init__(self, clock: FakeClock, outcomes, took: float = 2.0):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.took = took
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append({'model': model, 'contents': contents, 'config': config})
        self.clock.now += self.took
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, models: FakeModels):
        self.models = models


def make(outcomes, took: float = 2.0):
    clock = FakeClock()
    models = FakeModels(clock, outcomes, took=took)
    summarizer = gs.GeminiSummarizer(FakeClient(models), clock=clock, sleep=clock.sleep)
    return summarizer, models, clock


def ok_response(items=('첫째 요점', '둘째 요점', '셋째 요점')):
    return FakeResponse(json.dumps(list(items), ensure_ascii=False))


def api_error(code, status, message='error', details=None):
    error = {'code': code, 'status': status, 'message': message}
    if details is not None:
        error['details'] = details
    return errors.APIError(code, {'error': error})


def rate_limited(retry_delay=None):
    details = []
    if retry_delay is not None:
        details.append({'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': retry_delay})
    return api_error(429, 'RESOURCE_EXHAUSTED', 'quota exceeded', details)


def timeout_ms(call) -> int:
    return call['config'].http_options.timeout


# --- 응답 정리 ---

def test_ok_response_becomes_three_bullet_lines():
    summarizer, models, _ = make([ok_response()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.status is SummaryStatus.OK and result.ok
    assert result.summary == '* 첫째 요점\n* 둘째 요점\n* 셋째 요점'
    assert result.attempts == 1 and result.elapsed == 2.0
    assert result.reason == ''


def test_parse_summary_cleans_bullets_spaces_and_extra_items():
    text = json.dumps(['  - 첫째\n요점 ', '• 둘째 요점', '', '2) 셋째 요점', '* 넷째 요점'], ensure_ascii=False)

    assert gs.parse_summary(text) == '* 첫째 요점\n* 둘째 요점\n* 셋째 요점'


def test_parse_summary_keeps_leading_numbers_that_are_not_bullets():
    text = json.dumps(['2026년 설비투자 확대', '3.5% 상승 전망', '-3.2% 하락', '1. HBM 증설'], ensure_ascii=False)

    assert gs.parse_summary(text) == '* 2026년 설비투자 확대\n* 3.5% 상승 전망\n* -3.2% 하락'
    assert gs.parse_summary(json.dumps(['1. 가', '2) 나', '-다'], ensure_ascii=False)) == '* 가\n* 나\n* 다'


def test_parse_summary_restores_percent_and_minus_symbols_when_source_uses_symbols():
    source = '매출 +44% 증가, 2년 수익률 -7%, 마진 3%p 개선'
    text = json.dumps(['매출 44퍼센트 증가', '2년 마이너스 7퍼센트 전망', '마진 3 퍼센트포인트 개선'], ensure_ascii=False)

    assert gs.parse_summary(text, source) == '* 매출 44% 증가\n* 2년 -7% 전망\n* 마진 3%p 개선'


def test_parse_summary_keeps_words_when_source_uses_them_or_no_source():
    text = json.dumps(['매출 44퍼센트 증가', '수익률 마이너스 7% 전망', '마이너스 성장 우려'], ensure_ascii=False)
    expected = '* 매출 44퍼센트 증가\n* 수익률 마이너스 7% 전망\n* 마이너스 성장 우려'

    assert gs.parse_summary(text, '매출이 44퍼센트 늘고 수익률은 마이너스 7%') == expected
    assert gs.parse_summary(text) == expected
    # 숫자가 붙지 않은 낱말은 원문에 없어도 바꾸지 않습니다
    assert gs.parse_summary(text, '수익률 -7%')[-len('* 마이너스 성장 우려'):] == '* 마이너스 성장 우려'


def test_parse_summary_restores_ai_when_source_writes_ai():
    text = json.dumps(['인공지능 도구 사용 확대', '인공지능 기반 추천 이동', '결제 생태계 변화'], ensure_ascii=False)

    assert gs.parse_summary(text, '구매자의 44%가 AI 도구 사용') == '* AI 도구 사용 확대\n* AI 기반 추천 이동\n* 결제 생태계 변화'
    # 원문이 "인공지능" 이라고 썼거나 "AI" 가 없으면 그대로 둡니다
    assert gs.parse_summary(text, '인공지능(AI) 도구 사용').startswith('* 인공지능 도구')
    assert gs.parse_summary(text, '머신러닝 도구 사용').startswith('* 인공지능 도구')


def test_restore_ai_adjusts_particles_and_skips_unknown_endings():
    source = 'AI 도구 사용 확대'

    assert gs.restore_symbols('인공지능을 활용한 추천', source) == 'AI를 활용한 추천'
    assert gs.restore_symbols('인공지능이 바꾸는 결제와 인공지능은 물론', source) == 'AI가 바꾸는 결제와 AI는 물론'
    assert gs.restore_symbols('인공지능과 클라우드, 인공지능으로 이동', source) == 'AI와 클라우드, AI로 이동'
    assert gs.restore_symbols('생성형 인공지능, 인공지능 기반', source) == '생성형 AI, AI 기반'
    # 조사를 맞출 수 없는 경우(서술격 조사, 다른 조사, 붙은 낱말)는 그대로 둡니다
    assert gs.restore_symbols('핵심은 인공지능이다', source) == '핵심은 인공지능이다'
    assert gs.restore_symbols('인공지능의 확산', source) == '인공지능의 확산'


def test_summarize_restores_percent_symbol_from_post_text():
    summarizer, _, _ = make([ok_response(('EPS 332퍼센트 급증', '2027년 50퍼센트 추가 성장', '목표치 상향'))])

    result = summarizer.summarize('2026년 EPS +332% 급증 후 2027년 +50% 추가 성장 전망. ' * 30)

    assert result.summary == '* EPS 332% 급증\n* 2027년 50% 추가 성장\n* 목표치 상향'


@pytest.mark.parametrize('text', [
    '["하나", "둘"]',                 # 3개 미만
    '["하나", "  ", "- ", "넷"]',     # 정리하고 나면 3개 미만
    '["하나", 2, null]',              # 문자열이 아닌 항목은 뺍니다
    '첫째 요점\n둘째 요점\n셋째 요점',  # JSON 이 아님
    '{"summary": ["가", "나", "다"]}',  # 배열이 아님
])
def test_parse_summary_rejects_bad_format(text):
    with pytest.raises(gs.SummaryFormatError):
        gs.parse_summary(text)


def test_bad_format_fails_only_that_post():
    summarizer, models, _ = make([FakeResponse('["하나", "둘"]'), ok_response()])

    first = summarizer.summarize(LONG_TEXT)
    second = summarizer.summarize(LONG_TEXT)

    assert first.status is SummaryStatus.FAILED and first.summary is None
    assert '형식 오류' in first.reason
    assert second.ok and not summarizer.stopped
    assert len(models.calls) == 2


def test_empty_response_fails_only_that_post_and_logs_reason(caplog):
    feedback = type('Feedback', (), {'block_reason': 'SAFETY'})()
    summarizer, _, _ = make([FakeResponse(None, prompt_feedback=feedback), ok_response()])

    with caplog.at_level(logging.ERROR, logger=gs.logger.name):
        first = summarizer.summarize(LONG_TEXT)

    assert first.status is SummaryStatus.FAILED
    assert 'block_reason=SAFETY' in first.reason
    assert 'block_reason=SAFETY' in caplog.text
    assert summarizer.summarize(LONG_TEXT).ok


def test_unexpected_error_fails_only_that_post():
    summarizer, _, _ = make([ValueError('boom'), ok_response()])

    first = summarizer.summarize(LONG_TEXT)

    assert first.status is SummaryStatus.FAILED and 'ValueError' in first.reason
    assert summarizer.summarize(LONG_TEXT).ok


def test_other_bad_request_fails_only_that_post():
    summarizer, _, _ = make([api_error(400, 'INVALID_ARGUMENT', 'Request contains an invalid argument.'),
                             ok_response()])

    first = summarizer.summarize(LONG_TEXT)

    assert first.status is SummaryStatus.FAILED and '400 INVALID_ARGUMENT' in first.reason
    assert not summarizer.stopped


# --- 재시도 ---

def test_rate_limit_is_retried_with_default_delays():
    summarizer, models, clock = make([rate_limited(), api_error(503, 'UNAVAILABLE'), ok_response()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.ok and result.attempts == 3
    assert clock.sleeps == [5.0, 10.0]
    assert result.elapsed == 3 * 2.0 + 5.0 + 10.0


def test_server_retry_delay_is_followed_with_margin():
    summarizer, _, clock = make([rate_limited('7s'), ok_response()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.ok and clock.sleeps == [8.0]


def test_connection_error_is_retried():
    summarizer, models, clock = make([httpx2.ConnectError('connection refused'),
                                      httpx2.RemoteProtocolError('server disconnected'),
                                      ok_response()])

    assert summarizer.summarize(LONG_TEXT).ok
    assert len(models.calls) == 3 and clock.sleeps == [5.0, 10.0]


def test_long_server_retry_delay_stops_without_waiting():
    summarizer, models, clock = make([rate_limited('45s'), ok_response()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.status is SummaryStatus.STOPPED and '45초' in result.reason
    assert clock.sleeps == []
    # 중단 뒤에는 Gemini 를 부르지 않습니다.
    again = summarizer.summarize(LONG_TEXT)
    assert again.status is SummaryStatus.STOPPED and again.attempts == 0
    assert len(models.calls) == 1


def test_retry_exhausted_stops():
    summarizer, models, _ = make([rate_limited(), rate_limited(), rate_limited()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.status is SummaryStatus.STOPPED and '3회' in result.reason
    assert result.attempts == 3 and summarizer.stopped


def test_retry_not_possible_within_call_limit_stops():
    # 응답이 느려서(25초) 두 번째 대기 뒤에는 호출당 한도(60초) 안에 시도할 시간이 없습니다.
    summarizer, models, clock = make([rate_limited(), rate_limited(), ok_response()], took=25.0)

    result = summarizer.summarize(LONG_TEXT)

    assert result.status is SummaryStatus.STOPPED and '재시도할 수 없음' in result.reason
    assert len(models.calls) == 2 and clock.sleeps == [5.0]


# --- 재시도 없이 중단 ---

@pytest.mark.parametrize('error, reason', [
    (httpx2.ReadTimeout('timed out'), 'ReadTimeout'),
    (api_error(504, 'DEADLINE_EXCEEDED'), '504'),
    (api_error(401, 'UNAUTHENTICATED'), '인증 오류'),
    (api_error(403, 'PERMISSION_DENIED'), '권한 오류'),
    (api_error(404, 'NOT_FOUND', 'models/gemini-x is not found'), '모델을 찾을 수 없음'),
    (api_error(400, 'INVALID_ARGUMENT', 'API key not valid. Please pass a valid API key.',
               [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'reason': 'API_KEY_INVALID'}]), 'API 키 오류'),
    (api_error(400, 'FAILED_PRECONDITION', 'User location is not supported for the API use.'), '사용 조건 오류'),
])
def test_errors_that_stop_without_retry(error, reason):
    summarizer, models, clock = make([error, ok_response()])

    result = summarizer.summarize(LONG_TEXT)

    assert result.status is SummaryStatus.STOPPED and reason in result.reason
    assert result.attempts == 1 and clock.sleeps == []
    assert summarizer.stopped and summarizer.stop_reason == result.reason
    assert summarizer.summarize(LONG_TEXT).status is SummaryStatus.STOPPED
    assert len(models.calls) == 1


# --- 시간 한도 ---

def test_call_limit_is_passed_as_response_timeout():
    summarizer, models, _ = make([ok_response()])

    summarizer.summarize(LONG_TEXT)

    assert timeout_ms(models.calls[0]) == 60_000


def test_later_run_deadline_keeps_call_limit():
    summarizer, models, clock = make([ok_response()])

    summarizer.summarize(LONG_TEXT, deadline=clock.now + 300)

    assert timeout_ms(models.calls[0]) == 60_000


def test_nearer_run_deadline_is_passed_as_response_timeout():
    summarizer, models, clock = make([ok_response()])

    summarizer.summarize(LONG_TEXT, deadline=clock.now + 25.5)

    assert timeout_ms(models.calls[0]) == 25_500


def test_retry_wait_is_counted_in_response_timeout():
    summarizer, models, _ = make([rate_limited(), ok_response()])

    summarizer.summarize(LONG_TEXT)

    # 첫 응답 2초 + 대기 5초를 쓰고 남은 53초
    assert [timeout_ms(call) for call in models.calls] == [60_000, 53_000]


@pytest.mark.parametrize('remaining', [-5.0, 0.0, 9.9])
def test_no_call_when_run_deadline_too_close(remaining):
    summarizer, models, clock = make([ok_response()])

    result = summarizer.summarize(LONG_TEXT, deadline=clock.now + remaining)

    assert result.status is SummaryStatus.DEFERRED and result.attempts == 0
    assert models.calls == [] and not summarizer.stopped


def test_timeout_bound_by_run_deadline_defers_without_stopping():
    summarizer, _, clock = make([httpx2.ReadTimeout('timed out'), ok_response()])

    result = summarizer.summarize(LONG_TEXT, deadline=clock.now + 30)

    assert result.status is SummaryStatus.DEFERRED and not summarizer.stopped
    assert summarizer.summarize(LONG_TEXT).ok


def test_retry_not_possible_within_run_deadline_defers_without_stopping():
    summarizer, models, clock = make([rate_limited(), ok_response()])

    result = summarizer.summarize(LONG_TEXT, deadline=clock.now + 15)

    assert result.status is SummaryStatus.DEFERRED and not summarizer.stopped
    assert len(models.calls) == 1 and clock.sleeps == []


# --- 요청 내용 ---

def test_request_uses_model_prompt_and_json_schema_without_sdk_retry():
    summarizer, models, _ = make([ok_response()])

    summarizer.summarize('  HBM 증설 계획 정리  ')

    call = models.calls[0]
    config = call['config']
    assert call['model'] == 'gemini-3.5-flash-lite'
    assert '게시글:\n---\nHBM 증설 계획 정리\n---' in call['contents']
    assert '명사형으로 끝나는 개조식' in call['contents']
    # 7단계(GCP VM) 검증에서 더한 규칙: 원래 말한 쪽을 주어로, 모음 글은 소식을 구체적으로, 수치는 가리키는 대상과 함께
    assert '원래 말한 기업·기관·사람을 주어로' in call['contents'] and '자신의 전망·추정치·투자의견을 낸 분석 글' in call['contents']
    assert '여러 소식을 모은 글' in call['contents']
    assert '그 수치가 가리키는 대상·기간과 함께' in call['contents']
    assert config.http_options.retry_options.attempts == 1
    assert config.automatic_continuation is False
    assert config.cache_control == types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF)
    assert config.response_mime_type == 'application/json'
    assert config.response_json_schema == {'type': 'array', 'items': {'type': 'string'}, 'minItems': 3, 'maxItems': 3}


def test_long_text_is_truncated_in_prompt():
    prompt = gs.build_prompt('가' * 8000 + 'Ω' * 100)

    assert '가' * 8000 in prompt and 'Ω' not in prompt


# --- API 키 ---

def write_config(tmp_path, data) -> str:
    path = tmp_path / 'config.json'
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
    return str(path)


def test_api_key_from_env_without_reading_config(tmp_path):
    key = gs.load_api_key(env={'GEMINI_API_KEY': f' {SECRET} '}, config_path=str(tmp_path / 'missing.json'))

    assert key == SECRET


def test_api_key_from_config_when_env_missing_or_blank(tmp_path):
    config_path = write_config(tmp_path, {'gemini_api_key': SECRET, 'tele_api_id': '1'})

    assert gs.load_api_key(env={}, config_path=config_path) == SECRET
    assert gs.load_api_key(env={'GEMINI_API_KEY': '  '}, config_path=config_path) == SECRET


@pytest.mark.parametrize('content', [
    None,                                   # 파일 없음
    {'tele_api_id': '1'},                   # 키 없음
    {'gemini_api_key': '  '},               # 빈 값
    {'gemini_api_key': 123},                # 문자열이 아님
    ['gemini_api_key'],                     # dict 가 아님
    '{"gemini_api_key": "x",}',             # JSON 오류
])
def test_missing_api_key_raises_setup_error(tmp_path, content):
    config_path = str(tmp_path / 'missing.json') if content is None else write_config(tmp_path, content)

    with pytest.raises(gs.SummarizerSetupError) as exc_info:
        gs.load_api_key(env={}, config_path=config_path)

    assert 'API 키' in str(exc_info.value) or '설정 파일' in str(exc_info.value)


def test_setup_error_message_does_not_include_config_values(tmp_path):
    config_path = write_config(tmp_path, f'{{"gemini_api_key": "{SECRET}",}}')

    with pytest.raises(gs.SummarizerSetupError) as exc_info:
        gs.load_api_key(env={}, config_path=config_path)

    assert SECRET not in str(exc_info.value)


def test_create_summarizer_uses_loaded_key(monkeypatch, tmp_path):
    created = {}

    class Client:
        def __init__(self, api_key):
            created['api_key'] = api_key

    monkeypatch.setattr(gs.genai, 'Client', Client)

    summarizer = gs.create_summarizer(env={'GEMINI_API_KEY': SECRET}, config_path=str(tmp_path / 'missing.json'))

    assert created == {'api_key': SECRET}
    assert isinstance(summarizer.client, Client) and not summarizer.stopped


def test_import_reads_no_api_key():
    # 새 프로세스에서 환경 변수를 비우고 config.json 을 열지 못하게 한 뒤 import 합니다.
    code = (
        "import builtins\n"
        "real_open = builtins.open\n"
        "def guarded_open(file, *args, **kwargs):\n"
        "    assert 'config.json' not in str(file), 'config.json opened on import'\n"
        "    return real_open(file, *args, **kwargs)\n"
        "builtins.open = guarded_open\n"
        "import src.gemini_summarizer as gs\n"
        "assert not hasattr(gs, 'client') and not hasattr(gs, 'api_key')\n"
    )
    env = {key: value for key, value in os.environ.items() if key != 'GEMINI_API_KEY'}

    completed = subprocess.run([sys.executable, '-c', code], cwd=pjt_home_path, env=env,
                               capture_output=True, text=True, timeout=60)

    assert completed.returncode == 0, completed.stderr
