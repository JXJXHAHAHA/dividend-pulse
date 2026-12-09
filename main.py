#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红利低波双标的 (515450 + 159307) 专属全自动实时择时看板生成器（手机打开即实时算分版）
功能：
1. 网页端内置“浏览器直连实时行情引擎”：每次在手机点开网页，0.5秒自动拉取腾讯财经(主)/东财(备)
   最新盘中/收盘前复权日K线，在手机端实时重算 MA250、52周位置、RSI(14)、动态股息率、高位熔断与100分总分！
2. 云端定时任务（周一至周五收盘后）静默刷新基准国债收益率、官方股息率与 latest_data.json，
   仅在每周五（或手动触发时）发送 QQ 邮箱周报至微信提醒，不打扰日常。
3. 修复 AKShare 1.20+ 接口更名（bond_zh_us_yield_em / index_value_csindex），兼容新旧版本。
"""

import argparse
import datetime
import json
import math
import os
import smtplib
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path

import numpy as np
import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
OUT_HTML_PATH = BASE_DIR / "docs" / "index.html"
OUT_JSON_PATH = BASE_DIR / "docs" / "latest_data.json"
DEFAULT_DASHBOARD_URL = "https://jxjxhahaha.github.io/dividend-pulse/"


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def beijing_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))


# ==============================================================================
# 一、多源数据抓取层（已适配 AKShare 1.20+ 新接口 + 自动降级兜底）
# ==============================================================================
def fetch_etf_history_qfq(code: str, market: str, days: int = 420) -> tuple[pd.DataFrame, str]:
    end_dt = beijing_now()
    start_dt = end_dt - datetime.timedelta(days=days)
    start_str = start_dt.strftime("%Y%m%d")
    end_str = end_dt.strftime("%Y%m%d")

    # 源 1：腾讯财经前复权日K接口（海外 GitHub Actions 访问极稳定、不限流，优先使用）
    try:
        symbol = f"{market}{code}"
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,320,qfq"
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get(url, headers=headers, timeout=15)
        payload = resp.json()
        node = payload.get("data", {}).get(symbol, {})
        rows = node.get("qfqday") or node.get("day") or []
        if len(rows) >= 60:
            parsed = []
            for r in rows:
                parsed.append({
                    "date": r[0],
                    "open": float(r[1]),
                    "close": float(r[2]),
                    "high": float(r[3]),
                    "low": float(r[4]),
                    "volume": float(r[5]) if len(r) > 5 else 0.0,
                })
            df = pd.DataFrame(parsed)
            df["date"] = pd.to_datetime(df["date"])
            df = df.sort_values("date").reset_index(drop=True)
            return df, "腾讯财经(前复权)"
    except Exception as e:
        print(f"[Warn] 腾讯财经源拉取 {code} 失败，尝试 AKShare 东财源: {e}")

    # 源 2：AKShare 东方财富前复权接口
    try:
        import akshare as ak
        df = ak.fund_etf_hist_em(
            symbol=code,
            period="daily",
            start_date=start_str,
            end_date=end_str,
            adjust="qfq",
        )
        if df is not None and len(df) >= 60:
            col_map = {
                "日期": "date",
                "开盘": "open",
                "收盘": "close",
                "最高": "high",
                "最低": "low",
                "成交量": "volume",
            }
            df = df.rename(columns=col_map)
            df["date"] = pd.to_datetime(df["date"])
            for c in ["open", "close", "high", "low", "volume"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            df = df.dropna(subset=["close"]).sort_values("date").reset_index(drop=True)
            if len(df) >= 60:
                return df[["date", "open", "close", "high", "low", "volume"]], "东方财富(前复权)"
    except Exception as e:
        print(f"[Warn] AKShare 东财接口拉取 {code} 失败: {e}")

    raise RuntimeError(f"无法获取 {code} 的前复权历史行情，请检查网络连接。")


def fetch_china_10y_bond(fallback: float = 1.55) -> tuple[float, str]:
    """获取最新中国10年期国债收益率 (%)，兼容 AKShare 1.20+ 新旧函数名"""
    try:
        import akshare as ak
        start_str = (beijing_now() - datetime.timedelta(days=60)).strftime("%Y%m%d")
        df = None
        for fn_name in ("bond_zh_us_yield_em", "bond_zh_us_rate"):
            fn = getattr(ak, fn_name, None)
            if fn is None:
                continue
            try:
                df = fn(start_date=start_str)
            except TypeError:
                df = fn()
            if df is not None and not df.empty:
                break

        if df is not None and not df.empty:
            for col in df.columns:
                col_s = str(col)
                if ("中国" in col_s or "中债" in col_s) and "10年" in col_s and "2年" not in col_s:
                    s = pd.to_numeric(df[col], errors="coerce").dropna()
                    if not s.empty:
                        val = float(s.iloc[-1])
                        if 0.5 < val < 8.0:
                            return round(val, 3), "中债实时接口"
    except Exception as e:
        print(f"[Warn] 获取10年期国债收益率失败，使用配置文件兜底值 {fallback}%: {e}")
    return round(float(fallback), 3), "配置基准锚"


def fetch_dividend_yield(etf_cfg: dict, latest_close: float) -> tuple[float, str]:
    """获取指数最新股息率 TTM (%)，兼容 AKShare 1.20+ 新旧函数名"""
    csindex_code = etf_cfg.get("csindex_code", "").strip()
    if csindex_code:
        try:
            import akshare as ak
            df = None
            for fn_name in ("index_value_csindex", "stock_zh_index_value_csindex"):
                fn = getattr(ak, fn_name, None)
                if fn is None:
                    continue
                try:
                    df = fn(symbol=csindex_code)
                except Exception:
                    continue
                if df is not None and not df.empty:
                    break
            if df is not None and not df.empty:
                for col in ["股息率1", "股息率2", "股息率"]:
                    if col in df.columns:
                        s = pd.to_numeric(df[col], errors="coerce").dropna()
                        if not s.empty:
                            val = float(s.iloc[-1])
                            if 0.5 < val < 15.0:
                                return round(val, 2), f"中证官网({csindex_code})"
        except Exception as e:
            print(f"[Warn] 中证接口拉取 {csindex_code} 股息率失败: {e}")

    for fname in etf_cfg.get("funddb_names", []):
        try:
            import akshare as ak
            if hasattr(ak, "index_value_hist_funddb"):
                df = ak.index_value_hist_funddb(symbol=fname, indicator="股息率")
                if df is not None and not df.empty:
                    val_col = [c for c in df.columns if "股息" in str(c) or c not in ("日期", "date")][-1]
                    s = pd.to_numeric(df[val_col], errors="coerce").dropna()
                    if not s.empty:
                        val = float(s.iloc[-1])
                        if val < 0.2:
                            val *= 100.0
                        if 0.5 < val < 15.0:
                            return round(val, 2), "韭圈儿实时"
        except Exception:
            continue

    anchor_dy = float(etf_cfg.get("anchor_dy_pct", 4.50))
    anchor_px = float(etf_cfg.get("anchor_price", latest_close))
    est_dy = anchor_dy * (anchor_px / latest_close) if latest_close > 0 else anchor_dy
    return round(est_dy, 2), "动态锚点推算"


# ==============================================================================
# 二、独立4维度100分模型 + 高位防追高熔断引擎
# ==============================================================================
def compute_rsi(series: pd.Series, period: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    val = rsi.iloc[-1]
    return round(float(val), 1) if pd.notna(val) else 50.0


def evaluate_etf(etf_cfg: dict, df: pd.DataFrame, bond_10y: float, dy_pct: float,
                 dy_src: str, hist_src: str, cfg: dict) -> dict:
    closes = df["close"]
    latest_close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2]) if len(closes) >= 2 else latest_close
    daily_chg_pct = (latest_close / prev_close - 1.0) * 100.0
    trade_date = df["date"].iloc[-1].strftime("%Y-%m-%d")

    win_ma = min(len(closes), 250)
    ma250 = float(closes.tail(win_ma).mean())
    ma250_dev_pct = (latest_close / ma250 - 1.0) * 100.0

    win_52w = df.tail(min(len(df), 250))
    high_52w = float(win_52w["high"].max())
    low_52w = float(win_52w["low"].min())
    drawdown_52w_pct = (latest_close / high_52w - 1.0) * 100.0
    pos_52w_pct = ((latest_close - low_52w) / (high_52w - low_52w) * 100.0) if high_52w > low_52w else 50.0
    pos_52w_pct = max(0.0, min(100.0, pos_52w_pct))

    idx_21 = max(0, len(closes) - 22)
    ret_21d_pct = (latest_close / float(closes.iloc[idx_21]) - 1.0) * 100.0
    rsi14 = compute_rsi(closes, 14)

    spread_pct = round(dy_pct - bond_10y, 2)
    s40, s34, s26, s16 = etf_cfg["spread_thresholds"]
    if spread_pct >= s40:
        score_val = 40
    elif spread_pct >= s34:
        score_val = 34
    elif spread_pct >= s26:
        score_val = 26
    elif spread_pct >= s16:
        score_val = 16
    else:
        score_val = 5

    if ma250_dev_pct <= -8.0:
        score_ma = 25
    elif ma250_dev_pct <= -3.0:
        score_ma = 20
    elif ma250_dev_pct <= 2.0:
        score_ma = 14
    elif ma250_dev_pct <= 6.0:
        score_ma = 7
    elif ma250_dev_pct <= 10.0:
        score_ma = 3
    else:
        score_ma = 0

    if pos_52w_pct <= 20.0:
        score_52w = 20
    elif pos_52w_pct <= 40.0:
        score_52w = 16
    elif pos_52w_pct <= 60.0:
        score_52w = 11
    elif pos_52w_pct <= 75.0:
        score_52w = 5
    else:
        score_52w = 0

    if rsi14 <= 30.0:
        score_rsi = 15
    elif rsi14 <= 40.0:
        score_rsi = 12
    elif rsi14 <= 55.0:
        score_rsi = 7
    elif rsi14 <= 68.0:
        score_rsi = 3
    else:
        score_rsi = 0

    raw_score = score_val + score_ma + score_52w + score_rsi

    cb_dd = float(cfg.get("circuit_breaker_drawdown_pct", 5.0))
    cb_pos = float(cfg.get("circuit_breaker_pos52w_pct", 80.0))
    cb_triggered = (abs(drawdown_52w_pct) < cb_dd) or (pos_52w_pct >= cb_pos)
    final_score = min(raw_score, 55) if cb_triggered else raw_score

    if final_score >= 85:
        grade, zone_name, badge_cls = "S 级", "罕见黄金坑", "emerald-strong"
        action_10w = "打光波段买2档（100% 满仓吃息）"
    elif final_score >= 75:
        grade, zone_name, badge_cls = "A 级", "高性价比区", "emerald"
        action_10w = "动用波段买1档（建仓 15% 现金）"
    elif final_score >= 65:
        grade, zone_name, badge_cls = "B 级", "舒适击球区", "green"
        action_10w = "★ 触发一次性建 70% 永久底仓"
    elif final_score >= 45:
        grade, zone_name, badge_cls = "C 级", "持有缓冲带", "slate"
        action_10w = "10万继续躺货基511880吃息，底仓不动"
    elif final_score >= 30:
        grade, zone_name, badge_cls = "D 级", "偏贵警戒区", "amber"
        action_10w = "大笔坚决停买；已有波段仓可止盈50%"
    else:
        grade, zone_name, badge_cls = "E 级", "极度过热区", "rose"
        action_10w = "停买；清空波段仓回资金池（留70%底仓）"

    target_core_px = round(high_52w * 0.95, 3)
    target_sw1_px = round(high_52w * 0.90, 3)
    target_sw2_px = round(high_52w * 0.85, 3)

    return {
        "key": etf_cfg["key"],
        "name": etf_cfg["name"],
        "short_name": etf_cfg["short_name"],
        "code": etf_cfg["code"],
        "market": etf_cfg["market"],
        "index_name": etf_cfg["index_name"],
        "ter_pct": etf_cfg["ter_pct"],
        "theme_color": etf_cfg["theme_color"],
        "spread_thresholds": etf_cfg["spread_thresholds"],
        "anchor_dy_pct": dy_pct,
        "anchor_price": round(latest_close, 4),
        "trade_date": trade_date,
        "price": round(latest_close, 3),
        "daily_chg_pct": round(daily_chg_pct, 2),
        "ma250": round(ma250, 3),
        "ma250_dev_pct": round(ma250_dev_pct, 2),
        "high_52w": round(high_52w, 3),
        "low_52w": round(low_52w, 3),
        "drawdown_52w_pct": round(drawdown_52w_pct, 2),
        "pos_52w_pct": round(pos_52w_pct, 1),
        "ret_21d_pct": round(ret_21d_pct, 2),
        "rsi14": rsi14,
        "dy_pct": dy_pct,
        "dy_src": dy_src,
        "hist_src": hist_src,
        "bond_10y": bond_10y,
        "spread_pct": spread_pct,
        "scores": {
            "val": score_val,
            "ma": score_ma,
            "pos52w": score_52w,
            "rsi": score_rsi,
            "raw": raw_score,
            "final": final_score,
        },
        "cb_triggered": cb_triggered,
        "grade": grade,
        "zone_name": zone_name,
        "badge_cls": badge_cls,
        "action_10w": action_10w,
        "targets": {
            "core_70": target_core_px,
            "swing_1": target_sw1_px,
            "swing_2": target_sw2_px,
        },
    }


def compute_monthly_sip_plan(r50: dict, r100: dict, cfg: dict) -> dict:
    budget = float(cfg.get("monthly_sip_budget", 3155))
    comm_rate = float(cfg.get("commission_rate", 0.00005))
    s50 = r50["scores"]["final"]
    s100 = r100["scores"]["final"]
    top_s = max(s50, s100)

    if top_s >= 75:
        mult, mult_txt = 1.5, "1.5倍加码定投（可动用资金池余粮）"
    elif top_s >= 45:
        mult, mult_txt = 1.0, "1.0倍全额正常定投（不断档）"
    else:
        mult, mult_txt = 0.5, "0.5倍减半定投（另50%暂存货基511880）"

    spend_amt = round(budget * mult)

    if s50 >= 65 and s100 >= 65:
        rec_title = "双标的均入击球区：515450 与 159307 各买 50%"
        sh50 = int((spend_amt * 0.5) / r50["price"] // 100) * 100
        sh100 = int((spend_amt * 0.5) / r100["price"] // 100) * 100
        est_cost = round(sh50 * r50["price"] + sh100 * r100["price"], 2)
        order_txt = f"515450 买 {sh50:,} 股 + 159307 买 {sh100:,} 股"
    elif s100 >= s50:
        rec_title = f"优先买入：{r100['name']} ({r100['code']})"
        sh100 = int(spend_amt / r100["price"] // 100) * 100
        est_cost = round(sh100 * r100["price"], 2)
        order_txt = f"{r100['code']} 场内限价买 {sh100:,} 股（约 ¥{est_cost:,.0f}）"
    else:
        rec_title = f"优先买入：{r50['name']} ({r50['code']})"
        sh50 = int(spend_amt / r50["price"] // 100) * 100
        est_cost = round(sh50 * r50["price"], 2)
        order_txt = f"{r50['code']} 场内限价买 {sh50:,} 股（约 ¥{est_cost:,.0f}）"

    est_fee = round(est_cost * comm_rate, 2)
    return {
        "budget": budget,
        "mult": mult,
        "mult_txt": mult_txt,
        "spend_amt": spend_amt,
        "rec_title": rec_title,
        "order_txt": order_txt,
        "est_fee": est_fee,
    }


# ==============================================================================
# 三、专属 Bento 卡片网页渲染器（内置手机端实时行情直连 + 实时重算引擎）
# ==============================================================================
def render_bento_html(results: list[dict], sip: dict, bond_10y: float, bond_src: str, cfg: dict) -> str:
    now_str = beijing_now().strftime("%Y-%m-%d %H:%M")
    lump_sum = float(cfg.get("lump_sum_budget", 100000))
    core_amt = int(lump_sum * float(cfg.get("core_ratio", 0.70)))
    sw_half = int((lump_sum - core_amt) / 2)

    initial_state = {
        "updated_at": now_str,
        "bond_10y": bond_10y,
        "bond_src": bond_src,
        "cfg": {
            "monthly_sip_budget": float(cfg.get("monthly_sip_budget", 3155)),
            "lump_sum_budget": lump_sum,
            "core_ratio": float(cfg.get("core_ratio", 0.70)),
            "commission_rate": float(cfg.get("commission_rate", 0.00005)),
            "circuit_breaker_drawdown_pct": float(cfg.get("circuit_breaker_drawdown_pct", 5.0)),
            "circuit_breaker_pos52w_pct": float(cfg.get("circuit_breaker_pos52w_pct", 80.0)),
        },
        "results": results,
        "sip": sip,
    }
    state_json = json.dumps(initial_state, ensure_ascii=False).replace("</", "<\\/")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="default" />
  <meta name="apple-mobile-web-app-title" content="红利择时看板" />
  <title>红利低波专属实时择时看板 · 515450 & 159307</title>
  <style>
    :root {{
      --bg: #F4F5F7; --card: #FFFFFF; --text: #0F172A; --muted: #64748B;
      --border: #E2E8F0; --radius: 20px; --shadow: 0 4px 20px rgba(15, 23, 42, 0.04);
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5;
      padding: 18px 14px 48px; -webkit-font-smoothing: antialiased;
    }}
    .container {{ max-width: 1020px; margin: 0 auto; }}
    .topbar {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end;
      gap: 10px; margin-bottom: 16px; padding: 2px;
    }}
    .brand-eyebrow {{
      font-size: 11px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase;
      color: #1B4D3E; background: #DCFCE7; display: inline-block; padding: 3px 10px;
      border-radius: 999px; margin-bottom: 6px;
    }}
    h1 {{ font-size: 22px; font-weight: 800; letter-spacing: -0.4px; }}
    .top-actions {{
      display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    }}
    .status-chip {{
      font-size: 12px; font-weight: 600; color: var(--muted); background: var(--card);
      border: 1px solid var(--border); padding: 6px 12px; border-radius: 999px;
      display: inline-flex; align-items: center; gap: 6px;
    }}
    .status-chip.live {{ color: #065F46; background: #ECFDF5; border-color: #A7F3D0; }}
    .status-chip.loading {{ color: #1D4ED8; background: #EFF6FF; border-color: #BFDBFE; }}
    .status-chip.fallback {{ color: #92400E; background: #FFFBEB; border-color: #FDE68A; }}
    .dot {{
      width: 8px; height: 8px; border-radius: 50%; background: #94A3B8; display: inline-block;
    }}
    .status-chip.live .dot {{ background: #10B981; box-shadow: 0 0 0 3px rgba(16,185,129,0.22); }}
    .status-chip.loading .dot {{ background: #3B82F6; animation: pulse 1s infinite; }}
    .status-chip.fallback .dot {{ background: #F59E0B; }}
    @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.35; }} }}

    .btn-pill {{
      font-size: 12px; font-weight: 700; color: #FFFFFF; background: #0F172A;
      border: none; padding: 6px 13px; border-radius: 999px; cursor: pointer;
      display: inline-flex; align-items: center; gap: 4px; text-decoration: none;
    }}
    .btn-pill:active {{ opacity: 0.8; transform: scale(0.98); }}
    .btn-pill.secondary {{ background: #FFFFFF; color: #1E293B; border: 1px solid var(--border); }}
    .btn-pill:disabled {{ opacity: 0.55; cursor: not-allowed; }}

    .sip-banner {{
      background: linear-gradient(135deg, #0F172A 0%, #1E293B 100%);
      color: #FFFFFF; border-radius: var(--radius); padding: 18px 20px;
      margin-bottom: 22px; box-shadow: 0 10px 28px rgba(15,23,42,0.12);
      display: grid; grid-template-columns: 1.3fr 1fr; gap: 16px; align-items: center;
    }}
    .sip-tag {{ font-size: 11px; font-weight: 600; color: #93C5FD; letter-spacing: 0.5px; margin-bottom: 5px; }}
    .sip-title {{ font-size: 19px; font-weight: 800; margin-bottom: 5px; color: #86EFAC; }}
    .sip-desc {{ font-size: 12.5px; color: #CBD5E1; }}
    .sip-right {{
      background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.12);
      border-radius: 14px; padding: 13px 15px;
    }}
    .sip-order {{ font-size: 15px; font-weight: 700; color: #FFFFFF; margin-bottom: 4px; }}
    .sip-fee {{ font-size: 12px; color: #94A3B8; }}

    .etf-section {{ margin-bottom: 26px; }}
    .section-header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 6px; margin-bottom: 10px; padding: 0 2px;
    }}
    .title-group {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .title-group h2 {{ font-size: 17px; font-weight: 700; }}
    .code-pill {{ color: #FFF; font-size: 12px; font-weight: 700; padding: 3px 9px; border-radius: 8px; font-variant-numeric: tabular-nums; }}
    .fee-pill {{ font-size: 11px; font-weight: 600; color: #475569; background: #E2E8F0; padding: 2px 8px; border-radius: 999px; }}
    .meta-text {{ font-size: 12px; color: var(--muted); }}
    .cb-alert {{
      background: #FEF2F2; border: 1px solid #FECACA; color: #991B1B;
      border-radius: 14px; padding: 10px 14px; font-size: 12.5px; margin-bottom: 12px;
      display: flex; align-items: flex-start; gap: 8px;
    }}

    .bento-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 16px; box-shadow: var(--shadow);
    }}
    .hero-score, .price-card {{ grid-column: span 2; display: flex; flex-direction: column; justify-content: space-between; }}
    .dim-card {{ grid-column: span 1; }}
    .card-label {{ font-size: 12px; font-weight: 600; color: var(--muted); }}
    .score-row {{ display: flex; align-items: baseline; gap: 14px; margin: 8px 0 12px; }}
    .score-num {{ font-size: 46px; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }}
    .score-badges {{ display: flex; flex-direction: column; gap: 4px; }}
    .grade-pill {{ font-size: 13px; font-weight: 700; padding: 4px 10px; border-radius: 999px; display: inline-block; }}
    .raw-note {{ font-size: 11px; color: var(--muted); }}

    .tone-emerald-strong {{ background: #ECFDF5; border-color: #6EE7B7; }}
    .tone-emerald-strong .score-num, .tone-emerald-strong .grade-pill {{ color: #065F46; }}
    .tone-emerald-strong .grade-pill {{ background: #A7F3D0; }}
    .tone-emerald {{ background: #F0FDF4; border-color: #86EFAC; }}
    .tone-emerald .score-num, .tone-emerald .grade-pill {{ color: #166534; }}
    .tone-emerald .grade-pill {{ background: #BBF7D0; }}
    .tone-green {{ background: #F7FEE7; border-color: #BEF264; }}
    .tone-green .score-num, .tone-green .grade-pill {{ color: #3F6212; }}
    .tone-green .grade-pill {{ background: #D9F99D; }}
    .tone-slate {{ background: #F8FAFC; border-color: #CBD5E1; }}
    .tone-slate .score-num, .tone-slate .grade-pill {{ color: #334155; }}
    .tone-slate .grade-pill {{ background: #E2E8F0; }}
    .tone-amber {{ background: #FFFBEB; border-color: #FCD34D; }}
    .tone-amber .score-num, .tone-amber .grade-pill {{ color: #92400E; }}
    .tone-amber .grade-pill {{ background: #FDE68A; }}
    .tone-rose {{ background: #FFF1F2; border-color: #FDA4AF; }}
    .tone-rose .score-num, .tone-rose .grade-pill {{ color: #9F1239; }}
    .tone-rose .grade-pill {{ background: #FECDD3; }}

    .action-box {{ background: rgba(255,255,255,0.78); border-radius: 12px; padding: 10px 12px; border: 1px solid rgba(15,23,42,0.06); }}
    .action-lbl {{ font-size: 11px; color: var(--muted); }}
    .action-val {{ font-size: 13.5px; font-weight: 700; color: var(--text); margin-top: 2px; }}

    .price-row {{ display: flex; align-items: baseline; gap: 10px; margin: 8px 0 12px; }}
    .price-main {{ font-size: 34px; font-weight: 800; font-variant-numeric: tabular-nums; }}
    .chg-tag {{ font-size: 13px; font-weight: 700; padding: 3px 9px; border-radius: 8px; }}
    .chg-tag.up {{ background: #FEE2E2; color: #DC2626; }}
    .chg-tag.down {{ background: #DCFCE7; color: #16A34A; }}

    .sub-metrics {{
      display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px;
      padding: 10px 0; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
    }}
    .sub-metrics div {{ display: flex; flex-direction: column; }}
    .sub-metrics span {{ font-size: 11px; color: var(--muted); }}
    .sub-metrics strong {{ font-size: 14px; font-variant-numeric: tabular-nums; }}
    .targets-strip {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; font-size: 12px; color: #475569; }}
    .targets-strip b {{ color: #0F172A; }}

    .dim-top {{ display: flex; justify-content: space-between; align-items: center; gap: 4px; }}
    .dim-score {{ font-size: 11.5px; font-weight: 700; color: #334155; background: #F1F5F9; padding: 2px 7px; border-radius: 6px; white-space: nowrap; }}
    .dim-big {{ font-size: 22px; font-weight: 800; margin: 8px 0 4px; font-variant-numeric: tabular-nums; }}
    .dim-sub {{ font-size: 11px; color: var(--muted); min-height: 30px; }}
    .bar-track {{ height: 6px; background: #E2E8F0; border-radius: 999px; overflow: hidden; margin-top: 8px; }}
    .bar-fill {{ height: 100%; border-radius: 999px; transition: width 0.35s ease; }}

    .rules-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 16px 18px; box-shadow: var(--shadow); font-size: 13px; color: #334155;
    }}
    .rules-card h3 {{ font-size: 15px; margin-bottom: 10px; color: var(--text); }}
    .rules-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }}
    .rule-item {{ background: #F8FAFC; border-radius: 12px; padding: 12px; border: 1px solid #E2E8F0; }}
    .rule-item strong {{ display: block; margin-bottom: 4px; color: #0F172A; }}
    .footer-note {{ text-align: center; font-size: 11.5px; color: var(--muted); margin-top: 18px; }}

    @media (max-width: 820px) {{
      .sip-banner {{ grid-template-columns: 1fr; }}
      .bento-grid {{ grid-template-columns: repeat(2, 1fr); }}
      .hero-score, .price-card {{ grid-column: span 2; }}
      .dim-card {{ grid-column: span 1; }}
      .rules-grid {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="topbar">
      <div>
        <div class="brand-eyebrow">DIVIDEND PULSE · 实时直连版</div>
        <h1>红利低波双标的择时看板</h1>
      </div>
      <div class="top-actions">
        <div id="status-chip" class="status-chip loading">
          <span class="dot"></span>
          <span id="status-text">正在连接实时行情...</span>
        </div>
        <button id="refresh-btn" class="btn-pill" onclick="refreshLiveMarket(true)">↻ 实时刷新</button>
        <a class="btn-pill secondary" href="./salary.html">💰 发薪定投助手</a>
      </div>
    </header>

    <div id="sip-root"></div>
    <div id="etf-root"></div>

    <section class="rules-card">
      <h3>📌 个人执行纪律速查（¥{int(lump_sum):,} 存量 + 月定投）</h3>
      <div class="rules-grid">
        <div class="rule-item">
          <strong>1. 70% 一次性永久底仓 (¥{core_amt:,})</strong>
          评分 ≥ 65 分且未触发高位熔断（距52周高点回撤 ≥5%）时一次性买入；买完锁死只吃息，任何高点都不卖。
        </div>
        <div class="rule-item">
          <strong>2. 30% 现金波段池 (¥{sw_half:,} × 2档)</strong>
          平时停放场内货基 511880 吃息；评分 ≥75 分买1档、≥85 分买2档；冲高 ≤35 分止盈一半波段、<25 分清空波段回资金池。
        </div>
        <div class="rule-item">
          <strong>3. 随时点开看实时分 + 周五微信周报</strong>
          每次在手机点开即直连最新前复权行情重算总分；后台工作日收盘同步国债与股息率锚，每周五 15:35 自动发送 QQ 邮箱周报。
        </div>
      </div>
    </section>

    <div id="footer-meta" class="footer-note">
      10Y国债基准：{bond_10y:.2f}% ({bond_src}) · 个人量化观察工具，不构成任何投资建议
    </div>
  </div>

  <script>
    const INITIAL_STATE = {state_json};

    function fmtSign(v, suffix = "%") {{
      const n = Number(v || 0);
      return (n > 0 ? "+" : "") + n.toFixed(2) + suffix;
    }}

    function fmtNum(v) {{
      return Number(v || 0).toLocaleString("zh-CN");
    }}

    function pad2(n) {{
      return String(n).padStart(2, "0");
    }}

    function nowClockStr() {{
      const d = new Date();
      return `${{d.getFullYear()}}-${{pad2(d.getMonth() + 1)}}-${{pad2(d.getDate())}} ${{pad2(d.getHours())}}:${{pad2(d.getMinutes())}}:${{pad2(d.getSeconds())}}`;
    }}

    function computeRsiJS(closes, period = 14) {{
      if (!closes || closes.length <= period) return 50.0;
      const alpha = 1.0 / period;
      let avgGain = null;
      let avgLoss = null;
      for (let i = 1; i < closes.length; i++) {{
        const diff = closes[i] - closes[i - 1];
        const gain = diff > 0 ? diff : 0;
        const loss = diff < 0 ? -diff : 0;
        if (avgGain === null) {{
          avgGain = gain;
          avgLoss = loss;
        }} else {{
          avgGain = (1 - alpha) * avgGain + alpha * gain;
          avgLoss = (1 - alpha) * avgLoss + alpha * loss;
        }}
      }}
      if (avgLoss === null || avgLoss === 0) return avgGain > 0 ? 100.0 : 50.0;
      const rs = avgGain / avgLoss;
      return Math.round((100.0 - 100.0 / (1.0 + rs)) * 10) / 10;
    }}

    function evaluateEtfJS(baseItem, bars, liveQuote, bond10y, cfg, histSrc) {{
      // Merge live intraday quote into QFQ daily bars if newer/same day
      const merged = bars.map(b => ({{ ...b }}));
      if (liveQuote && liveQuote.price > 0) {{
        const qDate = liveQuote.date;
        const last = merged[merged.length - 1];
        if (qDate && last && qDate === last.date) {{
          last.close = liveQuote.price;
          if (liveQuote.high > 0) last.high = Math.max(last.high, liveQuote.high, liveQuote.price);
          if (liveQuote.low > 0) last.low = Math.min(last.low, liveQuote.low, liveQuote.price);
        }} else if (qDate && last && qDate > last.date) {{
          merged.push({{
            date: qDate,
            open: liveQuote.open > 0 ? liveQuote.open : liveQuote.price,
            close: liveQuote.price,
            high: liveQuote.high > 0 ? Math.max(liveQuote.high, liveQuote.price) : liveQuote.price,
            low: liveQuote.low > 0 ? Math.min(liveQuote.low, liveQuote.price) : liveQuote.price,
          }});
        }}
      }}

      const closes = merged.map(b => b.close);
      const n = closes.length;
      const latestClose = closes[n - 1];
      const prevClose = (liveQuote && liveQuote.prevClose > 0) ? liveQuote.prevClose : (n >= 2 ? closes[n - 2] : latestClose);
      const dailyChgPct = (liveQuote && typeof liveQuote.chgPct === "number" && !Number.isNaN(liveQuote.chgPct))
        ? liveQuote.chgPct
        : ((latestClose / prevClose - 1.0) * 100.0);
      const tradeDate = (liveQuote && liveQuote.timeText) ? liveQuote.timeText : merged[n - 1].date;

      const winMa = Math.min(n, 250);
      const maSlice = closes.slice(n - winMa);
      const ma250 = maSlice.reduce((a, b) => a + b, 0) / winMa;
      const ma250DevPct = (latestClose / ma250 - 1.0) * 100.0;

      const win52 = merged.slice(n - winMa);
      let high52w = -Infinity, low52w = Infinity;
      for (const b of win52) {{
        if (b.high > high52w) high52w = b.high;
        if (b.low < low52w) low52w = b.low;
      }}
      high52w = Math.max(high52w, latestClose);
      low52w = Math.min(low52w, latestClose);

      const drawdown52wPct = (latestClose / high52w - 1.0) * 100.0;
      let pos52wPct = high52w > low52w ? ((latestClose - low52w) / (high52w - low52w) * 100.0) : 50.0;
      pos52wPct = Math.max(0, Math.min(100, pos52wPct));

      const idx21 = Math.max(0, n - 22);
      const ret21dPct = (latestClose / closes[idx21] - 1.0) * 100.0;
      const rsi14 = computeRsiJS(closes, 14);

      // Dynamic dividend yield scaled inversely with real-time price from baseline anchor
      const anchorDy = Number(baseItem.anchor_dy_pct || baseItem.dy_pct || 4.5);
      const anchorPx = Number(baseItem.anchor_price || baseItem.price || latestClose);
      const dyPct = Math.round((anchorDy * (anchorPx / latestClose)) * 100) / 100;
      const spreadPct = Math.round((dyPct - bond10y) * 100) / 100;

      const [s40, s34, s26, s16] = baseItem.spread_thresholds;
      const scoreVal = spreadPct >= s40 ? 40 : (spreadPct >= s34 ? 34 : (spreadPct >= s26 ? 26 : (spreadPct >= s16 ? 16 : 5)));
      const scoreMa = ma250DevPct <= -8 ? 25 : (ma250DevPct <= -3 ? 20 : (ma250DevPct <= 2 ? 14 : (ma250DevPct <= 6 ? 7 : (ma250DevPct <= 10 ? 3 : 0))));
      const score52w = pos52wPct <= 20 ? 20 : (pos52wPct <= 40 ? 16 : (pos52wPct <= 60 ? 11 : (pos52wPct <= 75 ? 5 : 0)));
      const scoreRsi = rsi14 <= 30 ? 15 : (rsi14 <= 40 ? 12 : (rsi14 <= 55 ? 7 : (rsi14 <= 68 ? 3 : 0)));

      const rawScore = scoreVal + scoreMa + score52w + scoreRsi;
      const cbDd = Number(cfg.circuit_breaker_drawdown_pct || 5.0);
      const cbPos = Number(cfg.circuit_breaker_pos52w_pct || 80.0);
      const cbTriggered = (Math.abs(drawdown52wPct) < cbDd) || (pos52wPct >= cbPos);
      const finalScore = cbTriggered ? Math.min(rawScore, 55) : rawScore;

      let grade, zoneName, badgeCls, action10w;
      if (finalScore >= 85) {{
        grade = "S 级"; zoneName = "罕见黄金坑"; badgeCls = "emerald-strong";
        action10w = "打光波段买2档（100% 满仓吃息）";
      }} else if (finalScore >= 75) {{
        grade = "A 级"; zoneName = "高性价比区"; badgeCls = "emerald";
        action10w = "动用波段买1档（建仓 15% 现金）";
      }} else if (finalScore >= 65) {{
        grade = "B 级"; zoneName = "舒适击球区"; badgeCls = "green";
        action10w = "★ 触发一次性建 70% 永久底仓";
      }} else if (finalScore >= 45) {{
        grade = "C 级"; zoneName = "持有缓冲带"; badgeCls = "slate";
        action10w = "10万继续躺货基511880吃息，底仓不动";
      }} else if (finalScore >= 30) {{
        grade = "D 级"; zoneName = "偏贵警戒区"; badgeCls = "amber";
        action10w = "大笔坚决停买；已有波段仓可止盈50%";
      }} else {{
        grade = "E 级"; zoneName = "极度过热区"; badgeCls = "rose";
        action10w = "停买；清空波段仓回资金池（留70%底仓）";
      }}

      return {{
        ...baseItem,
        trade_date: tradeDate,
        price: Math.round(latestClose * 1000) / 1000,
        daily_chg_pct: Math.round(dailyChgPct * 100) / 100,
        ma250: Math.round(ma250 * 1000) / 1000,
        ma250_dev_pct: Math.round(ma250DevPct * 100) / 100,
        high_52w: Math.round(high52w * 1000) / 1000,
        low_52w: Math.round(low52w * 1000) / 1000,
        drawdown_52w_pct: Math.round(drawdown52wPct * 100) / 100,
        pos_52w_pct: Math.round(pos52wPct * 10) / 10,
        ret_21d_pct: Math.round(ret21dPct * 100) / 100,
        rsi14: rsi14,
        dy_pct: dyPct,
        dy_src: "随现价实时推算",
        hist_src: histSrc,
        bond_10y: bond10y,
        spread_pct: spreadPct,
        scores: {{
          val: scoreVal, ma: scoreMa, pos52w: score52w, rsi: scoreRsi, raw: rawScore, final: finalScore
        }},
        cb_triggered: cbTriggered,
        grade: grade,
        zone_name: zoneName,
        badge_cls: badgeCls,
        action_10w: action10w,
        targets: {{
          core_70: Math.round(high52w * 0.95 * 1000) / 1000,
          swing_1: Math.round(high52w * 0.90 * 1000) / 1000,
          swing_2: Math.round(high52w * 0.85 * 1000) / 1000,
        }}
      }};
    }}

    function computeSipJS(r50, r100, cfg) {{
      const budget = Number(cfg.monthly_sip_budget || 3155);
      const commRate = Number(cfg.commission_rate || 0.00005);
      const s50 = r50.scores.final;
      const s100 = r100.scores.final;
      const topS = Math.max(s50, s100);

      let mult, multTxt;
      if (topS >= 75) {{ mult = 1.5; multTxt = "1.5倍加码定投（可动用资金池余粮）"; }}
      else if (topS >= 45) {{ mult = 1.0; multTxt = "1.0倍全额正常定投（不断档）"; }}
      else {{ mult = 0.5; multTxt = "0.5倍减半定投（另50%暂存货基511880）"; }}

      const spendAmt = Math.round(budget * mult);
      let recTitle, orderTxt, estCost;
      if (s50 >= 65 && s100 >= 65) {{
        recTitle = "双标的均入击球区：515450 与 159307 各买 50%";
        const sh50 = Math.floor((spendAmt * 0.5) / r50.price / 100) * 100;
        const sh100 = Math.floor((spendAmt * 0.5) / r100.price / 100) * 100;
        estCost = Math.round((sh50 * r50.price + sh100 * r100.price) * 100) / 100;
        orderTxt = `515450 买 ${{fmtNum(sh50)}} 股 + 159307 买 ${{fmtNum(sh100)}} 股`;
      }} else if (s100 >= s50) {{
        recTitle = `优先买入：${{r100.name}} (${{r100.code}})`;
        const sh100 = Math.floor(spendAmt / r100.price / 100) * 100;
        estCost = Math.round(sh100 * r100.price * 100) / 100;
        orderTxt = `${{r100.code}} 场内限价买 ${{fmtNum(sh100)}} 股（约 ¥${{fmtNum(Math.round(estCost))}}）`;
      }} else {{
        recTitle = `优先买入：${{r50.name}} (${{r50.code}})`;
        const sh50 = Math.floor(spendAmt / r50.price / 100) * 100;
        estCost = Math.round(sh50 * r50.price * 100) / 100;
        orderTxt = `${{r50.code}} 场内限价买 ${{fmtNum(sh50)}} 股（约 ¥${{fmtNum(Math.round(estCost))}}）`;
      }}
      const estFee = Math.round(estCost * commRate * 100) / 100;
      return {{ budget, mult, mult_txt: multTxt, spend_amt: spendAmt, rec_title: recTitle, order_txt: orderTxt, est_fee: estFee }};
    }}

    function renderAll(results, sip) {{
      document.getElementById("sip-root").innerHTML = `
        <div class="sip-banner">
          <div>
            <div class="sip-tag">每月发薪日定投 · 双标的比高分自动推荐 (预算 ¥${{fmtNum(sip.budget)}}/月)</div>
            <div class="sip-title">${{sip.rec_title}}</div>
            <div class="sip-desc">定投力度：${{sip.mult_txt}} · 建议发薪日 10:30–14:45 盘中场内下单</div>
          </div>
          <div class="sip-right">
            <div class="sip-order">${{sip.order_txt}}</div>
            <div class="sip-fee">场内万0.5免5估算佣金：约 ¥${{Number(sip.est_fee).toFixed(2)}}（ETF免印花税）</div>
          </div>
        </div>
      `;

      document.getElementById("etf-root").innerHTML = results.map(r => {{
        const s = r.scores;
        const chgCls = r.daily_chg_pct >= 0 ? "up" : "down";
        const cbBanner = r.cb_triggered ? `
          <div class="cb-alert">
            <span class="cb-icon">🛡️</span>
            <span><strong>高位防追高熔断生效：</strong>原始分 ${{s.raw}} 分已压顶至 ${{s.final}} 分（距52周高点仅 ${{r.drawdown_52w_pct.toFixed(2)}}%，52周分位 ${{r.pos_52w_pct.toFixed(1)}}%），严禁追高一次性建底仓！</span>
          </div>
        ` : "";
        return `
          <section class="etf-section">
            <div class="section-header">
              <div class="title-group">
                <span class="code-pill" style="background:${{r.theme_color}}">${{r.code}}</span>
                <h2>${{r.name}}</h2>
                <span class="fee-pill">年运作费 ${{Number(r.ter_pct).toFixed(2)}}%</span>
              </div>
              <div class="meta-text">基准：${{r.index_name}} · 行情时间 ${{r.trade_date}}</div>
            </div>
            ${{cbBanner}}
            <div class="bento-grid">
              <div class="card hero-score tone-${{r.badge_cls}}">
                <div class="card-label">4维度独立综合评分 (满分100)</div>
                <div class="score-row">
                  <div class="score-num">${{s.final}}</div>
                  <div class="score-badges">
                    <span class="grade-pill">${{r.grade}} · ${{r.zone_name}}</span>
                    <span class="raw-note">原始分 ${{s.raw}} 分</span>
                  </div>
                </div>
                <div class="action-box">
                  <div class="action-lbl">10万存量策略指令</div>
                  <div class="action-val">${{r.action_10w}}</div>
                </div>
              </div>

              <div class="card price-card">
                <div class="card-label">前复权实时价 · ${{r.hist_src}}</div>
                <div class="price-row">
                  <span class="price-main">${{Number(r.price).toFixed(3)}}</span>
                  <span class="chg-tag ${{chgCls}}">${{fmtSign(r.daily_chg_pct)}}</span>
                </div>
                <div class="sub-metrics">
                  <div><span>52周高点</span><strong>${{Number(r.high_52w).toFixed(3)}}</strong></div>
                  <div><span>距高点回撤</span><strong>${{Number(r.drawdown_52w_pct).toFixed(2)}}%</strong></div>
                  <div><span>近21日涨跌</span><strong>${{fmtSign(r.ret_21d_pct)}}</strong></div>
                </div>
                <div class="targets-strip">
                  <span>🎯 参考买点：底仓≤<b>${{Number(r.targets.core_70).toFixed(3)}}</b></span>
                  <span>波段1≤<b>${{Number(r.targets.swing_1).toFixed(3)}}</b></span>
                  <span>波段2≤<b>${{Number(r.targets.swing_2).toFixed(3)}}</b></span>
                </div>
              </div>

              <div class="card dim-card">
                <div class="dim-top">
                  <span class="card-label">① 价值锚 · 股债利差</span>
                  <span class="dim-score">${{s.val}} / 40分</span>
                </div>
                <div class="dim-big">+${{Number(r.spread_pct).toFixed(2)}}%</div>
                <div class="dim-sub">股息率 ${{Number(r.dy_pct).toFixed(2)}}% (${{r.dy_src}}) − 国债 ${{Number(r.bond_10y).toFixed(2)}}%</div>
                <div class="bar-track"><div class="bar-fill" style="width:${{Math.round(s.val/40*100)}}%;background:${{r.theme_color}}"></div></div>
              </div>

              <div class="card dim-card">
                <div class="dim-top">
                  <span class="card-label">② 趋势锚 · 年线偏离</span>
                  <span class="dim-score">${{s.ma}} / 25分</span>
                </div>
                <div class="dim-big">${{fmtSign(r.ma250_dev_pct)}}</div>
                <div class="dim-sub">前复权 MA250 年线：${{Number(r.ma250).toFixed(3)}}（负值越深越便宜）</div>
                <div class="bar-track"><div class="bar-fill" style="width:${{Math.round(s.ma/25*100)}}%;background:${{r.theme_color}}"></div></div>
              </div>

              <div class="card dim-card">
                <div class="dim-top">
                  <span class="card-label">③ 防追高 · 52周位置</span>
                  <span class="dim-score">${{s.pos52w}} / 20分</span>
                </div>
                <div class="dim-big">${{Number(r.pos_52w_pct).toFixed(1)}}%</div>
                <div class="dim-sub">年内区间 ${{Number(r.low_52w).toFixed(3)}} ~ ${{Number(r.high_52w).toFixed(3)}}（≥80%触发熔断）</div>
                <div class="bar-track"><div class="bar-fill" style="width:${{Math.min(100, Math.round(r.pos_52w_pct))}}%;background:${{r.pos_52w_pct>=80 ? "#DC2626" : "#059669"}}"></div></div>
              </div>

              <div class="card dim-card">
                <div class="dim-top">
                  <span class="card-label">④ 情绪锚 · RSI(14)</span>
                  <span class="dim-score">${{s.rsi}} / 15分</span>
                </div>
                <div class="dim-big">${{Number(r.rsi14).toFixed(1)}}</div>
                <div class="dim-sub">≤30 极度超卖(15分) · ≥68 短期过热(0分)</div>
                <div class="bar-track"><div class="bar-fill" style="width:${{Math.min(100, Math.round(r.rsi14))}}%;background:${{r.rsi14>=68 ? "#DC2626" : "#2563EB"}}"></div></div>
              </div>
            </div>
          </section>
        `;
      }}).join("");
    }}

    // =========================================================================
    // 浏览器直连实时抓数层（零跨域 JSONP：主源腾讯前复权 + 备源东财前复权）
    // =========================================================================
    function loadScript(url, charset = "utf-8", timeoutMs = 8000) {{
      return new Promise((resolve, reject) => {{
        const s = document.createElement("script");
        let done = false;
        const timer = setTimeout(() => {{
          if (!done) {{
            done = true;
            s.remove();
            reject(new Error("timeout"));
          }}
        }}, timeoutMs);
        s.charset = charset;
        s.src = url;
        s.onload = () => {{
          if (!done) {{
            done = true;
            clearTimeout(timer);
            s.remove();
            resolve();
          }}
        }};
        s.onerror = () => {{
          if (!done) {{
            done = true;
            clearTimeout(timer);
            s.remove();
            reject(new Error("load_error"));
          }}
        }};
        document.head.appendChild(s);
      }});
    }}

    function parseTencentQtTime(raw) {{
      if (!raw || raw.length < 8) return {{ date: "", timeText: "" }};
      const y = raw.slice(0, 4), m = raw.slice(4, 6), d = raw.slice(6, 8);
      const date = `${{y}}-${{m}}-${{d}}`;
      if (raw.length >= 14) {{
        return {{ date, timeText: `${{date}} ${{raw.slice(8,10)}}:${{raw.slice(10,12)}}` }};
      }}
      return {{ date, timeText: date }};
    }}

    async function fetchTencentQfq(item) {{
      const symbol = `${{item.market}}${{item.code}}`;
      const varName = `dp_qfq_${{symbol}}_${{Date.now()}}_${{Math.floor(Math.random()*1000)}}`;
      const klineUrl = `https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?_var=${{varName}}&param=${{symbol}},day,,,300,qfq`;
      const qtUrl = `https://qt.gtimg.cn/q=${{symbol}}&r=${{Date.now()}}`;

      await Promise.all([
        loadScript(klineUrl, "utf-8", 8000),
        loadScript(qtUrl, "gbk", 6000).catch(() => null),
      ]);

      const payload = window[varName];
      try {{ delete window[varName]; }} catch (e) {{}}
      if (!payload || !payload.data || !payload.data[symbol]) {{
        throw new Error("tencent_empty");
      }}

      const node = payload.data[symbol];
      const rawRows = node.qfqday || node.day || [];
      if (rawRows.length < 60) throw new Error("tencent_short");

      const bars = rawRows.map(r => ({{
        date: String(r[0]),
        open: parseFloat(r[1]),
        close: parseFloat(r[2]),
        high: parseFloat(r[3]),
        low: parseFloat(r[4]),
      }})).filter(b => !Number.isNaN(b.close));

      // Extract real-time tick from qt.gtimg.cn (or fallback to node.qt)
      let liveQuote = null;
      const qtRawStr = window[`v_${{symbol}}`];
      if (typeof qtRawStr === "string" && qtRawStr.includes("~")) {{
        const p = qtRawStr.split("~");
        const px = parseFloat(p[3]);
        const prev = parseFloat(p[4]);
        const op = parseFloat(p[5]);
        const chg = parseFloat(p[32]);
        const hi = parseFloat(p[33]);
        const lo = parseFloat(p[34]);
        const tm = parseTencentQtTime(p[30]);
        if (px > 0) {{
          liveQuote = {{ price: px, prevClose: prev, open: op, chgPct: chg, high: hi, low: lo, date: tm.date, timeText: tm.timeText }};
        }}
      }} else if (node.qt && Array.isArray(node.qt[symbol])) {{
        const p = node.qt[symbol];
        const px = parseFloat(p[3]);
        const prev = parseFloat(p[4]);
        const op = parseFloat(p[5]);
        const chg = parseFloat(p[32]);
        const hi = parseFloat(p[33]);
        const lo = parseFloat(p[34]);
        const tm = parseTencentQtTime(String(p[30] || ""));
        if (px > 0) {{
          liveQuote = {{ price: px, prevClose: prev, open: op, chgPct: chg, high: hi, low: lo, date: tm.date, timeText: tm.timeText }};
        }}
      }}

      return {{ bars, liveQuote, histSrc: "腾讯实时前复权" }};
    }}

    function fetchEastmoneyQfq(item) {{
      return new Promise((resolve, reject) => {{
        const secid = (item.market === "sh" ? "1." : "0.") + item.code;
        const cbName = `dp_em_${{item.code}}_${{Date.now()}}_${{Math.floor(Math.random()*1000)}}`;
        const url = `https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=${{secid}}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56&klt=101&fqt=1&lmt=300&end=20500101&cb=${{cbName}}`;
        let settled = false;
        const timer = setTimeout(() => {{
          if (!settled) {{
            settled = true;
            try {{ delete window[cbName]; }} catch (e) {{}}
            reject(new Error("em_timeout"));
          }}
        }}, 8000);

        window[cbName] = (res) => {{
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          try {{ delete window[cbName]; }} catch (e) {{}}
          const lines = res && res.data && res.data.klines ? res.data.klines : [];
          if (lines.length < 60) return reject(new Error("em_short"));
          const bars = lines.map(line => {{
            const parts = line.split(",");
            return {{
              date: parts[0],
              open: parseFloat(parts[1]),
              close: parseFloat(parts[2]),
              high: parseFloat(parts[3]),
              low: parseFloat(parts[4]),
            }};
          }}).filter(b => !Number.isNaN(b.close));
          resolve({{ bars, liveQuote: null, histSrc: "东财实时前复权" }});
        }};

        loadScript(url, "utf-8", 8000).catch(err => {{
          if (!settled) {{
            settled = true;
            clearTimeout(timer);
            try {{ delete window[cbName]; }} catch (e) {{}}
            reject(err);
          }}
        }});
      }});
    }}

    async function fetchLiveForItem(item) {{
      try {{
        return await fetchTencentQfq(item);
      }} catch (e1) {{
        return await fetchEastmoneyQfq(item);
      }}
    }}

    async function refreshLiveMarket(isManual = false) {{
      const chip = document.getElementById("status-chip");
      const text = document.getElementById("status-text");
      const btn = document.getElementById("refresh-btn");
      chip.className = "status-chip loading";
      text.textContent = isManual ? "正在重新拉取实时行情..." : "正在直连最新实时行情...";
      btn.disabled = true;

      try {{
        const fetched = await Promise.all(
          INITIAL_STATE.results.map(item => fetchLiveForItem(item))
        );
        const liveResults = INITIAL_STATE.results.map((item, idx) =>
          evaluateEtfJS(item, fetched[idx].bars, fetched[idx].liveQuote, INITIAL_STATE.bond_10y, INITIAL_STATE.cfg, fetched[idx].histSrc)
        );
        const liveSip = computeSipJS(liveResults[0], liveResults[1], INITIAL_STATE.cfg);
        renderAll(liveResults, liveSip);

        chip.className = "status-chip live";
        text.textContent = `实时行情已刷新 · ${{nowClockStr()}}`;
      }} catch (err) {{
        chip.className = "status-chip fallback";
        text.textContent = `离线快照 (${{INITIAL_STATE.updated_at}}) · 点右侧重试`;
      }} finally {{
        btn.disabled = false;
      }}
    }}

    // 1. 先秒出云端基准快照（绝不白屏）
    renderAll(INITIAL_STATE.results, INITIAL_STATE.sip);
    // 2. 打开页面立刻自动触发手机端实时直连算分
    refreshLiveMarket(false);
  </script>
</body>
</html>
"""
    return html


# ==============================================================================
# 四、QQ 邮箱自动发信（仅周五或手动触发时发信，避免周一至周四打扰）
# ==============================================================================
def build_email_html(results: list[dict], sip: dict, bond_10y: float, dash_url: str) -> str:
    now_str = beijing_now().strftime("%Y-%m-%d %H:%M")

    def etf_block(r: dict) -> str:
        s = r["scores"]
        cb_tag = ' <span style="background:#FEE2E2;color:#B91C1C;padding:2px 6px;border-radius:4px;font-size:12px;">🛡️高位熔断</span>' if r["cb_triggered"] else ""
        score_color = "#059669" if s["final"] >= 65 else ("#D97706" if s["final"] >= 30 else "#DC2626")
        return f"""
        <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:12px;padding:14px 16px;margin-bottom:12px;">
          <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:6px;">
            {r['name']} ({r['code']}){cb_tag}
          </div>
          <div style="font-size:24px;font-weight:800;color:{score_color};margin-bottom:6px;">
            {s['final']} 分 <span style="font-size:13px;font-weight:600;color:#475569;">({r['grade']} · {r['zone_name']})</span>
          </div>
          <div style="font-size:13px;color:#334155;line-height:1.7;">
            现价：<b>{r['price']:.3f}</b>（距52周高点 {r['drawdown_52w_pct']:.2f}% ｜ 52周分位 {r['pos_52w_pct']:.1f}%）<br/>
            股息率：{r['dy_pct']:.2f}% ｜ 股债利差：+{r['spread_pct']:.2f}% ｜ 年线偏离：{r['ma250_dev_pct']:+.2f}% ｜ RSI：{r['rsi14']:.1f}<br/>
            🎯 参考买点：底仓≤<b>{r['targets']['core_70']:.3f}</b> ｜ 波段1≤<b>{r['targets']['swing_1']:.3f}</b> ｜ 波段2≤<b>{r['targets']['swing_2']:.3f}</b><br/>
            📌 <b>10万存量指令：</b><span style="color:#0F172A;">{r['action_10w']}</span>
          </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<body style="margin:0;padding:16px;background:#F4F5F7;font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:600px;margin:0 auto;">
    <div style="background:#0F172A;color:#FFFFFF;border-radius:14px;padding:16px 18px;margin-bottom:14px;">
      <div style="font-size:12px;color:#93C5FD;">红利低波专属择时周报 · {now_str}</div>
      <div style="font-size:18px;font-weight:800;margin-top:4px;color:#86EFAC;">{sip['rec_title']}</div>
      <div style="font-size:13px;color:#E2E8F0;margin-top:6px;">
        发薪日定投：{sip['order_txt']}<br/>
        定投力度：{sip['mult_txt']}（10Y国债 {bond_10y:.2f}%）
      </div>
    </div>

    {etf_block(results[0])}
    {etf_block(results[1])}

    <div style="text-align:center;margin-top:18px;">
      <a href="{dash_url}" style="display:inline-block;background:#1F3864;color:#FFFFFF;text-decoration:none;font-size:14px;font-weight:700;padding:11px 24px;border-radius:10px;">
        👉 点击打开实时 Bento 卡片看板
      </a>
    </div>
    <div style="text-align:center;font-size:11px;color:#94A3B8;margin-top:12px;">
      GitHub Actions 自动生成 · 打开看板随时直连最新盘中实时评分
    </div>
  </div>
</body>
</html>"""


def send_qq_email(results: list[dict], sip: dict, bond_10y: float, cfg: dict):
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    force_email = os.environ.get("FORCE_EMAIL", "").strip().lower() in ("1", "true", "yes")
    is_friday = (beijing_now().weekday() == 4)

    # 周一至周四的定时任务仅静默刷新底表与基准锚，不每天发邮件打扰；周五或手动触发时照常发信
    if event_name == "schedule" and not is_friday and not force_email:
        print("[Info] 今日非周五定时刷新，已完成基准数据更新，跳过邮件发送（周五将自动推送周报）。")
        return

    qq_email = os.environ.get("QQ_EMAIL", "").strip()
    auth_code = os.environ.get("QQ_SMTP_AUTH_CODE", "").strip()
    to_email = os.environ.get("QQ_TO_EMAIL", "").strip() or qq_email
    dash_url = os.environ.get("DASHBOARD_URL", "").strip() or cfg.get("wechat_push", {}).get("dashboard_url", "").strip() or DEFAULT_DASHBOARD_URL

    if not qq_email or not auth_code:
        print("[Info] 未配置 QQ_EMAIL 或 QQ_SMTP_AUTH_CODE，跳过邮件推送。")
        return

    r50, r100 = results[0], results[1]
    subject = f"红利择时周报：50({r50['scores']['final']}分) | 100({r100['scores']['final']}分)"
    html_body = build_email_html(results, sip, bond_10y, dash_url)

    msg = MIMEText(html_body, "html", "utf-8")
    msg["From"] = f"DividendPulse <{qq_email}>"
    msg["To"] = to_email
    msg["Subject"] = Header(subject, "utf-8")

    try:
        with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=20) as server:
            server.login(qq_email, auth_code)
            server.sendmail(qq_email, [to_email], msg.as_string())
        print(f"[QQ邮箱] 周报已成功发送至 {to_email}，请查收微信“QQ邮箱提醒”！")
    except Exception as e:
        print(f"[Error] QQ邮箱发送失败，请检查 QQ_EMAIL 和 16位授权码是否正确: {e}")
        raise


# ==============================================================================
# 五、演示数据模式（仅用于离线预览）
# ==============================================================================
def build_demo_df(base_high: float, latest: float, low_52w: float, ma250_target: float) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-09", periods=260)
    t = np.linspace(0, 1, 260)
    curve = low_52w + (base_high - low_52w) * (0.55 + 0.45 * np.sin((t - 0.15) * math.pi * 0.85))
    curve = curve * (ma250_target / np.mean(curve))
    curve[20] = low_52w
    curve[-12] = base_high
    curve[-2] = latest * 0.998
    curve[-1] = latest
    df = pd.DataFrame({
        "date": dates,
        "open": curve * 0.999,
        "close": curve,
        "high": np.maximum(curve * 1.003, curve),
        "low": np.minimum(curve * 0.997, curve),
        "volume": np.full(260, 1_000_000.0),
    })
    df.loc[df.index[-12], "high"] = base_high
    df.loc[df.index[20], "low"] = low_52w
    return df


def main():
    parser = argparse.ArgumentParser(description="红利低波专属实时择时看板生成器")
    parser.add_argument("--demo", action="store_true", help="使用演示数据离线渲染预览页面")
    parser.add_argument("--no-push", action="store_true", help="跳过邮件推送")
    args = parser.parse_args()

    cfg = load_config()
    OUT_HTML_PATH.parent.mkdir(parents=True, exist_ok=True)

    if args.demo:
        print("[Mode] 离线演示预览模式...")
        bond_10y, bond_src = 1.55, "演示基准"
        demo_specs = {
            "515450": (1.530, 1.510, 1.320, 1.432, 4.34, "校准快照"),
            "159307": (1.077, 1.056, 0.915, 0.998, 4.48, "校准快照"),
        }
        results = []
        for etf_cfg in cfg["etfs"]:
            hi, cur, lo, ma_t, dy, dy_s = demo_specs[etf_cfg["code"]]
            df = build_demo_df(hi, cur, lo, ma_t)
            results.append(evaluate_etf(etf_cfg, df, bond_10y, dy, dy_s, "演示前复权序列", cfg))
    else:
        print("[Mode] 实盘联网抓取模式...")
        bond_10y, bond_src = fetch_china_10y_bond(cfg.get("fallback_bond_10y", 1.55))
        print(f"  -> 中国10年期国债收益率: {bond_10y:.2f}% ({bond_src})")
        results = []
        for etf_cfg in cfg["etfs"]:
            code = etf_cfg["code"]
            print(f"  -> 正在抓取 {etf_cfg['name']} ({code}) 前复权日线...")
            df, hist_src = fetch_etf_history_qfq(code, etf_cfg["market"])
            latest_px = float(df["close"].iloc[-1])
            dy_pct, dy_src = fetch_dividend_yield(etf_cfg, latest_px)
            res = evaluate_etf(etf_cfg, df, bond_10y, dy_pct, dy_src, hist_src, cfg)
            print(f"     完成: 现价={res['price']} | 股息率={res['dy_pct']}%({dy_src}) | 最终评分={res['scores']['final']}分 (熔断={res['cb_triggered']})")
            results.append(res)

    sip = compute_monthly_sip_plan(results[0], results[1], cfg)
    html = render_bento_html(results, sip, bond_10y, bond_src, cfg)

    with open(OUT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    with open(OUT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": beijing_now().isoformat(), "bond_10y": bond_10y, "results": results, "sip": sip}, f, ensure_ascii=False, indent=2)

    print(f"[OK] 实时版 Bento 卡片网页已生成: {OUT_HTML_PATH}")

    if not args.demo and not args.no_push:
        send_qq_email(results, sip, bond_10y, cfg)


if __name__ == "__main__":
    main()
