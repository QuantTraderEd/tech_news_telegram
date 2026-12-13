import os
import json
import site

import pytest
from google.api_core.exceptions import Forbidden

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from fake_gcs import FakeBucket  # noqa: E402
from src.gcs_download_json import read_json_blob  # noqa: E402

# 단위테스트 실행 커멘드 (GCS 접속 없음)
# pytest -vs tests/test_gcs_download_json.py

BLOB = 'news_data/20261201/telegram_bornlupin_20261201.json'


def test_reads_json_object():
    bucket = FakeBucket()
    bucket.put(BLOB, json.dumps([{'id': 1, 'text': '본문', 'summary': None}], ensure_ascii=False))

    assert read_json_blob(bucket, BLOB) == [{'id': 1, 'text': '본문', 'summary': None}]


def test_missing_object_returns_none():
    assert read_json_blob(FakeBucket(), BLOB) is None


def test_invalid_json_raises_decode_error():
    bucket = FakeBucket()
    bucket.put(BLOB, '[{"id": 1,}]')

    with pytest.raises(json.JSONDecodeError):
        read_json_blob(bucket, BLOB)


def test_gcs_error_is_raised():
    bucket = FakeBucket()
    bucket.put(BLOB, '[]')

    def deny(op, name):
        raise Forbidden('no access')

    bucket.hooks.append(deny)

    with pytest.raises(Forbidden):
        read_json_blob(bucket, BLOB)
