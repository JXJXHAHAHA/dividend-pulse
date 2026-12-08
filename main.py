#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红利低波双标的 (515450 + 159307) 专属全自动择时看板生成器
功能：
1. 自动拉取前复权日K线（主源 AKShare 东方财富，备源腾讯财经 qfqday，兼容国内外网络）
2. 自动拉取中国10年期国债收益率、中证930955 / 韭圈儿股息率（失败自动降级动态锚点）
3. 独立4维度100分模型（股债利差40 + 年线偏离25 + 52周位置20 + RSI情绪15）+ 高位防追高熔断
4. 生成手机/电脑自适应 Bento 卡片网页 (docs/index.html)，可直接添加到手机主屏幕当小程序用
5. 支持每周五定时推送到微信（PushPlus 推送加 / Server酱）
"""

import argparse
import datetime
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
OUT_HTML_PATH = BASE_DIR / "docs" / "index.html"
OUT_JSON_PATH = BASE_DIR / "docs" / "latest_data.json"


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def beijing_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))


# ==============================================================================
# 一、多源数据抓取层（带自动容错与前复权保障）
# ==============================================================================
def fetch_etf_history_qfq(code: str, market: str, days: int = 420) -> tuple[pd.DataFrame, str]:
    """
    获取 ETF 前复权(qfq)日线历史数据，返回 DataFrame(date, open, close, high, low, volume) 和数据源标记
    """
    end_dt = beijing_now()
    start_dt = end_dt - datetime.timedelta(days=days)
    start_str = start_dt.strftime("%Y%m%d")
    end_str = end_dt.strftime("%Y%m%d")

    # 源 1：AKShare 东方财富前复权接口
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
        print(f"[Warn] AKShare 东财接口拉取 {code} 失败，切换备用源: {e}")

    # 源 2：腾讯财经前复权日K接口（海外 GitHub Actions 访问极稳定）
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
        print(f"[Warn] 腾讯财经备用源拉取 {code} 失败: {e}")

    raise RuntimeError(f"无法获取 {code} 的前复权历史行情，请检查网络连接。")


def fetch_china_10y_bond(fallback: float = 1.55) -> tuple[float, str]:
    """获取最新中国10年期国债收益率 (%)"""
    try:
        import akshare as ak
        start_str = (beijing_now() - datetime.timedelta(days=60)).strftime("%Y%m%d")
        df = ak.bond_zh_us_rate(start_date=start_str)
        if df is not None and not df.empty:
            for col in df.columns:
                if "中国国债收益率10年" in str(col) and "2年" not in str(col):
                    s = pd.to_numeric(df[col], errors="coerce").dropna()
                    if not s.empty:
                        val = float(s.iloc[-1])
                        if 0.5 < val < 8.0:
                            return round(val, 3), "中债实时接口"
    except Exception as e:
        print(f"[Warn] 获取10年期国债收益率失败，使用配置文件兜底值 {fallback}%: {e}")
    return round(float(fallback), 3), "配置基准锚"


def fetch_dividend_yield(etf_cfg: dict, latest_close: float) -> tuple[float, str]:
    """
    获取指数最新股息率 TTM (%)：
    1. 若有中证指数代码(如 930955)，优先直连中证官方估值接口
    2. 尝试韭圈儿(FundDB)指数股息率接口
    3. 兜底：按 config.json 校准的锚点随最新价格动态反算（确保不崩）
    """
    csindex_code = etf_cfg.get("csindex_code", "").strip()
    if csindex_code:
        try:
            import akshare as ak
            df = ak.stock_zh_index_value_csindex(symbol=csindex_code)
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

    # 尝试 AKShare 韭圈儿接口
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
                        if val < 0.2:  # 兼容小数格式
                            val *= 100.0
                        if 0.5 < val < 15.0:
                            return round(val, 2), "韭圈儿实时"
        except Exception:
            continue

    # 兜底：根据校准锚点随现价反向动态推算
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

    # MA250（若刚上市不足250日则按可用最大窗口）
    win_ma = min(len(closes), 250)
    ma250 = float(closes.tail(win_ma).mean())
    ma250_dev_pct = (latest_close / ma250 - 1.0) * 100.0

    # 52周高低点（近250交易日）
    win_52w = df.tail(min(len(df), 250))
    high_52w = float(win_52w["high"].max())
    low_52w = float(win_52w["low"].min())
    drawdown_52w_pct = (latest_close / high_52w - 1.0) * 100.0  # 负数，如 -1.95%
    pos_52w_pct = ((latest_close - low_52w) / (high_52w - low_52w) * 100.0) if high_52w > low_52w else 50.0
    pos_52w_pct = max(0.0, min(100.0, pos_52w_pct))

    # 近21日涨跌幅
    idx_21 = max(0, len(closes) - 22)
    ret_21d_pct = (latest_close / float(closes.iloc[idx_21]) - 1.0) * 100.0

    # RSI(14)
    rsi14 = compute_rsi(closes, 14)

    # 1. 价值维度 (满分40): 股债利差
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

    # 2. 趋势维度 (满分25): 前复权年线偏离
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

    # 3. 防追高维度 (满分20): 52周高低点位置分位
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

    # 4. 情绪逆向维度 (满分15): RSI(14)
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

    # 高位防追高熔断：距52周高点回撤不足5% 或 处于52周80%以上高位，强制压顶至55分，杜绝最高点误报建底仓
    cb_dd = float(cfg.get("circuit_breaker_drawdown_pct", 5.0))
    cb_pos = float(cfg.get("circuit_breaker_pos52w_pct", 80.0))
    cb_triggered = (abs(drawdown_52w_pct) < cb_dd) or (pos_52w_pct >= cb_pos)
    final_score = min(raw_score, 55) if cb_triggered else raw_score

    # 区间定性与专属操作建议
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

    # 关键参考目标价（基于52周最高点，帮用户一眼看清跌到多少能出手）
    target_core_px = round(high_52w * 0.95, 3)   # 高点回撤 -5%（底仓门槛）
    target_sw1_px = round(high_52w * 0.90, 3)    # 高点回撤 -10%（波段1档）
    target_sw2_px = round(high_52w * 0.85, 3)    # 高点回撤 -15%（波段2档）

    return {
        "key": etf_cfg["key"],
        "name": etf_cfg["name"],
        "short_name": etf_cfg["short_name"],
        "code": etf_cfg["code"],
        "market": etf_cfg["market"],
        "index_name": etf_cfg["index_name"],
        "ter_pct": etf_cfg["ter_pct"],
        "theme_color": etf_cfg["theme_color"],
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
# 三、专属 Bento 卡片网页渲染器 (手机PWA风格 + 电脑宽屏自适应)
# ==============================================================================
def render_bento_html(results: list[dict], sip: dict, bond_10y: float, bond_src: str, cfg: dict) -> str:
    now_str = beijing_now().strftime("%Y-%m-%d %H:%M")
    lump_sum = float(cfg.get("lump_sum_budget", 100000))
    core_amt = int(lump_sum * float(cfg.get("core_ratio", 0.70)))
    sw_half = int((lump_sum - core_amt) / 2)

    def fmt_sign(v: float, suffix: str = "%") -> str:
        return f"+{v:.2f}{suffix}" if v > 0 else f"{v:.2f}{suffix}"

    cards_html = []
    for r in results:
        chg_cls = "up" if r["daily_chg_pct"] >= 0 else "down"
        cb_banner = ""
        if r["cb_triggered"]:
            cb_banner = f"""
            <div class="cb-alert">
              <span class="cb-icon">🛡️</span>
              <span><strong>高位防追高熔断生效：</strong>原始分 {r['scores']['raw']} 分已压顶至 {r['scores']['final']} 分（距52周高点仅 {r['drawdown_52w_pct']:.2f}%，52周分位 {r['pos_52w_pct']:.1f}%），严禁追高一次性建底仓！</span>
            </div>
            """

        s = r["scores"]
        card = f"""
        <section class="etf-section">
          <div class="section-header">
            <div class="title-group">
              <span class="code-pill" style="background:{r['theme_color']}">{r['code']}</span>
              <h2>{r['name']}</h2>
              <span class="fee-pill">年运作费 {r['ter_pct']:.2f}%</span>
            </div>
            <div class="meta-text">基准指数：{r['index_name']} · 交易日 {r['trade_date']}</div>
          </div>

          {cb_banner}

          <div class="bento-grid">
            <!-- Hero Score Card -->
            <div class="card hero-score tone-{r['badge_cls']}">
              <div class="card-label">4维度独立综合评分 (满分100)</div>
              <div class="score-row">
                <div class="score-num">{s['final']}</div>
                <div class="score-badges">
                  <span class="grade-pill">{r['grade']} · {r['zone_name']}</span>
                  <span class="raw-note">原始分 {s['raw']} 分</span>
                </div>
              </div>
              <div class="action-box">
                <div class="action-lbl">10万存量策略指令</div>
                <div class="action-val">{r['action_10w']}</div>
              </div>
            </div>

            <!-- Price & Targets Card -->
            <div class="card price-card">
              <div class="card-label">前复权收盘价 · {r['hist_src']}</div>
              <div class="price-row">
                <span class="price-main">{r['price']:.3f}</span>
                <span class="chg-tag {chg_cls}">{fmt_sign(r['daily_chg_pct'])}</span>
              </div>
              <div class="sub-metrics">
                <div><span>52周高点</span><strong>{r['high_52w']:.3f}</strong></div>
                <div><span>距高点回撤</span><strong>{r['drawdown_52w_pct']:.2f}%</strong></div>
                <div><span>近21日涨跌</span><strong>{fmt_sign(r['ret_21d_pct'])}</strong></div>
              </div>
              <div class="targets-strip">
                <span>🎯 参考买点：底仓≤<b>{r['targets']['core_70']:.3f}</b></span>
                <span>波段1≤<b>{r['targets']['swing_1']:.3f}</b></span>
                <span>波段2≤<b>{r['targets']['swing_2']:.3f}</b></span>
              </div>
            </div>

            <!-- Dimension 1: Spread -->
            <div class="card dim-card">
              <div class="dim-top">
                <span class="card-label">① 价值锚 · 股债利差</span>
                <span class="dim-score">{s['val']} / 40分</span>
              </div>
              <div class="dim-big">+{r['spread_pct']:.2f}%</div>
              <div class="dim-sub">股息率 {r['dy_pct']:.2f}% ({r['dy_src']}) − 国债 {r['bond_10y']:.2f}%</div>
              <div class="bar-track"><div class="bar-fill" style="width:{int(s['val']/40*100)}%;background:{r['theme_color']}"></div></div>
            </div>

            <!-- Dimension 2: MA250 -->
            <div class="card dim-card">
              <div class="dim-top">
                <span class="card-label">② 趋势锚 · 年线偏离</span>
                <span class="dim-score">{s['ma']} / 25分</span>
              </div>
              <div class="dim-big">{fmt_sign(r['ma250_dev_pct'])}</div>
              <div class="dim-sub">前复权 MA250 年线：{r['ma250']:.3f}（负值越深越便宜）</div>
              <div class="bar-track"><div class="bar-fill" style="width:{int(s['ma']/25*100)}%;background:{r['theme_color']}"></div></div>
            </div>

            <!-- Dimension 3: 52W Position -->
            <div class="card dim-card">
              <div class="dim-top">
                <span class="card-label">③ 防追高 · 52周位置</span>
                <span class="dim-score">{s['pos52w']} / 20分</span>
              </div>
              <div class="dim-big">{r['pos_52w_pct']:.1f}%</div>
              <div class="dim-sub">年内区间 {r['low_52w']:.3f} ~ {r['high_52w']:.3f}（≥80%触发熔断）</div>
              <div class="bar-track"><div class="bar-fill" style="width:{min(100, int(r['pos_52w_pct']))}%;background:{'#DC2626' if r['pos_52w_pct']>=80 else '#059669'}"></div></div>
            </div>

            <!-- Dimension 4: RSI(14) -->
            <div class="card dim-card">
              <div class="dim-top">
                <span class="card-label">④ 情绪锚 · RSI(14)</span>
                <span class="dim-score">{s['rsi']} / 15分</span>
              </div>
              <div class="dim-big">{r['rsi14']:.1f}</div>
              <div class="dim-sub">≤30 极度超卖(15分) · ≥68 短期过热(0分)</div>
              <div class="bar-track"><div class="bar-fill" style="width:{min(100, int(r['rsi14']))}%;background:{'#DC2626' if r['rsi14']>=68 else '#2563EB'}"></div></div>
            </div>
          </div>
        </section>
        """
        cards_html.append(card)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="default" />
  <meta name="apple-mobile-web-app-title" content="红利择时看板" />
  <title>红利低波专属择时看板 · 515450 & 159307</title>
  <style>
    :root {{
      --bg: #F4F5F7;
      --card: #FFFFFF;
      --text: #0F172A;
      --muted: #64748B;
      --border: #E2E8F0;
      --radius: 20px;
      --shadow: 0 4px 20px rgba(15, 23, 42, 0.04);
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 20px 16px 48px;
      -webkit-font-smoothing: antialiased;
    }}
    .container {{ max-width: 1020px; margin: 0 auto; }}
    .topbar {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end;
      gap: 12px; margin-bottom: 20px; padding: 4px 2px;
    }}
    .brand-eyebrow {{
      font-size: 11px; font-weight: 700; letter-spacing: 1.2px; text-transform: uppercase;
      color: #1B4D3E; background: #DCFCE7; display: inline-block; padding: 3px 10px;
      border-radius: 999px; margin-bottom: 6px;
    }}
    h1 {{ font-size: 24px; font-weight: 800; letter-spacing: -0.5px; }}
    .update-chip {{
      font-size: 12px; color: var(--muted); background: var(--card);
      border: 1px solid var(--border); padding: 6px 12px; border-radius: 999px;
    }}

    /* Monthly SIP Hero Banner */
    .sip-banner {{
      background: linear-gradient(135deg, #0F172A 0%, #1E293B 100%);
      color: #FFFFFF; border-radius: var(--radius); padding: 20px 22px;
      margin-bottom: 24px; box-shadow: 0 10px 28px rgba(15,23,42,0.12);
      display: grid; grid-template-columns: 1.3fr 1fr; gap: 18px; align-items: center;
    }}
    .sip-tag {{
      font-size: 11px; font-weight: 600; color: #93C5FD; letter-spacing: 0.6px; margin-bottom: 6px;
    }}
    .sip-title {{ font-size: 20px; font-weight: 800; margin-bottom: 6px; color: #86EFAC; }}
    .sip-desc {{ font-size: 13px; color: #CBD5E1; }}
    .sip-right {{
      background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.12);
      border-radius: 14px; padding: 14px 16px;
    }}
    .sip-order {{ font-size: 15px; font-weight: 700; color: #FFFFFF; margin-bottom: 4px; }}
    .sip-fee {{ font-size: 12px; color: #94A3B8; }}

    /* ETF Section */
    .etf-section {{ margin-bottom: 28px; }}
    .section-header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 8px; margin-bottom: 12px; padding: 0 2px;
    }}
    .title-group {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
    .title-group h2 {{ font-size: 18px; font-weight: 700; }}
    .code-pill {{
      color: #FFF; font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 8px;
      font-variant-numeric: tabular-nums;
    }}
    .fee-pill {{
      font-size: 11px; font-weight: 600; color: #475569; background: #E2E8F0;
      padding: 2px 8px; border-radius: 999px;
    }}
    .meta-text {{ font-size: 12px; color: var(--muted); }}

    .cb-alert {{
      background: #FEF2F2; border: 1px solid #FECACA; color: #991B1B;
      border-radius: 14px; padding: 10px 14px; font-size: 13px; margin-bottom: 12px;
      display: flex; align-items: flex-start; gap: 8px;
    }}

    .bento-grid {{
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 14px;
    }}
    .card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 18px; box-shadow: var(--shadow);
    }}
    .hero-score {{ grid-column: span 2; display: flex; flex-direction: column; justify-content: space-between; }}
    .price-card {{ grid-column: span 2; display: flex; flex-direction: column; justify-content: space-between; }}
    .dim-card {{ grid-column: span 1; }}

    .card-label {{ font-size: 12px; font-weight: 600; color: var(--muted); }}
    .score-row {{ display: flex; align-items: baseline; gap: 14px; margin: 8px 0 12px; }}
    .score-num {{ font-size: 48px; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }}
    .score-badges {{ display: flex; flex-direction: column; gap: 4px; }}
    .grade-pill {{
      font-size: 13px; font-weight: 700; padding: 4px 10px; border-radius: 999px; display: inline-block;
    }}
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

    .action-box {{
      background: rgba(255,255,255,0.75); border-radius: 12px; padding: 10px 12px;
      border: 1px solid rgba(15,23,42,0.06);
    }}
    .action-lbl {{ font-size: 11px; color: var(--muted); }}
    .action-val {{ font-size: 13.5px; font-weight: 700; color: var(--text); margin-top: 2px; }}

    .price-row {{ display: flex; align-items: baseline; gap: 10px; margin: 8px 0 12px; }}
    .price-main {{ font-size: 36px; font-weight: 800; font-variant-numeric: tabular-nums; }}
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
    .targets-strip {{
      display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; font-size: 12px; color: #475569;
    }}
    .targets-strip b {{ color: #0F172A; }}

    .dim-top {{ display: flex; justify-content: space-between; align-items: center; gap: 4px; }}
    .dim-score {{ font-size: 12px; font-weight: 700; color: #334155; background: #F1F5F9; padding: 2px 7px; border-radius: 6px; }}
    .dim-big {{ font-size: 24px; font-weight: 800; margin: 10px 0 4px; font-variant-numeric: tabular-nums; }}
    .dim-sub {{ font-size: 11.5px; color: var(--muted); min-height: 32px; }}
    .bar-track {{ height: 6px; background: #E2E8F0; border-radius: 999px; overflow: hidden; margin-top: 10px; }}
    .bar-fill {{ height: 100%; border-radius: 999px; }}

    /* Rules Footer Card */
    .rules-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 18px 20px; box-shadow: var(--shadow); font-size: 13px; color: #334155;
    }}
    .rules-card h3 {{ font-size: 15px; margin-bottom: 10px; color: var(--text); }}
    .rules-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }}
    .rule-item {{ background: #F8FAFC; border-radius: 12px; padding: 12px; border: 1px solid #E2E8F0; }}
    .rule-item strong {{ display: block; margin-bottom: 4px; color: #0F172A; }}
    .footer-note {{ text-align: center; font-size: 11.5px; color: var(--muted); margin-top: 20px; }}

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
        <div class="brand-eyebrow">DIVIDEND PULSE · 专属个人版</div>
        <h1>红利低波双标的择时看板</h1>
      </div>
      <div class="update-chip">更新时间：{now_str} (北京) · 10Y国债 {bond_10y:.2f}% ({bond_src})</div>
    </header>

    <div class="sip-banner">
      <div>
        <div class="sip-tag">每月发薪日定投 · 双标的比高分自动推荐 (预算 ¥{sip['budget']:,.0f}/月)</div>
        <div class="sip-title">{sip['rec_title']}</div>
        <div class="sip-desc">定投力度：{sip['mult_txt']} · 建议发薪日 10:30–14:45 盘中场内下单</div>
      </div>
      <div class="sip-right">
        <div class="sip-order">{sip['order_txt']}</div>
        <div class="sip-fee">场内万0.5免5估算佣金：约 ¥{sip['est_fee']:.2f}（ETF免印花税）</div>
      </div>
    </div>

    {''.join(cards_html)}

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
          <strong>3. 周五收盘决策 + 48小时冷静期</strong>
          每周五 15:35 自动刷新并推送微信，周末复核资金，下周一开盘挂限价单；工作日盘中不盯盘、不情绪化操作。
        </div>
      </div>
    </section>

    <div class="footer-note">
      个人量化观察工具 · 仅基于公开行情与自定义规则自动计算，不构成任何投资建议
    </div>
  </div>
</body>
</html>
"""
    return html


# ==============================================================================
# 四、微信自动推送（支持 PushPlus 推送加 & Server酱）
# ==============================================================================
def push_to_wechat(results: list[dict], sip: dict, bond_10y: float, cfg: dict):
    push_cfg = cfg.get("wechat_push", {})
    pp_token = os.environ.get("PUSHPLUS_TOKEN") or push_cfg.get("pushplus_token", "")
    sc_key = os.environ.get("SERVERCHAN_KEY") or push_cfg.get("serverchan_key", "")
    dash_url = os.environ.get("DASHBOARD_URL") or push_cfg.get("dashboard_url", "")

    if not pp_token and not sc_key:
        print("[Info] 未配置微信推送 Token（本地运行可忽略），跳过微信推送。")
        return

    r50, r100 = results[0], results[1]
    title = f"红利择时周报：50({r50['scores']['final']}分) | 100({r100['scores']['final']}分)"

    lines = [
        f"### 📅 更新时间：{beijing_now().strftime('%Y-%m-%d %H:%M')}（10Y国债 {bond_10y:.2f}%）",
        "",
        f"#### 1. {r50['name']} ({r50['code']})",
        f"- **综合评分：{r50['scores']['final']} 分（{r50['grade']}·{r50['zone_name']}）**" + (" 🛡️触发高位熔断" if r50["cb_triggered"] else ""),
        f"- 现价 `{r50['price']:.3f}`（距52周高点 `{r50['drawdown_52w_pct']:.2f}%` | 52周位 `{r50['pos_52w_pct']:.1f}%`）",
        f"- 股息率 `{r50['dy_pct']:.2f}%` | 利差 `+{r50['spread_pct']:.2f}%` | 年线偏离 `{r50['ma250_dev_pct']:+.2f}%` | RSI `{r50['rsi14']:.1f}`",
        f"- **10万存量动作**：{r50['action_10w']}",
        "",
        f"#### 2. {r100['name']} ({r100['code']})",
        f"- **综合评分：{r100['scores']['final']} 分（{r100['grade']}·{r100['zone_name']}）**" + (" 🛡️触发高位熔断" if r100["cb_triggered"] else ""),
        f"- 现价 `{r100['price']:.3f}`（距52周高点 `{r100['drawdown_52w_pct']:.2f}%` | 52周位 `{r100['pos_52w_pct']:.1f}%`）",
        f"- 股息率 `{r100['dy_pct']:.2f}%` | 利差 `+{r100['spread_pct']:.2f}%` | 年线偏离 `{r100['ma250_dev_pct']:+.2f}%` | RSI `{r100['rsi14']:.1f}`",
        f"- **10万存量动作**：{r100['action_10w']}",
        "",
        "#### 💰 发薪日定投自动建议",
        f"- **{sip['rec_title']}**",
        f"- {sip['order_txt']}（{sip['mult_txt']}）",
    ]
    if dash_url:
        lines.append(f"\n👉 [点击打开完整 Bento 卡片看板]({dash_url})")
    md_body = "\n".join(lines)

    # PushPlus 推送加（推荐，微信免费扫码即用）
    if pp_token:
        try:
            resp = requests.post(
                "https://www.pushplus.plus/send",
                json={"token": pp_token, "title": title, "content": md_body, "template": "markdown"},
                timeout=15,
            )
            print("[PushPlus] 微信推送响应:", resp.text[:200])
        except Exception as e:
            print("[Warn] PushPlus 推送失败:", e)

    # Server酱
    if sc_key:
        try:
            resp = requests.post(
                f"https://sctapi.ftqq.com/{sc_key}.send",
                data={"title": title, "desp": md_body},
                timeout=15,
            )
            print("[Server酱] 微信推送响应:", resp.text[:200])
        except Exception as e:
            print("[Warn] Server酱推送失败:", e)


# ==============================================================================
# 五、演示数据模式（仅用于首次离线预览界面效果）
# ==============================================================================
def build_demo_df(base_high: float, latest: float, low_52w: float, ma250_target: float) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-08", periods=260)
    # Construct smooth synthetic curve matching target low, high, ma250, latest
    t = np.linspace(0, 1, 260)
    curve = low_52w + (base_high - low_52w) * (0.55 + 0.45 * np.sin((t - 0.15) * math.pi * 0.85))
    # Adjust mean toward ma250_target while pinning last 5 points near latest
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
    parser = argparse.ArgumentParser(description="红利低波专属择时看板生成器")
    parser.add_argument("--demo", action="store_true", help="使用演示数据离线渲染预览页面")
    parser.add_argument("--no-push", action="store_true", help="跳过微信推送")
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

    print(f"[OK] 专属 Bento 卡片网页已生成: {OUT_HTML_PATH}")

    if not args.demo and not args.no_push:
        push_to_wechat(results, sip, bond_10y, cfg)


if __name__ == "__main__":
    main()
