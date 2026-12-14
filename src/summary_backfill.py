"""
과거 수집분 요약 보완: GCS 에 있는 지난 일자 텔레그램 파일에서, 요약 대상인데 요약이 없는 글만 요약해 다시 올립니다.
(doc/DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md "과거 분 보완", 10단계)

    python -m src.summary_backfill --dry-run          # 일자별 요약 대상 수와 예상 호출 수만 (Gemini 를 부르지 않고 GCS 에 쓰지 않음)
    python -m src.summary_backfill                    # UTC 그저께부터 거꾸로 20일
    python -m src.summary_backfill --date 20261213    # 한 일자만 (그저께 이전만 가능)

- 범위는 UTC 그저께부터 거꾸로 --days 일(기본 20일)입니다. 배치는 오늘과 어제 파일만 다시 쓰므로 같은 파일을 동시에 쓰지 않습니다.
- 채널은 수집 스크립트의 CHANNEL_URLS, 재게시분 제외 범위는 REPOST_MAX_IDS 를 그대로 씁니다.
- 파일을 읽을 때의 세대(generation)를 기억했다가, 올릴 때 그 세대일 때만 덮어씁니다(if_generation_match).
  그사이 다른 곳에서 파일을 다시 썼으면 올리지 않고 충돌로 셉니다.
- summary 말고는 바꾸지 않습니다. 요약이 하나라도 생긴 파일만 올리고, 올리기 전에 원본과 올릴 판을 로컬 백업 폴더에 씁니다.
- 실행 전체가 시간 한도(--time-limit) 하나를 나눠 씁니다. 중단(한도 소진 등)이나 시간 한도에 닿으면 멈추고,
  그때까지 요약한 파일은 올립니다. 다시 실행하면 요약이 없는 글만 이어서 요약합니다.
"""
import os
import sys
import json
import logging
import argparse
import datetime as dt
from dataclasses import dataclass

from google.api_core.exceptions import PreconditionFailed

from src.gemini_summarizer import SummarizerSetupError, create_summarizer
from src.telegram_post_summary import (
    SUMMARY_MIN_CHARS,
    SummaryFile,
    SummaryStats,
    has_summary,
    pending_entries,
    is_summary_target,
    summarize_pending,
)

logger = logging.getLogger(__file__)
if not logger.handlers:
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s',
                                  datefmt='%Y-%m-%d %H:%M:%S')
    logger.setLevel(logging.INFO)
    stream_log = logging.StreamHandler(sys.stdout)
    stream_log.setFormatter(formatter)
    logger.addHandler(stream_log)

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))

BACKFILL_DAYS_DEFAULT = 20        # 보완 범위: UTC 그저께부터 거꾸로 며칠 (결정 사항 3)
BACKFILL_TIME_LIMIT = 3600.0      # 실행 전체의 요약 시간 한도(초). 남은 글은 다시 실행하면 이어서 요약합니다
BATCH_RECENT_DAYS = 2             # 배치가 다시 쓰는 일자 수 (오늘, 어제). 보완은 그 이전 일자만 합니다
GCS_BASE_PATH = 'news_data'       # telegram_scrap_run.GCS_BASE_PATH 와 같아야 합니다 (테스트로 확인)
JSON_CONTENT_TYPE = 'application/json'
DATE_FORMAT = '%Y%m%d'


class BackfillUsageError(Exception):
    """잘못된 범위나 채널 지정"""


# --- 범위 ---

def backfill_dates(today: dt.date, days: int = None, date_str: str = None) -> list:
    """
    보완할 일자 목록(YYYYMMDD, 최근 일자 먼저). 마지막 일자는 UTC 그저께입니다.

    :param today: UTC 오늘
    :param days: 그저께부터 거꾸로 며칠 (기본 BACKFILL_DAYS_DEFAULT)
    :param date_str: 한 일자만 (그저께 이전만 가능). days 와 함께 쓸 수 없습니다
    :raises BackfillUsageError: 범위가 잘못된 경우
    """
    last = today - dt.timedelta(days=BATCH_RECENT_DAYS)
    if date_str is not None:
        if days is not None:
            raise BackfillUsageError("--days 와 --date 는 함께 쓸 수 없습니다.")
        try:
            day = dt.datetime.strptime(date_str, DATE_FORMAT).date()
        except (TypeError, ValueError):
            day = None
        if day is None or len(date_str) != 8:
            raise BackfillUsageError(f"날짜 형식이 잘못되었습니다: '{date_str}'. YYYYMMDD 형식으로 입력해주세요.")
        if day > last:
            raise BackfillUsageError(f"{date_str} 은 배치가 다시 쓰는 일자(UTC 오늘·어제) 이후입니다. "
                                     f"{last.strftime(DATE_FORMAT)} 이전 일자만 보완할 수 있습니다.")
        return [date_str]

    days = BACKFILL_DAYS_DEFAULT if days is None else days
    if days < 1:
        raise BackfillUsageError(f"--days 는 1 이상이어야 합니다: {days}")
    return [(last - dt.timedelta(days=n)).strftime(DATE_FORMAT) for n in range(days)]


def select_channels(channels, known: list) -> list:
    """보완할 채널 목록을 known(수집 스크립트의 CHANNEL_URLS) 순서로 정합니다. 지정하지 않으면 전체입니다."""
    if not channels:
        return list(known)
    unknown = [c for c in channels if c not in known]
    if unknown:
        raise BackfillUsageError(f"수집 대상이 아닌 채널입니다: {unknown}. 가능한 채널: {list(known)}")
    return [c for c in known if c in channels]


def blob_name(channel: str, date_str: str) -> str:
    """수집 파일의 GCS 객체 이름: news_data/{YYYYMMDD}/telegram_{채널}_{YYYYMMDD}.json"""
    return f"{GCS_BASE_PATH}/{date_str}/telegram_{channel}_{date_str}.json"


# --- 읽기 ---

@dataclass
class BackfillFile(SummaryFile):
    """GCS 에서 읽은 채널·일자 파일 하나. 올릴 때 쓰는 객체 이름, 읽은 세대, 원본 내용을 함께 둡니다."""
    blob_name: str = ''
    generation: int = None
    original: str = ''


def load_backfill_files(bucket, dates: list, channels: list, repost_max_ids: dict = None) -> tuple:
    """
    일자·채널마다 GCS 파일을 읽습니다. 없는 파일은 건너뜁니다.

    :return: (읽은 파일 목록, 읽지 못한 파일의 (객체 이름, 사유) 목록). 파일은 dates, channels 순서입니다
    """
    repost_max_ids = repost_max_ids or {}
    files, errors = [], []
    for date_str in dates:
        for channel in channels:
            name = blob_name(channel, date_str)
            try:
                blob = bucket.get_blob(name)
                if blob is None:
                    continue
                text = blob.download_as_text(if_generation_match=blob.generation)
                entries = json.loads(text)
                if not isinstance(entries, list):
                    raise ValueError(f"항목 목록이 아닙니다 ({type(entries).__name__})")
            except Exception as e:
                reason = f"{type(e).__name__}: {e}"
                errors.append((name, reason))
                logger.error(f"❌ '{name}' 을 읽지 못해 건너뜁니다: {reason}")
                continue
            files.append(BackfillFile(channel, date_str, name, entries, repost_max_ids.get(channel, 0),
                                      blob_name=name, generation=blob.generation, original=text))
    return files, errors


# --- 집계와 출력 ---

def add_stats(total: SummaryStats, part: SummaryStats) -> None:
    for key in ('targets', 'reused', 'summarized', 'deferred', 'failed', 'calls', 'seconds'):
        setattr(total, key, getattr(total, key) + getattr(part, key))
    total.durations.extend(part.durations)
    total.stop_reason = total.stop_reason or part.stop_reason


def dry_run_lines(dates: list, files: list, errors: list) -> list:
    """일자별 파일 수, 게시글 수, 요약 대상, 요약 있음, 요약할 글을 마크다운 표 줄로 만듭니다."""
    rows = {date_str: {'files': 0, 'posts': 0, 'targets': 0, 'done': 0} for date_str in dates}
    for file in files:
        row = rows[file.date]
        row['files'] += 1
        row['posts'] += len(file.entries)
        for entry in file.entries:
            if isinstance(entry, dict) and is_summary_target(entry, file.repost_max_id):
                row['targets'] += 1
                row['done'] += has_summary(entry)

    def cells(name, row):
        return (f"| {name} | {row['files']} | {row['posts']} | {row['targets']} | {row['done']} | "
                f"{row['targets'] - row['done']} |")

    lines = ["| 일자 | 파일 | 게시글 | 요약 대상 | 요약 있음 | 요약할 글 |", "| --- | --- | --- | --- | --- | --- |"]
    lines += [cells(date_str, rows[date_str]) for date_str in dates]
    total = {key: sum(row[key] for row in rows.values()) for key in ('files', 'posts', 'targets', 'done')}
    lines.append(cells('합계', total))
    lines.append('')
    lines.append(f"예상 Gemini 호출 약 {total['targets'] - total['done']}회 (재시도 제외, "
                 f"기준: URL 제외 {SUMMARY_MIN_CHARS:,}자 이상)")
    if errors:
        lines.append(f"읽지 못한 파일 {len(errors)}개:")
        lines += [f"- {name}: {reason}" for name, reason in errors]
    return lines


# --- 올리기 ---

def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def upload_file(bucket, file: BackfillFile, backup_dir: str) -> None:
    """
    원본과 올릴 판을 백업 폴더(before/, after/)에 쓴 뒤, 읽은 세대일 때만 덮어씁니다.

    :raises PreconditionFailed: 읽은 뒤에 다른 곳에서 파일을 다시 쓴 경우
    """
    text = json.dumps(file.entries, ensure_ascii=False, indent=4)   # 수집 스크립트(save_to_json)와 같은 형식
    _write_text(os.path.join(backup_dir, 'before', file.blob_name), file.original)
    _write_text(os.path.join(backup_dir, 'after', file.blob_name), text)
    bucket.blob(file.blob_name).upload_from_string(text, content_type=JSON_CONTENT_TYPE,
                                                   if_generation_match=file.generation)


# --- 실행 ---

def run_backfill(bucket, dates: list, channels: list, *, repost_max_ids: dict = None, dry_run: bool = False,
                 time_limit: float = BACKFILL_TIME_LIMIT, backup_dir: str = None,
                 summarizer_factory=create_summarizer) -> int:
    """
    보완 본체.

    :param bucket: google.cloud.storage.Bucket (또는 tests/fake_gcs.FakeBucket)
    :param backup_dir: 올리기 전 원본(before/)과 올릴 판(after/)을 쓰는 로컬 폴더. dry_run 이 아니면 반드시 줍니다
    :return: 0 끝까지 마침(그 글만의 실패는 다음 실행에서 다시 시도), 1 읽기·올리기 오류, 충돌, 중단, 시간 한도로 남은 글이 있음
    """
    if not dry_run and not backup_dir:
        raise ValueError("backup_dir 를 지정해야 합니다.")
    logger.info(f"📅 보완 범위: {dates[-1]} ~ {dates[0]} ({len(dates)}일), 채널 {len(channels)}개 "
                f"({'dry-run' if dry_run else '요약 후 업로드'})")
    files, errors = load_backfill_files(bucket, dates, channels, repost_max_ids)

    if dry_run:
        print('\n'.join(dry_run_lines(dates, files, errors)))
        return 1 if errors else 0

    pending = len(pending_entries(files))
    total = SummaryStats()
    if not pending:
        for file in files:
            add_stats(total, summarize_pending([file], None))
        logger.info(f"ℹ️ 파일 {len(files)}개에 요약할 글이 없습니다.")
        logger.info(total.line())
        return 1 if errors else 0

    try:
        summarizer = summarizer_factory()
    except SummarizerSetupError as e:
        logger.error(f"❌ 요약을 시작하지 못했습니다: {e}")
        return 1

    logger.info(f"📝 파일 {len(files)}개에서 요약할 글 {pending}건 (시간 한도 {time_limit:.0f}초, 백업 '{backup_dir}')")
    deadline = summarizer.clock() + time_limit
    uploaded, conflicts, halted = 0, 0, False
    for file in files:
        if halted or not pending_entries([file]):
            # 멈춘 뒤의 파일과 요약할 글이 없는 파일은 세기만 합니다. (멈춘 뒤에 남은 글은 보류)
            add_stats(total, summarize_pending([file], None))
            continue
        stats = summarize_pending([file], summarizer, time_limit=max(0.0, deadline - summarizer.clock()))
        add_stats(total, stats)
        if file.changed:
            try:
                upload_file(bucket, file, backup_dir)
            except PreconditionFailed:
                conflicts += 1
                logger.error(f"❌ '{file.blob_name}' 을 읽은 뒤 다른 곳에서 다시 써서 올리지 않았습니다. "
                             f"다시 실행하면 새 판에서 이어서 요약합니다.")
            except Exception as e:
                errors.append((file.blob_name, f"{type(e).__name__}: {e}"))
                logger.error(f"❌ '{file.blob_name}' 을 올리지 못했습니다: {type(e).__name__}: {e}", exc_info=True)
            else:
                uploaded += 1
                logger.info(f"💾 보완 업로드: gs://{getattr(bucket, 'name', '?')}/{file.blob_name}")
        if stats.stopped or stats.deferred:
            halted = True

    logger.info(total.line())
    logger.info(total.duration_line())
    logger.info(f"💾 올린 파일 {uploaded}개, 충돌 {conflicts}개, 읽기·올리기 오류 {len(errors)}개")
    if total.deferred:
        logger.info(f"ℹ️ 남은 {total.deferred}건은 다시 실행하면 이어서 요약합니다.")
    return 1 if (errors or conflicts or total.deferred or total.stopped) else 0


def default_backup_dir(now: dt.datetime = None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    return os.path.join(PROJECT_DIR, 'data', 'summary_backfill', now.strftime('%Y%m%dT%H%M%SZ'))


def parse_args(argv: list = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="GCS 의 지난 일자 텔레그램 파일에서 요약 대상인데 요약이 없는 글만 요약해 다시 올립니다.")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--days", type=int, default=None, metavar="N",
                       help=f"UTC 그저께부터 거꾸로 N일 (기본값: {BACKFILL_DAYS_DEFAULT})")
    scope.add_argument("--date", default=None, metavar="YYYYMMDD", help="한 일자만 (UTC 그저께 이전만 가능)")
    parser.add_argument("--channels", nargs="+", default=None, metavar="CHANNEL",
                        help="보완할 채널 (기본값: 수집 스크립트의 전체 채널)")
    parser.add_argument("--dry-run", action="store_true", default=False,
                        help="Gemini 를 부르지 않고 GCS 에 쓰지 않고, 일자별 요약 대상 수와 예상 호출 수만 출력")
    parser.add_argument("--time-limit", type=float, default=BACKFILL_TIME_LIMIT, metavar="SECONDS",
                        help=f"실행 전체의 요약 시간 한도 (초, 기본값: {BACKFILL_TIME_LIMIT:.0f})")
    parser.add_argument("--backup-dir", default=None, metavar="DIR",
                        help="올리기 전 원본과 올릴 판을 쓸 폴더 (기본값: data/summary_backfill/{UTC 실행 시각})")
    args = parser.parse_args(argv)
    if args.time_limit < 0:
        parser.error(f"--time-limit 은 0 이상이어야 합니다: {args.time_limit}")
    return args


def main(argv: list = None, *, bucket=None, today: dt.date = None, summarizer_factory=create_summarizer) -> int:
    args = parse_args(argv)
    # 채널, 재게시분 제외 범위, 버킷은 수집 스크립트의 값을 그대로 씁니다.
    from telegram_scrap_run import CHANNEL_URLS, REPOST_MAX_IDS, utc_today, default_bucket
    try:
        dates = backfill_dates(today or utc_today(), days=args.days, date_str=args.date)
        channels = select_channels(args.channels, CHANNEL_URLS)
    except BackfillUsageError as e:
        logger.error(f"❌ {e}")
        return 2
    return run_backfill(bucket if bucket is not None else default_bucket(), dates, channels,
                        repost_max_ids=REPOST_MAX_IDS, dry_run=args.dry_run, time_limit=args.time_limit,
                        backup_dir=None if args.dry_run else (args.backup_dir or default_backup_dir()),
                        summarizer_factory=summarizer_factory)


if __name__ == '__main__':
    sys.exit(main())
