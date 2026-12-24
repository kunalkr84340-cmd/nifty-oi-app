import streamlit as st
import plotly.graph_objects as go
import pandas as pd
import requests
import time
from datetime import datetime

st.set_page_config(page_title="Nifty Smart Scalper Engine (ATM CE/PE)", layout="wide")

for k, v in [
    ('locked_signal', "NEUTRAL"),
    ('locked_entry', None),
    ('locked_sl', None),
    ('locked_target', None),
]:
    if k not in st.session_state:
        st.session_state[k] = v

query_params = st.query_params
current_token = query_params.get("token", "")

st.sidebar.header("⚙️ Upstox API Connection")
input_token = st.sidebar.text_input("🔑 Upstox Access Token Paste Karein", value=current_token, type="password")

if st.sidebar.button("Connect & Save"):
    if input_token:
        st.query_params["token"] = input_token
        st.sidebar.success("✅ Token Saved!")
        st.rerun()

active_token = query_params.get("token", "")
VIX_DIVISOR = 19.10


def calculate_vix_range(spot_price, vix_val, divisor=19.10):
    base_unit = spot_price / divisor
    daily_move_pct = vix_val / divisor
    expected_points = spot_price * (vix_val / 100.0) / divisor
    return {
        "base_unit": round(base_unit, 2),
        "daily_move_pct": round(daily_move_pct, 2),
        "expected_points": round(expected_points, 2),
        "expected_high": round(spot_price + expected_points, 2),
        "expected_low": round(spot_price - expected_points, 2),
    }


def parse_pct(val):
    try:
        return float(str(val).replace("%", "").replace("+", "").strip())
    except Exception:
        return 0.0


def get_trading_signal(df, spot_price):
    try:
        if df.empty:
            return "⚪ NO CHAIN DATA", "info"
        atm_strike = round(spot_price / 50) * 50
        relevant_df = df[(df['Strike Price'] >= atm_strike - 150) & (df['Strike Price'] <= atm_strike + 150)].copy()

        call_score, put_score = 0, 0
        for _, row in relevant_df.iterrows():
            c_pct = parse_pct(row.get('Call OI Change %', 0))
            p_pct = parse_pct(row.get('Put OI Change %', 0))
            c_bid = float(row.get('Call Bid Qty', 0) or 0)
            p_bid = float(row.get('Put Bid Qty', 0) or 0)

            if c_pct < 0:
                call_score += 1
            if p_pct < 0:
                put_score += 1

            if c_bid > p_bid * 1.2:
                call_score += 1
            elif p_bid > c_bid * 1.2:
                put_score += 1

        if call_score > put_score:
            return "🟢 BUY CALL (CE) - Call Unwinding + Heavy Call Bids Detected!", "success"
        elif put_score > call_score:
            return "🔴 BUY PUT (PE) - Put Unwinding + Heavy Put Bids Detected!", "error"
        return "⚪ SIDEWAYS / TUG-OF-WAR - Dono taraf barabar pressure hai, wait karein.", "info"
    except Exception as e:
        return f"⚠️ Signal check error: {e}", "warning"


def pick_quote(quote_data, keys):
    for k in keys:
        if k in quote_data and isinstance(quote_data[k], dict) and 'last_price' in quote_data[k]:
            return quote_data[k]
    return None


def fetch_option_candles(headers, inst_key, today_date):
    if not inst_key:
        return []
    try:
        url = f"https://api.upstox.com/v2/historical-candle/{inst_key}/minute/5/{today_date}"
        res = requests.get(url, headers=headers, timeout=8).json()
        if res.get('status') == 'success':
            return res.get('data', {}).get('candles', [])
    except Exception:
        pass
    return []


@st.cache_data(ttl=3)
def fetch_complete_market_data(token):
    headers = {'Accept': 'application/json', 'Authorization': f'Bearer {token}'}
    try:
        quote_url = "https://api.upstox.com/v2/market-quote/quotes?instrument_key=NSE_INDEX|Nifty 50,NSE_INDEX|India VIX"
        quote_res = requests.get(quote_url, headers=headers, timeout=10).json()
        if quote_res.get('status') != 'success':
            return None, "Invalid Access Token or Expired Token."

        qdata = quote_res.get('data', {})
        nifty_q = pick_quote(qdata, ["NSE_INDEX:Nifty 50", "NSE_INDEX|Nifty 50"])
        if not nifty_q or 'last_price' not in nifty_q:
            return None, "Nifty 50 live quote data nahi mil paaya."
        spot_price = float(nifty_q['last_price'])

        vix_q = pick_quote(qdata, ["NSE_INDEX:India VIX", "NSE_INDEX|India VIX"])
        live_vix = float(vix_q['last_price']) if vix_q and vix_q.get('last_price') is not None else 15.0

        today_date = datetime.now().strftime("%Y-%m-%d")
        candle_url = f"https://api.upstox.com/v2/historical-candle/NSE_INDEX|Nifty 50/minute/5/{today_date}"
        candle_res = requests.get(candle_url, headers=headers, timeout=10).json()
        candles = candle_res.get('data', {}).get('candles', [])

        contracts_url = "https://api.upstox.com/v2/option/contract?instrument_key=NSE_INDEX|Nifty 50"
        contracts_res = requests.get(contracts_url, headers=headers, timeout=10).json()
        expiries = sorted(list({x.get('expiry') for x in contracts_res.get('data', []) if x.get('expiry')}))
        nearest_expiry = expiries[0] if expiries else None

        atm_strike = round(spot_price / 50) * 50
        atm_ce = {"strike": atm_strike, "ltp": 0.0, "oi": 0, "pct": 0.0, "vol": 0, "bid": 0, "key": None}
        atm_pe = {"strike": atm_strike, "ltp": 0.0, "oi": 0, "pct": 0.0, "vol": 0, "bid": 0, "key": None}

        call_pct_map, put_pct_map = {}, {}
        call_oi_map, put_oi_map = {}, {}
        table_data = []

        if nearest_expiry:
            chain_url = f"https://api.upstox.com/v2/option/chain?instrument_key=NSE_INDEX|Nifty 50&expiry_date={nearest_expiry}"
            chain_res = requests.get(chain_url, headers=headers, timeout=10).json()

            for item in chain_res.get('data', []):
                strike = item.get('strike_price', 0)
                if abs(strike - spot_price) <= 250:
                    c_oi = c_vol = c_bid = 0
                    p_oi = p_vol = p_bid = 0
                    c_pct = p_pct = 0.0

                    c_opts = item.get('call_options', {}) or {}
                    c_mkt = c_opts.get('market_data', {}) or {}
                    if c_mkt:
                        c_oi = c_mkt.get('oi', 0) or 0
                        c_vol = c_mkt.get('volume', 0) or 0
                        c_bid = c_mkt.get('bid_qty', 0) or 0
                        call_oi_map[strike] = c_oi
                        c_pct = c_mkt.get('p_change', 0.0)
                        if not c_pct:
                            prev = c_mkt.get('prev_oi', 0) or 0
                            if prev > 0:
                                c_pct = ((c_oi - prev) / prev) * 100
                        call_pct_map[strike] = round(float(c_pct or 0.0), 1)

                    p_opts = item.get('put_options', {}) or {}
                    p_mkt = p_opts.get('market_data', {}) or {}
                    if p_mkt:
                        p_oi = p_mkt.get('oi', 0) or 0
                        p_vol = p_mkt.get('volume', 0) or 0
                        p_bid = p_mkt.get('bid_qty', 0) or 0
                        put_oi_map[strike] = p_oi
                        p_pct = p_mkt.get('p_change', 0.0)
                        if not p_pct:
                            prev = p_mkt.get('prev_oi', 0) or 0
                            if prev > 0:
                                p_pct = ((p_oi - prev) / prev) * 100
                        put_pct_map[strike] = round(float(p_pct or 0.0), 1)

                    if strike == atm_strike:
                        atm_ce = {
                            "strike": strike,
                            "ltp": float(c_mkt.get('ltp', 0.0) or 0.0),
                            "oi": c_oi,
                            "pct": call_pct_map.get(strike, 0.0),
                            "vol": c_vol,
                            "bid": c_bid,
                            "key": c_opts.get('instrument_key'),
                        }
                        atm_pe = {
                            "strike": strike,
                            "ltp": float(p_mkt.get('ltp', 0.0) or 0.0),
                            "oi": p_oi,
                            "pct": put_pct_map.get(strike, 0.0),
                            "vol": p_vol,
                            "bid": p_bid,
                            "key": p_opts.get('instrument_key'),
                        }

                    table_data.append({
                        "Call Bid Qty": c_bid,
                        "Call Volume": c_vol,
                        "Call OI Change %": f"{call_pct_map.get(strike, 0):+.1f}%",
                        "Call Total OI": call_oi_map.get(strike, 0),
                        "Strike Price": strike,
                        "Put Total OI": put_oi_map.get(strike, 0),
                        "Put OI Change %": f"{put_pct_map.get(strike, 0):+.1f}%",
                        "Put Volume": p_vol,
                        "Put Bid Qty": p_bid,
                    })

        atm_ce_candles = fetch_option_candles(headers, atm_ce["key"], today_date)
        atm_pe_candles = fetch_option_candles(headers, atm_pe["key"], today_date)

        top_calls = sorted(call_pct_map.items(), key=lambda x: x[1], reverse=True)[:5]
        top_puts = sorted(put_pct_map.items(), key=lambda x: x[1], reverse=True)[:5]
        max_call_wall = max(call_oi_map, key=call_oi_map.get) if call_oi_map else spot_price + 100
        max_put_wall = max(put_oi_map, key=put_oi_map.get) if put_oi_map else spot_price - 100

        return {
            "spot": spot_price,
            "vix": live_vix,
            "candles": candles,
            "atm_strike": atm_strike,
            "atm_ce": atm_ce,
            "atm_pe": atm_pe,
            "atm_ce_candles": atm_ce_candles,
            "atm_pe_candles": atm_pe_candles,
            "top_calls": top_calls,
            "top_puts": top_puts,
            "max_call_wall": max_call_wall,
            "max_put_wall": max_put_wall,
            "table_df": pd.DataFrame(table_data),
        }, None
    except Exception as e:
        return None, str(e)


st.title("🎯 Nifty Live Smart Dynamic Analyst & ATM CE/PE Engine")

if active_token:
    data, err = fetch_complete_market_data(active_token)
    if err:
        st.error(f"⚠️ Status: {err}")
    else:
        spot = data['spot']
        live_vix = data['vix']
        candles = data['candles']
        atm_strike = data['atm_strike']
        atm_ce = data['atm_ce']
        atm_pe = data['atm_pe']
        top_calls = data['top_calls']
        top_puts = data['top_puts']
        call_wall = data['max_call_wall']
        put_wall = data['max_put_wall']
        df = data['table_df']

        pivot_level = (call_wall + put_wall) / 2
        tot_call_pct = sum(v for _, v in top_calls)
        tot_put_pct = sum(v for _, v in top_puts)
        vix_range = calculate_vix_range(spot, live_vix, VIX_DIVISOR)

        st.success(f"⚡ Live Connected! Nifty Spot: **{spot}** | Live India VIX: **{live_vix}** | ATM: **{atm_strike}**")

        m1, m2, m3 = st.columns(3)
        m1.metric("Major Call Resistance", f"{call_wall}")
        m2.metric("Calculated Pivot Level", f"{pivot_level}")
        m3.metric("Major Put Support", f"{put_wall}")

        st.markdown("---")
        st.subheader(f"📐 Auto VIX Volatility Range (Live VIX: {live_vix} ÷ {VIX_DIVISOR})")
        vr1, vr2, vr3, vr4 = st.columns(4)
        vr1.metric("Expected Low", f"{vix_range['expected_low']}", delta=f"-{vix_range['expected_points']} pts")
        vr2.metric("Expected High", f"{vix_range['expected_high']}", delta=f"+{vix_range['expected_points']} pts")
        vr3.metric("Daily Move Est.", f"±{vix_range['expected_points']} pts", delta=f"{vix_range['daily_move_pct']}%")
        vr4.metric("Spot ÷ 19.10", f"{vix_range['base_unit']}")

        st.markdown("---")
        st.subheader(f"⚔️ ATM CE vs PE Pulse ({atm_strike} Strike)")
        a1, a2, a3, a4 = st.columns(4)
        a1.metric(f"{atm_strike} CE LTP", f"₹{atm_ce['ltp']:.2f}", delta=f"OI {atm_ce['pct']:+.1f}%")
        a2.metric(f"{atm_strike} CE Bid Qty", f"{atm_ce['bid']:,}", delta=f"Vol {atm_ce['vol']:,}")
        a3.metric(f"{atm_strike} PE LTP", f"₹{atm_pe['ltp']:.2f}", delta=f"OI {atm_pe['pct']:+.1f}%")
        a4.metric(f"{atm_strike} PE Bid Qty", f"{atm_pe['bid']:,}", delta=f"Vol {atm_pe['vol']:,}")

        # ATM CE vs PE 5-Min Chart
        ce_c = data['atm_ce_candles']
        pe_c = data['atm_pe_candles']
        if ce_c and pe_c:
            ce_recent = ce_c[:30][::-1]
            pe_recent = pe_c[:30][::-1]
            atm_fig = go.Figure()
            atm_fig.add_trace(go.Scatter(
                x=[c[0] for c in ce_recent],
                y=[c[4] for c in ce_recent],
                mode="lines+markers",
                name=f"{atm_strike} CE (5M)",
                line=dict(color="#00e676", width=2)
            ))
            atm_fig.add_trace(go.Scatter(
                x=[c[0] for c in pe_recent],
                y=[c[4] for c in pe_recent],
                mode="lines+markers",
                name=f"{atm_strike} PE (5M)",
                line=dict(color="#ff5252", width=2)
            ))
            atm_fig.update_layout(height=300, template="plotly_dark", title=f"ATM {atm_strike} CE vs PE Momentum")
            st.plotly_chart(atm_fig, use_container_width=True)
        else:
            st.caption("ATM CE/PE 5-min option candle history abhi API se nahi aayi; upar ke LTP/OI/Bid metrics live hain.")

        st.markdown("---")
        st.subheader("🔥 Top 5 Live OI Spikes (Calls vs Puts)")
        col_call, col_put = st.columns(2)
        with col_call:
            st.error("🔴 **Top 5 Call OI Build-ups:**\n\n" + "\n".join([f"• **{k} CE**: {v:+.1f}%" for k, v in top_calls]))
        with col_put:
            st.success("🟢 **Top 5 Put OI Build-ups:**\n\n" + "\n".join([f"• **{k} PE**: {v:+.1f}%" for k, v in top_puts]))

        st.markdown("---")
        st.subheader("📋 ATM Option Chain Overview with Bid Pressure & Volume")
        if not df.empty:
            st.dataframe(df, use_container_width=True, hide_index=True)
            signal_text, signal_type = get_trading_signal(df, spot)
            getattr(st, signal_type)(signal_text)

        st.markdown("---")
        if tot_call_pct > tot_put_pct * 1.3:
            if st.session_state.locked_signal != "BEARISH (PUT BUY)":
                st.session_state.locked_signal = "BEARISH (PUT BUY)"
                st.session_state.locked_entry = spot
                st.session_state.locked_sl = round(spot + 35, 2)
                st.session_state.locked_target = round(spot - 70, 2)
            st.error("🔴 **Call Writing Heavy Dynamic Shift Detected:** Bearish Pressure haavi hai.")
        elif tot_put_pct > tot_call_pct * 1.3:
            if st.session_state.locked_signal != "BULLISH (CALL BUY)":
                st.session_state.locked_signal = "BULLISH (CALL BUY)"
                st.session_state.locked_entry = spot
                st.session_state.locked_sl = round(spot - 35, 2)
                st.session_state.locked_target = round(spot + 70, 2)
            st.success("🟢 **Put Writing Strong Dynamic Shift Detected:** Bullish Momentum haavi hai.")
        else:
            st.session_state.locked_signal = "NEUTRAL"
            st.warning("⚠️ **Rangebound / Neutral Pressure:** Both sides equal spikings.")

        if st.session_state.locked_signal != "NEUTRAL":
            c1, c2, c3, c4 = st.columns(4)
            c1.info(f"📍 **Locked Entry:** {st.session_state.locked_entry}")
            c2.error(f"🛑 **Fixed SL:** {st.session_state.locked_sl}")
            c3.success(f"🎯 **Fixed Target:** {st.session_state.locked_target}")
            if c4.button("Reset Trade Levels"):
                st.session_state.locked_signal = "NEUTRAL"
                st.rerun()

        st.subheader("📈 Live 5-Min Candlestick Chart (Nifty 50)")
        if candles:
            recent = candles[:30][::-1]
            fig = go.Figure(data=[go.Candlestick(
                x=[c[0] for c in recent],
                open=[c[1] for c in recent],
                high=[c[2] for c in recent],
                low=[c[3] for c in recent],
                close=[c[4] for c in recent],
                name="Nifty 5M"
            )])
            fig.add_hline(y=vix_range['expected_high'], line_color="orange", line_dash="dot", annotation_text=f"VIX HIGH ({vix_range['expected_high']})")
            fig.add_hline(y=vix_range['expected_low'], line_color="violet", line_dash="dot", annotation_text=f"VIX LOW ({vix_range['expected_low']})")

            if st.session_state.locked_signal != "NEUTRAL":
                fig.add_hline(y=st.session_state.locked_entry, line_color="cyan", line_dash="dash", annotation_text=f"ENTRY ({st.session_state.locked_entry})")
                fig.add_hline(y=st.session_state.locked_sl, line_color="red", line_width=2, annotation_text=f"STOP LOSS ({st.session_state.locked_sl})")
                fig.add_hline(y=st.session_state.locked_target, line_color="green", line_width=2, annotation_text=f"TARGET ({st.session_state.locked_target})")

            fig.update_layout(height=480, template="plotly_dark", xaxis_rangeslider_visible=False)
            st.plotly_chart(fig, use_container_width=True)

        time.sleep(8)
        st.rerun()
else:
    st.info("👈 Left Sidebar mein apna Upstox Access Token paste karke Connect karein.")
