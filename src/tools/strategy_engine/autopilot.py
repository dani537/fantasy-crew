"""
Autonomous Competitive Strategy & Autopilot Engine (`AutopilotRunner` v3)
=========================================================================
Executes the Two-Speed Quantitative MILP + Microeconomic NPV + Stateful Memory cycle:
1. Auto-discovers user/league identity & official rules (`LeagueRulesEngine` + `RoundPhaseContext`).
2. Overlays real-time `<12s` live state (`FastDeltaRefresh`: live balance, real `offer_id`s,
   currently listed slots, 5-day clause locks, and live injury/suspension statuses).
3. Loads persistent cross-session directives & theses (`StrategyMemoryLedger`).
4. Runs `ExpectedPointsEngine`, `CausalEFRPredictor`, and `PortfolioOptimizer` v3
   (dynamic replacement cost, 6-round calendar NPV, `<= 5` market slots, 48h clause freeze).
5. Enforces Guardrails v3 (`validate_autopilot_plan_v2`) and executes according to mode:
   - `DRY_RUN`: 0 live mutations, full telemetry + executive briefing.
   - `SEMI_AUTO`:
       * Autonomous (always notifying user): Top-K (`<=5`) market listings, optimal market bids,
         minor flip/patch sales (`< IMPORTANT_SALE_MIN_EUR`), pre-kickoff solvency rescue, and MILP XI.
       * Human-Only (queued in `Decisiones_Pendientes` for `/aprobar <ID>`): ALL release clauses,
         ALL defensive shields, and ALL important/core sales (`FRANCHISE_CORE`, `STRUCTURAL_STARTER`, `>= 4M€`).
   - `FULL_AUTO`: 100% autonomous execution of all guardrail-approved operations.
6. Dispatches dual notifications via **HTML Email** and **Telegram Bot** (`NotificationHub`).
"""

import os
import json
import datetime
from typing import Dict, List, Any, Optional, Set, Tuple
import pandas as pd

from src.config import (
    StrategySettings,
    GeneralSettings,
    GoogleSheetsConfig,
    resolve_active_user_identity,
)
from src.tools.data_extraction.fast_delta_refresh import FastDeltaRefresh
from src.tools.strategy_engine.league_rules import LeagueRulesEngine, RoundPhaseContext
from src.tools.strategy_engine.xp_model import ExpectedPointsEngine
from src.tools.strategy_engine.auction_model import AuctionBidModel
from src.tools.strategy_engine.clause_sniper import ClauseSniper
from src.tools.strategy_engine.strategy_memory import (
    StrategyMemoryLedger,
    _now_local,
    _resolve_git_version_info,
)
from src.tools.strategy_engine.portfolio_optimizer import PortfolioOptimizer
from src.tools.strategy_engine.posture_controller import StandingsPostureController
from src.tools.strategy_engine.llm_supervisor import LLMStrategicSupervisor
from src.tools.backtester.causal_clock import StrictCausalDataView, CausalEFRPredictor
from src.tools.coach_analytic.guardrails import validate_autopilot_plan_v2
from src.tools.biwenger_actions.market_actions import BiwengerMarketActions
from src.tools.notifications.notifier import NotificationHub
from src.llm_endpoints.router import TieredLLMRouter


VALID_TRIGGER_PHASES = (
    "MORNING_FULL",
    "PRE_MARKET_CLOSE",
    "POST_ROUND_SETTLEMENT",
    "PRE_CLAUSE_LOCK",
    "PRE_KICKOFF_SOLVENCY",
    "FINAL_LINEUP_GUARD",
)


class AutopilotRunner:
    """End-to-end autonomous controller for Fantasy Champion v3 (Zero Hardcoding)."""

    def __init__(
        self,
        mode: Optional[str] = None,
        db_path: str = "./data/warehouse/biwenger_history.db",
        dry_run: Optional[bool] = None,
        session_auth: Optional[Any] = None,
        today_date: Optional[str] = None,
        trigger_phase: str = "MORNING_FULL",
        use_live_delta: bool = True,
    ):
        raw_mode = (mode or StrategySettings.AUTOPILOT_MODE).upper()
        self.mode = raw_mode if raw_mode in ("DRY_RUN", "SEMI_AUTO", "FULL_AUTO") else "FULL_AUTO"
        self.dry_run = (self.mode == "DRY_RUN" or GeneralSettings.DRY_RUN) if dry_run is None else bool(dry_run)
        self.db_path = db_path
        self.session_auth = session_auth
        self.trigger_phase = trigger_phase if trigger_phase in VALID_TRIGGER_PHASES else "MORNING_FULL"
        self.use_live_delta = bool(use_live_delta) and (today_date is None)

        self.identity = resolve_active_user_identity()
        self.rules = LeagueRulesEngine.load()
        self.memory = StrategyMemoryLedger(
            db_path=self.db_path,
            sync_sheets=GoogleSheetsConfig.ENABLED and not self.dry_run,
        )
        self.notifier = NotificationHub()

        self.view = StrictCausalDataView(db_path=self.db_path)
        if today_date:
            self.today_date = str(today_date)[:10]
            self.view.set_date(self.today_date)
        else:
            self.today_date = self.view.all_dates[-1] if self.view.all_dates else datetime.date.today().isoformat()
            self.view.set_date(self.today_date)

        self.xp_engine = ExpectedPointsEngine(
            bonus_clean_sheet=(self.rules.bonus_clean_sheet_eur > 0),
        )
        self.auction_model = AuctionBidModel()
        self.optimizer = PortfolioOptimizer(
            xp_engine=self.xp_engine,
            auction_model=self.auction_model,
            preventive_listing=StrategySettings.PREVENTIVE_MARKET_LISTING,
            rules=self.rules,
        )
        self.clause_sniper = self.optimizer.clause_sniper

    @staticmethod
    def _is_action_succeeded(res: Any) -> bool:
        """True only when a BiwengerMarketActions response succeeded (OK / EXECUTED / DRY_RUN), NEVER on HTTP_4xx/5xx or ERROR."""
        if not isinstance(res, dict):
            return False
        st = str(res.get("status") or "").strip().upper()
        return st in ("OK", "EXECUTED", "EXECUTED_LIVE", "DRY_RUN", "DRY_RUN_SIMULATED")

    @staticmethod
    def _is_live_action_executed(res: Any) -> bool:
        """True only when a real live mutation succeeded ('OK' / 'EXECUTED' / 'EXECUTED_LIVE')."""
        if not isinstance(res, dict):
            return False
        return str(res.get("status") or "").strip().upper() in ("OK", "EXECUTED", "EXECUTED_LIVE")

    def _load_rival_clause_locked_ids(self, team_name: str, activation_delay_days: int = 5) -> Set[int]:
        """Returns rival player_ids still inside the official post-purchase clause immunity window."""
        locked: Set[int] = set()
        delay_d = max(1, int(activation_delay_days or 5))
        now_dt = (
            pd.Timestamp.now(tz="Europe/Madrid").tz_localize(None)
            if self.use_live_delta
            else pd.Timestamp(f"{self.today_date} 09:00:00")
        )
        # 1. Exact API clause_locked_until from league_players.csv if fresh
        lp_path = "./data/raw/league_players.csv"
        if self.use_live_delta and os.path.exists(lp_path):
            try:
                df_lp = pd.read_csv(lp_path)
                if "player_id" in df_lp.columns and "clause_locked_until" in df_lp.columns:
                    until_dt = pd.to_datetime(df_lp["clause_locked_until"], errors="coerce")
                    mask_l = until_dt.notna() & (until_dt > now_dt)
                    if "team_name" in df_lp.columns and team_name:
                        mask_l = mask_l & (df_lp["team_name"].astype(str).str.strip().str.lower() != str(team_name).strip().lower())
                    for raw_p in df_lp.loc[mask_l, "player_id"].tolist():
                        try:
                            pi = int(float(raw_p))
                            if pi > 0:
                                locked.add(pi)
                        except (TypeError, ValueError):
                            continue
            except Exception:
                pass
        # 2. Causal fallback from Movimientos (rival purchases/clauses inside last `delay_d` days)
        try:
            cutoff_iso = (now_dt - pd.Timedelta(days=delay_d)).strftime("%Y-%m-%d %H:%M:%S")
            upper_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT player_id
                    FROM Movimientos
                    WHERE fecha >= ? AND fecha <= ?
                      AND LOWER(TRIM(COALESCE(comprador, ''))) NOT IN ('', 'mercado', 'libre', 'biwenger', LOWER(TRIM(?)))
                      AND LOWER(COALESCE(tipo, '')) NOT LIKE '%blindaje%'
                      AND LOWER(COALESCE(tipo, '')) != 'clause_increment'
                    """,
                    (cutoff_iso, upper_iso, str(team_name or "")),
                ).fetchall()
                for (raw_p,) in rows:
                    try:
                        pi = int(float(raw_p))
                        if pi > 0:
                            locked.add(pi)
                    except (TypeError, ValueError):
                        continue
        except Exception:
            pass
        return locked

    def load_active_context(self) -> Dict[str, Any]:
        """Loads market warehouse snapshot, overlays live `<12s` delta state, and resolves calendar phase."""
        delta_state: Dict[str, Any] = {}
        delta_refresher = FastDeltaRefresh(session_auth=self.session_auth)
        if self.use_live_delta:
            refresh_com = None
            if self.trigger_phase == "FINAL_LINEUP_GUARD":
                try:
                    pre_phase = self.rules.resolve_round_phase(
                        self.view.df_calendar,
                        now_ts=pd.Timestamp.now(tz="Europe/Madrid").tz_localize(None),
                    )
                    refresh_com = int(pre_phase.target_jornada_num or 1)
                except Exception:
                    refresh_com = None
            delta_state = delta_refresher.fetch(
                refresh_comuniate_jornada=refresh_com,
                max_cache_age_seconds=0 if not self.dry_run else 120,
            )
            if delta_refresher.session_auth is not None:
                self.session_auth = delta_refresher.session_auth
            # Reload rules in case /league updated settings, and hydrate live CDN altPositions
            self.rules = LeagueRulesEngine.load()
            self.xp_engine.bonus_clean_sheet = bool(self.rules.bonus_clean_sheet_eur > 0)
            self.xp_engine.update_multipos_map(delta_state)
            self.optimizer.rules = self.rules
            self.clause_sniper.rules = self.rules

        team_name = str(delta_state.get("team_name") or self.identity.get("team_name") or "Mi Equipo")
        league_name = str(delta_state.get("league_name") or self.identity.get("league_name") or self.rules.league_name)
        league_id = int(delta_state.get("league_id") or self.identity.get("league_id") or self.rules.league_id or 0)
        team_id = int(delta_state.get("team_id") or self.identity.get("team_id") or 0)

        mkt_today = self.view.get_market_snapshot(self.today_date)
        if delta_state:
            mkt_today = FastDeltaRefresh.overlay_live_status_on_market_df(mkt_today, delta_state)

        mgrs_today = self.view.get_manager_snapshots(self.today_date)
        my_row = mgrs_today[mgrs_today["manager"] == team_name] if not mgrs_today.empty else pd.DataFrame()

        # Balance priority: 1) Live API delta_state, 2) user_info.csv / identity, 3) Warehouse snapshot
        if delta_state.get("is_live") and delta_state.get("balance") is not None:
            current_cash = float(delta_state["balance"])
        elif self.use_live_delta and self.identity.get("balance") is not None:
            current_cash = float(self.identity["balance"])
        elif not my_row.empty:
            current_cash = float(my_row.iloc[0]["saldo_disponible_exacto"])
        else:
            current_cash = float(self.identity.get("balance") or 0.0)

        # Owned squad resolution: Live API owned_players_meta if live, else warehouse snapshot / propietario_liga
        owned_meta = delta_state.get("owned_players_meta") or {}
        if delta_state.get("is_live") and owned_meta:
            owned_pids = [int(k) for k in owned_meta.keys() if str(k).isdigit()]
        elif not my_row.empty and str(my_row.iloc[0].get("plantilla_ids", "")).strip():
            owned_pids = [int(x) for x in str(my_row.iloc[0]["plantilla_ids"]).split(",") if x.strip().isdigit()]
        else:
            owned_pids = mkt_today[mkt_today["propietario_liga"] == team_name]["player_id"].astype(int).tolist()

        squad_df = mkt_today[mkt_today["player_id"].isin(owned_pids)].copy()

        # Extract sell_locked_ids (24h post-purchase) and clause_locked_ids (5-day post-purchase for BOTH own squad and rivals!)
        sell_locked_ids: Set[int] = set()
        clause_locked_ids: Set[int] = set()
        for pid_s, meta in owned_meta.items():
            if meta.get("sell_locked"):
                sell_locked_ids.add(int(pid_s))
            if meta.get("clause_locked"):
                clause_locked_ids.add(int(pid_s))
        clause_locked_ids |= self._load_rival_clause_locked_ids(
            team_name=team_name,
            activation_delay_days=int(getattr(self.rules, "clause_activation_delay_days", 5) or 5),
        )
        # Merge 100% live rival 5-day locks from GET /api/v2/owners/league/clause:
        # Biwenger's /owners/league/clause returns ONLY players whose clauses are currently unlocked;
        # any rival player absent from a live full-league response is clause-locked (<5d) or sold today!
        for _rlp in (delta_state.get("rival_clause_locked_ids") or []):
            try:
                _rlpi = int(_rlp)
                if _rlpi > 0:
                    clause_locked_ids.add(_rlpi)
            except (TypeError, ValueError):
                continue
        live_clauseable = delta_state.get("live_league_owners") or {}
        if (
            delta_state.get("is_live")
            and delta_state.get("live_league_owners_complete")
            and len(live_clauseable) >= 10
            and not mkt_today.empty
            and "propietario_liga" in mkt_today.columns
        ):
            unlocked_pids = {int(k) for k in live_clauseable.keys() if str(k).isdigit()}
            rival_mask = (
                ~mkt_today["propietario_liga"].astype(str).isin(["Mercado", "Libre", "", "None", "nan", team_name])
                & mkt_today["propietario_liga"].notna()
            )
            for _rpid in mkt_today.loc[rival_mask, "player_id"].tolist():
                try:
                    _rpid_i = int(_rpid)
                    if _rpid_i > 0 and _rpid_i not in unlocked_pids:
                        clause_locked_ids.add(_rpid_i)
                except (TypeError, ValueError):
                    continue

        # Resolve exact calendar phase (`RoundPhaseContext`)
        full_cal = self.view.df_calendar
        now_ts = (
            pd.Timestamp.now(tz="Europe/Madrid").tz_localize(None)
            if self.use_live_delta
            else pd.Timestamp(f"{self.today_date} 09:00:00")
        )
        phase_ctx: RoundPhaseContext = self.rules.resolve_round_phase(full_cal, now_ts=now_ts)

        # Active waiting offers (with real `offer_id` when live!)
        offers_map: Dict[int, float] = {}
        offer_id_by_pid: Dict[int, int] = {}
        offers_meta_by_pid: Dict[int, Dict[str, Any]] = {}
        live_offers = delta_state.get("waiting_offers_by_pid") or {}
        if delta_state.get("is_live"):
            for pid_s, of_obj in live_offers.items():
                pid_i = int(pid_s)
                offers_map[pid_i] = float(of_obj["amount"])
                offer_id_by_pid[pid_i] = int(of_obj["offer_id"])
                offers_meta_by_pid[pid_i] = dict(of_obj)
        else:
            try:
                import sqlite3
                with sqlite3.connect(self.view.db_path) as c:
                    of_df = pd.read_sql(
                        f"SELECT player_id, precio_salida_o_oferta FROM Mercado_Diario_Historico "
                        f"WHERE fecha LIKE '{self.today_date}%' AND tipo_registro LIKE 'Oferta%'",
                        c,
                    )
                    for _, r in of_df.iterrows():
                        pid = int(pd.to_numeric(r["player_id"], errors="coerce") or 0)
                        amt = float(pd.to_numeric(r["precio_salida_o_oferta"], errors="coerce") or 0)
                        if pid > 0 and amt > 0:
                            offers_map[pid] = amt
            except Exception:
                pass
            # Only synthesize hypothetical 100% VM offers in offline DRY_RUN when DB has none
            if self.dry_run and not offers_map and not squad_df.empty:
                for _, sr in squad_df.iterrows():
                    offers_map[int(sr["player_id"])] = float(sr.get("precio", 150_000))

        # Market listings (`sales`)
        if delta_state.get("is_live") and delta_state.get("market_sales"):
            listings_df = pd.DataFrame(delta_state["market_sales"])
        else:
            listings_df = pd.DataFrame()
            try:
                import sqlite3
                with sqlite3.connect(self.view.db_path) as c:
                    listings_df = pd.read_sql(
                        f"SELECT player_id, jugador, vendedor_o_origen as seller_name, precio_mercado_dia, "
                        f"precio_salida_o_oferta as ask_price FROM Mercado_Diario_Historico "
                        f"WHERE fecha LIKE '{self.today_date}%' AND tipo_registro = 'En Venta Mercado'",
                        c,
                    )
            except Exception:
                pass

        # Indebted rivals & rival purchasing power from manager snapshots
        indebted_rivals: Set[str] = set()
        league_median_max_bid: Optional[float] = None
        max_rival_pp = 25_000_000.0
        if not mgrs_today.empty:
            rivals_df = mgrs_today[mgrs_today["manager"] != team_name]
            if not rivals_df.empty and "saldo_disponible_exacto" in rivals_df.columns:
                indebted_rivals = set(
                    rivals_df[pd.to_numeric(rivals_df["saldo_disponible_exacto"], errors="coerce") < 0]["manager"].astype(str)
                )
            max_bid_col = (
                "max_puja_disponible"
                if "max_puja_disponible" in rivals_df.columns
                else ("puja_maxima_permitida" if "puja_maxima_permitida" in rivals_df.columns else None)
            )
            if not rivals_df.empty and max_bid_col:
                p_vals = pd.to_numeric(rivals_df[max_bid_col], errors="coerce").dropna()
                if not p_vals.empty:
                    league_median_max_bid = float(p_vals.median())
                    max_rival_pp = float(p_vals.max())

        directives = self.memory.resolve_active_directives(catalog_df=mkt_today)
        recent_sold_ids = self._load_causal_recent_sold_ids(team_name=team_name, lookback_days=5)
        standings_snapshot = self._load_causal_standings_snapshot(
            team_name=team_name,
            mgrs_today=mgrs_today,
            squad_df=squad_df,
            current_cash=current_cash,
            live_standings=delta_state.get("live_standings"),
            df_calendar=full_cal,
        )
        settled_jornadas = set(standings_snapshot.get("settled_jornadas") or [])
        # Cross-check live /board `roundFinished` so we NEVER double-count pending_round_bonus after Biwenger pays at ~17:00
        try:
            lr_board = (delta_state.get("league_bulletin") or {}).get("latest_round") or {}
            if isinstance(lr_board, dict):
                lr_jn = int(lr_board.get("jornada_num") or 0)
                if lr_jn <= 0 and lr_board.get("round_name"):
                    import re as _re_lr
                    _m_lr = _re_lr.search(r"(\d+)", str(lr_board.get("round_name")))
                    if _m_lr:
                        lr_jn = int(_m_lr.group(1))
                if lr_jn > 0:
                    settled_jornadas.add(lr_jn)
        except Exception:
            pass

        # Estimate conservative pending bonus from an active / just-finished complete round
        # whose payout arrives strictly BEFORE `phase_ctx.next_kickoff_ts` (0 € on kickoff day!).
        pending_round_bonus: Dict[str, Any] = {
            "jornada_num": 0,
            "round_id": 0,
            "raw_bonus_eur": 0,
            "conservative_bonus_eur": 0,
            "points_scored": 0.0,
            "round_rank": 0,
            "all_matches_finished": False,
            "expected_payout_ts": None,
            "status_label": "",
            "reason": "NONE",
        }
        try:
            cand_unsettled = self.rules.find_unsettled_complete_round(
                now_ts=now_ts,
                df_calendar=full_cal,
                phase_ctx=phase_ctx,
                settled_jornadas=settled_jornadas,
            )
            if cand_unsettled is not None and not phase_ctx.must_be_solvent_now:
                live_rnd_info = None
                if delta_state.get("is_live") and int(cand_unsettled.get("round_id") or 0) > 0:
                    live_rnd_info = delta_refresher.fetch_round_live_standing(
                        round_id=int(cand_unsettled["round_id"]),
                        league_id=league_id,
                        team_id=team_id,
                        team_name=team_name,
                        jornada_num=int(cand_unsettled["jornada_num"]),
                    )
                locked_xi_ids, locked_xi_solvent = self._load_locked_round_lineup_from_db(
                    jornada_num=int(cand_unsettled["jornada_num"]),
                    team_name=team_name,
                )
                pending_round_bonus = self.rules.estimate_pending_round_bonus(
                    now_ts=now_ts,
                    df_calendar=full_cal,
                    phase_ctx=phase_ctx,
                    settled_jornadas=settled_jornadas,
                    live_round_info=live_rnd_info,
                    df_reports_past=self.view.get_past_match_reports(),
                    locked_lineup_ids=locked_xi_ids,
                    locked_lineup_solvent=locked_xi_solvent,
                )
        except Exception as e_pb:
            print(f"⚠️ Aviso estimando prima pendiente de jornada en curso: {e_pb}")

        is_solvent_now = (current_cash >= 0.0) if phase_ctx.must_be_solvent_now else (
            current_cash + float(pending_round_bonus.get("conservative_bonus_eur") or 0.0)
            + float(squad_df["precio"].sum() if not squad_df.empty else 0.0) > 0.0
        )

        return {
            "date": self.today_date,
            "team_name": team_name,
            "team_id": team_id,
            "league_name": league_name,
            "league_id": league_id,
            "current_cash": current_cash,
            "pending_round_bonus": pending_round_bonus,
            "pending_round_bonus_eur": float(pending_round_bonus.get("conservative_bonus_eur") or 0.0),
            "is_solvent": bool(is_solvent_now),
            "standings_snapshot": standings_snapshot,
            "squad_df": squad_df,
            "market_today_df": mkt_today,
            "listings_df": listings_df,
            "offers_map": offers_map,
            "offer_id_by_pid": offer_id_by_pid,
            "offers_meta_by_pid": offers_meta_by_pid,
            "rival_incoming_offers": list(delta_state.get("rival_incoming_offers") or []),
            "incoming_counter_offers": list(delta_state.get("incoming_counter_offers") or []),
            "outgoing_bids": list(delta_state.get("outgoing_bids") or []),
            "available_max_bid": int(delta_state.get("available_max_bid") or 0),
            "committed_bids_eur": int(delta_state.get("committed_bids_eur") or 0),
            "league_bulletin": dict(delta_state.get("league_bulletin") or {}),
            "currently_listed_pids": set(delta_state.get("currently_listed_pids") or []),
            "manager_id_by_name": delta_state.get("manager_id_by_name") or {},
            "sell_locked_ids": sell_locked_ids,
            "clause_locked_ids": clause_locked_ids,
            "owned_players_meta": dict(owned_meta),
            "phase_ctx": phase_ctx,
            "target_jornada_num": phase_ctx.target_jornada_num,
            "is_kickoff_day": phase_ctx.must_be_solvent_now,
            "days_to_kickoff": phase_ctx.days_to_kickoff,
            "indebted_rivals": indebted_rivals,
            "league_median_max_bid": league_median_max_bid,
            "max_rival_pp": max_rival_pp,
            "directives": directives,
            "recent_sold_ids": recent_sold_ids,
            "is_live_api": bool(delta_state.get("is_live")),
            "comuniate_refreshed_records": list(delta_state.get("comuniate_refreshed_records") or []),
            "comuniate_refreshed_jornada": delta_state.get("comuniate_refreshed_jornada"),
        }

    def _load_causal_recent_sold_ids(self, team_name: str, lookback_days: int = 5) -> Set[int]:
        """Returns player_ids voluntarily sold by `team_name` in `[today - lookback_days, today)`."""
        sold_ids: Set[int] = set()
        if not team_name or not self.today_date:
            return sold_ids
        try:
            ref_date = datetime.date.fromisoformat(str(self.today_date)[:10])
            cutoff_date = (ref_date - datetime.timedelta(days=max(1, int(lookback_days)))).isoformat()
            upper_date = ref_date.isoformat()
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT player_id
                    FROM Movimientos
                    WHERE LOWER(TRIM(vendedor)) = LOWER(TRIM(?))
                      AND substr(fecha, 1, 10) >= ?
                      AND substr(fecha, 1, 10) < ?
                      AND COALESCE(UPPER(es_clausula), '') NOT IN ('SÍ', 'SI', '1', 'TRUE')
                    """,
                    (str(team_name), cutoff_date, upper_date),
                ).fetchall()
                for (raw_pid,) in rows:
                    try:
                        pid = int(raw_pid)
                        if pid > 0:
                            sold_ids.add(pid)
                    except (ValueError, TypeError):
                        continue
                # In live multi-pulse mode, also block same-day human-approved sales from re-bidding
                if self.use_live_delta:
                    dec_rows = conn.execute(
                        """
                        SELECT DISTINCT player_id
                        FROM Decisiones_Pendientes
                        WHERE action_type = 'IMPORTANT_SALE'
                          AND status IN ('EXECUTED', 'APPROVED_EXECUTED', 'EXECUTED_MANUAL')
                          AND substr(created_at, 1, 10) >= ?
                          AND substr(created_at, 1, 10) <= ?
                        """,
                        (cutoff_date, upper_date),
                    ).fetchall()
                    for (raw_pid,) in dec_rows:
                        try:
                            pid = int(raw_pid)
                            if pid > 0:
                                sold_ids.add(pid)
                        except (ValueError, TypeError):
                            continue
        except Exception:
            pass
        return sold_ids

    def _load_locked_round_lineup_from_db(
        self,
        jornada_num: int,
        team_name: str,
    ) -> tuple[List[int], bool]:
        """Reads our locked XI IDs and solvency (`puntua_jornada`) for `jornada_num` from `Alineaciones_Jornadas`."""
        try:
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                df_al = pd.read_sql(
                    "SELECT titulares_ids, puntua_jornada FROM Alineaciones_Jornadas "
                    "WHERE jornada_num = ? AND LOWER(TRIM(manager)) = LOWER(TRIM(?)) LIMIT 1",
                    conn,
                    params=(int(jornada_num), str(team_name)),
                )
            if df_al.empty:
                return [], True
            raw_ids = str(df_al.iloc[0].get("titulares_ids") or "")
            xi_ids = [int(x.strip()) for x in raw_ids.split(",") if x.strip().isdigit()]
            puntua = str(df_al.iloc[0].get("puntua_jornada") or "SÍ").strip().upper()
            is_solv = puntua not in ("NO", "0", "FALSE")
            return xi_ids, is_solv
        except Exception:
            return [], True

    def _load_causal_standings_snapshot(
        self,
        team_name: str,
        mgrs_today: pd.DataFrame,
        squad_df: pd.DataFrame,
        current_cash: float,
        live_standings: Optional[Dict[str, Any]] = None,
        df_calendar: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """Builds causal league standings context (`rank`, `gap_to_leader`, `rounds_settled`) from warehouse + live API fallback."""
        sq_val = float(pd.to_numeric(squad_df["precio"], errors="coerce").fillna(0).sum()) if not squad_df.empty else 0.0
        my_nw = float(current_cash) + sq_val
        standings: Dict[str, float] = {}
        j_nums: Set[int] = set()
        rounds_settled = 0
        try:
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                df_pr = pd.read_sql("SELECT Jornada, Manager, Puntos FROM Primas_Jornadas", conn)
            if not df_pr.empty:
                for _, r in df_pr.iterrows():
                    dig = "".join(c for c in str(r.get("Jornada", "")) if c.isdigit())
                    if dig:
                        j_nums.add(int(dig))
                    mgr = str(r.get("Manager", "")).strip()
                    if mgr:
                        standings[mgr] = standings.get(mgr, 0.0) + float(pd.to_numeric(r.get("Puntos"), errors="coerce") or 0.0)
                rounds_settled = len(j_nums)
        except Exception:
            pass

        if not standings and isinstance(live_standings, dict) and live_standings.get("total_managers"):
            # Live API fallback: NEVER stay blind in EARLY_SEASON_CALIBRATION if Primas_Jornadas is temporarily absent!
            est_rounds = 0
            if df_calendar is not None and not df_calendar.empty and "estado_jornada" in df_calendar.columns:
                try:
                    fin = df_calendar[df_calendar["estado_jornada"].astype(str).str.lower() == "finished"]
                    if "jornada_num" in fin.columns:
                        est_rounds = int(pd.to_numeric(fin["jornada_num"], errors="coerce").dropna().nunique())
                except Exception:
                    est_rounds = 0
            if est_rounds == 0 and float(live_standings.get("leader_points") or 0) > 0:
                est_rounds = max(1, int(round(float(live_standings["leader_points"]) / 50.0)))
            return {
                "my_rank": int(live_standings.get("my_rank") or 1),
                "total_managers": int(live_standings.get("total_managers") or 15),
                "my_points": round(float(live_standings.get("my_points") or 0.0), 1),
                "leader_points": round(float(live_standings.get("leader_points") or 0.0), 1),
                "second_points": round(float(live_standings.get("second_points") or 0.0), 1),
                "podium_points": round(float(live_standings.get("podium_points") or 0.0), 1),
                "rounds_settled": int(est_rounds),
                "settled_jornadas": sorted(j_nums),
                "my_net_worth": round(my_nw, 0),
                "leader_net_worth": round(float(live_standings.get("leader_team_value") or my_nw), 0),
                "top_rival_managers": list(live_standings.get("top_rival_managers") or []),
            }

        if not standings:
            return {
                "my_rank": 1,
                "total_managers": max(2, len(mgrs_today) if not mgrs_today.empty else 15),
                "my_points": 0.0,
                "leader_points": 0.0,
                "second_points": 0.0,
                "podium_points": 0.0,
                "rounds_settled": rounds_settled,
                "settled_jornadas": sorted(j_nums),
                "my_net_worth": my_nw,
                "leader_net_worth": my_nw,
            }

        ranked = sorted(standings.items(), key=lambda x: x[1], reverse=True)
        my_pts = float(standings.get(team_name, 0.0))
        my_rank = next((i + 1 for i, (m, _) in enumerate(ranked) if m == team_name), len(ranked))
        leader_mgr, leader_pts = ranked[0]
        second_pts = ranked[1][1] if len(ranked) > 1 else leader_pts
        podium_pts = ranked[min(2, len(ranked) - 1)][1]

        leader_nw = my_nw
        nw_col = (
            "patrimonio_total"
            if (not mgrs_today.empty and "patrimonio_total" in mgrs_today.columns)
            else ("patrimonio_total_estimado" if (not mgrs_today.empty and "patrimonio_total_estimado" in mgrs_today.columns) else None)
        )
        if nw_col:
            lrow = mgrs_today[mgrs_today["manager"] == leader_mgr]
            if not lrow.empty:
                leader_nw = float(pd.to_numeric(lrow.iloc[0][nw_col], errors="coerce") or my_nw)

        top_rival_managers = [str(m) for m, _ in ranked[:3] if str(m) != str(team_name)]

        return {
            "my_rank": int(my_rank),
            "total_managers": int(len(ranked)),
            "my_points": round(my_pts, 1),
            "leader_points": round(float(leader_pts), 1),
            "second_points": round(float(second_pts), 1),
            "podium_points": round(float(podium_pts), 1),
            "rounds_settled": int(rounds_settled),
            "settled_jornadas": sorted(j_nums),
            "my_net_worth": round(my_nw, 0),
            "leader_net_worth": round(leader_nw, 0),
            "top_rival_managers": top_rival_managers,
        }

    def execute_cycle(
        self,
        generate_briefing: bool = True,
        send_notifications: bool = False,
    ) -> Dict[str, Any]:
        """Executes a complete phase-aware Autopilot v3 decision & execution cycle."""
        ctx = self.load_active_context()
        phase_ctx: RoundPhaseContext = ctx["phase_ctx"]
        directives = ctx["directives"]

        market_actions = BiwengerMarketActions(
            session=(self.session_auth.session if (self.session_auth and hasattr(self.session_auth, "session")) else None),
            league_id=ctx["league_id"] or None,
            user_id=ctx["team_id"] or None,
            dry_run=self.dry_run,
        )

        # 1. Quantitative Projections
        past_reports = self.view.get_past_match_reports()
        cal_causal = self.view.get_calendar_causal()
        if (
            ctx.get("comuniate_refreshed_records")
            and int(ctx.get("comuniate_refreshed_jornada") or 0) == int(ctx["target_jornada_num"])
        ):
            comuniate_df = pd.DataFrame(ctx["comuniate_refreshed_records"])
        else:
            comuniate_df = self.view.get_comuniate_for_round(ctx["target_jornada_num"])

        xp_table = self.xp_engine.compute_xp_table(
            df_market_today=ctx["market_today_df"],
            df_reports_past=past_reports,
            df_calendar=cal_causal,
            target_jornada_num=ctx["target_jornada_num"],
            df_comuniate_round=comuniate_df,
        )

        efr_predictor = CausalEFRPredictor(self.view)
        efr_map, shock_map = efr_predictor.predict_efr_72h_and_shocks()

        # 2. Fit Causal Auction Model
        past_bids = self.view.get_past_bids(ctx["date"])
        mgrs_today = self.view.get_manager_snapshots(ctx["date"])
        self.auction_model.fit_causal(past_bids, mgrs_today)

        # 2B. Adaptive Causal Standings Posture + Event-Driven Pre-Decision LLM Supervisor
        posture_ctrl = StandingsPostureController(enabled=StrategySettings.POSTURE_ADAPTATION_ENABLED)
        st_snap = ctx.get("standings_snapshot") or {}
        base_mods = posture_ctrl.compute_modifiers(
            my_rank=int(st_snap.get("my_rank", 1)),
            total_managers=int(st_snap.get("total_managers", 15)),
            my_points=float(st_snap.get("my_points", 0.0)),
            leader_points=float(st_snap.get("leader_points", 0.0)),
            second_points=float(st_snap.get("second_points", 0.0)),
            podium_points=float(st_snap.get("podium_points", 0.0)),
            rounds_settled=int(st_snap.get("rounds_settled", 0)),
            my_net_worth=float(st_snap.get("my_net_worth", 0.0)),
            leader_net_worth=float(st_snap.get("leader_net_worth", 0.0)),
        )
        mkt_free = ctx["market_today_df"]
        if not mkt_free.empty and "propietario_liga" in mkt_free.columns:
            free_mask = mkt_free["propietario_liga"].astype(str).isin(["Mercado", "Libre", "", "nan", "None"])
            free_prices = pd.to_numeric(mkt_free.loc[free_mask, "precio"], errors="coerce").fillna(0)
            scarcity_pre = {
                "free_ge_5m": int((free_prices >= 5_000_000).sum()),
                "free_ge_10m": int((free_prices >= 10_000_000).sum()),
            }
        else:
            scarcity_pre = {"free_ge_5m": 0, "free_ge_10m": 0}

        squad_inj_core: List[Dict[str, Any]] = []
        if not ctx["squad_df"].empty:
            for _, sr in ctx["squad_df"].iterrows():
                est = str(sr.get("estado", "ok")).strip().lower()
                pr_v = float(pd.to_numeric(sr.get("precio"), errors="coerce") or 0.0)
                if est not in ("ok", "fit", "available", "") and pr_v >= 3_000_000:
                    squad_inj_core.append({
                        "player_id": int(sr["player_id"]),
                        "nombre": str(sr.get("nombre", "")),
                        "estado": est,
                        "precio": int(pr_v),
                    })

        sup_client = None
        if self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT", "PRE_CLAUSE_LOCK"):
            try:
                sup_client = TieredLLMRouter.get_client(tier="daily")
            except Exception:
                sup_client = None

        supervisor = LLMStrategicSupervisor(llm_client=sup_client, tier="daily")
        supervisor_res = supervisor.evaluate_or_reuse(
            current_date=ctx["date"],
            standings_snapshot=st_snap,
            posture_modifiers=base_mods.to_dict(),
            scarcity_summary=scarcity_pre,
            squad_injuries_core=squad_inj_core,
            days_to_kickoff=ctx["days_to_kickoff"],
            hours_to_clause_lock=phase_ctx.hours_to_clause_lock,
            clauses_open=phase_ctx.clauses_open,
            target_jornada_num=ctx["target_jornada_num"],
            memory_ledger=self.memory,
        )
        final_mods = posture_ctrl.apply_llm_overrides(base_mods, supervisor_res.get("overrides"))
        causal_standings_ctx = {**st_snap, "posture_modifiers": final_mods.to_dict()}

        is_lineup_only_phase = (self.trigger_phase == "FINAL_LINEUP_GUARD")
        is_solvency_only_phase = (self.trigger_phase == "PRE_KICKOFF_SOLVENCY")
        is_clause_window_phase = (self.trigger_phase == "PRE_CLAUSE_LOCK")

        # 3. Generate Daily Plan via MILP + Replacement Cost NPV Solver
        raw_plan = self.optimizer.generate_daily_plan(
            current_date=ctx["date"],
            my_manager_name=ctx["team_name"],
            current_cash=ctx["current_cash"],
            squad_df=ctx["squad_df"],
            df_market_all=ctx["market_today_df"],
            market_listings_df=ctx["listings_df"],
            xp_table=xp_table,
            efr_map=efr_map,
            active_offers_map=ctx["offers_map"],
            sell_locked_ids=ctx["sell_locked_ids"],
            clause_locked_ids=ctx["clause_locked_ids"],
            untouchable_ids=directives["untouchable_ids"],
            is_kickoff_day=ctx["is_kickoff_day"],
            days_to_kickoff=ctx["days_to_kickoff"],
            recent_match_shock_map=shock_map,
            indebted_rival_managers=ctx["indebted_rivals"],
            league_median_max_bid=ctx["league_median_max_bid"],
            max_rival_purchasing_power=ctx["max_rival_pp"],
            phase_ctx=phase_ctx,
            df_calendar=self.view.df_calendar,
            memory_ledger=self.memory,
            force_sell_ids=directives["force_sell_ids"],
            blacklist_buy_ids=directives["blacklist_buy_ids"],
            priority_target_ids=directives["priority_target_ids"],
            recent_sold_ids=ctx.get("recent_sold_ids"),
            causal_standings_ctx=causal_standings_ctx,
            llm_overrides=supervisor_res.get("overrides"),
            compute_pre_close_ladders=(self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT")),
            pending_round_bonus_eur=float(ctx.get("pending_round_bonus_eur") or 0.0),
            pending_bonus_expected_payout_ts=(ctx.get("pending_round_bonus") or {}).get("expected_payout_ts"),
            allow_routine_sales=(not is_solvency_only_phase and not is_lineup_only_phase and not is_clause_window_phase),
            allow_solvency_sales=(not is_lineup_only_phase),
        )

        # Pre-compute which clauses will defer to PRE_CLAUSE_LOCK so Guardrails doesn't falsely
        # deduct deferred night snipes from today's projected cash or starve morning bids.
        eff_timing = final_mods.clause_timing_preference if final_mods.clause_timing_preference != "AUTO" else StrategySettings.CLAUSE_TIMING_MODE
        deferred_clause_pids: Set[int] = set()
        if (
            self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT")
            and float(phase_ctx.hours_to_clause_lock) > 3.0
            and eff_timing in ("PRE_LOCK_SURGICAL", "HYBRID")
        ):
            for _c_pre in (raw_plan.get("clause_snipes") or []):
                _amt_pre = float(_c_pre.get("amount") or 0.0)
                _mp_pre = float(_c_pre.get("market_price") or _amt_pre or 1.0)
                _rat_pre = float(_c_pre.get("clause_ratio") or (_amt_pre / max(1.0, _mp_pre)))
                _is_emerg_pre = bool(
                    _c_pre.get("is_emergency_rescue")
                    or str(_c_pre.get("regime") or "") in ("EMERGENCY_GK_RESCUE", "EMERGENCY_SLOT_RESCUE")
                )
                _ultra_pre = (
                    (_rat_pre <= 1.35 and float(_c_pre.get("delta_xp_xi", 0.0)) >= 2.0)
                    or (_is_emerg_pre and float(phase_ctx.hours_to_clause_lock) <= 18.0)
                )
                if not _ultra_pre:
                    try:
                        deferred_clause_pids.add(int(_c_pre["player_id"]))
                    except (KeyError, TypeError, ValueError):
                        pass

        # 4. Guardrails v3 Validation
        squad_val = float(pd.to_numeric(ctx["squad_df"]["precio"], errors="coerce").fillna(0).sum()) if not ctx["squad_df"].empty else 0.0
        p_start_map = dict(zip(xp_table["player_id"].values, xp_table["p_start"].values)) if not xp_table.empty else {}
        validated = validate_autopilot_plan_v2(
            plan=raw_plan,
            squad_value=squad_val,
            unlocked_collateral=float(raw_plan.get("top_k_liquid_collateral", squad_val * 0.5)),
            untouchable_ids=directives["untouchable_ids"],
            efr_map=efr_map,
            p_start_map=p_start_map,
            max_user_sales=self.rules.market_max_user_sales,
            credit_limit_ratio=self.rules.credit_limit_ratio,
            auto_execute_important_sales=(self.mode != "SEMI_AUTO"),
            pending_round_bonus_eur=float(ctx.get("pending_round_bonus_eur") or 0.0),
            auto_execute_clauses=(self.mode == "FULL_AUTO"),
            deferred_clause_pids=deferred_clause_pids,
        )
        approved_plan = validated["approved_plan"]
        offers_meta_map: Dict[int, Dict[str, Any]] = ctx.get("offers_meta_by_pid") or {}
        for _sk in ("solvency_sales", "routine_sales", "all_sales"):
            for _sale in approved_plan.get(_sk, []):
                _om = offers_meta_map.get(int(_sale.get("player_id", 0) or 0), {})
                if _om:
                    _sale["buyer_name"] = str(_om.get("from_name") or "Mercado")
                    _sale["is_rival_buyer"] = bool(_om.get("is_rival", False))
                    _sale["machine_offer_amount"] = int(round(float(_om.get("machine_amount", 0) or 0)))
                    _sale["rival_premium_eur"] = int(_om.get("rival_premium_eur", 0) or 0)

        # 5. Phase-Aware Execution & SEMI_AUTO Human-Gate Queue
        execution_results: List[Dict[str, Any]] = []
        queued_decisions: List[str] = []
        offer_id_map: Dict[int, int] = ctx["offer_id_by_pid"]
        mgr_id_map: Dict[str, int] = ctx["manager_id_by_name"]
        mgr_id_map_ci: Dict[str, int] = {str(k).strip().lower(): int(v) for k, v in mgr_id_map.items() if k and v}

        # 5.0 Evaluate & Handle Rival Negotiations (reject overpriced counterOffers, free stale bid credit)
        rival_negotiations = self._evaluate_rival_negotiations(
            ctx=ctx,
            approved_plan=approved_plan,
            xp_table=xp_table,
        )
        base_max_bid = float(ctx.get("available_max_bid") or 0.0)
        if base_max_bid <= 0 and not ctx.get("is_live_api"):
            base_max_bid = max(
                0.0,
                float(ctx["current_cash"]) + squad_val * float(self.rules.credit_limit_ratio)
                - float(rival_negotiations.get("total_locked_credit_eur", 0) or 0),
            )
        freed_credit_eur = 0.0
        spent_cash_neg = 0.0
        spent_credit_neg = 0.0
        cancelled_outgoing_ids: Set[int] = set()
        acquired_pids_now: Set[int] = set()

        if self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT", "PRE_CLAUSE_LOCK"):
            neg_res = self._execute_rival_negotiations_cleanup(
                rival_negotiations=rival_negotiations,
                ctx=ctx,
                approved_plan=approved_plan,
                market_actions=market_actions,
                phase_ctx=phase_ctx,
                base_max_bid=base_max_bid,
                execution_results=execution_results,
                queued_decisions=queued_decisions,
            )
            freed_credit_eur = float(neg_res["freed_credit_eur"])
            spent_cash_neg = float(neg_res["spent_cash"])
            spent_credit_neg = float(neg_res["spent_credit"])
            cancelled_outgoing_ids = set(neg_res["cancelled_outgoing_ids"])
            acquired_pids_now = set(neg_res["acquired_pids"])

        executed_sales_cash_gain = 0.0
        executed_sales_vm_sold = 0.0
        executed_sales_max_bid_delta = 0.0
        queued_important_sales_eur = 0.0
        sold_pids_now: Set[int] = set()
        executed_solvency_sales: List[Dict[str, Any]] = []
        executed_routine_sales: List[Dict[str, Any]] = []
        credit_ratio = float(getattr(self.rules, "credit_limit_ratio", 0.25) or 0.0)

        # Pre-compute dynamic autonomous clause cap so Step 5A knows whether any emergency slot funding
        # bench sale is linked to an emergency clause that will actually execute autonomously in Step 5C.
        _EMERG_FUNDING_REASONS = ("EMERGENCY_GK_CLAUSE_FUNDING", "EMERGENCY_SLOT_CLAUSE_FUNDING")
        _EMERG_CLAUSE_REGIMES = ("EMERGENCY_GK_RESCUE", "EMERGENCY_SLOT_RESCUE")
        net_equity = max(0.0, float(ctx["current_cash"]) + squad_val)
        dyn_clause_cap = min(
            StrategySettings.AUTONOMOUS_CLAUSE_HARD_CAP_EUR,
            max(StrategySettings.AUTONOMOUS_CLAUSE_MAX_EUR, int(net_equity * StrategySettings.AUTONOMOUS_CLAUSE_MAX_PCT)),
        )
        exec_emerg_clause_pids: Set[int] = set()
        if (
            self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT", "PRE_CLAUSE_LOCK")
            and (self.mode == "FULL_AUTO" or self.dry_run)
        ):
            for _ec in approved_plan.get("clause_snipes", []):
                _is_em = bool(_ec.get("is_emergency_rescue") or str(_ec.get("regime") or "") in _EMERG_CLAUSE_REGIMES)
                if not _is_em:
                    continue
                _epid = int(_ec.get("player_id") or 0)
                _eamt = int(_ec.get("amount") or 0)
                _esel = str(_ec.get("seller", "") or "")
                _euid = int(mgr_id_map.get(_esel, 0) or mgr_id_map_ci.get(_esel.strip().lower(), 0))
                if (
                    _epid > 0
                    and _epid not in deferred_clause_pids
                    and _eamt <= dyn_clause_cap
                    and (_euid > 0 or self.dry_run)
                ):
                    exec_emerg_clause_pids.add(_epid)

        # 5A. Pre-Kickoff Solvency Sales + Emergency Slot Clause Funding Sales (also active in PRE_CLAUSE_LOCK!)
        is_solvency_emergency = (
            phase_ctx.must_be_solvent_now
            and StrategySettings.FRIDAY_EMERGENCY_SOLVENCY
            and ctx["current_cash"] < 0
        )
        all_solv_plan = list(approved_plan.get("solvency_sales", []))
        normal_solv_plan = [s for s in all_solv_plan if str(s.get("reason") or "") not in _EMERG_FUNDING_REASONS]
        emerg_funding_plan = [
            s for s in all_solv_plan
            if str(s.get("reason") or "") in _EMERG_FUNDING_REASONS
            and exec_emerg_clause_pids
            and (int(s.get("linked_clause_pid") or 0) in exec_emerg_clause_pids or int(s.get("linked_clause_pid") or 0) == 0)
        ]

        solv_candidates: List[Dict[str, Any]] = []
        extra_solv_from_routine: List[Dict[str, Any]] = []
        if not is_lineup_only_phase and not is_clause_window_phase:
            if self.mode == "FULL_AUTO" or (self.mode == "SEMI_AUTO" and is_solvency_emergency) or self.dry_run:
                solv_candidates.extend(normal_solv_plan)
                # Defense-in-depth: if PRE_KICKOFF_SOLVENCY received routine_sales (e.g. mocked plan) while still in debt,
                # include them as solvency rescue so we NEVER enter kickoff negative!
                if is_solvency_only_phase and ctx["current_cash"] < 0:
                    solv_pids_seen = {int(x.get("player_id") or 0) for x in solv_candidates}
                    for rs in approved_plan.get("routine_sales", []):
                        if int(rs.get("player_id") or 0) not in solv_pids_seen:
                            extra_solv_from_routine.append(rs)
            if emerg_funding_plan:
                solv_seen_e = {int(x.get("player_id") or 0) for x in solv_candidates}
                solv_candidates.extend([s for s in emerg_funding_plan if int(s.get("player_id") or 0) not in solv_seen_e])
        elif is_clause_window_phase and emerg_funding_plan:
            solv_candidates.extend(emerg_funding_plan)

        for s in solv_candidates:
            try:
                pid = int(s["player_id"])
                oid = int(offer_id_map.get(pid, pid if self.dry_run else 0))
                if oid > 0:
                    res = market_actions.accept_offer(oid)
                    if self._is_action_succeeded(res):
                        sp_f = float(s.get("sale_price", 0) or 0)
                        vm_f = float(s.get("market_price", sp_f) or sp_f)
                        executed_sales_cash_gain += sp_f
                        executed_sales_vm_sold += vm_f
                        executed_sales_max_bid_delta += (sp_f - credit_ratio * vm_f)
                        executed_solvency_sales.append(s)
                    if self._is_live_action_executed(res):
                        sold_pids_now.add(pid)
                    execution_results.append({
                        "type": "SOLVENCY_SALE",
                        "target": s["nombre"],
                        "player_id": pid,
                        "amount": int(s.get("sale_price", 0) or 0),
                        "res": res,
                    })
            except Exception as e:
                execution_results.append({
                    "type": "SOLVENCY_SALE",
                    "target": s.get("nombre", str(s)),
                    "player_id": int(s.get("player_id") or 0),
                    "amount": int(s.get("sale_price", 0) or 0),
                    "res": {"status": "ERROR", "detail": str(e)},
                })
        for s in extra_solv_from_routine:
            if float(ctx["current_cash"]) + executed_sales_cash_gain >= 0.0:
                break
            try:
                pid = int(s["player_id"])
                oid = int(offer_id_map.get(pid, pid if self.dry_run else 0))
                if oid > 0:
                    res = market_actions.accept_offer(oid)
                    if self._is_action_succeeded(res):
                        sp_f = float(s.get("sale_price", 0) or 0)
                        vm_f = float(s.get("market_price", sp_f) or sp_f)
                        executed_sales_cash_gain += sp_f
                        executed_sales_vm_sold += vm_f
                        executed_sales_max_bid_delta += (sp_f - credit_ratio * vm_f)
                        executed_solvency_sales.append(s)
                    if self._is_live_action_executed(res):
                        sold_pids_now.add(pid)
                    execution_results.append({
                        "type": "SOLVENCY_SALE",
                        "target": s["nombre"],
                        "player_id": pid,
                        "amount": int(s.get("sale_price", 0) or 0),
                        "res": res,
                    })
            except Exception as e:
                execution_results.append({
                    "type": "SOLVENCY_SALE",
                    "target": s.get("nombre", str(s)),
                    "player_id": int(s.get("player_id") or 0),
                    "amount": int(s.get("sale_price", 0) or 0),
                    "res": {"status": "ERROR", "detail": str(e)},
                })

        # 5B. Routine Sales vs Important Sales (Human-Gated in SEMI_AUTO!)
        if not is_lineup_only_phase and not is_solvency_only_phase and not is_clause_window_phase:
            for s in approved_plan.get("routine_sales", []):
                try:
                    pid = int(s["player_id"])
                    oid = int(offer_id_map.get(pid, pid if self.dry_run else 0))
                    needs_human = bool(s.get("requires_human_approval", False))

                    if self.mode == "SEMI_AUTO" and needs_human:
                        dec_id = self.memory.queue_pending_decision(
                            action_type="IMPORTANT_SALE",
                            player_id=pid,
                            nombre=s["nombre"],
                            amount_eur=int(s["sale_price"]),
                            market_price_eur=int(s.get("market_price", s["sale_price"])),
                            counterparty=str(s.get("buyer_name") or "Mercado"),
                            offer_id=oid,
                            rationale=(
                                f"Rol={s.get('asset_role')} | {s['reason']} | "
                                f"NPV_Sell={int(s.get('npv_sell_eur', 0))/1e6:.2f}M > NPV_Hold={int(s.get('npv_hold_eur', 0))/1e6:.2f}M"
                            ),
                            payload=s,
                        )
                        queued_decisions.append(dec_id)
                        queued_important_sales_eur += float(s.get("sale_price", 0) or 0)
                    elif self.mode == "FULL_AUTO" or (self.mode == "SEMI_AUTO" and StrategySettings.AUTONOMOUS_ROUTINE_SALES_IN_SEMI_AUTO) or self.dry_run:
                        if oid > 0:
                            res = market_actions.accept_offer(oid)
                            if self._is_action_succeeded(res):
                                sp_f = float(s.get("sale_price", 0) or 0)
                                vm_f = float(s.get("market_price", sp_f) or sp_f)
                                executed_sales_cash_gain += sp_f
                                executed_sales_vm_sold += vm_f
                                executed_sales_max_bid_delta += (sp_f - credit_ratio * vm_f)
                                executed_routine_sales.append(s)
                            if self._is_live_action_executed(res):
                                sold_pids_now.add(pid)
                            execution_results.append({
                                "type": "ROUTINE_SALE",
                                "target": s["nombre"],
                                "player_id": pid,
                                "amount": int(s.get("sale_price", 0) or 0),
                                "res": res,
                            })
                except Exception as e:
                    execution_results.append({
                        "type": "ROUTINE_SALE",
                        "target": s.get("nombre", str(s)),
                        "player_id": int(s.get("player_id") or 0),
                        "amount": int(s.get("sale_price", 0) or 0),
                        "res": {"status": "ERROR", "detail": str(e)},
                    })

        # Keep approved_plan sales strictly truthful to what actually succeeded in this phase
        approved_plan["solvency_sales"] = executed_solvency_sales
        approved_plan["routine_sales"] = executed_routine_sales
        approved_plan["all_sales"] = executed_solvency_sales + executed_routine_sales

        # 5C. Release Clauses & Defensive Shields
        #   - SEMI_AUTO: Always human-gated in `Decisiones_Pendientes`.
        #   - FULL_AUTO: Autonomous up to `min(HARD_CAP_25M, max(6M, 45% Net Equity))` when solvent,
        #     respecting `clause_timing_mode` (IMMEDIATE | PRE_LOCK_SURGICAL | HYBRID).
        high_value_clause_alerts: List[Dict[str, Any]] = []
        running_cash_for_clauses = float(ctx["current_cash"]) + float(executed_sales_cash_gain) - float(spent_cash_neg)
        live_available_max_bid = max(
            0.0,
            float(base_max_bid) + float(freed_credit_eur) + float(executed_sales_max_bid_delta) - float(spent_credit_neg),
        )
        executed_clause_cash_spend = 0.0
        executed_shield_cash_spend = 0.0
        if self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT", "PRE_CLAUSE_LOCK"):
            executed_clauses: List[Dict[str, Any]] = []
            deferred_clauses: List[Dict[str, Any]] = []
            for c in approved_plan.get("clause_snipes", []):
                try:
                    pid = int(c["player_id"])
                    if pid in acquired_pids_now:
                        continue
                    seller_s = str(c.get("seller", "") or "")
                    owner_uid = int(mgr_id_map.get(seller_s, 0) or mgr_id_map_ci.get(seller_s.strip().lower(), 0))
                    amt = int(c["amount"])

                    # Strategy-driven clause cadence gate before PRE_CLAUSE_LOCK:
                    # Defer to PRE_CLAUSE_LOCK whenever > 3.0h remain before the 48h lock (prevents rival retaliation!),
                    # executing immediately for rare ultra-bargains (ratio <= 1.35x & delta_xp >= 2.0) or urgent
                    # EMERGENCY_GK_RESCUE when <= 18h remain before the 48h clause freeze.
                    if self.trigger_phase != "PRE_CLAUSE_LOCK" and float(phase_ctx.hours_to_clause_lock) > 3.0:
                        clause_ratio_c = float(
                            c.get("clause_ratio")
                            or (amt / max(1.0, float(c.get("market_price") or amt)))
                        )
                        is_emerg_c = bool(c.get("is_emergency_rescue") or str(c.get("regime") or "") in _EMERG_CLAUSE_REGIMES)
                        ultra_bargain_now = (
                            (clause_ratio_c <= 1.35 and float(c.get("delta_xp_xi", 0.0)) >= 2.0)
                            or (is_emerg_c and float(phase_ctx.hours_to_clause_lock) <= 18.0)
                        )
                        if eff_timing in ("PRE_LOCK_SURGICAL", "HYBRID") and not ultra_bargain_now:
                            execution_results.append({
                                "type": "CLAUSE_DEFERRED",
                                "target": c["nombre"],
                                "player_id": pid,
                                "amount": amt,
                                "res": {
                                    "status": "DEFERRED_TO_PRE_LOCK",
                                    "timing": eff_timing,
                                    "hours_to_lock": round(phase_ctx.hours_to_clause_lock, 1),
                                },
                            })
                            deferred_clauses.append({**c, "deferred_to": "PRE_CLAUSE_LOCK", "hours_to_lock": round(phase_ctx.hours_to_clause_lock, 1)})
                            continue

                    is_solvent_clause = bool(ctx.get("is_solvent", True)) and ((running_cash_for_clauses - amt) >= 0.0)
                    requires_approval = (
                        self.mode == "SEMI_AUTO"
                        or amt > dyn_clause_cap
                        or not is_solvent_clause
                    )
                    if requires_approval and not self.dry_run:
                        dec_id = self.memory.queue_pending_decision(
                            action_type="CLAUSE_SNIPE",
                            player_id=pid,
                            nombre=c["nombre"],
                            amount_eur=amt,
                            market_price_eur=int(c["market_price"]),
                            counterparty=seller_s,
                            owner_user_id=owner_uid,
                            rationale=(
                                f"Cláusula a {seller_s} (+{c['delta_xp_xi']:.2f} xP, {c.get('scarcity_tier', 'SCARCE')}, "
                                f"Alpha neto +{int(c['expected_surplus']):,} €)"
                            ),
                            expires_hours=max(1, int(max(1.0, phase_ctx.hours_to_clause_lock))),
                            payload=c,
                        )
                        queued_decisions.append(dec_id)
                    elif self.mode == "FULL_AUTO" or self.dry_run:
                        if owner_uid <= 0 and not self.dry_run:
                            execution_results.append({
                                "type": "CLAUSE_SNIPE",
                                "target": c["nombre"],
                                "player_id": pid,
                                "amount": amt,
                                "res": {"status": "ERROR", "detail": f"OWNER_USER_ID_NOT_FOUND ({seller_s})"},
                            })
                            continue
                        if amt > live_available_max_bid and (ctx.get("is_live_api") or not self.dry_run):
                            execution_results.append({
                                "type": "CLAUSE_SNIPE",
                                "target": c["nombre"],
                                "player_id": pid,
                                "amount": amt,
                                "res": {
                                    "status": "BLOCKED_AVAILABLE_MAX_BID",
                                    "amount": amt,
                                    "available_max_bid": int(live_available_max_bid),
                                },
                            })
                            continue
                        res = market_actions.pay_clause(player_id=pid, amount=amt, owner_user_id=owner_uid)
                        if self._is_action_succeeded(res):
                            running_cash_for_clauses -= amt
                            executed_clause_cash_spend += amt
                            live_available_max_bid = max(0.0, live_available_max_bid - amt)
                            executed_clauses.append(c)
                            if self._is_live_action_executed(res) or self.dry_run:
                                acquired_pids_now.add(pid)
                        is_hi_val = self._is_action_succeeded(res) and (amt > StrategySettings.AUTONOMOUS_CLAUSE_MAX_EUR)
                        if is_hi_val:
                            high_value_clause_alerts.append({
                                "nombre": c["nombre"],
                                "amount": amt,
                                "seller": seller_s,
                                "delta_xp_xi": float(c.get("delta_xp_xi", 0.0)),
                            })
                        execution_results.append({
                            "type": "CLAUSE_SNIPE",
                            "target": c["nombre"],
                            "player_id": pid,
                            "amount": amt,
                            "seller": seller_s,
                            "high_value_alert": is_hi_val,
                            "res": res,
                        })
                except Exception as e:
                    execution_results.append({
                        "type": "CLAUSE_SNIPE",
                        "target": c.get("nombre", str(c)),
                        "player_id": int(c.get("player_id") or 0),
                        "amount": int(c.get("amount") or 0),
                        "res": {"status": "ERROR", "detail": str(e)},
                    })
            approved_plan["clause_snipes"] = executed_clauses
            approved_plan["deferred_clause_snipes"] = deferred_clauses

            executed_shields: List[Dict[str, Any]] = []
            owned_meta_ctx = ctx.get("owned_players_meta") or {}
            for sh in approved_plan.get("defensive_shields", []):
                try:
                    pid = int(sh["player_id"])
                    spend = int(sh["recommended_cash_spend"])
                    cur_inv = int((owned_meta_ctx.get(str(pid)) or {}).get("invested") or 0)
                    if self.mode == "SEMI_AUTO":
                        dec_id = self.memory.queue_pending_decision(
                            action_type="DEFENSIVE_SHIELD",
                            player_id=pid,
                            nombre=sh["nombre"],
                            amount_eur=spend,
                            market_price_eur=int(sh["market_price"]),
                            rationale=sh["reason"],
                            expires_hours=max(1, int(max(1.0, phase_ctx.hours_to_clause_lock))),
                            payload={**sh, "current_invested_eur": cur_inv},
                        )
                        queued_decisions.append(dec_id)
                    elif self.mode == "FULL_AUTO" or self.dry_run:
                        if spend > running_cash_for_clauses:
                            execution_results.append({
                                "type": "DEFENSIVE_SHIELD",
                                "target": sh["nombre"],
                                "player_id": pid,
                                "amount": spend,
                                "res": {
                                    "status": "BLOCKED_INSUFFICIENT_CASH",
                                    "amount": spend,
                                    "available_cash": int(running_cash_for_clauses),
                                },
                            })
                            continue
                        if spend > live_available_max_bid and (ctx.get("is_live_api") or not self.dry_run):
                            execution_results.append({
                                "type": "DEFENSIVE_SHIELD",
                                "target": sh["nombre"],
                                "player_id": pid,
                                "amount": spend,
                                "res": {
                                    "status": "BLOCKED_AVAILABLE_MAX_BID",
                                    "amount": spend,
                                    "available_max_bid": int(live_available_max_bid),
                                },
                            })
                            continue
                        res = market_actions.raise_clause(
                            player_id=pid,
                            increment_eur=spend,
                            current_invested_eur=cur_inv,
                        )
                        if self._is_action_succeeded(res):
                            running_cash_for_clauses -= spend
                            executed_shield_cash_spend += spend
                            live_available_max_bid = max(0.0, live_available_max_bid - spend)
                            executed_shields.append(sh)
                        execution_results.append({
                            "type": "DEFENSIVE_SHIELD",
                            "target": sh["nombre"],
                            "player_id": pid,
                            "amount": spend,
                            "res": res,
                        })
                except Exception as e:
                    execution_results.append({
                        "type": "DEFENSIVE_SHIELD",
                        "target": sh.get("nombre", str(sh)),
                        "player_id": int(sh.get("player_id") or 0),
                        "amount": int(sh.get("recommended_cash_spend") or 0),
                        "res": {"status": "ERROR", "detail": str(e)},
                    })
            approved_plan["defensive_shields"] = executed_shields
        else:
            approved_plan["clause_snipes"] = []
            approved_plan["deferred_clause_snipes"] = []
            approved_plan["defensive_shields"] = []

        # 5D. Autonomous Market Bids (Guarded against duplicate outgoing bids & live available_max_bid!)
        #     When DEFER_COMPUTER_BIDS_TO_PRE_CLOSE=True in MORNING_FULL or POST_ROUND_SETTLEMENT:
        #       - Rival direct offers execute immediately (rivals negotiate during the day).
        #       - Computer ('Mercado') targets are staged in `Pujas_Recamara` for the 06:57 sniper.
        staged_pre_close_bids: List[Dict[str, Any]] = []
        defer_computer_bids = (
            bool(StrategySettings.DEFER_COMPUTER_BIDS_TO_PRE_CLOSE)
            and self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT")
        )
        if self.trigger_phase in ("MORNING_FULL", "POST_ROUND_SETTLEMENT"):
            can_bid = (
                self.mode == "FULL_AUTO"
                or (self.mode == "SEMI_AUTO" and StrategySettings.AUTONOMOUS_BIDS_IN_SEMI_AUTO)
                or self.dry_run
            )
            if can_bid:
                remaining_outgoing_by_pid = {
                    int(ob.get("player_id", 0) or 0): int(ob.get("amount", 0) or 0)
                    for ob in (ctx.get("outgoing_bids") or [])
                    if int(ob.get("offer_id", 0) or 0) not in cancelled_outgoing_ids
                }
                if defer_computer_bids:
                    blocked_bid_pids = {
                        int(blk.get("player_id") or 0)
                        for blk in (validated.get("blocked") or [])
                        if str(blk.get("action_type") or "") == "MARKET_BID"
                    }
                    raw_staged = list(approved_plan.get("staged_pre_close_bids") or [])
                    if not raw_staged:
                        # Fallback if optimizer was mocked in unit tests without `staged_pre_close_bids`
                        raw_staged = [
                            {
                                **b,
                                "priority_rank": idx,
                                "is_backup": False,
                                "bid_0_rivals": int(b.get("bid_0_rivals") or b.get("amount") or 0),
                                "bid_1_rival": int(b.get("bid_1_rival") or b.get("amount") or 0),
                                "bid_2plus_rivals": int(b.get("bid_2plus_rivals") or b.get("amount") or 0),
                                "bid_blind": int(b.get("bid_blind") or b.get("amount") or 0),
                            }
                            for idx, b in enumerate(approved_plan.get("market_bids") or [], start=1)
                            if str(b.get("seller", "Mercado") or "Mercado").strip() in ("Mercado", "Libre", "", "None")
                        ]
                    for sc in raw_staged:
                        spid = int(sc.get("player_id") or 0)
                        if spid <= 0 or spid in acquired_pids_now or spid in blocked_bid_pids:
                            continue
                        staged_pre_close_bids.append(sc)

                    settle_ctx = approved_plan.get("settlement_context") or {}
                    close_date_s = str(settle_ctx.get("close_date") or "").strip()[:10]
                    if not close_date_s:
                        try:
                            close_date_s = (
                                datetime.date.fromisoformat(str(ctx["date"])[:10]) + datetime.timedelta(days=1)
                            ).isoformat()
                        except Exception:
                            close_date_s = (_now_local() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")

                    if not self.dry_run:
                        n_staged = self.memory.stage_pre_close_bids(staged_pre_close_bids, close_date=close_date_s)
                        for sc in staged_pre_close_bids:
                            execution_results.append({
                                "type": "STAGED_PRE_CLOSE_BID",
                                "target": sc.get("nombre", f"ID {sc.get('player_id')}"),
                                "player_id": int(sc.get("player_id") or 0),
                                "amount": int(sc.get("bid_blind") or sc.get("amount") or 0),
                                "res": {
                                    "status": "ARMED_IN_CHAMBER",
                                    "close_date": close_date_s,
                                    "bid_0": int(sc.get("bid_0_rivals") or 0),
                                    "bid_1": int(sc.get("bid_1_rival") or 0),
                                    "bid_2p": int(sc.get("bid_2plus_rivals") or 0),
                                    "bid_blind": int(sc.get("bid_blind") or sc.get("amount") or 0),
                                    "staged_count": n_staged,
                                },
                            })
                    # Keep ONLY rival direct offers in immediate `approved_plan["market_bids"]`
                    bids_to_execute_now = [
                        b for b in (approved_plan.get("market_bids") or [])
                        if str(b.get("seller", "Mercado") or "Mercado").strip() not in ("Mercado", "Libre", "", "None")
                    ]
                    approved_plan["market_bids"] = bids_to_execute_now
                    approved_plan["staged_pre_close_bids"] = staged_pre_close_bids
                else:
                    bids_to_execute_now = list(approved_plan.get("market_bids") or [])

                rival_cooldowns = self.memory.get_rival_bid_cooldowns(today_iso=str(ctx.get("date") or "")[:10])
                executed_market_bids: List[Dict[str, Any]] = []
                skipped_market_bids: List[Dict[str, Any]] = []
                for b in bids_to_execute_now:
                    try:
                        b_pid = int(b["player_id"])
                        b_amt = int(b["amount"])
                        if b_pid in acquired_pids_now:
                            skipped_market_bids.append({**b, "skip_reason": "ALREADY_ACQUIRED"})
                            continue
                        seller_name = str(b.get("seller", "Mercado"))
                        if seller_name not in ("Mercado", "Libre", "", "None"):
                            cd_key = f"{b_pid}:{seller_name.strip().lower()}"
                            cd_rec = rival_cooldowns.get(cd_key)
                            if cd_rec:
                                prev_cancel_amt = int(cd_rec.get("cancelled_amount") or 0)
                                ask_now = int(b.get("ask_price") or b_amt)
                                # Only re-engage before cooldown expires if seller dropped ask price by >= 5%
                                if prev_cancel_amt <= 0 or ask_now > int(prev_cancel_amt * 0.95):
                                    execution_results.append({
                                        "type": "MARKET_BID",
                                        "target": b["nombre"],
                                        "res": {
                                            "status": "SKIPPED_RIVAL_COOLDOWN",
                                            "seller": seller_name,
                                            "cooldown_until": cd_rec.get("until"),
                                        },
                                    })
                                    skipped_market_bids.append({**b, "skip_reason": "SKIPPED_RIVAL_COOLDOWN"})
                                    continue
                        prev_bid = remaining_outgoing_by_pid.get(b_pid, 0)
                        if prev_bid > 0 and prev_bid >= int(b_amt * 0.90):
                            execution_results.append({
                                "type": "MARKET_BID",
                                "target": b["nombre"],
                                "res": {"status": "SKIPPED_DUPLICATE_OUTGOING_BID", "existing_amount": prev_bid},
                            })
                            skipped_market_bids.append({**b, "skip_reason": "SKIPPED_DUPLICATE_OUTGOING_BID"})
                            continue
                        if b_amt > live_available_max_bid:
                            execution_results.append({
                                "type": "MARKET_BID",
                                "target": b["nombre"],
                                "res": {
                                    "status": "BLOCKED_AVAILABLE_MAX_BID",
                                    "amount": b_amt,
                                    "available_max_bid": int(live_available_max_bid),
                                },
                            })
                            skipped_market_bids.append({**b, "skip_reason": "BLOCKED_AVAILABLE_MAX_BID"})
                            continue
                        is_rival_seller = seller_name not in ("Mercado", "Libre", "", "None")
                        seller_uid = (
                            (mgr_id_map.get(seller_name) or mgr_id_map_ci.get(seller_name.strip().lower()))
                            if is_rival_seller
                            else None
                        )
                        if is_rival_seller and not seller_uid and not self.dry_run:
                            execution_results.append({
                                "type": "MARKET_BID",
                                "target": b["nombre"],
                                "res": {"status": "ERROR", "detail": f"SELLER_USER_ID_NOT_FOUND ({seller_name})"},
                            })
                            skipped_market_bids.append({**b, "skip_reason": "SELLER_USER_ID_NOT_FOUND"})
                            continue
                        res = market_actions.place_bid(
                            player_id=b_pid,
                            amount=b_amt,
                            seller_user_id=seller_uid,
                        )
                        if self._is_action_succeeded(res):
                            live_available_max_bid = max(0.0, live_available_max_bid - b_amt)
                            executed_market_bids.append(b)
                        else:
                            skipped_market_bids.append({**b, "skip_reason": str(res.get("status", "ERROR"))})
                        execution_results.append({"type": "MARKET_BID", "target": b["nombre"], "res": res})
                    except Exception as e:
                        skipped_market_bids.append({**b, "skip_reason": "ERROR"})
                        execution_results.append({"type": "MARKET_BID", "target": b.get("nombre", str(b)), "res": {"status": "ERROR", "detail": str(e)}})
                approved_plan["market_bids"] = executed_market_bids
                approved_plan["skipped_market_bids"] = skipped_market_bids
        else:
            approved_plan["market_bids"] = []
            approved_plan["staged_pre_close_bids"] = []

        rival_negotiations["effective_available_max_bid"] = int(max(0.0, live_available_max_bid))

        # Recompute actual post-execution projected cash & solvency truthfully (never claim solvent if a sale failed!)
        actual_projected_cash = (
            float(ctx["current_cash"])
            + float(executed_sales_cash_gain)
            - float(spent_cash_neg)
            - float(executed_clause_cash_spend)
            - float(executed_shield_cash_spend)
        )
        actual_projected_cash_with_pending = actual_projected_cash + float(queued_important_sales_eur)
        rem_squad_val_post = max(0.0, float(squad_val) - float(executed_sales_vm_sold))
        credit_line_post = float(credit_ratio) * rem_squad_val_post
        actual_is_safe = (
            (actual_projected_cash >= -0.5)
            if bool(ctx.get("is_kickoff_day"))
            else (actual_projected_cash + credit_line_post >= 0.0)
        )
        validated["projected_cash"] = actual_projected_cash
        validated["projected_cash_with_pending_sales"] = actual_projected_cash_with_pending
        validated["is_safe"] = actual_is_safe

        # 5E. Recompute Optimal MILP Starting XI when live mutations changed the squad (e.g., clausulazo / sale / counter-offer),
        #     then sync Biwenger Starting XI (`MORNING_FULL`, `POST_ROUND_SETTLEMENT`, `PRE_KICKOFF_SOLVENCY`, `FINAL_LINEUP_GUARD`,
        #     AND `PRE_CLAUSE_LOCK` whenever a clause/sale actually mutated our squad!).
        initial_owned_pids = (
            {int(x) for x in ctx["squad_df"]["player_id"].tolist() if pd.notna(x)}
            if (ctx.get("squad_df") is not None and not ctx["squad_df"].empty)
            else set()
        )
        owned_pids_now = (initial_owned_pids | acquired_pids_now) - sold_pids_now
        if (acquired_pids_now or sold_pids_now) and owned_pids_now:
            try:
                mkt_src = ctx.get("market_today_df")
                post_sq_parts: List[pd.DataFrame] = []
                seen_post_pids: Set[int] = set()
                if mkt_src is not None and not mkt_src.empty and "player_id" in mkt_src.columns:
                    sub_m = mkt_src[mkt_src["player_id"].isin(owned_pids_now)].copy()
                    if not sub_m.empty:
                        post_sq_parts.append(sub_m)
                        seen_post_pids.update(int(x) for x in sub_m["player_id"].tolist() if pd.notna(x))
                sq_src = ctx.get("squad_df")
                missing_post = owned_pids_now - seen_post_pids
                if missing_post and sq_src is not None and not sq_src.empty and "player_id" in sq_src.columns:
                    sub_s = sq_src[sq_src["player_id"].isin(missing_post)].copy()
                    if not sub_s.empty:
                        post_sq_parts.append(sub_s)
                if post_sq_parts:
                    post_sq = pd.concat(post_sq_parts, ignore_index=True).drop_duplicates(subset=["player_id"]).reset_index(drop=True)
                    post_milp = self.optimizer.solve_joint_lineup_and_solvency_milp(
                        squad_df=post_sq,
                        xp_table=xp_table,
                        efr_map=efr_map,
                        current_cash=actual_projected_cash,
                        must_be_solvent=False,
                    )
                    if post_milp.get("lineup_ids"):
                        approved_plan["lineup"] = {
                            "formation": post_milp["formation"],
                            "player_ids": post_milp["lineup_ids"],
                            "slots": post_milp["lineup_slots"],
                            "expected_points": post_milp["expected_xi_points"],
                        }
                        # Refresh `Tesis_Activos` for any newly acquired player so theses/Telegram stay in sync too
                        if not self.dry_run and ctx.get("is_live_api"):
                            try:
                                cur_theses = [
                                    t for t in (approved_plan.get("asset_theses") or [])
                                    if int(t.get("player_id") or 0) not in sold_pids_now
                                ]
                                cur_t_pids = {int(t.get("player_id") or 0) for t in cur_theses}
                                xp_map_post = {
                                    int(r["player_id"]): r for r in xp_table.to_dict("records")
                                } if (xp_table is not None and not xp_table.empty) else {}
                                for new_pid in sorted(acquired_pids_now - cur_t_pids):
                                    prow = post_sq[post_sq["player_id"] == new_pid]
                                    if prow.empty:
                                        continue
                                    pr_rec = prow.iloc[0]
                                    xp_r = xp_map_post.get(new_pid, {})
                                    xp_h_n = float(xp_r.get("xp_healthy", xp_r.get("xp_best", 0.0)) or 0.0)
                                    pr_eur = int(round(float(pd.to_numeric(pr_rec.get("precio"), errors="coerce") or 0.0)))
                                    cl_eur = int(round(float(pd.to_numeric(pr_rec.get("clausula_actual"), errors="coerce") or self.rules.compute_official_clause(pr_eur))))
                                    cur_theses.append({
                                        "player_id": new_pid,
                                        "nombre": str(pr_rec.get("nombre") or ""),
                                        "rol": "STRUCTURAL_STARTER" if xp_h_n >= 4.5 else "SPECULATIVE_FLIP",
                                        "fecha_compra": str(ctx["date"])[:10],
                                        "precio_compra": pr_eur,
                                        "precio_actual": pr_eur,
                                        "clausula_actual": cl_eur,
                                        "coste_reposicion": pr_eur,
                                        "escasez_tier": "SCARCE",
                                        "npv_hold": pr_eur,
                                        "npv_sell": int(round(pr_eur * 0.95)),
                                        "recomendacion_npv": "HOLD",
                                        "ultima_oferta": 0,
                                        "intocable": False,
                                        "forzar_venta": False,
                                        "tesis_resumen": f"STRUCTURAL_STARTER | xP_sano={xp_h_n:.1f} | Adquirido en vivo ({str(ctx['date'])[:10]})",
                                    })
                                approved_plan["asset_theses"] = cur_theses
                                self.memory.update_squad_theses(cur_theses, current_date=str(ctx["date"])[:10])
                            except Exception:
                                pass
            except Exception as e_pm:
                print(f"⚠️ Aviso recalculando XI post-ejecución: {e_pm}")

        lineup_info = approved_plan.get("lineup", {})
        final_lineup_slots = lineup_info.get("slots") or []
        final_has_gk = any(str(sl.get("linea") or "").upper() == "GK" for sl in final_lineup_slots)
        empty_gk_alert = bool(len(owned_pids_now) >= 10 and not final_has_gk)
        final_n_starters = len(lineup_info.get("player_ids") or [])
        empty_xi_slots_alert = bool(len(owned_pids_now) >= 8 and final_n_starters < 11)
        should_sync_lineup = (self.trigger_phase != "PRE_CLAUSE_LOCK") or bool(acquired_pids_now or sold_pids_now)
        if lineup_info and lineup_info.get("player_ids") and should_sync_lineup:
            if self.mode in ("SEMI_AUTO", "FULL_AUTO") or self.dry_run:
                try:
                    res = market_actions.set_lineup(
                        formation=lineup_info["formation"],
                        ordered_player_ids=lineup_info["player_ids"],
                    )
                    execution_results.append({"type": "LINEUP_SYNC", "formation": lineup_info["formation"], "res": res})
                except Exception as e:
                    execution_results.append({"type": "LINEUP_SYNC", "formation": lineup_info.get("formation", "UNKNOWN"), "res": {"status": "ERROR", "detail": str(e)}})

        # 5F. Top-K (`<= 5`) Preventive Market Listings Sync (Unlist stale -> List top-K)
        if self.trigger_phase == "MORNING_FULL" and StrategySettings.PREVENTIVE_MARKET_LISTING:
            if self.mode in ("SEMI_AUTO", "FULL_AUTO") or self.dry_run:
                try:
                    sync_res = market_actions.sync_market_listings(
                        desired_listings=approved_plan.get("preventive_listings", []),
                        currently_listed_pids=(set(ctx["currently_listed_pids"]) - sold_pids_now),
                        max_slots=self.rules.market_max_user_sales,
                    )
                    for sr in sync_res:
                        execution_results.append({"type": "MARKET_LISTING_SYNC", "res": sr})
                except Exception as e:
                    execution_results.append({"type": "MARKET_LISTING_SYNC", "res": {"status": "ERROR", "detail": str(e)}})
        else:
            approved_plan["preventive_listings"] = []

        # 5G. Reconcile Human-Gated Pending Decisions against Live/Post-Execution State
        offers_after = {
            int(pid): meta
            for pid, meta in (ctx.get("offers_meta_by_pid") or {}).items()
            if int(pid) not in sold_pids_now
        }
        if not offers_after and ctx.get("offers_map"):
            offers_after = {int(pid): amt for pid, amt in ctx["offers_map"].items() if int(pid) not in sold_pids_now}
        active_counter_offers = [
            co for co in (ctx.get("incoming_counter_offers") or [])
            if int(co.get("player_id", 0) or 0) not in acquired_pids_now
            and str(co.get("bot_action") or "") not in ("RECHAZADA_AUTO", "ACEPTADA_AUTO")
        ]
        reconciled_decisions: List[Dict[str, Any]] = []
        live_official_max_bid: Optional[float] = None
        if ctx.get("is_live_api"):
            live_official_max_bid = float(
                self.rules.compute_max_official_bid(
                    running_cash_for_clauses,
                    rem_squad_val_post,
                )
            )
        if not self.dry_run:
            reconciled_decisions = self.memory.reconcile_pending_decisions(
                owned_pids=owned_pids_now if owned_pids_now else None,
                clauses_open=bool(phase_ctx.clauses_open),
                waiting_offers_by_pid=offers_after,
                incoming_counter_offers=active_counter_offers,
                clause_locked_ids=ctx.get("clause_locked_ids"),
                market_listings_df=ctx.get("listings_df"),
                max_official_bid_eur=live_official_max_bid,
                is_live_state=bool(ctx.get("is_live_api")),
            )
            for rdec in reconciled_decisions:
                print(
                    f"🧹 Orden pendiente reconciliada [{rdec['decision_id']}]: "
                    f"{rdec['nombre']} -> {rdec['new_status']} ({rdec['reason']})"
                )
            pending_all = self.memory.get_pending_decisions("PENDING")
        else:
            raw_pending = self.memory.get_pending_decisions("PENDING")
            pending_sales_eur = sum(
                float(p.get("amount_eur") or 0.0)
                for p in raw_pending
                if str(p.get("action_type") or "").strip().upper() == "IMPORTANT_SALE"
            )
            dry_bid_ceiling = (live_official_max_bid + pending_sales_eur) if live_official_max_bid is not None else None
            pending_all = [
                p for p in raw_pending
                if self.memory._evaluate_pending_obsolescence(
                    row=p,
                    owned_pids=owned_pids_now if owned_pids_now else None,
                    clauses_open=bool(phase_ctx.clauses_open),
                    clause_locked_ids=ctx.get("clause_locked_ids"),
                    max_official_bid_eur=dry_bid_ceiling,
                ) is None
            ]

        # 6. Persist Cross-Session Strategic Journal Note
        scarcity_s = approved_plan.get("scarcity_summary") or {}
        pb_eur_note = int(round(float(ctx.get("pending_round_bonus_eur") or 0.0)))
        pb_tag = f" | PrimaPend=+{pb_eur_note:,}€" if pb_eur_note > 0 else ""
        self.memory.record_strategic_note(
            jornada_objetivo=ctx["target_jornada_num"],
            fase=f"{self.trigger_phase}:{phase_ctx.phase_name}",
            regimen_mercado=f"Libres>=5M:{scarcity_s.get('free_ge_5m', 0)},Libres>=10M:{scarcity_s.get('free_ge_10m', 0)}",
            plan_deuda_colateral=f"Caja={int(ctx['current_cash']):,}€{pb_tag} | ColateralTop5={int(approved_plan.get('top_k_liquid_collateral', 0)):,}€",
            objetivos_prioritarios=", ".join(b["nombre"] for b in approved_plan.get("market_bids", [])[:3]),
            notas_estrategicas=(
                f"XI {lineup_info.get('formation')} ({lineup_info.get('expected_points', 0):.1f} xP) | "
                f"Pujas={len(approved_plan.get('market_bids', []))} | PendientesHumano={len(pending_all)}"
            ),
            origen="AUTOPILOT",
        )

        if not self.dry_run and self.trigger_phase == "MORNING_FULL":
            self.memory.mark_round_event_fired(
                event_key=f"{ctx['date']}_MORNING_FULL",
                jornada_num=ctx["target_jornada_num"],
                trigger_type="MORNING_FULL",
                status="OK",
                summary=(
                    f"Modo={self.mode} | Pujas={len(approved_plan.get('market_bids', []))} | "
                    f"Escaparate={len(approved_plan.get('preventive_listings', []))}"
                ),
            )

        # Load outcomes executed ~1h ago by the 06:57 PRE_MARKET_CLOSE sniper & reconcile vs actual 07:03 /board + owned_pids!
        today_close_iso = _now_local().strftime("%Y-%m-%d") if self.use_live_delta else str(ctx.get("date") or "")[:10]
        raw_pre_close_outcomes = [
            row for row in self.memory.get_staged_bids_for_close_date(today_close_iso)
            if str(row.get("status") or "").upper() != "ARMED"
        ]
        pre_close_outcomes_today = self._reconcile_pre_close_outcomes(
            outcomes=raw_pre_close_outcomes,
            ctx=ctx,
            today_close_iso=today_close_iso,
        )
        sniper_missed_bids = [
            row for row in pre_close_outcomes_today
            if str(row.get("status") or "").upper() == "EXPIRED"
            and any(
                kw in str(row.get("execution_detail") or "").lower()
                for kw in ("sin ejecutar", "expirada", "abortado")
            )
        ]

        if not self.dry_run:
            arch_id = str(getattr(getattr(self.optimizer, "archetype", None), "archetype_id", None) or StrategySettings.ACTIVE_ARCHETYPE)
            self.memory.ensure_behavior_changelog_seeded(
                architecture_mode=f"{arch_id} | {self.mode}",
                force_sync=False,
            )
            audit_entries = self._build_cycle_audit_entries(
                ctx=ctx,
                phase_ctx=phase_ctx,
                approved_plan=approved_plan,
                validated=validated,
                execution_results=execution_results,
                queued_decisions=queued_decisions,
                reconciled_decisions=reconciled_decisions,
                pending_all=pending_all,
                arch_id=arch_id,
            )
            if sniper_missed_bids:
                now_dt_m = _now_local()
                sha_m, _, _ = _resolve_git_version_info()
                audit_entries.append({
                    "log_id": f"{now_dt_m.strftime('%Y%m%dT%H%M%S')}_SNIPER_MISSED_ALERT",
                    "fecha_hora": now_dt_m.strftime("%Y-%m-%d %H:%M:%S"),
                    "jornada": int(ctx.get("target_jornada_num") or 0),
                    "fase": f"{self.trigger_phase}:{phase_ctx.phase_name}",
                    "tipo_evento": "SNIPER_MISSED_ALERT",
                    "jugador": ", ".join(str(r.get("nombre") or "") for r in sniper_missed_bids[:5]),
                    "player_id": 0,
                    "importe_eur": sum(int(r.get("bid_blind") or 0) for r in sniper_missed_bids),
                    "estado": "ERROR",
                    "detalle": (
                        f"ALERTA CRÍTICA: {len(sniper_missed_bids)} puja(s) armadas para {today_close_iso} "
                        f"caducaron SIN ejecución del Sniper 06:57"
                    ),
                    "version_codigo": f"{sha_m} | {arch_id} | {self.mode}",
                })
            if empty_gk_alert or empty_xi_slots_alert:
                now_dt_gk = _now_local()
                sha_gk, _, _ = _resolve_git_version_info()
                ev_code_al = "EMPTY_GK_ALERT" if empty_gk_alert else "EMPTY_XI_SLOT_ALERT"
                lbl_al = "PORTERÍA VACÍA" if empty_gk_alert else f"XI INCOMPLETO ({final_n_starters}/11)"
                audit_entries.append({
                    "log_id": f"{now_dt_gk.strftime('%Y%m%dT%H%M%S')}_{ev_code_al}",
                    "fecha_hora": now_dt_gk.strftime("%Y-%m-%d %H:%M:%S"),
                    "jornada": int(ctx.get("target_jornada_num") or 0),
                    "fase": f"{self.trigger_phase}:{phase_ctx.phase_name}",
                    "tipo_evento": ev_code_al,
                    "jugador": lbl_al,
                    "player_id": 0,
                    "importe_eur": int(round(float(validated.get("projected_cash") or 0.0))),
                    "estado": "ERROR",
                    "detalle": (
                        f"ALERTA CRÍTICA: {lbl_al} (XI {lineup_info.get('formation')} con {final_n_starters}/11 titulares · "
                        f"clauses_open={phase_ctx.clauses_open} · h_cierre={phase_ctx.hours_to_clause_lock:.1f}h)"
                    ),
                    "version_codigo": f"{sha_gk} | {arch_id} | {self.mode}",
                })
            self.memory.record_agent_activity_batch(audit_entries)

        league_bulletin = ctx.get("league_bulletin") or {}

        # 7. Unified Daily Chronicle narrated by a random iconic football personality
        daily_summary_text = ""
        daily_narrator_meta: Dict[str, Any] = {}
        if generate_briefing:
            daily_summary_text, daily_narrator_meta = self._generate_daily_chronicle(
                ctx=ctx,
                plan=approved_plan,
                execution_results=execution_results,
                pending=pending_all,
                projected_cash=validated["projected_cash"],
                projected_cash_with_pending=validated.get("projected_cash_with_pending_sales", validated["projected_cash"]),
                is_solvent=validated["is_safe"],
                posture=final_mods.to_dict(),
                supervisor_res=supervisor_res,
                rival_negotiations=rival_negotiations,
                staged_pre_close_bids=staged_pre_close_bids,
                pre_close_outcomes_today=pre_close_outcomes_today,
            )

        cycle_summary = {
            "date": ctx["date"],
            "trigger_phase": self.trigger_phase,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "team_name": ctx["team_name"],
            "league_name": ctx["league_name"],
            "is_live_api": ctx["is_live_api"],
            "is_kickoff_day": ctx["is_kickoff_day"],
            "target_jornada_num": ctx["target_jornada_num"],
            "phase_context": phase_ctx.to_dict(),
            "strategy_posture": final_mods.to_dict(),
            "supervisor_report": supervisor_res,
            "rival_negotiations": rival_negotiations,
            "league_bulletin": league_bulletin,
            "staged_pre_close_bids": staged_pre_close_bids,
            "pre_close_outcomes_today": pre_close_outcomes_today,
            "sniper_missed_bids": sniper_missed_bids,
            "empty_gk_alert": empty_gk_alert,
            "empty_xi_slots_alert": empty_xi_slots_alert,
            "pending_round_bonus": ctx.get("pending_round_bonus") or {},
            "available_max_bid_initial": int(base_max_bid),
            "available_max_bid_effective": int(max(0.0, live_available_max_bid)),
            "high_value_clause_alerts": high_value_clause_alerts,
            "autonomous_clause_cap_eur": int(dyn_clause_cap),
            "starting_cash": ctx["current_cash"],
            "projected_cash": validated["projected_cash"],
            "projected_cash_with_pending_sales": validated.get("projected_cash_with_pending_sales", validated["projected_cash"]),
            "is_solvent": validated["is_safe"],
            "plan": approved_plan,
            "pending_decisions": pending_all,
            "reconciled_decisions": reconciled_decisions,
            "blocked_actions": validated["blocked"],
            "executions": execution_results,
            "daily_narrator": daily_narrator_meta,
            "daily_summary": daily_summary_text,
            "briefing": daily_summary_text,
            "easy_summary": daily_summary_text,
        }

        os.makedirs("./data/autopilot", exist_ok=True)
        with open("./data/autopilot/daily_plan_latest.json", "w", encoding="utf-8") as f:
            json.dump(cycle_summary, f, ensure_ascii=False, indent=2, default=str)

        if send_notifications:
            cycle_summary["notifications"] = self.notifier.dispatch_cycle_report(
                cycle_summary=cycle_summary,
                pending_decisions=pending_all,
                trigger_label=self.trigger_phase,
            )

        return cycle_summary

    def _build_cycle_audit_entries(
        self,
        ctx: Dict[str, Any],
        phase_ctx: RoundPhaseContext,
        approved_plan: Dict[str, Any],
        validated: Dict[str, Any],
        execution_results: List[Dict[str, Any]],
        queued_decisions: List[str],
        reconciled_decisions: List[Dict[str, Any]],
        pending_all: List[Dict[str, Any]],
        arch_id: str,
    ) -> List[Dict[str, Any]]:
        """Formats per-cycle summary and per-action execution events for `Bitacora_Agente`."""
        now_dt = _now_local()
        now_ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        ts_key = now_dt.strftime("%Y%m%dT%H%M%S")
        sha, _, _ = _resolve_git_version_info()
        ver_str = f"{sha} | {arch_id} | {self.mode}"
        jornada = int(ctx.get("target_jornada_num") or 0)
        fase = f"{self.trigger_phase}:{phase_ctx.phase_name}"
        lineup_info = approved_plan.get("lineup") or {}

        bids_by_name = {str(b.get("nombre", "")): b for b in (approved_plan.get("market_bids") or [])}
        sales_by_name = {
            str(s.get("nombre", "")): s
            for s in ((approved_plan.get("solvency_sales") or []) + (approved_plan.get("routine_sales") or []))
        }
        clauses_by_name = {
            str(c.get("nombre", "")): c
            for c in ((approved_plan.get("clause_snipes") or []) + (approved_plan.get("deferred_clause_snipes") or []))
        }
        shields_by_name = {str(sh.get("nombre", "")): sh for sh in (approved_plan.get("defensive_shields") or [])}
        pid_to_name: Dict[int, str] = {}
        for _df_src in (ctx.get("squad_df"), ctx.get("market_today_df")):
            if _df_src is not None and not _df_src.empty and "player_id" in _df_src.columns and "nombre" in _df_src.columns:
                for _r_pid, _r_nm in zip(_df_src["player_id"].tolist(), _df_src["nombre"].tolist()):
                    try:
                        _ip = int(_r_pid)
                        if _ip > 0 and _ip not in pid_to_name and str(_r_nm or "").strip():
                            pid_to_name[_ip] = str(_r_nm).strip()
                    except (ValueError, TypeError):
                        continue
        for _pl in (approved_plan.get("preventive_listings") or []):
            try:
                _ip = int(_pl.get("player_id") or 0)
                if _ip > 0 and str(_pl.get("nombre") or "").strip():
                    pid_to_name[_ip] = str(_pl["nombre"]).strip()
            except (ValueError, TypeError):
                continue

        exec_map = {
            "SOLVENCY_SALE": ("VENTA_SOLVENCIA", sales_by_name),
            "ROUTINE_SALE": ("VENTA_RUTINARIA", sales_by_name),
            "CLAUSE_SNIPE": ("CLAUSULA_SNIPE", clauses_by_name),
            "CLAUSE_DEFERRED": ("CLAUSULA_POSPUESTA", clauses_by_name),
            "DEFENSIVE_SHIELD": ("BLINDAJE", shields_by_name),
            "MARKET_BID": ("PUJA_MERCADO", bids_by_name),
            "STAGED_PRE_CLOSE_BID": ("RECAMARA_PUJA", {}),
            "LINEUP_SYNC": ("ALINEACION", {}),
            "MARKET_LISTING_SYNC": ("ESCAPARATE_VENTA", {}),
        }

        entries: List[Dict[str, Any]] = [
            {
                "log_id": f"{ts_key}_CICLO_{self.trigger_phase}",
                "fecha_hora": now_ts,
                "jornada": jornada,
                "fase": fase,
                "tipo_evento": "CICLO_AUTOPILOT",
                "jugador": "",
                "player_id": 0,
                "importe_eur": int(round(float(ctx.get("current_cash") or 0.0))),
                "estado": "SOLVENTE" if validated.get("is_safe") else "DEFICIT",
                "detalle": (
                    f"Caja={int(ctx.get('current_cash') or 0):,}€ | Proy={int(validated.get('projected_cash') or 0):,}€ | "
                    f"XI={lineup_info.get('formation')} ({float(lineup_info.get('expected_points') or 0.0):.1f} xP) | "
                    f"Pujas={len(approved_plan.get('market_bids', []))} | Ventas={len(approved_plan.get('all_sales', []))} | "
                    f"Escaparate={len(approved_plan.get('preventive_listings', []))} | Pendientes={len(pending_all)}"
                ),
                "version_codigo": ver_str,
            }
        ]

        for idx, ex in enumerate(execution_results or []):
            ex_type = str(ex.get("type") or "ACCION")
            ev_type, lookup = exec_map.get(ex_type, (ex_type[:40], {}))
            res_obj = ex.get("res") if isinstance(ex.get("res"), dict) else {}
            payload_obj = res_obj.get("payload") if isinstance(res_obj.get("payload"), dict) else {}
            body_obj = payload_obj.get("body") if isinstance(payload_obj.get("body"), dict) else {}
            target_name = str(ex.get("target") or res_obj.get("nombre") or ex.get("formation") or "")
            meta = lookup.get(target_name, {})
            pid_raw = (
                ex.get("player_id")
                or meta.get("player_id")
                or res_obj.get("player_id")
                or body_obj.get("player")
                or payload_obj.get("player")
                or 0
            )
            if not pid_raw and isinstance(payload_obj.get("url"), str) and "player=" in payload_obj["url"]:
                try:
                    pid_raw = int(payload_obj["url"].split("player=", 1)[1].split("&", 1)[0])
                except (ValueError, TypeError):
                    pid_raw = 0
            pid = int(pid_raw or 0)
            if not target_name and pid > 0:
                target_name = pid_to_name.get(pid, f"ID {pid}")
            amt = int(round(float(
                ex.get("amount")
                or meta.get("amount")
                or meta.get("sale_price")
                or meta.get("recommended_cash_spend")
                or res_obj.get("amount")
                or res_obj.get("price")
                or body_obj.get("price")
                or payload_obj.get("price")
                or 0
            )))
            status_s = str(res_obj.get("status") or ex.get("status") or "OK")

            if ex_type == "LINEUP_SYNC":
                detail_s = (
                    f"Formación={ex.get('formation') or lineup_info.get('formation')} | "
                    f"Titulares={len(lineup_info.get('player_ids') or [])} | xP={float(lineup_info.get('expected_points') or 0.0):.1f}"
                )
            elif ex_type == "MARKET_LISTING_SYNC":
                act_s = str(res_obj.get("action") or "list_player")
                err_s = str(res_obj.get("detail") or "").strip()
                detail_s = f"{act_s} | Ask={amt:,}€" if amt > 0 else act_s
                if err_s and status_s not in ("OK", "ALREADY_LISTED", "DRY_RUN"):
                    detail_s = f"{detail_s} | {err_s[:140]}"
            elif ex_type == "MARKET_BID" and meta:
                detail_s = (
                    f"{meta.get('regime')} | Seller={meta.get('seller')} | VM={int(meta.get('market_price') or 0):,}€ | "
                    f"xP={meta.get('xp_best')} (+{meta.get('delta_xp_xi')}) | EFR72h={int(meta.get('efr_72h') or 0):+,}€"
                )
            elif ex_type == "STAGED_PRE_CLOSE_BID":
                detail_s = (
                    f"Recámara cierre {res_obj.get('close_date', '')} | "
                    f"0r={int(res_obj.get('bid_0') or 0):,}€ · 1r={int(res_obj.get('bid_1') or 0):,}€ · "
                    f"2+r={int(res_obj.get('bid_2p') or 0):,}€ · ciegas={int(res_obj.get('bid_blind') or 0):,}€"
                )
            elif ex_type in ("SOLVENCY_SALE", "ROUTINE_SALE") and meta:
                detail_s = (
                    f"{meta.get('reason')} | Buyer={meta.get('buyer_name') or 'Mercado'} | "
                    f"VM={int(meta.get('market_price') or 0):,}€ | Prem={meta.get('offer_premium_pct')}%"
                )
            elif ex_type in ("CLAUSE_SNIPE", "CLAUSE_DEFERRED") and meta:
                detail_s = (
                    f"Seller={meta.get('seller')} | VM={int(meta.get('market_price') or 0):,}€ | "
                    f"+{meta.get('delta_xp_xi')} xP | Tier={meta.get('scarcity_tier')}"
                )
            else:
                detail_s = str(res_obj.get("detail") or res_obj.get("reason") or res_obj.get("action") or ex_type)

            entries.append({
                "log_id": f"{ts_key}_{idx:03d}_{ev_type}_{pid}",
                "fecha_hora": now_ts,
                "jornada": jornada,
                "fase": fase,
                "tipo_evento": ev_type,
                "jugador": target_name,
                "player_id": pid,
                "importe_eur": amt,
                "estado": status_s,
                "detalle": detail_s,
                "version_codigo": ver_str,
            })

        for idx, qid in enumerate(queued_decisions or []):
            entries.append({
                "log_id": f"{ts_key}_q_{idx:03d}_{qid}",
                "fecha_hora": now_ts,
                "jornada": jornada,
                "fase": fase,
                "tipo_evento": "ORDEN_ENCOLADA",
                "jugador": str(qid),
                "player_id": 0,
                "importe_eur": 0,
                "estado": "QUEUED_HUMAN",
                "detalle": f"Pendiente aprobación humana ({qid})",
                "version_codigo": ver_str,
            })

        for idx, rdec in enumerate(reconciled_decisions or []):
            entries.append({
                "log_id": f"{ts_key}_rec_{idx:03d}_{rdec.get('decision_id')}",
                "fecha_hora": now_ts,
                "jornada": jornada,
                "fase": fase,
                "tipo_evento": "RECONCILIACION",
                "jugador": str(rdec.get("nombre") or ""),
                "player_id": int(rdec.get("player_id") or 0),
                "importe_eur": int(rdec.get("amount_eur") or 0),
                "estado": str(rdec.get("new_status") or ""),
                "detalle": f"{rdec.get('decision_id')} | {rdec.get('action_type')} | {rdec.get('reason')}",
                "version_codigo": ver_str,
            })

        return entries

    def _evaluate_rival_negotiations(
        self,
        ctx: Dict[str, Any],
        approved_plan: Dict[str, Any],
        xp_table: pd.DataFrame,
    ) -> Dict[str, Any]:
        """Summarizes rival incoming offers, counter-offers, and outgoing bids with quantitative verdicts."""
        xp_idx = ClauseSniper._build_xp_idx(xp_table) if (xp_table is not None and not xp_table.empty) else {}
        sold_pids = {int(s.get("player_id", 0) or 0) for s in (approved_plan.get("all_sales") or [])}
        pending_sale_pids = {
            int(s.get("player_id", 0) or 0)
            for s in (approved_plan.get("routine_sales") or [])
            if self.mode == "SEMI_AUTO" and s.get("requires_human_approval")
        }
        xi_floor_by_pos: Dict[str, float] = {"GK": 2.5, "DF": 3.0, "MF": 3.2, "FW": 3.2}
        slots_by_line: Dict[str, List[float]] = {"GK": [], "DF": [], "MF": [], "FW": []}
        for sl in ((approved_plan.get("lineup") or {}).get("slots") or []):
            slots_by_line.setdefault(str(sl.get("linea", "MF")), []).append(float(sl.get("xp", 0.0)))
        for ln, vals in slots_by_line.items():
            if vals:
                xi_floor_by_pos[ln] = min(vals)

        outgoing_by_pid: Dict[int, Dict[str, Any]] = {}
        for ob in (ctx.get("outgoing_bids") or []):
            opid = int(ob.get("player_id", 0) or 0)
            if opid > 0:
                outgoing_by_pid[opid] = ob

        incoming_rival: List[Dict[str, Any]] = []
        for ro in (ctx.get("rival_incoming_offers") or []):
            pid = int(ro.get("player_id", 0) or 0)
            amt = int(ro.get("amount", 0) or 0)
            vm = int(ro.get("market_price", 0) or 0)
            m_amt = int(ro.get("machine_amount", 0) or 0)
            prem = int(ro.get("rival_premium_eur", 0) or 0)
            over_vm_pct = round(((amt - vm) / vm) * 100.0, 1) if vm > 0 else 0.0
            if pid in pending_sale_pids:
                bot_action = "PENDIENTE_OK"
                action_label = "⏳ Venta importante en espera de /aprobar"
            elif pid in sold_pids:
                bot_action = "ACEPTADA_SIMULACRO" if self.dry_run else "ACEPTADA"
                action_label = "🤝 Venta asignada al rival [Simulacro]" if self.dry_run else "✅ Oferta aceptada (NPV_SELL > NPV_HOLD)"
            else:
                bot_action = "RECHAZADA_SE_CONSERVA"
                action_label = "🛡️ Descartada — NPV_HOLD superior, se conserva"

            incoming_rival.append({
                "offer_id": int(ro.get("offer_id", 0) or 0),
                "player_id": pid,
                "nombre": str(ro.get("nombre") or f"ID {pid}"),
                "from_name": str(ro.get("from_name") or "Rival"),
                "amount": amt,
                "market_price": vm,
                "machine_amount": m_amt,
                "rival_premium_eur": prem,
                "over_vm_pct": over_vm_pct,
                "age_hours": ro.get("age_hours"),
                "bot_action": bot_action,
                "action_label": action_label,
            })

        counter_pids: Set[int] = set()
        counter_offers: List[Dict[str, Any]] = []
        for co in (ctx.get("incoming_counter_offers") or []):
            pid = int(co.get("player_id", 0) or 0)
            counter_pids.add(pid)
            amt = int(co.get("amount", 0) or 0)
            vm = int(co.get("market_price", 0) or 0)
            sub24 = int(co.get("subida_24h", 0) or 0)
            over_vm_pct = round(((amt - vm) / vm) * 100.0, 1) if vm > 0 else 0.0
            xp_row = xp_idx.get(pid, {})
            xp_best = float(xp_row.get("xp_best", 0.0))
            best_ln = str(xp_row.get("best_line", "MF"))
            delta_xp_xi = round(xp_best - float(xi_floor_by_pos.get(best_ln, 3.2)), 2) if xp_row else 0.0
            is_avail = bool(xp_row.get("is_available", True)) if xp_row else True
            paired_ob = outgoing_by_pid.get(pid, {})

            if (vm > 0 and (over_vm_pct >= 20.0 or (over_vm_pct >= 12.0 and sub24 < 0))) or not is_avail:
                verdict = "SOBREPRECIO_RECHAZAR"
                verdict_label = f"⛔ Sobreprecio ({over_vm_pct:+.1f}% vs VM) — Conviene rechazar"
            elif xp_best >= 4.0 and delta_xp_xi >= 0.45 and over_vm_pct <= 12.0 and sub24 >= -25_000:
                verdict = "ACEPTABLE_SI_MEJORA_XI"
                verdict_label = f"✅ Contraoferta competitiva (+{delta_xp_xi:.2f} xP XI, {over_vm_pct:+.1f}% vs VM)"
            elif xp_best >= 3.2 and over_vm_pct <= 12.0 and sub24 >= -40_000:
                verdict = "RAZONABLE_VALORAR"
                verdict_label = f"👀 Precio competitivo ({over_vm_pct:+.1f}% vs VM · {xp_best:.1f} xP)"
            else:
                verdict = "CARO_DESCARTAR"
                verdict_label = f"⚠️ Poco margen ({over_vm_pct:+.1f}% vs VM) — Descartar"

            counter_offers.append({
                "offer_id": int(co.get("offer_id", 0) or 0),
                "player_id": pid,
                "nombre": str(co.get("nombre") or f"ID {pid}"),
                "from_name": str(co.get("from_name") or "Rival"),
                "amount": amt,
                "market_price": vm,
                "subida_24h": sub24,
                "over_vm_pct": over_vm_pct,
                "xp_best": round(xp_best, 2),
                "delta_xp_xi": delta_xp_xi,
                "age_hours": co.get("age_hours"),
                "matching_outgoing_offer_id": int(paired_ob.get("offer_id", 0) or 0),
                "matching_outgoing_amount": int(paired_ob.get("amount", 0) or 0),
                "verdict": verdict,
                "verdict_label": verdict_label,
                "bot_action": "EVALUADA",
                "action_label": verdict_label,
            })

        outgoing_list: List[Dict[str, Any]] = []
        total_locked = 0
        for ob in (ctx.get("outgoing_bids") or []):
            pid = int(ob.get("player_id", 0) or 0)
            amt = int(ob.get("amount", 0) or 0)
            total_locked += amt
            vm = int(ob.get("market_price", 0) or 0)
            over_vm_pct = round(((amt - vm) / vm) * 100.0, 1) if vm > 0 else 0.0
            age_h = ob.get("age_hours")
            has_co = pid in counter_pids
            if has_co:
                st_lbl = "Con contraoferta rival"
            elif age_h is not None and float(age_h) >= 48.0:
                st_lbl = f"Estancada ({int(float(age_h) // 24)}d · bloquea margen)"
            else:
                st_lbl = "Esperando respuesta"
            outgoing_list.append({
                "offer_id": int(ob.get("offer_id", 0) or 0),
                "player_id": pid,
                "nombre": str(ob.get("nombre") or f"ID {pid}"),
                "to_name": str(ob.get("to_name") or "Mercado"),
                "amount": amt,
                "market_price": vm,
                "over_vm_pct": over_vm_pct,
                "age_hours": age_h,
                "has_counter_offer": has_co,
                "bot_action": "ACTIVA",
                "status_label": st_lbl,
            })

        return {
            "incoming_rival_offers": incoming_rival,
            "counter_offers": counter_offers,
            "outgoing_bids": outgoing_list,
            "total_locked_credit_eur": int(total_locked),
            "freed_credit_eur": 0,
            "remaining_locked_credit_eur": int(total_locked),
        }

    def _execute_rival_negotiations_cleanup(
        self,
        rival_negotiations: Dict[str, Any],
        ctx: Dict[str, Any],
        approved_plan: Dict[str, Any],
        market_actions: BiwengerMarketActions,
        phase_ctx: RoundPhaseContext,
        base_max_bid: float,
        execution_results: List[Dict[str, Any]],
        queued_decisions: List[str],
    ) -> Dict[str, Any]:
        """Executes safe negotiation actions: reject overpriced counterOffers, accept high-alpha deals, cancel stale bids."""
        can_clean_bids = (
            self.mode == "FULL_AUTO"
            or (self.mode == "SEMI_AUTO" and StrategySettings.AUTONOMOUS_BIDS_IN_SEMI_AUTO)
            or self.dry_run
        )
        freed_credit_eur = 0.0
        spent_cash = 0.0
        spent_credit = 0.0
        cancelled_outgoing_ids: Set[int] = set()
        acquired_pids: Set[int] = set()
        net_squad_size = (
            len(ctx.get("squad_df", pd.DataFrame()))
            - len(approved_plan.get("all_sales") or [])
        )
        max_squad = int(getattr(self.rules, "team_max_size", 22) or 22)

        # 1. Process incoming counterOffers from rivals
        for co in (rival_negotiations.get("counter_offers") or []):
            co_oid = int(co.get("offer_id", 0) or 0)
            co_pid = int(co.get("player_id", 0) or 0)
            co_amt = int(co.get("amount", 0) or 0)
            orig_oid = int(co.get("matching_outgoing_offer_id", 0) or 0)
            orig_amt = int(co.get("matching_outgoing_amount", 0) or 0)
            verdict = str(co.get("verdict") or "")

            if verdict == "SOBREPRECIO_RECHAZAR" and can_clean_bids and co_oid > 0:
                try:
                    res = market_actions.reject_offer(co_oid)
                    execution_results.append({
                        "type": "RIVAL_COUNTER_REJECT",
                        "target": co["nombre"],
                        "amount": co_amt,
                        "res": res,
                    })
                except Exception as e:
                    execution_results.append({"type": "RIVAL_COUNTER_REJECT", "target": co["nombre"], "res": {"status": "ERROR", "detail": str(e)}})
                if orig_oid > 0 and orig_oid not in cancelled_outgoing_ids:
                    try:
                        c_res = market_actions.cancel_offer(orig_oid)
                        if self._is_action_succeeded(c_res):
                            cancelled_outgoing_ids.add(orig_oid)
                            freed_credit_eur += float(orig_amt)
                        execution_results.append({
                            "type": "RIVAL_BID_CANCEL",
                            "target": co["nombre"],
                            "amount": orig_amt,
                            "res": c_res,
                        })
                    except Exception as e:
                        execution_results.append({"type": "RIVAL_BID_CANCEL", "target": co["nombre"], "res": {"status": "ERROR", "detail": str(e)}})
                co["bot_action"] = "RECHAZADA_SIMULACRO" if self.dry_run else "RECHAZADA_AUTO"
                co["action_label"] = (
                    "⛔ Contraoferta rechazada y puja cancelada [Simulacro]"
                    if self.dry_run
                    else "⛔ Contraoferta rechazada y puja cancelada (+crédito liberado)"
                )

            elif verdict == "ACEPTABLE_SI_MEJORA_XI" and co_oid > 0:
                if phase_ctx.must_be_solvent_now:
                    # On kickoff day, NEVER spend credit on a rival counter-offer (risks 0-point insolvent round!)
                    avail_now = max(0.0, float(ctx.get("current_cash") or 0.0) - spent_cash)
                else:
                    avail_now = float(base_max_bid) + freed_credit_eur - spent_credit
                has_slot = (net_squad_size + len(acquired_pids)) < max_squad
                if has_slot and co_amt <= avail_now:
                    if self.mode == "SEMI_AUTO" and not self.dry_run:
                        dec_id = self.memory.queue_pending_decision(
                            action_type="RIVAL_COUNTER_OFFER",
                            player_id=co_pid,
                            nombre=co["nombre"],
                            amount_eur=co_amt,
                            market_price_eur=int(co.get("market_price", co_amt)),
                            counterparty=str(co.get("from_name", "Rival")),
                            offer_id=co_oid,
                            rationale=co.get("verdict_label", "Contraoferta rival competitiva"),
                            expires_hours=max(4, min(24, int(max(4.0, phase_ctx.hours_to_kickoff)))),
                            payload=co,
                        )
                        queued_decisions.append(dec_id)
                        co["bot_action"] = "PENDIENTE_OK"
                        co["action_label"] = "⏳ Contraoferta favorable en espera de /aprobar"
                    elif self.mode == "FULL_AUTO" or self.dry_run:
                        try:
                            a_res = market_actions.accept_offer(co_oid)
                            ok_acc = self._is_action_succeeded(a_res)
                            if ok_acc:
                                spent_cash += float(co_amt)
                                spent_credit += float(co_amt)
                                acquired_pids.add(co_pid)
                                if orig_oid > 0 and orig_oid not in cancelled_outgoing_ids:
                                    cancelled_outgoing_ids.add(orig_oid)
                                    freed_credit_eur += float(orig_amt)
                            execution_results.append({
                                "type": "RIVAL_COUNTER_ACCEPT",
                                "target": co["nombre"],
                                "amount": co_amt,
                                "res": a_res,
                            })
                            if ok_acc:
                                co["bot_action"] = "ACEPTADA_SIMULACRO" if self.dry_run else "ACEPTADA_AUTO"
                                co["action_label"] = "✅ Contraoferta aceptada [Simulacro]" if self.dry_run else "✅ Contraoferta aceptada automáticamente"
                            else:
                                co["bot_action"] = "ERROR_ACEPTAR"
                                co["action_label"] = f"⚠️ No aceptada ({(a_res or {}).get('status', 'ERROR')})"
                        except Exception as e:
                            execution_results.append({"type": "RIVAL_COUNTER_ACCEPT", "target": co["nombre"], "res": {"status": "ERROR", "detail": str(e)}})

        # 2. Cancel stale unanswered outgoing bids (>= 48h) that lock available_max_bid
        for ob in (rival_negotiations.get("outgoing_bids") or []):
            ob_oid = int(ob.get("offer_id", 0) or 0)
            ob_amt = int(ob.get("amount", 0) or 0)
            if ob_oid in cancelled_outgoing_ids:
                ob["bot_action"] = "CANCELADA_SIMULACRO" if self.dry_run else "CANCELADA_AUTO"
                ob["status_label"] = "🧹 Puja cancelada tras contraoferta cara [Simulacro]" if self.dry_run else "🧹 Puja cancelada tras contraoferta cara"
                continue
            age_h = ob.get("age_hours")
            if can_clean_bids and ob_oid > 0 and not ob.get("has_counter_offer") and age_h is not None and float(age_h) >= 48.0:
                try:
                    c_res = market_actions.cancel_offer(ob_oid)
                    ok_can = self._is_action_succeeded(c_res)
                    if ok_can:
                        cancelled_outgoing_ids.add(ob_oid)
                        freed_credit_eur += float(ob_amt)
                        if not self.dry_run:
                            self.memory.record_rival_bid_cooldown(
                                player_id=int(ob.get("player_id") or 0),
                                seller_name=str(ob.get("to_name") or ""),
                                cancelled_amount_eur=ob_amt,
                                today_iso=str(ctx.get("date") or "")[:10],
                                cooldown_days=4,
                            )
                    execution_results.append({
                        "type": "RIVAL_BID_CANCEL",
                        "target": ob["nombre"],
                        "amount": ob_amt,
                        "res": c_res,
                    })
                    if ok_can:
                        ob["bot_action"] = "CANCELADA_STALE_SIMULACRO" if self.dry_run else "CANCELADA_STALE"
                        ob["status_label"] = (
                            f"🧹 Puja estancada ({int(float(age_h) // 24)}d) cancelada [Simulacro · +{ob_amt/1e6:.2f}M margen]"
                            if self.dry_run
                            else f"🧹 Puja estancada ({int(float(age_h) // 24)}d) cancelada (+{ob_amt/1e6:.2f}M margen)"
                        )
                    else:
                        ob["bot_action"] = "ERROR_CANCELAR"
                        ob["status_label"] = f"⚠️ Error cancelando puja ({(c_res or {}).get('status', 'ERROR')})"
                except Exception as e:
                    execution_results.append({"type": "RIVAL_BID_CANCEL", "target": ob["nombre"], "res": {"status": "ERROR", "detail": str(e)}})

        rival_negotiations["freed_credit_eur"] = int(freed_credit_eur)
        rival_negotiations["remaining_locked_credit_eur"] = max(
            0, int(rival_negotiations.get("total_locked_credit_eur", 0) or 0) - int(freed_credit_eur)
        )
        return {
            "freed_credit_eur": freed_credit_eur,
            "spent_cash": spent_cash,
            "spent_credit": spent_credit,
            "cancelled_outgoing_ids": cancelled_outgoing_ids,
            "acquired_pids": acquired_pids,
        }

    @staticmethod
    def _format_bulletin_prompt_lines(league_bulletin: Optional[Dict[str, Any]]) -> str:
        if not isinstance(league_bulletin, dict) or not any(league_bulletin.values()):
            return "Sin novedades recientes registradas en el muro de la liga."
        lines: List[str] = []
        ms = league_bulletin.get("my_standings") or {}
        if ms:
            lines.append(
                f"Clasificación: #{ms.get('rank')}/{ms.get('total_managers')} ({ms.get('points')} pts, "
                f"a {ms.get('points_to_leader', 0)} pts del líder {ms.get('leader_name', '')})."
            )
        for c in (league_bulletin.get("clauses") or [])[:4]:
            tag = " [TE AFECTA]" if c.get("involves_me") else ""
            lines.append(
                f"Clausulazo{tag}: {c.get('to_name')} fichó a {c.get('nombre')} ({c.get('from_name')}) por {int(c.get('amount', 0)):,}€ ({c.get('date_iso', '')})."
            )
        for d in (league_bulletin.get("manager_deals") or [])[:4]:
            tag = " [TUYO]" if d.get("involves_me") else ""
            bids_txt = f" ({d.get('bid_count')} pujas)" if int(d.get("bid_count", 1) or 1) > 1 else ""
            lines.append(
                f"Fichaje{tag}: {d.get('to_name')} -> {d.get('nombre')} desde {d.get('from_name')} por {int(d.get('amount', 0)):,}€{bids_txt}."
            )
        for sh in (league_bulletin.get("clause_shields") or [])[:2]:
            lines.append(f"Blindaje rival: {sh.get('user_name')} subió cláusula de {sh.get('nombre')} hasta {int(sh.get('release_clause', 0)):,}€.")
        for inj in (league_bulletin.get("injury_alerts") or [])[:3]:
            lines.append(f"Parte médico LaLiga: {inj.get('nombre')} ({inj.get('team')}, {int(inj.get('price', 0))//1000}k€) -> {inj.get('status')}.")
        return " | ".join(lines) or "Sin novedades destacadas."

    @staticmethod
    def _format_rival_neg_prompt_lines(rival_negotiations: Optional[Dict[str, Any]]) -> str:
        if not isinstance(rival_negotiations, dict):
            return "Ninguna negociación activa con rivales."
        parts: List[str] = []
        for ro in (rival_negotiations.get("incoming_rival_offers") or []):
            extra = f" (+{ro['rival_premium_eur']:,}€ vs Máquina)" if ro.get("rival_premium_eur") else ""
            parts.append(
                f"Oferta de {ro['from_name']} por tu {ro['nombre']}: {ro['amount']:,}€{extra} -> {ro.get('action_label', '')}"
            )
        for co in (rival_negotiations.get("counter_offers") or []):
            parts.append(
                f"Contraoferta de {co['from_name']} por {co['nombre']}: pide {co['amount']:,}€ "
                f"(VM {co['market_price']:,}€, {co['over_vm_pct']:+.1f}%) -> {co.get('action_label') or co.get('verdict_label', '')}"
            )
        for ob in (rival_negotiations.get("outgoing_bids") or []):
            parts.append(
                f"Puja tuya hacia {ob['to_name']} por {ob['nombre']}: {ob['amount']:,}€ ({ob.get('status_label', '')})"
            )
        if rival_negotiations.get("freed_credit_eur"):
            parts.append(
                f"Crédito liberado al limpiar pujas/contraofertas: +{rival_negotiations['freed_credit_eur']:,}€ "
                f"(Puja máxima efectiva restante: {rival_negotiations.get('effective_available_max_bid', 0):,}€)"
            )
        elif rival_negotiations.get("total_locked_credit_eur"):
            parts.append(f"Crédito total comprometido en pujas abiertas: {rival_negotiations['total_locked_credit_eur']:,}€")
        return " | ".join(parts) if parts else "Ninguna negociación activa con rivales."

    def _reconcile_pre_close_outcomes(
        self,
        outcomes: List[Dict[str, Any]],
        ctx: Dict[str, Any],
        today_close_iso: str,
    ) -> List[Dict[str, Any]]:
        """
        Reconciles 06:57 Sniper `EXECUTED` bids against actual 07:03 market settlement
        (`/board` `today_market_auctions` + current live `owned_pids` squad) so emails,
        chronicles, and `Pujas_Recamara` NEVER misreport a lost bid as a won signing.
        """
        if not outcomes:
            return []

        squad_df = ctx.get("squad_df")
        owned_pids: Set[int] = set()
        if isinstance(squad_df, pd.DataFrame) and not squad_df.empty and "player_id" in squad_df.columns:
            owned_pids = {
                int(x) for x in pd.to_numeric(squad_df["player_id"], errors="coerce").dropna().astype(int).tolist()
                if int(x) > 0
            }

        team_id = int(ctx.get("team_id") or 0)
        team_name_low = str(ctx.get("team_name") or "").strip().lower()
        bulletin = ctx.get("league_bulletin") if isinstance(ctx.get("league_bulletin"), dict) else {}
        auctions_by_pid: Dict[int, Dict[str, Any]] = {}
        for auc in (bulletin.get("today_market_auctions") or []):
            if not isinstance(auc, dict):
                continue
            apid = int(auc.get("player_id") or 0)
            if apid <= 0:
                continue
            d_iso = str(auc.get("date_iso") or "")[:10]
            age_h = auc.get("hours_ago")
            if d_iso == today_close_iso or (age_h is not None and float(age_h) <= 18.0):
                # Prefer most recent auction entry for this player
                if apid not in auctions_by_pid:
                    auctions_by_pid[apid] = auc

        # Also check whether 07:03 settlement has already passed for `today_close_iso`
        now_loc = _now_local()
        now_iso = now_loc.strftime("%Y-%m-%d")
        past_settlement = (
            (now_iso > today_close_iso)
            or (now_iso == today_close_iso and (now_loc.hour > 7 or (now_loc.hour == 7 and now_loc.minute >= 10)))
        )

        reconciled: List[Dict[str, Any]] = []
        db_updates: List[Dict[str, Any]] = []

        for raw_row in outcomes:
            row = dict(raw_row)
            st_u = str(row.get("status") or "").upper()
            pid = int(row.get("player_id") or 0)
            exec_amt = int(row.get("executed_amount") or 0)
            if st_u not in ("EXECUTED", "WON", "OUTBID"):
                reconciled.append(row)
                continue

            auc = auctions_by_pid.get(pid)
            new_status = st_u
            new_detail = str(row.get("execution_detail") or "")

            if pid > 0 and pid in owned_pids:
                new_status = "WON"
                if auc and int(auc.get("amount") or 0) > 0:
                    row["winning_amount"] = int(auc["amount"])
                    row["winner_name"] = str(auc.get("winner_name") or ctx.get("team_name") or "")
                new_detail = f"Fichaje ganado a las 07:03 ({exec_amt:,} €)"
            elif auc is not None:
                w_id = int(auc.get("winner_id") or 0)
                w_name = str(auc.get("winner_name") or "Rival")
                w_amt = int(auc.get("amount") or 0)
                if (team_id > 0 and w_id == team_id) or (team_name_low and w_name.strip().lower() == team_name_low):
                    new_status = "WON"
                    row["winner_name"] = w_name
                    row["winning_amount"] = w_amt
                    new_detail = f"Fichaje ganado a las 07:03 ({w_amt:,} €)"
                else:
                    new_status = "OUTBID"
                    row["winner_name"] = w_name
                    row["winning_amount"] = w_amt
                    diff_e = max(0, w_amt - exec_amt)
                    new_detail = f"Puja superada por {w_name} ({w_amt:,} €, diff -{diff_e:,} €)"
            elif st_u == "EXECUTED" and past_settlement and self.use_live_delta:
                # Past 07:10 local time and player is NOT in our live squad -> definitely lost the auction
                new_status = "OUTBID"
                new_detail = f"Puja no ganada tras resolución 07:03 (pujamos {exec_amt:,} €)"

            row["status"] = new_status
            row["execution_detail"] = new_detail
            reconciled.append(row)

            if new_status != st_u and row.get("stage_id"):
                db_updates.append({
                    "stage_id": str(row["stage_id"]),
                    "status": new_status,
                    "live_rivals_seen": str(row.get("live_rivals_seen") or ""),
                    "executed_amount": exec_amt,
                    "execution_detail": new_detail,
                })

        if db_updates and not self.dry_run:
            try:
                self.memory.update_staged_bids_batch(db_updates)
            except Exception as e_rec:
                print(f"⚠️ No se pudo persistir reconciliación WON/OUTBID en Pujas_Recamara: {e_rec}")

        return reconciled

    def _generate_daily_chronicle(
        self,
        ctx: Dict[str, Any],
        plan: Dict[str, Any],
        execution_results: List[Dict[str, Any]],
        pending: List[Dict[str, Any]],
        projected_cash: float,
        is_solvent: bool,
        posture: Optional[Dict[str, Any]] = None,
        supervisor_res: Optional[Dict[str, Any]] = None,
        rival_negotiations: Optional[Dict[str, Any]] = None,
        projected_cash_with_pending: Optional[float] = None,
        force_narrator_id: Optional[str] = None,
        staged_pre_close_bids: Optional[List[Dict[str, Any]]] = None,
        pre_close_outcomes_today: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Generates a single unified, humorous, strictly factual closing chronicle narrated by a
        randomly selected iconic football personality (without consecutive repeats).
        Uses `response_format={}` so OpenRouter/OpenAI/DeepSeek failover works cleanly for prose,
        and guarantees a rich in-character fallback (never returning `"None"`).
        """
        from src.tools.notifications.football_narrators import (
            build_chronicle_prompts,
            build_offline_chronicle,
            select_daily_narrator,
        )

        persona = select_daily_narrator(
            memory_ledger=getattr(self, "memory", None),
            date_str=str(ctx.get("date") or ""),
            dry_run=bool(getattr(self, "dry_run", False)),
            force_id=force_narrator_id,
        )

        def _eur(val: Any) -> str:
            return f"{int(round(float(val or 0))):,}".replace(",", ".") + " €"

        lu = plan.get("lineup") or {}
        xi_names = ", ".join(s["nombre"] for s in (lu.get("slots") or [])) or "Sin cambios"
        bids = ", ".join(f"{b['nombre']} ({_eur(b['amount'])})" for b in (plan.get("market_bids") or [])) or "Ninguna"
        sales = ", ".join(
            f"{s['nombre']} ({_eur(s['sale_price'])}"
            f"{' a ' + str(s['buyer_name']) if s.get('is_rival_buyer') and s.get('buyer_name') else ''})"
            for s in (plan.get("all_sales") or [])
        ) or "Ninguna"

        clause_status_by_target: Dict[str, str] = {}
        for ex in execution_results:
            tp = str(ex.get("type") or "")
            tgt = str(ex.get("target") or "")
            if tp in ("CLAUSE_DEFERRED", "CLAUSE_SNIPE") and tgt:
                st = str((ex.get("res") or {}).get("status") or "")
                if st == "DEFERRED_TO_PRE_LOCK":
                    clause_status_by_target[tgt] = "DIFERIDO A VENTANA PRE-CIERRE"
                elif st == "ERROR" or st.startswith("HTTP_") or st in ("BLOCKED_UNVERIFIED", "SKIPPED_LOW_QUOTA", "FAILED"):
                    clause_status_by_target[tgt] = f"ERROR AL EJECUTAR ({st})"
                elif st in ("DRY_RUN", "DRY_RUN_SIMULATED"):
                    clause_status_by_target[tgt] = "SIMULADO"
                elif st == "OK":
                    clause_status_by_target[tgt] = "EJECUTADO"
                else:
                    clause_status_by_target[tgt] = st or "DESCONOCIDO"

        all_clauses_for_chronicle = list(plan.get("clause_snipes") or []) + list(plan.get("deferred_clause_snipes") or [])
        clauses = ", ".join(
            f"{c['nombre']} ({int(c['amount']):,} € a {c.get('seller', '')} · "
            f"{('DIFERIDO A PRE_CLAUSE_LOCK (faltan ' + str(c.get('hours_to_lock', '?')) + 'h)') if c.get('deferred_to') else clause_status_by_target.get(str(c['nombre']), 'EN COLA /aprobar' if self.mode == 'SEMI_AUTO' else 'PLANIFICADO')})"
            for c in all_clauses_for_chronicle
        ) or "Ninguno"
        shields = ", ".join(
            f"{sh['nombre']} (+{int(sh['recommended_cash_spend']):,} €)"
            for sh in (plan.get("defensive_shields") or [])
        ) or "Ninguno"
        listings = ", ".join(
            f"{p['nombre']} ({int(p['asking_price']):,} €)"
            for p in (plan.get("preventive_listings") or [])
        ) or "Ninguno"
        rival_str = self._format_rival_neg_prompt_lines(rival_negotiations)
        bulletin_str = self._format_bulletin_prompt_lines(ctx.get("league_bulletin"))

        cash_pend_txt = ""
        if projected_cash_with_pending is not None and abs(float(projected_cash_with_pending) - float(projected_cash)) > 10_000:
            cash_pend_txt = f" (o {int(projected_cash_with_pending):,} € si apruebas las ventas importantes)"

        errors = [
            f"{ex.get('type')}: {ex.get('target', '')} -> {ex.get('res', {}).get('detail', '')}"
            for ex in execution_results
            if isinstance(ex.get("res"), dict) and ex["res"].get("status") == "ERROR"
        ]
        pending_summary = ", ".join(
            f"{p.get('action_type', '')}: {p.get('nombre', '')} ({int(p.get('amount_eur', 0) or 0):,} €)"
            for p in (pending or [])[:4]
        )

        p_info = posture or {}
        posture_line = (
            f"Puesto #{p_info.get('my_rank', '?')}/{p_info.get('total_managers', '?')}, "
            f"diferencia con el líder {p_info.get('gap_to_leader', 0):+.0f} pts — "
            f"{(p_info.get('extra') or {}).get('llm_rationale') or p_info.get('rationale') or 'Equilibrado'}"
        )

        staged_str = ", ".join(
            f"{b['nombre']} (0 riv: {_eur(b.get('bid_0_rivals') or b.get('amount'))} / ciegas: {_eur(b.get('bid_blind') or b.get('amount'))}"
            f"{' [reserva]' if b.get('is_backup') else ''})"
            for b in (staged_pre_close_bids or [])
        )
        def _fmt_pre_close_fact(r: Dict[str, Any]) -> str:
            st = str(r.get("status") or "").upper()
            nm = str(r.get("nombre") or "")
            amt_i = int(r.get("executed_amount") or 0)
            riv_s = f", rivales vistos={r.get('live_rivals_seen')}" if r.get("live_rivals_seen") else ""
            if st == "WON":
                return f"{nm}: FICHAJE GANADO ({_eur(amt_i)}{riv_s})"
            if st == "OUTBID":
                w_nm = str(r.get("winner_name") or "").strip()
                w_amt = int(r.get("winning_amount") or 0)
                if w_nm and w_amt > 0:
                    return f"{nm}: PUJA PERDIDA (pujamos {_eur(amt_i)}, ganó {w_nm} por {_eur(w_amt)}{riv_s})"
                return f"{nm}: PUJA PERDIDA (pujamos {_eur(amt_i)}, superada por rival{riv_s})"
            if st == "EXECUTED":
                return f"{nm}: PUJA ENVIADA PENDIENTE DE RESOLUCIÓN ({_eur(amt_i)}{riv_s})"
            return f"{nm}: NO PUJADA [{st}] ({str(r.get('execution_detail') or '').strip()})"

        pre_close_str = ", ".join(_fmt_pre_close_fact(r) for r in (pre_close_outcomes_today or []))

        eff_max_bid = int((rival_negotiations or {}).get("effective_available_max_bid", ctx.get("available_max_bid", 0)) or 0)
        facts: Dict[str, Any] = {
            "team_name": ctx.get("team_name", "Mi Equipo"),
            "league_name": ctx.get("league_name", "Liga Biwenger"),
            "date": ctx.get("date", ""),
            "mode": self.mode,
            "dry_run": self.dry_run,
            "target_jornada_num": ctx.get("target_jornada_num", "?"),
            "posture_line": posture_line,
            "current_cash_str": _eur(ctx.get("current_cash", 0)),
            "projected_cash_str": _eur(projected_cash),
            "cash_pending_note": cash_pend_txt,
            "max_bid_str": _eur(eff_max_bid),
            "is_solvent": bool(is_solvent),
            "formation": lu.get("formation", "4-4-2"),
            "xi_names": xi_names,
            "bids": bids,
            "staged_bids": staged_str,
            "pre_close_outcomes": pre_close_str,
            "sales": sales,
            "rival_neg": rival_str,
            "clauses": clauses,
            "shields": shields,
            "listings": listings,
            "bulletin": bulletin_str,
            "pending_count": len(pending or []),
            "pending_summary": pending_summary,
            "errors": ", ".join(errors) if errors else "Ninguno",
        }

        sys_prompt, user_prompt = build_chronicle_prompts(
            persona=persona,
            facts=facts,
            trigger_phase=self.trigger_phase,
        )

        try:
            client = TieredLLMRouter.get_client(tier="daily")
            if client is not None:
                resp = client.call(
                    prompt=user_prompt,
                    system_prompt=sys_prompt,
                    temperature=0.88,
                    response_format={},
                )
                clean = str(resp).strip() if resp is not None else ""
                if clean and clean.lower() not in ("none", "null", "n/a"):
                    return clean, persona.to_dict()
        except Exception as e:
            print(f"⚠️ Aviso generando crónica diaria con {persona.name}: {e}")

        fallback_txt = build_offline_chronicle(
            persona=persona,
            facts=facts,
            trigger_phase=self.trigger_phase,
        )
        return fallback_txt, persona.to_dict()


def main():
    import sys
    import argparse
    import traceback
    parser = argparse.ArgumentParser(description="Run Fantasy Champion v3 Autopilot")
    parser.add_argument("--mode", default=None, choices=["DRY_RUN", "SEMI_AUTO", "FULL_AUTO"])
    parser.add_argument("--phase", default="MORNING_FULL", choices=list(VALID_TRIGGER_PHASES))
    parser.add_argument("--date", default=None, help="Historical/override date YYYY-MM-DD (disables live API delta)")
    parser.add_argument("--notify", action="store_true", help="Send Email + Telegram report after execution")
    parser.add_argument("--no-briefing", action="store_true", help="Skip LLM text synthesis")
    args = parser.parse_args()

    eff_mode = args.mode or StrategySettings.AUTOPILOT_MODE
    print(f"🚀 Iniciando Autopilot v3 | Modo: {eff_mode} | Fase: {args.phase} | Fecha: {args.date or 'LIVE'}...")
    try:
        runner = AutopilotRunner(
            mode=eff_mode,
            today_date=args.date,
            trigger_phase=args.phase,
            use_live_delta=(args.date is None),
        )
        res = runner.execute_cycle(
            generate_briefing=(not args.no_briefing),
            send_notifications=args.notify,
        )

        print("\n=== RESUMEN EJECUTIVO AUTOPILOT v3 ===")
        print(f"Equipo: {res['team_name']} ({res['league_name']}) | Fecha: {res['date']} | Fase: {res['phase_context']['phase_name']}")
        print(f"Modo: {res['mode']} (DryRun={res['dry_run']}) | Solvente: {res['is_solvent']} | Cláusulas Abiertas: {res['plan']['clauses_open']}")
        print(f"Saldo Inicial: {res['starting_cash']:,} € -> Saldo Proyectado: {res['projected_cash']:,} €")
        print(f"Once Titular MILP J{res['target_jornada_num']}: {res['plan']['lineup']['formation']} ({res['plan']['lineup']['expected_points']:.1f} xP)")
        print(
            f"Ventas: {len(res['plan']['all_sales'])} | Pujas: {len(res['plan']['market_bids'])} | "
            f"Escaparate: {len(res['plan']['preventive_listings'])}/{runner.rules.market_max_user_sales} | "
            f"Pendientes OK Humano: {len(res['pending_decisions'])}"
        )
        if res.get("notifications"):
            print(f"Notificaciones: {res['notifications']}")
        if res.get("briefing"):
            print("\n" + res["briefing"])
    except Exception as e:
        print(f"\n❌ ERROR CRÍTICO EN AUTOPILOT v3: {e}")
        traceback.print_exc()
        if args.notify:
            try:
                NotificationHub().send_email(
                    subject="⚠️ [FALLO AUTOPILOT v3] Error en ciclo matinal",
                    html_body=f"<h3>Error en ciclo matinal Autopilot</h3><p><b>{e}</b></p><pre>{traceback.format_exc()}</pre>",
                    text_body=f"Error en ciclo matinal Autopilot: {e}\n\n{traceback.format_exc()}",
                )
            except Exception:
                pass
        sys.exit(1)


if __name__ == "__main__":
    main()
