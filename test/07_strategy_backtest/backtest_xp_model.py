"""
Walk-Forward Out-of-Sample Backtester for ExpectedPointsEngine (`backtest_xp_model.py`)
=======================================================================================
Strictly causal (zero lookahead) evaluation of `xP` predictions across all finished rounds
in the local SQLite Data Warehouse (`Rendimiento_Jornadas`, `Partidos_Calendario`,
`Historico_Continuo`, `Alineaciones_Jornadas`).

Evaluates both V1 legacy heuristics vs V2 `ExpectedPointsEngine` across:
  1. Player-level accuracy (`Pearson r`, `Spearman rho`, `MAE`, `RMSE`, `Bias`)
  2. Position calibration (`GK` Home vs Away, `DF`, `MF`, `FW`)
  3. High-xP buckets & Optimizer's Curse (Top-20% selected players -> Real Points Won!)
  4. All 15 managers' real XI totals (`Alineaciones_Jornadas`) & Dani SR round-by-round
  5. Split-round (`J23`) zeroing accuracy

Run:
    .venv/bin/python test/07_strategy_backtest/backtest_xp_model.py
"""

from __future__ import annotations

import os
import sys
import json
from pathlib import Path
from typing import Dict, List, Any, Tuple

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd

from src.tools.data_extraction.warehouse import BiwengerWarehouse
from src.tools.strategy_engine.xp_model import (
    ExpectedPointsEngine,
    normalize_position,
    _norm_team,
    _parse_win_prob,
)
from src.utils.numeric import safe_num


def _pearson(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3 or np.std(x) < 1e-9 or np.std(y) < 1e-9:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3:
        return 0.0
    rx = pd.Series(x).rank().to_numpy(dtype=float)
    ry = pd.Series(y).rank().to_numpy(dtype=float)
    return _pearson(rx, ry)


def _compute_legacy_v1_xp(
    df_market_today: pd.DataFrame,
    df_reports_past: pd.DataFrame,
    df_calendar: pd.DataFrame,
    target_jornada_num: int,
) -> pd.DataFrame:
    """Replicates pre-upgrade v1 ExpectedPointsEngine logic for apples-to-apples comparison."""
    mkt = df_market_today.copy()
    mkt["player_id"] = pd.to_numeric(mkt["player_id"], errors="coerce").fillna(0).astype(int)
    mkt = mkt[mkt["player_id"] > 0].drop_duplicates(subset=["player_id"], keep="last")
    mkt["natural_pos"] = mkt["posicion"].apply(normalize_position)
    mkt = mkt[mkt["natural_pos"].isin(["GK", "DF", "MF", "FW"])].copy()

    hist_stats: Dict[int, Tuple[float, float, float, float, float, float]] = {}
    if df_reports_past is not None and not df_reports_past.empty:
        rep = df_reports_past.copy()
        rep["player_id"] = pd.to_numeric(rep["player_id"], errors="coerce").fillna(0).astype(int)
        rep["puntos_biwenger"] = pd.to_numeric(rep["puntos_biwenger"], errors="coerce").fillna(0.0)
        rep["puntos_sofascore"] = pd.to_numeric(
            rep["puntos_sofascore"] if "puntos_sofascore" in rep.columns else 0.0, errors="coerce"
        ).fillna(0.0)
        rep["minutos_jugados"] = pd.to_numeric(rep["minutos_jugados"], errors="coerce").fillna(0.0)
        rep["es_titular_num"] = rep["es_titular"].astype(str).str.upper().isin(["1", "TRUE", "SÍ", "SI"]).astype(float)
        if "fecha_partido" in rep.columns:
            rep = rep.sort_values("fecha_partido", kind="mergesort")

        acc_rec, acc_st, acc_sub, acc_all = {}, {}, {}, {}
        for pid, pt, sf, mn, tt in zip(
            rep["player_id"].values, rep["puntos_biwenger"].values,
            rep["puntos_sofascore"].values, rep["minutos_jugados"].values, rep["es_titular_num"].values
        ):
            pid_i = int(pid)
            if pid_i <= 0:
                continue
            acc_rec.setdefault(pid_i, []).append((float(mn), float(tt)))
            if float(mn) > 0:
                blended = 0.85 * float(pt) + 0.15 * (float(sf) if float(sf) != 0.0 else float(pt))
                acc_all.setdefault(pid_i, []).append(blended)
                if float(tt) > 0.5 or float(mn) >= 45.0:
                    acc_st.setdefault(pid_i, []).append(blended)
                else:
                    acc_sub.setdefault(pid_i, []).append(blended)

        for pid_i, rl in acc_rec.items():
            r3 = rl[-3:]
            rec_st = sum(t for _, t in r3) / len(r3)
            rec_sb = sum(1.0 for m, t in r3 if m > 0 and t == 0) / len(r3)
            bl = acc_all.get(pid_i, [])
            st = acc_st.get(pid_i, [])
            sb = acc_sub.get(pid_i, [])
            if st:
                cs = [float(np.clip(v, -2.0, 12.5)) for v in st] if len(st) <= 3 else st
                w = np.exp(np.linspace(-1.0, 0.0, len(cs)))
                ema_st = float(np.dot(cs, w) / w.sum())
            else:
                ema_st = 0.0
            ema_sub = float(np.clip(sum(sb) / len(sb), 0.8, 5.0)) if sb else float(np.clip(ema_st * 0.42 if ema_st > 0 else 1.6, 1.2, 4.2))
            hist_stats[pid_i] = (float(len(st)), float(len(bl)), ema_st, ema_sub, rec_st, max(0.20, rec_sb))

    team_ctx: Dict[str, Tuple[bool, float, float, float]] = {}
    if df_calendar is not None and not df_calendar.empty:
        cal_j = df_calendar[pd.to_numeric(df_calendar["jornada_num"], errors="coerce") == int(target_jornada_num)]
        for _, r in cal_j.iterrows():
            st_l = str(r.get("estado_partido", "") or "").lower()
            if st_l in ("postponed", "aplazado", "suspended", "cancelled"):
                continue
            loc = _norm_team(r.get("local", ""))
            vis = _norm_team(r.get("visitante", ""))
            p1 = _parse_win_prob(r.get("prob_local_1"), 0.42)
            p2 = _parse_win_prob(r.get("prob_visitante_2"), 0.30)
            xgl = safe_num(r.get("xg_local_eci"), 0.0) or float(np.clip(0.75 + 1.80 * p1, 0.70, 2.50))
            xgv = safe_num(r.get("xg_visitante_eci"), 0.0) or float(np.clip(0.65 + 1.80 * p2, 0.60, 2.40))
            if loc:
                team_ctx[loc] = (True, p1, xgl, xgv)
            if vis:
                team_ctx[vis] = (False, p2, xgv, xgl)

    log1p_14 = float(np.log1p(14.0))
    rows = []
    for _, r in mkt.iterrows():
        pid = int(r["player_id"])
        pos = str(r["natural_pos"])
        eq = _norm_team(r.get("equipo", ""))
        precio = safe_num(r.get("precio"), 150_000.0) or 150_000.0
        pts_ly = safe_num(r.get("puntos_last_season"), 0.0)
        price_prior = 2.0 + 4.4 * (float(np.log1p(max(0.0, precio - 150_000.0) / 1_200_000.0)) / log1p_14)
        prior_st = (0.55 * price_prior + 0.45 * min(8.5, max(2.2, pts_ly / 33.0))) if pts_ly > 30 else price_prior
        n_st, n_ap, ema_st, ema_sub, rec_st, rec_sb = hist_stats.get(pid, (0.0, 0.0, 0.0, 1.6, 0.0, 0.25))
        if n_st > 0:
            w = n_st / (n_st + 4.5)
            exp_st = w * ema_st + (1.0 - w) * prior_st
        else:
            exp_st = prior_st
        p_st = (0.65 * rec_st + 0.35 * min(0.90, max(0.05, precio / 6_000_000.0))) if n_ap > 0 else min(0.85, max(0.05, (precio - 250_000.0) / 4_500_000.0))
        p_sub = 0.0 if pos == "GK" else rec_sb * min(1.0, max(0.25, precio / 2_500_000.0))
        is_home, wp, xgf, xga = team_ctx.get(eq, (True, 0.38, 1.25, 1.25))
        home_adj = 1.05 if is_home else 0.96
        cs = float(np.exp(-max(0.3, xga)))
        if pos in ("GK", "DF"):
            mm = home_adj * (0.88 + 0.22 * wp + 0.20 * (cs - 0.28))
        elif pos == "FW":
            mm = home_adj * (0.86 + 0.18 * wp + 0.15 * (xgf - 1.25))
        else:
            mm = home_adj * (0.86 + 0.20 * wp + 0.12 * (xgf - 1.25))
        mm = float(np.clip(mm, 0.78, 1.28))
        xp_val = float(np.clip((p_st * exp_st + (1.0 - p_st) * p_sub * ema_sub) * mm, 0.0, 13.5))
        rows.append({"player_id": pid, "xp_v1": round(xp_val, 4), "exp_st_v1": round(exp_st * mm, 4)})
    return pd.DataFrame(rows)


def run_walk_forward_xp_backtest(
    db_path: str | None = None,
    report_path: str = "data/backtest/xp_backtest_report.md",
    verbose: bool = True,
) -> Dict[str, Any]:
    wh = BiwengerWarehouse(db_path=db_path) if db_path else BiwengerWarehouse()
    df_rep = wh.read_table("Rendimiento_Jornadas", fallback_sheets=False)
    df_cal = wh.read_table("Partidos_Calendario", fallback_sheets=False)
    df_hist = wh.read_table("Historico_Continuo", fallback_sheets=False)
    df_lin = wh.read_table("Alineaciones_Jornadas", fallback_sheets=False)

    if df_rep.empty:
        raise RuntimeError("Rendimiento_Jornadas está vacío en el Data Warehouse local.")

    df_rep["player_id"] = pd.to_numeric(df_rep["player_id"], errors="coerce").fillna(0).astype(int)
    df_rep["jornada_num"] = pd.to_numeric(df_rep["jornada_num"], errors="coerce").fillna(0).astype(int)
    df_rep["puntos_biwenger"] = pd.to_numeric(df_rep["puntos_biwenger"], errors="coerce").fillna(0.0)
    df_rep["minutos_jugados"] = pd.to_numeric(df_rep["minutos_jugados"], errors="coerce").fillna(0.0)
    df_rep["es_titular_num"] = df_rep["es_titular"].astype(str).str.upper().isin(["1", "TRUE", "SÍ", "SI"]).astype(float)
    df_rep["fecha_dt"] = pd.to_datetime(df_rep["fecha_partido"], errors="coerce")
    df_rep = df_rep[df_rep["fecha_dt"].notna()].sort_values("fecha_dt").reset_index(drop=True)

    if not df_hist.empty and "fecha" in df_hist.columns:
        df_hist["fecha_str"] = df_hist["fecha"].astype(str).str[:10]
        hist_dates = sorted(df_hist["fecha_str"].unique())
    else:
        hist_dates = []

    xp_engine = ExpectedPointsEngine()

    # Evaluate regular rounds J3..J15 (need >= 2 past rounds for meaningful history) + split round J23
    available_rounds = sorted(int(j) for j in df_rep["jornada_num"].unique() if j >= 3)
    regular_rounds = [j for j in available_rounds if j <= 20]
    split_rounds = [j for j in available_rounds if j > 20]

    eval_records: List[Dict[str, Any]] = []
    manager_xi_records: List[Dict[str, Any]] = []
    past_v2_preds: List[float] = []
    past_actuals: List[float] = []

    for j in regular_rounds:
        rep_j = df_rep[df_rep["jornada_num"] == j].copy()
        if len(rep_j) < 50:
            continue
        first_kickoff = rep_j["fecha_dt"].min()
        ko_date_str = first_kickoff.strftime("%Y-%m-%d")

        # Strictly causal past reports: fecha_partido < first_kickoff
        rep_past = df_rep[df_rep["fecha_dt"] < first_kickoff].copy()
        if len(rep_past) < 100:
            continue

        # Strictly causal market snapshot on or immediately before kickoff date
        mkt_snap = pd.DataFrame()
        if hist_dates:
            valid_d = [d for d in hist_dates if d <= ko_date_str]
            snap_d = valid_d[-1] if valid_d else hist_dates[0]
            mkt_snap = df_hist[df_hist["fecha_str"] == snap_d].copy()
        if mkt_snap.empty:
            # Construct minimal causal market frame from past reports + current round price
            mkt_snap = rep_j[["player_id", "nombre", "equipo", "posicion", "precio_en_jornada"]].drop_duplicates("player_id").rename(
                columns={"precio_en_jornada": "precio"}
            )
            mkt_snap["estado"] = "ok"

        # Fit causal online calibrator strictly on prior rounds (J' < J)
        xp_engine_raw = ExpectedPointsEngine()
        xp_v2_raw_df = xp_engine_raw.compute_xp_table(
            df_market_today=mkt_snap,
            df_reports_past=rep_past,
            df_calendar=df_cal,
            target_jornada_num=j,
            df_comuniate_round=None,  # Pure leak-free comparison without post-match Comuniate!
        )

        xp_engine.fit_causal_calibrator(np.array(past_v2_preds, dtype=float), np.array(past_actuals, dtype=float))
        xp_v2_cal_df = xp_engine.compute_xp_table(
            df_market_today=mkt_snap,
            df_reports_past=rep_past,
            df_calendar=df_cal,
            target_jornada_num=j,
            df_comuniate_round=None,
        )

        xp_v1_df = _compute_legacy_v1_xp(
            df_market_today=mkt_snap,
            df_reports_past=rep_past,
            df_calendar=df_cal,
            target_jornada_num=j,
        )

        v2_raw_map = xp_v2_raw_df.set_index("player_id").to_dict(orient="index") if not xp_v2_raw_df.empty else {}
        v2_cal_map = xp_v2_cal_df.set_index("player_id").to_dict(orient="index") if not xp_v2_cal_df.empty else {}
        v1_map = xp_v1_df.set_index("player_id").to_dict(orient="index") if not xp_v1_df.empty else {}

        # Match actual starters (mins >= 45) for apples-to-apples starter point prediction quality
        # AND all players who played (> 0 mins) for full-squad calibration
        for _, r in rep_j.iterrows():
            pid = int(r["player_id"])
            v2r = v2_raw_map.get(pid)
            v2c = v2_cal_map.get(pid)
            v1 = v1_map.get(pid)
            if not v2r or not v1:
                continue
            act_pts = float(r["puntos_biwenger"])
            mins = float(r["minutos_jugados"])
            is_starter = (float(r["es_titular_num"]) > 0.5 or mins >= 45.0)
            pos = normalize_position(r.get("posicion", v2r.get("natural_pos", "")))
            cond = str(r.get("condicion", "") or "").upper()
            pred_v1 = float(v1["xp_v1"])
            pred_v2_raw = float(v2r["xp_base"])
            pred_v2_cal = float(v2c["xp_base"]) if v2c else pred_v2_raw

            eval_records.append({
                "jornada": j,
                "player_id": pid,
                "nombre": str(r.get("nombre", "")),
                "pos": pos,
                "cond": cond,
                "is_starter": is_starter,
                "mins": mins,
                "actual": act_pts,
                "pred_v1": pred_v1,
                "pred_v2_raw": pred_v2_raw,
                "pred_v2_cal": pred_v2_cal,
                "p_start_v2": float(v2r.get("p_start", 0.0)),
            })
            if is_starter and float(v2r.get("p_start", 0.0)) >= 0.45:
                past_v2_preds.append(pred_v2_raw)
                past_actuals.append(act_pts)

        # Evaluate real 15 managers' lineups (`Alineaciones_Jornadas`) for round j (dedup split parts keeping part=1)
        if not df_lin.empty and "jornada_num" in df_lin.columns:
            lin_j = df_lin[pd.to_numeric(df_lin["jornada_num"], errors="coerce") == j].copy()
            if "part" in lin_j.columns:
                lin_j["_p_num"] = pd.to_numeric(lin_j["part"], errors="coerce").fillna(1)
                lin_j = lin_j.sort_values("_p_num").drop_duplicates(subset=["manager"], keep="first")
            act_by_pid = rep_j.groupby("player_id")["puntos_biwenger"].sum().to_dict()
            for _, lr in lin_j.iterrows():
                raw_ids = str(
                    lr.get("titulares_ids", "")
                    or lr.get("jugadores_ids", "")
                    or lr.get("plantilla_ids", "")
                    or ""
                )
                try:
                    pids_xi = [int(x) for x in json.loads(raw_ids)] if raw_ids.startswith("[") else [
                        int(float(x.strip())) for x in raw_ids.split(",") if x.strip()
                    ]
                except Exception:
                    continue
                if len(pids_xi) < 8:
                    continue
                p_v1_xi = sum(float(v1_map.get(p, {}).get("xp_v1", 0.0)) for p in pids_xi)
                p_v2_xi = sum(float(v2_raw_map.get(p, {}).get("xp_best", 0.0)) for p in pids_xi)
                p_v2c_xi = sum(float(v2_cal_map.get(p, {}).get("xp_best", 0.0)) for p in pids_xi)
                real_xi = safe_num(lr.get("puntos_jornada"), None)
                if real_xi is None or real_xi == 0:
                    real_xi = sum(float(act_by_pid.get(p, 0.0)) for p in pids_xi)
                manager_xi_records.append({
                    "jornada": j,
                    "manager": str(lr.get("manager", lr.get("usuario", ""))),
                    "real_pts": float(real_xi),
                    "pred_v1_xi": round(p_v1_xi, 1),
                    "pred_v2_xi": round(p_v2_xi, 1),
                    "pred_v2_cal_xi": round(p_v2c_xi, 1),
                })

    df_ev = pd.DataFrame(eval_records)
    df_st = df_ev[df_ev["is_starter"]].copy()

    def _metrics(df_in: pd.DataFrame, col: str) -> Dict[str, float]:
        p = df_in[col].to_numpy(dtype=float)
        y = df_in["actual"].to_numpy(dtype=float)
        err = p - y
        return {
            "n": int(len(df_in)),
            "r": round(_pearson(p, y), 4),
            "rho": round(_spearman(p, y), 4),
            "mae": round(float(np.mean(np.abs(err))), 3),
            "rmse": round(float(np.sqrt(np.mean(err ** 2))), 3),
            "bias": round(float(np.mean(err)), 3),
            "mean_pred": round(float(np.mean(p)), 3),
            "mean_actual": round(float(np.mean(y)), 3),
        }

    m_all_v1 = _metrics(df_ev, "pred_v1")
    m_all_v2 = _metrics(df_ev, "pred_v2_raw")
    m_all_v2c = _metrics(df_ev, "pred_v2_cal")
    m_st_v1 = _metrics(df_st, "pred_v1")
    m_st_v2 = _metrics(df_st, "pred_v2_raw")
    m_st_v2c = _metrics(df_st, "pred_v2_cal")

    # Optimizer's Curse test: per round, select top 20% starters by pred_v1 vs pred_v2_raw vs pred_v2_cal!
    def _top_decile_eval(col: str, frac: float = 0.20) -> Dict[str, float]:
        sel_rows = []
        for _, grp in df_st.groupby("jornada"):
            k = max(5, int(round(len(grp) * frac)))
            sel_rows.append(grp.nlargest(k, col))
        sub = pd.concat(sel_rows, ignore_index=True)
        bias_per_p = float((sub[col] - sub["actual"]).mean())
        return {
            "mean_pred": round(float(sub[col].mean()), 3),
            "mean_real_actual": round(float(sub["actual"].mean()), 3),
            "bias_per_xi": round(bias_per_p * 11.0, 2),
            "real_xi_11": round(float(sub["actual"].mean()) * 11.0, 2),
        }

    opt_v1 = _top_decile_eval("pred_v1")
    opt_v2 = _top_decile_eval("pred_v2_raw")
    opt_v2c = _top_decile_eval("pred_v2_cal")

    # GK Home vs Away check
    gk_df = df_st[df_st["pos"] == "GK"]
    gk_split = {}
    for c_lbl in ("LOCAL", "VISITANTE"):
        sg = gk_df[gk_df["cond"] == c_lbl]
        if not sg.empty:
            gk_split[c_lbl] = {
                "n": len(sg),
                "real": round(float(sg["actual"].mean()), 2),
                "v1": round(float(sg["pred_v1"].mean()), 2),
                "v2": round(float(sg["pred_v2_raw"].mean()), 2),
            }

    # Split round (J23) sanity check
    split_check = {}
    for sj in split_rounds:
        cal_sj = df_cal[pd.to_numeric(df_cal["jornada_num"], errors="coerce") == sj]
        if cal_sj.empty or hist_dates == []:
            continue
        rep_sj = df_rep[df_rep["jornada_num"] == sj]
        ko_sj = rep_sj["fecha_dt"].min()
        rep_past_sj = df_rep[df_rep["fecha_dt"] < ko_sj]
        valid_d = [d for d in hist_dates if d <= ko_sj.strftime("%Y-%m-%d")]
        mkt_sj = df_hist[df_hist["fecha_str"] == (valid_d[-1] if valid_d else hist_dates[0])].copy()
        v1_sj = _compute_legacy_v1_xp(mkt_sj, rep_past_sj, df_cal, sj)
        v2_sj = ExpectedPointsEngine().compute_xp_table(mkt_sj, rep_past_sj, df_cal, sj)
        playing_teams = set(cal_sj["local"].apply(_norm_team)) | set(cal_sj["visitante"].apply(_norm_team))
        # For genuine multi-month split rounds (e.g. J23 Supercopa Dec vs Feb, med - min >= 25d)
        if "fecha_hora" in cal_sj.columns:
            fd_sj = pd.to_datetime(cal_sj["fecha_hora"], errors="coerce")
            if fd_sj.notna().sum() >= 4 and (fd_sj.median() - fd_sj.min()).days >= 25:
                cal_active = cal_sj[fd_sj <= (fd_sj.min() + pd.Timedelta(days=7))]
                playing_teams = set(cal_active["local"].apply(_norm_team)) | set(cal_active["visitante"].apply(_norm_team))
        non_playing_v1 = v1_sj.merge(mkt_sj[["player_id", "equipo"]], on="player_id")
        non_playing_v1 = non_playing_v1[~non_playing_v1["equipo"].apply(_norm_team).isin(playing_teams)]
        non_playing_v2 = v2_sj[~v2_sj["equipo"].apply(_norm_team).isin(playing_teams)]
        split_check[f"J{sj}"] = {
            "playing_teams": len(playing_teams),
            "non_playing_mean_xp_v1": round(float(non_playing_v1["xp_v1"].mean()), 2) if not non_playing_v1.empty else 0.0,
            "non_playing_mean_xp_v2": round(float(non_playing_v2["xp_best"].mean()), 2) if not non_playing_v2.empty else 0.0,
        }

    # Manager XI summary + Dani SR round-by-round
    df_mxi = pd.DataFrame(manager_xi_records)
    xi_summary = {}
    dani_rounds_md = []
    if not df_mxi.empty:
        for col, lbl in [("pred_v1_xi", "v1"), ("pred_v2_xi", "v2_raw"), ("pred_v2_cal_xi", "v2_cal")]:
            err = df_mxi[col] - df_mxi["real_pts"]
            xi_summary[lbl] = {
                "n_xis": len(df_mxi),
                "mae": round(float(np.mean(np.abs(err))), 2),
                "rmse": round(float(np.sqrt(np.mean(err ** 2))), 2),
                "bias": round(float(np.mean(err)), 2),
                "r": round(_pearson(df_mxi[col].to_numpy(), df_mxi["real_pts"].to_numpy()), 4),
            }
        dani_xi = df_mxi[df_mxi["manager"].str.contains("Dani", case=False, na=False)].sort_values("jornada")
        for _, dr in dani_xi.iterrows():
            dani_rounds_md.append(
                f"| J{int(dr['jornada'])} | {dr['real_pts']:.0f} | {dr['pred_v1_xi']:.1f} ({dr['pred_v1_xi']-dr['real_pts']:+.1f}) "
                f"| {dr['pred_v2_xi']:.1f} ({dr['pred_v2_xi']-dr['real_pts']:+.1f}) | {dr['pred_v2_cal_xi']:.1f} ({dr['pred_v2_cal_xi']-dr['real_pts']:+.1f}) |"
            )

    summary = {
        "rounds_evaluated": regular_rounds,
        "all_played": {"v1": m_all_v1, "v2_raw": m_all_v2, "v2_cal": m_all_v2c},
        "starters": {"v1": m_st_v1, "v2_raw": m_st_v2, "v2_cal": m_st_v2c},
        "optimizers_curse_top20": {"v1": opt_v1, "v2_raw": opt_v2, "v2_cal": opt_v2c},
        "gk_home_vs_away": gk_split,
        "split_round_check": split_check,
        "manager_xis": xi_summary,
    }

    # Build Markdown report
    os.makedirs(os.path.dirname(report_path) or ".", exist_ok=True)
    lines = [
        "# Backtest Walk-Forward de Puntos Proyectados (`xP`) — V1 Legacy vs V2 Calibrado",
        "",
        f"- **Jornadas regulares evaluadas (estrictamente causal, sin fuga Comuniate):** `J{min(regular_rounds)}–J{max(regular_rounds)}` (`N={len(df_ev):,}` actuaciones, `{len(df_st):,}` titulares)",
        "",
        "## 1. Precisión Global Fuera de Muestra (Titulares)",
        "| Modelo | Pearson `r` | Spearman `rho` | MAE | RMSE | Sesgo medio |",
        "|---|---:|---:|---:|---:|---:|",
        f"| V1 Legacy | `{m_st_v1['r']:.4f}` | `{m_st_v1['rho']:.4f}` | `{m_st_v1['mae']:.3f}` | `{m_st_v1['rmse']:.3f}` | `{m_st_v1['bias']:+.3f}` |",
        f"| **V2 Raw (`score5+SofaScore+GK+Rival`)** | **`{m_st_v2['r']:.4f}`** | **`{m_st_v2['rho']:.4f}`** | **`{m_st_v2['mae']:.3f}`** | **`{m_st_v2['rmse']:.3f}`** | **`{m_st_v2['bias']:+.3f}`** |",
        f"| **V2 + Calibrador Causal Ridge** | **`{m_st_v2c['r']:.4f}`** | **`{m_st_v2c['rho']:.4f}`** | **`{m_st_v2c['mae']:.3f}`** | **`{m_st_v2c['rmse']:.3f}`** | **`{m_st_v2c['bias']:+.3f}`** |",
        "",
        "## 2. Test del *Optimizer's Curse* (Top-20% Titulares Seleccionados por Jornada)",
        "| Modelo | Media Predicha | Media REAL | Sesgo por XI (11 jug.) | Puntos REALES / XI |",
        "|---|---:|---:|---:|---:|",
        f"| V1 Legacy | `{opt_v1['mean_pred']:.3f}` | `{opt_v1['mean_real_actual']:.3f}` | `{opt_v1['bias_per_xi']:+.2f}` | `{opt_v1['real_xi_11']:.2f}` |",
        f"| **V2 Raw** | `{opt_v2['mean_pred']:.3f}` | **`{opt_v2['mean_real_actual']:.3f}`** | **`{opt_v2['bias_per_xi']:+.2f}`** | **`{opt_v2['real_xi_11']:.2f}`** |",
        f"| **V2 Calibrado** | `{opt_v2c['mean_pred']:.3f}` | **`{opt_v2c['mean_real_actual']:.3f}`** | **`{opt_v2c['bias_per_xi']:+.2f}`** | **`{opt_v2c['real_xi_11']:.2f}`** |",
        "",
        "## 3. Calibración de Porteros (`GK` Local vs Visitante)",
        f"```json\n{json.dumps(gk_split, indent=2, ensure_ascii=False)}\n```",
        "",
        "## 4. Validación Jornada Partida (`J23`)",
        f"```json\n{json.dumps(split_check, indent=2, ensure_ascii=False)}\n```",
    ]
    if xi_summary:
        lines += [
            "",
            "## 5. Onces Reales de los 15 Mánagers (`Alineaciones_Jornadas`)",
            "| Modelo | N Onces | Pearson `r` | MAE (pts/XI) | RMSE | Sesgo medio (pts/XI) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for lbl, nm in [("v1", "V1 Legacy"), ("v2_raw", "V2 Raw"), ("v2_cal", "V2 Calibrado")]:
            x = xi_summary[lbl]
            lines.append(f"| {nm} | {x['n_xis']} | `{x['r']:.4f}` | `{x['mae']:.2f}` | `{x['rmse']:.2f}` | `{x['bias']:+.2f}` |")
    if dani_rounds_md:
        lines += [
            "",
            "## 6. Dani SR Jornada a Jornada (Predicho vs Real)",
            "| Jornada | Real | V1 (err) | V2 Raw (err) | V2 Cal (err) |",
            "|---|---:|---:|---:|---:|",
        ] + dani_rounds_md

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    if verbose:
        print("\n".join(lines))
        print(f"\n💾 Reporte guardado en: {report_path}")
    return summary


if __name__ == "__main__":
    run_walk_forward_xp_backtest()
