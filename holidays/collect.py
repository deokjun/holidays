"""특일 정보 API 에서 한국 공휴일을 받아 앱이 읽는 JSON 을 만든다. 표준 라이브러리만 쓴다.

명령:
  python3 -m holidays.collect build              data/api.json 과 overrides.json 으로 게시 파일을 만든다
  python3 -m holidays.collect collect            API 를 불러 data/api.json 과 게시 파일을 바꾼다
  python3 -m holidays.collect record --result R  확인 기록이 일주일 지났으면 새로 쓴다

인증키는 환경 변수 HOLIDAY_API_KEY 로만 받는다. 요청 URL, 응답 본문, 예외 메시지에는
인증키가 들어갈 수 있으므로 출력하지도 파일에 쓰지도 않는다.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ENDPOINT = "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo"
KEY_ENV = "HOLIDAY_API_KEY"

FIRST_YEAR = 2025
YEARS_AHEAD = 2
# 이 해까지(올해 + 1)는 결과가 반드시 있어야 한다. 그 뒤 해는 아직 비어 있을 수 있다.
REQUIRED_YEARS_AHEAD = 1
MIN_PER_YEAR = 12
MAX_PER_YEAR = 35
# 이미 받은 해의 건수가 한 번에 이보다 많이 줄면 잘못된 응답으로 본다.
MAX_SHRINK = 2
# 해마다 공휴일인 날짜. 하나라도 없으면 응답이 잘렸거나 형식이 달라진 것이다.
FIXED_DAYS = ("01-01", "03-01", "05-05", "06-06", "08-15", "10-03", "10-09", "12-25")
PAGE_SIZE = 100
MAX_PAGES = 5
TIMEOUT_SECONDS = 30
# 제헌절은 2026년부터 다시 공휴일이다. 특일 정보 API 가 주지 않을 수 있어 게시 전에 확인한다.
CONSTITUTION_DAY_FROM = 2026
RECORD_INTERVAL = timedelta(days=6, hours=12)
KST = timezone(timedelta(hours=9))

CACHE = "data/api.json"
OUTPUT = "public/v1/holidays.json"
OVERRIDES = "overrides.json"
RECORD = "status/last-check.json"


class Failure(Exception):
    """메시지에 인증키, URL, 응답 본문을 넣지 않는 실패."""


def code_of(text):
    """응답에서 온 값은 짧은 숫자 코드일 때만 출력한다."""
    text = (text or "").strip()
    return text if re.fullmatch(r"\d{1,3}", text) else "?"


def parse_page(body):
    """응답 XML 한 쪽을 (항목 목록, totalCount) 로 바꾼다."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise Failure("응답이 XML 이 아닙니다") from None
    if root.tag == "OpenAPI_ServiceResponse":
        reason = code_of(root.findtext(".//returnReasonCode"))
        raise Failure(f"포털 오류 응답입니다 (returnReasonCode {reason})")
    if root.tag != "response":
        raise Failure("알 수 없는 응답 형식입니다")
    result = (root.findtext("header/resultCode") or "").strip()
    if result != "00":
        raise Failure(f"API 오류 응답입니다 (resultCode {code_of(result)})")
    total = (root.findtext("body/totalCount") or "").strip()
    if not total.isdigit():
        raise Failure("totalCount 가 없습니다")
    items = []
    for item in root.findall("body/items/item"):
        items.append({
            "locdate": (item.findtext("locdate") or "").strip(),
            "name": (item.findtext("dateName") or "").strip(),
            "isHoliday": (item.findtext("isHoliday") or "").strip(),
        })
    return items, int(total)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """인증키가 든 요청이 다른 곳으로 가지 않도록 리다이렉트를 따라가지 않는다."""

    def redirect_request(self, *args, **kwargs):
        return None


def http_get(url):
    try:
        with urllib.request.build_opener(NoRedirect).open(url, timeout=TIMEOUT_SECONDS) as response:
            return response.read(1_000_000)
    except urllib.error.HTTPError as error:
        # 닫지 않은 HTTPError 는 정리될 때 URL 이 든 경고를 낸다.
        error.close()
        raise Failure(f"HTTP 오류 {int(error.code)}") from None
    except Exception as error:  # 메시지에 URL 이 들어갈 수 있어 종류만 남긴다
        raise Failure(f"요청 실패 ({type(error).__name__})") from None


def normalize_key(key):
    """포털의 Encoding 키와 Decoding 키를 모두 받는다."""
    key = key.strip()
    return urllib.parse.unquote(key) if "%" in key else key


def leaks_key(text, key):
    """text 에 인증키가 원문이나 URL 인코딩 꼴로 들어 있는지 본다."""
    once = urllib.parse.unquote(text)
    return any(key in form for form in (text, once, urllib.parse.unquote(once)))


def fetch_year(year, key, get):
    items, total = [], 0
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode(
            {"ServiceKey": key, "solYear": year, "pageNo": page, "numOfRows": PAGE_SIZE}
        )
        body = get(f"{ENDPOINT}?{query}")
        page_items, total = parse_page(body)
        # XML 문자 참조로 적힌 값은 파싱한 뒤에야 보이므로 본문과 값을 모두 본다.
        values = [value for item in page_items for value in item.values()]
        if any(leaks_key(text, key) for text in (body.decode("utf-8", "replace"), *values)):
            raise Failure(f"{year}년: 응답에 인증키가 들어 있습니다")
        items += page_items
        if len(items) >= total or not page_items:
            break
    if len(items) != total:
        raise Failure(f"{year}년: 받은 건수({len(items)})가 totalCount({total})와 다릅니다")

    holidays = []
    for item in items:
        if item["isHoliday"] not in ("Y", "N"):
            raise Failure(f"{year}년: isHoliday 값이 Y 나 N 이 아닙니다")
        if item["isHoliday"] == "N":
            continue
        raw = item["locdate"]
        if not re.fullmatch(r"\d{8}", raw):
            raise Failure(f"{year}년: locdate 형식이 다릅니다")
        entry = {"date": f"{raw[:4]}-{raw[4:6]}-{raw[6:]}", "name": item["name"]}
        check_entry(entry, f"{year}년 응답")
        if not entry["date"].startswith(f"{year}-"):
            raise Failure(f"{year}년: 다른 해의 날짜가 있습니다")
        holidays.append(entry)
    return unique_sorted(holidays)


def check_entry(entry, where):
    day, name = entry.get("date"), entry.get("name")
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise Failure(f"{where}: 날짜는 YYYY-MM-DD 로 씁니다")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise Failure(f"{where}: 없는 날짜입니다") from None
    if not isinstance(name, str) or not name.strip() or len(name) > 50 or not name.isprintable():
        raise Failure(f"{where}: 이름이 비었거나 너무 깁니다")


def unique_sorted(entries):
    pairs = sorted({(e["date"], e["name"]) for e in entries})
    return [{"date": day, "name": name} for day, name in pairs]


def fetch_all(key, today, get, previous):
    """모든 해를 받고 검사한다. 하나라도 실패하면 아무것도 돌려주지 않는다."""
    result = {}
    for year in range(FIRST_YEAR, today.year + YEARS_AHEAD + 1):
        holidays = fetch_year(year, key, get)
        before = len(previous.get(str(year), []))
        if not holidays:
            if year > today.year + REQUIRED_YEARS_AHEAD and not before:
                continue
            raise Failure(f"{year}년: 결과가 비었습니다")
        if not MIN_PER_YEAR <= len(holidays) <= MAX_PER_YEAR:
            raise Failure(f"{year}년: 건수({len(holidays)})가 범위를 벗어났습니다")
        days = {h["date"][5:] for h in holidays}
        missing = [d for d in FIXED_DAYS if d not in days]
        if missing:
            raise Failure(f"{year}년: 고정 공휴일이 없습니다 ({', '.join(missing)})")
        if before - len(holidays) > MAX_SHRINK:
            raise Failure(f"{year}년: 건수가 {before}에서 {len(holidays)}로 줄었습니다")
        result[str(year)] = holidays
    return result


def read_json(path, what):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Failure(f"{what} 을 읽지 못했습니다") from None


def read_cache(root):
    path = root / CACHE
    return read_json(path, CACHE)["years"] if path.exists() else {}


def apply_overrides(years, overrides):
    if not isinstance(overrides, dict) or set(overrides) - {"add", "remove"}:
        raise Failure(f"{OVERRIDES} 에는 add 와 remove 만 씁니다")
    holidays = [h for year in sorted(years) for h in years[year]]

    for rule in overrides.get("remove", []):
        if not isinstance(rule, dict) or not isinstance(rule.get("date"), str) or set(rule) - {"date", "name"}:
            raise Failure(f"{OVERRIDES} remove: date 와 선택 항목 name 만 씁니다")
        kept = [
            h for h in holidays
            if not (h["date"] == rule["date"] and rule.get("name") in (None, h["name"]))
        ]
        if len(kept) == len(holidays):
            print(f"주의: remove {rule['date'] if re.fullmatch(r'[0-9-]{10}', rule['date']) else '?'} 에 맞는 항목이 없습니다")
        holidays = kept

    for entry in overrides.get("add", []):
        if (
            not isinstance(entry, dict)
            or set(entry) - {"date", "name", "onlyIfMissing"}
            or not isinstance(entry.get("onlyIfMissing", False), bool)
        ):
            raise Failure(f"{OVERRIDES} add: date, name 과 선택 항목 onlyIfMissing 만 씁니다")
        check_entry(entry, f"{OVERRIDES} add")
        if entry.get("onlyIfMissing"):
            # API 에 없는 날만 채운다. 아직 받지 못한 해는 건너뛴다.
            if entry["date"][:4] not in years or any(h["date"] == entry["date"] for h in holidays):
                continue
        elif entry["date"][:4] not in years:
            raise Failure(f"{OVERRIDES} add: 받아 둔 해 밖의 날짜입니다")
        holidays.append(entry)
    return unique_sorted(holidays)


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def write_if_changed(path, text):
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def render(root, years):
    holidays = apply_overrides(years, read_json(root / OVERRIDES, OVERRIDES))
    days = {h["date"] for h in holidays}
    for year in sorted(years):
        if int(year) >= CONSTITUTION_DAY_FROM and f"{year}-07-17" not in days:
            raise Failure(f"{year}년: 제헌절이 없습니다. {OVERRIDES} 에 넣으세요")
    return dump({
        "version": 1,
        "country": "KR",
        "years": sorted(int(y) for y in years),
        "holidays": holidays,
    })


def build(root):
    years = read_cache(root)
    if not years:
        read_json(root / OVERRIDES, OVERRIDES)
        print("받아 둔 API 데이터가 없어 게시 파일을 만들지 않습니다")
        return
    changed = write_if_changed(root / OUTPUT, render(root, years))
    print("게시 파일을 바꿨습니다" if changed else "게시 파일은 그대로입니다")


def collect(root, key, today, get):
    """'ok' 나 'skipped-no-key' 를 돌려준다. 실패는 Failure 이고 파일은 바뀌지 않는다."""
    if not key.strip():
        print(f"건너뜀: 환경 변수 {KEY_ENV} 가 없어 API 를 부르지 않았습니다")
        return "skipped-no-key"
    years = fetch_all(normalize_key(key), today, get, read_cache(root))
    # 두 파일의 내용을 모두 만든 뒤에 쓴다. 보정 파일이 틀리면 아무것도 바꾸지 않는다.
    output = render(root, years)
    write_if_changed(root / CACHE, dump({"years": years}))
    changed = write_if_changed(root / OUTPUT, output)
    print(f"확인 완료: {', '.join(sorted(years))}년. 게시 파일 " + ("바뀜" if changed else "그대로"))
    return "ok"


def record(root, result, now):
    path = root / RECORD
    if path.exists():
        try:
            last = datetime.fromisoformat(read_json(path, RECORD)["checkedAt"])
            if now - last < RECORD_INTERVAL:
                print("확인 기록은 일주일이 지나지 않아 그대로 둡니다")
                return False
        except (Failure, KeyError, TypeError, ValueError):
            pass
    value = {"checkedAt": now.isoformat(timespec="seconds"), "result": result}
    output = root / OUTPUT
    if output.exists():
        data = read_json(output, OUTPUT)
        value["years"] = data["years"]
        value["holidayCount"] = len(data["holidays"])
        value["sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
    write_if_changed(path, dump(value))
    print("확인 기록을 새로 썼습니다")
    return True


def report(line):
    """Actions 실행 요약에도 남긴다."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(line + "\n")


def set_output(name, value):
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as file:
            file.write(f"{name}={value}\n")


def main(argv=None, root=None, get=http_get, now=None):
    parser = argparse.ArgumentParser(prog="holidays.collect")
    parser.add_argument("command", choices=["build", "collect", "record"])
    parser.add_argument("--result", choices=["ok", "skipped-no-key", "failed"], default="failed")
    args = parser.parse_args(argv)
    root = Path(root) if root else Path(__file__).resolve().parent.parent
    now = now or datetime.now(timezone.utc)
    try:
        if args.command == "build":
            build(root)
        elif args.command == "record":
            record(root, args.result, now)
        else:
            result = collect(root, os.environ.get(KEY_ENV, ""), now.astimezone(KST).date(), get)
            set_output("result", result)
            report(f"공휴일 수집: {result}")
    except Exception as error:
        # 직접 만든 Failure 만 메시지를 보인다. 다른 예외의 메시지와 traceback 은 내보내지 않는다.
        message = str(error) if isinstance(error, Failure) else f"예상하지 못한 오류 ({type(error).__name__})"
        print(f"실패: {message}", file=sys.stderr)
        report(f"공휴일 {args.command} 실패: {message}")
        if args.command == "collect":
            set_output("result", "failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
