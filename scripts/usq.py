#!/usr/bin/env python3
"""
usq.py — 미국 상장사 분기 실적 시계열 (SEC XBRL companyfacts) — krq.py의 미국판

미너비니 2단계(실적 가속 필터)용: 분기 매출·희석 EPS와 YoY를 뽑는다.
Q4는 대개 별도 공시가 없어 FY − (Q1+Q2+Q3)로 유도한다. 판정은 스킬이 한다.

사용법: python3 usq.py <티커> [<티커2> ...]
캐시: minervini-workspace/edgar/ (companyfacts 회사당 1회)
"""
import sys, json, time, re, os
import urllib.request
from pathlib import Path
from datetime import datetime

WS = Path.home() / ".claude" / "skills" / "minervini-workspace"
CACHE = WS / "edgar"
# SEC 공정 사용 정책상 UA에 연락처가 있어야 한다 — 연락처 없는 UA는 403 (2026-12-15 실측).
# 값은 사용자가 셸 프로필에 직접 둔다: export SEC_USER_AGENT="personal-research <연락처>"
UA = os.environ.get("SEC_USER_AGENT", "").strip()

REV_TAGS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"]
EPS_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"]


def get(url):
    if not UA:
        # 조용한 403 대신 원인을 바로 알린다 — 캐시에 있는 종목은 이 함수까지 오지 않는다
        raise RuntimeError("SEC_USER_AGENT 미설정 — 셸 프로필에 export SEC_USER_AGENT=\"personal-research <연락처>\" 추가 필요")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def cik_map():
    p = CACHE / "company_tickers.json"
    CACHE.mkdir(parents=True, exist_ok=True)
    if not p.exists() or (time.time() - p.stat().st_mtime) > 30 * 86400:
        p.write_bytes(get("https://www.sec.gov/files/company_tickers.json"))
    d = json.loads(p.read_text())
    return {v["ticker"].upper(): (str(v["cik_str"]).zfill(10), v["title"]) for v in d.values()}


def facts(cik):
    p = CACHE / f"facts_{cik}.json"
    if not p.exists() or (time.time() - p.stat().st_mtime) > 5 * 86400:
        p.write_bytes(get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"))
        time.sleep(0.3)
    return json.loads(p.read_text())


def dur(e):
    try:
        s = datetime.strptime(e["start"], "%Y-%m-%d")
        t = datetime.strptime(e["end"], "%Y-%m-%d")
        return (t - s).days
    except Exception:
        return -1


def _tag_series(gaap, tag, unit_pref):
    """한 태그의 분기(60~120일)·연간(330~380일) 엔트리. 같은 end 중 최신 제출본."""
    qs, fys = {}, {}
    if tag not in gaap:
        return qs, fys
    units = gaap[tag]["units"]
    unit = next((u for u in unit_pref if u in units), None)
    if not unit:
        return qs, fys
    for e in units[unit]:
        d = dur(e)
        v, end, filed = e.get("val"), e.get("end"), e.get("filed", "")
        if v is None or not end:
            continue
        if 60 <= d <= 120:
            if end not in qs or filed > qs[end][1]:
                qs[end] = (v, filed)
        elif 330 <= d <= 380:
            if end not in fys or filed > fys[end][1]:
                fys[end] = (v, filed)
    return qs, fys


def series(gaap, tags, unit_pref):
    """태그 하나만 쓴다(태그 혼용 방지). 고르는 기준은 '가장 최근 기말까지 데이터가 있는 태그',
    동률이면 tags 순서가 앞선 것. (2026-12-15 수정: 예전엔 '데이터가 있는 첫 태그'를 골라
    회사가 계정을 바꾼 경우 — SGRY는 2018년 Revenues에서 멈춤 — 수년 묵은 숫자를 최신처럼 냈다.)
    반환: (분기 dict, 연간 dict, 고른 태그, 최근 기말)"""
    best = None
    for i, tag in enumerate(tags):
        qs, fys = _tag_series(gaap, tag, unit_pref)
        if not (qs or fys):
            continue
        last = max(list(qs) + list(fys))
        if best is None or last > best[0]:  # 엄격히 더 최신일 때만 교체 → 동률은 앞 순서 유지
            best = (last, i, tag, qs, fys)
    if best is None:
        return {}, {}, None, None
    last, _, tag, qs, fys = best
    return {k: v[0] for k, v in qs.items()}, {k: v[0] for k, v in fys.items()}, tag, last


def stale_flag(last_end, max_days=200):
    """고른 태그의 최근 기말이 오늘보다 max_days 넘게 묵었으면 True — 실적 공시가 끊겼거나
    회사가 아예 다른(목록 밖) 계정을 쓴다는 뜻이라 수치를 최신으로 읽으면 안 된다."""
    if not last_end:
        return None
    return (datetime.now() - datetime.strptime(last_end, "%Y-%m-%d")).days > max_days


def build_quarters(qs, fys):
    """Q4 유도(FY − 직전 3분기) 포함, end 날짜순 [(end, val)]."""
    out = dict(qs)
    for fy_end, fy_val in fys.items():
        if fy_end in out:
            continue
        fy_dt = datetime.strptime(fy_end, "%Y-%m-%d")
        prior = [v for e, v in qs.items()
                 if 0 < (fy_dt - datetime.strptime(e, "%Y-%m-%d")).days <= 290]
        if len(prior) == 3:
            out[fy_end] = fy_val - sum(prior)
    return sorted(out.items())


def yoy_pairs(rows):
    out = []
    for end, v in rows:
        d = datetime.strptime(end, "%Y-%m-%d")
        prev = [(e, pv) for e, pv in rows if 330 <= (d - datetime.strptime(e, "%Y-%m-%d")).days <= 380]
        py = prev[-1][1] if prev else None
        g = round((v / py - 1) * 100, 1) if py and py > 0 else None
        out.append({"end": end, "val": round(v, 2) if isinstance(v, float) else v, "yoy": g})
    return out


def main():
    tickers = [t.upper() for t in sys.argv[1:]]
    if not tickers:
        sys.exit("사용법: usq.py <티커> ...")
    cmap = cik_map()
    for t in tickers:
        if t not in cmap:
            print(json.dumps({"ticker": t, "error": "CIK 없음"}))
            continue
        cik, name = cmap[t]
        try:
            gaap = facts(cik).get("facts", {}).get("us-gaap", {})
        except Exception as e:
            print(json.dumps({"ticker": t, "error": str(e)[:100]}))
            continue
        rq, rf, rev_tag, rev_last = series(gaap, REV_TAGS, ["USD"])
        eq, ef, eps_tag, eps_last = series(gaap, EPS_TAGS, ["USD/shares"])
        rev = yoy_pairs(build_quarters(rq, rf))[-6:]
        eps = yoy_pairs(build_quarters(eq, ef))[-6:]
        print(json.dumps({"ticker": t, "name": name,
                          "rev_q": rev, "eps_q": eps,
                          "rev_tag": rev_tag, "eps_tag": eps_tag,
                          "rev_stale": stale_flag(rev_last), "eps_stale": stale_flag(eps_last),
                          "note": "rev 단위 USD. Q4는 FY−3분기 유도. YoY는 전년 동기 양수일 때만. "
                                  "*_stale=true면 최근 기말이 200일 넘게 묵음 — 최신 실적으로 읽지 말 것."},
                         ensure_ascii=False))


if __name__ == "__main__":
    main()
