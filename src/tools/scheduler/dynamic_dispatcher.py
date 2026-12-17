"""
Dynamic Calendar-Driven Tactical Pulse Dispatcher (`dynamic_dispatcher.py`)
===========================================================================
Solves the problem that LaLiga matchdays do NOT always start on Friday at 21:00
(midweek Tuesday/Wednesday rounds, Thursday openers, Saturday openers, FIFA breaks):

- Designed to be invoked periodically (e.g., every 20-30 minutes via `tactical_pulse.yml`
  or local cron) with ZERO Biwenger API calls when outside tactical windows (<0.2s exit!).
- Inspects `Partidos_Calendario` via `LeagueRulesEngine.resolve_round_phase(now_ts)`:
  1. `PRE_CLAUSE_LOCK` (`T_kickoff - clauseRoundDisabledHours - 2.5h` .. `T_clause_lock`):
     Last window before clauses freeze (e.g. Wednesday 18:15-20:55 before Friday 21:00 kickoff).
  2. `PRE_KICKOFF_SOLVENCY` (`T_kickoff - 3.0h` .. `T_kickoff - 45m`):
     Ensures `balance >= 0 €` before round start so the team NEVER scores 0 points.
  3. `FINAL_LINEUP_GUARD` (`T_kickoff - 45m` .. `T_kickoff - 8m`):
     Refreshes live injuries/suspensions & Comuniate XI right before kickoff and updates MILP XI!
- Uses `StrategyMemoryLedger.has_round_event_fired` (`Eventos_Jornada`) for 100% idempotency
  (each tactical window fires at most ONCE per round!).
- Also drains any pending incoming Telegram messages (`--drain-telegram`) during the pulse!
"""

import argparse
import datetime
import re
import time
from typing import Dict, Any, Optional, List
import pandas as pd

from src.config import StrategySettings, GeneralSettings, GoogleSheetsConfig
from src.tools.strategy_engine.league_rules import LeagueRulesEngine
from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger, _now_local
from src.tools.backtester.causal_clock import StrictCausalDataView


class DynamicRoundDispatcher:
    """Zero-API-cost calendar check that triggers `AutopilotRunner` ONLY inside critical windows."""

    def __init__(self, db_path: str = "./data/warehouse/biwenger_history.db"):
        self.db_path = db_path
        self.rules = LeagueRulesEngine.load()
        self.memory = StrategyMemoryLedger(db_path=self.db_path, sync_sheets=GoogleSheetsConfig.ENABLED)

    def process_human_approvals(
        self,
        approve_id: Optional[str] = None,
        reject_id: Optional[str] = None,
        notify: bool = True,
    ) -> List[Dict[str, str]]:
        """
        Processes explicit CLI/workflow approvals (`--approve-id`, `--reject-id`) AND
        rows edited directly in Google Sheets `Decisiones_Pendientes` (`APROBAR` / `RECHAZAR`).
        """
        from src.tools.notifications.telegram_bot import TelegramDirectorBot
        from src.tools.notifications.notifier import NotificationHub

        bot = TelegramDirectorBot()
        bot.memory = self.memory
        notifier = NotificationHub()
        results: List[Dict[str, str]] = []

        to_reject_ids: List[str] = []
        if reject_id and str(reject_id).strip():
            to_reject_ids.append(str(reject_id).strip().upper())
        for row in self.memory.get_decisions_by_statuses(["RECHAZAR", "REJECT", "REJECTED_BY_USER", "NO"]):
            did = str(row.get("decision_id", "")).strip().upper()
            if did and did not in to_reject_ids:
                to_reject_ids.append(did)

        for did in to_reject_ids:
            msg_html = bot._cmd_rechazar(did)
            clean_msg = re.sub(r"<[^>]+>", "", msg_html)
            print(f"🗑️ {clean_msg}")
            results.append({"decision_id": did, "action": "REJECT", "result": clean_msg})

        to_approve_ids: List[str] = []
        if approve_id and str(approve_id).strip():
            to_approve_ids.append(str(approve_id).strip().upper())
        for row in self.memory.get_decisions_by_statuses(["APROBAR", "APPROVE", "APPROVED", "SI", "SÍ"]):
            did = str(row.get("decision_id", "")).strip().upper()
            if did and did not in to_approve_ids:
                to_approve_ids.append(did)

        for did in to_approve_ids:
            msg_html = bot._cmd_aprobar(did)
            clean_msg = re.sub(r"<[^>]+>", "", msg_html)
            # Break infinite 20-30m retry loop if approval execution failed while row still says APROBAR/PENDING
            cur_dec = self.memory.get_decision_by_id(did)
            cur_st = str((cur_dec or {}).get("status") or "").strip().upper()
            is_failed = clean_msg.lstrip().startswith(("❌", "⚠️")) or cur_st in (
                "APROBAR", "APPROVE", "APPROVED", "SI", "SÍ", "PENDING", "FAILED_EXECUTION",
            )
            if is_failed and cur_st in ("APROBAR", "APPROVE", "APPROVED", "SI", "SÍ", "PENDING"):
                self.memory.resolve_pending_decision(did, "FAILED_EXECUTION")
                cur_st = "FAILED_EXECUTION"
            icon_log = "❌" if is_failed else "⚡"
            print(f"{icon_log} {clean_msg}")
            results.append({
                "decision_id": did,
                "action": "APPROVE",
                "status": "FAILED_EXECUTION" if is_failed else "EXECUTED",
                "result": clean_msg,
            })
            if notify:
                subj = (
                    f"❌ Error procesando orden SEMI_AUTO [{did}] — Fantasy Champion v3"
                    if is_failed
                    else f"✅ Orden SEMI_AUTO procesada [{did}] — Fantasy Champion v3"
                )
                notifier.send_email(
                    subject=subj,
                    html_body=f"<div style='font-family:sans-serif;padding:16px;'><h3>{subj}</h3><p>{msg_html}</p></div>",
                    text_body=clean_msg,
                )
                notifier.send_telegram(msg_html, parse_mode="HTML")

        return results

    @staticmethod
    def _build_round_event_key(
        df_calendar: Optional[pd.DataFrame],
        jornada_num: int,
        trigger: str,
        next_kickoff_ts: Optional[pd.Timestamp] = None,
    ) -> str:
        """
        Builds canonical `Eventos_Jornada` key:
          - Standard single-cluster round: `J{jn}_{trigger}` (100% backwards-compatible).
          - Split multi-month round (e.g. Supercopa J23 with games in Dec & Feb, span >= 14d):
            `J{jn}_{YYYYMMDD}_{trigger}` so December's early games NEVER block February's main games!
        """
        base_key = f"J{int(jornada_num)}_{trigger}"
        if trigger == "POST_ROUND_SETTLEMENT" or next_kickoff_ts is None or df_calendar is None or df_calendar.empty:
            return base_key
        try:
            cal = df_calendar.copy()
            if "jornada_num" in cal.columns:
                j_ser = pd.to_numeric(cal["jornada_num"], errors="coerce")
            elif "jornada" in cal.columns:
                j_ser = pd.to_numeric(cal["jornada"].astype(str).str.extract(r"(\d+)")[0], errors="coerce")
            else:
                return base_key
            sub = cal[j_ser == int(jornada_num)]
            if len(sub) < 2 or "fecha_hora" not in sub.columns:
                return base_key
            dts = pd.to_datetime(sub["fecha_hora"].astype(str).str[:19], errors="coerce").dropna()
            if len(dts) >= 2 and (dts.max() - dts.min()).total_seconds() >= 14 * 86400:
                ko_str = pd.Timestamp(next_kickoff_ts).strftime("%Y%m%d")
                return f"J{int(jornada_num)}_{ko_str}_{trigger}"
        except Exception:
            pass
        return base_key

    def _ensure_full_warehouse_ready(self) -> None:
        """Hydrates full Google Sheets tables only when a tactical Autopilot cycle is actually about to execute."""
        view = StrictCausalDataView(db_path=self.db_path)
        today_iso = _now_local().date().isoformat()
        if GoogleSheetsConfig.ENABLED and (not view.all_dates or view.all_dates[-1] < today_iso):
            try:
                from src.tools.data_extraction.sync_local import sync_sheets_to_local
                print("☁️ Hidratando almacén completo desde Google Sheets antes de disparar Autopilot táctico...")
                sync_sheets_to_local(refresh_live_api=False)
            except Exception as e:
                print(f"⚠️ Aviso al hidratar almacén completo: {e}")

    def check_and_dispatch(
        self,
        now_ts: Optional[pd.Timestamp] = None,
        mode: Optional[str] = None,
        notify: bool = True,
        drain_telegram: bool = True,
        force_phase: Optional[str] = None,
        approve_id: Optional[str] = None,
        reject_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        # 0. Process any human-gated approvals/rejections from Google Sheets or workflow inputs
        approval_results = self.process_human_approvals(
            approve_id=approve_id,
            reject_id=reject_id,
            notify=notify,
        )

        # 1. Drain any pending Telegram messages if configured (uses Telegram API, 0 Biwenger calls unless message present)
        tg_processed = 0
        if drain_telegram:
            try:
                from src.tools.notifications.telegram_bot import TelegramDirectorBot
                bot = TelegramDirectorBot()
                if bot.token:
                    tg_processed = bot.poll_once(timeout_sec=1)
            except Exception as e_tg:
                print(f"⚠️ Dispatcher Telegram drain warning: {e_tg}")

        # 2. Check calendar phase & settled-round / strategy cadence locally (<0.1s, 0 API calls)
        view = StrictCausalDataView(db_path=self.db_path)
        phase = self.rules.resolve_round_phase(view.df_calendar, now_ts=now_ts)
        jn = phase.target_jornada_num

        # Detect newly settled round (`POST_ROUND_SETTLEMENT`) by settlement timestamp (NOT max(j_nums)!)
        # so an early-settled advanced round (e.g. Supercopa J23) NEVER blocks J15..J22 settlements.
        settled_jn = 0
        try:
            import sqlite3
            with sqlite3.connect(self.db_path) as conn:
                cols_pr = {r[1] for r in conn.execute("PRAGMA table_info(Primas_Jornadas)").fetchall()}
                if "Jornada" in cols_pr:
                    if "Fecha" in cols_pr:
                        df_pr = pd.read_sql("SELECT Jornada, MAX(Fecha) AS max_fecha FROM Primas_Jornadas GROUP BY Jornada", conn)
                    else:
                        df_pr = pd.read_sql("SELECT DISTINCT Jornada, '' AS max_fecha FROM Primas_Jornadas", conn)
                else:
                    df_pr = pd.DataFrame()
            if not df_pr.empty:
                ref_now = (
                    pd.Timestamp(now_ts).tz_convert("Europe/Madrid").tz_localize(None)
                    if (now_ts is not None and pd.Timestamp(now_ts).tzinfo is not None)
                    else (pd.Timestamp(now_ts) if now_ts is not None else pd.Timestamp.now(tz="Europe/Madrid").tz_localize(None))
                )
                recent_unfired: List[tuple] = []
                fallback_unfired: List[int] = []
                for _, pr_row in df_pr.iterrows():
                    raw_j = str(pr_row.get("Jornada") or "")
                    m_j = re.search(r"(\d+)", raw_j)
                    if not m_j:
                        continue
                    j_i = int(m_j.group(1))
                    if j_i <= 0 or self.memory.has_round_event_fired(f"J{j_i}_POST_ROUND_SETTLEMENT"):
                        continue
                    f_raw = str(pr_row.get("max_fecha") or "").strip()
                    f_ts = pd.to_datetime(f_raw, errors="coerce") if f_raw else pd.NaT
                    if pd.notna(f_ts):
                        if f_ts.tzinfo is not None:
                            f_ts = f_ts.tz_convert("Europe/Madrid").tz_localize(None)
                        age_days = (ref_now - f_ts).total_seconds() / 86400.0
                        if -0.5 <= age_days <= 3.5:
                            recent_unfired.append((f_ts, j_i))
                    else:
                        fallback_unfired.append(j_i)
                if recent_unfired:
                    recent_unfired.sort(key=lambda x: x[0], reverse=True)
                    cand_ts, cand_j = recent_unfired[0]
                    # Avoid redundant POST_ROUND_SETTLEMENT if today's MORNING_FULL already ran AFTER payout!
                    morning_ev = self.memory.get_round_event(f"{ref_now.strftime('%Y-%m-%d')}_MORNING_FULL")
                    skip_redundant = False
                    if morning_ev is not None:
                        m_exec = pd.to_datetime(morning_ev.get("executed_at"), errors="coerce")
                        if pd.notna(m_exec):
                            if m_exec.tzinfo is not None:
                                m_exec = m_exec.tz_convert("Europe/Madrid").tz_localize(None)
                            if m_exec >= cand_ts:
                                skip_redundant = True
                        elif cand_ts.date() < ref_now.date():
                            skip_redundant = True
                    if not skip_redundant:
                        settled_jn = int(cand_j)
                elif fallback_unfired:
                    settled_jn = max(fallback_unfired)
        except Exception:
            settled_jn = 0

        # Resolve strategy-driven clause timing mode (`IMMEDIATE | PRE_LOCK_SURGICAL | HYBRID`)
        timing_mode = StrategySettings.CLAUSE_TIMING_MODE
        try:
            from src.tools.strategy_engine.llm_supervisor import LLMStrategicSupervisor
            sup_state = LLMStrategicSupervisor.load_persisted_state(memory_ledger=self.memory)
            sup_timing = str((sup_state.get("overrides") or {}).get("clause_timing_preference", "AUTO")).upper()
            if sup_timing in ("IMMEDIATE", "PRE_LOCK_SURGICAL", "HYBRID"):
                timing_mode = sup_timing
        except Exception:
            pass

        chosen_trigger: Optional[str] = force_phase
        chosen_jn = jn
        if not chosen_trigger:
            if not phase.is_schedule_placeholder:
                if phase.in_final_lineup_guard_window:
                    k_fl = self._build_round_event_key(view.df_calendar, jn, "FINAL_LINEUP_GUARD", phase.next_kickoff_ts)
                    if not self.memory.has_round_event_fired(k_fl):
                        chosen_trigger = "FINAL_LINEUP_GUARD"
                elif phase.in_pre_kickoff_solvency_window:
                    k_ps = self._build_round_event_key(view.df_calendar, jn, "PRE_KICKOFF_SOLVENCY", phase.next_kickoff_ts)
                    if not self.memory.has_round_event_fired(k_ps):
                        chosen_trigger = "PRE_KICKOFF_SOLVENCY"
                elif phase.in_pre_clause_lock_window and timing_mode in ("PRE_LOCK_SURGICAL", "HYBRID", "IMMEDIATE"):
                    k_pc = self._build_round_event_key(view.df_calendar, jn, "PRE_CLAUSE_LOCK", phase.next_kickoff_ts)
                    if not self.memory.has_round_event_fired(k_pc):
                        chosen_trigger = "PRE_CLAUSE_LOCK"
            if not chosen_trigger and settled_jn >= 1 and phase.active_in_progress_jornada is None:
                if not self.memory.has_round_event_fired(f"J{settled_jn}_POST_ROUND_SETTLEMENT"):
                    chosen_trigger = "POST_ROUND_SETTLEMENT"
                    chosen_jn = settled_jn

        if not chosen_trigger:
            self.memory.reconcile_pending_decisions(
                clauses_open=bool(phase.clauses_open),
                now_ts=(now_ts.to_pydatetime().replace(tzinfo=None) if now_ts is not None else None),
            )
            return {
                "triggered": False,
                "approvals_processed": approval_results,
                "telegram_messages_processed": tg_processed,
                "phase": phase.to_dict(),
                "clause_timing_mode": timing_mode,
                "reason": "Outside tactical windows or already executed for this round.",
            }

        event_key = self._build_round_event_key(view.df_calendar, chosen_jn, chosen_trigger, phase.next_kickoff_ts)
        eff_mode = mode or StrategySettings.AUTOPILOT_MODE
        print(f"⚡ Ventana táctica activa detectada: {event_key} (Kickoff J{jn}: {phase.next_kickoff_ts}) -> Disparando Autopilot ({eff_mode})...")

        # Hydrate full warehouse BEFORE any pre-lock sleep so Sheets sync never eats into the final clause window!
        t_hydrate_start = time.time()
        self._ensure_full_warehouse_ready()
        hydrate_elapsed = time.time() - t_hydrate_start

        # Surgical pre-clause precision wait: inside the final 60 minutes before the 48h clause lock,
        # sleep cleanly until T_clause_lock - 180s so offensive/emergency clauses execute right before lockout
        # (minimal retaliation margin while leaving 3 full minutes for FastDelta + MILP + pay_clause + set_lineup).
        if chosen_trigger == "PRE_CLAUSE_LOCK" and eff_mode != "DRY_RUN" and not GeneralSettings.DRY_RUN and force_phase is None:
            sec_to_lock = max(0.0, float(phase.hours_to_clause_lock) * 3600.0 - hydrate_elapsed)
            if 200.0 < sec_to_lock <= 3660.0:
                wait_s = sec_to_lock - 180.0
                print(f"⏳ Precisión PRE_CLAUSE_LOCK: esperando {wait_s:.0f}s hasta T_cierre - 180s para evitar represalias...")
                time.sleep(wait_s)

        from src.tools.strategy_engine.autopilot import AutopilotRunner
        runner = AutopilotRunner(
            mode=eff_mode,
            db_path=self.db_path,
            trigger_phase=chosen_trigger,
            use_live_delta=True,
        )
        summary = runner.execute_cycle(generate_briefing=True, send_notifications=notify)

        if chosen_trigger != "MORNING_FULL" and not runner.dry_run and eff_mode != "DRY_RUN" and not GeneralSettings.DRY_RUN:
            self.memory.mark_round_event_fired(
                event_key=event_key,
                jornada_num=chosen_jn,
                trigger_type=chosen_trigger,
                status="OK",
                summary=f"Modo={eff_mode} | SaldoProy={summary.get('projected_cash')} | XI={summary['plan']['lineup']['formation']}",
            )
        return {
            "triggered": True,
            "event_key": event_key,
            "trigger_phase": chosen_trigger,
            "approvals_processed": approval_results,
            "telegram_messages_processed": tg_processed,
            "phase": phase.to_dict(),
            "autopilot_summary": summary,
        }


def main():
    parser = argparse.ArgumentParser(description="Fantasy Champion v3 — Dynamic Calendar Pulse Dispatcher")
    parser.add_argument("--mode", default=None, choices=["DRY_RUN", "SEMI_AUTO", "FULL_AUTO"])
    parser.add_argument(
        "--force-phase",
        default=None,
        choices=["MORNING_FULL", "POST_ROUND_SETTLEMENT", "PRE_CLAUSE_LOCK", "PRE_KICKOFF_SOLVENCY", "FINAL_LINEUP_GUARD"],
    )
    parser.add_argument("--approve-id", default=None, help="Immediately approve & execute a SEMI_AUTO pending decision ID")
    parser.add_argument("--reject-id", default=None, help="Immediately reject a SEMI_AUTO pending decision ID")
    parser.add_argument("--check-morning-done", action="store_true", help="Print ALREADY_DONE if today's MORNING_FULL already succeeded")
    parser.add_argument("--no-notify", action="store_true", help="Disable Email/Telegram push")
    parser.add_argument("--no-telegram-drain", action="store_true", help="Skip draining incoming Telegram messages")
    args = parser.parse_args()

    dispatcher = DynamicRoundDispatcher()
    if args.check_morning_done:
        today_key = f"{_now_local().date().isoformat()}_MORNING_FULL"
        if dispatcher.memory.has_round_event_fired(today_key):
            print("ALREADY_DONE")
        else:
            print("NEEDS_RUN")
        return

    res = dispatcher.check_and_dispatch(
        mode=args.mode,
        notify=(not args.no_notify),
        drain_telegram=(not args.no_telegram_drain),
        force_phase=args.force_phase,
        approve_id=args.approve_id,
        reject_id=args.reject_id,
    )
    if res["triggered"]:
        print(f"✅ Disparador ejecutado: {res['event_key']}")
    else:
        p = res["phase"]
        print(
            f"💤 Pulso sin ventana activa (J{p['target_jornada_num']} · {p['phase_name']} · "
            f"Kickoff en {p['hours_to_kickoff']}h · Aprobaciones={len(res.get('approvals_processed', []))} · "
            f"Telegram msgs={res['telegram_messages_processed']})."
        )


if __name__ == "__main__":
    main()
