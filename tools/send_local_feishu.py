# -*- coding: utf-8 -*-
"""tools/send_local_feishu.py - GMRE 4.1 全息推送（v12.1: 包含推演引擎+现场兜底）"""
import os, sys, requests, json, hmac, hashlib, base64, time, sqlite3
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.data_proxy import load

load_dotenv(r'D:\HGZC\.env')
WEBHOOK = os.environ.get('FEISHU_WEBHOOK')
SECRET = os.environ.get('FEISHU_SECRET')
DB_PATH = 'data/macro.db'

def gen_sign(timestamp, secret):
    string_to_sign = f'{timestamp}\n{secret}'
    return base64.b64encode(hmac.new(string_to_sign.encode('utf-8'), digestmod=hashlib.sha256).digest()).decode('utf-8')

def get_historical_val(conn, asof_str, days_ago, cols):
    target = (datetime.strptime(asof_str, '%Y-%m-%d') - timedelta(days=days_ago)).strftime('%Y-%m-%d')
    row = conn.execute(f"SELECT * FROM macro_snapshots WHERE asof_date <= ? ORDER BY asof_date DESC LIMIT 1", (target,)).fetchone()
    if row: return dict(zip(cols, row[1:]))
    return None

def get_latest_data():
    asof = datetime.now().strftime('%Y-%m-%d')
    data = {
        'asof': asof, 'risk_gate': 'UNKNOWN', 'frag_level': 'N/A', 'p_high_risk': 0.0, 
        'shadow_weights': {}, 'history': {}, 'curr': {},
        'event_perm': 'N/A', 'data_health': 'N/A', 'fear_greed': 0,
        'stress': 'NONE', 'cu_spread': 0.0, 'caps_cu': 0.0
    }

    conn = sqlite3.connect(DB_PATH)
    try:
        # 1. 基础状态
        row = conn.execute("SELECT risk_gate, stress_state, frag_level FROM daily_summary WHERE asof_date=?", (asof,)).fetchone()
        if row: data['risk_gate'], data['stress'], data['frag_level'] = row[0], row[1], row[2]
        
        prob_row = conn.execute("SELECT high_risk_prob FROM probability_engine WHERE asof_date=?", (asof,)).fetchone()
        if prob_row: data['p_high_risk'] = float(prob_row[0] or 0)

        try:
            micro_row = conn.execute("SELECT details_json FROM predictions_log WHERE forecast_date=?", (asof,)).fetchone()
            if micro_row and micro_row[0]:
                detail = json.loads(micro_row[0])
                data['event_perm'] = detail.get('event_interceptor', {}).get('perm', 'N/A')
                data['shadow_weights'] = detail.get('shadow_weights') or {}
                dh = detail.get('data_health', {})
                data['data_health'] = dh.get('verdict', 'N/A') if isinstance(dh, dict) else str(dh)
        except: pass

        # 2. 读取宏观快照
        cols = ['y10','fedfunds','hy_oas','vix','gold','copper','oil','btc','spx','rrp','tga','unemployment']
        curr_row = conn.execute("SELECT * FROM macro_snapshots WHERE asof_date=?", (asof,)).fetchone()
        
        if curr_row:
            data['curr'] = dict(zip(cols, curr_row[1:]))
            # 跨周期回溯
            for days, label in [(7, '1W'), (30, '1M'), (90, '1Q')]:
                h = get_historical_val(conn, asof, days, cols)
                if h: data['history'][label] = h
        else:
            # 🆕 兜底：如果没跑 record_macro_snapshot.py，现场从代理层实时取数
            print("⚠️ 今日快照缺失，正在现场从 data_proxy 实时拉取...")
            def get_val(sid):
                try:
                    s = load(conn, sid, limit=1, verbose=False)
                    return float(s.iloc[-1]) if not s.empty else 0.0
                except: return 0.0
            data['curr'] = {
                'y10': get_val('YC10Y'), 'fedfunds': get_val('FEDFUNDS'),
                'hy_oas': get_val('HY_OAS'), 'vix': get_val('VIX'),
                'gold': get_val('GOLD_PRICE'), 'copper': get_val('SHFE_COPPER_PRICE'),
                'oil': get_val('WTI_OIL'), 'btc': get_val('BTC_SPOT_PRICE_1H'),
                'spx': get_val('SP500'), 'rrp': get_val('RRP_NYFED') or get_val('RRP_BALANCE'),
                'tga': get_val('TGA_BALANCE')/1000.0, 'unemployment': get_val('UNEMPLOYMENT')
            }

        # 3. 异动指标
        cu_spread_row = conn.execute("SELECT value FROM observations WHERE series_id='CU_SPREAD_PCT' ORDER BY obs_ts DESC LIMIT 1").fetchone()
        if cu_spread_row: data['cu_spread'] = float(cu_spread_row[0])
        
        caps_row = conn.execute("SELECT caps_score FROM caps_engine WHERE symbol='SHFE_COPPER' ORDER BY asof_date DESC LIMIT 1").fetchone()
        if caps_row: data['caps_cu'] = round(caps_row[0], 1)

    except Exception as e:
        print(f"⚠️ 数据异常: {e}")
    finally: conn.close()
    return data

def evaluate_macro_scenario(d):
    c = d.get('curr', {})
    if not c: return "数据缺失", "等待快照生成"

    y10 = c.get('y10', 0.0)
    fed = c.get('fedfunds', 0.0)
    hy = c.get('hy_oas', 0.0)
    unemp = c.get('unemployment', 0.0)
    
    m1 = d.get('history', {}).get('1M', {})
    hy_m1 = m1.get('hy_oas', hy)
    
    if unemp > 4.5:
        return "💥 风险衰退情景 (推演概率25%)", f"失业率已达 {unemp:.1f}% (>4.5%)，触发推演衰退警戒线。加息预期将骤停，应优先做多长端美债与黄金。"
    if hy > 4.5 or (hy - hy_m1 > 1.0):
        return "💥 信用事件情景", f"HY OAS 已达 {hy*100:.0f}bp，或一个月内快速走阔，推演中的“AI/高杠杆爆雷”正在发生。风险资产极度危险。"
    
    gold_m1 = m1.get('gold', c.get('gold', 1))
    is_gold_falling = c.get('gold', 1) < gold_m1
    if y10 > 4.5 and is_gold_falling and unemp < 4.0:
        return "🔥 鹰派过热情景 (推演概率25%)", f"长端利率 {y10:.2f}% 居高不下，且黄金遭遇实际利率压制。强增长与粘性通胀正在迫使利率“更高更久”。"
    
    if unemp <= 4.2 and hy <= 4.0:
        return "⚖️ 基准软着陆情景 (推演概率50%)", "增长平稳，高收益债利差未失控。市场在高利率下震荡，等待通胀实质性回落。"

    return "⚠️ 过渡偏离期", "当前数据介于推演路径边缘，各项指标信号纠缠，建议严守现金底线。"

def main():
    if not WEBHOOK or not SECRET: return
    d = get_latest_data()
    sw = d.get('shadow_weights') or {}
    weights_pct = {k: v * 100.0 for k, v in sw.items()}
    cash_pct = max(0.0, 100.0 - sum(weights_pct.values()))
    
    scenario, rationale = evaluate_macro_scenario(d)
    
    h_1m = d.get('history', {}).get('1M', {})
    trend_lines = []
    if h_1m:
        c = d['curr']
        spx_ret = (c['spx'] - h_1m['spx']) / h_1m['spx'] * 100 if h_1m['spx'] else 0
        btc_ret = (c['btc'] - h_1m['btc']) / h_1m['btc'] * 100 if h_1m['btc'] else 0
        gold_ret = (c['gold'] - h_1m['gold']) / h_1m['gold'] * 100 if h_1m['gold'] else 0
        trend_lines.append(f"  [1M变动] 美股 {spx_ret:+.1f}% | BTC {btc_ret:+.1f}% | 黄金 {gold_ret:+.1f}%")
        trend_lines.append(f"  [利率项] 10Y {c['y10']:.2f}% | HY {(c['hy_oas']*100):.0f}bp | 失业 {c['unemployment']:.1f}%")
    trend_block = "\n".join(trend_lines) if trend_lines else "  （暂无足够历史快照，未来几天将自动生成）"

    bj_time = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M')

    text = f"""📊 **GMRE 4.1 宏观推演验证台** - {d['asof']}
====================================
🎯 **【推演情景匹配】**
  **{scenario}**
  🧠 系统研判: {rationale}

🚦 **【风控执行】**
  • Risk Gate: {d['risk_gate']} | 数据健康: {d['data_health']}
  • 事件拦截: {d['event_perm']} | 压力层: {d['stress']}
  • 现金底线: {cash_pct:.1f}%
====================================
💼 **【推演应对策略与仓位】**
  • 防御层: 黄金 {weights_pct.get('GOLD', 0):.1f}% | 短债 {weights_pct.get('SHY', 0):.1f}% | 长债 {weights_pct.get('TLT', 0):.1f}%
  • 风险层: 标普 {weights_pct.get('SP500', 0):.1f}% | 比特币 {weights_pct.get('BTC', 0):.1f}% | 原油 {weights_pct.get('WTI', 0):.1f}%
====================================
📈 **【时间序列跟踪】** (结合宏观推演的拐点观察)
{trend_block}
====================================
🔬 **【核心异动与避坑】**
  • 🚨 沪铜逼仓: {d['caps_cu']}分 (内外价差 {d['cu_spread']:+.2f}%)
  • RRP流动性: {d['curr'].get('rrp', 0):.2f}B | 10Y美债: {d['curr'].get('y10', 0):.2f}%
  • 💡 验证逻辑: 实际利率压制黄金(当前金价处于回调期)，点阵图滞后，信用利差与就业才是反转真信号。
====================================
⏱️ 生成时间: {bj_time}
"""
    ts = str(int(time.time()))
    payload = {"timestamp": ts, "sign": gen_sign(ts, SECRET), "msg_type": "text", "content": {"text": text}}
    r = requests.post(WEBHOOK, json=payload, timeout=10)
    if r.status_code == 200 and r.json().get('code') == 0:
        print("✅ 宏观推演验证台已成功推送！")
    else:
        print(f"❌ 飞书推送失败: {r.text}")

if __name__ == "__main__":
    main()