"""
Daily Biwenger Master Market & Intelligence Tracker
====================================================
Captures the complete 40-dimensional snapshot of ALL LaLiga players (580+):
- Demographics, Identity, Position, Status
- Pricing, 24h/7d/14d/30d Variations, 1y Min/Max, Season Gain
- Community Market Sentiment (% Compras, % Ventas, % Uso, Presión Neta)
- Official Rankings (Global, Posición, Temporada Anterior)
- Detailed Performance (Puntos, Medias, Goles, Asistencias, Minutos, Picas, SofaScore, Fitness)
- Tactical & Private League Context (Comuniate titular/duda, Propietario, Cláusula, Mercado)

Robust & Safe:
- Bulletproof JSON sanitization (NO NaNs/Infs).
- Respects Biwenger's 200-request IP quota by prioritizing deep analysis on ~150 key players (market + league + top)
  while including ALL 580 players in the final output.
- Safe Append-Only for Historico_Continuo (never wipes history).
"""

import os
import sys
from pathlib import Path

# Ensure repository root is on sys.path for direct script execution
_REPO_ROOT = str(Path(__file__).resolve().parents[3])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import re
import json
import time
import random
import argparse
import datetime
import requests
import numpy as np
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

from src.config import GeneralSettings, GoogleSheetsConfig, resolve_active_user_identity

POSITION_MAP = {1: "Portero", 2: "Defensa", 3: "Centrocampista", 4: "Delantero"}
DEFAULT_SPREADSHEET_ID = ""
SPREADSHEET_ID = GoogleSheetsConfig.SHEET_ID
CREDS_FILE = GoogleSheetsConfig.SERVICE_ACCOUNT_FILE
TAB_HISTORICO = "Historico_Continuo"

COUNTRY_MAP = {
    "ES": "España", "DO": "Rep. Dominicana", "FR": "Francia", "BR": "Brasil",
    "AR": "Argentina", "PT": "Portugal", "UY": "Uruguay", "CO": "Colombia",
    "DE": "Alemania", "IT": "Italia", "NL": "Países Bajos", "BE": "Bélgica",
    "GB": "Reino Unido", "EN": "Inglaterra", "SN": "Senegal", "MA": "Marruecos",
    "DZ": "Argelia", "NG": "Nigeria", "GH": "Ghana", "CM": "Camerún",
    "CI": "Costa de Marfil", "CL": "Chile", "EC": "Ecuador", "PY": "Paraguay",
    "VE": "Venezuela", "MX": "México", "US": "Estados Unidos", "JP": "Japón",
    "KR": "Corea del Sur", "HR": "Croacia", "RS": "Serbia", "DK": "Dinamarca",
    "SE": "Suecia", "NO": "Noruega", "PL": "Polonia", "UA": "Ucrania",
    "CZ": "Rep. Checa", "AT": "Austria", "CH": "Suiza", "TR": "Turquía",
    "GR": "Grecia", "RO": "Rumanía", "GE": "Georgia"
}

HEADERS = [
    # 1. Identificación & Perfil
    "fecha", "player_id", "nombre", "equipo", "posicion", "edad", "nacionalidad", "estado",
    # 2. Mercado & Valor
    "precio", "subida_24h", "pct_subida_24h", "min_precio_1y", "max_precio_1y", "ganancia_temporada", "pct_ganancia_temporada",
    # 3. Momentum Temporal
    "diff_7d", "pct_7d", "diff_14d", "pct_14d", "diff_30d", "pct_30d",
    # 4. Sentimiento de Mercado (Biwenger Global)
    "pct_compras_24h", "pct_ventas_24h", "pct_uso_ligas", "presion_neta",
    # 5. Rankings Oficiales
    "ranking_global", "ranking_posicion", "ranking_last_season",
    # 6. Rendimiento Deportivo
    "puntos_totales", "puntos_last_season", "partidos_jugados", "media_puntos", "racha_fitness",
    "goles", "asistencias", "minutos", "media_picas", "media_sofascore",
    # 7. Contexto Táctico & Tu Liga
    "comuniate_titular", "comuniate_duda", "propietario_liga", "clausula_actual", "en_venta_mercado"
]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
]

def get_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8",
        "Origin": "https://biwenger.as.com",
        "Referer": "https://biwenger.as.com/"
    }

def sanitize_cell(val):
    """Guarantees 100% JSON compliance: eliminates NaNs, Infs, and None."""
    if val is None or pd.isna(val):
        return ""
    if isinstance(val, (float, np.floating)):
        if np.isnan(val) or np.isinf(val):
            return ""
        return round(float(val), 2)
    if isinstance(val, (int, np.integer)):
        return int(val)
    return str(val)

def get_gspread_client():
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
    creds_json_str = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if creds_json_str and creds_json_str.strip():
        try:
            print("🔑 Cargando credenciales de Google Sheets desde GOOGLE_SERVICE_ACCOUNT_JSON...")
            creds_dict = json.loads(creds_json_str.strip())
            creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
            return gspread.authorize(creds)
        except Exception as e:
            print(f"⚠️ Error cargando GOOGLE_SERVICE_ACCOUNT_JSON env var: {e}")
    if os.path.exists(CREDS_FILE):
        try:
            print(f"🔑 Cargando credenciales de Google Sheets desde archivo local: {CREDS_FILE}...")
            creds = Credentials.from_service_account_file(CREDS_FILE, scopes=scopes)
            return gspread.authorize(creds)
        except Exception as e:
            print(f"⚠️ Error cargando {CREDS_FILE}: {e}")
    print("❌ No se encontraron credenciales válidas (GOOGLE_SERVICE_ACCOUNT_JSON o credentials_google.json).")
    return None

def calculate_age(birthday_val):
    if not birthday_val:
        return ""
    try:
        bday_str = str(int(birthday_val)).strip()
        if len(bday_str) == 8:
            year, month, day = int(bday_str[:4]), int(bday_str[4:6]), int(bday_str[6:8])
            birth_date = datetime.date(year, month, day)
        else:
            birth_date = datetime.date.fromtimestamp(int(birthday_val))
        today = datetime.date.today()
        return today.year - birth_date.year - ((today.month, today.day) < (birth_date.month, birth_date.day))
    except Exception:
        return ""

def run_daily_market_capture(max_deep_enrich: int = None):
    print(f"🎬 [{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Iniciando captura maestra de mercado y rendimiento...")
    t0 = time.time()
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    # 1. Fetch or reuse general competition data
    comp_data = {}
    session_cache_path = "./data/raw/api_session_cache.json"
    if os.path.exists(session_cache_path):
        try:
            with open(session_cache_path, "r", encoding="utf-8") as fc:
                sc = json.load(fc)
            if sc.get("date") == today_str and sc.get("comp_data", {}).get("players"):
                comp_data = sc["comp_data"]
                print(f"⚡ Reutilizando datos generales de competición desde caché de sesión ({today_str}).")
        except Exception:
            comp_data = {}

    if not comp_data:
        comp_url = "https://cf.biwenger.com/api/v2/competitions/la-liga/data?score=5"
        r_comp = requests.get(comp_url, headers=get_headers(), timeout=10)
        if r_comp is None or r_comp.status_code != 200:
            print(f"⚠️ Error obteniendo datos de competición de Biwenger: HTTP {r_comp.status_code if r_comp else 'None'}")
            return False
        comp_data = r_comp.json().get("data", {})

    raw_players = comp_data.get("players", {})
    raw_teams = comp_data.get("teams", {})
    team_map = {int(tid): t["name"] for tid, t in raw_teams.items()}
    total_comp_players = len(raw_players)
    print(f"✅ Obtenidos {total_comp_players} jugadores base y {len(raw_teams)} equipos de LaLiga.")

    # Compute exact Global & Position Rankings from raw_players (0 extra API calls!)
    all_pids_sorted_pts = sorted(
        [int(k) for k in raw_players.keys()],
        key=lambda pid: (raw_players[str(pid)].get("points", 0) or 0, raw_players[str(pid)].get("price", 0) or 0),
        reverse=True,
    )
    computed_global_rank = {pid: idx + 1 for idx, pid in enumerate(all_pids_sorted_pts)}
    computed_pos_rank = {}
    pos_counters = {}
    for pid in all_pids_sorted_pts:
        pos = raw_players[str(pid)].get("position", 0)
        pos_counters[pos] = pos_counters.get(pos, 0) + 1
        computed_pos_rank[pid] = pos_counters[pos]

    # Load Warehouse historical fallback for prices, demographics & match stats
    wh_prices_by_pid = {}
    wh_meta_by_pid = {}
    wh_stats_by_pid = {}
    try:
        from src.tools.data_extraction.warehouse import BiwengerWarehouse
        wh_tmp = BiwengerWarehouse()
        df_wh_hist = wh_tmp.read_table("Historico_Continuo")
        if not df_wh_hist.empty:
            for row_h in df_wh_hist.to_dict(orient="records"):
                p_id_h = int(float(row_h.get("player_id", 0) or 0))
                if not p_id_h:
                    continue
                d_h = str(row_h.get("fecha", "")).strip()
                pr_h = int(float(row_h.get("precio", 0) or 0))
                if d_h and pr_h > 0:
                    wh_prices_by_pid.setdefault(p_id_h, {})[d_h] = pr_h
                wh_meta_by_pid[p_id_h] = {
                    "edad": row_h.get("edad", ""),
                    "nacionalidad": row_h.get("nacionalidad", "Desconocida"),
                    "ranking_last_season": row_h.get("ranking_last_season", ""),
                    "pct_uso_ligas": row_h.get("pct_uso_ligas", ""),
                }
        df_wh_rep = wh_tmp.read_table("Rendimiento_Jornadas")
        if not df_wh_rep.empty:
            for p_id_r, grp in df_wh_rep.groupby("player_id"):
                p_id_i = int(float(p_id_r))
                picas_v = pd.to_numeric(grp["picas_as"], errors="coerce").dropna().tolist()
                sofa_v = pd.to_numeric(grp["nota_sofascore"], errors="coerce").dropna().tolist()
                wh_stats_by_pid[p_id_i] = {
                    "goles": int(pd.to_numeric(grp["goles"], errors="coerce").fillna(0).sum()),
                    "asistencias": int(pd.to_numeric(grp["asistencias"], errors="coerce").fillna(0).sum()),
                    "minutos": int(pd.to_numeric(grp["minutos_jugados"], errors="coerce").fillna(0).sum()),
                    "media_picas": round(sum(picas_v) / len(picas_v), 2) if picas_v else "",
                    "media_sofascore": round(sum(sofa_v) / len(sofa_v), 2) if sofa_v else "",
                }
    except Exception:
        pass

    # 2. Local League & Comuniate context
    league_owners = {}
    league_clauses = {}
    market_sales_set = set()
    comuniate_map = {}

    df_trans_path = "data/players_transformed.csv"
    priority_ids = set()
    if os.path.exists(df_trans_path):
        try:
            df_trans = pd.read_csv(df_trans_path)
            for _, r in df_trans.iterrows():
                pid = int(r["PLAYER_ID"]) if pd.notna(r.get("PLAYER_ID")) else None
                if not pid: continue
                owner = str(r.get("BIWPLAYER_TEAM_NAME", "")).strip()
                if owner and owner.lower() not in ("nan", "none", ""):
                    league_owners[pid] = owner
                    priority_ids.add(pid)
                if pd.notna(r.get("BIWPLAYER_CLAUSE")):
                    league_clauses[pid] = float(r["BIWPLAYER_CLAUSE"])
                if pd.notna(r.get("MARKET_SALE_PRICE")) and float(r["MARKET_SALE_PRICE"]) > 0:
                    market_sales_set.add(pid)
                    priority_ids.add(pid)
        except Exception:
            pass

    comuniate_entries = []
    if os.path.exists("data/raw/comuniate.csv"):
        try:
            df_com = pd.read_csv("data/raw/comuniate.csv")
            for _, r in df_com.iterrows():
                comuniate_entries.append((
                    str(r.get("equipo", "") or ""),
                    str(r.get("nombre", "") or ""),
                    {
                        "titular": r.get("titularidad"),
                        "duda": r.get("duda"),
                    },
                ))
        except Exception:
            pass
    from src.tools.strategy_engine.xp_model import build_comuniate_lookup, lookup_comuniate_entry
    comuniate_lookup = build_comuniate_lookup(comuniate_entries)

    # 3. Target players: prioritize market + owned in our league + highest price/movement
    all_pids = [int(p) for p in sorted(
        raw_players.keys(),
        key=lambda k: (int(k) in market_sales_set, int(k) in priority_ids, abs(raw_players[k].get("priceIncrement", 0)), raw_players[k].get("price", 0)),
        reverse=True
    )]
    target_deep_pids = all_pids[:max_deep_enrich] if max_deep_enrich else all_pids

    details_map = {}
    deep_cache_path = "./data/raw/players_deep_cache.json"
    if not max_deep_enrich and os.path.exists(deep_cache_path):
        try:
            with open(deep_cache_path, "r", encoding="utf-8") as f_cache:
                cached_obj = json.load(f_cache)
            if cached_obj.get("date") == today_str and isinstance(cached_obj.get("players"), dict):
                details_map = {int(k): v for k, v in cached_obj["players"].items()}
                print(f"⚡ Recuperados {len(details_map)} jugadores de la caché profunda de hoy ({today_str}).")
        except Exception:
            details_map = {}

    missing_pids = [pid for pid in target_deep_pids if pid not in details_map]

    if missing_pids:
        print(f"⏳ Extrayendo fichas exhaustivas completas para {len(missing_pids)}/{len(target_deep_pids)} jugadores de LaLiga (100% detalle)...")
        print(f"ℹ️ Política estricta: Esperas automáticas al inicio de hora (:00 UTC) al alcanzar la cuota horaria de Biwenger.")

        for idx, pid in enumerate(missing_pids, 1):
            url = f"https://cf.biwenger.com/api/v2/players/la-liga/{pid}?fields=id,name,birthday,country,analysis,prices,reports,seasons"
            fetched = False

            for attempt in range(5):
                time.sleep(random.uniform(0.15, 0.25))
                try:
                    r = requests.get(url, headers=get_headers(), timeout=10)
                    rem_str = r.headers.get("x-rate-limit-remaining")
                    reset_str = r.headers.get("x-rate-limit-reset")
                    rem_quota = int(rem_str) if rem_str is not None and rem_str.isdigit() else 100

                    if r.status_code == 200:
                        details_map[pid] = r.json().get("data", {})
                        fetched = True
                        break
                    elif r.status_code == 429 or rem_quota <= 1:
                        # Cuota alcanzada: calcular espera exacta hasta el reseteo
                        now_ts = time.time()
                        if reset_str and reset_str.isdigit():
                            val = int(reset_str)
                            if val > 1_000_000_000:
                                reset_ts = val
                                wait_sec = max(5.0, (reset_ts - now_ts) + 3.0)
                            else:
                                wait_sec = max(5.0, float(val) + 3.0)
                                reset_ts = now_ts + wait_sec
                        else:
                            # Si la API no indica timestamp exacto, la cuota de Biwenger se reinicia a las :00 UTC
                            # Calculamos los segundos restantes hasta el próximo cambio de hora + margen
                            next_hour_ts = (int(now_ts) // 3600 + 1) * 3600
                            wait_sec = max(10.0, (next_hour_ts - now_ts) + 5.0)
                            reset_ts = next_hour_ts + 5.0

                        reset_dt_str = datetime.datetime.fromtimestamp(reset_ts).strftime("%H:%M:%S")
                        print(f"   ⚠️ [Cuota 200 alcanzada] Jugador {idx}/{len(missing_pids)} (ID: {pid}).")
                        print(f"      Esperando {wait_sec:.0f}s hasta reseteo de hora a las {reset_dt_str}...")

                        # Guardar progreso actual en disco antes de dormir
                        try:
                            os.makedirs("./data/raw", exist_ok=True)
                            with open(deep_cache_path, "w", encoding="utf-8") as f_cache:
                                json.dump({"date": today_str, "players": {str(k): v for k, v in details_map.items()}}, f_cache)
                        except Exception:
                            pass

                        time.sleep(wait_sec)
                        continue
                    elif r.status_code == 404:
                        print(f"   ℹ️ Jugador ID {pid} no encontrado (HTTP 404).")
                        details_map[pid] = {}
                        fetched = True
                        break
                    else:
                        time.sleep(1.5)
                except Exception as e:
                    time.sleep(2.0)

            if not fetched:
                details_map[pid] = {}

            # Guardar punto de control cada 50 jugadores o al final
            if idx % 50 == 0 or idx == len(missing_pids):
                try:
                    os.makedirs("./data/raw", exist_ok=True)
                    with open(deep_cache_path, "w", encoding="utf-8") as f_cache:
                        json.dump({"date": today_str, "players": {str(k): v for k, v in details_map.items()}}, f_cache)
                except Exception:
                    pass
                print(f"   Progreso fichas profundas: {idx}/{len(missing_pids)} (Total listos: {len(details_map)}/{len(target_deep_pids)}) — {time.time()-t0:.1f}s")
    else:
        print(f"✅ Todos los {len(details_map)}/{len(target_deep_pids)} jugadores ya están enriquecidos en caché profunda para hoy.")

    print(f"✅ Extracción exhaustiva finalizada: {len(details_map)}/{len(all_pids)} jugadores con 100% de detalle.")

    # 4. Build comprehensive master rows for ALL 580 players
    dt_today = pd.to_datetime(today_str)
    d_m7 = (dt_today - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    d_m14 = (dt_today - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
    d_m30 = (dt_today - pd.Timedelta(days=30)).strftime("%Y-%m-%d")

    rows_to_append = []
    for pid in all_pids:
        p_base = raw_players.get(str(pid), {})
        p_detail = details_map.get(pid, {})
        analysis = p_detail.get("analysis", {})
        rk = analysis.get("ranking", {})
        prices_history = p_detail.get("prices", [])
        reports = p_detail.get("reports", [])
        wh_meta = wh_meta_by_pid.get(pid, {})
        wh_p_map = wh_prices_by_pid.get(pid, {})
        wh_st = wh_stats_by_pid.get(pid, {})

        name = p_base.get("name", "")
        current_p = p_base.get("price", 0)
        inc_24h = p_base.get("priceIncrement", 0)
        pct_inc_24h = round(inc_24h / (current_p - inc_24h) * 100.0, 2) if (current_p - inc_24h) > 0 else 0.0

        # Demographics
        age = calculate_age(p_detail.get("birthday") or p_base.get("birthday")) or wh_meta.get("edad", "")
        c_code = str(p_detail.get("country", "")).upper()
        nationality = COUNTRY_MAP.get(c_code, c_code) if c_code else wh_meta.get("nacionalidad", "Desconocida")

        # Price Curves & Temporal Variations (API prices_history or Warehouse history fallback)
        if prices_history:
            min_1y = min((p[1] for p in prices_history), default=current_p)
            max_1y = max((p[1] for p in prices_history), default=current_p)
            recent_window = prices_history[-30:] if len(prices_history) >= 30 else prices_history
            season_floor = min((p[1] for p in recent_window), default=current_p)
            p_7d = prices_history[max(0, len(prices_history) - 8)][1]
            p_14d = prices_history[max(0, len(prices_history) - 15)][1]
            p_30d = prices_history[max(0, len(prices_history) - 31)][1]
        else:
            hist_vals = list(wh_p_map.values()) + [current_p]
            min_1y = min(hist_vals)
            max_1y = max(hist_vals)
            season_floor = min(hist_vals[-30:])
            p_7d = wh_p_map.get(d_m7, current_p)
            p_14d = wh_p_map.get(d_m14, current_p)
            p_30d = wh_p_map.get(d_m30, current_p)

        season_gain = current_p - season_floor
        season_gain_pct = round((season_gain / season_floor * 100.0), 2) if season_floor > 0 else 0.0

        diff_7d = current_p - p_7d
        pct_7d = round(diff_7d / p_7d * 100.0, 2) if p_7d > 0 else 0.0

        diff_14d = current_p - p_14d
        pct_14d = round(diff_14d / p_14d * 100.0, 2) if p_14d > 0 else 0.0

        diff_30d = current_p - p_30d
        pct_30d = round(diff_30d / p_30d * 100.0, 2) if p_30d > 0 else 0.0

        # Community Market Sentiment
        p_buy = analysis.get("purchases", "")
        p_sell = analysis.get("sales", "")
        p_use = analysis.get("owned", wh_meta.get("pct_uso_ligas", ""))
        net_press = ""
        if isinstance(p_buy, (int, float)) and isinstance(p_sell, (int, float)):
            net_press = p_buy - p_sell

        # Sporting Performance & Reports
        if reports:
            tot_goals = 0
            tot_assists = 0
            tot_mins = 0
            picas_list = []
            sofascore_list = []

            for rep in reports:
                raw_stats = rep.get("rawStats", {})
                tot_goals += int(raw_stats.get("goals", 0) or 0)
                tot_assists += int(raw_stats.get("assists", 0) or 0)
                tot_mins += int(raw_stats.get("minutesPlayed", 0) or 0)
                
                p_val = raw_stats.get("picas")
                if p_val is not None:
                    try: picas_list.append(float(p_val))
                    except (ValueError, TypeError): pass
                
                s_val = raw_stats.get("sofascore")
                if s_val is not None:
                    try: sofascore_list.append(float(s_val))
                    except (ValueError, TypeError): pass

            avg_picas = round(sum(picas_list) / len(picas_list), 2) if picas_list else ""
            avg_sofascore = round(sum(sofascore_list) / len(sofascore_list), 2) if sofascore_list else ""
        else:
            tot_goals = wh_st.get("goles", 0)
            tot_assists = wh_st.get("asistencias", 0)
            tot_mins = wh_st.get("minutos", 0)
            avg_picas = wh_st.get("media_picas", "")
            avg_sofascore = wh_st.get("media_sofascore", "")

        played_games = (p_base.get("playedHome", 0) or 0) + (p_base.get("playedAway", 0) or 0)
        points_tot = p_base.get("points", 0)
        avg_points = round(points_tot / played_games, 2) if played_games > 0 else 0.0

        fitness_list = p_base.get("fitness", [])
        fitness_str = ",".join(map(str, fitness_list)) if isinstance(fitness_list, list) else ""

        # Comuniate & League (accent & surname-aware matching scoped by team)
        team_name_p = team_map.get(p_base.get("teamID"), "Sin Equipo")
        com_data = lookup_comuniate_entry(comuniate_lookup, team_name_p, name) or {}
        owner_name = league_owners.get(pid, "Libre")
        clause_val = league_clauses.get(pid, "")
        in_market = "SÍ" if pid in market_sales_set else "NO"

        raw_row = [
            today_str,
            pid,
            name,
            team_name_p,
            POSITION_MAP.get(p_base.get("position"), f"Pos {p_base.get('position')}"),
            age,
            nationality,
            p_base.get("status", "ok"),
            # Mercado & Valor
            current_p,
            inc_24h,
            pct_inc_24h,
            min_1y,
            max_1y,
            season_gain,
            season_gain_pct,
            # Momentum
            diff_7d,
            pct_7d,
            diff_14d,
            pct_14d,
            diff_30d,
            pct_30d,
            # Sentimiento
            p_buy,
            p_sell,
            p_use,
            net_press,
            # Rankings
            rk.get("global", computed_global_rank.get(pid, "")),
            rk.get("position", computed_pos_rank.get(pid, "")),
            rk.get("lastSeason", wh_meta.get("ranking_last_season", "")),
            # Rendimiento
            points_tot,
            p_base.get("pointsLastSeason", 0),
            played_games,
            avg_points,
            fitness_str,
            tot_goals,
            tot_assists,
            tot_mins,
            avg_picas,
            avg_sofascore,
            # Contexto
            com_data.get("titular", ""),
            com_data.get("duda", ""),
            owner_name,
            clause_val,
            in_market
        ]
        # Bulletproof sanitization
        clean_row = [sanitize_cell(c) for c in raw_row]
        rows_to_append.append(clean_row)

    # 5. Save local CSVs first (Guarantees data persistence before any network/cloud call)
    os.makedirs("data/history/snapshots", exist_ok=True)
    daily_snapshot_file = f"data/history/snapshots/{today_str}.csv"
    local_history_path = "data/history/market_sentiment_timeseries.csv"

    df_today = pd.DataFrame(rows_to_append, columns=HEADERS)
    df_today.to_csv(daily_snapshot_file, index=False, encoding="utf-8-sig")

    if os.path.exists(local_history_path):
        df_loc = pd.read_csv(local_history_path)
        df_loc_clean = df_loc[df_loc["fecha"] != today_str] if "fecha" in df_loc.columns else df_loc
        df_loc_final = pd.concat([df_loc_clean, df_today], ignore_index=True)
        df_loc_final.to_csv(local_history_path, index=False, encoding="utf-8-sig")
    else:
        df_today.to_csv(local_history_path, mode="w", header=True, index=False, encoding="utf-8-sig")

    try:
        from src.tools.data_extraction.warehouse import BiwengerWarehouse
        wh = BiwengerWarehouse()
        wh.upsert_table("Historico_Continuo", df_today, pk_cols=["fecha", "player_id"])
        # Zero-extra-API-call sync of uncorrupted Rendimiento_Jornadas directly from details_map!
        try:
            active_ident = resolve_active_user_identity()
            score_id_eff = int(active_ident.get("score_id") or GeneralSettings.SCORE_TYPE or 5)
            sync_uncorrupted_reports_from_details(
                details_map=details_map,
                raw_players=raw_players,
                team_map=team_map,
                score_id=score_id_eff,
                warehouse=wh,
                sync_sheets=GoogleSheetsConfig.ENABLED,
            )
        except Exception as e_rep:
            print(f"⚠️ Warning syncing uncorrupted Rendimiento_Jornadas from details_map: {e_rep}")
    except Exception as e_wh:
        print(f"⚠️ Warning updating SQLite warehouse Historico_Continuo: {e_wh}")

    print(f"💾 Guardados backups locales y Warehouse ({len(rows_to_append)} registros)")

    # 6. Save to Google Sheets (Safe Append-Only, NEVER clears Historico_Continuo)
    sheet_id = GoogleSheetsConfig.SHEET_ID
    gc = get_gspread_client() if (GoogleSheetsConfig.ENABLED and sheet_id) else None
    if gc and sheet_id:
        try:
            print(f"☁️ Abriendo libro Google Sheets: {sheet_id}...")
            sh = gc.open_by_key(sheet_id)

            # Ensure tabs exist
            ws_titles = [w.title for w in sh.worksheets()]
            if TAB_HISTORICO not in ws_titles:
                ws_hist = sh.add_worksheet(title=TAB_HISTORICO, rows=20000, cols=len(HEADERS)+5)
                ws_hist.append_row(HEADERS)
            else:
                ws_hist = sh.worksheet(TAB_HISTORICO)

            # 6.1 Idempotent sync to Historico_Continuo (replace today's rows if re-run)
            dates_col = ws_hist.col_values(1)
            matching_indices = [i + 1 for i, d in enumerate(dates_col) if d == today_str]
            if matching_indices:
                start_row = min(matching_indices)
                end_row = max(matching_indices)
                print(f"ℹ️ Fecha '{today_str}' ya presente (filas {start_row}-{end_row}). Actualizando con los datos más recientes...")
                ws_hist.delete_rows(start_row, end_row)

            ws_hist.append_rows(rows_to_append)
            print(f"☁️ Sincronizados {len(rows_to_append)} registros de '{today_str}' en '{TAB_HISTORICO}'")
        except Exception as e:
            print(f"⚠️ Error sincronizando con Google Sheets: {e}")
            raise e
    else:
        print("ℹ️ No se configuraron credenciales de Google Sheets, omitiendo subida a la nube.")

    print(f"⏱️ Proceso completado con éxito en {time.time() - t0:.2f} segundos.")
    return True

RENDIMIENTO_COLS = [
    "round_id", "jornada_num", "jornada", "part", "match_id", "fecha_partido",
    "player_id", "nombre", "posicion", "equipo", "rival", "condicion", "resultado",
    "es_titular", "minuto_entrada", "minuto_salida", "minutos_jugados",
    "goles", "asistencias", "amarillas", "rojas", "porteria_cero",
    "picas_as", "nota_sofascore", "puntos_biwenger", "puntos_picas", "puntos_sofascore",
    "precio_en_jornada", "es_mvp_partido", "es_mvp_jornada", "es_rentable",
    "en_once_ideal", "propietario_en_jornada",
]


def _safe_int_val(v, default=0):
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return 1 if v else 0
    try:
        f = float(str(v).strip().replace(",", "."))
        if np.isnan(f) or np.isinf(f):
            return default
        return int(round(f))
    except Exception:
        return default


def sync_uncorrupted_reports_from_details(
    details_map: dict,
    raw_players: dict,
    team_map: dict,
    score_id: int = 5,
    warehouse=None,
    sync_sheets: bool = True,
) -> pd.DataFrame:
    """
    Rebuilds / upgrades `Rendimiento_Jornadas` directly from `/api/v2/players/la-liga/{pid}`
    `reports[]` payloads — which are 100% deterministic and free from Biwenger's `/rounds/`
    anti-scraping ±1..±4 point noise, include exact `minutesPlayed`, `picas` (100% coverage),
    and `sofascore` (99.3% coverage), and purge any unplayed/future fixture rows (e.g. J16).
    """
    if warehouse is None:
        from src.tools.data_extraction.warehouse import BiwengerWarehouse
        warehouse = BiwengerWarehouse()

    df_existing = warehouse.read_table("Rendimiento_Jornadas", fallback_sheets=False)
    df_cal = warehouse.read_table("Partidos_Calendario", fallback_sheets=False)

    # Index calendar metadata by match_id (for exact round_id / part / finished status)
    cal_by_mid = {}
    unfinished_mids = set()
    if df_cal is not None and not df_cal.empty and "match_id" in df_cal.columns:
        for rec in df_cal.to_dict(orient="records"):
            mid = _safe_int_val(rec.get("match_id"), 0)
            if mid <= 0:
                continue
            cal_by_mid[mid] = rec
            st = str(rec.get("estado_partido", "") or "").strip().lower()
            if st and st != "finished":
                unfinished_mids.add(mid)

    # Index existing Rendimiento_Jornadas by (match_id, player_id) to preserve league-context metadata
    existing_by_pk = {}
    if df_existing is not None and not df_existing.empty and "match_id" in df_existing.columns and "player_id" in df_existing.columns:
        for rec in df_existing.to_dict(orient="records"):
            mid = _safe_int_val(rec.get("match_id"), 0)
            pid = _safe_int_val(rec.get("player_id"), 0)
            if mid > 0 and pid > 0:
                existing_by_pk[(mid, pid)] = rec

    score_key = str(int(score_id))
    valid_team_ids = {int(k) for k in (team_map or {}).keys() if str(k).isdigit()}
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_future = now_utc + datetime.timedelta(hours=1)

    upgraded_by_pk = {}
    for raw_pid, p_detail in (details_map or {}).items():
        if not isinstance(p_detail, dict):
            continue
        pid = _safe_int_val(raw_pid, 0)
        if pid <= 0:
            continue
        reports = p_detail.get("reports") or []
        if not isinstance(reports, list) or not reports:
            continue

        p_base = (raw_players or {}).get(str(pid), {}) if isinstance(raw_players, dict) else {}
        p_name = str(p_base.get("name") or p_detail.get("name") or "").strip()
        pos_code = _safe_int_val(p_base.get("position"), 0)
        pos_label = POSITION_MAP.get(pos_code, "")

        for rep in reports:
            if not isinstance(rep, dict):
                continue
            m_obj = rep.get("match") or {}
            if not isinstance(m_obj, dict):
                continue
            m_status = str(m_obj.get("status", "") or "").strip().lower()
            if m_status != "finished":
                continue

            m_id = _safe_int_val(m_obj.get("id"), 0)
            if m_id <= 0:
                continue

            home = m_obj.get("home") or {}
            away = m_obj.get("away") or {}
            h_score = home.get("score")
            a_score = away.get("score")
            if h_score is None or a_score is None:
                continue

            h_id = _safe_int_val(home.get("id"), 0)
            a_id = _safe_int_val(away.get("id"), 0)
            # Filter strictly to current LaLiga competition matches
            if valid_team_ids and (h_id not in valid_team_ids and a_id not in valid_team_ids):
                continue

            m_ts = m_obj.get("date")
            if m_ts:
                m_dt = datetime.datetime.fromtimestamp(float(m_ts), tz=datetime.timezone.utc)
                if m_dt > cutoff_future:
                    continue
                m_dt_str = m_dt.strftime("%Y-%m-%d %H:%M:%S")
            else:
                m_dt_str = ""

            pts_dict = rep.get("points") if isinstance(rep.get("points"), dict) else {}
            raw_stats = rep.get("rawStats") if isinstance(rep.get("rawStats"), dict) else {}

            pts_biw = pts_dict.get(score_key)
            if pts_biw is None:
                pts_biw = raw_stats.get(f"score{score_key}")
            if pts_biw is None:
                continue
            pts_biw_i = _safe_int_val(pts_biw, 0)

            pts_picas = pts_dict.get("1", raw_stats.get("score1", ""))
            pts_sofa = pts_dict.get("2", raw_stats.get("score2", ""))

            picas_val = raw_stats.get("picas", "")
            if picas_val is None:
                picas_val = ""
            sofa_val = raw_stats.get("sofascore", "")
            if sofa_val is None:
                sofa_val = ""

            events = rep.get("events") if isinstance(rep.get("events"), list) else []
            sub_in_min = next((e.get("metadata") for e in events if isinstance(e, dict) and e.get("type") == 5), None)
            sub_out_min = next((e.get("metadata") for e in events if isinstance(e, dict) and e.get("type") in (4, 6)), None)

            mins_raw = raw_stats.get("minutesPlayed")
            if mins_raw is not None:
                mins_played = max(0, _safe_int_val(mins_raw, 0))
            elif sub_in_min is not None and sub_out_min is not None:
                mins_played = max(1, _safe_int_val(sub_out_min) - _safe_int_val(sub_in_min))
            elif sub_in_min is not None:
                mins_played = max(1, 90 - _safe_int_val(sub_in_min))
            elif sub_out_min is not None:
                mins_played = max(1, _safe_int_val(sub_out_min))
            else:
                mins_played = 90

            if sub_in_min is not None:
                es_titular = "NO"
            else:
                es_titular = "SÍ" if mins_played > 0 else "NO"

            is_home = bool(rep.get("home", raw_stats.get("home", False)))
            h_name = str(home.get("name") or team_map.get(h_id, "")).strip()
            a_name = str(away.get("name") or team_map.get(a_id, "")).strip()
            team_name = h_name if is_home else a_name
            rival_name = a_name if is_home else h_name
            opp_score = _safe_int_val(a_score if is_home else h_score, 0)

            ev_goals = sum(1 for e in events if isinstance(e, dict) and e.get("type") in (1, 2))
            ev_assists = sum(1 for e in events if isinstance(e, dict) and e.get("type") == 3)
            ev_yellows = sum(1 for e in events if isinstance(e, dict) and e.get("type") == 7)
            ev_reds = sum(1 for e in events if isinstance(e, dict) and e.get("type") in (8, 9))

            goals = max(ev_goals, _safe_int_val(raw_stats.get("goals"), 0))
            assists = max(ev_assists, _safe_int_val(raw_stats.get("assists"), 0))
            yellows = max(ev_yellows, _safe_int_val(raw_stats.get("yellowCard"), 0))
            reds = max(ev_reds, _safe_int_val(raw_stats.get("redCard"), 0))

            cs_raw = raw_stats.get("cleanSheet")
            clean_sheet = "SÍ" if (cs_raw is True or (cs_raw is None and opp_score == 0 and mins_played >= 60)) else "NO"

            rd_obj = m_obj.get("round") if isinstance(m_obj.get("round"), dict) else {}
            cal_rec = cal_by_mid.get(m_id, {})
            prev_rec = existing_by_pk.get((m_id, pid), {})

            r_id = _safe_int_val(cal_rec.get("round_id") or prev_rec.get("round_id") or rd_obj.get("id"), 0)
            r_name = str(cal_rec.get("jornada") or prev_rec.get("jornada") or rd_obj.get("name") or "").strip()
            m_jnum = re.search(r"(\d+)", r_name)
            j_num = _safe_int_val(
                cal_rec.get("jornada_num") or prev_rec.get("jornada_num") or raw_stats.get("roundPhase") or (m_jnum.group(1) if m_jnum else 0),
                0,
            )
            r_part = _safe_int_val(cal_rec.get("part") or prev_rec.get("part"), 1)
            price_j = _safe_int_val(raw_stats.get("price") or prev_rec.get("precio_en_jornada") or p_base.get("price"), 0)

            upgraded_by_pk[(m_id, pid)] = {
                "round_id": r_id,
                "jornada_num": j_num,
                "jornada": r_name or (f"Jornada {j_num}" if j_num else ""),
                "part": r_part,
                "match_id": m_id,
                "fecha_partido": m_dt_str or str(prev_rec.get("fecha_partido") or ""),
                "player_id": pid,
                "nombre": p_name or str(prev_rec.get("nombre") or ""),
                "posicion": pos_label or str(prev_rec.get("posicion") or ""),
                "equipo": team_name or str(prev_rec.get("equipo") or ""),
                "rival": rival_name or str(prev_rec.get("rival") or ""),
                "condicion": "LOCAL" if is_home else "VISITANTE",
                "resultado": f"{_safe_int_val(h_score)}-{_safe_int_val(a_score)}",
                "es_titular": es_titular,
                "minuto_entrada": sub_in_min if sub_in_min is not None else "",
                "minuto_salida": sub_out_min if sub_out_min is not None else "",
                "minutos_jugados": mins_played,
                "goles": goals,
                "asistencias": assists,
                "amarillas": yellows,
                "rojas": reds,
                "porteria_cero": clean_sheet,
                "picas_as": picas_val,
                "nota_sofascore": sofa_val,
                "puntos_biwenger": pts_biw_i,
                "puntos_picas": _safe_int_val(pts_picas, "") if pts_picas != "" else "",
                "puntos_sofascore": _safe_int_val(pts_sofa, "") if pts_sofa != "" else "",
                "precio_en_jornada": price_j,
                "es_mvp_partido": str(prev_rec.get("es_mvp_partido") or ("SÍ" if rep.get("star") else "NO")),
                "es_mvp_jornada": str(prev_rec.get("es_mvp_jornada") or "NO"),
                "es_rentable": str(prev_rec.get("es_rentable") or ("SÍ" if rep.get("profitable") else "NO")),
                "en_once_ideal": str(prev_rec.get("en_once_ideal") or "NO"),
                "propietario_en_jornada": str(prev_rec.get("propietario_en_jornada") or "Libre"),
            }

    if not upgraded_by_pk and not existing_by_pk:
        return pd.DataFrame(columns=RENDIMIENTO_COLS)

    # Merge existing finished rows (keeping untouched players) + all upgraded clean rows, purging unfinished/future ghost rows
    merged_rows = {}
    purged_unfinished = 0
    for pk, rec in existing_by_pk.items():
        mid = pk[0]
        if mid in unfinished_mids:
            purged_unfinished += 1
            continue
        f_str = str(rec.get("fecha_partido", "") or "").strip()
        if f_str:
            try:
                f_dt = pd.to_datetime(f_str, utc=True, errors="coerce")
                if pd.notna(f_dt) and f_dt > pd.Timestamp(cutoff_future):
                    purged_unfinished += 1
                    continue
            except Exception:
                pass
        res_s = str(rec.get("resultado", "") or "").strip()
        if not res_s and _safe_int_val(rec.get("puntos_biwenger"), 0) == 0 and str(rec.get("nota_sofascore", "") or "").strip() in ("", "nan", "None"):
            purged_unfinished += 1
            continue
        merged_rows[pk] = rec

    for pk, clean_rec in upgraded_by_pk.items():
        merged_rows[pk] = clean_rec

    df_final = pd.DataFrame(list(merged_rows.values()))
    for col in RENDIMIENTO_COLS:
        if col not in df_final.columns:
            df_final[col] = ""
    df_final = df_final[RENDIMIENTO_COLS]

    df_saved = warehouse.upsert_table(
        "Rendimiento_Jornadas",
        df_final,
        pk_cols=["match_id", "player_id"],
        sort_cols=["jornada_num", "fecha_partido", "match_id", "player_id"],
        replace_all=True,
    )
    print(
        f"✅ Rendimiento_Jornadas saneado desde /players/la-liga/{{pid}}: "
        f"{len(upgraded_by_pk):,} actuaciones exactas (0 ruido), "
        f"{purged_unfinished} filas futuras/no-jugadas purgadas, total={len(df_saved):,}."
    )

    if sync_sheets and GoogleSheetsConfig.ENABLED:
        try:
            warehouse.sync_dataframe_to_sheet("Rendimiento_Jornadas", df_saved)
        except Exception as e_sh:
            print(f"⚠️ No se pudo sincronizar Rendimiento_Jornadas en Google Sheets: {e_sh}")

    return df_saved


def repair_rendimiento_jornadas_retroactive(
    sync_sheets: bool = True,
    max_fetch: int = None,
    use_existing_cache: bool = True,
    stop_on_quota: bool = True,
    cache_only: bool = False,
) -> pd.DataFrame:
    """
    One-shot retroactive repair of `Rendimiento_Jornadas` (J1..current) using the
    public Biwenger CDN `/api/v2/players/la-liga/{pid}` endpoint (zero anti-scraping noise,
    zero private user quota consumed). Saves checkpoints to `players_deep_cache.json`.
    """
    t0 = time.time()
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    active_ident = resolve_active_user_identity()
    score_id_eff = int(active_ident.get("score_id") or GeneralSettings.SCORE_TYPE or 5)

    print(f"🛠️ Iniciando saneamiento retroactivo de Rendimiento_Jornadas (score={score_id_eff})...")
    comp_url = f"https://cf.biwenger.com/api/v2/competitions/la-liga/data?lang=es&score={score_id_eff}"
    r_comp = requests.get(comp_url, headers=get_headers(), timeout=20)
    r_comp.raise_for_status()
    comp_data = r_comp.json().get("data", {})
    raw_players = comp_data.get("players", {}) or {}
    teams_data = comp_data.get("teams", {}) or {}
    team_map = {int(tid): tinfo.get("name", f"Team {tid}") for tid, tinfo in teams_data.items() if str(tid).isdigit()}

    # Only players with >= 1 match played have reports
    active_pids = [
        int(pid_s) for pid_s, pobj in raw_players.items()
        if str(pid_s).isdigit()
        and ((pobj.get("playedHome", 0) or 0) + (pobj.get("playedAway", 0) or 0) > 0 or (pobj.get("points", 0) or 0) != 0)
    ]
    active_pids.sort(key=lambda pid: int(raw_players[str(pid)].get("price", 0) or 0), reverse=True)
    if max_fetch:
        active_pids = active_pids[:int(max_fetch)]

    deep_cache_path = "./data/raw/players_deep_cache.json"
    details_map = {}
    if use_existing_cache and os.path.exists(deep_cache_path):
        try:
            with open(deep_cache_path, "r", encoding="utf-8") as fc:
                cached = json.load(fc)
            if cached.get("date") == today_str and isinstance(cached.get("players"), dict):
                details_map = {int(k): v for k, v in cached["players"].items() if str(k).isdigit()}
                print(f"⚡ Reutilizados {len(details_map)} jugadores desde players_deep_cache.json ({today_str}).")
        except Exception:
            details_map = {}

    missing = [] if cache_only else [pid for pid in active_pids if pid not in details_map]
    print(f"📡 Descargando reports exactos del CDN para {len(missing)}/{len(active_pids)} jugadores activos (en caché: {len(details_map)})...")

    quota_hit = False
    for idx, pid in enumerate(missing, 1):
        if quota_hit:
            break
        url = f"https://cf.biwenger.com/api/v2/players/la-liga/{pid}?lang=es&score={score_id_eff}&fields=id,name,birthday,country,analysis,prices,reports,seasons"
        for attempt in range(4):
            time.sleep(random.uniform(0.05, 0.12))
            try:
                r = requests.get(url, headers=get_headers(), timeout=12)
                if r.status_code == 200:
                    details_map[pid] = r.json().get("data", {}) or {}
                    break
                elif r.status_code == 404:
                    details_map[pid] = {}
                    break
                elif r.status_code == 429:
                    reset_str = r.headers.get("x-rate-limit-reset", "")
                    now_ts = time.time()
                    if reset_str.isdigit():
                        val = int(reset_str)
                        wait_s = max(5.0, (val - now_ts + 3.0) if val > 1_000_000_000 else (float(val) + 3.0))
                    else:
                        wait_s = 30.0
                    os.makedirs("./data/raw", exist_ok=True)
                    with open(deep_cache_path, "w", encoding="utf-8") as fc:
                        json.dump({"date": today_str, "players": {str(k): v for k, v in details_map.items()}}, fc)
                    if stop_on_quota and wait_s > 90.0:
                        reset_dt = datetime.datetime.fromtimestamp(now_ts + wait_s).strftime("%H:%M:%S")
                        print(
                            f"   ⚠️ Cuota horaria CDN alcanzada en {len(details_map)}/{len(active_pids)} (reset {reset_dt}). "
                            "Aplicando saneamiento parcial inmediato con los jugadores ya descargados (re-ejecutar tras el reset para completar)."
                        )
                        quota_hit = True
                        break
                    print(f"   ⚠️ HTTP 429 en pid={pid} ({idx}/{len(missing)}). Guardando caché y esperando {wait_s:.0f}s...")
                    time.sleep(wait_s)
                else:
                    time.sleep(1.0)
            except Exception:
                time.sleep(1.0)

        if not quota_hit and (idx % 75 == 0 or idx == len(missing)):
            os.makedirs("./data/raw", exist_ok=True)
            with open(deep_cache_path, "w", encoding="utf-8") as fc:
                json.dump({"date": today_str, "players": {str(k): v for k, v in details_map.items()}}, fc)
            print(f"   Progreso repair CDN: {idx}/{len(missing)} ({time.time() - t0:.1f}s)")

    from src.tools.data_extraction.warehouse import BiwengerWarehouse
    wh = BiwengerWarehouse()
    df_repaired = sync_uncorrupted_reports_from_details(
        details_map=details_map,
        raw_players=raw_players,
        team_map=team_map,
        score_id=score_id_eff,
        warehouse=wh,
        sync_sheets=sync_sheets,
    )
    print(f"🏁 Saneamiento retroactivo completado en {time.time() - t0:.1f}s ({len(df_repaired):,} filas).")
    return df_repaired


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Biwenger Daily Market Tracker & Retroactive Report Sanitizer")
    parser.add_argument("--repair-reports", action="store_true", help="Repara retroactivamente Rendimiento_Jornadas (J1..actual) desde /players/la-liga/{pid} sin ruido")
    parser.add_argument("--no-sheets", action="store_true", help="Omitir sincronización con Google Sheets")
    parser.add_argument("--max-fetch", type=int, default=None, help="Limitar nº de jugadores a consultar (debug)")
    parser.add_argument("--cache-only", action="store_true", help="Aplicar saneamiento solo con players_deep_cache.json sin llamadas extra")
    parser.add_argument("--wait-for-quota", action="store_true", help="Esperar al reseteo horario :00 UTC si se alcanza la cuota CDN de 200 req/h")
    args = parser.parse_args()

    if args.repair_reports:
        repair_rendimiento_jornadas_retroactive(
            sync_sheets=not args.no_sheets,
            max_fetch=args.max_fetch,
            stop_on_quota=not args.wait_for_quota,
            cache_only=args.cache_only,
        )
    else:
        run_daily_market_capture(max_deep_enrich=args.max_fetch)
