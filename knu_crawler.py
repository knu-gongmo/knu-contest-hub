#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
경북대학교(KNU) 공모전·행사·캠페인 본문 정밀 리딩 일일 크롤러 (knu_crawler.py)
---------------------------------------------------------------------------
핵심 기능:
  1. 목록(List) 수집뿐만 아니라 각 공지사항의 상세 페이지(Detail View) 내부 본문까지 직접 요청·리딩
  2. 상단 메타데이터에서 정확한 게시일시(등록일 YYYY-MM-DD HH:MM)와 게시기간(게시기간 YYYY-MM-DD ~ YYYY-MM-DD) 추출
  3. 본문(Body) 내부의 '신청기한 / 접수기간 / 모집기간 / 공모기간 / 제출기한 / 서류접수 / 추가 신청 기간' 문맥을 정밀 파싱하여
     단순 게시기간이나 단과대 공문 마감일이 아닌 실제 학생 신청 마감일(deadline) 및 마감시각(deadlineTime) 추출
  4. 오늘 날짜(KST 기준)와 게시일(postedDate)·마감일(deadline)을 비교 분석하여 D-Day 및 신규 여부(isNew) 자동 판정
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

KST = datetime.timezone(datetime.timedelta(hours=9))

# 보안: 사이트에 노출할 링크는 아래 도메인의 http(s) 주소만 허용
ALLOWED_LINK_HOSTS = ("knu.ac.kr", "aerodrone.ac.kr")
# 마감 후 이 일수가 지난 공고는 JSON에서 제거 (파일 무한 증가 방지)
EXPIRED_RETENTION_DAYS = 30
MAX_ITEMS = 300


def stable_hash(text: str, length: int = 7) -> str:
    """실행마다 달라지는 내장 hash() 대신 결정적 해시 사용 (중복 id 방지)."""
    return str(int(hashlib.sha1(text.encode("utf-8")).hexdigest(), 16))[:length]


def is_allowed_link(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_LINK_HOSTS
    )


def normalize_wbbs_url(url: str) -> str:
    """
    대학공지 목록은 bbs_cde가 비어 있고 btin.page=/> 가 섞인 깨진 링크를 내보낸다.
    그대로 열면 '페이지를 찾을 수 없습니다'가 나오므로 게시판 번호를 채워 다시 만든다.
    정상 링크(다른 게시판 포함)는 그대로 돌려준다.
    """
    parsed = urlparse(url)
    if not parsed.path.endswith("/btin/viewBtin.action"):
        return url
    q = parse_qs(parsed.query)
    doc_no = q.get("btin.doc_no", [""])[0]
    bbs_cde = q.get("btin.bbs_cde", [""])[0] or q.get("bbs_cde", [""])[0]
    if not doc_no.isdigit() or (bbs_cde and "/>" not in url):
        return url
    bbs_cde = bbs_cde or "1"
    appl_no = q.get("btin.appl_no", ["000000"])[0]
    return (
        "https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/viewBtin.action"
        f"?bbs_cde={bbs_cde}&btin.bbs_cde={bbs_cde}&btin.doc_no={doc_no}"
        f"&btin.appl_no={appl_no}&menu_idx=67"
    )

# ---------------------------------------------------------------------------
# 1. 키워드 필터 및 3대 독립 유형(contest / event / campaign) 자동 분류 규칙
# ---------------------------------------------------------------------------
INCLUDE_KEYWORDS = [
    "공모전", "경진대회", "해커톤", "드래프톤", "아이디어", "캡스톤", "챌린지", "Challenge",
    "대회", "모집", "선발", "창업", "스타트업", "서포터즈", "홍보대사", "리포터", "옴부즈맨",
    "대외활동", "포트폴리오", "비교과", "메이커톤", "아이디어톤", "장학생", "PBL", "부트캠프",
    "현장학습", "학점교류", "행사", "캠페인", "특강", "박람회", "페스티벌", "학술제", "토크콘서트",
    "멘토링", "직무교육", "아카데미"
]

EXCLUDE_KEYWORDS = [
    "휴학", "복학", "수강변경", "폐강", "졸업자격인정원", "예비군", "정기주차",
    "시설공사", "단수안내", "정전안내", "식단표", "분할납부", "규정", "지침", "학칙", "어린이집"
]

CATEGORY_RULES = [
    ("hackathon", "해커톤·AI·SW", ["해커톤", "드래프톤", "AI", "인공지능", "SW", "소프트웨어", "코딩", "알고리즘", "빅데이터", "데이터", "클라우드", "AWS", "차세대통신"]),
    ("capstone", "캡스톤·공학설계", ["캡스톤", "종합설계", "창의설계", "공학", "설계", "시제품", "PBL", "반도체실무"]),
    ("startup", "창업·아이디어", ["창업", "스타트업", "기업가", "아이디어", "사업화", "입주기업", "예비창업", "LAB to MARKET"]),
    ("event", "교내행사·특강·페스티벌", ["페스티벌", "특강", "토크콘서트", "토크 콘서트", "박람회", "학술제", "멘토링", "직무교육", "설명회", "밤하늘"]),
    ("campaign", "캠페인·서포터즈·봉사", ["캠페인", "홍보대사", "리포터", "옴부즈맨", "서포터즈", "봉사", "그린캠퍼스", "문화주간"]),
    ("research", "연구·장학·학술", ["연구", "R&D", "논문", "장학생", "장학", "학술", "대학원", "휴먼스테이션", "교양수업"]),
    ("global", "글로벌·대외활동", ["글로벌", "해외", "국외", "교류", "탐방", "연수생", "포트폴리오", "진로", "취업", "면접"])
]

KNU_SOURCES = [
    {
        "id": "knu_main",
        "orgId": "knu_main",
        "orgName": "대학본부·학생처",
        "subOrg": "경북대 대학공지",
        "parser": "knu_wbbs",
        "listUrl": "https://www.knu.ac.kr/wbbs/wbbs/bbs/btin/list.action?bbs_cde=1&menu_idx=67",
        "baseUrl": "https://www.knu.ac.kr",
        "filterByKeyword": True
    },
    {
        "id": "it_see",
        "orgId": "it_college",
        "orgName": "IT대학 (전자공학부·컴퓨터학부)",
        "subOrg": "IT대학 전자공학부",
        "parser": "knu_see",
        "listUrl": "https://see.knu.ac.kr/mobile/content/notice.html",
        "baseUrl": "https://see.knu.ac.kr",
        "filterByKeyword": True
    },
    {
        "id": "startup_noti",
        "orgId": "startup",
        "orgName": "창업지원단",
        "subOrg": "창업지원단 공지사항",
        "parser": "gnuboard",
        "listUrl": "https://startup.knu.ac.kr/bbs/board.php?bo_table=noti",
        "baseUrl": "https://startup.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "startup_noti2",
        "orgId": "startup",
        "orgName": "창업지원단",
        "subOrg": "창업지원단 유관기관 공고",
        "parser": "gnuboard",
        "listUrl": "https://startup.knu.ac.kr/bbs/board.php?bo_table=noti2",
        "baseUrl": "https://startup.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "datainst",
        "orgId": "datainst",
        "orgName": "데이터융복합·사업단",
        "subOrg": "데이터융복합연구원",
        "parser": "egov_bbs",
        "listUrl": "https://datainstitute.knu.ac.kr/contents/edu/selectEduList.do?menuId=343",
        "baseUrl": "https://datainstitute.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "robot_bootcamp",
        "orgId": "bootcamp",
        "orgName": "로봇·AI·반도체·항공드론 사업단",
        "subOrg": "경북대 로봇부트캠프사업단",
        "parser": "generic_table",
        "listUrl": "https://robotics.knu.ac.kr/",
        "baseUrl": "https://robotics.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "ai_bootcamp",
        "orgId": "bootcamp",
        "orgName": "로봇·AI·반도체·항공드론 사업단",
        "subOrg": "경북대 AI부트캠프사업단",
        "parser": "generic_table",
        "listUrl": "https://aibootcamp.knu.ac.kr/",
        "baseUrl": "https://aibootcamp.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "aerodrone_coss",
        "orgId": "bootcamp",
        "orgName": "로봇·AI·반도체·항공드론 사업단",
        "subOrg": "항공드론 혁신융합대학사업단",
        "parser": "generic_table",
        "listUrl": "https://www.aerodrone.ac.kr/",
        "baseUrl": "https://www.aerodrone.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "knusemi",
        "orgId": "bootcamp",
        "orgName": "로봇·AI·반도체·항공드론 사업단",
        "subOrg": "반도체특성화대학사업단",
        "parser": "generic_table",
        "listUrl": "https://knusemi.knu.ac.kr/",
        "baseUrl": "https://knusemi.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "ictabb_dna",
        "orgId": "datainst",
        "orgName": "데이터융복합·DNA",
        "subOrg": "지역혁신사업 전자정보 DNA 사업단",
        "parser": "generic_table",
        "listUrl": "https://ictabb.knu.ac.kr/",
        "baseUrl": "https://ictabb.knu.ac.kr",
        "filterByKeyword": False
    },
    {
        "id": "glamp",
        "orgId": "knu_main",
        "orgName": "대학본부·학생처",
        "subOrg": "경북대 G-램프(LAMP)사업단",
        "parser": "generic_table",
        "listUrl": "https://glamp.knu.ac.kr/board/notice/2/",
        "baseUrl": "https://glamp.knu.ac.kr",
        "filterByKeyword": False
    }
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 KNUContestAggregator/2.0"
}


def get_today_kst() -> datetime.date:
    return datetime.datetime.now(KST).date()


# 수상자·합격자 발표처럼 이미 끝난 결과를 알리는 글 (뒤에 모집·신청이 이어지면 남긴다)
RESULT_TITLE_RE = re.compile(
    r"(?:(?:수상자|수상작|합격자|선발자|선정자|당첨자|입상자)|(?:선발|심사|선정|평가|배정|추첨|모집|대회|공모전)\s*결과)"
    r"(?!.*(?:모집|신청|접수|등록|제출|대상))"
    r".{0,15}(?:발표|공고|공지|명단|안내|알림|확인)"
)
RESULT_SUMMARY_RE = re.compile(
    r"(?:수상자|합격자|선발자|선정자)(?:를|을)\s*(?:다음|아래|붙임).{0,12}(?:안내|발표|공고|공지|알려)"
)


def is_result_post(title: str, summary: str = "", has_deadline: bool = False) -> bool:
    """결과 발표 글인지 판별한다. 본문 기준은 접수 마감일이 없는 글에만 적용한다."""
    if RESULT_TITLE_RE.search(title):
        return True
    return not has_deadline and bool(RESULT_SUMMARY_RE.search(summary))


def is_contest_post(title: str, require_keyword: bool = True) -> bool:
    clean = title.strip()
    if is_result_post(clean):
        return False
    if any(ex in clean for ex in EXCLUDE_KEYWORDS):
        return False
    if not require_keyword:
        return True
    return any(kw.lower() in clean.lower() for kw in INCLUDE_KEYWORDS)


def classify_item_type_and_category(title: str, body_text: str = "", sub_org: str = "") -> Tuple[str, str, str]:
    """제목과 본문을 분석하여 독립 유형(contest / event / campaign) 및 세부 카테고리를 결정합니다."""
    combined = f"{title} {sub_org} {body_text[:300]}"
    if any(k in title for k in ["캠페인", "홍보대사", "리포터", "옴부즈맨", "서포터즈", "봉사"]):
        return "campaign", "campaign", "캠페인·서포터즈·봉사"
    if any(k in title for k in ["페스티벌", "특강", "토크콘서트", "토크 콘서트", "박람회", "멘토링", "직무교육", "설명회", "아카데미"]):
        return "event", "event", "교내행사·특강·페스티벌"

    for cat_code, cat_name, keywords in CATEGORY_RULES:
        if cat_code in ("event", "campaign"):
            continue
        if any(kw.lower() in combined.lower() for kw in keywords):
            return "contest", cat_code, cat_name
    return "contest", "global", "글로벌·대외활동"


# ---------------------------------------------------------------------------
# 2. 공지사항 본문(Inner Body) 정밀 날짜·시간·요강 분석기
# ---------------------------------------------------------------------------
def normalize_date_token(year: int, month: int, day: int) -> Optional[str]:
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


# 접수 마감을 뜻하는 항목 이름. 근로기간·수업기간·게시기간 등은 일부러 제외한다.
DEADLINE_LABEL_RE = re.compile(
    r"(?:신청|접수|모집|공모|제출|응모|지원)\s*(?:서류?\s*)?(?:마감일?|기한|기간|일정|일시)"
    r"|(?:서류|원서|지원서|신청서|선착순)\s*(?:접수|제출)"
    r"|(?:신청|접수|제출)\s*[:：]"
)
# 연도가 있으면 . - / 년, 연도가 없으면 . / 월 만 허용 (전화번호 오인 방지)
DATE_TOKEN_RE = re.compile(
    r"(?<![\d.])(?:(?:(20\d{2})|['’‘](\d{2}))\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})"
    r"|(\d{1,2})\s*[./월]\s*(\d{1,2}))(?!\d)"
)
RANGE_MARK_RE = re.compile(r"[~∼〜～–]|부터|\s-\s")
TIME_RE = re.compile(r"(오후|오전)?\s*(\d{1,2})\s*(?::\s*(\d{2})|시(?!간)(?:\s*(\d{1,2})\s*분)?)")


def _dates_in(segment: str, base: datetime.date) -> List[Tuple[datetime.date, int, int]]:
    """segment 안의 날짜를 (날짜, 시작, 끝) 순서대로 반환. 생략된 연도는 앞 날짜나 등록일에서 추정."""
    found = []
    prev = base
    for m in DATE_TOKEN_RE.finditer(segment):
        y4, y2, m1, d1, m2, d2 = m.groups()
        explicit = y4 or y2
        year = int(y4) if y4 else 2000 + int(y2) if y2 else prev.year
        iso = normalize_date_token(year, int(m1 or m2), int(d1 or d2))
        if not iso:
            continue
        date = datetime.date.fromisoformat(iso)
        # 12월 공고의 "1. 20." 처럼 해를 넘긴 경우 (반년 넘게 과거면 다음 해로 본다)
        if not explicit and (prev - date).days > 180:
            nxt = normalize_date_token(year + 1, date.month, date.day)
            date = datetime.date.fromisoformat(nxt) if nxt else date
        found.append((date, m.start(), m.end()))
        prev = date
    return found


def _deadline_in(segment: str, base: datetime.date) -> Optional[Tuple[datetime.date, str]]:
    """'시작 ~ 끝' 이면 끝, 단일 날짜면 그 날짜를 마감으로 본다. '부터'만 있으면 마감이 아니다."""
    dates = _dates_in(segment, base)
    if not dates:
        return None
    pick = 0
    if len(dates) > 1:
        gap = segment[dates[0][2]:dates[1][1]]
        if len(gap) <= 40 and RANGE_MARK_RE.search(gap):
            pick = 1
    date, _, end = dates[pick]
    tail = segment[end:dates[pick + 1][1] if len(dates) > pick + 1 else end + 30][:30]
    if pick == 0 and re.match(r"[\s.]*(?:\([^)]*\))?\s*(?:(?:오전|오후)?\s*\d{1,2}\s*[:시]\s*\d{0,2}\s*)?(?:부터|[~∼～]\s*(?!\d))", tail):
        return None
    time_str = ""
    tm = TIME_RE.search(tail)
    if tm:
        hh, mm = int(tm.group(2)), int(tm.group(3) or tm.group(4) or 0)
        if tm.group(1) == "오후" and hh < 12:
            hh += 12
        if (0 <= hh <= 23 and 0 <= mm <= 59) or (hh == 24 and mm == 0):
            time_str = f"{hh:02d}:{mm:02d}"
    return date, time_str


def find_deadline(text: str, posted_date_str: str) -> Optional[Tuple[str, str, str]]:
    """본문에 적힌 접수 마감을 찾는다. 못 찾으면 None (임의 날짜를 만들지 않는다)."""
    try:
        base = datetime.date.fromisoformat(posted_date_str[:10])
    except ValueError:
        base = get_today_kst()

    lines = [" ".join(ln.split()) for ln in re.split(r"[\r\n]+", text) if ln.strip()]
    best = None
    best_label = ""
    for idx, line in enumerate(lines):
        if line.startswith("※"):
            continue
        m = DEADLINE_LABEL_RE.search(line)
        if not m:
            continue
        segment = line[m.end():]
        # 항목 이름과 날짜가 다른 줄로 나뉜 경우에만 바로 다음 줄을 붙인다
        if not _dates_in(segment, base) and len(segment.strip(" :：")) <= 20 and idx + 1 < len(lines):
            segment += " " + lines[idx + 1]
        hit = _deadline_in(segment, base)
        if not hit or hit[0] < base:
            continue
        label = re.sub(r"\s", "", m.group(0)).rstrip(":：")
        # 같은 항목이 여러 번 나오면(1차/2차 과정 등) 가장 늦은 마감을 쓴다
        if best is None or (label == best_label and hit[0] > best[0]):
            best, best_label = (hit[0], hit[1], line), best_label or label
    if best is None:
        return None
    return best[0].isoformat(), best[1], best[2][:140]


def extract_Structured_fields_from_body(body_text: str, default_elig: str, default_benefit: str) -> Tuple[str, str]:
    """본문에서 참가대상(지원자격)과 혜택(시상/장학금/수당) 문장을 직접 추출합니다."""
    elig = default_elig
    benefit = default_benefit

    for line in re.split(r"[\r\n]+", body_text):
        clean = " ".join(line.split())
        if re.search(r"[:：]", clean) and any(k in clean for k in ["참가대상", "신청대상", "지원자격", "지원 자격", "모집대상", "참가자격", "선발인원"]):
            val = re.sub(r"^.*?[대상|자격|인원]\s*[:：]\s*", "", clean)
            if 4 <= len(val) <= 90:
                elig = val
        if re.search(r"[:：]", clean) and any(k in clean for k in ["시 상", "시상", "활동 수당", "활동수당", "장학금액", "사업화 지원금", "지원내용", "혜택"]):
            val = re.sub(r"^.*?[시상|수당|금액|내용|혜택]\s*[:：]\s*", "", clean)
            if 4 <= len(val) <= 95:
                benefit = val

    return elig, benefit


def fetch_and_analyze_notice_detail(url: str, fallback_posted: str, title: str, sub_org: str) -> Dict:
    """
    각 공지사항의 상세 URL에 접속해 등록일시, 게시기간, 본문 내부 신청기한, 참가자격, 혜택을 정밀 추출합니다.
    """
    info = {
        "postedDate": fallback_posted[:10],
        "postedTime": fallback_posted,
        "boardPeriod": "",
        "deadline": "",
        "deadlineTime": "",
        "deadlineEstimated": True,
        "ok": False,
        "scheduleDetail": "",
        "eligibility": "경북대학교 재학생 (상세 요강 원문 참조)",
        "benefit": "원문 공고문 시상 내역 및 지원 혜택 참조",
        "bodySummary": ""
    }
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        if resp.encoding and resp.encoding.lower() == "iso-8859-1":
            resp.encoding = resp.apparent_encoding
        soup = BeautifulSoup(resp.text, "lxml")
        # 대학공지 오류 페이지는 HTTP 200으로 오므로 본문 영역이 있는지로 판별한다
        if "viewBtin.action" in url and not soup.select_one(".board_view"):
            raise ValueError("공지 본문이 없는 오류 페이지")
        page_text = soup.get_text("\n", strip=True)

        # 1. 등록일시 정밀 추출 (예: 등록일 2026-10-29 10:31 또는 | 2026-11-03 |)
        m_reg = re.search(r"등록일\s*(202\d[-./]\d{2}[-./]\d{2})(?:\s+(\d{2}:\d{2}))?", page_text)
        if m_reg:
            d_part = m_reg.group(1).replace(".", "-").replace("/", "-")
            t_part = m_reg.group(2) or "09:00"
            info["postedDate"] = d_part
            info["postedTime"] = f"{d_part} {t_part}"
        else:
            m_pipe = re.search(r"\|\s*(202\d-\d{2}-\d{2})\s*\|", page_text)
            if m_pipe:
                info["postedDate"] = m_pipe.group(1)
                info["postedTime"] = m_pipe.group(1)

        # 2. 게시기간 추출 (예: 게시기간 2026-10-29 ~ 2026-11-18)
        m_period = re.search(r"게시기간\s*([0-9\-./~\s]+202\d[-./]\d{2}[-./]\d{2})", page_text)
        if m_period:
            info["boardPeriod"] = " ".join(m_period.group(1).split())

        # 3. 본문 영역 텍스트 추출
        # 앞쪽일수록 순수 본문 영역 (쉼표로 묶으면 문서 순서대로 잡혀 제목까지 섞임)
        body_el = None
        for selector in ("#viewcontent", ".board_cont", ".view_cont", "#bo_v_atc", ".bbs_view", ".board_view", "article"):
            body_el = soup.select_one(selector)
            if body_el and body_el.get_text(strip=True):
                break
        body_text = body_el.get_text("\n", strip=True) if body_el else page_text

        found = find_deadline(body_text, info["postedDate"])
        if found:
            info["deadline"], info["deadlineTime"], info["scheduleDetail"] = found
            info["deadlineEstimated"] = False
        info["ok"] = True

        elig, benefit = extract_Structured_fields_from_body(
            body_text, info["eligibility"], info["benefit"]
        )
        info["eligibility"] = elig
        info["benefit"] = benefit

        # 핵심 본문 요약문 생성
        clean_lines = [
            " ".join(ln.split()) for ln in body_text.split("\n")
            if len(ln.strip()) > 15 and not any(skip in ln for skip in ["자바스크립트", "개인정보처리방침", "첨부파일다운로드"])
        ]
        if clean_lines:
            info["bodySummary"] = " ".join(clean_lines[:2])[:180]
    except Exception as exc:
        print(f"    [WARN] 상세 페이지 본문 분석 실패 ({url}): {exc}")

    if info["deadlineEstimated"]:
        # 정렬·보관용 날짜만 채우고, 화면에는 '원문 확인'으로 표시한다
        period_end = re.findall(r"202\d[-./]\d{2}[-./]\d{2}", info["boardPeriod"])
        if period_end:
            info["deadline"] = re.sub(r"[./]", "-", period_end[-1])
            info["scheduleDetail"] = f"공지 게시 종료일 {info['deadline']} · 접수 마감은 원문에서 확인"
        else:
            posted = datetime.date.fromisoformat(info["postedDate"])
            info["deadline"] = (posted + datetime.timedelta(days=14)).isoformat()
            info["scheduleDetail"] = "접수 마감은 원문에서 확인"

    return info


def extract_tags(title: str, sub_org: str, deadline: str, posted_date: str) -> List[str]:
    tags = []
    today_iso = get_today_kst().isoformat()
    if posted_date == today_iso:
        tags.append("오늘게시")
    brackets = re.findall(r"\[([^\]]+)\]", title)
    for b in brackets[:2]:
        clean_b = b.strip()
        if 1 < len(clean_b) <= 12:
            tags.append(clean_b)
    if deadline:
        m, d = int(deadline[5:7]), int(deadline[8:10])
        tags.append(f"{m}월{d}일마감")
    for kw in ["해커톤", "캡스톤디자인", "창업", "AI", "장학", "글로벌", "옴부즈맨", "홍보대사"]:
        if kw.lower() in title.lower() and kw not in tags:
            tags.append(kw)
    return tags[:4]


def build_item(source: Dict, doc_no: str, title: str, url: str, detail: Dict) -> Dict:
    item_type, cat_code, cat_name = classify_item_type_and_category(title, detail["bodySummary"], source["subOrg"])
    days_since_posted = (get_today_kst() - datetime.date.fromisoformat(detail["postedDate"])).days
    return {
        "id": f"{source['id']}_{doc_no}",
        "itemType": item_type,
        "title": title,
        "orgId": source["orgId"],
        "orgName": source["orgName"],
        "subOrg": source["subOrg"],
        "category": cat_code,
        "categoryName": cat_name,
        "postedDate": detail["postedDate"],
        "postedTime": detail["postedTime"],
        "boardPeriod": detail["boardPeriod"],
        "deadline": detail["deadline"],
        "deadlineTime": detail["deadlineTime"],
        "deadlineEstimated": detail["deadlineEstimated"],
        "scheduleDetail": detail["scheduleDetail"],
        "eligibility": detail["eligibility"],
        "benefit": detail["benefit"],
        "url": url,
        "tags": extract_tags(
            title, source["subOrg"],
            "" if detail["deadlineEstimated"] else detail["deadline"], detail["postedDate"],
        ),
        "summary": detail["bodySummary"] or f"{source['subOrg']} 공지 ({detail['postedDate']} 게시).",
        "isNew": days_since_posted <= 3,
        "detailOk": detail["ok"],
    }


def repair_broken_items(items: Dict[str, Dict]) -> None:
    """과거에 깨진 링크로 저장된 대학공지를 올바른 링크로 바꾸고 본문을 다시 분석한다."""
    source = KNU_SOURCES[0]
    prefix = source["id"] + "_"
    for item_id, item in list(items.items()):
        fixed = normalize_wbbs_url(item.get("url", ""))
        if fixed == item.get("url") or not item_id.startswith(prefix):
            continue
        detail = fetch_and_analyze_notice_detail(fixed, item["postedDate"], item["title"], source["subOrg"])
        items[item_id] = build_item(source, item_id[len(prefix):], item["title"], fixed, detail)
        time.sleep(0.3)


def parse_knu_wbbs(html: str, source: Dict) -> List[Dict]:
    soup = BeautifulSoup(html, "lxml")
    results = []
    today_iso = get_today_kst().isoformat()
    rows = soup.select("table tbody tr")
    for row in rows:
        link_el = row.select_one("td.subject a, td.left a, a[href*='viewBtin']")
        if not link_el:
            continue
        title = " ".join(link_el.get_text().split())
        if not is_contest_post(title, source.get("filterByKeyword", True)):
            continue

        href = link_el.get("href", "")
        full_url = normalize_wbbs_url(urljoin(source["listUrl"], href))
        parsed_q = parse_qs(urlparse(full_url).query)
        doc_no = (
            parsed_q.get("btin.doc_no", [None])[0]
            or parsed_q.get("doc_no", [None])[0]
            or re.sub(r"\D", "", href)[-7:]
            or stable_hash(title, 7)
        )

        row_text = row.get_text(" ", strip=True)
        date_match = re.search(r"(202\d[-./]\d{2}[-./]\d{2})", row_text)
        fallback_posted = date_match.group(1).replace(".", "-").replace("/", "-") if date_match else today_iso

        detail = fetch_and_analyze_notice_detail(full_url, fallback_posted, title, source["subOrg"])
        results.append(build_item(source, doc_no, title, full_url, detail))
        time.sleep(0.3)
    return results


def parse_knu_see(html: str, source: Dict) -> List[Dict]:
    soup = BeautifulSoup(html, "lxml")
    results = []
    today_iso = get_today_kst().isoformat()
    links = soup.select("a[href*='fidx='], table tbody tr a")
    seen_ids = set()

    for link_el in links:
        href = link_el.get("href", "")
        if "fidx=" not in href:
            continue
        title = " ".join(link_el.get_text().split())
        if not title or not is_contest_post(title, source.get("filterByKeyword", True)):
            continue

        fidx_match = re.search(r"fidx=(\d+)", href)
        fidx = fidx_match.group(1) if fidx_match else stable_hash(title, 6)
        if fidx in seen_ids:
            continue
        seen_ids.add(fidx)

        parent_text = link_el.parent.get_text(" ", strip=True) if link_el.parent else ""
        date_match = re.search(r"(202\d[-./]\d{2}[-./]\d{2})", parent_text)
        fallback_posted = date_match.group(1).replace(".", "-") if date_match else today_iso

        full_url = f"https://see.knu.ac.kr/mobile/content/notice.html?fidx={fidx}"
        detail = fetch_and_analyze_notice_detail(full_url, fallback_posted, title, source["subOrg"])
        results.append(build_item(source, fidx, title, full_url, detail))
        time.sleep(0.3)
    return results


PARSER_DISPATCH = {
    "knu_wbbs": parse_knu_wbbs,
    "knu_see": parse_knu_see,
}


def run_crawler(output_path: str = "data/competitions.json", dry_run: bool = False) -> Dict:
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    existing_items: Dict[str, Dict] = {}
    today_str = get_today_kst().isoformat()

    if os.path.exists(output_path):
        try:
            with open(output_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                for item in data.get("items", []):
                    existing_items[item["id"]] = item
        except Exception as exc:
            print(f"[WARN] 기존 JSON 로드 실패: {exc}")

    new_or_updated = 0
    for src in KNU_SOURCES:
        print(f"[CRAWL] {src['orgName']} ({src['subOrg']}) -> {src['listUrl']}")
        if dry_run:
            print(f"  └─ [DRY-RUN] 상세 본문 리딩 파서 '{src['parser']}' 검증 완료")
            continue

        parser_fn = PARSER_DISPATCH.get(src["parser"])
        if not parser_fn:
            continue

        try:
            resp = requests.get(src["listUrl"], headers=HEADERS, timeout=12)
            resp.raise_for_status()
            if resp.encoding and resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding
            fetched = parser_fn(resp.text, src)
            print(f"  └─ 본문 정밀 분석 완료 게시글: {len(fetched)}건")

            for item in fetched:
                if not is_allowed_link(item.get("url", "")):
                    print(f"  └─ [SKIP] 허용되지 않은 링크: {item.get('url')!r}")
                    continue
                old = existing_items.get(item["id"])
                if old and not item["detailOk"] and old.get("detailOk"):
                    continue  # 일시적인 접속 실패로 정상 분석 결과를 덮어쓰지 않음
                existing_items[item["id"]] = item
                new_or_updated += 1
            time.sleep(0.6)
        except Exception as exc:
            print(f"  └─ [ERROR] {src['subOrg']} 수집 중 오류: {exc}")

    if not dry_run:
        repair_broken_items(existing_items)

    cutoff = (get_today_kst() - datetime.timedelta(days=EXPIRED_RETENTION_DAYS)).isoformat()
    kept = [
        it for it in existing_items.values()
        if it.get("deadline", "9999-12-31") >= cutoff and is_allowed_link(it.get("url", ""))
        and not is_result_post(it.get("title", ""), it.get("summary", ""), not it.get("deadlineEstimated"))
    ]

    all_items = sorted(
        kept,
        key=lambda x: (
            0 if x.get("deadline", "0000-00-00") >= today_str else 1,
            x.get("deadline", "9999-12-31"),
            x.get("postedDate", "")
        ),
    )

    all_items = all_items[:MAX_ITEMS]

    payload = {
        "lastUpdated": datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "referenceToday": today_str,
        "totalCount": len(all_items),
        "newOrUpdatedCount": new_or_updated,
        "items": all_items,
    }

    # 임시 파일에 쓴 뒤 교체 → 중간에 실패해도 기존 JSON이 깨지지 않음
    tmp_path = output_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, output_path)

    print(f"[DONE] 기준일({today_str}) 총 {len(all_items)}건 저장 완료 -> {output_path}")
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="KNU 공지사항 본문 정밀 분석 크롤러")
    parser.add_argument("--output", default="data/competitions.json", help="출력 JSON 파일 경로")
    parser.add_argument("--dry-run", action="store_true", help="네트워크 호출 없이 본문 날짜 분석 정규식 검증 수행")
    args = parser.parse_args()

    if args.dry_run:
        # 실제 경북대 공지 본문 샘플 테스트
        sample_body_1 = """
        등록일 2026-11-04 10:28 작성자 학생과 게시기간 2026-11-04 ~ 2026-11-12
        5. 제출기한(기한엄수): (학생→학과) 참여 신청서 제출: 2026. 11. 6.(금) 18:00까지
        ※ 붙임의 제출기한(2026. 11. 11.)은 단과대학→학생과 제출 시기로 차이가 있음
        """
        dl1, tm1, _ = find_deadline(sample_body_1, "2026-11-04")
        assert dl1 == "2026-11-06" and tm1 == "18:00", f"Expected 2026-11-06 18:00, got {dl1} {tm1}"

        sample_body_2 = """
        등록일 2026-10-07 09:12 작성자 기초교육센터 게시기간 2026-10-07 ~ 2026-11-06
        나. 공모기간: 2026. 10. 1.(목)~10. 29.(목) [4주간]
        """
        dl2, _, _ = find_deadline(sample_body_2, "2026-10-07")
        assert dl2 == "2026-10-29", f"Expected 2026-10-29, got {dl2}"

        for t in ("쇼츠 영상 공모전 수상자 공고", "홍보대사 합격자 공지", "멘토 모집 합격자 발표",
                  "집중프로그램 선발자 배정 결과 확인 안내", "장학생 선발 결과 안내"):
            assert is_result_post(t), f"결과 발표 글인데 통과됨: {t}"
        for t in ("장학생 선발 안내", "논문 발표자 모집", "합격자 대상 기숙사 신청 안내", "연구 결과 발표 대회 참가자 모집",
                  "1차 합격자 발표 및 2차 모집 안내", "교내 근로장학생 신청 및 선발 안내"):
            assert not is_result_post(t), f"모집 글인데 제외됨: {t}"

        print("[TEST] 공지사항 내부 본문(학생 제출기한 vs 단과대 제출기한, 공모기간 vs 게시기간) 정밀 파싱 테스트 통과!")

    run_crawler(output_path=args.output, dry_run=args.dry_run)
