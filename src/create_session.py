"""
Cloud Run 배치 전용 텔레그램 세션 문자열을 만듭니다. (일회성)

계정 주인이 서버의 터미널에서 scripts/create_session.sh 로 직접 실행합니다. 텔레그램 앱으로 온 인증 코드
(2단계 인증을 켰다면 비밀번호도)를 입력받아 새 기기로 로그인하고, 세션 문자열만 표준 출력으로 내보냅니다.
입력 안내와 진행 상황은 표준 오류로 나갑니다.

세션 문자열은 계정 전체에 접근할 수 있는 값이므로 화면이나 파일에 남기지 말고 Secret Manager 에 바로 넣습니다.

    scripts/create_session.sh | gcloud secrets versions add telegram-session --data-file=-

- API ID, API 해시, 전화번호는 config.json 에서 읽습니다. (TELE_API_ID, TELE_API_HASH 환경 변수가 있으면 그 값)
- 서버의 세션 파일(my_session.session)은 쓰지 않습니다. 같은 세션을 두 곳에서 쓰면 텔레그램이 세션을 무효로 만들 수 있습니다.
- 표준 출력이 터미널이면 세션 문자열이 화면에 남으므로 실행하지 않습니다.
- 로그인하면 계정에 로그인 알림이 오고, 텔레그램 앱의 기기 목록에 기기(tech-news-telegram-cloudrun)가 하나 늘어납니다.

doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md "배치 전용 세션을 새로 만든다" 참고
"""
import os
import sys
import getpass
import argparse
import contextlib

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if PROJECT_DIR not in sys.path:
    # python src/create_session.py 로 직접 실행해도 src 패키지를 찾도록 합니다. (scripts/create_session.sh 는 -m 으로 실행)
    sys.path.insert(0, PROJECT_DIR)

from telethon.sync import TelegramClient  # noqa: E402
from telethon.sessions import StringSession  # noqa: E402

from src.telegram_session import BATCH_DEVICE_MODEL, ENV_SESSION, TelegramSetupError, load_config  # noqa: E402

SECRET_COMMAND = "scripts/create_session.sh | gcloud secrets versions add telegram-session --data-file=-"


def prompt(text: str) -> str:
    """안내 문구는 표준 오류에 쓰고, 입력은 표준 입력에서 한 줄 읽습니다."""
    sys.stderr.write(text)
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError("입력이 끝났습니다.")
    return line.strip()


def create_session_string(config, client_factory=TelegramClient) -> str:
    """새 문자열 세션으로 로그인하고 세션 문자열을 돌려줍니다. 로그아웃하지 않고 연결만 끊습니다."""
    client = client_factory(StringSession(), config.api_id, config.api_hash, device_model=BATCH_DEVICE_MODEL)
    try:
        # Telethon 은 로그인 성공 문구를 표준 출력에 찍습니다. 세션 문자열에 섞이지 않도록 로그인 동안 표준 오류로 돌립니다.
        with contextlib.redirect_stdout(sys.stderr):
            client.start(
                phone=config.phone,
                code_callback=lambda: prompt("텔레그램 앱으로 받은 인증 코드를 입력하세요: "),
                password=lambda: getpass.getpass("2단계 인증 비밀번호를 입력하세요: "),
            )
        session_string = client.session.save()
    finally:
        client.disconnect()

    if not session_string:
        raise RuntimeError("세션 문자열을 만들지 못했습니다.")
    return session_string


def parse_args(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog='scripts/create_session.sh',
        description="Cloud Run 배치 전용 텔레그램 세션 문자열을 만들어 표준 출력으로 내보냅니다. "
                    "인증 코드를 입력해야 하므로 계정 주인이 터미널에서 직접 실행합니다.",
        epilog=f"사용 예: {SECRET_COMMAND}",
    )
    return parser.parse_args(argv)


def main(argv=(), env=None, stdout=None, client_factory=TelegramClient) -> int:
    parse_args(list(argv))
    stdout = stdout or sys.stdout
    if stdout.isatty():
        print("❌ 표준 출력이 터미널이어서 세션 문자열이 화면에 남습니다. 아래처럼 Secret Manager 로 바로 넣어주세요.\n"
              f"   {SECRET_COMMAND}", file=sys.stderr)
        return 1

    # 새로 로그인하므로 기존 세션 문자열은 쓰지 않고, config.json 의 전화번호를 씁니다.
    env = dict(os.environ if env is None else env)
    env.pop(ENV_SESSION, None)
    try:
        config = load_config(env=env)
    except TelegramSetupError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1

    print(f"⏳ 배치 전용 세션을 만듭니다. (기기 이름: {BATCH_DEVICE_MODEL})", file=sys.stderr)
    session_string = create_session_string(config, client_factory=client_factory)

    # 끝에 줄바꿈을 붙이지 않습니다. (수집기는 앞뒤 공백을 지우고 읽지만, 비밀에는 값만 넣습니다)
    stdout.write(session_string)
    stdout.flush()
    print("\n✅ 세션 문자열을 표준 출력으로 내보냈습니다. 텔레그램 앱의 기기 목록에서 새 기기를 확인할 수 있습니다.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
