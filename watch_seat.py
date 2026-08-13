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

크리덴셜은 환경변수 KORAIL_ID / KORAIL_PW 로 전달한다.

주의: Korail 서버에 대한 예의를 지키기 위해 --interval 을 너무 짧게 두지 말 것.
기본 60초(폴당 조회 1회)면 충분하다.
"""
from __future__ import print_function

import argparse
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta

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
    return datetime.utcnow() + timedelta(hours=9)


def _ts():
    return _kst_now().strftime("%H:%M:%S")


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
    parser.add_argument("--dep", required=True, help="출발역 (예: 서울)")
    parser.add_argument("--arr", required=True, help="도착역 (예: 부산)")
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

    korail_id = os.environ.get("KORAIL_ID")
    korail_pw = os.environ.get("KORAIL_PW")
    if not korail_id or not korail_pw:
        raise SystemExit("환경변수 KORAIL_ID / KORAIL_PW 를 설정하세요.")

    if args.interval < 20:
        print("경고: --interval 이 20초 미만입니다. 서버 예의를 위해 늘리는 것을 권장합니다.")

    train_type = resolve_train_type(args.train_type)
    passengers = build_passengers(args.adults, args.children, args.seniors)

    date = args.date or _kst_now().strftime("%Y%m%d")
    req_time = args.time or _kst_now().strftime("%H%M%S")

    desktop = not args.no_desktop

    print("로그인 중...")
    korail = Korail(korail_id, korail_pw, auto_login=False)
    if not korail.login():
        raise SystemExit("로그인 실패. ID/비밀번호를 확인하세요.")
    print("로그인 성공. 감시 시작: %s → %s, %s %s, 열차=%s, 종류=%s"
          % (args.dep, args.arr, date, req_time,
             args.train_no or "(첫 열차)", args.train_type))
    print("좌석이 없음→생김으로 바뀌면 알립니다. 종료: Ctrl-C\n")

    prev_available = None  # None = 아직 baseline 미확정

    while True:
        try:
            trains = korail.search_train(
                args.dep, args.arr, date, req_time,
                train_type=train_type,
                passengers=passengers,
                include_no_seats=True,  # 좌석 없어도 대상 열차를 계속 추적하려면 필수
            )
            target = select_target(trains, args.train_no, req_time)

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
