"""영업관리 분석 — 필터, 화면별 집계, 우선 확인 규칙, 상세 목록.

모든 화면은 이 모듈의 함수와 revenue.compute_acr 만 사용해 같은 기준으로 계산된다.
금액은 원본 단위 그대로 반환하며 단위 변환·반올림은 표시 단계(브라우저/엑셀)에서만 한다.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

import config as C
import revenue as R
from data_loader import ISSUE_LABELS, Dataset, customer_fill_warning

# ================================================================ 파라미터


@dataclass
class Params:
    base_date: dt.date
    ym_from: int
    ym_to: int
    level: str = "all"
    teams: list[str] = field(default_factory=list)
    ams: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=lambda: ["A", "C", "R"])
    products: list[str] = field(default_factory=list)
    product_group: str = "all"
    user_products: list[str] = field(default_factory=list)
    search: str = ""
    mode: str = "term"
    excl_midlarge: bool = False
    excl_rmr: bool = False
    confirmed_only: bool = False
    th: dict = field(default_factory=lambda: dict(C.BUSINESS_DEFAULTS))
    total_year: int = 0
    # 연도별 기여매출: 수주연도(0 = 전체), 표시 연도 목록, 조회기간으로 자르기
    acr_win_year: int = 0
    # 수주 기준 기간(확정 건의 수주년월 범위). None = 제한 없음
    win_from: int | None = None
    win_to: int | None = None
    acr_years: list[int] = field(default_factory=list)
    acr_clip: bool = False

    @property
    def base_ym(self) -> int:
        return self.base_date.year * 100 + self.base_date.month


def default_base_date() -> dt.date:
    if C.BASE_DATE:
        try:
            return dt.date.fromisoformat(C.BASE_DATE)
        except ValueError:
            pass
    return dt.date.today()


def _ym_from_str(v: Any) -> int | None:
    if v is None or v == "":
        return None
    s = str(v).replace("-", "")
    if len(s) == 6 and s.isdigit():
        y, m = int(s[:4]), int(s[4:])
        if 1990 <= y <= 2100 and 1 <= m <= 12:
            return y * 100 + m
    return None


def _list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [x for x in v.split(",") if x]
    return [str(x) for x in v if x not in (None, "")]


def _year(v, default: int) -> int:
    try:
        y = int(str(v))
        return y if 1990 <= y <= 2100 else default
    except (TypeError, ValueError):
        return default


def parse_params(d: dict | None) -> Params:
    d = d or {}
    try:
        base = dt.date.fromisoformat(str(d.get("base_date"))) if d.get("base_date") else default_base_date()
    except ValueError:
        base = default_base_date()
    y = base.year
    ym_from = _ym_from_str(d.get("ym_from")) or _ym_from_str(C.DEFAULT_YM_FROM) or y * 100 + 1
    ym_to = _ym_from_str(d.get("ym_to")) or _ym_from_str(C.DEFAULT_YM_TO) or y * 100 + 12
    if ym_from > ym_to:
        ym_from, ym_to = ym_to, ym_from
    if R.ym_diff(ym_from, ym_to) > 120:  # 과도한 범위 방지(10년)
        ym_to = R.ym_add(ym_from, 120)
    th = dict(C.BUSINESS_DEFAULTS)
    for k, v in (d.get("th") or {}).items():
        if k in th:
            try:
                fv = float(v)
                if math.isfinite(fv) and fv >= 0:
                    th[k] = int(fv) if k in ("stale_days", "imminent_months", "stale_long_days", "long_stay_days", "min_sample") else fv
            except (TypeError, ValueError):
                pass
    types = [t for t in _list(d.get("types")) if t in ("A", "C", "R")] or ["A", "C", "R"]
    level = d.get("level") if d.get("level") in ("all", "team", "am") else "all"
    # AM을 골랐으면 조직별 표는 AM 단위(팀으로 묶으면 그 AM만의 실적이 팀 이름으로 보임)
    if _list(d.get("ams")) and level != "am":
        level = "am"
    p = Params(
        base_date=base, ym_from=ym_from, ym_to=ym_to, level=level,
        teams=_list(d.get("teams")), ams=_list(d.get("ams")), types=types,
        products=_list(d.get("products")), user_products=_list(d.get("products")),
        product_group=d.get("product_group") if d.get("product_group") in C.PRODUCT_GROUPS else "all",
        search=str(d.get("search") or "").strip()[:100],
        mode=d.get("mode") if d.get("mode") in R.MODES else "term",
        excl_midlarge=bool(d.get("excl_midlarge")), excl_rmr=bool(d.get("excl_rmr")),
        confirmed_only=bool(d.get("confirmed_only")), th=th, total_year=_year(d.get("total_year"), base.year),
        acr_win_year=_year(d.get("acr_win_year"), 0),
        acr_years=sorted({_year(y, 0) for y in (d.get("acr_years") or [])[:10]} - {0}),
        acr_clip=bool(d.get("acr_clip")),
        win_from=_ym_from_str(d.get("win_from")), win_to=_ym_from_str(d.get("win_to")),
    )
    # 수주 기준 기간이 있으면 집계연도(ACR 수주)를 그 기간 안으로 맞춤(예: 수주 기준 2021-01~12 → 2021년)
    if p.win_to and p.total_year > p.win_to // 100:
        p.total_year = p.win_to // 100
    if p.win_from and p.total_year < p.win_from // 100:
        p.total_year = p.win_from // 100
    return p


def leased_set() -> set[str]:
    return set(C.LEASED_PRODUCTS)


def resolve_product_group(ds: Dataset, p: Params) -> Params:
    """상품 카테고리를 실제 상품 목록으로 풀어 p.products 에 반영(개별 상품 선택이 있으면 교집합)."""
    p.products = list(p.user_products)
    if p.product_group == "all" or ds.empty:
        return p
    sc = ds.df[ds.df["in_scope"]]
    universe = sorted({n for ns in sc["product_names"] for n in ns})
    lz = leased_set()
    grp = [n for n in universe if (n in lz) == (p.product_group == "leased")]
    chosen = [x for x in p.user_products if x in grp] if p.user_products else grp
    p.products = chosen or [C.NO_PRODUCT_MATCH]
    return p


def product_summary(p: Params) -> str:
    if p.product_group == "all":
        return ", ".join(p.user_products) or "전체(월매출합계 사용)"
    if p.user_products:
        real = [x for x in p.products if x != C.NO_PRODUCT_MATCH]
        return ", ".join(real) or "카테고리에 해당하는 선택 상품 없음"
    return f"{C.PRODUCT_GROUPS[p.product_group]} {len(p.products)}개 상품" if p.products != [C.NO_PRODUCT_MATCH] else "해당 상품 없음"


def params_summary(p: Params) -> dict:
    return {
        "기준일": p.base_date.isoformat(),
        "조회기간": f"{R.ym_label(p.ym_from)} ~ {R.ym_label(p.ym_to)}",
        "수주 기준 기간": (f"{R.ym_label(p.win_from) if p.win_from else '처음'} ~ {R.ym_label(p.win_to) if p.win_to else '끝'}" if (p.win_from or p.win_to) else "전체"),
        "집계 수준": {"all": "담당 전체", "team": "팀", "am": "AM"}[p.level],
        "팀": ", ".join(p.teams) or "전체",
        "AM": ", ".join(a.split("|")[-1] + f"({a.split('|')[0]})" for a in p.ams) or "전체",
        "ACR유형": ", ".join(p.types),
        "상품 카테고리": C.PRODUCT_GROUPS[p.product_group],
        "상품": product_summary(p),
        "검색": p.search or "없음",
        "ACR 기준": R.MODES[p.mode],
        "보조필터": ", ".join(x for x, on in [
            ("중대형퍼널제외=Y 제외", p.excl_midlarge), ("RMR제외=Y 제외", p.excl_rmr),
            ("확정자 입력 건만", p.confirmed_only)] if on) or "미적용",
        "업무 기준": p.th,
    }


# ================================================================ 공통 필터


def filter_df(ds: Dataset, p: Params, include_excluded: bool = False) -> pd.DataFrame:
    """조직·유형·상품·검색·보조필터 적용. 상태·기간은 각 지표 정의에서 적용한다.
    include_excluded=False 이면 Funnel번호 중복·누락 행(검토 대상)은 집계에서 뺀다."""
    if ds.empty:
        return pd.DataFrame()
    df = ds.df
    m = df["in_scope"].copy()
    if not include_excluded:
        m &= ~df["agg_excluded"]
    if p.teams:
        m &= df["team"].isin(p.teams)
    if p.ams:
        m &= df["am_key"].isin(p.ams)
    if p.types and set(p.types) != {"A", "C", "R"}:
        m &= df["acr_type"].isin(p.types)
    if p.products:
        sel = set(p.products)
        m &= df["product_names"].apply(lambda ns: bool(sel.intersection(ns)))
    if p.search:
        q = p.search.lower()
        m &= df["customer"].fillna("").str.lower().str.contains(q, regex=False) | \
            df["funnel_id"].fillna("").str.lower().str.contains(q, regex=False)
    if p.excl_midlarge:
        m &= df["midlarge_excl"].fillna("") != "Y"
    if p.excl_rmr:
        m &= df["rmr_excl"].fillna("") != "Y"
    if p.confirmed_only:
        m &= df["confirmer"].notna()
    if p.win_from or p.win_to:
        # 수주 기준 기간: 확정 건(Win·재계약완료)과 해지확정의 수주년월만 제한, 진행 중 Funnel은 그대로
        fixed = R.is_confirmed(df) | (df["status"] == "해지확정")
        w = df["win_ym"]
        ok = w.notna()
        if p.win_from:
            ok &= w >= p.win_from
        if p.win_to:
            ok &= w <= p.win_to
        m &= ~fixed | ok.fillna(False).astype(bool)
    return df[m]


def in_period(s: pd.Series, p: Params) -> pd.Series:
    return s.notna() & (s >= p.ym_from) & (s <= p.ym_to)


def fsum(s: pd.Series) -> float | None:
    """누락만 있으면 None(자료 없음), 하나라도 있으면 합계(0 포함)."""
    s = pd.to_numeric(s, errors="coerce")
    return float(s.sum()) if s.notna().any() else None


def amount_split(s: pd.Series) -> dict:
    s = pd.to_numeric(s, errors="coerce")
    return {
        "total": fsum(s), "positive": float(s[s > 0].sum()), "negative": float(s[s < 0].sum()),
        "pos_count": int((s > 0).sum()), "zero_count": int((s == 0).sum()), "neg_count": int((s < 0).sum()),
        "missing_count": int(s.isna().sum()),
    }


# ================================================================ 일정·갱신 판정

BUCKETS = ["이번 달", "다음 달", "이후", "예정월 경과", "예정월 미입력"]


def schedule_bucket(win_ym: pd.Series, p: Params) -> pd.Series:
    base, nxt = p.base_ym, R.ym_add(p.base_ym, 1)

    def f(v):
        if v is None or pd.isna(v):
            return "예정월 미입력"
        v = int(v)
        if v < base:
            return "예정월 경과"
        if v == base:
            return "이번 달"
        if v == nxt:
            return "다음 달"
        return "이후"
    return win_ym.apply(f)


def update_state(df: pd.DataFrame, p: Params) -> pd.DataFrame:
    base = pd.Timestamp(p.base_date)
    days = (base - df["updated_at"]).dt.days
    out = pd.DataFrame(index=df.index)
    out["days"] = days
    out["missing"] = df["updated_at"].isna()
    out["future"] = df["updated_at"] > base
    out["stale"] = days > p.th["stale_days"]
    return out


# ================================================================ 우선 확인 규칙

RULES = [
    # code, level(1=높음), label, action, 조건 설명
    ("OVERDUE", 1, "예정월 경과", "수주(재계약) 일정·현재 단계 확인",
     "진행 중(Pre Sales·제안완료) & 수주년월 < 기준월"),
    ("WIN_NO_REV", 1, "Win·매출발생년월 누락", "개통·매출 개시 일정 확인", "Win & 매출발생년월 없음"),
    ("RENEWAL_DECREASE", 1, "재계약 감액 예상", "감액 사유·방어 방안 확인",
     "R 진행 중 & (변경매출 < 기존매출 또는 월매출합계 < 0)"),
    ("LARGE_STALE", 1, "대형 사업·장기 미갱신", "진행상황·다음 활동 갱신",
     "진행 중 & 대형(A/C 계약기간매출 ≥ 기준, R 기존 월매출 ≥ 기준) & (미갱신 또는 갱신일 미입력)"),
    ("STALE_LONG", 1, "장기 미갱신(90일)", "AM 면담·진행상황 현행화",
     "진행 중 & 기준일 − 최근영업활동내역 저장일시 > 장기 미갱신 기준일수(기본 90일)"),
    ("PROB_DROP", 1, "가능성 하락", "하락 사유 확인·지원 필요 여부 판단",
     "진행 중 & 수주가능성 변경이력의 최근 가능성 < 직전 가능성"),
    ("RENEWAL_LOWPROB", 1, "재계약 임박·저확률", "해지 방어 대응",
     "R 진행 중 & 기준월 ≤ 수주년월 ≤ 기준월+임박개월 & 수주(재계약)가능성 ≤ 기준%(기본 30%)"),
    ("PROPOSAL_IMMINENT", 2, "제안완료·예정월 임박", "평가·계약 일정 확인",
     "제안완료 & 기준월 ≤ 수주년월 ≤ 기준월+임박개월"),
    ("HIGH_PROB_PRESALES", 2, "높은 입력 가능성·Pre Sales", "단계 갱신 또는 가능성 재확인",
     "Pre Sales & 수주(재계약)가능성 ≥ 기준%"),
    ("LARGE_RENEWAL", 2, "기존 월매출 큰 진행 중 재계약", "재계약 대응계획 확인",
     "R 진행 중 & 기존매출 ≥ 대형 재계약 기준"),
    ("UPDATE_MISSING", 2, "갱신일 미입력", "최근 활동 내역 등록", "진행 중 & 저장일시 없음"),
    ("LONG_STAY", 2, "장기 체류", "Drop 여부 판단 또는 재추진 계획",
     "진행 중 & 변경이력 최초 기록일로부터 장기 체류 기준일수(기본 365일) 초과"),
    ("STALE", 3, "미갱신(30일)", "진행상황·다음 활동 갱신",
     "진행 중 & 기준일 − 최근영업활동내역 저장일시 > 미갱신 기준일수(기본 30일)"),
    ("STRATEGY_MISSING", 3, "재계약전략 미등록", "대응계획 확인·전략 등록",
     "R 진행 중 & 재계약전략 등록여부 ≠ Y(N 또는 미입력)"),
    ("REV_BEFORE_WIN", 3, "매출발생년월이 수주년월보다 이전", "일정 입력 기준 확인",
     "Drop·Lose 제외 & 매출발생년월 < 수주년월 (자동 오류 확정 아님)"),
    ("WIN_FUTURE_REV", 3, "Win·매출개시 미래", "개통·매출 개시 예정 확인", "Win & 매출발생년월 > 기준월"),
    ("UPDATE_FUTURE", 3, "갱신일이 기준일 이후", "갱신일·기준일 확인", "저장일시 > 기준일"),
    ("AMOUNT_MISMATCH", 3, "금액 불일치", "원본 입력 기준 확인",
     "상품별 월매출 합계 ≠ 월매출합계 또는 R의 변경−기존 ≠ 월매출합계"),
]
RULE_MAP = {r[0]: r for r in RULES}


def compute_checks(df: pd.DataFrame, p: Params) -> pd.DataFrame:
    """행별 확인 사유(코드 목록)·우선순위·금액 기준. 한 Funnel은 한 행에 사유를 모아 표시."""
    if df.empty:
        return pd.DataFrame(columns=["codes", "level", "amount", "amount_basis"])
    st, t = df["status"], df["acr_type"]
    prog = st.isin(C.IN_PROGRESS)
    is_r = t == "R"
    upd = update_state(df, p)
    th = p.th
    base = p.base_ym
    imm_hi = R.ym_add(base, int(th["imminent_months"]))
    win = df["win_ym"]
    rev = df["rev_ym"]
    large = (~is_r & (df["contract_amt"] >= th["large_contract_amount"])) | \
            (is_r & (df["prev_monthly"] >= th["large_renewal_monthly"]))
    stale_or_missing = upd["stale"].fillna(False) | upd["missing"]
    decrease = is_r & prog & (
        ((df["new_monthly"] < df["prev_monthly"]) & df["new_monthly"].notna() & df["prev_monthly"].notna())
        | (df["monthly"] < 0))
    issues = df["issues"]
    cond = {
        "OVERDUE": prog & win.notna() & (win < base),
        "WIN_NO_REV": (st == "Win") & rev.isna(),
        "RENEWAL_DECREASE": decrease,
        "LARGE_STALE": prog & large.fillna(False) & stale_or_missing,
        "PROPOSAL_IMMINENT": (st == "제안완료") & win.notna() & (win >= base) & (win <= imm_hi),
        "HIGH_PROB_PRESALES": (st == "Pre Sales") & (df["prob"] >= th["high_probability"]),
        "LARGE_RENEWAL": is_r & prog & (df["prev_monthly"] >= th["large_renewal_monthly"]),
        "STALE": prog & upd["stale"].fillna(False),
        "STALE_LONG": prog & (upd["days"] > th["stale_long_days"]).fillna(False),
        "PROB_DROP": prog & (df["hist_last_p"] < df["hist_prev_p"]).fillna(False),
        "RENEWAL_LOWPROB": is_r & prog & win.notna() & (win >= base) & (win <= imm_hi) & (df["prob"] <= th["renewal_low_prob"]),
        "LONG_STAY": prog & ((pd.Timestamp(p.base_date) - df["hist_first_d"]).dt.days > th["long_stay_days"]).fillna(False),
        "UPDATE_MISSING": prog & upd["missing"],
        "STRATEGY_MISSING": is_r & prog & (df["strategy_reg"].fillna("") != "Y"),
        "REV_BEFORE_WIN": ~st.isin(["Drop", "Lose"]) & rev.notna() & win.notna() & (rev < win),
        "WIN_FUTURE_REV": (st == "Win") & rev.notna() & (rev > base),
        "UPDATE_FUTURE": upd["future"].fillna(False),
        "AMOUNT_MISMATCH": issues.apply(lambda x: "PRODUCT_SUM_DIFF" in x or "R_AMOUNT_MISMATCH" in x),
    }
    codes = pd.Series([[] for _ in range(len(df))], index=df.index, dtype=object)
    for code, *_ in RULES:
        mask = cond[code].fillna(False).astype(bool)
        for i in df.index[mask]:
            codes.at[i].append(code)
    out = pd.DataFrame(index=df.index)
    out["codes"] = codes
    out["level"] = codes.apply(lambda cs: min((RULE_MAP[c][1] for c in cs), default=None))
    # 사유에 대응하는 금액·기준
    amt = pd.Series(np.nan, index=df.index)
    basis = pd.Series("", index=df.index, dtype=object)
    m_ac_prog = prog & ~is_r
    m_r_prog = prog & is_r
    m_done = ~prog
    amt[m_ac_prog] = df.loc[m_ac_prog, "contract_amt"]
    basis[m_ac_prog] = "계약기간매출"
    amt[m_r_prog] = df.loc[m_r_prog, "prev_monthly"]
    basis[m_r_prog] = "기존 월매출"
    amt[m_done] = df.loc[m_done, "monthly"]
    basis[m_done] = "월매출합계(증감)"
    out["amount"] = amt
    out["amount_basis"] = basis
    return out


def checks_with_rows(df: pd.DataFrame, p: Params) -> pd.DataFrame:
    ck = compute_checks(df, p)
    if ck.empty:
        return ck
    ck = ck[ck["codes"].apply(len) > 0]
    return ck


# ================================================================ 행 직렬화


def _v(x):
    if x is None:
        return None
    if isinstance(x, (float, np.floating)):
        return None if not math.isfinite(float(x)) else float(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    if x is pd.NA or x is pd.NaT:
        return None
    if isinstance(x, pd.Timestamp):
        return x.strftime("%Y-%m-%d")
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    return x


def clean(o):
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return _v(o)


def products_text(ps: list[dict]) -> str:
    out = []
    for x in ps:
        amt = "" if x.get("amount") is None else f" {x['amount']:g}"
        out.append(f"{x.get('product') or '(상품 미입력)'}{amt}")
    return "; ".join(out)


def _lvl(v):
    try:
        return None if v is None or pd.isna(v) else int(v)
    except (TypeError, ValueError):
        return None


def row_record(r: pd.Series, ck: dict | None = None, acr: dict | None = None) -> dict:
    codes = (ck or {}).get("codes") or []
    return {
        "row": int(r["row"]),
        "funnel_id": r["funnel_id"],
        "customer": r["customer"],
        "team": r["team"], "am": r["am"], "am_key": r["am_key"],
        "acr_type": r["acr_type"] if isinstance(r["acr_type"], str) else r["acr_raw"],
        "status": r["status"],
        "win_ym": R.ym_label(r["win_ym"]),
        "rev_ym": R.ym_label(r["rev_ym"]),
        "term": _v(r["term"]) if not pd.isna(r["term"]) else r["term_raw"],
        "monthly": _v(r["monthly"]),
        "contract_amt": _v(r["contract_amt"]),
        "prev_monthly": _v(r["prev_monthly"]),
        "new_monthly": _v(r["new_monthly"]),
        "prob": r["prob_raw"],
        "products": products_text(r["products"]),
        "updated_at": _v(r["updated_at"]),
        "strategy_reg": r["strategy_reg"],
        "bid_no": r["bid_no"], "bid_name": r["bid_name"], "bid_method": r["bid_method"],
        "acr_included": None if acr is None else acr.get("included"),
        "acr_excl_reason": None if acr is None else acr.get("reason"),
        "agg_excluded": bool(r["agg_excluded"]),
        "issues": [ISSUE_LABELS.get(i, i) for i in r["issues"] if i != "OUT_OF_SCOPE_HQ"],
        "check_codes": codes,
        "checks": [RULE_MAP[c][2] for c in codes],
        "actions": list(dict.fromkeys(RULE_MAP[c][3] for c in codes)),
        "level": _lvl((ck or {}).get("level")),
        "check_amount": (ck or {}).get("amount"),
        "check_amount_basis": (ck or {}).get("amount_basis"),
        "first_reg": _v(r["hist_first_d"]),
        "reg_type": r["reg_type"] if isinstance(r["reg_type"], str) else None,
    }


# ================================================================ 화면: ACR


TERM_BANDS = (("one", "일회성(1개월)", 1, 1), ("short", "단기(2~11개월)", 2, 11), ("long", "Recurring(12개월 이상)", 12, 10**6))


def _r_renew_sum(con: pd.DataFrame, df: pd.DataFrame, p: Params) -> float:
    """R 재계약 증감 합: 상품 미선택이면 행별 (변경매출 − 기존매출), 상품 선택이면 상품 슬롯 증감. 카드(R 증감)와 같은 정의."""
    r = con[con["acr_type"] == "R"] if len(con) else con
    if not len(r):
        return 0.0
    if p.products:
        return float(r["delta"].sum())
    d = (pd.to_numeric(df["new_monthly"], errors="coerce") - pd.to_numeric(df["prev_monthly"], errors="coerce"))
    return float(r["row"].map(d).fillna(0).sum())


def term_bands(df: pd.DataFrame, p: Params) -> dict:
    """총 계약기간 구간별 기여매출(조회기간 반영분, 현재 ACR 기준). 회사 기준 Recurring = 계약기간 12개월 이상.
    A·C = 금액, R = 재계약 증감 + 해지 감소. 세 구간 합 = A+C+R 기여매출."""
    con, _ = R.contributions(df, p.mode, p.ym_from, p.ym_to, p.products)
    con = con[con["acr_type"].isin(p.types)]
    term = con["row"].map(df["term"]) if len(con) else pd.Series(dtype=float)
    out = {}
    for key, label, lo, hi in TERM_BANDS:
        g = con[(term >= lo) & (term <= hi)] if len(con) else con
        a = float(g.loc[g["acr_type"] == "A", "amount"].sum()) if len(g) else 0.0
        c = float(g.loc[g["acr_type"] == "C", "amount"].sum()) if len(g) else 0.0
        r = _r_renew_sum(g, df, p)
        ch = R.churn_contrib(df[(df["term"] >= lo) & (df["term"] <= hi)], p.mode, p.ym_from, p.ym_to, p.products)
        out[key] = {"label": label, "A": a, "C": c, "R": r + ch["amount"], "ACR": a + c + r + ch["amount"],
                    "count": int(g["row"].nunique()) + int(ch["funnels"])}
    return out


def r_split(df: pd.DataFrame, p: Params) -> dict:
    """R 증감을 기존 월매출(재계약 전 월매출) 100만원 이상 / 미만(미입력 포함)으로 구분. 재계약 증감 + 해지 감소, 합 = R 증감."""
    thr = rate_min_contract()
    big = (pd.to_numeric(df["prev_monthly"], errors="coerce") >= thr).fillna(False).astype(bool)
    out = {}
    for key, m in (("big", big), ("small", ~big)):
        sub = df[m]
        rt = R.retention_contrib(sub, p.mode, p.ym_from, p.ym_to, p.products)
        if rt["amount"] is None:
            con, _ = R.contributions(sub, p.mode, p.ym_from, p.ym_to, p.products)
            renew = float(con.loc[con["acr_type"] == "R", "delta"].sum()) if len(con) else 0.0
            n_r = int(con.loc[con["acr_type"] == "R", "row"].nunique()) if len(con) else 0
        else:
            renew, n_r = rt["amount"] - rt["prev_amount"], rt["funnels"]
        ch = R.churn_contrib(sub, p.mode, p.ym_from, p.ym_to, p.products)
        out[key] = {"renew": renew, "churn": ch["amount"], "R": renew + ch["amount"], "renew_n": n_r, "churn_n": ch["funnels"]}
    out["threshold_won"] = C.RATE_MIN_CONTRACT_WON
    return out


def acr_years_view(ds: Dataset, p: Params) -> dict:
    """연도별 기여매출: 수주연도(선택) 건이 각 연도 1~12월에 발생시키는 기여매출(현재 ACR 기준).
    A·C = 금액, R 증감 = 재계약 증감 + 해지 감소. 표시 연도 = acr_years(없으면 조회기간의 연도), acr_clip이면 조회기간으로 자름."""
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    conf_win = df.loc[R.is_confirmed(df) | (df["status"] == "해지확정"), "win_ym"].dropna()
    available = sorted({int(v) // 100 for v in conf_win})
    if p.acr_win_year:
        wy = df["win_ym"]
        df = df[(wy.notna() & (wy >= p.acr_win_year * 100 + 1) & (wy <= p.acr_win_year * 100 + 12)).fillna(False).astype(bool)]
    years = p.acr_years or list(range(p.ym_from // 100, p.ym_to // 100 + 1))
    rows = []
    for y in years:
        f, t = y * 100 + 1, y * 100 + 12
        if p.acr_clip:
            f, t = max(f, p.ym_from), min(t, p.ym_to)
        if f > t:
            continue
        con, _ = R.contributions(df, p.mode, f, t, p.products)
        con = con[con["acr_type"].isin(p.types)]
        ch = R.churn_contrib(df, p.mode, f, t, p.products)
        a = float(con.loc[con["acr_type"] == "A", "amount"].sum()) if len(con) else 0.0
        c = float(con.loc[con["acr_type"] == "C", "amount"].sum()) if len(con) else 0.0
        rr = _r_renew_sum(con, df, p)
        rows.append({"year": y, "ym_from": f, "ym_to": t, "A": a, "C": c, "AC": a + c, "R_renew": rr, "R_churn": ch["amount"],
                     "R": rr + ch["amount"], "ACR": a + c + rr + ch["amount"],
                     "funnels": int(con["row"].nunique()) + int(ch["funnels"]) if len(con) else int(ch["funnels"])})
    keys = ("A", "C", "AC", "R_renew", "R_churn", "R", "ACR")
    return {"win_year": p.acr_win_year, "available_win_years": available, "years": rows, "mode": p.mode,
            "total": {k: sum(r[k] for r in rows) for k in keys}}


def acr_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    res = R.compute_acr(df, p.mode, p.ym_from, p.ym_to, p.products, p.types)
    # R. 증감매출 = 재계약 증감(변경−기존) + 해지확정 감소액(같은 ACR 기준). 종합 현황 관리 지표와 같은 계산
    res["r_change"] = {"retention": R.retention_contrib(df, p.mode, p.ym_from, p.ym_to, p.products),
                       "churn": R.churn_contrib(df, p.mode, p.ym_from, p.ym_to, p.products)}
    res["term_bands"] = term_bands(df, p)
    res["r_split"] = r_split(df, p)
    res["basis"] = {
        "기간 기준": "매출발생년월" if p.mode == "start" else "매출발생년월부터 계약기간(월) 동안 매월 반영(시작월 포함)",
        "확정 조건": "A=Acq.+Win, C=Cul.+Win, R=Ret.+재계약완료",
        "금액": ("선택 상품·카테고리의 대응 월매출(상품1~5 슬롯 합)" if p.products else "월매출합계"),
        "상품 카테고리": C.PRODUCT_GROUPS[p.product_group] + (" — 전용회선 + 전용회선외 = 상품별 월매출 합계(월매출합계와 다른 행은 데이터 품질에 표시)" if p.product_group != "all" else ""),
        "R. 증감매출": "재계약 증감(재계약 후 − 기존, 계약기간 반영) + 해지확정 감소액(월매출합계 = −기존매출, R과 같은 기준). A+C+R 합계에 넣지 않음",
        "R 해석": ("상품 선택: R = 선택 상품 슬롯 금액(재계약 증감). 변경매출은 상품별 값이 없어 리텐션 매출 산출 불가" if p.products
                   else "R 재계약 = 재계약 후 월매출(변경매출, 참고). R 증감 = 재계약 증감(변경 − 기존) + 해지 감소. A+C+R = A + C + R 증감(2026-11 통일 산식)"),
        "누적": f"선택기간 시작월({R.ym_label(p.ym_from)})부터 누적",
        "Funnel 건수": "월별 반복 반영 횟수가 아닌 고유 Funnel 수",
        "주의": "계약기간 반영값은 현재 입력 상태·일정 기반 추정이며 청구·회계 실적이 아님" if p.mode == "term"
        else "해당 월에 시작되는 월매출 증감 규모이며 반복 청구 매출·회계 실적이 아님",
    }
    return res


# ================================================================ 화면: 종합 현황


def overview_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    acr = R.compute_acr(df, p.mode, p.ym_from, p.ym_to, p.products, ["A", "C", "R"])
    prog = df[df["status"].isin(C.IN_PROGRESS)]
    prog_ac = prog[prog["acr_type"].isin(["A", "C"])]
    prog_r = prog[prog["acr_type"] == "R"]
    churn = df[(df["status"] == "해지확정") & in_period(df["win_ym"], p)]
    ck = checks_with_rows(df, p)
    sched = schedule_bucket(prog["win_ym"], p)

    def rows_of(sub: pd.DataFrame, limit=15):
        cks = compute_checks(sub, p) if not sub.empty else None
        out = []
        for i, r in sub.head(limit).iterrows():
            out.append(row_record(r, None if cks is None else cks.loc[i].to_dict()))
        return out

    upcoming = prog[sched.isin(["이번 달", "다음 달"])].sort_values(["win_ym", "contract_amt"], ascending=[True, False], kind="mergesort")
    overdue = prog[sched == "예정월 경과"].sort_values("win_ym", kind="mergesort")
    r_dec = prog_r[(prog_r["new_monthly"] < prog_r["prev_monthly"]) | (prog_r["monthly"] < 0)]
    team_checks = []
    if not ck.empty:
        j = df.loc[ck.index, ["team", "am_key", "am"]].join(ck)
        key = "am_key" if p.level == "am" else "team"
        for k, g in j.groupby(key):
            cnt = {}
            for cs in g["codes"]:
                for c in cs:
                    cnt[c] = cnt.get(c, 0) + 1
            team_checks.append({"key": k, "team": g["team"].iloc[0], "am": g["am"].iloc[0] if key == "am_key" else None,
                                "funnels": int(len(g)), "level1": int((g["level"] == 1).sum()),
                                "by_code": cnt})
        team_checks.sort(key=lambda x: (-x["level1"], -x["funnels"]))
    return {
        "kpi": {
            "acr": acr["totals"],
            "acr_mode_label": R.MODES[p.mode],
            "prog_ac_count": int(len(prog_ac)),
            "prog_ac_amount": amount_split(prog_ac["contract_amt"]),
            "prog_r_count": int(len(prog_r)),
            "prog_r_prev": fsum(prog_r["prev_monthly"]),
            "churn_count": int(len(churn)),
            "churn_acr": R.churn_contrib(df, p.mode, p.ym_from, p.ym_to, p.products),
            "retention": R.retention_contrib(df, p.mode, p.ym_from, p.ym_to, p.products),
            "check_count": int(len(ck)),
            "check_level1": int((ck["level"] == 1).sum()) if not ck.empty else 0,
        },
        "acr_monthly": acr["monthly"],
        "acr_excluded": acr["excluded"],
        "upcoming": rows_of(upcoming, 20),
        "upcoming_count": int(len(upcoming)),
        "overdue": rows_of(overdue, 20),
        "overdue_count": int(len(overdue)),
        "renewal_decrease": rows_of(r_dec, 10),
        "renewal_decrease_count": int(len(r_dec)),
        "churn": rows_of(churn.sort_values("prev_monthly", ascending=False, kind="mergesort"), 10),
        "team_checks": team_checks,
        "priority": priority_rows(df, p, ck, limit=20),
        # ACR 수주(연도) 화면과 같은 계산(수주년월 집계연도, 계약기간매출, R = 변경매출 × 계약기간)
        "total_kpi": (lambda tv: {"year": tv["year"], **tv["totals"], "excluded": tv["excluded"],
                                   "r_ref": tv["r_ref"], "churn_ref": tv["churn_ref"], "r_split": tv["r_split"]})(total_view(ds, p)),
        "basis": {
            "ACR": f"{R.MODES[p.mode]} · 매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}",
            "진행 중": "현재상황 Pre Sales·제안완료 전체(기간 필터 미적용, 현재 상태 기준)",
            "진행 중 금액": "A/C 계약기간매출 / R 기존 월매출(원본값, 다른 열로 대체 안 함)",
            "해지확정": f"수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)} (해지월 아님)",
"R매출(리텐션)": f"재계약완료 건의 재계약 후 월매출(변경매출)을 {R.MODES[p.mode]}로 반영한 합계, 매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}. 증감이 아닌 확보 매출 전체. 종합 현황 A+C+R 기여매출 = A+C 기여매출 + R매출(리텐션)",
                        "R+해지 기여매출": f"R 기여매출 + 해지확정 감소액(월매출합계=−기존매출, R과 같은 {R.MODES[p.mode]}, 매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)})",
            "수주 예정": f"수주년월을 수주 예정월로 사용(업무 가정), 기준월 {R.ym_label(p.base_ym)}",
            "확인 필요": "우선 확인 규칙 1개 이상 해당 고유 Funnel(기간 무관)",
        },
    }


# ================================================================ 우선 확인 목록


def priority_rows(df: pd.DataFrame, p: Params, ck: pd.DataFrame | None = None, limit: int | None = None,
                  codes: list[str] | None = None) -> list[dict]:
    if ck is None:
        ck = checks_with_rows(df, p)
    if ck.empty:
        return []
    if codes:
        ck = ck[ck["codes"].apply(lambda cs: bool(set(cs) & set(codes)))]
    j = ck.assign(n=ck["codes"].apply(len), a=ck["amount"].abs().fillna(-1))
    j = j.sort_values(["level", "n", "a"], ascending=[True, False, False])
    if limit:
        j = j.head(limit)
    out = []
    for rank, (i, c) in enumerate(j.iterrows(), start=1):
        rec = row_record(df.loc[i], c.to_dict())
        rec["rank"] = rank
        out.append(rec)
    return out


def rules_table(p: Params) -> list[dict]:
    th = p.th
    return [{"code": c, "level": lv, "label": lb, "action": ac, "condition": cd} for c, lv, lb, ac, cd in RULES] + [
        {"code": "_TH", "level": None, "label": "적용 기준값", "action": "",
         "condition": f"미갱신 {th['stale_days']}일 초과 / 대형 A·C 계약기간매출 ≥ {th['large_contract_amount']:g} / "
                      f"대형 R 기존 월매출 ≥ {th['large_renewal_monthly']:g} / 임박 기준월+{th['imminent_months']}개월 / "
                      f"높은 가능성 ≥ {th['high_probability']:g}% / 장기 미갱신 {th['stale_long_days']}일 초과 / "
                      f"장기 체류 {th['long_stay_days']}일 초과 / 재계약 저확률 ≤ {th['renewal_low_prob']:g}% (금액은 원본 단위)"}]


# ================================================================ 화면: 수주·Funnel


PROB_BINS = [("0%", 0, 0), ("1~29%", 1, 29.999), ("30~49%", 30, 49.999), ("50~69%", 50, 69.999),
             ("70~89%", 70, 89.999), ("90~100%", 90, 100)]


def prob_bin(v) -> str:
    if v is None or pd.isna(v):
        return "미확인"
    for lb, lo, hi in PROB_BINS:
        if lo <= v <= hi:
            return lb
    return "미확인"


def reason_table(s: pd.Series) -> dict:
    total = int(len(s))
    vc = s.fillna("(미입력)").value_counts()
    missing = int(s.isna().sum())
    return {"total": total, "missing": missing, "missing_ratio": (missing / total) if total else None,
            "items": [{"reason": k, "count": int(v)} for k, v in vc.items()]}


def funnel_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    ac = df[df["acr_type"].isin(["A", "C"])]
    rr = df[df["acr_type"] == "R"]
    # ① 현재 단계 분포(수주년월 기간 내)
    stage = []
    acp = ac[in_period(ac["win_ym"], p)]
    for s in ["Pre Sales", "제안완료", "Win", "Lose", "Drop"]:
        g = acp[acp["status"] == s]
        stage.append({"status": s, "count": int(len(g)), "amount": fsum(g["contract_amt"])})
    stage_r = []
    rp = rr[in_period(rr["win_ym"], p)]
    for s in ["Pre Sales", "제안완료", "재계약완료", "해지확정"]:
        g = rp[rp["status"] == s]
        stage_r.append({"status": s, "count": int(len(g)), "prev": fsum(g["prev_monthly"]),
                        "new": fsum(g["new_monthly"]), "monthly": fsum(g["monthly"])})
    # ② 수주 예정 일정(진행 중 A/C, 기간 무관)
    prog_ac = ac[ac["status"].isin(C.IN_PROGRESS)]
    b = schedule_bucket(prog_ac["win_ym"], p)
    sched = []
    for k in BUCKETS:
        g = prog_ac[b == k]
        sched.append({"bucket": k, "count": int(len(g)), "amount": amount_split(g["contract_amt"])})
    # 진행 중 A/C 기간 중(수주 예정월이 조회기간 시작월~종료월) / 기간 이후(종료월 다음 달부터)
    wy = prog_ac["win_ym"]
    inp = in_period(wy, p)
    aft = (wy.notna() & (wy > p.ym_to)).fillna(False).astype(bool)
    gp, ga = prog_ac[inp], prog_ac[aft]
    sched_period = {"ym_from": p.ym_from, "ym_to": p.ym_to,
                    "in": {"count": int(len(gp)), "amount": amount_split(gp["contract_amt"]),
                           "overdue": int((gp["win_ym"] < p.base_ym).sum())},
                    "after": {"count": int(len(ga)), "amount": amount_split(ga["contract_amt"])}}
    # ③ 확인 필요(진행 중 A/C + Win 일정 특이)
    ck = checks_with_rows(ac, p)
    fcodes = ["OVERDUE", "PROPOSAL_IMMINENT", "HIGH_PROB_PRESALES", "LARGE_STALE", "STALE_LONG", "PROB_DROP",
              "LONG_STAY", "REV_BEFORE_WIN", "WIN_NO_REV", "WIN_FUTURE_REV"]
    code_counts = []
    for c in fcodes:
        n = int(ck["codes"].apply(lambda cs: c in cs).sum()) if not ck.empty else 0
        code_counts.append({"code": c, "label": RULE_MAP[c][2], "action": RULE_MAP[c][3], "count": n})
    # ④ 수주 가능성(진행 중 A/C)
    bins = []
    pb = prog_ac["prob"].apply(prob_bin)
    for lb in [x[0] for x in PROB_BINS] + ["미확인"]:
        g = prog_ac[pb == lb]
        amt = g["contract_amt"]
        valid = g[amt.notna() & g["prob"].notna()]
        bins.append({"bin": lb, "count": int(len(g)), "amount": amount_split(amt),
                     "weighted": float((valid["contract_amt"] * valid["prob"] / 100).sum()) if len(valid) else (None if lb == "미확인" else 0.0)})
    vw = prog_ac[prog_ac["contract_amt"].notna() & prog_ac["prob"].notna()]
    weighted_total = {
        "positive": float((vw.loc[vw["contract_amt"] > 0, "contract_amt"] * vw.loc[vw["contract_amt"] > 0, "prob"] / 100).sum()),
        "negative": float((vw.loc[vw["contract_amt"] < 0, "contract_amt"] * vw.loc[vw["contract_amt"] < 0, "prob"] / 100).sum()),
        "included": int(len(vw)), "excluded": int(len(prog_ac) - len(vw)),
    }
    # ⑤ 종결 결과(A/C, 수주년월 기간 내 현재 종결상태)
    closed = acp[acp["status"].isin(["Win", "Lose", "Drop"])]
    w = int((closed["status"] == "Win").sum())
    lo = int((closed["status"] == "Lose").sum())
    dr = int((closed["status"] == "Drop").sum())
    outcome = {
        "win": w, "lose": lo, "drop": dr,
        "win_amount": fsum(closed.loc[closed["status"] == "Win", "contract_amt"]),
        "lose_amount": fsum(closed.loc[closed["status"] == "Lose", "contract_amt"]),
        "drop_amount": fsum(closed.loc[closed["status"] == "Drop", "contract_amt"]),
        "win_rate": (w / (w + lo)) if (w + lo) > 0 else None,
        "by_type": [],
    }
    for t in ("A", "C"):
        g = closed[closed["acr_type"] == t]
        tw, tl = int((g["status"] == "Win").sum()), int((g["status"] == "Lose").sum())
        outcome["by_type"].append({"type": t, "win": tw, "lose": tl, "drop": int((g["status"] == "Drop").sum()),
                                   "win_rate": tw / (tw + tl) if (tw + tl) else None})
    reasons = {
        "win": reason_table(closed.loc[closed["status"] == "Win", "winloss_reason"]),
        "lose": reason_table(closed.loc[closed["status"] == "Lose", "winloss_reason"]),
        "drop": reason_table(closed.loc[closed["status"] == "Drop", "drop_reason"]),
    }
    return {
        "stage": stage, "stage_r": stage_r, "schedule": sched, "sched_period": sched_period, "check_counts": code_counts,
        "checks": priority_rows(ac, p, ck, limit=50, codes=fcodes),
        "prob_bins": bins, "weighted_total": weighted_total, "outcome": outcome, "reasons": reasons,
        "basis": {
            "단계 분포": f"A/C, 수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}의 현재 상태 분포(과거 단계 이력·전환율 아님)",
            "금액": "진행 중 Funnel의 계약금액 = 원본 계약기간매출(누락 시 대체하지 않음)",
            "수주 예정": f"진행 중 A/C 전체, 수주년월을 수주 예정월로 사용(업무 가정), 기준월 {R.ym_label(p.base_ym)}; 경과는 기준월보다 이전인 경우만",
            "가중 추정": "유효한 계약기간매출 × 입력 가능성(%) — 통계적으로 검증된 예측이 아닌 입력값 기반 참고치. 원본 '수주가능매출'과 동일시하지 않음",
            "수주율": "승패 결정 건 기준 수주율 = Win/(Win+Lose), Drop 분모 제외, 분모 0이면 산출 불가. 수주년월 기준 현재 종결상태",
        },
    }


# ================================================================ 화면: 재계약·해지


def renewal_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    rr = df[df["acr_type"] == "R"]
    prog = rr[rr["status"].isin(C.IN_PROGRESS)]
    b = schedule_bucket(prog["win_ym"], p)
    sched = []
    for k in BUCKETS:
        g = prog[b == k]
        sched.append({"bucket": k, "count": int(len(g)), "prev": fsum(g["prev_monthly"]),
                      "new": fsum(g["new_monthly"]), "monthly": fsum(g["monthly"])})
    prog_amt = {"count": int(len(prog)), "prev": fsum(prog["prev_monthly"]), "new": fsum(prog["new_monthly"]),
                "monthly": fsum(prog["monthly"])}
    done = rr[(rr["status"] == "재계약완료") & in_period(rr["win_ym"], p)]
    cls = pd.Series("미확인", index=done.index)
    cls[done["monthly"] > 0] = "증액"
    cls[done["monthly"] == 0] = "동일"
    cls[done["monthly"] < 0] = "감액"
    change = []
    for k in ["증액", "동일", "감액", "미확인"]:
        g = done[cls == k]
        change.append({"class": k, "count": int(len(g)), "prev": fsum(g["prev_monthly"]),
                       "new": fsum(g["new_monthly"]), "monthly": fsum(g["monthly"])})
    mismatch = int(done["issues"].apply(lambda x: "R_AMOUNT_MISMATCH" in x).sum())
    valid = done[(done["prev_monthly"] > 0) & done["new_monthly"].notna()]
    rate = None
    if len(valid) and valid["prev_monthly"].sum() > 0:
        rate = (valid["new_monthly"].sum() - valid["prev_monthly"].sum()) / valid["prev_monthly"].sum()
    churn = rr[(rr["status"] == "해지확정") & in_period(rr["win_ym"], p)]
    key = "am_key" if p.level == "am" else "team"
    by_org = []
    for k, g in churn.groupby(key):
        by_org.append({"key": k, "team": g["team"].iloc[0], "am": g["am"].iloc[0] if key == "am_key" else None,
                       "count": int(len(g)), "prev": fsum(g["prev_monthly"]), "new": fsum(g["new_monthly"]),
                       "monthly": fsum(g["monthly"])})
    by_org.sort(key=lambda x: -x["count"])
    ck = checks_with_rows(rr, p)
    rcodes = ["OVERDUE", "RENEWAL_LOWPROB", "LARGE_RENEWAL", "RENEWAL_DECREASE", "STALE_LONG", "PROB_DROP",
              "LONG_STAY", "STRATEGY_MISSING", "STALE", "LARGE_STALE", "UPDATE_MISSING"]
    code_counts = [{"code": c, "label": RULE_MAP[c][2], "action": RULE_MAP[c][3],
                    "count": int(ck["codes"].apply(lambda cs: c in cs).sum()) if not ck.empty else 0} for c in rcodes]
    return {
        "schedule": sched, "prog_amount": prog_amt,
        "change": change, "mismatch": mismatch,
        "change_rate": {"rate": rate, "included": int(len(valid)), "excluded": int(len(done) - len(valid))},
        "done_count": int(len(done)),
        "churn": {"count": int(len(churn)), "prev": fsum(churn["prev_monthly"]), "new": fsum(churn["new_monthly"]),
                  "monthly": fsum(churn["monthly"]), "by_org": by_org,
                  "reason": reason_table(churn["churn_reason"]), "type": reason_table(churn["churn_type"])},
        "check_counts": code_counts,
        "checks": priority_rows(rr, p, ck, limit=50, codes=rcodes),
        "basis": {
            "재계약 예정": f"R 진행 중 전체, 수주년월을 재계약 예정월로 사용(업무 가정). 기존 계약 만료일은 원본에 없어 표시하지 않음",
            "재계약 완료": f"R 재계약완료, 수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}; 증액/동일/감액은 월매출합계 부호 기준",
            "증감률": "(변경매출 합계 − 기존매출 합계) / 기존매출 합계, 기존매출이 양수이고 변경매출이 있는 동일 대상만(행별 평균 아님)",
            "해지확정": f"R 해지확정, 수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)} — 실제 해지·청구중단일이 없어 해지월로 단정하지 않음. 확정 ACR 합계에서 제외",
            "미산출": "대상 집단·결과 정의가 확인되지 않아 재계약 성공률·고객 유지율은 산출하지 않음",
        },
    }


# ================================================================ 화면: 팀·AM


def team_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    key = "am_key" if p.level == "am" else "team"
    acr = R.compute_acr(df, p.mode, p.ym_from, p.ym_to, p.products, ["A", "C"])
    acr_org = {r["key"]: r for r in (acr["by_am"] if key == "am_key" else acr["by_team"])}
    acr_r = R.compute_acr(df, p.mode, p.ym_from, p.ym_to, p.products, ["R"])
    acr_r_org = {r["key"]: r for r in (acr_r["by_am"] if key == "am_key" else acr_r["by_team"])}
    ck = compute_checks(df, p)
    upd = update_state(df, p)
    prog = df["status"].isin(C.IN_PROGRESS)
    is_r = df["acr_type"] == "R"
    is_ac = df["acr_type"].isin(["A", "C"])
    imm_hi = R.ym_add(p.base_ym, int(p.th["imminent_months"]))
    req_codes = {"YM_MISSING_WIN", "YM_MISSING_REV", "YM_ERROR_WIN", "YM_ERROR_REV", "MONTHLY_MISSING",
                 "TERM_MISSING", "TERM_ZERO", "TERM_NEG", "TERM_FRACTION", "TEAM_MISSING", "AM_MISSING",
                 "NUM_ERROR", "TYPE_UNKNOWN", "STATUS_UNKNOWN"}
    rows = []
    for k, g in df.groupby(key):
        gi = g.index
        pa = g[prog.loc[gi] & is_ac.loc[gi]]
        pr = g[prog.loc[gi] & is_r.loc[gi]]
        win = g[is_ac.loc[gi] & (g["status"] == "Win") & in_period(g["win_ym"], p)]
        rdone = g[is_r.loc[gi] & (g["status"] == "재계약완료") & in_period(g["win_ym"], p)]
        cg = ck.loc[gi]
        o = acr_org.get(k, {})
        rows.append({
            "key": k, "team": g["team"].iloc[0], "am": g["am"].iloc[0] if key == "am_key" else None,
            "prog_ac_count": int(len(pa)), "prog_ac_amount": fsum(pa["contract_amt"]),
            "imminent": int((g["status"].isin(C.IN_PROGRESS) & g["win_ym"].notna() & (g["win_ym"] >= p.base_ym) & (g["win_ym"] <= imm_hi)).sum()),
            "overdue": int((g["status"].isin(C.IN_PROGRESS) & g["win_ym"].notna() & (g["win_ym"] < p.base_ym)).sum()),
            "win_count": int(len(win)), "win_amount": fsum(win["contract_amt"]),
            "acr_ac": o.get("AC", 0.0), "acr_ac_funnels": o.get("funnels", 0),
            "acr_r": acr_r_org.get(k, {}).get("R", 0.0),
            "acr_rc": acr_r_org.get(k, {}).get("RC", 0.0),
            "acr_acr": o.get("AC", 0.0) + acr_r_org.get(k, {}).get("RC", 0.0),
            "prog_r_count": int(len(pr)), "prog_r_prev": fsum(pr["prev_monthly"]),
            "renewal_decrease_done": int((rdone["monthly"] < 0).sum()),
            "renewal_decrease_expected": int(cg["codes"].apply(lambda cs: "RENEWAL_DECREASE" in cs).sum()),
            "churn": int((is_r.loc[gi] & (g["status"] == "해지확정") & in_period(g["win_ym"], p)).sum()),
            "stale": int((prog.loc[gi] & upd.loc[gi, "stale"].fillna(False)).sum()),
            "update_missing": int((prog.loc[gi] & upd.loc[gi, "missing"]).sum()),
            "missing_info": int(g["issues"].apply(lambda x: bool(req_codes & set(x))).sum()),
            "check_funnels": int((cg["codes"].apply(len) > 0).sum()),
            "check_level1": int((cg["level"] == 1).sum()),
        })
    rows.sort(key=lambda x: -(x["acr_ac"] or 0))
    return {
        "level": "am" if key == "am_key" else "team", "rows": rows,
        "basis": {
            "A/C 기여매출": f"확정 A/C 월매출 증감액 합계 · {R.MODES[p.mode]}, 매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}",
            "R매출(리텐션)": "재계약완료 건의 재계약 후 월매출(변경매출) 합계(상품 선택 시 상품 슬롯 증감), 같은 ACR 기준·기간",
            "A+C+R 기여매출": "A/C 기여매출 + R매출(리텐션)",
            "Win·재계약완료·해지확정": f"수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}",
            "진행 중·임박·경과·미갱신": f"현재 진행 중 전체, 기준일 {p.base_date.isoformat()}, 임박=기준월~+{p.th['imminent_months']}개월, 미갱신 {p.th['stale_days']}일 초과",
            "최근 갱신": "최근영업활동내역 저장일시 기준(실제 고객 접촉일·활동 횟수 아님)",
            "필수정보 누락": "년월·월매출합계·계약기간·조직·유형·상태 누락/오류 또는 숫자 변환 실패",
            "성과등급": "목표·보유고객 규모 자료가 없어 자동 성과등급은 산출하지 않음",
        },
    }


# ================================================================ 화면: 고객·상품·입찰


def insight_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    # 확정 ACR 기여매출: 화면의 ACR 기준(p.mode)을 그대로 따름(계약기간 반영 시 매월 반영분 합계)
    types = [t for t in (p.types or ["A", "C", "R"]) if t in ("A", "C", "R")] or ["A", "C", "R"]
    # A+C+R(통일 산식) = A·C 매출 + R 증감(R 행 증감 + 해지 감소)
    con_all, _ = R.contributions(df, p.mode, p.ym_from, p.ym_to, None)
    con_all = con_all[con_all["acr_type"].isin(types)]
    con_all = con_all.assign(net=np.where(con_all["acr_type"] == "R", con_all["delta"], con_all["amount"]))
    parts = [con_all[["row", "net"]]]
    if "R" in types:
        sub = df[df["status"] == "해지확정"].copy()
        if len(sub):
            sub["status"] = sub["acr_type"].map(C.ACR_CONFIRMED_STATUS)
            sub["new_monthly"] = sub["monthly"]
            chc, _ = R.contributions(sub, p.mode, p.ym_from, p.ym_to, None)
            chc = chc[chc["acr_type"] == "R"]
            parts.append(chc.assign(net=chc["amount"])[["row", "net"]])
    allc = pd.concat(parts) if len(parts) > 1 else parts[0]
    row_amt = allc.groupby("row")["net"].sum() if len(allc) else pd.Series(dtype=float)
    # 고객사 표시명 기준
    cust = []
    for name, g in df.groupby(df["customer"].fillna("(고객사 미입력)")):
        ra = row_amt[row_amt.index.isin(g.index)]
        cust.append({"customer": name, "funnels": int(len(g)),
                     "in_progress": int(g["status"].isin(C.IN_PROGRESS).sum()),
                     "acr": float(ra.sum()) if len(ra) else 0.0,
                     "churn": int((g["status"] == "해지확정").sum()),
                     "teams": ", ".join(sorted(g["team"].unique()))})
    cust.sort(key=lambda x: (-x["funnels"], x["customer"]))
    # 상품별(상품1~5 짝 처리, 상품 대응 월매출만 합산, Funnel 금액은 고유 Funnel당 1회)
    names = sorted({n for ns in df["product_names"] for n in ns})
    prod = []
    for nm in names:
        has = df[df["product_names"].apply(lambda ns: nm in ns)]
        a = R.compute_acr(has, p.mode, p.ym_from, p.ym_to, [nm], p.types)
        pa = has[has["status"].isin(C.IN_PROGRESS) & has["acr_type"].isin(["A", "C"])]
        prod.append({"product": nm, "funnels": int(len(has)),
                     "acr_A": a["totals"]["A"], "acr_C": a["totals"]["C"], "acr_R": a["totals"]["RC"],
                     "acr_ACR": a["totals"]["ACRN"], "acr_funnels": a["totals"]["funnels"],
                     "prog_ac_count": int(len(pa)), "prog_ac_contract_amt": fsum(pa["contract_amt"])})
    prod.sort(key=lambda x: -x["funnels"])
    diff = df[df["issues"].apply(lambda x: "PRODUCT_SUM_DIFF" in x)]
    # 공공입찰
    bids = df[df["bid_no"].notna()]
    groups = []
    for no, g in bids.groupby("bid_no"):
        groups.append({"bid_no": no, "bid_name": g["bid_name"].dropna().iloc[0] if g["bid_name"].notna().any() else None,
                       "funnels": int(len(g)),
                       "rows": [row_record(r) for _, r in g.iterrows()]})
    groups.sort(key=lambda x: -x["funnels"])
    ac = df[df["acr_type"].isin(["A", "C"]) & in_period(df["win_ym"], p)]
    method = []
    for mth, g in ac.groupby(ac["bid_method"].fillna("(미입력)")):
        method.append({"method": mth, "total": int(len(g)),
                       **{s: int((g["status"] == s).sum()) for s in ["Pre Sales", "제안완료", "Win", "Lose", "Drop"]},
                       "contract_amt": fsum(g["contract_amt"])})
    method.sort(key=lambda x: -x["total"])
    qual = reason_table(ac["qualification"])
    period = df[in_period(df["win_ym"], p)]
    reasons = {
        "win": reason_table(period.loc[period["acr_type"].isin(["A", "C"]) & (period["status"] == "Win"), "winloss_reason"]),
        "lose": reason_table(period.loc[period["acr_type"].isin(["A", "C"]) & (period["status"] == "Lose"), "winloss_reason"]),
        "drop": reason_table(period.loc[period["status"] == "Drop", "drop_reason"]),
        "churn_reason": reason_table(period.loc[period["status"] == "해지확정", "churn_reason"]),
        "churn_type": reason_table(period.loc[period["status"] == "해지확정", "churn_type"]),
    }
    return {
        "customers": cust[:200], "customer_count_display": len(cust),
        "customer_warning": customer_fill_warning(df),
        "products": prod, "product_diff_count": int(len(diff)),
        "bid_groups": groups, "bid_funnels": int(len(bids)),
        "bid_methods": method, "qualification": qual, "reasons": reasons,
        "basis": {
            "고객": "고객사 표시명 기준(마스킹된 이름이 같아도 같은 고객으로 단정하지 않음). 고객 코드가 없어 고유·신규 고객 수와 유지율은 산출하지 않음",
            "고객 ACR": f"{R.MODES[p.mode]} 확정 ACR 기여매출, 매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}",
            "상품 ACR": "선택 상품 슬롯(상품1~5)의 대응 월매출만 합산(Funnel 전체금액 반복 합산 없음)",
            "상품 계약기간매출": "선택 상품을 보유한 Funnel 전체금액, 고유 Funnel당 1회 반영",
            "R 변경매출": "상품별 배분 근거가 없어 배분하지 않음",
            "입찰": "같은 입찰공고번호의 Funnel을 묶어 보여줄 뿐 중복으로 처리·삭제하지 않음. 입찰 마감일은 원본에 없어 표시하지 않음",
            "입찰방식·사유": f"수주년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)}, 자유 입력 원문 그대로 집계",
        },
    }


# ================================================================ 화면: ACR 수주(Pre-sales)

PS_BINS = [("30%이하", 0, 29.999), ("30%이상", 30, 39.999), ("40%이상", 40, 49.999), ("50%이상", 50, 59.999),
           ("60%이상", 60, 69.999), ("70%이상", 70, 79.999), ("80%이상", 80, 89.999), ("90%이상", 90, 99.999),
           ("100%이상", 100, 100)]
PS_LABELS = [b[0] for b in PS_BINS]


def ps_bin(v) -> str:
    if v is None or pd.isna(v):
        return "미확인"
    for lb, lo, hi in PS_BINS:
        if lo <= v <= hi:
            return lb
    return "미확인"


def _ps_amount(r: pd.Series, sel: set[str]) -> float | None:
    if sel:
        a, _ = R.product_amount(r["products"], sel)
        return a
    v = r["monthly"]
    return None if pd.isna(v) else float(v)


def presales_view(ds: Dataset, p: Params) -> dict:
    """진행 중(Pre Sales·제안완료) Funnel의 예상 ACR 월매출을 유형·수주(재계약) 가능성 구간별로 집계."""
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    sel = set(p.products)
    prog = df[df["status"].isin(C.IN_PROGRESS)]
    months = R.ym_range(p.ym_from, p.ym_to)
    out = {}
    for t in ("A", "C", "R"):
        g_all = prog[prog["acr_type"] == t]
        g = g_all[in_period(g_all["rev_ym"], p)].copy()
        g["amt"] = [_ps_amount(r, sel) for _, r in g.iterrows()]
        g["band"] = g["prob"].apply(ps_bin)
        bins = []
        for lb in PS_LABELS + ["미확인"]:
            b = g[g["band"] == lb]
            valid = b[b["amt"].notna() & b["prob"].notna()]
            bins.append({
                "band": lb, "count": int(len(b)),
                "presales": int((b["status"] == "Pre Sales").sum()), "proposal": int((b["status"] == "제안완료").sum()),
                "monthly": fsum(b["amt"]), "contract": fsum(b["contract_amt"]),
                "prev": fsum(b["prev_monthly"]), "new": fsum(b["new_monthly"]),
                "weighted": (float((valid["amt"] * valid["prob"] / 100).sum()) if len(valid) else 0.0) if lb != "미확인" else None,
            })
        cc, cm = 0, 0.0
        for rec in reversed(bins[:-1]):  # 100%이상부터 아래로 누적(해당 % 이상 합계)
            cc += rec["count"]
            cm += rec["monthly"] or 0.0
            rec["cum_count"], rec["cum_monthly"] = cc, cm
        bins[-1]["cum_count"], bins[-1]["cum_monthly"] = None, None
        monthly = []
        for ym in months:
            gm = g[g["rev_ym"] == ym]
            by = {lb: float(gm.loc[gm["band"] == lb, "amt"].sum()) for lb in PS_LABELS + ["미확인"]}
            monthly.append({"ym": ym, "label": R.ym_label(ym), "bands": by, "total": float(gm["amt"].sum()),
                            "count": int(len(gm))})
        out[t] = {
            "bins": bins, "monthly": monthly,
            "totals": {"count": int(len(g)), "monthly": fsum(g["amt"]), "contract": fsum(g["contract_amt"]),
                       "prev": fsum(g["prev_monthly"]), "new": fsum(g["new_monthly"]),
                       "weighted": float(sum(rec["weighted"] or 0.0 for rec in bins[:-1]))},
            "excluded": {"rev_ym_missing": int(g_all["rev_ym"].isna().sum()),
                         "out_of_period": int((g_all["rev_ym"].notna() & ~in_period(g_all["rev_ym"], p)).sum())},
        }
    summ = {t: out[t]["totals"] for t in out}
    return {
        "bands": PS_LABELS, "types": out, "summary": summ,
        "basis": {
            "대상": "현재상황 Pre Sales·제안완료(진행 중), 유형별 A/C/R",
            "기간": f"매출발생년월 {R.ym_label(p.ym_from)}~{R.ym_label(p.ym_to)} (매출발생년월 미입력·기간 밖 건은 제외 건수로 표시)",
            "금액": ("선택 상품·카테고리의 대응 월매출(상품1~5)" if p.products else "월매출합계") + " = 수주 시 예상 ACR 월매출 증감액(R은 재계약 증감, 음수 유지)",
            "가능성 구간": "수주(재계약)가능성의 명시적 % 값. 30%이하=0~29%, 30%이상=30~39%, … 90%이상=90~99%, 100%이상=100%. 값이 없거나 %가 아니면 미확인",
            "누적": "‘해당 % 이상 누적’ = 그 구간 이상 모든 구간의 합(예: 70%이상 누적 = 70~100%)",
            "가중": "월매출 × 가능성(%) — 입력 가능성 기반 참고치이며 통계적 예측이 아님",
            "주의": "확정 ACR(기여매출)과 합산하지 않음. 진행 중 기회의 현재 입력값 기준",
        },
    }


# ================================================================ 화면: ACR 수주(연도) — 구 ACR 수주(계약기간)


def _total_amount(r: pd.Series, sel: set[str]) -> float | None:
    """계약기간매출(=월매출합계×계약기간). 상품 선택 시 선택 상품 월매출 × 계약기간."""
    if sel:
        a, _ = R.product_amount(r["products"], sel)
        if a is None or pd.isna(r["term"]):
            return None
        return float(a) * int(r["term"])
    v = r["contract_amt"]
    return None if pd.isna(v) else float(v)


def total_rows(df: pd.DataFrame, p: Params) -> tuple[pd.DataFrame, dict]:
    """확정(A·C=Win, R=재계약완료) & 수주년월이 집계연도 1~12월인 건. (포함 행[amt 포함], 제외 사유별 건수)"""
    lo, hi = p.total_year * 100 + 1, p.total_year * 100 + 12
    conf = df[R.is_confirmed(df)]
    win = conf["win_ym"]
    in_y = (win.notna() & (win >= lo) & (win <= hi)).fillna(False).astype(bool)
    g = conf[in_y].copy()
    sel = set(p.products)
    g["amt"] = [_total_amount(r, sel) for _, r in g.iterrows()] if len(g) else []
    g["amt"] = pd.to_numeric(g["amt"], errors="coerce").astype(float)
    g["dlt"] = g["amt"]  # 증감 기준 계약기간매출(R 감액·증액 판정용)
    if not sel and len(g):
        # 2026-11: R = 재계약 후 월매출(변경매출) × 계약기간(리텐션 계약기간 매출). 상품 선택 시는 상품 슬롯(증감) 유지
        isr = g["acr_type"] == "R"
        g.loc[isr, "amt"] = (pd.to_numeric(g.loc[isr, "new_monthly"], errors="coerce") * pd.to_numeric(g.loc[isr, "term"], errors="coerce")).astype(float)
    excl = {}
    n_miss = int(g["amt"].isna().sum())
    if n_miss:
        excl["계약기간매출(R은 변경매출·계약기간, 상품 선택 시 상품 월매출·계약기간) 누락"] = n_miss
    n_win = int(conf["win_ym"].isna().sum())
    if n_win:
        excl["수주년월 누락"] = n_win
    return g[g["amt"].notna()], excl


def _total_churn_rows(df: pd.DataFrame, p: Params) -> tuple[pd.DataFrame, int]:
    """해지확정(수주년월이 집계연도) 행별 감소액 × 계약기간. (행 표[win_ym·team·am_key·am·amt], 계산 제외 건수)"""
    lo, hi = p.total_year * 100 + 1, p.total_year * 100 + 12
    ch = df[(df["status"] == "해지확정") & df["win_ym"].notna()]
    ch = ch[(ch["win_ym"] >= lo) & (ch["win_ym"] <= hi)]
    sel = set(p.products)
    out, ex = [], 0
    for _, r in ch.iterrows():
        if sel:
            a, has = R.product_amount(r["products"], sel)
            if not has:
                continue
        else:
            a = r["monthly"]
        if a is None or pd.isna(a) or pd.isna(r["term"]):
            ex += 1
            continue
        out.append({"win_ym": int(r["win_ym"]), "team": r["team"], "am_key": r["am_key"], "am": r["am"], "amt": float(a) * int(r["term"])})
    return pd.DataFrame(out, columns=["win_ym", "team", "am_key", "am", "amt"]), ex


def _total_churn(df: pd.DataFrame, p: Params) -> dict:
    """해지확정(수주년월이 집계연도) 감소액 × 계약기간. 월매출합계(=−기존매출, 상품 선택 시 슬롯 금액) × 계약기간.
    R. 증감매출(재계약 증감 + 해지 감소)용. A+C+R 합계와 별도."""
    lo, hi = p.total_year * 100 + 1, p.total_year * 100 + 12
    ch = df[(df["status"] == "해지확정") & df["win_ym"].notna()]
    ch = ch[(ch["win_ym"] >= lo) & (ch["win_ym"] <= hi)]
    sel = set(p.products)
    amt, n, ex = 0.0, 0, 0
    for _, r in ch.iterrows():
        if sel:
            a, has = R.product_amount(r["products"], sel)
            if not has:
                continue
        else:
            a = r["monthly"]
        if a is None or pd.isna(a) or pd.isna(r["term"]):
            ex += 1
            continue
        amt += float(a) * int(r["term"]); n += 1
    return {"amount": amt, "count": n, "excluded": ex}


def _total_r_split(df: pd.DataFrame, rr: pd.DataFrame, p: Params) -> dict:
    """ACR 수주 R 증감을 기존 월매출 100만원 이상 / 미만(미입력 포함)으로 구분. 재계약 증감 × 계약기간 + 해지 감소 × 계약기간."""
    thr = rate_min_contract()
    big_r = (pd.to_numeric(rr["prev_monthly"], errors="coerce") >= thr).fillna(False).astype(bool)
    big_d = (pd.to_numeric(df["prev_monthly"], errors="coerce") >= thr).fillna(False).astype(bool)
    out = {}
    for key, mr, md in (("big", big_r, big_d), ("small", ~big_r, ~big_d)):
        x = rr[mr]
        if p.products:
            renew = float(x["dlt"].sum()) if len(x) else 0.0
        else:
            t = x["term"].astype(float)
            renew = float(((x["new_monthly"] - x["prev_monthly"]) * t).sum()) if len(x) else 0.0
        ch = _total_churn(df[md], p)
        out[key] = {"renew": renew, "churn": ch["amount"], "R": renew + ch["amount"], "renew_n": int(len(x)), "churn_n": ch["count"]}
    return out


def total_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    g, excl = total_rows(df, p)
    y = p.total_year
    chf, _ = _total_churn_rows(df, p)

    def sums(x: pd.DataFrame, cx: pd.DataFrame | None = None) -> dict:
        s = x.groupby("acr_type")["amt"].sum() if len(x) else pd.Series(dtype=float)
        a, c, r = float(s.get("A", 0.0)), float(s.get("C", 0.0)), float(s.get("R", 0.0))
        out = {"A": a, "C": c, "R": r, "AC": a + c, "ACR": a + c + r}
        if cx is not None:
            # R 증감(RC) = 재계약 증감 × 계약기간 + 해지 감소 × 계약기간, A+C+R(ACRN) = A + C + RC
            rc = float(x.loc[x["acr_type"] == "R", "dlt"].sum()) if len(x) else 0.0
            rc += float(cx["amt"].sum()) if len(cx) else 0.0
            out.update({"RC": rc, "ACRN": a + c + rc})
        return out

    totals = sums(g, chf)
    totals["funnels"] = int(len(g))
    for t in ("A", "C", "R"):
        totals["funnels_" + t] = int((g["acr_type"] == t).sum())
    monthly, cum, cumn = [], 0.0, 0.0
    for m in range(1, 13):
        ym = y * 100 + m
        gm = g[g["win_ym"] == ym]
        s = sums(gm, chf[chf["win_ym"] == ym])
        cum += s["ACR"]
        cumn += s["ACRN"]
        monthly.append({"ym": ym, "label": R.ym_label(ym), **s, "funnels": int(len(gm)), "cum_ACR": cum, "cum_ACRN": cumn})

    def org(key: str, labels: list[str]) -> list[dict]:
        rows = []
        keys = sorted(set(g[key].dropna()) | set(chf[key].dropna()))
        for k in keys:
            x, cx = g[g[key] == k], chf[chf[key] == k]
            first = x.iloc[0] if len(x) else cx.iloc[0]
            rows.append({"key": k, **{l: first[l] for l in labels}, **sums(x, cx), "funnels": int(len(x)),
                         "r_neg_count": int(((x["acr_type"] == "R") & (x["dlt"] < 0)).sum())})
        rows.sort(key=lambda r: -r["ACR"])
        return rows

    rr = g[g["acr_type"] == "R"]
    terms = rr["term"].astype(float)
    r_ref = {"count": int(len(rr)),
             "new_total": float((rr["new_monthly"] * terms).sum()) if len(rr) else 0.0,
             "prev_total": float((rr["prev_monthly"] * terms).sum()) if len(rr) else 0.0,
             "decrease_count": int((rr["dlt"] < 0).sum()), "same_count": int((rr["dlt"] == 0).sum()),
             "increase_count": int((rr["dlt"] > 0).sum())}
    mismatch = 0
    if not p.products and len(g):
        calc = g["monthly"] * g["term"].astype(float)
        diff = (g["contract_amt"] - calc).abs()
        mismatch = int((calc.notna() & g["contract_amt"].notna() & (diff > 1e-6 + 1e-9 * calc.abs())).sum())
    return {
        "year": y, "totals": totals, "monthly": monthly, "by_team": org("team", ["team"]), "by_am": org("am_key", ["team", "am"]),
        "r_ref": r_ref, "excluded": excl, "mismatch": mismatch, "churn_ref": _total_churn(df, p),
        "r_split": _total_r_split(df, rr, p),
        "basis": {
            "대상": "확정 건 — A=Acq.+Win, C=Cul.+Win, R=Ret.+재계약완료",
            "기간": f"수주년월 {y}-01 ~ {y}-12 (사이드바 조회기간과 별개, 화면 상단에서 연도 선택)",
            "금액": ("선택 상품 월매출 × 계약기간(월)" if p.products else "원본 계약기간매출(= 월매출합계 × 계약기간)") + " — 계약 전체 기간의 총액을 수주월에 1회 반영",
            "R 해석": ("상품 선택: R = 선택 상품 슬롯 금액(재계약 증감) × 계약기간" if p.products
                       else "R = 재계약 후 월매출(변경매출) × 계약기간(리텐션 계약기간 매출). 증감(변경−기존)×계약기간은 R 참고 표에 표시"),
            "주의": "수주 시점의 계약 총액 기준이며 월별 청구·회계 매출이 아님",
        },
    }


# ================================================================ 화면: AM 성과·활동 점검


def _rate_amt(num: float, den: float, ok: bool) -> dict:
    """금액 비율(분자·분모 = 계약기간매출 합계). 표본 판정은 같은 대상의 건수 기준을 그대로 받음."""
    return {"num": float(num), "den": float(den), "rate": (num / den) if den else None, "ok": bool(den) and bool(ok)}


def _rate(num, den, min_n: int) -> dict:
    """비율 + 분자·분모. 분모가 min_n 미만이면 ok=False(화면은 '표본 부족(건수)')."""
    num = float(num) if isinstance(num, float) else int(num)
    den = float(den) if isinstance(den, float) else int(den)
    return {"num": num, "den": den, "rate": (num / den) if den else None, "ok": bool(den) and den >= min_n}


def _median(s: pd.Series):
    s = pd.to_numeric(s, errors="coerce").dropna()
    return float(s.median()) if len(s) else None


def rate_min_contract() -> float:
    """수주율 대상 최소 계약기간매출(원본 단위). 원본 단위 미확정이면 백만원으로 간주."""
    f = C.UNIT_FACTORS_TO_WON.get(C.SOURCE_UNIT, 1_000_000)
    return C.RATE_MIN_CONTRACT_WON / f


def perf_metrics(g: pd.DataFrame, p: Params) -> dict:
    """조직 단위(담당·팀·AM) 성과·활동 지표. 성과는 수주년월 집계연도, 활동은 현재 진행 중 전체."""
    mn = int(p.th["min_sample"])
    lo, hi = p.total_year * 100 + 1, p.total_year * 100 + 12
    win = g["win_ym"]
    gy = g[(win.notna() & (win >= lo) & (win <= hi)).fillna(False).astype(bool)]
    out = {}
    thr = rate_min_contract()
    for key, types in (("AC", ("A", "C")), ("A", ("A",)), ("C", ("C",))):
        x0 = gy[gy["acr_type"].isin(types)]
        w0 = x0[x0["status"] == "Win"]
        rpre, rpost = int((w0["reg_type"] == "사전").sum()), int((w0["reg_type"] == "사후·당일").sum())
        rpre3 = int(((w0["reg_type"] == "사전") & (pd.to_numeric(w0["lead_days"], errors="coerce") >= C.REG_MIN_LEAD_DAYS)).sum())
        # 수주율·경유 수주율: 계약기간매출 100만원 이상만(미입력·100만원 미만 제외)
        big = pd.to_numeric(x0["contract_amt"], errors="coerce") >= thr
        x = x0[big.fillna(False).astype(bool)]
        w = x[x["status"] == "Win"]
        nl = int((x["status"] == "Lose").sum())
        nd = int((x["status"] == "Drop").sum())
        wpre = int((w["reg_type"] == "사전").sum())
        wpost = int((w["reg_type"] == "사후·당일").sum())
        out[key] = {"win": int(len(w)), "lose": nl, "drop": nd, "win_pre": wpre, "win_post": wpost,
                    "win_nohist": int(len(w)) - wpre - wpost,
                    "simple": _rate(len(w), len(w) + nl + nd, mn), "pre": _rate(wpre, wpre + nl, mn),
                    "small_excluded": int(len(x0)) - int(len(x)),
                    # 금액 기준(계약기간매출 합계): 표본 판정은 건수 기준과 동일
                    "simple_amt": _rate_amt(fsum(w["contract_amt"]) or 0.0, (fsum(w["contract_amt"]) or 0.0) + (fsum(x.loc[x["status"] == "Lose", "contract_amt"]) or 0.0) + (fsum(x.loc[x["status"] == "Drop", "contract_amt"]) or 0.0), len(w) + nl + nd >= mn),
                    "pre_amt": _rate_amt(fsum(w.loc[w["reg_type"] == "사전", "contract_amt"]) or 0.0, (fsum(w.loc[w["reg_type"] == "사전", "contract_amt"]) or 0.0) + (fsum(x.loc[x["status"] == "Lose", "contract_amt"]) or 0.0), wpre + nl >= mn),
                    "reg": _rate(rpre3, rpre + rpost, mn), "reg_post": rpost, "reg_pre_short": rpre - rpre3, "reg_nohist": int(len(w0)) - rpre - rpost}
    w_ac = gy[gy["acr_type"].isin(["A", "C"]) & (gy["status"] == "Win")]
    out["new_share"] = _rate(int((w_ac["acr_type"] == "A").sum()), int(len(w_ac)), mn)
    am = fsum(w_ac.loc[w_ac["acr_type"] == "A", "monthly"]) or 0.0
    tm = fsum(w_ac["monthly"]) or 0.0
    out["new_share_amt"] = {"num": am, "den": tm, "rate": (am / tm) if tm else None, "ok": out["new_share"]["ok"]}
    lose = gy[gy["acr_type"].isin(["A", "C"]) & (gy["status"] == "Lose")]
    out["overconf"] = _rate(int((lose["hist_maxp_open"] >= 70).sum()), int(len(lose)), mn)
    pre_w = w_ac[w_ac["reg_type"] == "사전"]
    out["lead_median"] = _median(pre_w["lead_days"])
    rr = gy[gy["acr_type"] == "R"]
    done = rr[rr["status"] == "재계약완료"]
    churn = rr[rr["status"] == "해지확정"]
    out["ret_cnt"] = _rate(len(done), len(done) + len(churn), mn)
    den_amt = float(done["prev_monthly"].fillna(0).sum() + churn["prev_monthly"].fillna(0).sum())
    num_amt = float(done["new_monthly"].fillna(0).sum())
    out["ret_amt"] = {"num": num_amt, "den": den_amt, "rate": (num_amt / den_amt) if den_amt else None,
                      "ok": out["ret_cnt"]["ok"]}
    valid = done[(done["prev_monthly"] > 0) & done["new_monthly"].notna()]
    sp, sn = float(valid["prev_monthly"].sum()), float(valid["new_monthly"].sum())
    out["chg_rate"] = {"num": sn - sp, "den": sp, "rate": ((sn - sp) / sp) if sp else None, "ok": len(valid) >= mn}
    out["r_done"], out["r_churn"] = int(len(done)), int(len(churn))
    out["r_decrease"] = int((done["monthly"] < 0).sum())
    rt = churn["churn_reason"].dropna().value_counts()
    if len(rt):  # 동수면 사유 이름순
        topn = int(rt.max())
        topk = sorted(rt[rt == topn].index)[0]
        out["churn_top"] = f"{topk} ({topn}건)"
    else:
        out["churn_top"] = None
    prog = g[g["status"].isin(C.IN_PROGRESS)]
    upd = update_state(prog, p)
    fresh = int(((upd["days"] <= 30) & ~upd["missing"] & ~upd["future"].fillna(False)).fillna(False).sum())
    out["prog"] = int(len(prog))
    out["fresh30"] = _rate(fresh, len(prog), mn)
    out["stale_long"] = int((upd["days"] > p.th["stale_long_days"]).fillna(False).sum())
    out["long_stay"] = int(((pd.Timestamp(p.base_date) - prog["hist_first_d"]).dt.days > p.th["long_stay_days"]).fillna(False).sum())
    out["update_missing"] = int(upd["missing"].sum())
    return out


def perf_view(ds: Dataset, p: Params) -> dict:
    df = filter_df(ds, p)
    if df.empty:
        return {"empty": True}
    key = "am_key" if p.level == "am" else "team"
    rows = []
    for k, g in df.groupby(key):
        rows.append({"key": k, "team": g["team"].iloc[0], "am": g["am"].iloc[0] if key == "am_key" else None,
                     **perf_metrics(g, p)})
    y = p.total_year
    return {
        "year": y, "level": "am" if key == "am_key" else "team", "total": perf_metrics(df, p), "rows": rows,
        "min_sample": int(p.th["min_sample"]),
        "basis": {
            "기간": f"성과(수주율·리텐션·신규비중·리드타임·정확도)는 수주년월 {y}-01~{y}-12, 활동(갱신·미갱신·체류)은 현재 진행 중 전체(기준일 {p.base_date.isoformat()})",
            "수주율": "A·C의 Win ÷ (Win + Lose + Drop). 사업기회 소멸(Drop)도 분모에 포함. 계약기간매출 100만원 이상만(미만·미입력 제외). 건수 기준과 금액 기준(계약기간매출 합계)을 함께 표시",
            "Pre-sales 경유 수주율": "사전 등록 Win ÷ (사전 등록 Win + Lose). 사후·당일 등록 Win과 사업기회 소멸(Drop)은 제외. 계약기간매출 100만원 이상만(미만·미입력 제외)",
            "등록 구분(추정)": "수주가능성 변경이력의 첫 기록일을 등록일로 봄. 종결일 = 이력 100% 도달일(없으면 확정일자). 첫 기록이 100% 미만이고 종결일보다 이전이면 '사전', 아니면 '사후·당일'",
            "사전 등록률": f"수주 시점보다 {C.REG_MIN_LEAD_DAYS}일(3개월) 이상 먼저 등록된 Win ÷ 이력 있는 Win(사전 + 사후·당일). {C.REG_MIN_LEAD_DAYS}일 미만 사전 등록은 분모에만 포함, 이력 없는 Win 제외",
            "리텐션 성공률": "건수 = 재계약완료 ÷ (재계약완료 + 해지확정). 금액 = 재계약완료 변경 월매출 ÷ (재계약완료 + 해지확정의 기존 월매출)",
            "재계약 매출 증감률": "(변경 합계 − 기존 합계) ÷ 기존 합계, 재계약완료 중 기존매출 양수 대상",
            "신규 비중": "확정 A·C(Win) 중 A 비중(건수·월매출)",
            "가능성 입력 정확도": "Lose 중 변경이력상 가능성 70% 이상이었던 비율(높을수록 과대 입력)",
            "활동": f"30일 내 갱신률 = 진행 중 중 최근영업활동내역 저장 30일 이내 비율 / 장기 미갱신 {p.th['stale_long_days']}일 초과 / 장기 체류 = 최초 기록 {p.th['long_stay_days']}일 초과",
            "표본 기준": f"분모 {int(p.th['min_sample'])}건 미만은 비율 대신 '표본 부족(건수)' 표시",
            "주의": "목표·보유 고객 자료가 없어 성과 등급을 산출하지 않음. 점검용 비교이며 AM 평가 점수가 아님",
        },
    }


# ================================================================ 상세 목록(드릴다운)

DRILL_KEYS = {"scope", "status", "acr_type", "bucket", "imminent", "prob_band", "rev_month", "win_month", "win_year", "reg_type", "lose_overconf", "code", "team", "am_key", "ym", "product",
              "customer", "bid_no", "prob_bin", "period", "change", "level", "min_contract", "after_period", "lead_min"}


def drill_rows(ds: Dataset, p: Params, drill: dict | None) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, str]:
    """(대상행, 확인사유, ACR basis, 설명). scope:
    all(기본, 중복·누락 포함) / acr(확정 ACR 포함 행) / acr_excluded / checks / in_progress / quality."""
    drill = {k: v for k, v in (drill or {}).items() if k in DRILL_KEYS and v not in (None, "", [])}
    scope = drill.get("scope", "all")
    df = filter_df(ds, p, include_excluded=(scope in ("all", "quality")))
    desc = []
    if df.empty:
        return df, pd.DataFrame(), pd.DataFrame(), "자료 없음"
    basis = R.acr_basis(df, p.mode, p.products)
    ck = compute_checks(df, p)
    m = pd.Series(True, index=df.index)
    if scope == "total":
        tr, _ = total_rows(df, p)
        m &= df.index.isin(tr.index)
        desc.append(f"총액 포함(확정·수주년월 {p.total_year}년)")
    elif scope == "acr":
        con, _ = R.contributions(df, p.mode, p.ym_from, p.ym_to, p.products)
        con = con[con["acr_type"].isin(p.types)]
        if drill.get("ym"):
            con = con[con["ym"] == int(drill["ym"])]
            desc.append(f"{R.ym_label(int(drill['ym']))} 반영")
        m &= df.index.isin(con["row"].unique())
        desc.append(f"확정 ACR 포함({R.MODES[p.mode]})")
    elif scope == "acr_excluded":
        m &= basis["confirmed"] & basis["excl_reason"].notna()
        desc.append("확정 ACR 조건이나 계산 제외")
    elif scope == "checks":
        m &= ck["codes"].apply(len) > 0
        desc.append("우선 확인 대상")
    elif scope == "in_progress":
        m &= df["status"].isin(C.IN_PROGRESS)
        desc.append("진행 중")
    elif scope == "quality":
        m &= df["issues"].apply(lambda x: len([i for i in x if i != "OUT_OF_SCOPE_HQ"]) > 0)
        desc.append("데이터 품질 확인 행")
    if drill.get("status"):
        st = _list(drill["status"])
        m &= df["status"].isin(st)
        desc.append("상태=" + "/".join(st))
    if drill.get("acr_type"):
        ts = _list(drill["acr_type"])
        m &= df["acr_type"].isin(ts)
        desc.append("유형=" + "/".join(ts))
    if drill.get("bucket"):
        bs = _list(drill["bucket"])
        m &= schedule_bucket(df["win_ym"], p).isin(bs)
        desc.append("일정=" + "/".join(bs))
    if drill.get("imminent"):
        hi = R.ym_add(p.base_ym, int(p.th["imminent_months"]))
        m &= df["status"].isin(C.IN_PROGRESS) & df["win_ym"].notna() & (df["win_ym"] >= p.base_ym) & (df["win_ym"] <= hi)
        m = m.fillna(False).astype(bool)
        desc.append(f"예정 임박(기준월~+{p.th['imminent_months']}개월)")
    if drill.get("code"):
        cs = _list(drill["code"])
        m &= ck["codes"].apply(lambda x: bool(set(x) & set(cs)))
        desc.append("사유=" + "/".join(RULE_MAP[c][2] if c in RULE_MAP else c for c in cs))
    if drill.get("level"):
        m &= ck["level"] == int(drill["level"])
    if drill.get("team"):
        m &= df["team"] == drill["team"]
        desc.append(f"팀={drill['team']}")
    if drill.get("am_key"):
        m &= df["am_key"] == drill["am_key"]
        desc.append(f"AM={drill['am_key'].split('|')[-1]}")
    if drill.get("product"):
        m &= df["product_names"].apply(lambda ns: drill["product"] in ns)
        desc.append(f"상품={drill['product']}")
    if drill.get("customer"):
        m &= df["customer"].fillna("(고객사 미입력)") == drill["customer"]
        desc.append(f"고객사(표시명)={drill['customer']}")
    if drill.get("bid_no"):
        m &= df["bid_no"] == drill["bid_no"]
        desc.append(f"입찰공고번호={drill['bid_no']}")
    if drill.get("prob_band"):
        bands = _list(drill["prob_band"])
        m &= df["prob"].apply(ps_bin).isin(bands)
        desc.append("가능성 구간=" + "/".join(bands))
    if drill.get("win_year"):
        wy = int(drill["win_year"])
        w = df["win_ym"]
        m &= (w.notna() & (w >= wy * 100 + 1) & (w <= wy * 100 + 12)).fillna(False).astype(bool)
        desc.append(f"수주년월 {wy}년")
    if drill.get("min_contract"):
        m &= (pd.to_numeric(df["contract_amt"], errors="coerce") >= rate_min_contract()).fillna(False).astype(bool)
        desc.append("계약기간매출 100만원 이상")
    if drill.get("reg_type"):
        rt = drill["reg_type"]
        m &= df["reg_type"] == rt
        desc.append(f"등록 구분={rt}")
    if drill.get("lead_min"):
        m &= (pd.to_numeric(df["lead_days"], errors="coerce") >= int(drill["lead_min"])).fillna(False).astype(bool)
        desc.append(f"수주 {int(drill['lead_min'])}일 이상 전 등록")
    if drill.get("lose_overconf"):
        m &= (df["hist_maxp_open"] >= 70).fillna(False)
        desc.append("이력상 가능성 70% 이상")
    if drill.get("win_month"):
        wm = int(drill["win_month"])
        m &= (df["win_ym"] == wm).fillna(False).astype(bool)
        desc.append(f"수주년월={R.ym_label(wm)}")
    if drill.get("rev_month"):
        rm = int(drill["rev_month"])
        m &= (df["rev_ym"] == rm).fillna(False).astype(bool)
        desc.append(f"매출발생년월={R.ym_label(rm)}")
    if drill.get("prob_bin"):
        m &= df["prob"].apply(prob_bin) == drill["prob_bin"]
        desc.append(f"가능성={drill['prob_bin']}")
    if drill.get("period") in ("win_ym", "rev_ym"):
        m &= in_period(df[drill["period"]], p)
        desc.append(("수주년월" if drill["period"] == "win_ym" else "매출발생년월") + " 기간 내")
    if drill.get("after_period"):
        m &= (df["win_ym"].notna() & (df["win_ym"] > p.ym_to)).fillna(False).astype(bool)
        desc.append(f"수주년월 {R.ym_label(p.ym_to)} 이후")
    if drill.get("change"):
        ch = drill["change"]
        mm = df["monthly"]
        m &= {"증액": mm > 0, "동일": mm == 0, "감액": mm < 0, "미확인": mm.isna()}.get(ch, True)
        desc.append(f"증감={ch}")
    sel = df[m]
    return sel, ck.loc[sel.index], basis.loc[sel.index], " · ".join(desc) or "전체"


SORTABLE = {"funnel_id", "customer", "team", "am", "acr_type", "status", "win_ym", "rev_ym", "monthly",
            "contract_amt", "prev_monthly", "new_monthly", "updated_at", "level", "row"}


def detail_view(ds: Dataset, p: Params, drill: dict | None, page: int = 1, size: int = 50,
                sort: str = "row", desc_order: bool = False, q: str = "") -> dict:
    sel, ck, basis, desc = drill_rows(ds, p, drill)
    if sel.empty:
        return {"rows": [], "total": 0, "page": 1, "pages": 0, "desc": desc}
    if q:
        ql = q.lower()
        hay = sel["customer"].fillna("") + " " + sel["funnel_id"].fillna("") + " " + sel["am"].fillna("") + " " + sel["team"].fillna("")
        mm = hay.str.lower().str.contains(ql, regex=False)
        sel, ck, basis = sel[mm], ck[mm], basis[mm]
    tmp = sel.copy()
    tmp["level"] = ck["level"]
    sort = sort if sort in SORTABLE else "row"
    tmp = tmp.sort_values(sort, ascending=not desc_order, na_position="last", kind="mergesort")
    total = len(tmp)
    size = max(10, min(int(size), 500))
    pages = max(1, math.ceil(total / size))
    page = max(1, min(int(page), pages))
    part = tmp.iloc[(page - 1) * size: page * size]
    rows = [row_record(sel.loc[i], ck.loc[i].to_dict(),
                       {"included": bool(basis.loc[i, "included"]), "reason": basis.loc[i, "excl_reason"]})
            for i in part.index]
    return {"rows": rows, "total": int(total), "page": page, "pages": pages, "size": size, "desc": desc}


def quality_view(ds: Dataset, p: Params) -> dict:
    if ds.empty:
        return {"empty": True, "meta": ds.meta}
    df_all = ds.df
    scope = df_all[df_all["in_scope"]]
    agg = scope[~scope["agg_excluded"]]
    metrics = []
    for mode in ("start", "term"):
        b = R.acr_basis(agg, mode)
        conf = b[b["confirmed"]]
        metrics.append({"metric": R.MODES[mode], "confirmed_rows": int(len(conf)),
                        "included": int(conf["included"].sum()),
                        "excluded": {k: int(v) for k, v in conf["excl_reason"].value_counts().items()}})
    upd = update_state(scope, p)
    return {
        "meta": ds.meta, "quality": ds.quality,
        "summary": {
            "source_rows": int(len(df_all)), "in_scope_rows": int(len(scope)),
            "agg_rows": int(len(agg)), "agg_excluded_rows": int(scope["agg_excluded"].sum()),
            "future_update_rows": int(upd["future"].fillna(False).sum()),
            "missing_update_rows": int(upd["missing"].sum()),
        },
        "metrics": metrics,
    }


def raw_row(ds: Dataset, row: int) -> dict | None:
    return ds.by_row.get(int(row))
