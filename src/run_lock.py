"""
GCS 객체 하나로 배치 실행이 겹치지 않게 막는 잠금입니다.

같은 텔레그램 세션을 서로 다른 IP 에서 동시에 쓰면 텔레그램이 세션을 무효로 만들 수 있으므로,
배치 실행(세션 문자열 사용)은 수집 전에 잠금을 얻습니다. (doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md "실행 겹침 방지")

- 얻기: 잠금 객체를 "객체가 없을 때만 생성" 조건(if_generation_match=0)으로 씁니다. 내용은 실행 ID와 시작 시각입니다.
- 이미 있을 때: 다른 실행이 쥐고 있으면 얻지 못합니다. 호출한 쪽은 수집하지 않고 끝냅니다.
- 이어받기: 잠금의 실행 ID가 자신과 같거나(같은 실행의 재시도), 마지막으로 쓴 지 30분이 넘었으면(비정상 종료로 남은 잠금)
  "그 세대일 때만 덮어쓰기" 조건으로 덮어써서 이어받습니다. 두 실행이 동시에 이어받으려 해도 하나만 성공합니다.
- 놓기: 자기가 쓴 세대일 때만 지웁니다. 다른 실행이 이어받은 잠금은 지우지 않습니다.

google.cloud.storage 의 Bucket/Blob 중 아래만 씁니다. 테스트에서는 같은 모양의 대역을 넣습니다.
    bucket.blob(name), bucket.get_blob(name)
    blob.upload_from_string(data, content_type=, if_generation_match=), blob.download_as_text(if_generation_match=),
    blob.delete(if_generation_match=), blob.generation, blob.updated
"""
import sys
import json
import uuid
import logging
import datetime as dt
from dataclasses import dataclass

from google.api_core.exceptions import NotFound, PreconditionFailed

# 로깅 설정 (다른 src 모듈과 같은 형식으로 표준 출력에 씁니다)
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

STALE_AFTER = dt.timedelta(minutes=30)
UNKNOWN = '(알 수 없음)'


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass(frozen=True)
class LockInfo:
    """잠금 객체에 적힌 내용과 객체 정보"""
    run_id: str
    started_at: str      # ISO 8601 (UTC). 내용을 읽지 못하면 객체 생성 시각
    generation: int
    updated: dt.datetime  # 객체를 마지막으로 쓴 시각 (GCS 서버 시각)
    token: str = ''      # 잠금을 쓴 프로세스 고유 값. 같은 실행 ID의 재시도와 자기 자신을 구분합니다


@dataclass(frozen=True)
class AcquireResult:
    acquired: bool
    holder: LockInfo = None       # 얻지 못했을 때 잠금을 쥔 실행
    taken_over: LockInfo = None   # 이어받았을 때 이전 잠금 (비정상 종료한 실행)


class GcsRunLock:
    def __init__(self, bucket, blob_name: str, run_id: str, started_at: dt.datetime,
                 stale_after: dt.timedelta = STALE_AFTER, clock=utcnow):
        self.bucket = bucket
        self.blob_name = blob_name
        self.run_id = run_id
        self.started_at = started_at
        self.stale_after = stale_after
        self.clock = clock
        self.token = uuid.uuid4().hex
        self._generation = None

    @property
    def held(self) -> bool:
        return self._generation is not None

    def _payload(self) -> str:
        return json.dumps({'run_id': self.run_id, 'started_at': self.started_at.isoformat(), 'token': self.token},
                          ensure_ascii=False)

    def _write(self, if_generation_match: int) -> None:
        blob = self.bucket.blob(self.blob_name)
        blob.upload_from_string(self._payload(), content_type='application/json',
                                if_generation_match=if_generation_match)
        self._generation = blob.generation

    def read(self) -> LockInfo:
        """지금 잠금 객체를 읽습니다. 없으면 None 입니다."""
        blob = self.bucket.get_blob(self.blob_name)
        if blob is None:
            return None
        try:
            text = blob.download_as_text(if_generation_match=blob.generation)
        except (NotFound, PreconditionFailed):
            return None   # 읽는 사이에 지워지거나 바뀜: 호출한 쪽이 다시 시도합니다
        try:
            content = json.loads(text)
            run_id = str(content.get('run_id') or UNKNOWN)
            started_at = str(content.get('started_at') or '')
            token = str(content.get('token') or '')
        except (ValueError, AttributeError):
            run_id, started_at, token = UNKNOWN, '', ''
        if not started_at:
            created = getattr(blob, 'time_created', None) or blob.updated
            started_at = created.isoformat() if created else ''
        return LockInfo(run_id=run_id, started_at=started_at, generation=blob.generation, updated=blob.updated,
                        token=token)

    def is_stale(self, info: LockInfo) -> bool:
        return info.updated is not None and self.clock() - info.updated > self.stale_after

    def acquire(self, attempts: int = 3) -> AcquireResult:
        """
        잠금을 얻습니다. 얻으면 acquired=True, 남은 잠금을 이어받았으면 taken_over 에 이전 잠금이 담깁니다.
        GCS 오류(조건 불일치 제외)는 그대로 올립니다.
        """
        for _ in range(attempts):
            try:
                self._write(if_generation_match=0)
                return AcquireResult(acquired=True)
            except PreconditionFailed:
                pass

            current = self.read()
            if current is None:
                continue   # 그 사이 지워짐: 새로 만들기를 다시 시도

            if current.token == self.token:
                # 첫 업로드가 성공했는데 응답을 잃어 재시도가 조건 불일치로 끝난 경우: 이미 자기 잠금입니다.
                self._generation = current.generation
                return AcquireResult(acquired=True)

            if current.run_id != self.run_id and not self.is_stale(current):
                return AcquireResult(acquired=False, holder=current)

            try:
                self._write(if_generation_match=current.generation)
            except PreconditionFailed:
                continue   # 다른 실행이 먼저 바꿈: 다시 판단
            if current.run_id == self.run_id:
                logger.info(f"🔁 같은 실행({self.run_id})이 남긴 잠금을 이어받았습니다.")
            else:
                logger.warning(f"⚠️ {self.stale_after} 넘게 남아 있던 잠금(실행 {current.run_id}, "
                               f"{current.started_at} 시작)을 이어받았습니다.")
            return AcquireResult(acquired=True, taken_over=current)

        return AcquireResult(acquired=False, holder=self.read())

    def release(self) -> None:
        """자기가 쓴 잠금을 지웁니다. 실패해도 예외를 올리지 않습니다. (남은 잠금은 30분 뒤 이어받힘)"""
        if self._generation is None:
            return
        generation, self._generation = self._generation, None
        try:
            self.bucket.blob(self.blob_name).delete(if_generation_match=generation)
            logger.info("🔓 실행 잠금을 놓았습니다.")
        except NotFound:
            logger.warning("⚠️ 놓으려던 실행 잠금이 이미 없습니다.")
        except PreconditionFailed:
            logger.warning("⚠️ 다른 실행이 잠금을 이어받아서 지우지 않습니다.")
        except Exception as e:
            logger.error(f"❌ 실행 잠금을 지우지 못했습니다: {type(e).__name__}: {e}")
