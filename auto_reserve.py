#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
코레일 빈자리 자동 예약 스크립트 (korail2 라이브러리 기반)

동작 방식
  1. 출발역/도착역/날짜를 입력받아 해당 날짜의 열차 목록을 보여준다.
  2. 감시할 열차(매진 열차 포함)를 선택한다.
  3. 지정한 간격으로 반복 조회하다가 빈자리가 나오면 즉시 예약한다.
  4. 예약 성공 시 macOS 알림(+사운드)과 텔레그램(설정 시)으로 알려준다.

※ 결제는 자동화하지 않는다. 예약 성공 후 표시되는 "결제 기한" 안에
   코레일톡 앱/홈페이지에서 직접 결제해야 하며, 기한이 지나면 자동 취소된다.

사용법
  ./.venv/bin/python auto_reserve.py                 # 전부 대화형 입력
  ./.venv/bin/python auto_reserve.py --dep 서울 --arr 부산 --date 20260815

계정/알림 설정(환경변수, 선택)
  KORAIL_ID / KORAIL_PW              : 코레일 멤버십 번호(또는 이메일/휴대폰)와 비밀번호.
                                       없으면 실행 시 물어본다. 비밀번호를 파일에 적어두지 말 것.
  TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID : 설정하면 예약 성공 시 텔레그램 메시지도 발송.

주의
  코레일 약관은 자동화 프로그램 사용을 제한한다. 조회 간격을 너무 짧게 잡으면
  IP 차단·계정 제재를 받을 수 있으므로 기본값(10초) 이상을 권장한다.
"""

import argparse
import getpass
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from korail2 import (
    AdultPassenger,
    ChildPassenger,
    Korail,
    KorailError,
    NeedToLoginError,
    NoResultsError,
    ReserveOption,
    SoldOutError,
    TrainType,
)

KST = timezone(timedelta(hours=9))
MIN_INTERVAL = 5.0
DEFAULT_INTERVAL = 10.0

#: 코레일이 요청을 자동화 도구로 판정했을 때 돌려주는 코드.
#: 2026년 초부터 모바일 API에 적용되어 korail2 라이브러리 호출이 전부 거부된다.
ANTI_BOT_CODE = "MACRO ERROR"

ANTI_BOT_NOTICE = """
코레일이 이 요청을 자동화 도구로 판정해 거부했습니다 (MACRO ERROR).

korail2 라이브러리가 사용하는 모바일 API에 코레일의 자동화 차단이 적용되어,
현재 이 스크립트로는 조회·예약을 할 수 없습니다. 계정이나 비밀번호 문제가 아닙니다.

코레일톡 앱이나 홈페이지에서 직접 예매해 주세요.
"""


def is_anti_bot_error(e):
    return getattr(e, "code", None) == ANTI_BOT_CODE

TRAIN_TYPE_CHOICES = [
    ("KTX / KTX-산천", TrainType.KTX),
    ("전체", TrainType.ALL),
    ("ITX-새마을", TrainType.ITX_SAEMAEUL),
    ("무궁화호/누리로", TrainType.MUGUNGHWA),
    ("ITX-청춘", TrainType.ITX_CHEONGCHUN),
]

SEAT_OPTION_CHOICES = [
    ("일반실 우선 (없으면 특실)", ReserveOption.GENERAL_FIRST),
    ("특실 우선 (없으면 일반실)", ReserveOption.SPECIAL_FIRST),
    ("일반실만", ReserveOption.GENERAL_ONLY),
    ("특실만", ReserveOption.SPECIAL_ONLY),
]


def now_kst():
    return datetime.now(KST)


def norm_train_no(no):
    """열차번호 비교용 정규화. '0153' == '153'"""
    return str(no).lstrip("0") or "0"


def hhmm(t):
    return "%s:%s" % (t[:2], t[2:4])


def add_one_minute(hhmmss):
    t = datetime.strptime(hhmmss, "%H%M%S") + timedelta(minutes=1)
    return t.strftime("%H%M%S")


def seat_status(train):
    parts = []
    if train.has_general_seat():
        parts.append("일반실O")
    if train.has_special_seat():
        parts.append("특실O")
    if not parts:
        parts.append("매진")
        if train.has_general_waiting_list():
            parts.append("예약대기 가능")
    return ",".join(parts)


def format_train(train):
    return "%s %s호 %s(%s)→%s(%s) [%s]" % (
        train.train_type_name,
        train.train_no,
        train.dep_name,
        hhmm(train.dep_time),
        train.arr_name,
        hhmm(train.arr_time),
        seat_status(train),
    )


# ---------------------------------------------------------------- 알림

def _telegram_notify(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        import requests

        requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data={"chat_id": chat_id, "text": message},
            timeout=10,
        )
        print("  → 텔레그램 알림 전송 완료")
    except Exception as e:
        print("  → 텔레그램 알림 실패: %s" % e)


def _macos_notify(title, message):
    if sys.platform != "darwin":
        return
    try:
        script = 'display notification "%s" with title "%s" sound name "Glass"' % (
            message.replace('"', "'"),
            title.replace('"', "'"),
        )
        subprocess.run(["osascript", "-e", script], check=False, timeout=10)
        for _ in range(3):
            subprocess.run(
                ["afplay", "/System/Library/Sounds/Glass.aiff"],
                check=False,
                timeout=10,
            )
    except Exception:
        pass


def notify(title, message):
    print("\n" + "=" * 60)
    print("🔔 %s" % title)
    print(message)
    print("=" * 60)
    _macos_notify(title, message)
    _telegram_notify("%s\n%s" % (title, message))


# ---------------------------------------------------------------- 입력

def ask(prompt, default=None):
    label = "%s [%s]: " % (prompt, default) if default is not None else "%s: " % prompt
    value = input(label).strip()
    return value if value else (default if default is not None else "")


def ask_int(prompt, default, minimum=0):
    while True:
        raw = ask(prompt, str(default))
        try:
            v = int(raw)
            if v < minimum:
                raise ValueError
            return v
        except ValueError:
            print("  %d 이상의 숫자를 입력하세요." % minimum)


def ask_choice(prompt, choices, default_idx=0):
    print(prompt)
    for i, (label, _) in enumerate(choices, 1):
        print("  %d) %s" % (i, label))
    while True:
        raw = ask("선택", str(default_idx + 1))
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(choices):
                return choices[idx][1]
        except ValueError:
            pass
        print("  1~%d 사이 번호를 입력하세요." % len(choices))


def ask_date(cli_value):
    today = now_kst().strftime("%Y%m%d")
    while True:
        raw = cli_value or ask("날짜 (YYYYMMDD)", today)
        cli_value = None
        try:
            d = datetime.strptime(raw, "%Y%m%d")
        except ValueError:
            print("  YYYYMMDD 형식으로 입력하세요. 예) %s" % today)
            continue
        if raw < today:
            print("  과거 날짜는 예매할 수 없습니다.")
            continue
        if d - datetime.strptime(today, "%Y%m%d") > timedelta(days=40):
            print("  ⚠ 예매 가능 기간(약 1개월)을 벗어났을 수 있습니다. 그대로 진행합니다.")
        return raw


def get_credentials(args):
    korail_id = args.id or os.environ.get("KORAIL_ID") or ask("코레일 ID (멤버십번호/이메일/휴대폰)")
    korail_pw = os.environ.get("KORAIL_PW") or getpass.getpass("코레일 비밀번호 (입력 숨김): ")
    if not korail_id or not korail_pw:
        print("계정 정보가 없습니다. 종료합니다.")
        sys.exit(1)
    return korail_id, korail_pw


# ---------------------------------------------------------------- 조회/예약

def search_all_day(korail, cfg):
    """선택 화면용: 시작 시각 이후의 하루치 열차를 전부(매진 포함) 조회."""
    return korail.search_train_allday(
        cfg["dep"], cfg["arr"], cfg["date"], cfg["time"],
        cfg["train_type"], cfg["passengers"], include_no_seats=True,
    )


def fetch_targets(korail, cfg, targets):
    """감시 대상 열차들의 현재 상태를 조회한다.

    targets: {정규화된 열차번호: 출발시각(HHMMSS)}
    반환: {정규화된 열차번호: Train}
    """
    found = {}
    latest_dep = max(targets.values())
    earliest = min(targets.values())
    search_time = earliest if earliest <= "000100" else (
        datetime.strptime(earliest, "%H%M%S") - timedelta(minutes=1)
    ).strftime("%H%M%S")

    for _ in range(15):
        try:
            trains = korail.search_train(
                cfg["dep"], cfg["arr"], cfg["date"], search_time,
                cfg["train_type"], cfg["passengers"], include_no_seats=True,
            )
        except NoResultsError:
            break
        for tr in trains:
            n = norm_train_no(tr.train_no)
            if n in targets and n not in found:
                found[n] = tr
        last_dep = trains[-1].dep_time
        if len(found) == len(targets) or last_dep >= latest_dep or last_dep >= "235900":
            break
        search_time = add_one_minute(last_dep)
    return found


def reservable(train, option, try_waiting):
    """현재 상태가 선택한 좌석 옵션으로 예약(또는 예약대기) 가능한지."""
    if option == ReserveOption.GENERAL_ONLY:
        ok = train.has_general_seat()
    elif option == ReserveOption.SPECIAL_ONLY:
        ok = train.has_special_seat()
    else:
        ok = train.has_seat()
    if not ok and try_waiting and option != ReserveOption.SPECIAL_ONLY:
        ok = train.has_general_waiting_list()
    return ok


def report_success(korail, rsv, train):
    lines = ["열차: %s" % format_train(train).split(" [")[0]]
    is_waiting = not train.has_seat()
    if rsv is not None:
        lines.append("예약번호: %s (%s원, %s석)" % (rsv.rsv_id, rsv.price, rsv.seat_no_count))
        lines.append(
            "결제 기한: %s월 %s일 %s"
            % (int(rsv.buy_limit_date[4:6]), int(rsv.buy_limit_date[6:]), hhmm(rsv.buy_limit_time))
        )
        lines.append("⚠ 기한 내 미결제 시 자동 취소됩니다. 코레일톡에서 결제하세요!")
    elif is_waiting:
        lines.append("예약대기 신청이 접수되었습니다. 좌석 배정 시 코레일 알림에 따라 결제하세요.")
    else:
        lines.append("예약은 접수됐으나 상세 조회에 실패했습니다. 코레일톡에서 확인하세요.")
    notify("코레일 예약 성공!", "\n".join(lines))

    try:
        print("\n[현재 예약 목록]")
        for r in korail.reservations():
            print("  %s" % r)
    except KorailError:
        pass


def watch_loop(korail, cfg, targets, target_labels):
    interval = cfg["interval"]
    attempt = 0
    consecutive_errors = 0

    print("\n감시 시작 — 대상 %d개 열차, 조회 간격 약 %.0f초 (Ctrl+C로 중단)" % (len(targets), interval))
    for n in sorted(targets, key=targets.get):
        print("  · %s" % target_labels[n])

    while targets:
        attempt += 1
        try:
            found = fetch_targets(korail, cfg, targets)
            consecutive_errors = 0

            # 출발 시각이 지난 열차는 감시 대상에서 제외
            if cfg["date"] == now_kst().strftime("%Y%m%d"):
                current = now_kst().strftime("%H%M%S")
                for n in list(targets):
                    if n not in found and targets[n] <= current:
                        print("\n⏱ %s — 출발 시각이 지나 감시 대상에서 제외합니다." % target_labels[n])
                        del targets[n]

            statuses = []
            for n in sorted(found, key=lambda x: targets[x]):
                tr = found[n]
                statuses.append("%s호 %s" % (tr.train_no, seat_status(tr)))
                if reservable(tr, cfg["seat_option"], cfg["try_waiting"]):
                    print("\n🎯 빈자리 발견! %s — 예약 시도..." % format_train(tr))
                    try:
                        rsv = korail.reserve(
                            tr, cfg["passengers"], cfg["seat_option"],
                            try_waiting=cfg["try_waiting"],
                        )
                        report_success(korail, rsv, tr)
                        return True
                    except SoldOutError:
                        print("  → 한발 늦었습니다(이미 매진). 계속 감시합니다.")
                    except NeedToLoginError:
                        print("  → 세션 만료. 재로그인 후 계속합니다.")
                        korail.login()
                    except KorailError as e:
                        print("  → 예약 실패: %s. 계속 감시합니다." % e)

            sys.stdout.write(
                "\r[%s | 시도 %04d] %s   "
                % (now_kst().strftime("%H:%M:%S"), attempt, " | ".join(statuses) or "결과 없음")
            )
            sys.stdout.flush()

        except NeedToLoginError:
            print("\n세션 만료 — 재로그인합니다.")
            try:
                korail.login()
            except Exception as e:
                print("재로그인 실패: %s" % e)
        except KeyboardInterrupt:
            raise
        except KorailError as e:
            # 자동화 차단은 재시도해도 풀리지 않으므로 즉시 중단한다.
            if is_anti_bot_error(e):
                print(ANTI_BOT_NOTICE)
                return False
            consecutive_errors += 1
            print("\n조회 오류(%d회 연속): %s" % (consecutive_errors, e))
        except Exception as e:
            consecutive_errors += 1
            print("\n조회 오류(%d회 연속): %s" % (consecutive_errors, e))
            if consecutive_errors >= 10:
                print("오류가 계속되어 60초 대기 후 재시도합니다.")
                time.sleep(60)
                consecutive_errors = 0

        time.sleep(interval * random.uniform(0.9, 1.3))

    print("\n감시할 열차가 남아있지 않아 종료합니다.")
    return False


# ---------------------------------------------------------------- 메인

def select_targets(trains, cli_train_nos):
    """조회된 열차 목록에서 감시 대상을 고른다. 반환: ({norm_no: dep_time}, {norm_no: label})"""
    if cli_train_nos:
        wanted = {norm_train_no(x) for x in cli_train_nos.split(",") if x.strip()}
        picked = [t for t in trains if norm_train_no(t.train_no) in wanted]
        missing = wanted - {norm_train_no(t.train_no) for t in picked}
        if missing:
            print("⚠ 조회 결과에 없는 열차번호는 무시합니다: %s" % ", ".join(sorted(missing)))
    else:
        print("\n[열차 목록]")
        for i, t in enumerate(trains, 1):
            print("  %2d) %s" % (i, format_train(t)))
        print("감시할 열차 번호를 쉼표로 구분해 선택하세요. 예) 1,3  /  a = 매진 열차 전체")
        while True:
            raw = ask("선택")
            if raw.lower() == "a":
                picked = [t for t in trains if not t.has_seat()]
                if picked:
                    break
                print("  매진 열차가 없습니다. 번호로 선택하세요.")
                continue
            try:
                idxs = sorted({int(x) for x in raw.split(",") if x.strip()})
                if idxs and all(1 <= i <= len(trains) for i in idxs):
                    picked = [trains[i - 1] for i in idxs]
                    break
            except ValueError:
                pass
            print("  올바른 번호를 입력하세요.")

    if not picked:
        print("선택된 열차가 없습니다. 종료합니다.")
        sys.exit(1)

    already = [t for t in picked if t.has_seat()]
    if already:
        print("\nℹ 다음 열차는 이미 예약 가능 상태라 즉시 예약을 시도합니다:")
        for t in already:
            print("  · %s" % format_train(t))

    targets = {norm_train_no(t.train_no): t.dep_time for t in picked}
    labels = {
        norm_train_no(t.train_no): "%s %s호 %s→%s" % (t.train_type_name, t.train_no, hhmm(t.dep_time), hhmm(t.arr_time))
        for t in picked
    }
    return targets, labels


def main():
    parser = argparse.ArgumentParser(description="코레일 빈자리 자동 예약 (결제는 코레일톡에서 직접)")
    parser.add_argument("--id", help="코레일 ID (환경변수 KORAIL_ID로도 지정 가능)")
    parser.add_argument("--dep", help="출발역. 예) 서울")
    parser.add_argument("--arr", help="도착역. 예) 부산")
    parser.add_argument("--date", help="날짜 YYYYMMDD")
    parser.add_argument("--time", help="조회 시작 시각 HHMMSS (기본 000000)")
    parser.add_argument("--trains", help="감시할 열차번호(쉼표 구분). 예) 101,105. 생략 시 목록에서 선택")
    parser.add_argument("--adults", type=int, help="성인 수 (기본 1)")
    parser.add_argument("--children", type=int, help="어린이 수 (기본 0)")
    parser.add_argument("--interval", type=float, help="조회 간격 초 (기본 %.0f, 최소 %.0f)" % (DEFAULT_INTERVAL, MIN_INTERVAL))
    args = parser.parse_args()

    print("=" * 60)
    print(" 코레일 빈자리 자동 예약")
    print(" ※ 예약 성공 후 결제 기한 내에 코레일톡에서 직접 결제하세요.")
    print("=" * 60)

    korail_id, korail_pw = get_credentials(args)
    print("로그인 중...")
    korail = Korail(korail_id, korail_pw, auto_login=False)
    if not korail.login():
        # login()은 실패 사유와 무관하게 False만 돌려주므로 두 가능성을 함께 안내한다.
        print("로그인 실패.")
        print("  · ID/비밀번호를 확인하세요.")
        print("  · 또는 코레일의 자동화 차단(MACRO ERROR)에 막혔을 수 있습니다.")
        sys.exit(1)
    print("로그인 성공: %s님" % korail.name)

    cfg = {}
    cfg["dep"] = args.dep or ask("출발역", "서울")
    cfg["arr"] = args.arr or ask("도착역", "부산")
    cfg["date"] = ask_date(args.date)
    cfg["time"] = args.time or "000000"

    if args.trains:
        cfg["train_type"] = TrainType.KTX
    else:
        cfg["train_type"] = ask_choice("열차 종류:", TRAIN_TYPE_CHOICES, default_idx=0)

    adults = args.adults if args.adults is not None else ask_int("성인 수", 1, minimum=0)
    children = args.children if args.children is not None else ask_int("어린이 수", 0, minimum=0)
    if adults + children == 0:
        print("승객이 없습니다. 종료합니다.")
        sys.exit(1)
    passengers = []
    if adults:
        passengers.append(AdultPassenger(adults))
    if children:
        passengers.append(ChildPassenger(children))
    cfg["passengers"] = passengers

    print("\n%s → %s (%s) 열차를 조회합니다..." % (cfg["dep"], cfg["arr"], cfg["date"]))
    try:
        trains = search_all_day(korail, cfg)
    except NoResultsError:
        print("해당 조건의 열차가 없습니다. 역 이름/날짜를 확인하세요.")
        sys.exit(1)
    except KorailError as e:
        if is_anti_bot_error(e):
            print(ANTI_BOT_NOTICE)
        else:
            print("조회 실패: %s" % e)
        sys.exit(1)

    targets, labels = select_targets(trains, args.trains)

    if args.trains:
        cfg["seat_option"] = ReserveOption.GENERAL_FIRST
        cfg["try_waiting"] = False
    else:
        cfg["seat_option"] = ask_choice("좌석 옵션:", SEAT_OPTION_CHOICES, default_idx=0)
        cfg["try_waiting"] = ask("빈자리가 없을 때 예약대기도 신청할까요? (y/N)", "n").lower() == "y"

    interval = args.interval if args.interval is not None else float(ask_int("조회 간격(초)", int(DEFAULT_INTERVAL), minimum=1))
    if interval < MIN_INTERVAL:
        print("⚠ 너무 짧은 간격은 차단 위험이 있어 %.0f초로 조정합니다." % MIN_INTERVAL)
        interval = MIN_INTERVAL
    cfg["interval"] = interval

    try:
        watch_loop(korail, cfg, targets, labels)
    except KeyboardInterrupt:
        print("\n사용자 중단. 종료합니다.")


if __name__ == "__main__":
    main()
