#!/usr/bin/env python3
"""A股主板去劣筛选 — 东财批量报表取数 + quality-screen 七指标计算。

零外部依赖（stdlib + curl）。

    python3 tools/mainboard_screen.py fetch            # 抓取并缓存原始报表（11年×4表）
    python3 tools/mainboard_screen.py screen           # 计算指标，输出 data/ashare_mainboard/*.csv
    python3 tools/mainboard_screen.py screen --top 80  # 只看前 N 名

数据源：datacenter-web.eastmoney.com（push2 行情接口在本机被墙，datacenter 可用）
"""

import argparse
import csv
import json
import os
import subprocess
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data", "ashare_mainboard")

YEARS = list(range(2015, 2026))
BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"

# 年报快照（业绩报表）：ROE / 毛利率 / 净利率 / 每股经营现金流 / 股息率
CPD_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_MARKET,SECURITY_TYPE,REPORTDATE,"
            "BASIC_EPS,DEDUCT_BASIC_EPS,PARENT_NETPROFIT,TOTAL_OPERATE_INCOME,"
            "WEIGHTAVG_ROE,YSTZ,SJLTZ,XSMLL,BPS,ZXGXL,BOARD_NAME")
# 现金流量表摘要：经营现金流、购建长期资产（资本开支）
CF_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,"
           "NETCASH_OPERATE,CONSTRUCT_LONG_ASSET,NETCASH_INVEST,NETCASH_FINANCE,END_CCE")
# 利润表摘要：利润总额、财务费用
IN_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,PARENT_NETPROFIT,"
           "TOTAL_OPERATE_INCOME,OPERATE_PROFIT,TOTAL_PROFIT,FINANCE_EXPENSE,"
           "INDUSTRY_NAME")
# 资产负债表摘要：负债率、净资产、货币资金、总负债
BS_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,TOTAL_ASSETS,TOTAL_LIABILITIES,"
           "TOTAL_EQUITY,MONETARYFUNDS,DEBT_ASSET_RATIO")


def curl_json(url, timeout=60, retries=3):
    last = None
    for _ in range(retries):
        try:
            r = subprocess.run(
                ["/usr/bin/curl", "-s", "--noproxy", "*",
                 "-H", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                 url],
                capture_output=True, timeout=timeout)
            txt = r.stdout.decode("utf-8", "ignore")
            if txt.strip():
                return json.loads(txt)
            last = f"empty reply (rc={r.returncode})"
        except Exception as e:  # noqa: BLE001
            last = str(e)
    raise RuntimeError(f"取数失败 {url[:120]} :: {last}")


def fetch_report(report_name, date_col, cols, year):
    """抓一个报表某一年的全部记录（自动翻页）。

    注意：不能按 TRADE_MARKET_CODE 做服务端过滤——现金流量表里同一编码
    对应多个 MARKET 值（数据源自身不一致），过滤会漏数据。改为按日期取全量、
    本地按代码前缀筛主板。
    """
    from urllib.parse import quote
    flt = quote(f"({date_col}='{year}-12-31')")
    rows, page = [], 1
    while True:
        url = (f"{BASE}?reportName={report_name}&columns={cols}"
               f"&filter={flt}"
               f"&pageSize=500&pageNumber={page}&source=WEB&client=WEB")
        data = curl_json(url)
        result = data.get("result") or {}
        batch = result.get("data") or []
        rows.extend(batch)
        pages = result.get("pages") or 0
        if page >= pages or not batch:
            break
        page += 1
    return rows


# 分红送转明细：送股/转增比例（每10股），用于把送转股从"稀释"里剔除
BN_COLS = ("SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,EX_DIVIDEND_DATE,"
           "BONUS_RATIO,IT_RATIO,BONUS_IT_RATIO,TOTAL_SHARES")

JOBS = [
    ("cpd", "RPT_LICO_FN_CPD", "REPORTDATE", CPD_COLS),
    ("cf", "RPT_DMSK_FN_CASHFLOW", "REPORT_DATE", CF_COLS),
    ("inc", "RPT_DMSK_FN_INCOME", "REPORT_DATE", IN_COLS),
    ("bs", "RPT_DMSK_FN_BALANCE", "REPORT_DATE", BS_COLS),
]


LISTING_COLS = "SECURITY_CODE,SECURITY_NAME_ABBR,LISTING_DATE,TRADE_MARKET"


def fetch_paged(report_name, cols, flt, path, label):
    """按 filter 抓全量并缓存（自动翻页）。"""
    if os.path.exists(path) and os.path.getsize(path) > 100:
        print(f"  跳过 {label}（已缓存）", flush=True)
        return
    from urllib.parse import quote
    rows, page = [], 1
    while True:
        url = (f"{BASE}?reportName={report_name}&columns={cols}"
               f"&filter={quote(flt)}&pageSize=500&pageNumber={page}&source=WEB&client=WEB")
        result = curl_json(url).get("result") or {}
        batch = result.get("data") or []
        rows.extend(batch)
        if page >= (result.get("pages") or 0) or not batch:
            break
        page += 1
    with open(path, "w") as f:
        json.dump(rows, f, ensure_ascii=False)
    print(f"  {label}: {len(rows)} 条", flush=True)


def fetch_listing():
    """全市场上市日期。判断"股本基数是否已是上市后口径"必须用它——
    东财对上市前的年报有回填，只看数据年份会把 IPO 当成巨额稀释。"""
    fetch_paged("RPT_F10_BASIC_ORGINFO", LISTING_COLS,
                "(LISTING_DATE>='1990-01-01')",
                os.path.join(CACHE, "listing.json"), "listing")


def fetch_bonus():
    """全市场送转明细。

    两处必须注意：
    ① 半年度也送转（如东鹏饮料 2024 中报 10转3），只取 REPORT_DATE='Y-12-31' 会漏；
    ② 送转按**除权日**生效，所以要按 EX_DIVIDEND_DATE 归年，而不是报告年度。
    """
    fetch_paged("RPT_SHAREBONUS_DET", BN_COLS, "(REPORT_DATE>='2015-01-01')",
                os.path.join(CACHE, "bonus.json"), "bonus")


def load_bonus():
    """{代码: {除权年份: 股本放大倍数}}"""
    path = os.path.join(CACHE, "bonus.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        rows = json.load(f)
    out = defaultdict(dict)
    for r in rows:
        code, d = r.get("SECURITY_CODE"), r.get("EX_DIVIDEND_DATE")
        it = r.get("BONUS_IT_RATIO") or 0
        if code and d and it:
            out[code][int(str(d)[:4])] = (out[code].get(int(str(d)[:4]), 1.0)
                                          * (1 + it / 10))
    return out


def load_shares():
    """{代码: {年份: 期末总股本}} — 取自分红送转明细的 TOTAL_SHARES。

    不能用 归母净利/EPS 反推股本：送转后 EPS 会被**追溯重述**，序列前后口径不一致。
    实证：山西汾酒 2020 年 EPS 3.55→2.54（2021 年 10 送 4），反推股本从 8.7 亿股
    变成送转后的 12.1 亿股，于是 2020→2025 的"股本变化"被算成 -28%。
    """
    path = os.path.join(CACHE, "bonus.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        rows = json.load(f)
    out = defaultdict(dict)
    for r in rows:
        code, d, t = r.get("SECURITY_CODE"), r.get("REPORT_DATE"), r.get("TOTAL_SHARES")
        if code and d and t:
            # 同一报告期可能多行，取到即用；年内后出现的报告期覆盖前一个（更接近期末）
            out[code][int(str(d)[:4])] = t
    return out


def shares_at(series, year, lookback=2):
    """取 year 年末股本；源数据偶有断年（如重庆啤酒缺 2020 行），向前最多回看 2 年。"""
    for y in range(year, year - lookback - 1, -1):
        if series.get(y):
            return series[y]
    return None


def load_listing():
    """{代码: 上市年份}"""
    path = os.path.join(CACHE, "listing.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        rows = json.load(f)
    out = {}
    for r in rows:
        code, d = r.get("SECURITY_CODE"), r.get("LISTING_DATE")
        if code and d:
            out[code] = int(str(d)[:4])
    return out


def cmd_fetch():
    os.makedirs(CACHE, exist_ok=True)
    fetch_listing()
    fetch_bonus()
    for year in YEARS:
        for key, rpt, date_col, cols in JOBS:
            path = os.path.join(CACHE, f"{key}_{year}.json")
            if os.path.exists(path) and os.path.getsize(path) > 100:
                print(f"  跳过 {key} {year}（已缓存）", flush=True)
                continue
            try:
                rows = fetch_report(rpt, date_col, cols, year)
            except Exception as e:  # noqa: BLE001
                print(f"  ❌ {key} {year}: {e}", flush=True)
                continue
            with open(path, "w") as f:
                json.dump(rows, f, ensure_ascii=False)
            print(f"  {key} {year}: {len(rows)} 条", flush=True)
    print(f"缓存目录：{CACHE}")


# ---------------------------------------------------------------------------
# 指标计算
# ---------------------------------------------------------------------------

def load(key, year):
    path = os.path.join(CACHE, f"{key}_{year}.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return json.load(f)


MB_MARKETS = ("上交所主板", "深交所主板", "上交所风险警示板", "深交所风险警示板")


def mainboard(code, market):
    """只保留沪深主板（剔除创业板 300/301、科创板 688/689、北交所）。"""
    if market not in MB_MARKETS:
        return False
    return code.startswith(("600", "601", "603", "605", "000", "001", "002", "003"))


def build_panel():
    """按股票代码聚合多年数据。"""
    splits = load_bonus()
    real_shares = load_shares()
    panel = defaultdict(lambda: {"roe": {}, "gm": {}, "ni": {}, "rev": {},
                                 "ocf": {}, "capex": {}, "np": {}, "rev_i": {},
                                 "fin_exp": {}, "tp": {}, "eps": {}, "deduct_eps": {},
                                 "shares": {}, "split": {},
                                 "name": "", "market": "", "board": "",
                                 "debt": {}, "equity": {}, "divy": {}})
    for year in YEARS:
        for r in load("cpd", year):
            code = r.get("SECURITY_CODE")
            if not code:
                continue
            p = panel[code]
            p["name"] = p["name"] or r.get("SECURITY_NAME_ABBR") or ""
            p["market"] = p["market"] or r.get("TRADE_MARKET") or ""
            p["board"] = p["board"] or r.get("BOARD_NAME") or ""
            p["roe"][year] = r.get("WEIGHTAVG_ROE")
            p["gm"][year] = r.get("XSMLL")
            p["np"][year] = r.get("PARENT_NETPROFIT")
            p["rev"][year] = r.get("TOTAL_OPERATE_INCOME")
            p["eps"][year] = r.get("BASIC_EPS")
            p["deduct_eps"][year] = r.get("DEDUCT_BASIC_EPS")
            p["divy"][year] = r.get("ZXGXL")
        for r in load("cf", year):
            code = r.get("SECURITY_CODE")
            if code in panel:
                panel[code]["ocf"][year] = r.get("NETCASH_OPERATE")
                panel[code]["capex"][year] = r.get("CONSTRUCT_LONG_ASSET")
        for r in load("inc", year):
            code = r.get("SECURITY_CODE")
            if code in panel:
                panel[code]["rev_i"][year] = r.get("TOTAL_OPERATE_INCOME")
                panel[code]["fin_exp"][year] = r.get("FINANCE_EXPENSE")
                panel[code]["tp"][year] = r.get("TOTAL_PROFIT")
        for r in load("bs", year):
            code = r.get("SECURITY_CODE")
            if code in panel:
                panel[code]["debt"][year] = r.get("DEBT_ASSET_RATIO")
                panel[code]["equity"][year] = r.get("TOTAL_EQUITY")
    for code, sp in splits.items():
        if code in panel:
            # 除权年份 → 股本放大倍数。送转不摊薄股东权益，但会让"股本增长"
            # 看起来像稀释，计算时按这个倍数还原。
            panel[code]["split"] = sp
    for code, series in real_shares.items():
        if code in panel:
            panel[code]["shares"] = series
    return panel


def avg(vals, years):
    xs = [vals.get(y) for y in years if vals.get(y) is not None]
    return sum(xs) / len(xs) if xs else None


def med(vals, years):
    xs = sorted(vals.get(y) for y in years if vals.get(y) is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


# 典型强周期行业关键词：高点 ROE 不代表常态盈利能力
CYCLICAL_KW = ("钢铁", "冶钢", "普钢", "特钢", "煤炭", "焦炭", "化学原料", "化学制品",
               "化学纤维", "工业金属", "贵金属", "小金属", "能源金属", "油气", "石油",
               "航运", "港口", "航空机场", "养殖业", "农牧饲渔", "水泥", "玻璃",
               "房地产开发", "光伏设备", "风电设备", "船舶", "造纸", "纺织制造",
               "半导体", "存储", "化工")


def screen_row(code, p):
    """按 quality-screen 七指标取值。ROE/净利率用中位数，规避重整等一次性极值。"""
    yrs = [y for y in YEARS if p["roe"].get(y) is not None]
    if not yrs:
        return None
    last = max(yrs)
    hist = sorted(yrs)
    roe_avg = avg(p["roe"], hist)
    roe_med = med(p["roe"], hist)
    roe_min = min((p["roe"][y] for y in hist if p["roe"][y] is not None), default=None)
    gm_avg = avg(p["gm"], hist)
    ni_vals = {}
    for y in hist:
        if p["np"].get(y) and p["rev"].get(y):
            ni_vals[y] = p["np"][y] / p["rev"][y] * 100
    ni_med = med(ni_vals, hist)
    recent5 = hist[-5:]
    ocf_pairs = [(p["ocf"].get(y), p["capex"].get(y)) for y in recent5
                 if p["ocf"].get(y) is not None]
    fcf5 = sum(o - (c or 0) for o, c in ocf_pairs) if ocf_pairs else None
    ratios = []
    for y in recent5:
        o, n = p["ocf"].get(y), p["np"].get(y)
        if o is not None and n and n > 0:
            ratios.append(o / n)
    ocf_ni = sum(ratios) / len(ratios) if ratios else None
    # 3-利息覆盖：EBIT/利息 ≈ (利润总额+财务费用)/财务费用。
    # 只在**利润总额为正**的年份上算：亏损年 (TP+FE)/FE 会是负数
    # （隆基绿能 2024 亏 86 亿 → -63.9 倍），那是周期亏损，不是还不上利息。
    # 窗口内一个盈利年份都没有的，才判利息覆盖不通过。
    icov = None
    for y in reversed(hist):
        tp, fe = p["tp"].get(y), p["fin_exp"].get(y)
        if tp is not None and tp > 0 and fe is not None:
            icov = (tp + fe) / fe if fe > 0 else float("inf")
            break
    if icov is None:
        icov = 0.0  # 全窗口亏损 → 按不通过处理
    # 7-稀释：剔除送转股后的真实股本膨胀。
    # 基数年 → FY(last) 之间的股本跳升，来自除权日落在 (基数年, last] 的送转方案；
    # 把它们还原掉，剩下的才是真实的股权摊薄（IPO/增发/配股/可转债转股）。
    # 股本用真实期末总股本，不用 净利/EPS 反推（见 load_shares）。
    # 基数年若早于上市日（东财会回填上市前年报），改用上市后第一个完整年度。
    listed = LISTED.get(code)
    base_year = hist[-6] if len(hist) >= 6 else None
    if listed and base_year and base_year < listed:
        base_year = next((y for y in hist if y >= listed), None)
    dil, dil_years = None, None
    s0 = shares_at(p["shares"], base_year) if base_year else None
    s1 = shares_at(p["shares"], last)
    if s0 and s1:
        k = 1.0
        for y in range(base_year + 1, last + 1):
            k *= p["split"].get(y, 1.0)
        dil = (s1 / s0 / k - 1) * 100
        dil_years = last - base_year
    # 扣非占比：中位数，判断利润里有多少是主业赚的
    dr = {}
    for y in hist:
        e, d = p["eps"].get(y), p["deduct_eps"].get(y)
        if e and d is not None and e > 0:
            dr[y] = d / e
    deduct = med(dr, hist)
    board = p["board"] or ""
    return {
        "code": code, "name": p["name"], "market": p["market"], "board": board,
        "years": len(hist), "first": hist[0], "last": last,
        "listed": listed, "listed_years": (last - listed) if listed else None,
        "roe_avg": roe_avg, "roe_med": roe_med, "roe_min": roe_min,
        "roe_last": p["roe"].get(last),
        "gm_avg": gm_avg, "ni_med": ni_med, "fcf5": fcf5, "ocf_ni": ocf_ni,
        "icov": icov, "dil": dil, "dil_years": dil_years, "divy": p["divy"].get(last),
        # 豁免A 要求"最近2年经营现金流为正"
        "ocf2pos": all(p["ocf"].get(y, 0) > 0 for y in recent5[-2:]) if len(recent5) >= 2 else None,
        "debt": p["debt"].get(last), "deduct": deduct,
        "np_last": p["np"].get(last), "rev_last": p["rev"].get(last),
        "cyclical": "周期" if any(k in board for k in CYCLICAL_KW) else "",
        "st": "ST" if "风险警示" in (p["market"] or "") else "",
    }


FIN_KW = ("银行", "保险", "证券", "多元金融", "信托", "租赁")
MIN_YEARS = 5
# 上市日期表，cmd_screen 里一次性载入（每次 screen_row 都读盘太慢）
LISTED = {}


def judge(r):
    """七条去劣 + 三条豁免。返回 (结论, 触犯列表, 豁免列表)。"""
    # 无上市日 = 从未挂牌（东财预先分配了代码）。已核实：603361 浙江国祥 IPO 暂缓发行、
    # 001235 里得电科 尚未上市（现转申北交所）。这类公司不进名单。
    if r["listed"] is None:
        return "未上市", [], []
    if r["years"] < MIN_YEARS:
        return "数据不足", [], []
    if r["st"]:
        return "排除", ["ST"], []
    fails = []
    if r["roe_med"] is not None and r["roe_med"] < 8:
        fails.append("1-ROE")
    if r["fcf5"] is not None and r["fcf5"] < 0:
        fails.append("2-FCF")
    is_fin = any(k in (r["board"] or "") for k in FIN_KW)
    if not is_fin and r["icov"] is not None and r["icov"] < 2:
        fails.append("3-利息覆盖")
    if r["gm_avg"] is not None and r["gm_avg"] < 15:
        fails.append("4-毛利率")
    if r["ocf_ni"] is not None and r["ocf_ni"] < 0.7:
        fails.append("5-OCF/NI")
    if r["ni_med"] is not None and r["ni_med"] < 5:
        fails.append("6-净利率")
    # 窗口不足3年的不判（新股，基数仍在波动）
    if r["dil"] is not None and (r["dil_years"] or 0) >= 3 and r["dil"] > 20:
        fails.append("7-稀释")

    # 上市年限：用真实上市日，不能用数据年数——东财回填了上市前年报，会把数据年数抬高
    listed_years = r["listed_years"] if r["listed_years"] is not None else r["years"]
    exempt = []
    # 豁免A：上市不足10年 + 高毛利 + 近2年现金流为正 → 视为投入期，ROE 低不判死
    if ("1-ROE" in fails and listed_years < 10 and (r["gm_avg"] or 0) > 30
            and r["ocf2pos"]):
        exempt.append("A")
        fails.remove("1-ROE")
    if "6-净利率" in fails and (r["gm_avg"] or 0) > 30 and (r["ni_med"] or 0) >= 3:
        exempt.append("B")
        fails.remove("6-净利率")
    if "4-毛利率" in fails and (r["roe_med"] or 0) > 20 and (r["ocf_ni"] or 0) > 1.0:
        exempt.append("C")
        fails.remove("4-毛利率")
        if "6-净利率" in fails:
            fails.remove("6-净利率")
    return ("通过" if not fails else "排除"), fails, exempt


def tier(r):
    """通过去劣后的分档。去劣只回答"确定不好的排除"，分档才是"值不值得深挖"。

    阈值是机械分层，用于把 700 家压到可人工阅读的量级；不代表已经做过
    investment-research-lite 的定性与估值分析。
    """
    if r["verdict"] != "通过":
        return ""
    roe, gm = r["roe_med"] or 0, r["gm_avg"] or 0
    ni, ocf, ded = r["ni_med"] or 0, r["ocf_ni"] or 0, r["deduct"] or 0
    ly = r["listed_years"] if r["listed_years"] is not None else r["years"]
    cyc, rmin = bool(r["cyclical"]), r["roe_min"] or 0
    # 周期股的最差年份放宽，但亏到 -10% 以下的说明没有成本优势，只算合格池
    floor = -10 if cyc else 0
    if (roe >= 15 and ocf >= 0.9 and ded >= 0.85 and ni >= 10 and gm >= 30
            and ly >= 8 and rmin >= floor):
        return "T1核心"
    if roe >= 12 and ocf >= 0.7 and ded >= 0.7 and ni >= 6 and ly >= 5:
        return "T2优质"
    return "T3合格"


FIELDS = ["code", "name", "board", "market", "roe_med", "roe_avg", "roe_min", "roe_last",
          "gm_avg", "ni_med", "ocf_ni", "fcf5", "icov", "dil", "dil_years", "divy", "debt",
          "deduct", "np_last", "rev_last", "years", "listed", "listed_years",
          "cyclical", "st", "verdict", "tier", "fails", "exempt"]


def cmd_screen(top):
    global LISTED
    LISTED = load_listing()
    os.makedirs(CACHE, exist_ok=True)
    panel = build_panel()
    rows = []
    for code, p in panel.items():
        if not mainboard(code, p["market"]):
            continue
        r = screen_row(code, p)
        if not r:
            continue
        verdict, fails, exempt = judge(r)
        r.update(verdict=verdict, fails=",".join(fails), exempt="".join(exempt))
        r["tier"] = tier(r)
        rows.append(r)

    passed = [r for r in rows if r["verdict"] == "通过"]

    def score(r):
        return ((r["roe_med"] or 0) + (r["ni_med"] or 0) * 0.5
                + (r["gm_avg"] or 0) * 0.2 + min(r["ocf_ni"] or 0, 2) * 3
                + (r["deduct"] or 0) * 5)

    passed.sort(key=score, reverse=True)

    out = os.path.join(CACHE, "mainboard_all.csv")
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda x: -(x["roe_med"] or 0)):
            w.writerow(r)
    out2 = os.path.join(CACHE, "mainboard_passed.csv")
    with open(out2, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in passed:
            w.writerow(r)

    insuff = sum(1 for r in rows if r["verdict"] == "数据不足")
    print(f"主板可比样本：{len(rows)} 家（另有 {insuff} 家上市不足 {MIN_YEARS} 年，未判）")
    print(f"通过七条去劣：{len(passed)} 家（{len(passed)/max(len(rows),1)*100:.1f}%）")
    print(f"全部样本 → {out}")
    print(f"通过名单 → {out2}\n")
    print(f"{'代码':<7}{'名称':<9}{'行业':<13}{'ROE中位':>8}{'毛利':>6}{'净利':>6}"
          f"{'OCF/NI':>7}{'扣非':>6}{'股息':>6}  周期")
    for r in passed[:top]:
        print(f"{r['code']:<7}{r['name']:<9}{(r['board'] or '')[:11]:<13}"
              f"{r['roe_med'] or 0:>8.1f}{r['gm_avg'] or 0:>6.1f}{r['ni_med'] or 0:>6.1f}"
              f"{r['ocf_ni'] or 0:>7.2f}{r['deduct'] or 0:>6.2f}{r['divy'] or 0:>6.1f}"
              f"  {r['cyclical']}")


def load_passed():
    """读回 screen 产出的通过名单。"""
    path = os.path.join(CACHE, "mainboard_passed.csv")
    with open(path) as f:
        return list(csv.DictReader(f))


def num(r, k, fmt=".1f", dash="—", pct=False):
    v = r.get(k)
    if v in (None, "", "None"):
        return dash
    try:
        return format(float(v), fmt) + ("%" if pct else "")
    except ValueError:
        return dash


COLS = ["代码", "名称", "行业", "ROE中位", "毛利率", "净利率", "OCF/NI", "扣非占比",
        "股本变化", "上市", "股息率", "周期"]


def table(rows):
    out = ["| " + " | ".join(COLS) + " |", "|" + "---|" * len(COLS)]
    for r in rows:
        cyc = "⚠ 周期" if r["cyclical"] else ""
        out.append("| " + " | ".join([
            f"{r['code']}", r["name"], r["board"] or "—",
            num(r, "roe_med"), num(r, "gm_avg"), num(r, "ni_med"), num(r, "ocf_ni", ".2f"),
            num(r, "deduct", ".2f"), num(r, "dil", pct=True), num(r, "listed_years", ".0f"),
            num(r, "divy"), cyc]) + " |")
    return "\n".join(out)


def cmd_report(outdir):
    rows = load_passed()
    fin = [r for r in rows if any(k in (r["board"] or "") for k in FIN_KW)]
    non = [r for r in rows if r not in fin]
    t1 = [r for r in non if r["tier"] == "T1核心"]
    t2 = [r for r in non if r["tier"] == "T2优质"]
    t3 = [r for r in non if r["tier"] == "T3合格"]
    os.makedirs(outdir, exist_ok=True)

    def write(name, text):
        with open(os.path.join(outdir, name), "w") as f:
            f.write(text.rstrip() + "\n")
        print(f"  {name}")

    write("01-T1核心名单.md", f"""# A股主板 T1核心（{len(t1)}家）

机械分档顶层：ROE中位≥15% 且 净利率中位≥10% 且 毛利率≥30% 且 OCF/NI≥0.9 且
扣非占比≥0.85 且 上市≥8年，且最差年份 ROE 未跌破（周期股 −10%、非周期股 0）。
阈值见 README。金融板块不在此列，见 `04-金融板块.md`。
⚠ 标记为强周期行业，高点 ROE 不代表常态盈利能力。

{table(t1)}
""")
    write("02-T2优质名单.md", f"""# A股主板 T2优质（{len(t2)}家）

ROE中位≥12% 且 OCF/NI≥0.7 且 扣非占比≥0.7 且 净利率≥6%，上市满 5 年。

{table(t2)}
""")
    write("03-T3合格池.md", f"""# A股主板 T3合格池（{len(t3)}家）

通过七条去劣、但未达到 T2 阈值。这一档是同业对比和"候选替代标的"的取样池，
不是"值得买入"的结论。

{table(t3)}
""")
    write("04-金融板块.md", f"""# 金融板块（{len(fin)}家，单列）

**这一档不是质量结论。** 去劣的七条指标对银行/保险/证券不成立：银行不适用第 3 条
（利差经营本身就是借钱赚钱）、毛利率科目天然不披露、资产负债率必然 >90%。
列为"通过"只说明它们没在其余四条上被机械排除。

真正要看的指标（本表未取数）：不良率与关注类贷款迁徙、拨备覆盖率、核心一级资本充足率、
净息差与负债成本、保险的内含价值与代理人产能、券商的自营波动与经纪市占率。

| 代码 | 名称 | 行业 | ROE中位 | ROE最低 | 净利率 | OCF/NI | 股本变化 | 上市 | 股息率 |
|---|---|---|---|---|---|---|---|---|---|
""" + "\n".join(
        "| " + " | ".join([r["code"], r["name"], r["board"] or "—", num(r, "roe_med"),
                           num(r, "roe_min"), num(r, "ni_med"), num(r, "ocf_ni", ".2f"),
                           num(r, "dil", pct=True), num(r, "listed_years", ".0f"),
                           num(r, "divy")]) + " |" for r in fin) + "\n")

    # 疑似误杀：仅因一条规则被排除，且其余质量指标明确优秀
    allrows = list(csv.DictReader(open(os.path.join(CACHE, "mainboard_all.csv"))))
    sus = []
    for r in allrows:
        fs = [x for x in r["fails"].split(",") if x]
        if r["verdict"] != "排除" or len(fs) != 1 or fs[0] == "ST":
            continue
        roe, ded = float(r["roe_med"] or 0), float(r["deduct"] or 0)
        if roe >= 15 and ded >= 0.8:
            sus.append(r)
    sus.sort(key=lambda x: -float(x["roe_med"]))
    write("05-疑似误杀待复核.md", f"""# 疑似误杀待复核（{len(sus)}家）

筛选口径：被排除、且**只触犯一条**规则、ROE中位≥15%、扣非占比≥0.8。
这些不是"已排除"，是"规则输出了排除、但人工应当复核"。

注意最后两条是规则的已知盲区（见 README 局限性）：
- `3-利息覆盖` 取最近**盈利年份**计算，若窗口内全亏按不通过处理；
- `7-稀释` 无法区分并购换股与定增/配股，规则原文只排除"非并购原因"的膨胀。

{table(sus)}
""")
    print(f"\n输出目录：{outdir}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("fetch")
    sp = sub.add_parser("screen")
    sp.add_argument("--top", type=int, default=60)
    rp = sub.add_parser("report")
    rp.add_argument("--outdir", default=None)
    args = ap.parse_args()
    if args.cmd == "fetch":
        cmd_fetch()
    elif args.cmd == "screen":
        cmd_screen(args.top)
    elif args.cmd == "report":
        cmd_report(args.outdir or os.path.join(ROOT, "reports", "A股主板优质公司池-20261202"))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
