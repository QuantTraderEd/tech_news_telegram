"""
Gemini 로 텔레그램 게시글을 한국어 세 줄로 요약합니다.
(doc/DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md "Gemini 호출", "프롬프트와 응답 형식", "실패 처리")

tech_news_summary_mcp 의 tweet_summarizer.call_gemini_api 를 옮겨 오되 아래를 고쳤습니다.

- import 할 때 API 키를 읽거나 클라이언트를 만들지 않습니다. 키 없이도 수집 스크립트를 import 할 수 있습니다.
- 클라이언트, 시계, 대기 함수를 생성자 인자로 받습니다. 단위 테스트에서 가짜로 바꿉니다.
- 15분짜리 작업에 맞게 한도를 줄였습니다. 호출 한 번(응답 대기와 재시도 대기 합계)은 60초 안에 끝나고,
  실행당 요약 시간 한도(deadline)가 더 가까우면 그때까지만 씁니다.
- Gemini 를 쓸 수 없다고 판단하면(중단) 일정 시간이 아니라 이번 실행의 남은 요약을 모두 건너뜁니다.
- 실패 문구 대신 결과 상태를 돌려줍니다. 호출한 쪽은 요약이 없으면 summary 를 null 로 둡니다.

google-genai SDK 는 응답 대기 시간을 주지 않으면 한없이 기다리고, 재시도 설정이 있으면 SDK 안에서 재시도합니다.
그래서 요청마다 남은 시간을 응답 대기 시간으로 넘기고 SDK 자체 재시도는 꺼서, 대기와 재시도를 이 모듈에서만 다룹니다.

API 키는 로그, 오류 메시지, 결과의 사유에 넣지 않습니다.
"""
import os
import re
import sys
import enum
import json
import math
import time
import logging
from dataclasses import dataclass

import httpx2
from google import genai
from google.genai import types, errors

try:
    # google-genai 는 기본으로 httpx2 로 요청하고, GOOGLE_GENAI_HTTP_CLIENT=httpx 일 때만 httpx 를 씁니다.
    # httpx 는 선택 설치입니다.
    import httpx
except ImportError:
    httpx = None

# 로깅 설정 (다른 src 모듈과 같은 형식으로 표준 출력에 씁니다)
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, 'config.json')

ENV_API_KEY = 'GEMINI_API_KEY'     # Cloud Run 은 Secret Manager 'gemini-api-key' 값을 이 환경 변수로 받습니다
CONFIG_API_KEY = 'gemini_api_key'  # 수동 실행에서 환경 변수가 없을 때 읽는 config.json 키

GEMINI_MODEL = 'gemini-3.5-flash-lite'

SUMMARY_INPUT_MAX_CHARS = 8000    # 본문이 이보다 길면 앞부분만 보냅니다. 비정상적으로 긴 병합 글의 비용을 묶습니다
SUMMARY_LINE_COUNT = 3
SUMMARY_BULLET = '*'              # 저장 형식에서 요약 줄 앞에 붙이는 불릿 기호: "* 문장1\n* 문장2\n* 문장3"

GEMINI_CALL_TIME_LIMIT = 60.0     # 호출 한 번에 쓰는 총 시간(초): 응답 대기 + 재시도 대기
GEMINI_MAX_ATTEMPTS = 3           # 최초 호출을 포함한 최대 시도 횟수
GEMINI_RETRY_BASE_DELAY = 5.0     # 서버가 대기 시간을 알려 주지 않을 때의 첫 대기(초). 이후 2배 (5, 10)
GEMINI_RETRY_MAX_DELAY = 30.0     # 한 번에 기다리는 최대 시간(초). 서버 권장 대기가 이보다 길면 재시도하지 않습니다
GEMINI_RETRY_DELAY_MARGIN = 1.0   # 서버가 알려 준 대기 시간에 더하는 여유(초)
GEMINI_MIN_ATTEMPT_TIME = 10.0    # 한 번 시도하려면 남아 있어야 하는 최소 시간(초). 모자라면 호출하지 않습니다

# 잠시 기다린 뒤 다시 시도할 HTTP 상태 코드: 429(한도 초과), 503(과부하)
GEMINI_RETRYABLE_STATUS_CODES = (429, 503)
# 서버가 요청의 시간 한도 안에 처리하지 못했을 때의 상태 코드(DEADLINE_EXCEEDED)
GEMINI_SERVER_TIMEOUT_STATUS_CODE = 504
# 다음 글도 같은 이유로 실패할 오류: 인증(401), 권한(403), 모델 없음(404).
# 400 은 API 키가 잘못됐거나 프로젝트 상태(지역 제한, 결제 미설정 등) 때문일 때만 중단합니다.
# (_stop_reason_for_api_error)
GEMINI_STOP_STATUS_CODES = {401: '인증 오류', 403: '권한 오류', 404: '모델을 찾을 수 없음'}

# google-genai 는 전송 계층 예외를 SDK 예외(errors.APIError)로 감싸지 않고 httpx2(기본)/httpx 의 예외 그대로 올립니다.
# 두 묶음은 TransportError 아래의 서로 다른 갈래라 겹치지 않습니다.
# 응답 대기 시간 초과 (ConnectTimeout, ReadTimeout, WriteTimeout, PoolTimeout)
GEMINI_TIMEOUT_ERRORS = tuple(module.TimeoutException for module in (httpx2, httpx) if module is not None)
# 연결 실패·끊김 (ConnectError, ReadError, WriteError, CloseError, RemoteProtocolError). 503 처럼 재시도합니다.
GEMINI_CONNECTION_ERRORS = tuple(
    error_cls
    for module in (httpx2, httpx) if module is not None
    for error_cls in (module.NetworkError, module.RemoteProtocolError)
)

# 429 응답 본문의 error.details 중 서버 권장 대기 시간을 담은 항목의 @type
_RETRY_INFO_TYPE = 'type.googleapis.com/google.rpc.RetryInfo'
# 400 응답 본문의 error.details 중 오류 원인을 담은 항목의 @type
_ERROR_INFO_TYPE = 'type.googleapis.com/google.rpc.ErrorInfo'

# 2026-12-13 맥북 표본 검증(5단계)에서 고침:
#   첫 줄에 주제·결론(분석 기관, 투자의견·목표주가), 원문에 없는 인과·확정 표현 금지, 단위·기호 원문 표기, 반복 금지.
# 2026-12-13 GCP VM 검증(7단계)에서 더함:
#   기업 발표 등을 전하는 글은 원래 말한 쪽을 주어로(자신의 전망·투자의견을 낸 분석 글은 기관명), 투자의견 예시,
#   모음 글은 소식을 구체적으로, 수치는 가리키는 대상·기간과 함께, 같은 주어 되풀이 금지와 한 줄에 요점 하나,
#   퍼센트·AI 표기 예시. 그래도 남는 "퍼센트"·"마이너스"·"인공지능" 풀어 쓰기는 응답 정리에서 되돌립니다(restore_symbols).
# 이전 판 요약은 본문이 같으면 이어 붙이므로, 프롬프트를 고치면 새 글(또는 본문이 바뀐 글)부터 적용됩니다.
PROMPT_TEMPLATE = """다음은 텔레그램 투자·기술 채널의 게시글이다. 핵심 내용을 한국어 세 줄로 요약하라.
- 첫 줄에는 글의 주제와 결론을 쓴다. 제목이 있으면 제목이 말하는 핵심을 빠뜨리지 않는다.
- 증권사·기관이 자신의 전망·추정치·투자의견을 낸 분석 글이면 첫 줄에 기관명과 대상 기업을 쓰고, \
투자의견(매수, 비중확대 등)과 목표주가가 있으면 함께 쓴다.
- 기업의 실적 발표·공시·컨퍼런스콜, 기사, 다른 사람의 글을 전하는 글이면 원래 말한 기업·기관·사람을 주어로 쓴다. \
글머리에 증권사나 채널 이름이 있어도 그쪽이 말하거나 발표한 것처럼 쓰지 않는다. \
원래 말한 쪽이 글 끝의 출처 표기에만 있어도 그 이름을 쓴다. \
예: "A사, 3분기 매출 …"로 쓰고 "○○증권, A사 실적 발표"로 쓰지 않는다.
- 나머지 두 줄에는 결론을 뒷받침하는 가장 중요한 근거나 수치를 쓴다.
- 여러 소식을 모은 글(뉴스 모음, 시황 정리 등)이면 위의 첫 줄·나머지 두 줄 규칙 대신, \
가장 중요한 소식 세 가지를 한 줄에 하나씩 구체적으로 쓴다. "동향 요약"처럼 내용 없는 줄은 쓰지 않는다.
- 수치는 원문에서 그 수치가 가리키는 대상·기간과 함께 쓴다. 서로 다른 대상이나 연도의 수치·내용을 한 문장으로 합치지 않는다.
- 첫 줄에 쓴 주어를 나머지 두 줄에서 되풀이하지 않는다. 한 줄에는 요점 하나만 쓴다.
- 각 줄은 명사형으로 끝나는 개조식으로 쓴다. 예: "HBM 수요 증가로 하반기 실적 개선 전망"
- 각 줄은 80자 안팎을 넘기지 않는다.
- 세 줄에 같은 내용을 되풀이하지 않는다.
- 게시글에 있는 내용만 쓰고, 추측이나 평가, 원문에 없는 인과관계를 더하지 않는다.
- 예정·전망·추정은 확정된 사실처럼 쓰지 않는다.
- 숫자, 단위와 기호(%, $ 등), 날짜, 기업명, 종목명, 제품명은 원문 표기 그대로 쓴다. \
예: "44%"를 "44퍼센트"로, "AI"를 "인공지능"으로 바꾸지 않는다.
- 인사말, 채널 홍보, 출처 표기와 링크, 면책 문구는 넣지 않는다.
- 원문이 한국어가 아니어도 한국어로 쓴다.

게시글:
---
{text}
---"""

# 응답 형식: 문자열 3개짜리 배열. 자유 형식이면 불렛 기호와 줄 수가 응답마다 달라질 수 있습니다.
RESPONSE_JSON_SCHEMA = {
    'type': 'array',
    'items': {'type': 'string'},
    'minItems': SUMMARY_LINE_COUNT,
    'maxItems': SUMMARY_LINE_COUNT,
}

# 문장 앞의 불렛 기호나 번호: "- ", "* ", "• ", "· ", "1. ", "2) " 등.
# 숫자 앞의 "-"(예: "-3.2% 하락")나 소수점(예: "3.5% 상승")은 내용이므로 지우지 않습니다.
_LEADING_BULLET = re.compile(r'^(?:[•·‣◦▪▫●○■□]+\s*|[-*–—]+(?![\d.])\s*|\d{1,2}[.)]\s+)')

# 원문이 "44%", "-7%", "AI" 로 쓴 것을 모델이 "44퍼센트", "마이너스 7퍼센트", "인공지능" 으로 풀어 쓰는 경우가 있습니다.
# 프롬프트로 막히지 않아(7단계 검증) 응답을 정리할 때 되돌립니다. 원문에 그 낱말이 있으면 원문 표기이므로 두고,
# 숫자가 붙지 않은 낱말(예: "마이너스 성장")은 바꾸지 않습니다.
_PERCENT_POINT_WORD = re.compile(r'(\d)\s*퍼센트\s*포인트')
_PERCENT_WORD = re.compile(r'(\d)\s*퍼센트')
_MINUS_WORD = re.compile(r'마이너스\s*(?=\d[\d,.]*\s*%)')
# "인공지능" 은 받침이 있어 뒤 조사가 "AI" 와 다릅니다. 맞출 수 있는 조사(을·은·이·과·으로)는 바꿔 붙이고,
# 그 밖의 한글이 바로 이어지면(예: "인공지능이다", "인공지능의") 어색해지지 않도록 그대로 둡니다.
_AI_WORD = '인공지능'
_AI_WORD_WITH_PARTICLE = re.compile(r'인공지능(으로|을|은|과|이)?(?![가-힣])')
_AI_PARTICLES = {'으로': '로', '을': '를', '은': '는', '과': '와', '이': '가'}


class SummarizerSetupError(Exception):
    """API 키가 없는 것처럼 요약을 시작할 수 없는 오류. 메시지에 키 값은 들어가지 않습니다."""


class SummaryFormatError(ValueError):
    """Gemini 응답이 약속한 형식(문장 3개 이상인 JSON 배열)이 아닙니다."""


class SummaryStatus(enum.Enum):
    OK = 'ok'                # 요약을 만들었습니다
    FAILED = 'failed'        # 이 글만 실패했습니다. 다음 글은 계속 요약합니다
    STOPPED = 'stopped'      # Gemini 를 쓸 수 없습니다. 이번 실행의 남은 요약을 모두 건너뜁니다
    DEFERRED = 'deferred'    # 실행당 시간 한도에 닿아 요약하지 못했습니다. 다음 실행으로 넘깁니다


@dataclass(frozen=True)
class SummaryResult:
    status: SummaryStatus
    summary: str = None      # status 가 OK 일 때만 있습니다: "* 문장1\n* 문장2\n* 문장3"
    reason: str = ''         # 실패·중단·보류 사유 (로그와 알림용)
    attempts: int = 0        # Gemini 에 보낸 요청 수
    elapsed: float = 0.0     # summarize 에서 쓴 시간(초). 응답 대기와 재시도 대기를 포함합니다

    @property
    def ok(self) -> bool:
        return self.status is SummaryStatus.OK


def load_api_key(env=None, config_path: str = DEFAULT_CONFIG_PATH) -> str:
    """
    Gemini API 키를 읽습니다. 환경 변수 GEMINI_API_KEY 가 있으면 그 값, 없으면 config.json 의 gemini_api_key 입니다.
    config.json 은 환경 변수가 없을 때만 읽습니다.

    :param env: 환경 변수 매핑 (기본값: os.environ)
    :raises SummarizerSetupError: 키가 어디에도 없거나 config.json 을 읽을 수 없는 경우
    """
    env = os.environ if env is None else env
    api_key = (env.get(ENV_API_KEY) or '').strip()
    if api_key:
        return api_key

    missing = f"API 키가 없습니다. 환경 변수 {ENV_API_KEY} 나 config.json 의 '{CONFIG_API_KEY}' 를 지정해주세요."
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
    except FileNotFoundError:
        raise SummarizerSetupError(f"{missing} (설정 파일 '{config_path}' 없음)") from None
    except (OSError, ValueError) as e:
        # JSONDecodeError 는 ValueError 입니다. 메시지에는 위치만 나오고 파일 내용은 나오지 않습니다.
        raise SummarizerSetupError(
            f"설정 파일 '{config_path}' 을 읽을 수 없습니다 ({type(e).__name__}: {e}).") from None
    if not isinstance(config, dict):
        raise SummarizerSetupError(f"설정 파일 '{config_path}' 의 형식이 잘못되었습니다.")
    value = config.get(CONFIG_API_KEY)
    api_key = value.strip() if isinstance(value, str) else ''
    if not api_key:
        raise SummarizerSetupError(missing)
    return api_key


def create_summarizer(env=None, config_path: str = DEFAULT_CONFIG_PATH) -> 'GeminiSummarizer':
    """
    API 키를 읽어 실제 Gemini 클라이언트로 요약기를 만듭니다. (네트워크에 접속하지 않습니다)

    :raises SummarizerSetupError: API 키가 없는 경우
    """
    api_key = load_api_key(env=env, config_path=config_path)
    return GeminiSummarizer(genai.Client(api_key=api_key))


def build_prompt(text: str) -> str:
    """본문을 넣은 프롬프트. 본문이 SUMMARY_INPUT_MAX_CHARS 보다 길면 앞부분만 넣습니다."""
    return PROMPT_TEMPLATE.format(text=text.strip()[:SUMMARY_INPUT_MAX_CHARS])


def _clean_line(line: str) -> str:
    """앞뒤 공백과 앞쪽 불렛 기호를 지우고, 줄바꿈을 포함한 연속 공백을 한 칸으로 줄입니다."""
    line = ' '.join(line.split())
    return _LEADING_BULLET.sub('', line, count=1).strip()


def restore_symbols(line: str, source_text: str) -> str:
    """
    원문에 없는 "N퍼센트", "N퍼센트포인트", "마이너스 N%" 를 원문 표기인 "N%", "N%p", "-N%" 로 되돌립니다.
    원문이 "AI" 라고 쓰고 "인공지능" 은 쓰지 않았으면 "인공지능" 을 "AI" 로 되돌립니다.
    """
    if '퍼센트' not in source_text:
        line = _PERCENT_POINT_WORD.sub(r'\1%p', line)
        line = _PERCENT_WORD.sub(r'\1%', line)
    if '마이너스' not in source_text:
        line = _MINUS_WORD.sub('-', line)
    if _AI_WORD not in source_text and 'AI' in source_text:
        line = _AI_WORD_WITH_PARTICLE.sub(lambda m: 'AI' + _AI_PARTICLES.get(m.group(1), ''), line)
    return line


def parse_summary(response_text: str, source_text: str = None) -> str:
    """
    Gemini 응답(JSON 문자열 배열)을 저장 형식 "* 문장1\\n* 문장2\\n* 문장3" 으로 바꿉니다.
    줄 앞 불릿 기호는 SUMMARY_BULLET 입니다.

    문장마다 앞뒤 공백과 불렛 기호를 지우고 빈 문장은 뺍니다. 3개를 넘으면 앞의 3개를 씁니다.
    source_text(원문)를 주면 원문에 없는 "퍼센트"·"마이너스"·"인공지능" 표기를 원문 표기로 되돌립니다(restore_symbols).
    :raises SummaryFormatError: JSON 배열이 아니거나 남은 문장이 3개보다 적은 경우
    """
    try:
        items = json.loads(response_text)
    except ValueError:
        raise SummaryFormatError(f'응답이 JSON 이 아닙니다: {response_text[:200]!r}') from None
    if not isinstance(items, list):
        raise SummaryFormatError(f'응답이 배열이 아닙니다: {type(items).__name__}')
    lines = [line for line in (_clean_line(item) for item in items if isinstance(item, str)) if line]
    if isinstance(source_text, str):
        lines = [restore_symbols(line, source_text) for line in lines]
    if len(lines) < SUMMARY_LINE_COUNT:
        raise SummaryFormatError(f'요약 문장이 {len(lines)}개입니다 ({SUMMARY_LINE_COUNT}개 필요)')
    return '\n'.join(f'{SUMMARY_BULLET} {line}' for line in lines[:SUMMARY_LINE_COUNT])


def _error_body(exc) -> dict:
    """errors.APIError 의 응답 본문 중 error 객체. 형식이 예상과 다르면 빈 dict 입니다."""
    body = getattr(exc, 'details', None)
    if not isinstance(body, dict):
        return {}
    error = body.get('error', body)
    return error if isinstance(error, dict) else {}


def _error_details(exc) -> list:
    details = _error_body(exc).get('details')
    return [detail for detail in details if isinstance(detail, dict)] if isinstance(details, list) else []


def server_retry_delay(exc):
    """
    429 응답 본문의 서버 권장 대기 시간(google.rpc.RetryInfo 의 retryDelay)을 초로 돌려줍니다. 없으면 None 입니다.

    본문은 보통 아래 모양입니다.
      {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "...",
                 "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "28s"}, ...]}}
    """
    for detail in _error_details(exc):
        if detail.get('@type') != _RETRY_INFO_TYPE:
            continue
        # retryDelay 는 "28s", "0.500s" 처럼 초 단위 숫자 뒤에 s 가 붙은 문자열입니다 (protobuf Duration 의 JSON 표현)
        retry_delay = detail.get('retryDelay')
        if not isinstance(retry_delay, str) or not retry_delay.endswith('s'):
            continue
        try:
            delay = float(retry_delay[:-1])
        except ValueError:
            continue
        if math.isfinite(delay) and delay > 0:
            return delay
    return None


def _stop_reason_for_api_error(exc) -> str:
    """다음 글도 같은 이유로 실패할 API 오류면 중단 사유를, 아니면 빈 문자열을 돌려줍니다."""
    label = GEMINI_STOP_STATUS_CODES.get(exc.code)
    if label:
        return f'{label} ({exc.code} {exc.status})'
    if exc.code == 400:
        reasons = {detail.get('reason') for detail in _error_details(exc) if detail.get('@type') == _ERROR_INFO_TYPE}
        if 'API_KEY_INVALID' in reasons or 'API key' in str(exc.message or ''):
            return f'API 키 오류 ({exc.code} {exc.status})'
        if exc.status == 'FAILED_PRECONDITION':
            # 지역 제한, 결제 미설정처럼 프로젝트 상태 때문에 모든 요청이 거절되는 경우
            return f'사용 조건 오류 ({exc.code} {exc.status}: {exc.message})'
    return ''


def _error_name(exc) -> str:
    """로그와 사유에 쓰는 짧은 이름: API 오류는 상태 코드와 상태(예: 429 RESOURCE_EXHAUSTED), 전송 오류는 예외 이름"""
    if isinstance(exc, errors.APIError):
        return f'{exc.code} {exc.status}'
    return type(exc).__name__


def _describe_error(exc) -> str:
    """로그용 오류 설명: API 오류는 응답 본문 포함, 전송 오류는 예외 이름을 앞에 붙입니다."""
    if isinstance(exc, errors.APIError):
        return str(exc)
    return f'{type(exc).__name__}: {exc}'


def _describe_empty_response(response) -> str:
    """텍스트가 없는 응답의 원인(프롬프트 차단 사유, 첫 후보의 종료 사유)"""
    prompt_feedback = getattr(response, 'prompt_feedback', None)
    candidates = getattr(response, 'candidates', None) or []
    block_reason = getattr(prompt_feedback, 'block_reason', None)
    finish_reason = getattr(candidates[0], 'finish_reason', None) if candidates else None
    return f'block_reason={block_reason}, finish_reason={finish_reason}'


def request_config(timeout_ms: int) -> types.GenerateContentConfig:
    """
    generate_content 한 번에 쓰는 요청 설정입니다.

    - timeout: 응답 대기 시간(밀리초). SDK 는 0 이나 None 이면 한없이 기다리므로 1 이상만 넘깁니다.
    - retry_options(attempts=1): SDK 자체 재시도를 끕니다. 요청별 설정이 클라이언트 설정보다 우선합니다.
    - automatic_continuation=False: 응답이 CONTINUATION 으로 끝나도 SDK 가 후속 요청을 보내지 않게 합니다.
      후속 요청마다 응답 대기 시간이 새로 적용되어 호출당 시간 한도를 넘길 수 있기 때문입니다.
    - cache_control(mode=OFF): 요청별 암시적 컨텍스트 캐시 쓰기를 끕니다.
    - 응답은 문자열 3개짜리 JSON 배열로 받습니다.
    """
    return types.GenerateContentConfig(
        http_options=types.HttpOptions(
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
        automatic_continuation=False,
        cache_control=types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF),
        response_mime_type='application/json',
        response_json_schema=RESPONSE_JSON_SCHEMA,
    )


class GeminiSummarizer:
    """
    게시글 하나를 요약합니다. 실행 하나에서 한 객체를 만들어 여러 글에 씁니다.

    한 번 중단(STOPPED)되면 그 뒤의 summarize 는 Gemini 를 부르지 않고 바로 STOPPED 를 돌려줍니다.

    :param client: google.genai.Client 또는 같은 모양의 가짜 (client.models.generate_content 만 씁니다)
    :param clock: 단조 시계(초). summarize 의 deadline 도 이 시계 기준입니다
    :param sleep: 재시도 전에 기다리는 함수
    """

    def __init__(self, client, model: str = GEMINI_MODEL, clock=time.monotonic, sleep=time.sleep):
        self.client = client
        self.model = model
        self.clock = clock
        self.sleep = sleep
        self.stop_reason = ''

    @property
    def stopped(self) -> bool:
        return bool(self.stop_reason)

    def summarize(self, text: str, deadline: float = None) -> SummaryResult:
        """
        본문을 요약합니다. 예외를 올리지 않고 결과 상태로 알립니다.

        | 상황 | 상태 |
        | --- | --- |
        | 정상 응답 | OK |
        | 429, 503, 연결 실패·끊김 | 기다렸다가 최대 3회 시도. 해결되지 않으면 STOPPED |
        | 서버 권장 대기가 30초 초과(일일 한도 소진 등) | STOPPED |
        | 응답 대기 시간 초과, 504 | 재시도 없이 STOPPED |
        | 인증·권한 오류, 모델 없음, API 키 오류(400), 사용 조건 오류(400 FAILED_PRECONDITION) | STOPPED |
        | 텍스트 없는 응답(안전 필터 등), 형식 오류, 그 밖의 오류 | FAILED |
        | 실행당 시간 한도(deadline)에 닿음 | DEFERRED |

        호출당 한도(60초)보다 deadline 이 가까우면 deadline 까지만 씁니다. 이때 시간이 모자라 생긴 응답 대기 초과나
        재시도 포기는 Gemini 문제가 아니라 시간 한도 때문이므로 STOPPED 가 아니라 DEFERRED 입니다.

        :param deadline: 실행당 요약 시간 한도가 끝나는 시각(clock 기준). None 이면 호출당 한도만 씁니다
        """
        started = self.clock()
        if self.stopped:
            return SummaryResult(SummaryStatus.STOPPED, reason=self.stop_reason)

        call_deadline = started + GEMINI_CALL_TIME_LIMIT
        # 실행당 한도가 호출당 한도보다 먼저 끝나면, 시간이 모자라 생긴 실패는 보류로 셉니다.
        run_bound = deadline is not None and deadline <= call_deadline
        limit = deadline if run_bound else call_deadline
        prompt = build_prompt(text)
        attempts = 0

        def result(status, summary=None, reason=''):
            if status is SummaryStatus.STOPPED:
                self.stop_reason = reason
                logger.error(f'Gemini 요약을 이번 실행에서 중단합니다: {reason}')
            return SummaryResult(status, summary=summary, reason=reason, attempts=attempts,
                                 elapsed=self.clock() - started)

        def out_of_time(reason):
            if run_bound:
                return result(SummaryStatus.DEFERRED, reason='실행당 요약 시간 한도에 닿음')
            return result(SummaryStatus.STOPPED, reason=reason)

        while True:
            remaining = limit - self.clock()
            if remaining < GEMINI_MIN_ATTEMPT_TIME:
                return out_of_time(f'호출당 시간 한도({GEMINI_CALL_TIME_LIMIT:.0f}초)를 모두 씀')
            attempts += 1
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=request_config(int(remaining * 1000)),
                )
                response_text = response.text
            except errors.APIError as e:
                if e.code == GEMINI_SERVER_TIMEOUT_STATUS_CODE:
                    return out_of_time(f'시간 한도 안에 응답하지 않음 ({_error_name(e)})')
                stop_reason = _stop_reason_for_api_error(e)
                if stop_reason:
                    logger.error(f'Gemini API 오류: {_describe_error(e)}')
                    return result(SummaryStatus.STOPPED, reason=stop_reason)
                if e.code not in GEMINI_RETRYABLE_STATUS_CODES:
                    logger.error(f'Gemini API 오류로 이 글을 요약하지 못했습니다: {_describe_error(e)}')
                    return result(SummaryStatus.FAILED, reason=f'API 오류 ({_error_name(e)})')
                retry_error = e
            except GEMINI_TIMEOUT_ERRORS as e:
                return out_of_time(f'시간 한도 안에 응답하지 않음 ({_error_name(e)})')
            except GEMINI_CONNECTION_ERRORS as e:
                retry_error = e
            except Exception as e:
                logger.error(f'Gemini API 호출 중 예기치 않은 오류: {_describe_error(e)}', exc_info=True)
                return result(SummaryStatus.FAILED, reason=f'예기치 않은 오류 ({type(e).__name__})')
            else:
                if response_text is None:
                    detail = _describe_empty_response(response)
                    logger.error(f'Gemini 응답에 텍스트가 없습니다: {detail}')
                    return result(SummaryStatus.FAILED, reason=f'응답에 텍스트 없음 ({detail})')
                try:
                    return result(SummaryStatus.OK, summary=parse_summary(response_text, text))
                except SummaryFormatError as e:
                    logger.error(f'Gemini 응답 형식 오류: {e}')
                    return result(SummaryStatus.FAILED, reason=f'형식 오류 ({e})')

            # 여기까지 오면 다시 시도할 오류(429, 503, 연결 실패·끊김)입니다.
            if attempts >= GEMINI_MAX_ATTEMPTS:
                logger.error(f'Gemini API 오류: {_describe_error(retry_error)}')
                return result(SummaryStatus.STOPPED,
                              reason=f'{GEMINI_MAX_ATTEMPTS}회 시도 후에도 해결되지 않음 ({_error_name(retry_error)})')
            server_delay = server_retry_delay(retry_error)
            if server_delay is None:
                delay = min(GEMINI_RETRY_BASE_DELAY * (2 ** (attempts - 1)), GEMINI_RETRY_MAX_DELAY)
            elif server_delay > GEMINI_RETRY_MAX_DELAY:
                logger.error(f'Gemini API 오류: {_describe_error(retry_error)}')
                return result(SummaryStatus.STOPPED, reason=f'서버 권장 대기 시간({server_delay:.0f}초)이 너무 김 '
                                                            f'({_error_name(retry_error)})')
            else:
                delay = server_delay + GEMINI_RETRY_DELAY_MARGIN
            if self.clock() + delay + GEMINI_MIN_ATTEMPT_TIME > limit:
                return out_of_time(f'호출당 시간 한도({GEMINI_CALL_TIME_LIMIT:.0f}초) 안에 재시도할 수 없음 '
                                   f'({_error_name(retry_error)})')
            logger.warning(f'Gemini API {_error_name(retry_error)}. {delay:.1f}초 기다렸다가 다시 시도합니다. '
                           f'(시도 {attempts}/{GEMINI_MAX_ATTEMPTS})')
            self.sleep(delay)
