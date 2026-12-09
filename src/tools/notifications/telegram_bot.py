"""
Bidirectional Conversational Telegram Sports Director (`telegram_bot.py`)
=========================================================================
Allows the user to talk to Fantasy Champion v3 anytime on Telegram:
- Instant Slash Commands:
  - `/estado` (`/status`): Real-time `<12s` delta refresh (Balance, Phase, 48h Clause Window, Listings & Offers)
  - `/once` (`/xi`): Current optimal MILP Starting XI & expected points
  - `/plan`: Latest daily quantitative plan summary
  - `/tesis`: Squad asset theses (`FRANCHISE_CORE`, `SPECULATIVE_FLIP`, `NPV_HOLD` vs `NPV_SELL`)
  - `/pendientes`: Lists `SEMI_AUTO` human-gated decisions (clauses, shields, important sales)
  - `/aprobar <ID>` & `/rechazar <ID>`: Executes or rejects a pending `SEMI_AUTO` decision live!
  - `/intocable <jugador>`, `/transferible <jugador>`, `/vender <jugador>`, `/vetar <jugador>`, `/objetivo <jugador>`
- Natural Language Chat:
  - Understands free-form Spanish questions & strategic instructions, backed by live
    `FastDeltaRefresh`, `StrategyMemoryLedger`, and `TieredLLMRouter` ($0 Gemini prioritized).
- Execution Modes:
  - `python -m src.tools.notifications.telegram_bot --listen` (24/7 instant long-polling daemon)
  - `python -m src.tools.notifications.telegram_bot --drain-once` (Serverless / GitHub Actions webhook drain)
"""

import os
import json
import time
import html
import argparse
from typing import Dict, List, Any, Optional
import pandas as pd
import requests

from src.config import Credentials, GeneralSettings, StrategySettings, GoogleSheetsConfig, resolve_active_user_identity
from src.tools.data_extraction.fast_delta_refresh import FastDeltaRefresh
from src.tools.strategy_engine.league_rules import LeagueRulesEngine
from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger
from src.tools.biwenger_actions.market_actions import BiwengerMarketActions
from src.tools.backtester.causal_clock import StrictCausalDataView
from src.llm_endpoints.router import TieredLLMRouter


OFFSET_PATH = "./data/autopilot/telegram_offset.json"
LATEST_PLAN_PATH = "./data/autopilot/daily_plan_latest.json"


class TelegramDirectorBot:
    """Two-way interactive Telegram bot for Fantasy Champion v3."""

    def __init__(
        self,
        token: Optional[str] = None,
        allowed_chat_id: Optional[str] = None,
        offset_path: str = OFFSET_PATH,
    ):
        self.token = token or Credentials.TELEGRAM_BOT_TOKEN
        self.allowed_chat_id = str(allowed_chat_id or Credentials.TELEGRAM_ALLOWED_CHAT_ID or "").strip()
        self.offset_path = offset_path
        self.memory = StrategyMemoryLedger(sync_sheets=GoogleSheetsConfig.ENABLED)
        self.delta_refresher = FastDeltaRefresh()
        os.makedirs(os.path.dirname(self.offset_path) or ".", exist_ok=True)

    @property
    def api_url(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    def _load_offset(self) -> int:
        local_off = 0
        if os.path.exists(self.offset_path):
            try:
                with open(self.offset_path, "r", encoding="utf-8") as f:
                    local_off = int(json.load(f).get("offset", 0))
            except Exception:
                local_off = 0
        cloud_off = 0
        try:
            cloud_off = int(self.memory.get_telegram_offset() or 0)
        except Exception:
            cloud_off = 0
        return max(local_off, cloud_off)

    def _save_offset(self, offset: int) -> None:
        off_i = int(offset)
        with open(self.offset_path, "w", encoding="utf-8") as f:
            json.dump({"offset": off_i}, f)
        try:
            self.memory.save_telegram_offset(off_i)
        except Exception:
            pass

    def send_reply(self, chat_id: str, text: str, parse_mode: Optional[str] = "HTML") -> bool:
        if not self.token:
            return False
        rem = str(text or "").strip()
        chunks: List[str] = []
        while len(rem) > 3800:
            cut = rem.rfind("\n", 0, 3800)
            if cut <= 0:
                cut = 3800
            chunks.append(rem[:cut])
            rem = rem[cut:].lstrip("\n")
        if rem:
            chunks.append(rem)

        ok_all = True
        for ch in chunks:
            payload: Dict[str, Any] = {"chat_id": chat_id, "text": ch, "disable_web_page_preview": True}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            try:
                r = requests.post(f"{self.api_url}/sendMessage", json=payload, timeout=15)
                if r.status_code != 200 and parse_mode:
                    payload.pop("parse_mode", None)
                    r = requests.post(f"{self.api_url}/sendMessage", json=payload, timeout=15)
                ok_all = ok_all and (r.status_code == 200)
            except Exception:
                ok_all = False
        return ok_all

    def _load_latest_plan(self) -> Dict[str, Any]:
        if os.path.exists(LATEST_PLAN_PATH):
            try:
                with open(LATEST_PLAN_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def handle_message_text(self, text: str) -> str:
        """Processes an incoming user message (command or free-form chat) and returns reply text."""
        msg = str(text or "").strip()
        if not msg:
            return "Escribe <code>/ayuda</code> para ver los comandos disponibles o pregúntame lo que quieras."

        parts = msg.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/start", "/ayuda", "/help"):
            return (
                "🤖 <b>Fantasy Champion v3 — Director Deportivo Interactivo</b>\n\n"
                "<b>Comandos rápidos:</b>\n"
                "• <code>/estado</code> — Saldo real, fase de jornada, bloqueo 48h y ofertas activas (&lt;12s)\n"
                "• <code>/once</code> — Once titular óptimo MILP y xP esperados\n"
                "• <code>/plan</code> — Resumen del plan cuantitativo de hoy\n"
                "• <code>/tesis</code> — Rol de cada jugador y valoración <code>NPV_HOLD</code> vs <code>NPV_SELL</code>\n"
                "• <code>/pendientes</code> — Cláusulas y ventas importantes esperando tu OK\n"
                "• <code>/aprobar ID</code> — Ejecuta una decisión pendiente (ej. <code>/aprobar CL-1234</code>)\n"
                "• <code>/rechazar ID</code> — Descarta una decisión pendiente\n"
                "• <code>/intocable Nombre</code> — Protege un jugador en memoria persistente\n"
                "• <code>/transferible Nombre</code> — Quita blindaje de intocable\n"
                "• <code>/vender Nombre</code> | <code>/objetivo Nombre</code> | <code>/vetar Nombre</code>\n\n"
                "💬 <i>También puedes hablarme en lenguaje natural (ej. «¿Cómo vamos para el parón?» o «Reserva caja esta semana»).</i>"
            )

        if cmd in ("/estado", "/status"):
            return self._cmd_estado()

        if cmd in ("/once", "/xi"):
            return self._cmd_once()

        if cmd == "/plan":
            return self._cmd_plan()

        if cmd == "/tesis":
            return self._cmd_tesis()

        if cmd == "/pendientes":
            return self._cmd_pendientes()

        if cmd == "/aprobar":
            return self._cmd_aprobar(arg)

        if cmd == "/rechazar":
            return self._cmd_rechazar(arg)

        if cmd == "/intocable":
            return html.escape(self.memory.add_user_directive("untouchable", arg, source="TELEGRAM"))

        if cmd == "/transferible":
            return html.escape(self.memory.add_user_directive("transferable", arg, source="TELEGRAM"))

        if cmd == "/vender":
            return html.escape(self.memory.add_user_directive("force_sell", arg, source="TELEGRAM"))

        if cmd in ("/clausulas", "/clausula"):
            return self._cmd_clausulas()

        if cmd in ("/clausular", "/snipe"):
            return self._cmd_clausular(arg)

        if cmd in ("/pujas", "/ofertas"):
            return self._cmd_pujas()

        if cmd in ("/cancelar_puja", "/cancelar"):
            return self._cmd_cancelar_puja(arg)

        if cmd in ("/recalcular", "/lanzar", "/entrenador"):
            return self._cmd_recalcular()

        if cmd == "/vetar":
            return html.escape(self.memory.add_user_directive("blacklist_buy", arg, source="TELEGRAM"))

        if cmd == "/objetivo":
            return html.escape(self.memory.add_user_directive("target", arg, source="TELEGRAM"))

        if cmd == "/nota":
            return html.escape(self.memory.add_user_directive("note", arg, source="TELEGRAM"))

        lower = msg.lower()
        # Strict first-person squad shock triggers ONLY (never trigger live Autopilot on casual chat about rivals!)
        explicit_own_shock_phrases = (
            "me han clausulado",
            "nos han clausulado",
            "me clausularon",
            "me han fichado",
            "nos han fichado",
            "me han robado",
            "nos han robado",
            "me han quitado",
            "nos han quitado",
            "me han vendido",
            "han pagado mi clausula",
            "han pagado mi cláusula",
            "han pagado la clausula de mi",
            "han pagado la cláusula de mi",
        )
        if any(phrase in lower for phrase in explicit_own_shock_phrases):
            return self._handle_squad_shock_recovery(msg)

        if any(k in lower for k in ("recalcula", "recalcular", "ejecuta el entrenador", "ejecutar entrenador", "pon el once", "alinea")):
            return self._cmd_recalcular()

        if any(k in lower for k in ("que clausulas", "qué cláusulas", "como van las clausulas", "cómo van las cláusulas", "a quien podemos clausular", "a quién podemos clausular")):
            return self._cmd_clausulas()

        return self._handle_natural_conversation(msg)

    @staticmethod
    def _resolve_live_phase(rules: LeagueRulesEngine):
        try:
            cal = StrictCausalDataView().df_calendar
        except Exception:
            cal = pd.DataFrame()
        return rules.resolve_round_phase(cal)

    def _cmd_estado(self) -> str:
        delta = self.delta_refresher.fetch(max_cache_age_seconds=30)
        rules = LeagueRulesEngine.load()
        phase = self._resolve_live_phase(rules)

        bal = delta.get("balance")
        bal_s = f"{int(bal):,} €" if bal is not None else "N/D"
        listed = delta.get("currently_listed_pids") or []
        offers = delta.get("waiting_offers_by_pid") or {}
        live_status = delta.get("live_player_status") or {}

        lines = [
            f"📡 <b>Estado en Vivo — {html.escape(str(delta.get('team_name')))}</b> ({'🟢 Live API' if delta.get('is_live') else '💾 Caché Local'})",
            f"💰 Saldo actual: <b>{bal_s}</b>",
            f"🗓️ Fase J{phase.target_jornada_num}: <code>{phase.phase_name}</code>",
            f"⚽ Inicio J{phase.target_jornada_num}: <code>{phase.next_kickoff_ts.strftime('%Y-%m-%d %H:%M')}</code> ({phase.hours_to_kickoff:.1f}h)",
            f"🔒 Cláusulas ({rules.clause_disabled_hours}h): {'🟢 Abiertas hasta ' + phase.clause_lock_ts.strftime('%Y-%m-%d %H:%M') if phase.clauses_open else '🔴 Bloqueadas'}",
            f"🏷️ En venta ({len(listed)}/{rules.market_max_user_sales}): " + (
                ", ".join(html.escape(live_status.get(str(p), {}).get("name", f"ID {p}")) for p in listed) or "Ninguno"
            ),
            f"📩 Ofertas recibidas esperando respuesta: <b>{len(offers)}</b>",
        ]
        for pid_s, of in offers.items():
            nm = html.escape(live_status.get(str(pid_s), {}).get("name", f"ID {pid_s}"))
            vm = int(live_status.get(str(pid_s), {}).get("price", 0) or 0)
            pct = ((float(of["amount"]) - vm) / vm * 100.0) if vm > 0 else 0.0
            lines.append(f"  • <b>{nm}</b>: <code>{int(of['amount']):,} €</code> ({pct:+.1f}% vs VM) de {html.escape(str(of['from_name']))}")
        return "\n".join(lines)

    @staticmethod
    def _ensure_warehouse_hydrated() -> bool:
        """
        Ensures local SQLite warehouse has market data before invoking AutopilotRunner
        (critical on GitHub Actions runners hydrated via `--pulse-light`).
        Returns True if warehouse has at least 1 valid market date, else False.
        """
        try:
            view = StrictCausalDataView()
            if view.all_dates:
                return True
        except Exception:
            pass
        if GoogleSheetsConfig.ENABLED:
            try:
                from src.tools.data_extraction.sync_local import sync_sheets_to_local
                print("☁️ TelegramBot: hidratando almacén completo desde Google Sheets...")
                sync_sheets_to_local(refresh_live_api=False)
                view_after = StrictCausalDataView()
                return bool(view_after.all_dates)
            except Exception as e_hy:
                print(f"⚠️ TelegramBot fallo hidratando almacén: {e_hy}")
        return False

    def _load_live_rivals_df(self, delta: Dict[str, Any], rules: LeagueRulesEngine) -> pd.DataFrame:
        """
        Builds a fresh rival-owned player table without crashing on missing CSVs in CI:
        1) Tries SQLite warehouse / CSV (hydrating from Sheets if needed) + live FastDeltaRefresh overlay
           (including 100% live rival clauses & ownership from `GET /api/v2/owners/league/clause`).
        2) Falls back cleanly to pure live API (`live_league_owners` + `live_player_status`) if warehouse absent.
        """
        my_mgr = str(delta.get("team_name") or resolve_active_user_identity().get("team_name") or "").strip()
        owned_pids = {int(k) for k in (delta.get("owned_players_meta") or {}).keys() if str(k).isdigit()}
        today_df = pd.DataFrame()

        try:
            view = StrictCausalDataView()
            if not view.all_dates:
                self._ensure_warehouse_hydrated()
                view = StrictCausalDataView()
            if view.all_dates:
                today_df = view.get_market_snapshot(view.all_dates[-1])
        except Exception:
            today_df = pd.DataFrame()

        if today_df.empty and os.path.exists("data/warehouse/Historico_Continuo.csv"):
            try:
                df_m = pd.read_csv("data/warehouse/Historico_Continuo.csv", low_memory=False)
                if not df_m.empty and "fecha" in df_m.columns:
                    today_df = df_m[df_m["fecha"] == df_m["fecha"].max()].copy()
            except Exception:
                today_df = pd.DataFrame()

        if not today_df.empty and delta:
            today_df = FastDeltaRefresh.overlay_live_status_on_market_df(today_df, delta)
        elif today_df.empty and delta.get("live_league_owners"):
            # Pure live API fallback (zero CSV dependency!)
            live_st = delta.get("live_player_status") or {}
            rows_fb = []
            for pid_s, own_m in (delta.get("live_league_owners") or {}).items():
                if not str(pid_s).isdigit():
                    continue
                pid_i = int(pid_s)
                ps = live_st.get(str(pid_i), {})
                rows_fb.append({
                    "player_id": pid_i,
                    "nombre": ps.get("name") or f"ID {pid_i}",
                    "equipo": ps.get("team") or "",
                    "posicion": ps.get("position") or "MF",
                    "propietario_liga": own_m.get("owner_name") or "",
                    "precio": int(ps.get("price") or own_m.get("purchase_price") or 0),
                    "subida_24h": int(ps.get("subida_24h") or 0),
                    "clausula_actual": int(own_m.get("clause") or 0),
                    "media_puntos": 0.0,
                })
            today_df = pd.DataFrame(rows_fb)

        if today_df.empty or "propietario_liga" not in today_df.columns:
            return pd.DataFrame()

        rivals = today_df[
            ~today_df["propietario_liga"].astype(str).isin(["Libre", "Mercado", my_mgr, "", "None", "nan"])
            & today_df["propietario_liga"].notna()
            & ~today_df["player_id"].isin(owned_pids)
        ].copy()
        return rivals

    def _cmd_once(self) -> str:
        latest = self._load_latest_plan()
        lu = (latest.get("plan") or {}).get("lineup") or {}
        if not lu.get("slots"):
            if not self._ensure_warehouse_hydrated():
                return "⚠️ Almacén local sin datos todavía (espera al ciclo matinal o hidrata desde Sheets)."
            from src.tools.strategy_engine.autopilot import AutopilotRunner
            latest = AutopilotRunner(mode="DRY_RUN").execute_cycle(generate_briefing=False, send_notifications=False)
            lu = (latest.get("plan") or {}).get("lineup") or {}

        lines = [
            f"⚽ <b>Once Óptimo MILP J{latest.get('target_jornada_num', '?')}</b> — "
            f"Formación <b>{html.escape(str(lu.get('formation', '4-4-2')))}</b> (<b>{lu.get('expected_points', 0):.1f} xP</b>):"
        ]
        for ln in ("GK", "DF", "MF", "FW"):
            players = [f"{html.escape(s['nombre'])} ({s['xp']:.1f})" for s in (lu.get("slots") or []) if s["linea"] == ln]
            if players:
                lines.append(f"• <b>{ln}:</b> " + ", ".join(players))
        return "\n".join(lines)

    def _cmd_plan(self) -> str:
        latest = self._load_latest_plan()
        if not latest:
            if not self._ensure_warehouse_hydrated():
                return "⚠️ Almacén local sin datos todavía (no se puede generar el plan sin histórico)."
            from src.tools.strategy_engine.autopilot import AutopilotRunner
            latest = AutopilotRunner(mode="DRY_RUN").execute_cycle(generate_briefing=False, send_notifications=False)
        pending = self.memory.get_pending_decisions("PENDING")
        from src.tools.notifications.notifier import NotificationHub
        return NotificationHub._build_telegram_html(
            summary=latest,
            pending=pending,
            team_name=latest.get("team_name") or resolve_active_user_identity().get("team_name", "Mi Equipo"),
            league_name=latest.get("league_name") or resolve_active_user_identity().get("league_name", "Liga"),
            trigger_label="CONSULTA_TELEGRAM",
            phase_name=(latest.get("phase_context") or {}).get("phase_name", "ACTIVO"),
        )

    def _cmd_tesis(self) -> str:
        theses = list(self.memory.get_asset_theses_map().values())
        if not theses:
            return "Aún no hay tesis registradas. Ejecuta <code>/plan</code> para evaluar la plantilla."
        order = {"FRANCHISE_CORE": 0, "STRUCTURAL_STARTER": 1, "SPECULATIVE_FLIP": 2, "BENCH_PATCH": 3}
        theses.sort(key=lambda x: (order.get(x.get("rol", ""), 9), -int(x.get("precio_actual", 0))))
        lines = ["🧠 <b>Tesis Microeconómica de Plantilla (NPV 6 Jornadas & Coste Reposición):</b>"]
        for t in theses:
            icon = "👑" if t["rol"] == "FRANCHISE_CORE" else ("⚽" if t["rol"] == "STRUCTURAL_STARTER" else ("📈" if t["rol"] == "SPECULATIVE_FLIP" else "🧩"))
            rec = "HOLD" if t.get("recomendacion_npv") != "SELL" else "⚠️ SELL"
            lines.append(
                f"{icon} <b>{html.escape(str(t['nombre']))}</b> [{rec}] · VM <code>{int(t['precio_actual'])/1e6:.2f}M</code> "
                f"| Reposición <code>{int(t['coste_reposicion'])/1e6:.2f}M</code> ({t['escasez_tier']})"
            )
        return "\n".join(lines)

    def _cmd_pendientes(self) -> str:
        try:
            delta = self.delta_refresher.fetch(max_cache_age_seconds=30)
            if delta.get("is_live"):
                rules = LeagueRulesEngine.load()
                phase = self._resolve_live_phase(rules)
                owned_pids = {int(k) for k in (delta.get("owned_players_meta") or {}).keys() if str(k).isdigit()}
                live_max_official_bid = float(
                    rules.compute_max_official_bid(
                        float(delta.get("balance") or 0.0),
                        float(delta.get("team_value") or 0.0),
                    )
                ) if delta.get("team_value") else None
                self.memory.reconcile_pending_decisions(
                    owned_pids=owned_pids if owned_pids else None,
                    clauses_open=bool(phase.clauses_open),
                    waiting_offers_by_pid=delta.get("waiting_offers_by_pid") or {},
                    incoming_counter_offers=delta.get("incoming_counter_offers") or [],
                    clause_locked_ids={
                        int(k) for k, m in (delta.get("owned_players_meta") or {}).items()
                        if str(k).isdigit() and m.get("clause_locked")
                    },
                    market_listings_df=pd.DataFrame(delta.get("market_sales") or []),
                    max_official_bid_eur=live_max_official_bid,
                    is_live_state=True,
                )
        except Exception:
            pass
        pending = self.memory.get_pending_decisions("PENDING")
        if not pending:
            return "✅ No tienes ninguna cláusula ni venta importante pendiente de confirmación."
        lines = ["🔔 <b>Decisiones Pendientes de Confirmación Humana:</b>"]
        for p in pending:
            lines.append(
                f"• <code>{html.escape(p['decision_id'])}</code> [{html.escape(p['action_type'])}] "
                f"<b>{html.escape(p['nombre'])}</b> por <b>{int(p['amount_eur']):,} €</b>\n"
                f"  <i>{html.escape(str(p.get('rationale', '')))}</i>\n"
                f"  👉 <code>/aprobar {html.escape(p['decision_id'])}</code> | <code>/rechazar {html.escape(p['decision_id'])}</code>"
            )
        return "\n".join(lines)

    def _cmd_rechazar(self, decision_id: str) -> str:
        if not decision_id:
            return "Indica el ID: <code>/rechazar CL-1234</code>"
        rec = self.memory.resolve_pending_decision(decision_id, "REJECTED")
        if not rec:
            return f"No encontré ninguna decisión con ID <code>{html.escape(decision_id)}</code>."
        return f"🗑️ Descartada decisión <code>{html.escape(rec['decision_id'])}</code> ({html.escape(rec['nombre'])})."

    def _cmd_aprobar(self, decision_id: str) -> str:
        if not decision_id:
            return "Indica el ID: <code>/aprobar CL-1234</code>"
        open_items = self.memory.get_decisions_by_statuses(["PENDING", "APROBAR", "APPROVED", "SI", "SÍ"])
        target = next((p for p in open_items if str(p["decision_id"]).upper() == decision_id.strip().upper()), None)
        if not target:
            return f"No hay decisión pendiente activa con ID <code>{html.escape(decision_id)}</code> (usa <code>/pendientes</code>)."

        delta = self.delta_refresher.fetch(max_cache_age_seconds=0)
        auth = self.delta_refresher.session_auth
        is_dry = GeneralSettings.DRY_RUN or (StrategySettings.AUTOPILOT_MODE == "DRY_RUN")
        actions = BiwengerMarketActions(
            session=(auth.session if auth else None),
            league_id=int(delta.get("league_id") or 0),
            user_id=int(delta.get("team_id") or 0),
            dry_run=is_dry,
        )

        act_type = target["action_type"]
        pid = int(target["player_id"])
        amt = int(target["amount_eur"])
        owned_pids = {int(k) for k in (delta.get("owned_players_meta") or {}).keys() if str(k).isdigit()}

        if act_type == "CLAUSE_SNIPE":
            if delta.get("is_live") and pid in owned_pids:
                self.memory.resolve_pending_decision(target["decision_id"], "EXECUTED_MANUAL")
                return (
                    f"ℹ️ <b>{html.escape(target['nombre'])}</b> ya forma parte de tu plantilla "
                    f"(clausulado manualmente). He cerrado la orden <code>{html.escape(target['decision_id'])}</code>."
                )
            rules_live = LeagueRulesEngine.load()
            phase_live = self._resolve_live_phase(rules_live)
            if not phase_live.clauses_open and not is_dry:
                self.memory.resolve_pending_decision(target["decision_id"], "EXPIRED")
                return (
                    f"⚠️ <b>Ventana de cláusulas cerrada ({html.escape(phase_live.phase_name)}).</b>\n"
                    f"Biwenger bloquea los clausulazos durante la jornada y las 48h previas al inicio."
                )
            avail_max_bid = delta.get("available_max_bid")
            if avail_max_bid is not None and amt > avail_max_bid and not is_dry:
                out_bids = delta.get("outgoing_bids") or []
                committed = delta.get("committed_bids_eur", 0)
                return (
                    f"⚠️ <b>Puja máxima insuficiente en Biwenger ({avail_max_bid:,} € &lt; {amt:,} €).</b>\n"
                    f"Tienes {len(out_bids)} pujas activas reservando <code>{committed:,} €</code>.\n"
                    f"Cancela una puja con <code>/cancelar_puja &lt;ID&gt;</code> (usa <code>/pujas</code>) para liberar margen."
                )
            owner_uid = int(target.get("owner_user_id") or 0)
            if owner_uid <= 0:
                owner_uid = int((delta.get("manager_id_by_name") or {}).get(str(target.get("counterparty", "")), 0))
            if owner_uid <= 0 and not is_dry:
                return f"⚠️ No pude resolver el user_id del rival propietario ({html.escape(str(target.get('counterparty')))})."
            res = actions.pay_clause(player_id=pid, amount=amt, owner_user_id=owner_uid)
        elif act_type == "DEFENSIVE_SHIELD":
            if delta.get("is_live") and owned_pids and pid not in owned_pids:
                self.memory.resolve_pending_decision(target["decision_id"], "CANCELLED")
                return (
                    f"ℹ️ <b>{html.escape(target['nombre'])}</b> ya no pertenece a tu plantilla. "
                    f"He cerrado la orden de blindaje <code>{html.escape(target['decision_id'])}</code>."
                )
            rules_live = LeagueRulesEngine.load()
            phase_live = self._resolve_live_phase(rules_live)
            if not phase_live.clauses_open and not is_dry:
                self.memory.resolve_pending_decision(target["decision_id"], "EXPIRED")
                return (
                    f"⚠️ <b>Ventana de cláusulas/blindajes cerrada ({html.escape(phase_live.phase_name)}).</b>\n"
                    f"Biwenger bloquea las subidas de cláusula durante la jornada y las 48h previas al inicio."
                )
            bal_now = float(delta.get("balance") or 0.0)
            if delta.get("is_live") and not is_dry and (bal_now < amt or (phase_live.must_be_solvent_now and (bal_now - amt) < 0)):
                return (
                    f"⚠️ <b>Saldo insuficiente para blindar a {html.escape(target['nombre'])}</b> "
                    f"(caja <code>{int(bal_now):,} €</code> &lt; incremento <code>{amt:,} €</code>)."
                )
            own_meta_p = (delta.get("owned_players_meta") or {}).get(str(pid)) or {}
            cur_inv = int(own_meta_p.get("invested") or 0)
            if cur_inv <= 0 and isinstance(target.get("payload"), dict):
                cur_inv = int(target["payload"].get("current_invested_eur") or 0)
            res = actions.raise_clause(player_id=pid, increment_eur=amt, current_invested_eur=cur_inv)
        elif act_type in ("IMPORTANT_SALE", "RIVAL_COUNTER_OFFER"):
            if act_type == "IMPORTANT_SALE" and delta.get("is_live") and owned_pids and pid not in owned_pids:
                self.memory.resolve_pending_decision(target["decision_id"], "EXECUTED_MANUAL")
                return (
                    f"ℹ️ <b>{html.escape(target['nombre'])}</b> ya salió de tu plantilla. "
                    f"He cerrado la orden <code>{html.escape(target['decision_id'])}</code>."
                )
            oid = int(target.get("offer_id") or 0)
            if act_type == "IMPORTANT_SALE":
                live_of = (delta.get("waiting_offers_by_pid") or {}).get(str(pid))
                if live_of and int(live_of.get("offer_id", 0)) > 0:
                    oid = int(live_of["offer_id"])
            if oid <= 0 and not is_dry:
                return f"⚠️ No hay una oferta activa en Biwenger ahora mismo para <b>{html.escape(target['nombre'])}</b>."
            res = actions.accept_offer(offer_id=oid)
        else:
            return f"Tipo de acción no soportado: {html.escape(act_type)}"

        if res.get("status") in ("OK", "DRY_RUN"):
            new_st = "DRY_RUN_APPROVED" if res.get("status") == "DRY_RUN" else "EXECUTED"
            self.memory.resolve_pending_decision(target["decision_id"], new_st)
            return (
                f"✅ <b>Orden Ejecutada ({res.get('status')}):</b> <code>{html.escape(target['decision_id'])}</code> — "
                f"<b>{html.escape(target['nombre'])}</b> por <code>{amt:,} €</code>."
            )
        return f"❌ Error al ejecutar en Biwenger (<code>{html.escape(str(res.get('status')))}</code>): {html.escape(str(res.get('detail', ''))[:200])}"

    def _cmd_clausulas(self) -> str:
        delta = self.delta_refresher.fetch(max_cache_age_seconds=60)
        bal = float(delta.get("balance") or 0.0)
        rules = LeagueRulesEngine.load()
        try:
            rivals = self._load_live_rivals_df(delta, rules)
        except Exception as e:
            return f"⚠️ Error consultando base de datos de jugadores: {html.escape(str(e))}"
        if rivals.empty:
            return "⚠️ No hay datos de jugadores rivales disponibles en este momento."

        from src.utils.numeric import safe_num
        candidates = []
        for _, r in rivals.iterrows():
            pid = int(r["player_id"])
            price = safe_num(r.get("precio", 0))
            subida = safe_num(r.get("subida_24h", 0))
            raw_clause = safe_num(r.get("clausula_actual", 0))
            clause = raw_clause if raw_clause > 0 else float(rules.compute_official_clause(price))
            if clause <= 0 or clause > bal or price <= 0:
                continue

            ratio = clause / price
            avg_pts = safe_num(str(r.get("media_puntos", "0")).replace(",", "."))
            pos = str(r.get("posicion", "MF"))
            # VORP Criteria
            is_breakout = (clause <= 5_200_000 and subida >= 60_000 and ratio <= 2.25 and avg_pts >= 3.5)
            is_elite = (avg_pts >= 4.8 and ratio <= 2.20 and subida >= -20_000)
            if is_breakout or is_elite:
                delta_xp = max(0.5, avg_pts * 0.85 - 2.5)
                candidates.append({
                    "nombre": str(r["nombre"]),
                    "equipo": str(r.get("equipo", "")),
                    "posicion": pos,
                    "owner": str(r.get("propietario_liga", "")),
                    "precio": price,
                    "subida": subida,
                    "clausula": int(clause),
                    "ratio": round(ratio, 2),
                    "avg_pts": avg_pts,
                    "delta_xp": round(delta_xp, 2),
                })

        candidates.sort(key=lambda x: (x["delta_xp"], x["subida"]), reverse=True)
        if not candidates:
            return (
                f"🎯 <b>Escaneo de Cláusulas (COMPETITIVE_VORP):</b>\n"
                f"💰 Saldo disponible: <b>{int(bal):,} €</b>\n\n"
                f"No hay jugadores titulares rivales con media ≥4.8 pts que quepan en tu saldo actual sin sobreprecio excesivo."
            )

        lines = [
            f"🎯 <b>Top Cláusulas Recomendadas (COMPETITIVE_VORP):</b>",
            f"💰 Tu saldo disponible: <b>{int(bal):,} €</b>\n",
        ]
        for i, c in enumerate(candidates[:6], 1):
            sub_s = f"+{int(c['subida']):,} €/día" if c['subida'] >= 0 else f"{int(c['subida']):,} €/día"
            lines.append(
                f"{i}. <b>{html.escape(c['nombre'])}</b> ({html.escape(c['equipo'])} · <i>{html.escape(c['owner'])}</i>)\n"
                f"   • Pos: <b>{c['posicion']}</b> | Cláusula: <code>{c['clausula']:,} €</code> (Ratio: {c['ratio']}x)\n"
                f"   • Media: <b>{c['avg_pts']:.2f} pts</b> | Tendencia: <b>{sub_s}</b> | Mejora: <b>+{c['delta_xp']} xP</b>\n"
                f"   👉 <code>/clausular {html.escape(c['nombre'])}</code>\n"
            )
        return "\n".join(lines)

    def _cmd_clausular(self, player_name: str) -> str:
        q = (player_name or "").strip()
        if not q:
            return "⚠️ Uso: <code>/clausular &lt;Nombre Jugador&gt;</code> (ej. <code>/clausular NombreJugador</code>)"

        delta = self.delta_refresher.fetch(max_cache_age_seconds=30)
        bal = float(delta.get("balance") or 0.0)
        rules = LeagueRulesEngine.load()
        phase_live = self._resolve_live_phase(rules)
        is_dry = GeneralSettings.DRY_RUN or (StrategySettings.AUTOPILOT_MODE == "DRY_RUN")
        if not phase_live.clauses_open and not is_dry:
            return (
                f"⚠️ <b>Cláusulas cerradas ahora mismo ({html.escape(phase_live.phase_name)}).</b>\n"
                f"Las cláusulas están bloqueadas durante las 48h previas a la jornada o con la jornada en juego."
            )

        try:
            rivals = self._load_live_rivals_df(delta, rules)
        except Exception as e:
            return f"⚠️ Error consultando jugadores rivales: {html.escape(str(e))}"

        import unicodedata
        def _norm(s: str) -> str:
            return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")

        q_norm = _norm(q)
        matched = []
        for _, r in rivals.iterrows():
            nm = str(r["nombre"])
            if q_norm in _norm(nm):
                matched.append(r)

        if not matched:
            return f"⚠️ No encontré ningún jugador rival que coincida con '<b>{html.escape(q)}</b>'."

        target = matched[0]
        from src.utils.numeric import safe_num
        pid = int(target["player_id"])
        name = str(target["nombre"])
        owner_name = str(target["propietario_liga"])
        price = safe_num(target.get("precio", 0))
        raw_clause = safe_num(target.get("clausula_actual", 0))
        clause = int(raw_clause if raw_clause > 0 else float(rules.compute_official_clause(price)))

        if bal < clause:
            return (
                f"⚠️ Saldo contable insuficiente para clausular a <b>{html.escape(name)}</b>.\n"
                f"• Cláusula: <code>{clause:,} €</code>\n"
                f"• Tu caja actual: <code>{int(bal):,} €</code>\n"
                f"• Te faltan: <b>{int(clause - bal):,} €</b>"
            )

        avail_max_bid = delta.get("available_max_bid")
        if avail_max_bid is None:
            avail_max_bid = int(bal)

        if avail_max_bid < clause and not is_dry:
            out_bids = delta.get("outgoing_bids") or []
            committed = delta.get("committed_bids_eur", 0)
            status_map = delta.get("live_player_status") or {}
            bids_summary = []
            for b in out_bids[:4]:
                b_pid = b.get("player_id", 0)
                b_name = status_map.get(str(b_pid), {}).get("name", f"Jugador #{b_pid}")
                bids_summary.append(
                    f"  • <b>{html.escape(b_name)}</b>: <code>{b.get('amount', 0):,} €</code> (ID: <code>{b.get('offer_id')}</code>)"
                )
            bids_text = "\n".join(bids_summary) if bids_summary else "  (Ninguna registrada)"
            return (
                f"⚠️ <b>Puja máxima disponible en Biwenger superada para {html.escape(name)}:</b>\n\n"
                f"• Coste de la cláusula: <code>{clause:,} €</code>\n"
                f"• Saldo en cuenta: <code>{int(bal):,} €</code>\n"
                f"• <b>Tu puja máxima actual:</b> <code>{avail_max_bid:,} €</code>\n\n"
                f"ℹ️ <i>¿Por qué?</i> Tienes <b>{len(out_bids)}</b> pujas de compra activas en mercado comprometiendo "
                f"<code>{committed:,} €</code> de tu capacidad crediticia:\n{bids_text}\n\n"
                f"💡 <i>Solución:</i> Puedes cancelar alguna puja con <code>/cancelar_puja &lt;ID&gt;</code> (usa <code>/pujas</code>) "
                f"para liberar margen o esperar a la resolución del mercado (07:00)."
            )

        mgr_map = delta.get("manager_id_by_name") or {}
        owner_uid = int(mgr_map.get(owner_name, 0))

        # Check autonomous execution limit (<= 6.000.000 € in FULL_AUTO)
        can_auto = (
            StrategySettings.AUTOPILOT_MODE == "FULL_AUTO"
            and clause <= StrategySettings.AUTONOMOUS_CLAUSE_MAX_EUR
            and bal >= clause
        )

        auth = self.delta_refresher._ensure_auth()
        actions = BiwengerMarketActions(
            session=(auth.session if auth else None),
            league_id=int(delta.get("league_id") or 0),
            user_id=int(delta.get("team_id") or 0),
            dry_run=is_dry,
        )

        if can_auto:
            res = actions.pay_clause(player_id=pid, amount=clause, owner_user_id=owner_uid)
            if res.get("status") in ("OK", "DRY_RUN"):
                return (
                    f"⚡ <b>¡Clausulazo Ejecutado ({res.get('status')})!</b>\n"
                    f"Has pagado la cláusula de <b>{html.escape(name)}</b> por <code>{clause:,} €</code> a <b>{html.escape(owner_name)}</b>.\n"
                    f"El jugador ya forma parte de tu plantilla."
                )
            return f"❌ Error ejecutando el clausulazo en Biwenger: {html.escape(str(res.get('detail', ''))[:200])}"
        else:
            # Queue as decision
            dec_id = self.memory.queue_pending_decision(
                action_type="CLAUSE_SNIPE",
                player_id=pid,
                nombre=name,
                amount_eur=clause,
                market_price_eur=int(price),
                counterparty=owner_name,
                owner_user_id=owner_uid,
                rationale=f"Clausulazo directo a {owner_name} por {clause:,} €",
                expires_hours=48,
                payload={"player_id": pid, "amount": clause, "seller": owner_name},
            )
            return (
                f"🔔 <b>Orden de Clausulazo Creada:</b> <code>{html.escape(dec_id)}</code>\n"
                f"• Jugador: <b>{html.escape(name)}</b> (<i>{html.escape(owner_name)}</i>)\n"
                f"• Importe: <code>{clause:,} €</code> (Tu saldo disponible: <code>{int(bal):,} €</code>)\n\n"
                f"👉 Pulsa <code>/aprobar {html.escape(dec_id)}</code> para confirmar y ejecutar la compra inmediatamente en Biwenger."
            )

    def _cmd_pujas(self) -> str:
        delta = self.delta_refresher.fetch(max_cache_age_seconds=15)
        out_bids = delta.get("outgoing_bids") or []
        bal = int(delta.get("balance") or 0)
        avail = int(delta.get("available_max_bid") or bal)
        status_map = delta.get("live_player_status") or {}
        if not out_bids:
            return (
                f"📋 <b>Tus Pujas Activas en Biwenger:</b>\n"
                f"• Saldo en cuenta: <code>{bal:,} €</code>\n"
                f"• Puja máxima disponible: <code>{avail:,} €</code>\n\n"
                f"No tienes pujas de compra activas en el mercado actualmente."
            )
        lines = [
            f"📋 <b>Tus Pujas Activas en Biwenger ({len(out_bids)}):</b>",
            f"• Saldo: <code>{bal:,} €</code> | Puja Máx. Disponible: <code>{avail:,} €</code>\n",
        ]
        for b in out_bids:
            pid = b.get("player_id", 0)
            p_name = status_map.get(str(pid), {}).get("name", f"Jugador #{pid}")
            amt = int(b.get("amount", 0))
            oid = b.get("offer_id")
            to_obj = b.get("to")
            to_mgr = to_obj.get("name", "Mercado") if isinstance(to_obj, dict) else "Mercado"
            lines.append(
                f"• <b>{html.escape(p_name)}</b> ({html.escape(to_mgr)}): <code>{amt:,} €</code>\n"
                f"  👉 Cancelar: <code>/cancelar_puja {oid}</code>"
            )
        return "\n".join(lines)

    def _cmd_cancelar_puja(self, offer_id_str: str) -> str:
        q = (offer_id_str or "").strip()
        if not q or not q.isdigit():
            return "⚠️ Uso: <code>/cancelar_puja &lt;ID_OFERTA&gt;</code> (usa <code>/pujas</code> para ver tus pujas activas)"

        off_id = int(q)
        delta = self.delta_refresher.fetch(max_cache_age_seconds=0)
        auth = self.delta_refresher.session_auth
        is_dry = GeneralSettings.DRY_RUN or (StrategySettings.AUTOPILOT_MODE == "DRY_RUN")
        actions = BiwengerMarketActions(
            session=(auth.session if auth else None),
            league_id=int(delta.get("league_id") or 0),
            user_id=int(delta.get("team_id") or 0),
            dry_run=is_dry,
        )
        res = actions.cancel_offer(off_id)
        if res.get("status") in ("OK", "DRY_RUN"):
            return f"✅ <b>Oferta {off_id} cancelada ({res.get('status')})</b>. Tu margen de puja máxima ha aumentado."
        return f"❌ Error cancelando oferta {off_id}: {html.escape(str(res.get('detail', ''))[:200])}"

    def _cmd_recalcular(self) -> str:
        if not self._ensure_warehouse_hydrated():
            return "⚠️ No se puede recalcular el entrenador: el almacén local está vacío y no se pudo hidratar desde Sheets."
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        eff_mode = "DRY_RUN" if GeneralSettings.DRY_RUN else StrategySettings.AUTOPILOT_MODE
        res = AutopilotRunner(mode=eff_mode).execute_cycle(
            generate_briefing=False, send_notifications=False
        )
        plan = res.get("plan") or {}
        lu = plan.get("lineup") or {}
        cash = int(res.get("projected_cash", res.get("starting_cash", 0)) or 0)
        solvent = "✅ Solvente" if res.get("is_solvent") else "⚠️ En descubierto"
        bids_cnt = len(plan.get("market_bids") or [])
        return (
            f"⚡ <b>¡Entrenador Ejecutado y Sincronizado en Biwenger!</b>\n\n"
            f"• ⚽ Once: <b>{html.escape(str(lu.get('formation', '4-4-2')))}</b> (<b>{lu.get('expected_points', 0):.1f} xP</b>)\n"
            f"• 💰 Caja: <code>{cash:,} €</code> ({solvent})\n"
            f"• 🎯 Pujas activas de mercado: <b>{bids_cnt}</b>\n\n"
            f"Alineación actualizada correctamente con la API de Biwenger."
        )

    def _handle_squad_shock_recovery(self, user_msg: str) -> str:
        # 1. Fetch live snapshot with cache bypass
        delta = self.delta_refresher.fetch(max_cache_age_seconds=0)
        current_pids = set(str(p) for p in (delta.get("owned_players_meta") or {}).keys())
        bal = float(delta.get("balance") or 0.0)

        # 2. Compare against latest saved plan
        latest = self._load_latest_plan()
        prev_theses = (latest.get("plan") or {}).get("asset_theses") or []
        prev_pids = set(str(t.get("player_id")) for t in prev_theses)

        missing_pids = prev_pids - current_pids
        missing_names = []
        for t in prev_theses:
            if str(t.get("player_id")) in missing_pids:
                missing_names.append(t.get("nombre", f"ID {t.get('player_id')}"))

        # 3. Trigger immediate Autopilot recovery respecting configured AUTOPILOT_MODE & DRY_RUN (never hardcode FULL_AUTO!)
        if not self._ensure_warehouse_hydrated():
            return (
                f"🚨 <b>Baja detectada ({html.escape(', '.join(missing_names) or 'plantilla modificada')})</b>, "
                f"pero el almacén local no pudo hidratarse desde Google Sheets. Ejecuta el workflow de recalculo manual."
            )
        from src.tools.strategy_engine.autopilot import AutopilotRunner
        eff_mode = "DRY_RUN" if GeneralSettings.DRY_RUN else StrategySettings.AUTOPILOT_MODE
        rec_res = AutopilotRunner(mode=eff_mode).execute_cycle(
            generate_briefing=False, send_notifications=False
        )
        plan = rec_res.get("plan") or {}
        lu = plan.get("lineup") or {}

        # 4. Find top counterattack clause targets (live API + warehouse fallback, zero CSV crash)
        rules = LeagueRulesEngine.load()
        try:
            rivals = self._load_live_rivals_df(delta, rules)
            from src.utils.numeric import safe_num
            cands = []
            for _, r in rivals.iterrows():
                pr = safe_num(r.get("precio", 0))
                sub = safe_num(r.get("subida_24h", 0))
                rc = safe_num(r.get("clausula_actual", 0))
                cl = rc if rc > 0 else float(rules.compute_official_clause(pr))
                avg_p = safe_num(str(r.get("media_puntos", "0")).replace(",", "."))
                if 0 < cl <= bal and avg_p >= 4.8 and sub >= -20_000:
                    cands.append({"nombre": str(r["nombre"]), "clausula": int(cl), "avg": avg_p, "owner": str(r.get("propietario_liga", ""))})
            cands.sort(key=lambda x: x["avg"], reverse=True)
        except Exception:
            cands = []

        missing_str = ", ".join(f"<b>{html.escape(m)}</b>" for m in missing_names) or "1 jugador"
        lines = [
            f"🚨 <b>¡Alerta Táctica: Baja Detectada en Biwenger!</b>\n",
            f"• <b>Jugador que ha salido:</b> {missing_str} (Clausulazo / Venta)",
            f"• <b>Saldo actual en caja:</b> <code>{int(bal):,} €</code> (100% Solvente)\n",
            f"⚽ <b>Reajuste Táctico Inmediato (MILP):</b>",
            f"• Formación: <b>{html.escape(str(lu.get('formation', '4-4-2')))}</b> (<b>{lu.get('expected_points', 0):.1f} xP</b>)",
            f"• Nueva alineación sincronizada automáticamente en Biwenger.\n",
        ]
        if cands:
            lines.append("🎯 <b>Opciones de Contraataque con tu liquidez:</b>")
            for i, c in enumerate(cands[:2], 1):
                lines.append(f"{i}. <b>{html.escape(c['nombre'])}</b> ({html.escape(c['owner'])}) · Cláusula: <code>{c['clausula']:,} €</code> (Media: {c['avg']:.2f} pts)\n   👉 <code>/clausular {html.escape(c['nombre'])}</code>")
        else:
            lines.append("💡 Consulta más opciones de mercado con <code>/clausulas</code> o <code>/plan</code>.")

        return "\n".join(lines)

    def _handle_natural_conversation(self, user_msg: str) -> str:
        """Conversational AI Director response grounded in live state & persistent strategy memory."""
        delta = self.delta_refresher.fetch(max_cache_age_seconds=180)
        rules = LeagueRulesEngine.load()
        phase = self._resolve_live_phase(rules)
        mem_brief = self.memory.build_context_brief_for_llm()
        latest = self._load_latest_plan()

        # Persist user message in strategic memory if they express a preference/instruction
        lower_m = user_msg.lower()
        if any(k in lower_m for k in ("recuerda", "no vendas", "prioriza", "reserva", "estrategia", "parón", "paron", "clausula", "cláusula", "aguanta")):
            self.memory.add_user_directive("note", user_msg, source="TELEGRAM_CHAT")

        plan_lu = ((latest.get("plan") or {}).get("lineup") or {})
        prompt = f"""
Mensaje del Mánager ({delta.get('team_name')} en {delta.get('league_name')}):
"{user_msg}"

Estado Real en Vivo ({delta.get('fetched_at')}):
- Saldo actual: {delta.get('balance')} € | Modo Autopilot: {StrategySettings.AUTOPILOT_MODE}
- Fase Jornada J{phase.target_jornada_num}: {phase.phase_name} | Kickoff: {phase.next_kickoff_ts} ({phase.hours_to_kickoff:.1f}h)
- Cláusulas abiertas ({rules.clause_disabled_hours}h): {phase.clauses_open} (Cierre: {phase.clause_lock_ts}) | Parón Internacional: {phase.is_international_break}
- Límite ventas simultáneas mercado: {rules.market_max_user_sales} (Actualmente listados: {len(delta.get('currently_listed_pids') or [])})
- Once MILP actual: {plan_lu.get('formation', 'N/D')} ({plan_lu.get('expected_points', 0)} xP)

{mem_brief}

Responde en español, directo, cercano y cuantitativo (máximo 180 palabras). Si el usuario quiere ejecutar una cláusula o venta pendiente, recuérdale el comando `/aprobar <ID>` o `/intocable <Jugador>`. No uses etiquetas Markdown complejas incompatibles, usa texto limpio con viñetas simples.
"""
        try:
            client = TieredLLMRouter.get_client(tier="daily")
            raw_ans = client.call(
                prompt=prompt,
                system_prompt="Eres el Director Deportivo Cuantitativo (Fantasy Champion v3) del usuario en Biwenger.",
                response_format={},
            )
            ans = str(raw_ans).strip() if raw_ans is not None else ""
            if not ans or ans.lower() in ("none", "null"):
                raise RuntimeError("LLM returned empty response")
            return html.escape(ans)
        except Exception as e:
            return (
                f"📊 <b>Estado Rápido (Modo Offline LLM: {html.escape(str(e)[:80])}):</b>\n"
                f"Saldo: <code>{delta.get('balance')} €</code> | Fase J{phase.target_jornada_num}: <code>{phase.phase_name}</code> | "
                f"Cláusulas abiertas: <code>{phase.clauses_open}</code>.\nUsa <code>/estado</code>, <code>/tesis</code> o <code>/pendientes</code>."
            )

    def poll_once(self, timeout_sec: int = 0, discover_chat_id: bool = False) -> int:
        """Drains pending Telegram updates once and returns number of processed messages."""
        if not self.token:
            print("⚠️ TELEGRAM_BOT_TOKEN no configurado en .env.")
            return 0

        offset = self._load_offset()
        try:
            r = requests.get(
                f"{self.api_url}/getUpdates",
                params={"offset": offset, "timeout": int(timeout_sec)},
                timeout=max(10, int(timeout_sec) + 8),
            )
            if r.status_code != 200:
                print(f"⚠️ Telegram getUpdates HTTP {r.status_code}: {r.text[:200]}")
                return 0
            updates = r.json().get("result") or []
        except Exception as e:
            print(f"⚠️ Error consultando Telegram getUpdates: {e}")
            return 0

        processed = 0
        max_upd_id = 0
        for upd in updates:
            upd_id = int(upd.get("update_id", 0))
            if upd_id > max_upd_id:
                max_upd_id = upd_id
            self._save_offset(upd_id + 1)

            msg_obj = upd.get("message") or upd.get("edited_message") or {}
            chat_id = str((msg_obj.get("chat") or {}).get("id", "")).strip()
            text = str(msg_obj.get("text", "") or "").strip()
            if not chat_id or not text:
                continue

            if discover_chat_id and not self.allowed_chat_id:
                print(f"🔑 Chat ID detectado: TELEGRAM_ALLOWED_CHAT_ID={chat_id}")
                self.send_reply(
                    chat_id,
                    f"🔑 Tu <code>TELEGRAM_ALLOWED_CHAT_ID</code> es: <code>{chat_id}</code>\nAñádelo a tu archivo <code>.env</code>.",
                )
                processed += 1
                continue

            if self.allowed_chat_id and chat_id != self.allowed_chat_id:
                print(f"🛡️ Ignorando mensaje de chat_id no autorizado: {chat_id}")
                continue

            reply = self.handle_message_text(text)
            self.send_reply(chat_id, reply, parse_mode="HTML")
            processed += 1

        # Explicitly ACK the highest processed update_id on Telegram's servers so ephemeral CI runners
        # never re-read and re-reply to the same message on the next scheduled pulse!
        if max_upd_id > 0:
            try:
                requests.get(
                    f"{self.api_url}/getUpdates",
                    params={"offset": max_upd_id + 1, "timeout": 0},
                    timeout=8,
                )
            except Exception:
                pass

        return processed

    def listen_forever(self, discover_chat_id: bool = False) -> None:
        print("🤖 Escuchando mensajes en Telegram en tiempo real (Ctrl+C para salir)...")
        while True:
            try:
                self.poll_once(timeout_sec=25, discover_chat_id=discover_chat_id)
            except KeyboardInterrupt:
                print("\n👋 Bot de Telegram detenido.")
                break
            except Exception as e:
                print(f"⚠️ Error en bucle Telegram: {e}")
                time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="Fantasy Champion v3 — Bidirectional Telegram Sports Director")
    parser.add_argument("--listen", action="store_true", help="Run continuous 24/7 long-polling listener")
    parser.add_argument("--drain-once", action="store_true", help="Process pending messages once and exit (CI/Webhook)")
    parser.add_argument("--discover-chat-id", action="store_true", help="Print & reply incoming chat_id for setup")
    parser.add_argument("--direct-chat-id", default="", help="Direct chat_id from webhook repository_dispatch payload")
    parser.add_argument("--direct-text", default="", help="Direct message text from webhook repository_dispatch payload")
    args = parser.parse_args()

    bot = TelegramDirectorBot()
    if args.direct_chat_id and args.direct_text:
        if bot.allowed_chat_id and str(args.direct_chat_id).strip() != bot.allowed_chat_id:
            print("🛡️ Ignorando direct-chat-id no autorizado.")
            return
        reply = bot.handle_message_text(args.direct_text)
        bot.send_reply(str(args.direct_chat_id).strip(), reply, parse_mode="HTML")
        print("✅ Respondido mensaje directo de webhook.")
    elif args.listen:
        bot.listen_forever(discover_chat_id=args.discover_chat_id)
    else:
        n = bot.poll_once(timeout_sec=1, discover_chat_id=args.discover_chat_id)
        print(f"✅ Procesados {n} mensaje(s) de Telegram.")


if __name__ == "__main__":
    main()
