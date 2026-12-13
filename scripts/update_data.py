import json
import math
import re
import html
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
LATEST = DATA / "latest.json"
HISTORY = DATA / "history.json"
POSITIONS = DATA / "positions.json"
TZ = ZoneInfo("Asia/Shanghai")
now = datetime.now(TZ)
end_day = (now.date() - timedelta(days=1)).strftime("%Y%m%d")
start_day = "20180101"


def clean(v):
    if pd.isna(v):
        return None
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    return str(v)


def pick(row, names):
    for name in names:
        if name in row and pd.notna(row[name]):
            return clean(row[name])
    return None


def load_old():
    if LATEST.exists():
        try:
            return json.loads(LATEST.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"rows": []}


# Historical continuous contract data: LH0 is the Sina/DCE pig continuous series.
df = ak.futures_main_sina(symbol="LH0", start_date=start_day, end_date=end_day)
if df is None or df.empty:
    raise RuntimeError("新浪 LH0 主力连续历史行情返回空数据；为防止覆盖旧数据，本次停止更新。")

records = []
for _, row in df.iterrows():
    d = pick(row, ["date", "日期", "交易日期"])
    if d is None:
        continue
    date_text = str(d).replace("-", "")[:8]
    if len(date_text) != 8 or date_text > end_day:
        continue
    records.append({
        "date": date_text,
        "open": pick(row, ["open", "开盘价", "开盘"]),
        "high": pick(row, ["high", "最高价", "最高"]),
        "low": pick(row, ["low", "最低价", "最低"]),
        "close": pick(row, ["close", "收盘价", "收盘"]),
        "volume": pick(row, ["volume", "成交量"]),
        "hold": pick(row, ["hold", "持仓量", "持仓"]),
        "settle": pick(row, ["settle", "结算价", "动态结算价"]),
    })
records = [r for r in records if r["close"] is not None]
records.sort(key=lambda x: x["date"])
if not records:
    raise RuntimeError("行情数据未包含有效收盘价；本次停止更新。")

# Keep the source's full available history, and merge old rows in case the source
# temporarily omits an earlier date. Never replace a good row with a null value.
old = load_old()
merged = {str(r["date"]).replace("-", ""): r for r in old.get("rows", []) if r.get("date")}
for r in records:
    previous = merged.get(r["date"], {})
    merged[r["date"]] = {k: (r[k] if r[k] is not None else previous.get(k)) for k in r}
rows = [merged[k] for k in sorted(merged) if k <= end_day]
if not rows:
    raise RuntimeError("合并后无有效行情记录。")

latest_date = rows[-1]["date"]
if latest_date < end_day:
    # This is normal on weekends/holidays or when the exchange has not published
    # the prior session yet. Keep the last valid exchange trading date.
    note = "数据源当前最新交易日早于昨日（可能为周末、节假日或尚未发布）。"
else:
    note = "已获取截至最近一个完整交易日的行情。"

payload = {
    "source": "新浪财经 LH0 生猪主力连续（日线）；由 AKShare 获取",
    "updated_at": now.isoformat(timespec="seconds"),
    "last_trade_date": latest_date,
    "requested_through": end_day,
    "status": "ok",
    "message": note,
    "rows": rows,
}
LATEST.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
HISTORY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

# DCE membership rankings are optional: a ranking endpoint outage must not
# invalidate otherwise valid daily price history. DCE publishes variety-level
# rankings, not a full representation of all market participants.
position_payload = {
    "source": "大连商品交易所会员持仓排名（通过 AKShare 尝试获取）",
    "trade_date": latest_date,
    "updated_at": now.isoformat(timespec="seconds"),
    "status": "unavailable",
    "message": "本次未能取得有效的 LH 会员持仓排名；价格行情仍可正常更新。",
    "rows": [],
}
try:
    rank_df = None
    fn = getattr(ak, "futures_rank_table_dce", None)
    if callable(fn):
        try:
            rank_df = fn(date=latest_date, symbols="LH")
        except TypeError:
            rank_df = fn(date=latest_date)
    if rank_df is None:
        fn = getattr(ak, "futures_dce_position_rank", None)
        if callable(fn):
            rank_df = fn(date=latest_date)
    if isinstance(rank_df, dict):
        frames = []
        for key, value in rank_df.items():
            if isinstance(value, pd.DataFrame) and not value.empty:
                temp = value.copy()
                temp["contract_or_variety"] = str(key)
                frames.append(temp)
        rank_df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if isinstance(rank_df, pd.DataFrame) and not rank_df.empty:
        # Preserve the exchange/AKShare field names for auditability.
        rows_rank = rank_df.where(pd.notna(rank_df), None).to_dict(orient="records")
        rows_rank = [{str(k): clean(v) for k, v in x.items()} for x in rows_rank]
        position_payload.update({
            "status": "ok",
            "message": "排名数据已获取；大商所品种排名不代表所有机构账户或全部资金流。",
            "rows": rows_rank,
        })
except Exception as exc:
    position_payload["message"] = "会员持仓接口暂不可用：" + str(exc)[:300]
POSITIONS.write_text(json.dumps(position_payload, ensure_ascii=False, indent=2), encoding="utf-8")


# Identify the actual active LH contract from the tradable-contract snapshot.
# Main selection: highest open interest; use volume only when OI is unavailable.
previous_main_payload = {}
try:
    previous_path = DATA / "main_contract.json"
    if previous_path.exists():
        previous_main_payload = json.loads(previous_path.read_text(encoding="utf-8"))
except Exception:
    previous_main_payload = {}

main_payload = {
    "source": "新浪财经 LH 全部可交易合约快照 + 单合约历史日线",
    "updated_at": now.isoformat(timespec="seconds"),
    "status": "unavailable",
    "message": "未取得有效实际主力合约；LH0 连续价格不会替代实际合约。",
    "trade_date": latest_date,
    "main_contract": None,
    "selection_method": "可交易合约中持仓量最大；持仓量缺失时按成交量排序",
    "rows": [],
    "contracts": [],
}
try:
    ladder = ak.futures_zh_realtime_sina(symbol="生猪")
    ladder_rows = []
    if isinstance(ladder, pd.DataFrame) and not ladder.empty:
        for _, row in ladder.iterrows():
            code = pick(row, ["symbol", "合约", "代码"])
            if not code:
                continue
            code = str(code).upper()
            if not code.startswith("LH") or code.endswith("0"):
                continue
            ladder_rows.append({
                "contract": code,
                "price": pick(row, ["trade", "current_price", "最新价"]),
                "open": pick(row, ["open", "开盘价"]),
                "high": pick(row, ["high", "最高价"]),
                "low": pick(row, ["low", "最低价"]),
                "volume": pick(row, ["volume", "成交量"]),
                "hold": pick(row, ["position", "hold", "持仓量"]),
                "change_pct": pick(row, ["changepercent", "涨跌幅"]),
            })
    ladder_rows.sort(key=lambda x: (
        -(x["hold"] if x["hold"] is not None else -1),
        -(x["volume"] if x["volume"] is not None else -1),
        x["contract"],
    ))
    main_payload["contracts"] = ladder_rows
    main_code = ladder_rows[0]["contract"] if ladder_rows else None
    if main_code:
        selection_message = "已按可交易合约持仓量识别当前主力，并获取该实际交割合约历史日线。"
    else:
        raise RuntimeError("新浪 LH 合约快照未返回可用合约")
except Exception as primary_exc:
    # Fallback to Sina's DCE main-contract list if the all-contract snapshot times out.
    try:
        fallback_df = ak.futures_main_contract_sina(symbol="dce")
        fallback_col = "合约" if "合约" in fallback_df.columns else fallback_df.columns[0]
        fallback_codes = [str(x).upper() for x in fallback_df[fallback_col].dropna().tolist() if str(x).upper().startswith("LH")]
        main_code = fallback_codes[0] if fallback_codes else None
        selection_message = "全部合约快照不可用，已回退至新浪大商所主力合约列表。"
        if not main_code:
            raise RuntimeError("主力合约列表未返回 LH 合约")
    except Exception as fallback_exc:
        main_code = None
        main_payload["message"] = "实际合约行情接口暂不可用；快照错误：" + str(primary_exc)[:140] + "；主力列表回退错误：" + str(fallback_exc)[:140]

if main_code:
    try:
        contract_df = ak.futures_zh_daily_sina(symbol=main_code)
        if contract_df is not None and not contract_df.empty:
            contract_rows = []
            for _, row in contract_df.iterrows():
                d = pick(row, ["date", "日期", "交易日期"])
                if d is None:
                    continue
                date_text = str(d).replace("-", "")[:8]
                if len(date_text) == 8 and date_text <= end_day:
                    contract_rows.append({
                        "date": date_text,
                        "open": pick(row, ["open", "开盘价"]),
                        "high": pick(row, ["high", "最高价"]),
                        "low": pick(row, ["low", "最低价"]),
                        "close": pick(row, ["close", "收盘价"]),
                        "volume": pick(row, ["volume", "成交量"]),
                        "hold": pick(row, ["hold", "持仓量"]),
                        "settle": pick(row, ["settle", "结算价", "动态结算价"]),
                    })
            contract_rows = [x for x in contract_rows if x["close"] is not None]
            contract_rows.sort(key=lambda x: x["date"])
            if contract_rows:
                main_payload.update({
                    "status": "ok",
                    "message": selection_message,
                    "main_contract": main_code,
                    "trade_date": contract_rows[-1]["date"],
                    "rows": contract_rows[-500:],
                })
            else:
                main_payload["message"] = "已识别 " + main_code + "，但未取得有效历史日线。"
    except Exception as exc:
        main_payload["message"] = "已识别 " + main_code + "，但实际合约历史行情获取失败：" + str(exc)[:220]

# Fetch daily history for the liquid contract ladder to support real calendar-spread analysis.
contract_histories = {}
for contract_item in sorted(main_payload.get("contracts", []), key=lambda x: x.get("contract", "")):
    code = contract_item.get("contract")
    if not code:
        continue
    try:
        hist_df = ak.futures_zh_daily_sina(symbol=code)
        hist_rows = []
        if isinstance(hist_df, pd.DataFrame) and not hist_df.empty:
            for _, hist_row in hist_df.iterrows():
                d = pick(hist_row, ["date", "日期", "交易日期"])
                close_value = pick(hist_row, ["close", "收盘价", "收盘"])
                if d is None or close_value is None:
                    continue
                date_text = str(d).replace("-", "")[:8]
                if len(date_text) == 8 and date_text <= end_day:
                    hist_rows.append({"date": date_text, "close": close_value})
        hist_rows.sort(key=lambda x: x["date"])
        if hist_rows:
            contract_histories[code] = hist_rows[-500:]
    except Exception as exc:
        print(f"合约历史获取失败 {code}: {str(exc)[:160]}")

# Calendar spread convention: far-month close minus near-month close.
spread_series = []
codes_by_expiry = sorted(contract_histories.keys())
for idx in range(len(codes_by_expiry) - 1):
    near_code, far_code = codes_by_expiry[idx], codes_by_expiry[idx + 1]
    near_map = {r["date"]: float(r["close"]) for r in contract_histories[near_code]}
    far_map = {r["date"]: float(r["close"]) for r in contract_histories[far_code]}
    common_dates = sorted(set(near_map) & set(far_map))
    spread_rows = [{"date": d, "spread": round(far_map[d] - near_map[d], 2)} for d in common_dates]
    if spread_rows:
        vals = [r["spread"] for r in spread_rows]
        latest_spread = vals[-1]
        rank_pct = round(sum(v <= latest_spread for v in vals) / len(vals) * 100, 1)
        spread_series.append({
            "near": near_code, "far": far_code, "convention": "远月-近月",
            "latest_date": spread_rows[-1]["date"], "latest_spread": latest_spread,
            "historical_percentile": rank_pct, "matched_days": len(spread_rows),
            "rows": spread_rows[-365:]
        })
main_payload["contract_histories"] = contract_histories
main_payload["calendar_spreads"] = spread_series

(DATA / "main_contract.json").write_text(
    json.dumps(main_payload, ensure_ascii=False, indent=2), encoding="utf-8"
)


if main_payload.get("status") != "ok" and previous_main_payload.get("status") == "ok" and previous_main_payload.get("rows"):
    main_payload = previous_main_payload.copy()
    main_payload["status"] = "stale"
    main_payload["updated_at"] = now.isoformat(timespec="seconds")
    main_payload["message"] = "本次主力合约行情源暂时不可用，沿用上次有效实际合约数据；图表日期为 " + str(main_payload.get("trade_date", "未知")) + "，请注意数据时效。"

# Persist main-contract roll events so the alert remains visible after the switch day.
previous_code = previous_main_payload.get("main_contract")
switch_history = list(previous_main_payload.get("switch_history", []))
if main_payload.get("main_contract") and previous_code and main_payload["main_contract"] != previous_code:
    switch_history.append({
        "date": main_payload.get("trade_date", latest_date),
        "from": previous_code,
        "to": main_payload["main_contract"],
        "note": "按本次可交易合约持仓量排名识别的主力合约发生变化。"
    })
main_payload["previous_main_contract"] = previous_code
main_payload["switch_history"] = switch_history[-20:]

# Automatically refresh hog spot, cost and supply series using current AKShare names.
# Preserve the last known good industry observations. A failed fetch must never
# replace valid historical rows with an empty/unavailable payload.
FUNDAMENTALS = DATA / "fundamentals.json"
try:
    old_fundamentals = json.loads(FUNDAMENTALS.read_text(encoding="utf-8")) if FUNDAMENTALS.exists() else {}
except Exception:
    old_fundamentals = {}
fundamentals = old_fundamentals if isinstance(old_fundamentals, dict) else {}
fundamentals.update({
    "source": "AKShare hog spot/cost/supply endpoints; supplemental market index",
    "updated_at": now.isoformat(timespec="seconds"),
    "last_checked_at": now.isoformat(timespec="seconds"),
    "status": "partial",
})
fundamentals.setdefault("spot", {"status": "unavailable"})
fundamentals.setdefault("warehouse_receipts", {"status": "unavailable"})
fundamentals.setdefault("series", {})
fundamentals.setdefault("fetch_status", {})

def mark_series_failure(label, exc):
    previous = fundamentals["series"].get(label, {})
    message = str(exc)[:240] if exc else "接口未返回记录"
    if previous.get("rows") and previous.get("latest"):
        previous["status"] = "stale"
        previous["last_checked_at"] = now.isoformat(timespec="seconds")
        previous["last_error"] = message
        previous["message"] = "本次更新失败，保留最近有效数据。"
        fundamentals["series"][label] = previous
    else:
        fundamentals["series"][label] = {
            "status": "unavailable", "message": message,
            "last_checked_at": now.isoformat(timespec="seconds")
        }
    fundamentals["fetch_status"][label] = {
        "checked_at": now.isoformat(timespec="seconds"),
        "status": "stale" if previous.get("rows") else "unavailable",
        "error": message
    }

def period_info(value):
    """Return a sortable date key and ISO observation date for daily/weekly/monthly/quarterly/yearly labels."""
    s = str(value or "").strip()
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        y, mo, day = map(int, m.groups())
        return y * 10000 + mo * 100 + day, f"{y:04d}-{mo:02d}-{day:02d}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        y, mo, day = map(int, m.groups())
        return y * 10000 + mo * 100 + day, f"{y:04d}-{mo:02d}-{day:02d}"
    m = re.match(r"^(\d{4})年([一二三四])季度", s)
    if m:
        y = int(m.group(1))
        q = {"一": 1, "二": 2, "三": 3, "四": 4}[m.group(2)]
        mo, day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
        return y * 10000 + mo * 100 + day, f"{y:04d}-{mo:02d}-{day:02d}"
    m = re.match(r"^(\d{4})年第(\d{1,2})周", s)
    if m:
        y, week = int(m.group(1)), int(m.group(2))
        d = datetime.fromisocalendar(y, min(max(week, 1), 52), 7).date()
        return d.year * 10000 + d.month * 100 + d.day, d.isoformat()
    m = re.match(r"^(\d{4})年(\d{1,2})月", s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        import calendar
        day = calendar.monthrange(y, mo)[1]
        return y * 10000 + mo * 100 + day, f"{y:04d}-{mo:02d}-{day:02d}"
    m = re.match(r"^(\d{4})$", s)
    if m:
        y = int(m.group(1))
        return y * 10000 + 1231, f"{y:04d}-12-31"
    return 0, ""

def store_series(label, frame):
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        mark_series_failure(label, "接口未返回记录")
        return None
    incoming = [{str(k): clean(v) for k, v in row.items()} for row in frame.to_dict(orient="records")]
    previous_item = fundamentals["series"].get(label, {})
    merged_rows = {}
    for old_row in previous_item.get("rows", []):
        raw_date = next((old_row.get(k) for k in ["date", "日期", "周期", "时间", "日期时间"] if old_row.get(k) not in (None, "")), "")
        sort_key, iso_date = period_info(raw_date)
        if iso_date:
            merged_rows[iso_date] = old_row
    for new_row in incoming:
        raw_date = next((new_row.get(k) for k in ["date", "日期", "周期", "时间", "日期时间"] if new_row.get(k) not in (None, "")), "")
        sort_key, iso_date = period_info(raw_date)
        if iso_date:
            prior = merged_rows.get(iso_date, {})
            merged_rows[iso_date] = {k: (v if v is not None else prior.get(k)) for k, v in new_row.items()}
    sorted_dates = sorted(merged_rows, key=lambda d: period_info(d)[0])
    series_rows = [merged_rows[d] for d in sorted_dates][-365:]
    if not series_rows:
        mark_series_failure(label, "接口返回记录但没有可识别日期")
        return None
    latest_row = dict(series_rows[-1])
    previous_row = series_rows[-2] if len(series_rows) > 1 else {}
    raw_latest_date = next((latest_row.get(k) for k in ["date", "日期", "周期", "时间", "日期时间"] if latest_row.get(k) not in (None, "")), "")
    raw_previous_date = next((previous_row.get(k) for k in ["date", "日期", "周期", "时间", "日期时间"] if previous_row.get(k) not in (None, "")), "")
    latest_sort, latest_iso = period_info(raw_latest_date)
    _, previous_iso = period_info(raw_previous_date)
    changes = {}
    for key, latest_value in list(latest_row.items()):
        if key in ["date", "日期", "时间", "日期时间", "周期"] or latest_value is None:
            continue
        previous_value = previous_row.get(key)
        try:
            current_number, previous_number = float(latest_value), float(previous_value)
            if not math.isfinite(current_number) or not math.isfinite(previous_number):
                continue
            if current_number == 0 and previous_number > 0:
                latest_row[key] = None
                continue
            if previous_number != 0:
                changes[str(key)] = {
                    "previous_value": previous_number,
                    "change": round(current_number - previous_number, 6),
                    "change_pct": round((current_number / previous_number - 1) * 100, 4),
                }
        except (TypeError, ValueError):
            continue
    unit_map = {
        "外三元生猪价格": {"value": "元/公斤"},
        "成本-玉米": {"value": "元/吨"}, "成本-豆粕": {"value": "元/吨"},
        "成本-二元母猪价格": {"value": "元/公斤"}, "成本-仔猪价格": {"value": "元/公斤"},
        "供需-猪粮比价": {"value": "倍"},
        "供需-生猪产能": {"能繁母猪存栏": "万头", "生猪存栏": "万头", "生猪出栏": "万头", "生猪出栏（前三季度累计）": "万头", "猪肉产量（前三季度累计）": "万吨"},
        "供需-饲料原料数据": {"大豆进口金额": "万美元", "玉米进口金额": "万美元", "大豆播种面积": "千公顷", "玉米播种面积": "千公顷"},
        "供需-储备冻猪肉": {"value": "万吨"}, "供需-猪肉批发价": {"value": "元/公斤"},
        "供需-白条肉": {"白条肉平均出厂价格": "元/公斤", "环比": "%", "同比": "%"},
        "供需-育肥猪": {"benzhou": "原始统计口径"},
        "供需-肉类价格指数": {"value": "点"},
        "行情宝生猪市场价格指数": {"指数": "点", "4个月均线": "点", "6个月均线": "点", "12个月均线": "点", "预售均价": "元/公斤", "成交均价": "元/公斤", "成交均重": "公斤"},
    }
    units = unit_map.get(label, {})
    field_units = {str(k): units.get(str(k), "原始统计口径") for k in latest_row if k not in ["date", "日期", "时间", "日期时间", "周期"]}
    age_days = max(0, (now.date() - datetime.strptime(latest_iso, "%Y-%m-%d").date()).days) if latest_iso else 9999
    frequency = ("季度/累计" if label == "供需-生猪产能" else
                 "年度" if label == "供需-饲料原料数据" else
                 "周度" if label in ["成本-仔猪价格", "供需-白条肉", "行情宝生猪市场价格指数"] else
                 "月度" if label in ["成本-二元母猪价格", "供需-肉类价格指数"] else
                 "不定期发布" if label in ["供需-储备冻猪肉", "供需-育肥猪"] else "日度")
    stale_after = 160 if frequency == "季度/累计" else 550 if frequency == "年度" else 70 if frequency == "月度" else 90 if frequency == "不定期发布" else 21 if frequency == "周度" else 4
    data_status = "ok" if age_days <= stale_after else "stale"
    # A successful fetch of an old API snapshot does not make old observations current.
    source_name = previous_item.get("source")
    if not source_name:
        if label.startswith("成本-"):
            source_name = "AKShare futures_hog_cost（第三方数据接口）"
        elif label.startswith("供需-"):
            source_name = "AKShare futures_hog_supply（第三方数据接口）"
        elif label == "行情宝生猪市场价格指数":
            source_name = "AKShare futures_hog_spot_price（行情宝周度指标）"
        elif label == "外三元生猪价格":
            source_name = "AKShare futures_hog_core（第三方日度参考）"
    fundamentals["series"][label] = {
        "status": data_status, "frequency": frequency, "units": field_units,
        "latest_date": latest_iso or str(raw_latest_date),
        "latest_period": str(raw_latest_date),
        "previous_date": previous_iso or (str(raw_previous_date) if raw_previous_date else None),
        "latest": latest_row, "changes": changes, "rows": series_rows,
        "source": source_name,
        "last_checked_at": now.isoformat(timespec="seconds"),
    }
    fundamentals["fetch_status"][label] = {"checked_at": now.isoformat(timespec="seconds"), "status": data_status, "source": source_name}
    return series_rows


# Daily national live-hog price series, yuan/kg.
try:
    hog_spot_df = ak.futures_hog_core(symbol="外三元")
    spot_rows = store_series("外三元生猪价格", hog_spot_df)
    if spot_rows:
        value_col = next((k for k in ["value", "价格", "价格-公斤"] if k in hog_spot_df.columns), None)
        if value_col:
            vals = pd.to_numeric(hog_spot_df[value_col], errors="coerce").dropna()
            if not vals.empty:
                recent = vals.tail(7)
                latest_value = float(vals.iloc[-1])
                fundamentals["spot"] = {
                    "status": "ok",
                    "last_checked_at": now.isoformat(timespec="seconds"),
                    "source": "玄田数据外三元生猪价格（日度）",
                    "latest_date": fundamentals["series"]["外三元生猪价格"]["latest_date"],
                    "latest_yuan_per_kg": round(latest_value, 4),
                    "latest_yuan_per_ton": round(latest_value * 1000, 2),
                    "mean_7d_yuan_per_ton": round(float(recent.mean()) * 1000, 2),
                    "median_7d_yuan_per_ton": round(float(recent.median()) * 1000, 2),
                    "note": "全国外三元参考价，不等同指定交割地现货报价；用于行业基差参考，需关注地区、品级与交割标准差异。",
                }
except Exception as exc:
    old_spot = fundamentals.get("spot", {})
    if old_spot.get("status") == "ok":
        old_spot["status"] = "stale"
        old_spot["last_checked_at"] = now.isoformat(timespec="seconds")
        old_spot["last_error"] = str(exc)[:240]
        fundamentals["spot"] = old_spot
    else:
        fundamentals["spot"] = {"status": "unavailable", "message": str(exc)[:240]}
    fundamentals["fetch_status"]["spot"] = {"checked_at": now.isoformat(timespec="seconds"), "status": fundamentals["spot"].get("status"), "error": str(exc)[:240]}

# Cost-side indicators.
for label in ["玉米", "豆粕", "二元母猪价格", "仔猪价格"]:
    try:
        store_series("成本-" + label, ak.futures_hog_cost(symbol=label))
    except Exception as exc:
        mark_series_failure("成本-" + label, exc)

# Supply, demand and industry indicators.
for label in ["猪粮比价", "生猪产能", "饲料原料数据", "储备冻猪肉", "猪肉批发价", "白条肉", "育肥猪", "肉类价格指数"]:
    try:
        store_series("供需-" + label, ak.futures_hog_supply(symbol=label))
    except Exception as exc:
        mark_series_failure("供需-" + label, exc)

# Supplemental weekly spot-market index.
try:
    hog_index_df = ak.futures_hog_spot_price()
    store_series("行情宝生猪市场价格指数", hog_index_df)
except Exception as exc:
    mark_series_failure("行情宝生猪市场价格指数", exc)

# Fallback daily market reference from CPCTI national benchmark page.
# It is a third-party national snapshot, not a delivery-location spot quote.
try:
    req = urllib.request.Request(
        "https://www.cpcti.com/province/0/city/0.html",
        headers={"User-Agent": "Mozilla/5.0 (compatible; LHResearch/1.0)"}
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        page = response.read().decode("utf-8", errors="ignore")
    visible = html.unescape(re.sub(r"<[^>]+>", " ", page))
    visible = re.sub(r"\s+", " ", visible)
    date_match = re.search(r"行情更新时间\s*[:：]\s*(\d{4})年(\d{1,2})月(\d{1,2})日", visible)
    snapshot_date = (f"{date_match.group(1)}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
                     if date_match else None)
    patterns = {
        "外三元生猪价格": (r"生猪\s*[（(]\s*外三元\s*[）)]\s*([\d,.]+)\s*元/公斤", "元/公斤"),
        "成本-玉米": (r"玉米\s*[（(]\s*14%水份\s*[）)]\s*([\d,.]+)\s*元/吨", "元/吨"),
        "成本-豆粕": (r"豆粕\s*[（(]\s*43%蛋白\s*[）)]\s*([\d,.]+)\s*元/吨", "元/吨"),
        "供需-猪粮比价": (r"猪粮比\s*([\d.]+)\s*:\s*1", "倍"),
    }
    def upsert_daily_snapshot(label, value, unit, source_date):
        if not source_date:
            return
        old_item = fundamentals["series"].get(label, {})
        rows_by_date = {}
        for row in old_item.get("rows", []):
            old_date = str(row.get("date", row.get("日期", "")))[:10]
            if old_date:
                rows_by_date[old_date] = row
        rows_by_date[source_date] = {"date": source_date, "value": value}
        merged = [rows_by_date[d] for d in sorted(rows_by_date)][-365:]
        prev = merged[-2] if len(merged) > 1 else {}
        prev_value = prev.get("value")
        changes = {}
        if prev_value is not None and float(prev_value) != 0:
            changes["value"] = {
                "previous_value": float(prev_value),
                "change": round(value - float(prev_value), 4),
                "change_pct": round((value / float(prev_value) - 1) * 100, 4)
            }
        fundamentals["series"][label] = {
            "status": "ok", "source": source_name, "units": {"value": unit},
            "latest_date": source_date, "previous_date": prev.get("date"),
            "latest": {"date": source_date, "value": value},
            "changes": changes, "rows": merged,
            "last_checked_at": now.isoformat(timespec="seconds")
        }
        fundamentals["fetch_status"][label] = {
            "checked_at": now.isoformat(timespec="seconds"),
            "status": "ok", "source": source_name
        }
    source_name = "正大猪博士全国基准行情（第三方日度参考）"
    if snapshot_date:
        for label, (pattern, unit) in patterns.items():
            match = re.search(pattern, visible)
            if match:
                value = float(match.group(1).replace(",", ""))
                upsert_daily_snapshot(label, value, unit, snapshot_date)
        hog_item = fundamentals["series"].get("外三元生猪价格", {})
        hog_latest = hog_item.get("latest", {})
        hog_value = hog_latest.get("value")
        if hog_value is not None and hog_item.get("latest_date") == snapshot_date:
            recent = [float(row["value"]) for row in hog_item.get("rows", [])[-7:] if row.get("value") is not None]
            fundamentals["spot"] = {
                "status": "ok", "source": source_name,
                "latest_date": snapshot_date,
                "latest_yuan_per_kg": round(float(hog_value), 4),
                "latest_yuan_per_ton": round(float(hog_value) * 1000, 2),
                "mean_7d_yuan_per_ton": None,
                "median_7d_yuan_per_ton": None,
                "last_checked_at": now.isoformat(timespec="seconds"),
                "note": "第三方全国基准日度参考价，非指定交割地区交割品现货报价；地区、品级与交割标准存在差异。"
            }
        print(f"备用全国行情源已读取：{snapshot_date}；匹配指标 {sum(1 for label in patterns if fundamentals['series'].get(label, {}).get('latest_date') == snapshot_date)} 项")
except Exception as exc:
    print(f"备用全国行情源获取失败：{str(exc)[:240]}")

# DCE warehouse receipt data: query the exchange daily report for the latest completed
# session and nearby prior sessions. Never substitute undated/monthly third-party snapshots.
try:
    receipt_fn = getattr(ak, "futures_warehouse_receipt_dce", None)
    last_error = None
    receipt_found = False
    if callable(receipt_fn):
        base_date = datetime.strptime(latest_date, "%Y%m%d").date()
        candidate_dates = [base_date - timedelta(days=offset) for offset in range(0, 11)]
        candidate_dates = [d for d in candidate_dates if d.weekday() < 5]
        for candidate in candidate_dates:
            candidate_text = candidate.strftime("%Y%m%d")
            try:
                receipt_result = receipt_fn(date=candidate_text)
                receipt_df = receipt_result if isinstance(receipt_result, pd.DataFrame) else None
                if isinstance(receipt_result, dict):
                    matches = [v for k, v in receipt_result.items() if "生猪" in str(k) or "LH" in str(k).upper()]
                    receipt_df = pd.concat([v for v in matches if isinstance(v, pd.DataFrame)], ignore_index=True) if matches else None
                if not isinstance(receipt_df, pd.DataFrame) or receipt_df.empty:
                    continue
                name_col = next((k for k in ["品种名称", "品种", "品种代码"] if k in receipt_df.columns), None)
                if name_col:
                    receipt_df = receipt_df[receipt_df[name_col].astype(str).str.contains("生猪|LH|lh", case=False, na=False)]
                if receipt_df.empty:
                    continue
                receipt_rows = [{str(k): clean(v) for k, v in row.items()} for row in receipt_df.to_dict(orient="records")]
                today_key = next((k for k in receipt_df.columns if "今日仓单量" in str(k)), None)
                change_key = next((k for k in receipt_df.columns if "增减" in str(k)), None)
                if not today_key:
                    continue
                subtotals = [row for row in receipt_rows if any("生猪小计" in str(v) for v in row.values())]
                total_rows = subtotals or [row for row in receipt_rows if not any("小计" in str(v) or "总计" in str(v) for v in row.values())]
                today_total = sum(float(row[today_key]) for row in total_rows if row.get(today_key) is not None)
                change_total = sum(float(row[change_key]) for row in total_rows if change_key and row.get(change_key) is not None) if change_key else None
                fundamentals["warehouse_receipts"] = {
                    "status": "ok", "trade_date": candidate_text,
                    "is_previous_day": candidate_text != latest_date,
                    "source": "大连商品交易所仓单日报（AKShare官方日报接口）",
                    "today_total": today_total, "change_total": change_total,
                    "unit": "手", "rows": receipt_rows,
                    "last_checked_at": now.isoformat(timespec="seconds"),
                }
                receipt_found = True
                break
            except Exception as exc:
                last_error = exc
    if not receipt_found:
        fundamentals["warehouse_receipts"] = {
            "status": "unavailable", "trade_date": latest_date,
            "message": "大商所仓单日报接口本次未取得可核验数据：" + (str(last_error)[:200] if last_error else "接口未返回生猪仓单记录"),
        }
except Exception as exc:
    fundamentals["warehouse_receipts"] = {"status": "unavailable", "trade_date": latest_date, "message": str(exc)[:240]}

# Preserve the newest verifiable DCE daily receipt report. The 2026-12-07
# exchange daily report was republished with a row-level total; retain it as stale
# baseline until the direct DCE endpoint returns a newer official report.
old_receipt = old_fundamentals.get("warehouse_receipts", {}) if isinstance(old_fundamentals, dict) else {}
current_receipt = fundamentals.get("warehouse_receipts", {})
known_receipt = {
    "status": "stale", "trade_date": "20261207", "is_previous_day": True,
    "today_total": 225, "change_total": 75, "unit": "手",
    "source": "99期货转载的大连商品交易所生猪仓单日报",
    "source_url": "https://www.99qh.com/article/%E7%94%9F%E7%8C%AA-1123351",
    "note": "最近可核对的交易所日报转载记录为2026-12-07；并非12-11日报。官方直连接口恢复后以更新的官方日报替换。",
    "rows": [{"日期": "2026-12-07", "品种": "生猪小计", "昨日仓单量": 150, "今日仓单量": 225, "增减": 75, "单位": "手"}],
}
def receipt_date_key(item):
    try:
        return int(str(item.get("trade_date", "0")).replace("-", "")[:8])
    except Exception:
        return 0
if current_receipt.get("status") != "ok":
    candidates = [x for x in [old_receipt, known_receipt] if x.get("today_total") is not None]
    if candidates:
        best = max(candidates, key=receipt_date_key)
        stale_receipt = dict(best)
        stale_receipt["status"] = "stale"
        stale_receipt["last_checked_at"] = now.isoformat(timespec="seconds")
        stale_receipt["last_error"] = current_receipt.get("message", "本次官方仓单日报接口不可用")
        fundamentals["warehouse_receipts"] = stale_receipt

# Dynamic basis: align daily external-hog spot data with the actual main-contract daily close.
basis_payload = {"status": "unavailable", "message": "缺少同日现货或实际合约数据，暂不计算基差估值。"}
try:
    spot_series = fundamentals["series"].get("外三元生猪价格", {})
    spot_history = spot_series.get("rows", [])
    main_history = main_payload.get("rows", [])
    spot_map = {}
    for item in spot_history:
        d = str(item.get("date", item.get("日期", ""))).replace("-", "")[:8]
        v = item.get("value")
        if d and v is not None:
            spot_map[d] = float(v) * 1000
    aligned = []
    for item in main_history:
        d = str(item.get("date", "")).replace("-", "")[:8]
        if d in spot_map and item.get("close") is not None:
            fut = float(item["close"])
            spot_price = spot_map[d]
            aligned.append({"date": d, "spot": spot_price, "future": fut, "basis": spot_price - fut})
    if aligned:
        recent = aligned[-20:]
        basis_values = [x["basis"] for x in recent]
        expected = float(pd.Series(basis_values).median())
        current = aligned[-1]
        std = float(pd.Series(basis_values).std(ddof=0))
        fair = current["spot"] - expected
        basis_payload = {
            "status": "ok",
            "trade_date": current["date"],
            "spot_yuan_per_ton": round(current["spot"], 2),
            "future_close_yuan_per_ton": round(current["future"], 2),
            "current_basis_yuan_per_ton": round(current["basis"], 2),
            "expected_basis_20d_median_yuan_per_ton": round(expected, 2),
            "fair_future_yuan_per_ton": round(fair, 2),
            "valuation_gap_yuan_per_ton": round(current["future"] - fair, 2),
            "basis_zscore_20d": round((current["basis"] - expected) / std, 3) if std > 0 else None,
            "matched_days": len(aligned),
            "method": "全国外三元日度参考价（元/公斤×1000）与当前主力实际合约日线按日期匹配；预期基差取最近20个匹配交易日基差中位数。",
            "warning": "全国外三元价格不是指定交割地交割品现货价；该估值是行业参考，不可替代交割地区基差。",
        }
except Exception as exc:
    basis_payload = {"status": "unavailable", "message": str(exc)[:220]}
main_payload["basis"] = basis_payload

(DATA / "main_contract.json").write_text(
    json.dumps(main_payload, ensure_ascii=False, indent=2), encoding="utf-8"
)
series_status = {name: item.get("status", "unknown") for name, item in fundamentals.get("series", {}).items()}
ok_count = sum(1 for status in series_status.values() if status == "ok")
stale_count = sum(1 for status in series_status.values() if status == "stale")
unavailable_count = sum(1 for status in series_status.values() if status == "unavailable")
fundamentals["status"] = "ok" if unavailable_count == 0 and stale_count == 0 else "partial"
fundamentals["summary"] = {
    "series_total": len(series_status), "ok": ok_count,
    "stale": stale_count, "unavailable": unavailable_count,
    "warehouse_receipts": fundamentals.get("warehouse_receipts", {}).get("status"),
    "spot": fundamentals.get("spot", {}).get("status"),
}
(DATA / "fundamentals.json").write_text(
    json.dumps(fundamentals, ensure_ascii=False, indent=2), encoding="utf-8"
)

print(f"已写入 {len(rows)} 条日线；最新交易日 {latest_date}；会员排名状态 {position_payload['status']}")
print(f"产业数据检查摘要：正常 {ok_count} 项；沿用旧数据 {stale_count} 项；不可用 {unavailable_count} 项；仓单 {fundamentals['summary']['warehouse_receipts']}；现货 {fundamentals['summary']['spot']}")
for label, status in series_status.items():
    print(f"产业指标 [{status}] {label}")
