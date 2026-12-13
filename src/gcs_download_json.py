import os
import sys
import json
import site
import logging

import pytz
from google.cloud import storage
from google.api_core.exceptions import NotFound

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

kst_timezone = pytz.timezone('Asia/Seoul')


def download_gcs_to_local(
    file_name: str,
    bucket_name: str ='gcs-private-pjt-data',
    gcs_base_path: str ='news_data',
    date_str: str ='20000101',
    local_file_path: str = f'{pjt_home_path}/data'):

    """
    Google Cloud Storage에서 파일을 로컬로 다운로드합니다.

    Args:
        file_name (str): 다운로드할 GCS 내의 파일 이름 (예: 'news_data.json').
        bucket_name (str): GCS 버킷 이름.
        gcs_base_path (str): GCS 버킷 내의 기본 경로 (예: 'news_data').
        date_str (str, optional): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
                                  지정하지 않으면 과거 날짜 (20000101) 를 사용합니다.
        local_file_path (str): 파일을 저장할 로컬 디렉토리 경로.

    Returns:
        int: 0: 성공, 1: GCS에 파일 없음, 2: GCS 접근 오류
    """
    storage_client = storage.Client()
    try:
        bucket = storage_client.bucket(bucket_name)
    except Exception as e:
        logger.error(f"bucket '{bucket_name}': can not access!! {e}")
        return 2

    gcs_source_path = f"{gcs_base_path}/{date_str}/{file_name}"
    blob = bucket.blob(gcs_source_path)

    if not blob.exists():
        logger.error(f"GCS file 'gs://{bucket_name}/{gcs_source_path}' does not exist!!")
        return 1

    # 로컬 저장 경로 확인 및 생성
    os.makedirs(local_file_path, exist_ok=True)
    destination_file_name = os.path.join(local_file_path, file_name)

    logger.info(f"start download 'gs://{bucket_name}/{gcs_source_path}' to '{destination_file_name}'...")

    try:
        blob.download_to_filename(destination_file_name)
        logger.info(f"finish to download '{file_name}' to '{destination_file_name}'!!!")
    except Exception as e:
        logger.error(f"'{file_name}' download fail!!! => {e}")
        raise

    return 0


# --- 수집 파일 이전 판 읽기 (doc/DEV_PLAN_TELEGRAM_POST_SUMMARY_20261213.md "이전 요약 이어 붙이기") ---

def read_json_blob(bucket, blob_name: str):
    """
    GCS 객체 하나를 읽어 JSON 으로 풀어 돌려줍니다.

    수집 단계에서 같은 파일의 이전 판(news_data/{일자}/telegram_{채널}_{일자}.json)을 읽어 요약을 이어 붙일 때 씁니다.
    호출한 쪽은 GCS 오류가 나면 그 채널·일자를 실패로 처리해, 요약이 빠진 파일로 운영 파일을 덮어쓰지 않습니다.
    google.cloud.storage 의 bucket.blob(name), blob.download_as_text() 만 쓰므로 테스트에서는 대역(tests/fake_gcs.py)을 넣습니다.

    :param bucket: google.cloud.storage.Bucket (또는 같은 모양의 대역)
    :return: 풀어 낸 값. 객체가 없으면(그 일자의 첫 수집) None
    :raises json.JSONDecodeError: 내용이 JSON 이 아닌 경우
    :raises Exception: 그 밖의 GCS 오류 (인증, 권한, 네트워크 등. google.api_core.exceptions.Forbidden 등)
    """
    try:
        text = bucket.blob(blob_name).download_as_text()
    except NotFound:
        return None
    return json.loads(text)
