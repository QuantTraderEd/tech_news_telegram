"""
텔레그램 긴 게시글 요약: 대상 판정, 이전 요약 이어 붙이기, 요약 단계.
(doc/DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md "요약 대상", "처리 흐름", "이전 요약 이어 붙이기")

수집과 요약은 두 단계로 나뉩니다.

- 수집 단계 (채널·일자마다): 같은 파일의 이전 판을 읽어(load_previous_entries), id 와 text 가 같은 글의 요약을
  새 항목으로 옮깁니다(carry_over_summaries). 그래서 파일을 덮어써도 기존 요약이 남고, 같은 글을 다시 요약하지 않습니다.
- 요약 단계 (모든 수집과 텔레그램 연결 종료 뒤): 요약 대상인데 요약이 없는 글만 실행당 시간 한도 안에서 요약합니다
  (summarize_pending). 요약이 생긴 파일은 changed 로 표시하고, 다시 저장·업로드는 호출한 쪽이 합니다.

모든 항목에 summary 키가 붙습니다. 값은 "* 문장1\\n* 문장2\\n* 문장3" 이거나
null(요약 없음: 기준 미만, 재게시분, 아직 못 함)입니다.

직접 실행하면 로컬 JSON 파일에 요약 단계만 돌리는 시험 도구입니다. 텔레그램과 GCS 에 접속하지 않습니다.
    python -m src.telegram_post_summary data/2026092*/telegram_*.json --output data/summary_try
    python -m src.telegram_post_summary data/2026092*/telegram_*.json --dry-run
- 입력 파일은 바꾸지 않고, 요약을 붙인 결과를 출력 폴더에 같은 파일 이름으로 씁니다.
- 출력 폴더에 같은 이름의 파일이 있으면 그 파일을, 없으면 입력 파일 자신을 이전 판으로 보고 요약을 이어 붙입니다.
- --dry-run 은 Gemini 를 부르지 않고 채널별 게시글 수와 요약 대상 수를 마크다운 표로 출력합니다.
"""
import os
import re
import sys
import json
import logging
import argparse
from dataclasses import field, dataclass

from src.gcs_download_json import read_json_blob
from src.gemini_summarizer import SummaryStatus, SummarizerSetupError, create_summarizer

# 로깅 설정 (다른 src 모듈과 같은 형식으로 표준 출력에 씁니다)
# python -m 으로 시험 도구를 실행하면 이 모듈이 __main__ 과 src.telegram_post_summary 로 두 번 올라올 수 있어,
# 같은 이름의 로거에 처리기가 두 번 붙지 않게 합니다.
logger = logging.getLogger(__file__)
if not logger.handlers:
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s',
                                  datefmt='%Y-%m-%d %H:%M:%S')
    logger.setLevel(logging.INFO)
    stream_log = logging.StreamHandler(sys.stdout)
    stream_log.setFormatter(formatter)
    logger.addHandler(stream_log)

SUMMARY_KEY = 'summary'
SUMMARY_MIN_CHARS = 700           # URL 을 뺀 본문이 이 글자 수 이상이면 요약합니다 (결정 사항 1, 2026-12-14 1,000자에서 낮춤)
SUMMARY_RUN_TIME_LIMIT = 420.0    # 실행당 요약 시간 한도(초): 요약 단계 전체에 쓰는 시간

_URL = re.compile(r'https?://\S+')
# 수집 파일 이름: telegram_{채널}_{YYYYMMDD}.json
_FILE_NAME = re.compile(r'^telegram_(?P<channel>.+)_(?P<date>\d{8})\.json$')


# --- 요약 대상 ---

def content_length(text) -> int:
    """본문에서 URL 을 지우고 연속 공백을 한 칸으로 줄인 글자 수. 문자열이 아니면 0 입니다."""
    if not isinstance(text, str):
        return 0
    return len(' '.join(_URL.sub(' ', text).split()))


def is_summary_target(entry: dict, repost_max_id: int = 0) -> bool:
    """
    요약 대상인지 판정합니다.

    1. URL 을 뺀 본문이 SUMMARY_MIN_CHARS 이상입니다. 링크와 한 줄 소개만 있는 글은 빠집니다.
    2. 재게시 제외 범위(채널의 REPOST_MAX_IDS 값 이하 ID)가 아닙니다.
       --include-reposts 로 받은 재게시분은 요약하지 않습니다.

    :param repost_max_id: 그 채널의 재게시분 최대 ID (telegram_scrap_run.REPOST_MAX_IDS). 0 이면 제외 없음
    """
    entry_id = entry.get('id')
    if repost_max_id and isinstance(entry_id, int) and entry_id <= repost_max_id:
        return False
    return content_length(entry.get('text')) >= SUMMARY_MIN_CHARS


def has_summary(entry: dict) -> bool:
    """
    요약이 있는지: 비어 있지 않은 문자열이어야 합니다.
    실패 문구는 저장하지 않으므로 null 은 '다시 시도할 것'입니다.
    """
    value = entry.get(SUMMARY_KEY)
    return isinstance(value, str) and bool(value.strip())


# --- 이전 요약 이어 붙이기 ---

def carry_over_summaries(entries: list, previous_entries) -> int:
    """
    이전 판에서 id 와 text 가 같은 글의 요약을 새 항목으로 옮기고, 옮긴 개수를 돌려줍니다.

    모든 새 항목에 summary 키를 붙입니다. 아래 셋이 모두 맞으면 이전 요약, 아니면 None 입니다.
    - 이전 판에 같은 id 가 있다.
    - text 가 이전 판과 한 글자도 다르지 않다. (글 수정과 앨범 본문 변경을 잡아냅니다)
    - 이전 판의 summary 가 비어 있지 않은 문자열이다.
    대상 여부와 관계없이 옮깁니다. 기준을 올려도 이미 만든 요약을 버리지 않습니다.

    :param previous_entries: 이전 판의 항목 리스트. 없으면 None
    """
    # 새 항목과 이전 항목이 같은 객체여도 되도록, 이전 판의 (text, summary) 를 먼저 떠 둡니다.
    previous = {}
    for old in previous_entries or []:
        if isinstance(old, dict) and old.get('id') is not None and has_summary(old):
            previous[old['id']] = (old.get('text'), old[SUMMARY_KEY])

    carried = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        old = previous.get(entry.get('id'))
        if old is not None and old[0] == entry.get('text'):
            entry[SUMMARY_KEY] = old[1]
            carried += 1
        else:
            entry[SUMMARY_KEY] = None
    return carried


def _entries_or_none(data, source: str):
    if data is None:
        return None
    if not isinstance(data, list):
        logger.warning(f"⚠️ 이전 판 '{source}' 이 항목 목록이 아니어서 요약을 이어 붙이지 않습니다. "
                       f"({type(data).__name__})")
        return None
    return data


def load_previous_entries(path: str = None, *, bucket=None, blob_name: str = None):
    """
    같은 파일의 이전 판을 읽습니다. bucket 을 주면 GCS 객체(blob_name)를, 아니면 로컬 파일(path)을 읽습니다.

    | 상황 | 결과 |
    | --- | --- |
    | 파일 없음 (GCS 404, 로컬 파일 없음) | None. 그 일자의 첫 수집입니다 |
    | JSON 형식 오류, 항목 목록이 아님 | 경고 로그와 None. 이번 수집이 새 파일로 덮어씁니다 |
    | GCS 접근 오류 (인증, 권한, 네트워크 등) | 예외를 올립니다. 호출한 쪽은 그 채널·일자를 실패로 처리합니다 |

    :return: 항목 리스트 또는 None
    """
    if bucket is not None:
        source = f'gs://{getattr(bucket, "name", "?")}/{blob_name}'
        try:
            data = read_json_blob(bucket, blob_name)
        except json.JSONDecodeError as e:
            logger.warning(f"⚠️ 이전 판 '{source}' 을 JSON 으로 읽지 못해 요약을 이어 붙이지 않습니다: {e}")
            return None
        return _entries_or_none(data, source)

    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except ValueError as e:
        # JSONDecodeError, UnicodeDecodeError
        logger.warning(f"⚠️ 이전 판 '{path}' 을 JSON 으로 읽지 못해 요약을 이어 붙이지 않습니다: "
                       f"{type(e).__name__}: {e}")
        return None
    return _entries_or_none(data, path)


# --- 요약 단계 ---

@dataclass
class SummaryFile:
    """요약 단계에서 다루는 채널·일자 파일 하나. 수집 단계에서 저장한 항목을 그대로 담습니다."""
    channel: str
    date: str                 # YYYYMMDD (UTC)
    path: str                 # 로컬 저장 경로
    entries: list
    repost_max_id: int = 0    # 그 채널의 재게시분 최대 ID. 0 이면 제외 없음
    changed: bool = False     # 요약이 하나라도 생겨 다시 저장·업로드해야 함


@dataclass
class SummaryStats:
    """
    요약 단계 한 번의 집계. 대상 = 재사용 + 새로 요약 + 보류 + 실패 입니다.

    - 재사용: 요약 단계 전에 이미 요약이 있던 대상 글 (이어 붙이기로 옮겨 온 요약)
    - 보류: 시간 한도, 중단, Gemini 를 쓸 수 없음(키 없음, --no-summary)으로 이번에 요약하지 않은 글.
      다음 실행에서 다시 시도합니다
    - 실패: 그 글만의 문제(형식 오류, 안전 필터 등)로 요약하지 못한 글. 다음 실행에서 다시 시도합니다
    """
    targets: int = 0
    reused: int = 0
    summarized: int = 0
    deferred: int = 0
    failed: int = 0
    calls: int = 0                                  # Gemini 에 보낸 요청 수 (재시도 포함)
    seconds: float = 0.0                            # 요약에 쓴 시간 합계(초): 응답 대기와 재시도 대기 포함
    durations: list = field(default_factory=list)   # Gemini 를 부른 글마다 걸린 시간(초)
    stop_reason: str = ''                           # 중단했으면 사유 (API 키 없음, 인증 오류, 한도 소진 등)

    @property
    def stopped(self) -> bool:
        return bool(self.stop_reason)

    def line(self) -> str:
        text = (f"📝 요약 집계: 대상 {self.targets}건 중 재사용 {self.reused} · 새로 요약 {self.summarized} · "
                f"보류 {self.deferred} · 실패 {self.failed}, Gemini 호출 {self.calls}회 ({self.seconds:.0f}초)")
        if self.stop_reason:
            text += f", 중단: {self.stop_reason}"
        return text

    def duration_line(self) -> str:
        if not self.durations:
            return "⏱️ 글당 요약 시간: Gemini 를 부르지 않음"
        average = sum(self.durations) / len(self.durations)
        return (f"⏱️ 글당 요약 시간: 평균 {average:.2f}초, 최대 {max(self.durations):.2f}초 "
                f"({len(self.durations)}건)")


def _recency_key(item) -> tuple:
    """최근 일자부터, 같은 일자 안에서는 최신 글부터 처리하기 위한 정렬 키"""
    file, entry = item
    entry_id = entry.get('id')
    return file.date, str(entry.get('date') or ''), entry_id if isinstance(entry_id, int) else -1


def pending_entries(files: list) -> list:
    """요약 대상인데 요약이 없는 (파일, 항목) 목록. 최근 일자, 최신 글 순입니다."""
    pending = [(file, entry) for file in files for entry in file.entries
               if isinstance(entry, dict) and is_summary_target(entry, file.repost_max_id) and not has_summary(entry)]
    return sorted(pending, key=_recency_key, reverse=True)


def summarize_pending(files: list, summarizer, *, time_limit: float = SUMMARY_RUN_TIME_LIMIT,
                      stop_reason: str = '') -> SummaryStats:
    """
    요약 대상인데 요약이 없는 글을 실행당 시간 한도 안에서 하나씩 요약합니다. 예외를 올리지 않습니다.

    - 최근 일자부터, 같은 일자 안에서는 최신 글부터 처리합니다.
    - 요약이 생긴 파일은 changed 를 켭니다. 다시 저장·업로드는 호출한 쪽이 합니다.
    - 중단(STOPPED)이나 시간 한도(DEFERRED)에 닿으면 멈추고, 남은 글은 보류로 셉니다. 다음 실행에서 다시 시도합니다.
    - 모든 항목에 summary 키가 있게 합니다.

    :param summarizer: gemini_summarizer.GeminiSummarizer (또는 같은 모양의 대역).
        None 이면 Gemini 를 부르지 않고 남은 글을 모두 보류로 셉니다. (API 키 없음, --no-summary)
    :param time_limit: 실행당 요약 시간 한도(초). 시각은 summarizer.clock 으로 잽니다
    :param stop_reason: summarizer 가 None 인 이유가 중단(예: API 키 없음)이면 그 사유. --no-summary 면 비워 둡니다
    """
    stats = SummaryStats()
    for file in files:
        for entry in file.entries:
            if not isinstance(entry, dict):
                continue
            entry.setdefault(SUMMARY_KEY, None)
            if is_summary_target(entry, file.repost_max_id):
                stats.targets += 1
                if has_summary(entry):
                    stats.reused += 1

    pending = pending_entries(files)
    if summarizer is None:
        stats.deferred = len(pending)
        stats.stop_reason = stop_reason
        return stats

    deadline = summarizer.clock() + time_limit
    for index, (file, entry) in enumerate(pending):
        result = summarizer.summarize(entry['text'], deadline=deadline)
        stats.calls += result.attempts
        stats.seconds += result.elapsed
        if result.attempts:
            stats.durations.append(result.elapsed)
        label = f"{file.channel} {file.date} #{entry.get('id')}"

        if result.status is SummaryStatus.OK:
            entry[SUMMARY_KEY] = result.summary
            file.changed = True
            stats.summarized += 1
            logger.info(f"📝 요약 완료: {label} ({result.elapsed:.1f}초)")
        elif result.status is SummaryStatus.FAILED:
            stats.failed += 1
            logger.warning(f"⚠️ 요약 실패: {label} - {result.reason}")
        else:
            # STOPPED, DEFERRED: 이 글을 포함해 남은 글을 모두 다음 실행으로 넘깁니다.
            stats.deferred += len(pending) - index
            if result.status is SummaryStatus.STOPPED:
                stats.stop_reason = result.reason
                logger.error(f"🛑 요약 중단: {result.reason}. "
                             f"남은 {len(pending) - index}건은 다음 실행에서 요약합니다.")
            else:
                logger.warning(f"⏱️ 요약 시간 한도({time_limit:.0f}초)에 닿아 남은 {len(pending) - index}건은 "
                               f"다음 실행에서 요약합니다.")
            break
    return stats


# --- 로컬 파일 요약 시험 도구 ---

class ToolUsageError(Exception):
    """시험 도구의 잘못된 입력 (파일 이름, 출력 폴더 등)"""


def parse_file_name(path: str) -> tuple:
    """수집 파일 이름에서 (채널, 일자)를 읽습니다. 형식이 다르면 ToolUsageError 입니다."""
    match = _FILE_NAME.match(os.path.basename(path))
    if not match:
        raise ToolUsageError(f"수집 파일 이름(telegram_{{채널}}_{{YYYYMMDD}}.json)이 아닙니다: '{path}'")
    return match.group('channel'), match.group('date')


def _read_entries(path: str) -> list:
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ToolUsageError(f"입력 파일 '{path}' 을 읽을 수 없습니다: {type(e).__name__}: {e}") from None
    if not isinstance(data, list):
        raise ToolUsageError(f"입력 파일 '{path}' 이 항목 목록이 아닙니다.")
    return data


def _write_entries(entries: list, path: str) -> None:
    """수집 스크립트(save_to_json)와 같은 형식으로 씁니다."""
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(entries, f, ensure_ascii=False, indent=4)


def load_tool_files(paths: list, output_dir: str = None, repost_max_ids: dict = None) -> list:
    """
    입력 파일을 읽고 이전 판의 요약을 이어 붙입니다. 이전 판은 출력 폴더의 같은 이름 파일, 없으면 입력 파일 자신입니다.

    출력 경로(path)는 출력 폴더 안의 같은 이름 파일입니다. 출력 폴더가 없으면(dry-run) 입력 경로를 둡니다.
    :raises ToolUsageError: 파일 이름이나 내용이 잘못됐거나, 출력이 입력을 덮어쓰게 되는 경우
    """
    repost_max_ids = repost_max_ids or {}
    if not paths:
        raise ToolUsageError("입력 파일이 없습니다.")
    names = [os.path.basename(path) for path in paths]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ToolUsageError(f"같은 이름의 입력 파일이 여러 개입니다: {duplicates}")

    files = []
    for path in paths:
        channel, date = parse_file_name(path)
        entries = _read_entries(path)
        if output_dir:
            out_path = os.path.join(output_dir, os.path.basename(path))
            if os.path.abspath(out_path) == os.path.abspath(path):
                raise ToolUsageError(f"출력 파일이 입력 파일과 같습니다: '{path}'. 다른 출력 폴더를 지정해주세요.")
            previous = load_previous_entries(out_path)
            if previous is None:
                previous = entries
        else:
            out_path, previous = path, entries
        carry_over_summaries(entries, previous)
        files.append(SummaryFile(channel, date, out_path, entries, repost_max_ids.get(channel, 0)))
    return files


def dry_run_report(files: list) -> list:
    """채널별 파일 수, 게시글 수, 요약 대상 수를 마크다운 표 줄로 만듭니다. (Gemini 를 부르지 않습니다)"""
    rows = {}
    for file in files:
        row = rows.setdefault(file.channel, {'files': 0, 'posts': 0, 'targets': 0, 'done': 0})
        row['files'] += 1
        row['posts'] += len(file.entries)
        for entry in file.entries:
            if isinstance(entry, dict) and is_summary_target(entry, file.repost_max_id):
                row['targets'] += 1
                row['done'] += has_summary(entry)

    def cells(name, row):
        return (f"| {name} | {row['files']} | {row['posts']} | {row['targets']} | {row['done']} | "
                f"{row['targets'] - row['done']} |")

    lines = ["| 채널 | 파일 | 게시글 | 요약 대상 | 요약 있음 | 요약 없음 |", "| --- | --- | --- | --- | --- | --- |"]
    ordered = sorted(rows.items(), key=lambda item: (-item[1]['targets'], item[0]))
    lines += [cells(f"`{channel}`", row) for channel, row in ordered]
    total = {key: sum(row[key] for row in rows.values()) for key in ('files', 'posts', 'targets', 'done')}
    lines.append(cells('합계', total))
    days = len({file.date for file in files})
    lines.append('')
    lines.append(f"일자 {days}개, 하루 평균 요약 대상 {total['targets'] / days:.1f}건 "
                 f"(기준: URL 제외 {SUMMARY_MIN_CHARS:,}자 이상)")
    return lines


def run_tool(paths: list, *, output_dir: str = None, dry_run: bool = False,
             time_limit: float = SUMMARY_RUN_TIME_LIMIT, repost_max_ids: dict = None,
             summarizer_factory=create_summarizer) -> int:
    """
    시험 도구 본체.

    :return: 0 정상, 1 요약을 시작하지 못했거나(API 키 없음) 중단됨, 2 잘못된 입력
    """
    try:
        if not dry_run and not output_dir:
            raise ToolUsageError("--output 으로 출력 폴더를 지정해주세요. (요약 없이 세려면 --dry-run)")
        files = load_tool_files(paths, output_dir=output_dir, repost_max_ids=repost_max_ids)
    except ToolUsageError as e:
        logger.error(f"❌ {e}")
        return 2

    if dry_run:
        print('\n'.join(dry_run_report(files)))
        return 0

    try:
        summarizer = summarizer_factory()
    except SummarizerSetupError as e:
        logger.error(f"❌ 요약을 시작하지 못했습니다: {e}")
        return 1

    pending = len(pending_entries(files))
    logger.info(f"📝 파일 {len(files)}개에서 요약할 글 {pending}건 (시간 한도 {time_limit:.0f}초)")
    stats = summarize_pending(files, summarizer, time_limit=time_limit)

    for file in files:
        _write_entries(file.entries, file.path)
    logger.info(f"💾 결과 파일 {len(files)}개를 '{output_dir}' 에 저장했습니다.")
    logger.info(stats.line())
    logger.info(stats.duration_line())
    return 1 if stats.stopped else 0


def parse_args(argv: list = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="로컬 수집 파일에 요약 단계만 돌립니다. "
                    "텔레그램과 GCS 에 접속하지 않고, 입력 파일은 바꾸지 않습니다.")
    parser.add_argument("paths", nargs="+", metavar="FILE", help="수집 파일 (telegram_{채널}_{YYYYMMDD}.json)")
    parser.add_argument("--output", "-o", default=None, metavar="DIR",
                        help="결과를 쓸 폴더. 같은 이름 파일이 있으면 이전 판으로 보고 요약을 이어 붙입니다")
    parser.add_argument("--dry-run", action="store_true", default=False,
                        help="Gemini 를 부르지 않고 채널별 게시글 수와 요약 대상 수만 출력")
    parser.add_argument("--summary-time-limit", type=float, default=SUMMARY_RUN_TIME_LIMIT, metavar="SECONDS",
                        help=f"실행당 요약 시간 한도 (초, 기본값: {SUMMARY_RUN_TIME_LIMIT:.0f})")
    args = parser.parse_args(argv)
    if args.summary_time_limit < 0:
        parser.error(f"--summary-time-limit 은 0 이상이어야 합니다: {args.summary_time_limit}")
    return args


def main(argv: list = None) -> int:
    args = parse_args(argv)
    # 재게시분 제외 범위는 수집 스크립트의 값을 그대로 씁니다.
    # 수집 스크립트가 이 모듈을 import 하므로 모듈 맨 위가 아니라 여기서 불러옵니다.
    from telegram_scrap_run import REPOST_MAX_IDS
    return run_tool(args.paths, output_dir=args.output, dry_run=args.dry_run,
                    time_limit=args.summary_time_limit, repost_max_ids=REPOST_MAX_IDS)


if __name__ == '__main__':
    sys.exit(main())
