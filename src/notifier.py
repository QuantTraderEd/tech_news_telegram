"""
배치 실행 결과를 Mattermost 채널에 알립니다. 보내지 못한 알림은 GCS 상태 파일에 보관했다가 다음 실행에서 보냅니다.

Mattermost 서버는 평일 낮에만 켜져 있어서 알림을 바로 보내지 못하는 실행이 더 많습니다.
그래서 실행이 끝날 때마다 이번 알림을 보관 목록에 더하고, 목록을 오래된 것부터 보냅니다.
(doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md "알림")

알림 종류
- 수집 실패: 종료 코드가 1인 실행. 같은 실행의 재시도가 같은 채널·일자에서 또 실패하면 다시 만들지 않습니다
- 복구: 실패한 실행 뒤의 첫 성공
- 비정상 종료: 이전 실행이 잠금을 남기고 끝남 (시간 초과나 강제 종료)
- 실행 공백: 지난 실행 이후 10시간 넘게 실행이 없었음
- 요약 중단: 긴 게시글 요약이 중단(API 키 없음, 인증 오류, 한도 소진 등)됨. 중단이 이어지는 동안 다시 알리지 않습니다
- 요약 복구: 요약이 중단된 뒤 처음으로 요약을 하나 이상 만듦
성공한 실행은 알리지 않습니다.
요약 상태는 상태 파일의 summary_state 에 둡니다. 이 키가 없는 기존 상태 파일은 정상으로 봅니다.
(doc/DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md "실행 결과와 알림")

상태 파일은 잠금을 쥔 실행만 씁니다. 웹훅 주소(MATTERMOST_WEBHOOK_URL)는 비밀 값이므로 로그와 알림에 남기지 않습니다.
알림을 보내지 못해도 수집 결과와 종료 코드는 바뀌지 않습니다.
"""
import sys
import json
import uuid
import logging
import datetime as dt
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from google.api_core.exceptions import NotFound

# 로깅 설정 (다른 src 모듈과 같은 형식으로 표준 출력에 씁니다)
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

ENV_WEBHOOK = 'MATTERMOST_WEBHOOK_URL'

SEND_TIMEOUT = 10                       # 초. 실패하면 그 실행에서는 더 보내지 않습니다
MAX_PENDING = 50                        # 보관 개수 한도 (넘으면 오래된 것부터 버림)
MAX_AGE = dt.timedelta(days=7)          # 보관 기간 한도
GAP_THRESHOLD = dt.timedelta(hours=10)  # 예약 간격은 가장 길 때 9시간
MAX_ERROR_CHARS = 200
MAX_FAILURE_LINES = 20

KST = dt.timezone(dt.timedelta(hours=9))
TITLE = '텔레그램 수집'

FAILURE = 'failure'
SUCCESS = 'success'

# 요약 상태 (상태 파일의 summary_state.status)
SUMMARY_OK = 'ok'
SUMMARY_STOPPED = 'stopped'


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_time(value) -> dt.datetime:
    """ISO 8601 문자열을 시각으로 바꿉니다. 읽지 못하면 None 입니다."""
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def kst(value: dt.datetime) -> str:
    return value.astimezone(KST).strftime('%Y-%m-%d %H:%M KST')


# --- 실행 결과 ---

@dataclass
class RunReport:
    """배치 실행 한 번의 결과"""
    run_id: str
    started_at: dt.datetime
    ok: bool
    attempt: int = 0      # 같은 실행의 재시도 번호 (0 = 첫 시도)
    result: object = None  # telegram_scrap_run.RunResult (items, failures, posts, summary_stats).
    #                        수집을 시작하지 못했으면 None
    error: str = ''        # 수집을 시작하지 못한 이유

    def failure_signature(self) -> list:
        """같은 실패인지 비교하는 값: 실패한 [채널, 일자] 목록, 수집 전 오류면 오류 문구"""
        if self.result is not None and getattr(self.result, 'failures', None):
            return sorted([item.channel, item.date] for item in self.result.failures)
        return [['error', self.error]]


# --- 알림 문구 ---

def _clean(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = ' '.join(str(text).split()).replace('`', "'")
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _run_line(report: RunReport) -> str:
    retry = f" (시도 {report.attempt + 1})" if report.attempt else ""
    return f"- 실행: `{report.run_id}`{retry}"


def _success_line(result) -> str:
    failed = {item.channel for item in result.failures}
    channels = {item.channel for item in result.items} - failed
    return f"- 성공 {len(channels)}개 채널, 게시글 {result.posts}건"


def failure_text(report: RunReport) -> str:
    lines = [f"#### ❌ {TITLE} 실패 ({kst(report.started_at)})"]
    result = report.result
    if result is None or not result.failures:
        lines.append(f"- 수집을 시작하지 못했습니다: {_clean(report.error or '알 수 없는 오류')}")
    else:
        by_channel = {}
        for item in result.failures:
            dates, errors = by_channel.setdefault(item.channel, ([], []))
            dates.append(item.date)
            if item.error not in errors:
                errors.append(item.error)
        rows = [f"`{channel}` ({', '.join(dates)}) {_clean(' / '.join(errors))}"
                for channel, (dates, errors) in by_channel.items()]
        if len(rows) == 1:
            lines.append(f"- 실패 1개 채널: {rows[0]}")
        else:
            lines.append(f"- 실패 {len(rows)}개 채널")
            lines.extend(f"  - {row}" for row in rows[:MAX_FAILURE_LINES])
            if len(rows) > MAX_FAILURE_LINES:
                lines.append(f"  - 외 {len(rows) - MAX_FAILURE_LINES}개 채널")
        lines.append(_success_line(result))
    lines.append(_run_line(report))
    return '\n'.join(lines)


def recovery_text(report: RunReport) -> str:
    return '\n'.join([f"#### ✅ {TITLE} 복구 ({kst(report.started_at)})",
                      _success_line(report.result) if report.result is not None else "- 수집에 성공했습니다",
                      _run_line(report)])


def abnormal_end_text(report: RunReport, previous) -> str:
    started = parse_time(previous.started_at)
    started_text = kst(started) if started else '알 수 없는 시각'
    if previous.run_id == report.run_id:
        who = f"이 실행의 이전 시도가 {started_text}에 시작한 뒤"
    else:
        who = f"이전 실행 `{previous.run_id}`이 {started_text}에 시작한 뒤"
    return '\n'.join([f"#### ⚠️ {TITLE} 비정상 종료 ({kst(report.started_at)})",
                      f"- {who} 잠금을 남기고 끝났습니다. 시간 초과나 강제 종료일 수 있습니다.",
                      _run_line(report)])


def gap_text(report: RunReport, last_started: dt.datetime) -> str:
    hours = (report.started_at - last_started).total_seconds() / 3600
    return '\n'.join([f"#### ⚠️ {TITLE} 실행 공백 ({kst(report.started_at)})",
                      f"- 지난 실행이 {kst(last_started)}에 시작한 뒤 {hours:.0f}시간 동안 실행이 없었습니다. "
                      f"스케줄러가 멈췄거나 실행이 시작되지 못했을 수 있습니다.",
                      _run_line(report)])


def summary_stopped_text(report: RunReport, stats) -> str:
    return '\n'.join([f"#### 🛑 {TITLE} 요약 중단 ({kst(report.started_at)})",
                      f"- 사유: {_clean(stats.stop_reason)}",
                      f"- 요약하지 못한 글 {stats.deferred}건은 요약 없이(null) 저장했고 "
                      f"다음 실행에서 다시 시도합니다. 수집은 영향을 받지 않습니다.",
                      "- 중단이 이어지는 동안에는 다시 알리지 않습니다.",
                      _run_line(report)])


def summary_recovered_text(report: RunReport, stats, previous: dict) -> str:
    since = parse_time((previous or {}).get('since'))
    since_text = f"{kst(since)}부터 " if since else ""
    return '\n'.join([f"#### ✅ {TITLE} 요약 복구 ({kst(report.started_at)})",
                      f"- {since_text}중단됐던 요약이 다시 됩니다. 이번 실행에서 {stats.summarized}건을 요약했습니다.",
                      _run_line(report)])


# --- 상태와 알림 목록 ---

def empty_state() -> dict:
    return {'last_run': None, 'pending': []}


def _notice(kind: str, text: str, now: dt.datetime) -> dict:
    return {'id': uuid.uuid4().hex[:12], 'kind': kind, 'created_at': now.isoformat(), 'text': text}


def _summary_notices(state: dict, report: RunReport, now: dt.datetime) -> list:
    """
    요약 상태가 바뀌면 알림을 만들고 상태 파일의 summary_state 를 고칩니다.

    - 이번 실행이 중단으로 끝났고 지난 상태가 정상이면 '요약 중단'. 중단이 이어지면 알리지 않습니다.
    - 지난 상태가 중단이고 이번 실행에서 요약을 하나 이상 만들었으면 '요약 복구'.
    - 요약 단계 전에 끝났거나(summary_stats 없음), 요약할 글이 없어 Gemini 를 부르지 않은 실행은 상태를 바꾸지 않습니다.
    """
    stats = getattr(report.result, 'summary_stats', None)
    if stats is None:
        return []
    previous = state.get('summary_state')
    was_stopped = isinstance(previous, dict) and previous.get('status') == SUMMARY_STOPPED
    if stats.stopped:
        if was_stopped:
            logger.info("ℹ️ 요약 중단이 이어지고 있어 요약 중단 알림을 다시 만들지 않습니다.")
            return []
        state['summary_state'] = {'status': SUMMARY_STOPPED, 'since': report.started_at.isoformat(),
                                  'reason': stats.stop_reason}
        return [_notice('summary_stopped', summary_stopped_text(report, stats), now)]
    if stats.summarized and was_stopped:
        state['summary_state'] = {'status': SUMMARY_OK, 'since': report.started_at.isoformat()}
        return [_notice('summary_recovered', summary_recovered_text(report, stats, previous), now)]
    return []


def record_run(state: dict, report: RunReport, taken_over=None, now: dt.datetime = None) -> list:
    """
    이번 실행의 알림을 만들어 보관 목록 끝에 더하고, 상태의 지난 실행 정보를 이번 실행으로 바꿉니다.

    :param taken_over: 이어받은 이전 잠금 (run_lock.LockInfo). 없으면 None
    :return: 새로 만든 알림 목록
    """
    now = now or utcnow()
    last = state.get('last_run') or {}
    notices = []

    if taken_over is not None:
        notices.append(_notice('abnormal_end', abnormal_end_text(report, taken_over), now))

    # 실행 공백: 비정상 종료한 실행도 실행이 있었던 것으로 봅니다.
    candidates = [parse_time(last.get('started_at'))]
    if taken_over is not None:
        candidates.append(parse_time(taken_over.started_at))
    candidates = [t for t in candidates if t is not None]
    if candidates:
        last_started = max(candidates)
        if report.started_at - last_started > GAP_THRESHOLD:
            notices.append(_notice('gap', gap_text(report, last_started), now))

    signature = report.failure_signature() if not report.ok else None
    if not report.ok:
        if (last.get('run_id') == report.run_id and last.get('result') == FAILURE
                and last.get('failure_signature') == signature):
            logger.info("ℹ️ 같은 실행의 재시도가 같은 이유로 실패해 실패 알림을 다시 만들지 않습니다.")
        else:
            notices.append(_notice(FAILURE, failure_text(report), now))
    elif last.get('result') == FAILURE:
        notices.append(_notice('recovery', recovery_text(report), now))

    notices.extend(_summary_notices(state, report, now))

    state['last_run'] = {
        'run_id': report.run_id,
        'attempt': report.attempt,
        'started_at': report.started_at.isoformat(),
        'finished_at': now.isoformat(),
        'result': SUCCESS if report.ok else FAILURE,
        'failure_signature': signature,
    }
    state['pending'] = list(state.get('pending') or []) + notices
    return notices


def prune(state: dict, now: dt.datetime = None) -> int:
    """보관 기간(7일)이 지났거나 개수 한도(50개)를 넘는 알림을 오래된 것부터 버립니다. 버린 개수를 돌려줍니다."""
    now = now or utcnow()
    pending = state.get('pending') or []
    kept = [n for n in pending
            if isinstance(n, dict) and isinstance(n.get('text'), str)   # 본문 없는 항목이 전달을 막지 않도록
            and parse_time(n.get('created_at')) and now - parse_time(n['created_at']) <= MAX_AGE]
    kept = kept[-MAX_PENDING:]
    state['pending'] = kept
    dropped = len(pending) - len(kept)
    if dropped:
        logger.warning(f"⚠️ 보관 한도를 넘은 알림 {dropped}건을 보내지 않고 버렸습니다.")
    return dropped


def deliver(state: dict, send) -> int:
    """보관 목록을 오래된 것부터 보냅니다. 보낸 알림은 목록에서 지우고, 처음 실패한 곳에서 멈춥니다. 보낸 개수를 돌려줍니다."""
    pending = state.get('pending') or []
    sent = 0
    while pending:
        try:
            send(pending[0]['text'])
        except Exception as e:
            logger.warning(f"⚠️ 알림을 보내지 못했습니다({e}). 남은 알림 {len(pending)}건은 다음 실행에서 보냅니다.")
            break
        pending.pop(0)
        sent += 1
    state['pending'] = pending
    if sent:
        logger.info(f"📨 Mattermost 로 알림 {sent}건을 보냈습니다. 남은 알림 {len(pending)}건")
    return sent


class BatchStateStore:
    """GCS 에 둔 상태 파일 (지난 실행 정보와 보내지 못한 알림 목록)"""

    def __init__(self, bucket, blob_name: str):
        self.bucket = bucket
        self.blob_name = blob_name

    def load(self) -> dict:
        """상태를 읽습니다. 파일이 없으면 빈 상태, 내용을 해석하지 못하면 경고 뒤 빈 상태입니다. GCS 오류는 올립니다."""
        try:
            text = self.bucket.blob(self.blob_name).download_as_text()
        except NotFound:
            return empty_state()
        try:
            state = json.loads(text)
            if not isinstance(state, dict):
                raise ValueError('not an object')
        except ValueError:
            logger.warning(f"⚠️ 상태 파일 '{self.blob_name}'을 해석하지 못해 새 상태로 시작합니다.")
            return empty_state()
        if not isinstance(state.get('pending'), list):
            state['pending'] = []
        if not isinstance(state.get('last_run'), dict):
            state['last_run'] = None
        return state

    def save(self, state: dict) -> None:
        self.bucket.blob(self.blob_name).upload_from_string(
            json.dumps(state, ensure_ascii=False, indent=2), content_type='application/json')


def finish_batch_run(store: BatchStateStore, report: RunReport, *, taken_over=None, send=None, clock=utcnow) -> None:
    """
    실행이 끝날 때 알림을 만들고, 보관 목록을 보내고, 상태를 저장합니다. 예외를 올리지 않습니다.

    상태 파일을 읽지 못하면(GCS 오류) 보관 목록을 잃지 않도록 상태를 저장하지 않고, 이번 실행의 알림만 바로 보내 봅니다.
    :param send: callable(text). None 이면 보내지 않고 보관만 합니다 (웹훅 미설정)
    """
    try:
        try:
            state, loaded = store.load(), True
        except Exception as e:
            logger.error(f"❌ 상태 파일을 읽지 못했습니다: {type(e).__name__}: {e}. "
                         f"이번 실행의 알림만 바로 보내고 상태는 저장하지 않습니다.")
            state, loaded = empty_state(), False

        now = clock()
        notices = record_run(state, report, taken_over=taken_over, now=now)
        if notices:
            logger.info(f"🔔 알림 {len(notices)}건을 만들었습니다: {', '.join(n['kind'] for n in notices)}")
        prune(state, now)

        if send is None:
            if state['pending']:
                logger.info(f"ℹ️ 웹훅({ENV_WEBHOOK})이 설정되지 않아 알림 {len(state['pending'])}건을 보관만 합니다.")
        else:
            deliver(state, send)

        if loaded:
            try:
                store.save(state)
            except Exception as e:
                logger.error(f"❌ 상태 파일을 저장하지 못했습니다: {type(e).__name__}: {e}")
    except Exception as e:
        logger.error(f"❌ 알림 처리 중 오류가 났습니다: {type(e).__name__}: {e}", exc_info=True)


def send_now(report: RunReport, send) -> None:
    """
    상태 파일 없이 이번 실행의 실패 알림만 바로 보냅니다. 예외를 올리지 않습니다.
    잠금을 얻지 못해 상태 파일을 쓸 수 없는 실행(GCS 오류, 권한 오류)에서 씁니다. 보내지 못하면 보관하지 않습니다.
    """
    if send is None:
        return
    try:
        send(failure_text(report))
        logger.info("📨 Mattermost 로 실패 알림을 바로 보냈습니다.")
    except Exception as e:
        logger.warning(f"⚠️ 알림을 보내지 못했습니다({e}).")


# --- Mattermost 전송 ---

class NotifyError(Exception):
    """알림 전송 실패. 메시지에 웹훅 주소가 들어가지 않습니다."""


def _scrub(message: str, webhook_url: str) -> str:
    """오류 문구에서 웹훅 주소와 그 키 부분(마지막 경로)을 가립니다. 주소를 해석하지 못해도 동작합니다."""
    try:
        path = urllib.parse.urlsplit(webhook_url).path
    except ValueError:
        path = ''
    for secret in (webhook_url, path, webhook_url.rstrip('/').rsplit('/', 1)[-1]):
        if secret and len(secret) >= 8:
            message = message.replace(secret, '***')
    return message


def send_to_mattermost(webhook_url: str, text: str, timeout: float = SEND_TIMEOUT) -> None:
    """Mattermost 수신 웹훅으로 글 하나를 보냅니다. 실패하면 NotifyError 를 올립니다."""
    if not webhook_url.startswith(('https://', 'http://')):
        raise NotifyError("웹훅 주소 형식이 잘못되었습니다.")
    try:
        # Request 를 만들 때 나는 오류 문구에도 주소가 들어갈 수 있으므로 try 안에서 만듭니다.
        request = urllib.request.Request(
            webhook_url, data=json.dumps({'text': text}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as e:
        e.close()
        raise NotifyError(f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise NotifyError(f"연결 실패: {_scrub(str(e.reason), webhook_url)}") from None
    except Exception as e:
        raise NotifyError(f"{type(e).__name__}: {_scrub(str(e), webhook_url)}") from None
    if status != 200:
        raise NotifyError(f"HTTP {status}")


def make_sender(env):
    """환경 변수의 웹훅 주소로 보내는 함수를 돌려줍니다. 주소가 없으면 None 입니다."""
    webhook_url = (env.get(ENV_WEBHOOK) or '').strip()
    if not webhook_url:
        return None
    return lambda text: send_to_mattermost(webhook_url, text)
