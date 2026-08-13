# -*- coding: utf-8 -*-
"""
watch_seat.py — 특정 구간·열차의 예매가능 좌석이 생기면 알려주는 감시 스크립트.

이 스크립트는 fork된 korail2(bypassDynapath 우회 포함)의 고수준 API만 사용한다.
좌석이 "없음 → 생김"으로 바뀌는 순간에만 알린다(중복 억제). 매진됐다가 다시
생기면 재알림한다. 조회·알림 전용이며 자동 예매는 하지 않는다.

사용 예:
    KORAIL_ID=... KORAIL_PW=... \\
        python watch_seat.py --dep 서울 --arr 부산 --date 20260815 \\
        --time 100000 --train-no 1001 --interval 60

크리덴셜은 다음 우선순위로 읽는다:
  1) 환경변수 KORAIL_ID / KORAIL_PW
  2) 스크립트와 같은 폴더의 .env 파일 (KORAIL_ID=..., KORAIL_PW=...)
  3) 위 둘 다 없으면 실행 중 콘솔에서 직접 입력받음
.env 는 .gitignore 에 등록되어 커밋되지 않는다. (템플릿은 .env.example 참고)

주의: Korail 서버에 대한 예의를 지키기 위해 --interval 을 너무 짧게 두지 말 것.
기본 60초(폴당 조회 1회)면 충분하다.
"""
from __future__ import print_function

import argparse
import getpass
import os
import random
import subprocess
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone

# 벤더된 korail2 패키지가 내부적으로 datetime.utcnow() 를 써서 폴링마다
# DeprecationWarning(py3.12+)을 낸다. 콘솔을 깨끗이 유지하기 위해 억제한다.
warnings.filterwarnings("ignore", category=DeprecationWarning)

KST = timezone(timedelta(hours=9))

from korail2 import (
    Korail,
    TrainType,
    AdultPassenger,
    ChildPassenger,
    SeniorPassenger,
    KorailError,
    NeedToLoginError,
    NoResultsError,
)


def _kst_now():
    """Korail은 한국시간(KST) 기준이다."""
    return datetime.now(KST)


def _ts():
    return _kst_now().strftime("%H:%M:%S")


def load_dotenv(path=None):
    """.env 파일의 KEY=VALUE 를 os.environ 에 채운다.

    이미 환경변수로 설정돼 있으면 덮어쓰지 않는다(환경변수가 우선).
    별도 패키지 없이 동작하는 최소 구현. `export KEY=val`, 따옴표, # 주석 지원.
    """
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _prompt(label, default=None):
    """대화형 입력. 비우고 Enter를 치면 default 를 쓴다."""
    suffix = " [%s]" % default if default else ""
    try:
        val = input("%s%s: " % (label, suffix)).strip()
    except EOFError:
        val = ""
    return val or default


def resolve_train_type(name):
    """--train-type 이름을 TrainType 상수로 변환한다. 예: 'ktx', 'ITX_CHEONGCHUN'."""
    if not name:
        return TrainType.ALL
    key = name.strip().upper()
    value = getattr(TrainType, key, None)
    if value is None:
        valid = [a for a in dir(TrainType) if a.isupper()]
        raise SystemExit(
            "알 수 없는 --train-type '%s'. 사용 가능: %s" % (name, ", ".join(valid))
        )
    return value


def build_passengers(adults, children, seniors):
    psgrs = []
    if adults > 0:
        psgrs.append(AdultPassenger(adults))
    if children > 0:
        psgrs.append(ChildPassenger(children))
    if seniors > 0:
        psgrs.append(SeniorPassenger(seniors))
    if not psgrs:
        raise SystemExit("승객이 0명입니다. --adults/--children/--seniors 중 하나는 1 이상이어야 합니다.")
    return psgrs


def notify(title, message, desktop=True):
    """터미널 벨 + (macOS면) 데스크톱 알림."""
    # 터미널: 눈에 띄게 + 벨소리(\a)
    print("\a")
    print("=" * 60)
    print("🔔 [%s] %s" % (_ts(), title))
    print("   %s" % message)
    print("=" * 60)
    sys.stdout.flush()

    if desktop and sys.platform == "darwin":
        script = 'display notification %s with title %s sound name "Glass"' % (
            _osa_quote(message),
            _osa_quote(title),
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            # osascript 없거나 실패해도 터미널 알림은 이미 나갔으니 무시
            pass


def _osa_quote(s):
    """AppleScript 문자열 리터럴로 안전하게 감싼다."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seat_detail(train):
    """현재 좌석 상태를 사람이 읽을 수 있는 문자열로."""
    parts = []
    if train.has_special_seat():
        parts.append("특실")
    if train.has_general_seat():
        parts.append("일반실")
    return ("예약가능: " + ", ".join(parts)) if parts else "좌석 없음"


def select_target(trains, train_no, req_time):
    """감시 대상 열차 하나를 고른다."""
    if train_no:
        for t in trains:
            if str(t.train_no) == str(train_no):
                return t
        return None
    # train_no 미지정: 요청 시각 이후 첫 열차 (API가 시각 오름차순으로 준다)
    for t in trains:
        if t.dep_time >= req_time:
            return t
    return trains[0] if trains else None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="특정 구간·열차의 예매가능 좌석이 생기면 알림.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--dep", default=None, help="출발역 (예: 서울). 생략 시 실행 후 입력받음")
    parser.add_argument("--arr", default=None, help="도착역 (예: 부산). 생략 시 실행 후 입력받음")
    parser.add_argument("--date", default=None, help="출발 날짜 yyyyMMdd (기본: 오늘 KST)")
    parser.add_argument("--time", default=None, help="출발 시각 hhmmss (기본: 지금 KST)")
    parser.add_argument(
        "--train-no",
        default=None,
        help="감시할 특정 열차번호(h_trn_no). 미지정 시 --time 이후 첫 열차를 감시",
    )
    parser.add_argument(
        "--train-type",
        default="ALL",
        help="열차 종류 이름 (KTX, ITX_CHEONGCHUN, ITX_SAEMAEUL, MUGUNGHWA, ALL 등)",
    )
    parser.add_argument("--adults", type=int, default=1, help="어른 인원")
    parser.add_argument("--children", type=int, default=0, help="어린이 인원")
    parser.add_argument("--seniors", type=int, default=0, help="경로 인원")
    parser.add_argument("--interval", type=int, default=60, help="폴링 간격(초)")
    parser.add_argument("--jitter", type=float, default=5.0, help="폴링 간격에 더할 무작위 지연(초)")
    parser.add_argument("--no-desktop", action="store_true", help="macOS 데스크톱 알림 끄기")
    args = parser.parse_args(argv)

    # .env 파일이 있으면 먼저 로드 (환경변수가 이미 있으면 그쪽이 우선).
    load_dotenv()

    # 계정: 환경변수/.env 우선, 없으면 대화형으로 입력받는다(파이참에서 그냥 Run 하는 경우).
    korail_id = os.environ.get("KORAIL_ID") or _prompt("코레일 ID (회원번호/이메일/전화번호)")
    korail_pw = os.environ.get("KORAIL_PW")
    if not korail_pw:
        korail_pw = getpass.getpass("코레일 비밀번호: ")
    if not korail_id or not korail_pw:
        raise SystemExit("ID/비밀번호가 필요합니다. (환경변수 KORAIL_ID/KORAIL_PW 또는 프롬프트 입력)")

    # 구간·열차: dep/arr 를 인자로 주면 그대로, 아니면 대화형으로 물어본다.
    if args.dep and args.arr:
        dep, arr = args.dep, args.arr
        date = args.date or _kst_now().strftime("%Y%m%d")
        req_time = args.time or _kst_now().strftime("%H%M%S")
        train_no = args.train_no
    else:
        dep = args.dep or _prompt("출발역", "서울")
        arr = args.arr or _prompt("도착역", "부산")
        date = args.date or _prompt("출발 날짜(yyyyMMdd)", _kst_now().strftime("%Y%m%d"))
        req_time = args.time or _prompt("출발 시각(hhmmss)", _kst_now().strftime("%H%M%S"))
        train_no = args.train_no or (_prompt("열차번호 (비우면 그 시각 이후 첫 열차)", "") or None)

    if args.interval < 20:
        print("경고: --interval 이 20초 미만입니다. 서버 예의를 위해 늘리는 것을 권장합니다.")

    train_type = resolve_train_type(args.train_type)
    passengers = build_passengers(args.adults, args.children, args.seniors)

    desktop = not args.no_desktop

    print("로그인 중...")
    korail = Korail(korail_id, korail_pw, auto_login=False)
    if not korail.login():
        raise SystemExit("로그인 실패. ID/비밀번호를 확인하세요.")
    print("로그인 성공. 감시 시작: %s → %s, %s %s, 열차=%s, 종류=%s"
          % (dep, arr, date, req_time,
             train_no or "(첫 열차)", args.train_type))
    print("좌석이 없음→생김으로 바뀌면 알립니다. 종료: Ctrl-C\n")

    prev_available = None  # None = 아직 baseline 미확정

    while True:
        try:
            trains = korail.search_train(
                dep, arr, date, req_time,
                train_type=train_type,
                passengers=passengers,
                include_no_seats=True,  # 좌석 없어도 대상 열차를 계속 추적하려면 필수
            )
            target = select_target(trains, train_no, req_time)

            if target is None:
                print("[%s] 대상 열차를 찾지 못했습니다 (출발 시각이 지났거나 열차번호 불일치)." % _ts())
            else:
                available = target.has_seat()
                print("[%s] %r  →  %s" % (_ts(), target, seat_detail(target)))
                if available and prev_available != True:
                    notify(
                        "예매가능 좌석 발견",
                        "%r  (%s)" % (target, seat_detail(target)),
                        desktop=desktop,
                    )
                prev_available = available

        except NeedToLoginError:
            print("[%s] 세션 만료 — 재로그인 시도." % _ts())
            try:
                korail.login()
            except Exception as e:
                print("   재로그인 실패: %s" % e)
        except NoResultsError:
            print("[%s] 해당 시각 이후 조회된 열차가 없습니다." % _ts())
        except KorailError as e:
            # MACRO 차단 등 서버측 오류 — 메시지를 그대로 노출하고 백오프
            print("[%s] Korail 오류: %s — 잠시 대기 후 재시도." % (_ts(), e))
            time.sleep(args.interval)
        except Exception as e:
            print("[%s] 예상치 못한 오류: %s — 계속 진행." % (_ts(), e))

        try:
            time.sleep(args.interval + random.uniform(0, max(0.0, args.jitter)))
        except KeyboardInterrupt:
            print("\n종료합니다.")
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n종료합니다.")
