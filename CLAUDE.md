# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`korail2` is a Python client for Korail's **mobile app JSON API** (`smart.letskorail.com`), not a scraper of the public website. There is no official API and no spec: every endpoint, form field name, and response key was reverse-engineered from the Android app. That single fact drives most of the design decisions below.

## Commands

```bash
# Install for development (deps: requests, six, PyCryptodome)
python setup.py install

# Full test suite (what Travis runs)
python -m unittest discover

# Single test
python -m unittest test.test_korail.TestKorail.test_search_train

# Regenerate README.rst from README.md (requires pandoc)
./readme_md2rst.sh

# Release: copies README.rst into docs/index.rst, then sdist upload
make init
```

### Tests hit the live Korail server

There are no mocks or fixtures. `test/test_korail.py` requires `KORAIL_ID` / `KORAIL_PW` env vars and logs into a real account. Several tests **create and cancel real reservations**, and `test_cancel_all` cancels *every* reservation on the account. Never run the suite against an account with reservations you care about. Only `test_passenger_reduce` and `test__result_check` are offline-safe.

Parts of the test file are Python 2-only (`len(filter(...))` in the reserve/cancel tests) and raise `TypeError` on Python 3.

### Version and README are hand-maintained

- The package version lives only in `setup.py` (`version = '0.4.0'`) — bump it there.
- `README.md` is the source of truth; `README.rst` is generated from it and is read by `setup.py` as `long_desc`, so it must be regenerated and committed whenever README.md changes.

## Architecture

Effectively the entire library is `korail2/korail2.py`. `korail2/__init__.py` re-exports the public names; `korail2/constants.py` is a standalone table of Korail response codes (`Enum`/`EnumItem`) extracted from the app's decoder and is **not imported by the package** — it's reference material for interpreting raw fields.

`korail.py` at the repo root is a Python 2 sample seat-hunting script (with hardcoded credentials in it), not part of the package.

### Model hierarchy

```
Schedule  ──►  Train  ──►  Ticket        (a purchased seat)
                     └──►  Reservation   (an unpaid booking, has rsv_id + buy deadline)
```

Every model constructor pulls fields out of a raw JSON dict via `_get_utf8(data, 'h_xxx')`. The `h_*` keys are the server's names and appear as trailing comments next to each attribute — keep those comments accurate, they are the only documentation of the wire format. Subclasses just add more `_get_utf8` extractions on top of the parent's `__init__`.

Seat availability is encoded as string codes, not booleans: `special_seat`/`general_seat` are `'11'` (available), `'13'` (sold out), `'00'` (no such class), tested via `has_special_seat()` / `has_general_seat()`. `wait_reserve_flag == 9` means a waiting list (예약대기) is open.

### Request/response flow

All methods on `Korail` follow the same shape: build a flat `data` dict of `txt*`/`h_*` form fields → `self._session.get/post` → `json.loads` → `self._result_check(j)` → construct models.

Two things to know about `Korail`:

- `_session` is a **class attribute**, so all `Korail` instances share one `requests.Session` and one cookie jar. Creating a second instance re-uses the first one's session.
- `Device`, `Version`, and `Key` (set at login) must be sent on nearly every call. `_version = '190617001'`, but `login()` deliberately overrides it with `'231231001'` (marked `# HACK`) because the server rejects stale versions on that endpoint. **When the API suddenly starts failing, bumping these version strings is the first thing to try.**

### Error handling

`_result_check` inspects `strResult`; on `FAIL` it maps the server's `h_msg_cd` to an exception class. The mapping lives in each exception's `codes` set, and the `ExceptionForm` metaclass gives `__contains__` on the *class* so `'P100' in NoResultsError` works. To handle a newly-observed error code, add it to the relevant class's `codes` set (or add a new `KorailError` subclass and list it in the tuple inside `_result_check`); unmapped codes surface as a generic `KorailError`.

Callers that treat "nothing found" as normal (`tickets()`, `reservations()`) catch `NoResultsError` and return `[]`.

### Login

`__enc_password` first POSTs to the `common.code.do` endpoint for `app.login.cphd`, receives an `idx` and a `key`, then AES-CBC encrypts the password (key = the returned key, IV = its first 16 bytes, PKCS7 padding) and **base64-encodes the result twice**. The `idx` must be sent alongside the ciphertext. `txtInputFlg` distinguishes the ID format: `2` membership number, `4` phone, `5` email — chosen by regex on `korail_id`.

### Passengers

`Passenger` is abstract (its `__init__` raises); subclasses call `Passenger.__init_internal__` with a `typecode` and `discount_type` — e.g. `ToddlerPassenger` and `ChildPassenger` share typecode `'3'` and differ only by discount code, as do `SeniorPassenger`/`AdultPassenger` on `'1'`. `Passenger.reduce()` groups by `group_key()` (everything but count), sums counts via `__add__`, and drops non-positive groups; this is why `[AdultPassenger(2), AdultPassenger(-1)]` legitimately means one adult. Reduced passengers are serialized to indexed form fields (`txtPsgTpCd1`, `txtPsgTpCd2`, …) by `get_dict(index)`.

### Search and reserve specifics

- `search_train` sends dates/times in `yyyyMMdd`/`hhmmss` **KST** — it computes `utcnow() + 9h` rather than using local time, so don't replace it with `datetime.now()`.
- `search_train_allday` paginates by calling `search_train` up to 15 times, each time restarting from the last result's departure time + 1 minute, stopping at 23:59 to avoid rolling into the next day.
- `reserve` translates `ReserveOption` into `txtPsrmClCd1` (`'1'` general, `'2'` special) and sets `txtJobId` to `1101` for a seat or `1102` when falling back to the waiting list under `try_waiting=True`. It then re-fetches `reservations()` and returns the entry matching the returned `h_pnr_no`.
- Payment is not implemented (the `KORAIL_PAYMENT*` URLs are defined but unused).

## Python 2/3 compatibility

The code still carries Py2 shims (`six.with_metaclass`, `_python3()`, `_get_utf8` encoding to utf-8, `from functools import reduce`), and `setup.py`/`.travis.yml` still claim Python 2.7. In practice the module imports `from datetime import timezone`, which is Python 3 only, so **the package requires Python 3**. Don't add new Py2-only syntax; leaving the existing shims alone is fine.
