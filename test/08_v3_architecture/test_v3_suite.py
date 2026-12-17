"""
Fantasy Champion v3 Architecture & Anti-Overfitting Verification Suite (`test_v3_suite.py`)
===========================================================================================
Verifies all 5 structural pillars of `Fantasy Champion v3`:
1. `LeagueRulesEngine` & `RoundPhaseContext` dynamic matchday calendar adaptation:
   - Midweek Tuesday kickoff -> 48h clause freeze starts Sunday evening.
   - Standard Friday 21:00 kickoff -> 48h clause freeze starts Wednesday 21:00.
   - Saturday/Sunday active round (`IN_ROUND_ACTIVE`) -> clauses frozen, solvency NOT required,
     25% credit re-leveraging ENABLED.
   - FIFA International Break detection (`is_international_break == True`).
2. Zero-Overfitting Microeconomic `MarketScarcityEngine` & `evaluate_hold_vs_sell_npv`:
   - Synthetic scarce Tier-1 asset (no player names hardcoded!) bought above VM via clause,
     injured 18 days across a FIFA break -> `NPV_HOLD > NPV_SELL` (`recommend_sell == False`).
   - Synthetic replaceable mid-tier falling/injured asset -> `NPV_SELL > NPV_HOLD` (`recommend_sell == True`).
   - Synthetic severe 75-day long-term injury on expensive star -> `NPV_SELL > NPV_HOLD` (`recommend_sell == True`),
     proving pure economic NPV causality rather than blind "never sell expensive players".
3. Official `marketMaxUserSales` (`<= 5`) Top-K Preventive Listings & Collateral Debt Coverage:
   - Never exceeds `5` simultaneous listings, protects `FRANCHISE_CORE` and `untouchables`,
     and prioritizes liquid collateral covering `>= 1.25x` weekday debt.
4. Persistent Cross-Session `StrategyMemoryLedger`, `SEMI_AUTO` Human Queue & `Guardrails` v3:
   - Multi-day `offer_rolls` persistence in `Tesis_Activos`.
   - `Decisiones_Pendientes` lifecycle (`/aprobar`, `/rechazar`) & `Eventos_Jornada` idempotency.
   - Hard `untouchable_ids` veto in `validate_autopilot_plan_v2` (zero bypasses even on falling EFR).
5. Multi-User Plug & Play Zero-Hardcoding Source Audit across core operational modules.
"""

import os
import sys
import tempfile
import unittest
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.tools.strategy_engine.league_rules import LeagueRulesEngine
from src.tools.strategy_engine.replacement_cost import (
    MarketScarcityEngine,
    evaluate_hold_vs_sell_npv,
)
from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger
from src.tools.strategy_engine.portfolio_optimizer import PortfolioOptimizer
from src.tools.coach_analytic.guardrails import validate_autopilot_plan_v2


class TestFantasyChampionV3Architecture(unittest.TestCase):
    def test_dynamic_calendar_48h_clause_lock_midweek_weekend_and_fifa_break(self):
        rules = LeagueRulesEngine(
            clause_disabled_hours=48,
            market_max_user_sales=5,
            credit_limit_ratio=0.25,
            clause_increment_ratio=1.0,
        )

        # Synthetic schedule covering:
        # - J11: Fri Oct 30 21:00 -> Mon Nov 02 21:00
        # - J12: Fri Nov 06 21:00 -> Sun Nov 08 21:00
        # - FIFA Break: Nov 09 .. Nov 20 -> J13 starts Fri Nov 20 21:00
        # - Midweek J14: Tue Nov 24 19:00 -> Thu Nov 26 21:00
        df_cal = pd.DataFrame([
            {"jornada": "Jornada 11", "part": 1, "fecha_hora": "2026-10-30 21:00:00", "estado_partido": "finished"},
            {"jornada": "Jornada 11", "part": 1, "fecha_hora": "2026-11-02 21:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 12", "part": 1, "fecha_hora": "2026-11-06 21:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 12", "part": 1, "fecha_hora": "2026-11-08 21:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 13", "part": 1, "fecha_hora": "2026-11-20 21:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 13", "part": 1, "fecha_hora": "2026-11-22 21:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 14", "part": 1, "fecha_hora": "2026-11-24 19:00:00", "estado_partido": "pending"},
            {"jornada": "Jornada 14", "part": 1, "fecha_hora": "2026-11-26 21:00:00", "estado_partido": "pending"},
        ])

        # Case A1: Wednesday Nov 4 at 19:15 (1.75h before Wed 21:00 clause lock) -> Clauses OPEN, NOT yet inside surgical 45m PRE_CLAUSE_LOCK window!
        ph_wed_early = rules.compute_round_phase(pd.Timestamp("2026-11-04 19:15:00"), df_cal)
        self.assertTrue(ph_wed_early.clauses_open)
        self.assertFalse(ph_wed_early.in_pre_clause_lock_window)

        # Case A2: Wednesday Nov 4 at 20:25 (0.58h before Wed 21:00 clause lock) -> Clauses OPEN & INSIDE surgical 45m PRE_CLAUSE_LOCK window!
        ph_wed_open = rules.compute_round_phase(pd.Timestamp("2026-11-04 20:25:00"), df_cal)
        self.assertTrue(ph_wed_open.clauses_open)
        self.assertTrue(ph_wed_open.in_pre_clause_lock_window)

        # Case B: Wednesday Nov 4 at 21:30 (47.5h before Fri Nov 6 21:00 kickoff) -> Clauses LOCKED!
        ph_wed_locked = rules.compute_round_phase(pd.Timestamp("2026-11-04 21:30:00"), df_cal)
        self.assertFalse(ph_wed_locked.clauses_open)
        self.assertEqual(ph_wed_locked.phase_name, "CLAUSES_FROZEN_PRE_KICKOFF")

        # Case C: Saturday Oct 31 at 14:00 (inside active J11!) -> Clauses LOCKED, Solvency False, Credit Leverage TRUE
        ph_sat_active = rules.compute_round_phase(pd.Timestamp("2026-10-31 14:00:00"), df_cal)
        self.assertEqual(ph_sat_active.phase_name, "IN_ROUND_ACTIVE")
        self.assertFalse(ph_sat_active.clauses_open)
        self.assertFalse(ph_sat_active.must_be_solvent_now)
        self.assertTrue(ph_sat_active.can_use_credit_leverage)

        # Case D: Tuesday Nov 10 at 10:00 (after J12 ends, 10.5 days to J13) -> FIFA International Break detected!
        ph_fifa = rules.compute_round_phase(pd.Timestamp("2026-11-10 10:00:00"), df_cal)
        self.assertTrue(ph_fifa.is_international_break)
        self.assertTrue(ph_fifa.clauses_open)

        # Case E: Midweek J14 (kickoff Tue Nov 24 19:00 -> 48h clause lock at Sun Nov 22 19:00!)
        # Monday Nov 23 at 10:00 (33h before Tuesday kickoff) -> Clauses MUST be LOCKED!
        ph_midweek_mon = rules.compute_round_phase(pd.Timestamp("2026-11-23 10:00:00"), df_cal)
        self.assertFalse(ph_midweek_mon.clauses_open)

    def test_anti_overfitting_microeconomic_hold_vs_sell_npv(self):
        rules = LeagueRulesEngine(market_free_slots=20, market_max_user_sales=5)

        # Build synthetic scarce late-October league universe (ZERO player names hardcoded!):
        # - All elite forwards (xp_healthy >= 7.5) are owned by managers with 35M-45M clauses.
        # - Free market only has low/mid forwards (xp_healthy <= 3.8, price <= 3.5M).
        rows_mkt = [
            # Our synthetic scarce Tier-1 Star (#9001): VM 24M, bought via 35M clause, injured 18 days
            {"player_id": 9001, "nombre": "Asset_Alpha_9001", "posicion": "Delantero", "precio": 24_000_000, "propietario_liga": "MyTeam", "clausula_actual": 35_000_000},
            # Rival-owned elite forwards (high clauses 38M - 44M)
            {"player_id": 9002, "nombre": "Rival_Star_9002", "posicion": "Delantero", "precio": 22_000_000, "propietario_liga": "Rival_A", "clausula_actual": 38_000_000},
            {"player_id": 9003, "nombre": "Rival_Star_9003", "posicion": "Delantero", "precio": 25_000_000, "propietario_liga": "Rival_B", "clausula_actual": 44_000_000},
            # Our replaceable mid-tier falling midfielder (#9010): VM 4.2M
            {"player_id": 9010, "nombre": "Asset_Mid_9010", "posicion": "Centrocampista", "precio": 4_200_000, "propietario_liga": "MyTeam", "clausula_actual": 8_000_000},
        ]
        # Abundant free mid-tier midfielders & modest forwards
        for i in range(25):
            rows_mkt.append({
                "player_id": 9100 + i,
                "nombre": f"Free_Mid_{i}",
                "posicion": "Centrocampista",
                "precio": 3_500_000,
                "propietario_liga": "Libre",
                "clausula_actual": 0,
            })
            rows_mkt.append({
                "player_id": 9200 + i,
                "nombre": f"Free_Fwd_{i}",
                "posicion": "Delantero",
                "precio": 2_800_000,
                "propietario_liga": "Libre",
                "clausula_actual": 0,
            })
        df_mkt = pd.DataFrame(rows_mkt)

        xp_rows = [
            {"player_id": 9001, "natural_pos": "FW", "valid_lines": "FW", "is_available": False, "estado": "lesionado", "p_start_healthy": 0.95, "xp_best": 0.0, "xp_healthy": 9.4},
            {"player_id": 9002, "natural_pos": "FW", "valid_lines": "FW", "is_available": True, "estado": "ok", "p_start_healthy": 0.92, "xp_best": 8.8, "xp_healthy": 8.8},
            {"player_id": 9003, "natural_pos": "FW", "valid_lines": "FW", "is_available": True, "estado": "ok", "p_start_healthy": 0.94, "xp_best": 9.1, "xp_healthy": 9.1},
            {"player_id": 9010, "natural_pos": "MF", "valid_lines": "MF", "is_available": False, "estado": "lesionado", "p_start_healthy": 0.60, "xp_best": 0.0, "xp_healthy": 3.5},
        ]
        for i in range(25):
            xp_rows.append({"player_id": 9100 + i, "natural_pos": "MF", "valid_lines": "MF", "is_available": True, "estado": "ok", "p_start_healthy": 0.85, "xp_best": 4.8, "xp_healthy": 4.8})
            xp_rows.append({"player_id": 9200 + i, "natural_pos": "FW", "valid_lines": "FW", "is_available": True, "estado": "ok", "p_start_healthy": 0.75, "xp_best": 3.6, "xp_healthy": 3.6})
        df_xp = pd.DataFrame(xp_rows)

        # Calendar with FIFA break right after J12 (Nov 6), then J13 (Nov 20), J14 (Nov 27), J15 (Dec 4), J16 (Dec 11), J17 (Dec 18)
        df_cal = pd.DataFrame([
            {"jornada": "Jornada 12", "fecha_hora": "2026-11-06 21:00:00"},
            {"jornada": "Jornada 13", "fecha_hora": "2026-11-21 21:00:00"},
            {"jornada": "Jornada 14", "fecha_hora": "2026-11-28 21:00:00"},
            {"jornada": "Jornada 15", "fecha_hora": "2026-12-05 21:00:00"},
            {"jornada": "Jornada 16", "fecha_hora": "2026-12-12 21:00:00"},
            {"jornada": "Jornada 17", "fecha_hora": "2026-12-19 21:00:00"},
        ])

        scarcity = MarketScarcityEngine(df_market_today=df_mkt, xp_table=df_xp, my_manager_name="MyTeam", rules=rules)

        # 1. Moderate 18-day injury on scarce Tier-1 Star (#9001) on Nov 03 spanning FIFA break:
        #    Misses ONLY J12 (Nov 6) because Nov 3 + 18d = Nov 21! Must HOLD (`recommend_sell == False`).
        eval_star_hold = evaluate_hold_vs_sell_npv(
            player_id=9001,
            current_date="2026-11-03",
            market_price=24_000_000,
            sale_offer_eur=24_000_000,
            efr_72h=-240_000,
            is_available=False,
            estado="lesionado",
            xp_current=0.0,
            xp_healthy=9.4,
            p_start_healthy=0.95,
            valid_lines={"FW"},
            bench_backup_xp=3.2,
            scarcity_engine=scarcity,
            df_calendar=df_cal,
            purchase_price=35_000_000,
            explicit_return_days=18,
        )
        self.assertEqual(eval_star_hold["missed_rounds_est"], 1)
        self.assertFalse(eval_star_hold["recommend_sell"], f"Expected HOLD for scarce star across FIFA break, got: {eval_star_hold}")
        self.assertGreater(eval_star_hold["npv_hold_eur"], eval_star_hold["npv_sell_eur"])

        # 2. Replaceable mid-tier injured/falling midfielder (#9010) when abundant 4.8-xP free MFs exist:
        #    Must SELL (`recommend_sell == True`)!
        eval_mid_sell = evaluate_hold_vs_sell_npv(
            player_id=9010,
            current_date="2026-11-03",
            market_price=4_200_000,
            sale_offer_eur=4_250_000,
            efr_72h=-180_000,
            is_available=False,
            estado="lesionado",
            xp_current=0.0,
            xp_healthy=3.5,
            p_start_healthy=0.60,
            valid_lines={"MF"},
            bench_backup_xp=2.5,
            scarcity_engine=scarcity,
            df_calendar=df_cal,
            purchase_price=4_000_000,
            explicit_return_days=26,
        )
        self.assertTrue(eval_mid_sell["recommend_sell"], f"Expected SELL for replaceable injured mid-tier asset, got: {eval_mid_sell}")

        # 3. Severe 80-day injury (misses all 6/6 horizon rounds + 32% drawdown):
        #    Even a 24M star with 0 active rounds in horizon should trigger rational re-evaluation!
        eval_severe_acl = evaluate_hold_vs_sell_npv(
            player_id=9001,
            current_date="2026-11-03",
            market_price=24_000_000,
            sale_offer_eur=24_500_000,
            efr_72h=-450_000,
            is_available=False,
            estado="lesionado",
            xp_current=0.0,
            xp_healthy=9.4,
            p_start_healthy=0.95,
            valid_lines={"FW"},
            bench_backup_xp=3.0,
            scarcity_engine=scarcity,
            df_calendar=df_cal,
            purchase_price=35_000_000,
            explicit_return_days=80,
        )
        self.assertEqual(eval_severe_acl["missed_rounds_est"], 6)
        self.assertTrue(eval_severe_acl["recommend_sell"], f"Expected SELL on severe 80-day 6/6 missed-round injury, got: {eval_severe_acl}")

    def test_top_5_preventive_listings_and_collateral_coverage(self):
        rules = LeagueRulesEngine(market_max_user_sales=5)
        opt = PortfolioOptimizer(rules=rules)

        # 14-player squad with -4.0M € weekday debt: must pick <= 5 slots, never list FRANCHISE_CORE or untouchable,
        # and cover >= 1.25 * 4.0M = 5.0M € of liquid collateral!
        squad_df = pd.DataFrame([
            {"player_id": 100 + i, "nombre": f"P_{i}", "posicion": "Centrocampista", "precio": 3_000_000 + i * 500_000}
            for i in range(14)
        ])
        role_map = {100: "FRANCHISE_CORE", 101: "FRANCHISE_CORE"}
        for i in range(2, 8):
            role_map[100 + i] = "SPECULATIVE_FLIP"
        for i in range(8, 14):
            role_map[100 + i] = "BENCH_PATCH"

        listings = opt.select_top_k_preventive_listings(
            final_sq=squad_df,
            role_by_pid=role_map,
            npv_by_pid={102: {"recommend_sell": True, "net_sell_advantage_eur": 300_000}},
            efr_map={100 + i: 40_000.0 for i in range(14)},
            projected_max_debt_eur=4_000_000.0,
            sell_locked_ids=set(),
            untouchable_ids={103},
            max_slots=5,
        )
        self.assertLessEqual(len(listings), 5)
        listed_pids = {int(x["player_id"]) for x in listings}
        self.assertNotIn(100, listed_pids, "FRANCHISE_CORE was listed on market!")
        self.assertNotIn(101, listed_pids, "FRANCHISE_CORE was listed on market!")
        self.assertNotIn(103, listed_pids, "Untouchable player was listed on market!")
        self.assertIn(102, listed_pids, "NPV disposal candidate was not prioritized in top-5 listings!")
        collateral_sum = sum(float(squad_df.loc[squad_df["player_id"] == p, "precio"].iloc[0]) * 0.96 for p in listed_pids)
        self.assertGreaterEqual(collateral_sum, 5_000_000.0)

    def test_persistent_memory_ledger_and_guardrails_hard_untouchable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_p = os.path.join(tmpdir, "test_mem.db")
            dir_p = os.path.join(tmpdir, "directives.json")
            mem = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, in_memory_only=False, sync_sheets=False)

            # 1. Directives + fuzzy matching
            mem.add_user_directive("untouchable", "Estrella Intocable")
            cat = pd.DataFrame([{"player_id": 777, "nombre": "Estrella Intocable"}, {"player_id": 888, "nombre": "Parche Vendible"}])
            resolved = mem.resolve_active_directives(cat)
            self.assertIn(777, resolved["untouchable_ids"])

            # 2. Multi-session `offer_rolls` persistence in `Tesis_Activos`
            mem.update_squad_theses([{
                "player_id": 888, "nombre": "Parche Vendible", "rol": "SPECULATIVE_FLIP",
                "precio_actual": 3_000_000, "ultima_oferta": 2_900_000,
            }])
            # Session 2 across a fresh instance reading disk SQLite
            mem2 = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, in_memory_only=False, sync_sheets=False)
            mem2.update_squad_theses([{
                "player_id": 888, "nombre": "Parche Vendible", "rol": "SPECULATIVE_FLIP",
                "precio_actual": 3_000_000, "ultima_oferta": 2_920_000,
            }])
            t_map = mem2.get_asset_theses_map()
            self.assertGreaterEqual(int(t_map[888]["offer_rolls"]), 2)

            # 3. `SEMI_AUTO` Pending Decisions queue & `/aprobar`
            dec_id = mem2.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=555,
                nombre="Crack Rival",
                amount_eur=14_000_000,
                market_price_eur=11_000_000,
                counterparty="Rival FC",
                rationale="Escasez extrema +2.8 xP",
            )
            self.assertEqual(dec_id, "CL-555")
            self.assertEqual(len(mem2.get_pending_decisions("PENDING")), 1)
            approved_rec = mem2.resolve_pending_decision("CL-555", "APPROVED")
            self.assertIsNotNone(approved_rec)
            self.assertEqual(approved_rec["status"], "APPROVED")
            self.assertEqual(len(mem2.get_pending_decisions("PENDING")), 0)

            # 4. Event idempotency
            self.assertFalse(mem2.has_round_event_fired("J12_PRE_CLAUSE_LOCK"))
            mem2.mark_round_event_fired("J12_PRE_CLAUSE_LOCK", 12, "PRE_CLAUSE_LOCK", "OK", "Checked")
            self.assertTrue(mem2.has_round_event_fired("J12_PRE_CLAUSE_LOCK"))

            # 5. Guardrails v3 hard untouchable veto & 48h clause freeze & <=5 listings
            raw_plan = {
                "starting_cash": 10_000_000.0,
                "is_kickoff_day": False,
                "clauses_open": False,
                "can_use_credit_leverage": True,
                "all_sales": [{"player_id": 777, "nombre": "Estrella Intocable", "sale_price": 20_000_000}],
                "routine_sales": [{"player_id": 777, "nombre": "Estrella Intocable", "sale_price": 20_000_000}],
                "solvency_sales": [],
                "clause_snipes": [{"player_id": 555, "nombre": "Crack Rival", "amount": 8_000_000}],
                "defensive_shields": [{"player_id": 777, "nombre": "Estrella Intocable", "recommended_cash_spend": 1_000_000}],
                "market_bids": [],
                "preventive_listings": [{"player_id": 777, "nombre": "Estrella Intocable"}] + [
                    {"player_id": 200 + k, "nombre": f"L_{k}"} for k in range(7)
                ],
            }
            val = validate_autopilot_plan_v2(
                plan=raw_plan,
                squad_value=60_000_000.0,
                unlocked_collateral=12_000_000.0,
                untouchable_ids={777},
                efr_map={777: -500_000.0},
                p_start_map={777: 0.0},
                max_user_sales=5,
            )
            self.assertEqual(len(val["approved_plan"]["all_sales"]), 0, "Untouchable was sold despite hard veto!")
            self.assertEqual(len(val["approved_plan"]["clause_snipes"]), 0, "Clause snipe bypassed 48h lock!")
            self.assertEqual(len(val["approved_plan"]["defensive_shields"]), 0, "Shield bypassed 48h lock!")
            self.assertEqual(len(val["approved_plan"]["preventive_listings"]), 5, "Listings exceeded marketMaxUserSales=5!")

    def test_multi_user_zero_hardcoding_in_core_modules(self):
        core_files = [
            "src/config.py",
            "src/setup_wizard.py",
            "src/tools/data_extraction/warehouse.py",
            "src/tools/data_extraction/daily_market_tracker.py",
            "src/tools/data_extraction/historical_backfill.py",
            "src/tools/data_extraction/fast_delta_refresh.py",
            "src/tools/strategy_engine/league_rules.py",
            "src/tools/strategy_engine/replacement_cost.py",
            "src/tools/strategy_engine/strategy_memory.py",
            "src/tools/strategy_engine/portfolio_optimizer.py",
            "src/tools/strategy_engine/autopilot.py",
            "src/tools/notifications/notifier.py",
            "src/tools/notifications/telegram_bot.py",
            "src/tools/notifications/muse_bridge.py",
            "src/tools/scheduler/dynamic_dispatcher.py",
            "src/tools/backtester/market_env.py",
            "src/tools/backtester/benchmark_suite.py",
        ]
        forbidden_literals = [
            "1V3lDapPrpGgLGVl-rvNi3Ishy70dAo22UEn24toa4kk",
            "9878097",
            "1495340",
        ]
        for rel in core_files:
            full_p = os.path.join(PROJECT_ROOT, rel)
            with open(full_p, "r", encoding="utf-8") as f:
                src_txt = f.read()
            for lit in forbidden_literals:
                self.assertNotIn(lit, src_txt, f"Hardcoded personal ID '{lit}' found in {rel}!")

    def test_milp_micro_deficit_bin_and_high_debt_collateral_recovery(self):
        rules = LeagueRulesEngine(market_max_user_sales=5)
        opt = PortfolioOptimizer(rules=rules)

        # 1. Sub-thousand-euro Friday deficit (-417 EUR) must force a sale rather than taking bankruptcy slack
        sq_micro = pd.DataFrame([
            {"player_id": i, "nombre": f"U_{i}", "posicion": pos, "precio": pr}
            for i, pos, pr in [
                (1, "Portero", 3_000_000),
                (2, "Defensa", 4_000_000), (3, "Defensa", 3_500_000), (4, "Defensa", 3_200_000), (5, "Defensa", 3_000_000),
                (6, "Centrocampista", 4_200_000), (7, "Centrocampista", 3_800_000), (8, "Centrocampista", 3_100_000),
                (9, "Delantero", 5_000_000), (10, "Delantero", 4_100_000), (11, "Delantero", 2_800_000),
                (12, "Centrocampista", 900_000),
            ]
        ])
        xp_micro = pd.DataFrame([
            {"player_id": i, "xp_GK": 4.0 if i == 1 else 0.0, "xp_DF": 4.0, "xp_MF": 4.0, "xp_FW": 4.0, "xp_best": 4.0, "xp_healthy": 4.0, "p_start": 0.9, "is_available": True}
            for i in range(1, 13)
        ])
        sol = opt.solve_joint_lineup_and_solvency_milp(
            squad_df=sq_micro,
            xp_table=xp_micro,
            efr_map={i: 20_000.0 for i in range(1, 13)},
            current_cash=-417.0,
            must_be_solvent=True,
            offer_map={12: 920_000.0, 11: 2_850_000.0},
        )
        self.assertTrue(sol["is_solvent"], "MILP opted for -417 EUR bankruptcy instead of liquidating a bench offer!")
        self.assertGreaterEqual(sol["projected_cash"], 0.0)
        self.assertEqual(len(sol["sales_to_execute"]), 1)

        # 2. High debt (-9.2M EUR) exceeding bench/flip value must unlock STRUCTURAL_STARTER collateral instead of wasting slots on 0.15M dust
        sq_debt = pd.DataFrame([
            {"player_id": 201, "nombre": "CoreAnchor", "posicion": "Centrocampista", "precio": 16_000_000},
            {"player_id": 202, "nombre": "StarterA", "posicion": "Defensa", "precio": 5_600_000},
            {"player_id": 203, "nombre": "StarterB", "posicion": "Centrocampista", "precio": 5_500_000},
            {"player_id": 204, "nombre": "StarterC", "posicion": "Defensa", "precio": 4_500_000},
            {"player_id": 205, "nombre": "DustA", "posicion": "Delantero", "precio": 150_000},
            {"player_id": 206, "nombre": "DustB", "posicion": "Delantero", "precio": 150_000},
            {"player_id": 207, "nombre": "DustC", "posicion": "Portero", "precio": 150_000},
        ])
        roles_debt = {201: "FRANCHISE_CORE", 202: "STRUCTURAL_STARTER", 203: "STRUCTURAL_STARTER", 204: "STRUCTURAL_STARTER", 205: "BENCH_PATCH", 206: "BENCH_PATCH", 207: "BENCH_PATCH"}
        listings_debt = opt.select_top_k_preventive_listings(
            final_sq=sq_debt,
            role_by_pid=roles_debt,
            npv_by_pid={},
            efr_map={i: 0.0 for i in range(201, 208)},
            projected_max_debt_eur=9_200_000.0,
            sell_locked_ids=set(),
            untouchable_ids=set(),
            max_slots=5,
        )
        coll_debt = sum(float(x["market_price"]) * 0.955 for x in listings_debt)
        self.assertGreaterEqual(coll_debt, 9_200_000.0 * 1.15)
        self.assertNotIn(201, {int(x["player_id"]) for x in listings_debt})

        # 3. Extreme impossibility without FRANCHISE_CORE must still spare untouchable_ids and unlock non-untouchable core
        sq_emg = pd.DataFrame([
            {"player_id": 301, "nombre": "UntouchCore", "posicion": "Delantero", "precio": 15_000_000},
            {"player_id": 302, "nombre": "LiquidCore", "posicion": "Centrocampista", "precio": 14_000_000},
            {"player_id": 303, "nombre": "TinyA", "posicion": "Defensa", "precio": 200_000},
        ])
        listings_emg = opt.select_top_k_preventive_listings(
            final_sq=sq_emg,
            role_by_pid={301: "FRANCHISE_CORE", 302: "FRANCHISE_CORE", 303: "BENCH_PATCH"},
            npv_by_pid={},
            efr_map={301: 0.0, 302: 0.0, 303: 0.0},
            projected_max_debt_eur=6_000_000.0,
            sell_locked_ids=set(),
            untouchable_ids={301},
            max_slots=5,
        )
        emg_pids = {int(x["player_id"]) for x in listings_emg}
        self.assertIn(302, emg_pids)
        self.assertNotIn(301, emg_pids)

    def test_xp_model_sub_shrinkage_and_postponed_match_zeroing(self):
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine

        xp_eng = ExpectedPointsEngine()
        mkt = pd.DataFrame([
            {"player_id": 1, "nombre": "SubCameo", "equipo": "ClubA", "posicion": "Delantero", "estado": "ok", "precio": 5_000_000, "media_puntos": 4.5, "puntos_totales": 45, "partidos_jugados": 10, "minutos": 650, "comuniate_titular": 1, "comuniate_duda": 0},
            {"player_id": 2, "nombre": "PostponedStar", "equipo": "ClubB", "posicion": "Centrocampista", "estado": "ok", "precio": 10_000_000, "media_puntos": 6.5, "puntos_totales": 65, "partidos_jugados": 10, "minutos": 900, "comuniate_titular": 1, "comuniate_duda": 0},
            {"player_id": 3, "nombre": "FullStarter", "equipo": "ClubA", "posicion": "Delantero", "estado": "ok", "precio": 5_000_000, "media_puntos": 4.5, "puntos_totales": 45, "partidos_jugados": 10, "minutos": 850, "comuniate_titular": 1, "comuniate_duda": 0},
        ])
        rep = pd.DataFrame(
            [{"player_id": 1, "jornada_num": j, "minutos_jugados": 15, "es_titular": 0, "puntos_biwenger": 8.0} for j in (7, 8, 9)]
            + [{"player_id": 2, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "puntos_biwenger": 7.0} for j in (7, 8, 9)]
            + [{"player_id": 3, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "puntos_biwenger": 8.0} for j in (7, 8, 9)]
        )
        cal = pd.DataFrame([
            {"jornada_num": 10, "part": 1, "local": "ClubA", "visitante": "ClubC", "estado_partido": "scheduled"},
            {"jornada_num": 10, "part": 1, "local": "ClubB", "visitante": "ClubD", "estado_partido": "postponed"},
        ])
        out = xp_eng.compute_xp_table(mkt, rep, cal, target_jornada_num=10).set_index("player_id")
        self.assertGreater(float(out.loc[3, "xp_best"]), float(out.loc[1, "xp_best"]) + 0.5)
        self.assertEqual(float(out.loc[2, "xp_best"]), 0.0)
        self.assertEqual(float(out.loc[2, "p_start"]), 0.0)

    def test_clause_sniper_gk_overpay_guard_and_official_clause_brackets_vec(self):
        from src.tools.strategy_engine.replacement_cost import _compute_official_clause_vec
        from src.tools.strategy_engine.clause_sniper import ClauseSniper

        rules = LeagueRulesEngine.load()
        prices = pd.Series([500_000, 1_500_000, 5_500_000, 15_000_000]).to_numpy()
        vec_clauses = _compute_official_clause_vec(prices)
        for p_val, vc in zip(prices, vec_clauses):
            self.assertEqual(int(vc), int(rules.compute_official_clause(float(p_val))))

        sniper = ClauseSniper(policy="SURGICAL_SCARCITY", rules=rules)
        mkt = pd.DataFrame([
            {"player_id": 401, "nombre": "OverpricedGK", "equipo": "ClubA", "propietario_liga": "RivalA", "precio": 5_000_000, "subida_24h": 40_000, "clausula_actual": 9_500_000, "media_puntos": "4.8"},
            {"player_id": 402, "nombre": "ScarceForward", "equipo": "ClubB", "propietario_liga": "RivalB", "precio": 10_000_000, "subida_24h": 80_000, "clausula_actual": 13_500_000, "media_puntos": "7.1"},
        ])
        xp_tbl = pd.DataFrame([
            {"player_id": 401, "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.9, "xp_healthy": 4.9, "p_start": 0.98, "is_available": True},
            {"player_id": 402, "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": 7.2, "xp_healthy": 7.2, "p_start": 0.98, "is_available": True},
        ])
        targets = sniper.scan_offensive_targets(
            df_market_today=mkt,
            xp_table=xp_tbl,
            efr_map={401: 90_000.0, 402: 200_000.0},
            my_manager_name="MyClub",
            my_current_xi_floor_by_pos={"GK": 3.5, "DF": 3.2, "MF": 3.5, "FW": 3.0},
            max_budget=20_000_000.0,
            idle_cash_eur=18_000_000.0,
            clauses_open=True,
        )
        t_pids = {int(t["player_id"]) for t in targets}
        self.assertNotIn(401, t_pids, "Should not pay >1.50x clause on GK when starting GK is healthy!")
        self.assertIn(402, t_pids)

    def test_posture_schema_compat_and_env_j1_j3_nonzero_anchor(self):
        from src.tools.backtester.market_env import AZFinanceMarketEnv

        rules = LeagueRulesEngine.load()
        opt = PortfolioOptimizer(rules=rules)
        mkt = pd.DataFrame([
            {"player_id": 10 + i, "nombre": f"Free_{i}", "equipo": "ClubC", "posicion": "Defensa", "estado": "ok", "precio": 2_000_000, "subida_24h": 50_000, "clausula_actual": 4_500_000, "propietario_liga": "Libre", "media_puntos": "4.0"}
            for i in range(4)
        ])
        sq = pd.DataFrame([
            {"player_id": 500 + i, "nombre": f"Sq_{i}", "posicion": pos, "precio": 3_000_000, "subida_24h": 10_000}
            for i, pos in enumerate(["Portero"] + ["Defensa"] * 4 + ["Centrocampista"] * 4 + ["Delantero"] * 2)
        ])
        xp_tbl = pd.DataFrame([
            {"player_id": int(r["player_id"]), "best_line": r["posicion"][:2], "natural_pos": r["posicion"][:2], "valid_lines": "GK" if r["posicion"] == "Portero" else ("DF" if r["posicion"] == "Defensa" else ("MF" if r["posicion"] == "Centrocampista" else "FW")), "xp_best": 4.2, "xp_healthy": 4.2, "p_start": 0.9, "is_available": True}
            for r in pd.concat([mkt, sq], ignore_index=True).to_dict("records")
        ])
        df_cal = pd.DataFrame([
            {"jornada": "Jornada 8", "part": 1, "fecha_hora": "2026-10-16 21:00:00", "estado_partido": "pending"},
        ])
        plan = opt.generate_daily_plan(
            current_date="2026-10-14",
            my_manager_name="TestTeam",
            current_cash=5_000_000.0,
            squad_df=sq,
            df_market_all=mkt,
            market_listings_df=pd.DataFrame(),
            xp_table=xp_tbl,
            efr_map={},
            phase_ctx=rules.compute_round_phase(pd.Timestamp("2026-10-14 10:00:00"), df_cal),
            causal_standings_ctx={"my_rank": 10, "total_managers": 15, "leader_points": 450, "my_points": 320, "rounds_settled": 7},
        )
        self.assertEqual(plan["posture_state"]["posture"], "ASYMMETRIC_CHASER")

        env = AZFinanceMarketEnv()
        j1_j3_nonzero = [sum(1 for v in env.ground_truth_round_pts.get(j, {}).values() if v >= 8) for j in (1, 2, 3)]
        self.assertTrue(all(cnt >= 10 for cnt in j1_j3_nonzero), f"J1-J3 anchor wiped player points: {j1_j3_nonzero}")

    def test_pydantic_ai_agent_builds_with_custom_gemini_and_fallback(self):
        from unittest.mock import patch
        from pydantic_ai import Agent
        from pydantic_ai.models.fallback import FallbackModel
        from src.llm_endpoints.router import TieredLLMRouter
        from src.agent.pydantic_biwenger_agent import create_biwenger_agent

        fake_candidates = [
            {
                "provider": "gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "model": "gemini-4-hydrogen",
                "api_key": "fake-gem-key",
            },
            {
                "provider": "openrouter",
                "base_url": "https://openrouter.ai/api/v1",
                "model": "openai/gpt-6-luna-pro",
                "api_key": "fake-or-key",
            },
        ]
        fake_ctx = {
            "user_id": 1,
            "user_name": "Tester",
            "league_id": 1,
            "league_name": "TestLeague",
            "team_id": 1,
            "team_name": "TestFC",
            "balance": 5_000_000.0,
        }
        with patch.object(TieredLLMRouter, "resolve_candidates", return_value=fake_candidates), \
             patch("src.agent.pydantic_biwenger_agent.get_active_user_context", return_value=fake_ctx):
            model_obj = TieredLLMRouter.get_pydantic_ai_model_object("daily")
            self.assertIsInstance(model_obj, FallbackModel)
            ag = create_biwenger_agent()
            self.assertIsInstance(ag, Agent)

    def test_pending_decision_reconciliation_manual_buyout_expiration_and_unique_index(self):
        import datetime
        from unittest.mock import patch
        from src.tools.data_extraction.warehouse import BiwengerWarehouse

        with tempfile.TemporaryDirectory() as tmpdir:
            db_p = os.path.join(tmpdir, "test_reconcile.db")
            dir_p = os.path.join(tmpdir, "directives.json")

            # 1. Simulate `sync_local.py` replace_all upsert followed by `mark_round_event_fired`:
            #    must keep UNIQUE index so INSERT OR REPLACE never creates duplicate rows!
            wh = BiwengerWarehouse(db_path=db_p)
            df_ev = pd.DataFrame([{
                "event_key": "2026-11-18_MORNING_FULL",
                "jornada_num": 13,
                "trigger_type": "MORNING_FULL",
                "executed_at": "2026-11-18 08:05:24",
                "status": "OK",
                "summary": "first",
            }])
            wh.upsert_table("Eventos_Jornada", df_ev, pk_cols=["event_key"], replace_all=True)

            mem = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, in_memory_only=False, sync_sheets=False)
            mem.mark_round_event_fired("2026-11-18_MORNING_FULL", 13, "MORNING_FULL", "OK", "second")
            with wh.get_connection() as conn:
                cnt_ev = conn.execute("SELECT COUNT(*) FROM Eventos_Jornada WHERE event_key='2026-11-18_MORNING_FULL'").fetchone()[0]
            self.assertEqual(cnt_ev, 1)

            # 2. Manual buyout reconciliation (`CL-7001` already in `owned_pids` -> `EXECUTED_MANUAL`),
            #    plus closed clause window (`CL-7002` -> `EXPIRED`), plus vanished offer (`VT-7003` -> `OBSOLETE`)
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7001,
                nombre="Manual Buyout Star",
                amount_eur=32_400_000,
                market_price_eur=18_240_000,
                counterparty="Rival X",
                owner_user_id=101,
                expires_hours=11,
            )
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7002,
                nombre="Window Closed Target",
                amount_eur=14_000_000,
                market_price_eur=9_000_000,
                counterparty="Rival Y",
                owner_user_id=102,
                expires_hours=11,
            )
            mem.queue_pending_decision(
                action_type="IMPORTANT_SALE",
                player_id=7003,
                nombre="Offer Gone Starter",
                amount_eur=5_500_000,
                market_price_eur=5_300_000,
                counterparty="Mercado",
                offer_id=999,
                expires_hours=11,
            )

            with patch.object(mem, "_sync_pending_to_sheets") as mock_sync:
                rec = mem.reconcile_pending_decisions(
                    owned_pids={7001, 7003},
                    clauses_open=False,
                    waiting_offers_by_pid={},
                    is_live_state=True,
                )
                self.assertEqual(mock_sync.call_count, 1)

            by_id = {r["decision_id"]: r["new_status"] for r in rec}
            self.assertEqual(by_id.get("CL-7001"), "EXECUTED_MANUAL")
            self.assertEqual(by_id.get("CL-7002"), "EXPIRED")
            self.assertEqual(by_id.get("VT-7003"), "OBSOLETE")
            self.assertEqual(mem.get_pending_decisions("PENDING"), [])

            # 3. Stale `expires_at` inside `get_pending_decisions` must also sync to Sheets!
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7004,
                nombre="Expired Item",
                amount_eur=8_000_000,
                expires_hours=-1,
            )
            with patch.object(mem, "_sync_pending_to_sheets") as mock_sync_exp:
                rem = mem.get_pending_decisions("PENDING")
                self.assertEqual(rem, [])
                self.assertEqual(mock_sync_exp.call_count, 1)

            # Confirm status persisted cleanly in SQLite
            expired_rows = mem.get_decisions_by_statuses(["EXPIRED"])
            self.assertTrue(any(r["decision_id"] == "CL-7004" for r in expired_rows))

            # 4. Manual buyout recorded as EXECUTED_MANUAL even if expires_at already passed
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7005,
                nombre="Manual After Expiry",
                amount_eur=15_000_000,
                expires_hours=-2,
            )
            rec_late = mem.reconcile_pending_decisions(owned_pids={7005}, clauses_open=False)
            self.assertEqual({r["decision_id"]: r["new_status"] for r in rec_late}.get("CL-7005"), "EXECUTED_MANUAL")

            # 5. Another manual buyout drains cash below a queued clause -> marked OBSOLETE
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7006,
                nombre="Unaffordable After Other Buyout",
                amount_eur=30_000_000,
                expires_hours=12,
            )
            rec_budget = mem.reconcile_pending_decisions(
                owned_pids={7005},
                clauses_open=True,
                max_official_bid_eur=20_000_000.0,
                is_live_state=True,
            )
            self.assertEqual({r["decision_id"]: r["new_status"] for r in rec_budget}.get("CL-7006"), "OBSOLETE")
            _ = datetime.datetime

    def test_telegram_bot_aprobar_handles_manual_buyout_and_live_phase(self):
        from unittest.mock import patch, MagicMock
        from src.tools.notifications.telegram_bot import TelegramDirectorBot

        with tempfile.TemporaryDirectory() as tmpdir:
            db_p = os.path.join(tmpdir, "test_tg.db")
            dir_p = os.path.join(tmpdir, "directives.json")
            mem = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, in_memory_only=False, sync_sheets=False)
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7010,
                nombre="Crack Ya Fichado",
                amount_eur=22_000_000,
                counterparty="Rival Z",
                owner_user_id=202,
                expires_hours=12,
            )
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7011,
                nombre="Crack Ventana Cerrada",
                amount_eur=12_000_000,
                counterparty="Rival Z",
                owner_user_id=202,
                expires_hours=12,
            )

            bot = TelegramDirectorBot(token="dummy", allowed_chat_id="1", offset_path=os.path.join(tmpdir, "off.json"))
            bot.memory = mem

            fake_delta = {
                "is_live": True,
                "league_id": 1,
                "team_id": 2,
                "balance": 5_000_000,
                "available_max_bid": 15_000_000,
                "owned_players_meta": {"7010": {"purchase_price": 22_000_000}},
                "manager_id_by_name": {"Rival Z": 202},
            }
            fake_cal = pd.DataFrame([
                {"jornada_num": 13, "part": 1, "fecha_hora": "2099-01-01 20:00:00", "estado_partido": "pending"},
            ])
            mock_actions = MagicMock()
            with patch.object(bot.delta_refresher, "fetch", return_value=fake_delta), \
                 patch("src.tools.notifications.telegram_bot.BiwengerMarketActions", return_value=mock_actions), \
                 patch("src.tools.notifications.telegram_bot.StrictCausalDataView") as mock_view:
                mock_view.return_value.df_calendar = fake_cal
                msg_manual = bot._cmd_aprobar("CL-7010")
                self.assertIn("ya forma parte de tu plantilla", msg_manual)
                mock_actions.pay_clause.assert_not_called()

                # Now test closed window path (doesn't raise TypeError on compute_round_phase!)
                fake_cal_closed = pd.DataFrame([
                    {"jornada_num": 13, "part": 1, "fecha_hora": (pd.Timestamp.utcnow() + pd.Timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S"), "estado_partido": "pending"},
                ])
                mock_view.return_value.df_calendar = fake_cal_closed
                with patch.dict(os.environ, {"DRY_RUN": "false", "AUTOPILOT_MODE": "FULL_AUTO"}):
                    msg_closed = bot._cmd_aprobar("CL-7011")
                self.assertIn("Ventana de cláusulas cerrada", msg_closed)
                mock_actions.pay_clause.assert_not_called()

            self.assertTrue(any(r["decision_id"] == "CL-7010" for r in mem.get_decisions_by_statuses(["EXECUTED_MANUAL"])))
            self.assertTrue(any(r["decision_id"] == "CL-7011" for r in mem.get_decisions_by_statuses(["EXPIRED"])))

    def test_autopilot_reconciles_preexisting_manual_buyout_in_cycle(self):
        from unittest.mock import patch, MagicMock
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.strategy_engine.league_rules import RoundPhaseContext

        with tempfile.TemporaryDirectory() as tmpdir:
            db_p = os.path.join(tmpdir, "test_auto_rec.db")
            dir_p = os.path.join(tmpdir, "directives.json")
            mem = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, in_memory_only=False, sync_sheets=False)
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7020,
                nombre="Crack Comprado Manual",
                amount_eur=32_400_000,
                market_price_eur=18_240_000,
                counterparty="Rival X",
                owner_user_id=101,
                expires_hours=12,
            )

            phase_open = RoundPhaseContext(
                now_ts=pd.Timestamp("2026-11-18 13:24:00"),
                phase_name="OPEN_TRADING",
                target_jornada_num=13,
                active_in_progress_jornada=None,
                next_kickoff_ts=pd.Timestamp("2026-11-20 21:00:00"),
                clause_lock_ts=pd.Timestamp("2026-11-18 21:00:00"),
                active_round_end_ts=None,
                hours_to_kickoff=55.6,
                days_to_kickoff=2,
                hours_to_clause_lock=7.6,
                is_kickoff_day=False,
                must_be_solvent_now=False,
                clauses_open=True,
                can_use_credit_leverage=True,
                is_international_break=False,
                is_schedule_placeholder=False,
            )
            sq_df = pd.DataFrame([
                {"player_id": 7020, "nombre": "Crack Comprado Manual", "posicion": "Centrocampista", "precio": 18_240_000, "subida_24h": 160_000, "estado": "ok", "propietario_liga": "Mi Equipo"}
            ])
            fake_ctx = {
                "date": "2026-11-18", "team_name": "Mi Equipo", "league_name": "TestLeague", "is_live_api": True,
                "team_id": 1, "league_id": 1,
                "target_jornada_num": 13, "days_to_kickoff": 2, "is_kickoff_day": False,
                "phase_ctx": phase_open, "current_cash": 6_641_690.0, "is_solvent": True,
                "squad_df": sq_df, "market_today_df": sq_df.copy(), "listings_df": pd.DataFrame(),
                "offers_map": {}, "offer_id_by_pid": {}, "offers_meta_by_pid": {},
                "rival_incoming_offers": [], "incoming_counter_offers": [], "outgoing_bids": [],
                "available_max_bid": 15_000_000, "committed_bids_eur": 0, "league_bulletin": {},
                "currently_listed_pids": set(), "sell_locked_ids": set(), "clause_locked_ids": {7020},
                "indebted_rivals": set(), "manager_id_by_name": {"Rival X": 101},
                "league_median_max_bid": 15_000_000.0, "max_rival_pp": 25_000_000.0,
                "directives": {"untouchable_ids": set(), "force_sell_ids": set(), "blacklist_buy_ids": set(), "priority_target_ids": set()},
                "standings_snapshot": {"my_rank": 10, "total_managers": 15, "my_points": 469, "leader_points": 654, "second_points": 580, "podium_points": 540, "rounds_settled": 12, "my_net_worth": 62_000_000, "leader_net_worth": 90_000_000},
            }
            fake_plan = {
                "starting_cash": 6_641_690, "post_sales_cash": 6_641_690,
                "clauses_open": True, "is_kickoff_day": False, "can_use_credit_leverage": True,
                "routine_sales": [], "solvency_sales": [], "all_sales": [],
                "market_bids": [], "clause_snipes": [], "defensive_shields": [],
                "preventive_listings": [], "asset_theses": [], "scarcity_summary": {"free_ge_5m": 6, "free_ge_10m": 1},
                "lineup": {"formation": "4-3-3", "player_ids": [7020], "slots": [], "expected_points": 47.4},
            }

            runner = AutopilotRunner(mode="FULL_AUTO", db_path=db_p, dry_run=False, today_date="2026-11-18", trigger_phase="MORNING_FULL", use_live_delta=False)
            runner.memory = mem
            mock_actions = MagicMock()
            with patch.object(runner, "load_active_context", return_value=fake_ctx), \
                 patch.object(runner.optimizer, "generate_daily_plan", return_value=fake_plan), \
                 patch("src.tools.strategy_engine.autopilot.BiwengerMarketActions", return_value=mock_actions), \
                 patch("src.tools.strategy_engine.autopilot.TieredLLMRouter.get_client", return_value=None):
                res = runner.execute_cycle(generate_briefing=False, send_notifications=False)

            self.assertEqual(res["pending_decisions"], [])
            self.assertEqual(len(res["reconciled_decisions"]), 1)
            self.assertEqual(res["reconciled_decisions"][0]["new_status"], "EXECUTED_MANUAL")
            notes = mem.get_recent_strategic_notes(limit=1)
            self.assertIn("PendientesHumano=0", str(notes.iloc[0]["notas_estrategicas"]))

    def test_auction_model_depreciation_penalty_and_low_momentum_shading(self):
        from src.tools.strategy_engine.auction_model import AuctionBidModel

        model = AuctionBidModel()
        # 1. Negative EFR must reduce intrinsic value instead of clamping expected_5d_gain to 0
        rising_res = model.compute_optimal_bid(
            player_id=101,
            market_price=3_000_000,
            asking_price=3_000_000,
            subida_24h=80_000,
            efr_72h=150_000,
            delta_xp_xi=0.9,
            p_start=0.90,
            idle_cash_eur=18_000_000,
        )
        falling_res = model.compute_optimal_bid(
            player_id=101,
            market_price=3_000_000,
            asking_price=3_000_000,
            subida_24h=-30_000,
            efr_72h=-90_000,
            delta_xp_xi=0.9,
            p_start=0.90,
            idle_cash_eur=18_000_000,
        )
        self.assertLess(falling_res["intrinsic_value"], rising_res["intrinsic_value"])
        if falling_res["should_bid"]:
            overpay_pct = (falling_res["bid_amount"] - 3_000_000) / 3_000_000
            self.assertLessEqual(overpay_pct, 0.04, f"Overpaid on falling asset: {overpay_pct:.3%}")

        # 2. Flat-momentum mid/micro upgrade must not get +8%..+18% uncontested idle_cash inflation
        flat_mid = model.compute_optimal_bid(
            player_id=202,
            market_price=3_000_000,
            asking_price=3_000_000,
            subida_24h=0.0,
            efr_72h=0.0,
            delta_xp_xi=0.8,
            p_start=0.85,
            idle_cash_eur=20_000_000,
        )
        if flat_mid["should_bid"]:
            flat_overpay = (flat_mid["bid_amount"] - 3_000_000) / 3_000_000
            self.assertLessEqual(flat_overpay, 0.055, f"Uncontested flat mid overpay too high: {flat_overpay:.3%}")

        # 3. Materially falling rival listing without elite XI delta is skipped cleanly
        falling_rival = model.compute_optimal_bid(
            player_id=303,
            market_price=15_000_000,
            asking_price=15_500_000,
            subida_24h=-70_000,
            efr_72h=-180_000,
            delta_xp_xi=0.8,
            p_start=0.90,
            seller_is_rival=True,
            idle_cash_eur=15_000_000,
        )
        self.assertFalse(falling_rival["should_bid"])
        self.assertEqual(falling_rival["regime"], "SKIP_FALLING_RIVAL")

    def test_recent_self_sale_cooldown_causal_filter_and_optimizer_guard(self):
        import sqlite3
        import tempfile
        import os
        import pandas as pd
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.strategy_engine.portfolio_optimizer import PortfolioOptimizer
        from src.tools.strategy_engine.league_rules import LeagueRulesEngine

        # A. Causal SQL filter returns recent voluntary sales (< today_date), ignores future & clause thefts
        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "test_cooldown.db")
            with sqlite3.connect(db_p) as conn:
                conn.execute(
                    "CREATE TABLE Movimientos (fecha TEXT, tipo TEXT, jugador TEXT, player_id INTEGER, comprador TEXT, vendedor TEXT, precio INTEGER, es_clausula TEXT)"
                )
                conn.executemany(
                    "INSERT INTO Movimientos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("2026-11-15 21:00:00", "Venta Mercado", "Recien Vendido", 8801, "Mercado", "TestTeam", 3_000_000, "NO"),
                        ("2026-11-10 12:00:00", "Venta Mercado", "Venta Vieja", 8802, "Mercado", "TestTeam", 2_500_000, "NO"),
                        ("2026-11-17 18:00:00", "Cláusula", "Clausulado Rival", 8803, "RivalA", "TestTeam", 5_000_000, "SÍ"),
                        ("2026-11-18 22:00:00", "Venta Mercado", "Futuro Mismo Dia", 8804, "Mercado", "TestTeam", 3_200_000, "NO"),
                    ],
                )
            runner = AutopilotRunner.__new__(AutopilotRunner)
            runner.db_path = db_p
            runner.today_date = "2026-11-18"
            runner.use_live_delta = False
            sold_recent = runner._load_causal_recent_sold_ids(team_name="TestTeam", lookback_days=5)
            self.assertEqual(sold_recent, {8801})

        # B. PortfolioOptimizer skips rebuying a flat recently self-sold player, but allows strong inflection
        rules = LeagueRulesEngine.load()
        opt = PortfolioOptimizer(rules=rules)
        sq = pd.DataFrame([
            {"player_id": 500 + i, "nombre": f"Sq_{i}", "posicion": pos, "precio": 3_000_000, "subida_24h": 10_000}
            for i, pos in enumerate(["Portero"] + ["Defensa"] * 4 + ["Centrocampista"] * 4 + ["Delantero"] * 2)
        ])
        listings = pd.DataFrame([
            {"player_id": 8801, "jugador": "Flat Sold", "seller_name": "Mercado", "precio_mercado_dia": 3_100_000, "ask_price": 3_100_000},
            {"player_id": 8805, "jugador": "Rebounding Sold", "seller_name": "Mercado", "precio_mercado_dia": 3_100_000, "ask_price": 3_100_000},
        ])
        mkt = pd.DataFrame([
            {"player_id": 8801, "nombre": "Flat Sold", "equipo": "ClubA", "posicion": "Defensa", "estado": "ok", "precio": 3_100_000, "subida_24h": 0, "clausula_actual": 0, "propietario_liga": "Libre", "media_puntos": "4.8"},
            {"player_id": 8805, "nombre": "Rebounding Sold", "equipo": "ClubB", "posicion": "Defensa", "estado": "ok", "precio": 3_100_000, "subida_24h": 90_000, "clausula_actual": 0, "propietario_liga": "Libre", "media_puntos": "5.2"},
        ])
        pos_map = {"Portero": "GK", "Defensa": "DF", "Centrocampista": "MF", "Delantero": "FW"}
        xp_rows = []
        for _, r in pd.concat([sq, mkt], ignore_index=True).iterrows():
            ln = pos_map[r["posicion"]]
            xp_rows.append({
                "player_id": int(r["player_id"]),
                "best_line": ln,
                "natural_pos": ln,
                "valid_lines": ln,
                "xp_best": 5.5 if int(r["player_id"]) in (8801, 8805) else 4.0,
                "xp_healthy": 5.5 if int(r["player_id"]) in (8801, 8805) else 4.0,
                "p_start": 0.90,
                "is_available": True,
            })
        df_cal = pd.DataFrame([{"jornada": "Jornada 13", "part": 1, "fecha_hora": "2026-11-20 21:00:00", "estado_partido": "pending"}])
        plan = opt.generate_daily_plan(
            current_date="2026-11-18",
            my_manager_name="TestTeam",
            current_cash=15_000_000.0,
            squad_df=sq,
            df_market_all=mkt,
            market_listings_df=listings,
            xp_table=pd.DataFrame(xp_rows),
            efr_map={8801: 0.0, 8805: 210_000.0},
            recent_sold_ids={8801, 8805},
            phase_ctx=rules.compute_round_phase(pd.Timestamp("2026-11-18 10:00:00"), df_cal),
        )
        bid_pids = {int(b["player_id"]) for b in (plan.get("market_bids") or [])}
        self.assertNotIn(8801, bid_pids)
        self.assertIn(8805, bid_pids)

    def test_agent_audit_log_and_behavior_changelog_persistence(self):
        import sqlite3
        import tempfile
        import os
        from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger, AGENT_BEHAVIOR_CHANGELOG

        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "audit_test.db")
            with sqlite3.connect(db_p) as conn:
                conn.execute(
                    "CREATE TABLE Movimientos (id_unico TEXT, fecha TEXT, tipo TEXT, jugador TEXT, player_id INTEGER, comprador TEXT, vendedor TEXT, precio INTEGER, es_clausula TEXT)"
                )
                conn.execute(
                    "CREATE TABLE Pujas_Historico (id_puja TEXT, fecha TEXT, player_id INTEGER, jugador TEXT, precio_mercado_dia INTEGER, manager_pujador TEXT, importe_pujado INTEGER, gano_subasta TEXT, num_pujadores_subasta INTEGER, sobrepuja_pct REAL)"
                )
                conn.execute(
                    "INSERT INTO Movimientos VALUES ('m1', '2026-11-14 08:03:25', 'Clausulazo', 'Berenguer', 897, 'TestTeam', 'RivalB', 10000000, 'SÍ')"
                )
                # Duplicate same-day 06:03 / 07:03 rows for identical bid must deduplicate cleanly
                conn.execute(
                    "INSERT INTO Pujas_Historico VALUES ('p1', '2026-11-15 06:02:35', 39885, 'Jugador X', 2790000, 'TestTeam', 3075639, 'SÍ', 1, 10.24)"
                )
                conn.execute(
                    "INSERT INTO Pujas_Historico VALUES ('p2', '2026-11-15 07:02:35', 39885, 'Jugador X', 2790000, 'TestTeam', 3075639, 'SÍ', 1, 10.24)"
                )

            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=7020,
                nombre="Crack Manual",
                amount_eur=18_240_000,
                market_price_eur=18_000_000,
                counterparty="RivalC",
            )
            mem.resolve_pending_decision("CL-7020", "EXECUTED_MANUAL")

            stats = mem.backfill_audit_history_from_warehouse(team_name="TestTeam", sync_to_sheets=False)
            self.assertGreaterEqual(stats["changelog_inserted"], len(AGENT_BEHAVIOR_CHANGELOG))
            # Second call is idempotent on historical changelog
            self.assertEqual(mem.ensure_behavior_changelog_seeded(force_sync=False), 0)

            changelog_df = mem.get_behavior_changelog()
            self.assertIn("2026-11-07_v3_0_launch", set(changelog_df["version_id"].astype(str)))

            audit_df = mem.get_agent_activity_log(limit=100)
            puj_rows = audit_df[audit_df["tipo_evento"] == "PUJA_HISTORICA"]
            self.assertEqual(len(puj_rows), 1)
            self.assertEqual(puj_rows.iloc[0]["estado"], "GANADA")
            self.assertTrue((audit_df["tipo_evento"] == "CLAUSULA_HIST").any())
            self.assertTrue(((audit_df["tipo_evento"] == "CLAUSE_SNIPE") & (audit_df["estado"] == "EXECUTED_MANUAL")).any())

    def test_signed_multipos_goal_bonus_cdn_hydration_and_odds_scale(self):
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine
        from src.tools.backtester.causal_clock import StrictCausalDataView

        # 1. Start with NO players_transformed.csv and NO local JSON caches (exact tactical_pulse runner state)
        xp_eng = ExpectedPointsEngine(
            multipos_csv_path="/tmp/nonexistent_players_transformed.csv",
            bonus_clean_sheet=False,
            live_delta_path="",
            live_user_path="",
        )
        self.assertEqual(xp_eng.multipos_map, {})

        # Hydrate live multipositions from a FastDeltaRefresh-shaped payload
        fake_delta = {
            "multipos_map": {
                "1001": ["GK"],
                "1002": ["DF"],
                "1003": ["DF"],
                "1004": ["DF"],
                "1005": ["DF"],
                "1006": ["DF", "FW", "MF"],  # Versatile FW/DF/MF (like Angel Perez)
                "1007": ["MF"],              # Pure MF (like Tchouameni)
                "1008": ["FW", "MF"],        # Natural MF, high exp_goals (like Arda Guler)
                "1009": ["FW", "MF"],        # Natural FW, high exp_goals (like Berenguer)
                "1010": ["FW", "MF"],        # Natural MF, mid exp_goals (like Mario Soriano)
                "1011": ["FW", "MF"],        # Natural FW, low exp_goals (like Cepeda)
            }
        }
        updated = xp_eng.update_multipos_map(fake_delta)
        self.assertEqual(updated, 11)
        self.assertEqual(xp_eng.get_valid_lines(1006, "Delantero"), {"DF", "MF", "FW"})
        self.assertEqual(xp_eng.get_valid_lines(1008, "Centrocampista"), {"MF", "FW"})

        mkt = pd.DataFrame([
            {"player_id": 1001, "nombre": "GK_A", "equipo": "TeamMid", "posicion": "Portero", "estado": "ok", "precio": 3_000_000, "comuniate_titular": 1},
            {"player_id": 1002, "nombre": "DF_1", "equipo": "TeamFav", "posicion": "Defensa", "estado": "ok", "precio": 4_000_000, "comuniate_titular": 1},
            {"player_id": 1003, "nombre": "DF_2", "equipo": "TeamMid", "posicion": "Defensa", "estado": "ok", "precio": 2_000_000, "comuniate_titular": 1},
            {"player_id": 1004, "nombre": "DF_3", "equipo": "TeamMid", "posicion": "Defensa", "estado": "ok", "precio": 1_500_000, "comuniate_titular": 1},
            {"player_id": 1005, "nombre": "DF_4", "equipo": "TeamMid", "posicion": "Defensa", "estado": "ok", "precio": 1_200_000, "comuniate_titular": 1},
            {"player_id": 1006, "nombre": "Versatile_DF_MF_FW", "equipo": "TeamMid", "posicion": "Delantero", "estado": "ok", "precio": 2_700_000, "comuniate_titular": 1},
            {"player_id": 1007, "nombre": "Pure_MF", "equipo": "TeamFav", "posicion": "Centrocampista", "estado": "ok", "precio": 5_500_000, "comuniate_titular": 1},
            {"player_id": 1008, "nombre": "Star_MF_FW", "equipo": "TeamFav", "posicion": "Centrocampista", "estado": "ok", "precio": 18_000_000, "comuniate_titular": 1},
            {"player_id": 1009, "nombre": "Scorer_FW_MF", "equipo": "TeamFav", "posicion": "Delantero", "estado": "ok", "precio": 6_200_000, "comuniate_titular": 1},
            {"player_id": 1010, "nombre": "Playmaker_MF_FW", "equipo": "TeamMid", "posicion": "Centrocampista", "estado": "ok", "precio": 6_100_000, "comuniate_titular": 1},
            {"player_id": 1011, "nombre": "LowGoal_FW_MF", "equipo": "TeamDog", "posicion": "Delantero", "estado": "ok", "precio": 1_700_000, "comuniate_titular": 1},
        ])
        rep = pd.DataFrame(
            [{"player_id": 1008, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "goles": 1 if j in (1, 3, 5) else 0, "puntos_biwenger": 9.5} for j in range(1, 9)]
            + [{"player_id": 1009, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "goles": 1 if j in (1, 2, 4, 6) else 0, "puntos_biwenger": 6.5} for j in range(1, 9)]
            + [{"player_id": 1010, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "goles": 1 if j in (2, 7) else 0, "puntos_biwenger": 6.0} for j in range(1, 9)]
            + [{"player_id": 1011, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "goles": 0, "puntos_biwenger": 4.2} for j in range(1, 9)]
            + [{"player_id": 1006, "jornada_num": j, "minutos_jugados": 90, "es_titular": 1, "goles": 0, "puntos_biwenger": 4.5} for j in range(1, 9)]
        )
        # Calendar in decimal [0, 1] probability scale (matches real Partidos_Calendario)
        cal_dec = pd.DataFrame([
            {"jornada_num": 13, "part": 1, "local": "TeamFav", "visitante": "TeamDog", "estado_partido": "pending", "prob_local_1": 0.84, "prob_visitante_2": 0.05},
            {"jornada_num": 13, "part": 1, "local": "TeamMid", "visitante": "TeamOther", "estado_partido": "pending", "prob_local_1": 0.45, "prob_visitante_2": 0.25},
        ])
        # Same calendar in [0, 100] percentage scale -> must produce IDENTICAL match_multiplier & xP!
        cal_pct = cal_dec.copy()
        cal_pct["prob_local_1"] = cal_pct["prob_local_1"] * 100.0
        cal_pct["prob_visitante_2"] = cal_pct["prob_visitante_2"] * 100.0

        xp_dec = xp_eng.compute_xp_table(mkt, rep, cal_dec, target_jornada_num=13).set_index("player_id")
        xp_pct = xp_eng.compute_xp_table(mkt, rep, cal_pct, target_jornada_num=13).set_index("player_id")

        # Odds scale invariance & strong home favorite boost (> 1.05, never penalized to ~0.92!)
        self.assertAlmostEqual(float(xp_dec.loc[1008, "match_multiplier"]), float(xp_pct.loc[1008, "match_multiplier"]), places=4)
        self.assertGreater(float(xp_dec.loc[1008, "match_multiplier"]), 1.08)

        # Signed goal-bonus differential: natural MF moving forward to FW MUST have strictly lower xp_FW < xp_MF!
        self.assertLess(float(xp_dec.loc[1008, "xp_FW"]), float(xp_dec.loc[1008, "xp_MF"]) - 0.20)
        self.assertLess(float(xp_dec.loc[1010, "xp_FW"]), float(xp_dec.loc[1010, "xp_MF"]) - 0.05)
        # Natural FW moving back to MF / DF MUST have strictly higher xp_MF > xp_FW and xp_DF > xp_MF > xp_FW!
        self.assertGreater(float(xp_dec.loc[1009, "xp_MF"]), float(xp_dec.loc[1009, "xp_FW"]) + 0.20)
        self.assertGreater(float(xp_dec.loc[1006, "xp_DF"]), float(xp_dec.loc[1006, "xp_MF"]))
        self.assertGreater(float(xp_dec.loc[1006, "xp_MF"]), float(xp_dec.loc[1006, "xp_FW"]))

        # MILP must pick 5-4-1 placing Star/Scorer/Playmaker in MF, LowGoal in FW, and Versatile in DF!
        opt = PortfolioOptimizer(xp_engine=xp_eng)
        sol = opt.solve_joint_lineup_and_solvency_milp(
            squad_df=mkt,
            xp_table=xp_dec.reset_index(),
            efr_map={},
            current_cash=5_000_000.0,
            must_be_solvent=False,
        )
        self.assertEqual(sol["formation"], "5-4-1")
        line_by_pid = {int(s["player_id"]): s["linea"] for s in sol["lineup_slots"]}
        self.assertEqual(line_by_pid[1006], "DF")
        self.assertEqual(line_by_pid[1008], "MF")
        self.assertEqual(line_by_pid[1009], "MF")
        self.assertEqual(line_by_pid[1010], "MF")
        self.assertEqual(line_by_pid[1011], "FW")

        # 2. Exact exp_goals tie-breaker: higher xP player gets MF over lower xP player when both have 0 exp_goals delta
        sq_tie = mkt.copy()
        xp_tie = xp_dec.reset_index().copy()
        for pid_t, base_v in [(1008, 9.0), (1009, 6.0), (1010, 5.0), (1011, 3.0)]:
            mask_t = xp_tie["player_id"] == pid_t
            xp_tie.loc[mask_t, ["xp_MF", "xp_FW", "xp_best"]] = base_v
        sol_tie = opt.solve_joint_lineup_and_solvency_milp(
            squad_df=sq_tie, xp_table=xp_tie, efr_map={}, current_cash=5_000_000.0, must_be_solvent=False
        )
        line_tie = {int(s["player_id"]): s["linea"] for s in sol_tie["lineup_slots"]}
        self.assertEqual(line_tie[1008], "MF")
        self.assertEqual(line_tie[1011], "FW")

        # 3. Causal calendar masking: `xg_local_eci` & `xg_visitante_eci` must be masked on future matches
        if os.path.exists("./data/warehouse/biwenger_history.db"):
            v = StrictCausalDataView("./data/warehouse/biwenger_history.db")
            v.set_date("2026-10-15")
            cal_c = v.get_calendar_causal()
            j9_fut = cal_c[cal_c["jornada_num_int"] == 9]
            if not j9_fut.empty and "xg_local_eci" in j9_fut.columns:
                self.assertTrue((j9_fut["xg_local_eci"] == "").all(), "Future xg_local_eci leaked in causal calendar!")

    def test_sell_locked_days_for_sale_1_and_backtester_signed_multipos(self):
        from src.tools.backtester.market_env import AZFinanceMarketEnv

        # 1. With days_for_sale=1, a newly acquired player in `sell_locked_ids` must NOT consume a Top-5 listing slot
        rules = LeagueRulesEngine(market_max_user_sales=5, days_for_sale=1)
        opt = PortfolioOptimizer(rules=rules)
        sq = pd.DataFrame([
            {"player_id": 600 + i, "nombre": f"Flip_{i}", "posicion": "Centrocampista", "precio": 1_000_000 + i * 100_000, "subida_24h": 0}
            for i in range(6)
        ])
        roles = {600 + i: "SPECULATIVE_FLIP" for i in range(6)}
        listings = opt.select_top_k_preventive_listings(
            final_sq=sq,
            role_by_pid=roles,
            npv_by_pid={},
            efr_map={600 + i: 0.0 for i in range(6)},
            projected_max_debt_eur=0.0,
            sell_locked_ids={605},  # Highest price flip, bought today -> locked 24h!
            untouchable_ids=set(),
            max_slots=5,
        )
        listed_pids = {int(x["player_id"]) for x in listings}
        self.assertNotIn(605, listed_pids, "Sell-locked player (days_for_sale=1) was listed and would trigger HTTP 403!")
        self.assertEqual(len(listed_pids), 5)

        # 2. Backtester signed multiposition goal penalty: natural MF fielded as FW loses -1 pt per goal
        env = AZFinanceMarketEnv()
        env.player_meta[99901] = {"natural_pos": "MF", "nombre": "TestMF"}
        env.player_meta[99902] = {"natural_pos": "FW", "nombre": "TestFW"}
        env.ground_truth_round_pts[99] = {99901: 12, 99902: 10}
        env.ground_truth_goals[99] = {99901: 2, 99902: 1}
        env.ground_truth_awards[99] = {}
        env.rival_round_points[99] = {}
        env.locked_round_lineups[99] = {
            "is_solvent": True,
            "formation": "4-4-2",
            "owned_at_kickoff": {99901, 99902},
            "slots": [
                {"player_id": 99901, "linea": "FW"},  # MF -> FW with 2 goals => -2 pts (12 - 2 = 10)
                {"player_id": 99902, "linea": "MF"},  # FW -> MF with 1 goal  => +1 pt  (10 + 1 = 11)
            ] + [{"player_id": 99910 + k, "linea": "DF"} for k in range(9)],
        }
        res = env._score_locked_round(99)
        self.assertEqual(res["points"], 21)

    def test_v310_antichurn_troll_rival_filter_in_round_freeze_and_multipos_scarcity(self):
        """
        Regression test for the 2026-11-21 Ángel Pérez failure mode:
        1. Inflated rival showcase asks (>1.22x VM, e.g. 15.3M on a 5.2M VM player) must NOT
           bypass `starter_churn_guard` when evaluating healthy STRUCTURAL_STARTER disposals.
        2. Versatile multiposition players (DF/MF/FW) must be priced on primary-line scarcity
           with a versatility premium instead of being penalized as ABUNDANT across all 3 lines,
           and free-agent reinvestment wait rounds must stay strictly positive (> 0.0).
        3. Healthy STRUCTURAL_STARTERs must NOT be dumped via NPV_OPTIMAL_DISPOSAL during
           IN_ROUND_ACTIVE (before their match finishes) or at a realized loss while sitting on
           abundant idle cash (>= 2.5M) — while injured or severely crashing assets still sell.
        4. Flat-momentum rival direct transfers must cap overbid <= 12%.
        """
        from src.tools.strategy_engine.replacement_cost import MarketScarcityEngine, evaluate_hold_vs_sell_npv
        from src.tools.strategy_engine.auction_model import AuctionBidModel
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine
        from src.tools.strategy_engine.league_rules import RoundPhaseContext

        # 1. Multiposition scarcity must reward versatility (blended cost >= single-pos peer)
        #    and reinvestment wait rounds must never collapse to 0.0
        rows_mkt = [
            {"player_id": 39885, "nombre": "Versatile_FW", "posicion": "Delantero", "precio": 2_650_000, "propietario_liga": "Dani SR", "estado": "ok"},
        ]
        xp_rows = [
            {"player_id": 39885, "natural_pos": "FW", "valid_lines": "DF,FW,MF", "is_available": True, "estado": "ok", "p_start": 1.0, "p_start_healthy": 1.0, "xp_best": 3.8, "xp_healthy": 3.8},
        ]
        # Populate many cheap free DF/MF peers, but scarce FW peers
        for k in range(15):
            rows_mkt.append({"player_id": 7000 + k, "nombre": f"FreeDF_{k}", "posicion": "Defensa", "precio": 1_200_000, "propietario_liga": "Libre", "estado": "ok"})
            xp_rows.append({"player_id": 7000 + k, "natural_pos": "DF", "valid_lines": "DF", "is_available": True, "estado": "ok", "p_start": 0.9, "p_start_healthy": 0.9, "xp_best": 4.0, "xp_healthy": 4.0})
        for k in range(2):
            rows_mkt.append({"player_id": 7100 + k, "nombre": f"FreeFW_{k}", "posicion": "Delantero", "precio": 3_400_000, "propietario_liga": "Libre", "estado": "ok"})
            xp_rows.append({"player_id": 7100 + k, "natural_pos": "FW", "valid_lines": "FW", "is_available": True, "estado": "ok", "p_start": 0.9, "p_start_healthy": 0.9, "xp_best": 3.9, "xp_healthy": 3.9})

        sc = MarketScarcityEngine(pd.DataFrame(rows_mkt), pd.DataFrame(xp_rows), my_manager_name="Dani SR")
        prof_multi = sc.compute_replacement_profile(39885, "FW", 3.8, 2_650_000, valid_lines={"DF", "MF", "FW"})
        prof_single = sc.compute_replacement_profile(39885, "FW", 3.8, 2_650_000, valid_lines={"FW"})
        self.assertEqual(prof_multi.n_free_comparable, prof_single.n_free_comparable)
        self.assertEqual(prof_multi.scarcity_tier, "SCARCE")
        self.assertGreater(prof_multi.blended_replacement_cost_eur, prof_single.blended_replacement_cost_eur)

        _, wait_r, _ = sc.best_achievable_reinvestment_details(
            budget_eur=2_725_200, valid_lines={"DF", "MF", "FW"}, clauses_open=False, primary_pos="FW"
        )
        self.assertGreaterEqual(wait_r, 0.25)

        npv_ap = evaluate_hold_vs_sell_npv(
            player_id=39885,
            current_date="2026-11-21",
            market_price=2_650_000,
            sale_offer_eur=2_725_200,
            efr_72h=-72_000,
            is_available=True,
            estado="ok",
            xp_current=3.8,
            xp_healthy=3.8,
            p_start_healthy=1.0,
            valid_lines={"DF", "MF", "FW"},
            bench_backup_xp=2.2,
            scarcity_engine=sc,
            purchase_price=3_075_639,
            clauses_open=False,
            natural_pos="FW",
        )
        self.assertFalse(npv_ap["recommend_sell"], f"Healthy versatile starter wrongly flagged SELL: {npv_ap}")

        # 2. Full PortfolioOptimizer test: troll 15.3M rival listing + IN_ROUND_ACTIVE + 4.59M idle cash
        #    must NEVER sell a healthy STRUCTURAL_STARTER at a realized loss!
        xp_eng = ExpectedPointsEngine(multipos_csv_path="/tmp/nonexistent.csv", live_delta_path="", live_user_path="")
        xp_eng.update_multipos_map({"39885": ["DF", "MF", "FW"]})
        opt = PortfolioOptimizer(xp_engine=xp_eng)

        sq_list = [
            {"player_id": 1, "nombre": "GK1", "posicion": "Portero", "precio": 3_160_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-08-20", "precio_compra": 3_000_000},
            {"player_id": 2, "nombre": "DF1", "posicion": "Defensa", "precio": 4_030_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-11-01", "precio_compra": 4_000_000},
            {"player_id": 3, "nombre": "DF2", "posicion": "Defensa", "precio": 2_060_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-11-01", "precio_compra": 2_000_000},
            {"player_id": 4, "nombre": "DF3", "posicion": "Defensa", "precio": 1_640_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-11-01", "precio_compra": 1_600_000},
            {"player_id": 5, "nombre": "DF4", "posicion": "Defensa", "precio": 1_060_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-11-01", "precio_compra": 1_000_000},
            {"player_id": 6, "nombre": "MF1", "posicion": "Centrocampista", "precio": 18_590_000, "subida_24h": 120_000, "estado": "ok", "acquired_date": "2026-11-18", "precio_compra": 18_000_000},
            {"player_id": 7, "nombre": "MF2", "posicion": "Centrocampista", "precio": 6_220_000, "subida_24h": 50_000, "estado": "ok", "acquired_date": "2026-11-18", "precio_compra": 6_000_000},
            {"player_id": 8, "nombre": "MF3", "posicion": "Centrocampista", "precio": 5_650_000, "subida_24h": 10_000, "estado": "ok", "acquired_date": "2026-09-20", "precio_compra": 5_000_000},
            {"player_id": 9, "nombre": "MF4", "posicion": "Centrocampista", "precio": 3_030_000, "subida_24h": 10_000, "estado": "ok", "acquired_date": "2026-11-10", "precio_compra": 3_000_000},
            {"player_id": 10, "nombre": "FW1", "posicion": "Delantero", "precio": 6_240_000, "subida_24h": 60_000, "estado": "ok", "acquired_date": "2026-11-14", "precio_compra": 6_200_000},
            {"player_id": 39885, "nombre": "Ángel Pérez", "posicion": "Delantero", "precio": 2_650_000, "subida_24h": -30_000, "estado": "ok", "acquired_date": "2026-11-15", "precio_compra": 3_075_639},
            {"player_id": 12, "nombre": "BenchFW", "posicion": "Delantero", "precio": 1_690_000, "subida_24h": 0, "estado": "ok", "acquired_date": "2026-11-10", "precio_compra": 1_700_000},
        ]
        troll_rival = {"player_id": 19862, "nombre": "TrollStar", "posicion": "Centrocampista", "precio": 5_230_000, "subida_24h": 50_000, "estado": "ok", "propietario_liga": "Birra München"}
        df_sq = pd.DataFrame(sq_list)
        df_sq["propietario_liga"] = "Dani SR"
        df_all = pd.concat([df_sq, pd.DataFrame([troll_rival])], ignore_index=True)
        listings = pd.DataFrame([
            {"player_id": 19862, "jugador": "TrollStar", "seller_name": "Birra München", "precio_mercado_dia": 5_230_000, "ask_price": 15_320_000},
        ])
        pmap = {"Portero": "GK", "Defensa": "DF", "Centrocampista": "MF", "Delantero": "FW"}
        xp_all = []
        for _, r in df_all.iterrows():
            pid_r = int(r["player_id"])
            ln = pmap[r["posicion"]]
            xv = 6.5 if pid_r == 19862 else (3.8 if pid_r == 39885 else (3.0 if pid_r in (5, 12) else 5.0))
            vlines = "DF,FW,MF" if pid_r == 39885 else ln
            xp_all.append({
                "player_id": pid_r, "natural_pos": ln, "best_line": "DF" if pid_r == 39885 else ln,
                "valid_lines": vlines, "is_available": True, "estado": "ok",
                "p_start": 1.0 if pid_r == 39885 else 0.90, "p_start_healthy": 1.0 if pid_r == 39885 else 0.90,
                "xp_best": xv, "xp_healthy": xv,
                "xp_GK": xv if "GK" in vlines else 0.0,
                "xp_DF": xv if "DF" in vlines else 0.0,
                "xp_MF": xv if "MF" in vlines else 0.0,
                "xp_FW": xv if "FW" in vlines else 0.0,
            })

        phase_in_round = RoundPhaseContext(
            now_ts=pd.Timestamp("2026-11-21 09:04:00"),
            phase_name="IN_ROUND_ACTIVE",
            target_jornada_num=14,
            active_in_progress_jornada=13,
            next_kickoff_ts=pd.Timestamp("2026-11-27 21:00:00"),
            clause_lock_ts=pd.Timestamp("2026-11-25 21:00:00"),
            active_round_end_ts=pd.Timestamp("2026-11-23 23:00:00"),
            hours_to_kickoff=156.0,
            days_to_kickoff=6,
            hours_to_clause_lock=108.0,
            is_kickoff_day=False,
            must_be_solvent_now=False,
            clauses_open=False,
            can_use_credit_leverage=True,
            is_international_break=False,
            is_schedule_placeholder=False,
        )
        plan = opt.generate_daily_plan(
            current_date="2026-11-21",
            my_manager_name="Dani SR",
            current_cash=4_592_874.0,
            squad_df=df_sq,
            df_market_all=df_all,
            market_listings_df=listings,
            xp_table=pd.DataFrame(xp_all),
            efr_map={39885: -85_000.0},
            active_offers_map={39885: 2_725_200.0},
            phase_ctx=phase_in_round,
            clauses_open=False,
        )
        sold_pids = {int(s["player_id"]) for s in plan["routine_sales"]}
        listed_pids = {int(p["player_id"]) for p in plan["preventive_listings"]}
        self.assertNotIn(39885, sold_pids, "Healthy starter sold during IN_ROUND_ACTIVE due to troll rival listing!")
        self.assertNotIn(39885, listed_pids, "Healthy starter listed in escaparate during IN_ROUND_ACTIVE with zero debt!")

        # 3. Flat-momentum rival transfer overbid must stay <= 12% even under aggressive chaser multipliers
        am = AuctionBidModel()
        riv_neg = am.compute_optimal_bid(
            player_id=1952,
            market_price=4_030_000,
            asking_price=5_240_000,
            subida_24h=0.0,
            efr_72h=10_000.0,
            delta_xp_xi=0.95,
            p_start=0.85,
            seller_is_rival=True,
            idle_cash_eur=15_000_000.0,
            overbid_cap_mult=1.26,
            core_bid_aggression=1.18,
        )
        if riv_neg["should_bid"]:
            self.assertLessEqual(
                riv_neg["bid_amount"],
                int(4_030_000 * 1.121),
                f"Flat-momentum rival bid exceeded 12% cap: {riv_neg}",
            )
        riv_skip = am.compute_optimal_bid(
            player_id=1952,
            market_price=4_030_000,
            asking_price=5_500_000,
            subida_24h=0.0,
            efr_72h=10_000.0,
            delta_xp_xi=0.95,
            p_start=0.85,
            seller_is_rival=True,
            idle_cash_eur=15_000_000.0,
            overbid_cap_mult=1.26,
            core_bid_aggression=1.18,
        )
        self.assertFalse(riv_skip["should_bid"], f"Should skip +36% flat-momentum rival ask: {riv_skip}")

    def test_auction_bid_ladder_conditional_pricing(self):
        from src.tools.strategy_engine.auction_model import AuctionBidModel

        am = AuctionBidModel()
        # 1. Pure speculative flip: 0 rivals bids tightly near VM (+jitter); >=1 rival skips (Winner's Curse protection)
        spec_ladder = am.compute_bid_ladder(
            player_id=40552,
            market_price=2_000_000,
            asking_price=2_000_000,
            subida_24h=35_000,
            efr_72h=95_000,
            delta_xp_xi=0.0,
            p_start=0.50,
            idle_cash_eur=10_000_000,
        )
        self.assertTrue(spec_ladder["should_stage"])
        self.assertGreater(spec_ladder["bid_0_rivals"], 2_000_000)
        self.assertLessEqual(spec_ladder["bid_0_rivals"], 2_006_000, "0-rival spec bid should stay surgical near VM+jitter")
        self.assertEqual(spec_ladder["bid_1_rival"], 0, "Contested low-edge spec flip must be skipped")
        self.assertEqual(spec_ladder["bid_2plus_rivals"], 0, "Multi-rival low-edge spec flip must be skipped")
        self.assertGreaterEqual(spec_ladder["bid_blind"], spec_ladder["bid_0_rivals"])

        # 2. Core XI upgrade: monotonic 0_rivals < 1_rival <= 2plus_rivals, all <= intrinsic_value
        core_ladder = am.compute_bid_ladder(
            player_id=10276,
            market_price=4_000_000,
            asking_price=4_000_000,
            subida_24h=90_000,
            efr_72h=180_000,
            delta_xp_xi=1.40,
            p_start=0.92,
            idle_cash_eur=16_000_000,
        )
        self.assertGreater(core_ladder["bid_0_rivals"], 4_000_000)
        self.assertLessEqual(core_ladder["bid_0_rivals"], int(4_000_000 * 1.027))
        self.assertGreater(core_ladder["bid_1_rival"], core_ladder["bid_0_rivals"])
        self.assertGreaterEqual(core_ladder["bid_2plus_rivals"], core_ladder["bid_1_rival"])
        self.assertLess(core_ladder["bid_2plus_rivals"], core_ladder["eval_blind"]["intrinsic_value"])

    def test_staged_bid_chamber_lifecycle_and_user_veto(self):
        import sqlite3
        import tempfile
        import os
        from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger

        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "chamber.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            n = mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 1001, "nombre": "Objetivo A", "position": "MF", "regime": "CORE_XI_UPGRADE",
                        "market_price": 3_000_000, "ask_price": 3_000_000, "until_ts": 2_000_000_000,
                        "bid_0_rivals": 3_004_000, "bid_1_rival": 3_210_000, "bid_2plus_rivals": 3_420_000, "bid_blind": 3_180_000,
                    },
                    {
                        "player_id": 1002, "nombre": "Objetivo B", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 1_000_000, "ask_price": 1_000_000, "until_ts": 2_000_000_000,
                        "bid_0_rivals": 1_003_000, "bid_1_rival": 0, "bid_2plus_rivals": 0, "bid_blind": 1_018_000,
                    },
                ],
                close_date="2026-11-30",
            )
            self.assertEqual(n, 2)

            # Simulate user manually setting Objetivo B to CANCELAR in Sheets
            with sqlite3.connect(db_p) as conn:
                conn.execute("UPDATE Pujas_Recamara SET status='CANCELAR' WHERE stage_id='2026-11-30_1002'")
                conn.commit()

            armed = mem.get_armed_pre_close_bids(close_date="2026-11-30")
            self.assertEqual([int(r["player_id"]) for r in armed], [1001])

            # Re-staging same close_date preserves manual veto on 1002
            n2 = mem.stage_pre_close_bids(
                [
                    {"player_id": 1001, "nombre": "Objetivo A", "position": "MF", "bid_0_rivals": 3_005_000, "bid_blind": 3_180_000, "until_ts": 2_000_000_000},
                    {"player_id": 1002, "nombre": "Objetivo B", "position": "DF", "bid_0_rivals": 1_003_000, "bid_blind": 1_018_000, "until_ts": 2_000_000_000},
                ],
                close_date="2026-11-30",
            )
            self.assertEqual(n2, 1)
            all_rows = mem.get_staged_bids_for_close_date("2026-11-30")
            by_pid = {int(r["player_id"]): r["status"] for r in all_rows}
            self.assertEqual(by_pid[1001], "ARMED")
            self.assertEqual(by_pid[1002], "CANCELLED_BY_USER")

            # Batch outcome update
            upd = mem.update_staged_bids_batch([
                {"stage_id": "2026-11-30_1001", "status": "EXECUTED", "live_rivals_seen": "0", "executed_amount": 3_005_000, "execution_detail": "OK"}
            ])
            self.assertEqual(upd, 1)
            self.assertEqual(mem.get_armed_pre_close_bids(close_date="2026-11-30"), [])

    def test_morning_full_defers_computer_bids_and_executes_rival_offers(self):
        import tempfile
        import os
        from unittest.mock import MagicMock, patch
        import pandas as pd
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger
        from src.tools.strategy_engine.league_rules import RoundPhaseContext

        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "defer.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            now_ts = pd.Timestamp("2026-11-29 08:05:00")
            phase_ctx = RoundPhaseContext(
                now_ts=now_ts, phase_name="OPEN_TRADING", target_jornada_num=14,
                active_in_progress_jornada=None, next_kickoff_ts=pd.Timestamp("2026-12-04 21:00:00"),
                clause_lock_ts=pd.Timestamp("2026-12-02 21:00:00"), active_round_end_ts=None,
                hours_to_kickoff=132.9, days_to_kickoff=5, hours_to_clause_lock=84.9,
                is_kickoff_day=False, must_be_solvent_now=False, clauses_open=True,
                can_use_credit_leverage=True, is_international_break=False, is_schedule_placeholder=False,
            )
            sq_df = pd.DataFrame([
                {"player_id": 10, "nombre": "Pilar", "posicion": "Centrocampista", "precio": 5_000_000, "subida_24h": 50_000, "estado": "ok", "propietario_liga": "Demo FC"}
            ])
            fake_ctx = {
                "date": "2026-11-29", "team_name": "Demo FC", "team_id": 111, "league_name": "Demo",
                "league_id": 1, "current_cash": 8_000_000.0, "is_solvent": True, "is_live_api": True,
                "squad_df": sq_df,
                "market_today_df": sq_df.copy(),
                "listings_df": pd.DataFrame(), "offers_map": {}, "offer_id_by_pid": {}, "offers_meta_by_pid": {},
                "rival_incoming_offers": [], "incoming_counter_offers": [], "outgoing_bids": [],
                "available_max_bid": 15_000_000, "committed_bids_eur": 0, "league_bulletin": {},
                "currently_listed_pids": set(), "manager_id_by_name": {"Rival FC": 999},
                "sell_locked_ids": set(), "clause_locked_ids": set(), "phase_ctx": phase_ctx,
                "target_jornada_num": 14, "is_kickoff_day": False, "days_to_kickoff": 5,
                "indebted_rivals": set(), "league_median_max_bid": 20_000_000.0, "max_rival_pp": 25_000_000.0,
                "directives": {"untouchable_ids": set(), "force_sell_ids": set(), "blacklist_buy_ids": set(), "priority_target_ids": set()},
                "standings_snapshot": {"my_rank": 5, "total_managers": 15, "my_points": 500, "leader_points": 600, "second_points": 580, "podium_points": 560, "rounds_settled": 13, "my_net_worth": 60_000_000, "leader_net_worth": 70_000_000},
            }
            fake_plan = {
                "starting_cash": 8_000_000, "post_sales_cash": 8_000_000, "clauses_open": True,
                "is_kickoff_day": False, "can_use_credit_leverage": True,
                "routine_sales": [], "solvency_sales": [], "all_sales": [],
                "market_bids": [
                    {"action_type": "MARKET_BID", "player_id": 501, "nombre": "Libre Mercado", "position": "MF", "seller": "Mercado", "market_price": 2_000_000, "amount": 2_120_000, "delta_xp_xi": 0.9, "win_prob_est": 0.72, "regime": "CORE_XI_UPGRADE"},
                    {"action_type": "MARKET_BID", "player_id": 502, "nombre": "Objetivo Rival", "position": "FW", "seller": "Rival FC", "market_price": 3_000_000, "amount": 3_150_000, "delta_xp_xi": 1.1, "win_prob_est": 0.50, "regime": "RIVAL_DIRECT"},
                ],
                "staged_pre_close_bids": [
                    {"player_id": 501, "nombre": "Libre Mercado", "position": "MF", "seller": "Mercado", "market_price": 2_000_000, "ask_price": 2_000_000, "until_ts": 1796018400, "bid_0_rivals": 2_005_000, "bid_1_rival": 2_140_000, "bid_2plus_rivals": 2_280_000, "bid_blind": 2_120_000, "amount": 2_120_000, "regime": "CORE_XI_UPGRADE", "priority_rank": 1, "is_backup": False, "context": {"close_date": "2026-11-30"}},
                ],
                "settlement_context": {"close_date": "2026-11-30", "until_ts": 1796018400},
                "clause_snipes": [], "defensive_shields": [], "preventive_listings": [], "asset_theses": [],
                "scarcity_summary": {"free_ge_5m": 8, "free_ge_10m": 2},
                "lineup": {"formation": "4-4-2", "player_ids": [10], "slots": [], "expected_points": 45.0},
            }

            mock_actions = MagicMock()
            mock_actions.place_bid.return_value = {"status": "OK"}
            with patch.dict(os.environ, {"DEFER_COMPUTER_BIDS_TO_PRE_CLOSE": "true"}):
                runner = AutopilotRunner(mode="FULL_AUTO", db_path=db_p, dry_run=False, today_date="2026-11-29", trigger_phase="MORNING_FULL", use_live_delta=False)
                runner.memory = mem
                with patch.object(runner, "load_active_context", return_value=fake_ctx), \
                     patch.object(runner.optimizer, "generate_daily_plan", return_value=fake_plan), \
                     patch("src.tools.strategy_engine.autopilot.BiwengerMarketActions", return_value=mock_actions), \
                     patch("src.tools.strategy_engine.autopilot.TieredLLMRouter.get_client", return_value=None):
                    res = runner.execute_cycle(generate_briefing=False, send_notifications=False)

            # ONLY rival direct offer (502 -> seller_user_id=999) was sent immediately; Computer bid (501) was staged!
            self.assertEqual(mock_actions.place_bid.call_count, 1)
            _, kw = mock_actions.place_bid.call_args
            self.assertEqual(kw["player_id"], 502)
            self.assertEqual(kw["seller_user_id"], 999)
            self.assertEqual([int(b["player_id"]) for b in res["plan"]["market_bids"]], [502])
            self.assertEqual([int(b["player_id"]) for b in res["staged_pre_close_bids"]], [501])
            armed = mem.get_armed_pre_close_bids(close_date="2026-11-30")
            self.assertEqual([int(r["player_id"]) for r in armed], [501])

    def test_pre_market_close_sniper_ladder_cascade_guards_and_idempotency(self):
        import tempfile
        import os
        from unittest.mock import MagicMock, patch
        from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger
        from src.tools.scheduler.pre_market_close import PreMarketCloseSniper

        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "sniper.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            close_ts = 1_800_000_000

            # 1. Stage 4 cartridges:
            #   #1 Spec flip (bid_1_rival=0 -> skipped when 1 rival appears!)
            #   #2 Core XI (injured in CDN -> ABORTED_INJURED!)
            #   #3 Backup Spec flip (0 rivals -> cascades and wins at surgical bid_0_rivals!)
            #   #4 Core XI (1 rival -> executes at bid_1_rival!)
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 11, "nombre": "Flip Disputado", "position": "MF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 1_500_000, "ask_price": 1_500_000, "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 1_503_000, "bid_1_rival": 0, "bid_2plus_rivals": 0, "bid_blind": 1_525_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 3_000_000, "reserve_buf": 200_000, "max_bids_allowed": 2, "team_max_size": 25},
                    },
                    {
                        "player_id": 12, "nombre": "Lesionado Hoy", "position": "DF", "regime": "CORE_XI_UPGRADE",
                        "market_price": 3_000_000, "ask_price": 3_000_000, "until_ts": close_ts, "priority_rank": 2,
                        "bid_0_rivals": 3_015_000, "bid_1_rival": 3_200_000, "bid_2plus_rivals": 3_400_000, "bid_blind": 3_180_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 3_000_000, "reserve_buf": 200_000, "max_bids_allowed": 2, "team_max_size": 25},
                    },
                    {
                        "player_id": 13, "nombre": "Reserva Libre", "position": "FW", "regime": "SPECULATIVE_FLIP",
                        "market_price": 1_200_000, "ask_price": 1_200_000, "until_ts": close_ts, "priority_rank": 3,
                        "bid_0_rivals": 1_203_500, "bid_1_rival": 0, "bid_2plus_rivals": 0, "bid_blind": 1_230_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 3_000_000, "reserve_buf": 200_000, "max_bids_allowed": 2, "team_max_size": 25},
                    },
                    {
                        "player_id": 14, "nombre": "Titular Disputado", "position": "MF", "regime": "CORE_XI_UPGRADE",
                        "market_price": 4_000_000, "ask_price": 4_000_000, "until_ts": close_ts, "priority_rank": 4,
                        "bid_0_rivals": 4_020_000, "bid_1_rival": 4_310_000, "bid_2plus_rivals": 4_650_000, "bid_blind": 4_200_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 3_000_000, "reserve_buf": 200_000, "max_bids_allowed": 2, "team_max_size": 25},
                    },
                ],
                close_date="2026-11-30",
            )

            live_snap = {
                "league_id": 1, "user_id": 2, "balance": 6_000_000.0, "available_max_bid": 9_000_000.0,
                "committed_bids_eur": 0, "owned_pids": {99}, "squad_size": 15, "own_comp_bid_pids": set(),
                "comp_sales_by_pid": {
                    11: {"player_id": 11, "ask_price": 1_500_000, "until_ts": close_ts, "raw_bid_count": 1},
                    12: {"player_id": 12, "ask_price": 3_000_000, "until_ts": close_ts, "raw_bid_count": 0},
                    13: {"player_id": 13, "ask_price": 1_200_000, "until_ts": close_ts, "raw_bid_count": None},
                    14: {"player_id": 14, "ask_price": 4_000_000, "until_ts": close_ts, "raw_bid_count": 1},
                },
                "market_close_ts": close_ts, "market_has_live_bid_signal": True,
                "cdn_status_by_pid": {11: "ok", 12: "injured", 13: "ok", 14: "ok"},
                "elapsed_sec": 0.4,
            }

            # A. Window guards (outside > 60m and missed <= 30s)
            sniper_early = PreMarketCloseSniper(
                mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                memory_ledger=mem, until_fetcher=lambda: close_ts,
                clock_fn=lambda: close_ts - 7200.0,
            )
            r_early = sniper_early.execute(close_date="2026-11-30", notify=False)
            self.assertFalse(r_early["triggered"])
            self.assertIn("OUTSIDE_PRE_CLOSE_WINDOW", r_early["reason"])

            sniper_late = PreMarketCloseSniper(
                mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                memory_ledger=mem, until_fetcher=lambda: close_ts,
                clock_fn=lambda: close_ts - 20.0,
            )
            r_late = sniper_late.execute(close_date="2026-11-30", notify=False)
            self.assertFalse(r_late["triggered"])
            self.assertIn("MISSED_CLOSE_WINDOW", r_late["reason"])

            # B. Precision sleep & live-rivals execution + silent-on-OK notification
            now_box = [float(close_ts - 240)]  # 4 min before close -> should sleep 60s until T-180s
            slept = []
            def _fake_sleep(sec: float):
                slept.append(sec)
                now_box[0] += sec

            mock_actions = MagicMock()
            mock_actions.place_bid.return_value = {"status": "OK"}
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "true", "PRE_CLOSE_NOTIFY_CHANNEL": "SILENT_ON_OK"}):
                sniper = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions,
                    live_fetcher=lambda: live_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: now_box[0], sleep_fn=_fake_sleep,
                )
                res = sniper.execute(close_date="2026-11-30", notify=True)

            self.assertTrue(res["triggered"])
            self.assertAlmostEqual(sum(slept), 60.0, delta=0.5)
            self.assertEqual(res["bids_placed"], 2)
            self.assertFalse(res["notifications"]["sent"], "SILENT_ON_OK must stay completely silent on success")
            by_pid = {int(o["player_id"]): o for o in res["outcomes"]}
            self.assertEqual(by_pid[11]["status"], "SKIPPED_CONTESTED")
            self.assertEqual(by_pid[12]["status"], "ABORTED_INJURED")
            self.assertEqual(by_pid[13]["status"], "EXECUTED")
            self.assertEqual(by_pid[13]["executed_amount"], 1_203_500)
            self.assertEqual(by_pid[14]["status"], "EXECUTED")
            self.assertEqual(by_pid[14]["executed_amount"], 4_310_000)

            # C. Idempotency: second run does nothing
            res_dup = sniper.execute(close_date="2026-11-30", notify=False)
            self.assertFalse(res_dup["triggered"])
            self.assertIn(res_dup["reason"], ("ALREADY_DONE", "NO_ARMED_BIDS"))

            # D. Blind fallback + kickoff-day negative balance solvency abort
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 21, "nombre": "Solo Caja Viernes", "position": "FW", "regime": "CORE_XI_UPGRADE",
                        "market_price": 2_000_000, "ask_price": 2_000_000, "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 2_004_000, "bid_1_rival": 2_150_000, "bid_2plus_rivals": 2_300_000, "bid_blind": 2_110_000,
                        "context": {"is_kickoff_day_at_settlement": True, "safe_debt_cap": 0, "reserve_buf": 0, "max_bids_allowed": 3, "team_max_size": 25},
                    },
                ],
                close_date="2026-12-04",
            )
            debt_snap = {
                **live_snap,
                "balance": -500_000.0,
                "comp_sales_by_pid": {21: {"player_id": 21, "ask_price": 2_000_000, "until_ts": close_ts, "raw_bid_count": None}},
                "cdn_status_by_pid": {21: "ok"},
            }
            mock_actions2 = MagicMock()
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "false"}):
                sniper_ko = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions2,
                    live_fetcher=lambda: debt_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: float(close_ts - 120),
                )
                res_ko = sniper_ko.execute(close_date="2026-12-04", skip_sleep=True, notify=False)
            self.assertEqual(res_ko["bids_placed"], 0)
            self.assertEqual(res_ko["outcomes"][0]["status"], "ABORTED_SOLVENCY")
            self.assertEqual(res_ko["outcomes"][0]["live_rivals_seen"], "BLIND")
            mock_actions2.place_bid.assert_not_called()

    def test_auction_bid_ladder_computes_prudent_contested_floor_bids(self):
        from src.tools.strategy_engine.auction_model import AuctionBidModel

        am = AuctionBidModel()
        # 1. Modest-EFR speculative flip (Paredes-like): Pass-1 skips 1 & 2+ rivals,
        #    while Pass-2 computes a strictly profitable prudent floor in [bid_0, max_allowed]
        paredes_ladder = am.compute_bid_ladder(
            player_id=27996,
            market_price=2_140_000,
            asking_price=2_140_000,
            subida_24h=30_000,
            efr_72h=70_000,
            delta_xp_xi=0.0,
            p_start=0.50,
            idle_cash_eur=0.0,
        )
        self.assertEqual(paredes_ladder["bid_1_rival"], 0)
        self.assertEqual(paredes_ladder["bid_2plus_rivals"], 0)
        self.assertGreaterEqual(paredes_ladder["floor_bid_1_rival"], paredes_ladder["bid_0_rivals"])
        self.assertLessEqual(paredes_ladder["floor_bid_1_rival"], 2_140_000 + int(70_000 * 0.65))
        self.assertEqual(paredes_ladder["floor_bid_2plus_rivals"], paredes_ladder["floor_bid_1_rival"])
        self.assertLessEqual(
            paredes_ladder["floor_bid_1_rival"],
            paredes_ladder["eval_0"]["intrinsic_value"] - 35_000,
        )

        # 2. High-EFR speculative flip (Mouriño-like): Pass-1 approves 1 rival, skips 2+ rivals;
        #    Pass-2 leaves floor_1=0 (already Pass-1) and reuses <= bid_1_rival for floor_2p
        mourino_ladder = am.compute_bid_ladder(
            player_id=31018,
            market_price=2_100_000,
            asking_price=2_100_000,
            subida_24h=130_000,
            efr_72h=400_000,
            delta_xp_xi=0.0,
            p_start=0.60,
            idle_cash_eur=0.0,
        )
        self.assertGreater(mourino_ladder["bid_1_rival"], 0)
        self.assertEqual(mourino_ladder["floor_bid_1_rival"], 0)
        if mourino_ladder["bid_2plus_rivals"] == 0:
            self.assertGreaterEqual(mourino_ladder["floor_bid_2plus_rivals"], mourino_ladder["bid_0_rivals"])
            self.assertLessEqual(mourino_ladder["floor_bid_2plus_rivals"], mourino_ladder["bid_1_rival"])

    def test_pre_market_close_sniper_two_pass_contested_floor_priority_and_guards(self):
        import tempfile
        import os
        from unittest.mock import MagicMock, patch
        from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger
        from src.tools.scheduler.pre_market_close import PreMarketCloseSniper

        with tempfile.TemporaryDirectory() as tmpd:
            db_p = os.path.join(tmpd, "sniper_p2.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            close_ts = 1_800_100_000

            # Scenario A: 4 contested speculative flips (today's real 2026-12-17 scenario) + 1 uncontested backup
            # With max_bids_allowed=3:
            #   - Pass 1 MUST fire the uncontested backup (#5) FIRST!
            #   - Pass 2 MUST prioritize the 1-rival flip (#4 Paredes) BEFORE 2+-rival flips (#1 Drkusic, #2 Balde)
            #   - The remaining 2+-rival flips beyond max_bids_allowed stay SKIPPED_CONTESTED!
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 42119, "nombre": "Drkusic", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 720_000, "ask_price": 720_000, "intrinsic_value": 1_106_330, "efr_72h": 240_000,
                        "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 721_300, "bid_1_rival": 774_758, "bid_2plus_rivals": 0, "bid_blind": 734_912,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 10_000_000, "reserve_buf": 0,
                            "max_bids_allowed": 3, "team_max_size": 19,
                            "contested_floor_bids": {"1": 0, "2+": 774_758},
                        },
                    },
                    {
                        "player_id": 10040, "nombre": "Balde", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 790_000, "ask_price": 790_000, "intrinsic_value": 934_874, "efr_72h": 90_000,
                        "until_ts": close_ts, "priority_rank": 2,
                        "bid_0_rivals": 792_500, "bid_1_rival": 851_155, "bid_2plus_rivals": 0, "bid_blind": 807_435,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 10_000_000, "reserve_buf": 0,
                            "max_bids_allowed": 3, "team_max_size": 19,
                            "contested_floor_bids": {"1": 0, "2+": 848_500},
                        },
                    },
                    {
                        "player_id": 27996, "nombre": "Paredes", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 2_140_000, "ask_price": 2_140_000, "intrinsic_value": 2_252_680, "efr_72h": 70_000,
                        "until_ts": close_ts, "priority_rank": 3,
                        "bid_0_rivals": 2_143_100, "bid_1_rival": 0, "bid_2plus_rivals": 0, "bid_blind": 2_159_778,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 10_000_000, "reserve_buf": 0,
                            "max_bids_allowed": 3, "team_max_size": 19,
                            "contested_floor_bids": {"1": 2_174_600, "2+": 2_174_600},
                        },
                    },
                    {
                        "player_id": 99001, "nombre": "Reserva Sin Rivales", "position": "MF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 1_000_000, "ask_price": 1_000_000, "intrinsic_value": 1_180_000, "efr_72h": 110_000,
                        "until_ts": close_ts, "priority_rank": 4,
                        "bid_0_rivals": 1_002_500, "bid_1_rival": 0, "bid_2plus_rivals": 0, "bid_blind": 1_020_000,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 10_000_000, "reserve_buf": 0,
                            "max_bids_allowed": 3, "team_max_size": 19, "is_backup": True,
                        },
                    },
                ],
                close_date="2026-12-17",
            )
            live_snap = {
                "league_id": 1, "user_id": 2, "balance": -807_474.0, "available_max_bid": 17_935_026.0,
                "committed_bids_eur": 0, "owned_pids": {1, 2, 3}, "squad_size": 14, "own_comp_bid_pids": set(),
                "comp_sales_by_pid": {
                    42119: {"player_id": 42119, "ask_price": 720_000, "until_ts": close_ts, "raw_bid_count": 3},
                    10040: {"player_id": 10040, "ask_price": 790_000, "until_ts": close_ts, "raw_bid_count": 2},
                    27996: {"player_id": 27996, "ask_price": 2_140_000, "until_ts": close_ts, "raw_bid_count": 1},
                    99001: {"player_id": 99001, "ask_price": 1_000_000, "until_ts": close_ts, "raw_bid_count": 0},
                },
                "market_close_ts": close_ts, "market_has_live_bid_signal": True,
                "cdn_status_by_pid": {42119: "ok", 10040: "ok", 27996: "ok", 99001: "ok"},
                "elapsed_sec": 0.3,
            }

            placed_order = []
            mock_actions = MagicMock()
            def _track_bid(player_id, amount, seller_user_id=None):
                placed_order.append((player_id, amount))
                return {"status": "OK"}
            mock_actions.place_bid.side_effect = _track_bid

            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "true", "PRE_CLOSE_CONTESTED_FLOOR_ENABLED": "true"}):
                sniper = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions,
                    live_fetcher=lambda: live_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: float(close_ts - 120),
                )
                res = sniper.execute(close_date="2026-12-17", skip_sleep=True, notify=False)

            self.assertTrue(res["triggered"])
            self.assertEqual(res["bids_placed"], 3)
            self.assertEqual(res["pass2_floor_bids_placed"], 2)
            # Exact firing order: Pass 1 uncontested backup (99001) -> Pass 2 1-rival Paredes (27996) -> Pass 2 2+-rival Drkusic (42119)
            self.assertEqual(placed_order, [(99001, 1_002_500), (27996, 2_174_600), (42119, 774_758)])
            by_pid = {int(o["player_id"]): o for o in res["outcomes"]}
            self.assertEqual(by_pid[99001]["status"], "EXECUTED")
            self.assertEqual(by_pid[27996]["status"], "EXECUTED")
            self.assertIn("2.ª pasada suelo", by_pid[27996]["execution_detail"])
            self.assertEqual(by_pid[42119]["status"], "EXECUTED")
            self.assertEqual(by_pid[10040]["status"], "SKIPPED_CONTESTED")
            # Outcomes list preserves original priority_rank order
            self.assertEqual([int(o["player_id"]) for o in res["outcomes"]], [42119, 10040, 27996, 99001])

            # Scenario B: Legacy already-staged cartridge WITHOUT contested_floor_bids in context (Santiago Mouriño tomorrow)
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 31018, "nombre": "Santiago Mouriño", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 2_100_000, "ask_price": 2_100_000, "intrinsic_value": 2_743_884, "efr_72h": 400_000,
                        "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 2_101_900, "bid_1_rival": 2_280_318, "bid_2plus_rivals": 0, "bid_blind": 2_327_164,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 11_045_160, "reserve_buf": 0,
                            "max_bids_allowed": 4, "team_max_size": 19,
                        },
                    },
                ],
                close_date="2026-12-18",
            )
            mourino_snap = {
                **live_snap,
                "comp_sales_by_pid": {31018: {"player_id": 31018, "ask_price": 2_100_000, "until_ts": close_ts, "raw_bid_count": 2}},
                "cdn_status_by_pid": {31018: "ok"},
            }
            mock_actions_b = MagicMock()
            mock_actions_b.place_bid.return_value = {"status": "OK"}
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "true", "PRE_CLOSE_CONTESTED_FLOOR_ENABLED": "true"}):
                sniper_b = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions_b,
                    live_fetcher=lambda: mourino_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: float(close_ts - 120),
                )
                res_b = sniper_b.execute(close_date="2026-12-18", skip_sleep=True, notify=False)
            self.assertEqual(res_b["bids_placed"], 1)
            self.assertEqual(res_b["outcomes"][0]["status"], "EXECUTED")
            self.assertEqual(res_b["outcomes"][0]["executed_amount"], 2_280_318)

            # Scenario C: Toggle disabled (`PRE_CLOSE_CONTESTED_FLOOR_ENABLED=false`) skips cleanly
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 31018, "nombre": "Santiago Mouriño", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 2_100_000, "ask_price": 2_100_000, "intrinsic_value": 2_743_884, "efr_72h": 400_000,
                        "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 2_101_900, "bid_1_rival": 2_280_318, "bid_2plus_rivals": 0, "bid_blind": 2_327_164,
                        "context": {
                            "is_kickoff_day_at_settlement": False, "safe_debt_cap": 11_045_160, "reserve_buf": 0,
                            "max_bids_allowed": 4, "team_max_size": 19,
                            "contested_floor_bids": {"1": 0, "2+": 2_280_318},
                        },
                    },
                ],
                close_date="2026-12-19",
            )
            mock_actions_c = MagicMock()
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "true", "PRE_CLOSE_CONTESTED_FLOOR_ENABLED": "false"}):
                sniper_c = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions_c,
                    live_fetcher=lambda: mourino_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: float(close_ts - 120),
                )
                res_c = sniper_c.execute(close_date="2026-12-19", skip_sleep=True, notify=False)
            self.assertEqual(res_c["bids_placed"], 0)
            self.assertEqual(res_c["outcomes"][0]["status"], "SKIPPED_CONTESTED")
            mock_actions_c.place_bid.assert_not_called()

            # Scenario D: Kickoff day with negative balance still strictly aborts Pass-2 floor with ABORTED_SOLVENCY
            mem.stage_pre_close_bids(
                [
                    {
                        "player_id": 31018, "nombre": "Santiago Mouriño", "position": "DF", "regime": "SPECULATIVE_FLIP",
                        "market_price": 2_100_000, "ask_price": 2_100_000, "intrinsic_value": 2_743_884, "efr_72h": 400_000,
                        "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 2_101_900, "bid_1_rival": 2_280_318, "bid_2plus_rivals": 0, "bid_blind": 2_327_164,
                        "context": {
                            "is_kickoff_day_at_settlement": True, "safe_debt_cap": 0, "reserve_buf": 0,
                            "max_bids_allowed": 4, "team_max_size": 19,
                            "contested_floor_bids": {"1": 0, "2+": 2_280_318},
                        },
                    },
                ],
                close_date="2026-12-20",
            )
            mock_actions_d = MagicMock()
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "true", "PRE_CLOSE_CONTESTED_FLOOR_ENABLED": "true"}):
                sniper_d = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem, market_actions=mock_actions_d,
                    live_fetcher=lambda: mourino_snap, until_fetcher=lambda: close_ts,
                    clock_fn=lambda: float(close_ts - 120),
                )
                res_d = sniper_d.execute(close_date="2026-12-20", skip_sleep=True, notify=False)
            self.assertEqual(res_d["bids_placed"], 0)
            self.assertEqual(res_d["outcomes"][0]["status"], "ABORTED_SOLVENCY")
            mock_actions_d.place_bid.assert_not_called()

    def test_pending_round_bonus_prevents_tchouameni_sale_and_enforces_kickoff_safety(self):
        """
        Regression test for Dec 1 Tchouameni incident:
        - Exact Biwenger bonus formula reproduces J14 (31 pts, rank 12 -> 2,387,000 €; 90% = 2,148,000 €).
        - Split/partial round (J23 part 1 with 2 matches) NEVER credits a false pending bonus.
        - Kickoff day (`must_be_solvent_now=True`) STRICTLY returns 0 € pending bonus (anti-zero safety).
        """
        rules = LeagueRulesEngine.from_api_payload(
            {
                "id": 1643248,
                "name": "AZ Finance",
                "scoreID": 5,
                "settings": {
                    "maximumBid": "quarterTeam",
                    "bonusPoint": 50000,
                    "bonusFixed": 0,
                    "bonusRoundPointsPosition": [[4, 3000], [11, 24000], [12, 27000], [13, 30000], [14, 33000]],
                    "splitRound": "recalculation",
                },
            },
            apply_env_overrides=False,
        )
        self.assertEqual(rules.compute_round_bonus_eur(points=31, round_rank=12), 2_387_000)

        # Build realistic calendar: J14 (10 matches Nov 27..Nov 30 20:00 UTC), J23 part 1 (2 matches Dec 2), J15 (10 matches Dec 4..Dec 7)
        cal_rows = []
        j14_dts = [
            "2026-11-27 20:00:00", "2026-11-28 13:00:00", "2026-11-28 15:15:00", "2026-11-28 17:30:00",
            "2026-11-28 20:00:00", "2026-11-29 13:00:00", "2026-11-29 15:15:00", "2026-11-29 17:30:00",
            "2026-11-29 20:00:00", "2026-11-30 20:00:00",
        ]
        for i, dt_s in enumerate(j14_dts, start=1):
            cal_rows.append({"round_id": 4912, "jornada_num": 14, "part": 1, "match_id": 50830 + i, "fecha_hora": dt_s})
        for i, dt_s in enumerate(["2026-12-02 18:00:00", "2026-12-02 20:30:00"], start=1):
            cal_rows.append({"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 50930 + i, "fecha_hora": dt_s})
        for i in range(10):
            cal_rows.append({"round_id": 4913, "jornada_num": 15, "part": 1, "match_id": 50850 + i, "fecha_hora": f"2026-12-0{4 + (i // 4)} 20:00:00"})
        df_cal = pd.DataFrame(cal_rows)

        # Case A: Tuesday Dec 1 09:05 Madrid (all J14 matches finished, payout Tue ~16:00 < Wed Dec 2 19:00 J23 KO)
        now_tue = pd.Timestamp("2026-12-01 09:05:00")
        p_tue = rules.compute_round_phase(now_ts=now_tue, df_calendar=df_cal)
        self.assertFalse(p_tue.must_be_solvent_now)
        pb_tue = rules.estimate_pending_round_bonus(
            now_ts=now_tue,
            df_calendar=df_cal,
            phase_ctx=p_tue,
            settled_jornadas={1, 2, 13},
            live_round_info={"jornada_num": 14, "my_round_points": 31, "my_round_rank": 12, "lineup_counts": True},
        )
        self.assertEqual(pb_tue["jornada_num"], 14)
        self.assertEqual(pb_tue["raw_bonus_eur"], 2_387_000)
        self.assertEqual(pb_tue["conservative_bonus_eur"], 2_148_000)
        self.assertTrue(pb_tue["all_matches_finished"])

        # Case B: Wednesday Dec 2 09:05 Madrid (kickoff day of J23 -> MUST return 0 €!)
        now_wed = pd.Timestamp("2026-12-02 09:05:00")
        p_wed = rules.compute_round_phase(now_ts=now_wed, df_calendar=df_cal)
        self.assertTrue(p_wed.must_be_solvent_now)
        pb_wed = rules.estimate_pending_round_bonus(
            now_ts=now_wed,
            df_calendar=df_cal,
            phase_ctx=p_wed,
            settled_jornadas={13},
            live_round_info={"jornada_num": 14, "my_round_points": 31, "my_round_rank": 12, "lineup_counts": True},
        )
        self.assertEqual(pb_wed["conservative_bonus_eur"], 0)
        self.assertEqual(pb_wed["reason"], "KICKOFF_DAY_CASH_ONLY")

        # Case C: Thursday Dec 3 09:05 Madrid (J14 settled; J23 part 1 only had 2 matches -> split round MUST NOT credit bonus!)
        now_thu = pd.Timestamp("2026-12-03 09:05:00")
        p_thu = rules.compute_round_phase(now_ts=now_thu, df_calendar=df_cal)
        pb_thu = rules.estimate_pending_round_bonus(
            now_ts=now_thu,
            df_calendar=df_cal,
            phase_ctx=p_thu,
            settled_jornadas={13, 14},
            live_round_info={"jornada_num": 23, "my_round_points": 21, "my_round_rank": 5, "lineup_counts": True},
        )
        self.assertEqual(pb_thu["conservative_bonus_eur"], 0)

    def test_routine_sales_order_smart_collateral_and_thin_squad_guards(self):
        """
        Verifies:
        1) Flips/bench offers (`Hinojo`, `Prati`) are ALWAYS processed before `STRUCTURAL_STARTER` (`Tchouameni`)
           regardless of DataFrame row order, keeping `starter_churn_guard` engaged!
        2) Smart solvency collateral picks lower-xP/cheaper starters before exposing a 5.8M core starter.
        3) Thin-squad role & listing protection prevents downgrading a 4.36M XI starter (`Cancelo`) to SPECULATIVE_FLIP.
        """
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine
        from src.tools.strategy_engine.auction_model import AuctionBidModel
        rules = LeagueRulesEngine(credit_limit_ratio=0.25, market_max_user_sales=5)
        xp_eng = ExpectedPointsEngine(multipos_csv_path="__nonexistent__.csv")
        opt = PortfolioOptimizer(xp_engine=xp_eng, auction_model=AuctionBidModel(), rules=rules)

        # Build 13-player squad with Tchouameni FIRST in DataFrame (worst-case row order!)
        squad_rows = [
            {"player_id": 26048, "nombre": "Tchouameni", "posicion": "Centrocampista", "equipo": "Real Madrid", "estado": "ok", "precio": 5_760_000, "subida_24h": -40_000, "propietario_liga": "Dani SR", "acquired_date": "2026-09-21", "precio_compra": 4_970_040},
            {"player_id": 1, "nombre": "Remiro", "posicion": "Portero", "equipo": "Real Sociedad", "estado": "ok", "precio": 2_790_000, "subida_24h": -20_000, "propietario_liga": "Dani SR"},
            {"player_id": 2, "nombre": "Cancelo", "posicion": "Defensa", "equipo": "Barcelona", "estado": "ok", "precio": 4_360_000, "subida_24h": 10_000, "propietario_liga": "Dani SR"},
            {"player_id": 3, "nombre": "Javi", "posicion": "Defensa", "equipo": "Celta", "estado": "ok", "precio": 2_270_000, "subida_24h": -20_000, "propietario_liga": "Dani SR"},
            {"player_id": 4, "nombre": "Quagliata", "posicion": "Defensa", "equipo": "Deportivo", "estado": "ok", "precio": 1_860_000, "subida_24h": -10_000, "propietario_liga": "Dani SR"},
            {"player_id": 5, "nombre": "Belocian", "posicion": "Defensa", "equipo": "Racing", "estado": "ok", "precio": 1_570_000, "subida_24h": 50_000, "propietario_liga": "Dani SR"},
            {"player_id": 6, "nombre": "Arda", "posicion": "Centrocampista", "equipo": "Real Madrid", "estado": "ok", "precio": 19_440_000, "subida_24h": 100_000, "propietario_liga": "Dani SR"},
            {"player_id": 7, "nombre": "Soriano", "posicion": "Centrocampista", "equipo": "Deportivo", "estado": "ok", "precio": 6_430_000, "subida_24h": 0, "propietario_liga": "Dani SR"},
            {"player_id": 8, "nombre": "Berenguer", "posicion": "Delantero", "equipo": "Athletic", "estado": "ok", "precio": 6_670_000, "subida_24h": 80_000, "propietario_liga": "Dani SR"},
            {"player_id": 9, "nombre": "Fer Nino", "posicion": "Delantero", "equipo": "Elche", "estado": "ok", "precio": 4_520_000, "subida_24h": -30_000, "propietario_liga": "Dani SR"},
            {"player_id": 10, "nombre": "Adeyemi", "posicion": "Delantero", "equipo": "Barcelona", "estado": "ok", "precio": 6_300_000, "subida_24h": -50_000, "propietario_liga": "Dani SR"},
            {"player_id": 14466, "nombre": "Hinojo", "posicion": "Defensa", "equipo": "Espanyol", "estado": "ok", "precio": 990_000, "subida_24h": -20_000, "propietario_liga": "Dani SR"},
            {"player_id": 42814, "nombre": "Prati", "posicion": "Centrocampista", "equipo": "Racing", "estado": "ok", "precio": 870_000, "subida_24h": -10_000, "propietario_liga": "Dani SR"},
        ]
        # Add free agents so MarketScarcityEngine has comparables
        free_rows = [
            {"player_id": 500 + i, "nombre": f"Free_{i}", "posicion": pos_n, "equipo": "Getafe", "estado": "ok", "precio": 4_500_000, "subida_24h": 0, "propietario_liga": "Libre"}
            for i, pos_n in enumerate(["Centrocampista"] * 6 + ["Defensa"] * 6 + ["Delantero"] * 4)
        ]
        sq_df = pd.DataFrame(squad_rows)
        mkt_all = pd.DataFrame(squad_rows + free_rows)

        xp_rows = []
        xp_vals = {
            26048: ("MF", 4.85), 1: ("GK", 4.1), 2: ("DF", 4.0), 3: ("DF", 4.4), 4: ("DF", 3.5), 5: ("DF", 3.6),
            6: ("MF", 8.8), 7: ("MF", 5.8), 8: ("FW", 6.2), 9: ("FW", 5.5), 10: ("FW", 5.0),
            14466: ("DF", 2.5), 42814: ("MF", 2.4),
        }
        for r in squad_rows + free_rows:
            pid = r["player_id"]
            if pid in xp_vals:
                ln, xv = xp_vals[pid]
            else:
                ln = {"Centrocampista": "MF", "Defensa": "DF", "Delantero": "FW"}[r["posicion"]]
                xv = 5.4
            xp_rows.append({
                "player_id": pid, "nombre": r["nombre"], "equipo": r["equipo"], "natural_pos": ln,
                "valid_lines": ln, "is_available": True, "estado": "ok",
                "p_start": 0.90 if pid not in (14466, 42814) else 0.55,
                "p_start_healthy": 0.90 if pid not in (14466, 42814, 2) else (0.68 if pid == 2 else 0.55),
                "xp_healthy": xv, "match_mult": 1.0, "xp_base": xv,
                "xp_GK": xv if ln == "GK" else 0.0, "xp_DF": xv if ln == "DF" else 0.0,
                "xp_MF": xv if ln == "MF" else 0.0, "xp_FW": xv if ln == "FW" else 0.0,
                "xp_best": xv, "best_line": ln,
            })
        xp_df = pd.DataFrame(xp_rows)
        efr_map = {r["player_id"]: float(r["subida_24h"]) * 2.5 for r in squad_rows}
        efr_map[26048] = -100_000.0  # Moderate dip, NOT a severe crash
        offers_map = {
            26048: 5_662_800.0,  # -1.69% Machine offer on Tchouameni
            14466: 957_500.0,    # Hinojo
            42814: 899_000.0,    # +3.33% peak offer on Prati
        }

        # Test 1: Even with 0 pending bonus & cash=-1.435M, Hinojo + Prati clear debt FIRST -> Tchouameni MUST NOT be sold!
        plan_no_pb = opt.generate_daily_plan(
            current_date="2026-12-01",
            my_manager_name="Dani SR",
            current_cash=-1_435_082.0,
            squad_df=sq_df,
            df_market_all=mkt_all,
            market_listings_df=pd.DataFrame(),
            xp_table=xp_df,
            efr_map=efr_map,
            active_offers_map=offers_map,
            is_kickoff_day=False,
            days_to_kickoff=1,
            pending_round_bonus_eur=0.0,
        )
        sold_pids_no_pb = {int(s["player_id"]) for s in plan_no_pb["all_sales"]}
        self.assertNotIn(26048, sold_pids_no_pb, "Flips must clear debt before evaluating Tchouameni!")

        # Test 2: With J14 pending bonus (+2.148M €), Tchouameni is doubly protected AND Cancelo is classified STRUCTURAL_STARTER!
        plan_with_pb = opt.generate_daily_plan(
            current_date="2026-12-01",
            my_manager_name="Dani SR",
            current_cash=-1_435_082.0,
            squad_df=sq_df,
            df_market_all=mkt_all,
            market_listings_df=pd.DataFrame(),
            xp_table=xp_df,
            efr_map=efr_map,
            active_offers_map=offers_map,
            is_kickoff_day=False,
            days_to_kickoff=1,
            pending_round_bonus_eur=2_148_000.0,
        )
        sold_pids_pb = {int(s["player_id"]) for s in plan_with_pb["all_sales"]}
        self.assertNotIn(26048, sold_pids_pb)
        theses_by_pid = {int(t["player_id"]): t for t in plan_with_pb["asset_theses"]}
        self.assertEqual(theses_by_pid[2]["rol"], "STRUCTURAL_STARTER")

        # Test 3: Smart collateral for a 1.435M debt picks cheaper/lower-xP starters BEFORE Tchouameni (5.76M, 4.85 xP)
        role_map = {
            26048: "STRUCTURAL_STARTER", 4: "STRUCTURAL_STARTER", 5: "STRUCTURAL_STARTER",
            14466: "BENCH_PATCH", 6: "FRANCHISE_CORE",
        }
        col_sq = sq_df[sq_df["player_id"].isin(role_map.keys())].copy()
        listings_col = opt.select_top_k_preventive_listings(
            final_sq=col_sq,
            role_by_pid=role_map,
            npv_by_pid={},
            efr_map=efr_map,
            projected_max_debt_eur=1_435_000.0,
            sell_locked_ids=set(),
            untouchable_ids=set(),
            max_slots=5,
            xp_by_pid={26048: 4.85, 4: 3.5, 5: 3.6, 14466: 2.5, 6: 8.8},
        )
        listed_pids_col = [int(x["player_id"]) for x in listings_col]
        self.assertIn(14466, listed_pids_col)
        self.assertIn(4, listed_pids_col)
        self.assertNotIn(26048, listed_pids_col, "Smart collateral must NOT expose 5.76M Tchouameni when cheaper starters cover 1.435M debt!")

    def test_comuniate_accent_surname_team_matching_and_no_unfair_crush(self):
        """Verifies Comuniate accent/surname/team-alias matching & prevents crushing teams missing from preview."""
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine, build_comuniate_lookup, lookup_comuniate_entry

        entries = [
            ("Real Madrid", "Tchouaméni", (1.0, False)),
            ("Athletic Club", "Álex Berenguer", (1.0, False)),
            ("Real Sociedad", "Alex Remiro", (1.0, False)),
            ("Barcelona", "Joao Cancelo", (1.0, False)),
            ("Elche", "Lucas Cepeda", (1.0, False)),
            ("Elche", "Fernando Niño", (1.0, False)),
            ("Espanyol", "Roger Hinojo", (0.8, False)),
        ]
        lk = build_comuniate_lookup(entries)
        for team, nm in [
            ("Real Madrid", "Tchouameni"),
            ("Athletic", "Berenguer"),
            ("Real Sociedad", "Remiro"),
            ("Barcelona", "Cancelo"),
            ("Elche", "Cepeda"),
            ("Elche", "Fer Niño"),
            ("Espanyol", "Hinojo"),
        ]:
            hit = lookup_comuniate_entry(lk, team, nm)
            self.assertIsNotNone(hit, f"Expected Comuniate match for {nm} ({team})")
            self.assertGreaterEqual(hit[0], 0.8)

        # Verify team NOT present in Comuniate round is NOT crushed to 0.24
        xp_eng = ExpectedPointsEngine(multipos_csv_path="__nonexistent__.csv")
        df_mkt = pd.DataFrame([
            {"player_id": 100, "nombre": "Tchouameni", "equipo": "Real Madrid", "posicion": "Centrocampista", "estado": "ok", "precio": 5_800_000, "media_puntos": 5.0},
            {"player_id": 101, "nombre": "Regular Celta", "equipo": "Celta", "posicion": "Defensa", "estado": "ok", "precio": 4_500_000, "media_puntos": 4.8},
        ])
        df_com = pd.DataFrame([
            {"equipo": "Real Madrid", "nombre": "Tchouaméni", "titularidad": "100%", "suplente": "", "duda": "0"},
        ])
        df_xp = xp_eng.compute_xp_table(df_market_today=df_mkt, df_reports_past=pd.DataFrame(), df_calendar=pd.DataFrame(), target_jornada_num=15, df_comuniate_round=df_com)
        by_id = df_xp.set_index("player_id")
        self.assertGreaterEqual(float(by_id.loc[100, "p_start"]), 0.99)
        self.assertGreaterEqual(float(by_id.loc[101, "p_start"]), 0.70, "Team absent from Comuniate preview must not be crushed!")

    def test_pre_close_sniper_critical_abort_alerts_and_rollover_guard(self):
        """Verifies arriving after staged close (even if live market rolled over to tomorrow) triggers critical abort + alert + EXPIRED."""
        from unittest.mock import patch
        from src.tools.scheduler.pre_market_close import PreMarketCloseSniper
        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "test_sniper_abort.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            staged_close = 1_796_277_600  # Dec 3 07:00 Madrid
            tomorrow_close = staged_close + 86_400
            mem.stage_pre_close_bids(
                [{
                    "player_id": 32629, "nombre": "Marc Casadó", "position": "MF", "regime": "CORE_XI_UPGRADE",
                    "market_price": 2_630_000, "ask_price": 2_630_000, "until_ts": staged_close, "priority_rank": 1,
                    "bid_0_rivals": 2_632_500, "bid_1_rival": 2_705_072, "bid_2plus_rivals": 0, "bid_blind": 2_660_197,
                    "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 5_000_000, "reserve_buf": 0, "max_bids_allowed": 4, "team_max_size": 19},
                }],
                close_date="2026-12-03",
            )
            with patch("src.tools.scheduler.pre_market_close.NotificationHub.dispatch_pre_close_report", return_value={"sent": True}) as mock_nt:
                sniper = PreMarketCloseSniper(
                    mode="FULL_AUTO", db_path=db_p, dry_run=False, lead_seconds=180,
                    memory_ledger=mem,
                    until_fetcher=lambda: tomorrow_close,
                    clock_fn=lambda: float(staged_close + 60),  # 1 min AFTER today's close!
                )
                res = sniper.execute(close_date="2026-12-03", notify=True)
            self.assertFalse(res["triggered"])
            self.assertTrue(res.get("critical_abort"))
            self.assertIn("MISSED_CLOSE_WINDOW", res["reason"])
            mock_nt.assert_called_once()
            rows_after = mem.get_staged_bids_for_close_date("2026-12-03")
            self.assertEqual(rows_after[0]["status"], "EXPIRED")

    def test_sync_local_tabs_decimal_normalization_midweek_settle_and_rival_cooldown(self):
        """Verifies CI tab hydration lists, Spanish decimal comma normalization, midweek settle->KO days, and rival cooldown."""
        from src.tools.data_extraction.sync_local import MEMORY_TAB_PKS, PULSE_LIGHT_TAB_PKS, _values_to_typed_df

        self.assertIn("Primas_Jornadas", MEMORY_TAB_PKS)
        self.assertIn("Movimientos", MEMORY_TAB_PKS)
        self.assertIn("Primas_Jornadas", PULSE_LIGHT_TAB_PKS)
        self.assertIn("Movimientos", PULSE_LIGHT_TAB_PKS)

        df_typed = _values_to_typed_df([
            ["player_id", "media_puntos", "xp_best", "racha_fitness", "plantilla_ids"],
            ["26048", "4,78", "4,1", "3,None,5,6,9", "7003,897,1952"],
        ])
        self.assertAlmostEqual(float(df_typed.iloc[0]["media_puntos"]), 4.78, places=2)
        self.assertAlmostEqual(float(df_typed.iloc[0]["xp_best"]), 4.1, places=2)
        self.assertEqual(str(df_typed.iloc[0]["racha_fitness"]), "3,None,5,6,9")
        self.assertEqual(str(df_typed.iloc[0]["plantilla_ids"]), "7003,897,1952")

        # Rival cooldown persistence
        with tempfile.TemporaryDirectory() as td:
            mem = StrategyMemoryLedger(db_path=os.path.join(td, "cd.db"), sync_sheets=False)
            mem.record_rival_bid_cooldown(26131, "Joan GM", 1_650_000, today_iso="2026-12-03", cooldown_days=4)
            active = mem.get_rival_bid_cooldowns(today_iso="2026-12-05")
            self.assertIn("26131:joan gm", active)
            expired = mem.get_rival_bid_cooldowns(today_iso="2026-12-08")
            self.assertEqual(expired, {})

        # Midweek J23 (Dec 2) -> settle Dec 3 07:00 -> next KO J15 Dec 4 21:00 = 1 day (not hardcoded 5!)
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine
        from src.tools.strategy_engine.auction_model import AuctionBidModel
        rules = LeagueRulesEngine(credit_limit_ratio=0.25, market_max_user_sales=5)
        df_cal = pd.DataFrame([
            {"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 1, "fecha_hora": "2026-12-02 18:00:00"},
            {"round_id": 4913, "jornada_num": 15, "part": 1, "match_id": 2, "fecha_hora": "2026-12-04 20:00:00"},
        ])
        phase_dec2 = rules.compute_round_phase(now_ts=pd.Timestamp("2026-12-02 09:05:00"), df_calendar=df_cal)
        xp_eng = ExpectedPointsEngine(multipos_csv_path="__nonexistent__.csv")
        opt = PortfolioOptimizer(xp_engine=xp_eng, auction_model=AuctionBidModel(), rules=rules)
        sq_min = pd.DataFrame([
            {"player_id": 1, "nombre": "GK", "posicion": "Portero", "equipo": "A", "estado": "ok", "precio": 2_000_000, "subida_24h": 0, "propietario_liga": "Dani SR"},
        ])
        mkt_min = pd.DataFrame([
            {"player_id": 1, "nombre": "GK", "posicion": "Portero", "equipo": "A", "estado": "ok", "precio": 2_000_000, "subida_24h": 0, "propietario_liga": "Dani SR"},
            {"player_id": 32629, "nombre": "Marc Casadó", "posicion": "Centrocampista", "equipo": "Deportivo", "estado": "ok", "precio": 2_630_000, "subida_24h": 0, "propietario_liga": "Libre"},
        ])
        listings_min = pd.DataFrame([
            {"player_id": 32629, "jugador": "Marc Casadó", "seller_name": "Mercado", "precio_mercado_dia": 2_630_000, "ask_price": 2_630_000, "until_ts": 1_796_277_600},
        ])
        xp_min = pd.DataFrame([
            {"player_id": 1, "nombre": "GK", "equipo": "A", "natural_pos": "GK", "valid_lines": "GK", "is_available": True, "estado": "ok", "p_start": 0.9, "p_start_healthy": 0.9, "xp_healthy": 4.0, "match_mult": 1.0, "xp_base": 4.0, "xp_GK": 4.0, "xp_DF": 0.0, "xp_MF": 0.0, "xp_FW": 0.0, "xp_best": 4.0, "best_line": "GK"},
            {"player_id": 32629, "nombre": "Marc Casadó", "equipo": "Deportivo", "natural_pos": "MF", "valid_lines": "MF", "is_available": True, "estado": "ok", "p_start": 0.9, "p_start_healthy": 0.9, "xp_healthy": 4.5, "match_mult": 1.0, "xp_base": 4.5, "xp_GK": 0.0, "xp_DF": 0.0, "xp_MF": 4.5, "xp_FW": 0.0, "xp_best": 4.5, "best_line": "MF"},
        ])
        plan_dec2 = opt.generate_daily_plan(
            current_date="2026-12-02",
            my_manager_name="Dani SR",
            current_cash=8_471_218.0,
            squad_df=sq_min,
            df_market_all=mkt_min,
            market_listings_df=listings_min,
            xp_table=xp_min,
            efr_map={32629: 50_000.0},
            phase_ctx=phase_dec2,
            df_calendar=df_cal,
            compute_pre_close_ladders=True,
        )
        self.assertEqual(plan_dec2["settlement_context"]["days_settlement_to_kickoff"], 1)

    def test_phase2_fixes_clause_guardrails_dispatcher_split_round_memory_and_http_error(self):
        """
        Comprehensive Phase 2 regression test covering:
        - ClauseSniper mid_tier_overpay_block (blocks Javi Rodriguez 2.20x MODERATE profile)
        - Guardrails v2 (pending_round_bonus_eur + FULL_AUTO clause cash deduction)
        - LeagueRulesEngine split-round clusters (J23 Dec 2 + Feb 6 2027 BOTH visible) & widened FINAL_LINEUP_GUARD
        - DynamicRoundDispatcher POST_ROUND_SETTLEMENT picks J15 even when J23 already exists in Primas_Jornadas
        - StrategyMemory cloud-persisted directives & Telegram offset ACK
        - AutopilotRunner HTTP_400 rejection never counted as success & kickoff-day counter-offer credit guard
        """
        from unittest.mock import patch, MagicMock
        from src.tools.strategy_engine.clause_sniper import ClauseSniper
        from src.tools.strategy_engine.replacement_cost import MarketScarcityEngine
        from src.tools.coach_analytic.guardrails import validate_autopilot_plan_v2
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.scheduler.dynamic_dispatcher import DynamicRoundDispatcher
        from src.tools.notifications.telegram_bot import TelegramDirectorBot

        # 1. ClauseSniper: Javi Rodriguez 2.20x overpay (2.27M VM, 5.0M clause, MODERATE) must be BLOCKED
        rules = LeagueRulesEngine(credit_limit_ratio=0.25, market_max_user_sales=5, clause_enabled=True)
        mkt_jr = pd.DataFrame([
            {"player_id": 33839, "nombre": "Javi Rodríguez", "equipo": "Celta", "posicion": "Defensa", "precio": 2_270_000, "subida_24h": 40_000, "clausula_actual": 5_000_000, "media_puntos": 4.2, "propietario_liga": "Palmeroks", "estado": "ok"},
            {"player_id": 9001, "nombre": "DF Libre 1", "equipo": "A", "posicion": "Defensa", "precio": 2_000_000, "subida_24h": 0, "clausula_actual": 0, "media_puntos": 4.4, "propietario_liga": "Libre", "estado": "ok"},
            {"player_id": 9002, "nombre": "DF Libre 2", "equipo": "B", "posicion": "Defensa", "precio": 2_100_000, "subida_24h": 0, "clausula_actual": 0, "media_puntos": 4.3, "propietario_liga": "Libre", "estado": "ok"},
            {"player_id": 9003, "nombre": "DF Libre 3", "equipo": "C", "posicion": "Defensa", "precio": 2_200_000, "subida_24h": 0, "clausula_actual": 0, "media_puntos": 4.2, "propietario_liga": "Libre", "estado": "ok"},
        ])
        xp_jr = pd.DataFrame([
            {"player_id": 33839, "natural_pos": "DF", "valid_lines": "DF", "is_available": True, "p_start": 0.90, "p_start_healthy": 0.90, "xp_best": 4.5, "xp_healthy": 4.5, "best_line": "DF"},
            {"player_id": 9001, "natural_pos": "DF", "valid_lines": "DF", "is_available": True, "p_start": 0.90, "p_start_healthy": 0.90, "xp_best": 4.4, "xp_healthy": 4.4, "best_line": "DF"},
            {"player_id": 9002, "natural_pos": "DF", "valid_lines": "DF", "is_available": True, "p_start": 0.90, "p_start_healthy": 0.90, "xp_best": 4.3, "xp_healthy": 4.3, "best_line": "DF"},
            {"player_id": 9003, "natural_pos": "DF", "valid_lines": "DF", "is_available": True, "p_start": 0.90, "p_start_healthy": 0.90, "xp_best": 4.2, "xp_healthy": 4.2, "best_line": "DF"},
        ])
        sc_eng = MarketScarcityEngine(mkt_jr, xp_jr, my_manager_name="Dani SR", rules=rules)
        sniper = ClauseSniper(policy="VALUE_COMPOUND_VORP", rules=rules, league_ratio_cap=2.25)
        targets = sniper.scan_offensive_targets(
            df_market_today=mkt_jr,
            xp_table=xp_jr,
            efr_map={33839: 120_000.0},
            my_manager_name="Dani SR",
            my_current_xi_floor_by_pos={"DF": 1.6},
            max_budget=8_000_000.0,
            idle_cash_eur=8_000_000.0,
            clauses_open=True,
            scarcity_engine=sc_eng,
        )
        self.assertEqual([t["player_id"] for t in targets], [], "2.20x MODERATE mid-tier defender must be blocked!")

        # 2. Guardrails v2: pending_round_bonus_eur unlocks valid non-KO bids & FULL_AUTO deducts clauses
        plan_g = {
            "starting_cash": 6_000_000.0,
            "is_kickoff_day": False,
            "clauses_open": True,
            "can_use_credit_leverage": True,
            "all_sales": [],
            "routine_sales": [],
            "solvency_sales": [],
            "clause_snipes": [
                {"player_id": 1, "nombre": "Star1", "amount": 4_000_000, "requires_human_approval": True},
                {"player_id": 2, "nombre": "Star2", "amount": 4_000_000, "requires_human_approval": True},
            ],
            "market_bids": [{"player_id": 3, "nombre": "Bid1", "amount": 3_500_000, "win_prob_est": 1.0}],
            "defensive_shields": [],
            "preventive_listings": [],
        }
        val_g = validate_autopilot_plan_v2(
            plan=plan_g,
            squad_value=40_000_000.0,
            unlocked_collateral=0.0,
            pending_round_bonus_eur=2_000_000.0,
            auto_execute_clauses=True,
        )
        self.assertEqual(len(val_g["approved_plan"]["clause_snipes"]), 1, "Second 4M clause must be blocked once first 4M deducted from 6M cash!")
        self.assertEqual(val_g["projected_cash"], 2_000_000.0)
        self.assertEqual(len(val_g["approved_plan"]["market_bids"]), 1, "Pending +2M bonus must allow 3.5M bid on 2M remaining cash!")

        # 3. LeagueRulesEngine split-round J23 clusters (Dec 2 + Feb 6 2027) & 75m FINAL_LINEUP_GUARD
        cal_split = pd.DataFrame([
            {"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 1, "fecha_hora": "2026-12-02 18:00:00"},
            {"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 2, "fecha_hora": "2026-12-02 20:30:00"},
            {"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 3, "fecha_hora": "2027-02-06 15:00:00"},
            {"round_id": 4921, "jornada_num": 23, "part": 1, "match_id": 4, "fecha_hora": "2027-02-06 17:30:00"},
            {"round_id": 4913, "jornada_num": 15, "part": 1, "match_id": 5, "fecha_hora": "2026-12-04 20:00:00"},
        ])
        p_feb = rules.compute_round_phase(now_ts=pd.Timestamp("2027-02-04 12:00:00"), df_calendar=cal_split)
        self.assertEqual(p_feb.target_jornada_num, 23)
        self.assertEqual(p_feb.next_kickoff_ts.strftime("%Y-%m-%d"), "2027-02-06")
        p_flg = rules.compute_round_phase(now_ts=pd.Timestamp("2026-12-04 19:45:00"), df_calendar=cal_split)
        self.assertTrue(p_flg.in_final_lineup_guard_window, "1.25h before kickoff must be inside widened FINAL_LINEUP_GUARD")

        # 4. DynamicRoundDispatcher POST_ROUND_SETTLEMENT: J15 fires even though J23 is already in Primas_Jornadas!
        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "disp.db")
            mem = StrategyMemoryLedger(db_path=db_p, sync_sheets=False)
            mem.mark_round_event_fired("J23_POST_ROUND_SETTLEMENT", 23, "POST_ROUND_SETTLEMENT", "OK", "already done")
            import sqlite3
            with sqlite3.connect(db_p) as conn:
                pd.DataFrame([
                    {"Jornada": "Jornada 23", "Manager": "Dani SR", "User ID": "9878097", "Puntos": 12, "Prima Recibida": "1.350.000 €", "Fecha": "2026-12-03 17:03:21"},
                    {"Jornada": "Jornada 15", "Manager": "Dani SR", "User ID": "9878097", "Puntos": 55, "Prima Recibida": "3.200.000 €", "Fecha": "2026-12-08 16:45:00"},
                ]).to_sql("Primas_Jornadas", conn, if_exists="replace", index=False)
                pd.DataFrame([
                    {"round_id": 4914, "jornada_num": 16, "part": 1, "match_id": 99, "fecha_hora": "2026-12-11 20:00:00"},
                ]).to_sql("Partidos_Calendario", conn, if_exists="replace", index=False)

            disp = DynamicRoundDispatcher(db_path=db_p)
            disp.memory = mem
            with patch.object(disp, "_ensure_full_warehouse_ready"), \
                 patch("src.tools.strategy_engine.autopilot.AutopilotRunner") as m_ap:
                m_ap.return_value.execute_cycle.return_value = {"projected_cash": 10_000_000, "plan": {"lineup": {"formation": "4-4-2"}}}
                res_d = disp.check_and_dispatch(
                    now_ts=pd.Timestamp("2026-12-08 18:15:00"),
                    mode="DRY_RUN",
                    notify=False,
                    drain_telegram=False,
                )
            self.assertTrue(res_d["triggered"])
            self.assertEqual(res_d["event_key"], "J15_POST_ROUND_SETTLEMENT")

            # 5. StrategyMemory cloud-persisted directives & Telegram offset survive local JSON loss
            mem.directives_path = os.path.join(td, "directives.json")
            mem.add_user_directive("untouchable", "Arda Güler", source="TELEGRAM")
            os.remove(mem.directives_path)
            reloaded = mem._load_local_directives_dict()
            self.assertIn("Arda Güler", reloaded["untouchables"])
            mem.save_telegram_offset(987654)
            self.assertEqual(mem.get_telegram_offset(), 987654)

        # 6. AutopilotRunner HTTP_400 never counts as success & kickoff-day rival counter-offer never uses credit
        self.assertFalse(AutopilotRunner._is_action_succeeded({"status": "HTTP_400"}))
        self.assertFalse(AutopilotRunner._is_action_succeeded({"status": "ERROR"}))
        self.assertTrue(AutopilotRunner._is_action_succeeded({"status": "OK"}))
        self.assertTrue(AutopilotRunner._is_action_succeeded({"status": "DRY_RUN"}))
        self.assertFalse(AutopilotRunner._is_live_action_executed({"status": "DRY_RUN"}))
        self.assertFalse(AutopilotRunner._is_live_action_executed({"status": "HTTP_403"}))
        self.assertTrue(AutopilotRunner._is_live_action_executed({"status": "OK"}))

        ap_dummy = AutopilotRunner.__new__(AutopilotRunner)
        ap_dummy.mode = "FULL_AUTO"
        ap_dummy.dry_run = False
        ap_dummy.rules = rules
        ap_dummy.memory = MagicMock()
        mock_ma = MagicMock()
        ko_phase = rules.compute_round_phase(now_ts=pd.Timestamp("2026-12-04 09:00:00"), df_calendar=cal_split)
        self.assertTrue(ko_phase.must_be_solvent_now)
        rn_ko = {
            "counter_offers": [{
                "offer_id": 555, "player_id": 777, "nombre": "Crack Rival", "amount": 5_000_000,
                "verdict": "ACEPTABLE_SI_MEJORA_XI", "matching_outgoing_offer_id": 0, "matching_outgoing_amount": 0,
            }],
            "outgoing_bids": [],
            "total_locked_credit_eur": 0,
        }
        res_ko_neg = ap_dummy._execute_rival_negotiations_cleanup(
            rival_negotiations=rn_ko,
            ctx={"current_cash": 1_000_000.0, "squad_df": pd.DataFrame([{"player_id": 1}]), "date": "2026-12-04"},
            approved_plan={"all_sales": []},
            market_actions=mock_ma,
            phase_ctx=ko_phase,
            base_max_bid=15_000_000.0,
            execution_results=[],
            queued_decisions=[],
        )
        mock_ma.accept_offer.assert_not_called()
        self.assertEqual(res_ko_neg["acquired_pids"], set(), "Kickoff-day counter-offer exceeding cash MUST NOT use credit!")

        # 7. TelegramDirectorBot.poll_once explicitly ACKs processed updates on Telegram servers
        with tempfile.TemporaryDirectory() as td2:
            bot = TelegramDirectorBot(token="FAKE_TOKEN", allowed_chat_id="12345", offset_path=os.path.join(td2, "off.json"))
            bot.memory = StrategyMemoryLedger(db_path=os.path.join(td2, "tg.db"), sync_sheets=False)
            fake_get_resp = MagicMock(status_code=200)
            fake_get_resp.json.return_value = {
                "ok": True,
                "result": [{"update_id": 500, "message": {"chat": {"id": 12345}, "text": "/ayuda"}}],
            }
            fake_ack_resp = MagicMock(status_code=200)
            fake_ack_resp.json.return_value = {"ok": True, "result": []}
            with patch("src.tools.notifications.telegram_bot.requests.get", side_effect=[fake_get_resp, fake_ack_resp]) as m_get, \
                 patch.object(bot, "send_reply", return_value=True):
                n_proc = bot.poll_once(timeout_sec=1)
            self.assertEqual(n_proc, 1)
            self.assertEqual(m_get.call_count, 2, "poll_once must send explicit ACK getUpdates(offset=501)!")
            self.assertEqual(m_get.call_args_list[1].kwargs["params"]["offset"], 501)
            self.assertEqual(bot.memory.get_telegram_offset(), 501)

    def test_uncorrupted_reports_sync_and_unfinished_purge(self):
        """Bloque 1: verifies zero-noise /players/ report sync, exact minutes/sofascore/picas, and ghost future purge."""
        from src.tools.data_extraction.daily_market_tracker import sync_uncorrupted_reports_from_details
        from src.tools.data_extraction.warehouse import BiwengerWarehouse

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "wh_reports.db")
            wh = BiwengerWarehouse(db_path=db_p)
            # Seed calendar: match 5001 finished (J15), match 5999 preview (J16 future!)
            wh.upsert_table(
                "Partidos_Calendario",
                pd.DataFrame([
                    {"round_id": 4913, "jornada_num": 15, "jornada": "Jornada 15", "part": 1, "match_id": 5001, "estado_partido": "finished"},
                    {"round_id": 4914, "jornada_num": 16, "jornada": "Jornada 16", "part": 1, "match_id": 5999, "estado_partido": "preview"},
                ]),
                pk_cols=["round_id", "match_id"],
                replace_all=True,
            )
            # Seed corrupted Rendimiento_Jornadas: noisy J15 row (pts=11 instead of 8, mins=90 instead of 74) + ghost J16 row!
            wh.upsert_table(
                "Rendimiento_Jornadas",
                pd.DataFrame([
                    {
                        "round_id": 4913, "jornada_num": 15, "jornada": "Jornada 15", "part": 1, "match_id": 5001,
                        "fecha_partido": "2026-12-06 20:00:00", "player_id": 1008, "nombre": "Arda Güler",
                        "posicion": "Centrocampista", "equipo": "Real Madrid", "rival": "Celta", "condicion": "LOCAL",
                        "resultado": "2-0", "es_titular": "SÍ", "minutos_jugados": 90, "puntos_biwenger": 11,
                        "nota_sofascore": "", "picas_as": "", "propietario_en_jornada": "Dani SR", "es_mvp_partido": "SÍ",
                    },
                    {
                        "round_id": 4914, "jornada_num": 16, "jornada": "Jornada 16", "part": 1, "match_id": 5999,
                        "fecha_partido": "2026-12-13 20:00:00", "player_id": 1008, "nombre": "Arda Güler",
                        "posicion": "Centrocampista", "equipo": "Real Madrid", "rival": "Alavés", "condicion": "VISITANTE",
                        "resultado": "", "es_titular": "SÍ", "minutos_jugados": 90, "puntos_biwenger": 0,
                        "nota_sofascore": "", "picas_as": "", "propietario_en_jornada": "Dani SR", "es_mvp_partido": "NO",
                    },
                ]),
                pk_cols=["match_id", "player_id"],
                replace_all=True,
            )
            details_map = {
                1008: {
                    "id": 1008,
                    "name": "Arda Güler",
                    "reports": [
                        {
                            "home": True,
                            "match": {
                                "id": 5001, "date": 1796587200, "status": "finished",
                                "home": {"id": 1, "name": "Real Madrid", "score": 2},
                                "away": {"id": 2, "name": "Celta", "score": 0},
                                "round": {"id": 4913, "name": "Jornada 15"},
                            },
                            "events": [{"type": 4, "metadata": 74}],
                            "points": {"1": 6, "2": 10, "5": 8},
                            "rawStats": {"minutesPlayed": 74, "picas": 2, "sofascore": 7.9, "goals": 1, "assists": 0, "cleanSheet": True, "price": 20_010_000},
                        },
                        {
                            "home": False,
                            "match": {
                                "id": 5999, "date": 1800000000, "status": "preview",
                                "home": {"id": 3, "name": "Alavés", "score": None},
                                "away": {"id": 1, "name": "Real Madrid", "score": None},
                                "round": {"id": 4914, "name": "Jornada 16"},
                            },
                            "events": [],
                            "points": {"5": 0},
                            "rawStats": {"minutesPlayed": 0},
                        },
                    ],
                }
            }
            df_clean = sync_uncorrupted_reports_from_details(
                details_map=details_map,
                raw_players={"1008": {"name": "Arda Güler", "position": 3, "price": 20_010_000}},
                team_map={1: "Real Madrid", 2: "Celta", 3: "Alavés"},
                score_id=5,
                warehouse=wh,
                sync_sheets=False,
            )
            self.assertEqual(len(df_clean), 1, "Ghost future J16 row must be purged!")
            row = df_clean.iloc[0]
            self.assertEqual(int(row["match_id"]), 5001)
            self.assertEqual(int(row["puntos_biwenger"]), 8, "Uncorrupted score5 must replace noisy 11")
            self.assertEqual(int(row["puntos_picas"]), 6)
            self.assertEqual(int(row["puntos_sofascore"]), 10)
            self.assertEqual(int(row["minutos_jugados"]), 74)
            self.assertEqual(int(row["minuto_salida"]), 74)
            self.assertEqual(float(row["nota_sofascore"]), 7.9)
            self.assertEqual(row["propietario_en_jornada"], "Dani SR", "League-context metadata must be preserved!")
            self.assertEqual(row["es_mvp_partido"], "SÍ")

    def test_live_bid_count_post_endpoint_premium_guard_and_recency_auction_model(self):
        """Bloque 2: verifies Premium-only POST /api/v2/market/bids safety guard and recency decay in AuctionBidModel."""
        from unittest.mock import MagicMock, patch
        from src.tools.scheduler.pre_market_close import PreMarketCloseSniper
        from src.tools.strategy_engine.auction_model import AuctionBidModel

        # 1. Premium/Ultra + marketShowBids guard (never spend credits on basic leagues!)
        r_prem = LeagueRulesEngine.from_api_payload(
            {"id": 1, "name": "AZ Finance", "type": "premium", "settings": {"marketShowBids": True}},
            apply_env_overrides=False,
        )
        r_basic = LeagueRulesEngine.from_api_payload(
            {"id": 2, "name": "Free League", "type": "basic", "settings": {"marketShowBids": True}},
            apply_env_overrides=False,
        )
        r_off = LeagueRulesEngine.from_api_payload(
            {"id": 3, "name": "Hidden Bids", "type": "premium", "settings": {"marketShowBids": False}},
            apply_env_overrides=False,
        )
        self.assertTrue(r_prem.can_view_bid_count_free)
        self.assertFalse(r_basic.can_view_bid_count_free)
        self.assertFalse(r_off.can_view_bid_count_free)

        # 2. PreMarketCloseSniper calls POST /api/v2/market/bids ONLY for armed target_pids when Premium
        mock_auth = MagicMock()
        mock_auth.token = "tok"
        mock_auth.player_info = MagicMock(league_id=1, team_id=2)
        mock_sess = MagicMock()
        mock_auth.session = mock_sess

        mkt_resp = MagicMock(status_code=200)
        mkt_resp.json.return_value = {
            "data": {
                "status": {"balance": 10_000_000, "maximumBid": 20_000_000},
                "sales": [
                    {"player": {"id": 101}, "price": 2_000_000, "until": 1_800_000_000, "user": None},
                    {"player": {"id": 102}, "price": 3_000_000, "until": 1_800_000_000, "user": None},
                    {"player": {"id": 999}, "price": 500_000, "until": 1_800_000_000, "user": None},  # NOT armed!
                ],
            }
        }
        usr_resp = MagicMock(status_code=200)
        usr_resp.json.return_value = {"data": {"balance": 10_000_000, "players": [{"id": 50}], "offers": []}}
        mock_sess.get.side_effect = [mkt_resp, usr_resp]

        def _fake_post(url, headers=None, json=None, timeout=8):
            resp = MagicMock(status_code=200)
            pid_q = (json or {}).get("player")
            resp.json.return_value = {"status": 200, "data": 2 if pid_q == 101 else 0}
            return resp

        mock_sess.post.side_effect = _fake_post

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "sniper_live_bids.db")
            with patch.dict(os.environ, {"LIVE_BID_COUNT_ENABLED": "auto"}), \
                 patch("src.tools.scheduler.pre_market_close.requests.get") as m_cdn:
                m_cdn.return_value = MagicMock(status_code=200, json=lambda: {"data": {"players": {}}})
                sniper_prem = PreMarketCloseSniper(
                    mode="DRY_RUN", db_path=db_p, dry_run=True, session_auth=mock_auth,
                )
                sniper_prem.rules = r_prem
                snap = sniper_prem._fetch_ultra_light_live_snapshot(target_pids={101, 102})
                self.assertEqual(mock_sess.post.call_count, 2, "Must query POST /market/bids ONLY for armed target_pids (not 999)!")
                self.assertEqual(snap["comp_sales_by_pid"][101]["raw_bid_count"], 2)
                self.assertEqual(snap["comp_sales_by_pid"][102]["raw_bid_count"], 0)
                self.assertIsNone(snap["comp_sales_by_pid"][999]["raw_bid_count"])
                self.assertTrue(snap["market_has_live_bid_signal"])

                # Basic league MUST NOT call POST /market/bids at all!
                mock_sess.post.reset_mock()
                mock_sess.get.side_effect = [mkt_resp, usr_resp]
                sniper_basic = PreMarketCloseSniper(
                    mode="DRY_RUN", db_path=db_p, dry_run=True, session_auth=mock_auth,
                )
                sniper_basic.rules = r_basic
                snap_b = sniper_basic._fetch_ultra_light_live_snapshot(target_pids={101, 102})
                mock_sess.post.assert_not_called()
                self.assertFalse(snap_b["market_has_live_bid_signal"])

        # 3. Recency decay in AuctionBidModel.fit_causal() adapts to recent inflation regime
        rows_old = [
            {"fecha": "2026-08-15", "gano_subasta": "SÍ", "precio_mercado_dia": 3_000_000, "sobrepuja_pct": 1.0, "num_pujadores_subasta": 2}
            for _ in range(25)
        ]
        rows_new = [
            {"fecha": "2026-12-05", "gano_subasta": "SÍ", "precio_mercado_dia": 3_000_000, "sobrepuja_pct": 14.0, "num_pujadores_subasta": 2}
            for _ in range(15)
        ]
        am = AuctionBidModel()
        am.fit_causal(pd.DataFrame(rows_old + rows_new))
        self.assertGreater(
            am.competition_quantiles["mid"]["1_rival"]["q50"], 0.08,
            "Recency-weighted fit_causal must reflect recent +14% regime rather than August +1%!",
        )

    def test_xp_model_v2_gk_away_bonus_split_round_zeroing_and_ridge_calibrator(self):
        """Bloque 3: verifies GK away > home bonus, split-round J23 zeroing, and causal Ridge calibration."""
        import numpy as np
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine

        xp_eng = ExpectedPointsEngine(multipos_csv_path="__nonexistent__.csv")
        mkt = pd.DataFrame([
            {"player_id": 1, "nombre": "GK_Home", "equipo": "TeamA", "posicion": "Portero", "estado": "ok", "precio": 3_500_000, "comuniate_titular": 1},
            {"player_id": 2, "nombre": "GK_Away", "equipo": "TeamB", "posicion": "Portero", "estado": "ok", "precio": 3_500_000, "comuniate_titular": 1},
            {"player_id": 3, "nombre": "SplitIdle", "equipo": "TeamNoGame", "posicion": "Centrocampista", "estado": "ok", "precio": 8_000_000, "comuniate_titular": 1},
        ])
        cal = pd.DataFrame([
            {"jornada_num": 23, "part": 1, "local": "TeamA", "visitante": "TeamB", "estado_partido": "pending", "prob_local_1": 0.42, "prob_visitante_2": 0.30},
        ])
        out = xp_eng.compute_xp_table(mkt, pd.DataFrame(), cal, target_jornada_num=23).set_index("player_id")
        # 1. Away GK strictly > Home GK (matches empirical 5.22 away vs 3.68 home in scoreID=5!)
        self.assertGreater(
            float(out.loc[2, "match_multiplier"]),
            float(out.loc[1, "match_multiplier"]) + 0.08,
            "Away GK must receive positive match multiplier vs Home GK in scoreID=5!",
        )
        self.assertGreater(float(out.loc[2, "xp_best"]), float(out.loc[1, "xp_best"]))
        # 2. Team absent from split-round schedule gets 0.0 xP while preserving xp_healthy > 0
        self.assertEqual(float(out.loc[3, "xp_best"]), 0.0)
        self.assertEqual(float(out.loc[3, "p_start"]), 0.0)
        self.assertGreater(float(out.loc[3, "xp_healthy"]), 3.5)

        # 3. Ridge calibrator corrects systematic upward bias cleanly
        rng = np.random.default_rng(42)
        preds = rng.uniform(3.0, 8.0, size=120)
        actuals = 0.80 * preds + 0.30 + rng.normal(0.0, 0.5, size=120)
        slope, intercept = xp_eng.fit_causal_calibrator(preds, actuals)
        self.assertLess(slope, 0.96)
        cal_preds = slope * preds + intercept
        self.assertLess(abs(float(np.mean(cal_preds - actuals))), 0.10)

    def test_sniper_reconciliation_won_vs_outbid_and_skipped_cooldown_bid_removal(self):
        """Bloque 4: verifies Sniper EXECUTED -> WON/OUTBID reconciliation and explicit narrator facts."""
        from unittest.mock import MagicMock
        from src.tools.strategy_engine.autopilot import AutopilotRunner

        ap = AutopilotRunner.__new__(AutopilotRunner)
        ap.mode = "FULL_AUTO"
        ap.dry_run = True
        ap.use_live_delta = True
        ap.memory = MagicMock()

        raw_outcomes = [
            {"stage_id": "S1", "player_id": 100, "nombre": "Camavinga", "status": "EXECUTED", "executed_amount": 2_677_215, "live_rivals_seen": "BLIND", "execution_detail": "ok"},
            {"stage_id": "S2", "player_id": 200, "nombre": "Mariano", "status": "EXECUTED", "executed_amount": 2_994_944, "live_rivals_seen": "BLIND", "execution_detail": "ok"},
            {"stage_id": "S3", "player_id": 300, "nombre": "Robbie Ure", "status": "EXECUTED", "executed_amount": 1_454_958, "live_rivals_seen": "0", "execution_detail": "ok"},
        ]
        ctx = {
            "team_id": 9878097,
            "team_name": "Dani SR",
            "squad_df": pd.DataFrame([{"player_id": 300, "nombre": "Robbie Ure"}]),
            "league_bulletin": {
                "today_market_auctions": [
                    {"player_id": 100, "winner_id": 555, "winner_name": "Joan GM", "amount": 5_009_999, "date_iso": "2026-12-08 07:03", "hours_ago": 2.0},
                    {"player_id": 200, "winner_id": 666, "winner_name": "RusoPoderoso", "amount": 3_155_555, "date_iso": "2026-12-08 07:03", "hours_ago": 2.0},
                    {"player_id": 300, "winner_id": 9878097, "winner_name": "Dani SR", "amount": 1_454_958, "date_iso": "2026-12-08 07:03", "hours_ago": 2.0},
                ]
            },
        }
        rec = ap._reconcile_pre_close_outcomes(raw_outcomes, ctx, today_close_iso="2026-12-08")
        by_nm = {r["nombre"]: r for r in rec}
        self.assertEqual(by_nm["Camavinga"]["status"], "OUTBID")
        self.assertEqual(by_nm["Camavinga"]["winner_name"], "Joan GM")
        self.assertEqual(by_nm["Camavinga"]["winning_amount"], 5_009_999)
        self.assertEqual(by_nm["Mariano"]["status"], "OUTBID")
        self.assertEqual(by_nm["Mariano"]["winner_name"], "RusoPoderoso")
        self.assertEqual(by_nm["Robbie Ure"]["status"], "WON")

    def test_points_first_formation_flexible_xi_floor_clause_groups_and_pre_lock_deferral(self):
        """Bloque 5: verifies formation-flexible xi_floor, mature chaser points boost, Group D block vs Group B allow."""
        from src.tools.strategy_engine.portfolio_optimizer import compute_formation_flexible_xi_floor
        from src.tools.strategy_engine.posture_controller import StandingsPostureController
        from src.tools.strategy_engine.clause_sniper import ClauseSniper

        # 1. Formation-flexible XI floor: 4-3-3 with strong MFs (5.5..7.5) and weak DF/FW fillers (2.2..2.5)
        slots_433 = (
            [{"linea": "GK", "xp": 4.0}]
            + [{"linea": "DF", "xp": v} for v in (4.5, 4.2, 2.8, 2.5)]
            + [{"linea": "MF", "xp": v} for v in (7.5, 5.5, 5.5)]
            + [{"linea": "FW", "xp": v} for v in (5.6, 4.9, 2.2)]
        )
        floors = compute_formation_flexible_xi_floor(slots_433)
        self.assertAlmostEqual(floors["MF"], 2.2, places=2, msg="Adding an MF allows 4-4-2 benching 2.2 FW (or 3-4-3 benching 2.5 DF)!")
        self.assertAlmostEqual(floors["DF"], 2.2, places=2)
        self.assertAlmostEqual(floors["FW"], 2.2, places=2)
        self.assertAlmostEqual(floors["GK"], 4.0, places=2)

        # 2. Mature-market ASYMMETRIC_CHASER boosts points_weight_mult (> 1.15)
        pc = StandingsPostureController()
        mods_j15 = pc.compute_modifiers(
            my_rank=12, total_managers=15, my_points=619, leader_points=864,
            second_points=815, podium_points=739, rounds_settled=15,
            my_net_worth=77_300_000, leader_net_worth=109_400_000,
        )
        self.assertEqual(mods_j15.posture, "ASYMMETRIC_CHASER")
        self.assertGreater(mods_j15.points_weight_mult, 1.20)
        self.assertLessEqual(mods_j15.speculation_weight_mult, 1.05)

        # 3. ClauseSniper blocks Group D trap (Suazo 6.84M @ 2.0x, <5.0/J) while allowing Group B Top-60 MF (Kang-in Lee 12.29M @ 1.75x, 5.9/J)
        rules = LeagueRulesEngine.load()
        sniper = ClauseSniper(policy="VALUE_COMPOUND_VORP", rules=rules, league_ratio_cap=2.25)
        mkt = pd.DataFrame([
            {"player_id": 801, "nombre": "SuazoTrap", "equipo": "Sevilla", "propietario_liga": "RivalA", "precio": 3_420_000, "subida_24h": 40_000, "clausula_actual": 6_840_000, "media_puntos": "4.8"},
            {"player_id": 802, "nombre": "KangInElite", "equipo": "Mallorca", "propietario_liga": "RivalB", "precio": 7_020_000, "subida_24h": -20_000, "clausula_actual": 12_290_000, "media_puntos": "5.9"},
        ])
        xp_tbl = pd.DataFrame([
            {"player_id": 801, "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": 4.6, "xp_healthy": 4.6, "p_start": 0.90, "is_available": True},
            {"player_id": 802, "best_line": "MF", "natural_pos": "MF", "valid_lines": "MF", "xp_best": 5.9, "xp_healthy": 5.9, "p_start": 0.90, "is_available": True},
        ])
        targets = sniper.scan_offensive_targets(
            df_market_today=mkt,
            xp_table=xp_tbl,
            efr_map={801: 90_000.0, 802: -30_000.0},
            my_manager_name="Dani SR",
            my_current_xi_floor_by_pos=floors,
            max_budget=15_500_000.0,
            idle_cash_eur=15_500_000.0,
            clauses_open=True,
            remaining_rounds=23,
            points_weight_mult=mods_j15.points_weight_mult,
        )
        t_ids = [t["player_id"] for t in targets]
        self.assertNotIn(801, t_ids, "Group D non-elite 2.0x mid-tier trap (>5M€, <5.0/J) must be blocked!")
        self.assertIn(802, t_ids, "Group B Top-60 MF at 1.75x with 15.5M idle cash and flexible floor must be selected!")

    # =========================================================================
    # Production Hardening Regression Suite (Bugs #1-#15)
    # =========================================================================

    def test_hardening_pre_kickoff_solvency_and_final_lineup_guard(self):
        """Bug #1: PRE_KICKOFF_SOLVENCY routes all debt sales through solvency_sales; FINAL_LINEUP_GUARD keeps 100% owned squad."""
        rules = LeagueRulesEngine.load()
        opt = PortfolioOptimizer(rules=rules)
        squad_rows = []
        xp_rows = []
        pos_specs = [("GK", 1), ("DF", 4), ("MF", 4), ("FW", 2), ("MF", 1)]  # 12 players (12th is bench flip)
        pid_c = 100
        for pos, cnt in pos_specs:
            for i in range(cnt):
                pid_c += 1
                is_bench = (pid_c == 112)
                squad_rows.append({
                    "player_id": pid_c,
                    "nombre": f"Jug_{pid_c}",
                    "posicion": {"GK": "Portero", "DF": "Defensa", "MF": "Centrocampista", "FW": "Delantero"}[pos],
                    "equipo": "Real Sociedad",
                    "propietario_liga": "Dani SR",
                    "precio": 3_500_000 if is_bench else 5_000_000,
                    "subida_24h": -60_000 if is_bench else 10_000,
                    "estado": "ok",
                    "clausula_actual": 7_000_000,
                })
                xp_rows.append({
                    "player_id": pid_c, "nombre": f"Jug_{pid_c}", "best_line": pos, "natural_pos": pos,
                    "valid_lines": pos, "xp_best": 1.2 if is_bench else 5.2, "xp_healthy": 1.2 if is_bench else 5.2,
                    f"xp_{pos}": 1.2 if is_bench else 5.2, "p_start": 0.40 if is_bench else 0.90, "is_available": True,
                })
        sq_df = pd.DataFrame(squad_rows)
        xp_df = pd.DataFrame(xp_rows)
        offers = {112: 3_500_000.0}
        efr_map = {r["player_id"]: (-120_000.0 if r["player_id"] == 112 else 20_000.0) for r in squad_rows}

        # 1. PRE_KICKOFF_SOLVENCY (`allow_routine_sales=False`, `allow_solvency_sales=True`) with -3M cash
        plan_solv = opt.generate_daily_plan(
            current_date="2026-12-11", my_manager_name="Dani SR", current_cash=-3_000_000.0,
            squad_df=sq_df, df_market_all=sq_df, market_listings_df=pd.DataFrame(),
            xp_table=xp_df, efr_map=efr_map, active_offers_map=offers,
            is_kickoff_day=True, days_to_kickoff=0,
            allow_routine_sales=False, allow_solvency_sales=True,
        )
        self.assertEqual(len(plan_solv["routine_sales"]), 0, "PRE_KICKOFF_SOLVENCY must NOT hide debt sales in routine_sales!")
        self.assertTrue(
            any(int(s["player_id"]) == 112 for s in plan_solv["solvency_sales"]),
            "Bench offer MUST be emitted in solvency_sales so PRE_KICKOFF_SOLVENCY clears debt!",
        )
        post_solv_cash = plan_solv["starting_cash"] + sum(float(s["sale_price"]) for s in plan_solv["solvency_sales"])
        self.assertGreaterEqual(post_solv_cash, 0.0)

        # 2. FINAL_LINEUP_GUARD (`allow_routine_sales=False`, `allow_solvency_sales=False`): keeps full squad for XI
        plan_lu = opt.generate_daily_plan(
            current_date="2026-12-11", my_manager_name="Dani SR", current_cash=-3_000_000.0,
            squad_df=sq_df, df_market_all=sq_df, market_listings_df=pd.DataFrame(),
            xp_table=xp_df, efr_map=efr_map, active_offers_map={101: 5_000_000.0, 112: 3_500_000.0},
            is_kickoff_day=True, days_to_kickoff=0,
            allow_routine_sales=False, allow_solvency_sales=False,
        )
        self.assertEqual(len(plan_lu["all_sales"]), 0)
        self.assertEqual(len(plan_lu["lineup"]["player_ids"]), 11)

    def test_hardening_sniper_ci_hydration_late_abort_veto_budget_and_user_fail(self):
        """Bugs #2, #5, #11, #15: CI /league hydration, late MISSED_CLOSE_WINDOW abort, /vetar at 06:57, /user HTTP fail, committed_bids."""
        import tempfile
        from unittest.mock import MagicMock, patch
        from src.tools.scheduler.pre_market_close import PreMarketCloseSniper

        with tempfile.TemporaryDirectory() as tmp:
            # A) Clean CI runner without live_league_settings.json -> hydrates /league/{id} -> Premium can_view_bid_count_free=True
            mem_a = StrategyMemoryLedger(db_path=os.path.join(tmp, "a.db"), sync_sheets=False)
            sniper_a = PreMarketCloseSniper(mode="DRY_RUN", memory_ledger=mem_a)
            sniper_a.rules = LeagueRulesEngine()  # default basic, league_id=0
            fake_sess = MagicMock()
            r_lg = MagicMock(status_code=200)
            r_lg.json.return_value = {"data": {"id": 1643248, "name": "AZ Finance", "type": "premium", "scoreID": 5, "settings": {"marketShowBids": True}}}
            fake_sess.get.return_value = r_lg
            with patch("src.tools.scheduler.pre_market_close.os.path.exists", return_value=False), \
                 patch.object(LeagueRulesEngine, "save_cache"):
                sniper_a._hydrate_live_league_rules(fake_sess, {"Authorization": "Bearer x"}, 1643248)
            self.assertTrue(sniper_a.rules.can_view_bid_count_free)
            self.assertEqual(sniper_a.rules.league_type, "premium")

            # B) Arriving 3 min past 07:00 (until_ts + 180) must NOT silently return NO_ARMED_BIDS -> MUST critical_abort!
            mem_b = StrategyMemoryLedger(db_path=os.path.join(tmp, "b.db"), sync_sheets=False)
            close_ts = 1_800_000_000
            mem_b.stage_pre_close_bids(
                [{"player_id": 501, "nombre": "Gorrotxategi", "until_ts": close_ts, "priority_rank": 1, "bid_0_rivals": 1_000_000, "bid_blind": 1_100_000}],
                close_date="2026-12-10",
            )
            sniper_b = PreMarketCloseSniper(
                mode="FULL_AUTO", dry_run=False, memory_ledger=mem_b,
                clock_fn=lambda: float(close_ts + 200),  # > 120s past close!
            )
            with patch("src.tools.scheduler.pre_market_close.NotificationHub.dispatch_pre_close_report", return_value={"sent": True}) as m_nt:
                res_b = sniper_b.execute(close_date="2026-12-10", notify=True)
            self.assertTrue(res_b.get("critical_abort"), "Late arrival (>2m past 07:00) MUST trigger critical_abort, NOT NO_ARMED_BIDS!")
            self.assertIn("MISSED_CLOSE_WINDOW", str(res_b.get("reason")))
            m_nt.assert_called_once()

            # C) /vetar cancels armed cartridge by name at 06:57 + committed_bids_eur deducted + BLOCKED_UNVERIFIED = ERROR
            mem_c = StrategyMemoryLedger(db_path=os.path.join(tmp, "c.db"), sync_sheets=False)
            mem_c.add_user_directive("blacklist_buy", "Jugador Vetado", source="TELEGRAM")
            mem_c.stage_pre_close_bids(
                [
                    {
                        "player_id": 601, "nombre": "Jugador Vetado", "until_ts": close_ts, "priority_rank": 1,
                        "bid_0_rivals": 1_000_000, "bid_blind": 1_000_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 0, "reserve_buf": 0},
                    },
                    {
                        "player_id": 602, "nombre": "Jugador Carisimo", "until_ts": close_ts, "priority_rank": 2,
                        "bid_0_rivals": 4_000_000, "bid_blind": 4_000_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 0, "reserve_buf": 0},
                    },
                    {
                        "player_id": 603, "nombre": "Jugador Bloqueado", "until_ts": close_ts, "priority_rank": 3,
                        "bid_0_rivals": 1_000_000, "bid_blind": 1_000_000,
                        "context": {"is_kickoff_day_at_settlement": False, "safe_debt_cap": 0, "reserve_buf": 0},
                    },
                ],
                close_date="2026-12-10",
            )
            fake_act = MagicMock()
            fake_act.place_bid.return_value = {"status": "BLOCKED_UNVERIFIED", "detail": "no token"}
            sniper_c = PreMarketCloseSniper(
                mode="FULL_AUTO", dry_run=False, memory_ledger=mem_c,
                market_actions=fake_act,
                until_fetcher=lambda: close_ts,
                clock_fn=lambda: float(close_ts - 180),
                live_fetcher=lambda: {
                    "league_id": 1643248, "user_id": 9878097,
                    "balance": 5_000_000.0, "available_max_bid": 5_000_000.0, "committed_bids_eur": 2_000_000,
                    "owned_pids": {1, 2, 3}, "squad_size": 3, "own_comp_bid_pids": set(),
                    "comp_sales_by_pid": {
                        601: {"player_id": 601, "ask_price": 900_000, "until_ts": close_ts, "raw_bid_count": 0},
                        602: {"player_id": 602, "ask_price": 3_900_000, "until_ts": close_ts, "raw_bid_count": 0},
                        603: {"player_id": 603, "ask_price": 900_000, "until_ts": close_ts, "raw_bid_count": 0},
                    },
                    "market_close_ts": close_ts, "market_has_live_bid_signal": True, "cdn_status_by_pid": {}, "elapsed_sec": 0.5,
                },
            )
            res_c = sniper_c.execute(close_date="2026-12-10", skip_sleep=True, notify=False)
            out_by_pid = {int(o["player_id"]): o for o in res_c["outcomes"]}
            self.assertEqual(out_by_pid[601]["status"], "CANCELLED_BY_USER", "/vetar MUST cancel cartridge by name at 06:57!")
            self.assertEqual(out_by_pid[602]["status"], "ABORTED_BUDGET", "5M balance - 2M committed = 3M safe budget < 4M bid!")
            self.assertEqual(out_by_pid[603]["status"], "ERROR", "BLOCKED_UNVERIFIED must be recorded as ERROR, not EXECUTED!")

            # D) GET /api/v2/user HTTP 500 must raise RuntimeError (never proceed with squad_size=0)
            sniper_d = PreMarketCloseSniper(mode="DRY_RUN", memory_ledger=mem_a)
            mock_auth = MagicMock()
            mock_auth.token = "tok"
            mock_auth.player_info = MagicMock(league_id=1643248, team_id=9878097)
            r_m_ok = MagicMock(status_code=200)
            r_m_ok.json.return_value = {"data": {"sales": [], "status": {"balance": 5_000_000, "maximumBid": 5_000_000}}}
            r_u_err = MagicMock(status_code=500, text="server error")
            mock_auth.session.get.side_effect = [r_m_ok, r_u_err]
            sniper_d.session_auth = mock_auth
            sniper_d.rules = LeagueRulesEngine(league_id=1643248)
            with patch("src.tools.scheduler.pre_market_close.os.path.exists", return_value=True):
                with self.assertRaises(RuntimeError):
                    sniper_d._fetch_ultra_light_live_snapshot()

    def test_hardening_raise_clause_endpoint_and_live_owners_overlay(self):
        """Bugs #3 & #8: raise_clause hits PUT /owners/player/{id}/clause with cumulative invested; overlay_live_status applies /owners/league/clause."""
        from unittest.mock import MagicMock
        from src.tools.biwenger_actions.market_actions import BiwengerMarketActions
        from src.tools.data_extraction.fast_delta_refresh import FastDeltaRefresh

        fake_sess = MagicMock()
        r_ok = MagicMock(status_code=200, headers={"x-rate-limit-remaining": "50"})
        r_ok.json.return_value = {"data": {"ok": True}}
        fake_sess.request.return_value = r_ok
        act = BiwengerMarketActions(session=fake_sess, league_id=1643248, user_id=9878097, dry_run=False)

        # Cumulative amount = current_invested (1M) + increment (500k) = 1.5M
        res = act.raise_clause(player_id=101, increment_eur=500_000, current_invested_eur=1_000_000)
        self.assertEqual(res["status"], "OK")
        args, kwargs = fake_sess.request.call_args
        self.assertEqual(args[0], "PUT")
        self.assertEqual(args[1], "https://biwenger.as.com/api/v2/owners/player/101/clause")
        self.assertEqual(kwargs["json"], {"amount": 1_500_000})

        # Non-increasing increment must be blocked before calling API
        res_bad = act.raise_clause(player_id=101, increment_eur=0, current_invested_eur=1_000_000)
        self.assertEqual(res_bad["status"], "BLOCKED_NON_INCREASING_CLAUSE")

        # Live league owners overlay updates rival owner/clause WITHOUT wiping newly-bought (<5d) rivals omitted from /owners/league/clause
        df_mkt = pd.DataFrame([
            {"player_id": 10, "nombre": "Mio", "propietario_liga": "Dani SR", "precio": 5_000_000, "clausula_actual": 8_000_000, "precio_compra": 4_000_000},
            {"player_id": 20, "nombre": "RivalShielded", "propietario_liga": "RivalOld", "precio": 6_000_000, "clausula_actual": 9_000_000, "precio_compra": 5_000_000},
            {"player_id": 30, "nombre": "RivalNewLocked5d", "propietario_liga": "Joan GM", "precio": 3_000_000, "clausula_actual": 5_000_000, "precio_compra": 3_000_000},
        ])
        delta = {
            "is_live": True,
            "team_name": "Dani SR",
            "live_player_status": {},
            "owned_players_meta": {"10": {"purchase_price": 4_000_000, "acquired_date": "2026-10-01", "clause": 8_000_000, "invested": 0}},
            "live_league_owners_complete": True,
            "live_league_owners": {
                "10": {"owner_id": 9878097, "owner_name": "Dani SR", "clause": 8_000_000, "purchase_price": 4_000_000, "acquired_ts": 1_700_000_000, "clause_locked": False},
                "20": {"owner_id": 555, "owner_name": "RivalNew", "clause": 14_500_000, "purchase_price": 7_250_000, "acquired_ts": 1_796_700_000, "clause_locked": True},
            },
        }
        out_df = FastDeltaRefresh.overlay_live_status_on_market_df(df_mkt, delta).set_index("player_id")
        self.assertEqual(out_df.loc[10, "propietario_liga"], "Dani SR")
        self.assertEqual(out_df.loc[20, "propietario_liga"], "RivalNew")
        self.assertEqual(int(out_df.loc[20, "clausula_actual"]), 14_500_000)
        self.assertEqual(out_df.loc[30, "propietario_liga"], "Joan GM", "Newly bought (<5d locked) rival omitted from /owners/league/clause MUST keep ownership!")

    def test_hardening_friday_settlement_post_round_deferral_and_bonus_dedup(self):
        """Bugs #6, #10, #13: Fri->Sat 06:57 settlement isn't kickoff day; POST_ROUND_SETTLEMENT defers Computer bids; /board roundFinished prevents bonus double-count."""
        rules = LeagueRulesEngine.load()
        opt = PortfolioOptimizer(rules=rules)
        # J16 starts Fri Dec 11 21:00 and has Sat Dec 12 14:00; J17 starts Fri Dec 18 21:00
        cal = pd.DataFrame([
            {"jornada_num": 16, "part_int": 1, "fecha_hora": "2026-12-11 20:00:00", "estado_partido": "pending", "round_id": 160},
            {"jornada_num": 16, "part_int": 1, "fecha_hora": "2026-12-12 13:00:00", "estado_partido": "pending", "round_id": 160},
            {"jornada_num": 17, "part_int": 1, "fecha_hora": "2026-12-18 20:00:00", "estado_partido": "pending", "round_id": 170},
        ])
        # Staged Friday morning Dec 11 08:30 -> settles Saturday Dec 12 07:00 Madrid (= 06:00 UTC)
        settle_sat_unix = int(pd.Timestamp("2026-12-12 06:00:00", tz="UTC").timestamp())
        ph_fri = rules.resolve_round_phase(cal, now_ts=pd.Timestamp("2026-12-11 08:30:00"))
        sq = pd.DataFrame([
            {"player_id": 1, "nombre": "GK1", "posicion": "Portero", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 3_000_000, "subida_24h": 0, "estado": "ok"},
            {"player_id": 2, "nombre": "DF1", "posicion": "Defensa", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 3_000_000, "subida_24h": 0, "estado": "ok"},
            {"player_id": 3, "nombre": "MF1", "posicion": "Centrocampista", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 4_000_000, "subida_24h": 0, "estado": "ok"},
        ])
        mkt = pd.concat([
            sq,
            pd.DataFrame([{"player_id": 99, "nombre": "TargetSat", "posicion": "Delantero", "equipo": "E2", "propietario_liga": "Mercado", "precio": 2_000_000, "subida_24h": 90_000, "estado": "ok"}]),
        ], ignore_index=True)
        listings = pd.DataFrame([{"player_id": 99, "jugador": "TargetSat", "seller_name": "Mercado", "precio_mercado_dia": 2_000_000, "ask_price": 2_000_000, "until_ts": settle_sat_unix}])
        xp_t = pd.DataFrame([
            {"player_id": 1, "nombre": "GK1", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.0, "xp_healthy": 4.0, "xp_GK": 4.0, "p_start": 0.9, "is_available": True},
            {"player_id": 2, "nombre": "DF1", "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": 4.0, "xp_healthy": 4.0, "xp_DF": 4.0, "p_start": 0.9, "is_available": True},
            {"player_id": 3, "nombre": "MF1", "best_line": "MF", "natural_pos": "MF", "valid_lines": "MF", "xp_best": 4.0, "xp_healthy": 4.0, "xp_MF": 4.0, "p_start": 0.9, "is_available": True},
            {"player_id": 99, "nombre": "TargetSat", "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": 6.5, "xp_healthy": 6.5, "xp_FW": 6.5, "p_start": 0.9, "is_available": True},
        ])
        plan = opt.generate_daily_plan(
            current_date="2026-12-11", my_manager_name="Dani SR", current_cash=4_000_000.0,
            squad_df=sq, df_market_all=mkt, market_listings_df=listings, xp_table=xp_t,
            efr_map={1: 0, 2: 0, 3: 0, 99: 220_000}, phase_ctx=ph_fri, df_calendar=cal,
            compute_pre_close_ladders=True, pending_round_bonus_eur=1_500_000.0,
            pending_bonus_expected_payout_ts="2026-12-15 17:00:00",
        )
        sctx = plan["settlement_context"]
        self.assertFalse(sctx["is_kickoff_day_at_settlement"], "Sat 07:00 settles AFTER Fri 21:00 J16 kickoff -> must NOT be kickoff day!")
        self.assertEqual(sctx["days_settlement_to_kickoff"], 6)
        self.assertGreater(sctx["safe_debt_cap"], 0)
        self.assertEqual(sctx["pending_round_bonus_eur"], 1_500_000)

    def test_hardening_dispatcher_dry_run_failed_aprobar_split_j23_and_redundant_post_round(self):
        """Bugs #6, #12, #14: DRY_RUN doesn't write Eventos_Jornada; failed APROBAR -> FAILED_EXECUTION; split J23 keyed by date; redundant POST_ROUND skipped."""
        import tempfile, sqlite3
        from unittest.mock import MagicMock, patch
        from src.tools.scheduler.dynamic_dispatcher import DynamicRoundDispatcher

        with tempfile.TemporaryDirectory() as tmp:
            dbp = os.path.join(tmp, "disp.db")
            mem = StrategyMemoryLedger(db_path=dbp, sync_sheets=False)
            # Split J23 vs normal J16 event keys
            cal_split = pd.DataFrame([
                {"jornada_num": 16, "fecha_hora": "2026-12-11 21:00:00"},
                {"jornada_num": 16, "fecha_hora": "2026-12-14 21:00:00"},
                {"jornada_num": 23, "fecha_hora": "2026-12-02 21:00:00"},
                {"jornada_num": 23, "fecha_hora": "2027-02-06 21:00:00"},
            ])
            self.assertEqual(
                DynamicRoundDispatcher._build_round_event_key(cal_split, 16, "PRE_CLAUSE_LOCK", pd.Timestamp("2026-12-11 21:00:00")),
                "J16_PRE_CLAUSE_LOCK",
            )
            self.assertEqual(
                DynamicRoundDispatcher._build_round_event_key(cal_split, 23, "PRE_CLAUSE_LOCK", pd.Timestamp("2026-12-02 21:00:00")),
                "J23_20261202_PRE_CLAUSE_LOCK",
            )
            self.assertEqual(
                DynamicRoundDispatcher._build_round_event_key(cal_split, 23, "PRE_CLAUSE_LOCK", pd.Timestamp("2027-02-06 21:00:00")),
                "J23_20270206_PRE_CLAUSE_LOCK",
            )

            # Failed Sheets APROBAR breaks retry loop -> FAILED_EXECUTION + ❌ subject
            did = mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE", player_id=777, nombre="FailTarget",
                amount_eur=5_000_000, market_price_eur=3_000_000, counterparty="RivalX",
            )
            mem.resolve_pending_decision(did, "APROBAR")
            disp = DynamicRoundDispatcher(db_path=dbp)
            disp.memory = mem
            with patch("src.tools.notifications.telegram_bot.TelegramDirectorBot._cmd_aprobar", return_value="❌ Error HTTP 400"), \
                 patch("src.tools.notifications.notifier.NotificationHub.send_email") as m_em, \
                 patch("src.tools.notifications.notifier.NotificationHub.send_telegram"):
                res_app = disp.process_human_approvals(notify=True)
            self.assertEqual(res_app[0]["status"], "FAILED_EXECUTION")
            self.assertEqual(mem.get_decision_by_id(did)["status"], "FAILED_EXECUTION")
            self.assertIn("❌", m_em.call_args.kwargs["subject"])

            # Redundant POST_ROUND_SETTLEMENT skipped when MORNING_FULL ran AFTER payout
            with sqlite3.connect(dbp) as conn:
                conn.execute("CREATE TABLE Primas_Jornadas (Jornada TEXT, Manager TEXT, Puntos REAL, Fecha TEXT)")
                conn.execute("INSERT INTO Primas_Jornadas VALUES ('Jornada 15', 'Dani SR', 45, '2026-12-08 17:00:00')")
                conn.execute("CREATE TABLE Partidos_Calendario (jornada TEXT, jornada_num INT, part INT, fecha_hora TEXT, estado_partido TEXT, estado_jornada TEXT)")
                conn.execute("INSERT INTO Partidos_Calendario VALUES ('Jornada 16', 16, 1, '2026-12-11 20:00:00', 'pending', 'pending')")
                conn.commit()
            mem.mark_round_event_fired("2026-12-09_MORNING_FULL", 16, "MORNING_FULL", "OK", "Done")
            # Override executed_at to 2026-12-09 08:15 (strictly after 2026-12-08 17:00 payout)
            with sqlite3.connect(dbp) as conn:
                conn.execute("UPDATE Eventos_Jornada SET executed_at='2026-12-09 08:15:00' WHERE event_key='2026-12-09_MORNING_FULL'")
                conn.commit()
            res_skip = disp.check_and_dispatch(
                now_ts=pd.Timestamp("2026-12-09 10:15:00"), mode="DRY_RUN", notify=False, drain_telegram=False,
            )
            self.assertFalse(res_skip["triggered"], "Redundant POST_ROUND_SETTLEMENT must be skipped after MORNING_FULL!")

            # DRY_RUN force_phase must NOT write Eventos_Jornada
            with patch.object(disp, "_ensure_full_warehouse_ready"), \
                 patch("src.tools.strategy_engine.autopilot.AutopilotRunner") as m_ap:
                m_ap.return_value.dry_run = True
                m_ap.return_value.execute_cycle.return_value = {"projected_cash": 10_000_000, "plan": {"lineup": {"formation": "4-4-2"}}}
                disp.check_and_dispatch(
                    now_ts=pd.Timestamp("2026-12-09 20:30:00"), mode="DRY_RUN",
                    notify=False, drain_telegram=False, force_phase="PRE_CLAUSE_LOCK",
                )
            self.assertFalse(mem.has_round_event_fired("J16_PRE_CLAUSE_LOCK"), "DRY_RUN must NEVER mark Eventos_Jornada fired!")

    def test_hardening_telegram_bot_safety_and_llm_supervisor_ttl_reset(self):
        """Bugs #7 & #15: Telegram ignores casual rival mentions & respects DRY_RUN; DEFENSIVE_SHIELD guarded; LLMSupervisor TTL + resolved shock reset."""
        import tempfile
        from unittest.mock import MagicMock, patch
        from src.tools.notifications.telegram_bot import TelegramDirectorBot
        from src.tools.strategy_engine.llm_supervisor import LLMStrategicSupervisor

        with tempfile.TemporaryDirectory() as tmp:
            bot = TelegramDirectorBot(token="dummy", allowed_chat_id="123")
            with patch.object(bot, "_handle_squad_shock_recovery") as m_shock, \
                 patch.object(bot, "_handle_natural_conversation", return_value="Respuesta natural"):
                out_casual = bot.handle_message_text("Ojo que han clausulado a Mbappé hoy")
            m_shock.assert_not_called()
            self.assertEqual(out_casual, "Respuesta natural")

            # DEFENSIVE_SHIELD in /aprobar checks clauses_open & passes current_invested_eur
            mem_s = StrategyMemoryLedger(db_path=os.path.join(tmp, "s.db"), sync_sheets=False)
            did_sh = mem_s.queue_pending_decision(
                action_type="DEFENSIVE_SHIELD", player_id=202, nombre="Pedri",
                amount_eur=500_000, market_price_eur=14_000_000,
            )
            bot.memory = mem_s
            bot.delta_refresher = MagicMock()
            bot.delta_refresher.session_auth = MagicMock(session=MagicMock())
            bot.delta_refresher.fetch.return_value = {
                "is_live": True, "league_id": 1643248, "team_id": 9878097, "balance": 2_000_000.0,
                "owned_players_meta": {"202": {"invested": 1_000_000}},
            }
            closed_phase = MagicMock(clauses_open=False, phase_name="CLAUSES_FROZEN_PRE_KICKOFF", must_be_solvent_now=False)
            with patch.object(bot, "_resolve_live_phase", return_value=closed_phase), \
                 patch.dict(os.environ, {"DRY_RUN": "false", "AUTOPILOT_MODE": "SEMI_AUTO"}):
                msg_closed = bot._cmd_aprobar(did_sh)
            self.assertIn("cerrada", msg_closed.lower())
            self.assertEqual(mem_s.get_decision_by_id(did_sh)["status"], "EXPIRED")

            # LLMStrategicSupervisor resets overrides when injury shock resolves or >48h fallback TTL expires
            mem_sup = StrategyMemoryLedger(db_path=os.path.join(tmp, "sup.db"), sync_sheets=False)
            LLMStrategicSupervisor.save_persisted_state(
                {
                    "last_review_date": "2026-12-01",
                    "last_trigger": "KEY_INJURY_SHOCK(1)",
                    "last_rounds_settled": 15,
                    "last_injured_core_ids": [999],
                    "overrides": {"posture_override": "ASYMMETRIC_CHASER", "bid_aggression_delta": 0.12},
                },
                memory_ledger=mem_sup,
            )
            sup_offline = LLMStrategicSupervisor(llm_client=None)
            res_resolved = sup_offline.evaluate_or_reuse(
                current_date="2026-12-02",
                standings_snapshot={"rounds_settled": 15},
                posture_modifiers={"posture": "TACTICAL_PRESS"},
                scarcity_summary={"free_ge_5m": 8},
                squad_injuries_core=[],  # Injury 999 recovered!
                memory_ledger=mem_sup,
            )
            self.assertEqual(res_resolved["overrides"]["posture_override"], "AUTO")
            self.assertEqual(res_resolved["overrides"]["bid_aggression_delta"], 0.0)
            self.assertIn("RESET", res_resolved["trigger"])

            # >48h TTL expiration during LLM outage resets stale overrides
            LLMStrategicSupervisor.save_persisted_state(
                {
                    "last_review_date": "2026-12-01",
                    "last_trigger": "POST_ROUND_SETTLEMENT",
                    "last_rounds_settled": 15,
                    "last_injured_core_ids": [],
                    "overrides": {"posture_override": "PROTECT_LEAD", "overbid_cap_delta": -0.08},
                },
                memory_ledger=mem_sup,
            )
            res_ttl = sup_offline.evaluate_or_reuse(
                current_date="2026-12-06",  # 5 days later (> 2d TTL), triggers PERIODIC_5D_REVIEW with llm_client=None
                standings_snapshot={"rounds_settled": 15},
                posture_modifiers={"posture": "TACTICAL_PRESS"},
                scarcity_summary={"free_ge_5m": 8},
                squad_injuries_core=[],
                memory_ledger=mem_sup,
            )
            self.assertEqual(res_ttl["overrides"]["posture_override"], "AUTO")
            self.assertEqual(res_ttl["overrides"]["overbid_cap_delta"], 0.0)

    def test_post_clause_recomputes_and_syncs_new_lineup_in_biwenger_and_email(self):
        """Regression test for live 2026-12-09 Bartra clausulazo: newly acquired player MUST enter XI + set_lineup even in PRE_CLAUSE_LOCK."""
        import tempfile
        from unittest.mock import MagicMock, patch
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.notifications.notifier import NotificationHub

        sq_rows = [{"player_id": 101, "nombre": "GK1", "posicion": "Portero", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 3_000_000, "subida_24h": 0, "estado": "ok"}]
        xp_rows = [{"player_id": 101, "nombre": "GK1", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.0, "xp_healthy": 4.0, "xp_GK": 4.0, "p_start": 0.9, "is_available": True}]
        for idx in range(4):
            pid = 102 + idx
            x_v = 1.3 if pid == 105 else 4.5
            sq_rows.append({"player_id": pid, "nombre": f"DF_{pid}", "posicion": "Defensa", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 1_000_000, "subida_24h": 0, "estado": "ok"})
            xp_rows.append({"player_id": pid, "nombre": f"DF_{pid}", "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": x_v, "xp_healthy": x_v, "xp_DF": x_v, "p_start": 0.9, "is_available": True})
        for idx in range(3):
            pid = 106 + idx
            sq_rows.append({"player_id": pid, "nombre": f"MF_{pid}", "posicion": "Centrocampista", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 3_000_000, "subida_24h": 0, "estado": "ok"})
            xp_rows.append({"player_id": pid, "nombre": f"MF_{pid}", "best_line": "MF", "natural_pos": "MF", "valid_lines": "MF", "xp_best": 5.5, "xp_healthy": 5.5, "xp_MF": 5.5, "p_start": 0.9, "is_available": True})
        for idx in range(3):
            pid = 109 + idx
            sq_rows.append({"player_id": pid, "nombre": f"FW_{pid}", "posicion": "Delantero", "equipo": "E1", "propietario_liga": "Dani SR", "precio": 3_000_000, "subida_24h": 0, "estado": "ok"})
            xp_rows.append({"player_id": pid, "nombre": f"FW_{pid}", "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": 4.5, "xp_healthy": 4.5, "xp_FW": 4.5, "p_start": 0.9, "is_available": True})

        sq_df = pd.DataFrame(sq_rows)
        bartra_row = {"player_id": 1125, "nombre": "Bartra", "posicion": "Defensa", "equipo": "Betis", "propietario_liga": "Birra München", "precio": 5_540_000, "subida_24h": 10_000, "estado": "ok", "clausula_actual": 12_055_898}
        mkt_df = pd.concat([sq_df, pd.DataFrame([bartra_row])], ignore_index=True)
        xp_df = pd.DataFrame(xp_rows + [{"player_id": 1125, "nombre": "Bartra", "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": 6.7, "xp_healthy": 6.7, "xp_DF": 6.7, "p_start": 0.9, "is_available": True}])

        cal_df = pd.DataFrame([{"jornada_num": 16, "part_int": 1, "fecha_hora": "2026-12-11 21:00:00", "estado_partido": "pending", "round_id": 160}])
        phase_pre_lock = LeagueRulesEngine.load().resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-09 20:58:00"))

        with tempfile.TemporaryDirectory() as tmp:
            dbp = os.path.join(tmp, "clause_xi.db")
            ap = AutopilotRunner(mode="FULL_AUTO", db_path=dbp, dry_run=False, today_date="2026-12-09", trigger_phase="PRE_CLAUSE_LOCK", use_live_delta=False)
            ap.memory = StrategyMemoryLedger(db_path=dbp, sync_sheets=False)
            ap.view = MagicMock()
            ap.view.df_calendar = cal_df
            ap.view.get_past_match_reports.return_value = pd.DataFrame()
            ap.view.get_calendar_causal.return_value = cal_df
            ap.view.get_comuniate_for_round.return_value = pd.DataFrame()
            ap.view.get_past_bids.return_value = pd.DataFrame()
            ap.view.get_manager_snapshots.return_value = pd.DataFrame()

            fake_ctx = {
                "date": "2026-12-09", "team_name": "Dani SR", "team_id": 9878097, "league_name": "AZ Finance", "league_id": 1643248,
                "current_cash": 17_878_946.0, "pending_round_bonus": {}, "pending_round_bonus_eur": 0.0, "is_solvent": True,
                "standings_snapshot": {"my_rank": 12, "total_managers": 15, "my_points": 619, "leader_points": 864, "second_points": 815, "podium_points": 739, "rounds_settled": 15, "my_net_worth": 74_000_000, "leader_net_worth": 112_000_000},
                "squad_df": sq_df, "market_today_df": mkt_df, "listings_df": pd.DataFrame(),
                "offers_map": {}, "offer_id_by_pid": {}, "offers_meta_by_pid": {},
                "rival_incoming_offers": [], "incoming_counter_offers": [], "outgoing_bids": [],
                "available_max_bid": 25_000_000, "committed_bids_eur": 0, "league_bulletin": {},
                "currently_listed_pids": set(), "manager_id_by_name": {"Birra München": 12630338},
                "sell_locked_ids": set(), "clause_locked_ids": set(), "owned_players_meta": {},
                "phase_ctx": phase_pre_lock, "target_jornada_num": 16, "is_kickoff_day": False, "days_to_kickoff": 2,
                "indebted_rivals": set(), "league_median_max_bid": None, "max_rival_pp": 20_000_000.0,
                "directives": {"untouchable_ids": set(), "force_sell_ids": set(), "blacklist_buy_ids": set(), "priority_target_ids": set()},
                "recent_sold_ids": set(), "is_live_api": True, "comuniate_refreshed_records": [], "comuniate_refreshed_jornada": None,
            }
            pre_milp = ap.optimizer.solve_joint_lineup_and_solvency_milp(sq_df, xp_df, {1125: 0.0}, 17_878_946.0, must_be_solvent=False)
            mock_raw_plan = {
                "date": "2026-12-09", "starting_cash": 17_878_946.0, "is_kickoff_day": False, "clauses_open": True, "can_use_credit_leverage": True,
                "routine_sales": [], "solvency_sales": [], "all_sales": [], "market_bids": [],
                "clause_snipes": [{
                    "action_type": "CLAUSE_SNIPE", "player_id": 1125, "nombre": "Bartra", "position": "DF",
                    "seller": "Birra München", "market_price": 5_540_000, "amount": 12_055_898, "delta_xp_xi": 5.4,
                    "scarcity_tier": "SCARCE", "expected_surplus": 20_000_000, "requires_human_approval": False,
                }],
                "defensive_shields": [], "preventive_listings": [], "asset_theses": [], "scarcity_summary": {},
                "lineup": {"formation": pre_milp["formation"], "player_ids": pre_milp["lineup_ids"], "slots": pre_milp["lineup_slots"], "expected_points": pre_milp["expected_xi_points"]},
            }

            with patch.object(ap, "load_active_context", return_value=fake_ctx), \
                 patch.object(ap.xp_engine, "compute_xp_table", return_value=xp_df), \
                 patch.object(ap.optimizer, "generate_daily_plan", return_value=mock_raw_plan), \
                 patch("src.tools.strategy_engine.autopilot.CausalEFRPredictor.predict_efr_72h_and_shocks", return_value=({}, {})), \
                 patch("src.tools.strategy_engine.autopilot.BiwengerMarketActions") as m_act, \
                 patch("src.tools.strategy_engine.autopilot.LLMStrategicSupervisor.evaluate_or_reuse", return_value={"triggered": False, "llm_called": False, "overrides": {}}):
                m_act.return_value.pay_clause.return_value = {"status": "OK", "player_id": 1125}
                m_act.return_value.set_lineup.return_value = {"status": "OK"}
                summary = ap.execute_cycle(generate_briefing=False, send_notifications=False)

            new_xi_ids = set(summary["plan"]["lineup"]["player_ids"])
            self.assertIn(1125, new_xi_ids, "Post-clause Bartra MUST replace weak defender in MILP XI!")
            self.assertNotIn(105, new_xi_ids)
            self.assertGreater(summary["plan"]["lineup"]["expected_points"], pre_milp["expected_xi_points"] + 5.0)
            self.assertEqual(int(summary["projected_cash"]), 17_878_946 - 12_055_898)
            m_act.return_value.set_lineup.assert_called_once()
            synced_ids = set(m_act.return_value.set_lineup.call_args.kwargs["ordered_player_ids"])
            self.assertIn(1125, synced_ids)

            hub = NotificationHub()
            with patch.object(hub, "send_email", return_value={"sent": True}) as m_em, \
                 patch.object(hub, "send_telegram", return_value={"sent": True}):
                dres = hub.dispatch_cycle_report(summary, trigger_label="PRE_CLAUSE_LOCK")
            self.assertIn("5,823,048€", dres["subject"])
            self.assertIn(f"{summary['plan']['lineup']['expected_points']:.1f} xP", dres["subject"])
            m_em.assert_called_once()

    def test_muse_bridge_safety_markdown_exporters_and_workflows(self):
        """
        Regression test for simplified 4-workflow Actions architecture + Muse Q&A Bridge:
          1. HTML -> GitHub Markdown conversion is clean.
          2. Safe read commands (/ayuda, /sniper, /resumen) & memory directives (/intocable, /nota) work with source=MUSE.
          3. Action commands (/aprobar, /rechazar, /clausular, /cancelar_puja) NEVER execute live mutations.
          4. /recalcular runs strictly in DRY_RUN simulation mode.
          5. Free-form natural language (including shock phrases) NEVER triggers AutopilotRunner or live mutations.
          6. Daily/Sniper Markdown exporters & resultats/ultim.md writer generate clean Markdown.
          7. .github/workflows/ contains exactly the 4 simplified workflows with zero Telegram env vars.
        """
        import json
        from unittest.mock import MagicMock, patch
        from src.tools.notifications.muse_bridge import (
            MuseDirectorBridge,
            html_to_github_markdown,
            render_daily_markdown,
            render_sniper_markdown,
            write_latest_answer_file,
        )

        # 1. HTML -> Markdown
        md_conv = html_to_github_markdown("💰 <b>Saldo:</b> <code>12,500,000 €</code> &lt;i&gt;ok&lt;/i&gt; <i>listo</i>")
        self.assertIn("**Saldo:**", md_conv)
        self.assertIn("`12,500,000 €`", md_conv)
        self.assertIn("*listo*", md_conv)
        self.assertNotIn("<b>", md_conv)

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "mem.db")
            dir_p = os.path.join(td, "user_directives.json")
            mem = StrategyMemoryLedger(db_path=db_p, directives_path=dir_p, sync_sheets=False)
            diari_md = os.path.join(td, "diari_ultim.md")
            sniper_md = os.path.join(td, "sniper_ultim.md")
            plan_json = os.path.join(td, "daily_plan_latest.json")
            sniper_json = os.path.join(td, "pre_close_latest.json")
            ultim_md = os.path.join(td, "ultim.md")

            with open(plan_json, "w", encoding="utf-8") as f:
                json.dump({
                    "team_name": "TestFC",
                    "league_name": "LigaTest",
                    "mode": "FULL_AUTO",
                    "target_jornada_num": 16,
                    "phase_context": {"phase_name": "OPEN_TRADING"},
                    "starting_cash": 10_000_000,
                    "projected_cash": 6_500_000,
                    "is_solvent": True,
                    "plan": {
                        "lineup": {
                            "formation": "3-4-3",
                            "expected_points": 61.5,
                            "slots": [{"linea": "GK", "nombre": "Courtois", "xp": 5.8}],
                        },
                        "market_bids": [{"nombre": "Pedri", "bid_amount": 3_500_000}],
                        "all_sales": [],
                        "preventive_listings": [{"nombre": "Parche"}],
                    },
                }, f)

            with open(sniper_json, "w", encoding="utf-8") as f:
                json.dump({
                    "close_date": "2026-12-09",
                    "triggered": True,
                    "dry_run": False,
                    "bids_placed": 1,
                    "cartridges_evaluated": 1,
                    "market_has_live_bid_signal": True,
                    "outcomes": [{
                        "nombre": "Pedri",
                        "status": "OK",
                        "executed_amount": 3_500_000,
                        "live_rivals_seen": 1,
                        "execution_detail": "Puja colocada 1 rival",
                    }],
                }, f)

            # 6. Exporters
            d_txt = render_daily_markdown(plan_json)
            self.assertIn("TestFC", d_txt)
            self.assertIn("3-4-3", d_txt)
            self.assertIn("Pedri", d_txt)
            with open(diari_md, "w", encoding="utf-8") as f:
                f.write(d_txt)

            s_txt = render_sniper_markdown(sniper_json)
            self.assertIn("2026-12-09", s_txt)
            self.assertIn("**1 / 1**", s_txt)
            self.assertIn("Pedri", s_txt)
            with open(sniper_md, "w", encoding="utf-8") as f:
                f.write(s_txt)

            bridge = MuseDirectorBridge(
                memory=mem,
                diari_md_path=diari_md,
                sniper_md_path=sniper_md,
                plan_json_path=plan_json,
                sniper_json_path=sniper_json,
            )

            # 2. Safe reads & directives
            help_ans = bridge.handle_question("/ayuda")
            self.assertIn("solo lectura", help_ans.lower())
            self.assertIn("Pedri", bridge.handle_question("/sniper"))
            self.assertIn("TestFC", bridge.handle_question("/resumen"))

            dir_ans = bridge.handle_question("/intocable Lamine Yamal")
            self.assertIn("MUSE", dir_ans)
            saved_dir = mem._load_local_directives_dict()
            self.assertIn("lamine yamal", [x.lower() for x in saved_dir.get("untouchables", [])])

            # 3. Blocked execution commands NEVER execute or resolve pending decisions
            did = mem.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=555,
                nombre="Mbappe",
                amount_eur=15_000_000,
                market_price_eur=12_000_000,
                counterparty="RivalX",
                owner_user_id=99,
                rationale="Test pending",
            )
            with patch("src.tools.notifications.telegram_bot.BiwengerMarketActions") as m_biw:
                for blocked_cmd in (f"/aprobar {did}", f"/rechazar {did}", "/clausular Mbappe", "/cancelar_puja 12345"):
                    ans_blk = bridge.handle_question(blocked_cmd)
                    self.assertIn("bloqueada", ans_blk.lower())
                    self.assertIn("tactical_pulse.yml", ans_blk)
                m_biw.assert_not_called()
            self.assertEqual(mem.get_decision_by_id(did)["status"], "PENDING")

            # 4. /recalcular MUST run strictly in DRY_RUN mode
            fake_sim = {
                "projected_cash": 4_200_000,
                "is_solvent": True,
                "plan": {"lineup": {"formation": "4-3-3", "expected_points": 58.2}, "market_bids": [], "all_sales": []},
            }
            with patch.object(bridge._reader, "_ensure_warehouse_hydrated", return_value=True), \
                 patch("src.tools.strategy_engine.autopilot.AutopilotRunner") as m_ap:
                m_ap.return_value.execute_cycle.return_value = fake_sim
                sim_ans = bridge.handle_question("/recalcular")
                m_ap.assert_called_once_with(mode="DRY_RUN")
                self.assertIn("DRY_RUN", sim_ans)
                self.assertIn("4-3-3", sim_ans)

            # 5. Natural language shock phrases NEVER trigger shock recovery or AutopilotRunner
            fake_delta = {
                "team_name": "TestFC",
                "league_name": "LigaTest",
                "balance": 8_000_000,
                "available_max_bid": 10_000_000,
                "fetched_at": "2026-12-09T23:00:00",
                "currently_listed_pids": [],
                "waiting_offers_by_pid": {},
                "outgoing_bids": [],
            }
            mock_llm = MagicMock()
            mock_llm.call.return_value = "Tu saldo actual es de 8.000.000 € y no se ha ejecutado ninguna acción."
            with patch.object(bridge.delta_refresher, "fetch", return_value=fake_delta), \
                 patch("src.tools.notifications.muse_bridge.TieredLLMRouter.get_client", return_value=mock_llm), \
                 patch("src.tools.strategy_engine.autopilot.AutopilotRunner") as m_ap2:
                nl_ans = bridge.handle_question("Me han clausulado a Pedri, recalcula ya el equipo")
                m_ap2.assert_not_called()
                self.assertIn("8.000.000", nl_ans)

            write_latest_answer_file("¿Cómo vamos?", nl_ans, output_path=ultim_md, source="issue", actor="owner")
            with open(ultim_md, "r", encoding="utf-8") as f:
                ultim_txt = f.read()
            self.assertIn("¿Cómo vamos?", ultim_txt)
            self.assertIn("8.000.000", ultim_txt)

        # 7. Simplified 4 GitHub workflows check (zero Telegram, valid YAML)
        wf_dir = os.path.join(PROJECT_ROOT, ".github", "workflows")
        wf_files = sorted(f for f in os.listdir(wf_dir) if f.endswith((".yml", ".yaml")))
        self.assertEqual(
            wf_files,
            [
                "daily_market_tracker.yml",
                "muse_ask.yml",
                "pre_market_close_sniper.yml",
                "tactical_pulse.yml",
            ],
        )
        for wf_name in wf_files:
            with open(os.path.join(wf_dir, wf_name), "r", encoding="utf-8") as f:
                wf_txt = f.read()
            self.assertNotIn("TELEGRAM_BOT_TOKEN", wf_txt, f"TELEGRAM_BOT_TOKEN left in {wf_name}")
            self.assertNotIn("TELEGRAM_ALLOWED_CHAT_ID", wf_txt, f"TELEGRAM_ALLOWED_CHAT_ID left in {wf_name}")
            try:
                import yaml
                parsed = yaml.safe_load(wf_txt)
                self.assertIsInstance(parsed, dict, f"Invalid YAML in {wf_name}")
                self.assertIn("jobs", parsed)
            except ImportError:
                pass

        with open(os.path.join(wf_dir, "tactical_pulse.yml"), "r", encoding="utf-8") as f:
            tp_txt = f.read()
        self.assertIn("15,45 9-20 * * *", tp_txt)
        self.assertIn("--no-telegram-drain", tp_txt)
        self.assertIn("autopilot_mode", tp_txt)

        with open(os.path.join(wf_dir, "muse_ask.yml"), "r", encoding="utf-8") as f:
            ma_txt = f.read()
        self.assertIn("<!-- muse-bot-reply -->", ma_txt)
        self.assertIn("resultats/ultim.md", ma_txt)
        self.assertIn("muse-chat", ma_txt)

    def test_empty_gk_emergency_clause_rescue_and_bench_funding(self):
        """
        Regression test for live 2026-12-17 Remiro clausulazo (0 GKs, 8.37M cash, 23m to 48h lock):
          1. ClauseSniper normal mode keeps ratio cap <= 2.20, while Emergency GK mode rescues 2.5x-4.0x
             starting GKs (ignoring backups, 5d-locked GKs, and absurd >4.2x ratios).
          2. PortfolioOptimizer detects empty GK slot with only backup GKs on today's Computer market,
             rescues AT MOST ONE rival starting GK (Radu 8.76M @ 3.0x), and auto-schedules minimal bench
             funding sale (Diego Rico 717k) so Guardrails approves with positive projected cash (+329k).
          3. PortfolioOptimizer does NOT panic-clause a 3x rival GK if today's Computer market already
             offers an affordable starting GK.
          4. AutopilotRunner in PRE_CLAUSE_LOCK + FULL_AUTO executes bench funding sale BEFORE pay_clause,
             recomputes full 11-player XI with the rescued GK, syncs lineup, and clears empty_gk_alert.
          5. AutopilotRunner in SEMI_AUTO does NOT prematurely sell the bench player while the clause is
             queued for human approval, and flags empty_gk_alert=True.
        """
        import tempfile
        from unittest.mock import MagicMock, patch
        from src.tools.strategy_engine.clause_sniper import ClauseSniper
        from src.tools.strategy_engine.portfolio_optimizer import PortfolioOptimizer
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        from src.tools.coach_analytic.guardrails import validate_autopilot_plan_v2

        # Build 12-player outfield squad (0 GKs — exact post-Remiro-clausulazo state)
        sq_rows = []
        xp_rows = []
        # 5 DFs (4 XI + bench Diego Rico id=5678)
        df_specs = [(23840, "Juan Iglesias", 4_780_000, 5.7), (38194, "Suazo", 3_890_000, 5.1), (1125, "Bartra", 5_750_000, 4.9), (38072, "Castrin", 2_100_000, 4.3), (5678, "Diego Rico", 730_000, 1.8)]
        for pid, nm, pr, xpv in df_specs:
            sq_rows.append({"player_id": pid, "nombre": nm, "posicion": "Defensa", "equipo": "E1", "propietario_liga": "Dani SR", "precio": pr, "subida_24h": -10_000 if pid == 5678 else 20_000, "estado": "ok", "clausula_actual": int(pr * 2.2), "media_puntos": xpv})
            xp_rows.append({"player_id": pid, "nombre": nm, "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": xpv, "xp_healthy": xpv, "xp_DF": xpv, "p_start": 0.40 if pid == 5678 else 0.90, "p_start_healthy": 0.40 if pid == 5678 else 0.90, "is_available": True})
        # 3 MFs
        for pid, nm, pr, xpv in [(29184, "Barrios", 8_230_000, 4.6), (37733, "Kochorashvili", 1_290_000, 4.2), (1602, "Ruben Garcia", 2_700_000, 4.0)]:
            sq_rows.append({"player_id": pid, "nombre": nm, "posicion": "Centrocampista", "equipo": "E2", "propietario_liga": "Dani SR", "precio": pr, "subida_24h": 0, "estado": "ok", "clausula_actual": int(pr * 2.0), "media_puntos": xpv})
            xp_rows.append({"player_id": pid, "nombre": nm, "best_line": "MF", "natural_pos": "MF", "valid_lines": "MF", "xp_best": xpv, "xp_healthy": xpv, "xp_MF": xpv, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True})
        # 4 FWs (3 XI + bench Fer Nino)
        for pid, nm, pr, xpv in [(42557, "Adeyemi", 7_570_000, 8.4), (26930, "Raphinha", 26_000_000, 8.0), (5697, "Mariano", 2_860_000, 4.2), (21132, "Fer Nino", 3_750_000, 3.5)]:
            sq_rows.append({"player_id": pid, "nombre": nm, "posicion": "Delantero", "equipo": "E3", "propietario_liga": "Dani SR", "precio": pr, "subida_24h": 0, "estado": "ok", "clausula_actual": int(pr * 2.0), "media_puntos": xpv})
            xp_rows.append({"player_id": pid, "nombre": nm, "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": xpv, "xp_healthy": xpv, "xp_FW": xpv, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True})

        # Rival GKs + Backup Computer GK + Troll-ratio GK + 5d-locked GK
        rival_gks_rows = [
            {"player_id": 37600, "nombre": "Radu", "posicion": "Portero", "equipo": "Celta", "propietario_liga": "Tri Tranquils", "precio": 2_920_000, "subida_24h": 20_000, "estado": "ok", "clausula_actual": 8_760_000, "media_puntos": 5.12},
            {"player_id": 17021, "nombre": "Unai Simon", "posicion": "Portero", "equipo": "Athletic", "propietario_liga": "Solvency FCST_v80", "precio": 3_720_000, "subida_24h": -10_000, "estado": "ok", "clausula_actual": 10_000_000, "media_puntos": 4.62},
            {"player_id": 17482, "nombre": "Dituro", "posicion": "Portero", "equipo": "Elche", "propietario_liga": "SCR United", "precio": 2_950_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 16_000_000, "media_puntos": 4.10},  # 5.42x -> blocked
            {"player_id": 7003, "nombre": "Remiro", "posicion": "Portero", "equipo": "Real Sociedad", "propietario_liga": "Palancas FC", "precio": 2_450_000, "subida_24h": 10_000, "estado": "ok", "clausula_actual": 9_180_000, "media_puntos": 4.19},  # 5d-locked
            {"player_id": 31228, "nombre": "Marrero", "posicion": "Portero", "equipo": "Real Sociedad", "propietario_liga": "Mercado", "precio": 350_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 0, "media_puntos": 1.0},  # backup on Computer market
            {"player_id": 99001, "nombre": "BackupRivalGK", "posicion": "Portero", "equipo": "Malaga", "propietario_liga": "Palancas FC", "precio": 150_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 337_500, "media_puntos": 0.0},
        ]
        rival_gks_xp = [
            {"player_id": 37600, "nombre": "Radu", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 5.12, "xp_healthy": 5.12, "xp_GK": 5.12, "p_start": 0.95, "p_start_healthy": 0.95, "is_available": True},
            {"player_id": 17021, "nombre": "Unai Simon", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.62, "xp_healthy": 4.62, "xp_GK": 4.62, "p_start": 0.95, "p_start_healthy": 0.95, "is_available": True},
            {"player_id": 17482, "nombre": "Dituro", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.10, "xp_healthy": 4.10, "xp_GK": 4.10, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True},
            {"player_id": 7003, "nombre": "Remiro", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.19, "xp_healthy": 4.19, "xp_GK": 4.19, "p_start": 0.95, "p_start_healthy": 0.95, "is_available": True},
            {"player_id": 31228, "nombre": "Marrero", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 0.60, "xp_healthy": 0.60, "xp_GK": 0.60, "p_start": 0.10, "p_start_healthy": 0.10, "is_available": True},
            {"player_id": 99001, "nombre": "BackupRivalGK", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 0.20, "xp_healthy": 0.20, "xp_GK": 0.20, "p_start": 0.05, "p_start_healthy": 0.05, "is_available": True},
        ]

        sq_df = pd.DataFrame(sq_rows)
        mkt_df = pd.DataFrame(sq_rows + rival_gks_rows)
        xp_df = pd.DataFrame(xp_rows + rival_gks_xp)
        efr_map = {int(r["player_id"]): float(r["subida_24h"]) * 2.4 for r in (sq_rows + rival_gks_rows)}

        # 1. ClauseSniper: normal mode blocks 3.0x GK; emergency mode rescues Radu & Unai Simon (not Dituro 5.4x, Remiro locked, or BackupRivalGK)
        sniper = ClauseSniper(policy="VALUE_COMPOUND_VORP", rules=LeagueRulesEngine.load(), league_ratio_cap=2.25)
        normal_cands = sniper.scan_offensive_targets(
            df_market_today=mkt_df, xp_table=xp_df, efr_map=efr_map,
            my_manager_name="Dani SR", my_current_xi_floor_by_pos={"GK": 0.0, "DF": 4.3, "MF": 4.0, "FW": 4.2},
            locked_player_ids={7003}, max_budget=12_000_000, idle_cash_eur=8_372_526, clauses_open=True,
        )
        self.assertEqual(normal_cands, [], "Normal snipe mode must still respect ratio cap <= 2.25")

        emerg_cands = sniper.scan_offensive_targets(
            df_market_today=mkt_df, xp_table=xp_df, efr_map=efr_map,
            my_manager_name="Dani SR", my_current_xi_floor_by_pos={"GK": 0.0, "DF": 4.3, "MF": 4.0, "FW": 4.2},
            locked_player_ids={7003}, max_budget=6_000_000, idle_cash_eur=8_372_526, clauses_open=True,
            emergency_positions={"GK"}, emergency_max_budget=10_500_000, remaining_rounds=22,
        )
        emerg_pids = [c["player_id"] for c in emerg_cands]
        self.assertEqual(emerg_pids[0], 37600, "Radu (8.76M, 5.12 xP) must rank #1 among emergency GKs")
        self.assertIn(17021, emerg_pids, "Unai Simon (10M, -10k tick) must remain eligible in emergency mode")
        self.assertNotIn(7003, emerg_pids, "5d-locked Remiro must NEVER be targeted")
        self.assertNotIn(17482, emerg_pids, "5.42x Dituro must be filtered by 4.20x sanity cap")
        self.assertNotIn(99001, emerg_pids, "Non-starting backup GK must NEVER be targeted")
        self.assertEqual(emerg_cands[0]["snipe_type"], "EMERGENCY_GK_RESCUE")
        self.assertTrue(emerg_cands[0]["is_emergency_rescue"])

        # 2. PortfolioOptimizer: empty GK + backup-only market + 8.37M cash + 717k Diego Rico offer -> clauses Radu + funds via Diego Rico
        cal_df = pd.DataFrame([{"jornada_num": 17, "part_int": 1, "fecha_hora": "2026-12-19 13:00:00", "estado_partido": "pending", "round_id": 4915}])
        # 2026-12-19 13:00 UTC == 14:00 CET -> clause lock is 2026-12-17 14:00 CET; test at 13:37 CET (0.38h to lock)
        phase_lock = LeagueRulesEngine.load().resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-17 13:37:00"))
        self.assertTrue(phase_lock.clauses_open)
        self.assertTrue(phase_lock.in_pre_clause_lock_window)

        backup_only_listings = pd.DataFrame([
            {"player_id": 31228, "jugador": "Marrero", "seller_name": "Mercado", "precio_mercado_dia": 350_000, "ask_price": 350_000}
        ])
        opt = PortfolioOptimizer(rules=LeagueRulesEngine.load())
        plan = opt.generate_daily_plan(
            current_date="2026-12-17",
            my_manager_name="Dani SR",
            current_cash=8_372_526.0,
            squad_df=sq_df,
            df_market_all=mkt_df,
            market_listings_df=backup_only_listings,
            xp_table=xp_df,
            efr_map=efr_map,
            active_offers_map={5678: 717_100.0, 21132: 3_787_000.0},
            clause_locked_ids={7003},
            phase_ctx=phase_lock,
            df_calendar=cal_df,
            allow_routine_sales=False,
        )
        self.assertEqual(len(plan["clause_snipes"]), 1, "Must rescue AT MOST ONE emergency GK")
        self.assertEqual(plan["clause_snipes"][0]["player_id"], 37600)
        self.assertTrue(plan["clause_snipes"][0]["is_emergency_rescue"])
        fund_sales = [s for s in plan["solvency_sales"] if s.get("reason") == "EMERGENCY_GK_CLAUSE_FUNDING"]
        self.assertEqual([s["player_id"] for s in fund_sales], [5678], "Must sell cheapest bench offer (Diego Rico) to fund Radu")

        val_res = validate_autopilot_plan_v2(
            plan=plan,
            squad_value=float(sq_df["precio"].sum()),
            unlocked_collateral=float(plan.get("top_k_liquid_collateral", 5_000_000)),
            auto_execute_important_sales=True,
            auto_execute_clauses=True,
        )
        self.assertEqual([c["player_id"] for c in val_res["approved_plan"]["clause_snipes"]], [37600])
        self.assertEqual(int(round(val_res["projected_cash"])), 8_372_526 + 717_100 - 8_760_000)

        # 3. PortfolioOptimizer: if a starting GK IS on today's Computer market, do NOT panic-clause a 3x rival GK
        free_starter_row = {"player_id": 38405, "nombre": "Odysseas", "posicion": "Portero", "equipo": "Sevilla", "propietario_liga": "Mercado", "precio": 1_890_000, "subida_24h": 10_000, "estado": "ok", "clausula_actual": 0, "media_puntos": 4.2}
        free_starter_xp = {"player_id": 38405, "nombre": "Odysseas", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 4.2, "xp_healthy": 4.2, "xp_GK": 4.2, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True}
        mkt_with_free_gk = pd.concat([mkt_df, pd.DataFrame([free_starter_row])], ignore_index=True)
        xp_with_free_gk = pd.concat([xp_df, pd.DataFrame([free_starter_xp])], ignore_index=True)
        listings_with_free_gk = pd.DataFrame([
            {"player_id": 38405, "jugador": "Odysseas", "seller_name": "Mercado", "precio_mercado_dia": 1_890_000, "ask_price": 1_890_000}
        ])
        plan_free = opt.generate_daily_plan(
            current_date="2026-12-17",
            my_manager_name="Dani SR",
            current_cash=8_372_526.0,
            squad_df=sq_df,
            df_market_all=mkt_with_free_gk,
            market_listings_df=listings_with_free_gk,
            xp_table=xp_with_free_gk,
            efr_map={**efr_map, 38405: 24_000.0},
            active_offers_map={5678: 717_100.0},
            clause_locked_ids={7003},
            phase_ctx=phase_lock,
            df_calendar=cal_df,
        )
        self.assertEqual(plan_free["clause_snipes"], [], "Must NOT panic-clause 3x rival GK when Computer market has a starter GK")
        self.assertIn(38405, [b["player_id"] for b in plan_free["market_bids"]])

        # 4 & 5. AutopilotRunner E2E during PRE_CLAUSE_LOCK: FULL_AUTO sells bench -> clauses Radu -> syncs 11-player XI;
        #        SEMI_AUTO queues Radu WITHOUT prematurely selling Diego Rico and flags empty_gk_alert=True.
        def _run_ap(mode_name: str):
            with tempfile.TemporaryDirectory() as tmp:
                dbp = os.path.join(tmp, f"gk_{mode_name}.db")
                ap = AutopilotRunner(mode=mode_name, db_path=dbp, dry_run=False, today_date="2026-12-17", trigger_phase="PRE_CLAUSE_LOCK", use_live_delta=False)
                ap.memory = StrategyMemoryLedger(db_path=dbp, sync_sheets=False)
                ap.view = MagicMock()
                ap.view.df_calendar = cal_df
                ap.view.get_past_match_reports.return_value = pd.DataFrame()
                ap.view.get_calendar_causal.return_value = cal_df
                ap.view.get_comuniate_for_round.return_value = pd.DataFrame()
                ap.view.get_past_bids.return_value = pd.DataFrame()
                ap.view.get_manager_snapshots.return_value = pd.DataFrame()

                fake_ctx = {
                    "date": "2026-12-17", "team_name": "Dani SR", "team_id": 9878097, "league_name": "AZ Finance", "league_id": 1643248,
                    "current_cash": 8_372_526.0, "pending_round_bonus": {}, "pending_round_bonus_eur": 0.0, "is_solvent": True,
                    "standings_snapshot": {"my_rank": 10, "total_managers": 15, "my_points": 693, "leader_points": 880, "second_points": 840, "podium_points": 800, "rounds_settled": 16, "my_net_worth": 78_000_000, "leader_net_worth": 110_000_000},
                    "squad_df": sq_df, "market_today_df": mkt_df, "listings_df": backup_only_listings,
                    "offers_map": {5678: 717_100.0, 21132: 3_787_000.0},
                    "offer_id_by_pid": {5678: 1056592457, 21132: 912702005},
                    "offers_meta_by_pid": {}, "rival_incoming_offers": [], "incoming_counter_offers": [], "outgoing_bids": [],
                    "available_max_bid": 26_557_526, "committed_bids_eur": 0, "league_bulletin": {},
                    "currently_listed_pids": {5678, 21132},
                    "manager_id_by_name": {"Tri Tranquils": 9960368, "Solvency FCST_v80": 12638598},
                    "sell_locked_ids": set(), "clause_locked_ids": {7003}, "owned_players_meta": {},
                    "phase_ctx": phase_lock, "target_jornada_num": 17, "is_kickoff_day": False, "days_to_kickoff": 2,
                    "indebted_rivals": set(), "league_median_max_bid": 15_000_000.0, "max_rival_pp": 25_000_000.0,
                    "directives": {"untouchable_ids": set(), "force_sell_ids": set(), "blacklist_buy_ids": set(), "priority_target_ids": set()},
                    "recent_sold_ids": set(), "is_live_api": True, "comuniate_refreshed_records": [], "comuniate_refreshed_jornada": None,
                }
                with patch.object(ap, "load_active_context", return_value=fake_ctx), \
                     patch.object(ap.xp_engine, "compute_xp_table", return_value=xp_df), \
                     patch("src.tools.strategy_engine.autopilot.CausalEFRPredictor.predict_efr_72h_and_shocks", return_value=(efr_map, {})), \
                     patch("src.tools.strategy_engine.autopilot.BiwengerMarketActions") as m_act, \
                     patch("src.tools.strategy_engine.autopilot.LLMStrategicSupervisor.evaluate_or_reuse", return_value={"triggered": False, "llm_called": False, "overrides": {}}):
                    m_act.return_value.accept_offer.return_value = {"status": "OK"}
                    m_act.return_value.pay_clause.return_value = {"status": "OK", "player_id": 37600}
                    m_act.return_value.set_lineup.return_value = {"status": "OK"}
                    summary = ap.execute_cycle(generate_briefing=False, send_notifications=False)
                return summary, m_act.return_value

        sum_full, act_full = _run_ap("FULL_AUTO")
        act_full.accept_offer.assert_called_once_with(1056592457)
        act_full.pay_clause.assert_called_once_with(player_id=37600, amount=8_760_000, owner_user_id=9960368)
        act_full.set_lineup.assert_called_once()
        synced_xi = act_full.set_lineup.call_args.kwargs["ordered_player_ids"]
        self.assertEqual(len(synced_xi), 11, "Rescued XI must have all 11 starters")
        self.assertIn(37600, synced_xi, "Radu must be placed in the synced XI")
        self.assertNotIn(5678, synced_xi)
        self.assertEqual(int(round(sum_full["projected_cash"])), 329_626)
        self.assertFalse(sum_full["empty_gk_alert"])

        sum_semi, act_semi = _run_ap("SEMI_AUTO")
        act_semi.accept_offer.assert_not_called()
        act_semi.pay_clause.assert_not_called()
        self.assertEqual(len(sum_semi["pending_decisions"]), 1)
        self.assertEqual(sum_semi["pending_decisions"][0]["player_id"], 37600)
        self.assertTrue(sum_semi["empty_gk_alert"])

    def test_formation_aware_universal_empty_slot_rescue_and_pre_lock_window(self):
        """
        Verifies generalized formation-aware empty-slot rescue across ALL positions:
          1. Formation shifts (e.g. 4-3-3 -> 3-4-3) and multiposition players prevent false alarms.
          2. Unfillable outfield slots (0 FWs, <3 DFs, or 3-3-3 9-outfielder squad) rescue ONLY
             the exact position(s) that reduce empty slots, stopping immediately once XI reaches 11.
          3. GK empty slot strictly outranks outfield empty slot (tier 5 > tier 4) when budget fits 1.
          4. Exact Hall's-theorem bench funding allows selling a surplus 6th DF to fund a missing FW
             (6-4-0 -> 5-4-1 = 10 outfielders), while blocking any sale that would keep slots empty.
          5. Hardened 60m PRE_CLAUSE_LOCK window covers 0.02h..1.00h before lock (and rejects 1.75h).
        """
        from src.tools.strategy_engine.portfolio_optimizer import (
            PortfolioOptimizer,
            compute_unfillable_xi_emergency_slots,
        )
        from src.tools.strategy_engine.xp_model import ExpectedPointsEngine

        xp_eng = ExpectedPointsEngine()

        def _make_sq_xp(spec_list):
            pos_es = {"GK": "Portero", "DF": "Defensa", "MF": "Centrocampista", "FW": "Delantero"}
            sq_r, xp_r = [], []
            for pid, pos, pr, xpv in spec_list:
                sq_r.append({
                    "player_id": pid, "nombre": f"{pos}_{pid}", "posicion": pos_es[pos], "equipo": "E1",
                    "propietario_liga": "Dani SR", "precio": pr, "subida_24h": 0, "estado": "ok",
                    "clausula_actual": int(pr * 2.0), "media_puntos": xpv,
                })
                xp_r.append({
                    "player_id": pid, "nombre": f"{pos}_{pid}", "best_line": pos, "natural_pos": pos,
                    "valid_lines": pos, "xp_best": xpv, "xp_healthy": xpv, f"xp_{pos}": xpv,
                    "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True,
                })
            return pd.DataFrame(sq_r), pd.DataFrame(xp_r), {r["player_id"]: r for r in xp_r}

        # 1A. 1 GK + 3 DF + 4 MF + 3 FW (covered via 3-4-3 shift) -> 0 empty slots!
        sq_shift, xp_shift, xidx_shift = _make_sq_xp(
            [(91001, "GK", 3_000_000, 4.5)]
            + [(91010 + i, "DF", 3_000_000, 4.5) for i in range(3)]
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(4)]
            + [(91030 + i, "FW", 3_000_000, 4.5) for i in range(3)]
        )
        d_shift = compute_unfillable_xi_emergency_slots(sq_shift, xp_eng, xidx_shift)
        self.assertEqual(d_shift["total_empty_slots"], 0)
        self.assertEqual(d_shift["emergency_positions"], set())

        # 1B. 1 GK + 5 DF + 4 MF + 0 FW -> ONLY FW fills the 10th slot!
        sq_nofw, xp_nofw, xidx_nofw = _make_sq_xp(
            [(91001, "GK", 3_000_000, 4.5)]
            + [(91010 + i, "DF", 3_000_000, 4.5) for i in range(5)]
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(4)]
        )
        d_nofw = compute_unfillable_xi_emergency_slots(sq_nofw, xp_eng, xidx_nofw)
        self.assertEqual(d_nofw["outfield_empty_count"], 1)
        self.assertEqual(d_nofw["emergency_positions"], {"FW"})

        # 1C. 1 GK + 2 DF + 5 MF + 3 FW -> ONLY DF fills (min DF is 3)!
        sq_2df, xp_2df, xidx_2df = _make_sq_xp(
            [(91001, "GK", 3_000_000, 4.5)]
            + [(91010 + i, "DF", 3_000_000, 4.5) for i in range(2)]
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(5)]
            + [(91030 + i, "FW", 3_000_000, 4.5) for i in range(3)]
        )
        d_2df = compute_unfillable_xi_emergency_slots(sq_2df, xp_eng, xidx_2df)
        self.assertEqual(d_2df["outfield_empty_count"], 1)
        self.assertEqual(d_2df["emergency_positions"], {"DF"})

        # 1C2. Multipos DF/MF covers the 3rd DF slot -> 0 empty slots!
        xp_eng_mp = ExpectedPointsEngine()
        xp_eng_mp.multipos_map[91020] = ["DF", "MF"]
        d_2df_mp = compute_unfillable_xi_emergency_slots(sq_2df, xp_eng_mp, xidx_2df)
        self.assertEqual(d_2df_mp["outfield_empty_count"], 0)
        self.assertEqual(d_2df_mp["emergency_positions"], set())

        # 1D. 1 GK + 3 DF + 3 MF + 3 FW (9 outfielders) -> DF or MF fills, NOT FW (max FW is 3)!
        sq_333, xp_333, xidx_333 = _make_sq_xp(
            [(91001, "GK", 3_000_000, 4.5)]
            + [(91010 + i, "DF", 3_000_000, 4.5) for i in range(3)]
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(3)]
            + [(91030 + i, "FW", 3_000_000, 4.5) for i in range(3)]
        )
        d_333 = compute_unfillable_xi_emergency_slots(sq_333, xp_eng, xidx_333)
        self.assertEqual(d_333["outfield_empty_count"], 1)
        self.assertEqual(d_333["emergency_positions"], {"DF", "MF"})

        # 2. Optimizer E2E: Rival pool with 2.6x DF/MF/FW starters + 3.8x troll FW + 3.0x GK
        cal_df = pd.DataFrame([{"jornada_num": 17, "part_int": 1, "fecha_hora": "2026-12-19 13:00:00", "estado_partido": "pending", "round_id": 4915}])
        phase_lock = LeagueRulesEngine.load().resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-17 13:50:00"))
        rival_rows = [
            {"player_id": 91701, "nombre": "RivalDF", "posicion": "Defensa", "equipo": "E2", "propietario_liga": "Rival1", "precio": 2_500_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 6_500_000, "media_puntos": 4.6},   # 2.60x
            {"player_id": 91702, "nombre": "RivalMF", "posicion": "Centrocampista", "equipo": "E2", "propietario_liga": "Rival2", "precio": 2_600_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 6_800_000, "media_puntos": 4.7},  # 2.62x
            {"player_id": 91703, "nombre": "RivalFW", "posicion": "Delantero", "equipo": "E2", "propietario_liga": "Rival3", "precio": 3_000_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 7_800_000, "media_puntos": 5.0},  # 2.60x
            {"player_id": 91704, "nombre": "TrollFW", "posicion": "Delantero", "equipo": "E2", "propietario_liga": "Rival4", "precio": 2_000_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 7_600_000, "media_puntos": 5.2},  # 3.80x > 3.00x cap
            {"player_id": 91705, "nombre": "RivalGK", "posicion": "Portero", "equipo": "E2", "propietario_liga": "Rival5", "precio": 2_900_000, "subida_24h": 0, "estado": "ok", "clausula_actual": 8_700_000, "media_puntos": 5.1},  # 3.00x
        ]
        rival_xp = [
            {"player_id": 91701, "nombre": "RivalDF", "best_line": "DF", "natural_pos": "DF", "valid_lines": "DF", "xp_best": 4.6, "xp_healthy": 4.6, "xp_DF": 4.6, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True},
            {"player_id": 91702, "nombre": "RivalMF", "best_line": "MF", "natural_pos": "MF", "valid_lines": "MF", "xp_best": 4.7, "xp_healthy": 4.7, "xp_MF": 4.7, "p_start": 0.90, "p_start_healthy": 0.90, "is_available": True},
            {"player_id": 91703, "nombre": "RivalFW", "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": 5.0, "xp_healthy": 5.0, "xp_FW": 5.0, "p_start": 0.92, "p_start_healthy": 0.92, "is_available": True},
            {"player_id": 91704, "nombre": "TrollFW", "best_line": "FW", "natural_pos": "FW", "valid_lines": "FW", "xp_best": 5.2, "xp_healthy": 5.2, "xp_FW": 5.2, "p_start": 0.92, "p_start_healthy": 0.92, "is_available": True},
            {"player_id": 91705, "nombre": "RivalGK", "best_line": "GK", "natural_pos": "GK", "valid_lines": "GK", "xp_best": 5.1, "xp_healthy": 5.1, "xp_GK": 5.1, "p_start": 0.95, "p_start_healthy": 0.95, "is_available": True},
        ]
        opt = PortfolioOptimizer(rules=LeagueRulesEngine.load())

        # 2A. Formation shift covers squad -> ZERO emergency clauses!
        plan_shift = opt.generate_daily_plan(
            current_date="2026-12-17", my_manager_name="Dani SR", current_cash=12_000_000.0,
            squad_df=sq_shift, df_market_all=pd.concat([sq_shift, pd.DataFrame(rival_rows)], ignore_index=True),
            market_listings_df=pd.DataFrame(), xp_table=pd.concat([xp_shift, pd.DataFrame(rival_xp)], ignore_index=True),
            efr_map={}, phase_ctx=phase_lock, df_calendar=cal_df, allow_routine_sales=False,
        )
        self.assertEqual(plan_shift["clause_snipes"], [], "3-4-3 shift covers squad -> must NOT fire emergency clauses")

        # 2B. 0 FWs (5 DF + 4 MF + 0 FW) -> rescues RivalFW (2.60x), blocks TrollFW (3.80x), ignores DF/MF
        plan_nofw = opt.generate_daily_plan(
            current_date="2026-12-17", my_manager_name="Dani SR", current_cash=9_000_000.0,
            squad_df=sq_nofw, df_market_all=pd.concat([sq_nofw, pd.DataFrame(rival_rows)], ignore_index=True),
            market_listings_df=pd.DataFrame(), xp_table=pd.concat([xp_nofw, pd.DataFrame(rival_xp)], ignore_index=True),
            efr_map={}, phase_ctx=phase_lock, df_calendar=cal_df, allow_routine_sales=False,
        )
        self.assertEqual([c["player_id"] for c in plan_nofw["clause_snipes"]], [91703])
        self.assertEqual(plan_nofw["clause_snipes"][0]["regime"], "EMERGENCY_SLOT_RESCUE")

        # 2C. 3-3-3 (9 outfielders) -> rescues EXACTLY ONE of {DF, MF} and stops (never buys both!)
        plan_333 = opt.generate_daily_plan(
            current_date="2026-12-17", my_manager_name="Dani SR", current_cash=15_000_000.0,
            squad_df=sq_333, df_market_all=pd.concat([sq_333, pd.DataFrame(rival_rows)], ignore_index=True),
            market_listings_df=pd.DataFrame(), xp_table=pd.concat([xp_333, pd.DataFrame(rival_xp)], ignore_index=True),
            efr_map={}, phase_ctx=phase_lock, df_calendar=cal_df, allow_routine_sales=False,
        )
        self.assertEqual(len(plan_333["clause_snipes"]), 1)
        self.assertIn(plan_333["clause_snipes"][0]["player_id"], (91701, 91702))

        # 2D. BOTH 0 GK and 0 FW with 9.0M cash (only enough for 1!) -> GK MUST win over FW (tier 5 > tier 4)
        sq_no_gk_fw, xp_no_gk_fw, _ = _make_sq_xp(
            [(91010 + i, "DF", 3_000_000, 4.5) for i in range(5)]
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(4)]
        )
        plan_prio = opt.generate_daily_plan(
            current_date="2026-12-17", my_manager_name="Dani SR", current_cash=9_000_000.0,
            squad_df=sq_no_gk_fw, df_market_all=pd.concat([sq_no_gk_fw, pd.DataFrame(rival_rows)], ignore_index=True),
            market_listings_df=pd.DataFrame(), xp_table=pd.concat([xp_no_gk_fw, pd.DataFrame(rival_xp)], ignore_index=True),
            efr_map={}, phase_ctx=phase_lock, df_calendar=cal_df, allow_routine_sales=False,
        )
        self.assertEqual([c["player_id"] for c in plan_prio["clause_snipes"]], [91705], "GK rescue must strictly outrank FW rescue")

        # 2E. 6 DF + 4 MF + 0 FW with 7.0M cash + 1.0M waiting offer on 6th bench DF -> sells 6th DF to fund RivalFW (7.8M)!
        sq_640, xp_640, _ = _make_sq_xp(
            [(91001, "GK", 3_000_000, 4.5)]
            + [(91010 + i, "DF", 3_000_000, 4.5) for i in range(5)]
            + [(91019, "DF", 1_000_000, 1.5)]  # 6th bench DF
            + [(91020 + i, "MF", 3_000_000, 4.5) for i in range(4)]
        )
        plan_640 = opt.generate_daily_plan(
            current_date="2026-12-17", my_manager_name="Dani SR", current_cash=7_000_000.0,
            squad_df=sq_640, df_market_all=pd.concat([sq_640, pd.DataFrame(rival_rows)], ignore_index=True),
            market_listings_df=pd.DataFrame(), xp_table=pd.concat([xp_640, pd.DataFrame(rival_xp)], ignore_index=True),
            efr_map={}, active_offers_map={91019: 1_000_000.0},
            phase_ctx=phase_lock, df_calendar=cal_df, allow_routine_sales=False,
        )
        self.assertEqual([c["player_id"] for c in plan_640["clause_snipes"]], [91703])
        self.assertEqual(
            [s["player_id"] for s in plan_640["solvency_sales"] if s.get("reason") == "EMERGENCY_SLOT_CLAUSE_FUNDING"],
            [91019],
        )

        # 3. Hardened 60m PRE_CLAUSE_LOCK window (13:05 and 13:58:30 both inside; 12:15 outside)
        rules_l = LeagueRulesEngine.load()
        self.assertTrue(rules_l.resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-17 13:05:00")).in_pre_clause_lock_window)
        self.assertTrue(rules_l.resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-17 13:58:30")).in_pre_clause_lock_window)
        self.assertFalse(rules_l.resolve_round_phase(cal_df, now_ts=pd.Timestamp("2026-12-17 12:15:00")).in_pre_clause_lock_window)


if __name__ == "__main__":
    unittest.main()
