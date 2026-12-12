import os
import json
import site
import datetime as dt

import pytest
from google.api_core.exceptions import PreconditionFailed, ServiceUnavailable

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src import run_lock  # noqa: E402
from fake_gcs import FakeBucket  # noqa: E402

# 단위테스트 실행 커멘드 (GCS 접속 없음)
# pytest -vs tests/test_run_lock.py

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 8, 23, 0, tzinfo=UTC)
LOCK = 'batch_state/tech_news_telegram.lock'


@pytest.fixture
def bucket():
    return FakeBucket(clock=lambda: NOW)


def make_lock(bucket, run_id='exec-b'):
    return run_lock.GcsRunLock(bucket, LOCK, run_id, started_at=NOW, clock=lambda: NOW)


def put_lock(bucket, run_id='exec-a', minutes_ago=5, token='other-process', data=None):
    started = NOW - dt.timedelta(minutes=minutes_ago)
    payload = data if data is not None else json.dumps(
        {'run_id': run_id, 'started_at': started.isoformat(), 'token': token})
    bucket.put(LOCK, payload, updated=started)


def lock_content(bucket):
    return json.loads(bucket.objects[LOCK]['data'])


def test_acquire_creates_lock_and_release_deletes_it(bucket):
    lock = make_lock(bucket)

    result = lock.acquire()

    assert result.acquired and result.taken_over is None and lock.held
    assert lock_content(bucket)['run_id'] == 'exec-b'
    assert lock_content(bucket)['started_at'] == NOW.isoformat()
    lock.release()
    assert LOCK not in bucket.objects and not lock.held


def test_lock_held_by_another_run_is_not_acquired(bucket):
    put_lock(bucket, 'exec-a', minutes_ago=29)
    before = dict(bucket.objects[LOCK])

    result = make_lock(bucket).acquire()

    assert not result.acquired
    assert result.holder.run_id == 'exec-a'
    assert bucket.objects[LOCK] == before   # 남의 잠금은 건드리지 않음


def test_release_without_acquire_does_nothing(bucket):
    put_lock(bucket, 'exec-a')
    lock = make_lock(bucket)
    lock.acquire()

    lock.release()

    assert lock_content(bucket)['run_id'] == 'exec-a'


def test_stale_lock_is_taken_over(bucket):
    put_lock(bucket, 'exec-a', minutes_ago=31)

    result = make_lock(bucket).acquire()

    assert result.acquired
    assert result.taken_over.run_id == 'exec-a'
    assert result.taken_over.started_at == (NOW - dt.timedelta(minutes=31)).isoformat()
    assert lock_content(bucket)['run_id'] == 'exec-b'


def test_lock_left_by_same_execution_is_taken_over(bucket):
    """같은 실행의 재시도: 이전 시도가 잠금을 남기고 끝났으면 30분이 안 됐어도 이어받습니다."""
    put_lock(bucket, 'exec-b', minutes_ago=3)

    result = make_lock(bucket, 'exec-b').acquire()

    assert result.acquired and result.taken_over.run_id == 'exec-b'


def test_own_write_after_lost_response_is_not_a_takeover(bucket):
    """첫 업로드가 서버에 반영됐는데 응답을 잃어 재시도가 412 로 끝난 경우: 자기 잠금이므로 이어받기가 아닙니다."""
    lock = make_lock(bucket)
    calls = []

    def write_then_fail(op, name):
        if op == 'upload' and not calls:
            calls.append(op)
            bucket.put(LOCK, lock._payload())   # 서버에는 써졌지만
            raise PreconditionFailed('retried create')   # 클라이언트는 412 를 받음

    bucket.hooks.append(write_then_fail)

    result = lock.acquire()

    assert result.acquired and result.taken_over is None
    lock.release()
    assert LOCK not in bucket.objects


def test_concurrent_takeover_only_one_wins(bucket):
    """두 실행이 같은 낡은 잠금을 동시에 이어받으려 하면, 먼저 쓴 쪽만 얻습니다."""
    put_lock(bucket, 'exec-old', minutes_ago=40)
    winner = make_lock(bucket, 'exec-a')
    loser = make_lock(bucket, 'exec-b')
    state = {'raced': False}

    def winner_takes_over_first(op, name):
        # loser 가 낡은 잠금을 읽은 뒤 덮어쓰기 직전에 winner 가 먼저 이어받습니다.
        if op == 'upload' and not state['raced'] and lock_content(bucket)['run_id'] == 'exec-old' and state.get('read'):
            state['raced'] = True
            bucket.hooks.clear()
            assert winner.acquire().acquired

    def mark_read(op, name):
        if op == 'download':
            state['read'] = True

    bucket.hooks.extend([mark_read, winner_takes_over_first])

    result = loser.acquire()

    assert state['raced']
    assert not result.acquired and result.holder.run_id == 'exec-a'
    assert lock_content(bucket)['run_id'] == 'exec-a'


def test_release_does_not_delete_lock_taken_over_by_another_run(bucket):
    lock = make_lock(bucket, 'exec-a')
    lock.acquire()
    put_lock(bucket, 'exec-b', minutes_ago=0)   # 다른 실행이 이어받음 (세대가 바뀜)

    lock.release()

    assert lock_content(bucket)['run_id'] == 'exec-b'


def test_release_when_lock_already_gone_does_not_raise(bucket):
    lock = make_lock(bucket)
    lock.acquire()
    del bucket.objects[LOCK]

    lock.release()

    assert not lock.held


def test_release_swallows_gcs_errors(bucket):
    lock = make_lock(bucket)
    lock.acquire()

    def fail_delete(op, name):
        if op == 'delete':
            raise ServiceUnavailable('gcs down')

    bucket.hooks.append(fail_delete)

    lock.release()   # 예외를 올리지 않음 (남은 잠금은 30분 뒤 이어받힘)


def test_acquire_raises_gcs_errors(bucket):
    def fail_upload(op, name):
        raise ServiceUnavailable('gcs down')

    bucket.hooks.append(fail_upload)

    with pytest.raises(ServiceUnavailable):
        make_lock(bucket).acquire()


@pytest.mark.parametrize('minutes_ago, acquired', [(10, False), (45, True)])
def test_unreadable_lock_content_uses_object_time(bucket, minutes_ago, acquired):
    put_lock(bucket, data='not json', minutes_ago=minutes_ago)

    result = make_lock(bucket).acquire()

    assert result.acquired is acquired
    info = result.taken_over if acquired else result.holder
    assert info.run_id == run_lock.UNKNOWN
    assert info.started_at == (NOW - dt.timedelta(minutes=minutes_ago)).isoformat()
