# -*- coding: utf-8 -*-
"""
watch_seat.py — 특정 구간·열차의 예매가능 좌석이 생기면 알려주는 감시 스크립트.

이 스크립트는 fork된 korail2(bypassDynapath 우회 포함)의 고수준 API만 사용한다.
좌석이 "없음 → 생김"으로 바뀌는 순간에만 알린다(중복 억제). 매진됐다가 다시
생기면 재알림한다. 조회·알림 전용이며 자동 예매는 하지 않는다.

여러 대의 열차를 동시에 감시할 수 있다. 인자 없이 실행하면 입력한 시각 이후의
열차 목록을 번호와 함께 보여주고, 감시할 열차를 복수로 고를 수 있다.
감시 대상이 몇 대든 폴링당 조회 요청은 1회로 동일하다(한 번의 조회 결과를 공유).

사용 예:
    # 대화형: 목록에서 골라 여러 대 감시
    python watch_seat.py

    # 비대화형: 열차번호를 쉼표로 여러 개
    KORAIL_ID=... KORAIL_PW=... \\
        python watch_seat.py --dep 서울 --arr 부산 --date 20260815 \\
        --time 100000 --train-no 1001,1003 --interval 60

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
# Schedule 은 패키지 __init__ 에서 재export 되지 않아 모듈에서 직접 가져온다.
from korail2.korail2 import Schedule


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


def select_targets(trains, train_nos, req_time):
    """감시 대상 열차 목록을 고른다.

    train_nos 가 비어 있으면 요청 시각 이후 첫 열차 1대만 고른다(기존 동작).
    지정돼 있으면 번호가 일치하는 열차를 조회 결과 순서(=출발 시각 순)로 돌려준다.
    """
    if not train_nos:
        # API가 시각 오름차순으로 주므로 첫 매치가 곧 가장 이른 열차다.
        for t in trains:
            if t.dep_time >= req_time:
                return [t]
        return [trains[0]] if trains else []

    wanted = {str(n) for n in train_nos}
    return [t for t in trains if str(t.train_no) in wanted]


def parse_indices(text, max_index):
    """'1,3,5-7' / 'all' / '' 를 0-based 인덱스 리스트로 변환한다.

    빈 문자열은 첫 번째 항목([0])을 뜻한다. 중복은 제거하고 오름차순 정렬한다.
    잘못된 토큰이나 범위를 벗어난 번호는 ValueError.
    """
    text = (text or "").strip()
    if not text:
        return [0]
    if text.lower() == "all":
        return list(range(max_index))

    picked = set()
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            lo_s, _, hi_s = token.partition("-")
            lo, hi = _one_index(lo_s, max_index), _one_index(hi_s, max_index)
            if lo > hi:
                raise ValueError("범위가 거꾸로입니다: '%s'" % token)
            picked.update(range(lo, hi + 1))
        else:
            picked.add(_one_index(token, max_index))

    if not picked:
        raise ValueError("선택된 항목이 없습니다.")
    return sorted(picked)


def _one_index(token, max_index):
    """'3' 같은 1-based 번호를 0-based 인덱스로. 범위 밖이면 ValueError."""
    token = token.strip()
    if not token.isdigit():
        raise ValueError("번호가 아닙니다: '%s'" % token)
    n = int(token)
    if not (1 <= n <= max_index):
        raise ValueError("1~%d 범위를 벗어났습니다: '%s'" % (max_index, token))
    return n - 1


def train_line(train):
    """목록/로그에 쓰는 한 줄 표현. Train.__repr__ 에 열차번호를 덧붙인다."""
    return "#%s %r" % (train.train_no, train)


def train_label(train):
    """좌석 상태를 뺀 열차 식별용 표현.

    Train.__repr__ 은 좌석 상태까지 붙이므로, 나중에 재사용하면 과거 상태를
    보여주게 된다. 부모(Schedule)의 표현만 쓰면 구간·시각만 남는다.
    """
    return "#%s %s" % (train.train_no, Schedule.__repr__(train))


def choose_trains(trains):
    """번호 매긴 목록을 출력하고 감시할 열차를 복수로 선택받는다."""
    print("\n조회된 열차 (%d편):" % len(trains))
    for i, t in enumerate(trains, 1):
        print("%2d) %s  →  %s" % (i, train_line(t), seat_detail(t)))
    print("")

    while True:
        try:
            raw = input("감시할 열차 번호 (쉼표/범위, 예: 1,3,5-7 / all) [1]: ").strip()
        except EOFError:
            raw = ""
        try:
            indices = parse_indices(raw, len(trains))
        except ValueError as e:
            print("  입력 오류: %s — 다시 입력하세요." % e)
            continue
        return [trains[i] for i in indices]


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
        help="감시할 열차번호(h_trn_no). 쉼표로 여러 대 지정 가능 (예: 1001,1003). "
             "미지정 시 대화형으로 목록에서 선택",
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

    # 구간: dep/arr 를 인자로 주면 비대화형, 아니면 대화형으로 물어본다.
    interactive = not (args.dep and args.arr)
    if interactive:
        dep = args.dep or _prompt("출발역", "서울")
        arr = args.arr or _prompt("도착역", "부산")
        date = args.date or _prompt("출발 날짜(yyyyMMdd)", _kst_now().strftime("%Y%m%d"))
        req_time = args.time or _prompt("출발 시각(hhmmss)", _kst_now().strftime("%H%M%S"))
    else:
        dep, arr = args.dep, args.arr
        date = args.date or _kst_now().strftime("%Y%m%d")
        req_time = args.time or _kst_now().strftime("%H%M%S")

    train_nos = []
    if args.train_no:
        train_nos = [s.strip() for s in args.train_no.split(",") if s.strip()]

    if args.interval < 20:
        print("경고: --interval 이 20초 미만입니다. 서버 예의를 위해 늘리는 것을 권장합니다.")

    train_type = resolve_train_type(args.train_type)
    passengers = build_passengers(args.adults, args.children, args.seniors)

    desktop = not args.no_desktop

    print("로그인 중...")
    korail = Korail(korail_id, korail_pw, auto_login=False)
    if not korail.login():
        raise SystemExit("로그인 실패. ID/비밀번호를 확인하세요.")
    print("로그인 성공. 조회: %s → %s, %s %s, 종류=%s"
          % (dep, arr, date, req_time, args.train_type))

    def search():
        # 좌석이 없어도 대상 열차를 계속 추적해야 하므로 include_no_seats=True 필수.
        return korail.search_train(
            dep, arr, date, req_time,
            train_type=train_type,
            passengers=passengers,
            include_no_seats=True,
        )

    # 감시 대상 확정 — 목록 조회와 폴링이 같은 search_train 호출을 공유한다.
    try:
        candidates = search()
    except NoResultsError:
        raise SystemExit("해당 시각 이후 조회된 열차가 없습니다.")

    if train_nos:
        targets = select_targets(candidates, train_nos, req_time)
        found_nos = {str(t.train_no) for t in targets}
        missing = [n for n in train_nos if n not in found_nos]
        if missing:
            print("경고: 조회 목록에 없는 열차번호 — %s" % ", ".join(missing))
        if not targets:
            raise SystemExit("지정한 열차번호가 조회 목록에 하나도 없습니다.")
    elif interactive:
        targets = choose_trains(candidates)
    else:
        # 비대화형인데 --train-no 도 없으면 기존 폴백: 그 시각 이후 첫 열차.
        targets = select_targets(candidates, [], req_time)
        if not targets:
            raise SystemExit("감시할 열차를 찾지 못했습니다.")

    watch_nos = [str(t.train_no) for t in targets]   # 감시 순서 고정
    labels = {str(t.train_no): train_label(t) for t in targets}
    prev = {no: None for no in watch_nos}            # None = 아직 baseline 미확정
    all_missing_streak = 0

    print("\n감시 시작 (%d편):" % len(targets))
    for t in targets:
        print("  - %s" % train_line(t))
    print("좌석이 없음→생김으로 바뀌면 알립니다. 종료: Ctrl-C\n")

    while True:
        try:
            trains = search()
            found = {str(t.train_no): t for t in trains}

            seen_any = False
            for no in watch_nos:
                target = found.get(no)
                if target is None:
                    print("[%s] %s — 목록에서 사라짐 (출발했거나 조회 범위 밖)."
                          % (_ts(), labels[no]))
                    # prev 는 그대로 둔다. 잠깐 사라졌다 돌아왔을 때
                    # 좌석이 계속 있었다면 중복 알림이 나가지 않게 하기 위함.
                    continue

                seen_any = True
                available = target.has_seat()
                print("[%s] %s  →  %s" % (_ts(), train_line(target), seat_detail(target)))
                if available and prev[no] is not True:
                    notify(
                        "예매가능 좌석 발견",
                        "%s  (%s)" % (train_line(target), seat_detail(target)),
                        desktop=desktop,
                    )
                prev[no] = available

            if seen_any:
                all_missing_streak = 0
            else:
                all_missing_streak += 1
                if all_missing_streak >= 3:
                    print("\n감시 대상 열차가 모두 목록에서 사라졌습니다. 종료합니다.")
                    return

        except NeedToLoginError:
            print("[%s] 세션 만료 — 재로그인 시도." % _ts())
            try:
                korail.login()
            except Exception as e:
                print("   재로그인 실패: %s" % e)
        except NoResultsError:
            # 조회 결과가 비었다는 건 대상이 전부 사라진 것과 같다.
            print("[%s] 해당 시각 이후 조회된 열차가 없습니다." % _ts())
            all_missing_streak += 1
            if all_missing_streak >= 3:
                print("\n감시 대상 열차가 모두 목록에서 사라졌습니다. 종료합니다.")
                return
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
