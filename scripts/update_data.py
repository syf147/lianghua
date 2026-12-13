import json
import math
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


# Actual DCE active/main contract, kept separate from LH0 continuous series.
main_payload = {
    "source": "新浪财经大商所主力合约识别 + 实际交割合约日线",
    "updated_at": now.isoformat(timespec="seconds"),
    "status": "unavailable",
    "message": "未取得实际主力合约；LH0 连续价格不会替代实际合约。",
    "trade_date": latest_date,
    "main_contract": None,
    "rows": [],
    "contracts": [],
}
try:
    main_df = ak.futures_main_contract_sina(symbol="dce")
    main_candidates = []
    if isinstance(main_df, pd.DataFrame) and not main_df.empty:
        col = "合约" if "合约" in main_df.columns else main_df.columns[0]
        main_candidates = [str(x).upper() for x in main_df[col].dropna().tolist() if str(x).upper().startswith("LH")]
    if main_candidates:
        main_code = main_candidates[0]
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
                    "message": "已识别新浪大商所主力合约，并获取该实际交割合约日线；请留意主力切换。",
                    "main_contract": main_code,
                    "trade_date": contract_rows[-1]["date"],
                    "rows": contract_rows[-500:],
                })
    try:
        ladder = ak.futures_zh_realtime_sina(symbol="LH")
        if isinstance(ladder, pd.DataFrame) and not ladder.empty:
            ladder_rows = []
            for _, row in ladder.iterrows():
                code = pick(row, ["symbol", "合约", "代码"])
                if not code:
                    continue
                ladder_rows.append({
                    "contract": str(code).upper(),
                    "price": pick(row, ["trade", "current_price", "最新价"]),
                    "open": pick(row, ["open", "开盘价"]),
                    "high": pick(row, ["high", "最高价"]),
                    "low": pick(row, ["low", "最低价"]),
                    "volume": pick(row, ["volume", "成交量"]),
                    "hold": pick(row, ["position", "hold", "持仓量"]),
                    "change_pct": pick(row, ["changepercent", "涨跌幅"]),
                })
            ladder_rows.sort(key=lambda x: (-(x["hold"] or 0), x["contract"]))
            main_payload["contracts"] = ladder_rows
    except Exception as ladder_exc:
        main_payload["ladder_message"] = str(ladder_exc)[:240]
except Exception as exc:
    main_payload["message"] = "实际合约数据接口暂不可用：" + str(exc)[:300]

(DATA / "main_contract.json").write_text(
    json.dumps(main_payload, ensure_ascii=False, indent=2), encoding="utf-8"
)

print(f"已写入 {len(rows)} 条日线；最新交易日 {latest_date}；会员排名状态 {position_payload['status']}")
