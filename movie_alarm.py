#!/usr/bin/env python3
"""
🎬 영화 예매 오픈 알리미 (CGV · 메가박스 → ntfy 푸시 알림)

watchlist.yml 에 적어 둔 조건으로 CGV/메가박스 상영시간표를 확인하고,
새 회차나 신작 예매가 열리면 휴대폰 ntfy 앱으로 알림을 보냅니다.

사용법
  python movie_alarm.py                 한 번 확인 (GitHub Actions 가 5분마다 실행)
  python movie_alarm.py --loop 120      PC에서 120초마다 계속 확인
  python movie_alarm.py --test-notify   휴대폰으로 테스트 알림 보내기
  python movie_alarm.py --status        지금 감시 중인 항목 현황을 알림으로 받기
  python movie_alarm.py --dry-run       알림·저장 없이 결과만 화면에 출력
  python movie_alarm.py --find-theater CGV 용산    극장 이름 찾기
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

KST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "watchlist.yml"
STATE_PATH = BASE_DIR / "state.json"
TOPIC_FILE = BASE_DIR / "ntfy_topic.txt"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
REQUEST_GAP_SEC = 0.3          # 요청 사이 간격 (사이트에 부담 주지 않도록)
ERROR_NOTIFY_EVERY_HOURS = 12  # 같은 사이트 오류 알림은 이 간격으로만
NTFY_MAX_BYTES = 3800          # ntfy 메시지 한도(4KB)보다 조금 작게
WEEKDAYS = "월화수목금토일"

CHAIN_NAMES = {"cgv": "CGV", "megabox": "메가박스"}
CHAIN_ALIASES = {
    "cgv": "cgv", "씨지브이": "cgv",
    "메가박스": "megabox", "megabox": "megabox", "메박": "megabox",
}

# 특별관 키워드 동의어. 한 묶음 안의 어떤 말로 적어도 같은 뜻으로 찾습니다.
SCREEN_ALIASES = [
    ["imax", "아이맥스"],
    ["4dx", "포디엑스"],
    ["ultra4dx", "울트라4dx"],
    ["screenx", "스크린엑스", "스크린x"],
    ["dolbycinema", "돌비시네마", "dbc"],
    ["dolby", "돌비"],
    ["dolbyatmos", "돌비애트모스", "atmos", "애트모스"],
    ["mx4d", "엠엑스포디"],
    ["recliner", "리클라이너", "rcl"],
    ["boutique", "부티크", "tbs"],
    ["tempur", "템퍼", "템퍼시네마"],
    ["goldclass", "골드클래스"],
    ["premium", "프리미엄", "프리미엄관"],
    ["lumineon", "루미네온", "led"],
    ["laser", "레이저"],
    ["cinedechef", "씨네드쉐프"],
]

_STRIP_RE = re.compile(r"[\s\-‐‑–—_:;·・.,!?'\"`()\[\]{}<>|/\\~&#+*]+")


def now_kst() -> datetime:
    return datetime.now(KST)


def norm(text) -> str:
    """비교용 정규화: 전각→반각, 소문자, 공백·기호 제거."""
    s = unicodedata.normalize("NFKC", html.unescape(str(text or ""))).lower()
    return _STRIP_RE.sub("", s)


def expand_screen_keyword(keyword: str) -> set[str]:
    n = norm(keyword)
    for group in SCREEN_ALIASES:
        if n in group:
            return set(group)
    return {n}


def hhmm(raw) -> str:
    s = str(raw or "").strip()
    if ":" in s or len(s) != 4:
        return s
    return f"{s[:2]}:{s[2:]}"


def pretty_date(yyyymmdd: str) -> str:
    try:
        d = datetime.strptime(yyyymmdd, "%Y%m%d")
    except ValueError:
        return yyyymmdd
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def as_list(value) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value if v not in (None, "")]
    return [value]


def short_hash(obj) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


# ──────────────────────────────────────────────────────────────
# HTTP
# ──────────────────────────────────────────────────────────────

class ApiError(Exception):
    """사이트 응답이 이상하거나 접속에 실패함."""


class SiteBlocked(ApiError):
    """사이트가 요청을 막은 것으로 보임 (403, 차단 페이지 등)."""


class Http:
    def __init__(self, timeout: int = 15):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.6,en;q=0.4",
        })
        self.timeout = timeout
        self._last = 0.0

    def _wait(self):
        gap = time.monotonic() - self._last
        if gap < REQUEST_GAP_SEC:
            time.sleep(REQUEST_GAP_SEC - gap)
        self._last = time.monotonic()

    def request_json(self, method: str, url: str, *, params=None, body=None, headers=None):
        last_err = None
        for attempt in range(2):
            self._wait()
            try:
                resp = self.session.request(
                    method, url, params=params, json=body, headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                last_err = ApiError(f"접속 실패: {type(e).__name__}")
                time.sleep(2)
                continue
            if resp.status_code in (401, 403, 429):
                raise SiteBlocked(f"HTTP {resp.status_code} (접속이 막혔어요)")
            if resp.status_code >= 500:
                last_err = ApiError(f"HTTP {resp.status_code} (사이트 오류)")
                time.sleep(2)
                continue
            if resp.status_code != 200:
                raise ApiError(f"HTTP {resp.status_code}")
            text = resp.content.decode("utf-8-sig", errors="replace")
            try:
                return json.loads(text)
            except ValueError:
                # 보안 확인 페이지 같은 HTML 이 오면 차단으로 봅니다.
                raise SiteBlocked("JSON 대신 웹페이지가 왔어요 (보안 확인/차단 가능성)")
        raise last_err or ApiError("알 수 없는 오류")


# ──────────────────────────────────────────────────────────────
# 데이터 구조
# ──────────────────────────────────────────────────────────────

@dataclass
class Show:
    key: str            # chain|theater|YYYYMMDD|...  (3번째 칸이 날짜)
    chain: str
    theater_code: str
    theater_name: str
    date: str
    start: str
    end: str
    movie: str
    screen: str
    fmt: str
    seats_left: int | None
    movie_hay: str = ""
    screen_hay: str = ""


@dataclass
class Movie:
    chain: str
    code: str
    name: str
    bookable: bool = True
    open_date: str = ""


def _int_or_none(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


# ──────────────────────────────────────────────────────────────
# CGV  (cgv.co.kr 웹 예매 페이지가 쓰는 공개 조회 경로)
# ──────────────────────────────────────────────────────────────

class CGV:
    chain = "cgv"
    BASE = "https://cgv.co.kr/api/v1"
    CO_CD = "A420"
    BOOK_URL = "https://cgv.co.kr/cnm/movieBook/cinema"

    def __init__(self, http: Http):
        self.http = http
        self._theaters = None
        self._movies = None
        self._shows: dict[tuple, list[Show]] = {}
        self._dates: dict[tuple, list[str]] = {}

    def _get(self, path: str, **params):
        data = self.http.request_json(
            "GET", self.BASE + path,
            params={"coCd": self.CO_CD, **params},
            headers={"Accept": "application/json", "Referer": self.BOOK_URL},
        )
        if not isinstance(data, dict) or data.get("statusCode") != 0:
            msg = data.get("statusMessage") if isinstance(data, dict) else ""
            raise ApiError(f"CGV 응답 오류 {msg or ''}".strip())
        return data.get("data")

    def booking_url(self, theater_code: str | None = None) -> str:
        return self.BOOK_URL

    def theaters(self) -> list[tuple[str, str]]:
        if self._theaters is None:
            data = self._get("/content/site/searchAllRegionAndSite") or {}
            seen, out = set(), []
            for s in data.get("siteInfo") or []:
                code, name = s.get("siteNo"), s.get("siteNm")
                if code and name and code not in seen:
                    seen.add(code)
                    out.append((code, name))
            if not out:
                raise ApiError("CGV 극장 목록이 비어 있어요")
            self._theaters = out
        return self._theaters

    def theater_dates(self, site: str, movie_code: str | None = None) -> list[str]:
        k = (site, movie_code)
        if k not in self._dates:
            if movie_code:
                rows = self._get("/booking/searchSiteScnscYmdListByMov", siteNo=site, movNo=movie_code)
            else:
                rows = self._get("/booking/searchSiteScnscYmdListBySite", siteNo=site)
            self._dates[k] = sorted({r["scnYmd"] for r in rows or [] if r.get("scnYmd")})
        return self._dates[k]

    def shows(self, site: str, date: str) -> list[Show]:
        k = (site, date)
        if k not in self._shows:
            rows = self._get("/booking/searchMovScnInfo", siteNo=site, scnYmd=date, rtctlScopCd="08")
            self._shows[k] = [self._to_show(r) for r in rows or [] if r.get("scnYmd")]
        return self._shows[k]

    @staticmethod
    def _to_show(r: dict) -> Show:
        site, date = r.get("siteNo", ""), r.get("scnYmd", "")
        movie = html.unescape(r.get("movNm") or r.get("prodNm") or "")
        screen = html.unescape(r.get("expoScnsNm") or r.get("scnsNm") or "")
        fmt = r.get("movkndDsplNm") or ""
        return Show(
            key=f"cgv|{site}|{date}|{r.get('scnsNo', '')}|{r.get('scnsrtTm', '')}|{r.get('movNo', '')}",
            chain="cgv",
            theater_code=site,
            theater_name=(r.get("siteNm") or "").replace("CGV ", ""),
            date=date,
            start=hhmm(r.get("scnsrtTm")),
            end=hhmm(r.get("scnendTm")),
            movie=movie,
            screen=screen,
            fmt=fmt,
            seats_left=_int_or_none(r.get("frSeatCnt")),
            movie_hay=norm(f"{r.get('movNm', '')} {r.get('prodNm', '')}"),
            screen_hay=norm(" ".join(str(r.get(x) or "") for x in (
                "scnsNm", "expoScnsNm", "movkndDsplNm", "tcscnsGradNm", "sascnsGradNm", "prodNm"))),
        )

    def movies(self) -> list[Movie]:
        """지금 예매할 수 있는 영화 목록 (예매 페이지 영화 목록)."""
        if self._movies is None:
            rows = self._get("/booking/searchAtktTopPostrList", movNm="", div="", attrCd="")
            self._movies = [
                Movie("cgv", r["movNo"], html.unescape(r.get("movNm") or ""))
                for r in rows or [] if r.get("movNo")
            ]
        return self._movies

    def movie_dates(self, movie_code: str) -> list[str]:
        rows = self._get("/content/cgvct/searchMovScnYmdList", movNo=movie_code)
        return sorted({r["scnYmd"] for r in rows or [] if r.get("scnYmd")})


# ──────────────────────────────────────────────────────────────
# 메가박스  (megabox.co.kr 웹 예매 페이지가 쓰는 공개 조회 경로)
# ──────────────────────────────────────────────────────────────

class Megabox:
    chain = "megabox"
    BASE = "https://www.megabox.co.kr"
    BOOK_URL = "https://www.megabox.co.kr/booking/timetable"

    def __init__(self, http: Http):
        self.http = http
        self._theaters = None
        self._movies = None
        self._shows: dict[tuple, list[Show]] = {}
        self._dates: dict[str, list[str]] = {}

    def _post(self, path: str, body: dict, need: str) -> dict:
        data = self.http.request_json(
            "POST", self.BASE + path, body=body,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.BASE,
                "Referer": self.BOOK_URL,
            },
        )
        if not isinstance(data, dict) or need not in data:
            raise ApiError("메가박스 응답 형식이 바뀌었어요")
        return data

    def booking_url(self, theater_code: str | None = None) -> str:
        if theater_code:
            return f"{self.BASE}/theater/time?brchNo={theater_code}"
        return self.BOOK_URL

    def _bokd(self, play_de: str, brch: str | None = None) -> dict:
        body = {
            "arrMovieNo": "", "playDe": play_de,
            "brchNoListCnt": 1 if brch else 0, "brchNo1": brch or "",
            "areaCd1": "", "spclbYn1": "N" if brch else "", "theabKindCd1": "",
            "brchAll": "", "brchSpcl": "",
            "movieNo1": "", "movieNo2": "", "movieNo3": "", "sellChnlCd": "",
        }
        return self._post("/on/oh/ohb/SimpleBooking/selectBokdList.do", body, need="movieFormDeList")

    def theaters(self) -> list[tuple[str, str]]:
        if self._theaters is None:
            data = self._bokd(now_kst().strftime("%Y%m%d"))
            seen, out = set(), []
            for b in data.get("areaBrchList") or []:
                code, name = b.get("brchNo"), html.unescape(b.get("brchNm") or "")
                if code and name and code not in seen:
                    seen.add(code)
                    out.append((code, name))
            if not out:
                raise ApiError("메가박스 극장 목록이 비어 있어요")
            self._theaters = out
        return self._theaters

    def theater_dates(self, brch: str, movie_code: str | None = None) -> list[str]:
        if brch not in self._dates:
            today = now_kst().strftime("%Y%m%d")
            data = self._bokd(today, brch)
            self._dates[brch] = sorted({
                d["playDe"] for d in data.get("movieFormDeList") or []
                if d.get("playDe") and d.get("formAt") == "Y"
            })
            # 오늘 회차는 이미 받았으니 저장해 둡니다.
            self._shows[(brch, today)] = [self._to_show(r) for r in data.get("movieFormList") or []
                                          if r.get("playSchdlNo")]
        return self._dates[brch]

    def shows(self, brch: str, date: str) -> list[Show]:
        k = (brch, date)
        if k not in self._shows:
            data = self._bokd(date, brch)
            self._shows[k] = [self._to_show(r) for r in data.get("movieFormList") or []
                              if r.get("playSchdlNo")]
        return self._shows[k]

    @staticmethod
    def _to_show(r: dict) -> Show:
        brch, date = r.get("brchNo", ""), r.get("playDe", "")
        movie = html.unescape(r.get("movieNm") or "")
        screen = html.unescape(r.get("theabExpoNm") or "")
        fmt = html.unescape(r.get("playKindNm") or "")
        return Show(
            key=f"megabox|{brch}|{date}|{r.get('playSchdlNo', '')}|{r.get('movieNo', '')}",
            chain="megabox",
            theater_code=brch,
            theater_name=html.unescape(r.get("brchNm") or ""),
            date=date,
            start=hhmm(r.get("playStartTime")),
            end=hhmm(r.get("playEndTime")),
            movie=movie,
            screen=screen,
            fmt=fmt,
            seats_left=_int_or_none(r.get("restSeatCnt")),
            movie_hay=norm(f"{r.get('movieNm', '')} {r.get('rpstMovieNm', '')}"),
            screen_hay=norm(" ".join(str(r.get(x) or "") for x in (
                "theabExpoNm", "theabEngNm", "theabKindCd", "playKindNm"))),
        )

    def movies(self) -> list[Movie]:
        """상영중 + 개봉예정 영화. 예매 가능 여부는 schdlYn(상영 일정 있음)으로 판단."""
        if self._movies is None:
            body = {
                "currentPage": "1", "recordCountPerPage": "500", "pageType": "rfilmDe",
                "ibxMovieNmSearch": "", "onairYn": "", "specialType": "", "specialYn": "N",
            }
            data = self._post("/on/oh/oha/Movie/selectMovieList.do", body, need="movieList")
            self._movies = [
                Movie("megabox", r["movieNo"], html.unescape(r.get("movieNm") or ""),
                      bookable=(r.get("schdlYn") == "Y"), open_date=r.get("rfilmDe") or "")
                for r in data.get("movieList") or [] if r.get("movieNo")
            ]
        return self._movies


# ──────────────────────────────────────────────────────────────
# 설정 (watchlist.yml)
# ──────────────────────────────────────────────────────────────

class ConfigError(Exception):
    pass


def _pick(d: dict, *names, default=None):
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return default


def parse_date(value, label: str) -> str:
    """'2026-12-21', '12/21', '12월 21일', 20261221 → 'YYYYMMDD'"""
    if value in (None, ""):
        return ""
    s = str(value).strip()
    m = re.fullmatch(r"(\d{4})[-./년\s]*(\d{1,2})[-./월\s]*(\d{1,2})\s*일?", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.fullmatch(r"(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?", s)
        if not m:
            raise ConfigError(f"{label} '{s}' 을(를) 날짜로 못 읽겠어요. 2026-12-21 처럼 적어 주세요.")
        today = now_kst()
        mo, d = int(m.group(1)), int(m.group(2))
        y = today.year
        try:
            if datetime(y, mo, d, tzinfo=KST) < today - timedelta(days=60):
                y += 1
        except ValueError:
            pass
    try:
        return datetime(y, mo, d).strftime("%Y%m%d")
    except ValueError:
        raise ConfigError(f"{label} '{s}' 은(는) 없는 날짜예요.")


def parse_chain(text) -> str:
    c = CHAIN_ALIASES.get(norm(text))
    if not c:
        raise ConfigError(f"체인 '{text}' 을(를) 모르겠어요. CGV 또는 메가박스 로 적어 주세요.")
    return c


def split_chain_prefix(theater: str) -> tuple[str | None, str]:
    """'CGV 용산아이파크몰' → ('cgv', '용산아이파크몰')"""
    t = str(theater).strip()
    for prefix in sorted(CHAIN_ALIASES, key=len, reverse=True):
        if t.lower().startswith(prefix):
            rest = t[len(prefix):].strip()
            if rest:
                return CHAIN_ALIASES[prefix], rest
    return None, t


@dataclass
class TheaterRule:
    rule_id: str
    name: str
    chain: str
    theater_query: str
    movies: list[str]
    screens: list[str]
    excludes: list[str]
    new_dates_only: bool
    priority: int
    date_from: str = ""     # YYYYMMDD, 이 날짜부터 상영분만
    date_to: str = ""       # YYYYMMDD, 이 날짜까지 상영분만
    theater_code: str = ""
    theater_name: str = ""

    def matches(self, s: Show) -> bool:
        if self.movies and not any(norm(m) in s.movie_hay for m in self.movies):
            return False
        if self.screens:
            ok = False
            for kw in self.screens:
                if any(a in s.screen_hay for a in expand_screen_keyword(kw)):
                    ok = True
                    break
            if not ok:
                return False
        if self.excludes:
            hay = s.movie_hay + s.screen_hay
            if any(norm(x) in hay for x in self.excludes):
                return False
        return True


@dataclass
class MovieRule:
    rule_id: str
    name: str
    keyword: str
    chains: list[str]
    excludes: list[str]
    priority: int

    def matches(self, m: Movie) -> bool:
        h = norm(m.name)
        if norm(self.keyword) not in h:
            return False
        return not any(norm(x) in h for x in self.excludes)


@dataclass
class Config:
    theater_rules: list[TheaterRule] = field(default_factory=list)
    movie_rules: list[MovieRule] = field(default_factory=list)
    max_days: int = 31


def load_config(path: Path = CONFIG_PATH) -> Config:
    if not path.exists():
        raise ConfigError(f"설정 파일이 없어요: {path.name}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" ({mark.line + 1}번째 줄 근처)" if mark else ""
        raise ConfigError(f"watchlist.yml 형식 오류{where}. 들여쓰기(스페이스 2칸)와 '-' 위치를 확인해 주세요.")
    if not isinstance(raw, dict):
        raise ConfigError("watchlist.yml 내용이 비어 있거나 형식이 달라요.")

    cfg = Config()
    settings = _pick(raw, "설정", "settings", default={}) or {}
    cfg.max_days = int(_pick(settings, "최대_날짜", "max_days", default=31))

    for i, item in enumerate(as_list(_pick(raw, "신작_예매오픈", "new_movies", default=[])), 1):
        if isinstance(item, str):
            item = {"영화": item}
        if not isinstance(item, dict):
            raise ConfigError(f"신작_예매오픈 {i}번째 항목 형식이 달라요.")
        kw = _pick(item, "영화", "movie")
        if not kw:
            raise ConfigError(f"신작_예매오픈 {i}번째 항목에 '영화:' 가 없어요.")
        chains = [parse_chain(c) for c in as_list(_pick(item, "체인", "chain"))] or ["cgv", "megabox"]
        excludes = [str(x) for x in as_list(_pick(item, "제외", "exclude"))]
        body = {"t": "movie", "k": norm(kw), "c": sorted(chains), "x": sorted(norm(x) for x in excludes)}
        cfg.movie_rules.append(MovieRule(
            rule_id="m-" + short_hash(body),
            name=str(_pick(item, "이름", "name", default=kw)),
            keyword=str(kw),
            chains=chains,
            excludes=excludes,
            priority=int(_pick(item, "중요도", "priority", default=5)),
        ))

    for i, item in enumerate(as_list(_pick(raw, "극장_감시", "theaters", default=[])), 1):
        if not isinstance(item, dict):
            raise ConfigError(f"극장_감시 {i}번째 항목 형식이 달라요.")
        theaters = as_list(_pick(item, "극장", "theater"))
        if not theaters:
            raise ConfigError(f"극장_감시 {i}번째 항목에 '극장:' 이 없어요.")
        default_chain = _pick(item, "체인", "chain")
        movies = [str(x) for x in as_list(_pick(item, "영화", "movie"))]
        screens = [str(x) for x in as_list(_pick(item, "특별관", "screen"))]
        excludes = [str(x) for x in as_list(_pick(item, "제외", "exclude"))]
        new_dates_only = bool(_pick(item, "새날짜만", "new_dates_only", default=False))
        date_from = parse_date(_pick(item, "시작_날짜", "date_from"), f"극장_감시 {i}번째 항목의 시작_날짜")
        date_to = parse_date(_pick(item, "끝_날짜", "date_to"), f"극장_감시 {i}번째 항목의 끝_날짜")
        default_prio = 5 if (screens or movies) else 3
        priority = int(_pick(item, "중요도", "priority", default=default_prio))
        for t in theaters:
            chain, tname = split_chain_prefix(t)
            if chain is None:
                if not default_chain:
                    raise ConfigError(
                        f"극장_감시 {i}번째 항목 '{t}': 체인을 알 수 없어요. "
                        f"'체인: CGV' 를 넣거나 극장 앞에 'CGV '/'메가박스 ' 를 붙여 주세요.")
                chain = parse_chain(default_chain)
            label = _pick(item, "이름", "name")
            if not label:
                bits = [f"{CHAIN_NAMES[chain]} {tname}"] + screens + movies
                label = " ".join(bits)
            elif len(theaters) > 1:
                label = f"{label} ({tname})"
            body = {"t": "theater", "c": chain, "th": norm(tname),
                    "m": sorted(norm(x) for x in movies), "s": sorted(norm(x) for x in screens),
                    "x": sorted(norm(x) for x in excludes), "nd": new_dates_only,
                    "df": date_from, "dt": date_to}
            cfg.theater_rules.append(TheaterRule(
                rule_id="t-" + short_hash(body),
                name=str(label),
                chain=chain,
                theater_query=tname,
                movies=movies,
                screens=screens,
                excludes=excludes,
                new_dates_only=new_dates_only,
                priority=priority,
                date_from=date_from,
                date_to=date_to,
            ))

    if not cfg.theater_rules and not cfg.movie_rules:
        raise ConfigError("watchlist.yml 에 감시할 항목이 하나도 없어요.")
    return cfg


def resolve_theater(query: str, theaters: list[tuple[str, str]], chain: str) -> tuple[str, str]:
    q = norm(query)
    exact = [t for t in theaters if norm(t[1]) == q or t[0] == query]
    if len(exact) == 1:
        return exact[0]
    partial = [t for t in theaters if q and q in norm(t[1])]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(t[1] for t in partial[:8])
        raise ConfigError(f"{CHAIN_NAMES[chain]} 에 '{query}' 이(가) 들어간 극장이 여러 개예요: {names}. 정확한 이름으로 적어 주세요.")
    close = difflib.get_close_matches(query, [t[1] for t in theaters], n=5, cutoff=0.3)
    hint = f" 혹시: {', '.join(close)}" if close else ""
    raise ConfigError(f"{CHAIN_NAMES[chain]} 에서 '{query}' 극장을 찾지 못했어요.{hint}")


# ──────────────────────────────────────────────────────────────
# 상태 (state.json) — 이미 알린 회차를 기억합니다
# ──────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                st.setdefault("theater", {})
                st.setdefault("movie", {})
                st.setdefault("errors", {})
                st.setdefault("notices", [])
                return st
        except ValueError:
            pass
    return {"version": 1, "theater": {}, "movie": {}, "errors": {}, "notices": []}


def save_state(state: dict) -> bool:
    text = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    old = STATE_PATH.read_text(encoding="utf-8") if STATE_PATH.exists() else ""
    if text == old:
        return False
    STATE_PATH.write_text(text, encoding="utf-8")
    return True


# ──────────────────────────────────────────────────────────────
# ntfy 알림
# ──────────────────────────────────────────────────────────────

def get_topic() -> str:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic and TOPIC_FILE.exists():
        topic = TOPIC_FILE.read_text(encoding="utf-8-sig").strip()
    return topic


def fit_bytes(text: str, limit: int = NTFY_MAX_BYTES) -> str:
    if len(text.encode("utf-8")) <= limit:
        return text
    out, size = [], 0
    for line in text.split("\n"):
        b = len(line.encode("utf-8")) + 1
        if size + b > limit - 40:
            out.append("… (너무 길어서 생략)")
            break
        out.append(line)
        size += b
    return "\n".join(out)


class Notifier:
    def __init__(self, topic: str, server: str = "https://ntfy.sh", dry_run: bool = False):
        self.topic = topic
        self.server = os.environ.get("NTFY_SERVER", server).rstrip("/")
        self.dry_run = dry_run

    def send(self, title: str, message: str, priority: int = 3, click: str | None = None,
             tags: list[str] | None = None) -> bool:
        message = fit_bytes(message)
        if self.dry_run:
            print(f"\n[알림 미리보기] (중요도 {priority})\n  {title}\n  " + message.replace("\n", "\n  "))
            return True
        payload = {
            "topic": self.topic,
            "title": title,
            "message": message,
            "priority": max(1, min(5, int(priority))),
            "tags": tags or ["movie_camera"],
        }
        if click:
            payload["click"] = click
            payload["actions"] = [{"action": "view", "label": "예매하러 가기", "url": click}]
        for attempt in range(3):
            try:
                r = requests.post(self.server, json=payload, timeout=15)
                if r.ok:
                    return True
                print(f"  ! 알림 전송 실패: HTTP {r.status_code} {r.text[:120]}")
            except requests.RequestException as e:
                print(f"  ! 알림 전송 실패: {type(e).__name__}")
            time.sleep(2 * (attempt + 1))
        return False


# ──────────────────────────────────────────────────────────────
# 메시지 만들기
# ──────────────────────────────────────────────────────────────

def summarize_shows(shows: list[Show]) -> str:
    """날짜 → 영화·상영관 → 시간 목록으로 묶어서 보여줍니다."""
    by_date: dict[str, dict[tuple, list[Show]]] = {}
    for s in sorted(shows, key=lambda x: (x.date, x.start, x.movie)):
        by_date.setdefault(s.date, {}).setdefault((s.movie, s.screen, s.fmt), []).append(s)

    lines = []
    for date, groups in by_date.items():
        if len(groups) > 6:
            titles = []
            for (movie, _, _) in groups:
                if movie not in titles:
                    titles.append(movie)
            count = sum(len(v) for v in groups.values())
            more = f" 외 {len(titles) - 5}편" if len(titles) > 5 else ""
            lines.append(f"📅 {pretty_date(date)} 영화 {len(titles)}편 · {count}회차")
            lines.append(f"   {', '.join(titles[:5])}{more}")
            continue
        for (movie, screen, fmt), items in groups.items():
            kind = f" [{fmt}]" if fmt and fmt not in ("2D",) and norm(fmt) not in norm(screen) else ""
            lines.append(f"📅 {pretty_date(date)} {movie}")
            lines.append(f"   {screen}{kind}")
            times = ", ".join(x.start for x in items[:12])
            if len(items) > 12:
                times += f" 외 {len(items) - 12}회"
            lines.append(f"   🕐 {times}")
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────
# 확인 로직
# ──────────────────────────────────────────────────────────────

class Checker:
    def __init__(self, cfg: Config, state: dict, notifier: Notifier, clients: dict | None = None):
        self.cfg = cfg
        self.state = state
        self.notifier = notifier
        http = Http()
        self.clients = clients or {"cgv": CGV(http), "megabox": Megabox(http)}
        self.now = now_kst()
        self.today = self.now.strftime("%Y%m%d")
        self.last_day = (self.now + timedelta(days=cfg.max_days)).strftime("%Y%m%d")
        self.chain_errors: dict[str, str] = {}
        self.chain_ok: set[str] = set()
        self.welcome: list[str] = []
        self.config_problems: list[str] = []

    # ── 극장 감시 ──
    def date_window(self, rule: TheaterRule) -> tuple[str, str]:
        lo = max(self.today, rule.date_from or self.today)
        hi = self.last_day
        if rule.date_from:
            start = datetime.strptime(rule.date_from, "%Y%m%d").replace(tzinfo=KST)
            hi = max(hi, (start + timedelta(days=self.cfg.max_days)).strftime("%Y%m%d"))
        if rule.date_to:
            hi = min(hi, rule.date_to)
        return lo, hi

    def collect(self, rule: TheaterRule) -> list[Show]:
        client = self.clients[rule.chain]
        if not rule.theater_code:
            code, name = resolve_theater(rule.theater_query, client.theaters(), rule.chain)
            rule.theater_code, rule.theater_name = code, name

        if rule.chain == "cgv" and rule.movies:
            # 영화가 정해져 있으면 그 영화가 걸린 날짜만 확인 (요청 수 절약)
            codes = [m.code for m in client.movies()
                     if any(norm(k) in norm(m.name) for k in rule.movies)]
            dates = set()
            for code in codes:
                dates.update(client.theater_dates(rule.theater_code, code))
        else:
            dates = set(client.theater_dates(rule.theater_code))

        lo, hi = self.date_window(rule)
        dates = sorted(d for d in dates if lo <= d <= hi)
        shows = []
        for d in dates:
            shows.extend(s for s in client.shows(rule.theater_code, d) if rule.matches(s))
        return shows

    def check_theater_rule(self, rule: TheaterRule):
        try:
            shows = self.collect(rule)
        except ConfigError as e:
            self.config_problems.append(str(e))
            print(f"  ! [{rule.name}] {e}")
            return
        except ApiError as e:
            self.chain_errors.setdefault(rule.chain, str(e))
            print(f"  ! [{rule.name}] {CHAIN_NAMES[rule.chain]} 조회 실패: {e}")
            return
        self.chain_ok.add(rule.chain)

        current = {s.key: s for s in shows}
        rs = self.state["theater"].get(rule.rule_id)
        print(f"  · {rule.name}: 조건에 맞는 회차 {len(current)}개")

        if rs is None:
            self.state["theater"][rule.rule_id] = {
                "name": rule.name, "since": self.now.isoformat(timespec="minutes"),
                "seen": sorted(current),
            }
            n_dates = len({s.date for s in shows})
            status = f"지금 {n_dates}일치 {len(current)}회차 열려 있음" if current else "아직 열린 회차 없음"
            if rule.date_from or rule.date_to:
                status += f" ({pretty_date(rule.date_from) if rule.date_from else ''}~{pretty_date(rule.date_to) if rule.date_to else ''} 상영분)"
            self.welcome.append(f"• {rule.name} — {status}")
            return

        seen = set(rs.get("seen", []))
        new = [s for k, s in current.items() if k not in seen]
        if rule.new_dates_only:
            seen_dates = {k.split("|")[2] for k in seen}
            new = [s for s in new if s.date not in seen_dates]

        sent = True
        if new:
            client = self.clients[rule.chain]
            dates = sorted({s.date for s in new})
            if rule.new_dates_only:
                title = f"🗓️ {rule.name}: {', '.join(pretty_date(d) for d in dates[:4])} 시간표 오픈"
            else:
                title = f"🎬 {rule.name}: 새 회차 {len(new)}개 오픈!"
            body = f"{CHAIN_NAMES[rule.chain]} {rule.theater_name or rule.theater_query}\n" + summarize_shows(new)
            sent = self.notifier.send(title, body, priority=rule.priority,
                                      click=client.booking_url(rule.theater_code))
            print(f"    → 새 회차 {len(new)}개 알림 {'보냄' if sent else '실패(다음에 다시 시도)'}")

        if sent:
            seen |= set(current)
            rs["seen"] = sorted(k for k in seen if k.split("|")[2] >= self.today)
            rs["name"] = rule.name

    # ── 신작 예매 오픈 ──
    def check_movie_rule(self, rule: MovieRule):
        for chain in rule.chains:
            client = self.clients[chain]
            try:
                found = [m for m in client.movies() if m.bookable and rule.matches(m)]
            except ApiError as e:
                self.chain_errors.setdefault(chain, str(e))
                print(f"  ! [{rule.name}] {CHAIN_NAMES[chain]} 조회 실패: {e}")
                continue
            self.chain_ok.add(chain)
            sid = f"{rule.rule_id}|{chain}"
            rs = self.state["movie"].get(sid)
            print(f"  · '{rule.keyword}' ({CHAIN_NAMES[chain]}): 예매 가능 {len(found)}편")

            if rs is None:
                self.state["movie"][sid] = {"name": rule.name, "seen": sorted(m.code for m in found),
                                            "since": self.now.isoformat(timespec="minutes")}
                if found:
                    titles = ", ".join(m.name for m in found[:3])
                    self.welcome.append(f"• '{rule.keyword}' {CHAIN_NAMES[chain]} — 이미 예매 중 ({titles})")
                else:
                    self.welcome.append(f"• '{rule.keyword}' {CHAIN_NAMES[chain]} — 예매 열리면 알림")
                continue

            seen = set(rs.get("seen", []))
            new = [m for m in found if m.code not in seen]
            if not new:
                continue
            lines = []
            for m in new:
                extra = ""
                if chain == "cgv":
                    try:
                        days = client.movie_dates(m.code)
                        if days:
                            extra = f" — {pretty_date(days[0])}~{pretty_date(days[-1])} 회차 오픈"
                    except ApiError:
                        pass
                elif m.open_date:
                    extra = f" — 개봉 {m.open_date}"
                lines.append(f"🎟️ {m.name}{extra}")
            title = f"🚨 {CHAIN_NAMES[chain]} '{rule.name}' 예매 오픈!"
            sent = self.notifier.send(title, "\n".join(lines), priority=rule.priority,
                                      click=client.booking_url(), tags=["rotating_light", "movie_camera"])
            print(f"    → 예매 오픈 알림 {'보냄' if sent else '실패(다음에 다시 시도)'}")
            if sent:
                rs["seen"] = sorted(seen | {m.code for m in new})

    # ── 마무리 알림 ──
    def report_problems(self):
        # 사이트 접속 오류: 같은 사이트는 12시간에 한 번만 알림
        errs = self.state["errors"]
        for chain, msg in self.chain_errors.items():
            if chain in self.chain_ok:
                continue
            info = errs.setdefault(chain, {})
            info["fail_count"] = info.get("fail_count", 0) + 1
            if info["fail_count"] < 3:   # 일시적인 오류는 넘어가고, 3번 연속 실패하면 알림
                continue
            last = info.get("notified_at")
            due = True
            if last:
                try:
                    due = self.now - datetime.fromisoformat(last) >= timedelta(hours=ERROR_NOTIFY_EVERY_HOURS)
                except ValueError:
                    pass
            if due:
                hint = ""
                if looks_blocked(msg):
                    hint = ("\nGitHub 서버(해외)에서의 접속이 막힌 것 같아요. "
                            "PC에서 run_pc.bat 으로 돌리면 해결돼요 (설명서 참고).")
                ok = self.notifier.send(f"⚠️ {CHAIN_NAMES[chain]} 조회가 안 돼요",
                                        f"오류: {msg}{hint}\n(같은 오류는 {ERROR_NOTIFY_EVERY_HOURS}시간에 한 번만 알려요)",
                                        priority=3, tags=["warning"])
                if ok:
                    info["notified_at"] = self.now.isoformat(timespec="minutes")
                    info["message"] = msg
        for chain in self.chain_ok:
            errs.pop(chain, None)

        # 설정 오류: 같은 내용은 한 번만 알림
        notices = set(self.state.get("notices", []))
        fresh = [p for p in self.config_problems if short_hash(p) not in notices]
        if fresh:
            if self.notifier.send("⚙️ 설정을 확인해 주세요", "\n".join(f"• {p}" for p in fresh),
                                  priority=3, tags=["gear"]):
                notices |= {short_hash(p) for p in fresh}
        self.state["notices"] = sorted(notices)[-50:]

        if self.welcome:
            self.notifier.send("✅ 영화 예매 알리미가 감시를 시작했어요",
                               "\n".join(self.welcome) + "\n\n새 회차나 예매가 열리면 바로 알려드릴게요.",
                               priority=2, tags=["white_check_mark"])

    def drop_removed_rules(self):
        live_t = {r.rule_id for r in self.cfg.theater_rules}
        live_m = {f"{r.rule_id}|{c}" for r in self.cfg.movie_rules for c in r.chains}
        for k in [k for k in self.state["theater"] if k not in live_t]:
            del self.state["theater"][k]
        for k in [k for k in self.state["movie"] if k not in live_m]:
            del self.state["movie"][k]

    def keepalive(self):
        # GitHub 은 60일 동안 저장소 변화가 없으면 예약 실행을 멈춰요. 1주일마다 기록을 남깁니다.
        last = self.state.get("keepalive", "")
        if not last or last < (self.now - timedelta(days=7)).strftime("%Y-%m-%d"):
            self.state["keepalive"] = self.now.strftime("%Y-%m-%d")

    def run(self):
        print(f"[{self.now:%Y-%m-%d %H:%M}] 확인 시작 — 극장 {len(self.cfg.theater_rules)}개, "
              f"신작 {len(self.cfg.movie_rules)}개")
        for rule in self.cfg.theater_rules:
            self.check_theater_rule(rule)
        for rule in self.cfg.movie_rules:
            self.check_movie_rule(rule)
        self.drop_removed_rules()
        self.report_problems()
        self.keepalive()


def looks_blocked(msg: str) -> bool:
    return any(x in msg for x in ("403", "401", "429", "막혔", "차단", "보안"))


# ──────────────────────────────────────────────────────────────
# 실행 모드
# ──────────────────────────────────────────────────────────────

def cmd_status(cfg: Config, notifier: Notifier):
    """감시 항목별 현재 상황을 한 번에 알림으로 보냅니다 (기록은 바꾸지 않음)."""
    http = Http()
    clients = {"cgv": CGV(http), "megabox": Megabox(http)}
    checker = Checker(cfg, {"theater": {}, "movie": {}, "errors": {}, "notices": []},
                      Notifier("", dry_run=True), clients)
    lines = []
    for rule in cfg.theater_rules:
        try:
            shows = checker.collect(rule)
            dates = sorted({s.date for s in shows})
            span = f"{pretty_date(dates[0])}~{pretty_date(dates[-1])}" if dates else "-"
            lines.append(f"• {rule.name}: {len(shows)}회차 ({span})")
        except (ApiError, ConfigError) as e:
            lines.append(f"• {rule.name}: ⚠️ {e}")
    for rule in cfg.movie_rules:
        for chain in rule.chains:
            try:
                found = [m for m in clients[chain].movies() if m.bookable and rule.matches(m)]
                state = ", ".join(m.name for m in found[:3]) if found else "아직 예매 전"
                lines.append(f"• '{rule.keyword}' {CHAIN_NAMES[chain]}: {state}")
            except ApiError as e:
                lines.append(f"• '{rule.keyword}' {CHAIN_NAMES[chain]}: ⚠️ {e}")
    text = "\n".join(lines)
    print(text)
    notifier.send(f"📋 알리미 현황 ({now_kst():%m/%d %H:%M})", text, priority=2, tags=["clipboard"])


def cmd_find_theater(chain_text: str, keyword: str):
    chain = parse_chain(chain_text)
    http = Http()
    client = CGV(http) if chain == "cgv" else Megabox(http)
    q = norm(keyword)
    hits = [t for t in client.theaters() if q in norm(t[1])]
    if not hits:
        print(f"{CHAIN_NAMES[chain]} 에서 '{keyword}' 이(가) 들어간 극장이 없어요.")
    for code, name in hits:
        print(f"  {CHAIN_NAMES[chain]} {name}    (코드 {code})")


def run_once(dry_run: bool) -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"설정 오류: {e}")
        return 1
    topic = get_topic()
    if not topic and not dry_run:
        print("ntfy 채널 이름이 없어요. GitHub Secrets 의 NTFY_TOPIC 이나 ntfy_topic.txt 를 확인해 주세요.")
        return 1
    state = load_state()
    Checker(cfg, state, Notifier(topic, dry_run=dry_run)).run()
    if not dry_run:
        changed = save_state(state)
        print("상태 저장:", "변경됨" if changed else "변경 없음")
    return 0


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="CGV·메가박스 예매 오픈 알리미")
    p.add_argument("--check", action="store_true", help="한 번 확인 (기본)")
    p.add_argument("--loop", type=int, metavar="초", help="PC에서 계속 실행 (확인 간격, 초)")
    p.add_argument("--dry-run", action="store_true", help="알림·저장 없이 결과만 출력")
    p.add_argument("--test-notify", action="store_true", help="테스트 알림 보내기")
    p.add_argument("--status", action="store_true", help="현재 현황을 알림으로 받기")
    p.add_argument("--find-theater", nargs=2, metavar=("체인", "검색어"), help="극장 이름 찾기")
    args = p.parse_args(argv)

    if args.find_theater:
        try:
            cmd_find_theater(*args.find_theater)
        except (ApiError, ConfigError) as e:
            print(f"오류: {e}")
            return 1
        return 0

    if args.test_notify or args.status:
        topic = get_topic()
        if not topic:
            print("ntfy 채널 이름이 없어요. GitHub Secrets 의 NTFY_TOPIC 이나 ntfy_topic.txt 를 확인해 주세요.")
            return 1
        notifier = Notifier(topic)
        if args.test_notify:
            ok = notifier.send("🔔 테스트 알림", "이 알림이 보이면 설정 완료! 예매가 열리면 이렇게 알려드릴게요.",
                               priority=4, click=CGV.BOOK_URL, tags=["bell"])
            print("테스트 알림:", "보냄 ✅" if ok else "실패 ❌")
            return 0 if ok else 1
        try:
            cmd_status(load_config(), notifier)
        except ConfigError as e:
            print(f"설정 오류: {e}")
            return 1
        return 0

    if args.loop:
        interval = max(60, args.loop)
        print(f"PC 모드: {interval}초마다 확인합니다. 끄려면 이 창을 닫거나 Ctrl+C 를 누르세요.")
        while True:
            try:
                run_once(args.dry_run)
                time.sleep(interval)
            except KeyboardInterrupt:
                print("\n종료합니다.")
                return 0
            except Exception as e:  # 예상 못 한 오류가 나도 멈추지 않고 다음 확인 때 다시 시도
                print(f"  ! 예상 못 한 오류: {type(e).__name__}: {e}")
                time.sleep(interval)

    return run_once(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
